"""The ``when`` conditions a policy may name (design 4.4).

Each condition is one check on a target's state. ``target`` is ``None`` when
the call names no target or one that is not in the facts; every condition is
false then.
"""
from __future__ import annotations

from typing import Callable

from .state import TargetState

# (state of the target or None, limits) -> holds. ``limits`` has the fields of
# ``policy.Limits``.
Condition = Callable[[TargetState | None, object], bool]


def _target_selected(target: TargetState | None, limits) -> bool:
    return target is not None and not target.deferred


def _has_spec(target: TargetState | None, limits) -> bool:
    return target is not None and target.spec_version > 0


def _rendered_current(target: TargetState | None, limits) -> bool:
    return target is not None and 0 < target.rendered_version == target.spec_version


def _validated_current(target: TargetState | None, limits) -> bool:
    return (target is not None
            and 0 < target.validated_version == target.rendered_version == target.spec_version)


def _under_attempt_limit(target: TargetState | None, limits) -> bool:
    return target is not None and target.runs < limits.runs_per_target


def _under_probe_limit(target: TargetState | None, limits) -> bool:
    return target is not None and target.probes < limits.probes_per_target


CONDITIONS: dict[str, Condition] = {
    "target_selected": _target_selected,
    "has_spec": _has_spec,
    "rendered_current": _rendered_current,
    "validated_current": _validated_current,
    "under_attempt_limit": _under_attempt_limit,
    "under_probe_limit": _under_probe_limit,
}


def unmet(names, target: TargetState | None, limits) -> tuple[str, ...]:
    """The conditions in ``names`` that do not hold, in the given order."""
    return tuple(name for name in names if not CONDITIONS[name](target, limits))
