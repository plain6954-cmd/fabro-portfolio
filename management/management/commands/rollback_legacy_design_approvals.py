"""BUG #013 Phase B guarded rollback command: restore pre-transition state with conflict detection."""
import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from management.services.design_workflow_transition import inspect_or_apply_rollback


class Command(BaseCommand):
    help = (
        'BUG #013 Phase B guarded rollback: restore unmodified transitioned cycles from a '
        'verified pre-transition JSON backup while preserving immutable transition and rollback ledgers.'
    )

    CONFIRMATION_TOKEN = 'BUG013-ROLLBACK-TRANSITION'

    def add_arguments(self, parser):
        parser.add_argument(
            '--backup-file',
            type=Path,
            required=True,
            help='Path to the verified JSON backup produced by transition_legacy_design_approvals.',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Commit targeted rollback restoration. Defaults to read-only dry-run mode.',
        )
        parser.add_argument(
            '--confirm-token',
            type=str,
            default='',
            help=f'Explicit confirmation token required with --apply ({self.CONFIRMATION_TOKEN}).',
        )
        parser.add_argument(
            '--skip-conflicts',
            action='store_true',
            help='Preserve records modified post-transition while rolling back untouched records.',
        )
        parser.add_argument(
            '--actor',
            type=str,
            default='',
            help='Optional username to record on immutable rollback ledger and audit entries.',
        )

    def handle(self, *args, **options):
        backup_file = Path(options['backup_file'])
        is_apply = options['apply']
        confirm_token = options['confirm_token']
        skip_conflicts = options['skip_conflicts']
        actor_username = (options['actor'] or '').strip()

        self.stdout.write(self.style.NOTICE('=== BUG #013 Phase B Legacy Transition Rollback ==='))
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

        report = inspect_or_apply_rollback(
            backup_file=backup_file,
            apply=is_apply,
            skip_conflicts=skip_conflicts,
            actor_user=actor_user,
        )

        self.stdout.write(
            f'Backup execution_id={report["execution_id"]} records={report["backup_records"]} '
            f'restorable={report["restorable_count"]} already_rolled_back={report["already_rolled_back_count"]} '
            f'conflicts={report["conflict_count"]} missing={len(report["missing"])}'
        )
        if report['conflicts']:
            for conflict in report['conflicts']:
                self.stdout.write(
                    f'  [CONFLICT] approval={conflict["approval_id"]} design={conflict["design_image_id"]} '
                    f'reasons={",".join(conflict["reasons"])}'
                )

        if not is_apply:
            if report['conflicts'] and not skip_conflicts:
                self.stdout.write(self.style.WARNING('[DRY-RUN] Conflicts detected; --apply will abort without --skip-conflicts.'))
            else:
                self.stdout.write(self.style.SUCCESS('[DRY-RUN COMPLETE] No database rows were modified.'))
            return

        self.stdout.write(self.style.SUCCESS(
            f'[ROLLBACK SUCCESSFUL] rollback_execution_id={report["rollback_execution_id"]} '
            f'restored={report["restored_count"]} conflicts_preserved={report["conflict_count"]} '
            f'missing={len(report["missing"])} summary={json.dumps({"restored": report["restored_count"], "conflicts": report["conflict_count"]})}'
        ))
