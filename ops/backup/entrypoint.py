"""Explicit service mode; new deployments default to a harmless disabled job."""
import os
import signal
import sys
import tempfile
from backup import B2, MONITOR_CAPS, BackupError, emit, require, postgres_environment, verify_readonly_connection
import backup
import monitor


def isolation(env, role):
    require(not any(value and (name.startswith(('STRIPE_', 'OPENAI_', 'BACKUP_RESTORE_', 'BACKUP_MASTER_'))
                or name in ('DATABASE_URL', 'DATABASE_PUBLIC_URL', 'ADMIN_TOKEN', 'RESEND_API_KEY',
                            'BACKUP_AGE_IDENTITY', 'BACKUP_PRIVATE_KEY'))
                for name, value in env.items()), 'UNRELATED_OR_RESTORE_CREDENTIAL_IN_RUNTIME')
    if role == 'monitor':
        require(not env.get('BACKUP_DATABASE_URL') and not env.get('BACKUP_DATABASE_SSL_CA_BASE64'),
                'MONITOR_MUST_NOT_HAVE_DATABASE_ACCESS')
    else:
        require(not env.get('BACKUP_RESEND_API_KEY'), 'UPLOADER_MUST_NOT_HAVE_EMAIL_ACCESS')


def preflight(env, role):
    require(env.get('BACKUP_ENABLED') != 'true' and env.get('BACKUP_MONITOR_ENABLED') != 'true',
            'PREFLIGHT_REQUIRES_DISABLED_JOBS')
    isolation(env, role)
    if role == 'upload':
        client = B2(env)
        client.check_bucket()
        database_checked = False
        if env.get('BACKUP_DATABASE_URL'):
            with tempfile.TemporaryDirectory(prefix='neuromap-readonly-preflight-') as directory:
                postgres_env = postgres_environment(env, directory)
                verify_readonly_connection(env, postgres_env)
            database_checked = True
        emit('backup_preflight_ok', role=role, bucketPolicyVerified=True,
             databaseReadonlyTlsVerified=database_checked, databaseExported=False)
    else:
        client = B2(env, MONITOR_CAPS)
        latest = monitor.newest_backup(client, env)
        emit('backup_preflight_ok', role=role, metadataAccessVerified=True,
             productionBackupPresent=bool(latest), databaseExported=False)


def main(env=None):
    env = os.environ if env is None else env
    mode = env.get('BACKUP_SERVICE_MODE', 'disabled')
    try:
        if mode == 'disabled':
            emit('backup_service_disabled')
            return 0
        require(mode in ('preflight-upload', 'preflight-monitor', 'upload', 'monitor'), 'INVALID_SERVICE_MODE')
        role = 'monitor' if mode.endswith('monitor') else 'upload'
        isolation(env, role)
        if mode.startswith('preflight-'):
            if hasattr(signal, 'SIGALRM'):
                def timeout(*_args):
                    raise BackupError('PREFLIGHT_TIMEOUT')
                signal.signal(signal.SIGALRM, timeout)
                signal.alarm(180)
            preflight(env, role)
            return 0
        return backup.main() if mode == 'upload' else monitor.main()
    except BaseException as error:
        emit('backup_preflight_failed', code=str(error) if isinstance(error, BackupError) else 'PREFLIGHT_FAILED')
        return 1
    finally:
        if hasattr(signal, 'SIGALRM'):
            signal.alarm(0)


if __name__ == '__main__':
    sys.exit(main())
