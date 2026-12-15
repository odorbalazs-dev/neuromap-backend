"""Operator-run key provisioning. Master credential is prompted, never stored.

Creates three bucket/prefix-scoped keys; writes ONLY an age-encrypted credential
bundle. Does not revoke existing keys, upload database data or enable services.
"""
import argparse
import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import warnings
from datetime import datetime, timezone
from backup import UPLOAD_CAPS, MONITOR_CAPS, B2HTTPError, BackupError, b2_url, emit, request_json, require, validate_bucket
import base64

RESTORE_CAPS = {"listBuckets", "listFiles", "readFiles", "readFileRetentions"}


def validate_management_credentials(key_id, secret):
    key_id, secret = key_id.strip(), secret.strip()
    require(bool(re.fullmatch(r"[A-Za-z0-9]{8,64}", key_id)), "BACKBLAZE_KEY_ID_FORMAT_INVALID")
    require(bool(secret), "BACKBLAZE_APPLICATION_KEY_EMPTY")
    require(secret != key_id, "BACKBLAZE_KEY_ID_USED_AS_SECRET")
    require(20 <= len(secret) <= 256 and all(32 < ord(char) < 127 for char in secret)
            and not any(char in secret for char in '\"\''), "BACKBLAZE_APPLICATION_KEY_COPY_INVALID")
    return key_id, secret


def read_management_credentials_gui(preselected_key_id=None):
    try:
        import tkinter as tk
        from tkinter import messagebox, simpledialog
    except ImportError:
        raise BackupError("OWNER_GUI_UNAVAILABLE") from None
    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        key_id = preselected_key_id
        while key_id is None or not re.fullmatch(r"[A-Za-z0-9]{8,64}", key_id.strip()):
            key_id = simpledialog.askstring("NeuroMap - Backblaze (1/2)",
                "New master Key ID (not your account password):", parent=root)
            require(key_id is not None, "OWNER_KEY_ENTRY_CANCELLED")
            if not re.fullmatch(r"[A-Za-z0-9]{8,64}", key_id.strip()):
                messagebox.showerror("NeuroMap", "Please enter the Backblaze Key ID.", parent=root)
        while True:
            secret = simpledialog.askstring("NeuroMap - Backblaze (2/2)",
                "New master Application Key (secret, not your account password):",
                show="*", parent=root)
            require(secret is not None, "OWNER_KEY_ENTRY_CANCELLED")
            try:
                return validate_management_credentials(key_id, secret)
            except BackupError:
                messagebox.showerror("NeuroMap", "Invalid or empty Application Key. Please try again.", parent=root)
    except tk.TclError:
        raise BackupError("OWNER_GUI_UNAVAILABLE") from None
    finally:
        if root is not None:
            root.destroy()


def provisioning_request(stage, *args, **kwargs):
    require(stage in {"AUTHORIZE", "BUCKET_CHECK", "CREATE_UPLOAD", "CREATE_MONITOR", "CREATE_RESTORE"},
            "INVALID_PROVISIONING_STAGE")
    emit("key_setup_step", step=stage)
    try:
        return request_json(*args, **kwargs)
    except B2HTTPError as error:
        raise BackupError("B2_" + stage + "_HTTP_" + str(error.status)
                          + "_" + error.provider_code.upper()) from None


def read_management_credentials(preselected_key_id=None):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        if preselected_key_id is None:
            key_id = getpass.getpass("Backblaze master/management key ID (hidden): ").strip()
        else:
            key_id = preselected_key_id.strip()
        require(bool(re.fullmatch(r"[A-Za-z0-9]{8,64}", key_id)), "BACKBLAZE_KEY_ID_FORMAT_INVALID")
        if preselected_key_id is not None:
            print("Management Key ID (public identifier): " + key_id)
            print("Only enter its Backblaze Application Key secret, not the recovery-file password.")
        secret = getpass.getpass("Backblaze master/management application key (hidden): ").strip()
    return validate_management_credentials(key_id, secret)


def encrypt_bundle(bundle, output, recipient, age):
    encrypted = subprocess.run([age, "--encrypt", "--recipient", recipient],
                               input=json.dumps(bundle).encode(), capture_output=True, timeout=30)
    require(encrypted.returncode == 0, "KEY_BUNDLE_ENCRYPTION_FAILED")
    temporary = output.with_suffix(output.suffix + ".partial")
    with temporary.open("xb") as stream:
        temporary.chmod(0o600)
        stream.write(encrypted.stdout)
    os.replace(temporary, output)


def provision(args):
    require(sys.stdin.isatty(), "INTERACTIVE_TERMINAL_REQUIRED")
    output = Path(args.output).resolve()
    require(output.parent.is_dir() and not output.exists(), "NEW_PRIVATE_OUTPUT_PATH_REQUIRED")
    require(args.prefix == "postgres/", "EXPECTED_POSTGRES_PREFIX")
    # Prove that the recipient is usable before creating any credentials.
    dry_run = subprocess.run([args.age, "--encrypt", "--recipient", args.recipient],
                             input=b"synthetic key bundle preflight", capture_output=True, timeout=30)
    require(dry_run.returncode == 0, "INVALID_ENCRYPTION_RECIPIENT")
    print("Creates only three 90-day keys for bucket " + args.bucket + ", prefix postgres/.")
    print("The master key is used only with Backblaze and is NOT stored in the bundle or Railway.")
    reader = read_management_credentials_gui if getattr(args, "gui", False) else read_management_credentials
    key_id, secret = reader(getattr(args, "management_key_id", None))
    try:
        auth = provisioning_request("AUTHORIZE", "https://api.backblazeb2.com/b2api/v4/b2_authorize_account",
                            {"Authorization": "Basic " + base64.b64encode((key_id + ":" + secret).encode()).decode()},
                            method="GET")
    finally:
        del secret, key_id
    storage = auth["apiInfo"]["storageApi"]
    require("writeKeys" in storage["allowed"]["capabilities"], "KEY_CREATION_PERMISSION_REQUIRED")
    require(storage.get("s3ApiUrl") == args.endpoint, "UNEXPECTED_BACKBLAZE_REGION")
    b2_url(storage["apiUrl"])
    headers = {"Authorization": auth["authorizationToken"], "Content-Type": "application/json"}
    buckets = provisioning_request("BUCKET_CHECK", storage["apiUrl"] + "/b2api/v4/b2_list_buckets", headers,
        {"accountId": auth["accountId"], "bucketId": args.bucket_id}).get("buckets", [])
    require(len(buckets) == 1 and buckets[0]["bucketName"] == args.bucket
            and buckets[0]["bucketType"] == "allPrivate", "UNEXPECTED_BUCKET")
    validate_bucket(buckets[0], {"BACKUP_B2_BUCKET_ID": args.bucket_id,
        "BACKUP_B2_PREFIX": args.prefix, "BACKUP_RETENTION_DAYS": "30"})
    bundle = {"createdAt": datetime.now(timezone.utc).isoformat(), "bucketId": args.bucket_id,
              "bucketName": args.bucket, "prefix": args.prefix, "endpoint": args.endpoint, "keys": []}
    for purpose, capabilities in (("upload", UPLOAD_CAPS), ("monitor", MONITOR_CAPS), ("restore", RESTORE_CAPS)):
        created = provisioning_request("CREATE_" + purpose.upper(), storage["apiUrl"] + "/b2api/v4/b2_create_key", headers, {
            "accountId": auth["accountId"], "capabilities": sorted(capabilities),
            "keyName": "neuromap-backup-" + purpose + "-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"),
            "validDurationInSeconds": 90 * 86400, "bucketIds": [args.bucket_id], "namePrefix": args.prefix,
        })
        bundle["keys"].append({"purpose": purpose, **created})
        # Persist each new credential encrypted even if later creation/validation fails.
        encrypt_bundle(bundle, output, args.recipient, args.age)
        require(set(created.get("capabilities", [])) == capabilities
                and created.get("bucketIds") == [args.bucket_id]
                and created.get("namePrefix") == args.prefix, "CREATED_KEY_SCOPE_MISMATCH")
        emit("scoped_key_created", purpose=purpose, capabilities=sorted(capabilities))
    emit("encrypted_key_bundle_saved", runtimeEnabled=False, oldKeyRevoked=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--bucket-id", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--prefix", default="postgres/")
    parser.add_argument("--recipient", required=True, help="Owner-controlled age public recipient")
    parser.add_argument("--output", required=True, help="New .age file in a private, untracked directory")
    parser.add_argument("--age", default="age")
    parser.add_argument("--management-key-id", help="Optional public key ID; never put the application key secret in arguments")
    parser.add_argument("--gui", action="store_true", help="Use owner-operated dialogs instead of terminal credential input")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        provision(args)
    except Exception as error:
        emit("key_setup_failed", code=str(error) if isinstance(error, BackupError) else "KEY_SETUP_INTERNAL_ERROR")
        sys.exit(1)
