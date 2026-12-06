"""Dashboard served through HA Ingress. All links are relative so they work under the ingress path."""
import asyncio
import json
import re
import secrets
import sqlite3

import httpx
from contextlib import asynccontextmanager, nullcontext, suppress
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, parse_qs

from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .extension_live import HOLD_FIELDS, calendar_enabled_for, displayed_turnover_nights, hold_settings, live_property, owner_setting, run_extension_live, selected_properties
from .extension_preview import interpret_inquiry_reply, local_scenario_time, scan_extensions, simulate_inquiry
from .extension_pricing import OWNERS as EXTENSION_OWNERS, SETTINGS_KEY as EXTENSION_SETTINGS_KEY, TZ
from .extension_pricing import read_settings as extension_rules, validate_settings as validate_extension_rules
from .extension_report import report_rows as extension_report_rows
from .booking_report import report_window, thursday_bookings
from .climate import (
    DEFAULTS as CLIMATE_DEFAULTS, LABELS as CLIMATE_LABELS, RANGES as CLIMATE_RANGES,
    VERIFY_GRACE_SECONDS, is_summer, occupancy, occupying_reservation, setpoint, took_effect,
)
from .daily_temperature import DEFAULTS as DAILY_DEFAULTS, RANGES as DAILY_RANGES, current_stay
from .alerts import CATEGORIES, OWNERS, SMTP_FIELDS, email_address
from .hostaway import HostawayError
from .locks import DEFAULT_GUEST_MESSAGE, DEFAULTS, LockManager, _utc, add_time, new_backup_code
from .reservations import code_status, property_state, within
from .sync import Syncer
from . import navigation_help, staff_signin
from .setup_help import SETUP_FIELDS
from .pricing import THURSDAY_END_DAYS, manual_settings, PricingSimulator, DEFAULTS as PRICING_DEFAULTS, TZ as PRICING_TZ, read_config as pricing_config, validate as validate_pricing
from .property_sheet import PropertySheet, valid_endpoint

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")

STATUS_LABELS = {
    "occupied": "Occupied",
    "vacant": "Vacant",
    "arriving_today": "Arriving today",
    "departing_today": "Departing today",
    "turnover_today": "Turnover today",
}
CODE_LABELS = {
    "in_lock": "In lock",
    "missing": "Missing",
    "unknown": "Not checked yet",
    "no_code": "No code from Hostaway",
    "no_lock": "No lock",
    "none": "",
}
BOARD_SHOWS = {"attention", "arriving", "departing", "occupied", "vacant", "all"}
MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June",
               "July", "August", "September", "October", "November", "December"]
LOCK_GUEST_KEYS = ("add_hour", "early_lead_hours", "final_check_minutes")
LOCK_ADVANCED_KEYS = ("afternoon_check_hour", "retry_minutes", "daily_check_hour", "report_hour", "stale_check_minutes")
CLIMATE_GUEST_KEYS = ("occ_summer", "occ_winter", "vac_summer", "vac_winter", "therm_lead_hours", "therm_lag_hours")
CLIMATE_MONTH_KEYS = ("summer_start_month", "summer_end_month")
CLIMATE_ADVANCED_KEYS = (
    "vacant_reset_hour", "therm_offline_minutes", "therm_retry_minutes",
    "therm_max_per_tick", "therm_gap_seconds", "battery_alert_percent",
)


def _fmt(iso: str | None, tz) -> str:
    if not iso:
        return ""
    return datetime.fromisoformat(iso).astimezone(tz).strftime("%a %b %d, %I:%M %p").replace(" 0", " ")


def _deg(value: float | None) -> str:
    return "" if value is None else f"{value:g}°"


def _ago(iso: str | None, now: datetime, stale_after: timedelta) -> tuple[str, bool]:
    """A short age, and whether it is old enough to warn about."""
    if not iso:
        return "never", True
    then = datetime.fromisoformat(iso)
    if then.tzinfo is None:
        then = then.replace(tzinfo=now.tzinfo)
    seconds = max(0, (now - then.astimezone(now.tzinfo)).total_seconds())
    stale = seconds > stale_after.total_seconds()
    if seconds < 45:
        return "just now", stale
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))} min ago", stale
    if seconds < 48 * 3600:
        hours = max(1, int(seconds // 3600))
        return ("1 hour ago" if hours == 1 else f"{hours} hours ago"), stale
    days = max(1, int(seconds // 86400))
    return ("1 day ago" if days == 1 else f"{days} days ago"), stale


def _board_back(show: str, sort: str, q: str, notice: str = "", *, owner: str = "") -> str:
    show = show if show in BOARD_SHOWS else "attention"
    sort = "name" if sort == "name" else "attention"
    args = {"show": show, "sort": sort, "q": q}
    if owner in EXTENSION_OWNERS:
        args["owner"] = owner
    if notice:
        args["notice"] = notice
    return ".?" + urlencode(args)


SETUP_SECTIONS = (
    ("connections", "Connections"),
    ("locks", "Lock automation"),
    ("thermostats", "Thermostat automation"),
    ("pricing", "Pricing rules"),
    ("alerts", "Alert delivery"),
)


def _done(url: str, notice: str) -> RedirectResponse:
    """Redirect back to a page with a one-line confirmation the page shows once."""
    return RedirectResponse(url + ("&" if "?" in url else "?") + urlencode({"notice": notice}), status_code=303)


def _set_phrase(t: dict[str, Any]) -> str:
    if t["target_temp"] is not None:
        return f"set {_deg(t['target_temp'])}"
    if t["target_low"] is not None and t["target_high"] is not None:
        return f"set {_deg(t['target_low'])}–{_deg(t['target_high'])}"
    return ""


def _clamped(t: dict[str, Any], wanted: int) -> int:
    low, high = t.get("min_temp"), t.get("max_temp")
    if low is not None and high is not None and not low <= wanted <= high:
        return int(min(max(wanted, low), high))
    return int(wanted)


def _reading(t: dict[str, Any]) -> str:
    bits = []
    if t["current_temp"] is not None:
        bits.append(_deg(t["current_temp"]))
    if t["state"]:
        bits.append(str(t["state"]))
    phrase = _set_phrase(t)
    if phrase:
        bits.append(phrase)
    return " · ".join(bits) or "No reading"


def _climate_views(therms: list[dict], prop: dict, reservations: list[dict], now: datetime,
                   cfg: dict[str, int]) -> list[dict[str, Any]]:
    """What each thermostat should be doing, and the one problem line when it is not."""
    summer = is_summer(now.date(), cfg["summer_start_month"], cfg["summer_end_month"])
    wanted = setpoint(occupancy(reservations, now, cfg["therm_lead_hours"], cfg["therm_lag_hours"]), summer, cfg)
    want_mode = "cool" if summer else "heat"
    occupying = occupying_reservation(reservations, now, cfg["therm_lead_hours"], cfg["therm_lag_hours"])
    views = []
    for t in therms:
        detail = " · ".join(x for x in (t["hvac_action"], f"fan {t['fan_mode']}" if t["fan_mode"] else "") if x)
        if t["offline_since"]:
            ago, _ = _ago(t["offline_since"], now, timedelta(0))
            views.append({
                "name": t["name"], "line": f"Offline since {ago}" if ago != "never" else "Offline",
                "ok": False, "detail": detail, "action": "",
                "problem": f"{t['name']} offline (Home Assistant says {t['state'] or 'nothing'})",
            })
            continue
        if not prop["thermostat_automation"]:
            views.append({"name": t["name"], "line": _reading(t), "ok": True, "detail": detail,
                          "problem": None, "action": ""})
            continue
        adopted = bool(
            occupying and (
                t.get("last_reservation_id") == occupying["id"]
                or (not t.get("last_reservation_id") and occupying["arrival_date"] != now.date().isoformat())
            )
        )
        schedule_temp = _clamped(t, wanted)
        on_target = (
            t["state"] == want_mode and took_effect({"temperature": schedule_temp}, t)
        )
        schedule = f"{want_mode.title()} {schedule_temp}°"
        now_bits = " ".join(x for x in (_deg(t["current_temp"]), t["state"]) if x)
        set_bit = _set_phrase(t)
        verifying = t.get("verification_started_at")
        if verifying and not on_target:
            try:
                elapsed = now - datetime.fromisoformat(verifying)
            except (TypeError, ValueError):
                elapsed = None
            if elapsed is not None and timedelta(0) <= elapsed < timedelta(seconds=VERIFY_GRACE_SECONDS):
                views.append({"name": t["name"], "line": f"Waiting for thermostat to confirm {schedule}",
                              "ok": True, "detail": detail, "problem": None, "action": ""})
                continue
        if t["fail_count"] and not adopted and not on_target:
            views.append({
                "name": t["name"], "line": f"Should be {schedule} · last try failed",
                "ok": False, "detail": detail, "action": "",
                "problem": f"{t['name']}: {t['last_error']} (tries: {t['fail_count']})",
            })
            continue
        if on_target:
            limit = f" · device allows {schedule_temp}°" if schedule_temp != wanted else ""
            views.append({
                "name": t["name"], "line": f"{schedule} · now {now_bits} · on target{limit}",
                "ok": True, "detail": detail, "problem": None, "action": "",
            })
            continue
        if adopted:
            views.append({
                "name": t["name"], "line": f"Now {now_bits} · left for this stay",
                "ok": True, "detail": detail, "problem": None, "action": "",
            })
            continue
        asked = f"{want_mode.title()} {wanted}°"
        if not occupying:
            views.append({"name": t["name"], "line": f"Vacant setting will be restored to {asked} · now {now_bits}" + (f", {set_bit}" if set_bit else ""),
                          "ok": True, "detail": detail, "action": "", "problem": None})
            continue
        views.append({
            "name": t["name"],
            "line": " · ".join(x for x in (f"Should be {asked}", f"now {now_bits}".strip(), set_bit) if x),
            "ok": False, "detail": detail, "action": "",
            "problem": f"{t['name']} should be {asked}. Now {now_bits}" + (f", {set_bit}" if set_bit else ""),
        })
    return views


def _context(state, tz) -> str:
    label = STATUS_LABELS[state.status]
    if state.current:
        return f"{label} · {state.current['guest_name']} out {_fmt(state.current['check_out_at'], tz)}"
    if state.next:
        return f"{label} · {state.next['guest_name']} in {_fmt(state.next['check_in_at'], tz)}"
    return label


def street_key(name: str) -> tuple[str, int, str]:
    """Alphabetical by street name, then street number: "Maple 124b" and "124 Maple" both sort under Maple, by 124."""
    words = " ".join(re.findall(r"(?<!\d)[a-z]+", name.lower()))
    number = re.search(r"\d+", name)
    return words, int(number.group()) if number else 0, name.lower()


def missing_code_warning_due(reservation: dict[str, Any] | None, now: datetime,
                             add_hour: int, early_lead_hours: int,
                             final_check_minutes: int, grace_minutes: int = 15) -> bool:
    """Only warn after the lock's scheduled guest-code installation plus grace."""
    if reservation is None:
        return False
    scheduled = add_time(reservation, add_hour, early_lead_hours, final_check_minutes)
    return now >= scheduled + timedelta(minutes=grace_minutes)


def dashboard_rows(syncer: Syncer, query: str = "", *, owner: str = "") -> list[dict[str, Any]]:
    now = syncer.now()
    tz = syncer.tz
    locks_by_property: dict[int, list[dict]] = {}
    for lock in syncer.db.query("SELECT * FROM locks WHERE property_id IS NOT NULL ORDER BY name"):
        locks_by_property.setdefault(lock["property_id"], []).append(lock)

    therms_by_property: dict[int, list[dict]] = {}
    for t in syncer.db.query(
        "SELECT t.*, s.value AS verification_started_at FROM thermostats t "
        "LEFT JOIN settings s ON s.key = 'thermostat_verifying:' || t.entity_id "
        "WHERE t.property_id IS NOT NULL ORDER BY t.name"
    ):
        therms_by_property.setdefault(t["property_id"], []).append(t)
    battery_limit = syncer.db.get_int("battery_alert_percent", CLIMATE_DEFAULTS["battery_alert_percent"])
    cfg = {k: syncer.db.get_int(k, v) for k, v in CLIMATE_DEFAULTS.items()}

    rows = []
    for prop in syncer.db.query(
        "SELECT * FROM properties WHERE active=1 AND (?='' OR owner_scope=?) ORDER BY name",
        (owner, owner),
    ):
        if query and query.lower() not in prop["name"].lower():
            continue
        reservations = syncer.reservations_for(prop["id"])
        state = property_state(reservations, now)
        locks = locks_by_property.get(prop["id"], [])
        per_lock = [
            code_status(
                state.next, None if lock["code_hashes"] is None else set(json.loads(lock["code_hashes"])),
                True, syncer.code_hash,
            )
            for lock in locks
        ] or [code_status(state.next, None, False, syncer.code_hash)]
        # The worst lock decides: one lock without the code means the guest may be stuck at that door.
        order = ["missing", "unknown", "no_code", "in_lock", "no_lock", "none"]
        code = min(per_lock, key=order.index)
        read_at = max((l["codes_read_at"] for l in locks if l["codes_read_at"]), default=None)
        read_ago, read_stale = _ago(read_at, now, timedelta(hours=12))

        problems = []
        soon = within(state.next, now, 36)
        if code == "missing" and soon and state.next:
            lock_cfg = {key: syncer.db.get_int(key, DEFAULTS[key])
                        for key in ("add_hour", "early_lead_hours", "final_check_minutes")}
            if missing_code_warning_due(state.next, now, **lock_cfg):
                problems.append({"text": f"Guest code missing. Last read {read_ago}.", "action": "check_lock"})
        if code == "no_code" and soon:
            problems.append({"text": "No door code in Hostaway.", "action": ""})
        for lock in locks:
            if lock["state"] == "unavailable":
                problems.append({"text": f"{lock['name']} offline", "action": "check_lock"})
            elif lock["codes_error"]:
                problems.append({"text": f"{lock['name']}: read failed", "action": "check_lock"})
            if prop["lock_automation"] and lock["fail_count"] and lock["state"] != "unavailable":
                # Hostaway/HA wording stays in the Log; the board gets a short line.
                error = (lock["last_error"] or "").split(" (")[0]
                problems.append({
                    "text": f"{lock['name']}: {error or 'check failed'}, tried {lock['fail_count']}x",
                    "action": "check_lock",
                    "retry_removal_lock": lock["id"] if ", still has " in f", {error}" else None,
                })
            if lock["battery"] is not None and lock["battery"] < battery_limit:
                problems.append({"text": f"{lock['name']}: battery {lock['battery']}%", "action": ""})
        therms = therms_by_property.get(prop["id"], [])
        climate = _climate_views(therms, prop, reservations, now, cfg)
        for view in climate:
            if view["problem"]:
                problems.append({"text": view["problem"], "action": view["action"]})

        rows.append({
            "id": prop["id"],
            "name": prop["name"],
            "status": state.status,
            "status_label": STATUS_LABELS[state.status],
            "context": _context(state, tz),
            "current_guest": state.current["guest_name"] if state.current else "",
            "current_out": _fmt(state.current["check_out_at"], tz) if state.current else "",
            "next_guest": state.next["guest_name"] if state.next else "",
            "next_in": _fmt(state.next["check_in_at"], tz) if state.next else "",
            "next_out": _fmt(state.next["check_out_at"], tz) if state.next else "",
            "next_id": state.next["id"] if state.next else None,
            "code_custom": bool(state.next and state.next.get("override_code")),
            "next_in_sort": state.next["check_in_at"] if state.next else "9999",
            "door_code": (state.next or {}).get("door_code") or "",
            "code": code,
            "code_label": CODE_LABELS[code],
            "locks": locks,
            "lock_read": read_ago if locks else "",
            "lock_stale": bool(locks and read_at and read_stale),
            "problems": problems,
            "lock_automation": prop["lock_automation"],
            "climate": climate,
            "battery": min((l["battery"] for l in locks if l["battery"] is not None), default=None),
            "battery_low": any(l["battery"] is not None and l["battery"] < battery_limit for l in locks),
        })
    rows.sort(key=lambda r: (not r["problems"], r["next_in_sort"]))
    return rows


SETTING_LABELS = {
    "add_hour": "Add guest code at (hour, 0-23, arrival day)",
    "early_lead_hours": "For early check-ins, add this many hours before",
    "afternoon_check_hour": "Afternoon re-check (hour)",
    "final_check_minutes": "Final check, minutes before check-in",
    "retry_minutes": "Retry failed locks every (minutes)",
    "daily_check_hour": "Daily lock check (hour)",
    "report_hour": "Daily arrivals report (hour)",
    "stale_check_minutes": "Alert if Hostaway has not removed a guest code this many minutes after checkout",
}


def create_app(syncer: Syncer, locks: LockManager | None = None, lifespan=None, *, pricing=None) -> FastAPI:
    booking_report_task = None

    @asynccontextmanager
    async def app_lifespan(app):
        async with (lifespan(app) if lifespan else nullcontext()) as state:
            try:
                yield state
            finally:
                if booking_report_task is not None and not booking_report_task.done():
                    booking_report_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await booking_report_task

    app = FastAPI(lifespan=app_lifespan, docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    # The stylesheet URL changes whenever the file does, so a browser or the HA ingress proxy never serves a stale copy.
    templates.env.globals["css_v"] = int((HERE / "static" / "style.css").stat().st_mtime)
    db = syncer.db
    pricing = pricing if pricing is not None else PricingSimulator(syncer)

    @app.exception_handler(HostawayError)
    async def hostaway_failed(request: Request, exc: HostawayError):
        """Show what is wrong (usually the credentials) instead of a 500 stack trace."""
        db.log("hostaway.error", str(exc), level="error")
        return page(request, "error.html", response_status=502, message=str(exc))

    @app.exception_handler(StarletteHTTPException)
    async def bad_input(request: Request, exc: StarletteHTTPException):
        """A rejected form entry (wrong code length, duplicate name...) gets a readable page, not bare JSON.
        Webhooks and other machine callers keep the normal response."""
        if exc.status_code != 400 or "webhook" in request.url.path:
            return await http_exception_handler(request, exc)
        return page(request, "error.html", response_status=400, title="That was not saved", message=exc.detail)

    def page(request: Request, name: str, *, response_status: int = 200, **ctx: Any) -> HTMLResponse:
        now = syncer.now()
        sync_ago, sync_stale = _ago(
            db.get_setting("last_sync_at"), now,
            timedelta(minutes=max(45, syncer.settings.sync_minutes * 3)))
        webhook_ago, _ = _ago(db.get_setting("last_webhook_at"), now, timedelta(days=365))
        candidates = (ctx.get("selected_owner"), ctx.get("extension_owner"),
                      ctx.get("owner"), ctx.get("special_owner"), request.query_params.get("owner"))
        nav_owner = next((owner for owner in candidates if owner in EXTENSION_OWNERS), "")
        return templates.TemplateResponse(request, name, {
            "nav_owner": nav_owner,
            "owner_query": f"?owner={nav_owner}" if nav_owner else "",
            "extension_owners": EXTENSION_OWNERS,
            "last_sync": _fmt(db.get_setting("last_sync_at"), syncer.tz),
            "last_webhook": _fmt(db.get_setting("last_webhook_at"), syncer.tz),
            "sync_ago": sync_ago,
            "sync_stale": sync_stale,
            "webhook_ago": webhook_ago,
            "notice": request.query_params.get("notice", "")[:200],
            "setup_sections": SETUP_SECTIONS,
            **ctx,
        }, status_code=response_status)

    def topic_url(topic, owner):
        if not (topic.owner_scoped and owner):
            return topic.href
        path, separator, fragment = topic.href.partition("#")
        delimiter = "&" if "?" in path else "?"
        return f"{path}{delimiter}owner={owner}{separator}{fragment}"

    @app.get("/navigation-help", response_class=HTMLResponse)
    @app.post("/navigation-help", response_class=HTMLResponse)
    async def show_navigation_help(request: Request, question: str = Form("", max_length=240)):
        question = question.strip()
        response = page(request, "navigation_help.html", question=question,
                        matches=navigation_help.find_topics(question), topics=navigation_help.TOPICS,
                        topic_url=topic_url)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/staff-signin/key", response_class=HTMLResponse)
    async def staff_signin_key(request: Request):
        if not staff_signin.staff_username(request):
            raise HTTPException(403, "This page requires an authorized Home Assistant account.")
        return HTMLResponse(
            "<h1>Staff sign-in public key</h1><pre>" + staff_signin.public_key(db) + "</pre>",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/staff-signin/{destination}", response_class=HTMLResponse)
    async def open_staff_settings(request: Request, destination: str):
        username = staff_signin.staff_username(request)
        if not username or destination not in staff_signin.DESTINATIONS:
            raise HTTPException(403, "This page requires an authorized Home Assistant account.")
        if destination == "journey-log":
            return await open_journey_log(request, username)
        nonce = secrets.token_urlsafe(24)
        response = page(request, "staff_signin.html", render_origin=staff_signin.RENDER_ORIGIN,
                        assertion=staff_signin.assertion(db, username, destination), script_nonce=nonce)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            f"default-src 'none'; script-src 'nonce-{nonce}'; form-action {staff_signin.RENDER_ORIGIN}"
        )
        return response

    async def open_journey_log(request: Request, username: str):
        download = "csv" in request.query_params
        destination = "/owner-settings/journey-log"
        try:
            async with httpx.AsyncClient(base_url=staff_signin.RENDER_ORIGIN, timeout=12) as client:
                sign_in = await client.post(
                    "/staff-signin",
                    data={"assertion": staff_signin.assertion(db, username, "journey-log")},
                    headers={"Origin": "https://ha.atlantatemporaryhousing.com"},
                )
                if sign_in.status_code != 303 or sign_in.headers.get("Location") != destination:
                    raise HTTPException(502, "The Guest Journey Log could not verify staff sign-in.")
                report = await client.get(destination, params={"csv": "1"} if download else None)
                report.raise_for_status()
        except httpx.HTTPError as exc:
            raise HTTPException(502, "The Guest Journey Log is temporarily unavailable.") from exc
        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
        if download:
            headers["Content-Disposition"] = 'attachment; filename="ATH-Guest-Journey-Log.csv"'
        else:
            headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
        return Response(report.content, media_type="text/csv" if download else "text/html", headers=headers)

    @app.get("/ai-rework", response_class=HTMLResponse)
    async def ai_rework(request: Request):
        if not staff_signin.staff_username(request):
            raise HTTPException(403, "This page requires an authorized Home Assistant account.")
        response = page(request, "ai_rework.html", active="ai-rework")
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.get("/ai-rework-report", response_class=HTMLResponse)
    async def ai_rework_report(request: Request):
        username = staff_signin.staff_username(request)
        if not username:
            raise HTTPException(403, "This page requires an authorized Home Assistant account.")
        try:
            async with httpx.AsyncClient(base_url=staff_signin.RENDER_ORIGIN, timeout=35) as client:
                sign_in = await client.post(
                    "/staff-signin",
                    data={"assertion": staff_signin.assertion(db, username, "owner")},
                    headers={"Origin": "https://ha.atlantatemporaryhousing.com"},
                )
                if sign_in.status_code != 303 or sign_in.headers.get("Location") != "/owner-settings":
                    raise HTTPException(502, "The report could not verify staff sign-in.")
                report = await client.get("/owner-settings/ai-rework/november-2026")
                report.raise_for_status()
        except httpx.HTTPError as exc:
            raise HTTPException(502, "The November guest questions report is temporarily unavailable.") from exc
        return Response(report.content, media_type="text/html", headers={
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff",
        })

    @app.get("/", response_class=HTMLResponse)
    async def status(request: Request, q: str = "", show: str = "attention", sort: str = "attention",
                     owner: str = ""):
        ref = urlsplit(request.headers.get('referer', ''))
        public = urlsplit(db.get_setting('public_url', '') or '')
        if public.netloc and ref.netloc == public.netloc and '/hassio/ingress/' in ref.path and parse_qs(ref.query).get('stay_page') == ['properties']:
            return RedirectResponse('properties', status_code=302)
        owner = owner if owner in EXTENSION_OWNERS else ""
        rows = dashboard_rows(syncer, q, owner=owner)
        counts = {k: sum(1 for r in rows if r["status"] == k) for k in STATUS_LABELS}
        problems = sum(1 for r in rows if r["problems"])
        total = len(rows)
        filters = {
            "attention": lambda r: bool(r["problems"]),
            "arriving": lambda r: r["status"] in ("arriving_today", "turnover_today"),
            "departing": lambda r: r["status"] in ("departing_today", "turnover_today"),
            "occupied": lambda r: r["status"] == "occupied",
            "vacant": lambda r: r["status"] == "vacant",
        }
        show = show if show in filters or show == "all" else "attention"
        if show != "all":
            rows = [r for r in rows if filters[show](r)]
        sort = sort if sort == "name" else "attention"
        if sort == "name":
            rows.sort(key=lambda r: street_key(r["name"]))
        return page(request, "status.html", rows=rows, q=q, counts=counts, problems=problems, total=total,
                    show=show, sort=sort, selected_owner=owner, owner_options=EXTENSION_OWNERS)

    @app.get("/properties", response_class=HTMLResponse)
    async def properties(request: Request, owner: str = ""):
        owner = owner if owner in EXTENSION_OWNERS else ""
        props = db.query("SELECT * FROM properties WHERE (?='' OR owner_scope=?) ORDER BY name", (owner, owner))
        property_ids = {p["id"] for p in props}
        locks = db.query("SELECT * FROM locks ORDER BY name")
        thermostats = db.query("SELECT * FROM thermostats ORDER BY name")
        if owner:
            locks = [lock for lock in locks if lock["property_id"] in property_ids]
            thermostats = [t for t in thermostats if t["property_id"] in property_ids]
        by_property: dict[int, list[dict]] = {}
        for lock in locks:
            if lock["property_id"]:
                by_property.setdefault(lock["property_id"], []).append(lock)
        therm_by_property: dict[int, list[dict]] = {}
        for t in thermostats:
            if t["property_id"]:
                therm_by_property.setdefault(t["property_id"], []).append(t)
        gaps = []
        for prop in props:
            stay = current_stay(syncer.reservations_for(prop["id"]), syncer.now())
            prop["daily_pause"] = (db.one("SELECT * FROM thermostat_stay_pauses WHERE reservation_id=?", (stay["id"],)) if stay else None)
            prop["daily_ntc_pending"] = bool(stay and db.one("SELECT 1 FROM thermostat_note_updates WHERE reservation_id=? AND synced_at IS NULL", (stay["id"],)))
            if prop["daily_ntc_pending"] and                    show=show, sort=sort, selected_owner=owner, owner_options=EXTENSION_OWNERS)

    @app.get("/properties", response_class=HTMLResponse)
    async def properties(request: Request, owner: str = ""):
        owner = owner if owner in EXTENSION_OWNERS else ""
        props = db.query("SELECT * FROM properties WHERE (?='' OR owner_scope=?) ORDER BY name", (owner, owner))
        property_ids = {p["id"] for p in props}
        locks = db.query("SELECT * FROM locks ORDER BY name")
        thermostats = db.query("SELECT * FROM thermostats ORDER BY name")
        if owner:
            locks = [lock for lock in locks if lock["property_id"] in property_ids]
            thermostats = [t for t in thermostats if t["property_id"] in property_ids]
        by_property: dict[int, list[dict]] = {}
        for lock in locks:
            if lock["property_id"]:
                by_property.setdefault(lock["property_id"], []).append(lock)
        therm_by_property: dict[int, list[dict]] = {}
        for t in thermostats:
            if t["property_id"]:
                therm_by_property.setdefault(t["property_id"], []).append(t)
        gaps = []
        for prop in props:
            stay = current_stay(syncer.reservations_for(prop["id"]), syncer.now())
            prop["daily_pause"] = (db.one("SELECT * FROM thermostat_stay_pauses WHERE reservation_id=?", (stay["id"],)) if stay else None)
            prop["daily_ntc_pending"] = bool(stay and db.one("SELECT 1 FROM thermostat_note_updates WHERE reservation_id=? AND synced_at IS NULL", (stay["id"],)))
            if prop["daily_ntc_pending"] and not prop["daily_pause"]:
                prop["daily_pause"] = {"reason": "Daily adjustment paused; NTC is waiting to save in Hostaway.", "source": "Automatic pause"}
            prop["lock_list"] = by_property.get(prop["id"], [])
            prop["therm_list"] = therm_by_property.get(prop["id"], [])
            if not prop["active"]:
                continue
            if not prop["lock_list"]:
                gaps.append({"id": prop["id"], "name": prop["name"], "why": "No lock assigned"})
            for lock in prop["lock_list"]:
                if lock["state"] == "unavailable":
                    gaps.append({"id": prop["id"], "name": prop["name"], "why": f"{lock['name']} offline"})
            for t in prop["therm_list"]:
                if t["offline_since"]:
                    gaps.append({"id": prop["id"], "name": prop["name"], "why": f"{t['name']} offline"})
        automation = db.one(
            "SELECT COUNT(*) AS homes, COALESCE(SUM(lock_automation), 0) AS locks, "
            "COALESCE(SUM(thermostat_automation), 0) AS therms FROM properties "
            "WHERE active=1 AND (?='' OR owner_scope=?)", (owner, owner))
        return page(request, "properties.html", properties=props, locks=locks, thermostats=thermostats,
                    gaps=gaps, automation=automation, selected_owner=owner, owner_options=EXTENSION_OWNERS,
                    open_locks=[l for l in locks if not l["property_id"]],
                    open_thermostats=[t for t in thermostats if not t["property_id"]])

    @app.get("/listing-preview/{property_id}", response_class=JSONResponse)
    async def download_listing_preview(property_id: int):
        prop = db.one("SELECT hostaway_listing_id FROM properties WHERE id=?", (property_id,))
        if not prop or not prop["hostaway_listing_id"]:
            raise HTTPException(404, "No Hostaway listing linked to this property")
        try:
            preview = await syncer.hostaway.listing_preview(prop["hostaway_listing_id"])
        except (HostawayError, httpx.HTTPError, ValueError):
            raise HTTPException(502, "Hostaway listing preview could not be retrieved") from None
        return JSONResponse(preview, headers={
            "Content-Disposition": f'attachment; filename="listing-preview-{property_id}.json"',
            "Cache-Control": "no-store",
        })

    @app.post("/properties-save")
    async def properties_save(request: Request):
        """Apply only what was changed on this page (each field is posted next to the value it was shown with),
        so saving a stale tab, or a page that loaded before someone else's change, cannot flip other homes."""
        form = await request.form()
        props = db.query("SELECT * FROM properties")
        taken = {