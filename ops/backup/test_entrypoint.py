import unittest
from unittest.mock import Mock, patch
import entrypoint as m


class EntrypointTests(unittest.TestCase):
    def test_default_disabled_has_no_side_effect(self):
        with patch.object(m, 'B2') as client, patch.object(m.backup, 'main') as backup, patch.object(m, 'emit'):
            self.assertEqual(m.main({}), 0)
            client.assert_not_called()
            backup.assert_not_called()

    def test_invalid_mode_and_foreign_secrets_are_refused(self):
        for env in ({'BACKUP_SERVICE_MODE': 'unexpected'},
                    {'BACKUP_SERVICE_MODE': 'upload', 'STRIPE_SECRET_KEY': 'secret'},
                    {'BACKUP_SERVICE_MODE': 'monitor', 'BACKUP_DATABASE_URL': 'secret'},
                    {'BACKUP_SERVICE_MODE': 'upload', 'BACKUP_RESEND_API_KEY': 'secret'},
                    {'BACKUP_SERVICE_MODE': 'upload', 'BACKUP_AGE_IDENTITY': 'secret'}):
            with patch.object(m, 'B2') as client, patch.object(m, 'emit') as log:
                self.assertEqual(m.main(env), 1)
                self.assertNotIn('secret', str(log.call_args))
                client.assert_not_called()

    def test_upload_preflight_does_not_export_or_email(self):
        with patch.object(m, 'B2') as client, patch.object(m, 'emit') as log:
            self.assertEqual(m.main({'BACKUP_SERVICE_MODE': 'preflight-upload'}), 0)
            client.return_value.check_bucket.assert_called_once()
            client.return_value.upload.assert_not_called()
            self.assertFalse(log.call_args.kwargs['databaseExported'])

    def test_preflight_refuses_enabled_job(self):
        with patch.object(m, 'B2') as client, patch.object(m, 'emit'):
            self.assertEqual(m.main({'BACKUP_SERVICE_MODE': 'preflight-upload', 'BACKUP_ENABLED': 'true'}), 1)
            client.assert_not_called()

    def test_monitor_preflight_does_not_require_a_real_backup(self):
        with patch.object(m, 'B2') as client, patch.object(m.monitor, 'newest_backup', return_value=0), patch.object(m, 'emit') as log:
            self.assertEqual(m.main({'BACKUP_SERVICE_MODE': 'preflight-monitor'}), 0)
            self.assertEqual(client.call_args.args[1], m.MONITOR_CAPS)
            self.assertFalse(log.call_args.kwargs['productionBackupPresent'])

    def test_database_preflight_is_readonly_check_only(self):
        with patch.object(m, 'B2'), patch.object(m, 'postgres_environment', return_value={}), \
                patch.object(m, 'verify_readonly_connection') as verify, patch.object(m, 'emit'):
            self.assertEqual(m.main({'BACKUP_SERVICE_MODE': 'preflight-upload', 'BACKUP_DATABASE_URL': 'synthetic'}), 0)
            verify.assert_called_once()


if __name__ == '__main__':
    unittest.main()
