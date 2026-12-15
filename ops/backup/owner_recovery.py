"""Owner-operated encrypted recovery-key setup; no cloud access or plaintext files."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from backup import BackupError, emit, require

PROBE = b"NeuroMap synthetic recovery verification. No customer data.\n"


def crypto_environment(tools, passphrase=None):
    keep = ("SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "USERPROFILE", "HOME")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    env["PATH"] = str(Path(tools).resolve()) + os.pathsep + str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32")
    if passphrase is not None:
        require(24 <= len(passphrase) <= 256 and not any(c in passphrase for c in "\r\n\0"),
                "OWNER_PASSPHRASE_FORMAT")
        env["AGE_PASSPHRASE"] = passphrase
        env["AGE_PASSPHRASE_WORK_FACTOR"] = "18"
        env["AGE_PASSPHRASE_MAX_WORK_FACTOR"] = "22"
    return env


def age_call(tools, name, args, data=None, passphrase=None):
    suffix = ".exe" if os.name == "nt" else ""
    binary = Path(tools).resolve() / (name + suffix)
    require(binary.is_file(), "OFFICIAL_AGE_TOOL_MISSING")
    try:
        result = subprocess.run([str(binary), *args], input=data, capture_output=True,
            env=crypto_environment(tools, passphrase), timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        raise BackupError("OWNER_CRYPTO_PROCESS_FAILED") from None
    require(result.returncode == 0 and 0 < len(result.stdout) <= 65536, "OWNER_CRYPTO_FAILED")
    return result.stdout


def public_recipient(tools, identity):
    recipient = age_call(tools, "age-keygen", ["-y"], identity).decode("ascii").strip()
    require(bool(re.fullmatch(r"age1[0-9a-z]{58}", recipient)), "OWNER_RECIPIENT_INVALID")
    return recipient


def create_encrypted_identity(tools, output, passphrase):
    output = Path(output)
    require(output.parent.is_dir() and not output.exists(), "NEW_PRIVATE_OUTPUT_PATH_REQUIRED")
    identity = age_call(tools, "age-keygen", [])
    try:
        recipient = public_recipient(tools, identity)
        encrypted = age_call(tools, "age", ["-e", "-j", "batchpass"], identity, passphrase)
        restored = age_call(tools, "age", ["-d", "-j", "batchpass"], encrypted, passphrase)
        require(restored == identity, "OWNER_IDENTITY_ROUNDTRIP_FAILED")
        require(encrypted.startswith(b"age-encryption.org/v1\n") and identity not in encrypted,
                "OWNER_ENCRYPTED_FORMAT_INVALID")
        with output.open("xb") as stream:
            stream.write(encrypted)
        return {"recipient": recipient, "encryptedIdentitySha256": hashlib.sha256(encrypted).hexdigest(),
                "localEncryptionDecryptionPassed": True}
    finally:
        del identity


def validate_recovery_copy(original, downloaded, receipt):
    original, downloaded = Path(original), Path(downloaded)
    require(original.resolve() != downloaded.resolve(), "RECOVERY_COPY_MUST_BE_SEPARATE")
    for file in (original, downloaded):
        require(file.is_file() and 0 < file.stat().st_size <= 65536, "OWNER_ENCRYPTED_FILE_REQUIRED")
        require(hashlib.sha256(file.read_bytes()).hexdigest() == receipt["encryptedIdentitySha256"],
                "RECOVERY_COPY_HASH_MISMATCH")
    return downloaded


def verify_recovered_copy(tools, original, downloaded, passphrase, receipt):
    downloaded = validate_recovery_copy(original, downloaded, receipt)
    identity = age_call(tools, "age", ["-d", "-j", "batchpass"], downloaded.read_bytes(), passphrase)
    try:
        require(public_recipient(tools, identity) == receipt["recipient"], "OWNER_RECIPIENT_MISMATCH")
        encrypted = age_call(tools, "age", ["-e", "-r", receipt["recipient"]], PROBE)
        # Native identities cross only the local child-process stdin boundary.
        import tempfile
        with tempfile.TemporaryDirectory(prefix="neuromap-owner-probe-") as directory:
            probe = Path(directory) / "synthetic.age"
            probe.write_bytes(encrypted)
            plain = age_call(tools, "age", ["-d", "-i", "-", str(probe)], identity)
        require(plain == PROBE, "OWNER_RECOVERY_PROBE_FAILED")
    finally:
        del identity
    return {"separateCopyHashMatched": True, "recoveredKeyEncryptionDecryptionPassed": True}


def owner_setup(args):
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog
    directory = Path(args.directory).resolve()
    require(directory.is_dir(), "OWNER_DIRECTORY_REQUIRED")
    original = directory / "recovery-identity.age"
    receipt_file = directory / "owner-recovery-receipt.json"
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        if original.exists():
            require(receipt_file.is_file(), "EXISTING_OWNER_KEY_REQUIRES_REVIEW")
            receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        else:
            while True:
                first = simpledialog.askstring("NeuroMap - uj helyreallitasi jelszo",
                    "Generalj a jelszokezeloddel egy UJ, legalabb 24 karakteres jelszot.\n"
                    "Mentsd el, majd ide illeszd be. Ez NEM a Backblaze-jelszo.", show="*", parent=root)
                require(first is not None, "OWNER_KEY_ENTRY_CANCELLED")
                second = simpledialog.askstring("NeuroMap - jelszo megerositese",
                    "Ismeteld meg az uj helyreallitasi jelszot:", show="*", parent=root)
                require(second is not None, "OWNER_KEY_ENTRY_CANCELLED")
                if first == second and 24 <= len(first) <= 256 and not any(c in first for c in "\r\n\0"):
                    break
                messagebox.showerror("NeuroMap", "A ket jelszo nem egyezik, vagy tul rovid.", parent=root)
            receipt = {"at": datetime.now(timezone.utc).isoformat(), "phase": "encrypted_identity_created",
                **create_encrypted_identity(args.tools, original, first),
                "cloudProvenanceIndependentlyVerified": False, "productionRestoreVerified": False}
            del first, second
            receipt_file.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
            emit("owner_encrypted_identity_created", recipient=receipt["recipient"], oldFilesUnchanged=True)
        selected = getattr(args, "downloaded", None)
        if not selected:
            messagebox.showinfo("NeuroMap - kulon biztonsagi peldany",
                "A jelszot mentsd a jelszokezelodbe. Ezt a TITKOSITOTT fajlt pedig kulon tarhelyre:\n\n"
                + str(original) + "\n\nToltsd le a kulon elmentett peldanyt egy masik mappaba.\n"
                "A kovetkezo ablakban ezt a letoltott masolatot kell kivalasztani.", parent=root)
            selected = filedialog.askopenfilename(title="Valaszd a kulon elmentett es letoltott .age MASOLATOT",
                initialdir=str(Path.home() / "Downloads"), filetypes=[("Encrypted age files", "*.age")], parent=root)
        require(bool(selected), "OWNER_RECOVERY_COPY_NOT_SELECTED")
        selected = validate_recovery_copy(original, selected, receipt)
        recovered = simpledialog.askstring("NeuroMap - visszanyitasi proba",
            "A jelszokezelobol visszanyert UJ helyreallitasi jelszo:", show="*", parent=root)
        require(recovered is not None, "OWNER_KEY_ENTRY_CANCELLED")
        try:
            proof = verify_recovered_copy(args.tools, original, selected, recovered, receipt)
        finally:
            del recovered
        require(messagebox.askyesno("NeuroMap - fuggetlen eleres",
            "A kulon tarolt titkositott fajlt ES a kulon orzott jelszot masik eszkozrol is elered?",
            parent=root), "INDEPENDENT_OWNER_RECOVERY_NOT_CONFIRMED")
        receipt.update(at=datetime.now(timezone.utc).isoformat(), phase="owner_recovery_verified",
            ownerAttestedIndependentStorage=True, **proof)
        receipt_file.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        emit("owner_recovery_verified", recipient=receipt["recipient"], oldFilesUnchanged=True,
            productionConfigurationChanged=False)
    finally:
        root.destroy()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", required=True)
    parser.add_argument("--directory", required=True)
    parser.add_argument("--downloaded", help="Preselected separately downloaded encrypted copy; still hash-checked")
    args = parser.parse_args()
    try:
        owner_setup(args)
    except (Exception, KeyboardInterrupt) as error:
        emit("owner_recovery_setup_failed", code=str(error) if isinstance(error, BackupError) else "OWNER_SETUP_FAILED")
        sys.exit(1)
