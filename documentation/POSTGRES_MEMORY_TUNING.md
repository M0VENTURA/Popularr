# PostgreSQL memory tuning for a large Popularr library

This note documents the recommended PostgreSQL settings for the reported
library size (roughly **70,000 tracks / ~5,500 albums**, 4 app workers) after
PostgreSQL crashed four times on 10 Dec (`terminated abnormally` / OOM-style
restarts at 14:01, 15:26, 19:25 and 23:40).

At that size the scans are not the biggest single consumer — **connections are**.
Each app worker builds a SQLAlchemy pool of `pool_size + max_overflow`
connections. With the defaults (10 + 20) and 4 Gunicorn workers that is up to
**120 connections** before the standalone queue worker and the APScheduler
jobstore add theirs, while stock PostgreSQL `max_connections` is **100**. The
server then refuses connections, recovery hammers the same pool, and the
process is killed under the combined memory and connection pressure.

## 1. App side (already applied in this change)

The V2 apply now writes in **500-row batches** instead of 2000, and concurrent
scan workers are capped at **2** (`features.max_concurrent_scans`). Both reduce
how many rows and connections are held at once.

For a 4-worker deployment you can also shrink the per-process pool. Either set
it in the environment (read by `db/engine.py`):

```dotenv
DB_POOL_SIZE=5
DB_POOL_OVERFLOW=5
DB_POOL_TIMEOUT=30
DB_POOL_RECYCLE_SECONDS=50
```

That is **10 connections per worker, 40 total** — comfortably inside the 100
below.

## 2. PostgreSQL settings

Recommended starting point for a host/container with **4-8 GB RAM** dedicated
to PostgreSQL. Add these to `docker-compose.yml` under the `db` service as a
`command:` list (or to `postgresql.conf`).

```yaml
services:
  db:
    image: postgres:16-alpine
    shm_size: 1gb                 # was 256mb — parallel workers can crash without it
    command:
      - postgres
      - -c
      - max_connections=100
      - -c
      - shared_buffers=1GB          # ~25% of RAM for a 4GB host
      - -c
      - effective_cache_size=3GB    # ~50-75% of RAM (planner hint only)
      - -c
      - maintenance_work_mem=256MB
      - -c
      - work_mem=8MB                # per sort/hash node; the real OOM lever
      - -c
      - wal_buffers=16MB
      - -c
      - max_wal_size=2GB
      - -c
      - min_wal_size=512MB
      - -c
      - checkpoint_completion_target=0.9
      - -c
      - random_page_cost=1.1        # SSD; lower helps big index scans
      - -c
      - effective_io_concurrency=200
```

For a **2 GB** host, halve the first three:

```
max_connections=60
shared_buffers=512MB
effective_cache_size=1536MB
maintenance_work_mem=128MB
work_mem=4MB
```

For a **16 GB** host:

```
max_connections=150
shared_buffers=4GB
effective_cache_size=12GB
maintenance_work_mem=512MB
work_mem=16MB
```

### Why these values

| Setting | Reason |
| --- | --- |
| `max_connections=100` | Must exceed the app's total pool (see above). Raising it to hide an over-large pool wastes memory: each backend has fixed overhead. |
| `shared_buffers` | The main cache. 25% of RAM is the safe default; too high on a small host starves the OS page cache and the postmaster. |
| `work_mem` | Allocated **per sort/hash node per query**, not per connection. The V2 diagnostics rewrite and album-wide genre joins are the queries that multiply it. 8MB is a safe ceiling; the 500-row batches keep each statement small. |
| `maintenance_work_mem` | Used by `VACUUM`, index builds and the bootstrap's DDL. 256MB makes post-crash recovery and the boot-time schema work much faster. |
| `shm_size` | `postgres:alpine` defaults to 64MB of `/dev/shm`. Parallel query workers exceeding it are killed — one route to `terminated abnormally`. Bump to at least 1GB. |
| `random_page_cost=1.1` | The library lives on SSD; the default 4.0 makes the planner avoid the indexes the scans rely on. |

## 3. Verify

```sql
-- Backends vs. the limit
SELECT count(*) AS used, current_setting('max_connections') AS max_conn
FROM pg_stat_activity;

-- Anything waiting on a lock (the long scan stalls)
SELECT pid, now() - pg_stat_activity.query_start AS duration, query
FROM pg_stat_activity
WHERE state <> 'idle' AND now() - pg_stat_activity.query_start > interval '1 minute';

-- Memory-relevant settings actually in effect
SHOW shared_buffers;
SHOW work_mem;
SHOW max_connections;
```

If `used` sits close to `max_conn`, lower `DB_POOL_SIZE` / `DB_POOL_OVERFLOW`
before raising `max_connections`.

## 4. Crash recovery

After an unclean stop PostgreSQL replays WAL. The application already opens a
circuit breaker on connection-level failures (`db/engine.py`) and pauses scans
until the server is accepting connections again, so a crash no longer produces
a reconnection storm. Starting PostgreSQL with the settings above (especially
`maintenance_work_mem` and `shm_size`) keeps that recovery short.
