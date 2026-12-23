"""The historical-bug replay benchmark: real duplicate-row bugs, before and after the fix.

Every case is a merged pull request in a public project whose purpose was to fix duplicate
rows, a fan-out join, double counting or a bad merge key. ``fixtures/<case>/`` holds the
pre-fix and post-fix versions: a pruned dbt manifest (``pre.json.gz``, ``post.json.gz``, see
:mod:`tests.replay.fixture`) or the SQL files (``pre/*.sql``, ``post/*.sql``).
The SQL of Spellbook and Cal-ITP is not in this repository: ``python -m tests.replay.upstream``
downloads it (see :mod:`tests.replay.upstream`), and without it only the other cases run.
``cases.yaml`` says where the bug is (the *locators*); ``expected.json`` records the verdicts
grainlint currently reaches, which ``test_replay.py`` holds it to.

Verdicts, per case and configuration:

* **caught**: a warning (GL02 fan-out, GL05 double count, GL08 nullable merge key, or a
  declared ``unique_key`` that is not proven) matches a locator on the pre-fix version, and
  no such warning matches on the post-fix version, unless the case allows a residual (the
  fix left the join as it was and only made it safe for reasons grainlint cannot see).
* **partial**: a warning at the locator that the fix does not clear, or only a weak signal
  there: a GL03 unknown-granularity join, a GL06 range join, an absorbed fan-out, a unique
  test reported as unproven.
* **missed**: nothing at the locator.

Post-fix *alarms* are the warnings on the post-fix version that a locator does not excuse:
the code is believed fixed, so they approximate false alarms.

Run ``python -m tests.replay`` to print the scorecard, ``--update`` to rewrite
``expected.json`` after an intended change.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from glob import glob
from typing import TYPE_CHECKING, Any

import yaml

from grainlint.analyzer import Analysis, Analyzer, Options
from grainlint.dbt import analyze_manifest, load_manifest
from grainlint.diagnostics import join_diagnostic

from .fixture import read, read_raw
from .upstream import FETCH, REPOS, blobs, cached

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
CASES = os.path.join(HERE, "cases.yaml")
EXPECTED = os.path.join(HERE, "expected.json")

#: finding codes that count as a warning about the bug
STRONG = frozenset({"GL02", "GL05", "GL08", "DECL"})
#: the configurations every case is scored under: grainlint's defaults, and with the Dune convention pack
CONFIGS: dict[str, tuple[str, ...]] = {"default": (), "dune": ("dune",)}
VERDICTS = ("caught", "partial", "missed")
_RANK = {v: i for i, v in enumerate(VERDICTS)}
#: scorecards computed in this process, printed by conftest.py at the end of a pytest run
LAST_SCORECARD: list[str] = []


@dataclass(frozen=True)
class Finding:
    model: str
    code: str  # GL02 GL03 GL05 GL06 GL08 DECL TEST ERR, GL02i for an absorbed (information-only) fan-out
    line: int | None
    text: str

    @property
    def strong(self) -> bool:
        return self.code in STRONG

    def __str__(self) -> str:
        return f"{self.model}:{self.line or '-'} {self.code} {self.text}"


@dataclass(frozen=True)
class Locator:
    """Where the bug is: a model (or SQL file) and a regex over the finding's text."""

    model: str
    pattern: str
    codes: frozenset[str] | None = None

    def matches(self, f: Finding) -> bool:
        if f.model != self.model or (self.codes is not None and f.code not in self.codes):
            return False
        return re.search(self.pattern, f.text, re.IGNORECASE | re.DOTALL) is not None


@dataclass
class Case:
    id: str
    source: str
    set: str  # tuned | heldout
    url: str
    bug: str
    kind: str  # dbt | sql
    locators: list[Locator]
    select: list[str] = field(default_factory=list)
    vars: dict[str, Any] = field(default_factory=dict)
    dialect: str | None = None
    residual_ok: bool = False
    #: answer ``adapter.get_relation`` offline with "it exists" (the CLI's ``--assume-relations-exist``)
    assume_relations_exist: bool = False
    #: the bug is not one a static grain analysis can see (wrong config, domain semantics): scored, never caught
    out_of_scope: bool = False
    note: str = ""

    @property
    def dir(self) -> str:
        return os.path.join(FIXTURES, self.id)


@dataclass
class Result:
    case: Case
    config: str
    verdict: str
    pre: list[Finding]
    post: list[Finding]
    evidence: list[Finding]
    alarms: list[Finding]
    seconds: float

    def to_dict(self) -> dict[str, Any]:
        # the messages quote join conditions: for code this repository may not carry, only say where
        restricted = self.case.source in REPOS
        evidence = [f"{f.model}:{f.line or '-'} {f.code}" if restricted else str(f) for f in self.evidence]
        return {"verdict": self.verdict, "evidence": evidence,
                "post_alarms": len(self.alarms)}  # fmt: skip


# --------------------------------------------------------------------------- cases


def load_cases(path: str = CASES) -> list[Case]:
    with open(path, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)
    out = []
    for c in doc["cases"]:
        locs = [Locator(x["model"], x["re"], frozenset(x["codes"]) if x.get("codes") else None) for x in c["locators"]]
        out.append(Case(id=c["id"], source=c["source"], set=c["set"], url=c["url"], bug=c["bug"], kind=c["kind"],
                        locators=locs, select=list(c.get("select") or []), vars=dict(c.get("vars") or {}),
                        dialect=c.get("dialect"), residual_ok=bool(c.get("residual_ok")),
                        assume_relations_exist=bool(c.get("assume_relations_exist")),
                        out_of_scope=bool(c.get("out_of_scope")), note=c.get("note") or ""))  # fmt: skip
    return out


def available(case: Case) -> bool:
    """Whether the case can run: all of its SQL is in this repository or has been downloaded."""
    if case.kind == "sql":
        return True
    return all(cached(b) for ph in ("pre", "post") for b in blobs(read_raw(os.path.join(case.dir, f"{ph}.json.gz"))))


# --------------------------------------------------------------------------- findings


def _from_analysis(model: str, a: Analysis | None) -> list[Finding]:
    out: list[Finding] = []
    if a is None:
        return out
    for s in a.selects:
        for j in s.joins:
            code = join_diagnostic(j).code
            if code == "GL02" and not j.fans_out:
                code = "GL02i"
            if code in ("GL02", "GL02i", "GL03", "GL06"):
                out.append(Finding(model, code, j.line, f"{j.scope}: {j.right_name}: {j.message}"))
    out += [Finding(model, "GL05", i.line, i.message) for i in a.issues if i.code == "fanout-aggregate"]
    return out


def findings_dbt(data: Mapping[str, Any], case: Case, conventions: Sequence[str]) -> list[Finding]:
    m = load_manifest(data)
    pa = analyze_manifest(m, vars={**(data.get("project_vars") or {}), **case.vars}, select=case.select,
                          env_vars={}, conventions=list(conventions),
                          assume_relations_exist=case.assume_relations_exist)  # fmt: skip
    out: list[Finding] = []
    for r in pa.models():
        if r.status != "ok":
            out.append(Finding(r.name, "ERR", None, f"{r.status}: {r.error or ''}"))
        out += _from_analysis(r.name, r.analysis)
        for d in r.declared:
            if d.verdict in ("narrower", "coarser", "unproven", "nullable"):
                code = "GL08" if d.verdict == "nullable" else "DECL"
                out.append(Finding(r.name, code, None, f"{d.source} ({', '.join(d.columns)}) {d.verdict}: {d.detail}"))
        for t in r.tests:
            if t.test.kind == "unique" and t.verdict == "unproven":
                out.append(
                    Finding(r.name, "TEST", None, f"{t.test.name} ({', '.join(t.test.columns)}) unproven: {t.note}")
                )
    return out


def findings_sql(files: Iterable[str], case: Case) -> list[Finding]:
    out: list[Finding] = []
    for path in sorted(files):
        name = os.path.splitext(os.path.basename(path))[0]
        with open(path, encoding="utf-8") as fh:
            a = Analyzer(None, case.dialect, Options()).analyze(fh.read(), name="query")
        if a.error:
            out.append(Finding(name, "ERR", None, a.error))
        out += _from_analysis(name, a)
    return out


def findings(case: Case, phase: str, conventions: Sequence[str] = ()) -> list[Finding]:
    if case.kind == "sql":
        return findings_sql(glob(os.path.join(case.dir, phase, "*.sql")), case)
    return findings_dbt(read(os.path.join(case.dir, f"{phase}.json.gz")), case, conventions)


# --------------------------------------------------------------------------- scoring


def score(case: Case, pre: list[Finding], post: list[Finding]) -> tuple[str, list[Finding], list[Finding]]:
    """The verdict, the pre-fix findings that earned it, and the post-fix alarms."""

    def at(fs: list[Finding]) -> list[Finding]:
        return [f for f in fs if any(loc.matches(f) for loc in case.locators)]

    pre_at, post_at = at(pre), at(post)
    pre_strong = [f for f in pre_at if f.strong]
    post_strong = [f for f in post_at if f.strong]
    # a post-fix version grainlint could not analyse says nothing about whether the warning cleared
    located = {loc.model for loc in case.locators}
    post_failed = any(f.code == "ERR" and f.model in located for f in post)
    if pre_strong and (not post_strong or case.residual_ok) and not post_failed:
        verdict, evidence = "caught", pre_strong
    elif pre_at:
        verdict, evidence = "partial", pre_strong or pre_at
    else:
        verdict, evidence = "missed", []
    excused = set(post_at) if case.residual_ok else set()
    alarms = [f for f in post if f.strong and f not in excused]
    return verdict, evidence, alarms


def run_case(case: Case, config: str) -> Result:
    t = time.time()
    conv = CONFIGS[config] if case.source == "spellbook" else ()
    pre, post = findings(case, "pre", conv), findings(case, "post", conv)
    verdict, evidence, alarms = score(case, pre, post)
    return Result(case, config, verdict, pre, post, evidence, alarms, time.time() - t)


def run_all(cases: Iterable[Case], configs: Iterable[str] = tuple(CONFIGS),
            jobs: int | None = None) -> dict[str, dict[str, Result]]:  # fmt: skip
    """``{config: {case id: result}}``, in the order of ``cases``.

    The convention pack only applies to Spellbook, so the other sources are run once and their
    result is shared between configurations. ``jobs`` processes run the cases (default: up to 4).
    """
    cases = list(cases)
    configs = list(configs)
    units = [(c, cfg) for c in cases for cfg in (configs if c.source == "spellbook" else configs[:1])]
    jobs = jobs or min(4, os.cpu_count() or 1)
    # the slowest cases first, so that one of them does not start last
    units.sort(key=lambda u: -_COST.get(u[0].id, 0))
    done: dict[tuple[str, str], Result] = {}
    if jobs > 1 and len(units) > 1:
        from concurrent.futures import ProcessPoolExecutor

        with ProcessPoolExecutor(jobs) as pool:
            for (c, cfg), r in zip(units, pool.map(_run_unit, units), strict=True):
                done[c.id, cfg] = r
    else:
        for c, cfg in units:
            done[c.id, cfg] = run_case(c, cfg)
    out: dict[str, dict[str, Result]] = {cfg: {} for cfg in configs}
    for cfg in configs:
        for c in cases:
            r = done.get((c.id, cfg)) or done[c.id, configs[0]]
            out[cfg][c.id] = r
    return out


def _run_unit(unit: tuple[Case, str]) -> Result:
    return run_case(*unit)


#: rough seconds per case (whole upstream projects to type), to schedule the slow ones first
_COST = {"sb_9371": 14, "sb_8749": 8, "sb_9555": 8, "sb_10047": 4, "sb_9928": 2, "sb_7083": 1}
#: the cases left out of the quick subset (see test_replay.py)
HEAVY = frozenset(c for c, s in _COST.items() if s >= 2)


# --------------------------------------------------------------------------- report


def tally(results: Iterable[Result]) -> dict[str, int]:
    rs = list(results)
    d = {v: sum(1 for r in rs if r.verdict == v) for v in VERDICTS}
    d["post_alarms"] = sum(len(r.alarms) for r in rs)
    d["cases"] = len(rs)
    return d


def scorecard(results: Mapping[str, Mapping[str, Result]], verbose: bool = False) -> str:
    lines: list[str] = []
    for subset in ("tuned", "heldout"):
        lines.append(f"## {subset}" + (" (never used to tune grainlint)" if subset == "heldout" else ""))
        lines.append("")
        lines.append("| config | cases | caught | partial | missed | post-fix alarms |")
        lines.append("|---|---|---|---|---|---|")
        for config, rs in results.items():
            t = tally(r for r in rs.values() if r.case.set == subset)
            lines.append(
                f"| {config} | {t['cases']} | {t['caught']} | {t['partial']} | {t['missed']} | {t['post_alarms']} |"
            )
        lines.append("")
        by_source: dict[str, list[Result]] = {}
        first = next(iter(results.values()))
        for r in first.values():
            if r.case.set == subset:
                by_source.setdefault(r.case.source, []).append(r)
        lines.append("| source | cases | " + " | ".join(f"{c} caught/partial/missed" for c in results) + " |")
        lines.append("|---|---|" + "---|" * len(results))
        for src, rs0 in sorted(by_source.items()):
            cells = []
            for config in results:
                t = tally(results[config][r.case.id] for r in rs0)
                cells.append(f"{t['caught']}/{t['partial']}/{t['missed']}")
            lines.append(f"| {src} | {len(rs0)} | " + " | ".join(cells) + " |")
        lines.append("")
    lines.append("## cases")
    lines.append("")
    lines.append("| case | set | " + " | ".join(results) + " | alarms | evidence (pre-fix, first config) |")
    lines.append("|---|---|" + "---|" * len(results) + "---|---|")
    first = next(iter(results.values()))
    for cid, r in first.items():
        verdicts = " | ".join(results[c][cid].verdict for c in results)
        alarms = "/".join(str(len(results[c][cid].alarms)) for c in results)
        ev = "; ".join(str(f)[:160] for f in r.evidence[: 1 if not verbose else 5]).replace("|", "\\|")
        lines.append(f"| {cid} | {r.case.set} | {verdicts} | {alarms} | {ev} |")
    return "\n".join(lines) + "\n"


def expected_dict(results: Mapping[str, Mapping[str, Result]]) -> dict[str, Any]:
    out: dict[str, Any] = {"comment": "written by python -m tests.replay --update; see bench.py", "configs": {}}
    for config, rs in results.items():
        out["configs"][config] = {cid: r.to_dict() for cid, r in sorted(rs.items())}
    return out


def load_expected(path: str = EXPECTED) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        data: dict[str, Any] = json.load(fh)
    return data


def regressions(results: Mapping[str, Mapping[str, Result]], expected: Mapping[str, Any]) -> list[str]:
    """What got worse than ``expected.json``: a lower verdict, or more post-fix alarms."""
    out = []
    for config, rs in results.items():
        exp = expected["configs"].get(config, {})
        for cid, r in rs.items():
            e = exp.get(cid)
            if e is None:
                out.append(f"{config} {cid}: not in expected.json (run python -m tests.replay --update)")
                continue
            if _RANK[r.verdict] > _RANK[e["verdict"]]:
                out.append(f"{config} {cid}: {e['verdict']} -> {r.verdict}; was: {e['evidence'][:2]}")
            if len(r.alarms) > e["post_alarms"]:
                new = "; ".join(str(f)[:200] for f in r.alarms)
                out.append(f"{config} {cid}: post-fix alarms {e['post_alarms']} -> {len(r.alarms)}: {new}")
    return out


def improvements(results: Mapping[str, Mapping[str, Result]], expected: Mapping[str, Any]) -> list[str]:
    out = []
    for config, rs in results.items():
        exp = expected["configs"].get(config, {})
        for cid, r in rs.items():
            e = exp.get(cid)
            if e and (_RANK[r.verdict] < _RANK[e["verdict"]] or len(r.alarms) < e["post_alarms"]):
                out.append(f"{config} {cid}: {e['verdict']}/{e['post_alarms']} -> {r.verdict}/{len(r.alarms)}")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m tests.replay", description=__doc__.split("\n")[0])
    p.add_argument("cases", nargs="*", help="case ids (default: all)")
    p.add_argument("--update", action="store_true", help="rewrite expected.json with the current verdicts")
    p.add_argument("--show", action="store_true", help="print every finding of the selected cases")
    p.add_argument("--config", choices=list(CONFIGS), action="append", help="score only these configurations")
    p.add_argument("-o", "--output", help="also write the scorecard (markdown) to this file")
    p.add_argument("-j", "--jobs", type=int, help="processes (default: up to 4)")
    args = p.parse_args(argv)
    selected = [c for c in load_cases() if not args.cases or c.id in args.cases]
    cases = [c for c in selected if available(c)]
    if len(cases) < len(selected):
        print(f"{len(selected) - len(cases)} of {len(selected)} cases need upstream SQL that is not downloaded: "
              f"run {FETCH}", file=sys.stderr)  # fmt: skip
        if args.update or not cases:
            return 2
    t = time.time()
    results = run_all(cases, args.config or tuple(CONFIGS), args.jobs)
    card = scorecard(results, verbose=bool(args.cases))
    if len(cases) < len(selected):
        card = f"{len(cases)} of {len(selected)} cases; for the others run {FETCH}\n\n{card}"
    print(card)
    if args.show:
        for config, rs in results.items():
            for r in rs.values():
                print(f"### {config} {r.case.id}: {r.verdict}")
                for ph, fs in (("pre", r.pre), ("post", r.post)):
                    for f in fs:
                        print(f"  {ph} {f}"[:400])
    print(f"{len(cases)} cases in {time.time() - t:.1f}s", file=sys.stderr)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(card)
    if args.update:
        if args.cases or args.config:
            print("--update needs every case and configuration", file=sys.stderr)
            return 2
        with open(EXPECTED, "w", encoding="utf-8") as fh:
            json.dump(expected_dict(results), fh, indent=1)
            fh.write("\n")
        return 0
    if os.path.exists(EXPECTED):
        exp = load_expected()
        for line in improvements(results, exp):
            print("improved:", line, file=sys.stderr)
        bad = regressions(results, exp)
        for line in bad:
            print("REGRESSION:", line, file=sys.stderr)
        return 1 if bad else 0
    return 0
