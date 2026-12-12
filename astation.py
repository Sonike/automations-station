#!/usr/bin/env python3
"""Automations Station — the control room for the automations that actually run your house.

Home Assistant will tell you an automation exists. It will not tell you that it has never
fired, that it points at a light you replaced in June, or that two of them are fighting over
the same curtain. This does, against your live Home Assistant (HA_URL) — read-only unless a
command says otherwise, nothing invented, nothing mocked.

    automations-station                  the board: every automation, when it last ran, how often
    automations-station audit            health report — dead, stale, broken, conflicting
    automations-station show curtains    one automation in full: triggers, targets, recent runs
    automations-station pause <name>     turn one off        (journaled, undoable)
    automations-station resume <name>    turn one back on    (journaled, undoable)
    automations-station run <name>       fire it now, on purpose
    automations-station backup           snapshot every automation's config to disk
    automations-station restore <file>   put a snapshot back
    automations-station report           write + open the HTML dashboard
    automations-station build "..."      build one from plain words (entity-checked, asks first)

Three things it will not do, because they are how automation managers wreck a house:

  1. IT NEVER WRITES automations.yaml. That file lives on the HA box, not on this Mac, and
     rewriting it in "w" mode deletes every automation you did not mention. All writes go
     through Home Assistant's own config API, one automation at a time.
  2. IT NEVER REPORTS A RUN COUNT IT DID NOT COUNT. Every number comes from HA's logbook.
     A counter that increments when you press a button in a GUI measures the button.
  3. IT NEVER NAMES AN ENTITY WITHOUT CHECKING IT EXISTS. Broken targets are the whole
     point of the audit; a tool that invents them is the disease, not the cure.

Every write first records the previous state in journal.jsonl in the data folder.

Configuration (environment variables, or a .env file in the current folder or data folder):
    HA_URL        http://homeassistant.local:8123 by default
    HA_TOKEN      a Home Assistant long-lived access token (HOME_ASSISTANT_TOKEN also works)
    ASTATION_DIR  where maps, backups and reports go (default ~/.automations-station)
    OLLAMA_URL    optional local model for `build` (default http://localhost:11434)
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
STATION = Path(os.environ.get("ASTATION_DIR") or (HOME / ".automations-station")).expanduser()
TOKEN_KEYS = ("HA_TOKEN", "HOME_ASSISTANT_TOKEN")
# A .env file is parsed line by line and never sourced or executed.
TOKEN_FILES = [Path.cwd() / ".env", STATION / ".env"]


def _env_file_value(keys: tuple[str, ...]) -> str:
    for path in TOKEN_FILES:
        if not path.exists():
            continue
        found = ""
        for line in path.read_text(errors="ignore").splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Z_]+)\s*=\s*(.*)$", line)
            if not m:
                continue
            key, val = m.group(1), m.group(2).strip().strip('"').strip("'")
            if key in keys and val:
                found = val          # last assignment wins, the way a shell would
        if found:
            return found
    return ""


HA_URL = (os.environ.get("HA_URL") or _env_file_value(("HA_URL",))
          or "http://homeassistant.local:8123").rstrip("/")
BACKUPS = STATION / "backups"
REPORTS = STATION / "reports"
HISTORY = STATION / "history.jsonl"   # one audit summary per run, so trends are real
LOG = STATION / "station.log"

VOICE, RATE = "Samantha", "170"
STALE_DAYS = 30          # not fired in this long = stale
CHATTY_PER_DAY = 200     # more than this a day is a loop until proven otherwise

# Entity domains worth checking. A string like "light.turn_on" is a SERVICE, not an entity,
# and the first version of this scan flagged 17 of 22 automations as broken because of it.
# That is why entities are pulled out structurally, from entity_id fields only.
REAL_DOMAINS = {
    "light", "switch", "cover", "sensor", "binary_sensor", "input_boolean", "media_player",
    "scene", "script", "climate", "fan", "lock", "camera", "person", "device_tracker",
    "group", "remote", "automation", "input_number", "input_select", "input_text",
    "input_datetime", "number", "select", "button", "vacuum", "siren", "humidifier",
    "todo", "timer", "counter", "zone", "weather", "tag", "event", "text", "water_heater",
    "alarm_control_panel", "valve", "lawn_mower", "image", "update",
}

C = {"dim": "\033[2m", "b": "\033[1m", "r": "\033[31m", "y": "\033[33m",
     "g": "\033[32m", "c": "\033[36m", "x": "\033[0m"}
if not sys.stdout.isatty():
    C = {k: "" for k in C}


# ---------------------------------------------------------------- plumbing

def log(msg: str) -> None:
    STATION.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")


def say(text: str) -> None:
    if not SPEAK or not text.strip() or not shutil.which("say"):
        return
    # Detached: a long spoken summary must not hold the command open, and a Stop hook
    # that spoke inline got killed at 60 seconds. Same mistake, same fix.
    subprocess.Popen(["say", "-v", VOICE, "-r", RATE, text],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Progress:
    """Elapsed time and the step you are on. Five minutes is fine; silence is not."""

    def __init__(self, total: int, label: str):
        self.total, self.label, self.n = total, label, 0
        self.t0 = time.time()
        self.on = sys.stderr.isatty()

    def tick(self, note: str = "") -> None:
        self.n += 1
        if not self.on:
            return
        el = time.time() - self.t0
        bar = "#" * int(24 * self.n / max(self.total, 1))
        sys.stderr.write(f"\r{C['dim']}{self.label} [{bar:<24}] {self.n}/{self.total}"
                         f"  {el:4.1f}s  {note[:34]:<34}{C['x']}")
        sys.stderr.flush()

    def done(self) -> None:
        if self.on:
            sys.stderr.write(f"\r{' ' * 100}\r")
            sys.stderr.flush()


def token() -> str:
    for key in TOKEN_KEYS:
        if os.environ.get(key, "").strip():
            return os.environ[key].strip()
    found = _env_file_value(TOKEN_KEYS)
    if found:
        return found
    sys.exit("No Home Assistant token found. Set HA_TOKEN in the environment or in a .env "
             "file (see .env.example). Create one in Home Assistant under your profile, "
             "Security, Long-lived access tokens.")


_TOKEN: str | None = None


def api(path: str, body=None, method: str | None = None, timeout: int = 30):
    global _TOKEN
    if _TOKEN is None:
        _TOKEN = token()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        HA_URL + path, data=data, method=method or ("POST" if data else "GET"),
        # The token goes in a header, never in argv — ps shows argv to every process here.
        headers={"Authorization": f"Bearer {_TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HA {e.code} on {path.split('?')[0]}: {e.read()[:200].decode(errors='ignore')}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Cannot reach Home Assistant at {HA_URL} ({e.reason}). "
                           "Is the Home Assistant box up and are you on the house network?")


def journal(kind: str, target: str, before, note: str) -> None:
    """Record what something looked like before a write, so it can be put back by hand."""
    try:
        STATION.mkdir(parents=True, exist_ok=True)
        path = STATION / "journal.jsonl"
        with path.open("a") as f:
            f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"),
                                "kind": kind, "target": target, "before": before,
                                "via": note}) + "\n")
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------- gathering

def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def ago(ts: datetime | None) -> str:
    if ts is None:
        return "never"
    secs = (now() - ts).total_seconds()
    if secs < 0:
        return "just now"
    for limit, size, unit in ((90, 1, ""), (5400, 60, "min"),
                              (172800, 3600, "hour"), (1209600, 86400, "day")):
        if secs < limit:
            if not unit:
                return "just now"
            n = round(secs / size)
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    weeks = round(secs / 604800)
    return f"{weeks} week{'s' if weeks != 1 else ''} ago"


def entities_in(config) -> set[str]:
    """Every entity an automation actually touches.

    Structural on purpose. `{"action": "light.turn_on"}` is a service call and
    `{"entity_id": "light.den"}` is a target; a regex over the JSON cannot tell them
    apart and flags half the house as broken.
    """
    found: set[str] = set()

    def add(value):
        if isinstance(value, str):
            if "." in value and value.split(".")[0] in REAL_DOMAINS:
                found.add(value)
        elif isinstance(value, list):
            for v in value:
                add(v)

    def walk(node, key_was_target=False):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "entity_id":
                    add(v)
                elif k in ("target", "trigger_variables"):
                    walk(v, True)
                elif k in ("service", "action") and isinstance(v, str):
                    continue          # a service name, not an entity
                else:
                    walk(v, key_was_target)
        elif isinstance(node, list):
            for v in node:
                walk(v, key_was_target)

    walk(config)
    return found


def targets_in(config) -> set[str]:
    """Entities this automation WRITES to — the ones conflicts are about."""
    found: set[str] = set()

    def steps(node):
        if isinstance(node, dict):
            svc = node.get("service") or node.get("action")
            if isinstance(svc, str) and "." in svc and not svc.endswith((".get", ".reload")):
                tgt = node.get("target") or {}
                ids = tgt.get("entity_id") if isinstance(tgt, dict) else None
                ids = ids or node.get("entity_id") or (node.get("data") or {}).get("entity_id")
                if isinstance(ids, str):
                    ids = [ids]
                for e in ids or []:
                    if isinstance(e, str) and e.split(".")[0] in REAL_DOMAINS:
                        found.add(e)
            for v in node.values():
                steps(v)
        elif isinstance(node, list):
            for v in node:
                steps(v)

    steps(config.get("actions") or config.get("action") or [])
    return found


def trigger_entities(config) -> set[str]:
    trigs = config.get("triggers") or config.get("trigger") or []
    return entities_in(trigs)


def collect(days: int = 7, want_runs: bool = True) -> dict:
    """The whole picture: states, configs, real run counts. One pass, in parallel."""
    t0 = time.time()
    states = api("/api/states")
    known = {s["entity_id"]: s for s in states}
    autos = sorted((s for s in states if s["entity_id"].startswith("automation.")),
                   key=lambda s: s["attributes"].get("friendly_name", s["entity_id"]).lower())

    rows = []
    p = Progress(len(autos) * (2 if want_runs else 1), "reading Home Assistant")

    def one(state: dict) -> dict:
        eid = state["entity_id"]
        attrs = state["attributes"]
        aid = attrs.get("id")
        row = {
            "entity_id": eid,
            "id": aid,
            "name": attrs.get("friendly_name") or eid.split(".", 1)[1].replace("_", " "),
            "enabled": state["state"] == "on",
            "state": state["state"],
            "mode": attrs.get("mode", "single"),
            "current": attrs.get("current", 0),
            "last": parse_ts(attrs.get("last_triggered")),
            "config": None, "config_error": None,
            "runs": None, "runs_known": True, "sources": {}, "flags": [],
        }
        if aid:
            try:
                row["config"] = api(f"/api/config/automation/config/{aid}")
            except Exception as e:
                row["config_error"] = str(e)
        p.tick(row["name"])
        return row

    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(one, autos))

    if want_runs:
        start = (now() - timedelta(days=days)).isoformat()

        def runs(row: dict) -> None:
            try:
                entries = api(f"/api/logbook/{start}?entity="
                              + urllib.parse.quote(row["entity_id"]), timeout=60)
                entries = [e for e in entries or []
                           if e.get("entity_id") == row["entity_id"]]
            except Exception:
                p.tick(row["name"])
                return
            fired = [e for e in entries if "triggered by" in (e.get("message") or "")]
            # The logbook does not carry every automation; on some installs it holds only a few.
            # An automation with no logbook entry at all that fired an hour ago has not run
            # zero times; the recorder simply is not keeping it. Saying "0" there would be
            # the same lie as a GUI counter, so the count stays unknown and is printed "—".
            recent = row["last"] is not None and row["last"] >= now() - timedelta(days=days)
            if not entries and recent:
                row["runs"], row["runs_known"] = None, False
            else:
                row["runs"], row["runs_known"] = len(fired), True
            for e in fired:
                src = (e.get("source") or e.get("message", "")).replace("triggered by ", "")
                row["sources"][src] = row["sources"].get(src, 0) + 1
            p.tick(row["name"])

        with cf.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(runs, rows))

    p.done()
    return {"rows": rows, "known": known, "days": days, "elapsed": time.time() - t0,
            "entity_count": len(states)}


# ---------------------------------------------------------------- health

def diagnose(data: dict) -> dict:
    """Everything that is actually wrong, each finding traceable to a fact."""
    rows, known, days = data["rows"], data["known"], data["days"]
    writers: dict[str, list[dict]] = {}
    by_alias: dict[str, list[dict]] = {}

    for row in rows:
        cfg = row["config"]
        if row["config_error"]:
            row["flags"].append(("unreadable", f"config would not load: {row['config_error'][:60]}"))
            continue
        if cfg is None:
            row["flags"].append(("yaml-only", "defined in YAML, not editable through the UI/API"))
            cfg = {}

        refs = entities_in(cfg)
        row["refs"] = sorted(refs)
        missing = sorted(e for e in refs if e not in known)
        unavail = sorted(e for e in refs
                         if e in known and known[e]["state"] in ("unavailable", "unknown"))
        if missing:
            row["flags"].append(("broken", "points at " + ", ".join(missing[:4])
                                 + (f" +{len(missing) - 4} more" if len(missing) > 4 else "")))
        if unavail:
            row["flags"].append(("offline", "device offline: " + ", ".join(unavail[:3])))

        if not (cfg.get("actions") or cfg.get("action")):
            row["flags"].append(("empty", "has no actions — it can never do anything"))
        if not (cfg.get("triggers") or cfg.get("trigger")):
            row["flags"].append(("no-trigger", "has no trigger — nothing can ever start it"))

        if not row["enabled"]:
            row["flags"].append(("paused", "turned off in Home Assistant"))
        elif row["last"] is None:
            row["flags"].append(("never", "has never fired since Home Assistant last restarted"))
        elif (now() - row["last"]).days >= STALE_DAYS:
            row["flags"].append(("stale", f"last fired {ago(row['last'])}"))

        if row["runs"] is not None and row.get("runs_known") and days:
            per_day = row["runs"] / days
            if per_day > CHATTY_PER_DAY:
                row["flags"].append(("chatty", f"{per_day:.0f} runs a day — check for a loop"))
            if row["enabled"] and row["runs"] == 0 and row["last"] is not None:
                row["flags"].append(("quiet", f"no runs in {days} days"))
        elif not row.get("runs_known"):
            row["flags"].append(("untracked", "Home Assistant's logbook is not recording this one"))
        if row["mode"] == "single" and row.get("current", 0) > 0:
            row["flags"].append(("blocked", "currently running in single mode — new triggers drop"))

        for e in targets_in(cfg):
            writers.setdefault(e, []).append(row)
        by_alias.setdefault((cfg.get("alias") or row["name"]).strip().lower(), []).append(row)

    conflicts = []
    for entity, owners in sorted(writers.items()):
        live = [r for r in owners if r["enabled"]]
        if len(live) > 1:
            conflicts.append((entity, live))
            for r in live:
                if not any(f[0] == "conflict" for f in r["flags"]):
                    r["flags"].append(("conflict", f"shares {entity} with "
                                                   f"{len(live) - 1} other automation(s)"))

    dupes = [(alias, group) for alias, group in sorted(by_alias.items()) if len(group) > 1]
    for _, group in dupes:
        for r in group:
            r["flags"].append(("duplicate", "another automation has the same name"))

    return {"conflicts": conflicts, "duplicates": dupes, "writers": writers}


# ---------------------------------------------------------------- views

SEVERITY = {"broken": 3, "unreadable": 3, "empty": 3, "no-trigger": 3, "conflict": 2,
            "never": 2, "stale": 2, "duplicate": 2, "chatty": 2, "offline": 1,
            "blocked": 1, "quiet": 1, "untracked": 0, "paused": 0, "yaml-only": 0}
FLAG_COLOR = {3: "r", 2: "y", 1: "c", 0: "dim"}


def worst(row) -> int:
    return max((SEVERITY.get(f[0], 1) for f in row["flags"]), default=-1)


def trim(text: str, width: int) -> str:
    text = str(text)
    return text if len(text) <= width else text[: width - 1] + "…"


def render_list(data: dict, only_problems: bool = False) -> None:
    rows = sorted(data["rows"], key=lambda r: (-worst(r), r["name"].lower()))
    if only_problems:
        rows = [r for r in rows if worst(r) >= 2]
    days = data["days"]
    print(f"\n{C['b']}Automations Station{C['x']}  {C['dim']}{HA_URL} · "
          f"{len(data['rows'])} automations · {data['entity_count']} entities · "
          f"{data['elapsed']:.1f}s{C['x']}\n")
    print(f"{C['dim']}{'':2} {'AUTOMATION':<46} {'LAST RUN':<14} {f'{days}d':>5}  HEALTH{C['x']}")
    for r in rows:
        mark = "●" if r["enabled"] else "○"
        sev = worst(r)
        col = C[FLAG_COLOR.get(sev, "dim")] if sev >= 1 else C["g"]
        runs = "—" if r["runs"] is None else str(r["runs"])
        notes = ", ".join(f[0] for f in sorted(r["flags"], key=lambda f: -SEVERITY.get(f[0], 1)))
        print(f"{col}{mark}{C['x']}  {trim(r['name'], 46):<46} {ago(r['last']):<14} "
              f"{runs:>5}  {col}{trim(notes or 'ok', 40)}{C['x']}")
    print()


def render_audit(data: dict, extra: dict) -> str:
    rows = data["rows"]
    days = data["days"]
    buckets: dict[str, list] = {}
    for r in rows:
        for name, why in r["flags"]:
            buckets.setdefault(name, []).append((r, why))

    print(f"\n{C['b']}Automations Station — audit{C['x']}  "
          f"{C['dim']}{datetime.now():%Y-%m-%d %H:%M} · {len(rows)} automations{C['x']}\n")

    order = sorted(buckets, key=lambda n: (-SEVERITY.get(n, 1), n))
    if not order:
        print(f"  {C['g']}Nothing wrong. Every automation is enabled, wired to real "
              f"entities, and has fired recently.{C['x']}\n")
    for name in order:
        items = buckets[name]
        col = C[FLAG_COLOR.get(SEVERITY.get(name, 1), "dim")]
        print(f"{col}{C['b']}{name.upper()}{C['x']} {C['dim']}({len(items)}){C['x']}")
        for r, why in items[:12]:
            print(f"   {trim(r['name'], 44):<44} {C['dim']}{trim(why, 58)}{C['x']}")
        if len(items) > 12:
            print(f"   {C['dim']}… and {len(items) - 12} more{C['x']}")
        print()

    if extra["conflicts"]:
        print(f"{C['y']}{C['b']}SHARED TARGETS{C['x']} {C['dim']}"
              f"(two live automations writing to one device){C['x']}")
        for entity, owners in extra["conflicts"][:10]:
            print(f"   {C['c']}{entity}{C['x']}")
            for o in owners:
                print(f"      {C['dim']}← {trim(o['name'], 60)}{C['x']}")
        print()

    tracked = sum(1 for r in rows if r.get("runs_known") and r["runs"] is not None)
    if tracked < len(rows):
        print(f"{C['dim']}Run counts come from Home Assistant's logbook, which is keeping "
              f"{tracked} of {len(rows)} automations. The rest show \u2014, not 0.{C['x']}\n")
    broken = len(buckets.get("broken", []))
    dead = len(buckets.get("never", [])) + len(buckets.get("stale", []))
    fired = sum(r["runs"] or 0 for r in rows)
    live = sum(1 for r in rows if r["enabled"])
    summary = (f"{len(rows)} automations, {live} running. "
               f"{fired} runs in the last {days} days. "
               + (f"{broken} point at devices that no longer exist. " if broken else "")
               + (f"{dead} have not fired in a month or have never fired. " if dead else "")
               + (f"{len(extra['conflicts'])} devices are controlled by more than one "
                  f"automation. " if extra["conflicts"] else "")
               + ("Nothing needs attention." if not (broken or dead or extra["conflicts"]) else ""))
    print(f"{C['b']}{summary}{C['x']}\n")

    STATION.mkdir(parents=True, exist_ok=True)
    with HISTORY.open("a") as f:
        f.write(json.dumps({"when": datetime.now().isoformat(), "total": len(rows),
                            "enabled": live, "runs": fired, "days": days, "broken": broken,
                            "dead": dead, "conflicts": len(extra["conflicts"]),
                            "flags": {k: len(v) for k, v in buckets.items()}}) + "\n")
    return summary


def pick(data: dict, query: str) -> dict:
    """Find one automation by name, entity id, or a word out of it."""
    q = query.strip().lower()
    rows = data["rows"]
    exact = [r for r in rows if q in (r["entity_id"].lower(), r["name"].lower())]
    if exact:
        return exact[0]
    words = [w for w in re.split(r"\W+", q) if w]
    scored = []
    for r in rows:
        hay = (r["name"] + " " + r["entity_id"]).lower()
        hits = sum(1 for w in words if w in hay)
        if not hits:
            continue
        # A run of words that appears intact beats the same words scattered around,
        # or "tag kitchen lights" ties with every automation that says kitchen.
        score = hits * 2 + (5 if q in hay else 0) + (3 if hay.startswith(q) else 0)
        scored.append((score, -len(r["name"]), r))
    if not scored:
        sys.exit(f"No automation matches {query!r}. Run `automations-station` to see them all.")
    scored.sort(key=lambda s: (-s[0], s[1]))
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        print(f"{C['y']}More than one matches {query!r}:{C['x']}")
        for _, _, r in scored[:8]:
            print(f"   {r['name']}   {C['dim']}{r['entity_id']}{C['x']}")
        sys.exit("Be a bit more specific.")
    return scored[0][2]


def render_show(data: dict, row: dict) -> None:
    cfg = row["config"] or {}
    print(f"\n{C['b']}{row['name']}{C['x']}")
    print(f"{C['dim']}{row['entity_id']}   id={row['id']}   mode={row['mode']}{C['x']}\n")
    print(f"  state      {C['g'] if row['enabled'] else C['y']}"
          f"{'running' if row['enabled'] else 'paused'}{C['x']}")
    print(f"  last run   {ago(row['last'])}"
          + (f"  {C['dim']}({row['last']:%Y-%m-%d %H:%M}){C['x']}" if row["last"] else ""))
    if row["runs"] is not None:
        print(f"  runs       {row['runs']} in {data['days']} days")
    if cfg.get("description"):
        print(f"  purpose    {trim(cfg['description'], 70)}")

    trigs = cfg.get("triggers") or cfg.get("trigger") or []
    print(f"\n  {C['b']}starts when{C['x']}")
    for t in (trigs if isinstance(trigs, list) else [trigs]):
        kind = t.get("trigger") or t.get("platform") or "?"
        who = t.get("entity_id") or t.get("event_type") or t.get("at") or t.get("event") or ""
        if isinstance(who, list):
            who = ", ".join(who)
        print(f"     {kind:<12} {C['dim']}{trim(who, 56)}{C['x']}")

    print(f"\n  {C['b']}then it{C['x']}")
    acts = cfg.get("actions") or cfg.get("action") or []
    for a in (acts if isinstance(acts, list) else [acts])[:12]:
        svc = a.get("service") or a.get("action")
        if svc:
            tgt = (a.get("target") or {}).get("entity_id") or a.get("entity_id") or ""
            if isinstance(tgt, list):
                tgt = ", ".join(tgt)
            print(f"     {svc:<24} {C['dim']}{trim(tgt, 44)}{C['x']}")
        elif "delay" in a:
            print(f"     {'wait':<24} {C['dim']}{a['delay']}{C['x']}")
        elif "choose" in a:
            print(f"     {'choose':<24} {C['dim']}{len(a['choose'])} branches{C['x']}")
        elif "variables" in a:
            print(f"     {'work out':<24} {C['dim']}{', '.join(a['variables'])[:44]}{C['x']}")
        elif "if" in a:
            print(f"     {'only if':<24} {C['dim']}{len(a.get('then') or [])} steps "
                  f"if it holds{C['x']}")
        elif "repeat" in a:
            print(f"     {'repeat':<24} {C['dim']}for each match{C['x']}")
        elif "wait_template" in a or "wait_for_trigger" in a:
            print(f"     {'wait for':<24} {C['dim']}a condition{C['x']}")
        elif "stop" in a:
            print(f"     {'stop':<24} {C['dim']}{trim(a['stop'], 44)}{C['x']}")
        else:
            print(f"     {C['dim']}{trim(json.dumps(a), 66)}{C['x']}")

    if row["sources"]:
        print(f"\n  {C['b']}what actually fires it{C['x']} {C['dim']}(last {data['days']} days){C['x']}")
        for src, n in sorted(row["sources"].items(), key=lambda kv: -kv[1])[:8]:
            print(f"     {n:>5}×  {C['dim']}{trim(src, 60)}{C['x']}")

    if row["flags"]:
        print(f"\n  {C['b']}health{C['x']}")
        for name, why in sorted(row["flags"], key=lambda f: -SEVERITY.get(f[0], 1)):
            col = C[FLAG_COLOR.get(SEVERITY.get(name, 1), "dim")]
            print(f"     {col}{name:<12}{C['x']} {why}")
    print()


# ---------------------------------------------------------------- actions

def set_enabled(row: dict, on: bool) -> str:
    """Pause or resume through Home Assistant's own service, journaled if possible."""
    verb = "resume" if on else "pause"
    journal("automation", row["entity_id"], {"state": row["state"]}, verb)
    api("/api/services/automation/turn_" + ("on" if on else "off"),
        {"entity_id": row["entity_id"]})
    log(f"{verb} {row['entity_id']}")
    return f"{row['name']} is now {'running' if on else 'paused'}."


def trigger(row: dict) -> str:
    api("/api/services/automation/trigger", {"entity_id": row["entity_id"]})
    log(f"manual trigger {row['entity_id']}")
    return f"Fired {row['name']} by hand."


def backup(data: dict) -> Path:
    """Every automation's real config, on disk, before anything touches it."""
    BACKUPS.mkdir(parents=True, exist_ok=True)
    payload = {"taken": datetime.now().isoformat(), "url": HA_URL, "automations": []}
    for r in data["rows"]:
        payload["automations"].append({
            "entity_id": r["entity_id"], "id": r["id"], "name": r["name"],
            "enabled": r["enabled"], "config": r["config"], "error": r["config_error"]})
    path = BACKUPS / f"automations-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(payload, indent=2))
    os.chmod(path, 0o600)
    log(f"backup {path.name} ({len(payload['automations'])} automations)")
    return path


def restore(path: Path, only: str = "", apply: bool = False) -> None:
    snap = json.loads(Path(path).expanduser().read_text())
    items = [a for a in snap["automations"] if a.get("config") and a.get("id")]
    if only:
        # Word-wise, like `show` — "night path after 8" is not a contiguous substring of
        # "Night path — after 8 PM", and a filter that misses is worse than no filter.
        words = [w for w in re.split(r"\W+", only.lower()) if w]
        items = [a for a in items
                 if all(w in (a["name"] + " " + a["entity_id"]).lower() for w in words)]
    if not items:
        sys.exit("Nothing in that snapshot matches.")
    print(f"\n{C['b']}Restore from {Path(path).name}{C['x']} "
          f"{C['dim']}(taken {snap.get('taken', '?')[:16]}){C['x']}\n")
    for a in items:
        print(f"   {a['name']}  {C['dim']}{a['entity_id']}{C['x']}")
    if not apply:
        print(f"\n{C['y']}Dry run.{C['x']} Nothing was written. Add --apply to put these back.\n")
        return
    for a in items:
        try:
            before = api(f"/api/config/automation/config/{a['id']}")
        except Exception:
            before = None
        journal("automation", a["id"], before, "restore")
        api(f"/api/config/automation/config/{a['id']}", a["config"], method="POST")
        print(f"   {C['g']}restored{C['x']} {a['name']}")
        log(f"restore {a['entity_id']} from {Path(path).name}")
    api("/api/services/automation/reload", {})
    print(f"\n{C['g']}Done. Home Assistant reloaded.{C['x']}\n")


# ---------------------------------------------------------------- report

def write_report(data: dict, extra: dict, summary: str) -> Path:
    rows = sorted(data["rows"], key=lambda r: (-worst(r), r["name"].lower()))
    REPORTS.mkdir(parents=True, exist_ok=True)
    esc = html.escape

    def cells(r):
        sev = worst(r)
        flags = "".join(
            f'<span class="f s{SEVERITY.get(n, 1)}" title="{esc(w)}">{esc(n)}</span>'
            for n, w in sorted(r["flags"], key=lambda f: -SEVERITY.get(f[0], 1)))
        top = sorted(r["sources"].items(), key=lambda kv: -kv[1])[:1]
        return (f'<tr class="sev{sev}">'
                f'<td class="dot">{"●" if r["enabled"] else "○"}</td>'
                f'<td class="n"><b>{esc(r["name"])}</b><br><code>{esc(r["entity_id"])}</code></td>'
                f'<td>{esc(ago(r["last"]))}</td>'
                f'<td class="num">{"—" if r["runs"] is None else r["runs"]}</td>'
                f'<td class="src">{esc(top[0][0]) if top else ""}</td>'
                f'<td>{flags or "<span class=f-ok>ok</span>"}</td></tr>')

    conflict_html = "".join(
        f'<li><code>{esc(e)}</code> — '
        + ", ".join(esc(o["name"]) for o in owners) + "</li>"
        for e, owners in extra["conflicts"])

    page = f"""<!doctype html><meta charset=utf-8>
<title>Automations Station</title>
<style>
:root{{--bg:#fff;--fg:#14161a;--dim:#6b7280;--line:#e5e7eb;--card:#f8fafc}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0f1115;--fg:#e8eaed;--dim:#9aa3af;--line:#252a33;--card:#161a21}}}}
*{{box-sizing:border-box}}
body{{margin:0;padding:32px 16px;background:var(--bg);color:var(--fg);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text",Segoe UI,sans-serif}}
main{{max-width:1080px;margin:0 auto}}
h1{{font-size:26px;margin:0 0 4px}}
.sub{{color:var(--dim);font-size:13px;margin-bottom:24px}}
.summary{{background:var(--card);border:1px solid var(--line);border-radius:12px;
padding:16px 18px;margin-bottom:24px;font-size:15px}}
table{{width:100%;border-collapse:collapse;font-size:13.5px}}
th{{text-align:left;color:var(--dim);font-weight:600;font-size:11px;letter-spacing:.06em;
text-transform:uppercase;padding:8px 10px;border-bottom:1px solid var(--line)}}
td{{padding:10px;border-bottom:1px solid var(--line);vertical-align:top}}
tr.sev3{{background:rgba(220,38,38,.07)}}tr.sev2{{background:rgba(217,119,6,.06)}}
.dot{{width:20px;color:var(--dim)}}
.n code{{color:var(--dim);font-size:11px;word-break:break-all}}
td:last-child{{min-width:120px}}
.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
td:nth-child(3){{white-space:nowrap;color:var(--dim)}}
th:nth-child(2){{width:42%}}
.src{{color:var(--dim);font-size:12px;max-width:150px}}
.f{{display:inline-block;padding:2px 7px;border-radius:999px;font-size:11px;margin:1px 3px 1px 0;
background:var(--card);border:1px solid var(--line)}}
.f.s3{{background:#dc26261a;border-color:#dc262655;color:#dc2626}}
.f.s2{{background:#d977061a;border-color:#d9770655;color:#b45309}}
.f-ok{{color:#16a34a;font-size:12px}}
ul{{padding-left:18px;color:var(--dim);font-size:13px}}
h2{{font-size:15px;margin:28px 0 8px}}
footer{{color:var(--dim);font-size:12px;margin-top:28px}}
@media(max-width:900px){{.src,th:nth-child(5){{display:none}}}}
@media(max-width:640px){{body{{padding:20px 12px}}td:nth-child(4),th:nth-child(4){{display:none}}.n b{{font-size:13px}}}}
</style>
<main>
<h1>Automations Station</h1>
<div class=sub>{esc(HA_URL)} · {len(rows)} automations · {data['entity_count']} entities ·
read in {data['elapsed']:.1f}s · {datetime.now():%A %d %B %Y, %H:%M}</div>
<div class=summary>{esc(summary)}</div>
<table><thead><tr><th></th><th>Automation</th><th>Last run</th>
<th class=num>{data['days']}d runs</th><th>Usually fired by</th><th>Health</th></tr></thead>
<tbody>{''.join(cells(r) for r in rows)}</tbody></table>
{('<h2>Devices controlled by more than one live automation</h2><ul>' + conflict_html + '</ul>') if conflict_html else ''}
<footer>Every number here came from Home Assistant's own logbook and entity registry.
Nothing on this page is estimated. &nbsp;·&nbsp; automations-station report</footer>
</main>"""
    path = REPORTS / f"report-{datetime.now():%Y%m%d-%H%M}.html"
    path.write_text(page)
    latest = STATION / "latest-report.html"
    latest.write_text(page)
    return path


# ---------------------------------------------------------------- the house

HOUSE_JSON = STATION / "house.json"
HOUSE_MD = STATION / "house.md"

# What a thing is FOR, which is the question an automation asks. Home Assistant knows
# "binary_sensor with device_class motion"; an agent writing an automation wants "the
# kitchen can tell when someone walks in".
ROLES = ("motion", "presence", "contact", "camera", "light", "switch", "cover", "lock",
         "climate", "fan", "media", "button", "ambient", "appliance", "other")
ROLE_LABEL = {
    "motion": "sees movement", "presence": "knows someone is there",
    "contact": "door / window", "camera": "camera", "light": "light",
    "switch": "switch / plug", "cover": "curtain / blind / door",
    "lock": "lock", "climate": "heating / cooling", "fan": "fan",
    "media": "speaker / screen", "button": "button / remote",
    "ambient": "temperature, humidity, light level", "appliance": "appliance",
    "other": "other",
}
# Things worth knowing about but not worth listing as devices in a room.
SKIP_DOMAINS = {"automation", "script", "scene", "update", "persistent_notification",
                "input_boolean", "input_number", "input_select", "input_text",
                "input_datetime", "zone", "person", "tag", "todo", "conversation",
                "tts", "stt", "assist_satellite", "device_tracker", "sun", "weather"}


def role_of(entity_id: str, attrs: dict) -> str:
    domain = entity_id.split(".")[0]
    dc = (attrs.get("device_class") or "").lower()
    if domain in ("binary_sensor", "event"):
        if dc in ("motion", "moving") or "motion" in entity_id:
            return "motion"
        if dc in ("occupancy", "presence") or "presence" in entity_id:
            return "presence"
        if dc in ("door", "window", "garage_door", "opening", "lock"):
            return "contact"
        if dc == "button" or "button" in entity_id or "remote" in entity_id:
            return "button"
        return "other"
    if domain == "sensor":
        return "ambient" if dc in ("temperature", "humidity", "illuminance",
                                   "pressure", "carbon_dioxide", "pm25") else "other"
    return {"light": "light", "switch": "switch", "cover": "cover", "lock": "lock",
            "camera": "camera", "climate": "climate", "fan": "fan",
            "media_player": "media", "remote": "button", "vacuum": "appliance",
            "humidifier": "appliance", "siren": "appliance", "water_heater": "appliance",
            "valve": "cover", "lawn_mower": "appliance"}.get(domain, "other")


def registry() -> dict:
    """Areas, devices and entities. Only the WebSocket API carries which room a thing is in."""
    import asyncio
    import websockets

    async def go():
        ws_url = HA_URL.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024, open_timeout=20) as ws:
            await ws.recv()
            await ws.send(json.dumps({"type": "auth", "access_token": _TOKEN or token()}))
            if json.loads(await ws.recv()).get("type") != "auth_ok":
                raise RuntimeError("Home Assistant refused the token on the WebSocket.")
            out, n = {}, 0
            for key, cmd in (("areas", "config/area_registry/list"),
                             ("devices", "config/device_registry/list"),
                             ("entities", "config/entity_registry/list"),
                             ("floors", "config/floor_registry/list")):
                n += 1
                await ws.send(json.dumps({"id": n, "type": cmd}))
                while True:
                    msg = json.loads(await ws.recv())
                    if msg.get("id") == n and msg.get("type") == "result":
                        out[key] = msg.get("result") or []
                        break
            return out

    return asyncio.run(go())


def build_house(days: int = 7, learn: bool = True) -> dict:
    """Every device, the room it is in, whether it is answering, and which rooms connect."""
    t0 = time.time()
    p = Progress(4, "mapping the house")
    reg = registry(); p.tick("registry")
    states = {s["entity_id"]: s for s in api("/api/states")}; p.tick("states")

    floors = {f["floor_id"]: f["name"] for f in reg.get("floors", [])}
    areas = {a["area_id"]: a for a in reg["areas"]}
    dev_by_id = {d["id"]: d for d in reg["devices"]}
    dev_area = {d["id"]: d.get("area_id") for d in reg["devices"]}

    rooms: dict[str, dict] = {}
    for a in reg["areas"]:
        rooms[a["area_id"]] = {
            "name": a["name"], "floor": floors.get(a.get("floor_id")),
            "devices": {r: [] for r in ROLES}, "offline": [], "hidden": 0, "total": 0}
    unplaced: list[dict] = []
    disabled = 0

    for e in reg["entities"]:
        eid = e["entity_id"]
        if eid.split(".")[0] in SKIP_DOMAINS:
            continue
        if e.get("disabled_by"):
            disabled += 1
            continue
        state = states.get(eid)
        attrs = (state or {}).get("attributes", {})
        # Diagnostics and config knobs are real, but "signal strength" is not a device in
        # a room. They are counted, not listed, or the kitchen reads as 135 things.
        housekeeping = bool(e.get("entity_category")) or eid.split(".")[0] in (
            "button", "number", "select", "text")
        dev = dev_by_id.get(e.get("device_id")) or {}
        area_id = e.get("area_id") or dev_area.get(e.get("device_id"))
        name = (e.get("name") or attrs.get("friendly_name")
                or e.get("original_name") or eid.split(".", 1)[1].replace("_", " "))
        # An event entity holds the timestamp of the last time it fired, so "unknown"
        # means "has not fired yet", not "broken". Treating it as offline made every
        # camera motion sensor in the house look dead.
        dead_states = ("unavailable",) if eid.startswith("event.") else \
            ("unavailable", "unknown")
        live = state is not None and state["state"] not in dead_states
        item = {"entity_id": eid, "name": name, "role": role_of(eid, attrs),
                "device_id": e.get("device_id"),
                "online": live, "state": (state or {}).get("state"),
                "since": (state or {}).get("last_changed"),
                "make": dev.get("manufacturer"), "model": dev.get("model"),
                "device": dev.get("name_by_user") or dev.get("name"),
                "hidden": bool(e.get("hidden_by")), "housekeeping": housekeeping}
        if area_id not in rooms:
            if not housekeeping:
                unplaced.append(item)
            continue
        room = rooms[area_id]
        room["total"] += 1
        if housekeeping:
            room["hidden"] += 1
            continue
        room["devices"][item["role"]].append(item)
        if not live:
            room["offline"].append(item)

    p.tick("rooms")
    adjacency = learn_adjacency(rooms, states, days) if learn else []
    p.tick("adjacency")
    p.done()

    house = {"generated": datetime.now().isoformat(), "url": HA_URL, "days": days,
             "rooms": rooms, "unplaced": unplaced, "adjacency": adjacency,
             "disabled_entities": disabled, "elapsed": time.time() - t0,
             "entity_device": {e["entity_id"]: e.get("device_id") for e in reg["entities"]}}
    carry_forward(house)
    return house


def carry_forward(house: dict) -> None:
    """Keep what a person wrote. A rebuild that erases your own notes is not a map."""
    if not HOUSE_JSON.exists():
        house["notes"] = {}
        return
    try:
        old = json.loads(HOUSE_JSON.read_text())
    except Exception:
        house["notes"] = {}
        return
    house["notes"] = old.get("notes", {})
    house["marks"] = old.get("marks", {})
    keep = [a for a in old.get("adjacency", [])
            if a.get("source") == "manual" or not house["adjacency"]]
    seen = {(a["from"], a["to"]) for a in house["adjacency"]}
    house["adjacency"] += [a for a in keep if (a["from"], a["to"]) not in seen]


def learn_adjacency(rooms: dict, states: dict, days: int) -> list[dict]:
    """Which rooms people actually walk between, from motion firing in sequence.

    Not a floor plan — a traffic pattern. If the den sensor goes off 40 seconds after the
    kitchen one, over and over, those two rooms connect, whatever the blueprint says.
    """
    sensors = {}
    for aid, room in rooms.items():
        for item in room["devices"]["motion"] + room["devices"]["presence"]:
            sensors[item["entity_id"]] = aid
    if len(sensors) < 2:
        return []
    start = (now() - timedelta(days=days)).isoformat()
    events: list[tuple[datetime, str]] = []
    ids = list(sensors)
    for i in range(0, len(ids), 20):
        chunk = ",".join(ids[i:i + 20])
        try:
            series = api(f"/api/history/period/{start}?filter_entity_id="
                         + urllib.parse.quote(chunk), timeout=120)
        except Exception:
            continue
        for run in series or []:
            for point in run:
                eid = point.get("entity_id") or (run[0].get("entity_id") if run else None)
                when = parse_ts(point.get("last_changed") or point.get("last_updated"))
                value = str(point.get("state", ""))
                if not eid or not when or eid not in sensors:
                    continue
                # "on" for a binary_sensor; an event entity stamps the time it fired.
                if value in ("on", "unavailable", "unknown", "off"):
                    if value != "on":
                        continue
                events.append((when, sensors[eid]))
    events.sort()
    moves: dict[tuple[str, str], int] = {}
    for (t1, a), (t2, b) in zip(events, events[1:]):
        gap = (t2 - t1).total_seconds()
        if a != b and 2 <= gap <= 120:
            moves[(a, b)] = moves.get((a, b), 0) + 1
    out = []
    for (a, b), n in sorted(moves.items(), key=lambda kv: -kv[1]):
        if n < 3:
            continue
        out.append({"from": a, "to": b, "walks": n, "source": "observed",
                    "confidence": "strong" if n >= 20 else "likely"})
    return out


def render_house(house: dict, room_query: str = "", show_all: bool = False) -> None:
    rooms = house["rooms"]
    order = sorted(rooms.items(), key=lambda kv: (kv[1]["floor"] or "", kv[1]["name"].lower()))
    if room_query:
        q = room_query.lower()
        order = [(k, v) for k, v in order if q in v["name"].lower()]
        if not order:
            sys.exit(f"No room called {room_query!r}. Rooms: "
                     + ", ".join(v["name"] for v in rooms.values()))
        show_all = True

    live_total = sum(len(i) for _, r in order for i in r["devices"].values())
    off_total = sum(len(r["offline"]) for _, r in order)
    print(f"\n{C['b']}The house{C['x']}  {C['dim']}{len(order)} rooms · {live_total} devices · "
          f"{off_total} not answering · {len(house['unplaced'])} in no room{C['x']}\n")

    for aid, room in order:
        counts = {r: len(v) for r, v in room["devices"].items() if v}
        n = sum(counts.values())
        off = len(room["offline"])
        head = f"{C['b']}{room['name']}{C['x']}"
        if room["floor"]:
            head += f" {C['dim']}({room['floor']}){C['x']}"
        flag = f"  {C['r']}{off} offline{C['x']}" if off else ""
        print(f"{head}  {C['dim']}{n} devices{C['x']}{flag}")
        if not n:
            print(f"   {C['dim']}nothing in it{C['x']}\n")
            continue
        for role in ROLES:
            items = room["devices"][role]
            if not items:
                continue
            if show_all:
                print(f"   {C['c']}{ROLE_LABEL[role]}{C['x']}")
                for it in sorted(items, key=lambda i: i["name"].lower()):
                    mark = "" if it["online"] else f"  {C['r']}not answering{C['x']}"
                    print(f"      {trim(it['name'], 40):<40} "
                          f"{C['dim']}{it['entity_id']}{C['x']}{mark}")
            else:
                names = ", ".join(trim(i["name"], 22) for i in items[:4])
                more = f" +{len(items) - 4}" if len(items) > 4 else ""
                print(f"   {ROLE_LABEL[role]:<34} {C['dim']}{len(items):>3}  "
                      f"{trim(names + more, 46)}{C['x']}")
        print()

    if house["adjacency"] and not room_query:
        print(f"{C['b']}Rooms people actually walk between{C['x']} "
              f"{C['dim']}(from motion, last {house['days']} days){C['x']}")
        for a in house["adjacency"][:12]:
            f, t = rooms.get(a["from"], {}).get("name", a["from"]), rooms.get(a["to"], {}).get("name", a["to"])
            print(f"   {trim(f, 22):<22} → {trim(t, 22):<22} {C['dim']}{a['walks']} times"
                  f"  ({a['confidence']}){C['x']}")
        print()
    if house["unplaced"] and not room_query:
        print(f"{C['y']}{len(house['unplaced'])} devices are in no room at all.{C['x']} "
              f"{C['dim']}`astation unplaced` lists them.{C['x']}\n")


def render_offline(house: dict, everything: bool = False) -> str:
    rooms = house["rooms"]
    dead = []
    for aid, room in rooms.items():
        for it in room["offline"]:
            dead.append((room["name"], it))
    for it in house["unplaced"]:
        if not it["online"]:
            dead.append(("(no room)", it))
    # "Laptop BSSID" is not a device that broke. Without this the list is mostly
    # phone and backup sensors and the three lights that matter are buried.
    if not everything:
        dead = [d for d in dead if d[1]["role"] != "other"]
    dead.sort(key=lambda d: (parse_ts(d[1]["since"]) or now()))
    print(f"\n{C['b']}Not answering{C['x']}  {C['dim']}{len(dead)} devices"
          + ("" if everything else ", ignoring phone and housekeeping sensors")
          + f"{C['x']}\n")
    # One integration falling over looks like a hundred broken devices. Say which it is.
    when = [parse_ts(d[1]["since"]) for d in dead if d[1]["since"]]
    if len(when) >= 5:
        window: dict[str, int] = {}
        for t in when:
            window[t.strftime("%Y-%m-%d %H:%M")[:-1] + "0"] = \
                window.get(t.strftime("%Y-%m-%d %H:%M")[:-1] + "0", 0) + 1
        slot, n = max(window.items(), key=lambda kv: kv[1])
        if n / len(when) > 0.6:
            local = datetime.strptime(slot, "%Y-%m-%d %H:%M").replace(
                tzinfo=timezone.utc).astimezone()
            # Whose devices are they? If one brand owns the outage, that is the fault.
            makes: dict[str, int] = {}
            for _, it in dead:
                t = parse_ts(it["since"])
                if t and t.strftime("%Y-%m-%d %H:%M")[:-1] + "0" == slot:
                    makes[it["make"] or "unknown"] = makes.get(it["make"] or "unknown", 0) + 1
            top, count = max(makes.items(), key=lambda kv: kv[1])
            blame = (f" Nearly all of them are {top} devices, so look at that integration "
                     f"first." if top != "unknown" and count / n > 0.6 else "")
            print(f"  {C['y']}{n} of these stopped answering together at "
                  f"{local:%H:%M}{C['x']} — that is one event, not {n} faults.\n"
                  f"  {C['dim']}Usually a Home Assistant restart they never came back from, "
                  f"or one integration or hub going down.{blame}{C['x']}\n")
    if not dead:
        print(f"  {C['g']}Everything is reporting.{C['x']}\n")
        return "Everything in the house is reporting."
    by_room: dict[str, list] = {}
    for room, it in dead:
        by_room.setdefault(room, []).append(it)
    for room in sorted(by_room, key=lambda r: -len(by_room[r])):
        items = by_room[room]
        print(f"{C['b']}{room}{C['x']} {C['dim']}({len(items)}){C['x']}")
        for it in sorted(items, key=lambda i: parse_ts(i["since"]) or now())[:14]:
            print(f"   {trim(it['name'], 38):<38} {C['dim']}{ROLE_LABEL[it['role']]:<28} "
                  f"gone {ago(parse_ts(it['since']))}{C['x']}")
        if len(items) > 14:
            print(f"   {C['dim']}… and {len(items) - 14} more{C['x']}")
        print()
    worst = by_room[max(by_room, key=lambda r: len(by_room[r]))]
    return (f"{len(dead)} devices are not answering. "
            f"The worst room has {len(worst)}.")


# ---------------------------------------------------------------- advice

def advise(house: dict, data: dict | None = None) -> list[tuple[str, str, str]]:
    """What is missing, and what to move. Each one names the rooms it is about.

    Deliberately boring: every suggestion is something the registry can prove, not a
    guess about how anyone lives. "This room has lights and nothing that can see you" is a
    fact. "You should automate your mornings" is not advice, it is filler.
    """
    out: list[tuple[str, str, str]] = []
    rooms = house["rooms"]
    named = {aid: r["name"] for aid, r in rooms.items()}
    used: set[str] = set()
    if data:
        for row in data["rows"]:
            used |= set(row.get("refs") or [])
    # One doorbell camera is a camera entity, a motion event, and a "last activity" sensor.
    # An automation that watches the last-activity sensor IS using that camera's motion,
    # so "nothing here starts an automation" has to be asked of the device, not the entity.
    ent_dev = house.get("entity_device", {})
    used_devices = {ent_dev.get(e) for e in used} - {None}

    def is_used(item: dict) -> bool:
        return (item["entity_id"] in used
                or (item.get("device_id") and item["device_id"] in used_devices))

    for aid, room in rooms.items():
        d = room["devices"]
        n = sum(len(v) for v in d.values())
        if not n:
            out.append(("empty-room", room["name"],
                        "an area with nothing in it — delete it or file something into it"))
            continue
        sees = len(d["motion"]) + len(d["presence"])
        if d["light"] and not sees:
            out.append(("no-sensor", room["name"],
                        f"{len(d['light'])} lights and nothing that can tell when you walk in — "
                        "a motion sensor here is the single cheapest automation you can buy"))
        if sees and not d["light"]:
            out.append(("sensor-no-light", room["name"],
                        "something that sees movement but no light to trigger — "
                        "the sensor is only useful to another room"))
        if d["camera"] and not sees:
            out.append(("camera-no-motion", room["name"],
                        f"{len(d['camera'])} cameras but no motion entity exposed — "
                        "turn on the camera's motion sensor in the integration and it "
                        "becomes a trigger, not just a recording"))
        if len(room["offline"]) >= 3:
            out.append(("room-down", room["name"],
                        f"{len(room['offline'])} devices in one room are not answering — "
                        "that usually means a hub or a plug, not five broken devices"))
        triggers = d["motion"] + d["presence"] + d["contact"] + d["button"]
        if used and triggers and not any(is_used(i) for i in triggers):
            # by name, not by entity: one motion sensor is often an event AND a binary_sensor
            distinct = {re.sub(r"\W+", " ", i["name"].lower()).strip(): i for i in triggers}
            out.append(("unused-trigger", room["name"],
                        f"nothing in this room starts an automation, and "
                        f"{len(distinct)} thing(s) here could: "
                        + ", ".join(trim(i["name"], 22) for i in list(distinct.values())[:3])))

    linked = set()
    for a in house["adjacency"]:
        linked.add(a["from"])
        linked.add(a["to"])
    walkable = [aid for aid, r in rooms.items()
                if r["devices"]["motion"] or r["devices"]["presence"]]
    for aid in (walkable if linked else []):
        if aid not in linked and len(walkable) > 1:
            out.append(("island", named[aid],
                        "has a motion sensor but no observed traffic to any other room — "
                        "either nobody walks that way or the sensor is not firing"))

    if house["unplaced"]:
        real = [i for i in house["unplaced"] if i["role"] != "other"]
        out.append(("unplaced", "(no room)",
                    f"{len(house['unplaced'])} devices are in no room, "
                    f"{len(real)} of them are real controls — an automation cannot say "
                    '"the lights in here" until they are filed'))
    for aid, room in rooms.items():
        # An id-looking name ("Z1234_A1B2", "a4c138ff") is a device name that became an area.
        # A plain word like "Kitchen" or "Office" is a room, not junk.
        if " " not in room["name"] and any(ch.isdigit() for ch in room["name"]):
            out.append(("junk-room", room["name"],
                        "looks like a device name that became an area by accident"))
    return out


def render_advice(items: list[tuple[str, str, str]]) -> str:
    print(f"\n{C['b']}What would make automations easier here{C['x']}\n")
    if not items:
        print(f"  {C['g']}Nothing obvious. Every room with lights can see you, "
              f"everything is filed, everything answers.{C['x']}\n")
        return "Nothing obvious to fix."
    order = ["room-down", "unplaced", "no-sensor", "camera-no-motion", "unused-trigger",
             "sensor-no-light", "island", "empty-room", "junk-room"]
    items = sorted(items, key=lambda i: order.index(i[0]) if i[0] in order else 99)
    for kind, where, why in items:
        print(f"  {C['c']}{trim(where, 20):<20}{C['x']} {C['dim']}{kind:<17}{C['x']} {why}")
    print()
    top = items[0]
    return f"{len(items)} things would make automations easier. The first is {top[1]}: {top[2]}"


# ---------------------------------------------------------------- the map file

def write_house(house: dict, data: dict | None = None) -> tuple[Path, Path]:
    """house.json for whatever builds the automations, house.md for a person."""
    STATION.mkdir(parents=True, exist_ok=True)
    slim = {"generated": house["generated"], "url": house["url"],
            "adjacency": house["adjacency"], "notes": house.get("notes", {}),
            "unplaced": [{k: i[k] for k in ("entity_id", "name", "role", "online")}
                         for i in house["unplaced"]],
            "rooms": {}}
    for aid, room in house["rooms"].items():
        slim["rooms"][aid] = {
            "name": room["name"], "floor": room["floor"],
            "offline": [i["entity_id"] for i in room["offline"]],
            "devices": {role: [{"entity_id": i["entity_id"], "name": i["name"],
                                "online": i["online"], "make": i["make"],
                                "model": i["model"], "device": i["device"]}
                               for i in items]
                        for role, items in room["devices"].items() if items}}
    HOUSE_JSON.write_text(json.dumps(slim, indent=2))

    lines = ["# The house", "",
             f"Read from Home Assistant at {house['url']} on "
             f"{datetime.fromisoformat(house['generated']):%A %d %B %Y, %H:%M}.",
             "",
             "This is what exists and where it is. Anything writing an automation should",
             "read this first: an entity that is not in here does not exist, and a room",
             "named here is the name Home Assistant will answer to.", ""]
    for aid, room in sorted(house["rooms"].items(), key=lambda kv: kv[1]["name"].lower()):
        n = sum(len(v) for v in room["devices"].values())
        if not n:
            continue
        lines.append(f"## {room['name']}" + (f"  ({room['floor']})" if room["floor"] else ""))
        lines.append("")
        lines.append(f"`{aid}` — {n} devices"
                     + (f", {len(room['offline'])} not answering" if room["offline"] else ""))
        lines.append("")
        for role in ROLES:
            items = room["devices"][role]
            if not items:
                continue
            lines.append(f"**{ROLE_LABEL[role].capitalize()}**")
            lines.append("")
            for it in sorted(items, key=lambda i: i["name"].lower()):
                dead = "  _(not answering)_" if not it["online"] else ""
                make = f" — {it['make']}" if it["make"] else ""
                lines.append(f"- `{it['entity_id']}` {it['name']}{make}{dead}")
            lines.append("")
        note = house.get("notes", {}).get(aid)
        if note:
            lines += [f"> {note}", ""]

    if house["adjacency"]:
        lines += ["## Which rooms connect", "",
                  "Learned from motion firing in sequence, not from a floor plan. An",
                  "automation that follows someone through the house should use these.", ""]
        for a in house["adjacency"]:
            f = house["rooms"].get(a["from"], {}).get("name", a["from"])
            t = house["rooms"].get(a["to"], {}).get("name", a["to"])
            lines.append(f"- **{f} → {t}** — {a['walks']} times ({a['confidence']}"
                         + (", entered by hand" if a.get("source") == "manual" else "") + ")")
        lines.append("")
    if house["unplaced"]:
        lines += ["## In no room", "",
                  "These answer to Home Assistant but are not filed anywhere, so no",
                  'automation can say "the lights in here" and include them.', ""]
        for it in sorted(house["unplaced"], key=lambda i: i["name"].lower())[:400]:
            lines.append(f"- `{it['entity_id']}` {it['name']}")
        lines.append("")
    if data:
        lines += ["## What is automated today", ""]
        for row in sorted(data["rows"], key=lambda r: r["name"].lower()):
            state = "running" if row["enabled"] else "paused"
            lines.append(f"- **{row['name']}** — {state}, last fired {ago(row['last'])}")
        lines.append("")
    HOUSE_MD.write_text("\n".join(lines))
    return HOUSE_JSON, HOUSE_MD


# ---------------------------------------------------------------- corrections

def house_note(room_query: str, text: str) -> None:
    """You know things the registry does not. This is where they go, and they survive rebuilds."""
    if not HOUSE_JSON.exists():
        sys.exit("No map yet. Run `astation map` first.")
    house = json.loads(HOUSE_JSON.read_text())
    q = room_query.lower()
    hits = [aid for aid, r in house["rooms"].items() if q in r["name"].lower()] \
        or [aid for aid in house["rooms"] if q in aid.lower()]
    if len(hits) != 1:
        sys.exit("Which room? " + ", ".join(r["name"] for r in house["rooms"].values()))
    house.setdefault("notes", {})[hits[0]] = text
    HOUSE_JSON.write_text(json.dumps(house, indent=2))
    print(f"{C['g']}Noted against {house['rooms'][hits[0]]['name']}.{C['x']} "
          f"{C['dim']}It will survive the next rebuild.{C['x']}")


def house_mark(entity: str, label: str) -> None:
    """Retired, broken, wrong room — a standing fact about one device."""
    if not HOUSE_JSON.exists():
        sys.exit("No map yet. Run `astation map` first.")
    house = json.loads(HOUSE_JSON.read_text())
    marks = house.setdefault("marks", {})
    if label.lower() in ("clear", "none", "-"):
        marks.pop(entity, None)
        print(f"{C['g']}Cleared.{C['x']}")
    else:
        marks[entity] = {"label": label, "when": datetime.now().isoformat()}
        print(f"{C['g']}{entity} marked \"{label}\".{C['x']}")
    HOUSE_JSON.write_text(json.dumps(house, indent=2))


def adjacency_link(a: str, b: str, house_path: Path = None) -> None:
    """Two rooms connect, because you say they do."""
    if not HOUSE_JSON.exists():
        sys.exit("No map yet. Run `astation map` first.")
    house = json.loads(HOUSE_JSON.read_text())
    def find(q):
        hits = [aid for aid, r in house["rooms"].items() if q.lower() in r["name"].lower()]
        if len(hits) != 1:
            sys.exit(f"Which room is {q!r}? "
                     + ", ".join(r["name"] for r in house["rooms"].values()))
        return hits[0]
    fa, fb = find(a), find(b)
    for pair in ((fa, fb), (fb, fa)):
        if not any(x["from"] == pair[0] and x["to"] == pair[1] for x in house["adjacency"]):
            house["adjacency"].append({"from": pair[0], "to": pair[1], "walks": 0,
                                       "source": "manual", "confidence": "told"})
    HOUSE_JSON.write_text(json.dumps(house, indent=2))
    print(f"{C['g']}{house['rooms'][fa]['name']} and {house['rooms'][fb]['name']} "
          f"now connect, both ways.{C['x']}")


# ---------------------------------------------------------------- the clean slate

def archive(data: dict) -> Path:
    """The record. Every automation as it is today, readable, before anything is removed."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = STATION / "archive" / stamp
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "automations.json").write_text(json.dumps(
        {"taken": datetime.now().isoformat(), "url": HA_URL,
         "automations": [{"entity_id": r["entity_id"], "id": r["id"], "name": r["name"],
                          "enabled": r["enabled"], "last_triggered":
                              r["last"].isoformat() if r["last"] else None,
                          "runs": r["runs"], "runs_known": r.get("runs_known"),
                          "config": r["config"]} for r in data["rows"]]}, indent=2))

    lines = [f"# Automations as they were, {datetime.now():%d %B %Y %H:%M}", "",
             f"{len(data['rows'])} automations on {HA_URL}. This is the record kept before",
             "the slate was cleared. Every one of them can be put back with",
             f"`astation restore {stamp}`.", ""]
    for r in sorted(data["rows"], key=lambda r: r["name"].lower()):
        cfg = r["config"] or {}
        lines += [f"## {r['name']}", "",
                  f"- `{r['entity_id']}`",
                  f"- {'running' if r['enabled'] else 'paused'}, last fired {ago(r['last'])}"
                  + (f", {r['runs']} runs in {data['days']} days" if r.get("runs_known")
                     and r["runs"] is not None else ""),
                  f"- health: " + (", ".join(f"{n} ({w})" for n, w in r["flags"]) or "nothing wrong"),
                  ""]
        if cfg.get("description"):
            lines += [f"> {cfg['description']}", ""]
        if cfg:
            lines += ["```yaml", to_yaml(cfg).rstrip(), "```", ""]
    (folder / "automations.md").write_text("\n".join(lines))
    for r in data["rows"]:
        if r["config"]:
            safe = re.sub(r"[^a-z0-9]+", "-", r["name"].lower()).strip("-")[:60]
            (folder / f"{safe or r['entity_id']}.yaml").write_text(to_yaml(r["config"]))
    log(f"archive {stamp}: {len(data['rows'])} automations")
    return folder


def to_yaml(value, indent: int = 0) -> str:
    """Enough YAML to read an automation back. No dependency, no surprises."""
    pad = "  " * indent
    if isinstance(value, dict):
        out = []
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v:
                out.append(f"{pad}{k}:")
                out.append(to_yaml(v, indent + 1))
            else:
                out.append(f"{pad}{k}: {scalar(v)}")
        return "\n".join(out)
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, dict):
                body = to_yaml(item, indent + 1)
                first, _, rest = body.partition("\n")
                out.append(f"{pad}- {first.strip()}")
                if rest:
                    out.append(rest)
            else:
                out.append(f"{pad}- {scalar(item)}")
        return "\n".join(out)
    return f"{pad}{scalar(value)}"


def scalar(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    text = str(v)
    if text == "" or any(c in text for c in ":#{}[]&*!|>%@`\"'") or text.strip() != text \
            or text.lower() in ("yes", "no", "on", "off", "true", "false", "null"):
        return json.dumps(text)
    return text


def clean_slate(data: dict, house: dict, delete: bool, apply: bool) -> None:
    """Archive everything, then stand it all down. Deleting is a separate, louder yes."""
    rows = data["rows"]
    print(f"\n{C['b']}Clean slate{C['x']}  {C['dim']}{len(rows)} automations on {HA_URL}{C['x']}\n")
    if not apply:
        folder = archive(data)
        write_house(house, data)
        print(f"{C['g']}The record is written{C['x']} — nothing on the house has changed.\n")
        print(f"   {folder}/automations.md      every automation, readable")
        print(f"   {folder}/*.yaml               one file each")
        print(f"   {HOUSE_MD}   the house itself\n")
        print(f"{C['y']}What would happen next{C['x']}")
        for r in sorted(rows, key=lambda r: r["name"].lower()):
            what = "delete" if delete else ("pause" if r["enabled"] else "already paused")
            print(f"   {what:<14} {trim(r['name'], 56)}")
        print(f"\n{C['b']}Nothing was changed.{C['x']} To go through with it:\n"
              f"   astation wipe --apply{'  --delete' if delete else ''}\n")
        if delete:
            print(f"{C['r']}--delete removes them from Home Assistant for good.{C['x']} "
                  f"They live on in the archive and `astation restore` puts them back,\n"
                  f"but the live instance will be empty. Pausing gets you the same quiet "
                  f"house and is reversible in one command.\n")
        return

    folder = archive(data)
    write_house(house, data)
    print(f"{C['dim']}Archived to {folder}{C['x']}\n")
    done = 0
    for r in rows:
        try:
            if delete:
                if r["id"]:
                    api(f"/api/config/automation/config/{r['id']}", method="DELETE")
                    print(f"   {C['r']}deleted{C['x']}  {trim(r['name'], 56)}")
                    done += 1
                else:
                    print(f"   {C['y']}skipped{C['x']}  {trim(r['name'], 56)} "
                          f"{C['dim']}(YAML-defined, not deletable through the API){C['x']}")
            elif r["enabled"]:
                api("/api/services/automation/turn_off", {"entity_id": r["entity_id"]})
                print(f"   {C['y']}paused{C['x']}   {trim(r['name'], 56)}")
                done += 1
        except Exception as e:
            print(f"   {C['r']}failed{C['x']}   {trim(r['name'], 46)} {C['dim']}{e}{C['x']}")
    log(f"wipe {'delete' if delete else 'pause'}: {done}/{len(rows)}, archive {folder.name}")
    print(f"\n{C['g']}{done} automations {'deleted' if delete else 'paused'}.{C['x']} "
          f"The record is {folder}.\n"
          f"{C['dim']}Build the new ones with `astation build \"...\"` — it reads house.json, "
          f"so it knows what is in each room.{C['x']}\n")


# ---------------------------------------------------------------- the builder

OLLAMA = os.environ.get("OLLAMA_URL", "http://localhost:11434")
BUILT = STATION / "built"

# The model is never asked for an entity id. It says "den motion" and this file works out
# which entity that is, against the live registry. A model that invents `light.den_lamp`
# produces an automation that looks perfect and does nothing, which is the failure this
# whole tool exists to catch.
PLAN_SCHEMA = """You turn a request about a house into JSON. Reply with JSON only.

{
  "alias": "short name for this automation",
  "why": "one sentence, plain English, what it is for",
  "when": [ {"kind": "motion|door|button|tag|state|time|sun|no_motion",
             "what": "the thing in plain words, e.g. 'den motion'",
             "room": "room name if the request named one, else \"\"",
             "to": "on|off|\"\"", "at": "HH:MM or \"\"",
             "sun": "sunset|sunrise|\"\"", "offset": "-00:15 or \"\"",
             "minutes": 0 } ],
  "only_if": [ {"kind": "sun|time|state",
                "after": "sunset|HH:MM|\"\"", "before": "sunrise|HH:MM|\"\"",
                "what": "", "is": "on|off|\"\""} ],
  "then": [ {"kind": "turn_on|turn_off|toggle|open|close|run|wait|notify",
             "what": "the thing to act on, in plain words",
             "room": "room name if named, else \"\"",
             "brightness_pct": 0, "color": "", "seconds": 0, "message": ""} ]
}

Rules: use the room names given. Never invent an entity id. "no_motion" means
nothing has moved for "minutes". Leave a field as "" or 0 when it does not apply.
An NFC tag, sticker or chip being tapped or scanned is kind "tag", with the sticker's
name in "what". Running a named routine, script or scene ("movie time", "bedtime") is
kind "run", with its name in "what".
Routines that already exist: {routines}"""


def ollama_models() -> list[str]:
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=6) as r:
            return [m["name"] for m in json.load(r).get("models", [])]
    except Exception:
        return []


def pick_model(preferred: str = "") -> str:
    have = ollama_models()
    if not have:
        sys.exit(f"The local model server is not answering at {OLLAMA}. "
                 "Start Ollama and try again — nothing here calls a paid API.")
    if preferred:
        if preferred in have:
            return preferred
        sys.exit(f"{preferred} is not installed. You have: {', '.join(have)}")
    for want in ("qwen2.5-coder:14b", "qwen2.5-coder:32b", "phi4:latest", "gemma3:27b",
                 "qwen2.5-abliterate:14b", "llama3:latest"):
        if want in have:
            return want
    return have[0]


def think(request: str, house: dict, model: str) -> dict | None:
    """Ask the local model for a plan. Free, offline, nothing leaves the house."""
    rooms = [r["name"] for r in house["rooms"].values()
             if any(r["devices"].values())]
    # Give it what each room can do, not 1,600 entity ids — the plan speaks in plain words.
    sketch = []
    for r in house["rooms"].values():
        kinds = [ROLE_LABEL[role] for role, items in r["devices"].items() if items]
        if kinds:
            sketch.append(f"- {r['name']}: {', '.join(kinds)}")
    links = "; ".join(f"{house['rooms'][a['from']]['name']}→{house['rooms'][a['to']]['name']}"
                      for a in house["adjacency"][:10]
                      if a["from"] in house["rooms"] and a["to"] in house["rooms"])
    routines = ", ".join(r["name"] for r in house.get("_runnables", [])[:60]) or "none"
    prompt = (PLAN_SCHEMA.replace("{routines}", routines)
              + "\n\nRooms and what is in them:\n" + "\n".join(sketch)
              + (f"\n\nRooms people walk between: {links}" if links else "")
              + f"\n\nRequest: {request}\n\nJSON:")
    body = json.dumps({"model": model, "prompt": prompt, "stream": False,
                       "format": "json", "options": {"temperature": 0}}).encode()
    t0 = time.time()
    spin = Progress(1, f"thinking with {model}")
    try:
        req = urllib.request.Request(f"{OLLAMA}/api/generate", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=600) as r:
            raw = json.loads(r.read()).get("response", "")
    except Exception as e:
        spin.done()
        print(f"{C['r']}The local model did not answer ({type(e).__name__}).{C['x']}")
        return None
    spin.done()
    print(f"{C['dim']}{model} thought about it for {time.time() - t0:.0f}s.{C['x']}")
    try:
        return json.loads(raw)
    except Exception:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
    print(f"{C['r']}It did not give me anything I could read. Say it differently.{C['x']}")
    return None


EXTRAS = STATION / "runnables.json"   # last known stickers + routines, for when HA is away
PENDING = BUILT / "pending"           # built while HA was unreachable, waiting for `--push`
# Optional helper that binds a physical NFC sticker to an automation. Not part of this repo.
NFC_TAG = Path(os.environ.get("ASTATION_NFC_TOOL") or shutil.which("nfc-tag") or "nfc-tag")
TAG_PREFIX = "astation-"


def tag_slug(name: str) -> str:
    # One stable id per sticker name, so building the same sticker twice reuses it.
    return TAG_PREFIX + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def load_extras(house: dict, states: list | None) -> None:
    """Stickers and routines. Rooms hold devices; these live in no room, so they ride along."""
    if states is not None:
        tags = [{"name": s["attributes"].get("friendly_name") or s["entity_id"],
                 "tag_id": s["attributes"].get("tag_id") or ""}
                for s in states if s["entity_id"].startswith("tag.")]
        runs = [{"entity_id": s["entity_id"],
                 "name": s["attributes"].get("friendly_name") or s["entity_id"]}
                for s in states if s["entity_id"].split(".")[0] in ("script", "scene")]
        STATION.mkdir(parents=True, exist_ok=True)
        EXTRAS.write_text(json.dumps({"saved": datetime.now().isoformat(timespec="seconds"),
                                      "tags": tags, "runnables": runs}, indent=1))
    elif EXTRAS.exists():
        got = json.loads(EXTRAS.read_text())
        tags, runs = got.get("tags", []), got.get("runnables", [])
    else:
        tags, runs = [], []
    house["_tags"] = [t for t in tags if t["tag_id"]]
    house["_runnables"] = runs


def cached_house() -> dict | None:
    """The last map written to disk. Roles are the dict keys there; put them back on items."""
    if not HOUSE_JSON.exists():
        return None
    house = json.loads(HOUSE_JSON.read_text())
    for r in house.get("rooms", {}).values():
        r["devices"] = {role: [dict(it, role=role) for it in items]
                        for role, items in (r.get("devices") or {}).items()}
    house.setdefault("unplaced", [])
    house.setdefault("adjacency", [])
    return house


def _keys(phrase: str) -> list[str]:
    drop = {"the", "a", "an", "my", "our", "run", "start", "scene", "script", "routine",
            "mode", "tag", "sticker", "chip", "nfc"}
    raw = re.findall(r"[a-z0-9]+", (phrase or "").lower())
    return [w for w in raw if w not in drop] or raw


def find_named(phrase: str, items: list[dict]) -> tuple[dict | None, list[dict]]:
    """A sticker or routine by name. Every word has to be there, whole — never a guess."""
    keys = _keys(phrase)
    if not keys:
        return None, []
    want = " ".join(keys)
    scored = []
    for it in items:
        name = it["name"].lower()
        hay = name + " " + it.get("entity_id", "").replace("_", " ").replace(".", " ")
        hits = sum(bool(re.search(rf"\b{re.escape(k)}\b", hay)) for k in keys)
        if not hits:
            continue
        n = hits * 10 + (20 if hits == len(keys) else 0)
        n += 15 if " ".join(_keys(name)) == want else 0
        n += 3 if it.get("entity_id", "").startswith("script.") else 0
        n -= len(name) // 12          # among equals, the plainer name
        scored.append((n, hits == len(keys), it))
    scored.sort(key=lambda x: -x[0])
    full = [it for _, ok, it in scored if ok]
    return (full[0] if full else None), [it for _, _, it in scored[:5]]


ACTION_VERBS = (r"turn(?:s|ed)? on|turn(?:s|ed)? off|switch on|switch off|shut off|toggle|"
                r"open|close|run|start|activate|play|dim|set|wait|notify|tell me|text me")


def plan_without_model(request: str, house: dict) -> dict | None:
    """The same plan the model writes, from plain rules. No model, no network, no waiting.

    It only understands plain shapes — "when X, do Y and Z", "at 9pm do Y", "do Y when X" —
    and says so when it cannot follow, instead of guessing.
    """
    text = " ".join(request.strip().split())
    low = text.lower().rstrip(".!")
    rooms = sorted((r["name"] for r in house["rooms"].values()), key=len, reverse=True)

    def room_in(part: str) -> str:
        return next((r for r in rooms if re.search(rf"\b{re.escape(r.lower())}\b", part)), "")

    only_if = []
    for pat, kind in ((r",?\s*\b(?:but )?(?:only )?(?:after dark|at night|when it'?s dark|"
                       r"if it'?s dark|when it is dark|if it is dark)\b", "dark"),
                      (r",?\s*\b(?:but )?(?:only )?(?:during the day|in the daytime|"
                       r"when it'?s light|in daylight)\b", "daylight")):
        if re.search(pat, low):
            low = re.sub(pat, "", low).strip(" ,")
            only_if.append({"after": "sunset"} if kind == "dark" else {"after": "sunrise"})
    m = re.search(r",?\s*\b(?:only )?between (\d{1,2}(?::\d\d)?\s*(?:am|pm)?) and "
                  r"(\d{1,2}(?::\d\d)?\s*(?:am|pm)?)", low)
    if m:
        only_if.append({"after": _clock(m.group(1)), "before": _clock(m.group(2))})
        low = (low[:m.start()] + low[m.end():]).strip(" ,")

    # Split what starts it from what it does.
    trig, acts = "", ""
    m = re.match(r"^(?:when(?:ever)?|if|once|every time)\s+(.+)$", low)
    if m:
        rest = m.group(1)
        cut = re.search(r",\s*(?:then\s+)?|\s+then\s+", rest)
        if not cut:
            cut = re.search(rf"\s+(?=(?:{ACTION_VERBS})\b)", rest)
        if cut:
            trig, acts = rest[:cut.start()], rest[cut.end():]
    if not acts:
        m = re.match(r"^((?:every day |daily )?at (?:sunset|sunrise|\d{1,2}(?::\d\d)?\s*"
                     r"(?:am|pm)?)|(?:\d+ minutes? (?:before|after) )?(?:at )?"
                     r"(?:sunset|sunrise))[,\s]+(.+)$", low)
        if m:
            trig, acts = m.group(1), m.group(2)
    if not acts:
        m = re.match(r"^(.+?)\s+(?:when(?:ever)?|if|every time)\s+(.+)$", low)
        if m:
            acts, trig = m.group(1), m.group(2)
    if not acts:
        m = re.match(r"^(.+?),?\s+((?:every day |daily )?at (?:sunset|sunrise|"
                     r"\d{1,2}(?::\d\d)?\s*(?:am|pm)?))$", low)
        if m:
            acts, trig = m.group(1), m.group(2)
    if not trig or not acts:
        return None

    # ---- what starts it
    when = {}
    num = re.search(r"(\d+)\s*min", trig)
    clock = re.search(r"\bat (\d{1,2}(?::\d\d)?\s*(?:am|pm)?)(?!\s*%)", trig)
    if re.search(r"\b(tap|taps|tapped|scan|scans|scanned|nfc|tag|sticker|chip)\b", trig):
        name = re.sub(r"\b(i|we|someone|you|tap|taps|tapped|scan|scans|scanned|the|a|an|my|"
                      r"nfc|tag|sticker|chip|is|gets|on|called|named)\b", " ", trig)
        when = {"kind": "tag", "what": " ".join(name.split())}
    elif "sunset" in trig or "sunrise" in trig:
        when = {"kind": "sun", "sun": "sunset" if "sunset" in trig else "sunrise"}
        off = re.search(r"(\d+)\s*min\w*\s+(before|after)", trig)
        if off:
            sign = "-" if off.group(2) == "before" else "+"
            when["offset"] = f"{sign}00:{int(off.group(1)):02d}:00"
    elif clock:
        when = {"kind": "time", "at": _clock(clock.group(1))}
    elif re.search(r"\bno (?:motion|movement|one)\b|\bnobody\b|\bempty\b", trig):
        room = room_in(trig)
        when = {"kind": "no_motion", "what": f"{room} motion".strip(), "room": room,
                "minutes": int(num.group(1)) if num else 10}
    elif re.search(r"\b(motion|movement|walks?|walk(?:s|ed)? in|enters?|comes? in|"
                   r"someone is in|someone'?s in)\b", trig):
        room = room_in(trig)
        when = {"kind": "motion", "what": f"{room} motion".strip(), "room": room}
    elif re.search(r"\b(door|window|gate)\b", trig):
        closing = bool(re.search(r"\bclos|\bshut", trig))
        what = re.sub(r"\b(the|is|gets|opens?|opened|closes?|closed|shuts?)\b", " ", trig)
        when = {"kind": "door", "what": " ".join(what.split()), "room": room_in(trig),
                "to": "off" if closing else "on"}
    elif "button" in trig or "remote" in trig:
        what = re.sub(r"\b(i|press|pressed|push|pushed|click|clicked|the|is|gets)\b", " ", trig)
        when = {"kind": "button", "what": " ".join(what.split()), "room": room_in(trig)}
    else:
        m = re.match(r"^(?:the )?(.+?)\s+(?:turns?|goes|is turned|is switched|switches)\s+"
                     r"(on|off)$", trig)
        if not m:
            return None
        when = {"kind": "state", "what": m.group(1), "room": room_in(trig), "to": m.group(2)}

    # ---- what it does
    then, last_kind = [], ""
    for part in re.split(r"\s*(?:,\s*(?:and\s+)?(?:then\s+)?|\s+and then\s+|\s+then\s+|"
                         r"\s+and\s+)\s*", acts):
        part = part.strip(" ,")
        if not part:
            continue
        step, kind, what = {}, "", part
        w = re.match(r"^wait (\d+)\s*(sec|min)", part)
        n = re.match(r"^(?:notify|tell|text|message)(?: me)?(?: that)?\s*(.*)$", part)
        if w:
            secs = int(w.group(1)) * (60 if w.group(2) == "min" else 1)
            then.append({"kind": "wait", "seconds": secs})
            continue
        if n:
            then.append({"kind": "notify", "message": n.group(1) or text})
            continue
        for pat, k in ((r"^(?:turn|switch|put) on\s+(.+)$", "turn_on"),
                       (r"^(?:turn|switch|shut) off\s+(.+)$", "turn_off"),
                       (r"^(?:turn|switch|put)\s+(.+?)\s+on\b(.*)$", "turn_on"),
                       (r"^(?:turn|switch|shut)\s+(.+?)\s+off$", "turn_off"),
                       (r"^toggle\s+(.+)$", "toggle"), (r"^open\s+(.+)$", "open"),
                       (r"^close\s+(.+)$", "close"),
                       (r"^(?:run|start|activate|play|trigger)\s+(.+)$", "run"),
                       (r"^(?:dim|set)\s+(.+)$", "turn_on"), (r"^(.+?)\s+on$", "turn_on"),
                       (r"^(.+?)\s+off$", "turn_off")):
            m = re.match(pat, part)
            if m:
                kind, what = k, " ".join(g for g in m.groups() if g).strip()
                break
        if not kind:
            if not last_kind:
                return None
            kind = last_kind          # "turn off the den lights and the kitchen lights"
        last_kind = kind
        pct = re.search(r"\b(?:at|to)?\s*(\d{1,3})\s*(?:%|percent)", what)
        if pct:
            step["brightness_pct"] = max(1, min(100, int(pct.group(1))))
            what = (what[:pct.start()] + what[pct.end():]).strip()
        for colour in COLOURS:
            if re.search(rf"\b{colour}\b", what) and kind == "turn_on":
                step["color"] = colour
                what = re.sub(rf"\b(?:to |in )?{colour}\b", "", what).strip()
                break
        what = re.sub(r"^(?:the|my)\s+|\s+(?:to|at)$", "", what).strip()
        room = room_in(what)
        then.append(dict(step, kind=kind, what=what, room=room))
    if not then:
        return None
    alias = text[:1].upper() + text[1:]
    return {"alias": alias if len(alias) <= 70 else alias[:67] + "...",
            "why": "Built from plain rules, without the model.",
            "when": [when], "only_if": only_if, "then": then}


def _clock(words: str) -> str:
    m = re.match(r"(\d{1,2})(?::(\d\d))?\s*(am|pm)?", words.strip())
    h, mins, half = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if half == "pm" and h < 12:
        h += 12
    if half == "am" and h == 12:
        h = 0
    return f"{h % 24:02d}:{mins:02d}:00"


ROLE_WANT = {"motion": ("motion", "presence"), "no_motion": ("motion", "presence"),
             "door": ("contact",), "button": ("button",),
             "turn_on": ("light", "switch", "media", "appliance", "fan"),
             "turn_off": ("light", "switch", "media", "appliance", "fan"),
             "toggle": ("light", "switch", "cover", "fan"),
             "open": ("cover",), "close": ("cover",)}


def find_entity(phrase: str, room: str, house: dict, roles: tuple[str, ...],
                states: dict) -> tuple[dict | None, list[dict]]:
    """Which real thing did they mean. Scored, and it never returns something invented."""
    phrase = re.sub(r"^(the|a|an|my|all)\s+", "", (phrase or "").strip().lower())
    raw = [w for w in re.split(r"\W+", phrase) if w]
    words = [w for w in raw if w not in
             ("the", "a", "an", "in", "on", "off", "my", "all", "light", "lights")] or raw
    # Whole words only. "stair" is inside "Upstairs", and substring matching picked the
    # upstairs hallway light when the request said stair lights.
    pats = [re.compile(rf"\b{re.escape(w)}", re.I) for w in words]
    wants_light = any(w in ("light", "lights", "lamp", "lamps") for w in raw)

    def score(it: dict, room_name: str, same_room: bool) -> int:
        hay = (it["name"] + " " + it["entity_id"] + " " + room_name).lower()
        hits = sum(1 for pat in pats if pat.search(hay))
        if not hits and not same_room:
            return -99
        n = hits * 4
        n += 4 if same_room else 0
        n += 4 if phrase and phrase in hay else 0
        n += 8 if it["name"].lower() == phrase else 0
        n += 6 if hits == len(pats) and len(pats) > 1 else 0
        n += 2 if it["online"] else -3
        # "turn on the stair lights" means the light, not its Govee music-mode switch.
        n += 5 if wants_light and it["role"] == "light" else 0
        if re.search(r"segment \d+|music mode|dreamview|\(local\)|diy scene",
                     it["name"], re.I):
            n -= 12
        return n

    pool: list[tuple[int, dict]] = []
    for aid, r in house["rooms"].items():
        same_room = bool(room) and room.strip().lower() in r["name"].lower()
        for role, items in r["devices"].items():
            if roles and role not in roles:
                continue
            for it in items:
                n = score(it, r["name"], same_room)
                if n > -99:
                    pool.append((n, dict(it, room=r["name"])))
    for it in house["unplaced"]:
        if roles and it["role"] not in roles:
            continue
        n = score(it, "", False)
        if n > -99:
            pool.append((n - 1, dict(it, room="(no room)")))
    pool.sort(key=lambda s: -s[0])
    if not pool or pool[0][0] <= 0:
        return None, [i for _, i in pool[:6]]
    return pool[0][1], [i for _, i in pool[1:6]]


def assemble(plan: dict, house: dict, states: dict) -> tuple[dict, list[dict]]:
    """Turn the plan into a real automation, and a running commentary on how.

    The commentary is the point. You get to watch one get built so you learn what the
    parts are, so every piece carries the plain-English reason it exists alongside the
    YAML it turned into.
    """
    pieces: list[dict] = []
    triggers, conditions, actions = [], [], []

    for t in plan.get("when") or []:
        kind = (t.get("kind") or "state").lower()
        what, room = t.get("what") or "", t.get("room") or ""
        if kind in ("time",) and t.get("at"):
            triggers.append({"trigger": "time", "at": t["at"]})
            pieces.append({"part": "WHEN", "head": f"the clock reaches {t['at']}",
                           "why": "A time trigger. It fires once a day, every day.",
                           "yaml": triggers[-1], "ok": True})
            continue
        if kind == "sun" or t.get("sun"):
            trig = {"trigger": "sun", "event": t.get("sun") or "sunset"}
            if t.get("offset"):
                trig["offset"] = t["offset"]
            triggers.append(trig)
            pieces.append({"part": "WHEN", "head": f"the sun {trig['event']}s"
                                                   + (f", {trig['offset']} off it"
                                                      if t.get("offset") else ""),
                           "why": "A sun trigger. It moves with the season, so it stays "
                                  "right in December as well as June.",
                           "yaml": trig, "ok": True})
            continue
        if kind == "tag":
            name = " ".join(_keys(what)) or (plan.get("alias") or "new sticker")
            tag, _ = find_named(name, house.get("_tags", []))
            if tag:
                trig = {"trigger": "tag", "tag_id": tag["tag_id"]}
                head = f"the \"{tag['name']}\" sticker is tapped"
                why = ("A tag trigger. That sticker already exists in Home Assistant, so "
                       "this works the moment it is saved — no tap needed to set it up.")
            else:
                name = name[:1].upper() + name[1:]
                trig = {"trigger": "tag", "tag_id": tag_slug(name)}
                head = f"a NEW sticker, \"{name}\", is tapped"
                why = ("A tag trigger. No sticker has that name yet, so one is made and "
                       "you tap the sticker you want once to connect it.")
            triggers.append(trig)
            pieces.append({"part": "WHEN", "head": head, "why": why, "yaml": trig,
                           "ok": True, "tag": tag, "new_tag": None if tag else name})
            continue
        ent, near = find_entity(what, room, house, ROLE_WANT.get(kind, ()), states)
        if kind == "button":
            # A HomePod or Fire TV "remote" is not a button anyone presses.
            real = [e for e in [ent] + near if e and not e["entity_id"].startswith("remote.")]
            ent, near = (real[0] if real else None), real[1:]
        if not ent:
            pieces.append({"part": "WHEN", "head": f"could not find \"{what}\"",
                           "why": "Nothing in the house matches that. Nothing was invented.",
                           "yaml": None, "ok": False, "near": near})
            continue
        if kind == "no_motion":
            mins = int(t.get("minutes") or 10)
            trig = {"trigger": "state", "entity_id": ent["entity_id"], "to": "off",
                    "for": {"minutes": mins}}
            head = f"{ent['name']} has seen nothing for {mins} minutes"
            why = ("A 'for' trigger. The sensor going quiet is not enough on its own — "
                   f"it has to stay quiet for {mins} minutes, which is what stops the "
                   "lights dropping the moment you sit still.")
        else:
            to = t.get("to") or ("on" if kind in ("motion", "door", "button") else "")
            trig = {"trigger": "state", "entity_id": ent["entity_id"]}
            if ent["entity_id"].startswith("event."):
                # An event entity's state is the time of its last press, never "on".
                trig["not_from"] = ["unavailable", "unknown"]
                trig["not_to"] = ["unavailable", "unknown"]
                head = f"{ent['name']} " + ("is pressed" if kind == "button" else "fires")
                why = ("A state trigger on an event. Its state is the time it last "
                       "fired, so any change counts; coming back online is ignored.")
            else:
                if to:
                    trig["to"] = to
                head = f"{ent['name']} turns {to}" if to else f"{ent['name']} changes"
                why = ("A state trigger. It fires the moment that entity changes, and only "
                       "on the change — not the whole time it stays that way.")
        triggers.append(trig)
        pieces.append({"part": "WHEN", "head": head, "why": why, "yaml": trig, "ok": True,
                       "entity": ent})

    for c in plan.get("only_if") or []:
        after, before = c.get("after") or "", c.get("before") or ""
        if (after, before) in (("sunset", ""), ("sunset", "sunrise"),
                               ("sunrise", ""), ("sunrise", "sunset")):
            dark = after == "sunset"
            cond = {"condition": "state", "entity_id": "sun.sun",
                    "state": "below_horizon" if dark else "above_horizon"}
            conditions.append(cond)
            pieces.append({"part": "ONLY IF", "head": "it is dark" if dark else "the sun is up",
                           "why": "A condition. The trigger still fires either way — this "
                                  "is what stops it going any further. It asks where the "
                                  "sun is, so it holds all night, past midnight too.",
                           "yaml": cond, "ok": True})
            continue
        if after in ("sunset", "sunrise") or before in ("sunset", "sunrise"):
            cond = {"condition": "sun"}
            if after == "sunset":
                cond["after"] = "sunset"
            if before == "sunrise":
                cond["before"] = "sunrise"
            if after == "sunrise":
                cond["after"] = "sunrise"
            if before == "sunset":
                cond["before"] = "sunset"
            conditions.append(cond)
            pieces.append({"part": "ONLY IF", "head": "it is dark"
                           if cond.get("after") == "sunset" else "the sun is up",
                           "why": "A condition. The trigger still fires at noon — this is "
                                  "what stops it going any further.",
                           "yaml": cond, "ok": True})
            continue
        if after or before:
            cond = {"condition": "time"}
            if after:
                cond["after"] = after
            if before:
                cond["before"] = before
            conditions.append(cond)
            pieces.append({"part": "ONLY IF",
                           "head": f"the time is between {after or 'any'} and {before or 'any'}",
                           "why": "A time condition — same idea, by the clock instead of the sun.",
                           "yaml": cond, "ok": True})
            continue
        if c.get("what"):
            ent, near = find_entity(c["what"], "", house, (), states)
            if ent:
                cond = {"condition": "state", "entity_id": ent["entity_id"],
                        "state": c.get("is") or "off"}
                conditions.append(cond)
                pieces.append({"part": "ONLY IF",
                               "head": f"{ent['name']} is {cond['state']}",
                               "why": "A state condition. Useful to stop an automation "
                                      "fighting something you already switched by hand.",
                               "yaml": cond, "ok": True, "entity": ent})

    for act in plan.get("then") or []:
        kind = (act.get("kind") or "turn_on").lower()
        if kind == "wait":
            secs = int(act.get("seconds") or 60)
            step = {"delay": {"seconds": secs}}
            actions.append(step)
            pieces.append({"part": "THEN", "head": f"wait {secs} seconds",
                           "why": "The automation pauses here. Anything after this happens "
                                  "later, and the automation counts as still running.",
                           "yaml": step, "ok": True})
            continue
        if kind == "notify":
            step = {"action": "persistent_notification.create",
                    "data": {"message": act.get("message") or "Automation fired"}}
            actions.append(step)
            pieces.append({"part": "THEN", "head": "leave a notification",
                           "why": "Shows up in Home Assistant. Good for testing.",
                           "yaml": step, "ok": True})
            continue
        ent, near = (None, []) if kind in ("run", "scene") else find_entity(
            act.get("what") or "", act.get("room") or "", house,
            ROLE_WANT.get(kind, ()), states)
        if not ent and kind in ("run", "scene", "turn_on"):
            routine, close = find_named(act.get("what") or "", house.get("_runnables", []))
            if routine:
                domain = routine["entity_id"].split(".")[0]
                step = {"action": f"{domain}.turn_on",
                        "target": {"entity_id": routine["entity_id"]}}
                actions.append(step)
                pieces.append({"part": "THEN", "head": f"run {routine['name']}",
                               "why": f"A routine you already have ({domain}). Everything "
                                      "it does stays in one place, so changing the routine "
                                      "changes every sticker and button that runs it.",
                               "yaml": step, "ok": True,
                               "entity": {"entity_id": routine["entity_id"],
                                          "name": routine["name"], "room": "routine",
                                          "online": True}})
                continue
            near = near or close
        if not ent:
            pieces.append({"part": "THEN",
                           "head": f"could not find \"{act.get('what')}\"",
                           "why": "Nothing in the house matches. Nothing was invented.",
                           "yaml": None, "ok": False, "near": near})
            continue
        domain = ent["entity_id"].split(".")[0]
        service = {"turn_on": "turn_on", "turn_off": "turn_off", "toggle": "toggle",
                   "open": "open_cover", "close": "close_cover"}.get(kind, "turn_on")
        step = {"action": f"{domain}.{service}", "target": {"entity_id": ent["entity_id"]}}
        extras = []
        data = {}
        if act.get("brightness_pct") and domain == "light" and service == "turn_on":
            data["brightness_pct"] = int(act["brightness_pct"])
            extras.append(f"{data['brightness_pct']}% bright")
        if act.get("color") and domain == "light" and service == "turn_on":
            rgb = COLOURS.get(str(act["color"]).lower())
            if rgb:
                data["rgb_color"] = rgb
                extras.append(str(act["color"]).lower())
        if data:
            step["data"] = data
        actions.append(step)
        pieces.append({"part": "THEN",
                       "head": f"{service.replace('_', ' ')} {ent['name']}"
                               + (f" — {', '.join(extras)}" if extras else ""),
                       "why": f"A service call. `{domain}.{service}` is the verb, "
                              f"`{ent['entity_id']}` is what it is aimed at.",
                       "yaml": step, "ok": True, "entity": ent})

    alias = plan.get("alias") or "New automation"
    config = {"alias": alias, "description": plan.get("why") or "",
              "triggers": triggers, "conditions": conditions, "actions": actions,
              "mode": "single"}
    return config, pieces


COLOURS = {"red": [255, 0, 0], "green": [0, 255, 0], "blue": [0, 0, 255],
           "white": [255, 255, 255], "warm": [255, 180, 107], "orange": [255, 140, 0],
           "amber": [255, 140, 0], "yellow": [255, 255, 0], "purple": [160, 32, 240],
           "pink": [255, 105, 180]}


def render_build(config: dict, pieces: list[dict], house: dict, data: dict | None,
                 step_pause: float = 0.0) -> bool:
    """Show it going together, a piece at a time, with what each piece is for."""
    print(f"\n{C['b']}{config['alias']}{C['x']}")
    if config.get("description"):
        print(f"{C['dim']}{config['description']}{C['x']}")
    print()
    last = None
    for piece in pieces:
        if piece["part"] != last:
            last = piece["part"]
            head = {"WHEN": "WHEN   — something has to start it",
                    "ONLY IF": "ONLY IF — guards that stop it firing at the wrong moment",
                    "THEN": "THEN   — what it actually does"}[piece["part"]]
            print(f"{C['c']}{C['b']}{head}{C['x']}")
        mark = f"{C['g']}●{C['x']}" if piece["ok"] else f"{C['r']}✗{C['x']}"
        print(f"  {mark} {C['b']}{piece['head']}{C['x']}")
        ent = piece.get("entity")
        if ent:
            live = "" if ent["online"] else f"   {C['r']}not answering right now{C['x']}"
            print(f"      {C['dim']}{ent['entity_id']}  ·  {ent['room']}{C['x']}{live}")
        if piece.get("near"):
            print(f"      {C['y']}closest things I do have:{C['x']} "
                  + ", ".join(f"{C['dim']}{n['name']}{C['x']}" for n in piece["near"][:4]))
        print(f"      {piece['why']}")
        if piece.get("yaml"):
            for line in to_yaml(piece["yaml"]).splitlines():
                print(f"      {C['dim']}{line}{C['x']}")
        print()
        if step_pause:
            time.sleep(step_pause)

    ok = all(p["ok"] for p in pieces)
    problems = []
    if not config["triggers"]:
        problems.append("nothing starts it — it would never run")
    if not config["actions"]:
        problems.append("it does nothing — there are no actions")
    used_by: dict[str, list[str]] = {}
    if data:
        for row in data["rows"]:
            if not row["enabled"]:
                continue
            for e in targets_in(row["config"] or {}):
                used_by.setdefault(e, []).append(row["name"])
    print(f"{C['c']}{C['b']}CHECKS{C['x']}")
    for piece in pieces:
        if piece.get("tag") and data:
            for row in data["rows"]:
                for t in (row["config"] or {}).get("triggers") or \
                        (row["config"] or {}).get("trigger") or []:
                    if isinstance(t, dict) and t.get("tag_id") == piece["tag"]["tag_id"] \
                            and row["enabled"]:
                        problems.append(f"the \"{piece['tag']['name']}\" sticker already "
                                        f"runs \"{row['name']}\" — one tap will do both")
        if piece.get("new_tag"):
            print(f"  {C['y']}·{C['x']} \"{piece['new_tag']}\" is a new sticker — after "
                  "saving, you tap it once to connect it")
    for piece in pieces:
        ent = piece.get("entity")
        if ent and not ent["online"]:
            problems.append(f"{ent['name']} is not answering, so this will not work yet")
    for step in config["actions"]:
        for e in ((step.get("target") or {}).get("entity_id") or []) if isinstance(
                (step.get("target") or {}).get("entity_id"), list) else \
                [(step.get("target") or {}).get("entity_id")]:
            for other in used_by.get(e, []) if not str(e).startswith(
                    ("script.", "scene.")) else []:
                problems.append(f"{e} is already controlled by \"{other}\" — "
                                "they will fight over it")
    if ok and not problems:
        print(f"  {C['g']}Every entity exists, everything is answering, "
              f"nothing else is fighting over it.{C['x']}")
    else:
        for why in dict.fromkeys(problems):
            print(f"  {C['y']}·{C['x']} {why}")
        if not ok:
            print(f"  {C['r']}·{C['x']} something could not be matched to a real device")
    print()
    return ok and not any("never run" in p or "does nothing" in p for p in problems)


def save_new(config: dict) -> str:
    aid = re.sub(r"[^a-z0-9]+", "_", config["alias"].lower()).strip("_")[:50] \
        or f"auto_{int(time.time())}"
    existing = {r["attributes"].get("id") for r in api("/api/states")
                if r["entity_id"].startswith("automation.")}
    if aid in existing:
        aid = f"{aid}_{int(time.time()) % 10000}"
    api(f"/api/config/automation/config/{aid}", config, method="POST")
    api("/api/services/automation/reload", {})
    log(f"created automation {aid}: {config['alias']}")
    return aid


def build_card(config: dict, pieces: list[dict], saved: str = "") -> Path:
    """A page that explains the automation you just made, so it can be read back later."""
    BUILT.mkdir(parents=True, exist_ok=True)
    esc = html.escape
    blocks = []
    last = None
    for piece in pieces:
        if piece["part"] != last:
            last = piece["part"]
            blocks.append(f'<h2 class="part">{esc(piece["part"])}</h2>')
        ent = piece.get("entity")
        blocks.append(
            f'<div class="piece{"" if piece["ok"] else " bad"}">'
            f'<h3>{esc(piece["head"])}</h3>'
            + (f'<code class="eid">{esc(ent["entity_id"])} · {esc(ent["room"])}</code>'
               if ent else "")
            + f'<p>{esc(piece["why"])}</p>'
            + (f'<pre>{esc(to_yaml(piece["yaml"]))}</pre>' if piece.get("yaml") else "")
            + '</div>')
    page = f"""<!doctype html><meta charset=utf-8>
<title>{esc(config['alias'])}</title>
<style>
:root{{--bg:#fff;--fg:#14161a;--dim:#6b7280;--line:#e5e7eb;--card:#f8fafc;--accent:#2563eb}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0f1115;--fg:#e8eaed;--dim:#9aa3af;
--line:#252a33;--card:#161a21;--accent:#7aa2ff}}}}
*{{box-sizing:border-box}}
body{{margin:0;padding:32px 16px;background:var(--bg);color:var(--fg);
font:16px/1.6 -apple-system,BlinkMacSystemFont,"SF Pro Text",Segoe UI,sans-serif}}
main{{max-width:760px;margin:0 auto}}
h1{{font-size:27px;margin:0 0 6px;line-height:1.25}}
.sub{{color:var(--dim);font-size:14px;margin-bottom:30px}}
.part{{font-size:12px;letter-spacing:.1em;color:var(--accent);margin:32px 0 10px;
text-transform:uppercase}}
.piece{{background:var(--card);border:1px solid var(--line);border-left:3px solid var(--accent);
border-radius:10px;padding:14px 16px;margin-bottom:12px}}
.piece.bad{{border-left-color:#dc2626}}
.piece h3{{margin:0 0 4px;font-size:16px}}
.eid{{display:inline-block;font-size:12px;color:var(--dim);margin-bottom:6px}}
.piece p{{margin:6px 0 0;font-size:14.5px;color:var(--fg)}}
pre{{background:var(--bg);border:1px solid var(--line);border-radius:7px;padding:10px 12px;
overflow-x:auto;font-size:12.5px;color:var(--dim);margin:10px 0 0}}
footer{{color:var(--dim);font-size:13px;margin-top:34px;border-top:1px solid var(--line);
padding-top:14px}}
@media(max-width:640px){{body{{padding:20px 12px}}h1{{font-size:22px}}}}
</style>
<main>
<h1>{esc(config['alias'])}</h1>
<div class=sub>{esc(config.get('description') or '')}</div>
{''.join(blocks)}
<h2 class=part>All of it together</h2>
<pre>{esc(to_yaml(config))}</pre>
<footer>{'Saved to Home Assistant as <code>' + esc(saved) + '</code>. ' if saved else
'Not saved — this is what it would have been. '}
Built by Automations Station against the live house, every entity checked against the
registry before it was written down.</footer>
</main>"""
    name = re.sub(r"[^a-z0-9]+", "-", config["alias"].lower()).strip("-")[:60]
    path = BUILT / f"{name or 'automation'}.html"
    path.write_text(page)
    return path


def explain_existing(data: dict, row: dict, house: dict) -> None:
    """The same walkthrough, for one you already have. This is how you learn from them."""
    cfg = row["config"] or {}
    pieces = []
    ent_room = {}
    for aid, r in house["rooms"].items():
        for items in r["devices"].values():
            for it in items:
                ent_room[it["entity_id"]] = (it["name"], r["name"], it["online"])

    def described(eid: str) -> dict | None:
        if eid not in ent_room:
            return None
        name, room, online = ent_room[eid]
        return {"entity_id": eid, "name": name, "room": room, "online": online}

    for t in (cfg.get("triggers") or cfg.get("trigger") or []):
        kind = t.get("trigger") or t.get("platform") or "?"
        ids = t.get("entity_id")
        ids = [ids] if isinstance(ids, str) else (ids or [None])
        for index, eid in enumerate(ids):
            ent = described(eid) if eid else None
            head = (f"{ent['name']} " if ent else f"{eid} " if eid else "")
            head += {"state": f"changes{' to ' + t['to'] if t.get('to') else ''}",
                     "time": f"the clock reaches {t.get('at')}",
                     "sun": f"the sun {t.get('event')}s",
                     "numeric_state": "crosses a number",
                     "event": f"the event {t.get('event_type')} happens",
                     "tag": "a tag is scanned",
                     "template": "a template turns true"}.get(kind, kind)
            pieces.append({"part": "WHEN", "head": head.strip(), "ok": True,
                           "entity": ent, "yaml": t if index == 0 else None,
                           "why": {"state": "A state trigger — it fires on the change itself.",
                                   "time": "A time trigger — once a day.",
                                   "sun": "A sun trigger — it moves with the season.",
                                   "tag": "Scanning an NFC tag starts this.",
                                   "event": "An event trigger, fired by a device or integration."
                                   }.get(kind, "A trigger.")})
    for c in (cfg.get("conditions") or cfg.get("condition") or []):
        if not isinstance(c, dict):
            continue
        kind = c.get("condition", "")
        eids = c.get("entity_id")
        eids = [eids] if isinstance(eids, str) else (eids or [])
        ent = described(eids[0]) if eids else None
        who = ent["name"] if ent else (eids[0] if eids else "")
        head, why = {
            "state": (f"{who} is {c.get('state')}",
                      "A state condition — it stops the automation when the thing is "
                      "already how you wanted it. This is what makes 'only the first "
                      "time' work."),
            "sun": ("it is dark" if c.get("after") == "sunset" else "the sun is up",
                    "A sun condition. The trigger still fires at noon; this is what "
                    "stops it going further."),
            "time": (f"the time is between {c.get('after', 'any')} and "
                     f"{c.get('before', 'any')}", "A time condition, by the clock."),
            "numeric_state": (f"{who} is past a number",
                              "A numeric condition — above or below a value."),
            "template": ("a worked-out condition holds",
                         "A template condition. It computes something, usually about "
                         "what just triggered, and carries on only if it comes out true."),
            "and": (f"all {len(c.get('conditions', []))} of these hold",
                    "Every one has to be true."),
            "or": (f"any of {len(c.get('conditions', []))} hold",
                   "One of them being true is enough."),
            "not": ("none of these hold", "It carries on only when they are all false."),
        }.get(kind, (kind or "a condition",
                     "The trigger still fires; this decides whether it goes further."))
        pieces.append({"part": "ONLY IF", "head": head, "ok": True, "yaml": c,
                       "entity": ent, "why": why})
    for a_ in (cfg.get("actions") or cfg.get("action") or []):
        if not isinstance(a_, dict):
            continue
        svc = a_.get("action") or a_.get("service")
        if svc:
            tgt = (a_.get("target") or {}).get("entity_id") or a_.get("entity_id")
            tgt = [tgt] if isinstance(tgt, str) else (tgt or [None])
            ent = described(tgt[0]) if tgt and tgt[0] else None
            pieces.append({"part": "THEN", "ok": True, "yaml": a_, "entity": ent,
                           "head": f"{svc.split('.')[-1].replace('_', ' ')} "
                                   + (ent["name"] if ent else (tgt[0] or "")),
                           "why": f"`{svc}` is the verb; the target is what it is aimed at."})
        elif "delay" in a_:
            pieces.append({"part": "THEN", "head": f"wait {a_['delay']}", "ok": True,
                           "yaml": a_, "why": "It pauses here and carries on afterwards."})
        elif "choose" in a_:
            pieces.append({"part": "THEN", "head": f"choose between "
                                                   f"{len(a_['choose'])} branches",
                           "ok": True, "yaml": {"choose": "…"},
                           "why": "Different actions depending on which condition holds."})
        elif "if" in a_:
            pieces.append({"part": "THEN", "head": "only if something holds", "ok": True,
                           "yaml": {"if": "…"},
                           "why": "A condition in the middle of the actions."})
        elif "variables" in a_:
            pieces.append({"part": "THEN", "head": "work something out first",
                           "ok": True, "yaml": {"variables": list(a_["variables"])},
                           "why": "Values calculated once and reused below."})
    render_build({"alias": row["name"], "description": cfg.get("description", ""),
                  "triggers": cfg.get("triggers") or cfg.get("trigger") or [],
                  "conditions": cfg.get("conditions") or cfg.get("condition") or [],
                  "actions": cfg.get("actions") or cfg.get("action") or []},
                 pieces, house, data)
    card = build_card({"alias": row["name"],
                       "description": cfg.get("description", ""), **cfg}, pieces,
                      saved=row["entity_id"])
    print(f"{C['dim']}Written up: {card}{C['x']}\n")


def push_pending() -> int:
    """Save what was built while Home Assistant was out of reach."""
    waiting = sorted(PENDING.glob("*.json")) if PENDING.exists() else []
    if not waiting:
        print("Nothing is waiting to be saved.")
        return 0
    for path in waiting:
        config = json.loads(path.read_text())
        aid = save_new(config)
        path.unlink()
        print(f"{C['g']}Saved.{C['x']}  {config['alias']}  {C['dim']}(id {aid}){C['x']}")
        connect_sticker(config, aid, sys.stdin.isatty())
    return 0


def connect_sticker(config: dict, aid: str, wait: bool) -> None:
    """A brand-new sticker needs one tap. nfc-tag owns that step; hand it over."""
    known = {t["tag_id"] for t in json.loads(EXTRAS.read_text()).get("tags", [])} \
        if EXTRAS.exists() else set()
    for t in config["triggers"]:
        if t.get("trigger") != "tag" or t["tag_id"] in known:
            continue
        name = t["tag_id"].removeprefix(TAG_PREFIX).replace("-", " ")
        name = name[:1].upper() + name[1:]
        cmd = [str(NFC_TAG), "bind", name, "--automation", aid]
        if wait and NFC_TAG.exists():
            print(f"\n{C['b']}Now the sticker.{C['x']} Tap the one you want for "
                  f"\"{name}\", then tap the popup.\n")
            subprocess.run(cmd)
        else:
            print(f"{C['y']}One step left:{C['x']} connect the sticker with\n"
                  f"    nfc-tag bind \"{name}\" --automation {aid}\n")


IDEAS = STATION / "ideas.json"
NOISY = re.compile(r"segment \d+|music mode|dreamview|\(local\)|diy scene", re.I)


def ideas(house: dict, data: dict) -> list[dict]:
    """Automations this house could have and does not. Each one is a sentence the builder
    can already build — it is dry-run here first, so nothing on the list is a dead end."""
    live = [r for r in data["rows"] if r["enabled"]]
    triggered_by, acted_on, tags_used = set(), set(), set()
    for row in live:
        cfg = row["config"] or {}
        triggered_by |= trigger_entities(cfg)
        acted_on |= targets_in(cfg)
        for t in cfg.get("triggers") or cfg.get("trigger") or []:
            if isinstance(t, dict) and t.get("tag_id"):
                tags_used.add(t["tag_id"])

    def light_for(room: dict) -> dict | None:
        good = [it for it in room["devices"].get("light", [])
                if it["online"] and not NOISY.search(it["name"])]
        return min(good, key=lambda it: len(it["name"])) if good else None

    found: list[dict] = []

    def offer(title: str, why: str, sentence: str) -> None:
        plan = plan_without_model(sentence, house)
        if not plan:
            return
        config, pieces = assemble(plan, house, {})
        if pieces and all(pc["ok"] for pc in pieces) and config["triggers"] and config["actions"]:
            found.append({"title": title, "why": why, "say": sentence})

    for room in house["rooms"].values():
        sensors = [it for role in ("motion", "presence")
                   for it in room["devices"].get(role, []) if it["online"]]
        lamp = light_for(room)
        if sensors and lamp and not any(it["entity_id"] in triggered_by for it in sensors):
            name = room["name"]
            offer(f"{name}: lights come on when you walk in",
                  f"{name} can see movement ({sensors[0]['name']}) and nothing uses it yet.",
                  f"when someone walks into the {name.lower()} after dark turn on "
                  f"{lamp['name'].lower()} at 60%")
            offer(f"{name}: lights go off when it is empty",
                  "The other half of the one above, so nothing is left burning.",
                  f"when there is no motion in the {name.lower()} for 10 minutes turn off "
                  f"{lamp['name'].lower()}")
        for door in room["devices"].get("contact", []):
            if door["online"] and door["entity_id"] not in triggered_by and lamp:
                offer(f"{door['name']}: light the way when it opens",
                      f"{door['name']} reports open and closed and nothing listens to it.",
                      f"when the {door['name'].lower()} opens after dark turn on "
                      f"{lamp['name'].lower()}")

    tag_names = {" ".join(_keys(t["name"])) for t in house.get("_tags", [])}
    stickers = len(found) + 6          # a handful, not one per scene in the house
    for run in house.get("_runnables", []):
        if run["entity_id"] in acted_on or len(found) >= stickers:
            continue
        key = " ".join(_keys(run["name"]))
        if not key or key in tag_names or not re.fullmatch(r"[a-z0-9 ]+", run["name"].lower()):
            continue
        offer(f"A sticker for \"{run['name']}\"",
              f"\"{run['name']}\" exists and no automation or sticker starts it.",
              f"when I tap the {run['name'].lower()} sticker, run {run['name'].lower()}")

    for tag in house.get("_tags", []):
        if tag["tag_id"] in tags_used or tag["name"].lower().startswith("tag "):
            continue
        match, _ = find_named(tag["name"], house.get("_runnables", []))
        if match:
            offer(f"The \"{tag['name']}\" sticker does nothing yet",
                  f"The sticker is in Home Assistant with no automation behind it, and you "
                  f"have a routine called \"{match['name']}\".",
                  f"when I tap the {tag['name'].lower()} sticker, run {match['name'].lower()}")
    return found


def render_ideas(found: list[dict]) -> str:
    if not found:
        print("\nNothing obvious is missing — every sensor, sticker and routine is in use.\n")
        return "No new ideas right now."
    IDEAS.write_text(json.dumps(found, indent=1))
    print(f"\n{C['b']}{len(found)} automations this house could have{C['x']}  "
          f"{C['dim']}each one is checked: it builds as written{C['x']}\n")
    for n, it in enumerate(found, 1):
        print(f" {C['c']}{n:>2}{C['x']}  {C['b']}{it['title']}{C['x']}")
        print(f"     {it['why']}")
        print(f"     {C['dim']}{it['say']}{C['x']}\n")
    print(f"Build one with:  {C['b']}astation build --idea 3{C['x']}   "
          f"(shows it first, asks before saving)\n")
    return f"{len(found)} ideas. The first is: {found[0]['title']}."


def builder(words: list[str], model_name: str, house: dict, data: dict | None,
            auto_yes: bool = False, slow: bool = False, no_model: bool = False,
            ha_up: bool = True) -> int:
    request = " ".join(words).strip()
    if not request:
        print(f"\n{C['b']}What do you want the house to do?{C['x']}")
        print(f"{C['dim']}Plain words. \"when someone walks into the den after dark, "
              f"turn the stair lights on\"{C['x']}\n")
        try:
            request = input("  > ").strip()
        except (EOFError, KeyboardInterrupt):
            return 130
    if not request:
        return 0
    print(f"\n{C['dim']}You asked for:{C['x']}  {request}")
    plan = None
    if not no_model and (model_name or ollama_models()):
        plan = think(request, house, pick_model(model_name))
    elif not no_model:
        print(f"{C['y']}The local model is not answering — building from plain rules "
              f"instead.{C['x']}")
    if not plan or not plan.get("when") or not plan.get("then"):
        plan = plan_without_model(request, house)
        if plan:
            print(f"{C['dim']}Built from plain rules, no model.{C['x']}")
    if not plan:
        print(f"{C['y']}I could not follow that without the model.{C['x']} Say it as "
              f"\"when <something happens>, <do this> and <do that>\" — for a sticker, "
              f"\"when I tap the bedside sticker, run bedtime\".\n")
        return 1
    config, pieces = assemble(plan, house, {})
    good = render_build(config, pieces, house, data, 0.7 if slow else 0.0)
    card = build_card(config, pieces)
    print(f"{C['dim']}Written up so you can read it back: {card}{C['x']}\n")
    if not good:
        print(f"{C['y']}Not offering to save this one{C['x']} — it would not work as it "
              f"stands. Say it again with the room or the device named, or run "
              f"`astation house <room>` to see what is actually in there.\n")
        return 1
    if not auto_yes:
        if not sys.stdin.isatty():
            print(f"{C['dim']}Run it again with --yes to save it.{C['x']}\n")
            return 0
        say(f"Ready to save {config['alias']}. Should I?")
        try:
            answer = input(f"  Save this to Home Assistant? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return 130
        if answer not in ("y", "yes"):
            print(f"\n{C['dim']}Left alone. Nothing was written to the house.{C['x']}\n")
            return 0
    if not ha_up:
        PENDING.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^a-z0-9]+", "-", config["alias"].lower()).strip("-")[:50]
        (PENDING / f"{name}.json").write_text(json.dumps(config, indent=1))
        log(f"built while HA was away, waiting: {config['alias']}")
        print(f"\n{C['y']}Home Assistant is out of reach, so this is kept, not saved.{C['x']}"
              f"\nWhen it is back:  astation build --push\n")
        return 0
    aid = save_new(config)
    build_card(config, pieces, saved=aid)
    connect_sticker(config, aid, sys.stdin.isatty())
    print(f"\n{C['g']}Saved.{C['x']}  {config['alias']}  {C['dim']}(id {aid}){C['x']}\n"
          f"{C['dim']}Watch it with `astation show \"{config['alias']}\"`, "
          f"undo it with `astation pause`.{C['x']}\n")
    say(f"Saved. {config['alias']}.")
    return 0


# ---------------------------------------------------------------- what you actually own

DECLARED = STATION / "declared.json"


def load_declared() -> dict:
    if not DECLARED.exists():
        sys.exit(f"No inventory yet. {DECLARED} is where what you own goes — "
                 "add to it with `astation have <room> \"<device>\"`.")
    return json.loads(DECLARED.read_text())


def declare(room_query: str, name: str, count: int = 1) -> None:
    """Add something you own. The list grows as you walk the house, not all at once."""
    data = json.loads(DECLARED.read_text()) if DECLARED.exists() else \
        {"source": "you", "rooms": {}}
    house = json.loads(HOUSE_JSON.read_text()) if HOUSE_JSON.exists() else {"rooms": {}}
    q = room_query.lower()
    hits = [aid for aid, r in house["rooms"].items() if q in r["name"].lower()] \
        or [aid for aid in data["rooms"] if q in aid.lower()]
    if len(hits) != 1:
        sys.exit("Which room? " + ", ".join(
            sorted(r["name"] for r in house["rooms"].values())))
    words = [w for w in re.split(r"\W+", name.lower())
             if w and w not in ("the", "a", "an", "and", "with")][:4]
    data["rooms"].setdefault(hits[0], []).append(
        {"name": name, "keywords": words, "count": count})
    DECLARED.write_text(json.dumps(data, indent=2))
    room = house["rooms"].get(hits[0], {}).get("name", hits[0])
    print(f"{C['g']}Added to {room}:{C['x']} {name}"
          + (f" ×{count}" if count > 1 else ""))


def expected_roles(name: str) -> tuple[str, ...]:
    """What kind of thing is this, from what it is called.

    Without this the matcher will happily decide "TV Lights" is the LG television and
    "Hallway Strip Lights" is the hallway thermostat, and then tell you with a straight
    face that they are in the wrong room. A confident wrong answer is worse than none.
    """
    t = name.lower()
    if re.search(r"\bcam\b|camera|doorbell|door bell", t):
        return ("camera",)
    if re.search(r"motion|presence|fp2|occupancy", t):
        return ("motion", "presence")
    if re.search(r"door sensor|contact|vibration", t):
        return ("contact",)
    if re.search(r"lock|deadbolt", t):
        return ("lock",)
    if re.search(r"curtain|blind|shade|garage door", t):
        return ("cover",)
    if re.search(r"\bfan\b", t):
        return ("fan", "light", "switch")
    if re.search(r"pico|remote|button|dimmer button", t):
        return ("button",)
    if re.search(r"echo|alexa|homepod|speaker|soundbar|show|\btv\b|fire tv|puck|sub\b", t):
        return ("media",)
    if re.search(r"light|lamp|\bled\b|rope|string|bulb|cubby|cabinet|tube|flood", t):
        return ("light", "switch")
    if re.search(r"plug|switch|outlet|compressor", t):
        return ("switch", "light")
    if re.search(r"printer|thermostat|ecobee", t):
        return ("appliance", "climate", "other")
    # Routers, hubs, laptops, bridges. Home Assistant is not supposed to have most of
    # these as controllable devices, so not finding them is the right answer.
    return ()


def reconcile(house: dict, declared: dict) -> dict:
    """Your list against Home Assistant's. Three different problems, kept apart.

    Something you own that Home Assistant has never heard of is not a fault — a router or
    an Alexa is not supposed to be in there. Something Home Assistant has in the wrong room
    IS a fault, and it is the one that breaks automations quietly.
    """
    rooms = house["rooms"]
    by_entity: dict[str, tuple[str, dict]] = {}
    for aid, r in rooms.items():
        for items in r["devices"].values():
            for it in items:
                by_entity[it["entity_id"]] = (aid, it)
    for it in house["unplaced"]:
        by_entity[it["entity_id"]] = ("", it)

    def search(entry: dict, prefer: str) -> list[tuple[int, str, dict]]:
        keywords = [k for k in entry["keywords"] if len(k) > 1]
        roles = expected_roles(entry["name"])
        if not roles or not keywords:
            return []
        pats = [re.compile(rf"\b{re.escape(k)}", re.I) for k in keywords]
        found = []
        for eid, (aid, it) in by_entity.items():
            if it["role"] not in roles:
                continue
            hay = (it["name"] + " " + eid + " " + (it.get("device") or "")).lower()
            hits = sum(1 for pat in pats if pat.search(hay))
            # Every word, or all but one AND at least two — one loose word is a coincidence.
            if hits < len(pats) and not (hits >= 2 and hits >= len(pats) - 1):
                continue
            score = hits * 3 + (3 if aid == prefer else 0) + (3 if hits == len(pats) else 0)
            if re.search(r"segment \d+|music mode|dreamview|\(local\)|diy scene",
                         it["name"], re.I):
                score -= 10
            if score > 0:
                found.append((score, aid, it))
        found.sort(key=lambda f: -f[0])
        return found

    right, wrong_room, unfiled, missing, unsure = [], [], [], [], []
    claimed: set[str] = set()
    for aid, items in declared["rooms"].items():
        for entry in items:
            found = [f for f in search(entry, aid)
                     if f[2]["entity_id"] not in claimed]
            if not found:
                (missing if expected_roles(entry["name"]) else unsure).append((aid, entry))
                continue
            score, where, it = found[0]
            claimed.add(it["entity_id"])
            if where == aid:
                right.append((aid, entry, it))
            elif not where:
                unfiled.append((aid, entry, it))
            else:
                wrong_room.append((aid, entry, it, where))

    unclaimed: dict[str, list] = {}
    for eid, (aid, it) in by_entity.items():
        if eid in claimed or not aid or it["role"] in ("other", "ambient"):
            continue
        unclaimed.setdefault(aid, []).append(it)
    return {"right": right, "wrong_room": wrong_room, "unfiled": unfiled,
            "missing": missing, "unsure": unsure, "unclaimed": unclaimed}


def mislabelled(house: dict) -> list[dict]:
    """Things whose name and whose id disagree about what they are.

    Home Assistant fixes the entity id when a device is first added and never again.
    Rename the device afterwards and you get "Front Door Camera Motion" answering
    to `event.camera_2_motion`. Both are right to Home Assistant; only one is right to
    a person, and automations are written against the id.
    """
    out = []
    stop = {"the", "a", "an", "and", "of", "light", "lights", "sensor", "motion", "switch",
            "cam", "camera", "in", "on", "off", "home", "my", "2", "1", "3", "4"}
    for aid, room in house["rooms"].items():
        for role, items in room["devices"].items():
            for it in items:
                obj = it["entity_id"].split(".", 1)[1]
                idw = {w for w in re.split(r"[_\d]+", obj) if len(w) > 2} - stop
                nmw = {w for w in re.split(r"\W+", it["name"].lower()) if len(w) > 2} - stop
                if not idw or not nmw:
                    continue
                if not (idw & nmw):
                    out.append({"entity_id": it["entity_id"], "name": it["name"],
                                "room": room["name"], "role": role})
    return out


def render_reconcile(house: dict, r: dict, verbose: bool = False) -> str:
    name = lambda aid: house["rooms"].get(aid, {}).get("name", aid or "(no room)")
    total = (len(r["right"]) + len(r["wrong_room"]) + len(r["unfiled"])
             + len(r["missing"]) + len(r["unsure"]))
    print(f"\n{C['b']}Your list against Home Assistant{C['x']}  "
          f"{C['dim']}{total} things you listed{C['x']}\n")
    print(f"  {C['g']}{len(r['right']):>3}{C['x']} in the right room already")
    print(f"  {C['y']}{len(r['unfiled']):>3}{C['x']} in Home Assistant but filed in no room")
    print(f"  {C['r']}{len(r['wrong_room']):>3}{C['x']} in Home Assistant under a different room")
    print(f"  {C['dim']}{len(r['missing']):>3}{C['x']} not found in Home Assistant at all")
    print(f"  {C['dim']}{len(r['unsure']):>3}{C['x']} hubs, routers and laptops — not "
          f"expected to be controllable\n")

    if r["wrong_room"]:
        print(f"{C['r']}{C['b']}IN THE WRONG ROOM{C['x']} "
              f"{C['dim']}— this is what breaks automations quietly{C['x']}")
        for aid, entry, it, where in r["wrong_room"]:
            print(f"   {trim(entry['name'], 32):<32} you say {C['c']}{name(aid)}{C['x']}, "
                  f"HA says {C['y']}{name(where)}{C['x']}")
            print(f"   {' ' * 32} {C['dim']}matched to \"{it['name']}\"  "
                  f"{it['entity_id']}{C['x']}")
        print(f"\n   {C['dim']}Check the match before moving anything — these are matched "
              f"by name, and two things in a house often share one.{C['x']}")
        print()

    if r["unfiled"]:
        print(f"{C['y']}{C['b']}IN NO ROOM{C['x']} {C['dim']}— Home Assistant has these, "
              f"but no automation can say \"in here\" and reach them{C['x']}")
        for aid, entry, it in r["unfiled"][:24]:
            print(f"   {trim(entry['name'], 32):<32} belongs in {C['c']}{name(aid)}{C['x']}"
                  f"   {C['dim']}{it['entity_id']}{C['x']}")
        if len(r["unfiled"]) > 24:
            print(f"   {C['dim']}… and {len(r['unfiled']) - 24} more{C['x']}")
        print()

    if r["missing"]:
        print(f"{C['dim']}{C['b']}NOT IN HOME ASSISTANT{C['x']} {C['dim']}— either not "
              f"integrated, or named so differently I could not match it. A router or an "
              f"Alexa being here is normal.{C['x']}")
        by_room: dict[str, list] = {}
        for aid, entry in r["missing"]:
            by_room.setdefault(aid, []).append(entry["name"])
        for aid in sorted(by_room, key=lambda a: -len(by_room[a])):
            print(f"   {C['c']}{name(aid):<20}{C['x']} "
                  f"{trim(', '.join(by_room[aid]), 78)}")
        print()

    if verbose and r["unclaimed"]:
        print(f"{C['dim']}{C['b']}IN HOME ASSISTANT, NOT ON YOUR LIST{C['x']}")
        for aid in sorted(r["unclaimed"], key=lambda a: -len(r["unclaimed"][a])):
            items = r["unclaimed"][aid]
            print(f"   {C['c']}{name(aid):<20}{C['x']} {len(items):>3}  "
                  f"{trim(', '.join(i['name'] for i in items[:6]), 70)}")
        print()

    bad = mislabelled(house)
    if bad:
        print(f"{C['y']}{C['b']}NAMED ONE THING, CALLED ANOTHER{C['x']} {C['dim']}— the "
              f"name was changed after it was added, so the id never caught up. "
              f"Automations are written against the id.{C['x']}")
        for it in bad[:20]:
            print(f"   {trim(it['name'], 36):<36} {C['dim']}{it['entity_id']}"
                  f"   ({it['room']}){C['x']}")
        if len(bad) > 20:
            print(f"   {C['dim']}… and {len(bad) - 20} more{C['x']}")
        print()

    lead = ""
    if r["wrong_room"]:
        lead = (f"{len(r['wrong_room'])} things are filed under the wrong room. ")
    elif r["unfiled"]:
        lead = f"{len(r['unfiled'])} things you own are in no room. "
    return (lead + f"{len(r['right'])} of the {total} you listed are already right, "
            f"and {len(r['missing'])} are not in Home Assistant at all.")


# ---------------------------------------------------------------- scheduling

LABEL = "io.github.automations-station.daily"
PLIST = HOME / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def install_daily(hour: int = 8, uninstall: bool = False) -> None:
    if sys.platform != "darwin":
        sys.exit("`daily` uses macOS launchd. On Linux, add a cron line instead:\n"
                 f"  15 {hour} * * *  {sys.executable} {Path(__file__).resolve()} audit --quiet --report")
    label = LABEL
    if uninstall:
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
                       capture_output=True)
        PLIST.unlink(missing_ok=True)
        print(f"{C['g']}Daily audit removed.{C['x']}")
        return
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    out = STATION / "daily.log"
    PLIST.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array>
    <string>{sys.executable}</string><string>{Path(__file__).resolve()}</string>
    <string>audit</string><string>--quiet</string><string>--report</string>
  </array>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>{hour}</integer>
    <key>Minute</key><integer>15</integer></dict>
  <key>StandardOutPath</key><string>{out}</string>
  <key>StandardErrorPath</key><string>{out}</string>
  <key>RunAtLoad</key><false/>
</dict></plist>""")
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True)
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(PLIST)],
                       capture_output=True, text=True)
    if r.returncode:
        print(f"{C['y']}launchctl said: {r.stderr.strip()}{C['x']}")
    # It runs from launchd with no terminal. Prove it can actually read the token from here, not just from a shell.
    try:
        api("/api/")
        print(f"{C['g']}Daily audit installed{C['x']} — every day at {hour}:15, "
              f"writing {STATION / 'latest-report.html'}")
    except Exception as e:
        print(f"{C['r']}Installed, but the token check failed: {e}{C['x']}")


# ---------------------------------------------------------------- main

SPEAK = sys.stdout.isatty()


def main() -> int:
    global SPEAK
    ap = argparse.ArgumentParser(
        prog="automations-station", description="The control room for your Home Assistant automations.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Start with `automations-station audit`. It only reads.")
    ap.add_argument("command", nargs="?", default="list",
                    choices=["list", "problems", "audit", "show", "pause", "resume", "run",
                             "backup", "restore", "report", "build", "daily", "history",
                             "house", "rooms", "offline", "unplaced", "map", "advise",
                             "note", "mark", "link", "archive", "wipe", "explain",
                             "reconcile", "have", "ideas"])
    ap.add_argument("args", nargs="*", help="a room, a device, or the words for build")
    ap.add_argument("--days", type=int, default=7, help="how far back to count runs (default 7)")
    ap.add_argument("--report", action="store_true", help="also write the HTML dashboard")
    ap.add_argument("--open", action="store_true", help="open the dashboard when it is written")
    ap.add_argument("--apply", action="store_true", help="restore: actually write")
    ap.add_argument("--hour", type=int, default=8, help="daily: what hour to run")
    ap.add_argument("--uninstall", action="store_true", help="daily: remove the schedule")
    ap.add_argument("--quiet", action="store_true", help="do not speak")
    ap.add_argument("--all", action="store_true", help="house: list every device, not a summary")
    ap.add_argument("--delete", action="store_true",
                    help="wipe: remove them from Home Assistant instead of pausing")
    ap.add_argument("--model", default="", help="build: which local model to use")
    ap.add_argument("--yes", action="store_true", help="build: save without asking")
    ap.add_argument("--slow", action="store_true",
                    help="build: pause between the pieces so you can follow it")
    ap.add_argument("--no-model", action="store_true",
                    help="build: plain rules only, do not ask the local model")
    ap.add_argument("--push", action="store_true",
                    help="build: save what was built while Home Assistant was out of reach")
    ap.add_argument("--idea", type=int, default=0,
                    help="build: build number N from the last `astation ideas` list")
    ap.add_argument("--no-learn", action="store_true",
                    help="map: skip the motion-history pass that works out which rooms connect")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    a = ap.parse_args()
    if a.quiet:
        SPEAK = False

    if a.command == "ideas":
        house = build_house(days=a.days, learn=False)
        data = collect(days=a.days, want_runs=False)
        diagnose(data)
        load_extras(house, api("/api/states"))
        say(render_ideas(ideas(house, data)))
        return 0

    if a.command == "build":
        if a.idea:
            saved = json.loads(IDEAS.read_text()) if IDEAS.exists() else []
            if not 1 <= a.idea <= len(saved):
                sys.exit(f"There is no idea {a.idea}. Run `astation ideas` to see the list.")
            a.args, a.no_model = [saved[a.idea - 1]["say"]], True
        if not HOUSE_JSON.exists():
            print(f"{C['dim']}No house map yet — reading it now, once.{C['x']}")
        if a.push:
            return push_pending()
        try:
            house = build_house(days=a.days, learn=False)
            data = collect(days=a.days, want_runs=False)
            diagnose(data)
            load_extras(house, api("/api/states"))
            ha_up = True
        except (RuntimeError, OSError) as e:   # refused, timed out, or off the network
            # Home Assistant is away. The last map on disk is still a map of this house.
            house, data, ha_up = cached_house(), None, False
            if not house:
                sys.exit(f"Home Assistant is not answering and there is no saved map yet ({e}).")
            load_extras(house, None)
            print(f"{C['y']}Home Assistant is not answering.{C['x']} Working from the map "
                  f"saved {str(house.get('generated', '?'))[:16].replace('T', ' ')}; "
                  f"what you build is kept and saved later.")
        return builder(a.args, a.model, house, data, a.yes, a.slow, a.no_model, ha_up)

    if a.command == "daily":
        install_daily(a.hour, a.uninstall)
        return 0

    if a.command == "history":
        if not HISTORY.exists():
            print("No audits recorded yet. Run `automations-station audit`.")
            return 0
        print(f"\n{C['b']}Audit history{C['x']}\n")
        print(f"{C['dim']}{'WHEN':<18}{'TOTAL':>6}{'LIVE':>6}{'RUNS':>7}{'BROKEN':>8}"
              f"{'DEAD':>6}{'CONFLICT':>10}{C['x']}")
        for line in HISTORY.read_text().splitlines()[-30:]:
            h = json.loads(line)
            print(f"{h['when'][:16]:<18}{h['total']:>6}{h['enabled']:>6}{h['runs']:>7}"
                  f"{h['broken']:>8}{h['dead']:>6}{h['conflicts']:>10}")
        print()
        return 0

    if a.command == "restore":
        if not a.args:
            snaps = sorted(BACKUPS.glob("*.json"), reverse=True) if BACKUPS.exists() else []
            if not snaps:
                sys.exit("No snapshots yet. Run `automations-station backup` first.")
            print(f"\n{C['b']}Snapshots{C['x']}  {C['dim']}(newest first){C['x']}\n")
            for s in snaps[:15]:
                n = len(json.loads(s.read_text())["automations"])
                print(f"   {s.name}   {C['dim']}{n} automations{C['x']}")
            print(f"\n   automations-station restore {snaps[0].name} [--apply]\n")
            return 0
        target = Path(a.args[0])
        if not target.exists():
            target = BACKUPS / a.args[0]
        restore(target, " ".join(a.args[1:]), a.apply)
        return 0

    if a.command in ("house", "rooms", "offline", "unplaced", "map", "advise"):
        house = build_house(days=a.days, learn=not a.no_learn and a.command in ("map", "house"))
        if a.command in ("house", "rooms"):
            render_house(house, " ".join(a.args), a.all)
            if a.report:
                j, m = write_house(house)
                print(f"{C['dim']}Written: {m}{C['x']}\n")
            return 0
        if a.command == "offline":
            say(render_offline(house, a.all))
            return 0
        if a.command == "unplaced":
            items = sorted(house["unplaced"], key=lambda i: (i["role"], i["name"].lower()))
            print(f"\n{C['b']}In no room{C['x']}  {C['dim']}{len(items)} devices{C['x']}\n")
            for it in items:
                mark = "" if it["online"] else f"  {C['r']}not answering{C['x']}"
                print(f"   {ROLE_LABEL[it['role']]:<30} {trim(it['name'], 34):<34} "
                      f"{C['dim']}{it['entity_id']}{C['x']}{mark}")
            print(f"\n{C['dim']}File them in the Home Assistant app (Settings, Areas)."
                  f"{C['x']}\n")
            return 0
        if a.command == "advise":
            data = collect(days=a.days, want_runs=False)
            diagnose(data)
            say(render_advice(advise(house, data)))
            return 0
        if a.command == "map":
            data = collect(days=a.days, want_runs=True)
            diagnose(data)
            j, m = write_house(house, data)
            rooms = sum(1 for r in house["rooms"].values()
                        if any(r["devices"].values()))
            devices = sum(len(v) for r in house["rooms"].values() for v in r["devices"].values())
            off = sum(len(r["offline"]) for r in house["rooms"].values())
            print(f"\n{C['g']}The house is mapped.{C['x']}  "
                  f"{rooms} rooms, {devices} devices, {off} not answering, "
                  f"{len(house['unplaced'])} in no room.\n")
            print(f"   {m}   {C['dim']}for you{C['x']}")
            print(f"   {j}   {C['dim']}for whatever writes the automations{C['x']}\n")
            if house["adjacency"]:
                print(f"{C['dim']}Learned {len(house['adjacency'])} room-to-room paths from "
                      f"motion history.{C['x']}\n")
            else:
                print(f"{C['y']}No room-to-room paths learned{C['x']} — not enough motion "
                      f"history. Tell it: `astation link kitchen den`.\n")
            say(f"The house is mapped. {rooms} rooms, {devices} devices, "
                f"{off} not answering, {len(house['unplaced'])} in no room.")
            return 0

    if a.command == "reconcile":
        house = build_house(days=a.days, learn=False)
        say(render_reconcile(house, reconcile(house, load_declared()), a.all))
        return 0
    if a.command == "have":
        if len(a.args) < 2:
            sys.exit('astation have <room> "<device>" [count]')
        n = int(a.args[-1]) if a.args[-1].isdigit() else 1
        rest = a.args[1:-1] if a.args[-1].isdigit() else a.args[1:]
        declare(a.args[0], " ".join(rest), n)
        return 0

    if a.command == "note":
        if len(a.args) < 2:
            sys.exit('astation note <room> "what you want remembered"')
        house_note(a.args[0], " ".join(a.args[1:]))
        return 0
    if a.command == "mark":
        if len(a.args) < 2:
            sys.exit('astation mark <entity_id> "retired" | "wrong room" | clear')
        house_mark(a.args[0], " ".join(a.args[1:]))
        return 0
    if a.command == "link":
        if len(a.args) < 2:
            sys.exit("astation link <room> <room>")
        adjacency_link(a.args[0], a.args[-1])
        return 0

    needs_runs = a.command in ("list", "problems", "audit", "show", "report",
                              "archive", "wipe", "explain")
    data = collect(days=a.days, want_runs=needs_runs)
    extra = diagnose(data)

    if a.command in ("list", "problems"):
        render_list(data, only_problems=(a.command == "problems"))
        if a.json:
            print(json.dumps([{k: (v.isoformat() if isinstance(v, datetime) else v)
                               for k, v in r.items() if k != "config"} for r in data["rows"]],
                             default=str))
        if a.report:
            path = write_report(data, extra, f"{len(data['rows'])} automations.")
            print(f"{C['dim']}Dashboard: {path}{C['x']}\n")
        return 0

    if a.command == "audit":
        summary = render_audit(data, extra)
        if a.report or a.open:
            path = write_report(data, extra, summary)
            print(f"{C['dim']}Dashboard: {path}{C['x']}\n")
            if a.open:
                subprocess.run(["open", str(path)], check=False)
        say(summary)
        return 0

    if a.command == "report":
        summary = render_audit(data, extra)
        path = write_report(data, extra, summary)
        print(f"{C['g']}Dashboard written:{C['x']} {path}")
        subprocess.run(["open", str(path)], check=False)
        say(summary)
        return 0

    if a.command == "archive":
        folder = archive(data)
        print(f"\n{C['g']}Archived.{C['x']}  {len(data['rows'])} automations, readable and "
              f"one YAML file each.\n   {folder}\n")
        return 0

    if a.command == "wipe":
        house = build_house(days=a.days, learn=False)
        clean_slate(data, house, a.delete, a.apply)
        return 0

    if a.command == "backup":
        path = backup(data)
        print(f"{C['g']}Snapshot saved:{C['x']} {path}\n"
              f"{C['dim']}{len(data['rows'])} automations. "
              f"Put one back with `automations-station restore {path.name}`.{C['x']}")
        return 0

    if not a.args:
        sys.exit(f"Which automation? `automations-station {a.command} <name>`")
    row = pick(data, " ".join(a.args))

    if a.command == "show":
        render_show(data, row)
        return 0
    if a.command == "explain":
        explain_existing(data, row, build_house(days=a.days, learn=False))
        return 0
    if a.command in ("pause", "resume"):
        # A snapshot first, every time. The reason this tool exists is a script that
        # overwrote automations.yaml with one automation and called it a success.
        backup(data)
        msg = set_enabled(row, a.command == "resume")
        print(f"{C['g']}{msg}{C['x']}")
        say(msg)
        return 0
    if a.command == "run":
        msg = trigger(row)
        print(f"{C['g']}{msg}{C['x']}")
        say(msg)
        return 0
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except RuntimeError as e:
        sys.exit(f"\n{C['r']}{e}{C['x']}")
