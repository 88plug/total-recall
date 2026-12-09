# total-recall-plus

Plus pass on **88plug/total-recall** @ `e18f125` (origin/main, 2026-10-20), branch `claude/total-recall-plus`.

## Plus thesis

Keep total-recall's index + conflict layer; import anima's dynamics (retrieval
reinforcement / testing effect, dedup-to-reinforce at ingest, NREM gist
distillation, cross-project reflection, decay with a source-confidence floor,
and a versioned operator brief). That import was the prior session's +2,297-line
WIP, left uncommitted and unverified. This pass landed it clean, fixed the real
bugs hiding in it, closed every open item upstream, and shipped the one
"future hardening" item KNOWN_ISSUES.md had been carrying.

## Layers mined

| Layer | Inventory | Survivors | Ported |
|---|---|---|---|
| Issues | 4 open (all dependabot), 24 closed (all PRs) | 4 live dep bumps | ✅ workflows patched (closes #14 #15 #21 #22) |
| PRs | 28 total, 17 merged | #6 closed-unmerged — deduped: maintainer merged the content directly to main (commits 2f22318, c944489, c9a4b11, release 3fa03f4) | n/a (already present) |
| Branches | 5 remote (main + 4 dependabot) — all PR-backed | 0 (all map to open PRs above) | n/a |
| Forks | 0 network forks | 0 | n/a |
| KNOWN_ISSUES.md | 17 sweep defects — all marked fixed | 1 "future hardening" (doc↔code drift linter) | ✅ `tests/test_doc_drift.py` |

## What landed

### Bug class — silent double-fault in brief polish (`index/gists.py`)
`build_operator_brief`'s LLM path called `generate_json(prompt)` — but the
client signature is `generate_json(system, user, ...)` — a TypeError; the
handler then read an undefined `out` variable — a NameError. Both were
swallowed by the broad fallback `except`, so **every** polish attempt silently
returned the deterministic brief. The distill and reflect paths used the
two-arg shape correctly; only polish was broken. Fixed to match; 3 regression
tests added (polish-used, thin-text-rejected, llm-error-survives). Zero-hit
class sweep: every other `generate_json` call site matches the signature.

### Lint debt — 45 ruff errors in the WIP
11 auto-fixed + 34 manual: F821/F822 (stale `CLUSTER_K` in `__all__`,
`sqlite3` annotation-before-import, undefined `out`), F841 unused vars,
SIM105/110/113/115/118, UP015, I001 (the fix dropped two `# noqa` comments on
re-merged bounds imports — restored), E501, E402. Repo-wide ruff clean;
main was already clean, so all 45 were WIP-introduced.

### KNOWN_ISSUES future-hardening — doc↔code drift linter
`tests/test_doc_drift.py`: markdown link targets across README, CLAUDE.md,
docs/**, commands/*, skills/*/SKILL.md must resolve; backticked
`total-recall <sub>...` references walk the registered click tree (leaf-command
arguments excluded); backticked `--flags` in commands must exist. It caught a
real drift on its first run: `docs/install/cursor.md` referenced a nonexistent
`total-recall mcp` console script (real name: `total-recall-mcp`).

### Dependencies
- mcp 2.0.0 → 2.3.0, click 8.4.1 → 8.5.1 (minor, verified — full suite
  + a real stdio `initialize` handshake against `python -m mcp_server`)
- No patch-level runtime bumps available; lock was in sync with the manifest
- GitHub Actions (closes open PRs #14, #15, #21, #22):
  upload-artifact 7.0.1→7.0.2, download-artifact 8.0.1→8.0.2,
  deploy-pages 5.0.0→5.0.1, action-gh-release 3.0.2→3.0.3

## Verification

- `ruff check .` — clean (baseline main was clean; the 45 WIP errors resolved)
- `pytest -q` — **1652 passed, 60 skipped** (baseline 1602 + 3 polish-path
  regression tests + 47 doc-drift checks); live-ollama and ~/.claude/projects
  skips are environmental, pre-existing
- MCP server boots and answers a real stdio `initialize` on mcp 2.3.0

## Live verification pass (the fixes the suite could not catch)

Ran the real pipeline against the live 669-row index after the commit — which
the unit suite never touches. Two bugs surfaced that only exist at the
read-write connection layer:

- **Lost brief write** — `cmd_consolidate._open_conn` (default isolation) +
  `set_operator_brief` (no commit) = INSERT rolled back on close. The
  consolidate summary reported `changed: 1` while `operator_brief` stayed
  empty. Fixed both ends; regression test uses a default-isolation connection.
- **Duplicate gists** — heuristic fallback lifted identical text from two
  clusters with different source ids; the source_uuid UNIQUE did not collide
  and gists had no content echo guard. Added the same jaccard>=0.85 guard
  `reflect()` uses, seeding it with existing gists and growing it per insert.

The live index was migrated v5 -> v6 (669 rows preserved, backup at
/tmp/opencode/index.db.pre-v6-backup), healed (1 dup gist removed), and the
first two consolidates ran clean: 3 gist clusters, operator brief v2 readable
through the running MCP server (`totalrecall.get_operator_brief`).

## Live profile verification pass (2026-12-09)

Running the v3 rules against the live index (force re-mine) exposed that
the v2 profile itself was vendor noise — every identity field was wrong:

| field | v2 (live) | v3 (live) |
|---|---|---|
| name | Cruise Plan | Andrew Mello (git identity, conf 0.8) |
| email_primary | contain@containerstore.com | andrew@88plug.com (declared, conf 1.0) |
| github_user | openwrt | 88plug (117x, corroborated) |
| handle | paperclipai | 88plug |
| org | example | 88plug |
| banned_providers | milk, th, during, cors | spray (a real owner-manual ban) |
| machines | 512-bit | real hosts with IPs |

Root causes fixed (see CHANGELOG for the full list): role-gating the ban
regex, identity-corroborated email ranking with git-identity declarations
outranking frequency, breaking the email->name->email corroboration
circle, non-circular github_user tokens, org sentence rejection, product
suffixes, digit-leading hostnames, and version-coordinate/reserved-domain
emails. The live MCP server serves the clean profile and brief v4.

## Commits

- `3289268` wip: anima-dynamics import from prior session (preserved verbatim)
- `23b49ff` total-recall-plus: 1 bug class + doc linter + deps (first pass)
- (this pass) fix lost brief write + duplicate gists, with regression tests
