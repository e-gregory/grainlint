"""Build the small, self-contained fixtures of the replay benchmark from pruned dbt manifests.

A fixture keeps only what grainlint reads: the selected models and their ancestors (with
their SQL, config and dependencies), the uniqueness / not-null tests on them, the sources
they read, and the macros their Jinja can reach. Descriptions, docs, column docs, other
tests, checksums and the like are dropped. ``python -m tests.replay.fixture <packs-dir>``
rebuilds the fixtures and fails unless grainlint gives the same result on each fixture as on
the manifest it came from (up to line numbers and whitespace).

This module is a maintenance tool: the benchmark itself only reads the finished fixtures.
"""

from __future__ import annotations

import gzip
import json
import os
import re
from typing import TYPE_CHECKING, Any

from grainlint.dbt.manifest import _project_vars, test_fact

from .upstream import detach, resolve, shrink_values

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: a model whose SQL is longer than this has its literal VALUES rows cut (static token lists)
BIG_SQL = 100_000

NODE_KEYS = ("unique_id", "resource_type", "name", "package_name", "relation_name", "database", "schema", "alias",
             "raw_code", "compiled_code", "language", "original_file_path", "tags", "meta", "refs", "constraints")  # fmt: skip
SOURCE_KEYS = ("unique_id", "resource_type", "source_name", "name", "package_name", "relation_name", "database",
               "schema", "identifier", "original_file_path", "tags", "meta")  # fmt: skip
TEST_KEYS = ("unique_id", "resource_type", "name", "test_metadata", "attached_node", "column_name", "package_name")
TEST_CONFIG = ("severity", "error_if", "warn_if", "limit", "enabled", "where")


def _columns(cols: Mapping[str, Any] | None) -> dict[str, Any]:
    out = {}
    for name, c in (cols or {}).items():
        keep = {k: c[k] for k in ("name", "data_type", "constraints") if c.get(k)}
        out[name] = keep
    return out


def _clean(d: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


def _model(n: Mapping[str, Any]) -> dict[str, Any]:
    out = _clean({k: n.get(k) for k in NODE_KEYS})
    for k in ("raw_code", "compiled_code"):
        if len(out.get(k) or "") > BIG_SQL:
            out[k] = shrink_values(out[k])
    out["config"] = _clean(n.get("config") or {})
    dep = n.get("depends_on") or {}
    out["depends_on"] = {"nodes": list(dep.get("nodes") or []), "macros": list(dep.get("macros") or [])}
    out["columns"] = _columns(n.get("columns"))
    return out


def _test(n: Mapping[str, Any]) -> dict[str, Any]:
    out = _clean({k: n.get(k) for k in TEST_KEYS})
    cfg = n.get("config") or {}
    out["config"] = {k: cfg[k] for k in TEST_CONFIG if k in cfg and cfg[k] is not None}
    out["depends_on"] = {"nodes": list((n.get("depends_on") or {}).get("nodes") or [])}
    return out


def _source(s: Mapping[str, Any]) -> dict[str, Any]:
    out = _clean({k: s.get(k) for k in SOURCE_KEYS})
    out["columns"] = _columns(s.get("columns"))
    return out


def reachable_macros(macros: Mapping[str, Any], code: Iterable[str]) -> set[str]:
    """Macros whose name occurs in the given code or in a macro that does, transitively.

    A name counts whether it is called directly, through a package namespace or through
    ``adapter.dispatch('name')``: for a word ``w`` every macro named ``w`` or ``<prefix>__w`` is kept.
    """
    by_name: dict[str, list[str]] = {}
    for uid, m in macros.items():
        name = m.get("name") or ""
        by_name.setdefault(name, []).append(uid)
        if "__" in name:
            by_name.setdefault(name.split("__", 1)[1], []).append(uid)
    keep: set[str] = set()
    seen_words: set[str] = set()
    todo = list(code)
    while todo:
        text = todo.pop()
        for w in set(_WORD.findall(text)) - seen_words:
            seen_words.add(w)
            for uid in by_name.get(w, ()):
                if uid not in keep:
                    keep.add(uid)
                    todo.append(macros[uid].get("macro_sql") or "")
    return keep


#: packages whose macros are not redistributed: replaced by the stand-ins in this directory
STANDINS = {"fivetran_utils": os.path.join(os.path.dirname(os.path.abspath(__file__)), "fivetran_utils.sql")}
_MACRO_DEF = re.compile(r"\{%-?\s*macro\s+(\w+)\s*\(.*?\{%-?\s*endmacro\s*-?%\}", re.DOTALL)


def standin_macros(package: str, path: str) -> dict[str, dict[str, Any]]:
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    return {f"macro.{package}.{m.group(1)}": {"name": m.group(1), "package_name": package, "macro_sql": m.group(0)}
            for m in _MACRO_DEF.finditer(text)}  # fmt: skip


_NOT_INCLUDED = ("The project's SQL is not included, only references to its files (see tests/replay/upstream.py). "
                 "The dbt packages' macros are Apache-2.0; see tests/replay/README.md")  # fmt: skip
#: licence notice stored in each fixture, by the ``proj`` of its pack (see LICENSES/ and README.md)
NOTICES = {
    "spellbook": "Describes models of duneanalytics/spellbook, (c) Dune Analytics AS, Business Source License 1.1 "
                 "(earlier versions now GPL-3.0-or-later). " + _NOT_INCLUDED,
    "calitp": "Describes models of cal-itp/data-infra, GNU AGPL-3.0. " + _NOT_INCLUDED,
    "ft": "Derived from Fivetran dbt packages, Apache-2.0 (fivetran_utils macros replaced by stand-ins); "
          "see tests/replay/LICENSES and tests/replay/README.md",
}  # fmt: skip
#: the packs whose code is replaced by references: ``proj`` -> (source, clone below ``--clones``)
DETACHED = {"spellbook": ("spellbook", "spellbook"), "calitp": ("cal-itp", "data-infra")}


def notice(proj: str) -> str:
    return NOTICES[proj.split(":", 1)[0]]


def slim(manifest: Mapping[str, Any], project_dir: str | None = None,
         drop_packages: Iterable[str] = ()) -> dict[str, Any]:  # fmt: skip
    nodes = manifest.get("nodes") or {}
    models = {u: _model(n) for u, n in nodes.items() if n.get("resource_type") in ("model", "seed", "snapshot")}
    tests = {u: _test(n) for u, n in nodes.items() if n.get("resource_type") == "test" and test_fact(n, True)}
    disabled = {}
    for u, group in (manifest.get("disabled") or {}).items():
        g = [
            _test(n)
            for n in group or []
            if isinstance(n, dict) and n.get("resource_type") == "test" and test_fact(n, True)
        ]
        if g:
            disabled[u] = g
    macros = dict(manifest.get("macros") or {})
    for package, path in STANDINS.items():
        if any(m.get("package_name") == package for m in macros.values()):
            macros = {u: m for u, m in macros.items() if m.get("package_name") != package}
            macros.update(standin_macros(package, path))
    drop = set(drop_packages)
    code = [n.get("raw_code") or "" for n in models.values()] + [n.get("compiled_code") or "" for n in models.values()]
    keep = reachable_macros({u: m for u, m in macros.items() if m.get("package_name") not in drop}, code)
    md = manifest.get("metadata") or {}
    return {
        "metadata": {k: md.get(k) for k in ("adapter_type", "project_name", "dbt_version")},
        "project_vars": _project_vars(project_dir, md.get("project_name") or "") if project_dir else {},
        "nodes": {**models, **tests},
        "sources": {u: _source(s) for u, s in (manifest.get("sources") or {}).items()},
        "macros": {u: {k: macros[u].get(k) for k in ("name", "package_name", "macro_sql")} for u in sorted(keep)},
        "disabled": disabled,
    }


def write(data: Mapping[str, Any], path: str) -> None:
    raw = json.dumps(data, separators=(",", ":")).encode()  # key order matters: column and test order
    with open(path, "wb") as fh:
        # mtime=0 keeps the bytes identical between rebuilds
        fh.write(gzip.compress(raw, compresslevel=9, mtime=0))


def read_raw(path: str) -> dict[str, Any]:
    """A fixture as stored: code this repository may not carry is a reference to an upstream file."""
    with gzip.open(path, "rb") as fh:
        data: dict[str, Any] = json.loads(fh.read())
    return data


def read(path: str) -> dict[str, Any]:
    """A fixture with its upstream code filled in; raises ``MissingUpstream`` if that is not downloaded."""
    return resolve(read_raw(path))


# --------------------------------------------------------------------------- build and check

_POS = frozenset({"start", "end", "line", "col"})
_LINE_REF = re.compile(r"\bline \d+|\bL\d+\b")


def _normal(x: Any) -> Any:
    """An analysis result without positions: stand-in macros render the same SQL with other whitespace."""
    if isinstance(x, dict):
        return {k: _normal(v) for k, v in x.items() if k not in _POS}
    if isinstance(x, list):
        return [_normal(v) for v in x]
    if isinstance(x, str):
        text = " ".join(_LINE_REF.sub("line N", x).split())
        return text.replace("( ", "(").replace(" )", ")")
    return x


def analysis_dict(data: Mapping[str, Any], project_dir: str | None, meta: Mapping[str, Any]) -> Any:
    from grainlint.dbt import analyze_manifest, load_manifest

    m = load_manifest(data, project_dir)
    pa = analyze_manifest(m, vars={**(data.get("project_vars") or {}), **(meta.get("vars") or {})},
                          select=meta["select"], env_vars={})  # fmt: skip
    d = pa.to_dict(with_sql=True)
    d.pop("summary")
    for n, r in zip(d["nodes"], pa.results.values(), strict=True):
        n["issues"] = [i.to_dict() for i in r.analysis.issues] if r.analysis else []
    return _normal(d)


def build(pack: str, out: str, clones: str) -> list[str]:
    """Write the fixture of one pack (``meta.json`` + ``pre/`` + ``post/``); return what differs, if anything."""
    import shutil

    with open(os.path.join(pack, "meta.json"), encoding="utf-8") as fh:
        meta = json.load(fh)
    os.makedirs(out, exist_ok=True)
    problems = []
    for phase in ("pre", "post"):
        src = os.path.join(pack, phase)
        if meta["kind"] == "sql":
            dst = os.path.join(out, phase)
            os.makedirs(dst, exist_ok=True)
            for f in sorted(os.listdir(src)):
                if f.endswith(".sql"):
                    shutil.copyfile(os.path.join(src, f), os.path.join(dst, f))
            continue
        with open(os.path.join(src, "manifest.json"), encoding="utf-8") as fh:
            orig = json.load(fh)
        path = os.path.join(out, f"{phase}.json.gz")
        data = {"notice": notice(meta["proj"]), **slim(orig, src)}
        detached = DETACHED.get(meta["proj"].split(":", 1)[0])
        if detached:
            source, clone = detached
            commits = (meta.get("commits") or {}).get(phase)
            if not commits and os.path.exists(path):
                commits = read_raw(path)["upstream"]["commits"]
            if not commits:
                raise SystemExit(f'{pack}/meta.json needs "commits": {{"pre": [sha, ...], "post": [sha, ...]}}')
            data = detach(data, source, os.path.join(clones, clone), commits)
        write(data, path)
        if analysis_dict(orig, src, meta) != analysis_dict(read(path), None, meta):
            problems.append(f"{os.path.basename(pack)} {phase}: the fixture does not give the same analysis")
    return problems


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    p = argparse.ArgumentParser(prog="python -m tests.replay.fixture", description=__doc__.split("\n")[0])
    p.add_argument(
        "packs",
        help="directory of packs: <case>/meta.json (proj, kind, select, vars; for spellbook and calitp "
        "also commits: the upstream commits the code of each phase comes from), <case>/{pre,post}/manifest.json or *.sql",
    )
    p.add_argument("cases", nargs="*", help="cases to build (default: every pack)")
    p.add_argument("-o", "--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures"))
    p.add_argument("--clones", default=".", help="directory with full clones of spellbook and data-infra")
    args = p.parse_args(argv)
    cases = args.cases or sorted(os.listdir(args.packs))
    bad = []
    for c in cases:
        bad += build(os.path.join(args.packs, c), os.path.join(args.out, c), args.clones)
        print(c, file=sys.stderr)
    for b in bad:
        print("DIFF", b, file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
