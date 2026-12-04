import hashlib
import json
import logging
import os
import uuid
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _

from management.models import (
    ActivityLog,
    ApprovalRoles,
    ChatMessage,
    DesignApprovalResetAudit,
    DesignReviewVoiceNote,
    Notification,
    PatternDesignApproval,
    PatternDesignImage,
    WorkflowRoles,
)
from management.services.push_notifications import send_push_on_commit
from management.services.workflow import is_active_superuser

logger = logging.getLogger(__name__)


def can_admin_review_designs(user):
    """Only an active account explicitly assigned Admin may act for reviewers."""
    profile = getattr(user, 'workflow_profile', None)
    return bool(user and user.is_authenticated and user.is_active
                and profile and profile.role == WorkflowRoles.ADMIN)


def can_admin_reset_design(user, design_image=None):
    """Strictly authorize active Superusers or WorkflowRoles.ADMIN holding design_approval.reset."""
    from management.services.activity_permissions import granted, protected_admin, scoped

    if not protected_admin(user) or not granted(user, 'design_approval.reset'):
        return False
    if design_image is not None:
        if getattr(design_image, 'is_deleted', False) or getattr(design_image, 'is_reference', False):
            return False
        if not scoped(user, 'design', 'view', design_image.uploaded_by_id):
            return False
    return True


def design_review_roles(user):
    if not user or not user.is_authenticated or not user.is_active:
        return ()
    if can_admin_review_designs(user):
        return (ApprovalRoles.CAD, ApprovalRoles.PTM)
    profile = getattr(user, 'workflow_profile', None)
    if (profile and profile.role == WorkflowRoles.APPROVER
            and profile.approval_role in (ApprovalRoles.CAD, ApprovalRoles.PTM, ApprovalRoles.ED, ApprovalRoles.MD)):
        return (profile.approval_role,)
    return ()


def resolve_design_review_role(user, stage=None):
    roles = design_review_roles(user)
    if not roles:
        raise PermissionDenied(_("Only assigned CAD, PTM approvers or Admin may review designs."))
    stage_clean = str(stage or '').strip().lower()
    if can_admin_review_designs(user):
        if stage_clean not in ('cad', 'ptm', 'ed', 'md'):
            raise ValidationError(_("Admin must explicitly select CAD or PTM."))
        return next((role for role in roles if role.lower() == stage_clean), stage_clean.upper())
    role = roles[0]
    if stage_clean and stage_clean != role.lower():
        raise PermissionDenied(_("You cannot review a stage other than your assigned role."))
    return role


def can_user_review_design_stage(user, design_image, stage=None):
    """Return True if user holds reviewer identity permitted to review this image/stage."""
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if getattr(design_image, 'is_deleted', False):
        return False
    if design_image.uploaded_by_id == user.id and can_admin_review_designs(user):
        return False
    try:
        resolve_design_review_role(user, stage)
        return True
    except (PermissionDenied, ValidationError):
        return False


def resolve_authorized_design_review_role(user, design_image, stage=None):
    """Resolve reviewer role while enforcing self-upload restrictions."""
    if not user or not user.is_authenticated or not user.is_active:
        raise PermissionDenied(_("Authentication required."))
    if design_image.uploaded_by_id == user.id and can_admin_review_designs(user):
        raise PermissionDenied(_("Uploader cannot approve or reject their own design via Admin override."))
    return resolve_design_review_role(user, stage)


def get_approvers_for_role(approval_role):
    """
    Find active approver accounts configured for the given review role.
    """
    return list(User.objects.filter(
        is_active=True,
        workflow_profile__role=WorkflowRoles.APPROVER,
        workflow_profile__approval_role=approval_role,
    ).distinct())


def get_latest_approval_request(design_image):
    """
    Retrieve the most recent PatternDesignApproval record for a design image.
    """
    return design_image.approval_requests.order_by('-cycle').first()


def submit_design_for_approval(design_image, designer, is_resubmission=False, comment=''):
    """
    Create or advance an explicit CAD + PTM approval cycle for a PatternDesignImage.
    Every new submission or valid resubmission requires both CAD and PTM approval
    and notifies eligible active CAD and PTM reviewers via in-app and Web Push.
    """
    from management.services.activity_permissions import granted

    stage_defaults = {
        'cad_status': 'pending',
        'ptm_status': 'pending',
        'ed_status': 'not_required',
        'md_status': 'not_required',
    }

    with transaction.atomic():
        # Serialize review-cycle changes on the design row. The caller's copy
        # may be stale after another tab has already resubmitted it.
        design_image = PatternDesignImage.objects.select_for_update().get(pk=design_image.pk)
        if getattr(design_image, 'is_deleted', False):
            raise ValidationError(_("A deleted design file cannot be submitted for approval."))
        if is_resubmission:
            latest = get_latest_approval_request(design_image)
            if not latest or latest.status != 'rejected' or design_image.approval_status != 'rejected':
                raise ValidationError(_("Only a rejected current review can be resubmitted."))
            next_cycle = latest.cycle + 1
            approval = PatternDesignApproval.objects.create(
                design_image=design_image,
                designer=designer,
                cycle=next_cycle,
                status='pending',
                **stage_defaults,
            )
            design_image.approval_status = 'pending'
            design_image.approved_by = None
            design_image.approved_at = None
            design_image.rejected_by = None
            design_image.rejected_at = None
            design_image.rejection_reason = ''
            design_image.save(update_fields=[
                'approval_status', 'approved_by', 'approved_at',
                'rejected_by', 'rejected_at', 'rejection_reason',
            ])
            action_label = 'resubmitted'
        else:
            approval, created = PatternDesignApproval.objects.get_or_create(
                design_image=design_image,
                cycle=1,
                defaults={'designer': designer, 'status': 'pending', **stage_defaults},
            )
            if not created:
                return approval
            design_image.approval_status = 'pending'
            design_image.save(update_fields=['approval_status'])
            action_label = 'submitted'

        ActivityLog.objects.create(
            user=designer,
            action=action_label,
            object_type='Design Image',
            object_name=(design_image.title or str(design_image.id))[:255],
        )

        review_url = f"/design-approvals/{design_image.id}/"
        tag = f"design-approval-{design_image.id}"

        if is_resubmission:
            notif_title = _("Design Resubmitted for Approval")
            notif_body = _("A revised 3D design has been resubmitted for your review.")
        else:
            notif_title = _("New Design Approval Request")
            notif_body = _("A new design is waiting for your approval.")

        # Notify eligible active CAD and PTM reviewers (one notification per account).
        recipients = {
            reviewer.pk: reviewer
            for role in (ApprovalRoles.CAD, ApprovalRoles.PTM)
            if getattr(approval, f'{role.lower()}_status') == 'pending'
            for reviewer in get_approvers_for_role(role)
            if granted(reviewer, 'design_approval.view')
            and any(granted(reviewer, f'design_approval.{action}') for action in ('approve', 'reject'))
        }
        for reviewer in recipients.values():
            Notification.objects.create(
                recipient=reviewer,
                design_image=design_image,
                title=notif_title,
                message=notif_body,
                notification_type='design_approval',
            )
            send_push_on_commit(
                user=reviewer,
                title=notif_title,
                body=notif_body,
                url=review_url,
                tag=tag,
            )

    return approval


def _sync_approval_and_image_outcome(approval, design_image, decided_at, acting_user=None):
    """Recompute PatternDesignApproval overall status and PatternDesignImage mirror fields uniformly."""
    cad_ok = approval.cad_status in ('approved', PatternDesignApproval.SKIPPED_UPLOADER)
    ptm_ok = approval.ptm_status in ('approved', 'not_required', PatternDesignApproval.SKIPPED_UPLOADER)
    ed_ok = approval.ed_status in ('approved', 'not_required', PatternDesignApproval.SKIPPED_UPLOADER)
    md_ok = approval.md_status in ('approved', 'not_required', PatternDesignApproval.SKIPPED_UPLOADER)

    rejecters = []
    for role_code, prefix in (('CAD', 'cad'), ('PTM', 'ptm'), ('ED', 'ed'), ('MD', 'md')):
        if getattr(approval, f'{prefix}_status') == 'rejected':
            rev = getattr(approval, f'{prefix}_reviewer') or acting_user
            comm = getattr(approval, f'{prefix}_comment') or ''
            rej_at = getattr(approval, f'{prefix}_decided_at') or decided_at
            rejecters.append((role_code, rev, comm, rej_at))

    if rejecters:
        approval.status = 'rejected'
        design_image.approval_status = 'rejected'
        design_image.rejected_by = rejecters[0][1]
        design_image.rejected_at = rejecters[0][3] or decided_at
        if len(rejecters) > 1:
            design_image.rejection_reason = " | ".join(f"{r_role}: {r_comm}" for r_role, _, r_comm, _ in rejecters)
        else:
            design_image.rejection_reason = rejecters[0][2]
        design_image.approved_by = None
        design_image.approved_at = None
    elif cad_ok and ptm_ok and ed_ok and md_ok:
        approval.status = 'approved'
        design_image.approval_status = 'approved'
        design_image.approved_by = acting_user or design_image.approved_by
        design_image.approved_at = decided_at
        design_image.rejected_by = None
        design_image.rejected_at = None
        design_image.rejection_reason = ''
    elif any(getattr(approval, f'{r}_status') == 'approved' for r in ('cad', 'ptm', 'ed', 'md')):
        approval.status = 'partially_approved'
        design_image.approval_status = 'pending'
        design_image.approved_by = None
        design_image.approved_at = None
        design_image.rejected_by = None
        design_image.rejected_at = None
        design_image.rejection_reason = ''
    else:
        approval.status = 'pending'
        design_image.approval_status = 'pending'
        design_image.approved_by = None
        design_image.approved_at = None
        design_image.rejected_by = None
        design_image.rejected_at = None
        design_image.rejection_reason = ''


def _reset_snapshot_sha256(approval, design_image):
    payload = {
        'approval_id': approval.pk,
        'cycle': approval.cycle,
        'status': approval.status,
        'image_status': design_image.approval_status,
        'stages': {
            role: {
                'status': getattr(approval, f'{role}_status'),
                'reviewer_id': getattr(approval, f'{role}_reviewer_id'),
                'decided_at': getattr(approval, f'{role}_decided_at').isoformat() if getattr(approval, f'{role}_decided_at') else None,
                'comment': getattr(approval, f'{role}_comment') or '',
                'change_type': getattr(approval, f'{role}_change_type') or '',
            }
            for role in ('cad', 'ptm', 'ed', 'md')
        },
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode('utf-8')).hexdigest()


def record_design_review_decision(design_image, reviewer_user, decision, comment='', stage=None, change_type=''):
    """
    Record an independent CAD, ED, or MD review decision for a submitted design.
    - Reviewer identity is verified via request.user and their profile approval_role,
      or via the explicit Admin profile with a deliberately selected review stage.
    - CAD cannot submit an ED/MD decision; ED cannot submit CAD/MD; MD cannot submit CAD/ED.
    - Mandatory change classification ('minor' or 'major') required for all decisions.
    - Designer cannot approve their own design.
    - Remarks are optional for both approval and rejection and preserved as submitted.
    - Every required (non-skipped) stage must approve before final approval.
    - Any reviewer declining shifts overall status to changes required ('rejected').
    - Submitting designer is notified via in-app notification and Web Push.
    """
    if not reviewer_user or not reviewer_user.is_authenticated:
        raise PermissionDenied(_("Authentication required."))

    if getattr(design_image, 'is_deleted', False):
        raise PermissionDenied(_("A deleted design file cannot be reviewed."))

    reviewer_role = resolve_authorized_design_review_role(reviewer_user, design_image, stage)

    decision = (decision or '').strip().lower()
    if decision in ('decline', 'declined'):
        decision = 'rejected'
    elif decision in ('approve',):
        decision = 'approved'

    if decision not in ('approved', 'rejected'):
        raise ValidationError(_("Invalid decision. Must be 'approved' or 'rejected'."))

    from management.services.activity_permissions import require
    require(reviewer_user, 'design_approval.view', 'design_approval.approve' if decision == 'approved' else 'design_approval.reject')
    if comment:
        require(reviewer_user, 'design_approval.comment')

    change_type_clean = (change_type or '').strip().lower()
    if change_type_clean not in ('minor', 'major'):
        raise ValidationError(_("Please select either Minor Change or Major Change."))

    comment_clean = comment or ''

    with transaction.atomic():
        design_image = PatternDesignImage.objects.select_for_update().get(pk=design_image.pk)
        approval = get_latest_approval_request(design_image)
        if not approval:
            raise ValidationError(_("This design has not been submitted for review."))

        now = timezone.now()

        stage_prefix = reviewer_role.lower()
        current_stage_status = getattr(approval, f'{stage_prefix}_status')
        if current_stage_status == 'not_required':
            raise ValidationError(_("%(role)s review is not required for this approval cycle.") % {'role': reviewer_role})
        if current_stage_status != 'pending':
            raise ValueError(_("%(role)s decision has already been submitted for this revision cycle.") % {'role': reviewer_role})
        setattr(approval, f'{stage_prefix}_status', decision)
        setattr(approval, f'{stage_prefix}_comment', comment_clean)
        setattr(approval, f'{stage_prefix}_change_type', change_type_clean)
        setattr(approval, f'{stage_prefix}_reviewer', reviewer_user)
        setattr(approval, f'{stage_prefix}_decided_at', now)

        _sync_approval_and_image_outcome(approval, design_image, now, acting_user=reviewer_user)

        approval.save()
        design_image.save(update_fields=[
            'approval_status', 'approved_by', 'approved_at',
            'rejected_by', 'rejected_at', 'rejection_reason',
        ])

        # Record activity
        activity_suffix = (
            f" ({reviewer_role}: {decision})"
            + (f" [Admin {reviewer_user.username} on behalf of {reviewer_role}]"
               if can_admin_review_designs(reviewer_user) else "")
        )
        base_title = str(design_image.title or design_image.id)
        ActivityLog.objects.create(
            user=reviewer_user,
            action=f"design_{decision}_{reviewer_role.lower()}",
            object_type='Design Image',
            object_name=(base_title[:max(0, 255 - len(activity_suffix))] + activity_suffix)[:255],
        )

        # Notify the submitting designer
        designer = design_image.uploaded_by
        if designer and designer.is_active:
            role_label = reviewer_role
            review_url = f"/design-approvals/{design_image.id}/"
            tag = f"design-decision-{design_image.id}"

            if decision == 'approved':
                push_title = f"{role_label} Review Completed"
                push_body = f"{role_label} approved your design."
                inapp_title = f"{role_label} Review Completed"
                inapp_message = f"{role_label} approved your design '{design_image.title}'."
                if comment_clean:
                    inapp_message += f" Note: {comment_clean}"
            else:
                push_title = f"{role_label} Review Completed"
                push_body = f"{role_label} requested changes to your design."
                inapp_title = f"{role_label} Review Completed"
                inapp_message = f"{role_label} requested changes to your design '{design_image.title}'."
                if comment_clean:
                    inapp_message += f" Comment: {comment_clean}"

                # Also create ChatMessage for feedback continuity
                try:
                    chat_text = _("Design \"%(title)s\" - %(role)s review feedback: %(comment)s") % {
                        'title': design_image.title or os.path.basename(design_image.image.name),
                        'role': role_label,
                        'comment': comment_clean,
                    }
                    ChatMessage.objects.create(
                        sender=reviewer_user,
                        recipient=designer,
                        message=chat_text,
                    )
                except Exception as exc:
                    logger.warning("Could not create chat message for design review: %s", exc)

            Notification.objects.create(
                recipient=designer,
                design_image=design_image,
                title=inapp_title,
                message=inapp_message,
                notification_type='design_approval',
            )

            send_push_on_commit(
                user=designer,
                title=push_title,
                body=push_body,
                url=review_url,
                tag=tag,
            )

    return approval, design_image


def _same_timestamp(dt_a, dt_b):
    if dt_a is None and dt_b is None:
        return True
    if dt_a is None or dt_b is None:
        return False
    return abs((dt_a - dt_b).total_seconds()) < 1e-3


def reset_design_review_stage(
    design_image,
    admin_user,
    stage,
    reason='',
    *,
    expected_cycle=None,
    expected_stage_status='',
    expected_decided_at='',
):
    """
    Atomically reset a single completed stage decision (approved/rejected) back to Pending
    while preserving all other stages, original workflow applicability, BUG #013 Phase B
    immutable transition records, and an immutable audit trail + archived voice notes.
    """
    from management.services.activity_permissions import granted, require, scoped

    if not can_admin_reset_design(admin_user):
        raise PermissionDenied(_("Only authorized active administrators may reset approval decisions."))
    require(admin_user, 'design_approval.reset')

    stage_prefix = str(stage or '').strip().lower()
    if stage_prefix not in ('cad', 'ptm', 'ed', 'md'):
        raise ValidationError(_("Select a valid review stage (CAD, PTM, ED, or MD)."))
    stage_upper = stage_prefix.upper()
    reason_clean = (reason or '').strip()

    with transaction.atomic():
        design_image = PatternDesignImage.objects.select_for_update(of=('self',)).get(pk=design_image.pk)
        if getattr(design_image, 'is_deleted', False):
            raise ValidationError(_("A deleted design file cannot be reset."))
        if getattr(design_image, 'is_reference', False):
            raise ValidationError(_("Reference files do not have approval decisions to reset."))
        if not scoped(admin_user, 'design', 'view', design_image.uploaded_by_id):
            raise PermissionDenied(_("You do not have permission to access this design."))

        approval = (
            PatternDesignApproval.objects.select_for_update(of=('self',))
            .filter(design_image=design_image)
            .order_by('-cycle')
            .first()
        )
        if not approval:
            raise ValidationError(_("This design has no submitted approval cycle to reset."))

        if expected_cycle not in (None, ''):
            try:
                exp_cycle_int = int(expected_cycle)
            except (TypeError, ValueError) as exc:
                raise ValidationError(_("Invalid revision cycle parameter.")) from exc
            if exp_cycle_int != approval.cycle:
                raise ValueError(_("A newer revision cycle exists. Refresh and inspect the current cycle first."))

        current_stage_status = getattr(approval, f'{stage_prefix}_status')
        if current_stage_status == 'not_required':
            raise ValidationError(_("%(role)s review is not applicable to this approval cycle.") % {'role': stage_upper})
        if current_stage_status == PatternDesignApproval.SKIPPED_UPLOADER:
            raise ValidationError(_("Skipped uploader stages cannot be reset."))
        if current_stage_status == 'pending':
            raise ValueError(_("%(role)s decision is already pending or was already reset.") % {'role': stage_upper})
        if current_stage_status not in ('approved', 'rejected'):
            raise ValidationError(_("Only approved or rejected decisions can be reset."))

        if expected_stage_status and str(expected_stage_status).strip().lower() != current_stage_status:
            raise ValueError(_("The %(role)s decision changed before reset. Refresh and try again.") % {'role': stage_upper})

        prev_reviewer = getattr(approval, f'{stage_prefix}_reviewer')
        prev_decided_at = getattr(approval, f'{stage_prefix}_decided_at')
        if expected_decided_at:
            parsed_expected = parse_datetime(str(expected_decided_at).strip())
            if parsed_expected is None:
                raise ValidationError(_("Invalid expected timestamp."))
            if timezone.is_naive(parsed_expected):
                parsed_expected = timezone.make_aware(parsed_expected, timezone.get_current_timezone())
            if not _same_timestamp(prev_decided_at, parsed_expected):
                raise ValueError(_("The %(role)s decision timestamp changed before reset. Refresh and try again.") % {'role': stage_upper})

        prev_comment = getattr(approval, f'{stage_prefix}_comment') or ''
        prev_change_type = getattr(approval, f'{stage_prefix}_change_type') or ''
        prev_overall_status = approval.status
        prev_image_status = design_image.approval_status
        pre_sha = _reset_snapshot_sha256(approval, design_image)

        active_voice_qs = DesignReviewVoiceNote.objects.select_for_update().filter(
            approval=approval,
            stage=stage_upper,
            archived_by_reset__isnull=True,
        )
        active_voice_notes = list(active_voice_qs)
        voice_snapshot = [
            {
                'id': note.pk,
                'stage': note.stage,
                'reviewer_id': note.reviewer_id,
                'reviewer_name': note.reviewer_name,
                'duration_ms': note.duration_ms,
                'file_name': note.file.name if note.file else '',
                'created_at': note.created_at.isoformat() if note.created_at else None,
            }
            for note in active_voice_notes
        ]

        now = timezone.now()
        execution_id = uuid.uuid4().hex

        setattr(approval, f'{stage_prefix}_status', 'pending')
        setattr(approval, f'{stage_prefix}_reviewer', None)
        setattr(approval, f'{stage_prefix}_decided_at', None)
        setattr(approval, f'{stage_prefix}_comment', '')
        setattr(approval, f'{stage_prefix}_change_type', '')

        _sync_approval_and_image_outcome(approval, design_image, now, acting_user=admin_user)

        approval.save()
        design_image.save(update_fields=[
            'approval_status', 'approved_by', 'approved_at',
            'rejected_by', 'rejected_at', 'rejection_reason',
        ])
        post_sha = _reset_snapshot_sha256(approval, design_image)

        audit = DesignApprovalResetAudit.objects.create(
            approval=approval,
            design_image=design_image,
            cycle=approval.cycle,
            stage=stage_upper,
            execution_id=execution_id,
            reset_by=admin_user,
            reset_by_username=admin_user.username,
            reset_at=now,
            reason=reason_clean,
            previous_status=current_stage_status,
            previous_reviewer=prev_reviewer,
            previous_reviewer_name=(prev_reviewer.get_full_name() or prev_reviewer.username) if prev_reviewer else '',
            previous_decided_at=prev_decided_at,
            previous_comment=prev_comment,
            previous_change_type=prev_change_type,
            previous_overall_status=prev_overall_status,
            previous_image_approval_status=prev_image_status,
            new_overall_status=approval.status,
            new_image_approval_status=design_image.approval_status,
            preserved_voice_notes=voice_snapshot,
            pre_snapshot_sha256=pre_sha,
            post_snapshot_sha256=post_sha,
        )

        if active_voice_notes:
            active_voice_qs.update(
                archived_by_reset=audit,
                archived_decided_at=prev_decided_at,
            )

        base_title = str(design_image.title or design_image.id)
        suffix = f" ({stage_upper}: {current_stage_status} -> pending)"
        ActivityLog.objects.create(
            user=admin_user,
            action=f'design_reset_{stage_prefix}',
            object_type='Design Image',
            object_name=(base_title[:max(0, 255 - len(suffix))] + suffix)[:255],
        )

        # Deduplicated atomic in-app notifications + post-commit privacy-safe Web Push
        from management.views import _can_user_access_designer_approvals
        from management.services.design_status import can_view_status

        def _can_open_design_detail(candidate):
            if not candidate or not candidate.is_active:
                return False
            if not granted(candidate, 'design_approval.view'):
                return False
            if not _can_user_access_designer_approvals(candidate):
                return False
            cprof = getattr(candidate, 'workflow_profile', None)
            if cprof and cprof.role == WorkflowRoles.FREELANCE_3D_DESIGNER and design_image.uploaded_by_id != candidate.pk:
                return False
            return True

        def _accessible_owner_destination(candidate):
            if _can_open_design_detail(candidate):
                return f'/design-approvals/{design_image.pk}/'
            if can_view_status(candidate):
                return '/car-details/?subwindow=3d-status'
            if granted(candidate, 'notification.view'):
                return '/notifications/'
            return None

        seen_recipients = {admin_user.pk}
        detail_url = f'/design-approvals/{design_image.pk}/'
        push_tag = f'design-reset-{design_image.pk}-{stage_prefix}-{execution_id[:12]}'
        design_label = design_image.title or os.path.basename(design_image.image.name) or f'Design #{design_image.pk}'

        reviewer_candidates = []
        if prev_reviewer and prev_reviewer.is_active:
            reviewer_candidates.append(prev_reviewer)
        reviewer_candidates.extend(get_approvers_for_role(stage_upper))

        for candidate in reviewer_candidates:
            if candidate.pk in seen_recipients or not candidate.is_active:
                continue
            if not (
                _can_open_design_detail(candidate)
                and any(granted(candidate, f'design_approval.{act}') for act in ('approve', 'reject'))
                and can_user_review_design_stage(candidate, design_image, stage_upper)
            ):
                continue
            seen_recipients.add(candidate.pk)
            Notification.objects.create(
                recipient=candidate,
                design_image=design_image,
                title=_('%(role)s Decision Reset — Review Required') % {'role': stage_upper},
                message=_('An administrator reset the %(role)s decision on "%(title)s" to Pending. Please submit a fresh review.') % {
                    'role': stage_upper,
                    'title': design_label,
                },
                notification_type='design_approval',
            )
            send_push_on_commit(
                user=candidate,
                title=_('%(role)s Review Reset') % {'role': stage_upper},
                body=_('A 3D design stage requires your %(role)s review.') % {'role': stage_upper},
                url=detail_url,
                tag=push_tag,
            )

        owner_candidates = [approval.designer, design_image.uploaded_by]
        for owner in owner_candidates:
            if not owner or not owner.is_active or owner.pk in seen_recipients:
                continue
            owner_dest = _accessible_owner_destination(owner)
            if not owner_dest:
                continue
            seen_recipients.add(owner.pk)
            Notification.objects.create(
                recipient=owner,
                design_image=design_image,
                title=_('Design Stage Decision Reset (%(role)s)') % {'role': stage_upper},
                message=_('An administrator reset the %(role)s decision on your design "%(title)s" back to Pending.') % {
                    'role': stage_upper,
                    'title': design_label,
                },
                notification_type='design_approval',
            )
            send_push_on_commit(
                user=owner,
                title=_('Design Approval Updated'),
                body=_('The %(role)s decision on your 3D design was reset to Pending.') % {'role': stage_upper},
                url=owner_dest,
                tag=push_tag,
            )

    return approval, design_image, audit
