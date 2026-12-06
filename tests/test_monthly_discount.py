import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.db import DB
from app.monthly_discount import LISTING_ID, reconcile_monthly_discount

TZ = ZoneInfo("America/New_York")


class Hostaway:
    def __init__(self):
        self.rate = .90
        self.events = []
        self.fail_export = False
        self.logs = []
        self.stays = [{
            "id": "1", "listingMapId": str(LISTING_ID), "status": "new",
            "arrivalDate": "2030-01-02", "departureDate": "2030-01-22",
        }]

    async def reservations(self, since, *, listing_id):
        assert listing_id == LISTING_ID
        return self.stays

    async def reservation_logs(self, reservation_id):
        assert reservation_id == 1
        return self.logs

    async def monthly_discount_multiplier(self, listing_id):
        assert listing_id == LISTING_ID
        return self.rate

    async def set_monthly_discount_multiplier(self, listing_id, multiplier):
        assert listing_id == LISTING_ID
        self.rate = multiplier
        self.events.append(multiplier)

    async def export_listing_to_airbnb(self, listing_id):
        assert listing_id == LISTING_ID
        if self.fail_export:
            raise RuntimeError("temporary error")
        self.events.append("export")


def pilot():
    settings = SimpleNamespace(bentley_monthly_discount_pilot=True, portfolio_monthly_discount=False,
                               default_checkin_hour=15, default_checkout_hour=10)
    syncer = SimpleNamespace(db=DB(":memory:"), hostaway=Hostaway(), tz=TZ,
                             settings=settings, time=datetime(2030, 1, 2, 14, tzinfo=TZ))
    syncer.now = lambda: syncer.time
    return syncer


def test_short_stay_remains_ineligible_through_extension_and_restores_at_checkout():
    syncer = pilot()
    hostaway = syncer.hostaway
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == []
    syncer.time = syncer.time.replace(hour=15)
    asyncio.run(reconcile_monthly_discount(syncer))
    syncer.time = datetime(2030, 1, 22, 12, 4, tzinfo=TZ)
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == [1, "export"]
    hostaway.stays[0].update(status="modified", departureDate="2030-02-10")
    syncer.time = datetime(2030, 2, 10, 9, 59, tzinfo=TZ)
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == [1, "export"]
    syncer.time = syncer.time.replace(hour=10, minute=0)
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == [1, "export"]
    syncer.time = datetime(2030, 2, 11, 10, 59, tzinfo=TZ)
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == [1, "export"]
    syncer.time = syncer.time.replace(hour=11, minute=0)
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == [1, "export", .90, "export"]


def test_failed_export_retries_without_rewriting_rate_and_cancelled_stay_restores():
    syncer = pilot()
    syncer.time = syncer.time.replace(hour=16)
    syncer.hostaway.fail_export = True
    with pytest.raises(RuntimeError, match="temporary error"):
        asyncio.run(reconcile_monthly_discount(syncer))
    syncer.hostaway.fail_export = False
    asyncio.run(reconcile_monthly_discount(syncer))
    syncer.hostaway.stays[0]["status"] = "cancelled"
    asyncio.run(reconcile_monthly_discount(syncer))
    assert syncer.hostaway.events == [1, "export", .90, "export"]


@pytest.mark.parametrize("status,departure", [("new", "2030-02-01"), ("modified", "2030-01-22")])
def test_qualifying_or_unknown_original_stay_does_not_pause(status, departure):
    syncer = pilot()
    syncer.time = syncer.time.replace(hour=16)
    syncer.hostaway.stays[0].update(status=status, departureDate=departure)
    asyncio.run(reconcile_monthly_discount(syncer))
    assert syncer.hostaway.events == []


def test_existing_modified_stays_are_classified_from_original_dates():
    for original_departure, expected in (("2030-01-22", [1, "export"]), ("2030-02-10", [])):
        syncer = pilot()
        syncer.time = syncer.time.replace(hour=16)
        syncer.hostaway.stays[0].update(status="modified", departureDate="2030-02-02")
        syncer.hostaway.logs = [
            {"source": "reservation", "updatedField": "departureDate", "previousValue": original_departure,
             "newValue": "2030-02-02"},
            {"source": "reservation", "updatedField": "status", "previousValue": "pending", "newValue": "new"},
            {"source": "reservation", "updatedField": "departureDate", "previousValue": "2030-04-15",
             "newValue": original_departure},
        ]
        asyncio.run(reconcile_monthly_discount(syncer))
        assert syncer.hostaway.events == expected


def test_client_updates_only_the_monthly_discount_and_requests_airbnb_export():
    import json

    import httpx

    from app.hostaway import HostawayClient

    calls = []

    def respond(request):
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        if request.method == "GET":
            return httpx.Response(200, json={"status": "success", "result": {
                "id": str(LISTING_ID), "monthlyDiscount": 0.90,
            }})
        return httpx.Response(200, json={"status": "success"})

    async def run():
        async with httpx.AsyncClient(base_url="https://api.hostaway.com/v1",
                                     transport=httpx.MockTransport(respond)) as http:
            client = HostawayClient("account", "secret", load_token=lambda: "token", http=http)
            assert await client.monthly_discount_multiplier(LISTING_ID) == 0.90
            await client.set_monthly_discount_multiplier(LISTING_ID, 1.0)
            await client.export_listing_to_airbnb(LISTING_ID)

    asyncio.run(run())
    assert calls == [
        ("GET", f"/v1/listings/{LISTING_ID}", None),
        ("PUT", f"/v1/listings/{LISTING_ID}", {"monthlyDiscount": 1.0}),
        ("POST", f"/v1/listings/{LISTING_ID}/export/airbnb", None),
    ]


def test_portfolio_pauses_only_owned_listings_and_restores_each_independently():
    from app.monthly_discount import STATE_KEY, STATE_PREFIX

    syncer = pilot()
    syncer.settings.portfolio_monthly_discount = True
    syncer.time = syncer.time.replace(hour=16)
    for listing, owner in ((LISTING_ID, "Kurt"), (42, "Mike"), (43, "Mike"), (99, "")):
        syncer.db.execute("INSERT INTO properties (name, hostaway_listing_id, owner_scope) VALUES (?, ?, ?)",
                          (str(listing), listing, owner))

    class Portfolio(Hostaway):
        rates = {LISTING_ID: 1, 42: .90, 43: .85, 99: .90}
        owners = {42: "Mike", 43: "Mike", 99: ""}

        async def reservations(self, since, *, arriving_by):
            assert arriving_by == "2030-01-02"
            return self.stays

        async def listing_details(self, listing_id):
            return {"listingTags": [self.owners[listing_id]]}

        async def monthly_discount_multiplier(self, listing_id):
            return self.rates[listing_id]

        async def set_monthly_discount_multiplier(self, listing_id, multiplier):
            self.rates[listing_id] = multiplier
            self.events.append((listing_id, multiplier))

        async def export_listing_to_airbnb(self, listing_id):
            self.events.append((listing_id, "export"))

    hostaway = syncer.hostaway = Portfolio()
    short_stay = hostaway.stays[0]
    hostaway.stays += [
        dict(short_stay, id=str(listing), listingMapId=str(listing)) for listing in (42, 43, 99)
    ]
    syncer.db.set_setting(STATE_KEY, "paused")
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == [(42, 1)]
    assert syncer.db.get_setting(f"{STATE_PREFIX}{LISTING_ID}") == "paused"

    hostaway.stays[1]["status"] = "cancelled"
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == [(42, 1), (42, .90)]
    assert hostaway.rates == {LISTING_ID: 1, 42: .90, 43: .85, 99: .90}

    hostaway.stays[0]["status"] = "cancelled"
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events[-2:] == [(LISTING_ID, .90), (LISTING_ID, "export")]


def test_bulk_copy_repair_registers_existing_zero_and_restores_only_verified_listings():
    from app.monthly_discount import REPAIR_PREFIX, STATE_PREFIX

    syncer = pilot()
    syncer.settings.portfolio_monthly_discount = True
    syncer.settings.bentley_monthly_discount_pilot = False
    syncer.time = syncer.time.replace(hour=16)
    for listing in (41, 42, 43, 44):
        syncer.db.execute("INSERT INTO properties (name, hostaway_listing_id, owner_scope) VALUES (?, ?, ?)",
                          (str(listing), listing, "Mike"))

    class Portfolio(Hostaway):
        rates = {41: 1, 42: 1, 43: 1, 44: .85}

        async def reservations(self, since, *, arriving_by):
            return self.stays

        async def listing_details(self, listing_id):
            return {"listingTags": ["Mike"]}

        async def monthly_discount_multiplier(self, listing_id):
            return self.rates[listing_id]

        async def set_monthly_discount_multiplier(self, listing_id, multiplier):
            self.rates[listing_id] = multiplier
            self.events.append((listing_id, multiplier))

    hostaway = syncer.hostaway = Portfolio()
    hostaway.stays = [
        dict(hostaway.stays[0], listingMapId="41", id="2"),
        dict(hostaway.stays[0], listingMapId="43", id="1", status="modified"),
    ]
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == [(42, .90)]
    assert syncer.db.get_setting(f"{STATE_PREFIX}41") == "paused"
    assert syncer.db.get_setting(f"{REPAIR_PREFIX}43") is None
    assert hostaway.rates == {41: 1, 42: .90, 43: 1, 44: .85}

    hostaway.stays[0]["status"] = "cancelled"
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == [(42, .90), (41, .90)]
    assert syncer.db.get_setting(f"{STATE_PREFIX}41") == ""

    hostaway.rates[42] = 1
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.rates[42] == 1  # The one-time repair does not overwrite a later edit.


def test_checkout_restores_tracked_discount_when_hostaway_returns_null():
    syncer = pilot()
    syncer.time = syncer.time.replace(hour=15)
    asyncio.run(reconcile_monthly_discount(syncer))

    syncer.hostaway.rate = None
    syncer.time = datetime(2030, 1, 23, 11, tzinfo=TZ)
    asyncio.run(reconcile_monthly_discount(syncer))
    asyncio.run(reconcile_monthly_discount(syncer))

    assert syncer.hostaway.events == [1, "export", .90, "export"]


@pytest.mark.parametrize("discount_fields", [{"monthlyDiscount": None}, {}])
def test_client_distinguishes_null_discount_from_missing_field(discount_fields):
    import httpx

    from app.hostaway import HostawayClient, HostawayError

    def respond(request):
        return httpx.Response(200, json={"status": "success", "result": {
            "id": str(LISTING_ID), **discount_fields,
        }})

    async def run():
        async with httpx.AsyncClient(base_url="https://api.hostaway.com/v1",
                                     transport=httpx.MockTransport(respond)) as http:
            client = HostawayClient("account", "secret", load_token=lambda: "token", http=http)
            if discount_fields:
                assert await client.monthly_discount_multiplier(LISTING_ID) is None
            else:
                with pytest.raises(HostawayError, match="Could not verify"):
                    await client.monthly_discount_multiplier(LISTING_ID)

    asyncio.run(run())
