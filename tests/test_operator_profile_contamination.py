"""Regression tests: the operator profile must be built from the operator.

Identity is a claim only the operator can make about themselves, but the
extractor read every record — assistant replies, tool results, pasted diffs,
command output. On a real 3M-message corpus that produced:

    name         "The Monitor"   <- an assistant sentence about the Monitor tool
    handle       "torch"         <- a package name in command output
    github_user  "habanaai"      <- an upstream org quoted from a URL

Filtering to operator turns is necessary but not sufficient: ranking by raw
frequency still picks whatever the corpus is *about*. A transcript on Intel
Gaudi says "Intel Gaudi" 438x against the operator's own name 341x, and cites
`github.com/vllm-project` 260x against the operator's account 39x. Candidates
are therefore ranked by corroboration against the one thing already known for
certain — the operator's email — with frequency as the tiebreak only.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extractors.operator_profile import (  # noqa: E402
    _extract_from_text_stream,
    _host_is_english_compound,
    _identity_tokens_from_email,
    _is_noise_token,
    _looks_like_product_name,
    _shares_identity_token,
    extract_operator_profile_from_records,
)


def _stream(*texts: str):
    for i, t in enumerate(texts):
        yield t, "<test>", i, "user"


# ---------------------------------------------------------------------------
# Identity corroboration
# ---------------------------------------------------------------------------


def test_assistant_text_cannot_set_the_name() -> None:
    """End-to-end on the exact shape that produced name='The Monitor'."""
    profile = extract_operator_profile_from_records(
        [
            {"type": "assistant", "text": "I'll wait on the Monitor for readiness."},
            {"type": "assistant", "text": "Now I wait for the Monitor readiness event."},
            {"type": "user", "content_kind": "string", "text": "my email is dana@example.com"},
        ]
    )
    assert profile.name != "The Monitor"
    assert profile.name == "Dana", "should fall back to the email local part"


def test_identity_tokens_from_email() -> None:
    assert _identity_tokens_from_email("andrew@88plug.com") == {"andrew", "88plug"}
    assert _identity_tokens_from_email("dana.m@example.co.uk") == {
        "dana.m",
        "dana",
        "m",
        "co",
    }
    assert _identity_tokens_from_email(None) == set()
    assert _identity_tokens_from_email("not-an-email") == set()


def test_shares_identity_token_matches_any_word() -> None:
    toks = {"andrew", "88plug"}
    assert _shares_identity_token("Andrew Mello", toks) is True
    assert _shares_identity_token("88plug", toks) is True
    assert _shares_identity_token("Intel Gaudi", toks) is False
    assert _shares_identity_token("", toks) is False


def test_corroborated_name_beats_a_more_frequent_product_name() -> None:
    """ "Intel Gaudi" 3x vs "Andrew Mello" 1x — the email breaks the tie."""
    texts = ["reach me at andrew@88plug.com"]
    texts += ["Intel Gaudi throughput is the target"] * 3
    texts += ["Andrew Mello owns this repo"]
    profile = _extract_from_text_stream(_stream(*texts))
    assert profile.name == "Andrew Mello"


def test_quoted_code_cannot_outrank_the_real_author() -> None:
    """`author = "..."` also matches inside a pasted diff, tying at 1 hit."""
    profile = _extract_from_text_stream(
        _stream(
            "contact andrew@88plug.com",
            'the newer Intel-realigned tree has author="Intel" in it',
            'our setup.py says author = "Andrew Mello"',
        )
    )
    assert profile.name == "Andrew Mello"


def test_github_user_prefers_the_operators_own_account() -> None:
    """Upstream repos are cited far more often than the operator's own."""
    texts = ["mail: andrew@88plug.com"]
    texts += ["see github.com/vllm-project/vllm for the kernel"] * 5
    texts += ["pushed to github.com/88plug/total-recall"]
    profile = _extract_from_text_stream(_stream(*texts))
    assert profile.github_user == "88plug"


def test_frequency_still_decides_without_corroboration() -> None:
    """No email to corroborate against -> fall back to raw frequency."""
    texts = ["see github.com/vllm-project/vllm"] * 3 + ["see github.com/someone/x"]
    profile = _extract_from_text_stream(_stream(*texts))
    assert profile.github_user == "vllm-project"


# ---------------------------------------------------------------------------
# Noise filtering
# ---------------------------------------------------------------------------


def test_is_noise_token() -> None:
    for junk in ("a", "the", "this", "that", "on", "word", "generic", "bash", "361", ""):
        assert _is_noise_token(junk) is True, junk
    for real in ("gaudi", "harvest-intel", "postgres", "88plug"):
        assert _is_noise_token(real) is False, real


def test_banned_providers_drops_common_words() -> None:
    profile = _extract_from_text_stream(
        _stream(
            "never use the word again",
            "never use runpod again",
        )
    )
    assert "runpod" in profile.banned_providers
    for junk in ("the", "word", "a", "this"):
        assert junk not in profile.banned_providers


def test_home_uplinks_collapse_case_variants() -> None:
    """ "wave" and "Wave" ranked as two separate uplinks."""
    profile = _extract_from_text_stream(
        _stream("my home internet is Wave", "the wave uplink is flaky")
    )
    uplinks = profile.home_uplinks
    assert len(uplinks) == len({u.lower() for u in uplinks})


# ---------------------------------------------------------------------------
# Hostname shape rules
# ---------------------------------------------------------------------------


def test_english_prose_in_host_position_is_rejected() -> None:
    """`ssh connections` / `deploying to production` were recorded as machines.

    The old rule admitted any bare word >= 8 chars that a hand-written list
    did not happen to contain, so open-ended English always leaked through.
    """
    profile = _extract_from_text_stream(
        _stream(
            "ssh connections were dropping all morning",
            "deploying to production later today",
            "hostname: reachability is the open question",
            "check the credentials and infrastructure",
        )
    )
    assert profile.machines == {}


def test_host_shaped_tokens_are_kept() -> None:
    profile = _extract_from_text_stream(
        _stream(
            "ssh gaudi-1 and check the fans",
            "deploying to edge-01 now",
            "hostname: gw.example.com",
            "ssh host01 for the logs",
        )
    )
    assert set(profile.machines) == {"gaudi-1", "edge-01", "gw.example.com", "host01"}


def test_bare_name_kept_when_corpus_has_a_shaped_sibling() -> None:
    """`yuzu` is a real host; the old rule dropped it for being short.

    It is admitted because the same corpus contains `yuzu01`, so the family
    is evidenced rather than guessed.
    """
    profile = _extract_from_text_stream(
        _stream("ssh yuzu for the model dir", "ssh yuzu01 to compare")
    )
    assert "yuzu" in profile.machines
    assert "yuzu01" in profile.machines


def test_bare_name_dropped_without_a_shaped_sibling() -> None:
    profile = _extract_from_text_stream(_stream(*(["ssh operator to fix it"] * 3)))
    assert "operator" not in profile.machines


def test_hyphenated_english_phrases_are_not_hosts() -> None:
    """`read-only`, `key-based` and `off-subnet` have hostname punctuation."""
    profile = _extract_from_text_stream(
        _stream(
            "deploying to read-only mode",
            "ssh key-based auth is on",
            "hostname: off-subnet traffic",
        )
    )
    assert profile.machines == {}


def test_host_english_compound_helper() -> None:
    assert _host_is_english_compound("read-only") is True
    assert _host_is_english_compound("key-based") is True
    assert _host_is_english_compound("gaudi-1") is False, "has a digit"
    assert _host_is_english_compound("harvest-edge-01") is False
    assert _host_is_english_compound("yuzu") is False, "no hyphen"


# ---------------------------------------------------------------------------
# Product-name shape rules
# ---------------------------------------------------------------------------


def test_modifiers_are_not_product_names() -> None:
    for junk in ("own", "new", "existing", "current", "entire", "local", "active"):
        assert _looks_like_product_name(junk) is False, junk


def test_participles_are_not_product_names() -> None:
    """ "our edited compose project" named the edit, not the product."""
    for junk in ("edited", "reconstructed", "converted", "generated"):
        assert _looks_like_product_name(junk) is False, junk


def test_real_product_names_survive() -> None:
    for real in ("harvest-intel", "fgpu_ansible", "nixl", "sglang", "total-recall"):
        assert _looks_like_product_name(real) is True, real


def test_own_products_drops_the_captured_modifier() -> None:
    profile = _extract_from_text_stream(
        _stream(
            "our new project is shaping up",
            "my existing tool needs work",
            "our harvest-intel project ships today",
        )
    )
    assert "harvest-intel" in profile.own_products
    for junk in ("new", "existing"):
        assert junk not in profile.own_products


# ---------------------------------------------------------------------------
# v3 rules — regression tests from the live 669-row index (2026-12-08)
# Every test below reproduces a field that shipped wrong in a real profile.
# ---------------------------------------------------------------------------


def test_banned_providers_operator_voice_only() -> None:
    """Live: banned_providers was ['milk','th','during','cors'].

    milk came from an assistant Jura-coffee research table, cors from an
    assistant xAI-API doc, and 'bash' 72x from the harness system
    preamble. Only the operator's own words are a ban.
    """
    # (text, source, line_no, role) — assistant / system / user.
    stream = [
        # Assistant product research — not the operator's voice.
        ("The Jura ENA Micro 90 has a separate milk frother. Never use milk drinks.",
         "<t>", 0, "assistant"),
        # Harness/system preamble — not the operator's voice.
        ("Use specialized tools instead of bash commands when possible.",
         "<t>", 1, "system"),
        # Subagent-summary echo (goose) — not the operator's voice.
        ("Subagent completed: never use th 2 shuffle.", "<t>", 2, "assistant"),
        # Skill instructions the operator pasted (grok/user) — real voice,
        # but 'during' is a function word.
        ("continuity-protocol: How to silently use the amnesia handoff during a restart.",
         "<t>", 3, "user"),
        # The operator's actual preferences — survive.
        ("Never use spray fluids to start the engine.", "<t>", 4, "user"),
        ("Never use or recommend cors for the API docs.", "<t>", 5, "user"),
    ]
    profile = _extract_from_text_stream(iter(stream))
    assert "spray" in profile.banned_providers
    assert "cors" in profile.banned_providers  # user voice, real word
    for junk in ("milk", "th", "during", "bash"):
        assert junk not in profile.banned_providers, junk


def test_banned_providers_function_words_are_noise() -> None:
    """Live: 'th' and 'during' were stored as banned providers."""
    profile = _extract_from_text_stream(
        _stream(
            "never use th again",
            "never recommend during a resume",
        )
    )
    assert profile.banned_providers == []


def test_reserved_email_domains_rejected() -> None:
    """Live: emails_alt contained four@/three@/dotta@/research@/avery@/
    engineering@example.test — paperclip test fixtures echoed in transcripts."""
    profile = _extract_from_text_stream(
        _stream(
            "contact four@example.test and three@example.test",
            "avery@example.test engineering@example.test dotta@example.test",
            "reach me at andrew@88plug.com",
        )
    )
    assert profile.email_primary == "andrew@88plug.com"
    assert profile.emails_alt == []
    assert all("example.test" not in e for e in profile.emails_alt)


def test_version_coordinate_local_part_rejected() -> None:
    """Live: emails_alt contained agentclientprotocol__claude-agent-acp@0.73.0.patch."""
    profile = _extract_from_text_stream(
        _stream("pin agentclientprotocol__claude-agent-acp@0.73.0.patch is stale")
    )
    assert profile.email_primary == ""
    assert profile.emails_alt == []


def test_email_primary_ranked_by_identity_corroboration() -> None:
    """Live: email_primary was contain@containerstore.com (4x, assistant
    shopping research) over the operator's real address (3x). An email
    sharing a token with a name/handle/github candidate outranks frequency."""
    profile = _extract_from_text_stream(
        _stream(
            # Research addresses the user pasted — 4x, the old winner.
            "The Container Store: contact contain@containerstore.com for stock",
            "The Container Store: contact contain@containerstore.com for stock",
            "contact contain@containerstore.com",
            "contain@containerstore.com",
            # The operator's address 3x, corroborated by their git remote
            # (git@github.com:andrew/) and their repo (github.com/88plug/).
            "git remote get-url origin -> git@github.com:andrew/plus.git",
            "pushed to github.com/88plug/total-recall",
            "see github.com/88plug/total-recall for details",
            "reach me at andrew@88plug.com",
            "email andrew@88plug.com again",
            "and andrew@88plug.com is best",
        )
    )
    assert profile.email_primary == "andrew@88plug.com"
    assert "contain@containerstore.com" in profile.emails_alt  # kept, ranked below


def test_org_placeholder_values_rejected() -> None:
    """Live: org was 'example' (org: example in pasted test docs)."""
    profile = _extract_from_text_stream(
        _stream("org: example\norganization: test\norg: demo sample")
    )
    assert profile.org == ""


def test_name_product_plan_suffix_rejected() -> None:
    """Live: name was 'Cruise Plan' — a paperclip product feature, not a person."""
    profile = _extract_from_text_stream(
        _stream("The Cruise Plan tier posts receipts\nandrew@88plug.com")
    )
    assert profile.name != "Cruise Plan"
    # Falls back to the email local part: Andrew.
    assert profile.name == "Andrew"


def test_hostname_digit_start_rejected() -> None:
    """Live: machines contained '512-bit' (a WPA key size from router research)."""
    profile = _extract_from_text_stream(
        _stream(
            "the WPA2 512-bit RSA key pair is shared",
            "ssh gaudi-1 for the logs",
        )
    )
    assert "512-bit" not in profile.machines
    assert "gaudi-1" in profile.machines


# ---------------------------------------------------------------------------
# v3 rules, round 2 — regressions found by re-mining the live 669-row index
# with the v3 rules (each shipped wrong in a real profile before the fix).
# ---------------------------------------------------------------------------


def test_name_rejects_subscription_info_prose_pair() -> None:
    """Live: name was 'Subscription Info' (a section heading frequency-won
    the free-text pair counter). Product-noun suffixes cover Info and
    Subscription; with a known email, an uncorroborated name falls back to
    the email local part instead of emitting prose."""
    profile = _extract_from_text_stream(
        _stream(
            "Subscription Info: your plan renews monthly",  # section heading, not a person
            "Complete Vehicle: the loan is approved",
            "reach me at andrew@88plug.com",
            "pushed to github.com/88plug/total-recall",
        )
    )
    assert profile.name == "Andrew"  # email local part, not prose
    assert profile.name != "Subscription Info"


def test_org_field_rejects_sentences_and_versions() -> None:
    """Live: org was 'without an X-Org-Id header, the first one the user
    joined. No' (devin instructions pasted 107x) and '6.15' (a version)."""
    profile = _extract_from_text_stream(
        _stream(
            "all devin tools act in one organization: without an X-Org-Id "
            "header, the first one the user joined. Not found usually means "
            "another of their orgs.",
            "org: 6.15 was the previous release",
            "org: Nova Labs",
        )
    )
    assert profile.org == "Nova Labs"


def test_github_user_no_circular_corroboration_via_handle() -> None:
    """Live: github_user was 'paperclipai' — the handle (mined from the
    same github.com/paperclipai URLs being ranked) corroborated itself via
    gh_tokens and beat the operator's real account '88plug' (117x)."""
    profile = _extract_from_text_stream(
        _stream(
            # The operator's own account, cited often but less than paperclip.
            *(f"see github.com/88plug/total-recall commit {i}" for i in range(3)),
            # Upstream org the corpus is ABOUT (not the operator's account).
            *(f"deploy from github.com/paperclipai/spec {i}" for i in range(5)),
            # The operator's identity email.
            "my email is andrew@88plug.com",
        )
    )
    assert profile.email_primary == "andrew@88plug.com"
    assert profile.github_user == "88plug"
    assert profile.github_user != "paperclipai"


def test_handle_from_email_sld_is_deliberate() -> None:
    """The operator's own email SLD is a handle candidate (the old code got
    this by accident via @mention-inside-email). petra@tessaract.dev +
    github.com/petranx + noisylib noise: tessaract/petranx must win."""
    profile = _extract_from_text_stream(
        _stream(
            *(f"look at github.com/noisylib — github.com/noisylib is great {i}" for i in range(6)),
            "im petra, email petra@tessaract.dev. see github.com/petranx.",
            "confirmed petra@tessaract.dev, github.com/petranx",
        )
    )
    handle = (profile.handle or profile.github_user or "").lower()
    assert handle in ("petranx", "tessaract")
    assert handle != "noisylib"


def test_version_coordinate_emails_rejected() -> None:
    """Live: emails_alt contained brace-expansion@5.0.9.patch (a branch@version coordinate)."""
    profile = _extract_from_text_stream(
        _stream(
            "pin brace-expansion@5.0.9.patch is stale, "
            "agentclientprotocol__claude-agent-acp@0.73.0.patch too",
            "reach me at andrew@88plug.com",
        )
    )
    assert profile.email_primary == "andrew@88plug.com"
    assert profile.emails_alt == []
    assert profile.emails_alt != ["brace-expansion@5.0.9.patch"]


def test_git_identity_trailer_declares_name_and_email() -> None:
    """Live: 'identity: Andrew Mello <andrew@88plug.com>' (git commit output,
    3x) lost the email ranking to a dealership contact pasted into 5 shopping
    messages (anthony@rogerbenaim.com). A declared identity outranks frequency."""
    profile = _extract_from_text_stream(
        _stream(
            *(
                f"Contact anthony@rogerbenaim.com for the {i} Series intake"
                for i in ("E46", "E90", "F80")
            ),
            "David Arquette and Anthony Anderson street dance (see spot)",
            "identity: Andrew Mello <andrew@88plug.com>",
            "identity: Andrew Mello <andrew@88plug.com>",
        )
    )
    assert profile.email_primary == "andrew@88plug.com"
    assert profile.name == "Andrew Mello"
    assert profile.emails_alt == ["anthony@rogerbenaim.com"]


def test_free_text_name_cannot_corroborate_vendor_email() -> None:
    """Live: the free-text pair 'Info Problems' (scraped BMW page header, 1687x
    class) corroborated info@global-logistic-group.com through the generic
    token 'info', which then corroborated the name back. Non-noise free-name
    tokens only — and an explicit git identity outranks both."""
    profile = _extract_from_text_stream(
        _stream(
            "Log in Sign up Info Problems Community Search",
            *(f"contact info@global-logistic-group.com quote {i}" for i in range(9)),
            "identity: Andrew Mello <andrew@88plug.com>",
        )
    )
    assert profile.email_primary == "andrew@88plug.com"
    assert profile.name == "Andrew Mello"
    assert profile.org != "global-logistic-group"
