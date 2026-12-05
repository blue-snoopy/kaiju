# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 blue-snoopy
"""Kaiju: one-click quality upgrades for Radarr.

Upgrade = switch a movie to your upgrade profile (optionally moving it to another
root folder), search, then babysit the download until the target quality is
imported. Kaiju follows Radarr's own rules (profile cutoff, custom-format scores,
indexer seeders, delay profile) and only adds what Radarr can't do: step in when
Radarr doesn't grab, fail over between usenet and torrents, override the
"DV (w/o HDR fallback)" false positive on remuxes, and tell you when something
needs a look.

All settings live in the UI (stored in sqlite). A few environment variables seed
first-run values; see README.md.
"""
import asyncio
import base64
import collections
import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import socket
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

VERSION = "2.1.0"
DATA = os.environ.get("KAIJU_DATA", "/config")
DB = os.path.join(DATA, "kaiju.db")
_base = os.environ.get("KAIJU_URL_BASE", "").strip("/")
URL_BASE = f"/{_base}" if _base else ""
MASK = "********"
E = os.environ.get

# ---------------------------------------------------------------- settings schema
# type: text | password | int | bool | select | tags | multiselect | mappings
# options: static list, or "radarr:<kind>" filled by /api/settings/options
SETTINGS = [
    # Upgrading
    dict(key="profile_id", section="upgrading", group="Target", label="Quality Profile", type="select", options="radarr:profiles",
         default=int(E("KAIJU_PROFILE_ID", "0")) or None, required=True,
         help="Radarr profile a movie is switched to when you upgrade it."),
    dict(key="target_quality", section="upgrading", group="Target", label="Target Quality", type="select", options="radarr:qualities",
         default="cutoff", help="An upgrade is done once the file on disk is this quality. \"Profile cutoff\" follows the profile's Upgrade Until setting."),
    dict(key="root_folder", section="upgrading", group="Target", label="Root Folder", type="select", options="radarr:rootfolders",
         default="", help="Optionally move upgraded movies to another root folder (e.g. a 4K library). \"Keep current folder\" leaves them where they are."),
    dict(key="move_files", section="upgrading", group="Behaviour", label="Move Existing Files", type="bool", default=True,
         help="When the root folder changes, move the current file right away (otherwise only Radarr's path changes)."),
    dict(key="monitor_movie", section="upgrading", group="Behaviour", label="Monitor Movie", type="bool", default=True,
         help="Make sure the movie is monitored in Radarr, so Radarr keeps looking too."),
    dict(key="search_on_upgrade", section="upgrading", group="Behaviour", label="Search on Upgrade", type="bool", default=True,
         help="Start an automatic search the moment you hit Upgrade."),
    dict(key="adopt_existing", section="upgrading", group="Behaviour", label="Adopt Existing", type="bool", default=True, advanced=True,
         help="On startup, track movies already on the upgrade profile that don't have the target quality yet."),
    dict(key="confirm_bulk_gb", section="upgrading", group="Behaviour", label="Estimated Size per Movie", type="int", default=60,
         min=1, max=300, unit="GB", advanced=True, help="Used for the size estimate when upgrading several movies at once."),

    # Downgrading
    dict(key="down_profile_id", section="downgrading", group="Target", label="Quality Profile", type="select", options="radarr:profiles_optional",
         default=None, help="Radarr profile a movie is switched to when you downgrade it, e.g. a 1080p profile. \"Off\" hides Downgrade everywhere."),
    dict(key="down_target_quality", section="downgrading", group="Target", label="Target Quality", type="select", options="radarr:down_qualities",
         default="cutoff", help="A downgrade is done once the file on disk is this quality. Keep \"Profile cutoff\": with any other choice, Radarr may later upgrade the movie to the cutoff by itself."),
    dict(key="down_root_folder", section="downgrading", group="Target", label="Root Folder", type="select", options="radarr:rootfolders",
         default="", help="Optionally move downgraded movies to another root folder (e.g. back from a 4K library). \"Keep current folder\" leaves them where they are."),
    dict(key="down_move_files", section="downgrading", group="Behaviour", label="Move Existing Files", type="bool", default=True,
         help="When the root folder changes, move the current file right away. The current file always stays playable until its replacement is imported."),
    dict(key="down_est_gb", section="downgrading", group="Behaviour", label="Estimated Size After", type="int", default=15,
         min=1, max=300, unit="GB", advanced=True, help="Used to estimate the space a bulk downgrade frees."),
    dict(key="suggest_min_gb", section="downgrading", group="Suggestions", label="Suggest Files Larger Than", type="int", default=40,
         min=0, max=1000, unit="GB", help="Movies → Filter → Downgrade candidates lists files above the downgrade target and at least this big. 0 turns suggestions off."),
    dict(key="suggest_added_years", section="downgrading", group="Suggestions", label="File Older Than", type="int", default=0,
         min=0, max=50, unit="years", help="Only suggest files imported at least this long ago. 0 = any age. Radarr doesn't know what you've watched, so this is the closest hint it has."),

    # Babysitting
    dict(key="auto_grab", section="babysitting", group="Grabbing", label="Grab When Radarr Doesn't", type="bool", default=True,
         help="If Radarr hasn't grabbed anything after a while, Kaiju searches and grabs the best acceptable release itself (this skips delay profiles)."),
    dict(key="grab_after_min", section="babysitting", group="Grabbing", label="Wait Before Grabbing", type="int", default=10,
         min=1, max=1440, unit="minutes", help="How long to give Radarr before Kaiju steps in."),
    dict(key="retry_every_min", section="babysitting", group="Grabbing", label="Retry Interval", type="int", default=30,
         min=5, max=1440, unit="minutes", help="How often to look again when nothing acceptable was found."),
    dict(key="clear_queue_before_grab", section="babysitting", group="Grabbing", label="Clear Queue Before Grab", type="bool", default=True, advanced=True,
         help="Remove (and blocklist) anything queued for the movie before Kaiju grabs, so Radarr's automatic redownload can't race it."),
    dict(key="failover", section="babysitting", group="Failures", label="Switch Protocol After Failures", type="bool", default=True,
         help="If downloads over one protocol keep failing for a movie (incomplete usenet posts, dead torrents), prefer the other protocol for that movie. Needs both protocols in Radarr, and only affects releases Kaiju grabs itself."),
    dict(key="failover_after", section="babysitting", group="Failures", label="Failures Before Preferring Other", type="int", default=1,
         min=1, max=10, help="Failed downloads on one protocol before Kaiju's own picks prefer the other protocol."),
    dict(key="swap_after", section="babysitting", group="Failures", label="Failures Before Replacing Queue Item", type="int", default=2,
         min=1, max=10, help="If Radarr keeps re-grabbing on the failing protocol, replace its queued download with the other protocol after this many failures."),
    dict(key="auto_import", section="babysitting", group="Importing", label="Push Blocked Imports", type="bool", default=True,
         help="If Radarr blocks an import only because of rejections Kaiju is allowed to override, run a manual import."),
    dict(key="import_after_min", section="babysitting", group="Importing", label="Wait Before Pushing", type="int", default=15,
         min=1, max=1440, unit="minutes"),
    dict(key="stall_after_min", section="babysitting", group="Stalls", label="Stalled After", type="int", default=120,
         min=10, max=10080, unit="minutes", help="No download progress for this long → Needs a look."),

    # Releases
    dict(key="prefer_protocol", section="releases", group="Selection", label="Preferred Protocol", type="select",
         options=[{"value": "radarr", "label": "Same as Radarr (delay profile)"}, {"value": "usenet", "label": "Usenet"},
                  {"value": "torrent", "label": "Torrent"}, {"value": "any", "label": "No preference"}],
         default="radarr", help="Tie-breaker when Kaiju picks a release itself."),
    dict(key="min_seeds", section="releases", group="Selection", label="Minimum Seeders", type="int", default=0, min=0, max=100,
         help="0 = same as Radarr (each indexer's Minimum Seeders). Set a number to be stricter for Kaiju's own picks."),
    dict(key="override_dv", section="releases", group="Overrides", label="Override DV Rejection on Remuxes", type="bool", default=True,
         help="Ignore a \"DV (w/o HDR fallback)\" custom-format rejection when the target is a Remux. UHD Blu-ray remuxes always carry an HDR10 base layer, so that rejection is a false positive there."),
    dict(key="override_cutoff", section="releases", group="Overrides", label="Override Cutoff / Queue Noise", type="bool", default=True, advanced=True,
         help="Ignore \"already meets cutoff\", \"in queue\" and \"existing file\" rejections when Kaiju picks (it is replacing them on purpose)."),
    dict(key="avoid_cf", section="releases", group="Extra Rules", label="Avoid Custom Formats", type="multiselect", options="radarr:customformats",
         default=[], advanced=True, help="Optional. Radarr's custom-format scores already apply; anything listed here is never auto-grabbed by Kaiju, whatever its score."),
    dict(key="preferred_groups", section="releases", group="Extra Rules", label="Preferred Release Groups", type="tags", default=[], advanced=True,
         help="Optional tie-breaker after Radarr's custom-format score. Earlier = preferred."),
    dict(key="max_size_gb", section="releases", group="Extra Rules", label="Maximum Size", type="int", default=0, min=0, max=1000, unit="GB", advanced=True,
         help="0 = Radarr's quality size limits only."),
    dict(key="extra_overrides", section="releases", group="Extra Rules", label="Extra Overridable Rejections", type="tags", default=[], advanced=True,
         help="Regular expressions; a Radarr rejection matching any of these is ignored by Kaiju. Careful."),

    # Connect
    dict(key="ntfy_enabled", section="connect", group="ntfy", label="Enable", type="bool", default=False),
    dict(key="ntfy_url", section="connect", group="ntfy", label="Topic URL", type="text", default="", help="e.g. https://ntfy.sh/my-kaiju or http://ntfy.local/media"),
    dict(key="ntfy_token", section="connect", group="ntfy", label="Access Token", type="password", default="", help="Only needed if your topic requires login."),
    dict(key="discord_enabled", section="connect", group="Discord", label="Enable", type="bool", default=False),
    dict(key="discord_url", section="connect", group="Discord", label="Webhook URL", type="password", default="",
         help="Server Settings → Integrations → Webhooks → Copy Webhook URL."),
    dict(key="webhook_enabled", section="connect", group="Webhook", label="Enable", type="bool", default=False, advanced=True),
    dict(key="webhook_url", section="connect", group="Webhook", label="URL", type="text", default="", advanced=True,
         help="Kaiju POSTs JSON: {event, title, message, movie, url}."),
    dict(key="notify_attention", section="connect", group="Notification Triggers", label="On Needs a Look", type="bool", default=True,
         help="Stalled download, blocked import, nothing acceptable found."),
    dict(key="notify_grab", section="connect", group="Notification Triggers", label="On Kaiju Grab", type="bool", default=False,
         help="When Kaiju grabs a release itself (not Radarr)."),
    dict(key="notify_start", section="connect", group="Notification Triggers", label="On Upgrade Started", type="bool", default=False),
    dict(key="notify_done", section="connect", group="Notification Triggers", label="On Upgrade Done", type="bool", default=True,
         help="Turn off if Radarr's own notifications already announce imports."),

    # General
    dict(key="radarr_url", section="general", group="Radarr", label="URL", type="text", default=E("RADARR_URL", ""), required=True,
         help="e.g. http://radarr:7878 or http://192.168.1.10:7878"),
    dict(key="radarr_key", section="general", group="Radarr", label="API Key", type="password", default=E("RADARR_API_KEY", E("RADARR_KEY", "")), required=True,
         help="Radarr → Settings → General → API Key."),
    dict(key="path_mappings", section="general", group="Folders", label="Folder Mappings", type="mappings", default=[],
         help="Only needed if Kaiju sees Radarr's folders under different paths (like Remote Path Mappings). Kaiju uses this to create movie folders before a move; it works without it."),
    dict(key="auth_method", section="general", group="Security", label="Authentication", type="select",
         options=[{"value": "none", "label": "None (e.g. behind a reverse proxy with its own login)"}, {"value": "basic", "label": "Basic (browser login prompt)"}],
         default="none"),
    dict(key="auth_user", section="general", group="Security", label="Username", type="text", default="kaiju"),
    dict(key="auth_password", section="general", group="Security", label="Password", type="password", default="",
         help="Stored hashed. Required for Basic."),
    dict(key="poll_seconds", section="general", group="Kaiju", label="Check Interval", type="int", default=60,
         min=15, max=900, unit="seconds", help="How often active upgrades are checked."),
    dict(key="history_days", section="general", group="Kaiju", label="Show Finished For", type="int", default=7, min=1, max=365, unit="days",
         help="Finished upgrades stay visible this long (History keeps everything)."),
    dict(key="public_url", section="general", group="Kaiju", label="Public URL", type="text", default=E("KAIJU_PUBLIC_URL", ""), advanced=True,
         help="Where notification taps open, e.g. https://kaiju.example.com"),
]
SCHEMA = {s["key"]: s for s in SETTINGS}
SECRET = {k for k, s in SCHEMA.items() if s["type"] == "password"}
_cfg = {"v": None}


def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


def cfg():
    if _cfg["v"] is None:
        v = {k: s["default"] for k, s in SCHEMA.items()}
        with db() as con:
            for r in con.execute("SELECT key, value FROM settings"):
                if r["key"] in SCHEMA:
                    v[r["key"]] = json.loads(r["value"])
        _cfg["v"] = v
    return _cfg["v"]


def configured():
    c = cfg()
    return bool(c["radarr_url"] and c["radarr_key"] and c["profile_id"])


def hash_pw(pw):
    salt = secrets.token_hex(8)
    return f"pbkdf2${salt}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), 200_000).hex()}"


def check_pw(pw, stored):
    try:
        _, salt, h = stored.split("$")
    except ValueError:
        return False
    return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex(), h)


def validate(key, val):
    s = SCHEMA[key]
    t = s["type"]
    if t == "bool":
        if not isinstance(val, bool):
            raise ValueError("must be on or off")
    elif t == "int":
        try:
            val = int(val)
        except (TypeError, ValueError):
            raise ValueError("must be a whole number")
        if "min" in s and val < s["min"] or "max" in s and val > s["max"]:
            raise ValueError(f"must be between {s.get('min')} and {s.get('max')}")
    elif t in ("tags", "multiselect"):
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError("must be a list")
        val = [x.strip() for x in val if x.strip()]
        if key == "extra_overrides":
            for x in val:
                try:
                    re.compile(x)
                except re.error as e:
                    raise ValueError(f"bad regex {x!r}: {e}")
    elif t == "mappings":
        if not isinstance(val, list):
            raise ValueError("must be a list")
        out = []
        for m in val:
            r, l = str(m.get("radarr", "")).strip().rstrip("/"), str(m.get("local", "")).strip().rstrip("/")
            if not r and not l:
                continue
            if not (r.startswith("/") and l.startswith("/")):
                raise ValueError("both paths must be absolute (start with /)")
            out.append({"radarr": r, "local": l})
        val = out
    elif key == "down_profile_id":
        if val in ("", None, 0, "0"):
            val = None
        else:
            try:
                val = int(val)
            except (TypeError, ValueError):
                raise ValueError("pick a profile")
    elif key == "profile_id":
        try:
            val = int(val)
        except (TypeError, ValueError):
            raise ValueError("pick a profile")
    elif t == "select" and isinstance(s.get("options"), list):
        if val not in [o["value"] for o in s["options"]]:
            raise ValueError("not one of the choices")
    else:
        val = str(val).strip()
        if key in ("radarr_url", "ntfy_url", "public_url", "webhook_url", "discord_url"):
            val = val.rstrip("/")
            if val and not re.match(r"^https?://", val):
                raise ValueError("must start with http:// or https://")
        if key == "root_folder":
            val = val.rstrip("/")
        if key == "auth_password" and val:
            val = hash_pw(val)
    if s.get("required") and val in ("", None):
        raise ValueError("required")
    return val


def save_settings(changes):
    errors, clean = {}, {}
    for k, v in changes.items():
        if k not in SCHEMA:
            errors[k] = "unknown setting"
            continue
        if k in SECRET and v == MASK:
            continue  # untouched secret
        try:
            clean[k] = validate(k, v)
        except ValueError as e:
            errors[k] = str(e)
    merged = {**cfg(), **clean}
    if merged["auth_method"] == "basic" and not merged["auth_password"]:
        errors["auth_password"] = "set a password before turning on Basic authentication"
    if errors:
        raise HTTPException(400, {"errors": errors})
    with db() as con:
        for k, v in clean.items():
            con.execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (k, json.dumps(v)))
    _cfg["v"] = None
    _clients["at"] = 0
    _profiles["at"] = 0
    if clean:
        event("info", "Settings saved: " + ", ".join(SCHEMA[k]["label"] for k in clean))
    return clean


# ---------------------------------------------------------------- derived values
_profiles = {"at": 0, "list": [], "weights": {}}


async def profiles():
    """Quality profiles plus Radarr's global quality ranking (qualitydefinition weight), cached 5 min."""
    if time.time() - _profiles["at"] > 300:
        lst = await rget("/qualityprofile")
        try:
            weights = {q["quality"]["name"]: q.get("weight", 0) for q in await rget("/qualitydefinition")}
        except Exception:
            weights = _profiles["weights"]
        _profiles.update(at=time.time(), list=lst, weights=weights)
    return _profiles["list"]


def profile_qualities(p):
    out = []
    for it in p.get("items", []):
        if not it.get("allowed"):
            continue
        if it.get("quality"):
            out.append(it["quality"]["name"])
        else:
            out.append(it.get("name"))  # quality group
    return out


DIRS = {"up": ("profile_id", "target_quality", "root_folder", "move_files"),
        "down": ("down_profile_id", "down_target_quality", "down_root_folder", "down_move_files")}


def dset(d):
    """Settings for a direction: profile id, target setting, root folder, move files."""
    c = cfg()
    return [c[k] for k in DIRS[d]]


def downgrades_on():
    return bool(cfg()["down_profile_id"])


def _profile(pid):
    return next((p for p in _profiles["list"] if p["id"] == pid), None)


def _cutoff_name(p):
    for it in p.get("items", []):
        if it.get("quality") and it["quality"]["id"] == p["cutoff"]:
            return it["quality"]["name"]
        if not it.get("quality") and it.get("id") == p["cutoff"]:
            return it.get("name")
    return None


async def target_quality(d="up"):
    """Resolve 'cutoff' to the profile's Upgrade Until quality (or quality-group name) for a direction."""
    pid, tq, _, _ = dset(d)
    if not pid:
        return None
    await profiles()
    if tq != "cutoff":
        return tq
    p = _profile(pid)
    return _cutoff_name(p) if p else None


def group_members(name, d="up"):
    """A target may be a quality group: any member quality counts as reaching it."""
    p = _profile(dset(d)[0])
    for it in (p or {}).get("items", []):
        if not it.get("quality") and it.get("name") == name:
            return {q["quality"]["name"] for q in it.get("items", []) if q.get("quality")}
    return {name}


def reached(quality_name, target, d="up"):
    return bool(quality_name and target and quality_name in group_members(target, d))


def quality_rank(name, d="up"):
    """Radarr's global ranking of a quality (or of a quality group: its best member); None if unknown.
    Profile order can't be used: tools like Recyclarr reorder profile items."""
    w = _profiles["weights"]
    if name in w:
        return w[name]
    members = [m for m in group_members(name, d) if m in w]
    return max(w[m] for m in members) if members else None


def above(quality_name, target, d="down"):
    """Is the file better than the target? (what makes a downgrade meaningful)"""
    a, b = quality_rank(quality_name, d), quality_rank(target, d)
    return a is not None and b is not None and a > b


def local_path(radarr_path):
    """Map a Radarr path to the path Kaiju sees (Folder Mappings), or the same path if it exists here."""
    for m in sorted(cfg()["path_mappings"], key=lambda m: -len(m["radarr"])):
        if radarr_path == m["radarr"] or radarr_path.startswith(m["radarr"] + "/"):
            return m["local"] + radarr_path[len(m["radarr"]):]
    return radarr_path if os.path.exists(radarr_path) else None


IMPORT_PUSH_WAIT = 15 * 60  # after pushing an import, give Radarr this long before pushing again
DOWN_OVERRIDES = [r"^Existing file", r"meets cutoff", r"does not allow upgrades", r"not an upgrade", r"Not a Custom Format upgrade",
                  r"in queue", r"already meets cutoff"]


def ok_rejections(target, d="up"):
    c, pats = cfg(), []
    if d == "down":  # Radarr rejects anything worse than the file on disk; that's the point of a downgrade
        pats += DOWN_OVERRIDES
    if c["override_cutoff"]:
        pats += [r"already meets cutoff", r"Existing file on disk", r"in queue"]
    if c["override_dv"] and target and "remux" in target.lower():
        pats.append(r"^Custom Formats DV \(w/o HDR fallback\) have score")
    if c["min_seeds"]:
        pats.append(r"Not enough seeders")  # Kaiju applies its own stricter minimum
    pats += c["extra_overrides"]
    return [re.compile(p, re.I) for p in pats]


# ---------------------------------------------------------------- events (System → Events)
EVENTS = collections.deque(maxlen=500)
STATE = {"started": time.time(), "last_loop": None, "loop_ms": None, "last_error": None}


def event(level, msg, movie=None):
    EVENTS.append({"t": time.time(), "level": level, "msg": msg, "movie": movie})
    print(level.upper(), msg, flush=True)
    if level == "error":
        STATE["last_error"] = {"t": time.time(), "msg": msg}


# ---------------------------------------------------------------- storage
def init_db():
    os.makedirs(DATA, exist_ok=True)
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS jobs(
            movie_id INTEGER PRIMARY KEY, title TEXT, year INTEGER, poster TEXT,
            state TEXT, detail TEXT, progress REAL DEFAULT 0, release TEXT, protocol TEXT,
            started REAL, updated REAL, last_progress REAL, last_progress_at REAL,
            last_pick_at REAL DEFAULT 0, usenet_fails INTEGER DEFAULT 0,
            blocked_since REAL, notified INTEGER DEFAULT 0, finished REAL, log TEXT DEFAULT '[]')""")
        con.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        for old, new in (("torrent_fallback", "failover"), ("usenet_fails_before_switch", "swap_after")):  # v1.1 names
            con.execute("UPDATE OR IGNORE settings SET key=? WHERE key=?", (new, old))
            con.execute("DELETE FROM settings WHERE key=?", (old,))
        have = [r[1] for r in con.execute("PRAGMA table_info(jobs)")]
        for col, decl in (("fails", "TEXT DEFAULT '{}'"), ("direction", "TEXT DEFAULT 'up'"), ("size_before", "INTEGER"),
                          ("size_after", "INTEGER"), ("quality_before", "TEXT"), ("import_pushed_at", "REAL")):
            if col not in have:
                con.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")


def job_get(mid):
    with db() as con:
        r = con.execute("SELECT * FROM jobs WHERE movie_id=?", (mid,)).fetchone()
    return dict(r) if r else None


def job_set(mid, **kw):
    kw["updated"] = time.time()
    cols = ", ".join(f"{k}=?" for k in kw)
    with db() as con:
        con.execute(f"UPDATE jobs SET {cols} WHERE movie_id=?", (*kw.values(), mid))


def job_log(mid, msg, level="info"):
    j = job_get(mid)
    log = json.loads(j["log"] or "[]") if j else []
    log.append([time.time(), msg])
    job_set(mid, log=json.dumps(log[-40:]))
    event(level, msg, j["title"] if j else None)


# ---------------------------------------------------------------- radarr
client: httpx.AsyncClient = None  # set in lifespan


def rhead(key=None):
    return {"X-Api-Key": key or cfg()["radarr_key"]}


async def rget(path, timeout=30, **params):
    if not cfg()["radarr_url"]:
        raise HTTPException(503, "Radarr isn't set up yet")
    r = await client.get(f"{cfg()['radarr_url']}/api/v3{path}", params=params, timeout=timeout, headers=rhead())
    r.raise_for_status()
    return r.json()


async def rsend(method, path, body=None, timeout=60, **params):
    r = await client.request(method, f"{cfg()['radarr_url']}/api/v3{path}", json=body, params=params,
                             timeout=timeout, headers=rhead())
    if r.status_code >= 400:
        raise HTTPException(502, f"Radarr {method} {path}: {r.status_code} {r.text[:300]}")
    return r.json() if r.content else None


async def command(name, **body):
    return await rsend("POST", "/command", {"name": name, **body})


_clients = {"at": 0, "map": {}, "delay": None, "protocols": []}


async def radarr_meta():
    """Download client name → protocol, enabled protocols, and the default delay profile's preference (cached 10 min)."""
    if time.time() - _clients["at"] > 600:
        cl = await rget("/downloadclient")
        _clients["map"] = {d["name"]: d["protocol"] for d in cl}
        _clients["map"].update({d["implementation"]: d["protocol"] for d in cl})
        dp = await rget("/delayprofile")
        default = next((d for d in dp if not d.get("tags")), dp[0] if dp else {})
        _clients["delay"] = default.get("preferredProtocol", "usenet")
        _clients["protocols"] = sorted({d["protocol"] for d in cl if d.get("enable")})
        _clients["at"] = time.time()
    return _clients


def preferred_protocol():
    p = cfg()["prefer_protocol"]
    return (_clients["delay"] or "any") if p == "radarr" else p


def other(proto):
    return {"usenet": "torrent", "torrent": "usenet"}.get(proto)


def file_quality(m):
    f = m.get("movieFile") or {}
    return ((f.get("quality") or {}).get("quality") or {}).get("name")


def poster(m):
    for i in m.get("images", []):
        if i.get("coverType") == "poster":
            return i.get("remoteUrl") or ""
    return ""


def jobs_map():
    with db() as con:
        return {r["movie_id"]: dict(r) for r in con.execute("SELECT movie_id,state,progress,direction FROM jobs")}


def summary(m, targets, jm=None):
    c = cfg()
    f = m.get("movieFile") or {}
    j = (jm if jm is not None else jobs_map()).get(m["id"]) or {}
    root, down_root = c["root_folder"], c["down_root_folder"]
    fq, size = file_quality(m), f.get("size", 0)
    up_t, down_t = targets.get("up"), targets.get("down")
    down_above = bool(down_t and fq and above(fq, down_t))
    candidate = False
    if down_above and c["suggest_min_gb"] and size >= c["suggest_min_gb"] * 1e9:
        yrs = c["suggest_added_years"]
        imported = f.get("dateAdded") or m.get("added")
        candidate = not yrs or bool(imported and time.time() - _ts(imported) >= yrs * 365.25 * 86400)
    return {
        "id": m["id"], "title": m["title"], "year": m.get("year"), "poster": poster(m),
        "quality": fq, "size": size, "path": m.get("path"),
        "in_target_root": (not root) or (m.get("path") or "").startswith(root + "/"),
        "in_down_root": (not down_root) or (m.get("path") or "").startswith(down_root + "/"),
        "profile": m.get("qualityProfileId"), "is_target": reached(fq, up_t),
        "is_down_target": bool(down_t) and reached(fq, down_t, "down"), "down_above": down_above, "down_candidate": bool(candidate),
        "job": j.get("state"), "job_progress": j.get("progress", 0), "job_direction": j.get("direction"),
        "added": m.get("added"), "studio": m.get("studio"), "runtime": m.get("runtime"),
        "overview": m.get("overview", ""), "genres": m.get("genres", []),
        "rating": ((m.get("ratings") or {}).get("imdb") or {}).get("value"),
        "fanart": next((i.get("remoteUrl") for i in m.get("images", []) if i.get("coverType") == "fanart"), ""),
    }


async def all_targets():
    out = {"up": await target_quality("up")}
    if downgrades_on():
        out["down"] = await target_quality("down")
    return out


# ---------------------------------------------------------------- notifications
async def notify(event_name, title, msg, trigger, movie=None, tags="t-rex", only=None, overrides=None):
    """Send to every enabled provider (or just `only`). Returns {provider: error-or-None}."""
    c = {**cfg(), **(overrides or {})}
    if trigger and not c.get(trigger):
        return {}
    results = {}
    targets = [p for p in ("ntfy", "discord", "webhook") if (only == p) or (not only and c[f"{p}_enabled"])]
    for p in targets:
        try:
            if p == "ntfy":
                if not c["ntfy_url"]:
                    raise RuntimeError("no topic URL")
                h = {"Title": title, "Tags": tags}
                if c["public_url"]:
                    h["Click"] = c["public_url"]
                if c["ntfy_token"]:
                    h["Authorization"] = f"Bearer {c['ntfy_token']}"
                r = await client.post(c["ntfy_url"], content=msg.encode(), headers=h, timeout=15)
            elif p == "discord":
                if not c["discord_url"]:
                    raise RuntimeError("no webhook URL")
                r = await client.post(c["discord_url"], timeout=15, json={"username": "Kaiju", "embeds": [{
                    "title": title, "description": msg, "color": 0x5AD18A, **({"url": c["public_url"]} if c["public_url"] else {})}]})
            else:
                if not c["webhook_url"]:
                    raise RuntimeError("no URL")
                r = await client.post(c["webhook_url"], timeout=15, json={
                    "event": event_name, "title": title, "message": msg, "movie": movie, "url": c["public_url"] or None})
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code} {r.text[:120]}")
            results[p] = None
        except Exception as e:  # never let a notification break the loop
            event("warn", f"{p} notification failed: {e}")
            results[p] = str(e)
    return results


# ---------------------------------------------------------------- upgrade
async def start_job(mid, d="up"):
    if not configured():
        raise HTTPException(409, "Finish setup first (Radarr connection and upgrade profile).")
    if d == "down" and not downgrades_on():
        raise HTTPException(409, "Downgrades are off. Pick a profile under Settings → Downgrading.")
    c = cfg()
    pid, _, root, move = dset(d)
    target = await target_quality(d)
    if not target:
        raise HTTPException(409, "Couldn't work out the target quality from the Radarr profile.")
    m = await rget(f"/movie/{mid}")
    fq, size = file_quality(m), (m.get("movieFile") or {}).get("size")
    if reached(fq, target, d):
        raise HTTPException(409, f"{m['title']} is already {target}.")
    if d == "down":
        if not fq:
            raise HTTPException(409, f"{m['title']} has no file to downgrade.")
        if not above(fq, target):
            raise HTTPException(409, f"{m['title']} ({fq}) isn't above {target}, so there's nothing to downgrade.")
    moved = False
    if root:
        folder = os.path.basename((m.get("path") or "").rstrip("/")) or f"{m['title']} ({m.get('year')})"
        new_path = f"{root}/{folder}"
        if m["path"].rstrip("/") != new_path:
            local = local_path(root)
            if local:
                try:
                    os.makedirs(f"{local}/{folder}", exist_ok=True)  # Radarr's UI refuses a missing folder
                except OSError as e:
                    event("warn", f"Couldn't create {local}/{folder}: {e} (Radarr will try)")
            m["path"] = new_path
            moved = True
    m["qualityProfileId"] = pid
    if c["monitor_movie"]:
        m["monitored"] = True
    await rsend("PUT", f"/movie/{mid}", m, moveFiles="true" if moved and move else "false")
    now = time.time()
    detail = "Searching indexers…" if d == "up" else f"Kaiju is looking for a {target} release…"
    with db() as con:
        con.execute("""INSERT INTO jobs(movie_id,title,year,poster,state,detail,started,updated,last_progress_at,direction,size_before,quality_before)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(movie_id) DO UPDATE SET
                       state=excluded.state, detail=excluded.detail, started=excluded.started,
                       updated=excluded.updated, last_progress_at=excluded.last_progress_at, direction=excluded.direction,
                       size_before=excluded.size_before, quality_before=excluded.quality_before, size_after=NULL, import_pushed_at=NULL,
                       finished=NULL, notified=0, usenet_fails=0, fails='{}', last_pick_at=0, blocked_since=NULL, progress=0""",
                    (mid, m["title"], m.get("year"), poster(m), "searching", detail, now, now, now, d, size, fq))
    word = "Upgrade" if d == "up" else "Downgrade"
    job_log(mid, f"{word} started: {fq or 'no file'} → {target}{', moving to ' + root if moved else ''}")
    if d == "up" and c["search_on_upgrade"]:
        await command("MoviesSearch", movieIds=[mid])
    if d == "down":  # Radarr usually won't grab a downgrade (the file on disk already beats the cutoff): Kaiju picks now
        asyncio.create_task(check_now(mid))
    await notify("start", f"Kaiju: {word.lower()[:-1]}ing {m['title']}", f"Looking for {target}.", "notify_start", movie=m["title"])
    return job_get(mid)


async def check_now(mid):
    try:
        j = job_get(mid)
        await check(j, await target_quality(j.get("direction") or "up"))
    except Exception as e:
        event("error", f"Check failed: {(str(e) or type(e).__name__)[:200]}")


def pick_ok(rel, target, want=None, pats=None, d="up"):
    c = cfg()
    pats = pats if pats is not None else ok_rejections(target, d)
    if not reached(rel["quality"]["quality"]["name"], target, d):
        return False
    if not all(any(p.search(j) for p in pats) for j in rel.get("rejections", [])):
        return False
    if {x["name"] for x in rel.get("customFormats", [])} & set(c["avoid_cf"]):
        return False
    if c["min_seeds"] and rel["protocol"] == "torrent" and (rel.get("seeders") or 0) < c["min_seeds"]:
        return False
    if c["max_size_gb"] and rel["size"] > c["max_size_gb"] * 1e9:
        return False
    if want and rel["protocol"] != want:
        return False
    return True


def rank(rel):
    c = cfg()
    groups = [g.lower() for g in c["preferred_groups"]]
    t = rel["title"].lower()
    group = next((i for i, g in enumerate(groups) if g in t), len(groups))
    pref = preferred_protocol()
    proto = 0 if pref == "any" else int(rel["protocol"] == pref)
    return (not rel.get("rejected"), rel.get("customFormatScore", 0), -group, proto,
            rel.get("seeders") or 0 if rel["protocol"] == "torrent" else 50, rel["size"])


async def candidate_releases(mid, target, want=None, d="up"):
    """Acceptable releases, best first. want = protocol to prefer (failover); falls back to any protocol."""
    await radarr_meta()
    rels = await rget("/release", timeout=240, movieId=mid)
    pats = ok_rejections(target, d)
    good = sorted((r for r in rels if pick_ok(r, target, want, pats, d)), key=rank, reverse=True)
    if want and not good:
        good = sorted((r for r in rels if pick_ok(r, target, None, pats, d)), key=rank, reverse=True)
    return rels, good


async def grab(mid, rel, why):
    if cfg()["clear_queue_before_grab"]:
        q = await rget("/queue", movieIds=mid)
        for item in q.get("records", []):
            await rsend("DELETE", f"/queue/{item['id']}", removeFromClient="true",
                        blocklist="true", skipRedownload="true")
    await rsend("POST", "/release", {"guid": rel["guid"], "indexerId": rel["indexerId"]}, timeout=120)
    job_set(mid, state="downloading", release=rel["title"], protocol=rel["protocol"], import_pushed_at=None,
            detail=f"Kaiju grabbed it ({why})", last_pick_at=time.time(), last_progress_at=time.time())
    job_log(mid, f"Grabbed {rel['protocol']}: {rel['title']} ({why})")
    j = job_get(mid)
    await notify("grab", f"Kaiju grabbed {j['title'] if j else 'a release'}", f"{rel['title']} ({why})", "notify_grab",
                 movie=j and j["title"])


async def try_manual_import(mid, item, target, d="up"):
    files = await rget("/manualimport", downloadId=item["downloadId"], movieId=mid, filterExistingFiles="false")
    files = [f for f in files if f.get("path", "").lower().endswith((".mkv", ".mp4", ".m2ts", ".avi"))]
    if not files:
        return "no video file found in the download"
    f = max(files, key=lambda x: x.get("size", 0))
    pats = ok_rejections(target, d)
    dv_ok = cfg()["override_dv"] and target and "remux" in target.lower()
    bad = [r.get("reason", str(r)) for r in f.get("rejections", [])
           if not any(p.search(r.get("reason", "")) for p in pats)
           and not (dv_ok and "DV (w/o HDR fallback)" in r.get("reason", ""))]
    if bad:
        return "; ".join(bad)
    job_set(mid, import_pushed_at=time.time())
    await command("ManualImport", importMode="auto", files=[{
        "path": f["path"], "movieId": mid, "quality": f["quality"], "languages": f.get("languages", []),
        "releaseGroup": f.get("releaseGroup", ""), "downloadId": item["downloadId"], "indexerFlags": 0}])
    job_log(mid, f"Manual import pushed past: {', '.join(m for s in item.get('statusMessages', []) for m in s['messages'])[:200]}")
    return None


async def attention(j, msg):
    job_set(j["movie_id"], state="attention", detail=msg)
    if not j.get("notified"):
        job_set(j["movie_id"], notified=1)
        job_log(j["movie_id"], f"Needs a look: {msg}", level="warn")
        await notify("attention", f"Kaiju: {j['title']} needs a look", msg, "notify_attention", movie=j["title"], tags="warning,t-rex")


async def check(j, target):
    c = cfg()
    mid, now = j["movie_id"], time.time()
    d = j.get("direction") or "up"
    down = d == "down"
    m = await rget(f"/movie/{mid}")
    if reached(file_quality(m), target, d):
        size = (m.get("movieFile") or {}).get("size") or 0
        freed = (j.get("size_before") or 0) - size if down and j.get("size_before") else None
        extra = f", freed {freed / 1e9:.1f} GB" if freed and freed > 0 else ""
        job_set(mid, state="done", detail=f"{file_quality(m)} imported{extra}", progress=1, finished=now, size_after=size)
        job_log(mid, f"Done: {file_quality(m)} imported{extra}")
        await notify("done", f"Kaiju: {j['title']} {'downgraded' if down else 'upgraded'}", f"{file_quality(m)} imported{extra}.", "notify_done",
                     movie=j["title"], tags="white_check_mark,t-rex")
        return
    if m.get("qualityProfileId") != dset(d)[0]:
        job_set(mid, state="cancelled", detail="Profile changed outside Kaiju", finished=now)
        job_log(mid, "Stopped: profile changed outside Kaiju")
        return

    meta = await radarr_meta()
    hist = await rget("/history/movie", movieId=mid)
    fails, last_msg = {}, {}
    for h in sorted(hist, key=lambda h: h["date"]):
        if h["eventType"] == "downloadFailed" and _ts(h["date"]) >= j["started"]:
            d = h.get("data") or {}
            proto = meta["map"].get(d.get("downloadClientName")) or meta["map"].get(d.get("downloadClient")) or "unknown"
            fails[proto] = fails.get(proto, 0) + 1
            last_msg[proto] = d.get("message", "")
    old = json.loads(j.get("fails") or "{}")
    for proto, n in fails.items():
        if n > old.get(proto, 0):
            job_log(mid, f"{proto.capitalize()} download failed (#{n}): {last_msg[proto][:120] or 'no reason given'}", level="warn")
    if fails != old:
        job_set(mid, fails=json.dumps(fails))
    want = None
    if c["failover"] and len(meta.get("protocols", [])) > 1:
        bad = [p for p, n in fails.items() if n >= c["failover_after"] and other(p)]
        if len(bad) == 1:
            want = other(bad[0])
    retry_s = c["retry_every_min"] * 60

    q = (await rget("/queue", movieIds=mid)).get("records", [])
    if q:
        item = q[0]
        size = item.get("size") or 0
        prog = (size - item.get("sizeleft", size)) / size if size else 0
        st = item.get("trackedDownloadState", "")
        upd = dict(release=item["title"], protocol=item["protocol"], progress=prog)
        if prog > (j.get("last_progress") or 0) + 0.001:
            upd.update(last_progress=prog, last_progress_at=now)
        msgs = "; ".join(x for s in item.get("statusMessages", []) for x in s.get("messages", []))
        if st in ("importBlocked", "importPending") or item.get("trackedDownloadStatus") == "warning" and prog >= 0.999:
            since = j.get("blocked_since") or now
            pushed = j.get("import_pushed_at")
            if pushed and now - pushed < IMPORT_PUSH_WAIT:  # a big file (or a cross-disk recycle) takes minutes: don't push twice
                job_set(mid, state="importing", detail="Kaiju pushed the import; Radarr is importing the file…", blocked_since=since, **upd)
                return
            job_set(mid, state="importing", detail=f"Import waiting: {msgs or st}", blocked_since=since, **upd)
            if down or now - since > c["import_after_min"] * 60:  # a downgrade is always blocked ("not an upgrade"): push now
                if c["auto_import"] or down:
                    err = await try_manual_import(mid, item, target, d)
                    if err:
                        await attention(j, f"Import blocked: {err}")
                else:
                    await attention(j, f"Import blocked: {msgs or st}")
            return
        if st == "importing":
            job_set(mid, state="importing", detail="Copying into the library…", blocked_since=None, **upd)
            return
        if prog >= 0.999:  # Radarr still says "downloading" while the client verifies/repairs/unpacks
            client_name = item.get("downloadClient") or "download client"
            what = "verifying, repairing or unpacking" if item["protocol"] == "usenet" else "finishing up"
            job_set(mid, state="downloading", detail=f"Downloaded · {client_name} is {what}…", blocked_since=None, **upd)
            if now - (j.get("last_progress_at") or now) > c["stall_after_min"] * 60:
                await attention(j, f"Finished downloading but stuck in post-processing for {c['stall_after_min']} min")
            return
        n_fail = fails.get(item["protocol"], 0)
        if (want and item["protocol"] != want and n_fail >= c["swap_after"] and (c["auto_grab"] or down)
                and now - (j["last_pick_at"] or 0) > retry_s):
            job_set(mid, **upd)
            rels, good = await candidate_releases(mid, target, want, d)
            if good and good[0]["protocol"] == want:
                await grab(mid, good[0], f"{item['protocol']} failed {n_fail}×, switching to {want}")
                return
        eta = item.get("timeleft") or ""
        job_set(mid, state="downloading", blocked_since=None,
                detail=f"{item['protocol']} · {prog:.0%}{' · ' + eta if eta else ''}" + (f" · {msgs}" if msgs else ""), **upd)
        if now - (j.get("last_progress_at") or now) > c["stall_after_min"] * 60:
            await attention(j, f"Download stalled at {prog:.0%} for {c['stall_after_min']} min")
        return

    since = max(j["started"], j["last_pick_at"] or 0)
    if not down:  # downgrades: Radarr won't grab, so Kaiju always picks, straight away
        if not c["auto_grab"]:
            job_set(mid, state="searching", detail="Waiting for Radarr to grab a release")
            return
        if now - since < c["grab_after_min"] * 60:
            job_set(mid, state="searching", detail="Waiting for Radarr to grab a release…")
            return
    if j["last_pick_at"] and now - j["last_pick_at"] < retry_s:
        return
    job_set(mid, state="searching", detail="Kaiju is checking releases itself…", last_pick_at=now)
    rels, good = await candidate_releases(mid, target, want, d)
    if good:
        why = "downgrade" if down else "Radarr hadn't grabbed anything"
        await grab(mid, good[0], why + (f" ({want} preferred after failures)" if want else ""))
    else:
        n = sum(1 for r in rels if reached(r["quality"]["quality"]["name"], target, d))
        await attention(j, f"No usable {target} release ({n} found, all rejected). Retrying every {c['retry_every_min']} min.")


def _ts(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


async def monitor():
    while True:
        t0 = time.time()
        if configured():
            try:
                targets = await all_targets()
            except Exception as e:
                targets = {}
                event("error", f"Couldn't read the quality profiles from Radarr: {e}")
            if targets.get("up"):
                with db() as con:
                    jobs = [dict(r) for r in con.execute("SELECT * FROM jobs WHERE state NOT IN ('done','cancelled')")]
                for j in jobs:
                    target = targets.get(j.get("direction") or "up")
                    if not target:
                        job_set(j["movie_id"], detail="Downgrades are off (Settings → Downgrading); not checking")
                        continue
                    try:
                        await check(j, target)
                    except Exception as e:
                        msg = str(e) or type(e).__name__  # e.g. httpx.ReadTimeout has no message
                        event("error", f"Check failed for {j['title']}: {msg[:200]}", j["title"])
                        job_set(j["movie_id"], detail=f"Couldn't reach Radarr: {msg[:120]}")
            STATE.update(last_loop=time.time(), loop_ms=int((time.time() - t0) * 1000))
        await asyncio.sleep(cfg()["poll_seconds"])


async def adopt():
    """Track movies already on the upgrade profile without the target quality."""
    c = cfg()
    if not (configured() and c["adopt_existing"]):
        return
    target = await target_quality()
    movies = await rget("/movie", timeout=120)
    now, n = time.time(), 0
    with db() as con:
        for m in movies:
            if m.get("qualityProfileId") == c["profile_id"] and m.get("monitored") and not reached(file_quality(m), target, "up"):
                n += con.execute("""INSERT OR IGNORE INTO jobs(movie_id,title,year,poster,state,detail,started,updated,last_progress_at)
                                    VALUES(?,?,?,?,'searching','Adopted from Radarr',?,?,?)""",
                                 (m["id"], m["title"], m.get("year"), poster(m), now, now, now)).rowcount
    if n:
        event("info", f"Adopted {n} movie(s) already on the upgrade profile")


# ---------------------------------------------------------------- web
_movies = {"at": 0, "list": []}


async def movies():
    if time.time() - _movies["at"] > 300:
        _movies.update(at=time.time(), list=await rget("/movie", timeout=120))
    return _movies["list"]


@asynccontextmanager
async def lifespan(_app):
    global client
    init_db()
    client = httpx.AsyncClient()
    event("info", f"Kaiju {VERSION} started" + ("" if configured() else " (not set up yet: open the web UI)"))
    try:
        await adopt()
    except Exception as e:
        event("error", f"Adopt failed: {e}")
    task = asyncio.create_task(monitor())
    yield
    task.cancel()
    await client.aclose()


app = FastAPI(lifespan=lifespan, title="Kaiju", docs_url=None, redoc_url=None)
HERE = os.path.dirname(os.path.abspath(__file__))
PUBLIC = {"/healthz", "/static/logo.svg"}


@app.middleware("http")
async def auth_mw(request: Request, call_next):
    c = cfg()
    path = request.url.path[len(URL_BASE):] if URL_BASE and request.url.path.startswith(URL_BASE) else request.url.path
    if c["auth_method"] == "basic" and c["auth_password"] and path not in PUBLIC:
        ok = False
        h = request.headers.get("authorization", "")
        if h.lower().startswith("basic "):
            try:
                user, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                ok = hmac.compare_digest(user, c["auth_user"]) and check_pw(pw, c["auth_password"])
            except Exception:
                ok = False
        if not ok:
            return Response("Login required", status_code=401, headers={"WWW-Authenticate": 'Basic realm="Kaiju"'})
    return await call_next(request)


@app.exception_handler(HTTPException)
async def http_err(request, exc):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")


@app.get("/")
async def index():
    return FileResponse(os.path.join(HERE, "static", "index.html"))


@app.get("/api/state")
async def ui_state():
    """What the UI needs on load: setup status and the resolved target."""
    out = {"configured": configured(), "version": VERSION, "target": None, "down_target": None, "downgrades": downgrades_on()}
    if configured():
        try:
            out["target"] = await target_quality()
            out["down_target"] = await target_quality("down")
        except Exception as e:
            out["error"] = str(e)
    return out


@app.get("/api/search")
async def search(q: str):
    words = q.lower().split()
    if not words:
        return []
    targets = await all_targets()
    hits = [m for m in await movies() if all(w in f"{m['title']} {m.get('year')}".lower() for w in words)]
    hits.sort(key=lambda m: (m.get("year") or 0))
    jm = jobs_map()
    return [summary(m, targets, jm) for m in hits[:40]]


@app.get("/api/movies")
async def all_movies():
    targets = await all_targets()
    jm = jobs_map()
    out = [summary(m, targets, jm) for m in await movies()]
    out.sort(key=lambda m: (m.get("title") or "").lower().removeprefix("the "))
    return out


# ---- settings
def display_values(c):
    return {k: (MASK if k in SECRET and c[k] else c[k]) for k in SCHEMA}


@app.get("/api/settings")
async def get_settings():
    c = cfg()
    try:
        meta = await radarr_meta() if c["radarr_url"] and c["radarr_key"] else _clients
    except Exception:
        meta = _clients
    schema = json.loads(json.dumps(SETTINGS))
    for s_ in schema:
        if s_["key"] == "prefer_protocol" and meta.get("delay"):
            s_["options"][0]["label"] = f"Same as Radarr (currently {meta['delay'].capitalize()})"
        if s_["key"] == "failover" and meta.get("protocols") and len(meta["protocols"]) < 2:
            s_["help"] += " Radarr currently has only one protocol enabled, so this does nothing."
    return {"radarr_protocols": meta.get("protocols", []), "radarr_preferred": meta.get("delay"),
            "schema": schema, "values": display_values(c),
            "defaults": {k: (MASK if k in SECRET and s["default"] else s["default"]) for k, s in SCHEMA.items()}}


@app.put("/api/settings")
async def put_settings(body: dict):
    saved = save_settings(body)
    return {"saved": list(saved), **(await get_settings())}


@app.get("/api/settings/options")
async def settings_options():
    out = {}
    try:
        ps = await profiles()
        out["profiles"] = [{"value": p["id"], "label": p["name"]} for p in ps]
        out["profiles_optional"] = [{"value": "", "label": "Off: no downgrades"}] + out["profiles"]
        c = cfg()
        for kind, key in (("qualities", "profile_id"), ("down_qualities", "down_profile_id")):
            p = next((p for p in ps if p["id"] == c[key]), None)
            cutoff = _cutoff_name(p) if p else None
            out[kind] = [{"value": "cutoff", "label": f"Profile cutoff{f' (currently {cutoff})' if cutoff else ''}"}] + \
                        [{"value": q, "label": q} for q in reversed(profile_qualities(p) if p else [])]
        roots = await rget("/rootfolder")
        out["rootfolders"] = [{"value": "", "label": "Keep current folder"}] + [
            {"value": r["path"].rstrip("/"), "label": f"{r['path']}  ({r.get('freeSpace', 0) / 1e12:.1f} TB free)"} for r in roots]
        out["customformats"] = [{"value": f["name"], "label": f["name"]} for f in sorted(await rget("/customformat"), key=lambda f: f["name"].lower())]
    except Exception as e:
        out["error"] = f"Couldn't load choices from Radarr: {e}"
    return out


@app.post("/api/settings/test/radarr")
async def test_radarr(body: dict):
    url = (body.get("radarr_url") or cfg()["radarr_url"] or "").rstrip("/")
    key = body.get("radarr_key")
    key = cfg()["radarr_key"] if not key or key == MASK else key
    if not url or not key:
        return {"ok": False, "msg": "Enter the URL and API key first."}
    try:
        r = await client.get(f"{url}/api/v3/system/status", headers=rhead(key), timeout=10)
        if r.status_code == 401:
            return {"ok": False, "msg": "Radarr rejected the API key (401)."}
        r.raise_for_status()
        s = r.json()
        if s.get("appName", "Radarr") != "Radarr":
            return {"ok": False, "msg": f"That's {s.get('appName')}, not Radarr."}
        return {"ok": True, "msg": f"Connected to {s.get('instanceName', 'Radarr')} {s.get('version')}"}
    except Exception as e:
        return {"ok": False, "msg": f"Couldn't connect: {e}"}


@app.post("/api/settings/test/{provider}")
async def test_notify(provider: str, body: dict):
    if provider not in ("ntfy", "discord", "webhook"):
        raise HTTPException(404, "Unknown provider")
    over = {k: v for k, v in body.items() if k in SCHEMA and v != MASK}
    res = await notify("test", "Kaiju test", "If you can read this, Kaiju notifications work. 🦖", None, only=provider, overrides=over)
    err = res.get(provider)
    return {"ok": not err, "msg": err or "Test notification sent."}


@app.get("/api/settings/export")
async def export_settings():
    c = cfg()
    return JSONResponse({k: v for k, v in c.items() if k not in SECRET},
                        headers={"Content-Disposition": f"attachment; filename=kaiju-settings-{datetime.now():%Y-%m-%d}.json"})


@app.post("/api/settings/import")
async def import_settings(body: dict):
    saved = save_settings({k: v for k, v in body.items() if k in SCHEMA and k not in SECRET})
    return {"saved": list(saved)}


# ---- system
@app.get("/api/system/status")
async def system_status():
    c = cfg()
    radarr, health, roots = None, [], []
    try:
        radarr = await rget("/system/status", timeout=10)
        health = [{"type": h.get("type"), "msg": h.get("message")} for h in await rget("/health", timeout=10)]
        roots = await rget("/rootfolder", timeout=10)
    except Exception as e:
        radarr = {"error": str(e)}
    with db() as con:
        counts = {r["state"]: r["n"] for r in con.execute("SELECT state, COUNT(*) n FROM jobs GROUP BY state")}
        dirs = {f"{r['d']}_{r['state']}": r["n"] for r in con.execute(
            "SELECT COALESCE(direction,'up') d, state, COUNT(*) n FROM jobs GROUP BY d, state")}
        sp = con.execute("""SELECT COALESCE(direction,'up') d, COUNT(*) n, SUM(size_before - size_after) delta FROM jobs
                            WHERE state='done' AND size_before IS NOT NULL AND size_after IS NOT NULL GROUP BY d""").fetchall()
    space = {r["d"]: {"n": r["n"], "delta": r["delta"] or 0} for r in sp}
    disks = [{"path": r["path"].rstrip("/"), "free": r.get("freeSpace", 0), "total": r.get("totalSpace", 0),
              "target": r["path"].rstrip("/") == c["root_folder"],
              "down": bool(c["down_root_folder"]) and r["path"].rstrip("/") == c["down_root_folder"]} for r in roots]
    return {"version": VERSION, "python": platform.python_version(), "started": STATE["started"],
            "last_loop": STATE["last_loop"], "loop_ms": STATE["loop_ms"], "poll_seconds": c["poll_seconds"],
            "last_error": STATE["last_error"], "jobs": counts, "jobs_by_direction": dirs, "space": space,
            "downgrades": downgrades_on(), "down_root_folder": c["down_root_folder"], "disks": disks, "db": DB, "configured": configured(),
            "host": socket.gethostname(), "url_base": URL_BASE or "/", "auth": c["auth_method"],
            "mapped": (not c["root_folder"]) or bool(local_path(c["root_folder"])), "root_folder": c["root_folder"],
            "radarr": {"url": c["radarr_url"], "version": (radarr or {}).get("version"), "error": (radarr or {}).get("error"),
                       "health": health}}


@app.get("/api/system/events")
async def system_events():
    return list(reversed(EVENTS))


# ---- jobs
@app.post("/api/upgrade/{mid}")
async def upgrade(mid: int):
    j = await start_job(mid, "up")
    _movies["at"] = 0
    return j


@app.post("/api/downgrade/{mid}")
async def downgrade(mid: int):
    j = await start_job(mid, "down")
    _movies["at"] = 0
    return j


@app.get("/api/jobs")
async def jobs(all: bool = False):
    with db() as con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM jobs WHERE finished IS NULL OR finished > ? ORDER BY started DESC",
            (0 if all else time.time() - cfg()["history_days"] * 86400,))]
    for r in rows:
        r["log"] = json.loads(r["log"] or "[]")
    return rows


@app.post("/api/jobs/{mid}/retry")
async def retry(mid: int):
    if not job_get(mid):
        raise HTTPException(404, "No such upgrade")
    job_set(mid, state="searching", detail="Searching again…", notified=0, last_pick_at=0,
            started=time.time(), last_progress_at=time.time())
    job_log(mid, "Retry requested")
    _movies["at"] = 0
    if (job_get(mid).get("direction") or "up") == "down":
        asyncio.create_task(check_now(mid))
    else:
        await command("MoviesSearch", movieIds=[mid])
    return job_get(mid)


@app.post("/api/jobs/{mid}/cancel")
async def cancel(mid: int):
    job_set(mid, state="cancelled", detail="Stopped tracking (Radarr settings unchanged)", finished=time.time())
    job_log(mid, "Stopped by you")
    return job_get(mid)


@app.get("/api/jobs/{mid}/releases")
async def releases(mid: int):
    d = ((job_get(mid) or {}).get("direction")) or "up"
    target = await target_quality(d)
    rels = await rget("/release", timeout=240, movieId=mid)
    pats = ok_rejections(target, d)
    out = [{"guid": r["guid"], "indexerId": r["indexerId"], "title": r["title"], "protocol": r["protocol"],
            "size": r["size"], "seeders": r.get("seeders"), "rejections": r.get("rejections", []),
            "ok": pick_ok(r, target, None, pats, d), "cf": [x["name"] for x in r.get("customFormats", [])],
            "indexer": r.get("indexer"), "age": r.get("age"), "leechers": r.get("leechers"),
            "score": r.get("customFormatScore", 0), "languages": [l["name"] for l in r.get("languages", [])]}
           for r in rels if reached(r["quality"]["quality"]["name"], target, d)]
    out.sort(key=lambda r: (not r["ok"], -(r["seeders"] or 0)))
    return out


@app.post("/api/jobs/{mid}/grab")
async def grab_specific(mid: int, body: dict):
    await grab(mid, {"guid": body["guid"], "indexerId": body["indexerId"], "title": body.get("title", "?"),
                     "protocol": body.get("protocol", "?")}, "picked by hand")
    return job_get(mid)


@app.get("/api/space")
async def space():
    c = cfg()
    try:
        roots = await rget("/rootfolder", timeout=10)
    except Exception:
        return {}
    r = next((r for r in roots if r["path"].rstrip("/") == c["root_folder"]), roots[0] if len(roots) == 1 else None)
    if not r:
        return {"free": sum(x.get("freeSpace", 0) for x in roots), "name": "library"}
    return {"free": r.get("freeSpace", 0), "total": r.get("totalSpace", 0), "name": os.path.basename(r["path"].rstrip("/")) or r["path"]}


@app.get("/healthz")
async def healthz():
    return {"ok": True, "version": VERSION}


# Optional URL base (KAIJU_URL_BASE=/kaiju): serve everything under it. The outer app owns the lifespan
# (mounted sub-apps don't run startup hooks).
if URL_BASE:
    _inner = app
    app = FastAPI(title="Kaiju", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.mount(URL_BASE, _inner)

    @app.get("/")
    async def _root_redirect():
        return Response(status_code=307, headers={"Location": URL_BASE + "/"})
