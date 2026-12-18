import json
from datetime import datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.pricing import PricingSimulator, TZ
from app.friday_special import weekend_rates, apply_friday, restore_friday, PREFIX
from app.web import create_app
from test_sync import syncer, run


def calendar(prices=(200, 100, 150), minimums=(1, 3, 4)):
    return [dict(date=f'2030-06-{14+i}', price=price, minimumStay=minimum,
                 status='available', isAvailable=1, closedOnArrival=0)
            for i,(price, minimum) in enumerate(zip(prices, minimums))]


@pytest.mark.parametrize('beds,prices,proposed', [
    (2,(150,120,200),(85,85,200)),
    (2,(70,120,200),(70,85,200)),
    (3,(200,100,150),(200,25,150)),
    (4,(300,50,150),(252.5,10,150)),
])
def test_weekend_rates(beds, prices, proposed):
    _, result = weekend_rates(calendar(prices), beds)
    assert result == [Decimal(str(p)) for p in proposed]


@pytest.mark.parametrize('i', [0,1,2])
def test_all_three_nights_must_be_vacant(i):
    days = calendar()
    days[i]['status'] = 'reserved'
    with pytest.raises(ValueError, match='three nights'):
        weekend_rates(days, 3)


def test_apply_restore_and_owner_scope(syncer):
    syncer.now = lambda: datetime(2030,6,14,10,tzinfo=TZ)
    for lid, owner in [(301,'Kurt'),(302,'Mike'),(303,'Kurt')]:
        syncer.db.execute("INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(?,?,?)",
                          (lid, str(lid), owner))
    live = {301:calendar((300,50,150)), 303:calendar()}
    live[303][-1]['status'] = 'reserved'
    writes = []

    async def read(lid,start,end):
        assert lid != 302
        return [d.copy() for d in live[lid] if start <= d['date'] <= end]

    async def details(lid):
        assert lid == 301
        return {'id':lid,'currencyCode':'USD','bedroomsNumber':4}

    async def write(lid, updates):
        assert lid == 301
        writes.append(updates)
        for item in updates:
            next(d for d in live[lid] if d['date']==item['startDate']).update(
                {k:v for k,v in item.items() if k in ('price','minimumStay')})

    syncer.hostaway.pricing_calendar = read
    syncer.hostaway.listing_details = details
    syncer.hostaway.apply_calendar_intervals = write
    p = PricingSimulator(syncer)
    preview = run(apply_friday(p,'2030-06-14'))
    assert preview['rows'][0]['status'] == 'Eligible'
    assert not writes
    result = run(apply_friday(p,'2030-06-14',applying=True))
    assert [r['status'] for r in result['rows']] == ['Verified','Skipped']
    assert [d['price'] for d in live[301]] == [252.5,10,150]
    assert [d['minimumStay'] for d in live[301]] == [2,2,2]
    assert len(writes) == 2
    run(apply_friday(p,'2030-06-14',applying=True))
    assert len(writes) == 2
    syncer.now = lambda: datetime(2030,6,14,19,59,tzinfo=TZ)
    run(restore_friday(p))
    assert len(writes) == 2
    # Preserve a newer PriceLabs rate and restore other original values.
    live[301][0]['price'] = 320
    syncer.now = lambda: datetime(2030,6,14,20,tzinfo=TZ)
    run(restore_friday(p))
    assert [d['price'] for d in live[301]] == [320,50,150]
    assert [d['minimumStay'] for d in live[301]] == [1,3,4]
    assert json.loads(syncer.db.get_setting(PREFIX+'301_2030-06-14'))['status'] == 'closed'
    with pytest.raises(ValueError, match='before 8 PM'):
        run(apply_friday(p,'2030-06-14',applying=True))


def test_friday_offer_page_is_manual_and_kurt_only(syncer):
    syncer.now = lambda: datetime(2030,6,14,10,tzinfo=TZ)
    response = TestClient(create_app(syncer)).get('/friday-special')
    assert response.status_code == 200
    assert 'Friday Weekend Special · Kurt' in response.text
    assert 'Apply Friday Weekend Special now' in response.text
    assert '8 PM Eastern' in response.text


@pytest.mark.parametrize('current,expected_restore', [(200,False),(150,True),(210,False)])
def test_thursday_overlap_is_reconciled(syncer,current,expected_restore):
    syncer.now = lambda: datetime(2030,6,14,10,tzinfo=TZ)
    syncer.db.execute("INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(301,'Kurt home','Kurt')")
    live = calendar((current,100,150), (2,2,3))
    key = 'pricing_wright_trial_301_2030-06-13'
    syncer.db.set_setting(key,json.dumps({
        'status':'verified','before':[{'date':'2030-06-13','current':100,'minimum_stay':2},
            {'date':'2030-06-14','current':200,'minimum_stay':2}],
        'requested':[{'startDate':'2030-06-13','price':10,'minimumStay':3},
                     {'startDate':'2030-06-14','price':150}]}))
    writes = []
    async def read(lid,start,end):
        return [dict(d) for d in live if start <= d['date'] <= end]
    async def details(lid):
        return {'id':lid,'currencyCode':'USD','bedroomsNumber':3}
    async def write(lid,updates):
        writes.extend(updates)
        for u in updates:
            next(d for d in live if d['date']==u['startDate']).update(
                {k:v for k,v in u.items() if k in ('price','minimumStay')})
    syncer.hostaway.pricing_calendar = read
    syncer.hostaway.listing_details = details
    syncer.hostaway.apply_calendar_intervals = write
    p = PricingSimulator(syncer)
    preview = run(apply_friday(p,'2030-06-14'))
    assert preview['rows'][0]['status'] == 'Eligible'
    assert not writes and json.loads(syncer.db.get_setting(key))['status']=='verified'
    report = run(apply_friday(p,'2030-06-14',applying=True))
    assert report['rows'][0]['status']=='Verified'
    assert json.loads(syncer.db.get_setting(key))['status']=='closed'
    baseline = 200 if expected_restore else current
    assert live[0]['price']==baseline
    assert live[1]['price']==100-(baseline+100)*.25
    assert any(u.get('price')==200 and u['startDate']=='2030-06-14' for u in writes)==expected_restore
    count = len(writes)
    again = run(apply_friday(p,'2030-06-14',applying=True))
    assert len(writes)==count and again['rows'][0]['status']=='Verified'
