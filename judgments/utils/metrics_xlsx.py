from collections.abc import Iterable
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet


def _raw(value: dict[str, Any] | None) -> int | float | None:
    return None if value is None else value["raw"]


def _table_rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    rows = list(table["rows"])
    if table.get("total_row") is not None:
        rows.append(table["total_row"])
    return rows


def _append_rows(worksheet: Worksheet, headers: list[str], rows: Iterable[Iterable[Any]]) -> None:
    worksheet.append(headers)
    for row in rows:
        worksheet.append(list(row))

    for cell in worksheet[1]:
        cell.font = Font(bold=True)
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions

    for column in worksheet.columns:
        width = max(len(str(cell.value)) if cell.value is not None else 0 for cell in column)
        worksheet.column_dimensions[column[0].column_letter].width = min(width + 2, 40)


def _journey_time_headers(bands: Iterable[dict[str, str]], *, prefix: str = "") -> list[str]:
    return [
        heading
        for band in bands
        for heading in (
            f"{prefix}{band['label']} ({band['description']}) count",
            f"{prefix}{band['label']} ({band['description']}) percentage",
        )
    ]


def _journey_time_values(row: dict[str, Any] | None, bands: Iterable[dict[str, str]]) -> list[int | float | None]:
    percentages = {} if row is None else row.get("journey_time_percentages", {})
    return [
        value
        for band in bands
        for value in (
            None if percentages.get(band["key"]) is None else percentages[band["key"]]["numerator"],
            _raw(percentages.get(band["key"])),
        )
    ]


def _add_summary_sheet(workbook: Workbook, context: dict[str, Any]) -> None:
    _append_rows(
        workbook.create_sheet("Summary"),
        ["Metric", "Value"],
        ((metric["label"], metric["value"]) for metric in context["summary_metrics"]),
    )


def _add_publication_counts_sheet(workbook: Workbook, context: dict[str, Any]) -> None:
    rows = (
        (
            row["period_raw"],
            row["court_documents"],
            row["tribunal_documents"],
            row["press_summaries"],
            row["total_documents"],
        )
        for row in _table_rows(context["publication_counts"])
    )
    _append_rows(
        workbook.create_sheet("Publications"),
        ["Period", "Court documents", "Tribunal documents", "Press summaries", "Total documents"],
        rows,
    )


def _add_lifecycle_sheets(workbook: Workbook, context: dict[str, Any]) -> None:
    for table in context["lifecycle_metrics"]:
        journey_time_bands = table["journey_time_bands"]
        is_first_publication = bool(journey_time_bands)
        headers = ["Period", "Documents measured"]
        if is_first_publication:
            headers.extend(_journey_time_headers(journey_time_bands))
        headers.extend(
            [
                "Median time (seconds)",
                "Mean time within 24 hours (seconds)" if is_first_publication else "Mean time (seconds)",
            ],
        )

        rows = []
        for row in _table_rows(table):
            values = [row["period_raw"], row["count"]]
            if is_first_publication:
                values.extend(_journey_time_values(row, journey_time_bands))
            values.extend([_raw(row.get("median")), _raw(row.get("mean"))])
            rows.append(values)

        sheet_name = "First publication" if is_first_publication else "Latest publication"
        _append_rows(workbook.create_sheet(sheet_name), headers, rows)


def _add_submission_sheet(workbook: Workbook, context: dict[str, Any]) -> None:
    rows = (
        (
            row["period_raw"],
            row["count"],
            row["total"],
            _raw(row.get("median")),
            _raw(row.get("mean")),
        )
        for row in _table_rows(context["submission_metrics"])
    )
    _append_rows(
        workbook.create_sheet("Submissions"),
        ["Period", "Documents measured", "Total submissions", "Median submissions", "Mean submissions"],
        rows,
    )


def _add_journey_time_sheets(workbook: Workbook, context: dict[str, Any]) -> None:
    for table in context["journey_time_metrics"]:
        rows = (
            (
                row["period_raw"],
                row["count"],
                _raw(row["minimum"]),
                _raw(row["maximum"]),
                _raw(row["mean"]),
                _raw(row["median"]),
                _raw(row["standard_deviation"]),
            )
            for row in _table_rows(table)
        )
        _append_rows(
            workbook.create_sheet(table["sheet_name"]),
            [
                "Period",
                "Journeys",
                "Minimum time (seconds)",
                "Maximum time (seconds)",
                "Mean time (seconds)",
                "Median time (seconds)",
                "Population standard deviation (seconds)",
            ],
            rows,
        )


def _add_court_publication_sheet(workbook: Workbook, context: dict[str, Any]) -> None:
    rows = (
        (court["name"], court["type"], row["period_raw"], row["count"])
        for court in context["court_publication_metrics"]
        for row in _table_rows(court)
    )
    _append_rows(
        workbook.create_sheet("Court publications"),
        ["Court or tribunal", "Type", "Period", "Publications"],
        rows,
    )


def _add_court_lifecycle_sheet(workbook: Workbook, context: dict[str, Any]) -> None:
    rows = []
    for court in context["court_lifecycle_metrics"]:
        journey_time_bands = court["journey_time_bands"]
        for row in _table_rows(court):
            first = row["first_publication"]
            latest = row["latest_publication"]
            rows.append(
                (
                    court["name"],
                    court["type"],
                    row["period_raw"],
                    None if first is None else first["count"],
                    *_journey_time_values(first, journey_time_bands),
                    None if first is None else _raw(first.get("median")),
                    None if first is None else _raw(first.get("mean")),
                    None if latest is None else latest["count"],
                    None if latest is None else _raw(latest.get("median")),
                    None if latest is None else _raw(latest.get("mean")),
                ),
            )

    journey_time_bands = context["court_lifecycle_metrics"][0]["journey_time_bands"] if rows else ()
    _append_rows(
        workbook.create_sheet("Court lifecycle"),
        [
            "Court or tribunal",
            "Type",
            "Period",
            "First publication documents measured",
            *_journey_time_headers(journey_time_bands, prefix="First publication "),
            "First publication median time (seconds)",
            "First publication mean time within 24 hours (seconds)",
            "Latest publication documents measured",
            "Latest publication median time (seconds)",
            "Latest publication mean time (seconds)",
        ],
        rows,
    )


def _flatten_metric_values(values: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    flattened: dict[str, Any] = {}
    for key, value in values.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flattened.update(_flatten_metric_values(value, path))
        else:
            flattened[path] = value
    return flattened


def _add_raw_metrics_sheet(workbook: Workbook, context: dict[str, Any]) -> None:
    raw_metrics = context["raw_metrics"]
    value_keys = sorted(
        {
            key
            for metric_response in raw_metrics
            for values in metric_response["response"].values()
            for key in _flatten_metric_values(values)
        },
    )
    rows = []
    for metric_response in raw_metrics:
        response = metric_response["response"]
        if not response:
            rows.append((metric_response["metric"], metric_response["court"], None, *([None] * len(value_keys))))
            continue
        for period, values in sorted(response.items()):
            flattened_values = _flatten_metric_values(values)
            rows.append(
                (
                    metric_response["metric"],
                    metric_response["court"],
                    period,
                    *(flattened_values.get(key) for key in value_keys),
                ),
            )

    _append_rows(
        workbook.create_sheet("Raw metrics"),
        ["Metric", "Court filter", "Period", *value_keys],
        rows,
    )


def build_metrics_workbook(context: dict[str, Any]) -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)

    _add_summary_sheet(workbook, context)
    _add_publication_counts_sheet(workbook, context)
    _add_lifecycle_sheets(workbook, context)
    _add_journey_time_sheets(workbook, context)
    _add_submission_sheet(workbook, context)
    _add_court_publication_sheet(workbook, context)
    _add_court_lifecycle_sheet(workbook, context)
    _add_raw_metrics_sheet(workbook, context)

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
