# Contributing

Lumen is a personal project. Issues and pull requests may be declined, and there is no outside contribution process or support commitment. If you want to send a fix, keep it small and explain the problem it solves.

## Local setup

Use Python 3.13. Install the runtime and development dependencies:

```bash
pip install -r requirements.txt -r requirements-dev.txt
```

Do not start the bot locally unless you own live credentials and a webhook. Tests stub the credentials and empty provider keys, so a local `.env` cannot send a test to a live API.

## Gates

Run before opening a pull request:

```bash
pyflakes bot.py lumen/*.py tests/*.py
pytest -q
```

Conditional gates for touched components:

- `proxy/`: `deno test proxy/proxy_test.ts`, `deno check proxy/proxy.ts`, `deno lint proxy/proxy.ts`.
- `worker/`: `node --test worker/worker.test.ts`.
- `requirements.txt`: `pip-audit -r requirements.txt`.
- Packaging changes: `docker build -t lumen:ci .`.

New tests must fail on the old behavior and pass on the fixed one. A bug fix without a reaching test needs a stated reason.

## Pull requests

Work on a branch, keep commits small and logical, and use Russian commit subjects, matching the repository convention. Do not commit secrets, `.env`, chat state or trace files. Describe what changed and why, list the gates you actually ran, and name any risk or rollback.

Changes that touch bot-visible strings go through `lumen/lang.py` and need every language pack. Changes to behavior update the owning document from the [documentation index](docs/README.md) in the same pull request.

## AI coding agents

Agents follow [AGENTS.md](AGENTS.md); it is the canonical policy for this repository. Start from the documentation index it links.
