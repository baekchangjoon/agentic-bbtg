"""Notification channels. A channel is one Notifier plus one register_channel call."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol


@dataclass
class NotifyResult:
    ok: bool
    detail: str


class Notifier(Protocol):
    def send(self, title: str, body: str, context: dict) -> NotifyResult: ...


_CHANNELS: dict[str, Callable[[dict], Notifier]] = {}


def register_channel(name: str, factory: Callable[[dict], Notifier]) -> None:
    _CHANNELS[name] = factory


def get_notifier(policy) -> Notifier:
    import harness.notify  # noqa: F401  (registers the built-in channels)

    factory = _CHANNELS.get(policy.notify_channel)
    if factory is None:
        known = ", ".join(sorted(_CHANNELS))
        raise ValueError(f"unknown notify.channel: {policy.notify_channel}. known: {known}")
    return factory(policy.notify_options)
