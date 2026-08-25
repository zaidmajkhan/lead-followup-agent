# Sponsor Outreach Agent

An AI-powered tool that turns a Formula SAE Electric sponsor list into personalized outreach emails and sends them through Gmail. Each sponsor record tracks **who you're asking, what you're asking for, where they are in the pipeline, and when to follow up**. Claude drafts a short email for each due contact; the agent delivers it (or previews it with `--dry-run`).

This started as a sales-lead follow-up agent (JSON in → Claude draft → Gmail out, with dry-run, sent-tracking, and per-recipient error handling). The pipeline is the same; the schema and skip rules are what changed for Sponsor Relations.

## Features

- Personalized email generation with the Anthropic Claude API
- Gmail delivery via the official Gmail API (OAuth)
- `--dry-run` mode to preview emails without sending
- `--status` to print the pipeline (tier, status, follow-up date) without calling any API
- Sponsors loaded from a JSON file — no code edits needed
- Status-aware skip rules: don't email committed or declined sponsors; wait until a follow-up date is due
- Sent-tracking plus automatic status updates after a live send (`not_contacted` / `follow_up` → `contacted`, next follow-up scheduled)
- Configurable model, signature, team name, follow-up window, and send delay
- Structured logging and per-sponsor error handling (one failure won't stop the run)

## Tech Stack

- Python 3.10+
- [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python) (default model `claude-sonnet-4-6`)
- Gmail API via `google-api-python-client` + `google-auth-oauthlib`
- `python-dotenv`

## Sponsor schema

Copy the example and edit it:

```bash
cp sponsors.example.json sponsors.json
```

| Field | Required | What it is |
| --- | --- | --- |
| `contact_name` | yes | Person you're emailing |
| `sponsor_name` | yes | Company / org |
| `email` | yes | Destination address |
| `ask_tier` | yes | Package you're pitching (`Gold`, `Silver`, `Bronze`, `In-kind`, or your own labels) |
| `status` | yes | Pipeline state (see below) |
| `follow_up_date` | no | `YYYY-MM-DD`. If set in the future, the agent waits. |
| `notes` | no | Why this sponsor, what to mention, prior conversation |

### Status values

| Status | Emailed? |
| --- | --- |
| `not_contacted` | Yes, unless `follow_up_date` is in the future (scheduled first touch) |
| `follow_up` | Yes, once `follow_up_date` is today or earlier (or unset) |
| `contacted` | Only if `follow_up_date` is due — treated as a follow-up email |
| `committed` | Never — already a sponsor |
| `declined` | Never — keep on the list for next season without re-asking |

After a successful **live** send, the agent writes the sponsor file back: `status` becomes `contacted` and `follow_up_date` is set to today + `FOLLOW_UP_DAYS` (default 14). Dry-run does not touch the file. `sent.json` remains an append-only audit log.

## Setup

### 1. Clone and install

```bash
git clone https://github.com/your-username/lead-followup-agent.git
cd lead-followup-agent
pip install -r requirements.txt
```

### 2. Add your Anthropic API key

Copy `.env.example` to `.env` and fill in your key (get one at [console.anthropic.com](https://console.anthropic.com)):

```bash
cp .env.example .env
```

```env
ANTHROPIC_API_KEY=your_api_key_here
TEAM_NAME=Your University Formula SAE Electric
SIGNATURE_NAME=Your Name
SIGNATURE_ROLE=Sponsor Relations
```

### 3. Set up Gmail access

> Skip this step if you only plan to use `--dry-run` or `--status`.

1. In the [Google Cloud Console](https://console.cloud.google.com), create a project and enable the **Gmail API**.
2. Configure an **OAuth consent screen** (External is fine for personal use; add your own email as a test user).
3. Create an **OAuth client ID** of type **Desktop app** and download the JSON.
4. Save it in the project root as `credentials.json`.

On the first live run, a browser window opens for you to authorize access. A `token.json` is then cached so you won't be prompted again.

## Usage

Print the pipeline (no API keys required):

```bash
python main.py --status --sponsors sponsors.example.json
```

Preview emails without sending (recommended first):

```bash
python main.py --dry-run
```

Send for real:

```bash
python main.py
```

### Options

| Flag | Default | Description |
| --- | --- | --- |
| `--sponsors` | `sponsors.json` | Path to the sponsors JSON file |
| `--dry-run` | off | Generate and print emails without sending |
| `--status` | off | Print the pipeline table and exit |
| `--model` | `claude-sonnet-4-6` | Claude model to use |
| `--delay` | `1.0` | Seconds to wait between sends |
| `--sent-log` | `sent.json` | Path to the sent-tracking file |
| `--log-level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR` |

### Configuration (`.env`)

| Variable | Default | Description |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | — | **Required** for generate/send (not for `--status`) |
| `MODEL` | `claude-sonnet-4-6` | Claude model |
| `MAX_TOKENS` | `512` | Max tokens per generated email |
| `SIGNATURE_NAME` | `The Team` | Sign-off name |
| `SIGNATURE_ROLE` | `Sponsor Relations` | Role line under the name |
| `TEAM_NAME` | _(empty)_ | Team name in the subject line and sign-off |
| `FOLLOW_UP_DAYS` | `14` | Days until the next follow-up after a live send |
| `SEND_DELAY_SECONDS` | `1.0` | Delay between sends |

`COMPANY_NAME` is still read as a fallback for `TEAM_NAME`.

## Example output (`--status`)

```
Sponsor                 Tier     Status         Follow-up   Due?  Contact
----------------------  -------  -------------  ----------  ----  -------------
Apex Battery Systems    Gold     not_contacted  —           yes   Jordan Patel
Northwind Machining     In-kind  follow_up      2026-08-20  yes   Priya Nair
Helix Embedded Tools    Silver   contacted      2026-09-08  no    Chris Alvarez
River City Tires        Bronze   committed      —           no    Samira Haddad
Summit Logistics        Silver   declined       —           no    Evan Brooks

5 sponsor(s) · 2 due for outreach today.
```

## Example output (`--dry-run`)

```
======================================================================
To: jordan@example.com
Subject: Your University FSAE Electric × Apex Battery Systems — Gold partnership
----------------------------------------------------------------------
Hi Jordan,

I'm on Sponsor Relations for our Formula SAE Electric team. We're building
this year's accumulator in-house and Apex's modules are a close fit for the
pack we have on the board.

I'd like to talk through a Gold partnership — logo on the car, a factory
visit for the powertrain group, and a recruiting night on campus. Would you
have 20 minutes this week for a call?

Warm regards,
Your Name
Sponsor Relations
Your University Formula SAE Electric
```

## Development

This project uses [ruff](https://docs.astral.sh/ruff/) for linting, [black](https://black.readthedocs.io/) for formatting, and the stdlib `unittest` runner:

```bash
pip install ruff black
ruff check .
black .
python -m unittest discover -s . -p 'test_*.py'
```

Linting runs automatically on push via GitHub Actions (`.github/workflows/lint.yml`).

## Notes on data & privacy

`sponsors.json`, `sent.json`, `.env`, `credentials.json`, and `token.json` are all git-ignored so sponsor contacts and secrets never get committed.

## License

[MIT](LICENSE)
