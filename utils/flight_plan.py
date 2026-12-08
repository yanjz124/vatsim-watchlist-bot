# utils/flight_plan.py
"""The "Flight plan" button on VATSIM pilot cards.

Pressing it replies privately (only the presser sees it) with the pilot's
filed plan as the datafeed has it right now, written out as an ICAO flight
plan, plus the cruise, times and squawk at a glance. Under it is a "File on
VATSIM" link that opens myVATSIM's flight plan form prefilled with the same
plan, for flying it yourself. A pilot who has logged off but still has a
prefile gets that instead.

The button is a DynamicItem: its custom_id carries the CID and callsign
("fp:<cid>:<callsign>"), so it needs no stored state and keeps working
after a restart once register_flight_plan_button() has run. It also
answers anyone, whatever the view it sits in restricts its own buttons to.
"""

import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlencode

import discord

from .lookup import flight_level, flight_rules, hhmm_duration, zulu_hhmm
from .vatsim_datafeed import fetch_vatsim_data

log = logging.getLogger(__name__)

FIELD_LIMIT = 1024

VATSIM_PREFILE = "https://my.vatsim.net/pilots/flightplan"
SIMBRIEF_DISPATCH = "https://dispatch.simbrief.com/options/custom"
# Discord rejects link buttons whose URL is longer than this.
DISCORD_URL_MAX = 512


def _clip(text, limit=FIELD_LIMIT):
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _cid(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def find_plan(feed, cid, callsign):
    """(client, flight_plan, prefiled) for this pilot, preferring the online
    connection with the same callsign, then any online connection of that
    CID, then a prefile. flight_plan is None when there is none to show."""
    if not isinstance(feed, dict):
        return None, None, False
    callsign = str(callsign or "").upper()
    pilots = [p for p in feed.get("pilots") or [] if _cid(p.get("cid")) == cid]
    pilots.sort(key=lambda p: str(p.get("callsign", "")).upper() != callsign)
    if pilots:
        return pilots[0], pilots[0].get("flight_plan"), False
    prefiles = [p for p in feed.get("prefiles") or [] if _cid(p.get("cid")) == cid]
    prefiles.sort(key=lambda p: str(p.get("callsign", "")).upper() != callsign)
    if prefiles:
        return prefiles[0], prefiles[0].get("flight_plan"), True
    return None, None, False


# -- ICAO format and the VATSIM prefile link ------------------------------------

def _hhmm(value):
    digits = re.sub(r"\D", "", str(value or ""))
    return digits.zfill(4)[-4:] if digits else None


def icao_level(altitude, rules="I"):
    """VATSIM's altitude field ("35000", "FL350", "A050", "350") as an ICAO
    item 15 level: F350, A050 or VFR."""
    text = str(altitude or "").strip().upper()
    if text.startswith(("F", "A", "S", "M")) and text[1:].isdigit():
        return text[0] + text[1:].zfill(3)[-3:]
    if text.startswith("FL") and text[2:].isdigit():
        return f"F{int(text[2:]):03d}"
    if text.isdigit():
        n = int(text)
        feet = n if n >= 1000 else n * 100
        return f"F{feet // 100:03d}" if feet >= 18000 else f"A{feet // 100:03d}"
    return "VFR" if str(rules).upper().startswith("V") else "F350"


def icao_fpl(callsign, fp):
    """The datafeed plan as ICAO FPL text, or None without departure and
    arrival. VATSIM already stores the aircraft in ICAO item 9/10 form
    ("B738/M-SDE2E3FGHIRWY/LB1") and item 18 in the remarks."""
    dep = str(fp.get("departure") or "").strip().upper()
    arr = str(fp.get("arrival") or "").strip().upper()
    if not dep or not arr:
        return None
    rules = str(fp.get("flight_rules") or "I").strip().upper()[:1] or "I"
    if rules not in "IVYZ":
        rules = "I"
    ftype = "S" if re.match(r"^[A-Z]{3}\d", callsign or "") else "G"
    aircraft = str(fp.get("aircraft") or "").strip().upper()
    if "-" not in aircraft:
        short = (fp.get("aircraft_short") or aircraft.split("/")[0] or "ZZZZ").upper()
        aircraft = f"{short}/M-SDFGRY/S"
    tas = re.sub(r"\D", "", str(fp.get("cruise_tas") or "")) or "0450"
    speed = f"N{int(tas):04d}"
    route = " ".join(str(fp.get("route") or "").upper().split()) or "DCT"
    alternate = str(fp.get("alternate") or "").strip().upper()
    item16 = f"{arr}{_hhmm(fp.get('enroute_time')) or '0000'}" + (f" {alternate}" if alternate else "")
    remarks = " ".join(str(fp.get("remarks") or "").upper().split())
    if not re.search(r"\b[A-Z]{3}/", remarks):
        remarks = f"RMK/{remarks}" if remarks else "RMK/TCAS"
    return (f"(FPL-{callsign.upper()}-{rules}{ftype}\n-{aircraft}\n"
            f"-{dep}{_hhmm(fp.get('deptime')) or '0000'}\n"
            f"-{speed}{icao_level(fp.get('altitude'), rules)} {route}\n"
            f"-{item16}\n-{remarks})")


def prefile_url(fpl_text, fuel_time=None):
    """myVATSIM's flight plan form prefilled with an ICAO plan. The form
    reads the whole plan from `raw`, the way SimBrief and PFPX hand plans
    over."""
    params = {"raw": " ".join(fpl_text.split())}
    if fuel_time:
        params["fuel_time"] = fuel_time
    return f"{VATSIM_PREFILE}?{urlencode(params)}"


def short_fpl(fpl_text):
    """The same plan with item 18 cut to the essentials (PBN, REG, OPR and
    the whole RMK), for when the full one makes a link too long for a
    Discord button."""
    head, _, item18 = fpl_text.rpartition("\n-")
    item18 = item18.rstrip(")")
    before, rmk_sep, rmk = item18.partition("RMK/")
    keep = [p for p in before.split() if p.split("/")[0] in ("PBN", "REG", "OPR")]
    keep.append(f"RMK/{rmk.strip()}" if rmk_sep else "RMK/TCAS")
    return f"{head}\n-{' '.join(keep)})"


def prefile_link(fpl_text, fuel_time=None):
    """(url, trimmed): the prefile link, with item 18 trimmed if the full
    plan doesn't fit a Discord button. The url may still be too long for a
    button when the route itself is very long; callers check."""
    url = prefile_url(fpl_text, fuel_time)
    if len(url) <= DISCORD_URL_MAX:
        return url, False
    return prefile_url(short_fpl(fpl_text), fuel_time), True


def _fpl_items(fpl_text):
    """The ICAO plan's items keyed by number (7, 8, 9, 13, 15, 16, 18)."""
    # One item group per line, as icao_fpl writes it:
    # "(FPL-UAL1-IS", "-B738/M-SDE2/LB1", "-KDEN1530", "-N0450F350 ...",
    # "-KLAX0215 KONT", "-PBN/... RMK/...)". Items 9/10 and 18 may hold
    # dashes of their own, so split on lines, not dashes.
    lines = [line.strip() for line in fpl_text.strip().strip("()").splitlines() if line.strip()]
    if len(lines) < 5 or not lines[0].startswith("FPL-"):
        return {}
    head = lines[0].split("-")
    if len(head) < 3:
        return {}
    items = {7: head[1], 8: head[2]}
    for key, line in zip((9, 13, 15, 16, 18), lines[1:]):
        items[key] = line[1:] if line.startswith("-") else line
    return items


def simbrief_url(fpl_text):
    """SimBrief's dispatch page prefilled from an ICAO plan: airline and
    flight number (or callsign), type, origin, destination, alternate,
    route, cruise level, departure time, time enroute and registration.
    The user picks their own airframe, weights and fuel policy there."""
    items = _fpl_items(fpl_text)
    if not items:
        return None
    callsign = items[7]
    params = {}
    m = re.fullmatch(r"([A-Z]{3})(\d[A-Z0-9]{0,4})", callsign)
    if m:
        params["airline"], params["fltnum"] = m.groups()
    params["callsign"] = callsign
    params["type"] = items[9].split("/")[0]
    m = re.fullmatch(r"([A-Z0-9]{3,4}?)(\d{4})?", items[13])
    if not m:
        return None
    params["orig"] = m.group(1)
    if m.group(2) and m.group(2) != "0000":
        params["deph"], params["depm"] = str(int(m.group(2)[:2])), m.group(2)[2:]
    item16 = items[16].split()
    m = re.fullmatch(r"([A-Z0-9]{3,4}?)(\d{4})?", item16[0]) if item16 else None
    if not m:
        return None
    params["dest"] = m.group(1)
    if m.group(2) and m.group(2) != "0000":
        params["steh"], params["stem"] = str(int(m.group(2)[:2])), m.group(2)[2:]
    if len(item16) > 1:
        params["altn"] = item16[1]
    speed_level, _, route = items[15].partition(" ")
    m = re.search(r"([FA])(\d{3})$", speed_level)
    if m:
        params["fl"] = str(int(m.group(2)) * 100)
    # SimBrief plans its own speed and level changes and runways, so drop
    # "/N0470F380" and "/18" suffixes along with DCT.
    route = " ".join(t.split("/")[0] for t in route.split() if t != "DCT" and t.split("/")[0])
    if route:
        params["route"] = route
    m = re.search(r"\bREG/(\S+)", items.get(18, ""))
    if m:
        params["reg"] = m.group(1)
    return f"{SIMBRIEF_DISPATCH}?{urlencode(params)}"


def plan_buttons(fpl_text, fuel_time=None, row=None):
    """The "File on VATSIM" and "Plan in SimBrief" link buttons for a plan,
    each left out when its link is too long for a Discord button."""
    buttons = []
    url, _ = prefile_link(fpl_text, fuel_time)
    if len(url) <= DISCORD_URL_MAX:
        buttons.append(discord.ui.Button(label="File on VATSIM", emoji="\U0001f4dd", url=url, row=row))
    url = simbrief_url(fpl_text)
    if url and len(url) <= DISCORD_URL_MAX:
        buttons.append(discord.ui.Button(label="SimBrief", emoji="\U0001f4c4", url=url, row=row))
    return buttons


def plan_link_lines(fpl_text, fuel_time=None):
    """Markdown links for whichever of the two links didn't fit a button."""
    lines = []
    url, _ = prefile_link(fpl_text, fuel_time)
    if len(url) > DISCORD_URL_MAX:
        lines.append(f"[File on VATSIM: open the prefilled myVATSIM form]({url})")
    url = simbrief_url(fpl_text)
    if url and len(url) > DISCORD_URL_MAX:
        lines.append(f"[Plan in SimBrief: open the prefilled dispatch page]({url})")
    return lines


def prefile_view(fpl_text, fuel_time=None):
    """A view with the File on VATSIM and SimBrief link buttons, or None if
    neither fits a button."""
    buttons = plan_buttons(fpl_text, fuel_time)
    if not buttons:
        return None
    view = discord.ui.View(timeout=None)
    for button in buttons:
        view.add_item(button)
    return view


def build_plan_embed(client, fp, prefiled=False):
    callsign = client.get("callsign") or "?"
    dep = fp.get("departure") or "?"
    arr = fp.get("arrival") or "?"
    lines = [f"**{dep} → {arr}**" + (f" (alternate {fp['alternate']})" if fp.get("alternate") else "")]
    fpl = icao_fpl(callsign, fp)
    if fpl:
        lines.append("```\n" + _clip(fpl, 3800) + "\n```")
    embed = discord.Embed(title=f"Flight plan: {callsign}", description="\n".join(lines),
                          color=discord.Color.blue())

    aircraft = fp.get("aircraft_short") or fp.get("aircraft_faa") or fp.get("aircraft")
    if aircraft:
        embed.add_field(name="Aircraft", value=aircraft, inline=True)
    rules = flight_rules(fp.get("flight_rules"))
    if rules:
        embed.add_field(name="Rules", value=rules, inline=True)
    cruise = flight_level(fp.get("altitude"))
    tas = str(fp.get("cruise_tas") or "").strip().lstrip("0")
    if cruise or tas:
        value = " at ".join(x for x in (cruise, f"{tas} kt" if tas else "") if x)
        embed.add_field(name="Cruise", value=value, inline=True)

    dep_time = zulu_hhmm(fp.get("deptime"))
    if dep_time:
        embed.add_field(name="Departure time", value=dep_time, inline=True)
    enroute = hhmm_duration(fp.get("enroute_time"))
    if enroute:
        embed.add_field(name="Enroute", value=enroute, inline=True)
    fuel = hhmm_duration(fp.get("fuel_time"))
    if fuel:
        embed.add_field(name="Fuel", value=fuel, inline=True)
    squawk = str(fp.get("assigned_transponder") or "").strip()
    if squawk and squawk != "0000":
        embed.add_field(name="Assigned squawk", value=squawk, inline=True)
    if not fpl:
        route = str(fp.get("route") or "").strip()
        embed.add_field(name="Route", value=f"```{_clip(route, FIELD_LIMIT - 6)}```" if route else "None filed",
                        inline=False)

    footer = "Prefiled; pilot not connected" if prefiled else "VATSIM datafeed"
    if fp.get("revision_id") is not None:
        footer += f" · revision {fp['revision_id']}"
    embed.set_footer(text=footer)
    embed.timestamp = datetime.now(timezone.utc)
    return embed


class FlightPlanButton(discord.ui.DynamicItem[discord.ui.Button],
                       template=r"fp:(?P<cid>\d+):(?P<callsign>[^:]{1,40})"):
    def __init__(self, cid, callsign, row=None):
        self.cid = int(cid)
        self.callsign = str(callsign).upper()
        super().__init__(discord.ui.Button(
            label="Flight plan", emoji="\U0001f4cb", style=discord.ButtonStyle.secondary,
            custom_id=f"fp:{self.cid}:{self.callsign}", row=row))

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(match["cid"], match["callsign"], row=item.row)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            feed = await fetch_vatsim_data()
        except Exception:
            log.exception("datafeed fetch for flight plan failed")
            feed = None
        if not isinstance(feed, dict):
            await interaction.followup.send("Could not reach the VATSIM datafeed right now.",
                                            ephemeral=True)
            return
        client, fp, prefiled = find_plan(feed, self.cid, self.callsign)
        if client is None:
            text = f"{self.callsign} is no longer connected and has no prefiled flight plan."
        elif not fp:
            text = f"{client.get('callsign') or self.callsign} has not filed a flight plan."
        else:
            embed = build_plan_embed(client, fp, prefiled)
            fpl = icao_fpl(client.get("callsign") or self.callsign, fp)
            fuel = _hhmm(fp.get("fuel_time"))
            view = prefile_view(fpl, fuel) if fpl else None
            links = plan_link_lines(fpl, fuel) if fpl else []
            if links:
                embed.add_field(name="Links", value="\n".join(links)[:FIELD_LIMIT], inline=False)
            kwargs = {"view": view} if view is not None else {}
            await interaction.followup.send(embed=embed, ephemeral=True, **kwargs)
            return
        await interaction.followup.send(text, ephemeral=True)


def flight_plan_button(cid, callsign, row=None):
    """A Flight plan button for this pilot, or None without a CID and callsign."""
    cid = _cid(cid)
    callsign = str(callsign or "").strip().upper()
    if cid is None or not callsign or ":" in callsign or len(callsign) > 40:
        return None
    return FlightPlanButton(cid, callsign, row=row)


def register_flight_plan_button(bot):
    """Let buttons on messages sent before a restart keep answering."""
    bot.add_dynamic_items(FlightPlanButton)
