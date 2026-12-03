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

---

## ✅ Deployment Mode 1: Production (PyPI Version)

### 📁 Folder Structure
```
prod/
└── Dockerfile
```

### Build
```sh
cd prod/
docker build -t optics-api-prod .
```

### Run
```sh
docker run -d -p 127.0.0.1:8000:8000 -e OPTICS_ALLOWED_HOSTS=localhost --name optics-api-prod optics-api-prod
```

`OPTICS_ALLOWED_HOSTS` lists the host names the server answers besides loopback names; an entry may be a pattern such as `*.example.com`, but a wildcard must keep a domain after it: `*` or `*.com` is refused at startup. Inside a container the server binds `0.0.0.0`, so without it a web page that rebinds its domain to `127.0.0.1` can reach the API.

To share the server, set `OPTICS_API_TOKEN` (for example `-e OPTICS_API_TOKEN=$(openssl rand -hex 32)`). Every request then needs `Authorization: Bearer <token>`, or it gets `401`; only `/` and `/health` stay open, for health checks. To tell callers apart, set `OPTICS_API_TOKENS` instead, one `name:token` pair per caller (`alice:<token>,bob:<token>`): a caller then reaches only the sessions it started, and `OPTICS_MAX_SESSIONS_PER_CALLER` limits how many it runs at once. With neither set, the server asks for no token.

#### More than one worker

Set `UVICORN_WORKERS` (or `optics serve --workers N`) to run several worker processes. They share their sessions through a folder: `$OPTICS_HOME/sessions` unless `OPTICS_SESSION_STORE` names another. Any worker then serves a session another one started, and a session is still there after the server restarts, when its driver can be reached from another process:

- **Appium**: yes. The Appium server holds the session; a worker attaches to it by its id.
- **Playwright on a remote browser** (`url`, `protocol: cdp`, `context: existing`): yes. The browser keeps its tabs. With `protocol: playwright` the session stays with its worker.
- **A browser Optics launches itself, Selenium, BLE**: no. The session stays with the worker that started it, and another worker answers `409` and says so. Run one worker for these.

A Playwright session moves with the tab it is on and the way it answers dialogs; with no tab open, another worker still finds the browser's context. While a download waits to be collected, the session stays with the worker that received it: another worker answers `409` until `Wait For Download` has run there (or ten minutes have passed).

Steps of one session run one at a time across workers: a step that finds the session busy waits `OPTICS_SESSION_LEASE_WAIT_S` seconds (60 by default; `0` answers `409` at once), and ending a session waits its turn the same way. A worker that dies mid-step frees its session within a minute. `GET /v1/sessions/{id}/events` streams the session's events whichever worker runs its steps, and `OPTICS_MAX_SESSIONS_PER_CALLER` counts a caller's sessions on all workers.

The folder holds each session's configuration, which can name credentials. Optics creates it readable by its owner alone and writes each file that way, but a folder that already exists, or a mounted one, keeps the permissions it has: keep it private to the server's user (`chmod 700`). The server refuses to start on a folder other users can write to. To share sessions across hosts, mount the same folder on each; its file locks must work across those hosts.

#### Vision Backend Selection
The production Dockerfile supports multiple vision backends via the `VISION_BACKEND` build argument (default: `easyocr`). Supported values:

- `easyocr` (default)
- `google-vision`
- `pytesseract`

Example (Google Vision):
```sh
docker build --build-arg VISION_BACKEND=google-vision -t optics-api-prod .
```

If using Google Vision, mount your service account JSON and set the env variable:
```sh
docker run -d -p 127.0.0.1:8000:8000 -e OPTICS_ALLOWED_HOSTS=localhost \
  -e GOOGLE_APPLICATION_CREDENTIALS=/app/service-account.json \
  -v /path/to/service-account.json:/app/service-account.json \
  --name optics-api-prod optics-api-prod
```


## ✅ Deployment Mode 2: Development (Local .whl)

### 📁 Folder Structure
```
dev/
├── Dockerfile
├── dist/
│   └── optics_framework-0.x.x-py3-none-any.whl
```

### Build the .whl package
```sh
cd /path/to/optics-framework
poetry build
```

### Copy the built .whl package into `dev/dist/`:
```sh
cp dist/*.whl /path/to/optics-framework/Docker/dev/dist/
```

### Build (specify the .whl filename)
```sh
cd dev/
docker build \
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

The server has the same guards as the REST API (`OPTICS_API_TOKEN` or `OPTICS_API_TOKENS`, `OPTICS_CORS_ORIGINS`, `OPTICS_ALLOWED_HOSTS`). Once a token is set, every request needs `Authorization: Bearer <token>`, which an MCP client sends from the `headers` of its server entry. Each session belongs to the MCP connection that started it, whatever its token; `OPTICS_MAX_SESSIONS_PER_CALLER` limits the REST API only. The server speaks plain HTTP, so the token travels in clear text: beyond one machine, reach it over TLS (a reverse proxy) or an encrypted tunnel.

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
