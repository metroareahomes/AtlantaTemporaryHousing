import asyncio
import httpx
import pytest
from fastapi.testclient import TestClient
from app.ha import HAClient, HAError
from app.web import create_app, dashboard_rows
from test_sync import syncer, run


@pytest.mark.parametrize("error,queued", [("still has HA-Former Guest", True), ("missing HA-BACKUP", False)])
def test_retry_removal_button_queues_only_its_lock(syncer, error, queued):
    run(syncer.import_listings())
    run(syncer.discover_locks())
    lock = syncer.db.one("SELECT * FROM locks WHERE entity_id='lock.124_maple'")
    syncer.db.execute("UPDATE properties SET lock_automation=1 WHERE id=?", (lock["property_id"],))
    syncer.db.execute("UPDATE locks SET next_check_at='2099-01-01'")
    syncer.db.execute("UPDATE locks SET fail_count=1, last_error=? WHERE id=?", (error, lock["id"]))

    client = TestClient(create_app(syncer))
    assert ("Retry code removal" in client.get("/").text) is queued
    response = client.post("/lock-retry-removal", data={
        "property_id": lock["property_id"], "lock_id": lock["id"],
    }, follow_redirects=False)
    assert response.status_code == 303
    assert ("Code+removal+queued" in response.headers["location"]) is queued
    targets = syncer.db.query("SELECT id FROM locks WHERE next_check_at IS NULL")
    assert targets == ([{"id": lock["id"]}] if queued else [])


@pytest.mark.parametrize('state,offline', [('locked',False),('unlocked',False),('unavailable',True),('unknown',True),(None,True)])
def test_check_lock_refreshes_only_target_availability(syncer,state,offline):
    run(syncer.import_listings()); run(syncer.discover_locks())
    lock=syncer.db.one("SELECT * FROM locks WHERE entity_id='lock.124_maple'")
    syncer.db.execute("UPDATE locks SET state='unavailable',fail_count=2,last_error='keep verification failure' WHERE id=?",(lock['id'],))
    other=syncer.db.one("SELECT * FROM locks WHERE entity_id='lock.cc6_schlage'")
    calls=[]
    async def read(eid):
        calls.append(eid)
        return state
    syncer.ha.lock_state=read
    response=TestClient(create_app(syncer)).post('/lock-refresh',data={'property_id':lock['property_id']},follow_redirects=False)
    assert response.status_code==303
    assert calls==[lock['entity_id']]
    assert syncer.db.one("SELECT id FROM events WHERE kind='lock.checked' AND property_id=?",
                         (lock['property_id'],))
    updated=syncer.db.one('SELECT * FROM locks WHERE id=?',(lock['id'],))
    assert (updated['state']=='unavailable') is offline
    assert updated['fail_count']==2 and updated['last_error']=='keep verification failure'
    assert syncer.db.one('SELECT * FROM locks WHERE id=?',(other['id'],))==other
    board=next(r for r in dashboard_rows(syncer) if r['id']==lock['property_id'])
    assert any(p['text'].endswith(' offline') for p in board['problems']) is offline


def test_failed_state_read_does_not_clear_offline_after_successful_code_read(syncer):
    run(syncer.import_listings()); run(syncer.discover_locks())
    syncer.db.execute("UPDATE locks SET state='unavailable'")
    lock=syncer.db.one("SELECT * FROM locks WHERE entity_id='lock.124_maple'")
    async def fail(eid):
        raise RuntimeError('unreachable')
    syncer.ha.lock_state=fail
    c=TestClient(create_app(syncer))
    result=c.post('/lock-refresh',data={'property_id':lock['property_id']},follow_redirects=False)
    assert 'could+not+be+confirmed' in result.headers['location']
    updated=syncer.db.one('SELECT * FROM locks WHERE id=?',(lock['id'],))
    assert updated['state']=='unavailable' and updated['codes_read_at']


@pytest.mark.parametrize("after_changes", [False, True])
def test_successful_manual_read_queues_verification_and_clears_only_initial_read_failure(syncer, after_changes):
    run(syncer.import_listings())
    run(syncer.discover_locks())
    lock = syncer.db.one("SELECT * FROM locks WHERE entity_id='lock.124_maple'")
    phase = " after changes" if after_changes else ""
    error = f"could not read the lock{phase} (temporary error)"
    syncer.db.execute(
        "UPDATE locks SET fail_count=1, last_error=?, next_check_at='2099-01-01' WHERE id=?",
        (error, lock["id"]),
    )
    response = TestClient(create_app(syncer)).post(
        "/lock-refresh", data={"property_id": lock["property_id"]}, follow_redirects=False,
    )
    assert response.status_code == 303
    updated = syncer.db.one("SELECT * FROM locks WHERE id=?", (lock["id"],))
    assert updated["next_check_at"] is None
    assert updated["fail_count"] == int(after_changes)
    assert updated["last_error"] == (error if after_changes else None)


@pytest.mark.parametrize('status,data,expected',[(200,{'entity_id':'lock.test','state':'locked'},'locked'),(404,{},None)])
def test_targeted_ha_read_is_get_only(status,data,expected):
    calls=[]
    def handle(request):
        calls.append((request.method,request.url.path))
        return httpx.Response(status,json=data)
    ha=HAClient('http://ha','t',http=httpx.AsyncClient(base_url='http://ha',transport=httpx.MockTransport(handle)))
    assert run(ha.lock_state('lock.test'))==expected
    assert calls==[('GET','/api/states/lock.test')]


@pytest.mark.parametrize("outcome", ["recovered", "still unavailable", "missing response"])
def test_schlage_code_read_retries_entity_match_error(monkeypatch, outcome):
    entity = "lock.test"
    calls = []

    async def skip_delay(seconds):
        assert seconds == 2

    def handle(request):
        calls.append((request.method, request.url.path))
        if len(calls) == 1 or outcome == "still unavailable":
            return httpx.Response(500, json={"message": "Service call requested response data but did not match any entities"})
        response = {entity: {}} if outcome == "recovered" else {}
        return httpx.Response(200, json={"service_response": response})

    monkeypatch.setattr("app.ha.asyncio.sleep", skip_delay)
    ha = HAClient("http://ha", "t", http=httpx.AsyncClient(
        base_url="http://ha", transport=httpx.MockTransport(handle),
    ))
    if outcome == "recovered":
        assert run(ha.get_codes(entity)) == {}
    else:
        expected = "did not match any entities" if outcome == "still unavailable" else "no code data"
        with pytest.raises(HAError, match=expected):
            run(ha.get_codes(entity))
    assert calls == [("POST", "/api/services/schlage/get_codes")] * 2
