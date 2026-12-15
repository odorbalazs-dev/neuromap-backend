"""Rotate only existing backup-service credentials through official CLI stdin."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import sys

from backup import B2, BackupError, MONITOR_CAPS, UPLOAD_CAPS, emit, require

PROJECT = "3bf10cac-c752-4e28-8a23-eb74f501a3e7"
ENVIRONMENT = "2ba9e0f9-ecc3-4139-9bbf-34cce15ffc4b"
SERVICES = {"upload": "5914fc37-4d52-4d7f-bc51-f7efabf35234",
            "monitor": "d5938e2c-ae2f-43ba-8e9e-c7c86efd1ce8"}
SCOPE = {"BACKUP_B2_BUCKET": "neuromapkids-db-backups-eu-20260912",
         "BACKUP_B2_BUCKET_ID": "7198487f56189271ab0e051f", "BACKUP_B2_PREFIX": "postgres/",
         "BACKUP_B2_ENDPOINT": "https://s3.eu-central-003.backblazeb2.com"}


def desired_values(payload, receipt):
    require(isinstance(payload, dict) and set(payload) == {"upload", "monitor", "recipient"}, "ROTATION_INPUT_ALLOWLIST")
    recipient = payload["recipient"]
    require(isinstance(recipient, str) and bool(re.fullmatch(r"age1[0-9a-z]{58}", recipient)), "ROTATION_RECIPIENT_INVALID")
    require(receipt.get("phase") == "owner_recovery_verified" and receipt.get("recipient") == recipient
            and all(receipt.get(field) is True for field in ("localEncryptionDecryptionPassed", "separateCopyHashMatched",
                "recoveredKeyEncryptionDecryptionPassed", "ownerAttestedIndependentStorage")), "ROTATION_OWNER_RECOVERY_UNVERIFIED")
    for role in SERVICES:
        key = payload[role]
        require(isinstance(key, dict) and set(key) == {"keyId", "applicationKey", "expiresAt"}, "ROTATION_INPUT_ALLOWLIST")
        require(isinstance(key["keyId"], str) and bool(re.fullmatch(r"[A-Za-z0-9]{8,64}", key["keyId"]))
                and isinstance(key["applicationKey"], str)
                and bool(re.fullmatch(r"[A-Za-z0-9/+_=-]{20,256}", key["applicationKey"])), "ROTATION_CREDENTIAL_FORMAT")
        try:
            expiry = datetime.fromisoformat(key["expiresAt"].replace("Z", "+00:00"))
            days = (expiry - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError, AttributeError):
            raise BackupError("ROTATION_KEY_EXPIRY_INVALID") from None
        require(14 < days <= 100, "ROTATION_KEY_EXPIRY_INVALID")
    require(payload["upload"]["keyId"] != payload["monitor"]["keyId"], "ROTATION_KEYS_NOT_SEPARATE")
    values = {role: {"BACKUP_B2_KEY_ID": payload[role]["keyId"],
        "BACKUP_B2_APPLICATION_KEY": payload[role]["applicationKey"],
        "BACKUP_B2_KEY_EXPIRES_AT": payload["upload"]["expiresAt"]} for role in SERVICES}
    values["upload"]["BACKUP_AGE_RECIPIENT"] = recipient
    return values


def check_configuration(config, role):
    require(all(config.get(name) == value for name, value in SCOPE.items()), "ROTATION_RUNTIME_SCOPE_CHANGED")
    require(config.get("BACKUP_SERVICE_MODE") == role and config.get("BACKUP_RETENTION_DAYS", "30") == "30",
            "ROTATION_RUNTIME_MODE_CHANGED")
    enabled = "BACKUP_ENABLED" if role == "upload" else "BACKUP_MONITOR_ENABLED"
    require(config.get(enabled) == "true", "ROTATION_EXISTING_JOB_NOT_ENABLED")
    require(not any(value and (name.startswith(("BACKUP_MASTER_", "BACKUP_RESTORE_", "STRIPE_", "OPENAI_"))
                or name in ("BACKUP_AGE_IDENTITY", "BACKUP_PRIVATE_KEY", "DATABASE_URL", "DATABASE_PUBLIC_URL",
                            "ADMIN_TOKEN", "RESEND_API_KEY")) for name, value in config.items()),
            "ROTATION_UNRELATED_CREDENTIAL_IN_RUNTIME")
    if role == "upload":
        require(config.get("BACKUP_DATABASE_SSL_MODE") == "verify-full", "ROTATION_DATABASE_TLS_CHANGED")
    else:
        require(not config.get("BACKUP_DATABASE_URL") and not config.get("BACKUP_DATABASE_SSL_CA_BASE64"),
                "ROTATION_MONITOR_DATABASE_ACCESS")


def verify_credentials(payload):
    clients = {}
    for role, capabilities in (("upload", UPLOAD_CAPS), ("monitor", MONITOR_CAPS)):
        key = payload[role]
        config = {**SCOPE, "BACKUP_RETENTION_DAYS": "30", "BACKUP_B2_KEY_ID": key["keyId"],
                  "BACKUP_B2_APPLICATION_KEY": key["applicationKey"]}
        client = clients[role] = B2(config, capabilities)
        configured = datetime.fromisoformat(key["expiresAt"].replace("Z", "+00:00")).timestamp()
        require(abs(configured - client.auth["applicationKeyExpirationTimestamp"] / 1000) < 1,
                "ROTATION_PROVIDER_EXPIRY_MISMATCH")
    clients["upload"].check_bucket()


def transfer(cli, payload, receipt, verify=verify_credentials):
    values = desired_values(payload, receipt)
    verify(payload)
    require(not cli.pending_patch(), "ROTATION_PENDING_CHANGES")
    before_services = cli.snapshot()
    require(set(SERVICES.values()).issubset(before_services), "ROTATION_WRONG_ENVIRONMENT")
    before = {role: cli.variables(service) for role, service in SERVICES.items()}
    for role in SERVICES:
        check_configuration(before[role], role)
    writes = 0
    for role, service in SERVICES.items():
        for name, value in values[role].items():
            if before[role].get(name) != value:
                cli.set_variable(service, name, value)
                writes += 1
        require(cli.variables(service) == {**before[role], **values[role]}, "ROTATION_READBACK_OR_UNRELATED_CHANGE")
    require(not cli.pending_patch(), "ROTATION_STAGED_REVIEW_REQUIRED")
    require(cli.snapshot() == before_services, "ROTATION_SERVICE_OR_SCHEDULE_CHANGED")
    return {"phase": "runtime_keys_rotated", "variableWrites": writes,
        "credentialReadbackMatched": True, "unrelatedConfigurationPreserved": True,
        "deploymentsAndSchedulesUnchanged": True, "privateIdentityTransferred": False,
        "restoreCredentialTransferred": False, "masterCredentialTransferred": False,
        "productionBackupRunVerified": False}


class RailwayCli:
    def __init__(self, binary):
        self.binary = str(Path(binary).resolve())
        require(Path(self.binary).is_file(), "ROTATION_OFFICIAL_CLI_REQUIRED")

    def run(self, args, data=None):
        try:
            result = subprocess.run([self.binary, *args], input=data, capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            raise BackupError("ROTATION_RAILWAY_PROCESS_FAILED") from None
        require(result.returncode == 0, "ROTATION_RAILWAY_COMMAND_FAILED")
        return result.stdout

    def api(self, query, variables):
        try:
            result = json.loads(self.run(["api", query, "--variables", "@-", "--compact"], json.dumps(variables).encode()))
            require(not result.get("errors") and isinstance(result.get("data"), dict), "ROTATION_RAILWAY_API_FAILED")
            return result["data"]
        except (ValueError, TypeError):
            raise BackupError("ROTATION_RAILWAY_RESPONSE_INVALID") from None

    def pending_patch(self):
        data = self.api("query($e:String!){environmentStagedChanges(environmentId:$e){patch}}", {"e": ENVIRONMENT})
        patch = data["environmentStagedChanges"]["patch"]
        return json.loads(patch) if isinstance(patch, str) else patch

    def snapshot(self):
        status = json.loads(self.run(["status", "--json"]))
        require(status.get("id") == PROJECT, "ROTATION_WRONG_PROJECT")
        environment = next((x["node"] for x in status["environments"]["edges"] if x["node"]["id"] == ENVIRONMENT), None)
        require(environment is not None, "ROTATION_WRONG_ENVIRONMENT")
        return {x["node"]["serviceId"]: {"deployment": x["node"].get("latestDeployment", {}).get("id"),
                "cron": x["node"].get("cronSchedule")} for x in environment["serviceInstances"]["edges"]}

    def variables(self, service):
        raw = self.api("query($p:String!,$e:String!,$s:String!){variables(projectId:$p,environmentId:$e,serviceId:$s,unrendered:true)}",
            {"p": PROJECT, "e": ENVIRONMENT, "s": service})["variables"]
        return json.loads(raw) if isinstance(raw, str) else raw

    def set_variable(self, service, name, value):
        self.run(["variable", "set", name, "--stdin", "--skip-deploys", "--json",
            "--service", service, "--environment", ENVIRONMENT, "--project", PROJECT], value.encode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--railway-cli", required=True)
    parser.add_argument("--owner-receipt", required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(16385)
        require(len(raw) <= 16384, "ROTATION_INPUT_SIZE")
        receipt = json.loads(Path(args.owner_receipt).read_text(encoding="utf-8"))
        print(json.dumps(transfer(RailwayCli(args.railway_cli), json.loads(raw), receipt)))
    except (Exception, KeyboardInterrupt) as error:
        emit("runtime_key_rotation_failed", code=str(error) if isinstance(error, BackupError) else "ROTATION_FAILED")
        sys.exit(1)
