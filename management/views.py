import csv
from datetime import timedelta
import io
import json
import logging
import os
import re
import uuid
from io import StringIO, TextIOWrapper

from django.contrib import messages
from django.conf import settings
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.views import LogoutView
from django.contrib import messages
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.models import Group, Permission, User
from django.contrib.auth.password_validation import validate_password
from django.contrib.sessions.models import Session
from rest_framework.authtoken.models import Token
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile
from django.core.paginator import Paginator
from django.core.cache import cache
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Case, When, Value, IntegerField, Max, OuterRef, Subquery, Exists
from django.http import FileResponse, StreamingHttpResponse, HttpResponse, HttpResponseNotModified, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.dateparse import parse_date
from django.utils.text import get_valid_filename
from django.utils import timezone
from django.utils.timezone import now
from .timezones import get_all_timezones, is_valid_timezone
from django.utils import translation
from django.utils.translation import gettext as _, ngettext
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.crypto import salted_hmac
from django.utils.http import parse_etags, quote_etag
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.gzip import gzip_page
from django.views.decorators.csrf import ensure_csrf_cookie
from PIL import Image, UnidentifiedImageError
from .services.design_pdfs import design_file_storage, save_design_pdf, validate_design_pdf
from .services.design_review_voice import record_design_review_with_voice, serialize_voice_note
from .services.activity_permissions import granted as activity_granted, scoped as activity_scoped, visible_files as activity_visible_files, deletable as activity_deletable, protected_files as activity_protected_files
from .services.user_control import save_control_user, control_data, public_user
from .services.control_tower import control_tower_snapshot

from .forms import (
    AssignUserToGroupForm,
    CarDetailsForm,
    ComplaintForm,
    ApprovalDecisionForm,
    FactoryReviewForm,
    FinalComplaintUpdateForm,
    GroupCreationForm,
    MasterSettingForm,
    SKUForm,
    SKUUploadForm,
    UploadCSVForm,
    UserCreationForm,
    UserWorkflowProfileForm,
    UnifiedWorkflowRoles,
)
from .models import (
    ActivityLog,
    ApprovalRoles,
    ApprovalStages,
    Brand,
    ChatMessage,
    ColorMaster,
    ColorMaterialOption,
    Complaint,
    ComplaintApproval,
    ComplaintMedia,
    ComplaintMediaUploadBatch,
    ComplaintTypes,
    complaint_type_master_category,
    DecisionStatuses,
    MasterSetting,
    MaterialVariant,
    Model,
    Notification,
    PatternAlteration,
    PatternDesignFolder,
    PatternDesignImage,
    PatternDesignApproval,
    DesignApprovalResetAudit,
    DesignReviewVoiceNote,
    PatternChatMessage,
    PatternEditLog,
    PatternMeasurementFile,
    PatternColorSelection,
    PatternColorApprovalDecision,
    SKU,
    SubModel,
    UserProfile,
    VehicleDriveLink,
    WorkflowRoles,
    WorkflowStatuses,
    YearRange,
    format_pattern_serial,
    get_country_letter,
    get_next_pattern_serial,
)
from .services.workflow import (
    REPORT_EDITABLE_FIELDS,
    approval_progress,
    can_start_factory_review,
    allowed_complaint_types_for_user,
    can_user_create_complaint,
    can_user_create_complaint_type,
    can_user_decide_approval,
    can_user_edit_report_step,
    can_user_execute_action,
    can_user_manage_catalog,
    can_user_manage_design_assets,
    can_user_manage_drive_links,
    can_user_review_factory_step,
    can_user_view_approvals,
    close_complaint_after_execution,
    complaint_journey_steps,
    get_user_current_approval,
    initialize_created_complaint,
    get_user_profile,
    prepare_complaint_for_create,
    record_approval_decision,
    record_report_edit,
    reporting_country_for_user,
    start_action_execution,
    submit_execution_for_verification,
    submit_factory_review,
    is_workflow_admin,
    is_active_superuser,
    visible_complaints_for_user,
    notify_factory_assignment,
)
from .services.media_uploads import (
    MAX_COMPLAINT_MEDIA_FILES,
    attach_verified_uploads,
    create_upload_batch,
    create_upload_ticket,
    discard_uploads,
    get_owned_batch,
    inspect_pending_uploads,
    sign_upload_ticket,
    validate_media_metadata,
    verify_pending_uploads,
)
from .services.s3_storage import (
    S3StorageError,
    create_signed_download_url,
)
from .services.push_notifications import send_push_on_commit
from .services.design_approvals import (
    can_admin_reset_design,
    can_admin_review_designs,
    can_user_review_design_stage,
    design_review_roles,
    get_approvers_for_role,
    submit_design_for_approval,
    record_design_review_decision,
    reset_design_review_stage,
    get_latest_approval_request,
)
from .services.cache_versions import cache_version


MAX_CSV_IMPORT_ROWS = 5000
logger = logging.getLogger(__name__)


def _ensure_pattern_thumbnail(design_image):
    """Create a bounded WebP preview while preserving the original asset."""
    if design_image.thumbnail:
        return reverse('design_comparison_file', args=[design_image.pk]) + '?thumbnail=1'
    if not design_image.image:
        return ''
    storage_cls = getattr(getattr(design_image.image, 'storage', None), '__class__', None)
    if storage_cls and 'S3' in storage_cls.__name__:
        return reverse('design_comparison_file', args=[design_image.pk])
    try:
        design_image.image.open('rb')
        with Image.open(design_image.image) as source:
            source.seek(0)
            if source.mode in ('RGBA', 'LA') or (source.mode == 'P' and 'transparency' in source.info):
                preview = source.convert('RGBA')
            else:
                preview = source.convert('RGB')
            preview.thumbnail((640, 480), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            preview.save(output, format='WEBP', quality=82, method=6)
        stem = os.path.splitext(os.path.basename(design_image.image.name))[0][:80]
        design_image.thumbnail.save(
            f'{stem}-{design_image.pk}.webp', ContentFile(output.getvalue()), save=True,
        )
        return reverse('design_comparison_file', args=[design_image.pk]) + '?thumbnail=1'
    except Exception as exc:
        logger.warning('Unable to generate pattern thumbnail for image %s: %s', design_image.pk, exc, exc_info=True)
        return reverse('design_comparison_file', args=[design_image.pk]) if design_image.image else ''
    finally:
        design_image.image.close()


def _iter_csv_rows(uploaded_file, required_headers):
    """Yield normalized CSV rows while enforcing encoding, headers, and row limits."""
    uploaded_file.seek(0)
    wrapper = TextIOWrapper(uploaded_file.file, encoding='utf-8-sig', newline='')
    try:
        reader = csv.DictReader(wrapper)
        headers = {
            (header or '').strip().lower()
            for header in (reader.fieldnames or [])
        }
        missing = sorted(set(required_headers) - headers)
        if missing:
            raise ValidationError(_("Missing required CSV columns: %(columns)s.") % {'columns': ', '.join(missing)})
        for row_number, row in enumerate(reader, start=2):
            if row_number > MAX_CSV_IMPORT_ROWS + 1:
                raise ValidationError(_('CSV files may contain at most %(count)s data rows.') % {'count': MAX_CSV_IMPORT_ROWS})
            yield row_number, {
                (key or '').strip().lower(): (value or '').strip()
                for key, value in row.items()
            }
    except UnicodeDecodeError as exc:
        raise ValidationError(_('CSV must use UTF-8 encoding.')) from exc
    except csv.Error as exc:
        raise ValidationError(_('CSV could not be parsed: %(error)s.') % {'error': exc}) from exc
    finally:
        try:
            wrapper.detach()
        except (ValueError, OSError):
            pass


def _parse_csv_int(value, label, minimum, maximum):
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{label} must be a whole number') from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f'{label} must be between {minimum} and {maximum}')
    return parsed


ALLOWED_DRIVE_CHOICES = frozenset({'LHD', 'RHD', ''})


def _normalize_drive_value(value):
    """Normalize and validate Drive orientation values ('LHD', 'RHD', or '')."""
    val = ('' if value is None else str(value)).strip().upper()
    if val not in ALLOWED_DRIVE_CHOICES:
        raise ValueError('Invalid Drive value.')
    return val


def _can_manage_catalog(user):
    return can_user_manage_catalog(user)


def _can_manage_design_assets(user):
    return can_user_manage_design_assets(user)


def _can_upload_reference_images(user, *, check_activity=True):
    if check_activity and not activity_granted(user, 'reference.upload'):
        return False
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if is_active_superuser(user):
        return True
    profile = getattr(user, 'workflow_profile', None)
    return bool(
        profile
        and profile.role == WorkflowRoles.APPROVER
        and profile.approval_role in (ApprovalRoles.MD, ApprovalRoles.CAD, ApprovalRoles.ED, ApprovalRoles.PTM)
    )


def _can_upload_3d_designs(user, *, check_activity=True):
    if check_activity and not activity_granted(user, 'design.upload'):
        return False
    if not user or not user.is_authenticated or not user.is_active:
        return False
    profile = getattr(user, 'workflow_profile', None)
    return bool(
        profile
        and (
            profile.role in (WorkflowRoles.FREELANCE_3D_DESIGNER, WorkflowRoles.ADMIN)
            or (
                profile.role == WorkflowRoles.APPROVER
                and profile.approval_role in (
                    ApprovalRoles.CAD, ApprovalRoles.PTM, ApprovalRoles.ED, ApprovalRoles.MD,
                    ApprovalRoles.OM, ApprovalRoles.PM,
                )
            )
        )
    )


def _can_delete_design_assets(user):
    return bool(
        user
        and user.is_authenticated
        and user.is_active
        and (
            is_active_superuser(user)
            or user.has_perm('management.delete_patterndesignimage')
        )
    )


def _can_delete_design_image(user, img):
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if getattr(img, 'is_deleted', False):
        return False
    if getattr(img, 'is_reference', False):
        if not activity_scoped(user, 'reference', 'delete', img.uploaded_by_id) or not activity_deletable(img):
            return False
        if is_active_superuser(user) or user.has_perm('management.delete_patterndesignimage'):
            return True
        return False
    # Uploaded 3D Design files (is_reference=False):
    # Controlled strictly and independently by the 'design.delete_uploaded' activity permission.
    return activity_granted(user, 'design.delete_uploaded')


def _can_approve_design_assets(user):
    if is_active_superuser(user):
        return True
    if not user or not user.is_authenticated:
        return False
    prof = getattr(user, 'workflow_profile', None)
    return bool(
        prof and (
            prof.role == WorkflowRoles.ADMIN
            or (prof.role == WorkflowRoles.APPROVER and prof.approval_role in (ApprovalRoles.CAD, ApprovalRoles.PTM, ApprovalRoles.ED, ApprovalRoles.MD, ApprovalRoles.PM))
        )
    )


def _is_design_readonly_viewer(user):
    profile = getattr(user, 'workflow_profile', None)
    return bool(user and user.is_authenticated and user.is_active and profile
                and profile.role == WorkflowRoles.APPROVER
                and profile.approval_role in (ApprovalRoles.OM, ApprovalRoles.PM))


def _can_user_access_designer_approvals(user):
    if is_active_superuser(user):
        return True
    if not user or not user.is_authenticated:
        return False
    prof = getattr(user, 'workflow_profile', None)
    if not prof:
        return False
    if prof.role in (WorkflowRoles.ADMIN, WorkflowRoles.FREELANCE_3D_DESIGNER):
        return True
    if prof.role == WorkflowRoles.APPROVER and prof.approval_role in (ApprovalRoles.CAD, ApprovalRoles.PM, ApprovalRoles.PTM, ApprovalRoles.ED, ApprovalRoles.MD, ApprovalRoles.OM):
        return True
    return False


def _can_user_access_color_approvals(user):
    if is_active_superuser(user):
        return True
    if not user or not user.is_authenticated:
        return False
    prof = getattr(user, 'workflow_profile', None)
    if not prof:
        return False
    if prof.role == WorkflowRoles.ADMIN:
        return True
    if prof.role == WorkflowRoles.APPROVER and prof.approval_role in (
        ApprovalRoles.MD, ApprovalRoles.ED, ApprovalRoles.CAD, ApprovalRoles.PM
    ):
        return True
    return False


def _can_user_review_design_image(user, img):
    if not (activity_granted(user, 'design_approval.approve') or activity_granted(user, 'design_approval.reject')):
        return False
    approval = getattr(img, 'latest_approval', None)
    return bool(approval and any(
        getattr(approval, role.lower() + '_status', '') == 'pending'
        and can_user_review_design_stage(user, img, role)
        for role in design_review_roles(user)
    ))


def _visible_design_images_qs(user, base_qs):
    if not user or not user.is_authenticated:
        return base_qs.none()
    base_qs = base_qs.filter(is_deleted=False)
    base_qs = activity_visible_files(user, base_qs)
    if _can_approve_design_assets(user) or _is_design_readonly_viewer(user):
        return base_qs
    prof = getattr(user, 'workflow_profile', None)
    if prof and prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER:
        return base_qs.filter(Q(approval_status='approved') | Q(uploaded_by=user))
    return base_qs.filter(approval_status='approved')


def _configure_complaint_form(form, user):
    # Workflow status is advanced by workflow actions, not by report editing.
    if 'status' in form.fields:
        form.fields['status'].disabled = True
    if form.instance.pk:
        for field_name in ('case_sub_category',):
            if field_name in form.fields:
                form.fields[field_name].disabled = True


def _validate_complaint_media_files(uploaded_files, existing_count=0):
    if existing_count + len(uploaded_files) > MAX_COMPLAINT_MEDIA_FILES:
        raise ValidationError(_('Keep at most %(count)s media files on one complaint.') % {'count': MAX_COMPLAINT_MEDIA_FILES})

    for uploaded_file in uploaded_files:
        try:
            validate_media_metadata(
                uploaded_file.name,
                uploaded_file.size,
                getattr(uploaded_file, 'content_type', ''),
            )
        except ValidationError as exc:
            raise ValidationError(f'{uploaded_file.name}: {exc.message}') from exc


def _save_complaint_media_files(complaint, uploaded_files, existing_count=0):
    _validate_complaint_media_files(uploaded_files, existing_count=existing_count)
    stored_names = []
    try:
        for uploaded_file in uploaded_files:
            safe_name = get_valid_filename(uploaded_file.name) or 'media'
            stem, extension = os.path.splitext(safe_name)
            safe_name = f'{stem[:80]}-{uuid.uuid4().hex[:12]}{extension.lower()}'
            relative_path = f'complaint_media/complaint_{complaint.complaint_id}/{safe_name}'
            stored_name = default_storage.save(relative_path, uploaded_file)
            stored_names.append(stored_name)
            ComplaintMedia.objects.create(complaint=complaint, file=stored_name)
    except Exception:
        for stored_name in stored_names:
            default_storage.delete(stored_name)
        raise
    return stored_names


def _delete_complaint_media_record(media):
    # ComplaintMedia's post-delete signal owns physical storage cleanup. Keeping
    # one cleanup path avoids a second unguarded attempt for Windows-locked files.
    media.delete()


def _media_upload_template_context(user, complaint=None):
    if not settings.USE_S3_STORAGE:
        return {'direct_media_uploads': False, 'media_upload_batch': None}
    batch = create_upload_batch(user, complaint=complaint)
    return {'direct_media_uploads': True, 'media_upload_batch': batch}


def _locked_upload_actor(user):
    """Use current account and role state for a commit following external I/O."""
    actor = User.objects.select_for_update().get(pk=user.pk)
    profile = UserProfile.objects.select_for_update().filter(user_id=actor.pk).first()
    if profile:
        actor._workflow_profile = profile
    return actor


@login_required
@require_POST
def complaint_media_signed_upload(request):
    if not settings.USE_S3_STORAGE:
        return JsonResponse({'error': 'Direct media uploads are disabled.'}, status=400)
    try:
        payload = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON request.'}, status=400)

    try:
        batch = ComplaintMediaUploadBatch.objects.select_related('complaint').get(
            id=payload.get('batch_id'),
            user=request.user,
        )
    except (ComplaintMediaUploadBatch.DoesNotExist, ValueError, TypeError):
        return JsonResponse({'error': 'Invalid media upload session.'}, status=400)

    complaint = batch.complaint
    if complaint:
        complaint = get_object_or_404(
            visible_complaints_for_user(request.user, Complaint.objects.all()),
            pk=complaint.pk,
        )
        if not can_user_edit_report_step(request.user, complaint):
            raise PermissionDenied('You cannot add media to this complaint.')
    elif not can_user_create_complaint(request.user):
        raise PermissionDenied('Your role cannot create complaints.')

    try:
        with transaction.atomic():
            batch = get_owned_batch(
                request.user,
                batch.id,
                complaint=complaint,
                for_update=True,
            )
            upload = create_upload_ticket(
                request.user,
                batch,
                filename=payload.get('filename'),
                size=payload.get('size'),
                content_type=payload.get('content_type'),
                removal_ids=payload.get('delete_media_ids') or [],
            )
    except ValidationError as exc:
        return JsonResponse({'error': '; '.join(exc.messages)}, status=400)
    except S3StorageError:
        logger.exception('Unable to create an S3 signed upload URL.')
        return JsonResponse({'error': 'Unable to prepare the media upload.'}, status=502)

    try:
        signed_url = sign_upload_ticket(upload)
    except Exception:
        logger.exception('Unable to create an S3 signed upload URL.')
        try:
            upload.delete()
        except Exception:
            logger.exception('Unable to remove an unsigned media upload ticket.')
        return JsonResponse({'error': 'Unable to prepare the media upload.'}, status=502)

    return JsonResponse({
        'upload_id': str(upload.id),
        'storage_path': upload.storage_path,
        'signed_url': signed_url,
        'content_type': upload.expected_content_type,
        'expires_in': settings.S3_SIGNED_UPLOAD_TTL_SECONDS,
    })


@login_required
@require_POST
def complaint_media_discard_uploads(request):
    try:
        payload = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON request.'}, status=400)
    discarded = discard_uploads(request.user, payload.get('upload_ids') or [])
    return JsonResponse({'discarded': discarded})


@login_required
def complaint_media_download(request, media_id):
    media = get_object_or_404(
        ComplaintMedia.objects.select_related('complaint').filter(
            complaint__in=visible_complaints_for_user(
                request.user,
                Complaint.objects.all(),
            )
        ),
        pk=media_id,
    )
    if settings.USE_S3_STORAGE:
        try:
            return redirect(create_signed_download_url(media.storage_name))
        except S3StorageError:
            logger.exception('Unable to create a signed media download URL for %s.', media.pk)
            return HttpResponse('Media is temporarily unavailable.', status=503)
    return redirect(default_storage.url(media.storage_name))


@login_required
def pattern_design_image_download(request, image_id):
    design_image = get_object_or_404(
        _visible_design_images_qs(request.user, PatternDesignImage.objects.all()),
        pk=image_id,
    )
    if not design_image.image:
        return HttpResponse('Image is unavailable.', status=404)
    if design_image.image.name.lower().endswith('.pdf'):
        try:
            content = design_file_storage(design_image.image.name).open(design_image.image.name, 'rb')
        except FileNotFoundError:
            return HttpResponse('PDF is unavailable.', status=404)
        except Exception:
            logger.exception('Unable to open design PDF %s', design_image.pk)
            return HttpResponse('PDF is temporarily unavailable.', status=503)
        response = FileResponse(content, content_type='application/pdf',
                                as_attachment=request.GET.get('download') == '1',
                                filename=os.path.basename(design_image.title or design_image.image.name))
        response['Cache-Control'] = 'private, no-store'
        return response
    return design_comparison_file(request, image_id)


def _comparison_visible_files(user):
    if not user.is_authenticated or not user.is_active:
        return PatternDesignImage.objects.none()
    return _visible_design_images_qs(user, PatternDesignImage.objects.all())


def _limit_design_history(context, user):
    if not (activity_granted(user, 'design.history') and activity_granted(user, 'design_approval.history')):
        context['history_cycles'] = []
        context['history_entries'] = []
        context['workspace_cycles'] = []
        context['review_voice_notes'] = []
        if context.get('latest_approval'):
            import copy
            redacted = copy.copy(context['latest_approval'])
            for review_role in ('cad', 'ptm', 'ed', 'md'):
                setattr(redacted, review_role + '_comment', '')
                setattr(redacted, review_role + '_change_type', '')
                setattr(redacted, review_role + '_reviewer', None)
                setattr(redacted, review_role + '_decided_at', None)
            context['latest_approval'] = redacted


def _comparison_approval_heading(user):
    if can_admin_review_designs(user):
        return _('Design Approval Management')
    roles = design_review_roles(user)
    return _('%(role)s Approval') % {'role': roles[0].upper()} if len(roles) == 1 else _('Approval Details')


@login_required
@never_cache
@require_GET
def design_comparison_manifest(request, image_id):
    from management.services.design_status import final_outcome, latest_designer_upload, vehicle_identity
    selected = get_object_or_404(_comparison_visible_files(request.user).select_related(
        'vehicle__sub_model__model__brand', 'folder__vehicle__sub_model__model__brand'), pk=image_id)
    vehicle = selected.vehicle or (selected.folder.vehicle if selected.folder else None)
    if vehicle:
        context = Q(vehicle=vehicle) | Q(vehicle__isnull=True, folder__vehicle=vehicle)
    elif selected.folder_id:
        context = Q(vehicle__isnull=True, folder_id=selected.folder_id)
    else:
        context = Q(pk=selected.pk)
    files = _comparison_visible_files(request.user).filter(context).exclude(image='').select_related('uploaded_by').prefetch_related(
        'approval_requests__cad_reviewer', 'approval_requests__ptm_reviewer', 'approval_requests__ed_reviewer', 'approval_requests__md_reviewer', 'approval_requests__voice_notes', 'approval_requests__workflow_transitions__rollback_record', 'approval_requests__reset_audits__previous_reviewer', 'approval_requests__reset_audits__reset_by').order_by('uploaded_at', 'pk')
    profile = getattr(request.user, 'workflow_profile', None)
    from management.services.design_workflow_transition import preserved_transition_stages
    def serialize(image):
        kind, extension = _get_design_file_info(image.image.name)
        url = reverse('design_comparison_file', args=[image.pk])
        can_read_remarks = bool(activity_granted(request.user, 'design.history') and activity_granted(request.user, 'design_approval.history') and not image.is_reference and _can_user_access_designer_approvals(request.user) and (
            not (profile and profile.role == WorkflowRoles.FREELANCE_3D_DESIGNER) or image.uploaded_by_id == request.user.pk))
        approvals = sorted(image.approval_requests.all(), key=lambda item: item.cycle, reverse=True)
        history = []
        if can_read_remarks:
            for approval in approvals:
                stages = []
                for role in ('cad', 'ptm', 'ed', 'md'):
                    stage_status = getattr(approval, role + '_status')
                    if stage_status == 'not_required':
                        continue
                    reviewer = getattr(approval, role + '_reviewer')
                    decided = getattr(approval, role + '_decided_at')
                    stages.append({'role': role.upper(), 'status': stage_status,
                        'label': getattr(approval, 'get_' + role + '_status_display')(),
                        'reviewer': (reviewer.get_full_name() or reviewer.username) if reviewer else '',
                        'timestamp': timezone.localtime(decided).strftime('%b %d, %Y %H:%M') if decided else '',
                        'classification': getattr(approval, role + '_change_type'), 'comment': getattr(approval, role + '_comment'),
                        'voice_notes': [serialize_voice_note(note, approval) for note in approval.voice_notes.all() if note.stage == role.upper() and not note.archived_by_reset_id]})
                tr = approval.active_transition
                for legacy in preserved_transition_stages(approval):
                    stages.append({
                        'role': f"{legacy['role']} (Legacy)",
                        'status': legacy['status'],
                        'label': legacy['label'],
                        'reviewer': legacy['reviewer'],
                        'timestamp': timezone.localtime(legacy['decided_at']).strftime('%b %d, %Y %H:%M') if legacy['decided_at'] else '',
                        'classification': legacy['change_type'],
                        'comment': legacy['comment'],
                        'legacy_preserved': True,
                        'voice_notes': [serialize_voice_note(note, approval) for note in approval.voice_notes.all() if note.stage == legacy['role'] and not note.archived_by_reset_id],
                    })
                resets = [
                    {
                        'id': audit.pk,
                        'stage': audit.stage,
                        'previous_status': audit.previous_status,
                        'previous_reviewer': audit.previous_reviewer_name or (audit.previous_reviewer.username if audit.previous_reviewer else ''),
                        'previous_decided_at': timezone.localtime(audit.previous_decided_at).strftime('%b %d, %Y %H:%M') if audit.previous_decided_at else '',
                        'previous_comment': audit.previous_comment,
                        'previous_change_type': audit.previous_change_type,
                        'reset_by': audit.reset_by_username or (audit.reset_by.username if audit.reset_by else ''),
                        'reset_at': timezone.localtime(audit.reset_at).strftime('%b %d, %Y %H:%M') if audit.reset_at else '',
                        'reason': audit.reason,
                        'voice_notes': [serialize_voice_note(note, approval) for note in approval.voice_notes.all() if note.archived_by_reset_id == audit.pk],
                    }
                    for audit in sorted(approval.reset_audits.all(), key=lambda item: (item.reset_at, item.pk))
                ]
                history.append({
                    'cycle': approval.cycle,
                    'stages': stages,
                    'resets': resets,
                    'transitioned': bool(tr),
                    'reopened_from_legacy_rejection': bool(tr and tr.reopened_from_legacy_rejection),
                })
        outcome = final_outcome(image)
        return {'id': image.pk, 'title': image.title or os.path.basename(image.image.name), 'type': kind, 'extension': extension,
                'url': url, 'download': url + '?download=1' if activity_scoped(request.user, 'reference' if image.is_reference else 'design', 'download', image.uploaded_by_id) else None,
                'thumbnail': url + '?thumbnail=1' if kind == 'image' and image.thumbnail else None,
                'size': image.file_size or None, 'uploader': image.uploaded_by.username if image.uploaded_by else '',
                'date': timezone.localtime(image.uploaded_at).strftime('%b %d, %Y %H:%M') if image.uploaded_at else '',
                'uploaded_at': image.uploaded_at.isoformat() if image.uploaded_at else None,
                'cycle': approvals[0].cycle if approvals else None, 'remarks_allowed': can_read_remarks, 'history': history,
                'approval_status': outcome, 'approval_label': dict(PatternDesignImage.APPROVAL_CHOICES)[outcome],
                'workspace_url': reverse('design_approval_detail', args=[image.pk]) + '?workspace=comparison' if activity_granted(request.user, 'design_approval.view') and _can_user_access_designer_approvals(request.user) and not (profile and profile.role == WorkflowRoles.FREELANCE_3D_DESIGNER and image.uploaded_by_id != request.user.pk) else None}
    references, uploads = [], []
    files = list(files)
    for image in files:
        (references if image.is_reference else uploads).append(serialize(image))
    latest_upload = latest_designer_upload(files)
    identity = vehicle_identity(vehicle)
    return JsonResponse({'selected_id': selected.pk, 'vehicle': identity['label'], 'pattern': identity['pattern'],
                         'identity': identity['full'], 'vehicle_id': vehicle.pk if vehicle else None,
                         'folder_id': selected.folder_id if not vehicle else None,
                         'latest_upload_id': latest_upload.pk if latest_upload else None,
                         'references': references, 'uploads': uploads, 'approval_heading': _comparison_approval_heading(request.user)})


@login_required
@never_cache
@require_GET
def design_comparison_file(request, image_id):
    image = get_object_or_404(_comparison_visible_files(request.user), pk=image_id)
    kind, extension = _get_design_file_info(image.image.name)
    if (kind not in ('image', 'pdf') or request.GET.get('download') == '1') and not activity_scoped(request.user, 'reference' if image.is_reference else 'design', 'download', image.uploaded_by_id):
        raise PermissionDenied(_('File download is disabled.'))
    thumbnail = request.GET.get('thumbnail') == '1'
    if thumbnail and (kind != 'image' or not image.thumbnail):
        return HttpResponse(status=404)
    field = image.thumbnail if thumbnail else image.image
    if not field:
        return HttpResponse(status=404)
    try:
        content = design_file_storage(field.name).open(field.name, 'rb')
        content.seek(0, 2)
        size = content.tell()
        content.seek(0)
    except FileNotFoundError:
        return HttpResponse('File unavailable.', status=404)
    except Exception:
        logger.exception('Unable to open comparison file %s', image.pk)
        return HttpResponse('File temporarily unavailable.', status=503)
    import mimetypes
    content_type = ('application/pdf' if kind == 'pdf' else mimetypes.guess_type(field.name)[0]) if kind in ('image', 'pdf') else 'application/octet-stream'
    response = FileResponse(content, content_type=content_type or 'application/octet-stream',
                            as_attachment=request.GET.get('download') == '1' or kind not in ('image', 'pdf'),
                            filename=os.path.basename(image.title or field.name))
    from .services.private_media import apply_private_range
    return apply_private_range(request, response, content, size)


@login_required
@never_cache
@require_GET
def design_review_voice_audio(request, voice_id):
    if not _can_user_access_designer_approvals(request.user):
        raise PermissionDenied(_('You cannot access design reviews.'))
    visible = _visible_design_images_qs(request.user, PatternDesignImage.objects.all())
    profile = getattr(request.user, 'workflow_profile', None)
    if profile and profile.role == WorkflowRoles.FREELANCE_3D_DESIGNER:
        visible = visible.filter(uploaded_by=request.user)
    note = get_object_or_404(DesignReviewVoiceNote.objects.filter(approval__design_image__in=visible), pk=voice_id)
    try:
        content = design_file_storage(note.file.name).open(note.file.name, 'rb')
        content.seek(0, 2)
        size = content.tell()
        content.seek(0)
    except FileNotFoundError:
        return HttpResponse('Voice note is unavailable.', status=404)
    except Exception:
        logger.exception('Unable to read review voice note %s', note.pk)
        return HttpResponse('Voice note is temporarily unavailable.', status=503)
    requested = request.headers.get('Range')
    if requested:
        match = re.fullmatch(r'bytes=(\d*)-(\d*)', requested)
        try:
            if not match or not any(match.groups()):
                raise ValueError
            first, last = match.groups()
            start = int(first) if first else max(0, size - int(last))
            end = min(size - 1, int(last)) if first and last else size - 1
            if start >= size or start > end or (not first and int(last) <= 0):
                raise ValueError
        except ValueError:
            content.close()
            return HttpResponse(status=416, headers={'Content-Range': f'bytes */{size}'})
        content.seek(start)
        try:
            data = content.read(end - start + 1)
        finally:
            content.close()
        response = HttpResponse(data, status=206, content_type='audio/wav')
        response['Content-Range'] = f'bytes {start}-{end}/{size}'
        response['Content-Length'] = end - start + 1
    else:
        response = FileResponse(content, content_type='audio/wav', filename='review-voice.wav')
    response['Accept-Ranges'] = 'bytes'
    response['X-Content-Type-Options'] = 'nosniff'
    return response

@login_required
@gzip_page
def index(request):
    prof = getattr(request.user, 'workflow_profile', None)
    if prof and prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER:
        return redirect('car_details')
    # Get dashboard statistics
    visible_complaints = visible_complaints_for_user(request.user, Complaint.objects.all())
    today = now().date()
    month_from_date = today.replace(day=1).isoformat()
    next_month_start = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    month_to_date = (next_month_start - timedelta(days=1)).isoformat()
    summary_key = f'fabro:dashboard:v{cache_version()}:user:{request.user.pk}:{today:%Y%m}'
    summary = cache.get(summary_key)
    if summary is None:
        summary = visible_complaints.aggregate(
            total_complaints=Count('pk'),
            open_complaints=Count('pk', filter=Q(status='Open')),
            closed_complaints=Count('pk', filter=Q(status='Closed')),
            on_hold_complaints=Count('pk', filter=Q(status='On Hold')),
            pattern_complaints=Count('pk', filter=Q(complaint_type=ComplaintTypes.PATTERN)),
            production_complaints=Count('pk', filter=Q(complaint_type=ComplaintTypes.PRODUCTION)),
            quality_complaints=Count('pk', filter=Q(complaint_type=ComplaintTypes.QUALITY)),
            line_complaints=Count('pk', filter=Q(complaint_type=ComplaintTypes.LINE)),
            complaints_this_month=Count('pk', filter=Q(date__year=today.year, date__month=today.month)),
            resolved_this_month=Count('pk', filter=Q(
                status='Closed', closed_at__year=today.year, closed_at__month=today.month,
            )),
            pattern_this_month=Count('pk', filter=Q(
                complaint_type=ComplaintTypes.PATTERN, date__year=today.year, date__month=today.month,
            )),
            production_this_month=Count('pk', filter=Q(
                complaint_type=ComplaintTypes.PRODUCTION, date__year=today.year, date__month=today.month,
            )),
            quality_this_month=Count('pk', filter=Q(
                complaint_type=ComplaintTypes.QUALITY, date__year=today.year, date__month=today.month,
            )),
            line_this_month=Count('pk', filter=Q(
                complaint_type=ComplaintTypes.LINE, date__year=today.year, date__month=today.month,
            )),
        )
        summary.update({
            'total_vehicles': YearRange.objects.count(),
            'total_skus': SKU.objects.count(),
            'total_settings': MasterSetting.objects.count(),
            'month_from_date': month_from_date,
            'month_to_date': month_to_date,
        })
        cache.set(summary_key, summary, settings.DASHBOARD_CACHE_TTL)
    unread_notifications_qs = Notification.objects.filter(
        recipient=request.user,
        is_read=False,
    ).select_related('complaint')
    unread_notification_count = unread_notifications_qs.count()
    unread_notifications = list(unread_notifications_qs[:4])
    current_profile = get_user_profile(request.user)
    is_approver = bool(current_profile and current_profile.role == WorkflowRoles.APPROVER)
    is_admin = bool(request.user.is_superuser or (current_profile and current_profile.role == WorkflowRoles.ADMIN))
    is_approver_or_admin = is_approver or is_admin

    active_approval_workflow_statuses = [
        WorkflowStatuses.AWAITING_APPROVAL,
        WorkflowStatuses.PARTIALLY_APPROVED,
        WorkflowStatuses.AWAITING_EXECUTION_VERIFICATION,
        WorkflowStatuses.EXECUTION_PARTIALLY_VERIFIED,
    ]

    pending_approvals_list = []
    pending_approvals_total = 0

    if is_approver:
        approvals_qs = ComplaintApproval.objects.filter(
            approver_user=request.user,
            status=DecisionStatuses.PENDING,
            complaint__workflow_status__in=active_approval_workflow_statuses,
        ).select_related(
            'complaint__brand',
            'complaint__model',
            'complaint__sub_model',
            'complaint__year',
            'complaint__person',
            'complaint__sku',
            'approver_user',
        ).order_by('-pk')
        pending_approvals_total = approvals_qs.count()
        pending_approval_count = pending_approvals_total
        pending_approvals_list = list(approvals_qs[:10])
    elif is_admin:
        approvals_qs = ComplaintApproval.objects.filter(
            status=DecisionStatuses.PENDING,
            complaint__workflow_status__in=active_approval_workflow_statuses,
        ).select_related(
            'complaint__brand',
            'complaint__model',
            'complaint__sub_model',
            'complaint__year',
            'complaint__person',
            'complaint__sku',
            'approver_user',
        ).order_by('-pk')
        pending_approvals_total = approvals_qs.count()
        pending_approval_count = pending_approvals_total
        pending_approvals_list = list(approvals_qs[:10])
    else:
        pending_approval_count = 0

    complaints_limit = 10 if is_approver_or_admin else 15

    context = {
        **summary,
        'dashboard_notifications': unread_notifications[:4],
        'unread_notification_count': unread_notification_count,
        'pending_approval_count': pending_approval_count,
        'is_approver_or_admin': is_approver_or_admin,
        'pending_approvals_list': pending_approvals_list,
        'pending_approvals_total': pending_approvals_total,
        'recent_complaints': visible_complaints.select_related(
            'brand', 'model', 'sub_model', 'year', 'person', 'sku',
            'channel', 'assigned_factory_executive', 'material', 'series'
        ).annotate(
            sort_weight=Case(
                When(status='Closed', then=Value(1)),
                When(workflow_status='closed', then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        ).order_by('sort_weight', '-date')[:complaints_limit],
    }
    request._fabro_badges = {'pending_approvals_count': pending_approval_count}
    return render(request, 'management/index.html', context)


def _get_pagination_bubbles(current_page, total_pages, on_each_side=2, on_ends=1):
    """Generate page numbers and ellipsis indicators for pagination bubbles."""
    if total_pages <= (on_each_side * 2 + on_ends * 2 + 1):
        return list(range(1, total_pages + 1))
    pages = set()
    for p in range(1, on_ends + 1):
        pages.add(p)
    for p in range(total_pages - on_ends + 1, total_pages + 1):
        pages.add(p)
    for p in range(max(1, current_page - on_each_side), min(total_pages, current_page + on_each_side) + 1):
        pages.add(p)
    sorted_pages = sorted(list(pages))
    result = []
    prev = None
    for p in sorted_pages:
        if prev is not None:
            if p - prev == 2:
                result.append(prev + 1)
            elif p - prev > 2:
                result.append('...')
        result.append(p)
        prev = p
    return result


@login_required
@ensure_csrf_cookie
@gzip_page
def car_details(request):
    from management.services.design_status import can_view_status, status_context, status_visible_count, vehicle_identity
    if request.method == 'GET' and request.GET.get('status_fragment') == '1':
        response = render(request, 'management/includes/design_status_table.html', status_context(request))
        response['Cache-Control'] = 'private, no-store'
        return response
    if request.method == 'GET' and request.GET.get('status_count') == '1':
        if not can_view_status(request.user):
            raise PermissionDenied('3D design access is disabled.')
        response = JsonResponse({'count': status_visible_count(request)})
        response['Cache-Control'] = 'private, no-store'
        return response
    search_query = request.GET.get('search', '').strip()
    search_column = (request.GET.get('search_by') or request.GET.get('column', 'all')).strip()
    show_duplicate_modal = False
    show_layout_code_error_modal = False
    conflicting_car = None
    form = CarDetailsForm()

    if request.method == "POST":
        if not _can_manage_catalog(request.user):
            raise PermissionDenied('Only staff users can add vehicles.')
        form = CarDetailsForm(request.POST, request.FILES)
        if form.is_valid():
            layout_code = form.cleaned_data["layout_code"]
            brand_name = form.cleaned_data["brand_name"]
            brand_logo = form.cleaned_data.get("brand_logo")
            model_name = form.cleaned_data["model_name"]
            sub_model_name = form.cleaned_data["sub_model_name"] or '-'
            year_start = form.cleaned_data["year_start"]
            year_end = form.cleaned_data["year_end"]
            br = form.cleaned_data.get("br", "")
            number_of_seats = form.cleaned_data["number_of_seats"]
            number_of_doors = form.cleaned_data["number_of_doors"]

            brand, created = Brand.objects.get_or_create(name=brand_name)

            # Update brand logo if provided
            if brand_logo:
                brand.logo = brand_logo
                brand.save()

            model, model_created = Model.objects.get_or_create(brand=brand, name=model_name)
            sub_model, sub_model_created = SubModel.objects.get_or_create(model=model, name=sub_model_name)

            # ✅ Check for layout code duplication
            if YearRange.objects.filter(layout_code=layout_code).exists():
                show_layout_code_error_modal = True

            # ✅ Check for year range overlap
            elif YearRange.objects.filter(
                sub_model=sub_model,
                year_start__lte=year_end,
                year_end__gte=year_start
            ).exists():
                show_duplicate_modal = True
                conflicting = YearRange.objects.filter(
                    sub_model=sub_model,
                    year_start__lte=year_end,
                    year_end__gte=year_start
                ).first()
                conflicting_car = {
                    "layout_code": conflicting.layout_code,
                    "brand": brand.name,
                    "model": model.name,
                    "sub_model": sub_model.name,
                    "year_start": conflicting.year_start,
                    "year_end": conflicting.year_end,
                    "number_of_seats": conflicting.number_of_seats,
                    "number_of_doors": conflicting.number_of_doors
                }

            else:
                x_code_val = (form.cleaned_data.get("x_code") or "").strip()
                fitting_conf_val = (form.cleaned_data.get("fitting_confirmation") or "").strip()
                serial_num_val = (form.cleaned_data.get("serial_number") or "").strip()
                new_yr = YearRange.objects.create(
                    sub_model=sub_model,
                    serial_number=serial_num_val,
                    year_start=year_start,
                    year_end=year_end,
                    br=br,
                    number_of_seats=number_of_seats,
                    number_of_doors=number_of_doors,
                    layout_code=layout_code or None,
                    x_code=x_code_val,
                    fitting_confirmation=fitting_conf_val,
                    drive=(form.cleaned_data.get("drive") or "").strip().upper(),
                    vehicle_country=form.cleaned_data.get("vehicle_country"),
                    measurement_country=form.cleaned_data.get("measurement_country")
                )
                PatternEditLog.objects.create(
                    year_range=new_yr,
                    pattern_serial=new_yr.serial_number or f"S{new_yr.id:04d}",
                    user=request.user,
                    action="created",
                    summary=f"Pattern created by {request.user.username}",
                )
                ActivityLog.objects.create(
                    user=request.user,
                    action="created",
                    object_type="Car",
                    object_name=f"{brand_name} {model_name} {sub_model_name} ({year_start}-{year_end})"
                )
                messages.success(request, _('Pattern added successfully.'))
                return redirect('car_details')

    new_search_enabled = True
    scoped_search_enabled = True

    # Sort by the persistent, zero-padded serial before pagination. Ordering by
    # creation id makes edited/imported serials appear randomly across pages.

    yr_qs = YearRange.objects.select_related(
        'sub_model__model__brand', 'vehicle_country', 'measurement_country'
    ).order_by('-serial_number', '-id')
    if search_query:
        if search_column in ('serial_number', 'serial_no', 'serial'):
            import re
            m = re.fullmatch(r'([a-zA-Z]?)(\d+)', search_query)
            if m:
                prefix = m.group(1).upper()
                target_num = int(m.group(2))
                formatted = f"{target_num:04d}"
                if prefix:
                    yr_qs = yr_qs.filter(serial_number__iexact=f"{prefix}{formatted}")
                else:
                    yr_qs = yr_qs.filter(serial_number__iendswith=formatted)
            else:
                yr_qs = yr_qs.filter(serial_number__icontains=search_query)
        elif search_column == 'x_code':
            yr_qs = yr_qs.filter(x_code__icontains=search_query)
        elif search_column == 'fitting_confirmation':
            yr_qs = yr_qs.filter(fitting_confirmation__icontains=search_query)
        elif search_column == 'layout_code':
            yr_qs = yr_qs.filter(Q(layout_code__icontains=search_query) | Q(x_code__icontains=search_query))
        elif search_column == 'brand':
            yr_qs = yr_qs.filter(sub_model__model__brand__name__icontains=search_query)
        elif search_column == 'model':
            yr_qs = yr_qs.filter(sub_model__model__name__icontains=search_query)
        elif search_column in ('variant',):
            yr_qs = yr_qs.filter(sub_model__name__icontains=search_query)
        elif search_column in ('sub_model', 'br'):
            yr_qs = yr_qs.filter(Q(br__icontains=search_query) | Q(sub_model__name__icontains=search_query))
        elif search_column == 'vehicle_country':
            yr_qs = yr_qs.filter(vehicle_country__name__icontains=search_query)
        elif search_column == 'measurement_country':
            yr_qs = yr_qs.filter(measurement_country__name__icontains=search_query)
        elif search_column == 'drive':
            yr_qs = yr_qs.filter(drive__icontains=search_query)
        else:
            yr_qs = yr_qs.filter(
                Q(serial_number__icontains=search_query) |
                Q(x_code__icontains=search_query) |
                Q(br__icontains=search_query) |
                Q(fitting_confirmation__icontains=search_query) |
                Q(layout_code__icontains=search_query) |
                Q(sub_model__model__brand__name__icontains=search_query) |
                Q(sub_model__model__name__icontains=search_query) |
                Q(sub_model__name__icontains=search_query) |
                Q(vehicle_country__name__icontains=search_query) |
                Q(measurement_country__name__icontains=search_query) |
                Q(drive__icontains=search_query)
            )

    # Each record renders a desktop row, mobile card, and editor controls.
    vehicle_paginator = Paginator(yr_qs, 20)
    vehicle_page = vehicle_paginator.get_page(request.GET.get('page'))
    can_see_pending_designs = _can_approve_design_assets(request.user) or (getattr(getattr(request.user, 'workflow_profile', None), 'role', '') == WorkflowRoles.FREELANCE_3D_DESIGNER)
    pending_car_ids = set()
    if can_see_pending_designs and vehicle_page.object_list:
        page_car_ids = [yr.id for yr in vehicle_page.object_list]
        pending_car_ids = set(
            _visible_design_images_qs(request.user, PatternDesignImage.objects.filter(
                approval_status='pending',
            )).filter(
                Q(vehicle_id__in=page_car_ids) | Q(folder__vehicle_id__in=page_car_ids)
            ).values_list('vehicle_id', flat=True)
        )
        pending_car_ids.update(
            _visible_design_images_qs(request.user, PatternDesignImage.objects.filter(
                approval_status='pending',
                folder__vehicle_id__in=page_car_ids,
            )).values_list('folder__vehicle_id', flat=True)
        )
    car_data = []
    for yr in vehicle_page.object_list:
        display_serial = yr.serial_number or f"S{yr.id:04d}"
        car_data.append({
            'design_heading': vehicle_identity(yr)['heading'],
            "serial_number": display_serial,
            "stored_serial_number": yr.serial_number or '',
            "layout_code": yr.layout_code,
            # X-code is source data. Never substitute the internal layout key,
            # because blank spreadsheet cells must remain blank in the UI.
            "x_code": yr.x_code or '-',
            "raw_x_code": yr.x_code or '',
            "fitting_confirmation": yr.fitting_confirmation or '-',
            "raw_fitting_confirmation": yr.fitting_confirmation or '',
            "id": yr.id,
            "brand_id": yr.sub_model.model.brand.id if yr.sub_model and yr.sub_model.model and yr.sub_model.model.brand else None,
            "brand": yr.sub_model.model.brand.name if yr.sub_model and yr.sub_model.model and yr.sub_model.model.brand else '',
            "brand_logo": yr.sub_model.model.brand.logo if yr.sub_model and yr.sub_model.model and yr.sub_model.model.brand else None,
            "model_id": yr.sub_model.model.id if yr.sub_model and yr.sub_model.model else None,
            "model": yr.sub_model.model.name if yr.sub_model and yr.sub_model.model else '',
            "sub_model_id": yr.sub_model.id if yr.sub_model else None,
            "sub_model": yr.sub_model.name if yr.sub_model else '',
            "raw_sub_model": yr.sub_model.name if (yr.sub_model and yr.sub_model.name != '-') else '',
            "year_start": yr.year_start,
            "year_end": yr.year_end,
            "br": yr.br or '-',
            "raw_br": yr.br or '',
            "seats": yr.number_of_seats,
            "doors": yr.number_of_doors,
            "vehicle_country": yr.vehicle_country.name if yr.vehicle_country else '-',
            "vehicle_country_id": yr.vehicle_country.id if yr.vehicle_country else None,
            "measurement_country": yr.measurement_country.name if yr.measurement_country else '-',
            "measurement_country_id": yr.measurement_country.id if yr.measurement_country else None,
            "drive": (yr.drive or '').strip().upper(),
            "has_pending_designs": (yr.id in pending_car_ids) if can_see_pending_designs else False,
        })

    countries = MasterSetting.objects.filter(category='Country').order_by('name')

    can_manage_catalog = _can_manage_catalog(request.user)
    next_serial_number = get_next_pattern_serial() if can_manage_catalog else 'S0001'
    pagination_params = request.GET.copy()
    pagination_params.pop('page', None)
    pagination_params['subwindow'] = 'patterns'
    pagination_bubbles = _get_pagination_bubbles(
        vehicle_page.number,
        vehicle_paginator.num_pages,
        on_each_side=2,
        on_ends=1
    )

    active_subwindow = (request.GET.get('subwindow') or request.GET.get('view') or 'patterns').strip().lower()
    if active_subwindow not in ('patterns', 'colors', '3d-status'):
        active_subwindow = 'patterns'

    color_search = (request.GET.get('color_search') or '').strip()
    color_search_by = (request.GET.get('color_search_by') or request.GET.get('color_by') or 'all').strip().lower()
    color_status_filter = (request.GET.get('color_status') or '').strip()
    color_qs = ColorMaster.objects.all().prefetch_related(
        'material_options__material',
        'material_options__variant'
    ).order_by('color_code', 'id')
    if not activity_granted(request.user, 'color.view'):
        color_qs = color_qs.none()
    if color_search:
        clean_q = color_search.lstrip('#').strip()
        if color_search_by == 'serial_number':
            color_qs = color_qs.filter(
                Q(color_code__icontains=clean_q) |
                Q(color_code__icontains=color_search)
            )
        elif color_search_by == 'name':
            color_qs = color_qs.filter(name__icontains=color_search)
        elif color_search_by == 'color_code':
            color_qs = color_qs.filter(
                Q(color_code__icontains=color_search) |
                Q(pantone_code__icontains=color_search)
            )
        elif color_search_by == 'hex_code':
            color_qs = color_qs.filter(
                Q(hex_code__icontains=color_search) |
                Q(hex_code__icontains=f"#{clean_q}")
            )
        elif color_search_by == 'rgb_code':
            color_qs = color_qs.filter(rgb_code__icontains=color_search)
        elif color_search_by == 'material_series':
            color_qs = color_qs.filter(
                Q(material_series__icontains=color_search) |
                Q(color_category__icontains=color_search)
            )
        elif color_search_by == 'status':
            color_qs = color_qs.filter(status__iexact=color_search)
        elif color_search_by == 'compatible_models':
            color_qs = color_qs.filter(compatible_models__icontains=color_search)
        else:
            color_qs = color_qs.filter(
                Q(name__icontains=color_search) |
                Q(color_code__icontains=clean_q) |
                Q(color_code__icontains=color_search) |
                Q(hex_code__icontains=color_search) |
                Q(hex_code__icontains=f"#{clean_q}") |
                Q(pantone_code__icontains=color_search) |
                Q(rgb_code__icontains=color_search) |
                Q(color_category__icontains=color_search) |
                Q(material_series__icontains=color_search) |
                Q(compatible_models__icontains=color_search) |
                Q(status__icontains=color_search)
            )
    if color_status_filter:
        color_qs = color_qs.filter(status__iexact=color_status_filter)

    colors_list = list(color_qs)
    for c in colors_list:
        if not c.rgb_code and c.hex_code:
            h = c.hex_code.lstrip('#')
            if len(h) == 6:
                try:
                    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
                    c.derived_rgb = f"{r}, {g}, {b}"
                except ValueError:
                    c.derived_rgb = ""
            else:
                c.derived_rgb = ""
        else:
            c.derived_rgb = c.rgb_code or ""

        if not c.cmyk_code and (c.rgb_code or c.derived_rgb):
            rgb_str = c.rgb_code or c.derived_rgb
            try:
                parts = [int(p.strip()) for p in rgb_str.split(',') if p.strip()]
                if len(parts) == 3:
                    r_norm, g_norm, b_norm = parts[0] / 255.0, parts[1] / 255.0, parts[2] / 255.0
                    k = 1.0 - max(r_norm, g_norm, b_norm)
                    if k >= 1.0:
                        c_val, m_val, y_val = 0, 0, 0
                    else:
                        c_val = round((1.0 - r_norm - k) / (1.0 - k) * 100)
                        m_val = round((1.0 - g_norm - k) / (1.0 - k) * 100)
                        y_val = round((1.0 - b_norm - k) / (1.0 - k) * 100)
                    k_val = round(k * 100)
                    c.derived_cmyk = f"{c_val}, {m_val}, {y_val}, {k_val}"
                else:
                    c.derived_cmyk = ""
            except Exception:
                c.derived_cmyk = ""
        else:
            c.derived_cmyk = c.cmyk_code or ""

    material_settings = MasterSetting.objects.filter(category='Material').prefetch_related('variants').order_by('name')
    materials_catalog = [
        {
            'id': m.id,
            'name': m.name,
            'variants': [{'id': v.id, 'name': v.name} for v in m.variants.all()]
        }
        for m in material_settings
    ]

    total_colors_count = ColorMaster.objects.count() if activity_granted(request.user,'color.view') else 0
    can_list_patterns = activity_granted(request.user,'pattern.list')
    total_patterns_count = YearRange.objects.count() if can_list_patterns else 0

    user_profile = get_user_profile(request.user)
    is_designer_user = bool(user_profile and user_profile.role == WorkflowRoles.FREELANCE_3D_DESIGNER)
    user_approval_role = getattr(user_profile, 'approval_role', '')

    can_view_3d_status = can_view_status(request.user)
    if active_subwindow == '3d-status':
        status_ctx = status_context(request)
        total_status_count = (
            status_visible_count(request)
            if status_ctx.get('status_search')
            else status_ctx['status_total_count']
        )
    else:
        status_ctx = {}
        total_status_count = status_visible_count(request) if can_view_3d_status else None

    response = render(request, 'management/car_details.html', {
        **status_ctx,
        'can_view_3d_status': can_view_3d_status,
        'total_status_count': total_status_count,
        'form': form,
        'car_data': car_data if can_list_patterns else [],
        'can_list_patterns': can_list_patterns,
        'can_view_colors': activity_granted(request.user,'color.view'),
        'countries': countries,
        'next_serial_number': next_serial_number,
        'show_duplicate_modal': show_duplicate_modal,
        'show_layout_code_error_modal': show_layout_code_error_modal,
        'conflicting_car': conflicting_car,
        'search_query': search_query,
        'search_column': search_column,
        'search_by': search_column,
        'new_search_enabled': new_search_enabled,
        'scoped_search_enabled': scoped_search_enabled,
        'can_manage_catalog': can_manage_catalog,
        'can_manage_design_assets': can_user_manage_design_assets(request.user),
        'can_delete_design_assets': _can_delete_design_assets(request.user),
        'can_upload_reference_images': _can_upload_reference_images(request.user, check_activity=False),
        'can_upload_3d_designs': _can_upload_3d_designs(request.user, check_activity=False),
        'can_approve_designs': _can_approve_design_assets(request.user),
        'is_designer': is_designer_user,
        'user_approval_role': user_approval_role,
        'page_obj': vehicle_page if can_list_patterns else Paginator([],50).get_page(1),
        'pagination_bubbles': pagination_bubbles if can_list_patterns else [],
        'pagination_querystring': pagination_params.urlencode(),
        'colors': colors_list,
        'total_colors_count': total_colors_count,
        'total_patterns_count': total_patterns_count,
        'active_subwindow': active_subwindow,
        'color_search': color_search,
        'color_search_by': color_search_by,
        'color_status_filter': color_status_filter,
        'materials_catalog': materials_catalog,
        'materials_catalog_json': json.dumps(materials_catalog),
    })
    if active_subwindow == '3d-status':
        response['Cache-Control'] = 'private, no-store'
    return response


@login_required
@require_POST
def create_color_api(request):
    if not _can_manage_catalog(request.user):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    name = (request.POST.get('name') or '').strip()
    color_code = (request.POST.get('color_code') or '').strip().upper()
    hex_code = (request.POST.get('hex_code') or '#000000').strip()
    pantone_code = (request.POST.get('pantone_code') or '').strip()
    rgb_code = (request.POST.get('rgb_code') or '').strip()
    cmyk_code = (request.POST.get('cmyk_code') or '').strip()
    color_category = (request.POST.get('color_category') or request.POST.get('material_series') or '').strip()
    material_series = (request.POST.get('material_series') or color_category).strip()
    compatible_models = (request.POST.get('compatible_models') or '').strip()
    status = (request.POST.get('status') or 'Active').strip()

    if not re.fullmatch(r'#?(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})', hex_code):
        return JsonResponse({'status': 'error', 'message': _('Enter a valid HEX color.')}, status=400)
    if status not in dict(ColorMaster.STATUS_CHOICES):
        return JsonResponse({'status': 'error', 'message': _('Invalid color status.')}, status=400)
    for value, limit in ((name, 100), (color_code, 50), (pantone_code, 50),
                         (rgb_code, 50), (cmyk_code, 50), (color_category, 100),
                         (material_series, 100), (compatible_models, 255)):
        if len(value) > limit:
            return JsonResponse({'status': 'error', 'message': _('A color field is too long.')}, status=400)

    if not name:
        return JsonResponse({'status': 'error', 'message': _('Color name is required.')}, status=400)
    if not color_code:
        last = ColorMaster.objects.order_by('-id').first()
        next_code = 101 + (last.id if last else 0)
        while ColorMaster.objects.filter(color_code=f'FAB-{next_code}').exists():
            next_code += 1
        color_code = f'FAB-{next_code}'

    if ColorMaster.objects.filter(color_code=color_code).exists():
        return JsonResponse({'status': 'error', 'message': _('Color code already exists.')}, status=400)

    if not hex_code.startswith('#'):
        hex_code = f"#{hex_code}"

    with transaction.atomic():
        color = ColorMaster.objects.create(
            name=name,
            color_code=color_code,
            hex_code=hex_code,
            pantone_code=pantone_code,
            rgb_code=rgb_code,
            cmyk_code=cmyk_code,
            color_category=color_category,
            material_series=material_series,
            compatible_models=compatible_models,
            status=status,
        )
        material_options_raw = request.POST.get('material_options')
        if material_options_raw:
            try:
                parsed_opts = json.loads(material_options_raw)
                if isinstance(parsed_opts, list):
                    for opt in parsed_opts:
                        mat_id = opt.get('material_id')
                        var_id = opt.get('variant_id')
                        if mat_id and var_id:
                            if MaterialVariant.objects.filter(id=var_id, material_id=mat_id).exists():
                                ColorMaterialOption.objects.get_or_create(
                                    color=color,
                                    material_id=mat_id,
                                    variant_id=var_id
                                )
            except (ValueError, TypeError):
                pass

    ActivityLog.objects.create(
        user=request.user,
        action='created',
        object_type='Color',
        object_name=f"{color.name} ({color.color_code})",
    )
    return JsonResponse({
        'status': 'success',
        'color': {
            'id': color.id,
            'name': color.name,
            'color_code': color.color_code,
            'hex_code': color.hex_code,
            'pantone_code': color.pantone_code,
            'rgb_code': color.rgb_code,
            'cmyk_code': color.cmyk_code,
            'color_category': color.color_category,
            'material_series': color.material_series,
            'compatible_models': color.compatible_models,
            'status': color.status,
            'material_options': [
                {
                    'id': opt.id,
                    'material_id': opt.material_id,
                    'material_name': opt.material.name,
                    'variant_id': opt.variant_id,
                    'variant_name': opt.variant.name,
                }
                for opt in color.material_options.select_related('material', 'variant').all()
            ]
        }
    })


@login_required
@require_POST
def update_color_api(request, color_id):
    if not _can_manage_catalog(request.user):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    color = get_object_or_404(ColorMaster, id=color_id)
    name = (request.POST.get('name') or '').strip()
    color_code = (request.POST.get('color_code') or '').strip().upper()
    hex_code = (request.POST.get('hex_code') or '').strip()
    pantone_code = (request.POST.get('pantone_code') or '').strip()
    rgb_code = (request.POST.get('rgb_code') or '').strip()
    cmyk_code = (request.POST.get('cmyk_code') or '').strip()
    color_category = (request.POST.get('color_category') or request.POST.get('material_series') or '').strip()
    material_series = (request.POST.get('material_series') or color_category).strip()
    compatible_models = (request.POST.get('compatible_models') or '').strip()
    status = (request.POST.get('status') or '').strip()

    if hex_code and not re.fullmatch(r'#?(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})', hex_code):
        return JsonResponse({'status': 'error', 'message': _('Enter a valid HEX color.')}, status=400)
    if status and status not in dict(ColorMaster.STATUS_CHOICES):
        return JsonResponse({'status': 'error', 'message': _('Invalid color status.')}, status=400)
    for value, limit in ((name, 100), (color_code, 50), (pantone_code, 50),
                         (rgb_code, 50), (cmyk_code, 50), (color_category, 100),
                         (material_series, 100), (compatible_models, 255)):
        if len(value) > limit:
            return JsonResponse({'status': 'error', 'message': _('A color field is too long.')}, status=400)

    if name:
        color.name = name
    if color_code and color_code != color.color_code:
        if ColorMaster.objects.filter(color_code=color_code).exclude(id=color.id).exists():
            return JsonResponse({'status': 'error', 'message': _('Color code already exists.')}, status=400)
        color.color_code = color_code
    if hex_code:
        if not hex_code.startswith('#'):
            hex_code = f"#{hex_code}"
        color.hex_code = hex_code
    if pantone_code is not None:
        color.pantone_code = pantone_code
    if rgb_code is not None:
        color.rgb_code = rgb_code
    if cmyk_code is not None:
        color.cmyk_code = cmyk_code
    if 'color_category' in request.POST or 'material_series' in request.POST:
        color.color_category = color_category
    color.material_series = material_series
    color.compatible_models = compatible_models
    if status in ('Active', 'Sampling', 'Discontinued'):
        color.status = status

    material_options_raw = request.POST.get('material_options')
    with transaction.atomic():
        color.save()
        if material_options_raw is not None:
            try:
                parsed_opts = json.loads(material_options_raw)
                if isinstance(parsed_opts, list):
                    ColorMaterialOption.objects.filter(color=color).delete()
                    for opt in parsed_opts:
                        mat_id = opt.get('material_id')
                        var_id = opt.get('variant_id')
                        if mat_id and var_id:
                            if MaterialVariant.objects.filter(id=var_id, material_id=mat_id).exists():
                                ColorMaterialOption.objects.get_or_create(
                                    color=color,
                                    material_id=mat_id,
                                    variant_id=var_id
                                )
            except (ValueError, TypeError):
                pass

    ActivityLog.objects.create(
        user=request.user,
        action='updated',
        object_type='Color',
        object_name=f"{color.name} ({color.color_code})",
    )
    return JsonResponse({
        'status': 'success',
        'color': {
            'id': color.id,
            'name': color.name,
            'color_code': color.color_code,
            'hex_code': color.hex_code,
            'pantone_code': color.pantone_code or '',
            'rgb_code': color.rgb_code or '',
            'cmyk_code': color.cmyk_code or '',
            'color_category': color.color_category or '',
            'material_series': color.material_series or '',
            'compatible_models': color.compatible_models or '',
            'status': color.status,
            'material_options': [
                {
                    'id': opt.id,
                    'material_id': opt.material_id,
                    'material_name': opt.material.name,
                    'variant_id': opt.variant_id,
                    'variant_name': opt.variant.name,
                }
                for opt in color.material_options.select_related('material', 'variant').all()
            ]
        }
    })


@login_required
@require_POST
def delete_color_api(request, color_id):
    if not _can_manage_catalog(request.user):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    color = get_object_or_404(ColorMaster, id=color_id)
    color_name = f"{color.name} ({color.color_code})"
    color.delete()
    ActivityLog.objects.create(
        user=request.user,
        action='deleted',
        object_type='Color',
        object_name=color_name,
    )
    return JsonResponse({'status': 'success'})


@login_required
def master_colors_api(request):
    """
    Authoritative JSON endpoint providing master leather colors for global selection across FABRO.
    Query parameters:
      - include_archived: bool (default False, only active colors returned)
      - include_id: int (specific color ID to include even if archived, preserving historical records)
      - q: search term filtering name, code, hex, or series
    """
    include_archived = request.GET.get('include_archived', '').lower() in ('true', '1', 'yes')
    include_color_id = request.GET.get('include_id')
    try:
        include_color_id = int(include_color_id) if include_color_id else None
    except (ValueError, TypeError):
        include_color_id = None

    search_query = request.GET.get('q', '').strip()

    from management.services.color_service import get_master_colors_for_selection, serialize_color_for_picker

    colors_qs = get_master_colors_for_selection(
        include_archived=include_archived,
        include_color_id=include_color_id,
        search_query=search_query
    )

    data = [serialize_color_for_picker(c) for c in colors_qs]
    return JsonResponse({'status': 'success', 'count': len(data), 'colors': data})




@login_required
def pattern_vehicle_list_api(request):
    """Small server-filtered catalogue response for progressive UI consumers."""
    search = request.GET.get('search', '').strip()[:100]
    queryset = YearRange.objects.select_related(
        'sub_model__model__brand', 'vehicle_country', 'measurement_country'
    ).annotate(
        has_pending_designs=Exists(
            PatternDesignImage.objects.filter(
                Q(vehicle_id=OuterRef('pk')) | Q(folder__vehicle_id=OuterRef('pk')),
                approval_status='pending',
            )
        )
    ).order_by('-serial_number', '-id')
    if search:
        queryset = queryset.filter(
            Q(serial_number__icontains=search)
            | Q(layout_code__icontains=search)
            | Q(x_code__icontains=search)
            | Q(br__icontains=search)
            | Q(sub_model__model__brand__name__icontains=search)
            | Q(sub_model__model__name__icontains=search)
            | Q(sub_model__name__icontains=search)
        )
    can_see_pending = _can_approve_design_assets(request.user) or (getattr(getattr(request.user, 'workflow_profile', None), 'role', '') == WorkflowRoles.FREELANCE_3D_DESIGNER)
    page = Paginator(queryset, 50).get_page(request.GET.get('page'))
    results = [{
        'id': vehicle.pk,
        'serial_number': vehicle.serial_number or f"S{vehicle.pk:04d}",
        'layout_code': vehicle.layout_code,
        'x_code': vehicle.x_code,
        'brand': vehicle.sub_model.model.brand.name,
        'model': vehicle.sub_model.model.name,
        'sub_model': vehicle.sub_model.name,
        'year_start': vehicle.year_start,
        'year_end': vehicle.year_end,
        'br': vehicle.br,
        'drive': (vehicle.drive or '').strip().upper(),
        'has_pending_designs': bool(getattr(vehicle, 'has_pending_designs', False)) if can_see_pending else False,
    } for idx, vehicle in enumerate(page.object_list)]
    return JsonResponse({
        'results': results,
        'count': page.paginator.count,
        'page': page.number,
        'pages': page.paginator.num_pages,
        'has_next': page.has_next(),
        'has_previous': page.has_previous(),
    })


@login_required
def pattern_vehicle_count_api(request):
    return JsonResponse({'count': YearRange.objects.count()})


@login_required
@require_POST
@transaction.atomic
def delete_car_detail(request, year_range_id):
    if not _can_manage_catalog(request.user):
        raise PermissionDenied('Only staff users can delete vehicles.')
    year_range = get_object_or_404(YearRange, id=year_range_id)
    brand_name = year_range.sub_model.model.brand.name if year_range.sub_model else ''
    model_name = year_range.sub_model.model.name if year_range.sub_model else ''
    sub_model_name = year_range.sub_model.name if year_range.sub_model else ''
    year_start = year_range.year_start
    year_end = year_range.year_end

    from .services.activity_permissions import protect_vehicle_files
    protect_vehicle_files([year_range.pk], request.user)
    year_range.delete()
    messages.success(request, _('Vehicle deleted successfully.'))
    ActivityLog.objects.create(
        user=request.user,
        action="deleted",
        object_type="Car",
        object_name=f"{brand_name} {model_name} {sub_model_name} ({year_start}-{year_end})"
    )
    return redirect('car_details')


@login_required
@require_POST
def update_fitting_confirmation_api(request, year_range_id):
    if not _can_manage_catalog(request.user):
        return JsonResponse({"success": False, "error": _("Permission denied.")}, status=403)

    year_range = get_object_or_404(YearRange, id=year_range_id)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        data = request.POST

    fitting_val = (data.get("fitting_confirmation") or "").strip()

    # Allowed choices
    allowed_choices = ['Confirmed', 'Pending', 'Rework', 'Sampling', '']
    if fitting_val not in allowed_choices:
        return JsonResponse({"success": False, "error": _("Invalid fitting confirmation value.")}, status=400)

    year_range.fitting_confirmation = fitting_val
    year_range.save()

    brand_name = year_range.sub_model.model.brand.name if year_range.sub_model and year_range.sub_model.model and year_range.sub_model.model.brand else ''
    model_name = year_range.sub_model.model.name if year_range.sub_model and year_range.sub_model.model else ''

    ActivityLog.objects.create(
        user=request.user,
        action="updated",
        object_type="Fitting Confirmation",
        object_name=f"{brand_name} {model_name} -> {fitting_val or 'Cleared'}"
    )

    PatternEditLog.objects.create(
        year_range=year_range,
        pattern_serial=year_range.serial_number or f"S{year_range.id:04d}",
        user=request.user,
        action="fitting_updated",
        summary=f"Fitting confirmation updated to {fitting_val or 'Cleared'}",
        details={'fitting_confirmation': {'new': fitting_val}}
    )

    return JsonResponse({
        "success": True,
        "id": year_range.id,
        "fitting_confirmation": fitting_val,
        "message": _("Fitting confirmation updated successfully.")
    })


@login_required
@require_POST
def update_vehicle_country_api(request, year_range_id):
    if not _can_manage_catalog(request.user):
        return JsonResponse({"success": False, "error": _("Permission denied.")}, status=403)

    year_range = get_object_or_404(YearRange, id=year_range_id)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        data = request.POST

    val = (data.get("vehicle_country") or "").strip()
    allowed_choices = {'GCC', 'USA', 'Europe', 'North America', 'India', 'China', ''}
    matched_val = ''
    for choice in allowed_choices:
        if choice.lower() == val.lower():
            matched_val = choice
            break
    else:
        return JsonResponse({"success": False, "error": _("Invalid Vehicle Country value.")}, status=400)

    if matched_val:
        country_obj, _created = MasterSetting.objects.get_or_create(category='Country', name=matched_val)
        year_range.vehicle_country = country_obj
    else:
        year_range.vehicle_country = None

    year_range.save()

    brand_name = year_range.sub_model.model.brand.name if year_range.sub_model and year_range.sub_model.model and year_range.sub_model.model.brand else ''
    model_name = year_range.sub_model.model.name if year_range.sub_model and year_range.sub_model.model else ''

    ActivityLog.objects.create(
        user=request.user,
        action="updated",
        object_type="Vehicle Country",
        object_name=f"{brand_name} {model_name} -> {matched_val or 'Cleared'}"
    )

    PatternEditLog.objects.create(
        year_range=year_range,
        pattern_serial=year_range.serial_number or f"S{year_range.id:04d}",
        user=request.user,
        action="vehicle_country_updated",
        summary=f"Vehicle Country updated to {matched_val or 'Cleared'}",
        details={'vehicle_country': {'new': matched_val}}
    )

    return JsonResponse({
        "success": True,
        "id": year_range.id,
        "vehicle_country": year_range.vehicle_country.name if year_range.vehicle_country else "",
        "message": _("Vehicle Country updated successfully.")
    })


@login_required
@require_POST
def update_measurement_country_api(request, year_range_id):
    if not _can_manage_catalog(request.user):
        return JsonResponse({"success": False, "error": _("Permission denied.")}, status=403)

    year_range = get_object_or_404(YearRange, id=year_range_id)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        data = request.POST

    val = (data.get("measurement_country") or "").strip()
    if val.lower() == 'north armerica':
        val = 'North America'
    allowed_choices = {'KSA', 'Oman', 'Qatar', 'India', 'North America', ''}
    matched_val = ''
    for choice in allowed_choices:
        if choice.lower() == val.lower():
            matched_val = choice
            break
    else:
        return JsonResponse({"success": False, "error": _("Invalid Measurement Country value.")}, status=400)

    if matched_val:
        country_obj, _created = MasterSetting.objects.get_or_create(category='Country', name=matched_val)
        year_range.measurement_country = country_obj
    else:
        year_range.measurement_country = None

    year_range.save()

    brand_name = year_range.sub_model.model.brand.name if year_range.sub_model and year_range.sub_model.model and year_range.sub_model.model.brand else ''
    model_name = year_range.sub_model.model.name if year_range.sub_model and year_range.sub_model.model else ''

    ActivityLog.objects.create(
        user=request.user,
        action="updated",
        object_type="Measurement Country",
        object_name=f"{brand_name} {model_name} -> {matched_val or 'Cleared'}"
    )

    PatternEditLog.objects.create(
        year_range=year_range,
        pattern_serial=year_range.serial_number or f"S{year_range.id:04d}",
        user=request.user,
        action="measurement_country_updated",
        summary=f"Measured in country updated to {matched_val or 'Cleared'}",
        details={'measurement_country': {'new': matched_val}}
    )

    return JsonResponse({
        "success": True,
        "id": year_range.id,
        "measurement_country": year_range.measurement_country.name if year_range.measurement_country else "",
        "message": _("Measurement Country updated successfully.")
    })


@login_required
@require_POST
def update_drive_api(request, year_range_id):
    if not _can_manage_catalog(request.user):
        return JsonResponse({"success": False, "error": _("Permission denied.")}, status=403)

    content_type = (request.content_type or '').lower()
    if content_type.startswith('application/json'):
        try:
            data = json.loads(request.body.decode('utf-8'))
        except Exception:
            return JsonResponse({"success": False, "error": _("Invalid JSON payload.")}, status=400)
        if not isinstance(data, dict):
            return JsonResponse({"success": False, "error": _("Invalid JSON payload.")}, status=400)
    else:
        data = request.POST

    if "drive" not in data:
        return JsonResponse({"success": False, "error": _("Drive value is required.")}, status=400)

    try:
        val = _normalize_drive_value(data.get("drive"))
    except ValueError:
        return JsonResponse({"success": False, "error": _("Invalid Drive value.")}, status=400)

    has_expected = "expected_drive" in data and data.get("expected_drive") is not None
    expected_val = ""
    if has_expected:
        try:
            expected_val = _normalize_drive_value(data.get("expected_drive"))
        except ValueError:
            expected_val = (str(data.get("expected_drive")) or "").strip().upper()

    with transaction.atomic():
        year_range = get_object_or_404(
            YearRange.objects.select_for_update(of=('self',)).select_related('sub_model__model__brand'),
            id=year_range_id,
        )
        current_db_drive = (year_range.drive or "").strip().upper()
        if has_expected and current_db_drive != expected_val and val != current_db_drive:
            return JsonResponse({
                "success": False,
                "conflict": True,
                "current_drive": current_db_drive,
                "error": _("Drive was updated to %(current)s by another user. Please review and try again.") % {
                    "current": current_db_drive or _("None"),
                },
            }, status=409)

        if current_db_drive != val:
            year_range.drive = val
            year_range.save(update_fields=['drive'])

            brand_name = year_range.sub_model.model.brand.name if year_range.sub_model and year_range.sub_model.model and year_range.sub_model.model.brand else ''
            model_name = year_range.sub_model.model.name if year_range.sub_model and year_range.sub_model.model else ''

            ActivityLog.objects.create(
                user=request.user,
                action="updated",
                object_type="Drive",
                object_name=f"{brand_name} {model_name} -> {val or 'Cleared'}"
            )

            PatternEditLog.objects.create(
                year_range=year_range,
                pattern_serial=year_range.serial_number or f"S{year_range.id:04d}",
                user=request.user,
                action="drive_updated",
                summary=f"Drive updated to {val or 'Cleared'}",
                details={'drive': {'old': current_db_drive, 'new': val}}
            )

    return JsonResponse({
        "success": True,
        "id": year_range.id,
        "drive": (year_range.drive or "").strip().upper(),
        "message": _("Drive updated successfully.")
    })


@login_required
def get_next_pattern_serial_api(request):
    country_id = request.GET.get('country_id')
    country = None
    if country_id:
        try:
            country = MasterSetting.objects.filter(category='Country', id=country_id).first()
        except (ValueError, TypeError):
            pass

    next_serial = get_next_pattern_serial(country)
    return JsonResponse({'success': True, 'next_serial': next_serial})


def _notify_approvers_for_pattern_alteration(alteration, actor):
    """Notify users with approval roles (PM, OM, CAD, ED, MD) about a pattern alteration."""
    approver_users = User.objects.filter(
        Q(workflow_profile__role=WorkflowRoles.APPROVER) |
        Q(workflow_profile__approval_role__in=[
            ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD, ApprovalRoles.ED, ApprovalRoles.MD
        ])
    ).exclude(id=actor.id).distinct()

    if not approver_users.exists():
        approver_users = User.objects.filter(is_superuser=True).exclude(id=actor.id)

    for user in approver_users:
        Notification.objects.create(
            recipient=user,
            alteration=alteration,
            notification_type='pattern_approval',
            title=_('Pattern Master Alteration Request'),
            message=alteration.summary,
        )


@login_required
def pattern_logs_api(request, year_range_id):
    year_range = get_object_or_404(YearRange, id=year_range_id)
    logs = PatternEditLog.objects.filter(
        Q(year_range=year_range) | Q(pattern_serial=year_range.serial_number)
    ).select_related('user').order_by('-created_at')[:50]

    brand = year_range.sub_model.model.brand.name if year_range.sub_model and year_range.sub_model.model and year_range.sub_model.model.brand else ''
    model = year_range.sub_model.model.name if year_range.sub_model and year_range.sub_model.model else ''
    years = f"{year_range.year_start or ''}-{year_range.year_end or ''}".strip('-')

    log_data = []
    for log in logs:
        user_name = log.user.get_full_name() or log.user.username if log.user else _('System')
        desc = log.summary or log.action.capitalize()
        log_data.append({
            'id': log.id,
            'user': user_name,
            'action': log.action,
            'summary': desc,
            'description': desc,
            'details': log.details,
            'created_at': timezone.localtime(log.created_at).strftime('%Y-%m-%d %H:%M'),
            'date': timezone.localtime(log.created_at).strftime('%b %d, %Y'),
            'time': timezone.localtime(log.created_at).strftime('%H:%M'),
        })
    return JsonResponse({
        'status': 'success',
        'success': True,
        'serial_number': year_range.serial_number or f"S{year_range.pk:04d}",
        'pattern_title': f"{brand} {model} {years}".strip(),
        'logs': log_data,
    })


@login_required
@require_POST
def bulk_delete_patterns_api(request):
    if not _can_manage_catalog(request.user):
        return JsonResponse({'success': False, 'error': _('Only staff users can alter patterns.')}, status=403)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        data = request.POST

    pattern_ids = data.get('pattern_ids', [])
    if isinstance(pattern_ids, str):
        try:
            pattern_ids = json.loads(pattern_ids)
        except Exception:
            pattern_ids = [int(p) for p in pattern_ids.split(',') if p.strip().isdigit()]

    pattern_ids = [int(p) for p in pattern_ids if str(p).isdigit()]
    if not pattern_ids:
        return JsonResponse({'success': False, 'error': _('No patterns selected.')}, status=400)

    patterns = list(YearRange.objects.filter(id__in=pattern_ids).select_related('sub_model__model__brand'))
    if not patterns:
        return JsonResponse({'success': False, 'error': _('Selected patterns not found.')}, status=404)

    pattern_names = []
    for p in patterns:
        brand = p.sub_model.model.brand.name if p.sub_model and p.sub_model.model and p.sub_model.model.brand else ''
        model = p.sub_model.model.name if p.sub_model and p.sub_model.model else ''
        serial = p.serial_number or f"S{p.id:04d}"
        pattern_names.append(f"{serial} ({brand} {model})")

    count = len(patterns)
    summary_text = _("{user} requested deletion of {count} pattern(s): {patterns}").format(
        user=request.user.get_full_name() or request.user.username,
        count=count,
        patterns=", ".join(pattern_names[:5]) + ("..." if count > 5 else "")
    )

    action_type = 'delete' if count == 1 else 'bulk_delete'
    alteration = PatternAlteration.objects.create(
        requested_by=request.user,
        action_type=action_type,
        pattern_ids=[p.id for p in patterns],
        summary=summary_text,
        payload={'names': pattern_names},
        status='pending'
    )

    # Notify all approval roles with Approve/Reject buttons
    _notify_approvers_for_pattern_alteration(alteration, request.user)

    return JsonResponse({
        'success': True,
        'alteration_id': alteration.id,
        'message': _('Alteration request submitted. Approval notifications sent to approver roles.')
    })


@login_required
@require_POST
@transaction.atomic
def decide_pattern_alteration_api(request, alteration_id):
    profile = getattr(request.user, 'workflow_profile', None)
    is_approver = request.user.is_superuser or (
        profile and (
            profile.role == WorkflowRoles.APPROVER or
            profile.approval_role in [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD, ApprovalRoles.ED, ApprovalRoles.MD]
        )
    )
    if not is_approver:
        return JsonResponse({'success': False, 'error': _('Only approver accounts can decide pattern alterations.')}, status=403)

    alteration = get_object_or_404(PatternAlteration, id=alteration_id)
    if alteration.status != 'pending':
        return JsonResponse({'success': False, 'error': _('This alteration has already been decided.')}, status=400)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        data = request.POST

    decision = (data.get('decision') or data.get('action') or '').strip().lower()
    if decision not in ('approve', 'reject'):
        return JsonResponse({'success': False, 'error': _('Invalid decision choice.')}, status=400)

    if decision == 'approve':
        if alteration.action_type in ('delete', 'bulk_delete'):
            from .services.activity_permissions import protect_vehicle_files
            protect_vehicle_files(alteration.pattern_ids, request.user)
        alteration.status = 'approved'
        alteration.reviewed_by = request.user
        alteration.reviewed_at = now()
        alteration.save()

        # Execute deletion if delete or bulk_delete
        if alteration.action_type in ('delete', 'bulk_delete'):
            patterns = list(YearRange.objects.filter(id__in=alteration.pattern_ids).select_related('sub_model__model__brand'))
            for p in patterns:
                brand = p.sub_model.model.brand.name if p.sub_model and p.sub_model.model and p.sub_model.model.brand else ''
                model = p.sub_model.model.name if p.sub_model and p.sub_model.model else ''
                serial = p.serial_number or f"S{p.id:04d}"
                PatternEditLog.objects.create(
                    year_range=None,
                    pattern_serial=serial,
                    user=request.user,
                    action='deleted',
                    summary=f"{serial} ({brand} {model}) deleted via approval by {request.user.username}",
                )
                ActivityLog.objects.create(
                    user=request.user,
                    action="deleted",
                    object_type="Car",
                    object_name=f"{serial} {brand} {model}"
                )
                p.delete()

        Notification.objects.filter(alteration=alteration).update(is_read=True)

        return JsonResponse({
            'success': True,
            'status': 'approved',
            'message': _('Alteration approved and executed successfully.')
        })
    else:
        alteration.status = 'rejected'
        alteration.reviewed_by = request.user
        alteration.reviewed_at = now()
        alteration.rejection_reason = data.get('reason', '')
        alteration.save()

        Notification.objects.filter(alteration=alteration).update(is_read=True)

        return JsonResponse({
            'success': True,
            'status': 'rejected',
            'message': _('Alteration rejected.')
        })


@login_required
def edit_car_detail(request, car_id):
    if not _can_manage_catalog(request.user):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.POST.get('is_ajax') == '1':
            return JsonResponse({'success': False, 'error': _('Only staff users can edit vehicles.')}, status=403)
        raise PermissionDenied('Only staff users can edit vehicles.')
    year_range = get_object_or_404(YearRange, id=car_id)
    existing_logo = year_range.sub_model.model.brand.logo if (year_range.sub_model and year_range.sub_model.model and year_range.sub_model.model.brand) else None

    # Prepopulate form values
    initial_data = {
        'serial_number': year_range.serial_number,
        'layout_code': year_range.layout_code,
        'x_code': year_range.x_code,
        'fitting_confirmation': year_range.fitting_confirmation,
        'brand_name': year_range.sub_model.model.brand.name if year_range.sub_model else '',
        'model_name': year_range.sub_model.model.name if year_range.sub_model else '',
        'sub_model_name': year_range.sub_model.name if year_range.sub_model else '',
        'year_start': year_range.year_start,
        'year_end': year_range.year_end,
        'br': year_range.br,
        'number_of_seats': year_range.number_of_seats,
        'number_of_doors': year_range.number_of_doors,
        'vehicle_country': year_range.vehicle_country,
        'measurement_country': year_range.measurement_country,
        'drive': year_range.drive,
    }

    countries = MasterSetting.objects.filter(category='Country').order_by('name')

    if request.method == "POST":
        is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.POST.get('is_ajax') == '1'
        form = CarDetailsForm(request.POST, request.FILES)
        if form.is_valid():
            layout_code = (form.cleaned_data.get("layout_code") or "").strip()
            x_code = (form.cleaned_data.get("x_code") or "").strip()
            fitting_confirmation = (form.cleaned_data.get("fitting_confirmation") or "").strip()
            brand_name = form.cleaned_data["brand_name"].strip()
            brand_logo = form.cleaned_data.get("brand_logo")
            model_name = form.cleaned_data["model_name"].strip()
            sub_model_name = (form.cleaned_data.get("sub_model_name") or "").strip() or '-'
            year_start = form.cleaned_data.get("year_start")
            year_end = form.cleaned_data.get("year_end")
            br = (form.cleaned_data.get("br") or "").strip()
            number_of_seats = form.cleaned_data.get("number_of_seats")
            number_of_doors = form.cleaned_data.get("number_of_doors")

            with transaction.atomic():
                year_range = get_object_or_404(
                    YearRange.objects.select_for_update(of=('self',)).select_related('sub_model__model__brand'),
                    id=car_id,
                )
                db_initial = {
                    'brand_name': year_range.sub_model.model.brand.name if year_range.sub_model and year_range.sub_model.model and year_range.sub_model.model.brand else '',
                    'model_name': year_range.sub_model.model.name if year_range.sub_model and year_range.sub_model.model else '',
                    'sub_model_name': year_range.sub_model.name if year_range.sub_model else '',
                    'year_start': year_range.year_start,
                    'year_end': year_range.year_end,
                    'br': year_range.br,
                    'x_code': year_range.x_code,
                    'fitting_confirmation': year_range.fitting_confirmation,
                    'drive': (year_range.drive or '').strip().upper(),
                }
                current_db_drive = db_initial['drive']

                # Check for layout code duplication if layout_code provided
                if layout_code and YearRange.objects.filter(layout_code=layout_code).exclude(id=car_id).exists():
                    err_msg = _('Layout code already exists. Please use a unique layout code.')
                    if is_ajax:
                        return JsonResponse({'success': False, 'error': str(err_msg)}, status=400)
                    messages.error(request, err_msg)
                    return redirect('car_details')

                drive_changed = False
                target_drive = current_db_drive
                if 'drive' in request.POST:
                    submitted_drive = _normalize_drive_value(form.cleaned_data.get("drive"))
                    raw_initial_drive = request.POST.get("initial_drive")
                    if raw_initial_drive is not None:
                        clean_initial_drive = raw_initial_drive.strip().upper()
                        if submitted_drive == clean_initial_drive:
                            # Unchanged by this editor; preserve any concurrent DB update.
                            target_drive = current_db_drive
                            drive_changed = False
                        elif current_db_drive != clean_initial_drive and submitted_drive != current_db_drive:
                            conflict_msg = _(
                                'Drive was updated to %(current)s by another user while you were editing. '
                                'Please review the updated Drive value and save again.'
                            ) % {'current': current_db_drive or _('None')}
                            if is_ajax:
                                return JsonResponse({
                                    'success': False,
                                    'conflict': True,
                                    'current_drive': current_db_drive,
                                    'error': str(conflict_msg),
                                }, status=409)
                            mutable_post = request.POST.copy()
                            mutable_post['drive'] = current_db_drive
                            mutable_post['initial_drive'] = current_db_drive
                            conflict_form = CarDetailsForm(mutable_post, request.FILES)
                            return render(request, 'management/edit_car_detail.html', {
                                'form': conflict_form,
                                'car_id': car_id,
                                'existing_logo': existing_logo,
                                'countries': countries,
                                'initial_drive': current_db_drive,
                                'conflict_error': conflict_msg,
                            }, status=409)
                        else:
                            target_drive = submitted_drive
                            drive_changed = (target_drive != current_db_drive)
                    else:
                        target_drive = submitted_drive
                        drive_changed = (target_drive != current_db_drive)

                brand, brand_created = Brand.objects.get_or_create(name=brand_name)

                # Update brand logo if provided
                if brand_logo:
                    brand.logo = brand_logo
                    brand.save()

                model, model_created = Model.objects.get_or_create(brand=brand, name=model_name)

                sub_model = None
                if sub_model_name:
                    sub_model, sub_model_created = SubModel.objects.get_or_create(model=model, name=sub_model_name)

                # Narrowly update the existing YearRange without overwriting Drive on unrelated edits.
                update_fields = [
                    'sub_model', 'serial_number', 'year_start', 'year_end', 'br',
                    'number_of_seats', 'number_of_doors', 'layout_code', 'x_code',
                    'fitting_confirmation', 'vehicle_country', 'measurement_country',
                ]
                year_range.sub_model = sub_model
                year_range.year_start = year_start
                year_range.year_end = year_end
                year_range.br = br
                year_range.number_of_seats = number_of_seats
                year_range.number_of_doors = number_of_doors
                if layout_code:
                    year_range.layout_code = layout_code
                year_range.x_code = x_code
                year_range.fitting_confirmation = fitting_confirmation
                if drive_changed:
                    year_range.drive = target_drive
                    update_fields.append('drive')
                year_range.vehicle_country = form.cleaned_data.get("vehicle_country")
                year_range.measurement_country = form.cleaned_data.get("measurement_country")
                serial_number = (form.cleaned_data.get("serial_number") or "").strip()
                if serial_number:
                    year_range.serial_number = serial_number
                year_range.save(update_fields=update_fields)

                ActivityLog.objects.create(
                    user=request.user,
                    action="updated",
                    object_type="Car",
                    object_name=f"{brand_name} {model_name} {sub_model_name} ({year_start or ''}-{year_end or ''})"
                )

                changes = {}
                if db_initial.get('brand_name') != brand_name:
                    changes['brand'] = {'old': db_initial.get('brand_name'), 'new': brand_name}
                if db_initial.get('model_name') != model_name:
                    changes['model'] = {'old': db_initial.get('model_name'), 'new': model_name}
                if (db_initial.get('sub_model_name') or '') != (sub_model_name or ''):
                    changes['sub_model'] = {'old': db_initial.get('sub_model_name'), 'new': sub_model_name}
                if db_initial.get('year_start') != year_start or db_initial.get('year_end') != year_end:
                    changes['years'] = {'old': f"{db_initial.get('year_start')}-{db_initial.get('year_end')}", 'new': f"{year_start}-{year_end}"}
                if (db_initial.get('br') or '') != br:
                    changes['br'] = {'old': db_initial.get('br'), 'new': br}
                if (db_initial.get('x_code') or '') != (x_code or ''):
                    changes['x_code'] = {'old': db_initial.get('x_code'), 'new': x_code}
                if (db_initial.get('fitting_confirmation') or '') != (fitting_confirmation or ''):
                    changes['fitting'] = {'old': db_initial.get('fitting_confirmation'), 'new': fitting_confirmation}
                if drive_changed:
                    changes['drive'] = {'old': current_db_drive, 'new': target_drive}

            PatternEditLog.objects.create(
                year_range=year_range,
                pattern_serial=year_range.serial_number or f"S{year_range.id:04d}",
                user=request.user,
                action="updated",
                summary=f"Updated by {request.user.username}",
                details=changes
            )

            alt = PatternAlteration.objects.create(
                requested_by=request.user,
                action_type='update',
                pattern_ids=[year_range.id],
                summary=_("{user} updated pattern {serial} ({brand} {model})").format(
                    user=request.user.get_full_name() or request.user.username,
                    serial=year_range.serial_number or f"S{year_range.id:04d}",
                    brand=brand_name,
                    model=model_name
                ),
                payload=changes,
                status='approved'
            )
            if not is_active_superuser(request.user):
                _notify_approvers_for_pattern_alteration(alt, request.user)

            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': _('Vehicle updated successfully.'),
                    'car': {
                        'id': year_range.id,
                        'serial_number': year_range.serial_number or '',
                        'brand': brand.name,
                        'brand_logo': brand.logo.url if brand.logo else '',
                        'model': model.name,
                        'sub_model': year_range.sub_model.name if year_range.sub_model else '',
                        'raw_sub_model': year_range.sub_model.name if (year_range.sub_model and year_range.sub_model.name != '-') else '',
                        'year_start': year_range.year_start,
                        'year_end': year_range.year_end,
                        'br': year_range.br or '',
                        'seats': year_range.number_of_seats,
                        'doors': year_range.number_of_doors,
                        'x_code': year_range.x_code or '',
                        'fitting_confirmation': year_range.fitting_confirmation or '',
                        'drive': (year_range.drive or '').strip().upper(),
                        'vehicle_country': year_range.vehicle_country.name if year_range.vehicle_country else '-',
                        'vehicle_country_id': year_range.vehicle_country.id if year_range.vehicle_country else None,
                        'measurement_country': year_range.measurement_country.name if year_range.measurement_country else '-',
                        'measurement_country_id': year_range.measurement_country.id if year_range.measurement_country else None,
                    }
                })

            messages.success(request, _('Vehicle updated successfully.'))
            return redirect('car_details')
        else:
            error_list = []
            for field, errs in form.errors.items():
                error_list.append(f"{field}: {', '.join(errs)}")
            err_msg = _('Failed to update vehicle: ') + '; '.join(error_list)
            if is_ajax:
                return JsonResponse({'success': False, 'error': err_msg}, status=400)
            messages.error(request, err_msg)
            return redirect('car_details')
    else:
        form = CarDetailsForm(initial=initial_data)

    return render(request, 'management/edit_car_detail.html', {
        'form': form,
        'car_id': car_id,
        'existing_logo': existing_logo,
        'countries': countries,
        'initial_drive': (year_range.drive or '').strip().upper(),
    })


def _serialize_drive_link(link):
    return {
        'id': link.id,
        'title': link.title or 'Google Drive Folder',
        'url': link.url,
        'created_at': timezone.localtime(link.created_at).strftime('%b %d, %Y') if getattr(link, 'created_at', None) else '',
    }


def _validated_drive_url(value):
    url = (value or '').strip()
    if not url:
        return ''
    if not (url.startswith('http://') or url.startswith('https://')):
        url = 'https://' + url
    from urllib.parse import urlsplit
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname != 'drive.google.com' or len(url) > 500:
        raise ValidationError(_('Enter an HTTPS Google Drive link of at most 500 characters.'))
    return url


def _get_vehicle_drive_links_data(vehicle):
    links = list(vehicle.drive_links.all().order_by('-created_at', '-id'))
    data = [_serialize_drive_link(l) for l in links]
    if not data and vehicle.google_drive_url:
        data = [{
            'id': 0,
            'title': 'Google Drive Folder',
            'url': vehicle.google_drive_url,
            'created_at': '',
        }]
    return data


def _serialize_design_image_details(img, user=None):
    if not img or not img.image:
        return None
    f_type, f_ext = _get_design_file_info(img.image.name if img.is_pdf else img.title or img.image.name)
    t_url = _ensure_pattern_thumbnail(img) if f_type == 'image' else ''
    appr = getattr(img, 'latest_approval', None)

    completed_ts = img.completed_at or img.uploaded_at
    completed_display = timezone.localtime(completed_ts).strftime('%b %d, %Y %I:%M %p') if completed_ts else ''

    approved_display = ''
    if img.approval_status == 'approved' and img.approved_at:
        approved_display = timezone.localtime(img.approved_at).strftime('%b %d, %Y %I:%M %p')
    elif img.approval_status == 'rejected':
        approved_display = _('Not approved')
    else:
        approved_display = _('Pending')

    prof = getattr(user, 'workflow_profile', None) if user and user.is_authenticated else None
    user_appr_role = getattr(prof, 'approval_role', '') if prof else ''
    is_su = is_active_superuser(user) if user and user.is_authenticated else False

    can_see_voice = bool(user and activity_granted(user, 'design.history') and activity_granted(user, 'design_approval.history') and _can_user_access_designer_approvals(user) and (
        not (prof and prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER) or img.uploaded_by_id == user.id))
    can_review_action = activity_granted(user, 'design_approval.approve') or activity_granted(user, 'design_approval.reject')
    can_review_cad = bool(can_review_action and appr and appr.cad_status == 'pending' and can_user_review_design_stage(user, img, ApprovalRoles.CAD))
    can_review_ptm = bool(can_review_action and appr and appr.ptm_status == 'pending' and can_user_review_design_stage(user, img, ApprovalRoles.PTM))
    can_review_ed = bool(can_review_action and appr and appr.ed_status == 'pending' and can_user_review_design_stage(user, img, ApprovalRoles.ED))
    can_review_md = bool(can_review_action and appr and appr.md_status == 'pending' and can_user_review_design_stage(user, img, ApprovalRoles.MD))

    history = []
    prefetched_approvals = getattr(img, '_prefetched_objects_cache', {}).get('approval_requests')
    history_requests = (
        sorted(prefetched_approvals, key=lambda request: request.cycle, reverse=True)
        if prefetched_approvals is not None
        else img.approval_requests.order_by('-cycle')
    )
    from management.services.design_workflow_transition import preserved_transition_stages
    for req in history_requests:
        active_tr = req.active_transition
        legacy_stages = []
        if can_see_voice and active_tr:
            legacy_stages = [
                {
                    'role': item['role'],
                    'status': item['status'],
                    'label': item['label'],
                    'reviewer': item['reviewer'],
                    'comment': item['comment'],
                    'change_type': item['change_type'],
                    'decided_at': timezone.localtime(item['decided_at']).strftime('%b %d, %Y %I:%M %p') if item['decided_at'] else '',
                }
                for item in preserved_transition_stages(req)
            ]
        history.append({
            'cycle': req.cycle,
            'status': req.status,
            'submitted_at': timezone.localtime(req.submitted_at).strftime('%b %d, %Y %I:%M %p') if req.submitted_at else '',
            'cad_status': req.cad_status,
            'cad_reviewer': (req.cad_reviewer.get_full_name() or req.cad_reviewer.username) if req.cad_reviewer else '',
            'cad_comment': req.cad_comment,
            'cad_change_type': req.cad_change_type,
            'cad_decided_at': timezone.localtime(req.cad_decided_at).strftime('%b %d, %Y %I:%M %p') if req.cad_decided_at else '',
            'ptm_status': req.ptm_status,
            'ptm_reviewer': (req.ptm_reviewer.get_full_name() or req.ptm_reviewer.username) if req.ptm_reviewer else '',
            'ptm_comment': req.ptm_comment,
            'ptm_change_type': req.ptm_change_type,
            'ptm_decided_at': timezone.localtime(req.ptm_decided_at).strftime('%b %d, %Y %I:%M %p') if req.ptm_decided_at else '',
            'ed_status': req.ed_status,
            'ed_reviewer': (req.ed_reviewer.get_full_name() or req.ed_reviewer.username) if req.ed_reviewer else '',
            'ed_comment': req.ed_comment,
            'ed_change_type': req.ed_change_type,
            'ed_decided_at': timezone.localtime(req.ed_decided_at).strftime('%b %d, %Y %I:%M %p') if req.ed_decided_at else '',
            'md_status': req.md_status,
            'md_reviewer': (req.md_reviewer.get_full_name() or req.md_reviewer.username) if req.md_reviewer else '',
            'md_comment': req.md_comment,
            'md_change_type': req.md_change_type,
            'md_decided_at': timezone.localtime(req.md_decided_at).strftime('%b %d, %Y %I:%M %p') if req.md_decided_at else '',
            'transitioned': bool(active_tr) if can_see_voice else False,
            'reopened_from_legacy_rejection': bool(active_tr and active_tr.reopened_from_legacy_rejection) if can_see_voice else False,
            'legacy_stages': legacy_stages,
            'resets': [
                {
                    'id': audit.pk,
                    'stage': audit.stage,
                    'previous_status': audit.previous_status,
                    'previous_reviewer': audit.previous_reviewer_name or (audit.previous_reviewer.username if audit.previous_reviewer else ''),
                    'previous_decided_at': timezone.localtime(audit.previous_decided_at).strftime('%b %d, %Y %I:%M %p') if audit.previous_decided_at else '',
                    'previous_comment': audit.previous_comment,
                    'previous_change_type': audit.previous_change_type,
                    'reset_by': audit.reset_by_username or (audit.reset_by.username if audit.reset_by else ''),
                    'reset_at': timezone.localtime(audit.reset_at).strftime('%b %d, %Y %I:%M %p') if audit.reset_at else '',
                    'reason': audit.reason,
                }
                for audit in sorted(req.reset_audits.all(), key=lambda item: (item.reset_at, item.pk))
            ] if can_see_voice else [],
            'voice_notes': [serialize_voice_note(note, req) for note in req.voice_notes.all()] if can_see_voice else [],
        })

    has_approval_history = bool(
        len(history) > 1
        or img.approved_at
        or img.rejected_at
        or any(
            req.get('cad_status') in ('approved', 'rejected')
            or req.get('ptm_status') in ('approved', 'rejected')
            or req.get('ed_status') in ('approved', 'rejected')
            or req.get('md_status') in ('approved', 'rejected')
            or req.get('cad_reviewer')
            or req.get('ptm_reviewer')
            or req.get('ed_reviewer')
            or req.get('md_reviewer')
            or req.get('resets')
            for req in history
        )
        or any(row.active_transition is not None or row.reset_audits.exists() for row in history_requests)
        or (appr and (
            appr.cad_status in ('approved', 'rejected')
            or appr.ptm_status in ('approved', 'rejected')
            or appr.ed_status in ('approved', 'rejected')
            or appr.md_status in ('approved', 'rejected')
            or appr.cad_reviewer_id
            or appr.ptm_reviewer_id
            or appr.ed_reviewer_id
            or appr.md_reviewer_id
        ))
        or getattr(img, 'approval_status', 'pending') in ('approved', 'rejected')
    )
    pattern_number = ''
    if img.vehicle:
        pattern_number = img.vehicle.serial_number or ''
    elif img.folder and img.folder.vehicle:
        pattern_number = img.folder.vehicle.serial_number or ''

    return {
        'id': img.id,
        'url': reverse('pattern_design_image_download', args=[img.pk]) if f_type == 'pdf' else t_url or reverse('design_comparison_file', args=[img.pk]),
        'preview_url': reverse('pattern_design_image_download', args=[img.pk]) if f_type == 'pdf' else reverse('design_comparison_file', args=[img.pk]),
        'original_url': reverse('pattern_design_image_download', args=[img.pk]),
        'download_url': reverse('design_comparison_file', args=[img.pk]) + '?download=1' if user and activity_scoped(user, 'reference' if img.is_reference else 'design', 'download', img.uploaded_by_id) else None,
        'title': img.title or os.path.basename(img.image.name),
        'file_size': img.file_size,
        'file_size_display': f"{round(img.file_size / 1024, 1)} KB" if img.file_size < 1024 * 1024 else f"{round(img.file_size / (1024 * 1024), 2)} MB",
        'file_type': f_type,
        'file_ext': f_ext,
        'uploaded_at': timezone.localtime(img.uploaded_at).strftime('%b %d, %Y %I:%M %p'),
        'completed_at': completed_display,
        'approved_at': approved_display,
        'approval_status': getattr(img, 'approval_status', 'pending'),
        'has_approval_history': has_approval_history,
        'pattern_number': pattern_number,
        'vehicle_id': img.vehicle_id or (img.folder.vehicle_id if img.folder else None),
        'rejection_reason': (getattr(img, 'rejection_reason', '') or '') if can_see_voice else '',
        'designer_remarks': getattr(img, 'designer_remarks', '') or '',
        'uploaded_by': img.uploaded_by.username if img.uploaded_by else '',
        'can_delete': _can_delete_design_image(user, img),
        'is_reference': getattr(img, 'is_reference', False),
        'cad': {
            'status': appr.cad_status if appr else ('pending' if img.approval_status == 'pending' else 'not_required'),
            'reviewer': (appr.cad_reviewer.get_full_name() or appr.cad_reviewer.username) if (appr and appr.cad_reviewer and can_see_voice) else '',
            'comment': appr.cad_comment if appr and can_see_voice else '',
            'change_type': appr.cad_change_type if appr and can_see_voice else '',
            'decided_at': timezone.localtime(appr.cad_decided_at).strftime('%b %d, %Y %I:%M %p') if (appr and appr.cad_decided_at and can_see_voice) else '',
        },
        'ptm': {
            'status': appr.ptm_status if appr else ('pending' if img.approval_status == 'pending' else 'not_required'),
            'reviewer': (appr.ptm_reviewer.get_full_name() or appr.ptm_reviewer.username) if (appr and appr.ptm_reviewer and can_see_voice) else '',
            'comment': appr.ptm_comment if appr and can_see_voice else '',
            'change_type': appr.ptm_change_type if appr and can_see_voice else '',
            'decided_at': timezone.localtime(appr.ptm_decided_at).strftime('%b %d, %Y %I:%M %p') if (appr and appr.ptm_decided_at and can_see_voice) else '',
        },
        'ed': {
            'status': appr.ed_status if appr else 'not_required',
            'reviewer': (appr.ed_reviewer.get_full_name() or appr.ed_reviewer.username) if (appr and appr.ed_reviewer and can_see_voice) else '',
            'comment': appr.ed_comment if appr and can_see_voice else '',
            'change_type': appr.ed_change_type if appr and can_see_voice else '',
            'decided_at': timezone.localtime(appr.ed_decided_at).strftime('%b %d, %Y %I:%M %p') if (appr and appr.ed_decided_at and can_see_voice) else '',
        },
        'md': {
            'status': appr.md_status if appr else 'not_required',
            'reviewer': (appr.md_reviewer.get_full_name() or appr.md_reviewer.username) if (appr and appr.md_reviewer and can_see_voice) else '',
            'comment': appr.md_comment if appr and can_see_voice else '',
            'change_type': appr.md_change_type if appr and can_see_voice else '',
            'decided_at': timezone.localtime(appr.md_decided_at).strftime('%b %d, %Y %I:%M %p') if (appr and appr.md_decided_at and can_see_voice) else '',
        },
        'can_admin_review': can_admin_review_designs(user),
        'can_review_cad': can_review_cad,
        'can_review_ptm': can_review_ptm,
        'can_review_ed': can_review_ed,
        'can_review_md': can_review_md,
        'history': history if can_see_voice else [],
    }


def _design_gallery_user_info(user):
    prof = getattr(user, 'workflow_profile', None)
    return {
        'username': user.username,
        'role': getattr(prof, 'role', ''),
        'approval_role': getattr(prof, 'approval_role', ''),
        'is_designer': bool(prof and prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER),
        'is_superuser': is_active_superuser(user),
        'can_approve': _can_approve_design_assets(user),
        'can_delete': _can_delete_design_assets(user),
    }


def _design_gallery_snapshot(user, vehicle_id, user_info):
    visible = _visible_design_images_qs(user, PatternDesignImage.objects.filter(
        Q(vehicle_id=vehicle_id) | Q(folder__vehicle_id=vehicle_id), is_reference=False,
    )).exclude(image='')
    if not activity_granted(user, 'folder.view'):
        visible = visible.filter(folder__isnull=True)
    # One compact revision query; no storage access or full approval history serialization.
    rows = visible.values('pk', 'title', 'file_size', 'image', 'thumbnail', 'approval_status',
                          'uploaded_by_id', 'uploaded_by__username', 'approved_at', 'rejected_at',
                          'completed_at').annotate(
        review_updated=Max('approval_requests__updated_at'),
        review_count=Count('approval_requests'),
    ).order_by('pk')
    prof = getattr(user, 'workflow_profile', None)
    from .services.activity_sync import access_snapshot
    scope = [user.pk, vehicle_id, user_info, access_snapshot(user)['version'], getattr(prof, 'preferred_language', ''), getattr(prof, 'timezone', '')]
    scope = json.dumps(scope, default=str, sort_keys=True)
    manifest = {str(row['pk']): salted_hmac('fabro.gallery.file', scope + json.dumps(
        row, default=str, sort_keys=True), algorithm='sha256').hexdigest() for row in rows}
    revision = salted_hmac('fabro.gallery.revision', scope + json.dumps(manifest, sort_keys=True), algorithm='sha256').hexdigest()
    return visible, manifest, revision


def _design_gallery_sync_response(request, vehicle_id):
    vehicle = get_object_or_404(YearRange.objects.only('pk'), pk=vehicle_id)
    user_info = _design_gallery_user_info(request.user)
    visible, manifest, revision = _design_gallery_snapshot(request.user, vehicle.pk, user_info)
    etag = quote_etag(revision)
    requested = request.GET.get('files')
    if requested is None and etag in parse_etags(request.headers.get('If-None-Match', '')):
        response = HttpResponseNotModified()
    else:
        data = {'status': 'success', 'gallery_revision': revision, 'gallery_manifest': manifest,
                'user_info': user_info}
        if requested is not None:
            ids = requested.split(',')
            if len(ids) > 100 or any(not value.isdecimal() or len(value) > 19 or not 0 < int(value) <= 2 ** 63 - 1 for value in ids):
                return JsonResponse({'status': 'error', 'message': 'Invalid design file IDs.'}, status=400)
            images = visible.filter(pk__in=[int(value) for value in ids]).select_related('uploaded_by', 'folder').prefetch_related(
                'approval_requests__cad_reviewer', 'approval_requests__ptm_reviewer', 'approval_requests__ed_reviewer', 'approval_requests__md_reviewer', 'approval_requests__voice_notes', 'approval_requests__workflow_transitions__rollback_record')
            data['design_files'] = [_serialize_design_image_details(image, request.user) for image in images]
        response = JsonResponse(data)
    response['ETag'] = etag
    return response


@login_required
@never_cache
def get_design_folders_api(request):
    from management.services.design_status import vehicle_identity
    vehicle_id = request.GET.get('vehicle_id')
    if request.GET.get('gallery_sync') == '1':
        if not vehicle_id or not vehicle_id.isdecimal() or len(vehicle_id) > 19 or not 0 < int(vehicle_id) <= 2 ** 63 - 1:
            return JsonResponse({'status': 'error', 'message': 'A valid vehicle is required.'}, status=400)
        return _design_gallery_sync_response(request, int(vehicle_id))
    vehicle_info = None
    gallery_manifest, gallery_revision = {}, None
    direct_images_data = []
    design_files_data = []
    if vehicle_id:
        try:
            yr = YearRange.objects.select_related('sub_model__model__brand').get(id=vehicle_id)
            brand_name = yr.sub_model.model.brand.name if yr.sub_model and yr.sub_model.model and yr.sub_model.model.brand else ''
            model_name = yr.sub_model.model.name if yr.sub_model and yr.sub_model.model else ''
            sub_name = yr.sub_model.name if yr.sub_model and yr.sub_model.name != '-' else ''
            years = f"{yr.year_start}-{yr.year_end}" if yr.year_start and yr.year_end else ''
            formatted_name = vehicle_identity(yr)['heading']
            photo_url = yr.photo.url if yr.photo else ''
            if not photo_url and request.GET.get('context_only') != '1':
                preview = _visible_design_images_qs(request.user,
                    PatternDesignImage.objects.filter(vehicle=yr,folder__isnull=True)).exclude(image='').order_by('-uploaded_at').first()
                if preview:
                    photo_url = reverse('design_comparison_file',args=[preview.pk])
            vehicle_info = {
                'id': yr.id,
                'name': formatted_name,
                'serial_number': yr.serial_number or f"{yr.id}",
                'brand': brand_name,
                'model': model_name,
                'year_range': years,
                'sub_model': sub_name,
                'photo_url': photo_url,
                'google_drive_url': (yr.google_drive_url or '') if activity_granted(request.user,'pattern.drive_view') else '',
                'drive_links': _get_vehicle_drive_links_data(yr) if activity_granted(request.user,'pattern.drive_view') else [],
            }
            if request.GET.get('context_only') == '1':
                # Measurements reuse the existing vehicle bootstrap, without
                # requiring or exposing unrelated design files/folders.
                return JsonResponse({'status':'success','vehicle':vehicle_info})
            _, gallery_manifest, gallery_revision = _design_gallery_snapshot(request.user, yr.pk, _design_gallery_user_info(request.user))
            folders = PatternDesignFolder.objects.filter(vehicle=yr).annotate(protected_assets=Exists(activity_protected_files(PatternDesignImage.objects.filter(folder_id=OuterRef('pk')))), image_total=Count('images', filter=Q(images__pk__in=_visible_design_images_qs(request.user, PatternDesignImage.objects.all()).values('pk')))).order_by('-created_at', '-pk')
            direct_page = Paginator(
                _visible_design_images_qs(request.user, PatternDesignImage.objects.filter(vehicle=yr, folder__isnull=True).prefetch_related('approval_requests').order_by('-uploaded_at')),
                100,
            ).get_page(request.GET.get('image_page'))
            direct_imgs = direct_page.object_list
            for img in direct_imgs:
                if img.image:
                    f_type, f_ext = _get_design_file_info(img.image.name if img.is_pdf else img.title or img.image.name)
                    t_url = _ensure_pattern_thumbnail(img) if f_type == 'image' else ''
                    direct_images_data.append({
                        'id': img.id,
                        'url': reverse('pattern_design_image_download', args=[img.pk]) if f_type == 'pdf' else t_url or reverse('design_comparison_file', args=[img.pk]),
                        'original_url': reverse('pattern_design_image_download', args=[img.pk]),
                        'title': img.title or os.path.basename(img.image.name),
                        'file_size': img.file_size,
                        'file_type': f_type,
                        'file_ext': f_ext,
                        'uploaded_at': timezone.localtime(img.uploaded_at).strftime('%b %d, %Y %H:%M'),
                        'approval_status': getattr(img, 'approval_status', 'approved'),
                        'rejection_reason': (getattr(img, 'rejection_reason', '') or '') if activity_granted(request.user, 'design.history') and activity_granted(request.user, 'design_approval.history') else '',
                        'can_approve': _can_user_review_design_image(request.user, img),
                        'can_delete': _can_delete_design_image(request.user, img),
                        'uploaded_by': img.uploaded_by.username if img.uploaded_by else '',
                        'is_reference': getattr(img, 'is_reference', False),
                    })

            # Fetch all 3D design files for this vehicle
            all_vehicle_design_images = _visible_design_images_qs(
                request.user,
                PatternDesignImage.objects.filter(Q(vehicle=yr) | Q(folder__vehicle=yr), is_reference=False).select_related('uploaded_by', 'folder').prefetch_related('approval_requests__cad_reviewer', 'approval_requests__ptm_reviewer', 'approval_requests__ed_reviewer', 'approval_requests__md_reviewer', 'approval_requests__voice_notes', 'approval_requests__workflow_transitions__rollback_record').distinct().order_by('-uploaded_at')
            )
            if not activity_granted(request.user, 'folder.view'):
                all_vehicle_design_images = all_vehicle_design_images.filter(folder__isnull=True)
            for d_img in all_vehicle_design_images:
                serialized = _serialize_design_image_details(d_img, request.user)
                if serialized:
                    design_files_data.append(serialized)
        except YearRange.DoesNotExist:
            folders = PatternDesignFolder.objects.none()
            direct_page = Paginator(PatternDesignImage.objects.none(), 4).get_page(1)
    else:
        # Keep the legacy unscoped API response for integrations that do not yet
        # send a vehicle. The Pattern Master itself always supplies vehicle_id
        # and never calls this endpoint during its initial render.
        folders = PatternDesignFolder.objects.annotate(protected_assets=Exists(activity_protected_files(PatternDesignImage.objects.filter(folder_id=OuterRef('pk')))), image_total=Count('images', filter=Q(images__pk__in=_visible_design_images_qs(request.user, PatternDesignImage.objects.all()).values('pk')))).order_by('-created_at', '-pk')
        direct_page = Paginator(PatternDesignImage.objects.none(), 4).get_page(1)

    if not activity_granted(request.user, 'folder.view'):
        folders = folders.none()
    folder_page = Paginator(folders, 20).get_page(request.GET.get('folder_page'))
    data = []
    preview_rows = _visible_design_images_qs(request.user, PatternDesignImage.objects.filter(
        folder_id__in=[folder.pk for folder in folder_page.object_list]
    )).order_by('folder_id', '-uploaded_at')
    previews_by_folder = {}
    for image in preview_rows:
        bucket = previews_by_folder.setdefault(image.folder_id, [])
        if len(bucket) < 4 and image.image:
            thumbnail_url = _ensure_pattern_thumbnail(image)
            if thumbnail_url:
                bucket.append(thumbnail_url)
    for f in folder_page.object_list:
        data.append({
            'id': f.id,
            'name': f.name,
            'description': f.description,
            'can_delete': not f.protected_assets and _can_delete_design_assets(request.user) and activity_scoped(request.user, 'folder', 'delete', f.created_by_id),
            'image_count': f.image_total,
            'created_at': timezone.localtime(f.created_at).strftime('%b %d, %Y'),
            'preview_images': previews_by_folder.get(f.pk, []),
            'vehicle_id': f.vehicle_id,
        })

    user_info = _design_gallery_user_info(request.user)
    can_approve, can_delete = user_info['can_approve'], user_info['can_delete']

    return JsonResponse({
        'status': 'success',
        'folders': data,
        'can_approve_designs': can_approve,
        'can_delete_designs': can_delete,
        'direct_images': direct_images_data,
        'reference_images': [item for item in direct_images_data if item.get('is_reference')],
        'design_files': design_files_data,
        'gallery_manifest': gallery_manifest,
        'gallery_revision': gallery_revision,
        'vehicle': vehicle_info,
        'user_info': user_info,
        'folder_pagination': {'page': folder_page.number, 'pages': folder_page.paginator.num_pages, 'total': folder_page.paginator.count},
        'image_pagination': {'page': direct_page.number, 'pages': direct_page.paginator.num_pages, 'total': direct_page.paginator.count},
    })


@login_required
@require_POST
def create_design_folder_api(request):
    if not _can_manage_design_assets(request.user):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    name = (request.POST.get('name') or '').strip()
    if not name:
        return JsonResponse({'status': 'error', 'message': _('Folder name is required.')}, status=400)
    if len(name) > 150:
        return JsonResponse({'status': 'error', 'message': _('Folder name must be 150 characters or fewer.')}, status=400)

    vehicle_id = request.POST.get('vehicle_id')
    vehicle = None
    if vehicle_id:
        try:
            vehicle = YearRange.objects.get(id=vehicle_id)
        except YearRange.DoesNotExist:
            vehicle = None

    folder = PatternDesignFolder.objects.create(
        name=name,
        vehicle=vehicle,
        created_by=request.user
    )
    ActivityLog.objects.create(
        user=request.user,
        action='created',
        object_type='Design Folder',
        object_name=folder.name,
    )
    return JsonResponse({
        'status': 'success',
        'folder': {
            'id': folder.id,
            'name': folder.name,
            'description': folder.description,
            'image_count': 0,
            'created_at': timezone.localtime(folder.created_at).strftime('%b %d, %Y'),
            'preview_images': [],
            'vehicle_id': folder.vehicle_id,
        }
    })


@login_required
def get_design_folder_detail_api(request, folder_id):
    folder = get_object_or_404(PatternDesignFolder.objects.select_related('vehicle__sub_model__model__brand'), id=folder_id)
    visible_images = _visible_design_images_qs(request.user, folder.images.select_related('uploaded_by').prefetch_related('approval_requests').all())
    image_page = Paginator(visible_images, 4).get_page(request.GET.get('page'))
    can_approve = _can_approve_design_assets(request.user)
    image_list = []
    for img in image_page.object_list:
        if img.image:
            f_type, f_ext = _get_design_file_info(img.image.name if img.is_pdf else img.title or img.image.name)
            t_url = _ensure_pattern_thumbnail(img) if f_type == 'image' else ''
            image_list.append({
                'id': img.id,
                'url': reverse('pattern_design_image_download', args=[img.pk]) if f_type == 'pdf' else t_url or reverse('design_comparison_file', args=[img.pk]),
                'original_url': reverse('pattern_design_image_download', args=[img.pk]),
                'title': img.title or os.path.basename(img.image.name),
                'file_size': img.file_size,
                'file_type': f_type,
                'file_ext': f_ext,
                'uploaded_at': timezone.localtime(img.uploaded_at).strftime('%b %d, %Y %H:%M'),
                'approval_status': getattr(img, 'approval_status', 'approved'),
                'rejection_reason': (getattr(img, 'rejection_reason', '') or '') if activity_granted(request.user, 'design.history') and activity_granted(request.user, 'design_approval.history') else '',
                'can_approve': _can_user_review_design_image(request.user, img),
                        'can_delete': _can_delete_design_image(request.user, img),
                'uploaded_by': img.uploaded_by.username if img.uploaded_by else '',
            })

    vehicle_info = None
    if folder.vehicle:
        from management.services.design_status import vehicle_identity
        yr = folder.vehicle
        formatted_name = vehicle_identity(yr)['heading']
        vehicle_info = {
            'id': yr.id,
            'name': formatted_name,
        }

    return JsonResponse({
        'status': 'success',
        'folder': {
            'id': folder.id,
            'name': folder.name,
            'description': folder.description,
            'image_count': visible_images.count(),
            'created_at': timezone.localtime(folder.created_at).strftime('%b %d, %Y'),
            'vehicle_id': folder.vehicle_id,
            'vehicle': vehicle_info,
        },
        'can_approve_designs': can_approve,
        'images': image_list,
        'pagination': {'page': image_page.number, 'pages': image_page.paginator.num_pages, 'total': image_page.paginator.count},
    })


@login_required
@require_POST
def rename_design_folder_api(request, folder_id):
    if not _can_manage_design_assets(request.user):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    folder = get_object_or_404(PatternDesignFolder, id=folder_id)
    name = (request.POST.get('name') or '').strip()
    if not name:
        return JsonResponse({'status': 'error', 'message': _('Folder name is required.')}, status=400)
    if len(name) > 150:
        return JsonResponse({'status': 'error', 'message': _('Folder name must be 150 characters or fewer.')}, status=400)
    folder.name = name
    folder.save(update_fields=['name', 'updated_at'])
    return JsonResponse({'status': 'success', 'name': folder.name})


@login_required
@require_POST
@transaction.atomic
def delete_design_folder_api(request, folder_id):
    if not _can_delete_design_assets(request.user):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    folder = get_object_or_404(PatternDesignFolder.objects.select_for_update(), id=folder_id)
    from .services.activity_permissions import lock_eligible_files
    for img in lock_eligible_files(folder.images.all(), request.user):
        if img.image:
            try:
                design_file_storage(img.image.name).delete(img.image.name)
            except Exception:
                pass
        if img.thumbnail:
            try:
                default_storage.delete(img.thumbnail.name)
            except Exception:
                pass
    folder_name = folder.name
    folder.delete()
    ActivityLog.objects.create(
        user=request.user,
        action='deleted',
        object_type='Design Folder',
        object_name=folder_name,
    )
    return JsonResponse({'status': 'success'})


ALLOWED_DESIGN_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.svg',
    '.pdf',
    '.dwg', '.dxf', '.step', '.stp', '.iges', '.igs', '.cad', '.nc', '.cut', '.plt', '.hpgl',
    '.3ds', '.fbx', '.obj', '.blend', '.stl', '.max', '.c4d', '.dae',
}


def _get_design_file_info(file_name):
    ext = os.path.splitext(file_name or '')[1].lower()
    if ext in {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.svg'}:
        return 'image', ext.lstrip('.').upper()
    elif ext == '.pdf':
        return 'pdf', 'PDF'
    elif ext in {'.dwg', '.dxf', '.step', '.stp', '.iges', '.igs', '.cad', '.nc', '.cut', '.plt', '.hpgl', '.3ds', '.fbx', '.obj', '.blend', '.stl', '.max', '.c4d', '.dae'}:
        return 'cad', ext.lstrip('.').upper()
    else:
        return 'file', ext.lstrip('.').upper() or 'FILE'


def _unique_design_storage_name(file_name):
    """Keep the existing upload_to directories while avoiding retry collisions."""
    safe_name = get_valid_filename(os.path.basename(file_name))
    stem, extension = os.path.splitext(safe_name)
    return f'{stem[:80]}-{uuid.uuid4().hex}{extension.lower()}'


def _serialize_uploaded_design(image, user=None):
    file_type, file_ext = _get_design_file_info(image.image.name)
    actor = user or image.uploaded_by
    pattern_number = ''
    if image.vehicle:
        pattern_number = image.vehicle.serial_number or ''
    elif image.folder and image.folder.vehicle:
        pattern_number = image.folder.vehicle.serial_number or ''
    return {
        'id': image.pk,
        'url': reverse('design_comparison_file', args=[image.pk]) + ('?thumbnail=1' if image.thumbnail and file_type == 'image' else ''),
        'original_url': reverse('pattern_design_image_download', args=[image.pk]),
        'title': image.title,
        'file_size': image.file_size,
        'file_type': file_type,
        'file_ext': file_ext,
        'uploaded_at': timezone.localtime(image.uploaded_at).strftime('%b %d, %Y %H:%M'),
        'approval_status': image.approval_status,
        'rejection_reason': image.rejection_reason,
        'can_approve': False,
        'can_delete': _can_delete_design_image(actor, image),
        'has_approval_history': False,
        'pattern_number': pattern_number,
        'vehicle_id': image.vehicle_id or (image.folder.vehicle_id if image.folder else None),
        'uploaded_by': image.uploaded_by.username if image.uploaded_by else '',
    }


def _upload_design_files(request, *, folder=None, vehicle=None):
    """Validate and store one upload batch, with retry identity and rollback."""
    from management.services.design_status import latest_designer_upload
    is_ref_upload = (
        request.POST.get('is_reference') in ('1', 'true', 'True')
        or request.POST.get('upload_category') == 'reference'
    )
    permitted = (
        _can_upload_reference_images(request.user)
        if is_ref_upload
        else _can_upload_3d_designs(request.user)
    )
    if not permitted:
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    files = request.FILES.getlist('images') or request.FILES.getlist('image')
    if not files:
        return JsonResponse({'status': 'error', 'message': _('No files uploaded.')}, status=400)
    if len(files) > 10:
        return JsonResponse({'status': 'error', 'message': _('Upload at most 10 files at once.')}, status=400)
    for file_obj in files:
        ext = os.path.splitext(file_obj.name)[1].lower()
        if ext not in ALLOWED_DESIGN_EXTENSIONS or not 0 < file_obj.size <= 50 * 1024 * 1024:
            return JsonResponse({
                'status': 'error',
                'message': _('Unsupported or empty file, or file exceeds the 50 MB limit.'),
            }, status=400)
        if ext == '.pdf':
            try:
                validate_design_pdf(file_obj)
            except ValidationError as exc:
                return JsonResponse({'status': 'error', 'message': exc.messages[0]}, status=400)

    upload_id = request.headers.get('X-Upload-Id', '')
    if upload_id and not re.fullmatch(r'[A-Za-z0-9-]{1,72}', upload_id):
        return JsonResponse({'status': 'error', 'message': _('Invalid upload ID.')}, status=400)
    scope = f'f{folder.pk}' if folder else f'v{vehicle.pk}'
    keys = [f'{request.user.pk}-{scope}-{upload_id}-{index}' for index in range(len(files))] if upload_id else []
    count_qs = folder.images.filter(is_deleted=False) if folder else PatternDesignImage.objects.filter(vehicle=vehicle, folder__isnull=True, is_deleted=False)

    def existing_response():
        if not keys:
            return None
        existing = list(PatternDesignImage.objects.filter(client_upload_key__in=keys).select_related('uploaded_by'))
        if not existing:
            return None
        if len(existing) != len(keys) or any(
            image.uploaded_by_id != request.user.pk or image.folder_id != (folder.pk if folder else None)
            or image.vehicle_id != (vehicle.pk if vehicle else None)
            or image.file_size != files[keys.index(image.client_upload_key)].size
            or image.is_reference != is_ref_upload
            for image in existing
        ):
            return JsonResponse({'status': 'error', 'message': _('Upload ID already used for different files.')}, status=409)
        ordered = sorted(existing, key=lambda image: keys.index(image.client_upload_key))
        latest = latest_designer_upload(ordered)
        return JsonResponse({
            'status': 'success', 'uploaded_count': len(ordered),
            'latest_uploaded_id': latest.pk if latest else None,
            'images': [_serialize_uploaded_design(image, request.user) for image in ordered],
            'total_count': count_qs.count(),
        })

    prior = existing_response()
    if prior is not None:
        return prior

    created = []
    retry = None
    try:
        # Expensive decoding and storage writes precede any database row lock.
        for index, file_obj in enumerate(files):
            file_type, file_extension = _get_design_file_info(file_obj.name)
            thumbnail_file = None
            if file_type == 'image' and os.path.splitext(file_obj.name)[1].lower() != '.svg':
                try:
                    file_obj.seek(0)
                    with Image.open(file_obj) as source:
                        source.verify()
                    file_obj.seek(0)
                    with Image.open(file_obj) as source:
                        preview = source.convert('RGBA' if source.mode in ('RGBA', 'LA') else 'RGB')
                        preview.thumbnail((640, 480), Image.Resampling.LANCZOS)
                        out = io.BytesIO()
                        preview.save(out, format='WEBP', quality=82)
                        stem = os.path.splitext(os.path.basename(file_obj.name))[0][:80]
                        thumbnail_file = ContentFile(out.getvalue(), name=f'{stem}-thumb.webp')
                except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
                    raise ValidationError(_('Invalid image file.')) from exc
                finally:
                    file_obj.seek(0)

            is_ref_upload = request.POST.get('is_reference') in ('1', 'true', 'True') or request.POST.get('upload_category') == 'reference'
            image = PatternDesignImage(
                folder=folder, vehicle=vehicle,
                title=(request.POST.get('title', '').strip() if len(files) == 1 else '')[:255] or file_obj.name[:255],
                file_size=file_obj.size, uploaded_by=request.user,
                client_upload_key=keys[index] if keys else None,
                is_reference=is_ref_upload,
            )
            created.append(image)
            file_obj.seek(0)
            if file_type == 'pdf':
                save_design_pdf(image.image, file_obj, _unique_design_storage_name(file_obj.name))
            else:
                image.image.save(_unique_design_storage_name(file_obj.name), file_obj, save=False)
            if thumbnail_file:
                image.thumbnail.save(
                    _unique_design_storage_name(thumbnail_file.name), thumbnail_file, save=False
                )

        with transaction.atomic():
            actor = _locked_upload_actor(request.user)
            upload_allowed = (
                _can_upload_reference_images(actor)
                if is_ref_upload
                else _can_upload_3d_designs(actor)
            )
            if not upload_allowed:
                raise PermissionDenied(_('Permission denied.'))
            if folder:
                PatternDesignFolder.objects.select_for_update().get(pk=folder.pk)
            else:
                YearRange.objects.select_for_update().get(pk=vehicle.pk)
            for image in created:
                image.uploaded_by = actor
                image.approval_status = 'approved' if is_ref_upload else 'pending'
                image.save()
                if not is_ref_upload:
                    submit_design_for_approval(image, actor)
            latest = latest_designer_upload(created)
            response = JsonResponse({
                'status': 'success', 'uploaded_count': len(created),
                'latest_uploaded_id': latest.pk if latest else None,
                'images': [_serialize_uploaded_design(image, request.user) for image in created],
                'total_count': count_qs.count(),
            })
        return response
    except ValidationError as exc:
        error_status, error_message = 400, str(exc.messages[0])
    except PermissionDenied as exc:
        error_status, error_message = 403, str(exc)
    except IntegrityError:
        retry = existing_response()
        error_status, error_message = 409, _('Upload was already processed. Please refresh the list.')
    except Exception:
        logger.exception('Design upload failed')
        error_status, error_message = 503, _('Upload could not be saved. Please try again.')

    # File stores do not participate in database transactions. Remove files
    # written before an error so a retry does not leave orphaned private media.
    for image in created:
        if image.pk:
            try:
                if PatternDesignImage.objects.filter(pk=image.pk).exists():
                    logger.error('Design upload committed despite a later error; retaining media for image %s', image.pk)
                    continue
            except Exception:
                logger.exception('Could not confirm design rollback for image %s; retaining media', image.pk)
                continue
        for field in (image.thumbnail, image.image):
            if field and getattr(field, '_committed', False) and field.name:
                try:
                    design_file_storage(field.name).delete(field.name)
                except Exception:
                    logger.warning('Could not remove failed design upload %s', field.name)
    if retry is not None:
        return retry
    return JsonResponse({'status': 'error', 'message': error_message}, status=error_status)


@login_required
@require_POST
def upload_design_images_api(request, folder_id):
    folder = get_object_or_404(PatternDesignFolder, id=folder_id)
    return _upload_design_files(request, folder=folder)


@login_required
@require_POST
def upload_vehicle_design_images_api(request, vehicle_id):
    vehicle = get_object_or_404(YearRange, id=vehicle_id)
    return _upload_design_files(request, vehicle=vehicle)


@login_required
def vehicle_drive_links_api(request, vehicle_id):
    vehicle = get_object_or_404(YearRange, id=vehicle_id)
    if request.method == 'GET':
        return JsonResponse({
            'status': 'success',
            'links': _get_vehicle_drive_links_data(vehicle),
        })
    elif request.method == 'POST':
        if not can_user_manage_drive_links(request.user):
            return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
        url = (request.POST.get('url') or '').strip()
        title = (request.POST.get('title') or '').strip()
        if not url:
            return JsonResponse({'status': 'error', 'message': _('Please enter a valid URL.')}, status=400)
        try:
            url = _validated_drive_url(url)
        except ValidationError as exc:
            return JsonResponse({'status': 'error', 'message': exc.messages[0]}, status=400)
        if len(title) > 255:
            return JsonResponse({'status': 'error', 'message': _('Drive link or title is too long.')}, status=400)
        link = VehicleDriveLink.objects.create(
            vehicle=vehicle,
            url=url,
            title=title or 'Google Drive Folder',
            created_by=request.user,
        )
        if not vehicle.google_drive_url:
            vehicle.google_drive_url = url
            vehicle.save(update_fields=['google_drive_url'])
        return JsonResponse({
            'status': 'success',
            'link': _serialize_drive_link(link),
            'links': _get_vehicle_drive_links_data(vehicle),
        })
    return JsonResponse({'status': 'error', 'message': _('Method not allowed.')}, status=405)


@login_required
@require_POST
def delete_vehicle_drive_link_api(request, link_id):
    if not request.user.is_superuser:
        return JsonResponse({'status': 'error', 'message': _('Only superusers can delete Drive links.')}, status=403)
    link = get_object_or_404(VehicleDriveLink, id=link_id)
    vehicle = link.vehicle
    deleted_url = link.url
    link.delete()
    if vehicle.google_drive_url == deleted_url:
        remaining = vehicle.drive_links.first()
        vehicle.google_drive_url = remaining.url if remaining else ''
        vehicle.save(update_fields=['google_drive_url'])
    return JsonResponse({
        'status': 'success',
        'links': _get_vehicle_drive_links_data(vehicle),
    })


@login_required
@require_POST
def update_vehicle_google_drive_api(request, vehicle_id):
    if not can_user_manage_drive_links(request.user):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    vehicle = get_object_or_404(YearRange, id=vehicle_id)
    try:
        drive_url = _validated_drive_url(request.POST.get('google_drive_url'))
    except ValidationError as exc:
        return JsonResponse({'status': 'error', 'message': exc.messages[0]}, status=400)
    vehicle.google_drive_url = drive_url
    vehicle.save(update_fields=['google_drive_url'])
    if drive_url and not vehicle.drive_links.filter(url=drive_url).exists():
        VehicleDriveLink.objects.create(
            vehicle=vehicle,
            url=drive_url,
            title='Google Drive Folder',
            created_by=request.user,
        )
    return JsonResponse({
        'status': 'success',
        'google_drive_url': vehicle.google_drive_url,
        'links': _get_vehicle_drive_links_data(vehicle),
    })


@login_required
@require_POST
@transaction.atomic
def delete_design_image_api(request, image_id):
    img = get_object_or_404(
        _visible_design_images_qs(request.user, PatternDesignImage.objects.select_for_update()),
        id=image_id,
    )
    if not _can_delete_design_image(request.user, img):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)

    folder_id = img.folder_id
    img_vehicle_id = img.vehicle_id or (img.folder.vehicle_id if img.folder else None)

    req_vehicle_id = request.POST.get('vehicle_id') or request.GET.get('vehicle_id')
    if req_vehicle_id:
        try:
            req_vid = int(req_vehicle_id)
            if img_vehicle_id and img_vehicle_id != req_vid:
                return JsonResponse({'status': 'error', 'message': _('Cross-pattern deletion mismatch.')}, status=400)
        except (ValueError, TypeError):
            return JsonResponse({'status': 'error', 'message': _('Invalid vehicle ID.')}, status=400)

    img_title = img.title or (img.image.name if img.image else f'Image {img.id}')
    pattern_serial = ''
    if img.vehicle:
        pattern_serial = img.vehicle.serial_number or str(img.vehicle.id)
    elif img.folder and img.folder.vehicle:
        pattern_serial = img.folder.vehicle.serial_number or str(img.folder.vehicle.id)

    if img.is_reference:
        if img.image:
            try:
                design_file_storage(img.image.name).delete(img.image.name)
            except Exception:
                pass
        if img.thumbnail:
            try:
                default_storage.delete(img.thumbnail.name)
            except Exception:
                pass
        img.delete()
    else:
        img.is_deleted = True
        img.deleted_at = timezone.now()
        img.deleted_by = request.user
        img.save(update_fields=['is_deleted', 'deleted_at', 'deleted_by'])

    object_name = f"{img_title} (Pattern: {pattern_serial})" if pattern_serial else img_title
    ActivityLog.objects.create(
        user=request.user,
        action='deleted',
        object_type='Design Image',
        object_name=object_name,
    )
    remaining = (
        PatternDesignImage.objects.filter(folder_id=folder_id, is_deleted=False).count()
        if folder_id
        else PatternDesignImage.objects.filter(vehicle_id=img_vehicle_id, folder__isnull=True, is_deleted=False).count()
    )
    return JsonResponse({
        'status': 'success',
        'remaining_count': remaining,
        'file_id': image_id,
        'message': _('Design file deleted successfully.')
    })


def _record_design_review_request(request, image, decision, comment, stage, change_type):
    voice = request.FILES.get('voice_note')
    if voice is not None:
        return record_design_review_with_voice(image, request.user, decision, comment, stage=stage, change_type=change_type, voice_note=voice)
    return record_design_review_decision(image, request.user, decision, comment, stage=stage, change_type=change_type)


@login_required
@require_POST
def approve_design_image_api(request, image_id):
    img = get_object_or_404(PatternDesignImage, id=image_id)
    comment = request.POST.get('comment', '') or ''
    stage = request.POST.get('stage') or request.GET.get('stage') or ''
    change_type = request.POST.get('change_type') or ''
    if not comment or not stage or not change_type:
        try:
            data = json.loads(request.body.decode('utf-8'))
            if not comment:
                comment = data.get('comment', '') or ''
            if not stage:
                stage = data.get('stage') or ''
            if not change_type:
                change_type = data.get('change_type') or ''
        except Exception:
            pass

    try:
        approval, img = _record_design_review_request(request, img, 'approved', comment, stage, change_type)
    except PermissionDenied as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=403)
    except ValidationError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except ValueError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=409)
    except Exception:
        logger.exception('Unable to save design review')
        return JsonResponse({'status': 'error', 'message': _('Review could not be saved. Please retry.')}, status=503)

    return JsonResponse({
        'status': 'success',
        'approval_status': img.approval_status,
        'cad_status': approval.cad_status,
        'ptm_status': approval.ptm_status,
        'ed_status': approval.ed_status,
        'md_status': approval.md_status,
        'cad_change_type': approval.cad_change_type,
        'ptm_change_type': approval.ptm_change_type,
        'ed_change_type': approval.ed_change_type,
        'md_change_type': approval.md_change_type,
        'approved_at': timezone.localtime(img.approved_at).strftime('%b %d, %Y %I:%M %p') if img.approved_at else '',
        'message': _('Design image approved successfully.')
    })


@login_required
@require_POST
def reject_design_image_api(request, image_id):
    img = get_object_or_404(PatternDesignImage, id=image_id)
    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        data = request.POST

    reason = data.get('reason') or data.get('comment') or ''
    stage = data.get('stage') or request.POST.get('stage') or request.GET.get('stage') or ''
    change_type = data.get('change_type') or request.POST.get('change_type') or ''

    try:
        approval, img = _record_design_review_request(request, img, 'rejected', reason, stage, change_type)
    except PermissionDenied as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=403)
    except ValidationError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except ValueError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=409)
    except Exception:
        logger.exception('Unable to save design review')
        return JsonResponse({'status': 'error', 'message': _('Review could not be saved. Please retry.')}, status=503)

    return JsonResponse({
        'status': 'success',
        'approval_status': img.approval_status,
        'rejection_reason': reason,
        'cad_status': approval.cad_status,
        'ptm_status': approval.ptm_status,
        'ed_status': approval.ed_status,
        'md_status': approval.md_status,
        'cad_change_type': approval.cad_change_type,
        'ptm_change_type': approval.ptm_change_type,
        'ed_change_type': approval.ed_change_type,
        'md_change_type': approval.md_change_type,
        'message': _('Design image rejected with feedback.')
    })


@login_required
@require_POST
def reset_design_stage_api(request, image_id):
    img = get_object_or_404(PatternDesignImage, id=image_id)
    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        data = request.POST

    stage = (data.get('stage') or request.POST.get('stage') or '').strip()
    reason = data.get('reason') if 'reason' in data else request.POST.get('reason', '')
    expected_cycle = data.get('expected_cycle') if 'expected_cycle' in data else request.POST.get('expected_cycle', '')
    expected_stage_status = data.get('expected_stage_status') if 'expected_stage_status' in data else request.POST.get('expected_stage_status', '')
    expected_decided_at = data.get('expected_decided_at') if 'expected_decided_at' in data else request.POST.get('expected_decided_at', '')

    try:
        approval, img, audit = reset_design_review_stage(
            img,
            request.user,
            stage,
            reason=reason or '',
            expected_cycle=expected_cycle,
            expected_stage_status=expected_stage_status or '',
            expected_decided_at=expected_decided_at or '',
        )
    except PermissionDenied as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=403)
    except ValidationError as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        return JsonResponse({'status': 'error', 'message': msg}, status=400)
    except ValueError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=409)
    except Exception:
        logger.exception('Unable to reset design approval stage')
        return JsonResponse({'status': 'error', 'message': _('Could not reset decision. Please retry.')}, status=503)

    return JsonResponse({
        'status': 'success',
        'audit_id': audit.pk,
        'stage': audit.stage,
        'cycle': approval.cycle,
        'overall_status': approval.status,
        'approval_status': img.approval_status,
        'cad_status': approval.cad_status,
        'ptm_status': approval.ptm_status,
        'ed_status': approval.ed_status,
        'md_status': approval.md_status,
        'message': _('%(stage)s decision reset to Pending.') % {'stage': audit.stage},
    })


def _resubmit_design(img, user, replacement_file=None, title=''):
    """Advance exactly one rejected review cycle, even from stale tabs."""
    from .services.activity_permissions import require
    require(user, 'design.resubmit_own' if img.uploaded_by_id == user.pk else 'design.resubmit_all')
    new_names = []
    try:
        if _is_design_readonly_viewer(user):
            raise PermissionDenied(_("Your design review access is read-only."))
        if img.uploaded_by_id != user.id and not is_active_superuser(user):
            raise PermissionDenied(_("Only the submitting designer can resubmit."))
        if img.approval_status != 'rejected':
            raise ValidationError(_("Only rejected designs can be resubmitted."))
        replacement_name = None
        thumbnail_name = ''
        if replacement_file:
            ext = os.path.splitext(replacement_file.name)[1].lower()
            if ext not in ALLOWED_DESIGN_EXTENSIONS or not 0 < replacement_file.size <= 50 * 1024 * 1024:
                raise ValidationError(_("Unsupported or empty file, or file exceeds the 50 MB limit."))
            if ext == '.pdf':
                validate_design_pdf(replacement_file)
            thumbnail_file = None
            if ext in {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'}:
                try:
                    replacement_file.seek(0)
                    with Image.open(replacement_file) as source:
                        preview = source.convert('RGB')
                        preview.thumbnail((640, 480), Image.Resampling.LANCZOS)
                        out = io.BytesIO()
                        preview.save(out, format='WEBP', quality=82)
                        stem = os.path.splitext(os.path.basename(replacement_file.name))[0][:80]
                        thumbnail_file = ContentFile(out.getvalue(), name=f'{stem}-thumb.webp')
                except (UnidentifiedImageError, OSError, ValueError):
                    logger.warning('Replacement image has no usable thumbnail: %s', replacement_file.name)
                finally:
                    replacement_file.seek(0)
            replacement_file.seek(0)
            if ext == '.pdf':
                save_design_pdf(img.image, replacement_file, _unique_design_storage_name(replacement_file.name))
            else:
                img.image.save(
                    _unique_design_storage_name(replacement_file.name), replacement_file, save=False
                )
            replacement_name = img.image.name
            new_names.append(replacement_name)
            if thumbnail_file:
                img.thumbnail.save(
                    _unique_design_storage_name(thumbnail_file.name), thumbnail_file, save=False
                )
                thumbnail_name = img.thumbnail.name
                new_names.append(thumbnail_name)

        with transaction.atomic():
            actor = _locked_upload_actor(user)
            if not actor.is_active or not _can_manage_design_assets(actor) or _is_design_readonly_viewer(actor):
                raise PermissionDenied(_("Only the submitting designer can resubmit."))
            img = PatternDesignImage.objects.select_for_update().get(pk=img.pk)
            if img.uploaded_by_id != actor.id and not is_active_superuser(actor):
                raise PermissionDenied(_("Only the submitting designer can resubmit."))
            if img.approval_status != 'rejected':
                raise ValidationError(_("Only rejected designs can be resubmitted."))
            if replacement_file:
                img.image = replacement_name
                img.file_size = replacement_file.size
                img.thumbnail = thumbnail_name
            if title:
                img.title = title[:255]
            if replacement_file or title:
                img.save()
            approval = submit_design_for_approval(img, actor, is_resubmission=True)
        return approval
    except Exception:
        try:
            committed_replacement = bool(
                new_names and PatternDesignImage.objects.filter(
                    pk=img.pk, image=new_names[0]
                ).exists()
            )
        except Exception:
            logger.exception('Could not confirm resubmission rollback for image %s; retaining media', img.pk)
            committed_replacement = True
        if not committed_replacement:
            for name in new_names:
                try:
                    design_file_storage(name).delete(name)
                except Exception:
                    logger.warning('Could not clean up failed resubmission media %s', name)
        raise


@login_required
@require_POST
def resubmit_design_image_api(request, image_id):
    img = get_object_or_404(PatternDesignImage, id=image_id)
    try:
        approval = _resubmit_design(
            img, request.user,
            replacement_file=request.FILES.get('image'),
            title=request.POST.get('title', '').strip(),
        )
    except PermissionDenied as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=403)
    except ValidationError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc.messages[0])}, status=409)
    except Exception:
        logger.exception('Design resubmission failed')
        return JsonResponse({'status': 'error', 'message': _('Resubmission could not be saved. Please try again.')}, status=503)
    return JsonResponse({
        'status': 'success', 'approval_status': 'pending',
        'cycle': approval.cycle,
        'message': _('Design resubmitted successfully for CAD and PTM review.'),
    })


DESIGN_QUEUE_STATUSES = {'active', 'my_pending', 'partially_approved', 'rejected', 'rework', 'reconsideration', 'approved', 'all'}


def _design_queue_params(request, prefix='queue_'):
    """Carry only known queue filters, never a caller-supplied return URL."""
    profile = getattr(request.user, 'workflow_profile', None)
    default = 'all' if profile and profile.role == WorkflowRoles.FREELANCE_3D_DESIGNER else 'active'
    status = request.GET.get(prefix + 'status', default)
    params = {'stage': 'designer', 'status': status if status in DESIGN_QUEUE_STATUSES else default}
    search = request.GET.get(prefix + 'search', '').strip()
    if search:
        params['search'] = search
    page = request.GET.get(prefix + 'page', '')
    if page.isascii() and page.isdecimal() and 0 < len(page) <= 6 and int(page) > 0:
        params['page'] = page
    return params


def _design_queue_url(request):
    params = QueryDict(mutable=True)
    params.update(_design_queue_params(request))
    return reverse('approvals_list') + '?' + params.urlencode()


@login_required
def design_approvals_list(request):
    # Preserve bookmarks and old notification fallback links without a second list.
    if not _can_user_access_designer_approvals(request.user):
        raise PermissionDenied(_("You cannot access design approvals."))
    params = _design_queue_params(request, prefix='')
    tab = request.GET.get('tab') or request.GET.get('status')
    if tab in ('pending', 'approved', 'rejected', 'all'):
        params['status'] = {'pending': 'my_pending' if design_review_roles(request.user) else 'active'}.get(tab, tab)
    query = QueryDict(mutable=True)
    query.update(params)
    return redirect(reverse('approvals_list') + '?' + query.urlencode())


@login_required
def design_approval_detail(request, image_id):
    design_image = get_object_or_404(
        PatternDesignImage.objects.select_related(
            'uploaded_by', 'vehicle__sub_model__model__brand',
            'folder__vehicle__sub_model__model__brand'
        ).prefetch_related(
            'approval_requests__designer',
            'approval_requests__cad_reviewer',
            'approval_requests__ptm_reviewer',
            'approval_requests__ed_reviewer',
            'approval_requests__md_reviewer',
            'approval_requests__voice_notes',
            'approval_requests__workflow_transitions__rollback_record',
            'approval_requests__reset_audits__previous_reviewer',
            'approval_requests__reset_audits__reset_by',
        ),
        id=image_id
    )
    user = request.user
    prof = getattr(user, 'workflow_profile', None)
    is_designer = bool(prof and prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER)
    approval_role = getattr(prof, 'approval_role', None) if prof else None
    is_su = is_active_superuser(user)
    if not _can_user_access_designer_approvals(user):
        raise PermissionDenied(_("You cannot access design approvals."))

    # Access control: Freelancers can only view their own designs
    if is_designer and design_image.uploaded_by_id != user.id:
        raise PermissionDenied(_("You can only view your own submitted designs."))

    # OM/PM inspect the workflow without mutating decisions or revision history.
    if request.method == 'POST' and _is_design_readonly_viewer(user):
        raise PermissionDenied(_("Your design review access is read-only."))

    # Handle POST submission from form
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'review':
            stage = request.POST.get('stage')
            decision = request.POST.get('decision')
            comment = request.POST.get('comment', '')
            change_type = request.POST.get('change_type', '')
            try:
                _record_design_review_request(request, design_image, decision, comment, stage, change_type)
                messages.success(request, _("Your review decision has been recorded."))
            except (PermissionDenied, ValidationError, ValueError) as exc:
                messages.error(request, str(exc))
            except Exception:
                logger.exception('Unable to save design review')
                messages.error(request, _("Review could not be saved. Please retry."))
            return redirect(reverse('design_approval_detail', args=[design_image.id]) + ('?' + request.GET.urlencode() if request.GET else ''))
        elif action == 'resubmit':
            try:
                _resubmit_design(
                    design_image, user,
                    replacement_file=request.FILES.get('image'),
                    title=request.POST.get('title', '').strip(),
                )
                messages.success(request, _("Design resubmitted successfully for CAD and PTM review."))
            except (PermissionDenied, ValidationError) as exc:
                messages.error(request, str(exc))
            except Exception:
                logger.exception('Design resubmission failed')
                messages.error(request, _("Resubmission could not be saved. Please try again."))
            return redirect(reverse('design_approval_detail', args=[design_image.id]) + ('?' + request.GET.urlencode() if request.GET else ''))
        elif action == 'reset_stage':
            stage = request.POST.get('stage')
            reason = request.POST.get('reason', '')
            expected_cycle = request.POST.get('expected_cycle')
            expected_stage_status = request.POST.get('expected_stage_status', '')
            expected_decided_at = request.POST.get('expected_decided_at', '')
            try:
                if not can_admin_reset_design(user, design_image):
                    raise PermissionDenied(_("Only authorized administrators can reset completed design approval decisions."))
                parsed_cycle = int(expected_cycle) if str(expected_cycle or '').strip() else None
                reset_design_review_stage(
                    design_image,
                    user,
                    stage,
                    reason=reason,
                    expected_cycle=parsed_cycle,
                    expected_stage_status=expected_stage_status,
                    expected_decided_at=expected_decided_at,
                )
                messages.success(request, _("Stage approval decision reset to Pending."))
            except (PermissionDenied, ValidationError, ValueError) as exc:
                messages.error(request, str(exc))
            except Exception:
                logger.exception('Unable to reset design approval stage')
                messages.error(request, _("Approval decision could not be reset. Please retry."))
            return redirect(reverse('design_approval_detail', args=[design_image.id]) + ('?' + request.GET.urlencode() if request.GET else ''))

    latest_approval = design_image.latest_approval
    history_cycles = sorted(design_image.approval_requests.all(), key=lambda item: item.cycle, reverse=True)

    can_review_action = activity_granted(user, 'design_approval.approve') or activity_granted(user, 'design_approval.reject')
    can_review_cad = bool(can_review_action and latest_approval and latest_approval.cad_status == 'pending' and can_user_review_design_stage(user, design_image, ApprovalRoles.CAD))
    can_review_ptm = bool(can_review_action and latest_approval and latest_approval.ptm_status == 'pending' and can_user_review_design_stage(user, design_image, ApprovalRoles.PTM))
    can_review_ed = bool(can_review_action and latest_approval and latest_approval.ed_status == 'pending' and can_user_review_design_stage(user, design_image, ApprovalRoles.ED))
    can_review_md = bool(can_review_action and latest_approval and latest_approval.md_status == 'pending' and can_user_review_design_stage(user, design_image, ApprovalRoles.MD))
    can_resubmit = bool(
        (design_image.uploaded_by_id == user.id or is_su)
        and design_image.approval_status == 'rejected'
        and not _is_design_readonly_viewer(user)
    )

    vehicle = design_image.vehicle or (design_image.folder.vehicle if design_image.folder else None)
    vehicle_name = ''
    if vehicle:
        # Match Pattern Master's Brand Model Years Submodel naming convention.
        sub_model = vehicle.sub_model
        years = f'{vehicle.year_start}-{vehicle.year_end}' if vehicle.year_start and vehicle.year_end else str(vehicle).strip()
        vehicle_name = ' '.join(part for part in (
            sub_model.model.brand.name, sub_model.model.name, years,
            sub_model.name if sub_model.name != '-' else '',
        ) if part)

    # Navigation stays within the same designer's folder (or direct pattern).
    # Unassociated legacy files never expand into an unscoped gallery.
    images = _visible_design_images_qs(user, PatternDesignImage.objects.filter(
        uploaded_by_id=design_image.uploaded_by_id, is_reference=False,
    ))
    if design_image.folder_id:
        images = images.filter(folder_id=design_image.folder_id)
    elif design_image.vehicle_id:
        images = images.filter(vehicle_id=design_image.vehicle_id, folder__isnull=True)
    else:
        images = images.filter(pk=design_image.pk)
    preview_images = []
    for image in images.order_by('uploaded_at', 'pk'):
        if image.image and _get_design_file_info(image.image.name)[0] == 'image':
            preview_images.append({
                'id': image.pk,
                'title': image.title or os.path.basename(image.image.name),
                'url': reverse('pattern_design_image_download', args=[image.pk]),
                'thumbnail': reverse('design_comparison_file', args=[image.pk]) + ('?thumbnail=1' if image.thumbnail else ''),
            })

    # Render business-eligible form shells so live feature grants can reveal the
    # existing actions without replacing unsaved text/voice drafts. Each action
    # is hidden declaratively and independently authorized on submission.
    can_reset = can_admin_reset_design(user, design_image)
    review_stages = []
    stage_reset_meta = {}
    for role, allowed in (('cad', can_review_cad), ('ptm', can_review_ptm), ('ed', can_review_ed), ('md', can_review_md)):
        decided_at = getattr(latest_approval, role + '_decided_at') if latest_approval else None
        if latest_approval:
            stage_status = getattr(latest_approval, role + '_status')
            if stage_status == 'not_required':
                continue
            stage_label = getattr(latest_approval, 'get_' + role + '_status_display')()
        else:
            if design_image.approval_status != 'pending' or role not in ('cad', 'ptm'):
                continue
            stage_status = 'not_submitted'
            stage_label = _('Not submitted')
        can_reset_stage = bool(can_reset and latest_approval and stage_status in ('approved', 'rejected'))
        decided_at_iso = decided_at.isoformat() if decided_at else ''
        stage_reset_meta[role] = {
            'can_reset': can_reset_stage,
            'status': stage_status,
            'decided_at_iso': decided_at_iso,
        }
        review_stages.append({
            'role': role, 'status': stage_status,
            'label': stage_label,
            'can_review': allowed,
            'can_reset': can_reset_stage,
            'decided_at_iso': decided_at_iso,
        })
    own_roles = design_review_roles(user)
    active_stage_roles = [stage['role'] for stage in review_stages]
    if can_admin_review_designs(user):
        initial_stage = ''
    elif own_roles and own_roles[0].lower() in active_stage_roles:
        initial_stage = own_roles[0].lower()
    else:
        initial_stage = active_stage_roles[0] if active_stage_roles else 'cad'
    from management.services.design_workflow_transition import preserved_transition_stages
    history_entries = [
        {
            'record': cycle_item,
            'transition': cycle_item.active_transition,
            'legacy_stages': preserved_transition_stages(cycle_item),
            'resets': sorted(cycle_item.reset_audits.all(), key=lambda item: (item.reset_at, item.pk)),
        }
        for cycle_item in history_cycles
    ]
    file_type, file_ext = _get_design_file_info(design_image.image.name or design_image.title)
    context = {
        'design_queue_url': _design_queue_url(request),
        'review_stages': review_stages,
        'stage_reset_meta': stage_reset_meta,
        'initial_review_stage': initial_stage,
        'review_overall_status': latest_approval.status if latest_approval else design_image.approval_status,
        'review_overall_label': latest_approval.get_status_display() if latest_approval else design_image.get_approval_status_display(),
        'design_filename': design_image.title or os.path.basename(design_image.image.name),
        'design_file_ext': file_ext.upper(),
        'design_image': design_image,
        'design_vehicle': vehicle,
        'design_vehicle_name': vehicle_name,
        'preview_images': preview_images,
        'design_file_type': file_type,
        'latest_approval': latest_approval,
        'history_cycles': history_cycles,
        'history_entries': history_entries,
        'review_voice_notes': [serialize_voice_note(note, note.approval) for note in DesignReviewVoiceNote.objects.filter(
            approval__design_image=design_image).select_related('approval')],
        'is_designer': is_designer,
        'can_review_as_cad': can_review_cad,
        'can_review_as_ptm': can_review_ptm,
        'can_review_as_ed': can_review_ed,
        'can_review_as_md': can_review_md,
        'can_resubmit': can_resubmit,
        'can_admin_review': can_admin_review_designs(user),
        'can_admin_reset_design': can_reset,
        'reset_stage_url': reverse('reset_design_stage_api', args=[design_image.pk]),
        'is_superuser': is_su,
    }
    if request.GET.get('workspace') == 'comparison':
        # Same authorized detail route and POST handler; only the presentation changes.
        admin = can_admin_review_designs(user)
        role = own_roles[0].upper() if len(own_roles) == 1 else ''
        context.update({
            'comparison_workspace': True,
            'workspace_heading': _comparison_approval_heading(user),
            'workspace_readonly': not admin and not role,
            'initial_review_stage': '' if admin or not role else role.lower(),
            'workspace_cycles': [],
        })
        for approval in sorted(history_cycles, key=lambda item: item.cycle):
            events, snapshots = [], []
            for stage in ('cad', 'ptm', 'ed', 'md'):
                decided = getattr(approval, stage + '_decided_at')
                if not decided:
                    if getattr(approval, stage + '_status') in ('approved', 'rejected'):
                        snapshots.append({'role': stage.upper(), 'status': getattr(approval, stage + '_status'), 'label': getattr(approval, 'get_' + stage + '_status_display')()})
                    continue  # A current status without a recorded decision is not an audit event.
                reviewer = getattr(approval, stage + '_reviewer')
                events.append({
                    'role': stage.upper(), 'status': getattr(approval, stage + '_status'),
                    'label': getattr(approval, 'get_' + stage + '_status_display')(),
                    'reviewer': reviewer.username if reviewer else _('Reviewer no longer available'),
                    'timestamp': decided, 'comment': getattr(approval, stage + '_comment'),
                    'classification': getattr(approval, stage + '_change_type'),
                    'legacy_preserved': False,
                })
            tr = approval.active_transition
            if tr:
                for legacy in preserved_transition_stages(approval):
                    if not legacy['decided_at']:
                        snapshots.append({
                            'role': f"{legacy['role']} ({_('Legacy')})",
                            'status': legacy['status'],
                            'label': legacy['label'],
                        })
                        continue
                    events.append({
                        'role': f"{legacy['role']} ({_('Legacy')})",
                        'status': legacy['status'],
                        'label': legacy['label'],
                        'reviewer': legacy['reviewer'] or _('Reviewer no longer available'),
                        'timestamp': legacy['decided_at'],
                        'comment': legacy['comment'],
                        'classification': legacy['change_type'],
                        'legacy_preserved': True,
                    })
            for audit in approval.reset_audits.all():
                prev_stage_label = audit.previous_status_label
                events.append({
                    'role': audit.stage,
                    'status': 'reset',
                    'label': _('Decision Reset'),
                    'reviewer': audit.reset_by_username or (audit.reset_by.username if audit.reset_by else _('Administrator')),
                    'timestamp': audit.reset_at,
                    'comment': audit.reason,
                    'classification': audit.previous_change_type,
                    'legacy_preserved': False,
                    'is_reset': True,
                    'audit_id': audit.pk,
                    'previous_status': audit.previous_status,
                    'previous_label': prev_stage_label,
                    'previous_reviewer': audit.previous_reviewer_name or (
                        audit.previous_reviewer.get_full_name() or audit.previous_reviewer.username
                        if audit.previous_reviewer else _('Reviewer no longer available')
                    ),
                    'previous_decided_at': audit.previous_decided_at,
                    'previous_comment': audit.previous_comment,
                })
            context['workspace_cycles'].append({
                'record': approval,
                'transition': tr,
                'events': sorted(events, key=lambda item: (item['timestamp'], 1 if item.get('is_reset') else 0, item.get('audit_id') or 0)),
                'snapshots': snapshots,
            })
        _limit_design_history(context, user)
        response = render(request, 'management/includes/design_comparison_approval.html', context)
        response['Cache-Control'] = 'private, no-store'
        return response
    _limit_design_history(context, user)
    return render(request, 'management/design_approval_detail.html', context)



@login_required
def master_settings(request):
    if not is_workflow_admin(request.user):
        messages.error(request, _("This page is restricted to administrators only."))
        return redirect('index')

    if request.method == "POST":
        form = MasterSettingForm(request.POST)
        if form.is_valid():
            mas=form.save()
            ActivityLog.objects.create(
                user=request.user,
                action="created",
                object_type="Master Setting",
                object_name=mas.category + " - " + mas.name
            )
            return redirect('master_settings')
    else:
        form = MasterSettingForm()

    # Fetch existing master settings, grouped by category
    master_settings = {}
    for category, category_label in MasterSetting.CATEGORY_CHOICES:
        if category in {'Country', 'Reported By'}:
            continue
        if category == 'Material':
            master_settings[category] = MasterSetting.objects.filter(category=category).prefetch_related('variants')
        else:
            master_settings[category] = MasterSetting.objects.filter(category=category)

    return render(request, 'management/master_settings.html', {
        'form': form,
        'master_settings': master_settings
    })

@login_required
def get_material_variants(request, setting_id):
    if not is_workflow_admin(request.user):
        raise PermissionDenied('Only administrators can access master settings.')
    setting = get_object_or_404(MasterSetting, id=setting_id, category='Material')
    variants = [
        {'id': v.id, 'name': v.name, 'order': v.display_order, 'display_order': v.display_order}
        for v in setting.variants.all().order_by('display_order', 'id')
    ]
    return JsonResponse({'status': 'success', 'success': True, 'setting_id': setting.id, 'name': setting.name, 'variants': variants})

@login_required
@require_POST
def edit_master_setting(request, setting_id):
    if not is_workflow_admin(request.user):
        raise PermissionDenied('Only administrators can edit master settings.')
    setting = get_object_or_404(MasterSetting, id=setting_id)

    # Material-specific variant management with atomic transactions
    if setting.category == 'Material':
        delete_variant_id = request.POST.get('delete_variant_id')
        if delete_variant_id is not None:
            try:
                variant_id = int(delete_variant_id)
            except (TypeError, ValueError):
                return JsonResponse({'status': 'error', 'message': _('Invalid variant.')}, status=400)
            with transaction.atomic():
                # Lock the parent so concurrent edits and deletes of this material serialize.
                setting = MasterSetting.objects.select_for_update().get(pk=setting.pk)
                variant = MaterialVariant.objects.filter(material=setting, pk=variant_id).first()
                if variant is None:
                    return JsonResponse({'status': 'error', 'message': _('Variant no longer exists.')}, status=404)
                variant_name = variant.name
                variant.delete()
                ActivityLog.objects.create(
                    user=request.user,
                    action='deleted',
                    object_type='Material Variant',
                    object_name=f'{setting.name} - {variant_name}',
                )
                variants_list = [
                    {'id': v.id, 'name': v.name, 'order': v.display_order, 'display_order': v.display_order}
                    for v in setting.variants.all().order_by('display_order', 'id')
                ]
            return JsonResponse({
                'status': 'success', 'success': True, 'setting_id': setting.id,
                'name': setting.name, 'variants': variants_list,
            })

        new_name = request.POST.get('name', '').strip()
        if not new_name:
            if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.headers.get('accept') == 'application/json':
                return JsonResponse({'status': 'error', 'success': False, 'message': _('Material name cannot be empty.'), 'error': _('Material name cannot be empty.')}, status=400)
            messages.error(request, _('Material name cannot be empty.'))
            return redirect('master_settings')

        if new_name != setting.name and MasterSetting.objects.filter(category='Material', name=new_name).exclude(id=setting.id).exists():
            if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.headers.get('accept') == 'application/json':
                return JsonResponse({'status': 'error', 'success': False, 'message': _('A Material with this name already exists.'), 'error': _('A Material with this name already exists.')}, status=400)
            messages.error(request, _('A Material with this name already exists.'))
            return redirect('master_settings')

        variants_json = request.POST.get('variants_json')
        variants_data = None
        if variants_json:
            try:
                variants_data = json.loads(variants_json)
            except Exception:
                variants_data = None

        with transaction.atomic():
            setting.name = new_name
            setting.save()

            if variants_data is not None and isinstance(variants_data, list):
                valid_variants = []
                seen_names = set()
                for idx, v in enumerate(variants_data):
                    v_name = (v.get('name') if isinstance(v, dict) else str(v)).strip()
                    if v_name and v_name.lower() not in seen_names:
                        seen_names.add(v_name.lower())
                        v_id = v.get('id') if isinstance(v, dict) else None
                        try:
                            v_id = int(v_id) if v_id else None
                        except (ValueError, TypeError):
                            v_id = None
                        valid_variants.append({
                            'id': v_id,
                            'name': v_name,
                            'display_order': idx
                        })

                existing_map = {v.id: v for v in setting.variants.all()}
                existing_by_name = {v.name.lower(): v for v in existing_map.values()}
                retained_ids = set()

                for item in valid_variants:
                    if item['id'] and item['id'] in existing_map:
                        v_obj = existing_map[item['id']]
                        v_obj.name = item['name']
                        v_obj.display_order = item['display_order']
                        v_obj.save(update_fields=['name', 'display_order', 'updated_at'])
                        retained_ids.add(v_obj.id)
                    elif item['name'].lower() in existing_by_name:
                        v_obj = existing_by_name[item['name'].lower()]
                        v_obj.display_order = item['display_order']
                        v_obj.save(update_fields=['display_order', 'updated_at'])
                        retained_ids.add(v_obj.id)
                    else:
                        new_v = MaterialVariant.objects.create(
                            material=setting,
                            name=item['name'],
                            display_order=item['display_order']
                        )
                        retained_ids.add(new_v.id)

                setting.variants.exclude(id__in=retained_ids).delete()

            ActivityLog.objects.create(
                user=request.user,
                action="updated",
                object_type="Master Setting",
                object_name=f"Material - {setting.name}"
            )

        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.headers.get('accept') == 'application/json':
            variants_list = [
                {'id': v.id, 'name': v.name, 'order': v.display_order, 'display_order': v.display_order}
                for v in setting.variants.all().order_by('display_order', 'id')
            ]
            return JsonResponse({
                'status': 'success',
                'success': True,
                'setting_id': setting.id,
                'name': setting.name,
                'variants': variants_list,
                'message': _('Material and variants updated successfully.')
            })

        messages.success(request, _('Material and variants updated successfully.'))
        return redirect('master_settings')

    # Non-material settings preserve existing standard modal & form handling
    if request.method == 'POST':
        form = MasterSettingForm(request.POST, instance=setting)
        if form.is_valid():
            form.save()
            ActivityLog.objects.create(
                user=request.user,
                action="updated",
                object_type="Master Setting",
                object_name=setting.category + " - " + setting.name
            )
            return redirect('master_settings')
    else:
        form = MasterSettingForm(instance=setting)

    return render(request, 'management/edit_master_setting.html', {
        'form': form,
        'setting': setting
    })

@login_required
@require_POST
def delete_master_setting(request, setting_id):
    if not is_workflow_admin(request.user):
        raise PermissionDenied('Only administrators can delete master settings.')
    setting = get_object_or_404(MasterSetting, id=setting_id)
    ActivityLog.objects.create(
        user=request.user,
        action="deleted",
        object_type="Master Setting",
        object_name=setting.category + " - " + setting.name
    )
    setting.delete()
    return redirect('master_settings')


@login_required
def add_complaint(request):
    if not can_user_create_complaint(request.user):
        raise PermissionDenied('Your role can view complaints but cannot create them.')
    allowed_complaint_types = allowed_complaint_types_for_user(request.user)
    default_complaint_type = allowed_complaint_types[0]
    selected_complaint_type = request.POST.get('complaint_type', default_complaint_type)
    if request.method == 'POST' and not can_user_create_complaint_type(
        request.user,
        selected_complaint_type,
    ):
        raise PermissionDenied('Your role cannot create the selected complaint type.')
    if selected_complaint_type not in allowed_complaint_types:
        selected_complaint_type = default_complaint_type
    template_context = {
        'selected_complaint_type': selected_complaint_type,
        'allowed_complaint_types': allowed_complaint_types,
        'complaint_type_dock_width': {1: 280, 3: 760, 4: 980}.get(
            len(allowed_complaint_types),
            980,
        ),
        'direct_media_uploads': settings.USE_S3_STORAGE,
        'media_upload_batch': None,
    }
    if request.method == 'POST':
        form = ComplaintForm(request.POST, complaint_type=selected_complaint_type)
        _configure_complaint_form(form, request.user)
        uploaded_files = request.FILES.getlist('media_files')
        upload_ids = request.POST.getlist('media_upload_ids')
        upload_batch_id = request.POST.get('media_upload_batch')
        if settings.USE_S3_STORAGE and uploaded_files:
            form.add_error(None, _('Complaint media must be uploaded directly to object storage.'))
        try:
            if not settings.USE_S3_STORAGE:
                _validate_complaint_media_files(uploaded_files)
        except ValidationError as exc:
            form.add_error(None, exc)
            if upload_ids:
                discard_uploads(request.user, upload_ids)
            template_context.update(_media_upload_template_context(request.user))
            return render(request, 'management/add_complaint.html', {'form': form, **template_context})
        if form.is_valid():
            complaint = form.save(commit=False)
            complaint.complaint_type = selected_complaint_type
            try:
                prepare_complaint_for_create(complaint, request.user)
            except (PermissionError, ValueError) as exc:
                messages.error(request, str(exc))
                if upload_ids:
                    discard_uploads(request.user, upload_ids)
                template_context.update(_media_upload_template_context(request.user))
                return render(request, 'management/add_complaint.html', {'form': form, **template_context})
            stored_names = []
            try:
                inspected_uploads = None
                if settings.USE_S3_STORAGE:
                    batch = get_owned_batch(request.user, upload_batch_id)
                    inspected_uploads = inspect_pending_uploads(
                        request.user, batch, upload_ids,
                    )
                with transaction.atomic():
                    if settings.USE_S3_STORAGE:
                        actor = _locked_upload_actor(request.user)
                        if not actor.is_active:
                            raise ValidationError(_('Your account is no longer active.'))
                        try:
                            prepare_complaint_for_create(complaint, actor)
                        except (PermissionError, ValueError) as exc:
                            raise ValidationError(str(exc)) from exc
                    complaint.save()
                    initialize_created_complaint(complaint, request.user)
                    if settings.USE_S3_STORAGE:
                        batch = get_owned_batch(request.user, upload_batch_id, for_update=True)
                        verified_uploads = verify_pending_uploads(
                            request.user,
                            batch,
                            upload_ids,
                            inspected=inspected_uploads,
                        )
                        attach_verified_uploads(complaint, verified_uploads)
                    else:
                        stored_names = _save_complaint_media_files(complaint, uploaded_files)
                    ActivityLog.objects.create(
                        user=request.user,
                        action='created',
                        object_type='complaint',
                        object_name=complaint.complaint_id,
                    )
            except ValidationError as exc:
                if upload_ids:
                    discard_uploads(request.user, upload_ids)
                form.add_error(None, exc)
                template_context.update(_media_upload_template_context(request.user))
                return render(request, 'management/add_complaint.html', {'form': form, **template_context})
            except Exception:
                for stored_name in stored_names:
                    default_storage.delete(stored_name)
                if upload_ids:
                    discard_uploads(request.user, upload_ids)
                logger.exception('Unable to create complaint for user %s', request.user.pk)
                form.add_error(None, _('The complaint could not be saved. Please try again.'))
                template_context.update(_media_upload_template_context(request.user))
                return render(request, 'management/add_complaint.html', {'form': form, **template_context})
            return redirect('complaint_list')
        if upload_ids:
            discard_uploads(request.user, upload_ids)
        template_context.update(_media_upload_template_context(request.user))
    else:
        initial = {}
        brand_id = request.GET.get('brand')
        model_id = request.GET.get('model')
        sub_model_id = request.GET.get('sub_model')
        year_id = request.GET.get('year')
        if year_id:
            try:
                yr = YearRange.objects.select_related('sub_model__model__brand').get(pk=year_id)
                initial['year'] = yr.id
                if yr.sub_model:
                    initial['sub_model'] = yr.sub_model.id
                    if yr.sub_model.model:
                        initial['model'] = yr.sub_model.model.id
                        if yr.sub_model.model.brand:
                            initial['brand'] = yr.sub_model.model.brand.id
            except (YearRange.DoesNotExist, ValueError):
                initial['year'] = year_id
        if brand_id:
            initial['brand'] = brand_id
        if model_id:
            initial['model'] = model_id
        if sub_model_id:
            initial['sub_model'] = sub_model_id

        form = ComplaintForm(initial=initial, complaint_type=selected_complaint_type)
        _configure_complaint_form(form, request.user)
        template_context.update(_media_upload_template_context(request.user))
    return render(request, 'management/add_complaint.html', {'form': form, **template_context})

@login_required
def get_brands(request):
    brands = Brand.objects.all().values('id', 'name')
    return JsonResponse(list(brands), safe=False)

@login_required
def get_models(request, brand_id):
    models = Model.objects.filter(brand_id=brand_id).values('id', 'name')
    return JsonResponse(list(models), safe=False)

@login_required
def get_sub_models(request, model_id):
    sub_models = SubModel.objects.filter(model_id=model_id).values('id', 'name')
    return JsonResponse(list(sub_models), safe=False)

@login_required
def get_year_ranges(request, sub_model_id):
    year_ranges = YearRange.objects.filter(sub_model_id=sub_model_id).order_by(
        'year_start', 'year_end'
    ).values('id', 'year_start', 'year_end')
    return JsonResponse([{'id': yr['id'], 'range': f"{yr['year_start'] % 100}-{yr['year_end'] % 100}"} for yr in year_ranges], safe=False)


@login_required
def get_available_years(request):
    model_id = request.GET.get('model')
    sub_model_id = request.GET.get('sub_model')

    if not model_id:
        return JsonResponse([], safe=False)

    try:
        model = Model.objects.select_related('brand').get(pk=model_id)
    except (Model.DoesNotExist, ValueError):
        return JsonResponse([], safe=False)

    yr_qs = YearRange.objects.filter(sub_model__model_id=model.id).select_related('sub_model')
    if sub_model_id:
        try:
            yr_qs = yr_qs.filter(sub_model_id=int(sub_model_id))
        except (ValueError, TypeError):
            pass

    yr_list = list(yr_qs.order_by('year_start', 'year_end'))
    if not yr_list:
        return JsonResponse([], safe=False)

    skus = SKU.objects.select_related('region').all()
    country_id = request.GET.get('country')
    region_id = request.GET.get('region')
    region_filter = None

    if region_id:
        region_filter = Q(region_id=region_id)
    else:
        selected_country = None
        if country_id:
            selected_country = MasterSetting.objects.filter(
                pk=country_id,
                category='Country',
            ).first()
        if selected_country is None:
            try:
                selected_country = reporting_country_for_user(request.user)
            except PermissionError:
                selected_country = None
        if selected_country:
            region_filter = Q(region__name__iexact=selected_country.name)

    if region_filter is not None and (region_id or skus.filter(region_filter).exists()):
        skus = skus.filter(region_filter)

    brand_name = model.brand.name if model.brand else ''
    model_name = model.name

    if brand_name:
        skus = skus.filter(Q(code__icontains=brand_name) | Q(description__icontains=brand_name))
    if model_name:
        skus = skus.filter(Q(code__icontains=model_name) | Q(description__icontains=model_name))
    if sub_model_id:
        sub_name = SubModel.objects.filter(pk=sub_model_id).values_list('name', flat=True).first()
        if sub_name and sub_name.strip() not in ('-', '', 'null', 'none', 'n/a'):
            skus_sub = skus.filter(Q(code__icontains=sub_name) | Q(description__icontains=sub_name))
            if skus_sub.exists():
                skus = skus_sub

    available_years = []
    seen_ranges = set()

    if skus.exists():
        sku_records = list(skus.filter(format_version=None).values_list('code', 'description'))
        starts = set(skus.filter(format_version=1).values_list('model_start__year', flat=True))
        for yr in yr_list:
            if yr.year_start is None or yr.year_end is None:
                continue
            range_key = (yr.year_start, yr.year_end)
            if range_key in seen_ranges:
                continue

            if yr.year_start != yr.year_end:
                short_range = f"{yr.year_start % 100:02d}-{yr.year_end % 100:02d}"
                full_range = f"{yr.year_start}-{yr.year_end}"
                compact_range = f"{yr.year_start % 100:02d}{yr.year_end % 100:02d}"
            else:
                short_range = f"{yr.year_start % 100:02d}"
                full_range = f"{yr.year_start}"
                compact_range = f"{yr.year_start}"

            matches = None in starts or yr.year_start in starts or any(
                short_range in (c or '') or short_range in (d or '')
                or full_range in (c or '') or full_range in (d or '')
                or compact_range in (c or '') or compact_range in (d or '')
                for c, d in sku_records
            )
            if matches:
                seen_ranges.add(range_key)
                available_years.append({
                    'id': yr.id,
                    'range': short_range,
                    'full_range': full_range,
                    'sub_model_id': yr.sub_model_id,
                })

    if not available_years:
        for yr in yr_list:
            if yr.year_start is None or yr.year_end is None:
                continue
            range_key = (yr.year_start, yr.year_end)
            if range_key in seen_ranges:
                continue
            seen_ranges.add(range_key)
            if yr.year_start != yr.year_end:
                short_range = f"{yr.year_start % 100:02d}-{yr.year_end % 100:02d}"
                full_range = f"{yr.year_start}-{yr.year_end}"
            else:
                short_range = f"{yr.year_start % 100:02d}"
                full_range = f"{yr.year_start}"
            available_years.append({
                'id': yr.id,
                'range': short_range,
                'full_range': full_range,
                'sub_model_id': yr.sub_model_id,
            })

    return JsonResponse(available_years, safe=False)


@login_required
def get_complaint_type_options(request, complaint_type):
    if not can_user_create_complaint_type(request.user, complaint_type):
        raise PermissionDenied('Your role cannot create the selected complaint type.')
    category = complaint_type_master_category(complaint_type)
    if not category:
        return JsonResponse({'error': 'Unknown complaint type.'}, status=400)
    options = MasterSetting.objects.filter(category=category).order_by('name').values('id', 'name')
    return JsonResponse(list(options), safe=False)

@login_required
def get_filtered_skus(request):
    from .services.sku_attributes import choice_label
    skus = SKU.objects.select_related('region').order_by('code', 'pk')
    search = request.GET.get('q', '').strip()[:100]

    country_id = request.GET.get('country')
    region_id = request.GET.get('region')
    region_filter = None

    if region_id:
        region_filter = Q(region_id=region_id)
    else:
        selected_country = None
        if country_id:
            selected_country = MasterSetting.objects.filter(
                pk=country_id,
                category='Country',
            ).first()
        if selected_country is None:
            try:
                selected_country = reporting_country_for_user(request.user)
            except PermissionError:
                selected_country = None
        if selected_country:
            region_filter = Q(region__name__iexact=selected_country.name)

    if region_filter is not None and (region_id or skus.filter(region_filter).exists()):
        skus = skus.filter(region_filter)

    vehicle_lookups = (
        (Brand, request.GET.get('brand')),
        (Model, request.GET.get('model')),
        (SubModel, request.GET.get('sub_model')),
    )
    has_vehicle_filter = any(object_id for model_class, object_id in vehicle_lookups) or bool(request.GET.get('year'))
    if search:
        if len(search) < 2:
            return JsonResponse([], safe=False)
        skus = skus.filter(Q(code__icontains=search) | Q(description__icontains=search))
    elif not has_vehicle_filter:
        return JsonResponse([], safe=False)

    for model_class, object_id in vehicle_lookups:
        if not object_id:
            continue
        term = model_class.objects.filter(pk=object_id).values_list('name', flat=True).first()
        if not term or (model_class == SubModel and term.strip() in ('-', '', 'null', 'none', 'n/a')):
            continue
        skus = skus.filter(Q(code__icontains=term) | Q(description__icontains=term))

    year_id = request.GET.get('year')
    if year_id:
        selected_year = YearRange.objects.filter(pk=year_id).values(
            'year_start', 'year_end'
        ).first()
        if selected_year:
            year_start = selected_year['year_start']
            year_end = selected_year['year_end']
            short_range = f'{year_start % 100:02d}-{year_end % 100:02d}'
            full_range = f'{year_start}-{year_end}'
            compact_range = f'{year_start % 100:02d}{year_end % 100:02d}'
            legacy_match = (
                Q(code__icontains=short_range)
                | Q(description__icontains=short_range)
                | Q(code__icontains=full_range)
                | Q(description__icontains=full_range)
                | Q(code__icontains=compact_range)
                | Q(description__icontains=compact_range)
            )
            skus = skus.filter(
                (Q(format_version=None) & legacy_match)
                | Q(model_start__year=year_start) | Q(model_start__kind='universal')
            )

    data = [
        {
            'id': sku.id,
            'name': choice_label(sku),
        }
        for sku in skus[:50]
    ]
    return JsonResponse(data, safe=False)

@login_required
@gzip_page
def complaint_list(request):
    prof = getattr(request.user, 'workflow_profile', None)
    if prof and prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER:
        return redirect('car_details')
    authorized_complaints = visible_complaints_for_user(request.user, Complaint.objects.select_related(
        'channel', 'country', 'person', 'case_sub_category',
        'series', 'material', 'sku', 'brand', 'model', 'sub_model', 'year',
        'created_by', 'assigned_factory_executive', 'closed_by',
    ).prefetch_related(
        'media_files',
        'approvals__approver_user',
        'timeline_events__user',
    ).all().annotate(
        media_count=Count('media_files', distinct=True),
        approval_count=Count('approvals', distinct=True),
        sort_weight=Case(
            When(status='Closed', then=Value(1)),
            When(workflow_status='closed', then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        )
    ).order_by('sort_weight', '-complaint_id'))
    filter_scope = authorized_complaints
    complaints = authorized_complaints
    search_query = request.GET.get('search', '')[:200]
    allowed_search_fields = {
        'complaint_id': 'complaint_id',
        'batch_order': 'batch_order',
        'complaint_description': 'complaint_description',
        'justification_from_factory': 'justification_from_factory',
        'action_from_factory': 'action_from_factory',
        'complaint_type': 'complaint_type',
        'channel': 'channel__name',
        'country': 'country__name',
        'case_sub_category': 'case_sub_category__name',
        'series': 'series__name',
        'material': 'material__name',
        'description': 'complaint_description',
        'brand': 'brand__name',
        'model': 'model__name',
    }
    search_by = request.GET.get('search_by', 'complaint_id')
    if search_by not in {*allowed_search_fields, 'reported_by'}:
        search_by = 'complaint_id'
    search_field = allowed_search_fields.get(search_by, 'complaint_id')

    # Load complaint filter metadata once and reuse it for both permission
    # validation and column-menu generation. This avoids a duplicate DB scan.
    filter_metadata_rows = list(
        filter_scope.order_by().values_list(
            'complaint_id',
            'brand_id',
            'brand__name',
            'model_id',
            'model__name',
            'country_id',
            'channel_id',
            'case_sub_category_id',
            'case_sub_category__name',
            'created_by_id',
            'created_by__username',
            'person_id',
            'person__name',
            'priority',
            'workflow_status',
        )
    )

    permitted_brand_ids = {
        str(row[1]) for row in filter_metadata_rows
        if row[1] is not None
    }
    permitted_country_ids = {
        str(row[5]) for row in filter_metadata_rows
        if row[5] is not None
    }
    permitted_channel_ids = {
        str(row[6]) for row in filter_metadata_rows
        if row[6] is not None
    }
    permitted_person_ids = {
        str(row[9]) for row in filter_metadata_rows
        if row[9] is not None
    }
    selected_brand = request.GET.get('brand', '')
    selected_brand = selected_brand if selected_brand in permitted_brand_ids else ''
    selected_country = request.GET.get('country', '')
    selected_country = selected_country if selected_country in permitted_country_ids else ''
    selected_channel = request.GET.get('channel', '')
    selected_channel = selected_channel if selected_channel in permitted_channel_ids else ''
    selected_person = request.GET.get('person', '')
    selected_person = selected_person if selected_person in permitted_person_ids else ''
    selected_status = request.GET.get('status', '')
    selected_status = selected_status if selected_status in {'Open', 'Closed', 'On Hold'} else ''
    selected_priority = request.GET.get('priority', '')
    selected_priority = selected_priority if selected_priority in {'High', 'Medium', 'Low'} else ''
    selected_complaint_type = request.GET.get('complaint_type', '')
    complaint_type_values = {value for value, label in ComplaintTypes.CHOICES}
    selected_complaint_type = selected_complaint_type if selected_complaint_type in complaint_type_values else ''

    from_date = request.GET.get('from_date', '')
    to_date = request.GET.get('to_date', '')
    parsed_from_date = parse_date(from_date)
    parsed_to_date = parse_date(to_date)
    from_date = from_date if parsed_from_date else ''
    to_date = to_date if parsed_to_date else ''

    if search_query:
        trimmed_search_query = search_query
        if search_by == 'reported_by':
            complaints = complaints.filter(
                Q(created_by__username__icontains=trimmed_search_query)
                | Q(created_by__first_name__icontains=trimmed_search_query)
                | Q(created_by__last_name__icontains=trimmed_search_query)
                | Q(person__name__icontains=trimmed_search_query)
            )
        elif search_by == 'complaint_type':
            matching_type_values = [
                value
                for value, label in ComplaintTypes.CHOICES
                if trimmed_search_query.lower() in value.lower()
                or trimmed_search_query.lower() in str(label).lower()
                or any(trimmed_search_query.lower() in p.lower() for p in ComplaintTypes.get_prefixes(value))
            ]
            complaints = complaints.filter(
                Q(complaint_type__icontains=trimmed_search_query)
                | Q(complaint_type__in=matching_type_values)
            )
        else:
            filter_kwargs = {f'{search_field}__icontains': trimmed_search_query}
            complaints = complaints.filter(**filter_kwargs)
    if selected_status:
        complaints = complaints.filter(status=selected_status)
    if selected_priority:
        complaints = complaints.filter(priority=selected_priority)
    if selected_channel:
        complaints = complaints.filter(channel=selected_channel)
    if selected_person:
        complaints = complaints.filter(created_by_id=selected_person)

    if selected_brand:
        complaints = complaints.filter(brand_id=selected_brand)

    if selected_country:
        complaints = complaints.filter(country=selected_country)

    if from_date:
        complaints = complaints.filter(date__gte=parsed_from_date)

    if to_date:
        complaints = complaints.filter(date__lte=parsed_to_date)

    if selected_complaint_type:
        complaints = complaints.filter(complaint_type=selected_complaint_type)

    # Column-menu values always come from the complete role-authorized queryset.
    #
    # Fetch all column-filter metadata in ONE database round trip and deduplicate
    # in Python. This preserves the same filter choices while avoiding several
    # sequential DISTINCT queries over a high-latency PostgreSQL connection.
    # filter_metadata_rows was already loaded above for permission validation.

    id_values = set()
    vehicle_labels = {}
    category_labels = {}
    reporter_labels = {}
    present_priorities = set()
    present_workflow_statuses = set()

    for (
        complaint_id,
        brand_id,
        brand_name,
        model_id,
        model_name,
        country_id,
        channel_id,
        category_id,
        category_name,
        user_id,
        username,
        person_id,
        person_name,
        priority,
        workflow_status,
    ) in filter_metadata_rows:

        if complaint_id:
            id_values.add(complaint_id)

        vehicle_value = f'{brand_id or 0}:{model_id or 0}'
        vehicle_label = f'{brand_name or ""} {model_name or ""}'.strip() or '-'
        vehicle_labels.setdefault(
            vehicle_value,
            (vehicle_label, brand_id, model_id),
        )

        category_value = str(category_id or 0)
        category_labels.setdefault(
            category_value,
            (category_name or '-', category_id),
        )

        if user_id:
            reporter_value = f'u:{user_id}'
            reporter_labels.setdefault(
                reporter_value,
                (username or '-', 'user', user_id),
            )
        elif person_id:
            reporter_value = f'p:{person_id}'
            reporter_labels.setdefault(
                reporter_value,
                (person_name or '-', 'person', person_id),
            )
        else:
            reporter_labels.setdefault(
                'none',
                ('-', 'none', None),
            )

        if priority:
            present_priorities.add(priority)

        if workflow_status:
            present_workflow_statuses.add(workflow_status)

    id_options = [
        {'value': value, 'label': value}
        for value in sorted(id_values)
    ]

    vehicle_options = []
    vehicle_filters = {}
    for value, (label, brand_id, model_id) in vehicle_labels.items():
        vehicle_options.append({'value': value, 'label': label})
        vehicle_filters[value] = Q(
            brand_id=brand_id,
            model_id=model_id,
        )
    vehicle_options.sort(key=lambda option: option['label'].casefold())

    category_options = []
    category_filters = {}
    for value, (label, category_id) in category_labels.items():
        category_options.append({'value': value, 'label': label})
        category_filters[value] = Q(case_sub_category_id=category_id)
    category_options.sort(key=lambda option: option['label'].casefold())

    reporter_options = []
    reporter_filters = {}
    for value, (label, reporter_type, reporter_id) in reporter_labels.items():
        reporter_options.append({'value': value, 'label': label})

        if reporter_type == 'user':
            reporter_filters[value] = Q(created_by_id=reporter_id)
        elif reporter_type == 'person':
            reporter_filters[value] = Q(
                created_by__isnull=True,
                person_id=reporter_id,
            )
        else:
            reporter_filters[value] = Q(
                created_by__isnull=True,
                person__isnull=True,
            )

    reporter_options.sort(key=lambda option: option['label'].casefold())

    priority_options = [
        {'value': value, 'label': label}
        for value, label in Complaint._meta.get_field('priority').choices
        if value in present_priorities
    ]

    workflow_options = [
        {'value': value, 'label': label}
        for value, label in WorkflowStatuses.CHOICES
        if value in present_workflow_statuses
    ]

    column_definitions = [
        ('cf_complaint', id_options, None),
        ('cf_vehicle', vehicle_options, vehicle_filters),
        ('cf_category', category_options, category_filters),
        ('cf_reporter', reporter_options, reporter_filters),
        ('cf_priority', priority_options, None),
        ('cf_workflow_status', workflow_options, None),
    ]
    column_filter_config = []
    active_column_filter_pairs = []
    for param, options, custom_filters in column_definitions:
        valid_values = {option['value'] for option in options}
        selected = []
        for value in request.GET.getlist(param)[:100]:
            if value in valid_values and value not in selected:
                selected.append(value)
        column_filter_config.append({
            'param': param,
            'options': options,
            'selected': selected,
        })
        active_column_filter_pairs.extend((param, value) for value in selected)
        if not selected:
            continue
        if param == 'cf_complaint':
            complaints = complaints.filter(complaint_id__in=selected)
        elif param == 'cf_priority':
            complaints = complaints.filter(priority__in=selected)
        elif param == 'cf_workflow_status':
            complaints = complaints.filter(workflow_status__in=selected)
        else:
            combined = Q()
            for value in selected:
                combined |= custom_filters[value]
            complaints = complaints.filter(combined)

    brands = Brand.objects.filter(id__in=permitted_brand_ids).order_by('name')
    countries = MasterSetting.objects.filter(id__in=permitted_country_ids, category='Country').order_by('name')
    channels = MasterSetting.objects.filter(id__in=permitted_channel_ids, category='Channel').order_by('name')
    persons = User.objects.filter(
        id__in=permitted_person_ids,
    ).distinct().order_by('username')
    statuses = ['Open', 'Closed', 'On Hold']
    priorities = ['High', 'Medium', 'Low']
    sku = SKU.objects.values_list('code', flat=True).distinct()[:100]

    # Build both complaint charts from one DB round trip.
    chart_rows = complaints.order_by().values_list(
        'status',
        'country__name',
    )

    status_counts = {}
    country_counts = {}

    for status_value, country_name in chart_rows:
        status_counts[status_value] = status_counts.get(status_value, 0) + 1
        country_counts[country_name] = country_counts.get(country_name, 0) + 1

    status_labels = list(status_counts.keys())
    status_data = list(status_counts.values())

    country_labels = list(country_counts.keys())
    country_data = list(country_counts.values())

    # Paginate complaints to prevent multi-second DOM rendering and per-row N+1 overhead
    # Each complaint includes detail and workflow markup; keep initial DOM bounded.
    paginator = Paginator(complaints, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    pagination_query = QueryDict('', mutable=True)
    normalized_values = {
        'search': search_query,
        'search_by': search_by,
        'complaint_type': selected_complaint_type,
        'brand': selected_brand,
        'country': selected_country,
        'channel': selected_channel,
        'person': selected_person,
        'status': selected_status,
        'priority': selected_priority,
        'from_date': from_date,
        'to_date': to_date,
    }
    for key, value in normalized_values.items():
        if value:
            pagination_query[key] = value
    for key, value in active_column_filter_pairs:
        pagination_query.appendlist(key, value)
    pagination_querystring = pagination_query.urlencode()
    clear_all_query = pagination_query.copy()
    for param, field_name, relation_path in column_definitions:
        clear_all_query.pop(param, None)
    clear_all_column_filters_querystring = clear_all_query.urlencode()

    for complaint in page_obj.object_list:
        if not activity_granted(request.user, 'complaint.media_view'):
            complaint._prefetched_objects_cache['media_files'] = ComplaintMedia.objects.none()
        complaint.can_edit = can_user_edit_report_step(request.user, complaint)
        complaint.can_delete = is_workflow_admin(request.user)
        complaint.can_factory_review = (
            can_user_review_factory_step(request.user, complaint)
            and can_start_factory_review(complaint)
        )
        complaint.current_approval = get_user_current_approval(request.user, complaint)
        complaint.can_approve = can_user_decide_approval(request.user, complaint.current_approval) and (activity_granted(request.user, 'workflow.approve') or activity_granted(request.user, 'workflow.reject'))
        complaint.can_execute = can_user_execute_action(request.user, complaint)
        complaint.approval_summary = approval_progress(complaint)
        complaint.journey_steps = complaint_journey_steps(complaint)

    team_users = User.objects.filter(is_active=True).exclude(id=request.user.id).select_related('workflow_profile', 'workflow_profile__country').order_by('username')
    team_members_data = []
    for u in team_users:
        p = getattr(u, 'workflow_profile', None)
        role_code = p.role if p else 'default'
        role_label = p.display_role if p and p.role else ('Workflow Admin' if u.is_superuser else 'Team Member')
        flag_url = p.country_flag_url if p else None
        team_members_data.append({
            'id': u.id,
            'username': u.username,
            'role_code': role_code,
            'role_label': role_label,
            'country_flag_url': flag_url,
        })

    return render(request, 'management/complaint_list.html', {
        'complaints': page_obj.object_list,
        'page_obj': page_obj,
        'pagination_querystring': pagination_querystring,
        'clear_all_column_filters_querystring': clear_all_column_filters_querystring,
        'column_filter_config': column_filter_config,
        'active_column_filter_pairs': active_column_filter_pairs,
        'status_labels': status_labels,
        'status_data': status_data,
        'country_labels': country_labels,
        'country_data': country_data,
        'search_query': search_query,
        'search_by': search_by,
        'selected_complaint_type': selected_complaint_type,
        'complaint_type_choices': ComplaintTypes.CHOICES,
        'selected_brand': selected_brand,
        'selected_country': selected_country,
        'selected_channel': selected_channel,
        'selected_person': selected_person,
        'selected_status': selected_status,
        'selected_priority': selected_priority,
        'from_date': from_date,
        'to_date': to_date,
        'brands': brands,
        'countries': countries,
        'channels': channels,
        'persons': persons,
        'statuses': statuses,
        'priorities': priorities,
        'sku': sku,
        'team_members_data': team_members_data,
    })


def logout_success(request):
    return render(request, 'management/logout_success.html')


@login_required
@require_POST
def set_portal_language(request):
    language = (request.POST.get('language') or 'en').strip().lower()
    if language not in {'en', 'ar', 'hi'}:
        language = 'en'

    profile = get_user_profile(request.user)
    if profile.preferred_language != language:
        profile.preferred_language = language
        profile.save(update_fields=['preferred_language'])
    request.session[settings.LANGUAGE_COOKIE_NAME] = language
    request.session['_language'] = language
    translation.activate(language)

    next_url = request.POST.get('next') or reverse('index')
    if not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = reverse('index')
    response = redirect(next_url)
    response.set_cookie(
        settings.LANGUAGE_COOKIE_NAME,
        language,
        max_age=31536000,
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=False,
        samesite='Lax',
    )
    return response


@login_required
def edit_complaint(request, complaint_id):
    complaint = get_object_or_404(
        visible_complaints_for_user(request.user, Complaint.objects.all()),
        complaint_id=complaint_id
    )

    if not can_user_edit_report_step(request.user, complaint):
        messages.error(request, _('This complaint can no longer be edited from the report step.'))
        return redirect('complaint_list')

    if request.method == 'POST':
        original_workflow_status = complaint.workflow_status
        original_status = complaint.status
        original_country_id = complaint.country_id
        tracked_fields = {
            field_name: getattr(complaint, field_name)
            for field_name in REPORT_EDITABLE_FIELDS
        }
        form = ComplaintForm(
            request.POST,
            instance=complaint,
            complaint_type=complaint.complaint_type,
        )
        _configure_complaint_form(form, request.user)
        uploaded_files = request.FILES.getlist('media_files')
        upload_ids = request.POST.getlist('media_upload_ids')
        upload_batch_id = request.POST.get('media_upload_batch')
        media_to_delete = request.POST.getlist('delete_media')
        remaining_media_count = complaint.media_files.exclude(id__in=media_to_delete).count()
        if settings.USE_S3_STORAGE and uploaded_files:
            form.add_error(None, _('Complaint media must be uploaded directly to object storage.'))
        try:
            if not settings.USE_S3_STORAGE:
                _validate_complaint_media_files(uploaded_files, existing_count=remaining_media_count)
        except ValidationError as exc:
            form.add_error(None, exc)
            if upload_ids:
                discard_uploads(request.user, upload_ids)
            return render(request, 'management/edit_complaint.html', {
                'form': form,
                'complaint': complaint,
                'media_files': complaint.media_files.all() if activity_granted(request.user, 'complaint.media_view') else [],
                **_media_upload_template_context(request.user, complaint),
            })
        if form.is_valid():
            try:
                inspected_uploads = None
                if settings.USE_S3_STORAGE:
                    batch = get_owned_batch(request.user, upload_batch_id, complaint=complaint)
                    inspected_uploads = inspect_pending_uploads(
                        request.user, batch, upload_ids,
                        complaint=complaint, existing_count=remaining_media_count,
                    )
                with transaction.atomic():
                    if settings.USE_S3_STORAGE:
                        actor = _locked_upload_actor(request.user)
                        locked_complaint = Complaint.objects.select_for_update().get(pk=complaint.pk)
                        if (
                            not actor.is_active
                            or not visible_complaints_for_user(
                                actor, Complaint.objects.filter(pk=locked_complaint.pk)
                            ).exists()
                            or not can_user_edit_report_step(actor, locked_complaint)
                        ):
                            raise ValidationError(_('This complaint can no longer be edited from the report step.'))
                        if (
                            locked_complaint.workflow_status != original_workflow_status
                            or locked_complaint.status != original_status
                            or locked_complaint.country_id != original_country_id
                            or any(
                                getattr(locked_complaint, field_name) != old_value
                                for field_name, old_value in tracked_fields.items()
                            )
                        ):
                            raise ValidationError(_('This complaint changed. Refresh the page and try again.'))
                        remaining_media_count = locked_complaint.media_files.exclude(
                            id__in=media_to_delete
                        ).count()
                    complaint = form.save()
                    changes = {
                        field_name: (old_value, getattr(complaint, field_name))
                        for field_name, old_value in tracked_fields.items()
                        if field_name in form.changed_data
                    }
                    removed_media = list(ComplaintMedia.objects.filter(
                        id__in=media_to_delete,
                        complaint=complaint,
                    ))
                    removed_media_count = len(removed_media)

                    if settings.USE_S3_STORAGE:
                        batch = get_owned_batch(
                            request.user,
                            upload_batch_id,
                            complaint=complaint,
                            for_update=True,
                        )
                        verified_uploads = verify_pending_uploads(
                            request.user,
                            batch,
                            upload_ids,
                            complaint=complaint,
                            existing_count=remaining_media_count,
                            inspected=inspected_uploads,
                        )
                    else:
                        verified_uploads = []

                    for media in removed_media:
                        _delete_complaint_media_record(media)

                    if settings.USE_S3_STORAGE:
                        attach_verified_uploads(complaint, verified_uploads)
                    else:
                        _save_complaint_media_files(
                            complaint,
                            uploaded_files,
                            existing_count=remaining_media_count,
                        )
                    record_report_edit(
                        complaint,
                        request.user,
                        changes=changes,
                        media_added=len(upload_ids) if settings.USE_S3_STORAGE else len(uploaded_files),
                        media_removed=removed_media_count,
                    )
                    if 'assigned_factory_executive' in changes:
                        _old_exec, _new_exec = changes['assigned_factory_executive']
                        if _new_exec and _new_exec != _old_exec:
                            notify_factory_assignment(complaint, _new_exec)
                    ActivityLog.objects.create(
                        user=request.user,
                        action='updated',
                        object_type='complaint',
                        object_name=complaint_id,
                    )
            except ValidationError as exc:
                if upload_ids:
                    discard_uploads(request.user, upload_ids)
                form.add_error(None, exc)
            except Exception:
                if upload_ids:
                    discard_uploads(request.user, upload_ids)
                logger.exception('Unable to update complaint %s.', complaint_id)
                form.add_error(None, _('The complaint could not be updated. Please try again.'))
            else:
                return redirect('complaint_list')
        elif upload_ids:
            discard_uploads(request.user, upload_ids)
    else:
        form = ComplaintForm(instance=complaint, complaint_type=complaint.complaint_type)
        _configure_complaint_form(form, request.user)

    media_files = complaint.media_files.all()

    return render(request, 'management/edit_complaint.html', {
        'form': form,
        'complaint': complaint,
        'media_files': media_files if activity_granted(request.user, 'complaint.media_view') else [],
        **_media_upload_template_context(request.user, complaint),
    })
@login_required
def factory_review_complaint(request, complaint_id):
    complaint = get_object_or_404(
        visible_complaints_for_user(request.user, Complaint.objects.select_related(
            'channel', 'country', 'person', 'case_sub_category',
            'series', 'material', 'sku', 'brand', 'model', 'sub_model', 'year',
            'created_by', 'assigned_factory_executive'
        )),
        complaint_id=complaint_id
    )

    if not can_user_review_factory_step(request.user, complaint):
        messages.error(request, _('You are not allowed to review this complaint.'))
        return redirect('complaint_list')

    if not can_start_factory_review(complaint):
        messages.error(request, _('This complaint is not ready for factory review.'))
        return redirect('complaint_list')

    if request.method == 'POST':
        form = FactoryReviewForm(request.POST, instance=complaint)
        if form.is_valid():
            try:
                submit_factory_review(
                    complaint,
                    request.user,
                    form.cleaned_data['factory_reason'],
                    form.cleaned_data['factory_action_plan'],
                    form.cleaned_data['factory_priority'],
                )
            except (PermissionError, ValueError) as exc:
                messages.error(request, str(exc))
            else:
                ActivityLog.objects.create(
                    user=request.user,
                    action="submitted factory review",
                    object_type="complaint",
                    object_name=complaint_id
                )
                messages.success(request, _('Factory review submitted for approval.'))
                return redirect('complaint_list')
    else:
        form = FactoryReviewForm(instance=complaint)

    return render(request, 'management/factory_review_complaint.html', {
        'form': form,
        'complaint': complaint,
        'media_files': complaint.media_files.all() if activity_granted(request.user, 'complaint.media_view') else [],
        'approval_summary': approval_progress(complaint),
    })


@login_required
@gzip_page
def approvals_list_view(request):
    if not can_user_view_approvals(request.user):
        raise PermissionDenied('You cannot view the Approvals workspace.')

    profile = get_user_profile(request.user)
    user_role = getattr(profile, 'role', '')
    is_designer = user_role == WorkflowRoles.FREELANCE_3D_DESIGNER
    can_access_designer_stage = _can_user_access_designer_approvals(request.user)
    can_access_color_stage = _can_user_access_color_approvals(request.user)
    workspace_stage = request.GET.get('stage', 'designer' if is_designer else 'plan').strip().lower()
    if is_designer and workspace_stage != 'designer':
        raise PermissionDenied('Designers can access only their own Designer Uploads workspace.')
    if workspace_stage not in {'plan', 'verification', 'designer', 'colors'}:
        workspace_stage = 'plan'
    if workspace_stage == 'colors':
        if not can_access_color_stage:
            raise PermissionDenied('Only MD, ED, CAD, PM, and Admin users can access color approvals.')

        base_count_qs = PatternColorSelection.objects.filter(is_new_color=True)
        total_active_count = base_count_qs.filter(status='pending').count()

        approval_role = getattr(profile, 'approval_role', None) if profile else None
        is_admin_user = bool(request.user.is_superuser or (profile and profile.role == WorkflowRoles.ADMIN))

        my_pending_count = 0
        if approval_role in (ApprovalRoles.MD, ApprovalRoles.ED, ApprovalRoles.CAD):
            my_pending_count = base_count_qs.filter(
                status='pending',
                decisions__department=approval_role,
                decisions__decision='pending'
            ).distinct().count()
        elif is_admin_user or approval_role == ApprovalRoles.PM:
            my_pending_count = total_active_count

        partially_approved_count = base_count_qs.filter(
            status='pending',
            decisions__decision='approved'
        ).distinct().count()
        rejection_count = base_count_qs.filter(status='rejected').count()
        approved_count = base_count_qs.filter(status='approved').count()

        qs = PatternColorSelection.objects.filter(is_new_color=True).select_related(
            'vehicle__sub_model__model__brand', 'submitted_by', 'inner_existing_color', 'outer_existing_color'
        ).prefetch_related('decisions__approver').order_by('-created_at')

        status_filter = request.GET.get('status', 'active')
        if status_filter == 'active':
            qs = qs.filter(status='pending')
        elif status_filter == 'my_pending':
            if approval_role in (ApprovalRoles.MD, ApprovalRoles.ED, ApprovalRoles.CAD):
                qs = qs.filter(status='pending', decisions__department=approval_role, decisions__decision='pending').distinct()
            else:
                qs = qs.filter(status='pending')
        elif status_filter == 'partially_approved':
            qs = qs.filter(status='pending', decisions__decision='approved').distinct()
        elif status_filter in ('rejected', 'rework', 'reconsideration'):
            qs = qs.filter(status='rejected')
        elif status_filter == 'approved':
            qs = qs.filter(status='approved')

        search_query = request.GET.get('search', '').strip()
        if search_query:
            qs = qs.filter(
                Q(vehicle__serial_number__icontains=search_query) |
                Q(vehicle__sub_model__model__brand__name__icontains=search_query) |
                Q(vehicle__sub_model__model__name__icontains=search_query) |
                Q(inner_pantone_code__icontains=search_query) |
                Q(outer_pantone_code__icontains=search_query) |
                Q(inner_color_name__icontains=search_query) |
                Q(outer_color_name__icontains=search_query) |
                Q(submitted_by__username__icontains=search_query)
            )

        color_page = Paginator(qs, 20).get_page(request.GET.get('page'))
        pagination_params = request.GET.copy()
        pagination_params.pop('page', None)

        from management.services.color_approval import serialize_color_selection
        color_items = [serialize_color_selection(sel, request.user) for sel in color_page.object_list]

        return render(request, 'management/approvals_list.html', {
            'workspace_stage': workspace_stage,
            'status_filter': status_filter,
            'search_query': search_query,
            'total_active_count': total_active_count,
            'my_pending_count': my_pending_count,
            'partially_approved_count': partially_approved_count,
            'rejection_count': rejection_count,
            'approved_count': approved_count,
            'color_items': color_items,
            'page_obj': color_page,
            'pagination_params': pagination_params.urlencode(),
            'can_access_designer_stage': can_access_designer_stage,
            'can_access_color_stage': can_access_color_stage,
        })
    if workspace_stage == 'designer':
        if not can_access_designer_stage:
            raise PermissionDenied('Only CAD, PTM, ED, MD, PM, and Admin users can access designer upload approvals.')
        latest_appr_cad = Subquery(
            PatternDesignApproval.objects.filter(design_image=OuterRef('pk')).order_by('-cycle').values('cad_status')[:1]
        )
        latest_appr_ptm = Subquery(
            PatternDesignApproval.objects.filter(design_image=OuterRef('pk')).order_by('-cycle').values('ptm_status')[:1]
        )
        latest_appr_ed = Subquery(
            PatternDesignApproval.objects.filter(design_image=OuterRef('pk')).order_by('-cycle').values('ed_status')[:1]
        )
        latest_appr_md = Subquery(
            PatternDesignApproval.objects.filter(design_image=OuterRef('pk')).order_by('-cycle').values('md_status')[:1]
        )
        latest_appr_cycle = Subquery(
            PatternDesignApproval.objects.filter(design_image=OuterRef('pk')).order_by('-cycle').values('cycle')[:1]
        )
        latest_appr_status = Subquery(
            PatternDesignApproval.objects.filter(design_image=OuterRef('pk')).order_by('-cycle').values('status')[:1]
        )

        base_count_qs = activity_visible_files(request.user, PatternDesignImage.objects.filter(is_deleted=False, approval_requests__isnull=False)).annotate(
            latest_cad_status=latest_appr_cad,
            latest_ptm_status=latest_appr_ptm,
            latest_ed_status=latest_appr_ed,
            latest_md_status=latest_appr_md,
            latest_review_status=latest_appr_status,
        )
        if is_designer:
            base_count_qs = base_count_qs.filter(uploaded_by=request.user)
        total_active_count = base_count_qs.filter(approval_status='pending').distinct().count()

        allowed_design_roles = design_review_roles(request.user)
        is_admin_user = can_admin_review_designs(request.user)
        my_pending_count = 0
        if is_admin_user:
            my_pending_count = base_count_qs.filter(
                Q(latest_cad_status='pending') | Q(latest_ptm_status='pending') | Q(latest_ed_status='pending') | Q(latest_md_status='pending')
            ).exclude(uploaded_by=request.user).distinct().count()
        elif allowed_design_roles:
            my_pending_count = base_count_qs.filter(**{
                f'latest_{allowed_design_roles[0].lower()}_status': 'pending'
            }).distinct().count()

        partially_approved_count = base_count_qs.filter(approval_status='pending', latest_review_status='partially_approved').distinct().count()
        rejection_count = base_count_qs.filter(approval_status='rejected').distinct().count()
        approved_count = base_count_qs.filter(approval_status='approved').distinct().count()

        qs = PatternDesignImage.objects.filter(is_deleted=False, approval_requests__isnull=False).select_related(
            'uploaded_by', 'vehicle__sub_model__model__brand', 'folder'
        ).annotate(
            latest_cad_status=latest_appr_cad,
            latest_ptm_status=latest_appr_ptm,
            latest_ed_status=latest_appr_ed,
            latest_md_status=latest_appr_md,
            latest_cycle=latest_appr_cycle,
            latest_review_status=latest_appr_status,
        ).prefetch_related(
            'approval_requests__cad_reviewer',
            'approval_requests__ptm_reviewer',
            'approval_requests__ed_reviewer',
            'approval_requests__md_reviewer',
            'approval_requests__workflow_transitions__rollback_record',
        ).distinct().order_by('-uploaded_at')
        if is_designer:
            qs = qs.filter(uploaded_by=request.user)

        status_filter = request.GET.get('status', 'all' if is_designer else 'active')
        if status_filter == 'active':
            qs = qs.filter(approval_status='pending')
        elif status_filter == 'my_pending':
            if is_admin_user:
                qs = qs.filter(
                    Q(latest_cad_status='pending') | Q(latest_ptm_status='pending') | Q(latest_ed_status='pending') | Q(latest_md_status='pending')
                ).exclude(uploaded_by=request.user)
            elif allowed_design_roles:
                qs = qs.filter(**{
                    f'latest_{allowed_design_roles[0].lower()}_status': 'pending'
                })
            else:
                qs = qs.none()
        elif status_filter == 'partially_approved':
            qs = qs.filter(approval_status='pending', latest_review_status='partially_approved')
        elif status_filter in ('rejected', 'rework', 'reconsideration'):
            qs = qs.filter(approval_status='rejected')
        elif status_filter == 'approved':
            qs = qs.filter(approval_status='approved')
        elif status_filter == 'all':
            pass

        search_query = request.GET.get('search', '').strip()
        if search_query:
            qs = qs.filter(
                Q(title__icontains=search_query) |
                Q(uploaded_by__username__icontains=search_query) |
                Q(vehicle__sub_model__model__brand__name__icontains=search_query) |
                Q(vehicle__sub_model__model__name__icontains=search_query) |
                Q(vehicle__layout_code__icontains=search_query) |
                Q(folder__name__icontains=search_query)
            )

        designer_page = Paginator(qs, 20).get_page(request.GET.get('page'))
        pagination_params = request.GET.copy()
        pagination_params.pop('page', None)

        review_query = QueryDict(mutable=True)
        for key, value in _design_queue_params(request, prefix='').items():
            if key != 'stage':
                review_query['queue_' + key] = value
        designer_items = []
        for img in designer_page.object_list:
            appr = getattr(img, 'latest_approval', None)
            can_review = _can_user_review_design_image(request.user, img)

            vehicle_desc = None
            if img.vehicle:
                v = img.vehicle
                brand = v.sub_model.model.brand.name if v.sub_model and v.sub_model.model and v.sub_model.model.brand else ''
                model = v.sub_model.model.name if v.sub_model and v.sub_model.model else ''
                sub_model = v.sub_model.name if v.sub_model and v.sub_model.name != '-' else ''
                yr_str = f"({v.year_start}-{v.year_end})" if v.year_start and v.year_end else ''
                vehicle_desc = f"{brand} {model} {sub_model} {yr_str}".strip()

            designer_name = img.uploaded_by.username if img.uploaded_by else "Designer"
            cad_reviewer_name = "CAD Approver"
            if appr and appr.cad_reviewer:
                cad_reviewer_name = appr.cad_reviewer.get_full_name() or appr.cad_reviewer.username
            ptm_reviewer_name = "PTM Approver"
            if appr and getattr(appr, 'ptm_reviewer', None):
                ptm_reviewer_name = appr.ptm_reviewer.get_full_name() or appr.ptm_reviewer.username
            ed_reviewer_name = "ED Approver"
            if appr and appr.ed_reviewer:
                ed_reviewer_name = appr.ed_reviewer.get_full_name() or appr.ed_reviewer.username
            md_reviewer_name = "MD Approver"
            if appr and appr.md_reviewer:
                md_reviewer_name = appr.md_reviewer.get_full_name() or appr.md_reviewer.username

            is_ptm = bool(appr and getattr(appr, 'ptm_status', None) not in ('not_required', None) and getattr(appr, 'ed_status', None) == 'not_required')

            from management.services.design_workflow_transition import preserved_transition_stages
            active_transition = appr.active_transition if appr else None
            legacy_stages = preserved_transition_stages(appr) if (
                active_transition and activity_granted(request.user, 'design.history') and activity_granted(request.user, 'design_approval.history')
            ) else []

            designer_items.append({
                'id': img.id,
                'title': img.title,
                'image': img.image,
                'thumbnail': img.thumbnail,
                'uploaded_by': img.uploaded_by,
                'designer_name': designer_name,
                'uploaded_at': img.uploaded_at,
                'file_size': img.file_size,
                'approval_status': img.approval_status,
                'review_status': getattr(img, 'latest_review_status', ''),
                'rejection_reason': img.rejection_reason,
                'vehicle': vehicle_desc,
                'folder': img.folder,
                'latest_approval': appr,
                'active_transition': active_transition,
                'legacy_stages': legacy_stages,
                'cycle': appr.cycle if appr else 1,
                'is_ptm': is_ptm,
                'current_cad_status': getattr(img, 'latest_cad_status', appr.cad_status if appr else 'pending'),
                'current_ptm_status': getattr(img, 'latest_ptm_status', getattr(appr, 'ptm_status', 'pending') if appr else 'pending'),
                'current_ed_status': getattr(img, 'latest_ed_status', appr.ed_status if appr else 'pending'),
                'current_md_status': getattr(img, 'latest_md_status', appr.md_status if appr else 'pending'),
                'cad_reviewer_name': cad_reviewer_name,
                'ptm_reviewer_name': ptm_reviewer_name,
                'ed_reviewer_name': ed_reviewer_name,
                'md_reviewer_name': md_reviewer_name,
                'cad_comment': appr.cad_comment if appr else '',
                'ptm_comment': getattr(appr, 'ptm_comment', '') if appr else '',
                'ed_comment': appr.ed_comment if appr else '',
                'md_comment': appr.md_comment if appr else '',
                'can_review_by_user': can_review,
            })

        return render(request, 'management/approvals_list.html', {
            'workspace_stage': 'designer',
            'can_access_designer_stage': can_access_designer_stage,
            'can_access_color_stage': can_access_color_stage,
            'designer_items': designer_items,
            'design_review_querystring': review_query.urlencode(),
            'status_filter': status_filter,
            'search_query': search_query,
            'total_active_count': total_active_count,
            'my_pending_count': my_pending_count,
            'partially_approved_count': partially_approved_count,
            'rejection_count': rejection_count,
            'approved_count': approved_count,
            'profile': profile,
            'user_role': user_role,
            'design_review_roles': (ApprovalRoles.CAD, ApprovalRoles.PTM, ApprovalRoles.ED, ApprovalRoles.MD) if is_admin_user else allowed_design_roles,
            'can_admin_review_designs': is_admin_user,
            'page_obj': designer_page,
            'pagination_querystring': pagination_params.urlencode(),
        })
    stage_filters = (
        [ApprovalStages.EXECUTION_VERIFICATION]
        if workspace_stage == 'verification'
        else [ApprovalStages.INITIAL, ApprovalStages.RECONSIDERATION]
    )
    active_statuses = (
        [
            WorkflowStatuses.AWAITING_EXECUTION_VERIFICATION,
            WorkflowStatuses.EXECUTION_PARTIALLY_VERIFIED,
        ]
        if workspace_stage == 'verification'
        else [WorkflowStatuses.AWAITING_APPROVAL, WorkflowStatuses.PARTIALLY_APPROVED]
    )

    # Base queryset scoped to user visibility
    base_qs = visible_complaints_for_user(
        request.user,
        Complaint.objects.select_related(
            'channel', 'country', 'person', 'case_sub_category',
            'series', 'material', 'sku', 'brand', 'model', 'sub_model', 'year',
            'created_by__workflow_profile__country', 'assigned_factory_executive', 'closed_by',
        ).prefetch_related(
            'approvals__approver_user__workflow_profile__country',
            'approvals__trigger_approval__approver_user__workflow_profile__country',
        )
    )

    # Filter parameters
    status_filter = request.GET.get('status', 'active')
    search_query = request.GET.get('search', '').strip()
    search_by = request.GET.get('search_by', 'all').strip()
    selected_priority = request.GET.get('priority', '').strip()
    selected_type = request.GET.get('type', '').strip()
    selected_country = request.GET.get('country', '').strip()

    # KPI counts calculated across all visible complaints
    staged_base_qs = (
        base_qs.filter(approvals__review_stage__in=stage_filters).distinct()
        if workspace_stage == 'verification'
        else base_qs
    )
    active_complaints_all = staged_base_qs.filter(workflow_status__in=active_statuses)
    total_active_count = active_complaints_all.count()

    my_pending_count = 0
    if profile and profile.role == WorkflowRoles.APPROVER:
        my_pending_count = ComplaintApproval.objects.filter(
            approver_user=request.user,
            status=DecisionStatuses.PENDING,
            review_stage__in=stage_filters,
            complaint__workflow_status__in=active_statuses,
        ).count()

    partial_status = (
        WorkflowStatuses.EXECUTION_PARTIALLY_VERIFIED
        if workspace_stage == 'verification'
        else WorkflowStatuses.PARTIALLY_APPROVED
    )
    partially_approved_count = staged_base_qs.filter(workflow_status=partial_status).count()

    reconsideration_count = active_complaints_all.filter(
        approvals__review_stage=ApprovalStages.RECONSIDERATION,
        approvals__status=DecisionStatuses.PENDING,
    ).distinct().count()

    top_priority_count = active_complaints_all.filter(
        Q(factory_priority='top') | Q(priority='High')
    ).distinct().count()

    # Filter applied to list
    complaints = staged_base_qs
    if status_filter == 'active':
        complaints = complaints.filter(workflow_status__in=active_statuses)
    elif status_filter == 'my_pending':
        if profile and profile.role == WorkflowRoles.APPROVER:
            complaints = complaints.filter(
                workflow_status__in=active_statuses,
                approvals__approver_user=request.user,
                approvals__status=DecisionStatuses.PENDING,
                approvals__review_stage__in=stage_filters,
            ).distinct()
        else:
            complaints = complaints.filter(workflow_status__in=active_statuses)
    elif status_filter == 'partially_approved':
        complaints = complaints.filter(workflow_status=partial_status)
    elif status_filter == 'reconsideration':
        complaints = complaints.none() if workspace_stage == 'verification' else complaints.filter(
            approvals__review_stage=ApprovalStages.RECONSIDERATION,
            workflow_status__in=[
                WorkflowStatuses.AWAITING_APPROVAL,
                WorkflowStatuses.PARTIALLY_APPROVED,
                WorkflowStatuses.REWORK_REQUIRED,
            ]
        ).distinct()
    elif status_filter == 'rework':
        complaints = complaints.filter(workflow_status=WorkflowStatuses.REWORK_REQUIRED)
    elif status_filter == 'approved':
        approved_statuses = (
            [WorkflowStatuses.PENDING_FINAL_UPDATE, WorkflowStatuses.CLOSED]
            if workspace_stage == 'verification'
            else [
                WorkflowStatuses.APPROVED,
                WorkflowStatuses.ACTION_IN_PROGRESS,
                WorkflowStatuses.AWAITING_EXECUTION_VERIFICATION,
                WorkflowStatuses.EXECUTION_PARTIALLY_VERIFIED,
                WorkflowStatuses.PENDING_FINAL_UPDATE,
                WorkflowStatuses.CLOSED,
            ]
        )
        complaints = complaints.filter(workflow_status__in=approved_statuses)
    elif status_filter == 'all':
        complaints = complaints.filter(approvals__isnull=False).distinct()

    # Search filter
    if search_query:
        if search_by == 'complaint_id':
            complaints = complaints.filter(complaint_id__icontains=search_query)
        elif search_by == 'complaint_type':
            matching_type_values = [
                value
                for value, label in ComplaintTypes.CHOICES
                if search_query.lower() in value.lower()
                or search_query.lower() in str(label).lower()
                or any(search_query.lower() in p.lower() for p in ComplaintTypes.get_prefixes(value))
            ]
            complaints = complaints.filter(
                Q(complaint_type__icontains=search_query)
                | Q(complaint_type__in=matching_type_values)
            )
        elif search_by == 'priority':
            complaints = complaints.filter(
                Q(factory_priority__icontains=search_query) | Q(priority__icontains=search_query)
            )
        elif search_by == 'country':
            complaints = complaints.filter(country__name__icontains=search_query)
        elif search_by == 'channel':
            complaints = complaints.filter(channel__name__icontains=search_query)
        elif search_by == 'vehicle':
            complaints = complaints.filter(
                Q(brand__name__icontains=search_query) | Q(model__name__icontains=search_query)
            )
        elif search_by == 'factory_reason':
            complaints = complaints.filter(factory_reason__icontains=search_query)
        elif search_by == 'factory_action_plan':
            complaints = complaints.filter(factory_action_plan__icontains=search_query)
        else:
            matching_type_values = [
                value
                for value, label in ComplaintTypes.CHOICES
                if search_query.lower() in value.lower()
                or search_query.lower() in str(label).lower()
                or any(search_query.lower() in p.lower() for p in ComplaintTypes.get_prefixes(value))
            ]
            complaints = complaints.filter(
                Q(complaint_id__icontains=search_query)
                | Q(complaint_type__in=matching_type_values)
                | Q(brand__name__icontains=search_query)
                | Q(model__name__icontains=search_query)
                | Q(sku__code__icontains=search_query)
                | Q(country__name__icontains=search_query)
                | Q(channel__name__icontains=search_query)
                | Q(factory_reason__icontains=search_query)
                | Q(factory_action_plan__icontains=search_query)
                | Q(batch_no__icontains=search_query)
                | Q(serial_no__icontains=search_query)
                | Q(shipment_order_no__icontains=search_query)
            )

    # Priority filter
    if selected_priority:
        complaints = complaints.filter(
            Q(factory_priority=selected_priority.lower()) | Q(priority__iexact=selected_priority)
        )

    # Type filter
    if selected_type:
        complaints = complaints.filter(complaint_type=selected_type.lower())

    # Country filter
    if selected_country:
        complaints = complaints.filter(country__id=selected_country)

    complaints = complaints.annotate(
        media_total=Count('media_files', distinct=True),
    ).order_by('-date', '-complaint_id')
    approval_page = Paginator(complaints, 20).get_page(request.GET.get('page'))
    pagination_params = request.GET.copy()
    pagination_params.pop('page', None)

    # Build enriched approval item list
    approval_items = []
    for complaint in approval_page.object_list:
        prog = approval_progress(complaint, stage_filters)
        my_appr = get_user_current_approval(request.user, complaint, stage_filters)
        can_decide = can_user_decide_approval(request.user, my_appr) if my_appr else False

        progress_pct = int((prog['decided'] / prog['total'] * 100)) if prog['total'] > 0 else 0

        assigned_exec_name = "Unassigned"
        if complaint.assigned_factory_executive:
            assigned_exec_name = complaint.assigned_factory_executive.get_full_name() or complaint.assigned_factory_executive.username

        reporter_name = "-"
        if complaint.created_by:
            reporter_name = complaint.created_by.username
        elif complaint.person:
            reporter_name = complaint.person.name

        country_flag_url = None
        if complaint.created_by:
            cb_prof = get_user_profile(complaint.created_by)
            country_flag_url = getattr(cb_prof, 'country_flag_url', None)

        enhanced_approvals = []
        for app in prog['approvals']:
            app_prof = get_user_profile(app.approver_user) if app.approver_user else None
            app_name = "Unassigned"
            if app.approver_user:
                app_name = app.approver_user.get_full_name() or app.approver_user.username
            enhanced_approvals.append({
                'id': app.id,
                'role': app.approver_role,
                'user': app.approver_user,
                'user_name': app_name,
                'user_profile': app_prof,
                'status': app.status,
                'status_display': app.get_status_display(),
                'comment': app.comment,
                'decided_at': app.decided_at,
                'review_stage': app.review_stage,
                'is_my_approval': (app.approver_user_id == request.user.id),
                'can_decide': can_user_decide_approval(request.user, app),
            })

        approval_items.append({
            'complaint': complaint,
            'assigned_exec_name': assigned_exec_name,
            'reporter_name': reporter_name,
            'country_flag_url': country_flag_url,
            'progress': prog,
            'progress_percent': progress_pct,
            'approvals': enhanced_approvals,
            'my_approval': my_appr,
            'can_decide': can_decide,
            'media_count': complaint.media_total,
        })

    countries = MasterSetting.objects.filter(category='Country').order_by('name')

    # Recent decisions history
    recent_decisions = ComplaintApproval.objects.filter(
        status__in=[DecisionStatuses.APPROVED, DecisionStatuses.REJECTED],
        review_stage__in=stage_filters,
    ).select_related(
        'complaint',
        'complaint__country',
        'approver_user',
    ).order_by('-decided_at')[:15]

    return render(request, 'management/approvals_list.html', {
        'approval_items': approval_items,
        'status_filter': status_filter,
        'search_query': search_query,
        'search_by': search_by,
        'selected_priority': selected_priority,
        'selected_type': selected_type,
        'selected_country': selected_country,
        'total_active_count': total_active_count,
        'my_pending_count': my_pending_count,
        'partially_approved_count': partially_approved_count,
        'reconsideration_count': reconsideration_count,
        'top_priority_count': top_priority_count,
        'recent_decisions': recent_decisions,
        'countries': countries,
        'profile': profile,
        'user_role': user_role,
        'workspace_stage': workspace_stage,

        'can_access_designer_stage': can_access_designer_stage,
        'can_access_color_stage': can_access_color_stage,
        'page_obj': approval_page,
        'pagination_querystring': pagination_params.urlencode(),
    })


@login_required
def approval_inbox(request):
    """Backwards-compatible wrapper that renders the full approvals workspace."""
    if not can_user_view_approvals(request.user):
        raise PermissionDenied('Only authorized workflow roles can access the approvals workspace.')
    return approvals_list_view(request)


@login_required
@require_POST
def quick_approval_decision_api(request, approval_id):
    approval = get_object_or_404(
        ComplaintApproval.objects.select_related('complaint', 'approver_user'),
        pk=approval_id,
        approver_user=request.user,
    )
    if not can_user_decide_approval(request.user, approval):
        return JsonResponse({'success': False, 'error': 'You cannot submit a decision for this approval record.'}, status=403)

    decision = request.POST.get('decision', '').strip()
    comment = request.POST.get('comment', '').strip()

    if not decision:
        return JsonResponse({'success': False, 'error': 'Decision is required.'}, status=400)

    if decision == DecisionStatuses.REJECTED and not comment:
        return JsonResponse({'success': False, 'error': 'A comment is required when rejecting or requesting rework.'}, status=400)

    try:
        approval_record, outcome = record_approval_decision(
            approval.pk,
            request.user,
            decision,
            comment,
        )
    except Exception as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=400)

    ActivityLog.objects.create(
        user=request.user,
        action=f"{decision} approval",
        object_type='complaint',
        object_name=approval.complaint.complaint_id,
    )
    Notification.objects.filter(
        recipient=request.user,
        complaint=approval.complaint,
        notification_type__in=['approval', 'approval_reconsideration', 'execution_verification'],
    ).update(is_read=True)

    return JsonResponse({
        'success': True,
        'outcome': outcome,
        'complaint_id': approval.complaint.complaint_id,
        'message': 'Decision successfully recorded.',
    })


@login_required
def approval_review(request, approval_id):
    profile = getattr(request.user, 'workflow_profile', None)
    if profile and profile.role == WorkflowRoles.FREELANCE_3D_DESIGNER:
        raise PermissionDenied('Designers cannot access complaint approvals.')
    approval = get_object_or_404(
        ComplaintApproval.objects.select_related(
            'complaint',
            'complaint__country',
            'complaint__person',
            'complaint__brand',
            'complaint__model',
            'complaint__assigned_factory_executive',
            'approver_user',
            'trigger_approval',
            'trigger_approval__approver_user',
        ).prefetch_related(
            'complaint__media_files',
            'complaint__timeline_events__user',
        ),
        pk=approval_id,
        approver_user=request.user,
    )
    complaint = approval.complaint

    initial = {}
    if approval.status != DecisionStatuses.PENDING:
        initial = {'decision': approval.status, 'comment': approval.comment}

    if request.method == 'POST':
        form = ApprovalDecisionForm(request.POST, approval_stage=approval.review_stage)
        if form.is_valid():
            try:
                approval_record, outcome = record_approval_decision(
                    approval.pk,
                    request.user,
                    form.cleaned_data['decision'],
                    form.cleaned_data['comment'],
                )
            except PermissionError as exc:
                raise PermissionDenied(str(exc)) from exc
            except ValueError as exc:
                form.add_error(None, str(exc))
            else:
                ActivityLog.objects.create(
                    user=request.user,
                    action=f"{form.cleaned_data['decision']} approval",
                    object_type='complaint',
                    object_name=complaint.complaint_id,
                )
                if outcome == 'approved':
                    messages.success(request, _('All required members approved. The executive has received the green light.'))
                elif outcome == 'execution_verified':
                    messages.success(request, _('Execution was verified unanimously. Final CAD and container updates are now unlocked.'))
                elif outcome == 'execution_rejected':
                    messages.warning(request, _('Execution correction was requested and the case returned to the Factory Executive.'))
                elif outcome == 'rejected':
                    messages.warning(request, _('All reconsideration reviews are complete. The complaint was returned for rework.'))
                elif outcome == 'reconsideration':
                    messages.warning(request, _('Your rejection was saved. Every other required approver was asked to reconsider the complaint.'))
                else:
                    messages.success(request, _('Your review was saved. The remaining member reviews are still pending.'))
                Notification.objects.filter(
                    recipient=request.user,
                    complaint=complaint,
                    notification_type__in=['approval', 'approval_reconsideration', 'execution_verification'],
                ).update(is_read=True)
                return redirect('approval_inbox')
    else:
        form = ApprovalDecisionForm(initial=initial, approval_stage=approval.review_stage)

    return render(request, 'management/approval_review.html', {
        'approval': approval,
        'complaint': complaint,
        'form': form,
        'can_decide': can_user_decide_approval(request.user, approval),
        'approval_summary': approval_progress(complaint, [approval.review_stage]),
        'media_files': complaint.media_files.all() if activity_granted(request.user, 'complaint.media_view') else [],
    })


@login_required
def execute_complaint(request, complaint_id):
    complaint = get_object_or_404(
        visible_complaints_for_user(request.user, Complaint.objects.select_related(
            'country', 'person', 'brand', 'model', 'assigned_factory_executive', 'created_by',
        ).prefetch_related('media_files', 'approvals__approver_user', 'timeline_events__user')),
        complaint_id=complaint_id,
    )
    if not can_user_execute_action(request.user, complaint):
        raise PermissionDenied('Only the assigned factory executive can execute this approved action plan.')

    form = FinalComplaintUpdateForm(complaint=complaint, initial={
        'cad_date': complaint.cad_date,
        'production_updates_container': complaint.production_updates_container,
    })
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'start':
            try:
                start_action_execution(complaint, request.user)
            except (PermissionError, ValueError) as exc:
                messages.error(request, str(exc))
            else:
                ActivityLog.objects.create(
                    user=request.user,
                    action='started approved action plan',
                    object_type='complaint',
                    object_name=complaint.complaint_id,
                )
                messages.success(request, _('Action plan started. Submit the execution for verification when implementation is complete.'))
            return redirect('execute_complaint', complaint_id=complaint.complaint_id)

        if action == 'submit_verification':
            try:
                submit_execution_for_verification(complaint, request.user)
            except (PermissionError, ValueError) as exc:
                messages.error(request, str(exc))
            else:
                ActivityLog.objects.create(
                    user=request.user,
                    action='submitted execution for verification',
                    object_type='complaint',
                    object_name=complaint.complaint_id,
                )
                messages.success(request, _('Execution submitted to the original approvers for verification.'))
            return redirect('execute_complaint', complaint_id=complaint.complaint_id)

        form = FinalComplaintUpdateForm(request.POST, complaint=complaint)
        if form.is_valid():
            try:
                close_complaint_after_execution(
                    complaint,
                    request.user,
                    form.cleaned_data['cad_date'],
                    form.cleaned_data.get('production_updates_container', ''),
                )
            except PermissionError as exc:
                raise PermissionDenied(str(exc)) from exc
            except ValueError as exc:
                form.add_error(None, str(exc))
            else:
                ActivityLog.objects.create(
                    user=request.user,
                    action='closed after final update',
                    object_type='complaint',
                    object_name=complaint.complaint_id,
                )
                messages.success(request, _('Final updates saved. The complaint is now closed.'))
                Notification.objects.filter(
                    recipient=request.user,
                    complaint=complaint,
                    notification_type='fully_approved',
                ).update(is_read=True)
                return redirect('complaint_list')

    return render(request, 'management/execute_complaint.html', {
        'complaint': complaint,
        'form': form,
        'approval_summary': approval_progress(complaint),
    })


@login_required
def notification_list(request):
    notifications = Notification.objects.filter(
        recipient=request.user,
    ).select_related('complaint')
    page = Paginator(notifications, 50).get_page(request.GET.get('page'))
    return render(request, 'management/notifications.html', {
        'notifications': page.object_list,
        'page_obj': page,
    })


@login_required
def open_notification(request, notification_id):
    notification = get_object_or_404(
        Notification.objects.select_related('complaint'),
        pk=notification_id,
        recipient=request.user,
    )
    if not notification.is_read:
        notification.is_read = True
        notification.save(update_fields=['is_read'])

    complaint = notification.complaint
    if not complaint:
        if notification.notification_type == 'access_change':
            return redirect('profile_settings')
        if notification.notification_type == 'color_approval':
            if notification.color_selection_id:
                sel = notification.color_selection
                return redirect(f"{reverse('car_details')}?vehicle_id={sel.vehicle_id}#measurements")
            return redirect(f"{reverse('approvals_list')}?stage=colors")
        if notification.notification_type == 'design_approval':
            if (
                notification.design_image_id
                and activity_granted(request.user, 'design_approval.view')
                and _can_user_access_designer_approvals(request.user)
                and _visible_design_images_qs(request.user, PatternDesignImage.objects.filter(pk=notification.design_image_id)).exists()
            ):
                prof = getattr(request.user, 'workflow_profile', None)
                if not (prof and prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER and not PatternDesignImage.objects.filter(pk=notification.design_image_id, uploaded_by=request.user).exists()):
                    return redirect('design_approval_detail', image_id=notification.design_image_id)
            if (
                can_user_view_approvals(request.user)
                and activity_granted(request.user, 'approvals.workspace')
                and activity_granted(request.user, 'design_approval.view')
                and _can_user_access_designer_approvals(request.user)
            ):
                return redirect('design_approvals_list')
            from management.services.design_status import can_view_status
            if can_view_status(request.user):
                return redirect(f"{reverse('car_details')}?subwindow=3d-status")
            return redirect('notification_list')
        if notification.notification_type == 'pattern_chat':
            if notification.design_image_id:
                return redirect(f"{reverse('design_approval_detail', args=[notification.design_image_id])}?comparison=1")
            vehicle_id = None
            try:
                from management.services.pattern_chat import decode_pattern_chat_msg_id
                msg_id = decode_pattern_chat_msg_id(notification.message)
                if msg_id:
                    vehicle_id = PatternChatMessage.objects.filter(pk=msg_id).values_list('pattern_id', flat=True).first()
            except Exception:
                pass
            if not vehicle_id and notification.title:
                parts = notification.title.split('|')
                if parts:
                    prefix = parts[0].strip()
                    yr = YearRange.objects.filter(serial_number=prefix).values_list('pk', flat=True).first()
                    if not yr and prefix.startswith('S') and prefix[1:].isdigit():
                        yr = YearRange.objects.filter(pk=int(prefix[1:])).values_list('pk', flat=True).first()
                    if yr:
                        vehicle_id = yr
            if vehicle_id:
                return redirect(f"{reverse('car_details')}?vehicle_id={vehicle_id}")
            return redirect('car_details')
        if notification.notification_type == 'chat':
            return redirect('chat_view')
        return redirect('notification_list')
    if notification.notification_type in ['approval', 'approval_reconsideration', 'execution_verification']:
        approval = get_user_current_approval(request.user, complaint)
        if approval:
            return redirect('approval_review', approval_id=approval.pk)
    if notification.notification_type in ['assignment', 'rework']:
        if can_user_review_factory_step(request.user, complaint) and can_start_factory_review(complaint):
            return redirect('factory_review_complaint', complaint_id=complaint.complaint_id)
    if notification.notification_type in [
        'fully_approved',
        'execution_verification_rejected',
        'execution_verified',
    ] and can_user_execute_action(request.user, complaint):
        return redirect('execute_complaint', complaint_id=complaint.complaint_id)
    return redirect(f"{reverse('complaint_list')}?search={complaint.complaint_id}&search_by=complaint_id")


@login_required
@require_POST
def mark_all_notifications_read(request):
    updated_count = Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
    is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or 'application/json' in request.headers.get('accept', '')
    if is_ajax:
        return JsonResponse({
            'status': 'success',
            'message': 'All notifications marked as read.',
            'count': updated_count
        })
    messages.success(request, _('All notifications marked as read.'))
    return redirect('notification_list')

@login_required
@require_POST
def delete_complaint(request, complaint_id):
    if not is_workflow_admin(request.user):
        raise PermissionDenied('Only workflow administrators can delete complaints.')
    complaint = get_object_or_404(
        visible_complaints_for_user(request.user, Complaint.objects.all()),
        pk=complaint_id,
    )
    for media in complaint.media_files.all():
        _delete_complaint_media_record(media)
    complaint.delete()
    messages.success(request, _('Complaint deleted successfully.'))
    ActivityLog.objects.create(
        user=request.user,
        action="deleted",
        object_type="complaint",
        object_name=complaint_id,
    )
    return redirect('complaint_list')


def _csv_safe(value):
    text = '' if value is None else str(value)
    if text.startswith(('=', '+', '-', '@', '\t', '\r')):
        return f"'{text}"
    return text


@login_required
def export_complaints(request):
    prof = getattr(request.user, 'workflow_profile', None)
    if prof and prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER:
        return redirect('car_details')
    complaints = visible_complaints_for_user(request.user, Complaint.objects.select_related(
        'channel', 'country', 'person', 'case_sub_category',
        'series', 'material', 'sku', 'brand', 'model', 'sub_model', 'year'
    ).all())

    # Apply filters like in your complaint list view
    if 'status' in request.GET:
        complaints = complaints.filter(status=request.GET['status'])
    if 'case_type' in request.GET:
        complaints = complaints.filter(case_sub_category__name=request.GET['case_type'])
    if 'from_date' in request.GET:
        from_date = request.GET['from_date']
        parsed_from_date = parse_date(from_date) if from_date else None
        if parsed_from_date:
            complaints = complaints.filter(date__gte=parsed_from_date)
    if 'to_date' in request.GET:
        to_date = request.GET['to_date']
        parsed_to_date = parse_date(to_date) if to_date else None
        if parsed_to_date:
            complaints = complaints.filter(date__lte=parsed_to_date)

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="complaints.csv"'

    writer = csv.writer(response)
    writer.writerow(['ID', 'Vehicle', 'Status', 'Case Type', 'Created On', 'Brand', 'Model', 'Sub Model', 'Year Start', 'Year End', 'Number of Seats', 'Number of Doors', 'Layout Code', 'Description', 'Status', 'Date', 'Channel', 'Country', 'Person', 'Case Sub Category', 'Series', 'Material', 'SKU', 'CAD Date', 'Updated Order No'])

    for complaint in complaints:
        writer.writerow([_csv_safe(value) for value in [
            complaint.complaint_id,
            str(complaint.model) if complaint.model else '',
            complaint.status,
            complaint.case_sub_category.name if complaint.case_sub_category else '',
            complaint.date.strftime('%Y-%m-%d') if complaint.date else '',
            complaint.brand.name if complaint.brand else '',
            complaint.model.name if complaint.model else '',
            complaint.sub_model.name if complaint.sub_model else '',
            complaint.year.year_start if complaint.year else '',
            complaint.year.year_end if complaint.year else '',
            complaint.year.number_of_seats if complaint.year else '',
            complaint.year.number_of_doors if complaint.year else '',
            complaint.year.layout_code if complaint.year else '',
            complaint.complaint_description,
            complaint.status,
            complaint.date.strftime('%Y-%m-%d') if complaint.date else '',
            complaint.channel.name if complaint.channel else '',
            complaint.country.name if complaint.country else '',
            (
                complaint.created_by.username
                if complaint.created_by
                else complaint.person.name if complaint.person else ''
            ),
            complaint.case_sub_category.name if complaint.case_sub_category else '',
            complaint.series.name if complaint.series else '',
            complaint.material.name if complaint.material else '',
            complaint.sku.code if complaint.sku else '',
            complaint.cad_date.strftime('%Y-%m-%d') if complaint.cad_date else '',
            complaint.updated_order_no if complaint.updated_order_no else ''
        ]])
    return response


CAR_CSV_HEADER_MAP = {
    # Brand
    'brand': 'brand',
    'brand name': 'brand',
    'brandname': 'brand',
    'make': 'brand',
    # Model
    'model': 'model',
    'model name': 'model',
    'modelname': 'model',
    # Sub Model
    'sub model': 'sub_model',
    'sub_model': 'sub_model',
    'submodel': 'sub_model',
    'sub model name': 'sub_model',
    'submodel name': 'sub_model',
    'variant': 'sub_model',
    'trim': 'sub_model',
    # Year Start
    'year start': 'year_start',
    'year_start': 'year_start',
    'start year': 'year_start',
    'start_year': 'year_start',
    'year from': 'year_start',
    'from year': 'year_start',
    'from': 'year_start',
    # Year End
    'year end': 'year_end',
    'year_end': 'year_end',
    'end year': 'year_end',
    'end_year': 'year_end',
    'year to': 'year_end',
    'to year': 'year_end',
    'to': 'year_end',
    # Seats
    'seats': 'number_of_seats',
    'seat': 'number_of_seats',
    'number of seats': 'number_of_seats',
    'number_of_seats': 'number_of_seats',
    'no of seats': 'number_of_seats',
    'no. of seats': 'number_of_seats',
    'seat count': 'number_of_seats',
    # Doors
    'doors': 'number_of_doors',
    'door': 'number_of_doors',
    'number of doors': 'number_of_doors',
    'number_of_doors': 'number_of_doors',
    'no of doors': 'number_of_doors',
    'no. of doors': 'number_of_doors',
    'door count': 'number_of_doors',
    # X / X Code
    'x': 'x_code',
    'x code': 'x_code',
    'x_code': 'x_code',
    'xcode': 'x_code',
    'x codes': 'x_code',
    'x-code': 'x_code',
    'x-codes': 'x_code',
    'x no': 'x_code',
    'x number': 'x_code',
    # BR
    'br': 'br',
    # Fitting Confirm / Fitting Confirmation
    'fitting confirm': 'fitting_confirmation',
    'fitting confirmation': 'fitting_confirmation',
    'fitting_confirmation': 'fitting_confirmation',
    'fitting_confirm': 'fitting_confirmation',
    'fitting status': 'fitting_confirmation',
    'fitting': 'fitting_confirmation',
    # Layout Code
    'layout code': 'layout_code',
    'layout_code': 'layout_code',
    'layout': 'layout_code',
    'layoutcode': 'layout_code',
    # Serial Number / #
    '#': 'serial_number',
    'sl no': 'serial_number',
    'sl. no': 'serial_number',
    'sl no.': 'serial_number',
    'serial': 'serial_number',
    'serial no': 'serial_number',
    'serial no.': 'serial_number',
    'serial number': 'serial_number',
    's no': 'serial_number',
    's.no': 'serial_number',
    # Drive
    'drive': 'drive',
    'drive type': 'drive',
    'drive_type': 'drive',
    'driving': 'drive',
    'driving orientation': 'drive',
}


@login_required
def upload_car_csv(request):
    if not _can_manage_catalog(request.user):
        raise PermissionDenied('Only staff users can upload vehicle data.')
    if request.method == "POST":
        form = UploadCSVForm(request.POST, request.FILES)
        if form.is_valid():
            uploaded_file = form.cleaned_data['csv_file']
            try:
                uploaded_file.seek(0)
                content_bytes = uploaded_file.read()
                decoded_text = None
                for encoding in ('utf-8-sig', 'utf-8', 'latin-1', 'cp1252'):
                    try:
                        decoded_text = content_bytes.decode(encoding)
                        break
                    except UnicodeDecodeError:
                        continue
                if decoded_text is None:
                    raise ValidationError(_('CSV must use UTF-8 or compatible text encoding.'))

                lines = [l for l in decoded_text.splitlines() if l.strip()]
                if not lines:
                    raise ValidationError(_('The uploaded CSV file is empty.'))

                reader = csv.reader(lines)
                try:
                    raw_headers = next(reader)
                except StopIteration:
                    raise ValidationError(_('The uploaded CSV file is empty.'))

                # Match headers case-insensitively and ignore extra spaces
                col_to_field = {}
                for idx, h in enumerate(raw_headers):
                    norm = re.sub(r'[\s_\-]+', ' ', (h or '').strip().lower())
                    target_field = CAR_CSV_HEADER_MAP.get(norm)
                    if target_field:
                        col_to_field[idx] = target_field

                total_rows = 0
                new_entries = []
                duplicates = []
                invalid_rows = []

                seen_batch_keys = set()
                seen_layout_codes = set(YearRange.objects.values_list('layout_code', flat=True))

                with transaction.atomic():
                    for row_idx, row in enumerate(reader, start=2):
                        if not row or not any(cell.strip() for cell in row):
                            continue

                        total_rows += 1
                        if total_rows > MAX_CSV_IMPORT_ROWS:
                            raise ValidationError(
                                _('CSV files may contain at most %(count)s data rows.') % {'count': MAX_CSV_IMPORT_ROWS}
                            )

                        row_data = {}
                        for col_idx, field_name in col_to_field.items():
                            if col_idx < len(row):
                                val = (row[col_idx] or '').strip()
                                if val.lower() in ('null', 'undefined'):
                                    val = ''
                                row_data[field_name] = val
                            else:
                                row_data[field_name] = ''

                        brand_name = row_data.get('brand', '')
                        model_name = row_data.get('model', '')
                        sub_model_name = row_data.get('sub_model', '')
                        if sub_model_name.lower() in ('undefined', 'null', 'none', 'n/a', '-'):
                            sub_model_name = ''
                        layout_code = row_data.get('layout_code', '')
                        x_code = row_data.get('x_code', '')
                        if x_code.lower() in ('undefined', 'null', 'none'):
                            x_code = ''
                        fitting_confirmation = row_data.get('fitting_confirmation', '')
                        br = row_data.get('br', '').strip().upper()
                        if fitting_confirmation.lower() in ('undefined', 'null', 'none'):
                            fitting_confirmation = ''
                        try:
                            drive_val = _normalize_drive_value(row_data.get('drive', ''))
                        except ValueError:
                            invalid_rows.append(f"Row {row_idx}: Drive must be LHD, RHD, or blank.")
                            continue

                        # Mandatory validation (Brand & Model)
                        if not brand_name:
                            invalid_rows.append(f"Row {row_idx}: Brand is required.")
                            continue
                        if not model_name:
                            invalid_rows.append(f"Row {row_idx}: Model is required.")
                            continue
                        if len(brand_name) > 100:
                            invalid_rows.append(f"Row {row_idx}: Brand must be 100 characters or fewer.")
                            continue
                        if len(model_name) > 100:
                            invalid_rows.append(f"Row {row_idx}: Model must be 100 characters or fewer.")
                            continue
                        if len(sub_model_name) > 100:
                            invalid_rows.append(f"Row {row_idx}: Sub-Model must be 100 characters or fewer.")
                            continue
                        if len(layout_code) > 100:
                            invalid_rows.append(f"Row {row_idx}: Layout Code must be 100 characters or fewer.")
                            continue
                        if len(x_code) > 100:
                            invalid_rows.append(f"Row {row_idx}: X-Code must be 100 characters or fewer.")
                            continue
                        if len(br) > 20:
                            invalid_rows.append(f"Row {row_idx}: BR must be 20 characters or fewer.")
                            continue
                        if len(fitting_confirmation) > 100:
                            invalid_rows.append(f"Row {row_idx}: Fitting Confirmation must be 100 characters or fewer.")
                            continue

                        # Convert years, seats and doors to numbers only when valid
                        year_start_raw = row_data.get('year_start', '')
                        year_start = None
                        if year_start_raw:
                            try:
                                year_start = int(year_start_raw)
                                if not (1900 <= year_start <= 2100):
                                    invalid_rows.append(f"Row {row_idx}: Year Start must be between 1900 and 2100.")
                                    continue
                            except (ValueError, TypeError):
                                invalid_rows.append(f"Row {row_idx}: Year Start must be a valid whole number.")
                                continue

                        year_end_raw = row_data.get('year_end', '')
                        year_end = None
                        if year_end_raw:
                            try:
                                year_end = int(year_end_raw)
                                if not (1900 <= year_end <= 2100):
                                    invalid_rows.append(f"Row {row_idx}: Year End must be between 1900 and 2100.")
                                    continue
                            except (ValueError, TypeError):
                                invalid_rows.append(f"Row {row_idx}: Year End must be a valid whole number.")
                                continue

                        if year_start is not None and year_end is not None and year_start > year_end:
                            invalid_rows.append(f"Row {row_idx}: Year End must be greater than or equal to Year Start.")
                            continue

                        seats_raw = row_data.get('number_of_seats', '')
                        seats = None
                        if seats_raw:
                            try:
                                seats = int(seats_raw)
                                if not (1 <= seats <= 100):
                                    invalid_rows.append(f"Row {row_idx}: Seats must be between 1 and 100.")
                                    continue
                            except (ValueError, TypeError):
                                invalid_rows.append(f"Row {row_idx}: Seats must be a valid whole number.")
                                continue

                        doors_raw = row_data.get('number_of_doors', '')
                        doors = None
                        if doors_raw:
                            try:
                                doors = int(doors_raw)
                                if not (1 <= doors <= 20):
                                    invalid_rows.append(f"Row {row_idx}: Doors must be between 1 and 20.")
                                    continue
                            except (ValueError, TypeError):
                                invalid_rows.append(f"Row {row_idx}: Doors must be a valid whole number.")
                                continue

                        # Prevent duplicate records if the same CSV is uploaded again
                        batch_key = (
                            brand_name.strip().casefold(),
                            model_name.strip().casefold(),
                            sub_model_name.strip().casefold(),
                            year_start,
                            year_end,
                            x_code.strip().casefold(),
                        )
                        if batch_key in seen_batch_keys:
                            duplicates.append(f"Row {row_idx}: Duplicate entry in file ({brand_name} {model_name} {sub_model_name})")
                            continue

                        if layout_code and layout_code in seen_layout_codes:
                            duplicates.append(f"Row {row_idx}: Layout code '{layout_code}' already exists")
                            continue

                        # Check if matches existing record in DB
                        existing_brand = Brand.objects.filter(name__iexact=brand_name).first()
                        existing_model = Model.objects.filter(brand=existing_brand, name__iexact=model_name).first() if existing_brand else None
                        existing_sub = SubModel.objects.filter(model=existing_model, name__iexact=sub_model_name).first() if existing_model else None

                        if existing_sub:
                            yr_qs = YearRange.objects.filter(
                                sub_model=existing_sub,
                                year_start=year_start,
                                year_end=year_end,
                            )
                            if x_code:
                                yr_exists = yr_qs.filter(Q(x_code__iexact=x_code) | Q(x_code='')).exists()
                            else:
                                yr_exists = yr_qs.exists()

                            if yr_exists:
                                yr_desc = f"{brand_name} {model_name} {sub_model_name}".strip()
                                if year_start or year_end:
                                    yr_desc += f" ({year_start or ''}-{year_end or ''})"
                                duplicates.append(f"Row {row_idx}: Vehicle record already exists ({yr_desc})")
                                seen_batch_keys.add(batch_key)
                                continue

                        # Resolve / create Brand, Model, SubModel (case-insensitive reuse)
                        brand = existing_brand or Brand.objects.create(name=brand_name)
                        model = existing_model or Model.objects.create(brand=brand, name=model_name)
                        sub_model = existing_sub or SubModel.objects.create(model=model, name=sub_model_name)

                        # Assign unique layout_code
                        if not layout_code:
                            base = x_code.strip()
                            if base and base not in seen_layout_codes and not YearRange.objects.filter(layout_code=base).exists():
                                layout_code = base
                            else:
                                layout_code = f"YR-{uuid.uuid4().hex[:8].upper()}"
                                while layout_code in seen_layout_codes or YearRange.objects.filter(layout_code=layout_code).exists():
                                    layout_code = f"YR-{uuid.uuid4().hex[:8].upper()}"

                        seen_layout_codes.add(layout_code)
                        seen_batch_keys.add(batch_key)

                        serial_number_raw = row_data.get('serial_number', '').strip()
                        serial_number = format_pattern_serial(serial_number_raw) if serial_number_raw else ''

                        new_entries.append(YearRange(
                            sub_model=sub_model,
                            serial_number=serial_number,
                            year_start=year_start,
                            year_end=year_end,
                            number_of_seats=seats,
                            number_of_doors=doors,
                            layout_code=layout_code,
                            x_code=x_code,
                            br=br,
                            fitting_confirmation=fitting_confirmation,
                            drive=drive_val,
                        ))

                    if new_entries:
                        YearRange.objects.bulk_create(new_entries)
                        ActivityLog.objects.create(
                            user=request.user,
                            action='uploaded',
                            object_type='Car CSV',
                            object_name=f'Uploaded {len(new_entries)} new car records via CSV file',
                        )

            except ValidationError as exc:
                err_msg = str(exc.message if hasattr(exc, 'message') else exc)
                messages.error(request, err_msg)
                return redirect('car_details')
            except IntegrityError:
                logger.exception('Vehicle CSV import conflict for user %s', request.user.pk)
                messages.error(request, _('The import conflicted with another database update. Please retry.'))
                return redirect('car_details')

            imported_count = len(new_entries)
            duplicates_count = len(duplicates)
            invalid_count = len(invalid_rows)

            summary_parts = [
                _("CSV Import Results:"),
                f"• Total CSV rows: {total_rows}",
                f"• Successfully imported: {imported_count}",
                f"• Duplicates skipped: {duplicates_count}",
                f"• Invalid rows skipped: {invalid_count}",
            ]
            summary_text = "\n".join(summary_parts)

            if imported_count > 0 and invalid_count == 0:
                messages.success(request, summary_text)
            elif imported_count > 0 and invalid_count > 0:
                messages.warning(request, summary_text)
            elif total_rows > 0 and duplicates_count == total_rows:
                messages.info(request, summary_text)
            else:
                messages.error(request, summary_text)

            if invalid_rows:
                error_header = _("Error reason for each failed row:\n")
                error_list = "\n".join([f"• {err}" for err in invalid_rows[:30]])
                if len(invalid_rows) > 30:
                    error_list += f"\n• ... and {len(invalid_rows) - 30} more failed rows."
                messages.error(request, error_header + error_list)

            return redirect('car_details')
    else:
        form = UploadCSVForm()

    return render(request, "management/upload_csv.html", {"form": form})


@login_required
def add_sku(request):
    from .services import sku_editor

    prof = getattr(request.user, 'workflow_profile', None)
    if prof and prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER:
        return redirect('car_details')
    form = SKUForm()
    search_query = request.GET.get('search', '').strip()
    search_column = (request.GET.get('search_by') or request.GET.get('column', 'all')).strip()
    new_search_enabled = True
    scoped_search_enabled = True
    skus_qs = SKU.objects.select_related('region', *sku_editor.ATTRIBUTES).order_by('code', 'pk')
    if "sku_recheck" in request.GET:
        # Recheck by identity even when the same code spans several pages.
        pk = request.GET["sku_recheck"]
        skus_qs = skus_qs.filter(pk=pk) if pk.isdecimal() and len(pk) <= 19 else skus_qs.none()
    if search_query:
        if search_column == 'code':
            skus_qs = skus_qs.filter(code__icontains=search_query)
        elif search_column == 'description':
            skus_qs = skus_qs.filter(description__icontains=search_query)
        elif search_column == 'region':
            skus_qs = skus_qs.filter(region__name__icontains=search_query)
        else:
            skus_qs = skus_qs.filter(
                Q(code__icontains=search_query) |
                Q(description__icontains=search_query) |
                Q(region__name__icontains=search_query)
            )
    paginator = Paginator(skus_qs, 50)
    page_number = request.GET.get('page')
    page_skus = paginator.get_page(page_number)
    upload_feedback = ''
    upload_form = SKUUploadForm()

    if request.method == "POST":
        if not _can_manage_catalog(request.user):
            raise PermissionDenied('Only staff users can add or upload SKUs.')
        if sku_editor.is_editor_post(request.POST):
            return sku_editor.save_editor(request)
        if "add_sku" in request.POST:
            form = SKUForm(request.POST)
            if form.is_valid() and sku_editor.save_legacy_form(form, request.user, "created"):
                return redirect('add_sku')

        elif "upload_csv" in request.POST:
            upload_form = SKUUploadForm(request.POST, request.FILES)
            if upload_form.is_valid():
                pending_skus = []
                seen_codes = {(code.lower(), region) for code, region
                              in SKU.objects.values_list('code', 'region_id')}
                regions = {}
                for setting in MasterSetting.objects.filter(category='Region'):
                    key = setting.name.casefold()
                    regions[key] = None if key in regions else setting
                skipped = 0
                invalid_rows = []
                try:
                    with transaction.atomic():
                        for row_number, row in _iter_csv_rows(
                            upload_form.cleaned_data['csv_file'],
                            {'code'},
                        ):
                            code = row.get('code', '')
                            description = row.get('description', '')
                            region_name = row.get('region', '')
                            if not code:
                                invalid_rows.append(f'row {row_number}: code is required')
                                continue
                            if len(code) > 100 or len(description) > 255:
                                invalid_rows.append(f'row {row_number}: code or description is too long')
                                continue
                            region = regions.get(region_name.casefold()) if region_name else None
                            if region_name and not region:
                                invalid_rows.append(f'row {row_number}: unknown or ambiguous region {region_name}')
                                continue
                            key = (code.lower(), region.pk if region else None)
                            if key in seen_codes:
                                skipped += 1
                                continue
                            seen_codes.add(key)
                            pending_skus.append(SKU(
                                code=code,
                                description=description,
                                region=region,
                            ))

                        SKU.objects.bulk_create(pending_skus)
                        ActivityLog.objects.create(
                            user=request.user,
                            action='uploaded',
                            object_type='SKU CSV',
                            object_name=f'Uploaded {len(pending_skus)} new SKUs via CSV file',
                        )
                except ValidationError as exc:
                    upload_form.add_error('csv_file', exc)
                except IntegrityError:
                    logger.exception('SKU CSV import conflict for user %s', request.user.pk)
                    upload_form.add_error('csv_file', _('The import conflicted with another update. Please retry.'))
                else:
                    upload_feedback = (
                        f'{len(pending_skus)} SKUs added. {skipped} duplicates and '
                        f'{len(invalid_rows)} invalid rows skipped.'
                    )
                    if invalid_rows:
                        messages.warning(request, '; '.join(invalid_rows[:5]))

    pagination_params = request.GET.copy()
    pagination_params.pop('page', None)
    pagination_bubbles = _get_pagination_bubbles(
        page_skus.number,
        paginator.num_pages,
        on_each_side=2,
        on_ends=1
    )

    sku_editor.prepare_rows(page_skus.object_list)
    return render(request, 'management/add_skus.html', {
        'sku_catalogs': sku_editor.catalogs,
        'form': form,
        'skus': page_skus.object_list,
        'page_obj': page_skus,
        'pagination_bubbles': pagination_bubbles,
        'pagination_querystring': pagination_params.urlencode(),
        'search_query': search_query,
        'search_column': search_column,
        'search_by': search_column,
        'new_search_enabled': new_search_enabled,
        'scoped_search_enabled': scoped_search_enabled,
        'upload_feedback': upload_feedback,
        'upload_form': upload_form,
    })


@login_required
@require_POST
def delete_sku(request, sku_id):
    if not _can_manage_catalog(request.user):
        raise PermissionDenied('Only staff users can delete SKUs.')
    from .services.sku_deletion import SKUDeletionBusy, SKUReferenced, delete_skus

    sku = get_object_or_404(SKU, id=sku_id)
    try:
        delete_skus(SKU.objects.filter(pk=sku.pk), audit_user=request.user)
    except (SKUReferenced, SKUDeletionBusy) as error:
        messages.error(request, error.message)
    return redirect('add_sku')


@login_required
def edit_sku(request, sku_id):
    if not _can_manage_catalog(request.user):
        raise PermissionDenied('Only staff users can edit SKUs.')
    from .services import sku_editor

    if request.method == 'POST' and sku_editor.is_editor_post(request.POST):
        return sku_editor.save_editor(request, sku_id)
    sku = get_object_or_404(SKU, id=sku_id)
    if request.method == 'POST':
        form = SKUForm(request.POST, instance=sku)
        if form.is_valid() and sku_editor.save_legacy_form(form, request.user, "updated"):
            return redirect('add_sku')
    else:
        form = SKUForm(instance=sku)

    return render(request, 'management/edit_sku.html', {
        'form': form,
        'sku': sku
    })


@user_passes_test(is_workflow_admin)
def admin_panel_view(request):
    from .services.activity_permissions import self_access_recovery, protected_admin
    from .models import ActivityRole
    access_recovery_only = self_access_recovery(request.user) and request.GET.get('section') == 'users'
    user_form = UserCreationForm()
    if not request.user.is_superuser:
        user_form.fields.pop('is_staff', None)
        user_form.fields.pop('is_superuser', None)
    group_form = GroupCreationForm()
    assign_form = AssignUserToGroupForm()

    if request.method == "POST":
        if 'add_user' in request.POST:
            user_form = UserCreationForm(request.POST, request.FILES)
            if not request.user.is_superuser:
                user_form.fields.pop('is_staff', None)
                user_form.fields.pop('is_superuser', None)
            try:
                user = save_control_user(request, creating=True)
            except (ValidationError, IntegrityError) as exc:
                for error in getattr(exc, 'messages', [_('Unable to save this user. Check the submitted fields.')]):
                    messages.error(request, error)
            else:
                messages.success(request, _('User %(username)s was created successfully.') % {'username': user.username})

        elif 'add_group' in request.POST:
            group_form = GroupCreationForm(request.POST)
            if group_form.is_valid():
                group = group_form.save()
                ActivityLog.objects.create(
                    user=request.user,
                    action="created",
                    object_type="Group",
                    object_name=group.name
                )
                messages.success(request, _('Group %(group)s was created successfully.') % {'group': group.name})

        elif 'assign_group' in request.POST:
            assign_form = AssignUserToGroupForm(request.POST)
            if assign_form.is_valid():
                from .services.user_control import record_access_audit
                from .services.activity_permissions import identity
                group = assign_form.cleaned_data['group']
                with transaction.atomic():
                    user = User.objects.select_for_update().get(pk=assign_form.cleaned_data['user'].pk)
                    if user.is_superuser and not request.user.is_superuser:
                        raise PermissionDenied(_('Only a Django superuser can change another superuser account.'))
                    old_role = identity(user)
                    old_groups = list(user.groups.values_list('pk', flat=True))
                    overrides = dict(user.workflow_profile.activity_permissions)
                    user.groups.add(group)
                    for attribute in ('_activity_grants', '_perm_cache', '_user_perm_cache', '_group_perm_cache'):
                        user.__dict__.pop(attribute, None)
                    new_groups = list(user.groups.values_list('pk', flat=True))
                    record_access_audit(request.user, user, old_role, overrides, old_groups, new_groups, overrides)
                ActivityLog.objects.create(
                    user=request.user,
                    action="assigned",
                    object_type="Group",
                    object_name=f"{user.username} → {group.name}"
                )
                messages.success(request, _('%(username)s was assigned to %(group)s.') % {'username': user.username, 'group': group.name})

    section = request.GET.get('section', 'dashboard').strip().lower()
    if section not in {'dashboard', 'users', 'roles', 'skus', 'brands', 'master', 'sessions', 'logs'}:
        section = 'dashboard'
    if section == 'roles':
        from .services.roles import authorize
        authorize(request.user)

    needs_session_details = not access_recovery_only and section in {'dashboard', 'users', 'sessions'} and activity_granted(request.user, 'erp.sessions_view')
    active_users = get_active_users() if needs_session_details else []
    active_sessions_count = (
        len(active_users)
        if needs_session_details
        else 0 if access_recovery_only else Session.objects.filter(expire_date__gte=now()).count()
    )
    online_user_ids = {entry['user'].pk for entry in active_users}
    users_qs = User.objects.select_related('workflow_profile__country','workflow_profile__activity_role').order_by('username')
    if access_recovery_only:
        users_qs = users_qs.filter(pk=request.user.pk)
    users_page = Paginator(users_qs, 25).get_page(request.GET.get('section_page')) if section == 'users' else None
    users = list(users_page.object_list) if users_page else []
    for listed_user in users:
        listed_user.is_online = listed_user.pk in online_user_ids

    role_counts = {
        role: 0
        for role in (
            WorkflowRoles.COUNTRY_EXECUTIVE,
            WorkflowRoles.FACTORY_VIEWER,
            WorkflowRoles.FACTORY_EXECUTIVE,
            WorkflowRoles.FACTORY_COMPLAINT_REGISTRAR,
            WorkflowRoles.FREELANCE_3D_DESIGNER,
            WorkflowRoles.ADMIN,
            *[role for role, label in ApprovalRoles.CHOICES],
        )
    }
    if section in {'dashboard', 'users'}:
        profile_counts = UserProfile.objects.filter(user=request.user) if access_recovery_only else UserProfile.objects.all()
        profile_counts = profile_counts.filter(Q(activity_role__isnull=True)|Q(activity_role__system_code__isnull=False))
        for role, approval_role, count in profile_counts.values_list('role', 'approval_role').annotate(count=Count('pk')):
            role_key = approval_role if role == WorkflowRoles.APPROVER else role
            role_counts[role_key] = role_counts.get(role_key, 0) + count

    countries = MasterSetting.objects.filter(category='Country').annotate(
        user_count=Count('workflow_users'),
    ).order_by('name')
    if access_recovery_only:
        countries = countries.filter(pk=request.user.workflow_profile.country_id).annotate(
            user_count=Count('workflow_users', filter=Q(workflow_users__user=request.user)))
    resolved_filter = Q(workflow_status=WorkflowStatuses.CLOSED) | Q(status__iexact='closed')

    complaint_stats = Complaint.objects.aggregate(
        total=Count('pk'),
        resolved=Count('pk', filter=resolved_filter),
        in_progress=Count('pk', filter=~resolved_filter),
    ) if section == 'dashboard' else {'total': 0, 'resolved': 0, 'in_progress': 0}
    logs_page = Paginator(
        ActivityLog.objects.select_related('user').order_by('-timestamp'), 50
    ).get_page(request.GET.get('section_page')) if section == 'logs' else None
    sku_page = Paginator(
        SKU.objects.select_related('region').order_by('code'), 50
    ).get_page(request.GET.get('section_page')) if section == 'skus' else None
    session_page = Paginator(active_users, 50).get_page(request.GET.get('section_page')) if section == 'sessions' else None
    vehicle_page = Paginator(Brand.objects.order_by('name'), 50).get_page(
        request.GET.get('section_page')
    ) if section == 'brands' else None

    section_page_obj = users_page or sku_page or session_page or vehicle_page or logs_page
    section_pagination_bubbles = (
        _get_pagination_bubbles(section_page_obj.number, section_page_obj.paginator.num_pages)
        if section_page_obj and section_page_obj.has_other_pages()
        else []
    )

    return render(request, 'management/admin_panel.html', {
        'control_tower': control_tower_snapshot(request.user) if section == 'dashboard' else None,
        'user_form': user_form,
        'group_form': group_form,
        'assign_form': assign_form,
        'active_users': active_users,
        'users': users,
        'groups': Group.objects.prefetch_related('permissions__content_type') if section == 'users' and not access_recovery_only else [],
        'permissions': Permission.objects.select_related('content_type').all() if section == 'users' and not access_recovery_only else [],
        'active_sessions': session_page.object_list if session_page else (active_users if section == 'dashboard' else []),
        'activity_logs': logs_page.object_list if logs_page else [],
        'total_users_count': User.objects.count() if section == 'dashboard' else users_qs.count(),
        'active_users_count': len(online_user_ids),
        'active_sessions_count': active_sessions_count,
        'total_complaints_count': complaint_stats['total'],
        'complaints_resolved_count': complaint_stats['resolved'],
        'complaints_in_progress_count': complaint_stats['in_progress'],
        'role_counts': role_counts,
        'custom_activity_roles': ActivityRole.objects.filter(system_code=None).annotate(user_count=Count('members')) if not access_recovery_only else [],
        'can_manage_roles': protected_admin(request.user),
        'total_skus_count': 0 if access_recovery_only else SKU.objects.count(),
        'total_brands_count': 0 if access_recovery_only else Brand.objects.count(),
        'skus': sku_page.object_list if sku_page else [],
        'brands': Brand.objects.filter(
            pk__in=[brand.pk for brand in vehicle_page.object_list]
        ).annotate(model_total=Count('models')).order_by('name') if vehicle_page else [],
        'master_settings': MasterSetting.objects.order_by('category', 'name') if section == 'master' else [],
        'workflow_role_choices': WorkflowRoles.CHOICES,
        'approval_role_choices': ApprovalRoles.CHOICES,
        'workflow_countries': countries,
        'edit_user_id': str(request.user.pk) if access_recovery_only else request.GET.get('edit_user', '').strip(),
        'access_recovery_only': access_recovery_only,
        'section': section,
        'active_tab': section,
        'section_page_obj': section_page_obj,
        'section_pagination_bubbles': section_pagination_bubbles,
    })


@login_required
@never_cache
@require_GET
def admin_control_tower(request):
    data = control_tower_snapshot(request.user)
    fragments = {name: render_to_string(f'management/includes/control_tower_{name}.html', {'control_tower': data})
                 for name in ('metrics', 'pipeline', 'attention', 'activity')}
    return JsonResponse({'counts': data['counts'], 'generated_at': data['generated_at'],
                         'updated_label': data['updated_label'], 'fragments': fragments})


@login_required
@never_cache
@require_GET
def user_activity_state(request):
    from .services.activity_sync import access_snapshot, page_allowed
    data = access_snapshot(request.user)
    data['type'] = 'activity_access'
    data['page_allowed'] = page_allowed(request, request.GET.get('page', '/profile/'))
    if request.GET.get('version') == data['version']:
        data.pop('permissions')
    response = JsonResponse(data)
    response['Cache-Control'] = 'private, no-store'
    return response


@user_passes_test(is_workflow_admin)
@never_cache
@require_GET
def user_control_data(request):
    from .services.activity_permissions import protected_admin, administrative_account
    if request.GET.get('user_id') and not request.GET['user_id'].isdecimal():
        return JsonResponse({'message': _('Invalid user identifier.')}, status=400)
    target = get_object_or_404(User.objects.select_related('workflow_profile__country'), pk=request.GET['user_id']) if request.GET.get('user_id') else None
    if target and (target.is_superuser and not request.user.is_superuser or administrative_account(target) and not protected_admin(request.user)):
        raise PermissionDenied(_('Only a Django superuser can edit another superuser account.'))
    prospective = {}
    if request.user.is_superuser:
        for flag in ('is_staff', 'is_superuser'):
            if flag in request.GET:
                prospective[flag] = request.GET.get(flag) == '1'
    if protected_admin(request.user) and 'groups' in request.GET:
        ids = [int(value) for value in request.GET.get('groups', '').split(',') if value.isdecimal()]
        prospective['file_delete'] = bool(Group.objects.filter(pk__in=ids, permissions__codename='delete_patterndesignimage', permissions__content_type__app_label='management').exists() or target and target.user_permissions.filter(codename='delete_patterndesignimage', content_type__app_label='management').exists())
    return JsonResponse(control_data(request.user, target, prospective))


@user_passes_test(is_workflow_admin)
@require_POST
def user_control_save(request):
    try:
        user = save_control_user(request, creating=not bool(request.POST.get('user_id')))
    except User.DoesNotExist:
        return JsonResponse({'success': False, 'messages': [_('User not found.')]}, status=404)
    except PermissionDenied as exc:
        return JsonResponse({'success': False, 'messages': [str(exc)]}, status=403)
    except (ValidationError, IntegrityError) as exc:
        return JsonResponse({'success': False, 'messages': getattr(exc, 'messages', [_('Unable to save this user. Check the submitted fields.')])}, status=400)
    return JsonResponse({'success': True, 'messages': [_('User saved successfully.')], 'user': public_user(user)})


@user_passes_test(is_workflow_admin)
def admin_brand_tree(request, brand_id):
    brand = get_object_or_404(
        Brand.objects.prefetch_related('models__submodels__year_ranges'),
        pk=brand_id,
    )
    return render(request, 'management/partials/admin_brand_tree.html', {'brand': brand})


@user_passes_test(is_workflow_admin)
@require_POST
def edit_group(request):
    if request.method == 'POST':
        group_id = request.POST.get('group_id')
        new_name = (request.POST.get('name') or '').strip()
        if not new_name:
            messages.error(request, _('Group name is required.'))
            return redirect('admin_panel')
        if len(new_name) > 150:
            messages.error(request, _('Group name must be 150 characters or fewer.'))
            return redirect('admin_panel')
        group = get_object_or_404(Group, id=group_id)
        if Group.objects.filter(name__iexact=new_name).exclude(pk=group.pk).exists():
            messages.error(request, _('A group with that name already exists.'))
            return redirect('admin_panel')
        group.name = new_name
        group.save()
        ActivityLog.objects.create(
            user=request.user,
            action="edited",
            object_type="Group",
            object_name=new_name
        )
    return redirect('admin_panel')


@user_passes_test(is_workflow_admin)
@require_POST
def delete_group(request):
    if request.method == 'POST':
        group_id = request.POST.get('group_id')
        group = get_object_or_404(Group, id=group_id)
        ActivityLog.objects.create(
            user=request.user,
            action="deleted",
            object_type="Group",
            object_name=group.name
        )
        group.delete()
    return redirect('admin_panel')


@user_passes_test(is_workflow_admin)
@require_POST
def edit_user(request):
    if request.method == 'POST':
        user_id = request.POST.get('user_id')
        edit_redirect = f"{reverse('admin_panel')}?edit_user={user_id}#users"

        is_ajax = (
            request.headers.get('x-requested-with') == 'XMLHttpRequest'
            or 'application/json' in request.headers.get('accept', '')
        )

        def add_edit_feedback(level, text):
            messages.add_message(
                request,
                level,
                text,
                extra_tags='edit-user-feedback',
            )

        def edit_response(success, feedback_list, status=200, user_payload=None):
            feedback = list(feedback_list)
            if is_ajax:
                resp_data = {'success': success, 'messages': feedback}
                if user_payload:
                    resp_data['user'] = user_payload
                return JsonResponse(resp_data, status=status)
            level = messages.SUCCESS if success else messages.ERROR
            for msg in feedback:
                add_edit_feedback(level, msg)
            return redirect(edit_redirect)

        request_is_superuser = request.user.is_superuser

        if 'reset_password' in request.POST:
            new_password = request.POST.get('new_password') or ''
            confirm_password = request.POST.get('confirm_password') or ''

            try:
                user = User.objects.get(id=user_id)
                from .services.activity_permissions import administrative_account, protected_admin
                if administrative_account(user) and not protected_admin(request.user):
                    raise PermissionDenied(_('Only Admin may reset an administrative account password.'))
                if user.is_superuser and not request_is_superuser:
                    return edit_response(
                        False,
                        [_('Only a Django superuser can reset another superuser password.')],
                        status=403,
                    )
                if not new_password:
                    return edit_response(
                        False,
                        [_('Enter a new password.')],
                        status=400,
                    )
                if new_password != confirm_password:
                    return edit_response(
                        False,
                        [_('The two password fields did not match.')],
                        status=400,
                    )
                try:
                    validate_password(new_password, user=user)
                except ValidationError as exc:
                    return edit_response(
                        False,
                        exc.messages,
                        status=400,
                    )

                user.set_password(new_password)
                user.save(update_fields=['password'])
                if user.pk == request.user.pk:
                    update_session_auth_hash(request, user)
                else:
                    _invalidate_user_authentication(user.id)
                ActivityLog.objects.create(
                    user=request.user,
                    action='reset password',
                    object_type='User',
                    object_name=user.username,
                )
                return edit_response(
                    True,
                    [_('Password reset successfully for %(username)s.') % {'username': user.username}],
                )
            except User.DoesNotExist:
                return edit_response(
                    False,
                    [_('User not found.')],
                    status=404,
                )

        try:
            user = save_control_user(request)
        except User.DoesNotExist:
            return edit_response(False, [_('User not found.')], status=404)
        except PermissionDenied as exc:
            return edit_response(False, [str(exc)], status=403)
        except (ValidationError, IntegrityError) as exc:
            return edit_response(False, getattr(exc, 'messages', [_('Unable to save this user. Check the submitted fields.')]), status=400)
        return edit_response(True, [_('User %(username)s and workflow access were updated.') % {'username': user.username}], user_payload={**public_user(user), 'password_changed': bool(request.POST.get('new_password'))})

    return redirect('admin_panel')


def _invalidate_user_authentication(user_id):
    """Remove only the reset account's server sessions and DRF token."""
    session_keys = []
    for session in Session.objects.filter(expire_date__gte=now()).iterator():
        try:
            if str(session.get_decoded().get('_auth_user_id')) == str(user_id):
                session_keys.append(session.session_key)
        except Exception:
            logger.warning('Unable to inspect a session while resetting user %s.', user_id)
    if session_keys:
        Session.objects.filter(session_key__in=session_keys).delete()
    Token.objects.filter(user_id=user_id).delete()


@user_passes_test(is_workflow_admin)
@require_POST
def delete_user_photo(request, user_id):
    """Remove a selected user's photo without submitting the profile editor."""
    user = get_object_or_404(User.objects.select_related('workflow_profile'), pk=user_id)
    if user.is_superuser and not request.user.is_superuser:
        return JsonResponse({'success': False, 'messages': [_('Only a Django superuser can edit another superuser account.')]}, status=403)
    try:
        profile = user.workflow_profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'success': False, 'messages': [_('User profile not found.')]}, status=404)

    old_name = profile.photo.name if profile.photo else ''
    if not old_name:
        return JsonResponse({'success': True, 'messages': [_('This user has no profile photo to remove.')]})
    profile.photo = None
    profile.save(update_fields=['photo'])
    try:
        default_storage.delete(old_name)
    except Exception:
        logger.warning('Profile photo record removed but storage cleanup failed for user %s.', user.pk, exc_info=True)
    ActivityLog.objects.create(user=request.user, action='removed photo', object_type='User', object_name=user.username)
    return JsonResponse({'success': True, 'messages': [_('Profile photo removed successfully.')]})


@user_passes_test(is_workflow_admin)
@require_POST
@transaction.atomic
def delete_user(request):
    if request.method == 'POST':
        user_id = request.POST.get('user_id')
        try:
            user = User.objects.select_for_update().get(id=user_id)
            from .services.activity_permissions import administrative_account, protected_admin
            if administrative_account(user) and not protected_admin(request.user):
                raise PermissionDenied(_('Only Admin may delete administrative accounts.'))
            if PatternDesignApproval.objects.filter(Q(designer=user) | Q(cad_reviewer=user) | Q(ptm_reviewer=user) | Q(ed_reviewer=user) | Q(md_reviewer=user)).exists():
                raise PermissionDenied(_('This account has recorded design review history. Deactivate it instead.'))
            from .models import DesignWorkflowTransition, DesignWorkflowTransitionRollback
            if (
                DesignWorkflowTransition.objects.filter(
                    Q(previous_cad_reviewer=user) | Q(previous_ed_reviewer=user) | Q(previous_md_reviewer=user)
                    | Q(previous_image_approved_by=user) | Q(previous_image_rejected_by=user) | Q(transitioned_by=user)
                ).exists()
                or DesignWorkflowTransitionRollback.objects.filter(rolled_back_by=user).exists()
                or DesignApprovalResetAudit.objects.filter(Q(reset_by=user) | Q(previous_reviewer=user)).exists()
            ):
                raise PermissionDenied(_('This account is referenced by immutable workflow transition history. Deactivate it instead.'))
            if user == request.user:
                messages.error(request, _("You cannot delete your own signed-in account."))
                return redirect('admin_panel')
            if user.is_superuser and not request.user.is_superuser:
                messages.error(request, _('Only a Django superuser can delete another superuser account.'))
                return redirect('admin_panel')
            if user.is_superuser and User.objects.filter(is_superuser=True, is_active=True).count() <= 1:
                messages.error(request, _("The final active superuser cannot be deleted."))
                return redirect('admin_panel')
            ActivityLog.objects.create(
                user=request.user,
                action="deleted",
                object_type="User",
                object_name=user.username
            )
            user.delete()
        except User.DoesNotExist:
            messages.error(request, _("User not found."))

    return redirect('admin_panel')


def get_active_users():
    sessions = Session.objects.filter(expire_date__gte=now())
    active_users = []

    # Collect all unique user IDs from active sessions
    user_ids = set()
    session_data_list = []
    for session in sessions:
        try:
            data = session.get_decoded()
        except Exception:
            continue
        user_id = data.get('_auth_user_id')
        if user_id:
            user_ids.add(user_id)
            session_data_list.append((user_id, data.get('login_time'), data.get('ip_address', 'N/A'), session.session_key))

    # Query all users in one database hit
    users_map = {str(u.id): u for u in User.objects.filter(id__in=user_ids)}

    for user_id, login_time, ip_address, session_key in session_data_list:
        user = users_map.get(str(user_id))
        if user:
            active_users.append({
                'user': user,
                'login_time': login_time or 'N/A',
                'ip': ip_address,
                'session_key': session_key
            })

    return active_users


@login_required
def profile_settings(request):
    user = request.user
    if request.method == 'POST':
        if 'update_profile' in request.POST:
            first_name = request.POST.get('first_name', '').strip()
            last_name = request.POST.get('last_name', '').strip()
            email = request.POST.get('email', '').strip()
            phone_number = request.POST.get('phone_number', '').strip()
            profile_photo = request.FILES.get('photo')
            if len(first_name) > 150 or len(last_name) > 150:
                messages.error(request, _('Names must be 150 characters or fewer.'))
                return redirect('profile_settings')
            if len(phone_number) > UserProfile._meta.get_field('phone_number').max_length:
                messages.error(request, _('Phone number must be 30 characters or fewer.'))
                return redirect('profile_settings')
            if email:
                try:
                    validate_email(email)
                except ValidationError:
                    messages.error(request, _('Enter a valid email address.'))
                    return redirect('profile_settings')

            if profile_photo:
                if profile_photo.size > 5 * 1024 * 1024:
                    messages.error(request, _('Profile photo must be 5 MB or smaller.'))
                    return redirect('profile_settings')
                try:
                    image = Image.open(profile_photo)
                    image.verify()
                    profile_photo.seek(0)
                except (UnidentifiedImageError, OSError, ValueError):
                    messages.error(request, _('Upload a valid image.'))
                    return redirect('profile_settings')

            with transaction.atomic():
                user.first_name = first_name
                user.last_name = last_name
                user.email = email
                user.save(update_fields=['first_name', 'last_name', 'email'])

                profile, profile_created = UserProfile.objects.get_or_create(user=user)
                profile.phone_number = phone_number
                profile_fields = ['phone_number']
                selected_tz = (request.POST.get('timezone') or '').strip()
                if selected_tz and is_valid_timezone(selected_tz):
                    profile.timezone = selected_tz
                    profile_fields.append('timezone')
                    request.session['django_timezone'] = selected_tz
                if request.POST.get('remove_photo') == '1':
                    profile.photo = None
                    profile_fields.append('photo')
                elif profile_photo:
                    profile.photo = profile_photo
                    profile_fields.append('photo')
                profile.save(update_fields=profile_fields)
                user._workflow_profile = profile

            ActivityLog.objects.create(
                user=request.user,
                action="updated profile",
                object_type="User",
                object_name=user.username
            )

            messages.success(request, _("Your profile details have been updated successfully."))
            return redirect('profile_settings')

        elif 'update_timezone' in request.POST:
            selected_tz = (request.POST.get('timezone') or '').strip()
            if selected_tz and is_valid_timezone(selected_tz):
                profile = get_user_profile(user)
                profile.timezone = selected_tz
                profile.save(update_fields=['timezone'])
                user._workflow_profile = profile
                request.session['django_timezone'] = selected_tz

                ActivityLog.objects.create(
                    user=request.user,
                    action='updated timezone',
                    object_type='User',
                    object_name=user.username
                )
                messages.success(request, _('Your time zone has been updated successfully.'))
            else:
                messages.error(request, _('Please select a valid time zone.'))
            return redirect('profile_settings')

        elif 'change_password' in request.POST:
            password_form = PasswordChangeForm(user, request.POST)
            if password_form.is_valid():
                user = password_form.save()
                update_session_auth_hash(request, user)

                ActivityLog.objects.create(
                    user=request.user,
                    action="changed password",
                    object_type="User",
                    object_name=user.username
                )

                messages.success(request, _("Your password has been changed successfully."))
                return redirect('profile_settings')
            else:
                for field, errors in password_form.errors.items():
                    for error in errors:
                        messages.error(request, f"{field.capitalize()}: {error}")

    password_form = PasswordChangeForm(user)
    profile = get_user_profile(user)
    current_timezone = getattr(profile, 'timezone', None) or 'Asia/Kolkata'
    return render(request, 'management/profile_settings.html', {
        'password_form': password_form,
        'available_timezones': get_all_timezones(),
        'current_timezone': current_timezone,
    })


@user_passes_test(is_workflow_admin)
@require_POST
def terminate_session_view(request, session_key):
    try:
        deleted_count, deleted_details = Session.objects.filter(session_key=session_key).delete()
        if deleted_count > 0:
            messages.success(request, _("Session terminated successfully."))
        else:
            messages.error(request, _("Session not found or already expired."))
    except Exception as e:
        messages.error(request, _("Error terminating session: %(error)s") % {'error': e})
    return redirect('admin_panel')


@user_passes_test(is_workflow_admin)
@require_POST
def terminate_all_sessions_view(request):
    try:
        current_key = request.session.session_key
        deleted_count, deleted_details = Session.objects.exclude(session_key=current_key).delete()
        messages.success(request, ngettext(
            'Terminated %(count)s active session. Only your current session remains active.',
            'Terminated %(count)s active sessions. Only your current session remains active.',
            deleted_count,
        ) % {'count': deleted_count})
    except Exception as e:
        messages.error(request, _("Error clearing sessions: %(error)s") % {'error': e})
    return redirect('admin_panel')


def _can_chat_together(user1, user2):
    """
    Enforces role-based chat boundaries.
    If either participant is a 3D Designer Freelancer (FREELANCE_3D_DESIGNER),
    communication is strictly confined to MD, ED, CAD approver roles, or Portal Admins / Superusers.
    """
    if not user1 or not user2 or not user1.is_authenticated or not user2.is_authenticated:
        return False
    if user1.id == user2.id:
        return False

    prof1 = getattr(user1, 'workflow_profile', None)
    prof2 = getattr(user2, 'workflow_profile', None)
    role1 = getattr(prof1, 'role', '')
    role2 = getattr(prof2, 'role', '')

    is_free1 = (role1 == WorkflowRoles.FREELANCE_3D_DESIGNER)
    is_free2 = (role2 == WorkflowRoles.FREELANCE_3D_DESIGNER)

    if not is_free1 and not is_free2:
        return True

    def _is_cad_ed_md_or_admin(u, prof):
        if u.is_superuser:
            return True
        if not prof:
            return False
        if prof.role == WorkflowRoles.ADMIN:
            return True
        return prof.approval_role in (ApprovalRoles.CAD, ApprovalRoles.PTM, ApprovalRoles.ED, ApprovalRoles.MD)

    if is_free1 and not _is_cad_ed_md_or_admin(user2, prof2):
        return False
    if is_free2 and not _is_cad_ed_md_or_admin(user1, prof1):
        return False
    return True


def get_sorted_chat_users(current_user):
    latest_message = ChatMessage.objects.filter(
        Q(sender_id=OuterRef('pk'), recipient=current_user)
        | Q(sender=current_user, recipient_id=OuterRef('pk'))
    ).order_by('-created_at', '-pk')
    cur_prof = getattr(current_user, 'workflow_profile', None)
    cur_role = getattr(cur_prof, 'role', '')
    is_current_freelancer = (cur_role == WorkflowRoles.FREELANCE_3D_DESIGNER)
    is_current_approver_or_admin = (
        current_user.is_superuser
        or cur_role == WorkflowRoles.ADMIN
        or getattr(cur_prof, 'approval_role', None) in (ApprovalRoles.CAD, ApprovalRoles.PTM, ApprovalRoles.ED, ApprovalRoles.MD)
    )
    base_users_qs = User.objects.filter(is_active=True).exclude(id=current_user.id)
    if is_current_freelancer:
        base_users_qs = base_users_qs.filter(
            Q(is_superuser=True)
            | Q(workflow_profile__role=WorkflowRoles.ADMIN)
            | Q(workflow_profile__approval_role__in=[ApprovalRoles.CAD, ApprovalRoles.PTM, ApprovalRoles.ED, ApprovalRoles.MD])
        )
    elif not is_current_approver_or_admin:
        base_users_qs = base_users_qs.exclude(workflow_profile__role=WorkflowRoles.FREELANCE_3D_DESIGNER)
    user_list = list(
        base_users_qs

        .select_related('workflow_profile__country')
        .annotate(
            chat_unread_count=Count(
                'sent_chat_messages',
                filter=Q(
                    sent_chat_messages__recipient=current_user,
                    sent_chat_messages__is_read=False,
                ),
            ),
            latest_unread_time=Max(
                'sent_chat_messages__created_at',
                filter=Q(
                    sent_chat_messages__recipient=current_user,
                    sent_chat_messages__is_read=False,
                ),
            ),
            latest_message_id=Subquery(latest_message.values('pk')[:1]),
            latest_message_time=Subquery(latest_message.values('created_at')[:1]),
        )
    )
    last_messages = {
        message.pk: message
        for message in ChatMessage.objects.filter(
            pk__in=[u.latest_message_id for u in user_list if u.latest_message_id]
        ).select_related('complaint')
    }
    raw_users = []

    for u in user_list:
        try:
            prof = u.workflow_profile
        except UserProfile.DoesNotExist:
            prof = None
        role_code = getattr(prof, 'role', '')
        role_label = prof.display_role if prof else ('Admin' if u.is_superuser else 'User')

        unread_count = u.chat_unread_count
        last_msg = last_messages.get(u.latest_message_id)

        raw_users.append({
            'user': u,
            'role_code': role_code,
            'role_label': role_label,
            'country_flag_url': getattr(prof, 'country_flag_url', None),
            'unread_count': unread_count,
            'latest_unread_time': u.latest_unread_time,
            'last_message': last_msg,
            'last_message_time': u.latest_message_time,
        })

    # Tier 1: Users with unread messages (ordered by latest unread message timestamp descending)
    unread_users = [item for item in raw_users if item['unread_count'] > 0]
    unread_users.sort(key=lambda item: item['latest_unread_time'], reverse=True)

    # Tier 2: Users with conversation history but no unread messages (ordered by last message timestamp descending)
    history_users = [item for item in raw_users if item['unread_count'] == 0 and item['last_message'] is not None]
    history_users.sort(key=lambda item: item['last_message_time'], reverse=True)

    # Tier 3: Users without conversation history (alphabetical by username)
    no_msg_users = [item for item in raw_users if item['unread_count'] == 0 and item['last_message'] is None]
    no_msg_users.sort(key=lambda item: item['user'].username.lower())

    return unread_users + history_users + no_msg_users


@login_required
def chat_view(request):
    recipient_id = request.GET.get('user')
    complaint_id = request.GET.get('complaint')

    users_data = get_sorted_chat_users(request.user)

    selected_user = None
    if recipient_id and recipient_id.isdigit():
        selected_user = User.objects.filter(id=int(recipient_id), is_active=True).exclude(id=request.user.id).first()
        if selected_user and not _can_chat_together(request.user, selected_user):
            selected_user = None

    if not selected_user and users_data:
        selected_user = users_data[0]['user']

    selected_complaint = None
    if complaint_id:
        selected_complaint = visible_complaints_for_user(request.user).select_related(
            'brand', 'model',
        ).filter(complaint_id=complaint_id).first()

    selected_user_profile = None
    chat_messages = []
    if selected_user:
        selected_user_profile = get_user_profile(selected_user)
        latest_messages = ChatMessage.objects.filter(
            Q(sender=request.user, recipient=selected_user) | Q(sender=selected_user, recipient=request.user)
        ).select_related('sender', 'recipient', 'complaint').order_by('-created_at', '-pk')[:50]
        chat_messages = list(reversed(list(latest_messages)))

        # Reading is acknowledged by the message API only once the pane is visible.

    selected_role_label = ""
    if selected_user_profile:
        selected_role_label = selected_user_profile.display_role
    elif selected_user and selected_user.is_superuser:
        selected_role_label = "Admin"

    default_message = ""
    if selected_complaint:
        default_message = f"Regarding Complaint {selected_complaint.complaint_id} ({selected_complaint.get_complaint_type_display()} - {selected_complaint.brand} {selected_complaint.model}): "

    total_unread_chat_count = sum(ud['unread_count'] for ud in users_data)

    return render(request, 'management/chat.html', {
        'users_data': users_data,
        'selected_user': selected_user,
        'selected_user_profile': selected_user_profile,
        'selected_role_label': selected_role_label,
        'selected_complaint': selected_complaint,
        'chat_messages': chat_messages,
        'chat_has_older': len(chat_messages) == 50,
        'default_message': default_message,
        'total_unread_chat_count': total_unread_chat_count,
    })


@login_required
def chat_users_api(request):
    users_data = get_sorted_chat_users(request.user)
    data = []
    total_unread = 0
    for ud in users_data:
        last_msg_str = ""
        last_msg_text = ""
        if ud['last_message']:
            last_msg_str = timezone.localtime(ud['last_message'].created_at).strftime('%b %d')
            last_msg_text = ud['last_message'].message[:60]
        total_unread += ud['unread_count']
        data.append({
            'user_id': ud['user'].id,
            'username': ud['user'].username,
            'role_label': ud['role_label'],
            'role_code': ud['role_code'] or 'default',
            'country_flag_url': ud['country_flag_url'] or '',
            'unread_count': ud['unread_count'],
            'last_message_date': last_msg_str,
            'last_message_text': last_msg_text,
        })
    return JsonResponse({'status': 'ok', 'users': data, 'total_unread': total_unread})


@login_required
def chat_messages_api(request, user_id):
    target_user = get_object_or_404(User.objects.filter(is_active=True).exclude(id=request.user.id), id=user_id)
    if not _can_chat_together(request.user, target_user):
        return JsonResponse({'status': 'error', 'error': _('Direct messaging with this user is restricted.')}, status=403)
    ChatMessage.objects.filter(sender=target_user, recipient=request.user, is_read=False).update(is_read=True)

    messages_qs = ChatMessage.objects.filter(
        Q(sender=request.user, recipient=target_user) | Q(sender=target_user, recipient=request.user)
    ).select_related('sender', 'complaint')

    after_id = request.GET.get('after_id', '').strip()
    before_id = request.GET.get('before_id', '').strip()
    if after_id.isdigit():
        messages_qs = messages_qs.filter(pk__gt=int(after_id)).order_by('pk')[:50]
        has_more = False
    else:
        if before_id.isdigit():
            messages_qs = messages_qs.filter(pk__lt=int(before_id))
        page = list(messages_qs.order_by('-pk')[:51])
        has_more = len(page) > 50
        messages_qs = list(reversed(page[:50]))

    data = []
    for m in messages_qs:
        data.append({
            'id': m.id,
            'sender': m.sender.username,
            'sender_id': m.sender.id,
            'is_self': m.sender_id == request.user.id,
            'message': m.message,
            'complaint_id': m.complaint.complaint_id if m.complaint else None,
            'created_at': timezone.localtime(m.created_at).strftime('%b %d, %H:%M'),
        })
    return JsonResponse({'status': 'ok', 'messages': data, 'has_more': has_more})


@login_required
@require_POST
def chat_send_api(request):
    recipient_id = request.POST.get('recipient_id')
    message_text = request.POST.get('message', '').strip()
    complaint_id = request.POST.get('complaint_id', '').strip()

    if not recipient_id or not message_text:
        return JsonResponse({'status': 'error', 'error': 'Recipient and message content are required.'}, status=400)
    if len(message_text) > 5000:
        return JsonResponse({'status': 'error', 'error': 'Messages must be 5000 characters or fewer.'}, status=400)

    recipient = get_object_or_404(User.objects.filter(is_active=True).exclude(id=request.user.id), id=recipient_id)
    if not _can_chat_together(request.user, recipient):
        return JsonResponse({'status': 'error', 'error': _('Direct messaging with this user is restricted.')}, status=403)
    complaint = None
    if complaint_id:
        complaint = get_object_or_404(
            visible_complaints_for_user(request.user),
            complaint_id=complaint_id,
        )

    chat_msg = ChatMessage.objects.create(
        sender=request.user,
        recipient=recipient,
        complaint=complaint,
        message=message_text,
    )

    notif_title = f"New message from {request.user.username}"
    notif_msg = message_text[:120]
    if complaint:
        notif_msg = f"[{complaint.complaint_id}] {notif_msg}"

    Notification.objects.create(
        recipient=recipient,
        complaint=complaint,
        title=notif_title,
        message=notif_msg,
        notification_type='chat'
    )
    chat_url = f'/chat/?complaint={complaint.complaint_id}&user={request.user.id}' if complaint else f'/chat/?user={request.user.id}'
    send_push_on_commit(
        user=recipient,
        title=notif_title,
        body='Open Fabro to read this message.',
        url=chat_url,
        tag=f'chat-{request.user.id}',
    )

    return JsonResponse({
        'status': 'ok',
        'message': {
            'id': chat_msg.id,
            'sender': chat_msg.sender.username,
            'sender_id': chat_msg.sender.id,
            'is_self': True,
            'message': chat_msg.message,
            'complaint_id': chat_msg.complaint.complaint_id if chat_msg.complaint else None,
            'created_at': timezone.localtime(chat_msg.created_at).strftime('%b %d, %H:%M'),
        }
    })


@require_GET
def service_worker_view(request):
    """
    Serve the dedicated Web Push Service Worker from root scope.
    """
    sw_path = os.path.join(settings.BASE_DIR, 'static', 'js', 'sw.js')
    if not os.path.exists(sw_path):
        content = (
            "self.addEventListener('push', e => { "
            "const d = e.data ? e.data.json() : {}; "
            "e.waitUntil(self.registration.showNotification(d.title || 'Fabro', { body: d.body || '', data: d.data || {} })); "
            "});"
        )
    else:
        with open(sw_path, 'r', encoding='utf-8') as f:
            content = f.read()

    response = HttpResponse(content, content_type='application/javascript; charset=utf-8')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@login_required
@require_POST
def push_subscribe_view(request):
    """
    Register or update a browser PushSubscription for the authenticated user.
    Server-side authoritative user assignment: Always uses request.user.
    """
    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid JSON request body.'}, status=400)

    if not isinstance(data, dict) or not isinstance(data.get('keys'), dict):
        return JsonResponse({'success': False, 'error': 'Invalid subscription fields.'}, status=400)
    if not all(isinstance(value, str) for value in (
        data.get('endpoint'), data['keys'].get('p256dh'), data['keys'].get('auth'),
    )):
        return JsonResponse({'success': False, 'error': 'Invalid subscription fields.'}, status=400)
    endpoint = (data.get('endpoint') or '').strip()
    keys = data.get('keys') or {}
    p256dh = (keys.get('p256dh') or '').strip()
    auth = (keys.get('auth') or '').strip()

    if not endpoint or not p256dh or not auth:
        return JsonResponse({'success': False, 'error': 'Missing required subscription fields.'}, status=400)

    from management.services.push_notifications import is_web_push_configured
    if not is_web_push_configured():
        return JsonResponse({'success': False, 'error': 'Browser notifications are not configured on the server.'}, status=503)

    # Basic protocol security validation
    if not (endpoint.startswith('https://') or endpoint.startswith('http://127.0.0.1') or endpoint.startswith('http://localhost')):
        return JsonResponse({'success': False, 'error': 'Invalid endpoint protocol.'}, status=400)

    from management.models import PushSubscription

    # Server-side user assignment: Always uses request.user, never trust client input.
    # Handles shared computer / browser account switching safely.
    sub, created = PushSubscription.objects.get_or_create(
        endpoint=endpoint,
        defaults={
            'user': request.user,
            'p256dh': p256dh,
            'auth': auth,
            'user_agent': request.META.get('HTTP_USER_AGENT', '')[:500],
            'is_active': True,
            'failure_count': 0,
        }
    )
    if not created:
        sub.user = request.user
        sub.p256dh = p256dh
        sub.auth = auth
        sub.user_agent = request.META.get('HTTP_USER_AGENT', '')[:500]
        sub.is_active = True
        sub.failure_count = 0
        sub.save(update_fields=['user', 'p256dh', 'auth', 'user_agent', 'is_active', 'failure_count', 'updated_at'])

    response = JsonResponse({'success': True, 'subscribed': True})
    # A signed, browser-local subscription reference lets logout deactivate this
    # device without silencing the user's other devices.
    from django.core import signing
    response.set_cookie(
        'fabro_push_subscription', signing.dumps(sub.pk, salt='fabro-push-subscription'),
        httponly=True, secure=request.is_secure() or not settings.DEBUG, samesite='Lax',
    )
    return response


@login_required
@require_POST
def push_unsubscribe_view(request):
    """
    Deactivate a browser PushSubscription belonging to the current user.
    """
    try:
        data = json.loads(request.body.decode('utf-8')) if request.body else {}
    except Exception:
        data = {}

    endpoint = (data.get('endpoint') or '').strip()
    from management.models import PushSubscription

    qs = PushSubscription.objects.filter(user=request.user)
    if endpoint:
        qs = qs.filter(endpoint=endpoint)

    updated_count = qs.update(is_active=False)

    response = JsonResponse({'success': True, 'unsubscribed': True, 'count': updated_count})
    response.delete_cookie('fabro_push_subscription', samesite='Lax')
    return response


@login_required
@require_GET
def push_status_view(request):
    """
    Return push configuration and subscription status for the current user.
    """
    endpoint = request.GET.get('endpoint', '').strip()
    from management.services.push_notifications import is_web_push_configured
    configured = is_web_push_configured()
    vapid_public_key = getattr(settings, 'WEBPUSH_VAPID_PUBLIC_KEY', '').strip() if configured else ''

    is_subscribed = False
    if configured:
        from management.models import PushSubscription
        user_subs = PushSubscription.objects.filter(user=request.user, is_active=True)
        is_subscribed = user_subs.filter(endpoint=endpoint).exists() if endpoint else user_subs.exists()

    return JsonResponse({
        'success': True,
        'configured': configured,
        'vapid_public_key': vapid_public_key,
        'is_subscribed': is_subscribed,
    })


class PushAwareLogoutView(LogoutView):
    """Deactivate only this browser's endpoint before ending its session."""

    template_name = 'management/logout_success.html'

    def post(self, request, *args, **kwargs):
        from django.core import signing
        from management.models import PushSubscription

        subscription_id = None
        try:
            subscription_id = signing.loads(
                request.COOKIES.get('fabro_push_subscription', ''),
                salt='fabro-push-subscription',
            )
        except signing.BadSignature:
            pass
        if request.user.is_authenticated:
            if isinstance(subscription_id, int):
                PushSubscription.objects.filter(user=request.user, pk=subscription_id).update(is_active=False)
            elif request.POST.get('push_endpoint'):
                PushSubscription.objects.filter(
                    user=request.user, endpoint=request.POST['push_endpoint'],
                ).update(is_active=False)
        response = super().post(request, *args, **kwargs)
        response.delete_cookie('fabro_push_subscription', samesite='Lax')
        return response


# =====================================================================
# Pattern Master Measurements & Color Approval API Views
# =====================================================================

@login_required
@require_POST
def upload_measurement_files_api(request):
    vehicle_id = request.POST.get('vehicle_id')
    category = request.POST.get('category')
    if not vehicle_id:
        return JsonResponse({'status': 'error', 'message': _('Vehicle ID is required.')}, status=400)
    if category not in (PatternMeasurementFile.CATEGORY_SCANNED, PatternMeasurementFile.CATEGORY_INTERIOR, PatternMeasurementFile.CATEGORY_REFERENCE):
        return JsonResponse({'status': 'error', 'message': _('Invalid measurement file category.')}, status=400)

    try:
        vehicle = YearRange.objects.get(id=vehicle_id)
    except YearRange.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': _('Vehicle not found.')}, status=404)

    files = request.FILES.getlist('files') or request.FILES.getlist('file')
    if not files:
        return JsonResponse({'status': 'error', 'message': _('No files provided for upload.')}, status=400)

    client_key = request.POST.get('client_upload_key')
    saved_files = []
    errors = []

    from management.services.measurement_files import save_measurement_file, serialize_measurement_file

    for f in files:
        try:
            meas_file, _ = save_measurement_file(
                vehicle=vehicle,
                category=category,
                uploaded_file=f,
                user=request.user,
                client_key=client_key,
            )
            saved_files.append(serialize_measurement_file(meas_file, request))
        except ValidationError as e:
            errors.append(f"{f.name}: {e.message if hasattr(e, 'message') else str(e)}")
        except Exception as e:
            logger.exception("Error saving measurement file %s", f.name)
            errors.append(f"{f.name}: {str(e)}")

    if not saved_files and errors:
        return JsonResponse({'status': 'error', 'message': '; '.join(errors)}, status=400)

    return JsonResponse({
        'status': 'success',
        'files': saved_files,
        'errors': errors,
    })


@login_required
def get_measurement_files_api(request):
    vehicle_id = request.GET.get('vehicle_id')
    if not vehicle_id:
        return JsonResponse({'status': 'error', 'message': _('Vehicle ID is required.')}, status=400)

    from management.services.measurement_files import serialize_measurement_file

    qs = PatternMeasurementFile.objects.filter(vehicle_id=vehicle_id).select_related('uploaded_by').order_by('-uploaded_at')
    if not activity_granted(request.user, 'measurement.view_all'):
        qs = qs.filter(uploaded_by=request.user)

    category = request.GET.get('category')
    if category:
        qs = qs.filter(category=category)

    scanned_files = []
    interior_files = []
    reference_files = []
    for f in qs:
        serialized = serialize_measurement_file(f, request)
        if f.category == PatternMeasurementFile.CATEGORY_SCANNED:
            scanned_files.append(serialized)
        elif f.category == PatternMeasurementFile.CATEGORY_INTERIOR:
            interior_files.append(serialized)
        elif f.category == PatternMeasurementFile.CATEGORY_REFERENCE:
            reference_files.append(serialized)

    color_sel = PatternColorSelection.objects.filter(vehicle_id=vehicle_id).exclude(swatch_image='').first()
    if color_sel and color_sel.swatch_image and activity_granted(request.user, 'color.view') and (activity_granted(request.user, 'measurement.view_all') or color_sel.submitted_by_id == request.user.pk):
        reference_files.insert(0, {
            'id': f"swatch_{color_sel.id}",
            'filename': os.path.basename(color_sel.swatch_image.name),
            'url': reverse('color_selection_file', args=[color_sel.pk]),
            'download_url': reverse('color_selection_file', args=[color_sel.pk]),
            'file_size': getattr(color_sel.swatch_image, 'size', 0),
            'file_size_display': f"{round(getattr(color_sel.swatch_image, 'size', 0) / 1024, 1)} KB",
            'file_type': 'image',
            'file_ext': os.path.splitext(color_sel.swatch_image.name)[1].lower(),
            'uploaded_at': timezone.localtime(color_sel.created_at).strftime('%b %d, %Y %H:%M'),
            'uploaded_by': color_sel.submitted_by.username if color_sel.submitted_by else '',
            'is_swatch': True,
        })

    return JsonResponse({
        'status': 'success',
        'scanned_files': scanned_files,
        'interior_files': interior_files,
        'reference_files': reference_files,
    })


@login_required
@require_POST
def delete_measurement_file_api(request, file_id):
    meas_file = get_object_or_404(PatternMeasurementFile, pk=file_id)
    if not (request.user.is_superuser or request.user == meas_file.uploaded_by or _can_manage_catalog(request.user)):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)

    if meas_file.file:
        meas_file.file.delete(save=False)
    meas_file.delete()
    return JsonResponse({'status': 'success', 'message': _('File deleted successfully.')})


@login_required
def measurement_file_download(request, file_id):
    meas_file = get_object_or_404(PatternMeasurementFile, pk=file_id)
    if not meas_file.file:
        return HttpResponse(_('File is unavailable.'), status=404)
    try:
        content = meas_file.file.open('rb')
    except FileNotFoundError:
        return HttpResponse(status=404)
    content.seek(0, 2)
    size = content.tell()
    content.seek(0)
    response = FileResponse(content, as_attachment=request.GET.get('download') == '1', filename=meas_file.filename)
    response['Cache-Control'] = 'private, no-store'
    from .services.private_media import apply_private_range
    return apply_private_range(request, response, content, size)


@login_required
@require_POST
def save_color_selection_api(request):
    from uuid import uuid4
    from management.services import picked_colors
    from management.services.color_approval import serialize_color_selection
    data = request.POST.copy()
    if 'client_submission_key' not in data:
        data['client_submission_key'] = str(uuid4())
    try:
        row, created = picked_colors.save(request.user, data.get('vehicle_id'), data,
            swatch_file=request.FILES.get('swatch_image'))
        return JsonResponse({
            'status': 'success',
            'created': created,
            'selection': serialize_color_selection(row.source_selection, request.user),
            'picked_selection': picked_colors.serialize(row, request.user),
            'is_new_color': row.source_selection.is_new_color,
        })
    except ValidationError as e:
        msg = e.message if hasattr(e, 'message') else '; '.join(e.messages) if hasattr(e, 'messages') else str(e)
        return JsonResponse({'status': 'error', 'message': msg}, status=400)


@login_required
@never_cache
@require_GET
def color_selection_file(request, selection_id):
    selection = get_object_or_404(PatternColorSelection, pk=selection_id)
    if not selection.swatch_image:
        return HttpResponse(status=404)
    try:
        response = FileResponse(selection.swatch_image.open('rb'))
    except FileNotFoundError:
        return HttpResponse(status=404)
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
def get_color_selection_details_api(request):
    selection_id = request.GET.get('selection_id')
    vehicle_id = request.GET.get('vehicle_id')

    from management.services.color_approval import serialize_color_selection

    selection = None
    if selection_id:
        try:
            selection = PatternColorSelection.objects.select_related(
                'vehicle__sub_model__model__brand',
                'inner_existing_color',
                'outer_existing_color',
                'submitted_by'
            ).get(id=selection_id)
        except PatternColorSelection.DoesNotExist:
            return JsonResponse({'status': 'error', 'message': _('Selection not found.')}, status=404)
    elif vehicle_id:
        selection = PatternColorSelection.objects.filter(
            vehicle_id=vehicle_id,
            picked_color__isnull=False,
            picked_color__deleted_at__isnull=True,
        ).select_related(
            'vehicle__sub_model__model__brand',
            'inner_existing_color',
            'outer_existing_color',
            'submitted_by'
        ).order_by('-created_at').first()

    if not selection:
        return JsonResponse({
            'status': 'success',
            'selection': None,
        })

    return JsonResponse({
        'status': 'success',
        'selection': serialize_color_selection(selection, request.user),
    })


@login_required
@require_POST
def submit_color_decision_api(request):
    decision_id = request.POST.get('decision_id')
    decision_choice = request.POST.get('decision')
    remarks = request.POST.get('remarks', '')

    if not decision_id:
        return JsonResponse({'status': 'error', 'message': _('Decision ID is required.')}, status=400)

    from management.services.color_approval import submit_color_decision, serialize_color_selection

    try:
        decision = submit_color_decision(
            user=request.user,
            decision_id=decision_id,
            decision_choice=decision_choice,
            remarks=remarks,
        )
        return JsonResponse({
            'status': 'success',
            'selection': serialize_color_selection(decision.selection, request.user),
        })
    except ValidationError as e:
        msg = e.message if hasattr(e, 'message') else '; '.join(e.messages) if hasattr(e, 'messages') else str(e)
        return JsonResponse({'status': 'error', 'message': msg}, status=400)
    except PermissionDenied as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=403)
    except Exception as e:
        logger.exception("Error submitting color decision")
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


@login_required
@require_POST
def upload_vehicle_photo(request, vehicle_id):
    if not request.user.is_superuser:
        return JsonResponse({'status': 'error', 'message': _('Only super users can upload vehicle images.')}, status=403)

    vehicle = get_object_or_404(YearRange, pk=vehicle_id)
    photo_file = request.FILES.get('photo')
    if not photo_file:
        return JsonResponse({'status': 'error', 'message': _('No image file was provided.')}, status=400)

    if photo_file.size > 10 * 1024 * 1024:
        return JsonResponse({'status': 'error', 'message': _('Image size exceeds 10 MB limit.')}, status=400)

    vehicle.photo = photo_file
    vehicle.save(update_fields=['photo'])

    return JsonResponse({
        'status': 'success',
        'message': _('Vehicle image uploaded successfully.'),
        'photo_url': vehicle.photo.url if vehicle.photo else '',
    })


@login_required
def pattern_chat_list_api(request, vehicle_id):
    if not activity_granted(request.user, 'design.chat_view'):
        return JsonResponse({'status': 'error', 'message': _('Access denied.')}, status=403)
    pattern = get_object_or_404(YearRange, pk=vehicle_id)
    after_id = request.GET.get('after_id')
    from management.services.pattern_chat import list_pattern_chat_messages
    try:
        messages = list_pattern_chat_messages(pattern, request.user, after_id=after_id)
        return JsonResponse({'status': 'success', 'success': True, 'messages': messages})
    except PermissionDenied as exc:
        return JsonResponse({'status': 'error', 'success': False, 'message': str(exc)}, status=403)


@login_required
@require_POST
def pattern_chat_send_text_api(request, vehicle_id):
    if not (activity_granted(request.user, 'design.chat_view') and activity_granted(request.user, 'design.chat_send_text')):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    pattern = get_object_or_404(YearRange, pk=vehicle_id)
    text = ''
    if request.content_type == 'application/json':
        try:
            body = json.loads(request.body.decode('utf-8'))
            text = body.get('message', '')
        except Exception:
            return JsonResponse({'status': 'error', 'message': _('Invalid JSON.')}, status=400)
    else:
        text = request.POST.get('message', '')
    from management.services.pattern_chat import send_pattern_text
    try:
        serialized = send_pattern_text(pattern, request.user, text)
        return JsonResponse({'status': 'success', 'success': True, 'message': serialized})
    except (ValidationError, PermissionDenied) as exc:
        msg = exc.message if hasattr(exc, 'message') else str(exc)
        return JsonResponse({'status': 'error', 'message': msg}, status=400)
    except Exception:
        logger.exception('Failed to send pattern chat message')
        return JsonResponse({'status': 'error', 'message': _('Failed to send message.')}, status=500)


@login_required
@require_POST
def pattern_chat_send_voice_api(request, vehicle_id):
    if not (activity_granted(request.user, 'design.chat_view') and activity_granted(request.user, 'design.chat_send_voice')):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    pattern = get_object_or_404(YearRange, pk=vehicle_id)
    audio = request.FILES.get('voice_note') or request.FILES.get('audio') or request.FILES.get('voice_file')
    from management.services.pattern_chat import send_pattern_voice
    try:
        serialized = send_pattern_voice(pattern, request.user, audio)
        return JsonResponse({'status': 'success', 'success': True, 'message': serialized})
    except (ValidationError, PermissionDenied) as exc:
        msg = exc.message if hasattr(exc, 'message') else str(exc)
        return JsonResponse({'status': 'error', 'message': msg}, status=400)
    except Exception:
        logger.exception('Failed to send pattern voice message')
        return JsonResponse({'status': 'error', 'message': _('Failed to send voice message.')}, status=500)


@login_required
@require_POST
def pattern_chat_edit_api(request, message_id):
    if not (activity_granted(request.user, 'design.chat_view') and activity_granted(request.user, 'design.chat_send_text')):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    text = ''
    if request.content_type == 'application/json':
        try:
            body = json.loads(request.body.decode('utf-8'))
            text = body.get('message', '')
        except Exception:
            return JsonResponse({'status': 'error', 'message': _('Invalid JSON.')}, status=400)
    else:
        text = request.POST.get('message', '')
    from management.services.pattern_chat import edit_pattern_text
    try:
        serialized = edit_pattern_text(message_id, request.user, text)
        return JsonResponse({'status': 'success', 'success': True, 'message': serialized})
    except (ValidationError, PermissionDenied) as exc:
        msg = exc.message if hasattr(exc, 'message') else str(exc)
        return JsonResponse({'status': 'error', 'message': msg}, status=400)
    except Exception:
        logger.exception('Failed to edit pattern chat message')
        return JsonResponse({'status': 'error', 'message': _('Failed to edit message.')}, status=500)


@login_required
@require_POST
def pattern_chat_delete_api(request, message_id):
    if not activity_granted(request.user, 'design.chat_view'):
        return JsonResponse({'status': 'error', 'message': _('Permission denied.')}, status=403)
    from management.services.pattern_chat import delete_pattern_message
    try:
        serialized = delete_pattern_message(message_id, request.user)
        return JsonResponse({'status': 'success', 'success': True, 'message': serialized})
    except (ValidationError, PermissionDenied) as exc:
        msg = exc.message if hasattr(exc, 'message') else str(exc)
        return JsonResponse({'status': 'error', 'message': msg}, status=400)
    except Exception:
        logger.exception('Failed to delete pattern chat message')
        return JsonResponse({'status': 'error', 'message': _('Failed to delete message.')}, status=500)


@login_required
def pattern_chat_voice_file(request, message_id):
    if not activity_granted(request.user, 'design.chat_view'):
        raise PermissionDenied(_('You cannot access pattern chat.'))
    msg = get_object_or_404(PatternChatMessage.objects.filter(is_deleted=False).exclude(voice_file=''), pk=message_id)
    try:
        content = design_file_storage(msg.voice_file.name).open(msg.voice_file.name, 'rb')
        content.seek(0, 2)
        size = content.tell()
        content.seek(0)
    except FileNotFoundError:
        return HttpResponse('Voice message is unavailable.', status=404)
    except Exception:
        logger.exception('Unable to read pattern chat voice %s', msg.pk)
        return HttpResponse('Voice message is temporarily unavailable.', status=503)

    requested = request.headers.get('Range')
    if requested:
        match = re.fullmatch(r'bytes=(\d*)-(\d*)', requested)
        try:
            if not match or not any(match.groups()):
                raise ValueError
            first, last = match.groups()
            start = int(first) if first else max(0, size - int(last))
            end = min(size - 1, int(last)) if first and last else size - 1
            if start >= size or start > end or (not first and int(last) <= 0):
                raise ValueError
        except ValueError:
            content.close()
            return HttpResponse(status=416, headers={'Content-Range': f'bytes */{size}'})
        content.seek(start)
        response = FileResponse(content, status=206, content_type='audio/wav')
        response['Content-Range'] = f'bytes {start}-{end}/{size}'
        response['Content-Length'] = str(end - start + 1)
    else:
        response = FileResponse(content, content_type='audio/wav')
        response['Content-Length'] = str(size)
    response['Accept-Ranges'] = 'bytes'
    response['Cache-Control'] = 'private, no-cache'
    return response
