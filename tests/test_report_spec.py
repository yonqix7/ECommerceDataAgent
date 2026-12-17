import unittest
from datetime import date

from pydantic import ValidationError

from olist_agent.report_evidence import plan_report_queries
from olist_agent.report_spec import ReportSpec, get_report_template
from olist_agent.semantic_query import DateRange, MembershipFilter


BASE_REQUEST = {
    "template_id": "business_overview",
    "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
}


class ReportSpecTests(unittest.TestCase):
    def test_business_overview_can_be_loaded_by_its_published_version(self):
        template = get_report_template("business_overview")

        self.assertEqual(template.template_version, "1.0.0")
        self.assertIs(get_report_template("business_overview", template_version="1.0.0"), template)
        self.assertEqual(tuple(section.section_id for section in template.sections), (
            "summary", "key_metrics", "monthly_trends", "regional_structure",
            "product_structure", "delivery_and_reviews", "methodology",
        ))
        with self.assertRaisesRegex(ValueError, "没有版本"):
            get_report_template("business_overview", template_version="2.0.0")

    def test_scope_for_every_section(self):
        spec = ReportSpec.model_validate({
            **BASE_REQUEST,
            "customer_states": [" al ", "SP"],
            "product_filters": {"categories": [" alimentos ", "beleza_saude"]},
            "comparison_range": {"start": "2017-07-01", "end": "2018-01-01"},
        })
        self.assertEqual(spec.date_range, DateRange(start=date(2018, 1, 1), end=date(2018, 7, 1)))
        self.assertEqual(spec.comparison_range, DateRange(start=date(2017, 7, 1), end=date(2018, 1, 1)))
        self.assertEqual(ReportSpec.model_validate_json(spec.model_dump_json()), spec)
        states = MembershipFilter(dimension="customer__customer_state", operator="in", values=("AL", "SP"))
        products = MembershipFilter(
            dimension="product__product_category_name", operator="in", values=("alimentos", "beleza_saude"),
        )
        expected = {
            "summary": (),
            "key_metrics": (states,),
            "monthly_trends": (states,),
            "regional_structure": (states,),
            "product_structure": (states, products),
            "delivery_and_reviews": (states,),
            "methodology": (),
        }

        for section in get_report_template(spec.template_id).sections:
            with self.subTest(section=section.section_id):
                self.assertEqual(spec.filters_for(section), expected[section.section_id])

    def test_omitted_filters_and_comparison_are_optional(self):
        spec = ReportSpec.model_validate(BASE_REQUEST)
        self.assertIsNone(spec.comparison_range)
        for section in get_report_template(spec.template_id).sections:
            with self.subTest(section=section.section_id):
                self.assertEqual(spec.filters_for(section), ())

    def test_report_plan_assigns_stable_ids_to_both_periods(self):
        spec = ReportSpec.model_validate({
            **BASE_REQUEST,
            "customer_states": ["AL"],
            "product_filters": {"categories": ["alimentos"]},
        })
        main_plan = plan_report_queries(spec)
        comparison_date = DateRange(start=date(2017, 7, 1), end=date(2018, 1, 1))
        comparison_spec = spec.model_copy(update={"comparison_range": comparison_date})
        full_plan = plan_report_queries(comparison_spec, template_version="1.0.0")

        sections = ("key_metrics", "monthly_trends", "regional_structure", "product_structure", "delivery_and_reviews")
        self.assertEqual(main_plan.template, full_plan.template)
        self.assertEqual(tuple(item.section_id for item in full_plan.queries), sections * 2)
        self.assertEqual(tuple(item.evidence_id for item in full_plan.queries), tuple(f"E{i:03d}" for i in range(1, 11)))
        self.assertEqual(main_plan.queries, full_plan.queries[:5])
        for current, comparison in zip(main_plan.queries, full_plan.queries[5:], strict=True):
            with self.subTest(section=current.section_id):
                self.assertEqual(current.period, "analysis")
                self.assertEqual(current.query.date_range, spec.date_range)
                self.assertEqual(comparison.period, "comparison")
                self.assertEqual(comparison.query, current.query.model_copy(update={"date_range": comparison_date}))
                dimensions = ["customer__customer_state"]
                if current.section_id == "product_structure":
                    dimensions.append("product__product_category_name")
                self.assertEqual([item.dimension for item in current.query.filters], dimensions)

    def test_rejects_invalid_values_and_filters_in_the_wrong_scope(self):
        cases = (
            ({"template_id": "unknown"}, ("template_id",)),
            ({"date_range": {"start": "2018-07-01", "end": "2018-07-01"}}, ("date_range",)),
            ({"date_range": {"start": "20180101", "end": "2018-07-01"}}, ("date_range", "start")),
            ({"comparison_range": {"start": "2017-07-01", "end": "2017-01-01"}}, ("comparison_range",)),
            ({"customer_states": ["ZZ"]}, ("customer_states", 0)),
            ({"customer_states": ["alimentos"]}, ("customer_states", 0)),
            ({"customer_states": "AL"}, ("customer_states",)),
            ({"categories": ["alimentos"]}, ("categories",)),
            ({"product_filters": {"customer_states": ["AL"]}}, ("product_filters", "customer_states")),
            ({"product_filters": {"categories": ["  "]}}, ("product_filters", "categories", 0)),
            ({"product_filters": {"categories": [12]}}, ("product_filters", "categories", 0)),
            ({"product_filters": {"categories": ["a\x00b"]}}, ("product_filters", "categories", 0)),
        )
        for changes, field in cases:
            with self.subTest(changes=changes):
                with self.assertRaises(ValidationError) as caught:
                    ReportSpec.model_validate({**BASE_REQUEST, **changes})
                self.assertEqual(caught.exception.errors()[0]["loc"], field)
