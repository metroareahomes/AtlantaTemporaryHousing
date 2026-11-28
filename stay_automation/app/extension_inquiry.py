"""Send the initial inquiry messages for explicitly enabled listings."""
import re
from datetime import date, datetime, timedelta, timezone

import httpx

from .extension_followup import conversation
from .extension_live import live_property, selected_properties
from .extension_pricing import OWNERS
from .extension_preview import WAITING_FOR_GUEST, review_reservation, simulate_inquiry
from .hostaway import HostawayError


INQUIRY_STATUSES = frozenset({"inquiry", "pending", "unconfirmed"})
BOOKING_REQUEST_STATUSES = INQUIRY_STATUSES - {"inquiry"}
INQUIRY_WINDOW = timedelta(minutes=10)
WEBSITE_SOURCE = re.compile(r"ATH web [0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
WEBSITE_ACKNOWLEDGMENT = (
    "Thanks for your inquiry. We’re confirming the current guest’s checkout plans before we can "
    "confirm your dates. We’ll follow up once we have an update."
)


def enabled(syncer, listing):
    return (bool(getattr(syncer.settings, "extension_ai_api_key", None))
            and any(listing in selected_properties(syncer.db, owner) and live_property(syncer.db, listing, owner)
                    for owner in OWNERS))


def queue_inquiry(syncer, reservation, reservation_id):
    listing = reservation.get("listingMapId")
    if (reservation.get("status") in INQUIRY_STATUSES and type(listing) is int and enabled(syncer, listing)
            and str(reservation.get("id")) == str(reservation_id)
            and str(reservation.get("accountId")) == str(syncer.settings.hostaway_account_id)):
        syncer.db.execute("INSERT OR IGNORE INTO extension_live_inquiries(id,listing_id,received_at) VALUES(?,?,?)",
                          (reservation_id, listing, syncer.now().isoformat()))


async def prepare_inquiry(syncer, item, client):
    hostaway = syncer.hostaway
    rid, listing = item["id"], item["listing_id"]
    raw = await hostaway.reservation(rid)
    account = syncer.settings.hostaway_account_id
    status = raw.get("status")
    if (status not in INQUIRY_STATUSES or str(raw.get("id")) != str(rid)
            or str(raw.get("accountId")) != str(account) or str(raw.get("listingMapId")) != str(listing)):
        return
    now = syncer.now()
    website = (status == "inquiry" and str(raw.get("channelId")) == "2000"
               and WEBSITE_SOURCE.fullmatch(str(raw.get("source", ""))) is not None)
    if website:
        # A later update to an older inquiry (including approval) must not count as a new request.
        created = datetime.fromisoformat(raw.get("insertedOn") or raw["reservationDate"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if not timedelta(0) <= now - created <= INQUIRY_WINDOW:
            return
    arrival, departure = (date.fromisoformat(raw[key]) for key in ("arrivalDate", "departureDate"))
    if not now.date() <= arrival < departure:
        return
    guests = syncer.db.query(
        "SELECT id, listing_id, arrival_date, departure_date FROM reservations "
        "WHERE listing_id=? AND active=1 AND julianday(check_in_at)<=julianday(?) "
        "AND julianday(check_out_at)>julianday(?)",
        (listing, now.isoformat(), now.isoformat()),
    )
    if len(guests) != 1:
        return
    guest = guests[0]
    await review_reservation(syncer, client, guest)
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
        return
    checkout = guest["departure_date"]
    if message and syncer.db.one("SELECT 1 FROM extension_live_messages WHERE reservation_id=? AND checkout=?",
                     (guest["id"], checkout)):
        return
    thread = conversation(await hostaway.guest_messages(rid), rid, account, now)
    if any(not incoming for _, incoming, _ in thread.values()):
        return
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
                continue
            try:
                action = await prepare_inquiry(syncer, item, client)
            except (HostawayError, httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
                db.execute("UPDATE extension_live_inquiries SET attempts=attempts+1 WHERE id=?", (rid,))
                if item["attempts"] == 7:
                    db.log("extension.inquiry_review_failed", "Could not verify inquiry messaging.", level="warning",
                           reservation_id=rid)
                continue
            db.execute(done, (rid,))
            if not action or not enabled(syncer, listing):
                continue
            guest, guest_thread, inquiry_thread, message, website = action
            if message:
                claim = db.one("INSERT OR IGNORE INTO extension_live_messages VALUES (?,?) RETURNING reservation_id",
                               (guest["id"], guest["departure_date"]))
                if not claim:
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
                    db.log("extension.inquiry_messages", detail, reservation_id=rid)
            except (HostawayError, httpx.HTTPError):
                db.log("extension.inquiry_send_failed", "Inquiry messaging could not be completed. Check both conversations.",
                       level="warning", reservation_id=rid)
