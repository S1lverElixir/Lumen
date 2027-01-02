# Contributing

Lumen is a personal project. Issues and pull requests may be declined, and there is no outside contribution process or support commitment. If you want to send a fix, keep it small and explain the problem it solves.

## Local setup

Use Python 3.13. Install the runtime and development dependencies:

```bash
pip install -r requirements.txt -r requirements-dev.txt
```

Do not start the bot locally with production credentials unless you own them and a webhook: `python bot.py` is webhook-only on port 7860 and registers `https://$SPACE_HOST/webhook` (default `silverelixir-lumen.hf.space`), so never run it with the production token unless that host is intended. The loopback headless harness is the supported local way and uses only loopback fakes: run the full offline path with `python eval/headless/runner.py --all` (one command, no tokens or network) or one scenario with `python eval/headless/runner.py --scenario plain_stream`. Tests stub the credentials and empty provider keys, so a local `.env` cannot send a test to a live API.

## Gates

Run before opening a pull request:

```bash
ruff check bot.py lumen tests eval
pytest -q
```

Coverage: CI runs `coverage run --branch --source=lumen,bot -m pytest -q` and fails below 88% total. Reproduce locally with the same two commands (`coverage` is pinned in `requirements-dev.txt`). The weakest modules are listed by `coverage report --sort=cover`.

Conditional gates for touched components:

- `proxy/`: `deno test proxy/proxy_test.ts`, `deno check proxy/proxy.ts`, `deno lint proxy/proxy.ts`.
- `worker/`: `node --test worker/worker.test.ts`.
- `.github/` or `.github/dependabot.yml`: `zizmor --offline --collect=all .` and actionlint (CI uses pinned 1.7.12).
- `requirements.txt`: `pip-audit -r requirements.txt`.
- Packaging changes: `docker build -t lumen:ci .`.

New tests must fail on the old behavior and pass on the fixed one. A bug fix without a reaching test needs a stated reason.

## Pull requests

Work on a branch, keep commits small and logical, and use English commit subjects. Do not commit secrets, `.env`, chat state or trace files. Describe what changed and why, list the gates you actually ran, and name any risk or rollback.

Changes that touch bot-visible strings go through `lumen/locales/` and need every language file. Changes to behavior update the owning document from the [documentation index](docs/README.md) in the same pull request.

## AI coding agents

Agents follow [AGENTS.md](AGENTS.md); it is the canonical policy for this repository. Start from the documentation index it links.
