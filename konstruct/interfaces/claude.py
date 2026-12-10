"""The conversation with Claude that ``konstruct ask`` and ``konstruct agent`` hold: the Messages
API with a manual tool loop, through the official Python SDK, which is optional.

Konstruct runs every tool itself. The model is sent the tools' schemas, and Konstruct reads each
tool call it makes, checks the input against the tool's schema, runs it and sends back the results
of a turn together in one message, until the model ends its turn with an answer. Everything a run
sends and spends is bounded by :class:`Limits`: requests, tool calls, tokens and time.

:class:`Client` is the seam between the loop and the API. :class:`AnthropicClient` is the SDK, imported
only when it is built; :class:`Replay` sends back recorded turns, so the loop runs offline and the
tests are deterministic.

Credentials are the SDK's own: ``ANTHROPIC_API_KEY``, or a profile from ``ant auth login``.
Konstruct never reads, stores or logs a key.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

__all__ = [
    'DEFAULT_EFFORT',
    'DEFAULT_MODEL',
    'EFFORTS',
    'AnthropicClient',
    'ClaudeError',
    'ClaudeUnavailable',
    'Client',
    'Conversation',
    'Limits',
    'Replay',
    'Tool',
    'Turn',
    'Usage',
    'validate',
]

DEFAULT_MODEL = 'claude-opus-5-5'
DEFAULT_EFFORT = 'high'
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
MAX_TOKENS = 64_000
"""The most output tokens a turn may take: thinking, the text and the tool calls."""
FALLBACK_BETA = 'server-side-fallback-2026-07-01'
"""The server-side fallback: a request the model declines for safety is answered by the fallback
model the API names, in the same response."""
INSTALL_HINT = "this needs the Anthropic SDK: pip install 'konstruct[ai]'"
RETRIES = 3
"""How many times a request is sent again after a failure that may pass: a stream that broke off,
a rate limit, an overloaded or failing server, or a connection that dropped."""
REQUEST_SECONDS = 600.0
"""The longest one request may take, and never more than the run has left."""

RATES: dict[str, tuple[float, float, float]] = {
    'claude-fable-5-2': (8.0, 40.0, 0.20),
    'claude-mythos-5-2': (8.0, 40.0, 0.20),
    'claude-fable-5-1': (10.0, 50.0, 1.0),
    'claude-mythos-5-1': (10.0, 50.0, 1.0),
    'claude-fable-5': (10.0, 50.0, 1.0),
    'claude-opus-5-5': (4.0, 20.0, 0.20),
    'claude-opus-5': (5.0, 25.0, 0.50),
    'claude-opus-4-8': (5.0, 25.0, 0.50),
    'claude-opus-4-7': (5.0, 25.0, 0.50),
    'claude-opus-4-6': (5.0, 25.0, 0.50),
    'claude-sonnet-5-5': (2.0, 10.0, 0.10),
    'claude-sonnet-5': (2.0, 10.0, 0.20),
    'claude-sonnet-4-6': (3.0, 15.0, 0.30),
    'claude-haiku-5-5': (0.10, 0.50, 0.01),
    'claude-haiku-4-5': (1.0, 5.0, 0.10),
}
"""Dollars per million tokens of each model, by its exact id: input, output and a cache read. A
cache write costs :data:`CACHE_WRITE` times input. A model not listed has no estimate."""
CACHE_WRITE = 1.25


class ClaudeError(Exception):
    """The conversation could not go on: the API refused or failed, or a limit was reached."""


class ClaudeUnavailable(ClaudeError):
    """Claude cannot be reached from here: the SDK is not installed or there are no credentials.
    The command exits with status 2."""


@dataclass
class Turn:
    """One response of the model, as plain data."""

    content: list[dict[str, Any]]
    stop_reason: str | None
    model: str = ''
    usage: dict[str, Any] = field(default_factory=dict)
    stop_details: dict[str, Any] | None = None
    retries: int = 0
    """How many times the request was sent again before this turn came back."""

    @classmethod
    def of(cls, data: Mapping[str, Any]) -> Turn:
        return cls(
            content=[dict(b) for b in data.get('content') or []],
            stop_reason=data.get('stop_reason'),
            model=str(data.get('model') or ''),
            usage=dict(data.get('usage') or {}),
            stop_details=data.get('stop_details'),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            'content': self.content,
            'stop_reason': self.stop_reason,
            'model': self.model,
            'usage': self.usage,
            'stop_details': self.stop_details,
        }

    @property
    def echoed(self) -> list[dict[str, Any]]:
        """The content to send back as the assistant's turn. After a fallback, the blocks the declined
        attempt wrote before the ``fallback`` block (its thinking and tool calls) are left out; the
        fallback block stays where it is, so the next request continues on the fallback model."""
        at = max((i for i, b in enumerate(self.content) if b.get('type') == 'fallback'), default=None)
        if at is None:
            return self.content
        dropped = ('thinking', 'redacted_thinking', 'tool_use')
        return [b for b in self.content[:at] if b.get('type') not in dropped] + self.content[at:]

    @property
    def tool_uses(self) -> list[dict[str, Any]]:
        return [b for b in self.echoed if b.get('type') == 'tool_use']

    @property
    def text(self) -> str:
        return ''.join(b.get('text', '') for b in self.echoed if b.get('type') == 'text').strip()


class Client(Protocol):
    """Sends one request of the Messages API and returns the model's turn, within ``timeout``
    seconds when it is given."""

    def send(self, request: Mapping[str, Any], timeout: float | None = None) -> Turn: ...


class _Again(Exception):
    """A failure that may pass if the request is sent again, with the error to report if it does
    not and how long the API asked to wait."""

    def __init__(self, error: ClaudeError, after: float | None = None) -> None:
        super().__init__(str(error))
        self.error = error
        self.after = after


class AnthropicClient:
    """The Messages API through the official SDK, streamed, with the SDK's own credentials. The
    SDK does not retry: Konstruct does, :data:`RETRIES` times within the time the request has, and
    counts each in the turn."""

    def __init__(self, *, timeout: float = REQUEST_SECONDS) -> None:
        try:
            import anthropic
        except ImportError as error:
            raise ClaudeUnavailable(INSTALL_HINT) from error
        self._sdk = anthropic
        self.timeout = timeout
        self.pause = 1.0
        """The first wait before a request is sent again; each wait doubles it."""
        try:
            self._client = anthropic.Anthropic(timeout=timeout, max_retries=0)
        except anthropic.AnthropicError as error:
            raise ClaudeUnavailable(f'no credentials for the Claude API: {_message(error)}') from error

    def send(self, request: Mapping[str, Any], timeout: float | None = None) -> Turn:
        budget = min(timeout, self.timeout) if timeout is not None else self.timeout
        deadline = time.monotonic() + budget
        retries = 0
        while True:
            left = deadline - time.monotonic()
            try:
                if left <= 0:
                    raise ClaudeError('the request ran out of the time the run has left')
                turn = self._send(request, left)
                turn.retries = retries
                return turn
            except _Again as again:
                wait = min(again.after if again.after is not None else self.pause * 2**retries, 60.0)
                if retries >= RETRIES or time.monotonic() + wait >= deadline:
                    raise again.error from again.__cause__
                retries += 1
                time.sleep(wait)

    def _send(self, request: Mapping[str, Any], timeout: float) -> Turn:
        sdk = self._sdk
        try:
            with self._client.beta.messages.stream(**request, timeout=timeout) as stream:
                message = stream.get_final_message()
            return Turn.of(message.to_dict())
        except ValueError as error:
            # The stream broke off inside a block's JSON: the turn is asked for again.
            raise _Again(ClaudeError(f'the response could not be read: {_message(error)}')) from error
        except TypeError as error:
            # The SDK finds no API key or profile only when it sends the request.
            if 'auth' in str(error).lower():
                raise ClaudeUnavailable(_NO_CREDENTIALS) from error
            raise
        except sdk.AuthenticationError as error:
            raise ClaudeUnavailable(f'{_NO_CREDENTIALS} ({_message(error)})') from error
        except sdk.PermissionDeniedError as error:
            raise ClaudeError(f'the API key may not use this model: {_message(error)}') from error
        except sdk.NotFoundError as error:
            raise ClaudeError(f'no such model: {request.get("model")} ({_message(error)})') from error
        except sdk.RateLimitError as error:
            raise _Again(
                ClaudeError(f'rate limited by the Claude API: {_message(error)}'), _retry_after(error)
            ) from error
        except sdk.BadRequestError as error:
            raise ClaudeError(f'the Claude API refused the request: {_message(error)}') from error
        except sdk.APIStatusError as error:
            failed = ClaudeError(f'the Claude API failed ({error.status_code}): {_message(error)}')
            if error.status_code >= 500 or error.status_code in (408, 409):
                raise _Again(failed, _retry_after(error)) from error
            raise failed from error
        except sdk.APIConnectionError as error:
            raise _Again(ClaudeError(f'could not reach the Claude API: {_message(error)}')) from error
        except sdk.AnthropicError as error:
            raise ClaudeError(f'the Claude API failed: {_message(error)}') from error


def _blocks(content: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{'type': 'text', 'text': content}] if isinstance(content, str) else content


def _retry_after(error: Any) -> float | None:
    """The wait the API asked for, in seconds, or None."""
    try:
        return max(0.0, float(error.response.headers.get('retry-after')))
    except (AttributeError, TypeError, ValueError):
        return None


_NO_CREDENTIALS = 'no credentials for the Claude API: set ANTHROPIC_API_KEY, or run `ant auth login`'


def _message(error: BaseException) -> str:
    # The SDK's messages carry the response's text, never the key; keep the first line.
    return (str(error).strip().splitlines() or [type(error).__name__])[0][:300]


class Replay:
    """Sends back recorded turns in order, and keeps each request it was sent: the client of the
    tests and the benchmark, with no network. A turn is a :class:`Turn`, a dict in its shape, or a
    function of the request that returns one."""

    def __init__(
        self, turns: Iterable[Turn | Mapping[str, Any] | Callable[[Mapping[str, Any]], Any]]
    ) -> None:
        self.turns = list(turns)
        self.requests: list[dict[str, Any]] = []
        self.timeouts: list[float | None] = []
        """The time each request was given."""

    def send(self, request: Mapping[str, Any], timeout: float | None = None) -> Turn:
        self.requests.append(json.loads(json.dumps(request)))
        self.timeouts.append(timeout)
        if not self.turns:
            raise ClaudeError('the recorded conversation has no more turns')
        turn = self.turns.pop(0)
        if callable(turn):
            turn = turn(request)
        return turn if isinstance(turn, Turn) else Turn.of(turn)


# Tools


@dataclass
class Tool:
    """A tool the model may call: its schema, and the function Konstruct runs for it."""

    name: str
    description: str
    schema: dict[str, Any]
    run: Callable[[dict[str, Any]], Any]

    def param(self) -> dict[str, Any]:
        return {
            'name': self.name,
            'description': self.description,
            'input_schema': self.schema,
            # The input streams as the model writes it; Konstruct checks it whole before running.
            'eager_input_streaming': True,
        }


class ToolInputError(ValueError):
    """A tool call whose input does not match the tool's schema."""


def validate(value: Any, schema: Mapping[str, Any], where: str = 'input') -> None:
    """Check ``value`` against the subset of JSON Schema the tools are written in: ``type``,
    ``properties``, ``required``, ``additionalProperties``, ``items``, ``enum``, ``minLength``,
    ``maxLength``, ``minimum``, ``maximum``, ``minItems`` and ``maxItems``.

    Raises:
        ToolInputError: With what does not match, and where.
    """
    kind = schema.get('type')
    checks: dict[str, Callable[[Any], bool]] = {
        'object': lambda v: isinstance(v, dict),
        'array': lambda v: isinstance(v, list),
        'string': lambda v: isinstance(v, str),
        'integer': lambda v: isinstance(v, int) and not isinstance(v, bool),
        'number': lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        'boolean': lambda v: isinstance(v, bool),
        'null': lambda v: v is None,
    }
    kinds = [kind] if isinstance(kind, str) else list(kind or [])
    if kinds and not any(checks[k](value) for k in kinds):
        raise ToolInputError(f'{where} must be {" or ".join(kinds)}, not {_type_name(value)}')
    if 'enum' in schema and value not in schema['enum']:
        raise ToolInputError(f'{where} must be one of {", ".join(map(str, schema["enum"]))}')
    if isinstance(value, str):
        if len(value) < schema.get('minLength', 0):
            raise ToolInputError(f'{where} must not be empty' if not value else f'{where} is too short')
        if 'maxLength' in schema and len(value) > schema['maxLength']:
            raise ToolInputError(f'{where} is longer than {schema["maxLength"]:,} characters')
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 'minimum' in schema and value < schema['minimum']:
            raise ToolInputError(f'{where} must be at least {schema["minimum"]}')
        if 'maximum' in schema and value > schema['maximum']:
            raise ToolInputError(f'{where} must be at most {schema["maximum"]}')
    if isinstance(value, list):
        if len(value) < schema.get('minItems', 0):
            raise ToolInputError(f'{where} needs at least {schema["minItems"]} items')
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            raise ToolInputError(f'{where} holds more than {schema["maxItems"]} items')
        for index, item in enumerate(value):
            validate(item, schema.get('items', {}), f'{where}[{index}]')
    if isinstance(value, dict):
        properties: Mapping[str, Any] = schema.get('properties', {})
        for name in schema.get('required', []):
            if name not in value:
                raise ToolInputError(f'{where} needs {name}')
        for name, item in value.items():
            if name in properties:
                validate(item, properties[name], f'{where}.{name}' if where != 'input' else name)
            elif schema.get('additionalProperties', True) is False:
                raise ToolInputError(f'{where} has no field {name}; the fields are {", ".join(properties)}')


def _type_name(value: Any) -> str:
    names = {dict: 'an object', list: 'a list', str: 'a string', bool: 'a boolean', type(None): 'null'}
    return names.get(type(value), 'a number' if isinstance(value, (int, float)) else type(value).__name__)


# Limits and usage


@dataclass
class Limits:
    """What one run may spend."""

    requests: int = 40
    """Requests to the model."""
    tool_calls: int = 120
    tokens: int = 3_000_000
    """Input and output tokens, all requests together, cache reads included."""
    seconds: float = 1200.0
    """Wall-clock time for the whole run, checked between requests and tool calls."""
    rounds: int = 3
    """Times an answer or a change the checks refused goes back to the model to be repaired."""
    result_chars: int = 40_000
    """The most characters of one tool result the model is sent; the rest is cut, and it is told."""


@dataclass
class Usage:
    """What a run spent, request by request."""

    requests: int = 0
    retries: int = 0
    """Requests sent again after a failure that may pass, not counted in :attr:`requests`."""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost: float | None = 0.0
    """An estimate in US dollars from the public list rates, or None for a model without one."""
    models: list[str] = field(default_factory=list)
    model_seconds: float = 0.0
    """Time spent waiting for the model."""
    tool_seconds: float = 0.0
    """Time spent running tools: Konstruct's own work."""

    def add(self, turn: Turn, model: str, seconds: float) -> None:
        self.requests += 1
        self.retries += turn.retries
        self.model_seconds += seconds
        usage = turn.usage
        # After a fallback, each attempt is reported with its own model.
        parts = [p for p in usage.get('iterations') or [] if isinstance(p, Mapping)] or [usage]
        for part in parts:
            name = str(part.get('model') or turn.model or model)
            fresh = int(part.get('input_tokens') or 0)
            out = int(part.get('output_tokens') or 0)
            read = int(part.get('cache_read_input_tokens') or 0)
            write = int(part.get('cache_creation_input_tokens') or 0)
            self.input_tokens += fresh
            self.output_tokens += out
            self.cache_read_tokens += read
            self.cache_write_tokens += write
            if name and name not in self.models:
                self.models.append(name)
            rate = RATES.get(name)
            if rate is None or self.cost is None:
                self.cost = None
                continue
            dollars = fresh * rate[0] + out * rate[1] + read * rate[2] + write * rate[0] * CACHE_WRITE
            self.cost += dollars / 1_000_000

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read_tokens + self.cache_write_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            'requests': self.requests,
            'retries': self.retries,
            'input_tokens': self.input_tokens,
            'output_tokens': self.output_tokens,
            'cache_read_tokens': self.cache_read_tokens,
            'cache_write_tokens': self.cache_write_tokens,
            'cost_usd': None if self.cost is None else round(self.cost, 4),
            'models': self.models,
            'model_seconds': round(self.model_seconds, 3),
            'tool_seconds': round(self.tool_seconds, 3),
        }


# The conversation


@dataclass
class Ending:
    """How a conversation ended."""

    status: str
    """``answered`` (the final text passed the check), ``unverified`` (the check still refused it
    when the repair rounds ran out), ``refused`` (the model declined), or ``stopped`` (a limit was
    reached or the model stopped without an answer)."""
    text: str = ''
    reason: str = ''


class Conversation:
    """One manual tool loop with the model.

    ``check`` reads each final answer: it returns None when the answer passes, or the feedback the
    model is sent to repair it, which takes one of :attr:`Limits.rounds`.
    """

    def __init__(
        self,
        client: Client,
        *,
        system: str,
        tools: Sequence[Tool],
        model: str = DEFAULT_MODEL,
        effort: str = DEFAULT_EFFORT,
        limits: Limits | None = None,
        fallback: bool = True,
        notice: str = '',
        scrub: Callable[[str], str] | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if effort not in EFFORTS:
            raise ValueError(f'effort must be one of {", ".join(EFFORTS)}')
        self.clock = clock
        """Where the loop reads the time, in seconds; a replayed run may fix it."""
        self.client = client
        self.system = system
        self.tools = {t.name: t for t in sorted(tools, key=lambda t: t.name)}
        self.model = model
        self.effort = effort
        self.limits = limits or Limits()
        self.fallback = fallback
        self.notice = notice
        self.scrub = scrub or (lambda text: text)
        self.messages: list[dict[str, Any]] = []
        self.usage = Usage()
        self.calls: list[dict[str, Any]] = []
        """Every tool call: its name, input, whether it failed and how long it took."""
        self.rounds = 0
        self._started = 0.0

    def request(self) -> dict[str, Any]:
        """The next request. The system prompt and the tools never change within a run and come
        first, so they are cached once; the conversation after them is cached as it grows."""
        params = [t.param() for t in self.tools.values()]
        if params:
            params[-1]['cache_control'] = {'type': 'ephemeral'}
        request: dict[str, Any] = {
            'model': self.model,
            'max_tokens': MAX_TOKENS,
            'system': [{'type': 'text', 'text': self.system, 'cache_control': {'type': 'ephemeral'}}],
            'tools': params,
            'tool_choice': {'type': 'auto'},
            'messages': self.messages,
            'thinking': {'type': 'adaptive'},
            'output_config': {'effort': self.effort},
            'cache_control': {'type': 'ephemeral'},
        }
        if self.fallback:
            request['betas'] = [FALLBACK_BETA]
            request['fallbacks'] = 'default'
        return request

    def run(self, prompt: str, check: Callable[[str], str | None]) -> Ending:
        """Ask ``prompt`` and go on until an answer passes ``check``, the model declines, or a
        limit is reached."""
        self._started = self.clock()
        self.messages.append({'role': 'user', 'content': prompt})
        while True:
            stop = self._over()
            if stop:
                return Ending('stopped', reason=stop)
            started = self.clock()
            left = self.limits.seconds - (started - self._started)
            turn = self.client.send(self.request(), timeout=min(REQUEST_SECONDS, left))
            self.usage.add(turn, self.model, self.clock() - started)
            if turn.stop_reason == 'refusal':
                details = turn.stop_details or {}
                why = details.get('explanation') or details.get('category') or 'no reason given'
                return Ending('refused', turn.text, f'the model declined: {why}')
            if turn.echoed:
                self.messages.append({'role': 'assistant', 'content': turn.echoed})
            if turn.stop_reason == 'pause_turn':
                continue
            if turn.stop_reason == 'tool_use' and turn.tool_uses:
                self._say(self._run_tools(turn.tool_uses))
                continue
            if turn.stop_reason == 'max_tokens':
                if not self._next_round():
                    return Ending('stopped', turn.text, 'the answer was cut off at the token limit')
                # A tool call cut off is answered, never run: every tool_use needs its result in
                # the next message, and its input may be incomplete.
                cut = [
                    {
                        'type': 'tool_result',
                        'tool_use_id': use.get('id', ''),
                        'content': 'The call was cut off at the output limit and not run.',
                        'is_error': True,
                    }
                    for use in turn.tool_uses
                ]
                self._say(
                    [
                        *cut,
                        {
                            'type': 'text',
                            'text': 'The reply was cut off at the output limit. Give the final answer, '
                            'shorter, or make one smaller tool call.',
                        },
                    ]
                )
                continue
            if not turn.text:
                return Ending('stopped', reason=f'the model stopped ({turn.stop_reason}) without an answer')
            feedback = check(turn.text)
            if feedback is None:
                return Ending('answered', turn.text)
            if not self._next_round():
                return Ending(
                    'unverified', turn.text, 'the checks still refused the answer after every round'
                )
            self._say(feedback)

    def _say(self, content: str | list[dict[str, Any]]) -> None:
        """Send ``content`` as the user's next message, joined to the last one when the model's
        turn between them was empty."""
        last = self.messages[-1] if self.messages else None
        if last is not None and last['role'] == 'user':
            last['content'] = [*_blocks(last['content']), *_blocks(content)]
            return
        self.messages.append({'role': 'user', 'content': content})

    def _next_round(self) -> bool:
        if self.rounds >= self.limits.rounds:
            return False
        self.rounds += 1
        return True

    def _over(self) -> str | None:
        limits, usage = self.limits, self.usage
        if usage.requests >= limits.requests:
            return f'the run reached its limit of {limits.requests} requests'
        if usage.tokens >= limits.tokens:
            return f'the run reached its limit of {limits.tokens:,} tokens'
        if self.clock() - self._started >= limits.seconds:
            return f'the run reached its limit of {limits.seconds:g} seconds'
        return None

    def _run_tools(self, uses: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        """Run each call of a turn and give their results in one list, in order."""
        results: list[dict[str, Any]] = []
        for use in uses:
            content, failed = self._call(use)
            block: dict[str, Any] = {
                'type': 'tool_result',
                'tool_use_id': use.get('id', ''),
                'content': content,
            }
            if failed:
                block['is_error'] = True
            results.append(block)
        return results

    def _call(self, use: Mapping[str, Any]) -> tuple[str, bool]:
        name = str(use.get('name', ''))
        given = use.get('input')
        record: dict[str, Any] = {'tool': name, 'input': given, 'error': None}
        self.calls.append(record)
        started = self.clock()
        try:
            if len(self.calls) > self.limits.tool_calls:
                raise ToolInputError(
                    f'the run reached its limit of {self.limits.tool_calls} tool calls: answer with what you have'
                )
            if self.clock() - self._started >= self.limits.seconds:
                raise ToolInputError('the run is out of time: answer with what you have')
            tool = self.tools.get(name)
            if tool is None:
                raise ToolInputError(f'no tool called {name}; the tools are {", ".join(self.tools)}')
            validate(given, tool.schema)
            assert isinstance(given, dict)
            output = tool.run(given)
            text = output if isinstance(output, str) else json.dumps(output, default=str, ensure_ascii=False)
            text = self.scrub(text)
            if len(text) > self.limits.result_chars:
                text = (
                    text[: self.limits.result_chars]
                    + f'\n[cut at {self.limits.result_chars:,} of {len(text):,} characters: ask for less]'
                )
            return text, False
        except Exception as error:  # every failure goes back to the model as the call's result
            record['error'] = self.scrub(str(error) or type(error).__name__)
            message = record['error']
            return (f'{self.notice}\n{message}' if self.notice else message), True
        finally:
            seconds = self.clock() - started
            record['seconds'] = round(seconds, 4)
            self.usage.tool_seconds += seconds
