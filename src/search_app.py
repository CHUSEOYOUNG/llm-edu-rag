"""Loopback-only FastAPI education search with optional local answer generation.

Run: python src/search_app.py, then open http://127.0.0.1:8765.
"""

import argparse
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Literal
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from ollama_generate import DEFAULT_MODEL as DEFAULT_OLLAMA_MODEL
from ollama_generate import generate as generate_local
from query_planning import (interleave_rankings, school_comparison_queries,
                            supplemental_content_query)
from rag import (CONDITIONS, DATE, ROOT, DenseRetriever, answer_packet, build_packet, compact,
                 condition_quote_span, missing_dates)

WEB = ROOT / "web"
MAX_REQUEST_BYTES = 16384
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.css": ("app.css", "text/css; charset=utf-8"),
          "/presentation.js": ("presentation.js", "text/javascript; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8")}
SCHOOL_LEVELS = {
    "all": None,
    "elementary": ("(초)", "초등학교"),
    "middle": ("(중)", "중학교"),
    "high": ("(고)", "고등학교"),
}
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "testserver"}
# 배포 환경의 도메인은 코드에 넣지 않고 쉼표로 구분한 환경 변수로 추가한다.
ALLOWED_HOSTS_ENV = "EDU_RAG_ALLOWED_HOSTS"
STRONG_CANDIDATE_THRESHOLD = 0.61
LOCAL_INFORMATION = re.compile(
    r"(?:우리\s*학교|이\s*학교|재학\s*중인\s*학교).{0,30}"
    r"(?:급식|메뉴|축제|상담|일정|마감|교복|가격|시간표)"
    r"|(?:오늘|이번\s*(?:학기|주|달)|올해).{0,30}"
    r"(?:급식|메뉴|축제|상담|행사|일정|마감|발표)"
)
QUANTITY_QUESTION = re.compile(
    r"몇\s*(?P<unit>분|시간|일|주|개월|달|년|회|번|개|명|쪽|학점)"
)
COMPARISON_QUESTION = re.compile(r"(?:각각|비교|차이|모두|둘\s*다|[가-힣]+(?:와|과)\s+[가-힣]+)")
SCHOOL_CONDITION_MARKERS = {
    "초등학교": "(초)", "중학교": "(중)", "고등학교": "(고)",
}
SCHOOL_NAME = re.compile(r"초등학교|중학교|고등학교|초등|중등|고등")
SCHOOL_ONLY_FOLLOW_UP = re.compile(
    r"^\s*(?:(?:그럼|그러면|그렇다면)\s*)?"
    r"(?P<school>초등학교|중학교|고등학교|초등|중등|고등)"
    r"(?:은|는|도|의\s*경우)?\s*(?:요|인가요|어때요)?\s*[?？.!]*\s*$"
)
GRADE_ONLY_FOLLOW_UP = re.compile(
    r"^\s*(?:(?:그럼|그러면|그렇다면)\s*)?"
    r"(?P<grade>\d+(?:[·~∼〜-]\d+)?학년(?:군)?)"
    r"(?:은|는|도|의\s*경우)?\s*(?:요|인가요|어때요)?\s*[?？.!]*\s*$"
)
GRADE_NAME = re.compile(r"\d+(?:[·~∼〜-]\d+)?학년(?:군)?")
FOLLOW_UP_CUE = re.compile(
    r"^\s*(?:그럼|그러면|그렇다면|그건|그때|그\s*경우|그중(?:에)?|그것도)\s*"
)
FOLLOW_UP_TOPIC = re.compile(
    r"^\s*(?P<topic>[0-9A-Za-z가-힣·~∼〜\-\s]{2,40}?)(?:은|는|이|가|도)(?:\s|[?？.!]|$)"
)
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self' http://127.0.0.1:8080 http://localhost:8080; "
    "img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)
DOCS_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src https://cdn.jsdelivr.net; "
    "style-src https://cdn.jsdelivr.net; connect-src 'self'; img-src data: https:; "
    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)


class BusyError(RuntimeError):
    pass


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    question: str = Field(min_length=1, max_length=4000,
                          description="학교생활이나 교육과정에 관한 질문")
    top_k: int = Field(default=5, ge=1, le=20,
                       description="한 번에 받을 관련 내용 수")
    school_level: Literal["all", "elementary", "middle", "high"] = "all"
    previous_question: str | None = Field(
        default=None, min_length=1, max_length=4000,
        description="이어 묻는 질문을 해석할 때만 참고하는 직전 검색 질문")


class RetrieverInfo(BaseModel):
    mode: str
    generation_enabled: bool
    generation_model: str | None
    generation_busy: bool
    generation_waiting: int
    generation_queue_timeout_seconds: float
    model: str
    index_text: str
    short_keyword_rerank: bool
    chunk_count: int
    document_count: int


class HealthResponse(BaseModel):
    status: Literal["ok"]
    ready: Literal[True]
    mode: Literal["local_retrieval_only", "local_retrieval_and_generation"]


class ResultAssessment(BaseModel):
    level: Literal["strong_candidate", "review_recommended", "no_results"]
    answerability_verified: Literal[False]
    reason: Literal["strong_similarity", "low_similarity", "local_information", "no_results"]


class SearchResponse(BaseModel):
    status: Literal["retrieved_only"]
    answer: None
    generation_called: Literal[False]
    top_k: int
    retrieved_count: int
    context: dict[str, Any]
    search_query: str
    follow_up_applied: bool
    school_level: str
    missing_date_conditions: list[str]
    condition_audit: list[dict[str, Any]]
    result_assessment: ResultAssessment
    elapsed_ms: int
    retriever: RetrieverInfo


class ErrorResponse(BaseModel):
    error: str


class AnswerResponse(BaseModel):
    status: Literal[
        "draft_answer", "insufficient_evidence", "validation_failed", "generation_error"
    ]
    answer: str | None
    reason: str
    generation_called: bool
    claims: list[dict[str, Any]]
    scope_checks: list[dict[str, Any]]
    context: dict[str, Any]
    search_query: str
    follow_up_applied: bool
    school_level: str
    elapsed_ms: int
    generation: dict[str, Any] | None = None


def keyword_terms(question):
    """Return 1-3 visible terms only for short keyword-style searches."""
    stripped = question.strip()
    if len(stripped) > 30 or not re.fullmatch(r"[0-9A-Za-z가-힣·~∼〜\-\s]+", stripped):
        return []
    terms = [compact(term) for term in re.findall(r"[0-9A-Za-z가-힣]+", stripped)]
    return terms if 1 <= len(terms) <= 3 and all(len(term) >= 2 for term in terms) else []


def follow_up_query(previous_question, question):
    """Resolve a narrow one-turn follow-up without keeping server-side history."""
    if previous_question is None:
        return question, False

    school_only = SCHOOL_ONLY_FOLLOW_UP.fullmatch(question)
    grade_only = GRADE_ONLY_FOLLOW_UP.fullmatch(question)
    has_cue = FOLLOW_UP_CUE.match(question)
    if not school_only and not grade_only and not has_cue:
        return question, False

    previous = previous_question.strip().rstrip(" ?？.!\n\t")
    if grade_only:
        target = grade_only.group("grade")
        previous_grade = GRADE_NAME.search(previous)
        if previous_grade and previous_grade.group().endswith("학년군") and not target.endswith("학년군"):
            target += "군"
        resolved = GRADE_NAME.sub(target, previous, count=1)
        if resolved == previous:
            resolved = f"{previous} {target}"
    elif school_only:
        alias = school_only.group("school")
        target = {"초등": "초등학교", "중등": "중학교", "고등": "고등학교"}.get(alias, alias)
        seen = False

        def replace_school(_match):
            nonlocal seen
            if seen:
                return ""
            seen = True
            return target

        if SCHOOL_NAME.search(previous):
            resolved = SCHOOL_NAME.sub(replace_school, previous)
            resolved = re.sub(rf"{target}\s*(?:와|과|및|·|,)\s*", f"{target} ", resolved)
        else:
            resolved = f"{target} {previous}"
    else:
        tail = FOLLOW_UP_CUE.sub("", question, count=1).strip()
        if not tail:
            return question, False
        if FOLLOW_UP_TOPIC.match(tail):
            inherited = list(dict.fromkeys(
                match.group() for match in CONDITIONS.finditer(previous)
            ))
            if SCHOOL_NAME.search(tail):
                inherited = [condition for condition in inherited
                             if not SCHOOL_NAME.fullmatch(condition)]
            prefix = " ".join(condition for condition in inherited
                              if compact(condition) not in compact(tail))
            resolved = f"{prefix} {tail}" if prefix else tail
        else:
            resolved = f"{previous} {tail}"

    resolved = re.sub(r"\s+", " ", resolved).strip()
    return (resolved, True) if len(resolved) <= 4000 else (question, False)


def keyword_rerank(question, hits):
    """Prefer literal section/grade matches for short queries; keep Dense ties stable."""
    terms = keyword_terms(question)
    if not terms:
        return hits

    ranked = []
    for dense_rank, hit in enumerate(hits):
        path = compact(hit["path"])
        body = compact(hit["body"])
        doc = compact(hit["doc_id"])
        if "(초)" in hit["doc_id"]:
            doc += "초등학교"
        if "(중)" in hit["doc_id"]:
            doc += "중학교"
        if "(고)" in hit["doc_id"]:
            doc += "고등학교"
        path_hits = sum(term in path for term in terms)
        doc_hits = sum(term in doc for term in terms)
        body_hits = sum(term in body for term in terms)
        all_terms = all(term in path or term in doc or term in body for term in terms)
        ranked.append((hit, all_terms, path_hits, doc_hits, body_hits, dense_rank))

    if not any(item[1] for item in ranked):
        return hits
    ranked.sort(key=lambda item: (
        not item[1], -item[2], -item[3],
        item[0]["path"].count(">") if item[2] else 999,
        len(item[0]["path"]) if item[2] else 999,
        -item[4], item[5],
    ))
    return [item[0] for item in ranked]


def matches_school_level(hit, school_level):
    """Match a grade-specific document or an explicit grade mention in a general one."""
    markers = SCHOOL_LEVELS[school_level]
    if markers is None:
        return True
    document_marker, visible_name = markers
    specific_markers = tuple(level[0] for level in SCHOOL_LEVELS.values() if level)
    if any(marker in hit["doc_id"] for marker in specific_markers):
        return document_marker in hit["doc_id"]
    return compact(visible_name) in compact(
        " ".join((hit["doc_id"], hit["path"], hit["body"]))
    )


def condition_audit(packet):
    """Literal occurrences only, never semantic applicability judgments."""
    return [{"condition": condition, "semantic_verdict": "not_verified", "sources": [
        {"source_id": source["source_id"],
         "fields": [field for field in ("body", "path", "doc_id")
                    if compact(condition) in compact(source[field])]}
        for source in packet["sources"]
    ]} for condition in packet["scope_conditions"]]


def ensure_date_support(question, hits, candidates, limit):
    """Keep an explicit date-bearing source alongside content results when possible."""
    selected = list(hits[:limit])
    if limit < 2:
        return selected
    dates = list(dict.fromkeys(match.group() for match in re.finditer(DATE, question)))
    for condition in dates:
        if any(condition_quote_span(condition, hit[field]) is not None
               for hit in selected for field in ("body", "path", "doc_id")):
            continue
        supporting = next((hit for hit in candidates
                           if hit["chunk_id"] not in {item["chunk_id"] for item in selected}
                           and any(condition_quote_span(condition, hit[field]) is not None
                                   for field in ("body", "path", "doc_id"))), None)
        if supporting is None:
            continue
        if len(selected) < limit:
            selected.append(supporting)
        else:
            selected[-1] = supporting
    return selected


def local_information_request(question):
    return bool(LOCAL_INFORMATION.search(compact(question)))


def assess_results(question, hits, threshold=STRONG_CANDIDATE_THRESHOLD):
    """Flag weak candidates without claiming that a question is unanswerable."""
    if not hits:
        level, reason = "no_results", "no_results"
    elif local_information_request(question):
        level, reason = "review_recommended", "local_information"
    elif max(float(hit["score"]) for hit in hits) >= threshold:
        level, reason = "strong_candidate", "strong_similarity"
    else:
        level, reason = "review_recommended", "low_similarity"
    return {"level": level, "answerability_verified": False, "reason": reason}


def focused_quantity_body(question, body):
    """Keep one complete paragraph that contains the requested numeric unit."""
    match = QUANTITY_QUESTION.search(question)
    if not match:
        return body
    unit = re.escape(match.group("unit"))
    numeric_unit = re.compile(rf"\d[\d,.]*(?:\s*[~∼〜-]\s*\d[\d,.]*)?\s*{unit}")
    blocks = [block.strip() for block in re.split(r"\n\s*\n", body) if block.strip()]
    table_question = re.search(
        r"(?:수업\s*시수|기준\s*수업|총\s*수업\s*시간|이수\s*학점)", question
    )
    if table_question and any("|" in block and re.search(r"\d", block) for block in blocks):
        # Row/column labels and the period note may live in different parts of the
        # same extracted table section. Keep the parent section intact.
        return body
    ignored = {"몇", "시간", "수업", "시수", "기준", "동안", "원칙", "인가요"}
    terms = {compact(term) for term in re.findall(r"[0-9A-Za-z가-힣·~∼〜-]+", question)
             if len(compact(term)) >= 2 and compact(term) not in ignored}
    def relevance(block):
        normalized = compact(block)
        return sum(term in normalized for term in terms)
    candidates = [block for block in blocks if numeric_unit.search(block) or (
        "|" in block and re.search(r"\d", block) and relevance(block)
    )]
    if not candidates:
        return None
    # A table often puts the unit in its heading rather than every numeric cell.
    # Prefer the block containing the requested row/column terms, then concise prose.
    candidates.sort(key=lambda block: (
        -relevance(block),
        block.count("\n|") + block.count("|\n"),
        len(block),
    ))
    chosen = candidates[0]
    # Search with the matching table, then give generation its surrounding notes.
    # Units and time spans are often stated once below the table rather than in cells.
    return body if "|" in chosen else chosen


def condition_support_quality(source, condition):
    """Prefer section-level school scope over incidental body mentions."""
    if condition in SCHOOL_CONDITION_MARKERS:
        if condition_quote_span(condition, source["path"]) is not None:
            return 3
        if SCHOOL_CONDITION_MARKERS[condition] in source["doc_id"]:
            return 2
        return 0
    for quality, field in ((3, "path"), (2, "body"), (1, "doc_id")):
        if condition_quote_span(condition, source[field]) is not None:
            return quality
    return 0


def representative_sections(question, sources):
    """Collapse sibling chunks and prefer a general rule unless the query names a subsection."""
    normalized_question = compact(question)
    groups = {}
    for rank, source in enumerate(sources):
        root = compact(source["path"].split(">", 1)[0])
        groups.setdefault(root, []).append((rank, source))

    representatives = []
    for candidates in groups.values():
        scored = []
        for rank, source in candidates:
            path_terms = [compact(term) for term in re.findall(
                r"[0-9A-Za-z가-힣]+", source["path"]
            ) if len(compact(term)) >= 2]
            overlap = sum(term in normalized_question for term in path_terms)
            depth = source["path"].count(">")
            scored.append((source, overlap, depth, len(source["path"]), rank))
        best_overlap = max(item[1] for item in scored)
        if best_overlap:
            scored.sort(key=lambda item: (-item[1], item[4]))
        else:
            scored.sort(key=lambda item: (item[2], item[3], item[4]))
        representatives.append((min(item[4] for item in scored), scored[0][0]))
    return [source for _, source in sorted(representatives)]


def generation_sources(question, sources, prefer_first=False, prefer_school_rank=False):
    """Build a small, citation-safe context for the CPU local model."""
    quantity = QUANTITY_QUESTION.search(question)
    comparison = COMPARISON_QUESTION.search(question)
    has_explicit_date = any(re.fullmatch(DATE, match.group())
                            for match in CONDITIONS.finditer(question))
    limit = 2 if comparison or has_explicit_date else 1
    candidates = sources if quantity or comparison else representative_sections(question, sources)
    conditions = list(dict.fromkeys(match.group() for match in CONDITIONS.finditer(question)))
    prepared = []
    for rank, source in enumerate(candidates):
        item = dict(source)
        focused = focused_quantity_body(question, item["body"])
        if quantity and focused is None:
            continue
        item["body"] = focused
        support = {condition: condition_support_quality(item, condition)
                   for condition in conditions}
        coverage = {condition for condition, quality in support.items() if quality}
        prepared.append((rank, item, coverage, support))

    selected, seen_paths, uncovered = [], set(), set(conditions)
    if prefer_school_rank:
        for school in (condition for condition in conditions
                       if condition in SCHOOL_CONDITION_MARKERS):
            choice = next((candidate for candidate in prepared
                           if candidate[3].get(school, 0) >= 2
                           and compact(candidate[1]["path"]) not in seen_paths), None)
            if choice is None:
                continue
            rank, item, coverage, _ = choice
            selected.append(item)
            seen_paths.add(compact(item["path"]))
            uncovered -= coverage
            prepared = [candidate for candidate in prepared if candidate[0] != rank]
            if len(selected) == limit:
                return selected
    if prefer_first and prepared:
        _, item, coverage, _ = prepared.pop(0)
        selected.append(item)
        seen_paths.add(compact(item["path"]))
        uncovered -= coverage
    while len(selected) < limit:
        choices = [candidate for candidate in prepared
                   if compact(candidate[1]["path"]) not in seen_paths]
        if not choices:
            break
        choices.sort(key=lambda candidate: (
            -sum(candidate[3][condition] for condition in candidate[2] & uncovered),
            -len(candidate[2] & uncovered), -sum(candidate[3].values()), candidate[0]
        ))
        rank, item, coverage, _ = choices[0]
        if conditions and not coverage & uncovered:
            break
        selected.append(item)
        seen_paths.add(compact(item["path"]))
        uncovered -= coverage
        prepared = [candidate for candidate in prepared if candidate[0] != rank]
        if conditions and not uncovered:
            break
    # Do not turn a retrieval result into an empty generation request. Missing
    # collective scope is rejected before generation by answer_packet.
    return selected or [dict(source) for source in sources[:limit]]


class SearchService:
    def __init__(self, retriever, source_root=ROOT / "data/raw", generator=None,
                 generation_model=None, generation_queue_timeout=20.0):
        if (type(generation_queue_timeout) not in (int, float)
                or generation_queue_timeout <= 0):
            raise ValueError("생성 대기 시간은 양수여야 합니다.")
        self.retriever = retriever
        self.lock = threading.Lock()
        self.generation_lock = threading.Lock()
        self.generation_state_lock = threading.Lock()
        self.generation_active = False
        self.generation_waiting = 0
        self.generation_queue_timeout = generation_queue_timeout
        self.generator = generator
        self.generation_model = generation_model if generator else None
        source_root = source_root.resolve()
        self.source_files = {}
        for doc_id in {chunk["doc_id"] for chunk in retriever.chunks}:
            candidate = (source_root / f"{doc_id}.pdf").resolve()
            if candidate.parent == source_root and candidate.is_file():
                self.source_files[doc_id] = candidate

    def source_path(self, doc_id):
        return self.source_files.get(doc_id)

    def add_source_links(self, packet):
        for source in packet["sources"]:
            page = source.get("page_start")
            if self.source_path(source["doc_id"]) and type(page) is int and page >= 1:
                source["source_url"] = f"/source/{quote(source['doc_id'], safe='')}.pdf#page={page}"

    def info(self):
        mode = "local_retrieval_and_generation" if self.generator else "local_retrieval_only"
        with self.generation_state_lock:
            generation_busy = self.generation_active
            generation_waiting = self.generation_waiting
        return {"mode": mode, "generation_enabled": bool(self.generator),
                "generation_model": self.generation_model,
                "generation_busy": generation_busy,
                "generation_waiting": generation_waiting,
                "generation_queue_timeout_seconds": self.generation_queue_timeout,
                "model": self.retriever.config["model"], "index_text": "body",
                "short_keyword_rerank": True,
                "chunk_count": len(self.retriever.chunks),
                "document_count": len({c["doc_id"] for c in self.retriever.chunks})}

    def search(self, payload):
        if not isinstance(payload, dict) or set(payload) - {
                "question", "top_k", "school_level", "previous_question"}:
            raise ValueError("입력한 검색 내용을 확인해 주세요.")
        question, k = payload.get("question"), payload.get("top_k", 5)
        school_level = payload.get("school_level", "all")
        previous_question = payload.get("previous_question")
        build_packet(question, [])
        if previous_question is not None:
            build_packet(previous_question, [])
        search_query, follow_up_applied = follow_up_query(previous_question, question)
        if type(k) is not int or not 1 <= k <= 20:
            raise ValueError("검색 개수는 1~20 사이의 정수여야 합니다.")
        if school_level not in SCHOOL_LEVELS:
            raise ValueError("학교급 선택을 확인해 주세요.")
        if not self.lock.acquire(blocking=False):
            raise BusyError("다른 내용을 찾고 있어요. 잠시 후 다시 시도해 주세요.")
        started = time.perf_counter()
        try:
            terms = keyword_terms(search_query)
            content_query = supplemental_content_query(search_query)
            comparison_queries = (school_comparison_queries(search_query)
                                  if school_level == "all" else [])
            if school_level != "all":
                candidate_k = len(self.retriever.chunks)
            else:
                expand = terms or content_query is not None or comparison_queries
                candidate_k = min(len(self.retriever.chunks), max(k, 100)) if expand else k
            if comparison_queries:
                school_groups = []
                for plan in comparison_queries:
                    ranking = self.retriever.search(plan["query"], len(self.retriever.chunks))
                    school_groups.append([
                        hit for hit in ranking
                        if matches_school_level(hit, plan["school_level"])
                    ])
                original_candidates = self.retriever.search(search_query, candidate_k)
                candidate_groups = [*school_groups, original_candidates]
                candidates = interleave_rankings(
                    candidate_groups, sum(len(group) for group in candidate_groups) or 1
                )
                hits = interleave_rankings(candidate_groups, k)
                retrieval_queries = [plan["query"] for plan in comparison_queries]
                retrieval_queries.append(search_query)
            elif content_query is None:
                candidates = self.retriever.search(search_query, candidate_k)
                candidates = [hit for hit in candidates
                              if matches_school_level(hit, school_level)]
                hits = keyword_rerank(search_query, candidates)[:k]
                retrieval_queries = [search_query]
            else:
                # The content query retrieves the requested fact; the original query
                # still contributes legal/date scope evidence and remains authoritative.
                content_candidates = self.retriever.search(content_query, candidate_k)
                original_candidates = self.retriever.search(search_query, candidate_k)
                candidate_groups = [[hit for hit in group
                                     if matches_school_level(hit, school_level)]
                                    for group in (content_candidates, original_candidates)]
                candidates = interleave_rankings(
                    candidate_groups, sum(len(group) for group in candidate_groups) or 1
                )
                hits = interleave_rankings(candidate_groups, k)
                hits = ensure_date_support(search_query, hits, candidates, k)
                retrieval_queries = [content_query, search_query]
            packet = build_packet(question, hits)
            packet["search_query"] = search_query
            packet["retrieval_queries"] = retrieval_queries
            packet["supplemental_query_applied"] = content_query is not None
            packet["school_comparison_queries_applied"] = bool(comparison_queries)
            packet["follow_up_applied"] = follow_up_applied
            packet["scope_filters_applied"] = school_level != "all"
            packet["school_level_filter"] = school_level
            self.add_source_links(packet)
        finally:
            self.lock.release()
        return {"status": "retrieved_only", "answer": None, "generation_called": False,
                "top_k": k, "retrieved_count": len(hits), "context": packet,
                "search_query": search_query, "follow_up_applied": follow_up_applied,
                "school_level": school_level,
                "missing_date_conditions": missing_dates(packet),
                "condition_audit": condition_audit(packet),
                "result_assessment": assess_results(search_query, hits),
                "elapsed_ms": round((time.perf_counter()-started)*1000),
                "retriever": self.info()}

    def acquire_generation(self):
        with self.generation_state_lock:
            self.generation_waiting += 1
        acquired = False
        try:
            acquired = self.generation_lock.acquire(timeout=self.generation_queue_timeout)
        finally:
            with self.generation_state_lock:
                self.generation_waiting -= 1
                if acquired:
                    self.generation_active = True
        return acquired

    def release_generation(self):
        with self.generation_state_lock:
            self.generation_active = False
        self.generation_lock.release()

    def answer(self, payload):
        if self.generator is None:
            raise BusyError("이 실행에서는 답변 만들기 기능이 준비되지 않았어요.")
        if not self.acquire_generation():
            raise BusyError("답변 요청이 많아 대기 시간이 길어졌어요. 잠시 후 다시 시도해 주세요.")
        started = time.perf_counter()
        try:
            found = self.search(payload)
            # Keep full paragraphs so citations remain literal while avoiding unrelated
            # table/section tokens that dominate CPU-only prompt evaluation.
            sources = generation_sources(
                found["search_query"], found["context"]["sources"],
                prefer_first=found["context"].get("supplemental_query_applied", False),
                prefer_school_rank=found["context"].get(
                    "school_comparison_queries_applied", False
                ),
            )
            packet = build_packet(
                found["search_query"], sources, max_context_chars=2500
            )
            packet["display_question"] = found["context"]["original_question"]
            packet["search_query"] = found["search_query"]
            packet["retrieval_queries"] = found["context"].get(
                "retrieval_queries", [found["search_query"]]
            )
            packet["supplemental_query_applied"] = found["context"].get(
                "supplemental_query_applied", False
            )
            packet["school_comparison_queries_applied"] = found["context"].get(
                "school_comparison_queries_applied", False
            )
            packet["follow_up_applied"] = found["follow_up_applied"]
            packet["scope_filters_applied"] = found["school_level"] != "all"
            packet["school_level_filter"] = found["school_level"]
            generated = answer_packet(packet, self.generator)
            self.add_source_links(packet)
        finally:
            self.release_generation()
        return {
            **generated,
            "answer": generated.get("answer"),
            "reason": generated.get("reason", ""),
            "claims": generated.get("claims", []),
            "scope_checks": generated.get("scope_checks", []),
            "generation": generated.get("generation"),
            "context": packet,
            "search_query": found["search_query"],
            "follow_up_applied": found["follow_up_applied"],
            "school_level": found["school_level"],
            "elapsed_ms": round((time.perf_counter() - started) * 1000),
        }


def allowed_hosts():
    extra = os.environ.get(ALLOWED_HOSTS_ENV, "")
    return ALLOWED_HOSTS | {host.strip().lower() for host in extra.split(",") if host.strip()}


def request_host(request):
    return request.headers.get("host", "").split(":", 1)[0].lower()


def add_security_headers(response, docs=False):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        DOCS_CONTENT_SECURITY_POLICY if docs else CONTENT_SECURITY_POLICY)
    return response


def create_app(service=None):
    @asynccontextmanager
    async def lifespan(app):
        model = os.environ.get("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
        local_generation = os.environ.get("OLLAMA_ENABLED", "1").lower() not in {
            "0", "false", "no"
        }
        if service is not None:
            app.state.search_service = service
        elif local_generation:
            app.state.search_service = SearchService(
                DenseRetriever(),
                generator=lambda packet: generate_local(packet, model=model),
                generation_model=model,
            )
        else:
            app.state.search_service = SearchService(DenseRetriever())
        yield
        app.state.search_service = None

    api = FastAPI(
        title="학교생활 교육 문서 검색 API",
        description="교육 문서에서 관련 원문과 PDF 페이지를 찾는 로컬 검색 API",
        version="1.0.0",
        lifespan=lifespan,
        redoc_url=None,
    )

    hosts = allowed_hosts()

    @api.middleware("http")
    async def local_security(request, call_next):
        host = request_host(request)
        if host not in hosts:
            response = JSONResponse(
                status_code=403, content={"error": "안내된 주소로 다시 접속해 주세요."})
            return add_security_headers(response)
        origin = request.headers.get("origin")
        # TLS를 끝내는 프록시 뒤에서는 브라우저 Origin이 https://로 온다.
        own_origins = {f"{scheme}://{request.headers.get('host', '')}" for scheme in ("http", "https")}
        if origin is not None and origin not in own_origins:
            response = JSONResponse(
                status_code=403, content={"error": "다른 사이트에서의 요청은 허용하지 않습니다."})
            return add_security_headers(response)
        if request.method == "POST" and request.url.path in ("/api/search", "/api/answer"):
            if request.headers.get("transfer-encoding"):
                response = JSONResponse(
                    status_code=400, content={"error": "검색 요청을 읽지 못했어요. 다시 시도해 주세요."})
                return add_security_headers(response)
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip()
            if content_type != "application/json":
                response = JSONResponse(
                    status_code=415,
                    content={"error": "검색 요청을 읽지 못했어요. 화면을 새로고침한 뒤 다시 시도해 주세요."})
                return add_security_headers(response)
            try:
                size = int(request.headers.get("content-length", "0"))
            except ValueError:
                size = 0
            if not 0 < size <= MAX_REQUEST_BYTES:
                response = JSONResponse(
                    status_code=413, content={"error": "요청 크기가 허용 범위를 벗어났습니다."})
                return add_security_headers(response)
        response = await call_next(request)
        return add_security_headers(response, request.url.path == "/docs")

    @api.exception_handler(RequestValidationError)
    async def validation_error(_request, _exc):
        return JSONResponse(
            status_code=400,
            content={"error": "질문은 1~4000자, 검색 개수는 1~20으로 입력하세요."},
        )

    @api.exception_handler(StarletteHTTPException)
    async def http_error(_request, exc):
        if exc.status_code == 404:
            return JSONResponse(status_code=404, content={"error": "요청한 경로가 없습니다."})
        return JSONResponse(status_code=exc.status_code, content={"error": "요청을 처리하지 못했습니다."})

    @api.get("/health", response_model=HealthResponse, tags=["운영"])
    def health():
        mode = "local_retrieval_and_generation" if api.state.search_service.generator else "local_retrieval_only"
        return {"status": "ok", "ready": True, "mode": mode}

    @api.get("/api/info", response_model=RetrieverInfo, tags=["검색"])
    def info(request: Request):
        return request.app.state.search_service.info()

    @api.post(
        "/api/search",
        response_model=SearchResponse,
        responses={400: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
        tags=["검색"],
    )
    def search(payload: SearchRequest, request: Request):
        try:
            return request.app.state.search_service.search(payload.model_dump())
        except BusyError as exc:
            return JSONResponse(status_code=503, content={"error": str(exc)})
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"error": "질문은 1~4000자, 검색 개수는 1~20으로 입력하세요."})
        except Exception:
            return JSONResponse(
                status_code=500,
                content={"error": "자료를 찾는 중에 문제가 생겼어요. 잠시 후 다시 시도해 주세요."})

    @api.post(
        "/api/answer",
        response_model=AnswerResponse,
        responses={400: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
        tags=["답변"],
    )
    def answer(payload: SearchRequest, request: Request):
        try:
            return request.app.state.search_service.answer(payload.model_dump())
        except BusyError as exc:
            return JSONResponse(status_code=503, content={"error": str(exc)})
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"error": "질문은 1~4000자, 검색 개수는 1~20으로 입력하세요."})
        except Exception:
            return JSONResponse(
                status_code=500,
                content={"error": "답변을 만드는 중에 문제가 생겼어요. 잠시 후 다시 시도해 주세요."})

    @api.get("/source/{doc_id}.pdf", include_in_schema=False)
    def source_pdf(doc_id: str, request: Request):
        source = request.app.state.search_service.source_path(doc_id)
        if source is None:
            return JSONResponse(status_code=404, content={"error": "원문 파일을 찾을 수 없어요."})
        return FileResponse(source, media_type="application/pdf")

    def static_response(path, content_type):
        def serve_static():
            return FileResponse(path, media_type=content_type)
        return serve_static

    for route, (filename, media_type) in STATIC.items():
        api.add_api_route(
            route,
            static_response(WEB / filename, media_type),
            methods=["GET"],
            include_in_schema=False,
        )

    @api.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return Response(status_code=204, media_type="image/x-icon")

    return api


app = create_app()


def run_server(port=8765, host="127.0.0.1"):
    if host != "127.0.0.1":
        raise ValueError("로컬 주소 127.0.0.1에서만 실행할 수 있습니다.")
    if not 1 <= port <= 65535:
        raise ValueError("포트는 1~65535여야 합니다.")
    import uvicorn

    print("로컬 검색 모델을 준비합니다. Ollama가 실행 중이면 답변 만들기도 사용할 수 있습니다.", flush=True)
    print(f"검색 화면: http://{host}:{port}  | API 문서: http://{host}:{port}/docs", flush=True)
    uvicorn.run(app, host=host, port=port, access_log=False, log_level="warning")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    try:
        run_server(args.port)
    except ValueError as exc:
        parser.exit(1, f"서버를 시작할 수 없습니다: {exc}\n")


if __name__ == "__main__":
    main()
