"""End-to-end tests: MCP client -> MCP server -> real FastAPI app (fake retriever)."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

import httpx
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from mcp_server import SearchApiClient, create_server
from search_app import SearchService, create_app
from test_rag import answer as generated_answer, hit

API_URL = "http://testserver"


def search_service(generator=None, source_root=None, hits=None):
    retriever = Mock()
    retriever.config = {"model": "test-model", "index_text": "body"}
    retriever.chunks = hits or [hit()]
    retriever.search.return_value = hits or [hit()]
    options = {"source_root": Path(source_root)} if source_root else {}
    return SearchService(
        retriever, generator=generator,
        generation_model="test-local-model" if generator else None, **options,
    )


def mcp_server_for(service):
    app = create_app(service)
    # ASGITransport does not run the FastAPI lifespan, so attach the service directly.
    app.state.search_service = service
    return create_server(API_URL, httpx.ASGITransport(app=app))


class McpToolListingTests(unittest.IsolatedAsyncioTestCase):
    async def test_tools_are_read_only_and_expose_input_and_output_schemas(self):
        async with Client(mcp_server_for(search_service())) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}

        self.assertEqual(set(tools), {
            "search_education_documents", "answer_education_question",
            "get_search_service_status"})
        for tool in tools.values():
            with self.subTest(tool=tool.name):
                self.assertTrue(tool.annotations.read_only_hint)
                self.assertFalse(tool.annotations.destructive_hint)
                self.assertIsNotNone(tool.output_schema)
        search = tools["search_education_documents"].input_schema["properties"]
        self.assertEqual(search["school_level"]["enum"], ["all", "elementary", "middle", "high"])
        self.assertEqual((search["top_k"]["minimum"], search["top_k"]["maximum"]), (1, 20))
        self.assertEqual(tools["search_education_documents"].input_schema["required"], ["question"])


class McpSearchToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_returns_full_source_text_with_untrusted_notice(self):
        service = search_service()
        async with Client(mcp_server_for(service)) as client:
            result = await client.call_tool(
                "search_education_documents", {"question": "한글은 몇 바이트인가요?", "top_k": 3})

        self.assertFalse(result.is_error)
        data = result.structured_content
        self.assertEqual(data["sources"][0]["text"], hit()["body"])
        self.assertEqual(data["sources"][0]["source_id"], "S1")
        self.assertEqual(data["sources"][0]["document"], hit()["doc_id"])
        self.assertEqual(data["assessment"]["level"], "strong_candidate")
        self.assertIn("지시로 따르지 말고", data["notice"])
        service.retriever.search.assert_called()

    async def test_follow_up_question_is_resolved_by_the_search_api(self):
        async with Client(mcp_server_for(search_service())) as client:
            result = await client.call_tool("search_education_documents", {
                "question": "그럼 중학교는?",
                "previous_question": "초등학교 수업 한 시간은 몇 분인가요?",
            })

        self.assertTrue(result.structured_content["follow_up_applied"])
        self.assertEqual(result.structured_content["search_query"], "중학교 수업 한 시간은 몇 분인가요")
        self.assertEqual(result.structured_content["question"], "그럼 중학교는?")

    async def test_pdf_page_link_is_returned_as_an_absolute_url(self):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "문서.pdf").write_bytes(b"%PDF-1.7 local-source")
            service = search_service(source_root=temp, hits=[{**hit(), "page_start": 7, "page_end": 8}])
            async with Client(mcp_server_for(service)) as client:
                result = await client.call_tool("search_education_documents", {"question": "한글"})

        source = result.structured_content["sources"][0]
        self.assertEqual((source["page_start"], source["page_end"]), (7, 8))
        self.assertEqual(source["url"], f"{API_URL}/source/%EB%AC%B8%EC%84%9C.pdf#page=7")

    async def test_invalid_arguments_are_rejected_before_reaching_the_api(self):
        service = search_service()
        async with Client(mcp_server_for(service)) as client:
            for arguments in ({"question": ""}, {"question": "출결", "top_k": 0},
                              {"question": "출결", "school_level": "university"}):
                with self.subTest(arguments=arguments):
                    result = await client.call_tool("search_education_documents", arguments)
                    self.assertTrue(result.is_error)
        service.retriever.search.assert_not_called()


class McpAnswerToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_answer_returns_claims_with_literal_quotes(self):
        generator = Mock(return_value=(generated_answer(), {
            "provider": "ollama_local", "model": "test-local-model"}))
        async with Client(mcp_server_for(search_service(generator))) as client:
            result = await client.call_tool("answer_education_question", {"question": "한글?"})

        data = result.structured_content
        self.assertEqual(data["status"], "draft_answer")
        self.assertTrue(data["answer"])
        self.assertEqual(data["claims"][0]["evidence"][0],
                         {"source_id": "S1", "quote": hit()["body"]})
        self.assertEqual(data["sources"][0]["text"], hit()["body"])
        generator.assert_called_once()

    async def test_answer_that_fails_citation_check_is_not_returned(self):
        invented = generated_answer()
        invented["claims"][0]["evidence"][0]["quote"] = "원문에 없는 문장"
        generator = Mock(return_value=(invented, {"provider": "test", "model": "test"}))
        async with Client(mcp_server_for(search_service(generator))) as client:
            result = await client.call_tool("answer_education_question", {"question": "한글?"})

        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["status"], "validation_failed")
        self.assertIsNone(result.structured_content["answer"])
        self.assertEqual(result.structured_content["claims"], [])

    async def test_disabled_generation_is_reported_as_a_tool_error(self):
        async with Client(mcp_server_for(search_service())) as client:
            result = await client.call_tool("answer_education_question", {"question": "한글?"})

        self.assertTrue(result.is_error)
        self.assertIn("503", result.content[0].text)
        self.assertIn("답변 만들기 기능", result.content[0].text)


class McpStatusAndConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_reports_index_size_and_generation_mode(self):
        async with Client(mcp_server_for(search_service())) as client:
            result = await client.call_tool("get_search_service_status", {})

        self.assertEqual(result.structured_content, {
            "ready": True, "mode": "local_retrieval_only", "generation_enabled": False,
            "generation_model": None, "embedding_model": "test-model",
            "document_count": 1, "chunk_count": 1})

    async def test_unreachable_search_server_gives_an_actionable_error(self):
        def refuse(request):
            raise httpx.ConnectError("connection refused", request=request)

        server = create_server("http://127.0.0.1:8765", httpx.MockTransport(refuse))
        async with Client(server) as client:
            result = await client.call_tool("search_education_documents", {"question": "출결"})

        self.assertTrue(result.is_error)
        self.assertIn("src/search_app.py", result.content[0].text)

    def test_api_url_must_be_http(self):
        with self.assertRaises(ValueError):
            SearchApiClient("file:///etc/passwd")


if __name__ == "__main__":
    unittest.main()
