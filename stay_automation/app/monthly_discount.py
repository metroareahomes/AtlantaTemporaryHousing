"""Pause 111 Bentley's shared monthly discount during originally short stays."""

from datetime import date, datetime, timedelta

from .reservations import normalize

LISTING_ID = 232764
ENABLED_RATE = 0.90
PAUSED_RATE = 1.0
STATE_KEY = "bentley_monthly_discount_state"


def record_original_nights(db, raw):
    if str(raw.get("listingMapId")) != str(LISTING_ID) or raw.get("status") != "new":
        return
    reservation_id = str(raw.get("id"))
    if not reservation_id.isascii() or not reservation_id.isdecimal():
        return
    key = f"bentley_original_nights:{reservation_id}"
    if db.get_setting(key) is not None:
        return
    try:
        nights = (date.fromisoformat(raw["departureDate"]) -
                  date.fromisoformat(raw["arrivalDate"])).days
    except (KeyError, TypeError, ValueError):
        return
    if nights > 0:
        db.set_setting(key, str(nights))


def original_nights_from_logs(raw, logs):
    """Reverse date changes to the first confirmation using Hostaway's newest-first audit log."""
    dates = {field: raw[field] for field in ("arrivalDate", "departureDate")}
    saw_date_change = False
    saw_confirmation = False
    for entry in logs:
        if entry.get("source") != "reservation":
            continue
        field = entry.get("updatedField")
        previous = entry.get("previousValue")
        new = entry.get("newValue")
        if field == "status" and new == "new" and previous != "modified":
            saw_confirmation = True
            break
        if field not in dates:
            continue
        if new != dates[field]:
            return None  # The reservation changed between the snapshot and the log read.
        if previous:
            dates[field] = previous
            saw_date_change = True
    if not (saw_date_change or saw_confirmation):
        return None
    try:
        nights = (date.fromisoformat(dates["departureDate"]) -
                  date.fromisoformat(dates["arrivalDate"])).days
    except (TypeError, ValueError):
        return None
    return nights if nights > 0 else None


async def reconcile_monthly_discount(syncer):
    db = syncer.db
    hostaway = syncer.hostaway
    state = db.get_setting(STATE_KEY, "")
    if not syncer.settings.bentley_monthly_discount_pilot and not state:
        return

    now = syncer.now()
    should_pause = False
    if syncer.settings.bentley_monthly_discount_pilot:
        since = (now.date() - timedelta(days=1)).isoformat()
        for raw in await hostaway.reservations(since, listing_id=LISTING_ID):
            if str(raw.get("listingMapId")) != str(LISTING_ID):
                raise ValueError("Hostaway returned a reservation outside the Bentley pilot")
            record_original_nights(db, raw)
            if raw.get("status") not in {"new", "modified"}:
                continue
            stay = normalize(raw, syncer.tz, syncer.settings.default_checkin_hour,
                             syncer.settings.default_checkout_hour)
            if not datetime.fromisoformat(stay["check_in_at"]) <= now < datetime.fromisoformat(stay["check_out_at"]):
                continue
            key = f'bentley_original_nights:{stay["id"]}'
            saved_nights = db.get_setting(key)
            nights = int(saved_nights) if saved_nights is not None else None
            if nights is None:
                history = await hostaway.reservation_logs(stay["id"])
                nights = original_nights_from_logs(raw, history)
                if nights is not None:
                    db.set_setting(key, str(nights))
            if nights is not None and nights < 30:
                should_pause = True

    if not should_pause and not state:
        return
    wanted = PAUSED_RATE if should_pause else ENABLED_RATE
    current = await hostaway.monthly_discount_multiplier(LISTING_ID)
    if not state and current != ENABLED_RATE:
        raise ValueError("111 Bentley's starting discount must be 10%")
    if current not in {ENABLED_RATE, PAUSED_RATE}:
        raise ValueError("111 Bentley's discount was changed and needs review")
    if state == "paused" and should_pause and current == wanted:
        return

    # Record ownership and pending export before writing. On restart, re-read
    # the listing and retry the export even if the rate write already succeeded.
    db.set_setting(STATE_KEY, "pausing" if should_pause else "restoring")
    if current != wanted:
        await hostaway.set_monthly_discount_multiplier(LISTING_ID, wanted)
        if await hostaway.monthly_discount_multiplier(LISTING_ID) != wanted:
            raise ValueError("Hostaway did not save the 111 Bentley discount")
    await hostaway.export_listing_to_airbnb(LISTING_ID)
    db.set_setting(STATE_KEY, "paused" if should_pause else "")
    action = "paused at 0%" if should_pause else "restored to 10%"
    db.log("pricing.monthly_discount", f"111 Bentley monthly discount {action}; Airbnb export requested.")
