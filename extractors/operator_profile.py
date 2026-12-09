"""Operator-profile extractor.

Mines the ``~/.claude/projects/*.jsonl`` corpus for *who the operator is*:
their name, handles, machines they own, vendors they prefer / ban, and
recurring philosophy ("KISS", "single-dev maintainer", etc.).

Detection is fully data-driven — no operator-specific seeds are baked in.
Every identity signal (handles, orgs, timezones, products, billing rails,
hostnames) is derived from patterns in the corpus and ranked by frequency.
The most-frequent candidate wins each field.

Output is a single :class:`OperatorProfile` dataclass (not a stream of
:class:`extractors.base.Extraction` rows) — there's exactly one operator
per machine, so a streaming-candidates API would just add noise. The
companion :mod:`index.operator` module persists the result as key/value
rows in the ``operator_profile`` SQLite table so the MCP layer can serve
the profile to future sessions cheaply.

Heuristic detail:

* **Emails**: collected by frequency; the most-common is ``email_primary``,
  the rest land in ``emails_alt``.
* **Names**: literal ``git config user.name "X"`` lines
  + ``author = "X"`` in pyproject-style snippets.
* **Handles**: derived from ``github.com/<user>``, ``gitlab.com/<user>``,
  git remote URLs, and ``@mention`` patterns; ranked by frequency.
* **Org**: derived from email domains, ``author``/``org`` fields, and
  company-name mentions near the operator's name; ranked by frequency.
* **Machines**: hostnames found in ssh/deploy/hostname contexts (tokens
  appearing as ``ssh user@<host>``, ``deploy to <host>``, etc.) plus
  Tailscale CGNAT (``100.64.0.0/10``) IPs and LAN (RFC1918) IPs.
* **Timezone**: any IANA zone (``Region/City``) or common abbreviation;
  mapped generically to canonical IANA zones, ranked by frequency.
* **Billing rail**: any major processor (paypal, stripe, paddle, etc.);
  ranked by frequency.
* **Own products**: derived from git remote repo names and ``our/my <X>
  project`` references; ranked by frequency.
* **Banned providers**: phrases like ``never recommend <provider>``.
* **Philosophy**: standing-rule statements (KISS, "single dev", etc.) with
  confidence proportional to occurrence frequency, capped at 1.0.

Designed to be cheap (single pass, regex-only) so it can run inside the
regular extraction pipeline without slowing it materially.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

__all__ = [
    "OperatorProfile",
    "extract_operator_profile",
    "extract_operator_profile_from_records",
    "extract_incremental",
    "persist_profile",
    "persist_incremental_profile",
]


# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------


@dataclass
class OperatorProfile:
    """Snapshot of the operator's identity, as mined from session logs."""

    name: str = ""
    handle: str = ""
    org: str = ""
    email_primary: str = ""
    emails_alt: list[str] = field(default_factory=list)
    github_user: str = ""
    gitlab_host: str = ""
    timezone: str = ""
    machines: dict[str, dict] = field(default_factory=dict)
    home_uplinks: list[str] = field(default_factory=list)
    default_cloud_provider: str = ""
    banned_providers: list[str] = field(default_factory=list)
    billing_rail: str = ""
    scm_policy: str = ""
    philosophy: list[str] = field(default_factory=list)
    own_products: list[str] = field(default_factory=list)
    confidence: dict[str, float] = field(default_factory=dict)
    sources: dict[str, list[str]] = field(default_factory=dict)

    def to_field_dict(self) -> dict[str, Any]:
        """Return ``{field_name: value}`` for the storable scalar fields.

        Excludes ``confidence`` and ``sources`` — those are auxiliary metadata
        that :func:`persist_profile` writes per-field, not as their own row.
        """
        return {
            "name": self.name,
            "handle": self.handle,
            "org": self.org,
            "email_primary": self.email_primary,
            "emails_alt": self.emails_alt,
            "github_user": self.github_user,
            "gitlab_host": self.gitlab_host,
            "timezone": self.timezone,
            "machines": self.machines,
            "home_uplinks": self.home_uplinks,
            "default_cloud_provider": self.default_cloud_provider,
            "banned_providers": self.banned_providers,
            "billing_rail": self.billing_rail,
            "scm_policy": self.scm_policy,
            "philosophy": self.philosophy,
            "own_products": self.own_products,
        }


# ---------------------------------------------------------------------------
# Regexes
# ---------------------------------------------------------------------------


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Domains and local-parts that never carry a real operator address:
# RFC 2606 reserved TLDs (test/invalid/localhost — an address there is
# unreachable by definition) and version coordinates posing as locals
# ("pkg__name@0.73.0"). example.com/org/net stay usable: they are the
# conventional stand-in in real docs (and this codebase's own tests).
_RESERVED_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "example.test",
        "example.invalid",
        "invalid",
        "localhost",
        "test",
        "test.com",
    }
)
_FULL_NAME_RE = re.compile(r"\b[A-Z][a-z]+\s+[A-Z][a-z]+\b")
_GIT_USER_NAME_RE = re.compile(r"""git\s+config\s+user\.name\s+["']([^"']+)["']""", re.IGNORECASE)
_AUTHOR_RE = re.compile(r"""author\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
# Git commit identity trailer: "identity: Andrew Mello <andrew@88plug.com>".
# The strongest first-person signal in a corpus: the name AND the email are
# declared together in one line of the operator's own git output.
_GIT_IDENTITY_RE = re.compile(
    r"""identity:\s*([A-Z][a-zA-Z.'-]*(?:\s+[A-Z][a-zA-Z.'-]*)*)\s*<([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})>"""
)
# Hostname: tokens appearing in ssh/deploy/hostname invocation contexts.
# Captures identifiers that look like machine names (contain a hyphen or
# start with a known prefix like relay-, host-, node-) in positional
# contexts that indicate the token IS the target host.
_HOSTNAME_CONTEXT_RE = re.compile(
    r"""(?:ssh\s+(?:[A-Za-z0-9_]+@)?([\w][\w.-]{1,48}[\w])"""
    r"""|deploy(?:ing|ed)?\s+to\s+([\w][\w.-]{1,48}[\w])"""
    r"""|hostname[:\s]+([\w][\w.-]{1,48}[\w]))""",
    re.IGNORECASE,
)
# Also match repeated hyphenated identifiers that look like hostnames
# (e.g. relay-sin-01, web-prod-3) — at least one hyphen, no dots.
_HOSTNAME_TOKEN_RE = re.compile(r"\b([a-z][a-z0-9]*(?:-[a-z0-9]+){1,4})\b")


# Common English words and shell/log vocabulary that the free-text capture
# regexes pick up as if they were product names, banned vendors or hostnames.
# Kept deliberately small and generic: real identity terms are proper nouns,
# so anything here is noise by construction.
_NOISE_TOKENS: frozenset[str] = frozenset(
    {
        # articles / pronouns / prepositions
        "a",
        "an",
        "the",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "to",
        "on",
        "in",
        "at",
        "of",
        "for",
        "and",
        "or",
        "but",
        "any",
        "all",
        "we",
        "you",
        "our",
        "your",
        "my",
        "me",
        "us",
        "i",
        # function words observed after "never use/recommend/mention X" in
        # real corpora ("never use th 2 shuffle", "never use during a
        # resume") — none of these is ever a provider
        "th",
        "during",
        "them",
        "they",
        "he",
        "she",
        "who",
        "which",
        "why",
        "how",
        "when",
        "while",
        "until",
        "since",
        "because",
        "than",
        "then",
        "else",
        "also",
        "one",
        "two",
        "each",
        "per",
        "via",
        "some",
        "most",
        # generic nouns that show up in prose about the work
        "word",
        "words",
        "generic",
        "metrics",
        "metric",
        "line",
        "lines",
        "file",
        "files",
        "code",
        "test",
        "tests",
        "thing",
        "things",
        "stuff",
        "item",
        "items",
        "value",
        "values",
        "info",
        "infos",
        "name",
        "names",
        "data",
        "log",
        "logs",
        "error",
        "errors",
        "output",
        "input",
        "connection",
        "connections",
        "reachable",
        "launched",
        "returned",
        "running",
        "started",
        "stopped",
        "failed",
        "success",
        "status",
        # shell / tooling verbs and nouns
        "bash",
        "sh",
        "zsh",
        "shell",
        "echo",
        "grep",
        "sed",
        "awk",
        "cat",
        "edited",
        "reconstructed",
        "fork",
        "super",
        "compose",
    }
)

# GitHub accounts that are never the operator.
_GITHUB_USER_STOPLIST: frozenset[str] = frozenset({"anthropics", "anthropic", "claude-code"})


def _is_noise_token(s: str) -> bool:
    """True when a captured token is common vocabulary rather than a name."""
    t = (s or "").strip().lower()
    if not t or t in _NOISE_TOKENS:
        return True
    # Bare integers ("361") are never a vendor or a product.
    return t.isdigit()


# Hostname shape rules.
#
# The old acceptance test had an escape hatch — a bare alphabetic token was
# accepted whenever it was >= 8 chars and absent from a hand-written word
# list. English is open-ended, so that list could never keep up: `ssh
# connections`, `deploying to production` and `hostname: reachability` all
# matched the context regex and were recorded as machines (191 "hosts" on a
# real corpus, of which most were prose).
#
# Replaced by shape, which is closed: a real hostname carries a hyphen, a
# digit or a dot. A bare word is admitted only when the corpus also contains
# a host-shaped member of the same family (`yuzu` because `yuzu01` exists),
# which is why this has to run after the whole stream is collected rather
# than per-line.

# Closed word class: parts that only ever appear in hyphenated English
# phrases ("key-based", "read-only", "off-subnet"), never in a real hostname.
_HOSTNAME_ENGLISH_PARTS: frozenset[str] = frozenset(
    [
        "key",
        "based",
        "off",
        "subnet",
        "mid",
        "play",
        "local",
        "forward",
        "read",
        "only",
        "write",
        "fail",
        "delay",
        "long",
        "short",
        "high",
        "low",
        "first",
        "last",
        "next",
        "prev",
        "old",
        "new",
        "full",
        "half",
        "auto",
        "manual",
        "re",
        "test",
        "exports",
        "product",
        "plane",
        "close",
        "open",
        "up",
        "down",
        "in",
        "out",
        "on",
        "pre",
        "post",
        "non",
        "anti",
        "sub",
        "super",
        "multi",
        "single",
        "dual",
        "cross",
        "inter",
        "intra",
        "self",
        "same",
        "other",
        "any",
        "all",
        "none",
        "user",
        "demo",
        "customer",
        "prod",
        "dev",
        "stage",
        "main",
    ]
)


def _host_is_shaped(host: str) -> bool:
    """True when a token carries hostname punctuation or a digit."""
    return "-" in host or "." in host or any(c.isdigit() for c in host)


def _host_is_english_compound(host: str) -> bool:
    """True for hyphenated English phrases like ``read-only`` or ``key-based``."""
    if "-" not in host or "." in host or any(c.isdigit() for c in host):
        return False
    return all(part in _HOSTNAME_ENGLISH_PARTS for part in host.split("-"))


def _filter_hostnames(candidates: dict[str, dict]) -> dict[str, dict]:
    """Keep only candidates whose *shape* says hostname.

    Two passes. First keep the host-shaped tokens that are not English
    compounds — that set is the evidence. Then admit a bare word only if it
    is the stem of one of those (``yuzu`` given ``yuzu01``), so a real host
    referred to by its short name survives while prose does not.

    Measured on a 136k-message corpus: 191 candidates -> 57, and *more* real
    hosts retained (22/22 against 19/20 — the old rule dropped ``yuzu``).
    """
    core = {h for h in candidates if _host_is_shaped(h) and not _host_is_english_compound(h)}

    def _is_stem_of_core(host: str) -> bool:
        for shaped in core:
            if shaped == host or not shaped.startswith(host):
                continue
            nxt = shaped[len(host)]
            if nxt.isdigit() or nxt in "-.":
                return True
        return False

    return {
        h: slot
        for h, slot in candidates.items()
        if (h in core) or (not _host_is_shaped(h) and _is_stem_of_core(h))
    }


# Product names are proper nouns. The "our|my X project" pattern captures the
# word immediately before the noun, which in natural prose is usually a
# modifier — "our new CLI tool", "my existing compose project" yielded `new`
# and `existing`. Determiners and participles are closed classes, so they can
# be excluded by rule rather than by an ever-growing list.
_PRODUCT_MODIFIERS: frozenset[str] = frozenset(
    [
        "own",
        "new",
        "old",
        "existing",
        "current",
        "entire",
        "whole",
        "actual",
        "real",
        "local",
        "remote",
        "active",
        "exact",
        "full",
        "same",
        "only",
        "other",
        "next",
        "last",
        "first",
        "best",
        "main",
        "previous",
        "original",
        "initial",
        "final",
        "latest",
        "legacy",
        "shared",
        "internal",
        "external",
        "upstream",
        "downstream",
        "default",
        "custom",
        "generic",
        "simple",
        "basic",
        "single",
        "multi",
        "whole",
    ]
)


def _looks_like_product_name(token: str) -> bool:
    """Reject modifiers and past participles captured in product position."""
    t = (token or "").strip().lower()
    if not t or t in _PRODUCT_MODIFIERS or _is_noise_token(t):
        return False
    # "our edited compose project", "my reconstructed tool" — a participle
    # describes what was done to a thing, it is never the thing's name.
    return not (len(t) > 4 and t.endswith("ed") and "-" not in t)


def _identity_tokens_from_email(email: str | None) -> set[str]:
    """Tokens that corroborate a candidate as the operator's own.

    From ``andrew@88plug.com``: ``andrew`` (local part, plus each
    dot/dash component) and ``88plug`` (second-level domain label).
    """
    tokens: set[str] = set()
    if not email or "@" not in email:
        return tokens
    local, domain = email.split("@", 1)
    tokens.add(local.lower())
    for tok in re.split(r"[._+\-]", local):
        if tok:
            tokens.add(tok.lower())
    domain_parts = domain.rstrip(".").split(".")
    if len(domain_parts) >= 2:
        tokens.add(domain_parts[-2].lower())
    return tokens


def _shares_identity_token(candidate: str, identity_tokens: set[str]) -> bool:
    """True when any word of ``candidate`` is a known identity token."""
    if not candidate or not identity_tokens:
        return False
    lowered = candidate.lower()
    if lowered in identity_tokens:
        return True
    return any(tok in identity_tokens for tok in lowered.split() if len(tok) >= 2)


def _ranked_by_corroboration(
    counts: Counter[str], identity_tokens: set[str]
) -> list[tuple[str, int]]:
    """Order candidates by (corroborated, frequency), both descending."""
    return sorted(
        counts.items(),
        key=lambda kv: (_shares_identity_token(kv[0], identity_tokens), kv[1]),
        reverse=True,
    )


def _best_corroborated(counts: Counter[str], identity_tokens: set[str]) -> tuple[str, int]:
    """Highest-ranked candidate under :func:`_ranked_by_corroboration`."""
    ranked = _ranked_by_corroboration(counts, identity_tokens)
    return ranked[0] if ranked else ("", 0)


def _looks_like_person_name(s: str) -> bool:
    """Reject free-text two-cap matches that are obviously product/service
    names, not people. ``Claude Code`` / ``Sidecar Network`` / ``Cloudflare
    Tunnel`` all get rejected because ``Code/Network/Tunnel`` are common
    product nouns. ``Dana Lopez`` / ``Sam Rivera`` survive.
    """
    parts = (s or "").split()
    if len(parts) != 2:
        return False
    # Determiner-initial free-text matches ("The Cruise Plan") are never
    # person names; real explicit captures never lead with an article.
    if parts[0].lower() in ("the", "a", "an"):
        return False
    return parts[1] not in _PRODUCT_NOUN_SUFFIXES


_PRODUCT_NOUN_SUFFIXES: frozenset[str] = frozenset(
    {
        "Code",
        "Tool",
        "Tools",
        "Service",
        "Services",
        "Cloud",
        "Network",
        "Networks",
        "Action",
        "Actions",
        "Request",
        "Requests",
        "Tunnel",
        "Worker",
        "Workers",
        "Engine",
        "Engines",
        "Studio",
        "Platform",
        "Functions",
        "Pages",
        "Sites",
        "Bot",
        "Bots",
        "API",
        "APIs",
        "SDK",
        "CLI",
        "App",
        "Apps",
        "Hub",
        "Router",
        "Routers",
        "Server",
        "Servers",
        "Mono",
        "Sans",
        "Serif",
        "Card",
        "Cards",
        "Notification",
        "Notifications",
        "Token",
        "Tokens",
        "Opus",
        "Sonnet",
        "Haiku",
        "Pro",
        "Plus",
        "Max",
        "Mini",
        "Lite",
        "Connector",
        "Connectors",
        "Plugin",
        "Plugins",
        "Module",
        "Modules",
        "Turnstile",
        "Manager",
        "Console",
        "Dashboard",
        "Micro",
        "Macro",
        "Edge",
        "Core",
        "Stack",
        "Suite",
        "Lab",
        "Labs",
        "Gateway",
        "Proxy",
        "Filter",
        "Queue",
        "Stream",
        "Event",
        "Plan",
        "Plans",
        "Info",
        "Information",
        "Subscription",
        "Overview",
        "Summary",
        "Details",
        "Office",
        "Build",
    }
)


def _looks_like_real_name(s: str) -> bool:
    """Reject placeholders + obvious non-names from git/author captures.

    Transcripts frequently quote *instructions* like ``git config user.name "X"``
    or ``author = "your name"`` where ``X`` / ``your name`` is a literal
    placeholder, not a real identity. Filter these so they don't outrank
    actual operator names.
    """
    s = (s or "").strip()
    if len(s) < 3 or len(s) > 80:
        return False
    sl = s.lower()
    if sl in _NAME_PLACEHOLDERS:
        return False
    # Must contain at least one alphabetic char.
    return any(c.isalpha() for c in s)


_NAME_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "x",
        "y",
        "z",
        "foo",
        "bar",
        "baz",
        "qux",
        "name",
        "your name",
        "yourname",
        "user",
        "username",
        "operator",
        "the operator",
        "first last",
        "firstname lastname",
        "first.last",
        "test",
        "test user",
        "example",
        "sample",
        "default",
        "todo",
        "tbd",
        "n/a",
        "none",
        "null",
        "claude",
        "claude code",
        "anthropic",
        "ai assistant",
    }
)


# Common English words that may follow ``ssh``/``deploy``/``hostname`` in
# prose and would otherwise be mis-matched as machine names. Not exhaustive
# — just the high-frequency false-positives observed in real corpora.
_HOSTNAME_COMMON_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "this",
        "that",
        "your",
        "our",
        "their",
        "his",
        "her",
        "its",
        "for",
        "from",
        "into",
        "onto",
        "with",
        "without",
        "after",
        "before",
        "key",
        "keys",
        "file",
        "files",
        "path",
        "paths",
        "session",
        "sessions",
        "shell",
        "user",
        "users",
        "remote",
        "local",
        "host",
        "server",
        "client",
        "agent",
        "service",
        "config",
        "log",
        "logs",
        "data",
        "code",
        "script",
        "command",
        "process",
        "thread",
        "port",
        "address",
        "domain",
        "name",
        "void",
        "null",
        "any",
        "all",
        "some",
        "none",
        "off",
        "on",
        "up",
        "down",
        "pubkey",
        "creds",
        "secret",
        "secrets",
        "password",
        "passwd",
        "token",
        "what",
        "which",
        "where",
        "when",
        "why",
        "how",
        "who",
        "exposures",
        "exposure",
        "again",
        "now",
        "later",
        "today",
        "tomorrow",
    }
)
_TAILSCALE_RE = re.compile(r"\b(100\.\d{1,3}\.\d{1,3}\.\d{1,3})\b")
_LAN_RE = re.compile(
    r"\b((?:10\.\d{1,3}\.\d{1,3}\.\d{1,3})"
    r"|(?:172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})"
    r"|(?:192\.168\.\d{1,3}\.\d{1,3}))\b"
)
_BANNED_RE = re.compile(
    r"(?i)never\s+(?:ever\s+)?(?:recommend|use|mention)\s+(?:or\s+\w+\s+)?(\w+)"
)

# Handle: derive from github.com/<user>, gitlab.com/<user>, git remote URLs,
# and @mention patterns.
_HANDLE_GITHUB_RE = re.compile(r"github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})")
_HANDLE_GITLAB_RE = re.compile(r"gitlab\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})")
_HANDLE_GIT_REMOTE_RE = re.compile(
    r"(?:git@[\w.-]+:|https?://[\w.-]+/)([A-Za-z0-9][A-Za-z0-9_-]{0,38})/[\w.-]+\.git"
)
_HANDLE_MENTION_RE = re.compile(r"@([A-Za-z0-9][A-Za-z0-9_-]{1,38})\b")

# Placeholder org values captured from "org: example" / "organization: test" in
# pasted docs and fixtures — never a real organization.
_ORG_PLACEHOLDER_VALUES: frozenset[str] = frozenset(
    {
        "example",
        "sample",
        "demo",
        "test",
        "tests",
        "invalid",
        "unknown",
        "none",
        "null",
        "your-org",
        "my-org",
        "the-org",
    }
)

# An "org:" capture that contains an English function word is a sentence, not
# an organization ("organization: without an X-Org-Id header, the first one
# the user joined" — devin instructions pasted into a transcript, 107x on a
# real corpus). Real orgs are 1-4 proper-noun words ("Acme Corp", "Nova
# Labs"). A leading digit is a version ("org: 6.15").
_ORG_FUNCTION_WORDS: frozenset[str] = frozenset(
    {
        "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with",
        "without", "first", "one", "user", "header", "joined", "no", "not",
        "usually", "means", "same", "goal", "agents", "budget", "issues",
        "entry", "profile", "environments", "access", "all", "any", "each",
        "every", "some", "most", "more", "less", "than", "then", "that",
        "this", "these", "those", "was", "is", "are", "be", "been", "has",
        "have", "it", "its",
    }
)


def _looks_like_org_name(s: str) -> bool:
    """Reject org-field captures that are sentences or versions."""
    t = (s or "").strip()
    if not t or t[0].isdigit():
        return False
    words = t.split()
    if len(words) > 4:
        return False
    return not any(w.lower() in _ORG_FUNCTION_WORDS for w in words)


# GitHub user (separate from handle — used for github_user field specifically)
_GITHUB_USER_RE = re.compile(r"github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})")
_GITLAB_HOST_RE = re.compile(
    r"(?:gitlab[\s@]|self.?hosted\s+gitlab.*?)\b([a-z0-9][a-z0-9\-]+\.[a-z]{2,})\b",
    re.IGNORECASE,
)

# Org: derive from email domain, author/org fields, and company mentions near
# the operator name.
_ORG_FROM_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)\.[A-Za-z]{2,}"
)
_ORG_FIELD_RE = re.compile(
    r"""(?:org(?:anization)?|company)\s*[:=]\s*["']?([A-Za-z0-9][A-Za-z0-9 &,._-]{1,60})""",
    re.IGNORECASE,
)

# Timezone: anchored IANA zone — must start with a known geographic region
# prefix so that code paths like ``Jc/Jmin/Jmax`` and prose like
# ``Pull/Request`` are never mistaken for timezone values.
_IANA_REGION_PREFIX = (
    r"(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia"
    r"|Europe|Indian|Pacific|US|Etc|GMT)"
)
_TIMEZONE_IANA_RE = re.compile(r"\b(" + _IANA_REGION_PREFIX + r"/[A-Za-z_]+(?:/[A-Za-z_]+)?)\b")
# Fast set of valid IANA region prefixes for the post-extraction filter.
_IANA_VALID_REGIONS: frozenset[str] = frozenset(
    {
        "Africa",
        "America",
        "Antarctica",
        "Arctic",
        "Asia",
        "Atlantic",
        "Australia",
        "Europe",
        "Indian",
        "Pacific",
        "US",
        "Etc",
        "GMT",
    }
)
# Common abbreviation → IANA mapping (generic, not Eastern-biased).
_TZ_ABBREV: dict[str, str] = {
    "EST": "America/New_York",
    "EDT": "America/New_York",
    "CST": "America/Chicago",
    "CDT": "America/Chicago",
    "MST": "America/Denver",
    "MDT": "America/Denver",
    "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles",
    "GMT": "Europe/London",
    "BST": "Europe/London",
    "CET": "Europe/Paris",
    "CEST": "Europe/Paris",
    "EET": "Europe/Helsinki",
    "EEST": "Europe/Helsinki",
    "IST": "Asia/Kolkata",
    "JST": "Asia/Tokyo",
    "KST": "Asia/Seoul",
    "CST_CHINA": "Asia/Shanghai",
    "AEST": "Australia/Sydney",
    "AEDT": "Australia/Sydney",
    "NZST": "Pacific/Auckland",
    "NZDT": "Pacific/Auckland",
    "UTC": "UTC",
}
_TZ_ABBREV_RE = re.compile(r"\b(" + "|".join(re.escape(k) for k in _TZ_ABBREV) + r")\b")
# Also match US/... aliases.
_TZ_US_ALIAS_RE = re.compile(r"\b(US/(?:Eastern|Central|Mountain|Pacific|Alaska|Hawaii))\b")
_US_ALIAS_MAP: dict[str, str] = {
    "US/Eastern": "America/New_York",
    "US/Central": "America/Chicago",
    "US/Mountain": "America/Denver",
    "US/Pacific": "America/Los_Angeles",
    "US/Alaska": "America/Anchorage",
    "US/Hawaii": "Pacific/Honolulu",
}

# Billing rail: generic reference set of major processors.
_BILLING_RAIL_RE = re.compile(
    r"\b(paypal|stripe|paddle|lemonsqueezy|lemon\s+squeezy|braintree|chargebee|"
    r"recurly|fastspring|gumroad|woocommerce|shopify\s+payments|square)\b",
    re.IGNORECASE,
)

# ISP / uplink: generic reference list — no single-operator bias.
_UPLINK_RE = re.compile(
    r"\b(Starlink|SpaceX\s+Starlink|Frontier|Verizon|Comcast|Xfinity|Spectrum|"
    r"Cox|AT&T|T-Mobile\s+Home|CenturyLink|Lumen|Ziply|Wave|Optimum|Altice|"
    r"WOW|Windstream|Kinetic|Breezeline)\b",
    re.IGNORECASE,
)

# Own products: derive from "our <X> project", "my <X> project", git remote
# repo names (last path component before .git).
_OWN_PRODUCT_PHRASE_RE = re.compile(
    r"""(?:our|my)\s+([\w][\w-]{1,40})\s+(?:project|tool|plugin|service|app|library|lib|repo)\b""",
    re.IGNORECASE,
)
_OWN_PRODUCT_GIT_REPO_RE = re.compile(
    r"""(?:git@[\w.-]+:|https?://[\w.-]+/[\w.-]+/)([A-Za-z0-9][\w.-]{0,60})\.git""",
    re.IGNORECASE,
)

# Philosophy phrases — match common standing-rule statements.
_PHILOSOPHY_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bKISS\b"), "KISS"),
    (re.compile(r"\bsingle[-\s]?dev\b", re.IGNORECASE), "single-dev maintainer"),
    (re.compile(r"\bself[-\s]?host(?:ed|ing)?\b", re.IGNORECASE), "self-hosted"),
    (re.compile(r"\bverify\s+before\s+assert", re.IGNORECASE), "verify before asserting"),
    (re.compile(r"\bbias\s+to\s+action\b", re.IGNORECASE), "bias to action"),
    (re.compile(r"\bfour\s+ds\b", re.IGNORECASE), "Four Ds filter"),
    (re.compile(r"\bMCP[-\s]?first\b", re.IGNORECASE), "MCP-first"),
]


# Defaults from the research brief — used when the corpus is silent but the
# field has a well-known canonical value. Confidence is correspondingly low.
_DEFAULT_HINTS: dict[str, tuple[Any, float]] = {}


# ---------------------------------------------------------------------------
# Iteration helpers
# ---------------------------------------------------------------------------


def _iter_jsonl_records(path: Path) -> Iterable[tuple[int, dict]]:
    """Yield ``(line_no, parsed_record)`` from a JSONL file.

    Malformed lines are skipped silently — extractors are best-effort
    and the corpus occasionally contains partial writes.
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    yield idx, json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError as exc:  # pragma: no cover — filesystem race
        log.debug("could not read %s: %s", path, exc)
        return


def _extract_text_from_record(rec: dict) -> str:
    """Flatten the text content of a single JSONL record to a single string.

    Handles both legacy "content as string" and the modern
    ``message.content = [{type:text, text:...}, ...]`` shape.
    """
    parts: list[str] = []
    msg = rec.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict):
                    t = blk.get("text") or blk.get("content")
                    if isinstance(t, str):
                        parts.append(t)
    # Some record types put text at the top level.
    for key in ("content", "text", "title"):
        v = rec.get(key)
        if isinstance(v, str):
            parts.append(v)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Main extractor
# ---------------------------------------------------------------------------


def _iter_text_from_paths(
    jsonl_paths: Iterable[Path],
) -> Iterable[tuple[str, str, int, str | None]]:
    """Yield ``(text, source, line_no, role)`` quadruples by walking JSONL files."""
    for path in jsonl_paths:
        path = Path(path)
        for line_no, rec in _iter_jsonl_records(path):
            text = _extract_text_from_record(rec)
            if text:
                yield text, str(path), line_no, getattr(rec, "type", None)


def _iter_text_from_records(
    records: Iterable[Any],
) -> Iterable[tuple[str, str, int, str | None]]:
    """Yield ``(text, source, line_no, role)`` quadruples from in-memory records.

    Accepts both :class:`lib.schema.Record` instances (using
    ``source_file`` + ``byte_offset`` for citation) and raw dicts of the
    Claude Code JSONL shape (``message.content`` either string or list).
    """
    for rec in records:
        text: str = ""
        source: str = "<record>"
        line_no: int = 0
        if isinstance(rec, dict):
            text = _extract_text_from_record(rec)
            source = str(rec.get("source_file", "<record>"))
            line_no = int(rec.get("byte_offset", 0) or 0)
            role = str(rec.get("type") or "") or None
        else:
            # Record-like: prefer .text, then assistant content blocks.
            t = getattr(rec, "text", None)
            if isinstance(t, str) and t:
                text = t
            else:
                blocks = getattr(rec, "content", None) or []
                parts: list[str] = []
                for b in blocks:
                    btype = getattr(b, "type", None)
                    bt = getattr(b, "text", None)
                    if btype == "text" and isinstance(bt, str):
                        parts.append(bt)
                if parts:
                    text = "\n".join(parts)
            source_attr = getattr(rec, "source_file", None)
            source = str(source_attr) if source_attr else "<record>"
            line_no = int(getattr(rec, "byte_offset", 0) or 0)
            role = getattr(rec, "type", None)
        if text:
            yield text, source, line_no, role


def _extract_from_text_stream(
    stream: Iterable[tuple],
) -> OperatorProfile:
    """Shared mining body: consume ``(text, source, line_no)`` triples.

    A 4th element ``role`` is accepted when present (``user`` / ``assistant`` /
    ``system``); callers built before roles exist yield 3-tuples. Role gates
    only fields where voice matters (banned providers: assistant research
    output and harness preambles are not the operator's preferences).
    """
    profile = OperatorProfile()

    email_counts: Counter[str] = Counter()
    # Emails declared in a git identity trailer (Name <email>) — first-person
    # declarations, ranked above any frequency-mined address.
    identity_email_counts: Counter[str] = Counter()
    name_counts: Counter[str] = Counter()
    explicit_name_counts: Counter[str] = Counter()
    machine_hits: dict[str, dict[str, Any]] = {}
    tailscale_ips: list[str] = []
    lan_ips: list[str] = []
    banned: Counter[str] = Counter()
    handles: Counter[str] = Counter()
    orgs: Counter[str] = Counter()
    github_users: Counter[str] = Counter()
    gitlab_hosts: Counter[str] = Counter()
    timezones: Counter[str] = Counter()
    billing: Counter[str] = Counter()
    uplinks: Counter[str] = Counter()
    uplink_display: dict[str, str] = {}
    own_prods: Counter[str] = Counter()
    philosophy_hits: Counter[str] = Counter()

    sources: dict[str, list[str]] = {}

    def _cite(key: str, source: str, line_no: int, max_cites: int = 5) -> None:
        bucket = sources.setdefault(key, [])
        cite = f"{source}:{line_no}"
        if cite not in bucket and len(bucket) < max_cites:
            bucket.append(cite)

    for item in stream:
        if isinstance(item, tuple) and len(item) >= 4:
            text, source, line_no, role = item[0], item[1], item[2], item[3]
        else:
            text, source, line_no = item
            role = None
        if not text:
            continue

        for m in _EMAIL_RE.findall(text):
            em = m.lower()
            # Reserved/example domains (test fixtures, docs placeholders) and
            # version coordinates posing as locals ("pkg__name@0.73.0")
            # are never the operator's address. "git@github.com" is the git
            # remote protocol pseudo-address, not a person. A domain whose
            # first label is numeric ("brace-expansion@5.0.9.patch") is a
            # version coordinate, not mail.
            local, _, domain = em.partition("@")
            if (
                domain in _RESERVED_EMAIL_DOMAINS
                or "__" in local
                or local == "git"
                or (domain.split(".") and domain.split(".")[0].isdigit())
            ):
                continue
            email_counts[em] += 1
            _cite("email", source, line_no)

        # Name signals split by source authority. Explicit identity
        # declarations (`git config user.name "X"`, `author = "X"`) are
        # CATEGORICALLY stronger than free-text two-cap matches: any number
        # of "Claude Code" mentions in transcripts cannot outrank a single
        # explicit `git config user.name "Sam Rivera"` declaration.
        # Free-text is only used when no explicit source exists.
        for m in _FULL_NAME_RE.findall(text):
            if _looks_like_person_name(m):
                name_counts[m] += 1
                _cite("name", source, line_no)
        for m in _GIT_USER_NAME_RE.findall(text):
            if _looks_like_real_name(m):
                explicit_name_counts[m] += 1
                _cite("name", source, line_no)
        for m in _AUTHOR_RE.findall(text):
            if _looks_like_real_name(m):
                explicit_name_counts[m] += 1
                _cite("name", source, line_no)
        for m_name, m_email in _GIT_IDENTITY_RE.findall(text):
            if _looks_like_real_name(m_name):
                explicit_name_counts[m_name] += 1
                _cite("name", source, line_no)
                em = m_email.lower()
                local, _, domain = em.partition("@")
                if domain not in _RESERVED_EMAIL_DOMAINS and "__" not in local and local != "git":
                    identity_email_counts[em] += 1
                    _cite("email", source, line_no)

        # Hostnames: context-anchored (ssh/deploy/hostname lines). The
        # context regex matches the first word after `ssh`/`deploy to`/etc,
        # which on free-text prose picks up common English words ("ssh key",
        # "deploy to production for your remote file"). Filter the candidate
        # against a short common-word stoplist and require either a hyphen,
        # a digit, a dot, OR a non-common token of length>=5.
        for m in _HOSTNAME_CONTEXT_RE.finditer(text):
            # Groups 1-3 correspond to the three alternatives.
            host = m.group(1) or m.group(2) or m.group(3) or ""
            host = host.lower().strip(".")
            if not (host and len(host) >= 3):
                continue
            # Reject pure IPs — those land in lan_ips / tailscale_ips.
            if all(c.isdigit() or c == "." for c in host):
                continue
            # Hostnames never start with a digit ("512-bit" is a WPA key
            # size from router research, not a machine).
            if host[0].isdigit():
                continue
            # Shape is decided once, over the whole candidate set, by
            # _filter_hostnames() at reduce time — a bare name like `yuzu`
            # can only be judged against the rest of the corpus (`yuzu01`).
            # Only the cheap, context-free rejections happen here.
            if host in _HOSTNAME_COMMON_WORDS or _is_noise_token(host):
                continue
            # Strip a trailing dot (the regex captures one) — already done above.
            slot = machine_hits.setdefault(host, {"role": "", "ip": "", "tailscale": "", "hits": 0})
            slot["hits"] += 1
            _cite("machines", source, line_no)

        for ip in _TAILSCALE_RE.findall(text):
            tailscale_ips.append(ip)
            _cite("machines", source, line_no)
        for ip in _LAN_RE.findall(text):
            lan_ips.append(ip)
            _cite("machines", source, line_no)

        for victim in _BANNED_RE.findall(text):
            v = victim.lower().strip()
            # Banned providers are the operator's own preferences. Assistant
            # research output ("never use milk ... frother" in a Jura
            # product table) and harness/system preambles ("never use
            # bash commands") are NOT the operator's voice — only user
            # records count. Function words ("th", "during") that survive
            # the stoplist regex are dropped here as well.
            if role is not None and role != "user":
                continue
            if v and not _is_noise_token(v):
                banned[v] += 1
                _cite("banned_providers", source, line_no)

        # Handle: aggregate from github.com/<user>, gitlab.com/<user>,
        # git remote URLs, and @mentions; rank by frequency.
        _HANDLE_STOPLIST = {
            "anthropic",
            "anthropics",
            "claude",
            "claude-code",
            "openai",
            "google",
            "microsoft",
            "facebook",
            "meta",
            "aws",
            "amazon",
        }
        for h in _HANDLE_GITHUB_RE.findall(text):
            hk = h.lower()
            if hk not in _HANDLE_STOPLIST:
                handles[hk] += 1
                _cite("handle", source, line_no)
        for h in _HANDLE_GITLAB_RE.findall(text):
            hk = h.lower()
            if hk not in _HANDLE_STOPLIST:
                handles[hk] += 1
                _cite("handle", source, line_no)
        for h in _HANDLE_GIT_REMOTE_RE.findall(text):
            hk = h.lower()
            if hk not in _HANDLE_STOPLIST:
                handles[hk] += 1
                _cite("handle", source, line_no)
        for m in _HANDLE_MENTION_RE.finditer(text):
            # An @mention inside an email address ("contain@containerstore.com",
            # "andrew@88plug.com") is not a handle: reject when the capture
            # is followed by a dot + alphanumeric (a domain continues).
            # finditer (not findall) so backtracking cannot shrink the
            # capture to dodge the check.
            if text[m.end()] == "." and text[m.end() + 1 : m.end() + 2].isalnum():
                continue
            hk = m.group(1).lower()
            if hk not in _HANDLE_STOPLIST and len(hk) >= 3:
                handles[hk] += 1
                _cite("handle", source, line_no)

        # Org: derive from email domain tokens, org/company fields.
        _ORG_DOMAIN_STOPLIST = {
            "gmail",
            "yahoo",
            "hotmail",
            "outlook",
            "icloud",
            "proton",
            "protonmail",
            "fastmail",
            "hey",
            "duck",
            "anthropic",
            "claude",
            "github",
            "gitlab",
            "google",
            "microsoft",
            "apple",
            "amazon",
        }
        # Org-from-email is deferred to the reduce step: harvesting every
        # address in the corpus made the operator's org the vendor of a page
        # they researched ("contain@containerstore.com" -> org
        # containerstore). Only the *ranked* emails (below) may feed orgs.
        for org_name in _ORG_FIELD_RE.findall(text):
            ot = org_name.strip()
            first = ot.split()[0].strip(",.").lower() if ot.split() else ""
            if ot and first not in _ORG_PLACEHOLDER_VALUES and _looks_like_org_name(ot):
                orgs[ot] += 1
                _cite("org", source, line_no)

        for gh in _GITHUB_USER_RE.findall(text):
            ghn = gh.lower()
            # Filter obvious non-personal users (orgs / project names get
            # captured here too; we just rank by frequency below).
            github_users[ghn] += 1
            _cite("github_user", source, line_no)

        for h in _GITLAB_HOST_RE.findall(text):
            gitlab_hosts[h] += 1
            _cite("gitlab_host", source, line_no)

        # Timezone: IANA zones + abbreviations, all mapped generically.
        # The regex already anchors to known region prefixes; no extra
        # check needed here — just count what matched.
        for tz in _TIMEZONE_IANA_RE.findall(text):
            timezones[tz] += 1
            _cite("timezone", source, line_no)
        for abbr in _TZ_ABBREV_RE.findall(text):
            iana = _TZ_ABBREV.get(abbr) or abbr
            if iana:
                timezones[str(iana)] += 1
                _cite("timezone", source, line_no)
        for alias in _TZ_US_ALIAS_RE.findall(text):
            iana = _US_ALIAS_MAP.get(alias) or alias
            if iana:
                timezones[str(iana)] += 1
                _cite("timezone", source, line_no)

        for b in _BILLING_RAIL_RE.findall(text):
            # Normalize multi-word names.
            bk = re.sub(r"\s+", "", b.lower())
            billing[bk] += 1
            _cite("billing_rail", source, line_no)

        for u in _UPLINK_RE.findall(text):
            # Count case-insensitively but keep a proper-noun display form:
            # the ISP list matched both "wave" and "Wave", which ranked as two
            # separate uplinks. ISP names are proper nouns, so a capitalised
            # sighting wins the display spelling.
            uk = re.sub(r"\s+", " ", u.strip())
            if not uk:
                continue
            key = uk.lower()
            uplinks[key] += 1
            prev = uplink_display.get(key)
            if prev is None or (uk[:1].isupper() and not prev[:1].isupper()):
                uplink_display[key] = uk
            _cite("home_uplinks", source, line_no)

        # Own products: "our/my <name> project/tool/..." and git repo names.
        for prod in _OWN_PRODUCT_PHRASE_RE.findall(text):
            pk = prod.lower().strip()
            if pk and _looks_like_product_name(pk):
                own_prods[pk] += 1
                _cite("own_products", source, line_no)
        for repo in _OWN_PRODUCT_GIT_REPO_RE.findall(text):
            # This pattern reads a real clone URL, so it needs no shape rule —
            # measured 100% precise on the corpus (vllm-gaudi, fgpu_ansible,
            # harvest-intel, nixl, sglang). Only the noise guard applies.
            rk = repo.lower().strip(".-")
            if rk and len(rk) >= 3 and not _is_noise_token(rk):
                own_prods[rk] += 1
                _cite("own_products", source, line_no)

        for pat, label in _PHILOSOPHY_PATTERNS:
            if pat.search(text):
                philosophy_hits[label] += 1
                _cite("philosophy", source, line_no)

    # ----- Reduce to single-best values + confidence ------------------------

    if email_counts:
        # Rank emails by identity corroboration, frequency only as the tiebreak.
        # Raw frequency put scraped research addresses (contact@containerstore.com
        # 4x, vendor pages the user pasted) ahead of the operator's real
        # address, which poisoned identity_tokens and every downstream
        # ranking (name/handle/github_user) with it. An email whose local
        # part or SLD shares a token with an explicit name candidate, a
        # handle candidate, or a github user candidate is the operator's;
        # a 10x boost makes corroboration dominate frequency.
        _pre_email_tokens: set[str] = set()
        for nm in explicit_name_counts:
            _pre_email_tokens.update(nm.lower().split())
        for nm in name_counts:
            # Free-text names corroborate emails ("Hi, this is Dana Lopez"),
            # but only via non-noise tokens: "Info Problems" from a scraped
            # page header must not corroborate "info@vendor.com" through
            # the generic word "info".
            _pre_email_tokens.update(
                tok for tok in nm.lower().split() if not _is_noise_token(tok)
            )
        _pre_email_tokens.update(handles)
        _pre_email_tokens.update(github_users)
        _pre_email_tokens.update(orgs)

        def _email_sort_key(em: str) -> tuple[int, int, str]:
            toks = _identity_tokens_from_email(em)
            corroborated = 1 if (toks & _pre_email_tokens) else 0
            return (-corroborated, -email_counts[em], em)

        # A git identity trailer ("identity: Name <email>") is a first-person
        # declaration and outranks any frequency-mined address: a dealership
        # contact pasted into 5 shopping messages (anthony@...) cannot beat
        # the operator's own git output.
        _declared = [em for em in email_counts if em in identity_email_counts]
        if _declared:
            primary_email = max(
                _declared, key=lambda em: (identity_email_counts[em], email_counts[em])
            )
            primary_count = email_counts[primary_email]
            _ranked_emails = [primary_email] + [
                em for em in sorted(email_counts, key=_email_sort_key) if em != primary_email
            ]
        else:
            _ranked_emails = sorted(email_counts, key=_email_sort_key)
            primary_email = _ranked_emails[0]
            primary_count = email_counts[primary_email]
        primary_count = email_counts[primary_email]
        profile.email_primary = primary_email
        profile.emails_alt = _ranked_emails[1:6]
        corroborated = bool(_identity_tokens_from_email(primary_email) & _pre_email_tokens)
        if primary_email in identity_email_counts:
            profile.confidence["email_primary"] = 1.0
        elif corroborated:
            profile.confidence["email_primary"] = min(1.0, 0.5 + 0.1 * primary_count)
        elif _pre_email_tokens:
            # Other identity evidence exists and disagrees with this
            # email (scraped vendor address outranking the operator's own).
            profile.confidence["email_primary"] = min(0.7, 0.35 + 0.05 * primary_count)
        else:
            # No identity evidence anywhere in the corpus: the email is
            # the only signal and frequency is all we have (old formula).
            profile.confidence["email_primary"] = min(1.0, 0.5 + 0.1 * primary_count)
        # Org from email domain, but only from the ranked (identity-
        # corroborated first) emails — the operator's org is their own
        # email's domain, not any address on a page they researched.
        for em in _ranked_emails[:1]:
            for domain in _ORG_FROM_EMAIL_RE.findall(em):
                parts = domain.lower().rstrip(".").split(".")
                token = parts[-2] if len(parts) >= 2 else parts[0]
                if (
                    token
                    and token not in _ORG_DOMAIN_STOPLIST
                    and token not in _RESERVED_EMAIL_DOMAINS
                    and len(token) >= 3
                ):
                    orgs[token] += 1
                    _cite("org", "email", 0)
    # Identity tokens corroborate a candidate against what we already know
    # for certain — the operator's own email. Frequency alone is not evidence
    # of identity: a corpus about Intel Gaudi mentions "Intel Gaudi" (438x)
    # more often than the operator's own name (341x), and cites upstream
    # github orgs far more than the operator's own account.
    identity_tokens = _identity_tokens_from_email(profile.email_primary)

    if explicit_name_counts:
        # An explicit declaration outranks free text, but "explicit" only means
        # the *pattern* was authoritative — `author = "..."` also matches inside
        # a code snippet the operator pasted, which is how `author="Intel..."`
        # from a quoted diff tied with the operator's real name at 1 hit each
        # and won on insertion order. Corroborate here too. When identity
        # tokens exist (an email is known) and NO candidate shares one, the
        # "declaration" is prose from a pasted snippet, not the operator —
        # fall through to the email local part instead of emitting it.
        best_name, n = _best_corroborated(explicit_name_counts, identity_tokens)
        corroborated = _shares_identity_token(best_name, identity_tokens)
        if identity_tokens and not corroborated:
            pass  # uncorroborated explicit name + known email -> email fallback
        else:
            profile.name = best_name
            profile.confidence["name"] = min(
                1.0 if corroborated else 0.7, (0.7 if corroborated else 0.5) + 0.1 * n
            )
    elif name_counts:
        # Filtered free-text wins over email-derived: real "First Last"
        # mentions are better signal than capitalizing an email local part.
        # Ranked by corroboration first so a product name cannot out-shout
        # the operator simply by being the subject of the work. When identity
        # tokens exist (an email is known) and no free-text name shares one,
        # the top names are corpus subject matter ("Las Vegas" 1687x in
        # shopping research), not the operator — use the email local part.
        best_name, n = _best_corroborated(name_counts, identity_tokens)
        corroborated = _shares_identity_token(best_name, identity_tokens)
        if identity_tokens and not corroborated:
            pass  # uncorroborated free-text name + known email -> email fallback
        else:
            profile.name = best_name
            profile.confidence["name"] = min(
                0.8 if corroborated else 0.6, (0.5 if corroborated else 0.4) + 0.05 * n
            )
    if (
        not profile.name
        and profile.email_primary
        and "@" in profile.email_primary
    ):
        # Last-resort: derive a candidate from the email local part.
        # ``dana@example.com`` → ``Dana``. Honest when the corpus has
        # no explicit git/author declaration, no person-name mentions, or
        # only uncorroborated ones (the top names were corpus subject
        # matter, not the operator).
        local = profile.email_primary.split("@", 1)[0]
        local_main = re.split(r"[._+\-]", local)[0]
        if local_main and local_main.isalpha() and len(local_main) >= 2:
            profile.name = local_main.capitalize()
            profile.confidence["name"] = 0.45
    if handles:
        # Reinforce candidates that corroborate the operator's own identity:
        # a handle matching the email local-part, the email SLD (second-level
        # domain label), or a name token gets a strong frequency boost so it
        # beats unrelated high-frequency tokens (e.g. a frequently-mentioned
        # project like ``opnsense`` can't outrank ``dana`` when the email is
        # ``dana@example.com``).
        # Built above from the email; fold in the resolved name now that it
        # is known, so "andrew" corroborates a handle as well as an address.
        if profile.name:
            for tok in profile.name.lower().split():
                if len(tok) >= 2:
                    identity_tokens.add(tok)
        # The operator's own email SLD is itself a handle candidate (the
        # old @mention regex harvested it from inside the address by
        # accident; make that deliberate). Seeded with the email's sighting
        # count so the identity boost can outweigh unrelated noise.
        if profile.email_primary and "@" in profile.email_primary:
            _sld = profile.email_primary.split("@", 1)[1].split(".")[0]
            if _sld and _sld not in _HANDLE_STOPLIST:
                handles[_sld] += email_counts.get(profile.email_primary, 0)
        # Apply a 10x frequency boost for identity-corroborating candidates.
        IDENTITY_BOOST = 10
        boosted: Counter[str] = Counter()
        for cand, cnt in handles.items():
            boosted[cand] = cnt * IDENTITY_BOOST if cand in identity_tokens else cnt
        best_handle, raw_count = boosted.most_common(1)[0]
        profile.handle = best_handle
        profile.confidence["handle"] = min(1.0, 0.5 + 0.1 * handles[best_handle])
    if orgs:
        profile.org, n = orgs.most_common(1)[0]
        profile.confidence["org"] = min(1.0, 0.5 + 0.1 * n)
    if github_users:
        # A transcript cites upstream repos far more than the operator's own
        # account (vllm-project 260x vs 88plug 39x here), so raw frequency
        # picks a stranger. Rank by identity corroboration first — email
        # tokens and the resolved name point at the real account — and keep
        # frequency only as the tiebreak. The handle/org are deliberately
        # NOT corroboration tokens: both are mined from the same github.com
        # URLs being ranked, so "handle=paperclipai" would corroborate
        # "github_user=paperclipai" against the operator's real account.
        gh_tokens = set(identity_tokens)
        if profile.name:
            for tok in profile.name.lower().split():
                gh_tokens.add(tok)
        for gh, _n in _ranked_by_corroboration(github_users, gh_tokens):
            if gh.lower() in _GITHUB_USER_STOPLIST:
                continue
            profile.github_user = gh
            corroborated = gh.lower() in gh_tokens
            profile.confidence["github_user"] = min(
                1.0 if corroborated else 0.5, (0.6 if corroborated else 0.3) + 0.05 * _n
            )
            break
    if gitlab_hosts:
        profile.gitlab_host, n = gitlab_hosts.most_common(1)[0]
        profile.confidence["gitlab_host"] = min(1.0, 0.5 + 0.1 * n)
    if timezones:
        # Only accept a timezone that matches the anchored IANA pattern or is
        # a valid abbreviation-mapped zone. The counter may have accumulated
        # values from abbreviation mapping (e.g. "UTC", "America/New_York")
        # that are safe; anything else that slipped through is rejected so we
        # leave timezone empty rather than returning garbage.
        _tz_iana_check = re.compile(
            r"^(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia"
            r"|Europe|Indian|Pacific|US|Etc|GMT)/[A-Za-z_]+(?:/[A-Za-z_]+)?$"
        )
        _valid_abbrev_zones = set(_TZ_ABBREV.values())
        for tz_cand, n in timezones.most_common():
            if tz_cand in _valid_abbrev_zones or _tz_iana_check.match(tz_cand):
                profile.timezone = tz_cand
                profile.confidence["timezone"] = min(1.0, 0.5 + 0.1 * n)
                break
        # If nothing valid found, timezone stays empty (better than garbage).
    if billing:
        profile.billing_rail, n = billing.most_common(1)[0]
        profile.confidence["billing_rail"] = min(1.0, 0.5 + 0.1 * n)
    if uplinks:
        profile.home_uplinks = [uplink_display.get(u, u) for u, _ in uplinks.most_common()]
        profile.confidence["home_uplinks"] = min(1.0, 0.4 + 0.1 * sum(uplinks.values()))
    if banned:
        profile.banned_providers = [b for b, _ in banned.most_common()]
        profile.confidence["banned_providers"] = min(1.0, 0.5 + 0.1 * sum(banned.values()))
    if own_prods:
        profile.own_products = [p for p, _ in own_prods.most_common()]
        profile.confidence["own_products"] = min(1.0, 0.4 + 0.05 * sum(own_prods.values()))
    if philosophy_hits:
        profile.philosophy = [p for p, _ in philosophy_hits.most_common()]
        # Confidence per slogan is proportional to its hit count, max 1.0.
        profile.confidence["philosophy"] = min(1.0, 0.4 + 0.05 * sum(philosophy_hits.values()))

    # Machines: best-effort enrichment with the collected IPs. We don't try
    # to perfectly map each IP to a host — sessions usually mention them
    # adjacently, but doing that reliably requires sentence-level windowing
    # we deliberately avoid in this pass. We surface what we have and let
    # downstream callers refine.
    # Shape filter runs here, not per-line: admitting a bare name depends on
    # whether the corpus holds a host-shaped sibling.
    machine_hits = _filter_hostnames(machine_hits)
    if machine_hits:
        for host, slot in machine_hits.items():
            profile.machines[host] = {
                "role": slot.get("role", ""),
                "ip": "",
                "tailscale": "",
                "hits": slot["hits"],
            }
        # Attach the first tailscale / LAN IP globally so the dict isn't empty.
        if tailscale_ips:
            first_host = next(iter(profile.machines))
            profile.machines[first_host]["tailscale"] = tailscale_ips[0]
        if lan_ips:
            first_host = next(iter(profile.machines))
            profile.machines[first_host]["ip"] = lan_ips[0]
        profile.confidence["machines"] = min(
            1.0, 0.4 + 0.05 * sum(s["hits"] for s in machine_hits.values())
        )

    # default_cloud_provider is not inferred from static defaults — it is
    # derived from standing_decisions at query time so it reflects whoever
    # the operator actually is (not a compile-time assumption).

    # Fold in static hints (low confidence).
    for key, (val, conf) in _DEFAULT_HINTS.items():
        if not getattr(profile, key, ""):
            setattr(profile, key, val)
            profile.confidence.setdefault(key, conf)

    profile.sources = sources
    return profile


def extract_operator_profile(jsonl_paths: Iterable[Path]) -> OperatorProfile:
    """Mine every passed JSONL file for operator identity signals.

    Returns a fully populated :class:`OperatorProfile` (fields that had no
    signal are left at their dataclass defaults). Per-field confidence is
    set based on how strong the evidence was; ``sources`` accumulates
    ``"path:line"`` citations capped at a small number per field to keep
    the persisted JSON sane.
    """
    return _extract_from_text_stream(_iter_text_from_paths(jsonl_paths))


def extract_operator_profile_from_records(records: Iterable[Any]) -> OperatorProfile:
    """Mine an in-memory record stream for operator identity signals.

    Accepts both :class:`lib.schema.Record` instances (as yielded by
    :func:`lib.sources.collect.iter_all_source_records`) and raw Claude Code
    JSONL dicts.  Either way, :func:`_iter_text_from_records` handles the
    shape normalization.

    Use this for cold-rebuild / consolidation passes that source records from
    multiple CLI adapters rather than file paths.
    """
    return _extract_from_text_stream(_iter_text_from_records(records))


# ---------------------------------------------------------------------------
# Incremental update (Stop-hook hot path)
# ---------------------------------------------------------------------------


# Fields that are "scalar identity" — supersede semantics (one value wins).
_SCALAR_FIELDS: tuple[str, ...] = (
    "name",
    "handle",
    "org",
    "email_primary",
    "github_user",
    "gitlab_host",
    "timezone",
    "billing_rail",
    "scm_policy",
    "default_cloud_provider",
)

# Fields that are unordered lists — append-with-dedupe semantics.
_LIST_FIELDS: tuple[str, ...] = (
    "emails_alt",
    "home_uplinks",
    "banned_providers",
    "philosophy",
    "own_products",
)


def _merge_lists(existing: list[Any] | None, new: list[Any]) -> list[Any]:
    """Union-merge two lists preserving existing order, appending novel items."""
    base = list(existing or [])
    seen = {str(x).lower() for x in base}
    for item in new:
        if str(item).lower() not in seen:
            base.append(item)
            seen.add(str(item).lower())
    return base


def _merge_scalar(
    key: str,
    existing_val: Any,
    existing_conf: float,
    candidate_val: Any,
    candidate_conf: float,
    candidate_evidence: int,
    tentative: dict[str, list[dict[str, Any]]],
) -> tuple[Any, float, bool]:
    """Apply append-supersede rules for one scalar field.

    Returns ``(value, confidence, superseded)``. Rules (per R2 spec):
      - If the candidate equals the existing value → reassertion bump.
      - If the existing is empty → take the candidate.
      - If contradicts → supersede only when ``candidate_evidence >= 2``
        OR ``candidate_conf > existing_conf``; otherwise stash the
        candidate in ``tentative[key]`` and keep the existing value.
    """
    if candidate_val in ("", None, [], {}):
        return existing_val, existing_conf, False

    if not existing_val:
        return candidate_val, candidate_conf, False

    if str(existing_val).strip().lower() == str(candidate_val).strip().lower():
        # Reassertion — small confidence bump, no value change.
        new_conf = min(1.0, float(existing_conf) + 0.05)
        return existing_val, new_conf, False

    # Contradiction: needs corroboration to overwrite.
    if candidate_evidence >= 2 or candidate_conf > existing_conf:
        return candidate_val, candidate_conf, True

    # Weak conflict — stash as tentative.
    tentative.setdefault(key, []).append(
        {
            "value": candidate_val,
            "confidence": candidate_conf,
            "evidence_count": candidate_evidence,
        }
    )
    return existing_val, existing_conf, False


def extract_incremental(
    records: Iterable[Any],
    existing_profile: OperatorProfile | None = None,
) -> OperatorProfile:
    """Mine *only the new* records and fold them into ``existing_profile``.

    Idempotent: running this twice with the same records yields the same
    merged profile (reassertion-bump saturates at confidence=1.0, list
    unions are set-semantic).

    Per R2 research, append-supersede applies:

    * Scalar identity fields (``name``, ``email_primary``, ...) are only
      overwritten when the new evidence has either ``>=2`` corroborations
      in this batch, or strictly higher confidence than the stored value.
      Weak contradictions are routed to a ``tentative_facts`` bucket
      (stored as ``_tentative.<key>`` JSON in :mod:`index.operator`).
    * List fields (``philosophy``, ``banned_providers``, ...) are union-
      merged with case-insensitive dedupe.
    """
    base = existing_profile or OperatorProfile()
    candidate = _extract_from_text_stream(_iter_text_from_records(records))

    # Snapshot evidence counts per scalar field from the candidate's sources
    # (number of citations ~= number of distinct evidence sites).
    def _evidence(key: str) -> int:
        return len(candidate.sources.get(key, []))

    tentative: dict[str, list[dict[str, Any]]] = {}
    merged = OperatorProfile()
    # Start from the existing values, then layer the candidate.
    for key in base.to_field_dict():
        setattr(merged, key, getattr(base, key))
    merged.confidence = dict(base.confidence)
    merged.sources = {k: list(v) for k, v in base.sources.items()}

    # Scalars
    for key in _SCALAR_FIELDS:
        cand_val = getattr(candidate, key, "")
        if not cand_val:
            continue
        existing_val = getattr(base, key, "")
        existing_conf = base.confidence.get(key, 0.0) if existing_val else 0.0
        cand_conf = candidate.confidence.get(key, 0.5)
        cand_evidence = _evidence(key)
        new_val, new_conf, _ = _merge_scalar(
            key,
            existing_val,
            existing_conf,
            cand_val,
            cand_conf,
            cand_evidence,
            tentative,
        )
        setattr(merged, key, new_val)
        if new_val:
            merged.confidence[key] = new_conf
        # Append new citations regardless.
        if candidate.sources.get(key):
            bucket = merged.sources.setdefault(key, [])
            for cite in candidate.sources[key]:
                if cite not in bucket and len(bucket) < 10:
                    bucket.append(cite)

    # Lists
    for key in _LIST_FIELDS:
        cand_list = list(getattr(candidate, key, []) or [])
        if not cand_list:
            continue
        existing_list = list(getattr(base, key, []) or [])
        merged_list = _merge_lists(existing_list, cand_list)
        setattr(merged, key, merged_list)
        if merged_list:
            existing_conf = base.confidence.get(key, 0.4)
            cand_conf = candidate.confidence.get(key, 0.5)
            merged.confidence[key] = min(1.0, max(existing_conf, cand_conf) + 0.02)
        if candidate.sources.get(key):
            bucket = merged.sources.setdefault(key, [])
            for cite in candidate.sources[key]:
                if cite not in bucket and len(bucket) < 10:
                    bucket.append(cite)

    # Machines dict — merge per-host with hit-counter accumulation.
    if candidate.machines:
        base_machines = dict(merged.machines or {})
        for host, slot in candidate.machines.items():
            prior = base_machines.get(host, {})
            base_machines[host] = {
                "role": prior.get("role") or slot.get("role", ""),
                "ip": prior.get("ip") or slot.get("ip", ""),
                "tailscale": prior.get("tailscale") or slot.get("tailscale", ""),
                "hits": int(prior.get("hits", 0)) + int(slot.get("hits", 0)),
            }
        merged.machines = base_machines
        merged.confidence["machines"] = min(
            1.0,
            base.confidence.get("machines", 0.4)
            + 0.02 * sum(s.get("hits", 0) for s in candidate.machines.values()),
        )

    # Stash tentative facts under sources["_tentative"] so persist can route
    # them to the storage-layer tentative bucket without a schema change.
    if tentative:
        merged.sources["_tentative"] = [
            f"{k}={json.dumps(v, ensure_ascii=False, sort_keys=True)}" for k, v in tentative.items()
        ]

    return merged


def persist_incremental_profile(conn, profile: OperatorProfile) -> int:
    """Persist ``profile`` plus any ``_tentative`` candidates.

    Tentative candidates land under the reserved ``_tentative.<field>``
    key in ``operator_profile`` so we don't need a new table. Promotion
    to a real value is done by the next ``extract_incremental`` run that
    sees corroborating evidence.
    """
    from index.operator import upsert_profile_field

    written = persist_profile(conn, profile)

    from index.operator import get_profile_field

    tent_cites = profile.sources.get("_tentative", [])
    for cite in tent_cites:
        if "=" not in cite:
            continue
        key, raw = cite.split("=", 1)
        try:
            decoded = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
        # `decoded` is the list-of-candidate-dicts encoded by
        # extract_incremental. Merge it onto whatever's already stored
        # for this tentative slot.
        if not isinstance(decoded, list):
            decoded = [decoded]
        tkey = f"_tentative.{key}"
        prior = get_profile_field(conn, tkey)
        prior_list = prior[0] if (prior and isinstance(prior[0], list)) else []
        merged_list = list(prior_list) + list(decoded)
        top_conf = max(
            (float(d.get("confidence", 0.5)) for d in merged_list if isinstance(d, dict)),
            default=0.5,
        )
        upsert_profile_field(
            conn,
            key=tkey,
            value=merged_list,
            confidence=top_conf,
            sources=[],
        )
        written += 1
    return written


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def persist_profile(conn, profile: OperatorProfile) -> int:
    """Write ``profile`` into the ``operator_profile`` table.

    Returns the number of fields written. Empty / default fields are
    skipped — we don't want to overwrite a previously-mined high-confidence
    value with an empty string from a barren run.
    """
    # Local import avoids a circular dep when ``index.operator`` itself
    # imports from this module (it currently does not, but be defensive).
    from index.operator import upsert_profile_field

    written = 0
    field_values = profile.to_field_dict()
    for key, value in field_values.items():
        # Treat empty string / empty list / empty dict as "no signal" — keep
        # whatever was previously stored.
        if value == "" or value == [] or value == {}:
            continue
        confidence = profile.confidence.get(key, 0.5)
        sources = profile.sources.get(key, [])
        upsert_profile_field(
            conn,
            key=key,
            value=value,
            confidence=confidence,
            sources=sources,
        )
        written += 1
    return written
