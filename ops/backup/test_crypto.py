"""Real age binaries, synthetic bytes only; does not require a database server."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import backup
from restore import decrypt_verified


@unittest.skipUnless(os.environ.get("TEST_AGE_BIN"), "Set TEST_AGE_BIN for real cryptographic tests")
class AgeIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="synthetic-age-")
        self.root = Path(self.tmp.name)
        suffix = ".exe" if os.name == "nt" else ""
        self.age = str(Path(os.environ["TEST_AGE_BIN"]) / ("age" + suffix))
        self.keygen = str(Path(os.environ["TEST_AGE_BIN"]) / ("age-keygen" + suffix))
        self.identity = self.root / "key.txt"
        subprocess.run([self.keygen, "-o", str(self.identity)], check=True, capture_output=True)
        self.recipient = subprocess.check_output([self.keygen, "-y", str(self.identity)], text=True).strip()
        self.plaintext = (b"Synthetic backup encryption fixture. No customer data.\n" * 4000)
        self.encrypted = self.root / "synthetic.age"
        subprocess.run([self.age, "-r", self.recipient, "-o", str(self.encrypted)],
                       input=self.plaintext, check=True, capture_output=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip_with_real_age(self):
        result = subprocess.check_output([self.age, "-d", "-i", str(self.identity), str(self.encrypted)])
        self.assertEqual(result, self.plaintext)
        self.assertNotIn(self.plaintext[:50], self.encrypted.read_bytes())

    def test_tampering_fails_before_output_is_published(self):
        blob = bytearray(self.encrypted.read_bytes())
        blob[-5] ^= 1
        self.encrypted.write_bytes(blob)
        output = self.root / "never-created.dump"
        with self.assertRaisesRegex(backup.BackupError, "AUTHENTICATION_FAILED"):
            decrypt_verified(self.encrypted, self.identity, backup.file_hashes(self.encrypted)[2], output, self.age)
        self.assertFalse(output.exists())

    def test_wrong_private_key_fails(self):
        wrong_key = self.root / "wrong-key.txt"
        subprocess.run([self.keygen, "-o", str(wrong_key)], check=True, capture_output=True)
        output = self.root / "never-created.dump"
        with self.assertRaisesRegex(backup.BackupError, "AUTHENTICATION_FAILED"):
            decrypt_verified(self.encrypted, wrong_key, backup.file_hashes(self.encrypted)[2], output, self.age)
        self.assertFalse(output.exists())

    def test_plaintext_that_is_not_pg_dump_is_rejected(self):
        output = self.root / "never-created.dump"
        with self.assertRaisesRegex(backup.BackupError, "NOT_POSTGRES_DUMP"):
            decrypt_verified(self.encrypted, self.identity, backup.file_hashes(self.encrypted)[2], output, self.age)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
