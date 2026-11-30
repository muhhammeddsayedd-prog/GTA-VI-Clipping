"""Client for the Anthropic API (Claude models) used for spike confirmation, clip writing and quality
judgement. Wraps the official SDK with timeouts, retries and cost logging. Implemented in M02.

Sources (checked 2026-11-17):
- Messages API and Python SDK: https://docs.claude.com (SDK `anthropic` 2.9, built on httpx2)
- prices: https://platform.claude.com/docs/en/about-claude/pricing

Facts this module relies on:
- Models come from settings (`ai.model_writer`, `ai.model_fast`); current ids are `claude-sonnet-5-5` and
  `claude-haiku-5-5`. Both run adaptive thinking by default and thinking counts toward `max_tokens`, so a
  response can begin with `thinking` blocks and a small cap can be used up before any text. Depth is set
  with `output_config.effort`; sampling parameters and assistant prefill are rejected by these models.
- A policy decline is HTTP 200 with `stop_reason == "refusal"`: it is raised as `AnthropicRefusal`.
- Structured outputs (https://platform.claude.com/docs/en/build-with-claude/structured-outputs, checked
  2026-11-17): both models accept `output_config.format = {"type": "json_schema", "schema": ...}` and then
  answer with one text block holding JSON of that shape (constrained decoding). Forced tool use
  (`tool_choice` `any` or `tool`) is rejected by `claude-sonnet-5-5`, so the format is the mechanism used
  here. The API schema dialect has no numeric, string-length or array-size limits and wants
  `additionalProperties: false` on every object: `anthropic.transform_schema` rewrites the Pydantic schema
  that way (the dropped limits go into the field descriptions) and the full Pydantic model, with its
  validators, is still applied to the reply here. The format does not change the system prompt, so the
  cached prefix is untouched; the compiled grammar is cached by the API for 24 hours per schema.
- The SDK retries network errors, 408, 409, 429 and 5xx itself with backoff and honours `retry-after`;
  `max_retries=2` gives the three attempts the milestone asks for, so tenacity is not stacked on top.

Fallback account (2026-11-28): when `ANTHROPIC_FALLBACK_API_KEY` is set (a second Anthropic account, same
API and the same models) and `ai.fallback_enabled` is true, a request whose three attempts on the main
account all fail is sent once more, unchanged, to the fallback account (again up to three attempts). Every
request tries the main account first; nothing remembers an outage. An account out of credit is answered
with HTTP 400 and does fall back. A request the API rejected as malformed (other 400s, 413, 422) is not sent
again, and a refusal or an unusable reply is not an API failure, so neither
falls back. Fallback calls are costed and counted in the same budget (provider `anthropic`, `detail`
starts with `fallback`). Shadow runs (`anthropic_shadow`) never fall back.
"""

import base64
import json
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import anthropic
from pydantic import BaseModel, ValidationError

from sixstars import events, notify, settings, usage
from sixstars.clients._http import (
    CONNECT_TIMEOUT_S,
    MAX_ATTEMPTS,
    READ_TIMEOUT_S,
    ClientError,
    NotConfiguredError,
)
from sixstars.config import env
from sixstars.logging import get_logger

SERVICE = "anthropic"
MIN_MAX_TOKENS = 1024  # room for adaptive thinking before the JSON answer
# How many times a reply that fails validation is sent back with the reason (protocol constant, like
# `MAX_ATTEMPTS` for the HTTP retries). A cut-off reply uses one of them to double `max_tokens` instead.
REPAIR_ATTEMPTS = 2
LOGGED_REASON_CHARS = 300
HAIKU_LONG_PROMPT_TOKENS = 100_000
FALLBACK_SETTING = "ai.fallback_enabled"
FALLBACK = "fallback"
# HTTP statuses that mean the request itself is wrong: the fallback account would reject it the same way.
REQUEST_ERROR_STATUSES = frozenset({400, 413, 422})
# An account out of credit is answered with HTTP 400 `invalid_request_error` ("Your credit balance is too low
# to access the Anthropic API", seen in production 2026-11-29): an account problem, not a request problem.
ACCOUNT_ERROR_MARKERS = ("credit balance", "billing")

BudgetKind = Literal["vod", "express"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
DEFAULT_EFFORT: Effort = "low"


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens."""

    input: float
    output: float
    cache_write_5m: float
    cache_read: float


# https://platform.claude.com/docs/en/about-claude/pricing, read 2026-11-17.
PRICES: dict[str, ModelPrice] = {
    "claude-sonnet-5-5": ModelPrice(input=2.0, output=10.0, cache_write_5m=2.5, cache_read=0.10),
    "claude-sonnet-5": ModelPrice(input=2.0, output=10.0, cache_write_5m=2.5, cache_read=0.20),
    "claude-haiku-5-5": ModelPrice(input=0.10, output=0.50, cache_write_5m=0.125, cache_read=0.01),
    "claude-haiku-4-5": ModelPrice(input=1.0, output=5.0, cache_write_5m=1.25, cache_read=0.10),
    "claude-opus-5-5": ModelPrice(input=4.0, output=20.0, cache_write_5m=5.0, cache_read=0.20),
}
# Claude Haiku 5.5 requests whose prompt is over 100,000 tokens pay this rate card instead.
HAIKU_5_5_LONG = ModelPrice(input=0.50, output=2.50, cache_write_5m=0.625, cache_read=0.05)
# Unknown model ids are costed at the most expensive known rate so a budget is never under-counted.
FALLBACK_PRICE = PRICES["claude-opus-5-5"]

_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?```$", re.DOTALL)
_JSON_START_RE = re.compile(r"[{\[]")


@dataclass(frozen=True, slots=True)
class _Reply:
    """What one Messages request returned: the text, why it stopped, and its tokens and cost."""

    text: str
    stop_reason: str | None
    model: str
    input_tokens: int  # the uncached part, as the API reports it
    output_tokens: int
    cache_write: int
    cache_read: int
    cost: float
    account: str = "main"  # "main" or "fallback": which Anthropic account answered


@dataclass(frozen=True, slots=True)
class RawResult:
    """The reply of `complete_raw_json`: the parsed JSON (None when unusable), the cost, why it failed."""

    data: Any
    cost: float
    error: str | None
    latency_ms: int


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


class AnthropicError(ClientError):
    """The model call failed or its output could not be used."""


class AnthropicBadRequest(AnthropicError):
    """The API rejected the request itself (HTTP 400)."""


class AnthropicRefusal(AnthropicError):
    """The model declined the request (`stop_reason == "refusal"`)."""

    def __init__(self, category: str | None) -> None:
        super().__init__(f"the model declined the request (category: {category or 'unknown'})")
        self.category = category


class InvalidModelOutput(AnthropicError):
    """The reply was not valid JSON for the schema, even after the repair retries."""


def price_for(model: str, prompt_tokens: int = 0) -> ModelPrice:
    """Rate card for `model` (dated or suffixed ids match their base id)."""
    for name, price in PRICES.items():
        if model == name or model.startswith(name + "-"):
            if name == "claude-haiku-5-5" and prompt_tokens > HAIKU_LONG_PROMPT_TOKENS:
                return HAIKU_5_5_LONG
            return price
    return FALLBACK_PRICE


def cost_usd(
    model: str, input_tokens: int, output_tokens: int, cache_write: int = 0, cache_read: int = 0
) -> float:
    """Cost of one request. `input_tokens` is the uncached part, as the API reports it."""
    price = price_for(model, input_tokens + cache_write + cache_read)
    total = (
        input_tokens * price.input
        + cache_write * price.cache_write_5m
        + cache_read * price.cache_read
        + output_tokens * price.output
    )
    return total / 1_000_000


def first_json(text: str) -> Any:
    """The first complete JSON value in a model reply.

    A Markdown code fence and prose before the value are skipped, and anything after the value is
    ignored: a second JSON value or a closing remark after the answer does not make the reply unusable.
    Raises `ValueError` (`json.JSONDecodeError`) when there is no complete value.
    """
    cleaned = text.strip()
    fenced = _FENCE_RE.match(cleaned)
    if fenced:
        cleaned = fenced.group(1).strip()
    opening = _JSON_START_RE.search(cleaned)
    if opening is None:
        raise ValueError("no JSON object in the reply")
    value, _ = json.JSONDecoder().raw_decode(cleaned, opening.start())
    return value


def output_format(schema: type[BaseModel]) -> dict[str, Any]:
    """The `output_config.format` value that makes the API answer in the shape of `schema`.

    Every property is made required (`all_required`): each optional property roughly doubles part of the
    compiled grammar, and the P2 clip-writer schema (20 optional properties) was refused with "Schema is too
    complex" on every call, so P2 ran on the free-text fallback (AI cost plan A6, 2026-11-23). A field that
    may be empty stays nullable; the Pydantic model still validates the reply and fills nothing in."""
    return {"type": "json_schema", "schema": all_required(anthropic.transform_schema(schema))}


def all_required(node: Any) -> Any:
    """`node` with every object's `required` listing all its properties (in place; returned). Pure."""
    if isinstance(node, dict):
        properties = node.get("properties")
        if isinstance(properties, dict):
            node["required"] = list(properties)
        for value in node.values():
            all_required(value)
    elif isinstance(node, list):
        for value in node:
            all_required(value)
    return node


def system_with_schema(system: str, schema: type[BaseModel]) -> str:
    """Append the JSON Schema of `schema` to a system prompt: the fallback used only when the API
    rejects the structured output format. The text is deterministic (sorted keys)."""
    schema_json = json.dumps(schema.model_json_schema(), sort_keys=True, ensure_ascii=False)
    instruction = (
        "Reply with exactly one JSON object that is valid for this JSON Schema. "
        "No prose before or after it and no code fence."
    )
    return f"{system.rstrip()}\n\n{instruction}\n{schema_json}"


def image_block(data: bytes, media_type: str = "image/jpeg") -> dict[str, Any]:
    """Base64 image content block (JPEG frames at most 1568 px on the long side)."""
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": base64.standard_b64encode(data).decode("ascii"),
        },
    }


def budget_ok(kind: BudgetKind = "vod") -> bool:
    """False when today's Anthropic spend has reached `ai.daily_budget_usd`. The express (live spike)
    path is always allowed; over budget only the VOD lane pauses."""
    if kind == "express":
        return True
    return usage.spent_today(SERVICE) < settings.get_float("ai.daily_budget_usd")


class AnthropicClient:
    """JSON-in, validated-model-out wrapper around the Messages API."""

    def __init__(
        self,
        api_key: str | None = None,
        sdk: Any | None = None,
        fallback_api_key: str | None = None,
        fallback_sdk: Any | None = None,
    ) -> None:
        self._api_key = api_key
        self._sdk = sdk
        self._fallback_api_key = fallback_api_key
        self._fallback_sdk = fallback_sdk
        self._log = get_logger(SERVICE)

    def is_configured(self) -> bool:
        """True when an API key is available."""
        return self._sdk is not None or bool(self._api_key) or env().ANTHROPIC_API_KEY is not None

    def _client(self) -> Any:
        if self._sdk is None:
            secret = env().ANTHROPIC_API_KEY
            key = self._api_key or (secret.get_secret_value() if secret is not None else None)
            if not key:
                raise NotConfiguredError("ANTHROPIC_API_KEY is not set")
            self._sdk = _new_sdk(key)
        return self._sdk

    def _fallback_client(self) -> Any | None:
        """The SDK of the fallback account, or None when no fallback key is set or `ai.fallback_enabled`
        is false. A settings read that fails counts as enabled: the fallback is for when things break."""
        if self._fallback_sdk is None:
            secret = env().ANTHROPIC_FALLBACK_API_KEY
            key = self._fallback_api_key or (secret.get_secret_value() if secret is not None else None)
            if not key:
                return None
            self._fallback_sdk = _new_sdk(key)
        try:
            enabled = settings.get_bool(FALLBACK_SETTING, True)
        except Exception as exc:
            self._log.warning("fallback_setting_unreadable", error=type(exc).__name__)
            enabled = True
        return self._fallback_sdk if enabled else None

    def _failed(
        self,
        exc: anthropic.APIStatusError | anthropic.APIConnectionError,
        prompt_id: str,
        model: str,
        ref_id: str | None,
        attempt: int,
        service: str,
        account: str,
    ) -> str:
        """Log and record one failed request; returns its short reason (`HTTP 529`, `APITimeoutError`)."""
        prefix = f"{FALLBACK}: " if account == FALLBACK else ""
        if isinstance(exc, anthropic.APIStatusError):
            reason = f"HTTP {exc.status_code}"
            self._log.warning(
                "api_call_failed",
                prompt_id=prompt_id,
                account=account,
                status=exc.status_code,
                message=str(exc.message)[:LOGGED_REASON_CHARS],
            )
        else:
            reason = type(exc).__name__
            self._log.warning("api_call_failed", prompt_id=prompt_id, account=account, error=reason)
        self._record_failed_call(prompt_id, model, ref_id, attempt, prefix + reason, service)
        return reason

    def _send(
        self, kwargs: dict[str, Any], prompt_id: str, ref_id: str | None, attempt: int, service: str
    ) -> tuple[Any, str]:
        """Send one Messages request to the main account and, if that fails, to the fallback account.
        Returns the response and the account that answered; raises the `AnthropicError` family."""
        model = str(kwargs["model"])
        try:
            return self._client().messages.create(**kwargs), "main"
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as exc:
            reason = self._failed(exc, prompt_id, model, ref_id, attempt, service, "main")
            backup = self._fallback_client() if service == SERVICE and can_fall_back(exc) else None
            if backup is None:
                raise _as_error(exc) from exc
        self._fallback_used(prompt_id, model, ref_id, reason)
        try:
            return backup.messages.create(**kwargs), FALLBACK
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as exc:
            backup_reason = self._failed(exc, prompt_id, model, ref_id, attempt, service, FALLBACK)
            _alert(
                "anthropic.fallback_failed",
                "Anthropic: main and fallback accounts both failing",
                f"Prompt {prompt_id} ({model}): main {reason}, fallback {backup_reason}.",
                {"prompt_id": prompt_id, "model": model, "main": reason, "fallback": backup_reason},
                ref_id,
            )
            raise _as_error(exc, FALLBACK) from exc

    def _fallback_used(self, prompt_id: str, model: str, ref_id: str | None, reason: str) -> None:
        self._log.warning("anthropic_fallback_used", prompt_id=prompt_id, model=model, main_error=reason)
        _alert(
            "anthropic.fallback_used",
            "Anthropic: main account failing, using the fallback account",
            f"Prompt {prompt_id} ({model}) failed on the main account ({reason}) after 3 attempts and was "
            "sent to the fallback account. Every call still tries the main account first.",
            {"prompt_id": prompt_id, "model": model, "main": reason},
            ref_id,
        )

    def _call(
        self,
        prompt_id: str,
        model: str,
        system: str,
        content: list[dict[str, Any]],
        max_tokens: int,
        cache_system: bool,
        effort: Effort | None,
        ref_id: str | None,
        response_format: dict[str, Any] | None = None,
        attempt: int = 1,
        service: str = SERVICE,
    ) -> _Reply:
        """One Messages request. Returns the reply text, stop reason and its token counts and cost.

        `response_format` is the structured output format (`output_format(schema)`), or None to ask in
        free text. A successful reply is recorded in `api_usage` by the caller once it is known whether the
        reply was usable; a failed request (`http_error`) and a refusal are recorded here."""
        system_block: dict[str, Any] = {"type": "text", "text": system}
        if cache_system:
            system_block["cache_control"] = {"type": "ephemeral"}
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": [system_block],
            "messages": [{"role": "user", "content": content}],
        }
        output_config: dict[str, Any] = {}
        if effort is not None:
            output_config["effort"] = effort
        if response_format is not None:
            output_config["format"] = response_format
        if output_config:
            kwargs["output_config"] = output_config
        started = time.monotonic()
        response, account = self._send(kwargs, prompt_id, ref_id, attempt, service)

        used = response.usage
        input_tokens = int(getattr(used, "input_tokens", 0) or 0)
        output_tokens = int(getattr(used, "output_tokens", 0) or 0)
        cache_write = int(getattr(used, "cache_creation_input_tokens", 0) or 0)
        cache_read = int(getattr(used, "cache_read_input_tokens", 0) or 0)
        reply = _Reply(
            text="".join(block.text for block in response.content if block.type == "text"),
            stop_reason=response.stop_reason,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_write=cache_write,
            cache_read=cache_read,
            cost=cost_usd(model, input_tokens, output_tokens, cache_write, cache_read),
            account=account,
        )
        self._log.info(
            "api_call",
            endpoint="messages",
            prompt_id=prompt_id,
            model=model,
            account=account,
            attempt=attempt,
            stop_reason=response.stop_reason,
            input_tokens=input_tokens,
            cache_write_tokens=cache_write,
            cache_read_tokens=cache_read,
            output_tokens=output_tokens,
            cost_usd=round(reply.cost, 6),
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            self._record_usage(prompt_id, reply, ref_id, attempt, "refusal", category, service)
            raise AnthropicRefusal(category)
        return reply

    def _record_usage(
        self,
        prompt_id: str,
        reply: _Reply,
        ref_id: str | None,
        attempt: int,
        outcome: usage.Outcome,
        detail: str | None = None,
        service: str = SERVICE,
    ) -> None:
        """One `api_usage` row for a request that got a response. A fallback-account reply has `detail`
        starting with `fallback`."""
        if reply.account == FALLBACK:
            detail = f"{FALLBACK}; {detail}" if detail else FALLBACK
        usage.record(
            service,
            prompt_id,
            model=reply.model,
            input_tokens=reply.input_tokens + reply.cache_write + reply.cache_read,
            output_tokens=reply.output_tokens,
            cost_usd=reply.cost,
            ref_id=ref_id,
            detail=usage.CallDetail(
                stop_reason=reply.stop_reason,
                attempt=attempt,
                outcome=outcome,
                cache_read_tokens=reply.cache_read,
                cache_write_tokens=reply.cache_write,
                detail=detail,
            ),
        )

    def _record_failed_call(
        self,
        prompt_id: str,
        model: str,
        ref_id: str | None,
        attempt: int,
        detail: str,
        service: str = SERVICE,
    ) -> None:
        """One zero-cost `api_usage` row for a request that got no usable response."""
        usage.record(
            service,
            prompt_id,
            model=model,
            cost_usd=0.0,
            ref_id=ref_id,
            detail=usage.CallDetail(attempt=attempt, outcome="http_error", detail=detail),
        )

    def complete_raw_json(
        self,
        prompt_id: str,
        system: str,
        user_text: str,
        json_schema: dict[str, Any],
        model: str,
        max_tokens: int,
        images: Sequence[bytes] | None = None,
        effort: Effort | None = DEFAULT_EFFORT,
        ref_id: str | None = None,
        service: str = SERVICE,
    ) -> RawResult:
        """One structured-output request whose reply is parsed as JSON but not validated against a Pydantic
        model (shadow runs, AI cost plan B1: the schema arrives as JSON). No repair retries. Usage is recorded
        under `service`. Never raises for an API failure or a refusal: the result says what went wrong."""
        content: list[dict[str, Any]] = [image_block(image) for image in images or ()]
        content.append({"type": "text", "text": user_text})
        started = time.monotonic()
        try:
            reply = self._call(
                prompt_id,
                model,
                system,
                content,
                max(max_tokens, MIN_MAX_TOKENS),
                True,
                effort,
                ref_id,
                {"type": "json_schema", "schema": json_schema},
                1,
                service,
            )
        except AnthropicError as exc:
            return RawResult(None, 0.0, f"{type(exc).__name__}: {exc}"[:LOGGED_REASON_CHARS], _ms(started))
        try:
            data = first_json(reply.text)
        except ValueError as exc:
            self._record_usage(
                prompt_id, reply, ref_id, 1, "invalid", str(exc)[:LOGGED_REASON_CHARS], service
            )
            return RawResult(None, reply.cost, f"not valid JSON: {exc}"[:LOGGED_REASON_CHARS], _ms(started))
        self._record_usage(prompt_id, reply, ref_id, 1, "ok", None, service)
        return RawResult(data, reply.cost, None, _ms(started))

    def complete_json[T: BaseModel](
        self,
        prompt_id: str,
        system: str,
        user_content: str | Sequence[dict[str, Any]],
        schema: type[T],
        model: str,
        max_tokens: int,
        images: Sequence[bytes] | None = None,
        cache_system: bool = True,
        effort: Effort | None = DEFAULT_EFFORT,
        ref_id: str | None = None,
        tag: str | None = None,
        cache_content: bool = False,
    ) -> T:
        """Ask `model` for JSON matching `schema` and return the validated object.

        `prompt_id` names the prompt in logs and in `api_usage.operation`. `user_content` is text or a
        list of content blocks; `images` are JPEG bytes placed before the text. The static `system`
        prompt is cached when `cache_system` is true.

        The reply shape is enforced by the API (structured outputs: `output_config.format` carries the
        JSON Schema of `schema`), and the reply is then validated with the Pydantic model, whose
        validators hold the limits a JSON Schema cannot (word counts, time bounds). A reply that fails
        is sent back with the reason, up to `REPAIR_ATTEMPTS` times; a reply cut off by `max_tokens` is
        retried once with twice the limit. If the API rejects the format itself (HTTP 400) the request
        falls back to the schema written into the system prompt and free-text parsing. Raises
        `InvalidModelOutput` when the last reply is still unusable and `AnthropicRefusal` when the model
        declines.

        Every request is one `api_usage` row with its attempt number and outcome (`ok`, `invalid` with the
        failing check, `refusal`, `http_error`); `tag` marks a call made for a special reason (for example
        `title_retry`) in the row's `detail`.

        `cache_content` also caches the user content (images and text; prompt-caching breakpoint on its last
        block), for a prompt that is sent again unchanged soon (the samples of P9V): the next ask reads the
        frames from the cache instead of paying for them again.
        """
        content: list[dict[str, Any]] = [image_block(image) for image in images or ()]
        if isinstance(user_content, str):
            content.append({"type": "text", "text": user_content})
        else:
            content.extend(user_content)
        if cache_content and content:
            content[-1] = {**content[-1], "cache_control": {"type": "ephemeral"}}
        limit = max(max_tokens, MIN_MAX_TOKENS)
        name = _schema_name(schema)
        response_format: dict[str, Any] | None
        try:
            response_format = output_format(schema)
        except (ValueError, TypeError) as exc:
            self._log.warning(
                "structured_output_unavailable", prompt_id=prompt_id, schema=name, error=str(exc)
            )
            response_format = None

        def ask(blocks: list[dict[str, Any]], cap: int, attempt: int) -> _Reply:
            nonlocal response_format
            if response_format is not None:
                try:
                    return self._call(
                        prompt_id,
                        model,
                        system,
                        blocks,
                        cap,
                        cache_system,
                        effort,
                        ref_id,
                        response_format,
                        attempt,
                    )
                except AnthropicBadRequest:
                    self._log.warning("structured_output_rejected", prompt_id=prompt_id, model=model)
                    response_format = None
            legacy = system_with_schema(system, schema)
            return self._call(
                prompt_id, model, legacy, blocks, cap, cache_system, effort, ref_id, attempt=attempt
            )

        blocks = content
        doubled = False
        problem = ""
        for attempt in range(1 + REPAIR_ATTEMPTS):
            reply = ask(blocks, limit, attempt + 1)
            text, stop_reason = reply.text, reply.stop_reason
            try:
                parsed = _parse(schema, text)
            except (ValidationError, ValueError) as error:
                problem = _describe(error)
            else:
                self._record_usage(prompt_id, reply, ref_id, attempt + 1, "ok", tag)
                return parsed
            self._record_usage(prompt_id, reply, ref_id, attempt + 1, "invalid", _tagged(tag, problem))
            self._log.warning(
                "invalid_model_output",
                prompt_id=prompt_id,
                model=model,
                schema=name,
                stop_reason=stop_reason,
                attempt=attempt + 1,
                reply_chars=len(text),
                reason=problem[:LOGGED_REASON_CHARS],
            )
            if stop_reason == "max_tokens" and not doubled:
                limit *= 2
                doubled = True
                continue
            repair = (
                "Your previous reply could not be used.\n\n"
                f"Previous reply:\n{text[:4000]}\n\n"
                f"Problem:\n{problem}\n\n"
                "Reply again with the whole JSON object, corrected so that this problem is gone. "
                "Check the corrected value against the limit before you answer."
            )
            blocks = [*content, {"type": "text", "text": repair}]
        raise InvalidModelOutput(f"{prompt_id}: reply is not valid for {name}: {problem}")


def _new_sdk(key: str) -> Any:
    return anthropic.Anthropic(
        api_key=key,
        timeout=anthropic.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
        max_retries=MAX_ATTEMPTS - 1,
    )


def is_account_error(exc: anthropic.APIStatusError) -> bool:
    """True when the error is about the account (out of credit, billing), whatever its status code. Pure."""
    error = exc.body.get("error") if isinstance(exc.body, dict) else None
    if isinstance(error, dict) and error.get("type") == "billing_error":
        return True
    text = f"{exc.message} {error.get('message', '') if isinstance(error, dict) else ''}".lower()
    return any(marker in text for marker in ACCOUNT_ERROR_MARKERS)


def can_fall_back(exc: anthropic.APIStatusError | anthropic.APIConnectionError) -> bool:
    """True when a failed request may be sent to the fallback account: the API could not be reached, the
    account is out of credit (a 400), or the API answered with an error that is not about the request
    itself (401, 403, 429, 5xx, 529, ...). Pure."""
    if isinstance(exc, anthropic.APIStatusError):
        return is_account_error(exc) or exc.status_code not in REQUEST_ERROR_STATUSES
    return True


def _as_error(
    exc: anthropic.APIStatusError | anthropic.APIConnectionError, account: str = "main"
) -> AnthropicError:
    where = " (fallback account)" if account == FALLBACK else ""
    if isinstance(exc, anthropic.APIStatusError):
        if is_account_error(exc):
            # Not a bad request: the structured-output retry must not run for it.
            return AnthropicError(f"Anthropic account out of credit (HTTP {exc.status_code}){where}")
        kind = AnthropicBadRequest if exc.status_code == 400 else AnthropicError
        return kind(f"Anthropic API returned HTTP {exc.status_code}{where}")
    return AnthropicError(f"Anthropic API could not be reached{where}")


def _alert(event: str, title: str, body: str, data: dict[str, Any], ref_id: str | None) -> None:
    """An `events` row and a Telegram `warn` (rate limited by title, 30 minutes). Never raises: an alert
    problem must not cost the AI call."""
    try:
        events.emit(event, "warn", entity_id=ref_id, message=title, data=data, service=SERVICE)
    except Exception as exc:
        get_logger(SERVICE).warning("fallback_event_failed", event_type=event, error=type(exc).__name__)
    notify.send("warn", title, body)


def _tagged(tag: str | None, text: str) -> str:
    return f"{tag}: {text}" if tag else text


def _schema_name(schema: type[BaseModel]) -> str:
    """The schema's title: the per-call subclasses of `ai.schemas` keep the title of their base model."""
    return str(schema.model_config.get("title") or schema.__name__)


def _parse[T: BaseModel](schema: type[T], text: str) -> T:
    """Validate the first JSON value of `text`. An answer wrapped the way a JSON Schema is laid out
    (`{"description": ..., "properties": {<the answer>}}`, seen from the fast model before structured
    outputs) is unwrapped when the wrapper itself is not valid."""
    if not text.strip():
        raise ValueError("the reply contained no text")
    data = first_json(text)
    try:
        return schema.model_validate(data)
    except ValidationError:
        inner = data.get("properties") if isinstance(data, dict) else None
        if not isinstance(inner, dict):
            raise
        try:
            return schema.model_validate(inner)
        except ValidationError:
            pass
        raise


def _describe(error: Exception) -> str:
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or '(root)'}: {item['msg']}"
            for item in error.errors()
        )[:1500]
    return f"not valid JSON: {error}"[:1500]
