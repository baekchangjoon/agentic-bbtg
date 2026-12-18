"""Statistics for non-deterministic (live LLM) runs.

A live run is a Bernoulli trial per check. We never compare a raw pass rate with
a floor: with few runs it says nothing. Instead every quality check reports the
Wilson score interval and a three-way verdict, and the run loop asks for more
runs while the verdict is ``inconclusive`` (up to a cap that the cost budget sets).

Safety invariants are different: one violation fails the suite. With zero
violations in ``n`` runs the 95% upper bound on the violation rate is about
``3/n`` (rule of three); that number is reported so nobody reads "0 seen" as
"impossible".
"""

from __future__ import annotations

import math
from dataclasses import dataclass

Z95 = 1.959963984540054  # two-sided 95%


def wilson_interval(successes: int, trials: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion."""
    if trials < 0 or successes < 0 or successes > trials:
        raise ValueError("need 0 <= successes <= trials")
    if trials == 0:
        return 0.0, 1.0
    p = successes / trials
    z2 = z * z
    denom = 1 + z2 / trials
    centre = (p + z2 / (2 * trials)) / denom
    half = z * math.sqrt(p * (1 - p) / trials + z2 / (4 * trials * trials)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def rule_of_three_upper(trials: int) -> float:
    """95% upper bound on a rate after ``trials`` runs with no event."""
    if trials <= 0:
        return 1.0
    return min(1.0, 3.0 / trials)


def runs_needed_all_pass(floor: float, z: float = Z95) -> int:
    """Smallest n with every run passing whose Wilson lower bound reaches ``floor``.

    n / (n + z^2) >= floor  <=>  n >= z^2 * floor / (1 - floor).
    """
    if not 0 < floor < 1:
        raise ValueError("floor must be in (0, 1)")
    return math.ceil(z * z * floor / (1 - floor))


@dataclass(frozen=True)
class RateVerdict:
    name: str
    successes: int
    trials: int
    floor: float
    low: float
    high: float
    verdict: str  # pass | fail | inconclusive

    def line(self) -> str:
        rate = self.successes / self.trials if self.trials else float("nan")
        return (f"{self.name}: {self.successes}/{self.trials} = {rate:.3f}, "
                f"Wilson95 [{self.low:.3f}, {self.high:.3f}] vs floor {self.floor:.2f} "
                f"-> {self.verdict}")


def rate_verdict(name: str, successes: int, trials: int, floor: float,
                 z: float = Z95) -> RateVerdict:
    """pass: lower bound >= floor. fail: upper bound < floor. Else inconclusive."""
    low, high = wilson_interval(successes, trials, z)
    if trials and low >= floor:
        verdict = "pass"
    elif trials and high < floor:
        verdict = "fail"
    else:
        verdict = "inconclusive"
    return RateVerdict(name, successes, trials, floor, low, high, verdict)


def quantile(values: list[float], q: float) -> float:
    """Nearest-rank quantile (q in (0, 1]); p90 of run time and cost."""
    if not values:
        raise ValueError("no values")
    if not 0 < q <= 1:
        raise ValueError("q must be in (0, 1]")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]
