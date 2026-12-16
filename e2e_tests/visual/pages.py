from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class VisualPage:
    name: str
    path: str
    clip: dict[str, int] | None = None
    baseline_status: int = 200


VISUAL_PAGES = {
    page.name: page
    for page in (
        VisualPage("2fa_page", "/accounts/2fa/"),
        VisualPage("home_page", "/"),
        VisualPage(
            "judgment_page",
            "/eat/2023/1",
            clip={"x": 0, "y": 0, "width": 1920, "height": 1080},
        ),
        VisualPage("judgment_associated_documents_page", "/eat/2023/1/associated-documents"),
        VisualPage("judgment_identifiers_page", "/eat/2023/1/identifiers"),
        VisualPage("judgment_identifiers_add_page", "/eat/2023/1/identifiers/add"),
        VisualPage("judgment_history_page", "/eat/2023/1/history"),
        VisualPage("judgment_downloads_page", "/eat/2023/1/downloads"),
        VisualPage("judgment_upload_page", "/eat/2023/1/upload"),
        VisualPage("judgment_unpublished_upload_page", "/eat/2023/123/upload"),
        VisualPage("judgment_hold_page", "/eat/2023/1/hold"),
        VisualPage("judgment_delete_page", "/eat/2023/1/delete"),
        VisualPage("judgment_onhold_page", "/eat/2023/1/onhold"),
        VisualPage("judgment_publish_page", "/eat/2023/1/publish"),
        VisualPage("judgment_published_page", "/eat/2023/1/published"),
        VisualPage("judgment_unheld_page", "/eat/2023/1/unheld"),
        VisualPage("judgment_unhold_page", "/eat/2023/1/unhold"),
        VisualPage("judgment_unpublish_page", "/eat/2023/1/unpublish"),
        VisualPage("judgment_unpublished_page", "/eat/2023/1/unpublished"),
        VisualPage("judgment_uploaded_page", "/eat/2023/1/uploaded"),
        VisualPage("search_results_page", "/results?search_filter=default&query=Imperial"),
        VisualPage("judgment_merge_page", "/eat/2023/1/merge", baseline_status=404),
        VisualPage("judgment_merge_review_page", "/eat/2023/1/merge/review?target=eat/2023/124", baseline_status=404),
        VisualPage(
            "judgment_merge_review_valid_page",
            "/eat/2023/123/merge/review?target=eat/2023/124",
            baseline_status=404,
        ),
        VisualPage("judgment_merge_success_page", "/eat/2023/1/merge/success?target=eat/2023/124", baseline_status=404),
    )
}

BASELINE_PAGE_NAMES = tuple(name for name, page in VISUAL_PAGES.items() if page.baseline_status == 200)
