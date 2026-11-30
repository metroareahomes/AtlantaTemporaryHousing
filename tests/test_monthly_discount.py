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
        self.stays = [{
            "id": "1", "listingMapId": str(LISTING_ID), "status": "new",
            "arrivalDate": "2030-01-02", "departureDate": "2030-01-22",
        }]

    async def reservations(self, since, *, listing_id):
        assert listing_id == LISTING_ID
        return self.stays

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
    settings = SimpleNamespace(bentley_monthly_discount_pilot=True,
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
    hostaway.stays[0].update(status="modified", departureDate="2030-02-10")
    syncer.time = datetime(2030, 2, 10, 9, 59, tzinfo=TZ)
    asyncio.run(reconcile_monthly_discount(syncer))
    assert hostaway.events == [1, "export"]
    syncer.time = syncer.time.replace(hour=10, minute=0)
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
