"""Send the initial inquiry messages for explicitly enabled listings."""
import re
from datetime import date, datetime, timedelta, timezone

import httpx

from .extension_followup import conversation
from .extension_live import apply_hold_rules, hold_settings, live_property, selected_properties
from .extension_pricing import OWNERS
from .extension_preview import WAITING_FOR_GUEST, review_reservation, simulate_inquiry
from .hostaway import HostawayError, send_extension_question


INQUIRY_STATUSES = frozenset({"inquiry", "pending", "unconfirmed"})
BOOKING_REQUEST_STATUSES = INQUIRY_STATUSES - {"inquiry"}
INQUIRY_WINDOW = timedelta(minutes=10)
WEBSITE_SOURCE = re.compile(r"ATH web [0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
WEBSITE_ACKNOWLEDGMENT = (
    "Thanks for your inquiry. We’re confirming the current guest’s checkout plans before we can "
    "confirm your dates. We’ll follow up once we have an update."
)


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
    thread = conversation(await hostaway.guest_messages(rid), rid, account, now)
    if any(not incoming for _, incoming, _ in thread.values()):
        return skip("The inquirer already has an outgoing Hostaway message.")
    if not thread and not website:
        raise HostawayError("Inquiry conversation is not ready")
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
                db.execute("UPDATE extension_live_inquiries SET attempts=attempts+1 WHERE id=?", (rid,))
                if item["attempts"] == 7:
                    log_inquiry(db, rid, "Could not verify inquiry messaging after eight attempts.",
                                kind="review_failed", level="warning")
                continue
            db.execute(done, (rid,))
            if not action or not enabled(syncer, listing):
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
                    await send_extension_question(syncer.hostaway, guest_thread, message)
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
