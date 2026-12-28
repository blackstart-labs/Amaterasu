import asyncio
from logging import WARNING, getLogger

import httpx

from bot.core.config_manager import Config

KUMA_INTERVAL = 60

LOGGER = getLogger(__name__)
# httpx logs every request URL at INFO, and this one holds the push token.
getLogger("httpx").setLevel(WARNING)


async def kuma_heartbeat():
    """Ping the configured Uptime Kuma push URL until the task is cancelled."""
    if not Config.KUMA_URL:
        return

    failing = False
    async with httpx.AsyncClient(follow_redirects=True) as client:
        while True:
            try:
                response = await client.get(Config.KUMA_URL, timeout=10)
                if response.status_code >= 400:
                    raise RuntimeError(f"HTTP {response.status_code}")
                if failing:
                    LOGGER.info("Uptime Kuma heartbeat works again")
                failing = False
            except asyncio.CancelledError:
                raise
            except Exception as err:
                # Once per outage. The push URL is a secret, httpx errors may quote it.
                if not failing:
                    why = str(err) if type(err) is RuntimeError else type(err).__name__
                    LOGGER.warning(
                        "Uptime Kuma heartbeat failed (%s), retrying every %ss",
                        why,
                        KUMA_INTERVAL,
                    )
                failing = True

            await asyncio.sleep(KUMA_INTERVAL)
