"""Access levels for SQL on real servers: row rules, the lookup, and questions that probe for hidden rows."""

from __future__ import annotations

import datetime
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import ScriptedGateway

from configurable_rag import Config, Rag
from configurable_rag.check import check
from configurable_rag.errors import AccessDenied
from configurable_rag.models import Budget

from .conftest import require_env

DAY = datetime.date(2026, 12, 1)


@pytest.mark.parametrize("dialect", ["postgresql", "mysql", "mariadb"])
def test_levels(dialect: str, tmp_path: Path) -> None:
    import sqlalchemy as sa

    variable = {
        "postgresql": "RAG_TEST_POSTGRES_URL",
        "mysql": "RAG_TEST_MYSQL_URL",
        "mariadb": "RAG_TEST_MARIADB_URL",
    }[dialect]
    url, mark = require_env(variable), uuid.uuid4().hex[:12]
    orders, staff = f"it_orders_{mark}", f"it_staff_{mark}"
    family = "postgresql" if dialect == "postgresql" else "mysql"
    driver = "postgresql+psycopg" if family == "postgresql" else "mysql+pymysql"
    engine = sa.create_engine(sa.engine.make_url(url).set(drivername=driver))

    def settings(rows: list, who: dict | None = None) -> Config:
        level = {"tables": {"db": {orders: {"hide": ["region"], "rows": rows}}}}
        lookup = f"SELECT role AS level, region, team FROM {staff} WHERE login = :user_id"
        columns = dict.fromkeys(("id", "region", "amount", "paid", "day", "price"), "")
        return Config.model_validate(
            {
                "models": {"ai": {"model": "openai/a"}},
                "generation": {"enabled": True, "model": "ai"},
                "live_data": {
                    "enabled": True,
                    "mode": "ai",
                    "auto_route": True,
                    "router_model": "ai",
                    "sources": {"db": {"dialect": family, "connection_env": variable}},
                    "written": {"model": "ai", "tables": {"db": {orders: {"columns": columns}}}},
                    "access": {
                        "enabled": True,
                        "who": who or {"source": "db", "query": lookup},
                        "levels": {"sales": level},
                    },
                },
            }
        )

    def ids(rows: list, person: str = "alice", where: str = "", **who: object) -> list[int]:
        with Rag(settings(rows, **who), tmp_path, gateway=ScriptedGateway([])) as rag:  # type: ignore[arg-type]
            sql = f"SELECT id FROM {orders} {where} ORDER BY id"
            found = rag.live.execute_written("db", sql, {"user_id": person}, Budget.from_config(rag.config))
            return [row["id"] for row in found["rows"]]

    try:
        with engine.begin() as con:
            con.exec_driver_sql(
                f"CREATE TABLE {orders} (id INT, region VARCHAR(9), team DECIMAL(9,0), amount INT, paid BOOLEAN, day DATE, "
                "price DECIMAL(9,2))"
            )
            con.exec_driver_sql(
                f"CREATE TABLE {staff} (login VARCHAR(20), role VARCHAR(20), region VARCHAR(9), team DECIMAL(9,0))"
            )
            con.execute(
                sa.text(f"INSERT INTO {orders} VALUES (:i, :r, :t, :a, :p, :d, :c)"),
                [
                    {
                        "i": i,
                        "r": r,
                        "t": t,
                        "a": a,
                        "p": p,
                        "d": DAY + datetime.timedelta(days=i),
                        "c": Decimal("9.50"),
                    }
                    for i, r, t, a, p in [
                        (1, "EU", 1, 10, True),
                        (2, "eu", 2, 20, False),
                        (3, "US", 2, 7, True),
                        (4, None, None, 40, True),
                    ]
                ],
            )
            con.execute(
                sa.text(f"INSERT INTO {staff} VALUES (:l, :o, :r, :t)"),
                [
                    {"l": "alice", "o": "sales", "r": "EU", "t": 1},
                    {"l": "bob", "o": "sales", "r": "EU", "t": 1},
                    {"l": "bob", "o": "sales", "r": "US", "t": None},
                    {"l": "zero", "o": "sales", "r": None, "t": 0},
                ],
            )
        own = [{"region": {"person": "region"}}]
        assert ids(own) == [1]  # not 2: letters count, also where the server ignores them
        assert ids(own, "bob") == [1, 3]
        assert ids([{"team": {"person": "team"}}]) == [1]
        assert ids([{"team": {"person": "team"}}], "zero") == []
        with pytest.raises(AccessDenied):  # no region at all
            ids(own, "zero")
        assert ids([{"region": {"not_equals": "US"}, "amount": {"min": 5, "max": 15}}]) == [1]
        assert ids([{"paid": {"equals": False}}, {"day": {"min": DAY + datetime.timedelta(days=4)}}]) == [
            2,
            4,
        ]
        assert ids([{"day": {"equals": [DAY + datetime.timedelta(days=2)]}}]) == [2]
        assert ids([{"price": {"max": 9.5}}]) == [1, 2, 3, 4]
        if family == "mysql":  # there, 0 equals every word
            assert ids([{"region": {"equals": 0}}]) == []
        # Row 3 is hidden. A calculation that fails only for its amount must not tell that it exists.
        costly = [
            {"region": {"equals": "EU"}, "amount": {"min": 1}, "id": {"min": 0}, "day": {"min": DAY}},
            {"region": {"equals": "XX"}, "amount": {"min": 1}},
        ]
        fails_for_seven = {
            "postgresql": "1 / (amount - 7) > 5",
            "mysql": "EXP(1000 - 100 * ABS(amount - 7)) < 0",
        }
        assert ids(costly, where=f"WHERE {fails_for_seven[family]}") == []
        rows = check(settings(own), tmp_path, models=False)
        assert all(row["ok"] for row in rows if "SQL access" in row["part"] or "Tables" in row["part"])
        assert any("SQL access" in row["part"] for row in rows)
    finally:
        with engine.begin() as con:
            for table in (orders, staff):
                con.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
        engine.dispose()
