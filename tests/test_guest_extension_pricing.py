import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from guest_extension_pricing.app.db import DB
from guest_extension_pricing.app.extension_pricing import DEFAULTS, ExtensionPricing, SETTINGS_KEY, TZ, extension_intent, validate_settings
from test_sync import run, syncer


def test_extension_language():
    assert extension_intent("Could we stay two more nights?")
    assert extension_intent("We might need to extend our reservation.")
    assert extension_intent("Is the house still available through Tuesday?")
    assert not extension_intent("We won't need to extend our reservation.")
    assert not extension_intent("Could we extend checkout until 11?")
    assert not extension_intent("Thanks! <blockquote>Could we stay another night?</blockquote>")


def test_extension_rates_survive_sync_and_stop_when_unblocked():
    start = date(2030, 6, 12)
    dates = [(start + timedelta(days=i)).isoformat() for i in range(5)]
    calendar = {
        night: dict(date=night, price=200, status="blocked" if i != 2 else "available")
        for i, night in enumerate(dates)
    }
    writes = []

    class Hostaway:
        async def listing_details(self, _):
            return {"listingTags": ["Mike"]}

        async def reservation(self, reservation_id):
            assert reservation_id == 9
            return dict(status="new", listingMapId=100, departureDate=dates[0])

        async def pricing_calendar(self, listing, first, last):
            assert listing == 100
            return [dict(day) for night, day in calendar.items() if first <= night <= last]

        async def apply_calendar_intervals(self, listing, intervals):
            assert listing == 100
            for row in intervals:
                assert set(row) == {"startDate", "endDate", "price"}
                night = row["startDate"]
                assert row["endDate"] == night and calendar[night]["status"] == "blocked"
                calendar[night]["price"] = row["price"]
                writes.append((night, row["price"]))

    db = DB(":memory:")
    db.set_setting(SETTINGS_KEY, json.dumps({"enabled": True, "owner_markups": {"Mike": "-10"}}))
    now = datetime(2030, 6, 10, 17, tzinfo=TZ)
    manager = ExtensionPricing(SimpleNamespace(
        db=db, hostaway=Hostaway(), now=lambda: now, settings=SimpleNamespace(hostaway_account_id="123")
    ))
    payload = dict(object="conversationMessage", event="message.received", accountId=123,
                   data=dict(id=5, reservationId=9, isIncoming=1, body="Can we add another night?"))
    assert manager.receive(payload)
    assert manager.receive(json.dumps(json.dumps(payload)))
    run(manager.tick())
    assert writes == [(dates[0], 180), (dates[1], 180)]

    now = datetime(2030, 6, 11, 0, 45, tzinfo=TZ)
    run(manager.tick())
    assert db.query("SELECT snapshot_rate FROM extension_rates WHERE night=?", (dates[0],)) == [
        {"snapshot_rate": "180.00"}
    ]

    calendar[dates[1]]["status"] = "available"
    now = now.replace(hour=1)
    run(manager.tick())
    assert calendar[dates[1]]["price"] == 180
    calendar[dates[0]]["price"] = 225
    calendar[dates[1]]["price"] = 230
    now = now.replace(hour=2)
    run(manager.tick())
    assert len(writes) == 2
    now = now.replace(hour=4)
    run(manager.tick())
    run(manager.tick())
    assert writes == [(dates[0], 180), (dates[1], 180), (dates[0], 180)]
    assert calendar[dates[1]]["price"] == 230
    assert calendar[dates[3]]["price"] == 200


@pytest.mark.parametrize("nights, listing_tags, selected, eligible", [
    (6, ["Mike"], ["Mike"], False),
    (7, ["Mike"], ["Mike"], True),
    (14, ["Kurt"], ["Mike", "Kurt"], True),
    (15, ["Kurt"], ["Kurt"], False),
    (10, ["Kurt"], ["Mike"], False),
    (10, [], ["Mike", "Kurt"], False),
    (10, [], [], False),
    (10, ["Mike", "Kurt"], ["Kurt"], False),
])
def test_extension_filters_booked_nights_and_listing_tags(nights, listing_tags, selected, eligible):
    today = date(2030, 6, 10)
    checkout = today + timedelta(days=2)
    calls = []

    class Hostaway:
        async def reservation(self, _):
            return {
                "status": "modified",
                "listingMapId": 100,
                "arrivalDate": (checkout - timedelta(days=nights)).isoformat(),
                "departureDate": checkout.isoformat(),
                "listingTags": ["Mike"],
            }

        async def listing_details(self, _):
            return {"listingTags": listing_tags}

        async def finance_fields(self, _):
            return [{"name": "baseRate", "total": "1400"}]

        async def pricing_calendar(self, _, start, end):
            calls.append((start, end))
            return [{"date": start, "status": "available"}]

    db = DB(":memory:")
    manager = ExtensionPricing(SimpleNamespace(db=db, hostaway=Hostaway()))
    rules = {owner: dict(DEFAULTS, enabled=owner in selected, percent="10", min_nights=7, max_nights=14)
             for owner in ("Mike", "Kurt")}
    run(manager.start_extension(9, today, rules))
    assert bool(calls) == eligible


def test_extension_filter_settings_allow_blank_bounds_and_reject_reversed_range():
    form = {"extension_percent": "10", "extension_save": "00:45", "extension_restore": "04:00",
            "extension_min_nights": "", "extension_max_nights": "14", "extension_tag_mike": "on"}
    settings = validate_settings(form)
    assert (settings["min_nights"], settings["max_nights"]) == (None, 14)
    with pytest.raises(ValueError, match="Minimum stay length"):
        validate_settings(dict(form, extension_min_nights="15"))


def test_standalone_ingress_settings_persist(tmp_path):
    import re
    from fastapi.testclient import TestClient
    from guest_extension_pricing.app.main import create_app

    path = tmp_path / "extension.db"
    form = {"extension_percent": "15", "extension_save": "00:45", "extension_restore": "04:00",
            "extension_min_nights": "7", "extension_max_nights": "14", "owner": "Mike"}
    class Hostaway:
        async def close(self):
            pass

    with TestClient(create_app({}, path, None, hostaway=Hostaway())) as client:
        initial = client.get("/")
        assert initial.status_code == 200
        form["csrf"] = re.search(r'name="csrf" value="([^"]+)"', initial.text)[1]
        assert client.post("/settings", data=dict(form, csrf="invalid")).status_code == 403
        assert client.post("/settings", data=dict(form, extension_enabled="on")).status_code == 400
        assert client.post("/settings", data=form).status_code == 200
        for owner, percent in (("Mike", "10"), ("Kurt", "25")):
            response = client.post("/settings", data=dict(form, owner=owner, extension_percent=percent,
                                                           extension_min_nights="7" if owner == "Mike" else "3"))
            assert response.status_code == 200
            assert f'value="{percent}"' in response.text
            assert 'name="extension_tag_' not in response.text
    with TestClient(create_app({}, path, None, hostaway=Hostaway())) as client:
        response = client.get("/")
        assert 'name="extension_min_nights" value="7"' in response.text
        assert 'All homes' not in response.text
        assert 'name="extension_percent" value="10"' in response.text
        kurt = client.get("/?owner=Kurt").text
        assert 'name="extension_min_nights" value="3"' in kurt
        assert 'name="extension_percent" value="25"' in kurt


@pytest.mark.parametrize("reservation_id, external_guest, hour, minute, restore, credited", [
    (9, None, 1, 59, False, True),
    (9, None, 2, 0, False, False),
    (9, None, 3, 59, False, False),
    (9, None, 4, 1, True, True),
    (10, "requester", 1, 59, False, True),
    (10, "another-guest", 1, 59, False, False),
    (10, None, 1, 59, False, False),
])
def test_only_requesting_guest_bookings_in_price_window_get_credit(
    reservation_id, external_guest, hour, minute, restore, credited,
):
    from guest_extension_pricing.app.report import guest_key, reconcile_bookings, report_rows

    db = DB(":memory:")
    db.set_setting(SETTINGS_KEY, json.dumps({"enabled": True, "percent": "10"}))
    now = datetime(2030, 6, 10, 17, tzinfo=TZ)
    manager = ExtensionPricing(SimpleNamespace(
        db=db, now=lambda: now, settings=SimpleNamespace(hostaway_account_id="123"),
    ))
    db.execute(
        "INSERT INTO extension_rates(listing_id,night,rate,base_rate,reservation_id,guest_key) "
        "VALUES (100,'2030-06-12','110.00','100.00',9,?)",
        (guest_key({"channelId": 20, "guestExternalAccountId": "requester"}),),
    )
    config = dict(DEFAULTS, enabled=True)
    row, = db.query("SELECT * FROM extension_rates")
    blocked_day = {"status": "blocked", "price": 110}
    run(manager.apply_rate(row, blocked_day, "2030-06-10", "17:00", config))
    now = datetime(2030, 6, 11, 4 if restore else hour, 0 if restore else minute, tzinfo=TZ)
    if restore:
        row, = db.query("SELECT * FROM extension_rates")
        run(manager.apply_rate(row, blocked_day, "2030-06-11", "04:00", config))
        now = now.replace(minute=minute)
    row, = db.query("SELECT * FROM extension_rates")
    run(manager.apply_rate(row, {"status": "available", "price": 110},
                           "2030-06-11", now.strftime("%H:%M"), config))
    payload = {"object": "reservation", "event": "reservation.updated", "data": {
        "id": reservation_id, "accountId": 123, "listingMapId": 100, "status": "modified",
        "arrivalDate": "2030-06-12", "departureDate": "2030-06-14", "currency": "USD",
        "channelId": 20, "guestExternalAccountId": external_guest,
    }}
    manager.receive(payload)
    reconcile_bookings(db, now)
    manager.receive(payload)
    reconcile_bookings(db, now)
    rows, totals = report_rows(db)
    assert [row["rent_increase"] for row in rows] == (["10.00"] if credited else [])
    assert [str(total["rent_increase"]) for _, total in totals] == (["10.00"] if credited else [])
    assert db.query("SELECT tracking FROM extension_rates") == [{"tracking": 0}]


def test_previously_adjusted_night_cannot_be_adjusted_again_after_unblock():
    db = DB(":memory:")
    db.execute(
        "INSERT INTO extension_rates(listing_id,night,rate,applied,tracking) VALUES (100,'2030-06-11','110',1,0)"
    )

    class Hostaway:
        async def listing_details(self, _):
            return {"listingTags": ["Mike"]}

        async def reservation(self, _):
            return {"status": "new", "listingMapId": 100, "departureDate": "2030-06-11"}

        async def pricing_calendar(self, *args):
            return [
                {"date": "2030-06-11", "price": 110, "status": "blocked"},
                {"date": "2030-06-12", "price": 110, "status": "available"},
            ]

    manager = ExtensionPricing(SimpleNamespace(db=db, hostaway=Hostaway()))
    run(manager.start_extension(42, date(2030, 6, 10), {"Mike": dict(DEFAULTS, enabled=True, percent="10")}))
    assert db.query("SELECT rate,tracking FROM extension_rates") == [{"rate": "110", "tracking": 0}]


@pytest.mark.parametrize("base_rent, discount_fields", [
    ("980.00", []),
    ("1100.00", [
        {"name": "monthlyDiscount", "type": "discount", "total": "-110.00",
         "isIncludedInTotalPrice": 1},
        {"name": "couponDiscount", "type": "discount", "total": "-10.00"},
        {"name": "oldDiscount", "type": "discount", "total": "-50.00", "isDeleted": 1},
        {"name": "excludedDiscount", "type": "discount", "total": "-50.00",
         "isIncludedInTotalPrice": 0},
    ]),
])
@pytest.mark.parametrize("percent, expected", [
    (None, [("2030-06-12", "140.00")]),
    ("0", [("2030-06-12", "140.00")]),
    ("10", [("2030-06-12", "154.00"), ("2030-06-13", "154.00")]),
])
def test_stay_average_only_raises_nights_below_target(percent, expected, base_rent, discount_fields):
    class Hostaway:
        async def listing_details(self, _):
            return {"listingTags": ["Mike"]}

        async def reservation(self, _):
            return {"status": "new", "listingMapId": 100,
                    "arrivalDate": "2030-06-05", "departureDate": "2030-06-12"}

        async def finance_fields(self, _):
            return [{"name": "baseRate", "total": base_rent},
                    {"name": "cleaningFee", "total": "100.00"}, *discount_fields]

        async def pricing_calendar(self, *args):
            return [
                {"date": "2030-06-12", "price": 120, "status": "blocked"},
                {"date": "2030-06-13", "price": 140, "status": "blocked"},
                {"date": "2030-06-14", "price": 154, "status": "blocked"},
                {"date": "2030-06-15", "price": 160, "status": "blocked"},
                {"date": "2030-06-16", "price": 99, "status": "available"},
            ]

    db = DB(":memory:")
    manager = ExtensionPricing(SimpleNamespace(db=db, hostaway=Hostaway()))
    config = dict(DEFAULTS, enabled=True, use_stay_average=True, percent=percent or "0")
    run(manager.start_extension(9, date(2030, 6, 10), {
        "Mike": config, "Kurt": dict(DEFAULTS, enabled=True, percent="30"),
    }))
    rows = db.query("SELECT night,rate,stay_average_rate,owner FROM extension_rates ORDER BY night")
    assert [(row["night"], row["rate"]) for row in rows] == expected
    assert all(row["stay_average_rate"] == "140.00" and row["owner"] == "Mike" for row in rows)
    row = db.query("SELECT * FROM extension_rates ORDER BY night")[0]
    run(manager.apply_rate(row, {"price": 170, "status": "blocked"}, "2030-06-10", "18:00", config))
    assert db.query("SELECT applied FROM extension_rates WHERE night=?", (row["night"],)) == [{"applied": 0}]


def test_ledger_compares_average_only_with_final_price():
    from decimal import Decimal

    from guest_extension_pricing.app.report import report_rows

    db = DB(":memory:")
    for night, base, average, final, increase in (
        ("2030-06-11", "120", "140", "154", "34"),
        ("2030-06-12", "150", "140", "154", "4"),
        ("2030-06-13", "120", None, "132", "12"),
    ):
        db.execute(
            "INSERT INTO extension_rates(listing_id,night,base_rate,stay_average_rate,rate,owner) VALUES (100,?,?,?,?,?)",
            (night, base, average, final, "Mike" if night.endswith("11") else "Kurt"),
        )
        db.execute(
            "INSERT INTO extension_booked_nights VALUES (100,?,9,'USD',?,?)",
            (night, final, increase),
        )
    rows, totals = report_rows(db)
    assert [row["average_only"] for row in rows] == [None, Decimal("0.00"), Decimal("20.00")]
    assert dict(totals)["USD"]["average_only"] == Decimal("20.00")
    assert dict(totals)["USD"]["rent_increase"] == Decimal("50.00")
    mike, mike_totals = report_rows(db, "Mike")
    kurt, kurt_totals = report_rows(db, "Kurt")
    assert len(mike) == 1 and dict(mike_totals)["USD"]["rent_increase"] == Decimal("34")
    assert len(kurt) == 2 and dict(kurt_totals)["USD"]["rent_increase"] == Decimal("16")


def test_link_reuses_stay_webhook_and_preserves_primary_delivery():
    import httpx

    from app.ha import HAClient
    from guest_extension_pricing.app.main import link_stay_webhook

    original_action = {"action": "hassio.addon_stdin", "data": {
        "addon": "123456ab_stay_automation", "input": "{{ trigger.json | tojson }}",
    }}
    config = {"triggers": [{"trigger": "webhook", "webhook_id": "shared"}],
              "actions": [original_action]}
    writes = []

    def handle(request):
        if request.url.path == "/addons/self/info":
            return httpx.Response(200, json={"data": {"slug": "123456ab_guest_extension_pricing"}})
        if request.method == "POST":
            updated = json.loads(request.content)
            config.update(updated)
            writes.append(updated)
            return httpx.Response(200, json={})
        return httpx.Response(200, json=config)

    async def exercise():
        async with httpx.AsyncClient(base_url="http://supervisor/core", transport=httpx.MockTransport(handle)) as client:
            assert await link_stay_webhook(client) == "shared"
            assert await link_stay_webhook(client) == "shared"
            assert len(writes) == 1
            assert writes[0]["triggers"] == [{"trigger": "webhook", "webhook_id": "shared"}]
            primary, forward = writes[0]["actions"]
            assert primary == original_action
            assert forward["data"]["addon"] == "123456ab_guest_extension_pricing"
            assert forward["continue_on_error"] is True
            ha = HAClient("http://supervisor/core", "", http=client)
            await ha.create_webhook_automation("shared", "123456ab_stay_automation")
            assert writes[-1]["actions"] == [primary, forward]

    run(exercise())


def test_extension_pricing_uses_stay_automation_rules_and_webhook(syncer):
    from fastapi.testclient import TestClient
    from app.web import create_app

    client = TestClient(create_app(syncer))
    initial = client.get("/extension-pricing?owner=Mike").text
    assert 'name="extension_percent" value="0"' in initial
    assert "Import pricing data" not in initial
    form = {"owner": "Mike", "extension_percent": "10", "extension_enabled": "on",
            "extension_save": "00:45", "extension_restore": "04:00"}
    assert client.post("/extension-pricing-save", data=form, follow_redirects=False).status_code == 303
    assert 'name="extension_percent" value="10"' in client.get("/extension-pricing?owner=Mike").text
    assert 'name="extension_percent" value="0"' in client.get("/extension-pricing?owner=Kurt").text

    payload = {"object": "conversationMessage", "event": "message.received", "data": {
        "accountId": syncer.settings.hostaway_account_id, "id": 5, "reservationId": 9,
        "isIncoming": 1, "body": "Can we add another night?",
    }}
    assert run(syncer.handle_webhook(payload)) == []
    assert syncer.db.one("SELECT reservation_id FROM extension_messages WHERE id=5") == {"reservation_id": 9}


@pytest.mark.parametrize("barrier, expected_count", [(None, 7), ("reserved", 5), ("pending", 5)])
def test_open_night_markups_stop_at_first_barrier_or_seven_nights(barrier, expected_count):
    from app.db import DB
    from app.extension_pricing import ExtensionPricing
    from app.extension_pricing import extension_intent as integrated_extension_intent
    assert integrated_extension_intent("I wanted to ask you was the place available for Monday?")
    assert not integrated_extension_intent("Was the pool available for Monday?")
    checkout = date(2030, 6, 12)
    dates = [(checkout + timedelta(days=i)).isoformat() for i in range(9)]
    calendar = {night: {"date": night, "status": "available", "price": 200} for night in dates}
    calendar[dates[1]]["status"] = "blocked"
    if barrier:
        calendar[dates[5]]["status"] = barrier

    class Hostaway:
        async def reservation(self, _):
            return {"status": "new", "listingMapId": 100, "departureDate": dates[0]}

        async def listing_details(self, _):
            return {"listingTags": ["Mike"]}

        async def pricing_calendar(self, _, first, last):
            return [dict(day) for night, day in calendar.items() if first <= night <= last]

    db = DB(":memory:")
    manager = ExtensionPricing(SimpleNamespace(db=db, hostaway=Hostaway()))
    config = dict(DEFAULTS, enabled=True, percent="10")
    run(manager.start_extension(9, checkout, {"Mike": config}))
    assert db.query("SELECT night,rate FROM extension_rates ORDER BY night") == [
        {"night": night, "rate": "220.00"} for night in dates[:expected_count]
    ]

    calendar[dates[2]]["status"] = "pending"
    row, = db.query("SELECT * FROM extension_rates WHERE night=?", (dates[2],))
    assert run(manager.apply_rate(row, calendar[dates[2]], dates[0], "04:00", config)) is False
    assert db.query("SELECT night FROM extension_rates WHERE tracking=1 ORDER BY night") == [
        {"night": night} for night in dates[:2]
    ]


def test_integrated_extension_pricing_releases_owned_hold_and_markup_at_checkout():
    from app.db import DB
    from app.extension_pricing import ExtensionPricing

    now = datetime(2030, 6, 12, 9, 59, tzinfo=TZ)
    departure = now.date().isoformat()
    next_night = (now.date() + timedelta(days=1)).isoformat()
    calendar = {
        night: {"date": night, "status": "available", "isAvailable": 1, "price": 200, "note": ""}
        for night in (departure, next_night)
    }

    class Hostaway:
        async def reservation(self, reservation_id):
            return {"status": "modified", "listingMapId": 100, "departureDate": departure, "checkOutTime": 10}

        async def pricing_calendar(self, listing, first, last):
            return [dict(day) for night, day in calendar.items() if first <= night <= last]

        async def apply_calendar_intervals(self, listing, intervals):
            for item in intervals:
                day = calendar[item["startDate"]]
                day.update({key: value for key, value in item.items() if key not in ("startDate", "endDate")})
                day["status"] = "available" if day["isAvailable"] else "blocked"

    db = DB(":memory:")
    service = ExtensionPricing(SimpleNamespace(
        db=db, hostaway=Hostaway(), now=lambda: now, settings=SimpleNamespace(default_checkout_hour=10),
    ))
    cutoff = now.replace(hour=10, minute=0)
    for night in calendar:
        db.execute(
            "INSERT INTO extension_rates(listing_id,night,rate,base_rate,reservation_id,checkout_night,owner) "
            "VALUES(100,?,'220','200',9,?,'Kurt')",
            (night, departure),
        )
    calendar[departure]["price"] = 220
    calendar[next_night]["price"] = 209  # A newer PriceLabs rate.
    db.execute("INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES (100,'Test home','Kurt')")
    db.set_setting("extension_live_calendar", "1")
    run(service.hold_checkout(100, 9, departure, cutoff, owner="Kurt"))
    assert calendar[departure]["isAvailable"] == 1
    assert not db.query("SELECT * FROM extension_checkout_holds")
    db.set_setting("extension_live_calendar", "0")
    run(service.backfill_checkout_holds(now, {"Kurt": {"enabled": True}}))
    assert calendar[departure]["isAvailable"] == 0
    held_day = calendar[departure].copy()
    calendar[departure].update(isAvailable=1, status="available", note="")
    run(service.hold_checkout(100, 9, departure, cutoff, owner="Kurt"))
    assert calendar[departure]["isAvailable"] == 1
    calendar[departure].update(held_day)
    assert run(service.expire_at_checkout(now)) == set()
    assert calendar[departure]["price"] == 220
    assert run(service.expire_at_checkout(cutoff)) == {(100, 9)}
    assert calendar[departure]["price"] == 200
    assert calendar[departure]["isAvailable"] == 1
    assert calendar[next_night]["price"] == 209
    assert not db.query("SELECT * FROM extension_checkout_holds")
    assert not db.query("SELECT * FROM extension_rates WHERE tracking=1")


def test_portfolio_refresh_lowers_old_markup_and_preserves_changed_calendar_rate():
    import asyncio

    from app.db import DB
    from app.extension_pricing import ExtensionPricing

    rates = {100: 110, 200: 107}
    writes = []

    class Hostaway:
        async def reservation(self, reservation_id):
            return {"status": "new", "listingMapId": reservation_id * 100,
                    "arrivalDate": "2030-05-13", "departureDate": "2030-06-12"}

        async def finance_fields(self, _):
            return [{"name": "baseRate", "total": 3000},
                    {"name": "monthlyDiscount", "type": "discount", "total": -300}]

        async def pricing_calendar(self, listing, first, last):
            assert first == last == "2030-06-12"
            return [{"date": first, "price": rates[listing], "status": "blocked"}]

        async def apply_calendar_intervals(self, listing, intervals):
            writes.append(listing)
            rates[listing] = intervals[0]["price"]

    db = DB(":memory:")
    db.set_setting(SETTINGS_KEY, json.dumps({"owners": {
        owner: dict(DEFAULTS, enabled=True, use_stay_average=True, percent="10")
        for owner in ("Kurt", "Mike")
    }}))
    for listing, reservation_id, owner in ((100, 1, "Kurt"), (200, 2, "Mike")):
        db.execute(
            "INSERT INTO extension_rates(listing_id,night,rate,base_rate,applied,snapshot_rate,"
            "reservation_id,owner,use_stay_average,checkout_night) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (listing, "2030-06-12", "110", "95", 1, "110", reservation_id, owner, 1, "2030-06-12"),
        )
    manager = ExtensionPricing(SimpleNamespace(
        db=db, hostaway=Hostaway(), extension_calendar_lock=asyncio.Lock(),
        settings=SimpleNamespace(default_checkout_hour=10),
        now=lambda: datetime(2030, 6, 11, 12, tzinfo=TZ),
    ))
    rows, token = run(manager.refresh_preview())
    assert [row["status"] for row in rows] == ["Ready", "Calendar price changed"]
    assert writes == []
    rates[100] = 115
    rows, _ = run(manager.apply_refresh(token))
    assert rows[0]["status"] == "Calendar price changed"
    assert writes == []
    rates[100] = 110
    _, token = run(manager.refresh_preview())
    rows, _ = run(manager.apply_refresh(token))
    assert [row["status"] for row in rows] == ["Updated", "Calendar price changed"]
    assert rates == {100: 99, 200: 107}
    assert writes == [100]
    assert db.one("SELECT rate,snapshot_rate,stay_average_rate FROM extension_rates WHERE listing_id=100") == {
        "rate": "99.00", "snapshot_rate": "99.00", "stay_average_rate": "90.00",
    }


@pytest.mark.parametrize("checkout,outlook,hold_end,rebuild", [
    ("2030-06-10", "declined", None, False),
    ("2030-06-10", "considering", None, False),
    ("2030-06-10", "requested", date(2030, 6, 15), True),
    ("2030-06-15", "confirmed", date(2030, 6, 20), True),
])
def test_checkout_change_rebuild_requires_evidence_beyond_new_checkout(
        monkeypatch, checkout, outlook, hold_end, rebuild):
    import asyncio
    from contextlib import nullcontext

    import httpx

    from app import extension_preview
    from app.db import DB
    from app.extension_pricing import ExtensionPricing

    class Hostaway:
        async def reservation(self, rid):
            return {"id": rid, "status": "modified", "listingMapId": 100,
                    "arrivalDate": "2030-06-01", "departureDate": checkout}

    async def review(_, client, row):
        row.update(departure_date=checkout, extension_status=outlook)
        if hold_end is not None:
            row["hold_end"] = hold_end

    monkeypatch.setattr(extension_preview, "review_reservation", review)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: nullcontext())
    db = DB(":memory:")
    db.execute(
        "INSERT INTO reservations(id,listing_id,guest_name,status,active,arrival_date,departure_date,"
        "check_in_at,check_out_at,updated_at) VALUES (9,100,'Guest','modified',1,'2030-06-01',?,"
        "'2030-06-01T16:00:00-04:00',?,CURRENT_TIMESTAMP)", (checkout, f"{checkout}T10:00:00-04:00"),
    )
    db.execute(
        "INSERT INTO extension_rates(listing_id,night,rate,reservation_id,checkout_night) "
        "VALUES (100,'2030-06-12','135',9,'2030-06-12')",
    )
    now = datetime(2030, 6, 8, 12, tzinfo=TZ)
    pricing = ExtensionPricing(SimpleNamespace(
        db=db, hostaway=Hostaway(), extension_calendar_lock=asyncio.Lock(), now=lambda: now,
        settings=SimpleNamespace(default_checkout_hour=10, extension_ai_api_key="testing"),
    ))
    actions = []

    async def release(listing, rid, old, hold):
        actions.append(("release", listing, rid, old))
        db.execute("UPDATE extension_rates SET tracking=0")

    async def start(rid, today, rules, *, clock, expected_checkout):
        actions.append(("start", rid, expected_checkout.isoformat()))

    monkeypatch.setattr(pricing, "release_checkout", release)
    monkeypatch.setattr(pricing, "start_extension", start)
    assert run(pricing.review_changed_checkouts(now, {})) == {(100, 9)}
    assert actions == [("release", 100, 9, "2030-06-12")] + ([("start", 9, checkout)] if rebuild else [])
    assert run(pricing.review_changed_checkouts(now, {})) == set()


def test_refresh_preview_includes_mike_holds_and_calendar_rates():
    from app.db import DB
    from app.extension_pricing import ExtensionPricing

    class Hostaway:
        async def pricing_calendar(self, listing, first, last):
            return [{"date": first, "status": "blocked", "price": 95}]

        async def reservation(self, rid):
            return {"listingMapId": 200, "status": "new",
                    "arrivalDate": "2030-05-13", "departureDate": "2030-06-12"}

        async def finance_fields(self, rid):
            return [{"name": "baseRate", "total": 3000},
                    {"type": "discount", "name": "monthlyDiscount", "total": -300}]

    db = DB(":memory:")
    db.set_setting(SETTINGS_KEY, json.dumps({"owners": {"Mike": dict(DEFAULTS, enabled=True, use_stay_average=True, percent="10")}}))
    db.execute("INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES (200,'Mike home','Mike')")
    db.execute(
        "INSERT INTO extension_live_holds(listing_id,night,reservation_id,marker,original_note,hold_label) "
        "VALUES (200,'2030-06-12',9,'marker','','Guest extension hold')"
    )
    db.execute(
        "INSERT INTO extension_rates(listing_id,night,reservation_id,rate,owner) "
        "VALUES (200,'2030-06-13',9,'150','Mike')"
    )
    pricing = ExtensionPricing(SimpleNamespace(
        db=db, hostaway=Hostaway(), settings=SimpleNamespace(default_checkout_hour=10), now=lambda: datetime(2030, 6, 11, 12, tzinfo=TZ),
    ))
    rows, _ = run(pricing.refresh_preview())
    assert {(row["night"], row["owner"], row["status"]) for row in rows} == {
        ("2030-06-12", "Mike", "Proposed rate only"),
        ("2030-06-13", "Mike", "Uses calendar-rate pricing"),
    }
    proposed = next(row for row in rows if row["night"] == "2030-06-12")
    assert proposed["current"] == "95"
    assert proposed["target"] == "99.00"
    assert db.query("SELECT night FROM extension_rates") == [{"night": "2030-06-13"}]


def test_vrbo_average_removes_original_markup_and_counts_the_monthly_discount_once():
    from decimal import Decimal

    from app.extension_pricing import ExtensionPricing

    class Hostaway:
        async def finance_fields(self, _):
            return [
                {"name": "baseRate", "total": "3450.00"},
                {"name": "monthlyDiscount", "type": "discount", "total": "-345.00"},
                {"name": "cleaningFee", "total": "170.00"},
            ]

    pricing = ExtensionPricing(SimpleNamespace(
        db=DB(":memory:"), hostaway=Hostaway(),
        settings=SimpleNamespace(extension_booking_markups='{"42": 15}'),
    ))
    reservation = {"channelName": "Vrbo", "monthlyDiscount": -345}
    assert run(pricing.booked_stay_average(42, 30, reservation)) == Decimal("90")
    assert run(pricing.booked_stay_average(43, 30, reservation)) == Decimal("90")
    assert run(pricing.booked_stay_average(43, 30, {"channelName": "Airbnb"})) == Decimal("90")


def test_night_seven_uses_fresh_average_after_pricelabs():
    import asyncio

    from app.db import DB
    from app.extension_pricing import ExtensionPricing

    checkout = date(2030, 6, 12)
    nights = [(checkout + timedelta(days=i)).isoformat() for i in range(7)]
    calendar = {night: {"date": night, "price": 150, "status": "blocked"} for night in nights}
    finance_calls = []

    class Hostaway:
        async def reservation(self, _):
            return {"status": "new", "listingMapId": 100, "arrivalDate": "2030-06-02",
                    "departureDate": nights[0]}

        async def listing_details(self, _):
            return {"listingTags": ["Mike"]}

        async def finance_fields(self, _):
            finance_calls.append(rent)
            return [{"name": "baseRate", "total": rent}]

        async def pricing_calendar(self, _, first, last):
            return [dict(calendar[night]) for night in nights if first <= night <= last]

        async def apply_calendar_intervals(self, _, intervals):
            for row in intervals:
                calendar[row["startDate"]]["price"] = row["price"]

    rent = 1000
    db = DB(":memory:")
    db.set_setting("extension_checkout_holds_backfilled", "1")
    config = dict(DEFAULTS, enabled=True, use_stay_average=True, percent="10")
    db.set_setting(SETTINGS_KEY, json.dumps({"owners": {"Mike": config}}))
    now = datetime(2030, 6, 11, 4, tzinfo=TZ)
    manager = ExtensionPricing(SimpleNamespace(
        db=db, hostaway=Hostaway(), now=lambda: now, extension_calendar_lock=asyncio.Lock(),
    ))
    run(manager.start_extension(42, now.date(), {"Mike": config}))
    assert db.one("SELECT rate FROM extension_rates WHERE night=?", (nights[-1],))["rate"] == "150"
    rent = 1200
    calendar[nights[-1]]["price"] = 115
    run(manager.tick())
    assert calendar[nights[-1]]["price"] == 132
    assert calendar[nights[0]]["price"] == 150
    assert finance_calls == [1000, 1200]


def test_disabling_owner_clears_owned_markup_and_preserves_newer_rates():
    from app.db import DB
    from app.extension_pricing import ExtensionPricing
    from types import SimpleNamespace

    departure = "2030-06-12"
    next_night = "2030-06-13"
    rates = {(100, departure): 220, (100, next_night): 209, (200, departure): 220}

    class Hostaway:
        async def pricing_calendar(self, listing, first, last):
            return [{"date": first, "price": rates[listing, first], "status": "blocked"}]

        async def apply_calendar_intervals(self, listing, intervals):
            for item in intervals:
                rates[listing, item["startDate"]] = item["price"]

    db = DB(":memory:")
    for (listing, night) in rates:
        db.execute(
            "INSERT INTO extension_rates(listing_id,night,rate,base_rate,reservation_id,checkout_night,owner) "
            "VALUES(?,?,'220','200',9,?,?)",
            (listing, night, departure, "Mike" if listing == 100 else "Kurt"),
        )
    service = ExtensionPricing(SimpleNamespace(db=db, hostaway=Hostaway()))
    rules = {"Mike": {"enabled": False}, "Kurt": {"enabled": True}}
    run(service.release_disabled_pricing(rules, "2030-06-11"))
    run(service.release_disabled_pricing(rules, "2030-06-11"))

    assert rates == {(100, departure): 200, (100, next_night): 209, (200, departure): 220}
    assert db.query("SELECT listing_id FROM extension_rates WHERE tracking=1") == [{"listing_id": 200}]
