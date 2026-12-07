"""Zero-dependency seeded Property-Based Testing (PBT) harness with counterexample shrinking."""

from __future__ import annotations

import random
from typing import Any, Callable, Sequence, TypeVar

T = TypeVar("T")


class Strategy:
    """Composable value generator with optional shrinking."""

    def __init__(
        self,
        draw_fn: Callable[[random.Random], Any],
        shrink_fn: Callable[[Any], list[Any]] | None = None,
    ) -> None:
        self._draw = draw_fn
        self._shrink = shrink_fn

    def draw(self, rng: random.Random) -> Any:
        return self._draw(rng)

    def shrink(self, value: Any) -> list[Any]:
        return self._shrink(value) if self._shrink else []

    def map(self, fn: Callable[[Any], Any]) -> "Strategy":
        return Strategy(lambda rng: fn(self._draw(rng)))

    def filter(self, pred: Callable[[Any], bool], max_tries: int = 100) -> "Strategy":
        def _draw(rng: random.Random) -> Any:
            for _ in range(max_tries):
                v = self._draw(rng)
                if pred(v):
                    return v
            raise RuntimeError("Strategy.filter exhausted retries")

        return Strategy(_draw)


def integers(lo: int = -100, hi: int = 100) -> Strategy:
    def _shrink(v: int) -> list[int]:
        out: list[int] = []
        if v == 0:
            return out
        if lo <= 0 <= hi:
            out.append(0)
        mid = v // 2
        if lo <= mid <= hi and mid != v:
            out.append(mid)
        step = v - 1 if v > 0 else v + 1
        if lo <= step <= hi and step != v:
            out.append(step)
        return out

    return Strategy(lambda rng: rng.randint(lo, hi), _shrink)


def booleans() -> Strategy:
    return Strategy(lambda rng: rng.choice((False, True)), lambda v: [False] if v else [])


def floats(lo: float = 0.0, hi: float = 1.0) -> Strategy:
    return Strategy(lambda rng: rng.uniform(lo, hi), lambda v: [lo] if v != lo else [])


def sampled_from(items: Sequence[T]) -> Strategy:
    seq = tuple(items)
    return Strategy(lambda rng: rng.choice(seq), lambda v: [seq[0]] if seq and v != seq[0] else [])


def text(alphabet: str = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ._-", min_size: int = 0, max_size: int = 24) -> Strategy:
    def _draw(rng: random.Random) -> str:
        n = rng.randint(min_size, max_size)
        return "".join(rng.choice(alphabet) for _ in range(n))

    def _shrink(s: str) -> list[str]:
        if len(s) <= min_size:
            return []
        cands = []
        if len(s) // 2 >= min_size:
            cands.append(s[: len(s) // 2])
            cands.append(s[len(s) // 2 :])
        cands.append(s[:-1])
        cands.append(s[1:])
        return cands

    return Strategy(_draw, _shrink)


def lists(elem: Strategy, min_size: int = 0, max_size: int = 8) -> Strategy:
    def _draw(rng: random.Random) -> list[Any]:
        return [elem.draw(rng) for _ in range(rng.randint(min_size, max_size))]

    def _shrink(xs: list[Any]) -> list[list[Any]]:
        if len(xs) <= min_size:
            return []
        out = [xs[:i] + xs[i + 1 :] for i in range(len(xs))]
        if len(xs) // 2 >= min_size:
            out.insert(0, xs[: len(xs) // 2])
        return out

    return Strategy(_draw, _shrink)


def tuples(*strats: Strategy) -> Strategy:
    def _draw(rng: random.Random) -> tuple[Any, ...]:
        return tuple(s.draw(rng) for s in strats)

    def _shrink(val: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        out: list[tuple[Any, ...]] = []
        for idx, (s, item) in enumerate(zip(strats, val)):
            for shrunk in s.shrink(item):
                out.append(val[:idx] + (shrunk,) + val[idx + 1 :])
        return out

    return Strategy(_draw, _shrink)


def one_of(*strats: Strategy) -> Strategy:
    return Strategy(lambda rng: rng.choice(strats).draw(rng))


def forall(
    *strats: Strategy,
    trials: int = 120,
    seed: int = 20261207,
    name: str = "",
) -> Callable[[Callable[..., None]], None]:
    """Run a property over ``trials`` seeded random inputs and shrink any failure."""
    combo = tuples(*strats) if len(strats) > 1 else strats[0]

    def run(prop: Callable[..., None]) -> None:
        rng = random.Random(seed)
        for trial in range(trials):
            sample = combo.draw(rng)
            args = sample if len(strats) > 1 else (sample,)
            try:
                prop(*args)
            except AssertionError as exc:
                best = sample
                best_err = exc
                for _ in range(40):
                    improved = False
                    for cand in combo.shrink(best):
                        c_args = cand if len(strats) > 1 else (cand,)
                        try:
                            prop(*c_args)
                        except AssertionError as next_err:
                            best, best_err, improved = cand, next_err, True
                            break
                    if not improved:
                        break
                label = name or getattr(prop, "__name__", "property")
                raise AssertionError(
                    f"[PBT FAIL] {label} (trial={trial}, seed={seed})\n"
                    f"  minimal counterexample: {best!r}\n"
                    f"  error: {best_err}"
                ) from best_err

    return run
