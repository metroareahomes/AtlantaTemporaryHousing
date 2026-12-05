"""Reapply extension rates to eligible Hostaway nights after checkout."""
import asyncio
import hashlib
import html
import json
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from zoneinfo import ZoneInfo

import httpx

from .extension_report import guest_key, record_booking, record_price_window, reconcile_bookings
from .pricing import vacancy_issue
from .reservations import _hour

OWNERS = ("Mike", "Kurt")
TZ = ZoneInfo("America/New_York")

DEFAULTS = {
    "enabled": False, "percent": "0", "save": "01:30", "restore": "02:30",
    "min_nights": None, "max_nights": None, "use_stay_average": False,
}
SETTINGS_KEY = "extension_pricing"
SYNC_TIME = "02:00"
MAX_EXTENSION_NIGHTS = 7

EXTENSION = re.compile(
    r"\b(?:extend(?:ing)? (?:our|my|the|this) (?:stay|booking|reservation|trip)"
    r"|(?:can|could|may|might|need to|want to|would like to|hoping to|have to|able to) "
    r"(?:we |i )?(?:extend\b(?!\s+(?:checkout|check.out|our check.out|my check.out))"
    r"|stay (?:longer|until|through|another|an? (?:extra|additional)|(?:\d+|one|two|three|four|five|six|seven|a few|a couple of) more)"
    r"|(?:add|book|get|keep) (?:us )?(?:another|one more|an? (?:extra|additional)|\d+ more) "
    r"(?:night|day|week))"
    r"|(?:another|one more|extra|additional|\d+ more) (?:night|week)s?\b"
    r"|(?:can|could) (?:we|i) (?:leave|check.out) (?:on|a day later|tomorrow)"
    r"|(?:is|would) (?:it|the (?:house|place|unit)) (?:still )?available (?:after|through|until)\b"
    r"|(?:is|was|would) (?:it|the (?:house|place|unit|property)) (?:still )?(?:be )?available "
    r"(?:for|on) (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|tonight|tomorrow)\b"
    r"|(?:push|move|change) (?:our|my|the) (?:check.out|departure) (?:date |day )?(?:to|back|by)\b)",
    re.IGNORECASE,
)
NEGATED = re.compile(
    r"\b(?:won't|will not|don't need to|do not need to|can't|cannot|unable to|no need to|"
    r"no longer (?:need|want|plan) to) (?:(?:need|want|plan) to )?(?:extend|stay|add|book|keep)\b",
    re.IGNORECASE,
)


def owner_tags(raw):
    """Read exact owner tag names from Hostaway resources."""
    key = next((k for k in ('listingTags', 'reservationTags', 'tags') if k in raw), None)
    if key is None:
        return None
    names = set()
    def visit(value):
        if isinstance(value, str):
            for owner in OWNERS:
                if value.strip().casefold() == owner.casefold():
                    names.add(owner)
        elif isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, dict):
            for k in ('name', 'tagName', 'tag', 'listingTag'):
                if k in value:
                    visit(value[k])
    visit(raw[key])
    return names


def money(value):
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise ValueError('Invalid rate')
    return result


def marked_up_average(average, percent):
    return (average * (1 + percent / 100)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)


def extension_intent(body):
    body = re.sub(r"<blockquote\b[^>]*>.*?</blockquote>", "", body, flags=re.I | re.S)
    body = html.unescape(re.sub(r"<[^>]+>", " ", body)).replace("’", "'")
    body = re.split(r"(?im)^\s*(?:>+|On .+ wrote:|From:|[- ]*Original Message)", body, maxsplit=1)[0]
    return any(EXTENSION.search(clause) and not NEGATED.search(clause)
               for clause in re.split(r"[.!?;\n]+", body))


def read_settings(db):
    saved = json.loads(db.get_setting(SETTINGS_KEY, "{}"))
    if "owners" in saved:
        return {owner: {**DEFAULTS, **saved["owners"].get(owner, {})} for owner in OWNERS}

    # Carry over the prior shared rules and each owner's saved markup on upgrade.
    return {
        owner: {
            **{key: saved.get(key, default) for key, default in DEFAULTS.items()},
            "enabled": bool(saved.get("enabled") and (
                not saved.get("tags") or owner in saved["tags"] or owner in saved.get("owner_markups", {})
            )),
            "percent": saved.get("owner_markups", {}).get(owner, "0"),
        }
        for owner in OWNERS
    }


def validate_percent(value, use_stay_average):
    try:
        percent = Decimal(value)
        if not percent.is_finite() or percent <= -100 or percent != percent.quantize(Decimal(".01")):
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError("Enter a percentage above -100 with up to two decimal places.") from None
    if use_stay_average and percent < 0:
        raise ValueError("Enter zero or a positive markup when using the stay average.")


def validate_settings(form):
    config = {key: str(form.get(f"extension_{key}", "")).strip() for key in ("percent", "save", "restore")}
    config["use_stay_average"] = form.get("extension_use_stay_average") == "on"
    config["percent"] = config["percent"] or "0"
    validate_percent(config["percent"], config["use_stay_average"])
    if any(not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", config[key])
           for key in ("save", "restore")):
        raise ValueError("Enter valid save and rewrite times.")
    if not config["save"] < SYNC_TIME < config["restore"]:
        raise ValueError("Save before the 2:00 a.m. PriceLabs sync and rewrite after it.")
    for key in ("min_nights", "max_nights"):
        value = str(form.get(f"extension_{key}", "")).strip()
        if value and not re.fullmatch(r"[1-9][0-9]{0,8}", value):
            raise ValueError("Stay lengths must be positive whole numbers or blank.")
        config[key] = int(value) if value else None
    if config["min_nights"] and config["max_nights"] and config["min_nights"] > config["max_nights"]:
        raise ValueError("Minimum stay length must be at most the maximum.")
    config["enabled"] = form.get("extension_enabled") == "on"
    return config


def blocked(day):
    return (
        day.get("status") == "blocked"
        and day.get("isAvailable") in (None, 0, "0")
        and not day.get("reservations")
        and all(day.get(key) in (None, 0, "0") for key in
                ("countPendingUnits", "countReservedUnits", "countBlockingReservations"))
    )


def eligible(day, markup):
    if not (blocked(day) or (markup and vacancy_issue(day) is None)):
        return False
    try:
        return money(day.get("price")) > 0
    except (InvalidOperation, TypeError, ValueError):
        return False


def queue_extension_message(db, message_id, reservation_id):
    db.execute(
        "INSERT OR IGNORE INTO extension_messages(id,reservation_id) VALUES (?,?)",
        (message_id, reservation_id),
    )


class ExtensionPricing:
    def __init__(self, syncer):
        self.s = syncer
        self.db = syncer.db
        self.rates_lock = asyncio.Lock()
        self._backfilled_average_holds = set()
        self._backfill_date = None

    def receive(self, payload):
        for _ in range(2):
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    return False
        if not isinstance(payload, dict):
            return False
        message = payload.get("data", payload)
        if not isinstance(message, dict) or any(
            str(item.get("accountId")) != str(self.s.settings.hostaway_account_id)
            for item in (payload, message) if item.get("accountId") is not None
        ):
            return False
        event = payload.get("event")
        if payload.get("object") == "reservation" and event in ("reservation.created", "reservation.updated"):
            record_booking(self.db, message, event, self.s.now())
            return False
        if payload.get("object") != "conversationMessage":
            return False
        if event != "message.received" or not any(rule["enabled"] for rule in read_settings(self.db).values()):
            return True
        body = message.get("body")
        if (message.get("isIncoming") not in (1, "1")
                or not isinstance(body, str) or not extension_intent(body)):
            return True
        try:
            message_id = int(message.get("id") or payload["objectId"])
            reservation_id = int(message["reservationId"])
        except (ValueError, TypeError, KeyError):
            return True
        if message_id > 0 and reservation_id > 0:
            queue_extension_message(self.db, message_id, reservation_id)
        return True

    async def booked_stay_average(self, reservation_id, nights, reservation):
        fields = await self.s.hostaway.finance_fields(reservation_id)
        rent = [field for field in fields
                if str(field.get("name", "")).casefold() in ("baserate", "accommodation")
                and field.get("isDeleted") not in (1, "1")]
        if len(rent) != 1 or rent[0].get("total") is None:
            raise ValueError("Booked accommodation charge unavailable")
        # Use the reservation's recorded discounts. Channels such as Airbnb
        # may already reflect the discount in the base rate.
        net_rent = money(rent[0]["total"])
        monthly_itemized = False
        for field in fields:
            name = str(field.get("name", "")).casefold()
            if (field.get("isDeleted") not in (1, "1") and name == "monthlydiscount"
                    and field.get("total") is not None):
                monthly_itemized = True
            if ((str(field.get("type", "")).casefold() == "discount" or name == "monthlydiscount")
                    and field.get("isDeleted") not in (1, "1")
                    and field.get("isIncludedInTotalPrice") not in (0, "0")
                    and field.get("total") is not None):
                net_rent -= money(abs(Decimal(str(field["total"]))))
        channel = str(reservation.get("channelName") or "").strip().casefold()
        if channel.startswith("airbnb"):
            channel = "airbnb"
        elif channel in {"vrbo", "homeaway", "homeaway bus"}:
            channel = "vrbo"
        if not monthly_itemized and channel == "vrbo":
            discount = reservation.get("monthlyDiscount")
            if discount is not None:
                net_rent -= money(abs(Decimal(str(discount))))
        markup = Decimal(0)
        if channel in {"airbnb", "vrbo"}:
            settings = getattr(getattr(self.s, "settings", None), "extension_booking_markups", "{}")
            booking_markups = json.loads(settings or "{}")
            listing_key = f"listing:{reservation.get('listingMapId')}:{channel}"
            configured = booking_markups.get(str(reservation_id), booking_markups.get(listing_key, 15))
            markup = Decimal(str(configured))
            if not markup.is_finite() or markup <= -100:
                raise ValueError("Invalid original channel markup")
        return money(net_rent) / nights / (1 + markup / 100)

    async def start_extension(self, reservation_id, today, rules, *, clock=None, expected_checkout=None, averages=None):
        reservation = await self.s.hostaway.reservation(reservation_id)
        if reservation.get("status") not in ("new", "modified"):
            return
        listing_id = int(reservation["listingMapId"])
        first = date.fromisoformat(reservation["departureDate"])
        if expected_checkout is not None and first != expected_checkout:
            return False
        if first < today:
            return
        listing = await self.s.hostaway.listing_details(listing_id)
        tags = owner_tags(listing) or set()
        if len(tags) != 1:
            if tags:
                self.db.log("pricing.owner_conflict", f"Listing {listing_id} has both owner tags.", level="warning")
            return
        owner = next(iter(tags))
        config = rules[owner]
        if not config["enabled"]:
            return
        if clock is not None and SYNC_TIME <= clock < config["restore"]:
            return False
        percent = Decimal(config["percent"])
        use_stay_average = config["use_stay_average"]
        if not use_stay_average and (not percent or averages is not None):
            return
        minimum, maximum = config["min_nights"], config["max_nights"]
        if use_stay_average or minimum is not None or maximum is not None:
            nights = (first - date.fromisoformat(reservation["arrivalDate"])).days
            if nights < (minimum or 1) or (maximum is not None and nights > maximum):
                return
        stay_average = average_target = None
        if use_stay_average:
            stay_average = await self.booked_stay_average(reservation_id, nights, reservation)
            if averages is not None:
                averages[(listing_id, reservation_id)] = stay_average
            average_target = marked_up_average(stay_average, percent)
            stay_average = stay_average.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        checkout = first.isoformat()
        if clock is not None:
            hour = _hour(reservation.get("checkOutTime"), self.s.settings.default_checkout_hour)
            checkout_at = datetime.combine(first, time(hour), TZ)
            if self.s.now() >= checkout_at:
                return
            if use_stay_average or percent > 0:
                async with self.s.extension_calendar_lock:
                    await self.hold_checkout(listing_id, reservation_id, checkout, checkout_at, owner=owner)
        final = first + timedelta(days=MAX_EXTENSION_NIGHTS - 1)
        markup = use_stay_average or percent > 0
        while first <= final:
            last = min(first + timedelta(days=4), final)
            calendar = await self.s.hostaway.pricing_calendar(listing_id, first.isoformat(), last.isoformat())
            days = {day["date"]: day for day in calendar}
            for offset in range((last - first).days + 1):
                day = days.get((first + timedelta(days=offset)).isoformat())
                if day is None or not eligible(day, markup):
                    return
                base = money(day["price"])
                existing = self.db.one(
                    "SELECT * FROM extension_rates WHERE listing_id=? AND night=?",
                    (listing_id, day["date"]),
                )
                if existing and not (
                    existing["reservation_id"] == reservation_id
                    and not existing["tracking"] and not existing["checkout_cleanup"]
                    and existing["checkout_night"] != checkout and existing["base_rate"] is not None
                    and money(existing["base_rate"]) == base
                    and not self.db.one("SELECT 1 FROM extension_booked_nights WHERE listing_id=? AND night=?",
                                        (listing_id, day["date"]))
                ):
                    continue
                if average_target is not None:
                    rate = max(base, average_target)
                else:
                    rate = (base * (1 + percent / 100)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
                if rate <= 0 or (average_target is None and rate == base):
                    continue
                self.db.execute(
                    "INSERT OR REPLACE INTO extension_rates(listing_id,night,rate,base_rate,reservation_id,guest_key,"
                    "use_stay_average,stay_average_rate,owner,checkout_night,checkout_cleanup) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                    (listing_id, day["date"], str(rate), str(base), reservation_id, guest_key(reservation),
                     use_stay_average, str(stay_average) if stay_average is not None else None, owner, checkout),
                )
            first = last + timedelta(days=1)

    async def hold_checkout(self, listing, reservation, night, checkout_at, *, owner):
        from .extension_live import calendar_enabled_for, live_property

        # Turnover manages availability for these listings, including the nightly
        # restoration window. Pricing can still calculate and apply rates.
        if calendar_enabled_for(self.db, owner) and live_property(self.db, listing, owner):
            return
        # An existing record also protects a pricing-only hold that staff reopened.
        if self.db.one("SELECT 1 FROM extension_checkout_holds WHERE listing_id=? AND night=?", (listing, night)):
            return
        hostaway = self.s.hostaway
        day, = await hostaway.pricing_calendar(listing, night, night)
        marker = f"[Extension pricing checkout hold {reservation}]"
        note = day.get("note") or ""
        if self.db.one(
            "SELECT 1 FROM extension_live_holds WHERE listing_id=? AND night=? AND reservation_id=?",
            (listing, night, reservation),
        ):
            return
        if vacancy_issue(day) is not None:
            return
        self.db.execute(
            "INSERT OR IGNORE INTO extension_checkout_holds VALUES(?,?,?,?,?)",
            (listing, night, reservation, checkout_at.isoformat(), note),
        )
        await hostaway.apply_calendar_intervals(listing, [
            {"startDate": night, "endDate": night, "isAvailable": 0, "note": marker},
        ])
        verified, = await hostaway.pricing_calendar(listing, night, night)
        if not blocked(verified) or verified.get("note") != marker:
            raise ValueError("Hostaway did not verify the checkout hold")
        self.db.log("pricing.extension_checkout_hold",
                    f"Verified checkout hold for listing {listing} on {night}.",
                    reservation_id=reservation)

    async def backfill_checkout_holds(self, local, rules):
        setting = "extension_checkout_holds_backfilled"
        if self.db.get_setting(setting):
            return
        groups = self.db.query(
            "SELECT DISTINCT listing_id,reservation_id,owner,checkout_night FROM extension_rates "
            "WHERE tracking=1 AND reservation_id IS NOT NULL AND checkout_night >= ? "
            "AND CAST(rate AS REAL) > CAST(base_rate AS REAL)",
            (local.date().isoformat(),),
        )
        complete = True
        for group in groups:
            if not rules.get(group["owner"], {}).get("enabled"):
                continue
            reservation_id = group["reservation_id"]
            listing_id = group["listing_id"]
            night = group["checkout_night"]
            try:
                reservation = await self.s.hostaway.reservation(reservation_id)
                if (reservation.get("status") not in ("new", "modified")
                        or str(reservation.get("listingMapId")) != str(listing_id)
                        or reservation.get("departureDate") != night):
                    continue
                hour = _hour(reservation.get("checkOutTime"), self.s.settings.default_checkout_hour)
                checkout_at = datetime.combine(date.fromisoformat(night), time(hour), TZ)
                if self.s.now() < checkout_at:
                    await self.hold_checkout(listing_id, reservation_id, night, checkout_at, owner=group["owner"])
            except Exception:
                complete = False
                self.db.log("pricing.extension_failed",
                            f"Could not verify the checkout hold for listing {listing_id}; will retry.",
                            level="warning", reservation_id=reservation_id)
        if complete:
            self.db.set_setting(setting, "1")

    async def review_changed_checkouts(self, local, rules):
        from .extension_preview import review_reservation

        self.db.execute("""
            INSERT OR IGNORE INTO extension_checkout_reviews
            SELECT old.listing_id,old.reservation_id,old.checkout_night
            FROM (
                SELECT listing_id,reservation_id,checkout_night FROM extension_rates
                WHERE tracking=1 OR checkout_cleanup=1
                UNION SELECT listing_id,reservation_id,night FROM extension_checkout_holds
            ) old JOIN reservations r ON r.id=old.reservation_id AND r.listing_id=old.listing_id
            WHERE r.active=1 AND old.checkout_night <> r.departure_date
        """)
        stopped = set()
        for item in self.db.query("SELECT * FROM extension_checkout_reviews"):
            listing, rid, old = (item[key] for key in ("listing_id", "reservation_id", "old_checkout"))
            stopped.add((listing, rid))
            try:
                raw = await self.s.hostaway.reservation(rid)
                if str(raw["listingMapId"]) != str(listing):
                    continue
                checkout = date.fromisoformat(raw["departureDate"])
                if raw.get("status") not in ("new", "modified"):
                    continue
                if checkout.isoformat() != old:
                    hold = self.db.one(
                        "SELECT * FROM extension_checkout_holds WHERE listing_id=? AND night=? AND reservation_id=?",
                        (listing, old, rid),
                    )
                    if hold or self.db.one(
                        "SELECT 1 FROM extension_rates WHERE listing_id=? AND reservation_id=? AND checkout_night=? "
                        "AND (tracking=1 OR checkout_cleanup=1)", (listing, rid, old),
                    ):
                        async with self.s.extension_calendar_lock:
                            await self.release_checkout(listing, rid, old, hold)
                    checkout_at = datetime.combine(checkout, time(_hour(
                        raw.get("checkOutTime"), self.s.settings.default_checkout_hour)), TZ)
                    if local < checkout_at:
                        key = self.s.settings.extension_ai_api_key
                        if not key:
                            continue
                        row = {"id": rid, "listing_id": listing, "arrival_date": raw["arrivalDate"],
                               "departure_date": checkout.isoformat()}
                        async with httpx.AsyncClient(base_url="https://api.openai.com", timeout=30,
                                                     headers={"Authorization": f"Bearer {key}"}) as client:
                            await review_reservation(self.s, client, row)
                        if row["departure_date"] != checkout.isoformat():
                            continue
                        outlook = row.get("extension_status", "unclear")
                        if (outlook in ("considering", "requested", "confirmed")
                                and row.get("hold_end", checkout) > checkout):
                            clock = self.s.now().astimezone(TZ).strftime("%H:%M")
                            if await self.start_extension(rid, local.date(), rules, clock=clock,
                                                          expected_checkout=checkout) is False:
                                continue
                        self.db.log("pricing.extension_checkout_review",
                                    f"Checkout moved from {old} to {checkout} for listing {listing}. "
                                    f"Extension outlook: {outlook}.", reservation_id=rid)
                self.db.execute("DELETE FROM extension_checkout_reviews "
                                "WHERE listing_id=? AND reservation_id=? AND old_checkout=?", (listing, rid, old))
            except Exception as exc:
                self.db.log("pricing.extension_failed",
                            f"Could not verify checkout change for listing {listing} ({type(exc).__name__}); will retry.",
                            level="warning", reservation_id=rid)
        return stopped

    async def expire_at_checkout(self, local):
        pending = set()
        tracked = self.db.query(
            "SELECT listing_id,reservation_id,checkout_night AS night FROM extension_rates "
            "WHERE (tracking=1 OR checkout_cleanup=1) AND reservation_id IS NOT NULL AND checkout_night <= ? "
            "UNION SELECT listing_id,reservation_id,night FROM extension_checkout_holds WHERE night <= ?",
            (local.date().isoformat(), local.date().isoformat()),
        )
        for group in tracked:
            listing, reservation, night = (group[key] for key in ("listing_id", "reservation_id", "night"))
            hold = self.db.one(
                "SELECT * FROM extension_checkout_holds WHERE listing_id=? AND night=? AND reservation_id=?",
                (listing, night, reservation),
            )
            synced = self.db.one("SELECT check_out_at,departure_date FROM reservations WHERE id=?", (reservation,))
            cutoff = synced["check_out_at"] if synced and synced["departure_date"] == night else (
                hold["checkout_at"] if hold else datetime.combine(
                    date.fromisoformat(night), time(self.s.settings.default_checkout_hour), TZ
                ).isoformat()
            )
            if local < datetime.fromisoformat(cutoff):
                continue
            pending.add((listing, reservation))
            try:
                await self.release_checkout(listing, reservation, night, hold)
            except Exception:
                self.db.log("pricing.extension_failed",
                            f"Checkout cleanup could not be verified for listing {listing}; will retry.",
                            level="warning", reservation_id=reservation)
        return pending

    async def release_disabled_pricing(self, rules, today):
        for owner, config in rules.items():
            if config["enabled"]:
                continue
            groups = self.db.query(
                "SELECT DISTINCT listing_id,reservation_id,checkout_night FROM extension_rates "
                "WHERE owner=? AND (tracking=1 OR checkout_cleanup=1)",
                (owner,),
            )
            for group in groups:
                listing, reservation, departure = (
                    group[key] for key in ("listing_id", "reservation_id", "checkout_night")
                )
                hold = self.db.one(
                    "SELECT * FROM extension_checkout_holds WHERE listing_id=? AND reservation_id IS ? AND night=?",
                    (listing, reservation, departure),
                )
                try:
                    await self.release_checkout(listing, reservation, departure, hold, earliest=today, owner=owner)
                except Exception:
                    self.db.log("pricing.extension_failed",
                                f"Could not finish disabled extension pricing cleanup for listing {listing}; will retry.",
                                level="warning", reservation_id=reservation)

    async def release_checkout(self, listing, reservation, departure, hold, *, earliest=None, owner=None):
        hostaway = self.s.hostaway
        rate_scope = "listing_id=? AND reservation_id IS ? AND checkout_night IS ?"
        rate_params = (listing, reservation, departure)
        if owner is not None:
            rate_scope += " AND owner=? AND (tracking=1 OR checkout_cleanup=1)"
            rate_params += (owner,)
        rates = {row["night"]: row for row in self.db.query(
            f"SELECT * FROM extension_rates WHERE {rate_scope}", rate_params,
        )}
        marker = f"[Extension pricing checkout hold {reservation}]"
        for night in sorted(rates.keys() | ({departure} if hold else set())):
            if earliest is not None and night < earliest:
                continue
            day, = await hostaway.pricing_calendar(listing, night, night)
            changes = {}
            row = rates.get(night)
            if (row and row["base_rate"] is not None and eligible(day, True)
                    and money(day["price"]) > money(row["base_rate"])
                    and any(amount is not None and money(day["price"]) == money(amount)
                            for amount in (row["rate"], row["snapshot_rate"]))):
                changes["price"] = float(money(row["base_rate"]))
            if night == departure and hold and day.get("note") == marker and blocked(day):
                changes.update(isAvailable=1, note=hold["original_note"])
            if not changes:
                continue
            await hostaway.apply_calendar_intervals(listing, [{"startDate": night, "endDate": night} | changes])
            verified, = await hostaway.pricing_calendar(listing, night, night)
            if ("price" in changes and money(verified["price"]) != money(changes["price"])
                    or "note" in changes and (
                        vacancy_issue(verified) is not None or (verified.get("note") or "") != changes["note"]
                    )):
                raise ValueError("Hostaway did not verify the checkout cleanup")
        self.db.execute(f"UPDATE extension_rates SET tracking=0,checkout_cleanup=0 WHERE {rate_scope}", rate_params)
        if hold:
            self.db.execute("DELETE FROM extension_checkout_holds WHERE listing_id=? AND night=?",
                            (listing, departure))
        self.db.log("pricing.extension_checkout_release",
                    f"Finished extension pricing cleanup for listing {listing}.",
                    reservation_id=reservation)

    def stop_tracking(self, row):
        self.db.execute(
            "UPDATE extension_rates SET tracking=0 WHERE listing_id=? AND reservation_id IS ? AND night>=?",
            (row["listing_id"], row["reservation_id"], row["night"]),
        )

    async def apply_rate(self, row, day, service_date, clock, config, *, average=None):
        listing_id, night = row["listing_id"], row["night"]
        key = (listing_id, night)
        if not eligible(day, row["base_rate"] is not None and money(row["rate"]) > money(row["base_rate"])):
            self.stop_tracking(row)
            return False

        if config["save"] <= clock < SYNC_TIME and row["captured_on"] != service_date:
            self.db.execute(
                "UPDATE extension_rates SET captured_on=?, snapshot_rate=rate WHERE listing_id=? AND night=?",
                (service_date, *key),
            )
        if SYNC_TIME <= clock < config["restore"]:
            return
        restore_due = clock >= config["restore"] and row["restored_on"] != service_date
        if row["applied"] and not restore_due:
            # Older tracked rows have no verification record. The caller already
            # read this night from Hostaway, so record a match without rewriting it.
            if row["verified_at"] is None:
                current = money(day["price"])
                known_rates = {money(row[field]) for field in ("rate", "snapshot_rate") if row[field] is not None}
                if current in known_rates:
                    self.db.execute(
                        "UPDATE extension_rates SET verified_rate=?, verified_at=? WHERE listing_id=? AND night=?",
                        (str(current), self.s.now().astimezone(TZ).isoformat(), *key),
                    )
            return
        target = (row["snapshot_rate"] if restore_due and row["captured_on"] == service_date
                  else row["rate"])
        current = money(day["price"])
        target_price = money(target)
        if average is not None:
            previous = {money(row[key]) for key in ("rate", "snapshot_rate") if row[key] is not None}
            base = money(row["base_rate"]) if row["applied"] and current in previous else current
            target_price = max(base, marked_up_average(average, Decimal(config["percent"])))
            target = str(target_price)
        if average is None and row["use_stay_average"] and current > target_price:
            return
        if current != target_price:
            live = self.s.now().astimezone(TZ)
            if live.date().isoformat() != service_date or SYNC_TIME <= live.strftime("%H:%M") < config["restore"]:
                return
            await self.s.hostaway.apply_calendar_intervals(listing_id, [
                {"startDate": night, "endDate": night, "price": float(target)},
            ])
            after, = await self.s.hostaway.pricing_calendar(listing_id, night, night)
            if money(after["price"]) != money(target):
                raise ValueError("Extension price readback did not match")
        verified_at = self.s.now().astimezone(TZ)
        if verified_at.date().isoformat() != service_date or SYNC_TIME <= verified_at.strftime("%H:%M") < config["restore"]:
            return
        if average is not None:
            self.db.execute(
                "UPDATE extension_rates SET base_rate=?, rate=?, snapshot_rate=?, stay_average_rate=? "
                "WHERE listing_id=? AND night=?",
                (str(base), target, target, str(average.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)), *key),
            )
            row = row | {"base_rate": str(base), "rate": target}
        record_price_window(self.db, row, verified_at)
        self.db.execute(
            "UPDATE extension_rates SET applied=1, restored_on=?, verified_rate=?, verified_at=?, "
            "written_at=COALESCE(?, written_at) WHERE listing_id=? AND night=?",
            (service_date if restore_due else row["restored_on"], str(target_price), verified_at.isoformat(),
             verified_at.isoformat() if current != target_price else None, *key),
        )
        self.db.log("pricing.extension_rate", f"Verified listing {listing_id} on {night} at {target}")

    async def refresh_preview(self):
        async with self.rates_lock:
            rows = await self._refresh_plan()
            return rows, self._refresh_token(rows)

    @staticmethod
    def _refresh_token(rows):
        ready = [row for row in rows if row["status"] == "Ready"]
        return hashlib.sha256(json.dumps(ready, sort_keys=True).encode()).hexdigest()

    async def _refresh_plan(self):
        local = self.s.now().astimezone(TZ)
        clock = local.strftime("%H:%M")
        rules = read_settings(self.db)
        tracking = self.db.query(
            "SELECT rates.*, COALESCE(properties.name, CAST(rates.listing_id AS TEXT)) AS property "
            "FROM extension_rates AS rates LEFT JOIN properties ON properties.hostaway_listing_id=rates.listing_id "
            "WHERE rates.tracking=1 AND rates.night>=? "
            "ORDER BY rates.owner,rates.listing_id,rates.night", (local.date().isoformat(),),
        )
        holds_without_pricing = self.db.query("""
            WITH holds AS (
                SELECT listing_id, reservation_id, night FROM extension_live_holds
                WHERE hold_label = 'Guest extension hold'
                UNION SELECT listing_id, reservation_id, night FROM extension_checkout_holds
            )
            SELECT holds.*, p.owner_scope AS owner,
                   COALESCE(p.name, CAST(holds.listing_id AS TEXT)) AS property
            FROM holds LEFT JOIN properties p ON p.hostaway_listing_id = holds.listing_id
            WHERE holds.night >= ? AND NOT EXISTS (
                SELECT 1 FROM extension_rates rates
                WHERE rates.listing_id = holds.listing_id AND rates.night = holds.night
                  AND rates.reservation_id = holds.reservation_id AND rates.tracking = 1
            )
            ORDER BY owner, property, holds.night
        """, (local.date().isoformat(),))
        reservations = {}
        rows = []
        for rate in tracking:
            listing, reservation_id, night = rate["listing_id"], rate["reservation_id"], rate["night"]
            row = {key: rate[key] for key in ("owner", "property", "listing_id", "reservation_id",
                                             "night", "rate", "base_rate", "snapshot_rate")}
            rows.append(row)
            config = rules.get(rate["owner"])
            if not config or not config["enabled"]:
                row["status"] = "Pricing disabled"
                continue
            if not rate["use_stay_average"]:
                row["status"] = "Uses calendar-rate pricing"
                continue
            if SYNC_TIME <= clock < config["restore"]:
                row["status"] = "Waiting for PriceLabs sync"
                continue
            group = (listing, reservation_id)
            try:
                if group not in reservations:
                    reservations[group] = None
                    reservation = await self.s.hostaway.reservation(reservation_id)
                    checkout = date.fromisoformat(reservation["departureDate"])
                    checkout_at = datetime.combine(checkout, time(_hour(
                        reservation.get("checkOutTime"), self.s.settings.default_checkout_hour)), TZ)
                    nights = (checkout - date.fromisoformat(reservation["arrivalDate"])).days
                    if (reservation.get("status") in ("new", "modified")
                            and int(reservation["listingMapId"]) == listing and local < checkout_at and nights > 0):
                        average = await self.booked_stay_average(reservation_id, nights, reservation)
                        reservations[group] = (checkout, checkout_at, average)
                if reservations[group] is None:
                    row["status"] = "Reservation unavailable or checked out"
                    continue
                checkout, checkout_at, average = reservations[group]
                offset = (date.fromisoformat(night) - checkout).days
                if not 0 <= offset < MAX_EXTENSION_NIGHTS or rate["checkout_night"] not in (None, checkout.isoformat()):
                    row["status"] = "Outside the current hold"
                    continue
                row["checkout_at"] = checkout_at.isoformat()
                row["window_start"] = checkout.isoformat()
                row["percent"] = config["percent"]
                base = money(rate["base_rate"])
                target = max(base, marked_up_average(average, Decimal(config["percent"])))
                row.update(target=str(target), average=str(average.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)))
                day = await self._refresh_calendar_day(listing, checkout.isoformat(), night)
                if day is None:
                    row["status"] = "Hold is no longer eligible"
                    continue
                current = money(day["price"])
                row["current"] = str(current)
                known = {money(rate[key]) for key in ("rate", "snapshot_rate") if rate[key] is not None}
                if not rate["applied"]:
                    known.add(base)
                if current not in known and current != target:
                    row["status"] = "Calendar price changed"
                elif money(rate["rate"]) == target and rate["stay_average_rate"] == row["average"] and current == target:
                    row["status"] = "Up to date"
                else:
                    row["status"] = "Ready"
            except Exception:
                row["status"] = "Could not verify reservation or calendar"
        proposals = {}
        for hold in holds_without_pricing:
            row = dict(hold)
            rows.append(row)
            try:
                await self._preview_new_rate(row, rules, local, proposals)
            except Exception:
                row["status"] = "Could not verify reservation, rent, or calendar"
        return rows

    async def _preview_new_rate(self, row, rules, local, proposals):
        listing, rid, night = (row[key] for key in ("listing_id", "reservation_id", "night"))
        day, = await self.s.hostaway.pricing_calendar(listing, night, night)
        if day["date"] != night:
            raise ValueError("Calendar returned the wrong night")
        current = money(day["price"])
        row["current"] = str(current)
        config = rules.get(row["owner"])
        if config is None:
            row["status"] = "Owner tag unconfirmed"
            return
        if not config["enabled"]:
            row["status"] = "Pricing disabled for owner"
            return
        if not blocked(day) or current <= 0:
            row["status"] = "Night is no longer an eligible hold"
            return
        group = (listing, rid)
        if group not in proposals:
            raw = await self.s.hostaway.reservation(rid)
            checkout = date.fromisoformat(raw["departureDate"])
            checkout_at = datetime.combine(checkout, time(_hour(
                raw.get("checkOutTime"), self.s.settings.default_checkout_hour)), TZ)
            nights = (checkout - date.fromisoformat(raw["arrivalDate"])).days
            if (str(raw.get("listingMapId")) != str(listing) or raw.get("status") not in ("new", "modified")
                    or local >= checkout_at or nights <= 0):
                proposals[group] = (checkout, None, "Reservation unavailable or checked out")
            elif nights < (config["min_nights"] or 1) or (config["max_nights"] and nights > config["max_nights"]):
                proposals[group] = (checkout, None, "Booked stay length is outside the owner’s settings")
            else:
                average = await self.booked_stay_average(rid, nights, raw) if config["use_stay_average"] else None
                proposals[group] = (checkout, average, None)
        checkout, average, reason = proposals[group]
        if reason:
            row["status"] = reason
            return
        if not 0 <= (date.fromisoformat(night) - checkout).days < MAX_EXTENSION_NIGHTS:
            row["status"] = "Outside the seven-night pricing window"
            return
        if night != checkout.isoformat() and await self._refresh_calendar_day(listing, checkout.isoformat(), night) is None:
            row["status"] = "An intervening night is unavailable"
            return
        percent = Decimal(config["percent"])
        target = (max(current, marked_up_average(average, percent)) if average is not None
                  else marked_up_average(current, percent))
        row["target"] = str(target.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
        row["status"] = "Current rate meets the pricing rule" if target == current else "Proposed rate only"

    async def _refresh_calendar_day(self, listing, start, night):
        first, last = date.fromisoformat(start), date.fromisoformat(night)
        for batch_start in (first, first + timedelta(days=5)):
            if batch_start > last:
                break
            batch_end = min(batch_start + timedelta(days=4), last)
            days = await self.s.hostaway.pricing_calendar(listing, batch_start.isoformat(), batch_end.isoformat())
            by_date = {day["date"]: day for day in days}
            expected = [(batch_start + timedelta(days=i)).isoformat() for i in range((batch_end - batch_start).days + 1)]
            if not all(key in by_date and eligible(by_date[key], True) for key in expected):
                return None
            if batch_end == last:
                return by_date[night]
        return None

    async def apply_refresh(self, token):
        async with self.rates_lock, self.s.extension_calendar_lock:
            rows = await self._refresh_plan()
            if token != self._refresh_token(rows):
                return rows, "The calendar or pricing settings changed. Review the new preview before applying."
            for row in rows:
                if row["status"] != "Ready":
                    continue
                listing, night, target = row["listing_id"], row["night"], money(row["target"])
                try:
                    now = self.s.now().astimezone(TZ)
                    config = read_settings(self.db)[row["owner"]]
                    if (now >= datetime.fromisoformat(row["checkout_at"]) or not config["enabled"]
                            or config["percent"] != row["percent"]
                            or SYNC_TIME <= now.strftime("%H:%M") < config["restore"]):
                        row["status"] = "Pricing window closed"
                        continue
                    day = await self._refresh_calendar_day(listing, row["window_start"], night)
                    current = money(day["price"]) if day else None
                    if current not in (money(row["current"]), target):
                        row["status"] = "Calendar changed before apply"
                        continue
                    if current != target:
                        await self.s.hostaway.apply_calendar_intervals(listing, [
                            {"startDate": night, "endDate": night, "price": float(target)},
                        ])
                        verified, = await self.s.hostaway.pricing_calendar(listing, night, night)
                        if money(verified["price"]) != target:
                            raise ValueError("Extension price readback did not match")
                    verified_at = self.s.now().astimezone(TZ)
                    self.db.execute(
                        "UPDATE extension_rates SET rate=?,stay_average_rate=?,snapshot_rate=?,applied=1,tracking=1, "
                        "verified_rate=?, verified_at=?, written_at=COALESCE(?, written_at) "
                        "WHERE listing_id=? AND night=?",
                        (str(target), row["average"], str(target), str(target), verified_at.isoformat(),
                         verified_at.isoformat() if current != target else None, listing, night),
                    )
                    record_price_window(self.db, row | {"rate": str(target)}, verified_at)
                    self.db.log("pricing.extension_rate", f"Recalculated listing {listing} on {night} at {target}",
                                reservation_id=row["reservation_id"])
                    row["status"] = "Updated"
                except Exception:
                    row["status"] = "Update could not be verified"
            return rows, "Refresh finished. Review the status for each night."

    async def tick(self):
        async with self.rates_lock:
            await self._tick()

    async def _tick(self):
        rules = read_settings(self.db)
        local = self.s.now().astimezone(TZ)
        today, clock = local.date(), local.strftime("%H:%M")
        stopped = await self.review_changed_checkouts(local, rules)
        async with self.s.extension_calendar_lock:
            await self.release_disabled_pricing(rules, today.isoformat())
            stopped |= await self.expire_at_checkout(local)
            await self.backfill_checkout_holds(local, rules)
        if not any(rule["enabled"] for rule in rules.values()):
            reconcile_bookings(self.db, local)
            return
        service_date = today.isoformat()
        self.db.execute("UPDATE extension_rates SET tracking=0 WHERE tracking=1 AND night < ?", (service_date,))
        if any(rule["enabled"] and not SYNC_TIME <= clock < rule["restore"] for rule in rules.values()):
            for item in self.db.query(
                "SELECT * FROM extension_messages WHERE processed=0 ORDER BY attempts,id LIMIT 20"
            ):
                if any(item["reservation_id"] == reservation for _, reservation in stopped):
                    continue
                try:
                    if await self.start_extension(item["reservation_id"], today, rules, clock=clock) is False:
                        self.db.execute("UPDATE extension_messages SET attempts=attempts+1 WHERE id=?", (item["id"],))
                        continue
                except Exception:
                    self.db.execute("UPDATE extension_messages SET attempts=attempts+1 WHERE id=?", (item["id"],))
                    self.db.log("pricing.extension_failed",
                                "Could not check extension dates; will retry", level="warning",
                                reservation_id=item["reservation_id"])
                    continue
                self.db.execute("UPDATE extension_messages SET processed=1 WHERE id=?", (item["id"],))

        checked = {}
        averages = {}
        if self._backfill_date != service_date:
            self._backfill_date = service_date
            self._backfilled_average_holds.clear()
        if any(rule["enabled"] and rule["use_stay_average"] and clock >= rule["restore"]
               for rule in rules.values()):
            for hold in self.db.query("SELECT listing_id,reservation_id,night FROM extension_checkout_holds "
                                      "WHERE checkout_at > ?", (local.isoformat(),)):
                group = (hold["listing_id"], hold["reservation_id"])
                if group in stopped or group in self._backfilled_average_holds:
                    continue
                try:
                    result = await self.start_extension(hold["reservation_id"], today, rules, clock=clock,
                                                        expected_checkout=hold["night"], averages=averages)
                    if result is False:
                        continue
                except Exception as exc:
                    self.db.log("pricing.extension_failed",
                                f"Could not refresh the seven-night window for listing {hold['listing_id']} "
                                f"({type(exc).__name__}).", level="warning", reservation_id=hold["reservation_id"])
                self._backfilled_average_holds.add(group)
        rows = self.db.query(
            "SELECT tracked.*, COALESCE(checkout_night, "
            "(SELECT MIN(night) FROM extension_rates AS first WHERE first.listing_id=tracked.listing_id "
            "AND first.reservation_id IS tracked.reservation_id)) AS pricing_start "
            "FROM extension_rates AS tracked WHERE tracking=1 ORDER BY listing_id,night"
        )
        for row in rows:
            group = (row["listing_id"], row["reservation_id"])
            if group in stopped:
                continue
            config = rules.get(row["owner"])
            if not config or not config["enabled"]:
                continue
            night = row["night"]
            try:
                start = date.fromisoformat(row["pricing_start"])
                target = date.fromisoformat(night)
                if (target - start).days >= MAX_EXTENSION_NIGHTS:
                    self.stop_tracking(row)
                    stopped.add(group)
                    continue
                first = checked.get(group, max(start, today))
                markup = row["base_rate"] is not None and money(row["rate"]) > money(row["base_rate"])
                while first < target:
                    last = min(first + timedelta(days=4), target - timedelta(days=1))
                    gap = await self.s.hostaway.pricing_calendar(row["listing_id"], first.isoformat(), last.isoformat())
                    if any(not eligible(day, markup) for day in gap):
                        self.stop_tracking(row)
                        stopped.add(group)
                        break
                    first = last + timedelta(days=1)
                if group in stopped:
                    continue
                day, = await self.s.hostaway.pricing_calendar(row["listing_id"], night, night)
                average = None
                if (row["use_stay_average"] and (not row["applied"] or
                        (clock >= config["restore"] and row["restored_on"] != service_date))
                        and not SYNC_TIME <= clock < config["restore"]):
                    if group not in averages:
                        reservation = await self.s.hostaway.reservation(row["reservation_id"])
                        checkout = date.fromisoformat(reservation["departureDate"])
                        nights = (checkout - date.fromisoformat(reservation["arrivalDate"])).days
                        if (checkout != start or nights <= 0
                                or reservation.get("status") not in ("new", "modified")
                                or int(reservation["listingMapId"]) != row["listing_id"]):
                            stopped.add(group)
                            continue
                        averages[group] = await self.booked_stay_average(row["reservation_id"], nights, reservation)
                    average = averages[group]
                if await self.apply_rate(row, day, service_date, clock, config, average=average) is False:
                    stopped.add(group)
                checked[group] = target + timedelta(days=1)
            except Exception:
                stopped.add(group)
                self.db.log("pricing.extension_failed", f"Could not verify extension price for "
                            f"listing {row['listing_id']} on {night}; will retry", level="warning")
        reconcile_bookings(self.db, self.s.now())
