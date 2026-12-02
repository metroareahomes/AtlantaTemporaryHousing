"""Send the initial inquiry messages for explicitly enabled listings."""
import re
from datetime import date, datetime, timedelta, timezone
from typing import NamedTuple

import httpx

from .extension_followup import conversation
from .extension_live import apply_hold_rules, hold_settings, live_property, owner_setting, selected_properties
from .extension_pricing import OWNERS
from .extension_preview import WAITING_FOR_GUEST, review_reservation, simulate_inquiry
from .hostaway import HostawayError
from .pricing import vacancy_issue


INQUIRY_STATUSES = frozenset({"inquiry", "pending", "unconfirmed"})
BOOKING_REQUEST_STATUSES = INQUIRY_STATUSES - {"inquiry"}
INQUIRY_WINDOW = timedelta(minutes=10)
WEBSITE_SOURCE = re.compile(r"ATH web [0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
WEBSITE_ACKNOWLEDGMENT = (
    "Thanks for your inquiry. We’re confirming the current guest’s checkout plans before we can "
    "confirm your dates. We’ll follow up once we have an update."
)


MINIMUM_MODES = {
    "off": "Off",
    "monitor": "Log only",
    "reply": "Log and reply when verified",
}
MINIMUM_QUESTION = re.compile(
    r"\b(?:min(?:imum)?[ -]+(?:stay|nights?|booking)|minimum length of stay"
    r"|shortest (?:stay|booking)|(?:fewest|min(?:imum)?) (?:number of )?nights)\b", re.I
)


class MinimumReply(NamedTuple):
    inquiry_thread: int
    body: str
    website: bool
    arrival: date
    departure: date


def minimum_mode(db, owner):
    if owner is None:
        return "off"
    mode = db.get_setting(owner_setting("extension_inquiry_minimum_mode", owner), "off")
    return mode if mode in MINIMUM_MODES else "off"


def calendar_minimum(day):
    value = str(day.get("minimumStay"))
    if re.fullmatch(r"[0-9]{1,4}", value) and int(value) > 0:
        return int(value)
    raise HostawayError("Hostaway did not provide a valid arrival-day minimum")


async def unanswered_thread(hostaway, rid, account, now, website):
    thread = conversation(await hostaway.guest_messages(rid), rid, account, now)
    if any(not incoming for _, incoming, _ in thread.values()):
        return None
    if not thread and not website:
        raise HostawayError("Inquiry conversation is not ready")
    return thread


async def check_minimum(syncer, raw, rid, listing, owner, arrival, departure, current_guests, website):
    """Measure short inquiries, and offer a verified response only when opted in."""
    mode = minimum_mode(syncer.db, owner)
    if mode == "off" or raw.get("status") != "inquiry":
        return None

    def record(outcome, detail):
        log_inquiry(syncer.db, rid, f"{owner} listing {listing}: {detail}",
                    kind=f"minimum_{outcome}")

    hostaway = syncer.hostaway
    short = None
    try:
        start, = await hostaway.inquiry_calendar(listing, arrival, arrival)
        minimum = calendar_minimum(start)
        requested = (departure - arrival).days
        short = requested < minimum
        if not short:
            record("met", f"{requested} nights requested, arrival minimum {minimum}.")
        if current_guests:
            if short:
                record("possible_overlap", f"{requested} nights requested, arrival minimum {minimum}. "
                       "Current-guest workflow has priority.")
            return None

        thread = None
        if not short:
            if requested > 365 or mode != "reply" or not fresh_inquiry(raw, syncer.now()):
                return None
            thread = await unanswered_thread(
                hostaway, rid, syncer.settings.hostaway_account_id, syncer.now(), website)
            if not thread or not any(MINIMUM_QUESTION.search(body) for _, _, body in thread.values()):
                return None

        checkout = arrival + timedelta(days=minimum) if short else departure
        if (checkout - arrival).days > 365:
            record("review", f"{requested} nights requested, arrival minimum {minimum}. Calendar range needs staff review.")
            return None

        days = {date.fromisoformat(day["date"]): day
                for day in await hostaway.inquiry_calendar(listing, arrival, checkout)}
        maximum = days[arrival].get("maximumStay")
        if calendar_minimum(days[arrival]) != minimum:
            raise HostawayError("Arrival minimum changed during the inquiry check")
        if (days[arrival].get("closedOnArrival") not in (None, 0, "0")
                or days[checkout].get("closedOnDeparture") not in (None, 0, "0")
                or (maximum not in (None, 0, "0") and int(maximum) < (checkout - arrival).days)
                or any(vacancy_issue(day) or day.get("availableUnitsToSell") in (0, "0")
                       for day_date, day in days.items() if day_date < checkout)):
            if short:
                record("other_block", f"{requested} nights requested, arrival minimum {minimum}. "
                       "The minimum-length stay also has a calendar restriction.")
            return None
    except (HostawayError, httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError):
        if short is not False:
            record("review", "Could not verify the calendar minimum and dates.")
        return None

    if short:
        record("short", f"{requested} nights requested, arrival minimum {minimum}. "
               "Minimum-length stay passed the calendar check.")
    if mode != "reply" or not fresh_inquiry(raw, syncer.now()):
        return None

    # Use the same verified inquiry conversation and response guard as the checkout workflow.
    if thread is None:
        thread = await unanswered_thread(
            hostaway, rid, syncer.settings.hostaway_account_id, syncer.now(), website)
        if thread is None:
            return None
    inquiry_thread = await hostaway.extension_conversation(rid, listing)
    body = f"Thanks for your inquiry. The calendar shows a {minimum}-night minimum for a {arrival:%B %d, %Y} check-in."
    if short:
        body += f" A checkout on {checkout:%B %d, %Y} would meet that minimum."
    return MinimumReply(inquiry_thread, body, website, arrival, departure)


def website_inquiry(raw):
    return (raw.get("status") == "inquiry" and str(raw.get("channelId")) == "2000"
            and WEBSITE_SOURCE.fullmatch(str(raw.get("source", ""))) is not None)


def fresh_inquiry(raw, now):
    try:
        created = datetime.fromisoformat(raw.get("insertedOn") or raw.get("reservationDate"))
    except (ValueError, TypeError):
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return timedelta(0) <= now - created <= INQUIRY_WINDOW


async def discover_website_inquiries(syncer):
    if not syncer.settings.extension_ai_api_key:
        return
    if not any(live_property(syncer.db, listing, owner) for owner in OWNERS
               for listing in selected_properties(syncer.db, owner)):
        return
    now = syncer.now()
    since = (now.astimezone(timezone.utc) - timedelta(days=1)).date().isoformat()
    for raw in await syncer.hostaway.recent_direct_reservations(since):
        if website_inquiry(raw) and fresh_inquiry(raw, now):
            queue_inquiry(syncer, raw, raw.get("id"))


def enabled_owner(syncer, listing):
    if getattr(syncer.settings, "extension_ai_api_key", None):
        return next((owner for owner in OWNERS if listing in selected_properties(syncer.db, owner)
                     and live_property(syncer.db, listing, owner)), None)


def enabled(syncer, listing):
    return enabled_owner(syncer, listing) is not None


def log_inquiry(db, rid, detail, *, kind="skipped", level="info"):
    db.log(f"extension.inquiry_{kind}", f"Inquiry {rid}: {detail}", level=level, reservation_id=rid)


def inquiry_identity_error(raw, reservation_id, account_id, listing_id=None):
    rid = str(reservation_id)
    if not rid.isascii() or not rid.isdecimal() or int(rid) <= 0 or str(raw.get("id")) != rid:
        return "Hostaway returned a missing or mismatched inquiry reservation ID."
    listing = str(raw.get("listingMapId"))
    if (not listing.isascii() or not listing.isdecimal() or int(listing) <= 0
            or (listing_id is not None and listing != str(listing_id))):
        return "Hostaway returned a missing or mismatched inquiry listing ID."
    # The reservation comes from the authenticated API. Before sending, the
    # conversation lookup independently requires the exact account, listing, and reservation.
    if raw.get("accountId") is not None and str(raw["accountId"]) != str(account_id):
        return "Hostaway returned a different account ID for the inquiry."
    return None


def queue_inquiry(syncer, reservation, reservation_id):
    if reservation.get("status") not in INQUIRY_STATUSES:
        return
    error = inquiry_identity_error(reservation, reservation_id, syncer.settings.hostaway_account_id)
    if error:
        return log_inquiry(syncer.db, reservation_id, error)
    listing_id = int(reservation["listingMapId"])
    if not enabled(syncer, listing_id):
        return log_inquiry(syncer.db, reservation_id, "Inquiry messaging is disabled for this listing.")
    queued = syncer.db.one("INSERT OR IGNORE INTO extension_live_inquiries(id,listing_id,received_at) "
                           "VALUES(?,?,?) RETURNING id", (reservation_id, listing_id, syncer.now().isoformat()))
    if queued:
        log_inquiry(syncer.db, reservation_id, "Queued for checkout confirmation review.", kind="queued")


async def prepare_inquiry(syncer, item, client):
    hostaway = syncer.hostaway
    rid, listing = item["id"], item["listing_id"]
    def skip(reason):
        log_inquiry(syncer.db, rid, reason)

    raw = await hostaway.reservation(rid)
    account = syncer.settings.hostaway_account_id
    status = raw.get("status")
    if status not in INQUIRY_STATUSES:
        return skip("The reservation status changed before review.")
    error = inquiry_identity_error(raw, rid, account, listing)
    if error:
        return skip(error)
    now = syncer.now()
    website = website_inquiry(raw)
    if website and not fresh_inquiry(raw, now):
        return skip("The website inquiry timestamp is outside the new-inquiry window.")
    arrival, departure = (date.fromisoformat(raw[key]) for key in ("arrivalDate", "departureDate"))
    if not now.date() <= arrival < departure:
        return skip("The requested dates are invalid or the arrival date is in the past.")
    guests = syncer.db.query(
        "SELECT id, listing_id, arrival_date, departure_date FROM reservations "
        "WHERE listing_id=? AND active=1 AND julianday(check_in_at)<=julianday(?) "
        "AND julianday(check_out_at)>julianday(?)",
        (listing, now.isoformat(), now.isoformat()),
    )
    minimum_reply = await check_minimum(
        syncer, raw, rid, listing, enabled_owner(syncer, listing), arrival, departure, guests, website,
    )
    if minimum_reply:
        return minimum_reply
    if len(guests) != 1:
        return skip("Expected exactly one checked-in reservation for this listing.")
    guest = guests[0]
    await review_reservation(syncer, client, guest)
    owner = enabled_owner(syncer, listing)
    guest, _ = apply_hold_rules(guest, hold_settings(syncer.db, owner)) if owner else (guest, set())
    result = simulate_inquiry(guest, arrival, departure,
                              checkout_confirmation_pending=website and guest.get("inquiry_followup_pending", False))
    if status in BOOKING_REQUEST_STATUSES:
        checkout = date.fromisoformat(guest["departure_date"])
        extension_end = guest.get("hold_end")
        possible_extension = (
            checkout < departure and guest.get("extension_status") in ("considering", "requested", "confirmed")
            and (extension_end is None or arrival < extension_end)
        )
        if arrival < checkout or possible_extension or result.get("inquirer") == WAITING_FOR_GUEST:
            syncer.db.log(
                "extension.booking_request_review",
                f"Booking request for listing {listing} ({arrival} to {departure}) needs review. "
                f"Current guest outlook: {guest.get('note', 'Unknown')}. {result['reason']}",
                level="warning", reservation_id=rid,
            )
    message = result.get("current_guest")
    if result.get("inquirer") != WAITING_FOR_GUEST or (not message and not website):
        return skip(result["reason"] + " No checkout confirmation was proposed for these dates.")
    checkout = guest["departure_date"]
    if message and syncer.db.one("SELECT 1 FROM extension_live_messages WHERE reservation_id=? AND checkout=?",
                     (guest["id"], checkout)):
        return skip("A checkout question has already been recorded for the current stay.")
    if await unanswered_thread(hostaway, rid, account, now, website) is None:
        return skip("The inquirer already has an outgoing Hostaway message.")
    inquiry_thread = await hostaway.extension_conversation(rid, listing)
    guest_thread = await hostaway.extension_conversation(guest["id"], listing) if message else None
    if guest_thread is not None and guest_thread == inquiry_thread:
        raise ValueError("Inquiry and reservation share a conversation")
    return guest, guest_thread, inquiry_thread, message, website


async def run_inquiries(syncer):
    db = syncer.db
    items = db.query("SELECT * FROM extension_live_inquiries WHERE attempts BETWEEN 0 AND 7 ORDER BY received_at LIMIT 20")
    if not items:
        return
    key = syncer.settings.extension_ai_api_key
    async with httpx.AsyncClient(base_url="https://api.openai.com", timeout=30,
                                 headers={"Authorization": f"Bearer {key}"}) as client:
        for item in items:
            rid, listing = item["id"], item["listing_id"]
            done = "UPDATE extension_live_inquiries SET attempts=-1 WHERE id=?"
            if not enabled(syncer, listing) or syncer.now() - datetime.fromisoformat(item["received_at"]) > INQUIRY_WINDOW:
                db.execute(done, (rid,))
                log_inquiry(db, rid, "The queue window expired or inquiry messaging was disabled.")
                continue
            try:
                action = await prepare_inquiry(syncer, item, client)
            except (HostawayError, httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
                db.execute("UPDATE extension_live_inquiries SET attempts=attempts+1 "
                           "WHERE id=? AND attempts BETWEEN 0 AND 7", (rid,))
                if item["attempts"] == 7:
                    log_inquiry(db, rid, "Could not verify inquiry messaging after eight attempts.",
                                kind="review_failed", level="warning")
                continue
            claim = db.one(done + " AND attempts BETWEEN 0 AND 7 RETURNING id", (rid,))
            owner = enabled_owner(syncer, listing)
            if not claim or not action or owner is None:
                continue
            if isinstance(action, MinimumReply):
                if minimum_mode(db, owner) == "reply":
                    try:
                        raw = await syncer.hostaway.reservation(rid)
                        if (inquiry_identity_error(raw, rid, syncer.settings.hostaway_account_id, listing)
                                or raw.get("status") != "inquiry"
                                or raw.get("arrivalDate") != action.arrival.isoformat()
                                or raw.get("departureDate") != action.departure.isoformat()
                                or not fresh_inquiry(raw, syncer.now())):
                            log_inquiry(db, rid, "The inquiry changed before the minimum-stay reply.")
                            continue
                        if not enabled(syncer, listing) or minimum_mode(db, owner) != "reply":
                            continue
                        await syncer.hostaway.send_extension_message(
                            action.inquiry_thread, action.body,
                            communication_type="email" if action.website else "channel",
                        )
                        log_inquiry(db, rid, "Sent the verified calendar minimum to the inquirer.", kind="minimum_sent")
                    except (HostawayError, httpx.HTTPError):
                        log_inquiry(db, rid, "Minimum-stay reply not confirmed. Check the inquiry conversation.",
                                    kind="send_failed", level="warning")
                continue
            guest, guest_thread, inquiry_thread, message, website = action
            if message:
                claim = db.one("INSERT OR IGNORE INTO extension_live_messages VALUES (?,?) RETURNING reservation_id",
                               (guest["id"], guest["departure_date"]))
                if not claim:
                    log_inquiry(db, rid, "A checkout question was already claimed for this stay.")
                    continue
            try:
                if message:
                    await syncer.hostaway.send_extension_message(guest_thread, message)
                if enabled(syncer, listing):
                    if website:
                        await syncer.hostaway.send_extension_message(inquiry_thread, WEBSITE_ACKNOWLEDGMENT,
                                                                     communication_type="email")
                    else:
                        await syncer.hostaway.send_extension_message(inquiry_thread, WAITING_FOR_GUEST)
                    detail = ("Asked the current guest and acknowledged the inquiry." if message else
                              "Acknowledged the website inquiry while awaiting the current guest’s reply.")
                    log_inquiry(db, rid, detail, kind="messages")
            except (HostawayError, httpx.HTTPError):
                log_inquiry(db, rid, "Inquiry messaging could not be completed. Check both conversations.",
                            kind="send_failed", level="warning")
