"""Access levels for SQL: who gets which level, and what each level opens."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from test_context_files import Listening

from configurable_rag import Config, Rag, load_config
from configurable_rag.check import check as check_connections
from configurable_rag.config import GrantedTable
from configurable_rag.errors import AccessDenied, ConfigurationError, IntegrationError
from configurable_rag.models import Budget
from configurable_rag.written_sql import Refused, secure

ROWS = [
    ("EU", "alice", "paid", 10, "a"),
    ("EU", "bob", "open", 20, "b"),
    ("US", "bob", "paid", 400, "c"),
    ("US", "carol", "secret", 5000, "d"),
    (None, "carol", "paid", 1, "e"),
]
COLUMNS = {"region": "", "owner": "", "status": "", "amount": "In euro", "margin": "Confidential"}
STAFF = [("alice", "sales", "EU"), ("bob", "sales", "US"), ("bob", "audit", "EU"), ("carol", "boss", None),
         ("dave", "sales", None), ("erin", "suspended", None)]  # fmt: skip
LOOKUP = {"source": "shop", "query": "SELECT role AS level, region FROM staff WHERE login = :user_id"}
LEVELS: dict[str, Any] = {
    "boss": {"tables": "all", "queries": "all"},
    "audit": {"tables": {"shop": {"orders": {"columns": ["status", "amount"]}}}, "queries": []},
    "sales": {
        "tables": {"shop": {"orders": {"hide": ["margin"], "rows": [{"region": {"person": "region"}}]}}},
        "queries": ["regional"],
    },
}


@pytest.fixture
def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    with sqlite3.connect(tmp_path / "shop.db") as con:
        con.execute("CREATE TABLE orders (region TEXT, owner TEXT, status TEXT, amount INTEGER, margin TEXT)")
        con.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?)", ROWS)
        con.execute("CREATE TABLE staff (login TEXT, role TEXT, region TEXT)")
        con.executemany("INSERT INTO staff VALUES (?, ?, ?)", STAFF)
        con.execute("CREATE TABLE salaries (name TEXT, pay INTEGER)")
    monkeypatch.setenv("SHOP", f"sqlite:///{tmp_path / 'shop.db'}")
    made = []

    def build(who: Any, *answers: str, levels: Any = None, default: str | None = None, **more: Any) -> Rag:
        live = {
            "enabled": True,
            "mode": "both",
            "sources": {"shop": {"dialect": "sqlite", "connection_env": "SHOP"}},
            "tools": {
                "everything": {"source": "shop", "description": "x", "sql": "SELECT * FROM orders"},
                "regional": {
                    "source": "shop",
                    "description": "Orders of the region",
                    "sql": "SELECT amount FROM orders WHERE region = :region",
                    "parameters": {"region": {"type": "string", "source": "scope"}},
                },
            },
            "written": {
                "model": "ai",
                "tables": {"shop": {"orders": {"columns": COLUMNS}, "salaries": {"columns": {"pay": ""}}}},
            },
            "access": {"enabled": True, "who": who, "levels": levels or LEVELS, "default": default},
            "auto_route": not more or "api" in more,
            "router_model": "ai",
        }
        settings = {
            "models": {"ai": {"model": "openai/a"}},
            "generation": {"enabled": True, "model": "ai"},
            "live_data": live,
            **more,
        }
        made.append(Rag(Config.model_validate(settings), tmp_path, gateway=Listening(list(answers))))
        return made[-1]

    yield build
    for rag in made:
        rag.close()


def read(rag: Rag, sql: str, person: str, **scope: Any) -> list[dict[str, Any]]:
    trusted = {"user_id": person, **scope}
    return rag.live.execute_written("shop", sql, trusted, Budget.from_config(rag.config))["rows"]


def amounts(rag: Rag, person: str, **scope: Any) -> list[int]:
    return sorted(row["amount"] for row in read(rag, "SELECT amount FROM orders", person, **scope))


def test_a_level_opens_only_its_tables_columns_and_rows(make: Any) -> None:
    rag = make(LOOKUP)
    assert amounts(rag, "alice") == [10, 20]
    assert amounts(rag, "carol") == [1, 10, 20, 400, 5000]
    assert set(read(rag, "SELECT * FROM orders", "alice")[0]) == {"region", "owner", "status", "amount"}
    for sql in ("SELECT margin FROM orders", "SELECT pay FROM salaries", "SELECT login FROM staff"):
        with pytest.raises(Refused):
            read(rag, sql, "alice")
    assert read(rag, "SELECT pay FROM salaries", "carol") == []
    # Every way to reach the table again is cut down as well.
    for sql in (
        "SELECT a.amount FROM orders a JOIN orders b ON a.amount = b.amount",
        "WITH x AS (SELECT * FROM orders) SELECT amount FROM x",
        "SELECT amount FROM orders UNION SELECT amount FROM orders WHERE region = 'US'",
        "SELECT amount FROM orders WHERE region = 'EU' OR 1 = 1",
    ):
        assert {row["amount"] for row in read(rag, sql, "alice")} == {10, 20}, sql


def test_nobody_gets_more_than_a_level_opens(make: Any) -> None:
    rag = make(LOOKUP)
    # Unknown to the lookup, a level that the file does not know, and no region: nothing is open.
    for person in ("nobody", "erin", "dave", "Alice", "' OR 1=1 --"):
        with pytest.raises(AccessDenied):
            amounts(rag, person)
        assert rag.sql_access(scope={"user_id": person})["tables"] == {}
    with pytest.raises(AccessDenied, match="user_id"):
        rag.sql_access()
    # The default is for people without a level, not for a level that is unknown.
    rag = make(LOOKUP, default="audit")
    assert rag.sql_access(scope={"user_id": "nobody"})["levels"] == ["audit"]
    assert rag.sql_access(scope={"user_id": "erin"})["levels"] == []


def test_two_levels_do_not_mix_in_one_table(make: Any) -> None:
    # bob: sales in US, and audit with fewer columns but all rows. The higher level counts for the table.
    rag = make(LOOKUP)
    assert rag.sql_access(scope={"user_id": "bob"})["levels"] == ["audit", "sales"]
    assert len(amounts(rag, "bob")) == 5
    with pytest.raises(Refused):
        read(rag, "SELECT owner FROM orders", "bob")
    turned = {name: LEVELS[name] for name in ("boss", "sales", "audit")}
    rag = make(LOOKUP, levels=turned)
    # The region EU belongs to audit and must not widen sales.
    assert amounts(rag, "bob") == [400, 5000]
    assert [row["amount"] for row in rag.query_tool("regional", {}, scope={"user_id": "bob"})["rows"]] == [
        400,
        5000,
    ]


def test_approved_queries_need_a_level_too(make: Any) -> None:
    rag = make(LOOKUP)
    rows = rag.query_tool("regional", {}, scope={"user_id": "alice"})["rows"]
    assert [row["amount"] for row in rows] == [10, 20]
    with pytest.raises(AccessDenied):
        rag.query_tool("everything", {}, scope={"user_id": "alice"})
    assert len(rag.query_tool("everything", {}, scope={"user_id": "carol"})["rows"]) == 5
    # No region, or several: a parameter takes exactly one. The person cannot send it either.
    with pytest.raises(AccessDenied):
        rag.query_tool("regional", {}, scope={"user_id": "dave", "region": "EU"})
    with pytest.raises(ConfigurationError):
        rag.query_tool("regional", {"region": "US"}, scope={"user_id": "alice"})


RULES = """
def levels(person, scope):
    if person == "broken":
        raise RuntimeError("secret detail")
    if person == "odd":
        return {"level": "boss"}
    if person.endswith("@partner.example"):
        return {"levels": "sales", "values": {"region": ["EU", "US"]}}
    return ["boss"] if scope.get("department") == "board" else None
"""


def test_a_function_can_decide(make: Any, tmp_path: Path) -> None:
    (tmp_path / "rules.py").write_text(RULES)
    rag = make({"function": "rules.py:levels"})
    assert amounts(rag, "x@partner.example") == [10, 20, 400, 5000]
    assert len(amounts(rag, "alice", department="board")) == 5
    with pytest.raises(AccessDenied):
        amounts(rag, "alice")
    with pytest.raises(IntegrationError, match="RuntimeError") as failed:
        amounts(rag, "broken")
    assert "secret" not in str(failed.value)
    with pytest.raises(ConfigurationError):
        amounts(rag, "odd")
    for wrong in ("rules.py:missing", "none.py:levels"):
        rag = make({"function": wrong})
        with pytest.raises(ConfigurationError):
            amounts(rag, "alice")
        found = check_connections(rag.config, tmp_path, models=False)
        assert not next(row for row in found if row["part"] == "SQL access levels")["ok"]


def test_a_list_or_the_application_can_decide(make: Any) -> None:
    rag = make({"people": {"alice": "sales", "bob": ["audit", "boss"]}})
    assert amounts(rag, "alice", region="US") == [400, 5000]
    assert amounts(rag, "alice", region=["US", "EU"]) == [10, 20, 400, 5000]
    assert len(amounts(rag, "bob")) == 5
    with pytest.raises(AccessDenied, match="region"):
        amounts(rag, "alice")
    with pytest.raises(AccessDenied):
        amounts(rag, "*")
    rag = make({"scope": "access_level"})
    assert len(amounts(rag, "x", access_level="boss")) == 5
    assert len(amounts(rag, "x", access_level=["boss", "sales"])) == 5
    with pytest.raises(AccessDenied):
        amounts(rag, "x")
    with pytest.raises(AccessDenied):
        amounts(rag, "x", access_level=7)


def test_row_rules(make: Any) -> None:
    def seen(*rows: Any) -> list[int]:
        levels = {"a": {"tables": {"shop": {"orders": {"rows": list(rows)}}}}}
        return amounts(make({"people": {"alice": "a"}}, levels=levels), "alice")

    assert seen({"status": {"equals": "paid"}}) == [1, 10, 400]
    assert seen({"status": {"equals": ["open", "secret"]}}) == [20, 5000]
    assert seen({"status": {"not_equals": "secret"}, "amount": {"max": 20}}) == [1, 10, 20]
    assert seen({"amount": {"min": 20, "max": 400}}) == [20, 400]
    assert seen({"region": {"not_equals": ["US"]}}) == [10, 20]  # an empty region fits no rule
    # Own rows, or small ones of everybody.
    assert seen({"owner": {"person": "user_id"}}, {"amount": {"max": 1}}) == [1, 10]


def test_the_text_that_runs() -> None:
    rows = [{"r": {"equals": ["x", 1]}, "n": {"min": 2}}, {"d": {"not_equals": "z"}}]
    table = GrantedTable.model_validate({"columns": {"a": ""}, "scope": {"t": "t"}, "rows": rows})
    text, values = secure("SELECT a FROM o", {"o": table}, "postgresql", {"t": "T"}, 5)
    assert text == (
        'SELECT a FROM (SELECT "a" FROM "o" WHERE "t" = :rag_scope_0_ AND (("r" IN (:rag_scope_1_, :rag_scope_2_) '
        'AND "n" >= :rag_scope_3_) OR NOT "d" IN (:rag_scope_4_)) OFFSET 0) AS o LIMIT 6'
    )
    assert list(values.values()) == ["T", "x", 1, 2, "z"]
    # Without the end of the subquery, 1 / (n - 5) could tell that a hidden row holds 5.
    text, _ = secure("SELECT a FROM o", {"o": table}, "mysql", {"t": "T"}, 5)
    assert "LIMIT 9223372036854775807) AS o" in text and "CAST(`r` AS BINARY) IN (CAST(" in text


def route(name: str, **parameters: str) -> str:
    return json.dumps({"use_documents": False, "tools": [{"name": name, "parameters": parameters}]})


ASK = route("write_sql", database="shop", request="Total")
TOTAL = '{"sql": "SELECT SUM(amount) AS total FROM orders"}'


def test_the_ai_hears_only_of_what_the_person_may_read(make: Any) -> None:
    rag = make(LOOKUP, ASK, TOTAL, "30 [S1].")
    answer = rag.ask("What is the total?", scope={"user_id": "alice"})
    assert answer.status == "answered"
    found = json.loads(answer.sources[0]["text"])
    assert found["rows"] == [{"total": 30}] and "Covers only the rows" in found["rows_limited"]
    prompts = json.dumps(rag.gateway.seen)
    assert "regional" in prompts
    for hidden in ("salaries", "margin", "everything", "staff"):
        assert hidden not in prompts, hidden
    trace = rag.audit(scope={"user_id": "alice"}, limit=1)[0]["trace"]
    assert [event["levels"] for event in trace if event["event"] == "sql_access"] == [["sales"]]
    # Who sees all rows gets no such note.
    rag.gateway.responses += [ASK, TOTAL, "5431 [S1]."]
    full = json.loads(rag.ask("What is the total?", scope={"user_id": "carol"}).sources[0]["text"])
    assert full["rows"] == [{"total": 5431}] and "rows_limited" not in full


def test_without_access_there_is_nothing_to_find(make: Any) -> None:
    nothing = '{"use_documents": false, "tools": []}'
    rag = make(LOOKUP, nothing)
    assert rag.ask("Total?", scope={"user_id": "nobody"}).status == "insufficient_evidence"
    assert "write_sql" not in json.dumps(rag.gateway.seen)
    assert rag.try_sql("Total?", scope={"user_id": "nobody"})["sql"] is None
    with pytest.raises(AccessDenied):
        rag.ask("Total?")
    # Also when the model asks for it all the same, or the caller names the query.
    rag.gateway.responses += [ASK]
    assert rag.ask("Total?", scope={"user_id": "nobody"}).status != "answered"
    with pytest.raises(AccessDenied):
        rag.ask("x", scope={"user_id": "nobody"}, tool_calls=[tool_call("everything")])


def tool_call(name: str) -> Any:
    from configurable_rag.pipeline import ToolCall

    return ToolCall(name=name)


def test_routes_and_plans_respect_the_level(make: Any) -> None:
    routing = {
        "question_routing": {
            "enabled": True,
            "model": "ai",
            "routes": {"live": {"description": "Numbers", "use": ["sql"]}},
        }
    }
    pick = json.dumps({"route": "live", "tools": json.loads(ASK)["tools"]})
    rag = make(LOOKUP, pick, TOTAL, "30 [S1].", json.dumps({"route": "live", "tools": []}), **routing)
    assert rag.ask("Total?", scope={"user_id": "alice"}).status == "answered"
    assert rag.ask("Total?", scope={"user_id": "nobody"}).status == "insufficient_evidence"
    planning = {"planning": {"enabled": True, "model": "ai"}}
    plan = {"requirements": ["total"], "queries": [], "tools": [{"name": "everything", "parameters": {}}]}
    rag = make(LOOKUP, json.dumps(plan), **planning)
    assert rag.ask("Total?", scope={"user_id": "alice"}).status == "invalid_plan"
    assert "everything" not in json.dumps(rag.gateway.seen)


def test_a_resumed_question_looks_up_the_level_again(make: Any, tmp_path: Path) -> None:
    rag = make(
        LOOKUP, ASK, IntegrationError("Model down"), TOTAL, "5431 [S1].", ASK, IntegrationError("Model down")
    )
    scope = {"user_id": "carol"}
    stopped = rag.ask("Total?", scope=scope)
    assert rag.resume(stopped.request_id, scope=scope).status == "answered"
    stopped = rag.ask("Total?", scope=scope)
    with sqlite3.connect(tmp_path / "shop.db") as con:
        con.execute("DELETE FROM staff WHERE login = 'carol'")
    rag.gateway.responses.append(TOTAL)
    with pytest.raises(AccessDenied):
        rag.resume(stopped.request_id, scope=scope)
    with pytest.raises(AccessDenied):
        amounts(rag, "carol")


def test_the_overview_of_a_person(make: Any, tmp_path: Path) -> None:
    rag = make(LOOKUP)
    shown = rag.sql_access(scope={"user_id": "alice"})
    assert shown == {
        "levels": ["sales"],
        "tables": {
            "shop": {
                "orders": {
                    "columns": ["region", "owner", "status", "amount"],
                    "only_rows_where_any": [{"region": {"equals": ["EU"]}}],
                }
            }
        },
        "queries": ["regional"],
    }
    found = check_connections(rag.config, tmp_path, models=False)
    assert next(row for row in found if row["part"] == "SQL access levels")["ok"]
    wrong = make({**LOOKUP, "query": LOOKUP["query"].replace("role", "rol")})
    found = check_connections(wrong.config, tmp_path, models=False)
    assert "rol" in next(row for row in found if row["part"] == "SQL access levels")["message"]
    levels = {"a": {"tables": {"shop": {"orders": {"rows": [{"regoin": {"equals": "EU"}}]}}}}}
    found = check_connections(make(LOOKUP, levels=levels).config, tmp_path, models=False)
    tables = next(row for row in found if row["part"] == "Tables the AI may read (shop)")
    assert not tables["ok"] and "regoin" in tables["message"]
    broken = make({**LOOKUP, "query": "SELECT role FROM staff WHERE login = :user_id"})
    with pytest.raises(ConfigurationError, match="level"):
        amounts(broken, "alice")
    offline = make({**LOOKUP, "query": "SELECT role AS level FROM gone WHERE login = :user_id"})
    with pytest.raises(IntegrationError, match="no query was run"):
        amounts(offline, "alice")


@pytest.mark.parametrize(
    ("who", "levels", "more", "problem"),
    [
        ({}, None, {}, "one of who.people"),
        ({"people": {}, "scope": "x"}, None, {}, "one of who.people"),
        ({"query": "SELECT 1"}, None, {}, "belong together"),
        ({**LOOKUP, "source": "other"}, None, {}, "undefined source"),
        ({"function": "rules:levels"}, None, {}, "file.py:name"),
        ({"people": {"a": "chief"}}, None, {}, "unknown level"),
        ({"people": {}}, None, {"default": "chief"}, "unknown level"),
        ({"people": {}}, {"a": {"queries": ["gone"]}}, {}, "unknown query"),
        ({"people": {}}, {"a": {"tables": {"shop": {"staff": None}}}}, {}, "not under the readable tables"),
        ({"people": {}}, {"a": {"tables": {"shop": {"orders": {"hide": ["marge"]}}}}}, {}, "unlisted column"),
        ({"people": {}}, {"a": {"tables": {"shop": {"salaries": {"hide": ["pay"]}}}}}, {}, "every column"),
        ({"people": {}}, {"a": {"tables": {"shop": {"orders": {"rows": [{}]}}}}}, {}, "at least one column"),
        (
            {"people": {}},
            {"a": {"tables": {"shop": {"orders": {"rows": [{"status": {}}]}}}}},
            {},
            "needs one of",
        ),
        (
            {"people": {}},
            None,
            {"sessions": {"enabled": True, "scope_fields": ["tenant"], "rewrite_model": "ai"}},
            "sessions.scope_fields",
        ),
    ],
)
def test_mistakes_are_named(make: Any, who: Any, levels: Any, more: Any, problem: str) -> None:
    more = {"planning": {"enabled": True, "model": "ai"}, **more} if "sessions" in more else more
    with pytest.raises(ValueError, match=problem):
        make(who, levels=levels, **more)


def test_the_api_takes_the_person_and_the_level_from_headers(
    make: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    from fastapi.testclient import TestClient

    from configurable_rag.api import create_app

    def client(who: Any) -> Any:
        config = make(who, api={"enabled": True, "api_key_env": "KEY"}).config
        monkeypatch.setenv("KEY", "k")
        monkeypatch.setattr("configurable_rag.api.load_config", lambda path: config)
        (tmp_path / "rag.yaml").touch()
        return TestClient(create_app(tmp_path / "rag.yaml"), headers={"Authorization": "Bearer k"})

    def call(client: Any, name: str, **headers: str) -> Any:
        return client.post(f"/tools/{name}", json={"parameters": {}}, headers=headers)

    with client(LOOKUP) as api:
        assert call(api, "everything").status_code == 403
        assert call(api, "everything", **{"X-RAG-User": "alice"}).status_code == 403
        assert len(call(api, "everything", **{"X-RAG-User": "carol"}).json()["rows"]) == 5
        # The database decides here, so a level that is sent along changes nothing.
        both = {"X-RAG-User": "alice", "X-RAG-Level": "boss"}
        assert call(api, "everything", **both).status_code == 403
    with client({"scope": "access_level"}) as api:
        assert (
            call(api, "everything", **{"X-RAG-User": "alice", "X-RAG-Level": "sales, boss"}).status_code
            == 200
        )
        assert call(api, "everything", **{"X-RAG-User": "alice"}).status_code == 403
        assert call(api, "everything", **{"X-RAG-Level": "boss"}).status_code == 403


STARTER = Path(__file__).parents[1] / "examples/starter/config"


def starter(path: Path, monkeypatch: Any, access: str | None, **changed: str) -> Path:
    """The files that people start with, with the levels switched on."""
    monkeypatch.setattr("configurable_rag.settings._loaded", {})
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items() if not k.startswith("RAG_")})
    path.mkdir()
    (path / "config").mkdir()
    (path / "config/queries.yaml").write_text((STARTER / "queries.yaml").read_text())
    if access is not None:
        (path / "config/sql_access.yaml").write_text(access)
    values = {"RAG_POSTGRES_URL": "postgresql://u:p@h/d", "RAG_MARIADB_URL": "mysql://u:p@h/d", "RAG_MARIADB_ENABLED": "true",
              "RAG_AI_MODEL": "openai/a", "RAG_SQL_MODE": "both", "RAG_SQL_ACCESS_ENABLED": "true", **changed}  # fmt: skip
    (path / ".env").write_text("".join(f"{name}={value}\n" for name, value in values.items()))
    return path


def test_the_settings_files(tmp_path: Path, monkeypatch: Any) -> None:
    text = (STARTER / "sql_access.yaml").read_text()
    access = load_config(starter(tmp_path / "a", monkeypatch, text)).live_data.access
    assert access.enabled and list(access.levels) == ["management", "sales"]
    assert access.who.people == {"alice": ["management"], "bob": ["sales"]}
    # Every example that is commented out works as well.
    other = text.replace("  people:\n    alice: management\n    bob: sales\n", "")
    other = re.sub(r"^( +)# (source:|query:|rows:|  - )", r"\1\2", other, flags=re.MULTILINE)
    access = load_config(starter(tmp_path / "b", monkeypatch, other)).live_data.access
    assert access.who.source == "mariadb" and len(access.levels["sales"].table("mariadb", "stock").rows) == 2
    assert not load_config(
        starter(tmp_path / "c", monkeypatch, text, RAG_SQL_ACCESS_ENABLED="false")
    ).live_data.access.enabled
    # Never open by mistake: without the file, or without a database, the settings do not load.
    with pytest.raises(ConfigurationError, match="config/sql_access.yaml"):
        load_config(starter(tmp_path / "d", monkeypatch, None))
    with pytest.raises(ConfigurationError, match="business database"):
        load_config(
            starter(tmp_path / "e", monkeypatch, text, RAG_MARIADB_ENABLED="false", RAG_SEARCH_ENABLED="true")
        )
    with pytest.raises(ConfigurationError, match="database mariadb, which is off"):
        load_config(
            starter(
                tmp_path / "f",
                monkeypatch,
                other,
                RAG_MARIADB_ENABLED="false",
                RAG_MYSQL_ENABLED="true",
                RAG_MYSQL_URL="mysql://u:p@h/d",
            )  # fmt: skip
        )
