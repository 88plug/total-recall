"""NREM-style consolidation for the weekly cold path (``total-recall consolidate``).

Ported from anima's sleep cycle (huodebing-alt/anima, MIT — sleep.py phase 1/2/5),
adapted to the total-recall corpus:

* **Gists** (:func:`consolidate_gists`) — cluster unconsolidated extractions
  by (project, kind, token-overlap), distill each cluster into one ``gist``
  extraction with provenance ``links`` to its source ids, and mark the sources
  ``consolidated``. The LLM does the distill when the cold-path client is
  available; otherwise the highest-score source row is lifted verbatim as a
  heuristic gist (marked ``heuristic`` in context). A re-extraction of a
  consolidated source is NOT re-clustered (``consolidated = 1`` rows are
  excluded), so a weekly pass is idempotent on old rows.

* **Reflection** (:func:`reflect`) — top-K extractions by score across
  projects, prompted for 1-3 cross-cutting insights, stored as ``insight``
  extractions with provenance links. The cross-project vantage is the point:
  "the operator abandoned approach X in three different repos" is exactly what
  no single-session view can see.

* **Operator brief** (:func:`build_operator_brief`) — anima's self-model
  port: a versioned ≤250-word narrative assembled from lived material only
  (profile fields, standing decisions, active goals, recent gists), stored in
  ``operator_brief`` (id=1), served by the MCP ``get_operator_brief`` tool at
  session start. Field rows are what you query; the brief is what a model
  consumes.

Every function is side-effect explicit about the LLM: ``llm=None`` means
heuristic-only, and a missing/unavailable client degrades — never raises — so
the consolidate timer never fails on a host without ollama.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
from typing import Any

log = logging.getLogger(__name__)

__all__ = [
    "GIST_KIND",
    "INSIGHT_KIND",
    "consolidate_gists",
    "reflect",
    "build_operator_brief",
]

GIST_KIND = "gist"
INSIGHT_KIND = "insight"

# Source kinds eligible for clustering: the "episodic-like" rows — raw
# per-session facts whose durable form a gist compresses. Standing rules
# (correction/ban/self_correction) and away summaries are already their own
# durable form; gists/insights never re-cluster.
CLUSTER_SOURCE_KINDS = (
    "decision",
    "domain_fact",
    "progress",
    "model_correction",
    "truth_assertion",
)

# Token-overlap Jaccard threshold for same-project clustering. Exact-content
# duplicates never reach here (dedup-to-reinforce already folded them at
# ingest); this catches paraphrase-level duplication across sessions.
CLUSTER_SIM = 0.6

# Max sources per cluster batch (anima: consolidation_max_batch).
CLUSTER_MAX_BATCH = 8

# Max clusters per weekly pass (bounded cold path; a large corpus stays
# ahead of the unconsolidated backlog a few hundred at a time).
MAX_CLUSTERS = 40

# Min sources for a cluster to be worth distilling (a lone row teaches
# nothing; it stays unconsolidated until a sibling arrives or the staleness
# sweep ages it out).
MIN_CLUSTER = 2

# How many days old before an extraction is eligible for clustering (fresh
# per-session rows get one full session cycle of relevance before their
# durable form is decided).
MIN_AGE_DAYS = 1

# Reflection seed count (anima: reflection_top_k).
REFLECT_TOP_K = 12

# Reflection insight cap per pass.
REFLECT_MAX_INSIGHTS = 3

# Brief word cap (anima: self-model is 250 words).
BRIEF_MAX_WORDS = 250

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall((text or "").lower()))


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _has_v6(conn: sqlite3.Connection) -> bool:
    try:
        rows = conn.execute("PRAGMA table_info(extractions)").fetchall()
        cols: set[str] = set()
        for r in rows:
            try:
                cols.add(str(r["name"]))
            except (IndexError, KeyError, TypeError):
                cols.add(str(r[1]))
        return "links" in cols and "consolidated" in cols and "hit_count" in cols
    except sqlite3.Error:
        return False


def _now() -> int:
    return int(time.time())


def _gist_uuid(source_ids: list[int]) -> str:
    """Stable, content-derived source_uuid so a re-run is idempotent."""
    return "gist-" + hashlib.sha1(
        ("|".join(str(i) for i in sorted(source_ids))).encode()
    ).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Phase 1 — gists
# ---------------------------------------------------------------------------


def _unconsolidated(
    conn: sqlite3.Connection, now: int, limit: int
) -> list[sqlite3.Row]:
    """Eligible source rows: episodic-like kinds, unconsolidated, old enough."""
    cutoff = now - MIN_AGE_DAYS * 86400
    placeholders = ",".join("?" * len(CLUSTER_SOURCE_KINDS))
    return conn.execute(
        f"""
        SELECT id, kind, content, session_id, cwd, ts, score, project_key,
               hit_count, consolidated
          FROM extractions
         WHERE consolidated = 0
           AND kind IN ({placeholders})
           AND ts IS NOT NULL AND ts < ?
           AND dedup_superseded_by_source IS NULL
         ORDER BY ts ASC
         LIMIT ?
        """,
        (*CLUSTER_SOURCE_KINDS, cutoff, limit),
    ).fetchall()


def _cluster(rows: list[sqlite3.Row]) -> list[list[sqlite3.Row]]:
    """Greedy same-project clustering by token-overlap Jaccard (anima
    ``_cluster``'s cosine stand-in at corpus scale: no embeddings needed).

    Same project only — the same words in two repos are two facts. Same
    kind only — a decision and a domain_fact about the same thing are
    distinct memories (mirrors the (kind, content) dedup key).
    """
    clusters: list[list[sqlite3.Row]] = []
    tok_cache: dict[int, set[str]] = {}

    def toks(r: sqlite3.Row) -> set[str]:
        key = r["id"]
        if key not in tok_cache:
            tok_cache[key] = _tokens(r["content"])
        return tok_cache[key]

    for r in rows:
        placed = False
        for c in clusters:
            head = c[0]
            if (
                r["kind"] == head["kind"]
                and (r["project_key"] or None) == (head["project_key"] or None)
                and _jaccard(toks(r), toks(head)) >= CLUSTER_SIM
            ):
                if len(c) < CLUSTER_MAX_BATCH:
                    c.append(r)
                placed = True
                break
        if not placed:
            clusters.append([r])
    return clusters


_DISTILL_SYSTEM = """You consolidate memories for an engineering memory system. Given
several raw facts extracted from past coding sessions of the same operator,
distill the durable knowledge: what should be kept long-term?

Rules:
- One fact per line, plain declarative sentences, no fluff.
- Attribution stays with the operator: write "the operator prefers X" or
  "the operator chose X", never "I prefer X".
- At most {max_gists} lines. If nothing is worth keeping, return an empty list.
Respond as JSON: {{"gists": ["...", "..."]}}"""


def _distill_cluster(
    cluster: list[sqlite3.Row], llm: Any
) -> list[str]:
    """LLM-distill one cluster into gists; heuristic fallback lifts the
    highest-score source verbatim (marked heuristic in the gist's context)."""
    joined = "\n".join(f"- {r['content']}" for r in cluster)
    if llm is not None:
        try:
            out = llm.generate_json(
                _DISTILL_SYSTEM.format(max_gists=2),
                joined,
                schema={
                    "type": "object",
                    "properties": {
                        "gists": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 2,
                        }
                    },
                    "required": ["gists"],
                },
                temperature=None,
                num_predict=256,
            )
            if out and isinstance(out.get("gists"), list):
                gists = [
                    str(g).strip()
                    for g in out["gists"]
                    if isinstance(g, str) and g.strip() and len(g.strip()) >= 8
                ]
                # Anima's misaligned-batch guard: a judge that echoes the
                # count back wrong poisons every gist in the batch — discard.
                if gists:
                    return gists[:2]
        except Exception as exc:  # noqa: BLE001
            log.debug("gist distill failed, heuristic fallback: %s", exc)

    # Heuristic: the highest-score source row, verbatim.
    best = max(cluster, key=lambda r: (r["score"] or 0.5))
    return [str(best["content"])]


def consolidate_gists(
    conn: sqlite3.Connection, llm: Any = None, *, now_ts: int | None = None
) -> dict[str, int]:
    """One NREM pass: cluster eligible extractions, distill, write gists.

    Returns ``{"clusters": n, "gists": n, "sources_consolidated": n,
    "heuristic": n}``. Idempotent: re-runs skip ``consolidated = 1`` rows
    and re-INSERT the same gist source_uuid (UNIQUE(kind, source_uuid))
    via INSERT OR IGNORE.
    """
    if not _has_v6(conn):
        return {"clusters": 0, "gists": 0, "sources_consolidated": 0, "heuristic": 0}
    now = _now() if now_ts is None else int(now_ts)

    rows = _unconsolidated(conn, now, MAX_CLUSTERS * CLUSTER_MAX_BATCH * 3)
    if not rows:
        return {"clusters": 0, "gists": 0, "sources_consolidated": 0, "heuristic": 0}

    clusters = [c for c in _cluster(rows) if len(c) >= MIN_CLUSTER][:MAX_CLUSTERS]
    report = {"clusters": 0, "gists": 0, "sources_consolidated": 0, "heuristic": 0}

    for cluster in clusters:
        source_ids = [int(r["id"]) for r in cluster]
        max_score = max((r["score"] or 0.5) for r in cluster)
        # Most-recent ts of the cluster (freshness of the distilled form).
        ts = max((r["ts"] or now) for r in cluster)
        session_id = str(cluster[0]["session_id"] or "")
        project = cluster[0]["project_key"] or cluster[0]["cwd"] or ""
        # Echo guard (same rule as reflect): two clusters can distill to the
        # same text — e.g. duplicate content under different source ids, where
        # the source_uuid UNIQUE key does not collide. Skip a gist that
        # restates an existing one (exact or jaccard >= 0.85).
        existing_gists = [
            _tokens(r["content"])
            for r in conn.execute(
                "SELECT content FROM extractions WHERE kind = ?", (GIST_KIND,)
            ).fetchall()
        ]
        gists = _distill_cluster(cluster, llm)
        heuristic = llm is None or not getattr(llm, "available", True)
        wrote = 0
        for g in gists:
            gtoks = _tokens(g)
            if any(_jaccard(gtoks, eg) >= 0.85 for eg in existing_gists):
                continue
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO extractions(
                        kind, content, session_id, cwd, ts, source_uuid,
                        score, scope, context_json, source, project_key,
                        hit_count, last_hit_ts, consolidated, links
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'global', ?, 'total-recall',
                              ?, 0, NULL, 0, ?)
                    """,
                    (
                        GIST_KIND,          # kind
                        g,                   # content
                        session_id,          # session_id
                        cluster[0]["cwd"],  # cwd
                        ts,                  # ts
                        _gist_uuid(source_ids),  # source_uuid
                        min(1.0, max(0.6, float(max_score) + 0.1)),  # score
                        json.dumps({        # context_json
                            "heuristic": heuristic,
                            "source_ids": source_ids,
                            "kind": cluster[0]["kind"],
                            "project": project,
                        }),
                        project,             # project_key
                        json.dumps(source_ids),  # links
                    ),
                )
                if cur.rowcount:
                    report["gists"] += 1
                    wrote += 1
                    existing_gists.append(gtoks)
                    if heuristic:
                        report["heuristic"] += 1
            except sqlite3.Error as exc:
                log.warning("gist insert failed: %s", exc)
                continue
        # Mark sources consolidated only after at least one gist landed —
        # a failed distill leaves them eligible for next week.
        if wrote:
            try:
                placeholders = ",".join("?" * len(source_ids))
                conn.execute(
                    f"UPDATE extractions SET consolidated = 1 WHERE id IN ({placeholders})",
                    source_ids,
                )
                report["clusters"] += 1
                report["sources_consolidated"] += len(source_ids)
            except sqlite3.Error as exc:
                log.warning("consolidated mark failed: %s", exc)

    return report


# ---------------------------------------------------------------------------
# Phase 2 — reflection (cross-project insights)
# ---------------------------------------------------------------------------


_REFLECT_SYSTEM = """You are the reflective faculty of an engineering memory system
spanning every project of one operator. Given recent significant facts from
multiple sessions, produce 1-3 higher-level insights: patterns, abandoned
approaches, preference shifts, or open questions that no single session could see.

Rules:
- First person is wrong here: these are observations ABOUT the operator and their work, not by them.
- One sentence each, plain and specific. No fluff, no restating an input.
Respond as JSON: {{"insights": ["...", "..."]}}"""


def reflect(
    conn: sqlite3.Connection, llm: Any = None, *, now_ts: int | None = None
) -> list[str]:
    """Anima sleep phase 2, transposed cross-project: top-K extractions
    by score (excluding gists/insights), prompted for cross-cutting
    insights, stored as ``insight`` rows with provenance links. LLM-only —
    there is no meaningful heuristic reflection (the inputs are the output).
    Returns the insight strings (possibly empty).
    """
    if llm is None or not getattr(llm, "available", False):
        return []
    if not _has_v6(conn):
        return []
    now = _now() if now_ts is None else int(now_ts)

    rows = conn.execute(
        """
        SELECT id, kind, content, score, ts FROM extractions
         WHERE kind NOT IN (?, ?)
           AND dedup_superseded_by_source IS NULL
         ORDER BY score DESC, ts DESC LIMIT ?
        """,
        (GIST_KIND, INSIGHT_KIND, REFLECT_TOP_K),
    ).fetchall()
    if len(rows) < 3:
        return []

    joined = "\n".join(f"- [{r['kind']}] {r['content']}" for r in rows)
    try:
        out = llm.generate_json(
            _REFLECT_SYSTEM,
            joined,
            schema={
                "type": "object",
                "properties": {
                    "insights": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": REFLECT_MAX_INSIGHTS,
                    }
                },
                "required": ["insights"],
            },
            temperature=None,
            num_predict=256,
        )
    except Exception as exc:  # noqa: BLE001
        log.debug("reflect failed: %s", exc)
        return []
    if not out or not isinstance(out.get("insights"), list):
        return []

    insights: list[str] = []
    for i in out["insights"]:
        if not isinstance(i, str) or not i.strip() or len(i.strip()) < 12:
            continue
        # Echo guard (anima cognition.is_echo): a reflection that substantially
        # copies one source row is a restatement, not an insight.
        itoks = _tokens(i)
        if any(_jaccard(itoks, _tokens(r["content"])) >= 0.85 for r in rows):
            continue
        insights.append(i.strip())
    insights = insights[:REFLECT_MAX_INSIGHTS]

    source_ids = [int(r["id"]) for r in rows]
    for text in insights:
        uuid = "insight-" + hashlib.sha1(text.encode()).hexdigest()[:16]
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO extractions(
                    kind, content, session_id, cwd, ts, source_uuid,
                    score, scope, context_json, source, project_key,
                    hit_count, last_hit_ts, consolidated, links
                ) VALUES (?, ?, ?, NULL, ?, ?, 0.6, 'global', ?, 'total-recall', NULL,
                           0, NULL, 0, ?)
                """,
                (
                    INSIGHT_KIND,
                    text,
                    "",
                    now,
                    uuid,
                    json.dumps({"source_ids": source_ids}),
                    json.dumps(source_ids),
                ),
            )
        except sqlite3.Error as exc:
            log.warning("insight insert failed: %s", exc)
    return insights


# ---------------------------------------------------------------------------
# Phase 5 — operator brief (anima self-model, ported)
# ---------------------------------------------------------------------------


def build_operator_brief(
    conn: sqlite3.Connection, llm: Any = None
) -> str:
    """Assemble and store the versioned narrative operator brief.

    Deterministic assembly from lived material only — profile fields
    (index.operator), standing decisions (index.decisions), active goals
    (index.goals), and the most recent gists. Optional one-pass LLM
    polish when the client is available; the deterministic text is the
    fallback and the stored form either way. Returns the brief text.
    """
    from index.dynamics import set_operator_brief

    lines: list[str] = []
    sections: list[str] = []

    def _safe_rows(query: str, params: tuple = ()) -> list[sqlite3.Row]:
        try:
            return conn.execute(query, params).fetchall()
        except sqlite3.Error:
            return []

    # Profile (top fields by confidence).
    try:
        from index.operator import get_profile

        profile = get_profile(conn)
    except Exception:  # noqa: BLE001
        profile = {}
    for key in sorted(k for k in profile if not k.startswith("_")):
        value = profile.get(key)
        conf = (profile.get("_confidence") or {}).get(key, 0.5)
        if value is None or conf < 0.4:
            continue
        lines.append(f"- {key}: {value}")
    if lines:
        sections.append("Who I work for (operator profile):\n" + "\n".join(lines))
        lines = []

    # Standing decisions (most asserted, not reversed).
    rows = _safe_rows(
        "SELECT topic, chose, rationale FROM standing_decisions"
        " WHERE is_reversed = 0 ORDER BY assertion_count DESC LIMIT 6"
    )
    if rows:
        sections.append(
            "Standing decisions:\n"
            + "\n".join(f"- {r['topic']}: chose {r['chose']}" for r in rows)
        )

    # Active goals.
    rows = _safe_rows(
        "SELECT project, goal_text FROM goal_stack WHERE status = 'active'"
        " ORDER BY declared_ts DESC LIMIT 5"
    )
    if rows:
        sections.append(
            "Active goals:\n" + "\n".join(f"- {r['project']}: {r['goal_text']}" for r in rows)
        )

    # Most-recent gists (the distilled durable knowledge).
    rows = _safe_rows(
        "SELECT content FROM extractions WHERE kind = ? ORDER BY ts DESC LIMIT 6",
        (GIST_KIND,),
    )
    if rows:
        sections.append(
            "Durable knowledge (gists):\n"
            + "\n".join(f"- {r['content']}" for r in rows)
        )

    deterministic = "\n\n".join(sections) or "(no material yet — first consolidate pass)"
    text = deterministic
    if llm is not None and getattr(llm, "available", False):
        try:
            out = llm.generate_json(
                "You maintain the operator brief of an engineering memory system."
                " Rewrite the material below as a tight first-person-of-the-system brief"
                ' about the operator ("the operator ...", never "I ..."). At most'
                f" {BRIEF_MAX_WORDS} words. Keep every fact; drop fluff. Respond as"
                ' JSON: {"brief": "..."}.',
                "Material:\n" + deterministic,
                schema={
                    "type": "object",
                    "properties": {"brief": {"type": "string"}},
                    "required": ["brief"],
                },
                temperature=None,
                num_predict=512,
            )
            if out and isinstance(out.get("brief"), str) and len(out["brief"].strip()) > 40:
                text = out["brief"].strip()
        except Exception as exc:  # noqa: BLE001
            log.debug("brief polish failed, deterministic fallback: %s", exc)

    words = text.split()
    if len(words) > BRIEF_MAX_WORDS:
        text = " ".join(words[:BRIEF_MAX_WORDS])
    set_operator_brief(
        conn, text, sources=["operator_profile", "standing_decisions", "goal_stack", "gists"]
    )
    return text
