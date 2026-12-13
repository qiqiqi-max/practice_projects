"""Offline graph benchmark. Uses a disposable teaching warehouse, never a model."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing

import yaml

from app.scripts.evaluate_queries import PROJECT_ROOT, compare_event, percentiles


def teaching_database():
    db = sqlite3.connect(":memory:")
    for statement in map(
        str.strip, (PROJECT_ROOT / "sql/dw.sql").read_text(encoding="utf8").split(";")
    ):
        if statement.startswith(("CREATE TABLE", "INSERT INTO")):
            db.execute(statement)
    db.commit()
    db.row_factory = sqlite3.Row
    return db


def extended_cases():
    periods = {
        "2025年": (20250101, 20251231),
        "2025年第一季度": (20250101, 20250331),
        "2025年1月": (20250101, 20250131),
        "2025年2月": (20250201, 20250228),
        "2025年3月": (20250301, 20250331),
        "2025年4月": (20250401, 20250430),
        "2024年第四季度": (20241001, 20241231),
    }
    projections = {
        "销售总额": "ROUND(SUM(f.order_amount),2)",
        "订单量": "COUNT(DISTINCT f.order_id)",
        "客单价": "ROUND(SUM(f.order_amount)*1.0/NULLIF(COUNT(DISTINCT f.order_id),0),2)",
        "销量": "SUM(f.order_quantity)",
    }
    region = " JOIN dim_region r ON f.region_id=r.region_id"
    product = " JOIN dim_product p ON f.product_id=p.product_id"
    scopes = [
        ("", "", "", ""),
        ("各大区", region, "r.region_name", ""),
        ("各省份", region, "r.province", ""),
        ("各品牌", product, "p.brand", ""),
        ("各品类", product, "p.category", ""),
        ("华北地区", region, "", " AND r.region_name='华北'"),
        ("华东地区", region, "", " AND r.region_name='华东'"),
    ]
    with closing(teaching_database()) as db:
        for period, (start, end) in periods.items():
            for metric, formula in projections.items():
                for i, (scope, join, key, where) in enumerate(scopes):
                    sql = f"SELECT {key + ', ' if key else ''}{formula} FROM fact_order f{join} WHERE f.date_id BETWEEN {start} AND {end}{where}"
                    if key:
                        sql += f" GROUP BY {key} ORDER BY {key}"
                    yield {
                        "id": f"order-{start}-{end}-{metric}-{i}",
                        "question": f"统计{period}{scope}的{metric}",
                        "type": "result",
                        "reference_sql": sql,
                        "rows": [list(row) for row in db.execute(sql)],
                    }


class TeachingWarehouse:
    def __init__(self, db):
        self.db = db
        self.catalog = yaml.safe_load(
            (PROJECT_ROOT / "conf/meta_config.yaml").read_text(encoding="utf8")
        )
        self.keys = {}
        self.schema = {}
        for table in self.catalog["tables"]:
            name = table["name"]
            for col in table["columns"]:
                col["id"] = name + "." + col["name"]
            columns = db.execute(f"PRAGMA table_info({name})").fetchall()
            self.schema[name] = {col["name"]: col["type"] for col in columns}
            self.keys[name] = [(col["name"],) for col in columns if col["pk"]]
        for item in self.catalog["metrics"]:
            item["id"] = "metric." + item["name"]

    async def get_query_catalog(self):
        return self.catalog

    async def get_schema_columns(self):
        return self.schema

    async def get_join_schema(self):
        return self.keys, {
            (table, col): (kind.lower(), None)
            for table, cols in self.schema.items()
            for col, kind in cols.items()
        }

    async def validate(self, sql):
        self.db.execute("EXPLAIN " + sql)

    async def run(self, sql):
        return [dict(row) for row in self.db.execute(sql)], False


async def run_benchmark(cases):
    from langchain_core.callbacks import AsyncCallbackHandler

    from app.agent.graph import graph
    from app.core.query_metrics import QueryMetrics

    class Offline(AsyncCallbackHandler):
        raise_error = True
        run_inline = True

        async def on_chat_model_start(self, *args, **kwargs):
            raise RuntimeError("离线评测不允许模型调用")

    times = []
    failures = {}
    calls = 0
    with closing(teaching_database()) as db:
        warehouse = TeachingWarehouse(db)
        for case in cases:
            metrics = QueryMetrics()
            started = time.perf_counter()
            try:
                events = [
                    event
                    async for event in graph.astream(
                        input={"query": case["question"]},
                        context={
                            "meta_mysql_repository": warehouse,
                            "dw_mysql_repository": warehouse,
                            "query_metrics": metrics,
                        },
                        stream_mode="custom",
                        config={"callbacks": [Offline(), metrics]},
                    )
                ]
                issue = compare_event(case, events[-1])
                if issue or metrics.query_path != "template":
                    failures[case["id"]] = issue or "未命中模板"
            except Exception as exc:
                failures[case["id"]] = str(exc)
            calls += metrics.model_calls
            times.append(round((time.perf_counter() - started) * 1000, 2))
    return {
        "passed": len(times) - len(failures),
        "failures": failures,
        "model_calls": calls,
        "graph_ms": percentiles(times),
    }


if __name__ == "__main__":
    report = asyncio.run(run_benchmark(extended_cases()))
    print(json.dumps(report, ensure_ascii=False))
    raise SystemExit(int(bool(report["failures"] or report["model_calls"])))
