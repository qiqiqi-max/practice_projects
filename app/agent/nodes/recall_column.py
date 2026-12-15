"""
字段召回节点

负责根据关键词从字段向量知识库中召回候选字段
它解决的是“用户问题可能对应哪些数据库字段”的问题
本章的主线是：关键词扩展 -> Embedding -> Qdrant 相似度检索 -> ColumnInfo 去重
"""

import asyncio

from langchain_core.output_parsers import JsonOutputParser
from langchain_core.prompts import PromptTemplate
from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.keyword_utils import dedupe_preserve_order
from app.agent.llm import llm
from app.agent.state import DataAgentState
from app.core.log import logger
from app.core.query_metrics import measure_phase
from app.entities.column_info import ColumnInfo
from app.prompt.prompt_loader import load_prompt


async def recall_column(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """召回和用户问题语义相关的字段元数据"""

    writer = runtime.stream_writer
    step = "召回字段信息"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        # state 保存图内业务中间结果：原始问题和上游抽取出的关键词
        keywords = state["keywords"]
        query = state["query"]
        # context 保存外部运行时工具：向量仓储和 Embedding 客户端
        column_qdrant_repository = runtime.context["column_qdrant_repository"]
        embedding_client = runtime.context["embedding_client"]

        metrics = runtime.context.get("query_metrics")
        if (prepared := state.get("prepared_recall")) is not None:
            embeddings = prepared["column_embeddings"]
        else:
            # 用 LLM 把用户问法扩展成“字段语义”列表，例如“销售总额”可扩展出“销售金额”
            prompt = PromptTemplate(
                template=load_prompt("extend_keywords_for_column_recall"),
                input_variables=["query"],
            )
            # 提示词要求模型只输出 JSON 数组，解析后 result 就是 list[str]
            output_parser = JsonOutputParser()
            # LCEL 管道：填充提示词 -> 调用模型 -> 解析 JSON
            chain = prompt | runtime.context.get("llm", llm) | output_parser

            with measure_phase(metrics, "recall.column.expand"):
                result = await chain.ainvoke({"query": query})

            # 原始关键词和 LLM 扩展词一起参与召回，保序去重以保证请求顺序稳定
            keywords = dedupe_preserve_order([*keywords, *result])

            # 查询词必须先转成向量，才能和第 9 章写入 Qdrant 的字段向量做相似度检索
            # 所有关键词合并成一次批量 Embedding，只做一次模型前向计算
            # 关键词为空时不发起请求，远程 Embedding 服务不一定接受空批次
            with measure_phase(metrics, "recall.column.embed"):
                embeddings = (
                    await embedding_client.aembed_documents(keywords)
                    if keywords
                    else []
                )
        # 各关键词的检索互不依赖，并发执行；gather 按入参顺序返回结果
        with measure_phase(metrics, "recall.column.search"):
            search_results: list[list[ColumnInfo]] = await asyncio.gather(
                *(
                    column_qdrant_repository.search(embedding)
                    for embedding in embeddings
                )
            )

        # 用字段 id 做唯一键，因为多个关键词、同一字段的多个向量点都可能命中同一个字段
        # 按关键词顺序、再按命中顺序写入，保留首次出现的字段
        column_info_map: dict[str, ColumnInfo] = {}
        for current_column_infos in search_results:
            for column_info in current_column_infos:
                if column_info.id not in column_info_map:
                    column_info_map[column_info.id] = column_info

        # 写回 state 的是去重后的 ColumnInfo 列表，不暴露 Qdrant 原始 point 结构
        retrieved_column_infos: list[ColumnInfo] = list(column_info_map.values())

        writer({"type": "progress", "step": step, "status": "success"})
        return {"retrieved_column_infos": retrieved_column_infos}
    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
