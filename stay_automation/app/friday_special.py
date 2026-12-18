"""Manual Kurt weekend offer: two-night minimum, restore at 8 PM Friday Eastern."""
import asyncio
import json
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from .pricing import TZ, money, vacancy_issue

KIND = 'pricing.friday_special'
PREFIX = 'pricing_friday_once_'
REPORT_KEY = 'pricing_friday_once_report'
FLOOR = Decimal('10')


def weekend_rates(calendar, bedrooms):
    """Qualify all three nights; leave Sunday price alone."""
    if len(calendar) != 3 or any(vacancy_issue(day) for day in calendar):
        raise ValueError('All three nights must be confirmed vacant')
    calendar = sorted(calendar, key=lambda day: day['date'])
    rates = [money(day['price']) for day in calendar]
    if any(rate <= 0 for rate in rates):
        raise ValueError('Invalid nightly rate')
    if any(not str(day.get('minimumStay')).isdigit() or int(day['minimumStay']) < 1 for day in calendar):
        raise ValueError('Original minimum stay is unconfirmed')
    if any(day.get('maximumStay') not in (None, '', 0, '0') and int(day['maximumStay']) < 2 for day in calendar):
        raise ValueError('Existing maximum stay prevents a two-night stay')
    if bedrooms == 2:
        # A special never raises an already-cheaper PriceLabs rate.
        proposed = [min(rate, Decimal('85')) for rate in rates[:2]] + rates[2:]
    elif bedrooms in (3, 4):
        savings = (sum(rates[:2]) * Decimal('.25')).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        saturday_discount = min(savings, max(Decimal(0), rates[1] - FLOOR))
        friday_discount = savings - saturday_discount
        if friday_discount > max(Decimal(0), rates[0] - FLOOR):
            raise ValueError('25% savings cannot fit on Friday and Saturday at the $10 floor')
        proposed = [rates[0] - friday_discount, rates[1] - saturday_discount, rates[2]]
    else:
        raise ValueError('Only two-, three-, and four-bedroom homes qualify')
    return rates, proposed


def equal(day, field, value):
    if field == 'price':
        return money(day[field]) == money(value)
    return str(day.get(field)) == str(value)


def save_report(p, report):
    p.db.set_setting(REPORT_KEY, json.dumps(report))


def thursday_reconciliation(calendar, record):
    """Undo only an identifiable prior Thursday write, never a newer rate."""
    original = {d['date']: d for d in record['before']}
    current = {d['date']: d.copy() for d in calendar}
    updates = []
    for item in record['requested']:
        date = item['startDate']
        if date not in current:
            continue  # Thursday is historical.
        day, before = current[date], original[date]
        changes = {}
        if 'price' in item:
            written = item['price']
            prior = record.get('prior_prices', {}).get(date, written)
            if (not equal(day, 'price', before['current'])
                    and any(equal(day, 'price', v) for v in (written, prior))):
                changes['price'] = float(money(before['current']))
        if ('minimumStay' in item and equal(day, 'minimumStay', item['minimumStay'])
                and not equal(day, 'minimumStay', before['minimum_stay'])):
            changes['minimumStay'] = int(before['minimum_stay'])
        if changes:
            day.update(changes)
            updates.append({'startDate': date, 'endDate': date, **changes})
    return list(current.values()), updates


async def apply_friday(p, expected_date, *, applying=False):
    now = p.s.now().astimezone(TZ)
    start = now.date().isoformat()
    expiry = now.replace(hour=20, minute=0, second=0, microsecond=0)
    if now.weekday() != 4 or now >= expiry or expected_date != start:
        raise ValueError('Available only on the previewed Friday before 8 PM Eastern')
    end = (now.date() + timedelta(days=2)).isoformat()
    report = {'date': start, 'expiry': expiry.isoformat(), 'running': True, 'applying': applying, 'rows': []}
    old_report = json.loads(p.db.get_setting(REPORT_KEY, '{}'))
    prior_rows = {str(r['listing']): r for r in old_report.get('rows', [])
                  if old_report.get('date') == start and r.get('status') == 'Verified'}
    save_report(p, report)
    try:
        async with p._lock:
            if applying:
                p.db.log(KIND, f'Kurt: Weekend special started for {start}.')
            properties = p.db.query(
                "SELECT name,hostaway_listing_id FROM properties WHERE active=1 AND owner_scope='Kurt' "
                "AND hostaway_listing_id IS NOT NULL ORDER BY name")
            for prop in properties:
                lid, name = prop['hostaway_listing_id'], prop['name']
                key = f'{PREFIX}{lid}_{start}'
                row = {'name': name, 'listing': lid}
                report['rows'].append(row)
                try:
                    if p.s.now().astimezone(TZ) >= expiry:
                        raise ValueError('Promotion window ended')
                    previous = json.loads(p.db.get_setting(key, '{}'))
                    if previous:
                        if previous.get('status') == 'verified' and str(lid) in prior_rows:
                            row.update(prior_rows[str(lid)], reason='Previously verified; not rewritten')
                            continue
                        raise ValueError('Already attempted; duplicate write prevented')
                    thursday = (now.date() - timedelta(days=1)).isoformat()
                    other_key = f'pricing_wright_trial_{lid}_{thursday}'
                    other = json.loads(p.db.get_setting(other_key, '{}'))
                    overlapping = other.get('status') in ('attempted', 'verified')
                    cal = sorted(await p.s.hostaway.pricing_calendar(lid, start, end), key=lambda d:d['date'])
                    if len(cal) != 3 or any(vacancy_issue(d) for d in cal):
                        raise ValueError('All three nights must be confirmed vacant')
                    listing = await p.s.hostaway.listing_details(lid)
                    if str(listing.get('id')) != str(lid) or listing.get('currencyCode') != 'USD':
                        raise ValueError('Listing identity or currency could not be verified')
                    raw = listing.get('bedroomsNumber')
                    if raw is None or not str(raw).isdigit():
                        raise ValueError('Bedroom count unavailable')
                    beds = int(raw)
                    row['beds'] = beds
                    baseline, _ = thursday_reconciliation(cal, other) if overlapping else (cal, [])
                    rates, proposed = weekend_rates(baseline, beds)
                    row['detail'] = ' / '.join(f'${a:.2f} → ${b:.2f}' for a,b in zip(rates, proposed))
                    row['minimums'] = [d['minimumStay'] for d in cal]
                    if not applying:
                        row['status'] = 'Eligible'
                        continue
                    if p.s.now().astimezone(TZ) >= expiry:
                        raise ValueError('Promotion window ended')
                    # A fresh read prevents applying an old price or discounting a newly booked home.
                    cal = sorted(await p.s.hostaway.pricing_calendar(lid, start, end), key=lambda d:d['date'])
                    if overlapping:
                        # Check eligibility against fresh live values before superseding.
                        baseline, updates = thursday_reconciliation(cal, other)
                        weekend_rates(baseline, beds)
                        if updates:
                            await p.s.hostaway.apply_calendar_intervals(lid, updates)
                            cal = sorted(await p.s.hostaway.pricing_calendar(lid, start, end), key=lambda d:d['date'])
                            actual = {d['date']: d for d in cal}
                            if any(not equal(actual[u['startDate']], k, v) for u in updates
                                   for k,v in u.items() if k in ('price','minimumStay')):
                                raise ValueError('Thursday reconciliation could not be verified')
                        # Close only this listing's overlapping journal, not the schedule.
                        other['status'] = 'closed'
                        other['cleanup_result'] = 'superseded_by_verified_friday_reconciliation'
                        p.db.set_setting(other_key, json.dumps(other))
                        p.db.log(KIND, f'{name}: Prior Thursday record reconciled; {len(updates)} remaining calendar dates restored.')
                        row['reason'] = 'Thursday record reconciled'
                    rates, proposed = weekend_rates(cal, beds)
                    row['detail'] = ' / '.join(f'${a:.2f} → ${b:.2f}' for a,b in zip(rates, proposed))
                    row['minimums'] = [d['minimumStay'] for d in cal]
                    changes = []
                    for i, day in enumerate(cal):
                        old, new = {}, {}
                        if str(day['minimumStay']) != '2':
                            old['minimumStay'], new['minimumStay'] = int(day['minimumStay']), 2
                        if proposed[i] != rates[i]:
                            old['price'], new['price'] = float(rates[i]), float(proposed[i])
                        if old:
                            changes.append({'date': day['date'], 'old': old, 'new': new})
                    rec = {'status': 'attempted', 'owner': 'Kurt', 'listing_id': lid, 'start': start,
                           'end': end, 'expiry': expiry.isoformat(), 'changes': changes}
                    # Journal before writes, so an interrupted API call can be restored.
                    p.db.set_setting(key, json.dumps(rec))
                    try:
                        async def write_fields(fields):
                            updates = [{'startDate': c['date'], 'endDate': c['date']} |
                                       {k:v for k,v in c['new'].items() if k in fields}
                                       for c in changes if any(k in fields for k in c['new'])]
                            if updates:
                                await p.s.hostaway.apply_calendar_intervals(lid, updates)
                        await write_fields({'minimumStay'})
                        fresh = sorted(await p.s.hostaway.pricing_calendar(lid, start, end), key=lambda d:d['date'])
                        if (len(fresh) != 3 or any(vacancy_issue(d) for d in fresh)
                            or any(not equal(d, 'minimumStay', 2) for d in fresh)
                            or any(not equal(d,'price',float(rate)) for d,rate in zip(fresh,rates))):
                            raise ValueError('Two-night minimum, vacancy, or original rates failed verification')
                        if p.s.now().astimezone(TZ) >= expiry:
                            raise ValueError('Promotion window ended')
                        await write_fields({'price'})
                        after = sorted(await p.s.hostaway.pricing_calendar(lid, start, end), key=lambda d:d['date'])
                        if (len(after) != 3 or any(not equal(d,'minimumStay',2) for d in after)
                            or any(not equal(d,'price',float(rate)) for d,rate in zip(after,proposed))):
                            raise ValueError('Rates or minimums did not verify')
                    except Exception as exc:
                        row.update(status='Unverified', reason=f'Write attempted: {type(exc).__name__}; cleanup queued')
                        p.db.log(KIND, f'{name}: Weekend special write not verified; cleanup queued.', level='warning')
                        continue
                    rec['status'] = 'verified'
                    p.db.set_setting(key, json.dumps(rec))
                    row['status'] = 'Verified'
                    p.db.log(KIND, f'{name}: Weekend special verified — {row["detail"]}; two-night minimum all three nights.')
                except ValueError as exc:
                    row.update(status='Skipped', reason=str(exc))
                except Exception as exc:
                    row.update(status='Unverified', reason=f'Could not verify calendar/listing ({type(exc).__name__})')
                finally:
                    save_report(p, report)
            if applying:
                counts = {status: sum(r.get('status')==status for r in report['rows']) for status in ('Verified','Skipped','Unverified')}
                p.db.log(KIND, f'Kurt: Weekend special completed: {counts["Verified"]} verified, '
                         f'{counts["Skipped"]} skipped, {counts["Unverified"]} unverified.')
    except asyncio.CancelledError:
        report['error'] = 'Run interrupted; previously attempted writes remain tracked for cleanup.'
        raise
    except Exception as exc:
        report['error'] = f'Run stopped ({type(exc).__name__})'
        p.db.log(KIND, report['error'], level='error')
    finally:
        report['running'] = False
        save_report(p, report)
    return report


async def restore_friday(p):
    if p._lock.locked():
        return
    now = p.s.now().astimezone(TZ)
    async with p._lock:
        rows = p.db.query("SELECT key,value FROM settings WHERE key GLOB ? AND "
                          "json_extract(value, '$.status') IN ('attempted','verified')", (PREFIX+'*',))
        for row in rows:
            key, rec = row['key'], json.loads(row['value'])
            if rec['status'] == 'verified' and now < datetime.fromisoformat(rec['expiry']):
                continue
            if now.timestamp() < p._cleanup_retry_at.get(key, 0):
                continue
            lid = rec['listing_id']
            pending = [c for c in rec['changes'] if c['date'] >= now.date().isoformat()]
            try:
                # Restore original prices first, then release the minimum stays.
                # If PriceLabs/staff changed a value, preserve that newer value.
                for fields in ({'price'}, {'minimumStay'}):
                    if not pending:
                        break
                    start = max(rec['start'], now.date().isoformat())
                    current = {d['date']: d for d in await p.s.hostaway.pricing_calendar(lid, start, rec['end'])}
                    updates = []
                    for c in pending:
                        values = {k:v for k,v in c['old'].items() if k in fields and
                                  equal(current[c['date']], k, c['new'][k]) and not equal(current[c['date']], k, v)}
                        if values:
                            updates.append({'startDate': c['date'], 'endDate': c['date']} | values)
                    if not updates:
                        continue
                    await p.s.hostaway.apply_calendar_intervals(lid, updates)
                    verified = {d['date']: d for d in await p.s.hostaway.pricing_calendar(lid, start, rec['end'])}
                    if any(not equal(verified[u['startDate']], k, v) for u in updates
                           for k,v in u.items() if k in fields):
                        raise ValueError('Restore not verified')
                rec['status'] = 'closed'
                p.db.set_setting(key, json.dumps(rec))
                p._cleanup_retry_at.pop(key, None)
                p.db.log(KIND, f'Listing {lid}: Weekend special ended; original remaining prices/minimums restored or newer values preserved.')
            except Exception:
                p._cleanup_retry_at[key] = now.timestamp()+300
                p.db.log(KIND, f'Listing {lid}: Weekend special cleanup not verified; will retry in five minutes.', level='warning')
