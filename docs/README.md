# Documentation index

Living documentation for Lumen. Each file owns one area of the system; when behavior changes, update the owning file in the same task.

| Document | Purpose | Read before |
|---|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | System shape, request lifecycle, module map, streaming, storage, error tracking, deploy topology. | Structural changes or first contact with the codebase. |
| [ROUTING_AND_SEARCH.md](ROUTING_AND_SEARCH.md) | Providers, route matrix, reasoning effort, external search, the agent loop, page reading. | Routing, provider, search or page-read work. |
| [PIPELINES.md](PIPELINES.md) | Image generation, TikTok, text-to-speech, voice input, captionless media. | Changes to any feature pipeline. |
| [SECURITY_MODEL.md](SECURITY_MODEL.md) | Injection and leak defenses, parser privacy, logging and Sentry, relay SSRF. | Security, privacy or auth changes. |
| [OPERATIONS.md](OPERATIONS.md) | Deploy paths, proxy setup, diagnostics, backup, secret rotation, manual smoke test. | Deploy, release or relay work. |
| [INVARIANTS.md](INVARIANTS.md) | Current contracts for state, streaming, media, search, logging and deploy. | Any change touching those areas. |
| [ENVIRONMENT.md](ENVIRONMENT.md) | Every environment variable, its default, and hardcoded limits. | Environment, default or limit changes. |
| [PROMPT_EVAL.md](PROMPT_EVAL.md) | Persona rubric, question corpus, measurement method. | Persona or eval work. |
| [CLAUDE_PARITY.md](CLAUDE_PARITY.md) | Reference notes on Claude behavior and the parity matrix. | Telegram layout, formatting or parity work. |

Related material outside this directory:

- [README.md](../README.md): user-facing overview, deploy quickstart, commands.
- [AGENTS.md](../AGENTS.md): canonical policy for AI coding agents.
- [SECURITY.md](../SECURITY.md): vulnerability reporting.
- [CONTRIBUTING.md](../CONTRIBUTING.md): local setup, gates and pull-request flow.
- [eval/README.md](../eval/README.md): offline checks, live probes, headless scenarios and the persona corpus.
- [lumen/locales/](../lumen/locales): localized bot strings in 25 languages, one JSON file per language.

Conventions: living documents are written in US English and present tense, describe current behavior, and link instead of duplicating. Tests protect executable contracts; dated run logs belong in the eval output, not in the repository. `AGENTS.md` remains the single source of agent policy; this index only routes readers.
