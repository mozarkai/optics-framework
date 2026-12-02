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

`OPTICS_ALLOWED_HOSTS` lists the host names the server answers besides loopback names. Inside a container the server binds `0.0.0.0`, so without it a web page that rebinds its domain to `127.0.0.1` can reach the API.

Leave the server without a credential only on a trusted loopback or an already-authenticated network. To require a token, set one of the variables below. Every request then needs `Authorization: Bearer <token>`, or it gets `401`. Only `/` and `/health` stay open, so container health checks keep working. Authentication failures use the same `Not authenticated` body; they do not say which part was wrong. A client that guesses another caller's session id gets the same `404` as a session that does not exist.

One `OPTICS_API_TOKEN` is a single shared identity: everyone who has it can use every session. That matches a single operator or a CI job. It is not an administrator. When named keys are also configured, this shared identity cannot see or stop those callers' sessions.

Generate the token into a shell variable, store that value as a secret, and pass the variable into the container. Do not print it in deploy logs or leave it in shell history on a shared machine.

```sh
TOKEN="$(openssl rand -hex 32)"
docker run -d -p 127.0.0.1:8000:8000 -e OPTICS_ALLOWED_HOSTS=localhost \
  -e OPTICS_API_TOKEN="$TOKEN" --name optics-api-prod optics-api-prod
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/v1/keywords
```

The value may also be `sha256:<64 hex>` from `hash_token` below, so the environment stores a hash and the client still sends the token.

### A server a team can share

`OPTICS_SHARED=1` refuses to listen unless a usable credential exists before the process starts. A missing key file, an unreadable or invalid file, or a file of only expired keys is not usable, and the process exits before it binds a port. A valid `OPTICS_API_TOKEN` is enough on its own. So is at least one unexpired named key. Give each person a named key. The server stores only `sha256:<hex>`, never the token.

Named keys are separate callers. A session belongs to the caller that created it. That caller can read and stop it; another named caller gets the same `404` as a missing session. Removing a caller's key ends that caller's sessions. Replacing the hash but keeping the name rotates the token and keeps those sessions. `OPTICS_API_TOKEN` remains one shared identity and does not gain access to named-key sessions when named keys are configured.

The startup check runs once. A key file mounted only after the process is already running does not satisfy it, because the process never got past startup. After a successful start the file is read again on each request, so a later replacement rotates or revokes keys without a restart. Mount the directory that contains the file, not the file itself: a single-file mount keeps the inode from when the container started, and an atomic rename on the host does not show up inside the container.

Rate limits and the session cap are counted in memory, per caller, in this process: run `--workers 1` (the default). Several workers each keep their own counts and their own sessions.

```sh
python -c "from optics_framework.common.http_guard import new_token, hash_token; t=new_token(); print(t); print('alice:' + hash_token(t))"
```

Print the token once and give it to that person. Put only the `alice:sha256:...` line in the environment or a file. To rotate, replace the hash. To revoke, delete the line. A file is re-read on the next request, so a restart is not required. Removing a caller ends that caller's sessions. An optional `:<unix timestamp>` after the hash expires it; an expired key gets the same `401` as a wrong one.

```sh
# OPTICS_API_KEYS=alice:sha256:<hex>,bob:sha256:<hex>[:<unix expiry>]
# or OPTICS_API_KEYS_FILE=/run/optics/keys, with the parent directory mounted:
docker run -d -p 127.0.0.1:8000:8000 -e OPTICS_ALLOWED_HOSTS=localhost \
  -e OPTICS_SHARED=1 \
  -e OPTICS_API_KEYS_FILE=/run/optics/keys \
  -e OPTICS_RATE_LIMIT=300 \
  -e OPTICS_AUTH_RATE_LIMIT=30 \
  -e OPTICS_MAX_SESSIONS_PER_CALLER=8 \
  -v /path/to/key-dir:/run/optics:ro \
  --name optics-api-prod optics-api-prod
```

`/path/to/key-dir/keys` is the file. To rotate it, write a temporary file in that directory and rename it onto `keys`.

`OPTICS_RATE_LIMIT` is requests per caller per `OPTICS_RATE_WINDOW_S` (default 60). Past the limit the response is `429` with `Retry-After`. In shared mode the default is 300; otherwise it is off until set. `OPTICS_AUTH_RATE_LIMIT` (default 30 when authentication is on, `0` to disable) counts failed authentication attempts by the connection address, the TCP peer Uvicorn recorded. It does not read `X-Forwarded-For`. Callers behind one proxy share that bucket, and a full bucket answers `429` for a valid token from that address until the window slides. A lockout ends when the window slides; it is not permanent. Do not turn on forwarded-header trust for the open internet. Uvicorn's `FORWARDED_ALLOW_IPS` should list only the proxy that actually connects to the server; a wildcard lets a client choose the address that fills the failure bucket. `/health` is exempt from both limits. `OPTICS_MAX_SESSIONS_PER_CALLER` defaults to 8 in shared mode and is unlimited otherwise (`0` is unlimited).

`OPTICS_START_CLEANUP_TIMEOUT_S` (default 30) is how long the FastAPI lifespan waits for tracked cleanup of cancelled session starts. It is not a deadline for the process to exit. Those workers are ordinary non-daemon threads. A driver call that is still blocked when the loop closes keeps the process alive until that call returns, including past this timeout and past asyncio's own executor join. The wait is what lets the worker close the driver it started.

`optics mcp` is a separate process. This credential set applies to `optics serve` only. Turning authentication on does not relax the host check, the CORS allowlist, or the rules that stop a remote caller from reading the server's files.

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
