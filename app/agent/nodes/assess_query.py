"""Check answerability against complete verified metadata before any SQL work."""

import asyncio
import json
from datetime import date

from langchain_core.exceptions import OutputParserException
from langchain_core.output_parsers import JsonOutputParser
from langchain_core.prompts import PromptTemplate
from langgraph.runtime import Runtime
from pydantic import ValidationError

from app.agent.context import DataAgentContext
from app.agent.llm import llm
from app.agent.metric_query import compile_metric_query
from app.agent.query_assessment import (
    QueryAssessment,
    validate_assessment,
    verified_catalog,
)
from app.agent.sales_clarification import resolve_sales, sales_choices
from app.agent.state import DataAgentState
from app.core.query_metrics import QueryMetrics, measure_phase
from app.prompt.prompt_loader import load_prompt


async def _load_preflight_inputs(
    runtime: Runtime[DataAgentContext],
    metrics: QueryMetrics | None,
) -> tuple[dict, dict[str, dict[str, str]]]:
    meta_repository = runtime.context["meta_mysql_repository"]
    dw_repository = runtime.context["dw_mysql_repository"]

    async def read_catalog() -> dict:
        with measure_phase(metrics, "catalog_read"):
            return await meta_repository.get_query_catalog()

    async def read_schema() -> dict[str, dict[str, str]]:
        with measure_phase(metrics, "schema_read"):
            return await dw_repository.get_schema_columns()

    tasks = (
        asyncio.create_task(read_catalog()),
        asyncio.create_task(read_schema()),
    )
    try:
        raw_catalog, schema = await asyncio.gather(*tasks)
        return raw_catalog, schema
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def assess_query(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    writer = runtime.stream_writer
    step = "检查问题与数据"
    writer({"type": "progress", "step": step, "status": "running"})
    try:
        metrics = runtime.context.get("query_metrics")
        raw_catalog, schema = await _load_preflight_inputs(runtime, metrics)
        catalog = verified_catalog(raw_catalog, schema)
        today = date.today()
        date_info = {
            "date": today.isoformat(),
            "weekday": today.strftime("%A"),
            "quarter": f"Q{(today.month - 1) // 3 + 1}",
        }
        context = state.get("clarification_context") or {
            "original_query": state["query"],
            "turns": [],
        }
        user_statements = [
            context["original_query"],
            *(turn["answer"] for turn in context["turns"]),
        ]
        snapshot = getattr(
            runtime.context["dw_mysql_repository"], "template_only", False
        )
        fast = (
            None
            if context.get("turns")
            else compile_metric_query(state["query"], today, catalog)
        )
        sales = (
            None if fast or snapshot else resolve_sales(user_statements, today, catalog)
        )
        if isinstance(sales, dict):
            fast = sales
        if fast:
            if metrics:
                metrics.query_path = "template"
            writer({"type": "progress", "step": step, "status": "success"})
            writer(
                {"type": "progress", "step": "按已发布指标生成SQL", "status": "success"}
            )
            return {**fast, "query_catalog": catalog, "date_info": date_info}
        if isinstance(sales, QueryAssessment):
            assessment = sales
        elif snapshot:
            assessment = QueryAssessment(
                status="unsupported",
                reason="missing_data",
                message="本地快照仅支持明确年月或季度的订单指标，请核对快照字段和问题，例如「统计2025年1月各大区的GMV」。",
                missing_information=["可核验的订单指标和时间范围"],
            )
        elif not catalog["tables"]:
            assessment = QueryAssessment(
                status="unsupported",
                reason="missing_data",
                message="当前数据源没有已接入且可用的表结构，请先配置元数据并构建知识库。",
                missing_information=["已接入且与数据库一致的表结构和字段元数据"],
            )
        else:
            prompt = PromptTemplate(
                template=load_prompt("assess_query"),
                input_variables=["catalog", "question", "context", "date_info"],
            )
            prompt_catalog = {
                **catalog,
                "tables": [
                    {
                        **table,
                        "columns": [
                            {
                                key: value
                                for key, value in column.items()
                                if key != "examples"
                            }
                            for column in table["columns"]
                        ],
                    }
                    for table in catalog["tables"]
                ],
            }
            chain = prompt | runtime.context.get("llm", llm) | JsonOutputParser()
            result = await chain.ainvoke(
                {
                    "catalog": json.dumps(
                        prompt_catalog, ensure_ascii=False, default=str
                    ),
                    "question": state["query"],
                    "context": json.dumps(context, ensure_ascii=False),
                    "date_info": json.dumps(date_info, ensure_ascii=False),
                }
            )
            assessment = validate_assessment(
                QueryAssessment.model_validate(result), catalog, user_statements
            )
        writer({"type": "progress", "step": step, "status": "success"})
        if assessment.status != "ready":
            reply = assessment.reply()
            if isinstance(sales, QueryAssessment):
                reply["choices"] = sales_choices(sales)
            writer({"type": "assessment", **reply})
        return {
            "assessment": assessment.model_dump(),
            "query": assessment.resolved_query
            if assessment.status == "ready"
            else state["query"],
            "query_catalog": catalog,
            "date_info": date_info,
        }
    except (OutputParserException, ValidationError) as exc:
        writer({"type": "progress", "step": step, "status": "error"})
        raise RuntimeError(
            "暂时无法可靠理解这个问题，请补充完整问题或稍后重试。"
        ) from exc
    except Exception:
        writer({"type": "progress", "step": step, "status": "error"})
        raise
