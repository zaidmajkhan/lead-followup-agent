"""Sponsor Outreach Agent.

Generates personalized sponsorship emails for a Formula SAE Electric team using
the Anthropic Claude API and (optionally) sends them through the Gmail API.

Sponsors are read from a JSON file (``sponsors.json`` by default). Each record
tracks contact info, ask tier, pipeline status, and an optional follow-up date.
Use ``--dry-run`` to preview generated emails without sending, or ``--status``
to print the pipeline without calling Claude or Gmail.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

import anthropic
from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

load_dotenv()

logger = logging.getLogger("sponsor_outreach_agent")

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.send"]

DEFAULT_SPONSORS_FILE = "sponsors.json"
DEFAULT_SENT_LOG = "sent.json"
CREDENTIALS_FILE = "credentials.json"
TOKEN_FILE = "token.json"

REQUIRED_SPONSOR_FIELDS = (
    "contact_name",
    "sponsor_name",
    "email",
    "ask_tier",
    "status",
)
OPTIONAL_SPONSOR_FIELDS = ("follow_up_date", "notes")

# Pipeline statuses. Terminal states are never emailed.
ACTIVE_STATUSES = frozenset({"not_contacted", "contacted", "follow_up"})
TERMINAL_STATUSES = frozenset({"committed", "declined"})
VALID_STATUSES = ACTIVE_STATUSES | TERMINAL_STATUSES

# contacted / follow_up may be re-emailed once the follow-up date is due.
FOLLOW_UP_STATUSES = frozenset({"contacted", "follow_up"})


@dataclass(frozen=True)
class Config:
    """Runtime configuration assembled from env vars and CLI arguments."""

    model: str
    max_tokens: int
    signature_name: str
    signature_role: str
    team_name: str
    send_delay_seconds: float
    follow_up_days: int
    sponsors_file: Path
    sent_log: Path
    dry_run: bool
    status_only: bool

    @property
    def system_prompt(self) -> str:
        team = self.team_name or "our Formula SAE Electric team"
        role_line = f"{self.signature_name}"
        if self.signature_role:
            role_line += f"\n{self.signature_role}"
        if self.team_name:
            role_line += f"\n{self.team_name}"
        return (
            "You write outreach emails for a university Formula SAE Electric student team "
            f"({team}). You are a student on Sponsor Relations, not a salesperson. "
            "Write short, warm, and professional emails that make a specific sponsorship ask. "
            "Do not use hype, urgency tactics, or generic 'synergy' language. "
            "Keep every email under 150 words. "
            "End the email with exactly this sign-off on its own lines, nothing else after it:\n\n"
            f"Warm regards,\n{role_line}\n\n"
            "Do not add any name, phone number, email address, or any other "
            "placeholder or contact details after the sign-off. "
            "Write the complete email — no placeholders of any kind."
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Generate and send personalized sponsor outreach emails for a Formula SAE team."
        ),
    )
    parser.add_argument(
        "--sponsors",
        default=os.getenv("SPONSORS_FILE", DEFAULT_SPONSORS_FILE),
        help=f"Path to the sponsors JSON file (default: {DEFAULT_SPONSORS_FILE}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate and print emails without sending them.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        dest="status_only",
        help="Print the sponsor pipeline (tier, status, follow-up date) and exit.",
    )
    parser.add_argument(
        "--model",
        default=os.getenv("MODEL", "claude-sonnet-4-6"),
        help="Claude model to use.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=float(os.getenv("SEND_DELAY_SECONDS", "1.0")),
        help="Seconds to wait between sends.",
    )
    parser.add_argument(
        "--sent-log",
        default=os.getenv("SENT_LOG", DEFAULT_SENT_LOG),
        help=f"Path to the sent-tracking JSON file (default: {DEFAULT_SENT_LOG}).",
    )
    parser.add_argument(
        "--log-level",
        default=os.getenv("LOG_LEVEL", "INFO"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity.",
    )
    return parser.parse_args(argv)


def build_config(args: argparse.Namespace) -> Config:
    """Build a :class:`Config` from parsed args and environment variables."""
    team_name = os.getenv("TEAM_NAME") or os.getenv("COMPANY_NAME", "")
    return Config(
        model=args.model,
        max_tokens=int(os.getenv("MAX_TOKENS", "512")),
        signature_name=os.getenv("SIGNATURE_NAME", "The Team"),
        signature_role=os.getenv("SIGNATURE_ROLE", "Sponsor Relations"),
        team_name=team_name,
        send_delay_seconds=args.delay,
        follow_up_days=int(os.getenv("FOLLOW_UP_DAYS", "14")),
        sponsors_file=Path(args.sponsors),
        sent_log=Path(args.sent_log),
        dry_run=args.dry_run,
        status_only=args.status_only,
    )


def parse_optional_date(value: Any, *, field: str = "follow_up_date") -> date | None:
    """Parse a YYYY-MM-DD string, or return None if the value is empty."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a YYYY-MM-DD string, not {type(value).__name__}.")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Invalid {field} {value!r}; use YYYY-MM-DD.") from exc


def load_sponsors(path: Path) -> list[dict[str, Any]]:
    """Load and validate sponsors from a JSON file.

    Raises:
        FileNotFoundError: if the sponsors file does not exist.
        ValueError: if the file is malformed or a sponsor is missing fields.
    """
    if not path.exists():
        raise FileNotFoundError(
            f"Sponsors file not found: {path}. Copy sponsors.example.json to {path} "
            "and add your sponsors."
        )

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Could not parse {path}: {exc}") from exc

    if not isinstance(data, list):
        raise ValueError(f"{path} must contain a JSON array of sponsor objects.")

    for index, sponsor in enumerate(data):
        if not isinstance(sponsor, dict):
            raise ValueError(f"Sponsor #{index + 1} in {path} is not an object.")
        missing = [field for field in REQUIRED_SPONSOR_FIELDS if not sponsor.get(field)]
        if missing:
            raise ValueError(
                f"Sponsor #{index + 1} in {path} is missing required field(s): "
                f"{', '.join(missing)}."
            )
        status = sponsor["status"]
        if status not in VALID_STATUSES:
            raise ValueError(
                f"Sponsor #{index + 1} in {path} has invalid status {status!r}. "
                f"Expected one of: {', '.join(sorted(VALID_STATUSES))}."
            )
        parse_optional_date(sponsor.get("follow_up_date"))

    return data


def save_sponsors(path: Path, sponsors: list[dict[str, Any]]) -> None:
    """Write the sponsor list back to disk (status / follow-up updates)."""
    path.write_text(json.dumps(sponsors, indent=2) + "\n", encoding="utf-8")


def load_sent_log(path: Path) -> set[str]:
    """Return the set of email addresses already contacted."""
    if not path.exists():
        return set()
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
        return {record["email"] for record in records if "email" in record}
    except (json.JSONDecodeError, TypeError):
        logger.warning("Could not read sent log at %s; treating as empty.", path)
        return set()


def record_sent(path: Path, sponsor: dict[str, Any], subject: str) -> None:
    """Append a sent record to the sent log."""
    records: list[dict[str, Any]] = []
    if path.exists():
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            records = []
    records.append(
        {
            "email": sponsor["email"],
            "contact_name": sponsor["contact_name"],
            "sponsor_name": sponsor["sponsor_name"],
            "ask_tier": sponsor["ask_tier"],
            "status": sponsor["status"],
            "subject": subject,
            "sent_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
    )
    path.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")


def mark_contacted(sponsor: dict[str, Any], follow_up_days: int, today: date) -> None:
    """Update a sponsor record after a successful send.

    Sets status to ``contacted`` and, when ``follow_up_days`` is positive, schedules
    the next follow-up date.
    """
    sponsor["status"] = "contacted"
    if follow_up_days > 0:
        sponsor["follow_up_date"] = (today + timedelta(days=follow_up_days)).isoformat()


def skip_reason(
    sponsor: dict[str, Any],
    already_sent: set[str],
    today: date,
    *,
    dry_run: bool,
) -> str | None:
    """Return a human-readable skip reason, or None if this sponsor is due."""
    status = sponsor["status"]
    if status in TERMINAL_STATUSES:
        return f"status is {status}"

    follow_up = parse_optional_date(sponsor.get("follow_up_date"))
    if follow_up is not None and follow_up > today:
        return f"next follow-up is {follow_up.isoformat()}"

    if dry_run:
        return None

    if sponsor["email"] in already_sent and status not in FOLLOW_UP_STATUSES:
        return f"already contacted at {sponsor['email']}"

    if sponsor["email"] in already_sent and status == "contacted" and follow_up is None:
        return f"already contacted at {sponsor['email']}; no follow-up date set"

    return None


def is_follow_up(sponsor: dict[str, Any]) -> bool:
    """True when this send is a follow-up rather than first outreach."""
    return sponsor["status"] in FOLLOW_UP_STATUSES


def sponsor_label(sponsor: dict[str, Any]) -> str:
    """Short log label for a sponsor record."""
    return f"{sponsor['contact_name']} ({sponsor['sponsor_name']})"


def format_status_report(sponsors: list[dict[str, Any]], today: date) -> str:
    """Render a plain-text pipeline table for ``--status``."""
    headers = ("Sponsor", "Tier", "Status", "Follow-up", "Due?", "Contact")
    rows: list[tuple[str, str, str, str, str, str]] = []
    due_count = 0
    for sponsor in sponsors:
        follow = sponsor.get("follow_up_date") or "—"
        reason = skip_reason(sponsor, already_sent=set(), today=today, dry_run=True)
        due = reason is None
        if due:
            due_count += 1
        rows.append(
            (
                str(sponsor["sponsor_name"]),
                str(sponsor["ask_tier"]),
                str(sponsor["status"]),
                str(follow),
                "yes" if due else "no",
                str(sponsor["contact_name"]),
            )
        )

    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt(cols: tuple[str, ...]) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cols))

    lines = [fmt(headers), "  ".join("-" * w for w in widths)]
    lines.extend(fmt(row) for row in rows)
    lines.append("")
    lines.append(f"{len(sponsors)} sponsor(s) · {due_count} due for outreach today.")
    return "\n".join(lines)


def get_gmail_service():  # noqa: ANN201 - googleapiclient resource has no stable type
    """Authenticate with Gmail and return a service client.

    Uses cached credentials in ``token.json`` when available, otherwise runs
    the OAuth installed-app flow against ``credentials.json``.
    """
    creds: Credentials | None = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, GMAIL_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(CREDENTIALS_FILE):
                raise FileNotFoundError(
                    f"{CREDENTIALS_FILE} not found. Download your OAuth client "
                    "credentials from Google Cloud Console (see README)."
                )
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, GMAIL_SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w", encoding="utf-8") as token:
            token.write(creds.to_json())
    return build("gmail", "v1", credentials=creds)


def send_email(service: Any, to: str, subject: str, body: str) -> None:
    """Send a plain-text email through the Gmail API."""
    message = MIMEText(body)
    message["to"] = to
    message["subject"] = subject
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    service.users().messages().send(userId="me", body={"raw": raw}).execute()


def generate_email(client: anthropic.Anthropic, config: Config, sponsor: dict[str, Any]) -> str:
    """Generate an outreach email body for a single sponsor."""
    kind = "follow-up" if is_follow_up(sponsor) else "first-contact"
    notes = sponsor.get("notes") or "No extra context provided."
    team = config.team_name or "our Formula SAE Electric team"
    instruction = (
        "This is a first outreach. Briefly introduce the team, make a specific "
        f"{sponsor['ask_tier']} ask, and propose one clear next step (a short call or reply)."
        if kind == "first-contact"
        else (
            "This is a follow-up. Assume they already received an earlier note. "
            "Be shorter, restate the specific ask, and make it easy to say yes or no."
        )
    )
    response = client.messages.create(
        model=config.model,
        max_tokens=config.max_tokens,
        system=config.system_prompt,
        messages=[
            {
                "role": "user",
                "content": (
                    f"Write a {kind} sponsor outreach email for this Formula SAE Electric team.\n"
                    f"Team: {team}\n"
                    f"Contact: {sponsor['contact_name']}\n"
                    f"Sponsor: {sponsor['sponsor_name']}\n"
                    f"Ask tier: {sponsor['ask_tier']}\n"
                    f"Current status: {sponsor['status']}\n"
                    f"Context / notes: {notes}\n\n"
                    f"{instruction}"
                ),
            }
        ],
    )
    return response.content[0].text


def build_subject(config: Config, sponsor: dict[str, Any]) -> str:
    """Build the email subject line for a sponsor."""
    follow = "Follow-up: " if is_follow_up(sponsor) else ""
    if config.team_name:
        return (
            f"{follow}{config.team_name} × {sponsor['sponsor_name']} — "
            f"{sponsor['ask_tier']} partnership"
        )
    return f"{follow}{sponsor['sponsor_name']} — {sponsor['ask_tier']} sponsorship"


def configure_logging(level: str) -> None:
    """Configure root logging output."""
    logging.basicConfig(
        level=getattr(logging, level),
        format="%(asctime)s  %(levelname)-7s  %(message)s",
        datefmt="%H:%M:%S",
    )


def run(config: Config, today: date | None = None) -> int:
    """Execute the full generate/send pipeline. Returns a process exit code."""
    today = today or date.today()
    sponsors = load_sponsors(config.sponsors_file)

    if config.status_only:
        print(format_status_report(sponsors, today))
        return 0

    already_sent: set[str] = set() if config.dry_run else load_sent_log(config.sent_log)

    claude = anthropic.Anthropic()
    gmail = None if config.dry_run else get_gmail_service()

    sent_count = 0
    skipped_count = 0
    failed_count = 0

    mode = "DRY RUN — no emails will be sent" if config.dry_run else "LIVE"
    logger.info(
        "Starting (%s). %d sponsor(s) loaded from %s.",
        mode,
        len(sponsors),
        config.sponsors_file,
    )

    for sponsor in sponsors:
        label = sponsor_label(sponsor)
        reason = skip_reason(sponsor, already_sent, today, dry_run=config.dry_run)
        if reason:
            logger.info("Skipping %s — %s.", label, reason)
            skipped_count += 1
            continue

        try:
            kind = "follow-up" if is_follow_up(sponsor) else "outreach"
            logger.info("Generating %s email for %s.", kind, label)
            body = generate_email(claude, config, sponsor)
            subject = build_subject(config, sponsor)
        except Exception:  # noqa: BLE001 - log and continue to next sponsor
            logger.exception("Failed to generate email for %s.", label)
            failed_count += 1
            continue

        if config.dry_run:
            print(f"\n{'=' * 70}\nTo: {sponsor['email']}\nSubject: {subject}\n{'-' * 70}")
            print(body)
            sent_count += 1
            continue

        try:
            send_email(gmail, sponsor["email"], subject, body)
            record_sent(config.sent_log, sponsor, subject)
            mark_contacted(sponsor, config.follow_up_days, today)
            save_sponsors(config.sponsors_file, sponsors)
            already_sent.add(sponsor["email"])
            logger.info("Sent to %s.", sponsor["email"])
            sent_count += 1
        except Exception:  # noqa: BLE001 - log and continue to next sponsor
            logger.exception("Failed to send email to %s.", sponsor["email"])
            failed_count += 1
            continue

        if config.send_delay_seconds > 0:
            time.sleep(config.send_delay_seconds)

    verb = "previewed" if config.dry_run else "sent"
    logger.info(
        "Done — %d %s, %d skipped, %d failed.",
        sent_count,
        verb,
        skipped_count,
        failed_count,
    )
    return 1 if failed_count else 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)
    configure_logging(args.log_level)
    config = build_config(args)

    try:
        return run(config)
    except (FileNotFoundError, ValueError) as exc:
        logger.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        logger.warning("Interrupted by user.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
