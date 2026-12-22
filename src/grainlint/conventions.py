"""Naming conventions as assumed facts: keys and dependencies of relations nobody declared.

A raw table has no dbt test, so its grain is unknown and every join to it is an
unknown-granularity join.  Often the platform guarantees a key by convention: every Dune
decoded event table ``<project>_<chain>.<Contract>_evt_<Event>`` has one row per
``(evt_tx_hash, evt_index)``.  A *convention pack* states such rules once::

    name: mywarehouse
    rules:
      - match: "raw_*.*_events"          # glob on <schema or source name>.<table>
        exclude: "raw_legacy.*"
        unique: [[event_id]]             # unique where non-NULL, like a dbt unique test
        keys: [[batch_id, line_no]]      # unique with NULL counted as a value
        depends: {event_id: [occurred_at, user_id]}   # holds for rows whose event_id is not NULL
        nullable: [parent_id]            # NULL on some rows: no good in a MERGE key (GL08)
      - match: "*"
        scope: any                       # every relation that has these columns, CTEs included
        derived: {order_date: [order_month]}          # computed from it: holds for NULL too

The facts are **assumptions**, not proofs: grainlint does not see the data.  Every key or
dependency taken from a pack carries ``convention:<pack>`` in its basis, a test proven with
its help lists it among its assumptions, and ``--strict`` ignores all packs.
"""

from __future__ import annotations

import fnmatch
import json
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .props import FD, Cond, Key, Props, _prune
from .relation import RelType, norm


@dataclass(frozen=True)
class Rule:
    match: str
    exclude: tuple[str, ...] = ()
    unique: tuple[tuple[str, ...], ...] = ()
    keys: tuple[tuple[str, ...], ...] = ()
    depends: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = ()
    derived: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = ()
    not_null: tuple[str, ...] = ()
    nullable: tuple[str, ...] = ()
    #: "source": raw tables (dbt sources, tables no catalog knows).  "any": every relation
    scope: str = "source"

    def matches(self, names: Iterable[str]) -> bool:
        ns = [n.lower() for n in names]
        return any(fnmatch.fnmatchcase(n, self.match) for n in ns) and not any(
            fnmatch.fnmatchcase(n, x) for n in ns for x in self.exclude
        )


@dataclass(frozen=True)
class Conventions:
    packs: tuple[tuple[str, tuple[Rule, ...]], ...] = ()

    def __bool__(self) -> bool:
        return bool(self.packs)

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.packs]

    def apply(self, rel: RelType, names: Sequence[str], source: bool) -> RelType:
        """``rel`` plus what the packs assume about a relation called ``names`` (``schema.table`` spellings)."""
        keys: list[Key] = []
        fds: list[FD] = []
        nn: set[str] = set()
        nulls: set[str] = set()
        for pack, rules in self.packs:
            basis = frozenset([f"convention:{pack}"])
            for r in rules:
                if (r.scope != "any" and not source) or not r.matches(names):
                    continue
                keys += [Key(frozenset(k), False, basis) for k in r.unique]
                keys += [Key(frozenset(k), True, basis) for k in r.keys]
                fds += [FD(frozenset(lhs), frozenset(rhs), lax=True, basis=basis) for lhs, rhs in r.depends]
                fds += [FD(frozenset(lhs), frozenset(rhs), basis=basis) for lhs, rhs in r.derived]
                nn |= set(r.not_null)
                nulls |= set(r.nullable)
        if not rel.open:
            # a relation whose columns are all known: only what can be said in terms of them
            have = frozenset(rel.columns)
            keys = [k for k in keys if k.cols <= have]
            fds = [
                FD(fd.lhs, fd.rhs & have, fd.lax, fd.nn_rhs, fd.basis) for fd in fds if fd.lhs <= have and fd.rhs & have
            ]
            nn &= have
            nulls &= have
        p = rel.props
        fds = [fd for fd in fds if fd not in p.fds]
        remarks = tuple(
            Cond(c, "null", None) for c in sorted(nulls) if not any(x.op == "null" and x.term == c for x in p.conds)
        )
        if not keys and not fds and not nn and not remarks:
            return rel
        notnull = p.notnull | frozenset(nn)
        allkeys = [Key(k.cols, k.strict or k.cols <= notnull, k.basis) for k in list(p.keys) + keys]
        return RelType(rel.columns, rel.open,
                       Props(tuple(_prune(allkeys)), p.fds + tuple(fds), notnull, p.consts, p.conds + remarks, p.ranges))  # fmt: skip


def _cols(v: Any) -> tuple[str, ...]:
    if isinstance(v, str):
        v = [v]
    return tuple(norm(str(c)) for c in v)


def _rule(spec: Mapping[str, Any]) -> Rule:
    if "match" not in spec:
        raise ValueError(f"a convention rule needs a 'match' pattern: {dict(spec)!r}")
    unknown = set(spec) - {"match", "exclude", "unique", "keys", "depends", "derived", "not_null", "nullable", "scope"}
    if unknown:
        raise ValueError(f"unknown key(s) {sorted(unknown)} in convention rule {spec.get('match')!r}")
    ex = spec.get("exclude") or ()

    def deps(key: str) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
        return tuple(
            (tuple(norm(c) for c in str(lhs).split(",")), _cols(rhs)) for lhs, rhs in (spec.get(key) or {}).items()
        )

    scope = str(spec.get("scope") or "source")
    if scope not in ("source", "any"):
        raise ValueError(f"scope must be 'source' or 'any', not {scope!r}")
    return Rule(
        match=str(spec["match"]).lower(), exclude=tuple(str(x).lower() for x in ([ex] if isinstance(ex, str) else ex)),
        unique=tuple(_cols(k) for k in spec.get("unique") or ()), keys=tuple(_cols(k) for k in spec.get("keys") or ()),
        depends=deps("depends"), derived=deps("derived"),
        not_null=_cols(spec.get("not_null") or ()), nullable=_cols(spec.get("nullable") or ()), scope=scope,
    )  # fmt: skip


#: Dune (Spellbook).  Decoded tables are one row per log / call trace / instruction; the block
#: columns of such a row are those of its transaction.  The day and month columns every spell
#: carries are functions of the block time.
DUNE = {
    "name": "dune",
    "rules": [
        {"match": "*_solana.*_call_*",
         "keys": [["call_tx_id", "call_outer_instruction_index", "call_inner_instruction_index"]],
         "nullable": ["call_inner_instruction_index"],
         "depends": {"call_tx_id": ["call_block_slot", "call_block_time", "call_block_date"]}},
        # inner_instruction_index is NULL for a top-level instruction: NULL is one of the values
        {"match": "solana.instruction_calls",
         "keys": [["tx_id", "outer_instruction_index", "inner_instruction_index"]],
         "nullable": ["inner_instruction_index"],
         "depends": {"tx_id": ["block_slot", "block_time", "block_date"]}},
        {"match": "*.*_evt_*", "exclude": ["*_solana.*"],
         "unique": [["evt_tx_hash", "evt_index"]],
         "depends": {"evt_tx_hash": ["evt_block_number", "evt_block_time", "evt_block_date"],
                     "evt_block_number": ["evt_block_time", "evt_block_date"]}},
        {"match": "*.*_call_*", "exclude": ["*_solana.*"],
         "unique": [["call_tx_hash", "call_trace_address"]],
         "depends": {"call_tx_hash": ["call_block_number", "call_block_time", "call_block_date"],
                     "call_block_number": ["call_block_time", "call_block_date"]}},
        {"match": "*.logs", "exclude": ["solana.*"],
         "unique": [["tx_hash", "index"]],
         "depends": {"tx_hash": ["block_number", "block_time", "block_date"], "block_number": ["block_time", "block_date"]}},
        {"match": "*.traces", "exclude": ["solana.*"],
         "unique": [["tx_hash", "trace_address"]],
         "depends": {"tx_hash": ["block_number", "block_time", "block_date"], "block_number": ["block_time", "block_date"]}},
        {"match": "*", "scope": "any",
         "derived": {"block_time": ["block_date", "block_month"], "block_date": ["block_month"]}},
    ],
}  # fmt: skip

BUILTIN: dict[str, Mapping[str, Any]] = {"dune": DUNE}


def load_conventions(specs: Iterable[str | Mapping[str, Any]] | None) -> Conventions:
    """Packs by built-in name (``dune``), file path (YAML or JSON) or as mappings."""
    packs: list[tuple[str, tuple[Rule, ...]]] = []
    for item in specs or ():
        spec: Any = item
        if isinstance(item, str):
            if item in BUILTIN:
                spec = BUILTIN[item]
            elif os.path.exists(item):
                with open(item, encoding="utf-8") as fh:
                    text = fh.read()
                if item.endswith((".yml", ".yaml")):
                    import yaml

                    data = yaml.safe_load(text) or {}
                else:
                    data = json.loads(text)
                data.setdefault("name", os.path.splitext(os.path.basename(item))[0])
                spec = data
            else:
                raise ValueError(
                    f"unknown convention pack {item!r}: not a file, and the built-in packs are {sorted(BUILTIN)}"
                )
        if not isinstance(spec, Mapping) or not isinstance(spec.get("rules"), list):
            # a malformed pack file is a bad value for --conventions, so ValueError like the other cases
            raise ValueError("a convention pack is a mapping with a 'rules' list")  # noqa: TRY004
        packs.append((str(spec.get("name") or "custom"), tuple(_rule(r) for r in spec["rules"])))
    return Conventions(tuple(packs))
