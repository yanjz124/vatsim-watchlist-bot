# utils/http.py
"""One aiohttp session for the whole process.

Opening a ClientSession per request throws away the connection pool (and
the TLS handshake) every time. Everything in core, and anything the
deployment layers on top, should call get_session() instead:

    from utils import get_session

    session = get_session()
    async with session.get(url) as resp:
        ...

Do not use the session as a context manager (`async with get_session()`):
that closes it for everyone. Call close_session() once, from the bot's
close(), on shutdown.
"""

import logging
from typing import Optional

import aiohttp

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = aiohttp.ClientTimeout(total=20)

_session: Optional[aiohttp.ClientSession] = None


def get_session() -> aiohttp.ClientSession:
    """Return the shared session, creating it on first use (or after close).

    Must be called from inside the running event loop. A per-request
    `timeout=` still overrides the 20 s default.
    """
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=DEFAULT_TIMEOUT)
    return _session


async def close_session():
    """Close the shared session. Safe to call more than once."""
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
        log.info("shared HTTP session closed")
    _session = None
