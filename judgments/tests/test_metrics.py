from datetime import date
from io import BytesIO
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, call, patch
from urllib.parse import parse_qs, urlparse

from caselawclient.metrics import MetricStatistics
from caselawclient.search_parameters import SearchParameters
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, SimpleTestCase
from openpyxl import load_workbook

from judgments.utils.metrics_xlsx import build_metrics_workbook
from judgments.views.metrics import (
    JOURNEY_TIME_BANDS,
    CourtDefinition,
    CourtMetricsView,
    JourneyMetricsView,
    MetricFilters,
    MetricsView,
    MetricsXlsxView,
)

if TYPE_CHECKING:
    from django.template.response import TemplateResponse


def metric_statistics(**overrides: Any) -> MetricStatistics:
    values: dict[str, Any] = {
        "count": 2,
        "sum": 180000,
        "mean": 90000,
        "median": 90000,
        "under_one_hour_count": 1,
        "within_half_day_count": 0,
        "same_day_count": 0,
        "next_day_count": 0,
        "within_24_hours_count": 1,
        "over_24_hours_count": 1,
        "over_24_hours_mean": 176400,
        "over_24_hours_median": 176400,
        "over_24_hours_minimum": 172800,
        "over_24_hours_maximum": 180000,
        "over_24_hours_standard_deviation": 3600,
        "minimum": 3600,
        "maximum": 180000,
        "standard_deviation": 7200,
    }
    values.update(overrides)
    if "journey_time_bands" not in values:

        def band_statistics(count: int | None, **statistics: Any) -> dict[str, Any]:
            keys = ("mean", "median", "minimum", "maximum", "standard_deviation")
            return {
                "count": count,
                **{key: statistics.get(key) if count else None for key in keys},
            }

        values["journey_time_bands"] = {
            "under_one_hour": band_statistics(
                values["under_one_hour_count"],
                mean=1800,
                median=1800,
                minimum=1800,
                maximum=1800,
                standard_deviation=0,
            ),
            "within_half_day": band_statistics(values["within_half_day_count"]),
            "same_day": band_statistics(values["same_day_count"]),
            "next_day": band_statistics(values["next_day_count"]),
            "over_24_hours": band_statistics(
                values["over_24_hours_count"],
                mean=values["over_24_hours_mean"],
                median=values["over_24_hours_median"],
                minimum=values["over_24_hours_minimum"],
                maximum=values["over_24_hours_maximum"],
                standard_deviation=values["over_24_hours_standard_deviation"],
            ),
            "within_24_hours": band_statistics(
                values["within_24_hours_count"],
                mean=3600,
                median=3600,
                minimum=3600,
                maximum=3600,
                standard_deviation=0,
            ),
        }
    return cast("MetricStatistics", values)


class MetricsViewTestCase(SimpleTestCase):
    court_choices = [("example-court", "Example Court")]
    tribunal_choices = [("example-tribunal", "Example Tribunal")]

    def build_view(self, view_class, path: str, query: dict | None = None):
        request = RequestFactory().get(path, query or {})
        view = view_class()
        view.setup(request)
        return view

    def choice_patches(self, view_class):
        return (
            patch.object(view_class, "_get_court_choices", return_value=self.court_choices),
            patch.object(view_class, "_get_tribunal_choices", return_value=self.tribunal_choices),
        )


class TestMetricsTemplates(MetricsViewTestCase):
    def test_metrics_pages_render(self):
        for view_class, path, expected_text in (
            (MetricsView, "/metrics", "Publications over time"),
            (JourneyMetricsView, "/metrics/journeys", "Journey metrics"),
            (CourtMetricsView, "/metrics/courts", "Select one or more courts or tribunals"),
        ):
            request = RequestFactory().get(
                path,
                {"start_date": "2026-09-30", "end_date": "2026-09-01", "bucketing": "monthly"},
            )
            request.user = AnonymousUser()
            court_patch, tribunal_patch = self.choice_patches(view_class)

            with self.subTest(path=path), court_patch, tribunal_patch:
                response = cast("TemplateResponse", view_class.as_view()(request))
                response.render()

            assert expected_text in response.content.decode()

    @patch("judgments.views.metrics.api_client.get_metrics")
    @patch("judgments.views.metrics.api_client.get_publication_counts")
    def test_journey_time_band_headings_render(self, mock_get_publication_counts, mock_get_metrics):
        mock_get_publication_counts.return_value = {"2026-09": 2}
        mock_get_metrics.return_value = {"2026-09": metric_statistics()}

        for view_class, path, courts in (
            (JourneyMetricsView, "/metrics/journeys", []),
            (CourtMetricsView, "/metrics/courts", ["example-court"]),
        ):
            request = RequestFactory().get(
                path,
                {
                    "start_date": "2026-09-01",
                    "end_date": "2026-09-30",
                    "bucketing": "monthly",
                    "courts": courts,
                },
            )
            request.user = AnonymousUser()
            court_patch, tribunal_patch = self.choice_patches(view_class)

            with self.subTest(path=path), court_patch, tribunal_patch:
                response = cast("TemplateResponse", view_class.as_view()(request))
                response.render()
                content = response.content.decode()

            assert all(band["label"] in content for band in JOURNEY_TIME_BANDS)
            if view_class is JourneyMetricsView:
                assert all(
                    f"First publication journeys {band['table_label']}" in content for band in JOURNEY_TIME_BANDS
                )


class TestMetricsOverview(MetricsViewTestCase):
    @patch("judgments.views.metrics.api_client.get_metrics")
    @patch("judgments.views.metrics.api_client.get_publication_counts")
    def test_get_context_data_uses_publication_counts_and_whole_period_metrics(
        self,
        mock_get_publication_counts,
        mock_get_metrics,
    ):
        def publication_counts(**kwargs):
            parameters = kwargs["search_parameters"]
            if parameters.collections == ["press-summary"]:
                return {"2026-08": 1, "2026-09": 2, "total": 3}
            if parameters.court is None:
                return {"2026-08": 7, "2026-09": 10, "total": 17}
            if parameters.court == "example-court":
                return {"2026-08": 4, "2026-09": 6, "total": 10}
            if parameters.court == "hidden-court":
                return {"2026-08": 1, "2026-09": 2, "total": 3}
            if parameters.court == "example-tribunal":
                return {"2026-08": 2, "2026-09": 2, "total": 4}
            return {"2026-08": 0, "2026-09": 0, "total": 0}

        mock_get_publication_counts.side_effect = publication_counts
        mock_get_metrics.return_value = {
            "2026-08": metric_statistics(),
            "2026-09": metric_statistics(count=1, sum=3600, mean=3600, median=3600),
            "total": metric_statistics(count=3, sum=183600, mean=61200, median=3600),
        }
        view = self.build_view(
            MetricsView,
            "/metrics",
            {"start_date": "2026-08-01", "end_date": "2026-09-30", "bucketing": "monthly"},
        )
        court_patch = patch.object(
            MetricsView,
            "_get_court_choices",
            return_value=[*self.court_choices, ("empty-court", "Empty Court")],
        )
        tribunal_patch = patch.object(
            MetricsView,
            "_get_tribunal_choices",
            return_value=[*self.tribunal_choices, ("empty-tribunal", "Empty Tribunal")],
        )
        all_definitions_patch = patch.object(
            MetricsView,
            "_get_all_court_definitions",
            return_value=[
                {"canonical_param": "example-court", "name": "Example Court", "type": "Court"},
                {"canonical_param": "hidden-court", "name": "Hidden Court", "type": "Court"},
                {"canonical_param": "empty-court", "name": "Empty Court", "type": "Court"},
                {"canonical_param": "example-tribunal", "name": "Example Tribunal", "type": "Tribunal"},
                {"canonical_param": "empty-tribunal", "name": "Empty Tribunal", "type": "Tribunal"},
            ],
        )

        with court_patch, tribunal_patch, all_definitions_patch:
            context = view.get_context_data()

        assert context["summary_metrics"] == [
            {"label": "Court documents", "value": 13},
            {"label": "Courts", "value": 2},
            {"label": "Tribunal documents", "value": 4},
            {"label": "Tribunals", "value": 1},
            {"label": "Press summaries", "value": 3},
            {"label": "Total documents", "value": 20},
        ]
        assert context["publication_counts"]["rows"][0] == {
            "period": "August 2026",
            "period_raw": "2026-08",
            "court_documents": 5,
            "tribunal_documents": 2,
            "press_summaries": 1,
            "total_documents": 8,
        }
        assert context["publication_counts"]["total_row"]["total_documents"] == 20
        assert "hidden-court" not in [option["value"] for option in context["court_options"]]
        assert context["first_publication_metrics"]["total_row"]["period"] == "Total"
        assert mock_get_publication_counts.call_count == 7
        assert (
            call(
                bucketing="monthly",
                start_date=date(2026, 8, 1),
                end_date=date(2026, 10, 1),
                search_parameters=SearchParameters(court=None, collections=["judgment"]),
                include_total=True,
            )
            in mock_get_publication_counts.call_args_list
        )
        mock_get_metrics.assert_called_once_with(
            metric="tdr_to_first_publish",
            bucketing="monthly",
            start_date=date(2026, 8, 1),
            end_date=date(2026, 10, 1),
            search_parameters=SearchParameters(),
            include_total=True,
        )

    @patch("judgments.views.metrics.api_client.get_metrics")
    @patch("judgments.views.metrics.api_client.get_publication_counts")
    def test_equivalent_court_filters_are_counted_once(self, mock_get_publication_counts, mock_get_metrics):
        mock_get_publication_counts.return_value = {"2026-08": 5, "total": 5}
        mock_get_metrics.return_value = {"2026-08": metric_statistics(), "total": metric_statistics()}
        view = self.build_view(
            MetricsView,
            "/metrics",
            {"start_date": "2026-08-01", "end_date": "2026-08-31", "bucketing": "monthly"},
        )

        with (
            patch.object(
                MetricsView,
                "_get_court_choices",
                return_value=[("ewhc/kb", "King's Bench"), ("ewhc/qb", "Queen's Bench")],
            ),
            patch.object(MetricsView, "_get_tribunal_choices", return_value=[]),
            patch.object(
                MetricsView,
                "_get_all_court_definitions",
                return_value=[
                    {"canonical_param": "ewhc/kb", "name": "King's Bench", "type": "Court"},
                    {"canonical_param": "ewhc/qb", "name": "Queen's Bench", "type": "Court"},
                ],
            ),
        ):
            context = view.get_context_data()

        assert context["summary_metrics"][:2] == [
            {"label": "Court documents", "value": 5},
            {"label": "Courts", "value": 1},
        ]
        assert mock_get_publication_counts.call_count == 3

    @patch.object(MetricsView, "_default_date_range", return_value=(date(2026, 7, 7), date(2026, 10, 7)))
    def test_default_dates_are_rendered_for_initial_page_load(self, mock_default_date_range):
        form, filters = MetricsView()._get_metric_filters([])

        assert not form.is_bound
        assert 'value="2026-07-07"' in form["start_date"].as_widget()
        assert 'value="2026-10-07"' in form["end_date"].as_widget()
        assert filters is not None
        assert filters["start_date"] == date(2026, 7, 7)
        assert filters["end_date"] == date(2026, 10, 7)
        mock_default_date_range.assert_called_once_with()

    def test_navigation_and_selected_filter_links_preserve_filters(self):
        view = self.build_view(
            MetricsView,
            "/metrics",
            {
                "start_date": "2026-09-01",
                "end_date": "2026-09-30",
                "bucketing": "daily",
                "courts": ["example-court"],
            },
        )
        filters: MetricFilters = {
            "start_date": date(2026, 9, 1),
            "end_date": date(2026, 9, 30),
            "bucketing": "daily",
            "courts": ["example-court"],
        }

        navigation = view._get_navigation(filters)
        download_url = view._get_download_url(filters)
        selected = view._get_selected_court_filters(self.court_choices, filters)

        assert [item["active"] for item in navigation] == [True, False, False]
        assert parse_qs(urlparse(navigation[1]["url"]).query) == {
            "start_date": ["2026-09-01"],
            "end_date": ["2026-09-30"],
            "bucketing": ["daily"],
            "courts": ["example-court"],
        }
        assert parse_qs(urlparse(download_url).query) == {
            "start_date": ["2026-09-01"],
            "end_date": ["2026-09-30"],
            "bucketing": ["daily"],
            "courts": ["example-court"],
        }
        assert parse_qs(urlparse(selected[0]["remove_url"]).query) == {
            "start_date": ["2026-09-01"],
            "end_date": ["2026-09-30"],
            "bucketing": ["daily"],
        }


class TestJourneyMetrics(MetricsViewTestCase):
    @patch("judgments.views.metrics.api_client.get_metrics")
    def test_formats_totals_and_journey_time_statistics(self, mock_get_metrics):
        responses = {
            "tdr_to_first_publish": {
                "2026-08": metric_statistics(),
                "2026-09": metric_statistics(over_24_hours_count=0, over_24_hours_mean=None),
                "total": metric_statistics(count=4, sum=360000, mean=90000, median=90000),
            },
            "tdr_to_latest_publish": {
                "2026-08": metric_statistics(),
                "2026-09": metric_statistics(),
                "total": metric_statistics(count=4),
            },
            "submissions_before_first_publish": {
                "2026-08": metric_statistics(
                    sum=5,
                    mean=2.5,
                    median=2.5,
                    within_24_hours_count=None,
                    over_24_hours_count=None,
                ),
                "2026-09": metric_statistics(
                    sum=3,
                    mean=1.5,
                    median=1.5,
                    within_24_hours_count=None,
                    over_24_hours_count=None,
                ),
                "total": metric_statistics(
                    count=4,
                    sum=8,
                    mean=2,
                    median=2,
                    within_24_hours_count=None,
                    over_24_hours_count=None,
                ),
            },
        }
        mock_get_metrics.side_effect = lambda **kwargs: responses[kwargs["metric"]]
        view = self.build_view(
            JourneyMetricsView,
            "/metrics/journeys",
            {"start_date": "2026-08-01", "end_date": "2026-09-30", "bucketing": "monthly"},
        )
        court_patch, tribunal_patch = self.choice_patches(JourneyMetricsView)

        with court_patch, tribunal_patch:
            context = view.get_context_data()

        assert context["lifecycle_metrics"][0]["total_row"]["period"] == "Total"
        assert context["lifecycle_metrics"][0]["rows"][0]["journey_time_percentages"] == {
            "under_one_hour": {"display": "50.0%", "raw": 50.0, "numerator": 1, "denominator": 2},
            "within_half_day": {"display": "0.0%", "raw": 0.0, "numerator": 0, "denominator": 2},
            "same_day": {"display": "0.0%", "raw": 0.0, "numerator": 0, "denominator": 2},
            "next_day": {"display": "0.0%", "raw": 0.0, "numerator": 0, "denominator": 2},
            "over_24_hours": {"display": "50.0%", "raw": 50.0, "numerator": 1, "denominator": 2},
            "within_24_hours": {"display": "50.0%", "raw": 50.0, "numerator": 1, "denominator": 2},
        }
        assert context["submission_metrics"]["total_row"]["total"] == 8
        assert context["journey_time_metrics"][4]["rows"][0] == {
            "period": "August 2026",
            "period_raw": "2026-08",
            "count": 1,
            "minimum": {"display": "2 days", "raw": 172800},
            "maximum": {"display": "2 days 2 hours", "raw": 180000},
            "mean": {"display": "2 days 1 hour", "raw": 176400},
            "median": {"display": "2 days 1 hour", "raw": 176400},
            "standard_deviation": {"display": "1 hour", "raw": 3600},
        }
        assert context["journey_time_metrics"][4]["rows"][1]["count"] == 0
        assert context["journey_time_metrics"][4]["total_row"]["period"] == "Total"
        assert context["journey_time_metrics"][0]["rows"][0] == {
            "period": "August 2026",
            "period_raw": "2026-08",
            "count": 1,
            "minimum": {"display": "30 minutes", "raw": 1800},
            "maximum": {"display": "30 minutes", "raw": 1800},
            "mean": {"display": "30 minutes", "raw": 1800},
            "median": {"display": "30 minutes", "raw": 1800},
            "standard_deviation": {"display": "0 seconds", "raw": 0},
        }
        assert mock_get_metrics.call_count == 3
        assert all(item.kwargs["include_total"] is True for item in mock_get_metrics.call_args_list)


class TestCourtMetrics(MetricsViewTestCase):
    def test_combined_lifecycle_total_uses_single_period_as_metric_total(self):
        single_period_metrics = {
            "2026-08": metric_statistics(count=1),
            "total": metric_statistics(count=1),
        }
        multiple_period_metrics = {
            "2026-08": metric_statistics(count=2),
            "2026-09": metric_statistics(count=3),
            "total": metric_statistics(count=5),
        }

        for first_metrics, latest_metrics, expected_first_count, expected_latest_count in (
            (single_period_metrics, multiple_period_metrics, 1, 5),
            (multiple_period_metrics, single_period_metrics, 5, 1),
        ):
            with self.subTest(expected_first_count=expected_first_count):
                first_publication = CourtMetricsView._duration_table(
                    "Time to first publication",
                    first_metrics,
                    "monthly",
                    show_journey_time_percentages=True,
                )
                latest_publication = CourtMetricsView._duration_table(
                    "Time to latest publication",
                    latest_metrics,
                    "monthly",
                    show_journey_time_percentages=False,
                )
                rows, total_row = CourtMetricsView._combine_court_lifecycle_metrics(
                    first_publication,
                    latest_publication,
                )

                assert len(rows) == 2
                assert total_row is not None
                assert total_row["first_publication"] is not None
                assert total_row["latest_publication"] is not None
                assert total_row["first_publication"]["count"] == expected_first_count
                assert total_row["latest_publication"]["count"] == expected_latest_count

    @patch("judgments.views.metrics.api_client.get_metrics")
    @patch("judgments.views.metrics.api_client.get_publication_counts")
    def test_does_not_fetch_metrics_until_a_court_is_selected(self, mock_get_counts, mock_get_metrics):
        view = self.build_view(CourtMetricsView, "/metrics/courts")
        court_patch, tribunal_patch = self.choice_patches(CourtMetricsView)

        with court_patch, tribunal_patch:
            context = view.get_context_data()

        assert context["court_publication_metrics"] == []
        assert context["court_lifecycle_metrics"] == []
        assert context["court_filters_open"] is True
        mock_get_counts.assert_not_called()
        mock_get_metrics.assert_not_called()

    @patch("judgments.views.metrics.api_client.get_metrics")
    @patch("judgments.views.metrics.api_client.get_publication_counts")
    def test_fetches_counts_and_lifecycle_metrics_for_selected_courts_only(
        self,
        mock_get_counts,
        mock_get_metrics,
    ):
        mock_get_counts.return_value = {"2026-08": 2, "2026-09": 3, "total": 5}
        mock_get_metrics.return_value = {
            "2026-08": metric_statistics(),
            "2026-09": metric_statistics(),
            "total": metric_statistics(count=4),
        }
        view = self.build_view(
            CourtMetricsView,
            "/metrics/courts",
            {
                "start_date": "2026-08-01",
                "end_date": "2026-09-30",
                "bucketing": "monthly",
                "courts": ["example-court"],
            },
        )
        court_patch, tribunal_patch = self.choice_patches(CourtMetricsView)

        with court_patch, tribunal_patch:
            context = view.get_context_data()

        assert context["court_filters_open"] is False
        assert context["court_publication_metrics"][0]["name"] == "Example Court"
        assert context["court_publication_metrics"][0]["total_row"]["count"] == 5
        assert context["court_lifecycle_metrics"][0]["total_row"]["period"] == "Total"
        mock_get_counts.assert_called_once_with(
            bucketing="monthly",
            start_date=date(2026, 8, 1),
            end_date=date(2026, 10, 1),
            search_parameters=SearchParameters(court="example-court", collections=["judgment"]),
            include_total=True,
        )
        assert mock_get_metrics.call_args_list == [
            call(
                metric="tdr_to_first_publish",
                bucketing="monthly",
                start_date=date(2026, 8, 1),
                end_date=date(2026, 10, 1),
                search_parameters=SearchParameters(court="example-court"),
                include_total=True,
            ),
            call(
                metric="tdr_to_latest_publish",
                bucketing="monthly",
                start_date=date(2026, 8, 1),
                end_date=date(2026, 10, 1),
                search_parameters=SearchParameters(court="example-court"),
                include_total=True,
            ),
        ]

    @patch.object(MetricsView, "_default_date_range", return_value=(date(2026, 7, 7), date(2026, 10, 7)))
    def test_blank_dates_use_default_three_month_range(self, mock_default_date_range):
        request = RequestFactory().get(
            "/metrics",
            {"start_date": "", "end_date": "", "bucketing": "monthly"},
        )
        view = MetricsView()
        view.setup(request)

        form, filters = view._get_metric_filters([])

        assert form.is_valid()
        assert filters is not None
        assert filters["start_date"] == date(2026, 7, 7)
        assert filters["end_date"] == date(2026, 10, 7)
        mock_default_date_range.assert_called_once_with()


class TestMetricsXlsxView(MetricsViewTestCase):
    @patch("judgments.views.metrics.api_client.get_metrics")
    @patch("judgments.views.metrics.api_client.get_publication_counts")
    def test_unfiltered_report_includes_all_courts(self, mock_get_publication_counts, mock_get_metrics):
        mock_get_publication_counts.return_value = {"2026-08": 1, "total": 1}
        mock_get_metrics.return_value = {"2026-08": metric_statistics(), "total": metric_statistics()}
        filters: MetricFilters = {
            "start_date": date(2026, 8, 1),
            "end_date": date(2026, 8, 31),
            "bucketing": "monthly",
            "courts": [],
        }
        court_definitions: list[CourtDefinition] = [
            {"canonical_param": "example-court", "name": "Example Court", "type": "Court"},
            {"canonical_param": "example-tribunal", "name": "Example Tribunal", "type": "Tribunal"},
        ]

        context = MetricsXlsxView()._get_report_context(filters, court_definitions)

        assert [table["name"] for table in context["court_publication_metrics"]] == [
            "Example Court",
            "Example Tribunal",
        ]
        assert [table["name"] for table in context["court_lifecycle_metrics"]] == [
            "Example Court",
            "Example Tribunal",
        ]
        assert filters["courts"] == []

    @patch("judgments.views.metrics.api_client.get_metrics")
    @patch("judgments.views.metrics.api_client.get_publication_counts")
    def test_report_reuses_identical_api_responses(self, mock_get_publication_counts, mock_get_metrics):
        mock_get_publication_counts.return_value = {"2026-08": 1, "total": 1}
        mock_get_metrics.return_value = {"2026-08": metric_statistics(), "total": metric_statistics()}
        filters: MetricFilters = {
            "start_date": date(2026, 8, 1),
            "end_date": date(2026, 8, 31),
            "bucketing": "monthly",
            "courts": ["example-court"],
        }
        court_definitions: list[CourtDefinition] = [
            {"canonical_param": "example-court", "name": "Example Court", "type": "Court"},
        ]

        context = MetricsXlsxView()._get_report_context(filters, court_definitions)

        assert mock_get_metrics.call_count == 3
        assert {item.kwargs["metric"] for item in mock_get_metrics.call_args_list} == {
            "tdr_to_first_publish",
            "tdr_to_latest_publish",
            "submissions_before_first_publish",
        }
        assert mock_get_publication_counts.call_count == 2
        assert len(context["raw_metrics"]) == 3

    def test_builds_workbook_from_refactored_metrics_context(self):
        percentage = {"display": "50.0%", "raw": 50.0, "numerator": 1, "denominator": 2}
        duration = {"display": "1 hour", "raw": 3600}
        first_publication_row = {
            "period": "August 2026",
            "period_raw": "2026-08",
            "count": 2,
            "mean": duration,
            "median": duration,
            "journey_time_percentages": {band["key"]: percentage for band in JOURNEY_TIME_BANDS},
        }
        latest_publication_row = {
            "period": "August 2026",
            "period_raw": "2026-08",
            "count": 2,
            "mean": duration,
            "median": duration,
        }
        context: dict[str, Any] = {
            "summary_metrics": [{"label": "Total documents", "value": 2}],
            "publication_counts": {
                "rows": [
                    {
                        "period_raw": "2026-08",
                        "court_documents": 2,
                        "tribunal_documents": 0,
                        "press_summaries": 0,
                        "total_documents": 2,
                    },
                ],
                "total_row": None,
            },
            "lifecycle_metrics": [
                {
                    "journey_time_bands": JOURNEY_TIME_BANDS,
                    "rows": [first_publication_row],
                    "total_row": None,
                },
                {
                    "journey_time_bands": (),
                    "rows": [latest_publication_row],
                    "total_row": None,
                },
            ],
            "journey_time_metrics": [
                {
                    "sheet_name": band["sheet_name"],
                    "rows": [
                        {
                            "period_raw": "2026-08",
                            "count": 1,
                            "minimum": duration,
                            "maximum": duration,
                            "mean": duration,
                            "median": duration,
                            "standard_deviation": duration,
                        },
                    ],
                    "total_row": None,
                }
                for band in JOURNEY_TIME_BANDS
            ],
            "submission_metrics": {
                "rows": [
                    {
                        "period_raw": "2026-08",
                        "count": 2,
                        "total": 3,
                        "median": {"display": "1.5", "raw": 1.5},
                        "mean": {"display": "1.5", "raw": 1.5},
                    },
                ],
                "total_row": None,
            },
            "court_publication_metrics": [
                {
                    "name": "Example Court",
                    "type": "Court",
                    "rows": [{"period_raw": "2026-08", "count": 2}],
                    "total_row": None,
                },
            ],
            "court_lifecycle_metrics": [
                {
                    "name": "Example Court",
                    "type": "Court",
                    "rows": [
                        {
                            "period_raw": "2026-08",
                            "first_publication": first_publication_row,
                            "latest_publication": latest_publication_row,
                        },
                    ],
                    "total_row": None,
                    "journey_time_bands": JOURNEY_TIME_BANDS,
                },
            ],
            "raw_metrics": [
                {
                    "metric": "tdr_to_first_publish",
                    "court": "example-court",
                    "response": {
                        "2026-08": {
                            "count": 2,
                            "sum": 7200,
                            "mean": 3600,
                            "median": 3600,
                            "under_one_hour_count": 1,
                            "within_half_day_count": 0,
                            "same_day_count": 0,
                            "next_day_count": 0,
                            "journey_time_bands": {"under_one_hour": {"count": 1, "mean": 1800}},
                            "within_24_hours_count": 1,
                        },
                    },
                },
            ],
        }

        workbook = load_workbook(BytesIO(build_metrics_workbook(context)))

        assert workbook.sheetnames == [
            "Summary",
            "Publications",
            "First publication",
            "Latest publication",
            "Under 1 hour",
            "Within half day",
            "Same day",
            "Next day",
            "Outliers",
            "Within 24 hours",
            "Submissions",
            "Court publications",
            "Court lifecycle",
            "Raw metrics",
        ]
        assert workbook["First publication"]["C2"].value == 1
        assert workbook["Latest publication"]["C1"].value == "Median time (seconds)"
        assert workbook["Court publications"]["D2"].value == 2
        raw_headers = [cell.value for cell in workbook["Raw metrics"][1]]
        raw_values = [cell.value for cell in workbook["Raw metrics"][2]]
        assert dict(zip(raw_headers, raw_values, strict=True)) == {
            "Metric": "tdr_to_first_publish",
            "Court filter": "example-court",
            "Period": "2026-08",
            "count": 2,
            "mean": 3600,
            "median": 3600,
            "sum": 7200,
            "journey_time_bands.under_one_hour.count": 1,
            "journey_time_bands.under_one_hour.mean": 1800,
            "under_one_hour_count": 1,
            "within_half_day_count": 0,
            "same_day_count": 0,
            "next_day_count": 0,
            "within_24_hours_count": 1,
        }

    @patch("judgments.views.metrics.build_metrics_workbook", return_value=b"workbook")
    @patch.object(MetricsXlsxView, "_get_report_context", return_value=MagicMock())
    def test_downloads_workbook_with_filename_from_filters(
        self,
        mock_get_report_context,
        mock_build_metrics_workbook,
    ):
        request = RequestFactory().get(
            "/metrics.xlsx",
            {
                "start_date": "2026-08-12",
                "end_date": "2026-11-20",
                "bucketing": "daily",
                "courts": ["ewcc", "ewca/civ"],
            },
        )
        view = MetricsXlsxView.as_view()

        with (
            patch.object(MetricsXlsxView, "_get_court_choices", return_value=[("ewcc", "County Court")]),
            patch.object(MetricsXlsxView, "_get_tribunal_choices", return_value=[("ewca/civ", "Civil Court")]),
        ):
            response = view(request)

        assert response.status_code == 200
        assert response.content == b"workbook"
        assert response["Content-Type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        assert (
            response["Content-Disposition"]
            == 'attachment; filename="metrics_2026-08-12_2026-11-20_daily_ewcc_ewca-civ.xlsx"'
        )
        mock_get_report_context.assert_called_once()
        report_filters, court_definitions = mock_get_report_context.call_args.args
        assert report_filters == {
            "start_date": date(2026, 8, 12),
            "end_date": date(2026, 11, 20),
            "bucketing": "daily",
            "courts": ["ewcc", "ewca/civ"],
        }
        assert court_definitions == [
            {"canonical_param": "ewcc", "name": "County Court", "type": "Court"},
            {"canonical_param": "ewca/civ", "name": "Civil Court", "type": "Tribunal"},
        ]
        mock_build_metrics_workbook.assert_called_once_with(mock_get_report_context.return_value)
