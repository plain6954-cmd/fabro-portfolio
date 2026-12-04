"""Phase B guarded transition, conflict-checked rollback, and batch notification services."""
from collections import Counter
from datetime import datetime, timezone as dt_timezone
import hashlib
import json
import os
from pathlib import Path
import uuid

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.models import Max, Q
from django.utils import timezone
from django.utils.translation import gettext as _

from management.models import (
    ActivityLog,
    ApprovalRoles,
    DesignReviewVoiceNote,
    DesignWorkflowTransition,
    DesignWorkflowTransitionRollback,
    Notification,
    PatternDesignApproval,
    PatternDesignImage,
)
from management.services.activity_permissions import granted
from management.services.cache_versions import bump_cache_version
from management.services.design_approvals import get_approvers_for_role
from management.services.design_status import can_view_status
from management.services.push_notifications import send_push_on_commit
from management.services.workflow import can_user_view_approvals

ADVISORY_LOCK_KEY = 80013001
MARKER_OBJECT_TYPE = 'SystemDataCorrection'
APPLY_MARKER_ACTION = 'bug013_legacy_approvals_transitioned'
ROLLBACK_MARKER_ACTION = 'bug013_legacy_approvals_rolled_back'

VALID_STAGE_STATUSES = frozenset({'pending', 'approved', 'rejected', 'skipped_uploader', 'not_required'})
VALID_OVERALL_STATUSES = frozenset({'pending', 'partially_approved', 'approved', 'rejected'})


def records_sha256(payload):
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')
    return hashlib.sha256(canonical).hexdigest()


def _dt_iso(value):
    return value.isoformat() if value else None


def _user_display_name(user):
    if not user:
        return ''
    return (user.get_full_name() or user.username or '')[:255]


def _acquire_command_lock():
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [ADVISORY_LOCK_KEY])
    elif connection.vendor == 'sqlite':
        ActivityLog.objects.filter(pk=-1).update(action='lock')


def _voice_snapshot_for_approval(approval):
    notes = sorted(approval.voice_notes.all(), key=lambda note: (note.stage, note.pk))
    return [
        {
            'id': note.pk,
            'stage': note.stage,
            'reviewer_id': note.reviewer_id,
            'reviewer_name': note.reviewer_name,
            'duration_ms': note.duration_ms,
            'file': note.file.name if note.file else '',
            'created_at': _dt_iso(note.created_at),
        }
        for note in notes
    ]


def _state_snapshot(approval, image, voice_snapshot, max_cycle):
    return {
        'approval_id': approval.pk,
        'design_image_id': image.pk,
        'cycle': approval.cycle,
        'max_cycle': max_cycle,
        'status': approval.status,
        'cad_status': approval.cad_status,
        'cad_reviewer_id': approval.cad_reviewer_id,
        'cad_decided_at': _dt_iso(approval.cad_decided_at),
        'cad_comment': approval.cad_comment or '',
        'cad_change_type': approval.cad_change_type or '',
        'ptm_status': approval.ptm_status,
        'ptm_reviewer_id': approval.ptm_reviewer_id,
        'ptm_decided_at': _dt_iso(approval.ptm_decided_at),
        'ptm_comment': approval.ptm_comment or '',
        'ptm_change_type': approval.ptm_change_type or '',
        'ed_status': approval.ed_status,
        'ed_reviewer_id': approval.ed_reviewer_id,
        'ed_decided_at': _dt_iso(approval.ed_decided_at),
        'ed_comment': approval.ed_comment or '',
        'ed_change_type': approval.ed_change_type or '',
        'md_status': approval.md_status,
        'md_reviewer_id': approval.md_reviewer_id,
        'md_decided_at': _dt_iso(approval.md_decided_at),
        'md_comment': approval.md_comment or '',
        'md_change_type': approval.md_change_type or '',
        'image_approval_status': image.approval_status,
        'image_title': image.title or '',
        'image_name': image.image.name if image.image else '',
        'image_file_size': image.file_size,
        'thumbnail_name': image.thumbnail.name if image.thumbnail else '',
        'image_is_deleted': bool(image.is_deleted),
        'image_deleted_at': _dt_iso(image.deleted_at),
        'image_deleted_by_id': image.deleted_by_id,
        'image_approved_by_id': image.approved_by_id,
        'image_approved_at': _dt_iso(image.approved_at),
        'image_rejected_by_id': image.rejected_by_id,
        'image_rejected_at': _dt_iso(image.rejected_at),
        'image_rejection_reason': image.rejection_reason or '',
        'voice_notes': voice_snapshot,
    }


def detect_inconsistencies(approval, image):
    reasons = []
    if approval.status not in VALID_OVERALL_STATUSES:
        reasons.append(f'unexpected_approval_status:{approval.status}')
    if image.approval_status not in ('pending', 'approved', 'rejected'):
        reasons.append(f'unexpected_image_status:{image.approval_status}')
    for stage in ('cad', 'ptm', 'ed', 'md'):
        st = getattr(approval, f'{stage}_status')
        if st not in VALID_STAGE_STATUSES:
            reasons.append(f'unexpected_{stage}_status:{st}')
    if approval.cad_status == 'not_required':
        reasons.append('cad_status_not_required')
    if not image.image or not image.image.name:
        reasons.append('missing_design_file')
    if approval.ptm_status != 'not_required' and (approval.ed_status != 'not_required' or approval.md_status != 'not_required'):
        reasons.append('mixed_ptm_and_ed_md_active_stages')

    if (approval.status == 'approved') != (image.approval_status == 'approved'):
        reasons.append(f'outcome_mismatch:approval={approval.status},image={image.approval_status}')
    elif (approval.status == 'rejected') != (image.approval_status == 'rejected'):
        reasons.append(f'outcome_mismatch:approval={approval.status},image={image.approval_status}')

    active = [getattr(approval, f'{s}_status') for s in ('cad', 'ptm', 'ed', 'md') if getattr(approval, f'{s}_status') != 'not_required']
    if approval.status == 'approved':
        if any(st in ('pending', 'rejected') for st in active) or not any(st in ('approved', PatternDesignApproval.SKIPPED_UPLOADER) for st in active):
            reasons.append('approved_with_pending_or_rejected_stage')
    elif approval.status == 'rejected':
        if 'rejected' not in active:
            reasons.append('rejected_without_rejected_stage')
    elif approval.status in ('pending', 'partially_approved'):
        if 'rejected' in active:
            reasons.append('pending_with_rejected_stage')
        if approval.status == 'pending' and 'approved' in active:
            reasons.append('pending_with_approved_stage')
    return reasons


def compute_transition_plan(approval, image, latest_cycle, has_active_transition):
    if approval.cycle < latest_cycle:
        return {'category': 'skipped_older_cycle', 'reasons': []}
    if image.is_deleted or image.is_reference:
        return {'category': 'skipped_deleted_or_reference', 'reasons': []}
    if has_active_transition:
        return {'category': 'skipped_already_transitioned', 'reasons': []}

    inconsistencies = detect_inconsistencies(approval, image)
    if inconsistencies:
        return {'category': 'flagged_inconsistent', 'reasons': inconsistencies}

    if approval.status == 'approved' and image.approval_status == 'approved':
        return {'category': 'skipped_already_approved', 'reasons': []}

    if approval.ptm_status != 'not_required' and approval.ed_status == 'not_required' and approval.md_status == 'not_required':
        return {'category': 'skipped_already_cad_ptm', 'reasons': []}

    cad_converted_from_skip = approval.cad_status == PatternDesignApproval.SKIPPED_UPLOADER
    new_cad_status = 'pending' if cad_converted_from_skip else approval.cad_status
    new_ptm_status = 'pending'
    new_ed_status = 'not_required'
    new_md_status = 'not_required'
    preserved_cad_rejection = new_cad_status == 'rejected'
    reopened = (not preserved_cad_rejection) and (approval.ed_status == 'rejected' or approval.md_status == 'rejected')

    if preserved_cad_rejection:
        new_status = 'rejected'
        new_img_status = 'rejected'
        new_rej_by = approval.cad_reviewer or image.rejected_by
        new_rej_at = approval.cad_decided_at or image.rejected_at
        new_rej_reason = approval.cad_comment or ''
    elif new_cad_status == 'approved':
        new_status = 'partially_approved'
        new_img_status = 'pending'
        new_rej_by = None
        new_rej_at = None
        new_rej_reason = ''
    else:
        new_status = 'pending'
        new_img_status = 'pending'
        new_rej_by = None
        new_rej_at = None
        new_rej_reason = ''

    return {
        'category': 'eligible_transition',
        'reasons': [],
        'cad_converted_from_skip': cad_converted_from_skip,
        'reopened_from_legacy_rejection': reopened,
        'preserved_cad_rejection': preserved_cad_rejection,
        'new_cad_status': new_cad_status,
        'new_ptm_status': new_ptm_status,
        'new_ed_status': new_ed_status,
        'new_md_status': new_md_status,
        'new_status': new_status,
        'new_img_status': new_img_status,
        'new_rej_by': new_rej_by,
        'new_rej_at': new_rej_at,
        'new_rej_reason': new_rej_reason,
    }


def _backup_record(approval, image, voice_snapshot, max_cycle):
    snap = _state_snapshot(approval, image, voice_snapshot, max_cycle)
    snap['designer_id'] = approval.designer_id
    snap['cad_reviewer_username'] = approval.cad_reviewer.username if approval.cad_reviewer else ''
    snap['ed_reviewer_username'] = approval.ed_reviewer.username if approval.ed_reviewer else ''
    snap['md_reviewer_username'] = approval.md_reviewer.username if approval.md_reviewer else ''
    return snap


def _write_and_verify_backup(backup_file, payload, expected_records, expected_digest):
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
        raise CommandError(f'Failed to write and verify backup file {backup_file}: {exc}') from exc

    loaded_records = loaded.get('records')
    if not isinstance(loaded_records, list) or len(loaded_records) != len(expected_records):
        raise CommandError(f'Backup record-count verification failed in {backup_file}.')
    if loaded.get('sha256') != expected_digest or records_sha256(loaded_records) != expected_digest:
        raise CommandError(f'Backup SHA-256 verification failed in {backup_file}.')
    if records_sha256(loaded_records) != records_sha256(expected_records):
        raise CommandError(f'Backup payload mismatch in {backup_file}.')


def _accessible_reviewer_destination(user, images):
    from management.views import _can_user_access_designer_approvals, _visible_design_images_qs

    if not user or not user.is_authenticated or not user.is_active:
        return None, None
    if not (granted(user, 'design_approval.view') and any(granted(user, f'design_approval.{a}') for a in ('approve', 'reject'))):
        return None, None
    if not _can_user_access_designer_approvals(user):
        return None, None

    if len(images) == 1:
        visible = _visible_design_images_qs(user, PatternDesignImage.objects.filter(pk=images[0].pk))
        if visible.exists():
            return f'/design-approvals/{images[0].pk}/', images[0]

    if can_user_view_approvals(user) and granted(user, 'approvals.workspace') and granted(user, 'design_approval.view'):
        return '/approvals/?stage=designer&status=my_pending', None

    for image in images:
        if _visible_design_images_qs(user, PatternDesignImage.objects.filter(pk=image.pk)).exists():
            return f'/design-approvals/{image.pk}/', image

    if can_view_status(user):
        return '/car-details/?subwindow=3d-status', None
    return None, None


def _accessible_designer_destination(designer, images):
    from management.views import _can_user_access_designer_approvals, _visible_design_images_qs

    if not designer or not designer.is_authenticated or not designer.is_active:
        return None, None
    if len(images) == 1 and granted(designer, 'design_approval.view') and _can_user_access_designer_approvals(designer):
        if _visible_design_images_qs(designer, PatternDesignImage.objects.filter(pk=images[0].pk)).exists():
            return f'/design-approvals/{images[0].pk}/', images[0]
    if can_user_view_approvals(designer) and granted(designer, 'approvals.workspace') and granted(designer, 'design_approval.view') and _can_user_access_designer_approvals(designer):
        return '/approvals/?stage=designer&status=active', None
    if can_view_status(designer):
        return '/car-details/?subwindow=3d-status', None
    return '/notifications/', None


def _dispatch_transition_notifications(*, cad_pending_images, ptm_pending_images, reopened_images, execution_id):
    cad_notified = 0
    ptm_notified = 0
    designer_notified = 0
    seen_notifications = set()

    if cad_pending_images:
        count = len(cad_pending_images)
        tag = f'bug013-transition-cad-{execution_id[:12]}'
        for reviewer in get_approvers_for_role(ApprovalRoles.CAD):
            if (reviewer.pk, tag) in seen_notifications:
                continue
            dest_url, dest_image = _accessible_reviewer_destination(reviewer, cad_pending_images)
            if not dest_url:
                continue
            seen_notifications.add((reviewer.pk, tag))
            title = _('CAD Design Review Required')
            msg = (
                _('1 transitioned design requires your CAD review.')
                if count == 1 else
                _('%(count)s transitioned designs now require your CAD review.') % {'count': count}
            )
            Notification.objects.create(
                recipient=reviewer,
                design_image=dest_image,
                title=title,
                message=msg,
                notification_type='design_approval',
            )
            send_push_on_commit(
                user=reviewer,
                title=title,
                body=_('3D design approval requests require your CAD review.'),
                url=dest_url,
                tag=tag,
            )
            cad_notified += 1

    if ptm_pending_images:
        count = len(ptm_pending_images)
        tag = f'bug013-transition-ptm-{execution_id[:12]}'
        for reviewer in get_approvers_for_role(ApprovalRoles.PTM):
            if (reviewer.pk, tag) in seen_notifications:
                continue
            dest_url, dest_image = _accessible_reviewer_destination(reviewer, ptm_pending_images)
            if not dest_url:
                continue
            seen_notifications.add((reviewer.pk, tag))
            title = _('PTM Design Review Required')
            msg = (
                _('1 design workflow transitioned to CAD/PTM and now requires your PTM approval.')
                if count == 1 else
                _('%(count)s design workflows transitioned to CAD/PTM and now require your PTM approval.') % {'count': count}
            )
            Notification.objects.create(
                recipient=reviewer,
                design_image=dest_image,
                title=title,
                message=msg,
                notification_type='design_approval',
            )
            send_push_on_commit(
                user=reviewer,
                title=title,
                body=_('3D design approval requests require your PTM review.'),
                url=dest_url,
                tag=tag,
            )
            ptm_notified += 1

    by_designer = {}
    for image in reopened_images:
        designer = image.uploaded_by
        if designer and designer.is_active:
            by_designer.setdefault(designer.pk, (designer, []))[1].append(image)

    for designer, images in by_designer.values():
        dest_url, dest_image = _accessible_designer_destination(designer, images)
        if not dest_url:
            continue
        count = len(images)
        Notification.objects.create(
            recipient=designer,
            design_image=dest_image,
            title=_('Design Review Reopened Under CAD/PTM'),
            message=(
                _('1 design previously rejected only by ED/MD was reopened for mandatory CAD/PTM review.')
                if count == 1 else
                _('%(count)s designs previously rejected only by ED/MD were reopened for mandatory CAD/PTM review.') % {'count': count}
            ),
            notification_type='design_approval',
        )
        designer_notified += 1

    return {'cad': cad_notified, 'ptm': ptm_notified, 'designers': designer_notified}


def inspect_or_apply_transition(*, apply=False, backup_file=None, actor_user=None, skip_flagged=False, send_notifications=True):
    """Inspect all approval cycles or atomically transition eligible legacy unfinished cycles."""
    now = timezone.now()
    execution_id = uuid.uuid4().hex

    def _run_inspection(locked=False):
        if locked:
            _acquire_command_lock()
            list(PatternDesignImage.objects.select_for_update(of=('self',)).order_by('pk').values_list('pk', flat=True))
            approvals = list(
                PatternDesignApproval.objects.select_for_update(of=('self',))
                .select_related('design_image', 'design_image__uploaded_by', 'design_image__approved_by', 'design_image__rejected_by',
                                'cad_reviewer', 'ptm_reviewer', 'ed_reviewer', 'md_reviewer')
                .prefetch_related('voice_notes', 'workflow_transitions__rollback_record')
                .order_by('design_image_id', 'pk')
            )
        else:
            approvals = list(
                PatternDesignApproval.objects
                .select_related('design_image', 'design_image__uploaded_by', 'design_image__approved_by', 'design_image__rejected_by',
                                'cad_reviewer', 'ptm_reviewer', 'ed_reviewer', 'md_reviewer')
                .prefetch_related('voice_notes', 'workflow_transitions__rollback_record')
                .order_by('design_image_id', 'pk')
            )

        max_cycle_by_img = {}
        for row in approvals:
            prev = max_cycle_by_img.get(row.design_image_id, 0)
            if row.cycle > prev:
                max_cycle_by_img[row.design_image_id] = row.cycle

        last_apply = ActivityLog.objects.filter(object_type=MARKER_OBJECT_TYPE, action=APPLY_MARKER_ACTION).order_by('-pk').first()
        last_rollback = ActivityLog.objects.filter(object_type=MARKER_OBJECT_TYPE, action=ROLLBACK_MARKER_ACTION).order_by('-pk').first()
        marker_present = bool(
            last_apply and (
                last_rollback is None
                or last_rollback.pk < last_apply.pk
                or DesignWorkflowTransition.objects.filter(rollback_record__isnull=True).exists()
            )
        )
        unsubmitted_pending_count = PatternDesignImage.objects.filter(
            is_deleted=False, is_reference=False, approval_status='pending', approval_requests__isnull=True,
        ).count()

        counts = Counter()
        items = []
        flagged = []
        eligible_rows = []
        for row in approvals:
            image = row.design_image
            latest_cycle = max_cycle_by_img.get(row.design_image_id, row.cycle)
            has_active = any(not tr.is_rolled_back for tr in row.workflow_transitions.all())
            plan = compute_transition_plan(row, image, latest_cycle, has_active)
            cat = plan['category']
            counts[cat] += 1
            if cat == 'flagged_inconsistent':
                flagged.append({
                    'approval_id': row.pk,
                    'design_image_id': image.pk,
                    'cycle': row.cycle,
                    'title': image.title or str(image.pk),
                    'status': row.status,
                    'image_approval_status': image.approval_status,
                    'cad_status': row.cad_status,
                    'ptm_status': row.ptm_status,
                    'ed_status': row.ed_status,
                    'md_status': row.md_status,
                    'reasons': plan['reasons'],
                })
            elif cat == 'eligible_transition':
                if plan['reopened_from_legacy_rejection']:
                    counts['reopened_from_legacy_rejection'] += 1
                if plan['preserved_cad_rejection']:
                    counts['preserved_cad_rejection'] += 1
                if plan['cad_converted_from_skip']:
                    counts['cad_converted_from_skip'] += 1
                eligible_rows.append((row, image, plan, latest_cycle))
                items.append({
                    'approval_id': row.pk,
                    'design_image_id': image.pk,
                    'cycle': row.cycle,
                    'title': image.title or str(image.pk),
                    'before': {
                        'status': row.status, 'cad': row.cad_status, 'ptm': row.ptm_status,
                        'ed': row.ed_status, 'md': row.md_status, 'image_status': image.approval_status,
                    },
                    'after': {
                        'status': plan['new_status'], 'cad': plan['new_cad_status'], 'ptm': plan['new_ptm_status'],
                        'ed': plan['new_ed_status'], 'md': plan['new_md_status'], 'image_status': plan['new_img_status'],
                    },
                    'reopened': plan['reopened_from_legacy_rejection'],
                    'preserved_cad_rejection': plan['preserved_cad_rejection'],
                    'cad_converted_from_skip': plan['cad_converted_from_skip'],
                })

        return {
            'total_cycles': len(approvals),
            'latest_cycles': sum(1 for row in approvals if row.cycle == max_cycle_by_img.get(row.design_image_id)),
            'older_cycles': counts['skipped_older_cycle'],
            'marker_present': marker_present,
            'unsubmitted_pending_count': unsubmitted_pending_count,
            'counts': dict(counts),
            'flagged': flagged,
            'items': items,
            'eligible_rows': eligible_rows,
        }

    if not apply:
        report = _run_inspection(locked=False)
        report.pop('eligible_rows', None)
        return report

    if backup_file is None:
        stamp = datetime.now(dt_timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        backup_file = Path(f'backup_bug013_legacy_approvals_{stamp}.json')
    backup_file = Path(backup_file)
    if backup_file.exists():
        raise CommandError(f'Backup file already exists (refusing to overwrite): {backup_file}')

    with transaction.atomic():
        report = _run_inspection(locked=True)
        eligible_rows = report.pop('eligible_rows')

        if report['marker_present']:
            raise CommandError(
                'BUG #013 Phase B legacy approval transition has already been applied; '
                'refusing duplicate execution.'
            )
        if report['flagged'] and not skip_flagged:
            preview = '; '.join(f"approval={f['approval_id']}({','.join(f['reasons'])})" for f in report['flagged'][:10])
            raise CommandError(
                f'Transition aborted: {len(report["flagged"])} inconsistent record(s) flagged ({preview}). '
                f'Review before applying or pass --skip-flagged.'
            )

        backup_records = []
        locked_snapshots = []
        for approval, image, plan, max_cycle in eligible_rows:
            voice_snap = _voice_snapshot_for_approval(approval)
            rec = _backup_record(approval, image, voice_snap, max_cycle)
            backup_records.append(rec)
            locked_snapshots.append((approval, image, plan, max_cycle, voice_snap))

        backup_digest = records_sha256(backup_records)
        backup_payload = {
            'bug': 'BUG-013-PHASE-B',
            'execution_id': execution_id,
            'database_vendor': connection.vendor,
            'database_name': str(connection.settings_dict.get('NAME') or ''),
            'created_at_utc': datetime.now(dt_timezone.utc).isoformat(),
            'total_eligible': len(backup_records),
            'sha256': backup_digest,
            'records': backup_records,
        }
        _write_and_verify_backup(backup_file, backup_payload, backup_records, backup_digest)

        cad_pending_images = []
        ptm_pending_images = []
        reopened_images = []

        for approval, image, plan, max_cycle, voice_snap in locked_snapshots:
            pre_snap = _state_snapshot(approval, image, voice_snap, max_cycle)
            pre_sha = records_sha256(pre_snap)

            # Capture pre-transition immutable state before mutating live cycle.
            transition_kwargs = dict(
                approval=approval,
                design_image=image,
                cycle=approval.cycle,
                execution_id=execution_id,
                transitioned_by=actor_user,
                transitioned_by_username=actor_user.username if actor_user else '',
                transitioned_at=now,
                source_workflow='cad_ed_md',
                target_workflow='cad_ptm',
                reopened_from_legacy_rejection=plan['reopened_from_legacy_rejection'],
                previous_status=approval.status,
                previous_image_approval_status=image.approval_status,
                previous_image_title=image.title or '',
                previous_image_name=image.image.name if image.image else '',
                previous_image_file_size=image.file_size,
                previous_thumbnail_name=image.thumbnail.name if image.thumbnail else '',
                previous_image_approved_by=image.approved_by,
                previous_image_approved_at=image.approved_at,
                previous_image_rejected_by=image.rejected_by,
                previous_image_rejected_at=image.rejected_at,
                previous_image_rejection_reason=image.rejection_reason or '',
                previous_cad_status=approval.cad_status,
                previous_cad_reviewer=approval.cad_reviewer,
                previous_cad_reviewer_name=_user_display_name(approval.cad_reviewer),
                previous_cad_decided_at=approval.cad_decided_at,
                previous_cad_comment=approval.cad_comment or '',
                previous_cad_change_type=approval.cad_change_type or '',
                previous_ptm_status=approval.ptm_status,
                previous_ptm_reviewer=approval.ptm_reviewer,
                previous_ptm_decided_at=approval.ptm_decided_at,
                previous_ptm_comment=approval.ptm_comment or '',
                previous_ptm_change_type=approval.ptm_change_type or '',
                previous_ed_status=approval.ed_status,
                previous_ed_reviewer=approval.ed_reviewer,
                previous_ed_reviewer_name=_user_display_name(approval.ed_reviewer),
                previous_ed_decided_at=approval.ed_decided_at,
                previous_ed_comment=approval.ed_comment or '',
                previous_ed_change_type=approval.ed_change_type or '',
                previous_md_status=approval.md_status,
                previous_md_reviewer=approval.md_reviewer,
                previous_md_reviewer_name=_user_display_name(approval.md_reviewer),
                previous_md_decided_at=approval.md_decided_at,
                previous_md_comment=approval.md_comment or '',
                previous_md_change_type=approval.md_change_type or '',
                voice_notes_snapshot=voice_snap,
                pre_snapshot_sha256=pre_sha,
            )

            if plan['cad_converted_from_skip']:
                approval.cad_status = 'pending'
                approval.cad_reviewer = None
                approval.cad_decided_at = None
                approval.cad_comment = ''
                approval.cad_change_type = ''
            approval.ptm_status = plan['new_ptm_status']
            approval.ptm_reviewer = None
            approval.ptm_decided_at = None
            approval.ptm_comment = ''
            approval.ptm_change_type = ''
            approval.ed_status = plan['new_ed_status']
            approval.md_status = plan['new_md_status']
            approval.status = plan['new_status']
            approval.save(update_fields=[
                'cad_status', 'cad_reviewer', 'cad_decided_at', 'cad_comment', 'cad_change_type',
                'ptm_status', 'ptm_reviewer', 'ptm_decided_at', 'ptm_comment', 'ptm_change_type',
                'ed_status', 'md_status', 'status', 'updated_at',
            ])

            image.approval_status = plan['new_img_status']
            image.rejected_by = plan['new_rej_by']
            image.rejected_at = plan['new_rej_at']
            image.rejection_reason = plan['new_rej_reason']
            image.save(update_fields=['approval_status', 'rejected_by', 'rejected_at', 'rejection_reason'])

            post_snap = _state_snapshot(approval, image, voice_snap, max_cycle)
            transition_kwargs['post_snapshot_sha256'] = records_sha256(post_snap)
            DesignWorkflowTransition.objects.create(**transition_kwargs)

            if approval.cad_status == 'pending' and approval.status in ('pending', 'partially_approved'):
                cad_pending_images.append(image)
            if approval.ptm_status == 'pending' and approval.status in ('pending', 'partially_approved'):
                ptm_pending_images.append(image)
            if plan['reopened_from_legacy_rejection']:
                reopened_images.append(image)

        # Post-update verification inside the transaction.
        created_count = DesignWorkflowTransition.objects.filter(execution_id=execution_id, rollback_record__isnull=True).count()
        if created_count != len(locked_snapshots):
            raise CommandError(
                f'Post-transition verification failed: expected {len(locked_snapshots)} transition records, got {created_count}.'
            )

        notif_counts = {'cad': 0, 'ptm': 0, 'designers': 0}
        if send_notifications:
            notif_counts = _dispatch_transition_notifications(
                cad_pending_images=cad_pending_images,
                ptm_pending_images=ptm_pending_images,
                reopened_images=reopened_images,
                execution_id=execution_id,
            )

        summary_name = (
            f'exec={execution_id[:12]};transitioned={created_count};'
            f'reopened={len(reopened_images)};cad_rej={report["counts"].get("preserved_cad_rejection", 0)};'
            f'flagged={len(report["flagged"])};sha256={backup_digest[:16]}'
        )[:255]
        ActivityLog.objects.create(
            user=actor_user,
            action=APPLY_MARKER_ACTION,
            object_type=MARKER_OBJECT_TYPE,
            object_name=summary_name,
        )
        transaction.on_commit(bump_cache_version)

    report['execution_id'] = execution_id
    report['backup_file'] = str(backup_file)
    report['backup_sha256'] = backup_digest
    report['transitioned_count'] = len(locked_snapshots)
    report['notifications'] = notif_counts
    return report


def _rollback_conflict_reasons(transition, approval, image, current_voice_snap, current_max_cycle):
    current_snap = _state_snapshot(approval, image, current_voice_snap, current_max_cycle)
    if records_sha256(current_snap) == transition.post_snapshot_sha256:
        return []
    reasons = []
    expected_cad_status = 'pending' if transition.previous_cad_status == PatternDesignApproval.SKIPPED_UPLOADER else transition.previous_cad_status
    if approval.cad_status != expected_cad_status:
        reasons.append(f'cad_status:{expected_cad_status}->{approval.cad_status}')
    if approval.ptm_status != 'pending' or approval.ptm_reviewer_id is not None or approval.ptm_decided_at is not None:
        reasons.append(f'ptm_activity:{approval.ptm_status}')
    if approval.ed_status != 'not_required' or approval.md_status != 'not_required':
        reasons.append(f'ed_md_modified:ed={approval.ed_status},md={approval.md_status}')
    if current_max_cycle != transition.cycle:
        reasons.append(f'new_cycle_created:max_cycle={current_max_cycle}')
    if image.is_deleted:
        reasons.append('image_deleted_post_transition')
    if (image.image.name if image.image else '') != transition.previous_image_name or image.file_size != transition.previous_image_file_size:
        reasons.append('image_asset_modified')
    if current_voice_snap != transition.voice_notes_snapshot:
        reasons.append('voice_notes_modified')
    if approval.reset_audits.filter(reset_at__gte=transition.transitioned_at).exists():
        reasons.append('admin_approval_reset_post_transition')
    if not reasons:
        reasons.append('post_transition_metadata_drift')
    return reasons


def inspect_or_apply_rollback(*, backup_file, apply=False, skip_conflicts=False, actor_user=None):
    """Verify backup integrity, detect all post-transition conflicts, and atomically restore eligible rows."""
    backup_file = Path(backup_file)
    if not backup_file.is_file():
        raise CommandError(f'Backup file does not exist: {backup_file}')
    try:
        with backup_file.open('r', encoding='utf-8') as f:
            payload = json.load(f)
    except Exception as exc:
        raise CommandError(f'Failed to parse backup file {backup_file}: {exc}') from exc

    if payload.get('bug') != 'BUG-013-PHASE-B' or not isinstance(payload.get('records'), list) or not payload.get('sha256'):
        raise CommandError(f'Invalid BUG #013 Phase B backup structure in {backup_file}.')
    records = payload['records']
    expected_digest = payload['sha256']
    if records_sha256(records) != expected_digest:
        raise CommandError(f'Backup integrity check failed: SHA-256 mismatch in {backup_file}.')

    db_vendor = payload.get('database_vendor')
    db_name = payload.get('database_name')
    if db_vendor and db_vendor != connection.vendor:
        raise CommandError(f'Backup database vendor mismatch: backup={db_vendor}, current={connection.vendor}.')
    current_db_name = str(connection.settings_dict.get('NAME') or '')
    if db_name and db_name != current_db_name:
        raise CommandError(f'Backup database mismatch: backup={db_name}, current={current_db_name}.')

    exec_id = (payload.get('execution_id') or '').strip()
    if not exec_id:
        raise CommandError(f'Backup missing execution_id in {backup_file}.')

    rollback_exec_id = uuid.uuid4().hex
    now = timezone.now()

    with transaction.atomic():
        if apply:
            _acquire_command_lock()
            list(PatternDesignImage.objects.select_for_update(of=('self',)).order_by('pk').values_list('pk', flat=True))
            transitions_qs = DesignWorkflowTransition.objects.select_related('approval', 'design_image')
            approvals_qs = PatternDesignApproval.objects.select_for_update(of=('self',)).select_related('design_image').prefetch_related('voice_notes').order_by('design_image_id', 'pk')
        else:
            transitions_qs = DesignWorkflowTransition.objects.select_related('approval', 'design_image')
            approvals_qs = PatternDesignApproval.objects.prefetch_related('voice_notes').order_by('design_image_id', 'pk')

        all_approvals = {row.pk: row for row in approvals_qs}
        max_cycle_by_img = {}
        for row in all_approvals.values():
            max_cycle_by_img[row.design_image_id] = max(max_cycle_by_img.get(row.design_image_id, 0), row.cycle)

        transitions = list(transitions_qs.filter(execution_id=exec_id).select_related('rollback_record'))
        by_approval_id = {tr.approval_id: tr for tr in transitions}

        to_restore = []
        conflicts = []
        already_rolled_back = []
        missing = []

        for rec in records:
            appr_id = rec.get('approval_id')
            tr = by_approval_id.get(appr_id)
            approval = all_approvals.get(appr_id)
            if not tr or not approval:
                missing.append(appr_id)
                continue
            if tr.is_rolled_back:
                already_rolled_back.append(appr_id)
                continue
            image = approval.design_image
            current_voice = _voice_snapshot_for_approval(approval)
            max_cycle = max_cycle_by_img.get(image.pk, approval.cycle)
            reasons = _rollback_conflict_reasons(tr, approval, image, current_voice, max_cycle)
            if reasons:
                conflicts.append({'approval_id': appr_id, 'design_image_id': image.pk, 'reasons': reasons})
            else:
                to_restore.append((tr, approval, image))

        if conflicts and not skip_conflicts:
            preview = '; '.join(f"approval={c['approval_id']}({','.join(c['reasons'])})" for c in conflicts[:10])
            if apply:
                raise CommandError(
                    f'Rollback aborted: {len(conflicts)} record(s) modified post-transition ({preview}). '
                    f'Pass --skip-conflicts to restore only unmodified records.'
                )

        if not apply:
            transaction.set_rollback(True)
            return {
                'execution_id': exec_id,
                'backup_records': len(records),
                'restorable_count': len(to_restore),
                'already_rolled_back_count': len(already_rolled_back),
                'conflict_count': len(conflicts),
                'conflicts': conflicts,
                'missing': missing,
                'restored_count': 0,
            }

        restored_count = 0
        for tr, approval, image in to_restore:
            approval.status = tr.previous_status
            approval.cad_status = tr.previous_cad_status
            approval.cad_reviewer_id = tr.previous_cad_reviewer_id
            approval.cad_decided_at = tr.previous_cad_decided_at
            approval.cad_comment = tr.previous_cad_comment
            approval.cad_change_type = tr.previous_cad_change_type
            approval.ptm_status = tr.previous_ptm_status
            approval.ptm_reviewer_id = tr.previous_ptm_reviewer_id
            approval.ptm_decided_at = tr.previous_ptm_decided_at
            approval.ptm_comment = tr.previous_ptm_comment
            approval.ptm_change_type = tr.previous_ptm_change_type
            approval.ed_status = tr.previous_ed_status
            approval.md_status = tr.previous_md_status
            approval.save(update_fields=[
                'status', 'cad_status', 'cad_reviewer', 'cad_decided_at', 'cad_comment', 'cad_change_type',
                'ptm_status', 'ptm_reviewer', 'ptm_decided_at', 'ptm_comment', 'ptm_change_type',
                'ed_status', 'md_status', 'updated_at',
            ])

            image.approval_status = tr.previous_image_approval_status
            image.approved_by_id = tr.previous_image_approved_by_id
            image.approved_at = tr.previous_image_approved_at
            image.rejected_by_id = tr.previous_image_rejected_by_id
            image.rejected_at = tr.previous_image_rejected_at
            image.rejection_reason = tr.previous_image_rejection_reason
            image.save(update_fields=[
                'approval_status', 'approved_by', 'approved_at',
                'rejected_by', 'rejected_at', 'rejection_reason',
            ])

            DesignWorkflowTransitionRollback.objects.create(
                transition=tr,
                execution_id=rollback_exec_id,
                rolled_back_by=actor_user,
                rolled_back_by_username=actor_user.username if actor_user else '',
                rolled_back_at=now,
                backup_sha256=expected_digest,
                conflict_mode='skip_conflicts' if skip_conflicts else 'strict',
            )
            restored_count += 1

        summary_name = (
            f'exec={exec_id[:12]};rollback={rollback_exec_id[:12]};restored={restored_count};'
            f'conflicts={len(conflicts)};missing={len(missing)};sha256={expected_digest[:16]}'
        )[:255]
        ActivityLog.objects.create(
            user=actor_user,
            action=ROLLBACK_MARKER_ACTION,
            object_type=MARKER_OBJECT_TYPE,
            object_name=summary_name,
        )
        transaction.on_commit(bump_cache_version)

    return {
        'execution_id': exec_id,
        'rollback_execution_id': rollback_exec_id,
        'backup_records': len(records),
        'restorable_count': len(to_restore),
        'already_rolled_back_count': len(already_rolled_back),
        'conflict_count': len(conflicts),
        'conflicts': conflicts,
        'missing': missing,
        'restored_count': restored_count,
    }


def preserved_transition_stages(approval):
    """Return preserved legacy pre-transition stage snapshots for an approval cycle, if active."""
    tr = getattr(approval, 'active_transition', None) if approval else None
    if not tr:
        return []
    entries = []
    if tr.previous_cad_status == PatternDesignApproval.SKIPPED_UPLOADER:
        entries.append({
            'role': 'CAD',
            'role_key': 'cad',
            'status': tr.previous_cad_status,
            'label': PatternDesignApproval.review_status_label(tr.previous_cad_status),
            'reviewer': tr.previous_cad_reviewer_name or (tr.previous_cad_reviewer.username if tr.previous_cad_reviewer else ''),
            'reviewer_user': tr.previous_cad_reviewer,
            'decided_at': tr.previous_cad_decided_at,
            'comment': tr.previous_cad_comment or '',
            'change_type': tr.previous_cad_change_type or '',
            'legacy_preserved': True,
        })
    for stage in ('ed', 'md'):
        prev_status = getattr(tr, f'previous_{stage}_status')
        if prev_status == 'not_required':
            continue
        reviewer_obj = getattr(tr, f'previous_{stage}_reviewer')
        reviewer_name = getattr(tr, f'previous_{stage}_reviewer_name') or (reviewer_obj.username if reviewer_obj else '')
        entries.append({
            'role': stage.upper(),
            'role_key': stage,
            'status': prev_status,
            'label': PatternDesignApproval.review_status_label(prev_status),
            'reviewer': reviewer_name,
            'reviewer_user': reviewer_obj,
            'decided_at': getattr(tr, f'previous_{stage}_decided_at'),
            'comment': getattr(tr, f'previous_{stage}_comment') or '',
            'change_type': getattr(tr, f'previous_{stage}_change_type') or '',
            'legacy_preserved': True,
        })
    return entries
