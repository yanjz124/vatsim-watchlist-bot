"""Common formatter for VATSIM client status embeds.

Used by anything that needs to render a 'who's online' card: manual
lookups (!status, !callsign, !who), monitor notifications (callsign, CID,
type, coc keyword, new CID), etc. Produces a (discord.Embed, optional
discord.File) pair so the caller can attach the position map.

The card is compact: one identity line (callsign, CID, name, rating,
server), one flight line for pilots (KIAD → KLAX (alt KONT) · B738 · FL350
· 450 kt · IFR) or a frequency line for controllers, then Route / Remarks /
ATIS as fields. Every part is trimmed to Discord's limits, so a huge route,
remarks or ATIS can no longer make the send fail.

What the client is connected as (Pilot, ATC, Observer, Supervisor, ATIS)
comes from utils.connection_kind, so an observer is never called ATC.
"""

import asyncio
import logging
from datetime import datetime, timezone

import discord
from dateutil import parser

from utils import fetch_vatsim_data, get_frequencies_for_callsign
from utils.connection_kind import (
    connection_kind, KIND_EMOJI, PILOT, ATC, OBSERVER, SUPERVISOR, ATIS,
)
from utils.embed_limits import truncate, clamp_embed
from utils.geo import reverse_geocode, UNKNOWN
from utils.lookup import (
    zulu_hhmm, hhmm_duration, flight_level, flight_rules, squawk_text, rel_ts,
)
from utils.mapbox_static import generate_map_image
from utils.track_history import (
    record_position, get_track, smart_zoom_for_track,
)
from config import facility

log = logging.getLogger(__name__)

# Total characters build_status_embed() allows itself. Discord's cap is
# 6000; monitors add a few fields of their own afterwards (new-CID alerts
# add four), so leave them room.
STATUS_EMBED_BUDGET = 5200

# Optional extras for status cards. Each entry is an async callable
# (embed, client_data, kind) that may add a field; a deployment registers its
# own (the private bot adds a "real world" line for airline callsigns) and
# removes it on unload. Each gets ENRICHER_TIMEOUT seconds, and a failure or
# timeout only costs that extra, never the card.
STATUS_ENRICHERS = []
ENRICHER_TIMEOUT = 3.0

# Frequency observers and supervisors sit on; meaningless to show.
NO_FREQ = {"199.998", "199.9980", ""}

KIND_COLOR = {
    PILOT: discord.Color.blue(),
    ATC: discord.Color.green(),
    OBSERVER: discord.Color.light_grey(),
    SUPERVISOR: discord.Color.orange(),
    ATIS: discord.Color.teal(),
}

FACILITY_NAMES = {
    0: "Observer", 1: "Flight Service", 2: "Delivery", 3: "Ground",
    4: "Tower", 5: "Approach/Departure", 6: "Center",
}


# Human-readable labels used by the change-summary footer.
_FIELD_NAMES = {
    "initial": "initial connection",
    "position": "position/map",
    "callsign": "callsign",
    "rating": "rating",
    "server": "server",
    "start_time": "logon time",
    "frequency": "frequency",
    "facility": "facility",
    "visual_range": "visual range",
    "text_atis": "ATIS",
    "last_updated": "controller update",
    "atis_code": "ATIS code",
    "transponder": "squawk",
    "assigned_transponder": "assigned squawk",
    "aircraft": "aircraft",
    "flight_rules": "flight rules",
    "departure": "departure",
    "arrival": "arrival",
    "alternate": "alternate",
    "cruise_tas": "cruise speed",
    "altitude": "altitude",
    "deptime": "departure time",
    "enroute_time": "enroute time",
    "fuel_time": "fuel time",
    "route": "route",
    "remarks": "remarks",
}

# fingerprint["status"] values callers use -> datafeed list name
_STATUS_SOURCE = {
    "pilot": "pilot", "controller": "controller", "atc": "controller",
    "observer": "controller", "supervisor": "controller", "atis": "atis",
}


# ── small helpers ────────────────────────────────────────────────────


def _format_vatsim_time(s):
    """Render a VATSIM ISO timestamp as 'YYYY-MM-DD HH:MMZ\\n<t:ts:R>'.
    Returns the raw string on parse failure, 'N/A' if empty."""
    if not s:
        return "N/A"
    try:
        dt = parser.isoparse(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return f"{dt.strftime('%Y-%m-%d %H:%MZ')}\n<t:{int(dt.timestamp())}:R>"
    except (ValueError, TypeError):
        return s


def _format_qnh(live_entry):
    """Return a one-line QNH string, or empty if both values missing."""
    inhg = live_entry.get("qnh_i_hg", "N/A")
    mb = live_entry.get("qnh_mb", "N/A")
    parts = []
    if inhg != "N/A":
        parts.append(f"{inhg} inHg")
    if mb != "N/A":
        parts.append(f"{mb} hPa")
    return f"QNH: {' / '.join(parts)}" if parts else ""


def _pick_aircraft(fp):
    """Aircraft display preference: short -> faa -> raw -> 'N/A'."""
    return next((fp.get(k) for k in ("aircraft_short", "aircraft_faa", "aircraft")
                 if fp.get(k)), "N/A")


def status_source(client_data, is_atc=False, fingerprint=None):
    """Which datafeed list the client came from: 'pilot', 'controller' or
    'atis'. Uses client_data['_source'], then fingerprint['status'], then
    the caller's is_atc flag."""
    src = str((client_data or {}).get("_source") or "").lower()
    if src in ("pilot", "controller", "atis"):
        return src
    if isinstance(fingerprint, dict):
        src = _STATUS_SOURCE.get(str(fingerprint.get("status") or "").lower())
        if src:
            return src
    return "controller" if is_atc else "pilot"


def status_kind(client_data, is_atc=False, fingerprint=None):
    """Pilot / ATC / Observer / Supervisor / ATIS for a status card."""
    return connection_kind(client_data, status_source(client_data, is_atc, fingerprint))


def _identity_line(client_data, rating):
    callsign = client_data.get("callsign") or "N/A"
    bits = [f"**{callsign}**", f"CID {client_data.get('cid', 'N/A')}"]
    name = str(client_data.get("name") or "").strip()
    if name and name != str(client_data.get("cid")):
        bits.append(name)
    if rating:
        bits.append(str(rating))
    if client_data.get("server"):
        bits.append(str(client_data["server"]))
    return " · ".join(bits)


def pilot_summary_line(fp):
    """'KIAD → KLAX (alt KONT) · B738 · FL350 · 450 kt · IFR'."""
    dep = fp.get("departure") or "????"
    arr = fp.get("arrival") or "????"
    route = f"{dep} → {arr}"
    if fp.get("alternate"):
        route += f" (alt {fp['alternate']})"
    bits = [route, _pick_aircraft(fp)]
    alt = flight_level(fp.get("altitude"))
    if alt:
        bits.append(alt)
    tas = str(fp.get("cruise_tas") or "").strip()
    if tas and tas.lstrip("0"):
        bits.append(f"{tas.lstrip('0')} kt")
    rules = flight_rules(fp.get("flight_rules"))
    if rules:
        bits.append(rules)
    return " · ".join(bits)


def pilot_times_line(client_data, fp):
    """'Squawk 4521 (assigned 4521) · Dep 1430Z · Enroute 2h15m · Fuel 3h30m'."""
    bits = [f"Squawk {squawk_text(client_data.get('transponder'), (fp or {}).get('assigned_transponder'))}"]
    if fp:
        dep = zulu_hhmm(fp.get("deptime"))
        if dep:
            bits.append(f"Dep {dep}")
        ete = hhmm_duration(fp.get("enroute_time"))
        if ete:
            bits.append(f"Enroute {ete}")
        fuel = hhmm_duration(fp.get("fuel_time"))
        if fuel:
            bits.append(f"Fuel {fuel}")
    return " · ".join(bits)


def _online_line(client_data):
    logon = client_data.get("logon_time")
    since = rel_ts(logon)
    if not since:
        return ""
    return f"Online since {zulu_hhmm(logon)} ({since})"


def compose_status_embed(client_data, display_name, rating, kind,
                         frequencies=None, fingerprint=None):
    """The status card without network lookups (no map, no AFV fetch).

    `frequencies` is the AFV list for the callsign, if known. Returns a
    discord.Embed already trimmed to Discord's limits.
    """
    client_data = client_data or {}
    emoji = KIND_EMOJI.get(kind, "")
    embed = discord.Embed(
        title=f"{display_name} is online as {emoji} {kind}".replace("  ", " "),
        color=KIND_COLOR.get(kind, discord.Color.blue()),
        timestamp=datetime.now(timezone.utc),
    )
    lines = [_identity_line(client_data, rating)]
    freqs = [f for f in dict.fromkeys(frequencies or []) if f]

    if kind == PILOT:
        fp = client_data.get("flight_plan") or {}
        lines.append(pilot_summary_line(fp) if fp else "No flight plan filed")
        lines.append(pilot_times_line(client_data, fp))
        if freqs:
            lines.append("Tuned: " + ", ".join(freqs))
        online = _online_line(client_data)
        if online:
            lines.append(online)
        embed.description = "\n".join(lines)
        if fp.get("route"):
            embed.add_field(name="Route", value=truncate(fp["route"], 1024), inline=False)
        if fp.get("remarks"):
            embed.add_field(name="Remarks", value=truncate(fp["remarks"], 1024), inline=False)
    else:
        bits = []
        if kind == OBSERVER:
            bits.append(f"{emoji} Observer (not controlling)")
        elif kind == SUPERVISOR:
            bits.append(f"{emoji} Network supervisor")
        if kind in (ATC, ATIS):
            primary = freqs[0] if freqs else str(client_data.get("frequency") or "")
            if primary and primary not in NO_FREQ:
                extra = f" (+{', '.join(freqs[1:])})" if len(freqs) > 1 else ""
                bits.append(f"**{primary}**{extra}")
        if kind == ATC:
            fac = client_data.get("facility")
            if fac is not None:
                bits.append(FACILITY_NAMES.get(fac, facility.get(fac, f"Facility {fac}")))
            if client_data.get("visual_range"):
                bits.append(f"{client_data['visual_range']} NM range")
        if kind == ATIS and client_data.get("atis_code"):
            bits.append(f"Info **{client_data['atis_code']}**")
        if bits:
            lines.append(" · ".join(bits))
        online = _online_line(client_data)
        if online:
            lines.append(online)
        upd = rel_ts(client_data.get("last_updated"))
        if upd:
            lines.append(f"Last updated {upd}")
        embed.description = "\n".join(lines)
        atis = client_data.get("text_atis") or []
        if isinstance(atis, str):
            atis = [atis]
        text = "\n".join(str(t) for t in atis if t)
        if text:
            embed.add_field(name="ATIS" if kind == ATIS else "Controller info",
                            value=truncate(text, 1024), inline=False)

    try:
        _set_footer_from_fingerprint(embed, fingerprint)
    except Exception:
        log.exception("failed to set footer")
    return clamp_embed(embed, STATUS_EMBED_BUDGET)


# ── data feed access ────────────────────────────────────────────────


async def _get_live_entry(cid):
    """Find the live data-feed entry for a CID (controller or pilot)."""
    try:
        data = await fetch_vatsim_data()
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    for entry in data.get("controllers", []):
        if entry.get("cid") == cid:
            return entry
    for entry in data.get("pilots", []):
        if entry.get("cid") == cid:
            return entry
    return None


async def _afv_frequencies(callsign):
    """AFV transceiver frequencies for a callsign (may be empty)."""
    try:
        return list(await get_frequencies_for_callsign(callsign) or [])
    except Exception as e:
        log.warning("AFV freq fetch failed for %s: %r", callsign, e)
        return []


# ── position field + map image ──────────────────────────────────────


async def _attach_position_and_map(embed, client_data, is_atc):
    """Add the Position field and the map image (if lat/lon available).
    Returns a discord.File for the map attachment, or None."""
    live = await _get_live_entry(client_data.get("cid"))
    if not live:
        return None

    lat = live.get("latitude")
    lon = live.get("longitude")
    if lat is None or lon is None:
        return None

    current_alt = live.get("altitude", "N/A")
    groundspeed = live.get("groundspeed", "N/A")
    heading = live.get("heading", "N/A")
    qnh = _format_qnh(live)

    # Geocoding is optional: with no OPENCAGE_KEY configured every lookup
    # returns UNKNOWN, and printing that on every embed reads as broken
    # rather than deliberate. Omit the line instead.
    # Altitude only widens the cache cell -- a cruising aircraft doesn't
    # need street-level resolution, and a coarse cell is the only way it
    # ever hits the cache at all.
    location = await reverse_geocode(
        lat, lon, altitude_ft=None if current_alt == 'N/A' else current_alt)
    coords = f'{lat:.5f}, {lon:.5f}'
    telemetry = (
        f'Alt: {current_alt} ft | GS: {groundspeed} kts | HDG: {heading}°'
    )
    parts = [coords] + ([location] if location and location != UNKNOWN else []) + [telemetry]
    position_info = chr(10).join(parts)
    if qnh:
        position_info += f" | {qnh}"
    embed.add_field(name="Position", value=truncate(position_info, 1024), inline=False)

    # Pilots get the colored trail; controllers get a single pin.
    path = None
    path_altitudes = None
    map_zoom = 7
    if not is_atc:
        try:
            cid = client_data.get("cid")
            callsign = live.get("callsign")
            alt_for_trail = None if current_alt == "N/A" else current_alt
            record_position(cid, lat, lon,
                            callsign=callsign, altitude=alt_for_trail)
            track = get_track(cid)
            if len(track) >= 2:
                path = [(p[0], p[1]) for p in track]
                path_altitudes = [p[2] for p in track]
            gs_val = groundspeed if isinstance(groundspeed, (int, float)) else None
            hd_val = heading if isinstance(heading, (int, float)) else None
            map_zoom = smart_zoom_for_track(
                track, lat, lon,
                groundspeed_kts=gs_val, heading_deg=hd_val,
                fallback=7,
            )
        except Exception:
            log.exception("track history failed")

    map_img = await generate_map_image(
        lat, lon,
        pins=[(lat, lon)],
        path_coords=path,
        path_altitudes=path_altitudes,
        zoom=map_zoom,
    )
    if map_img and not isinstance(map_img, str):
        embed.set_image(url="attachment://position_map.png")
        return discord.File(map_img, filename="position_map.png")
    return None


# ── footer ──────────────────────────────────────────────────────────


def _set_footer_from_fingerprint(embed, fingerprint):
    """Render a human-readable 'Updated: X, Y' footer when the
    fingerprint carries updated_at + updated_keys. The embed's timestamp
    (shown next to the footer) says when."""
    if not isinstance(fingerprint, dict):
        return
    if not fingerprint.get("updated_at"):
        return
    keys = fingerprint.get("updated_keys") or []
    readable = [_FIELD_NAMES.get(k, k) for k in keys]
    embed.set_footer(text=f"Updated: {', '.join(readable) if readable else 'no changes'}")
    try:
        embed.timestamp = datetime.fromtimestamp(int(fingerprint["updated_at"]), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        pass


# ── public entry point ──────────────────────────────────────────────


async def build_status_embed(client_data, display_name, rating,
                             is_atc=False, fingerprint=None):
    """(embed, file-or-None) status card for a datafeed client.

    Signature and return value are unchanged from the original; what the
    client is connected as is now worked out by connection_kind() from
    client_data['_source'] / fingerprint['status'] / is_atc.
    """
    client_data = client_data or {}
    kind = status_kind(client_data, is_atc, fingerprint)
    callsign = client_data.get("callsign", "N/A")

    freqs = []
    if kind in (PILOT, ATC, ATIS):
        freqs = await _afv_frequencies(callsign)

    embed = compose_status_embed(client_data, display_name, rating, kind,
                                 frequencies=freqs, fingerprint=fingerprint)

    for enrich in list(STATUS_ENRICHERS):
        try:
            await asyncio.wait_for(enrich(embed, client_data, kind), ENRICHER_TIMEOUT)
        except Exception as e:
            log.debug("status enricher %r skipped: %r", enrich, e)

    file = None
    try:
        file = await _attach_position_and_map(embed, client_data, kind != PILOT)
    except Exception:
        log.exception("failed to attach map")

    return clamp_embed(embed, STATUS_EMBED_BUDGET), file
