"""Embeds for a VATSIM member: the one-embed profile behind !who / !cid,
and the VATUSA detail (!usa, and the VATUSA button on the profile).

Pure builders: callers fetch the API payloads and pass them in.
"""

from datetime import datetime, timezone

import discord
from dateutil import parser as dateparser

from config import atc_rating, pilot_rating, military_rating
from .connection_kind import KIND_EMOJI
from .embed_limits import truncate, clamp_embed
from .lookup import parse_time, fmt_hours

# Keys of api.vatsim.net/api/ratings/<cid>/ the profile shows on purpose.
# Anything else the API returns is listed under "Other" so nothing is lost.
_KNOWN_RATING_KEYS = {
    "id", "rating", "pilotrating", "militaryrating", "reg_date", "susp_date",
    "region", "division", "subdivision", "lastratingchange", "name_first",
    "name_last",
}


def _when(value):
    """'<t:ts:D> (<t:ts:R>)' or the raw value."""
    dt = parse_time(value)
    if not dt:
        return str(value) if value else ""
    ts = int(dt.timestamp())
    return f"<t:{ts}:D> (<t:{ts}:R>)"


def _map_rating(table, value):
    try:
        return table.get(int(value), str(value))
    except (TypeError, ValueError):
        return str(value)


def build_profile_embed(cid, ratings=None, stats=None, name=None, live=None, live_kind=None,
                        has_vatusa=False):
    """ONE embed summing up a member.

    ratings: api.vatsim.net/api/ratings/<cid>/ JSON (or None)
    stats:   api.vatsim.net/v2/members/<cid>/stats JSON (or None)
    name:    best known real name (VATUSA, then datafeed), or None
    live:    the member's datafeed client if connected; live_kind its
             connection_kind() label
    """
    ratings = ratings or {}
    title = f"{name} · CID {cid}" if name and name != "N/A" else f"CID {cid}"
    embed = discord.Embed(title=title, color=discord.Color.orange(),
                          timestamp=datetime.now(timezone.utc))
    lines = []

    if live:
        emoji = KIND_EMOJI.get(live_kind, "")
        lines.append(f"\U0001f7e2 **Online now** as {emoji} {live_kind} · `{live.get('callsign', '?')}`")
    else:
        lines.append("⚪ Offline")

    rbits = []
    if ratings.get("rating") is not None:
        rbits.append(f"ATC **{_map_rating(atc_rating, ratings['rating'])}**")
    if ratings.get("pilotrating") is not None:
        rbits.append(f"Pilot **{_map_rating(pilot_rating, ratings['pilotrating'])}**")
    if ratings.get("militaryrating"):
        rbits.append(f"Military **{_map_rating(military_rating, ratings['militaryrating'])}**")
    if rbits:
        lines.append(" · ".join(rbits))

    geo = [str(ratings[k]) for k in ("region", "division", "subdivision") if ratings.get(k)]
    if geo:
        lines.append("Region / division: " + " / ".join(geo))

    if ratings.get("reg_date"):
        lines.append(f"Registered {_when(ratings['reg_date'])}")
    if ratings.get("lastratingchange"):
        lines.append(f"Last rating change {_when(ratings['lastratingchange'])}")
    if ratings.get("susp_date"):
        lines.append(f"⛔ Suspended until {_when(ratings['susp_date'])}")

    if stats:
        try:
            atc = float(stats.get("atc") or 0)
            pilot = float(stats.get("pilot") or 0)
            lines.append(f"Total hours **{fmt_hours(atc + pilot)}** "
                         f"(ATC {fmt_hours(atc)} · Pilot {fmt_hours(pilot)})")
        except (TypeError, ValueError):
            pass

    if not ratings:
        lines.append("*VATSIM member details unavailable.*")

    embed.description = "\n".join(lines)

    other = [f"{k.replace('_', ' ').title()}: {v}" for k, v in ratings.items()
             if k not in _KNOWN_RATING_KEYS and v not in (None, "")]
    if other:
        embed.add_field(name="Other", value=truncate("\n".join(other), 1024), inline=False)

    hint = ["Stats"] + (["VATUSA"] if has_vatusa else []) + (["Live"] if live else [])
    embed.set_footer(text="Buttons: " + " · ".join(hint))
    return clamp_embed(embed)


# ── VATUSA ──────────────────────────────────────────────────────────


def _date(date_str):
    if not date_str:
        return "N/A"
    try:
        return dateparser.parse(date_str).strftime("%b %d, %Y")
    except Exception:
        return str(date_str)


def _bool(val):
    return str(val) if val is not None else "N/A"


def vatusa_main_fields(cid, data):
    name = f"{data.get('fname', '')} {data.get('lname', '')}".strip()
    rating_num = data.get("rating")
    rating_display = data.get("rating_short") or (
        _map_rating(atc_rating, rating_num) if rating_num is not None else "N/A")
    return name, {
        "CID": cid,
        "Name": name,
        "Email": data.get("email", "N/A"),
        "Facility": data.get("facility", "N/A"),
        "Rating": rating_display,
        "Home Controller": _bool(data.get("flag_homecontroller")),
        "Created At": _date(data.get("created_at")),
        "Updated At": _date(data.get("updated_at")),
        "Flag Needbasic": _bool(data.get("flag_needbasic")),
        "Flag Xferoverride": _bool(data.get("flag_xferOverride")),
        "Facility Join": _date(data.get("facility_join")),
        "Flag BroadcastoptedIn": _bool(data.get("flag_broadcastOptedIn")),
        "Flag PreventstaffAssign": _bool(data.get("flag_preventStaffAssign")),
        "Last Activity": _date(data.get("lastactivity")),
        "Discord ID": f"<@{data.get('discord_id')}>" if data.get("discord_id") else "N/A",
        "Last Cert Sync": _date(data.get("last_cert_sync")),
        "Flag Nameprivacy": _bool(data.get("flag_nameprivacy")),
        "Last Competency Date": _date(data.get("last_competency_date")),
        "Promotion Eligible": _bool(data.get("promotion_eligible")),
        "Transfer Eligible": _bool(data.get("transfer_eligible")),
        "Is Mentor": _bool(data.get("isMentor")),
        "Is Sup/Ins": _bool(data.get("isSupIns")),
        "Last Promotion": _date(data.get("last_promotion")),
    }


def vatusa_extra_sections(data):
    """[(name, text, inline)] for roles, visits, promotions, competencies."""
    roles = data.get("roles") or []
    visits = data.get("visiting_facilities") or data.get("visits") or []
    promotions = data.get("promotions") or []
    competencies = data.get("academy_competencies") or []

    roles_str = "\n".join(
        f"Facility: {r.get('facility', 'N/A')}; Role: {r.get('role', 'N/A')}; "
        f"Created At: {_date(r.get('created_at'))}" for r in roles) or "N/A"
    visits_str = "\n".join(
        f"Facility: {v.get('facility', 'N/A')}; Created At: {_date(v.get('created_at'))}; "
        f"Updated At: {_date(v.get('updated_at'))}" for v in visits) or "N/A"
    out = [("Roles", roles_str, True), ("Visiting Facilities", visits_str, True)]

    if promotions:
        lines = []
        for promo in promotions:
            f_raw, t_raw = promo.get("from", "N/A"), promo.get("to", "N/A")
            f_s = atc_rating.get(f_raw, str(f_raw)) if isinstance(f_raw, int) else f_raw
            t_s = atc_rating.get(t_raw, str(t_raw)) if isinstance(t_raw, int) else t_raw
            lines.append(f"From: {f_s} → To: {t_s}; Date: {_date(promo.get('created_at'))}")
        out.append(("Promotions", "\n".join(lines), False))
    if competencies:
        out.append(("Academy Competencies", "\n".join(
            f"{c.get('name', c.get('competency', 'N/A'))}; Date: {_date(c.get('created_at'))}"
            for c in competencies), False))
    return out


def build_usa_embeds(cid, data):
    """The two !usa embeds (profile fields, then roles/visits/promotions),
    each trimmed to Discord's limits."""
    name, fields = vatusa_main_fields(cid, data)
    e1 = discord.Embed(title=f"{name} | CID: {cid}", color=discord.Color.teal())
    for k, v in fields.items():
        e1.add_field(name=k, value=str(v) if str(v) else "N/A", inline=True)
    e2 = discord.Embed(title=f"Additional Info for CID: {cid}", color=discord.Color.dark_blue())
    for n, text, inline in vatusa_extra_sections(data):
        e2.add_field(name=n, value=truncate(text, 1024), inline=inline)
    return clamp_embed(e1), clamp_embed(e2)


def build_vatusa_page(cid, data):
    """Everything !usa shows, in ONE embed (the VATUSA button)."""
    name, fields = vatusa_main_fields(cid, data)
    embed = discord.Embed(title=f"VATUSA · {name or 'CID'} | CID: {cid}", color=discord.Color.teal())
    skip = {"CID", "Name"}
    embed.description = "\n".join(f"**{k}:** {v}" for k, v in fields.items() if k not in skip)
    for n, text, _inline in vatusa_extra_sections(data):
        embed.add_field(name=n, value=truncate(text, 1024), inline=False)
    return clamp_embed(embed)


__all__ = ["build_profile_embed", "build_usa_embeds", "build_vatusa_page"]
