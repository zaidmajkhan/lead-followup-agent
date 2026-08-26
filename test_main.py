"""Tests for sponsor schema validation, skip rules, and pipeline helpers."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import main

TODAY = date(2026, 8, 25)


def _sponsor(**overrides: object) -> dict:
    record = {
        "contact_name": "Jordan Patel",
        "sponsor_name": "Apex Battery Systems",
        "email": "jordan@example.com",
        "ask_tier": "Gold",
        "status": "not_contacted",
        "follow_up_date": None,
        "notes": "EV batteries",
    }
    record.update(overrides)
    return record


class LoadSponsorsTests(unittest.TestCase):
    def test_example_file_validates(self) -> None:
        sponsors = main.load_sponsors(Path("sponsors.example.json"))
        self.assertEqual(len(sponsors), 5)
        self.assertEqual(sponsors[0]["sponsor_name"], "Apex Battery Systems")

    def test_missing_required_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sponsors.json"
            path.write_text(
                json.dumps([{"contact_name": "A", "email": "a@x.com"}]),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as ctx:
                main.load_sponsors(path)
            self.assertIn("missing required field", str(ctx.exception))

    def test_invalid_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sponsors.json"
            path.write_text(json.dumps([_sponsor(status="ghosted")]), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                main.load_sponsors(path)
            self.assertIn("invalid status", str(ctx.exception))

    def test_invalid_follow_up_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sponsors.json"
            path.write_text(json.dumps([_sponsor(follow_up_date="08/25/2026")]), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                main.load_sponsors(path)
            self.assertIn("YYYY-MM-DD", str(ctx.exception))

    def test_missing_file(self) -> None:
        with self.assertRaises(FileNotFoundError):
            main.load_sponsors(Path("/tmp/does-not-exist-sponsors.json"))


class SkipReasonTests(unittest.TestCase):
    def test_not_contacted_is_due(self) -> None:
        self.assertIsNone(
            main.skip_reason(_sponsor(), already_sent=set(), today=TODAY, dry_run=True)
        )

    def test_committed_and_declined_are_skipped(self) -> None:
        self.assertEqual(
            main.skip_reason(_sponsor(status="committed"), set(), TODAY, dry_run=True),
            "status is committed",
        )
        self.assertEqual(
            main.skip_reason(_sponsor(status="declined"), set(), TODAY, dry_run=True),
            "status is declined",
        )

    def test_future_follow_up_is_skipped(self) -> None:
        reason = main.skip_reason(
            _sponsor(status="contacted", follow_up_date="2026-09-08"),
            already_sent=set(),
            today=TODAY,
            dry_run=True,
        )
        self.assertEqual(reason, "next follow-up is 2026-09-08")

    def test_due_follow_up_is_not_skipped(self) -> None:
        self.assertIsNone(
            main.skip_reason(
                _sponsor(status="follow_up", follow_up_date="2026-08-20"),
                already_sent={"priya@example.com"},
                today=TODAY,
                dry_run=False,
            )
        )

    def test_contacted_with_due_date_is_follow_up(self) -> None:
        sponsor = _sponsor(status="contacted", follow_up_date="2026-08-25")
        self.assertIsNone(main.skip_reason(sponsor, {"jordan@example.com"}, TODAY, dry_run=False))
        self.assertTrue(main.is_follow_up(sponsor))

    def test_already_sent_blocks_first_outreach_in_live_mode(self) -> None:
        reason = main.skip_reason(
            _sponsor(status="not_contacted"),
            already_sent={"jordan@example.com"},
            today=TODAY,
            dry_run=False,
        )
        self.assertIn("already contacted", reason or "")

    def test_already_sent_does_not_block_dry_run(self) -> None:
        self.assertIsNone(
            main.skip_reason(
                _sponsor(status="not_contacted"),
                already_sent={"jordan@example.com"},
                today=TODAY,
                dry_run=True,
            )
        )

    def test_contacted_without_date_and_already_sent_is_skipped(self) -> None:
        reason = main.skip_reason(
            _sponsor(status="contacted", follow_up_date=None),
            already_sent={"jordan@example.com"},
            today=TODAY,
            dry_run=False,
        )
        self.assertIn("no follow-up date", reason or "")


class MarkContactedTests(unittest.TestCase):
    def test_sets_status_and_schedules_follow_up(self) -> None:
        sponsor = _sponsor(status="not_contacted")
        main.mark_contacted(sponsor, follow_up_days=14, today=TODAY)
        self.assertEqual(sponsor["status"], "contacted")
        self.assertEqual(sponsor["follow_up_date"], "2026-09-08")

    def test_zero_days_leaves_date_unchanged(self) -> None:
        sponsor = _sponsor(status="follow_up", follow_up_date="2026-08-20")
        main.mark_contacted(sponsor, follow_up_days=0, today=TODAY)
        self.assertEqual(sponsor["status"], "contacted")
        self.assertEqual(sponsor["follow_up_date"], "2026-08-20")


class SubjectAndReportTests(unittest.TestCase):
    def test_subject_includes_team_tier_and_follow_up_prefix(self) -> None:
        config = main.Config(
            model="claude-sonnet-4-6",
            max_tokens=512,
            signature_name="Zaid",
            signature_role="Sponsor Relations",
            team_name="State U FSAE Electric",
            send_delay_seconds=1.0,
            follow_up_days=14,
            sponsors_file=Path("sponsors.json"),
            sent_log=Path("sent.json"),
            dry_run=True,
            status_only=False,
        )
        first = main.build_subject(config, _sponsor())
        self.assertEqual(
            first,
            "State U FSAE Electric × Apex Battery Systems — Gold partnership",
        )
        follow = main.build_subject(config, _sponsor(status="follow_up"))
        self.assertTrue(follow.startswith("Follow-up: "))

    def test_status_report_marks_due_rows(self) -> None:
        sponsors = main.load_sponsors(Path("sponsors.example.json"))
        report = main.format_status_report(sponsors, TODAY)
        self.assertIn("Apex Battery Systems", report)
        self.assertIn("2 due for outreach today.", report)
        self.assertIn("committed", report)
        self.assertIn("declined", report)


class SentLogTests(unittest.TestCase):
    def test_record_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sent.json"
            main.record_sent(path, _sponsor(), "Hello")
            self.assertEqual(main.load_sent_log(path), {"jordan@example.com"})
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload[0]["ask_tier"], "Gold")
            self.assertEqual(payload[0]["sponsor_name"], "Apex Battery Systems")


class StatusOnlyRunTests(unittest.TestCase):
    def test_status_only_does_not_call_apis(self) -> None:
        config = main.Config(
            model="claude-sonnet-4-6",
            max_tokens=512,
            signature_name="Zaid",
            signature_role="Sponsor Relations",
            team_name="State U FSAE Electric",
            send_delay_seconds=0,
            follow_up_days=14,
            sponsors_file=Path("sponsors.example.json"),
            sent_log=Path("sent.json"),
            dry_run=False,
            status_only=True,
        )
        with (
            patch.object(main.anthropic, "Anthropic") as claude,
            patch.object(main, "get_gmail_service") as gmail,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            code = main.run(config, today=TODAY)
        self.assertEqual(code, 0)
        claude.assert_not_called()
        gmail.assert_not_called()
        self.assertIn("2 due for outreach today.", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
