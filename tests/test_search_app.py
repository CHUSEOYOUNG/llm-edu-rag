from html.parser import HTMLParser
import json
import os
from pathlib import Path
import sys
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from search_app import (BusyError, SearchService, condition_audit, create_app,
                        assess_results, follow_up_query, keyword_rerank, keyword_terms,
                        ensure_date_support, focused_quantity_body, generation_sources,
                        local_information_request, matches_school_level,
                        representative_sections, run_server)
from rag import build_packet
from test_rag import answer as generated_answer, hit


def service(generator=None):
    retriever = Mock()
    retriever.config = {"model": "test-model", "index_text": "body"}
    retriever.chunks = [hit()]
    retriever.search.return_value = [hit()]
    return SearchService(
        retriever, generator=generator,
        generation_model="test-local-model" if generator else None,
    )


class SearchServiceTests(unittest.TestCase):
    def test_school_level_follow_up_reuses_the_previous_topic(self):
        previous = "초등학교 수업 한 시간은 몇 분인가요?"
        self.assertEqual(
            follow_up_query(previous, "그럼 중학교는?"),
            ("중학교 수업 한 시간은 몇 분인가요", True))
        self.assertEqual(
            follow_up_query(previous, "고등학교도?"),
            ("고등학교 수업 한 시간은 몇 분인가요", True))
        self.assertEqual(
            follow_up_query("초등학교와 중학교 수업은 몇 분인가요?", "그럼 고등학교는?"),
            ("고등학교 수업은 몇 분인가요", True))
        self.assertEqual(follow_up_query(None, "중학교는?"), ("중학교는?", False))

    def test_grade_only_follow_up_replaces_the_previous_grade(self):
        self.assertEqual(
            follow_up_query(
                "초등학교 3~4학년군 국어 수업 시수는 몇 시간이야?",
                "그럼 5~6학년은?",
            ),
            ("초등학교 5~6학년군 국어 수업 시수는 몇 시간이야", True),
        )

    def test_only_explicit_follow_up_language_reuses_the_previous_question(self):
        previous = "중학교 출결은 어떻게 처리하나요?"
        self.assertEqual(
            follow_up_query(previous, "그럼 지각은 어떻게 기록하나요?"),
            ("중학교 지각은 어떻게 기록하나요?", True))
        self.assertEqual(
            follow_up_query("초등학교 선택과목 뭐있는지 알려줘", "그럼 기본과목은?"),
            ("초등학교 기본과목은?", True))
        self.assertEqual(
            follow_up_query("초등학교 선택과목은 무엇인가요?", "그럼 중학교 기본과목은?"),
            ("중학교 기본과목은?", True))
        self.assertEqual(
            follow_up_query("학교폭력 조치는 언제 삭제되나요?", "그럼 언제부터인가요?"),
            ("학교폭력 조치는 언제 삭제되나요 언제부터인가요?", True))
        unrelated = "창의적 체험활동은 어떤 영역으로 구성되나요?"
        self.assertEqual(follow_up_query(previous, unrelated), (unrelated, False))

    def test_follow_up_search_uses_resolved_query_but_keeps_visible_question(self):
        search = service()
        result = search.search({
            "question": "그럼 중학교는?",
            "previous_question": "초등학교 수업 한 시간은 몇 분인가요?",
        })
        resolved = "중학교 수업 한 시간은 몇 분인가요"
        search.retriever.search.assert_called_once_with(resolved, 5)
        self.assertEqual(result["context"]["original_question"], "그럼 중학교는?")
        self.assertEqual(result["search_query"], resolved)
        self.assertEqual(result["context"]["search_query"], resolved)
        self.assertTrue(result["follow_up_applied"])

    def test_result_assessment_never_claims_answerability(self):
        self.assertEqual(assess_results("질문", []), {
            "level": "no_results", "answerability_verified": False,
            "reason": "no_results"})
        self.assertEqual(assess_results("질문", [{**hit(), "score": .7}]), {
            "level": "strong_candidate", "answerability_verified": False,
            "reason": "strong_similarity"})
        self.assertEqual(assess_results("질문", [{**hit(), "score": .59}]), {
            "level": "review_recommended", "answerability_verified": False,
            "reason": "low_similarity"})

    def test_local_school_information_is_reviewed_even_with_a_high_score(self):
        self.assertTrue(local_information_request("우리 학교 전학 신청 마감일은 언제인가요?"))
        self.assertTrue(local_information_request("이번 학기 학부모 상담 일정은 언제인가요?"))
        self.assertFalse(local_information_request("중학교 수업 시간은 몇 분인가요?"))
        self.assertEqual(
            assess_results("우리 학교 급식 메뉴", [{**hit(), "score": .9}]),
            {"level": "review_recommended", "answerability_verified": False,
             "reason": "local_information"})

    def test_short_keywords_prefer_matching_section_titles_over_dense_mentions(self):
        dense_first = hit("dense", body="정정 사례의 출결상황 입력 누락", path="자료의 정정")
        overview = hit("overview", body="수업일수와 결석일수를 입력한다.", path="8조 출결상황")
        middle = hit("middle", body="출결 처리 안내", path="8조 출결상황",
                     doc_id="2026 학교생활기록부 기재요령(중)_F_260227")
        self.assertEqual(keyword_terms("출결"), ["출결"])
        self.assertEqual(keyword_terms("중학교 출결"), ["중학교", "출결"])
        self.assertEqual(keyword_terms("출결은 어떻게 처리하나요?"), [])
        self.assertEqual(keyword_rerank("출결", [dense_first, overview])[0]["chunk_id"], "overview")
        self.assertEqual(keyword_rerank("중학교 출결", [overview, middle])[0]["chunk_id"], "middle")

    def test_short_keyword_search_expands_candidates_before_reranking(self):
        retriever = Mock()
        retriever.config = {"model": "test-model", "index_text": "body"}
        retriever.chunks = [hit(f"c{i}") for i in range(150)]
        retriever.search.return_value = [
            hit("dense", body="출결 입력 누락", path="자료의 정정"),
            hit("overview", body="결석일수 안내", path="8조 출결상황"),
        ]
        result = SearchService(retriever).search({"question": "출결", "top_k": 5})
        retriever.search.assert_called_once_with("출결", 100)
        self.assertEqual(result["context"]["sources"][0]["chunk_id"], "overview")

    def test_scope_heavy_search_combines_content_and_original_queries(self):
        retriever = Mock()
        retriever.config = {"model": "test-model", "index_text": "body"}
        retriever.chunks = [hit(f"c{i}") for i in range(120)]
        answer = hit("answer", body="1, 2학년의 교과는 국어와 수학이다.",
                     path="초등학교 1·2학년")
        scope = hit("scope", body="부칙", path="2028년 3월 1일 초등학교 1·2학년")
        fillers = [hit(f"f{i}") for i in range(99)]
        retriever.search.side_effect = [
            [answer, *fillers],
            [fillers[0], scope, *fillers[1:]],
        ]
        question = (
            "국가교육위원회 고시 제2026-1호에서, 2028년 3월 1일부터 "
            "초등학교 1·2학년에 적용하도록 정한 교과는 무엇인가요?"
        )
        result = SearchService(retriever).search({"question": question, "top_k": 5})
        self.assertEqual(retriever.search.call_count, 2)
        self.assertEqual(retriever.search.call_args_list[0].args[0],
                         "초등학교 1·2학년에 교과는 무엇인가요?")
        self.assertEqual(retriever.search.call_args_list[1].args[0], question)
        self.assertEqual(result["context"]["sources"][0]["chunk_id"], "answer")
        self.assertIn("scope", [source["chunk_id"] for source in result["context"]["sources"]])
        self.assertTrue(result["context"]["supplemental_query_applied"])

    def test_school_comparison_search_combines_school_specific_queries(self):
        retriever = Mock()
        retriever.config = {"model": "test-model", "index_text": "body"}
        retriever.chunks = [hit(f"c{i}") for i in range(8)]
        elementary = hit("elementary", body="수업은 40분이다.", path="2 초등학교")
        special = hit("special", body="야간 수업은 단축한다.", path="특수한 학교")
        middle = hit("middle", body="수업은 45분이다.", path="3 중학교")
        retriever.search.side_effect = [
            [elementary], [special, middle], [special],
        ]
        question = (
            "2022 개정 교육과정 기준으로 초등학교와 중학교의 "
            "수업 한 시간은 각각 몇 분이 원칙인가요?"
        )
        result = SearchService(retriever).search({"question": question, "top_k": 5})
        self.assertEqual([call.args[0] for call in retriever.search.call_args_list], [
            "초등학교 교육과정 수업 한 시간 몇 분",
            "중학교 교육과정 수업 한 시간 몇 분",
            question,
        ])
        self.assertEqual(
            {source["chunk_id"] for source in result["context"]["sources"]},
            {"elementary", "special", "middle"},
        )
        self.assertTrue(result["context"]["school_comparison_queries_applied"])

    def test_date_support_replaces_only_the_last_result(self):
        question = "2028년 3월 1일부터 적용되는 교과는 무엇인가요?"
        ranked = [hit("answer"), hit("second"), hit("third")]
        scope = hit("scope", path="2028년 3월 1일 시행")
        selected = ensure_date_support(question, ranked, [*ranked, scope], 3)
        self.assertEqual([item["chunk_id"] for item in selected],
                         ["answer", "second", "scope"])

    def test_date_question_keeps_content_and_scope_for_generation(self):
        question = "2028년 3월 1일부터 초등학교 교과는 무엇인가요?"
        sources = generation_sources(question, [
            hit("answer", body="초등학교 교과는 국어와 수학이다.",
                path="학교급별 교육과정 > 초등학교 > 편제"),
            hit("scope", body="부칙", path="다 2028년 3월 1일 초등학교 시행"),
        ], prefer_first=True)
        self.assertEqual({source["chunk_id"] for source in sources}, {"answer", "scope"})

    def test_school_filter_keeps_specific_and_explicit_general_material(self):
        elementary = hit("e", doc_id="2026 학교생활기록부 기재요령(초)_F_260219")
        middle = hit("m", doc_id="2026 학교생활기록부 기재요령(중)_F_260227")
        general_middle = hit("g", body="중학교 수업은 45분을 원칙으로 한다.", doc_id="교육과정 총론")
        unrelated_general = hit("x", body="공통 운영 안내", doc_id="교육과정 총론")
        self.assertTrue(matches_school_level(middle, "middle"))
        self.assertTrue(matches_school_level(general_middle, "middle"))
        self.assertFalse(matches_school_level(elementary, "middle"))
        self.assertFalse(matches_school_level(
            hit("cross", body="고등학교와 함께 보는 안내", doc_id=middle["doc_id"]), "high"))
        self.assertFalse(matches_school_level(unrelated_general, "middle"))

        retriever = Mock()
        retriever.config = {"model": "test-model", "index_text": "body"}
        retriever.chunks = [elementary, middle, general_middle, unrelated_general]
        retriever.search.return_value = retriever.chunks
        result = SearchService(retriever).search(
            {"question": "수업 시간", "top_k": 5, "school_level": "middle"})
        retriever.search.assert_called_once_with("수업 시간", 4)
        self.assertEqual([source["chunk_id"] for source in result["context"]["sources"]], ["m", "g"])
        self.assertEqual(result["school_level"], "middle")
        self.assertTrue(result["context"]["scope_filters_applied"])

    def test_search_preserves_original_question_and_never_generates(self):
        generator = Mock(side_effect=AssertionError("generation forbidden during search"))
        search = service(generator)
        question = "한글 한 글자는 몇 바이트인가요?"
        with patch("rag_generate.generate", side_effect=AssertionError("API forbidden")):
            result = search.search({"question": question, "top_k": 5})
        search.retriever.search.assert_called_once_with(question, 5)
        self.assertEqual(result["context"]["original_question"], question)
        self.assertFalse(result["generation_called"])
        self.assertIsNone(result["answer"])
        self.assertEqual(result["context"]["sources"][0]["body"], hit()["body"])
        generator.assert_not_called()

    def test_local_answer_reruns_retrieval_and_validates_literal_citations(self):
        generator = Mock(return_value=(generated_answer(), {
            "provider": "ollama_local", "model": "test-local-model"}))
        search = service(generator)
        result = search.answer({"question": "한글은 몇 바이트인가요?", "top_k": 5})
        self.assertEqual(result["status"], "draft_answer")
        self.assertEqual(result["answer"], "한글 한 글자는 3바이트입니다. [S1]")
        self.assertEqual(result["generation"]["provider"], "ollama_local")
        self.assertLessEqual(len(result["context"]["sources"]), 3)
        generator.assert_called_once()

    def test_quantity_generation_keeps_matching_complete_paragraph_only(self):
        body = """|구분|연간 수업 시간|\n|---|---|\n|합계|1,000시간|\n\n① 1시간의 수업은 40분을 원칙으로 한다.\n\n② 학교가 탄력적으로 운영할 수 있다."""
        focused = focused_quantity_body("초등학교 수업은 몇 분인가요?", body)
        self.assertEqual(focused, "① 1시간의 수업은 40분을 원칙으로 한다.")
        sources = generation_sources("초등학교 수업은 몇 분인가요?", [
            hit("answer", body=body, path="초등학교"),
            hit("other", body="수업일수는 190일이다."),
        ])
        self.assertEqual([source["chunk_id"] for source in sources], ["answer"])
        self.assertEqual(sources[0]["body"], focused)

    def test_quantity_generation_expands_a_relevant_table_to_its_parent_section(self):
        body = """|교과|1~3학년|\n|---|---|\n|국어|442|\n|수학|374|\n\n④ 정보는 68시간 이상 편성한다."""
        focused = focused_quantity_body(
            "중학교 국어 수업 시수는 3년 동안 몇 시간인가요?", body
        )
        self.assertIn("|국어|442|", focused)
        self.assertIn("정보는 68시간", focused)

    def test_table_question_with_korean_particle_keeps_the_full_table(self):
        body = """|교과|3~4학년|5~6학년|\n|---|---|---|\n|수학|272|272|\n\n⑤ 정보교육은 34시간 이상 편성한다."""
        focused = focused_quantity_body(
            "초등학교 3~4학년군 수학의 기준 수업 시수는 몇 시간인가요?", body
        )
        self.assertEqual(focused, body)

    def test_total_hours_question_keeps_table_and_period_note(self):
        body = """|구분|1~3학년|\n|---|---|\n|총 수업 시간 수|3,366|\n\n③ 총 수업 시간 수는 3년간의 최소 수업 시수다."""
        self.assertEqual(
            focused_quantity_body("중학교 3년간 최소 총 수업 시간은 몇 시간인가요?", body),
            body,
        )

    def test_quantity_generation_skips_wrong_school_scope(self):
        selected = generation_sources("중학교 수업은 몇 분인가요?", [
            hit("special", body="야간 수업은 40분으로 단축할 수 있다.", path="특수한 학교"),
            hit("middle", body="1시간 수업은 45분을 원칙으로 한다.", path="3 중학교"),
        ])
        self.assertEqual([source["chunk_id"] for source in selected], ["middle"])

    def test_non_quantity_generation_keeps_one_representative_complete_section(self):
        sources = [
            hit("first", body="첫 문단\n\n둘째 문단", path="19조 > 정정대장"),
            hit("duplicate", body="같은 항목의 다른 조각", path="19조 > 정정대장"),
            hit("rule", body="객관적인 증빙자료가 있는 경우에만 정정할 수 있다.", path="20조 증빙관리"),
        ]
        selected = generation_sources("출결 처리는 어떻게 하나요?", sources)
        self.assertEqual([source["chunk_id"] for source in selected], ["first"])
        self.assertEqual(selected[0]["body"], "첫 문단\n\n둘째 문단")

    def test_comparison_generation_keeps_two_sections(self):
        sources = [
            hit("elementary", path="초등학교 편제"),
            hit("middle", path="중학교 편제"),
        ]
        selected = generation_sources("초등학교와 중학교 과목 차이는?", sources)
        self.assertEqual([source["chunk_id"] for source in selected], ["elementary", "middle"])

    def test_comparison_generation_covers_scope_across_separate_sources(self):
        doc = "(2022 개정) 초·중등학교 교육과정"
        sources = [
            hit("unrelated", body="고등학교 수업은 50분이다.", path="4 고등학교", doc_id=doc),
            hit("elementary", body="1시간 수업은 40분이다.", path="2 초등학교", doc_id=doc),
            hit("middle", body="1시간 수업은 45분이다.", path="3 중학교", doc_id=doc),
        ]
        selected = generation_sources(
            "2022 개정 교육과정에서 초등학교와 중학교 수업은 각각 몇 분인가요?",
            sources,
        )
        self.assertEqual([source["chunk_id"] for source in selected],
                         ["elementary", "middle"])
        self.assertIn("40분", selected[0]["body"])
        self.assertIn("45분", selected[1]["body"])

    def test_planned_comparison_prefers_top_source_for_each_school(self):
        doc = "(2022 개정) 초·중등학교 교육과정"
        sources = [
            hit("elementary", body="자율·자치, 동아리, 진로", path="2 초등학교", doc_id=doc),
            hit("middle", body="자율·자치, 동아리, 진로", path="3 중학교", doc_id=doc),
            hit("misleading", body="초등학교 기록", path="중학교 내용으로 생략",
                doc_id="학교생활기록부 기재요령(초)"),
        ]
        selected = generation_sources(
            "2022 개정 교육과정에서 초등학교와 중학교 영역은?",
            sources,
            prefer_school_rank=True,
        )
        self.assertEqual([source["chunk_id"] for source in selected],
                         ["elementary", "middle"])

    def test_school_section_scope_beats_incidental_body_mentions(self):
        sources = [
            hit("attendance", body="초등학교 수업일수는 190일이다.",
                path="8조 출결상황", doc_id="기재요령(초)"),
            hit("curriculum", body="교과 시수는 20% 범위에서 증감할 수 있다.",
                path="2 초등학교 > 시간 배당 기준", doc_id="교육과정"),
        ]
        selected = generation_sources("초등학교 교과 수업시수를 줄일 수 있나요?", sources)
        self.assertEqual([source["chunk_id"] for source in selected], ["curriculum"])

    def test_general_correction_question_prefers_parent_rule_section(self):
        sources = [
            hit("form", path="19조 자료의 정정 > 2 정정대장 기재 및 관리방법"),
            hit("form-copy", path="19조 자료의 정정 > 2 정정대장 기재 및 관리방법"),
            hit("rule", path="19조 자료의 정정"),
        ]
        selected = representative_sections(
            "작년 생기부에 잘못 쓴 내용을 지금 고칠 수 있나요?", sources)
        self.assertEqual([source["chunk_id"] for source in selected], ["rule"])

    def test_named_subsection_keeps_specific_section(self):
        sources = [
            hit("form", path="19조 자료의 정정 > 2 정정대장 기재 및 관리방법"),
            hit("rule", path="19조 자료의 정정"),
        ]
        selected = representative_sections("정정대장 기재 방법을 알려주세요", sources)
        self.assertEqual([source["chunk_id"] for source in selected], ["form"])

    def test_local_answer_failure_does_not_change_retrieval_results(self):
        invalid = generated_answer()
        invalid["claims"][0]["evidence"][0]["quote"] = "원문에 없는 문장"
        search = service(Mock(return_value=(invalid, {})))
        generated = search.answer({"question": "한글은 몇 바이트인가요?"})
        self.assertEqual(generated["status"], "validation_failed")
        self.assertIsNone(generated["answer"])
        self.assertEqual(search.search({"question": "한글은 몇 바이트인가요?"})["status"],
                         "retrieved_only")

    def test_second_generation_waits_for_the_active_request(self):
        entered = threading.Event()
        release = threading.Event()
        calls = 0

        def generator(_packet):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                release.wait(timeout=1)
            return generated_answer(), {"provider": "test", "model": "test"}

        search = service(generator)
        outcomes = []
        first = threading.Thread(target=lambda: outcomes.append(search.answer({"question": "질문1"})))
        second = threading.Thread(target=lambda: outcomes.append(search.answer({"question": "질문2"})))
        first.start()
        self.assertTrue(entered.wait(timeout=1))
        second.start()
        time.sleep(.03)
        self.assertEqual(search.info()["generation_waiting"], 1)
        release.set()
        first.join(timeout=1)
        second.join(timeout=1)
        self.assertEqual([result["status"] for result in outcomes],
                         ["draft_answer", "draft_answer"])

    def test_generation_queue_has_a_bounded_wait(self):
        search = SearchService(service().retriever, generator=Mock(),
                               generation_model="test", generation_queue_timeout=.01)
        search.generation_lock.acquire()
        try:
            with self.assertRaises(BusyError):
                search.answer({"question": "질문"})
        finally:
            search.generation_lock.release()

    def test_invalid_payloads_never_reach_retrieval(self):
        search = service()
        for payload in (None, {}, [], {"question": ""}, {"question": "x"*4001},
                        {"question": "질문", "previous_question": ""},
                        {"question": "질문", "previous_question": "x"*4001},
                        {"question": "질문", "previous_question": 3},
                        {"question": "질문", "top_k": True}, {"question": "질문", "top_k": 21},
                        {"question": "질문", "top_k": 1.5}, {"question": "질문", "generate": True},
                        {"question": "질문", "school_level": "university"}):
            with self.subTest(payload=str(payload)[:40]):
                with self.assertRaises(ValueError): search.search(payload)
        search.retriever.search.assert_not_called()

    def test_simultaneous_model_use_is_rejected_and_lock_released_after_error(self):
        search = service()
        search.lock.acquire()
        try:
            with self.assertRaises(BusyError): search.search({"question": "질문"})
        finally:
            search.lock.release()
        search.retriever.search.side_effect = RuntimeError("model failed")
        with self.assertRaises(RuntimeError): search.search({"question": "질문"})
        self.assertFalse(search.lock.locked())

    def test_literal_scope_audit_distinguishes_body_path_and_filename(self):
        packet = build_packet("2028년 3월 1일 초등학교 교과는?", [
            hit(body="초등학교 교과 목록", path="", doc_id="2028년 3월 1일 문서")])
        audit = condition_audit(packet)
        self.assertEqual(audit[0]["sources"][0]["fields"], ["doc_id"])
        self.assertEqual(audit[0]["semantic_verdict"], "not_verified")
        self.assertEqual(audit[1]["sources"][0]["fields"], ["body"])

    def test_only_existing_local_pdf_gets_a_page_link(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "문서.pdf"
            source.write_bytes(b"%PDF-1.7 test")
            retriever = Mock()
            retriever.config = {"model": "test-model", "index_text": "body"}
            retriever.chunks = [{**hit(), "page_start": 7, "page_end": 8}]
            retriever.search.return_value = retriever.chunks
            search = SearchService(retriever, Path(temp))
            result = search.search({"question": "질문"})
            found = result["context"]["sources"][0]
            self.assertEqual((found["page_start"], found["page_end"]), (7, 8))
            self.assertEqual(found["source_url"], "/source/%EB%AC%B8%EC%84%9C.pdf#page=7")
            self.assertEqual(search.source_path("문서"), source.resolve())


class SearchHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service = service()
        cls.client_context = TestClient(create_app(cls.service))
        cls.client = cls.client_context.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client_context.__exit__(None, None, None)

    def request(self, method, path, body=None, headers=None):
        response = self.client.request(method, path, content=body, headers=headers or {})
        return response.status_code, response.headers, response.content

    def test_static_assets_and_info_are_served_without_external_resources(self):
        for path in ("/", "/app.css", "/app.css?v=20260901-3", "/presentation.js",
                     "/app.js", "/api/info"):
            with self.subTest(path=path):
                status, headers, body = self.request("GET", path)
                self.assertEqual(status, 200)
                self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertTrue(body)
        _, _, body = self.request("GET", "/api/info")
        self.assertFalse(json.loads(body)["generation_enabled"])

    def test_health_and_openapi_document_the_search_contract(self):
        response = self.client.get("/health")
        self.assertEqual(response.json(), {
            "status": "ok", "ready": True, "mode": "local_retrieval_only"})
        schema = self.client.get("/openapi.json").json()
        self.assertIn("/api/search", schema["paths"])
        self.assertIn("/api/answer", schema["paths"])
        self.assertIn("SearchRequest", schema["components"]["schemas"])
        request_schema = schema["components"]["schemas"]["SearchRequest"]
        self.assertEqual(request_schema["additionalProperties"], False)
        self.assertIn("previous_question", request_schema["properties"])
        docs = self.client.get("/docs")
        self.assertEqual(docs.status_code, 200)
        self.assertIn("cdn.jsdelivr.net", docs.headers["Content-Security-Policy"])

    def test_search_returns_full_source_and_no_generated_answer(self):
        status, _, body = self.request("POST", "/api/search", json.dumps({"question": "한글?"}),
                                       {"Content-Type": "application/json"})
        result = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(result["status"], "retrieved_only")
        self.assertEqual(result["context"]["sources"][0]["body"], hit()["body"])
        self.assertEqual(result["result_assessment"], {
            "level": "strong_candidate", "answerability_verified": False,
            "reason": "strong_similarity"})

    def test_answer_endpoint_is_explicit_and_returns_validated_answer(self):
        generator = Mock(return_value=(generated_answer(), {
            "provider": "ollama_local", "model": "test-local-model"}))
        with TestClient(create_app(service(generator))) as client:
            searched = client.post("/api/search", json={"question": "한글?"})
            generator.assert_not_called()
            answered = client.post("/api/answer", json={"question": "한글?"})
        self.assertEqual(searched.status_code, 200)
        self.assertEqual(answered.status_code, 200)
        self.assertEqual(answered.json()["status"], "draft_answer")
        generator.assert_called_once()

    def test_filesystem_paths_and_generation_routes_are_not_exposed(self):
        for method, path in (("GET", "/.env"), ("GET", "/../README.md"), ("GET", "/src/rag.py"),
                             ("POST", "/api/generate")):
            with self.subTest(path=path):
                self.assertEqual(self.request(method, path)[0], 404)

    def test_foreign_hosts_and_origins_are_rejected(self):
        for headers in ({"Host": "evil.example"}, {"Origin": "https://evil.example"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request("GET", "/api/info", headers=headers)[0], 403)

    def test_deployment_host_is_allowed_only_when_configured(self):
        info = {"Host": "search.example.run.app"}
        same_origin = {**info, "Origin": "https://search.example.run.app"}
        with patch.dict(os.environ, {"EDU_RAG_ALLOWED_HOSTS": " search.example.run.app ,"}):
            with TestClient(create_app(self.service)) as client:
                self.assertEqual(client.get("/api/info", headers=info).status_code, 200)
                self.assertEqual(client.get("/api/info", headers=same_origin).status_code, 200)
                for headers in ({"Host": "evil.example"},
                                {**info, "Origin": "https://evil.example"}):
                    with self.subTest(headers=headers):
                        self.assertEqual(client.get("/api/info", headers=headers).status_code, 403)
        self.assertEqual(self.request("GET", "/api/info", headers=info)[0], 403)

    def test_invalid_json_content_type_and_large_body_are_rejected(self):
        cases = [("not-json", {"Content-Type": "application/json"}, 400),
                 ("{}", {"Content-Type": "text/plain"}, 415),
                 ("x"*16385, {"Content-Type": "application/json"}, 413)]
        for body, headers, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(self.request("POST", "/api/search", body, headers)[0], expected)

    def test_request_schema_rejects_extra_and_coerced_fields(self):
        invalid = [
            {"question": "출결", "unknown": "field"},
            {"question": "출결", "top_k": True},
            {"question": "출결", "school_level": "university"},
            {"question": "출결", "previous_question": 3},
            {"question": "출결", "previous_question": ""},
        ]
        calls_before = self.service.retriever.search.call_count
        for payload in invalid:
            with self.subTest(payload=payload):
                response = self.client.post("/api/search", json=payload)
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.service.retriever.search.call_count, calls_before)

    def test_server_cannot_bind_public_interface(self):
        with self.assertRaises(ValueError):
            run_server(8765, host="0.0.0.0")


class SourcePdfHttpTests(unittest.TestCase):
    def test_whitelisted_pdf_is_served_and_other_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "문서.pdf"
            source.write_bytes(b"%PDF-1.7 local-source")
            retriever = Mock()
            retriever.config = {"model": "test-model", "index_text": "body"}
            retriever.chunks = [hit()]
            service_with_pdf = SearchService(retriever, Path(temp))
            with TestClient(create_app(service_with_pdf)) as client:
                response = client.get("/source/%EB%AC%B8%EC%84%9C.pdf")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Content-Type"], "application/pdf")
                self.assertEqual(response.content, source.read_bytes())

                response = client.get("/source/..%2F.env.pdf")
                self.assertEqual(response.status_code, 404)


class EducationPageTests(unittest.TestCase):
    def test_script_references_existing_elements_and_labels_avoid_developer_terms(self):
        class Page(HTMLParser):
            def __init__(self):
                super().__init__()
                self.ids = []
                self.text = []
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if 'id' in attrs:
                    self.ids.append(attrs['id'])
            def handle_data(self, data):
                self.text.append(data)
        root = Path(__file__).resolve().parents[1] / 'web'
        page = Page()
        page.feed((root/'index.html').read_text())
        script = (root/'app.js').read_text()
        ids = set(page.ids)
        self.assertEqual(len(ids), len(page.ids), 'duplicate element IDs')
        used = set(re.findall(r'\$\("([\w-]+)"\)', script))
        self.assertEqual(used - ids, set(), 'script references a removed element')
        visible = ' '.join(page.text)
        for term in ('청크', '근거', '유사도', '코퍼스', '컨텍스트', 'JSON', 'BGE-M3', 'EVIDENCE'):
            with self.subTest(term=term):
                self.assertNotIn(term, visible)
        self.assertIn('자동으로 작성한 답변이 아니에요', visible)
        self.assertIn('async function generateAnswer()', script)
        self.assertIn('if (shouldGenerateAnswer) await generateAnswer();', script)
        html = (root/'index.html').read_text()
        self.assertLess(html.index('id="recent-searches"'), html.index('class="intro"'))
        self.assertIn('id="conversation-history"', html)
        self.assertIn('class="history-delete"', html)
        self.assertIn('archiveCurrentConversation();', script)


if __name__ == "__main__":
    unittest.main()
