"""Classify a new message and answer small talk in the same model call."""

import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, StringConstraints

from olist_agent.model_adapter import ModelAdapter, generate_structured_output


_INSTRUCTIONS = """
你是 Olist 数据助手。根据 question 判断用户是在问数还是闲聊。
查询数据、要求统计或分析、修改上一轮查询的指标、筛选、日期、分组等，都返回 {"intent":"analytics"}。
即使指标或条件可能不受支持，也把该请求交给问数流程。问候或感谢与问数同时出现时，优先问数。
previous_query 是上一次已确认查询的摘要，仅用于理解“那按月呢”之类的追问。单独的感谢仍是闲聊。
问候、感谢、询问助手能做什么以及其他普通聊天使用 small_talk，并用用户的语言给出简短自然的 reply。
介绍能力时可以提到 Olist 订单、金额和配送指标。不编造查询结果或声称已经执行查询。
""".strip()


class AnalyticsIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal["analytics"]


class SmallTalkIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal["small_talk"]
    reply: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _IntentOutput(RootModel[Annotated[AnalyticsIntent | SmallTalkIntent, Field(discriminator="intent")]]):
    pass


def classify_intent(
    model: ModelAdapter, question: str, *, previous_query: dict[str, object] | None = None,
) -> AnalyticsIntent | SmallTalkIntent:
    prompt: dict[str, object] = {"question": question}
    if previous_query is not None:
        prompt["previous_query"] = {
            field: previous_query.get(field) for field in ("metrics", "date_range", "group_by")
        }
    return generate_structured_output(
        model,
        _IntentOutput,
        instructions=_INSTRUCTIONS,
        prompt=json.dumps(prompt, ensure_ascii=False),
        example={"intent": "small_talk", "reply": "你好！我可以帮你查询 Olist 的订单、金额和配送数据。"},
    ).root
