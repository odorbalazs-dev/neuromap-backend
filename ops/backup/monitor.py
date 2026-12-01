"""Separate daily job: detect absent uploads even if the backup job never starts."""
import http.client
import json
import os
import re
import signal
import ssl
import sys
import time
from datetime import datetime, timezone
from backup import B2, MONITOR_CAPS, BackupError, bounded_int, emit, require, required, retention_days, DAY


def newest_backup(client, env):
    latest, cursor = 0, None
    for _ in range(20):
        args = {"bucketId": env["BACKUP_B2_BUCKET_ID"], "prefix": env["BACKUP_B2_PREFIX"],
                "maxFileCount": 1000}
        if cursor:
            args["startFileName"] = cursor
        result = client.call("b2_list_file_names", args)
        for item in result.get("files", []):
            name = item.get("fileName", "")
            stamp = item.get("uploadTimestamp", 0)
            lock = item.get("fileRetention", {})
            retention = lock.get("value") or {}
            if (item.get("action") == "upload"
                    and re.fullmatch(r"postgres/\d{4}/\d{2}/\d{2}/[0-9a-f]{32}\.dump\.age", name)
                    and item.get("bucketId") == env["BACKUP_B2_BUCKET_ID"]
                    and item.get("contentLength", 0) > 100
                    and re.fullmatch(r"[0-9a-f]{64}", item.get("fileInfo", {}).get("ciphertext-sha256", ""))
                    and lock.get("isClientAuthorizedToRead") is True
                    and retention.get("mode") == "compliance"
                    and isinstance(stamp, int) and stamp <= time.time() * 1000 + 60000
                    and item.get("serverSideEncryption") == {"mode": "SSE-B2", "algorithm": "AES256"}
                    and retention.get("retainUntilTimestamp", 0) >= stamp + retention_days(env) * DAY * 1000 - 60000
                    and retention.get("retainUntilTimestamp", 0) > time.time() * 1000):
                latest = max(latest, stamp)
        next_cursor = result.get("nextFileName")
        if not next_cursor:
            return latest
        require(next_cursor != cursor, "B2_PAGINATION_LOOP")
        cursor = next_cursor
    raise BackupError("B2_MONITOR_SCAN_LIMIT")


def send_alert(env, code):
    require(bool(re.fullmatch(r"[A-Z0-9_]+", code)), "INVALID_ALERT_CODE")
    sender = required(env, "BACKUP_ALERT_FROM")
    recipient = required(env, "BACKUP_ALERT_TO")
    require(recipient == "helpdesk@neuromapkids.com", "UNAPPROVED_ALERT_RECIPIENT")
    body = json.dumps({
        "from": sender, "to": [recipient], "subject": "NeuroMap Kids: backup action required",
        "text": "Backup monitoring detected: " + code + ". Check the isolated backup service logs. "
                "No customer data or credentials are included in this alert.",
    }).encode()
    connection = http.client.HTTPSConnection("api.resend.com", timeout=30,
                                             context=ssl.create_default_context())
    try:
        connection.request("POST", "/emails", body, {
            "Authorization": "Bearer " + required(env, "BACKUP_RESEND_API_KEY"),
            "Content-Type": "application/json",
            "Idempotency-Key": "backup-monitor-" + datetime.now(timezone.utc).strftime("%Y-%m-%d") + "-" + code,
        })
        response = connection.getresponse()
        require(response.status in (200, 201), "BACKUP_ALERT_SEND_FAILED")
        result = json.loads(response.read(65536))
        require(bool(result.get("id")), "BACKUP_ALERT_SEND_FAILED")
    finally:
        connection.close()


def run(env):
    require(env.get("BACKUP_MONITOR_ENABLED") == "true", "MONITOR_NOT_ENABLED")
    client = B2(env, MONITOR_CAPS)
    latest = newest_backup(client, env)
    max_age = bounded_int(env, "BACKUP_MAX_AGE_HOURS", 30, 24, 48) * 3600
    require(latest > 0 and time.time() - latest / 1000 <= max_age, "BACKUP_MISSING_OR_STALE")
    now = time.time()
    monitor_expiry = client.auth["applicationKeyExpirationTimestamp"] / 1000
    require(monitor_expiry > now, "MONITOR_KEY_EXPIRED")
    # The upload-key expiry is separately supplied to this read-only monitor.
    try:
        expiry = datetime.fromisoformat(required(env, "BACKUP_B2_KEY_EXPIRES_AT").replace("Z", "+00:00"))
    except ValueError:
        raise BackupError("INVALID_UPLOAD_KEY_EXPIRY") from None
    require(expiry.tzinfo is not None and expiry.utcoffset() is not None, "INVALID_UPLOAD_KEY_EXPIRY")
    require(expiry.timestamp() > now, "UPLOAD_KEY_EXPIRED")
    warnings = []
    if monitor_expiry <= now + 14 * DAY:
        warnings.append("MONITOR_KEY_EXPIRING")
    if expiry.timestamp() <= now + 14 * DAY:
        warnings.append("UPLOAD_KEY_EXPIRING")
    if warnings:
        emit("backup_monitor_warning", warningCodes=warnings,
             latestUploadAgeSeconds=round(now - latest / 1000))
    else:
        emit("backup_monitor_ok", latestUploadAgeSeconds=round(now - latest / 1000))
    return warnings


def main():
    if hasattr(signal, "SIGALRM"):
        def timeout_handler(*_args):
            raise BackupError("BACKUP_MONITOR_TIMEOUT")
        signal.signal(signal.SIGALRM, timeout_handler)
        signal.alarm(180)
    failed = False
    delivery_failed = False
    codes = []
    try:
        codes = run(os.environ)
    except BaseException as error:
        code = str(error) if isinstance(error, BackupError) else "BACKUP_MONITOR_FAILED"
        emit("backup_monitor_failed", code=code)
        failed = True
        codes = [code]
    finally:
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
    # Expiry notices remain actionable alerts, not a false failed backup check.
    # Successful completion requires every warning to reach the existing channel.
    if os.environ.get("BACKUP_MONITOR_ENABLED") == "true":
        for code in codes:
            try:
                send_alert(os.environ, code)
                emit("backup_alert_sent", code=code)
            except Exception:
                emit("backup_alert_failed", code=code)
                failed = True
                delivery_failed = True
    if delivery_failed:
        emit("backup_monitor_failed", code="BACKUP_ALERT_SEND_FAILED")
    if codes and not failed:
        emit("backup_monitor_completed_with_warnings", warningCodes=codes)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
