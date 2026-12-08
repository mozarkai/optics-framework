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

The server has the same guards as the REST API (`OPTICS_API_TOKEN` or `OPTICS_API_TOKENS`, `OPTICS_CORS_ORIGINS`, `OPTICS_ALLOWED_HOSTS`). Once a token is set, every request needs `Authorization: Bearer <token>`, which an MCP client sends from the `headers` of its server entry. An MCP connection with a transport session owns the sessions it starts. With a sessionless MCP protocol and named tokens, the authenticated caller owns those sessions. `OPTICS_MAX_SESSIONS_PER_CALLER` limits the REST API only. The server speaks plain HTTP, so the token travels in clear text: beyond one machine, reach it over TLS (a reverse proxy) or an encrypted tunnel.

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

## Hosted failure evidence

Set `OPTICS_FAILURE_EVIDENCE=1` on the server and pass `failure_evidence: true`
to REST `POST /v1/sessions/start` or the HTTP MCP `start_session` tool.
Both settings default to off. REST requires named callers
(`OPTICS_API_TOKENS`). HTTP MCP uses its transport session when present
and also binds a named caller when one is configured. MCP clients whose
protocol has no transport session require a named caller. In that case a
reconnected client authenticated as the same caller can retrieve the record.
Local MCP over stdio does not offer hosted capture.

Keep the `failure_evidence_ref` from the REST start response or the
“Failure evidence reference” line in the MCP start reply. A multi-device
start returns one reference per device. After the first failed keyword, fetch
`GET /v1/failure-evidence/{ref}` with the owner's REST credentials, or call
`get_failure_evidence(ref=...)` as the owning MCP caller. The reference works
after stopping the browser or device. A clean session produces no record.
Other callers, unknown references, and records that are no longer retained
all get the same response on their respective surface.

Version 1 keeps the failed keyword and up to 11 preceding completed
keywords in execution order, with a count of earlier omitted steps. Each
entry has the registered keyword name, final status and error code, an
ordered list of parameter attempt statuses and codes, and lookup strategy
and timings when available. A recovered fallback appears as a failed
attempt inside a successful keyword. MCP screen observations, verification
outside the keyword executor, and requests for unregistered keywords do
not become keyword entries. A registered keyword that fails parameter
binding can have an empty attempt list.

A worker keeps up to 128 records in memory for 15 minutes from failure.
When full, it evicts the oldest record. Use the same worker for retrieval.
Process restarts lose all records. A request cancelled before a keyword
completes does not produce a record. HTTP MCP may finish existing driver
work after the client stops waiting, in which case a completed keyword can
still be recorded. Stopping a session discards any unfinished history.

The hosted record contains no parameter values, URLs, exception messages,
application content, raw logs, screenshots, DOM, network data, credentials,
or Playwright trace ZIPs. Playwright `capabilities.trace_on_failure` remains
a local run option.
