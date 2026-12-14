"""Opt-in Hostaway calendar holds and selected-property checkout messages."""
import json
from datetime import date, datetime, time, timedelta
from itertools import groupby

from httpx import HTTPError

from .extension_followup import conversation
from .extension_preview import scan_extensions, scan_kurt, turnover_nights
from .extension_pricing import TZ, blocked, queue_extension_message, read_settings
from .extension_prompt import (
    date_prompt, hold_checkin_prompt, numbered_prompt, read_structured_reply, ten_day_checkin_eligible,
)
from .hostaway import EXTENSION_QUESTION_CHANNELS, HostawayError


def owner_setting(key, owner):
    return key if owner == "Kurt" else f"{key}_{owner.lower()}"


def calendar_enabled_for(db, owner):
    return db.get_bool(owner_setting("extension_live_calendar", owner))


def selected_properties(db, owner="Kurt"):
    return set(json.loads(db.get_setting(owner_setting("extension_live_properties", owner), "[]")))


HOLD_FIELDS = (
    ("turnover_short", "1–3 nights: turnover nights", 30),
    ("turnover_medium", "4–14 nights: turnover nights", 30),
    ("turnover_long", "15+ nights: turnover nights", 30),
    ("turnover_long_friday", "15+ nights, Friday checkout: turnover nights", 30),
    ("turnover_long_saturday", "15+ nights, Saturday checkout: turnover nights", 30),
    ("turnover_30_plus", "30+ nights: turnover nights", 30),
)


def hold_settings(db, owner):
    return json.loads(db.get_setting(owner_setting("extension_hold_rules", owner), "{}"))


def stay_band(nights):
    if nights <= 3:
        return "short"
    return "medium" if nights <= 14 else "long"


def turnover_override(arrival, checkout, rules):
    nights = (checkout - arrival).days
    band = stay_band(nights)
    key = f"turnover_{band}"
    if band == "long":
        suffix = {4: "_friday", 5: "_saturday"}.get(checkout.weekday(), "")
        count = rules.get(key + suffix, rules.get(key))
    else:
        count = rules.get(key)
    if nights >= 30:
        count = rules.get("turnover_30_plus", count)
    if count is None:
        return None
    return [checkout + timedelta(days=offset) for offset in range(count)]


def displayed_turnover_nights(rules):
    # Use the same calculation as the live calendar for each relevant checkout day.
    thursday = date(2026, 1, 1)
    friday, saturday = (thursday + timedelta(days=i) for i in (1, 2))

    def count(length, checkout):
        arrival = checkout - timedelta(days=length)
        override = turnover_override(arrival, checkout, rules)
        return len(turnover_nights(arrival, checkout) if override is None else override)

    return {
        "turnover_short": str(count(3, thursday)),
        "turnover_medium": str(count(14, thursday)),
        "turnover_long": f"{count(15, thursday)} (Sun–Thu)",
        "turnover_long_friday": str(count(15, friday)),
        "turnover_long_saturday": str(count(15, saturday)),
        "turnover_30_plus": (
            str(rules["turnover_30_plus"]) if "turnover_30_plus" in rules else
            f"{count(30, thursday)} (Sun–Thu), {count(30, friday)} (Fri), {count(30, saturday)} (Sat)"
        ),
    }


def apply_hold_rules(row, rules):
    """Return the live plan and which kinds of existing holds the policy may trim."""
    if not rules or "booked_turnover" not in row or not row.get("arrival_date"):
        return row, set()
    arrival = date.fromisoformat(row["arrival_date"])
    checkout = date.fromisoformat(row["departure_date"])
    plan, trim = row.copy(), set()
    booked = turnover_override(arrival, checkout, rules)
    if booked is not None:
        plan["booked_turnover"] = booked
        trim.add("Turnover hold")
    end = row.get("hold_end")
    if row.get("error") or not end:
        return plan, trim
    if row.get("extended_turnover_dates") is not None:
        projected = turnover_override(arrival, end, rules)
        if projected is not None:
            plan["projected_turnover"] = projected
            trim.add("Turnover after proposed extension")
    return plan, trim


def calendar_plan(rows, today):
    desired, releasable = {}, set()
    for row in rows:
        rid = row["id"]
        end = row.get("hold_end")
        # A dated request supersedes turnover based on the booked checkout.
        projected = (
            not row.get("error") and end and row.get("projected_turnover") is not None
            and (row.get("extension_status") in ("requested", "confirmed")
                 or end == row.get("firm_hold_end"))
        )
        for night in (() if projected else row.get("booked_turnover", [])):
            if night >= today:
                desired.setdefault(night, (rid, "Turnover hold"))
        if row.get("error"):
            continue
        checkout = date.fromisoformat(row["departure_date"])
        if projected or (end and end == row.get("firm_hold_end")) or row.get("extension_status") == "declined":
            releasable.add(rid)
        if end:
            for offset in range((end - checkout).days):
                night = checkout + timedelta(days=offset)
                if night >= today:
                    desired[night] = (rid, "Guest extension hold")
            for night in row.get("projected_turnover", []):
                if night >= today:
                    desired.setdefault(night, (rid, "Turnover after proposed extension"))
    return desired, releasable


HOLD_LABELS = ("Turnover hold", "Guest extension hold", "Turnover after proposed extension")
CALENDAR_NOTE_LIMIT = 255


def is_hold_note(note, marker):
    if note == marker:
        return True
    return any(
        note in (f"{marker} · {label}", f"{label} {marker}")
        or (note.startswith(f"{label} · ") and note.endswith(f" {marker}"))
        for label in HOLD_LABELS
    )


def calendar_hold_note(marker, label, outlook):
    # Keep the ownership marker intact and put the human-readable context first.
    prefix = f"{label} · "
    suffix = f" {marker}"
    if not outlook:
        return f"{label}{suffix}"
    budget = CALENDAR_NOTE_LIMIT - len(prefix) - len(suffix)
    if len(outlook) > budget:
        outlook = outlook[:budget - 1].rstrip() + "…"
    return f"{prefix}{outlook}{suffix}"


def unreserved(day):
    return not day.get("reservations") and all(
        day.get(field) in (None, 0, "0")
        for field in ("countPendingUnits", "countReservedUnits", "countBlockingReservations")
    )


def owns_hold(day, record, daily_marker, listing):
    note = day.get("note") or ""
    if not record["marker"]:
        # Secondary nights keep their prior note and remain tracked in the hold ledger.
        return blocked(day) and note == record["original_note"]
    return any(is_hold_note(note, marker) for marker in (
        record["marker"], daily_marker, f"[Stay Automation hold {listing}/stay-{record['reservation_id']}]",
    ))


async def write_status_note(syncer, listing, night, reservation, note):
    hostaway = syncer.hostaway
    await hostaway.apply_calendar_intervals(listing, [
        {"startDate": night, "endDate": night, "note": note},
    ])
    verified, = await hostaway.pricing_calendar(listing, night, night)
    if (verified.get("note") or "") != note:
        raise ValueError("Hostaway did not verify the extension status note")
    action = "updated" if note else "cleared"
    syncer.db.log("extension.status_note", f"Extension status note {action} for listing {listing} on {night}.",
                  reservation_id=reservation)


async def reconcile_status_notes(syncer, listing, rows, desired, today, enabled, restore_holds):
    """Track status notes independently of availability and protect staff edits."""
    db = syncer.db
    archived = {
        item["reservation_id"]: item for item in db.query(
            "SELECT * FROM extension_status_notes WHERE listing_id=?", (listing,),
        )
    }
    held = {reservation for reservation, _ in desired.values()}
    for row in rows:
        if row.get("error"):
            continue
        rid, night = row["id"], row["departure_date"]
        status = row.get("extension_status_note")
        old = archived.get(rid)
        if old and (old["night"] != night or rid in held or not status or not enabled):
            day, = await syncer.hostaway.pricing_calendar(listing, old["night"], old["night"])
            if (day.get("note") or "") == old["note"]:
                await write_status_note(syncer, listing, old["night"], rid, "")
            db.execute("DELETE FROM extension_status_notes WHERE reservation_id=?", (rid,))
            old = None
        if not enabled or not status or rid in held or night < today.isoformat():
            continue
        day, = await syncer.hostaway.pricing_calendar(listing, night, night)
        current = day.get("note") or ""
        if current and (old is None or current != old["note"]):
            continue
        if old and not current and not restore_holds:
            continue
        note = f"{status} [Stay Automation status {listing}/stay-{rid}]"
        if current != note:
            await write_status_note(syncer, listing, night, rid, note)
            db.execute("INSERT OR REPLACE INTO extension_status_notes VALUES (?,?,?,?)",
                       (rid, listing, night, note))


async def update_holds(syncer, listing, rows, today, notes_enabled, *, report=None, owner="Kurt", restore_holds=True):
    db, hostaway = syncer.db, syncer.hostaway
    rules = hold_settings(db, owner)
    adjusted = [apply_hold_rules(row, rules) for row in rows]
    desired, _ = calendar_plan([plan for plan, _ in adjusted], today)
    original, releasable = calendar_plan(rows, today)
    if any(row.get("extension_status_note") for row in rows) or db.one(
        "SELECT 1 FROM extension_status_notes WHERE listing_id=?", (listing,),
    ):
        await reconcile_status_notes(syncer, listing, rows, desired, today, notes_enabled, restore_holds)
    note_dates = {}
    for night, (reservation, _) in sorted(desired.items()):
        note_dates.setdefault(reservation, night)
    reviewed = {row["id"] for row in rows if not row.get("error")}
    trimmable = {plan["id"]: labels for plan, labels in adjusted}
    outlooks = {
        row["id"]: row.get("extension_status_note") or row.get("note", "")
        for row in rows if not row.get("error")
    }
    dated_extension_checkouts = {
        (row["id"], row["departure_date"]) for row in rows
        if not row.get("error") and row.get("hold_end")
        and row.get("extension_status") in ("requested", "confirmed")
    }
    dated_outlooks = {row["id"] for row in rows if not row.get("error") and row.get("hold_end")}
    unknown_checkout = {
        row["id"] for row in rows
        if not row.get("error")
        and row.get("extension_status") in ("considering", "requested", "confirmed")
        and not row.get("projected_turnover")
    }
    booked_stays = {
        row["id"]: (date.fromisoformat(row["arrival_date"]), date.fromisoformat(row["departure_date"]))
        for row in rows if not row.get("error") and row.get("arrival_date")
    }
    owned = {
        date.fromisoformat(item["night"]): item for item in db.query(
            "SELECT * FROM extension_live_holds WHERE listing_id=?", (listing,),
        )
    }
    checkouts = {row["id"]: row["departure_date"] for row in rows if not row.get("error")}
    shortened = {
        row["id"] for row in rows if row["id"] in checkouts
        and (row.get("previous_departure_date") or "") > checkouts[row["id"]]
    }
    shortened.update(
        old["reservation_id"] for old in owned.values()
        if old["reservation_id"] in checkouts
        and (old["checkout_date"] or "") > checkouts[old["reservation_id"]]
    )
    releasable.update(shortened)
    releasable.update(rid for rid, checkout in checkouts.items() if checkout < today.isoformat())
    if report is None:
        report = {"changes": 0, "candidates": 0, "skipped": 0}
    report["candidates"] += len(desired)
    changes = []
    pricing_messages = {
        row["id"]: row["pricing_message_id"] for row in rows
        if not row.get("error") and row.get("pricing_message_id")
    } if notes_enabled and read_settings(db)[owner]["enabled"] else {}
    obsolete_notes = set()
    hold_records = {}
    failed_note_removals = set()
    for night in sorted(desired.keys() | owned.keys()):
        if not live_property(db, listing, owner) or not calendar_enabled_for(db, owner):
            return
        iso = night.isoformat()
        old = owned.get(night)
        target = desired.get(night)
        if not target and not old:
            continue
        stay = booked_stays.get(old["reservation_id"]) if old else None
        within_booked_stay = stay is not None and stay[0] <= night < stay[1]
        old_note_date = note_dates.get(old["reservation_id"]) if old else None
        moving_note = bool(old_note_date and old_note_date != night and old["marker"]
                           and old["reservation_id"] in reviewed)
        if night < today and not within_booked_stay and not moving_note:
            continue
        clear_note_only = moving_note and night < today
        if not target and not within_booked_stay and old["reservation_id"] not in releasable:
            previous = original.get(night)
            label = old["hold_label"]
            if not label and previous and previous[0] == old["reservation_id"]:
                label = previous[1]
            obsolete_projection = (
                label == "Turnover after proposed extension"
                and old["reservation_id"] in unknown_checkout
            )
            obsolete_turnover = label == "Turnover hold" and old["reservation_id"] in checkouts
            outside_dated_outlook = (
                old["reservation_id"] in dated_outlooks
                and label in ("Guest extension hold", "Turnover after proposed extension")
            )
            if not (obsolete_turnover or obsolete_projection or outside_dated_outlook
                    or label in trimmable.get(old["reservation_id"], ())):
                if not moving_note:
                    continue
                clear_note_only = True
        try:
            day, = await hostaway.pricing_calendar(listing, iso, iso)
            note = day.get("note") or ""
            daily_marker = f"[Stay Automation hold {listing}/{iso}]"
            owned_note = old and owns_hold(day, old, daily_marker, listing)
            if (within_booked_stay or moving_note) and not unreserved(day):
                clear_note_only = True
            if clear_note_only and owned_note:
                obsolete_notes.add(night)
                changes.append((night, {"note": old["original_note"]}))
                if night >= today and blocked(day):
                    hold_records[night] = (old["reservation_id"], "", old["original_note"],
                                           old["hold_label"], old["checkout_date"])
                continue
            if not unreserved(day) or clear_note_only:
                report["skipped"] += bool(target)
                continue
            if within_booked_stay:
                continue
            if owned_note and not blocked(day) and (
                day.get("status") not in (None, "", "available", "open")
                or day.get("isAvailable") not in (1, "1", True)
            ):
                if moving_note:
                    obsolete_notes.add(night)
                    changes.append((night, {"note": old["original_note"]}))
                    continue
                report["skipped"] += 1
                continue
            if target:
                rid, label = target
                marker = ""
                if note_dates[rid] == night:
                    marker = f"[Stay Automation hold {listing}/stay-{rid}]" if notes_enabled else daily_marker
                checkout_hold = label == "Guest extension hold" and (rid, iso) in dated_extension_checkouts
                if not restore_holds and (not owned_note or (marker and not old["marker"])):
                    report["skipped"] += 1
                    continue
                if not owned_note and ((note and not checkout_hold)
                                       or day.get("status") not in (None, "", "available", "open")
                                        or day.get("isAvailable") not in (1, "1", True)):
                    report["skipped"] += 1
                    continue
                if owned_note and old["reservation_id"] != rid and old["reservation_id"] not in releasable:
                    continue
                original_note = old["original_note"] if owned_note else note
                text = original_note
                if marker:
                    text = calendar_hold_note(marker, label, outlooks.get(rid)) if notes_enabled else marker
                if owned_note and (blocked(day) or not restore_holds) and note == text and old["reservation_id"] == rid:
                    if marker and rid in pricing_messages:
                        queue_extension_message(db, pricing_messages[rid], rid)
                    checkout = checkouts.get(rid)
                    if old["hold_label"] != label or (checkout and old["checkout_date"] != checkout):
                        db.execute(
                            "UPDATE extension_live_holds SET hold_label=?, checkout_date=? WHERE listing_id=? AND night=?",
                            (label, checkout or old["checkout_date"], listing, iso),
                        )
                    continue
                checkout = checkouts.get(rid)
                if checkout is None and old and old["reservation_id"] == rid:
                    checkout = old["checkout_date"]
                hold_records[night] = (rid, marker, original_note, label, checkout)
                payload = {"note": text}
                if restore_holds:
                    payload["isAvailable"] = 0
            else:
                if not owned_note:
                    continue
                payload = {"isAvailable": 1, "note": old["original_note"]}
            changes.append((night, payload))
        except (HostawayError, HTTPError, ValueError) as exc:
            if old and old["marker"]:
                failed_note_removals.add(old["reservation_id"])
            log_failed_night(db, listing, iso, report, exc)

    def adding_note(change):
        record = hold_records.get(change[0])
        return bool(record and record[1])

    def note_removal_failed(night):
        old = owned.get(night)
        if old and old["marker"]:
            failed_note_removals.add(old["reservation_id"])

    def interval_key(item):
        index, (night, payload) = item
        # Any skipped or protected night creates a gap between intervals.
        if payload.get("isAvailable") != 0:
            return night.toordinal(), payload.get("isAvailable"), payload["note"]
        return night.toordinal() - index, 0, payload["note"]

    # Verify old notes are gone before writing a replacement on another date.
    changes.sort(key=adding_note)
    for _, group in groupby(enumerate(changes), key=interval_key):
        interval = [change for _, change in group]
        first, payload = interval[0]
        last = interval[-1][0]
        if adding_note(interval[0]) and hold_records[first][0] in failed_note_removals:
            report["skipped"] += 1
            continue
        if not live_property(db, listing, owner) or not calendar_enabled_for(db, owner):
            return
        try:
            if payload.get("isAvailable") != 0:
                iso = first.isoformat()
                current, = await hostaway.pricing_calendar(listing, iso, iso)
                if (first not in obsolete_notes and not unreserved(current)) or not owns_hold(
                    current, owned[first], f"[Stay Automation hold {listing}/{iso}]", listing
                ):
                    note_removal_failed(first)
                    report["skipped"] += 1
                    continue
            await hostaway.apply_calendar_intervals(listing, [
                {"startDate": first.isoformat(), "endDate": last.isoformat()} | payload
            ])
        except (HostawayError, HTTPError, ValueError) as exc:
            for night, _ in interval:
                note_removal_failed(night)
                log_failed_night(db, listing, night.isoformat(), report, exc)
            continue

        for night, _ in interval:
            iso = night.isoformat()
            availability = payload.get("isAvailable")
            try:
                verified, = await hostaway.pricing_calendar(listing, iso, iso)
                if ((verified.get("note") or "") != payload["note"]
                        or (availability == 0 and not blocked(verified))
                        or (availability == 1 and (blocked(verified)
                            or verified.get("isAvailable") not in (1, "1", True)))):
                    raise ValueError("Hostaway did not verify the calendar change")
            except (HostawayError, HTTPError, ValueError) as exc:
                note_removal_failed(night)
                log_failed_night(db, listing, iso, report, exc)
                continue
            record = hold_records.get(night)
            if record:
                db.execute(
                    "INSERT OR REPLACE INTO extension_live_holds "
                    "(listing_id, night, reservation_id, marker, original_note, hold_label, checkout_date) VALUES(?,?,?,?,?,?,?)",
                    (listing, iso, *record),
                )
                reservation, marker, *_ = record
                if marker and reservation in pricing_messages:
                    queue_extension_message(db, pricing_messages[reservation], reservation)
            elif availability == 1 or night in obsolete_notes:
                db.execute("DELETE FROM extension_live_holds WHERE listing_id=? AND night=?", (listing, iso))
            report["changes"] += 1
            action = {0: "hold", 1: "release", None: "note refresh"}[availability]
            if night in obsolete_notes:
                action = "obsolete note cleanup"
            previous = owned.get(night)
            rid = record[0] if record else previous["reservation_id"] if previous else None
            label = record[3] if record else previous["hold_label"] if previous else None
            detail = f" {label}." if label else ""
            db.log("extension.live_calendar", f"Verified {action} for listing {listing} on {iso}.{detail}",
                   reservation_id=rid)

def log_failed_night(db, listing, iso, report, exc):
    report["failed_nights"] = report.get("failed_nights", 0) + 1
    db.log("extension.live_calendar_failed",
           f"Calendar change could not be verified for listing {listing} on {iso} "
           f"({type(exc).__name__}).", level="warning")


def live_property(db, listing, owner="Kurt"):
    return db.one("SELECT 1 FROM properties WHERE hostaway_listing_id=? AND active=1 AND owner_scope=?",
                  (listing, owner)) is not None


async def run_extension_live(syncer, *, calendar_only=False, owner="Kurt", restore_holds=False):
    async with syncer.extension_calendar_lock:
        return await _review_live(syncer, calendar_only, owner, restore_holds)


async def has_verified_guest_hold(syncer, listing, reservation, checkout):
    records = syncer.db.query(
        "SELECT * FROM extension_live_holds WHERE listing_id=? AND reservation_id=? "
        "AND night>=? AND hold_label='Guest extension hold' ORDER BY night",
        (listing, reservation, checkout.isoformat()),
    )
    for record in records:
        night = record["night"]
        days = await syncer.hostaway.pricing_calendar(listing, night, night)
        if len(days) == 1:
            day = days[0]
            marker = f"[Stay Automation hold {listing}/{night}]"
            if unreserved(day) and blocked(day) and owns_hold(day, record, marker, listing):
                return True
    return False


def has_recent_definitive_reply(row, now):
    reply = row.get("structured_reply")
    stamp = row.get("definitive_reply_at")
    if reply and reply["choice"] in ("1", "3"):
        stamp = reply["at"]
    return stamp is not None and timedelta(0) <= now - stamp <= timedelta(hours=48)


async def send_numbered_checkin(syncer, row, now, owner="Kurt"):
    """Send one logical prompt through the two authorized Hostaway gateways."""
    db = syncer.db
    rid, listing = row["id"], row["listing_id"]
    checkout = date.fromisoformat(row["departure_date"])
    arrival = date.fromisoformat(row["arrival_date"])
    local_now = now.astimezone(TZ)
    if (checkout - arrival).days < 4 or not arrival <= local_now.date() < checkout:
        return False
    if local_now.date() == arrival:
        check_in_at = row.get("check_in_at")
        if not check_in_at:
            return False
        scheduled_check_in = datetime.fromisoformat(check_in_at).astimezone(TZ)
        if scheduled_check_in.date() != arrival or local_now < scheduled_check_in:
            return False
    assessment = row.get("checkout_assessment") or {}
    reply = row.get("structured_reply")
    prompts = row.get("numbered_prompt_times", [])
    ten_day_eligible = ten_day_checkin_eligible(arrival, checkout, now, row.get("last_departure_question_at"))
    if (ten_day_eligible and local_now.date() == checkout - timedelta(days=10) and local_now.time() >= time(10)
            and not has_recent_definitive_reply(row, now)
            and await has_verified_guest_hold(syncer, listing, rid, checkout)):
        kind, body = "hold_checkin", hold_checkin_prompt(row.get("property_address"), checkout)
    elif reply and reply["choice"] == "1" and "end" not in reply:
        if row["numbered_prompt_stage"] != "number":
            return True
        kind, body = "date", date_prompt(checkout)
    elif reply and reply["choice"] == "2":
        if local_now < reply["at"] + timedelta(hours=48) or len(prompts) > 2:
            return True
        kind, body = "undecided", numbered_prompt(row.get("property_address"), checkout, undecided_followup=True)
    elif reply or assessment.get("status") not in (None, "unclear"):
        return bool(prompts)
    elif prompts:
        last_prompt = max(prompts)
        if (local_now.date() < checkout - timedelta(days=10)
                or has_recent_definitive_reply(row, now)
                or not ten_day_eligible
                or now - last_prompt < timedelta(hours=48)
                or len({stamp.date() for stamp in prompts}) > 1):
            return True
        if db.one(
            "SELECT 1 FROM extension_prompt_deliveries WHERE reservation_id=? AND checkout=? "
            "AND prompt='hold_checkin'",
            (rid, checkout.isoformat()),
        ):
            return True
        kind, body = "reminder", numbered_prompt(row.get("property_address"), checkout, final_checkin=True)
    else:
        catchup = owner == "Kurt" and (
            db.get_setting("extension_numbered_catchup_kurt", "") == local_now.date().isoformat()
        )
        if catchup and (checkout - local_now.date()).days < 4:
            return True
        if not (local_now.date() == arrival or catchup) or local_now.time() < time(10):
            return False
        if assessment.get("host_followed_up") or assessment.get("update_promised") or (
            assessment and assessment.get("checkout_checkin_appropriate") is not True
        ):
            return True
        if db.one("SELECT 1 FROM extension_live_messages WHERE reservation_id=? AND checkout=?",
                  (rid, checkout.isoformat())):
            return True
        kind, body = "initial", numbered_prompt(row.get("property_address"), checkout)
    await deliver_numbered_prompt(syncer, rid, listing, checkout, kind, body)
    return True


async def deliver_numbered_prompt(syncer, rid, listing, checkout, kind, body):
    db = syncer.db
    conversation_id = await syncer.hostaway.extension_conversation(rid, listing)
    for channel in EXTENSION_QUESTION_CHANNELS:
        claim = db.one(
            "INSERT OR IGNORE INTO extension_prompt_deliveries VALUES (?,?,?,?) RETURNING reservation_id",
            (rid, checkout.isoformat(), kind, channel),
        )
        if not claim:
            continue
        try:
            await syncer.hostaway.send_extension_message(conversation_id, body, communication_type=channel)
        except (HostawayError, HTTPError):
            db.log("extension.prompt_unverified", f"Could not verify {kind} prompt via {channel}.",
                   level="warning", reservation_id=rid)
        else:
            db.log("extension.prompt_sent", f"Sent {kind} extension prompt via {channel}.", reservation_id=rid)


async def follow_up_on_extension_reply(syncer, raw):
    """Respond to a verified yes without waiting for the calendar or AI review."""
    db = syncer.db
    if raw.get("status") not in ("new", "modified"):
        return
    rid, listing = int(raw["id"]), int(raw["listingMapId"])
    prop = db.one("SELECT owner_scope FROM properties WHERE hostaway_listing_id=? AND active=1", (listing,))
    owner = prop["owner_scope"] if prop else None
    if owner not in ("Kurt", "Mike") or not db.get_bool(f"extension_numbered_{owner.lower()}"):
        return
    if listing not in selected_properties(db, owner):
        return
    now = syncer.now()
    checkout = date.fromisoformat(raw["departureDate"])
    if not date.fromisoformat(raw["arrivalDate"]) <= now.astimezone(TZ).date() < checkout:
        return
    if db.one(
        "SELECT 1 FROM extension_prompt_deliveries WHERE reservation_id=? AND checkout=? AND prompt='date'",
        (rid, checkout.isoformat()),
    ):
        return
    messages = await syncer.hostaway.guest_messages(rid)
    # An undelivered SMS cannot establish a prompt and must not hide a delivered email.
    thread = conversation([m for m in messages if m.get("status", "sent") == "sent"], rid,
                          syncer.settings.hostaway_account_id, now)
    reply, stage, _ = read_structured_reply(thread, checkout)
    if stage == "number" and reply and reply["choice"] == "1":
        await deliver_numbered_prompt(syncer, rid, listing, checkout, "date", date_prompt(checkout))


async def poll_numbered_extension_replies(syncer):
    """Cover delayed or missing message webhooks for recent numbered prompts."""
    today = syncer.now().astimezone(TZ).date()
    candidates = syncer.db.query(
        "SELECT DISTINCT r.id FROM reservations r JOIN extension_prompt_deliveries p "
        "ON p.reservation_id=r.id AND p.checkout=r.departure_date "
        "WHERE r.active=1 AND r.arrival_date<=? AND r.departure_date>? "
        "AND p.prompt IN ('initial','reminder','undecided') "
        "AND NOT EXISTS (SELECT 1 FROM extension_prompt_deliveries d "
        "WHERE d.reservation_id=p.reservation_id AND d.checkout=p.checkout AND d.prompt='date')",
        (today.isoformat(), today.isoformat()),
    )
    for candidate in candidates:
        rid = candidate["id"]
        try:
            await follow_up_on_extension_reply(syncer, await syncer.hostaway.reservation(rid))
        except (HostawayError, HTTPError, ValueError, KeyError, TypeError):
            syncer.db.log("extension.reply_check_failed", "Could not check for an extension reply.",
                          level="warning", reservation_id=rid)


async def _review_live(syncer, calendar_only, owner, restore_holds):
    db = syncer.db
    calendar_enabled = calendar_enabled_for(db, owner)
    selected = selected_properties(db, owner)
    ai_enabled = bool(syncer.settings.extension_ai_api_key)
    if not calendar_enabled and (calendar_only or not (ai_enabled and selected)):
        return "Calendar holds are disabled."
    state = {}
    if owner == "Kurt":
        await scan_kurt(syncer, state, turnover_only=not ai_enabled, include_ended_holds=calendar_enabled)
    else:
        await scan_extensions(syncer, state, owner=owner, turnover_only=not ai_enabled,
                              include_ended_holds=calendar_enabled)
    now = syncer.now()
    by_listing = {}
    for row in state["rows"]:
        by_listing.setdefault(row["listing_id"], []).append(row)
    failures = 0
    report = {"changes": 0, "candidates": 0, "skipped": 0}
    for listing, rows in by_listing.items():
        if not live_property(db, listing, owner):
            continue
        if calendar_enabled:
            try:
                await update_holds(
                    syncer, listing, rows, now.date(), listing in selected_properties(db, owner),
                    report=report, owner=owner, restore_holds=restore_holds,
                )
            except Exception:
                failures += 1
                db.log("extension.live_calendar_failed",
                       f"Calendar change could not be verified for listing {listing}.", level="warning")
        if calendar_only:
            continue
        for row in rows:
            try:
                if listing not in selected_properties(db, owner) or not live_property(db, listing, owner):
                    break
                if (not row.get("error") and ai_enabled
                        and db.get_bool(f"extension_numbered_{owner.lower()}")
                        and await send_numbered_checkin(syncer, row, now, owner)):
                    continue
                due = row.get("checkout_checkin_due")
                checkout = row["departure_date"]
                if (row.get("error") or not due or not due <= now < due + timedelta(days=1) or
                        has_recent_definitive_reply(row, now) or
                        not date.fromisoformat(row["arrival_date"]) < now.astimezone(TZ).date() < date.fromisoformat(checkout)):
                    continue
                if not db.one("INSERT OR IGNORE INTO extension_live_messages VALUES (?,?) RETURNING reservation_id",
                          (row["id"], checkout)):
                    continue
                await syncer.hostaway.send_extension_checkin(row["id"], row["followup"])
                db.log("extension.live_message", "Sent checkout check-in.", reservation_id=row["id"])
            except Exception:
                db.log("extension.live_message_failed", "Checkout check-in could not be verified.",
                       reservation_id=row["id"], level="warning")
    if calendar_only:
        review_errors = sum(bool(row.get("error")) for row in state["rows"])
        return (f"Calendar review complete. {report['candidates']} proposed hold nights, "
                f"{report['changes']} verified calendar changes, {report['skipped']} unavailable or protected nights, "
                f"{report.get('failed_nights', 0)} night write or verification failures, "
                f"{failures} property failures, and "
                f"{review_errors} reservation review errors.")
