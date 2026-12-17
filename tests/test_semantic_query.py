import hashlib
import json
import os
import sqlite3
import subprocess
import sysconfig
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

import duckdb
from docx import Document
from fastapi.testclient import TestClient
from metricflow.execution.execution_plan import SqlStatement
from metricflow_semantics.sql.sql_bind_parameters import SqlBindParameterSet
from streamlit.testing.v1 import AppTest

from olist_agent.api import create_app
from olist_agent.ask_graph import AskAnswer, AskChart, AskFailure, AskGraph
from olist_agent.config import RuntimeConfig
from olist_agent.metric_catalog import MetricCatalog, QueryValidationError
from olist_agent.metricflow_compiler import MetricFlowCompilationError, MetricFlowCompiler
from olist_agent.model_adapter import FixedResponseModel, ModelAdapter, ModelAdapterError
from olist_agent.query_executor import DuckDBQueryExecutor, QueryExecutionError, UndefinedRatio
from olist_agent.query_planner import QueryPlan, QueryPlanFailure, draft_query, plan_query
from olist_agent.report_graph import ReportGraph
from olist_agent.report_jobs import ReportJobStore
from olist_agent.report_spec import ReportSpec, get_report_template
from olist_agent.report_worker import ReportWorker
from olist_agent.semantic_query import (
    DEFAULT_QUERY_LIMIT, MAX_QUERY_LIMIT, ComparisonFilter, MembershipFilter, SemanticQuery, validate_query,
)
from olist_agent.snapshots import Snapshot
from test_report_graph import _evidence, _select_claims


PROJECT_ROOT = Path(__file__).resolve().parents[1]
_ANALYTICS_INTENT = '{"intent":"analytics"}'


def _streamlit_http_payload(request, response):
    payload = BytesIO(response.content)
    if response.status_code >= 400:
        raise HTTPError(request.full_url, response.status_code, response.reason_phrase, response.headers, payload)
    payload.status = response.status_code
    payload.headers = response.headers
    return payload


class ChatRoutingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.config = RuntimeConfig(
            model_endpoint="https://mock.invalid", model_name="test", model_api_key="test",
            snapshot_dir=root / "snapshots", checkpoint_db_path=root / "ask.sqlite",
            jobs_db_path=root / "jobs.sqlite", report_output_dir=root / "reports",
        )

    def test_small_talk_uses_only_intent_model_without_a_snapshot(self):
        small_talk = json.dumps({"intent": "small_talk", "reply": "你好！"})
        completions = [
            BytesIO(json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": content}}]}).encode())
            for content in (small_talk, _ANALYTICS_INTENT)
        ]
        with (
            patch("olist_agent.model_adapter.urlopen", side_effect=completions) as model_call,
            patch("olist_agent.ask_graph.load_current_snapshot", side_effect=FileNotFoundError) as load_snapshot,
            TestClient(create_app(self.config)) as client,
        ):
            reply = client.post("/chat", json={"question": "你好", "thread_id": "routing"})
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(reply.json(), {"thread_id": "routing", "status": "chat_reply", "text": "你好！"})
            model_call.assert_called_once()
            self.assertEqual(model_call.call_args.kwargs["timeout"], 10.0)
            load_snapshot.assert_not_called()

            reply = client.post("/chat", json={"question": "订单量", "thread_id": "routing"})
            self.assertEqual((reply.status_code, reply.json()["status"]), (503, "snapshot_unavailable"))
            self.assertEqual(model_call.call_count, 2)
            load_snapshot.assert_called_once_with(self.config.snapshot_dir.resolve())

    def test_intent_errors_return_before_loading_a_snapshot(self):
        model = Mock(spec=ModelAdapter)
        cases = (
            ('{"intent":"unknown"}', 502, "invalid_model_response", False),
            ('{"intent":"small_talk","reply":"  "}', 502, "invalid_model_response", False),
            (ModelAdapterError("model_unavailable", "model_connection_failed", "模型暂时不可用。", retryable=True),
             503, "model_unavailable", True),
        )
        with (
            patch("olist_agent.ask_graph.load_current_snapshot") as load_snapshot,
            TestClient(create_app(self.config, model=model)) as client,
        ):
            for completion, code, status, retryable in cases:
                with self.subTest(status=status, completion=completion):
                    model.complete_json.side_effect = [completion]
                    reply = client.post("/chat", json={"question": "你好", "thread_id": "intent-errors"})
                    self.assertEqual((reply.status_code, reply.json()["status"], reply.json()["retryable"]), (
                        code, status, retryable,
                    ))
            self.assertEqual(model.complete_json.call_count, len(cases))
            load_snapshot.assert_not_called()


class SemanticQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The DuckDB adapter treats '#' in the Windows sandbox temp path as a URI fragment.
        scratch_dir = PROJECT_ROOT / ".olist"
        scratch_dir.mkdir(exist_ok=True)
        temp = TemporaryDirectory(prefix="semantic-query-", dir=scratch_dir)
        cls.addClassCleanup(temp.cleanup)
        build_dir = Path(temp.name)
        target = build_dir / "target"
        database = target / "warehouse.duckdb"
        warehouse = PROJECT_ROOT / "warehouse"
        dbt = Path(sysconfig.get_path("scripts")) / ("dbt.exe" if os.name == "nt" else "dbt")
        result = subprocess.run(
            [str(dbt), "parse", "--project-dir", str(warehouse), "--profiles-dir", str(warehouse), "--no-use-colors"],
            env={
                **os.environ,
                "DBT_TARGET_PATH": str(target),
                "DBT_LOG_PATH": str(build_dir / "logs"),
                "OLIST_WAREHOUSE_DATABASE": str(database),
                "OLIST_RAW_DATABASE": str(build_dir / "raw.duckdb"),
                "PYTHONIOENCODING": "utf-8",
            },
            capture_output=True,
            encoding="utf-8",
        )
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        manifest = target / "semantic_manifest.json"
        cls.catalog = MetricCatalog.from_manifest(manifest)

        with duckdb.connect(str(database)) as connection:
            connection.execute("""
                create schema analytics;
                create table analytics.dim_customers (customer_id varchar, customer_state varchar);
                insert into analytics.dim_customers values ('sp', 'SP'), ('al', 'AL'), ('rj', 'RJ');
                create table analytics.fct_payments (
                    order_id varchar, customer_id varchar, order_purchase_date date,
                    payment_type varchar, payment_installments integer, payment_value decimal(18, 2)
                );
                insert into analytics.fct_payments values
                    ('before', 'sp', '2018-05-31', 'credit_card', 2, 100.00),
                    ('first', 'sp', '2018-06-01', 'credit_card', 2, 30.00),
                    ('last', 'al', '2018-06-30', 'credit_card', 3, 44.25),
                    ('end', 'sp', '2018-07-01', 'credit_card', 2, 170.00),
                    ('boleto', 'sp', '2018-06-01', 'boleto', 1, 200.00),
                    ('other_state', 'rj', '2018-06-15', 'credit_card', 2, 20.00),
                    ('quoted', 'sp', '2018-06-15', 'O''Brien {{example}};', 2, 8.50),
                    ('unrecorded_method', 'sp', '2018-06-20', null, 1, 12.00),
                    ('missing_amount', 'sp', '2018-06-21', 'missing_amount', 1, null);
                create table analytics.fct_orders as
                    select order_id, customer_id, order_purchase_date,
                           case when order_id <> 'quoted' then customer_id end as customer_unique_id,
                           order_id in ('first', 'last') as is_delivery_eligible,
                           order_id = 'last' as is_delivery_late
                    from analytics.fct_payments;
                create table analytics.fct_order_reviews as
                    select order_id, customer_id, order_purchase_date, 4 as review_score
                    from analytics.fct_orders where order_id = 'first';
                create table analytics.dim_calendar as
                    select cast(day as date) as date_day
                    from generate_series(date '2018-05-31', date '2018-07-01', interval 1 day) as days(day);
            """)
        cls.snapshot = Snapshot(
            target, hashlib.sha256(database.read_bytes()).hexdigest(), hashlib.sha256(manifest.read_bytes()).hexdigest()
        )

    def test_report_sections_accept_their_scoped_filters_in_the_semantic_catalog(self):
        spec = ReportSpec.model_validate({
            "template_id": "business_overview",
            "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
            "customer_states": ["AL"],
            "product_filters": {"categories": ["alimentos"]},
        })
        for section in get_report_template(spec.template_id).sections:
            if not section.metrics:
                continue
            with self.subTest(section=section.section_id):
                query = SemanticQuery(
                    metrics=section.metrics,
                    group_by=section.group_by,
                    date_range=spec.date_range,
                    filters=spec.filters_for(section),
                )
                self.assertEqual(validate_query(self.catalog, query), query)

    def test_fixed_model_output_becomes_a_normalized_query_plan(self):
        model = FixedResponseModel("""{
            "query": {
                "metrics": ["延迟率"],
                "group_by": ["客户州"],
                "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
                "filters": [{"dimension": "州", "operator": "in", "values": ["AL", "SP"]}],
                "order_by": [{"field": "延迟率", "direction": "desc"}],
                "limit": 1
            }
        }""")
        result = plan_query(model, self.catalog, "2018 年上半年 AL 和 SP 哪个州的配送延迟率最高？")

        self.assertIsInstance(result, QueryPlan)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.query.metrics, ("delivery_delay_rate",))
        self.assertEqual(result.query.group_by, ("customer__customer_state",))
        self.assertEqual(result.query.date_range.start, date(2018, 1, 1))
        self.assertEqual(result.query.date_range.end, date(2018, 7, 1))
        self.assertEqual(result.query.filters, (MembershipFilter(
            dimension="customer__customer_state", operator="in", values=("AL", "SP"),
        ),))
        self.assertEqual(result.query.order_by[0].field, "delivery_delay_rate")
        self.assertEqual(result.query.order_by[0].direction, "desc")
        self.assertEqual(result.query.limit, 1)

    def test_invalid_model_outputs_have_diagnostic_statuses(self):
        for response, code, field in (
            ("   ", "empty_response", None),
            ('{"query":', "invalid_json", None),
            ("[]", "invalid_response_fields", "response"),
            ("{}", "invalid_response_fields", "query"),
            ('{"query":{"metrics":["订单量"],"limit":"10"}}', "invalid_response_fields", "query.limit"),
            ('{"query":{"metrics":["订单量"],"sql":"untrusted"}}', "invalid_response_fields", "query.sql"),
        ):
            with self.subTest(code=code, field=field):
                result = plan_query(FixedResponseModel(response), self.catalog, "订单量")
                self.assertIsInstance(result, QueryPlanFailure)
                self.assertEqual((result.status, result.code, result.field), ("invalid_model_response", code, field))
                self.assertNotIn("untrusted", result.message)

    def test_planner_preserves_clarification_and_compatible_dimensions(self):
        model = FixedResponseModel(
            '{"query":{"metrics":["销售额"],"date_range":{"start":"2018-01-01","end":"2018-07-01"}}}'
        )
        result = plan_query(model, self.catalog, "2018 年上半年销售额")
        self.assertIsInstance(result, QueryPlanFailure)
        self.assertEqual((result.status, result.code, result.field), ("needs_clarification", "ambiguous_metric", "metrics"))
        self.assertEqual({metric.name for metric in result.candidates}, {"delivered_item_amount", "payment_amount"})
        self.assertEqual(result.proposed_query.date_range.end, date(2018, 7, 1))

        model = FixedResponseModel('{"query":{"metrics":["支付金额"],"group_by":["品类"]}}')
        result = plan_query(model, self.catalog, "支付金额按品类")
        self.assertIsInstance(result, QueryPlanFailure)
        self.assertEqual((result.status, result.code), ("unsupported_query", "incompatible_dimension"))
        self.assertIn("customer__customer_state", {dimension.name for dimension in result.available_dimensions})

        result = plan_query(FixedResponseModel('{"query": null}'), self.catalog, "今天的天气怎么样？")
        self.assertIsInstance(result, QueryPlanFailure)
        self.assertEqual((result.status, result.code), ("unsupported_query", "out_of_scope"))

    def test_ask_graph_answers_in_chinese_with_query_evidence(self):
        # 复用已构建的语义清单和 DuckDB，模型只替换为确定性的 JSON 响应。
        model = FixedResponseModel(json.dumps({"query": {
            "metrics": ["配送延迟率"],
            "group_by": ["州"],
            "date_range": {"start": "2018-06-01", "end": "2018-07-01"},
            "order_by": [{"field": "配送延迟率", "direction": "desc"}],
            "limit": 1,
        }}, ensure_ascii=False))
        graph = AskGraph(model, self.snapshot.directory, intent_model=FixedResponseModel(_ANALYTICS_INTENT))
        with (
            patch("olist_agent.ask_graph.load_current_snapshot", return_value=self.snapshot) as load_snapshot,
            patch("olist_agent.ask_graph.draft_query", wraps=draft_query) as draft,
        ):
            answer = graph.invoke("2018 年 6 月哪个州的配送延迟率最高？")

        load_snapshot.assert_called_once_with(self.snapshot.directory)
        self.assertEqual(draft.call_args.kwargs["candidate_metrics"][0].name, "delivery_delay_rate")
        self.assertIsInstance(answer, AskAnswer)
        self.assertEqual(answer.status, "ok")
        self.assertIn("AL 位列首位", answer.text)
        self.assertIn("配送延迟率为 100.00%（1 笔延迟订单 / 1 笔有效配送订单）", answer.text)
        self.assertEqual(answer.result.rows, ({
            "customer__customer_state": "AL", "delivery_delay_rate": 1.0,
            "late_order_count": 1, "eligible_delivery_order_count": 1,
        },))
        metric = answer.result.metrics[0]
        self.assertEqual(metric.formula, "late_order_count / eligible_delivery_order_count")
        self.assertIn("分母为零", metric.description)
        self.assertIn("SELECT", answer.result.sql)
        self.assertEqual(answer.result.parameters["date_end"], date(2018, 7, 1))
        self.assertEqual(answer.result.data_version, self.snapshot.data_version)
        self.assertEqual(answer.result.semantic_version, self.snapshot.semantic_version)
        self.assertIsNone(answer.chart)

    def test_ask_graph_returns_trend_metadata_and_actual_coverage(self):
        model = FixedResponseModel(json.dumps({"query": {
            "metrics": ["payment_amount"],
            "group_by": ["customer__customer_state", "metric_time__month"],
            "date_range": {"start": "2018-05-01", "end": "2018-07-01"},
        }}))
        graph = AskGraph(model, self.snapshot.directory, intent_model=FixedResponseModel(_ANALYTICS_INTENT))
        with patch("olist_agent.ask_graph.load_current_snapshot", return_value=self.snapshot):
            answer = graph.invoke("查看 2018 年 5 月至 6 月各州支付金额趋势")

        self.assertIsInstance(answer, AskAnswer)
        self.assertEqual(answer.status, "ok")
        self.assertEqual(
            answer.chart,
            AskChart("line", "metric_time__month", ("payment_amount",), ("customer__customer_state",)),
        )
        self.assertTrue(answer.result.coverage.is_partial)
        self.assertIn("[2018-05-31, 2018-07-01)", answer.text)

    def test_ask_graph_skips_execution_for_unconfirmed_plans(self):
        for question, response, status, code in (
            ("订单量", "{", "invalid_model_response", "invalid_json"),
            ("销售额", '{"query":{"metrics":["销售额"]}}', "needs_clarification", "ambiguous_metric"),
            (
                "支付金额按品类", '{"query":{"metrics":["支付金额"],"group_by":["品类"]}}',
                "unsupported_query", "incompatible_dimension",
            ),
        ):
            with (
                self.subTest(question=question),
                patch("olist_agent.ask_graph.load_current_snapshot", return_value=self.snapshot),
                patch.object(DuckDBQueryExecutor, "execute") as execute,
            ):
                answer = AskGraph(
                    FixedResponseModel(response), self.snapshot.directory,
                    intent_model=FixedResponseModel(_ANALYTICS_INTENT),
                ).invoke(question)
                self.assertIsInstance(answer, QueryPlanFailure)
                self.assertEqual((answer.status, answer.code), (status, code))
                execute.assert_not_called()

                if status == "needs_clarification":
                    self.assertEqual(
                        {metric.name for metric in answer.candidates}, {"delivered_item_amount", "payment_amount"}
                    )
                if status == "unsupported_query":
                    self.assertIn(
                        "customer__customer_state", {dimension.name for dimension in answer.available_dimensions}
                    )

    def test_ask_graph_preserves_empty_and_execution_failure_statuses(self):
        model = FixedResponseModel(json.dumps({"query": {
            "metrics": ["payment_amount"],
            "date_range": {"start": "2020-01-01", "end": "2020-02-01"},
        }}))
        graph = AskGraph(model, self.snapshot.directory, intent_model=FixedResponseModel(_ANALYTICS_INTENT))
        with patch("olist_agent.ask_graph.load_current_snapshot", return_value=self.snapshot):
            empty = graph.invoke("2020 年 1 月支付金额")
            with patch.object(DuckDBQueryExecutor, "execute", side_effect=QueryExecutionError("simulated")):
                failed = graph.invoke("2020 年 1 月支付金额")

        self.assertIsInstance(empty, AskAnswer)
        self.assertEqual((empty.status, empty.result.rows), ("empty", ()))
        self.assertIn("没有符合查询条件的数据", empty.text)
        self.assertIsInstance(failed, AskFailure)
        self.assertEqual((failed.status, failed.code), ("query_failed", "query_execution_failed"))

    def test_ask_graph_followup_inherits_last_validated_scope(self):
        # 追问响应只提供变化字段，以验证程序会从会话状态补齐范围。
        model = Mock(spec=ModelAdapter)
        model.complete_json.side_effect = [
            json.dumps({"query": {
                "metrics": ["延迟率"],
                "group_by": ["州"],
                "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
                "filters": [{"dimension": "州", "operator": "in", "values": ["AL", "SP"]}],
                "order_by": [{"field": "延迟率", "direction": "desc"}],
                "limit": 1,
            }}),
            '{"query":{"group_by":["支付方式"]}}',
            '{"query":{"add_group_by":["月份"]}}',
            '{"query":{"date_range":null,"filters":[],"group_by":["州"]}}',
            '{"query":{"add_group_by":["月份"]}}',
        ]
        with (
            TemporaryDirectory(dir=self.snapshot.directory) as directory,
            patch("olist_agent.ask_graph.load_current_snapshot", return_value=self.snapshot),
        ):
            checkpoint_path = Path(directory) / "ask.sqlite"
            graph = AskGraph(
                model, self.snapshot.directory, checkpoint_db_path=checkpoint_path,
                intent_model=FixedResponseModel(_ANALYTICS_INTENT),
            )
            first = graph.invoke("2018 年上半年 AL 和 SP 各州的配送延迟率", thread_id="delivery")
            rejected = graph.invoke("改按支付方式展示", thread_id="delivery")
            monthly = graph.invoke("再按月展示各州", thread_id="delivery")
            expanded = graph.invoke("改回只按州，取消日期和州筛选", thread_id="delivery")
            isolated = graph.invoke("再按月展示各州", thread_id="new-thread")

            self.assertIsInstance(first, AskAnswer)
            self.assertEqual((rejected.status, rejected.code), ("unsupported_query", "incompatible_dimension"))
            self.assertIsInstance(monthly, AskAnswer)
            self.assertEqual(monthly.status, "ok")
            self.assertEqual(monthly.result.query.metrics, first.result.query.metrics)
            self.assertEqual(monthly.result.query.group_by, ("customer__customer_state", "metric_time__month"))
            self.assertEqual(monthly.result.query.date_range, first.result.query.date_range)
            self.assertEqual(monthly.result.query.filters, first.result.query.filters)
            self.assertEqual(monthly.result.query.order_by, ())
            self.assertEqual(monthly.result.query.limit, DEFAULT_QUERY_LIMIT)
            self.assertEqual({row["customer__customer_state"] for row in monthly.result.rows}, {"AL", "SP"})
            self.assertIsInstance(expanded, AskAnswer)
            self.assertEqual(expanded.result.query.group_by, ("customer__customer_state",))
            self.assertIsNone(expanded.result.query.date_range)
            self.assertEqual(expanded.result.query.filters, ())
            self.assertEqual(isolated.status, "invalid_model_response")

            followup_prompt = json.loads(model.complete_json.call_args_list[2].kwargs["prompt"])
            self.assertEqual(followup_prompt["previous_query"]["metrics"], ["delivery_delay_rate"])
            self.assertNotIn("previous_query", json.loads(model.complete_json.call_args.kwargs["prompt"]))
            with closing(sqlite3.connect(checkpoint_path)) as connection:
                channels = {row[0] for row in connection.execute("SELECT DISTINCT channel FROM writes")}
            self.assertTrue({"last_query", "question"} <= channels)
            self.assertTrue({"response", "execution", "candidates"}.isdisjoint(channels))

    def test_ask_graph_resumes_sales_clarification_with_original_snapshot(self):
        question = "2018 年 6 月 SP 州的销售额"
        model = FixedResponseModel(json.dumps({"query": {
            "metrics": ["销售额"],
            "date_range": {"start": "2018-06-01", "end": "2018-07-01"},
            "filters": [{"dimension": "州", "operator": "eq", "value": "SP"}],
            "order_by": [{"field": "销售额", "direction": "desc"}],
        }}))
        with TemporaryDirectory(dir=self.snapshot.directory) as directory:
            checkpoint_path = Path(directory) / "ask.sqlite"
            with patch("olist_agent.ask_graph.load_current_snapshot", return_value=self.snapshot):
                graph = AskGraph(
                    model, self.snapshot.directory, checkpoint_db_path=checkpoint_path,
                    intent_model=FixedResponseModel(_ANALYTICS_INTENT),
                )
                pending = graph.invoke(question, thread_id="sales")

            self.assertEqual(pending.status, "needs_clarification")
            self.assertEqual({metric.name for metric in pending.candidates}, {"payment_amount", "delivered_item_amount"})

            # 用新图和新连接读取同一数据库，恢复时只能打开暂停时的快照。
            restarted_model = Mock(spec=ModelAdapter)
            restarted = AskGraph(restarted_model, self.snapshot.directory, checkpoint_db_path=checkpoint_path)
            with (
                patch("olist_agent.ask_graph.load_snapshot", return_value=self.snapshot) as saved_snapshot,
                patch("olist_agent.ask_graph.load_current_snapshot") as current_snapshot,
            ):
                self.assertEqual(restarted.resume("unknown", "支付金额").status, "no_pending_clarification")
                self.assertEqual(restarted.resume("sales", "订单量").status, "invalid_choice")
                self.assertEqual(restarted.invoke("查看订单量", thread_id="sales"), pending)
                answer = restarted.resume("sales", "支付金额")
                self.assertEqual(restarted.resume("sales", "支付金额").status, "no_pending_clarification")
                current_snapshot.assert_not_called()
                saved_snapshot.assert_called_with(
                    self.snapshot.directory, self.snapshot.data_version, self.snapshot.semantic_version
                )

            restarted_model.complete_json.assert_not_called()
            self.assertIsInstance(answer, AskAnswer)
            self.assertEqual(answer.status, "ok")
            self.assertEqual(answer.result.query.metrics, ("payment_amount",))
            self.assertEqual(answer.result.query.order_by[0].field, "payment_amount")
            self.assertEqual(answer.result.parameters, {
                "date_start": date(2018, 6, 1), "date_end": date(2018, 7, 1), "filter_1": "SP",
            })
            # 支付金额也包含付款方式缺失的 12.00 BRL 记录。
            self.assertEqual(answer.result.rows, ({"payment_amount": Decimal("250.50")},))

    def test_http_client_can_query_list_metrics_check_health_and_resume(self):
        model = Mock(spec=ModelAdapter)
        model.complete_json.side_effect = [
            _ANALYTICS_INTENT,
            '{"query":{"metrics":["订单量"],"date_range":{"start":"2018-06-01","end":"2018-07-01"}}}',
            _ANALYTICS_INTENT,
            '{"query":{"metrics":["销售额"],"date_range":{"start":"2018-06-01","end":"2018-07-01"}}}',
        ]
        with (
            TemporaryDirectory(dir=self.snapshot.directory) as directory,
            patch("olist_agent.api.load_current_snapshot", return_value=self.snapshot),
            patch("olist_agent.ask_graph.load_current_snapshot", return_value=self.snapshot),
            patch("olist_agent.ask_graph.load_snapshot", return_value=self.snapshot),
        ):
            config = self.api_config(Path(directory))
            with TestClient(create_app(config, model=model)) as client:
                health = client.get("/health")
                self.assertEqual(health.status_code, 200)
                self.assertEqual(health.json(), {
                    "status": "ok", "service": "olist-agent",
                    "data_version": self.snapshot.data_version, "semantic_version": self.snapshot.semantic_version,
                })
                metrics = client.get("/metrics")
                self.assertEqual(metrics.status_code, 200)
                self.assertEqual(metrics.json()["status"], "ok")
                self.assertEqual(metrics.json()["semantic_version"], self.snapshot.semantic_version)
                self.assertEqual(len(metrics.json()["metrics"]), 11)
                payment = next(metric for metric in metrics.json()["metrics"] if metric["name"] == "payment_amount")
                self.assertEqual(payment["unit"], "BRL")
                self.assertIn("customer__customer_state", {dimension["name"] for dimension in payment["dimensions"]})
                model.complete_json.assert_not_called()
                with patch("olist_agent.api.connect_read_only_snapshot", side_effect=duckdb.IOException("unreadable")):
                    unhealthy = client.get("/health")
                    self.assertEqual((unhealthy.status_code, unhealthy.json()["status"]), (
                        503, "snapshot_unavailable",
                    ))
                    self.assertEqual(unhealthy.json()["code"], "snapshot_database_unreadable")

                answer = client.post("/chat", json={"question": "2018 年 6 月订单量", "thread_id": "order-session"})
                self.assertEqual(answer.status_code, 200)
                self.assertEqual((answer.json()["thread_id"], answer.json()["status"]), ("order-session", "ok"))
                self.assertTrue(answer.json()["result"]["rows"])
                self.assertIn("SELECT", answer.json()["result"]["sql"])

                pending = client.post("/chat", json={"question": "2018 年 6 月销售额"})
                self.assertEqual(pending.status_code, 200)
                pending = pending.json()
                self.assertEqual(pending["status"], "needs_clarification")
                self.assertEqual(
                    {item["name"] for item in pending["candidates"]}, {"delivered_item_amount", "payment_amount"}
                )
                self.assertNotEqual(pending["thread_id"], "order-session")
                self.assertTrue(pending["thread_id"])
                resume_path = f"/chat/{pending['thread_id']}/resume"

                docs = client.get("/openapi.json").json()["paths"]
                self.assertTrue({"/chat", "/chat/{thread_id}/resume", "/metrics", "/health"} <= docs.keys())
                success_schema = docs["/chat"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
                self.assertEqual(success_schema["discriminator"]["propertyName"], "status")
                self.assertIn("chat_reply", success_schema["discriminator"]["mapping"])
                resume_response = docs["/chat/{thread_id}/resume"]["post"]["responses"]["200"]
                resume_schema = resume_response["content"]["application/json"]["schema"]
                self.assertNotIn("chat_reply", resume_schema["discriminator"]["mapping"])

            # 重建 HTTP 应用后仍可用同一个 SQLite 检查点恢复，恢复流程无需再次请求模型。
            restarted_model = Mock(spec=ModelAdapter)
            with TestClient(create_app(config, model=restarted_model)) as restarted:
                invalid = restarted.post(resume_path, json={"choice": "order_count"})
                self.assertEqual((invalid.status_code, invalid.json()["status"]), (400, "invalid_choice"))
                answer = restarted.post(resume_path, json={"choice": "payment_amount"})
                self.assertEqual((answer.status_code, answer.json()["status"]), (200, "ok"))
                self.assertEqual(answer.json()["thread_id"], pending["thread_id"])
                self.assertEqual(answer.json()["result"]["query"]["metrics"], ["payment_amount"])
                self.assertEqual(answer.json()["result"]["parameters"]["date_end"], "2018-07-01")
                self.assertEqual(answer.json()["result"]["rows"], [{"payment_amount": "314.75"}])
                finished = restarted.post(resume_path, json={"choice": "payment_amount"})
                self.assertEqual((finished.status_code, finished.json()["status"]), (409, "no_pending_clarification"))
            restarted_model.complete_json.assert_not_called()

    def test_http_client_distinguishes_query_failure_states(self):
        model = Mock(spec=ModelAdapter)
        model.complete_json.side_effect = [
            _ANALYTICS_INTENT,
            '{"query":{"metrics":["支付金额"],"group_by":["品类"]}}',
            _ANALYTICS_INTENT,
            ModelAdapterError("model_unavailable", "model_connection_failed", "模型暂时不可用。", retryable=True),
            _ANALYTICS_INTENT,
            "{",
            _ANALYTICS_INTENT,
            '{"query":{"metrics":["订单量"],"date_range":{"start":"2020-01-01","end":"2020-02-01"}}}',
            _ANALYTICS_INTENT,
            '{"query":{"metrics":["延迟率"],"group_by":["州"],"date_range":{"start":"2018-07-01","end":"2018-07-02"}}}',
            _ANALYTICS_INTENT,
            '{"query":{"metrics":["订单量"]}}',
            _ANALYTICS_INTENT,
            '{"query":{"metrics":["订单量"]}}',
        ]
        with (
            TemporaryDirectory(dir=self.snapshot.directory) as directory,
            patch("olist_agent.ask_graph.load_current_snapshot", return_value=self.snapshot),
            TestClient(create_app(self.api_config(Path(directory)), model=model)) as client,
        ):
            unsupported = client.post("/chat", json={"question": "按品类看支付金额"})
            self.assertEqual((unsupported.status_code, unsupported.json()["status"]), (200, "unsupported_query"))
            self.assertTrue(unsupported.json()["available_dimensions"])
            unavailable = client.post("/chat", json={"question": "订单量"})
            self.assertEqual((unavailable.status_code, unavailable.json()["status"]), (503, "model_unavailable"))
            self.assertTrue(unavailable.json()["retryable"])
            malformed = client.post("/chat", json={"question": "订单量"})
            self.assertEqual((malformed.status_code, malformed.json()["status"]), (502, "invalid_model_response"))
            empty = client.post("/chat", json={"question": "2020 年 1 月订单量"})
            self.assertEqual((empty.status_code, empty.json()["status"]), (200, "empty"))
            self.assertEqual(empty.json()["result"]["rows"], [])

            ratio = client.post("/chat", json={"question": "2018 年 7 月 1 日各州延迟率"})
            self.assertEqual((ratio.status_code, ratio.json()["status"]), (200, "ok"))
            self.assertEqual(ratio.json()["result"]["rows"], [{
                "customer__customer_state": "SP", "delivery_delay_rate": None,
                "late_order_count": 0, "eligible_delivery_order_count": 0,
            }])
            self.assertEqual(ratio.json()["result"]["undefined_ratios"][0]["reason"], "zero_denominator")

            with patch.object(DuckDBQueryExecutor, "execute", side_effect=QueryExecutionError("failed")):
                failed = client.post("/chat", json={"question": "订单量"})
            self.assertEqual((failed.status_code, failed.json()["status"]), (500, "query_failed"))
            self.assertEqual(failed.json()["code"], "query_execution_failed")

            # 用可复现的执行器结果验证超时 HTTP 状态与结果结构，避免依赖实际运行时长。
            result = DuckDBQueryExecutor(self.snapshot).execute({"metrics": ["order_count"]})
            timeout = replace(result, status="timeout", columns=(), rows=())
            with patch.object(DuckDBQueryExecutor, "execute", return_value=timeout):
                expired = client.post("/chat", json={"question": "订单量"})
            self.assertEqual((expired.status_code, expired.json()["status"]), (504, "timeout"))
            self.assertEqual(expired.json()["result"]["rows"], [])
            self.assertTrue(expired.json()["result"]["sql"])

    def test_streamlit_question_followup_clarification_and_query_evidence(self):
        model = Mock(spec=ModelAdapter)
        model.complete_json.side_effect = [
            _ANALYTICS_INTENT,
            '{"query":{"metrics":["延迟率"],"group_by":["州"],'
            '"date_range":{"start":"2018-05-31","end":"2018-07-02"}}}',
            '{"intent":"small_talk","reply":"不客气！"}',
            _ANALYTICS_INTENT,
            '{"query":{"add_group_by":["月份"]}}',
            _ANALYTICS_INTENT,
            '{"query":{"metrics":["销售额"],"group_by":[],"date_range":{"start":"2018-06-01","end":"2018-07-01"}}}',
        ]
        calls = []
        current_client = None

        def post(request, *, timeout):
            path = urlsplit(request.full_url).path
            body = json.loads(request.data)
            calls.append((path, body))
            response = current_client.post(path, json=body)
            return _streamlit_http_payload(request, response)

        with (
            TemporaryDirectory(dir=self.snapshot.directory) as directory,
            patch("olist_agent.ask_graph.load_current_snapshot", return_value=self.snapshot),
            patch("olist_agent.ask_graph.load_snapshot", return_value=self.snapshot),
            patch("urllib.request.OpenerDirector.open", side_effect=post),
        ):
            config = self.api_config(Path(directory))
            with TestClient(create_app(config, model=model)) as client:
                current_client = client
                page = AppTest.from_file(PROJECT_ROOT / "ui" / "app.py", default_timeout=20).run()
                page.chat_input[0].set_value("2018 年 5 月底至 7 月初各州的配送延迟率").run()
                self.assertFalse(page.exception)
                thread_id = calls[0][1]["thread_id"]
                table = page.dataframe[0].value
                self.assertTrue(
                    {"客户州", "配送延迟率", "延迟订单量（笔）", "有效配送订单量（笔）"} <= set(table.columns), table.columns,
                )
                self.assertEqual(table.loc[table["客户州"] == "AL", "配送延迟率"].item(), "100.00%")
                self.assertTrue(any("SELECT" in code.value for code in page.code))
                charts = page.get("vega_lite_chart")
                self.assertEqual(json.loads(charts[0].proto.spec)["mark"]["type"], "bar")

                page.chat_input[0].set_value("谢谢").run()
                self.assertFalse(page.exception)
                self.assertEqual(calls[1][1]["thread_id"], thread_id)
                self.assertTrue(any(item.value == "不客气！" for item in page.text))
                self.assertEqual(len(page.dataframe), 1)
                self.assertEqual(model.complete_json.call_count, 3)

                page.chat_input[0].set_value("谢谢，再按月展示各州").run()
                self.assertFalse(page.exception)
                self.assertEqual(calls[2][1]["thread_id"], thread_id)
                confirmed = page.session_state["ask_confirmed_query"]
                self.assertEqual(confirmed["date_range"], {"start": "2018-05-31", "end": "2018-07-02"})
                self.assertEqual(confirmed["group_by"], ["customer__customer_state", "metric_time__month"])
                line = json.loads(page.get("vega_lite_chart")[-1].proto.spec)
                self.assertEqual(line["mark"]["type"], "line")
                self.assertIn("color", line["encoding"])
                classification = json.loads(model.complete_json.call_args_list[3].kwargs["prompt"])
                self.assertEqual(classification["previous_query"], {
                    "metrics": ["delivery_delay_rate"], "group_by": ["customer__customer_state"],
                    "date_range": {"start": "2018-05-31", "end": "2018-07-02"},
                })

                page.chat_input[0].set_value("2018 年 6 月销售额").run()
                self.assertFalse(page.exception)
                self.assertTrue(page.chat_input[0].proto.disabled)
                for label in ("已送达商品金额", "支付金额"):
                    self.assertTrue(any(label in option for option in page.radio[0].options))

            restarted_model = Mock(spec=ModelAdapter)
            with TestClient(create_app(config, model=restarted_model)) as restarted:
                current_client = restarted
                page.radio[0].set_value("payment_amount").run()
                next(button for button in page.button if button.label == "确认口径").click().run()
                self.assertFalse(page.exception)
                self.assertEqual(calls[-1], (f"/chat/{thread_id}/resume", {"choice": "payment_amount"}))
                self.assertFalse(page.chat_input[0].proto.disabled)
                self.assertEqual(page.session_state["ask_confirmed_query"]["metrics"], ["payment_amount"])
                self.assertEqual(page.dataframe[-1].value["支付金额（BRL）"].item(), "314.75")
            restarted_model.complete_json.assert_not_called()

    def test_streamlit_report_imports_scope_tracks_progress_and_downloads_docx(self):
        ask_model = Mock(spec=ModelAdapter)
        ask_model.complete_json.side_effect = [
            _ANALYTICS_INTENT,
            json.dumps({"query": {
                "metrics": ["delivery_delay_rate"], "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
                "filters": [{"dimension": "customer__customer_state", "operator": "eq", "value": "AL"}],
            }}),
        ]
        started, continue_work = Event(), Event()
        submitted = []

        def transport(request, *, timeout):
            path = urlsplit(request.full_url).path
            response = client.request(request.get_method(), path, content=request.data, headers=dict(request.header_items()))
            if path == "/reports":
                self.assertEqual(response.status_code, 202)
                submitted.append((request.get_header("Idempotency-key"), response.json()))
                if len(submitted) == 1:
                    raise OSError("simulated lost receipt")
            return _streamlit_http_payload(request, response)

        def pause_after_claim(plan, snapshot):
            started.set()
            if not continue_work.wait(15):
                raise TimeoutError("test did not release the worker")
            return _evidence(plan, snapshot)

        with (
            TemporaryDirectory(dir=self.snapshot.directory) as directory,
            patch("olist_agent.ask_graph.load_current_snapshot", return_value=self.snapshot),
            patch("olist_agent.report_jobs.load_current_snapshot", return_value=self.snapshot),
            patch("olist_agent.report_graph.load_snapshot", return_value=self.snapshot),
            patch("olist_agent.report_graph.collect_report_evidence", side_effect=pause_after_claim),
            patch("urllib.request.OpenerDirector.open", side_effect=transport),
        ):
            config = self.api_config(Path(directory))
            with TestClient(create_app(config, model=ask_model)) as client:
                page = AppTest.from_file(PROJECT_ROOT / "ui" / "app.py", default_timeout=20).run()
                page.chat_input[0].set_value("2018 年上半年 AL 州配送延迟率").run()
                next(button for button in page.button if button.label == "用此范围创建报告").click().run()
                self.assertFalse(page.exception)
                self.assertEqual(page.title[0].value, "经营报告")
                self.assertEqual(page.text_input(key="report_start").value, "2018-01-01")
                self.assertEqual(page.text_input(key="report_end").value, "2018-07-01")
                self.assertEqual(page.multiselect(key="report_states").value, ["AL"])
                self.assertIn("Olist 经营概览 · v1.0.0", page.selectbox(key="report_template").options)
                page.selectbox(key="report_template").set_value("business_overview").run()

                for _ in range(2):
                    next(button for button in page.button if button.label == "提交报告任务").click().run()
                    self.assertFalse(page.exception)
                self.assertEqual(len(submitted), 2)
                self.assertIsNotNone(submitted[0][0])
                self.assertEqual(submitted[0], submitted[1])
                receipt = submitted[-1][1]
                report_id = receipt["report_id"]
                self.assertTrue(any("排队中" in item.value for item in page.markdown))

                store = ReportJobStore(config.jobs_db_path, config.snapshot_dir)
                job = store.get(report_id)
                self.assertEqual(job.request.customer_states, ("AL",))
                self.assertEqual(job.request.date_range.start, date(2018, 1, 1))
                self.assertEqual(job.request.template_id, "business_overview")
                model = Mock(spec=ModelAdapter)
                model.complete_json.side_effect = _select_claims
                worker = ReportWorker(store, ReportGraph(model, config.snapshot_dir), config.report_output_dir)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    work = pool.submit(worker.run_once)
                    try:
                        self.assertTrue(started.wait(10))
                        next(button for button in page.button if button.label == "刷新进度").click().run()
                        self.assertFalse(page.exception)
                        self.assertTrue(any("执行查询" in item.value for item in page.caption))
                    finally:
                        continue_work.set()
                    completed = work.result(timeout=15)

                self.assertEqual(completed.status, "succeeded", completed)
                next(button for button in page.button if button.label == "刷新进度").click().run()
                self.assertFalse(page.exception)
                self.assertIn("**报告已完成**", [item.value for item in page.markdown])
                self.assertEqual(page.get("download_button")[0].proto.label, "下载 DOCX")
                downloaded = client.get(receipt["status_url"] + "/download")
                self.assertEqual(downloaded.status_code, 200)
                self.assertEqual(page.session_state["report_download"], (report_id, downloaded.content))
                self.assertEqual(downloaded.content, completed.artifact_path.read_bytes())
                self.assertEqual(len(Document(BytesIO(downloaded.content)).inline_shapes), 3)

    def test_streamlit_report_imports_product_filters_and_keeps_form_edits_on_navigation(self):
        page = AppTest.from_file(PROJECT_ROOT / "ui" / "app.py", default_timeout=20).run()
        page.session_state["ask_confirmed_query"] = {
            "metrics": ["delivered_item_amount"], "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
            "filters": [
                {"dimension": "customer__customer_state", "operator": "in", "values": ["AL", "SP"]},
                {"dimension": "customer__customer_state", "operator": "eq", "value": "AL"},
                {"dimension": "product__product_category_name", "operator": "in", "values": ["beleza_saude", "alimentos"]},
                {"dimension": "seller__seller_state", "operator": "eq", "value": "SP"},
            ],
        }
        page.radio(key="olist_page").set_value("经营报告").run()
        self.assertFalse(page.exception)
        self.assertEqual(page.multiselect(key="report_states").value, ["AL"])
        self.assertEqual(page.multiselect(key="report_categories").value, ["alimentos", "beleza_saude"])
        self.assertTrue(any("卖家州" in item.value for item in page.warning))
        page.multiselect(key="report_categories").set_value(["beleza_saude"]).run()
        page.text_input(key="report_start").set_value("2018-02-01").run()
        page.radio(key="olist_page").set_value("问数").run()
        page.radio(key="olist_page").set_value("经营报告").run()
        self.assertFalse(page.exception)
        self.assertEqual(page.text_input(key="report_start").value, "2018-02-01")
        self.assertEqual(page.multiselect(key="report_categories").value, ["beleza_saude"])

    def test_http_client_distinguishes_missing_snapshot_and_malformed_request(self):
        model = Mock(spec=ModelAdapter)
        with TemporaryDirectory(dir=self.snapshot.directory) as directory:
            config = replace(self.api_config(Path(directory)), snapshot_dir=Path(directory) / "missing")
            with TestClient(create_app(config, model=model)) as client:
                for path in ("/metrics", "/health"):
                    with self.subTest(path=path):
                        unavailable = client.get(path)
                        self.assertEqual(unavailable.status_code, 503)
                        self.assertEqual(unavailable.json()["status"], "snapshot_unavailable")
                        self.assertEqual(unavailable.json()["code"], "snapshot_load_failed")
                invalid = client.post("/chat", json={"question": " "})
                self.assertEqual(invalid.status_code, 422)
                self.assertEqual(invalid.json()["detail"][0]["loc"], ["body", "question"])
        model.complete_json.assert_not_called()

    def api_config(self, directory: Path) -> RuntimeConfig:
        return RuntimeConfig(
            model_endpoint="https://mock.invalid", model_name="test", model_api_key="test",
            snapshot_dir=self.snapshot.directory, checkpoint_db_path=directory / "ask.sqlite",
            jobs_db_path=directory / "jobs.sqlite", report_output_dir=directory / "reports",
        )

    def test_catalog_uses_published_formulas_and_dimensions(self):
        self.assertEqual(len(self.catalog.metrics), 11)
        payment = self.catalog.resolve_metric("支付金额")
        self.assertEqual(payment.formula, "sum(payment_value)")
        self.assertIn("下单日", payment.description)
        self.assertEqual(payment.time_fields, ("order_purchase_date",))
        self.assertEqual(payment.unit, "BRL")
        self.assertEqual(payment.fixed_filters, ())
        delivered = self.catalog.resolve_metric("商品金额")
        self.assertIn("= 'delivered'", delivered.fixed_filters[0])
        self.assertIn("product__product_category_name", {dimension.name for dimension in delivered.dimensions})
        delay_rate = self.catalog.resolve_metric("延迟率")
        self.assertEqual(delay_rate.formula, "late_order_count / eligible_delivery_order_count")

    def test_sales_is_ambiguous_with_both_metric_definitions(self):
        with self.assertRaises(QueryValidationError) as raised:
            validate_query(self.catalog, {"metrics": ["销售额"]})
        self.assertEqual(raised.exception.code, "ambiguous_metric")
        self.assertEqual(raised.exception.field, "metrics")
        self.assertEqual(
            {metric.name for metric in raised.exception.candidates}, {"delivered_item_amount", "payment_amount"}
        )

    def test_payment_by_category_returns_compatible_dimensions(self):
        for fields in (
            {"group_by": ["品类"]},
            {"filters": [{"dimension": "品类", "operator": "eq", "value": "beleza_saude"}]},
        ):
            with self.subTest(fields=fields):
                with self.assertRaises(QueryValidationError) as raised:
                    validate_query(self.catalog, {"metrics": ["支付金额"], **fields})
                self.assertEqual(raised.exception.code, "incompatible_dimension")
                self.assertIn("分摊", str(raised.exception))
                available = {dimension.name for dimension in raised.exception.available_dimensions}
                self.assertNotIn("product__product_category_name", available)
                self.assertTrue({
                    "customer__customer_state", "metric_time__month",
                    "payment__payment_type", "payment__payment_installments",
                }.issubset(available))

    def test_combined_metrics_use_the_intersection_of_dimensions(self):
        query = validate_query(self.catalog, {
            "metrics": ["商品金额", "支付金额"],
            "group_by": ["州", "月份"],
            "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
            "filters": [{"dimension": "州", "operator": "in", "values": ["AL", "SP"]}],
            "order_by": [{"field": "支付金额", "direction": "desc"}],
            "limit": 10,
        })
        self.assertEqual(query.metrics, ("delivered_item_amount", "payment_amount"))
        self.assertEqual(query.group_by, ("customer__customer_state", "metric_time__month"))
        self.assertEqual((query.date_range.start, query.date_range.end), (date(2018, 1, 1), date(2018, 7, 1)))
        self.assertEqual(query.filters, (MembershipFilter(
            dimension="customer__customer_state", operator="in", values=("AL", "SP")
        ),))
        self.assertEqual(query.order_by[0].field, "payment_amount")
        with self.assertRaises(QueryValidationError) as raised:
            validate_query(self.catalog, {"metrics": query.metrics, "group_by": ["支付方式"]})
        self.assertEqual(raised.exception.code, "incompatible_dimension")
        self.assertNotIn("payment__payment_type", {d.name for d in raised.exception.available_dimensions})

    def test_filter_values_are_typed_by_dimension(self):
        query = validate_query(self.catalog, {
            "metrics": ["支付金额"],
            "filters": [{"dimension": "分期数", "operator": "gte", "value": 2}],
        })
        self.assertEqual(query.filters, (ComparisonFilter(
            dimension="payment__payment_installments", operator="gte", value=2
        ),))
        for filters, code in (
            ([{"dimension": "分期数", "operator": "eq", "value": "2"}], "invalid_filter_value"),
            ([{"dimension": "分期数", "operator": "eq", "value": -1}], "invalid_filter_value"),
            ([{"dimension": "分期数", "operator": "eq", "value": True}], "invalid_request"),
            ([{"dimension": "州", "operator": "in", "values": []}], "invalid_request"),
            ([{"dimension": "州", "operator": "eq", "value": " "}], "invalid_filter_value"),
            ([{"dimension": "州", "operator": "gte", "value": "SP"}], "invalid_filter_operator"),
            ([{"dimension": "下单日", "operator": "eq", "value": "2018/01/01"}], "invalid_filter_value"),
        ):
            with self.subTest(filters=filters):
                with self.assertRaises(QueryValidationError) as raised:
                    validate_query(self.catalog, {"metrics": ["支付金额"], "filters": filters})
                self.assertEqual(raised.exception.code, code)

    def test_invalid_request_fields_are_rejected(self):
        for fields, code in (
            ({"metrics": ["没有这个指标"]}, "unknown_metric"),
            ({"metrics": ["支付金额", "payment_amount"]}, "duplicate_field"),
            ({"group_by": ["州", "客户州"]}, "duplicate_field"),
            ({"date_range": {"start": "2018-01-01", "end": "2018-01-01"}}, "invalid_request"),
            ({"date_range": {"start": 20180101, "end": "2018-01-02"}}, "invalid_request"),
            ({"order_by": [{"field": "订单量"}]}, "invalid_sort"),
            ({"order_by": [{"field": "州"}]}, "invalid_sort"),
            ({"order_by": [{"field": "不存在"}]}, "invalid_sort"),
            ({"limit": True}, "invalid_request"),
            ({"limit": 0}, "invalid_request"),
            ({"limit": MAX_QUERY_LIMIT + 1}, "invalid_request"),
            ({"where": "customer_state = 'SP'"}, "invalid_request"),
        ):
            with self.subTest(fields=fields):
                with self.assertRaises(QueryValidationError) as raised:
                    validate_query(self.catalog, {"metrics": ["支付金额"], **fields})
                self.assertEqual(raised.exception.code, code)

    def test_compile_with_half_open_range_and_typed_filters(self):
        compiled = MetricFlowCompiler(self.snapshot).compile({
            "metrics": ["支付金额"],
            "group_by": ["客户州"],
            "date_range": {"start": "2018-06-01", "end": "2018-07-01"},
            "filters": [
                {"dimension": "客户州", "operator": "in", "values": ["SP", "AL"]},
                {"dimension": "分期数", "operator": "gte", "value": 2},
                {"dimension": "支付方式", "operator": "eq", "value": "credit_card"},
            ],
            "order_by": [{"field": "支付金额", "direction": "desc"}],
            "limit": 2,
        })
        self.assertEqual(compiled.snapshot, self.snapshot)
        self.assertEqual(compiled.query.metrics, ("payment_amount",))
        self.assertEqual(compiled.parameters, {
            "date_start": date(2018, 6, 1), "date_end": date(2018, 7, 1),
            "filter_1_1": "SP", "filter_1_2": "AL", "filter_2": 2, "filter_3": "credit_card",
        })
        self.assertIn("metric_time__day >= $date_start", compiled.sql)
        self.assertIn("metric_time__day < $date_end", compiled.sql)
        self.assertIn("ORDER BY payment_amount DESC", compiled.sql)
        self.assertIn("LIMIT 2", compiled.sql)
        self.assertNotIn("'credit_card'", compiled.sql)
        with duckdb.connect(str(compiled.snapshot.database_path), read_only=True) as connection:
            rows = connection.execute(compiled.sql, compiled.parameters).fetchall()
        self.assertEqual(rows, [("AL", Decimal("44.25")), ("SP", Decimal("30.00"))])

    def test_compile_with_quoted_text_date_and_null_filters(self):
        compiler = MetricFlowCompiler(self.snapshot)
        text = "O'Brien {{example}};"
        for filters, expected in (
            ([
                {"dimension": "支付方式", "operator": "in", "values": [text]},
                {"dimension": "下单日", "operator": "eq", "value": "2018-06-15"},
            ], Decimal("8.50")),
            ([
                {"dimension": "支付方式", "operator": "is_null"},
                {"dimension": "客户州", "operator": "not_in", "values": ["RJ"]},
            ], Decimal("12.00")),
        ):
            with self.subTest(filters=filters):
                compiled = compiler.compile({"metrics": ["支付金额"], "filters": filters})
                self.assertNotIn(text, compiled.sql)
                with duckdb.connect(str(self.snapshot.database_path), read_only=True) as connection:
                    self.assertEqual(connection.execute(compiled.sql, compiled.parameters).fetchone(), (expected,))

    def test_compile_order_identifier_for_filter_group_and_sort(self):
        compiled = MetricFlowCompiler(self.snapshot).compile({
            "metrics": ["订单量"],
            "group_by": ["订单编号"],
            "filters": [{"dimension": "订单编号", "operator": "eq", "value": "first"}],
            "order_by": [{"field": "订单编号"}],
        })
        with duckdb.connect(str(self.snapshot.database_path), read_only=True) as connection:
            result = connection.execute(compiled.sql, compiled.parameters)
            self.assertEqual(tuple(column[0] for column in result.description), ("order", "order_count"))
            self.assertEqual(result.fetchall(), [("first", 1)])

    def test_compiler_rejects_invalid_requests_and_non_select_output(self):
        compiler = MetricFlowCompiler(self.snapshot)
        with patch.object(compiler._engine, "explain") as explain:
            with self.assertRaises(QueryValidationError):
                compiler.compile({"metrics": ["支付金额"], "date_range": {"start": "2018-07-01", "end": "2018-06-01"}})
            explain.assert_not_called()
        for sql in ("CREATE TABLE example (value int)", "SELECT 1; SELECT 2"):
            statement = SqlStatement(sql, SqlBindParameterSet())
            with self.subTest(sql=sql), patch.object(
                compiler._engine, "explain", return_value=SimpleNamespace(sql_statement=statement)
            ), self.assertRaises(MetricFlowCompilationError):
                compiler.compile({"metrics": ["订单量"]})

    def test_executor_distinguishes_empty_zero_and_null_values(self):
        executor = DuckDBQueryExecutor(self.snapshot)
        for grouping in ([], ["客户州"]):
            with self.subTest(grouping=grouping):
                empty = executor.execute({
                    "metrics": ["买家数"], "group_by": grouping,
                    "filters": [{"dimension": "客户州", "operator": "eq", "value": "XX"}],
                })
                self.assertEqual(empty.status, "empty")
                self.assertEqual(empty.rows, ())
                self.assertIn("buyer_count", empty.columns)
        zero = executor.execute({
            "metrics": ["买家数"],
            "filters": [{"dimension": "订单编号", "operator": "eq", "value": "quoted"}],
        })
        self.assertEqual((zero.status, zero.rows), ("ok", ({"buyer_count": 0},)))
        self.assertEqual(zero.undefined_ratios, ())
        missing = executor.execute({
            "metrics": ["支付金额"],
            "filters": [{"dimension": "支付方式", "operator": "eq", "value": "missing_amount"}],
        })
        self.assertEqual((missing.status, missing.rows), ("ok", ({"payment_amount": None},)))
        self.assertEqual(missing.undefined_ratios, ())

    def test_executor_returns_ratio_inputs_and_snapshot_coverage(self):
        executor = DuckDBQueryExecutor(self.snapshot)
        result = executor.execute({
            "metrics": ["延迟率"],
            "date_range": {"start": "2018-07-01", "end": "2018-08-01"},
        })
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.rows, ({
            "delivery_delay_rate": None, "eligible_delivery_order_count": 0, "late_order_count": 0,
        },))
        self.assertEqual(result.undefined_ratios, (UndefinedRatio(0, "delivery_delay_rate"),))
        self.assertEqual(result.data_version, self.snapshot.data_version)
        self.assertEqual(result.semantic_version, self.snapshot.semantic_version)
        self.assertTrue(result.query_id)
        self.assertEqual(result.coverage.available.start, date(2018, 5, 31))
        self.assertEqual(result.coverage.available.end, date(2018, 7, 2))
        self.assertEqual(result.coverage.requested.end, date(2018, 8, 1))
        self.assertEqual(result.coverage.effective.start, date(2018, 7, 1))
        self.assertEqual(result.coverage.effective.end, date(2018, 7, 2))
        self.assertTrue(result.coverage.is_partial)
        self.assertEqual(result.metrics[0].formula, "late_order_count / eligible_delivery_order_count")
        self.assertIn("$date_end", result.sql)
        self.assertEqual(result.parameters["date_end"], date(2018, 8, 1))

        zero_rate = executor.execute({
            "metrics": ["延迟率"],
            "date_range": {"start": "2018-06-01", "end": "2018-06-02"},
        })
        self.assertEqual(zero_rate.rows[0]["delivery_delay_rate"], 0.0)
        self.assertEqual(zero_rate.rows[0]["eligible_delivery_order_count"], 1)
        self.assertEqual(zero_rate.undefined_ratios, ())
        self.assertFalse(zero_rate.coverage.is_partial)

    def test_executor_preserves_available_facts_in_combined_queries(self):
        result = DuckDBQueryExecutor(self.snapshot).execute({
            "metrics": ["订单量", "低分率"],
            "date_range": {"start": "2018-07-01", "end": "2018-07-02"},
        })
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.rows, ({"order_count": 1, "low_review_rate": None, "valid_review_count": None},))
        self.assertEqual(result.undefined_ratios, (UndefinedRatio(0, "low_review_rate"),))

    def test_executor_interrupts_a_slow_query_and_can_be_reused(self):
        executor = DuckDBQueryExecutor(self.snapshot, timeout_seconds=0.25)
        request = {"metrics": ["订单量"], "limit": 1}
        compiled = executor._compiler.compile(request)
        aliases = [f"orders_{index}" for index in range(11)]
        tables = " CROSS JOIN ".join(f"analytics.fct_orders AS {name}" for name in aliases)
        hash_inputs = ", ".join(f"{name}.order_id" for name in aliases)
        slow = replace(compiled, sql=f"SELECT MIN(hash({hash_inputs})) AS order_count FROM {tables} LIMIT 1",
                       sample_count_columns=())
        with patch.object(executor._compiler, "compile", return_value=slow):
            result = executor.execute(request)
        self.assertEqual(result.status, "timeout")
        self.assertEqual(result.rows, ())
        self.assertEqual(result.undefined_ratios, ())
        self.assertGreaterEqual(result.elapsed_seconds, 0.2)
        self.assertLess(result.elapsed_seconds, 5)
        self.assertEqual(executor.execute(request).status, "ok")

    def test_executor_rejects_sql_outside_its_read_and_row_budgets(self):
        executor = DuckDBQueryExecutor(self.snapshot)
        request = {"metrics": ["订单量"], "limit": 1}
        compiled = executor._compiler.compile(request)
        for sql in (
            "CREATE TABLE example (value int)",
            "SELECT 1 LIMIT 1; SELECT 2 LIMIT 1",
            "SELECT * FROM information_schema.tables LIMIT 1",
            "SELECT * FROM range(5) LIMIT 1",
            "SELECT * FROM analytics.fct_orders LIMIT 2",
        ):
            with self.subTest(sql=sql), patch.object(executor._compiler, "compile", return_value=replace(compiled, sql=sql)):
                with patch("olist_agent.query_executor.duckdb.connect") as connect:
                    with self.assertRaises(QueryExecutionError):
                        executor.execute(request)
                    connect.assert_not_called()
