"""Calling the agent that routing chose (task `P4-15`, §11.3, §11.7, §11.9).

Needs `meridian-core[agent]`, which the worker image lacks, so the fast loop cannot call
a model (§2.1). Keys are read from the variable the registry row names; the worst case is
reserved before a call and settled after; the chain is walked, not retried. Providers:
`anthropic` (SDK), `openai_compatible`, and `relay` (files, `P4-18`). The answer is
returned as data. See docs/features/synthesis.md#calling-a-model.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import hashlib
import json
import os
import pathlib
import time
from collections.abc import Sequence
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from .budget import reserve_tokens, settle_tokens
from .framing import without_delimiters
from .httpwait import WAIT_STATUSES, retry_after_s
from .lanhosts import lan_url
from .logging import get_logger
from .models import Agent, Run
from .routing import NoAgentAvailable, chain_for

log = get_logger(__name__)

__all__ = [
    "Completion",
    "NotConfigured",
    "ProviderError",
    "ask",
    "complete",
    "has_probe",
    "not_up",
]

#: Rough characters per token, for the reservation made before a call. Pessimistic:
#: the excess is released by `settle_tokens`.
CHARS_PER_TOKEN: Final[int] = 3

#: What a call may produce unless the caller says otherwise. Generous, because
#: an answer truncated at the limit costs everything it spent and returns
#: something unusable — the reservation is settled back down anyway.
DEFAULT_MAX_TOKENS: Final[int] = 16_000

#: How long to wait on one agent. A frontier model reasoning over a batch is
#: minutes, not seconds; the chain is what handles an agent that never answers.
DEFAULT_TIMEOUT_S: Final[float] = 600.0

#: How long to wait for a local model's machine to accept a connection, apart from
#: the answer's timeout (`B-224`): a machine that is switched off behind a router
#: never refuses, and the call waited the whole ten minutes. See
#: docs/features/synthesis.md#a-local-model-on-a-machine-that-sleeps.
CONNECT_TIMEOUT_S: Final[float] = 3.0

#: How long a health probe may take, all in.
HEALTH_TIMEOUT_S: Final[float] = 5.0

#: How long a local model found down is skipped without asking again, by any call in
#: this process (`B-224`); ``MERIDIAN_AGENT_DOWN_FOR_S``.
DEFAULT_DOWN_FOR_S: Final[float] = 60.0

#: Until when each agent, by id, is taken to be down.
_down_until: dict[str, float] = {}

#: Statuses with which a server refuses a request it cannot take as written: an argument it
#: does not know, or a schema it cannot compile (`B-247`).
SCHEMA_REFUSED_STATUSES: Final[frozenset[int]] = frozenset({400, 422})

#: Statuses with which a server took the schema and failed this answer to it: one engine
#: checks the answer after writing it and returns 502 when it is not valid JSON. Asked again
#: without the schema, and not remembered: the next answer may keep to it (`B-247`).
SCHEMA_FAILED_STATUSES: Final[frozenset[int]] = frozenset({500, 502})

#: Agents whose server refused the answer schema and then answered without it, by id: asked
#: without it for the rest of the process rather than refused once a call (`B-247`).
_refuses_schema: set[str] = set()


def forget_agent_outages() -> None:
    """Clear every remembered agent outage and schema refusal; for tests."""
    _down_until.clear()
    _refuses_schema.clear()


def _down_for() -> float:
    raw = os.environ.get("MERIDIAN_AGENT_DOWN_FOR_S", "").strip()
    try:
        return max(float(raw), 0.0) if raw else DEFAULT_DOWN_FOR_S
    except ValueError:
        return DEFAULT_DOWN_FOR_S


def _mark_down(agent: Agent, window: float | None = None) -> None:
    window = _down_for() if window is None else window
    if window > 0:
        _down_until[agent.agent_id] = time.monotonic() + window


class ProviderError(RuntimeError):
    """One agent could not answer. The chain moves on."""


class RelayPending(ProviderError):
    """The relay has the prompt and no answer yet: the run waits, nothing went wrong (`B-198`)."""


class NotConfigured(ProviderError):
    """One agent is missing something the operator has to supply.

    Separate from a failure because the fix is different and so is the
    urgency: a key that was never set is a deployment that has not finished,
    not a provider having a bad afternoon.
    """


@dataclasses.dataclass(frozen=True)
class Completion:
    """What a model returned, and what it cost.

    The agent and the model are carried through because every derived write has
    to record them (§2.3, §11.12) — and a caller that had to remember which
    agent answered would eventually attribute an edge to the wrong one.
    """

    text: str
    agent_id: str
    model: str
    input_tokens: int
    output_tokens: int

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


def _api_key(agent: Agent) -> str | None:
    """The key, from the environment variable the row names (§11.11).

    `None` when the row names no variable at all, which is how a local endpoint
    that needs no key is configured — distinct from naming one that is unset,
    which is a misconfiguration and refuses.
    """
    name = (agent.api_key_env_var or "").strip()
    if not name:
        return None
    value = os.environ.get(name, "").strip()
    if not value:
        raise NotConfigured(
            f"{agent.agent_id} reads its key from {name}, which is unset. "
            "The registry stores the name of the variable, never the key (§11.11)."
        )
    return value


def _estimate(prompt: str, system: str | None, max_tokens: int) -> int:
    """The worst case, in tokens, for the reservation made before the call."""
    text = len(prompt) + len(system or "")
    return max(1, text // CHARS_PER_TOKEN) + max_tokens


#: Reasoning effort sent to Anthropic models (ADR 0004). Set explicitly rather than left to
#: the model's default, which differs between generations.
EFFORT_ENV: Final[str] = "MERIDIAN_MODEL_EFFORT"
EFFORTS: Final[tuple[str, ...]] = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT: Final[str] = "high"


def effort() -> str:
    """The configured reasoning effort; refuses a value the API would reject."""
    value = os.environ.get(EFFORT_ENV, "").strip().lower() or DEFAULT_EFFORT
    if value not in EFFORTS:
        raise NotConfigured(f"{EFFORT_ENV} must be one of {', '.join(EFFORTS)}, got {value!r}.")
    return value


async def _call_anthropic(
    agent: Agent,
    *,
    prompt: str,
    system: str | None,
    max_tokens: int,
    timeout_s: float,
    reasoning: bool = True,
    schema: dict[str, Any] | None = None,
) -> tuple[str, int, int]:
    try:
        from anthropic import AsyncAnthropic
    except ModuleNotFoundError as exc:  # pragma: no cover - depends on the extra
        raise NotConfigured(
            "the anthropic SDK is not installed. This image was built without "
            "`meridian-core[agent]`, which is how the fast loop is kept unable "
            "to call a model (§2.1)."
        ) from exc

    client = AsyncAnthropic(api_key=_api_key(agent), timeout=timeout_s)
    kwargs: dict[str, Any] = {
        "model": agent.model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
        "thinking": {"type": "adaptive"},
        # Explicit, because model defaults differ by generation (ADR 0004).
        "output_config": {"effort": effort()},
    }
    if system:
        kwargs["system"] = system

    try:
        # Streamed, and the final message taken from the helper. A long answer
        # over a non-streaming request hits the HTTP timeout and loses
        # everything it had already produced.
        async with client.messages.stream(**kwargs) as stream:
            message = await stream.get_final_message()
    except Exception as exc:  # noqa: BLE001 - every provider failure is the same to us
        raise ProviderError(f"{agent.agent_id}: {type(exc).__name__}") from exc
    finally:
        await client.close()

    if message.stop_reason == "refusal":
        # A safety refusal is not a provider fault and retrying it elsewhere is
        # the right move, so it reads as one more agent that could not answer.
        raise ProviderError(f"{agent.agent_id} declined the request")

    text = "".join(block.text for block in message.content if block.type == "text")
    return text, message.usage.input_tokens, message.usage.output_tokens


#: Tasks whose answer is a structure Meridian validates, not prose (`B-259`). A model that
#: reasons first spent a whole 16,000-token answer doing so on extraction and returned
#: nothing; asked not to, it answered in a tenth of the time. Chat and drafting keep it.
STRUCTURED_TASKS: Final[frozenset[str]] = frozenset(
    {"relation_extraction", "tag_attributes", "translation", "triage", "extraction_fallback"}
)


def reasons(agent: Agent, task_type: str) -> bool:
    """Whether this call leaves the model's reasoning as its server sets it (`B-259`)."""
    return not (getattr(agent, "thinking", "server") == "off" and task_type in STRUCTURED_TASKS)


def schema_for(agent: Agent, schema: dict[str, Any] | None) -> dict[str, Any] | None:
    """The answer schema to send this agent, or None (`B-247`).

    Only to a row set to `schema`, and not to one whose server has refused it in this process.
    """
    if schema is None or getattr(agent, "structured", "server") != "schema":
        return None
    return None if agent.agent_id in _refuses_schema else schema


def _chat_body(
    model: str,
    messages: list[dict],
    max_tokens: int,
    *,
    reasoning: bool,
    schema: dict[str, Any] | None = None,
) -> dict:
    """An OpenAI-compatible chat request.

    Asked not to reason, it carries the chat template's switch (llama.cpp, vLLM, SGLang read
    it; a server that does not ignores it). Given a schema, it asks the server to hold the
    answer to it (`response_format`, which llama.cpp and vLLM turn into constrained
    decoding). Neither is sent otherwise: OpenAI's own API refuses arguments it does not know.
    """
    body: dict = {"model": model, "messages": messages, "max_tokens": max_tokens}
    if not reasoning:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if schema is not None:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": schema, "strict": True},
        }
    return body


async def _call_openai_compatible(
    agent: Agent,
    *,
    prompt: str,
    system: str | None,
    max_tokens: int,
    timeout_s: float,
    reasoning: bool = True,
    schema: dict[str, Any] | None = None,
) -> tuple[str, int, int]:
    """The local tier (§11.7). Ollama, llama.cpp and vLLM all speak this."""
    import httpx

    endpoint = resolved(agent, agent.endpoint, "endpoint")
    # The model can name a variable too (`P6-06`): which model a local server
    # runs is chosen in .env, like its address, not by a migration.
    model = resolved(agent, agent.model, "model")

    messages = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}
    ]
    headers = {}
    key = _api_key(agent)
    if key:
        headers["Authorization"] = f"Bearer {key}"

    url = lan_url(f"{endpoint.rstrip('/')}/chat/completions")
    limits = httpx.Timeout(timeout_s, connect=min(CONNECT_TIMEOUT_S, timeout_s))
    try:
        async with httpx.AsyncClient(timeout=limits) as client:
            response = await client.post(
                url,
                json=_chat_body(model, messages, max_tokens, reasoning=reasoning, schema=schema),
                headers=headers,
            )
            refused = response.status_code in SCHEMA_REFUSED_STATUSES
            if schema is not None and (refused or response.status_code in SCHEMA_FAILED_STATUSES):
                # A server that does not take the schema, or whose answer to it failed: asked
                # again without it, and the parse validates (and salvages) as it always has.
                # See docs/features/synthesis.md#answer-schema.
                log.warning(
                    "server did not answer to the schema; asking without it",
                    extra={"agent": agent.agent_id, "status": response.status_code},
                )
                response = await client.post(
                    url,
                    json=_chat_body(model, messages, max_tokens, reasoning=reasoning),
                    headers=headers,
                )
                if refused and response.is_success:
                    _refuses_schema.add(agent.agent_id)
            if response.status_code in WAIT_STATUSES:
                # A server loading the model on request, or busy (`B-248`, ADR 0023): away
                # for as long as it says, so the run defers and returns, not a failure.
                wait = retry_after_s(response.headers, _down_for())
                _mark_down(agent, wait)
                raise ProviderError(
                    f"{agent.agent_id}: loading or busy ({response.status_code}); "
                    f"not asked again for {wait:.0f} s"
                )
            response.raise_for_status()
            body = response.json()
    except ProviderError:
        raise
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        # The machine is off or unreachable: the next call would wait the same way.
        _mark_down(agent)
        raise ProviderError(f"{agent.agent_id}: {type(exc).__name__}") from exc
    except Exception as exc:  # noqa: BLE001
        # The type only. A local endpoint's error body can echo the prompt back.
        raise ProviderError(f"{agent.agent_id}: {type(exc).__name__}") from exc

    try:
        choice = body["choices"][0]
        message = choice["message"]
        text = message["content"] or ""
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"{agent.agent_id} returned a response with no message") from exc
    if not text.strip():
        # A reasoning model can spend the whole budget thinking and answer nothing; stored,
        # that was a finished brief with no draft (`B-283`). Not an answer, so the caller's
        # fallback or wait applies. See docs/features/synthesis.md#calling-a-model.
        thought = bool((message.get("reasoning_content") or "").strip())
        raise ProviderError(
            f"{agent.agent_id} returned no answer (finish_reason {choice.get('finish_reason')})"
            + ("; its reasoning used the whole token budget" if thought else "")
        )

    usage = body.get("usage") or {}
    return text, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


def resolved(agent: Agent, value: str | None, what: str) -> str:
    """A registry value, with a `${VARIABLE}` read from the environment.

    The registry stores `${LOCAL_LLM_URL}` verbatim and resolves at call time,
    the same as the key. An unresolved one is a variable nobody set.
    """
    value = (value or "").strip()
    if not value:
        raise NotConfigured(f"{agent.agent_id} has no {what} configured.")
    if value.startswith("${") and value.endswith("}"):
        name = value[2:-1]
        value = os.environ.get(name, "").strip()
        if not value:
            raise NotConfigured(f"{agent.agent_id} reads its {what} from {name}, which is unset.")
    return value


#: Where a relay agent's prompts and answers are exchanged (`P4-18`).
RELAY_DIR_ENV: Final[str] = "MERIDIAN_RELAY_DIR"


def relay_key(prompt: str, system: str | None) -> str:
    """The name one exchange is filed under: a digest of exactly what was asked.

    Taken with the random fence masked, so the same question asked again after a
    deferral finds the same answer. See docs/features/synthesis.md#relay.
    """
    canonical = without_delimiters(f"{system or ''}\0{prompt}")
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    return digest[:24]


async def _call_relay(
    agent: Agent,
    *,
    prompt: str,
    system: str | None,
    max_tokens: int,
    timeout_s: float,
    reasoning: bool = True,
    schema: dict[str, Any] | None = None,
) -> tuple[str, int, int]:
    """A model that answers through files, not a network (`P4-18`).

    Writes ``<key>.prompt.json``; until ``<key>.answer.txt`` exists the call fails as an
    unreachable provider does, and the run defers (§13.4).
    See docs/features/synthesis.md#relay.
    """
    del max_tokens, timeout_s
    root = os.environ.get(RELAY_DIR_ENV, "").strip()
    if not root:
        raise NotConfigured(
            f"{agent.agent_id} is a relay agent and {RELAY_DIR_ENV} is unset, "
            "so there is nowhere to leave its prompts."
        )
    relay = pathlib.Path(root)
    key = relay_key(prompt, system)
    answer = relay / f"{key}.answer.txt"

    if answer.is_file():
        text = answer.read_text(encoding="utf-8")
        if text.strip():
            # No provider reports usage here, so the ledger is charged the same
            # estimate the reservation used. Counting nothing would make a
            # relay run look free on the week-on-week comparison (§11.9).
            used_in = max(1, (len(prompt) + len(system or "")) // CHARS_PER_TOKEN)
            return text, used_in, max(1, len(text) // CHARS_PER_TOKEN)

    pending = relay / f"{key}.prompt.json"
    if not pending.exists():
        relay.mkdir(parents=True, exist_ok=True)
        pending.write_text(
            json.dumps(
                {
                    "key": key,
                    "agent_id": agent.agent_id,
                    "model": agent.model,
                    "system": system,
                    "prompt": prompt,
                },
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
    raise RelayPending(f"{agent.agent_id}: waiting for {key}.answer.txt in the relay directory")


_SHAPES = {
    "anthropic": _call_anthropic,
    "openai_compatible": _call_openai_compatible,
    "relay": _call_relay,
}


def has_probe(agent: Any) -> bool:
    """Whether :func:`not_up` would ask this row's server rather than assume it up."""
    if agent.provider != "openai_compatible" or agent.availability == "always":
        return False
    try:
        resolved(agent, agent.health_url, "health check")
    except NotConfigured:
        return False
    return True


async def not_up(agent: Any) -> str | None:
    """Why a model on a machine that is not always on cannot be asked now; None if it can.

    Only for ``openai_compatible`` rows whose availability is not ``always``: a hosted API
    is assumed up and its failure is the call's. With a ``health_url`` the server is asked
    first, so a model still loading is skipped rather than timed out (§11.7). A result is
    remembered for ``MERIDIAN_AGENT_DOWN_FOR_S``.
    """
    if agent.provider != "openai_compatible" or agent.availability == "always":
        return None
    until = _down_until.get(agent.agent_id)
    if until is not None:
        left = until - time.monotonic()
        if left > 0:
            return f"{agent.agent_id}: down; not asked again for {left:.0f} s"
        _down_until.pop(agent.agent_id, None)
    try:
        url = resolved(agent, agent.health_url, "health check")
    except NotConfigured:
        # No probe configured: the call's own short connect timeout is the check.
        return None

    import httpx

    limits = httpx.Timeout(HEALTH_TIMEOUT_S, connect=CONNECT_TIMEOUT_S)
    try:
        async with httpx.AsyncClient(timeout=limits) as client:
            response = await client.get(lan_url(url))
    except httpx.HTTPError as exc:
        _mark_down(agent)
        return f"{agent.agent_id}: health check failed ({type(exc).__name__})"
    if response.status_code != 200:
        # llama.cpp answers 503 while it loads the model; a server may say for how long.
        _mark_down(agent, retry_after_s(response.headers, _down_for()))
        return f"{agent.agent_id}: not ready (health check answered {response.status_code})"
    return None


def _cannot_answer(agent: Any) -> str | None:
    """Why this row could not be asked at all, before any call; None when it could."""
    if agent.provider not in _SHAPES:
        return f"{agent.agent_id}: unknown provider {agent.provider!r}"
    if not (agent.model or "").strip() or (agent.model or "").startswith("<"):
        return f"{agent.agent_id}: no model string is configured"
    return None


async def answerable(sess: AsyncSession, task_type: str) -> bool:
    """Whether `ask` has any row it would try for this task (`B-183`).

    The same chain and the same refusals, without calling anything, so a surface can say
    "no model is set up" before a reader writes a question rather than after.
    """
    return any(
        _cannot_answer(agent) is None and _settings_resolve(agent)
        for agent in await chain_for(sess, task_type)
    )


def _settings_resolve(agent: Any) -> bool:
    """Whether the settings a row reads from the environment are set.

    `${LOCAL_CHAT_MODEL}` with nothing behind it is a row that will refuse, however enabled.
    """
    try:
        if (agent.model or "").startswith("${"):
            resolved(agent, agent.model, "model")
        if agent.provider == "openai_compatible":
            resolved(agent, agent.endpoint, "endpoint")
    except NotConfigured:
        return False
    return True


def _refusal(task_type: str, failures: Sequence[str], waiting: int) -> str:
    """Why nothing answered, in the run's words.

    A relay holding a prompt is a run waiting for an attended session, not a failure, and the
    run log said "every agent … refused" for it (`B-198`). Said as a wait when every agent's
    reason was one.
    """
    if failures and waiting == len(failures):
        return (
            f"waiting for the relay to answer ({task_type}): the prompt is in the relay "
            f"directory and the run resumes once an answer is filed. {'; '.join(failures)}"
        )
    return f"every agent for {task_type!r} refused: {'; '.join(failures)}"


async def complete(
    sess: AsyncSession,
    run: Run,
    task_type: str,
    *,
    prompt: str,
    system: str | None = None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    token_cap: int | None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    now: dt.datetime,
    schema: dict[str, Any] | None = None,
) -> Completion:
    """Ask the best agent for this task, falling down the chain on failure.

    `token_cap=None` refuses. Raises `NoAgentAvailable` when the registry has nothing to
    offer, and `ProviderError` when every agent in the chain refused (defer, §13.4).
    `schema` is the answer's JSON Schema, sent only to rows set to `schema` (`B-247`); the
    answer is validated after either way.
    """
    chain = await chain_for(sess, task_type)
    if not chain:
        raise NoAgentAvailable(f"no enabled agent declares {task_type!r}.")

    reserved = _estimate(prompt, system, max_tokens)
    failures: list[str] = []
    waiting = 0

    for agent in chain:
        # The seeded rows ship with a placeholder model string. Saying so is the
        # difference between "fill this in" and a provider error nobody can act on.
        refusal = _cannot_answer(agent) or await not_up(agent)
        if refusal is not None:
            failures.append(refusal)
            continue
        shape = _SHAPES[agent.provider]

        # Reserved per agent, because a failed call on one agent costs nothing
        # and must not eat the allowance the next one needs.
        await reserve_tokens(sess, run.run_id, reserved, cap=token_cap)
        try:
            text, input_tokens, output_tokens = await shape(
                agent,
                prompt=prompt,
                system=system,
                max_tokens=max_tokens,
                timeout_s=timeout_s,
                reasoning=reasons(agent, task_type),
                schema=schema_for(agent, schema),
            )
        except ProviderError as exc:
            await settle_tokens(sess, run.run_id, reserved=reserved, actual=0)
            log.warning("agent could not answer", extra={"agent": agent.agent_id})
            failures.append(str(exc))
            waiting += isinstance(exc, RelayPending)
            continue

        await settle_tokens(
            sess, run.run_id, reserved=reserved, actual=input_tokens + output_tokens
        )
        run.agent_id = agent.agent_id
        await sess.flush()
        return Completion(
            text=text,
            agent_id=agent.agent_id,
            model=agent.model or "",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    raise ProviderError(_refusal(task_type, failures, waiting))


async def ask(
    sess: AsyncSession,
    task_type: str,
    *,
    prompt: str,
    system: str | None = None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> Completion:
    """`complete` for work that is not a synthesis run (`P6-06`): a reader's question.

    Walks the same chain, with the same refusals, and reserves nothing against a
    run — there is none. The caller holds the cap: `chat` checks a daily token
    allowance before it calls, for the reason every cap here has no default.
    """
    chain = await chain_for(sess, task_type)
    if not chain:
        raise NoAgentAvailable(f"no enabled agent declares {task_type!r}.")

    failures: list[str] = []
    waiting = 0
    for agent in chain:
        refusal = _cannot_answer(agent) or await not_up(agent)
        if refusal is not None:
            failures.append(refusal)
            continue
        shape = _SHAPES[agent.provider]
        try:
            text, input_tokens, output_tokens = await shape(
                agent,
                prompt=prompt,
                system=system,
                max_tokens=max_tokens,
                timeout_s=timeout_s,
                reasoning=reasons(agent, task_type),
            )
        except ProviderError as exc:
            log.warning("agent could not answer", extra={"agent": agent.agent_id})
            failures.append(str(exc))
            waiting += isinstance(exc, RelayPending)
            continue
        model = agent.model or ""
        if model.startswith("${"):
            with contextlib.suppress(NotConfigured):
                model = resolved(agent, model, "model")
        return Completion(
            text=text,
            agent_id=agent.agent_id,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    raise ProviderError(_refusal(task_type, failures, waiting))
