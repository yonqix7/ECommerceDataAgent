"""用 Olist 已发布快照验证 AskGraph 的单轮中文问数。"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from olist_agent.ask_graph import AskAnswer, AskGraph
from olist_agent.config import ConfigurationError, load_runtime_config, load_snapshot_dir
from olist_agent.model_adapter import FixedResponseModel, ModelAdapter, OpenAICompatibleModel
from olist_agent.semantic_query import DateRange


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
QUESTION = "2018 年上半年哪个州的配送延迟率最高？"
PERIOD = DateRange(start=date(2018, 1, 1), end=date(2018, 7, 1))
EXPECTED_ROW = {
    "customer__customer_state": "AL",
    "delivery_delay_rate": 0.25,
    "late_order_count": 40,
    "eligible_delivery_order_count": 160,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="使用 .env 中配置的模型生成查询计划。")
    args = parser.parse_args()

    model: ModelAdapter
    try:
        if args.live:
            config = load_runtime_config(ENV_FILE)
            model = OpenAICompatibleModel(config)
            snapshot_dir = config.snapshot_dir
        else:
            # 只替换模型响应，语义校验、SQL 编译和数据库执行仍走 AskGraph 的正常路径。
            model = FixedResponseModel(json.dumps({"query": {
                "metrics": ["配送延迟率"],
                "group_by": ["客户州"],
                "date_range": PERIOD.model_dump(mode="json"),
                "order_by": [{"field": "配送延迟率", "direction": "desc"}],
                "limit": 1,
            }}, ensure_ascii=False))
            snapshot_dir = load_snapshot_dir(ENV_FILE)
    except ConfigurationError as error:
        print(f"FAIL 配置错误。{error}", file=sys.stderr)
        return 1

    print(QUESTION)
    print(f"模型模式 {'真实模型' if args.live else '固定响应'}")
    answer = AskGraph(model, snapshot_dir).invoke(QUESTION)
    if not isinstance(answer, AskAnswer):
        print(f"FAIL {answer.status}（{answer.code}）。{answer.message}", file=sys.stderr)
        if answer.status == "snapshot_unavailable":
            print("可运行 uv run --locked python -m olist_agent.snapshots 发布快照。", file=sys.stderr)
        return 1

    result = answer.result
    print(answer.text)
    print("\n查询计划")
    print(result.query.model_dump_json(indent=2))
    print("\n结果行")
    print(json.dumps(result.rows, ensure_ascii=False, default=str, indent=2))
    print("\n指标口径")
    for metric in result.metrics:
        print(f"{metric.label}（{metric.formula or metric.name}）{metric.description}")
    print("\nSQL")
    print(result.sql)
    print("\n绑定参数")
    print(json.dumps(result.parameters, ensure_ascii=False, default=str))

    # 同时核对聚合值和用于复算的查询依据，数据范围采用左闭右开区间。
    if answer.status != "ok" or result.rows != (EXPECTED_ROW,):
        print(f"FAIL 预期一行 {EXPECTED_ROW}，实际状态 {answer.status}。", file=sys.stderr)
        return 1
    if (
        not result.sql.strip()
        or result.parameters != {"date_start": PERIOD.start, "date_end": PERIOD.end}
        or not any(
            metric.name == "delivery_delay_rate"
            and metric.formula == "late_order_count / eligible_delivery_order_count"
            for metric in result.metrics
        )
    ):
        print("FAIL 查询依据缺少 SQL、正确的日期参数或配送延迟率口径。", file=sys.stderr)
        return 1

    print("PASS AskGraph 返回 AL 州，40 / 160 = 25.00%。")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
