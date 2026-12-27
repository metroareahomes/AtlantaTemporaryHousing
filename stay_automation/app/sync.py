"""Keeps the local tables in step with Hostaway and Home Assistant."""
import asyncio
import hashlib
import hmac
import json
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .extension_inquiry import queue_inquiry
from .extension_live import follow_up_on_extension_reply
from .extension_pricing import ExtensionPricing
from .config import Settings
from .db import DB, utcnow
from .matching import match_lock
from .monthly_discount import LISTING_ID, portfolio_listing_ids, record_original_nights
from .reservations import changes, normalize
from .alerts import owner_tag

log = logging.getLogger(__name__)

RESERVATION_FIELDS = (
    "listing_id", "guest_name", "status", "active", "arrival_date", "departure_date",
    "check_in_at", "check_out_at", "door_code",
)
class Syncer:
    def __init__(self, db: DB, settings: Settings, hostaway, ha):
        self.db = db
        self.extension_pricing = ExtensionPricing(self)
        self.extension_calendar_lock = asyncio.Lock()
        self.extension_assessment_lock = asyncio.Lock()
        self.settings = settings
        self.hostaway = hostaway
        self.ha = ha
        self.tz = ZoneInfo(settings.timezone)
        self._code_key = self._secret("code_hash_key")
        self.manual_sync_lock = asyncio.Lock()
        self.on_thermostats = None  # ClimateManager.tick_property; set from main
        self._thermostat_wake: set[int] = set()
        self.temperature_pauses = None

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def _secret(self, key: str) -> str:
        value = self.db.get_setting(key)
        if not value:
            value = secrets.token_hex(32)
            self.db.set_setting(key, value)
        return value

    def code_hash(self, code: str) -> str:
        """Lock codes are stored only as keyed hashes; enough to answer "is this code in the lock?"."""
        return hmac.new(self._code_key.encode(), code.encode(), hashlib.sha256).hexdigest()

    # ---- properties -------------------------------------------------------

    async def import_listings(self, *, listings: list[dict[str, Any]] | None = None) -> int:
        if listings is None:
            listings = await self.hostaway.listings()
        added = 0
        for listing in listings:
            listing_owner = owner_tag(listing)
            hostaway_name = listing.get("internalListingName") or listing.get("name") or str(listing["id"])
            address = listing.get("address") or listing.get("street")
            existing = self.db.one(
                "SELECT id FROM properties WHERE hostaway_listing_id = ?", (listing["id"],)
            )
            if existing:
                self.db.execute(
                    "UPDATE properties SET hostaway_name = ?, address = ? WHERE id = ?",
                    (hostaway_name, address, existing["id"]),
                )
            else:
                self.db.execute(
                    "INSERT INTO properties(hostaway_listing_id, hostaway_name, name, address) VALUES(?, ?, ?, ?)",
                    (listing["id"], hostaway_name, hostaway_name, address),
                )
                added += 1
            if listing_owner is not None:
                self.db.execute("UPDATE properties SET owner_scope=? WHERE hostaway_listing_id=?",
                                (listing_owner, listing["id"]))
        if added:
            self.db.log("properties.imported", f"{added} new properties from Hostaway")
        return added

    # ---- locks ------------------------------------------------------------

    async def discover_locks(self) -> int:
        locks = await self.ha.schlage_locks()
        if not locks and self.db.one("SELECT 1 FROM locks"):
            self.db.log("lock.refresh_empty",
                        "Home Assistant returned no Schlage locks; left the existing list alone",
                        level="warning")
            return 0
        live = {lock["entity_id"] for lock in locks}
        properties = self.db.query("SELECT id, name, hostaway_name, address FROM properties")
        matched = 0
        for lock in locks:
            existing = self.db.one("SELECT * FROM locks WHERE entity_id = ?", (lock["entity_id"],))
            if existing is None:
                self.db.execute(
                    "INSERT INTO locks(entity_id, name, state, seen_at) VALUES(?, ?, ?, ?)",
                    (lock["entity_id"], lock["name"], lock["state"], utcnow()),
                )
                self.db.log("lock.found", f"New lock {lock['name']} ({lock['entity_id']})")
                existing = self.db.one("SELECT * FROM locks WHERE entity_id = ?", (lock["entity_id"],))
            else:
                self.db.execute(
                    "UPDATE locks SET name = ?, state = ?, seen_at = ? WHERE id = ?",
                    (lock["name"], lock["state"], utcnow(), existing["id"]),
                )
            if existing["match_source"] is None:
                property_id = match_lock(lock["name"], properties)
                if property_id is not None:
                    self.db.execute(
                        "UPDATE locks SET property_id = ?, match_source = 'auto' WHERE id = ?",
                        (property_id, existing["id"]),
                    )
                    self.db.log("lock.matched", f"{lock['name']} matched automatically",
                                property_id=property_id)
                    matched += 1
        for row in self.db.query("SELECT id, entity_id, name FROM locks"):
            if row["entity_id"] in live:
                continue
            self.db.execute("DELETE FROM locks WHERE id = ?", (row["id"],))
            self.db.log("lock.gone", f"{row['name']} is no longer on this Schlage account ({row['entity_id']})")
        return matched

    def assign_lock(self, lock_id: int, property_id: int | None) -> None:
        """Manual assignment from the dashboard; auto-matching never overrides it."""
        self.db.execute(
            "UPDATE locks SET property_id = ?, match_source = 'manual' WHERE id = ?",
            (property_id, lock_id),
        )

    async def refresh_lock_state(self, lock: dict[str, Any]) -> bool:
        """Update only the selected saved state. Code-read success is not proof of availability."""
        try:
            state = await self.ha.lock_state(lock['entity_id'])
            if state not in {'locked', 'unlocked', 'locking', 'unlocking', 'jammed', 'open', 'opening', 'unavailable', 'unknown'}:
                return False
            # The existing dashboard uses unavailable for its offline warning. Unknown is also
            # unconfirmed, so do not clear an old warning based on an unknown response.
            if state == 'unknown':
                state = 'unavailable'
            self.db.execute('UPDATE locks SET state=?, seen_at=? WHERE id=? AND entity_id=?',
                            (state, utcnow(), lock['id'], lock['entity_id']))
            return True
        except Exception:
            self.db.log('lock.state_read_failed', f"Could not refresh saved availability for {lock['name']}; previous state retained.",
                        level='warning', property_id=lock['property_id'])
            return False

    async def read_lock_codes(self, lock: dict[str, Any]) -> bool:
        try:
            codes = await self.ha.get_codes(lock["entity_id"])
        except Exception as exc:  # network, HA or Schlage cloud
            self.db.execute("UPDATE locks SET codes_error = ? WHERE id = ?",
                            (str(exc)[:300] or type(exc).__name__, lock["id"]))
            self.db.log("lock.read_failed", f"Could not read codes from {lock['name']}: {exc}",
                        level="warning", property_id=lock["property_id"])
            return False
        self.store_lock_snapshot(lock["id"], codes)
        return True

    def store_lock_snapshot(self, lock_id: int, codes: dict[str, str]) -> None:
        self.db.execute(
            "UPDATE locks SET code_hashes = ?, code_names = ?, codes_read_at = ?, codes_error = NULL "
            "WHERE id = ?",
            (json.dumps(sorted(self.code_hash(c) for c in codes.values())),
             json.dumps(sorted(codes)), utcnow(), lock_id),
        )

    # ---- reservations -----------------------------------------------------

    def reservations_for(self, property_id: int) -> list[dict[str, Any]]:
        """Bookings of a home. door_code is the code the guest should use: one staff typed in on the dashboard
        wins over the one Hostaway generated (kept as hostaway_code)."""
        rows = self.db.query(
            "SELECT r.*, g.code AS protected_code FROM reservations r JOIN properties p ON p.hostaway_listing_id = r.listing_id "
            "LEFT JOIN door_code_guards g ON g.reservation_id=r.id AND g.listing_id=r.listing_id AND g.state IN ('protected','staff') "
            "WHERE p.id = ? ORDER BY r.check_in_at",
            (property_id,),
        )
        for r in rows:
            r["hostaway_code"] = r["door_code"]
            if r["override_code"]:
                r["door_code"] = r["override_code"]
            elif r["protected_code"]:
                r["door_code"] = r["protected_code"]
        return rows

    def _note_missing_code(self, raw: dict[str, Any], new: dict[str, Any]) -> None:
        """A booking arriving soon has no doorCode in the Hostaway API. Record which other fields carry a value
        (names only, never the values) so we can tell whether Hostaway keeps the code somewhere else."""
        if not new["active"] or new["door_code"]:
            return
        if new["arrival_date"] > (self.now().date() + timedelta(days=2)).isoformat():
            return
        if self.db.one("SELECT 1 FROM events WHERE kind = 'hostaway.nocode' AND reservation_id = ?", (new["id"],)):
            return
        words = ("code", "lock", "access", "pin")
        hints = [k for k, v in raw.items() if k != "doorCode" and v not in (None, "", [], {}, 0)
                 and any(w in k.lower() for w in words)]
        for field in raw.get("customFieldValues") or []:
            name = ((field or {}).get("customField") or {}).get("name") or ""
            if (field or {}).get("value") and any(w in name.lower() for w in words):
                hints.append(f"custom field '{name}'")
        self.db.log("hostaway.nocode",
                    f"Reservation {new['id']} has no doorCode in the Hostaway API. "
                    f"Other code-like fields with a value: {', '.join(hints) if hints else 'none'}",
                    level="warning", reservation_id=new["id"])

    def upsert_reservation(self, raw: dict[str, Any]) -> list[str]:
        new = normalize(raw, self.tz, self.settings.default_checkin_hour,
                        self.settings.default_checkout_hour)
        self._note_missing_code(raw, new)
        old = self.db.one("SELECT * FROM reservations WHERE id = ?", (new["id"],))
        what = changes(old, new)
        if old is None:
            self.db.execute(
                f"INSERT INTO reservations(id, {', '.join(RESERVATION_FIELDS)}, updated_at) "
                f"VALUES(?, {', '.join('?' for _ in RESERVATION_FIELDS)}, ?)",
                (new["id"], *(new[f] for f in RESERVATION_FIELDS), utcnow()),
            )
        elif any(old[f] != new[f] for f in RESERVATION_FIELDS):
            self.db.execute(
                f"UPDATE reservations SET {', '.join(f'{f} = ?' for f in RESERVATION_FIELDS)}, "
                "updated_at = ? WHERE id = ?",
                (*(new[f] for f in RESERVATION_FIELDS), utcnow(), new["id"]),
            )
        if old and (not new["active"] or new["status"] == "ownerStay" or old["listing_id"] != new["listing_id"]):
            # A staff-confirmed active-stay PIN is also scoped to the original booking and home.
            if self.db.one("SELECT 1 FROM door_code_guards WHERE reservation_id=? AND state='staff'", (new["id"],)):
                self.db.execute("UPDATE reservations SET override_code=NULL WHERE id=?", (new["id"],))
            # Never carry a communicated access code into a moved/cancelled booking.
            self.db.execute("INSERT INTO door_code_guards(reservation_id,listing_id,state) VALUES(?,?,'revoked') "
                            "ON CONFLICT(reservation_id) DO UPDATE SET state='revoked',code=NULL,message_id=NULL",
                            (new["id"], new["listing_id"]))
        if old and new["active"] and old["door_code"] and old["door_code"] != new["door_code"]:
            self.db.log("code.guard_drift", f"Reservation {new['id']}: Hostaway door code changed",
                        reservation_id=new["id"], level="warning")
        if any(x in what for x in ("code_set", "code_changed", "extended", "shortened", "arrival_changed")):
            self.db.execute("UPDATE door_code_guards SET next_scan=0 WHERE reservation_id=?", (new["id"],))
        if what:
            # Let the lock logic look at this home on its next pass, and at the old home if the booking moved.
            listing_ids = {new["listing_id"], old["listing_id"] if old else new["listing_id"]}
            homes = self.db.query(
                f"SELECT id, hostaway_listing_id FROM properties "
                f"WHERE hostaway_listing_id IN ({', '.join('?' for _ in listing_ids)})",
                tuple(listing_ids),
            )
            for home in homes:
                self.db.execute("UPDATE locks SET next_check_at = NULL WHERE property_id = ?", (home["id"],))
                self.db.execute("UPDATE thermostats SET retry_after = NULL WHERE property_id = ?", (home["id"],))
                self._thermostat_wake.add(home["id"])
            prop = next((h for h in homes if h["hostaway_listing_id"] == new["listing_id"]), None)
            self.db.log(
                "reservation." + what[0],
                f"Reservation {new['id']}: {', '.join(what)} "
                f"({new['arrival_date']} to {new['departure_date']})",
                property_id=prop["id"] if prop else None,
                reservation_id=new["id"],
            )
        owner = owner_tag(raw)
        if owner is not None:
            self.db.execute("UPDATE reservations SET owner_scope=? WHERE id=?", (owner, new['id']))
        if self.temperature_pauses:
            self.temperature_pauses.remember_field(raw)
        return what

    async def wake_thermostats(self) -> None:
        """Apply occupied/vacant as soon as Hostaway creates, cancels, or changes a stay."""
        ids = list(self._thermostat_wake)
        self._thermostat_wake.clear()
        if not self.on_thermostats:
            return
        for property_id in ids:
            await self.on_thermostats(property_id)

    async def manual_sync(self, owner: str) -> int:
        async with self.manual_sync_lock:
            listings = await self.hostaway.listings()
            if owner:
                listings = [listing for listing in listings if owner_tag(listing) == owner]
            await self.import_listings(listings=listings)
            listing_ids = {str(listing["id"]) for listing in listings} if owner else None
            return await self.sync_reservations(listing_ids=listing_ids, refresh_thermostats=False)

    async def sync_reservations(self, *, listing_ids: set[str] | None = None,
                                refresh_thermostats: bool = True) -> int:
        since = (self.now().date() - timedelta(days=1)).isoformat()
        changed = 0
        if listing_ids is not None and not listing_ids:
            return 0
        for raw in await self.hostaway.reservations(since):
            if listing_ids is not None and str(raw.get("listingMapId")) not in listing_ids:
                continue
            if self.upsert_reservation(raw):
                changed += 1
        if listing_ids is None:
            self.db.set_setting("last_sync_at", utcnow())
        if refresh_thermostats:
            await self.wake_thermostats()
        return changed

    async def fix_addon_slug(self) -> bool:
        """The webhook automation must name this add-on by its real Supervisor slug, or Home Assistant answers
        'App ... does not exist' and every Hostaway webhook is lost. Set it right whenever it is wrong."""
        if not self.settings.is_addon:
            return False
        slug = await self.ha.own_slug()
        if not slug or slug == self.db.get_setting("addon_slug"):
            return False
        self.db.set_setting("addon_slug", slug)
        webhook_id = self.db.get_setting("webhook_id")
        if webhook_id:
            await self.ha.create_webhook_automation(webhook_id, slug)
        self.db.log("setup.webhook", f"Webhook automation now points at this add-on ({slug})")
        return True

    async def handle_webhook(self, payload: Any) -> list[str]:
        """Hostaway unified webhook. The payload only tells us which reservation; the API is the truth."""
        try:
            self.extension_pricing.receive(payload)
        except Exception:
            self.db.log("pricing.extension_failed", "Could not record an extension webhook event.", level="warning")
        payload = _decode_webhook(payload)
        if _other_object(payload):
            inquiry_id = _incoming_message_reservation_id(payload, self.settings.hostaway_account_id)
            if inquiry_id is not None and self.settings.extension_ai_api_key:
                raw = await self.hostaway.reservation(inquiry_id)
                queue_inquiry(self, raw, inquiry_id)
                await follow_up_on_extension_reply(self, raw)
            return []
        self.db.set_setting("last_webhook_at", utcnow())
        reservation_id = webhook_reservation_id(payload, self.settings.hostaway_account_id)
        if reservation_id is None:
            # Say what it was (field names only, no guest data) so a "never" can be told from "ignored".
            self.db.log("webhook.ignored", "Webhook received but not a reservation I can use: " + _shape(payload),
                        level="warning")
            return []
        raw = await self.hostaway.reservation(reservation_id)
        listing_id = str(raw.get("listingMapId"))
        if ((self.settings.bentley_monthly_discount_pilot and listing_id == str(LISTING_ID))
                or (self.settings.portfolio_monthly_discount and listing_id.isascii() and listing_id.isdecimal()
                    and int(listing_id) in portfolio_listing_ids(self.db))):
            record_original_nights(self.db, raw)
        queue_inquiry(self, raw, reservation_id)
        self.db.log("webhook.received", f"Webhook for reservation {reservation_id}")
        what = self.upsert_reservation(raw)
        await self.wake_thermostats()
        return what


def _decode_webhook(payload: Any) -> Any:
    for _ in range(2):
        if not isinstance(payload, str):
            break
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            break
    return payload


def _other_object(payload: Any) -> bool:
    return isinstance(payload, dict) and payload.get("object") not in (None, "reservation")


def _incoming_message_reservation_id(payload: dict, account_id: str) -> int | None:
    if payload.get("object") != "conversationMessage" or payload.get("event") != "message.received":
        return None
    message = payload.get("data", payload)
    if not isinstance(message, dict) or message.get("isIncoming") not in (1, "1"):
        return None
    if any(str(item["accountId"]) != str(account_id)
           for item in (payload, message) if item.get("accountId") is not None):
        return None
    reservation_id = str(message.get("reservationId"))
    if reservation_id.isascii() and reservation_id.isdecimal() and int(reservation_id) > 0:
        return int(reservation_id)
    return None


def _shape(payload: Any) -> str:
    """Top-level field names of a webhook body, plus its event and object labels. Never values like names."""
    for _ in range(2):
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                return "not JSON"
    if not isinstance(payload, dict):
        return type(payload).__name__
    labels = " ".join(f"{k}={str(payload[k])[:40]}" for k in ("object", "event") if k in payload)
    return f"fields: {', '.join(sorted(payload)[:15])}" + (f"; {labels}" if labels else "")


def webhook_reservation_id(payload: Any, account_id: str) -> int | None:
    payload = _decode_webhook(payload)
    if not isinstance(payload, dict):
        return None
    if payload.get("accountId") and str(payload["accountId"]) != str(account_id):
        return None
    if payload.get("object") not in (None, "reservation"):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    try:
        if data.get("accountId") is not None and str(data["accountId"]) != str(account_id):
            return None
        if payload.get("object") == "reservation":
            return int(data.get("id") or payload["objectId"])
        return int(data["id"]) if "listingMapId" in data else None
    except (KeyError, TypeError, ValueError):
        return None
