# Deployment Guide (Docker → Kubernetes Production)

This repo builds and deploys **two containers**:

- **API**: FastAPI + Gunicorn (`Dockerfile`) — handles `POST /webhook`
- **Worker**: RQ worker (`worker_dockerfile`) — processes queued jobs

Logs are **JSON to stdout** by default (Grafana/Loki friendly).

---

## 0) Prerequisites

### Local / Build machine

- Docker (and permission to build/push images)
- Access to registry: `kdpr01.kpit.com`

### Kubernetes cluster

- `kubectl` installed and configured to your target cluster
- Optional: `kustomize` (or use `kubectl apply -k`, which includes it)
- A way to expose the API to GitLab (Ingress / Route / LoadBalancer)
- Redis + Postgres reachable by the pods (in-cluster or managed)

---

## 1) Build Docker images

### 1.1 Login to registry

```bash
docker login kdpr01.kpit.com
```

### 1.2 Choose image names + tags

Your GitLab CI uses these repository names (depending on branch):

- API: `kdpr01.kpit.com/ai_kat_ops_cicd_logs_*`
- Worker: `kdpr01.kpit.com/ai_kat_ops_cicd_logs_worker_*`

For production, prefer immutable tags like a Git SHA:

```bash
export TAG="prod-$(git rev-parse --short HEAD)"
export API_IMAGE="kdpr01.kpit.com/ai_kat_ops_cicd_logs:${TAG}"
export WORKER_IMAGE="kdpr01.kpit.com/ai_kat_ops_cicd_logs_worker:${TAG}"
```

### 1.3 Build API image

```bash
docker build -t "$API_IMAGE" .
```

### 1.4 Build Worker image

```bash
docker build -f worker_dockerfile -t "$WORKER_IMAGE" .
```

### 1.5 Push images

```bash
docker push "$API_IMAGE"
docker push "$WORKER_IMAGE"
```

---

## 2) (Optional) Build via GitLab CI

`.gitlab-ci.yml` builds and pushes images on these branches:

- `master`
- `dev`
- `ai-ops`

It pushes different image names based on branch. If you want **production tags** (e.g., Git SHA) you can either:

- extend `.gitlab-ci.yml` to tag `:$CI_COMMIT_SHA`, or
- keep the current scheme and reference those image names in Kubernetes manifests.

---

## 3) Kubernetes: overview of what gets deployed

This repo includes manifests under `k8s/`:

- `k8s/api-deployment.yaml` + `k8s/api-service.yaml`
- `k8s/worker-deployment.yaml`
- `k8s/redis.yaml` (simple Redis for dev/test)
- `k8s/configmap.yaml` (non-secret env vars)
- `k8s/secret.example.yaml` (template only; do not apply real secrets from git)
- `k8s/kustomization.yaml`

The namespace used is `cicd-logs`.

---

## 4) Kubernetes: create namespace

```bash
kubectl apply -f k8s/namespace.yaml
```

---

## 5) Kubernetes: create registry pull secret (private registry)

The deployments reference:

- `imagePullSecrets: [{ name: kdpr-regcred }]`

Create it:

```bash
kubectl -n cicd-logs create secret docker-registry kdpr-regcred \
  --docker-server=kdpr01.kpit.com \
  --docker-username="$KDPR_USERNAME" \
  --docker-password="$KDPR_PASSWORD" \
  --docker-email="devnull@example.com"
```

---

## 6) Kubernetes: configure app environment (ConfigMap + Secret)

### 6.1 ConfigMap (non-secrets)

Edit `k8s/configmap.yaml` to match your environment:

- Redis location: `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`
- Postgres location: `DBHOST`, `DBPORT`, `DB_NAME`, `DB_USER`
- GitLab URL: `GITLAB_BASE_URL`
- Logging: `LOG_LEVEL`, `LOG_FORMAT` (keep `json` for Grafana/Loki)

Apply it:

```bash
kubectl -n cicd-logs apply -f k8s/configmap.yaml
```

### 6.2 Secret (secrets)

Do **not** commit real secrets. Create them in-cluster.

Recommended approach (create secret from literals):

```bash
kubectl -n cicd-logs create secret generic cicd-logs-secrets \
  --from-literal=PASSWORD='REPLACE_ME' \
  --from-literal=GITLAB_TOKEN='REPLACE_ME' \
  --from-literal=OPENAI_API_KEY='REPLACE_ME' \
  --from-literal=KAP_API_KEY='REPLACE_ME' \
  --dry-run=client -o yaml | kubectl apply -f -
```

If you prefer YAML, use `k8s/secret.example.yaml` as a template and apply it from a secure location:

```bash
kubectl -n cicd-logs apply -f k8s/secret.example.yaml
```

---

## 7) Kubernetes: Redis and Postgres choices

### Redis

- For dev/test: this repo includes `k8s/redis.yaml` (1 replica, no persistence).
- For production: use a managed Redis or a Helm chart (persistence/HA/backup).

If you use managed Redis, update `REDIS_HOST/REDIS_PORT` (and remove `k8s/redis.yaml` from `k8s/kustomization.yaml`).

### Postgres

This repo **does not** ship Postgres manifests.

For production, use a managed Postgres or your platform’s Postgres offering, then set:

- `DBHOST`, `DBPORT`, `DB_NAME`, `DB_USER` in ConfigMap
- `PASSWORD` in Secret

Also ensure the schema is applied (see `SQL_REPO_DB.sql`).

---

## 8) Kubernetes: set the image tags you built

Update these fields:

- `k8s/api-deployment.yaml` → `spec.template.spec.containers[0].image`
- `k8s/worker-deployment.yaml` → `spec.template.spec.containers[0].image`

Set them to the images you pushed, e.g.:

- `kdpr01.kpit.com/ai_kat_ops_cicd_logs:prod-<sha>`
- `kdpr01.kpit.com/ai_kat_ops_cicd_logs_worker:prod-<sha>`

Tip: if you want tag overrides without editing YAML, tell me your preferred approach (kustomize `images:` transformer vs. Helm) and I’ll wire it in.

---

## 9) Kubernetes: deploy

Apply everything via kustomize:

```bash
kubectl apply -k k8s/
```

---

## 10) Verify deployment

### 10.1 Pods and rollout status

```bash
kubectl -n cicd-logs get pods
kubectl -n cicd-logs rollout status deploy/cicd-logs-api
kubectl -n cicd-logs rollout status deploy/cicd-logs-worker
```

### 10.2 Logs (JSON)

```bash
kubectl -n cicd-logs logs -f deploy/cicd-logs-api
kubectl -n cicd-logs logs -f deploy/cicd-logs-worker
```

### 10.3 Quick HTTP checks

Port-forward the service:

```bash
kubectl -n cicd-logs port-forward svc/cicd-logs-api 5000:80
```

Then:

- `GET http://localhost:5000/live` (liveness)
- `GET http://localhost:5000/ready` (readiness)
- `GET http://localhost:5000/health` (Redis connectivity)

---

## 11) Expose API to GitLab (Ingress / Route / LoadBalancer)

GitLab webhooks must reach the API from outside the cluster.

You have three typical options:

1) **Ingress** (recommended)
2) **OpenShift Route** (if on OpenShift)
3) **Service type LoadBalancer** (cloud-managed LB)

This repo currently creates a **ClusterIP** service (`k8s/api-service.yaml`), so you still need one of the above.

If you tell me which platform you’re on (Ingress NGINX / OpenShift / AKS/EKS/GKE), I can add the exact manifest you need.

---

## 12) Production operations

### Scale workers

```bash
kubectl -n cicd-logs scale deploy/cicd-logs-worker --replicas=10
```

### Roll out a new version

1) Build + push new tags (Section 1)
2) Update the `image:` in `k8s/*-deployment.yaml`
3) Apply:

```bash
kubectl apply -k k8s/
kubectl -n cicd-logs rollout status deploy/cicd-logs-api
kubectl -n cicd-logs rollout status deploy/cicd-logs-worker
```

### Roll back

```bash
kubectl -n cicd-logs rollout undo deploy/cicd-logs-api
kubectl -n cicd-logs rollout undo deploy/cicd-logs-worker
```

---

## 13) Logging in production (Grafana/Loki)

### What you get

- JSON logs to stdout from both API and worker
- Each pod/replica is a separate log stream (labels like namespace/pod/container)

### Env vars to control logging

- `LOG_LEVEL` (INFO/DEBUG/…)
- `LOG_FORMAT` (`json` or `text`)
- `SERVICE_NAME` (optional; included in JSON)
- `LOG_TO_FILE` / `LOG_FILE_PATH` (not recommended in Kubernetes unless you mount a volume)

### Querying in Grafana

Because logs are JSON, you can filter on fields like `logger`, `level`, `service`, and any `extra` fields you add.

---

## 14) Troubleshooting

### Image pull errors

- Verify `kdpr-regcred` exists in `cicd-logs` namespace:
  ```bash
  kubectl -n cicd-logs get secret kdpr-regcred
  ```
- Verify the `image:` value is correct and tag exists in registry.

### App can’t reach Redis/Postgres

- Check `k8s/configmap.yaml` values (hostnames/ports).
- Check DNS and service names:
  ```bash
  kubectl -n cicd-logs get svc
  ```
- Check logs for connection errors:
  ```bash
  kubectl -n cicd-logs logs deploy/cicd-logs-api
  kubectl -n cicd-logs logs deploy/cicd-logs-worker
  ```

### Webhook not firing

- Confirm GitLab webhook URL points to your external endpoint (Ingress/Route/LB).
- Confirm TLS/certs if using HTTPS.
- Confirm GitLab can reach the endpoint from its network.

