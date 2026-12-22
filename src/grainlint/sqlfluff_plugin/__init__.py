"""SQLFluff plugin: grain inference as lint rules.

Installed automatically with ``pip install grainlint[sqlfluff]`` (entry point
``sqlfluff``).  Rules:

=====  ============================================================
GL01   annotate the grain (unique key) of every SELECT / CTE
GL02   fan-out join (one-to-many, many-to-many, cross)
GL03   unknown-granularity join
GL04   one-to-one join
GL05   SUM / AVG double counts rows repeated by a fan-out join
GL06   range join whose uniqueness is not proven
=====  ============================================================

GL01, GL04 and GL06 are informational: the default configuration lists them
under ``warnings`` so that they show up inline without failing a lint run.

Configuration (``.sqlfluff``)::

    [sqlfluff:rules]
    # known relations and their keys: JSON/YAML, e.g. written by `grainlint catalog`
    grainlint_catalog = grain-catalog.json
    # ...or read the dbt manifest directly (analysed once per process)
    grainlint_manifest = target/manifest.json
    # use no assumptions about hash / cast / concat injectivity
    grainlint_strict = False
"""

from __future__ import annotations

from typing import Any

import pluggy
from sqlfluff.core.config import load_config_resource
from sqlfluff.core.plugin import hookimpl, plugin_base_name

#: SQLFluff merges the plugins' default configurations in the order the hooks are called, which
#: follows the order Python happens to list the installed packages in. Calling ours last makes
#: its ``warnings = GL01,GL04,GL06`` override SQLFluff's own ``warnings = None`` every time.
_after_core = pluggy.HookimplMarker(plugin_base_name)(trylast=True)


@hookimpl
def get_rules() -> list[type]:
    # imported here so that SQLFluff finishes loading plugins before rule classes are created
    from .rules import RULES

    return RULES


@_after_core
def load_default_config() -> dict[str, Any]:
    return load_config_resource(package="grainlint.sqlfluff_plugin", file_name="plugin_default_config.cfg")


@hookimpl
def get_configs_info() -> dict[str, dict[str, Any]]:
    return {
        "grainlint_catalog": {"definition": "Path to a grainlint catalog file (JSON or YAML) of known relations and keys."},
        "grainlint_manifest": {"definition": "Path to a dbt manifest.json; the project's grains are inferred from it."},
        "grainlint_strict": {"validation": [True, False], "definition": "Do not assume hashes, casts and concatenations keep keys distinct."},
        "grainlint_dialect": {"definition": "sqlglot dialect to parse with (defaults to the SQLFluff dialect)."},
        "report_unknown_grain": {"validation": [True, False], "definition": "GL01: also annotate queries whose grain cannot be inferred."},
        "report_subqueries": {"validation": [True, False], "definition": "GL01: also annotate subqueries, not only CTEs and the final SELECT."},
    }  # fmt: skip
