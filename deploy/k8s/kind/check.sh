#!/usr/bin/env bash
# 배포한 검색 서버에 보안 설정이 실제로 적용됐는지 확인한다.
set -uo pipefail
CTX=kind-llm-edu-rag
NS=llm-edu-rag
k() { kubectl --context "$CTX" "$@"; }
failed=0
pass() { echo "통과  $1"; }
fail() { echo "실패  $1"; failed=1; }

# 1. restricted 정책이 특권 컨테이너를 거부하는지
if k -n "$NS" run pss-probe --image=busybox:1.36 --restart=Never --dry-run=server \
    --overrides='{"spec":{"containers":[{"name":"p","image":"busybox:1.36","securityContext":{"privileged":true}}]}}' \
    2>&1 | grep -q "violates PodSecurity"; then
  pass "특권 컨테이너는 Pod Security(restricted)에 막힌다"
else
  fail "특권 컨테이너가 거부되지 않았다"
fi

# 2. 루트 파일시스템이 읽기 전용인지
if k -n "$NS" exec deploy/search -- sh -c 'touch /app/written' > /dev/null 2>&1; then
  fail "컨테이너 파일시스템에 쓸 수 있다"
else
  pass "컨테이너 파일시스템은 읽기 전용이다"
fi

# 3. root가 아닌 사용자로 도는지
uid="$(k -n "$NS" exec deploy/search -- id -u 2>/dev/null)"
[ "$uid" = "10001" ] && pass "UID 10001(root 아님)로 실행된다" || fail "실행 UID가 $uid 이다"

# 4. 바깥으로 나가는 연결이 막혔는지 (NetworkPolicy)
if k -n "$NS" exec deploy/search -- python -c \
    "import socket; socket.create_connection(('1.1.1.1', 443), timeout=5)" > /dev/null 2>&1; then
  fail "컨테이너에서 외부로 연결된다"
else
  pass "컨테이너에서 외부로 나가는 연결은 막힌다"
fi

# 5. 다른 네임스페이스에서 들어오는 요청이 막혔는지 (NetworkPolicy)
ip="$(k -n "$NS" get pod -l app.kubernetes.io/component=search -o jsonpath='{.items[0].status.podIP}')"
if k -n default run netpol-probe --image=busybox:1.36 --restart=Never --rm -i --quiet -- \
    sh -c "nc -z -w 5 $ip 8765" > /dev/null 2>&1; then
  fail "다른 네임스페이스에서 검색 서버에 접속된다"
else
  pass "다른 네임스페이스에서는 검색 서버에 접속할 수 없다"
fi

# 6. 서비스 계정 토큰이 붙지 않았는지
if k -n "$NS" exec deploy/search -- test -e /var/run/secrets/kubernetes.io/serviceaccount/token 2>/dev/null; then
  fail "서비스 계정 토큰이 마운트돼 있다"
else
  pass "서비스 계정 토큰이 없다"
fi

exit "$failed"
