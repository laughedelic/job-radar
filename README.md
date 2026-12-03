# Job Radar

**Job Radar** is a self-hosted job-search workspace built to save you from manually sifting through hundreds of repetitive postings. It collects vacancies via [freehire](https://github.com/strelov1/freehire), screens and summarizes them against your CV and personal criteria with Claude through your own Anthropic API key (BYOK with hard USD limits), and organizes matches into a private inbox and application tracker. Deploy it to Cloudflare, where it sleeps while nobody uses it, or run it yourself with Docker Compose.

This fork calls the Anthropic API directly and adds Cloudflare hosting; the [upstream project](https://github.com/ValeriiZhyla/job-radar) uses OpenRouter.

## How it works

```mermaid
%%{init: {'theme': 'neutral', 'flowchart': {'wrappingWidth': 400}}}%%
flowchart TD
    subgraph setup ["1. Your profile (private)"]
        CV["`**CV & preferences**<br/>Target role, locations & salary`"]
        Search["`**Search & evaluation setup**<br/>Queries, criteria & weights`"]
        CV --> Search
    end

    subgraph pipeline ["2. AI pipeline (Anthropic API · BYOK)"]
        Collect["`**Collect postings**<br/>freehire API`"]
        Screen["`**Preliminary AI screening**<br/>Claude Haiku`"]
        Verify["`**AI verification & brief**<br/>Claude Sonnet · cited evidence & fit`"]
        Rank["`**Local ranking & triage**`"]
        Collect --> Screen --> Verify --> Rank
    end

    subgraph act ["3. Your workspace"]
        Inbox["`**Triaged inbox**<br/>AI match · Needs human review · AI mismatch`"]
        Track["`**Plan & track applications**`"]
        Notify["`**Match notifications**<br/>Email · Telegram bot`"]
        Inbox --> Track
        Inbox -.-> Notify
    end

    setup --> pipeline --> act
```

**Typical AI cost (Anthropic defaults):** about $0.02 for each posting that reaches the Claude Sonnet verification stage (well under $1 for a default 30-posting run, since Claude Haiku screens out many postings first) and a few cents to generate a search configuration from your profile with Claude Opus (one-time action). Actual spend depends on model choice and posting length, and is capped by your per-run and monthly USD limits.

## Deployment

### Cloudflare

The [`cloudflare/`](cloudflare/) directory runs Job Radar as a Cloudflare Worker with one Durable Object and a container. The container starts on the first visit or when a scheduled run is due, stops after 15 idle minutes, and restores its SQLite database from an R2 bucket on every start ([Litestream](https://litestream.io) streams each change back). A personal installation costs about the $5 Workers Paid plan plus a dollar or two of awake time per month.

```bash
cd cloudflare
npm ci
npx wrangler login
npx wrangler r2 bucket create job-radar-backups
cp secrets.env.example .secrets.env   # master key, admin login, R2 API token
npx wrangler deploy --secrets-file .secrets.env
rm .secrets.env
```

Open the `workers.dev` address Wrangler prints, sign in with the administrator email and password from `.secrets.env`, and add your Anthropic API key under **Connectors → API keys**. The full walkthrough, including deploying from GitHub Actions without local Docker, is in [Deploying to Cloudflare](docs/cloudflare.md).

### Docker Compose

Job Radar runs as three unprivileged Docker containers (`web`, `worker`, and a networkless `cv-parser` sandbox) backed by SQLite.

```bash
cp .env.example .env
mkdir -p data
docker compose up --build -d
docker compose exec web job-radar create-user you@example.com --admin
```

Open `http://localhost:8805`, sign in, and add your own Anthropic API key under **Connectors** (Telegram can be connected via an admin-configured shared bot or your own personal bot under **Connectors → Notifications → Advanced setup**). Personal keys are encrypted per account and never go in `.env`.

## Documentation

### For humans
- [Installation & configuration](docs/installation.md) — Docker Compose, `.env` reference, Google OAuth, and SMTP
- [Deploying to Cloudflare](docs/cloudflare.md) — Worker, Durable Object and container hosting, R2 backups, costs, and Anthropic API setup
- [User guide](docs/user-guide.md) — Profile/CV, searches, AI evaluation, inbox, tracking, notes, and scheduling
- [Notifications & Telegram](docs/notifications.md) — Email digests, Telegram linking, and private bot commands
- [Operations & administration](docs/operations.md) — Approval policy, backups, health alerts, and `job-radar diagnose`
- [Standalone CLI & freehire API](docs/cli.md) — Direct CLI ingestion and deterministic rules
- [Security & privacy](SECURITY.md) — Encryption, data boundaries, and reporting vulnerabilities
- [Contributing & CI/CD](CONTRIBUTING.md) — Scope, local tests, PR workflow, and releases

### For AI agents & contributors
- [AGENTS.md](AGENTS.md) — Project contract, commands, invariants, and subsystem routing
- [Subsystem invariant guides](docs/agents/) — Auth/security, profile/search, evaluation/tracking, worker/notifications, web/UI, legacy CLI
- [Documentation index](docs/index.md) — Full index of guides and [Architecture Decision Records](docs/adr/)
- [Database schema inventory](docs/schema-inventory.md) — Live SQLite tables, ownership, and erasure boundaries
- [Production deployment & releases](docs/deployment.md) & [Development credentials](docs/development-credentials.md)

## Screenshots

### AI match
![Inbox — AI match](docs/screenshots/inbox-ai-match.png)

### Needs human review
![Inbox — Needs human review](docs/screenshots/inbox-needs-review.png)

### AI mismatch
![Inbox — AI mismatch](docs/screenshots/inbox-ai-mismatch.png)

## License

[MIT](LICENSE) · Created by [Valerii Zhyla](https://github.com/ValeriiZhyla)
