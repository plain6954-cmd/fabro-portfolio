import hashlib
import json
import os
import uuid
from collections import Counter
from datetime import datetime, timezone as dt_timezone
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from management.models import ActivityLog, YearRange
from management.services.cache_versions import bump_cache_version


MARKER_OBJECT_TYPE = 'SystemDataCorrection'
MARKER_ACTION = 'bug012_lhd_initialized'
ADVISORY_LOCK_KEY = 80012001


def _records_sha256(records):
    canonical = json.dumps(records, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(canonical).hexdigest()


def _acquire_command_lock():
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [ADVISORY_LOCK_KEY])
    elif connection.vendor == 'sqlite':
        # Acquire SQLite's write lock up front inside transaction.atomic() so
        # concurrent connections serialize before checking the marker row.
        ActivityLog.objects.filter(pk=-1).update(action='lock')


class Command(BaseCommand):
    help = (
        'BUG #012 one-time guarded initialization: assign Drive="LHD" to all '
        'existing Pattern Master (YearRange) rows with mandatory backup and durable DB marker.'
    )

    CONFIRMATION_TOKEN = 'BUG012-INIT-LHD'

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Commit the one-time LHD initialization. Defaults to dry-run mode.',
        )
        parser.add_argument(
            '--confirm-token',
            type=str,
            default='',
            help=f'Explicit authorization token required with --apply ({self.CONFIRMATION_TOKEN}).',
        )
        parser.add_argument(
            '--backup-file',
            type=Path,
            default=None,
            help='Destination path for the pre-initialization Drive backup JSON.',
        )
        parser.add_argument(
            '--actor',
            type=str,
            default='',
            help='Optional username to record on the SystemDataCorrection ActivityLog marker.',
        )

    def handle(self, *args, **options):
        is_apply = options['apply']
        confirm_token = options['confirm_token']
        backup_file = options['backup_file']
        actor_username = (options['actor'] or '').strip()

        self.stdout.write(self.style.NOTICE('=== BUG #012 Pattern Master Drive One-Time LHD Initialization ==='))
        self.stdout.write(f'Mode: {"APPLY (WRITE)" if is_apply else "DRY-RUN (READ-ONLY)"}')

        if is_apply and confirm_token != self.CONFIRMATION_TOKEN:
            raise CommandError(
                f'Execution blocked: --apply requires --confirm-token {self.CONFIRMATION_TOKEN}'
            )

        actor_user = None
        if actor_username:
            User = get_user_model()
            actor_user = User.objects.filter(username=actor_username).first()
            if actor_user is None:
                raise CommandError(f'Specified --actor user not found: {actor_username}')

        already_applied = ActivityLog.objects.filter(
            object_type=MARKER_OBJECT_TYPE,
            action=MARKER_ACTION,
        ).exists()

        if not is_apply:
            rows = list(YearRange.objects.order_by('id').values('id', 'serial_number', 'layout_code', 'drive'))
            total_count = len(rows)
            before_counts = dict(sorted(Counter((r['drive'] or '') for r in rows).items()))
            to_update_count = sum(1 for r in rows if r['drive'] != 'LHD')
            self.stdout.write(f'Durable marker present: {already_applied}')
            self.stdout.write(f'Current YearRange total count: {total_count}')
            self.stdout.write(f'Current Drive distribution: {json.dumps(before_counts)}')
            self.stdout.write(f'Rows requiring update to LHD: {to_update_count}')
            if already_applied:
                self.stdout.write(self.style.WARNING('[DRY-RUN] Marker already exists; --apply will refuse execution.'))
            else:
                self.stdout.write(self.style.SUCCESS('[DRY-RUN COMPLETE] No database rows or files were modified.'))
            return

        if backup_file is None:
            stamp = datetime.now(dt_timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            backup_file = Path(f'backup_bug012_yearrange_drive_{stamp}.json')

        backup_file = Path(backup_file)
        if backup_file.exists():
            raise CommandError(f'Backup file already exists (refusing to overwrite): {backup_file}')

        with transaction.atomic():
            _acquire_command_lock()

            if ActivityLog.objects.filter(
                object_type=MARKER_OBJECT_TYPE,
                action=MARKER_ACTION,
            ).exists():
                raise CommandError(
                    'BUG #012 one-time LHD initialization has already been applied; '
                    'refusing repeated execution to protect subsequent edits.'
                )

            qs = YearRange.objects.order_by('id')
            if connection.vendor == 'postgresql':
                qs = qs.select_for_update()

            locked_rows = list(qs.values('id', 'serial_number', 'layout_code', 'drive'))
            total_count = len(locked_rows)
            before_counts = dict(sorted(Counter((r['drive'] or '') for r in locked_rows).items()))

            records = [
                {
                    'id': r['id'],
                    'serial_number': r['serial_number'] or '',
                    'layout_code': r['layout_code'],
                    'drive': r['drive'] or '',
                }
                for r in locked_rows
            ]
            digest = _records_sha256(records)
            execution_id = uuid.uuid4().hex
            db_name = str(connection.settings_dict.get('NAME') or '')
            backup_payload = {
                'bug': 'BUG-012',
                'execution_id': execution_id,
                'database_vendor': connection.vendor,
                'database_name': db_name,
                'created_at_utc': datetime.now(dt_timezone.utc).isoformat(),
                'total_count': total_count,
                'before_counts': before_counts,
                'sha256': digest,
                'records': records,
            }

            self._write_and_verify_backup(backup_file, backup_payload, locked_rows, digest)

            updated_count = YearRange.objects.exclude(drive='LHD').update(drive='LHD')

            after_total = YearRange.objects.count()
            after_non_lhd = YearRange.objects.exclude(drive='LHD').count()
            after_counts = dict(
                sorted(Counter(YearRange.objects.values_list('drive', flat=True)).items())
            )
            if after_total != total_count or after_non_lhd != 0:
                raise CommandError(
                    f'Post-update verification failed: total={after_total} (expected {total_count}), '
                    f'non_lhd={after_non_lhd}. Rolling back.'
                )

            summary_name = (
                f'exec={execution_id[:12]};total={total_count};updated={updated_count};'
                f'before={json.dumps(before_counts, sort_keys=True, separators=(",", ":"))};'
                f'after={json.dumps(after_counts, sort_keys=True, separators=(",", ":"))};'
                f'sha256={digest[:16]}'
            )[:255]

            ActivityLog.objects.create(
                user=actor_user,
                action=MARKER_ACTION,
                object_type=MARKER_OBJECT_TYPE,
                object_name=summary_name,
            )
            transaction.on_commit(bump_cache_version)

        self.stdout.write(self.style.SUCCESS(
            f'[APPLY SUCCESSFUL] Backup verified at {backup_file}. '
            f'Total={total_count}, Updated={updated_count}, After={json.dumps(after_counts)}.'
        ))

    def _write_and_verify_backup(self, backup_file, payload, expected_rows, expected_digest):
        backup_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = backup_file.with_name(backup_file.name + '.tmp')
        try:
            with tmp_path.open('w', encoding='utf-8') as f:
                json.dump(payload, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, backup_file)

            with backup_file.open('r', encoding='utf-8') as f:
                loaded = json.load(f)
        except Exception as exc:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise CommandError(f'Failed to write and read back backup file {backup_file}: {exc}') from exc

        loaded_records = loaded.get('records')
        if not isinstance(loaded_records, list):
            raise CommandError(f'Backup verification failed: missing records list in {backup_file}.')
        if len(loaded_records) != len(expected_rows):
            raise CommandError(
                f'Backup verification failed: expected {len(expected_rows)} records, got {len(loaded_records)}.'
            )
        if loaded.get('sha256') != expected_digest or _records_sha256(loaded_records) != expected_digest:
            raise CommandError(f'Backup verification failed: SHA-256 integrity mismatch in {backup_file}.')

        expected_map = {r['id']: (r['drive'] or '') for r in expected_rows}
        loaded_map = {r.get('id'): (r.get('drive') or '') for r in loaded_records}
        if expected_map != loaded_map:
            raise CommandError(f'Backup verification failed: backed-up IDs/Drive values do not match live DB.')
