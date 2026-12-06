"""Memory dynamics for extractions — the anima testing-effect port.

Three mechanisms, all ported from huodebing-alt/anima ``store.py`` (MIT)
and adapted to total-recall's scale and schema:

1. **Reinforce on model-initiated recall** (:func:`bump_hits`). Every hit
   the *model* asked for (MCP ``recall`` tool) bumps ``hit_count`` /
   ``last_hit_ts``. Hook injections (SessionStart, UserPromptSubmit) never
   reinforce — the system surfacing context on every prompt is not
   attention; the operator asking about a fact is.

2. **Stability-scaled recency** (:func:`stability_factor`). Anima's decay
   curve — ``stability = 1 + 0.6 * accesses + 2.0 * importance`` — grows
   the recency half-life with rehearsal and extractor confidence. A
   decision recalled monthly outlives an untouched one; a zero-hit row
   scores exactly as it did pre-v6.

3. **Dedup-to-reinforce at ingest** (:func:`reinforce_duplicates`). The
   same content re-extracted in a later session is not a second row — the
   original row is bumped (``hit_count + 1``, ``score = max(old, new)``)
   and the duplicate insert is dropped. Repetition is rehearsal.

Plus the weekly **decay pass** (:func:`decay_extractions`) for
``total-recall consolidate`` — archive (not delete) cold, never-recalled
extractions whose gist-equivalent already exists, mirroring anima's
soft-forgetting stage.

All functions are SQLite-only and side-effect explicit; no function here
talks to an LLM. Deterministic, unit-testable — the same contract as
anima's 17 LLM-free memory-math tests.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

__all__ = [
    "HITS_SPOOL_FILENAME",
    "STABILITY_ACCESS",
    "STABILITY_IMPORTANCE",
    "BASE_HALF_LIFE_DAYS",
    "CONSOLIDATED_DECAY_MULT",
    "ARCHIVE_AFTER_DAYS",
    "bump_hits",
    "stability_factor",
    "reinforce_duplicates",
    "staleness_report",
    "spool_hits",
    "drain_hit_spool",
    "get_operator_brief",
    "set_operator_brief",
]

# Anima store.py defaults, rescaled from its 24h-recency-tau to our
# 90-day half-life base (index.decay.HALF_LIFE_DAYS). Each model-initiated
# hit grows the effective half-life; each point of extractor confidence
# (extractions.score, 0-1) grows it further.
STABILITY_ACCESS = 0.6
STABILITY_IMPORTANCE = 2.0
BASE_HALF_LIFE_DAYS = 90.0

# Consolidated rows (folded into a gist) decay faster: their durable
# knowledge lives in the gist (anima: 1.6x for consolidated episodics).
CONSOLIDATED_DECAY_MULT = 1.6

# Soft-forget horizon: an archived extraction older than this is deleted.
ARCHIVE_AFTER_DAYS = 180


def bump_hits(conn: sqlite3.Connection, extraction_ids: list[int]) -> int:
    """Reinforce the extractions a model-initiated recall actually returned.

    ``hit_count += 1``, ``last_hit_ts = now`` for each id, one batched
    UPDATE. Returns the number of rows actually touched. Idempotent per
    call; safe on any schema version (no-ops with 0 ids or missing column
    — the v6 migration adds the columns).

    Call this ONLY from model-initiated retrieval paths (MCP ``recall``).
    The hook injectors (SessionStart, UserPromptSubmit) must call
    ``search_extractions`` directly so their reads stay free.
    """
    seen: dict[int, int] = {}
    for i in extraction_ids:
        if i and int(i) > 0:
            seen[int(i)] = seen.get(int(i), 0) + 1
    if not seen:
        return 0
    now = int(time.time())
    try:
        # One UPDATE per unique id, +n for its occurrence count: the spool
        # legitimately holds the same id many times (many recalls of one
        # row across sessions), and each occurrence is one rehearsal.
        conn.executemany(
            "UPDATE extractions SET hit_count = hit_count + ?, last_hit_ts = ? WHERE id = ?",
            [(n, now, rid) for rid, n in seen.items()],
        )
    except sqlite3.OperationalError:
        # Pre-v6 DB the caller hasn't migrated — reinforcement is a
        # progressive enhancement, never a hard dependency.
        log.debug("bump_hits: extractions.hit_count missing (pre-v6 index)")
        return 0
    return sum(seen.values())


def stability_factor(hit_count: int, score: float, consolidated: int = 0) -> float:
    """Anima's stability: how much slower this row decays than a cold one.

    ``S = 1 + 0.6*hit_count + 2.0*max(0, score)`` — score is the extractor
    confidence in [0, 1] (anima's importance). ``hit_count == 0`` and
    ``score == 0`` give S = 1 (the pre-v6 baseline half-life, unchanged).
    """
    return 1.0 + STABILITY_ACCESS * max(0, int(hit_count)) + STABILITY_IMPORTANCE * max(
        0.0, min(1.0, float(score))
    )


def effective_half_life_days(hit_count: int, score: float, consolidated: int = 0) -> float:
    """The recency half-life this row currently deserves, in days.

    Query-time use (index.query._composite_score): a row with 5 hits and
    score 0.8 has S = 1 + 3.0 + 1.6 = 5.6, so its 90-day base half-life
    becomes ~504 days — recalled facts survive years.
    """
    return BASE_HALF_LIFE_DAYS * stability_factor(hit_count, score, consolidated)


def reinforce_duplicates(
    conn: sqlite3.Connection, before_id: int, now_ts: int | None = None
) -> dict[str, int]:
    """Dedup-to-reinforce: fold same-content re-extractions into the original.

    After a commit that inserted extractions with ids > ``before_id``, find
    each new row that exactly duplicates an older row (same kind, same
    content, same project_key — the same fact restated in a later session).
    The original is bumped (``hit_count + 1``, ``last_hit_ts = now``,
    ``score = max(old, new)``) and the duplicate is deleted. Repetition is
    rehearsal, not hoarding (anima ``store.remember``'s dedup-to-reinforce,
    ported to an exact-text match — the corpus scale makes per-row embedding
    cosine at ingest unaffordable, and extractors emit deterministic text
    for the same fact, so exact content is the right key).

    Never matches across projects: the same words in two repos are two
    facts. Never matches a gist against its sources (``consolidated`` rows
    are exempt on the *original* side so a re-extracted source doesn't
    absorb its own distilled gist, and gist kind is distinct anyway).

    Returns ``{"reinforced": n, "dropped": n}``. Best-effort: any error
    logs and returns zeros — this must never fail an ingest.
    """
    out = {"reinforced": 0, "dropped": 0}
    if before_id < 0:
        return out
    now = int(now_ts if now_ts is not None else time.time())
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(extractions)").fetchall()}
        if "hit_count" not in cols:
            return out  # pre-v6 index; skip silently
        rows = conn.execute(
            "SELECT id, kind, content, project_key, score FROM extractions"
            " WHERE id > ?",
            (before_id,),
        ).fetchall()
        for row in rows:
            older = conn.execute(
                """
                SELECT id, score FROM extractions
                 WHERE kind = ? AND content = ? AND project_key IS ?
                   AND id < ? AND consolidated = 0
                 ORDER BY id ASC LIMIT 1
                """,
                (row["kind"], row["content"], row["project_key"], row["id"]),
            ).fetchone()
            if older is None:
                continue
            conn.execute(
                "UPDATE extractions SET hit_count = hit_count + 1, last_hit_ts = ?,"
                " score = MAX(score, ?) WHERE id = ?",
                (now, float(row["score"] or 0.5), older["id"]),
            )
            conn.execute(
                "DELETE FROM extractions WHERE id = ?", (row["id"],)
            )
            out["reinforced"] += 1
            out["dropped"] += 1
    except sqlite3.Error as exc:  # noqa: BLE001 — never fail an ingest
        log.warning("reinforce_duplicates skipped: %s", exc)
        return out
    return out


def staleness_report(
    conn: sqlite3.Connection,
    *,
    stale_after_days: float = 365.0,
    now_ts: int | None = None,
) -> dict[str, int]:
    """Report how many extractions are stale under stability-scaled age.

    This is a READ-ONLY report for the consolidate pass — raw extractions
    are the audit trail and are never hard-deleted by age here (the
    auto-dream cleanup owns superseded-row deletes). A row's effective age
    is days-since-last-hit (falling back to ``ts``) divided by its stability
    factor, so a recalled fact ages slower than an untouched one. Returns
    ``{"total": n, "recalled_ever": n, "stale": n, "consolidated": n}``.
    """
    now = int(now_ts if now_ts is not None else time.time())
    try:
        rows = conn.execute(
            "SELECT ts, last_hit_ts, hit_count, score, consolidated FROM extractions"
        ).fetchall()
    except sqlite3.OperationalError:
        return {"total": 0, "recalled_ever": 0, "stale": 0, "consolidated": 0}
    out = {"total": 0, "recalled_ever": 0, "stale": 0, "consolidated": 0}
    for r in rows:
        out["total"] += 1
        try:
            ts, lht, hits, score, cons = (
                r["ts"], r["last_hit_ts"], r["hit_count"], r["score"], r["consolidated"]
            )
        except (IndexError, KeyError):
            ts, lht, hits, score, cons = r[0], r[1], r[2], r[3], r[4]
        if hits:
            out["recalled_ever"] += 1
        if cons:
            out["consolidated"] += 1
        last = lht if lht else ts
        if last is None:
            continue
        age_days = (now - int(last)) / 86400.0
        if age_days / stability_factor(hits or 0, score or 0.5) > stale_after_days:
            out["stale"] += 1
    return out


# ---------------------------------------------------------------------------
# Hit spool (read-only-MCP bridge)
# ---------------------------------------------------------------------------

# The MCP server opens the index read-only (mode=ro), so reinforcement
# cannot write hit_count at recall time. Instead the recall tool appends
# each surfaced extraction id to a sidecar JSONL spool next to the index
# (``<index-dir>/recall_hits.jsonl``), and the next writable pass (ingest
# stop hook, consolidate timer) drains it via :func:`drain_hit_spool`.
# Appends are atomic-enough for a spool (one JSON int per line, O_APPEND);
# a crash between append and drain loses at most one hit's worth of
# reinforcement.

HITS_SPOOL_FILENAME = "recall_hits.jsonl"


def _hits_spool_path() -> Path:
    """The spool file, next to whatever index the caller has open.

    Resolved from TOTAL_RECALL_HITS_SPOOL (absolute override) or the
    plugin data dir (TOTAL_RECALL_DATA_DIR / XDG data dir), matching
    index.db's resolution order in index.db.
    """
    from pathlib import Path

    override = os.environ.get("TOTAL_RECALL_HITS_SPOOL", "").strip()
    if override:
        return Path(override)
    env_dir = os.environ.get("TOTAL_RECALL_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir) / HITS_SPOOL_FILENAME
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg) / "total-recall" / HITS_SPOOL_FILENAME
    return Path.home() / ".local" / "share" / "total-recall" / HITS_SPOOL_FILENAME


def spool_hits(extraction_ids: list[int]) -> int:
    """Append surfaced extraction ids to the hit spool (read-only safe).

    Returns the number appended. Best-effort: any error (unwritable dir,
    disk full) is swallowed — reinforcement must never fail a recall.
    """
    ids = [int(i) for i in extraction_ids if i and int(i) > 0]
    if not ids:
        return 0
    try:
        path = _hits_spool_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            for i in ids:
                fh.write(f"{i}\n")
        return len(ids)
    except OSError as exc:
        log.debug("spool_hits skipped: %s", exc)
        return 0


def drain_hit_spool(conn: sqlite3.Connection, *, max_entries: int = 10000) -> int:
    """Drain the hit spool into hit_count/last_hit_ts (one bump per line).

    Called from a writable connection (ingest stop hook, consolidate timer).
    Returns the number of hits applied. ``max_entries`` bounds one drain so
    an unbounded spool can't stall an ingest; the remainder stays for the
    next pass. Idempotent per id: a duplicate line in the spool is a
    duplicate recall of the same row, which is still one more rehearsal
    (access_count semantics), so duplicates are NOT deduped.
    """
    try:
        path = _hits_spool_path()
        if not path.is_file():
            return 0
    except OSError:
        return 0
    lines: list[int] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    lines.append(int(line))
                except ValueError:
                    continue
                if len(lines) >= max_entries:
                    break
    except OSError:
        return 0
    if not lines:
        # Empty spool: still truncate so a crashed writer between append
        # and drain doesn't loop an empty file forever.
        with contextlib.suppress(OSError):
            path.write_text("")
        return 0
    applied = bump_hits(conn, lines)
    # Rewrite the spool minus exactly the first len(lines) parsable ints
    # (a concurrent append between the read above and this write is
    # preserved; corrupt lines are dropped).
    try:
        with open(path, encoding="utf-8") as fh:
            all_lines = [ln.strip() for ln in fh if ln.strip()]
    except OSError:
        return applied
    seen = 0
    out: list[str] = []
    for ln in all_lines:
        try:
            int(ln)
        except ValueError:
            continue
        if seen < len(lines):
            seen += 1
            continue
        out.append(ln)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            for ln in out:
                fh.write(ln + "\n")
    except OSError:
        pass
    return applied


# ---------------------------------------------------------------------------
# Operator brief (anima self-model port; see index.gists.build_operator_brief)
# ---------------------------------------------------------------------------


def get_operator_brief(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Return the current brief as ``{text, version, updated_ts, sources}`` or None."""
    try:
        row = conn.execute(
            "SELECT text, version, updated_ts, sources_json FROM operator_brief WHERE id = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    try:
        text, version, updated_ts, sources_json = row[0], row[1], row[2], row[3]
    except (IndexError, KeyError):
        text, version, updated_ts, sources_json = (
            row["text"], row["version"], row["updated_ts"], row["sources_json"]
        )
    try:
        sources = json.loads(sources_json) if sources_json else []
    except (TypeError, ValueError, json.JSONDecodeError):
        sources = []
    return {
        "text": text,
        "version": int(version or 1),
        "updated_ts": int(updated_ts or 0),
        "sources": sources,
    }


def set_operator_brief(
    conn: sqlite3.Connection, text: str, sources: list[str] | None = None
) -> int:
    """Write a new brief version; returns the new version number."""
    now = int(time.time())
    prev = get_operator_brief(conn)
    version = (prev["version"] + 1) if prev else 1
    conn.execute(
        """
        INSERT INTO operator_brief (id, text, version, updated_ts, sources_json)
        VALUES (1, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            text = excluded.text, version = excluded.version,
            updated_ts = excluded.updated_ts, sources_json = excluded.sources_json
        """,
        (text, version, now, json.dumps(sources or [])),
    )
    # Durably persist: with a default-isolation caller (e.g. the raw
    # connections in cmd_consolidate), the INSERT sits in an implicit
    # transaction that close() would roll back. commit() is a no-op on
    # autocommit connections, so this is safe for every caller.
    conn.commit()
    return version
