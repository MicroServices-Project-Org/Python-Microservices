# Known Issues & TODOs

Only work that still needs doing. Fixed issues and what we learned from them are in [`LEARNINGS.md`](LEARNINGS.md).

- **Adding a bug:** reproduce it first. The next issue number is **18**; numbers are never reused.
- **Fixing one:** remove it from here, and add a row with the PR number (and a lesson, if there is one) to `LEARNINGS.md`.

# Bugs

## 17. Setting an order's status to CANCELLED doesn't restock

`PATCH /api/orders/{id}/status` accepts `CANCELLED`, but unlike `/cancel` it publishes no `order-cancelled` event, so the stock isn't given back and no email is sent. It also allows other invalid changes, such as `CANCELLED` back to `CONFIRMED`.

- **Reproduced (2026-12-26):** through `/status`, stock stayed at 8 with no event. Through `/cancel`, it went back to 10 with one event.
- **Fix:** allow only valid status changes, and send `CANCELLED` through `cancel_order()`.

# Small tasks

- [ ] Elasticsearch healthcheck: add `start_period: 120s` in `docker-compose.yml`. It took ~88s to start on a busy machine, and Compose gave up at 83s without starting search-service and api-gateway.
- [ ] CI: add a separate job that runs the stock race tests against a real Postgres. The unit tests mock the database.

# Roadmap

In order: 5 and 6 need 4, and 7 needs 5.

## TODO 4. Kubernetes on kind (core done in #43)

- [ ] **Observability:** Tempo (then drop `OTEL_SDK_DISABLED` and `MANAGEMENT_TRACING_ENABLED=false`), Prometheus with pod discovery, Loki + Promtail reading pod stdout, and Grafana.
- [ ] **Keycloak**, so `AUTH_ENABLED=true` works in the cluster. Serve it through the ingress, because clients and the gateway must see the same issuer URL.
- [ ] **Rate limiting:** all clients share one limit, because every request comes from Traefik's pod IP. Key on `X-Forwarded-For` (trusting only the ingress), or limit in Traefik.

## TODO 5. Helm chart

- [ ] Chart under `helm/` with templated image tags, replicas, resources, and hostnames.
- [ ] `values-local.yaml` (kind: local images, standard StorageClass, auth off) and `values-cloud.yaml` (ECR images, gp3 StorageClass, auth on, ingress with TLS).
- [ ] Consider Bitnami subcharts for Postgres, Mongo, Redis, and Kafka.

## TODO 6. Autoscaling (HPA)

Fix these first, because they break with more than one replica:

- [ ] **Outbox worker:** two order-service pods publish the same event twice. Select rows with `.with_for_update(skip_locked=True)`, or run the worker as its own single-replica Deployment.
- [ ] **Gateway rate limit:** counted in memory, so N pods allow N × the limit. Point slowapi at Redis (`storage_uri`).
- [ ] **Search reconcile job:** runs on every replica. Add ShedLock, or make it a CronJob.
- [ ] **Schema creation:** two pods starting on an empty database or Elasticsearch both create the schema, and one crashes before succeeding on restart (seen on kind with order, inventory, and search). Use migrations (Alembic) or an init Job, and create the search index once.
- [ ] **Kafka partitions:** topics get 1 partition, so extra consumers sit idle. Pre-create topics with more, or set `KAFKA_NUM_PARTITIONS`.

Then:

- [ ] Set CPU requests and limits, install metrics-server on kind, and add HPAs for `api-gateway`, `product-service`, `order-service`, and `search-service`.
- [ ] Show scaling with a load generator (k6 or hey) and a Grafana panel for replica count.

## TODO 7. Deploy to EKS

- [ ] Create the cluster (`eksctl` or Terraform) with the EBS CSI driver and AWS Load Balancer Controller.
- [ ] Build and push images to ECR from `ci.yml` on merge to `main` (also completes README Phase 9).
- [ ] Keep secrets in AWS Secrets Manager through External Secrets Operator.
- [ ] Choose managed services (RDS, MSK, OpenSearch, ElastiCache) or in-cluster StatefulSets. Managed is more realistic but costs more, so plan to tear everything down.
- [ ] Run Keycloak in production mode (`start`, not `start-dev`) with a real database.
