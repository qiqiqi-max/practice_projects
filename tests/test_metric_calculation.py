from pathlib import Path

import pytest
import yaml

from app.agent.query_assessment import (
    QueryAssessment,
    check_sql_context,
    validate_assessment,
)
from app.api.schemas.admin_knowledge_schema import MetadataUpdate
from app.services.demo_query_service import _build_sql

CONFIG = Path(__file__).resolve().parents[1] / "conf" / "meta_config.yaml"


def test_aov_uses_amount_per_distinct_order():
    metadata = MetadataUpdate.model_validate(
        {"revision": "test", **yaml.safe_load(CONFIG.read_text(encoding="utf-8"))}
    )
    aov = next(metric for metric in metadata.metrics if metric.name == "AOV")
    assessment = QueryAssessment(
        status="ready",
        reason="clear",
        resolved_query="统计一季度 AOV",
        required_tables=["fact_order"],
        metrics=[
            {
                "name": "AOV",
                "source": "configured",
                "metric_id": "AOV",
                "definition": aov.description,
                "required_columns": aov.relevant_columns,
            }
        ],
    )
    columns = [
        {**column.model_dump(), "id": f"fact_order.{column.name}"}
        for table in metadata.tables
        if table.name == "fact_order"
        for column in table.columns
    ]
    result = validate_assessment(
        assessment,
        {
            "tables": [{"name": "fact_order", "columns": columns}],
            "metrics": [{"id": aov.name, **aov.model_dump()}],
        },
        ["统计一季度 AOV"],
    )

    assert result.status == "ready"
    assert result.required_columns == ["fact_order.order_amount", "fact_order.order_id"]


def test_demo_counts_orders_by_id_and_resolves_average_before_amount_alias():
    count, _, _ = _build_sql("按会员等级统计订单数")
    aov, _, _ = _build_sql("统计平均订单金额")

    assert "COUNT(DISTINCT f.order_id)" in count
    assert "SUM(f.order_amount) / NULLIF(COUNT(DISTINCT f.order_id), 0)" in aov


def test_unknown_metric_operation_is_rejected_by_metadata_editor():
    data = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    data["metrics"][0]["calculation"] = {"operation": "invalid", "grain": "订单"}
    with pytest.raises(ValueError, match="operation"):
        MetadataUpdate.model_validate({"revision": "test", **data})


def test_governed_metric_requires_a_visible_business_definition():
    data = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    data["metrics"][0]["description"] = ""
    with pytest.raises(ValueError, match="description"):
        MetadataUpdate.model_validate({"revision": "test", **data})


ORDER_TABLE = {
    "name": "fact_order",
    "columns": [
        {"name": "order_id", "type": "varchar"},
        {"name": "order_amount", "type": "float"},
        {"name": "date_id", "type": "int"},
    ],
}
AOV_FORMULA = (
    "ROUND(SUM(fact_order.order_amount) / "
    "NULLIF(COUNT(DISTINCT fact_order.order_id), 0), 2)"
)


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT {AOV_FORMULA} AS value FROM fact_order",
        f"SELECT {AOV_FORMULA.replace('ROUND(', 'ROUND((', 1).replace(', 2)', '), 2)')} FROM fact_order",
        f"WITH q AS (SELECT {AOV_FORMULA} AS value FROM fact_order) "
        "SELECT q.value FROM q",
    ],
)
def test_sql_accepts_canonical_metric_in_returned_column(sql):
    check_sql_context(sql, [ORDER_TABLE], metric_formulas={"AOV": AOV_FORMULA})


def test_sql_rejects_wrong_aggregation_even_if_it_uses_both_fields():
    with pytest.raises(ValueError, match="AOV"):
        check_sql_context(
            "SELECT SUM(o.order_amount) / COUNT(o.order_id) FROM fact_order o",
            [ORDER_TABLE],
            metric_formulas={"AOV": AOV_FORMULA},
        )


def test_sql_rejects_correct_formula_hidden_in_unused_cte():
    with pytest.raises(ValueError, match="AOV"):
        check_sql_context(
            f"WITH q AS (SELECT {AOV_FORMULA} AS value FROM fact_order) "
            "SELECT SUM(order_amount) FROM fact_order",
            [ORDER_TABLE],
            metric_formulas={"AOV": AOV_FORMULA},
        )


def test_sql_rejects_formula_sourced_from_two_fact_aliases():
    formula = AOV_FORMULA.replace("fact_order.order_amount", "f.order_amount")
    formula = formula.replace("fact_order.order_id", "g.order_id")
    with pytest.raises(ValueError, match="AOV"):
        check_sql_context(
            f"SELECT {formula} FROM fact_order f JOIN fact_order g ON f.date_id = g.date_id",
            [ORDER_TABLE],
            metric_formulas={"AOV": AOV_FORMULA},
        )


def test_query_cannot_skip_governed_metric_by_using_its_alias():
    column = {"name": "order_amount", "id": "fact_order.order_amount"}
    assessment = QueryAssessment(
        status="ready",
        reason="clear",
        resolved_query="按月统计销售额",
        required_tables=["fact_order"],
        required_columns=[column["id"]],
    )
    catalog = {
        "tables": [{"name": "fact_order", "columns": [column]}],
        "metrics": [
            {
                "id": "gmv",
                "name": "GMV",
                "alias": ["销售额"],
                "calculation": {"operation": "sum", "grain": "订单"},
                "description": "订单金额总和",
                "relevant_columns": [column["id"]],
            }
        ],
    }
    assert (
        validate_assessment(assessment, catalog, ["按月统计销售额"]).status == "clarify"
    )
