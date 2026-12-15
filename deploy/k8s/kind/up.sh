#!/usr/bin/env bash
# 로컬 kind 클러스터를 만들고 검색 서버를 배포한다.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
CLUSTER=llm-edu-rag
CTX="kind-$CLUSTER"

for tool in docker kind kubectl; do
  command -v "$tool" > /dev/null || { echo "$tool이 필요해요: brew install $tool"; exit 1; }
done
docker info > /dev/null 2>&1 || { echo "Docker 엔진이 꺼져 있어요. Docker Desktop을 켜거나 'colima start --cpu 4 --memory 8'을 실행하세요."; exit 1; }
# Dockerfile이 RUN --mount를 쓰므로 BuildKit(buildx)이 있어야 한다.
if ! docker buildx version > /dev/null 2>&1; then
  echo "docker buildx가 없어요. Colima를 쓴다면 다음을 실행하세요."
  echo '  brew install docker-buildx'
  echo '  mkdir -p ~/.docker/cli-plugins'
  echo '  ln -sfn "$(brew --prefix)/opt/docker-buildx/bin/docker-buildx" ~/.docker/cli-plugins/docker-buildx'
  exit 1
fi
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

docker buildx build --load --tag llm-edu-rag:local .
kind load docker-image llm-edu-rag:local --name "$CLUSTER"
kubectl --context "$CTX" apply -k deploy/k8s/kind
kubectl --context "$CTX" -n llm-edu-rag rollout status deploy/search --timeout=15m

echo
echo "다음 명령으로 열고 http://localhost:18765 에 접속하세요."
echo "kubectl --context $CTX -n llm-edu-rag port-forward svc/search 18765:8765"
