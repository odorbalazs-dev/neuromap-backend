"""Synthetic-only owner recovery tests; no GUI, provider, or production data."""
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from backup import BackupError
import owner_recovery as owner

PASSWORD = "synthetic-only-recovery-password-20261215"


class OwnerBoundaryTests(unittest.TestCase):
    def test_password_is_child_only_and_unrelated_credentials_are_not_inherited(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic", "BACKUP_B2_APPLICATION_KEY": "synthetic",
                "AGE_PASSPHRASE_FD": "99", "AGE_PASSPHRASE_WORK_FACTOR": "1"}):
            env = owner.crypto_environment("synthetic-tools", PASSWORD)
            self.assertEqual(env["AGE_PASSPHRASE"], PASSWORD)
            self.assertEqual(env["AGE_PASSPHRASE_WORK_FACTOR"], "18")
            for name in ("OPENAI_API_KEY", "BACKUP_B2_APPLICATION_KEY", "AGE_PASSPHRASE_FD"):
                self.assertNotIn(name, env)
            self.assertNotIn("AGE_PASSPHRASE", owner.crypto_environment("synthetic-tools"))
            self.assertEqual(os.environ["AGE_PASSPHRASE_WORK_FACTOR"], "1")

    def test_empty_short_and_multiline_passwords_are_rejected(self):
        for password in ("", "short", "x" * 23, "x" * 257, "x" * 25 + "\n"):
            with self.subTest(length=len(password)):
                with self.assertRaisesRegex(BackupError, "OWNER_PASSPHRASE_FORMAT"):
                    owner.crypto_environment("synthetic-tools", password)

    def test_credentials_are_not_arguments_or_logged_errors(self):
        result = subprocess.CompletedProcess([], 1, b"PRIVATE-SYNTHETIC", b"PASSWORD-SYNTHETIC")
        with patch.object(Path, 'is_file', return_value=True), \
                patch.object(owner.subprocess, 'run', return_value=result) as run, \
                patch('sys.stdout', new_callable=io.StringIO) as output:
            with self.assertRaisesRegex(BackupError, '^OWNER_CRYPTO_FAILED$'):
                owner.age_call('synthetic-tools', 'age', ['-e', '-j', 'batchpass'], b'private', PASSWORD)
            self.assertNotIn(PASSWORD, str(run.call_args.args))
            self.assertEqual(run.call_args.kwargs['input'], b'private')
            self.assertTrue(run.call_args.kwargs['capture_output'])
            self.assertNotIn('PRIVATE-SYNTHETIC', output.getvalue())
            self.assertNotIn('PASSWORD-SYNTHETIC', output.getvalue())

    def test_existing_owner_identity_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / 'identity.age'
            file.write_bytes(b'old-encrypted-file')
            with patch.object(owner, 'age_call') as crypto:
                with self.assertRaisesRegex(BackupError, 'NEW_PRIVATE_OUTPUT_PATH_REQUIRED'):
                    owner.create_encrypted_identity('synthetic-tools', file, PASSWORD)
                crypto.assert_not_called()
            self.assertEqual(file.read_bytes(), b'old-encrypted-file')

    def test_original_file_is_not_an_independent_copy(self):
        with self.assertRaisesRegex(BackupError, 'RECOVERY_COPY_MUST_BE_SEPARATE'):
            owner.verify_recovered_copy('synthetic-tools', 'same.age', 'same.age', PASSWORD, {})

    def test_mismatched_download_is_rejected_before_decryption(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(owner, 'age_call') as crypto:
            original, downloaded = (Path(directory) / name for name in ('original.age', 'copy.age'))
            original.write_bytes(b'encrypted-one')
            downloaded.write_bytes(b'encrypted-two')
            receipt = {'encryptedIdentitySha256': owner.hashlib.sha256(original.read_bytes()).hexdigest()}
            with self.assertRaisesRegex(BackupError, 'RECOVERY_COPY_HASH_MISMATCH'):
                owner.verify_recovered_copy('synthetic-tools', original, downloaded, PASSWORD, receipt)
            crypto.assert_not_called()

    def test_preselected_download_is_hash_checked_and_returned(self):
        with tempfile.TemporaryDirectory() as directory:
            original, downloaded = (Path(directory) / name for name in ('original.age', 'copy.age'))
            original.write_bytes(b'encrypted-one')
            downloaded.write_bytes(original.read_bytes())
            receipt = {'encryptedIdentitySha256': owner.hashlib.sha256(original.read_bytes()).hexdigest()}
            self.assertEqual(owner.validate_recovery_copy(original, downloaded, receipt), downloaded)

    def test_missing_preselected_download_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / 'original.age'
            original.write_bytes(b'encrypted-one')
            receipt = {'encryptedIdentitySha256': owner.hashlib.sha256(original.read_bytes()).hexdigest()}
            with self.assertRaisesRegex(BackupError, '^OWNER_ENCRYPTED_FILE_REQUIRED$'):
                owner.validate_recovery_copy(original, Path(directory) / 'missing.age', receipt)


@unittest.skipUnless(os.environ.get('TEST_AGE_BIN'), 'Set TEST_AGE_BIN for native owner crypto tests')
class NativeOwnerCryptoTests(unittest.TestCase):
    def test_encrypted_identity_and_separately_recovered_copy_work(self):
        tools = os.environ['TEST_AGE_BIN']
        with tempfile.TemporaryDirectory() as directory:
            original, downloaded = (Path(directory) / name for name in ('original.age', 'copy.age'))
            receipt = owner.create_encrypted_identity(tools, original, PASSWORD)
            self.assertTrue(original.read_bytes().startswith(b'age-encryption.org/v1\n'))
            self.assertNotIn(b'AGE-SECRET-KEY-', original.read_bytes())
            self.assertEqual([x.name for x in Path(directory).iterdir()], ['original.age'])
            shutil.copyfile(original, downloaded)
            proof = owner.verify_recovered_copy(tools, original, downloaded, PASSWORD, receipt)
            self.assertTrue(proof['separateCopyHashMatched'])
            self.assertTrue(proof['recoveredKeyEncryptionDecryptionPassed'])
            with self.assertRaisesRegex(BackupError, '^OWNER_CRYPTO_FAILED$'):
                owner.verify_recovered_copy(tools, original, downloaded, 'wrong-' + PASSWORD, receipt)


if __name__ == '__main__':
    unittest.main()
