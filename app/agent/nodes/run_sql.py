"""
SQL 执行节点

负责执行最终 SQL，并记录查询结果。
它是当前 SQL 闭环的结束节点，执行完成后流程进入 END。
"""

from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.query_assessment import confirmed_plan
from app.agent.state import DataAgentState
from app.core.log import logger
from app.services.analysis import comparisons, insights
from app.services.result_context import result_context


async def run_sql(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """执行 SQL 并产出最终问数结果"""

    writer = runtime.stream_writer
    step = "执行SQL"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        # 这里拿到的可能是 generate_sql 直接通过校验的 SQL，也可能是 correct_sql 覆盖后的 SQL
        sql = state["sql"]
        dw_mysql_repository = runtime.context["dw_mysql_repository"]

        # 真实数据库访问统一封装在仓储层，节点只负责从状态取 SQL 并触发执行
        result, truncated = await dw_mysql_repository.run(sql)
        plan = confirmed_plan(state["assessment"], state["query_catalog"])
        context = result_context(sql, plan["metrics"])
        if spec := state.get("analysis_spec"):
            context["analysis"] = spec
            changes = comparisons(spec, result, truncated)
            if changes:
                context["comparisons"] = changes
            context["insights"] = insights(spec, result, truncated, changes)
        logger.info("SQL执行返回 {} 行，是否截断：{}", len(result), truncated)
        writer({"type": "progress", "step": step, "status": "success"})
        # truncated 和 sql 是附加字段，data 仍是结果行列表，兼容前端表格和历史记录
        writer(
            {
                "type": "result",
                "data": result,
                "truncated": truncated,
                "sql": sql,
                "result_context": context,
            }
        )

    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
