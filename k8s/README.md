# Kubernetes (kind)

Runs the 7 app services and their data stores on a local [kind](https://kind.sigs.k8s.io/) cluster, in namespace `ecommerce`. This is the Kubernetes version of `docker compose --profile apps up`. Metrics and traces (Prometheus, Tempo, Grafana) are included; collecting logs with Loki isn't yet (see KNOWN_ISSUES TODO 4).

## Requirements

`docker`, `kind`, `kubectl`, and `helm` on your PATH. Give Docker Desktop at least 6 GB of memory. Stop the Compose stack first (`docker compose --profile apps down`, which keeps its volumes), because both together don't fit in 8 GB.

## Deploy

```bash
./k8s/deploy.sh                  # create the cluster, build and load images, apply everything
curl http://localhost:8080/health

# Everything under /api needs a token (test user from docker/keycloak/realm-export.json)
TOKEN=$(curl -s http://localhost:8080/realms/microservices/protocol/openid-connect/token \
  -d grant_type=password -d client_id=api-gateway -d username=testuser -d password=testpass \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/api/products

# Or check the whole login flow
KEYCLOAK_URL=http://localhost:8080 GATEWAY_URL=http://localhost:8080 ./scripts/test-keycloak-flow.sh
```

`deploy.sh` is safe to re-run. It:
1. Creates the kind cluster `ecommerce` from `kind-config.yaml` if it doesn't exist.
2. Installs the Traefik ingress controller with Helm (`traefik-values.yaml`, on NodePort 30080, which kind maps to `localhost:8080`).
3. Builds the 7 images as `ecommerce/<service>:dev` and loads them into kind (`SKIP_BUILD=1` skips this).
4. Creates the `app-secrets` Secret from `k8s/secrets.env` (gitignored; copied from `secrets.env.example` on first run) and the ConfigMaps for Postgres, Keycloak, Tempo, and Grafana from the same files Compose uses (under `docker/`). Keys missing from an older `secrets.env` are added with the example's defaults.
5. Runs `kubectl apply -k k8s/`, restarts the Deployments, and waits for every rollout.

To add an API key, edit `k8s/secrets.env` (for example `GROQ_API_KEY=...`) and re-run `SKIP_BUILD=1 ./k8s/deploy.sh`.

## Layout

| Path | What |
|---|---|
| `kind-config.yaml` | Single-node cluster; host port 8080 → Traefik |
| `traefik-values.yaml` | Helm values for Traefik (ingress-nginx is archived) |
| `config.yaml` | `app-config` ConfigMap: in-cluster hostnames and URLs, shared by the Python services via `envFrom` |
| `secrets.env.example` | Keys for the `app-secrets` Secret (DB, Keycloak, and Grafana admin credentials, LLM API keys, SMTP) |
| `infra/` | StatefulSets with PVCs: Postgres, MongoDB, Redis (AOF), Elasticsearch, Kafka (KRaft, no Zookeeper), Keycloak |
| `observability/` | Prometheus (with its own config, because it finds pods through the Kubernetes API), Tempo, Grafana |
| `apps/` | Deployment + Service per app, with `/health` probes (`/actuator/health/{liveness,readiness}` for search) |
| `ingress.yaml` | Routes `/realms` and `/resources` to Keycloak, and everything else to `api-gateway:9000` |

## Things to know

- **`enableServiceLinks: false` on every Pod.** Otherwise Kubernetes injects variables like `REDIS_PORT=tcp://10.96.x.x:6379` for each Service, which break `Settings` (it expects an int) and the Confluent Kafka image (it turns every `KAFKA_*` variable into broker config). CI checks for this.
- **Every `/api` request needs a token**, because `AUTH_ENABLED=true` on the gateway. `testuser` can browse and order, but changing products or stock needs `adminuser` / `adminpass`. To turn login checks off: `kubectl -n ecommerce set env deploy/api-gateway AUTH_ENABLED=false` (the next `deploy.sh` turns them back on).
- **The Keycloak URL must match in two places:** `KC_HOSTNAME_URL` (`infra/keycloak.yaml`) is written into every token as the issuer, and the gateway compares it with `KEYCLOAK_URL` (`apps/api-gateway.yaml`). Both are `http://localhost:8080`, the address clients use. The gateway fetches the signing keys from `http://keycloak:8080` instead, because `localhost` inside a pod is the pod itself.
- **The gateway waits 5 seconds before it stops** (`preStop` in `apps/api-gateway.yaml`), because Traefik keeps sending it requests for about a second after a rollout starts stopping it. Give any other service you add to the ingress the same delay. Services called only from inside the cluster don't need it: product-service lost no requests in the same test.
- **Keycloak imports the realm only once.** After changing `docker/keycloak/realm-export.json`, delete its data and re-deploy: `kubectl -n ecommerce delete statefulset/keycloak pvc/data-keycloak-0`. This also deletes any users you added.
- **Metrics:** Prometheus scrapes every pod annotated with `prometheus.io/scrape: "true"` (and `prometheus.io/path` if it isn't `/metrics`), so a new service needs no Prometheus change. The `service` label comes from the pod's `app` label.
- **Traces** go to Tempo: gRPC on 4317 from the Python services, HTTP on 4318 from search-service.
- **Logs aren't collected yet**, so the dashboard's log panel is empty. Use `kubectl logs`. The file handler writes to `/tmp/logs` in the container.
- **Grafana keeps nothing:** its datasources and dashboard come from `docker/grafana/`, and changes made in the UI are lost when its pod restarts.
- **The gateway's rate limit is per client address.** This needs three settings to work together:
  - `externalTrafficPolicy: Local` on Traefik's Service, so Traefik sees the client's address and not the node's.
  - `FORWARDED_ALLOW_IPS` on the gateway, so uvicorn reads that address from `X-Forwarded-For`. It is kind's pod range; change it if your cluster uses another one.
  - The `api-gateway` NetworkPolicy, so only Traefik and Prometheus can connect to the gateway and other pods can't fake the header. Anything else that needs direct access must be added to it.

  Requests from your own machine still share one limit, because Docker forwards them all from a single address.
- Data lives in PVCs (kind's `standard` local-path StorageClass), so it survives pod restarts and re-deploys. `kind delete cluster --name ecommerce` deletes it. The cluster doesn't share data with the Compose volumes.
- Pods wait for their database with an init container (`busybox`), and services retry Kafka on their own, so start-up order doesn't matter.

## Useful commands

```bash
kubectl -n ecommerce get pods
kubectl -n ecommerce logs deploy/order-service -f
kubectl -n ecommerce rollout restart deploy/product-service    # after `kind load` of a new image
kubectl -n ecommerce port-forward svc/postgres 5433:5432         # psql from the host
kubectl -n ecommerce port-forward svc/keycloak 8081:8080         # admin console at http://localhost:8081 (not on the ingress)
kubectl -n ecommerce port-forward svc/grafana 3000:3000          # dashboards and traces at http://localhost:3000
kubectl -n ecommerce port-forward svc/prometheus 9090:9090       # scrape targets at http://localhost:9090/targets
kind delete cluster --name ecommerce
```
