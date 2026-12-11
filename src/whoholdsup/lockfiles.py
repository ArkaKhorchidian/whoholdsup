"""Read the exact dependency tree out of lockfiles: npm, yarn, pnpm, uv, poetry, Pipfile and pinned requirements."""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib


@dataclass
class Dep:
    name: str
    version: str
    ecosystem: str  # "npm" or "pypi"
    direct: bool = False
    requires: set[str] = field(default_factory=set)  # names this package depends on

    @property
    def key(self) -> tuple[str, str]:
        return (self.ecosystem, self.name)


@dataclass
class Tree:
    source: str
    deps: dict[str, Dep] = field(default_factory=dict)  # name -> Dep (one version per name is plenty here)

    def add(self, d: Dep) -> None:
        cur = self.deps.get(d.name)
        if cur is None:
            self.deps[d.name] = d
        else:
            cur.direct = cur.direct or d.direct
            cur.requires |= d.requires

    def dependents(self) -> dict[str, int]:
        """How many packages in the tree depend on each package, directly or not."""
        rev: dict[str, set[str]] = {n: set() for n in self.deps}
        for d in self.deps.values():
            for r in d.requires:
                if r in rev and r != d.name:
                    rev[r].add(d.name)
        out = {}
        for n in self.deps:
            seen, stack = set(), list(rev[n])
            while stack:
                x = stack.pop()
                if x not in seen:
                    seen.add(x)
                    stack.extend(rev.get(x, ()))
            seen.discard(n)
            out[n] = len(seen)
        return out


def norm_py(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# ---------------------------------------------------------------------------
# npm family
# ---------------------------------------------------------------------------
def _npm_name_from_path(path: str) -> str:
    # "node_modules/a/node_modules/@scope/b" -> "@scope/b"
    tail = path.rsplit("node_modules/", 1)[-1]
    return tail


def parse_package_lock(text: str, direct: set[str] | None = None) -> Tree:
    data = json.loads(text)
    t = Tree("package-lock.json")
    pkgs = data.get("packages")
    if pkgs:  # lockfileVersion 2 and 3
        root = pkgs.get("", {})
        direct = direct or set(root.get("dependencies", {})) | set(root.get("devDependencies", {})) | \
            set(root.get("optionalDependencies", {})) | set(root.get("peerDependencies", {}))
        for path, p in pkgs.items():
            if not path or "node_modules/" not in path or p.get("link"):
                continue
            name = p.get("name") or _npm_name_from_path(path)
            req = set(p.get("dependencies", {})) | set(p.get("optionalDependencies", {})) | set(p.get("peerDependencies", {}))
            t.add(Dep(name, p.get("version", ""), "npm", name in direct and path == f"node_modules/{name}", req))
        return t

    def walk(deps: dict, top: bool):  # lockfileVersion 1
        for name, p in deps.items():
            t.add(Dep(name, p.get("version", ""), "npm", top and (not direct or name in direct),
                      set(p.get("requires", {}))))
            walk(p.get("dependencies", {}), False)
    walk(data.get("dependencies", {}), True)
    return t


_YARN_LOCAL_PROTOCOLS = ("workspace:", "link:", "portal:", "file:")


def parse_yarn_lock(text: str, direct: set[str] | None = None) -> Tree:
    """Yarn classic (v1) and berry (v2+) lockfiles."""
    t = Tree("yarn.lock")
    direct = direct or set()
    entry: Dep | None = None
    in_deps = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        s = line.strip()
        if indent == 0:
            if entry:
                t.add(entry)
            spec = s.rstrip(":").split(",")[0].strip().strip('"')
            if spec == "__metadata":
                entry = None
                continue
            m = re.match(r"^(@?[^@]+)@", spec)
            name = m.group(1) if m else spec
            if spec[len(name) + 1:].startswith(_YARN_LOCAL_PROTOCOLS):
                entry = None  # your own workspace packages and local folders aren't on the registry
                continue
            entry = Dep(name, "", "npm", name in direct)
            in_deps = False
            continue
        if entry is None:
            continue
        if indent == 2:
            in_deps = s.rstrip(":") in ("dependencies", "optionalDependencies", "peerDependencies")
            m = re.match(r'^version:?\s+"?([^"\s]+)"?', s)
            if m:
                entry.version = m.group(1)
        elif indent >= 4 and in_deps:
            entry.requires.add(s.split()[0].strip('"').rstrip(":").strip('"'))
    if entry:
        t.add(entry)
    return t


def parse_pnpm_lock(text: str, direct: set[str] | None = None) -> Tree:
    """pnpm-lock.yaml v5-v9, read just far enough to get names, versions and edges."""
    t = Tree("pnpm-lock.yaml")
    direct = set(direct or ())
    section = None
    cur: Dep | None = None
    sub = None
    importer_section = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        s = line.strip()
        if indent == 0:
            if cur:
                t.add(cur)
                cur = None
            section = s.rstrip(":")
            continue
        if section == "importers":
            if indent == 4:
                importer_section = s.rstrip(":") in ("dependencies", "devDependencies", "optionalDependencies")
            elif indent == 6 and importer_section:
                direct.add(s.rstrip(":").strip("'\""))
            continue
        if section in ("dependencies", "devDependencies", "optionalDependencies") and indent == 2:  # v5 root
            direct.add(s.split(":")[0].strip("'\""))
            continue
        if section not in ("packages", "snapshots"):
            continue
        if indent == 2:
            if cur:
                t.add(cur)
            key = s.rstrip(":").strip("'\"").lstrip("/")
            key = re.sub(r"\(.*$", "", key)  # peer suffixes: "a@1.0.0(react@18.2.0)"
            m = re.match(r"^(@?[^@/]+(?:/[^@/]+)?)[@/](\d[^/]*)$", key)
            cur = Dep(m.group(1), m.group(2), "npm") if m else None
            sub = None
        elif cur and indent == 4:
            sub = s.rstrip(":")
        elif cur and indent == 6 and sub in ("dependencies", "optionalDependencies", "peerDependencies"):
            cur.requires.add(s.split(":")[0].strip("'\""))
    if cur:
        t.add(cur)
    for n in direct:
        if n in t.deps:
            t.deps[n].direct = True
    return t


# ---------------------------------------------------------------------------
# Python family
# ---------------------------------------------------------------------------
def _req_names(reqs) -> set[str]:
    out = set()
    for r in reqs or []:
        if isinstance(r, dict):
            r = r.get("name", "")
        m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", str(r))
        if m:
            out.add(norm_py(m.group(1)))
    return out


def parse_uv_lock(text: str) -> Tree:
    data = tomllib.loads(text)
    t = Tree("uv.lock")
    pkgs = data.get("package", [])
    roots = {norm_py(p["name"]) for p in pkgs if p.get("source", {}).get("editable") == "." or
             p.get("source", {}).get("virtual") == "."}
    direct: set[str] = set()
    for p in pkgs:
        if norm_py(p["name"]) in roots:
            direct |= _req_names(p.get("dependencies"))
            for group in (p.get("optional-dependencies") or {}).values():
                direct |= _req_names(group)
            for group in (p.get("dev-dependencies") or {}).values():
                direct |= _req_names(group)
    for p in pkgs:
        n = norm_py(p["name"])
        src = p.get("source", {})
        if n in roots or not src.get("registry"):
            continue
        t.add(Dep(n, p.get("version", ""), "pypi", n in direct, _req_names(p.get("dependencies"))))
    return t


def parse_poetry_lock(text: str, direct: set[str] | None = None) -> Tree:
    data = tomllib.loads(text)
    t = Tree("poetry.lock")
    for p in data.get("package", []):
        if p.get("source", {}).get("type") in ("directory", "git", "file", "url"):
            continue
        n = norm_py(p["name"])
        t.add(Dep(n, p.get("version", ""), "pypi", n in (direct or ()), {norm_py(x) for x in p.get("dependencies", {})}))
    return t


def parse_pipfile_lock(text: str) -> Tree:
    data = json.loads(text)
    t = Tree("Pipfile.lock")
    for section in ("default", "develop"):
        for name, p in (data.get(section) or {}).items():
            if "version" in p:
                t.add(Dep(norm_py(name), p["version"].lstrip("="), "pypi", False))
    return t


def parse_requirements(text: str) -> Tree:
    t = Tree("requirements.txt")
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith(("-", "git+", "http")):
            continue
        m = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*(===?\s*([^\s;,]+))?", line)
        if m:
            t.add(Dep(norm_py(m.group(1)), m.group(4) or "", "pypi", True))
    return t


def _pyproject_direct(path: Path) -> set[str]:
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, ValueError):
        return set()
    out = _req_names(data.get("project", {}).get("dependencies"))
    for group in (data.get("project", {}).get("optional-dependencies") or {}).values():
        out |= _req_names(group)
    for group in (data.get("dependency-groups") or {}).values():
        out |= _req_names([g for g in group if isinstance(g, str)])
    poetry = data.get("tool", {}).get("poetry", {})
    out |= {norm_py(k) for k in poetry.get("dependencies", {}) if k.lower() != "python"}
    for g in (poetry.get("group") or {}).values():
        out |= {norm_py(k) for k in g.get("dependencies", {})}
    return out


def _package_json_direct(path: Path) -> set[str]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return set()
    out = set()
    for k in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        out |= set(data.get(k) or {})
    return out


LOCKFILES = ["package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "poetry.lock",
             "Pipfile.lock", "requirements.txt"]


def find(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    found = [path / n for n in LOCKFILES if (path / n).is_file()]
    if not found:
        found = sorted(path.glob("requirements*.txt"))
    return found


def load(path: Path) -> Tree:
    name = path.name
    text = path.read_text(encoding="utf-8", errors="replace")
    pj = path.parent / "package.json"
    if name in ("package-lock.json", "npm-shrinkwrap.json"):
        return parse_package_lock(text, _package_json_direct(pj) if pj.exists() else None)
    if name == "yarn.lock":
        return parse_yarn_lock(text, _package_json_direct(pj))
    if name == "pnpm-lock.yaml":
        return parse_pnpm_lock(text, _package_json_direct(pj))
    if name == "uv.lock":
        return parse_uv_lock(text)
    if name == "poetry.lock":
        return parse_poetry_lock(text, _pyproject_direct(path.parent / "pyproject.toml"))
    if name == "Pipfile.lock":
        return parse_pipfile_lock(text)
    if name.endswith(".txt"):
        return parse_requirements(text)
    raise ValueError(f"don't know how to read {name}")
