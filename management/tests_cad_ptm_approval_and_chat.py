"""Unit and integration tests for parallel CAD + PTM approvals and pattern-specific chat."""
import io
import json
import wave
import tempfile
from pathlib import Path
from django.test import override_settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from management.models import (
    ApprovalRoles,
    Brand,
    MasterSetting,
    Model,
    Notification,
    PatternChatMessage,
    PatternChatMessageAudit,
    PatternDesignApproval,
    PatternDesignImage,
    SubModel,
    UserProfile,
    WorkflowRoles,
    YearRange,
)
from management.services.activity_permissions import granted
from management.services.design_approvals import (
    record_design_review_decision,
    submit_design_for_approval,
)
from management.services.pattern_chat import (
    delete_pattern_message,
    edit_pattern_text,
    get_pattern_chat_notification_recipients,
    list_pattern_chat_messages,
    notify_pattern_chat_message,
    send_pattern_text,
    send_pattern_voice,
)


@override_settings(USE_S3_STORAGE=False)
class CadPtmApprovalAndChatTests(TransactionTestCase):
    def setUp(self):
        self._test_media = tempfile.TemporaryDirectory()
        self.addCleanup(self._test_media.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=Path(self._test_media.name) / 'media')
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)
        # Create users and configure their profiles
        self.designer = User.objects.create_user(username='test_designer', password='password')
        p = self.designer.workflow_profile
        p.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        p.save()

        self.cad_user = User.objects.create_user(username='test_cad', password='password')
        p = self.cad_user.workflow_profile
        p.role = WorkflowRoles.APPROVER
        p.approval_role = ApprovalRoles.CAD
        p.save()

        self.ptm_user = User.objects.create_user(username='test_ptm', password='password')
        p = self.ptm_user.workflow_profile
        p.role = WorkflowRoles.APPROVER
        p.approval_role = ApprovalRoles.PTM
        p.save()

        self.ed_user = User.objects.create_user(username='test_ed', password='password')
        p = self.ed_user.workflow_profile
        p.role = WorkflowRoles.APPROVER
        p.approval_role = ApprovalRoles.ED
        p.save()

        self.md_user = User.objects.create_user(username='test_md', password='password')
        p = self.md_user.workflow_profile
        p.role = WorkflowRoles.APPROVER
        p.approval_role = ApprovalRoles.MD
        p.save()

        self.admin_user = User.objects.create_superuser(username='test_admin', password='password', email='admin@test.com')
        p = self.admin_user.workflow_profile
        p.role = WorkflowRoles.ADMIN
        p.save()

        for u in (self.designer, self.cad_user, self.ptm_user, self.ed_user, self.md_user, self.admin_user):
            u.refresh_from_db()

        # Vehicle hierarchy
        self.brand = Brand.objects.create(name='Fabro Brand')
        self.model = Model.objects.create(brand=self.brand, name='Model X')
        self.submodel = SubModel.objects.create(model=self.model, name='Standard')
        self.vehicle = YearRange.objects.create(
            sub_model=self.submodel,
            year_start=2024,
            year_end=2026,
            layout_code='PAT-TEST-01',
            serial_number='PAT-26010001',
        )

        # Design image
        self.design_image = PatternDesignImage.objects.create(
            vehicle=self.vehicle,
            uploaded_by=self.designer,
            title='Seat Pattern 3D Layout',
            image='pattern_designs/test_seat.png',
        )

    def test_submission_initializes_cad_and_ptm_stages_retiring_ed_md(self):
        approval = submit_design_for_approval(self.design_image, self.designer)
        self.assertEqual(approval.status, 'pending')
        self.assertEqual(approval.cad_status, 'pending')
        self.assertEqual(approval.ptm_status, 'pending')
        self.assertEqual(approval.ed_status, 'not_required')
        self.assertEqual(approval.md_status, 'not_required')

    def test_parallel_approval_cad_first_then_ptm(self):
        approval = submit_design_for_approval(self.design_image, self.designer)

        # 1. CAD approves with Minor Change
        appr, img = record_design_review_decision(
            self.design_image, self.cad_user, 'approved',
            comment='CAD looks good', stage='cad', change_type='minor'
        )
        self.assertEqual(appr.cad_status, 'approved')
        self.assertEqual(appr.cad_change_type, 'minor')
        self.assertEqual(appr.cad_reviewer, self.cad_user)
        self.assertEqual(appr.status, 'partially_approved')
        self.assertEqual(img.approval_status, 'pending')

        # 2. PTM approves with Major Change
        appr, img = record_design_review_decision(
            self.design_image, self.ptm_user, 'approved',
            comment='PTM verified template fit', stage='ptm', change_type='major'
        )
        self.assertEqual(appr.ptm_status, 'approved')
        self.assertEqual(appr.ptm_change_type, 'major')
        self.assertEqual(appr.ptm_reviewer, self.ptm_user)
        self.assertEqual(appr.status, 'approved')
        self.assertEqual(img.approval_status, 'approved')

    def test_parallel_approval_ptm_first_then_cad(self):
        approval = submit_design_for_approval(self.design_image, self.designer)

        # 1. PTM approves first
        appr, img = record_design_review_decision(
            self.design_image, self.ptm_user, 'approved',
            comment='PTM approved first', stage='ptm', change_type='minor'
        )
        self.assertEqual(appr.ptm_status, 'approved')
        self.assertEqual(appr.cad_status, 'pending')
        self.assertEqual(appr.status, 'partially_approved')
        self.assertEqual(img.approval_status, 'pending')

        # 2. CAD approves second
        appr, img = record_design_review_decision(
            self.design_image, self.cad_user, 'approved',
            comment='CAD approved second', stage='cad', change_type='minor'
        )
        self.assertEqual(appr.cad_status, 'approved')
        self.assertEqual(appr.status, 'approved')
        self.assertEqual(img.approval_status, 'approved')

    def test_rejection_by_either_reviewer_blocks_full_approval(self):
        submit_design_for_approval(self.design_image, self.designer)

        # CAD approves
        record_design_review_decision(
            self.design_image, self.cad_user, 'approved',
            stage='cad', change_type='minor'
        )
        # PTM rejects
        appr, img = record_design_review_decision(
            self.design_image, self.ptm_user, 'rejected',
            comment='Stitching margin incorrect', stage='ptm', change_type='major'
        )
        self.assertEqual(appr.status, 'rejected')
        self.assertEqual(img.approval_status, 'rejected')
        self.assertIn('Stitching margin incorrect', img.rejection_reason)

    def test_ed_and_md_cannot_review_new_cycles(self):
        submit_design_for_approval(self.design_image, self.designer)

        with self.assertRaises(ValidationError):
            record_design_review_decision(
                self.design_image, self.ed_user, 'approved',
                stage='ed', change_type='minor'
            )

        with self.assertRaises(ValidationError):
            record_design_review_decision(
                self.design_image, self.md_user, 'approved',
                stage='md', change_type='minor'
            )

    def test_designer_cannot_review_own_design(self):
        submit_design_for_approval(self.design_image, self.designer)
        with self.assertRaises(PermissionDenied):
            record_design_review_decision(
                self.design_image, self.designer, 'approved',
                stage='cad', change_type='minor'
            )

    def test_pattern_text_chat_send_list_edit_delete(self):
        # 1. Send text message
        msg1 = send_pattern_text(self.vehicle, self.designer, 'Hello team, updated pattern is ready.')
        self.assertEqual(msg1['text'], 'Hello team, updated pattern is ready.')
        self.assertEqual(msg1['sender_name'], 'test_designer')
        self.assertFalse(msg1['is_edited'])
        self.assertFalse(msg1['is_deleted'])

        # 2. PTM sends text message
        msg2 = send_pattern_text(self.vehicle, self.ptm_user, 'Checking measurements now.')
        self.assertEqual(msg2['sender_role'], 'PTM')

        # 3. List messages
        messages = list_pattern_chat_messages(self.vehicle, self.designer)
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]['id'], msg1['id'])
        self.assertTrue(messages[0]['is_own'])
        self.assertFalse(messages[1]['is_own'])

        # 4. Edit own message
        edited = edit_pattern_text(msg1['id'], self.designer, 'Hello team, updated pattern is ready for review.')
        self.assertEqual(edited['text'], 'Hello team, updated pattern is ready for review.')
        self.assertTrue(edited['is_edited'])

        # Verify audit log was created
        audit = PatternChatMessageAudit.objects.filter(message_id=msg1['id'], action='edited').first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.previous_text, 'Hello team, updated pattern is ready.')
        self.assertEqual(audit.new_text, 'Hello team, updated pattern is ready for review.')

        # 5. Cannot edit another user's message
        with self.assertRaises(PermissionDenied):
            edit_pattern_text(msg2['id'], self.designer, 'Attempted hack')

        # 6. Delete own message
        deleted = delete_pattern_message(msg1['id'], self.designer)
        self.assertTrue(deleted['is_deleted'])
        self.assertEqual(deleted['text'], 'This message was deleted')

        # Verify audit log was created for deletion
        del_audit = PatternChatMessageAudit.objects.filter(message_id=msg1['id'], action='deleted').first()
        self.assertIsNotNone(del_audit)

        # 7. Listing shows deleted placeholder
        listed = list_pattern_chat_messages(self.vehicle, self.ptm_user)
        self.assertEqual(listed[0]['text'], 'This message was deleted')
        self.assertTrue(listed[0]['is_deleted'])

    def test_pattern_voice_chat_send_and_stream(self):
        # Create a valid mono WAV file in memory (0.5 sec)
        buf = io.BytesIO()
        with wave.open(buf, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b'\x00\x00' * 8000)
        buf.seek(0)
        buf.name = 'voice.wav'
        buf.size = len(buf.getvalue())

        # Send voice message
        voice_msg = send_pattern_voice(self.vehicle, self.cad_user, buf)
        self.assertTrue(voice_msg['has_voice'])
        self.assertIsNotNone(voice_msg['voice_url'])
        self.assertGreater(voice_msg['voice_duration_ms'], 0)
        self.assertEqual(len(voice_msg['voice_waveform']), 32)

        # Stream voice message via HTTP client
        client = Client()
        client.force_login(self.designer)
        res = client.get(voice_msg['voice_url'])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'audio/wav')
        self.assertEqual(res['Accept-Ranges'], 'bytes')
        res.close()

    def test_chat_api_endpoints_permissions_and_workflow(self):
        client = Client()
        client.force_login(self.designer)

        # 1. GET chat list
        res = client.get(reverse('pattern_chat_list_api', args=[self.vehicle.id]))
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['messages'], [])

        # 2. POST send text
        res = client.post(
            reverse('pattern_chat_send_text_api', args=[self.vehicle.id]),
            data=json.dumps({'message': 'API test message'}),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        msg_data = res.json()['message']
        self.assertEqual(msg_data['text'], 'API test message')
        msg_id = msg_data['id']

        # 3. POST edit text
        res = client.post(
            reverse('pattern_chat_edit_api', args=[msg_id]),
            data=json.dumps({'message': 'Edited API message'}),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['message']['text'], 'Edited API message')

        # 4. POST delete message
        res = client.post(reverse('pattern_chat_delete_api', args=[msg_id]))
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()['message']['is_deleted'])

    def _make_wav_file(self, duration_sec=1):
        buf = io.BytesIO()
        with wave.open(buf, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b'\x00\x00' * int(16000 * duration_sec))
        buf.seek(0)
        return buf

    def test_voice_chat_api_field_name_voice_note_and_validation(self):
        client = Client()
        client.force_login(self.cad_user)

        # 1. Valid voice upload using 'voice_note' multipart field name (Bug #003 Problem 1)
        wav_buf = self._make_wav_file(duration_sec=1)
        wav_buf.name = 'voice_message.webm'
        res = client.post(
            reverse('pattern_chat_send_voice_api', args=[self.vehicle.id]),
            {'voice_note': wav_buf}
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data.get('success'))
        self.assertEqual(data.get('status'), 'success')
        self.assertTrue(data['message']['has_voice'])
        self.assertIsNotNone(data['message']['voice_url'])

        # 2. Reject audio exceeding 60 seconds (Bug #003 Problem 3)
        long_wav = self._make_wav_file(duration_sec=62)
        long_wav.name = 'voice_message.wav'
        res_long = client.post(
            reverse('pattern_chat_send_voice_api', args=[self.vehicle.id]),
            {'voice_note': long_wav}
        )
        self.assertEqual(res_long.status_code, 400)
        err_data = res_long.json()
        self.assertEqual(err_data['status'], 'error')
        self.assertIn('60 seconds', err_data['message'])

        # 3. Reject missing audio
        res_empty = client.post(
            reverse('pattern_chat_send_voice_api', args=[self.vehicle.id]),
            {}
        )
        self.assertEqual(res_empty.status_code, 400)
        self.assertIn('Voice audio recording is required', res_empty.json()['message'])

        # 4. Reject corrupted / non-audio data
        bad_file = io.BytesIO(b'NOT_A_VALID_AUDIO_HEADER')
        bad_file.name = 'fake.wav'
        res_bad = client.post(
            reverse('pattern_chat_send_voice_api', args=[self.vehicle.id]),
            {'voice_note': bad_file}
        )
        self.assertEqual(res_bad.status_code, 400)
        self.assertIn('error', res_bad.json()['status'])

    def test_pattern_chat_notifications_recipients_scoping_and_deduplication(self):
        from unittest.mock import patch
        Notification.objects.all().delete()

        # Create Country Executive in different country
        country_a = MasterSetting.objects.create(category='Country', name='Country A')
        country_b = MasterSetting.objects.create(category='Country', name='Country B')
        self.vehicle.vehicle_country = country_a
        self.vehicle.save()

        country_exec_other = User.objects.create_user('country_exec_other', password='password')
        p_ce = country_exec_other.workflow_profile
        p_ce.role = WorkflowRoles.COUNTRY_EXECUTIVE
        p_ce.country = country_b
        p_ce.save()

        # Create unauthorized user (permission revoked)
        revoked_user = User.objects.create_user('revoked_chat_user', password='password')
        p_rev = revoked_user.workflow_profile
        p_rev.role = WorkflowRoles.APPROVER
        p_rev.approval_role = ApprovalRoles.OM
        p_rev.activity_permissions = {'design.chat_view': 'deny'}
        p_rev.save()

        # Create inactive user
        inactive_user = User.objects.create_user('inactive_chat_user', password='password', is_active=False)
        p_in = inactive_user.workflow_profile
        p_in.role = WorkflowRoles.APPROVER
        p_in.approval_role = ApprovalRoles.CAD
        p_in.save()

        with patch('management.services.pattern_chat.send_push_to_user') as mock_push:
            # 1. Designer sends text message
            msg = send_pattern_text(self.vehicle, self.designer, 'Hello team, pattern update is ready.')

            # Verify sender is excluded
            self.assertFalse(Notification.objects.filter(recipient=self.designer).exists())

            # Verify inactive, unauthorized, and out-of-scope users are excluded
            self.assertFalse(Notification.objects.filter(recipient=inactive_user).exists())
            self.assertFalse(Notification.objects.filter(recipient=revoked_user).exists())
            self.assertFalse(Notification.objects.filter(recipient=country_exec_other).exists())

            # Verify authorized approvers and admin received notification
            for u in (self.cad_user, self.ptm_user, self.ed_user, self.md_user, self.admin_user):
                notif = Notification.objects.filter(recipient=u, notification_type='pattern_chat').first()
                self.assertIsNotNone(notif, f"Expected notification for {u.username}")
                # Requirement: "[Sender] sent a message in Pattern Chat."
                self.assertIn("sent a message in Pattern Chat", notif.message)
                self.assertIn(self.designer.username, notif.message)
                # Pattern identifier included in title
                self.assertIn(self.vehicle.serial_number, notif.title)
                # Privacy: Message text must NOT be exposed in notification preview
                self.assertNotIn("Hello team, pattern update is ready.", notif.title)
                self.assertNotIn("Hello team, pattern update is ready.", notif.message)

            # 2. Test navigation via open_notification
            sample_notif = Notification.objects.filter(recipient=self.admin_user, notification_type='pattern_chat').first()
            self.assertFalse(sample_notif.is_read)
            client = Client()
            client.force_login(self.admin_user)
            open_res = client.get(reverse('open_notification', args=[sample_notif.pk]))
            self.assertEqual(open_res.status_code, 302)
            self.assertIn('?comparison=1', open_res.url)
            sample_notif.refresh_from_db()
            self.assertTrue(sample_notif.is_read)

            # 3. Voice message notification
            Notification.objects.all().delete()
            wav_file = self._make_wav_file(1)
            wav_file.name = 'voice.wav'
            wav_file.size = len(wav_file.getvalue())
            voice_msg_dict = send_pattern_voice(self.vehicle, self.cad_user, wav_file)

            # Sender (cad_user) excluded
            self.assertFalse(Notification.objects.filter(recipient=self.cad_user).exists())

            # Designer and other approvers receive voice notification
            designer_notif = Notification.objects.filter(recipient=self.designer, notification_type='pattern_chat').first()
            self.assertIsNotNone(designer_notif)
            # Requirement: "[Sender] sent a voice message in Pattern Chat."
            self.assertIn("sent a voice message in Pattern Chat", designer_notif.message)
            self.assertIn(self.cad_user.username, designer_notif.message)
            self.assertIn(self.vehicle.serial_number, designer_notif.title)

            # 4. Duplicate prevention test
            msg_obj = PatternChatMessage.objects.get(pk=voice_msg_dict['id'])
            count_before = Notification.objects.count()
            notify_pattern_chat_message(msg_obj)
            count_after = Notification.objects.count()
            self.assertEqual(count_before, count_after, "Duplicate notification must not be created")

            # 5. Editing or deleting message must NOT create notifications
            notif_count_before = Notification.objects.count()
            edit_pattern_text(msg['id'], self.designer, 'Updated text')
            delete_pattern_message(msg['id'], self.designer)
            self.assertEqual(Notification.objects.count(), notif_count_before)

    def test_two_consecutive_identical_messages_generate_independent_notifications(self):
        Notification.objects.all().delete()
        # 1. Send first message
        msg1 = send_pattern_text(self.vehicle, self.designer, "Identical chat content")
        cad_count_1 = Notification.objects.filter(recipient=self.cad_user, notification_type='pattern_chat').count()
        self.assertEqual(cad_count_1, 1)

        # 2. Send second identical message from same sender
        msg2 = send_pattern_text(self.vehicle, self.designer, "Identical chat content")
        self.assertNotEqual(msg1['id'], msg2['id'])
        cad_count_2 = Notification.objects.filter(recipient=self.cad_user, notification_type='pattern_chat').count()
        # Must have exactly 2 notifications (not suppressed by deduplication!)
        self.assertEqual(cad_count_2, 2)

    def test_partial_notification_failure_and_safe_retry(self):
        from unittest.mock import patch
        Notification.objects.all().delete()
        msg_data = send_pattern_text(self.vehicle, self.designer, "Partial failure retry test")
        msg_obj = PatternChatMessage.objects.get(pk=msg_data['id'])

        # Verify initial notification count for all recipients
        initial_count = Notification.objects.filter(notification_type='pattern_chat').count()
        self.assertGreater(initial_count, 0)

        # Retry sending notification for this exact message: must produce 0 duplicate records
        notify_pattern_chat_message(msg_obj)
        self.assertEqual(Notification.objects.filter(notification_type='pattern_chat').count(), initial_count)

        # Simulate partial retry where one recipient had not yet received notification
        new_approver = User.objects.create_user('new_late_approver', password='password')
        p = new_approver.workflow_profile
        p.role = WorkflowRoles.APPROVER
        p.approval_role = ApprovalRoles.CAD
        p.save()

        # Retry should notify only the un-notified user without duplicating existing notifications
        notify_pattern_chat_message(msg_obj)
        new_count = Notification.objects.filter(notification_type='pattern_chat').count()
        self.assertEqual(new_count, initial_count + 1)
        self.assertTrue(Notification.objects.filter(recipient=new_approver, notification_type='pattern_chat').exists())

    def test_notification_navigation_with_and_without_design_image(self):
        from unittest.mock import patch
        Notification.objects.all().delete()
        client = Client()
        client.force_login(self.cad_user)

        # Case 1: Pattern WITH design image
        send_pattern_text(self.vehicle, self.designer, "Message with design image")
        notif_with_img = Notification.objects.filter(recipient=self.cad_user, notification_type='pattern_chat').first()
        self.assertIsNotNone(notif_with_img)
        self.assertIsNotNone(notif_with_img.design_image_id)
        # Verify title does not contain encoding mojibake Â·
        self.assertNotIn("Â", notif_with_img.title)
        self.assertIn("|", notif_with_img.title)

        res_with = client.get(reverse('open_notification', args=[notif_with_img.id]))
        self.assertEqual(res_with.status_code, 302)
        self.assertIn(f"/design-approvals/{self.design_image.pk}/?comparison=1", res_with.url)

        # Case 2: Pattern WITHOUT design image
        Notification.objects.all().delete()
        vehicle_no_img = YearRange.objects.create(
            sub_model=self.submodel,
            year_start=2020,
            year_end=2022,
            layout_code='PAT-NOIMG-01',
            serial_number='PAT-26010099',
        )
        send_pattern_text(vehicle_no_img, self.designer, "Message on pattern without design image")
        notif_no_img = Notification.objects.filter(recipient=self.cad_user, notification_type='pattern_chat').first()
        self.assertIsNotNone(notif_no_img)
        self.assertIsNone(notif_no_img.design_image)
        # Verify title encoding
        self.assertNotIn("Â", notif_no_img.title)
        self.assertIn("|", notif_no_img.title)

        # Clicking notification must open the correct pattern via vehicle_id!
        res_no = client.get(reverse('open_notification', args=[notif_no_img.id]))
        self.assertEqual(res_no.status_code, 302)
        self.assertIn(f"?vehicle_id={vehicle_no_img.pk}", res_no.url)
        self.assertIn(reverse('car_details'), res_no.url)

    def test_pattern_chat_frontend_voice_recorder_contract(self):
        js_path = Path(__file__).parent / 'static' / 'management' / 'js' / 'pattern_chat.js'
        self.assertTrue(js_path.exists())
        code = js_path.read_text(encoding='utf-8')

        # Problem 1: Field name must be 'voice_note'
        self.assertIn("formData.append('voice_note',", code)
        self.assertNotIn("formData.append('voice_file',", code)

        # Problem 2: Microphone cleanup before upload and on cancel/abort
        self.assertIn("releaseMicrophone()", code)
        self.assertIn("cancelVoiceRecording", code)
        self.assertIn("stream.getTracks().forEach", code)

        # Problem 3: Client limit aligned with 60s server limit
        self.assertIn("MAX_VOICE_SECONDS = 60", code)
        self.assertNotIn("recordSeconds >= 300", code)

        # Problem 4: Extension selected based on actual MediaRecorder MIME type
        self.assertIn("filenameForMimeType", code)
        self.assertIn(".m4a", code)
        self.assertIn(".ogg", code)
        self.assertIn(".wav", code)
        self.assertIn(".webm", code)

        # Error display uses backend message
        self.assertIn("data.message || data.error", code)

        # Double-start and double-stop guards
        self.assertIn("if (recordingState !== 'idle') return;", code)
        self.assertIn("if (recordingState !== 'recording') return;", code)

    def test_pattern_chat_bug005_compatibility_contract(self):
        js_path = Path(__file__).parent / 'static' / 'management' / 'js' / 'pattern_chat.js'
        self.assertTrue(js_path.exists())
        code = js_path.read_text(encoding='utf-8')

        # 1. Date separators must use msg.created_at_iso and display DD/MM/YY without Today/Yesterday
        self.assertIn("formatDateDivider(msg.created_at_iso || msg.created_at)", code)
        self.assertNotIn("return 'Today'", code)
        self.assertNotIn("return 'Yesterday'", code)
        self.assertIn("${day}/${month}/${year}", code)

        # 2. Message timestamps must use msg.created_at_iso and format as h:mm AM/PM in local timezone
        self.assertIn("formatMessageTime(msg.created_at_iso)", code)
        self.assertIn("${hours}:${minutes} ${ampm}", code)

        # 3. .bubble-time element must appear at the rightmost end of .bubble-footer, after edit/delete controls
        actions_append_idx = code.find("footer.append(actionsDiv);")
        time_append_idx = code.find("footer.append(timeEl);")
        self.assertNotEqual(actions_append_idx, -1)
        self.assertNotEqual(time_append_idx, -1)
        self.assertLess(actions_append_idx, time_append_idx, "actionsDiv must be appended before timeEl so time is rightmost")

        # 4. Bug #006 additions preserved
        self.assertIn("applyPermissions()", code)
        self.assertIn("updateAccess:", code)
        self.assertIn("destroy:", code)
        self.assertIn("isAllowed('design.chat_view'", code)

        # 5. pattern_chat.css includes Bug #004 focus override
        css_path = Path(__file__).parent / 'static' / 'management' / 'css' / 'pattern_chat.css'
        self.assertTrue(css_path.exists())
        css_code = css_path.read_text(encoding='utf-8')
        self.assertIn(".chat-input-wrapper .chat-textarea:focus", css_code)
        self.assertIn(".chat-input-wrapper .chat-textarea:focus-visible", css_code)
