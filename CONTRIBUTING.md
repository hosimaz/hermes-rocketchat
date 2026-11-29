# Contributing

Thanks for helping. Bug reports, fixes and well-scoped features are welcome.

## Before you start

- For anything larger than a small fix, open an issue first so we can agree on
  the approach.
- **Zero core edits.** The plugin talks to Hermes only through the plugin API
  (`ctx.register_platform`, `ctx.register_tool`, …). A change that needs Hermes
  itself to change belongs upstream in Hermes Agent.
- **Mechanical gating stays before the model.** Who and what reaches the agent
  is decided in code, not in prompts. Keep it that way.

## Running the tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
```

The suite never touches the network: the Hermes core is stubbed in
`tests/conftest.py`. To run against a real Hermes checkout instead:

```bash
PYTHONPATH=/path/to/hermes-agent /path/to/hermes-agent/venv/bin/python -m pytest
```

Every behaviour change needs a test. A bug fix starts with a test that fails
without it.

## Pull requests

- Keep each PR to one change, and describe the user-visible effect.
- By contributing you agree that your contribution is licensed under the
  GNU General Public License v3.0 only, like the rest of the project.
- Add an entry to `CHANGELOG.md` under a new version, and bump `version:` in
  `plugin.yaml` (SemVer: a new setting or tool is minor, a fix is a patch).
- Never commit real server URLs, tokens, user ids or usernames — use
  `chat.example.com`, `alice`, `bob` and obviously fake ids in tests and docs.

## Security issues

Please don't open a public issue — see [SECURITY.md](SECURITY.md).
