# utils/flight_plan.py
"""The "Flight plan" button on VATSIM pilot cards.

Pressing it replies privately (only the presser sees it) with the pilot's
filed plan as the datafeed has it right now: departure, arrival, alternate,
aircraft, rules, cruise altitude and speed, times, route and remarks. A
pilot who has logged off but still has a prefile gets that instead.

The button is a DynamicItem: its custom_id carries the CID and callsign
("fp:<cid>:<callsign>"), so it needs no stored state and keeps working
after a restart once register_flight_plan_button() has run. It also
answers anyone, whatever the view it sits in restricts its own buttons to.
"""

import logging
import re
from datetime import datetime, timezone

import discord

from .lookup import flight_level, flight_rules, hhmm_duration, zulu_hhmm
from .vatsim_datafeed import fetch_vatsim_data

log = logging.getLogger(__name__)

FIELD_LIMIT = 1024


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


def build_plan_embed(client, fp, prefiled=False):
    callsign = client.get("callsign") or "?"
    dep = fp.get("departure") or "?"
    arr = fp.get("arrival") or "?"
    embed = discord.Embed(
        title=f"Flight plan: {callsign}",
        description=f"**{dep} → {arr}**" + (f" (alternate {fp['alternate']})" if fp.get("alternate") else ""),
        color=discord.Color.blue(),
    )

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

    route = str(fp.get("route") or "").strip()
    embed.add_field(name="Route", value=f"```{_clip(route, FIELD_LIMIT - 6)}```" if route else "None filed",
                    inline=False)
    remarks = str(fp.get("remarks") or "").strip()
    if remarks:
        embed.add_field(name="Remarks", value=_clip(remarks), inline=False)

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
            await interaction.followup.send(embed=build_plan_embed(client, fp, prefiled),
                                            ephemeral=True)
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
