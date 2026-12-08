# utils/connection_kind.py
"""One label for what a VATSIM connection is: Pilot, ATC, Observer,
Supervisor or ATIS.

The datafeed lists observers under "controllers" alongside real ATC, so
anything that only checks which list a client came from calls an observer
"ATC". Use connection_kind() wherever a user-facing message says what
someone is connected as, so every command and alert agrees.
"""

PILOT = "Pilot"
ATC = "ATC"
OBSERVER = "Observer"
SUPERVISOR = "Supervisor"
ATIS = "ATIS"

# Datafeed facility ids (data.vatsim.net v3 "facilities").
FACILITY_OBS = 0

# Emoji per kind, for alerts and compact lines.
KIND_EMOJI = {
    PILOT: "✈️",      # airplane
    ATC: "\U0001f4e1",          # satellite antenna
    OBSERVER: "\U0001f440",     # eyes
    SUPERVISOR: "\U0001f6e1️",  # shield
    ATIS: "\U0001f4fb",         # radio
}


def connection_kind(client, source=None):
    """Classify a datafeed client.

    `source` is "pilot", "controller" or "atis" (the list the client came
    from, often stored on the client as "_source"). Without it, the shape of
    the record decides: pilots carry a flight_plan/altitude, ATIS callsigns
    end in _ATIS.
    """
    client = client or {}
    source = (source or client.get("_source") or "").lower()
    callsign = str(client.get("callsign") or "").upper()

    if source == "atis" or callsign.endswith("_ATIS"):
        return ATIS
    if source == "pilot" or (not source and ("altitude" in client or "flight_plan" in client)):
        return PILOT

    # Controller list from here on: split out supervisors and observers.
    if callsign.endswith("_SUP") or callsign.endswith("_ADM") or callsign.startswith("VATGOV"):
        return SUPERVISOR
    facility = client.get("facility")
    if callsign.endswith("_OBS") or facility == FACILITY_OBS:
        return OBSERVER
    return ATC


def kind_label(client, source=None, emoji=False):
    """connection_kind() with an optional leading emoji."""
    kind = connection_kind(client, source)
    return f"{KIND_EMOJI[kind]} {kind}" if emoji else kind


def is_observer(client, source=None):
    return connection_kind(client, source) == OBSERVER
