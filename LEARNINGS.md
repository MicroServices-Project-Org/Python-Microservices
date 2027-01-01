# Learnings

What broke in this project, why, and how it was fixed, with questions to practise for interviews. Try answering each question before reading the answer.

The numbers come from local tests on one machine, not production traffic. Issue numbers (#1 to #18) are listed in the table at the end. Open work is in `KNOWN_ISSUES.md`.

## 1. Lost updates: overselling the last item (#14, PR #44)

- **Problem:** inventory read the quantity, checked it in Python, then wrote it back. Two requests could read the same value.
- **Evidence:** 25 simultaneous buyers, 5 in stock: all 25 succeeded and 4 were left.
- **Fix:** check and subtract in one statement: `UPDATE ... SET quantity = quantity - n WHERE quantity - reserved_qty >= n RETURNING`. Result: 5 succeeded, 20 rejected, 0 left.
- **Code:** `reduce_stock` in `inventory-service/app/services/inventory_service.py`

**Q: Why does one UPDATE fix it?** It locks the row. Under Postgres READ COMMITTED, a waiting UPDATE re-checks its WHERE against the newly committed row, so the stock check is never stale.

**Q: What else could you use?** `SELECT ... FOR UPDATE` (pessimistic), a version column with retries (optimistic), or SERIALIZABLE with retries. The single UPDATE is simplest when the rule fits in a WHERE clause.

**Q: Why didn't unit tests catch it?** They mock the database, so there is no concurrency. CI now also runs race tests against a real Postgres (`tests/integration/`). To trust such a test, put the bug back and check that it fails.

## 2. A transaction can't span two services (#15, PR #45)

- **Problem:** order-service ignored a failed stock reduction and confirmed the order anyway. A crash or failed commit could also lose stock.
- **Fix (a small saga):** save the order as `PENDING`, reserve stock, then set `CONFIRMED`. A background job releases the stock of orders stuck in `PENDING`.
- **Evidence:** inventory took the stock after order-service had timed out. The job gave it back and cancelled the order.
- **Code:** `create_order` in `order_service.py`, and `pending_orders.py`

**Q: Why not two-phase commit?** It holds locks while waiting on every participant, blocks if the coordinator dies, and doesn't work over plain HTTP. A saga uses local transactions plus compensating actions, and accepts a short inconsistent period.

**Q: Why save PENDING before calling inventory?** After a crash, that row is the only record that stock might be reserved. Without it, nothing knows what to clean up.

**Q: What does a timeout tell you?** Nothing about the result: the request may have succeeded. So treat it as "unknown", never as "failed".

## 3. Idempotency: making retries safe (#15 and #16, PRs #45 and #46)

- **Problem:** the gateway gave up after 10s, but the order still went through. Trying again created two confirmed orders and took the stock twice.
- **Fix, client to order-service:** an `Idempotency-Key` header. The key is saved in the same transaction as the order, with a hash of the request.
- **Fix, order-service to inventory:** the reservation is keyed by order number, so it can be retried.
- **Evidence:** 12 simultaneous requests with one key created one order.

**Q: Two requests with the same key arrive together?** The key is a primary key and the insert uses `ON CONFLICT DO NOTHING`. The second insert waits for the first to commit, inserts nothing, and returns the original order.

**Q: Why store a hash of the request?** To catch a client reusing a key for a different order (422), instead of silently returning the wrong one.

**Q: A release arrives before the delayed reservation?** The release leaves a marker, so the late reservation gets a 409. An advisory lock per order stops the two from overlapping.

**Q: Inventory times out. Why cancel the order later instead of confirming it?** The customer was already told it couldn't be confirmed, and may have bought elsewhere, so cancelling is the safe choice. The cost: they wait about 2 minutes for a final answer, then must order again with a new key. The alternative is to return `202 Accepted` straight away and confirm in the background. That is smoother for the customer, but the client must handle a "processing" state.

**Q: When should a client use a new key?** Only after a final answer, such as "was cancelled". While the first order is still pending, a new key counts as a new order, so stock could be reserved twice for a while.

## 4. Timeouts must shrink as you go deeper (#16, PR #46)

- **Problem:** the gateway waited 10s, but order-service could spend about 50s retrying behind it.
- **Fix:** one 8s deadline shared by all of an order's inventory calls, so order-service answers first.

**Q: Why a deadline instead of a timeout per call?** Per-call timeouts add up across retries. A deadline limits the total.

**Q: When is a retry dangerous?** When the operation isn't idempotent, or when many clients retry at once and overload a struggling service. Use backoff, a retry limit, and a circuit breaker.

## 5. Transactional outbox

- **Problem:** saving an order and publishing to Kafka are two systems, so one can succeed without the other.
- **Pattern:** write the event to an `outbox` table in the order's transaction. A worker publishes it later.

**Q: What delivery guarantee is that?** At least once: a crash after publishing but before marking it sent will publish it again. Consumers must be idempotent (Redis `SET NX` for emails, `processed_events` for restocking).

**Q: Known weakness here?** With two replicas, both workers can publish the same event. `FOR UPDATE SKIP LOCKED` is the planned fix (TODO 6).

## 6. When the commit actually happens

- In FastAPI 0.118+, code after `yield` in a dependency runs after the response is sent. Our `get_db()` commits there, so a failed commit could follow a 201.
- **Lesson:** commit explicitly wherever the caller must know that the write succeeded.

## 7. Deadlocks from lock order

- Order X locks product 1 then 2, order Y locks 2 then 1, and each waits for the other.
- **Fix:** always lock in the same order. Reservations sort items by product ID.

## 8. Health checks and startup

- Elasticsearch took about 88s to start, but its healthcheck allowed about 83s, so Compose never started the services that depend on it.
- **Lesson:** separate "still starting" from "broken" (`start_period` in Compose, startup probes in Kubernetes).

## 9. Design choice: REST or gRPC?

- **Choice:** REST for calls between services, Kafka for events. gRPC is used only to export traces.
- **Why:** few internal calls, a simple HTTP gateway, and database and LLM time probably outweigh JSON overhead (not measured).
- **I'd switch if:** traces showed serialization cost, we needed streaming, or many teams needed strict contracts.

## 10. Surviving a Kafka outage (#8, PR #33)

- **Problem:** with Kafka down, consumers died silently at startup, product-service refused to start, the outbox never restarted its producer, and retry logs reached about 700 MB per service.
- **Fix:** consumers run in a retry loop, services start without Kafka and reconnect in the background, and repeated log lines are limited to one per 60s.

**Q: Should a service start when a dependency is down?** If it can still do useful work, yes: start, report the problem, and keep retrying. Otherwise one outage spreads to every service.

**Q: What happens to events during the outage?** Order events wait in the outbox. Product events are skipped, and Search's reconcile job repairs the difference from the source of truth.

## 11. Consuming events without losing or repeating them (#11, PR #38)

- **Problem:** cancelling an order never gave the stock back.
- **Fix:** inventory consumes `order-cancelled`, and writes a `processed_events` row in the same transaction as the stock update. It commits the Kafka offset only after that transaction.

**Q: Why commit the offset last?** If the service crashes in between, Kafka sends the event again. Committing first would lose it.

**Q: Then why isn't stock added twice?** The second delivery finds the `processed_events` row and changes nothing. At-least-once delivery plus an idempotent consumer gives an effect of exactly once.

## 12. Async SQLAlchemy and lazy loading (#6, PR #31)

- **Problem:** cancelling an order always returned 500 and rolled back. The update expired `updated_at`, and reading it while building the response triggered a hidden query (`MissingGreenlet`).
- **Fix:** refresh the needed fields before returning.

**Q: Why does this only fail in async code?** A lazy load is a hidden database call. Sync code simply blocks on it, but async SQLAlchemy can't run it outside an awaited call. Load what the response needs explicitly (`refresh`, `selectinload`).

## 13. Tests must not depend on your machine (#5 and #9, PRs #27 and #35)

- **Problem:** tests read the developer's `.env`, so one local setting failed 21 gateway tests. Tests also wrote fake errors into the real log files, which were shipped to Loki.
- **Fix:** each `conftest.py` loads default settings and sends logs to a temp folder, before the app is imported.

**Q: "It passes in CI but fails for me." Where do you look?** Environment differences first: `.env` files, shell variables, versions, and state shared through files or databases.

## 14. Treat LLM output as untrusted input (#1 and #12, PRs #29 and #37)

- **Problem:** recommendations could include the product the customer asked about, and caching was documented but never built.
- **Fix:** parse the reply as JSON, keep only products that exist in the catalog, and take price and ID from the catalog. The filter runs in code even though the prompt also asks for it. Cached results use versioned keys that change on every product update.

**Q: Why not just improve the prompt?** A prompt lowers the chance of a bad answer. Only code can guarantee one isn't shown.

**Q: How do you invalidate many cache keys at once?** Put a version number in the key and increase it. Old entries are never read again and expire on their own.

## 15. State machines: one place to change status (#17, PR #47)

- **Problem:** two endpoints could cancel an order, but only `/cancel` published the event that gives the stock back. `/status` also accepted impossible changes, such as `CANCELLED` back to `CONFIRMED`.
- **Also found:** neither endpoint locked the order. When a cancel and a ship arrived together, both succeeded in 15 out of 15 tries, so an order could be shipped and have its stock given back.
- **Fix:** a table of allowed changes, one function that applies them and publishes the event, and a row lock (`SELECT ... FOR UPDATE`) before checking the status.
- **Code:** `_change_status` in `order-service/app/services/order_service.py`

**Q: Isn't the table of allowed changes enough?** No. Two requests can both read `CONFIRMED`, and both changes are valid from there. The lock makes the second one wait and then see the new status.

**Q: Why a lock here, but a single UPDATE for stock?** Cancelling also writes an event that needs the order's items, so there is more to do than one statement. `UPDATE ... WHERE status = 'CONFIRMED'` followed by the event, in one transaction, would also work.

## 16. Finding the real client behind a proxy (PR #49)

- **Problem:** in Kubernetes, one client could use up the gateway's rate limit for everyone, because every request seemed to come from the ingress (Traefik).
- **Fix:** three settings, each needed for a different reason: keep the client's address on the way into the cluster (`externalTrafficPolicy: Local`), read it from `X-Forwarded-For` on the gateway, and let only the ingress reach the gateway (NetworkPolicy).
- **Evidence:** client A sent 20 requests against a limit of 15. Before, client B's first request was blocked. Reading the header alone changed nothing, because Kubernetes had already replaced the address.

**Q: Why not just trust `X-Forwarded-For`?** Any client can send it. Trust it only from your own proxy, and use the last address that isn't one of your proxies.

**Q: What does `externalTrafficPolicy: Local` cost?** Only nodes running an ingress pod accept traffic, so load can be uneven. Run the ingress on several nodes.

**Also found:** the Helm chart silently ignored `service.type`, so Helm waited for a load balancer that never came. Check what a chart actually renders with `helm template`.

## 17. One login server, two addresses (Keycloak in Kubernetes, PR #50)

- **Problem:** a token contains the address of the server that issued it, and the gateway checks it. Clients reach Keycloak at `http://localhost:8080`, but inside the gateway's pod, `localhost` is the pod itself.
- **Fix:** give Keycloak a fixed public address (`KC_HOSTNAME_URL`), serve it through the same ingress as the gateway, and let the gateway fetch the signing keys from the in-cluster address.

**Q: Does the gateway ask Keycloak about every request?** No. It fetches the public keys once, keeps them, and checks each token's signature itself. In a test, a token still worked while Keycloak was restarting. The downside: a token can't be cancelled before it expires, so keep its lifetime short.

**Q: Why check the issuer if the signature is valid?** So a token from another login server is refused. Even another realm on the same Keycloak has its own keys and issuer: its token got a 401.

**Also learned:** a starved machine looks like a broken setup. Keycloak took minutes to start and requests timed out next to the Compose stack, but it started in 26 seconds with enough memory. Check memory and swapping before changing the config.

## 18. Replacing a pod without losing requests (#18, PR #51)

- **Problem:** during a rollout, about one second of requests to the gateway failed with a 502 or got no answer.
- **Cause:** when Kubernetes stops a pod, it tells the pod to exit and tells everyone else to stop using it at the same time. The gateway exited before Traefik had heard.
- **Fix:** a `preStop` delay keeps the old pod serving for 5 more seconds.
- **Evidence:** over 3 rollouts before the fix, 126 of 2,134 requests failed. Over 8 rollouts after it, 0 of 4,665 did.

**Q: The new pod was ready before the old one stopped. Why did requests still fail?** A readiness probe protects the start of a pod's life, not the end. The end needs a delay, and an app that finishes its open requests when told to stop.

**Q: Why did only the gateway need it?** Traefik keeps its own list of pod addresses and was slow to update it. Calls inside the cluster go through a Service, whose rules changed fast enough that product-service lost nothing in the same test.

**Also learned:** a request every half second barely showed the problem. About 40 a second made it obvious, on a machine with nothing else running.

## 19. Checking who may do what (#19 step 1, PR #54)

- **Problem:** the gateway checked that a token was valid, but not what its owner was allowed to do. Any customer could change prices and stock. Knowing who someone is (authentication) is not the same as knowing what they may do (authorization).
- **Fix:** a short list of what any logged-in user may call (`api-gateway/app/auth/roles.py`). Everything else needs `admin`, so an endpoint someone forgets to list is closed, not open.

**Q: Why wasn't checking the role enough?** The gateway decoded the path, checked it, and forwarded it without encoding it again. The backend could then read a different path than the one checked: an encoded `cancel` URL reached the set-status endpoint, and `%2e%2e` (`..`) led to the list of all orders. The gateway now encodes the path again and refuses `..`. Whoever checks a request and whoever acts on it must read it the same way.

**Q: 401 or 403?** 401 means "I don't know who you are", 403 means "I know, and you may not".

## 20. Smaller lessons

- **"No data" is not zero (PR #53):** the error-rate panel was empty when there were no errors, which looks the same as broken monitoring. In PromQL, `rate()` of a series that doesn't exist returns nothing, so add `or 0 * <total>`.
- **Let Prometheus find its targets (PR #53):** pods come and go in Kubernetes, so Prometheus asks its API for pods with a certain annotation instead of using a fixed list.
- **Python buffers its output in containers (PR #52):** `print()` output didn't show in `docker logs`, because Python holds it back when it isn't writing to a terminal. Set `PYTHONUNBUFFERED=1`, or the last lines before a crash can be lost. Request lines were missing too, but for another reason: our logging setup turns them off. One symptom can have two causes, so test again after the fix.
- **Test with realistic input (#7):** autocomplete returned 500 for any query with a space, such as `iPhone 15`.
- **Docs and code drift apart (#1, #3, #4, #13):** the docs described a cache, an LLM provider, and low-stock alerts that didn't exist. Build the feature or delete the claim.
- **External services change (PR #29):** Groq retired our default model, and every call failed with a 404. Make such values configurable, and write down how to replace them.
- **Test the healthcheck itself (PR #26):** Keycloak's never passed: no `curl` in the image, the wrong port, and health endpoints turned off.
- **Closing a bug as "could not reproduce" is fine (#10):** record what you tried and what to do if it returns. Here that is a watchdog that recreates a consumer with no partitions.

## Practice: a 60-second story

> "Our order service could confirm orders without taking stock. I reproduced the underlying race with 25 simultaneous buyers and 5 items: all 25 succeeded. First I made the stock update atomic. Then, because a transaction can't span two services, I saved orders as pending, made the reservation idempotent, and added a job that releases stock after a crash or timeout. After that, 12 simultaneous orders for 3 items confirmed exactly 3."

Likely follow-ups: What if the cleanup job crashes? What if inventory is down for an hour? How would you monitor stuck orders? What changes with 10 replicas?

## All fixed issues

| # | Issue | PR | Lesson |
|---|---|---|---|
| 1 | AI Service Redis cache was documented but not implemented | #29 | 14, 20 |
| 2 | Duplicate reconcile job in Search Service ran every sync twice | #25 | |
| 3 | Broken links in the README's "Service Documentation" table | #24 | 20 |
| 4 | AI Service defaulted to Gemini instead of Groq, and listed an OpenAI provider that didn't exist | #22 | 20 |
| 5 | Unit tests read the developer's local `.env` | #27 | 13 |
| 6 | Order `/cancel` and `/status` always returned 500, and cancelling twice queued a second event | #31 | 12 |
| 7 | Search autocomplete returned 500 for queries containing a space | #32 | 20 |
| 8 | Kafka outages flooded logs, silently killed consumers, and stopped product-service from starting | #33 | 10 |
| 9 | Unit tests wrote fake errors into the real service logs, which went to Loki | #35 | 13 |
| 10 | Kafka consumer seemed stuck after an unclean restart (closed, could not reproduce) | #37 | 20 |
| 11 | Cancelling an order didn't restock inventory | #38 | 11 |
| 12 | AI recommendations could include the product you asked about | #37 | 14 |
| 13 | Low-stock alerts were documented and consumed, but nothing published them. Feature removed | #39 | 20 |
| 14 | Simultaneous orders could oversell the last item | #44 | 1 |
| 15 | Orders were confirmed even when the stock reduction failed | #45 | 2 |
| 16 | A slow order could still go through after a gateway timeout, so trying again created a second order | #46 | 3, 4 |
| 17 | Setting an order's status to `CANCELLED` didn't restock, and invalid status changes were accepted | #47 | 15 |
| 18 | Requests failed for about a second while the gateway pod was replaced in Kubernetes | #51 | 18 |
| 19 | Any logged-in user could do what only an admin should (step 1: roles in the gateway) | #54 | 19 |
| — | Keycloak healthcheck never passed | #26 | 20 |
| — | Groq retired the default model | #29 | 20 |
| — | `app/config.py` used the wrong pydantic config type | #30 | |
| — | In Kubernetes, all clients shared one gateway rate limit | #49 | 16 |
| — | The first `k8s/deploy.sh` could time out, because the Traefik chart ignored `service.type` | #49 | 16 |
| — | `print()` output of the Python services reached `docker logs` late or never | #52 | 20 |

Finished roadmap items: named volumes (#41), all services in Docker Compose (#40), tracing for the Java search service (#42), the Kubernetes core (#43), Keycloak in Kubernetes (#50), and metrics and traces in Kubernetes (#53).
