"""No network or real credentials: key provisioning boundary tests."""
import copy
import io
import json
from pathlib import Path
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch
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

    def exercise(self, failure=None, gui=False):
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
                patch('provision_keys.read_management_credentials_gui', return_value=('001122334455', 'synthetic-master-secret')) as gui_reader, \
                patch('provision_keys.subprocess.run', return_value=SimpleNamespace(returncode=0)), \
                patch('provision_keys.request_json', side_effect=request), \
                patch('provision_keys.encrypt_bundle', side_effect=lambda b, *_: encrypted.append(copy.deepcopy(b))), \
                patch('sys.stdout', new_callable=io.StringIO) as output:
            args=SimpleNamespace(output=str(Path(directory)/'keys.age'), prefix='postgres/',
                age='mock-age', recipient='mock-recipient', bucket=ENV['BACKUP_B2_BUCKET'],
                bucket_id=ENV['BACKUP_B2_BUCKET_ID'], endpoint=ENV['BACKUP_B2_ENDPOINT'], gui=gui)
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
            if gui:
                gui_reader.assert_called_once_with(None)
            else:
                gui_reader.assert_not_called()
        return calls, encrypted

    def test_gui_mode_preserves_scopes_and_encrypted_only_storage(self):
        calls, encrypted = self.exercise(gui=True)
        self.assertEqual(len(calls), 3)
        self.assertEqual([set(x['capabilities']) for x in calls],
                         [backup.UPLOAD_CAPS, backup.MONITOR_CAPS, provision_keys.RESTORE_CAPS])
        self.assertEqual([len(x['keys']) for x in encrypted], [1, 2, 3])

    def test_gui_cancel_prevents_all_provider_calls(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch('provision_keys.sys.stdin.isatty', return_value=True), \
                patch('provision_keys.subprocess.run', return_value=SimpleNamespace(returncode=0)), \
                patch('provision_keys.read_management_credentials_gui', side_effect=backup.BackupError('OWNER_KEY_ENTRY_CANCELLED')), \
                patch('provision_keys.request_json') as request, \
                patch('sys.stdout', new_callable=io.StringIO):
            args = SimpleNamespace(output=str(Path(directory) / 'keys.age'), prefix='postgres/',
                age='mock-age', recipient='mock-recipient', bucket=ENV['BACKUP_B2_BUCKET'],
                bucket_id=ENV['BACKUP_B2_BUCKET_ID'], endpoint=ENV['BACKUP_B2_ENDPOINT'], gui=True)
            with self.assertRaisesRegex(backup.BackupError, '^OWNER_KEY_ENTRY_CANCELLED$'):
                provision_keys.provision(args)
            request.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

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


class OwnerDialogTests(unittest.TestCase):
    def fake_tk(self, answers):
        module = ModuleType('tkinter')
        root = Mock()
        module.Tk = Mock(return_value=root)
        module.TclError = RuntimeError
        module.simpledialog = SimpleNamespace(askstring=Mock(side_effect=answers))
        module.messagebox = SimpleNamespace(showerror=Mock())
        return module, root

    def test_secret_is_masked_and_never_printed(self):
        tk, root = self.fake_tk(['001122334455', 'synthetic-master-secret'])
        with patch.dict('sys.modules', {'tkinter': tk}), \
                patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(provision_keys.read_management_credentials_gui(),
                             ('001122334455', 'synthetic-master-secret'))
            self.assertNotIn('synthetic-master-secret', output.getvalue())
        calls = tk.simpledialog.askstring.call_args_list
        self.assertEqual(calls[1].kwargs['show'], '*')
        root.destroy.assert_called_once()

    def test_empty_or_invalid_secret_stays_in_masked_dialog(self):
        tk, root = self.fake_tk(['001122334455', '', '001122334455', 'synthetic-master-secret'])
        with patch.dict('sys.modules', {'tkinter': tk}):
            self.assertEqual(provision_keys.read_management_credentials_gui()[1], 'synthetic-master-secret')
        self.assertEqual(tk.messagebox.showerror.call_count, 2)
        for call in tk.simpledialog.askstring.call_args_list[1:]:
            self.assertEqual(call.kwargs['show'], '*')
        root.destroy.assert_called_once()

    def test_cancel_destroys_window_without_credentials(self):
        for answers in ([None], ['001122334455', None]):
            tk, root = self.fake_tk(answers)
            with self.subTest(answers=answers), patch.dict('sys.modules', {'tkinter': tk}):
                with self.assertRaisesRegex(backup.BackupError, '^OWNER_KEY_ENTRY_CANCELLED$'):
                    provision_keys.read_management_credentials_gui()
            root.destroy.assert_called_once()

    def test_preselected_public_id_only_prompts_for_masked_secret(self):
        tk, root = self.fake_tk(['synthetic-master-secret'])
        with patch.dict('sys.modules', {'tkinter': tk}):
            self.assertEqual(provision_keys.read_management_credentials_gui('001122334455')[0], '001122334455')
        tk.simpledialog.askstring.assert_called_once()
        self.assertEqual(tk.simpledialog.askstring.call_args.kwargs['show'], '*')
        root.destroy.assert_called_once()

    def test_invalid_key_id_is_not_forwarded(self):
        tk, root = self.fake_tk(['not a key', '001122334455', 'synthetic-master-secret'])
        with patch.dict('sys.modules', {'tkinter': tk}):
            self.assertEqual(provision_keys.read_management_credentials_gui()[0], '001122334455')
        tk.messagebox.showerror.assert_called_once()
        root.destroy.assert_called_once()

    def test_missing_display_fails_closed(self):
        tk, _ = self.fake_tk([])
        tk.Tk.side_effect = tk.TclError('synthetic display failure')
        with patch.dict('sys.modules', {'tkinter': tk}):
            with self.assertRaisesRegex(backup.BackupError, '^OWNER_GUI_UNAVAILABLE$'):
                provision_keys.read_management_credentials_gui()


if __name__ == '__main__':
    unittest.main()
