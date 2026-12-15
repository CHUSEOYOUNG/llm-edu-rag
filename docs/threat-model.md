# 위협 모델

이 프로젝트가 무엇을 지켜야 하는지, 공격이나 오류가 어디서 들어올 수 있는지, 지금 어떻게 막고 있는지를 정리했다. 각 대응은 실제 코드와 테스트로 확인할 수 있는 것만 적었다.

## 전제

- 기본 실행은 개인 PC에서 한 사람이 쓰는 로컬 서비스다. 모든 서버는 `127.0.0.1`에만 열린다.
- 검색 대상 PDF는 교육부·국가교육과정정보센터의 공개 문서다. 문서 자체는 비밀이 아니지만, 문서 안의 문장은 모델에 그대로 들어가므로 신뢰하지 않는 입력으로 다룬다.
- 외부 공개 배포는 아직 하지 않았다. 공개할 때 달라져야 하는 점은 [남은 위험](#남은-위험)에 따로 적었다.

## 구성과 신뢰 경계

```text
브라우저 ──HTTP──▶ FastAPI 검색 서버 (127.0.0.1:8765) ──▶ 임베딩 인덱스, 원문 PDF
   │                    │
   │                    └──▶ Ollama (127.0.0.1:11434) / 명시적으로 켠 경우에만 OpenAI API
   │
   └──HTTP──▶ Spring Boot (127.0.0.1:8080) ──▶ PostgreSQL (검색 기록)
                         └──▶ FastAPI 검색 서버

Claude Desktop 등 MCP 클라이언트 ──stdio──▶ MCP 서버 ──HTTP──▶ FastAPI 검색 서버
```

신뢰하지 않는 입력은 네 가지다.

1. 사용자가 입력한 질문과 요청 본문
2. PDF에서 뽑은 원문 텍스트
3. 언어 모델이 만든 답변
4. 외부 패키지, 베이스 이미지, GitHub Actions

## 지키려는 것

| 대상 | 잘못되면 생기는 일 |
|---|---|
| 답변의 정확성 | 학교생활기록부 기재 기준을 잘못 안내해 실제 업무에 틀린 내용이 들어간다 |
| 로컬 파일 | 검색 서버를 통해 PC의 다른 파일이 읽힌다 |
| 검색 기록 | 질문에 학생 이름 같은 개인정보가 들어갈 수 있다 |
| 실행 환경 | 컨테이너나 서버가 탈취되면 PC나 다른 서비스로 번진다 |
| 의존성과 빌드 | 취약하거나 변조된 패키지가 그대로 배포된다 |

## 위협과 대응

| 위협 | 들어오는 곳 | 현재 대응 | 확인 방법 |
|---|---|---|---|
| 문서나 질문 속 지시로 모델 동작 바꾸기 (프롬프트 인젝션) | PDF 원문, 질문 | 프롬프트에서 원문을 신뢰할 수 없는 참고 자료로 지정하고 그 안의 지시를 따르지 않게 한다. 답변 문장마다 원문 인용을 요구하고, 인용이 원문에 글자 그대로 없거나 없는 근거 ID를 가리키면 답변 전체를 버린다. MCP 도구 응답에도 문서 속 지시를 따르지 말라는 안내를 붙인다. | `test_invalid_citations_and_uncited_claims_fail_closed`, `test_unknown_passage_id_is_rejected`, `test_invalid_local_responses_fail_closed` |
| 조건이 다른 근거로 답하기 (초·중·고 혼동, 2년 기준 시수를 연간으로 표기) | 모델 출력 | 질문의 학교급·기간 조건이 인용 원문에 실제로 있는지 문자열로 확인한다. 여러 해 기준 표의 값을 "연간"으로 쓴 답은 거부한다. | `test_scope_must_be_covered_and_date_quote_must_include_date`, `test_multi_year_table_value_cannot_be_presented_as_annual` |
| 같은 네트워크의 다른 기기에서 접속 | 네트워크 | FastAPI 검색 서버, Spring Boot, 개발용 PostgreSQL, Docker 포트 모두 기본으로 `127.0.0.1`에만 연다. Spring Boot는 `SERVER_ADDRESS`를 따로 지정해야 바깥에 열린다. | `src/search_app.py`의 `run_server`, `backend/src/main/resources/application.yml`, `compose.yaml`, `compose.dev.yaml` |
| 다른 웹사이트가 로컬 API 호출 (CSRF, DNS 리바인딩) | 브라우저 | Host 헤더가 `127.0.0.1`·`localhost`가 아니면 거부하고, Origin이 자기 주소가 아니면 거부한다. POST는 `application/json`만 받는다. Spring Boot CORS는 로컬 검색 화면 주소만 허용한다. | `test_foreign_hosts_and_origins_are_rejected` |
| 경로 조작으로 로컬 파일 읽기 | `/source/{doc_id}.pdf` | 서버 시작 때 인덱스의 문서 ID와 이름이 같고 원문 폴더 바로 아래 있는 PDF만 목록으로 만든다. 목록에 없는 요청은 404다. | `test_whitelisted_pdf_is_served_and_other_paths_are_rejected`, `test_filesystem_paths_and_generation_routes_are_not_exposed` |
| 큰 요청이나 동시 요청으로 서버 멈추게 하기 | API 요청 | 요청 본문 16KB 제한, chunked 전송 거부, 질문 4,000자·검색 개수 20개 제한. 답변 생성은 한 번에 하나만 돌리고 20초 넘게 기다리면 503으로 돌려보낸다. | `test_invalid_json_content_type_and_large_body_are_rejected`, `test_generation_queue_has_a_bounded_wait` |
| 화면에 스크립트 끼워 넣기 (XSS) | PDF 원문, 모델 출력 | 화면 코드는 원문과 답변을 `textContent`로만 넣고 `innerHTML`을 쓰지 않는다. CSP로 같은 출처 스크립트만 허용하고, 다른 사이트의 iframe 삽입을 막는다. | `web/app.js`, `CONTENT_SECURITY_POLICY` (`src/search_app.py`) |
| 오류 메시지로 내부 정보 노출 | 오류 응답 | 오류는 정해진 문구만 돌려준다. 외부 API 오류 본문과 키는 응답이나 예외 메시지에 넣지 않는다. | `test_http_error_does_not_echo_private_body_or_key` |
| 질문이 외부로 나가기 | 답변 생성 | 기본 실행은 로컬 모델만 쓴다. Ollama 주소는 루프백으로 고정했고, OpenAI 호출은 명시적으로 켰을 때만 정해진 주소로 보낸다. | `test_default_never_generates_even_with_credentials`, `test_adapter_sends_only_to_fixed_loopback_endpoint`, `test_http_adapter_sends_only_to_fixed_api_endpoint` |
| 인덱스 파일 변조 | `data/processed` | 청크와 임베딩 파일의 SHA-256을 설정값과 비교하고, 다르면 모델을 불러오기 전에 멈춘다. | `test_changed_index_fails_before_model_loading` |
| 서버가 뚫렸을 때 피해 확대 | 컨테이너 | non-root 사용자(UID 10001)로 실행한다. Compose에서 루트 파일시스템 읽기 전용, 모든 capability 제거, `no-new-privileges`, 데이터·모델 볼륨 읽기 전용, 포트는 `127.0.0.1`에만 연다. 모델은 오프라인 모드로 실행해 실행 중 다운로드하지 않는다. | `Dockerfile`, `compose.yaml` |
| 취약하거나 변조된 의존성 | 패키지, 이미지, Actions | 잠금 파일로 버전을 고정한다. CI에서 의존성·이미지 취약점과 정적 분석을 검사하고, 외부 Action은 커밋 SHA로 고정한다. 배포 이미지는 키리스 서명, SBOM, 빌드 출처 증명을 digest에 붙인다. | [보안 점검](security-checks.md) |
| MCP 도구로 의도하지 않은 작업 실행 | MCP 클라이언트 | 도구 세 개 모두 검색·조회만 하는 읽기 전용이고, 입력 길이와 범위를 스키마로 제한한다. 기본 연결은 stdio다. HTTP 모드는 32자 이상 토큰이 없으면 시작하지 않고, 토큰을 상수 시간 비교로 확인하며, 클라이언트 주소별로 분당 요청 수를 제한한다. 틀린 토큰 요청도 제한에 포함돼 토큰 추측을 늦춘다. | `tests/test_mcp_server.py`, `tests/test_mcp_http_guard.py` |

## 남은 위험

알고 있지만 아직 막지 않은 것들이다. 로컬 단일 사용자 실행에서는 영향이 작아서 미뤘고, 외부에 공개하기 전에 처리해야 한다.

- **검색 기록 접근 제어**: 검색 기록 API는 브라우저가 만든 `clientId`(UUID)만 알면 조회하고 지울 수 있다. 공개 배포에서는 로그인이나 서버 세션으로 사용자를 확인해야 한다.
- **검색 기록 보존 기간**: 질문에 개인정보가 들어갈 수 있는데 보존 기한이 없다. 기한이 지난 기록을 지우는 정책과 화면 안내가 필요하다.
- **의미 오류**: 인용이 원문과 글자 그대로 같아도 규정의 예외나 주체가 빠진 답이 나올 수 있다. 문자열 검증으로는 잡히지 않아서 화면에 인용 원문과 PDF 페이지를 함께 보여주고, 생성 평가에서 따로 측정한다.
- **로컬 개발용 기본값**: Spring Boot DB 비밀번호 기본값(`edu_rag_local`)은 로컬 개발용이다. 배포할 때는 환경 변수나 비밀 관리 서비스로 넣고 기본값을 쓰지 않는다.
- **API 문서 화면**: `/docs`만 Swagger UI를 위해 jsDelivr 스크립트를 허용한다. 공개 배포에서는 문서 화면을 끄거나 파일을 직접 제공한다.
- **MCP 요청 제한 기준**: 요청 제한은 연결한 주소 기준이다. 프록시 뒤에서 운영하면 신뢰할 프록시의 전달 헤더만 받아 실제 클라이언트 주소로 세도록 설정해야 하고, 토큰은 하나를 공유하므로 사용자별 권한 구분은 없다.
- **공개 배포 시 설정**: Host 허용 목록, TLS, CORS 허용 주소를 실제 도메인에 맞게 바꿔야 한다.

## 배포 구성

외부 배포는 아직 하지 않았지만, 배포할 때의 구성을 코드로 만들고 CI에서 검사한다. 자세한 내용은 [배포 구성](../infra/README.md)에 있다.

- **GCP (Terraform)**: Cloud Run은 IAM 인증을 통과한 호출만 받고 `allUsers` 공개는 변수 검증에서 막는다. GitHub Actions는 키 파일 없이 OIDC로 배포 계정을 빌리며, 이 저장소 main 브랜치 토큰만 받는다. 실행 계정은 데이터 버킷 읽기만 갖고, 이미지는 서명된 digest로만 지정한다.
- **Kubernetes**: Pod Security `restricted`, 읽기 전용 파일시스템, 모든 capability 제거, 서비스 계정 토큰 미부착, 기본 차단 NetworkPolicy를 적용한다. kind 클러스터에서 `check.sh`로 실제로 막히는지 확인했다 (2026-12-15, 6개 항목 통과).
- 배포 환경 도메인은 `EDU_RAG_ALLOWED_HOSTS`로만 추가한다. TLS를 끝내는 프록시 뒤에서는 같은 호스트의 `https://` Origin도 받는다.

## 갱신 기준

새 API, 새 외부 연동, 저장하는 데이터의 종류가 바뀌면 이 문서를 함께 고친다. 의존성과 이미지는 [보안 점검](security-checks.md)의 CI가 매주 다시 검사한다.
