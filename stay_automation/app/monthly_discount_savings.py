"""Keep an audit-backed estimate of host-funded Airbnb discounts avoided."""

import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .alerts import OWNERS
from .monthly_discount import LISTING_ID, original_nights_key

ROLLOUT = "2026-11-29T05:00:00+00:00"
MONTHLY_NIGHTS = 28
TRANSITION = re.compile(r"Listing (\d+): monthly discount (paused|restored) ")
TRANSITION_PILOT = "111 Bentley monthly discount paused at 0%;"


def audit_time(value):
    try:
        timestamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    # Hostaway audit dates without an offset are UTC.
    return timestamp.replace(tzinfo=timestamp.tzinfo or timezone.utc).astimezone(timezone.utc)


def first_crossing(raw, logs, original_nights):
    """Reverse Hostaway's newest-first audit trail and find the first threshold crossing."""
    current = tuple(date.fromisoformat(raw[key]) for key in ("arrivalDate", "departureDate"))
    dates = list(current)
    crossings = []
    for entry in logs:
        if entry.get("source") != "reservation":
            continue
        field = entry.get("updatedField")
        previous, new = entry.get("previousValue"), entry.get("newValue")
        if field == "status" and new == "new" and previous != "modified":
            original_nights = (dates[1] - dates[0]).days
            break
        if field not in {"arrivalDate", "departureDate"}:
            continue
        index = int(field == "departureDate")
        if new != dates[index].isoformat() or not previous:
            return None
        after = tuple(dates)
        dates[index] = date.fromisoformat(previous)
        if 0 < (dates[1] - dates[0]).days < MONTHLY_NIGHTS <= (after[1] - after[0]).days:
            crossings.append((entry, after))
    if not crossings or not 0 < (dates[1] - dates[0]).days == original_nights < MONTHLY_NIGHTS:
        return None
    entry, after = crossings[-1]
    timestamp = audit_time(entry.get("insertedOn"))
    if entry.get("listingMapId") is not None and str(entry["listingMapId"]) != str(raw["listingMapId"]):
        return None
    return timestamp, after == current


def estimated_savings(fields):
    included = [f for f in fields if f.get("isDeleted") not in (1, "1")
                and f.get("isIncludedInTotalPrice") not in (0, "0")]
    rent = [f for f in included if str(f.get("name", "")).casefold() in {"baserate", "accommodation"}]
    if len(rent) != 1:
        return None
    total = Decimal(str(rent[0]["total"]))
    for field in included:
        name = str(field.get("name", "")).casefold()
        if name == "monthlydiscount":
            if Decimal(str(field["total"])) != 0:
                return None
        elif str(field.get("type", "")).casefold() == "discount":
            total -= abs(Decimal(str(field["total"])))
    if not total.is_finite() or total <= 0:
        return None
    return int((total * 10).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def pause_history(db):
    history = {}
    for row in db.query("SELECT at, message FROM events WHERE kind='pricing.monthly_discount' "
                        "AND at>=? ORDER BY at, id", (ROLLOUT,)):
        match = TRANSITION.match(row["message"])
        if match:
            listing, action = int(match[1]), match[2]
        elif row["message"].startswith(TRANSITION_PILOT):
            listing, action = LISTING_ID, "paused"
        else:
            continue
        history.setdefault(listing, []).append((audit_time(row["at"]), action))
    return history


async def update_monthly_discount_savings(syncer):
    db = syncer.db
    # Extend the ledger from the same persisted events used by the Activity log.
    # Only re-read a reviewed reservation if a newer reservation event arrives.
    events = db.query("""
        SELECT e.reservation_id, MAX(e.id) AS event_id, p.owner_scope, p.hostaway_listing_id,
               r.guest_name
        FROM events e
        JOIN properties p ON p.id=e.property_id
        JOIN reservations r ON r.id=e.reservation_id
        LEFT JOIN monthly_discount_savings s ON s.reservation_id=e.reservation_id
        WHERE e.kind IN ('reservation.extended', 'reservation.arrival_changed')
          AND e.at>=? AND p.owner_scope IN (?, ?)
          AND (s.event_id IS NULL OR (s.savings_cents IS NULL AND e.id>s.event_id))
        GROUP BY e.reservation_id HAVING COUNT(DISTINCT p.hostaway_listing_id)=1
        ORDER BY event_id LIMIT 15
    """, (ROLLOUT, *OWNERS))
    history = pause_history(db) if events else {}
    for event in events:
        try:
            await review_extension(syncer, event, history)
        except Exception as exc:
            db.log("monthly_discount_savings.failed",
                   f"Reservation {event['reservation_id']}: savings review will retry ({type(exc).__name__}).",
                   level="warning", reservation_id=event["reservation_id"])


async def review_extension(syncer, event, history):
    db, hostaway = syncer.db, syncer.hostaway
    reservation_id, listing_id = event["reservation_id"], event["hostaway_listing_id"]
    raw = await hostaway.reservation(reservation_id)
    reason, timestamp, cents = "", None, None
    if not str(raw.get("channelName", "")).strip().casefold().startswith("airbnb"):
        reason = "Other booking channel"
    elif str(raw.get("listingMapId")) != str(listing_id) or raw.get("status") not in {"new", "modified"}:
        reason = "Confirmed Airbnb alteration unavailable"
    elif (date.fromisoformat(raw["departureDate"]) - date.fromisoformat(raw["arrivalDate"])).days < MONTHLY_NIGHTS:
        reason = "Below the monthly threshold"
    else:
        original = db.get_setting(original_nights_key(reservation_id))
        logs = await hostaway.reservation_logs(reservation_id)
        crossing = first_crossing(raw, logs, int(original) if original is not None else None)
        if not crossing:
            reason = "First threshold crossing could not be verified"
        elif crossing[0] is None:
            reason = "Alteration time unavailable"
        else:
            timestamp, current_amount_matches = crossing
            prior = [action for at, action in history.get(listing_id, ()) if at and at < timestamp]
            if timestamp < audit_time(ROLLOUT) or not prior or prior[-1] != "paused":
                reason = "Automation pause at alteration time could not be verified"
            elif not current_amount_matches or str(raw.get("currency", "")).upper() != "USD":
                reason = "Full accommodation rent at the crossing is unavailable in USD"
            else:
                try:
                    cents = estimated_savings(await hostaway.finance_fields(reservation_id))
                except (InvalidOperation, KeyError, TypeError, ValueError):
                    cents = None
                if cents is None:
                    reason = "Accommodation rent or monthly discount could not be verified"
    db.execute("""
        INSERT INTO monthly_discount_savings
            (reservation_id, event_id, owner, guest, alteration_date, savings_cents, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(reservation_id) DO UPDATE SET event_id=excluded.event_id, owner=excluded.owner,
            guest=excluded.guest, alteration_date=excluded.alteration_date,
            savings_cents=excluded.savings_cents, reason=excluded.reason
        WHERE monthly_discount_savings.savings_cents IS NULL
    """, (reservation_id, event["event_id"], event["owner_scope"],
          raw.get("guestName") or event["guest_name"] or "",
          timestamp.astimezone(syncer.tz).date().isoformat() if timestamp else None,
          cents, reason))
