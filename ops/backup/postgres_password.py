"""Use official libpq to generate a SCRAM verifier offline, without SQL passwords."""
import argparse
import ctypes
import ctypes.util
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import sys

from backup import BackupError, emit, require


def scram_verifier(password, pg_bin):
    require(isinstance(password, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{32,128}", password)),
            "DATABASE_PASSWORD_FORMAT")
    directory = Path(pg_bin).resolve()
    context = os.add_dll_directory(str(directory)) if os.name == "nt" else nullcontext()
    with context:
        library = str(directory / "libpq.dll") if os.name == "nt" else ctypes.util.find_library("pq")
        require(bool(library), "OFFICIAL_LIBPQ_REQUIRED")
        pq = ctypes.CDLL(library)
        pq.PQconnectdb.argtypes, pq.PQconnectdb.restype = [ctypes.c_char_p], ctypes.c_void_p
        pq.PQfinish.argtypes, pq.PQfinish.restype = [ctypes.c_void_p], None
        pq.PQfreemem.argtypes, pq.PQfreemem.restype = [ctypes.c_void_p], None
        pq.PQencryptPasswordConn.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
        pq.PQencryptPasswordConn.restype = ctypes.c_void_p
        # An invalid option creates only an error-bearing PGconn: no network or authentication.
        connection = pq.PQconnectdb(b"invalid_neuromap_offline_option=1")
        require(bool(connection), "LIBPQ_OFFLINE_CONTEXT_FAILED")
        encrypted = None
        try:
            encrypted = pq.PQencryptPasswordConn(connection, password.encode("ascii"),
                b"neuromap_backup", b"scram-sha-256")
            require(bool(encrypted), "LIBPQ_PASSWORD_ENCRYPTION_FAILED")
            verifier = ctypes.string_at(encrypted).decode("ascii")
            require(len(verifier) <= 512 and bool(re.fullmatch(
                r"SCRAM-SHA-256\$[1-9][0-9]{3,7}:[A-Za-z0-9+/]+=*\$[A-Za-z0-9+/]+=*:[A-Za-z0-9+/]+=*", verifier)),
                "LIBPQ_SCRAM_FORMAT")
            return verifier
        finally:
            if encrypted:
                pq.PQfreemem(encrypted)
            pq.PQfinish(connection)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(1025)
        require(len(raw) <= 1024, "DATABASE_PASSWORD_INPUT_SIZE")
        payload = json.loads(raw)
        require(isinstance(payload, dict) and set(payload) == {"password"}, "DATABASE_PASSWORD_INPUT_ALLOWLIST")
        # This stdout is a private pipe to the operator, never a log or terminal.
        print(json.dumps({"verifier": scram_verifier(payload["password"], args.pg_bin)}))
    except Exception as error:
        emit("database_password_verifier_failed", code=str(error) if isinstance(error, BackupError) else "LIBPQ_VERIFIER_FAILED")
        sys.exit(1)
