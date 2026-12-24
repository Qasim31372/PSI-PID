#!/usr/bin/env bash
set -euo pipefail

# Baseline 2: Lightweight Kubernetes (K3s) HPA 70% runner
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"

if ! command -v k3s >/dev/null 2>&1; then
    echo "Installing K3s (single-node lightweight Kubernetes)..."
    curl -sfL https://get.k3s.io | sh -
fi

export KUBECONFIG=/etc/rancher/k3s/k3s.yaml

echo "Building local images and importing into K3s containerd..."
docker build -t psi-pid-web:local "$ROOT_DIR/app"
docker build -t psi-pid-worker:local "$ROOT_DIR/worker"
docker save psi-pid-web:local | k3s ctr images import -
docker save psi-pid-worker:local | k3s ctr images import -

echo "Initializing DB schema and applying K3s manifests..."
kubectl apply -f "$SCRIPT_DIR/deployment.yaml"
kubectl apply -f "$SCRIPT_DIR/hpa.yaml"
kubectl rollout status deployment/stateful-db --timeout=120s
kubectl exec deployment/stateful-db -- psql -U postgres -d appdb -f /dev/stdin < "$ROOT_DIR/db/init.sql"
kubectl rollout status deployment/web-api --timeout=120s
kubectl rollout status deployment/batch-worker --timeout=120s

echo "K3s HPA 70% baseline ready on http://127.0.0.1:30080"
for SCENARIO in ramp burst noisy; do
    for TRIAL in 1 2 3; do
        OUT_DIR="$ROOT_DIR/results/k3s_hpa/${SCENARIO}/trial_${TRIAL}"
        mkdir -p "$OUT_DIR"
        echo "Running K3s HPA baseline: scenario=$SCENARIO trial=$TRIAL"
        kubectl scale deployment/web-api --replicas=1
        sleep 5
        if [ "$SCENARIO" = "noisy" ]; then
            kubectl exec deployment/batch-worker -- python3 -c "import urllib.request, json; req=urllib.request.Request('http://127.0.0.1:8001/start', data=json.dumps({'cpu':4,'vm':2,'vm_bytes':'384M','timeout':260}).encode(), headers={'Content-Type':'application/json'}); urllib.request.urlopen(req)"
        fi
        SCENARIO="$SCENARIO" locust -f "$ROOT_DIR/load/locustfile.py" \
            --host http://127.0.0.1:30080 --headless \
            --csv "$OUT_DIR/locust" --csv-full-history \
            --exit-code-on-error 0 || true
        if [ "$SCENARIO" = "noisy" ]; then
            kubectl exec deployment/batch-worker -- python3 -c "import urllib.request; req=urllib.request.Request('http://127.0.0.1:8001/stop', data=b'{}', headers={'Content-Type':'application/json'}); urllib.request.urlopen(req)" || true
        fi
        kubectl get pods -o json > "$OUT_DIR/pods_end.json"
        kubectl get hpa -o json > "$OUT_DIR/hpa_end.json"
    done
done
