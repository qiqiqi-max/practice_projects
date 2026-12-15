"""Expand the three recall inputs together and share one embedding batch."""

from typing import Annotated

from langchain_core.exceptions import OutputParserException
from langchain_core.output_parsers import JsonOutputParser
from langchain_core.prompts import PromptTemplate
from langgraph.runtime import Runtime
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.agent.context import DataAgentContext
from app.agent.keyword_utils import dedupe_preserve_order
from app.agent.llm import llm
from app.agent.state import DataAgentState, PreparedRecall
from app.core.log import logger
from app.core.query_metrics import measure_phase
from app.prompt.prompt_loader import load_prompt

Keyword = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
]


class KeywordGroups(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    column: list[Keyword] = Field(max_length=24)
    metric: list[Keyword] = Field(max_length=24)
    value: list[Keyword] = Field(max_length=24)


async def prepare_recall(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    step = "准备召回"
    writer = runtime.stream_writer
    writer({"type": "progress", "step": step, "status": "running"})
    metrics = runtime.context.get("query_metrics")
    try:
        prompt = PromptTemplate(
            template=load_prompt("prepare_recall"), input_variables=["query"]
        )
        chain = prompt | runtime.context.get("llm", llm) | JsonOutputParser()
        try:
            with measure_phase(metrics, "recall.shared.expand"):
                groups = KeywordGroups.model_validate(
                    await chain.ainvoke({"query": state["query"]})
                )
        except OutputParserException, ValidationError:
            logger.warning("联合召回扩展未返回有效分组，使用各路独立扩展")
            writer({"type": "progress", "step": step, "status": "success"})
            return {}
        if not groups.column or not groups.metric:
            writer({"type": "progress", "step": step, "status": "success"})
            return {}

        original = state["keywords"]
        column = dedupe_preserve_order([*original, *groups.column])
        metric = dedupe_preserve_order([*original, *groups.metric])
        value = (
            dedupe_preserve_order([*original, *groups.value]) if groups.value else None
        )
        words = dedupe_preserve_order([*column, *metric])
        with measure_phase(metrics, "recall.shared.embed"):
            vectors = (
                await runtime.context["embedding_client"].aembed_documents(words)
                if words
                else []
            )
        by_word = dict(zip(words, vectors, strict=True))
        planned = PreparedRecall(
            column_embeddings=[by_word[word] for word in column],
            metric_embeddings=[by_word[word] for word in metric],
            value_keywords=value,
        )
        writer({"type": "progress", "step": step, "status": "success"})
        return {"prepared_recall": planned}
    except Exception:
        writer({"type": "progress", "step": step, "status": "error"})
        raise
