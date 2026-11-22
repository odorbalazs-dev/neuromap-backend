"""Offline verification only. Never connects to or overwrites a database."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile
from backup import BackupError, child_environment, emit, file_hashes, require


def decrypt_verified(source, identity, expected_sha256, output, age="age", pg_restore="pg_restore"):
    source, identity, output = Path(source), Path(identity), Path(output)
    require(re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is not None, "INVALID_EXPECTED_HASH")
    require(source.is_file() and identity.is_file(), "RESTORE_INPUT_MISSING")
    require(file_hashes(source)[2] == expected_sha256, "RESTORE_CIPHERTEXT_HASH_MISMATCH")
    require(not output.exists(), "RESTORE_OUTPUT_EXISTS")
    require(output.parent.is_dir(), "RESTORE_OUTPUT_DIRECTORY_MISSING")
    with tempfile.TemporaryDirectory(prefix="restore-check-", dir=output.parent) as directory:
        temporary = Path(directory) / "verified.dump"
        result = subprocess.run([age, "--decrypt", "--identity", str(identity),
                                 "--output", str(temporary), str(source)],
                                env=child_environment(), capture_output=True, timeout=900)
        require(result.returncode == 0, "RESTORE_AUTHENTICATION_FAILED")
        with temporary.open("rb") as stream:
            require(stream.read(5) == b"PGDMP", "RESTORE_NOT_POSTGRES_DUMP")
        result = subprocess.run([pg_restore, "--list", str(temporary)], env=child_environment(),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        require(result.returncode == 0, "RESTORE_INVALID_POSTGRES_ARCHIVE")
        # Exclusive creation avoids overwriting a file created after the initial check.
        with output.open("xb") as destination, temporary.open("rb") as stream:
            output.chmod(0o600)
            try:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    destination.write(chunk)
            except BaseException:
                destination.close()
                output.unlink(missing_ok=True)
                raise
    return {"authenticatedDecryption": True, "postgresArchiveVerified": True,
            "databaseModified": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("--identity", required=True)
    parser.add_argument("--sha256", required=True, help="Ciphertext digest from trusted upload evidence")
    parser.add_argument("--output", required=True, help="New file in a private directory")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        emit("restore_verified", **decrypt_verified(args.source, args.identity, args.sha256, args.output,
             os.environ.get("AGE_BIN", "age"), os.environ.get("PG_RESTORE_BIN", "pg_restore")))
    except Exception as error:
        emit("restore_failed", code=str(error) if isinstance(error, BackupError) else "RESTORE_INTERNAL_ERROR")
        raise SystemExit(1)
