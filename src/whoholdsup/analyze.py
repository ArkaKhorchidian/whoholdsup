"""Who actually holds up your dependency tree?"""
from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field

from .lockfiles import Dep, Tree
from .registry import Info, is_bot

STALE_YEARS = 2


@dataclass
class Row:
    dep: Dep
    info: Info
    dependents: int = 0  # packages in your tree that need this one

    @property
    def single(self) -> bool:
        m = self.info.maintainers or []
        return len(m) == 1 and not is_bot(m[0])  # an org's release account isn't one person

    def stale(self, now: float) -> bool:
        return bool(self.info.last_release) and now - self.info.last_release > STALE_YEARS * 365 * 86400

    @property
    def changed_hands(self) -> bool:
        return bool(self.info.new_publisher)


@dataclass
class Result:
    sources: list[str]
    rows: list[Row]
    now: float
    errors: int = 0
    unknown: int = 0  # couldn't see maintainers
    missing: list[Row] = field(default_factory=list)  # not on the public registry
    people: list[tuple[str, int, int]] = field(default_factory=list)  # (person, sole-maintained, total)
    bus_factor: int | None = None  # people whose departure would orphan half the tree
    bus_people: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.rows)

    @property
    def known(self) -> list[Row]:
        return [r for r in self.rows if r.info.maintainers]

    @property
    def single(self) -> list[Row]:
        return [r for r in self.rows if r.single]

    @property
    def stale(self) -> list[Row]:
        return [r for r in self.rows if r.stale(self.now)]

    @property
    def changed_hands(self) -> list[Row]:
        return [r for r in self.rows if r.changed_hands]

    @property
    def deprecated(self) -> list[Row]:
        return [r for r in self.rows if r.info.deprecated]

    @property
    def single_share(self) -> float:
        return len(self.single) / len(self.known) if self.known else 0.0

    def load_bearing(self, n: int = 10) -> list[Row]:
        """Single-maintainer packages that the most other packages in your tree rely on."""
        return sorted(self.single, key=lambda r: (-r.dependents, -int(r.dep.direct), r.dep.name))[:n]

    def share(self) -> str:
        known = len(self.known)
        if not known:
            return "Who holds up your app? uvx whoholdsup"
        pct = len(self.single) / known
        s = f"{pct:.0%} of my {known} dependencies are kept alive by one person."
        if self.people and self.people[0][1] >= 3:
            s += f" {self.people[0][0]} alone holds up {self.people[0][1]} of them."
        return s + " Who holds up yours? uvx whoholdsup"

    def quarter(self) -> int | None:
        """Fewest people who are, between them, the only maintainer of a quarter of your tree."""
        need, got = 0.25 * len(self.known), 0
        for i, (_, sole, _) in enumerate(self.people, 1):
            got += sole
            if got >= need:
                return i
        return None


def bus_factor(rows: list[Row], share: float = 0.5) -> tuple[int | None, list[str]]:
    """Greedy: keep removing the person whose departure orphans the most packages, until `share` have nobody left."""
    known = [r.info.maintainers for r in rows if r.info.maintainers]
    if not known:
        return None, []
    # packages backed by an organisation or its release automation can't be orphaned by people leaving
    pkgs = [set(m) for m in known if not any(is_bot(x) for x in m)]
    remaining = [len(p) for p in pkgs]
    of: dict[str, list[int]] = {}
    for i, p in enumerate(pkgs):
        for m in p:
            of.setdefault(m, []).append(i)
    target, orphaned, order = share * len(known), 0, []
    alive = set(of)
    while orphaned < target and alive:
        # most packages orphaned right now; tie-break on how many packages they touch at all
        best = max(alive, key=lambda m: (sum(1 for i in of[m] if remaining[i] == 1), len(of[m]), m))
        alive.discard(best)
        order.append(best)
        for i in of[best]:
            remaining[i] -= 1
            if remaining[i] == 0:
                orphaned += 1
    return (len(order), order) if orphaned >= target else (None, order)


def analyze(trees: list[Tree], infos: dict[tuple[str, str], Info], now: float | None = None) -> Result:
    now = now or time.time()
    rows: list[Row] = []
    res = Result([t.source for t in trees], rows, now)
    for t in trees:
        dependents = t.dependents()
        for d in t.deps.values():
            info = infos.get(d.key)
            if info is None or info.error:
                res.errors += 1
                continue
            r = Row(d, info, dependents.get(d.name, 0))
            if not info.found:
                res.missing.append(r)
                continue
            if info.maintainers is None:
                res.unknown += 1
            rows.append(r)

    sole, total = Counter(), Counter()
    for r in rows:
        for m in r.info.maintainers or []:
            if not is_bot(m):
                total[m] += 1
        if r.single:
            sole[r.info.maintainers[0]] += 1
    res.people = sorted(((p, sole[p], total[p]) for p in total), key=lambda x: (-x[1], -x[2], x[0]))
    res.bus_factor, res.bus_people = bus_factor(rows) if len(rows) <= 5000 else (None, [])
    return res
