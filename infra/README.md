# 배포 구성

실제 클라우드에 올리기 전에 배포 구성을 코드로 만들고, 보안 설정을 CI에서 검사한다. 현재 GCP에 만든 리소스는 없다. Kubernetes 구성은 로컬 kind 클러스터에서 직접 띄워 확인할 수 있다.

| 경로 | 내용 | 검사 |
|---|---|---|
| `infra/terraform` | GCP Cloud Run 배포 (검색 전용) | `terraform fmt`·`validate`, Checkov |
| `deploy/k8s/base` | Kubernetes 매니페스트 | kubeconform, Checkov |
| `deploy/k8s/kind` | 로컬 kind용 설정과 실행·점검 스크립트 | kubeconform, `check.sh` |

## GCP (Terraform)

```text
GitHub Actions (main) ──OIDC──▶ Workload Identity ──▶ 배포 계정 ──▶ Cloud Run 서비스 하나만 수정
                                                                        │
사용자 (IAM 인증) ──────────────────────────────────────────────────────▶ Cloud Run (검색 전용, 최대 1개)
                                                                        │ 실행 계정: 버킷 읽기만
                                                                        ▼
                                                        GCS 버킷 (인덱스·원문·모델, 읽기 전용 마운트)
```

정한 기준과 이유:

- **공개 호출 금지**: `invoker_members`에 `allUsers`, `allAuthenticatedUsers`를 넣으면 `terraform plan` 단계에서 막힌다. IAM으로 허락한 사람만 호출한다.
- **키 파일 없는 배포**: GitHub Actions는 서비스 계정 키 대신 OIDC 토큰으로 배포 계정을 빌린다. 이 저장소 main 브랜치의 토큰만 받고, 저장소 숫자 ID까지 확인해서 같은 이름으로 다시 만든 저장소는 권한을 얻지 못한다.
- **최소 권한**: 배포 계정은 이 Cloud Run 서비스 하나에만 `run.developer`를 갖고, 실행 계정으로만 배포할 수 있다. 실행 계정은 프로젝트 수준 권한 없이 데이터 버킷 읽기만 갖는다.
- **서명된 이미지만**: 이미지는 태그 대신 CI에서 서명한 digest로 지정한다. GHCR 이미지는 Artifact Registry 원격 저장소를 거쳐 받는다.
- **비밀값 없음**: 검색 전용이라 외부 API 키가 필요 없다. 답변 생성(Ollama)은 배포하지 않는다.
- **상한**: 인스턴스 최대 1개, 요청 시간 60초, 인스턴스당 동시 요청 4개로 비용과 자원 고갈의 상한을 둔다.
- **데이터 버킷**: 공개 접근 차단, 균일 버킷 수준 접근, 버전 관리, 접근 로그.

Checkov 예외는 두 개이고 사유는 코드의 `checkov:skip` 주석에 있다.

- `CKV_GCP_84` Artifact Registry 고객 관리 키: 공개 이미지의 읽기 전용 캐시라 Google 관리 암호화를 쓴다.
- `CKV_GCP_62` 접근 로그 버킷 자신의 접근 로그: 로그를 받는 버킷의 로그는 남기지 않는다.

실제로 배포할 때는 `terraform.tfvars.example`을 복사해 값을 채우고, 인덱스·원문(`data/`)과 임베딩 모델(`huggingface/`)을 버킷에 올린 뒤 `terraform apply`를 실행한다.

## Kubernetes

- 네임스페이스에 Pod Security `restricted`를 강제한다.
- UID 10001로 실행하고, 루트 파일시스템 읽기 전용, capability 전체 제거, seccomp `RuntimeDefault`를 적용한다.
- 서비스 계정 토큰을 붙이지 않는다.
- NetworkPolicy로 모든 출입을 막는다. 검색 서버는 같은 네임스페이스에서 오는 요청만 받고, `llm-edu-rag/client: "true"` 라벨이 붙은 Pod만 검색 포트로 나갈 수 있다.
- 인덱스와 모델은 읽기 전용으로 붙이고, 쓰기는 크기를 제한한 `/tmp`에서만 한다.
- 검색 서버는 `localhost` Host 헤더만 받으므로 상태 확인 요청에도 같은 헤더를 붙인다.

### 로컬 kind에서 실행

Docker(또는 Colima)와 buildx, kind, kubectl이 필요하다 (`brew install kind kubectl`, Colima를 쓰면 `brew install docker-buildx`도). 맥(arm64)에서는 GHCR의 amd64 이미지를 쓰지 않고 로컬에서 빌드한 이미지를 넣는다.

```sh
deploy/k8s/kind/up.sh       # 클러스터 생성, 이미지 빌드, 배포
deploy/k8s/kind/check.sh    # 보안 설정이 실제로 적용됐는지 확인
kubectl --context kind-llm-edu-rag -n llm-edu-rag port-forward svc/search 18765:8765
kind delete cluster --name llm-edu-rag   # 정리
```

`check.sh`는 다음을 직접 시도해서 막히는지 본다. 명령이 실패했다는 사실만으로 통과시키지 않고 출력 내용으로 판정하며, 검색 서버가 준비되지 않았으면 아무것도 판정하지 않고 멈춘다.

1. 특권 컨테이너 생성이 Pod Security에 거부되는가
2. 컨테이너 파일시스템에 쓸 수 없는가
3. root가 아닌 UID로 도는가
4. 서비스 계정 토큰이 없는가
5. 컨테이너에서 외부로 나가는 연결이 막혔는가
6. 같은 네임스페이스의 클라이언트는 접속되고, 다른 네임스페이스에서는 막히는가 (같은 네임스페이스 접속이 되어야 '막힘'이 서버가 꺼진 탓이 아님을 알 수 있다)

2026-12-15 맥(Apple Silicon, Colima, kind 0.33.0, kubectl 1.37.4)에서 `up.sh`로 배포한 뒤 `check.sh`를 실행해 6개 항목이 모두 통과했다. 처음 실행 때는 이미지 빌드가 실패해 Pod가 없었는데도 일부 항목이 통과로 나왔다. 그래서 준비 상태를 먼저 확인하고 출력 내용으로 판정하도록 스크립트를 고친 뒤 다시 확인했다.

NetworkPolicy는 클러스터의 네트워크 플러그인이 지원해야 동작한다. 5·6번이 실패하면 정책이 적용되지 않은 클러스터라는 뜻이다.
