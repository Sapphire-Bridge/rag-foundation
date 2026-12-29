import logging
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from google.genai import types as sdk_types

from app.services.gemini_rag import GeminiRag
from app.genai import errors


class TestGeminiRag:
    """Test GeminiRag resilience and error handling."""

    def test_ask_retries_on_server_error(self):
        """Verify @retry decorator works for ask()."""
        with patch("app.services.gemini_rag.settings") as mock_settings:
            mock_settings.GEMINI_API_KEY = "test-key"
            mock_settings.GEMINI_HTTP_TIMEOUT_S = 60
            mock_settings.GEMINI_RETRY_ATTEMPTS = 3

            rag = GeminiRag(api_key="test-key")

            # Mock client to fail twice, then succeed
            mock_response = Mock(text="Success")
            with patch.object(rag.client.models, "generate_content") as mock_generate:
                mock_generate.side_effect = [
                    errors.ServerError("503 Service Unavailable"),
                    errors.ServerError("503 Service Unavailable"),
                    mock_response,
                ]

                # Should succeed after retries
                result = rag.ask(
                    contents="test", store_names=["store1"], metadata_filter=None, model="gemini-2.5-flash"
                )

                assert mock_generate.call_count == 3
                assert result == mock_response

    def test_extract_citations_handles_empty_response(self):
        """Ensure citation extraction doesn't crash on empty data."""
        # Empty candidates
        assert GeminiRag.extract_citations_from_response(Mock(candidates=[])) == []

    def test_extract_citations_handles_missing_metadata(self):
        """Ensure citation extraction handles missing grounding_metadata."""
        mock_resp = Mock(candidates=[Mock(grounding_metadata=None)])
        assert GeminiRag.extract_citations_from_response(mock_resp) == []

    def test_extract_citations_handles_missing_chunks(self):
        """Ensure citation extraction handles missing grounding_chunks."""
        mock_resp = Mock(candidates=[Mock(grounding_metadata=Mock(grounding_chunks=None))])
        assert GeminiRag.extract_citations_from_response(mock_resp) == []

    def test_extract_citations_returns_valid_structure(self):
        """Verify citation extraction with valid response."""
        mock_chunk = Mock(
            retrieved_context=Mock(
                uri="http://example.com", title="Test Doc", text="Snippet text", file_search_store="store1"
            ),
            web=None,
        )
        mock_resp = Mock(candidates=[Mock(grounding_metadata=Mock(grounding_chunks=[mock_chunk]))])

        citations = GeminiRag.extract_citations_from_response(mock_resp)

        assert len(citations) == 1
        assert citations[0]["source_type"] == "retrieved_context"
        assert citations[0]["uri"] == "http://example.com"
        assert citations[0]["title"] == "Test Doc"
        assert citations[0]["snippet"] == "Snippet text"
        assert citations[0]["store"] == "store1"

    @pytest.mark.parametrize(
        ("context", "store"),
        [
            ({"documentName": "fileSearchStores/b/documents/2"}, "fileSearchStores/b"),
            ({"documentName": "projects/p/documents/2"}, None),
            ({"uri": "fileSearchStores/b/documents/2"}, "fileSearchStores/b"),
            ({"uri": "https://host/v1beta/fileSearchStores%2Fb/documents/2"}, "fileSearchStores/b"),
            ({"uri": "gs://bucket/fileSearchStores.md"}, None),
            ({"documentName": "fileSearchStores/b/documents/2", "uri": "gs://bucket/a.md"}, "fileSearchStores/b"),
            (
                {"documentName": "fileSearchStores/b/documents/2", "uri": "fileSearchStores/b/documents/7"},
                "fileSearchStores/b",
            ),
            ({}, None),
        ],
    )
    def test_store_is_read_from_the_installed_sdk_type(self, context, store):
        """The real SDK drops unknown fields, so a hand-made double would hide a missing one."""
        chunk = {"retrievedContext": {"title": "policy.md", "text": "x", **context}}
        response = sdk_types.GenerateContentResponse.model_validate(
            {"candidates": [{"groundingMetadata": {"groundingChunks": [chunk]}}]}
        )

        assert [c["store"] for c in GeminiRag.extract_citations_from_response(response)] == [store]

    @pytest.mark.parametrize(
        "fields",
        [
            {"file_search_store": "fileSearchStores/a", "document_name": "fileSearchStores/b/documents/2"},
            {"document_name": "fileSearchStores/a/documents/1", "uri": "fileSearchStores/b/documents/2"},
            {"document_name": "fileSearchStores/a/documents/1", "title": "fileSearchStores/b/documents/2"},
            {
                "document_name": "fileSearchStores/a/documents/1",
                "uri": "https://h/v1/fileSearchStores%252Fb/documents/2",
            },
        ],
    )
    def test_conflicting_store_fields_match_no_store(self, fields):
        context = SimpleNamespace(**{"title": "t", "uri": None, "text": "x", **fields})
        chunk = SimpleNamespace(retrieved_context=context)
        response = SimpleNamespace(
            candidates=[SimpleNamespace(grounding_metadata=SimpleNamespace(grounding_chunks=[chunk]))]
        )

        store = GeminiRag.extract_citations_from_response(response)[0]["store"]

        assert store and store not in ("fileSearchStores/a", "fileSearchStores/b")

    def test_extract_citations_logs_warning_on_parsing_error(self, caplog):
        """Verify logging when citation parsing fails."""
        # Malformed response that will trigger AttributeError
        mock_resp = Mock(spec=[])  # No 'candidates' attribute

        with caplog.at_level("WARNING"):
            citations = GeminiRag.extract_citations_from_response(mock_resp)

        assert citations == []
        assert "Failed to extract citations" in caplog.text

    def test_new_stream_ids_returns_unique_ids(self):
        """Verify stream IDs are unique UUIDs."""
        id1, id2 = GeminiRag.new_stream_ids()

        assert isinstance(id1, str)
        assert isinstance(id2, str)
        assert id1 != id2
        assert len(id1) == 36  # UUID format
        assert len(id2) == 36

    def test_create_store_rest_fallback_sends_api_key_in_header_not_url(self, monkeypatch):
        fake_key = "AIzaSyFakeSecretForCreateStore"
        seen: dict[str, object] = {}

        class _Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"name": "fileSearchStores/store-123"}

        def fake_post(url, **kwargs):
            seen["url"] = url
            seen["headers"] = kwargs.get("headers")
            seen["json"] = kwargs.get("json")
            return _Response()

        monkeypatch.setattr("app.services.gemini_rag.httpx.post", fake_post)

        rag = GeminiRag(api_key=fake_key)
        rag.client = SimpleNamespace(
            file_search_stores=SimpleNamespace(create=Mock(side_effect=httpx.ReadTimeout("timeout")))
        )

        result = rag.create_store("Demo Store")

        assert result == "fileSearchStores/store-123"
        assert "key=" not in str(seen["url"])
        assert fake_key not in str(seen["url"])
        assert seen["headers"] == {"x-goog-api-key": fake_key}
        assert seen["json"] == {"displayName": "Demo Store"}

    def test_delete_store_rest_fallback_sends_api_key_in_header_not_url(self, monkeypatch):
        fake_key = "AIzaSyFakeSecretForDeleteStore"
        seen: dict[str, object] = {}

        class _Response:
            status_code = 204

        def fake_delete(url, **kwargs):
            seen["url"] = url
            seen["headers"] = kwargs.get("headers")
            return _Response()

        monkeypatch.setattr("app.services.gemini_rag.httpx.delete", fake_delete)

        rag = GeminiRag(api_key=fake_key)
        rag.client = SimpleNamespace(file_search_stores=SimpleNamespace(delete=None))

        rag.delete_store("fileSearchStores/store-123")

        assert str(seen["url"]).endswith("/v1beta/fileSearchStores/store-123")
        assert "key=" not in str(seen["url"])
        assert fake_key not in str(seen["url"])
        assert seen["headers"] == {"x-goog-api-key": fake_key}

    def test_op_status_sends_api_key_in_header_not_url(self, monkeypatch):
        fake_key = "AIzaSyFakeSecretForRegressionTest"
        seen: dict[str, object] = {}

        class _Response:
            content = b"{}"

            def raise_for_status(self):
                return None

            def json(self):
                return {"name": "operations/op-123", "done": True}

        def fake_get(url, **kwargs):
            seen["url"] = url
            seen["headers"] = kwargs.get("headers")
            return _Response()

        monkeypatch.setattr("app.services.gemini_rag.httpx.get", fake_get)

        rag = GeminiRag(api_key=fake_key)
        result = rag.op_status("operations/op-123")

        assert result["done"] is True
        assert "key=" not in str(seen["url"])
        assert fake_key not in str(seen["url"])
        assert seen["headers"] == {"x-goog-api-key": fake_key}

    def test_op_status_warning_does_not_log_api_key(self, monkeypatch, caplog):
        fake_key = "AIzaSyFakeSecretForLogRegression"

        def fake_get(url, **kwargs):
            request = httpx.Request("GET", str(url))
            response = httpx.Response(503, request=request)
            raise httpx.HTTPStatusError("provider unavailable", request=request, response=response)

        monkeypatch.setattr("app.services.gemini_rag.httpx.get", fake_get)

        rag = GeminiRag(api_key=fake_key)
        rag.client.operations.get = Mock(return_value=SimpleNamespace(name="operations/op-123", done=True, error=None))

        with caplog.at_level(logging.WARNING):
            result = rag.op_status("operations/op-123")

        assert result["done"] is True
        assert fake_key not in caplog.text
        assert "key=" not in caplog.text
