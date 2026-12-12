"""Automations Station tests. Everything runs against tests/fake_ha.py; no network."""
import json
import os
import shutil
import stat
import subprocess
import sys
import sysconfig
from datetime import timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- pure helpers

def test_entities_in_skips_service_names(station):
    cfg = {"actions": [{"action": "light.turn_on", "target": {"entity_id": ["light.a", "light.b"]}},
                       {"service": "scene.turn_on", "entity_id": "scene.movie"}],
           "triggers": [{"trigger": "state", "entity_id": "binary_sensor.door"}]}
    assert station.entities_in(cfg) == {"light.a", "light.b", "scene.movie", "binary_sensor.door"}


def test_entities_in_ignores_unknown_domains(station):
    assert station.entities_in({"entity_id": "notadomain.thing"}) == set()


def test_targets_in_only_counts_writes(station):
    cfg = {"triggers": [{"entity_id": "binary_sensor.motion"}],
           "actions": [{"action": "light.turn_off", "target": {"entity_id": "light.a"}},
                       {"action": "homeassistant.reload"},
                       {"action": "switch.turn_on", "data": {"entity_id": "switch.plug"}}]}
    assert station.targets_in(cfg) == {"light.a", "switch.plug"}


def test_trigger_entities(station):
    cfg = {"trigger": [{"platform": "state", "entity_id": ["binary_sensor.a", "sensor.b"]}]}
    assert station.trigger_entities(cfg) == {"binary_sensor.a", "sensor.b"}


def test_parse_ts_and_ago(station):
    assert station.parse_ts(None) is None
    assert station.parse_ts("not a date") is None
    assert station.parse_ts("2026-01-01T00:00:00Z").year == 2026
    assert station.ago(None) == "never"
    assert station.ago(station.now()) == "just now"
    assert station.ago(station.now() - timedelta(hours=3)) == "3 hours ago"
    assert station.ago(station.now() - timedelta(days=60)).endswith("weeks ago")


@pytest.mark.parametrize("eid,attrs,role", [
    ("binary_sensor.x_motion", {}, "motion"),
    ("binary_sensor.x", {"device_class": "occupancy"}, "presence"),
    ("binary_sensor.front", {"device_class": "door"}, "contact"),
    ("sensor.t", {"device_class": "temperature"}, "ambient"),
    ("sensor.battery", {"device_class": "battery"}, "other"),
    ("light.a", {}, "light"),
    ("media_player.tv", {}, "media"),
    ("valve.water", {}, "cover"),
])
def test_role_of(station, eid, attrs, role):
    assert station.role_of(eid, attrs) == role


@pytest.mark.parametrize("name,expected", [
    ("Front Doorbell", "camera"),
    ("Hallway Strip Lights", "light"),
    ("Living Room Blind", "cover"),
])
def test_expected_roles(station, name, expected):
    assert expected in station.expected_roles(name)


def test_to_yaml_quotes_risky_scalars(station):
    out = station.to_yaml({"alias": "Lights: on", "n": 3, "list": ["a", "b"]})
    assert '"Lights: on"' in out or "'Lights: on'" in out
    assert "n: 3" in out


def test_tag_slug_is_generic(station):
    assert station.tag_slug("Bedside Sticker!") == "astation-bedside-sticker"


# ---------------------------------------------------------------- config

def test_token_from_env(station, monkeypatch):
    monkeypatch.setenv("HA_TOKEN", "abc")
    assert station.token() == "abc"


def test_token_from_dotenv_file(station, monkeypatch, tmp_path):
    monkeypatch.delenv("HA_TOKEN", raising=False)
    monkeypatch.delenv("HOME_ASSISTANT_TOKEN", raising=False)
    env = tmp_path / ".env"
    env.write_text("# comment\nHA_TOKEN=first\nexport HA_TOKEN=\"second\"\n")
    monkeypatch.setattr(station, "TOKEN_FILES", [env])
    assert station.token() == "second"


def test_missing_token_exits_with_help(station, monkeypatch, tmp_path):
    monkeypatch.delenv("HA_TOKEN", raising=False)
    monkeypatch.delenv("HOME_ASSISTANT_TOKEN", raising=False)
    monkeypatch.setattr(station, "TOKEN_FILES", [tmp_path / "nope.env"])
    with pytest.raises(SystemExit) as e:
        station.token()
    assert ".env.example" in str(e.value)


def test_ha_url_and_data_dir_come_from_env(station, tmp_path):
    assert station.HA_URL == "http://homeassistant.local:8123"
    assert station.STATION == tmp_path / "data"


# ---------------------------------------------------------------- audit

@pytest.fixture
def audited(station):
    data = station.collect(days=7)
    extra = station.diagnose(data)
    rows = {r["entity_id"].split(".", 1)[1]: r for r in data["rows"]}
    flags = {k: {f[0] for f in r["flags"]} for k, r in rows.items()}
    return station, data, extra, rows, flags


def test_collect_counts_real_runs(audited):
    _, data, _, rows, _ = audited
    assert data["entity_count"] == 13
    assert rows["kitchen_motion_light"]["runs"] == 14
    assert rows["kitchen_motion_light"]["sources"] == {"state of binary_sensor.kitchen_motion": 14}


def test_untracked_is_not_zero(audited):
    _, _, _, rows, flags = audited
    # fired 10 hours ago, logbook has nothing: the count is unknown, not 0
    assert rows["kitchen_lights_off"]["runs"] is None
    assert "untracked" in flags["kitchen_lights_off"]


def test_broken_and_stale(audited):
    _, _, _, rows, flags = audited
    assert {"broken", "stale"} <= flags["hallway_night_path"]
    assert "light.old_hallway_bulb" in dict(rows["hallway_night_path"]["flags"])["broken"]


def test_conflict_and_offline(audited):
    _, _, extra, _, flags = audited
    assert "conflict" in flags["kitchen_motion_light"]
    assert "conflict" in flags["kitchen_lights_off"]
    assert "offline" in flags["kitchen_lights_off"]
    assert [c[0] for c in extra["conflicts"]] == ["light.kitchen_ceiling"]


def test_empty_and_paused(audited):
    _, _, _, _, flags = audited
    assert {"empty", "paused"} <= flags["empty_one"]


def test_audit_text_and_history(audited):
    station, data, extra, _, _ = audited
    summary = station.render_audit(data, extra)
    assert "4 automations, 3 running" in summary
    hist = (station.STATION / "history.jsonl").read_text().splitlines()
    assert json.loads(hist[-1])


def test_report_html_written_and_escaped(audited):
    station, data, extra, _, _ = audited
    data["rows"][0]["name"] = "<script>x</script>"
    path = station.write_report(data, extra, station.render_audit(data, extra))
    html = path.read_text()
    assert "<script>x</script>" not in html and "&lt;script&gt;" in html
    assert (station.STATION / "latest-report.html").exists()


def test_pick_finds_by_words(audited):
    station, data, _, _, _ = audited
    assert station.pick(data, "hallway night")["entity_id"] == "automation.hallway_night_path"


# ---------------------------------------------------------------- writes

def test_backup_is_private(audited):
    station, data, _, _, _ = audited
    path = station.backup(data)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(json.loads(path.read_text())["automations"]) == 4


def test_restore_dry_run_writes_nothing(audited, capsys):
    station, data, _, _, _ = audited
    path = station.backup(data)
    before = len(station.fake.calls)
    station.restore(path, "hallway")
    assert not [c for c in station.fake.calls[before:] if c[2] == "POST"]
    assert "Dry run" in capsys.readouterr().out


def test_restore_apply_journals_then_writes(audited):
    station, data, _, _, _ = audited
    path = station.backup(data)
    station.fake.configs["hallway_night_path"]["alias"] = "changed"
    station.restore(path, "hallway", apply=True)
    assert station.fake.configs["hallway_night_path"]["alias"] == "Hallway night path"
    j = [json.loads(x) for x in (station.STATION / "journal.jsonl").read_text().splitlines()]
    assert j[-1]["before"]["alias"] == "changed"
    assert ("/api/services/automation/reload", {}, "POST") in station.fake.calls


def test_pause_calls_service_and_journals(audited):
    station, _, _, rows, _ = audited
    msg = station.set_enabled(rows["kitchen_motion_light"], False)
    assert "paused" in msg
    assert ("/api/services/automation/turn_off",
            {"entity_id": "automation.kitchen_motion_light"}, "POST") in station.fake.calls
    assert (station.STATION / "journal.jsonl").exists()


# ---------------------------------------------------------------- the house

@pytest.fixture
def house(station):
    return station.build_house(days=7)


def test_house_rooms_and_unplaced(house):
    rooms = house["rooms"]
    assert set(rooms) == {"kitchen", "hallway", "office"}
    assert rooms["office"]["hidden"] == 1            # diagnostic entity is counted, not listed
    assert [i["entity_id"] for i in rooms["office"]["offline"]] == ["light.office_reading_lamp"]
    assert [i["entity_id"] for i in house["unplaced"]] == ["switch.garden_plug"]


def test_adjacency_is_learned_from_motion(house):
    assert house["adjacency"][0]["from"] == "kitchen"
    assert house["adjacency"][0]["to"] == "hallway"
    assert house["adjacency"][0]["confidence"] == "strong"


def test_write_house_and_notes_survive_rebuild(station, house):
    js, md = station.write_house(house)
    assert json.loads(js.read_text())["rooms"]["kitchen"]["name"] == "Kitchen"
    assert "Kitchen" in md.read_text()
    station.house_note("office", "the blind sticks in winter")
    again = station.build_house(days=7, learn=False)
    assert "the blind sticks in winter" in json.dumps(again["notes"])


def test_offline_and_advice(station, house, capsys):
    assert "1 devices are not answering" in station.render_offline(house)
    kinds = {k for k, _, _ in station.advise(house)}
    assert "unplaced" in kinds and "no-sensor" in kinds
    assert "junk-room" not in kinds                  # "Kitchen" is a room, not junk


def test_reconcile_against_declared_list(station, house):
    declared = json.loads((ROOT / "examples" / "example_declared.json").read_text())
    r = station.reconcile(house, declared)
    right = {e["name"] for _, e, _ in r["right"]}
    assert "Kitchen Ceiling Light" in right
    assert [e["name"] for _, e, *_ in r["unfiled"]] == ["Garden Plug"]
    assert [e["name"] for _, e in r["missing"]] == ["Office Fan"]


# ---------------------------------------------------------------- building

def test_plain_rules_build_a_timed_automation(station, house):
    plan = station.plan_without_model("at 9pm turn off the office reading lamp", house)
    config, pieces = station.assemble(plan, house, {})
    assert config["triggers"] == [{"trigger": "time", "at": "21:00:00"}]
    assert config["actions"][0]["target"]["entity_id"] == "light.office_reading_lamp"
    assert pieces


def test_plain_rules_build_a_sticker_automation(station, house):
    station.load_extras(house, station.api("/api/states"))
    plan = station.plan_without_model("when I tap the example sticker, run goodnight", house)
    config, _ = station.assemble(plan, house, {})
    assert config["triggers"][0]["tag_id"] == "astation-example-sticker"
    assert config["actions"][0]["target"]["entity_id"] == "script.goodnight"


def test_plain_rules_refuse_nonsense(station, house):
    assert station.plan_without_model("purple elephant", house) is None


# ---------------------------------------------------------------- cli + examples

@pytest.mark.parametrize("installed", [False, True], ids=["source", "installed"])
def test_cli_help_runs_without_home_assistant(tmp_path, installed):
    if installed:
        executable = shutil.which("astation", path=sysconfig.get_path("scripts"))
        assert executable, "install requirements-dev.txt to test the console script"
        command = [executable]
    else:
        command = [sys.executable, str(ROOT / "astation.py")]
    env = {k: v for k, v in os.environ.items() if k not in ("HA_TOKEN", "HOME_ASSISTANT_TOKEN")}
    env["ASTATION_DIR"] = str(tmp_path)
    out = subprocess.run([*command, "--help"],
                         capture_output=True, text=True, env=env, cwd=tmp_path)
    assert out.returncode == 0 and "audit" in out.stdout


def test_example_house_matches_what_map_writes(station):
    example = json.loads((ROOT / "examples" / "example_house.json").read_text())
    assert set(example["rooms"]) == {"kitchen", "hallway", "office"}
    assert example["url"] == "http://homeassistant.local:8123"
