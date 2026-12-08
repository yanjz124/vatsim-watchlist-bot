import logging
import os
import json
import tempfile
import time as _time
import fnmatch as _fnmatch

log = logging.getLogger(__name__)

# Where the JSON state lives. Defaults to <repo>/data, which is right when
# this package sits at the top of the deployment.
#
# It is NOT right when core is vendored a level down -- e.g. consumed as a
# submodule at <deployment>/core, where module-relative resolution silently
# points at <deployment>/core/data and every watchlist reads back empty. Such
# a deployment must set BOT_DATA_DIR to its own data directory.
DATA_DIR = os.environ.get("BOT_DATA_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(__file__)), 'data')


def ensure_data_dir():
    os.makedirs(DATA_DIR, exist_ok=True)


def _quarantine_corrupt(path):
    """Move an unparseable file aside so the next save can't overwrite it.

    load_json() answers {} for a corrupt file, and every caller treats that
    as "nothing stored" -- so the next save_json() would replace the damaged
    file with a near-empty one and whatever was recoverable in it would be
    gone. Renaming it to <name>.corrupt-<timestamp> keeps it for a human.
    """
    stamp = _time.strftime('%Y%m%d-%H%M%S')
    backup = f"{path}.corrupt-{stamp}"
    n = 1
    while os.path.exists(backup):
        n += 1
        backup = f"{path}.corrupt-{stamp}-{n}"
    try:
        os.replace(path, backup)
    except OSError as e:
        log.error("could not back up corrupt %s: %s", path, e)
        return None
    return backup


def load_json(filename):
    path = os.path.join(DATA_DIR, filename)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        backup = _quarantine_corrupt(path)
        log.error("%s is corrupt (%s); moved it to %s and starting from empty. "
                  "Restore it by hand if needed.",
                  filename, e, backup or "(backup failed, left in place)")
        return {}


def save_json(filename, data):
    """Write atomically: a crash or full disk mid-write leaves the previous
    file intact instead of a truncated one.

    Serializes into a temp file in the same directory (so the final rename
    stays on one filesystem), fsyncs it, then os.replace()s it over the
    target, which is atomic on POSIX and Windows.
    """
    ensure_data_dir()
    path = os.path.join(DATA_DIR, filename)
    directory = os.path.dirname(path) or '.'
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix='.tmp', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        # mkstemp creates the file 0600; keep the mode the target had (or a
        # normal 0644 for a new file) so the swap doesn't lock other readers
        # such as the backup job out.
        try:
            mode = os.stat(path).st_mode & 0o777
        except FileNotFoundError:
            mode = 0o644
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


# ===========================================================================
# Guild-scoped storage
# ===========================================================================
#
# The bot is invitable, so every watchlist belongs to exactly one guild. Files
# that hold per-guild state are shaped like:
#
#     {"_schema": 2, "guilds": {"<guild_id>": <whatever that file stores>}}
#
# Files written before the bot became multi-guild are flat -- the payload sits
# at the top level with no guild dimension. Those are invisible to
# guild-scoped reads until migrate_flat_files_to_guild() adopts them, which
# happens once at startup as soon as we can resolve the legacy CHANNEL_ID to
# a guild. See utils/guild_config.bootstrap_from_legacy_channel.

GUILD_SCHEMA = 2

# Every file that carries per-guild state.
GUILD_SCOPED_FILES = (
    'CID_monitor.json',
    'callsign_monitor.json',
    'callsign_mute.json',
    'type_monitor.json',
    'fake_names.json',
    'a1_monitor.json',
    'a9_monitor.json',
    'atis_monitor.json',
    'workload_monitor.json',
    'workload_stats.json',
    'a4_monitor.json',
    'coc_monitor.json',
)


def _is_migrated(doc):
    return (
        isinstance(doc, dict)
        and doc.get('_schema') == GUILD_SCHEMA
        and isinstance(doc.get('guilds'), dict)
    )


def load_guild_json(filename, guild_id, default=None):
    """Read one guild's slice of a guild-scoped file.

    Returns `default` (or an empty dict) when the guild has nothing stored,
    and also when the file is still flat/unmigrated -- in that state no guild
    owns the data yet, so serving it to an arbitrary guild would leak one
    server's watchlist into another.
    """
    if default is None:
        default = {}
    doc = load_json(filename)
    if not _is_migrated(doc):
        return default
    value = doc['guilds'].get(str(guild_id))
    return default if value is None else value


def save_guild_json(filename, guild_id, value):
    """Write one guild's slice, preserving every other guild's."""
    doc = load_json(filename)
    if not _is_migrated(doc):
        doc = {'_schema': GUILD_SCHEMA, 'guilds': {}}
    doc['guilds'][str(guild_id)] = value
    save_json(filename, doc)


def migrate_flat_files_to_guild(guild_id):
    """Adopt any pre-multi-guild flat files into `guild_id`.

    Idempotent: a file already carrying the guild schema is left alone. Any
    file that is still flat and non-empty gets its whole payload moved under
    the given guild. Returns the list of filenames migrated.
    """
    migrated = []
    for filename in GUILD_SCOPED_FILES:
        path = os.path.join(DATA_DIR, filename)
        if not os.path.exists(path):
            continue
        doc = load_json(filename)
        if _is_migrated(doc) or not doc:
            continue
        save_json(filename, {
            '_schema': GUILD_SCHEMA,
            'guilds': {str(guild_id): doc},
        })
        migrated.append(filename)
    if migrated:
        log.info("migrated %d file(s) to guild %s: %s",
                 len(migrated), guild_id, ", ".join(migrated))
    return migrated


def purge_guild(guild_id):
    """Delete every trace of a guild -- used when the bot is removed."""
    gid = str(guild_id)
    purged = []
    for filename in GUILD_SCOPED_FILES:
        doc = load_json(filename)
        if not _is_migrated(doc):
            continue
        if doc['guilds'].pop(gid, None) is not None:
            save_json(filename, doc)
            purged.append(filename)
    return purged


# === CID Monitor ===
def load_cid_monitor(guild_id):
    raw = load_guild_json('CID_monitor.json', guild_id, {})
    if isinstance(raw, dict):
        return {int(k): v for k, v in raw.items()}
    return {}


def save_cid_monitor(guild_id, cid_to_monitor):
    save_guild_json('CID_monitor.json', guild_id, cid_to_monitor)


def add_cid_monitor(guild_id, cid, name):
    cid_to_monitor = load_cid_monitor(guild_id)
    cid_to_monitor[int(cid)] = name
    save_cid_monitor(guild_id, cid_to_monitor)


def remove_cid_monitor(guild_id, cid):
    """Drop a CID from this guild's watchlist. True if it was on it."""
    cid_to_monitor = load_cid_monitor(guild_id)
    if int(cid) not in cid_to_monitor:
        return False
    cid_to_monitor.pop(int(cid), None)
    save_cid_monitor(guild_id, cid_to_monitor)
    return True


# === Aircraft Type Monitor ===
def load_type_monitor(guild_id):
    raw = load_guild_json('type_monitor.json', guild_id, {})
    return raw if isinstance(raw, dict) else {}


def save_type_monitor(guild_id, rule_map):
    save_guild_json('type_monitor.json', guild_id, rule_map)


def add_type_monitor(guild_id, pattern, name):
    rule_map = load_type_monitor(guild_id)
    rule_map[pattern] = name
    save_type_monitor(guild_id, rule_map)


def remove_type_monitor(guild_id, pattern):
    """Drop a type pattern from this guild's watchlist. True if it was on it."""
    rule_map = load_type_monitor(guild_id)
    if pattern in rule_map:
        rule_map.pop(pattern)
        save_type_monitor(guild_id, rule_map)
        return True
    return False


# === Callsign Monitor ===
def load_callsign_monitor(guild_id):
    raw = load_guild_json('callsign_monitor.json', guild_id, {})
    return raw if isinstance(raw, dict) else {}


def save_callsign_monitor(guild_id, callsign_to_monitor):
    save_guild_json('callsign_monitor.json', guild_id, callsign_to_monitor)


def add_callsign_monitor(guild_id, pattern, name=None):
    callsign_to_monitor = load_callsign_monitor(guild_id)
    if not name:
        name = pattern
    callsign_to_monitor[pattern] = name
    save_callsign_monitor(guild_id, callsign_to_monitor)


def remove_callsign_monitor(guild_id, pattern):
    """Drop a callsign rule from this guild's watchlist. True if it was on it."""
    callsign_to_monitor = load_callsign_monitor(guild_id)
    if pattern not in callsign_to_monitor:
        return False
    callsign_to_monitor.pop(pattern, None)
    save_callsign_monitor(guild_id, callsign_to_monitor)
    return True


# === Callsign Mute ===
def _prune_expired_callsign_mutes(mutes):
    now = int(_time.time())
    changed = False
    for pat in list(mutes.keys()):
        exp = mutes[pat]
        if exp is not None and exp <= now:
            mutes.pop(pat, None)
            changed = True
    return changed


def load_callsign_mutes(guild_id):
    """Returns dict of {pattern_upper: expires_at_epoch_or_None}.
    Prunes expired entries on read and persists if any pruned."""
    raw = load_guild_json('callsign_mute.json', guild_id, {}) or {}
    mutes = {}
    for k, v in raw.items():
        mutes[k.upper()] = v if (isinstance(v, int) or v is None) else None
    if _prune_expired_callsign_mutes(mutes):
        save_guild_json('callsign_mute.json', guild_id, mutes)
    return mutes


def save_callsign_mutes(guild_id, mutes):
    save_guild_json('callsign_mute.json', guild_id, mutes)


def add_callsign_mute(guild_id, pattern, hours=24):
    """Add or update a mute. hours<=0 means permanent. Returns (pattern_upper, expires_at)."""
    pattern = pattern.upper()
    mutes = load_callsign_mutes(guild_id)
    if hours is None or hours <= 0:
        expires_at = None
    else:
        expires_at = int(_time.time()) + int(hours * 3600)
    mutes[pattern] = expires_at
    save_callsign_mutes(guild_id, mutes)
    return pattern, expires_at


def remove_callsign_mute(guild_id, pattern):
    pattern = pattern.upper()
    mutes = load_callsign_mutes(guild_id)
    existed = pattern in mutes
    if existed:
        mutes.pop(pattern, None)
        save_callsign_mutes(guild_id, mutes)
    return existed


def is_callsign_muted(guild_id, callsign):
    """True if callsign matches any active (non-expired) mute pattern for this
    guild. Supports * wildcards."""
    if not callsign:
        return False
    callsign = callsign.upper()
    mutes = load_callsign_mutes(guild_id)
    for pat in mutes:
        if _fnmatch.fnmatchcase(callsign, pat):
            return True
    return False


# === Banned Words ===
# Global, not guild-scoped, and nothing in core reads them any more (the
# message filter that consumed these lived in a private extension). Kept as
# public helpers so an existing banned_words.json stays readable.
def load_banned_words():
    return load_json('banned_words.json')


def save_banned_words(banned_words):
    save_json('banned_words.json', banned_words)


def update_banned_words(word, replacement):
    banned_words = load_banned_words()
    banned_words[word] = replacement
    save_banned_words(banned_words)


# === Banned Word Triggers ===
def load_banned_word_triggers():
    return load_json('banned_word_triggers.json')


def save_banned_word_triggers(triggers):
    save_json('banned_word_triggers.json', triggers)


def update_banned_word_triggers(trigger, value):
    triggers = load_banned_word_triggers()
    triggers[trigger] = value
    save_banned_word_triggers(triggers)


# === Fake Names (CoC Monitor) ===
def load_fake_names(guild_id):
    data = load_guild_json('fake_names.json', guild_id, [])
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get('fake_names', [])
    return []


def save_fake_names(guild_id, fake_names):
    save_guild_json('fake_names.json', guild_id, fake_names)


def add_fake_name(guild_id, pattern):
    fake_names = load_fake_names(guild_id)
    if pattern not in fake_names:
        fake_names.append(pattern)
        save_fake_names(guild_id, fake_names)
        return True
    return False


def remove_fake_name(guild_id, pattern):
    fake_names = load_fake_names(guild_id)
    if pattern in fake_names:
        fake_names.remove(pattern)
        save_fake_names(guild_id, fake_names)
        return True
    return False


# === A1 Monitor ===
def load_a1_monitor(guild_id):
    data = load_guild_json('a1_monitor.json', guild_id, [])
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get('keywords', [])
    return []


def save_a1_monitor(guild_id, keywords):
    save_guild_json('a1_monitor.json', guild_id, keywords)


# === A9 Monitor ===
def load_a9_monitor(guild_id):
    data = load_guild_json('a9_monitor.json', guild_id, [])
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get('keywords', [])
    return []


def save_a9_monitor(guild_id, keywords):
    save_guild_json('a9_monitor.json', guild_id, keywords)


# === A4 Monitor mute state (CoC) ===
def load_a4_muted(guild_id):
    data = load_guild_json('a4_monitor.json', guild_id, {})
    return data.get('muted', True) if isinstance(data, dict) else True


def save_a4_muted(guild_id, muted):
    data = load_guild_json('a4_monitor.json', guild_id, {})
    if not isinstance(data, dict):
        data = {}
    data['muted'] = bool(muted)
    save_guild_json('a4_monitor.json', guild_id, data)


# === CoC monitor on/off (!cocmonitor) ===
# Per-guild switch layered on top of the 'coc' feed subscription. Stored as
# {"enabled": bool}; a guild with no entry is enabled.
def load_coc_disabled_guilds():
    """Every guild id that has turned the CoC monitor off."""
    doc = load_json('coc_monitor.json')
    if not _is_migrated(doc):
        return set()
    disabled = set()
    for gid, entry in doc['guilds'].items():
        if isinstance(entry, dict) and entry.get('enabled') is False:
            try:
                disabled.add(int(gid))
            except (TypeError, ValueError):
                continue
    return disabled


def save_coc_enabled(guild_id, enabled):
    data = load_guild_json('coc_monitor.json', guild_id, {})
    if not isinstance(data, dict):
        data = {}
    data['enabled'] = bool(enabled)
    save_guild_json('coc_monitor.json', guild_id, data)


# === ATIS Monitor ===
def load_atis_monitor(guild_id):
    """Load ATIS monitor data: {airport: {last_codes: {}, last_updated: {}}}"""
    data = load_guild_json('atis_monitor.json', guild_id, {})
    return data if isinstance(data, dict) else {}


def save_atis_monitor(guild_id, atis_data):
    save_guild_json('atis_monitor.json', guild_id, atis_data)


def add_atis_monitor(guild_id, airport):
    atis_data = load_atis_monitor(guild_id)
    airport = airport.upper()
    if airport not in atis_data:
        atis_data[airport] = {
            'last_codes': {},   # {type: code}
            'last_updated': {}  # {type: timestamp}
        }
        save_atis_monitor(guild_id, atis_data)
        return True
    return False


def remove_atis_monitor(guild_id, airport):
    atis_data = load_atis_monitor(guild_id)
    airport = airport.upper()
    if airport in atis_data:
        atis_data.pop(airport)
        save_atis_monitor(guild_id, atis_data)
        return True
    return False


def update_atis_state(guild_id, airport, atis_type, code, updated_at):
    atis_data = load_atis_monitor(guild_id)
    airport = airport.upper()
    if airport in atis_data:
        atis_data[airport]['last_codes'][atis_type] = code
        atis_data[airport]['last_updated'][atis_type] = updated_at
        save_atis_monitor(guild_id, atis_data)


# === Workload Monitor ===
def load_workload_monitor(guild_id):
    data = load_guild_json('workload_monitor.json', guild_id, {})
    if not isinstance(data, dict):
        data = {}
    return {
        'enabled': data.get('enabled', False),
        'threshold': data.get('threshold', 15),
    }


def save_workload_monitor(guild_id, enabled, threshold):
    save_guild_json('workload_monitor.json', guild_id, {
        'enabled': enabled,
        'threshold': threshold,
    })


# === Workload Trigger Stats ===
def load_workload_stats(guild_id):
    """Returns dict keyed by 'CALLSIGN|CID' -> stats record."""
    raw = load_guild_json('workload_stats.json', guild_id, {}) or {}
    return raw if isinstance(raw, dict) else {}


def save_workload_stats(guild_id, stats):
    save_guild_json('workload_stats.json', guild_id, stats)


def record_workload_trigger(guild_id, callsign, cid, name, rating, pilot_count):
    """Increment trigger count for a (callsign, cid) pair. Updates peak and
    last-seen metadata. Safe to call with missing fields."""
    if not callsign:
        return
    callsign = str(callsign).upper()
    cid_str = str(cid) if cid is not None else "N/A"
    key = f"{callsign}|{cid_str}"
    now = int(_time.time())

    stats = load_workload_stats(guild_id)
    rec = stats.get(key) or {
        "callsign": callsign,
        "cid": cid_str,
        "triggers": 0,
        "first_trigger": now,
        "peak_count": 0,
    }
    rec["callsign"] = callsign
    rec["cid"] = cid_str
    if name:
        rec["name"] = name
    if rating:
        rec["rating"] = rating
    rec["triggers"] = int(rec.get("triggers", 0)) + 1
    rec["last_trigger"] = now
    try:
        pc = int(pilot_count)
        rec["last_count"] = pc
        if pc > int(rec.get("peak_count", 0)):
            rec["peak_count"] = pc
    except (TypeError, ValueError):
        pass
    stats[key] = rec
    save_workload_stats(guild_id, stats)


def clear_workload_stats(guild_id):
    save_workload_stats(guild_id, {})
