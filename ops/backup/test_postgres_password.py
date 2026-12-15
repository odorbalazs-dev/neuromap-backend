"""Offline password-verifier boundary checks; synthetic credentials only."""
import os
import unittest
from unittest.mock import patch

from backup import BackupError
import postgres_password


class PasswordBoundaryTests(unittest.TestCase):
    def test_invalid_passwords_never_load_the_native_library(self):
        for value in (None, '', 'short', 'x' * 129, 'x' * 32 + '\n', 'x' * 32 + "'"):
            with self.subTest(value_type=type(value).__name__), \
                    patch.object(postgres_password.ctypes, 'CDLL') as load:
                with self.assertRaisesRegex(BackupError, '^DATABASE_PASSWORD_FORMAT$'):
                    postgres_password.scram_verifier(value, 'synthetic-tools')
                load.assert_not_called()


@unittest.skipUnless(os.environ.get('TEST_PG_BIN'), 'Set TEST_PG_BIN for official native libpq verification')
class NativeVerifierTests(unittest.TestCase):
    def test_native_scram_is_salted_and_never_contains_plaintext(self):
        password = 'synthetic-only-new-password-20261215'
        first = postgres_password.scram_verifier(password, os.environ['TEST_PG_BIN'])
        second = postgres_password.scram_verifier(password, os.environ['TEST_PG_BIN'])
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith('SCRAM-SHA-256$'))
        self.assertNotIn(password, first)


if __name__ == '__main__':
    unittest.main()
