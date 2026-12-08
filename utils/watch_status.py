# utils/watch_status.py
"""Who on a watchlist is online right now, for the list commands.

Uses the shared datafeed snapshot (vatsim_apis caches it for ~15 s across
every caller), so a list command costs no extra request when a monitor loop
fetched it moments ago. If the feed can't be had quickly, the lists still
show, just without online marks.
"""

import asyncio
import logging
import re

from .connection_kind import connection_kind, KIND_EMOJI
from .vatsim_datafeed import fetch_vatsim_data

log = logging.getLogger(__name__)

ONLINE = "\U0001f7e2"  # green circle
MAX_CALLSIGNS_SHOWN = 3


async def online_clients(timeout=8):
    """[(client, source), ...] for everyone online, or None if unavailable."""
    try:
        data = await asyncio.wait_for(fetch_vatsim_data(), timeout)
    except Exception as e:
        log.debug("watch status: datafeed unavailable: %s", e)
        return None
    if not isinstance(data, dict):
        return None
    out = [(c, "pilot") for c in data.get("pilots", []) or []]
    out += [(c, "controller") for c in data.get("controllers", []) or []]
    return out


def match_callsign_rule(rule, clients):
    rx = re.compile(str(rule).replace("*", ".*").upper())
    return [(c, s) for c, s in clients if rx.fullmatch(str(c.get("callsign", "")).upper())]


def match_type_rule(pattern, clients):
    pattern = str(pattern).upper()
    if "*" in pattern:
        rx = re.compile("^" + re.escape(pattern).replace(r"\*", ".*") + "$")
        ok = lambda t: rx.match(t) is not None  # noqa: E731
    else:
        ok = lambda t: t == pattern  # noqa: E731
    out = []
    for c, s in clients:
        if s != "pilot":
            continue
        t = ((c.get("flight_plan") or {}).get("aircraft_short") or "").upper()
        if t and ok(t):
            out.append((c, s))
    return out


def match_cid(cid, clients):
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return []
    out = []
    for c, s in clients:
        try:
            if int(c.get("cid", -1)) == cid:
                out.append((c, s))
        except (TypeError, ValueError):
            continue
    return out


def status_suffix(matches):
    """(prefix, suffix) for a list line: '🟢 ✈️' and ' — DAL123, DAL456 +2'.

    Empty strings when nobody matches.
    """
    if not matches:
        return "", ""
    emojis = []
    for c, s in matches:
        e = KIND_EMOJI[connection_kind(c, s)]
        if e not in emojis:
            emojis.append(e)
    callsigns = [str(c.get("callsign", "?")) for c, _ in matches]
    shown = ", ".join(callsigns[:MAX_CALLSIGNS_SHOWN])
    more = len(callsigns) - MAX_CALLSIGNS_SHOWN
    if more > 0:
        shown += f" +{more}"
    return f"{ONLINE} {' '.join(emojis)} ", f" — {shown}"


def mark_lines(items, matcher, clients, fmt):
    """Build list lines with online marks, online entries first.

    items:   iterable of (key, name)
    matcher: f(key, clients) -> matches
    fmt:     f(key, name) -> the plain line
    Returns (lines, online_count). clients None leaves lines unmarked.
    """
    online, offline = [], []
    for key, name in items:
        base = fmt(key, name)
        if clients is None:
            offline.append(base)
            continue
        prefix, suffix = status_suffix(matcher(key, clients))
        if prefix:
            online.append(f"{prefix}{base}{suffix}")
        else:
            offline.append(base)
    return online + offline, len(online)
