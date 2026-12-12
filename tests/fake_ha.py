"""A small, made-up Home Assistant. No network: tests patch astation.api and astation.registry.

Every name, id and token here is fake.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlparse, parse_qs


def _iso(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def state(entity_id: str, value: str, minutes_ago: float = 5, **attrs) -> dict:
    return {"entity_id": entity_id, "state": value, "attributes": attrs,
            "last_changed": _iso(minutes_ago), "last_updated": _iso(minutes_ago)}


AUTOMATIONS = {
    # healthy, fires often, writes to the kitchen light
    "kitchen_motion_light": {
        "id": "kitchen_motion_light", "alias": "Kitchen motion light",
        "triggers": [{"trigger": "state", "entity_id": "binary_sensor.kitchen_motion", "to": "on"}],
        "conditions": [],
        "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen_ceiling"}}],
        "mode": "restart",
    },
    # points at a light that no longer exists
    "hallway_night_path": {
        "id": "hallway_night_path", "alias": "Hallway night path",
        "triggers": [{"trigger": "state", "entity_id": "binary_sensor.hallway_motion", "to": "on"}],
        "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.old_hallway_bulb"}}],
        "mode": "single",
    },
    # fights the first one over the kitchen light
    "kitchen_lights_off": {
        "id": "kitchen_lights_off", "alias": "Kitchen lights off at night",
        "triggers": [{"trigger": "time", "at": "23:00:00"}],
        "actions": [{"action": "light.turn_off",
                     "target": {"entity_id": ["light.kitchen_ceiling", "light.office_reading_lamp"]}}],
        "mode": "single",
    },
    # no actions at all
    "empty_one": {
        "id": "empty_one", "alias": "Empty one",
        "triggers": [{"trigger": "sun", "event": "sunset"}], "actions": [],
    },
}


class FakeHA:
    def __init__(self):
        self.calls: list[tuple[str, object, str | None]] = []
        self.configs = copy.deepcopy(AUTOMATIONS)
        self.states = [
            state("automation.kitchen_motion_light", "on", id="kitchen_motion_light",
                  friendly_name="Kitchen motion light", mode="restart",
                  last_triggered=_iso(30), current=0),
            state("automation.hallway_night_path", "on", id="hallway_night_path",
                  friendly_name="Hallway night path", mode="single",
                  last_triggered=_iso(60 * 24 * 45), current=0),
            state("automation.kitchen_lights_off", "on", id="kitchen_lights_off",
                  friendly_name="Kitchen lights off at night", mode="single",
                  last_triggered=_iso(60 * 10), current=0),
            state("automation.empty_one", "off", id="empty_one", friendly_name="Empty one",
                  mode="single", last_triggered=None, current=0),
            state("binary_sensor.kitchen_motion", "off", device_class="motion",
                  friendly_name="Kitchen Motion"),
            state("binary_sensor.hallway_motion", "off", device_class="motion",
                  friendly_name="Hallway Motion"),
            state("light.kitchen_ceiling", "on", friendly_name="Kitchen Ceiling"),
            state("light.office_reading_lamp", "unavailable", 60 * 5, friendly_name="Office Reading Lamp"),
            state("sensor.office_temperature", "21.5", device_class="temperature",
                  friendly_name="Office Temperature"),
            state("cover.office_blind", "open", friendly_name="Office Blind"),
            state("switch.garden_plug", "off", friendly_name="Garden Plug"),
            state("tag.example_sticker", "unknown", friendly_name="Example sticker",
                  tag_id="astation-example-sticker"),
            state("script.goodnight", "off", friendly_name="Goodnight"),
        ]
        self.registry = {
            "floors": [{"floor_id": "ground", "name": "Ground floor"}],
            "areas": [
                {"area_id": "kitchen", "name": "Kitchen", "floor_id": "ground"},
                {"area_id": "hallway", "name": "Hallway", "floor_id": "ground"},
                {"area_id": "office", "name": "Office", "floor_id": "ground"},
            ],
            "devices": [
                {"id": "dev_k_motion", "name": "Kitchen Motion", "area_id": "kitchen",
                 "manufacturer": "Acme", "model": "M1"},
                {"id": "dev_h_motion", "name": "Hallway Motion", "area_id": "hallway",
                 "manufacturer": "Acme", "model": "M1"},
                {"id": "dev_k_light", "name": "Kitchen Ceiling", "area_id": "kitchen"},
                {"id": "dev_o_lamp", "name": "Office Reading Lamp", "area_id": "office"},
                {"id": "dev_o_temp", "name": "Office Sensor", "area_id": "office"},
                {"id": "dev_o_blind", "name": "Office Blind", "area_id": "office"},
                {"id": "dev_plug", "name": "Garden Plug", "area_id": None},
            ],
            "entities": [
                {"entity_id": "binary_sensor.kitchen_motion", "device_id": "dev_k_motion"},
                {"entity_id": "binary_sensor.hallway_motion", "device_id": "dev_h_motion"},
                {"entity_id": "light.kitchen_ceiling", "device_id": "dev_k_light"},
                {"entity_id": "light.office_reading_lamp", "device_id": "dev_o_lamp"},
                {"entity_id": "sensor.office_temperature", "device_id": "dev_o_temp"},
                {"entity_id": "cover.office_blind", "device_id": "dev_o_blind"},
                {"entity_id": "switch.garden_plug", "device_id": "dev_plug"},
                {"entity_id": "sensor.office_signal", "device_id": "dev_o_temp",
                 "entity_category": "diagnostic"},
                {"entity_id": "automation.kitchen_motion_light"},
            ],
        }
        # 25 walks kitchen -> hallway, 30 s apart, so adjacency is learnable
        hist_k, hist_h = [], []
        for i in range(25):
            base = 60 * 24 * 2 - i * 30
            hist_k.append({"entity_id": "binary_sensor.kitchen_motion", "state": "on",
                           "last_changed": _iso(base)})
            hist_h.append({"entity_id": "binary_sensor.hallway_motion", "state": "on",
                           "last_changed": _iso(base - 0.5)})
        self.history = [hist_k, hist_h]

    # --- the two seams astation talks through -------------------------------------
    def api(self, path: str, body=None, method: str | None = None, timeout: int = 30):
        verb = method or ("POST" if body is not None else "GET")
        self.calls.append((path, body, verb))
        url = urlparse(path)
        p = url.path
        if p == "/api/states":
            return copy.deepcopy(self.states)
        if p == "/api/":
            return {"message": "API running."}
        if p.startswith("/api/config/automation/config/"):
            aid = p.rsplit("/", 1)[1]
            if verb == "POST":
                self.configs[aid] = body
                return {"result": "ok"}
            if aid not in self.configs:
                raise RuntimeError(f"HA 404 on {p}")
            return copy.deepcopy(self.configs[aid])
        if p.startswith("/api/logbook/"):
            entity = unquote(parse_qs(url.query).get("entity", [""])[0])
            if entity == "automation.kitchen_motion_light":
                return [{"entity_id": entity, "message": "triggered by state of binary_sensor.kitchen_motion",
                         "source": "state of binary_sensor.kitchen_motion"} for _ in range(14)]
            return []
        if p.startswith("/api/history/period/"):
            return copy.deepcopy(self.history)
        if p.startswith("/api/services/"):
            return []
        raise AssertionError(f"FakeHA has no route for {path}")

    def get_registry(self):
        return copy.deepcopy(self.registry)
