import copy
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import backup
import monitor


ENV = {
    "BACKUP_B2_BUCKET_ID": "test-bucket-id", "BACKUP_B2_BUCKET": "synthetic-backups",
    "BACKUP_B2_PREFIX": "postgres/", "BACKUP_B2_ENDPOINT": "https://s3.eu-central-003.backblazeb2.com",
}


def authorization(caps=backup.UPLOAD_CAPS):
    return {"applicationKeyExpirationTimestamp": int((time.time() + 90 * backup.DAY) * 1000),
            "apiInfo": {"storageApi": {"apiUrl": "https://api003.backblazeb2.com",
                "s3ApiUrl": ENV["BACKUP_B2_ENDPOINT"], "allowed": {
                    "buckets": [{"id": ENV["BACKUP_B2_BUCKET_ID"], "name": ENV["BACKUP_B2_BUCKET"]}],
                    "namePrefix": "postgres/", "capabilities": sorted(caps)}}}}


def bucket():
    return {"bucketId": ENV["BACKUP_B2_BUCKET_ID"], "bucketType": "allPrivate",
        "defaultServerSideEncryption": {"isClientAuthorizedToRead": True,
            "value": {"mode": "SSE-B2", "algorithm": "AES256"}},
        "fileLockConfiguration": {"isClientAuthorizedToRead": True, "value": {
            "isFileLockEnabled": True, "defaultRetention": {
                "mode": "compliance", "period": {"duration": 30, "unit": "days"}}}},
        "lifecycleRules": [{"fileNamePrefix": "postgres/", "daysFromUploadingToHiding": 30,
                            "daysFromHidingToDeleting": 1}]}


def uploaded():
    return {"fileId": "synthetic-id", "action": "upload", "bucketId": ENV["BACKUP_B2_BUCKET_ID"],
        "fileName": "postgres/2026/09/12/" + "a" * 32 + ".dump.age", "contentLength": 512,
        "contentSha1": "a" * 40, "fileInfo": {"ciphertext-sha256": "b" * 64},
        "uploadTimestamp": int(time.time() * 1000),
        "fileRetention": {"isClientAuthorizedToRead": True, "value": {
            "mode": "compliance", "retainUntilTimestamp": int((time.time() + 30 * backup.DAY) * 1000)}},
        "serverSideEncryption": {"mode": "SSE-B2", "algorithm": "AES256"}}


class PolicyTests(unittest.TestCase):
    def test_accepts_exact_upload_scope(self):
        backup.validate_authorization(authorization(), ENV, backup.UPLOAD_CAPS)

    def test_rejects_broad_caps_individually(self):
        for capability in ("deleteFiles", "writeKeys", "writeBucketRetentions", "bypassGovernance",
                           "readFiles", "writeBucketEncryption", "listAllBucketNames"):
            with self.subTest(capability=capability), self.assertRaisesRegex(backup.BackupError, "UNSAFE_CAPABILITIES"):
                backup.validate_authorization(authorization(backup.UPLOAD_CAPS | {capability}), ENV, backup.UPLOAD_CAPS)

    def test_rejects_missing_cap(self):
        with self.assertRaises(backup.BackupError):
            backup.validate_authorization(authorization({"writeFiles"}), ENV, backup.UPLOAD_CAPS)

    def test_rejects_unrestricted_or_wrong_buckets(self):
        for buckets in (None, [], [{"id": "another", "name": "another"}],
                        [{"id": ENV["BACKUP_B2_BUCKET_ID"], "name": ENV["BACKUP_B2_BUCKET"]}] * 2):
            auth = authorization()
            auth["apiInfo"]["storageApi"]["allowed"]["buckets"] = buckets
            with self.subTest(buckets=buckets), self.assertRaises(backup.BackupError):
                backup.validate_authorization(auth, ENV, backup.UPLOAD_CAPS)

    def test_rejects_wrong_prefix_and_region(self):
        for field, value in (("prefix", None), ("prefix", ""), ("region", "https://s3.us-west-001.backblazeb2.com")):
            auth = authorization()
            storage = auth["apiInfo"]["storageApi"]
            if field == "prefix":
                storage["allowed"]["namePrefix"] = value
            else:
                storage["s3ApiUrl"] = value
            with self.subTest(field=field, value=value), self.assertRaises(backup.BackupError):
                backup.validate_authorization(auth, ENV, backup.UPLOAD_CAPS)

    def test_rejects_nonexpiring_expired_and_excessive_keys(self):
        for expiry in (None, 1, int((time.time() + 365 * backup.DAY) * 1000)):
            auth = authorization()
            auth["applicationKeyExpirationTimestamp"] = expiry
            with self.subTest(expiry=expiry), self.assertRaises(backup.BackupError):
                backup.validate_authorization(auth, ENV, backup.UPLOAD_CAPS)

    def test_endpoint_credentials_and_redirect_targets(self):
        for url in ("http://api.backblazeb2.com", "https://api.backblazeb2.com.evil.test",
                    "https://evil.test/backblazeb2.com", "https://u:p@api.backblazeb2.com",
                    "https://api.backblazeb2.com:8080", "https://127.0.0.1"):
            with self.subTest(url=url), self.assertRaises(backup.BackupError):
                backup.b2_url(url)

    def test_bucket_settings(self):
        backup.validate_bucket(bucket(), ENV)
        for kind in ("public", "unreadable", "governance", "no_lock", "no_expiry", "wrong_expiry"):
            value = bucket()
            if kind == "public": value["bucketType"] = "allPublic"
            if kind == "unreadable": value["defaultServerSideEncryption"]["isClientAuthorizedToRead"] = False
            if kind == "governance": value["fileLockConfiguration"]["value"]["defaultRetention"]["mode"] = "governance"
            if kind == "no_lock": value["fileLockConfiguration"]["value"]["isFileLockEnabled"] = False
            if kind == "no_expiry": value["lifecycleRules"] = []
            if kind == "wrong_expiry": value["lifecycleRules"][0]["daysFromHidingToDeleting"] = 90
            with self.subTest(kind=kind), self.assertRaises(backup.BackupError):
                backup.validate_bucket(value, ENV)

    def test_upload_response_and_retention(self):
        original = uploaded()
        args = (ENV, original["fileName"], 512, "a" * 40, "b" * 64, int(time.time() * 1000))
        backup.validate_uploaded_file(original, *args)
        for field, value in (("contentLength", 1), ("contentSha1", "x"), ("fileInfo", {}),
                             ("fileName", "other"), ("fileRetention", {}), ("serverSideEncryption", {})):
            broken = copy.deepcopy(original)
            broken[field] = value
            with self.subTest(field=field), self.assertRaises(backup.BackupError):
                backup.validate_uploaded_file(broken, *args)

    def test_disabled_or_unapproved_has_no_network_or_db_access(self):
        for env in ({}, {"BACKUP_ENABLED": "true"},
                    {"BACKUP_ENABLED": "true", "BACKUP_PRODUCTION_TRANSFER_APPROVED": "true"}):
            with patch.object(backup, "B2") as client, self.assertRaises(backup.BackupError):
                backup.run(env)
            client.assert_not_called()

    def test_tls_mode_and_url_overrides_rejected(self):
        for extra in ({"BACKUP_DATABASE_SSL_MODE": "require"},
                      {"BACKUP_DATABASE_URL": "postgresql://u:p@host/db?sslmode=disable"},
                      {"BACKUP_DATABASE_SSL_CA_BASE64": "not-a-ca"}):
            env = {"BACKUP_DATABASE_URL": "postgresql://u:p@host/db", "BACKUP_DATABASE_SSL_MODE": "verify-full"}
            env.update(extra)
            with tempfile.TemporaryDirectory() as directory, self.assertRaises(backup.BackupError):
                backup.postgres_environment(env, directory)

    def test_child_environment_has_no_provider_keys(self):
        with patch.dict(backup.os.environ, {"STRIPE_SECRET_KEY": "synthetic", "BACKUP_B2_APPLICATION_KEY": "synthetic",
                "SYSTEMROOT": "synthetic-windows-system-root"}):
            result = backup.child_environment()
        self.assertNotIn("STRIPE_SECRET_KEY", result)
        self.assertNotIn("BACKUP_B2_APPLICATION_KEY", result)
        self.assertEqual(result["SYSTEMROOT"], "synthetic-windows-system-root")

    def test_database_preflight_rejects_writable_role(self):
        for status, output in ((0, b"f\n"), (1, b""), (0, b"unexpected")):
            with self.subTest(status=status, output=output), patch.object(backup.subprocess, "run") as run:
                run.return_value.returncode = status
                run.return_value.stdout = output
                with self.assertRaisesRegex(backup.BackupError, "READONLY_IDENTITY"):
                    backup.verify_readonly_connection({}, {})

    def test_database_preflight_accepts_only_verified_role(self):
        with patch.object(backup.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b"t\n"
            backup.verify_readonly_connection({}, {})
        self.assertIn(b"pg_stat_ssl", run.call_args.kwargs["input"])
        self.assertIn(b"neuromap_backup", run.call_args.kwargs["input"])

    def test_uploader_rejects_private_decryption_key_before_db(self):
        env = {"BACKUP_AGE_RECIPIENT": "age1" + "a" * 58, "BACKUP_AGE_IDENTITY": "synthetic"}
        with tempfile.TemporaryDirectory() as directory, patch.object(backup, "postgres_environment") as pg:
            with self.assertRaisesRegex(backup.BackupError, "RESTORE_KEY"):
                backup.encrypted_dump(env, directory)
        pg.assert_not_called()

    def test_logs_do_not_contain_provider_errors(self):
        with patch.object(backup, "run", side_effect=RuntimeError("sensitive-error-value")), \
                patch("sys.stdout", new_callable=io.StringIO) as stream:
            self.assertEqual(backup.main(), 1)
        self.assertNotIn("sensitive-error-value", stream.getvalue())

    def test_monitor_rejects_invalid_or_unprotected_objects(self):
        class Client:
            def call(self, _name, _args): return {"files": [uploaded()], "nextFileName": None}
        self.assertGreater(monitor.newest_backup(Client(), ENV), 0)
        for field, value in (("fileRetention", {}), ("fileName", "postgres/any.age"),
                             ("contentLength", 0), ("fileInfo", {}), ("uploadTimestamp", 10**20)):
            item = uploaded()
            item[field] = value
            with self.subTest(field=field), patch.object(Client, "call", return_value={"files": [item]}):
                self.assertEqual(monitor.newest_backup(Client(), ENV), 0)

    def test_monitor_pagination_loop_rejected(self):
        class Client:
            def call(self, _name, _args): return {"files": [], "nextFileName": "repeat"}
        with self.assertRaisesRegex(backup.BackupError, "PAGINATION_LOOP"):
            monitor.newest_backup(Client(), ENV)


if __name__ == "__main__":
    unittest.main()
