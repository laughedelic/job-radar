# Installation & configuration

Self-host Job Radar with Docker Compose.

## Prerequisites

- Docker and Docker Compose (`docker compose version`)
- Optional: HTTPS reverse proxy (public deployments), SMTP account (email verification, recovery, digests), Google OAuth client (Google sign-in)

## Quick start

```bash
cp .env.example .env
chmod 600 .env
mkdir -p data
docker compose up --build -d
docker compose exec web job-radar create-user you@example.com --admin
```

This starts `web` (loopback `127.0.0.1:8805`), `worker` (private background runner + mail sender), and `cv-parser` (networkless CV sandbox). Open `http://localhost:8805` and sign in.

## Minimal required `.env` setup

### Local / loopback quick start

`cp .env.example .env` works out of the box with no edits. Set `JOB_RADAR_UID` and `JOB_RADAR_GID` only if your host user's `id -u` / `id -g` is not `1000`.

### Public HTTPS deployment (behind a reverse proxy)

These variables are the minimum required for a public HTTPS deployment using `compose.public.yaml` (which sets `JOB_RADAR_SECURE_COOKIES=true`, removes the loopback `127.0.0.1:8805` port, and attaches `web` to an existing external Docker network named `proxy`):

```dotenv
COMPOSE_FILE=compose.yaml:compose.public.yaml   # Enables public proxy overlay and Secure cookies
JOB_RADAR_UID=1000                              # Host UID owning ./data (`id -u`)
JOB_RADAR_GID=1000                              # Host GID owning ./data (`id -g`)
JOB_RADAR_ALLOWED_HOSTS=jobs.example.com,localhost,127.0.0.1 # Keep 127.0.0.1 for Docker /healthz
JOB_RADAR_PUBLIC_ORIGIN=https://jobs.example.com # Public HTTPS base URL for links & OAuth
JOB_RADAR_TRUSTED_PROXIES=172.18.0.0/16         # Reverse-proxy Docker network CIDR
```

> Make sure your reverse proxy's external Docker network `proxy` exists before starting Compose (e.g., `docker network create proxy`).

For full production functionality, add the optional integrations below (blank values cleanly disable each feature):

```dotenv
# Optional: Google sign-in (passed to web only; blank hides the button)
GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-client-secret

# Optional: Service email for verification, approvals, password resets, digests & failure alerts (worker only; requires JOB_RADAR_PUBLIC_ORIGIN)
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USERNAME=your-smtp-user
SMTP_PASSWORD=your-smtp-password
SMTP_FROM=noreply@example.com

# Optional: Operator health alerts (worker + host watchdog)
ADMIN_ALERT_EMAIL=admin@example.com
```

> After editing `.env`, run `docker compose up -d` so `web` and `worker` recreate with the new values. Queued signup verification emails created before SMTP was configured send automatically once `worker` starts (within their 24-hour link lifetime).

## Environment variables (`.env`)

| Variable | Default | Purpose |
| --- | --- | --- |
| `JOB_RADAR_IMAGE` | `job-radar:local` | Docker image tag built/run by Compose. |
| `JOB_RADAR_UID` / `JOB_RADAR_GID` | `1000` | Host UID/GID owning `data/` (set to `id -u` / `id -g` if different). |
| `JOB_RADAR_DB` | `data/job-radar.sqlite3` | SQLite database path for standalone CLI / non-Docker runs (Compose always mounts `./data` at `/app/data/job-radar.sqlite3`). |
| `JOB_RADAR_MASTER_KEY_FILE` | `data/master.key` | Persistent `0600` Fernet master key path for standalone CLI / non-Docker runs (Compose fixes `/app/data/master.key`). |
| `JOB_RADAR_ALLOWED_HOSTS` | `localhost,127.0.0.1` | Allowed `Host` headers (append your domain alongside `127.0.0.1` for public HTTPS so `/healthz` passes). |
| `JOB_RADAR_PUBLIC_ORIGIN` | *(blank)* | Base URL (e.g. `https://jobs.example.com` or `http://localhost:8805`) for email/Telegram links and OAuth. Required whenever `SMTP_*` is configured. |
| `JOB_RADAR_SECURE_COOKIES` | `false` | Set `true` behind HTTPS. |
| `JOB_RADAR_TRUSTED_PROXIES` | *(blank)* | Reverse-proxy CIDR(s) trusted for forwarded headers. |
| `JOB_RADAR_REQUIRE_ADMIN_APPROVAL` | `true` | Default signup policy (`true` = wait for admin approval; `false` = auto-approve after email verification). Overridable live in `/admin`. |
| `JOB_RADAR_REMOTE_MCP` | `false` | Startup default for Remote MCP (`/mcp` + `/oauth`, passed to `web` only). Requires an `https://` `JOB_RADAR_PUBLIC_ORIGIN` and Secure cookies; on eligible HTTPS deployments, administrators can also activate or disable it live under **Administration → Remote MCP** without restarting. See [MCP](mcp.md#remote-access). |
| `JOB_RADAR_MCP_*` | *(safe defaults)* | Optional Remote MCP server defaults (`REGISTRATION_OPEN`, `MAX_CONCURRENT`, `MAX_PER_USER`, `GRANT_RPM`, `USER_RPM`, `GLOBAL_RPM`, `WRITES_PER_10M`, `RUNS_PER_24H`; passed to `web` only, overridable live under **Administration → Remote MCP**). |
| `JOB_RADAR_WORKER_CONCURRENCY` | `4` | Concurrent runs inside the single durable worker (`1`–`8`, reserving 1 fast-lane interactive slot when `>= 2`). |
| `COMPOSE_FILE` | `compose.yaml` | Compose overlay list (e.g. `compose.yaml:compose.public.yaml` behind HTTPS). |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | *(blank)* | Optional Google sign-in (`openid email`). Blank hides the button. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM` | *(blank / 587)* | Optional operator SMTP passed to `worker` only (requires `JOB_RADAR_PUBLIC_ORIGIN`). Port `465` uses implicit TLS; others require STARTTLS. |
| `ADMIN_ALERT_EMAIL` | *(blank)* | Optional email address for operator health alerts. |
| `ADMIN_HEALTH_DIGEST_UTC_HOUR` | *(blank)* | Optional UTC hour (`0`–`23`) for a daily health summary email. |
| `FREEHIRE_API_TOKEN` | *(blank)* | Optional standalone CLI token (export in shell; public reads require no key). Dashboard collection reads the optional per-account freehire token from **Connectors → API keys**. |

> **Per-user keys never go in `.env`.** Each user saves their own encrypted Anthropic API key under **Connectors**; administrators can configure one shared Telegram bot under **Administration → Telegram bot** (or users can add a personal bot under **Connectors → Notifications → Advanced setup**).

## Optional integrations

- **SMTP email**: Use a verified sender with SPF/DKIM configured and set `JOB_RADAR_PUBLIC_ORIGIN` (e.g. `https://jobs.example.com`, or `http://localhost:8805` for local testing). Only `worker` receives SMTP credentials; verification, approval, recovery, and digest emails stay queued cleanly if SMTP is unconfigured.
- **Google sign-in**: Create a Web OAuth client with scopes `openid email` and callback `<JOB_RADAR_PUBLIC_ORIGIN>/auth/google/callback`. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env` (passed to `web` only).

## Local Python development (without Docker)

```bash
uv sync --frozen
uv run job-radar create-user you@example.com --admin
uv run job-radar serve          # Terminal 1
uv run job-radar worker         # Terminal 2
```

> **Note:** CV uploads require the restricted Docker `cv-parser` sandbox container (there is no in-process fallback). For full end-to-end testing including CV upload and pipeline runs, use Docker Compose (`docker compose up --build -d`) or `sudo ./scripts/develop.sh`.

For public HTTPS and automated VPS releases, see [deployment.md](deployment.md). For backups and health alerts, see [operations.md](operations.md).
