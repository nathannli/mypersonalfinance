"""Tests for the weekly pipeline reminder. No test reaches the network."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from scripts import pipeline_reminder as reminder


def unquote_curl(value: str) -> str:
    assert value.startswith('"') and value.endswith('"')
    text = value[1:-1]
    result: list[str] = []
    index = 0
    while index < len(text):
        if text[index] == "\\" and index + 1 < len(text):
            result.append(text[index + 1])
            index += 2
        else:
            result.append(text[index])
            index += 1
    return "".join(result)


class PipelineReminderTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.stamp = reminder.stamp_path(self.root)
        self.now = datetime(2026, 12, 21, 9, 0).astimezone()

    def add_activity(self, relative: str, moment: datetime) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (moment.timestamp(), moment.timestamp()))

    def test_record_run_writes_a_stamp_that_reads_back(self):
        moment = datetime(2026, 12, 20, 10, 30).astimezone()
        self.assertEqual(reminder.record_run(self.stamp, moment), moment)
        self.assertEqual(reminder.read_stamp(self.stamp), moment)
        self.assertEqual(
            json.loads(self.stamp.read_text(encoding="utf-8"))["last_run"],
            moment.isoformat(),
        )

    def test_unreadable_stamp_is_ignored(self):
        for text in ("not json", "[]", '{"last_run": "yesterday"}', "{}"):
            with self.subTest(text=text):
                self.stamp.write_text(text, encoding="utf-8")
                self.assertIsNone(reminder.read_stamp(self.stamp))

    def test_recorded_run_counts_calendar_days(self):
        cases = (
            (0, "you ran the pipeline skills today (Dec 21, 2026)."),
            (
                1,
                "1 day since you last ran the pipeline skills (last run: Dec 20, 2026).",
            ),
            (
                5,
                "5 days since you last ran the pipeline skills "
                "(last run: Dec 16, 2026).",
            ),
        )
        for days, expected in cases:
            with self.subTest(days=days):
                last_run = self.now - timedelta(days=days)
                message = reminder.format_message(self.now, last_run, recorded=True)
                self.assertEqual(message, f"Finance pipeline reminder: {expected}")

    def test_without_stamp_uses_newest_pipeline_activity(self):
        self.add_activity(".transaction-llm-gold.json", self.now - timedelta(days=9))
        newer = self.now - timedelta(days=2)
        self.add_activity(".transaction-web-research/abc.json", newer)
        self.add_activity(
            ".transaction-web-research-approvals-parents.json",
            self.now - timedelta(days=7),
        )
        last_run, recorded = reminder.resolve_last_run(self.root)
        self.assertIsNotNone(last_run)
        self.assertFalse(recorded)
        self.assertEqual(reminder._local_date(last_run), reminder._local_date(newer))
        self.assertEqual(
            reminder.format_message(self.now, last_run, recorded=False),
            "Finance pipeline reminder: 2 days since the last pipeline "
            "activity (Dec 19, 2026).",
        )

    def test_recorded_stamp_wins_when_newer_than_activity(self):
        self.add_activity(
            ".transaction-web-research/abc.json", self.now - timedelta(days=6)
        )
        stamp = self.now - timedelta(days=1)
        reminder.record_run(self.stamp, stamp)
        last_run, recorded = reminder.resolve_last_run(self.root)
        self.assertTrue(recorded)
        self.assertEqual(reminder._local_date(last_run), reminder._local_date(stamp))

    def test_same_day_activity_after_the_stamp_keeps_the_run_recorded(self):
        stamp = self.now.replace(hour=9, minute=0)
        reminder.record_run(self.stamp, stamp)
        self.add_activity(
            ".transaction-web-research/abc.json", stamp + timedelta(hours=2)
        )
        last_run, recorded = reminder.resolve_last_run(self.root)
        self.assertTrue(recorded)
        self.assertEqual(last_run, stamp)

    def test_newer_activity_beats_an_older_stamp(self):
        reminder.record_run(self.stamp, self.now - timedelta(days=6))
        newer = self.now - timedelta(days=1)
        self.add_activity(".transaction-web-research-parents/abc.json", newer)
        last_run, recorded = reminder.resolve_last_run(self.root)
        self.assertFalse(recorded)
        self.assertEqual(reminder._local_date(last_run), reminder._local_date(newer))

    def test_remote_snapshot_keeps_the_activity_wording(self):
        moment = self.now - timedelta(days=2)
        self.stamp.write_text(
            json.dumps({"last_run": moment.isoformat(), "recorded": False}),
            encoding="utf-8",
        )
        last_run, recorded = reminder.resolve_last_run(self.root)
        self.assertFalse(recorded)
        self.assertEqual(last_run, moment)
        self.assertEqual(
            reminder.format_message(self.now, last_run, recorded=recorded),
            "Finance pipeline reminder: 2 days since the last pipeline "
            "activity (Dec 19, 2026).",
        )

    def test_remote_snapshot_with_recorded_run_and_no_run(self):
        self.stamp.write_text(
            json.dumps({"last_run": self.now.isoformat(), "recorded": True}),
            encoding="utf-8",
        )
        self.assertEqual(reminder.resolve_last_run(self.root), (self.now, True))
        self.stamp.write_text(
            json.dumps({"last_run": None, "recorded": False}), encoding="utf-8"
        )
        self.assertEqual(reminder.resolve_last_run(self.root), (None, False))

    def test_invalid_remote_snapshot_falls_back_to_artifacts(self):
        activity = self.now - timedelta(days=3)
        self.add_activity(".transaction-llm-gold.json", activity)
        for data in (
            {"last_run": "bad", "recorded": True},
            {"last_run": None, "recorded": True},
        ):
            with self.subTest(data=data):
                self.stamp.write_text(json.dumps(data), encoding="utf-8")
                last_run, recorded = reminder.resolve_last_run(self.root)
                self.assertFalse(recorded)
                self.assertEqual(last_run, activity)

    def test_no_stamp_and_no_activity_reports_no_record(self):
        self.assertEqual(reminder.resolve_last_run(self.root), (None, False))
        self.assertEqual(
            reminder.format_message(self.now, None, recorded=False),
            "Finance pipeline reminder: no pipeline run is recorded yet.",
        )

    def test_sync_state_sends_the_snapshot_to_rpi5(self):
        reminder.record_run(self.stamp, self.now)
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        with patch.object(reminder.subprocess, "run", return_value=completed) as run:
            reminder.sync_state(self.root)
        command = run.call_args.args[0]
        self.assertEqual(command[0], "ssh")
        self.assertIn("-T", command)
        self.assertIn("BatchMode=yes", command)
        self.assertIn("rpi5", command)
        self.assertEqual(command[-3:-1], ["bash", "-c"])
        self.assertIn("mypersonalfinance-reminder", command[-1])
        self.assertIn("mkdir -p", command[-1])
        self.assertIn(".pipeline-last-run.json.tmp", command[-1])
        payload = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(payload, {"last_run": self.now.isoformat(), "recorded": True})
        self.assertNotIn("DISCORD", run.call_args.kwargs["input"])

    def test_sync_state_sends_the_activity_fallback(self):
        activity = self.now - timedelta(days=2)
        self.add_activity(".transaction-web-research/abc.json", activity)
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        with patch.object(reminder.subprocess, "run", return_value=completed) as run:
            reminder.sync_state(self.root)
        payload = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(payload, {"last_run": activity.isoformat(), "recorded": False})

    def test_sync_state_reports_ssh_failure_without_secrets(self):
        failed = subprocess.CompletedProcess(
            args=[], returncode=255, stdout="", stderr="TOPSECRET"
        )
        with patch.object(reminder.subprocess, "run", return_value=failed):
            with self.assertRaises(RuntimeError) as caught:
                reminder.sync_state(self.root)
        self.assertIn("rpi5", str(caught.exception))
        self.assertIn("ssh exit 255", str(caught.exception))
        self.assertNotIn("TOPSECRET", str(caught.exception))

    def test_sync_state_reports_timeout_concisely(self):
        timed_out = subprocess.TimeoutExpired(["ssh", "rpi5"], 15)
        with patch.object(reminder.subprocess, "run", side_effect=timed_out):
            with self.assertRaises(RuntimeError) as caught:
                reminder.sync_state(self.root)
        self.assertEqual(
            str(caught.exception),
            "state sync to rpi5 timed out after 15s",
        )
        self.assertNotIn("bash", str(caught.exception))

    def test_future_dated_last_run_is_reported_as_future(self):
        future = self.now + timedelta(days=2)
        self.assertEqual(
            reminder.format_message(self.now, future, recorded=True),
            "Finance pipeline reminder: the last recorded pipeline run is "
            "dated in the future (Dec 23, 2026).",
        )
        self.assertEqual(
            reminder.format_message(self.now, future, recorded=False),
            "Finance pipeline reminder: the last pipeline activity is dated "
            "in the future (Dec 23, 2026).",
        )

    def test_post_sends_message_field_to_webhook(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="204", stderr=""
        )
        with (
            patch.object(reminder, "load_bao_secrets") as load_secrets,
            patch.object(reminder.subprocess, "run", return_value=completed) as run,
        ):
            reminder.post_message(
                "Finance pipeline reminder",
                url="https://discord.example.test/webhook",
            )
        load_secrets.assert_called_once_with(("DISCORD_ALERT_URL",))
        command = run.call_args.args[0]
        self.assertEqual(command[:2], ["/usr/bin/curl", "-q"])
        self.assertIn("--config", command)
        self.assertNotIn("https://discord.example.test/webhook", " ".join(command))
        self.assertNotIn("Finance pipeline reminder", " ".join(command))
        config = run.call_args.kwargs["input"]
        self.assertIn('url = "https://discord.example.test/webhook"', config)
        self.assertIn('request = "POST"', config)
        self.assertIn('header = "Content-Type: application/json"', config)
        self.assertIn(
            'data = "{\\"message\\": \\"Finance pipeline reminder\\"}"', config
        )

    def test_post_reports_delivery_failure(self):
        failed = subprocess.CompletedProcess(
            args=[], returncode=22, stdout="400", stderr="curl: (22) error"
        )
        with (
            patch.object(reminder, "load_bao_secrets"),
            patch.object(reminder.subprocess, "run", return_value=failed),
        ):
            with self.assertRaisesRegex(RuntimeError, r"HTTP 400"):
                reminder.post_message(
                    "hello", url="https://discord.example.test/webhook"
                )

    def test_post_treats_a_non_2xx_response_as_failure(self):
        redirect = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="302", stderr=""
        )
        with (
            patch.object(reminder, "load_bao_secrets"),
            patch.object(reminder.subprocess, "run", return_value=redirect),
        ):
            with self.assertRaisesRegex(RuntimeError, r"HTTP 302"):
                reminder.post_message(
                    "hello", url="https://discord.example.test/webhook"
                )

    def test_curl_config_escapes_quotes_and_backslashes(self):
        message = 'quote " and slash \\'
        config = reminder._curl_config(
            "https://discord.example.test/webhook",
            json.dumps({"message": message}),
        )
        data_line = next(
            line for line in config.splitlines() if line.startswith("data = ")
        )
        self.assertEqual(
            json.loads(unquote_curl(data_line[len("data = ") :])),
            {"message": message},
        )

    def test_post_rejects_a_missing_webhook(self):
        with (
            patch.object(reminder, "load_bao_secrets"),
            patch.dict(os.environ, {"DISCORD_ALERT_URL": ""}),
            patch.object(
                reminder.subprocess, "run", side_effect=AssertionError("network")
            ),
        ):
            with self.assertRaises(RuntimeError):
                reminder.post_message("hello")

    def test_main_record_writes_the_stamp_and_syncs_it(self):
        with (
            patch.object(reminder, "repo_root", return_value=self.root),
            patch.object(reminder, "_now", return_value=self.now),
            patch.object(reminder, "sync_state") as sync,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            code = reminder.main(["--record"])
        self.assertEqual(code, 0)
        self.assertEqual(reminder.read_stamp(self.stamp), self.now)
        self.assertIn("Recorded pipeline run", stdout.getvalue())
        sync.assert_called_once_with(self.root)

    def test_main_record_warns_when_state_sync_fails(self):
        with (
            patch.object(reminder, "repo_root", return_value=self.root),
            patch.object(reminder, "_now", return_value=self.now),
            patch.object(
                reminder, "sync_state", side_effect=RuntimeError("ssh exit 255")
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            code = reminder.main(["--record"])
        self.assertEqual(code, 0)
        self.assertEqual(reminder.read_stamp(self.stamp), self.now)
        self.assertIn("rpi5 state was not updated", stderr.getvalue())
        self.assertIn("ssh exit 255", stderr.getvalue())

    def test_main_dry_run_prints_without_posting(self):
        with (
            patch.object(reminder, "repo_root", return_value=self.root),
            patch.object(reminder, "_now", return_value=self.now),
            patch.object(
                reminder.subprocess, "run", side_effect=AssertionError("network")
            ),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            code = reminder.main(["--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("no pipeline run is recorded", stdout.getvalue())

    def test_main_posts_the_reminder(self):
        reminder.record_run(self.stamp, self.now - timedelta(days=3))
        posted: list[str] = []
        with (
            patch.object(reminder, "repo_root", return_value=self.root),
            patch.object(reminder, "_now", return_value=self.now),
            patch.object(reminder, "post_message", side_effect=posted.append),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            code = reminder.main([])
        self.assertEqual(code, 0)
        self.assertEqual(
            posted,
            [
                "Finance pipeline reminder: 3 days since you last ran the "
                "pipeline skills (last run: Dec 18, 2026)."
            ],
        )
        self.assertIn("Reminder sent", stdout.getvalue())

    def test_main_returns_one_when_delivery_fails(self):
        reminder.record_run(self.stamp, self.now - timedelta(days=3))
        with (
            patch.object(reminder, "repo_root", return_value=self.root),
            patch.object(reminder, "_now", return_value=self.now),
            patch.object(reminder, "post_message", side_effect=RuntimeError("boom")),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            code = reminder.main([])
        self.assertEqual(code, 1)
        self.assertIn("Reminder not sent: RuntimeError: boom", stderr.getvalue())
