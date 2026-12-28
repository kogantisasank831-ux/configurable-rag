"""Who may read what with SQL. The rules find the access levels of the person who asks, and the levels cut the tables,
columns, rows and approved queries down to what that person may use. LiveTools applies this before every query.
"""

from __future__ import annotations

import importlib.util
import json
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from uuid import UUID

from .config import Access, Config, GrantedTable, ReadableTable, RowRule, SQLAccess, TableAccess, Tool
from .errors import AccessDenied, ConfigurationError, IntegrationError
from .filters import may_see
from .models import Budget

if TYPE_CHECKING:
    from .live import LiveTools

logger = logging.getLogger(__name__)

LEVEL = "level"  # the column of the lookup that names the access level
LOOKUP_ROWS, LOOKUP_SECONDS = 1000, 5
MAX_VALUES = 1000  # that one row rule may compare a column with

Values = dict[str, list[Any]]


@dataclass(frozen=True)
class Reach:
    """What one person may read. Without access levels it is everything that the settings list."""

    tables: dict[str, dict[str, ReadableTable]]
    tools: dict[str, Tool]
    levels: tuple[str, ...] = ()
    values: dict[str, Values] = field(default_factory=dict)  # by query: what the lookup or function added

    def scope_for(self, tool: str, scope: dict[str, Any]) -> dict[str, Any]:
        """The trusted values for one approved query. A name with no or several values fits no parameter."""
        own = self.values.get(tool, {})
        kept = {name: value for name, value in scope.items() if name not in own}
        return {**kept, **{name: values[0] for name, values in own.items() if len(values) == 1}}


def unlimited(config: Config) -> Reach:
    return Reach(config.live_data.written.tables, config.live_data.tools)


def find(live: LiveTools, scope: dict[str, Any], budget: Budget | None) -> Reach:
    """What the person in the trusted scope may read. Looked up once for each request, never kept longer."""
    cfg = live.config.live_data
    if not cfg.access.enabled:
        return unlimited(live.config)
    budget = budget or Budget.from_config(live.config)
    key = json.dumps(scope, sort_keys=True, default=str)
    if key not in budget.reach:
        given = granted(live, scope, budget)
        reach = budget.reach[key] = cut(cfg.access, cfg.written.tables, cfg.tools, given, scope)
        budget.trace.append({"event": "sql_access", "levels": list(reach.levels)})
    return budget.reach[key]


# Which levels


def granted(live: LiveTools, scope: dict[str, Any], budget: Budget) -> dict[str, Values]:
    """The levels of a person, each with the values that came with it."""
    access, who = live.config.live_data.access, live.config.live_data.access.who
    if who.people is not None:
        found: dict[str, Values] = {
            name: {} for name in who.people.get(person(live.config.access, scope), [])
        }
    elif who.query is not None:
        found = _looked_up(live, scope, budget)
    elif who.function is not None:
        name = person(live.config.access, scope)
        found = _answered(load(live.base, who.function), name, scope)
    else:
        found = {name: {} for name in _names(scope.get(str(who.scope)))}
    if not found and access.default:
        found = {access.default: {}}
    # A level that is not in the file, such as "suspended", opens nothing. It does not become the default either.
    unknown = found.keys() - access.levels.keys()
    if unknown:
        logger.warning("unknown_sql_access_level", extra={"count": len(unknown)})
    return {name: values for name, values in found.items() if name not in unknown}


def person(access: Access, scope: dict[str, Any]) -> str:
    may_see(access, scope)  # the same rules for a name as in document search
    return str(scope[access.user])


def _names(found: Any) -> list[str]:
    names = [found] if isinstance(found, str) else [] if found is None else found
    if not isinstance(names, (list, tuple, set, frozenset)) or not all(
        isinstance(name, str) for name in names
    ):
        raise AccessDenied("Access levels must be a name or a list of names")
    return [name.strip() for name in names if name.strip()]


def _looked_up(live: LiveTools, scope: dict[str, Any], budget: Budget) -> dict[str, Values]:
    who = live.config.live_data.access.who
    missing = [name for name in live.lookup_binds if type(scope.get(name)) not in (str, int)]
    if missing:
        raise AccessDenied(f"Missing trusted value to find the access level: {', '.join(sorted(missing))}")
    arguments = {name: scope[name] for name in live.lookup_binds}
    try:
        rows = live._run(str(who.source), str(who.query), arguments, LOOKUP_ROWS, LOOKUP_SECONDS, budget)
    except IntegrationError as exc:
        logger.warning("sql_access_failed", extra={"error_type": type(exc).__name__})
        raise IntegrationError("The access level could not be looked up; no query was run") from exc
    if len(rows) > LOOKUP_ROWS:
        raise IntegrationError("The access lookup returned too many rows; no query was run")
    found: dict[str, Values] = {}
    for row in rows:
        if LEVEL not in row:
            raise ConfigurationError(f"The access lookup must return a column named {LEVEL}")
        for name in _names(row[LEVEL]):
            # Values stay with the level of their row: a region for one level must not widen another.
            values = found.setdefault(name, {})
            for column, value in row.items():
                if column != LEVEL:
                    kept = values.setdefault(column, [])
                    kept += [item for item in _items(value) if item not in kept]
    return found


def _answered(function: Callable[..., Any], name: str, scope: dict[str, Any]) -> dict[str, Values]:
    try:
        answer = function(name, dict(scope))
    except AccessDenied:
        raise
    except Exception as exc:
        logger.warning("sql_access_failed", extra={"error_type": type(exc).__name__})
        raise IntegrationError(
            f"The access function failed ({type(exc).__name__}); no query was run"
        ) from exc
    given: Values = {}
    if isinstance(answer, dict):
        if answer.keys() - {"levels", "values"} or not isinstance(answer.get("values") or {}, dict):
            raise ConfigurationError("The access function may return levels and values, nothing else")
        given = {str(key): _items(value) for key, value in (answer.get("values") or {}).items()}
        answer = answer.get("levels")
    return {level: given for level in _names(answer)}


def _items(value: Any) -> list[Any]:
    """One value or a list, as texts and whole numbers. Anything else could compare in unexpected ways."""
    items = []
    for item in value if isinstance(value, (list, tuple, set, frozenset)) else [value]:
        if isinstance(item, UUID):
            item = str(item)
        elif isinstance(item, Decimal) and item == item.to_integral_value():
            item = int(item)
        if item is None:
            continue
        if type(item) not in (str, int):
            raise AccessDenied("Values for access must be texts or whole numbers")
        items.append(item)
    return items


@lru_cache(maxsize=32)
def _load(path: Path, name: str) -> Callable[..., Any]:
    spec = importlib.util.spec_from_file_location(f"rag_sql_access_{abs(hash(path))}", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise ConfigurationError(f"Cannot find the access function: there is no file {path.name}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise ConfigurationError(f"{path.name} does not load: {type(exc).__name__}: {exc}") from exc
    function = getattr(module, name, None)
    if not callable(function):
        raise ConfigurationError(f"{path.name} has no function {name}")
    return function


def load(base: Path, where: str) -> Callable[..., Any]:
    """The project's own function, written as file.py:name with a path in the package folder."""
    file, _, name = where.rpartition(":")
    return _load((base / file).resolve(), name)


# What the levels open


def cut(
    access: SQLAccess,
    tables: dict[str, dict[str, ReadableTable]],
    tools: dict[str, Tool],
    given: dict[str, Values],
    scope: dict[str, Any],
) -> Reach:
    """Where two levels open the same table or query, the one that is higher in the file counts for it."""
    held = [name for name in access.levels if name in given]
    open_tables: dict[str, dict[str, ReadableTable]] = {}
    for source, listed in tables.items():
        for table, whole in listed.items():
            for name in held:
                grant = access.levels[name].table(source, table)
                if grant is None:
                    continue
                part = _part(whole, grant, given[name], scope)
                if part is not None:
                    open_tables.setdefault(source, {})[table] = part
                    break
    open_tools, values = {}, {}
    for query, tool in tools.items():
        for name in held:
            allowed = access.levels[name].queries
            if allowed == "all" or query in allowed:
                open_tools[query], values[query] = tool, given[name]
                break
    return Reach(open_tables, open_tools, tuple(held), values)


def _part(
    whole: ReadableTable, grant: TableAccess, values: Values, scope: dict[str, Any]
) -> GrantedTable | None:
    """One table with the columns and rows of a level. None: this person has no rows in it."""
    columns = {
        name: meaning
        for name, meaning in whole.columns.items()
        if (grant.columns is None or name in grant.columns) and name not in grant.hide
    }
    choices = []
    for choice in grant.rows:
        rules = {column: _filled(rule, values, scope) for column, rule in choice.items()}
        if all(rule is not None for rule in rules.values()):
            choices.append(rules)
    if grant.rows and not choices:
        return None
    return GrantedTable(description=whole.description, columns=columns, scope=whole.scope, rows=choices)


def _filled(rule: RowRule, values: Values, scope: dict[str, Any]) -> RowRule | None:
    """The rule with the person's own values in it. None: the person has none, so no row can fit."""
    if rule.person is None:
        return rule
    if rule.person in values:
        own = values[rule.person]
    elif rule.person in scope:
        own = _items(scope[rule.person])
    else:
        raise AccessDenied(f"Missing trusted value for a row rule: {rule.person}")
    if len(own) > MAX_VALUES:
        raise AccessDenied(f"Too many values for a row rule: {rule.person}")
    return RowRule(equals=own) if own else None


def summary(reach: Reach) -> dict[str, Any]:
    """What a person may read, for people who set up or check the rules."""

    def rows(table: ReadableTable) -> list[dict[str, Any]]:
        granted = table.rows if isinstance(table, GrantedTable) else []
        return [
            {column: rule.model_dump(exclude_none=True) for column, rule in choice.items()}
            for choice in granted
        ]

    return {
        "levels": list(reach.levels),
        "tables": {
            source: {
                name: {
                    "columns": list(table.columns),
                    "only_rows_where_any": rows(table) or "all rows",
                    **({"and_equal_to_trusted_values": table.scope} if table.scope else {}),
                }
                for name, table in tables.items()
            }
            for source, tables in reach.tables.items()
        },
        "queries": list(reach.tools),
    }
