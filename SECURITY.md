# Security & privacy

## Data boundaries

- **Local storage**: Accounts, CVs, evaluations, tracking records, and notes live in your SQLite database (`data/job-radar.sqlite3`). Only public source vacancies and source company names are shared across accounts on the same instance.
- **Encrypted write-only secrets**: User Anthropic API keys and Telegram bot tokens are encrypted with tenant/purpose-bound Fernet using `data/master.key` (`0600`) and are never displayed again after saving.
- **Sandboxed CV parsing**: Uploaded PDF/DOCX CVs are parsed inside a dedicated `cv-parser` container with `network_mode: none`, read-only filesystem, and dropped capabilities. On Cloudflare, where everything shares one container, the parser runs under its own account that cannot read the data directory, without capabilities, and each document child loses network and file-writing system calls before parsing ([details](docs/cloudflare.md#differences-from-the-docker-compose-setup)).
- **What is sent externally**:
  - **freehire**: Public search queries only (no personal profile or CV data).
  - **Anthropic API (BYOK)**: Your CV/profile, active evaluation criteria, and job posting text. Private company notes, position notes, application tracking, and ranking weights are **never** sent to AI.
  - **SMTP / Telegram**: Only if explicitly enabled; Job Radar never submits job applications automatically.
- **Logs & diagnostics**: Rotating JSONL logs and health endpoints omit credentials, bearer URLs, emails, CV text, prompts, and raw upstream responses.

## Reporting a vulnerability

Please do not open a public issue for security vulnerabilities. Report them privately via GitHub Security Advisories on this repository or by contacting the maintainer directly.
