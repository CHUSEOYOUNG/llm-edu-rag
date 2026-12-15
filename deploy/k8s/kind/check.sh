#!/usr/bin/env bash
# 배포한 검색 서버에 보안 설정이 실제로 적용됐는지 확인한다.
# 막혔는지는 명령이 실패했다는 사실이 아니라 출력 내용으로 판정한다.
# (Pod가 없어서 실패한 것을 '막혔다'로 잘못 읽지 않기 위해서다.)
set -uo pipefail
CTX=kind-llm-edu-rag
NS=llm-edu-rag
PROBE_IMAGE=busybox:1.36
k() { kubectl --context "$CTX" "$@"; }
failed=0
pass() { echo "통과  $1"; }
fail() { echo "실패  $1"; failed=1; }
in_search() { k -n "$NS" exec deploy/search -- "$@"; }

# 0. 확인할 대상이 실제로 떠 있는지
if ! k -n "$NS" rollout status deploy/search --timeout=20s > /dev/null 2>&1 \
    || [ "$(in_search echo ready 2>/dev/null)" != "ready" ]; then
  echo "검색 서버가 준비되지 않았어요. deploy/k8s/kind/up.sh를 먼저 끝까지 실행하세요."
  exit 2
fi
pod_ip="$(k -n "$NS" get pod -l app.kubernetes.io/component=search -o jsonpath='{.items[0].status.podIP}')"

# 1. restricted 정책이 특권 컨테이너를 거부하는지
out="$(k -n "$NS" run pss-probe --image="$PROBE_IMAGE" --restart=Never --dry-run=server \
  --overrides='{"spec":{"containers":[{"name":"p","image":"busybox:1.36","securityContext":{"privileged":true}}]}}' 2>&1)"
if grep -q "violates PodSecurity" <<< "$out"; then
  pass "특권 컨테이너는 Pod Security(restricted)에 막힌다"
else
  fail "특권 컨테이너가 거부되지 않았다: $out"
fi

# 2. 루트 파일시스템이 읽기 전용인지
out="$(in_search sh -c 'touch /app/written 2>&1 && echo WRITABLE' 2>/dev/null)"
if grep -qi "read-only file system" <<< "$out"; then
  pass "컨테이너 파일시스템은 읽기 전용이다"
else
  fail "파일시스템 쓰기 결과가 예상과 다르다: $out"
fi

# 3. root가 아닌 사용자로 도는지
uid="$(in_search id -u)"
[ "$uid" = "10001" ] && pass "UID 10001(root 아님)로 실행된다" || fail "실행 UID가 '$uid'이다"

# 4. 서비스 계정 토큰이 붙지 않았는지
out="$(in_search sh -c 'test -e /var/run/secrets/kubernetes.io/serviceaccount/token && echo PRESENT || echo ABSENT')"
[ "$out" = "ABSENT" ] && pass "서비스 계정 토큰이 없다" || fail "서비스 계정 토큰 확인 결과: $out"

# 5. 바깥으로 나가는 연결이 막혔는지 (NetworkPolicy)
out="$(in_search python -c '
import socket
try:
    socket.create_connection(("1.1.1.1", 443), timeout=5)
    print("OPEN")
except OSError:
    print("BLOCKED")
')"
[ "$out" = "BLOCKED" ] && pass "컨테이너에서 외부로 나가는 연결은 막힌다" || fail "외부 연결 결과: $out"

# 6. 같은 네임스페이스에서는 접속되고, 다른 네임스페이스에서는 막히는지 (NetworkPolicy)
#    같은 네임스페이스 접속이 되어야 '막힘'이 서버가 꺼져서 생긴 결과가 아님을 알 수 있다.
probe() {
  local ns="$1"
  # 검색 서버 클라이언트 라벨을 붙여, 네임스페이스 기본 차단 정책 아래에서도 검색 포트로만 나갈 수 있게 한다.
  k -n "$ns" run "netpol-probe-$RANDOM" --image="$PROBE_IMAGE" --restart=Never --rm -i --quiet \
    --labels=llm-edu-rag/client=true \
    --overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":10002,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"p","image":"busybox:1.36","command":["sh","-c","nc -z -w 5 '"$pod_ip"' 8765 && echo OPEN || echo BLOCKED"],"securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}}}]}}' \
    2>/dev/null | tr -d '\r' | grep -E '^(OPEN|BLOCKED)$' | tail -1
}
same="$(probe "$NS")"
other="$(probe default)"
if [ "$same" = "OPEN" ] && [ "$other" = "BLOCKED" ]; then
  pass "같은 네임스페이스에서만 검색 서버에 접속된다"
else
  fail "접속 결과가 예상과 다르다 (같은 네임스페이스: '${same:-응답 없음}', 다른 네임스페이스: '${other:-응답 없음}')"
fi

exit "$failed"
