#!/usr/bin/env bash
# 로컬 kind 클러스터를 만들고 검색 서버를 배포한다.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
CLUSTER=llm-edu-rag
CTX="kind-$CLUSTER"

for tool in docker kind kubectl; do
  command -v "$tool" > /dev/null || { echo "$tool이 필요해요: brew install $tool"; exit 1; }
done
HF_DIR="${HF_HOME:-$HOME/.cache/huggingface}"
[ -f data/processed/chunks.jsonl ] || { echo "data/processed에 인덱스가 없어요."; exit 1; }
[ -d "$HF_DIR" ] || { echo "$HF_DIR에 임베딩 모델이 없어요."; exit 1; }

if ! kind get clusters | grep -qx "$CLUSTER"; then
  config="$(mktemp)"
  cat > "$config" <<YAML
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
    extraMounts:
      - hostPath: $PWD/data
        containerPath: /mnt/llm-edu-rag/data
        readOnly: true
      - hostPath: $HF_DIR
        containerPath: /mnt/llm-edu-rag/huggingface
        readOnly: true
YAML
  kind create cluster --name "$CLUSTER" --config "$config"
fi

docker build --tag llm-edu-rag:local .
kind load docker-image llm-edu-rag:local --name "$CLUSTER"
kubectl --context "$CTX" apply -k deploy/k8s/kind
kubectl --context "$CTX" -n llm-edu-rag rollout status deploy/search --timeout=15m

echo
echo "다음 명령으로 열고 http://localhost:18765 에 접속하세요."
echo "kubectl --context $CTX -n llm-edu-rag port-forward svc/search 18765:8765"
