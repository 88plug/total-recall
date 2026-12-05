"""Static doc<->code drift linter (the KNOWN_ISSUES "future hardening" item).

A removed subcommand or a dead doc link used to ship silently because nothing
compared the markdown against the code. This module pins them together:

1. Every markdown link target in the doc set resolves to a real file
   (relative to the referencing file, then the repo root).
2. Every backticked ``total-recall <sub> [<sub> ...]`` in the doc set walks
   the registered click command tree and fails on an unregistered name.
3. Every backticked ``--flag`` in commands/*.md exists on some registered
   command (group subtree included), so a renamed option breaks CI, not users.

The doc set: README.md, CLAUDE.md, docs/**/*.md, commands/*.md, skills/*/SKILL.md.
Prose mentions ("total-recall handles ...") are not backticked and are ignored.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

DOC_FILES = sorted(
    [REPO / "README.md", REPO / "CLAUDE.md"]
    + list((REPO / "docs").rglob("*.md"))
    + list((REPO / "commands").glob("*.md"))
    + list((REPO / "skills").glob("*/SKILL.md"))
)
assert DOC_FILES, "doc set unexpectedly empty — repo layout changed?"


def _cli():
    import sys

    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from total_recall.__main__ import cli

    return cli


def _walk_command_names(group) -> dict:
    """Flat map of every fully-qualified command path -> click command."""
    out: dict = {}
    for name, cmd in group.commands.items():
        out[name] = cmd
        if hasattr(cmd, "commands"):
            for sub, scmd in cmd.commands.items():
                out[f"{name} {sub}"] = scmd
    return out


def _all_flags(commands: dict) -> set:
    flags = set()
    for cmd in commands.values():
        for p in cmd.params:
            try:
                for opt in p.opts:
                    if opt.startswith("--"):
                        flags.add(opt)
            except AttributeError:
                continue
    return flags


@pytest.mark.parametrize("path", DOC_FILES, ids=lambda p: p.name)
def test_markdown_link_targets_resolve(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    targets = re.findall(r"\]\(([^)#\s]+)\)", text)
    missing = []
    for t in targets:
        if t.startswith(("http://", "https://", "mailto:")):
            continue
        if (path.parent / t).exists() or (REPO / t).exists():
            continue
        missing.append(t)
    assert not missing, f"{path.relative_to(REPO)} links to nonexistent targets: {missing}"


def test_backticked_subcommands_are_registered() -> None:
    commands = _walk_command_names(_cli())
    bad = []
    for path in DOC_FILES:
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"`total-recall ([a-z][a-z0-9_ -]*)`", text):
            words = m.group(1).strip().split()
            # Longest prefix that is a registered command path; every extra
            # word before any --flag must also be registered (subcommand drift).
            prefix = words[0]
            rest = words[1:]
            if prefix not in commands:
                bad.append((path.name, m.group(0)))
                continue
            while rest and not rest[0].startswith("-"):
                # A leaf command's remaining words are arguments, not subcommands.
                if not hasattr(commands[prefix], "commands"):
                    break
                cand = f"{prefix} {rest[0]}"
                if cand in commands:
                    prefix = cand
                    rest = rest[1:]
                else:
                    bad.append((path.name, m.group(0)))
                    break
    assert not bad, f"docs reference unregistered subcommands: {bad}"


def test_backticked_flags_exist() -> None:
    commands = _walk_command_names(_cli())
    flags = _all_flags(commands)
    bad = []
    for path in sorted((REPO / "commands").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"`(total-recall [^`]*)`", text):
            for flag in re.findall(r"(--[a-z][a-z0-9-]*)", m.group(1)):
                if flag not in flags:
                    bad.append((path.name, flag))
    assert not bad, f"commands/*.md reference nonexistent flags: {bad}"
