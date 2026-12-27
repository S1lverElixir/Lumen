## What changed

## Why

## Checks run

- [ ] `pyflakes bot.py lumen/*.py tests/*.py eval/*.py eval/headless/*.py`
- [ ] `pytest -q`
- [ ] Conditional gate for touched components (proxy, worker, dependencies, Docker)
- [ ] Documentation updated in the owning file from `docs/README.md`

## Risk and rollback

## Owner-only checks

- [ ] Manual smoke test needed (`docs/OPERATIONS.md#manual-smoke-test`)
- [ ] No secrets, `.env` files, chat state or trace files are included
