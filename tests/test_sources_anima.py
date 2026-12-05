"""Tests for :mod:`lib.sources.anima` — the anima journal.jsonl adapter.

Mirrors the goose/codex adapter test posture: build a temp journal,
discover it, walk it, and assert the kind mapping (percept: user →
UserRecord; thought/say/remember/goal/dream → AssistantRecord;
sensor noise and lifecycle bookkeeping skipped).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from lib.schema import AssistantRecord, UserRecord  # noqa: E402
from lib.sources.anima import AnimaSource  # noqa: E402


def _write_journal(path: Path, entries: list[dict]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def test_discover_unavailable(tmp_path: Path) -> None:
    src = AnimaSource(runtime_dir=tmp_path)
    assert src.is_available() is False
    assert list(src.discover_sessions()) == []


def test_roundtrip_mapping(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    now = time.time()
    _write_journal(
        runtime / "journal.jsonl",
        [
            {"ts": now - 60, "kind": "percept", "source": "user",
             "text": "what did we decide about the deploy pipeline?"},
            {"ts": now - 50, "kind": "thought",
             "text": "the operator asked about the deploy pipeline", "focus": "deploy"},
            {"ts": now - 40, "kind": "say", "text": "We chose blue-green for prod.",
             "from": "Anima"},
            {"ts": now - 30, "kind": "remember", "text": "Operator's cat is named Miso."},
            {"ts": now - 20, "kind": "percept", "source": "watch",
             "text": "file tea-notes.txt appeared"},
            {"ts": now - 10, "kind": "dream",
             "dream": "Heavy rain whispered the deploy pipeline into a tapestry"},
            {"ts": now - 5, "kind": "sleep.end", "fatigue": 0, "consolidated": 2},
            {"ts": now - 1, "kind": "control", "text": "sleep"},
        ],
    )
    src = AnimaSource(runtime_dir=tmp_path)
    assert src.is_available() is True
    sessions = list(src.discover_sessions())
    assert len(sessions) == 1
    assert sessions[0].source == "anima"
    assert sessions[0].path.name == "journal.jsonl"

    recs = [rec for _, rec in src.iter_records(sessions[0])]
    kinds = [(r.type, getattr(r, "content_kind", None)) for r in recs]
    # user percept -> UserRecord; thought/say/remember/dream -> AssistantRecord;
    # watch percept + sleep.end + control skipped.
    assert kinds == [
        ("user", "string"),
        ("assistant", None),
        ("assistant", None),
        ("assistant", None),
        ("assistant", None),
    ]
    user = recs[0]
    assert isinstance(user, UserRecord)
    assert "deploy pipeline" in (user.text or "")
    assert "Miso" in recs[3].content[0].text  # remember -> AssistantRecord text block
    assert all(isinstance(r, AssistantRecord) for r in recs[1:])


def test_iter_records_resumes_from_offset(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    now = time.time()
    _write_journal(
        runtime / "journal.jsonl",
        [
            {"ts": now - 3, "kind": "say", "text": "one"},
            {"ts": now - 2, "kind": "say", "text": "two"},
            {"ts": now - 1, "kind": "say", "text": "three"},
        ],
    )
    src = AnimaSource(runtime_dir=tmp_path)
    (session,) = list(src.discover_sessions())
    all_recs = [rec for _, rec in src.iter_records(session)]
    assert len(all_recs) == 3
    # Resume after the second record: exactly one remains.
    offset_after_two = None
    for count, (offset, _) in enumerate(src.iter_records(session), start=1):
        if count == 2:
            offset_after_two = offset
    tail = [rec for _, rec in src.iter_records(session, start_offset=offset_after_two)]
    assert len(tail) == 1
    assert tail[0].content[0].text == "three"


def test_corrupt_tail_line_skipped(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    path = runtime / "journal.jsonl"
    # A torn final line (mid-write crash) must not raise.
    path.write_text(
        '{"ts": 1, "kind": "say", "text": "ok"}\n'
        '{"ts": 2, "kind": "say", "text": "tor\n'
    )
    src = AnimaSource(runtime_dir=tmp_path)
    (session,) = list(src.discover_sessions())
    recs = [rec for _, rec in src.iter_records(session)]
    assert len(recs) == 1
    assert recs[0].content[0].text == "ok"
