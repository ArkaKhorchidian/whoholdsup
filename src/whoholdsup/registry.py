"""Ask npm and PyPI who maintains each package and when it last shipped. Results are cached for a day."""
from __future__ import annotations

import gzip
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xmlrpc.client
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

NPM = "https://registry.npmjs.org"
PYPI = "https://pypi.org"
UA = {"User-Agent": "whoholdsup (+https://github.com/ArkaKhorchidian/whoholdsup)", "Accept-Encoding": "gzip"}
CACHE_TTL = 24 * 3600
YEAR = 365 * 86400


@dataclass
class Info:
    ecosystem: str
    name: str
    found: bool = True
    maintainers: list[str] | None = None  # None = couldn't tell
    first_release: float | None = None  # unix time
    last_release: float | None = None
    latest: str = ""
    releases: int = 0
    deprecated: str | None = None
    # someone who had never published this package before took over all publishing in the last year
    new_publisher: str | None = None
    new_publisher_since: float | None = None
    previous_publishers: list[str] = field(default_factory=list)
    error: str | None = None


def cache_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "whoholdsup"


def _get(url: str, timeout: float = 30) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        if r.headers.get("Content-Encoding") == "gzip" or data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        return data


def _ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# npm
# ---------------------------------------------------------------------------
BOT = re.compile(r"github[- ]?actions|npm-oidc|oidc|-bot$|^bot-|\[bot\]|automation|^ci$|semantic-release", re.I)


# accounts that belong to an organisation's automation, not one human
ORG_ACCOUNTS = {"types", "npm", "microsoft1es", "google-wombot", "angular", "vercel-release-bot", "nextjs-bot",
                "react-bot", "aws-sdk-bot", "denobot", "renovate-bot", "dependabot"}


def is_bot(publisher: str) -> bool:
    """Trusted publishing from CI or an org's release account shows up as a 'publisher' too; that's not a person."""
    return publisher.startswith("org:") or bool(BOT.search(publisher)) or publisher.lower() in ORG_ACCOUNTS


def npm_info(doc: dict, name: str, now: float | None = None) -> Info:
    now = now or time.time()
    info = Info("npm", name)
    info.maintainers = sorted({m.get("name") or m.get("email", "?") for m in doc.get("maintainers") or []}) or None
    times = {v: _ts(t) for v, t in (doc.get("time") or {}).items() if v not in ("created", "modified")}
    versions = doc.get("versions") or {}
    dated = sorted(((t, v) for v, t in times.items() if t and v in versions), key=lambda x: x[0])
    info.releases = len(dated)
    if dated:
        info.first_release, info.last_release = dated[0][0], dated[-1][0]
    info.latest = (doc.get("dist-tags") or {}).get("latest", dated[-1][1] if dated else "")
    latest = versions.get(info.latest) or {}
    if latest.get("deprecated"):
        info.deprecated = str(latest["deprecated"])[:200]

    # who has been pressing "publish"? (the xz pattern: a newcomer takes over releases)
    def publisher(v):
        u = versions[v].get("_npmUser") or {}
        return u.get("name") if isinstance(u, dict) else None

    def people(v):  # everyone listed as a maintainer on that version
        return {m.get("name") for m in versions[v].get("maintainers") or [] if isinstance(m, dict) and m.get("name")}

    before = [(t, v) for t, v in dated if t < now - YEAR]
    recent = [(t, v) for t, v in dated if t >= now - YEAR]
    old_pubs = {p for _, v in before if (p := publisher(v)) and not is_bot(p)}
    old_people = old_pubs.union(*(people(v) for _, v in before)) if before else set()
    new_pubs = [(t, p) for t, v in recent if (p := publisher(v)) and not is_bot(p)]
    if old_pubs and new_pubs and not ({p for _, p in new_pubs} & old_people):
        t, p = new_pubs[0]
        info.new_publisher, info.new_publisher_since = p, t
        info.previous_publishers = sorted(old_pubs)
    return info


def fetch_npm(name: str) -> Info:
    # scoped names keep their "@" and encode the slash: @scope%2Fpkg
    url = f"{NPM}/@{urllib.parse.quote(name[1:], safe='')}" if name.startswith("@") else \
        f"{NPM}/{urllib.parse.quote(name, safe='')}"
    try:
        doc = json.loads(_get(url))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return Info("npm", name, found=False)
        return Info("npm", name, error=f"HTTP {e.code}")
    if "versions" not in doc and doc.get("time", {}).get("unpublished"):
        return Info("npm", name, found=False)
    return npm_info(doc, name)


# ---------------------------------------------------------------------------
# PyPI
# ---------------------------------------------------------------------------
def pypi_maintainers(html: str) -> list[str] | None:
    """Users and organisations in the sidebar of pypi.org/project/<name>/ (orgs come back as "org:<name>")."""
    found: list[str] = []
    for kind, who in re.findall(r'href="/(user|org)/([^/"]+)/"', html):
        x = who if kind == "user" else f"org:{who}"
        if x not in found:
            found.append(x)
    return found or None


_HTML_SLOTS = threading.Semaphore(3)  # pypi.org serves a bot challenge to anything faster


def _pypi_roles(name: str) -> list[str] | None:
    """Owners and maintainers via PyPI's XML-RPC API, which doesn't list organisations."""
    try:
        proxy = xmlrpc.client.ServerProxy(f"{PYPI}/pypi")
        return sorted({who for _, who in proxy.package_roles(name)})
    except (xmlrpc.client.Error, OSError):
        return None


def _pypi_page(name: str) -> str | None:
    with _HTML_SLOTS:
        for attempt in range(3):
            try:
                html = _get(f"{PYPI}/project/{urllib.parse.quote(name)}/").decode("utf-8", "replace")
            except (urllib.error.URLError, OSError):
                return None
            if "sidebar-section" in html:
                return html
            time.sleep(1.5 * (attempt + 1))  # got the challenge page; back off
    return None


def pypi_info(doc: dict, name: str, maintainers: list[str] | None) -> Info:
    info = Info("pypi", name)
    ups = []
    for v, files in (doc.get("releases") or {}).items():
        ts = [_ts(f.get("upload_time_iso_8601")) for f in files if not f.get("yanked")]
        ts = [t for t in ts if t]
        if ts:
            ups.append((min(ts), v))
    ups.sort()
    info.releases = len(ups)
    if ups:
        info.first_release, info.last_release = ups[0][0], ups[-1][0]
    meta = doc.get("info") or {}
    info.latest = meta.get("version", "")
    classifiers = meta.get("classifiers") or []
    if any("Development Status :: 7 - Inactive" in c for c in classifiers):
        info.deprecated = "marked Inactive by its authors"
    info.maintainers = maintainers
    return info


def fetch_pypi(name: str) -> Info:
    try:
        doc = json.loads(_get(f"{PYPI}/pypi/{urllib.parse.quote(name)}/json"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return Info("pypi", name, found=False)
        return Info("pypi", name, error=f"HTTP {e.code}")
    people = _pypi_roles(name)
    if people is None or len(people) <= 1:  # might be owned by an organisation: only the web page says
        html = _pypi_page(name)
        from_page = pypi_maintainers(html) if html else None
        if from_page:
            people = from_page
        elif people == []:
            people = ["org:?"]  # no individual roles at all means an organisation owns it
    return pypi_info(doc, name, people or None)


FETCHERS: dict[str, Callable[[str], Info]] = {"npm": fetch_npm, "pypi": fetch_pypi}


# ---------------------------------------------------------------------------
# Batch + cache
# ---------------------------------------------------------------------------
def _cache_path(d: Path, eco: str, name: str) -> Path:
    from . import __version__  # findings are computed at fetch time, so a new version starts a fresh cache
    return d / __version__ / eco / (urllib.parse.quote(name, safe="") + ".json")


def lookup_all(keys: list[tuple[str, str]], workers: int = 16, use_cache: bool = True, directory: Path | None = None,
               progress: Callable[[int, int], None] | None = None,
               fetchers: dict[str, Callable[[str], Info]] | None = None) -> dict[tuple[str, str], Info]:
    d = directory or cache_dir()
    fetchers = fetchers or FETCHERS
    out: dict[tuple[str, str], Info] = {}
    todo = []
    for eco, name in keys:
        p = _cache_path(d, eco, name)
        if use_cache and p.exists() and time.time() - p.stat().st_mtime < CACHE_TTL:
            try:
                out[(eco, name)] = Info(**json.loads(p.read_text()))
                continue
            except (ValueError, TypeError):
                pass
        todo.append((eco, name))
    done = len(out)
    if progress:
        progress(done, len(keys))

    def one(k):
        eco, name = k
        for attempt in range(3):
            try:
                return k, fetchers[eco](name)
            except (urllib.error.URLError, OSError, ValueError) as e:
                err = e
                time.sleep(0.5 * (attempt + 1))
        return k, Info(eco, name, error=type(err).__name__)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for k, info in ex.map(one, todo):
            out[k] = info
            done += 1
            if progress:
                progress(done, len(keys))
            if not info.error:
                p = _cache_path(d, *k)
                try:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(json.dumps(asdict(info)))
                except OSError:
                    pass
    return out
