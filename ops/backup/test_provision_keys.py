"""No network or real credentials: key provisioning boundary tests."""
import copy
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import backup
import provision_keys
from test_backup import ENV, authorization, bucket


class ProvisioningTests(unittest.TestCase):
    def test_noninteractive_prompt_is_rejected_before_any_side_effect(self):
        with patch('provision_keys.sys.stdin.isatty', return_value=False), \
                patch('provision_keys.request_json') as request:
            with self.assertRaisesRegex(backup.BackupError, 'INTERACTIVE_TERMINAL_REQUIRED'):
                provision_keys.provision(SimpleNamespace())
            request.assert_not_called()

    def exercise(self, failure=None):
        auth = authorization({'writeKeys', 'listBuckets', 'readBucketRetentions', 'readBucketEncryption'})
        auth.update(accountId='synthetic-account', authorizationToken='synthetic-management-token')
        settings = bucket()
        settings['bucketName'] = ENV['BACKUP_B2_BUCKET']
        if failure == 'retention':
            settings['fileLockConfiguration']['value']['defaultRetention']['mode'] = 'governance'
        calls, encrypted = [], []

        def request(url, headers, body=None, method='POST'):
            if url.endswith('b2_authorize_account'):
                return auth
            if url.endswith('b2_list_buckets'):
                return {'buckets': [settings]}
            self.assertTrue(url.endswith('b2_create_key'))
            calls.append(copy.deepcopy(body))
            if failure == 'second-key' and len(calls) == 2:
                raise backup.BackupError('B2_HTTP_503')
            return {**body, 'applicationKeyId': 'synthetic-id-' + str(len(calls)),
                    'applicationKey': 'synthetic-child-secret-' + str(len(calls))}

        with tempfile.TemporaryDirectory() as directory, \
                patch('provision_keys.sys.stdin.isatty', return_value=True), \
                patch('provision_keys.getpass.getpass', side_effect=['001122334455', 'synthetic-master-secret']), \
                patch('provision_keys.subprocess.run', return_value=SimpleNamespace(returncode=0)), \
                patch('provision_keys.request_json', side_effect=request), \
                patch('provision_keys.encrypt_bundle', side_effect=lambda b, *_: encrypted.append(copy.deepcopy(b))), \
                patch('sys.stdout', new_callable=io.StringIO) as output:
            args=SimpleNamespace(output=str(Path(directory)/'keys.age'), prefix='postgres/',
                age='mock-age', recipient='mock-recipient', bucket=ENV['BACKUP_B2_BUCKET'],
                bucket_id=ENV['BACKUP_B2_BUCKET_ID'], endpoint=ENV['BACKUP_B2_ENDPOINT'])
            if failure:
                with self.assertRaises(backup.BackupError):
                    provision_keys.provision(args)
            else:
                provision_keys.provision(args)
            self.assertEqual(list(Path(directory).iterdir()), [])
            self.assertNotIn('synthetic-master-secret', output.getvalue())
            self.assertNotIn('synthetic-child-secret', output.getvalue())
            self.assertNotIn('synthetic-master-secret', json.dumps(encrypted))
            self.assertNotIn('synthetic-management-token', json.dumps(encrypted))
        return calls, encrypted

    def test_creates_only_three_scoped_keys_without_persisting_master(self):
        calls, encrypted = self.exercise()
        self.assertEqual(len(calls), 3)
        self.assertEqual([len(x['keys']) for x in encrypted], [1, 2, 3])
        self.assertEqual([set(x['capabilities']) for x in calls],
                         [backup.UPLOAD_CAPS, backup.MONITOR_CAPS, provision_keys.RESTORE_CAPS])
        for request in calls:
            self.assertEqual(request['bucketIds'], [ENV['BACKUP_B2_BUCKET_ID']])
            self.assertEqual(request['namePrefix'], 'postgres/')
            self.assertEqual(request['validDurationInSeconds'], 90 * 86400)

    def test_unprotected_bucket_prevents_key_creation(self):
        calls, encrypted = self.exercise('retention')
        self.assertEqual(calls, [])
        self.assertEqual(encrypted, [])

    def test_partial_success_preserves_created_key_encrypted(self):
        calls, encrypted = self.exercise('second-key')
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(encrypted), 1)
        self.assertEqual(encrypted[0]['keys'][0]['purpose'], 'upload')

    def test_preselected_public_id_needs_only_one_secret_prompt(self):
        with patch('provision_keys.getpass.getpass', return_value='synthetic-master-secret') as prompt, \
                patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(provision_keys.read_management_credentials('001122334455'),
                             ('001122334455', 'synthetic-master-secret'))
            prompt.assert_called_once()
            self.assertNotIn('synthetic-master-secret', output.getvalue())

    def test_empty_repeated_id_or_malformed_secret_rejected(self):
        cases = [('', 'BACKBLAZE_APPLICATION_KEY_EMPTY'),
                 ('001122334455', 'BACKBLAZE_KEY_ID_USED_AS_SECRET'),
                 ('Application Key: secret', 'BACKBLAZE_APPLICATION_KEY_COPY_INVALID'),
                 ('"synthetic-master-secret"', 'BACKBLAZE_APPLICATION_KEY_COPY_INVALID')]
        for value, code in cases:
            with self.subTest(code=code), \
                    patch('provision_keys.getpass.getpass', return_value=value), \
                    patch('sys.stdout', new_callable=io.StringIO):
                with self.assertRaisesRegex(backup.BackupError, code):
                    provision_keys.read_management_credentials('001122334455')

    def test_http_error_reports_only_stage_status_and_allowlisted_code(self):
        for stage in ('AUTHORIZE', 'BUCKET_CHECK', 'CREATE_UPLOAD', 'CREATE_MONITOR', 'CREATE_RESTORE'):
            with self.subTest(stage=stage), \
                    patch('provision_keys.request_json', side_effect=backup.B2HTTPError(401, 'unauthorized')), \
                    patch('sys.stdout', new_callable=io.StringIO) as output:
                with self.assertRaisesRegex(backup.BackupError, '^B2_' + stage + '_HTTP_401_UNAUTHORIZED$'):
                    provision_keys.provisioning_request(stage, 'https://api.backblazeb2.com/b2api/v4/example',
                        {'Authorization': 'synthetic-private-token'})
                self.assertNotIn('synthetic-private-token', output.getvalue())

    def test_unknown_stage_rejected_before_request(self):
        with patch('provision_keys.request_json') as request:
            with self.assertRaisesRegex(backup.BackupError, 'INVALID_PROVISIONING_STAGE'):
                provision_keys.provisioning_request('untrusted-private-data')
            request.assert_not_called()


if __name__ == '__main__':
    unittest.main()
