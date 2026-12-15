"""Opt-in real local PostgreSQL/age/TLS round trip using generated synthetic data."""
import base64
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
import backup
from restore import decrypt_verified
from postgres_password import scram_verifier


@unittest.skipUnless(all(os.environ.get(k) for k in ("TEST_PG_BIN", "TEST_AGE_BIN", "TEST_OPENSSL_BIN")),
                     "Set the three TEST_*_BIN tool paths for real integration tests")
class LocalIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="backup-synthetic-")
        cls.root = Path(cls.tmp.name)
        cls.pg = Path(os.environ["TEST_PG_BIN"])
        cls.age = Path(os.environ["TEST_AGE_BIN"])
        cls.openssl = os.environ["TEST_OPENSSL_BIN"]
        cls.suffix = ".exe" if os.name == "nt" else ""
        cls.data = cls.root / "pgdata"
        cls.started = False
        try:
            subprocess.run([str(cls.pg / ("initdb" + cls.suffix)), "-D", str(cls.data),
                "--username=synthetic_admin", "--auth=trust", "--encoding=UTF8", "--locale=C"],
                check=True, capture_output=True, timeout=60)
            subprocess.run([cls.openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(cls.root / "tls.key"), "-out", str(cls.root / "tls.pem"),
                "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
                check=True, capture_output=True, timeout=30)
            (cls.root / "tls.key").chmod(0o600)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                cls.port = sock.getsockname()[1]
            (cls.data / "postgresql.auto.conf").write_text(
                "ssl=on\n" + f"ssl_cert_file='{(cls.root / 'tls.pem').as_posix()}'\n"
                + f"ssl_key_file='{(cls.root / 'tls.key').as_posix()}'\n"
                + "shared_buffers='16MB'\nmax_connections=10\n", encoding="utf-8")
            options = f'-h 127.0.0.1 -p {cls.port}'
            subprocess.run([str(cls.pg / ("pg_ctl" + cls.suffix)), "start", "-D", str(cls.data),
                "-l", str(cls.root / "postgres.log"), "-o", options, "-w"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            cls.started = True
            cls.identity = cls.root / "identity.txt"
            subprocess.run([str(cls.age / ("age-keygen" + cls.suffix)), "-o", str(cls.identity)],
                           check=True, capture_output=True, timeout=30)
            recipient = subprocess.check_output([str(cls.age / ("age-keygen" + cls.suffix)), "-y", str(cls.identity)],
                                                text=True, timeout=30).strip()
            cls.env = {
                "BACKUP_DATABASE_URL": f"postgresql://synthetic_admin:synthetic@127.0.0.1:{cls.port}/source",
                "BACKUP_DATABASE_SSL_MODE": "verify-full",
                "BACKUP_DATABASE_SSL_CA_BASE64": base64.b64encode((cls.root / "tls.pem").read_bytes()).decode(),
                "BACKUP_AGE_RECIPIENT": recipient,
                "AGE_BIN": str(cls.age / ("age" + cls.suffix)),
                "PG_DUMP_BIN": str(cls.pg / ("pg_dump" + cls.suffix)),
            }
            cls.pg_env = backup.postgres_environment(cls.env, cls.root)
            cls.sql("postgres", "CREATE DATABASE source;")
            cls.sql("postgres", "CREATE DATABASE target;")
            cls.sql("source", "CREATE TABLE samples(id integer PRIMARY KEY, note text NOT NULL); "
                    "INSERT INTO samples SELECT x, 'synthetic-' || x FROM generate_series(1,40) x;")
            cls.sql("postgres", "CREATE ROLE neuromap_backup LOGIN PASSWORD 'synthetic'; GRANT pg_read_all_data TO neuromap_backup;")
            cls.env["BACKUP_DATABASE_URL"] = cls.env["BACKUP_DATABASE_URL"].replace("synthetic_admin:", "neuromap_backup:")
        except BaseException as error:
            log = cls.root / "postgres.log"
            diagnostics = log.read_text(errors="replace")[-2000:] if log.exists() else "No server log"
            if isinstance(error, subprocess.CalledProcessError):
                diagnostics += "\n" + (error.stderr or b"").decode(errors="replace")[-1500:]
                diagnostics += "\n" + (error.stdout or b"").decode(errors="replace")[-1500:]
            cls.tearDownClass()
            raise AssertionError("Local synthetic PostgreSQL setup failed: " + diagnostics) from error

    @classmethod
    def sql(cls, db, statement):
        env = {**cls.pg_env, "PGDATABASE": db, "PGOPTIONS": ""}
        result = subprocess.run([str(cls.pg / ("psql" + cls.suffix)), "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1"],
                                input=statement, text=True, capture_output=True, env=env, timeout=30)
        if result.returncode:
            raise AssertionError("Synthetic SQL failed: " + result.stderr)
        return result.stdout.strip()

    def test_native_password_verifier_avoids_plaintext_sql(self):
        fresh = 'synthetic-only-new-password-20261215'
        try:
            verifier = scram_verifier(fresh, self.pg)
            self.assertNotIn(fresh, verifier)
            self.sql('source', "ALTER ROLE neuromap_backup PASSWORD '" + verifier + "';")
            self.assertEqual(self.sql('source', "SELECT rolpassword LIKE 'SCRAM-SHA-256$%' "
                "FROM pg_authid WHERE rolname='neuromap_backup'"), 't')
        finally:
            self.sql('source', "ALTER ROLE neuromap_backup PASSWORD 'synthetic';")

    @classmethod
    def tearDownClass(cls):
        if cls.started or (cls.data / "postmaster.pid").exists():
            subprocess.run([str(cls.pg / ("pg_ctl" + cls.suffix)), "stop", "-D", str(cls.data), "-m", "immediate", "-w"],
                           capture_output=True, timeout=60, check=True)
        cls.tmp.cleanup()

    def test_real_roundtrip_and_tampering(self):
        self.assertEqual(self.sql("source", "SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid();"), "t")
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            encrypted = backup.encrypted_dump(self.env, directory)
            digest = backup.file_hashes(encrypted)[2]
            target = Path(directory) / "verified.dump"
            decrypt_verified(encrypted, self.identity, digest, target, self.env["AGE_BIN"],
                             str(self.pg / ("pg_restore" + self.suffix)))
            result = subprocess.run([str(self.pg / ("pg_restore" + self.suffix)), "--no-owner", "--no-acl",
                                     "--exit-on-error", "--single-transaction", "-d", "target", str(target)],
                                    env={**self.pg_env, "PGOPTIONS": ""}, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, "Synthetic restore failed")
            self.assertEqual(self.sql("target", "SELECT count(*) FROM samples;"), "40")
            self.assertEqual(self.sql("source", "SELECT md5(string_agg(note, ',' ORDER BY id)) FROM samples;"),
                             self.sql("target", "SELECT md5(string_agg(note, ',' ORDER BY id)) FROM samples;"))
            self.assertEqual(self.sql("target", "SELECT count(*) FROM pg_constraint WHERE conrelid='samples'::regclass AND contype='p';"), "1")
            tampered = Path(directory) / "tampered.age"
            raw = bytearray(encrypted.read_bytes())
            raw[-10] ^= 1
            tampered.write_bytes(raw)
            rejected = Path(directory) / "must-not-exist.dump"
            with self.assertRaisesRegex(backup.BackupError, "HASH_MISMATCH"):
                decrypt_verified(tampered, self.identity, digest, rejected, self.env["AGE_BIN"])
            with self.assertRaisesRegex(backup.BackupError, "AUTHENTICATION_FAILED"):
                decrypt_verified(tampered, self.identity, backup.file_hashes(tampered)[2], rejected, self.env["AGE_BIN"])
            self.assertFalse(rejected.exists())

    def test_wrong_ca_verification_fails(self):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            wrong_ca = Path(directory) / "wrong-ca.pem"
            subprocess.run([self.openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(Path(directory) / "wrong-ca.key"), "-out", str(wrong_ca),
                "-days", "1", "-subj", "/CN=wrong-test-ca"], check=True, capture_output=True, timeout=30)
            env = {**self.env, "BACKUP_DATABASE_SSL_CA_BASE64": base64.b64encode(wrong_ca.read_bytes()).decode()}
            with self.assertRaises(backup.BackupError):
                backup.encrypted_dump(env, directory)

    def test_size_limit_fails_closed(self):
        with tempfile.TemporaryDirectory(dir=self.root) as directory, self.assertRaises(backup.BackupError):
            backup.encrypted_dump({**self.env, "BACKUP_MAX_BYTES": "1024"}, directory)


if __name__ == "__main__":
    unittest.main()
