# Light Task Service

A small service that processes light tasks over HTTP, built to answer two
questions: **task queue or HTTP?** and **how long is the HTTP timeout?**

Both endpoints do the identical work, so you can feel the difference:

| | `POST /v1/process` | `POST /v1/jobs` |
|---|---|---|
| Shape | 200 with the result | 202 + job id, then poll |
| Round trips | 1 | 2+ |
| Budget | 3s (handler) | 30s (job) |
| Socket held open | yes, for the whole task | no |
| Client complexity | none | poll loop, backoff, id tracking |
| Survives a restart | n/a | **no** — see [Limits](#what-this-deliberately-does-not-do) |

## Quick start

```bash
make install
make serve      # http://127.0.0.1:8000  (interactive docs at /docs)
make demo       # in another shell: exercises both paths
make test
```

## Which one should you use?

**Use `POST /v1/process`.** Synchronous HTTP is the right default for light
work. A task queue means running a broker (Redis/RabbitMQ/SQS), a separate
worker process, and a result backend — three more things to deploy,
monitor, and debug — and for a task that finishes in milliseconds it buys
you nothing the handler doesn't already do.

Reach for a queue when any of these becomes true:

| Signal | Threshold |
|---|---|
| Duration | More than a few seconds |
| Loss tolerance | Work must survive a crash or redeploy |
| Retries | Needs automatic retry, backoff, or a dead-letter path |
| Load shape | Spiky — you want a buffer instead of shedding requests |
| Caller need | Fire-and-forget; nobody is waiting |
| Fan-out | One request spawns many units of work |

`POST /v1/jobs` is the migration path, and the reason starting with HTTP
costs you nothing: when you outgrow in-process jobs, swap `JobStore` for a
real broker and **the HTTP contract does not change**. Clients still POST
and poll. See [`app/jobs.py`](app/jobs.py) for exactly what the swap buys.

## How long is the HTTP timeout?

There isn't one number, and that's the real answer. A request crosses
several layers, each with its own timeout, and **the shortest one wins** —
often one you never configured.

Defaults worth memorizing:

| Layer | Default |
|---|---|
| Python `requests` | **none — hangs forever** |
| Python `httpx` | 5s |
| Go `http.Client{}` / `http.Server{}` | **none** (zero value) |
| Node `http.Server` | 300s request, 60s headers, 5s keep-alive |
| gunicorn worker | 30s |
| nginx `proxy_read_timeout` | 60s |
| ingress-nginx | 60s |
| AWS ALB idle | 60s |
| Cloudflare | 100s, then a 524 |
| Heroku router | 30s, hard |
| AWS API Gateway (REST) | 29s cap |
| Google Cloud Run | 300s default, 3600s max |

Note how many land on **30–60s**. Behind almost any proxy or load
balancer, assume ~60s is your real ceiling no matter what your app says.

### The fix: budget it, innermost shortest

[`app/config.py`](app/config.py) defines the whole ladder in one place and
**refuses to boot if it's inverted**:

```
handler (3s)  <  server (5s)  <  proxy (10s)  <  client (15s)
```

The innermost layer gives up first, so failure is a clean error you can act
on instead of a severed connection. `GET /healthz` reports the live budget.

Watch it work — a 5s task against a 3s budget:

```
$ curl -X POST localhost:8000/v1/process -d '{"text":"hi","delay_ms":5000}'
{"detail":{"error":"handler_timeout",
           "message":"Task exceeded the 3.0s handler budget.
                      Work this slow belongs on POST /v1/jobs instead."}}
[HTTP 504, 3.002376s]
```

3.002s, with an actionable body. Without `asyncio.wait_for` in the handler,
that request runs until some outer layer kills it and the caller gets an
opaque 502.

The same task on `/v1/jobs` **succeeds** — it isn't holding a socket open,
so it gets the longer budget. That is the entire trade in one example.

## Layout

```
app/config.py    the timeout budget, validated at boot
app/tasks.py     the unit of work (and when inline CPU work stops being ok)
app/jobs.py      in-process job store: backpressure, timeouts, drain
app/main.py      both endpoints, /healthz, timing middleware
serve.py         entrypoint that sets the server-layer timeouts explicitly
client_example.py  a correct client, with backoff and an explicit timeout
```

## Things worth reading the code for

- **`asyncio.wait_for` in the handler** (`main.py`) — the load-bearing line.
- **Strong task references** (`jobs.py`) — a bare `create_task` can be
  garbage-collected mid-flight. Classic asyncio bug.
- **Graceful shutdown** (`lifespan` + `drain`) — SIGTERM during a 2s job
  waits ~1993ms for it, then exits. Verified, not assumed.
- **A failed job doesn't kill the server** — `_run` catches broadly on
  purpose; `/healthz` stays green.
- **Bounded job store** — eviction never drops still-running work.

## What this deliberately does not do

The in-process store is the smallest honest version of a queue. It gives
you none of:

- **Durability** — jobs live in a dict; a restart loses them
- **Retries / dead-lettering** — a failure is final
- **Distribution** — workers can't scale past this one process
- **Visibility** — no queue depth, no stuck-job alerting

Wanting any of those four is the signal to graduate to a real broker.

## Configuration

Every value is an env var; see `app/config.py`.

```bash
HANDLER_TIMEOUT_S=1.0 JOB_CONCURRENCY=8 PORT=9000 python3 serve.py
```
