# User guide

## 1. Profile & search setup

Open **Overview** after signing in. Its setup checklist guides you through the required settings and disappears once ready.

- **Your profile** (`/preferences`): Upload a PDF, DOCX, ODT, TXT, or MD CV (parsed in a networkless sandbox) and describe your target role. Optional tabs cover **Additional experience**, **Additional skills**, **Additional education**, and **Filtering notes**.
- **Location preferences** (`/preferences/location`): Set your residence, accepted destination countries/cities (with per-destination Remote/Hybrid/Office choices), and excluded remote countries.
- **Search preferences** (`/preferences/search`): Employment types, working languages, posting age limits, whether age counts from the original posting date or from when Job Radar first found a posting, and how far back to search the source. **Collection** can sweep all still-open postings once, without AI review.
- **Compensation** (`/preferences/compensation`) & **Product preferences** (`/preferences/products`): Optional annual base-pay target, equity preference, and product anti-interests (flagging overlaps for human review without auto-rejecting).
- **Evaluation criteria & Ranking weights** (`/criteria`, `/weights`): Enable, edit, or add custom must-have / rating criteria. Weights are applied locally and recalculate match scores without calling AI.
- **Search setup** (`/searches`): Generate queries **From your profile** (AI draft), pick **Starter presets**, or **Write your own** (**Open Advanced →**). Previewing never activates a search—confirm with **Use this search**.

## 2. Connectors, budget & execution

- **Connectors** (`/connections`):
  - **API keys** (`/connections?section=keys`): Save your encrypted Anthropic API key from [platform.claude.com/settings/keys](https://platform.claude.com/settings/keys) (with a spending limit set in the Claude Console too) and optional freehire token.
  - **Notifications** (`/connections?section=notifications`): Enable email digests, connect Telegram (via the admin-configured shared bot, or your own personal bot under **Advanced setup**), toggle bot commands, and configure shared digest filters (minimum match score, max jobs per digest, and whether to include `Needs human review`), or choose **Keep website only**.
- **Budget** (`/budget`): View current monthly spend (reported + held reservations) and configure hard per-run and monthly USD caps.
- **Collection** (`/evaluation`): Configure per-run evaluation cap, base postings fetched per query, unused-quota redistribution, skipping postings tagged only for places outside your destinations (on by default; untagged and worldwide postings are always kept), and older-job evaluation share.
- **AI evaluation** (`/evaluation?section=ai`): Choose first-pass screening (`Quick screening & ratings` two-pass default with Claude Haiku 5.5, `Existing rules + optional text assessment`, or `Selected text model in one pass`), text model (Claude Sonnet 5.5 default), summaries toggle, and AI mismatch confidence threshold.
- **Schedule** (`/schedule`): Choose **Manual only** or **Automatic** (every N hours/days). Automatic schedules activate after you confirm the first run on Overview.
- **Runs** (`/runs`): Manually start **Run full pipeline**, **Collect positions**, **Evaluate stored jobs**, or **Send available digest**, trigger explicit re-evaluations after settings or posting changes, and inspect run, delivery, and AI usage history.

## 3. Daily workflow: Inbox, Want to Apply & Tracking

- **Inbox** (`/`): Positions are triaged into **AI match**, **Needs human review**, and **AI mismatch**, plus **Processed**, **Ignored**, and **All positions**. Each card shows a posting summary, tags, and match score; open any posting for cited evidence and a fit brief.
- **Want to Apply** (`/matches`): Your personal shortlist of positions you plan to apply to.
- **Tracking** (`/tracking`): Record manual or external applications through `Applied → Screening → Interviewing → Offer` and outcomes (`Rejected`, `Ghosted`, `Withdrawn`, `Offer accepted`, `Offer declined`) with a conversion funnel. Job Radar never applies automatically.
- **Notes** (`/companies`, `/position-notes`): Private plain-text notes per application, position, and company with version history. Notes never enter AI prompts.
- **Account & Export** (`/account`, `/exports`): Manage password, Google linking, timezone, active sessions, connected AI assistants (when remote MCP is enabled), account deletion, and JSON exports.
