"""Hostaway public API client."""
import asyncio
import logging
import re
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

BASE_URL = "https://api.hostaway.com/v1"
PAGE_SIZE = 100
EXTENSION_QUESTION_CHANNELS = ("sms", "email")

log = logging.getLogger(__name__)


def has_ntc(note: Any) -> bool:
    return isinstance(note, str) and bool(re.search(r"(?<!\w)NTC(?!\w)", note, re.I))


class HostawayError(Exception):
    pass


async def send_extension_question(hostaway, conversation_id: int, body: str) -> None:
    errors = []
    for channel in EXTENSION_QUESTION_CHANNELS:
        try:
            await hostaway.send_extension_message(conversation_id, body, communication_type=channel)
        except (HostawayError, httpx.HTTPError) as exc:
            errors.append(exc)
    if errors:
        raise errors[0]


class HostawayClient:
    def __init__(self, account_id: str, api_key: str, *,
                 load_token: Callable[[], str | None] = lambda: None,
                 save_token: Callable[[str], None] = lambda token: None,
                 http: httpx.AsyncClient | None = None):
        self._account_id = account_id
        self._api_key = api_key
        self._load_token = load_token
        self._save_token = save_token
        self._token: str | None = None
        self._note_lock = asyncio.Lock()
        self._http = http or httpx.AsyncClient(base_url=BASE_URL, timeout=30)

    async def close(self) -> None:
        await self._http.aclose()

    async def _fetch_token(self) -> str:
        if not self._account_id.strip() or not self._api_key.strip():
            raise HostawayError(
                "Hostaway login failed: the account ID and/or API key are empty. "
                "Enter them on the add-on's Configuration tab, save, then restart the add-on.")
        resp = await self._http.post(
            "/accessTokens",
            data={
                "grant_type": "client_credentials",
                "client_id": self._account_id,
                "client_secret": self._api_key,
                "scope": "general",
            },
        )
        if resp.status_code in (400, 401, 403):
            raise HostawayError(
                f"Hostaway login failed: HTTP {resp.status_code}. Hostaway rejected the account ID / API key. "
                "Check them on the add-on's Configuration tab (account ID = the numeric Client ID, "
                "API key = the Client Secret from Hostaway Settings > Hostaway API), save, then restart the add-on.")
        if resp.status_code != 200:
            raise HostawayError(f"Hostaway login failed: HTTP {resp.status_code}")
        token = resp.json()["access_token"]
        self._save_token(token)
        return token

    async def _request(self, method: str, path: str, *, retry_transient: bool = True, allow_empty: bool = False, **kwargs: Any) -> dict[str, Any]:
        if self._token is None:
            self._token = self._load_token()
        for attempt in range(4):
            if self._token is None:
                self._token = await self._fetch_token()
            resp = await self._http.request(
                method, path, headers={"Authorization": f"Bearer {self._token}"}, **kwargs
            )
            if resp.status_code in (401, 403):
                self._token = None
                if not retry_transient:
                    raise HostawayError(f"{method} {path}: HTTP {resp.status_code}; retry after a fresh read")
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                if not retry_transient:
                    raise HostawayError(f"{method} {path}: HTTP {resp.status_code}; retry after a fresh read")
                await asyncio.sleep(2 ** attempt)
                continue
            if allow_empty and resp.status_code in (200, 204) and not resp.content.strip():
                return {"status": "success"}
            if resp.status_code != 200:
                detail = " ".join((resp.text or "").split())[:300]  # Hostaway says why it refused
                raise HostawayError(f"{method} {path}: HTTP {resp.status_code}" + (f" - {detail}" if detail else ""))
            body = resp.json()
            if body.get("status") != "success":
                raise HostawayError(f"{method} {path}: {body.get('message', 'failed')}")
            return body
        raise HostawayError(f"{method} {path}: gave up after retries")

    async def _paged(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        offset = 0
        while True:
            body = await self._request(
                "GET", path, params={**params, "limit": PAGE_SIZE, "offset": offset}
            )
            page = body.get("result") or []
            results.extend(page)
            if len(page) < PAGE_SIZE:
                return results
            offset += PAGE_SIZE

    async def listings(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        params = {"includeResources": 1}
        if active_only:
            params["specialStatus[]"] = "active"
        return await self._paged("/listings", params)

    async def listing_details(self, listing_id: int) -> dict[str, Any]:
        """Read and verify a listing, including its owner tags."""
        if type(listing_id) is not int or listing_id <= 0:
            raise HostawayError("Invalid pricing listing")
        body = await self._request("GET", f"/listings/{listing_id}", params={"includeResources": 1})
        raw = body.get("result")
        if not isinstance(raw, dict) or str(raw.get("id")) != str(listing_id):
            raise HostawayError("Pricing listing identity mismatch")
        return raw

    async def listing_preview(self, listing_id: int) -> dict[str, Any]:
        """Export the allowlisted guest-facing fields for a private preview."""
        raw = await self.listing_details(listing_id)
        description = raw.get("description")
        sensitive = re.compile(
            r"\b(?:access|door|lock(?:box)?|keypad|gate|entry|wi[ -]?fi|guest|reservation|check[ -]?in)"
            r"\s+(?:pin|passcode|password|code|name|email|phone|id)\b"
            r"|\b(?:pin|passcode|password|api[ _-]?key|key code)\s*(?:is\b|[:=])",
            re.I,
        )
        description = "\n".join(
            "[redacted]" if sensitive.search(line) else line
            for line in description.splitlines()
        ) if isinstance(description, str) else ""

        amenity_ids = dict.fromkeys(str(item["amenityId"]) for item in raw.get("listingAmenities") or []
                                   if isinstance(item, dict) and "amenityId" in item)
        amenities = []
        if amenity_ids:
            catalog = (await self._request("GET", "/amenities")).get("result") or []
            names = {str(item["id"]): item["name"] for item in catalog
                     if isinstance(item, dict) and "id" in item and isinstance(item.get("name"), str)}
            amenities = list(dict.fromkeys(names[key] for key in amenity_ids if key in names))

        photos = []
        for item in raw.get("listingImages") or []:
            if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                continue
            try:
                url = urlsplit(item["url"])
            except ValueError:
                continue
            if url.scheme != "https" or not url.hostname or url.username or url.password or url.query:
                continue
            try:
                order = int(item.get("sortOrder", 0))
            except (ValueError, TypeError, OverflowError):
                order = 0
            photos.append((order, url._replace(fragment="").geturl()))
        photos.sort(key=lambda photo: photo[0])
        return {"description": description, "amenities": amenities,
                "photo_urls": [url for _, url in photos]}

    async def pricing_listing(self, listing_id: int) -> dict[str, Any]:
        raw = await self.listing_details(listing_id)
        return {k: raw.get(k) for k in ('id', 'currencyCode', 'timeZoneName', 'checkInTimeStart')}

    async def finance_fields(self, reservation_id: int) -> list[dict[str, Any]]:
        body = await self._request("GET", f"/financeField/{reservation_id}")
        fields = body.get("result")
        if not isinstance(fields, list) or not all(isinstance(field, dict) for field in fields):
            raise HostawayError("Unexpected Hostaway finance fields")
        return fields

    async def pricing_calendar(self, listing_id: int, start: str, end: str) -> list[dict[str, Any]]:
        """GET nightly calendar prices, never base prices."""
        from datetime import date, timedelta
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if type(listing_id) is not int or listing_id <= 0 or not 0 <= (last-first).days <= 4:
            raise HostawayError("Pricing calendar read range invalid")
        body = await self._request("GET", f"/listings/{listing_id}/calendar",
                                   params={"startDate": start, "endDate": end, "includeResources": 1})
        raw = body.get("result")
        if not isinstance(raw, list) or len(raw) > 5:
            raise HostawayError("Unexpected pricing calendar response")
        allowed = ('id', 'date', 'price', 'status', 'isAvailable', 'isProcessed', 'minimumStay', 'maximumStay',
                   'closedOnArrival', 'closedOnDeparture', 'countPendingUnits', 'countReservedUnits',
                   'countBlockingReservations', 'countBlockedUnits', 'countAvailableUnits',
                   'availableUnitsToSell', 'desiredUnitsToSell', 'updatedAt', 'updatedOn', 'note')
        days = []
        for day in raw:
            if not isinstance(day, dict) or not first <= date.fromisoformat(day.get('date', '')) <= last:
                raise HostawayError("Pricing calendar date mismatch")
            item = {k: day.get(k) for k in allowed}
            item['reservations'] = bool(day.get('reservations'))
            days.append(item)
        if {day['date'] for day in days} != {(first + timedelta(days=i)).isoformat() for i in range((last-first).days+1)}:
            raise HostawayError("Pricing calendar dates incomplete")
        return days

    async def apply_calendar_intervals(self, listing_id: int, intervals: list[dict]) -> None:
        await self._request("PUT", f"/listings/{listing_id}/calendarIntervals",
                            json=intervals, retry_transient=False, allow_empty=True)

    async def booking_report_reservations(self, departing_from: str) -> list[dict[str, Any]]:
        # A booking created in the window may have a future arrival/departure.
        return await self._paged("/reservations", {"departureStartDate": departing_from})

    async def recent_direct_reservations(self, created_from: str) -> list[dict[str, Any]]:
        return await self._paged("/reservations", {"dateType": "creation", "startDate": created_from,
                                                  "latestActivityStart": created_from})

    async def reservations(self, departing_from: str, *, listing_id: int | None = None,
                           arriving_by: str | None = None) -> list[dict[str, Any]]:
        """All reservations that depart on or after the given date (YYYY-MM-DD)."""
        params = {"departureStartDate": departing_from, "includeResources": 1}
        if listing_id is not None:
            params["listingId"] = listing_id
        if arriving_by is not None:
            params["arrivalEndDate"] = arriving_by
            params["includeResources"] = 0
        return await self._paged("/reservations", params)

    async def monthly_discount_multiplier(self, listing_id: int) -> float | None:
        body = await self._request("GET", f"/listings/{listing_id}")
        listing = body.get("result") or {}
        if str(listing.get("id")) != str(listing_id) or "monthlyDiscount" not in listing:
            raise HostawayError("Could not verify the listing's monthly discount")
        discount = listing["monthlyDiscount"]
        return None if discount is None else float(discount)

    async def set_monthly_discount_multiplier(self, listing_id: int, multiplier: float) -> None:
        await self._request("PUT", f"/listings/{listing_id}", json={"monthlyDiscount": multiplier},
                            retry_transient=False)

    async def update_listing_descriptions(self, listing_id: int, changes: dict[str, str]) -> None:
        if not changes or not changes.keys() <= {
            "airbnbSummary", "airbnbSpace", "homeawayPropertyDescription",
        }:
            raise HostawayError("Unexpected listing description fields")
        await self._request("PUT", f"/listings/{listing_id}", json=changes, retry_transient=False)

    async def export_listing_to_airbnb(self, listing_id: int) -> None:
        await self._request("POST", f"/listings/{listing_id}/export/airbnb", retry_transient=False,
                            allow_empty=True)

    async def reservation_logs(self, reservation_id: int) -> list[dict[str, Any]]:
        return await self._paged(f"/reservations/{reservation_id}/logs", {})

    async def reservation(self, reservation_id: int) -> dict[str, Any]:
        body = await self._request("GET", f"/reservations/{reservation_id}", params={"includeResources": 1})
        return body["result"]

    async def set_reservation_door_code(self, reservation_id: int, code: str) -> None:
        """Update only a verified guest PIN. Caller performs fresh identity and read-back checks."""
        if type(reservation_id) is not int or reservation_id <= 0 or not re.fullmatch(r"[0-9]{4}", code):
            raise HostawayError("Invalid reservation door code update")
        await self._request("PUT", f"/reservations/{reservation_id}", json={"doorCode": code},
                            retry_transient=False, allow_empty=True)

    async def append_ntc_note(self, reservation_id: int) -> dict[str, Any]:
        """Read-modify-write Guest Notes only; retries must re-read instead of replaying stale text."""
        async with self._note_lock:
            raw = await self.reservation(reservation_id)
            self._validate_note_reservation(raw, reservation_id)
            if has_ntc(raw["guestNote"]):
                return raw
            note = raw["guestNote"] or ""
            updated = note + ("" if not note or note.endswith("\n") else "\n") + "NTC"
            await self._request("PUT", f"/reservations/{reservation_id}", retry_transient=False,
                                json={"guestNote": updated})
            fresh = await self.reservation(reservation_id)
            self._validate_note_reservation(fresh, reservation_id)
            if not has_ntc(fresh["guestNote"]):
                raise HostawayError("NTC Guest Notes update was not confirmed")
            return fresh

    def _validate_note_reservation(self, raw: dict[str, Any], reservation_id: int) -> None:
        if str(raw.get("id")) != str(reservation_id):
            raise HostawayError("Reservation ID mismatch while updating Guest Notes")
        if raw.get("accountId") is not None and str(raw["accountId"]) != str(self._account_id):
            raise HostawayError("Reservation account mismatch while updating Guest Notes")
        if "guestNote" not in raw or raw["guestNote"] is not None and not isinstance(raw["guestNote"], str):
            raise HostawayError("Guest Notes were not returned as text; left unchanged")

    async def guest_messages(self, reservation_id: int) -> list[dict[str, Any]]:
        """Read only this reservation's sent messages. Bound work and fail closed if truncated."""
        found = await self._request("GET", "/conversations", params={"reservationId": reservation_id, "limit": 100})
        conversations = found.get("result") or []
        if len(conversations) >= 100:
            raise HostawayError("Too many conversations to safely scan")
        messages = []
        for c in conversations:
            if str(c.get("reservationId")) != str(reservation_id):
                continue
            if str(c.get("accountId")) != str(self._account_id):
                raise HostawayError("Conversation account mismatch")
            for offset in range(0, 1000, 100):
                await asyncio.sleep(0.25)  # pace read-only requests across occupied homes
                body = await self._request("GET", f"/conversations/{int(c['id'])}/messages",
                                           params={"limit": 100, "offset": offset, "includeScheduledMessages": 0})
                page = body.get("result") or []
                messages.extend(page)
                if len(page) < 100:
                    break
            else:
                raise HostawayError("Message scan reached its safety limit")
        return messages

    async def send_guest_message(self, reservation_id: int, body: str) -> None:
        """Post a message into the guest's conversation (goes out on the booking channel)."""
        found = await self._request("GET", "/conversations", params={"reservationId": reservation_id})
        conversations = [c for c in found.get("result") or []
                         if str(c.get("reservationId")) == str(reservation_id)]
        if not conversations:
            raise HostawayError(f"No conversation for reservation {reservation_id}")
        await self._request(
            "POST", f"/conversations/{conversations[0]['id']}/messages",
            json={"body": body, "communicationType": "channel"},
        )

    async def extension_conversation(self, reservation_id: int, listing_id: int | None = None) -> int:
        found = await self._request("GET", "/conversations", params={"reservationId": reservation_id})
        matches = [c for c in found.get("result") or []
                   if str(c.get("reservationId")) == str(reservation_id)
                   and str(c.get("accountId")) == str(self._account_id)
                   and (listing_id is None or str(c.get("listingMapId")) == str(listing_id))]
        if len(matches) != 1:
            raise HostawayError("Could not uniquely identify the guest’s conversation")
        return int(matches[0]["id"])

    async def send_extension_message(self, conversation_id: int, body: str,
                                     *, communication_type: str = "channel") -> None:
        await self._request("POST", f"/conversations/{conversation_id}/messages",
                            json={"body": body, "communicationType": communication_type}, retry_transient=False)

    async def send_extension_checkin(self, reservation_id: int, body: str) -> None:
        await send_extension_question(self, await self.extension_conversation(reservation_id), body)

    async def unified_webhooks(self) -> list[dict[str, Any]]:
        body = await self._request("GET", "/webhooks/unifiedWebhooks")
        return body.get("result") or []

    async def register_webhook(self, url: str) -> dict[str, Any]:
        """Point Hostaway's unified webhook at `url`. Already registered (same URL) is success, not an error."""
        existing = await self.unified_webhooks()
        for hook in existing:
            if hook.get("url") == url:
                if not hook.get("isEnabled"):
                    body = await self._request("PUT", f"/webhooks/unifiedWebhooks/{hook['id']}",
                                               json={"isEnabled": 1, "url": url})
                    return body["result"]
                return hook
        try:
            body = await self._request("POST", "/webhooks/unifiedWebhooks", json={"isEnabled": 1, "url": url})
        except HostawayError as exc:
            if existing:
                hosts = ", ".join(sorted({(h.get("url") or "").split("/")[2] if "//" in (h.get("url") or "") else "?"
                                          for h in existing}))
                raise HostawayError(f"{exc}. This Hostaway account already has {len(existing)} unified webhook(s) "
                                    f"(pointing to {hosts}). Remove or edit it in Hostaway under Settings > "
                                    "Hostaway API > Webhooks, then try again.") from exc
            raise
        return body["result"]
