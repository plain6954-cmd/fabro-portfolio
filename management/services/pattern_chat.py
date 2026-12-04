"""Services for Pattern-Specific Text and Voice Chat.

Provides persistent, shared pattern conversations across design revisions,
with permission gating, audit logging, and private voice audio attachments.
"""
import logging
import uuid
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from management.models import (
    ActivityLog,
    Notification,
    PatternChatMessage,
    PatternChatMessageAudit,
    PatternDesignImage,
    User,
    WorkflowRoles,
    YearRange,
)
from management.services.activity_permissions import granted, require
from management.services.design_pdfs import design_file_storage
from management.services.design_review_voice import validate_voice_recording
from management.services.push_notifications import send_push_to_user

logger = logging.getLogger(__name__)


def get_sender_role_label(user):
    prof = getattr(user, 'workflow_profile', None)
    if not prof:
        return 'Admin' if user.is_superuser else 'User'
    if user.is_superuser or prof.role == WorkflowRoles.ADMIN:
        return 'Admin'
    if prof.role == WorkflowRoles.APPROVER and prof.approval_role:
        return prof.approval_role
    if prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER:
        return 'Designer'
    return prof.get_role_display() if hasattr(prof, 'get_role_display') else str(prof.role).title()


def serialize_pattern_chat_message(msg, current_user=None):
    is_own = bool(current_user and current_user.is_authenticated and msg.sender_id == current_user.id)
    sender_name = msg.sender.get_full_name() or msg.sender.username
    has_voice = bool(msg.voice_file and not msg.is_deleted)
    voice_url = reverse('pattern_chat_voice_file', args=[msg.pk]) if has_voice else None

    # Text display: if deleted, show placeholder
    if msg.is_deleted:
        display_text = _("This message was deleted")
    else:
        display_text = msg.message or ''

    return {
        'id': msg.id,
        'pattern_id': msg.pattern_id,
        'sender_id': msg.sender_id,
        'sender_name': sender_name,
        'sender_role': get_sender_role_label(msg.sender),
        'is_own': is_own,
        'text': display_text,
        'has_voice': has_voice,
        'voice_url': voice_url,
        'voice_duration_ms': msg.voice_duration_ms if has_voice else None,
        'voice_waveform': msg.voice_waveform if has_voice else [],
        'is_edited': msg.is_edited and not msg.is_deleted,
        'edited_at': timezone.localtime(msg.edited_at).strftime('%b %d, %H:%M') if msg.edited_at else None,
        'is_deleted': msg.is_deleted,
        'deleted_at': timezone.localtime(msg.deleted_at).strftime('%b %d, %H:%M') if msg.deleted_at else None,
        'created_at': timezone.localtime(msg.created_at).strftime('%b %d, %H:%M'),
        'created_at_iso': msg.created_at.isoformat(),
    }


def list_pattern_chat_messages(pattern, user, after_id=None):
    if not user or not user.is_authenticated:
        raise PermissionDenied(_("Authentication required."))
    require(user, 'design.chat_view')

    qs = PatternChatMessage.objects.filter(pattern=pattern).select_related('sender__workflow_profile')
    if after_id and str(after_id).isdigit():
        qs = qs.filter(pk__gt=int(after_id))

    messages = list(qs.order_by('created_at', 'pk')[:200])
    return [serialize_pattern_chat_message(m, user) for m in messages]


def get_pattern_chat_notification_recipients(pattern, sender):
    """
    Returns active users authorized to view this pattern's chat, excluding sender.
    Respects design.chat_view permission and pattern-specific scoping:
    - Country Executive: scoped to pattern's vehicle_country / measurement_country.
    - Freelance 3D Designer: only if they uploaded a design for this pattern.
    - Approver / Admin / Superuser: portal-wide design chat visibility.
    """
    recipients = []
    active_users = User.objects.filter(is_active=True).exclude(pk=sender.pk).select_related('workflow_profile')
    for user in active_users:
        if not granted(user, 'design.chat_view'):
            continue
        prof = getattr(user, 'workflow_profile', None)
        if prof and prof.role == WorkflowRoles.COUNTRY_EXECUTIVE and not user.is_superuser:
            if not prof.country_id or prof.country_id not in (pattern.vehicle_country_id, pattern.measurement_country_id):
                continue
        elif prof and prof.role == WorkflowRoles.FREELANCE_3D_DESIGNER and not user.is_superuser:
            has_upload = PatternDesignImage.objects.filter(
                Q(vehicle=pattern) | Q(folder__vehicle=pattern),
                uploaded_by=user,
                is_deleted=False,
            ).exists()
            if not has_upload:
                continue
        recipients.append(user)
    return recipients


def encode_pattern_chat_msg_id(pk):
    """Encodes a message PK into zero-width characters for metadata tracking."""
    bits = bin(int(pk))[2:]
    return '\u200b' + ''.join('\u200c' if b == '1' else '\u200d' for b in bits) + '\u200b'


def decode_pattern_chat_msg_id(text):
    """Extracts a message PK from encoded zero-width characters."""
    if not text or '\u200b' not in text:
        return None
    try:
        parts = text.split('\u200b')
        for part in parts:
            if part and all(c in ('\u200c', '\u200d') for c in part):
                bits = ''.join('1' if c == '\u200c' else '0' for c in part)
                return int(bits, 2)
    except Exception:
        pass
    return None


def notify_pattern_chat_message(msg):
    """
    Creates in-app notifications and Web Push for a saved Pattern Chat message.
    - Recipients: active users authorized for design.chat_view on this pattern.
    - Excludes sender.
    - Deduplicates per (msg.pk, recipient) so consecutive identical messages are never dropped.
    - Safe retries: partial failures can be retried without duplicate notifications.
    - Web Push failures never affect saved messages or in-app notifications.
    - Privacy safe: previews omit message text or audio details.
    """
    try:
        pattern = msg.pattern
        sender = msg.sender
        sender_name = (sender.get_full_name() or sender.username).strip()
        pattern_id_str = pattern.serial_number or f"S{pattern.pk:04d}"
        is_voice = bool(msg.voice_file)

        # Plain separator ensures no multi-byte mojibake (e.g. Â·)
        title = f"{pattern_id_str} | " + _("Pattern Chat")

        if is_voice:
            action_desc = _("{sender} sent a voice message in Pattern Chat.").format(sender=sender_name)
        else:
            action_desc = _("{sender} sent a message in Pattern Chat.").format(sender=sender_name)

        marker = encode_pattern_chat_msg_id(msg.pk)
        stored_message = f"{action_desc}{marker}"

        latest_image = PatternDesignImage.objects.filter(
            Q(vehicle=pattern) | Q(folder__vehicle=pattern),
            is_reference=False,
            is_deleted=False,
        ).exclude(image='').order_by('-uploaded_at', '-pk').first()

        if latest_image:
            target_url = f"{reverse('design_approval_detail', args=[latest_image.pk])}?comparison=1"
        else:
            target_url = f"{reverse('car_details')}?vehicle_id={pattern.pk}"

        recipients = get_pattern_chat_notification_recipients(pattern, sender)
        all_succeeded = True

        for recipient in recipients:
            cache_key = f"pattern_chat_notif_{msg.pk}_{recipient.pk}"

            # Check if this recipient already received a notification for this specific message PK
            if cache.get(cache_key):
                continue
            if Notification.objects.filter(
                recipient=recipient,
                notification_type='pattern_chat',
                message__contains=marker,
            ).exists():
                cache.set(cache_key, True, timeout=86400 * 7)
                continue

            created = False
            try:
                Notification.objects.create(
                    recipient=recipient,
                    design_image=latest_image,
                    title=title,
                    message=stored_message,
                    notification_type='pattern_chat',
                )
                created = True
                cache.set(cache_key, True, timeout=86400 * 7)
            except Exception as exc:
                all_succeeded = False
                logger.warning("Could not create in-app notification for pattern chat %s to %s: %s", msg.pk, recipient.pk, exc)

            if created:
                try:
                    send_push_to_user(
                        user=recipient,
                        title=action_desc,
                        body=_("Pattern: {pattern}").format(pattern=pattern_id_str),
                        url=target_url,
                        tag=f"pattern-chat-{pattern.pk}-{msg.pk}",
                    )
                except Exception as exc:
                    logger.warning("Could not send Web Push for pattern chat %s to %s: %s", msg.pk, recipient.pk, exc)

        if all_succeeded and recipients:
            cache.set(f"pattern_chat_batch_done_{msg.pk}", True, timeout=86400 * 7)

    except Exception as exc:
        logger.exception("Error in notify_pattern_chat_message for message %s: %s", getattr(msg, 'pk', None), exc)


def send_pattern_text(pattern, user, text):
    if not user or not user.is_authenticated:
        raise PermissionDenied(_("Authentication required."))
    require(user, 'design.chat_view', 'design.chat_send_text')

    clean_text = (text or '').strip()
    if not clean_text:
        raise ValidationError(_("Message text cannot be empty."))
    if len(clean_text) > 5000:
        raise ValidationError(_("Message is too long (maximum 5000 characters)."))

    with transaction.atomic():
        msg = PatternChatMessage.objects.create(
            pattern=pattern,
            sender=user,
            message=clean_text,
        )
        ActivityLog.objects.create(
            user=user,
            action="pattern_chat_sent",
            object_type="Pattern Chat",
            object_name=f"Pattern {pattern.serial_number or pattern.pk} Message {msg.pk}",
        )
        transaction.on_commit(lambda: notify_pattern_chat_message(msg))
    return serialize_pattern_chat_message(msg, user)


def send_pattern_voice(pattern, user, upload):
    if not user or not user.is_authenticated:
        raise PermissionDenied(_("Authentication required."))
    require(user, 'design.chat_view', 'design.chat_send_voice')

    if not upload:
        raise ValidationError(_("Voice audio recording is required."))

    content, duration_ms, waveform = validate_voice_recording(upload)
    file_name = f"private_pattern_chat_voice/{uuid.uuid4().hex}.wav"
    storage = design_file_storage(file_name)
    saved_path = storage.save(file_name, ContentFile(content))

    with transaction.atomic():
        msg = PatternChatMessage.objects.create(
            pattern=pattern,
            sender=user,
            voice_file=saved_path,
            voice_duration_ms=duration_ms,
            voice_waveform=waveform,
        )
        ActivityLog.objects.create(
            user=user,
            action="pattern_chat_voice_sent",
            object_type="Pattern Chat",
            object_name=f"Pattern {pattern.serial_number or pattern.pk} Voice Message {msg.pk}",
        )
        transaction.on_commit(lambda: notify_pattern_chat_message(msg))
    return serialize_pattern_chat_message(msg, user)


def edit_pattern_text(message_id, user, new_text):
    if not user or not user.is_authenticated:
        raise PermissionDenied(_("Authentication required."))
    require(user, 'design.chat_view', 'design.chat_send_text')

    clean_text = (new_text or '').strip()
    if not clean_text:
        raise ValidationError(_("Message text cannot be empty."))
    if len(clean_text) > 5000:
        raise ValidationError(_("Message is too long (maximum 5000 characters)."))

    with transaction.atomic():
        msg = PatternChatMessage.objects.select_for_update().get(pk=message_id)
        if msg.sender_id != user.id:
            raise PermissionDenied(_("You can only edit your own messages."))
        if msg.is_deleted:
            raise ValidationError(_("A deleted message cannot be edited."))
        if msg.voice_file and not msg.message:
            raise ValidationError(_("Voice messages cannot be edited."))

        prev_text = msg.message
        msg.message = clean_text
        msg.is_edited = True
        msg.edited_at = timezone.now()
        msg.save(update_fields=['message', 'is_edited', 'edited_at'])

        PatternChatMessageAudit.objects.create(
            message=msg,
            action='edited',
            previous_text=prev_text,
            new_text=clean_text,
            user=user,
        )
        ActivityLog.objects.create(
            user=user,
            action="pattern_chat_edited",
            object_type="Pattern Chat",
            object_name=f"Pattern {msg.pattern.serial_number or msg.pattern_id} Message {msg.pk}",
        )
    return serialize_pattern_chat_message(msg, user)


def delete_pattern_message(message_id, user):
    if not user or not user.is_authenticated:
        raise PermissionDenied(_("Authentication required."))
    require(user, 'design.chat_view')

    with transaction.atomic():
        msg = PatternChatMessage.objects.select_for_update().get(pk=message_id)
        if msg.sender_id != user.id and not (user.is_superuser or (getattr(user, 'workflow_profile', None) and user.workflow_profile.role == WorkflowRoles.ADMIN)):
            raise PermissionDenied(_("You can only delete your own messages."))
        if msg.is_deleted:
            return serialize_pattern_chat_message(msg, user)

        prev_text = msg.message or ('[Voice Note]' if msg.voice_file else '')
        msg.is_deleted = True
        msg.deleted_at = timezone.now()
        msg.save(update_fields=['is_deleted', 'deleted_at'])

        PatternChatMessageAudit.objects.create(
            message=msg,
            action='deleted',
            previous_text=prev_text,
            new_text='',
            user=user,
        )
        ActivityLog.objects.create(
            user=user,
            action="pattern_chat_deleted",
            object_type="Pattern Chat",
            object_name=f"Pattern {msg.pattern.serial_number or msg.pattern_id} Message {msg.pk}",
        )
    return serialize_pattern_chat_message(msg, user)
