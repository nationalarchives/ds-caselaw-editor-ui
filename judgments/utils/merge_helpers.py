import copy
import logging
import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from difflib import SequenceMatcher
from html import escape
from urllib.parse import urlencode

from caselawclient.client_helpers.search_helpers import search_and_parse_response
from caselawclient.content_hash import get_hash_from_document
from caselawclient.models.documents.metadata.base import MultipleMetadata
from caselawclient.models.documents.metadata.fields.unpacker import unpack_all_metadata_fields_from_etree
from caselawclient.models.documents.metadata.types.judges import judge_names_from_field_values
from django.urls import reverse
from lxml import etree
from lxml import html as lxml_html
from lxml.html.diff import htmldiff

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


def merge_button_label(target) -> str:
    if target.is_published:
        return "Merge and publish new version"
    if target.is_held:
        return "Merge and keep on hold"
    return "Merge and keep unpublished"


def merge_eligibility_messages(source, target) -> list[str]:
    validation = source.merge.check_can_merge_into(target)
    failure_messages = [] if validation.success else list(validation.messages)
    if target.is_published:
        failure_messages.extend(source.validation_failure_messages)
    return failure_messages


INGEST_PROPERTIES = (
    ("Submitter organisation", "source-organisation", None),
    ("Submitter name", "source-name", "source_name"),
    ("Submitter email", "source-email", "source_email"),
    ("TDR reference", "transfer-consignment-reference", "consignment_reference"),
    ("TDR received", "transfer-received-at", None),
)


logger = logging.getLogger(__name__)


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


@dataclass(frozen=True)
class MergeBodyDiff:
    available: bool
    has_changes: bool
    diff_html: str = ""
    # The documents' content hashes differ, but the comparison found no changes to show.
    text_changed_without_diff: bool = False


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


def _article_root(element: lxml_html.HtmlElement) -> lxml_html.HtmlElement:
    if element.tag == "article":
        return element
    article = element.find(".//article")
    return article if article is not None else element


def _extract_diff_blocks(raw_html: str) -> list[lxml_html.HtmlElement]:
    fragments = lxml_html.fragments_fromstring(raw_html)
    elements = [fragment for fragment in fragments if isinstance(fragment, lxml_html.HtmlElement)]

    blocks: list[lxml_html.HtmlElement] = []
    for element in elements:
        # Comments are not shown, and htmldiff garbles them, so drop them but keep the text that follows.
        etree.strip_elements(element, etree.Comment, etree.ProcessingInstruction, with_tail=False)
        root = _article_root(element)
        body = root.find("./section[@class='judgment-body']")
        if body is not None:
            for child in root:
                if child is body:
                    blocks.extend(body)
                else:
                    blocks.append(child)
        else:
            blocks.extend(list(element) or [element])
    return blocks


_REWRITE_SIMILARITY_THRESHOLD = 0.5

_JUDGMENT_WORD_DIFF_TAGS = frozenset(
    {
        "a",
        "abbr",
        "b",
        "br",
        "cite",
        "del",
        "em",
        "header",
        "i",
        "ins",
        "mark",
        "p",
        "s",
        "small",
        "span",
        "strong",
        "sub",
        "sup",
        "table",
        "tbody",
        "td",
        "th",
        "thead",
        "tr",
        "u",
    },
)


def _is_preserved_markup_tag(tag: str) -> bool:
    return tag in _JUDGMENT_WORD_DIFF_TAGS or tag.startswith("judgment-")


def _literal_unknown_element(element: lxml_html.HtmlElement) -> str:
    tag = element.tag
    if not list(element) and element.text is not None:
        # lxml stores pseudo-tags like <user@example.com> as an element with trailing text; omit a synthetic close tag
        return f"<{tag}>{element.text}"
    inner = _alignment_text(element)
    return f"<{tag}>{inner}</{tag}>"


def _alignment_text(element: lxml_html.HtmlElement) -> str:
    parts = [element.text or ""]
    for child in element:
        if _is_preserved_markup_tag(child.tag):
            parts.append(_alignment_text(child))
        else:
            parts.append(_literal_unknown_element(child))
        parts.append(child.tail or "")
    return "".join(parts)


def _serialize_for_word_diff(element: lxml_html.HtmlElement) -> str:
    parts = [escape(element.text or "")]
    for child in element:
        if _is_preserved_markup_tag(child.tag):
            # The tail is appended separately below, so leave it out here.
            parts.append(lxml_html.tostring(child, encoding="unicode", with_tail=False))
        else:
            parts.append(escape(_literal_unknown_element(child)))
        parts.append(escape(child.tail or ""))
    return "".join(parts)


def _block_text(element: lxml_html.HtmlElement) -> str:
    without_numbers = copy.deepcopy(element)
    for number in without_numbers.xpath(".//span[contains(@class, 'judgment-body__number')]"):
        number.drop_tree()
    return re.sub(r"\s+", " ", _alignment_text(without_numbers)).strip()


def _is_substantial_rewrite(old_el: lxml_html.HtmlElement, new_el: lxml_html.HtmlElement) -> bool:
    old_words = _block_text(old_el).split()
    new_words = _block_text(new_el).split()
    return SequenceMatcher(None, old_words, new_words).ratio() < _REWRITE_SIMILARITY_THRESHOLD


def _serialize_element(element: lxml_html.HtmlElement) -> str:
    return lxml_html.tostring(element, encoding="unicode")


def _wrap_children(parent: lxml_html.HtmlElement, tag: str) -> None:
    wrapper = lxml_html.Element(tag)
    wrapper.text = parent.text
    parent.text = None
    for child in list(parent):
        wrapper.append(child)
    parent.append(wrapper)


def _whole_block_diff(element: lxml_html.HtmlElement, tag: str) -> str:
    clone = copy.deepcopy(element)
    for number in clone.xpath(".//span[contains(@class, 'judgment-body__number')]"):
        _wrap_children(number, tag)
    paragraphs = list(clone.iter("p"))
    for paragraph in paragraphs or [clone]:
        _wrap_children(paragraph, tag)
    for cell in clone.iter("th", "td"):
        if not cell.findall(".//p"):
            _wrap_children(cell, tag)
    return _serialize_element(clone)


def _inner_html(element: lxml_html.HtmlElement) -> str:
    return _serialize_for_word_diff(element)


def _append_fragments(element: lxml_html.HtmlElement, raw_html: str) -> None:
    # lxml returns text before the first element as a leading string, and later text as element tails.
    for fragment in lxml_html.fragments_fromstring(raw_html):
        if isinstance(fragment, str):
            element.text = fragment
        else:
            element.append(fragment)


def _replace_inner_html(element: lxml_html.HtmlElement, raw_html: str) -> None:
    element.text = None
    for child in list(element):
        element.remove(child)
    _append_fragments(element, raw_html)


def _swap_ins_del_pair(
    parent: lxml_html.HtmlElement,
    ins_el: lxml_html.HtmlElement,
    del_el: lxml_html.HtmlElement,
) -> None:
    # htmldiff places <ins> before <del> and keeps following sentence text on del.tail; swap in place for
    # deletion-first display without moving the insertion to the end of the paragraph.
    ins_el.tail, del_el.tail = del_el.tail, ins_el.tail
    ins_index = list(parent).index(ins_el)
    parent.remove(ins_el)
    parent.remove(del_el)
    parent.insert(ins_index, del_el)
    parent.insert(ins_index + 1, ins_el)


def _end_of_content(element: lxml_html.HtmlElement) -> lxml_html.HtmlElement:
    """The element holding the end of this element's content: follow last children while only whitespace trails."""
    node = element
    while len(node) and node[-1].tag != "del" and not (node[-1].tail or "").strip():
        node = node[-1]
        if node.tag == "ins":
            break
    return node


def _pull_back_stranded_deletions(element: lxml_html.HtmlElement) -> None:
    # When an edit ends an element, htmldiff puts the <del> after that element's closing tag.
    # Move it back to the end of the element's content: just before a trailing <ins>, or after the last text.
    for child in list(element):
        _pull_back_stranded_deletions(child)

    for del_el in [child for child in element if child.tag == "del"]:
        previous = del_el.getprevious()
        if previous is None or previous.tag in {"ins", "del"} or (previous.tail or "").strip():
            continue
        target = _end_of_content(previous)
        previous.tail = (previous.tail or "") + (del_el.tail or "")
        element.remove(del_el)
        if target.tag == "ins":
            del_el.tail = " "
            ins_parent = target.getparent()
            ins_parent.insert(ins_parent.index(target), del_el)
        else:
            # Keep a space between the remaining text and the deletion.
            if len(target):
                target[-1].tail = _with_trailing_space(target[-1].tail)
            else:
                target.text = _with_trailing_space(target.text)
            del_el.tail = None
            target.append(del_el)


def _with_trailing_space(text: str | None) -> str:
    if not text:
        return ""
    return text if text[-1].isspace() else f"{text} "


def _is_wholly(element: lxml_html.HtmlElement, tag: str) -> bool:
    """Whether all of the element's content is a single <ins> or <del>, as htmldiff marks a whole paragraph."""
    return len(element) == 1 and element[0].tag == tag and not _has_loose_text(element)


def _swap_adjacent_ins_del(element: lxml_html.HtmlElement) -> None:
    for child in list(element):
        _swap_adjacent_ins_del(child)

    # Only swap direct-child pairs so nested edits inside another <ins>/<del> are not crossed.
    index = 0
    children = list(element)
    while index < len(children) - 1:
        current = children[index]
        nxt = children[index + 1]
        whole_elements = current.tag == nxt.tag and _is_wholly(current, "ins") and _is_wholly(nxt, "del")
        if (current.tag == "ins" and nxt.tag == "del") or whole_elements:
            _swap_ins_del_pair(element, current, nxt)
            children = list(element)
            continue
        index += 1


def _serialize_element_contents(element: lxml_html.HtmlElement) -> str:
    parts = [element.text or ""]
    parts.extend(_serialize_element(child) for child in element)
    return "".join(parts)


def _word_diff(old_html: str, new_html: str) -> str:
    # htmldiff emits each replacement as <ins> then <del>; we show deletions first, matching whole-paragraph diffs.
    diff_html = htmldiff(old_html, new_html)
    fragments = lxml_html.fragments_fromstring(diff_html)
    if len(fragments) == 1 and isinstance(fragments[0], lxml_html.HtmlElement):
        root = fragments[0]
        _pull_back_stranded_deletions(root)
        _swap_adjacent_ins_del(root)
        return _serialize_element(root)

    wrapper = lxml_html.Element("div")
    _append_fragments(wrapper, diff_html)
    _pull_back_stranded_deletions(wrapper)
    _swap_adjacent_ins_del(wrapper)
    return _serialize_element_contents(wrapper)


def _has_loose_text(element: lxml_html.HtmlElement) -> bool:
    """Whether the element has text of its own outside its child elements."""
    return any((text or "").strip() for text in [element.text, *(child.tail for child in element)])


def _sole_content_div(element: lxml_html.HtmlElement) -> lxml_html.HtmlElement | None:
    """The <div> holding a block's content, if the block is only that <div> and an optional paragraph number."""
    if _has_loose_text(element):
        return None
    content_div = None
    for child in list(element):
        if child.tag == "span" and "judgment-body__number" in (child.get("class") or ""):
            continue
        if child.tag != "div" or content_div is not None:
            return None
        content_div = child
    return content_div


def _sole_paragraph(content_div: lxml_html.HtmlElement) -> lxml_html.HtmlElement | None:
    children = list(content_div)
    if len(children) == 1 and children[0].tag == "p" and not _has_loose_text(content_div):
        return children[0]
    return None


def _has_edits(diff_html: str) -> bool:
    return "<ins>" in diff_html or "<del>" in diff_html


def _diff_matching_children(old_el: lxml_html.HtmlElement, new_el: lxml_html.HtmlElement) -> str | None:
    """Diff child by child when both blocks have the same child elements.

    Diffing the whole block lets htmldiff push a deletion at the end of one child
    (such as the last word of a header line) outside that child's closing tag.
    """
    old_children = list(old_el)
    new_children = list(new_el)
    if not new_children or [child.tag for child in old_children] != [child.tag for child in new_children]:
        return None
    loose_text = zip(
        [old_el.text, *(c.tail for c in old_children)],
        [new_el.text, *(c.tail for c in new_children)],
        strict=True,
    )
    if any((old or "").strip() != (new or "").strip() for old, new in loose_text):
        return None

    clone = copy.deepcopy(new_el)
    changed = False
    for old_child, new_child, clone_child in zip(old_children, new_children, list(clone), strict=True):
        if _block_text(old_child) == _block_text(new_child):
            continue
        _replace_inner_html(clone_child, _word_diff(_inner_html(old_child), _inner_html(new_child)))
        changed = True
    return _serialize_element(clone) if changed else None


def _diff_block_pair(old_el: lxml_html.HtmlElement, new_el: lxml_html.HtmlElement) -> tuple[str, bool]:
    # For a numbered section, diff inside its content <div>, or inside its single <p>,
    # so that <ins> and <del> never escape the paragraph.
    old_content = _sole_content_div(old_el)
    new_content = _sole_content_div(new_el)
    if old_content is not None and new_content is not None:
        clone = copy.deepcopy(new_el)
        clone_content = clone[list(new_el).index(new_content)]
        old_paragraph = _sole_paragraph(old_content)
        new_paragraph = _sole_paragraph(new_content)
        if old_paragraph is not None and new_paragraph is not None:
            diff_inner = _word_diff(_inner_html(old_paragraph), _inner_html(new_paragraph))
            if _has_edits(diff_inner):
                _replace_inner_html(clone_content[list(new_content).index(new_paragraph)], diff_inner)
                return _highlight_number_change(old_el, new_el, _serialize_element(clone), content_changed=True)
        else:
            diff_inner = _word_diff(_serialize_element(old_content), _serialize_element(new_content))
            if _has_edits(diff_inner):
                clone.replace(clone_content, lxml_html.fromstring(f"<div>{diff_inner}</div>"))
                return _highlight_number_change(old_el, new_el, _serialize_element(clone), content_changed=True)

    child_diff = _diff_matching_children(old_el, new_el)
    if child_diff is not None:
        return _highlight_number_change(old_el, new_el, child_diff, content_changed=True)

    diff_html = _word_diff(_serialize_element(old_el), _serialize_element(new_el))
    has_changes = _has_edits(diff_html)
    serialized = diff_html if has_changes else _serialize_element(new_el)
    return _highlight_number_change(old_el, new_el, serialized, content_changed=has_changes)


def _number_text(element: lxml_html.HtmlElement) -> str:
    numbers = element.xpath(".//span[contains(@class, 'judgment-body__number')]")
    return numbers[0].text_content().strip() if numbers else ""


def _highlight_number_change(
    old_el: lxml_html.HtmlElement,
    new_el: lxml_html.HtmlElement,
    block_html: str,
    *,
    content_changed: bool = False,
) -> tuple[str, bool]:
    old_number = _number_text(old_el)
    new_number = _number_text(new_el)
    if old_number == new_number:
        return block_html, content_changed

    parsed = [
        fragment
        for fragment in lxml_html.fragments_fromstring(block_html)
        if isinstance(fragment, lxml_html.HtmlElement)
    ]
    if len(parsed) != 1:
        return block_html, content_changed

    block_root = parsed[0]
    numbers = block_root.xpath(".//span[contains(@class, 'judgment-body__number')]")
    if numbers:
        number = numbers[0]
    else:
        number = lxml_html.Element("span", attrib={"class": "judgment-body__number"})
        content_div = block_root.find("./div")
        if content_div is not None:
            content_div.insert(0, number)
        else:
            block_root.insert(0, number)

    number.text = None
    for child in list(number):
        number.remove(child)
    if old_number:
        removed = lxml_html.Element("del")
        removed.text = old_number
        number.append(removed)
    if new_number:
        inserted = lxml_html.Element("ins")
        inserted.text = new_number
        number.append(inserted)

    return _serialize_element(block_root), True


def _equal_pair(old_el: lxml_html.HtmlElement, new_el: lxml_html.HtmlElement) -> tuple[str, bool]:
    return _highlight_number_change(old_el, new_el, _serialize_element(new_el))


def _replace_pair(old_el: lxml_html.HtmlElement, new_el: lxml_html.HtmlElement) -> list[tuple[str, bool]]:
    if _is_substantial_rewrite(old_el, new_el):
        return [(_whole_block_diff(old_el, "del"), True), (_whole_block_diff(new_el, "ins"), True)]
    return [_diff_block_pair(old_el, new_el)]


def _align_and_diff_blocks(
    old_blocks: list[lxml_html.HtmlElement],
    new_blocks: list[lxml_html.HtmlElement],
) -> list[tuple[str, bool]]:
    old_texts = [_block_text(block) for block in old_blocks]
    new_texts = [_block_text(block) for block in new_blocks]
    matcher = SequenceMatcher(None, old_texts, new_texts)

    result: list[tuple[str, bool]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            result.extend(_equal_pair(old_blocks[i1 + k], new_blocks[j1 + k]) for k in range(j2 - j1))
        elif tag == "delete":
            result.extend((_whole_block_diff(el, "del"), True) for el in old_blocks[i1:i2])
        elif tag == "insert":
            result.extend((_whole_block_diff(el, "ins"), True) for el in new_blocks[j1:j2])
        else:  # replace
            paired_count = min(i2 - i1, j2 - j1)
            for k in range(paired_count):
                result.extend(_replace_pair(old_blocks[i1 + k], new_blocks[j1 + k]))
            result.extend((_whole_block_diff(el, "del"), True) for el in old_blocks[i1 + paired_count : i2])
            result.extend((_whole_block_diff(el, "ins"), True) for el in new_blocks[j1 + paired_count : j2])
    return result


_ELLIPSIS_HTML = (
    '<div class="merge-body-diff__ellipsis">'
    '<span aria-hidden="true">…</span>'
    '<span class="govuk-visually-hidden">Unchanged content omitted</span>'
    "</div>"
)


def _render_contextual_diff(blocks: list[tuple[str, bool]]) -> str:
    changed_indices = {index for index, (_html, changed) in enumerate(blocks) if changed}
    parts: list[str] = []
    omitted_run = False

    for index, (block_html, changed) in enumerate(blocks):
        if changed:
            parts.append(f'<div class="merge-body-diff__block merge-body-diff__block--changed">{block_html}</div>')
            continue

        before_change = (index + 1) in changed_indices
        after_change = (index - 1) in changed_indices
        if before_change or after_change:
            if omitted_run:
                parts.append(_ELLIPSIS_HTML)
                omitted_run = False
            classes = ["merge-body-diff__block", "merge-body-diff__block--context"]
            if before_change and not after_change:
                classes.append("merge-body-diff__block--context-before")
            elif after_change and not before_change:
                classes.append("merge-body-diff__block--context-after")
            parts.append(f'<div class="{" ".join(classes)}">{block_html}</div>')
        else:
            omitted_run = True

    if omitted_run:
        parts.append(_ELLIPSIS_HTML)

    return (
        '<article class="judgment">'
        '<div class="merge-body-diff__marker merge-body-diff__marker--start">Start of document</div>'
        f'<section class="judgment-body">{"".join(parts)}</section>'
        '<div class="merge-body-diff__marker merge-body-diff__marker--end">End of document</div>'
        "</article>"
    )


def _content_hash(document) -> str | None:
    """Hash of the document's text outside its metadata, ignoring whitespace; None if it cannot be computed."""
    body = getattr(document, "body", None)
    xml = getattr(body, "content_as_xml", None)
    if not isinstance(xml, str) or not xml.strip():
        return None
    try:
        return get_hash_from_document(xml.encode("utf-8"))
    except Exception:
        logger.warning(
            "Could not compute the content hash of %s",
            getattr(document, "uri", "a document"),
            exc_info=True,
        )
        return None


def _no_diff_result(target, source) -> MergeBodyDiff:
    # Any change to a document's text changes its content hash. If the hashes differ but the comparison found
    # nothing, the comparison has missed something, so editors must check the documents themselves.
    target_hash = _content_hash(target)
    source_hash = _content_hash(source)
    if target_hash is None or source_hash is None or target_hash == source_hash:
        return MergeBodyDiff(available=True, has_changes=False)

    logger.warning(
        "Merge review found no text changes between %s and %s, but their content hashes differ",
        getattr(target, "uri", "the target"),
        getattr(source, "uri", "the source"),
    )
    return MergeBodyDiff(available=True, has_changes=False, text_changed_without_diff=True)


def build_body_diff(target, source, *, source_html: str | None = None) -> MergeBodyDiff:
    if getattr(target, "failed_to_parse", False) or getattr(source, "failed_to_parse", False):
        return MergeBodyDiff(available=False, has_changes=False)

    target_html = target.content_as_html()
    incoming_html = source_html if source_html is not None else source.content_as_html()
    if not target_html or not target_html.strip() or not incoming_html or not incoming_html.strip():
        return MergeBodyDiff(available=False, has_changes=False)

    if target_html.strip() == incoming_html.strip():
        return _no_diff_result(target, source)

    old_blocks = _extract_diff_blocks(target_html)
    new_blocks = _extract_diff_blocks(incoming_html)
    diffed_blocks = _align_and_diff_blocks(old_blocks, new_blocks)
    if not any(changed for _html, changed in diffed_blocks):
        return _no_diff_result(target, source)

    return MergeBodyDiff(
        available=True,
        has_changes=True,
        diff_html=_render_contextual_diff(diffed_blocks),
    )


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
