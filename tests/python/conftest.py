"""Suite-wide test defaults.

C2: the /v1/models context-window auto-detect probe fires a GET (2-3s timeout
when no endpoint is up) on the pure-default config, thrashing the suite. Disable
it by default here so tests don't probe the network. Individual tests that WANT
to exercise the probe/enabled path override with ``monkeypatch.setenv`` (which
restores this default afterwards). ``setdefault`` means an explicit environment
value from the operator still wins.
"""
from __future__ import annotations

import os
import pytest
import tempfile

os.environ.setdefault("AIFORGE_AUTODETECT_CTX", "0")

# HERMETIC MODEL ENDPOINT. An unstubbed model call must fail fast against a
# port nothing listens on, never reach whatever the box happens to run on the
# default 127.0.0.1:1234 (an SSH tunnel to a live LM Studio on the CI/test
# host: the call then hangs or answers "No models loaded"). ASSIGNED, not
# setdefault: an operator's exported endpoint must not leak into tests either.
# Tests that exercise endpoint resolution set their own values via monkeypatch.
_DEAD_ENDPOINT = "http://127.0.0.1:9/v1"
os.environ["AIFORGE_LM_BASE_URL"] = _DEAD_ENDPOINT
os.environ["AIFORGE_OPENAI_COMPAT_BASE_URL"] = _DEAD_ENDPOINT

# The OKR scope classifier (md_store.classify_scope, wired into capture) makes
# one learner-role LLM call per captured fact. Off by default in the suite so
# captures don't attempt the network (fast, deterministic fallback = honour the
# caller's repo/topic hint); tests that exercise the LLM path set it to "1".
# Production leaves it unset → classify_scope's own default "1" → LLM on.
os.environ.setdefault("AIFORGE_OKR_SCOPE_LLM", "0")

# The operator's calls-per-minute ceiling (llm_max_rpm) is a real throttle: a
# suite that drives the transport more than the ceiling allows would sit in the
# limiter's queue for the rest of the run. Off in tests; the ceiling's own tests
# set it explicitly.
#
# NOT SUFFICIENT ON ITS OWN — see the _reset_llm_ceiling fixture below. A
# server-imposed HOLD applies even at rpm=0, lives in module state, and outlives
# the test that armed it by up to 60 real seconds.
os.environ.setdefault("AIFORGE_LLM_MAX_RPM", "0")
# The suite tests the full flow (each step's own tests); lean mode is tested
# on its own (test_chat_lean.py).
os.environ.setdefault("AIFORGE_CHAT_LEAN", "0")

# Production waits FOREVER for a model that is down (llm/model_wait,
# AIFORGE_LLM_WAIT_MAX_S=0). The suite points the model at a dead port on
# purpose so an unstubbed call fails fast — with the unbounded wait those tests
# would hang. A bound shorter than the first probe gap means "do not wait";
# the wait's own tests set it explicitly.
os.environ.setdefault("AIFORGE_LLM_WAIT_MAX_S", "0.01")
# A chat step that keeps failing now retries (smaller prompt, capped backoff)
# until the user presses Stop. Tests of the old stop-and-report path keep it.
os.environ.setdefault("AIFORGE_CHAT_PERSIST_S", "-1")
# The "say what you will change" step costs a scripted model one extra reply;
# the tests of that step turn it on themselves.
os.environ.setdefault("AIFORGE_CHAT_SAY_PLAN", "0")
# The suite has no model server, which reads as one slot: keep the background
# condense summary on so its own tests exercise it (test_compact_behind).
os.environ.setdefault("AIFORGE_COMPACT_SUMMARY_ONE_SLOT", "1")
# The "is the request done?" check at the end of a turn is one more model
# call a scripted model has no reply for; the tests of it turn it on.
os.environ.setdefault("AIFORGE_CHAT_DONE_CHECK", "0")
# The task list a model writes at turn start and revises on a mid-run message
# is one more call a scripted model has no reply for; the tests of it turn it on.
os.environ.setdefault("AIFORGE_CHAT_LLM_PLAN", "0")
# Recipes, targets and the scope net are harness features that add prompt
# blocks and board items; the tests of each turn its switch on.
os.environ.setdefault("AIFORGE_CHAT_RECIPES", "0")
os.environ.setdefault("AIFORGE_CHAT_TARGETS", "0")
os.environ.setdefault("AIFORGE_CHAT_SCOPE_NET", "0")
# A background command that finishes starts a chat turn by itself; the tests
# of that turn it on.
os.environ.setdefault("AIFORGE_CHAT_WAKE_ON_JOB", "0")
# Stuck guards now change approach and carry on; the tests of the old
# pause-and-ask path keep it.
os.environ.setdefault("AIFORGE_CHAT_PAUSE_ON_STUCK", "1")
# A stalled Doer loop is re-planned with a different approach before partial
# work ships; the older gate tests expect ship-the-partial at the first stall.
os.environ.setdefault("AIFORGE_PLATEAU_REPLANS", "0")
# A pipeline model stage that keeps failing is retried until the run is
# cancelled; the older tests of the give-up path keep it.
os.environ.setdefault("AIFORGE_PIPELINE_PERSIST_S", "-1")
# Background (learner/memory) calls wait for an active chat run; tests never do.
os.environ.setdefault("AIFORGE_BACKGROUND_YIELD_S", "0")
# ...and the same when a test clears every AIFORGE_* variable.
from aiforge_core.llm import model_wait as _model_wait  # noqa: E402

_model_wait._DEFAULT_MAX_S = 0.01


@pytest.fixture(autouse=True)
def _model_wait_not_shut_down():
    """An app's shutdown hook ends every model wait for the rest of the
    PROCESS; a TestClient that ran the lifespan must not leak that into the
    tests after it."""
    _model_wait._reset_for_tests()
    yield
# Same reason: background sends yield to interactive ones for 45s by
# default, so a test that sends as chat and then as compaction would sit
# out the window. The gate's own tests switch it back on.
os.environ.setdefault("AIFORGE_BACKGROUND_YIELD_S", "0")

# Recall map→summarize (recall_summary.summarize_hits) makes one learner-role
# LLM call when a query returns many hits. Off by default in the suite so recall
# paths don't attempt the network (callers fall back to the raw ranked list);
# tests that exercise the fold set it to "1". Production leaves it unset → on.
os.environ.setdefault("AIFORGE_UMEM_SUMMARIZE", "0")
# The condense summary is a model call of its own (on by default since the
# one-context change); tests that count the agent's calls must not see it.
# A test about the summary turns it on.
os.environ.setdefault("AIFORGE_COMPACT_LLM", "0")

# Memory ISOLATION. Without this the suite reads and WRITES the operator's real
# ~/.aiforge: local runs left 101 fixture files in ~/.aiforge/memory (t1, t2,
# fresh-fact, five dated copies of one learning) and the eval runs minted junk
# topic briefs (hi-shout, isprime-function) in production memory, which then
# surfaced in recall.
#
# Only AIFORGE_CONFIG_DIR is redirected — memory_dir() derives
# ``<config>/memory`` from it, so pointing the root moves the md store, the OKF
# node tree and the SQLite db together. Setting AIFORGE_MEMORY_MD_DIR here
# instead would PIN the md store to one shared path and defeat the per-test
# fixtures that isolate by setting AIFORGE_CONFIG_DIR alone.
#
# A fresh dir per pytest process (not a fixed name) so two concurrent runs — and
# two successive ones — can't see each other's leftovers.
#
# Assigned, NOT setdefault: `run.sh` exports AIFORGE_CONFIG_DIR=~/.aiforge, so
# any shell that had sourced it ran the whole suite against the operator's LIVE
# config — reading their real rules/memory (host-dependent results) and writing
# fixtures into it. The isolation has to be unconditional to be isolation.
# AIFORGE_TEST_CONFIG_DIR overrides it for the rare case that wants a fixed path.
os.environ["AIFORGE_CONFIG_DIR"] = (
    os.environ.get("AIFORGE_TEST_CONFIG_DIR")
    or tempfile.mkdtemp(prefix="aiforge-test-"))


# The suite is UNATTENDED by definition — no chat session, no approver — and
# the egress policy refuses outward writes in that state (see
# aiforge_core/net/egress.py). Almost every integration test drives a write
# verb to a fake server, so without this the policy would mask what those tests
# actually check. Declared once, here, rather than sprinkled through thirty
# files: tests/python/net/test_egress_policy.py clears it explicitly and is the
# one place the attendance rule itself is pinned.
os.environ.setdefault("AIFORGE_UNATTENDED_WRITES", "1")

# The egress allowlist DEFAULTS TO DENY and is seeded from the integrations the
# operator configured — a test box has none, so every fetch test would be
# refused before reaching the behaviour it is actually checking. Allow the
# RFC-2606 reserved domains (example.com/.org/.net and the .example TLD), which
# exist precisely for documentation and tests and can never resolve to anything
# real, plus x.io/ex.com which some older fixtures still use.
#
# Deliberately NOT a wildcard: a test that wants to prove the allowlist REFUSES
# something has to be able to name a host that is off it, and
# tests/python/config/test_egress_hosts.py + test_egress_policy.py override this
# to test the list itself.
os.environ.setdefault(
    "AIFORGE_EGRESS_ALLOW_HOSTS",
    "example.com,example.org,example.net,example,test,invalid,"
    "x.io,ex.com,x.example")


@pytest.fixture(autouse=True)
def _no_active_chat_session():
    """``chat_cancel.set_active`` stores the run's session in a ContextVar.
    Production runs each turn on its own thread, so the value dies with it;
    a test that drives a chat turn on pytest's main thread leaves it set for
    every later test. ``watch_until`` then sees a "live session" and goes to
    the background instead of running inline (test_handoff_persist ->
    test_watch_and_schedule)."""
    from aiforge_core.runtime import chat_cancel as _cc
    _cc.set_active(None)
    yield
    _cc.set_active(None)


@pytest.fixture(autouse=True)
def _no_stale_egress_derivation():
    """The derived allowlist is memoized for a few seconds in production (it
    touches ~20 files and runs on every outbound decision). A test that sets
    CONFLUENCE_BASE_URL and immediately calls the tool would otherwise be judged
    against the PREVIOUS test's configuration — a whole-suite source of
    "passes alone, fails in a run"."""
    from aiforge_core.config import egress_hosts as _eh
    _eh._invalidate()
    yield
    _eh._invalidate()


@pytest.fixture(autouse=True)
def _reset_llm_ceiling():
    """Drop the rate ceiling's process-global state between tests.

    `AIFORGE_LLM_MAX_RPM=0` above turns off our own throttle but NOT a hold
    armed by a simulated server rejection: those apply at rpm=0 by design and
    persist in module state on the monotonic clock. Any test that drives a
    rate-limit body through the transport would otherwise add up to 60 seconds
    of real blocking to every later test in the run — a suite that hangs, with
    the cause several files away from the symptom.
    """
    from aiforge_core.llm import endpoint_breaker as _breaker
    from aiforge_core.llm import interactive_gate as _gate
    from aiforge_core.llm import rate_limiter as _rl
    _rl.reset_global()
    _breaker.reset()
    _gate.reset()
    yield
    _rl.reset_global()
    # Same hazard as the ceiling: a test that fails a connect on purpose would
    # otherwise mark that host down for the next thirty seconds of the run.
    _breaker.reset()
    # A test that sends as chat would otherwise make every later background
    # send wait out the interactive window.
    _gate.reset()
