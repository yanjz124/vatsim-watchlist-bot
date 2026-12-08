"""Pure helpers for the lookup commands (!who, !callsign, !status, !vatis,
!metar, !atis, !stats): finding clients in the datafeed, airport-code
normalization, "did you mean" suggestions, and compact formatting.

Nothing here touches the network, so it is easy to test offline.
"""

import difflib
import re
from datetime import datetime, timezone

import discord
from dateutil import parser as dateparser

from .connection_kind import connection_kind, KIND_EMOJI, ATC, PILOT

# ── datafeed ────────────────────────────────────────────────────────

# datafeed list -> the "_source" value the rest of the code uses
_LISTS = (("pilots", "pilot"), ("controllers", "controller"), ("atis", "atis"))


def _tagged(client, source):
    c = dict(client)
    c.setdefault("_source", source)
    return c


def find_by_callsign(feed, callsign):
    """(client copy tagged with _source, source) for an exact, case-insensitive
    callsign match in the datafeed, or (None, None)."""
    if not isinstance(feed, dict) or not callsign:
        return None, None
    want = str(callsign).strip().upper()
    for key, source in _LISTS:
        for client in feed.get(key) or []:
            if str(client.get("callsign", "")).upper() == want:
                return _tagged(client, source), source
    return None, None


def find_by_cid(feed, cid):
    """(client copy, source) for a CID. Controllers (incl. observers) win over
    pilots, matching what !status always did; ATIS connections come last."""
    if not isinstance(feed, dict):
        return None, None
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return None, None
    for key, source in (("controllers", "controller"), ("pilots", "pilot"), ("atis", "atis")):
        for client in feed.get(key) or []:
            try:
                if int(client.get("cid", -1)) == cid:
                    return _tagged(client, source), source
            except (TypeError, ValueError):
                continue
    return None, None


def online_callsigns(feed):
    """Every connected callsign (pilots, controllers, ATIS), upper-cased."""
    if not isinstance(feed, dict):
        return []
    out = []
    for key, _ in _LISTS:
        out.extend(str(c.get("callsign", "")).upper() for c in feed.get(key) or [] if c.get("callsign"))
    return out


def suggest_callsigns(query, callsigns, n=5):
    """Up to `n` online callsigns close to `query`, best first.

    Prefix matches (for queries of 3+ characters) come first, then
    difflib's closest matches. Empty when nothing is reasonably close.
    """
    q = str(query or "").strip().upper()
    if not q:
        return []
    pool = list(dict.fromkeys(c.upper() for c in callsigns if c))
    out = []
    if len(q) >= 3:
        out.extend(sorted((c for c in pool if c.startswith(q) and c != q), key=len))
    out.extend(difflib.get_close_matches(q, pool, n=n * 2, cutoff=0.6))
    return [c for c in dict.fromkeys(out) if c != q][:n]


def did_you_mean_text(query, callsigns, n=5):
    """'Did you mean `A`, `B`?' or '' when nothing is close."""
    hits = suggest_callsigns(query, callsigns, n=n)
    if not hits:
        return ""
    return "Did you mean " + ", ".join(f"`{h}`" for h in hits) + "?"


def autocomplete_callsigns(callsigns, current, limit=25):
    """Callsigns for a slash autocomplete: prefix matches first, then
    substring matches, capped at `limit` (Discord allows 25)."""
    cur = str(current or "").strip().upper()
    pool = sorted(set(c.upper() for c in callsigns if c))
    if not cur:
        return pool[:limit]
    starts = [c for c in pool if c.startswith(cur)]
    contains = [c for c in pool if cur in c and not c.startswith(cur)]
    return (starts + contains)[:limit]


# ── !who ────────────────────────────────────────────────────────────

WHO_CID, WHO_CALLSIGN, WHO_LNAME = "cid", "callsign", "lname"


def detect_who_query(query, callsigns):
    """What !who should do with `query`: WHO_CID for all digits, WHO_CALLSIGN
    when it is a connected callsign (any case), else WHO_LNAME."""
    q = str(query or "").strip()
    if q.isdigit():
        return WHO_CID
    if q.upper() in {c.upper() for c in callsigns}:
        return WHO_CALLSIGN
    return WHO_LNAME


# ── airports ────────────────────────────────────────────────────────


def normalize_airport(code):
    """Upper-case an airport code; a 3-letter code becomes K-prefixed ICAO
    (IAD -> KIAD). Codes with digits (FAA local ids like 1N7) are left alone."""
    c = str(code or "").strip().upper()
    if len(c) == 3 and c.isalpha():
        return "K" + c
    return c


def split_stations(text, limit=10):
    """'jfk, KLAX  ord' -> ['KJFK', 'KLAX', 'KORD'] (deduplicated, capped)."""
    parts = [p for p in re.split(r"[\s,;]+", str(text or "")) if p]
    return list(dict.fromkeys(normalize_airport(p) for p in parts))[:limit]


def atis_callsign_regex(icao):
    """Exact VATSIM ATIS callsigns for an airport: KIAD_ATIS, KIAD_D_ATIS, KIAD_A_ATIS."""
    return re.compile(rf"^{re.escape(icao.upper())}_(D_|A_)?ATIS$")


def match_atis(atis_list, code):
    """ATIS entries for `code` (3-letter codes also tried K-prefixed),
    matched exactly, so IAD never pulls in IADX_ATIS."""
    raw = str(code or "").strip().upper()
    candidates = list(dict.fromkeys([normalize_airport(raw), raw]))
    regexes = [atis_callsign_regex(c) for c in candidates if c]
    return [a for a in atis_list or []
            if any(r.match(str(a.get("callsign", "")).upper()) for r in regexes)]


# ── formatting ──────────────────────────────────────────────────────


def parse_time(value):
    """ISO string -> aware UTC datetime, or None."""
    if not value:
        return None
    try:
        dt = dateparser.isoparse(value) if isinstance(value, str) else value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        return None


def rel_ts(value, style="R"):
    """'<t:1700000000:R>' for an ISO string, or '' if unparseable."""
    dt = parse_time(value)
    return f"<t:{int(dt.timestamp())}:{style}>" if dt else ""


def zulu_hhmm(value):
    """'1430Z' from a datafeed HHMM ('1430') or an ISO timestamp; '' if empty/zero."""
    if value in (None, ""):
        return ""
    s = str(value).strip()
    if s.isdigit() and len(s) <= 4:
        if int(s) == 0:
            return ""
        return f"{s.zfill(4)}Z"
    dt = parse_time(s)
    return dt.strftime("%H%MZ") if dt else s


def hhmm_duration(value):
    """'2h15m' from a datafeed HHMM duration ('0215'); '' if empty/zero."""
    s = str(value or "").strip()
    if not s.isdigit():
        return s
    s = s.zfill(4)
    h, m = int(s[:-2]), int(s[-2:])
    if h == 0 and m == 0:
        return ""
    if h == 0:
        return f"{m}m"
    return f"{h}h{m:02d}m"


def flight_level(alt):
    """'FL350' for 18000 ft and up, '9500 ft' below, the raw text otherwise."""
    s = str(alt or "").strip().upper()
    if not s:
        return ""
    if s.startswith("FL"):
        return s
    if s.isdigit():
        n = int(s)
        if n == 0:
            return ""
        return f"FL{n // 100:03d}" if n >= 18000 else f"{n} ft"
    return s


def flight_rules(rules):
    r = str(rules or "").strip().upper()
    return {"I": "IFR", "V": "VFR", "Y": "IFR/VFR", "Z": "VFR/IFR"}.get(r, r)


def squawk_text(current, assigned):
    """'4521 (assigned 4521)'; just the current code when nothing is assigned."""
    cur = str(current or "").strip() or "----"
    asg = str(assigned or "").strip()
    if asg and asg != "0000":
        return f"{cur} (assigned {asg})"
    return cur


def fmt_hours(value):
    """1234.567 -> '1,234.6'."""
    try:
        return f"{float(value):,.1f}"
    except (TypeError, ValueError):
        return "0.0"


# ── !stats ──────────────────────────────────────────────────────────

STATS_RATINGS = ("s1", "s2", "s3", "c1", "c2", "c3", "i1", "i2", "i3", "sup", "adm")


def _num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def build_stats_embed(cid, data, real_name=None):
    """!stats: hours rounded to one decimal, total in the title, ratings with
    zero hours hidden, no blank filler fields."""
    data = data or {}
    atc, pilot = _num(data.get("atc")), _num(data.get("pilot"))
    total = atc + pilot
    who = f"{real_name} ({cid})" if real_name and real_name != "N/A" else f"CID {cid}"
    embed = discord.Embed(
        title=f"Stats for {who} · {fmt_hours(total)} h total",
        description=(f"{KIND_EMOJI[ATC]} ATC **{fmt_hours(atc)} h** · "
                     f"{KIND_EMOJI[PILOT]} Pilot **{fmt_hours(pilot)} h**"),
        color=discord.Color.green(),
    )
    rows = [f"{k.upper()}: {fmt_hours(_num(data.get(k)))} h"
            for k in STATS_RATINGS if round(_num(data.get(k)), 1) > 0]
    if rows:
        embed.add_field(name="Controller hours by rating", value="\n".join(rows), inline=False)
    embed.set_footer(text="Source: VATSIM stats API")
    embed.timestamp = datetime.now(timezone.utc)
    return embed


# ── links ───────────────────────────────────────────────────────────


def radar_url(cid=None, kind=None):
    if cid and kind == "Pilot":
        return f"https://vatsim-radar.com/?pilot={int(cid)}"
    return "https://vatsim-radar.com/"


def stats_url(cid):
    return f"https://stats.vatsim.net/stats/{int(cid)}"


def flightaware_url(callsign):
    return f"https://flightaware.com/live/flight/{str(callsign).upper()}"


__all__ = [
    "find_by_callsign", "find_by_cid", "online_callsigns", "suggest_callsigns",
    "did_you_mean_text", "autocomplete_callsigns", "detect_who_query",
    "WHO_CID", "WHO_CALLSIGN", "WHO_LNAME", "normalize_airport", "split_stations",
    "atis_callsign_regex", "match_atis", "parse_time", "rel_ts", "zulu_hhmm",
    "hhmm_duration", "flight_level", "flight_rules", "squawk_text", "fmt_hours",
    "build_stats_embed", "radar_url", "stats_url", "flightaware_url", "connection_kind",
]
