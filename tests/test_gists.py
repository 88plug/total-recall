"""Tests for :mod:`index.gists` — NREM clustering, gist idempotency, reflection
echo guard, and the operator brief (deterministic path, no LLM).

Mirrors anima's test posture: deterministic, LLM-free, DB-backed.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from index.db import apply_schema  # noqa: E402
from index.dynamics import get_operator_brief, set_operator_brief  # noqa: E402
from index.gists import (  # noqa: E402
    CLUSTER_SOURCE_KINDS,
    build_operator_brief,
    consolidate_gists,
    reflect,
)


@pytest.fixture()
def conn(tmp_path: Path):
    import sqlite3

    c = sqlite3.connect(str(tmp_path / "index.db"))
    c.row_factory = sqlite3.Row
    apply_schema(c)
    yield c
    c.close()


def _ext(conn, kind, content, uuid, days_ago=10, score=0.9, project="/repo"):
    ts = int(time.time()) - days_ago * 86400
    conn.execute(
        "INSERT INTO extractions(kind, content, session_id, cwd, ts, source_uuid,"
        " score, source, project_key) VALUES (?,?,?,?,?,?,?,?,?)",
        (kind, content, "s1", project, ts, uuid, score, "claude_code", project),
    )
    return conn.execute("SELECT MAX(id) FROM extractions").fetchone()[0]


def test_cluster_source_kinds_exclude_gists():
    assert "gist" not in CLUSTER_SOURCE_KINDS
    assert "insight" not in CLUSTER_SOURCE_KINDS
    assert "decision" in CLUSTER_SOURCE_KINDS


def test_consolidate_clusters_paraphrases_same_project(conn):
    _ext(conn, "decision", "operator chose postgres for the session index", "u1")
    _ext(conn, "decision", "operator chose Postgres for the session-index", "u2")
    # exact dup, other uuid
    _ext(conn, "decision", "operator chose postgres for the session index", "u3")
    report = consolidate_gists(conn, llm=None)
    # The paraphrase cluster (u1/u2) distilled into one heuristic gist; u3
    # is an exact-content duplicate of u1 — MIN_CLUSTER=2 clustering by token
    # overlap: all three land in one cluster of 3.
    assert report["clusters"] >= 1
    assert report["gists"] >= 1
    assert report["heuristic"] == report["gists"]
    rows = conn.execute(
        "SELECT id, content, consolidated FROM extractions WHERE kind = 'decision'"
    ).fetchall()
    assert all(r["consolidated"] == 1 for r in rows), "clustered sources must be marked"
    gists = conn.execute(
        "SELECT content, links, context_json FROM extractions WHERE kind = 'gist'"
    ).fetchall()
    assert gists, "a gist row must exist"
    import json

    links = json.loads(gists[0]["links"])
    assert len(links) == 3


def test_consolidate_respects_project_boundary(conn):
    _ext(conn, "decision", "operator chose postgres for the session index", "u1", project="/repo")
    _ext(conn, "decision", "operator chose postgres for the session index", "u2", project="/other")
    report = consolidate_gists(conn, llm=None)
    # Same content, different projects: no cluster (project_key differs).
    assert report["clusters"] == 0
    n = conn.execute("SELECT COUNT(*) AS n FROM extractions WHERE kind='gist'").fetchone()["n"]
    assert n == 0


def test_consolidate_is_idempotent(conn):
    _ext(conn, "decision", "operator chose postgres for the session index", "u1")
    _ext(conn, "decision", "operator chose Postgres for the session-index", "u2")
    r1 = consolidate_gists(conn, llm=None)
    r2 = consolidate_gists(conn, llm=None)
    assert r1["gists"] >= 1
    assert r2["gists"] == 0, "second run must not re-distill consolidated rows"
    n = conn.execute("SELECT COUNT(*) AS n FROM extractions WHERE kind='gist'").fetchone()["n"]
    assert n == r1["gists"], "no duplicate gists on re-run"


def test_consolidate_skips_singletons(conn):
    """A lone low-importance row teaches nothing (anima: replaying a single
    trivial memory teaches nothing) — MIN_CLUSTER=2 keeps it unconsolidated."""
    _ext(conn, "domain_fact", "operator touched a file once", "u1", score=0.3)
    report = consolidate_gists(conn, llm=None)
    assert report["clusters"] == 0
    assert conn.execute("SELECT consolidated FROM extractions").fetchone()["consolidated"] == 0


def test_gist_kind_priority_between_fact_and_rule():
    from index.query import _KIND_PRIORITY

    assert _KIND_PRIORITY["gist"] > _KIND_PRIORITY["domain_fact"]
    assert _KIND_PRIORITY["gist"] < _KIND_PRIORITY["decision"]


def test_reflect_requires_llm(conn):
    """No LLM → no insights (there is no meaningful heuristic reflection)."""
    assert reflect(conn, llm=None) == []
    class _Dead:
        available = False

    assert reflect(conn, llm=_Dead()) == []


def test_operator_brief_deterministic(conn):
    _ext(conn, "decision", "operator chose postgres for the session index", "u1")
    _ext(conn, "decision", "operator chose Postgres for the session-index", "u2")
    consolidate_gists(conn, llm=None)
    text = build_operator_brief(conn, llm=None)
    assert "postgres" in text.lower()
    brief = get_operator_brief(conn)
    assert brief is not None
    assert brief["version"] == 1
    assert "gists" in brief["sources"]
    # Version bump on rewrite
    set_operator_brief(conn, "second version")
    assert get_operator_brief(conn)["version"] == 2
    assert get_operator_brief(conn)["text"] == "second version"


def test_operator_brief_reads_profile_tables(conn):
    conn.execute(
        """
        INSERT INTO standing_decisions (topic, chose, scope, first_asserted_ts,
            last_reasserted_ts, assertion_count)
        VALUES ('deploy pipeline', 'blue-green with canary prompts', 'project', 1, 2, 3)
        """
    )
    text = build_operator_brief(conn, llm=None)
    assert "blue-green" in text
    assert "deploy pipeline" in text


# ---------------------------------------------------------------------------
# Brief polish (LLM path) — regression: the polish call used to pass one
# positional to generate_json(system, user, ...) and then read an
# undefined `out`; both raised inside the broad except and silently
# fell back to the deterministic brief on every consolidate.
# ---------------------------------------------------------------------------


class _PolishLLM:
    """Fake LLM: available, and generate_json returns a canned brief."""

    available = True

    def __init__(self, payload):
        self.payload = payload
        self.calls: list[dict] = []

    def generate_json(self, system, user, schema=None, temperature=None, num_predict=0):
        self.calls.append({"system": system, "user": user, "schema": schema})
        return self.payload


def test_operator_brief_polish_uses_llm_text(conn):
    _ext(conn, "decision", "operator chose postgres for the session index", "u1")
    _ext(conn, "decision", "operator chose Postgres for the session-index", "u2")
    consolidate_gists(conn, llm=None)
    polished = (
        "The operator runs a single-postgres engineering memory index and "
        "prefers consolidated durable knowledge over raw per-session rows."
    )
    llm = _PolishLLM({"brief": polished})
    text = build_operator_brief(conn, llm=llm)
    assert text == polished
    # The call must match the client's signature: system AND user positionals.
    assert llm.calls and "system" in llm.calls[0] and "user" in llm.calls[0]
    assert "postgres" in llm.calls[0]["user"].lower()
    stored = get_operator_brief(conn)
    assert stored is not None and stored["text"] == polished


def test_operator_brief_polish_rejects_thin_llm_text(conn):
    _ext(conn, "decision", "operator chose postgres for the session index", "u1")
    _ext(conn, "decision", "operator chose Postgres for the session-index", "u2")
    consolidate_gists(conn, llm=None)
    # Too short (<40 chars) -> rejected, deterministic brief kept.
    llm = _PolishLLM({"brief": "no"})
    text = build_operator_brief(conn, llm=llm)
    assert "postgres" in text.lower()
    assert text != "no"


def test_operator_brief_polish_survives_llm_error(conn):
    _ext(conn, "decision", "operator chose postgres for the session index", "u1")
    _ext(conn, "decision", "operator chose Postgres for the session-index", "u2")
    consolidate_gists(conn, llm=None)

    class _Boom:
        available = True

        def generate_json(self, *a, **k):
            raise RuntimeError("model down")

    text = build_operator_brief(conn, llm=_Boom())
    assert "postgres" in text.lower()


def test_consolidate_dedupes_identical_text_across_clusters(conn):
    """Two clusters whose heuristic fallback lifts identical source text
    (duplicate content under different source ids / uuids) must yield ONE
    gist, not two. Live index hit this: gists 671/672 were byte-identical
    because the source_uuid UNIQUE key did not collide and no content-level
    echo guard existed."""
    _ext(conn, "decision", "no looking down you can see where two long bars meet", "u1")
    _ext(conn, "decision", "no looking down you can see where two long bars meet", "u2")
    _ext(conn, "decision", "No looking down: you can see where two long bars meet.", "u3")
    _ext(conn, "decision", "no looking down you can see where two long bars meet", "u4")
    _ext(conn, "decision", "No looking down: you can see where two long bars meet.", "u5")
    consolidate_gists(conn, llm=None)
    rows = conn.execute(
        "SELECT content FROM extractions WHERE kind='gist'"
    ).fetchall()
    contents = [r["content"] for r in rows]
    assert len(contents) == len(set(contents)), f"duplicate gists: {contents}"
    assert len(contents) >= 1


def test_set_operator_brief_survives_default_isolation_connection(tmp_path):
    """Regression (lost write): cmd_consolidate._open_conn used default
    isolation, so set_operator_brief's INSERT sat in an uncommitted
    transaction and _bc.close() rolled it back — the consolidate summary
    reported version 1 but the table stayed empty. A default-isolation
    connection (the _open_conn shape) must persist the write."""
    import sqlite3

    from index.db import apply_schema
    from index.dynamics import set_operator_brief

    c = sqlite3.connect(str(tmp_path / "iso.db"))  # default isolation, no autocommit
    c.row_factory = sqlite3.Row
    apply_schema(c)
    try:
        v = set_operator_brief(c, "brief text one")
    finally:
        c.close()  # pre-fix: rollback discarded the write
    c2 = sqlite3.connect(str(tmp_path / "iso.db"))
    c2.row_factory = sqlite3.Row
    try:
        row = c2.execute("SELECT text, version FROM operator_brief").fetchone()
    finally:
        c2.close()
    assert row is not None, "set_operator_brief write was lost on connection close"
    assert row["text"] == "brief text one" and row["version"] == v == 1
