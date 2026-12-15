"""Synthetic-only encrypted import tests; no GUI, real keys or network."""
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from backup import BackupError, MONITOR_CAPS, UPLOAD_CAPS
import import_runtime_bundle as importer
from provision_keys import RESTORE_CAPS
import owner_recovery
from test_rotate_runtime_keys import fixtures


def bundle_fixture():
    return {"bucketId": importer.SCOPE["BACKUP_B2_BUCKET_ID"],
        "bucketName": importer.SCOPE["BACKUP_B2_BUCKET"], "prefix": "postgres/",
        "endpoint": importer.SCOPE["BACKUP_B2_ENDPOINT"], "keys": [
            {"purpose": role, "applicationKeyId": "synthetic" + role,
                "applicationKey": "synthetic-only-secret-" + role, "capabilities": sorted(caps),
                "bucketIds": [importer.SCOPE["BACKUP_B2_BUCKET_ID"]], "namePrefix": "postgres/"}
            for role, caps in (("upload", UPLOAD_CAPS), ("monitor", MONITOR_CAPS), ("restore", RESTORE_CAPS))]}


class ImportTests(unittest.TestCase):
    def fake_client(self):
        expiry = int((datetime.now(timezone.utc) + timedelta(days=90)).timestamp() * 1000)
        return Mock(return_value=SimpleNamespace(auth={"applicationKeyExpirationTimestamp": expiry}))

    def test_only_upload_and_monitor_cross_runtime_boundary(self):
        client = self.fake_client()
        result = importer.bundle_payload(bundle_fixture(), fixtures()[1]["recipient"], client)
        self.assertEqual(set(result), {"recipient", "upload", "monitor"})
        self.assertEqual(client.call_count, 3)
        self.assertNotIn("synthetic-only-secret-restore", json.dumps(result))
        for role in ("upload", "monitor"):
            self.assertEqual(set(result[role]), {"keyId", "applicationKey", "expiresAt"})
        self.assertEqual([call.args[1] for call in client.call_args_list], [UPLOAD_CAPS, MONITOR_CAPS, RESTORE_CAPS])

    def test_wrong_bundle_scope_or_role_blocks_provider_access(self):
        for field, value in (("bucketId", "wrong"), ("prefix", ""), ("keys", [])):
            bundle = bundle_fixture()
            bundle[field] = value
            client = self.fake_client()
            with self.subTest(field=field), self.assertRaises(BackupError):
                importer.bundle_payload(bundle, "synthetic-recipient", client)
            client.assert_not_called()

    def test_broad_key_scope_duplicate_and_bad_expiry_are_rejected(self):
        for change in ("scope", "duplicate", "expiry"):
            bundle = bundle_fixture()
            client = self.fake_client()
            if change == "scope":
                bundle["keys"][0]["capabilities"].append("writeKeys")
            if change == "duplicate":
                bundle["keys"][1]["applicationKeyId"] = bundle["keys"][0]["applicationKeyId"]
            if change == "expiry":
                client.return_value.auth["applicationKeyExpirationTimestamp"] = int(
                    (datetime.now(timezone.utc) + timedelta(days=3)).timestamp() * 1000)
            with self.subTest(change=change), self.assertRaises(BackupError):
                importer.bundle_payload(bundle, "synthetic-recipient", client)

    def test_unverified_owner_and_changed_ciphertext_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            receipt = fixtures()[1]
            (path / "recovery-identity.age").write_bytes(b"synthetic-encrypted-identity")
            receipt["encryptedIdentitySha256"] = hashlib.sha256(b"synthetic-encrypted-identity").hexdigest()
            file = path / "owner-recovery-receipt.json"
            file.write_text(json.dumps(receipt))
            self.assertEqual(importer.verified_owner(path)[1], b"synthetic-encrypted-identity")
            receipt["ownerAttestedIndependentStorage"] = False
            file.write_text(json.dumps(receipt))
            with self.assertRaisesRegex(BackupError, "IMPORT_OWNER_RECOVERY_UNVERIFIED"):
                importer.verified_owner(path)
            receipt["ownerAttestedIndependentStorage"] = True
            file.write_text(json.dumps(receipt))
            (path / "recovery-identity.age").write_bytes(b"changed")
            with self.assertRaisesRegex(BackupError, "IMPORT_OWNER_IDENTITY_HASH_MISMATCH"):
                importer.verified_owner(path)

    def test_decryption_stays_in_memory_and_transfer_gets_only_allowed_payload(self):
        args = SimpleNamespace(owner_directory="synthetic", bundle="synthetic.age", tools="synthetic-tools",
            railway_cli="synthetic-cli")
        payload, receipt = fixtures()
        with patch.object(importer, "verified_owner", return_value=(receipt, b"encrypted-identity")), \
                patch.object(importer, "bounded_file", return_value=b"encrypted-bundle"), \
                patch.object(importer, "age_call", side_effect=[b"synthetic-private-identity", b'{}']) as crypto, \
                patch.object(importer, "public_recipient", return_value=receipt["recipient"]), \
                patch.object(importer, "bundle_payload", return_value=payload), \
                patch.object(importer, "RailwayCli", return_value="synthetic-cli"), \
                patch.object(importer, "transfer", return_value={"phase": "runtime_keys_rotated"}) as transfer, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            result = importer.import_bundle(args, "synthetic-owner-password")
            self.assertEqual(result["phase"], "runtime_keys_rotated")
            transfer.assert_called_once_with("synthetic-cli", payload, receipt)
            self.assertEqual(crypto.call_args_list[1].args[3], b"synthetic-private-identity")
            self.assertNotIn("synthetic-private-identity", str(crypto.call_args_list[1].args[2]))
            self.assertEqual(output.getvalue(), "")

    def test_owner_password_is_masked_and_cancelled_entry_has_no_value(self):
        tk = ModuleType("tkinter")
        root = Mock()
        tk.Tk, tk.TclError = Mock(return_value=root), RuntimeError
        tk.simpledialog = SimpleNamespace(askstring=Mock(return_value="synthetic-owner-password"))
        with patch.dict("sys.modules", {"tkinter": tk}), patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(importer.read_owner_password(), "synthetic-owner-password")
            self.assertEqual(tk.simpledialog.askstring.call_args.kwargs["show"], "*")
            self.assertEqual(output.getvalue(), "")
            tk.simpledialog.askstring.return_value = None
            with self.assertRaisesRegex(BackupError, "OWNER_KEY_ENTRY_CANCELLED"):
                importer.read_owner_password()
        self.assertEqual(root.destroy.call_count, 2)


@unittest.skipUnless(os.environ.get('TEST_AGE_BIN'), 'Set TEST_AGE_BIN for native encrypted import tests')
class NativeImportTests(unittest.TestCase):
    def test_real_encrypted_bundle_import_never_persists_plaintext(self):
        tools = os.environ['TEST_AGE_BIN']
        password = 'synthetic-only-recovery-password-20261215'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            receipt = {**fixtures()[1], **owner_recovery.create_encrypted_identity(
                tools, path / 'recovery-identity.age', password)}
            (path / 'owner-recovery-receipt.json').write_text(json.dumps(receipt))
            cipher = owner_recovery.age_call(tools, 'age', ['-e', '-r', receipt['recipient']],
                json.dumps(bundle_fixture()).encode())
            bundle_file = path / 'scoped-credentials.json.age'
            bundle_file.write_bytes(cipher)
            args = SimpleNamespace(owner_directory=path, bundle=bundle_file, tools=tools, railway_cli='synthetic-cli')
            original_payload = importer.bundle_payload
            client = ImportTests().fake_client()
            with patch.object(importer, 'bundle_payload', side_effect=lambda bundle, recipient:
                    original_payload(bundle, recipient, client)), \
                    patch.object(importer, 'RailwayCli', return_value='synthetic-cli'), \
                    patch.object(importer, 'transfer', return_value={'phase': 'runtime_keys_rotated'}) as transfer:
                self.assertEqual(importer.import_bundle(args, password)['phase'], 'runtime_keys_rotated')
                self.assertEqual(set(transfer.call_args.args[1]), {'recipient', 'upload', 'monitor'})
                self.assertNotIn('synthetic-only-secret-restore', json.dumps(transfer.call_args.args[1]))
                client.reset_mock()
                transfer.reset_mock()
                with self.assertRaisesRegex(BackupError, '^OWNER_CRYPTO_FAILED$'):
                    importer.import_bundle(args, 'wrong-' + password)
                client.assert_not_called()
                transfer.assert_not_called()
            self.assertEqual(sorted(file.name for file in path.iterdir()),
                ['owner-recovery-receipt.json', 'recovery-identity.age', 'scoped-credentials.json.age'])
            self.assertNotIn(b'synthetic-only-secret', bundle_file.read_bytes())


if __name__ == "__main__":
    unittest.main()
