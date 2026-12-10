"""Send Stay Automation's lock battery readings to Workorders."""
import asyncio
import logging
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)


async def report_batteries(settings, readings: list[dict]) -> None:
    url = settings.workorders_battery_url.strip()
    token = settings.workorders_battery_token.strip()
    if not (url and token and readings):
        return
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname or target.username or target.password:
        log.warning("Workorders lock battery reporting requires an HTTPS service URL")
        return

    endpoint = url.rstrip("/") + "/api/integrations/stay-automation/lock-battery"
    async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
        # A failed property match can be retried on the next scheduled battery check.
        for start in range(0, len(readings), 4):
            batch = readings[start:start + 4]
            results = await asyncio.gather(*(client.post(
                endpoint, json=reading, headers={"Authorization": f"Bearer {token}"},
            ) for reading in batch), return_exceptions=True)
            if any(isinstance(response, httpx.Response) and response.status_code in (401, 404)
                   for response in results):
                log.warning("Workorders lock battery integration is unavailable or rejected its credentials")
                return
            for reading, response in zip(batch, results):
                if isinstance(response, Exception):
                    log.warning("Workorders battery report failed for listing %s", reading["listingId"])
                elif not response.is_success:
                    log.warning("Workorders battery report for listing %s returned HTTP %s",
                                reading["listingId"], response.status_code)
