# The house

Read from Home Assistant at http://homeassistant.local:8123 on Friday 11 December 2026, 22:20.

This is what exists and where it is. Anything writing an automation should
read this first: an entity that is not in here does not exist, and a room
named here is the name Home Assistant will answer to.

## Hallway  (Ground floor)

`hallway` — 1 devices

**Sees movement**

- `binary_sensor.hallway_motion` Hallway Motion — Acme

## Kitchen  (Ground floor)

`kitchen` — 2 devices

**Sees movement**

- `binary_sensor.kitchen_motion` Kitchen Motion — Acme

**Light**

- `light.kitchen_ceiling` Kitchen Ceiling

## Office  (Ground floor)

`office` — 3 devices, 1 not answering

**Light**

- `light.office_reading_lamp` Office Reading Lamp  _(not answering)_

**Curtain / blind / door**

- `cover.office_blind` Office Blind

**Temperature, humidity, light level**

- `sensor.office_temperature` Office Temperature

## Which rooms connect

Learned from motion firing in sequence, not from a floor plan. An
automation that follows someone through the house should use these.

- **Kitchen → Hallway** — 25 times (strong)

## In no room

These answer to Home Assistant but are not filed anywhere, so no
automation can say "the lights in here" and include them.

- `switch.garden_plug` Garden Plug
