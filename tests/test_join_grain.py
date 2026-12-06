import sqlite3
from contextlib import closing

import pytest

from app.agent.query_assessment import check_sql_context

TABLES = [
    {
        "name": "orders",
        "columns": [{"name": k, "type": "int"} for k in ("id", "region_id", "amount")],
    },
    {
        "name": "region",
        "columns": [{"name": "id", "type": "int"}, {"name": "name", "type": "varchar"}],
    },
    {
        "name": "order_tags",
        "columns": [{"name": k, "type": "int"} for k in ("id", "order_id")],
    },
]
KEYS = {name: [("id",)] for name in ("orders", "region", "order_tags")}
GMV = {"GMV": "SUM(orders.amount)"}
ORDER_COUNT = {"订单数": "COUNT(DISTINCT orders.id)"}
BASE = "FROM orders o JOIN region r ON o.region_id = r.id"
EXPANDING = f"{BASE} JOIN order_tags t ON t.order_id = o.id"


@pytest.fixture
def data():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript("""
            CREATE TABLE orders (id INT PRIMARY KEY, region_id INT, amount INT);
            CREATE TABLE region (id INT PRIMARY KEY, name TEXT);
            CREATE TABLE order_tags (id INT PRIMARY KEY, order_id INT);
            INSERT INTO orders VALUES (1, 1, 100), (2, 1, 100), (3, 2, 50);
            INSERT INTO region VALUES (1, '华北'), (2, '华东');
            INSERT INTO order_tags VALUES (1, 1), (2, 1), (3, 2), (4, 3);
        """)
        yield connection


def test_wrong_gmv_is_rejected_before_join_can_duplicate_orders(data):
    sql = f"SELECT r.name, SUM(o.amount) {EXPANDING} GROUP BY r.name"
    assert dict(data.execute(sql))["华北"] == 300
    with pytest.raises(ValueError, match="重复"):
        check_sql_context(sql, TABLES, metric_formulas=GMV, unique_keys=KEYS)


@pytest.mark.parametrize(
    "tail",
    [
        BASE,
        "FROM orders o JOIN (SELECT id, name FROM region WHERE id > 0) r ON o.region_id = r.id",
        f"{BASE} WHERE EXISTS (SELECT 1 FROM order_tags t WHERE t.order_id = o.id)",
        f"{BASE} JOIN (SELECT DISTINCT order_id FROM order_tags) t ON t.order_id = o.id",
        f"{BASE} JOIN (SELECT order_id FROM order_tags GROUP BY order_id) t ON t.order_id = o.id",
    ],
)
def test_safe_joins_keep_equal_order_amounts_in_gmv(data, tail):
    sql = f"SELECT r.name, SUM(o.amount) {tail} GROUP BY r.name"
    check_sql_context(sql, TABLES, metric_formulas=GMV, unique_keys=KEYS)
    assert dict(data.execute(sql)) == {"华北": 200, "华东": 50}


def test_distinct_orders_remain_correct_through_nonunique_join(data):
    sql = f"SELECT r.name, COUNT(DISTINCT o.id) {EXPANDING} GROUP BY r.name"
    check_sql_context(sql, TABLES, metric_formulas=ORDER_COUNT, unique_keys=KEYS)
    assert dict(data.execute(sql)) == {"华北": 2, "华东": 1}


def test_unique_text_key_does_not_prove_integer_join_is_one_to_one(data):
    data.executescript("""
        CREATE TABLE text_region (id TEXT PRIMARY KEY);
        INSERT INTO text_region VALUES ('1'), ('01');
    """)
    sql = "SELECT SUM(o.amount) FROM orders o JOIN text_region r ON o.region_id = r.id WHERE o.id = 1"
    tables = TABLES + [
        {"name": "text_region", "columns": [{"name": "id", "type": "varchar"}]}
    ]
    assert data.execute(sql).fetchone() == (200,)
    with pytest.raises(ValueError, match="重复"):
        check_sql_context(
            sql,
            tables,
            metric_formulas=GMV,
            unique_keys={**KEYS, "text_region": [("id",)]},
        )
