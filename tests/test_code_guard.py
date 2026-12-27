import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.code_guard import CodeGuard, sent_codes
from app.config import Settings
from app.db import DB
from app.locks import LockManager, DEFAULTS, desired_codes
from app.sync import Syncer

NOW = datetime(2030, 1, 10, 17, tzinfo=ZoneInfo("America/New_York"))
SETTINGS = Settings("123", "test", "http://ha", "test", ":memory:", False)


def booking(code="4821", **kw):
    return dict(id=10, accountId=123, listingMapId=100, status="new", guestName="Test Guest",
                arrivalDate="2030-01-10", departureDate="2030-01-15", checkInTime=16,
                checkOutTime=10, doorCode=code) | kw


def message(body="Your front door code is: 4821", **kw):
    return dict(id=1, accountId=123, reservationId=10, listingMapId=100,
                status="sent", isIncoming=0, insertedOn="2030-01-09T15:00:00-05:00", body=body) | kw


class Hostaway:
    def __init__(self):
        self.raw = booking()
        self.messages = [message()]
        self.writes = []
        self.fail = False
    async def guest_messages(self, rid):
        assert rid == 10
        return self.messages
    async def reservation(self, rid):
        return dict(self.raw)
    async def set_reservation_door_code(self, rid, code):
        self.writes.append((rid, code))
        if self.fail:
            raise RuntimeError("unconfirmed")
        self.raw["doorCode"] = code


def fixture():
    host = Hostaway()
    db = DB(":memory:")
    s = Syncer(db, SETTINGS, host, None)
    s.now = lambda: NOW
    db.execute("INSERT INTO properties(id,hostaway_listing_id,name,lock_automation) VALUES(1,100,'Test',1)")
    s.upsert_reservation(host.raw)
    alerts = []
    async def notify(*args, **kwargs):
        alerts.append((args, kwargs))
    guard = CodeGuard(s, notify)
    return s, host, guard, alerts


def test_message_provenance():
    r = {"id": 10, "listing_id": 100}
    msgs = [message(), message("Door code: 1234", isIncoming=1), message("Door code: 1234", status="awaiting"),
            message("Door code: 1234", reservationId=11), message("Door code: 1234", accountId=456),
            message("Door code: 1234", listingMapId=101), message("Phone 404-555-1234"),
            message("Backup door code: 1234"), message("Previous door code: 1234"), message("Door code: 12345"),
            message("Door code: 1234", insertedOn="2030-01-11T15:00:00-05:00")]
    assert sent_codes(msgs, r, 123, NOW) == {"4821":1}


def test_capture_restore_extension_and_expiry():
    s, host, guard, alerts = fixture()
    asyncio.run(guard.tick())
    assert s.reservations_for(1)[0]["protected_code"] == "4821"
    assert not host.writes
    host.raw.update(doorCode="8723", departureDate="2030-01-20")
    s.upsert_reservation(host.raw)
    assert s.reservations_for(1)[0]["door_code"] == "4821"
    asyncio.run(guard.tick())
    assert host.writes == [(10,"4821")]
    row = s.reservations_for(1)[0]
    assert row["hostaway_code"] == row["door_code"] == "4821"
    assert row["departure_date"] == "2030-01-20"
    assert not alerts
    assert desired_codes([row], NOW, 8, 3) == {"HA-Test Guest":"4821"}
    assert desired_codes([row], datetime(2030,1,20,10,tzinfo=NOW.tzinfo),8,3) == {}


def test_existing_drift_backfill():
    s, host, guard, alerts = fixture()
    host.raw["doorCode"] = "8723"
    s.upsert_reservation(host.raw)
    asyncio.run(guard.tick())
    assert host.writes == [(10,"4821")]


def test_missing_or_ambiguous_does_not_guess():
    s, host, guard, alerts = fixture()
    host.raw["doorCode"] = None
    s.upsert_reservation(host.raw)
    asyncio.run(guard.tick())
    assert not host.writes and alerts
    assert not s.reservations_for(1)[0]["protected_code"]
    s, host, guard, alerts = fixture()
    host.messages.append(message("Door code: 8723",id=2))
    asyncio.run(guard.tick())
    assert not host.writes and alerts
    assert not s.reservations_for(1)[0]["protected_code"]


def test_restore_failure_retains_pin_and_alerts():
    s, host, guard, alerts = fixture()
    asyncio.run(guard.tick())
    host.raw["doorCode"] = "8723"
    s.upsert_reservation(host.raw)
    host.fail = True
    asyncio.run(guard.tick())
    assert host.writes == [(10,"4821")] and alerts
    assert s.reservations_for(1)[0]["door_code"] == "4821"
    assert "4821" not in str(alerts) and "8723" not in str(alerts)


def test_cancel_move_and_staff_override():
    s, host, guard, alerts = fixture()
    asyncio.run(guard.tick())
    s.db.execute("UPDATE reservations SET override_code='6789' WHERE id=10")
    host.raw["doorCode"] = "8723"
    s.upsert_reservation(host.raw)
    asyncio.run(guard.tick())
    assert not host.writes and s.reservations_for(1)[0]["door_code"] == "6789"
    host.raw["status"] = "cancelled"
    s.upsert_reservation(host.raw)
    assert not s.reservations_for(1)[0]["protected_code"]
    assert s.db.one("SELECT state FROM door_code_guards WHERE reservation_id=10")["state"] == "revoked"


def test_collision_and_disabled_home():
    s, host, guard, alerts = fixture()
    s.db.execute("UPDATE properties SET backup_code='4821' WHERE id=1")
    asyncio.run(guard.tick())
    assert not host.writes and alerts and not s.reservations_for(1)[0]["protected_code"]
    s, host, guard, alerts = fixture()
    s.db.execute("UPDATE properties SET lock_automation=0 WHERE id=1")
    asyncio.run(guard.tick())
    assert not host.writes and not alerts and not s.reservations_for(1)[0]["protected_code"]


def test_sent_code_installed_on_each_mapped_lock():
    class Locks:
        def __init__(self):
            self.codes = {"lock.front": {}, "lock.side": {}}
        async def get_codes(self, entity):
            return dict(self.codes[entity])
        async def add_code(self, entity, name, code):
            self.codes[entity][name] = code
        async def delete_code(self, entity, name):
            self.codes[entity].pop(name, None)

    s, host, guard, alerts = fixture()
    asyncio.run(guard.tick())
    host.raw["doorCode"] = "8723"
    s.upsert_reservation(host.raw)
    s.ha = Locks()
    manager = LockManager(s)
    manager.verify_delay = 0
    for i, name in enumerate(("lock.front", "lock.side"), 1):
        s.db.execute("INSERT INTO locks(id,entity_id,name,property_id) VALUES(?,?,?,1)", (i,name,name))
        lock = s.db.one("SELECT l.*, p.name as property_name,p.backup_code,p.backup_used_by,1 AS automated "
                        "FROM locks l JOIN properties p ON p.id=l.property_id WHERE l.id=?", (i,))
        assert asyncio.run(manager.reconcile(lock,NOW))
        assert s.ha.codes[name] == {"HA-Test Guest":"4821"}
    assert not host.writes


def test_manual_correction_conflict_never_replays_pin():
    s, host, guard, alerts = fixture()
    asyncio.run(guard.tick())
    host.raw["doorCode"] = "8723"
    host.messages.append(message("New door code is 8723",id=2))
    s.upsert_reservation(host.raw)
    asyncio.run(guard.tick())
    assert not host.writes and alerts
    assert s.db.one("SELECT state FROM door_code_guards WHERE reservation_id=10")["state"] == "review"
    assert s.reservations_for(1)[0]["door_code"] == "8723"


def test_move_invalidates_evidence():
    s, host, guard, alerts = fixture()
    asyncio.run(guard.tick())
    s.db.execute("INSERT INTO properties(id,hostaway_listing_id,name,lock_automation) VALUES(2,200,'Other',1)")
    host.raw["listingMapId"] = 200
    host.raw["doorCode"] = "8723"
    s.upsert_reservation(host.raw)
    asyncio.run(guard.tick())
    assert not host.writes
    assert s.reservations_for(2)[0]["door_code"] == "8723"
    assert s.db.one("SELECT state FROM door_code_guards WHERE reservation_id=10")["state"] == "revoked"


def test_hostaway_only_writes_door_code():
    import json
    import httpx
    from app.hostaway import HostawayClient
    requests = []
    def handler(req):
        requests.append((req.method, req.url.path, json.loads(req.content)))
        return httpx.Response(200,json={"status":"success"})
    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler),base_url="https://api.hostaway.com/v1")
        c = HostawayClient("123","test",load_token=lambda:"token",http=http)
        await c.set_reservation_door_code(10,"4821")
        await c.close()
    asyncio.run(run())
    assert requests == [("PUT","/v1/reservations/10",{"doorCode":"4821"})]


def test_explicit_new_code_message_prevents_reverting_to_original():
    s, host, guard, alerts = fixture()
    asyncio.run(guard.tick())
    host.raw["doorCode"] = "8723"
    host.messages.append(message("Your new code is 8723",id=2))
    s.upsert_reservation(host.raw)
    asyncio.run(guard.tick())
    assert not host.writes and alerts
    assert s.db.one("SELECT state FROM door_code_guards WHERE reservation_id=10")["state"] == "review"


def test_staff_correction_supersedes_old_pin_and_retries_drift():
    s, host, guard, alerts = fixture()
    asyncio.run(guard.tick())
    assert asyncio.run(guard.correct_current(10,"6789"))
    assert host.writes == [(10,"6789")]
    assert s.reservations_for(1)[0]["door_code"] == "6789"
    host.raw["doorCode"] = "8723"
    s.upsert_reservation(host.raw)
    assert s.reservations_for(1)[0]["door_code"] == "6789"
    asyncio.run(guard.tick())
    assert host.writes[-1] == (10,"6789")
    assert s.db.one("SELECT state FROM door_code_guards WHERE reservation_id=10")["state"] == "staff"
    host.raw["status"] = "cancelled"
    s.upsert_reservation(host.raw)
    assert s.db.one("SELECT override_code FROM reservations WHERE id=10")["override_code"] is None


def test_staff_correction_routes_to_current_stay_not_next():
    from fastapi.testclient import TestClient
    from app.web import create_app
    import pytest
    s, host, guard, alerts = fixture()
    s.upsert_reservation(booking("1234", id=11, arrivalDate="2030-01-16",departureDate="2030-01-20"))
    c = TestClient(create_app(s, code_guard=guard))
    page = c.get("/?show=all").text
    assert "Correct current guest code" in page and "Confirm current guest code" in page
    assert c.post("/current-code-correction",data={"reservation_id":11,"code":"6789"},follow_redirects=False).status_code == 400
    assert not host.writes
    assert c.post("/current-code-correction",data={"reservation_id":10,"code":"6789"},follow_redirects=False).status_code == 303
    assert host.writes == [(10,"6789")]
    assert s.reservations_for(1)[0]["door_code"] == "6789"
    assert s.reservations_for(1)[1]["door_code"] == "1234"


def test_staff_confirmation_preserves_local_code_when_api_fails():
    s, host, guard, alerts = fixture()
    host.fail = True
    assert not asyncio.run(guard.correct_current(10,"6789"))
    assert s.reservations_for(1)[0]["door_code"] == "6789"
    assert alerts
    assert "6789" not in str(alerts)


def test_explicit_replacement_phrasing():
    for body in ["Your new code will be 8723", "8723 will be your new code",
                 "Your code is now 8723", "Your corrected code is 8723"]:
        corrections = set()
        evidence = sent_codes([message(body)], {"id":10,"listing_id":100}, 123, NOW, corrections=corrections)
        assert not evidence and corrections == {"8723"}
