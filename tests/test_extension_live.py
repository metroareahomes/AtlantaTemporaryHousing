from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.extension_live import calendar_plan, turnover_override, update_holds
from test_sync import run, syncer


def test_uncertain_dates_never_authorize_release():
    checkout = date(2026, 11, 27)
    row = {
        "id": 17, "departure_date": checkout.isoformat(), "booked_turnover": [],
        "extension_status": "considering", "hold_end": date(2026, 11, 29),
        "projected_turnover": [date(2026, 11, 29)],
    }
    desired, releasable = calendar_plan([row], checkout)
    assert set(desired) == {checkout, date(2026, 11, 28), date(2026, 11, 29)}
    assert releasable == set()


def test_kurt_hold_then_release_only_owned_extension_night(syncer):
    syncer.db.execute(
        "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(101,'Kurt home','Kurt')"
    )
    syncer.db.set_setting("extension_live_calendar", "1")
    today = date(2026, 11, 27)
    existing = "2026-11-28"
    days = {
        today.isoformat(): {"status": "available", "isAvailable": 1, "note": ""},
        existing: {"status": "blocked", "isAvailable": 0, "note": "Host hold"},
    }
    writes = []

    async def read(listing, first, last):
        return [days[first].copy()]

    async def write(listing, intervals):
        changes, = intervals
        night = changes["startDate"]
        writes.append((night, changes["isAvailable"]))
        days[night].update(isAvailable=changes["isAvailable"], note=changes["note"],
                           status="available" if changes["isAvailable"] else "blocked")

    manager = SimpleNamespace(db=syncer.db, hostaway=SimpleNamespace(
        pricing_calendar=read, apply_calendar_intervals=write
    ))
    row = {"id": 17, "departure_date": today.isoformat(), "booked_turnover": [],
           "extension_status": "considering", "hold_end": date(2026, 11, 29)}
    run(update_holds(manager, 101, [row], today, False))
    run(update_holds(manager, 101, [row], today, False))
    row.update(hold_end=None, extension_status="unclear")
    run(update_holds(manager, 101, [row], today, False))
    row["extension_status"] = "declined"
    run(update_holds(manager, 101, [row], today, False))
    assert writes == [(today.isoformat(), 0), (today.isoformat(), 1)]
    assert days[existing]["note"] == "Host hold"
    assert not syncer.db.query("SELECT 1 FROM extension_live_holds")


def test_live_inquiry_is_scoped_and_sends_once(syncer, monkeypatch):
    from app import extension_inquiry
    syncer.db.execute(
        "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(101,'Kurt home','Kurt')"
    )
    syncer.db.set_setting("extension_live_properties", "[101]")
    syncer.settings = SimpleNamespace(extension_ai_api_key="test", hostaway_account_id="22")
    sent = []

    async def prepare(*args):
        return {"id": 17, "departure_date": "2026-12-01"}, 31, 32, "Could you confirm your checkout date?", False

    async def send(thread, body):
        sent.append((thread, body))

    monkeypatch.setattr(extension_inquiry, "prepare_inquiry", prepare)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    syncer.hostaway = SimpleNamespace(send_extension_message=send)
    raw = {"id": 23, "accountId": 22, "listingMapId": 101, "status": "inquiry"}
    extension_inquiry.queue_inquiry(syncer, dict(raw, accountId=999), 23)
    assert not syncer.db.query("SELECT * FROM extension_live_inquiries")
    extension_inquiry.queue_inquiry(syncer, raw, 23)
    run(extension_inquiry.run_inquiries(syncer))
    extension_inquiry.queue_inquiry(syncer, raw, 23)
    run(extension_inquiry.run_inquiries(syncer))
    assert sent == [(31, "Could you confirm your checkout date?"), (32, extension_inquiry.WAITING_FOR_GUEST)]


@pytest.mark.parametrize(("source", "age", "already_replied", "already_asked", "expected_routes"), [
    ("website", 0, False, False, [(17, "channel"), (23, "email")]),
    ("website", 0, False, True, [(23, "email")]),
    ("website", 0, True, False, []),
    ("website", 11, False, False, []),
    ("other", 0, False, False, []),
])
def test_website_inquiry_without_incoming_message(syncer, monkeypatch, source, age, already_replied,
                                                 already_asked, expected_routes):
    from app import extension_inquiry

    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    now = datetime(2026, 11, 28, 19, tzinfo=timezone.utc)
    syncer.now = lambda: now
    syncer.settings = SimpleNamespace(extension_ai_api_key="test", hostaway_account_id="22")
    syncer.db.execute("INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(101,'Home','Kurt')")
    syncer.db.set_setting("extension_live_properties", "[101]")
    syncer.db.execute(
        "INSERT INTO reservations(id,listing_id,arrival_date,departure_date,check_in_at,check_out_at,active,status,updated_at) "
        "VALUES(17,101,'2026-11-22','2026-11-29','2026-11-22T20:00:00+00:00','2026-11-29T15:00:00+00:00',1,'new',?)",
        (now.isoformat(),),
    )
    sent = []
    raw = {"id": "23", "listingMapId": "101", "status": "inquiry", "channelId": "2000",
           "source": "ATH web 00000000-0000-4000-8000-000000000001" if source == "website" else "manual",
           "insertedOn": (now - timedelta(minutes=age)).isoformat(),
           "arrivalDate": "2026-11-29", "departureDate": "2026-12-31"}
    syncer.db.set_setting("extension_hold_rules", '{"turnover_medium": 0}')

    async def review(_syncer, _client, guest):
        guest["booked_turnover"] = [date(2026, 11, 29)]
        if already_asked:
            guest["inquiry_followup_pending"] = True
        else:
            guest["inquiry_message"] = "Could you confirm your checkout date?"

    async def reservation(_rid):
        return raw

    async def messages(rid):
        return ([{"id": 1, "reservationId": rid, "accountId": 22, "body": "APPROVED",
                  "isIncoming": 0, "insertedOn": now.isoformat()}] if already_replied else [])

    async def conversation(rid, _listing):
        return rid

    async def send(thread, body, *, communication_type="channel"):
        sent.append((thread, communication_type, body))

    monkeypatch.setattr(extension_inquiry, "review_reservation", review)
    syncer.hostaway = SimpleNamespace(reservation=reservation, guest_messages=messages,
                                       extension_conversation=conversation, send_extension_message=send)
    for _ in range(2):
        extension_inquiry.queue_inquiry(syncer, raw, raw["id"])
        run(extension_inquiry.run_inquiries(syncer))

    assert [(thread, mode) for thread, mode, _ in sent] == expected_routes
    assert syncer.db.one("SELECT id FROM events WHERE kind='extension.inquiry_queued' AND message LIKE '%23%'")
    if expected_routes:
        assert sent[-1][2] == extension_inquiry.WEBSITE_ACKNOWLEDGMENT


def test_website_poll_recovers_fresh_inquiry_without_webhook(syncer):
    from app import extension_inquiry

    now = datetime(2026, 11, 29, 0, 2, tzinfo=timezone.utc)
    syncer.now = lambda: now
    syncer.settings = SimpleNamespace(extension_ai_api_key="test", hostaway_account_id="22")
    syncer.db.execute("INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(101,'Home','Kurt')")
    syncer.db.set_setting("extension_live_properties", "[101]")
    raw = {"id": 23, "accountId": 22, "listingMapId": 101, "status": "inquiry", "channelId": 2000,
           "source": "ATH web 00000000-0000-4000-8000-000000000001",
           "insertedOn": "2026-11-28 23:59:00"}

    async def recent(since):
        assert since == "2026-11-28"
        return [raw, dict(raw, id=24, insertedOn="2026-11-28 23:45:00"),
                dict(raw, id=25, source="manual"), dict(raw, id=26, accountId=99)]

    syncer.hostaway = SimpleNamespace(recent_direct_reservations=recent)
    for _ in range(2):
        run(extension_inquiry.discover_website_inquiries(syncer))
    assert syncer.db.query("SELECT id FROM extension_live_inquiries") == [{"id": 23}]


def test_verified_turnover_survives_failed_extension_review():
    checkout = date(2026, 12, 1)
    row = {"id": 17, "departure_date": checkout.isoformat(),
           "booked_turnover": [checkout], "error": "Could not evaluate this reservation.",
           "extension_status": "declined", "hold_end": date(2026, 12, 3)}
    unverified = {"id": 18, "error": "Reservation could not be verified"}
    desired, releasable = calendar_plan([row, unverified], checkout)
    assert desired == {checkout: (17, "Turnover hold")}
    assert not releasable


def test_manual_calendar_update_respects_settings(syncer, monkeypatch):
    from fastapi.testclient import TestClient

    from app import extension_live
    from app.web import create_app

    scans = []

    async def scan(syncer, state, *, turnover_only):
        scans.append(turnover_only)
        state["rows"] = []

    monkeypatch.setattr(extension_live, "scan_kurt", scan)
    client = TestClient(create_app(syncer))
    assert client.post("/extension-calendar-update", follow_redirects=False).status_code == 303
    assert not scans
    syncer.db.set_setting("extension_live_calendar", "1")
    response = client.post("/extension-calendar-update")
    assert response.status_code == 200
    assert "Calendar review complete." in response.text
    assert len(scans) == 1


def test_calendar_intervals_accepts_empty_success():
    import httpx

    from app.hostaway import HostawayClient

    async def update():
        def handler(request):
            assert request.method == "PUT"
            assert request.url.path.endswith("/listings/101/calendarIntervals")
            return httpx.Response(204)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://test") as http:
            client = HostawayClient("1", "key", http=http)
            client._token = "test"
            await client.apply_calendar_intervals(101, [
                {"startDate": "2026-12-01", "endDate": "2026-12-01", "isAvailable": 0}
            ])

    run(update())


def test_mike_settings_are_independent_and_listing_scoped(syncer):
    from fastapi.testclient import TestClient

    from app.extension_inquiry import enabled
    from app.extension_live import calendar_enabled_for, hold_settings, selected_properties
    from app.web import create_app

    for listing, owner in [(101, "Kurt"), (102, "Mike")]:
        syncer.db.execute(
            "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(?,?,?)",
            (listing, owner + " home", owner),
        )
    syncer.settings = replace(syncer.settings, extension_ai_api_key="test")
    client = TestClient(create_app(syncer))
    assert not calendar_enabled_for(syncer.db, "Mike")
    response = client.post("/extension-live-settings?owner=Mike",
                           data={"calendar_enabled": "true", "properties": ["101", "102"],
                                 "turnover_long": "1"})
    assert response.status_code == 200
    assert "Mike home" in response.text and "Kurt home" not in response.text
    assert hold_settings(syncer.db, "Mike") == {"turnover_long": 1}
    assert hold_settings(syncer.db, "Kurt") == {}
    assert client.post("/extension-live-settings?owner=Mike",
                       data={"turnover_long": "-1"}).status_code == 422
    assert selected_properties(syncer.db, "Mike") == {102}
    assert selected_properties(syncer.db, "Kurt") == set()
    assert calendar_enabled_for(syncer.db, "Mike")
    assert not calendar_enabled_for(syncer.db, "Kurt")
    turnover = client.get("/turnover-rules?owner=Mike")
    assert "Turnover rules - Mike" in turnover.text
    assert 'name="turnover_long"' in turnover.text
    assert 'name="turnover_long"' not in response.text
    assert client.post("/turnover-rules?owner=Mike", data={"turnover_long": "-1"}).status_code == 422
    assert client.post("/turnover-rules?owner=Mike", data={"turnover_long": "0"}).status_code == 200
    assert hold_settings(syncer.db, "Mike") == {"turnover_long": 0}
    assert hold_settings(syncer.db, "Kurt") == {}
    assert selected_properties(db=syncer.db, owner="Mike") == {102}
    assert calendar_enabled_for(syncer.db, "Mike")
    assert enabled(syncer, 102)
    assert not enabled(syncer, 101)


def test_extension_preview_property_filter_scopes_review_and_cards(syncer, monkeypatch):
    from fastapi.testclient import TestClient

    from app import web

    syncer.settings = replace(syncer.settings, extension_ai_api_key="test")
    properties = [(101, "Kurt", "Moonlight"), (102, "Kurt", "Other Kurt home"),
                  (103, "Mike", "Mike home")]
    for listing, owner, name in properties:
        syncer.db.execute(
            "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(?,?,?)",
            (listing, name, owner),
        )
    scopes = []

    async def scan(syncer, state, *, owner, listing):
        scopes.append((owner, listing))
        rows = [{"id": lid, "listing_id": lid, "property": name}
                for lid, scope, name in properties if scope == owner and (not listing or lid == listing)]
        state.update(rows=rows, running=False, finished_at="Now")

    monkeypatch.setattr(web, "scan_extensions", scan)
    client = TestClient(web.create_app(syncer))
    assert client.post("/extension-preview?owner=Kurt").status_code == 200
    response = client.get("/extension-preview?owner=Kurt&listing=101")
    assert 'id="reservation-101"' in response.text
    assert 'id="reservation-102"' not in response.text
    assert client.post("/extension-preview?owner=Mike", data={"listing": 101}).status_code == 404
    response = client.post("/extension-preview?owner=Mike", data={"listing": 103})
    assert scopes == [("Kurt", 0), ("Mike", 103)]
    assert 'id="reservation-103"' in response.text
    assert 'id="reservation-101"' not in response.text



def test_lower_turnover_limit_releases_legacy_holds_but_preserves_extension(syncer):
    syncer.db.execute(
        "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(102,'Mike home','Mike')"
    )
    syncer.db.set_settings({
        "extension_live_calendar_mike": "1",
        "extension_hold_rules_mike": '{"turnover_long": 0}',
    })
    today = date(2026, 12, 1)
    nights = [date(2026, 12, day) for day in range(1, 7)]
    days = {}
    for night in nights:
        iso = night.isoformat()
        marker = f"[Stay Automation hold 102/{iso}]"
        days[iso] = {"status": "blocked", "isAvailable": 0, "note": marker}
        syncer.db.execute(
            "INSERT INTO extension_live_holds (listing_id, night, reservation_id, marker, original_note)"
            " VALUES (102, ?, 17, ?, '')",
            (iso, marker),
        )
    days["2026-12-01"]["note"] = "Owner hold"
    days["2026-12-06"]["countPendingUnits"] = 1

    async def read(listing, first, last):
        assert listing == 102
        return [days[first].copy()]

    async def write(listing, intervals):
        change, = intervals
        assert change["startDate"] == change["endDate"]
        days[change["startDate"]].update(status="available", isAvailable=1, note=change["note"])

    manager = SimpleNamespace(db=syncer.db, hostaway=SimpleNamespace(
        pricing_calendar=read, apply_calendar_intervals=write,
    ))
    row = {
        "id": 17, "arrival_date": "2026-11-01", "departure_date": today.isoformat(),
        "booked_turnover": nights[:2], "projected_turnover": nights[4:],
        "hold_end": nights[4], "extended_turnover_dates": "Dec 5–6",
        "extension_status": "considering",
    }
    run(update_holds(manager, 102, [row], today, False, owner="Mike"))
    assert {night for night, day in days.items() if day["isAvailable"]} == {
        "2026-12-05",
    }
    assert days["2026-12-01"]["note"] == "Owner hold"
    assert days["2026-12-06"]["countPendingUnits"] == 1



def test_30_night_override_preserves_friday_start_and_existing_fallback():
    friday = date(2026, 12, 4)
    rules = {"turnover_long_friday": 2, "turnover_30_plus": 0}
    weekend = [date(2026, 12, 5), date(2026, 12, 6)]
    assert turnover_override(friday - timedelta(days=29), friday, rules) == weekend
    assert turnover_override(friday - timedelta(days=30), friday, rules) == []
    del rules["turnover_30_plus"]
    assert turnover_override(friday - timedelta(days=30), friday, rules) == weekend


@pytest.mark.parametrize(
    ("mode", "offset", "stay", "restriction", "occupied", "prior_reply", "status", "outcome", "sends"),
    [
        ("off", 0, 2, None, False, False, "inquiry", None, False),
        ("monitor", 0, 2, None, False, False, "inquiry", "short", False),
        ("reply", 0, 2, None, False, False, "inquiry", "short", True),
        ("reply", 1, 2, None, False, False, "inquiry", "short", True),
        ("reply", 0, 3, None, False, False, "inquiry", "met", True),
        ("reply", 0, 2, "blocked", False, False, "inquiry", "other_block", False),
        ("reply", 0, 2, "closedOnDeparture", False, False, "inquiry", "other_block", False),
        ("reply", 0, 2, "missing", False, False, "inquiry", "review", False),
        ("reply", 0, 2, None, True, False, "inquiry", "possible_overlap", False),
        ("reply", 0, 2, None, False, True, "inquiry", "short", False),
        ("reply", 0, 2, None, False, False, "pending", None, False),
        ("reply", 0, 2, "changed", False, False, "inquiry", "short", False),
    ],
)
def test_inquiry_calendar_minimum(syncer, monkeypatch, mode, offset, stay, restriction,
                                   occupied, prior_reply, status, outcome, sends):
    from app import extension_inquiry
    from app.hostaway import HostawayError

    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    now = datetime(2026, 12, 2, 17, tzinfo=timezone.utc)
    syncer.now = lambda: now
    syncer.settings = SimpleNamespace(extension_ai_api_key="test", hostaway_account_id="22")
    syncer.db.execute("INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(101,'Home','Mike')")
    syncer.db.set_settings({"extension_live_properties_mike": "[101]",
                            "extension_inquiry_minimum_mode_mike": mode})
    arrival = date(2026, 12, 15) + timedelta(days=offset)
    departure = arrival + timedelta(days=stay)
    minimum = 3 if offset == 0 else 5
    raw = {"id": 23, "listingMapId": 101, "accountId": 22, "status": status, "channelId": 2001,
           "insertedOn": now.isoformat(), "arrivalDate": arrival.isoformat(), "departureDate": departure.isoformat()}
    if occupied:
        syncer.db.execute(
            "INSERT INTO reservations(id,listing_id,arrival_date,departure_date,check_in_at,check_out_at,active,status,updated_at) "
            "VALUES(17,101,'2026-12-01','2026-12-31','2026-12-01T20:00:00+00:00','2026-12-31T15:00:00+00:00',1,'new',?)",
            (now.isoformat(),),
        )

    verified_stays = []
    sent = []
    reads = []

    async def reservation(rid):
        assert rid == 23
        reads.append(rid)
        if restriction == "changed" and len(reads) > 1:
            return dict(raw, status="new")
        return raw

    async def calendar(listing, start, end):
        assert listing == 101
        assert start == arrival
        verified_stays.append((start, end))
        if restriction == "missing":
            raise HostawayError("Calendar data missing")
        days = [
            {"date": (start + timedelta(days=day)).isoformat(), "minimumStay": minimum if day == 0 else 1,
             "status": "available", "isAvailable": 1, "maximumStay": 60}
            for day in range((end - start).days + 1)
        ]
        if len(days) > 1 and restriction == "blocked":
            days[-2].update(status="blocked", isAvailable=0)
        elif len(days) > 1 and restriction == "closedOnDeparture":
            days[-1][restriction] = 1
        return days

    async def review(_syncer, _client, guest):
        guest["booked_turnover"] = []
        guest["inquiry_message"] = "Could you confirm your checkout plans?"

    async def messages(rid):
        return [dict(id=1, reservationId=rid, accountId=22, isIncoming=not prior_reply,
                     insertedOn=now.isoformat(), body="What’s the minimum stay?")]

    async def resolve(rid, listing):
        assert (rid, listing) == (23, 101)
        return 45

    async def send(thread, body, *, communication_type="channel"):
        sent.append((thread, body, communication_type))

    monkeypatch.setattr(extension_inquiry, "review_reservation", review)
    syncer.hostaway = SimpleNamespace(
        reservation=reservation, inquiry_calendar=calendar, guest_messages=messages,
        extension_conversation=resolve, send_extension_message=send,
    )
    for _ in range(2):
        extension_inquiry.queue_inquiry(syncer, raw, 23)
        run(extension_inquiry.run_inquiries(syncer))

    assert bool(sent) == sends
    if sends:
        assert len(sent) == 1
        thread, message, mode = sent[0]
        assert (thread, mode) == (45, "channel")
        assert f"{minimum}-night minimum" in message
        if stay < minimum:
            assert f"{arrival + timedelta(days=minimum):%B %d, %Y}" in message
    if outcome:
        assert syncer.db.one("SELECT 1 FROM events WHERE kind=?", (f"extension.inquiry_minimum_{outcome}",))
    else:
        assert not verified_stays


def test_inquiry_minimum_setting_is_opt_in_and_separate_for_each_owner(syncer):
    from fastapi.testclient import TestClient
    from app.web import create_app

    client = TestClient(create_app(syncer))
    assert 'Inquiry minimum-stay check' in client.get("/extension-preview?owner=Mike").text
    assert client.post("/extension-live-settings?owner=Mike",
                       data={"inquiry_minimum_mode": "unknown"}, follow_redirects=False).status_code == 422
    assert client.post("/extension-live-settings?owner=Mike",
                       data={"inquiry_minimum_mode": "monitor"}, follow_redirects=False).status_code == 303
    assert syncer.db.get_setting("extension_inquiry_minimum_mode_mike") == "monitor"
    assert syncer.db.get_setting("extension_inquiry_minimum_mode") is None
