"""Pause shared monthly discounts during originally short stays."""

import json
import re
from datetime import date, datetime, timedelta

from .alerts import OWNERS, owner_tag
from .hostaway import HostawayError
from .reservations import normalize

LISTING_ID = 232764
ENABLED_RATE = 0.90
PAUSED_RATE = 1.0
RESTORE_DELAY = timedelta(hours=25)
STATE_KEY = "bentley_monthly_discount_state"
STATE_PREFIX = "monthly_discount_state:"
REPAIR_SCOPE_KEY = "monthly_discount_bulk_copy_repair_scope"
REPAIR_PREFIX = "monthly_discount_bulk_copy_repaired:"


def record_original_nights(db, raw):
    if raw.get("status") != "new":
        return
    reservation_id = str(raw.get("id"))
    if not reservation_id.isascii() or not reservation_id.isdecimal():
        return
    key = original_nights_key(reservation_id)
    if db.get_setting(key) is not None:
        return
    try:
        nights = (date.fromisoformat(raw["departureDate"]) -
                  date.fromisoformat(raw["arrivalDate"])).days
    except (KeyError, TypeError, ValueError):
        return
    if nights > 0:
        db.set_setting(key, str(nights))


def original_nights_key(reservation_id):
    # Keep the original pilot's stored observations through the upgrade.
    return f"bentley_original_nights:{reservation_id}"


def portfolio_listing_ids(db):
    return {
        row["hostaway_listing_id"]
        for row in db.query(
            "SELECT hostaway_listing_id FROM properties WHERE active=1 "
            "AND hostaway_listing_id IS NOT NULL AND owner_scope IN (?, ?)", OWNERS
        )
    }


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
    portfolio = syncer.settings.portfolio_monthly_discount
    enabled = portfolio_listing_ids(db) if portfolio else set()
    repair_pending = set()
    if enabled:
        repair_scope = db.get_setting(REPAIR_SCOPE_KEY)
        if repair_scope is None:
            repair_scope = json.dumps(sorted(enabled))
            db.set_setting(REPAIR_SCOPE_KEY, repair_scope)
        repair_pending = {
            listing_id for listing_id in enabled.intersection(json.loads(repair_scope))
            if db.get_setting(f"{REPAIR_PREFIX}{listing_id}") != "1"
        }
    if syncer.settings.bentley_monthly_discount_pilot:
        enabled.add(LISTING_ID)
    managed = {
        int(row["key"].removeprefix(STATE_PREFIX)): row["value"]
        for row in db.query("SELECT key, value FROM settings WHERE key LIKE ? AND value != ''",
                            (STATE_PREFIX + "%",))
    }
    if old_state := db.get_setting(STATE_KEY):
        managed[LISTING_ID] = old_state
        db.set_settings({f"{STATE_PREFIX}{LISTING_ID}": old_state, STATE_KEY: ""})

    now = syncer.now()
    active = {}
    incomplete = set()
    recently_checked_out = set()
    if enabled:
        since = (now.date() - timedelta(days=2)).isoformat()
        if portfolio:
            reservations = await syncer.hostaway.reservations(since, arriving_by=now.date().isoformat())
        else:
            reservations = await syncer.hostaway.reservations(since, listing_id=LISTING_ID)
        for raw in reservations:
            listing = str(raw.get("listingMapId"))
            if not listing.isascii() or not listing.isdecimal() or int(listing) not in enabled:
                continue
            record_original_nights(db, raw)
            if raw.get("status") not in {"new", "modified"}:
                continue
            try:
                stay = normalize(raw, syncer.tz, syncer.settings.default_checkin_hour,
                                 syncer.settings.default_checkout_hour)
            except (KeyError, TypeError, ValueError):
                incomplete.add(int(listing))
                continue
            checkout = datetime.fromisoformat(stay["check_out_at"])
            if checkout <= now and now.timestamp() - checkout.timestamp() < RESTORE_DELAY.total_seconds():
                recently_checked_out.add(int(listing))
            if datetime.fromisoformat(stay["check_in_at"]) <= now < checkout:
                active.setdefault(int(listing), []).append((raw, stay["id"]))

    for listing_id in sorted((active.keys() | managed.keys() | repair_pending) - incomplete):
        try:
            await reconcile_listing(syncer, listing_id, active.get(listing_id, []),
                                    managed.get(listing_id, ""), repair=listing_id in repair_pending,
                                    wait_to_restore=listing_id in recently_checked_out)
        except Exception as exc:
            reason = type(exc).__name__
            if isinstance(exc, HostawayError):
                http = re.match(r"^(GET|PUT|POST) (/[^\s:]+): HTTP (\d{3})\b", str(exc))
                if http:
                    method, endpoint, status = http.groups()
                    reason = f"{method} {endpoint} returned HTTP {status}"
                elif str(exc) == "Could not verify the listing's monthly discount":
                    reason = "Hostaway did not return a verifiable monthly discount"
            db.log("pricing.monthly_discount_failed",
                   f"Listing {listing_id}: monthly discount could not reconcile ({reason}).",
                   level="error")
            if not portfolio:
                raise


async def reconcile_listing(syncer, listing_id, stays, state, *, repair=False, wait_to_restore=False):
    db = syncer.db
    hostaway = syncer.hostaway
    should_pause = False
    unknown = False
    for raw, reservation_id in stays:
        key = original_nights_key(reservation_id)
        saved_nights = db.get_setting(key)
        nights = int(saved_nights) if saved_nights is not None else None
        if nights is None:
            nights = original_nights_from_logs(raw, await hostaway.reservation_logs(reservation_id))
            if nights is not None:
                db.set_setting(key, str(nights))
        unknown |= nights is None
        if nights is not None and nights < 30:
            should_pause = True
            break

    if not should_pause and (wait_to_restore or unknown or (not state and not repair)):
        return
    if should_pause and state == "paused" and not repair:
        return

    # Verify live ownership before claiming a new listing. The pilot listing was
    # explicitly selected, so its existing transition can continue independently.
    if listing_id == LISTING_ID:
        export_airbnb = True
    else:
        listing = await hostaway.listing_details(listing_id)
        if not state and owner_tag(listing) not in OWNERS:
            return
        export_airbnb = bool(listing.get("airbnbListingUrl"))

    wanted = PAUSED_RATE if should_pause else ENABLED_RATE
    current = await hostaway.monthly_discount_multiplier(listing_id)
    if current is None:
        # An unset discount is safe to reconcile only when the automation
        # already owns the listing's discount transition.
        if state not in {"pausing", "paused", "restoring"}:
            raise HostawayError("Could not verify the listing's monthly discount")
        current = PAUSED_RATE
    repair_key = f"{REPAIR_PREFIX}{listing_id}"
    if (not state and not repair and current != ENABLED_RATE) or current not in {ENABLED_RATE, PAUSED_RATE}:
        warning = f"monthly_discount_unexpected_rate:{listing_id}"
        if db.get_setting(warning) != str(current):
            db.log("pricing.monthly_discount_skipped",
                   f"Listing {listing_id}: found a {100 * (1 - current):g}% monthly discount; left it unchanged.",
                   level="warning")
            db.set_setting(warning, str(current))
        if repair:
            db.set_setting(repair_key, "1")
        return

    if repair and current == wanted and (state == "paused" or (not state and not should_pause)):
        db.set_setting(repair_key, "1")
        return

    # Save the transition before writing so a restart can retry a pending export.
    state_key = f"{STATE_PREFIX}{listing_id}"
    db.set_setting(state_key, "pausing" if should_pause else "restoring")
    if current != wanted:
        await hostaway.set_monthly_discount_multiplier(listing_id, wanted)
        saved = await hostaway.monthly_discount_multiplier(listing_id)
        if saved != wanted and not (should_pause and saved is None):
            raise ValueError("Hostaway did not save the requested discount")
    if export_airbnb:
        await hostaway.export_listing_to_airbnb(listing_id)
    settings = {state_key: "paused" if should_pause else ""}
    if repair:
        settings[repair_key] = "1"
    db.set_settings(settings)
    action = "paused at 0%" if should_pause else "restored to 10%"
    db.log("pricing.monthly_discount", f"Listing {listing_id}: monthly discount {action}.")
