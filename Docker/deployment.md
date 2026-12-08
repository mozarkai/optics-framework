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

The server has the same guards as the REST API (`OPTICS_API_TOKEN` or `OPTICS_API_TOKENS`, `OPTICS_CORS_ORIGINS`, `OPTICS_ALLOWED_HOSTS`). Once a token is set, every request needs `Authorization: Bearer <token>`, which an MCP client sends from the `headers` of its server entry. Each session belongs to the MCP connection that started it. BrowserStack leases also belong to the named caller and count toward `OPTICS_MAX_SESSIONS_PER_CALLER`, when set. The server speaks plain HTTP, so the token travels in clear text: beyond one machine, reach it over TLS (a reverse proxy) or an encrypted tunnel.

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


## Lease an approved BrowserStack device over REST or MCP

Set `OPTICS_REMOTE_LEASE_PROFILES` to the path of a trusted YAML file on the server. Set
`OPTICS_API_TOKENS` with one named token per caller. Restart the server after changing the profile file.

```yaml
accounts:
  app-team: 1
profiles:
  android-qa:
    account: app-team
    callers: [alice, bob]
    device:
      lease:
        provider: browserstack
      driver_sources:
        - appium:
            enabled: true
            url: https://hub-cloud.browserstack.com/wd/hub
            capabilities:
              platformName: Android
              appium:app: ${BROWSERSTACK_APP}
              bstack:options:
                userName: ${BROWSERSTACK_USERNAME}
                accessKey: ${BROWSERSTACK_ACCESS_KEY}
                deviceName: ${BROWSERSTACK_DEVICE}
                osVersion: ${BROWSERSTACK_OS_VERSION}
                appiumVersion: ${BROWSERSTACK_APPIUM_VERSION}
```

Send the same `devices` object to REST `POST /v1/sessions/start` or MCP `start_session`.

```json
{"devices":{"phone":{"lease":"android-qa"}}}
```

Use the returned device's Optics session ID to run keywords. Stop it with REST
`DELETE /v1/sessions/{session_id}/stop` or MCP `terminate_session`. A lease start accepts
one device and optional per-device `values`. Its capabilities, app, endpoints and
credentials come from the profile. The server reads secret references from the operator file.

Group profiles that draw on the same provider capacity under the same account budget.
One Optics server process coordinates its own starts, including those still creating
a provider session. Run a single worker for each budget. Coordinate other workers and
independent jobs separately. BrowserStack can queue competing starts after a plan observation.

A busy account returns `E0107` (REST 503 with `Retry-After`). Unavailable provider observations
return `E0102`. An unconfirmed release returns `E0103` and keeps the reservation. Optics retries
known deletes on later admissions and during graceful shutdown. A create with an uncertain
outcome and no backend ID holds its reservation for the life of the process. Reconcile
it in BrowserStack before restarting, because Optics has no backend ID to delete. Queued
and idle session expiry depend on the provider.
