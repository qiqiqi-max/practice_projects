"""Versioned regional-pilot semantics and an isolated reconciliation gate."""

from decimal import Decimal

from sqlalchemy import create_engine, text

from app.conf.metric_calculation import MetricCalculation
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository

CONTRACT_VERSION = "regional-orders-v1"
# Same date keys and filters as the current warehouse; not a finance-approved definition.
COMMON = {
    "calendar": "源数仓 fact_order.date_id（日历日）；开始日含、结束日不含",
    "timezone": "不重解释 DATE_ID；业务时区及上游日期归属待确认",
    "population": "所选日期及授权大区内的 fact_order；不另加订单状态或退款筛选",
    "approval": "pilot_only",
}
DEFINITIONS = {
    "GMV": {
        **COMMON,
        "unit": "源订单金额单位；币种与税运费口径待确认",
        "refunds": "不独立扣减退款；不作为财务净收入",
    },
    "订单数": {
        **COMMON,
        "unit": "笔（不同订单号）",
        "refunds": "不按退款重新排除；仅按不同订单号计数",
    },
}
EXPECTED_CALCULATIONS = {
    "GMV": ("sum", ["fact_order.order_amount"], 2),
    "订单数": ("count_distinct", ["fact_order.order_id"], None),
}


def regional_projections(catalog: list[dict], names) -> tuple[dict, list[dict]]:
    lookup = {item["name"]: item for item in catalog}
    projections, definitions = {}, []
    for name in names:
        item = lookup.get(name, {})
        calculation = MetricCalculation.model_validate(item.get("calculation") or {})
        columns = item.get("relevant_columns")
        if (
            calculation.operation,
            columns,
            calculation.decimal_places,
        ) != EXPECTED_CALCULATIONS[name] or calculation.grain != "订单":
            raise ValueError("已发布的试点指标计算口径与试点合同不一致")
        projections[name] = calculation.formula(columns, table_alias="f")
        definitions.append(
            {
                "name": name,
                "definition": item["description"],
                "formula": calculation.formula(columns),
                "grain": calculation.grain,
                "contract_version": CONTRACT_VERSION,
                "governance": DEFINITIONS[name],
            }
        )
    return projections, definitions


class _FixtureSession:
    def __init__(self, connection):
        self.connection = connection

    async def execute(self, statement, parameters):
        return self.connection.execute(statement, parameters)


async def reconcile_pilot_catalog(catalog: list[dict]) -> None:
    """Check candidate formulas through the real bound-scope repository, never the live DB."""
    projections, _ = regional_projections(catalog, EXPECTED_CALCULATIONS)
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(
                text("CREATE TABLE dim_region (region_id TEXT, region_name TEXT)")
            )
            connection.execute(
                text(
                    "CREATE TABLE fact_order (order_id TEXT, region_id TEXT, date_id INT, order_amount NUMERIC)"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO dim_region VALUES ('N','North'), ('N','North'), ('E','East')"
                )
            )
            connection.execute(
                text("""INSERT INTO fact_order VALUES
                ('N0','N',20241231,700), ('N1','N',20250101,12.345),
                ('N2','N',20250131,12.345), ('N3','N',20250201,900),
                ('E1','E',20250102,56.78)""")
            )
            warehouse = DWMySQLRepository(_FixtureSession(connection))
            cases = (
                (("N",), 20250101, 20250201, [("North", "24.69", 2)]),
                (("E",), 20250101, 20250201, [("East", "56.78", 1)]),
                (("N",), 20250201, 20250301, [("North", "900.00", 1)]),
                (("E",), 20250201, 20250301, []),
            )
            for regions, start, end, expected in cases:
                rows, truncated, _ = await warehouse.run_regional_metrics(
                    projections,
                    region_ids=regions,
                    start_date_id=start,
                    end_date_id=end,
                )
                got = [
                    (
                        row["大区"],
                        str(Decimal(str(row["GMV"])).quantize(Decimal(".01"))),
                        row["订单数"],
                    )
                    for row in rows
                ]
                if truncated or got != expected:
                    raise ValueError(f"试点对账未通过 ({CONTRACT_VERSION})")
    finally:
        engine.dispose()
