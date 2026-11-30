"""One-time update of the approved Airbnb and Vrbo listing disclosure."""

import json

from .alerts import OWNERS, owner_tag

DISCLOSURE = "Save 10% on your stay when you book 30 nights or more in your initial reservation."
SUMMARY_LIMIT = 500
SCOPE_KEY = "monthly_discount_disclosure_scope"
STATE_PREFIX = "monthly_discount_disclosure:"
BATCH_SIZE = 20


def prepend(text):
    return text if text.startswith(DISCLOSURE) else DISCLOSURE + ("\n\n" + text if text else "")


def summary_length(text):
    return len(text.encode("utf-16-le")) // 2


def description_updates(listing):
    changes = {}
    if listing.get("airbnbListingUrl"):
        summary = listing.get("airbnbSummary") or ""
        space = listing.get("airbnbSpace") or ""
        updated = prepend(summary)
        if summary_length(updated) > SUMMARY_LIMIT and updated != summary:
            available = SUMMARY_LIMIT - len(DISCLOSURE) - 2
            limit = available
            while summary_length(summary[:limit]) > available:
                limit -= 1
            boundary = summary.rfind("\n\n", 0, limit + 1)
            if boundary < limit // 2:
                boundary = max(summary.rfind(" ", 0, limit + 1), summary.rfind("\n", 0, limit + 1))
            if boundary < 1:
                boundary = limit
            updated = prepend(summary[:boundary].rstrip())
            overflow = summary[boundary:].lstrip()
            changes["airbnbSpace"] = overflow + ("\n\n" + space if space else "")
        if updated != summary:
            changes["airbnbSummary"] = updated
    if listing.get("vrboListingUrl"):
        description = listing.get("homeawayPropertyDescription") or ""
        updated = prepend(description)
        if updated != description:
            changes["homeawayPropertyDescription"] = updated
    return changes


async def rollout_disclosure(syncer):
    db, hostaway = syncer.db, syncer.hostaway
    scope = db.get_setting(SCOPE_KEY)
    if scope == "complete":
        return True
    if scope is None:
        eligible = sorted({int(raw["id"]) for raw in await hostaway.listings(active_only=True)
                           if owner_tag(raw) in OWNERS})
        if not eligible:
            raise ValueError("Hostaway did not return any active Kurt or Mike listings")
        scope = json.dumps(eligible)
        db.set_setting(SCOPE_KEY, scope)
    scope_ids = json.loads(scope)
    pending = [listing_id for listing_id in scope_ids
               if db.get_setting(f"{STATE_PREFIX}{listing_id}") not in {"saved", "skipped", "review"}]
    for listing_id in pending[:BATCH_SIZE]:
        key = f"{STATE_PREFIX}{listing_id}"
        try:
            listing = await hostaway.listing_details(listing_id)
            if owner_tag(listing) not in OWNERS or not (listing.get("airbnbListingUrl") or listing.get("vrboListingUrl")):
                db.set_setting(key, "skipped")
                continue
            changes = description_updates(listing)
            airbnb_pending = db.get_setting(key) == "airbnb_pending"
            if "airbnbSummary" in changes:
                db.set_setting(key, "airbnb_pending")
                airbnb_pending = True
            if changes:
                await hostaway.update_listing_descriptions(listing_id, changes)
                updated = await hostaway.listing_details(listing_id)
                if any((updated.get(field) or "").replace("\r\n", "\n").rstrip()
                       != value.replace("\r\n", "\n").rstrip() for field, value in changes.items()):
                    raise ValueError("Hostaway description readback differed")
            if listing.get("airbnbListingUrl") and airbnb_pending:
                await hostaway.export_listing_to_airbnb(listing_id)
            db.set_setting(key, "saved")
        except Exception as exc:
            attempts_key = key + ":attempts"
            attempts = int(db.get_setting(attempts_key, "0")) + 1
            db.set_setting(attempts_key, str(attempts))
            if attempts >= 3:
                db.set_setting(key, "review")
            db.log("listing.disclosure_failed",
                   f"Listing {listing_id}: discount disclosure could not be verified ({type(exc).__name__}).",
                   level="warning")
    done = [db.get_setting(f"{STATE_PREFIX}{listing_id}") for listing_id in scope_ids]
    saved = done.count("saved")
    skipped = done.count("skipped")
    review = done.count("review")
    if saved + skipped + review == len(scope_ids):
        db.set_setting(SCOPE_KEY, "complete")
        db.log("listing.disclosure", f"Discount disclosure finished: {saved} verified in Hostaway, "
               f"{skipped} skipped for missing channels or changed ownership, {review} need review.")
        return True
    db.log("listing.disclosure", f"Discount disclosure: {saved} of {len(scope_ids)} verified in Hostaway.")
    return False
