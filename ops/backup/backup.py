"""Isolated, fail-closed PostgreSQL -> age -> Backblaze B2 backup job."""
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlsplit

DAY = 86400
UPLOAD_CAPS = {
    "writeFiles", "listBuckets", "readBucketRetentions",
    "readBucketEncryption", "readFileRetentions",
}
MONITOR_CAPS = {"listBuckets", "listFiles", "readFileRetentions"}
B2_READ_METHODS = {
    "b2_authorize_account": "GET",
    "b2_list_buckets": "POST",
    "b2_list_file_names": "POST",
    "b2_get_upload_url": "POST",
}
B2_TRANSIENT_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


class BackupError(Exception):
    """Only static, non-sensitive error codes are logged."""


class B2HTTPError(BackupError):
    """Keep the public status message stable; retain only allowlisted error codes."""
    SAFE_CODES = frozenset({"unauthorized", "unsupported", "bad_auth_token",
        "expired_auth_token", "transaction_cap_exceeded", "bad_request",
        "bad_bucket_id", "too_many_requests", "service_unavailable"})

    def __init__(self, status, provider_code=None):
        self.status = status
        self.provider_code = provider_code if isinstance(provider_code, str) and provider_code in self.SAFE_CODES else "unspecified"
        super().__init__("B2_HTTP_" + str(status))


def require(condition, code):
    if not condition:
        raise BackupError(code)


def required(env, name):
    value = env.get(name, "").strip()
    require(bool(value), "MISSING_" + name)
    return value


def bounded_int(env, name, default, low, high):
    try:
        result = int(env.get(name, default))
    except (TypeError, ValueError):
        raise BackupError("INVALID_" + name) from None
    require(low <= result <= high, "INVALID_" + name)
    return result


def b2_url(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    require(parsed.scheme == "https" and parsed.port in (None, 443)
            and not parsed.username and not parsed.password and not parsed.fragment
            and (host.endswith(".backblazeb2.com")
                 or (host.startswith("pod-") and host.endswith(".backblaze.com"))),
            "UNTRUSTED_B2_ENDPOINT")
    return parsed


def request_json(url, headers, body=None, method="POST"):
    target = b2_url(url)
    connection = http.client.HTTPSConnection(
        target.hostname, timeout=60, context=ssl.create_default_context())
    payload = json.dumps(body).encode() if isinstance(body, dict) else body
    try:
        # No redirects: never forward credentials to a response-selected host.
        connection.request(method, target.path + ("?" + target.query if target.query else ""),
                           payload, headers)
        response = connection.getresponse()
        if response.status != 200:
            provider_code = None
            try:
                error_raw = response.read(8193)
                if len(error_raw) <= 8192:
                    error_data = json.loads(error_raw)
                    if isinstance(error_data, dict):
                        provider_code = error_data.get("code")
            except (ValueError, OSError, http.client.HTTPException):
                pass
            # Never retain the provider's free-text message or the request data.
            raise B2HTTPError(response.status, provider_code)
        raw = response.read(2 * 1024 * 1024 + 1)
        require(len(raw) <= 2 * 1024 * 1024, "B2_RESPONSE_TOO_LARGE")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise BackupError("B2_INVALID_JSON") from None
        require(isinstance(result, dict), "B2_INVALID_RESPONSE")
        return result
    finally:
        connection.close()


def read_json_with_retry(url, headers, body=None, method="POST"):
    target = b2_url(url)
    operation = target.path.rsplit("/", 1)[-1]
    require(target.path == "/b2api/v4/" + operation and not target.query
            and B2_READ_METHODS.get(operation) == method
            and (body is None or isinstance(body, dict)), "B2_UNSAFE_RETRY_OPERATION")
    for attempt in range(3):
        try:
            return request_json(url, headers, body, method)
        except B2HTTPError as error:
            if error.status not in B2_TRANSIENT_STATUSES or attempt == 2:
                raise
            code = str(error)
        except (TimeoutError, ConnectionError, http.client.IncompleteRead) as error:
            if attempt == 2:
                raise BackupError("B2_NETWORK_FAILED") from None
            code = "B2_NETWORK_FAILED"
        delay = 2 ** attempt
        emit("backup_b2_retry", operation=operation, attempt=attempt + 1,
             code=code, delaySeconds=delay)
        time.sleep(delay)


def validate_authorization(auth, env, capabilities):
    storage = auth.get("apiInfo", {}).get("storageApi", {})
    allowed = storage.get("allowed", {})
    buckets = allowed.get("buckets")
    require(isinstance(buckets, list) and len(buckets) == 1
            and buckets[0].get("id") == required(env, "BACKUP_B2_BUCKET_ID")
            and buckets[0].get("name") == required(env, "BACKUP_B2_BUCKET"),
            "B2_WRONG_BUCKET_SCOPE")
    prefix = required(env, "BACKUP_B2_PREFIX")
    require(prefix == "postgres/" and allowed.get("namePrefix") == prefix,
            "B2_WRONG_PREFIX_SCOPE")
    require(set(allowed.get("capabilities", [])) == capabilities,
            "B2_UNSAFE_CAPABILITIES")
    expected_region = required(env, "BACKUP_B2_ENDPOINT").rstrip("/")
    require(re.fullmatch(r"https://s3\.eu-central-\d{3}\.backblazeb2\.com", expected_region)
            and storage.get("s3ApiUrl", "").rstrip("/") == expected_region,
            "B2_WRONG_REGION")
    expiry = auth.get("applicationKeyExpirationTimestamp")
    require(isinstance(expiry, int) and time.time() * 1000 < expiry
            <= (time.time() + 100 * DAY) * 1000, "B2_INVALID_KEY_EXPIRY")
    b2_url(storage.get("apiUrl", ""))
    return storage


class B2:
    def __init__(self, env, capabilities=UPLOAD_CAPS):
        self.env = env
        pair = (required(env, "BACKUP_B2_KEY_ID") + ":"
                + required(env, "BACKUP_B2_APPLICATION_KEY")).encode()
        self.auth = read_json_with_retry(
            "https://api.backblazeb2.com/b2api/v4/b2_authorize_account",
            {"Authorization": "Basic " + base64.b64encode(pair).decode()}, method="GET")
        self.storage = validate_authorization(self.auth, env, capabilities)

    def call(self, operation, body):
        request = read_json_with_retry if operation in B2_READ_METHODS else request_json
        return request(self.storage["apiUrl"] + "/b2api/v4/" + operation,
                       {"Authorization": self.auth["authorizationToken"],
                        "Content-Type": "application/json"}, body)

    def check_bucket(self):
        result = self.call("b2_list_buckets", {
            "accountId": self.auth["accountId"],
            "bucketId": self.env["BACKUP_B2_BUCKET_ID"],
        })
        buckets = result.get("buckets", [])
        require(len(buckets) == 1, "B2_BUCKET_MISSING")
        validate_bucket(buckets[0], self.env)

    def upload(self, filename, object_name):
        size, sha1, sha256 = file_hashes(filename)
        upload = self.call("b2_get_upload_url", {"bucketId": self.env["BACKUP_B2_BUCKET_ID"]})
        headers = {
            "Authorization": upload["authorizationToken"],
            "X-Bz-File-Name": quote(object_name, safe="/"),
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
            "X-Bz-Content-Sha1": sha1,
            "X-Bz-Info-ciphertext-sha256": sha256,
            "X-Bz-Server-Side-Encryption": "AES256",
        }
        started = int(time.time() * 1000)
        # Upload once. An ambiguous response must not cause unbounded duplicate versions.
        with open(filename, "rb") as stream:
            result = request_json(upload["uploadUrl"], headers, stream)
        validate_uploaded_file(result, self.env, object_name, size, sha1, sha256, started)
        return {"fileId": result["fileId"], "ciphertextBytes": size,
                "ciphertextSha256": sha256, "retentionVerified": True}


def retention_days(env):
    return bounded_int(env, "BACKUP_RETENTION_DAYS", 30, 1, 90)


def validate_bucket(bucket, env):
    require(bucket.get("bucketId") == env["BACKUP_B2_BUCKET_ID"]
            and bucket.get("bucketType") == "allPrivate", "B2_BUCKET_NOT_PRIVATE")
    encryption = bucket.get("defaultServerSideEncryption", {})
    require(encryption.get("isClientAuthorizedToRead") is True
            and encryption.get("value") == {"mode": "SSE-B2", "algorithm": "AES256"},
            "B2_SSE_NOT_VERIFIED")
    lock = bucket.get("fileLockConfiguration", {})
    value = lock.get("value") or {}
    require(lock.get("isClientAuthorizedToRead") is True
            and value.get("isFileLockEnabled") is True
            and value.get("defaultRetention") == {
                "mode": "compliance", "period": {"duration": retention_days(env), "unit": "days"}},
            "B2_RETENTION_NOT_VERIFIED")
    rules = bucket.get("lifecycleRules", [])
    require(len(rules) == 1 and rules[0].get("fileNamePrefix") == env["BACKUP_B2_PREFIX"]
            and rules[0].get("daysFromUploadingToHiding") == retention_days(env)
            and rules[0].get("daysFromHidingToDeleting") == 1,
            "B2_LIFECYCLE_NOT_VERIFIED")


def validate_uploaded_file(result, env, name, size, sha1, sha256, started):
    require(result.get("action") == "upload"
            and result.get("bucketId") == env["BACKUP_B2_BUCKET_ID"]
            and result.get("fileName") == name
            and result.get("contentLength") == size
            and result.get("contentSha1") == sha1
            and result.get("fileInfo", {}).get("ciphertext-sha256") == sha256
            and isinstance(result.get("fileId"), str) and bool(result["fileId"]),
            "B2_UPLOAD_NOT_VERIFIED")
    value = result.get("fileRetention", {}).get("value") or {}
    until = value.get("retainUntilTimestamp", 0)
    require(result.get("fileRetention", {}).get("isClientAuthorizedToRead") is True
            and value.get("mode") == "compliance" and isinstance(until, int)
            and started + retention_days(env) * DAY * 1000 - 60000 <= until
            <= int(time.time() * 1000) + retention_days(env) * DAY * 1000 + 60000,
            "B2_UPLOADED_RETENTION_NOT_VERIFIED")
    require(result.get("serverSideEncryption") == {"mode": "SSE-B2", "algorithm": "AES256"},
            "B2_UPLOADED_SSE_NOT_VERIFIED")


def file_hashes(filename):
    sha1, sha256, size = hashlib.sha1(), hashlib.sha256(), 0
    with open(filename, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            sha1.update(chunk)
            sha256.update(chunk)
    return size, sha1.hexdigest(), sha256.hexdigest()


def child_environment():
    # Do not hand B2, Stripe, Resend or other application credentials to subprocesses.
    return {key: value for key, value in os.environ.items()
            if key in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "LANG")}


def postgres_environment(env, directory):
    connection = urlsplit(required(env, "BACKUP_DATABASE_URL"))
    require(connection.scheme in ("postgres", "postgresql")
            and connection.hostname and connection.username and connection.password
            and not connection.query and not connection.fragment
            and connection.path not in ("", "/"), "INVALID_BACKUP_DATABASE_URL")
    require(env.get("BACKUP_DATABASE_SSL_MODE") == "verify-full", "DB_TLS_REQUIRED")
    try:
        ca = base64.b64decode(required(env, "BACKUP_DATABASE_SSL_CA_BASE64"), validate=True)
        ssl.create_default_context(cadata=ca.decode("ascii"))
    except (ValueError, UnicodeError, ssl.SSLError):
        raise BackupError("INVALID_DB_CA") from None
    ca_path = Path(directory) / "database-ca.pem"
    ca_path.write_bytes(ca)
    ca_path.chmod(0o600)
    result = child_environment()
    result.update({
        "PGHOST": connection.hostname, "PGPORT": str(connection.port or 5432),
        "PGDATABASE": unquote(connection.path[1:]), "PGUSER": unquote(connection.username),
        "PGPASSWORD": unquote(connection.password), "PGSSLMODE": "verify-full",
        "PGSSLROOTCERT": str(ca_path), "PGCONNECT_TIMEOUT": "15",
        "PGAPPNAME": "neuromap-encrypted-backup",
        "PGOPTIONS": "-c default_transaction_read_only=on -c statement_timeout=600000",
    })
    return result


def stop_processes(processes):
    for process in processes:
        if process.poll() is None:
            process.terminate()
    for process in processes:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def verify_readonly_connection(env, postgres_env):
    dump_bin = Path(env.get("PG_DUMP_BIN", "pg_dump"))
    psql = env.get("PSQL_BIN", str(dump_bin.with_name("psql.exe" if dump_bin.suffix == ".exe" else "psql")))
    query = """
    SELECT current_user = 'neuromap_backup'
      AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb
      AND NOT rolreplication AND NOT rolbypassrls
      AND pg_has_role(current_user, 'pg_read_all_data', 'MEMBER')
      AND NOT pg_has_role(current_user, 'pg_write_all_data', 'MEMBER')
      AND NOT has_database_privilege(current_user, current_database(), 'CREATE')
      AND current_setting('transaction_read_only') = 'on'
      AND EXISTS (SELECT 1 FROM pg_stat_ssl WHERE pid=pg_backend_pid() AND ssl)
      AND NOT EXISTS (
        SELECT 1 FROM pg_namespace WHERE nspname NOT LIKE 'pg_%'
        AND nspname <> 'information_schema' AND has_schema_privilege(oid, 'CREATE'))
      AND NOT EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        AND c.relkind IN ('r','p','v','m','f')
        AND has_table_privilege(c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER'))
    FROM pg_roles WHERE rolname=current_user;
    """
    result = subprocess.run([psql, "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1", "--no-password"],
                            input=query.encode(), env=postgres_env, capture_output=True, timeout=30)
    require(result.returncode == 0 and result.stdout.strip() == b"t", "DB_READONLY_IDENTITY_NOT_VERIFIED")


def encrypted_dump(env, directory):
    recipient = required(env, "BACKUP_AGE_RECIPIENT")
    require(bool(re.fullmatch(r"age1[0-9a-z]{58}", recipient)), "INVALID_AGE_RECIPIENT")
    require(not env.get("BACKUP_AGE_IDENTITY"), "UPLOADER_MUST_NOT_HAVE_RESTORE_KEY")
    maximum = bounded_int(env, "BACKUP_MAX_BYTES", 256 * 1024 * 1024, 1024, 1024**3)
    timeout = bounded_int(env, "BACKUP_DUMP_TIMEOUT_SECONDS", 600, 10, 900)
    target = Path(directory) / "database.dump.age"
    processes = []
    try:
        postgres_env = postgres_environment(env, directory)
        verify_readonly_connection(env, postgres_env)
        dump = subprocess.Popen(
            [env.get("PG_DUMP_BIN", "pg_dump"), "--format=custom", "--no-owner", "--no-acl",
             "--compress=6", "--lock-wait-timeout=30000", "--no-password"],
            env=postgres_env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        processes.append(dump)
        encrypt = subprocess.Popen(
            [env.get("AGE_BIN", "age"), "--encrypt", "--recipient", recipient, "--output", str(target)],
            stdin=dump.stdout, env=child_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        processes.append(encrypt)
        dump.stdout.close()
        deadline = time.monotonic() + timeout
        while any(process.poll() is None for process in processes):
            require(time.monotonic() < deadline, "DUMP_TIMEOUT")
            require(not target.exists() or target.stat().st_size <= maximum, "BACKUP_SIZE_LIMIT")
            time.sleep(0.1)
        require(all(process.returncode == 0 for process in processes), "DUMP_OR_ENCRYPTION_FAILED")
        require(target.exists() and 100 < target.stat().st_size <= maximum, "INVALID_ENCRYPTED_DUMP")
        with target.open("rb") as stream:
            require(stream.read(22).startswith(b"age-encryption.org/v1\n"), "INVALID_AGE_FORMAT")
        return target
    finally:
        stop_processes(processes)


def emit(event, **fields):
    print(json.dumps({"event": event, "at": datetime.now(timezone.utc).isoformat(), **fields}), flush=True)


def run(env):
    require(env.get("BACKUP_ENABLED") == "true", "BACKUP_NOT_ENABLED")
    require(env.get("BACKUP_PRODUCTION_TRANSFER_APPROVED") == "true", "TRANSFER_NOT_APPROVED")
    require(env.get("BACKUP_KEY_ESCROW_VERIFIED") == "true", "KEY_ESCROW_NOT_VERIFIED")
    require(env.get("BACKUP_OLD_UPLOADER_REVOKED") == "true", "OLD_UPLOADER_REVOCATION_NOT_VERIFIED")
    emit("backup_stage", stage="authorize")
    client = B2(env)
    emit("backup_stage", stage="bucket_policy")
    client.check_bucket()
    if client.auth["applicationKeyExpirationTimestamp"] < (time.time() + 14 * DAY) * 1000:
        emit("backup_key_expiring")
    with tempfile.TemporaryDirectory(prefix="neuromap-backup-") as directory:
        emit("backup_stage", stage="encrypted_dump")
        filename = encrypted_dump(env, directory)
        name = (env["BACKUP_B2_PREFIX"] + datetime.now(timezone.utc).strftime("%Y/%m/%d/")
                + uuid.uuid4().hex + ".dump.age")
        emit("backup_stage", stage="upload")
        evidence = client.upload(filename, name)
        emit("backup_uploaded", **evidence)


def main():
    os.umask(0o077)
    def termination_handler(*_args):
        raise BackupError("BACKUP_TERMINATED")
    signal.signal(signal.SIGTERM, termination_handler)
    if hasattr(signal, "SIGALRM"):
        def timeout_handler(*_args):
            raise BackupError("BACKUP_TOTAL_TIMEOUT")
        signal.signal(signal.SIGALRM, timeout_handler)
        signal.alarm(900)
    try:
        run(os.environ)
    except BaseException as error:
        code = str(error) if isinstance(error, BackupError) else "BACKUP_INTERNAL_ERROR"
        emit("backup_failed", code=code)
        return 1
    finally:
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
