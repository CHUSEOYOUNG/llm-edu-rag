# 보안 점검

`main` 푸시, PR, 매주 월요일 09:00(KST)마다 `.github/workflows/security.yml`이 아래 검사를 돌린다. 코드가 바뀌지 않아도 새로 공개된 취약점을 잡기 위해 주간 실행을 넣었다.

| 검사 | 도구 | 대상 | 실패 기준 |
|---|---|---|---|
| Python 의존성 | pip-audit (PyPI 취약점 DB) | `uv.lock`에 고정된 전체 의존성 | 알려진 취약 버전이 하나라도 있으면 실패 |
| Java 의존성 | Trivy | Gradle 해석 결과(검사 직전에 잠금 파일로 생성) | 고칠 버전이 있는 HIGH·CRITICAL |
| Gradle wrapper | gradle/actions wrapper-validation | `backend/gradle/wrapper/gradle-wrapper.jar` | Gradle 공식 배포본의 체크섬과 다르면 실패 |
| 컨테이너 이미지 | Trivy | 배포용 CPU 이미지(OS 패키지 + Python 라이브러리) | 고칠 버전이 있는 HIGH·CRITICAL |
| 코드 정적 분석 | Semgrep (python, java, javascript, secrets 규칙) | 저장소 전체 | 실패시키지 않고 Security 탭에 올린 뒤 확인 |
| SBOM | Trivy (CycloneDX) | 소스 잠금 파일, 컨테이너 이미지 | - (실행마다 결과물로 보관) |
| 인프라 코드 | `terraform fmt`·`validate`, kubeconform, Checkov | `infra/terraform`, `deploy/k8s` | 형식·스키마 오류, Checkov 실패 항목 (예외는 `checkov:skip`에 사유 기록) |

Dependabot은 uv, Gradle, GitHub Actions, Docker 베이스 이미지 업데이트를 생태계별 PR 하나로 묶어 매주 연다. 메이저 버전과 Python 런타임 버전은 호환성을 직접 확인하고 올리기 위해 자동 PR에서 뺐다. 처음 켰을 때 PR 14개가 한꺼번에 열려 검토가 어려웠고, Python 3.15 이미지 PR은 테스트가 실패해서 이렇게 정했다. 워크플로에 쓰는 외부 Action은 태그가 바뀌어도 영향을 받지 않도록 커밋 SHA로 고정했다.

## 배포 이미지 서명과 출처 증명

`main`에 들어온 커밋이 테스트를 통과하면 `tests` 워크플로가 이미지를 `ghcr.io/chuseoyoung/llm-edu-rag`에 올리고, 같은 job에서 다음을 붙인다.

- **서명**: cosign 키리스 서명. 서명 키를 따로 보관하지 않고, GitHub Actions의 OIDC 토큰으로 Sigstore에서 짧게 쓰는 인증서를 받아 서명한다. 서명 기록은 공개 투명성 로그(Rekor)에 남는다.
- **SBOM**: Trivy로 만든 CycloneDX SBOM을 cosign attestation으로 이미지에 붙인다.
- **빌드 출처**: GitHub 아티팩트 증명으로 어느 저장소, 워크플로, 커밋에서 빌드했는지(SLSA provenance)를 남긴다.

서명과 증명은 태그가 아니라 이미지 digest에 붙인다. `latest` 태그가 다른 이미지로 바뀌어도 검증 결과가 따라 바뀌지 않게 하기 위해서다. 올린 직후 같은 job에서 서명과 SBOM을 직접 검증해 보고, 실패하면 job이 실패한다.

받은 이미지는 다음처럼 확인할 수 있다.

```sh
IMAGE=ghcr.io/chuseoyoung/llm-edu-rag:latest
IDENTITY=https://github.com/CHUSEOYOUNG/llm-edu-rag/.github/workflows/tests.yml@refs/heads/main
ISSUER=https://token.actions.githubusercontent.com

cosign verify "$IMAGE" --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER"
cosign verify-attestation "$IMAGE" --type cyclonedx \
  --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER"
gh attestation verify "oci://$IMAGE" --repo CHUSEOYOUNG/llm-edu-rag
```

다른 브랜치, 다른 저장소, 사람이 직접 올린 이미지는 인증서의 워크플로 정보가 달라서 검증에 실패한다.

## 결과를 다루는 방법

1. 취약 버전이 나오면 먼저 고친 버전으로 올린다. 직접 쓰지 않는 하위 의존성은 `uv lock --upgrade-package <이름>`으로 올리고 전체 테스트를 다시 돌린다.
2. 고칠 버전이 없거나 올리면 다른 기능이 깨지면, 실제로 그 코드 경로를 쓰는지 확인한 뒤 예외 사유와 다시 볼 날짜를 이 문서에 남긴다.
3. Semgrep 결과는 실행 흐름을 따라가 정탐·오탐을 나눈다. 오탐은 근거를 남기고, 정탐은 고친 커밋을 연결한다.

## 알려진 한계

- PyTorch CPU 빌드(`torch==…+cpu`)는 PyPI에 없어 pip-audit이 건너뛴다. 같은 버전의 macOS용 `torch`가 PyPI 기준으로 검사되고, 컨테이너 이미지 검사에서 한 번 더 확인된다.
- 컨테이너 이미지는 빌드할 때 Debian 보안 업데이트를 반영하므로, 같은 코드라도 빌드 시점에 따라 OS 패키지 버전이 다를 수 있다. 주간 검사로 새 취약점을 다시 확인한다.
- Semgrep은 패턴 기반이라 데이터가 여러 함수를 거쳐 흐르는 취약점은 놓칠 수 있다. 검색어·문서 경로처럼 외부 입력이 닿는 곳은 테스트로 따로 막는다.

## 조치 기록

| 날짜 | 대상 | 확인 내용 | 조치 |
|---|---|---|---|
| 2026-12-15 | `urllib3` 2.7.0 (qdrant-client 하위) | 스트리밍 API 처리 취약점 2건, HTTPS 프록시와 대상 서버의 TLS 설정을 따로 줄 때의 취약점 1건 (PYSEC-2026-4175~4177) | 2.8.0으로 갱신 |
| 2026-12-15 | `certifi` 2026.7.22 (httpx 하위) | 중간 인증서 개인키가 유출된 `emSign ECC Root CA - G3` 루트가 번들에 포함 (PYSEC-2026-4320) | 2026.11.20으로 갱신 |
| 2026-12-15 | `filelock` 3.32.4 (torch, huggingface-hub 하위) | 여러 계정이 잠금 디렉터리를 공유할 때 잠금이 깨지거나 다른 파일을 덮어쓰는 취약점 39건. 이 프로젝트는 단일 사용자 로컬 실행이라 실제 노출은 낮지만 그대로 두지 않음 | 4.6.1로 갱신 |
| 2026-12-15 | `setuptools` 84.0.0 (torch 하위) | Windows에서 wheel 메타데이터로 설치 경로 밖에 파일을 만들 수 있는 취약점 (GHSA-xmj3-9gf7-h52w) | 84.2.1로 갱신 |
| 2026-12-15 | `tomcat-embed-core` 11.0.24 (Spring Boot 4.1.1 관리 버전) | 접근 제어·인증 우회 CRITICAL 4건 (CVE-2026-65182, 65637, 65905, 68525) | Spring Boot 4.2.0으로 올려 관리 버전 갱신, Spring 테스트 통과 확인 |
| 2026-12-15 | `jackson-core`·`jackson-databind` 3.1.5 (Spring Boot 4.1.1 관리 버전) | 입력 파싱 중 서비스 거부 HIGH 5건 (CVE-2026-89407, 89425, 68497, 91776, 91777) | 위와 같이 Spring Boot 4.2.0으로 갱신 |
| 2026-12-15 | 컨테이너 OS 패키지 (`python:3.12-slim-bookworm`, Debian 12) | util-linux mount TOCTOU, glibc 권한 상승, linux-pam 경로 조작, zlib 힙 오버플로, zstd 정보 노출 등 HIGH 16건. 모두 Debian 수정 패키지가 나와 있었음 | 이미지 빌드 단계에 `apt-get upgrade` 추가 |

Python 의존성은 갱신 후 `pip-audit` 재검사에서 알려진 취약점이 0건이었다. Java 의존성과 컨테이너 이미지는 조치 후 `security` 워크플로의 Trivy 검사를 다시 통과한 것으로 확인했다.
