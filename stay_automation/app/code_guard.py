"""Protect the exact guest-facing door PIN, not a mutable phone-derived PIN.

Never infer from a phone number, an unsent message, a guest reply, or an
ambiguous instruction. Store PINs only in the existing private add-on DB.
"""
import asyncio
import html
import re
from datetime import datetime, timedelta
from typing import Any

from .reservations import normalize

LABEL = r"(?:\b(?:front\s+door|door|entry|keypad|lock)\s+(?:access\s+)?(?:code|pin)\b|\b(?:code|pin)\s+(?:for|to)\s+(?:the\s+)?(?:front\s+)?door\b)"
PIN = re.compile(LABEL + r"\s*(?:is\s*)?(?:[:=–—-]\s*)?\s*([0-9]{4})(?![0-9\-])", re.I)
# Do not interpret URLs, phone numbers, dates, or an unlabelled four-digit number.
CORRECTION = re.compile(r"\b(?:(?:your\s+)?(?:new|updated|replacement|corrected)\s+(?:door\s+|entry\s+|keypad\s+)?(?:code|pin)|your\s+(?:code|pin))\s*(?:(?:is(?:\s+now)?|will be|would be)\s*)?(?:[:=–—-]\s*)?([0-9]{4})(?![0-9-])|\b([0-9]{4})\s+(?:is|will be|would be|as)\s+(?:your\s+|the\s+|their\s+)?(?:new|updated|replacement|corrected)\s+(?:door\s+)?(?:code|pin)\b", re.I)
BACKUP = re.compile(r"\b(?:backup|temporary|emergency|old|previous|invalid|expired)\b|\b(?:do not|don.t)\s+use\b", re.I)


def sent_codes(messages, reservation, account, now, *, corrections=None):
    """Return exact code evidence from verified outgoing, sent, reservation-scoped messages."""
    evidence = {}
    for m in messages:
        if not isinstance(m, dict) or m.get("status") != "sent" or str(m.get("isIncoming")).lower() not in ("0", "false"):
            continue
        if (str(m.get("reservationId")) != str(reservation["id"])
                or str(m.get("listingMapId")) != str(reservation["listing_id"])
                or str(m.get("accountId")) != str(account)):
            continue
        body = m.get("body")
        if not isinstance(body, str):
            continue
        try:
            mid = int(m["id"])
            stamp = datetime.fromisoformat(m.get("messageSentOn") or m.get("insertedOn") or m["date"])
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=now.tzinfo)
            if stamp > now:
                continue
        except (TypeError, ValueError, KeyError):
            continue
        # HTML message templates may wrap code labels in tags.
        body = html.unescape(re.sub(r"<[^>]+>", " ", body))
        for line in body.splitlines():
            if BACKUP.search(line):
                continue
            for pin in PIN.findall(line):
                evidence[pin] = mid
            if corrections is not None:
                for first, second in CORRECTION.findall(line):
                    corrections.add(first or second)
    return evidence


class CodeGuard:
    def __init__(self, syncer, alert):
        self.s = syncer
        self.db = syncer.db
        self.alert = alert
        self.lock = asyncio.Lock()

    def _row(self, rid):
        return self.db.one("SELECT r.*, p.id AS pid, p.name AS pname, p.backup_code, "
                           "p.lock_automation, p.active AS property_active "
                           "FROM reservations r JOIN properties p ON p.hostaway_listing_id=r.listing_id "
                           "WHERE r.id=?", (rid,))

    def _eligible(self, row, now, *, staff=False):
        return bool(row and row["active"] and row["status"] in ("new", "modified")
                    and row["lock_automation"] and row["property_active"]
                    and (staff or not row["override_code"])
                    and datetime.fromisoformat(row["check_in_at"]) <= now + timedelta(days=2)
                    and now < datetime.fromisoformat(row["check_out_at"]))

    def _save(self, row, state, code, message_id, delay):
        # An awaited request can overlap cancellation, a move, or a staff override.
        # Never revive a guard that has been explicitly revoked in the meantime.
        self.db.execute(
            "INSERT INTO door_code_guards(reservation_id,listing_id,state,code,message_id,next_scan) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(reservation_id) DO UPDATE SET "
            "listing_id=excluded.listing_id,state=excluded.state,code=excluded.code,"
            "message_id=excluded.message_id,next_scan=excluded.next_scan "
            "WHERE door_code_guards.state NOT IN ('revoked','review') AND door_code_guards.listing_id=excluded.listing_id",
            (row["id"], row["listing_id"], state, code, message_id, self.s.now().timestamp()+delay*60))

    async def _notify(self, row, reason, key):
        self.db.log("code.guard_attention", f"Reservation {row['id']}: {reason}",
                    level="warning", property_id=row["pid"], reservation_id=row["id"])
        await self.alert("Guest access protection: " + row["pname"],
                         f"Reservation {row['id']}: {reason} Check the sent instructions and lock.",
                         key=f"door_guard:{row['id']}:{key}", category="guest_access", property_id=row["pid"])

    def _collision(self, row, code, now):
        if code == row["backup_code"] or self.db.one("SELECT 1 FROM staff WHERE code=?", (code,)):
            return True
        if self.db.one("SELECT 1 FROM preview_codes WHERE property_id=? AND code=? AND unixepoch(expires_at)>?",
                       (row["pid"], code, now.timestamp())):
            return True
        for other in self.s.reservations_for(row["pid"]):
            if (other["id"] != row["id"] and other["active"]
                    and datetime.fromisoformat(other["check_out_at"]) > now
                    and code in (other["door_code"], other["hostaway_code"])):
                return True
        return False

    async def tick(self):
        """Bound API traffic; prioritize drift on every tick and scan upcoming/occupied bookings."""
        async with self.lock:
            now = self.s.now()
            # Compare timestamps in SQL using SQLite's offset-aware unixepoch.
            rows = self.db.query(
                "SELECT r.id FROM reservations r JOIN properties p ON p.hostaway_listing_id=r.listing_id "
                "LEFT JOIN door_code_guards g ON g.reservation_id=r.id "
                "WHERE r.active=1 AND r.status IN ('new','modified') AND (r.override_code IS NULL OR g.state='staff') "
                "AND p.active=1 AND p.lock_automation=1 AND unixepoch(r.check_out_at)>? "
                "AND unixepoch(r.check_in_at)<=? AND (g.next_scan IS NULL OR g.next_scan<=?) "
                "AND (g.state IS NULL OR g.state NOT IN ('revoked','review')) "
                "ORDER BY CASE WHEN g.state IN ('protected','staff') AND coalesce(r.door_code,'')<>g.code THEN 0 "
                "WHEN g.state IS NULL THEN 1 ELSE 2 END, coalesce(g.next_scan,0), r.check_in_at LIMIT 8",
                (now.timestamp(), (now+timedelta(days=2)).timestamp(), now.timestamp()))
            for item in rows:
                await self.check(item["id"])
            # Retain evidence through checkout/stale-code checks; remove private PINs after 2 days.
            self.db.execute("UPDATE door_code_guards SET state='revoked',code=NULL,message_id=NULL "
                            "WHERE reservation_id IN (SELECT id FROM reservations "
                            "WHERE unixepoch(check_out_at)<?) AND state<>'revoked'",
                            ((now-timedelta(days=2)).timestamp(),))

    async def check(self, rid):
        now = self.s.now()
        row = self._row(rid)
        guard = self.db.one("SELECT * FROM door_code_guards WHERE reservation_id=?", (rid,))
        if guard and guard["state"] == "staff" and row and row["override_code"] == guard["code"]:
            if self._eligible(row, now, staff=True) and guard["listing_id"] == row["listing_id"]:
                await self._restore_staff(row, guard["code"])
            return
        if not self._eligible(row, now):
            return
        if guard and (guard["state"] in ("revoked", "review") or guard["listing_id"] != row["listing_id"]):
            return
        protected = guard and guard["state"] == "protected"
        try:
            messages = await self.s.hostaway.guest_messages(rid)
            corrections = set()
            evidence = sent_codes(messages, row, self.s.settings.hostaway_account_id, now, corrections=corrections)
        except Exception:
            current = self._row(rid)
            if not self._eligible(current, self.s.now()) or current["listing_id"] != row["listing_id"]:
                return
            if protected:
                self._save(row, "protected", guard["code"], guard["message_id"], 5)
            else:
                self._save(row, "pending", None, None, 5)
            if protected and row["door_code"] != guard["code"]:
                await self._notify(row, "Code changed; sent instructions could not be rechecked.", "message_read")
            return
        # Recheck local scope/explicit staff override after the network read.
        fresh = self._row(rid)
        if not self._eligible(fresh, self.s.now()) or fresh["listing_id"] != row["listing_id"]:
            return
        row = fresh
        current_guard = self.db.one("SELECT * FROM door_code_guards WHERE reservation_id=?", (rid,))
        if current_guard and current_guard["state"] in ("revoked", "review"):
            return
        primary = {guard["code"]} if protected else set(evidence)
        if len(evidence) > 1 or (protected and evidence and guard["code"] not in evidence) or (primary and corrections-primary):
            # A later message could be an intentional staff change. Do not fight it.
            self._save(row, "review", None, None, 15)
            self.db.execute("UPDATE locks SET next_check_at=NULL WHERE property_id=?", (row["pid"],))
            await self._notify(row, "Different door codes appear in sent messages; automatic restoration paused.", "conflict")
            return
        if protected:
            code, mid = guard["code"], guard["message_id"]
        elif len(evidence) == 1:
            code, mid = next(iter(evidence.items()))
            if not row["door_code"]:
                self._save(row, "pending", None, None, 5)
                await self._notify(row, "Instructions contain a door code but Hostaway has no reservation code; cannot safely distinguish a listing fallback.", "missing")
                return
        else:
            self._save(row, "pending", None, None, 15)
            if self.db.one("SELECT 1 FROM events WHERE reservation_id=? AND kind IN ('reservation.code_changed','code.guard_drift')", (rid,)):
                await self._notify(row, "Hostaway changed the door code but no unambiguous sent PIN could be established.", "no_evidence")
            return
        if self._collision(row, code, now):
            self._save(row, "review", None, None, 15)
            self.db.execute("UPDATE locks SET next_check_at=NULL WHERE property_id=?", (row["pid"],))
            await self._notify(row, "Communicated code conflicts with another known access code; automatic restoration paused.", "collision")
            return
        self._save(row, "protected", code, mid, 15)
        if not protected:
            self.db.log("code.guard_captured", f"Reservation {rid}: sent door code protected",
                        property_id=row["pid"], reservation_id=rid)
            self.db.execute("UPDATE locks SET next_check_at=NULL WHERE property_id=?", (row["pid"],))
        if row["door_code"] == code:
            return
        # Write only the PIN, after fresh reservation identity/status/checkout validation.
        try:
            raw = await self.s.hostaway.reservation(rid)
            observed = normalize(raw, self.s.tz, self.s.settings.default_checkin_hour,
                                 self.s.settings.default_checkout_hour)
            latest = self._row(rid)
            if (not self._eligible(latest, self.s.now()) or latest["listing_id"] != row["listing_id"]
                    or observed["id"] != rid or observed["listing_id"] != row["listing_id"]
                    or observed["status"] not in ("new", "modified")
                    or datetime.fromisoformat(observed["check_out_at"]) <= self.s.now()
                    or datetime.fromisoformat(observed["check_in_at"]) > self.s.now()+timedelta(days=2)
                    or (raw.get("accountId") is not None and str(raw["accountId"]) != str(self.s.settings.hostaway_account_id))):
                if observed["id"] == rid and (raw.get("accountId") is None or str(raw["accountId"]) == str(self.s.settings.hostaway_account_id)):
                    self.s.upsert_reservation(raw)
                return
            if self._collision(latest, code, self.s.now()):
                self._save(latest, "review", None, None, 15)
                await self._notify(latest, "Communicated code conflicts with another known access code; automatic restoration paused.", "collision")
                return
            if observed["door_code"] != code:
                await self.s.hostaway.set_reservation_door_code(rid, code)
            verified = await self.s.hostaway.reservation(rid)
            if (str(verified.get("id")) != str(rid) or str(verified.get("listingMapId")) != str(row["listing_id"])
                    or verified.get("status") not in ("new", "modified")
                    or (verified.get("accountId") is not None and str(verified["accountId"]) != str(self.s.settings.hostaway_account_id))
                    or str(verified.get("doorCode") or "").strip() != code):
                raise RuntimeError("PIN not verified")
            latest = self._row(rid)
            if not self._eligible(latest, self.s.now()) or latest["listing_id"] != row["listing_id"]:
                return
            self.s.upsert_reservation(verified)
            self.db.log("code.guard_restored", f"Reservation {rid}: communicated door code restored in Hostaway (verified)",
                        property_id=row["pid"], reservation_id=rid)
            self.db.execute("UPDATE locks SET next_check_at=NULL WHERE property_id=?", (row["pid"],))
        except Exception:
            latest = self._row(rid)
            if not self._eligible(latest, self.s.now()) or latest["listing_id"] != row["listing_id"]:
                return
            self._save(row, "protected", code, mid, 5)
            self.db.execute("UPDATE locks SET next_check_at=NULL WHERE property_id=?", (row["pid"],))
            await self._notify(row, "Communicated code could not be restored and verified in Hostaway; lock recheck requested. Retrying.", "restore_failed")

    def _staff_identity(self, row, code):
        current = self._row(row["id"])
        saved = self.db.one("SELECT * FROM door_code_guards WHERE reservation_id=?", (row["id"],))
        return bool(self._eligible(current, self.s.now(), staff=True)
                    and current["listing_id"] == row["listing_id"] and current["override_code"] == code
                    and saved and saved["state"] == "staff" and saved["code"] == code)

    async def correct_current(self, rid, code):
        """An explicit staff confirmation supersedes the earlier sent instruction.

        Keep this local override even if Hostaway is unavailable; only retry the
        exact same reservation and PIN. Never send a new guest message here.
        """
        async with self.lock:
            row = self._row(rid)
            now = self.s.now()
            if (not self._eligible(row, now, staff=True)
                    or datetime.fromisoformat(row["check_in_at"]) > now):
                raise ValueError("The reservation is not a current automated guest stay.")
            if not re.fullmatch(r"[0-9]{4}", code):
                raise ValueError("Enter the four-digit code already communicated to the guest.")
            if self._collision(row, code, now):
                raise ValueError("This code conflicts with another active guest, staff, backup, or visitor code.")
            # If a code already appears on this home's lock, do not replace that
            # slot merely to rename it. Existing known staff/backup collisions were rejected above.
            self.db.execute("UPDATE reservations SET override_code=? WHERE id=?", (code, rid))
            self.db.execute("INSERT INTO door_code_guards(reservation_id,listing_id,state,code,next_scan) "
                            "VALUES(?,?,'staff',?,0) ON CONFLICT(reservation_id) DO UPDATE SET "
                            "listing_id=excluded.listing_id,state='staff',code=excluded.code,message_id=NULL,next_scan=0",
                            (rid, row["listing_id"], code))
            self.db.execute("UPDATE locks SET next_check_at=NULL WHERE property_id=?", (row["pid"],))
            self.db.log("code.staff_confirmed", f"Reservation {rid}: staff confirmed a replacement guest code",
                        property_id=row["pid"], reservation_id=rid)
            return await self._restore_staff(row, code)

    async def _restore_staff(self, row, code):
        rid = row["id"]
        if not self._staff_identity(row, code):
            return False
        # Keep a bounded periodic check even if the reservation webhook is missing.
        self.db.execute("UPDATE door_code_guards SET next_scan=? WHERE reservation_id=? AND state='staff'",
                        (self.s.now().timestamp()+15*60, rid))
        try:
            raw = await self.s.hostaway.reservation(rid)
            observed = normalize(raw, self.s.tz, self.s.settings.default_checkin_hour,
                                 self.s.settings.default_checkout_hour)
            if (observed["id"] != rid or observed["listing_id"] != row["listing_id"]
                    or observed["status"] not in ("new", "modified")
                    or datetime.fromisoformat(observed["check_in_at"]) > self.s.now()
                    or datetime.fromisoformat(observed["check_out_at"]) <= self.s.now()
                    or (raw.get("accountId") is not None and str(raw["accountId"]) != str(self.s.settings.hostaway_account_id))):
                if observed["id"] == rid and (raw.get("accountId") is None or str(raw["accountId"]) == str(self.s.settings.hostaway_account_id)):
                    self.s.upsert_reservation(raw)
                raise RuntimeError("Reservation scope changed")
            if not self._staff_identity(row, code) or self._collision(row, code, self.s.now()):
                raise RuntimeError("Staff correction no longer verified")
            if observed["door_code"] == code:
                # First confirmation must still log success when Hostaway already matches.
                verified = raw
            else:
                await self.s.hostaway.set_reservation_door_code(rid, code)
                verified = await self.s.hostaway.reservation(rid)
            if (str(verified.get("id")) != str(rid) or str(verified.get("listingMapId")) != str(row["listing_id"])
                    or verified.get("status") not in ("new", "modified")
                    or (verified.get("accountId") is not None and str(verified["accountId"]) != str(self.s.settings.hostaway_account_id))
                    or str(verified.get("doorCode") or "").strip() != code
                    or not self._staff_identity(row, code)):
                raise RuntimeError("Staff PIN not confirmed")
            self.s.upsert_reservation(verified)
            if observed["door_code"] != code or not self.db.one(
                    "SELECT 1 FROM events WHERE reservation_id=? AND kind='code.staff_verified'", (rid,)):
                self.db.log("code.staff_verified", f"Reservation {rid}: staff-confirmed guest code verified in Hostaway",
                            property_id=row["pid"], reservation_id=rid)
                self.db.execute("UPDATE locks SET next_check_at=NULL WHERE property_id=?", (row["pid"],))
            return True
        except Exception:
            if self._staff_identity(row, code):
                self.db.execute("UPDATE door_code_guards SET next_scan=? WHERE reservation_id=? AND state='staff'",
                                (self.s.now().timestamp()+5*60, rid))
                self.db.execute("UPDATE locks SET next_check_at=NULL WHERE property_id=?", (row["pid"],))
                await self._notify(row, "Staff-confirmed code is saved locally, but Hostaway could not be verified; retrying.", "staff_restore")
            return False
