"""Synthetic credential rotation boundaries; never contacts Railway or B2."""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from backup import BackupError, MONITOR_CAPS, UPLOAD_CAPS
import rotate_runtime_keys as rotation


def fixtures():
    recipient = 'age1' + 'a' * 58
    expiry = (datetime.now(timezone.utc) + timedelta(days=90)).isoformat()
    payload = {'recipient': recipient, **{role: {'keyId': 'synthetic' + role,
        'applicationKey': 'synthetic-only-secret-' + role, 'expiresAt': expiry} for role in rotation.SERVICES}}
    receipt = {'phase': 'owner_recovery_verified', 'recipient': recipient,
        'localEncryptionDecryptionPassed': True, 'separateCopyHashMatched': True,
        'recoveredKeyEncryptionDecryptionPassed': True, 'ownerAttestedIndependentStorage': True}
    return payload, receipt


class FakeCli:
    def __init__(self):
        self.patch = {}
        self.writes = []
        self.snap = {service: {'deployment': 'existing-' + role, 'cron': 'unchanged'}
                     for role, service in rotation.SERVICES.items()}
        self.snap['synthetic-web'] = {'deployment': 'unchanged-web', 'cron': None}
        self.values = {service: {**rotation.SCOPE, 'BACKUP_SERVICE_MODE': role,
            'BACKUP_RETENTION_DAYS': '30', 'BACKUP_DATABASE_SSL_MODE': 'verify-full',
            ('BACKUP_ENABLED' if role == 'upload' else 'BACKUP_MONITOR_ENABLED'): 'true',
            'UNRELATED': 'keep', 'BACKUP_AGE_RECIPIENT': 'age1' + 'b' * 58}
            for role, service in rotation.SERVICES.items()}

    def pending_patch(self):
        return copy.deepcopy(self.patch)

    def snapshot(self):
        return copy.deepcopy(self.snap)

    def variables(self, service):
        return copy.deepcopy(self.values[service])

    def set_variable(self, service, name, value):
        self.writes.append((service, name))
        self.values[service][name] = value


class RotationTests(unittest.TestCase):
    def run_transfer(self, cli, payload=None, receipt=None):
        default_payload, default_receipt = fixtures()
        return rotation.transfer(cli, payload or default_payload, receipt or default_receipt, verify=lambda _: None)

    def test_exact_runtime_rotation_preserves_other_configuration_and_deployments(self):
        cli = FakeCli()
        result = self.run_transfer(cli)
        self.assertEqual(result['variableWrites'], 7)
        self.assertTrue(result['credentialReadbackMatched'])
        self.assertFalse(result['privateIdentityTransferred'])
        self.assertFalse(result['productionBackupRunVerified'])
        for service in rotation.SERVICES.values():
            self.assertEqual(cli.values[service]['UNRELATED'], 'keep')
        self.assertEqual({name for _, name in cli.writes},
            {'BACKUP_B2_KEY_ID', 'BACKUP_B2_APPLICATION_KEY', 'BACKUP_B2_KEY_EXPIRES_AT', 'BACKUP_AGE_RECIPIENT'})

    def test_unverified_owner_key_prevents_all_provider_and_cli_calls(self):
        payload, receipt = fixtures()
        receipt['separateCopyHashMatched'] = False
        cli, verify = Mock(), Mock()
        with self.assertRaisesRegex(BackupError, 'OWNER_RECOVERY_UNVERIFIED'):
            rotation.transfer(cli, payload, receipt, verify=verify)
        verify.assert_not_called()
        cli.pending_patch.assert_not_called()

    def test_extra_credentials_activation_flags_and_bad_expiry_are_rejected(self):
        payload, receipt = fixtures()
        for name in ('MASTER_KEY', 'RESTORE_SECRET', 'BACKUP_ENABLED', 'BACKUP_DATABASE_URL'):
            with self.subTest(name=name), self.assertRaisesRegex(BackupError, 'INPUT_ALLOWLIST'):
                rotation.desired_values({**payload, name: 'synthetic'}, receipt)
        for expiry in ('not-a-date', '2020-01-01', datetime.now().isoformat()):
            changed = copy.deepcopy(payload)
            changed['upload']['expiresAt'] = expiry
            with self.assertRaisesRegex(BackupError, 'EXPIRY_INVALID'):
                rotation.desired_values(changed, receipt)

    def test_wrong_live_credentials_prevent_all_railway_calls(self):
        payload, receipt = fixtures()
        cli = Mock()
        with self.assertRaisesRegex(BackupError, 'synthetic-unauthorized'):
            rotation.transfer(cli, payload, receipt, verify=Mock(side_effect=BackupError('synthetic-unauthorized')))
        cli.pending_patch.assert_not_called()

    def test_pending_changes_block_all_writes(self):
        cli = FakeCli()
        cli.patch = {'unrelated': 'change'}
        with self.assertRaisesRegex(BackupError, 'PENDING_CHANGES'):
            self.run_transfer(cli)
        self.assertEqual(cli.writes, [])

    def test_wrong_scope_tls_or_monitor_database_access_blocks_both_services(self):
        for role, field, value in (('upload', 'BACKUP_B2_PREFIX', 'other/'),
                ('upload', 'BACKUP_DATABASE_SSL_MODE', 'disable'),
                ('monitor', 'BACKUP_DATABASE_URL', 'synthetic-private'),
                ('monitor', 'BACKUP_SERVICE_MODE', 'upload')):
            cli = FakeCli()
            cli.values[rotation.SERVICES[role]][field] = value
            with self.subTest(field=field), self.assertRaises(BackupError):
                self.run_transfer(cli)
            self.assertEqual(cli.writes, [])

    def test_repeated_matching_import_is_read_only(self):
        cli = FakeCli()
        payload, receipt = fixtures()
        self.run_transfer(cli, payload, receipt)
        self.assertEqual(self.run_transfer(cli, payload, receipt)['variableWrites'], 0)
        self.assertEqual(len(cli.writes), 7)

    def test_unrelated_configuration_drift_is_detected(self):
        cli = FakeCli()
        original_set = cli.set_variable
        def changed(service, name, value):
            original_set(service, name, value)
            cli.values[service]['UNRELATED'] = 'unexpected'
        cli.set_variable = changed
        with self.assertRaisesRegex(BackupError, 'READBACK_OR_UNRELATED_CHANGE'):
            self.run_transfer(cli)

    def test_staged_changes_created_during_rotation_are_not_automatically_committed(self):
        cli = FakeCli()
        cli.pending_patch = lambda: {'unexpected': 'pending'} if cli.writes else {}
        with self.assertRaisesRegex(BackupError, 'STAGED_REVIEW_REQUIRED'):
            self.run_transfer(cli)

    def test_deployment_or_schedule_changes_are_detected(self):
        for field in ('deployment', 'cron'):
            cli = FakeCli()
            original_snapshot = cli.snapshot
            def changed():
                result = original_snapshot()
                if cli.writes:
                    result['synthetic-web'][field] = 'unexpected-change'
                return result
            cli.snapshot = changed
            with self.subTest(field=field), self.assertRaisesRegex(BackupError, 'SERVICE_OR_SCHEDULE_CHANGED'):
                self.run_transfer(cli)

    def test_cli_secrets_use_stdin_and_deployments_are_skipped(self):
        with patch.object(Path, 'is_file', return_value=True):
            cli = rotation.RailwayCli('synthetic-railway.exe')
        with patch.object(rotation.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'{}', b'')) as run:
            secret = 'synthetic-only-secret-value'
            cli.set_variable(rotation.SERVICES['upload'], 'BACKUP_B2_APPLICATION_KEY', secret)
            self.assertNotIn(secret, str(run.call_args.args))
            self.assertEqual(run.call_args.kwargs['input'], secret.encode())
            for flag in ('--stdin', '--skip-deploys', '--service', '--environment', '--project'):
                self.assertIn(flag, run.call_args.args[0])
            self.assertTrue(run.call_args.kwargs['capture_output'])

    def test_real_provider_verification_checks_both_scopes_and_actual_expiry(self):
        payload, _ = fixtures()
        timestamp = datetime.fromisoformat(payload['upload']['expiresAt']).timestamp() * 1000
        clients = [SimpleNamespace(auth={'applicationKeyExpirationTimestamp': timestamp}, check_bucket=Mock()) for _ in range(2)]
        with patch.object(rotation, 'B2', side_effect=clients) as factory:
            rotation.verify_credentials(payload)
            self.assertEqual([call.args[1] for call in factory.call_args_list], [UPLOAD_CAPS, MONITOR_CAPS])
            clients[0].check_bucket.assert_called_once()
        clients[1].auth['applicationKeyExpirationTimestamp'] = timestamp - 10000
        with patch.object(rotation, 'B2', side_effect=clients):
            with self.assertRaisesRegex(BackupError, 'PROVIDER_EXPIRY_MISMATCH'):
                rotation.verify_credentials(payload)


if __name__ == '__main__':
    unittest.main()
