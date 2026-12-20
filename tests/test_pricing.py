import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from app.hostaway import HostawayClient, HostawayError
from app.pricing import DEFAULTS, TZ, PricingSimulator, plan, validate, promotion_window
from app.web import create_app
from test_sync import syncer, run

LISTING = {'id':100,'currencyCode':'USD','timeZoneName':'America/New_York','checkInTimeStart':15}
FRIDAY = datetime(2030, 6, 14, 14, tzinfo=TZ)


def day(date='2030-06-14', **kw):
    return dict({'id':1,'date':date,'price':250,'isAvailable':1,'status':'available',
                 'closedOnArrival':0,'minimumStay':1,'isProcessed':1}, **kw)


@pytest.mark.parametrize('price,proposed',[(250,'225.00'),(200,''),(199.99,''),(210,'189.00'),(201.01,'180.91'),(0,''),('NaN',''),(None,'')])
def test_current_calendar_price_threshold_and_rounding(price, proposed):
    cfg = dict(DEFAULTS)
    assert plan([day(price=price)], LISTING, FRIDAY, cfg)[0]['proposed']==proposed


@pytest.mark.parametrize('patch,reason',[
    ({'isAvailable':0},'unavailable'),({'status':'reserved'},'reserved'),
    ({'status':None},'not confirmed available'),
    ({'closedOnArrival':1},'Arrival closed'),({'closedOnArrival':None},'Arrival closed'),
    ({'reservations':[{'guestName':'private'}]},'blocking inventory'),({'countPendingUnits':1},'blocking inventory'),
    ({'countBlockedUnits':1},'blocking inventory'),({'availableUnitsToSell':2},'Multi-unit'),
])
def test_unavailable_or_ambiguous_inventory_never_proposed(patch,reason):
    r=plan([day(**patch)],LISTING,FRIDAY,DEFAULTS)[0]
    assert r['proposed']=='' and reason in r['reason']


def test_checkin_window_uses_listing_hour_not_midnight():
    rows=plan([day(),day('2030-06-15')],LISTING,FRIDAY,DEFAULTS)
    assert rows[0]['proposed']=='225.00'
    assert rows[1]['reason']=='Check-in outside next-hours window'  # 25 hours away
    at=FRIDAY+timedelta(hours=1)
    assert plan([day('2030-06-15')],LISTING,at,DEFAULTS)[0]['proposed']=='225.00'
    assert plan([day()],LISTING,FRIDAY+timedelta(hours=2),DEFAULTS)[0]['proposed']==''


@pytest.mark.parametrize('at,active',[(FRIDAY-timedelta(minutes=1),False),(FRIDAY,True),
    (datetime(2030,6,17,0,0,tzinfo=TZ),True),(datetime(2030,6,17,0,1,tzinfo=TZ),False)])
def test_exact_weekend_window(at,active):
    start,end=promotion_window(at,DEFAULTS)
    assert (start<=at<end) is active


def test_checkin_after_promotion_stop_excluded_even_with_longer_window():
    at=datetime(2030,6,16,6,tzinfo=TZ)
    row=plan([day('2030-06-17')],LISTING,at,dict(DEFAULTS,pricing_window='48'))[0]
    assert row['reason']=='Check-in after promotion stops'


@pytest.mark.parametrize('date,offset',[(datetime(2030,1,11,14,tzinfo=TZ),-5),(FRIDAY,-4)])
def test_eastern_schedule_respects_daylight_saving(date,offset):
    start,end=promotion_window(date,DEFAULTS)
    assert start.hour==14 and end.hour==0 and end.minute==1
    assert start.utcoffset()==timedelta(hours=offset)


@pytest.mark.parametrize('metadata',[dict(LISTING,currencyCode='EUR'),dict(LISTING,currencyCode=None),
    dict(LISTING,timeZoneName='Europe/Berlin'),dict(LISTING,checkInTimeStart=None)])
def test_unverified_currency_timezone_or_checkin_rejected(metadata):
    with pytest.raises(ValueError):
        plan([day()],metadata,FRIDAY,DEFAULTS)


def configure(s):
    run(s.import_listings())
    prop=s.db.one('SELECT * FROM properties WHERE hostaway_listing_id=100')
    cfg=dict(DEFAULTS,pricing_property=str(prop['id']))
    s.db.set_settings({**cfg,'pricing_simulation_enabled':'1'})
    s.now=lambda:FRIDAY
    async def listing(lid):
        assert lid==100
        return dict(LISTING)
    async def calendar(lid,start,end):
        assert lid==100 and start=='2030-06-14' and end=='2030-06-15'
        return [day(),day('2030-06-15')]
    s.hostaway.pricing_listing=listing
    s.hostaway.pricing_calendar=calendar
    return cfg


def test_repeat_simulations_do_not_compound_or_change_devices_or_reservations(syncer):
    s=syncer; configure(s)
    before={t:s.db.query(f'SELECT * FROM {t}') for t in ('properties','locks','thermostats','reservations')}
    service=PricingSimulator(s)
    run(service.preview(FRIDAY))
    s.now=lambda:FRIDAY+timedelta(seconds=31)
    run(service.preview(FRIDAY))
    rows=s.db.query('SELECT * FROM pricing_simulations')
    assert len(rows)==2
    assert all(json.loads(r['rows_json'])[0]['proposed']=='225.00' for r in rows)
    assert before=={t:s.db.query(f'SELECT * FROM {t}') for t in before}
    assert 'guestName' not in json.dumps(rows)


def test_manual_read_is_opt_in_and_rate_limited(syncer):
    service=PricingSimulator(syncer)
    with pytest.raises(ValueError,match='disabled'):
        run(service.preview(FRIDAY))
    configure(syncer)
    run(service.preview(FRIDAY))
    with pytest.raises(ValueError,match='30 seconds'):
        run(service.preview(FRIDAY))


def test_api_failure_is_generic_and_cannot_write_audit_or_leak_secret(syncer):
    configure(syncer)
    async def fail(lid):
        raise HostawayError('SECRET access token')
    syncer.hostaway.pricing_listing=fail
    with pytest.raises(ValueError) as exc:
        run(PricingSimulator(syncer).preview(FRIDAY))
    assert 'SECRET' not in str(exc.value)
    assert not syncer.db.query('SELECT * FROM pricing_simulations')
    assert 'SECRET' not in json.dumps(syncer.db.query('SELECT * FROM events'))


def test_property_or_configuration_changed_during_io_discards_preview(syncer):
    configure(syncer)
    original=syncer.hostaway.pricing_calendar
    async def read(*args):
        syncer.db.set_setting('pricing_property','2')
        return await original(*args)
    syncer.hostaway.pricing_calendar=read
    with pytest.raises(ValueError,match='changed'):
        run(PricingSimulator(syncer).preview(FRIDAY))
    assert not syncer.db.query('SELECT * FROM pricing_simulations')


@pytest.mark.parametrize('patch',[{'pricing_discount':'NaN'},{'pricing_discount':'100'},{'pricing_threshold':'-1'},
    {'pricing_window':'0'},{'pricing_property':'0'},{'pricing_start_time':'25:00'},
    {'pricing_check1_day':'4'},{'pricing_check2_time':'1:00'},{'pricing_end_day':'5'}])
def test_invalid_settings_are_atomic(syncer,patch):
    cfg=configure(syncer)
    old=syncer.db.query('SELECT * FROM settings ORDER BY key')
    c=TestClient(create_app(syncer))
    response=c.post('/pricing-settings-save',data={**cfg,**patch,'pricing_simulation_enabled':'on'})
    assert response.status_code==400
    assert old==syncer.db.query('SELECT * FROM settings ORDER BY key')


def test_setup_variables_save_and_simulate_with_no_live_activation_route(syncer):
    cfg=configure(syncer)
    c=TestClient(create_app(syncer))
    r=c.post('/pricing-settings-save',data={**cfg,'pricing_discount':'12.5','pricing_simulation_enabled':'on'},follow_redirects=False)
    assert r.status_code==303
    assert not syncer.db.get_bool('pricing_enabled')
    r=c.post('/pricing-simulate',data={'pricing_preview_at':'2030-06-14T14:00'},follow_redirects=False)
    assert r.status_code==303 and syncer.db.one('SELECT id FROM pricing_simulations')
    html=c.get('/setup?section=pricing').text
    assert 'Open The Thursday Special' in html
    assert 'earlier-pricing-previews' not in html
    assert 'Weekend last-minute pricing' not in html
    assert 'Save pricing settings' not in html
    assert '218.75' in syncer.db.one('SELECT rows_json FROM pricing_simulations')['rows_json']
    assert c.post('/pricing-activate').status_code==404
    c.post('/pricing-settings-save',data=dict(cfg,pricing_property='0'),follow_redirects=False)
    assert not syncer.db.get_bool('pricing_simulation_enabled')


def test_calendar_client_uses_only_get_and_sanitizes_source():
    calls=[]
    def handle(request):
        calls.append((request.method,request.url.path))
        if request.url.path.endswith('/calendar'):
            data=[day(reservations=[{'guestName':'private','doorCode':'4821'}])]
        else:
            data=dict(LISTING,wifiPassword='PRIVATE')
        return httpx.Response(200,json={'status':'success','result':data})
    h=HostawayClient('1','secret',load_token=lambda:'stored',http=httpx.AsyncClient(base_url='https://hostaway.test',transport=httpx.MockTransport(handle)))
    listing=run(h.pricing_listing(100)); rows=run(h.pricing_calendar(100,'2030-06-14','2030-06-14'))
    assert 'PRIVATE' not in json.dumps(listing) and 'private' not in json.dumps(rows) and '4821' not in json.dumps(rows)
    assert rows[0]['reservations'] is True
    assert calls==[('GET','/listings/100'),('GET','/listings/100/calendar')]


def test_calendar_duplicates_and_missing_days_rejected():
    def handle(request):
        return httpx.Response(200,json={'status':'success','result':[day()]})
    h=HostawayClient('1','secret',load_token=lambda:'stored',http=httpx.AsyncClient(base_url='https://hostaway.test',transport=httpx.MockTransport(handle)))
    with pytest.raises(HostawayError):
        run(h.pricing_calendar(100,'2030-06-14','2030-06-15'))
    with pytest.raises(ValueError):
        plan([day(),day()],LISTING,FRIDAY,DEFAULTS)


def test_rounded_proposal_cannot_be_zero_or_unchanged():
    cfg=dict(DEFAULTS,pricing_threshold='0',pricing_discount='90')
    assert plan([day(price='0.01')],LISTING,FRIDAY,cfg)[0]['proposed']==''
    cfg['pricing_discount']='0.01'
    assert plan([day(price='0.01')],LISTING,FRIDAY,cfg)[0]['proposed']==''


def test_deactivated_property_during_read_is_not_recorded(syncer):
    configure(syncer)
    original=syncer.hostaway.pricing_calendar
    async def read(*args):
        syncer.db.execute('UPDATE properties SET active=0')
        return await original(*args)
    syncer.hostaway.pricing_calendar=read
    with pytest.raises(ValueError,match='changed'):
        run(PricingSimulator(syncer).preview(FRIDAY))
    assert not syncer.db.query('SELECT * FROM pricing_simulations')


def test_no_pricing_worker_or_live_route_is_registered():
    from pathlib import Path
    main=Path('stay_automation/app/main.py').read_text()
    assert 'pricing.preview' not in main


def test_spring_dst_gap_rejected_before_api_read(syncer):
    configure(syncer)
    c=TestClient(create_app(syncer))
    result=c.post('/pricing-simulate',data={'pricing_preview_at':'2030-03-10T02:30'},follow_redirects=False)
    assert 'does+not+exist' in result.headers['location']
    assert not syncer.db.query('SELECT * FROM pricing_simulations')


def test_one_time_override_uses_selected_home_and_leaves_weekend_settings_intact(syncer):
    configure(syncer)
    property_id = syncer.db.execute(
        "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(303,'Wright','Kurt')"
    )
    syncer.now = lambda: FRIDAY - timedelta(days=1)

    async def listing(listing_id):
        assert listing_id == 303
        return dict(LISTING, id=303)

    async def calendar(listing_id, start, end):
        assert (listing_id, start, end) == (303, '2030-06-13', '2030-06-15')
        return [day(date, price=180) for date in ('2030-06-13', '2030-06-14', '2030-06-15')]

    syncer.hostaway.pricing_listing = listing
    syncer.hostaway.pricing_calendar = calendar
    before = syncer.db.query('SELECT * FROM settings')
    client = TestClient(create_app(syncer))
    response = client.post('/pricing-simulate', data={
        'pricing_action': 'one_time', 'pricing_property': str(property_id),
        'pricing_manual_discount': '20', 'pricing_minimum_0': '3', 'pricing_minimum_2': '2',
    }, follow_redirects=False)
    assert response.is_redirect
    result = syncer.db.one('SELECT * FROM pricing_simulations')
    assert result['property_id'] == property_id
    rows = json.loads(result['rows_json'])
    assert [row['proposed'] for row in rows] == ['144.00', '', '']
    assert [row.get('proposed_minimum_stay') for row in rows] == [3, None, 2]
    assert syncer.db.query('SELECT * FROM settings') == before


@pytest.mark.parametrize('blocked_listing', [None, 301, 302])
def test_thursday_special_combines_checked_homes_and_rate_matches(syncer, blocked_listing):
    for lid, name, owner in [(301, 'Wright', 'Kurt'), (302, 'Matching', 'Kurt'),
                             (303, 'At threshold', 'Kurt'), (304, 'Other owner', 'Mike')]:
        syncer.db.execute('INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(?,?,?)',
                          (lid, name, owner))
    wright = syncer.db.one('SELECT id FROM properties WHERE hostaway_listing_id=301')['id']
    syncer.now = lambda: FRIDAY - timedelta(days=1)

    async def calendar(lid, start, end):
        assert lid != 304
        assert (start, end) == ('2030-06-13', '2030-06-15')
        return [day(start, price={301: 180, 302: 250, 303: 200}[lid], closedOnArrival=None, isAvailable=None, countAvailableUnits=1,
                    availableUnitsToSell=1, desiredUnitsToSell=1),
                day('2030-06-14', price=300, isAvailable='1', closedOnArrival=1),
                day(end, price=350, countReservedUnits=1 if lid == blocked_listing else '0')]

    async def listing(lid):
        return dict(LISTING, id=lid)

    syncer.hostaway.pricing_calendar = calendar
    syncer.hostaway.pricing_listing = listing
    client = TestClient(create_app(syncer))
    response = client.post('/thursday-special', data={
        'special_owner': 'Kurt', 'special_property': str(wright),
        'special_discount': '20', 'special_floor': '200',
    })
    assert response.status_code == 200
    assert '<h3>Wright</h3>' in response.text
    assert '<h3>Matching</h3>' in response.text
    assert '<h3>At threshold</h3>' not in response.text
    assert '<h3>Other owner</h3>' not in response.text
    if blocked_listing:
        assert 'Skipped. All three nights must have a valid rate and be confirmed vacant.' in response.text
        start = response.text.index('<h3>Wright</h3>' if blocked_listing == 301 else '<h3>Matching</h3>')
        end = response.text.index('</table>', start)
        assert '<td>3</td>' not in response.text[start:end]
        assert '<td>240.00</td>' not in response.text[start:end]
        return
    assert '<td>180</td><td>14.00</td><td>1</td><td>3</td>' in response.text
    assert '<td>300</td><td>—</td><td>1</td><td>—</td>' in response.text
    assert '<td>350</td><td>—</td><td>1</td><td>—</td>' in response.text
    assert 'Arrival status unconfirmed' in response.text
    assert 'Hostaway reports arrivals closed' in response.text
    assert 'Inventory counts reported' in response.text


@pytest.mark.parametrize('blocked', [False, True])
def test_live_wright_trial_checks_all_nights_and_applies_only_once(syncer, blocked):
    pid = syncer.db.execute(
        "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(301,'Wright','Kurt')"
    )
    syncer.now = lambda: FRIDAY - timedelta(days=1)
    calls = []

    async def listing(lid):
        assert lid == 301
        return dict(LISTING, id=lid)

    live = day('2030-06-13', price=250, minimumStay=1)

    async def calendar(lid, start, end):
        assert lid == 301
        return [live] if start == end else [
            live, day('2030-06-14', price=300, minimumStay=2),
            day(end, price=350, countReservedUnits=int(blocked)),
        ]

    async def write(lid, intervals):
        assert lid == 301
        calls.append(intervals)
        live.update({key: value for key, value in intervals[0].items() if key in ('price', 'minimumStay')})

    syncer.hostaway.pricing_listing = listing
    syncer.hostaway.pricing_calendar = calendar
    syncer.hostaway.apply_calendar_intervals = write
    service = PricingSimulator(syncer)
    if blocked:
        with pytest.raises(ValueError, match='confirmed vacant'):
            run(service.apply_wright_special(str(pid)))
        assert calls == []
        return
    assert '$70.00' in run(service.apply_wright_special(str(pid)))
    assert calls == [[
        {'startDate': '2030-06-13', 'endDate': '2030-06-13', 'minimumStay': 3},
    ], [
        {'startDate': '2030-06-13', 'endDate': '2030-06-13', 'price': 70},
    ]]
    with pytest.raises(ValueError, match='already attempted'):
        run(PricingSimulator(syncer).apply_wright_special(str(pid)))


@pytest.mark.parametrize(('last_rate', 'expected'), [
    (250, ['10', '220.00', '']),
    (250.05, ['10', '219.99', '']),
])
def test_thursday_special_applies_remainder_to_friday_only(last_rate, expected):
    thursday = FRIDAY - timedelta(days=1)
    rows, error = PricingSimulator.special_rates([
        day('2030-06-13', price=100),
        day('2030-06-14', price=250),
        day('2030-06-15', price=last_rate),
    ], LISTING, thursday, '20')
    assert not error
    assert [row['proposed'] for row in rows] == expected


def test_bulk_special_rechecks_threshold_and_preserves_manual_selection(syncer):
    from starlette.datastructures import FormData

    for lid in (301, 302):
        syncer.db.execute(
            "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(?,?,'Kurt')",
            (lid, str(lid)),
        )
    service = PricingSimulator(syncer)
    syncer.now = lambda: FRIDAY - timedelta(days=1)
    checked = syncer.db.one('SELECT id FROM properties WHERE hostaway_listing_id=301')['id']
    reads = {301: 0, 302: 0}
    writes = {}

    async def listing(lid):
        return dict(LISTING, id=lid)

    values = {}

    async def calendar(lid, start, end):
        reads[lid] += 1
        current = 180 if lid == 301 or reads[lid] > 2 else 250
        first = day(start, price=current) | values.get(lid, {})
        return [first] if start == end else [first, day('2030-06-14'), day(end)]

    async def write(lid, intervals):
        writes[lid] = intervals
        values.setdefault(lid, {}).update(
            {key: value for key, value in intervals[0].items() if key in ('price', 'minimumStay')}
        )

    syncer.hostaway.pricing_listing = listing
    syncer.hostaway.pricing_calendar = calendar
    syncer.hostaway.apply_calendar_intervals = write
    form = FormData({
        'special_owner': 'Kurt', 'special_property': str(checked),
        'special_discount': '15', 'special_floor': '200',
    })
    preview = run(service.thursday_special(form))
    assert len(preview['properties']) == 2
    assert writes == {}
    reports = run(service.apply_selected_special(form))
    assert set(writes) == {301}
    assert writes[301][0]['price'] == 78
    assert any('Verified in Hostaway' in report for report in reports)
    assert any('no longer meets the threshold' in report for report in reports)

    service.save_thursday_schedule(FormData([
        *form.multi_items(), ('special_time', '14:00'), ('special_end_day', 'Thursday'),
        ('special_end', '15:30'), ('special_enabled', 'on'),
    ]))
    syncer.now = lambda: (FRIDAY - timedelta(days=1)).replace(hour=15, minute=29)
    run(service.tick_thursday_schedule())
    assert writes[301][0]['price'] == 78
    syncer.now = lambda: (FRIDAY - timedelta(days=1)).replace(hour=15, minute=30)
    run(service.tick_thursday_schedule())
    assert writes[301] == [{'startDate': '2030-06-13', 'endDate': '2030-06-13',
                            'price': 180, 'minimumStay': 1}]



def test_thursday_schedule_uses_saved_selection_and_runs_once_after_restart(syncer):
    from starlette.datastructures import FormData

    service = PricingSimulator(syncer)
    thursday = FRIDAY - timedelta(days=1)
    calls = []

    async def apply(form):
        calls.append(dict(form))
        return ['Test home verified']

    service.apply_selected_special = apply
    syncer.now = lambda: thursday
    run(service.tick_thursday_schedule())
    assert calls == []
    service.save_thursday_schedule(FormData({
        'special_time': '14:00', 'special_enabled': 'on', 'special_owner': 'Kurt',
        'special_discount': '15', 'special_floor': '200',
    }))
    syncer.now = lambda: thursday - timedelta(minutes=1)
    run(service.tick_thursday_schedule())
    assert calls == []
    syncer.now = lambda: thursday
    run(service.tick_thursday_schedule())
    restart = PricingSimulator(syncer)
    restart.apply_selected_special = apply
    run(restart.tick_thursday_schedule())
    syncer.now = lambda: FRIDAY
    run(restart.tick_thursday_schedule())
    assert calls == [{'special_owner': 'Kurt', 'special_discount': '15', 'special_floor': '200'}]


def test_owner_pages_scope_selection_and_save_distinct_discounts(syncer):
    for lid, owner in [(610, 'Mike'), (611, 'Kurt')]:
        syncer.db.execute(
            'INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(?,?,?)',
            (lid, f'{owner} Test Home', owner),
        )
    service = PricingSimulator(syncer)
    client = TestClient(create_app(syncer, pricing=service))
    for owner, other, discount in [('Mike', 'Kurt', '12'), ('Kurt', 'Mike', '20')]:
        url = f'/thursday-special?owner={owner}'
        html = client.get(url).text
        assert f'{owner} Test Home' in html
        assert f'{other} Test Home' not in html
        response = client.post(url, data={
            'special_action': 'save_schedule', 'special_owner': other,
            'special_time': '14:00', 'special_discount': discount, 'special_floor': '200',
            'special_enabled': 'on',
        }, follow_redirects=False)
        assert response.status_code == 303
        assert service.thursday_schedule(owner)['owner'] == owner
    assert service.thursday_schedule('Mike')['discount'] == '12'
    assert service.thursday_schedule('Kurt')['discount'] == '20'


@pytest.mark.parametrize('custom_schedule', [False, True])
@pytest.mark.parametrize('first_rate, ignored', [(50, None), (200, None), (50, 'minimumStay'), (50, 'price'), (50, 'one_dollar')])
def test_monday_special_discounts_three_vacant_nights_and_is_independent(syncer, custom_schedule, first_rate, ignored):
    from starlette.datastructures import FormData

    syncer.db.execute(
        "INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(301,'Test Home','Kurt')"
    )
    property_id = str(syncer.db.one('SELECT id FROM properties WHERE hostaway_listing_id=301')['id'])
    monday = FRIDAY - timedelta(days=4)
    syncer.now = lambda: monday - timedelta(days=1, hours=2)
    service = PricingSimulator(syncer)
    writes = []

    async def listing(listing_id):
        return dict(LISTING, id=listing_id)

    live = {f'2030-06-{d}': day(f'2030-06-{d}', price=200, minimumStay=2) for d in (10, 11, 12)}
    live['2030-06-10']['price'] = first_rate

    async def calendar(listing_id, start, end):
        return [day for night, day in live.items() if start <= night <= end]

    async def write(listing_id, intervals):
        assert listing_id == 301
        writes.append(intervals)
        for item in intervals:
            live[item['startDate']].update({key: value for key, value in item.items()
                                           if key in ('price', 'minimumStay') and key != ignored
                                           and not (ignored == 'one_dollar' and key == 'price' and value == 1)})

    syncer.hostaway.pricing_listing = listing
    syncer.hostaway.pricing_calendar = calendar
    syncer.hostaway.apply_calendar_intervals = write
    form = FormData({
        'special_owner': 'Kurt', 'special_property': property_id, 'special_discount': '20',
        'special_time': '14:00', 'special_enabled': 'on',
    })
    if custom_schedule:
        form = FormData([*form.multi_items(), ('special_start', '15:00'), ('special_end', '09:30')])
    preview = run(service.thursday_special(form, weekday=0))
    assert preview['monday'] == '2030-06-10'
    assert writes == []
    assert service.thursday_schedule('Kurt', weekday=0) == {}
    service.save_thursday_schedule(form, weekday=0)
    assert service.thursday_schedule('Kurt') == {}
    if custom_schedule:
        run(service.tick_thursday_schedule(weekday=0))
        assert writes == []
        syncer.now = lambda: monday - timedelta(days=1) + timedelta(hours=1)
    run(service.tick_thursday_schedule(weekday=0))
    if ignored == 'one_dollar':
        assert [item['price'] for batch in writes[1:] for item in batch] == [10, 150]
        assert [item['price'] for item in live.values()] == [10, 150, 200]
        return
    if ignored:
        assert len(writes) == (1 if ignored == 'minimumStay' else 2)
        assert all(item['startDate'] == '2030-06-10' for batch in writes for item in batch)
        assert [item['price'] for item in live.values()] == [50, 200, 200]
        run(service.tick_thursday_schedule(weekday=0))
        assert [item['minimumStay'] for item in live.values()] == [2, 2, 2]
        ignored = None
        reports = run(service.apply_selected_special(form, weekday=0, retry_closed=True))
        assert any('Verified in Hostaway' in report for report in reports)
        return
    run(PricingSimulator(syncer).tick_thursday_schedule(weekday=0))
    initial_count = 3 if first_rate == 50 else 2
    assert len(writes) == initial_count
    assert set(writes[0][0]) == {'startDate', 'endDate', 'minimumStay'}
    assert writes[0][0]['minimumStay'] == 3
    assert [item['price'] for batch in writes[1:] for item in batch] == (
        [10, 150] if first_rate == 50 else [80]
    )
    live['2030-06-10']['price'] = 250
    syncer.now = lambda: monday.replace(hour=2, minute=14)
    run(service.tick_thursday_schedule(weekday=0))
    assert len(writes) == initial_count
    syncer.now = lambda: monday.replace(hour=2, minute=15)
    run(service.tick_thursday_schedule(weekday=0))
    assert [item['price'] for batch in writes[initial_count:] for item in batch] == (
        [120, 200] if first_rate == 50 else [120]
    )
    live['2030-06-12']['price'] = 275
    syncer.now = lambda: monday.replace(hour=9, minute=30) if custom_schedule else monday.replace(hour=17)
    run(service.tick_thursday_schedule(weekday=0))
    assert [item['price'] for item in live.values()] == [250, 200, 275]
    assert [item['minimumStay'] for item in live.values()] == [2, 2, 2]
    run(service.tick_thursday_schedule(weekday=0))
    assert len(writes) == (6 if first_rate == 50 else 4)


def test_thursday_due_run_precedes_cleanup_and_recovers_delayed_start(syncer):
    from starlette.datastructures import FormData

    service = PricingSimulator(syncer)
    thursday = FRIDAY - timedelta(days=1)
    form = FormData({'special_time': '14:00', 'special_enabled': 'on',
                     'special_owner': 'Kurt', 'special_discount': '30',
                     'special_floor': '120'})
    service.save_thursday_schedule(form)
    calls = []

    async def apply(form):
        calls.append('apply')
        return ['Home: Verified in Hostaway — $10; Thursday minimum 3 nights']

    async def cleanup(local, *, weekday):
        calls.append('cleanup')

    service.apply_selected_special = apply
    service.restore_ended_specials = cleanup
    syncer.now = lambda: thursday + timedelta(hours=4)
    run(service.tick_thursday_schedule())
    assert calls == ['apply', 'cleanup']
    run(service.tick_thursday_schedule())
    assert calls == ['apply', 'cleanup', 'cleanup']
    messages = [row['message'] for row in syncer.db.query(
        "SELECT message FROM events WHERE kind='pricing.thursday_special'")]
    assert any('Kurt: Thursday Special run started' in message for message in messages)
    assert any('1 verified, 0 skipped, 0 unsuccessful' in message for message in messages)


@pytest.mark.parametrize('end_clock,delay', [('14:03', 3), ('15:00', 60)])
def test_thursday_missed_or_ended_start_is_logged_once(syncer, end_clock, delay):
    from starlette.datastructures import FormData

    service = PricingSimulator(syncer)
    service.save_thursday_schedule(FormData({
        'special_time': '14:00', 'special_enabled': 'on', 'special_owner': 'Kurt',
        'special_discount': '30', 'special_floor': '120', 'special_end_day': 'Thursday',
        'special_end': end_clock,
    }))
    thursday = FRIDAY - timedelta(days=1)
    syncer.now = lambda: thursday + timedelta(minutes=delay)

    async def apply(form):
        pytest.fail('Expired scheduled start must not apply discounts')

    service.apply_selected_special = apply
    run(service.tick_thursday_schedule())
    run(service.tick_thursday_schedule())
    messages = syncer.db.query("SELECT message FROM events WHERE kind='pricing.thursday_special'")
    assert len(messages) == 1
    assert 'Special missed' in messages[0]['message']


@pytest.mark.parametrize('weekday,dates', [(3, ['2030-06-13','2030-06-14','2030-06-15']),
                                          (0, ['2030-06-10','2030-06-11','2030-06-12'])])
def test_expired_special_cleanup_does_not_write_historical_dates(syncer, weekday, dates):
    service = PricingSimulator(syncer)
    syncer.now = lambda: datetime(2030, 6, 17, 18, tzinfo=TZ)
    prefix = 'pricing_wright_trial' if weekday == 3 else 'pricing_monday_special'
    key = f'{prefix}_301_{dates[0]}'
    record = {'status': 'attempted', 'owner': 'Kurt', 'listing_id': 301,
              'start': dates[0], 'end': dates[-1],
              'before': [{'date': d, 'current': '200', 'minimum_stay': 1} for d in dates],
              'requested': [{'startDate': dates[0], 'endDate': dates[0], 'price': 10, 'minimumStay': 3}]}
    syncer.db.set_setting(key, json.dumps(record))

    async def no_calendar(*args):
        pytest.fail('Historical calendar must not be read or rewritten')

    syncer.hostaway.pricing_calendar = no_calendar
    syncer.hostaway.apply_calendar_intervals = no_calendar
    run(service.restore_ended_specials(syncer.now(), weekday=weekday))
    closed = json.loads(syncer.db.get_setting(key))
    assert closed['status'] == 'closed'
    assert closed['cleanup_result'] == 'expired_dates_not_rewritten'
    assert closed['before'] == record['before']


def test_partial_expired_cleanup_only_restores_current_dates(syncer):
    service = PricingSimulator(syncer)
    syncer.now = lambda: FRIDAY
    dates = ['2030-06-13','2030-06-14','2030-06-15']
    key = f'pricing_wright_trial_301_{dates[0]}'
    record = {'status': 'attempted', 'owner': 'Kurt', 'listing_id': 301,
              'start': dates[0], 'end': dates[-1],
              'before': [{'date': d, 'current': '200', 'minimum_stay': 1} for d in dates],
              'requested': [{'startDate': dates[0], 'endDate': dates[0], 'price': 10, 'minimumStay': 3},
                            {'startDate': dates[1], 'endDate': dates[1], 'price': 100}]}
    syncer.db.set_setting(key, json.dumps(record))
    live = [day(dates[1], price=100), day(dates[2], price=200)]
    writes = []

    async def calendar(lid, start, end):
        assert (lid, start, end) == (301, dates[1], dates[2])
        return live

    async def write(lid, batch):
        writes.extend(batch)
        assert len(batch) == 1
        assert batch[0]['startDate'] == dates[1]
        live[0]['price'] = batch[0]['price']

    syncer.hostaway.pricing_calendar = calendar
    syncer.hostaway.apply_calendar_intervals = write
    run(service.restore_ended_specials(syncer.now(), weekday=3))
    assert writes == [{'startDate': dates[1], 'endDate': dates[1], 'price': 200}]
    assert json.loads(syncer.db.get_setting(key))['status'] == 'closed'


@pytest.mark.parametrize('weekday,now', [
    (0, datetime(2030, 6, 9, 16, tzinfo=TZ)),   # Sunday, before Monday arrival
    (0, datetime(2030, 6, 10, 8, tzinfo=TZ)),   # Monday, after PriceLabs refresh
    (3, datetime(2030, 6, 13, 15, tzinfo=TZ)),  # Thursday during active special
])
def test_disabling_schedule_immediately_restores_only_that_owner(syncer, weekday, now):
    from starlette.datastructures import FormData

    syncer.now = lambda: now
    service = PricingSimulator(syncer)
    start = (FRIDAY - timedelta(days=4 if weekday == 0 else 1)).date()
    dates = [(start + timedelta(days=i)).isoformat() for i in range(3)]
    prefix = 'pricing_wright_trial' if weekday == 3 else 'pricing_monday_special'
    special = 'thursday' if weekday == 3 else 'monday'
    live, keys, forms, writes = {}, {}, {}, []
    for lid, owner in [(301, 'Kurt'), (302, 'Mike')]:
        form = {'special_owner': owner, 'special_enabled': 'on',
                'special_discount': '20', 'special_floor': '100',
                'special_start': '12:00', 'special_time': '14:00',
                'special_end': '17:00', 'special_end_day': 'Thursday'}
        forms[owner] = form
        service.save_thursday_schedule(FormData(form), weekday=weekday)
        key = keys[owner] = f'{prefix}_{lid}_{dates[0]}'
        record = {'status': 'verified', 'owner': owner, 'listing_id': lid,
                  'start': dates[0], 'end': dates[-1],
                  'before': [{'date': d, 'current': '200', 'minimum_stay': 2} for d in dates],
                  'requested': [{'startDate': dates[0], 'endDate': dates[0], 'price': 10, 'minimumStay': 3},
                                {'startDate': dates[1], 'endDate': dates[1], 'price': 150}]}
        syncer.db.set_setting(key, json.dumps(record))
        live[lid] = {dates[0]: day(dates[0], price=10, minimumStay=3),
                     dates[1]: day(dates[1], price=150),
                     dates[2]: day(dates[2], price=200)}
    # A newer external calendar adjustment must not be overwritten.
    if weekday == 0 and now.weekday() == 0:
        live[301][dates[1]]['price'] = 275
    reservations = syncer.db.query('SELECT * FROM reservations')

    async def calendar(lid, begin, end):
        return [value.copy() for d, value in live[lid].items() if begin <= d <= end]

    async def write(lid, intervals):
        writes.append((lid, intervals))
        for item in intervals:
            live[lid][item['startDate']].update({k: v for k, v in item.items() if k in ('price', 'minimumStay')})

    syncer.hostaway.pricing_calendar = calendar
    syncer.hostaway.apply_calendar_intervals = write
    client = TestClient(create_app(syncer, pricing=service))
    form = {k: v for k, v in forms['Kurt'].items() if k != 'special_enabled'}
    response = client.post(f'/{special}-special?owner=Kurt',
                           data={**form, 'special_action': 'save_schedule'}, follow_redirects=False)
    assert response.status_code == 303
    assert 'restoring' in response.headers['location']
    assert service.thursday_schedule('Kurt', weekday=weekday)['enabled'] is False
    assert service.thursday_schedule('Mike', weekday=weekday)['enabled'] is True
    assert live[301][dates[0]]['price'] == 200
    assert live[301][dates[0]]['minimumStay'] == 2
    assert live[301][dates[1]]['price'] == (275 if weekday == 0 and now.weekday() == 0 else 200)
    assert live[302][dates[0]]['price'] == 10
    assert live[302][dates[0]]['minimumStay'] == 3
    assert all(lid == 301 for lid, _ in writes)
    assert json.loads(syncer.db.get_setting(keys['Kurt']))['status'] == 'closed'
    assert json.loads(syncer.db.get_setting(keys['Mike']))['status'] == 'verified'
    assert syncer.db.query('SELECT * FROM reservations') == reservations
    # No writes on subsequent ticks, including after the Monday refresh time.
    count = len(writes)
    if weekday == 0:
        syncer.now = lambda: datetime(2030, 6, 10, 2, 15, tzinfo=TZ)
    async def no_apply(*args, **kwargs):
        pytest.fail('A disabled schedule must not reapply')
    service.apply_selected_special = no_apply
    for owner in ('Mike',):
        phase = 'refresh' if weekday == 0 else ''
        marker = f'{dates[0]}:{phase}' if weekday == 0 else dates[0]
        syncer.db.set_setting(f'{special}_special_last_run:{owner}', marker)
    run(service.tick_thursday_schedule(weekday=weekday))
    assert len(writes) == count


def test_disabled_schedule_cleanup_retries_after_busy_lock_and_api_failure(syncer):
    from starlette.datastructures import FormData

    now = datetime(2030, 6, 9, 16, tzinfo=TZ)
    syncer.now = lambda: now
    service = PricingSimulator(syncer)
    dates = ['2030-06-10', '2030-06-11', '2030-06-12']
    key = f'pricing_monday_special_301_{dates[0]}'
    record = {'status': 'verified', 'owner': 'Kurt', 'listing_id': 301,
              'start': dates[0], 'end': dates[-1],
              'before': [{'date': d, 'current': '200', 'minimum_stay': 2} for d in dates],
              'requested': [{'startDate': dates[0], 'endDate': dates[0], 'price': 10, 'minimumStay': 3}]}
    syncer.db.set_setting(key, json.dumps(record))
    service.save_thursday_schedule(FormData({'special_owner': 'Kurt', 'special_discount': '20'}), weekday=0)
    live = [day(dates[0], price=10, minimumStay=3), day(dates[1]), day(dates[2])]
    reads = []
    async def calendar(lid, start, end):
        reads.append(lid)
        if len(reads) == 1:
            raise RuntimeError('temporary failure')
        return live
    async def write(lid, batch):
        live[0].update({k: v for k, v in batch[0].items() if k in ('price', 'minimumStay')})
    syncer.hostaway.pricing_calendar = calendar
    syncer.hostaway.apply_calendar_intervals = write

    async def busy():
        async with service._lock:
            await service.restore_disabled_special('Kurt', weekday=0)
    run(busy())
    assert reads == []
    run(service.tick_thursday_schedule(weekday=0))
    assert json.loads(syncer.db.get_setting(key))['status'] == 'verified'
    assert len(reads) == 1
    run(service.tick_thursday_schedule(weekday=0))
    assert len(reads) == 1
    now += timedelta(minutes=5)
    run(service.tick_thursday_schedule(weekday=0))
    assert live[0]['price'] == 200 and live[0]['minimumStay'] == 2
    assert json.loads(syncer.db.get_setting(key))['status'] == 'closed'


@pytest.mark.parametrize('weekday', [0, 3])
def test_schedule_disabled_during_calendar_read_prevents_new_discount(syncer, weekday):
    from starlette.datastructures import FormData

    service = PricingSimulator(syncer)
    start = FRIDAY - timedelta(days=4 if weekday == 0 else 1)
    syncer.now = lambda: start
    syncer.db.execute("INSERT INTO properties(hostaway_listing_id,name,owner_scope) VALUES(301,'Test Home','Kurt')")
    pid = str(syncer.db.one('SELECT id FROM properties WHERE hostaway_listing_id=301')['id'])
    form = {'special_owner': 'Kurt', 'special_property': pid, 'special_discount': '20',
            'special_time': '14:00', 'special_enabled': 'on'}
    service.save_thursday_schedule(FormData(form), weekday=weekday)

    async def listing(lid):
        return dict(LISTING, id=lid)
    async def calendar(lid, begin, end):
        service.save_thursday_schedule(FormData({k: v for k, v in form.items() if k != 'special_enabled'}), weekday=weekday)
        return [day((start.date() + timedelta(days=i)).isoformat()) for i in range(3)]
    async def no_write(*args):
        pytest.fail('A disabled schedule cannot send new discount writes')
    syncer.hostaway.pricing_listing = listing
    syncer.hostaway.pricing_calendar = calendar
    syncer.hostaway.apply_calendar_intervals = no_write
    with pytest.raises(ValueError, match='schedule is disabled'):
        run(service.apply_wright_special(pid, bulk=True, owner='Kurt', weekday=weekday))
