# Job Radar

**Job Radar** is a self-hosted job-search workspace built to save you from manually sifting through hundreds of repetitive postings. It collects vacancies via [freehire](https://github.com/strelov1/freehire), screens and summarizes them against your CV and personal criteria with Claude through your own Anthropic API key (BYOK with hard USD limits), and organizes matches into a private inbox and application tracker. Run it yourself with Docker Compose.

This fork calls the Anthropic API directly instead of OpenRouter, which the [upstream project](https://github.com/ValeriiZhyla/job-radar) uses.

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

Job Radar runs as three unprivileged Docker containers (`web`, `worker`, and a networkless `cv-parser` sandbox) backed by SQLite.

```bash
cp .env.example .env
mkdir -p data
docker compose up --build -d
docker compose exec web job-radar create-user you@example.com --admin
```

Open `http://localhost:8805`, sign in, and add your own Anthropic API key under **Connectors** (Telegram can be connected via an admin-configured shared bot or your own personal bot under **Connectors → Notifications → Advanced setup**). Personal keys are encrypted per account and never go in `.env`.

## MCP for AI assistants

Self-hosted deployments include a local stdio MCP server so Claude Code, Codex, or other MCP clients can inspect your triaged inbox, Luna briefs, notes, tracking, and budget usage (**read-only by default**; add `--allow-writes` to opt into guarded decisions, notes, tracking updates, and runs):

```bash
claude mcp add job-radar -- docker compose --project-directory /path/to/job-radar exec -T web job-radar mcp --user you@example.com
```

Hosted instances can also enable remote MCP over HTTPS with OAuth (live under **Administration → Remote MCP** or at startup via `JOB_RADAR_REMOTE_MCP=true`): users add `https://<your-host>/mcp` to their assistant and approve read, write and run access separately. See [docs/mcp.md](docs/mcp.md) for Codex setup, `--allow-writes`, remote access, multi-user isolation, and prompt-injection guidance.

## Documentation

### For humans
- [Installation & configuration](docs/installation.md) — Docker Compose, `.env` reference, Google OAuth, and SMTP
- [User guide](docs/user-guide.md) — Profile/CV, searches, AI evaluation, inbox, tracking, notes, and scheduling
- [Notifications & Telegram](docs/notifications.md) — Email digests, Telegram linking, and private bot commands
- [Operations & administration](docs/operations.md) — Approval policy, backups, health alerts, and `job-radar diagnose`
- [Standalone CLI & freehire API](docs/cli.md) — Direct CLI ingestion and deterministic rules
- [MCP for AI assistants](docs/mcp.md) — Review and update your triage, notes and tracking from Claude Code, Codex and other clients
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
