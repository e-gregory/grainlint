"""SQL that the benchmark uses but this repository does not carry.

Spellbook (Business Source License 1.1, older versions GPL-3.0-or-later) and Cal-ITP data-infra
(AGPL-3.0) have licences that do not fit an MIT repository. Their fixtures hold the structure of
the dbt project (names, keys, tests, dependencies), and in place of every model and macro of
those projects a *reference*: the git blob of the upstream file and the characters to take from
it. ``python -m tests.replay.upstream`` downloads the blobs from the public repositories into
``.upstream/`` (ignored by git); a blob's name is the hash of its content, so what comes back is
exactly what the benchmark was built on.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from glob import glob
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.environ.get("GRAINLINT_REPLAY_UPSTREAM") or os.path.join(HERE, ".upstream")
#: the sources whose code is fetched, not redistributed (``Case.source`` -> repository)
REPOS = {
    "spellbook": "https://github.com/duneanalytics/spellbook",
    "cal-itp": "https://github.com/cal-itp/data-infra",
}
FETCH = "python -m tests.replay.upstream"
#: where code sits in a manifest
_CODE = (("nodes", "raw_code"), ("macros", "macro_sql"))
_ROW = re.compile(r"^\s*,?\s*\(.*\)\s*,?\s*(--.*)?$")


class MissingUpstream(Exception):
    """A fixture refers to upstream code that has not been downloaded."""


def shrink_values(code: str, keep: int = 3) -> str:
    """Cut long runs of literal ``VALUES`` rows (one per line) down to their first rows and the last."""
    lines = code.split("\n")
    out: list[str] = []
    run: list[str] = []
    for line in [*lines, None]:
        if line is not None and _ROW.match(line):
            run.append(line)
            continue
        out += run if len(run) <= keep + 1 else run[:keep] + run[-1:]
        run = []
        if line is not None:
            out.append(line)
    return "\n".join(out)


# --------------------------------------------------------------------------- reading


def references(data: Mapping[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    """The ``(entry, field)`` pairs of a fixture whose code is a reference to an upstream file."""
    for section, field in _CODE:
        for entry in (data.get(section) or {}).values():
            if isinstance(entry.get(field), dict):
                yield entry, field


def blobs(data: Mapping[str, Any]) -> set[str]:
    return {entry[field]["blob"] for entry, field in references(data)}


def cached(blob: str) -> bool:
    return os.path.exists(os.path.join(CACHE, blob))


def resolve(data: dict[str, Any]) -> dict[str, Any]:
    """Put the downloaded code in place of a fixture's references."""
    texts: dict[str, str] = {}
    for entry, field in references(data):
        ref = entry[field]
        blob = ref["blob"]
        if blob not in texts:
            try:
                with open(os.path.join(CACHE, blob), "rb") as fh:
                    texts[blob] = fh.read().decode("utf-8")
            except FileNotFoundError:
                raise MissingUpstream(f"{ref['path']} is not downloaded: run {FETCH}") from None
        start, end = ref["span"]
        code = texts[blob][start:end]
        entry[field] = shrink_values(code) if ref.get("shrunk") else code
    return data


# --------------------------------------------------------------------------- downloading


def _git(repo: str, *args: str, stdin: bytes | None = None) -> bytes:
    return subprocess.run(["git", "-C", repo, *args], input=stdin, stdout=subprocess.PIPE, check=True).stdout  # noqa: S607


def read_blobs(repo: str, names: Iterable[str]) -> dict[str, bytes]:
    """The contents of blobs that are in a local repository."""
    out = _git(repo, "cat-file", "--batch", stdin="".join(f"{b}\n" for b in names).encode())
    found: dict[str, bytes] = {}
    pos = 0
    while pos < len(out):
        eol = out.index(b"\n", pos)
        name, _kind, size = out[pos:eol].decode().split()  # "<name> missing" does not unpack
        end = eol + 1 + int(size)
        found[name] = out[eol + 1 : end]
        pos = end + 1
    return found


def fetch_blobs(repo: str, url: str, names: Iterable[str], attempts: int = 4) -> None:
    """Fetch single files by their hash: no commits, no trees, one request."""
    wanted = "".join(f"{b}\n" for b in sorted(names)).encode()
    for attempt in range(attempts):
        try:
            _git(
                repo,
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-write-fetch-head",
                "--depth=1",
                url,
                "--stdin",
                stdin=wanted,
            )
        except subprocess.CalledProcessError:
            if attempt == attempts - 1:
                raise
            time.sleep(2 ** (attempt + 1))
        else:
            return


def store(contents: Mapping[str, bytes]) -> None:
    os.makedirs(CACHE, exist_ok=True)
    for name, data in contents.items():
        digest = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
        if digest != name:
            raise ValueError(f"blob {name}: the content hashes to {digest}")
        tmp = os.path.join(CACHE, f"{name}.{os.getpid()}.tmp")
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, os.path.join(CACHE, name))


def wanted_blobs() -> dict[str, set[str]]:
    """Every blob the fixtures refer to, by source."""
    from .fixture import read_raw

    out: dict[str, set[str]] = {}
    for path in sorted(glob(os.path.join(HERE, "fixtures", "*", "*.json.gz"))):
        data = read_raw(path)
        if "upstream" in data:
            out.setdefault(data["upstream"]["source"], set()).update(blobs(data))
    return out


def main() -> int:
    for source, names in wanted_blobs().items():
        missing = {b for b in names if not cached(b)}
        if missing:
            with tempfile.TemporaryDirectory() as repo:
                _git(repo, "init", "--quiet", "--bare")
                fetch_blobs(repo, REPOS[source], missing)
                store(read_blobs(repo, sorted(missing)))
        print(f"{source}: {len(names)} files, {len(missing)} downloaded from {REPOS[source]}", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------- building fixtures

#: what grainlint needs of a dbt model's config; hooks, predicates, labels and authors stay upstream
_CONFIG = ("enabled", "materialized", "unique_key", "incremental_strategy", "schema", "alias")


class Upstream:
    """The files of some commits of a local clone, to find where a fixture's code comes from."""

    def __init__(self, clone: str, commits: Sequence[str], models: set[str]):
        """Reads the macro files and the files named in ``models``, not the rest of a large repository."""
        self.files: list[tuple[str, str]] = []  # (path, blob), the earlier commits first
        for commit in commits:
            for line in _git(clone, "ls-tree", "-r", "-z", commit).decode().split("\0"):
                info, _, path = line.partition("\t")
                if path.endswith(".sql") and (
                    "macros/" in path or "/tests/" in path or os.path.basename(path) in models
                ):
                    self.files.append((path, info.split()[2]))
        self.texts = {b: t.decode("utf-8") for b, t in read_blobs(clone, sorted({b for _, b in self.files})).items()}

    def locate(self, code: str, names: set[str] | None = None) -> dict[str, Any]:
        """The reference for ``code``, looked for in the files with one of these names (default: all)."""
        files = [(p, b) for p, b in self.files if names is None or os.path.basename(p) in names]
        for path, blob in files:
            start = self.texts[blob].find(code)
            if start >= 0:
                return {"path": path, "blob": blob, "span": [start, start + len(code)]}
        for path, blob in files:
            text = self.texts[blob]
            body = text.strip()
            if names and shrink_values(body) == code:
                start = text.index(body)
                return {"path": path, "blob": blob, "span": [start, start + len(body)], "shrunk": True}
        raise LookupError(f"not an upstream file: {code[:80]!r}")


def detach(data: Mapping[str, Any], source: str, clone: str, commits: Sequence[str]) -> dict[str, Any]:
    """A fixture without the upstream project's code: references into ``commits`` in its place."""
    out: dict[str, Any] = json.loads(json.dumps(data))
    code = {u: {os.path.basename(n["original_file_path"]), f"{n['name']}.sql"}
            for u, n in out["nodes"].items() if n.get("raw_code")}  # fmt: skip
    up = Upstream(clone, commits, set().union(*code.values()))
    own = {n["package_name"] for n in out["nodes"].values() if n.get("raw_code")}
    for uid, n in out["nodes"].items():
        if n["resource_type"] == "test":
            n["test_metadata"]["kwargs"].pop("model", None)  # {{ get_where_subquery(ref(...)) }}
            continue
        n["config"] = {k: v for k, v in n["config"].items() if k in _CONFIG}
        n.pop("meta", None)
        n.pop("tags", None)
        if uid in code:
            try:
                n["raw_code"] = up.locate(n["raw_code"], code[uid])
            except LookupError as e:
                raise LookupError(f"{uid}: {e}") from None
    for group in out["disabled"].values():
        for t in group:
            t["test_metadata"]["kwargs"].pop("model", None)
    for s in out["sources"].values():
        s.pop("meta", None)
        s.pop("tags", None)
    for m in out["macros"].values():
        if m["package_name"] in own:
            m["macro_sql"] = up.locate(m["macro_sql"])
    head = {
        "notice": out.pop("notice"),
        "upstream": {"source": source, "repo": REPOS[source], "commits": list(commits)},
    }
    return {**head, **out}


if __name__ == "__main__":
    raise SystemExit(main())
