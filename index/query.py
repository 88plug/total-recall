"""Typed read API for the total-recall index.

All callers (MCP server, slash commands, SessionStart hook) go through this
module. The intent is twofold:

1. **Latency.** Every query here is shaped to use a single index — either an
   FTS5 table or one of the structured indexes on ``messages`` /
   ``extractions``. Target is <100ms for the MCP "recall_*" tools.
2. **Hygiene.** FTS5 MATCH strings have to be quoted carefully (operators,
   special chars). All raw-user-input goes through :func:`_fts_match_quote`
   so a search for ``go-1.23 vs. go1.22`` doesn't blow up the parser.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from index.dynamics import stability_factor
from index.paths import project_key

log = logging.getLogger(__name__)

__all__ = [
    "QueryHit",
    "search_extractions",
    "search_messages",
    "top_topics_for_cwd",
    "session_count_for_cwd",
    "list_sessions_for_cwd",
    "get_session_meta",
]


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


@dataclass
class QueryHit:
    """One result row from :func:`search_extractions`.

    ``score`` combines extractor confidence (the stored ``score`` column)
    with FTS5 BM25 rank when a text ``query`` was supplied. Higher is
    better; the API normalizes everything into ``[0.0, 1.0]`` so callers
    can rank/threshold without thinking about BM25 sign conventions.
    """

    kind: str
    content: str
    session_id: str
    cwd: str
    ts: datetime
    score: float
    context: dict[str, Any] = field(default_factory=dict)
    # Stable rowid of the source ``extractions`` row. Needed by the RRF
    # fusion layer (``vec/rrf.py``) so FTS-vs-vec lanes can dedupe on the
    # same extraction surfacing through both retrievers.
    extraction_id: int = 0
    # The blended relevance+recency+kind score used to order text-query
    # results (v2.0). 0.0 on the no-query path (rows come back ts-ordered).
    # Additive field — existing callers reading kind/content/score are
    # unaffected; new callers can threshold/display the composite directly.
    composite_score: float = 0.0
    # v6 memory dynamics. hit_count is how many times a model-initiated
    # recall surfaced this row (0 on pre-v6 indexes); consolidated marks a
    # row folded into a gist. Neither affects legacy callers.
    hit_count: int = 0
    consolidated: bool = False

    def __getitem__(self, key: str) -> Any:
        """Dict-like access for call sites that also accept sqlite3.Row/dict."""
        try:
            return getattr(self, key)
        except AttributeError as e:
            raise KeyError(key) from e

    def keys(self) -> tuple[str, ...]:
        return (
            "kind",
            "content",
            "session_id",
            "cwd",
            "ts",
            "score",
            "context",
            "extraction_id",
            "composite_score",
            "hit_count",
            "consolidated",
        )

    def __iter__(self):
        return iter(self.keys())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# FTS5 reserves a small set of characters as operators. The cheapest way to
# pass an arbitrary user query through MATCH safely is to split on whitespace
# and wrap each non-empty term in double quotes, escaping embedded quotes.
_FTS_SPLIT = re.compile(r"\s+")


def _fts_match_quote(query: str) -> str:
    """Sanitize a free-text query for FTS5 ``MATCH``.

    Each whitespace-delimited term is double-quoted (FTS5 treats a quoted
    phrase as a literal token, defanging operators like ``OR``, ``NEAR``,
    ``-``, ``"``, ``*``, parens, and ``:``). Empty strings yield ``""``.
    """
    if not query:
        return ""
    terms = [t for t in _FTS_SPLIT.split(query.strip()) if t]
    if not terms:
        return ""
    quoted = []
    for t in terms:
        # Escape embedded double quotes per FTS5: "" inside a quoted token.
        safe = t.replace('"', '""')
        quoted.append(f'"{safe}"')
    return " ".join(quoted)


def _fts_match_quote_or(query: str) -> str:
    """Like :func:`_fts_match_quote` but OR-joins the terms.

    A space between quoted FTS5 phrases is an implicit AND — every term must
    appear, so a multi-word topic only matches a row that contains *all* of its
    words. That silently returns zero hits for natural phrasings like
    ``recall("docker deployment decision")`` when the stored extraction reads
    "decided to use docker for all deployments" (no standalone "decision",
    "deployment" vs "deployments"). OR-joining matches a row containing *any*
    term and lets BM25/score ranking surface the best — the same approach the
    UserPromptSubmit hook's ``_prompt_to_fts_query`` already uses in production.
    Single-term queries are identical to :func:`_fts_match_quote`.
    """
    if not query:
        return ""
    terms = [t for t in _FTS_SPLIT.split(query.strip()) if t]
    if not terms:
        return ""
    quoted = [f'"{t.replace(chr(34), chr(34) * 2)}"' for t in terms]
    return " OR ".join(quoted)


def _to_dt(ts: Any) -> datetime:
    """Cast a unix-epoch int / ISO string back to an aware datetime."""
    if ts is None:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(ts, str):
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            return datetime.fromtimestamp(0, tz=timezone.utc)
    return datetime.fromtimestamp(0, tz=timezone.utc)


def _decode_context(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        out = json.loads(raw)
        return out if isinstance(out, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def _bm25_to_score(rank: float | None, base: float) -> float:
    """Combine FTS5 BM25 rank with the stored extractor confidence.

    FTS5's ``bm25()`` returns a *more-negative-is-better* value. We invert
    + squash via ``1 / (1 + e^rank)``, then average with the stored
    ``score``. Result is clamped to ``[0, 1]``.
    """
    if rank is None:
        return max(0.0, min(1.0, float(base)))
    # exp() can overflow on extreme ranks; guard it.
    try:
        import math

        fts_norm = 1.0 / (1.0 + math.exp(rank))
    except (OverflowError, ValueError):
        fts_norm = 0.0 if rank > 0 else 1.0
    combined = 0.5 * fts_norm + 0.5 * float(base)
    return max(0.0, min(1.0, combined))


# Kind priority for the composite re-rank (v1.4.0). A recent correction/ban is
# worth surfacing above a stale domain_fact even at slightly lower keyword
# relevance — the operator's standing rules are the highest-value memories.
_KIND_PRIORITY: dict[str, float] = {
    "correction": 1.0,
    "ban": 1.0,
    "decision": 0.9,
    "goal": 0.85,
    "self_correction": 0.75,
    "truth_assertion": 0.75,
    "progress": 0.7,
    "domain_fact": 0.6,
    "model_correction": 0.6,
    "away_summary": 0.5,
    # v6 consolidation kinds (index/gists.py): distilled knowledge sits
    # above raw facts (it is the compressed, cross-session form of them)
    # but below standing rules.
    "gist": 0.7,
    "insight": 0.65,
}
_KIND_PRIORITY_DEFAULT = 0.6

# Weight modes for the composite re-rank (v6, ported from anima's
# query-type-dependent retrieval weights — cognition.py: answering a direct
# question is a similarity problem, so relevance must dominate and importance
# noise must not crowd out the specific fact the caller asked for).
#
# "orient" (default) — SessionStart signposts, hook injections, topic
#   browsing: balanced 0.5 relevance / 0.3 recency / 0.2 kind. What was
#   this project about, what should I know walking in.
# "answer" — model-initiated recall (MCP recall tool): relevance-dominant
#   0.7 / 0.15 / 0.15. The caller asked a specific question; get out of
#   the way of the BM25/dense signal.
_WEIGHT_MODES: dict[str, tuple[float, float, float]] = {
    "orient": (0.5, 0.3, 0.2),
    "answer": (0.7, 0.15, 0.15),
}

# Minimum composite-input relevance for a hit to survive (v1.5.0). Real FTS5
# matches score well above this; the floor only drops broad-OR tail garbage.
MIN_RECALL_SCORE = 0.05

# Collapse runs of whitespace + lowercase for dedup keying. Deliberately NOT
# stemming or stripping trigger words (that would over-merge distinct rules) —
# this only catches the same text reasserted across sessions.
_WS_RE = re.compile(r"\s+")


def _normalize_content(content: str) -> str:
    """Normalize for dedup: lowercase + whitespace-collapse, nothing fancier."""
    return _WS_RE.sub(" ", (content or "").strip().lower())


def _dedup_hits(hits: list[QueryHit]) -> list[QueryHit]:
    """Keep the first hit per (kind, normalized_content), preserving order.

    Callers pass an already-ranked list, so "first" == "highest-ranked". Two
    rows of different ``kind`` with identical text are NOT merged (a banned
    thing and a decision about it are distinct memories).
    """
    seen: set[tuple[str, str]] = set()
    out: list[QueryHit] = []
    for h in hits:
        key = (h.kind, _normalize_content(h.content))
        if key in seen:
            continue
        seen.add(key)
        out.append(h)
    return out


# How many BM25 candidates to pull before composite re-ranking. We over-fetch
# limit*_OVERFETCH but never fewer than _OVERFETCH_FLOOR, so even a small
# ``limit`` (e.g. the hook's limit=1/3) still draws a real candidate pool —
# otherwise a high-value-but-low-BM25 row (a recent one-mention correction)
# can be excluded by the SQL LIMIT before the composite re-rank ever sees it.
_OVERFETCH = 5
_OVERFETCH_FLOOR = 50

# Recency half-life for the composite re-rank, matching index.decay.HALF_LIFE_DAYS
# (the confidence-decay policy). 1.0 at age 0, 0.5 at 90 days, 0.25 at 180 days.
_RECENCY_HALF_LIFE_DAYS = 90.0
_SECONDS_PER_DAY = 86400.0


def _recency_factor(ts_epoch: float, now: float) -> float:
    """Half-life recency weight in [0, 1]: 1.0 now, 0.5 at 90 days, etc.

    A future timestamp (clock skew / bad stamp) clamps to 1.0 rather than
    exceeding it. Mirrors the decay shape used by ``index.decay``.
    """
    age_days = max(0.0, (now - ts_epoch) / _SECONDS_PER_DAY)
    return math.exp(-math.log(2) * age_days / _RECENCY_HALF_LIFE_DAYS)


def _stability_scaled_recency(
    ts_epoch: float, now: float, hit_count: int, score: float
) -> float:
    """Recency with rehearsal-scaled half-life (v6 testing effect).

    The stability factor is anima's: 1 + 0.6*hits + 2.0*confidence
    (score clamped to [0, 1]) — so even a never-recalled row of decent
    extractor confidence decays slower than the pre-v6 baseline, and each
    model-initiated recall multiplies it further. Ported from anima
    store.py (recall / decay_and_forget); see index/dynamics.py.
    """
    age_days = max(0.0, (now - ts_epoch) / _SECONDS_PER_DAY)
    half_life = _RECENCY_HALF_LIFE_DAYS * stability_factor(hit_count, score)
    return math.exp(-math.log(2) * age_days / half_life)


def _composite_score(
    relevance: float,
    ts: Any,
    kind: str,
    now: float,
    hit_count: int = 0,
    score: float = 0.5,
    weight_mode: str = "orient",
) -> float:
    """Blend keyword relevance, recency, and kind priority into a sort key.

    composite = w_rel*relevance + w_rec*recency + w_kind*kind_priority

    * ``relevance`` is the normalized BM25+confidence blend from
      :func:`_bm25_to_score` (already in [0, 1]).
    * recency is :func:`_stability_scaled_recency` — a 90-day base
      half-life whose effective half-life grows with ``hit_count`` and
      ``score`` (the testing effect). A zero-hit row scores exactly as
      pre-v6.
    * kind priority lifts standing rules (correction/ban) over facts.
    * ``weight_mode`` picks the blend (see ``_WEIGHT_MODES``); default is
      the pre-v6 "orient" blend so existing callers are unchanged.

    This runs only on the BM25-shortlist (over-fetched ``limit*5``) so the SQL
    LIMIT no longer truncates high-value-but-moderate-keyword rows before
    Python ever scores them.
    """
    if isinstance(ts, datetime):
        ts_epoch: float | None = ts.timestamp()
    elif isinstance(ts, (int, float)):
        ts_epoch = float(ts)
    else:
        ts_epoch = None
    rec = (
        _stability_scaled_recency(ts_epoch, now, hit_count, score)
        if ts_epoch is not None
        else 0.5
    )
    kp = _KIND_PRIORITY.get(kind, _KIND_PRIORITY_DEFAULT)
    w_rel, w_rec, w_kind = _WEIGHT_MODES.get(weight_mode, _WEIGHT_MODES["orient"])
    return w_rel * float(relevance) + w_rec * float(rec) + w_kind * kp


# ---------------------------------------------------------------------------
# Public queries
# ---------------------------------------------------------------------------


def _strip_v6_columns(sql: str) -> str:
    """Remove v6-only columns from a SELECT for pre-v6 indexes.

    Only hit_count/consolidated reference the v6 ALTER; strip them and
    retry (hit_count defaults to 0 / consolidated to False on the
    hit). Raises nothing itself — the caller retries the stripped SQL.
    """
    return sql.replace(", e.hit_count, e.consolidated,", ", ")


def search_extractions(
    conn: sqlite3.Connection,
    query: str | None = None,
    cwd: str | None = None,
    kind: str | None = None,
    scope: str | None = None,
    since: datetime | int | None = None,
    limit: int = 10,
    exact_cwd: bool = False,
    weight_mode: str = "orient",
) -> list[QueryHit]:
    """Search the ``extractions`` table.

    All filters are AND-ed. When ``query`` is provided the result is ranked
    by BM25; otherwise rows come back ordered by ``ts DESC`` then ``score
    DESC``. The combined score on returned :class:`QueryHit`s normalizes
    BM25 + stored extractor confidence into ``[0, 1]``.

    weight_mode picks the composite blend (see _WEIGHT_MODES): "orient"
    (default — hooks, signposts, browsing) or "answer" (model-initiated
    recall: relevance-dominant). This function NEVER reinforces hits —
    reinforcement is the caller's explicit choice (index.dynamics.bump_hits,
    called only by model-initiated paths so hook injections stay free).
    """
    where: list[str] = []
    params: list[Any] = []

    if cwd is not None:
        # Pool worktree checkouts under their owning repo root unless the
        # caller explicitly asked for per-worktree precision (exact_cwd).
        if exact_cwd:
            where.append("e.cwd = ?")
            params.append(cwd)
        else:
            where.append("e.project_key = ?")
            params.append(project_key(cwd))
    if kind is not None:
        where.append("e.kind = ?")
        params.append(kind)
    if scope is not None:
        where.append("e.scope = ?")
        params.append(scope)
    if since is not None:
        since_int = int(since.timestamp()) if isinstance(since, datetime) else int(since)
        where.append("e.ts >= ?")
        params.append(since_int)

    match = _fts_match_quote_or(query) if query else ""

    if match:
        sql = """
            SELECT e.id, e.kind, e.content, e.session_id, e.cwd, e.ts,
                   e.score, e.context_json, e.hit_count, e.consolidated,
                   bm25(extractions_fts) AS rank
              FROM extractions_fts
              JOIN extractions e ON e.id = extractions_fts.rowid
             WHERE extractions_fts MATCH ?
        """
        sql_params: list[Any] = [match]
        if where:
            sql += " AND " + " AND ".join(where)
            sql_params.extend(params)
        # Over-fetch the BM25 shortlist (v1.4.0): the raw-BM25 SQL LIMIT used to
        # truncate high-value-but-moderate-keyword rows (a recent correction)
        # before Python could weigh recency/kind. Pull limit*_OVERFETCH, then
        # composite-re-rank + slice below.
        sql += " ORDER BY rank LIMIT ?"
        sql_params.append(max(limit * _OVERFETCH, _OVERFETCH_FLOOR))
    else:
        sql = (
            "SELECT e.id, e.kind, e.content, e.session_id, e.cwd, e.ts, "
            "e.score, e.context_json, e.hit_count, e.consolidated, "
            "NULL AS rank FROM extractions e"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY e.ts DESC, e.score DESC LIMIT ?"
        sql_params = list(params) + [limit]

    # v6 dynamics columns are guarded: a pre-v6 index opened without
    # apply_schema (read-only hook paths) must still answer queries.
    try:
        cur = conn.execute(sql, sql_params)
    except sqlite3.OperationalError as exc:
        if "hit_count" not in str(exc):
            raise
        sql = _strip_v6_columns(sql)
        cur = conn.execute(sql, sql_params)
    hits: list[QueryHit] = []
    for row in cur.fetchall():
        hits.append(
            QueryHit(
                kind=row["kind"],
                content=row["content"],
                session_id=row["session_id"],
                cwd=row["cwd"] or "",
                ts=_to_dt(row["ts"]),
                score=_bm25_to_score(row["rank"], row["score"] or 0.5),
                context=_decode_context(row["context_json"]),
                extraction_id=int(row["id"]) if row["id"] is not None else 0,
                hit_count=int(row["hit_count"] or 0),
                consolidated=bool(row["consolidated"]),
            )
        )

    # Score floor (v1.5.0): drop near-zero-relevance noise before ranking. The
    # OR-join (v1.3.0) widens recall; the floor keeps a row that barely matches
    # one rare term from displacing a real hit. Conservative — real matches
    # score well above it.
    hits = [h for h in hits if h.score >= MIN_RECALL_SCORE]

    # Composite re-rank only the text-query path (the no-query path is already
    # ordered ts DESC, score DESC by SQL and was not over-fetched). Compute the
    # blended relevance+recency+kind score once, store it on each hit (v2.0
    # exposes it as QueryHit.composite_score), then sort by it.
    if match and hits:
        now = datetime.now(timezone.utc).timestamp()
        for h in hits:
            h.composite_score = _composite_score(
                h.score, h.ts, h.kind, now,
                hit_count=h.hit_count,
                score=h.score,
                weight_mode=weight_mode,
            )
        hits.sort(key=lambda h: h.composite_score, reverse=True)

    # Dedup (v1.5.0): the same standing rule is often paraphrased near-
    # identically across many sessions; without this they fill every slot and
    # bury distinct memories. Keep the highest-ranked hit per
    # (kind, normalized_content); order is already best-first from the sort
    # (match path) or ts DESC (no-query path).
    hits = _dedup_hits(hits)
    hits = hits[:limit]
    return hits


def search_messages(
    conn: sqlite3.Connection,
    query: str,
    cwd: str | None = None,
    role: str | None = None,
    limit: int = 20,
    exact_cwd: bool = False,
) -> list[dict[str, Any]]:
    """Raw-message FTS5 search.

    Used by the MCP server's `recall_messages` fallback when extractions
    don't cover the user's query. Returns plain dicts (not :class:`QueryHit`)
    because the schema is different and callers tend to need ``parent_uuid``
    / ``message_uuid`` to re-link to the source DAG.
    """
    match = _fts_match_quote_or(query)
    if not match:
        return []

    sql = """
        SELECT m.id, m.session_id, m.cwd, m.role, m.kind, m.ts,
               m.parent_uuid, m.message_uuid, m.source_file, m.text,
               bm25(messages_fts) AS rank
          FROM messages_fts
          JOIN messages m ON m.id = messages_fts.rowid
         WHERE messages_fts MATCH ?
    """
    params: list[Any] = [match]
    if cwd is not None:
        if exact_cwd:
            sql += " AND m.cwd = ?"
            params.append(cwd)
        else:
            sql += " AND m.project_key = ?"
            params.append(project_key(cwd))
    if role is not None:
        sql += " AND m.role = ?"
        params.append(role)
    sql += " ORDER BY rank LIMIT ?"
    params.append(limit)

    cur = conn.execute(sql, params)
    out: list[dict[str, Any]] = []
    for row in cur.fetchall():
        d = dict(row)
        d["ts"] = _to_dt(d.get("ts"))
        d["score"] = _bm25_to_score(d.pop("rank", None), 0.5)
        out.append(d)
    return out


def top_topics_for_cwd(
    conn: sqlite3.Connection,
    cwd: str,
    limit: int = 5,
) -> list[str]:
    """Return the most recent / highest-confidence extraction contents for a cwd.

    "Topics" here is loose — we just surface the latest distinct extraction
    contents for a project, weighted by score. The MCP server feeds these
    into the SessionStart signpost so the model walks in knowing roughly
    what this project is about.
    """
    cur = conn.execute(
        """
        SELECT content
          FROM extractions
         WHERE project_key = ?
         GROUP BY content
         ORDER BY MAX(score) DESC, MAX(ts) DESC
         LIMIT ?
        """,
        (project_key(cwd), limit),
    )
    return [row["content"] for row in cur.fetchall()]


def session_count_for_cwd(conn: sqlite3.Connection, cwd: str) -> int:
    """Count distinct sessions known for a cwd."""
    cur = conn.execute(
        "SELECT COUNT(DISTINCT session_id) AS n FROM messages WHERE project_key = ?",
        (project_key(cwd),),
    )
    row = cur.fetchone()
    return int(row["n"]) if row else 0


def list_sessions_for_cwd(
    conn: sqlite3.Connection,
    cwd: str | None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Return per-session summaries for a cwd, newest first.

    Each row carries ``session_id``, ``first_ts``, ``last_ts``,
    ``message_count``, and ``ai_title`` (best-effort: the most recent
    ``ai-title`` text we saw for that session, else ``None``).

    ``cwd=None`` means "all projects" (no scope filter) — this is what the
    MCP ``prior_sessions_for_cwd`` fallback passes when the current cwd is
    not in the index, so an orientation query still returns recent work.
    """
    where = ""
    params: list[Any] = []
    if cwd is not None:
        where = "WHERE m.project_key = ?"
        params.append(project_key(cwd))
    params.append(limit)
    cur = conn.execute(
        f"""
        SELECT m.session_id,
               MIN(m.ts) AS first_ts,
               MAX(m.ts) AS last_ts,
               COUNT(*)  AS message_count,
               (SELECT m2.text
                  FROM messages m2
                 WHERE m2.session_id = m.session_id
                   AND m2.kind = 'ai-title'
                 ORDER BY m2.ts DESC
                 LIMIT 1) AS ai_title
          FROM messages m
         {where}
         GROUP BY m.session_id
         ORDER BY last_ts DESC
         LIMIT ?
        """,
        params,
    )
    out: list[dict[str, Any]] = []
    for row in cur.fetchall():
        out.append(
            {
                "session_id": row["session_id"],
                "first_ts": _to_dt(row["first_ts"]),
                "last_ts": _to_dt(row["last_ts"]),
                "message_count": int(row["message_count"]),
                "ai_title": row["ai_title"],
            }
        )
    return out


def get_session_meta(
    conn: sqlite3.Connection,
    session_id: str,
) -> dict[str, Any] | None:
    """Derive per-session metadata from ``messages`` + ``extractions``.

    There is no ``sessions`` table in the schema — session-level facts
    (title, last prompt, time bounds, branch) are reconstructed at read
    time from the message rows. Returns ``None`` if no messages exist for
    ``session_id`` (rather than a half-populated dict, so callers can do a
    cheap truthiness check).

    The shape is stable: ``{session_id, ai_title, last_prompt, cwd,
    started_at, ended_at, message_count, branch, top_extraction_kinds}``.
    """
    row = conn.execute(
        """
        SELECT COUNT(*)  AS message_count,
               MIN(ts)   AS started_at,
               MAX(ts)   AS ended_at,
               -- cwd / branch can vary mid-session in theory; we surface
               -- the most-recent non-null values, which is what the
               -- SessionStart hook actually wants.
               (SELECT cwd FROM messages
                 WHERE session_id = ? AND cwd IS NOT NULL
                 ORDER BY ts DESC LIMIT 1) AS cwd,
               (SELECT git_branch FROM messages
                 WHERE session_id = ? AND git_branch IS NOT NULL
                 ORDER BY ts DESC LIMIT 1) AS branch
          FROM messages
         WHERE session_id = ?
        """,
        (session_id, session_id, session_id),
    ).fetchone()
    if row is None or not row["message_count"]:
        return None

    title_row = conn.execute(
        """
        SELECT text FROM messages
         WHERE session_id = ? AND kind = 'ai-title'
         ORDER BY ts DESC
         LIMIT 1
        """,
        (session_id,),
    ).fetchone()
    last_prompt_row = conn.execute(
        """
        SELECT text FROM messages
         WHERE session_id = ? AND kind = 'last-prompt'
         ORDER BY ts DESC
         LIMIT 1
        """,
        (session_id,),
    ).fetchone()

    kind_rows = conn.execute(
        """
        SELECT kind, COUNT(*) AS n
          FROM extractions
         WHERE session_id = ?
         GROUP BY kind
         ORDER BY n DESC
         LIMIT 5
        """,
        (session_id,),
    ).fetchall()

    return {
        "session_id": session_id,
        "ai_title": title_row["text"] if title_row else None,
        "last_prompt": last_prompt_row["text"] if last_prompt_row else None,
        "cwd": row["cwd"],
        "started_at": _to_dt(row["started_at"]),
        "ended_at": _to_dt(row["ended_at"]),
        "message_count": int(row["message_count"]),
        "branch": row["branch"],
        "top_extraction_kinds": [r["kind"] for r in kind_rows],
    }
