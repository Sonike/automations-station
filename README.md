# Automations Station

**Find out why a Home Assistant automation didn't fire, what's offline, and what's in each room, from one command.**

Home Assistant tells you an automation exists. It doesn't tell you that it has never fired,
that it points at a light you replaced months ago, or that two automations are fighting over
the same curtain. Automations Station reads your live Home Assistant and tells you.

- **Audit**: every automation, worst first. It flags broken targets, offline devices, automations that never fired or went stale, chatty loops, two automations writing to the same device, duplicates and empty ones.
- **Real run counts**: these come from Home Assistant's logbook. If the logbook isn't recording an automation, the count shows `—`, never a made-up `0`.
- **Room-by-room map**: every device grouped by what it's *for* ("sees movement", "curtain / blind"). It also shows what's not answering, what's in no room, and which rooms connect, learned from motion sensors firing one after another.
- **HTML dashboard**: one self-contained page, light and dark, that opens in any browser.
- **Your list against Home Assistant's**: write down what you own in each room, and it shows what's missing, what's in no room and what's filed in the wrong room.
- **Build from plain words** (optional): `astation build "at 9pm turn off the office reading lamp"`. Every entity is checked, and it asks before saving. It uses a local Ollama model if you have one, and plain rules if you don't.

Built by **Joe Budds / SavvyTech** (first version 2026).

## Quick start

You need Python 3.10+ and a Home Assistant you can reach from this computer.

1. In Home Assistant, open your **profile → Security → Long-lived access tokens → Create token**. Copy it.
2. Install and configure:

```bash
git clone https://github.com/Jbeezy918/automations-station.git
cd automations-station
python3 -m pip install -r requirements.txt
cp .env.example .env        # then paste your token after HA_TOKEN=
```

Or use environment variables instead of a `.env` file:

```bash
export HA_URL=http://homeassistant.local:8123
export HA_TOKEN=your-long-lived-token
```

3. Run it:

```bash
python3 astation.py                 # the board: every automation, when it last ran
python3 astation.py audit           # what is wrong, and why
python3 astation.py report --open   # the HTML dashboard
python3 astation.py map             # room-by-room map (house.md + house.json)
python3 astation.py offline         # everything not answering, grouped
```

Tip: `alias astation="python3 /path/to/automations-station/astation.py"`.

## Commands

| Command | What it does |
|---|---|
| `list` (default) / `problems` | all automations, or only the ones that need attention |
| `audit` | grouped findings plus a one-paragraph summary; adds a line to `history.jsonl` |
| `show <name>` / `explain <name>` | one automation in full: triggers, targets, what actually fires it |
| `report` | write the HTML dashboard (`--open` to open it) |
| `history` | how the numbers moved between audits |
| `map`, `house [room]`, `offline`, `unplaced`, `advise` | the room-by-room view |
| `note <room> "..."`, `mark <entity> "..."`, `link <room> <room>` | facts you know that the registry doesn't; they survive rebuilds |
| `have <room> "<device>"`, `reconcile` | your own inventory against Home Assistant's |
| `ideas`, `build "..."` | automations your house could have; build one from plain words |
| `backup`, `archive` | save every automation's config to disk (JSON, or readable YAML) |
| `restore <file> [name]` | put a backup back; a dry run unless you add `--apply` |
| `pause`, `resume`, `run <name>` | change one automation on purpose |
| `wipe` | pause (or with `--delete`, remove) automations; a dry run unless you add `--apply` |
| `daily --hour 8` | macOS: run the audit every morning (`--uninstall` removes it) |

Flags: `--days 30`, `--json`, `--quiet`, `--report`, `--open`. Run `python3 astation.py --help` for all of them.

`examples/` shows what the map files look like (for a made-up house) and the format of an inventory list.

## Privacy and safety

- **It runs locally.** It talks only to your Home Assistant (REST and WebSocket) and, if you use `build` with a model, to your own Ollama server. No cloud, no telemetry.
- **It's read-only unless a command says otherwise.** `list`, `audit`, `show`, `report`, `map`, `offline`, `advise`, `reconcile`, `ideas`, `backup` and `archive` only read from Home Assistant. Only `pause`, `resume`, `run`, `restore --apply`, `wipe --apply` and `build` (after you say yes) change anything there.
- **Writes are recorded first.** Before any change, the previous state goes into `journal.jsonl` in the data folder. Backups are saved with file mode 600.
- **It never edits `automations.yaml` directly.** All changes go through Home Assistant's own config API, one automation at a time.
- **Your token stays private.** It comes from `HA_TOKEN` (or `HOME_ASSISTANT_TOKEN`) and is sent only in a request header, never on the command line.
- **Your house data stays on your computer.** Everything the tool writes about your house goes in `~/.automations-station` (change it with `ASTATION_DIR`). Don't commit that folder or your `.env`.

## Status and limits

It works, and it runs daily on one real house (about 1,400 entities). Things to know:

- Run counts depend on Home Assistant's recorder/logbook. Automations it doesn't record show `—`.
- "Never fired" means never since Home Assistant last restarted, because that's all `last_triggered` knows.
- Learning which rooms connect needs motion or presence sensors in at least two rooms, plus some history.
- The plain-rules builder only understands simple shapes ("when X, do Y", "at 9pm do Y", "when I tap the … sticker, run …").
- `daily` uses macOS launchd. On Linux it prints a cron line to use instead.
- Spoken summaries use the macOS `say` command and are skipped on other systems.
- It's one big file (`astation.py`) for now. Splitting it into modules is welcome.

## Tests

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q tests
```

The tests use a small fake Home Assistant (`tests/fake_ha.py`), so they don't need a real one or a network connection.

## Help wanted

See [CONTRIBUTING.md](CONTRIBUTING.md). Good starting points are in the Issues tab, marked **good first issue** and **help wanted**.

## License

MIT. See [LICENSE](LICENSE).
