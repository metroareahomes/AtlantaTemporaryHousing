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


@pytest.mark.parametrize("status, original_note", [("considering", ""), ("requested", "Prior checkout note")])
def test_kurt_hold_then_release_only_owned_extension_night(syncer, status, original_note):
    syncer.db.execute(
        "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(101,'Kurt home','Kurt')"
    )
    syncer.db.set_setting("extension_live_calendar", "1")
    today = date(2026, 11, 27)
    existing = "2026-11-28"
    days = {
        today.isoformat(): {"status": "available", "isAvailable": 1, "note": original_note},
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
           "extension_status": status, "hold_end": date(2026, 11, 29)}
    run(update_holds(manager, 101, [row], today, False))
    run(update_holds(manager, 101, [row], today, False))
    row.update(hold_end=None, extension_status="unclear")
    run(update_holds(manager, 101, [row], today, False))
    row["extension_status"] = "declined"
    run(update_holds(manager, 101, [row], today, False))
    assert writes == [(today.isoformat(), 0), (today.isoformat(), 1)]
    assert days[today.isoformat()]["note"] == original_note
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

    async def send(thread, body, *, communication_type="channel"):
        sent.append((thread, communication_type, body))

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
    assert sent == [
        (31, "sms", "Could you confirm your checkout date?"),
        (31, "email", "Could you confirm your checkout date?"),
        (32, "channel", extension_inquiry.WAITING_FOR_GUEST),
    ]


@pytest.mark.parametrize(("source", "age", "already_replied", "already_asked", "expected_routes"), [
    ("website", 0, False, False, [(17, "sms"), (17, "email"), (23, "email")]),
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

    async def scan(syncer, state, *, turnover_only, include_ended_holds):
        assert include_ended_holds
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
    assert 'href="turnover-rules?owner=Mike"' in turnover.text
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
        first = date.fromisoformat(change["startDate"])
        last = date.fromisoformat(change["endDate"])
        for offset in range((last - first).days + 1):
            day = days[(first + timedelta(days=offset)).isoformat()]
            day["note"] = change["note"]
            if "isAvailable" in change:
                day["isAvailable"] = change["isAvailable"]
                day["status"] = "available" if day["isAvailable"] else "blocked"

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
    weekend = [date(2026, 12, 4), date(2026, 12, 5)]
    assert turnover_override(friday - timedelta(days=29), friday, rules) == weekend
    assert turnover_override(friday - timedelta(days=30), friday, rules) == []
    del rules["turnover_30_plus"]
    assert turnover_override(friday - timedelta(days=30), friday, rules) == weekend


def test_dated_request_replaces_booked_turnover():
    checkout = date(2026, 12, 1)
    proposed = date(2026, 12, 3)
    row = {
        "id": 17,
        "departure_date": checkout.isoformat(),
        "extension_status": "requested",
        "hold_end": proposed,
        "booked_turnover": [checkout, date(2026, 12, 5)],
        "projected_turnover": [proposed],
    }

    desired, releasable = calendar_plan([row], checkout)

    assert desired == {
        checkout: (17, "Guest extension hold"),
        date(2026, 12, 2): (17, "Guest extension hold"),
        proposed: (17, "Turnover after proposed extension"),
    }
    assert releasable == {17}


def test_daytime_refresh_preserves_staff_unblocks_until_nightly_run(syncer):
    syncer.db.execute(
        "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(101,'Kurt home','Kurt')"
    )
    syncer.db.set_setting("extension_live_calendar", "1")
    syncer.db.set_setting("extension_pricing", '{"owners": {"Kurt": {"enabled": true}}}')
    today = date(2026, 12, 1)
    open_with_note = "2026-12-02"
    without_note = "2026-12-03"
    days = {
        night: {"status": "available", "isAvailable": 1, "note": ""}
        for night in (today.isoformat(), open_with_note, without_note)
    }

    async def read(listing, first, last):
        return [days[first].copy()]

    async def write(listing, intervals):
        for interval in intervals:
            night = date.fromisoformat(interval["startDate"])
            end = date.fromisoformat(interval["endDate"])
            while night <= end:
                day = days[night.isoformat()]
                day["note"] = interval["note"]
                if "isAvailable" in interval:
                    day["isAvailable"] = interval["isAvailable"]
                    day["status"] = "available" if day["isAvailable"] else "blocked"
                night += timedelta(days=1)

    manager = SimpleNamespace(db=syncer.db, hostaway=SimpleNamespace(
        pricing_calendar=read, apply_calendar_intervals=write,
    ))
    row = {"id": 17, "departure_date": today.isoformat(), "booked_turnover": [],
           "extension_status": "requested", "hold_end": date(2026, 12, 4), "note": "Original outlook",
           "pricing_message_id": 808}
    run(update_holds(manager, 101, [row], today, True, restore_holds=True))
    assert all(day["isAvailable"] == 0 for day in days.values())

    queued = syncer.db.one("SELECT reservation_id FROM extension_messages WHERE id=808")
    assert queued["reservation_id"] == 17
    syncer.db.execute("UPDATE extension_messages SET processed=1 WHERE id=808")
    run(update_holds(manager, 101, [row], today, True, restore_holds=False))
    assert syncer.db.one("SELECT processed FROM extension_messages WHERE id=808")["processed"] == 1

    days[open_with_note].update(status="available", isAvailable=1)
    days[without_note].update(status="available", isAvailable=1, note="")
    row["note"] = "Updated outlook"
    run(update_holds(manager, 101, [row], today, True, restore_holds=False))

    assert days[today.isoformat()]["isAvailable"] == 0
    assert "Updated outlook" in days[today.isoformat()]["note"]
    assert days[open_with_note]["isAvailable"] == 1
    assert days[open_with_note]["note"] == ""
    assert days[without_note] == {"status": "available", "isAvailable": 1, "note": ""}

    run(update_holds(manager, 101, [row], today, True, restore_holds=True))
    assert all(day["isAvailable"] == 0 for day in days.values())
    assert [night for night, day in days.items() if "Updated outlook" in day["note"]] == [today.isoformat()]

    historical = "2026-11-18"
    marker = "[Stay Automation hold 101/stay-17]"
    days[historical] = {"status": "available", "isAvailable": 1, "note": marker}
    syncer.db.execute(
        "INSERT INTO extension_live_holds (listing_id, night, reservation_id, marker, original_note) "
        "VALUES (101, ?, 17, ?, 'Staff note')", (historical, marker),
    )

    # Hostaway has booked the added nights, including a night now in the past.
    for night in (today.isoformat(), open_with_note):
        days[night].update(status="reserved", reservations=True)
    days[without_note].update(status="available", isAvailable=1, note="")
    syncer.db.execute("DELETE FROM extension_live_holds WHERE listing_id=101 AND night=?", (without_note,))
    row.update(arrival_date="2026-11-20", departure_date=without_note,
               extension_status="requested", hold_end=date(2026, 12, 4))
    run(update_holds(manager, 101, [row], date.fromisoformat(open_with_note), True, restore_holds=False))

    for night in (today.isoformat(), open_with_note):
        assert days[night] == {"status": "reserved", "reservations": True, "isAvailable": 0, "note": ""}
    assert days[without_note] == {"status": "available", "isAvailable": 1, "note": ""}
    run(update_holds(manager, 101, [row], date.fromisoformat(open_with_note), True, restore_holds=False))
    assert days[without_note] == {"status": "available", "isAvailable": 1, "note": ""}
    run(update_holds(manager, 101, [row], date.fromisoformat(open_with_note), True, restore_holds=True))
    assert days[without_note]["isAvailable"] == 0
    assert days[historical] == {"status": "available", "isAvailable": 1, "note": "Staff note"}
    assert [night for night, day in days.items() if "Updated outlook" in day["note"]] == [without_note]


@pytest.mark.parametrize("recorded_checkout, previous_checkout, anticipated_checkout", [
    ("2026-12-10", None, None), (None, "2026-12-10", None),
    ("2026-12-07", None, date(2026, 12, 9)),
])
def test_shortened_stay_releases_obsolete_future_holds(syncer, recorded_checkout, previous_checkout, anticipated_checkout):
    syncer.db.execute(
        "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(101,'Kurt home','Kurt')"
    )
    syncer.db.set_setting("extension_live_calendar", "1")
    marker = "[Stay Automation hold 101/stay-17]"
    days = {
        "2026-12-07": {"status": "available", "isAvailable": 1, "note": ""},
        "2026-12-08": {"status": "available", "isAvailable": 1, "note": ""},
        "2026-12-10": {"status": "blocked", "isAvailable": 0, "note": marker},
        "2026-12-11": {"status": "blocked", "isAvailable": 0, "note": ""},
        "2026-12-12": {"status": "blocked", "isAvailable": 0, "note": "Staff hold"},
    }
    for night, recorded_marker, note in (
        ("2026-12-10", marker, "Previous note"),
        ("2026-12-11", "", ""),
        ("2026-12-12", marker, ""),
    ):
        syncer.db.execute(
            "INSERT INTO extension_live_holds "
            "(listing_id, night, reservation_id, marker, original_note, hold_label, checkout_date) "
            "VALUES (101, ?, 17, ?, ?, 'Guest extension hold', ?)",
            (night, recorded_marker, note, recorded_checkout),
        )

    if anticipated_checkout:
        days["2026-12-07"].update(status="blocked", isAvailable=0, note=marker)
        syncer.db.execute(
            "INSERT INTO extension_live_holds "
            "(listing_id, night, reservation_id, marker, original_note, hold_label, checkout_date) "
            "VALUES (101, '2026-12-07', 17, ?, '', 'Guest extension hold', ?)",
            (marker, recorded_checkout),
        )

    async def read(listing, first, last):
        return [days[first].copy()]

    async def write(listing, intervals):
        change, = intervals
        assert change["startDate"] == change["endDate"]
        day = days[change["startDate"]]
        day["note"] = change["note"]
        if "isAvailable" in change:
            assert change["isAvailable"] == 1
            day.update(status="available", isAvailable=1)

    manager = SimpleNamespace(db=syncer.db, hostaway=SimpleNamespace(
        pricing_calendar=read, apply_calendar_intervals=write,
    ))
    row = {
        "id": 17, "arrival_date": "2026-11-26", "departure_date": "2026-12-07",
        "previous_departure_date": previous_checkout, "booked_turnover": [],
        "extension_status": "considering" if anticipated_checkout else "unclear",
        "hold_end": anticipated_checkout,
        "note": "Estimated Dec 09, 2026 checkout",
    }
    run(update_holds(manager, 101, [row], date(2026, 12, 2), True, restore_holds=False))
    if anticipated_checkout:
        assert days["2026-12-07"]["isAvailable"] == 0
        assert "Estimated Dec 09, 2026 checkout" in days["2026-12-07"]["note"]
    assert days["2026-12-10"] == {"status": "available", "isAvailable": 1, "note": "Previous note"}
    assert days["2026-12-11"] == {"status": "available", "isAvailable": 1, "note": ""}
    assert days["2026-12-12"] == {"status": "blocked", "isAvailable": 0, "note": "Staff hold"}


def test_standalone_status_note_updates_without_changing_availability(syncer):
    syncer.db.execute(
        "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(101,'Kurt home','Kurt')"
    )
    syncer.db.set_setting("extension_live_calendar", "1")
    checkout = "2026-12-10"
    day = {"status": "available", "isAvailable": 1, "note": ""}

    async def read(listing, first, last):
        assert first == last == checkout
        return [day.copy()]

    async def write(listing, intervals):
        change, = intervals
        assert set(change) == {"startDate", "endDate", "note"}
        day["note"] = change["note"]

    manager = SimpleNamespace(db=syncer.db, hostaway=SimpleNamespace(
        pricing_calendar=read, apply_calendar_intervals=write,
    ))
    row = {"id": 17, "departure_date": checkout, "booked_turnover": [],
           "extension_status_note": "Guest said “undecided”"}
    today = date(2026, 12, 6)
    run(update_holds(manager, 101, [row], today, True, restore_holds=False))
    assert day["note"].startswith("Guest said “undecided”")
    row["extension_status_note"] = "Guest is not extending"
    run(update_holds(manager, 101, [row], today, True, restore_holds=False))
    assert day["note"].startswith("Guest is not extending")
    assert day["isAvailable"] == 1

    day["note"] = ""
    run(update_holds(manager, 101, [row], today, True, restore_holds=False))
    assert day["note"] == ""
    run(update_holds(manager, 101, [row], today, True, restore_holds=True))
    assert day["note"].startswith("Guest is not extending")

    day["note"] = "Staff note"
    run(update_holds(manager, 101, [row], today, True, restore_holds=True))
    assert day == {"status": "available", "isAvailable": 1, "note": "Staff note"}


@pytest.mark.parametrize(
    "days_before, label, available, choice, reply_hours, expected",
    [
        (10, "Guest extension hold", 0, None, None, "hold_checkin"),
        (10, "Guest extension hold", 0, "1", 49, "hold_checkin"),
        (10, "Guest extension hold", 0, "1", 48, None),
        (10, "Guest extension hold", 0, "3", 0, None),
        (10, "Guest extension hold", 0, "text", 48, None),
        (10, "Guest extension hold", 0, "2", 1, "hold_checkin"),
        (10, "Guest extension hold", 1, None, None, "reminder"),
        (10, "Turnover hold", 0, None, None, "reminder"),
        (10, "Turnover hold", 0, "3", 1, None),
        (11, "Guest extension hold", 0, None, None, None),
        (9, "Guest extension hold", 0, "3", 1, None),
    ],
)
@pytest.mark.parametrize("stay_nights, question_hours", [(19, 72), (20, 47), (20, 48)])
def test_ten_day_checkin_checks_verified_holds_before_unanswered_reminder(
    syncer, days_before, label, available, choice, reply_hours, expected, stay_nights, question_hours,
):
    from app.extension_live import send_numbered_checkin

    checkout = date(2027, 1, 3)
    now = datetime(2027, 1, 3, 15, tzinfo=timezone.utc) - timedelta(days=days_before)
    marker = f"[Stay Automation hold 101/{checkout}]"
    syncer.db.execute(
        "INSERT INTO extension_live_holds "
        "(listing_id, night, reservation_id, marker, original_note, hold_label) "
        "VALUES(101, ?, 17, ?, '', ?)", (checkout.isoformat(), marker, label),
    )
    sent = []

    async def calendar(listing, first, last):
        assert (listing, first, last) == (101, checkout.isoformat(), checkout.isoformat())
        return [{"isAvailable": available, "status": "available" if available else "blocked", "note": marker}]

    async def conversation(reservation, listing):
        assert (reservation, listing) == (17, 101)
        return 123

    async def send(thread, body, *, communication_type):
        assert thread == 123
        sent.append((communication_type, body))

    syncer.hostaway = SimpleNamespace(pricing_calendar=calendar, extension_conversation=conversation,
                                       send_extension_message=send)
    row = {
        "id": 17, "listing_id": 101, "departure_date": checkout.isoformat(),
        "arrival_date": (checkout - timedelta(days=stay_nights)).isoformat(),
        "property_address": "123 Maple Lane",
        "last_departure_question_at": now - timedelta(hours=question_hours),
        "numbered_prompt_times": [now - timedelta(days=5)],
        "numbered_prompt_stage": None,
        "structured_reply": {"choice": choice, "at": now - timedelta(hours=reply_hours)}
        if choice in ("1", "2", "3") else None,
        "definitive_reply_at": now - timedelta(hours=reply_hours) if choice == "text" else None,
    }
    if stay_nights < 20 or question_hours < 48:
        expected = None
    for _ in range(2):
        run(send_numbered_checkin(syncer, row, now, owner="Mike"))

    if expected == "hold_checkin" and choice is None:
        run(send_numbered_checkin(syncer, row, now + timedelta(days=1), owner="Mike"))

    assert [channel for channel, _ in sent] == (["sms", "email"] if expected else [])
    assert all("one last time before the end of your stay" in body and "Maple Lane" in body
               for _, body in sent)
    assert all(("reopen any nights" in body) == (expected == "hold_checkin") for _, body in sent)
    assert {row["prompt"] for row in syncer.db.query("SELECT prompt FROM extension_prompt_deliveries")} == (
        {expected} if expected else set()
    )


@pytest.mark.parametrize("nights, hour, sent", [(9, 15, False), (9, 16, True), (3, 16, False)])
def test_initial_extension_question_can_send_after_checkin_on_arrival_day(syncer, nights, hour, sent):
    from app.extension_live import send_numbered_checkin

    sends = []

    async def conversation(reservation, listing):
        return 123

    async def send(thread, body, *, communication_type):
        sends.append(communication_type)

    syncer.hostaway = SimpleNamespace(extension_conversation=conversation, send_extension_message=send)
    arrival = date(2026, 12, 14)
    row = {
        "id": 17, "listing_id": 101, "arrival_date": arrival.isoformat(),
        "departure_date": (arrival + timedelta(days=nights)).isoformat(),
        "check_in_at": "2026-12-14T16:00:00-05:00",
    }
    now = datetime(2026, 12, 14, hour + 5, tzinfo=timezone.utc)
    run(send_numbered_checkin(syncer, row, now, owner="Mike"))
    run(send_numbered_checkin(syncer, row, now, owner="Mike"))
    assert sends == (["sms", "email"] if sent else [])
