# Independent encrypted backups

Operational update (2026-12-15): the scoped B2 credentials and the separate
`neuromap_backup` PostgreSQL login both expired on December 13. Fresh 90-day,
exact-scope upload/monitor/restore keys were saved in an owner-encrypted bundle;
only upload and monitor credentials were transferred to their respective cron
services. The unavailable old owner identity and old archives were preserved.
A new owner identity passed separately downloaded-copy, passphrase decryption
and synthetic round-trip checks before its public recipient was activated.

After B2 authorization recovered, the first real run correctly failed closed at
the read-only database check. Metadata-only diagnosis confirmed the backup
login's expired password, not a TLS or permission failure. Its password was
rotated using the official libpq SCRAM verifier, with unchanged role membership,
no schema changes and verified TLS. The replacement database URL was saved only
in the uploader; a recovery copy was encrypted before applying the change.
The next production upload completed at 20:51:24 UTC with verified 30-day
retention. The independent monitor passed at 20:54:05 UTC and found the upload
161 seconds old. Both short-lived processes exited successfully. Private
evidence: `output/backup-key-rotation-2026-12-15/latest-verification.json`.

The new B2 credentials expire on March 15, 2027 at approximately 20:30 UTC;
the backup database login expires the same day at approximately 20:48 UTC.
Renew both, not just the B2 pair. The existing monitor's 14-day B2 warning does
not independently inspect the database password expiry. No web, analysis worker
or PostgreSQL deployment, daily schedule, storage policy or TLS check was changed.
All 102 local tests passed, including a full synthetic restore test. This repair
did not include restoration of production customer data or observation of the
next timer-triggered runs.

Operational update (2026-12-01): the daily upload completed successfully with
verified retention. The monitor reported MONITOR_KEY_EXPIRING because the
existing keys enter their unchanged 14-day renewal window, not because the
backup was absent. Advance expiry notices now produce an explicit warning
completion only after every notice is handed to the existing alert channel.
Both upload and monitor key notices are checked, rather than stopping at the
first notice. Missing/stale backups, expired or invalid credentials, policy
failures, timeouts and failed alert delivery still fail the cron job. A warning
completion does not renew a key or remove the requirement to rotate it before
its real expiry. No expiry metadata, access scope or security policy is changed
by this code fix.

Operational update (2026-11-22): both isolated cron services were found in a
failed state. Historical failure logs were no longer available, so the original
failure cause is not established. Both images were rebuilt from the exact
verified October runtime package, without changing its source or credentials.
An explicit uploader execution completed at 15:52 UTC with verified retention;
the independent monitor passed at 15:53 UTC and found the upload 58 seconds old.
The web, analysis worker and PostgreSQL deployments, daily schedules, storage,
TLS policy and retention were unchanged. Private evidence:
`output/backup-recovery-2026-11-22/`. This recovery did not include a new restore
drill or observation of the next timer-triggered executions.

Operational update (2026-10-20): B2 HTTP 503 on October 19 and HTTP 500 on
October 20 interrupted the daily uploader. The October 19 monitor reported
BACKUP_MISSING_OR_STALE and sent its alert. A manual retry recovered uploads at
12:28 UTC. Bounded read-only API retries were then deployed to both isolated
services; the patched uploader completed at 12:35 UTC and the independent
monitor passed at 12:36 UTC. Daily schedules, storage destination, retention,
credentials and application/database deployments were not changed. Evidence:
`output/backup-recovery-2026-10-20/`. This incident recovery did not include a
new production-data restore drill or observe the next timer-triggered run.

Deployment status (2026-09-14): two isolated EU services deployed; production
backup download, decryption and a full isolated local PostgreSQL restore passed.
The daily backup (03:15 UTC) and monitor (12:15 UTC) schedules are ENABLED and
read back from active Railway service settings with their next occurrence.
Activation runs succeeded and both processes exited. The first timer-triggered
runs are due on 2026-09-15 and have not yet been observed. This
directory is a separate service build context. It is not imported by the web
backend, analysis worker, or payment flow.

## Design

- One short-lived daily backup job and a separate daily missing-backup monitor.
- `pg_dump` custom archive, full selected database (not cluster roles or volumes).
- PostgreSQL `verify-full` TLS with an explicit CA; URL TLS overrides rejected.
- `pg_dump` stdout streams directly to official age encryption. No plaintext dump
  is written by the uploader. Only the public recipient belongs in that service.
- Default encrypted file limit 256 MiB; 600-second dump deadline, 900-second total
  deadline on Linux. Exceeding a bound fails and must be investigated, not silently
  treated as a successful backup. Maximum native upload supported here is 1 GiB;
  there is no multipart implementation.
- B2 private EU bucket, SSE-B2 and 30-day compliance retention verified before
  reading the database; retention, size and checksums checked in upload response.
- Exact key capability allowlists; broad UI-generated Write Only keys rejected.
- No Stripe/OpenAI/customer-email code imported, no payment or invoice actions.
- Provider error bodies and subprocess stderr are not emitted into logs. The
  structured logs contain status and ciphertext hashes, not questionnaire data.
- Authorization and allowlisted metadata calls retry transient HTTP 408/429/
  500/502/503/504 and interrupted connections at most three times, with 1- and
  2-second backoff. Existing whole-job deadlines remain in force. Upload bodies,
  mutations, permanent authorization errors and TLS validation failures are never
  replayed. A stage marker identifies the failing backup phase without secrets.
- A separate monitor detects missing uploads even when the backup process never
  starts. It does not prove a backup can be restored. Regular restore drills and
  independent monitoring of the monitor itself are still required.

## Required approvals and prerequisites

Do not switch on the job until the owner approves production data transfer,
retention and recurring spend, and the contracting entity/DPA record is complete.
No configuration flag itself proves those approvals exist.

1. Prepare an owner-controlled age identity. Save the private identity in a
   company password manager or other independent recovery store with MFA.
   Test retrieval on another device. A Windows-user-only DPAPI file is not enough.
   Do not place the identity in the uploader, this repository, or alongside B2 data.
2. Run `provision_keys.py` locally in an interactive terminal. It prompts for
   management credentials without echo and creates precisely scoped keys. Only an
   encrypted key bundle is written. It never saves the master credential in Railway.
   An independently checked public ID may be supplied with `--management-key-id`;
   the secret still requires hidden terminal input, never a command-line argument.
   Errors identify the authorization, bucket-check or individual key-creation step
   using only the HTTP status and allowlisted provider code, not response messages.
   If an existing master key must be regenerated, the account owner must do that
   themselves after checking effects on other clients. Never send it in chat.
   For an owner operating from a desktop terminal, add `--gui` to use separate
   Key ID and masked Application Key dialogs. Empty or malformed values remain
   in the dialog; Cancel aborts before authorization or key creation. Tkinter is
   required for this optional mode. The terminal-input mode remains available.
   Start desktop dialogs in the owner's interactive Windows session; an agent
   sandbox can start a process without displaying its window to the owner.
   Confirm that the named masked dialog is visible before requesting input.
   Never enter credentials at a normal `PS ...>` prompt: they can be retained in
   shell history. If a live secret was entered there, treat it as exposed and
   replace it before continuing. Do not copy terminal history into chat.
3. Replace the old broad key in the upload shared variables with the new upload
   key. Keep monitoring credentials separate and restore credentials offline.
   Revoke the old broader key after verifying replacement; do not delete others.
4. Apply bucket default retention `compliance`, 30 days. Objects uploaded before
   that change are not covered. Lifecycle rule for `postgres/`: hide 30 days after
   upload, delete 1 day after hiding. Deletion is a provider batch operation, not
   an exact 30-day boundary. Keep this delay in privacy/retention documentation.
5. Create a separate PostgreSQL login named `neuromap_backup` with CONNECT on the selected database and
   membership in `pg_read_all_data`, not a superuser or a login that can write.
   Verify coverage of all schemas, sequences, extensions and any RLS policies.
   Never disable RLS to make a backup succeed without reviewing that policy.
6. Test TLS refusal, synthetic upload, download, age authentication, full isolated
   PostgreSQL restore, constraint/row checks, failed-job alerts, missed-job alerts
   and expiry alerts. Verify B2 API denials with synthetic objects before go-live.
7. Set resource bounds and a budget with the owner. The file/time limits below
   help control consumption but are NOT a provider-enforced monthly dollar cap.
   Rate limits and spend alerts must be set and verified on both providers.

## Railway deployment (separate services only)

Create `neuromap-db-backup` using this folder as Docker build context, Linux amd64.
Do not give it a public domain, volume, live Stripe keys or backend start command.
The Docker image defaults to disabled; it bypasses the PostgreSQL image entrypoint.
Keep its default command (`python3 entrypoint.py`) and set `BACKUP_SERVICE_MODE`:
`disabled`, `preflight-upload`, `preflight-monitor`, `upload` or `monitor`.
Preflight modes verify permissions and optional read-only database TLS without
exporting a database or sending mail. They refuse enabled production-job flags.
The entrypoint rejects unrelated provider and restoration credentials.
The PostgreSQL base is a moving maintained major tag. Record the built image
digest and scan it before release. Docker build has not been verified locally.

Owner-approved schedule: daily 03:15 UTC. Use mode `upload`, restart policy NEVER,
one instance, 500 MB memory. The job exits on
completion. Railway skips a cron occurrence if the previous one is still running.

Uploader variables:

```text
BACKUP_ENABLED=false
BACKUP_SERVICE_MODE=preflight-upload
BACKUP_PRODUCTION_TRANSFER_APPROVED=false
BACKUP_KEY_ESCROW_VERIFIED=false
BACKUP_OLD_UPLOADER_REVOKED=false
BACKUP_DATABASE_URL=<read-only PostgreSQL URL; no query parameters>
BACKUP_DATABASE_SSL_MODE=verify-full
BACKUP_DATABASE_SSL_CA_BASE64=<verified database CA>
BACKUP_AGE_RECIPIENT=<age1 public recipient only>
BACKUP_B2_KEY_ID=<restricted upload key id>
BACKUP_B2_APPLICATION_KEY=<restricted upload secret>
BACKUP_B2_BUCKET=<approved private bucket name>
BACKUP_B2_BUCKET_ID=<approved bucket id>
BACKUP_B2_PREFIX=postgres/
BACKUP_B2_ENDPOINT=https://s3.eu-central-003.backblazeb2.com
BACKUP_RETENTION_DAYS=30
BACKUP_MAX_BYTES=268435456
BACKUP_DUMP_TIMEOUT_SECONDS=600
```

Only uploader capabilities:
`writeFiles,listBuckets,readBucketRetentions,readBucketEncryption,readFileRetentions`.
No `deleteFiles`, bucket configuration writes, file retention writes, governance
bypass, file reads, key management, or all-bucket listing. The inherent B2
`writeFiles` hide-marker behavior is not deletion immunity: compliance retention
and version-specific restore remain necessary.

Create a separate `neuromap-backup-monitor` using the same image with mode
`monitor`, daily 12:15 UTC, NEVER restart, no database URL or age identity.
Use `BACKUP_MONITOR_ENABLED=false` until an authorized send test succeeds, the same
bucket settings and a different key with only
`listBuckets,listFiles,readFileRetentions`. Add:

```text
BACKUP_MAX_AGE_HOURS=30
BACKUP_B2_KEY_EXPIRES_AT=<actual upload key expiry ISO timestamp>
BACKUP_ALERT_TO=helpdesk@neuromapkids.com
BACKUP_ALERT_FROM=<existing verified Resend sender>
BACKUP_RESEND_API_KEY=<dedicated email-sending credential>
```

With these schedules a missed daily run is normally detected about 9 hours later,
when the last backup is 33 hours old; provider delays can extend that interval.
Notifications have per-day idempotency. Faster detection
needs a more frequent monitor and persistent/deduplicated alert state. If Resend
or the monitor fails too, log-only evidence is insufficient; wire provider failure
notifications or a separately approved monitoring provider.

### Expiry notices versus failed monitoring

For a fresh, policy-verified upload and still-valid credentials, a key with at
most 14 days remaining produces `backup_monitor_warning`. The monitor sends
separate `MONITOR_KEY_EXPIRING` and/or `UPLOAD_KEY_EXPIRING` notifications using
the existing per-day idempotency keys. Only after all notifications succeed does
it emit `backup_monitor_completed_with_warnings` and exit successfully. This
means the check and notification completed, not that credential renewal is done.
Any notification failure still exits nonzero. Expired credentials or an invalid
timezone-less upload-expiry record are hard failures, not advance notices.
Never edit BACKUP_B2_KEY_EXPIRES_AT to conceal an approaching real expiry. Rotate
the scoped keys with owner-controlled management access; keep management and
restore credentials out of both production backup services.

## Recovery and verification

### Replace an unavailable owner recovery identity

An unavailable identity passphrase cannot be reset. Preserve the old encrypted
identity, credential bundles and backup objects: a separately retained private
key or recovered passphrase may still make those objects recoverable. A new
identity only protects new backups; it does not decrypt the old objects.

`owner_recovery.py --tools <verified-age-directory> --directory <new-owner-directory>`
uses owner-operated masked dialogs and the official age batchpass plugin already
bundled with age. The new passphrase is supplied only in a local crypto child's
environment, never as an argument, shell command, global environment setting,
console output, or stored receipt. The native private identity stays in memory
and local child stdin. Only passphrase-encrypted identity bytes are persisted.

Before marking setup complete, the owner must select a separately saved and
downloaded encrypted copy, retrieve its passphrase, pass authenticated decryption
and a synthetic encryption round-trip, and attest independent access. The receipt
does not claim independently inspected cloud provenance or production restoration.
No provider, database, deployment, schedule or production recipient is changed by
this helper. Do not activate a new recipient before this recovery check completes.

`rotate_runtime_keys.py` accepts a strictly allowlisted upload/monitor payload on
stdin and requires the verified owner receipt. It authenticates both replacement
B2 keys and their actual expiry and checks bucket policy before any Railway write.
Only existing backup-service variables are updated, with deployments skipped.
Unrelated settings, pending edits, deployment IDs and cron schedules are checked;
no database, application deployment, private identity, master or restore credential
is transferred. A matching variable readback does not prove a backup has run.

Railway's native snapshot availability depends on the workspace plan. A provider
error denying manual snapshots or schedules must be reported; do not silently
upgrade billing, report an attempted snapshot as completed, or substitute that
attempt for a verified independent backup.

### Recover a failed Railway cron service

1. Identify the affected service and inspect its last **execution** logs before
   changing it. The backup and monitor intentionally exit after each run; an
   idle or completed job is not itself an outage. Preserve only redacted error
   codes and metadata, never environment-variable dumps or database contents.
2. Verify the isolated runtime package against trusted release evidence. Deploy
   only that build context to the affected backup service. Do not deploy the
   repository root or modify the application, database, credentials, TLS,
   retention or schedule as a shortcut. If Railway no longer retains the old
   image, rebuild the verified package rather than assuming redeploy will work.
3. A successful `railway up` can be a **build-only** cron deployment. Neither
   `SUCCESS` nor `meta.buildOnly: true` proves that a backup ran. Open **Cron
   Runs**, use **Run now** once, and inspect the new execution's logs and final
   status. Do not repeatedly start jobs because a deployment log is empty.
4. Require `backup_uploaded` with `retentionVerified: true` and a completed
   execution. Then run the separate monitor and require `backup_monitor_ok`
   with a fresh `latestUploadAgeSeconds`. Image build success, an enabled flag,
   or an old successful execution is not a substitute for these checks.
5. Read the live schedules and next run times. Keep the existing approved UTC
   schedules; convert to local time using the relevant date's daylight-saving
   offset. Record application/database deployment IDs before and after to
   confirm they did not change. Never push to an application auto-deploy branch
   merely to refresh these isolated services.
6. Store private execution evidence outside Git and state any verification
   limits. A fresh upload plus metadata checks is not a restore drill. Do not
   claim that the next automatic run succeeded until it has actually executed.

The isolated backup source and offline checks are versioned separately from
application changes. `.github/workflows/backup-tests.yml` runs the six offline
test modules without production credentials or provider access; it never deploys
or starts a production job.

### Restore a backup

Restore credentials: `listBuckets,listFiles,readFiles,readFileRetentions`, restricted
to the same bucket and prefix. Keep them separate from the uploader. Download a
specific file version, not an untrusted latest marker. Get the expected ciphertext
SHA-256 from trusted upload evidence, then run:

```sh
python3 restore.py downloaded.dump.age --identity /private/recovery-identity.txt \
  --sha256 <trusted-ciphertext-sha256> --output /private/verified.dump
```

The helper authenticates the entire age file and checks its PostgreSQL archive
before publishing a new plaintext file. It never connects to any database.
Private disk space and output-file disposal remain the operator's responsibility.

Only restore into a newly created, isolated PostgreSQL instance with outbound
network blocked and no application workers running. Use `pg_restore --no-owner
--no-acl --exit-on-error --single-transaction`. Compare expected schema inventory,
row counts, sample hashes, constraints and key workflows with synthetic identities.
Apply the separately retained erasure/suppression ledger before allowing application
traffic. Do not replay Stripe webhooks, invoices or customer notifications.
Plan separate recovery of roles, secrets, TLS material and uploaded artifacts;
`pg_dump` alone does not back those up.

## Tests

On 2026-09-13 the synthetic-only Railway Docker drill passed all 25 tests with no
skips, including native PostgreSQL TLS dump, age encryption/decryption, restore,
40-row equality, primary-key preservation, tampering, wrong-CA and size rejection.
This is NOT proof of production-data restoration or B2 download recovery. The
test image is built using `Dockerfile.test` from an explicitly allowlisted context,
never from the full repository or its private work folder. Runtime images exclude
the test database tools/fixtures beyond the base PostgreSQL client distribution.

On 2026-09-14 the owner successfully verified B2 synthetic download/decryption,
exact scoped key capabilities and negative API permissions. The two EU production
service preflights passed, including the dedicated read-only PostgreSQL login with
verified TLS. A first real encrypted upload and independent metadata/retention/hash
readback also passed. These are not yet evidence of a full production restore.
A dedicated sending-only Resend key was provisioned for the monitor and its test
email to the approved helpdesk address was confirmed delivered by Resend. This
delivery test alone does not prove scheduled monitor execution.

Later on 2026-09-14 the owner completed the real backup recovery drill: matching
ciphertext SHA-256, authenticated age decryption, complete pg_restore under a
non-superuser, 24 restored application tables and no invalid constraints or
indexes. The temporary target was removed; production was not connected to or
changed by the drill. Source-row equality, outbound OS firewall enforcement and
physical secure erasure were not claimed. Earlier Windows helper failures were
resolved by preserving SYSTEMROOT and avoiding inherited output pipes for pg_ctl.

The approved schedules are now verified against serviceInstance.cronSchedule
and nextCronRunAt. An image redeploy can retain an older serviceManifest snapshot;
that historical field is not used as the live scheduling source. The activation
upload and monitor logs passed, deploymentStopped was true for both, and existing
backend/worker/database deployment IDs were unchanged. Evidence is retained in
the ignored private operations folder, not in the public repository.

```sh
python3 -m unittest discover -s ops/backup -p test_backup.py -v
python3 -m unittest discover -s ops/backup -p test_b2_transport.py -v
python3 -m unittest discover -s ops/backup -p test_b2_retry.py -v
TEST_AGE_BIN=/path/to/age-tools python3 -m unittest discover -s ops/backup -p test_crypto.py -v
TEST_PG_BIN=/path/to/postgres/bin TEST_AGE_BIN=/path/to/age-tools \
  TEST_OPENSSL_BIN=/usr/bin/openssl python3 -m unittest discover -s ops/backup -p test_integration.py -v
```

The full integration test creates only synthetic data in a loopback-only temporary
PostgreSQL cluster and removes its own cluster afterwards. Run as a non-root user.
On the current restricted Windows host `pg_ctl` cannot create its restricted token
(error 87); the native PostgreSQL tests were therefore verified separately in the
short-lived Linux cloud drill. Neither synthetic nor crypto/unit test success
should be presented as a full production disaster-recovery drill.

## Primary references

- https://github.com/FiloSottile/age/releases/tag/v1.3.2
- https://www.backblaze.com/apidocs/b2-authorize-account
- https://www.backblaze.com/apidocs/b2-create-key
- https://www.backblaze.com/apidocs/b2-list-buckets
- https://www.backblaze.com/apidocs/b2-upload-file
- https://www.backblaze.com/apidocs/b2-list-file-names
- https://www.backblaze.com/docs/cloud-storage-object-lock
- https://docs.railway.com/cron-jobs
