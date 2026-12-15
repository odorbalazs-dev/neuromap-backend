"""Owner-operated import of encrypted scoped keys; no plaintext credential files."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys

from backup import B2, BackupError, MONITOR_CAPS, UPLOAD_CAPS, emit, require
from owner_recovery import age_call, public_recipient
from provision_keys import RESTORE_CAPS
from rotate_runtime_keys import RailwayCli, SCOPE, transfer


def bounded_file(path, limit):
    path = Path(path)
    require(path.is_file() and 0 < path.stat().st_size <= limit, "IMPORT_FILE_SIZE_OR_MISSING")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(0 < len(data) <= limit, "IMPORT_FILE_SIZE_OR_MISSING")
    return data


def verified_owner(directory):
    receipt = json.loads(bounded_file(Path(directory) / "owner-recovery-receipt.json", 8192))
    require(receipt.get("phase") == "owner_recovery_verified"
            and bool(re.fullmatch(r"age1[0-9a-z]{58}", receipt.get("recipient", "")))
            and all(receipt.get(name) is True for name in ("localEncryptionDecryptionPassed",
                "separateCopyHashMatched", "recoveredKeyEncryptionDecryptionPassed",
                "ownerAttestedIndependentStorage")), "IMPORT_OWNER_RECOVERY_UNVERIFIED")
    encrypted = bounded_file(Path(directory) / "recovery-identity.age", 65536)
    require(hashlib.sha256(encrypted).hexdigest() == receipt.get("encryptedIdentitySha256"),
            "IMPORT_OWNER_IDENTITY_HASH_MISMATCH")
    return receipt, encrypted


def read_owner_password():
    import tkinter as tk
    from tkinter import simpledialog
    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        password = simpledialog.askstring("NeuroMap - titkositott kulcscsomag megnyitasa",
            "A ma letrehozott HELYREALLITASI jelszo a jelszokezelodbol.\n"
            "Ez NEM a Backblaze Application Key es NEM a Backblaze belepesi jelszo.", show="*", parent=root)
        require(password is not None, "OWNER_KEY_ENTRY_CANCELLED")
        return password
    except tk.TclError:
        raise BackupError("OWNER_GUI_UNAVAILABLE") from None
    finally:
        if root is not None:
            root.destroy()


def bundle_payload(bundle, recipient, client_factory=B2):
    require(isinstance(bundle, dict) and all(bundle.get(name) == SCOPE[env] for name, env in (
        ("bucketId", "BACKUP_B2_BUCKET_ID"), ("bucketName", "BACKUP_B2_BUCKET"),
        ("prefix", "BACKUP_B2_PREFIX"), ("endpoint", "BACKUP_B2_ENDPOINT"))), "IMPORT_BUNDLE_SCOPE")
    keys = bundle.get("keys")
    require(isinstance(keys, list) and len(keys) == 3 and all(isinstance(key, dict) for key in keys),
            "IMPORT_BUNDLE_ROLES")
    require(sorted(key.get("purpose", "") for key in keys) == ["monitor", "restore", "upload"],
            "IMPORT_BUNDLE_ROLES")
    payload = {"recipient": recipient}
    identifiers = set()
    for role, capabilities in (("upload", UPLOAD_CAPS), ("monitor", MONITOR_CAPS), ("restore", RESTORE_CAPS)):
        key = next(key for key in keys if key["purpose"] == role)
        require(set(key.get("capabilities", [])) == capabilities
                and key.get("bucketIds") == [SCOPE["BACKUP_B2_BUCKET_ID"]]
                and key.get("namePrefix") == SCOPE["BACKUP_B2_PREFIX"], "IMPORT_KEY_SCOPE")
        key_id, secret = key.get("applicationKeyId", ""), key.get("applicationKey", "")
        require(isinstance(key_id, str) and bool(re.fullmatch(r"[A-Za-z0-9]{8,64}", key_id))
                and isinstance(secret, str) and bool(re.fullmatch(r"[A-Za-z0-9/+_=-]{20,256}", secret))
                and key_id not in identifiers, "IMPORT_KEY_FORMAT_OR_DUPLICATE")
        identifiers.add(key_id)
        client = client_factory({**SCOPE, "BACKUP_RETENTION_DAYS": "30",
            "BACKUP_B2_KEY_ID": key_id, "BACKUP_B2_APPLICATION_KEY": secret}, capabilities)
        expiry = datetime.fromtimestamp(client.auth["applicationKeyExpirationTimestamp"] / 1000, timezone.utc)
        require(14 < (expiry - datetime.now(timezone.utc)).total_seconds() / 86400 <= 100,
                "IMPORT_KEY_EXPIRY")
        if role != "restore":
            payload[role] = {"keyId": key_id, "applicationKey": secret, "expiresAt": expiry.isoformat()}
    return payload


def import_bundle(args, passphrase):
    receipt, encrypted_identity = verified_owner(args.owner_directory)
    bundle_file = Path(args.bundle).resolve()
    bounded_file(bundle_file, 65536)
    identity = age_call(args.tools, "age", ["-d", "-j", "batchpass"], encrypted_identity, passphrase)
    try:
        require(public_recipient(args.tools, identity) == receipt["recipient"], "IMPORT_OWNER_RECIPIENT_MISMATCH")
        raw = age_call(args.tools, "age", ["-d", "-i", "-", str(bundle_file)], identity)
        try:
            payload = bundle_payload(json.loads(raw), receipt["recipient"])
        finally:
            del raw
    finally:
        del identity
    try:
        return transfer(RailwayCli(args.railway_cli), payload, receipt)
    finally:
        del payload


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", required=True)
    parser.add_argument("--owner-directory", required=True)
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--railway-cli", required=True)
    args = parser.parse_args()
    try:
        verified_owner(args.owner_directory)
        passphrase = read_owner_password()
        try:
            result = import_bundle(args, passphrase)
        finally:
            del passphrase
        print(json.dumps(result))
    except (Exception, KeyboardInterrupt) as error:
        emit("encrypted_runtime_import_failed", code=str(error) if isinstance(error, BackupError) else "IMPORT_FAILED")
        sys.exit(1)
