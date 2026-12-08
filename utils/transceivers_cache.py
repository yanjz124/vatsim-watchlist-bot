# utils/transceivers_cache.py

import asyncio
import logging
from typing import Optional, List

import aiohttp

from .http import get_session

log = logging.getLogger(__name__)

TRANSCEIVERS_URL = "https://data.vatsim.net/v3/transceivers-data.json"

# Global cache
_transceivers_cache = []
_cache_lock = asyncio.Lock()
_cache_task = None


async def _fetch_transceivers_loop():
    """Background task that fetches transceivers data every 15 seconds."""
    global _transceivers_cache

    while True:
        try:
            session = get_session()
            async with session.get(TRANSCEIVERS_URL, timeout=aiohttp.ClientTimeout(total=10)) as response:
                if response.status == 200:
                    data = await response.json()
                    async with _cache_lock:
                        _transceivers_cache = data
                else:
                    log.warning("transceivers fetch failed: HTTP %s", response.status)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("transceivers fetch error: %r", e)

        await asyncio.sleep(15)


def start_transceivers_cache():
    """Start the background cache updater task."""
    global _cache_task
    if _cache_task is None or _cache_task.done():
        _cache_task = asyncio.create_task(_fetch_transceivers_loop())


async def get_transceivers_data() -> list:
    """Get the cached transceivers data."""
    async with _cache_lock:
        return _transceivers_cache.copy()


async def get_frequencies_for_callsign(callsign: str) -> Optional[List[str]]:
    """
    Get formatted frequencies for a given callsign.

    Args:
        callsign: The callsign to look up

    Returns:
        List of frequency strings in MHz format (e.g., ["122.800", "121.500"])
        or None if callsign not found
    """
    data = await get_transceivers_data()

    for entry in data:
        if entry.get('callsign', '').upper() == callsign.upper():
            transceivers = entry.get('transceivers', [])
            if not transceivers:
                return None

            # Convert Hz to MHz and format
            frequencies = []
            for t in transceivers:
                freq_hz = t.get('frequency', 0)
                # Convert to MHz and round to 3 decimal places (effectively removes the Hz portion)
                freq_mhz = freq_hz / 1_000_000
                frequencies.append(f"{freq_mhz:.3f}")

            return frequencies

    return None
