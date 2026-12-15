"""
SQL 校验节点

负责在真正执行查询前，用数据库解析一次生成的 SQ
校验结果不在这里决定流程走向，而是通过 state["error"] 交给 graph.py 的条件边判断
"""

import re

from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.query_assessment import check_sql_context, confirmed_plan
from app.agent.state import DataAgentState
from app.conf.app_config import app_config
from app.core.log import logger
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository


async def validate_sql(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """校验 SQL，并返回 error 字段控制后续条件分支"""

    writer = runtime.stream_writer
    step = "校验SQL"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        # 读取 generate_sql 或 correct_sql 写入状态的候选 SQL
        sql = state["sql"]

        # SQL 可用性必须交给真实数仓判断，这里从运行时上下文取 DW Repository
        dw_mysql_repository: DWMySQLRepository = runtime.context["dw_mysql_repository"]

        try:
            if assessment := state.get("assessment"):
                plan = confirmed_plan(assessment, state["query_catalog"])
                formulas = {
                    metric["name"]: metric["formula"]
                    for metric in plan["metrics"]
                    if "formula" in metric
                }
                unique_keys = column_types = None
                if formulas and re.search(r"\b(?:join|straight_join)\b", sql, re.I):
                    (
                        unique_keys,
                        column_types,
                    ) = await dw_mysql_repository.get_join_schema()
                check_sql_context(
                    sql,
                    state["table_infos"],
                    required_columns=assessment["required_columns"],
                    database=getattr(dw_mysql_repository, "database", None)
                    or app_config.db_dw.database,
                    metric_formulas=formulas,
                    unique_keys=unique_keys,
                    column_types=column_types,
                )
            # validate 内部使用 explain <sql>，只关心数据库能否成功解析这条 SQL
            estimate = await dw_mysql_repository.validate(sql)
            if metrics := runtime.context.get("query_metrics"):
                metrics.estimated_rows = estimate if isinstance(estimate, int) else None
            writer({"type": "progress", "step": step, "status": "success"})
            logger.info("SQL语法正确")
            attempts = [
                *state.get("sql_attempts", []),
                {
                    "attempt": len(state.get("sql_attempts", [])) + 1,
                    "sql": sql,
                    "error": None,
                },
            ]
            return {"error": None, "sql_attempts": attempts}
        except Exception as e:
            # 不抛出异常中断图执行，而是把错误写入状态，供条件分支进入 correct_sql
            logger.info(f"SQL语法错误：{str(e)}")
            # 校验未通过要如实标记，前端步骤列表会在修正后重新校验时刷新状态
            writer({"type": "progress", "step": step, "status": "error"})
            attempts = [
                *state.get("sql_attempts", []),
                {
                    "attempt": len(state.get("sql_attempts", [])) + 1,
                    "sql": sql,
                    "error": str(e),
                },
            ]
            return {"error": str(e), "sql_attempts": attempts}

    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
