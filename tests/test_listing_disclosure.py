import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.db import DB
from app.listing_disclosure import DISCLOSURE, description_updates, rollout_disclosure, summary_length


def test_disclosure_preserves_description_and_moves_airbnb_overflow():
    lead = "Garden apartment. " * 20
    overflow = "The grocery store is two blocks away."
    original_space = "Existing amenities. 🌿"
    listing = {
        "airbnbListingUrl": "https://www.airbnb.com/rooms/1",
        "vrboListingUrl": "https://www.vrbo.com/1",
        "airbnbSummary": lead.rstrip() + "\n\n" + overflow + " " + "🌿" * 25,
        "airbnbSpace": original_space,
        "homeawayPropertyDescription": "Existing description.\n\nCheck-in information.",
    }
    changes = description_updates(listing)
    assert summary_length(changes["airbnbSummary"]) <= 500
    assert changes["airbnbSummary"] == DISCLOSURE + "\n\n" + lead.rstrip()
    assert changes["airbnbSpace"] == overflow + " " + "🌿" * 25 + "\n\n" + original_space
    assert changes["homeawayPropertyDescription"] == DISCLOSURE + "\n\n" + listing["homeawayPropertyDescription"]
    assert description_updates({**listing, **changes}) == {}


def test_rollout_updates_only_owned_mapped_listing_and_runs_once():
    listing = {"id": "1", "listingTags": ["Kurt"], "airbnbListingUrl": "https://www.airbnb.com/rooms/1",
               "airbnbSummary": "Original."}
    mike = {"id": "2", "listingTags": ["Mike"], "vrboListingUrl": "https://www.vrbo.com/2",
            "homeawayPropertyDescription": DISCLOSURE}
    unowned = {"id": "3", "listingTags": ["other"]}
    hostaway = SimpleNamespace(
        listings=AsyncMock(return_value=[listing, mike, unowned]),
        listing_details=AsyncMock(side_effect=[listing, {**listing, **description_updates(listing)}, mike]),
        update_listing_descriptions=AsyncMock(), export_listing_to_airbnb=AsyncMock(),
    )
    syncer = SimpleNamespace(db=DB(":memory:"), hostaway=hostaway)
    assert asyncio.run(rollout_disclosure(syncer))
    assert asyncio.run(rollout_disclosure(syncer))
    hostaway.listings.assert_awaited_once_with(active_only=True)
    hostaway.update_listing_descriptions.assert_awaited_once_with(1, {"airbnbSummary": DISCLOSURE + "\n\nOriginal."})
    hostaway.export_listing_to_airbnb.assert_awaited_once_with(1)
