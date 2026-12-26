import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

from botocore.exceptions import ClientError
from caselawclient.errors import InvalidContentHashError, MarklogicAPIError, MarklogicCheckoutConflictError
from caselawclient.factories import DocumentBodyFactory, JudgmentFactory
from caselawclient.models.documents import DocumentURIString
from caselawclient.models.documents.exceptions import (
    CannotPublishUnpublishableDocument,
    DocumentMergeNotPossibleError,
)
from caselawclient.models.documents.merge import DocumentMerge
from caselawclient.models.documents.metadata.base import MultipleMetadata, SingleMetadata
from caselawclient.models.judgments import Judgment
from caselawclient.search_parameters import SearchParameters
from caselawclient.types import SuccessFailureMessageTuple
from django.contrib.messages import get_messages
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from factories import make_editor
from lxml import etree

from judgments.utils.merge_helpers import (
    MergeBodyDiff,
    MergeComparisonRow,
    MergeComparisonSection,
    build_body_diff,
    build_merge_comparison,
    format_metadata_value,
    is_source_in_search_results,
    merge_annotation_message,
    merge_eligibility_messages,
    merge_target_search_results,
    search_result_judge_names,
)


class TitleMetadata(SingleMetadata[str]):
    key = "title"
    title = "Title"
    description = ""
    LOGIC_VERSION = 1

    def __init__(self, value):
        self._value = value

    @property
    def value(self):
        return self._value


class DateMetadata(SingleMetadata[dt.date | None]):
    key = "date"
    title = "Date"
    description = ""
    LOGIC_VERSION = 1

    def __init__(self, value):
        self._value = value

    @property
    def value(self):
        return self._value


class JudgesMetadata(MultipleMetadata[str]):
    key = "judges"
    title = "Judges"
    description = ""
    LOGIC_VERSION = 1

    def __init__(self, values):
        self._values = values

    @property
    def values(self):
        return self._values


class NotesMetadata(SingleMetadata[str]):
    key = "notes"
    title = "Notes"
    description = ""
    LOGIC_VERSION = 1

    def __init__(self, value):
        self._value = value

    @property
    def value(self):
        return self._value


def identifier(schema_name, value, *, allow_multiple=False, deprecated=False):
    return SimpleNamespace(
        value=value,
        deprecated=deprecated,
        schema=SimpleNamespace(name=schema_name, allow_multiple=allow_multiple),
    )


def document_stub(uri, metadata, identifiers=None, *, preview=None, **attributes):
    document = SimpleNamespace(
        uri=uri,
        metadata=metadata,
        identifiers=identifiers or {},
        source_name=attributes.get("source_name", ""),
        source_email=attributes.get("source_email", ""),
        consignment_reference=attributes.get("consignment_reference", ""),
        api_client=Mock(),
        merge=Mock(spec=DocumentMerge),
    )
    document.merge.preview.return_value = preview or document
    stored_properties = attributes.get("properties", {})
    document.api_client.get_property.side_effect = lambda _uri, name: stored_properties.get(name, "")
    return document


class TestMergeComparison(TestCase):
    def test_search_result_judges_use_available_metadata(self):
        result = SimpleNamespace(metadata=SimpleNamespace(judges=SimpleNamespace(values=["Judge One", "Judge Two"])))
        result_without_metadata_fields = SimpleNamespace(
            metadata=SimpleNamespace(
                node=etree.fromstring("<property-result><published>true</published></property-result>"),
            ),
        )

        assert search_result_judge_names(result) == ["Judge One", "Judge Two"]
        assert search_result_judge_names(SimpleNamespace(metadata=SimpleNamespace())) is None
        assert search_result_judge_names(result_without_metadata_fields) is None

    def test_comparison_highlights_metadata_identifiers_and_submitter_changes(self):
        target = document_stub(
            "target/1",
            [
                TitleMetadata("Target title"),
                DateMetadata(dt.date(2024, 1, 2)),
                JudgesMetadata(["Ada"]),
            ],
            {"ncn": identifier("Neutral citation", "[2020] UKSC 1")},
            source_name="Old submitter",
            source_email="old@example.com",
            consignment_reference="TDR-OLD",
            properties={"source-organisation": "Old court", "transfer-received-at": "2020-01-01T10:00:00Z"},
        )
        source = document_stub(
            "source/1",
            [
                TitleMetadata("Source title"),
                DateMetadata(dt.date(2024, 1, 2)),
                JudgesMetadata(["Ada", "Grace"]),
            ],
            {
                "ncn": identifier("Neutral citation", "[2024] UKSC 1"),
                "old-ncn": identifier("Neutral citation", "[2019] UKSC 9", deprecated=True),
            },
            source_name="New submitter",
            source_email="",
            consignment_reference="TDR-OLD",
            properties={"source-organisation": "", "transfer-received-at": "2024-05-01T12:30:00Z"},
        )

        sections = {section.title: section for section in build_merge_comparison(target, source)}

        source.merge.preview.assert_called_once_with(target)

        metadata = {row.label: row for row in sections["Case metadata"].rows}
        assert metadata["Title"] == MergeComparisonRow(
            label="Title",
            current_values=["Target title"],
            incoming_values=["Source title"],
            post_merge_values=["Source title"],
            changed=True,
        )
        assert metadata["Date"].changed is False
        assert metadata["Date"].current_values == ["2 Jan 2024"]
        assert metadata["Judges"] == MergeComparisonRow(
            label="Judges",
            current_values=["Ada"],
            incoming_values=["Ada", "Grace"],
            post_merge_values=["Ada", "Grace"],
            changed=True,
        )

        identifiers = {row.label: row for row in sections["Identifiers"].rows}
        assert identifiers["Neutral citation"] == MergeComparisonRow(
            label="Neutral citation",
            current_values=["[2020] UKSC 1"],
            incoming_values=["[2024] UKSC 1"],
            post_merge_values=["[2024] UKSC 1"],
            changed=True,
        )

        properties = {row.label: row for row in sections["Submitter and TDR"].rows}
        assert properties["Submitter name"].changed is True
        assert properties["Submitter email"].changed is False
        assert properties["Submitter email"].current_values == ["old@example.com"]
        assert properties["Submitter email"].incoming_values == []
        assert properties["Submitter email"].post_merge_values == ["old@example.com"]
        assert properties["TDR reference"].changed is False
        assert properties["Submitter organisation"].changed is False
        assert properties["TDR received"] == MergeComparisonRow(
            label="TDR received",
            current_values=["01 Jan 2020 10:00"],
            incoming_values=["01 May 2024 12:30"],
            post_merge_values=["01 May 2024 12:30"],
            changed=True,
        )

    def test_blank_note_uses_the_source_uri(self):
        assert merge_annotation_message("  ", "source/1") == "Merged from source/1"
        assert merge_annotation_message("Keep the citation", "source/1") == "Merged from source/1: Keep the citation"

    def test_merge_eligibility_includes_publish_checks_only_for_published_targets(self):
        source = SimpleNamespace(
            merge=Mock(check_can_merge_into=Mock(return_value=SuccessFailureMessageTuple(True, []))),
            validation_failure_messages=["This judgment has no name"],
        )
        assert merge_eligibility_messages(source, SimpleNamespace(is_published=False)) == []
        assert merge_eligibility_messages(source, SimpleNamespace(is_published=True)) == ["This judgment has no name"]

    def test_identifier_addition_when_target_has_no_value(self):
        target = document_stub("target/1", [TitleMetadata("Target")], {})
        source = document_stub(
            "source/1",
            [TitleMetadata("Source")],
            {"ncn": identifier("Neutral citation", "[2024] UKSC 1")},
        )

        sections = {section.title: section for section in build_merge_comparison(target, source)}
        identifiers = {row.label: row for row in sections["Identifiers"].rows}

        assert identifiers["Neutral citation"] == MergeComparisonRow(
            label="Neutral citation",
            current_values=[],
            incoming_values=["[2024] UKSC 1"],
            post_merge_values=["[2024] UKSC 1"],
            changed=True,
        )

    def test_no_identifiers_shows_a_single_placeholder_row(self):
        target = document_stub("target/1", [TitleMetadata("Target")], {})
        source = document_stub("source/1", [TitleMetadata("Source")], {})

        sections = {section.title: section for section in build_merge_comparison(target, source)}
        assert sections["Identifiers"].rows == [
            MergeComparisonRow(
                label="Identifiers",
                current_values=[],
                incoming_values=[],
                post_merge_values=[],
                changed=False,
            ),
        ]

    def test_metadata_only_on_preview_appears_in_comparison(self):
        target = document_stub("target/1", [TitleMetadata("Target title")], {})
        source = document_stub(
            "source/1",
            [TitleMetadata("Source title"), NotesMetadata("Source-only note")],
            {},
        )

        sections = {section.title: section for section in build_merge_comparison(target, source)}
        metadata = {row.label: row for row in sections["Case metadata"].rows}
        assert metadata["Notes"] == MergeComparisonRow(
            label="Notes",
            current_values=[],
            incoming_values=["Source-only note"],
            post_merge_values=["Source-only note"],
            changed=True,
        )

    def test_format_metadata_value_handles_courts_and_empty_values(self):
        court_with_parent = SimpleNamespace(name="Queen's Bench", parent="EWHC")
        assert format_metadata_value(court_with_parent) == "Queen's Bench (EWHC)"
        assert format_metadata_value(SimpleNamespace(name="UKSC")) == "UKSC"
        assert format_metadata_value(None) == ""
        assert format_metadata_value("  padded  ") == "padded"


def judgment_sections_html(paragraphs: list[str] | list[tuple[int, str]]) -> str:
    """Build judgment HTML with one numbered section per paragraph.

    Paragraphs are numbered from 1 in order, unless given as (number, text) pairs.
    """
    numbered = [item if isinstance(item, tuple) else (i, item) for i, item in enumerate(paragraphs, start=1)]
    sections = "".join(
        f'<section class="judgment-body__section" id="para_{number}">'
        f'<span class="judgment-body__number">{number}.</span>'
        f"<div><p>{text}</p></div></section>"
        for number, text in numbered
    )
    return f'<article class="judgment"><section class="judgment-body">{sections}</section></article>'


class TestMergeBodyDiff(SimpleTestCase):
    _MERGE_BODY_DIFF_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "merge_body_diff"

    def _doc(self, html: str | None, *, failed_to_parse: bool = False, xml: str | None = None):
        return SimpleNamespace(
            uri=DocumentURIString("test/1"),
            failed_to_parse=failed_to_parse,
            content_as_html=Mock(return_value=html),
            body=SimpleNamespace(content_as_xml=xml),
        )

    @staticmethod
    def _akn(text: str, *, meta: str = "") -> str:
        return (
            '<akomaNtoso xmlns="http://docs.oasis-open.org/legaldocml/ns/akn/3.0">'
            f"<judgment><meta>{meta}</meta><judgmentBody><p>{text}</p></judgmentBody></judgment></akomaNtoso>"
        )

    def _fixture_pair(self, name: str) -> tuple[str, str]:
        fixture_dir = self._MERGE_BODY_DIFF_FIXTURES
        return (
            (fixture_dir / f"{name}_old.html").read_text(),
            (fixture_dir / f"{name}_new.html").read_text(),
        )

    def test_highlights_additions_and_deletions_when_body_changes(self):
        target = self._doc("<article><p>The appeal is dismissed.</p></article>")
        source = self._doc("<article><p>The appeal is allowed.</p></article>")

        result = build_body_diff(target, source)

        assert result.available is True
        assert result.has_changes is True
        assert "<ins>allowed.</ins>" in result.diff_html
        assert "<del>dismissed.</del>" in result.diff_html

    def test_reports_no_changes_when_html_is_identical(self):
        html = "<article><p>Same body text.</p></article>"
        result = build_body_diff(self._doc(html), self._doc(html))

        assert result == MergeBodyDiff(available=True, has_changes=False, diff_html="")

    def test_reports_no_changes_when_only_markup_formatting_differs(self):
        target = self._doc("<article><p>Same   body text.</p></article>")
        source = self._doc("<article><p>Same body text.</p></article>")

        result = build_body_diff(target, source)

        assert result == MergeBodyDiff(available=True, has_changes=False, diff_html="")

    def test_reuses_provided_source_html_without_refetching(self):
        target = self._doc("<article><p>Old text</p></article>")
        source = self._doc("<article><p>Unused</p></article>")

        result = build_body_diff(target, source, source_html="<article><p>New text</p></article>")

        assert result.available is True
        assert result.has_changes is True
        assert result.diff_html.index("<del>Old</del>") < result.diff_html.index("<ins>New</ins>")
        source.content_as_html.assert_not_called()

    def test_unavailable_when_either_document_lacks_html_or_failed_to_parse(self):
        valid = self._doc("<article><p>Body</p></article>")

        assert build_body_diff(self._doc(None), valid) == MergeBodyDiff(available=False, has_changes=False)
        assert build_body_diff(valid, self._doc("   ")) == MergeBodyDiff(available=False, has_changes=False)
        assert build_body_diff(
            self._doc("<article><p>Body</p></article>", failed_to_parse=True),
            valid,
        ) == MergeBodyDiff(available=False, has_changes=False)

    def test_collapses_distant_unchanged_paragraphs_with_context_and_ellipsis(self):
        old = judgment_sections_html(["Para 1", "Para 2", "Para 3", "Old para 4", "Para 5", "Para 6", "Para 7"])
        new = judgment_sections_html(["Para 1", "Para 2", "Para 3", "New para 4", "Para 5", "Para 6", "Para 7"])

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        assert "Para 1" not in result.diff_html
        assert "Para 2" not in result.diff_html
        assert "Para 3" in result.diff_html
        assert "merge-body-diff__block--context-before" in result.diff_html
        assert "<ins>New</ins>" in result.diff_html
        assert "<del>Old</del>" in result.diff_html
        assert "Para 5" in result.diff_html
        assert "merge-body-diff__block--context-after" in result.diff_html
        assert "Para 6" not in result.diff_html
        assert "Para 7" not in result.diff_html
        assert result.diff_html.count("merge-body-diff__ellipsis") == 2

    def test_renumbered_paragraph_highlights_only_its_number(self):
        old = judgment_sections_html([(1, "Opening text."), (2, "Removed text."), (3, "Unchanged text.")])
        new = judgment_sections_html([(1, "Opening text."), (2, "Unchanged text.")])

        result = build_body_diff(self._doc(old), self._doc(new))

        assert "<del>Removed text.</del>" in result.diff_html
        assert result.diff_html.count("Unchanged text.") == 1
        assert '<span class="judgment-body__number"><del>3.</del><ins>2.</ins></span>' in result.diff_html
        assert "<ins>Unchanged" not in result.diff_html
        assert "<del>Unchanged" not in result.diff_html

    def test_substantially_rewritten_paragraph_shows_whole_old_and_new_text(self):
        old = judgment_sections_html(["Alpha beta gamma delta epsilon.", "Stable closing text here."])
        new = judgment_sections_html(["Zeta eta theta iota kappa.", "Stable closing text here."])

        result = build_body_diff(self._doc(old), self._doc(new))

        assert "<del>Alpha beta gamma delta epsilon.</del>" in result.diff_html
        assert "<ins>Zeta eta theta iota kappa.</ins>" in result.diff_html
        assert '<span class="judgment-body__number"><del>1.</del></span>' in result.diff_html
        assert '<span class="judgment-body__number"><ins>1.</ins></span>' in result.diff_html
        assert "<ins>Alpha" not in result.diff_html
        assert "<del>Zeta" not in result.diff_html

    def test_single_word_change_stays_inline_not_at_paragraph_end(self):
        old = judgment_sections_html(
            ["For his first six months at St Mary's, the claimant was employed as a Senior Clinical Fellow."],
        )
        new = old.replace("six", "nine")

        diff = build_body_diff(self._doc(old), self._doc(new)).diff_html

        assert diff.index("<del>six</del>") < diff.index("<ins>nine</ins>")
        assert diff.index("<ins>nine</ins>") < diff.index("months at")

    def test_end_of_paragraph_replacement_stays_inline_inside_p(self):
        old = judgment_sections_html([(13, "The claim is barred by clause 9.1.")])
        new = judgment_sections_html([(13, "The claim is barred by clause 9.2.")])

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.diff_html.index("<del>9.1.</del>") < result.diff_html.index("<ins>9.2.</ins>")
        assert "</p>" in result.diff_html

    def test_start_and_end_markers_bracket_the_rendered_content(self):
        old = judgment_sections_html(["Para 1", "Para 2", "Para 3", "Old para 4", "Para 5", "Para 6", "Para 7"])
        new = judgment_sections_html(["Para 1", "Para 2", "Para 3", "New para 4", "Para 5", "Para 6", "Para 7"])

        diff_html = build_body_diff(self._doc(old), self._doc(new)).diff_html

        start = diff_html.index("merge-body-diff__marker--start")
        end = diff_html.index("merge-body-diff__marker--end")
        assert start < diff_html.index("Para 3") < end
        assert start < diff_html.index("Para 5") < end
        assert diff_html.index("merge-body-diff__ellipsis") < diff_html.index("Para 3")

    def test_reports_no_changes_when_only_wrapper_markup_differs(self):
        body = (
            '<section class="judgment-body"><section class="judgment-body__section">'
            '<span class="judgment-body__number">1.</span><div><p>Same paragraph.</p></div></section></section>'
        )
        target = f'<article data-version="old">{body}</article>'
        source = f'<article data-version="new">{body}</article>'

        result = build_body_diff(self._doc(target), self._doc(source))

        assert result == MergeBodyDiff(available=True, has_changes=False, diff_html="")

    def test_reports_no_changes_when_html_has_no_structured_blocks(self):
        result = build_body_diff(self._doc("Plain text only."), self._doc("Other plain text."))

        assert result == MergeBodyDiff(available=True, has_changes=False, diff_html="")

    def test_diffs_judgment_header_when_present(self):
        body_section = (
            '<section class="judgment-body"><section class="judgment-body__section">'
            '<span class="judgment-body__number">1.</span><div><p>Body text.</p></div></section></section>'
        )

        def with_header(title: str) -> str:
            return (
                f'<article class="judgment"><header class="judgment-header"><p>{title}</p></header>'
                f"{body_section}</article>"
            )

        old = with_header("Old title")
        new = with_header("New title")

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        assert "judgment-header" in result.diff_html
        assert result.diff_html.index("<del>Old</del>") < result.diff_html.index("<ins>New</ins>")
        assert "title" in result.diff_html

    def test_whole_paragraph_insert_highlights_inserted_block(self):
        old = judgment_sections_html(["Opening.", "Closing."])
        new = judgment_sections_html(["Opening.", "Inserted paragraph.", "Closing."])

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        assert "<ins>Inserted paragraph.</ins>" in result.diff_html
        assert '<span class="judgment-body__number"><ins>2.</ins></span>' in result.diff_html

    def test_uneven_replace_shows_leftover_inserted_paragraph(self):
        old = judgment_sections_html(["Shared opening.", "Removed closing."])
        new = judgment_sections_html(["Shared opening.", "Inserted first.", "Inserted second."])

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        assert "<del>Removed closing.</del>" in result.diff_html
        assert "<ins>Inserted first.</ins>" in result.diff_html
        assert "<ins>Inserted second.</ins>" in result.diff_html

    def test_separated_changes_insert_ellipsis_before_later_edit(self):
        unchanged_middle = ["Para 3", "Para 4", "Para 5", "Para 6", "Para 7"]
        old = judgment_sections_html(["Para 1", "Old para 2.", *unchanged_middle, "Old para 8.", "Para 9"])
        new = judgment_sections_html(["Para 1", "New para 2.", *unchanged_middle, "New para 8.", "Para 9"])

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        para_two_change = result.diff_html.index("para 2.")
        para_eight_change = result.diff_html.index("para 8.")
        between_changes = result.diff_html[para_two_change:para_eight_change]
        assert "<ins>New</ins>" in between_changes or "<del>Old</del>" in between_changes
        assert "merge-body-diff__ellipsis" in between_changes

    def test_multi_paragraph_section_diffs_via_content_div(self):
        section = (
            '<section class="judgment-body__section"><span class="judgment-body__number">1.</span>'
            "<div><p>Shared line.</p><p>Old second line.</p></div></section>"
        )
        old = f'<article class="judgment"><section class="judgment-body">{section}</section></article>'
        new_section = section.replace("Old second line.", "New second line.")
        new = f'<article class="judgment"><section class="judgment-body">{new_section}</section></article>'

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        assert result.diff_html.count("<div><div><p>Shared line.</p>") == 1
        assert result.diff_html.index("<del>Old</del>") < result.diff_html.index("<ins>New</ins>")
        assert "Shared line." in result.diff_html
        assert "<ins>Shared" not in result.diff_html

    def test_non_judgment_markup_falls_back_to_top_level_blocks(self):
        old = "<article><div><p>Old wrapper text.</p></div></article>"
        new = "<article><div><p>New wrapper text.</p></div></article>"

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        assert result.diff_html.index("<del>Old</del>") < result.diff_html.index("<ins>New</ins>")

    def test_block_text_does_not_invent_spaces_at_inline_boundaries(self):
        old = (
            '<article><section class="judgment-body"><section class="judgment-body__section">'
            "<div><p>not<b>withstanding</b> clause</p></div></section></section></article>"
        )
        new = (
            '<article><section class="judgment-body"><section class="judgment-body__section">'
            "<div><p>not withstanding clause</p></div></section></section></article>"
        )

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        assert "<ins>" in result.diff_html
        assert "<del>" in result.diff_html

    def test_added_paragraph_number_is_highlighted_when_text_unchanged(self):
        old = (
            '<article><section class="judgment-body"><section class="judgment-body__section">'
            "<div><p>Same text.</p></div></section></section></article>"
        )
        new = (
            '<article><section class="judgment-body"><section class="judgment-body__section">'
            '<span class="judgment-body__number">1.</span><div><p>Same text.</p></div></section></section></article>'
        )

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        assert "<ins>1.</ins>" in result.diff_html

    def test_light_edit_and_number_change_both_show(self):
        old = judgment_sections_html([(1, "Opening clause old.")])
        new = judgment_sections_html([(2, "Opening clause new.")])

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        assert result.diff_html.index("<del>1.</del>") < result.diff_html.index("<ins>2.</ins>")
        assert result.diff_html.index("<del>old.</del>") < result.diff_html.index("<ins>new.</ins>")

    def test_annex_sibling_after_body_is_included_in_diff(self):
        old = (
            '<article class="judgment"><section class="judgment-body"><section class="judgment-body__section">'
            '<span class="judgment-body__number">1.</span><div><p>Body.</p></div></section></section>'
            '<aside class="judgment-annex"><p>Old annex.</p></aside></article>'
        )
        new = (
            '<article class="judgment"><section class="judgment-body"><section class="judgment-body__section">'
            '<span class="judgment-body__number">1.</span><div><p>Body.</p></div></section></section>'
            '<aside class="judgment-annex"><p>New annex.</p></aside></article>'
        )

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.has_changes is True
        assert result.diff_html.index("<del>Old</del>") < result.diff_html.index("<ins>New</ins>")
        assert "judgment-annex" in result.diff_html

    def test_text_after_inline_markup_is_not_repeated(self):
        old = judgment_sections_html(["It was “<i>because of</i>” the characteristic, see paragraph 126 above."])
        new = judgment_sections_html(["It was “<i>because of</i>” the characteristic, see paragraph 162 above."])

        diff_html = build_body_diff(self._doc(old), self._doc(new)).diff_html

        assert diff_html.count("the characteristic") == 1
        assert diff_html.count("<del>126 above.</del>") == 1
        assert diff_html.count("<ins>162 above.</ins>") == 1

    def test_header_change_after_first_div_is_shown(self):
        def with_hearing_date(year: str) -> str:
            return (
                '<article class="judgment"><header class="judgment-header">'
                '<div class="judgment-header__neutral-citation">[2023] EAT 1</div>'
                f'<p class="judgment-header__pr-center">Hearing dates: 6-7 December {year}</p>'
                '</header><section class="judgment-body"><section class="judgment-body__section">'
                '<span class="judgment-body__number">1.</span><div><p>Body.</p></div></section></section></article>'
            )

        result = build_body_diff(self._doc(with_hearing_date("2021")), self._doc(with_hearing_date("2022")))

        assert result.has_changes is True
        assert "Hearing dates: 6-7 December <del>2021</del> <ins>2022</ins></p>" in result.diff_html

    def test_separate_inline_replacements_keep_deletion_first_without_reordering(self):
        old = judgment_sections_html(["one here and two there"])
        new = judgment_sections_html(["ONE here and TWO there"])
        diff = build_body_diff(self._doc(old), self._doc(new)).diff_html

        assert diff.index("<del>one</del>") < diff.index("<ins>ONE</ins>")
        assert diff.index("<del>two there</del>") < diff.index("<ins>TWO there</ins>")

    def test_fixture_multiple_inline_replacements_keeps_each_edit_in_place(self):
        old, new = self._fixture_pair("multiple_inline_replacements")
        result = build_body_diff(self._doc(old), self._doc(new))
        diff_html = result.diff_html

        assert result.has_changes is True
        assert diff_html.index("<del>The red</del>") < diff_html.index("<ins>The green</ins>")
        assert diff_html.index("<ins>The green</ins>") < diff_html.index("<del>van.</del>")
        assert diff_html.index("<del>van.</del>") < diff_html.index("<ins>bike.</ins>")

    def test_fixture_add_start_remove_end_does_not_swap_unrelated_edits(self):
        old, new = self._fixture_pair("add_start_remove_end")
        result = build_body_diff(self._doc(old), self._doc(new))
        diff_html = result.diff_html

        assert result.has_changes is True
        assert diff_html.index("<del>Keep</del>") < diff_html.index("<ins>Add</ins>")
        assert diff_html.index("<ins>Add</ins>") < diff_html.index("<del>remove.</del>")
        assert diff_html.index("<del>remove.</del>") < diff_html.index("<ins>keep.</ins>")

    def test_fixture_remove_start_add_end_shows_non_adjacent_word_changes(self):
        old, new = self._fixture_pair("remove_start_add_end")
        result = build_body_diff(self._doc(old), self._doc(new))
        diff_html = result.diff_html

        assert result.has_changes is True
        assert diff_html.index("<del>alpha</del>") < diff_html.index("beta gamma")
        assert diff_html.index("beta gamma") < diff_html.index("<ins>delta</ins>")

    def test_fixture_leading_angle_bracket_email_is_not_dropped_from_diff(self):
        old, new = self._fixture_pair("leading_angle_bracket_email")
        result = build_body_diff(self._doc(old), self._doc(new))
        diff_html = result.diff_html

        assert result.has_changes is True
        assert "user@example.com" in diff_html
        assert "other@example.com" in diff_html
        assert diff_html.index("<del>") < diff_html.index("<ins>")
        assert "wrote the" in diff_html

    def test_text_after_a_comment_is_compared(self):
        old = judgment_sections_html(["Before <!-- note --> after the comment, old ending."])
        new = judgment_sections_html(["Before <!-- note --> after the comment, new ending."])

        diff_html = build_body_diff(self._doc(old), self._doc(new)).diff_html

        assert "after the comment" in diff_html
        assert "note" not in diff_html
        assert diff_html.index("<del>old ending.</del>") < diff_html.index("<ins>new ending.</ins>")

    def test_comments_between_blocks_are_ignored(self):
        old = judgment_sections_html(["Old text."]).replace(
            '<section class="judgment-body">',
            '<!-- a --><section class="judgment-body">',
        )
        new = judgment_sections_html(["New text."]).replace(
            '<section class="judgment-body">',
            '<!-- a --><section class="judgment-body">',
        )

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.diff_html.index("<del>Old</del>") < result.diff_html.index("<ins>New</ins>")

    def test_finds_the_judgment_inside_a_wrapper(self):
        old = f"<div>{judgment_sections_html(['Old text.'])}</div>"
        new = f"<div>{judgment_sections_html(['New text.'])}</div>"

        result = build_body_diff(self._doc(old), self._doc(new))

        assert result.diff_html.index("<del>Old</del>") < result.diff_html.index("<ins>New</ins>")

    def test_inserted_table_highlights_every_cell(self):
        table = "<table><tr><th>Heading</th></tr><tr><td>Cell text</td><td><p>Paragraph cell</p></td></tr></table>"
        old = judgment_sections_html(["Opening."])
        new = old.replace("</section></section>", f"</section><section>{table}</section></section>")

        diff_html = build_body_diff(self._doc(old), self._doc(new)).diff_html

        assert "<th><ins>Heading</ins></th>" in diff_html
        assert "<td><ins>Cell text</ins></td>" in diff_html
        assert "<td><p><ins>Paragraph cell</ins></p></td>" in diff_html

    def test_header_with_changed_loose_text_is_diffed_as_a_whole(self):
        def header(text: str) -> str:
            return (
                '<article class="judgment"><header class="judgment-header">'
                f"<div>[2023] EAT 1</div>{text}</header></article>"
            )

        result = build_body_diff(self._doc(header("Hearing in 2021")), self._doc(header("Hearing in 2022")))

        assert result.has_changes is True
        assert "<del>2021</del>" in result.diff_html
        assert "<ins>2022</ins>" in result.diff_html

    def test_multi_paragraph_section_with_comment_is_diffed(self):
        def section(last: str) -> str:
            return (
                '<article class="judgment"><section class="judgment-body"><section class="judgment-body__section">'
                '<span class="judgment-body__number">1.</span>'
                f"<div><p>Shared line.</p><!-- note --><p>{last}</p></div></section></section></article>"
            )

        diff_html = build_body_diff(self._doc(section("Old line.")), self._doc(section("New line."))).diff_html

        assert "<del>Old line.</del>" in diff_html
        assert "<ins>New line.</ins>" in diff_html
        assert diff_html.index("<del>Old line.</del>") < diff_html.index("<ins>New line.</ins>")
        assert "note" not in diff_html
        assert "function" not in diff_html

    def test_edit_ending_a_later_paragraph_stays_inside_it(self):
        def section(ending: str) -> str:
            return (
                '<article class="judgment"><section class="judgment-body"><section class="judgment-body__section">'
                '<span class="judgment-body__number">1.</span>'
                f"<div><p>Shared line.</p><p>Ends with {ending}</p></div></section></section></article>"
            )

        diff_html = build_body_diff(self._doc(section("old.")), self._doc(section("new."))).diff_html

        assert "<p>Ends with <del>old.</del> <ins>new.</ins> </p>" in diff_html

    def test_edit_ending_a_nested_quotation_stays_inside_it(self):
        def section(ending: str) -> str:
            return (
                '<article class="judgment"><section class="judgment-body"><section class="judgment-body__section">'
                '<span class="judgment-body__number">6.</span><div><p>As the tribunal found:</p>'
                '<section class="judgment-body__nested-section"><div>'
                f"<p>“The claimant could work as a {ending}”</p>"
                "</div></section></div></section></section></article>"
            )

        diff_html = build_body_diff(
            self._doc(section("Senior Consultant.")),
            self._doc(section("Consultant.")),
        ).diff_html

        assert "work as a <del>Senior Consultant.”</del> <ins>Consultant.”</ins> </p>" in diff_html

    def test_words_removed_from_the_end_of_a_paragraph_stay_inside_it(self):
        def section(last: str) -> str:
            return (
                '<article class="judgment"><section class="judgment-body"><section class="judgment-body__section">'
                '<span class="judgment-body__number">1.</span>'
                f"<div><p>The appeal is allowed.</p><p>{last}</p></div></section></section></article>"
            )

        bold = build_body_diff(
            self._doc(section("The order is <b>varied</b> as set out in the schedule.")),
            self._doc(section("The order is <b>varied</b> as set out")),
        ).diff_html
        plain = build_body_diff(
            self._doc(section("The order of the tribunal is varied as set out in the schedule.")),
            self._doc(section("The order of the tribunal is varied as set out")),
        ).diff_html

        assert "<p>The order is <b>varied</b> as set out <del>in the schedule.</del></p>" in bold
        assert "<p>The order of the tribunal is varied as set out <del>in the schedule.</del></p>" in plain

    def test_line_break_in_a_multi_paragraph_section_is_shown(self):
        def section(last: str) -> str:
            return (
                '<article class="judgment"><section class="judgment-body"><section class="judgment-body__section">'
                '<span class="judgment-body__number">1.</span>'
                f"<div><p>Shared line.</p><p>{last}</p></div></section></section></article>"
            )

        assert build_body_diff(self._doc(section("First<br>second")), self._doc(section("First second"))).has_changes

    def test_line_break_replaced_by_a_space_is_shown(self):
        old = judgment_sections_html(["First line<br>second line"])
        new = judgment_sections_html(["First line second line"])

        assert build_body_diff(self._doc(old), self._doc(new)).has_changes is True

    def test_removed_paragraph_number_is_highlighted(self):
        def section(number: str, content: str) -> str:
            return (
                '<article class="judgment"><section class="judgment-body"><section class="judgment-body__section">'
                f"{number}{content}</section></section></article>"
            )

        number = '<span class="judgment-body__number">1.</span>'
        with_div = build_body_diff(
            self._doc(section(number, "<div><p>Same text.</p></div>")),
            self._doc(section("", "<div><p>Same text.</p></div>")),
        )
        without_div = build_body_diff(
            self._doc(section(number, "<p>Same text.</p>")),
            self._doc(section("", "<p>Same text.</p>")),
        )

        assert '<div><span class="judgment-body__number"><del>1.</del></span><p>Same text.</p></div>' in (
            with_div.diff_html
        )
        assert '<section class="judgment-body__section"><span class="judgment-body__number"><del>1.</del></span>' in (
            without_div.diff_html
        )

    def test_renumbering_replaces_styled_number_markup(self):
        def section(number: int) -> str:
            return (
                '<article class="judgment"><section class="judgment-body"><section class="judgment-body__section">'
                f'<span class="judgment-body__number"><span style="color:#000000">{number}.</span></span>'
                "<div><p>Same text.</p></div></section></section></article>"
            )

        diff_html = build_body_diff(self._doc(section(3)), self._doc(section(2))).diff_html

        assert '<span class="judgment-body__number"><del>3.</del><ins>2.</ins></span>' in diff_html

    def test_paragraph_between_two_changes_is_plain_context(self):
        old = judgment_sections_html(["Para 1", "Old para 2", "Para 3", "Old para 4", "Para 5"])
        new = judgment_sections_html(["Para 1", "New para 2", "Para 3", "New para 4", "Para 5"])

        diff_html = build_body_diff(self._doc(old), self._doc(new)).diff_html

        assert '<div class="merge-body-diff__block merge-body-diff__block--context"><section' in diff_html
        assert diff_html.count("merge-body-diff__block--context-before") == 1
        assert diff_html.count("merge-body-diff__block--context-after") == 1

    def test_warns_when_content_hash_changes_but_html_is_identical(self):
        html = judgment_sections_html(["Same rendered text."])
        target = self._doc(html, xml=self._akn("Text the HTML does not show."))
        source = self._doc(html, xml=self._akn("Changed text the HTML does not show."))

        with self.assertLogs("judgments.utils.merge_helpers", level="WARNING"):
            result = build_body_diff(target, source)

        assert result == MergeBodyDiff(available=True, has_changes=False, text_changed_without_diff=True)

    def test_warns_when_content_hash_changes_but_no_block_differs(self):
        target = self._doc(judgment_sections_html(["Same   text."]), xml=self._akn("Old"))
        source = self._doc(judgment_sections_html(["Same text."]), xml=self._akn("New"))

        result = build_body_diff(target, source)

        assert result.text_changed_without_diff is True
        assert result.has_changes is False

    def test_no_warning_when_content_hash_is_unchanged(self):
        html = judgment_sections_html(["Same text."])
        # Metadata and whitespace are not part of the content hash.
        target = self._doc(html, xml=self._akn("Same text.", meta="<proprietary>old</proprietary>"))
        source = self._doc(html, xml=self._akn("Same  text.", meta="<proprietary>new</proprietary>"))

        assert build_body_diff(target, source) == MergeBodyDiff(available=True, has_changes=False)

    def test_no_warning_when_the_diff_shows_the_change(self):
        target = self._doc(judgment_sections_html(["Old text."]), xml=self._akn("Old text."))
        source = self._doc(judgment_sections_html(["New text."]), xml=self._akn("New text."))

        result = build_body_diff(target, source)

        assert result.has_changes is True
        assert result.text_changed_without_diff is False

    def test_no_warning_when_a_content_hash_cannot_be_computed(self):
        html = judgment_sections_html(["Same text."])

        assert build_body_diff(self._doc(html), self._doc(html, xml=self._akn("Other"))) == MergeBodyDiff(
            available=True,
            has_changes=False,
        )
        assert build_body_diff(self._doc(html, xml="<not-xml"), self._doc(html, xml=self._akn("Other"))) == (
            MergeBodyDiff(available=True, has_changes=False)
        )


class TestSourceIsInSearchResults(TestCase):
    @patch("judgments.utils.merge_helpers.search_and_parse_response")
    @patch("judgments.utils.merge_helpers._search_parameters_from_filters")
    def test_probe_finds_the_source_document(self, mock_params, mock_search):
        mock_params.return_value = SearchParameters(query="case", page=3)
        mock_search.return_value = SimpleNamespace(results=[SimpleNamespace(uri="source/1")])

        assert is_source_in_search_results("source/1", Mock(search_filter="default")) is True

        probe = mock_search.call_args[0][1]
        assert probe.specific_keyword == "source/1"
        assert probe.page == 1
        assert probe.page_size == 1
        assert probe.query == "case"
        mock_params.assert_called_once()
        assert mock_params.call_args.kwargs["neutral_citation"] is False

    @patch("judgments.utils.merge_helpers.search_and_parse_response")
    @patch("judgments.utils.merge_helpers._search_parameters_from_filters")
    def test_probe_uses_neutral_citation_mode_for_ncn_filter(self, mock_params, mock_search):
        mock_params.return_value = SearchParameters()
        mock_search.return_value = SimpleNamespace(results=[])

        assert is_source_in_search_results("source/1", Mock(search_filter="ncn")) is False

        mock_params.assert_called_once()
        assert mock_params.call_args.kwargs["neutral_citation"] is True

    @patch("judgments.utils.merge_helpers.is_source_in_search_results")
    @patch("judgments.utils.merge_helpers.get_search_results_from_filters")
    def test_merge_search_leaves_total_unchanged_when_source_not_in_results(
        self,
        mock_search,
        mock_source_in_results,
    ):
        mock_search.return_value = {
            "documents": [SimpleNamespace(uri="other/1")],
            "total": 5,
            "paginator": {"current_page": 1},
        }
        mock_source_in_results.return_value = False

        _, _, adjusted_total = merge_target_search_results(Mock(page=1, search_filter="default"), "source/1")

        assert adjusted_total == 5
        mock_source_in_results.assert_called_once()


def _merged_target(*, is_published):
    merged_target = MagicMock(uri="target/1", is_published=is_published)
    merged_target.editing_session.return_value.__enter__.return_value = merged_target
    merged_target.editing_session.return_value.__exit__.return_value = False
    return merged_target


def _judgment(uri, name, **kwargs):
    return JudgmentFactory.build(
        uri=DocumentURIString(uri),
        body=DocumentBodyFactory.build(name=name),
        **kwargs,
    )


class TestMergeSearchResults(TestCase):
    @patch("judgments.utils.merge_helpers.get_search_results_from_filters")
    def test_total_and_pagination_exclude_the_source_document(self, mock_search):
        other = SimpleNamespace(uri="other/1")
        source = SimpleNamespace(uri="source/1")
        mock_search.return_value = {
            "documents": [source, other],
            "total": 2,
            "paginator": {"current_page": 1},
        }

        search_context, visible_documents, adjusted_total = merge_target_search_results(
            Mock(page=1, search_filter="default"),
            "source/1",
        )

        assert search_context == mock_search.return_value
        assert visible_documents == [other]
        assert adjusted_total == 1

    @patch("judgments.utils.merge_helpers.is_source_in_search_results")
    @patch("judgments.utils.merge_helpers.get_search_results_from_filters")
    def test_total_excludes_source_on_another_page(self, mock_search, mock_source_in_results):
        mock_search.return_value = {
            "documents": [SimpleNamespace(uri="other/1")],
            "total": 11,
            "paginator": {"current_page": 1},
        }
        mock_source_in_results.return_value = True

        _, visible_documents, adjusted_total = merge_target_search_results(
            Mock(page=1, search_filter="default"),
            "source/1",
        )

        assert len(visible_documents) == 1
        assert adjusted_total == 10


class TestDocumentMergeViews(TestCase):
    def setUp(self):
        self.editor = make_editor("merge-editor")
        self.reader = make_editor("merge-reader")
        self.reader.groups.clear()

    @patch("judgments.utils.view_helpers.api_client.document_exists")
    @patch("judgments.utils.view_helpers.api_client.get_document_type_from_uri")
    @patch("judgments.utils.view_helpers.get_document_by_uri_or_404")
    def test_success_page_links_to_the_updated_record(self, mock_get_document, document_type, document_exists):
        document_type.return_value = Judgment
        document_exists.return_value = None
        target = _judgment("target/1", "Updated record")
        mock_get_document.return_value = target

        self.client.force_login(self.editor)
        response = self.client.get(reverse("merge-document-success", kwargs={"document_uri": target.uri}))

        content = response.content.decode("utf-8")
        assert response.status_code == 200
        assert "Merge successful" in content
        assert "The incoming document has been merged into the existing record." in content
        assert "The existing record now contains the updated content." in content
        assert f'href="{reverse("full-text-html", kwargs={"document_uri": target.uri})}"' in content
        assert "judgment-metadata-panel" not in content

    @patch("judgments.utils.view_helpers.api_client.document_exists")
    @patch("judgments.utils.view_helpers.api_client.get_document_type_from_uri")
    @patch("judgments.utils.view_helpers.get_document_by_uri_or_404")
    def test_review_without_target_returns_not_found(self, mock_get_document, document_type, document_exists):
        document_type.return_value = Judgment
        document_exists.return_value = None
        mock_get_document.return_value = _judgment("source/1", "Source v Target")

        self.client.force_login(self.editor)
        response = self.client.get(reverse("merge-document-review", kwargs={"document_uri": "source/1"}))

        assert response.status_code == 404

    @patch("judgments.utils.view_helpers.api_client.document_exists")
    @patch("judgments.utils.view_helpers.api_client.get_document_type_from_uri")
    @patch("judgments.utils.view_helpers.get_document_by_uri_or_404")
    def test_search_rejects_invalid_publication_status(self, mock_get_document, document_type, document_exists):
        document_type.return_value = Judgment
        document_exists.return_value = None
        mock_get_document.return_value = _judgment("source/1", "Source v Target")

        self.client.force_login(self.editor)
        response = self.client.get(
            reverse("merge-document", kwargs={"document_uri": "source/1"}),
            {"publication_status": "not-a-status"},
        )

        assert response.status_code == 400

    @patch("judgments.utils.merge_helpers.get_search_results_from_filters")
    @patch("judgments.utils.view_helpers.api_client.document_exists")
    @patch("judgments.utils.view_helpers.api_client.get_document_type_from_uri")
    @patch("judgments.utils.view_helpers.get_document_by_uri_or_404")
    def test_search_offers_other_documents_as_targets(
        self,
        mock_get_document,
        document_type,
        document_exists,
        mock_search,
    ):
        document_type.return_value = Judgment
        document_exists.return_value = None
        source = _judgment("source/1", "Source v Target")
        mock_get_document.return_value = source
        other = SimpleNamespace(
            uri="other/1",
            name="Other v Case",
            neutral_citation="[2024] OTHER 1",
            court=SimpleNamespace(name="UKSC"),
            metadata=SimpleNamespace(
                submission_datetime=dt.datetime(2024, 1, 2, 3, 4),
                author="Ada",
                editor_status="New",
                consignment_reference="TDR-9",
                judges=SimpleNamespace(values=["Lady Justice Example"]),
            ),
            date=dt.date(2024, 1, 1),
        )
        same = SimpleNamespace(
            uri=source.uri,
            name="Source v Target",
            neutral_citation="[2024] SOURCE 1",
            court=SimpleNamespace(name="UKSC"),
            metadata=other.metadata,
        )
        mock_search.return_value = {
            "documents": [same, other],
            "total": 2,
            "total_count_postfix": "documents",
            "query": "Other",
            "search_filter": "default",
            "paginator": {
                "page_range": [1],
                "current_page": 1,
                "has_prev_page": False,
                "has_next_page": False,
            },
        }

        self.client.force_login(self.reader)
        response = self.client.get(reverse("merge-document", kwargs={"document_uri": source.uri}), {"query": "Other"})

        content = response.content.decode("utf-8")
        assert response.status_code == 200
        assert "Other v Case" in content
        assert "Compare" in content
        assert "Open document" in content
        assert "Lady Justice Example" in content
        assert "What happens when you merge?" in content
        assert "search-component--plain" in content
        assert "/source/1/merge/review?target=other%2F1" in content

    @patch("judgments.utils.merge_helpers.get_search_results_from_filters")
    @patch("judgments.utils.view_helpers.api_client.document_exists")
    @patch("judgments.utils.view_helpers.api_client.get_document_type_from_uri")
    @patch("judgments.utils.view_helpers.get_document_by_uri_or_404")
    def test_search_keeps_pagination_when_source_is_the_only_result_on_the_page(
        self,
        mock_get_document,
        document_type,
        document_exists,
        mock_search,
    ):
        document_type.return_value = Judgment
        document_exists.return_value = None
        source = _judgment("source/1", "Source v Target")
        mock_get_document.return_value = source
        mock_search.return_value = {
            "documents": [
                SimpleNamespace(
                    uri=source.uri,
                    name="Source v Target",
                    neutral_citation="[2024] SOURCE 1",
                    court=SimpleNamespace(name="UKSC"),
                    metadata=SimpleNamespace(
                        submission_datetime=dt.datetime(2024, 1, 2, 3, 4),
                        author="Ada",
                        editor_status="New",
                        consignment_reference="TDR-9",
                    ),
                ),
            ],
            "total": 11,
            "total_count_postfix": "documents",
            "query": "",
            "search_filter": "default",
            "paginator": {
                "page_range": [1, 2],
                "current_page": 1,
                "has_prev_page": False,
                "has_next_page": True,
            },
        }

        self.client.force_login(self.editor)
        response = self.client.get(reverse("merge-document", kwargs={"document_uri": source.uri}))

        content = response.content.decode("utf-8")
        assert response.status_code == 200
        assert "No merge targets on this page" in content
        assert "No other documents matched" not in content
        assert "Next" in content or "page=2" in content

    @patch("judgments.views.document_merge.build_merge_comparison")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    @patch("judgments.utils.view_helpers.api_client.document_exists")
    @patch("judgments.utils.view_helpers.api_client.get_document_type_from_uri")
    @patch("judgments.utils.view_helpers.get_document_by_uri_or_404")
    def test_review_shows_changes_and_hides_confirmation_when_merge_is_blocked(
        self,
        mock_source_document,
        document_type,
        document_exists,
        mock_target_document,
        mock_comparison,
    ):
        document_type.return_value = Judgment
        document_exists.return_value = None
        source = _judgment("source/1", "Source v Target", is_published=True)
        target = _judgment("target/1", "Kept v Document")
        merge_checks = Mock()
        merge_checks.check_can_merge_into.return_value = SuccessFailureMessageTuple(
            False,
            ["You cannot merge a document with itself"],
        )
        merge_property = patch.object(Judgment, "merge", merge_checks)
        merge_property.start()
        self.addCleanup(merge_property.stop)
        body_html = (
            '<article class="judgment"><section class="judgment-body">'
            '<section class="judgment-body__section"><span class="judgment-body__number">1.</span>'
            "<div><p>Shared body text.</p></div></section></section></article>"
        )
        source.content_as_html = Mock(return_value=body_html.replace("Shared body", "Incoming body"))
        target.content_as_html = Mock(return_value=body_html)
        mock_source_document.return_value = source
        mock_target_document.return_value = target
        mock_comparison.return_value = [
            MergeComparisonSection(
                title="Case metadata",
                rows=[
                    MergeComparisonRow(
                        label="Title",
                        current_values=["Kept v Document"],
                        incoming_values=["Source v Target"],
                        post_merge_values=["Source v Target"],
                        changed=True,
                    ),
                ],
            ),
        ]

        self.client.force_login(self.editor)
        response = self.client.get(
            reverse("merge-document-review", kwargs={"document_uri": source.uri}),
            {"target": target.uri},
        )

        content = response.content.decode("utf-8")
        assert response.status_code == 200
        self.assertContains(response, '<th scope="col">Existing record</th>', html=True)
        self.assertContains(response, '<th scope="col">Incoming document</th>', html=True)
        self.assertContains(response, '<th scope="col">Post-merge record</th>', html=True)
        assert "Changed?" in content
        self.assertContains(response, "Document metadata", html=True)
        self.assertContains(response, "Document text", html=True)
        assert "merge-body-diff" in content
        assert "<ins>Incoming</ins>" in content
        assert content.count("<table>") == 1
        assert "icon__circle-check" in content
        assert "merge-comparison-table__row--changed" in content
        self.assertContains(response, "<li>You cannot merge a document with itself</li>", html=True)
        assert 'aria-disabled="true"' in content
        assert 'title="These documents cannot be merged"' in content
        assert 'name="note"' not in content

        merge_checks.check_can_merge_into.return_value = SuccessFailureMessageTuple(True, [])
        allowed = self.client.get(
            reverse("merge-document-review", kwargs={"document_uri": source.uri}),
            {"target": target.uri},
        )
        allowed_content = allowed.content.decode("utf-8")
        assert 'name="note"' in allowed_content
        assert "aria-disabled" not in allowed_content
        assert "Merge documents" not in allowed_content
        assert "Choose a different document" not in allowed_content
        assert allowed_content.count("button--small") >= 2
        assert "Open the existing record" in allowed_content
        assert "icon__arrow-up-right-square" in allowed_content
        assert "Go back to review" not in allowed_content

        self.client.force_login(self.reader)
        reader_response = self.client.get(
            reverse("merge-document-review", kwargs={"document_uri": source.uri}),
            {"target": target.uri},
        )
        assert 'name="note"' in reader_response.content.decode("utf-8")
        assert 'aria-disabled="true"' in reader_response.content.decode("utf-8")

    @patch("judgments.views.document_merge.build_merge_comparison")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    @patch("judgments.utils.view_helpers.api_client.document_exists")
    @patch("judgments.utils.view_helpers.api_client.get_document_type_from_uri")
    @patch("judgments.utils.view_helpers.get_document_by_uri_or_404")
    def test_review_body_diff_uses_current_source_not_version_uri(
        self,
        mock_source_document,
        document_type,
        document_exists,
        mock_target_document,
        mock_comparison,
    ):
        document_type.return_value = Judgment
        document_exists.return_value = None
        source = _judgment("source/1", "Source", is_published=True)
        target = _judgment("target/1", "Target")
        merge_checks = Mock()
        merge_checks.check_can_merge_into.return_value = SuccessFailureMessageTuple(True, [])
        merge_property = patch.object(Judgment, "merge", merge_checks)
        merge_property.start()
        self.addCleanup(merge_property.stop)

        shared_section = (
            '<section class="judgment-body"><section class="judgment-body__section">'
            '<span class="judgment-body__number">1.</span><div><p>Target body.</p></div></section></section>'
        )
        target.content_as_html = Mock(return_value=f"<article>{shared_section}</article>")
        source.content_as_html = Mock(return_value=f"<article>{shared_section.replace('Target', 'Current')}</article>")
        version_document = _judgment("source/1/xmlversions/old", "Old version")
        version_document.content_as_html = Mock(
            return_value=f"<article>{shared_section.replace('Target', 'Historical')}</article>",
        )

        documents = {document.uri: document for document in (target, source, version_document)}
        mock_source_document.side_effect = documents.__getitem__
        mock_target_document.side_effect = documents.__getitem__
        mock_comparison.return_value = []

        self.client.force_login(self.editor)
        response = self.client.get(
            reverse("merge-document-review", kwargs={"document_uri": source.uri}),
            {"target": target.uri, "version_uri": version_document.uri},
        )

        content = response.content.decode("utf-8")
        assert response.status_code == 200
        self.assertContains(response, "<ins>Current</ins>", html=True)
        assert "Historical" not in content

    @patch("judgments.views.document_merge.build_merge_comparison")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    @patch("judgments.utils.view_helpers.api_client.document_exists")
    @patch("judgments.utils.view_helpers.api_client.get_document_type_from_uri")
    @patch("judgments.utils.view_helpers.get_document_by_uri_or_404")
    def test_review_warns_when_text_changed_but_comparison_is_empty(
        self,
        mock_source_document,
        document_type,
        document_exists,
        mock_target_document,
        mock_comparison,
    ):
        document_type.return_value = Judgment
        document_exists.return_value = None
        source = _judgment("source/1", "Source")
        target = _judgment("target/1", "Target")
        merge_checks = Mock()
        merge_checks.check_can_merge_into.return_value = SuccessFailureMessageTuple(True, [])
        merge_property = patch.object(Judgment, "merge", merge_checks)
        merge_property.start()
        self.addCleanup(merge_property.stop)
        mock_source_document.return_value = source
        mock_target_document.return_value = target
        mock_comparison.return_value = []
        unexplained_change = MergeBodyDiff(available=True, has_changes=False, text_changed_without_diff=True)

        self.client.force_login(self.editor)
        with patch("judgments.views.document_merge.build_body_diff", return_value=unexplained_change):
            response = self.client.get(
                reverse("merge-document-review", kwargs={"document_uri": source.uri}),
                {"target": target.uri},
            )

        content = response.content.decode("utf-8")
        assert response.status_code == 200
        assert "The document text has changed, but this comparison could not show where." in content
        assert "notification--warning" in content
        assert "No changes to the document text." not in content
        assert "Open the existing record" in content

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_editor_merge_uses_the_note_and_returns_to_success_page(self, mock_get_document, mock_invalidate_caches):
        source = Mock(uri="source/1")
        target = Mock(uri="target/1", is_published=False)
        source.merge_into.return_value = Mock(uri="target/1", is_published=False)
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(
            reverse("merge"),
            {"source_uri": source.uri, "target_uri": target.uri, "note": "Duplicate submission"},
        )

        assert response.status_code == 302
        assert response["Location"] == reverse("merge-document-success", kwargs={"document_uri": target.uri})
        source.merge_into.assert_called_once_with(
            DocumentURIString(target.uri),
            "Merged from source/1: Duplicate submission",
        )
        source.editing_session.assert_not_called()
        assert mock_invalidate_caches.call_args_list == [call(source.uri), call(target.uri)]
        assert list(get_messages(response.wsgi_request)) == []

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_merge_succeeds_when_cache_invalidation_fails(self, mock_get_document, mock_invalidate_caches):
        source = Mock(uri="source/1")
        target = Mock(uri="target/1", is_published=False)
        source.merge_into.return_value = Mock(uri="target/1", is_published=False)
        mock_invalidate_caches.side_effect = ClientError(
            {"Error": {"Code": "ServiceUnavailable", "Message": "CloudFront unavailable"}},
            "CreateInvalidation",
        )
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        assert response.status_code == 302
        assert response["Location"] == reverse("merge-document-success", kwargs={"document_uri": target.uri})
        message_texts = [message.message for message in get_messages(response.wsgi_request)]
        assert any("cache" in message.lower() for message in message_texts)

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_merge_failure_returns_to_review_without_invalidating_caches(
        self,
        mock_get_document,
        mock_invalidate_caches,
    ):
        source = Mock(uri="source/1")
        target = Mock(uri="target/1", is_published=False)
        source.merge_into.side_effect = DocumentMergeNotPossibleError(["This document has more than one version"])
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        assert response.status_code == 302
        assert response["Location"] == "/source/1/merge/review?target=target%2F1"
        mock_invalidate_caches.assert_not_called()

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_invalid_content_hash_returns_to_review(self, mock_get_document, mock_invalidate_caches):
        source = Mock(uri="source/1")
        target = Mock(uri="target/1", is_published=False)
        source.merge_into.side_effect = InvalidContentHashError("Hash mismatch")
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        assert response.status_code == 302
        assert response["Location"] == "/source/1/merge/review?target=target%2F1"
        mock_invalidate_caches.assert_not_called()
        assert [message.message for message in get_messages(response.wsgi_request)] == [
            "There was an error merging the documents: Hash mismatch",
        ]

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_locked_document_returns_to_review(self, mock_get_document, mock_invalidate_caches):
        source = Mock(uri="source/1")
        target = Mock(uri="target/1", is_published=False)
        source.merge_into.side_effect = MarklogicCheckoutConflictError("locked")
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        assert response.status_code == 302
        assert [message.message for message in get_messages(response.wsgi_request)] == [
            "These documents cannot be merged while one of them is locked.",
        ]
        mock_invalidate_caches.assert_not_called()

    @patch("judgments.views.document_merge.build_merge_comparison", new=Mock(return_value=[]))
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    @patch("judgments.utils.view_helpers.api_client.document_exists", new=Mock(return_value=None))
    @patch("judgments.utils.view_helpers.api_client.get_document_type_from_uri", new=Mock(return_value=Judgment))
    @patch("judgments.utils.view_helpers.get_document_by_uri_or_404")
    def test_review_blocks_unpublishable_source_for_published_target(
        self,
        mock_source_document,
        mock_target_document,
    ):
        source = _judgment("source/1", "Source v Target")
        source.validation_failure_messages = ["This judgment has no name"]
        merge_checks = Mock()
        merge_checks.check_can_merge_into.return_value = SuccessFailureMessageTuple(True, [])
        merge_property = patch.object(Judgment, "merge", merge_checks)
        merge_property.start()
        self.addCleanup(merge_property.stop)
        mock_source_document.return_value = source
        published_target = _judgment("target/pub", "Published v Document")
        published_target.is_published = True
        mock_target_document.return_value = published_target

        self.client.force_login(self.editor)
        blocked_content = self.client.get(
            reverse("merge-document-review", kwargs={"document_uri": source.uri}),
            {"target": published_target.uri},
        ).content.decode("utf-8")
        assert "This judgment has no name" in blocked_content
        assert 'name="note"' not in blocked_content

        source.validation_failure_messages = []
        allowed_content = self.client.get(
            reverse("merge-document-review", kwargs={"document_uri": source.uri}),
            {"target": published_target.uri},
        ).content.decode("utf-8")
        assert "This judgment has no name" not in allowed_content
        assert 'name="note"' in allowed_content

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_merge_into_published_target_blocks_unpublishable_source(self, mock_get_document, mock_invalidate_caches):
        source = Mock(uri="source/1", validation_failure_messages=["This judgment has no name"])
        target = Mock(uri="target/1", is_published=True)
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        assert response.status_code == 302
        assert response["Location"] == "/source/1/merge/review?target=target%2F1"
        source.merge_into.assert_not_called()
        mock_invalidate_caches.assert_not_called()
        assert [message.message for message in get_messages(response.wsgi_request)] == [
            "This judgment has no name",
        ]

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_merge_into_published_target_republishes_merged_document(self, mock_get_document, mock_invalidate_caches):
        source = Mock(uri="source/1", validation_failure_messages=[])
        target = Mock(uri="target/1", is_published=True)
        merged_target = _merged_target(is_published=True)
        source.merge_into.return_value = merged_target
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        assert response.status_code == 302
        assert response["Location"] == reverse("merge-document-success", kwargs={"document_uri": target.uri})
        merged_target.editing_session.assert_called_once()
        merged_target.publish.assert_called_once()
        assert mock_invalidate_caches.call_args_list == [call(source.uri), call(target.uri)]

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_merge_into_published_target_warns_if_republish_fails(self, mock_get_document, mock_invalidate_caches):
        source = Mock(uri="source/1", validation_failure_messages=[])
        target = Mock(uri="target/1", is_published=True)
        merged_target = _merged_target(is_published=True)
        merged_target.publish.side_effect = CannotPublishUnpublishableDocument("missing name")
        source.merge_into.return_value = merged_target
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        assert response.status_code == 302
        assert response["Location"] == reverse("merge-document-success", kwargs={"document_uri": target.uri})
        message_texts = [message.message for message in get_messages(response.wsgi_request)]
        assert any("republishing" in message.lower() for message in message_texts)

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_merge_republishes_when_target_was_published_after_review(self, mock_get_document, mock_invalidate_caches):
        source = Mock(uri="source/1", validation_failure_messages=[])
        target = Mock(uri="target/1", is_published=False)
        merged_target = _merged_target(is_published=True)
        source.merge_into.return_value = merged_target
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        merged_target.publish.assert_called_once()

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_merge_does_not_republish_when_target_was_unpublished_after_review(
        self,
        mock_get_document,
        mock_invalidate_caches,
    ):
        source = Mock(uri="source/1", validation_failure_messages=[])
        target = Mock(uri="target/1", is_published=True)
        merged_target = _merged_target(is_published=False)
        source.merge_into.return_value = merged_target
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        assert response["Location"] == reverse("merge-document-success", kwargs={"document_uri": target.uri})
        merged_target.editing_session.assert_not_called()
        merged_target.publish.assert_not_called()

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_merge_returns_to_review_when_eligibility_check_fails(self, mock_get_document, mock_invalidate_caches):
        source = Mock(uri="source/1")
        source.merge.check_can_merge_into.side_effect = MarklogicAPIError("MarkLogic unavailable")
        target = Mock(uri="target/1", is_published=True)
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        assert response.status_code == 302
        assert response["Location"] == "/source/1/merge/review?target=target%2F1"
        source.merge_into.assert_not_called()
        mock_invalidate_caches.assert_not_called()
        assert [message.message for message in get_messages(response.wsgi_request)] == [
            "There was an error merging the documents: MarkLogic unavailable",
        ]

    @patch("judgments.views.document_merge.invalidate_caches")
    @patch("judgments.views.document_merge.get_document_by_uri_or_404")
    def test_merge_warns_and_clears_caches_when_republish_hits_an_s3_error(
        self,
        mock_get_document,
        mock_invalidate_caches,
    ):
        source = Mock(uri="source/1", validation_failure_messages=[])
        target = Mock(uri="target/1", is_published=True)
        merged_target = _merged_target(is_published=True)
        merged_target.publish.side_effect = ClientError(
            {"Error": {"Code": "ServiceUnavailable", "Message": "S3 unavailable"}},
            "CopyObject",
        )
        source.merge_into.return_value = merged_target
        mock_get_document.side_effect = lambda uri: source if uri == source.uri else target

        self.client.force_login(self.editor)
        response = self.client.post(reverse("merge"), {"source_uri": source.uri, "target_uri": target.uri})

        assert response["Location"] == reverse("merge-document-success", kwargs={"document_uri": target.uri})
        message_texts = [message.message for message in get_messages(response.wsgi_request)]
        assert any("republishing" in message.lower() for message in message_texts)
        assert mock_invalidate_caches.call_args_list == [call(source.uri), call(target.uri)]
