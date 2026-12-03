# Deploying to Cloudflare

This guide runs Job Radar on Cloudflare instead of on your own machine or VM. Everything lives in [`cloudflare/`](../cloudflare/): a Worker, one Durable Object, and the container it controls.

## How it works

```mermaid
flowchart LR
    Browser -->|HTTPS| Worker
    Cron["Cron backstop<br/>every 6 hours"] --> Worker
    Worker --> DO["Durable Object<br/>starts, checks, stops"]
    DO -->|"start / stop / health"| Container
    subgraph Container ["Container (sleeps when idle)"]
        Supervisor["supervisor.py<br/>PID 1"] --> Web["web :8805"]
        Supervisor --> Worker2["worker"]
        Supervisor --> Parser["CV parser"]
        Supervisor --> Litestream
    end
    Litestream <-->|"restore on start,<br/>stream every change"| R2[("R2 bucket")]
    Web --> Anthropic["Anthropic API"]
    Worker2 --> Anthropic
```

- **One container, started on demand.** The first visit starts it (about 20–60 seconds, longer on the very first start while Cloudflare pulls the image). Pages show "Job Radar is waking up" and reload by themselves until it is ready.
- **It sleeps when nobody needs it.** Every 5 minutes the Durable Object asks the app (`job-radar activity`) whether a run is going, queued or due. After 15 minutes with no visits and no work, it stops the container gracefully. Billing for the container stops with it.
- **Scheduled runs wake it up.** Before stopping, the Durable Object reads when the next scheduled run is due and sets an alarm for that moment. A cron trigger also wakes the app every 6 hours as a backstop.
- **The database survives sleep.** Cloudflare wipes the container disk whenever it stops, so [Litestream](https://litestream.io) restores the SQLite database from R2 on every start and streams each change back within about a second. On shutdown it makes a final sync. R2 keeps a week of history.
- **Each service runs under its own account.** `supervisor.py` starts as root only to hand out accounts: web and worker run as `jobradar`, the CV parser as `cvparser` (which cannot read the data directory), and every child has no Linux capabilities. Litestream's R2 credentials are hidden from the app processes, and the admin password and Anthropic key only reach the one-off provisioning step.

## What it costs

You need the [Workers Paid plan](https://developers.cloudflare.com/workers/platform/pricing/) ($5 per month), which includes 25 GiB-hours of container memory, 375 vCPU-minutes and 200 GB-hours of disk each month. The default `standard-1` instance (1/2 vCPU, 4 GiB memory, 8 GB disk) costs about $0.04 per hour awake beyond that.

| Usage | Awake per month | Rough extra cost |
| --- | --- | --- |
| Daily run, a few visits a day, cron backstop | ~50 hours | ~$1–2 |
| Open most of the working day | ~200 hours | ~$7 |
| Never sleeps | 720 hours | ~$27 |

The cron backstop alone keeps the app awake about an hour a day; change or remove `triggers.crons` in `wrangler.jsonc` if you do not use Telegram commands. R2 storage for the backup stays within the free tier for a personal installation. Anthropic usage is separate and billed by Anthropic; see [Anthropic API](#anthropic-api) below.

## Before you start

- A Cloudflare account on the Workers Paid plan, with R2 enabled.
- Node.js 22 or later.
- Docker running locally, because `wrangler deploy` builds the container image. If you would rather not install Docker, use the [GitHub Actions workflow](#deploy-from-github-actions) instead.

## First deployment

All commands run from the `cloudflare/` directory.

1. **Install the tools and sign in.**

   ```bash
   cd cloudflare
   npm ci
   npx wrangler login
   ```

2. **Create the backup bucket.** The default name is `job-radar-backups`; if you pick another one, change `R2_BUCKET` in [`wrangler.jsonc`](../cloudflare/wrangler.jsonc).

   ```bash
   npx wrangler r2 bucket create job-radar-backups
   ```

3. **Create an R2 API token** in the Cloudflare dashboard under **R2 → Manage API tokens → Create API token**. Choose **Object Read & Write** and limit it to the backup bucket. Copy the **Access Key ID** and **Secret Access Key**. Your **Account ID** is shown on the same page.

4. **Fill in the secrets.** Copy the template and fill in each required value. The file is git-ignored.

   ```bash
   cp secrets.env.example .secrets.env
   ```

   Generate the master key with the command in the template, and keep a copy in your password manager. Saved API keys and tokens are encrypted with it, so a backup restored without it cannot read them.

5. **Deploy.** This builds the image, pushes it to Cloudflare's registry and uploads the secrets.

   ```bash
   npx wrangler deploy --secrets-file .secrets.env
   rm .secrets.env
   ```

   Wrangler prints the address, for example `https://job-radar.<your-subdomain>.workers.dev`.

6. **Open the site and sign in** with the administrator email and password from step 4. The first start creates the administrator. If you did not set `ANTHROPIC_API_KEY`, add your key under **Connectors → API keys**.

To change a secret later, run `npx wrangler secret put NAME`. The container picks up new values the next time it starts.

## Anthropic API

Job Radar calls the Anthropic API with each user's own key, saved encrypted under **Connectors**. Create a key at [platform.claude.com/settings/keys](https://platform.claude.com/settings/keys) and set a spending limit in the Claude Console as a second safety net.

| Stage | Default model | Price per million tokens (input / output) |
| --- | --- | --- |
| Preliminary screening | Claude Haiku 5.5 | $0.10 / $0.50 |
| Verification and summary | Claude Sonnet 5.5 | $2 / $10 |
| Search setup from your profile | Claude Opus 5.5 | $4 / $20 |

You can change the models under **Settings**. As a rough estimate, a posting that reaches the Sonnet stage costs about $0.02, so a default 30-posting run costs well under $1. Every run reserves its estimated cost against the per-run limit ($2 by default) and the monthly limit ($20 by default) before it calls the API.

Requests the API refuses outright (invalid input, missing permissions, overload) are recorded at $0, because Anthropic does not bill them. Timeouts and connection failures keep their reservation until the usage is known, so a request that might have been billed is never counted as free.

## Settings

Set these as `vars` in [`wrangler.jsonc`](../cloudflare/wrangler.jsonc) or as secrets:

| Name | Default | Purpose |
| --- | --- | --- |
| `CONTAINER_INSTANCE` | `standard-1` | Instance size: `lite`, `basic`, `standard-1` … `standard-4`. Smaller than `standard-1` may run out of memory. |
| `IDLE_MINUTES` | `15` | Minutes without visits or work before the container sleeps (at least 5). |
| `R2_BUCKET` | `job-radar-backups` | Backup bucket. |
| `JOB_RADAR_PUBLIC_ORIGIN` | first HTTPS address that served a request | Address used in links in emails and Telegram. Set it when you add a custom domain. |
| `JOB_RADAR_REQUIRE_ADMIN_APPROVAL` | `true` | New sign-ups wait for an administrator. |
| `JOB_RADAR_WORKER_CONCURRENCY` | `4` | Parallel runs in the worker. |
| `JOB_RADAR_BACKUP` | `r2` | `off` skips backups. Only for a throwaway trial: every sleep then erases all data. |

Optional secrets are listed in [`secrets.env.example`](../cloudflare/secrets.env.example): SMTP for email, Google sign-in, and an admin alert address. They mean the same as in the [installation guide](installation.md).

### Custom domain

Add a custom domain to the Worker in the Cloudflare dashboard (**Workers & Pages → job-radar → Settings → Domains & Routes**), then set `JOB_RADAR_PUBLIC_ORIGIN` to `https://your.domain` in `wrangler.jsonc` and deploy again. If the app should also keep answering on the `workers.dev` address, list both host names in `JOB_RADAR_ALLOWED_HOSTS`.

## Day to day

- **Updates.** Pull the latest code and run `npx wrangler deploy` again. A running container keeps the old image until it goes idle, or until nobody has clicked for 2 minutes, and then restarts with the new one.
- **Logs.** `npx wrangler tail` streams the Worker and Durable Object logs; container output appears under **Workers & Pages → job-radar → Containers** in the dashboard.
- **Telegram commands while asleep.** The bot only listens while the container runs, so a command sent to a sleeping installation is answered on the next wake-up: your next visit, the next scheduled run, or the cron backstop within 6 hours.
- **Health digests and alerts** are sent while the app is awake.

## Restoring a backup by hand

Litestream keeps a week of history in the bucket under `job-radar/`. To copy the database to your computer, install [Litestream 0.5](https://litestream.io/install/), save [`container/litestream.yml`](../cloudflare/container/litestream.yml) locally, and run:

```bash
export R2_BUCKET=job-radar-backups
export R2_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com
export LITESTREAM_ACCESS_KEY_ID=<access key id>
export LITESTREAM_SECRET_ACCESS_KEY=<secret access key>
litestream restore -config litestream.yml -o job-radar.sqlite3 /app/data/job-radar.sqlite3
```

Add `-timestamp 2026-12-01T12:00:00Z` to restore an earlier state. The restored file works with the Docker Compose setup together with the same master key.

## Deploy from GitHub Actions

The [Deploy to Cloudflare](../.github/workflows/cloudflare.yml) workflow builds the image on GitHub's runners and deploys it, so you do not need Docker locally. Add two repository secrets under **Settings → Secrets and variables → Actions**:

- `CLOUDFLARE_API_TOKEN`: an account API token created from the **Edit Cloudflare Workers** template and limited to your account. If a deploy stops with a permission error about containers or the image registry, add the permission the error names.
- `CLOUDFLARE_ACCOUNT_ID`: your account ID.

Then run the workflow from the **Actions** tab. The app's own secrets stay in Cloudflare: set them once with `npx wrangler secret put` or a first deploy from your computer.

## Differences from the Docker Compose setup

- The CV parser cannot have its own network namespace in a single container. Instead it runs under an account that cannot read the data directory, and each document is parsed in a child process that loses network and file-writing system calls before it reads the upload.
- SQLite lives on the container disk and is restored from R2 on each start, so only one container may ever run. The single Durable Object guarantees that.
- `job-radar create-user` and `bootstrap-admin` need a shell, which a Cloudflare container does not offer; the first administrator comes from `JOB_RADAR_ADMIN_EMAIL` and `JOB_RADAR_ADMIN_PASSWORD` through `job-radar provision-admin`. Further accounts sign up through the dashboard.
