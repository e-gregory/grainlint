"""Offline rendering of dbt model SQL from ``raw_code``.

``dbt parse`` writes a manifest without ``compiled_code`` (compiling needs a
warehouse connection).  Everything needed to render most models is in the
manifest though: the model's Jinja, every macro's source, and the resolved
relation names.  This module is a small, dependency-light stand-in for dbt's
compiler.  There is no database, so anything a macro asks one (``run_query``,
``adapter.get_columns_in_relation``, ``adapter.get_relation``, ...) gets an
*unknown* answer (:class:`_Unknown`, :class:`_UnknownList`) rather than an empty
one.  The rule the caller enforces: **an answer nobody gave must not create
facts**.

* An unknown answer pasted into the SQL as a value renders as
  :data:`~grainlint.analyzer.DB_VALUE`, a constant of unknown value.
* An unknown answer that decides the *shape* of the SQL (a loop over the
  columns of a relation, ``{% if relation is none %}``) is recorded in
  :attr:`Renderer.db_shape`; nothing is inferred from such a render.
* A few widely used macros have stand-ins that do not need the answer and can
  only claim less than the real SQL (``dbt_utils.star`` gives ``*``,
  ``fivetran_utils.fill_staging_columns`` selects every column by name).

It is deliberately forgiving: anything it cannot render raises
:class:`RenderError` and the model is reported as "not analysed".
"""

from __future__ import annotations

import datetime  # noqa: ICN001 - dbt's Jinja context exposes the module itself as modules.datetime
import itertools
import json
import os
import re
from typing import TYPE_CHECKING, Any, cast

try:  # pragma: no cover - exercised implicitly
    import jinja2
    import jinja2.ext
    import jinja2.sandbox
except ImportError:  # pragma: no cover
    jinja2 = None  # type: ignore[assignment]  # optional dependency: Renderer checks for it first


from grainlint.analyzer import DB_VALUE

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping


class RenderError(Exception):
    pass


class _Return(Exception):
    def __init__(self, value: Any):
        self.value = value


_ADAPTER_CHAIN = {
    "snowflake": ["snowflake", "default"],
    "bigquery": ["bigquery", "default"],
    "postgres": ["postgres", "default"],
    "redshift": ["redshift", "postgres", "default"],
    "databricks": ["databricks", "spark", "default"],
    "spark": ["spark", "default"],
    "duckdb": ["duckdb", "postgres", "default"],
    "trino": ["trino", "default"],
    "athena": ["athena", "default"],
    "clickhouse": ["clickhouse", "default"],
    "sqlserver": ["sqlserver", "default"],
    "fabric": ["fabric", "sqlserver", "default"],
}


class Relation:
    """Minimal stand-in for ``dbt.adapters.base.BaseRelation``."""

    def __init__(self, database: str | None, schema: str | None, identifier: str | None, rendered: str | None = None,
                 type: str | None = None):  # fmt: skip
        self.database = database
        self.schema = schema
        self.identifier = identifier
        self.name = identifier
        self.table = identifier
        self.type = type
        self._rendered = rendered

    def __str__(self) -> str:
        if self._rendered:
            return self._rendered
        return ".".join(p for p in (self.database, self.schema, self.identifier) if p)

    render = __str__

    def include(self, database: bool = True, schema: bool = True, identifier: bool = True) -> Relation:
        parts = [
            p
            for p, keep in ((self.database, database), (self.schema, schema), (self.identifier, identifier))
            if keep and p
        ]
        return Relation(self.database if database else None, self.schema if schema else None,
                        self.identifier if identifier else None, ".".join(parts))  # fmt: skip

    def quote(self, **_: Any) -> Relation:
        return self

    def replace_path(self, **kw: Any) -> Relation:
        return Relation(
            kw.get("database", self.database), kw.get("schema", self.schema), kw.get("identifier", self.identifier)
        )

    def incorporate(self, **_: Any) -> Relation:
        return self

    is_table = True
    is_view = False
    is_cte = False

    def __eq__(self, other: object) -> bool:
        return str(self) == str(other)

    def __hash__(self) -> int:
        return hash(str(self))

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__"):
            raise AttributeError(item)
        return None


class _Obj:
    """Attribute bag whose unknown attributes are permissive no-ops."""

    def __init__(self, **kw: Any):
        self.__dict__.update(kw)

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__"):
            raise AttributeError(item)
        return _noop

    def get(self, key: str, default: Any = None) -> Any:
        return self.__dict__.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self.__dict__.get(key)

    def __contains__(self, key: str) -> bool:
        return key in self.__dict__


def _noop(*_: Any, **__: Any) -> Any:
    return None


class _Unknown:
    """An answer only the database has: the result of a query that was never run.

    Used as a *value* (``where loaded_at > '{{ max_loaded_at }}'``) it renders as
    :data:`~grainlint.analyzer.DB_VALUE`, which the analyzer reads as a constant whose value it
    does not know.  Used to decide the *shape* of the SQL (iterated, measured, tested,
    compared: ``{% for c in columns %}``, ``{% if rows %}``) it behaves as empty, and the use
    is recorded: SQL whose shape rests on an answer nobody gave is not evidence of anything.
    """

    def __init__(self, renderer: Renderer, call: str):
        self.__dict__["_r"] = renderer
        self.__dict__["_call"] = call

    def _shape(self) -> None:
        self._r.db_shape.add(self._call)

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__"):
            raise AttributeError(item)
        return self

    def __getitem__(self, key: Any) -> Any:
        return self

    def __call__(self, *_: Any, **__: Any) -> Any:
        return self

    def __iter__(self) -> Iterator[Any]:
        self._shape()
        return iter(())

    def __len__(self) -> int:
        self._shape()
        return 0

    def __bool__(self) -> bool:
        self._shape()
        return False

    def __contains__(self, item: Any) -> bool:
        self._shape()
        return False

    def __eq__(self, other: object) -> bool:
        self._shape()
        return False

    def __ne__(self, other: object) -> bool:
        self._shape()
        return True

    def _compare(self, other: object) -> bool:
        self._shape()
        return False

    __lt__ = __le__ = __gt__ = __ge__ = _compare

    def __hash__(self) -> int:
        return id(self)

    def __int__(self) -> int:
        self._shape()
        return 0

    def __float__(self) -> float:
        self._shape()
        return 0.0

    def _same(self, *_: Any) -> Any:
        return self

    __add__ = __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = __truediv__ = __rtruediv__ = _same
    __floordiv__ = __rfloordiv__ = __mod__ = __neg__ = _same

    def __str__(self) -> str:
        # numbered: two values the database would have given are not known to be equal
        self._r.db_values += 1
        return f"{DB_VALUE}{self._r.db_values}"


class _UnknownList(list[Any]):
    """A list only the database knows (the columns of a relation, the values of a column).

    It stands in as empty, or as the caller's ``default``, and records that the SQL's shape
    depends on it as soon as anything loops over it, measures it or searches it.  One element
    (``values[0]``) is an unknown value.
    """

    def __init__(self, renderer: Renderer, call: str, items: Any = ()):
        super().__init__(items or ())
        self._r = renderer
        self._call = call

    def _shape(self) -> None:
        self._r.db_shape.add(self._call)

    def __iter__(self) -> Iterator[Any]:
        self._shape()
        return super().__iter__()

    def __len__(self) -> int:
        self._shape()
        return super().__len__()

    def __contains__(self, item: Any) -> bool:
        self._shape()
        return super().__contains__(item)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, slice):
            return _UnknownList(self._r, self._call, super().__getitem__(key))
        return _Unknown(self._r, self._call)  # one of the values: unknown, but only a value

    def __eq__(self, other: object) -> bool:
        self._shape()
        return super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        self._shape()
        return super().__ne__(other)

    __hash__ = None

    def __str__(self) -> str:
        self._shape()
        return super().__str__()


class _Adapter(_Obj):
    """``adapter``: what is not implemented here is a question for the database."""

    def __init__(self, renderer: Renderer, **kw: Any):
        super().__init__(**kw)
        self.__dict__["_r"] = renderer

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__"):
            raise AttributeError(item)
        r = self.__dict__["_r"]

        def ask(*_: Any, **__: Any) -> Any:
            r.db_calls.add(item)
            return _Unknown(r, item)

        return ask


class _Column:
    """Minimal stand-in for ``dbt.adapters.base.Column``: a documented column with no known type."""

    def __init__(self, name: str):
        self.name = name
        self.column = name
        self.quoted = f'"{name}"'
        self.data_type = ""
        self.dtype = ""

    def __str__(self) -> str:
        return self.name

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__"):
            raise AttributeError(item)
        return _noop


class _Config:
    def __init__(self, cfg: Mapping[str, Any]):
        self._cfg = dict(cfg)

    def __call__(self, *args: Any, **kwargs: Any) -> str:
        return ""

    def get(self, key: str, default: Any = None, validator: Any = None) -> Any:
        v = self._cfg.get(key)
        return default if v is None else v

    def require(self, key: str, validator: Any = None) -> Any:
        return self._cfg.get(key)

    def set(self, *_: Any, **__: Any) -> str:
        return ""

    def persist_relation_docs(self) -> bool:
        return False

    def persist_column_docs(self) -> bool:
        return False

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__"):
            raise AttributeError(item)
        return self._cfg.get(item)


class _Namespace:
    def __init__(self, name: str, macros: dict[str, Callable[..., Any]]):
        self._name = name
        self._macros = macros

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__"):
            raise AttributeError(item)
        try:
            return self._macros[item]
        except KeyError:
            raise RenderError(f"macro {self._name}.{item} not found") from None

    def get(self, item: str, default: Any = None) -> Any:
        return self._macros.get(item, default)

    def __contains__(self, item: str) -> bool:
        return item in self._macros

    def __getitem__(self, item: str) -> Any:
        return getattr(self, item)

    def __setitem__(self, item: str, macro: Callable[..., Any]) -> None:
        self._macros[item] = macro


#: Macros that render ``select * from <relation>`` (or a UNION ALL of such) when
#: ``adapter.get_relation`` finds the relation, and an empty relation when it does not.  Inside
#: them the relation is taken to exist: an empty relation satisfies every key, so reading the
#: named relation instead can only claim less.
_READS_RELATION_IF_PRESENT = {("fivetran_utils", "union_connections"), ("fivetran_utils", "union_data")}

#: Macros that query the database to write a WHERE predicate (a pruning range for a MERGE).
#: Offline they render as ``1=1``.
_PREDICATES = {("fsc_utils", "dynamic_range_predicate")}

_MACRO_RE = re.compile(r"{%-?\s*macro\s+([A-Za-z_][A-Za-z0-9_]*)")


class _Macro:
    """Lazily compiled dbt macro; turns dbt's ``return()`` into a Python return."""

    def __init__(self, renderer: Renderer, package: str, name: str, sql: str):
        self.r = renderer
        self.package = package
        self.name = name
        self.sql = sql
        self._fn: Any = None

    def _compile(self) -> Any:
        if self._fn is None:
            try:
                tpl = self.r.env.from_string(self.sql, globals=self.r.package_globals(self.package))
                # Jinja does not export names starting with "_" from a template module, but dbt
                # macros such as ``_as_helper`` are ordinary macros: read them from the context
                ctx = tpl.new_context()
                for _ in tpl.root_render_func(ctx):
                    pass
                self._fn = ctx.vars.get(self.name)
            except jinja2.TemplateError as e:
                raise RenderError(f"macro {self.package}.{self.name}: {e}") from e
            if self._fn is None:
                raise RenderError(f"macro {self.package}.{self.name} could not be loaded")
        return self._fn

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        fn = self._compile()
        self.r.depth += 1
        if self.r.depth > 200:
            self.r.depth = 0
            raise RenderError("macro recursion too deep")
        assume = (self.package, self.name) in _READS_RELATION_IF_PRESENT
        self.r.assume_exists += assume
        try:
            return fn(*args, **kwargs)
        except _Return as ret:
            return ret.value
        finally:
            self.r.depth -= 1
            self.r.assume_exists -= assume


class Renderer:
    """Renders model SQL using the macros stored in a manifest."""

    def __init__(self, macros: Mapping[str, Mapping[str, Any]], *, adapter_type: str = "snowflake",
                 project_name: str = "", vars: Mapping[str, Any] | None = None, target: Mapping[str, Any] | None = None,
                 resolve_ref: Callable[..., Relation] | None = None, resolve_source: Callable[..., Relation] | None = None,
                 env_vars: Mapping[str, str] | None = None, graph: Mapping[str, Any] | None = None,
                 execute: bool = True, columns_for: Callable[[Any], list[str]] | None = None,
                 relations_exist: bool = False):  # fmt: skip
        if jinja2 is None:  # pragma: no cover
            raise RenderError("jinja2 is required to render models without compiled_code (pip install grainlint[dbt])")
        self.adapter_type = adapter_type
        self.project_name = project_name
        self.vars = dict(vars or {})
        self.env_vars = dict(env_vars) if env_vars is not None else dict(os.environ)
        self.resolve_ref = resolve_ref or (lambda *a, **k: Relation(None, None, a[-1]))
        self.resolve_source = resolve_source or (lambda a, b: Relation(None, a, b))
        self.depth = 0
        self.incremental = False
        self.execute = execute
        #: documented column names of a relation (from the manifest), used where dbt would ask the database
        self.columns_for = columns_for or (lambda rel: [])
        #: what the last render asked of the database; when the result does not parse, this explains why
        self.db_calls: set[str] = set()
        #: the questions whose (unknown) answer decided the shape of the last render's SQL
        self.db_shape: set[str] = set()
        #: > 0 while inside a macro of :data:`_READS_RELATION_IF_PRESENT`
        self.assume_exists = 0
        #: answer ``adapter.get_relation`` with "it exists" (the caller's explicit assumption)
        self.relations_exist = relations_exist
        #: database questions the last render answered by assumption
        self.db_assumed: set[str] = set()
        #: unknown values pasted into the last render's SQL (each gets its own number)
        self.db_values = 0
        self.graph = graph or {}
        self.env = jinja2.Environment(extensions=["jinja2.ext.do", "jinja2.ext.loopcontrols"], autoescape=False)
        self.env.filters.update(as_bool=lambda x: x, as_native=lambda x: x, as_number=lambda x: x, as_text=lambda x: x)
        self._render_mode: dict[str, Any] = {
            "is_incremental": lambda: self.incremental,
            "should_full_refresh": lambda: False,
        }
        self.packages: dict[str, dict[str, _Macro]] = {}
        for m in macros.values():
            sql = m.get("macro_sql") or ""
            name = m.get("name") or ""
            found = _MACRO_RE.search(sql)
            if not found or found.group(1) != name:
                continue  # tests, materializations, docs blocks
            self.packages.setdefault(m.get("package_name") or "", {})[name] = _Macro(
                self, m.get("package_name") or "", name, sql
            )
        self.internal = [p for p in self.packages if p == "dbt" or (p.startswith("dbt_") and p[4:] in _ADAPTER_CHAIN)]
        self._pkg_globals: dict[str, dict[str, Any]] = {}
        tgt = {"name": "prod", "schema": "analytics", "database": "analytics", "type": adapter_type, "profile_name": "default",
               "threads": 1, "warehouse": "wh", "user": "user", "role": "role", "account": "account"}  # fmt: skip
        tgt.update(target or {})
        self.target = _Obj(**tgt)
        self._install_globals()

    # ---------------------------------------------------------------- globals
    def package_globals(self, package: str) -> dict[str, Any]:
        g = self._pkg_globals.get(package)
        if g is None:
            g = dict(self.packages.get(package, {}))
            # whether a render is the incremental one is decided here, not by asking the database
            # whether the target exists: a project's own is_incremental() macro must not shadow it
            g.update(self._render_mode)
            self._pkg_globals[package] = g
        return g

    def _lookup(self, name: str, package: str | None = None) -> _Macro | None:
        order = [package] if package else []
        order += [self.project_name, *self.internal]
        for p in order:
            m = self.packages.get(p or "", {}).get(name)
            if m is not None:
                return m
        return None

    def _dispatch(
        self, macro_name: str, macro_namespace: str | None = None, packages: Any = None
    ) -> Callable[..., Any]:
        if macro_namespace is None and "." in macro_name:
            macro_namespace, macro_name = macro_name.split(".", 1)
        search = [macro_namespace] if macro_namespace else []
        search += [self.project_name, *self.internal]
        if macro_namespace == "dbt":
            search = [self.project_name, *self.internal]
        for prefix in _ADAPTER_CHAIN.get(self.adapter_type, [self.adapter_type, "default"]):
            for p in search:
                m = self.packages.get(p or "", {}).get(f"{prefix}__{macro_name}")
                if m is not None:
                    return m
        raise RenderError(f"no dispatch implementation for {macro_namespace or ''}.{macro_name}")

    def _install_globals(self) -> None:
        g = self.env.globals
        for p in reversed(self.internal):
            g.update(self.packages.get(p, {}))
        g.update(self.packages.get(self.project_name, {}))
        for p, macros in self.packages.items():
            if p:
                g[p] = _Namespace(p, dict(macros))
        if "dbt" in self.packages:
            merged: dict[str, Any] = {}
            for p in reversed(self.internal):
                merged.update(self.packages.get(p, {}))
            g["dbt"] = _Namespace("dbt", merged)

        def ret(value: Any = None) -> None:
            raise _Return(value)

        rendered_vars: dict[str, Any] = {}

        def var(name: str, default: Any = None) -> Any:
            if name in self.vars:
                if name not in rendered_vars:
                    rendered_vars[name] = self._render_value(self.vars[name])
                return rendered_vars[name]
            return default if default is not None else f"var_{name}"

        def env_var(name: str, default: Any = None) -> Any:
            if name in self.env_vars:
                return self.env_vars[name]
            return default if default is not None else name.lower()

        def raise_error(msg: str = "", *_: Any, **__: Any) -> None:
            raise RenderError(f"compiler error raised by macro: {msg}")

        def unknown(name: str) -> _Unknown:
            self.db_calls.add(name)
            return _Unknown(self, name)

        def unknown_list(name: str, items: Any = ()) -> _UnknownList:
            self.db_calls.add(name)
            return _UnknownList(self, name, items if isinstance(items, (list, tuple)) else ())

        self._unknown, self._unknown_list = unknown, unknown_list

        def get_columns_in_relation(relation: Any = None, *_: Any, **__: Any) -> list[_Column]:
            cols = self.columns_for(relation) if relation is not None else []
            if not cols:
                return unknown_list("get_columns_in_relation")
            return [_Column(c) for c in cols]

        def get_relation(database: Any = None, schema: Any = None, identifier: Any = None, *_: Any, **__: Any) -> Any:
            if self.assume_exists:
                return Relation(database, schema, identifier)
            if self.relations_exist:
                self.db_assumed.add("get_relation")
                return Relation(database, schema, identifier, type="table")
            # "does this relation exist?" is a question for the database, and the SQL written for
            # the answer "no" says nothing about the SQL dbt compiles when it does
            self.db_calls.add("get_relation")
            self.db_shape.add("get_relation")
            return None

        adapter = _Adapter(
            self,
            dispatch=self._dispatch,
            type=lambda: self.adapter_type,
            quote=lambda x: f'"{x}"',
            quote_as_configured=lambda x, *a, **k: x,
            get_columns_in_relation=get_columns_in_relation,
            get_relation=get_relation,
            get_missing_columns=lambda *a, **k: unknown_list("get_missing_columns"),
            list_relations_without_caching=lambda *a, **k: unknown_list("list_relations_without_caching"),
            list_relations=lambda *a, **k: unknown_list("list_relations"),
            list_schemas=lambda *a, **k: unknown_list("list_schemas"),
            Relation=Relation,
        )

        def ref(*args: Any, **kwargs: Any) -> Relation:
            return self.resolve_ref(*args, **kwargs)

        def source(*args: Any, **_: Any) -> Relation:
            # keyword arguments such as database=... override where the source lives, not which source it is
            return self.resolve_source(*args)

        def statement(*_: Any, **kwargs: Any) -> str:
            return ""

        def fromjson(s: str, default: Any = None) -> Any:
            try:
                return json.loads(s)
            except Exception:  # noqa: BLE001 - dbt's fromjson returns the default on any failure
                return default

        def fromyaml(s: str, default: Any = None) -> Any:
            try:
                import yaml

                return yaml.safe_load(s)
            except Exception:  # noqa: BLE001 - dbt's fromyaml returns the default on any failure
                return default

        g.update(
            {
                "return": ret,
                "var": var,
                "env_var": env_var,
                "ref": ref,
                "source": source,
                "builtins": _Obj(ref=ref, source=source, config=_Config({})),
                "adapter": adapter,
                "target": self.target,
                "execute": self.execute,
                **self._render_mode,
                "flags": _Obj(FULL_REFRESH=False, WHICH="compile", STORE_FAILURES=False, full_refresh=False),
                "exceptions": _Obj(
                    raise_compiler_error=raise_error,
                    raise_not_implemented=raise_error,
                    warn=_noop,
                    raise_database_error=raise_error,
                ),
                "log": lambda *a, **k: "",
                "print": lambda *a, **k: "",
                "run_query": lambda *a, **k: unknown("run_query"),
                "statement": statement,
                "load_result": lambda *a, **k: unknown("run_query"),
                "store_result": lambda *a, **k: "",
                "modules": _Obj(datetime=datetime, re=re, itertools=itertools),
                "run_started_at": datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc),
                "invocation_id": "00000000-0000-0000-0000-000000000000",
                "dbt_version": "1.0.0",
                "project_name": self.project_name,
                "tojson": lambda v, default=None, sort_keys=False: json.dumps(v, sort_keys=sort_keys, default=str),
                "fromjson": fromjson,
                "fromyaml": fromyaml,
                "toyaml": lambda v, *a, **k: json.dumps(v, default=str),
                "set": lambda v=(), default=None: set(v),
                "set_strict": lambda v=(): set(v),
                "zip": lambda *a, default=None: list(zip(*a, strict=False)),
                "zip_strict": lambda *a: list(zip(*a, strict=False)),  # dbt's "strict" is about errors, not lengths
                "local_md5": lambda s: __import__("hashlib").md5(str(s).encode()).hexdigest(),
                "api": _Obj(
                    Relation=_Obj(
                        create=lambda database=None, schema=None, identifier=None, **k: Relation(
                            database, schema, identifier
                        )
                    ),
                    Column=_Obj(
                        translate_type=lambda t: t,
                        string_type=lambda n=None: "varchar",
                        numeric_type=lambda *a: "numeric",
                    ),
                ),
                "graph": _Obj(
                    nodes=self.graph.get("nodes") or {},
                    sources=self.graph.get("sources") or {},
                    exposures=self.graph.get("exposures") or {},
                    metrics=self.graph.get("metrics") or {},
                ),
                "selected_resources": [],
                "thread_id": "main",
                "context": _Obj(),
            }
        )
        g["dbt_metadata_envs"] = {}
        self._builtin_macros()

    def _builtin_macros(self) -> None:
        """Replacements for macros that need a database at run time."""

        def union_relations(relations: Any = (), column_override: Any = None, include: Any = (), exclude: Any = (),
                            source_column_name: str | None = "_dbt_source_relation", where: str | None = None) -> str:  # fmt: skip
            parts = []
            for rel in relations or []:
                head = f"cast('{rel}' as varchar) as {source_column_name}, " if source_column_name else ""
                cond = f" where {where}" if where else ""
                parts.append(f"(select {head}* from {rel}{cond})")  # noqa: S608 - rendered SQL to analyse, never executed
            return "\n union all \n".join(parts)

        def star(from_: Any = None, relation_alias: Any = False, except_: Any = (), prefix: str = "", suffix: str = "",
                 quote_identifiers: bool = True, **kw: Any) -> str:  # fmt: skip
            alias = kw.get("relation_alias", relation_alias)
            return f"{alias}.*" if alias else "*"

        def star_wrapper(*args: Any, **kwargs: Any) -> str:
            kwargs.pop("from", None)
            kwargs.pop("except", None)
            return star(None, **{k: v for k, v in kwargs.items() if k == "relation_alias"})

        if "dbt_utils" in self.packages:
            ns = self._namespace("dbt_utils")
            ns["union_relations"] = union_relations
            ns["star"] = star_wrapper
            ns["get_relations_by_pattern"] = lambda *a, **k: self._unknown_list("get_relations_by_pattern")
            ns["get_relations_by_prefix"] = lambda *a, **k: self._unknown_list("get_relations_by_prefix")
            ns["get_query_results_as_dict"] = lambda *a, **k: self._unknown("get_query_results_as_dict")
            # the values are the database's to give: the caller's ``default`` stands in, but a loop over
            # it (a pivot, one UNION branch per value) is a shape nobody confirmed
            ns["get_column_values"] = lambda *a, default=None, **k: self._unknown_list("get_column_values", default)
            ns["get_single_value"] = lambda *a, **k: self._unknown("get_single_value")
            for name in ("_is_relation", "_is_ephemeral"):
                ns[name] = _noop
                self.package_globals("dbt_utils")[name] = _noop
            self.package_globals("dbt_utils").update(union_relations=union_relations, star=star_wrapper)

        if "fivetran_utils" in self.packages:
            self._fivetran_macros(union_relations)
        for package, name in _PREDICATES:
            if name in self.packages.get(package, {}):
                # the rows the predicate would have removed stay: every key, dependency and NOT NULL
                # fact of the unfiltered rows also holds for the filtered ones
                self._namespace(package)[name] = lambda *a, **k: "1=1"
                self.package_globals(package)[name] = lambda *a, **k: "1=1"

    def _namespace(self, package: str) -> _Namespace:
        """The Jinja global holding ``package``'s macros (installed by ``_install_globals``)."""
        return cast("_Namespace", self.env.globals[package])

    def _fivetran_macros(self, union_relations: Callable[..., str]) -> None:
        """Stand-ins for the fivetran_utils macros every Fivetran staging model is built from.

        Without a database ``fill_staging_columns`` finds no source column and renders *every*
        column as ``cast(null as <type>)``: constants, which collapse each grain downstream to a
        single row.  The stand-in selects each expected column by name.  A column that is in
        fact absent, and so a NULL constant in the compiled SQL, is then read as an ordinary
        column, about which nothing is claimed.
        """
        ns = self._namespace("fivetran_utils")
        original = ns.get("fill_staging_columns")
        bq = self.adapter_type in ("bigquery", "spark", "databricks")

        def quoted(col: Any) -> str:
            name = str(col.get("name") if hasattr(col, "get") else col)
            if hasattr(col, "get") and col.get("quote"):
                return f"`{name}`" if bq else f'"{name.upper() if self.adapter_type == "snowflake" else name}"'
            return name

        def fill_staging_columns(
            source_columns: Any = (), staging_columns: Any = ()
        ) -> Any:  # the package macro's result
            if not isinstance(source_columns, _UnknownList) and original is not None:
                return original(source_columns, staging_columns)
            out = []
            for col in staging_columns or []:
                alias = col.get("alias") if hasattr(col, "get") and col.get("alias") else None
                out.append(f"\n    {quoted(col)} as {alias or quoted(col)}")
            return ",".join(out)

        def union_custom(relations: Any = (), aliases: Any = None, column_override: Any = None, include: Any = (),
                         exclude: Any = (), source_column_name: str | None = "_dbt_source_relation",
                         where: str | None = None) -> str:  # fmt: skip
            return union_relations(relations, source_column_name=source_column_name, where=where)

        def union_plain(relations: Any = (), aliases: Any = None, column_override: Any = None, include: Any = (),
                        exclude: Any = (), source_column_name: str | None = None) -> str:  # fmt: skip
            return union_relations(relations, source_column_name=source_column_name)

        for name, fn in (("fill_staging_columns", fill_staging_columns), ("union_relations_custom", union_custom),
                         ("default__union_relations_custom", union_custom), ("union_relations", union_plain)):  # fmt: skip
            ns[name] = fn
            self.package_globals("fivetran_utils")[name] = fn

    def _render_value(self, value: Any, depth: int = 0) -> Any:
        """Render Jinja inside a ``dbt_project.yml`` var, as dbt does when it loads the project.

        ``vars: {start: "{{ env_var('START', '2024-01-01') }}"}`` is a plain string in the YAML;
        without this, the template text itself would be pasted into the model's SQL.
        """
        if depth > 20:
            return value
        if isinstance(value, str) and ("{{" in value or "{%" in value):
            try:
                return self.env.from_string(value).render()
            except Exception:  # noqa: BLE001 - an unrenderable var stays as written, like any other unknown
                return value
        if isinstance(value, list):
            return [self._render_value(v, depth + 1) for v in value]
        if isinstance(value, dict):
            return {k: self._render_value(v, depth + 1) for k, v in value.items()}
        return value

    # ----------------------------------------------------------------- render
    def render(self, raw_code: str, *, this: Relation | None = None, config: Mapping[str, Any] | None = None,
               model: Mapping[str, Any] | None = None, incremental: bool = False,
               package: str | None = None) -> str:  # fmt: skip
        g = self.env.globals
        cfg = _Config(config or {})
        g["config"] = cfg
        g["builtins"] = _Obj(ref=g["ref"], source=g["source"], config=cfg)
        g["this"] = this or Relation(None, None, "this")
        g["model"] = dict(model or {})
        g["schema"] = (this.schema if this else None) or self.target.schema
        g["database"] = (this.database if this else None) or self.target.database
        self.incremental = incremental
        self.depth = 0
        self.assume_exists = 0
        self.db_calls = set()
        self.db_shape = set()
        self.db_assumed = set()
        self.db_values = 0
        # a package's models call that package's macros without a prefix
        pkg_globals = self.package_globals(package) if package and package != self.project_name else None
        try:
            return self.env.from_string(raw_code, globals=pkg_globals).render()
        except RenderError:
            raise
        except _Return as r:
            return str(r.value or "")
        except jinja2.TemplateError as e:
            raise RenderError(f"{type(e).__name__}: {e}") from e
        except RecursionError as e:
            raise RenderError("recursion limit while rendering") from e
        except Exception as e:  # macros can fail in arbitrary ways without a database
            raise RenderError(f"{type(e).__name__}: {e}") from e
        finally:
            self.incremental = False
