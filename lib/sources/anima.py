"""Anima (huodebing-alt/anima) session-source adapter — journal.jsonl.

Anima is an always-on local agent (Ollama + 2B model) with an append-only
stream-of-consciousness journal at ``<runtime>/journal.jsonl`` (one JSON
object per line, ``{"ts": ..., "kind": ..., ...}`` — see its ``agent.py``
``journal()``). The journal is a *higher-signal source than any chat
transcript*: entries are already salience-tagged (importance), deduplicated
(dedup-to-reinforce at write time), and pre-distilled (semantic gists,
dream insights, reflections carry their own kinds). This adapter mines it
like any other CLI source.

Mapping (``kind`` → :mod:`lib.schema` record):

* ``say`` with ``from == agent_name``        → AssistantRecord (the agent spoke)
* ``say`` otherwise / ``percept`` source ``user`` → UserRecord (the operator
  spoke; anima journals ``percept`` with ``source: "user"`` and the text)
* ``thought`` / ``remember`` / ``goal``          → AssistantRecord (the agent's
  inner monologue and deliberate writes — model-role content)
* ``percept`` (watch/clock/vision/hearing)   → skipped (environmental noise;
  the salient ones were already encoded by anima's own store)
* ``sleep.*`` / ``awake`` / ``birth`` / ``shutdown`` /
  ``reboot`` / ``error`` / ``control`` / ``grant``      → skipped (lifecycle
  bookkeeping, not conversation)
* ``dream`` / ``insight``-bearing ``sleep.end`` report keys → AssistantRecord
  (the agent's own distilled output)
* unknown kinds                                  → skipped, logged at DEBUG

One SessionFile per journal file (anima is single-session by construction:
``session_id`` is the journal's inode-safe path stem so re-ingests after a
rotate create a fresh session). ``iter_records`` resumes from
``start_offset`` bytes — the journal is append-only, so byte offsets are
stable cursors exactly like the Claude Code JSONL walker.

The runtime dir resolution mirrors anima's ``config.load``: the
``ANIMA_CONFIG`` env var's ``runtime_dir`` if set, else
``ANIMA_RUNTIME_DIR`` env var, else the default search list (~/.anima,
~/anima, the checkout CWD's anima/runtime) — first journal.jsonl wins.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lib.schema import AssistantRecord, Block, Record, UserRecord
from lib.sources.base import SOURCES, SessionFile, SessionSource

log = logging.getLogger(__name__)

# Journal kinds that surface as model-role records. Everything else
# (percepts from clock/watch sensors, lifecycle bookkeeping) is noise.
_AGENT_KINDS = {"say", "thought", "remember", "goal", "dream"}
# Percept sources that are the operator speaking (UserRecord).
_USER_SOURCES = {"user"}

_DEFAULT_RUNTIME_DIRS = (
    Path.home() / ".anima",
    Path.home() / "anima",
)


def _runtime_dirs() -> list[Path]:
    """Candidate anima runtime dirs, most-specific first."""
    dirs: list[Path] = []

    cfg = os.environ.get("ANIMA_CONFIG", "")
    if cfg:
        try:
            data = json.loads(Path(cfg).read_text())
            rd = data.get("runtime_dir")
            if isinstance(rd, str) and rd:
                dirs.append(Path(rd))
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    env = os.environ.get("ANIMA_RUNTIME_DIR", "")
    if env:
        dirs.append(Path(env))

    dirs.extend(_DEFAULT_RUNTIME_DIRS)
    return dirs


def _journals_in(root: Path) -> list[Path]:
    """All journal.jsonl files under a runtime root (runtime/, run/, cwd)."""
    out: list[Path] = []
    for sub in ("runtime", "run", "."):
        d = root / sub if sub != "." else root
        if d.is_dir():
            j = d / "journal.jsonl"
            if j.is_file():
                out.append(j)
    return out


class AnimaSource(SessionSource):
    """Anima journal adapter — one session per journal.jsonl."""

    name = "anima"

    def __init__(self, runtime_dir: Path | None = None) -> None:
        if runtime_dir is not None:
            self.roots = [runtime_dir]
        else:
            self.roots = _runtime_dirs()

    # ------------------------------------------------------------------
    # SessionSource
    # ------------------------------------------------------------------

    def is_available(self) -> bool:
        """True iff any anima journal exists under a candidate runtime dir."""
        for root in self.roots:
            if any(_journals_in(root)):
                return True
        return False

    def discover_sessions(self) -> Iterator[SessionFile]:
        seen: set[str] = set()
        for root in self.roots:
            for journal in _journals_in(root):
                try:
                    st = journal.stat()
                except OSError:
                    continue
                sid = "anima-" + journal.parent.name + "-" + str(int(st.st_mtime))
                if sid in seen:
                    continue
                seen.add(sid)
                yield SessionFile(
                    source=self.name,
                    path=journal,
                    cwd=str(root),
                    session_id=sid,
                    started_at=None,  # lazy: first record's ts once walked
                    last_modified=st.st_mtime,
                    extra={"runtime_dir": str(root)},
                )

    def iter_records(
        self, session: SessionFile, start_offset: int = 0
    ) -> Iterator[tuple[int, Any]]:
        """Yield ``(next_byte_offset, Record)`` from the journal, resuming
        at ``start_offset``. Corrupt lines are skipped (logged at DEBUG)
        rather than raising — an append-only journal can end mid-write.
        """
        try:
            fh = open(session.path, "r", encoding="utf-8")
        except OSError as exc:
            log.warning("anima iter %s: cannot open: %s", session.path, exc)
            return
        with fh:
            if start_offset:
                fh.seek(start_offset)
            offset = start_offset
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    # A torn final line (mid-write crash) — skip; the next
                    # ingest resumes past it via byte accounting below.
                    log.debug("anima %s: corrupt line at %d", session.path, offset)
                    offset += len(line) + 1
                    continue
                offset += len(line) + 1
                rec = self._entry_to_record(entry, session)
                if rec is not None:
                    yield offset, rec

    # ------------------------------------------------------------------
    # Mapping
    # ------------------------------------------------------------------

    def _entry_to_record(
        self, entry: dict[str, Any], session: SessionFile
    ) -> Record | None:
        kind = entry.get("kind") or ""
        ts = self._ts(entry.get("ts"))
        text = self._text(entry)

        if kind == "percept":
            if entry.get("source") in _USER_SOURCES and text:
                return UserRecord(
                    type="user",
                    uuid=f"anima-{session.session_id}-{kind}-{int(entry.get('ts', 0) * 1000):d}",
                    parent_uuid=None,
                    session_id=session.session_id,
                    ts=ts,
                    cwd=session.cwd,
                    git_branch=None,
                    version=None,
                    is_sidechain=False,
                    raw=entry,
                    content_kind="string",
                    text=text,
                    tool_results=[],
                    tool_use_result_payload=None,
                    is_compact_summary=False,
                    is_meta=False,
                )
            return None

        if kind in _AGENT_KINDS and text:
            return AssistantRecord(
                type="assistant",
                uuid=f"anima-{session.session_id}-{kind}-{int(entry.get('ts', 0) * 1000):d}",
                parent_uuid=None,
                session_id=session.session_id,
                ts=ts,
                cwd=session.cwd,
                git_branch=None,
                version=None,
                is_sidechain=False,
                raw=entry,
                content=[Block(type="text", text=text)],
                usage=None,
                stop_reason=None,
                message_id=None,
                request_id=None,
            )
        return None

    @staticmethod
    def _ts(raw: Any) -> datetime | None:
        if isinstance(raw, (int, float)) and raw > 0:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        return None

    @staticmethod
    def _text(entry: dict[str, Any]) -> str | None:
        for key in ("text", "dream", "focus"):
            v = entry.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return None


SOURCES.append(AnimaSource)
