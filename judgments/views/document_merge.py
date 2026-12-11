from botocore.exceptions import BotoCoreError, ClientError
from caselawclient.errors import MarklogicAPIError, MarklogicCheckoutConflictError
from caselawclient.models.documents import DocumentURIString
from caselawclient.models.documents.exceptions import (
    CannotPublishUnpublishableDocument,
    DocumentMergeNotPossibleError,
)
from django.contrib import messages
from django.core.exceptions import BadRequest
from django.http import Http404, HttpResponseRedirect
from django.urls import reverse
from waffle import flag_is_active

from judgments.feature_flags import DOCUMENT_MERGE_FLAG
from judgments.utils.aws import invalidate_caches
from judgments.utils.document_list import (
    SAVED_VIEW_ALL,
    InvalidDocumentListFilterError,
    get_saved_view_preset,
)
from judgments.utils.merge_helpers import (
    build_merge_comparison,
    merge_annotation_message,
    merge_button_label,
    merge_eligibility_messages,
    merge_review_url,
    merge_target_search_results,
    search_result_judge_names,
)
from judgments.utils.paginator import paginator as build_paginator
from judgments.utils.permissions import editor_required
from judgments.utils.view_helpers import (
    DocumentView,
    get_document_by_uri_or_404,
    get_document_list_filters,
)
from judgments.views.paginated_view import PaginatedView


def _require_merge_flag(request):
    if not flag_is_active(request, DOCUMENT_MERGE_FLAG):
        raise Http404


def _invalidate_merge_caches(request, source_uri: str, target_uri: str) -> None:
    try:
        invalidate_caches(source_uri)
        invalidate_caches(target_uri)
    except (ClientError, BotoCoreError):
        messages.warning(
            request,
            "The merge completed but refreshing cached content failed. "
            "The target document may look stale until caches update.",
        )


class MergeDocumentSearchView(DocumentView, PaginatedView):
    template_engine = "jinja"
    template_name = "judgment/merge.jinja"

    def setup(self, request, *args, **kwargs):
        _require_merge_flag(request)
        super().setup(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["view"] = "merge_document"
        context["metadata_aside_judges_enabled"] = False

        try:
            filters = get_document_list_filters(
                self.request.GET,
                base_saved_view=get_saved_view_preset(SAVED_VIEW_ALL),
            )
        except InvalidDocumentListFilterError as exc:
            raise BadRequest(str(exc)) from exc

        search_context, visible_documents, adjusted_total = merge_target_search_results(
            filters,
            self.document.uri,
        )
        backend_total = search_context["total"]
        context.update(search_context)
        context["total"] = adjusted_total
        context["pagination_data"] = self.get_pagination_context(
            request=self.request,
            paginator=build_paginator(filters.page, backend_total),
        )
        context["merge_results"] = []
        for result in visible_documents:
            judge_names = search_result_judge_names(result)
            if judge_names is None:
                judge_names = get_document_by_uri_or_404(result.uri).metadata.judges.values
            context["merge_results"].append(
                {
                    "document": result,
                    "select_url": merge_review_url(self.document.uri, result.uri),
                    "judge_names": judge_names,
                },
            )
        return context


class MergeDocumentReviewView(DocumentView):
    template_engine = "jinja"
    template_name = "judgment/merge_review.jinja"

    def setup(self, request, *args, **kwargs):
        _require_merge_flag(request)
        super().setup(request, *args, **kwargs)
        target_uri = request.GET.get("target")
        if not target_uri:
            raise Http404
        self.target = get_document_by_uri_or_404(target_uri)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["view"] = "merge_document"
        context["metadata_aside_judges_enabled"] = False
        context["target"] = self.target
        context["target_title"] = self.target.metadata.title.value or "Untitled document"
        context["incoming_status"] = self.document.status
        context["post_merge_status"] = self.target.status
        context["comparison_sections"] = build_merge_comparison(self.target, self.document)

        failure_messages = merge_eligibility_messages(self.document, self.target)
        context["can_merge"] = not failure_messages
        context["merge_failure_messages"] = failure_messages
        context["merge_button_label"] = merge_button_label(self.target)
        return context


class MergeDocumentSuccessView(DocumentView):
    template_engine = "jinja"
    template_name = "judgment/merge_success.jinja"

    def setup(self, request, *args, **kwargs):
        _require_merge_flag(request)
        super().setup(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["view"] = "merge_document"
        context["metadata_aside_judges_enabled"] = False
        return context


def merge(request):
    _require_merge_flag(request)
    return _merge_documents(request)


@editor_required
def _merge_documents(request):
    source_uri = request.POST.get("source_uri") or ""
    target_uri = request.POST.get("target_uri") or ""
    source = get_document_by_uri_or_404(source_uri)
    target = get_document_by_uri_or_404(target_uri)
    message = merge_annotation_message(request.POST.get("note") or "", source.uri)
    review_url = merge_review_url(source.uri, target.uri)
    was_published = target.is_published

    eligibility_messages = merge_eligibility_messages(source, target)
    if eligibility_messages:
        for message_text in eligibility_messages:
            messages.error(request, message_text)
        return HttpResponseRedirect(review_url)

    try:
        # merge_into checks out both documents itself. Opening a session here would
        # merge the copy loaded before that checkout.
        merged_target = source.merge_into(DocumentURIString(target.uri), message)
    except DocumentMergeNotPossibleError as exc:
        for message_text in exc.messages:
            messages.error(request, message_text)
        return HttpResponseRedirect(review_url)
    except MarklogicCheckoutConflictError:
        messages.error(request, "These documents cannot be merged while one of them is locked.")
        return HttpResponseRedirect(review_url)
    except MarklogicAPIError as exc:
        messages.error(request, f"There was an error merging the documents: {exc}")
        return HttpResponseRedirect(review_url)

    if was_published:
        try:
            with merged_target.editing_session():
                merged_target.publish()
        except (CannotPublishUnpublishableDocument, MarklogicAPIError) as exc:
            messages.warning(
                request,
                f"The merge completed but republishing the target document failed: {exc}",
            )

    _invalidate_merge_caches(request, source.uri, target.uri)
    return HttpResponseRedirect(reverse("merge-document-success", kwargs={"document_uri": target.uri}))
