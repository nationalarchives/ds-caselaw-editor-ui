from unittest.mock import Mock, patch

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from editing import editing_order, record, tracking_editing_session
from factories import make_editor


class TestDocumentReparse(TestCase):
    def setUp(self):
        self.user = make_editor("user")

    @patch("judgments.views.document_reparse.get_document_by_uri_or_404")
    def test_document_reparse_success(self, mock_document):
        """Reparsing happens inside an editing session."""
        order = editing_order()
        document = Mock()
        document.uri = "test/4321/123"
        document.body.name = "Example"
        document.editing_session = tracking_editing_session(order)
        document.reparse.side_effect = record(order, "reparse", result=True)
        mock_document.return_value = document

        self.client.force_login(self.user)

        response = self.client.post(
            reverse("reparse"),
            data={
                "document_uri": document.uri,
            },
        )

        assert response.status_code == 302
        assert response["Location"] == reverse(
            "full-text-html",
            kwargs={"document_uri": document.uri},
        )
        assert order == ["editing_session", "reparse", "editing_session_end"]

        response_messages = list(get_messages(response.wsgi_request))
        assert len(response_messages) == 1
        assert response_messages[0].level_tag == "success"
        assert str(response_messages[0]) == "Reparsing requested for Example."

    @patch("judgments.views.document_reparse.get_document_by_uri_or_404")
    def test_document_reparse_fails_when_document_has_external_data(self, mock_document):
        order = editing_order()
        document = Mock()
        document.uri = "test/4321/123"
        document.body.name = "Example"
        document.body.has_external_data = True
        document.editing_session = tracking_editing_session(order)
        document.reparse.side_effect = record(order, "reparse", result=False)
        mock_document.return_value = document

        self.client.force_login(self.user)

        response = self.client.post(reverse("reparse"), data={"document_uri": document.uri})

        assert order == ["editing_session", "reparse", "editing_session_end"]
        response_messages = list(get_messages(response.wsgi_request))
        assert len(response_messages) == 1
        assert response_messages[0].level_tag == "error"
        assert str(response_messages[0]) == "Example cannot be reparsed because it contains external data."
        document.docx_exists.assert_not_called()

    @patch("judgments.views.document_reparse.get_document_by_uri_or_404")
    def test_document_reparse_fails_when_document_has_no_source_docx(self, mock_document):
        order = editing_order()
        document = Mock()
        document.uri = "test/4321/123"
        document.body.name = "Example"
        document.body.has_external_data = False
        document.editing_session = tracking_editing_session(order)
        document.reparse.side_effect = record(order, "reparse", result=False)
        document.docx_exists.return_value = False
        mock_document.return_value = document

        self.client.force_login(self.user)

        response = self.client.post(reverse("reparse"), data={"document_uri": document.uri})

        assert order == ["editing_session", "reparse", "editing_session_end"]
        response_messages = list(get_messages(response.wsgi_request))
        assert len(response_messages) == 1
        assert response_messages[0].level_tag == "error"
        assert str(response_messages[0]) == "Example cannot be reparsed because it does not have a source DOCX file."
        document.docx_exists.assert_called_once_with()

    @patch("judgments.views.document_reparse.get_document_by_uri_or_404")
    def test_document_reparse_fails_for_unknown_reason(self, mock_document):
        order = editing_order()
        document = Mock()
        document.uri = "test/4321/123"
        document.body.name = "Example"
        document.body.has_external_data = False
        document.editing_session = tracking_editing_session(order)
        document.reparse.side_effect = record(order, "reparse", result=False)
        document.docx_exists.return_value = True
        mock_document.return_value = document

        self.client.force_login(self.user)

        response = self.client.post(reverse("reparse"), data={"document_uri": document.uri})

        assert order == ["editing_session", "reparse", "editing_session_end"]
        response_messages = list(get_messages(response.wsgi_request))
        assert len(response_messages) == 1
        assert response_messages[0].level_tag == "error"
        assert str(response_messages[0]) == "Example cannot be reparsed for an unknown reason."
        document.docx_exists.assert_called_once_with()
