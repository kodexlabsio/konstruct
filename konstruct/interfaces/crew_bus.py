"""The crew's plumbing: the typed messages its agents send each other, the bus that orders and
records them, the budget they share, and each agent's manual tool loop, the
:class:`konstruct.interfaces.claude.Conversation` of ``ask`` and ``agent`` spending from the
shared budget.

Everything here is deterministic given the model's turns: ids are sequence numbers, tools run in
the order the model called them, and time comes from a clock the caller may fix. A run is
replayed by sending back the turns it recorded (:class:`konstruct.interfaces.claude.Replay`), and
gives the same transcript.

The loop follows the Messages API's rules for tools: each tool input is checked against the tool's
schema before it runs; a turn cut off at the output limit or refused by the model runs none of its
tools, and every ``tool_use`` of a turn sent back is answered by a ``tool_result``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from konstruct.interfaces.claude import (
    DEFAULT_MODEL,
    MAX_TOKENS,
    RATES,
    Client,
    Conversation,
    Ending,
    Limits,
    Tool,
    Turn,
    Usage,
)

__all__ = ['Agent', 'Budget', 'BudgetExceeded', 'Bus', 'Ending', 'Message', 'Spend']

KINDS = ('request', 'event', 'memory', 'task', 'report', 'audit', 'briefing', 'stop')
"""The kinds of message on the bus."""


@dataclass(frozen=True)
class Message:
    """One message between the crew's agents, in the order the bus took it."""

    seq: int
    kind: str
    sender: str
    recipient: str
    text: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            'seq': self.seq,
            'kind': self.kind,
            'sender': self.sender,
            'recipient': self.recipient,
            'text': self.text,
            'data': self.data,
        }


class Bus:
    """Carries messages between agents and keeps them, in order. ``scrub`` takes secrets and
    private paths out of every message before it is kept."""

    def __init__(self, scrub: Callable[[str], str] | None = None) -> None:
        self.messages: list[Message] = []
        self.scrub = scrub or (lambda text: text)

    def send(
        self, kind: str, sender: str, recipient: str, text: str, data: Mapping[str, Any] | None = None
    ) -> Message:
        if kind not in KINDS:
            raise ValueError(f'a message is one of {", ".join(KINDS)}')
        cleaned = json.loads(self.scrub(json.dumps(dict(data or {}), default=str, ensure_ascii=False)))
        message = Message(len(self.messages) + 1, kind, sender, recipient, self.scrub(text), cleaned)
        self.messages.append(message)
        return message

    def to_list(self) -> list[dict[str, Any]]:
        return [m.to_dict() for m in self.messages]


class BudgetExceeded(Exception):
    """A bound of the run's budget was reached."""


@dataclass
class Budget:
    """What one crew run may spend, all agents together."""

    requests: int = 60
    """Requests to the model."""
    tool_calls: int = 200
    tokens: int = 4_000_000
    """Input and output tokens, cache reads and writes included."""
    dollars: float = 20.0
    """The estimated cost, in US dollars, from the public list rates. A request is sent only while
    the cost so far and the most the request may cost, its whole output, stay within it."""
    seconds: float = 1800.0
    """Wall-clock time for the whole run."""
    files: int = 20
    """Files the crew writes: the briefing, crew.json, a patch and its description, memory items."""
    delegations: int = 12
    """Tasks the Lead hands to the other agents."""
    rounds: int = 3
    """Times one agent's answer goes back to it to be repaired."""
    result_chars: int = 40_000
    """The most characters of one tool result an agent is sent."""

    def to_dict(self) -> dict[str, Any]:
        return {
            'requests': self.requests,
            'tool_calls': self.tool_calls,
            'tokens': self.tokens,
            'dollars': self.dollars,
            'seconds': self.seconds,
            'files': self.files,
            'delegations': self.delegations,
            'rounds': self.rounds,
        }


class Spend:
    """What a run has spent against its :class:`Budget`, for ``model``, whose rate must be known."""

    def __init__(self, budget: Budget, clock: Callable[[], float], model: str = DEFAULT_MODEL) -> None:
        rate = RATES.get(model)
        if rate is None:
            raise ValueError(
                f'{model} has no known rate, so the budget of ${budget.dollars:g} could not be kept'
            )
        self.budget = budget
        self.clock = clock
        self.reserve = MAX_TOKENS * rate[1] / 1_000_000
        """The most the next request may cost: a turn that writes all the output it may."""
        self.started = clock()
        self.usage = Usage()
        self.tool_calls = 0
        self.files = 0
        self.delegations = 0
        self.stopped: str | None = None

    def elapsed(self) -> float:
        return self.clock() - self.started

    def over(self) -> str | None:
        """Why the run may spend no more, or None."""
        budget, usage = self.budget, self.usage
        if self.stopped:
            return self.stopped
        reason = None
        if usage.requests >= budget.requests:
            reason = f'the run reached its budget of {budget.requests} requests'
        elif usage.tokens >= budget.tokens:
            reason = f'the run reached its budget of {budget.tokens:,} tokens'
        elif usage.cost is None:
            unknown = ', '.join(m for m in usage.models if m not in RATES) or 'a model'
            reason = (
                f'the cost of {unknown} is not known, so the budget of ${budget.dollars:g} cannot be kept'
            )
        elif usage.cost + self.reserve > budget.dollars:
            reason = f'the next request could take the run past its budget of ${budget.dollars:g}'
        elif self.elapsed() >= budget.seconds:
            reason = f'the run reached its budget of {budget.seconds:g} seconds'
        if reason:
            self.stopped = reason
        return reason

    def tool(self) -> None:
        if self.tool_calls >= self.budget.tool_calls:
            raise BudgetExceeded(f'the run reached its budget of {self.budget.tool_calls} tool calls')
        if self.elapsed() >= self.budget.seconds:
            raise BudgetExceeded(f'the run reached its budget of {self.budget.seconds:g} seconds')
        self.tool_calls += 1

    def file(self, count: int = 1) -> None:
        if self.files + count > self.budget.files:
            raise BudgetExceeded(f'the run reached its budget of {self.budget.files} files written')
        self.files += count

    def delegate(self) -> None:
        if self.delegations >= self.budget.delegations:
            raise BudgetExceeded(f'the run reached its budget of {self.budget.delegations} delegations')
        self.delegations += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.usage.to_dict(),
            'tokens': self.usage.tokens,
            'tool_calls': self.tool_calls,
            'files': self.files,
            'delegations': self.delegations,
            'stopped': self.stopped,
        }


class _Recorded:
    """A client that hands each turn to ``record`` with the role it was sent for."""

    def __init__(self, client: Client, role: str, record: Callable[[str, Turn], None] | None) -> None:
        self.client = client
        self.role = role
        self.record = record

    def send(self, request: Mapping[str, Any], timeout: float | None = None) -> Turn:
        turn = self.client.send(request, timeout=timeout)
        if self.record is not None:
            self.record(self.role, turn)
        return turn


class Agent(Conversation):
    """One member of the crew: a role prompt, a restricted set of tools, and the manual tool loop of
    :class:`konstruct.interfaces.claude.Conversation`, spending from the run's shared
    :class:`Spend` and reading time from its clock."""

    def __init__(
        self,
        role: str,
        client: Client,
        *,
        system: str,
        tools: Sequence[Tool],
        spend: Spend,
        model: str = DEFAULT_MODEL,
        effort: str = 'high',
        fallback: bool = True,
        notice: str = '',
        scrub: Callable[[str], str] | None = None,
        record: Callable[[str, Turn], None] | None = None,
    ) -> None:
        budget = spend.budget
        super().__init__(
            _Recorded(client, role, record),
            system=system,
            tools=tools,
            model=model,
            effort=effort,
            limits=Limits(
                requests=budget.requests,
                tool_calls=budget.tool_calls,
                tokens=budget.tokens,
                seconds=budget.seconds,
                rounds=budget.rounds,
                result_chars=budget.result_chars,
            ),
            fallback=fallback,
            notice=notice,
            scrub=scrub,
            clock=spend.clock,
        )
        self.role = role
        self.spend = spend
        self.usage = spend.usage

    def run(self, prompt: str, check: Callable[[str], str | None] | None = None) -> Ending:
        """Send ``prompt`` and go on until the agent ends its turn with text that passes ``check``
        (which returns None, or the feedback for another round), the model declines, or the
        budget is spent."""
        # The agent has what the run has left, not a time of its own.
        self.limits.seconds = max(0.0, self.spend.budget.seconds - self.spend.elapsed())
        return super().run(prompt, check or (lambda text: None))

    def _over(self) -> str | None:
        return self.spend.over()

    def _call(self, use: Mapping[str, Any]) -> tuple[str, bool]:
        try:
            self.spend.tool()
        except BudgetExceeded as error:
            self.calls.append(
                {
                    'agent': self.role,
                    'tool': str(use.get('name', '')),
                    'input': use.get('input'),
                    'error': str(error),
                }
            )
            return f'{error}: end your turn now with what you have', True
        content, failed = super()._call(use)
        self.calls[-1]['agent'] = self.role
        return content, failed


def now() -> float:
    """The default clock."""
    return time.perf_counter()
