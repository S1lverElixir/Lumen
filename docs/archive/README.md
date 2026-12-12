# Documentation archive

Frozen, point-in-time reports. Each file describes the repository on the date in its title, uses file names and line references that may no longer match the code, and is not maintained. Current documentation lives in [the docs index](../README.md).

| File | Date | What it is |
|---|---|---|
| [ENGINEERING_AUDIT.md](ENGINEERING_AUDIT.md) | 2026-11-27 | Mission close-out engineering audit (remediation batches I1–I30, review rounds R1–R12). |
| [CLAUDE_PARITY_AUDIT.md](CLAUDE_PARITY_AUDIT.md) | 2026-11-27 | Point-in-time parity audit against Claude; the living status is [CLAUDE_PARITY.md](../CLAUDE_PARITY.md). |
| [REVIEW-2026-11-05.md](REVIEW-2026-11-05.md) | 2026-11-05 | Response-quality review made before the provider cut. |
| [UI-REDESIGN-2026-12-08.md](UI-REDESIGN-2026-12-08.md) | 2026-12-08 | Requirements analysis and redesign spec behind the settings panel, `/lang` removal and first-run language flow; shipped in PR #82, current behavior is in [../CLAUDE_PARITY.md](../CLAUDE_PARITY.md) and [../../README.md](../../README.md). |
| [audit-trim.md](audit-trim.md) | 2026-10-05 | Test/code trimming proposal (Russian original). |
| [persona-measurements-2026-11.md](persona-measurements-2026-11.md) | 2026-11 | Persona, search and offline measurement narratives moved out of `PROMPT_EVAL.md`. |
| [TIKTOK_AUDIT_2026-12-12.md](TIKTOK_AUDIT_2026-12-12.md) | 2026-12-12 | TikTok pipeline audit: findings F1–F12 and N1–N5. |
| [TIKTOK_AUDIT_CROSSCHECK_2026-12-12.md](TIKTOK_AUDIT_CROSSCHECK_2026-12-12.md) | 2026-12-12 | Independent cross-check of the TikTok audit findings. |
| [TIKTOK_FIX_REVIEW_2026-12-12.md](TIKTOK_FIX_REVIEW_2026-12-12.md) | 2026-12-12 | First adversarial review of the TikTok fix set. |
| [TIKTOK_FIX_REVIEW_2026-12-12_ROUND2.md](TIKTOK_FIX_REVIEW_2026-12-12_ROUND2.md) | 2026-12-12 | Second adversarial review of the TikTok fix set. |
| [TIKTOK_FIX_REVIEW_2026-12-12_ROUND3.md](TIKTOK_FIX_REVIEW_2026-12-12_ROUND3.md) | 2026-12-12 | Third adversarial review of the TikTok fix set. |
| [TIKTOK_FIX_REVIEW_2026-12-12_ROUND4.md](TIKTOK_FIX_REVIEW_2026-12-12_ROUND4.md) | 2026-12-12 | Fourth and final adversarial review of the TikTok fix set. |
| [TIKTOK_FINAL_VERIFICATION_2026-12-12.md](TIKTOK_FINAL_VERIFICATION_2026-12-12.md) | 2026-12-12 | Independent acceptance verification of the TikTok fix set. |

The machine-readable ledger and its validator behind the engineering audit were removed from the repository on 2026-12-06 to keep a 9.4 MB generated artifact out of version control. Retrieve them from git when needed:

```bash
git show 0a850d9:audit/engineering-audit.jsonl > engineering-audit.jsonl
git show 0a850d9:audit/validate_inventory.py > validate_inventory.py
```

The report's pinned baseline revision is `4b5efc7`; the ledger itself was added in `0a850d9`.

Reports are added here only when they have lasting reference value. New operational documentation belongs in `docs/`, not in this directory.
