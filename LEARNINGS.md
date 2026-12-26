# Learnings

What broke in this project, why, and how it was fixed, with questions to practise for interviews. Try answering each question before reading the answer.

The numbers come from local tests on one machine, not production traffic. Issue numbers refer to `KNOWN_ISSUES.md`.

## 1. Lost updates: overselling the last item (#14, PR #44)

- **Problem:** inventory read the quantity, checked it in Python, then wrote it back. Two requests could read the same value.
- **Evidence:** 25 simultaneous buyers, 5 in stock: all 25 succeeded and 4 were left.
- **Fix:** check and subtract in one statement: `UPDATE ... SET quantity = quantity - n WHERE quantity - reserved_qty >= n RETURNING`. Result: 5 succeeded, 20 rejected, 0 left.
- **Code:** `reduce_stock` in `inventory-service/app/services/inventory_service.py`

**Q: Why does one UPDATE fix it?** It locks the row. Under Postgres READ COMMITTED, a waiting UPDATE re-checks its WHERE against the newly committed row, so the stock check is never stale.

**Q: What else could you use?** `SELECT ... FOR UPDATE` (pessimistic), a version column with retries (optimistic), or SERIALIZABLE with retries. The single UPDATE is simplest when the rule fits in a WHERE clause.

**Q: Why didn't unit tests catch it?** They mock the database, so there is no concurrency. It needed a real Postgres.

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

## Practice: a 60-second story

> "Our order service could confirm orders without taking stock. I reproduced the underlying race with 25 simultaneous buyers and 5 items: all 25 succeeded. First I made the stock update atomic. Then, because a transaction can't span two services, I saved orders as pending, made the reservation idempotent, and added a job that releases stock after a crash or timeout. After that, 12 simultaneous orders for 3 items confirmed exactly 3."

Likely follow-ups: What if the cleanup job crashes? What if inventory is down for an hour? How would you monitor stuck orders? What changes with 10 replicas?
