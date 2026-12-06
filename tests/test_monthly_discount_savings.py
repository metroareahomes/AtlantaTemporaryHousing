import asyncio
from datetime import timezone
from types import SimpleNamespace

import pytest

from app.db import DB
from app.monthly_discount_savings import estimated_savings, update_monthly_discount_savings


def reservation_logs():
    return [
        {"source": "reservation", "updatedField": "departureDate", "previousValue": "2026-12-10",
         "newValue": "2026-12-18", "insertedOn": "2026-12-01 18:00:00", "listingMapId": 42},
        {"source": "reservation", "updatedField": "status", "previousValue": "pending",
         "newValue": "new", "insertedOn": "2026-11-19 18:00:00"},
    ]


@pytest.mark.parametrize("paused, expected", [(True, 30000), (False, None)])
def test_ledger_backfills_only_verified_pauses_and_deduplicates(paused, expected):
    db = DB(":memory:")
    db.execute("INSERT INTO properties (id,name,hostaway_listing_id,owner_scope) VALUES (1,'Home',42,'Mike')")
    db.execute("""
        INSERT INTO reservations (id,listing_id,status,active,arrival_date,departure_date,
                                  check_in_at,check_out_at,updated_at)
        VALUES (99,42,'modified',1,'2026-11-20','2026-12-18','2026-11-20','2026-12-18','2026-12-01')
    """)
    if paused:
        db.execute("""
          INSERT INTO events (at,level,kind,message)
          VALUES ('2026-11-29T22:00:00+00:00','info','pricing.monthly_discount',
                  'Listing 42: monthly discount paused at 0%.')
        """)

    def log_extension():
        db.execute("""
          INSERT INTO events (at,level,kind,property_id,reservation_id,message)
          VALUES ('2026-12-01T18:00:03+00:00','info','reservation.extended',1,99,'extended')
        """)

    class Hostaway:
        calls = 0

        async def reservation(self, reservation_id):
            self.calls += 1
            return {"id": reservation_id, "listingMapId": 42, "channelName": "Airbnb", "currency": "USD",
                    "status": "modified", "arrivalDate": "2026-11-20", "departureDate": "2026-12-18",
                    "guestName": "Sample Guest"}

        async def reservation_logs(self, reservation_id):
            return reservation_logs()

        async def finance_fields(self, reservation_id):
            return [{"name": "baseRate", "total": "3000"}, {"name": "cleaningFee", "total": "200"}]

    syncer = SimpleNamespace(db=db, hostaway=Hostaway(), tz=timezone.utc)
    log_extension()
    asyncio.run(update_monthly_discount_savings(syncer))
    log_extension()
    asyncio.run(update_monthly_discount_savings(syncer))
    rows = db.query("SELECT owner, guest, alteration_date, savings_cents FROM monthly_discount_savings")
    assert rows == [{"owner": "Mike", "guest": "Sample Guest", "alteration_date": "2026-12-01",
                     "savings_cents": expected}]
    assert syncer.hostaway.calls == (1 if paused else 2)


def test_estimate_excludes_reservations_with_a_monthly_discount_already_applied():
    assert estimated_savings([{"name": "baseRate", "total": "3000"},
                              {"name": "monthlyDiscount", "total": "-300"}]) is None
