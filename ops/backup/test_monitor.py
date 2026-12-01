"""Synthetic-only monitor status and alert tests; no provider or database access."""
import io
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
import backup
import monitor


NOW = 1796126400
ENV = {"BACKUP_MONITOR_ENABLED": "true", "BACKUP_B2_KEY_EXPIRES_AT":
       datetime.fromtimestamp(NOW + 90 * backup.DAY, timezone.utc).isoformat()}


class MonitorTests(unittest.TestCase):
    def run_monitor(self, monitor_days=90, upload_days=90, **updates):
        env = dict(ENV, **updates)
        if "BACKUP_B2_KEY_EXPIRES_AT" not in updates:
            env["BACKUP_B2_KEY_EXPIRES_AT"] = datetime.fromtimestamp(
                NOW + upload_days * backup.DAY, timezone.utc).isoformat()
        with patch.object(monitor, "B2") as client, patch.object(monitor.time, "time", return_value=NOW), \
                patch.object(monitor, "newest_backup", return_value=(NOW - 60) * 1000), \
                patch("sys.stdout", new_callable=io.StringIO) as stream:
            client.return_value.auth = {"applicationKeyExpirationTimestamp":
                                        (NOW + monitor_days * backup.DAY) * 1000}
            result = monitor.run(env)
        return result, [json.loads(line) for line in stream.getvalue().splitlines()]

    def test_healthy_keys_have_no_warning(self):
        warnings, events = self.run_monitor()
        self.assertEqual(warnings, [])
        self.assertEqual(events[0]["event"], "backup_monitor_ok")
        self.assertEqual(events[0]["latestUploadAgeSeconds"], 60)

    def test_each_expiring_key_is_reported_without_hiding_the_other(self):
        for monitor_days, upload_days, expected in (
                (12, 90, ["MONITOR_KEY_EXPIRING"]),
                (90, 12, ["UPLOAD_KEY_EXPIRING"]),
                (12, 12, ["MONITOR_KEY_EXPIRING", "UPLOAD_KEY_EXPIRING"]),
                (14, 14, ["MONITOR_KEY_EXPIRING", "UPLOAD_KEY_EXPIRING"]),
                (0.25, 0.25, ["MONITOR_KEY_EXPIRING", "UPLOAD_KEY_EXPIRING"])):
            with self.subTest(monitor_days=monitor_days, upload_days=upload_days):
                warnings, events = self.run_monitor(monitor_days, upload_days)
                self.assertEqual(warnings, expected)
                self.assertEqual(events[0]["event"], "backup_monitor_warning")
                self.assertEqual(events[0]["warningCodes"], expected)

    def test_expired_keys_are_still_hard_failures(self):
        for monitor_days, upload_days, code in ((0, 90, "MONITOR_KEY_EXPIRED"),
                (-1, 90, "MONITOR_KEY_EXPIRED"), (90, 0, "UPLOAD_KEY_EXPIRED"),
                (90, -1, "UPLOAD_KEY_EXPIRED")):
            with self.subTest(code=code), self.assertRaisesRegex(backup.BackupError, code):
                self.run_monitor(monitor_days, upload_days)

    def test_upload_expiry_must_be_valid_and_timezone_aware(self):
        for expiry in ("invalid", "2026-12-13T12:52:03", "2026-12-13"):
            with self.subTest(expiry=expiry), self.assertRaisesRegex(backup.BackupError, "INVALID_UPLOAD_KEY_EXPIRY"):
                self.run_monitor(BACKUP_B2_KEY_EXPIRES_AT=expiry)

    def test_missing_or_stale_uploads_never_become_expiry_warnings(self):
        for latest in (0, (NOW - 31 * 3600) * 1000):
            with patch.object(monitor, "B2") as client, \
                    patch.object(monitor.time, "time", return_value=NOW), \
                    patch.object(monitor, "newest_backup", return_value=latest):
                client.return_value.auth = {"applicationKeyExpirationTimestamp": (NOW + 12 * backup.DAY) * 1000}
                with self.assertRaisesRegex(backup.BackupError, "BACKUP_MISSING_OR_STALE"):
                    monitor.run(ENV)

    def test_disabled_monitor_has_no_provider_access(self):
        with patch.object(monitor, "B2") as client, self.assertRaisesRegex(backup.BackupError, "MONITOR_NOT_ENABLED"):
            monitor.run({})
        client.assert_not_called()

    def main_monitor(self, warnings=None, run_error=None, alert_error=None, enabled=True):
        with patch.dict(monitor.os.environ, {"BACKUP_MONITOR_ENABLED": "true" if enabled else "false"}), \
                patch.object(monitor, "run", return_value=warnings or [], side_effect=run_error), \
                patch.object(monitor, "send_alert", side_effect=alert_error) as alert, \
                patch("sys.stdout", new_callable=io.StringIO) as stream:
            result = monitor.main()
        return result, alert, [json.loads(line) for line in stream.getvalue().splitlines()]

    def test_warning_completion_requires_all_existing_alerts_to_succeed(self):
        codes = ["MONITOR_KEY_EXPIRING", "UPLOAD_KEY_EXPIRING"]
        result, alert, events = self.main_monitor(codes)
        self.assertEqual(result, 0)
        self.assertEqual(alert.call_count, 2)
        self.assertEqual([args.args[1] for args in alert.call_args_list], codes)
        self.assertEqual(events[-1]["event"], "backup_monitor_completed_with_warnings")
        self.assertFalse(any(event["event"] == "backup_monitor_failed" for event in events))

    def test_alert_delivery_failure_is_still_failed_and_other_warning_is_attempted(self):
        codes = ["MONITOR_KEY_EXPIRING", "UPLOAD_KEY_EXPIRING"]
        result, alert, events = self.main_monitor(codes, alert_error=[RuntimeError("synthetic-secret"), None])
        self.assertEqual(result, 1)
        self.assertEqual(alert.call_count, 2)
        self.assertTrue(any(event["event"] == "backup_alert_failed" for event in events))
        self.assertTrue(any(event.get("code") == "BACKUP_ALERT_SEND_FAILED" for event in events))
        self.assertFalse(any(event["event"] == "backup_monitor_completed_with_warnings" for event in events))
        self.assertNotIn("synthetic-secret", json.dumps(events))

    def test_real_faults_remain_failed_and_send_the_original_alert(self):
        for code in ("BACKUP_MISSING_OR_STALE", "B2_HTTP_403", "B2_RETENTION_NOT_VERIFIED",
                     "UPLOAD_KEY_EXPIRED", "MONITOR_KEY_EXPIRED", "BACKUP_MONITOR_TIMEOUT"):
            with self.subTest(code=code):
                result, alert, events = self.main_monitor(run_error=backup.BackupError(code))
                self.assertEqual(result, 1)
                self.assertEqual(alert.call_args.args[1], code)
                self.assertEqual(events[0]["event"], "backup_monitor_failed")
                self.assertFalse(any(event["event"] == "backup_monitor_completed_with_warnings" for event in events))

    def test_unexpected_error_is_redacted_and_disabled_jobs_do_not_email(self):
        result, alert, events = self.main_monitor(run_error=ValueError("synthetic-secret"))
        self.assertEqual(result, 1)
        self.assertNotIn("synthetic-secret", json.dumps(events))
        self.assertEqual(alert.call_args.args[1], "BACKUP_MONITOR_FAILED")
        result, alert, _ = self.main_monitor(run_error=backup.BackupError("MONITOR_NOT_ENABLED"), enabled=False)
        self.assertEqual(result, 1)
        alert.assert_not_called()

    def test_success_without_warning_does_not_send_email(self):
        result, alert, events = self.main_monitor()
        self.assertEqual(result, 0)
        alert.assert_not_called()
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
