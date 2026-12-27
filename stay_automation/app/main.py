"""Entry point: web dashboard, periodic sync loops, and the stdin webhook reader."""
import asyncio
import logging
import sys
import threading
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

import uvicorn

from .climate import ClimateManager
from .code_guard import CodeGuard
from .config import load_settings
from .db import DB
from .ha import HAClient
from .extension_followup import preview_followups
from .extension_inquiry import discover_website_inquiries, run_inquiries
from .extension_live import poll_numbered_extension_replies, run_extension_live
from .hostaway import HostawayClient
from .holiday_calendar import reconcile_holidays
from .listing_disclosure import rollout_disclosure
from .locks import LockManager
from .monthly_discount import reconcile_monthly_discount
from .monthly_discount_savings import update_monthly_discount_savings
from .property_sheet import PropertySheet
from .sync import Syncer
from .web import create_app
from .pricing import PricingSimulator
from .friday_special import restore_friday

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("stay")

LOCK_TICK_MINUTES = 5
CLIMATE_TICK_MINUTES = 5
BATTERY_CHECK_MINUTES = 60


async def run_logged(name: str, job: Callable[[], Awaitable[object]], db: DB) -> None:
    try:
        await job()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("%s failed", name)
        db.log(f"{name}.failed", f"{name} failed: {exc}", level="error")


async def every(minutes: float, name: str, job: Callable[[], Awaitable[object]], db: DB) -> None:
    while True:
        await asyncio.sleep(minutes * 60)
        await run_logged(name, job, db)


def start_stdin_reader(loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
    def read() -> None:
        for line in sys.stdin:
            if line.strip():
                loop.call_soon_threadsafe(queue.put_nowait, line.strip())

    threading.Thread(target=read, name="stdin", daemon=True).start()


async def consume_webhooks(queue: asyncio.Queue, syncer: Syncer) -> None:
    while True:
        line = await queue.get()
        try:
            await syncer.handle_webhook(line)
        except Exception as exc:
            log.exception("webhook failed")
            syncer.db.log("webhook.failed", f"Webhook could not be processed: {exc}", level="error")


def build():
    settings = load_settings()
    db = DB(settings.db_path)
    if not db.one("SELECT 1 FROM events LIMIT 1"):
        db.log("db.fresh", "Started with an EMPTY database: lock automation, backup codes and staff all start "
                           "from scratch. If you expected existing settings, this is a new install or a second "
                           "copy of the add-on (check Home Assistant for two 'Stays' add-ons).", level="warning")
    hostaway = HostawayClient(
        settings.hostaway_account_id, settings.hostaway_api_key,
        load_token=lambda: db.get_setting("hostaway_token"),
        save_token=lambda token: db.set_setting("hostaway_token", token),
    )
    ha = HAClient(settings.ha_url, settings.ha_token,
                  extra_climate_entities=lambda: (db.get_setting("lyric_climate_entities", "") or "").split())
    syncer = Syncer(db, settings, hostaway, ha)
    pricing = PricingSimulator(syncer)
    locks = LockManager(syncer)
    code_guard = CodeGuard(syncer, locks.alert)
    climate = ClimateManager(syncer, locks.alert)
    property_sheet = PropertySheet(syncer)
    syncer.on_thermostats = climate.tick_property

    async def sync_with_alerts():
        try:
            changed = await syncer.sync_reservations()
        except Exception:
            await locks.alert("Hostaway synchronization failed", "Booking updates could not be refreshed. Check the Hostaway connection; the last saved reservations remain available.",
                              key=f"hostaway_sync:{syncer.now().strftime('%Y-%m-%dT%H')}", category="hostaway",
                              property_ids=[p['id'] for p in db.query("SELECT id FROM properties WHERE active=1")])
            raise
        await run_logged("holiday_calendar", lambda: reconcile_holidays(syncer), db)
        return changed

    async def retry_staff_alerts():
        await locks.alert_service.flush(channel='ha')
        await locks.alert_service.flush(channel='email')

    discover = _then(syncer.import_listings, syncer.discover_locks)

    async def startup() -> None:
        try:
            await syncer.fix_addon_slug()
        except Exception as exc:  # never block startup over the webhook wiring
            db.log("setup.webhook", f"Could not check the add-on slug: {exc}", level="warning")
        await discover()
        await sync_with_alerts()
        await climate.refresh()
        await climate.check_batteries()

    async def monthly_discounts() -> None:
        async def reconcile():
            await reconcile_monthly_discount(syncer)

        await run_logged("monthly_discount", reconcile, db)
        await every(1, "monthly_discount", reconcile, db)

    async def savings_ledger() -> None:
        async def update():
            await update_monthly_discount_savings(syncer)

        await run_logged("monthly_discount_savings", update, db)
        await every(5, "monthly_discount_savings", update, db)

    async def listing_disclosures() -> None:
        if not settings.is_addon:
            return
        complete = False

        async def run_batch():
            nonlocal complete
            complete = await rollout_disclosure(syncer)

        while not complete:
            await run_logged("listing_disclosure", run_batch, db)
            if not complete:
                await asyncio.sleep(60)

    async def nightly_calendar_holds() -> None:
        atlanta = ZoneInfo("America/New_York")
        while True:
            now = syncer.now().astimezone(atlanta)
            next_run = now.replace(hour=1, minute=0, second=0, microsecond=0, fold=0)
            if next_run.timestamp() <= now.timestamp():
                next_run += timedelta(days=1)
            await asyncio.sleep(next_run.timestamp() - now.timestamp())
            for owner in ("Kurt", "Mike"):
                await run_logged(
                    "extension_live_nightly",
                    lambda: run_extension_live(syncer, calendar_only=True, owner=owner, restore_holds=True),
                    db,
                )

    async def scheduler() -> None:
        # One chain so the startup sync finishes before the periodic loops begin.
        await run_logged("startup", startup, db)
        await asyncio.gather(
            monthly_discounts(),
            savings_ledger(),
            nightly_calendar_holds(),
            listing_disclosures(),
            every(settings.sync_minutes, "sync", sync_with_alerts, db),
            every(settings.lock_discovery_minutes, "lock_discovery", discover, db),
            every(1, "door_code_guard", code_guard.tick, db),
            every(LOCK_TICK_MINUTES, "lock_automation", locks.tick, db),
            every(CLIMATE_TICK_MINUTES, "thermostats", climate.tick, db),
            every(0.25, "friday_special_cleanup", lambda: restore_friday(pricing), db),
            every(0.25, "thursday_special", pricing.tick_thursday_schedule, db),
            every(0.25, "monday_special", lambda: pricing.tick_thursday_schedule(weekday=0), db),
            every(1, "extension_pricing", syncer.extension_pricing.tick, db),
            every(2, "website_inquiries", lambda: discover_website_inquiries(syncer), db),
            every(0.25, "extension_inquiries", lambda: run_inquiries(syncer), db),
            every(2, "extension_reply_check", lambda: poll_numbered_extension_replies(syncer), db),
            every(30, "extension_live", lambda: run_extension_live(syncer), db),
            every(30, "extension_live_mike", lambda: run_extension_live(syncer, owner="Mike"), db),
            every(30, "extension_followups", lambda: preview_followups(syncer, locks.alert_service), db),
            every(5, "property_sheet", property_sheet.push, db),
            every(1, "staff_alert_delivery", retry_staff_alerts, db),
            every(5, "integration_reauthorization", locks.alert_service.integrations, db),
            every(1, "temperature_guest_notes", climate.daily_pauses.flush_note_updates, db),
            every(0.25, "daily_temperature_queue", climate.daily_tick, db),
            every(CLIMATE_TICK_MINUTES, "temperature_complaints", climate.daily_pauses.monitor, db),
            every(BATTERY_CHECK_MINUTES, "batteries", climate.check_batteries, db),
        )

    @asynccontextmanager
    async def lifespan(app):
        tasks = [asyncio.create_task(scheduler())]
        if settings.is_addon:
            queue: asyncio.Queue = asyncio.Queue()
            start_stdin_reader(asyncio.get_running_loop(), queue)
            tasks.append(asyncio.create_task(consume_webhooks(queue, syncer)))
        yield
        for task in tasks:
            task.cancel()
        await hostaway.close()
        await ha.close()

    return create_app(syncer, locks, lifespan=lifespan, pricing=pricing, code_guard=code_guard)


def _then(*jobs: Callable[[], Awaitable[object]]) -> Callable[[], Awaitable[None]]:
    async def run() -> None:
        for job in jobs:
            await job()
    return run


if __name__ == "__main__":
    uvicorn.run(build(), host="0.0.0.0", port=8099, proxy_headers=False)
