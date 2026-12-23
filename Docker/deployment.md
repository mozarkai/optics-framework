#  Optics Framework API Deployment Guide


This guide outlines how to deploy the Optics API and MCP server using Docker:

1. **Production (REST API)**: Uses the published `optics-framework` from PyPI (see `prod/Dockerfile`)
2. **Development (REST API)**: Uses a locally built `.whl` package from the Poetry-managed `optics-framework` source (see `dev/Dockerfile`)
3. **MCP (HTTP transport)**: Uses separate images under `mcp/` that install `optics-framework[mcp]` and run `optics mcp --transport http` on port **8090**

---

## 📦 Prerequisites

- Docker Desktop installed and running
- Python 3.12+ and [Poetry](https://python-poetry.org/docs/)
- A working internet connection for production mode (to pull from PyPI)
- Access to the `optics-framework` source repo for development mode

Run the build commands below from the repository root. The Dockerfiles copy the lockfile and pinning script from that build context.

## CI images on GitHub Container Registry

The [Docker images workflow](../.github/workflows/docker-images.yml) builds one wheel, installs it in both images, and verifies the installed wheel, Tesseract OCR, and each server before publishing. Container scan reports are available as workflow artifacts.

| Image | Registry name | Local smoke check |
| --- | --- | --- |
| REST API | `ghcr.io/mozarkai/optics-api` | `GET /health` on port 8000 |
| MCP over HTTP | `ghcr.io/mozarkai/optics-mcp` | List tools at `/mcp` on port 8090 |

Images are published for `linux/amd64` with the `pytesseract` backend. Use `edge-pytesseract` for the latest published `main` build, `sha-<full-commit>-pytesseract` for a particular commit, or `<version>-pytesseract` for a release. Use the digest printed by the publish job to pin an image exactly.

```sh
docker run --rm -p 127.0.0.1:8000:8000 -e OPTICS_ALLOWED_HOSTS=localhost \
  ghcr.io/mozarkai/optics-api:edge-pytesseract
```

Publishing is enabled by setting the upstream repository variable `OPTICS_PUBLISH_IMAGES` to `true`. Let an upstream `main` push create both GHCR packages before publishing a release. Packages start private. Set their visibility to public if anonymous pulls are intended, then verify that both digests can be pulled and started. Pull requests and manual workflow runs only verify images. If a release push partially fails, rerun the failed publish job within seven days to reuse the original verified images.

---

## ✅ Deployment Mode 1: Production (PyPI Version)

### 📁 Folder Structure
```
prod/
└── Dockerfile
```

### Build
```sh
docker build -f Docker/prod/Dockerfile -t optics-api-prod .
```

### Run
```sh
docker run -d -p 127.0.0.1:8000:8000 -e OPTICS_ALLOWED_HOSTS=localhost --name optics-api-prod optics-api-prod
```

`OPTICS_ALLOWED_HOSTS` lists the host names the server answers besides loopback names; an entry may be a pattern such as `*.example.com`, but a wildcard must keep a domain after it: `*` or `*.com` is refused at startup. Inside a container the server binds `0.0.0.0`, so without it a web page that rebinds its domain to `127.0.0.1` can reach the API.

To share the server, set `OPTICS_API_TOKEN` (for example `-e OPTICS_API_TOKEN=$(openssl rand -hex 32)`). Every request then needs `Authorization: Bearer <token>`, or it gets `401`; only `/`, `/health` and the probes `/livez` and `/readyz` stay open, for health checks. To tell callers apart, set `OPTICS_API_TOKENS` instead, one `name:token` pair per caller (`alice:<token>,bob:<token>`): a caller then reaches only the sessions it started, and `OPTICS_MAX_SESSIONS_PER_CALLER` limits how many it runs at once. With neither set, the server asks for no token.

#### Probes, session limit, drain and metrics

These come in the releases after 1.11.7. The `app` and `mcp` images install the release their Dockerfiles pin, 1.11.7 today, so they have none of them until the pin moves; `dev` and `mcp-dev` build this checkout's wheel and have them all.

- `/livez` answers `200` while the process serves: a liveness probe.
- `/readyz` answers `200` (`{"status": "ready"}`) while the server takes new sessions, and `503` (`full` or `draining`) when it holds `OPTICS_MAX_SESSIONS` sessions or is shutting down: a readiness probe, so a load balancer sends new sessions elsewhere. The compose healthchecks of `dev` and `mcp-dev`, which install this repository's wheel, call it, so a full or draining server shows as `unhealthy`. `app` and `mcp` install the release their Dockerfiles pin, which has no `/readyz` yet, so they keep `/health` and a port check until the pin includes it. An orchestrator that replaces unhealthy containers, such as Docker Swarm, should check `/livez` instead.
- `OPTICS_MAX_SESSIONS` is how many sessions one process holds at once; `0`, the default, is no limit. With `UVICORN_WORKERS` above 1 it applies to each worker.
- `OPTICS_DRAIN_TIMEOUT_S`: the first SIGTERM refuses new sessions and waits up to this many seconds for the open ones to end; a second SIGTERM stops at once. `0`, the default, stops at once. Docker kills a container 10 s after its SIGTERM, so give it more time than the drain: `docker stop -t <seconds>`, or `stop_grace_period` in compose. With `UVICORN_WORKERS` above 1 the server passes the SIGTERM, and a second one, on to every worker, and each drains its own sessions. Send it to the server process alone, as `docker stop` does: a worker that also gets it straight from a signal to the whole process group counts two SIGTERMs and stops at once.
- `OPTICS_KEEP_ALIVE_S` (or `optics serve --keep-alive <seconds>`): how long an idle kept-alive connection stays open. The default is 5 s. A proxy that keeps a pool of connections to the server should close an idle one before the server does: set this above the proxy's own idle time.
- `/metrics` serves Prometheus metrics, behind the token when one is set. It needs the `metrics` extra (`pip install 'optics-framework[metrics]'`) and answers `501` with that command without it. The images install `optics-framework` without the extra, so add `[metrics]` to the Dockerfile's install line to scrape them. With `UVICORN_WORKERS` above 1, the worker that answers a scrape adds up the samples of every worker, which they write to a new folder that the server removes when it stops (in `PROMETHEUS_MULTIPROC_DIR` when that is set, else in the system's temp folder): `optics_sessions_open` counts the live workers only, the requests and keywords of a worker that has exited still count, and the `process_*` figures, which would be those of one worker, are left out. One process, and `optics mcp`, report only their own samples, even with `PROMETHEUS_MULTIPROC_DIR` set.

To limit how fast callers send requests, set `OPTICS_RATE_LIMIT` (for example `120/min`; the units are `s`, `min` and `hour`). Each named caller of `OPTICS_API_TOKENS` has its own count; with one shared token or none, each client address has one. To slow down token guessing, set `OPTICS_AUTH_FAIL_LIMIT` (for example `10/min`): each `401` counts against the client address, and once the address is out of tries it gets `429` before its token is read, a good token included. Over a limit, the server answers `429` with `Retry-After` in seconds. `/`, `/health`, `/livez` and `/readyz` are never limited, and a value that cannot be read stops the server at startup. The counts live in one process, so each of `--workers N` counts on its own. Behind a reverse proxy every request comes from the proxy's address, and one client that sends wrong tokens locks out all others: set `FORWARDED_ALLOW_IPS` to the proxy's address so that the server reads the client's address from `X-Forwarded-For`. Never set it to `*`: any client could then name its own address and skip both limits.

#### Vision Backend Selection
The production Dockerfile supports multiple vision backends via the `VISION_BACKEND` build argument (default: `easyocr`). Supported values:

- `easyocr` (default)
- `google-vision`
- `pytesseract`

Example (Google Vision):
```sh
docker build -f Docker/prod/Dockerfile --build-arg VISION_BACKEND=google-vision -t optics-api-prod .
```

If using Google Vision, mount your service account JSON and set the env variable:
```sh
docker run -d -p 127.0.0.1:8000:8000 -e OPTICS_ALLOWED_HOSTS=localhost \
  -e GOOGLE_APPLICATION_CREDENTIALS=/app/service-account.json \
  -v /path/to/service-account.json:/app/service-account.json \
  --name optics-api-prod optics-api-prod
```


## ✅ Deployment Mode 2: Development (Local .whl)

### Build the .whl package
```sh
poetry build --format wheel
```

### Build (use the filename from `dist/`)
```sh
docker build -f Docker/dev/Dockerfile \
  --build-arg WHL_FILE=optics_framework-0.x.x-py3-none-any.whl \
  -t optics-api-dev .
```

### Run
```sh
docker run -d -p 127.0.0.1:8000:8000 -e OPTICS_ALLOWED_HOSTS=localhost --name optics-api-dev optics-api-dev
```

#### Vision Backend Selection
Same as production: use `--build-arg VISION_BACKEND=...` to select the backend.

#### Appium Localhost Note
If running Appium on your host machine, use this URL in your config:

```
appium_url: "http://host.docker.internal:4723"
```

---

## ✅ Deployment Mode 3: MCP Server (HTTP transport)

The MCP images expose the optics keyword engine over the [Model Context Protocol](https://modelcontextprotocol.io) at `http://<host>:8090/mcp`. Containerized MCP always uses **HTTP transport** (not stdio). Sessions are **not shared** with `optics serve` even if both containers run.

### 📁 Folder Structure
```
mcp/
├── prod/
│   └── Dockerfile
└── dev/
    └── Dockerfile
```

### Production MCP (PyPI)

#### Build
```sh
cd /path/to/optics-framework
docker build -f Docker/mcp/prod/Dockerfile -t optics-mcp-prod .
```

#### Run
```sh
docker run -d -p 127.0.0.1:8090:8090 -e OPTICS_ALLOWED_HOSTS=localhost --name optics-mcp-prod optics-mcp-prod
```

The server has the same guards as the REST API (`OPTICS_API_TOKEN` or `OPTICS_API_TOKENS`, `OPTICS_CORS_ORIGINS`, `OPTICS_ALLOWED_HOSTS`). Once a token is set, every request needs `Authorization: Bearer <token>`, which an MCP client sends from the `headers` of its server entry; only the probes `/livez` and `/readyz` stay open, and `/readyz` answers `503` while the server drains or holds `OPTICS_MAX_SESSIONS` sessions. `/metrics` serves Prometheus metrics behind the token when the image has the `metrics` extra (`optics-framework[mcp,metrics]`). With `OPTICS_DRAIN_TIMEOUT_S` set to a number of seconds, the first SIGTERM refuses new sessions and waits up to that long for the open ones to end; a second SIGTERM stops at once. The probes, the drain and `/metrics` come in the releases after 1.11.7, which the prod Dockerfile pins; the `mcp-dev` image, built from this checkout, has them. With `OPTICS_API_TOKENS`, a session belongs to the caller whose token started it, on any connection, and `OPTICS_MAX_SESSIONS_PER_CALLER` limits how many sessions each caller runs at once, as on `optics serve`. `OPTICS_RATE_LIMIT` and `OPTICS_AUTH_FAIL_LIMIT` work as on `optics serve`. `OPTICS_RATE_LIMIT` counts every request that gets past the token check, not only tool calls: the requests that open a connection, list the tools and keep a stream open take from the same limit. A request with a wrong token and the probes do not count. With one shared token or none, each session belongs to the MCP connection that started it, and the limit counts every session of the server. The server speaks plain HTTP, so the token travels in clear text: beyond one machine, reach it over TLS (a reverse proxy) or an encrypted tunnel.

#### Vision Backend Selection
Same as the REST API images: use `--build-arg VISION_BACKEND=...` (`easyocr`, `google-vision`, or `pytesseract`).

Example (Google Vision):
```sh
docker build -f Docker/mcp/prod/Dockerfile \
  --build-arg VISION_BACKEND=google-vision \
  -t optics-mcp-prod .
```

If using Google Vision, mount your service account JSON and set the env variable:
```sh
docker run -d -p 127.0.0.1:8090:8090 -e OPTICS_ALLOWED_HOSTS=localhost \
  -e GOOGLE_APPLICATION_CREDENTIALS=/app/service-account.json \
  -v /path/to/service-account.json:/app/service-account.json \
  --name optics-mcp-prod optics-mcp-prod
```

### Development MCP (Local .whl)

Build the wheel first (`poetry build` from the repo root), then:

```sh
docker build -f Docker/mcp/dev/Dockerfile \
  --build-arg WHL_FILE=optics_framework-0.x.x-py3-none-any.whl \
  -t optics-mcp-dev .
```

```sh
docker run -d -p 127.0.0.1:8091:8090 -e OPTICS_ALLOWED_HOSTS=localhost --name optics-mcp-dev optics-mcp-dev
```

### Docker Compose

From the repo root:

```sh
# Production MCP on host port 8090
docker compose -f Docker/docker-compose.yml up --build mcp

# Development MCP on host port 8091
docker compose -f Docker/docker-compose.yml up --build mcp-dev
```

### Connect an MCP client

Point your MCP client at the container's HTTP endpoint:

```json
{
  "mcpServers": {
    "optics": { "url": "http://127.0.0.1:8090/mcp" }
  }
}
```

Use port **8091** when running the `mcp-dev` compose service.

#### Appium from inside the container

When `start_session` targets Appium on the host machine:

```json
{
  "driver": "appium",
  "url": "http://host.docker.internal:4723",
  "capabilities": { "...": "..." }
}
```
