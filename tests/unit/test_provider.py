"""Calling an agent, without calling one (task `P4-15`, §11.3, §11.9, §11.11).

Nothing here reaches a provider. What is tested is everything around the call,
which is where the failures that matter live: a key read from the wrong place,
a reservation that is never released, a chain that stops at the first failure,
a placeholder model string reaching a vendor.

The estimate and the settlement are the pair worth reading together. A cap
checked after the call is not a cap, so the worst case is reserved first — and
without the settlement that follows, a run would exhaust its allowance on
answers it never gave.
"""

from __future__ import annotations

import pathlib

import pytest
import yaml

from meridian_core.models import Agent
from meridian_core.provider import (
    _SHAPES,
    CHARS_PER_TOKEN,
    DEFAULT_MAX_TOKENS,
    RELAY_DIR_ENV,
    Completion,
    NotConfigured,
    ProviderError,
    _api_key,
    _call_relay,
    _estimate,
    relay_key,
)
from meridian_core.routing import TASK_TYPES

REGISTRY = pathlib.Path(__file__).resolve().parents[2] / "config/agents.yaml"


def agent(**kwargs) -> Agent:
    defaults = {
        "agent_id": "a",
        "provider": "anthropic",
        "model": "claude-opus-5",
        "enabled": True,
        "quality_tier": 4,
    }
    return Agent(**{**defaults, **kwargs})


# --------------------------------------------------------------------------
# The key is a name, never a value (§11.11)
# --------------------------------------------------------------------------


def test_the_key_is_read_from_the_variable_the_row_names(monkeypatch) -> None:
    monkeypatch.setenv("ZZ_TEST_KEY", "sk-secret")

    assert _api_key(agent(api_key_env_var="ZZ_TEST_KEY")) == "sk-secret"


def test_a_row_naming_no_variable_needs_no_key() -> None:
    """How a local endpoint is configured — distinct from naming a variable
    that is unset, which is a deployment that has not finished."""
    assert _api_key(agent(api_key_env_var=None)) is None
    assert _api_key(agent(api_key_env_var="   ")) is None


def test_a_named_variable_that_is_unset_refuses_and_says_which(monkeypatch) -> None:
    monkeypatch.delenv("ZZ_MISSING_KEY", raising=False)

    with pytest.raises(NotConfigured, match="ZZ_MISSING_KEY"):
        _api_key(agent(api_key_env_var="ZZ_MISSING_KEY"))


def test_an_empty_variable_is_treated_as_unset(monkeypatch) -> None:
    # A `.env` line with nothing after the `=` is the commonest way a key goes
    # missing, and it reads as set to `os.environ`.
    monkeypatch.setenv("ZZ_BLANK_KEY", "   ")

    with pytest.raises(NotConfigured):
        _api_key(agent(api_key_env_var="ZZ_BLANK_KEY"))


def test_no_key_is_ever_logged_or_carried_on_the_result() -> None:
    # A `Completion` travels into log lines and run summaries. It carries what
    # a derived write has to record and nothing else.
    fields = set(Completion.__dataclass_fields__)

    assert fields == {"text", "agent_id", "model", "input_tokens", "output_tokens"}


# --------------------------------------------------------------------------
# The reservation
# --------------------------------------------------------------------------


def test_the_estimate_covers_the_prompt_and_the_whole_answer() -> None:
    """The worst case, because the real figure is only knowable afterwards.

    An under-estimate is the dangerous direction: it lets a call start that the
    cap should have refused, and the cap stops meaning anything.
    """
    prompt = "x" * 3000

    estimate = _estimate(prompt, None, 1000)

    assert estimate >= len(prompt) // CHARS_PER_TOKEN + 1000


def test_the_estimate_counts_the_system_prompt_too() -> None:
    # A framed batch (`P4-06`) puts most of its bulk in the system half; an
    # estimate that ignored it would under-reserve by most of the call.
    assert _estimate("x" * 300, "y" * 3000, 10) > _estimate("x" * 300, None, 10)


def test_the_estimate_is_never_zero() -> None:
    # A zero reservation is refused by `reserve_tokens`, which would turn an
    # empty prompt into a budget error rather than an empty answer.
    assert _estimate("", None, 1) >= 1


def test_the_default_answer_size_is_generous() -> None:
    # An answer truncated at the limit costs everything it spent and returns
    # something unusable; the reservation is settled back down moments later.
    assert DEFAULT_MAX_TOKENS >= 8000


# --------------------------------------------------------------------------
# Drift against the registry
# --------------------------------------------------------------------------


def test_every_provider_in_the_registry_can_be_called() -> None:
    """A row naming a provider nothing implements is an agent that is chosen
    and then skipped — visible only as a run that found nobody to ask."""
    rows = yaml.safe_load(REGISTRY.read_text())["agents"]
    named = {row["provider"] for row in rows}

    assert named <= set(_SHAPES), f"no call shape for: {sorted(named - set(_SHAPES))}"


def test_the_hosted_rows_name_a_model_rather_than_a_placeholder() -> None:
    """A placeholder reaches the vendor and comes back as a bad request hours
    into a run. `_SHAPES` never sees it — the chain skips the row — but the
    registry should not be shipping one either."""
    rows = yaml.safe_load(REGISTRY.read_text())["agents"]

    for row in rows:
        if row["provider"] == "anthropic":
            assert not str(row["model"]).startswith("<"), row["agent_id"]


def test_every_hosted_row_names_the_variable_holding_its_key() -> None:
    """§11.11. Without it the SDK falls back to its own default variable, so
    the deployment works by coincidence wherever that happens to be set."""
    rows = yaml.safe_load(REGISTRY.read_text())["agents"]

    for row in rows:
        if row["provider"] == "anthropic":
            assert row.get("api_key_env_var"), row["agent_id"]


def test_the_seed_carries_the_key_variable_into_the_database() -> None:
    # A column the YAML sets and the seed drops is a value that exists in the
    # file and nowhere that matters.
    source = (REGISTRY.parent.parent / "scripts/seed.py").read_text()

    assert "api_key_env_var=row.get(" in source


def test_a_task_type_maps_to_a_real_task() -> None:
    # `complete` is called with a task type; an unknown one raises from
    # `resolve_chain` rather than reaching a provider.
    assert "relation_extraction" in TASK_TYPES


# --------------------------------------------------------------------------
# The relay: an attended model, through files (`P4-18`)
# --------------------------------------------------------------------------


def relay_agent() -> Agent:
    return agent(agent_id="session", provider="relay", model="claude-opus-5-5")


async def ask(prompt: str = "extract from these passages", system: str | None = "be precise"):
    return await _call_relay(
        relay_agent(), prompt=prompt, system=system, max_tokens=100, timeout_s=1.0
    )


async def test_an_unanswered_prompt_is_left_for_somebody_and_the_call_fails(
    monkeypatch, tmp_path
) -> None:
    """Fails as an unreachable provider does, so the run defers (§13.4) rather
    than proceeding as if an empty answer had come back."""
    monkeypatch.setenv(RELAY_DIR_ENV, str(tmp_path))

    with pytest.raises(ProviderError, match="waiting for"):
        await ask()

    (left,) = tmp_path.glob("*.prompt.json")
    body = __import__("json").loads(left.read_text())
    assert body["prompt"] == "extract from these passages"
    assert body["system"] == "be precise"
    assert body["model"] == "claude-opus-5-5"
    assert left.name == f"{relay_key('extract from these passages', 'be precise')}.prompt.json"


async def test_asking_again_does_not_leave_a_second_copy(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(RELAY_DIR_ENV, str(tmp_path))
    for _ in range(3):
        with pytest.raises(ProviderError):
            await ask()
    assert len(list(tmp_path.glob("*.prompt.json"))) == 1


async def test_the_answer_to_the_same_question_is_found_on_the_next_ask(
    monkeypatch, tmp_path
) -> None:
    """How a deferred batch resumes: the mark has not moved, `pull` chooses the
    same passages, the prompt is the same bytes, so the key is the same."""
    monkeypatch.setenv(RELAY_DIR_ENV, str(tmp_path))
    with pytest.raises(ProviderError):
        await ask()
    key = relay_key("extract from these passages", "be precise")
    (tmp_path / f"{key}.answer.txt").write_text('{"edges": []}', encoding="utf-8")

    text, used_in, used_out = await ask()

    assert text == '{"edges": []}'
    # Charged, not free: a relay run must show on §11.9's comparison.
    assert used_in > 0 and used_out > 0


async def test_an_answer_to_a_different_question_is_not_used(monkeypatch, tmp_path) -> None:
    """The failure this design has to rule out: an answer about one batch
    applied to another, citing passages by numbers that now mean different
    text."""
    monkeypatch.setenv(RELAY_DIR_ENV, str(tmp_path))
    other = relay_key("a different batch", "be precise")
    (tmp_path / f"{other}.answer.txt").write_text("stale", encoding="utf-8")

    with pytest.raises(ProviderError):
        await ask()


async def test_an_empty_answer_file_is_still_waiting(monkeypatch, tmp_path) -> None:
    """A file created and not yet written — an editor's first save, a copy in
    progress — must not be read as the model answering nothing."""
    monkeypatch.setenv(RELAY_DIR_ENV, str(tmp_path))
    key = relay_key("extract from these passages", "be precise")
    (tmp_path / f"{key}.answer.txt").write_text("  \n", encoding="utf-8")

    with pytest.raises(ProviderError, match="waiting for"):
        await ask()


def test_the_key_covers_the_system_prompt_as_well() -> None:
    """Two questions that differ only in their instructions are two questions."""
    assert relay_key("same", "extract") != relay_key("same", "tag")
    assert relay_key("same", None) == relay_key("same", "")


async def test_a_relay_with_nowhere_to_leave_prompts_is_a_configuration_error(
    monkeypatch,
) -> None:
    monkeypatch.delenv(RELAY_DIR_ENV, raising=False)
    with pytest.raises(NotConfigured, match=RELAY_DIR_ENV):
        await ask()


def test_the_relay_row_ships_disabled() -> None:
    """Enabled with nobody answering, it defers every run. Turning it on is a
    decision somebody makes while they are watching the directory."""
    rows = yaml.safe_load(REGISTRY.read_text())["agents"]
    (relay,) = [row for row in rows if row["provider"] == "relay"]
    assert relay["enabled"] is False
    assert not relay.get("api_key_env_var")


def test_the_same_passages_under_a_fresh_fence_are_the_same_question() -> None:
    """Found by the end-to-end test: every framing draws a new random
    delimiter, so a digest of the raw prompt never matched the resumed batch
    and every relay run deferred for ever."""
    from meridian_core.framing import new_delimiter

    first, second = new_delimiter(), new_delimiter()
    assert first != second
    template = "begins after {d}\n{d}\n[1] a passage\n/{d}"

    assert relay_key(template.format(d=first), None) == relay_key(template.format(d=second), None)
    assert relay_key(template.format(d=first), None) != relay_key(
        template.format(d=first).replace("a passage", "another passage"), None
    ), "only the fence is ignored; the passages still count"


# --------------------------------------------------------------------------
# Effort is set explicitly, and the seeded models are current (`B-134`, ADR 0004)
# --------------------------------------------------------------------------


def test_effort_defaults_to_high(monkeypatch) -> None:
    from meridian_core.provider import DEFAULT_EFFORT, EFFORT_ENV, effort

    monkeypatch.delenv(EFFORT_ENV, raising=False)
    assert effort() == DEFAULT_EFFORT == "high"


@pytest.mark.parametrize("value", ["low", "MEDIUM", " xhigh ", "max"])
def test_effort_can_be_set_from_the_environment(monkeypatch, value) -> None:
    from meridian_core.provider import EFFORT_ENV, effort

    monkeypatch.setenv(EFFORT_ENV, value)
    assert effort() == value.strip().lower()


@pytest.mark.parametrize("value", ["extreme", "0", "budget_tokens"])
def test_an_effort_the_api_would_reject_is_refused_before_any_call(monkeypatch, value) -> None:
    from meridian_core.provider import EFFORT_ENV, effort

    monkeypatch.setenv(EFFORT_ENV, value)
    with pytest.raises(NotConfigured, match=EFFORT_ENV):
        effort()


class _FakeStream:
    def __init__(self, sent: dict) -> None:
        self._sent = sent

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def get_final_message(self):
        import types

        return types.SimpleNamespace(
            stop_reason="end_turn",
            content=[types.SimpleNamespace(type="text", text="ok")],
            usage=types.SimpleNamespace(input_tokens=3, output_tokens=2),
        )


def _fake_anthropic(monkeypatch) -> dict:
    import sys
    import types

    sent: dict = {}

    class AsyncAnthropic:
        def __init__(self, **kwargs) -> None:
            self.messages = types.SimpleNamespace(stream=self._stream)

        def _stream(self, **kwargs):
            sent.update(kwargs)
            return _FakeStream(sent)

        async def close(self) -> None:
            return None

    monkeypatch.setitem(
        sys.modules, "anthropic", types.SimpleNamespace(AsyncAnthropic=AsyncAnthropic)
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    return sent


async def test_the_request_carries_adaptive_thinking_and_the_configured_effort(
    monkeypatch,
) -> None:
    from meridian_core.provider import EFFORT_ENV, _call_anthropic

    sent = _fake_anthropic(monkeypatch)
    monkeypatch.setenv(EFFORT_ENV, "max")

    text, _, _ = await _call_anthropic(
        agent(api_key_env_var="ANTHROPIC_API_KEY"),
        prompt="p",
        system=None,
        max_tokens=10,
        timeout_s=1,
    )

    assert text == "ok"
    assert sent["thinking"] == {"type": "adaptive"}
    assert sent["output_config"] == {"effort": "max"}
    assert "budget_tokens" not in str(sent), "rejected by every current model"


def test_the_migration_and_the_seed_name_the_same_models() -> None:
    """A fresh install (the seed) and an upgraded one (the migration) must end up alike."""
    import importlib.util

    path = next(
        pathlib.Path(__file__)
        .resolve()
        .parents[2]
        .glob("migrations/versions/*_hosted_rows_use_the_current_models.py")
    )
    spec = importlib.util.spec_from_file_location("b134", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    seeded = {
        row["agent_id"]: row["model"] for row in yaml.safe_load(REGISTRY.read_text())["agents"]
    }

    for agent_id, (_, current) in module.MODELS.items():
        assert seeded[agent_id] == current


# --------------------------------------------------------------------------
# A relay waiting is said as a wait (`B-198`)
# --------------------------------------------------------------------------


async def test_a_relay_without_an_answer_raises_a_wait_not_a_failure(monkeypatch, tmp_path) -> None:
    from meridian_core.provider import RelayPending

    monkeypatch.setenv(RELAY_DIR_ENV, str(tmp_path))
    with pytest.raises(RelayPending):
        await _call_relay(
            agent(agent_id="session", provider="relay", model="m"),
            prompt="p",
            system=None,
            max_tokens=10,
            timeout_s=1,
        )


def test_the_run_says_it_is_waiting_only_when_every_reason_was_a_wait() -> None:
    """The run log read "every agent … refused" for a relay holding a prompt, which reads as
    a failure. Said as a wait only when nothing else went wrong."""
    from meridian_core.provider import _refusal

    waiting = _refusal("relation_extraction", ["session: waiting for k.answer.txt"], 1)
    assert waiting.startswith("waiting for the relay to answer (relation_extraction)")
    assert "refused" not in waiting

    mixed = _refusal("relation_extraction", ["session: waiting", "local: connection refused"], 1)
    assert mixed.startswith("every agent for 'relation_extraction' refused")
    assert _refusal("chat", [], 0).startswith("every agent")


# --------------------------------------------------------------------------
# A local model on a machine that is not always on (`B-224`, §11.7)
# --------------------------------------------------------------------------


@pytest.fixture
def lan(monkeypatch):
    """Route every httpx client the provider opens through a handler; returns its log."""
    import httpx

    class Log(list):
        """The requests made, and ``state["handler"]`` to answer them."""

    seen = Log()
    state: dict = {"handler": lambda r: httpx.Response(200, json={"status": "ok"})}
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.extensions["timeout"]))
        return state["handler"](request)

    class Routed(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Routed)
    seen.state = state
    return seen


def local(**kwargs) -> Agent:
    defaults = {
        "agent_id": "local",
        "provider": "openai_compatible",
        "model": "qwen",
        "endpoint": "http://gpu.test:8080/v1",
        "health_url": "http://gpu.test:8080/health",
        "availability": "opportunistic",
    }
    return agent(**{**defaults, **kwargs})


def chat_answer(request):
    import httpx

    if request.url.path == "/health":
        return httpx.Response(200, json={"status": "ok"})
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": "an answer"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        },
    )


async def test_a_model_that_is_up_is_asked(lan) -> None:
    from meridian_core.provider import not_up

    assert await not_up(local()) is None
    assert [path for path, _ in lan] == ["/health"]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (lambda r: __import__("httpx").Response(503, json={"status": "loading model"}), "503"),
        (
            lambda r: (_ for _ in ()).throw(__import__("httpx").ConnectTimeout("x", request=r)),
            "ConnectTimeout",
        ),
        (
            lambda r: (_ for _ in ()).throw(__import__("httpx").ConnectError("x", request=r)),
            "ConnectError",
        ),
    ],
    ids=["still loading", "switched off", "refused"],
)
async def test_a_model_that_is_down_or_loading_is_skipped_and_says_why(lan, answer, reason) -> None:
    """§11.7: "down / loading → skip", rather than a request left to time out."""
    from meridian_core.provider import not_up

    lan.state["handler"] = answer
    refusal = await not_up(local())
    assert refusal is not None and refusal.startswith("local:") and reason in refusal


async def test_a_model_found_down_is_not_probed_again_for_a_while(lan) -> None:
    import httpx

    from meridian_core.provider import not_up

    lan.state["handler"] = lambda r: httpx.Response(503)
    assert await not_up(local())
    assert "not asked again" in (await not_up(local()) or "")
    assert len(lan) == 1, "a remembered outage was probed again"


async def test_the_memory_expires_and_a_recovered_model_is_asked(lan, monkeypatch) -> None:
    import httpx

    from meridian_core import provider

    now = [1000.0]
    monkeypatch.setattr(provider.time, "monotonic", lambda: now[0])
    lan.state["handler"] = lambda r: httpx.Response(503)
    assert await provider.not_up(local())
    now[0] += provider.DEFAULT_DOWN_FOR_S + 1
    lan.state["handler"] = chat_answer
    assert await provider.not_up(local()) is None
    assert len(lan) == 2


async def test_the_window_is_read_from_the_environment(lan, monkeypatch) -> None:
    import httpx

    from meridian_core.provider import not_up

    monkeypatch.setenv("MERIDIAN_AGENT_DOWN_FOR_S", "0")
    lan.state["handler"] = lambda r: httpx.Response(503)
    await not_up(local())
    await not_up(local())
    assert len(lan) == 2, "a zero window still remembered the outage"


@pytest.mark.parametrize(
    "row",
    [
        # A hosted API is assumed up; its failure is the call's.
        lambda: local(availability="always"),
        lambda: agent(health_url="http://gpu.test/health", availability="opportunistic"),
        # No probe configured, or one naming a variable nobody set.
        lambda: local(health_url=None),
        lambda: local(health_url="${ZZ_UNSET_HEALTH_URL}"),
    ],
    ids=["always", "not openai-compatible", "no health url", "unset variable"],
)
async def test_rows_without_a_probe_are_not_probed(lan, row) -> None:
    from meridian_core.provider import not_up

    assert await not_up(row()) is None
    assert lan == []


async def test_the_call_waits_briefly_to_connect_and_long_for_the_answer(lan) -> None:
    """With one timeout a switched-off machine held a synthesis call for ten minutes."""
    from meridian_core.provider import CONNECT_TIMEOUT_S, _call_openai_compatible

    lan.state["handler"] = chat_answer
    text, *_ = await _call_openai_compatible(
        local(), prompt="p", system=None, max_tokens=10, timeout_s=600.0
    )
    assert text == "an answer"
    _, limits = lan[-1]
    assert limits["connect"] == CONNECT_TIMEOUT_S
    assert limits["read"] == 600.0


@pytest.mark.parametrize(
    ("message", "says"),
    [
        ({"content": "", "reasoning_content": "We need to…"}, "reasoning used the whole"),
        ({"content": None, "reasoning_content": "thinking"}, "reasoning used the whole"),
        ({"content": "  \n "}, "no answer"),
        ({"content": ""}, "finish_reason length"),
    ],
    ids=["reasoned to the limit", "null content", "whitespace", "empty"],
)
async def test_an_empty_answer_is_a_failure_not_an_answer(lan, message, says) -> None:
    """`B-283`, found live: a reasoning model given 4,000 tokens spent them all thinking, and
    the empty content was stored as a finished draft."""
    import httpx

    from meridian_core.provider import _call_openai_compatible, not_up

    lan.state["handler"] = lambda r: httpx.Response(
        200,
        json={
            "choices": [{"message": message, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 10},
        },
    )
    with pytest.raises(ProviderError, match=says):
        await _call_openai_compatible(
            local(health_url=None), prompt="p", system=None, max_tokens=10, timeout_s=60.0
        )
    assert await not_up(local(health_url=None)) is None, "an empty answer is not a machine away"


async def test_a_call_that_cannot_connect_marks_the_model_down(lan) -> None:
    import httpx

    from meridian_core.provider import _call_openai_compatible, not_up

    lan.state["handler"] = lambda r: (_ for _ in ()).throw(httpx.ConnectError("x", request=r))
    with pytest.raises(ProviderError, match="ConnectError"):
        await _call_openai_compatible(
            local(health_url=None), prompt="p", system=None, max_tokens=10, timeout_s=600.0
        )
    assert "not asked again" in (await not_up(local(health_url=None)) or "")


async def test_a_call_that_fails_after_connecting_does_not_mark_it_down(lan) -> None:
    """A 500 or a slow answer is a machine that is on; skipping it would hide the fault."""
    import httpx

    from meridian_core.provider import _call_openai_compatible, not_up

    lan.state["handler"] = lambda r: httpx.Response(500)
    with pytest.raises(ProviderError):
        await _call_openai_compatible(
            local(health_url=None), prompt="p", system=None, max_tokens=10, timeout_s=600.0
        )
    assert await not_up(local(health_url=None)) is None


@pytest.mark.parametrize("status", [503, 429])
async def test_a_model_loading_on_request_is_away_for_as_long_as_it_says(lan, status) -> None:
    """ADR 0023: a server that loads on request answers 503 with Retry-After. That is the
    model away until then, so the run defers and returns, not a failed agent."""
    import time

    import httpx

    from meridian_core import provider
    from meridian_core.provider import _call_openai_compatible, not_up

    lan.state["handler"] = lambda r: httpx.Response(status, headers={"Retry-After": "240"})
    with pytest.raises(ProviderError, match="loading or busy"):
        await _call_openai_compatible(
            local(health_url=None), prompt="p", system=None, max_tokens=10, timeout_s=600.0
        )
    reason = await not_up(local(health_url=None)) or ""
    assert "not asked again" in reason
    left = provider._down_until["local"] - time.monotonic()
    assert 200 < left <= 240, "the server's own wait was not the one taken"


# --------------------------------------------------------------------------
# Reasoning asked off for structured tasks (`B-259`)
# --------------------------------------------------------------------------


@pytest.fixture
def bodies(lan):
    """The JSON bodies the chat endpoint was sent."""
    import json

    sent: list[dict] = []

    def answer(request):
        if request.url.path.endswith("/chat/completions"):
            sent.append(json.loads(request.content))
        return chat_answer(request)

    lan.state["handler"] = answer
    return sent


@pytest.mark.parametrize(
    "task", sorted(__import__("meridian_core.provider").provider.STRUCTURED_TASKS)
)
def test_an_agent_set_off_answers_every_structured_task_without_reasoning(task) -> None:
    from meridian_core.provider import reasons

    assert reasons(local(thinking="off"), task) is False


@pytest.mark.parametrize("task", ["chat", "drafting", "gap_analysis", "analogical_expansion"])
def test_prose_tasks_keep_the_servers_reasoning_even_when_set_off(task) -> None:
    from meridian_core.provider import reasons

    assert reasons(local(thinking="off"), task) is True


def test_an_agent_left_to_the_server_is_never_asked_anything() -> None:
    from meridian_core.provider import reasons

    assert reasons(local(thinking="server"), "relation_extraction") is True
    assert reasons(local(), "relation_extraction") is True, "a row from before the column"


def test_every_structured_task_is_a_task_the_registry_knows() -> None:
    """Drift: a task renamed in routing would silently fall out of the set and reason again."""
    from meridian_core.provider import STRUCTURED_TASKS
    from meridian_core.routing import TASK_TYPES

    assert set(TASK_TYPES) >= STRUCTURED_TASKS


async def test_the_switch_reaches_the_server_only_when_asked(bodies) -> None:
    from meridian_core.provider import _call_openai_compatible

    kw = {"prompt": "p", "system": "s", "max_tokens": 10, "timeout_s": 5}
    await _call_openai_compatible(local(), reasoning=False, **kw)
    await _call_openai_compatible(local(), **kw)

    off, default = bodies
    assert off["chat_template_kwargs"] == {"enable_thinking": False}
    # A hosted OpenAI-compatible API refuses arguments it does not know: never sent unasked.
    assert "chat_template_kwargs" not in default
    assert {k: v for k, v in off.items() if k != "chat_template_kwargs"} == default


# --------------------------------------------------------------------------
# The answer's schema sent to a server that decodes to it (`B-247`)
# --------------------------------------------------------------------------

ANSWER = {"type": "array", "items": {"type": "object", "additionalProperties": False}}
CALL = {"prompt": "p", "system": "s", "max_tokens": 10, "timeout_s": 5}


def test_every_call_shape_takes_the_schema() -> None:
    """`complete` passes it to whichever shape routing chose; one that lacked the argument
    would fail the call with a TypeError instead of ignoring it."""
    import inspect

    for name, shape in _SHAPES.items():
        assert "schema" in inspect.signature(shape).parameters, name


def test_the_schema_goes_only_to_a_row_set_to_send_it() -> None:
    from meridian_core.provider import schema_for

    assert schema_for(local(structured="schema"), ANSWER) is ANSWER
    assert schema_for(local(structured="server"), ANSWER) is None
    assert schema_for(local(), ANSWER) is None, "a row from before the column"
    assert schema_for(local(structured="schema"), None) is None, "a task with no schema"


async def test_the_schema_reaches_the_server_as_response_format(bodies) -> None:
    from meridian_core.provider import _call_openai_compatible

    await _call_openai_compatible(local(), schema=ANSWER, **CALL)
    await _call_openai_compatible(local(), **CALL)

    held, plain = bodies
    assert held["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "answer", "schema": ANSWER, "strict": True},
    }
    # A hosted API refuses arguments it does not know: nothing extra goes out unasked.
    assert "response_format" not in plain
    assert {k: v for k, v in held.items() if k != "response_format"} == plain


@pytest.fixture
def refuses_schema(lan):
    """A server that answers 400 to any request carrying `response_format`."""
    import json

    import httpx

    sent: list[dict] = []

    def answer(request):
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content)
            sent.append(body)
            if "response_format" in body:
                return httpx.Response(400, json={"error": "unknown field response_format"})
        return chat_answer(request)

    lan.state["handler"] = answer
    return sent


@pytest.mark.parametrize("status", [400, 422])
async def test_a_server_refusing_the_schema_is_asked_again_without_it(
    lan, refuses_schema, status
) -> None:
    """The run does not fail over an argument the server does not take: the plain request
    answers, and the parse validates as it always has."""
    import json

    import httpx

    from meridian_core.provider import _call_openai_compatible

    def answer(request):
        body = json.loads(request.content)
        refuses_schema.append(body)
        if "response_format" in body:
            return httpx.Response(status, json={"error": "no"})
        return chat_answer(request)

    lan.state["handler"] = answer
    text, _, _ = await _call_openai_compatible(local(health_url=None), schema=ANSWER, **CALL)

    assert text == "an answer"
    assert ["response_format" in b for b in refuses_schema] == [True, False]


async def test_a_refusal_is_remembered_so_the_next_call_does_not_pay_for_it(
    refuses_schema,
) -> None:
    from meridian_core.provider import _call_openai_compatible, schema_for

    row = local(health_url=None, structured="schema")
    await _call_openai_compatible(row, schema=schema_for(row, ANSWER), **CALL)
    await _call_openai_compatible(row, schema=schema_for(row, ANSWER), **CALL)

    assert ["response_format" in b for b in refuses_schema] == [True, False, False]
    other = local(agent_id="other-local", structured="schema")
    assert schema_for(other, ANSWER) is ANSWER, "only the row whose server refused"


@pytest.mark.parametrize("status", [500, 502])
async def test_an_answer_that_failed_the_schema_is_asked_again_and_not_remembered(
    lan, status
) -> None:
    """Measured on an engine that checks the answer after writing it: a long batch came back
    502 "did not return valid JSON". Asked again without the schema, the parse salvages what
    it can; the next call still sends the schema, since the server does take it."""
    import json

    import httpx

    from meridian_core.provider import _call_openai_compatible, schema_for

    sent: list[bool] = []

    def answer(request):
        body = json.loads(request.content)
        sent.append("response_format" in body)
        if "response_format" in body:
            return httpx.Response(status, json={"error": {"code": "structured_output_failed"}})
        return chat_answer(request)

    lan.state["handler"] = answer
    row = local(health_url=None, structured="schema")
    text, _, _ = await _call_openai_compatible(row, schema=ANSWER, **CALL)

    assert (text, sent) == ("an answer", [True, False])
    assert schema_for(row, ANSWER) is ANSWER


async def test_a_request_refused_with_and_without_the_schema_still_fails(lan) -> None:
    """A 400 that is not about the schema (a prompt too long) fails as before, and the row
    keeps sending the schema: nothing showed the server cannot take it."""
    import httpx

    from meridian_core.provider import _call_openai_compatible, schema_for

    lan.state["handler"] = lambda r: httpx.Response(400, json={"error": "context too long"})
    row = local(health_url=None, structured="schema")

    with pytest.raises(ProviderError, match="HTTPStatusError"):
        await _call_openai_compatible(row, schema=ANSWER, **CALL)
    assert schema_for(row, ANSWER) is ANSWER
    assert len([p for p, _ in lan if p.endswith("/chat/completions")]) == 2


async def test_a_server_loading_the_model_is_not_asked_again_without_the_schema(lan) -> None:
    """503 is "wait", not "refused": retrying at once without the schema would only meet the
    same load."""
    import httpx

    from meridian_core.provider import _call_openai_compatible

    lan.state["handler"] = lambda r: httpx.Response(503, headers={"Retry-After": "30"})
    with pytest.raises(ProviderError, match="loading or busy"):
        await _call_openai_compatible(local(health_url=None), schema=ANSWER, **CALL)
    assert len([p for p, _ in lan if p.endswith("/chat/completions")]) == 1
