#!/usr/bin/env python
"""Build steps for the browser playground.

    python playground/build.py vendor            # Monaco, Pyodide, dagre + the Python packages -> playground/vendor/
    python playground/build.py python            # after changing grainlint: refresh its sources in vendor/
    python playground/build.py data --name shop --manifest path/to/manifest.json --title "Shop (demo)"
    python playground/build.py dist --out DIR    # a self-contained copy of the site (what gets published)
    python playground/build.py serve             # http://localhost:8765

``vendor`` needs ``npm install`` to have been run in this directory, and network
access to PyPI for the pure-Python sqlglot wheel.  Everything the page loads is
a plain web file type (js, css, json, wasm, ttf) served from its own origin, so
the site also works on hosts with a strict content security policy.  Nothing is bundled or
minified: the site is plain files served as they are.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import gzip
import http.server
import importlib.metadata
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import os

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
VENDOR = HERE / "vendor"
DATA = HERE / "data"

PYODIDE_FILES = ["pyodide.js", "pyodide.asm.js", "pyodide.asm.wasm", "pyodide-lock.json"]
#: Monaco's min build, without the language services (TypeScript, JSON, CSS, HTML) the playground never loads
MONACO_KEEP_LANGUAGES = {"sql", "mysql", "pgsql", "redshift"}


def _need(path: Path) -> Path:
    if not path.exists():
        sys.exit(f"missing {path}: run `npm install` in {HERE} first")
    return path


def cmd_vendor(_args: argparse.Namespace) -> None:
    nm = HERE / "node_modules"
    if VENDOR.exists():
        shutil.rmtree(VENDOR)
    # --- Monaco
    src = _need(nm / "monaco-editor" / "min" / "vs")
    dst = VENDOR / "monaco" / "vs"

    def ignore(d: str, names: list[str]) -> list[str]:
        rel = Path(d).relative_to(src).as_posix()
        if rel == ".":
            return [n for n in names if n == "language" or n.startswith("nls.messages.")]
        if rel == "basic-languages":
            return [n for n in names if n not in MONACO_KEEP_LANGUAGES]
        return []

    shutil.copytree(src, dst, ignore=ignore)
    shutil.copy(nm / "monaco-editor" / "LICENSE", VENDOR / "monaco" / "LICENSE.txt")
    # --- Pyodide
    (VENDOR / "pyodide").mkdir(parents=True)
    for f in PYODIDE_FILES:
        shutil.copy(_need(nm / "pyodide" / f), VENDOR / "pyodide" / f)
    # Python's standard library ships as a zip of source files. Hosts that serve only web file types
    # cannot serve a zip, so it is stored as JSON ({path: source}) and zipped again in the worker.
    with zipfile.ZipFile(_need(nm / "pyodide" / "python_stdlib.zip")) as z:
        stdlib = {i.filename: z.read(i).decode("utf-8") for i in z.infolist() if not i.is_dir()}
    (VENDOR / "pyodide" / "python_stdlib.json").write_text(
        json.dumps({"files": stdlib}, separators=(",", ":"), ensure_ascii=False), encoding="utf-8"
    )
    # --- dagre
    (VENDOR / "dagre").mkdir()
    shutil.copy(_need(nm / "@dagrejs" / "dagre" / "dist" / "dagre.min.js"), VENDOR / "dagre" / "dagre.min.js")
    shutil.copy(nm / "@dagrejs" / "dagre" / "LICENSE", VENDOR / "dagre" / "LICENSE.txt")
    # --- Python: sqlglot (from its pure-Python wheel) and grainlint, as JSON bundles of source files
    (VENDOR / "python").mkdir()
    sqlglot_version = importlib.metadata.version("sqlglot")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [sys.executable, "-m", "pip", "download", f"sqlglot=={sqlglot_version}", "--no-deps", "--only-binary=:all:",
             "--platform", "any", "--implementation", "py", "--abi", "none", "--python-version", "313", "-d", tmp, "-q"],
            check=True,
        )  # fmt: skip
        (whl,) = Path(tmp).glob("sqlglot-*.whl")
        with zipfile.ZipFile(whl) as z:
            files = {n: z.read(n).decode("utf-8") for n in sorted(z.namelist()) if n.endswith(".py")}
            licence = next((z.read(n).decode("utf-8") for n in z.namelist() if n.endswith("LICENSE")), "")
    _bundle("sqlglot", sqlglot_version, files)
    (VENDOR / "python" / "sqlglot-LICENSE.txt").write_text(licence)
    names = _grainlint_bundle()
    nfiles = sum(1 for p in VENDOR.rglob("*") if p.is_file())
    size = sum(p.stat().st_size for p in VENDOR.rglob("*") if p.is_file())
    print(f"vendor: {nfiles} files, {size / 1e6:.1f} MB; python: {', '.join(names)}")


def _bundle(name: str, version: str, files: dict[str, str]) -> None:
    """One package as ``{name, version, files: {path: source}}``; the worker writes the files into site-packages.

    (Wheels would be smaller, but static hosts that only serve web file types cannot serve them.)
    """
    out = VENDOR / "python"
    (out / f"{name}.json").write_text(
        json.dumps({"name": name, "version": version, "files": files}, separators=(",", ":"))
    )
    present = [n for n in ("sqlglot", "grainlint") if (out / f"{n}.json").exists()]
    (out / "index.json").write_text(json.dumps([f"{n}.json" for n in present]))


def _grainlint_bundle() -> list[str]:
    """(Re)write vendor/python/grainlint.json from this checkout."""
    pkg = ROOT / "src" / "grainlint"
    found = re.search(r'__version__ = "([^"]+)"', (pkg / "__init__.py").read_text())
    if found is None:
        sys.exit(f"no __version__ in {pkg / '__init__.py'}")
    version = found.group(1)
    files = {f"grainlint/{p.relative_to(pkg).as_posix()}": p.read_text(encoding="utf-8")
             for p in sorted(pkg.rglob("*")) if p.is_file() and p.suffix in (".py", ".cfg")}  # fmt: skip
    _bundle("grainlint", version, files)
    names: list[str] = json.loads((VENDOR / "python" / "index.json").read_text())
    return names


def cmd_python(_args: argparse.Namespace) -> None:
    if not (VENDOR / "python").exists():
        sys.exit("run `python playground/build.py vendor` first")
    print("python:", ", ".join(_grainlint_bundle()))


def _index() -> dict[str, Any]:
    p = DATA / "index.json"
    return json.loads(p.read_text()) if p.exists() else {"projects": {}}


def cmd_data(args: argparse.Namespace) -> None:
    sys.path.insert(0, str(ROOT / "src"))
    from grainlint import Options
    from grainlint.dbt import analyze_manifest
    from grainlint.lineage import write_site_data

    env = dict(kv.split("=", 1) for kv in args.env or ())
    pa = analyze_manifest(args.manifest, env_vars=env or None, options=Options(timeout=20),
                          vars=json.loads(args.vars) if args.vars else None)  # fmt: skip
    entry = write_site_data(pa, str(DATA / args.name), title=args.title, source=args.source, license=args.license,
                            focus=args.focus)  # fmt: skip
    index = _index()
    index["projects"][args.name] = entry
    (DATA / "index.json").write_text(json.dumps(index, indent=1) + "\n")
    size = sum(p.stat().st_size for p in (DATA / args.name).iterdir())
    print(
        f"{args.name}: {entry['nodes']} nodes, {entry['edges']} edges, {entry['shards']} detail shards, {size / 1e6:.2f} MB"
    )


def cmd_dist(args: argparse.Namespace) -> None:
    """Copy the site to ``--out``. With ``--inflate`` the data files are plain ``.json`` (for hosts that refuse ``.gz``)."""
    out = Path(args.out).resolve()
    if not (VENDOR / "python" / "index.json").exists():
        sys.exit("run `python playground/build.py vendor` first")
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    shutil.copy(HERE / "index.html", out / "index.html")
    shutil.copytree(HERE / "src", out / "src")
    shutil.copytree(VENDOR, out / "vendor")
    index = _index()
    for name, entry in index["projects"].items():
        (out / "data" / name).mkdir(parents=True)
        for f in (DATA / name).iterdir():
            if args.inflate and f.name.endswith(".gz"):
                (out / "data" / name / f.name[:-3]).write_bytes(gzip.decompress(f.read_bytes()))
            else:
                shutil.copy(f, out / "data" / name / f.name)
        if args.inflate:
            entry["compressed"] = False
    (out / "data" / "index.json").write_text(json.dumps(index, indent=1) + "\n")
    files = [p for p in out.rglob("*") if p.is_file()]
    print(f"dist: {len(files)} files, {sum(p.stat().st_size for p in files) / 1e6:.1f} MB -> {out}")


class _Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, ".wasm": "application/wasm", ".js": "text/javascript",  # noqa: RUF012 - same type as the base class attribute
                      ".mjs": "text/javascript", ".gz": "application/gzip"}  # fmt: skip

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, format: str, *args: Any) -> None:  # quiet
        pass


def serve(
    directory: str | os.PathLike[str], port: int = 8765, host: str = "127.0.0.1"
) -> http.server.ThreadingHTTPServer:
    handler = functools.partial(_Handler, directory=str(directory))
    return http.server.ThreadingHTTPServer((host, port), handler)


def cmd_serve(args: argparse.Namespace) -> None:
    httpd = serve(args.dir or HERE, args.port)
    print(f"http://127.0.0.1:{httpd.server_address[1]}/  (Ctrl-C to stop)")
    with contextlib.suppress(KeyboardInterrupt):
        httpd.serve_forever()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("vendor").set_defaults(fn=cmd_vendor)
    sub.add_parser("python", help="refresh only grainlint's sources in vendor/").set_defaults(fn=cmd_python)
    d = sub.add_parser("data")
    d.add_argument("--name", required=True, help="directory name under playground/data")
    d.add_argument("--manifest", required=True)
    d.add_argument("--title")
    d.add_argument("--source", help="where the project comes from (shown in the lineage view)")
    d.add_argument("--license")
    d.add_argument("--focus", help="model the lineage view opens on")
    d.add_argument("--vars", help="JSON object of dbt vars")
    d.add_argument("--env", action="append", metavar="KEY=VALUE", help="value for env_var() while rendering")
    d.set_defaults(fn=cmd_data)
    x = sub.add_parser("dist")
    x.add_argument("--out", required=True)
    x.add_argument("--inflate", action="store_true", help="write data as plain .json instead of .json.gz")
    x.set_defaults(fn=cmd_dist)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--dir")
    s.set_defaults(fn=cmd_serve)
    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
