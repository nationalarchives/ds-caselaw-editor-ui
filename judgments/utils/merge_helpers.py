from dataclasses import dataclass, replace
from datetime import date, datetime
from urllib.parse import urlencode

from caselawclient.client_helpers.search_helpers import search_and_parse_response
from caselawclient.models.documents.metadata.base import MultipleMetadata
from caselawclient.models.documents.metadata.fields.unpacker import unpack_all_metadata_fields_from_etree
from caselawclient.models.documents.metadata.types.judges import judge_names_from_field_values
from django.urls import reverse

from judgments.templatetags.document_utils import display_datetime
from judgments.utils import api_client
from judgments.utils.document_list import DocumentListFilters
from judgments.utils.view_helpers import (
    _search_parameters_from_filters,
    get_search_results_from_filters,
)


def merge_review_url(source_uri: str, target_uri: str) -> str:
    path = reverse("merge-document-review", kwargs={"document_uri": source_uri})
    return f"{path}?{urlencode({'target': target_uri})}"


def merge_annotation_message(note: str, source_uri: str) -> str:
    merged_from = f"Merged from {source_uri}"
    cleaned_note = note.strip()
    if cleaned_note:
        return f"{merged_from}: {cleaned_note}"
    return merged_from


INGEST_PROPERTIES = (
    ("Submitter organisation", "source-organisation", None),
    ("Submitter name", "source-name", "source_name"),
    ("Submitter email", "source-email", "source_email"),
    ("TDR reference", "transfer-consignment-reference", "consignment_reference"),
    ("TDR received", "transfer-received-at", None),
)


@dataclass(frozen=True)
class MergeComparisonRow:
    label: str
    current_values: list[str]
    incoming_values: list[str]
    post_merge_values: list[str]
    changed: bool


@dataclass(frozen=True)
class MergeComparisonSection:
    title: str
    rows: list[MergeComparisonRow]


def format_metadata_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, date):
        return value.strftime("%-d %b %Y")

    name = getattr(value, "name", None)
    if isinstance(name, str):
        parent = getattr(value, "parent", None)
        if parent:
            return f"{name} ({parent})"
        return name

    if isinstance(value, str):
        return value.strip()

    return str(value).strip()


def search_result_judge_names(result) -> list[str] | None:
    """Resolve judge claims included with a search result, or signal that body fallback is needed."""
    metadata = getattr(result, "metadata", None)
    metadata_fields_node = getattr(metadata, "node", None)
    if metadata_fields_node is None:
        judges = getattr(metadata, "judges", None)
        return list(getattr(judges, "values", []) or []) if judges is not None else None

    metadata_fields = metadata_fields_node.find(".//metadata_fields")
    if metadata_fields is None:
        return None
    fields = unpack_all_metadata_fields_from_etree(metadata_fields)
    resolved = fields.resolve("judges")
    if not resolved.has_any_claims:
        return None
    return judge_names_from_field_values(resolved.values)


def _display_values(metadata_item) -> list[str]:
    if metadata_item is None:
        return []

    if isinstance(metadata_item, MultipleMetadata):
        raw_values = metadata_item.values
    else:
        raw_value = metadata_item.value
        raw_values = [] if raw_value in (None, "") else [raw_value]

    displayed = []
    for raw_value in raw_values:
        text = format_metadata_value(raw_value)
        if text:
            displayed.append(text)
    return displayed


def _metadata_row(current_item, incoming_item, post_merge_item) -> MergeComparisonRow:
    item = current_item or incoming_item or post_merge_item
    current_values = _display_values(current_item)
    incoming_values = _display_values(incoming_item)
    post_merge_values = _display_values(post_merge_item)
    return MergeComparisonRow(
        label=item.title,
        current_values=current_values,
        incoming_values=incoming_values,
        post_merge_values=post_merge_values,
        changed=current_values != post_merge_values,
    )


def _metadata_rows(target, source, preview) -> list[MergeComparisonRow]:
    source_items = {item.key: item for item in source.metadata}
    preview_items = {item.key: item for item in preview.metadata}
    seen = {item.key for item in target.metadata}
    paired = [_metadata_row(item, source_items.get(item.key), preview_items.get(item.key)) for item in target.metadata]
    extras = [
        _metadata_row(None, source_items.get(item.key), item) for item in preview.metadata if item.key not in seen
    ]
    return paired + extras


def _current_identifiers(document) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for identifier in document.identifiers.values():
        if identifier.deprecated:
            continue
        grouped.setdefault(identifier.schema.name, []).append(str(identifier.value))
    return grouped


def _identifier_rows(target, source, preview) -> list[MergeComparisonRow]:
    current_groups = _current_identifiers(target)
    incoming_groups = _current_identifiers(source)
    post_merge_groups = _current_identifiers(preview)
    schema_names = sorted(set(current_groups) | set(incoming_groups) | set(post_merge_groups))
    if not schema_names:
        return [
            MergeComparisonRow(
                label="Identifiers",
                current_values=[],
                incoming_values=[],
                post_merge_values=[],
                changed=False,
            ),
        ]

    rows = []
    for schema_name in schema_names:
        current_values = current_groups.get(schema_name, [])
        incoming_values = incoming_groups.get(schema_name, [])
        post_merge_values = post_merge_groups.get(schema_name, [])
        rows.append(
            MergeComparisonRow(
                label=schema_name,
                current_values=current_values,
                incoming_values=incoming_values,
                post_merge_values=post_merge_values,
                changed=current_values != post_merge_values,
            ),
        )
    return rows


def _ingest_property(document, attribute: str | None, property_name: str) -> str:
    if attribute:
        value = getattr(document, attribute, "") or ""
    else:
        value = document.api_client.get_property(document.uri, property_name) or ""
    text = str(value).strip()
    if property_name == "transfer-received-at" and text:
        try:
            return display_datetime(datetime.fromisoformat(text))
        except ValueError:
            return text
    return text


def _property_rows(target, source) -> list[MergeComparisonRow]:
    rows = []
    for label, property_name, attribute in INGEST_PROPERTIES:
        current_value = _ingest_property(target, attribute, property_name)
        incoming_value = _ingest_property(source, attribute, property_name)
        post_merge_value = incoming_value or current_value
        current_values = [current_value] if current_value else []
        incoming_values = [incoming_value] if incoming_value else []
        post_merge_values = [post_merge_value] if post_merge_value else []
        rows.append(
            MergeComparisonRow(
                label=label,
                current_values=current_values,
                incoming_values=incoming_values,
                post_merge_values=post_merge_values,
                changed=current_values != post_merge_values,
            ),
        )
    return rows


def build_merge_comparison(target, source) -> list[MergeComparisonSection]:
    preview = source.merge.preview(target)
    return [
        MergeComparisonSection(title="Case metadata", rows=_metadata_rows(target, source, preview)),
        MergeComparisonSection(title="Identifiers", rows=_identifier_rows(target, source, preview)),
        MergeComparisonSection(title="Submitter and TDR", rows=_property_rows(target, source)),
    ]


def is_source_in_search_results(source_uri: str, filters: DocumentListFilters) -> bool:
    neutral_citation = filters.search_filter == "ncn"
    base_params = _search_parameters_from_filters(filters, neutral_citation=neutral_citation)
    probe_params = replace(
        base_params,
        specific_keyword=str(source_uri),
        page=1,
        page_size=1,
    )
    response = search_and_parse_response(api_client, probe_params)
    return any(str(result.uri) == str(source_uri) for result in response.results)


def merge_target_search_results(
    filters: DocumentListFilters,
    source_uri: str,
) -> tuple[dict, list, int]:
    """Search for merge targets, excluding the source document from the list.

    Editors pick another document to merge into; the source cannot be its own
    target. MarkLogic returns paginated search results and a total count. We
    remove the source from the current page when it appears there, and reduce
    the reported total by one when the source is part of the overall result set
    (including when it would only appear on another page).
    """
    search_context = get_search_results_from_filters(filters)
    visible_documents = [result for result in search_context["documents"] if str(result.uri) != str(source_uri)]
    source_on_page = len(visible_documents) != len(search_context["documents"])
    source_in_results = source_on_page or is_source_in_search_results(source_uri, filters)
    adjusted_total = max(search_context["total"] - (1 if source_in_results else 0), 0)
    return search_context, visible_documents, adjusted_total
