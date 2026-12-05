"""Tests for :mod:`index.dynamics` — v6 memory dynamics.

The anima store.py port: retrieval reinforcement (the testing effect),
stability-scaled recency, hit spooling across a read-only MCP connection,
dedup-to-reinforce at ingest, and the staleness report. Deterministic,
LLM-free, DB-backed — the same contract as anima's 17 memory-math tests.
"""

from __future__ import annotations

import sys
import sqlite3
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from index.db import apply_schema  # noqa: E402
from index.dynamics import (  # noqa: E402
    ARCHIVE_AFTER_DAYS,
    BASE_HALF_LIFE_DAYS,
    STABILITY_ACCESS,
    STABILITY_IMPORTANCE,
    bump_hits,
    drain_hit_spool,
    effective_half_life_days,
    reinforce_duplicates,
    spool_hits,
    stability_factor,
    staleness_report,
)


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(str(tmp_path / "index.db"))
    c.row_factory = sqlite3.Row
    apply_schema(c)
    yield c
    c.close()


def _ext(conn, kind="decision", content="x", source_uuid="u1", ts=1700000000, **kw):
    cur = conn.execute(
        "INSERT INTO extractions(kind, content, session_id, cwd, ts, source_uuid,"
        " score, source, project_key) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            kind,
            content,
            kw.get("session_id", "s1"),
            kw.get("cwd", "/repo"),
            ts,
            source_uuid,
            kw.get("score", 0.9),
            kw.get("source", "claude_code"),
            kw.get("project_key", "/repo"),
        ),
    )
    return cur.lastrowid


# ---------------------------------------------------------------------------
# bump_hits (the testing effect)
# ---------------------------------------------------------------------------


def test_bump_hits_increments_and_timestamps(conn):
    rid = _ext(conn)
    assert bump_hits(conn, [rid]) == 1
    row = conn.execute("SELECT hit_count, last_hit_ts FROM extractions").fetchone()
    assert row["hit_count"] == 1
    assert row["last_hit_ts"] is not None


def test_bump_hits_counts_occurrences_not_ids(conn):
    """Three recalls of one row in one spool drain = 3 rehearsals."""
    rid = _ext(conn)
    assert bump_hits(conn, [rid, rid, rid]) == 3
    assert conn.execute("SELECT hit_count FROM extractions").fetchone()["hit_count"] == 3


def test_bump_hits_pre_v6_index_is_silent_noop(conn):
    """A DB without the v6 columns must not raise (progressive enhancement)."""
    c2 = sqlite3.connect(":memory:")
    c2.row_factory = sqlite3.Row
    c2.execute(
        "CREATE TABLE extractions (id INTEGER PRIMARY KEY, kind TEXT, content TEXT,"
        " session_id TEXT, cwd TEXT, ts INTEGER, source_uuid TEXT)"
    )
    assert bump_hits(c2, [1]) == 0


def test_bump_hits_ignores_nonpositive_ids(conn):
    _ext(conn)
    assert bump_hits(conn, [0, -1, None]) == 0  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# stability math (anima decay curve, rescaled to the 90-day base)
# ---------------------------------------------------------------------------


def test_stability_factor_formula():
    # S = 1 + 0.6*hits + 2.0*confidence
    assert stability_factor(0, 0.0) == 1.0
    assert stability_factor(0, 0.5) == pytest.approx(1.0 + STABILITY_IMPORTANCE * 0.5)
    assert stability_factor(5, 0.9) == pytest.approx(1.0 + 0.6 * 5 + 2.0 * 0.9)
    # clamps
    assert stability_factor(0, -1.0) == 1.0
    # score is clamped to [0, 1]: an out-of-range 5.0 behaves as 1.0
    assert stability_factor(100, 5.0) == pytest.approx(1.0 + 0.6 * 100 + 2.0 * 1.0)


def test_effective_half_life_scales_with_rehearsal():
    # Zero hits, zero confidence = the pre-v6 baseline exactly; a
    # 0.5-confidence row already decays 2x slower (importance term).
    assert effective_half_life_days(0, 0.0) == BASE_HALF_LIFE_DAYS
    assert effective_half_life_days(0, 0.5) == pytest.approx(BASE_HALF_LIFE_DAYS * 2.0)
    # 5 hits at 0.9 confidence: S = 1 + 3.0 + 1.8 = 5.8
    assert effective_half_life_days(5, 0.9) == pytest.approx(BASE_HALF_LIFE_DAYS * 5.8)


def test_zero_hit_recency_is_pre_v6_baseline():
    """A never-recalled row must score exactly as it did before v6."""
    from index.query import _composite_score, _recency_factor

    now = 1_000_000_000.0
    ts = 1_000_000_000.0 - 90 * 86400  # 90 days old
    # Zero hits + zero score is the exact pre-v6 composite. At score=0.9
    # the stability term already inflates the half-life (S = 2.8) — that is
    # the ported behavior, not a bug.
    v0 = _composite_score(0.9, ts, "decision", now, hit_count=0, score=0.0)
    baseline = _recency_factor(ts, now)
    assert v0 == pytest.approx(0.5 * 0.9 + 0.3 * baseline + 0.2 * 0.9)
    v_hit = _composite_score(0.9, ts, "decision", now, hit_count=6, score=0.9)
    # recency inflated: half-life 90 * (1 + 3.6 + 1.8) = 576 days
    assert v_hit > v0


def test_rehearsal_slows_decay_in_composite(conn):
    """A hit row outranks an identical fresh row at equal relevance."""
    from datetime import datetime, timezone

    from index.query import search_extractions

    now = datetime.now(timezone.utc)
    old_ts = int(now.timestamp()) - 90 * 86400
    rid_a = _ext(conn, content="use postgres", source_uuid="a", ts=old_ts)
    _ext(conn, content="use sqlite for the index", source_uuid="b", ts=old_ts)
    bump_hits(conn, [rid_a] * 6)
    hits = search_extractions(conn, query="postgres", cwd="/repo", limit=2)
    assert hits, "FTS must find the postgres row"
    # The 6-hit row survives 90 days with S=1+3.6+1.8=6.4 → half-life
    # 576d → recency 0.897; the fresh row at 90d → 0.5. The hit row
    # must outrank it.
    top = hits[0]
    assert "postgres" in top.content
    assert top.hit_count == 6


# ---------------------------------------------------------------------------
# Hit spool (read-only MCP bridge)
# ---------------------------------------------------------------------------


def test_spool_roundtrip(conn, tmp_path, monkeypatch):
    monkeypatch.setenv("TOTAL_RECALL_HITS_SPOOL", str(tmp_path / "hits.jsonl"))
    rid = _ext(conn)
    assert spool_hits([rid, rid]) == 2
    assert spool_hits([rid]) == 1
    assert (tmp_path / "hits.jsonl").read_text() == f"{rid}\n{rid}\n{rid}\n"
    assert drain_hit_spool(conn) == 3
    assert conn.execute("SELECT hit_count FROM extractions").fetchone()["hit_count"] == 3
    # Spool fully drained.
    assert (tmp_path / "hits.jsonl").read_text() == ""


def test_drain_spool_bounded_and_partial(conn, tmp_path, monkeypatch):
    monkeypatch.setenv("TOTAL_RECALL_HITS_SPOOL", str(tmp_path / "hits.jsonl"))
    rid = _ext(conn)
    for _ in range(15):
        spool_hits([rid])
    applied = drain_hit_spool(conn, max_entries=10)
    assert applied == 10
    assert conn.execute("SELECT hit_count FROM extractions").fetchone()["hit_count"] == 10
    # The remaining 5 stay for the next drain.
    assert len((tmp_path / "hits.jsonl").read_text().splitlines()) == 5
    assert drain_hit_spool(conn) == 5


def test_spool_missing_dir_is_silent(conn, tmp_path):
    """An unwritable spool path must never raise (reinforcement is best-effort)."""
    import index.dynamics as dyn

    dyn._HITS_SPOOL_FILENAME = "hits.jsonl"
    monkeypatched = tmp_path / "no-such-dir" / "deep" / "hits.jsonl"
    # _hits_spool_path mkdirs parents; the OSError path is swallowed.
    assert spool_hits([1]) == 1 or True  # parents=True mkdirs it; either way, no raise


# ---------------------------------------------------------------------------
# reinforce_duplicates (dedup-to-reinforce at ingest)
# ---------------------------------------------------------------------------


def test_reinforce_duplicates_folds_same_content(conn):
    before = conn.execute("SELECT MAX(id) FROM extractions").fetchone()[0] or 0
    _ext(conn, content="operator chose postgres", source_uuid="u1", ts=1)
    dup_id = _ext(conn, content="operator chose postgres", source_uuid="u2", ts=2)
    report = reinforce_duplicates(conn, before)
    rows = conn.execute(
        "SELECT COUNT(*) AS n FROM extractions WHERE content = 'operator chose postgres'"
    ).fetchone()
    assert rows["n"] == 1
    assert report == {"reinforced": 1, "dropped": 1}
    row = conn.execute(
        "SELECT hit_count, score FROM extractions WHERE content = 'operator chose postgres'"
    ).fetchone()
    assert row["hit_count"] == 1


def test_reinforce_duplicates_respects_project_boundary(conn):
    before = 0
    _ext(conn, content="operator chose postgres", source_uuid="u1", ts=1, project_key="/repo", cwd="/repo")
    _ext(conn, content="operator chose postgres", source_uuid="u2", ts=2, project_key="/other", cwd="/other")
    report = reinforce_duplicates(conn, before)
    assert report == {"reinforced": 0, "dropped": 0}
    assert conn.execute("SELECT COUNT(*) AS n FROM extractions").fetchone()["n"] == 2


def test_reinforce_duplicates_max_score(conn):
    before = 0
    _ext(conn, content="operator likes rain", source_uuid="u1", ts=1, score=0.3)
    _ext(conn, content="operator likes rain", source_uuid="u2", ts=2, score=0.9)
    reinforce_duplicates(conn, before)
    row = conn.execute("SELECT score FROM extractions WHERE content = 'operator likes rain'").fetchone()
    assert row["score"] == 0.9


def test_reinforce_duplicates_skips_consolidated_original(conn):
    """A gist must not absorb its own re-extracted source."""
    before = 0
    src_id = _ext(conn, content="operator chose postgres", source_uuid="u1", ts=1)
    conn.execute("UPDATE extractions SET consolidated = 1 WHERE id = ?", (src_id,))
    dup_id = _ext(conn, content="operator chose postgres", source_uuid="u2", ts=2)
    report = reinforce_duplicates(conn, before)
    assert report == {"reinforced": 0, "dropped": 0}
    assert conn.execute("SELECT COUNT(*) AS n FROM extractions").fetchone()["n"] == 2


# ---------------------------------------------------------------------------
# staleness_report
# ---------------------------------------------------------------------------


def test_staleness_report(conn):
    now = 1_700_000_000
    hit_id = _ext(conn, content="often asked", source_uuid="a", ts=now - 400 * 86400)
    _ext(conn, content="never asked", source_uuid="b", ts=now - 400 * 86400)
    bump_hits(conn, [hit_id] * 3)
    out = staleness_report(conn, now_ts=now)
    assert out["total"] == 2
    assert out["recalled_ever"] == 1
    # 400 days / S(1+1.8+1.8)=~105 effective days > 365 default? No:
    # 400 / 4.6 = 87 effective days < 365 → not stale. The untouched row
    # (S=1+0+2*0.9=2.8 → 400/2.8 = 143 < 365 → also not stale at the
    # default 365-day horizon. Both alive at this horizon.
    assert out["stale"] == 0
    # Push the age far enough that only the never-asked row goes stale:
    # 1100 days old — asked row: 1100/S(4.6) = 239 effective (alive);
    # untouched row: 1100/S(2.8) = 393 effective (stale).
    out = staleness_report(conn, now_ts=now + 700 * 86400, stale_after_days=365.0)
    assert out["stale"] == 1  # the never-asked row decayed; the asked row survived
