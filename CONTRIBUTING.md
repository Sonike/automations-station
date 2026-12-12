# Contributing to Automations Station

Thanks for helping. Small pull requests are welcome.

1. Fork the repo and make a branch.
2. `python3 -m pip install -r requirements.txt -r requirements-dev.txt`
3. Make your change and add a test in `tests/` (use the fake Home Assistant in `tests/fake_ha.py`).
4. Run `python3 -m pytest -q tests`. All tests must pass.
5. Open a pull request that says what you changed and why.

Rules:
- Never commit a real token, a real `house.json` or `declared.json`, a report, a backup, or anything else from your own house. Test data must be made up.
- Read-only commands must stay read-only. Anything that writes to Home Assistant must say so, record the previous state in the journal first, and go through Home Assistant's API. Never edit `automations.yaml`.
- Never report a number the tool didn't count, and never name an entity without checking that it exists.
- No cloud calls. Everything stays between the user's computer and their own Home Assistant.
