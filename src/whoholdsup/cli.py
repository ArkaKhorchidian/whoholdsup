"""whoholdsup: who holds up your app? Reads your lockfile and shows who actually maintains your dependencies."""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from rich.console import Console, Group
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn
from rich.table import Table
from rich.text import Text

from . import __version__, lockfiles, registry
from .analyze import Result, analyze


def ago(ts: float | None, now: float) -> str:
    if not ts:
        return "never"
    days = (now - ts) / 86400
    if days < 1:
        return "today"
    if days < 60:
        return f"{days:.0f} days ago"
    if days < 365 * 2:
        return f"{days / 30.4:.0f} months ago"
    return f"{days / 365:.0f} years ago"


def bar(n: int, total: int, width: int = 28, style: str = "red") -> Text:
    w = 0 if not total else n / total * width
    full = int(w)
    t = Text("█" * full, style)
    if w - full >= 0.5 or (n and not full):
        t.append("▌", style)
    return t


def render(res: Result, console: Console, top: int = 10) -> None:
    now = res.now
    known = len(res.known)
    parts: list = []
    if not res.total:
        console.print("[yellow]No packages from npm or PyPI found in that lockfile.[/]")
        return
    head = Text.assemble((f"{res.single_share:.0%}", "bold red"), " of your ", (f"{known} dependencies", "bold"),
                         " are kept alive by ", ("one person", "bold red"), ".")
    parts.append(head)
    q = res.quarter()
    if res.people and res.people[0][1] >= 2:
        who, sole, _ = res.people[0]
        line = Text.assemble((who, "bold"), f" alone holds up {sole} of them")
        if q:
            line.append_text(Text.assemble(", and just ", (f"{q} {'person is' if q == 1 else 'people are'}", "bold"),
                                           f" the only {'maintainer' if q == 1 else 'maintainers'} of a quarter of"
                                           " your tree"))
        line.append(".")
        parts.append(line)
    parts.append(Text(""))

    stats = Table.grid(padding=(0, 2))
    stats.add_column(no_wrap=True)
    stats.add_column(no_wrap=True)
    stats.add_column(justify="right")
    stats.add_column(justify="right", style="dim")
    lines = [("One maintainer", res.single, known, "red"),
             (f"No release in {2}+ years", res.stale, res.total, "yellow"),
             ("Changed hands this year", res.changed_hands, res.total, "magenta"),
             ("Deprecated", res.deprecated, res.total, "bright_black")]
    for label, rows, base, style in lines:
        stats.add_row(label, bar(len(rows), base, style=style), str(len(rows)), f"{len(rows) / base:.0%}" if base else "")
    if res.missing:
        stats.add_row("Not on the public registry", Text(""), str(len(res.missing)), "")
    parts += [stats, Text("")]

    lb = res.load_bearing(top)
    if lb:
        t = Table(title="Load-bearing packages with one maintainer", title_justify="left", title_style="bold",
                  box=None, header_style="dim", padding=(0, 2), expand=True)
        t.add_column("Package", no_wrap=True)
        t.add_column("Maintainer", no_wrap=True)
        t.add_column("Last release", no_wrap=True)
        t.add_column("Needed by", justify="right", no_wrap=True)
        t.add_column("", ratio=1)
        for r in lb:
            flags = []
            if r.dep.direct:
                flags.append(("direct", "cyan"))
            if r.stale(now):
                flags.append(("stale", "yellow"))
            if r.info.deprecated:
                flags.append(("deprecated", "bright_black"))
            if r.changed_hands:
                flags.append(("new publisher", "magenta"))
            flag_text = Text(" ").join(Text(f, s) for f, s in flags) if flags else Text("")
            t.add_row(Text(r.dep.name, "bold"), r.info.maintainers[0],
                      Text(ago(r.info.last_release, now), "yellow" if r.stale(now) else ""),
                      f"{r.dependents} pkgs" if r.dependents else Text("—", "dim"), flag_text)
        parts += [t, Text("")]

    if res.people:
        p = Table(title="The people holding it up", title_justify="left", title_style="bold", box=None,
                  header_style="dim", padding=(0, 2))
        p.add_column("Person", no_wrap=True)
        p.add_column("Sole maintainer of", justify="right")
        p.add_column("Helps maintain", justify="right", style="dim")
        for person, sole, total in res.people[:5]:
            p.add_row(Text(person, "bold"), f"{sole} pkgs", f"{total}")
        parts += [p, Text("")]

    if res.changed_hands:
        parts.append(Text.assemble(("Changed hands in the last year", "bold"),
                                   ("  usually a normal handover, but it's how the xz backdoor started", "dim")))
        g = Table.grid(padding=(0, 2))
        g.add_column(no_wrap=True)
        g.add_column(no_wrap=True)
        g.add_column(ratio=1)
        ch = sorted(res.changed_hands, key=lambda r: (-r.dependents, r.dep.name))
        for r in ch[:5]:
            before = ", ".join(r.info.previous_publishers[:3]) + (" …" if len(r.info.previous_publishers) > 3 else "")
            g.add_row(Text(r.dep.name, "bold"),
                      Text.assemble(("now ", "dim"), (r.info.new_publisher or "?", "magenta"),
                                    (f" since {time.strftime('%b %Y', time.gmtime(r.info.new_publisher_since))}", "dim")),
                      Text(f"before: {before}", "dim"))
        if len(ch) > 5:
            g.add_row(Text(f"+ {len(ch) - 5} more", "dim"), "", "")
        parts += [g, Text("")]

    notes = []
    if res.unknown:
        notes.append(f"{res.unknown} packages didn't say who maintains them")
    if res.errors:
        notes.append(f"{res.errors} lookups failed")
    if res.missing:
        names = ", ".join(r.dep.name for r in res.missing[:4]) + (" …" if len(res.missing) > 4 else "")
        notes.append(f"not on the public registry (private, or removed): {names}")
    if notes:
        parts.append(Text("Note: " + "; ".join(notes) + ".", "dim"))
    while parts and isinstance(parts[-1], Text) and not parts[-1].plain:
        parts.pop()
    title = f"[bold]Who holds up your app?[/]  [dim]{', '.join(res.sources)}[/]"
    console.print(Panel(Group(*parts), title=title, border_style="red" if res.single_share >= 0.5 else "yellow",
                        padding=(1, 2)))
    console.print(Text("  Share: ", "dim") + Text(res.share(), "italic"))
    console.print()


def to_json(res: Result) -> dict:
    def row(r):
        return {"name": r.dep.name, "ecosystem": r.dep.ecosystem, "version": r.dep.version, "direct": r.dep.direct,
                "dependents": r.dependents, "single_maintainer": r.single, "stale": r.stale(res.now),
                "changed_hands": r.changed_hands, **{k: v for k, v in asdict(r.info).items() if k not in ("ecosystem", "name")}}
    return {"sources": res.sources, "total": res.total, "single_maintainer_share": res.single_share,
            "bus_factor": res.bus_factor, "bus_people": res.bus_people,
            "people": [{"name": p, "sole": s, "total": t} for p, s, t in res.people],
            "packages": [row(r) for r in res.rows], "missing": [r.dep.name for r in res.missing], "errors": res.errors}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="whoholdsup", description="Who holds up your app? Reads your lockfile and shows "
                                 "how many dependencies are kept alive by one person, untouched for years, or recently "
                                 "changed hands.")
    ap.add_argument("path", nargs="*", default=["."], help="project folder or lockfile(s) (default: current folder)")
    ap.add_argument("--json", action="store_true", help="print the full analysis as JSON")
    ap.add_argument("--top", type=int, default=10, help="rows in each table (default 10)")
    ap.add_argument("--direct", action="store_true", help="only look at packages you depend on directly")
    ap.add_argument("--no-cache", action="store_true", help="ignore the one-day cache of registry lookups")
    ap.add_argument("-V", "--version", action="version", version=f"whoholdsup {__version__}")
    a = ap.parse_args(argv)

    console = Console(stderr=a.json)
    files: list[Path] = []
    for p in a.path:
        found = lockfiles.find(Path(p))
        if not found and Path(p).exists():
            console.print(f"[yellow]No lockfile in {p}.[/] Looking for: {', '.join(lockfiles.LOCKFILES)}")
        files += found
    if not files:
        return 2
    trees = []
    for f in files:
        try:
            trees.append(lockfiles.load(f))
        except (ValueError, OSError, KeyError) as e:
            console.print(f"[yellow]Couldn't read {f}: {e}[/]")
    if a.direct:
        for t in trees:
            t.deps = {n: d for n, d in t.deps.items() if d.direct}
    keys = sorted({d.key for t in trees for d in t.deps.values()})

    with Progress(TextColumn("[dim]Asking npm and PyPI who maintains what"), BarColumn(), MofNCompleteColumn(),
                  console=console, transient=True, disable=not console.is_terminal) as prog:
        task = prog.add_task("", total=len(keys))
        infos = registry.lookup_all(keys, use_cache=not a.no_cache,
                                    progress=lambda done, total: prog.update(task, completed=done))
    res = analyze(trees, infos)
    if a.json:
        print(json.dumps(to_json(res), indent=2))
    else:
        render(res, console, a.top)
    return 0


if __name__ == "__main__":
    sys.exit(main())
