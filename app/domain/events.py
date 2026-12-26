"""Typed domain events parsed from miner logs.

Events are tuple-compatible for persistence/applying and for backwards
compatibility with existing callers and tests.
"""
from typing import Literal, NamedTuple

# (id, title, cost, enabled) or
# (id, title, cost, enabled, paused, in_stock)
RewardEntry = tuple


class SnapshotEvent(NamedTuple):
    kind: Literal['snapshot']
    channel_id: str
    login: str
    balance: int
    rewards: list[RewardEntry]
    stamp: str | None


class BalanceEvent(NamedTuple):
    kind: Literal['balance']
    channel_id: str
    balance: int
    stamp: str | None


LogEvent = SnapshotEvent | BalanceEvent
