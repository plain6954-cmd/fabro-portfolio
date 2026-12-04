"""BUG #013 Phase B guarded management command: transition unfinished legacy CAD/ED/MD cycles to CAD/PTM."""
import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from management.services.design_workflow_transition import inspect_or_apply_transition


class Command(BaseCommand):
    help = (
        'BUG #013 Phase B guarded transition: convert eligible unfinished legacy CAD/ED/MD '
        'design approval cycles to mandatory CAD/PTM while preserving all historical evidence.'
    )

    CONFIRMATION_TOKEN = 'BUG013-TRANSITION-CAD-PTM'

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Commit the transition to the database. Defaults to read-only dry-run mode.',
        )
        parser.add_argument(
            '--confirm-token',
            type=str,
            default='',
            help=f'Explicit confirmation token required with --apply ({self.CONFIRMATION_TOKEN}).',
        )
        parser.add_argument(
            '--backup-file',
            type=Path,
            default=None,
            help='Destination JSON path for the mandatory SHA-256 verified pre-transition backup.',
        )
        parser.add_argument(
            '--actor',
            type=str,
            default='',
            help='Optional username to record on transition audit entries.',
        )
        parser.add_argument(
            '--skip-flagged',
            action='store_true',
            help='Allow --apply when inconsistent records are flagged (flagged rows remain untouched).',
        )
        parser.add_argument(
            '--no-notify',
            action='store_true',
            help='Skip creating batch notifications on --apply.',
        )

    def handle(self, *args, **options):
        is_apply = options['apply']
        confirm_token = options['confirm_token']
        backup_file = options['backup_file']
        actor_username = (options['actor'] or '').strip()
        skip_flagged = options['skip_flagged']
        no_notify = options['no_notify']

        self.stdout.write(self.style.NOTICE('=== BUG #013 Phase B Legacy Approval Workflow Transition ==='))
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

        report = inspect_or_apply_transition(
            apply=is_apply,
            backup_file=backup_file,
            actor_user=actor_user,
            skip_flagged=skip_flagged,
            send_notifications=not no_notify,
        )

        counts = report['counts']
        self.stdout.write(
            f'Total cycles inspected: {report["total_cycles"]} '
            f'(latest={report["latest_cycles"]}, older={report["older_cycles"]}, '
            f'unsubmitted_pending_images={report["unsubmitted_pending_count"]})'
        )
        self.stdout.write(f'Durable apply marker present: {report["marker_present"]}')
        self.stdout.write(f'Aggregate counts: {json.dumps(counts, sort_keys=True)}')

        if report['flagged']:
            self.stdout.write(self.style.WARNING(f'Flagged inconsistent records ({len(report["flagged"])}):'))
            for row in report['flagged']:
                self.stdout.write(
                    f'  [FLAGGED] approval={row["approval_id"]} design={row["design_image_id"]} '
                    f'cycle={row["cycle"]} title={row["title"]!r} '
                    f'state=({row["status"]}|cad={row["cad_status"]},ptm={row["ptm_status"]},'
                    f'ed={row["ed_status"]},md={row["md_status"]},img={row["image_approval_status"]}) '
                    f'reasons={",".join(row["reasons"])}'
                )

        if report['items']:
            self.stdout.write(f'Per-record transition plan ({len(report["items"])}):')
            for item in report['items']:
                b, a = item['before'], item['after']
                flags = []
                if item['reopened']:
                    flags.append('REOPENED_ED_MD_REJECTION')
                if item['preserved_cad_rejection']:
                    flags.append('PRESERVED_CAD_REJECTION')
                if item['cad_converted_from_skip']:
                    flags.append('CAD_SKIP_CONVERTED_TO_PENDING')
                tag = f' [{" ".join(flags)}]' if flags else ''
                self.stdout.write(
                    f'  design={item["design_image_id"]} approval={item["approval_id"]} '
                    f'cycle={item["cycle"]} title={item["title"]!r}: '
                    f'{b["status"]}(cad={b["cad"]},ed={b["ed"]},md={b["md"]},ptm={b["ptm"]}) '
                    f'-> {a["status"]}(cad={a["cad"]},ptm={a["ptm"]},ed={a["ed"]},md={a["md"]}){tag}'
                )

        if not is_apply:
            if report['marker_present']:
                self.stdout.write(self.style.WARNING('[DRY-RUN] Active transition marker exists; --apply will refuse duplicate execution.'))
            else:
                self.stdout.write(self.style.SUCCESS('[DRY-RUN COMPLETE] No database rows or files were modified.'))
            return

        self.stdout.write(self.style.SUCCESS(
            f'[APPLY SUCCESSFUL] execution_id={report["execution_id"]} '
            f'transitioned={report["transitioned_count"]} '
            f'backup={report["backup_file"]} sha256={report["backup_sha256"][:16]} '
            f'notifications={json.dumps(report["notifications"], sort_keys=True)}'
        ))
