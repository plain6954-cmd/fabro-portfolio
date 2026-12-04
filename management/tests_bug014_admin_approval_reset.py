"""Comprehensive tests for BUG #014 Administrator Approval Reset Control."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import patch
import wave

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models.deletion import ProtectedError
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from management.models import (
    ActivityLog,
    ActivityRole,
    ApprovalRoles,
    Brand,
    DesignApprovalResetAudit,
    DesignReviewVoiceNote,
    DesignWorkflowTransition,
    Model,
    Notification,
    PatternChatMessage,
    PatternDesignApproval,
    PatternDesignFolder,
    PatternDesignImage,
    SubModel,
    WorkflowRoles,
    YearRange,
)
from management.services.activity_permissions import REGISTRY, deletable, granted, identity, protected_files, role_defaults
from management.services.role_hierarchy import window_keys
from management.services.design_approvals import (
    can_admin_reset_design,
    record_design_review_decision,
    reset_design_review_stage,
    submit_design_for_approval,
)
from management.services.design_review_voice import record_design_review_with_voice
from management.services.design_workflow_transition import _rollback_conflict_reasons, inspect_or_apply_rollback, inspect_or_apply_transition
from management.services.user_control import control_data


def _png_bytes(color='teal'):
    buf = io.BytesIO()
    Image.new('RGB', (48, 36), color).save(buf, 'PNG')
    return buf.getvalue()


def _wav_bytes():
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b'\x01\x00' * 1600)
    return buf.getvalue()


class Bug014AdminApprovalResetTests(TestCase):
    def setUp(self):
        self.media = TemporaryDirectory(prefix='bug014-reset-media-')
        self.addCleanup(self.media.cleanup)
        cfg = override_settings(
            MEDIA_ROOT=self.media.name,
            USE_S3_STORAGE=False,
            USE_SUPABASE_STORAGE=False,
            STORAGES={
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
            },
        )
        cfg.enable()
        self.addCleanup(cfg.disable)
        self.push_patch = patch('management.services.push_notifications.send_push_to_user')
        self.mock_push = self.push_patch.start()
        self.addCleanup(self.push_patch.stop)

        self.designer = self._make_user('r_designer', WorkflowRoles.FREELANCE_3D_DESIGNER)
        self.cad = self._make_user('r_cad', WorkflowRoles.APPROVER, ApprovalRoles.CAD)
        self.cad2 = self._make_user('r_cad2', WorkflowRoles.APPROVER, ApprovalRoles.CAD)
        self.ptm = self._make_user('r_ptm', WorkflowRoles.APPROVER, ApprovalRoles.PTM)
        self.ed = self._make_user('r_ed', WorkflowRoles.APPROVER, ApprovalRoles.ED)
        self.md = self._make_user('r_md', WorkflowRoles.APPROVER, ApprovalRoles.MD)
        self.admin = self._make_user('r_admin', WorkflowRoles.ADMIN)
        self.superuser = self._make_user('r_super', WorkflowRoles.ADMIN, is_superuser=True)
        self.viewer = self._make_user('r_viewer', WorkflowRoles.FACTORY_VIEWER)
        self.country_exec = self._make_user('r_ce', WorkflowRoles.COUNTRY_EXECUTIVE)
        self.factory_exec = self._make_user('r_fe', WorkflowRoles.FACTORY_EXECUTIVE)

        brand = Brand.objects.create(name='Reset Brand')
        model = Model.objects.create(brand=brand, name='Reset Model')
        sub = SubModel.objects.create(model=model, name='Base')
        self.vehicle = YearRange.objects.create(
            sub_model=sub, year_start=2025, year_end=2026,
            serial_number='PAT-RST-01', layout_code='RST-01',
        )
        self.folder = PatternDesignFolder.objects.create(vehicle=self.vehicle, name='Main', created_by=self.designer)

    @staticmethod
    def _make_user(username, role, approval_role='', is_superuser=False, is_active=True):
        user = User.objects.create_user(
            username=username, password='pw',
            is_superuser=is_superuser, is_staff=is_superuser, is_active=is_active,
        )
        profile = user.workflow_profile
        profile.role = role
        profile.approval_role = approval_role
        profile.save()
        return user

    def _create_design(self, uploader=None, title='SeatCover.png'):
        uploader = uploader or self.designer
        img = PatternDesignImage(
            vehicle=self.vehicle,
            folder=self.folder,
            uploaded_by=uploader,
            title=title,
            approval_status='pending',
            file_size=64,
        )
        img.image.save(title, ContentFile(_png_bytes()))
        appr = submit_design_for_approval(img, uploader)
        return img, appr

    def _login_client(self, user):
        client = Client()
        client.force_login(user)
        return client

    def test_authorization_admin_and_superuser_only_denies_md_reviewers_and_custom_roles(self):
        img, _appr = self._create_design()
        record_design_review_decision(img, self.cad, 'approved', 'CAD ok', change_type='minor')
        Notification.objects.all().delete()
        self.mock_push.reset_mock()

        self.assertTrue(can_admin_reset_design(self.superuser, img))
        self.assertTrue(can_admin_reset_design(self.admin, img))
        self.assertFalse(can_admin_reset_design(self.md, img))
        self.assertFalse(can_admin_reset_design(self.ed, img))
        self.assertFalse(can_admin_reset_design(self.cad, img))
        self.assertFalse(can_admin_reset_design(self.ptm, img))
        self.assertFalse(can_admin_reset_design(self.designer, img))
        self.assertFalse(can_admin_reset_design(self.viewer, img))
        self.assertFalse(can_admin_reset_design(self.country_exec, img))
        self.assertFalse(can_admin_reset_design(self.factory_exec, img))

        # Newly created dynamic admin user works without hardcoded username checks
        dyn_admin = self._make_user('brand_new_admin_xyz', WorkflowRoles.ADMIN)
        self.assertTrue(can_admin_reset_design(dyn_admin, img))

        # Inactive admin or custom activity role granting design_approval.reset still denied
        inactive_admin = self._make_user('dead_admin', WorkflowRoles.ADMIN, is_active=False)
        self.assertFalse(can_admin_reset_design(inactive_admin, img))

        custom_role = ActivityRole.objects.create(
            name='Fake Reset Role', short_name='FRR',
            permissions={'design_approval.view': True, 'design_approval.reset': True},
        )
        custom_user = self._make_user('custom_u', WorkflowRoles.APPROVER, ApprovalRoles.CAD)
        custom_user.workflow_profile.activity_role = custom_role
        custom_user.workflow_profile.save()
        self.assertFalse(can_admin_reset_design(custom_user, img))

        url = reverse('reset_design_stage_api', args=[img.pk])
        detail_url = reverse('design_approval_detail', args=[img.pk])
        for denied_user in (self.md, self.ed, self.cad, self.ptm, self.designer, self.viewer, custom_user):
            client = self._login_client(denied_user)
            resp_api = client.post(url, json.dumps({'stage': 'cad'}), content_type='application/json')
            self.assertEqual(resp_api.status_code, 403, f'{denied_user.username} should get 403 from reset API')
            resp_post = client.post(detail_url, {'action': 'reset_stage', 'stage': 'cad'})
            self.assertEqual(resp_post.status_code, 403, f'{denied_user.username} should get 403 from detail POST')
            with self.assertRaises(PermissionDenied):
                reset_design_review_stage(img, denied_user, 'cad')

        # Explicitly revoking design_approval.reset override blocks an Admin
        dyn_admin.workflow_profile.activity_permissions = {'design_approval.reset': 'deny'}
        dyn_admin.workflow_profile.save()
        dyn_admin = User.objects.get(pk=dyn_admin.pk)
        self.assertFalse(can_admin_reset_design(dyn_admin, img))
        dyn_client = self._login_client(dyn_admin)
        self.assertEqual(
            dyn_client.post(url, json.dumps({'stage': 'cad'}), content_type='application/json').status_code,
            403,
        )
        self.assertEqual(DesignApprovalResetAudit.objects.count(), 0)

    def test_admin_can_reset_another_reviewer_on_admin_uploaded_design(self):
        img, appr = self._create_design(uploader=self.admin, title='AdminUpload.png')
        # CAD and PTM are NOT the uploader; Admin IS the uploader.
        record_design_review_decision(img, self.cad, 'approved', 'Looks good', change_type='minor')
        record_design_review_decision(img, self.ptm, 'approved', 'Fitment good', change_type='major')
        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'approved')

        self.assertTrue(can_admin_reset_design(self.admin, img))
        appr, img, audit = reset_design_review_stage(img, self.admin, 'ptm', reason='Recheck mirror seam')
        self.assertEqual(appr.ptm_status, 'pending')
        self.assertEqual(appr.cad_status, 'approved')
        self.assertEqual(appr.status, 'partially_approved')
        self.assertEqual(img.approval_status, 'pending')
        self.assertEqual(audit.reset_by, self.admin)
        self.assertEqual(audit.previous_reviewer, self.ptm)

    def test_state_transitions_and_other_stage_preservation_across_all_cases(self):
        # 1. Full CAD/PTM approved -> reset CAD -> partially_approved; PTM preserved
        img1, appr1 = self._create_design(title='T1.png')
        record_design_review_decision(img1, self.cad, 'approved', 'CAD note 1', change_type='major')
        record_design_review_decision(img1, self.ptm, 'approved', 'PTM note 1', change_type='minor')
        appr1.refresh_from_db()
        ptm_ts = appr1.ptm_decided_at
        appr1, img1, _ = reset_design_review_stage(img1, self.admin, 'cad', reason='Re-measure')
        self.assertEqual((appr1.cad_status, appr1.ptm_status, appr1.status, img1.approval_status), ('pending', 'approved', 'partially_approved', 'pending'))
        self.assertEqual((appr1.ptm_reviewer_id, appr1.ptm_comment, appr1.ptm_change_type, appr1.ptm_decided_at), (self.ptm.id, 'PTM note 1', 'minor', ptm_ts))
        self.assertIsNone(img1.approved_by)
        self.assertIsNone(img1.approved_at)

        # 2. Full CAD/PTM approved -> reset PTM -> partially_approved; CAD preserved
        record_design_review_decision(img1, self.cad, 'approved', 'CAD re-ok', change_type='minor')
        appr1.refresh_from_db()
        cad_ts = appr1.cad_decided_at
        appr1, img1, _ = reset_design_review_stage(img1, self.superuser, 'ptm', reason='')
        self.assertEqual((appr1.cad_status, appr1.ptm_status, appr1.status, img1.approval_status), ('approved', 'pending', 'partially_approved', 'pending'))
        self.assertEqual((appr1.cad_reviewer_id, appr1.cad_comment, appr1.cad_decided_at), (self.cad.id, 'CAD re-ok', cad_ts))

        # 3. Partial (cad=approved, ptm=pending) -> reset CAD -> pending
        appr1, img1, _ = reset_design_review_stage(img1, self.admin, 'cad')
        self.assertEqual((appr1.cad_status, appr1.ptm_status, appr1.status, img1.approval_status), ('pending', 'pending', 'pending', 'pending'))

        # 4. Single reject (cad=rejected, ptm=pending) -> reset CAD -> pending & rejection cleared
        record_design_review_decision(img1, self.cad, 'rejected', 'Wrong cut line', change_type='major')
        img1.refresh_from_db()
        self.assertEqual(img1.approval_status, 'rejected')
        appr1, img1, _ = reset_design_review_stage(img1, self.admin, 'cad')
        self.assertEqual((appr1.cad_status, appr1.status, img1.approval_status, img1.rejected_by, img1.rejected_at, img1.rejection_reason),
                         ('pending', 'pending', 'pending', None, None, ''))

        # 5. Dual reject -> reset CAD preserves PTM rejection; then reset PTM clears to pending
        record_design_review_decision(img1, self.cad, 'rejected', 'CAD err', change_type='major')
        record_design_review_decision(img1, self.ptm, 'rejected', 'PTM err', change_type='minor')
        appr1.refresh_from_db()
        ptm_rej_ts = appr1.ptm_decided_at
        appr1, img1, _ = reset_design_review_stage(img1, self.admin, 'cad')
        self.assertEqual((appr1.cad_status, appr1.ptm_status, appr1.status, img1.approval_status), ('pending', 'rejected', 'rejected', 'rejected'))
        self.assertEqual((img1.rejected_by_id, img1.rejected_at, img1.rejection_reason), (self.ptm.id, ptm_rej_ts, 'PTM err'))
        appr1, img1, _ = reset_design_review_stage(img1, self.admin, 'ptm')
        self.assertEqual((appr1.cad_status, appr1.ptm_status, appr1.status, img1.approval_status, img1.rejected_by), ('pending', 'pending', 'pending', 'pending', None))

        # 6. Approved + Rejected -> reset rejected PTM -> partially_approved
        record_design_review_decision(img1, self.cad, 'approved', 'CAD fine', change_type='minor')
        record_design_review_decision(img1, self.ptm, 'rejected', 'PTM oops', change_type='major')
        appr1, img1, _ = reset_design_review_stage(img1, self.admin, 'ptm')
        self.assertEqual((appr1.cad_status, appr1.ptm_status, appr1.status, img1.approval_status), ('approved', 'pending', 'partially_approved', 'pending'))

    def test_historical_legacy_ed_md_cycle_keeps_original_workflow_and_resets_ed_md(self):
        img = PatternDesignImage(vehicle=self.vehicle, folder=self.folder, uploaded_by=self.designer, title='Legacy.png', approval_status='approved', file_size=64)
        img.image.save('Legacy.png', ContentFile(_png_bytes()))
        now = timezone.now()
        appr = PatternDesignApproval.objects.create(
            design_image=img, designer=self.designer, cycle=1, status='approved',
            cad_status='approved', cad_reviewer=self.cad, cad_decided_at=now, cad_comment='L-CAD', cad_change_type='minor',
            ptm_status='not_required',
            ed_status='approved', ed_reviewer=self.ed, ed_decided_at=now, ed_comment='L-ED', ed_change_type='minor',
            md_status='approved', md_reviewer=self.md, md_decided_at=now, md_comment='L-MD', md_change_type='major',
        )
        img.approved_by = self.md
        img.approved_at = now
        img.save()

        # ED can be reset while keeping ptm_status='not_required', CAD and MD untouched
        appr, img, audit = reset_design_review_stage(img, self.admin, 'ed', reason='Historical ED audit')
        self.assertEqual((appr.cad_status, appr.ptm_status, appr.ed_status, appr.md_status), ('approved', 'not_required', 'pending', 'approved'))
        self.assertEqual((appr.status, img.approval_status), ('partially_approved', 'pending'))
        self.assertEqual(audit.stage, 'ED')
        self.assertEqual(audit.previous_comment, 'L-ED')

        # Re-approving ED restores full approval on legacy CAD/ED/MD
        record_design_review_decision(img, self.ed, 'approved', 'Re-approved ED', change_type='minor')
        appr.refresh_from_db(); img.refresh_from_db()
        self.assertEqual((appr.status, img.approval_status), ('approved', 'approved'))

        # MD can be reset too
        appr, img, audit_md = reset_design_review_stage(img, self.admin, 'md', reason='Reset MD')
        self.assertEqual((appr.md_status, appr.ptm_status, appr.status, img.approval_status), ('pending', 'not_required', 'partially_approved', 'pending'))
        self.assertEqual(audit_md.stage, 'MD')

        # Attempting to reset PTM on a not_required legacy cycle raises ValidationError
        with self.assertRaises(ValidationError):
            reset_design_review_stage(img, self.admin, 'ptm')

    def test_post_phase_b_transition_reset_preserves_transition_and_flags_rollback_conflict(self):
        img = PatternDesignImage(
            vehicle=self.vehicle, folder=self.folder, uploaded_by=self.designer, title='PhaseB.png',
            approval_status='rejected', rejected_by=self.md, rejected_at=timezone.now(), rejection_reason='Old MD rej', file_size=64,
        )
        img.image.save('PhaseB.png', ContentFile(_png_bytes()))
        now = img.rejected_at
        appr = PatternDesignApproval.objects.create(
            design_image=img, designer=self.designer, cycle=1, status='rejected',
            cad_status='approved', cad_reviewer=self.cad, cad_decided_at=now, cad_comment='Keep CAD', cad_change_type='minor',
            ptm_status='not_required',
            ed_status='pending', md_status='rejected', md_reviewer=self.md,
            md_decided_at=now, md_comment='Old MD rej', md_change_type='major',
        )
        with TemporaryDirectory() as backup_dir:
            backup_path = Path(backup_dir) / 'pb_reset.json'
            inspect_or_apply_transition(apply=True, backup_file=backup_path)
            appr.refresh_from_db()
            tr = appr.active_transition
            self.assertIsNotNone(tr)
            appr, img, audit = reset_design_review_stage(img, self.admin, 'cad', reason='Re-check CAD post transition')
            self.assertEqual((appr.cad_status, appr.ptm_status, appr.ed_status, appr.md_status), ('pending', 'pending', 'not_required', 'not_required'))
            self.assertEqual(DesignWorkflowTransition.objects.filter(pk=tr.pk).count(), 1)
            self.assertIn('admin_approval_reset_post_transition', _rollback_conflict_reasons(tr, appr, img, [], 1))
            rollback_report = inspect_or_apply_rollback(backup_file=backup_path, apply=False)
            self.assertEqual(rollback_report['conflict_count'], 1)
            self.assertIn('admin_approval_reset_post_transition', rollback_report['conflicts'][0]['reasons'])
            self.assertEqual(audit.previous_comment, 'Keep CAD')

    def test_repeated_voice_decide_reset_redecide_archives_voice_notes_and_renders_history(self):
        img, appr = self._create_design(title='VoiceCycle.png')
        # Cycle 1, Decision 1 with voice note
        record_design_review_with_voice(
            img, self.cad, 'approved', 'CAD first remark',
            stage='CAD', change_type='minor',
            voice_note=SimpleUploadedFile('first.wav', _wav_bytes(), content_type='audio/wav'),
        )
        first_note = DesignReviewVoiceNote.objects.get(approval=appr, stage='CAD')

        # Reset 1
        appr, img, audit1 = reset_design_review_stage(img, self.admin, 'cad', reason='Wrong measurement')
        first_note.refresh_from_db()
        self.assertEqual(first_note.archived_by_reset_id, audit1.pk)
        self.assertIsNotNone(first_note.archived_decided_at)
        self.assertEqual(len(audit1.preserved_voice_notes), 1)

        # Cycle 1, Decision 2 with fresh voice note -> partial unique constraint allows new active note!
        record_design_review_with_voice(
            img, self.cad2, 'rejected', 'CAD second remark',
            stage='CAD', change_type='major',
            voice_note=SimpleUploadedFile('second.wav', _wav_bytes(), content_type='audio/wav'),
        )
        second_note = DesignReviewVoiceNote.objects.get(approval=appr, stage='CAD', archived_by_reset__isnull=True)
        self.assertNotEqual(second_note.pk, first_note.pk)

        # Reset 2
        appr, img, audit2 = reset_design_review_stage(img, self.admin, 'cad', reason='Confirm again')
        second_note.refresh_from_db()
        self.assertEqual(second_note.archived_by_reset_id, audit2.pk)

        # Cycle 1, Decision 3 (PTM too)
        record_design_review_decision(img, self.cad, 'approved', 'CAD third ok', change_type='minor')
        record_design_review_decision(img, self.ptm, 'approved', 'PTM ok', change_type='minor')
        appr.refresh_from_db(); img.refresh_from_db()
        self.assertEqual((appr.cycle, appr.status, img.approval_status), (1, 'approved', 'approved'))
        self.assertEqual(DesignApprovalResetAudit.objects.filter(approval=appr).count(), 2)

        # Manifest + Detail view expose resets cleanly without exposing archived notes in active stage slots
        client = self._login_client(self.admin)
        manifest = client.get(reverse('design_comparison_manifest', args=[img.pk])).json()
        upload_item = manifest['uploads'][0]
        self.assertEqual(len(upload_item['history'][0]['resets']), 2)
        self.assertEqual(upload_item['history'][0]['resets'][0]['previous_comment'], 'CAD first remark')
        self.assertEqual(len(upload_item['history'][0]['resets'][0]['voice_notes']), 1)
        self.assertTrue(upload_item['history'][0]['resets'][0]['voice_notes'][0]['is_reset_archived'])

        # Voice download endpoint preserves playback authorization for archived notes
        self.assertEqual(client.get(reverse('design_review_voice_audio', args=[first_note.pk])).status_code, 200)
        # Protected file deletion guard protects image & archived assets
        self.assertTrue(protected_files(PatternDesignImage.objects.filter(pk=img.pk)).exists())
        self.assertFalse(deletable(img))

    def test_immutability_and_user_deletion_guards(self):
        img, _appr = self._create_design(title='Immut.png')
        record_design_review_decision(img, self.cad, 'approved', 'Locked comment', change_type='minor')
        _appr, _img, audit = reset_design_review_stage(img, self.admin, 'cad', reason='Original audit reason')

        audit.reason = 'Tampered reason'
        with self.assertRaises(PermissionDenied):
            audit.save()
        with self.assertRaises(PermissionDenied):
            DesignApprovalResetAudit.objects.filter(pk=audit.pk).update(reason='Bulk tamper')
        with self.assertRaises(PermissionDenied):
            DesignApprovalResetAudit.objects.filter(pk=audit.pk).delete()
        with self.assertRaises(PermissionDenied):
            audit.delete()
        with connection.cursor() as cursor:
            with self.assertRaises(DatabaseError), transaction.atomic():
                cursor.execute("UPDATE management_designapprovalresetaudit SET reason = 'sql' WHERE id = %s", [audit.pk])
            with self.assertRaises(DatabaseError), transaction.atomic():
                cursor.execute("DELETE FROM management_designapprovalresetaudit WHERE id = %s", [audit.pk])
        audit.refresh_from_db()
        self.assertEqual(audit.reason, 'Original audit reason')

        # Referenced previous_reviewer and reset_by users cannot be deleted
        self.assertFalse(control_data(self.superuser, self.admin)['can_delete_user'])
        self.assertFalse(control_data(self.superuser, self.cad)['can_delete_user'])
        su_client = self._login_client(self.superuser)
        su_client.post(reverse('delete_user'), {'user_id': self.cad.id})
        su_client.post(reverse('delete_user'), {'user_id': self.admin.id})
        self.assertTrue(User.objects.filter(pk=self.cad.id).exists())
        self.assertTrue(User.objects.filter(pk=self.admin.id).exists())

        with self.assertRaises(ProtectedError):
            self.cad.delete()

    def test_stale_state_and_non_eligible_stage_guards(self):
        img, appr = self._create_design(title='Stale.png')
        client = self._login_client(self.admin)
        url = reverse('reset_design_stage_api', args=[img.pk])

        # Pending stage -> 409 Conflict
        resp_pending = client.post(url, json.dumps({'stage': 'cad'}), content_type='application/json')
        self.assertEqual(resp_pending.status_code, 409)

        # Approve CAD
        record_design_review_decision(img, self.cad, 'approved', 'First', change_type='minor')
        appr.refresh_from_db()

        # Wrong expected_cycle -> 409
        self.assertEqual(client.post(url, json.dumps({'stage': 'cad', 'expected_cycle': 99}), content_type='application/json').status_code, 409)
        # Wrong expected_stage_status -> 409
        self.assertEqual(client.post(url, json.dumps({'stage': 'cad', 'expected_stage_status': 'rejected'}), content_type='application/json').status_code, 409)
        # Wrong expected_decided_at -> 409
        wrong_ts = (appr.cad_decided_at - timezone.timedelta(minutes=5)).isoformat()
        self.assertEqual(client.post(url, json.dumps({'stage': 'cad', 'expected_decided_at': wrong_ts}), content_type='application/json').status_code, 409)
        # Skipped_uploader stage cannot be reset -> 400
        appr.ptm_status = PatternDesignApproval.SKIPPED_UPLOADER
        appr.save(update_fields=['ptm_status'])
        self.assertEqual(client.post(url, json.dumps({'stage': 'ptm'}), content_type='application/json').status_code, 400)

    def test_notifications_push_dedup_rollback_safety_and_chat_independence(self):
        img, _appr = self._create_design(title='NotifReset.png')
        PatternChatMessage.objects.create(
            pattern=self.vehicle, sender=self.designer,
            message='Keep this chat message intact!',
        )
        record_design_review_decision(img, self.cad, 'rejected', 'Secret internal dimension note', change_type='major')
        Notification.objects.all().delete()
        self.mock_push.reset_mock()

        with self.captureOnCommitCallbacks(execute=True):
            reset_design_review_stage(img, self.admin, 'cad', reason='Private admin reset reason')

        # Previous reviewer + active CAD reviewer (cad & cad2) + designer notified; admin, ptm, ed, viewer NOT notified
        notified_ids = set(Notification.objects.values_list('recipient_id', flat=True))
        self.assertEqual(notified_ids, {self.cad.id, self.cad2.id, self.designer.id})
        # Deduplication: exactly 1 Notification per user even though self.cad is both previous_reviewer AND active CAD holder
        self.assertEqual(Notification.objects.filter(recipient=self.cad).count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.cad2).count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.designer).count(), 1)

        # Push privacy check: NO reason or previous_comment leaked in Web Push payload; valid destination
        self.assertEqual(self.mock_push.call_count, 3)
        for call in self.mock_push.call_args_list:
            payload = call.kwargs if call.kwargs else {}
            if not payload and len(call.args) >= 2:
                payload = call.args[1]
            blob = json.dumps(payload, default=str)
            self.assertNotIn('Private admin reset reason', blob)
            self.assertNotIn('Secret internal dimension note', blob)
            self.assertIn(f'/design-approvals/{img.pk}/', blob)

        # Pattern Chat untouched
        self.assertEqual(PatternChatMessage.objects.filter(pattern=self.vehicle, message='Keep this chat message intact!').count(), 1)

        # Re-approve CAD & reset again with simulated push failure -> DB changes remain committed!
        record_design_review_decision(img, self.cad, 'approved', 'Fixed', change_type='minor')
        self.mock_push.side_effect = RuntimeError('Push service down')
        with self.captureOnCommitCallbacks(execute=True):
            appr, img, _ = reset_design_review_stage(img, self.admin, 'cad', reason='Push resilience test')
        self.mock_push.side_effect = None
        appr.refresh_from_db()
        self.assertEqual(appr.cad_status, 'pending')

        # DB failure during Notification creation rolls back entire reset atomically!
        record_design_review_decision(img, self.cad, 'approved', 'Re-approved before fail test', change_type='minor')
        pre_audit_count = DesignApprovalResetAudit.objects.count()
        with patch.object(Notification.objects, 'create', side_effect=RuntimeError('DB notif failure')):
            with self.assertRaises(RuntimeError):
                reset_design_review_stage(img, self.admin, 'cad', reason='Should rollback')
        appr.refresh_from_db(); img.refresh_from_db()
        self.assertEqual(appr.cad_status, 'approved')
        self.assertEqual(DesignApprovalResetAudit.objects.count(), pre_audit_count)

    def test_no_undo_buttons_on_3d_status_overview_designer_cards_or_for_non_admins(self):
        img, _appr = self._create_design(title='SurfaceScope.png')
        record_design_review_decision(img, self.cad, 'approved', 'CAD ok', change_type='minor')

        admin_client = self._login_client(self.admin)
        md_client = self._login_client(self.md)
        cad_client = self._login_client(self.cad)

        # Standalone & comparison pages SHOW undo button ONLY to admin
        standalone_admin = admin_client.get(reverse('design_approval_detail', args=[img.pk])).content.decode()
        comp_admin = admin_client.get(reverse('design_approval_detail', args=[img.pk]) + '?workspace=comparison').content.decode()
        self.assertIn('data-reset-stage-btn="cad"', standalone_admin)
        self.assertIn('data-reset-stage-btn="cad"', comp_admin)
        self.assertNotIn('data-reset-stage-btn="ptm"', standalone_admin)
        self.assertNotIn('data-reset-stage-btn="ptm"', comp_admin)

        for non_admin_client in (md_client, cad_client):
            self.assertNotIn('data-reset-stage-btn', non_admin_client.get(reverse('design_approval_detail', args=[img.pk])).content.decode())
            self.assertNotIn('data-reset-stage-btn', non_admin_client.get(reverse('design_approval_detail', args=[img.pk]) + '?workspace=comparison').content.decode())

        # Non-target views MUST NEVER render undo controls even for Admins
        for url in (
            reverse('car_details') + '?subwindow=3d-status',
            reverse('approvals_list') + '?stage=designer&status=all',
            reverse('admin_control_tower'),
            reverse('car_details') + f'?vehicle_id={self.vehicle.pk}',
        ):
            resp = admin_client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            self.assertNotIn('data-reset-stage-btn', resp.content.decode(), f'Unexpected undo button on {url}')
        redirected = admin_client.get(reverse('design_approvals_list'), follow=True)
        self.assertEqual(redirected.status_code, 200)
        self.assertNotIn('data-reset-stage-btn', redirected.content.decode())

    def test_history_permission_revocation_hides_reset_audit_details(self):
        img, _appr = self._create_design(title='Redacted.png')
        record_design_review_decision(img, self.cad, 'approved', 'Secret comment', change_type='minor')
        reset_design_review_stage(img, self.admin, 'cad', reason='Secret reset reason')

        self.admin.workflow_profile.activity_permissions = {'design_approval.history': 'deny'}
        self.admin.workflow_profile.save()
        client = self._login_client(self.admin)
        manifest = client.get(reverse('design_comparison_manifest', args=[img.pk])).json()
        self.assertEqual(manifest['uploads'][0]['history'], [])
        detail_html = client.get(reverse('design_approval_detail', args=[img.pk])).content.decode()
        comp_html = client.get(reverse('design_approval_detail', args=[img.pk]) + '?workspace=comparison').content.decode()
        self.assertNotIn('Secret reset reason', detail_html)
        self.assertNotIn('Secret reset reason', comp_html)
        self.assertNotIn('Secret comment', detail_html)
        # Notice admin still retains undo control for future approved/rejected stages when design_approval.reset isn't denied,
        # while history audit details are redacted.


class Bug014PostgreSQLConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.media = TemporaryDirectory(prefix='bug014-pg-conc-')
        self.addCleanup(self.media.cleanup)
        cfg = override_settings(
            MEDIA_ROOT=self.media.name,
            USE_S3_STORAGE=False,
            USE_SUPABASE_STORAGE=False,
            STORAGES={
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
            },
        )
        cfg.enable()
        self.addCleanup(cfg.disable)
        push_patch = patch('management.services.push_notifications.send_push_to_user')
        push_patch.start()
        self.addCleanup(push_patch.stop)

        self.designer = User.objects.create_user('pg14_designer')
        self.designer.workflow_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        self.designer.workflow_profile.save()
        self.cad = User.objects.create_user('pg14_cad')
        self.cad.workflow_profile.role = WorkflowRoles.APPROVER
        self.cad.workflow_profile.approval_role = ApprovalRoles.CAD
        self.cad.workflow_profile.save()
        self.ptm = User.objects.create_user('pg14_ptm')
        self.ptm.workflow_profile.role = WorkflowRoles.APPROVER
        self.ptm.workflow_profile.approval_role = ApprovalRoles.PTM
        self.ptm.workflow_profile.save()
        self.admin = User.objects.create_user('pg14_admin')
        self.admin.workflow_profile.role = WorkflowRoles.ADMIN
        self.admin.workflow_profile.save()
        self.admin2 = User.objects.create_user('pg14_admin2')
        self.admin2.workflow_profile.role = WorkflowRoles.ADMIN
        self.admin2.workflow_profile.save()

        brand = Brand.objects.create(name='PG14 Brand')
        model = Model.objects.create(brand=brand, name='PG14 Model')
        sub = SubModel.objects.create(model=model, name='Base')
        self.vehicle = YearRange.objects.create(sub_model=sub, year_start=2025, layout_code='PG14-1')
        self.img = PatternDesignImage(vehicle=self.vehicle, uploaded_by=self.designer, title='PG14.png', approval_status='pending', file_size=64)
        self.img.image.save('PG14.png', ContentFile(_png_bytes()))
        submit_design_for_approval(self.img, self.designer)
        record_design_review_decision(self.img, self.cad, 'approved', 'Initial CAD approve', change_type='minor')

    @unittest.skipIf(connection.vendor != 'postgresql', 'Multi-writer row locking concurrency requires PostgreSQL')
    def test_postgresql_concurrent_duplicate_reset_and_parallel_ptm_decision(self):
        barrier = Barrier(3)
        results = {}

        def do_reset(tag, acting_admin):
            connection.close()
            try:
                barrier.wait(timeout=10)
                reset_design_review_stage(self.img, acting_admin, 'cad', reason=f'Race {tag}')
                results[tag] = 'ok'
            except ValueError as exc:
                results[tag] = f'stale:{exc}'
            except Exception as exc:
                results[tag] = f'err:{exc!r}'
            finally:
                connection.close()

        def do_ptm():
            connection.close()
            try:
                barrier.wait(timeout=10)
                record_design_review_decision(self.img, self.ptm, 'approved', 'Parallel PTM', change_type='minor')
                results['ptm'] = 'ok'
            except Exception as exc:
                results['ptm'] = f'err:{exc!r}'
            finally:
                connection.close()

        t1 = Thread(target=do_reset, args=('a1', self.admin))
        t2 = Thread(target=do_reset, args=('a2', self.admin2))
        t3 = Thread(target=do_ptm)
        t1.start(); t2.start(); t3.start()
        t1.join(); t2.join(); t3.join()

        self.assertEqual(results['ptm'], 'ok')
        reset_outcomes = sorted([results['a1'], results['a2']])
        self.assertEqual(reset_outcomes[0], 'ok')
        self.assertTrue(reset_outcomes[1].startswith('stale:'))
        self.assertEqual(DesignApprovalResetAudit.objects.filter(design_image=self.img).count(), 1)
        appr = self.img.latest_approval
        appr.refresh_from_db(); self.img.refresh_from_db()
        self.assertEqual((appr.cad_status, appr.ptm_status, appr.status, self.img.approval_status), ('pending', 'approved', 'partially_approved', 'pending'))

    @unittest.skipIf(connection.vendor != 'postgresql', 'Multi-writer row locking concurrency requires PostgreSQL')
    def test_postgresql_concurrent_reset_vs_same_stage_approval_and_voice_note(self):
        # Replace seeded text-only CAD decision with CAD decision + active voice note
        reset_design_review_stage(self.img, self.admin, 'cad', reason='Setup voice test')
        record_design_review_with_voice(
            self.img, self.cad, 'approved', 'CAD with voice',
            stage='CAD', change_type='minor',
            voice_note=SimpleUploadedFile('cad_conc.wav', _wav_bytes(), content_type='audio/wav'),
        )
        barrier = Barrier(3)
        results = {}

        def run_reset():
            connection.close()
            try:
                barrier.wait(timeout=10)
                reset_design_review_stage(self.img, self.admin, 'cad', reason='Voice race reset')
                results['reset'] = 'ok'
            except Exception as exc:
                results['reset'] = f'err:{exc!r}'
            finally:
                connection.close()

        def run_same_stage_vote():
            connection.close()
            try:
                barrier.wait(timeout=10)
                record_design_review_decision(self.img, self.cad, 'rejected', 'Concurrent CAD vote', change_type='major')
                results['cad_vote'] = 'ok'
            except Exception as exc:
                results['cad_vote'] = f'blocked:{type(exc).__name__}'
            finally:
                connection.close()

        def run_ptm_voice():
            connection.close()
            try:
                barrier.wait(timeout=10)
                record_design_review_with_voice(
                    self.img, self.ptm, 'approved', 'PTM concurrent voice',
                    stage='PTM', change_type='minor',
                    voice_note=SimpleUploadedFile('ptm_conc.wav', _wav_bytes(), content_type='audio/wav'),
                )
                results['ptm_voice'] = 'ok'
            except Exception as exc:
                results['ptm_voice'] = f'err:{exc!r}'
            finally:
                connection.close()

        t1 = Thread(target=run_reset)
        t2 = Thread(target=run_same_stage_vote)
        t3 = Thread(target=run_ptm_voice)
        t1.start(); t2.start(); t3.start()
        t1.join(); t2.join(); t3.join()

        self.assertEqual(results['reset'], 'ok')
        self.assertEqual(results['ptm_voice'], 'ok')
        self.assertTrue(results['cad_vote'] == 'ok' or results['cad_vote'].startswith('blocked:'))
        appr = self.img.latest_approval
        appr.refresh_from_db()
        self.assertEqual(appr.ptm_status, 'approved')
        archived_cad = DesignReviewVoiceNote.objects.filter(approval=appr, stage='CAD', archived_by_reset__isnull=False)
        self.assertEqual(archived_cad.count(), 1)
        active_ptm = DesignReviewVoiceNote.objects.filter(approval=appr, stage='PTM', archived_by_reset__isnull=True)
        self.assertEqual(active_ptm.count(), 1)

    @unittest.skipIf(connection.vendor != 'postgresql', 'Multi-writer row locking concurrency requires PostgreSQL')
    def test_postgresql_concurrent_reset_vs_resubmission_and_deletion_guard(self):
        reset_design_review_stage(self.img, self.admin, 'cad', reason='Setup rejection race')
        record_design_review_decision(self.img, self.cad, 'rejected', 'Rejected for race', change_type='major')
        self.img.refresh_from_db()
        self.assertEqual(self.img.approval_status, 'rejected')

        barrier = Barrier(3)
        results = {}

        def run_reset():
            connection.close()
            try:
                barrier.wait(timeout=10)
                reset_design_review_stage(self.img, self.admin, 'cad', reason='Race against resubmit')
                results['reset'] = 'ok'
            except Exception as exc:
                results['reset'] = f'blocked:{type(exc).__name__}'
            finally:
                connection.close()

        def run_resubmit():
            connection.close()
            try:
                barrier.wait(timeout=10)
                from management.views import _resubmit_design
                _resubmit_design(self.img, self.designer, replacement_file=SimpleUploadedFile('v2.png', _png_bytes('green'), content_type='image/png'))
                results['resubmit'] = 'ok'
            except Exception as exc:
                results['resubmit'] = f'blocked:{type(exc).__name__}'
            finally:
                connection.close()

        def run_delete_guard():
            connection.close()
            try:
                barrier.wait(timeout=10)
                c = Client()
                c.force_login(self.admin)
                resp = c.post(reverse('delete_design_image_api', args=[self.img.pk]))
                results['delete'] = f'status:{resp.status_code}'
            except Exception as exc:
                results['delete'] = f'err:{exc!r}'
            finally:
                connection.close()

        t1 = Thread(target=run_reset)
        t2 = Thread(target=run_resubmit)
        t3 = Thread(target=run_delete_guard)
        t1.start(); t2.start(); t3.start()
        t1.join(); t2.join(); t3.join()

        self.img.refresh_from_db()
        self.assertFalse(self.img.is_deleted)
        self.assertEqual(results['delete'], 'status:403')
        outcomes = {results['reset'], results['resubmit']}
        self.assertIn('ok', outcomes)
        # Never allow both destructive cycle increment and cycle-1 reset to corrupt each other
        self.assertEqual(sum(1 for r in (results['reset'], results['resubmit']) if r == 'ok'), 1)


class Bug014Phase3ReleaseGateTests(Bug014AdminApprovalResetTests):
    """Phase 3 Release Gate: custom-role admin defaults, guard boundaries, and chat independence."""

    def _custom_admin_role(self, name='Custom Admin Role', *, include_reset=False, reset_value=None, windows_override=None, permissions_override=None):
        base_admin = ActivityRole.objects.filter(system_code='admin').first()
        perms = dict(base_admin.permissions) if base_admin else {
            key: (False if key == 'design.delete_uploaded' else True)
            for key in REGISTRY
        }
        perms.pop('design_approval.reset', None)
        if include_reset:
            perms['design_approval.reset'] = bool(reset_value)
        if permissions_override:
            perms.update(permissions_override)
        wins = dict(base_admin.windows) if base_admin else {key: True for key in window_keys()}
        for wkey in window_keys():
            wins.setdefault(wkey, True)
        if windows_override:
            wins.update(windows_override)
        return ActivityRole.objects.create(name=name, short_name='CAR', permissions=perms, windows=wins)

    def test_phase3_custom_activity_role_admin_defaults_boundaries_and_non_regression(self):
        img, _appr = self._create_design(title='CustomRoleGate.png')
        record_design_review_decision(img, self.cad, 'approved', 'CAD ok', change_type='minor')
        record_design_review_decision(img, self.ptm, 'approved', 'PTM ok', change_type='minor')

        # 1. Existing custom ActivityRole omitting design_approval.reset grants reset automatically
        #    to active Superuser and explicit WorkflowRoles.ADMIN without manual opt-in.
        omitted_reset_role = self._custom_admin_role('PreBUG014 Custom Admin', include_reset=False)
        su_custom = self._make_user('p3_su_custom', WorkflowRoles.FACTORY_VIEWER, is_superuser=True)
        su_custom.workflow_profile.activity_role = omitted_reset_role
        su_custom.workflow_profile.save()
        su_custom = User.objects.get(pk=su_custom.pk)

        adm_custom = self._make_user('p3_adm_custom', WorkflowRoles.ADMIN)
        adm_custom.workflow_profile.activity_role = omitted_reset_role
        adm_custom.workflow_profile.save()
        adm_custom = User.objects.get(pk=adm_custom.pk)

        self.assertTrue(granted(su_custom, 'design_approval.reset'))
        self.assertTrue(granted(adm_custom, 'design_approval.reset'))
        self.assertTrue(can_admin_reset_design(su_custom, img))
        self.assertTrue(can_admin_reset_design(adm_custom, img))

        # Unrelated dormant keys are NOT activated and unrelated permissions match role config
        self.assertFalse(granted(su_custom, 'design.delete_uploaded'))
        self.assertFalse(granted(adm_custom, 'design.delete_uploaded'))

        # Saving/updating an Admin with an existing custom ActivityRole omitting design_approval.reset works via Control Panel
        su_client = self._login_client(self.superuser)
        save_resp = su_client.post(reverse('user_control_save'), {
            'user_id': adm_custom.pk, 'username': adm_custom.username, 'email': 'adm_custom@example.com',
            'role': f'activity:{omitted_reset_role.pk}', 'is_active': 'on', 'control_panel': '1',
            'activity_permissions': '{}',
        })
        self.assertEqual(save_resp.status_code, 200, save_resp.content)

        # Authenticated endpoint works for custom-role Admin
        api_url = reverse('reset_design_stage_api', args=[img.pk])
        adm_client = self._login_client(adm_custom)
        res = adm_client.post(api_url, json.dumps({'stage': 'cad', 'reason': 'Custom role admin reset'}), content_type='application/json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['status'], 'success')

        # 2. Shared custom ActivityRole (even with design_approval.reset=True explicitly!) NEVER
        #    grants reset authority to MD, CAD, PTM, ED, Designer, or Factory Viewer.
        shared_role = self._custom_admin_role('Shared Powerful Role', include_reset=True, reset_value=True)
        for non_admin in (self.md, self.cad, self.ptm, self.ed, self.designer, self.viewer):
            non_admin.workflow_profile.activity_role = shared_role
            non_admin.workflow_profile.activity_permissions = {'design_approval.reset': 'allow'}
            non_admin.workflow_profile.save()
            fresh = User.objects.get(pk=non_admin.pk)
            self.assertFalse(granted(fresh, 'design_approval.reset'), fresh.username)
            self.assertFalse(can_admin_reset_design(fresh, img), fresh.username)
            self.assertEqual(self._login_client(fresh).post(api_url, json.dumps({'stage': 'ptm'}), content_type='application/json').status_code, 403)

        # Restore non-admins' profiles cleanly
        for non_admin in (self.md, self.cad, self.ptm, self.ed, self.designer, self.viewer):
            non_admin.workflow_profile.activity_role = None
            non_admin.workflow_profile.activity_permissions = {}
            non_admin.workflow_profile.save()

        # 3. Explicit role denial ('design_approval.reset': False) remains effective on custom-role Admin
        explicit_deny_role = self._custom_admin_role('Explicit Deny Reset', include_reset=True, reset_value=False)
        adm_custom.workflow_profile.activity_role = explicit_deny_role
        adm_custom.workflow_profile.save()
        adm_deny = User.objects.get(pk=adm_custom.pk)
        self.assertFalse(granted(adm_deny, 'design_approval.reset'))
        self.assertEqual(self._login_client(adm_deny).post(api_url, json.dumps({'stage': 'ptm'}), content_type='application/json').status_code, 403)

        # 4. Explicit user override denial remains effective even with omitted custom-role key
        adm_custom.workflow_profile.activity_role = omitted_reset_role
        adm_custom.workflow_profile.activity_permissions = {'design_approval.reset': 'deny'}
        adm_custom.workflow_profile.save()
        adm_user_deny = User.objects.get(pk=adm_custom.pk)
        self.assertFalse(granted(adm_user_deny, 'design_approval.reset'))
        self.assertEqual(self._login_client(adm_user_deny).post(api_url, json.dumps({'stage': 'ptm'}), content_type='application/json').status_code, 403)

        # 5. Disabled parent window ('patterns.design.review': False) blocks reset while keeping other permissions intact
        no_review_window = self._custom_admin_role('No Review Window', include_reset=False, windows_override={'patterns.design.review': False})
        adm_custom.workflow_profile.activity_role = no_review_window
        adm_custom.workflow_profile.activity_permissions = {}
        adm_custom.workflow_profile.save()
        adm_no_win = User.objects.get(pk=adm_custom.pk)
        self.assertFalse(granted(adm_no_win, 'design_approval.reset'))
        self.assertTrue(granted(adm_no_win, 'design.chat_view'))
        self.assertEqual(self._login_client(adm_no_win).post(api_url, json.dumps({'stage': 'ptm'}), content_type='application/json').status_code, 403)

        # 6. Missing dependency ('design_approval.view': False) blocks reset
        no_view_dep = self._custom_admin_role('No View Dep', include_reset=False, permissions_override={'design_approval.view': False})
        adm_custom.workflow_profile.activity_role = no_view_dep
        adm_custom.workflow_profile.save()
        adm_no_dep = User.objects.get(pk=adm_custom.pk)
        self.assertFalse(granted(adm_no_dep, 'design_approval.reset'))
        self.assertEqual(self._login_client(adm_no_dep).post(api_url, json.dumps({'stage': 'ptm'}), content_type='application/json').status_code, 403)

        # 7. Missing object scope ('design.view_all': 'deny', 'design.view_own': 'deny') blocks reset
        adm_custom.workflow_profile.activity_role = omitted_reset_role
        adm_custom.workflow_profile.activity_permissions = {'design.view_all': 'deny', 'design.view_own': 'deny'}
        adm_custom.workflow_profile.save()
        adm_no_scope = User.objects.get(pk=adm_custom.pk)
        self.assertFalse(can_admin_reset_design(adm_no_scope, img))
        self.assertEqual(self._login_client(adm_no_scope).post(api_url, json.dumps({'stage': 'ptm'}), content_type='application/json').status_code, 403)

        # 8. Inactive administrator (custom role & superuser) cannot reset
        adm_custom.is_active = False
        adm_custom.save()
        adm_custom.workflow_profile.activity_permissions = {}
        adm_custom.workflow_profile.save()
        inactive_adm = User.objects.get(pk=adm_custom.pk)
        self.assertFalse(granted(inactive_adm, 'design_approval.reset'))
        self.assertFalse(can_admin_reset_design(inactive_adm, img))

    def test_phase3_chat_independence_endpoints_across_all_roles_and_resets(self):
        img, _appr = self._create_design(title='ChatIndep.png')
        record_design_review_decision(img, self.cad, 'approved', 'CAD ok', change_type='minor')
        record_design_review_decision(img, self.ptm, 'approved', 'PTM ok', change_type='minor')

        # Authorized non-reviewers: PM (no 3D design approval/reset authority) and
        # Factory Viewer explicitly granted design view & chat overrides
        pm_non_reviewer = self._make_user('p3_pm_nonrev', WorkflowRoles.APPROVER, ApprovalRoles.PM)
        pm_non_reviewer = User.objects.get(pk=pm_non_reviewer.pk)
        chat_viewer = self._make_user('p3_chat_viewer', WorkflowRoles.FACTORY_VIEWER)
        chat_viewer.workflow_profile.activity_permissions = {
            'design.view_all': 'allow', 'design.chat_view': 'allow',
            'design.chat_send_text': 'allow', 'design.chat_send_voice': 'allow',
        }
        chat_viewer.workflow_profile.save()
        chat_viewer = User.objects.get(pk=chat_viewer.pk)

        # Denied chat user (e.g., CAD reviewer whose chat send & view are denied)
        no_chat_user = self._make_user('p3_no_chat', WorkflowRoles.FACTORY_VIEWER)
        no_chat_user.workflow_profile.activity_permissions = {
            'design.chat_view': 'deny', 'design.chat_send_text': 'deny', 'design.chat_send_voice': 'deny',
        }
        no_chat_user.workflow_profile.save()
        no_chat_user = User.objects.get(pk=no_chat_user.pk)

        list_url = reverse('pattern_chat_list_api', args=[self.vehicle.pk])
        text_url = reverse('pattern_chat_send_text_api', args=[self.vehicle.pk])
        voice_url = reverse('pattern_chat_send_voice_api', args=[self.vehicle.pk])

        # Seed existing text + voice chat messages before reset
        seeded_voice = self._login_client(self.ed).post(
            voice_url, {'voice_note': SimpleUploadedFile('ed_chat.wav', _wav_bytes(), content_type='audio/wav')},
        )
        self.assertEqual(seeded_voice.status_code, 200)
        voice_msg_id = seeded_voice.json()['message']['id']
        voice_file_url = reverse('pattern_chat_voice_file', args=[voice_msg_id])

        authorized_actors = (
            User.objects.get(pk=self.cad.pk),
            User.objects.get(pk=self.ptm.pk),
            User.objects.get(pk=self.ed.pk),
            User.objects.get(pk=self.md.pk),
            User.objects.get(pk=self.designer.pk),
            pm_non_reviewer,
            chat_viewer,
        )
        for actor in authorized_actors:
            c = self._login_client(actor)
            self.assertEqual(c.get(list_url).status_code, 200, actor.username)
            self.assertEqual(c.post(text_url, json.dumps({'message': f'Before reset from {actor.username}'}), content_type='application/json').status_code, 200, actor.username)
            self.assertEqual(c.post(voice_url, {'voice_note': SimpleUploadedFile(f'{actor.username}.wav', _wav_bytes(), content_type='audio/wav')}).status_code, 200, actor.username)
            self.assertEqual(c.get(voice_file_url).status_code, 200, actor.username)

        # Denied user stays 403 before reset
        no_chat_client = self._login_client(no_chat_user)
        self.assertEqual(no_chat_client.get(list_url).status_code, 403)
        self.assertEqual(no_chat_client.post(text_url, json.dumps({'message': 'Blocked'}), content_type='application/json').status_code, 403)
        self.assertEqual(no_chat_client.post(voice_url, {'voice_note': SimpleUploadedFile('blk.wav', _wav_bytes(), content_type='audio/wav')}).status_code, 403)
        self.assertEqual(no_chat_client.get(voice_file_url).status_code, 403)

        before_msg_ids = list(PatternChatMessage.objects.filter(pattern=self.vehicle).order_by('pk').values_list('pk', 'message', 'sender_id'))

        # Admin resets CAD -> chat permissions, denials, and existing messages remain completely intact
        reset_design_review_stage(img, self.admin, 'cad', reason='Reset does not disturb chat')

        after_msg_ids = list(PatternChatMessage.objects.filter(pattern=self.vehicle).order_by('pk').values_list('pk', 'message', 'sender_id'))
        self.assertEqual(before_msg_ids, after_msg_ids)

        for actor in authorized_actors:
            fresh_actor = User.objects.get(pk=actor.pk)
            c = self._login_client(fresh_actor)
            self.assertEqual(c.get(list_url).status_code, 200, fresh_actor.username)
            self.assertEqual(c.post(text_url, json.dumps({'message': f'After reset from {fresh_actor.username}'}), content_type='application/json').status_code, 200, fresh_actor.username)
            self.assertEqual(c.get(voice_file_url).status_code, 200, fresh_actor.username)

        no_chat_client = self._login_client(User.objects.get(pk=no_chat_user.pk))
        self.assertEqual(no_chat_client.get(list_url).status_code, 403)
        self.assertEqual(no_chat_client.post(text_url, json.dumps({'message': 'Still blocked'}), content_type='application/json').status_code, 403)
        self.assertEqual(no_chat_client.get(voice_file_url).status_code, 403)

    def test_phase3_notification_destinations_uploader_vs_designer_and_failed_reset_silence(self):
        # Scenario 1: Normal upload where uploader == designer; failed resets emit zero notifications
        img, _appr = self._create_design(uploader=self.designer, title='DestRoute.png')
        record_design_review_decision(img, self.cad, 'approved', 'CAD ok', change_type='minor')
        Notification.objects.all().delete()
        self.mock_push.reset_mock()

        # Failed reset (403, 409) produces 0 notifications and 0 pushes
        self.assertEqual(self._login_client(self.md).post(reverse('reset_design_stage_api', args=[img.pk]), json.dumps({'stage': 'cad'}), content_type='application/json').status_code, 403)
        self.assertEqual(self._login_client(self.admin).post(reverse('reset_design_stage_api', args=[img.pk]), json.dumps({'stage': 'cad', 'expected_cycle': 99}), content_type='application/json').status_code, 409)
        self.assertEqual(Notification.objects.count(), 0)
        self.assertEqual(self.mock_push.call_count, 0)

        with self.captureOnCommitCallbacks(execute=True):
            reset_design_review_stage(img, self.admin, 'cad', reason='Destination route check')

        # Acting admin is excluded
        self.assertFalse(Notification.objects.filter(recipient=self.admin).exists())
        # Every notified recipient can open BOTH the push URL AND mark_notification_read
        for call in self.mock_push.call_args_list:
            rec_user = call.kwargs.get('user', call.args[0] if call.args else None)
            dest_url = call.kwargs.get('url', '')
            notif = Notification.objects.get(recipient=rec_user)
            rec_client = self._login_client(rec_user)
            self.assertEqual(rec_client.get(dest_url, follow=True).status_code, 200, f'{rec_user.username} could not access {dest_url}')
            self.assertEqual(rec_client.get(reverse('open_notification', args=[notif.pk]), follow=True).status_code, 200)

        # Scenario 2: approval.designer differs from design_image.uploaded_by
        # Admin2 uploaded on behalf of Freelancer self.designer (design_approval_detail blocks non-uploader Freelancer 403)
        admin2 = self._make_user('p3_admin2_uploader', WorkflowRoles.ADMIN)
        other_img = PatternDesignImage(vehicle=self.vehicle, folder=self.folder, uploaded_by=admin2, title='OnBehalf.png', approval_status='pending', file_size=64)
        other_img.image.save('OnBehalf.png', ContentFile(_png_bytes('olive')))
        appr2 = submit_design_for_approval(other_img, self.designer)
        record_design_review_decision(other_img, self.ptm, 'approved', 'PTM ok', change_type='minor')
        Notification.objects.all().delete()
        self.mock_push.reset_mock()

        with self.captureOnCommitCallbacks(execute=True):
            reset_design_review_stage(other_img, self.admin, 'ptm', reason='Different owner/uploader')

        # Designer (approval.designer != uploaded_by) gets fallback accessible destination (never 403 detail URL!)
        designer_push = [
            c for c in self.mock_push.call_args_list
            if (c.kwargs.get('user', c.args[0] if c.args else None)).pk == self.designer.pk
        ]
        self.assertEqual(len(designer_push), 1)
        designer_dest = designer_push[0].kwargs.get('url', '')
        self.assertNotEqual(designer_dest, f'/design-approvals/{other_img.pk}/')
        self.assertEqual(self._login_client(self.designer).get(designer_dest, follow=True).status_code, 200)
        designer_notif = Notification.objects.get(recipient=self.designer)
        self.assertEqual(self._login_client(self.designer).get(reverse('open_notification', args=[designer_notif.pk]), follow=True).status_code, 200)

    def test_phase3_archived_voice_note_immutability_and_phase_b_ed_md_protection(self):
        img, appr = self._create_design(title='VoiceLock.png')
        wav_raw = _wav_bytes()
        record_design_review_with_voice(
            img, self.cad, 'approved', 'With audio',
            stage='CAD', change_type='minor',
            voice_note=SimpleUploadedFile('locked.wav', wav_raw, content_type='audio/wav'),
        )
        appr, img, audit1 = reset_design_review_stage(img, self.admin, 'cad', reason='Archive voice note')
        archived_note = DesignReviewVoiceNote.objects.get(approval=appr, stage='CAD', archived_by_reset=audit1)

        # Cannot reassign, overwrite, or delete archived voice-note records
        archived_note.reviewer_name = 'Tampered'
        with self.assertRaises(PermissionDenied):
            archived_note.save()
        archived_note.archived_by_reset = None
        with self.assertRaises(PermissionDenied):
            archived_note.save()
        with self.assertRaises(PermissionDenied):
            archived_note.delete()
        with self.assertRaises(PermissionDenied):
            DesignReviewVoiceNote.objects.filter(pk=archived_note.pk).update(archived_by_reset=None)
        with self.assertRaises(PermissionDenied):
            DesignReviewVoiceNote.objects.filter(pk=archived_note.pk).delete()

        # Original WAV bytes intact and playable through authorized endpoint
        archived_note.refresh_from_db()
        resp = self._login_client(self.admin).get(reverse('design_review_voice_audio', args=[archived_note.pk]))
        self.assertEqual(resp.status_code, 200)
        body = b''.join(resp.streaming_content) if getattr(resp, 'streaming', False) else resp.content
        self.assertEqual(body, wav_raw)

        # BUG #013 transitioned record: ED/MD archived evidence cannot be reset as active stages
        pb_img = PatternDesignImage(vehicle=self.vehicle, folder=self.folder, uploaded_by=self.designer, title='PBImm.png', approval_status='rejected', rejected_by=self.md, rejected_at=timezone.now(), file_size=64)
        pb_img.image.save('PBImm.png', ContentFile(_png_bytes()))
        now = pb_img.rejected_at
        pb_appr = PatternDesignApproval.objects.create(
            design_image=pb_img, designer=self.designer, cycle=1, status='rejected',
            cad_status='approved', cad_reviewer=self.cad, cad_decided_at=now,
            ptm_status='not_required', ed_status='approved', ed_reviewer=self.ed, ed_decided_at=now,
            md_status='rejected', md_reviewer=self.md, md_decided_at=now, md_comment='Historical MD rejection',
        )
        with TemporaryDirectory() as bdir:
            inspect_or_apply_transition(apply=True, backup_file=Path(bdir) / 'pb_lock.json')
        admin_c = self._login_client(self.admin)
        for archived_stage in ('ed', 'md'):
            self.assertEqual(admin_c.post(reverse('reset_design_stage_api', args=[pb_img.pk]), json.dumps({'stage': archived_stage}), content_type='application/json').status_code, 400)
        tr = pb_appr.active_transition
        self.assertEqual(tr.previous_md_comment, 'Historical MD rejection')

    def test_phase3_migration_0060_against_populated_0059_database(self):
        with TemporaryDirectory(prefix='bug014-mig0060-') as tmpdir:
            tmp_path = Path(tmpdir)
            db_path = tmp_path / 'mig.sqlite3'
            media_dir = tmp_path / 'media'
            media_dir.mkdir(parents=True, exist_ok=True)
            mig_settings = tmp_path / 'mig_settings.py'
            mig_settings.write_text(
                "from fabro_leather.settings import *\n"
                f"DATABASES = {{'default': {{'ENGINE': 'django.db.backends.sqlite3', 'NAME': {str(db_path)!r}}}}}\n"
                f"MEDIA_ROOT = {str(media_dir)!r}\n"
                "USE_S3_STORAGE = False\n"
                "USE_SUPABASE_STORAGE = False\n",
                encoding='utf-8',
            )
            setup_script = """
import os, sys
from pathlib import Path
os.environ['DJANGO_SETTINGS_MODULE'] = 'mig_settings'
import django
django.setup()
from django.core.management import call_command
from django.core.files.base import ContentFile
from django.utils import timezone
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

media_dir = Path(sys.argv[1])
call_command('migrate', 'management', '0059_bug013_design_workflow_transition', verbosity=0)

from django.contrib.auth.models import User
from management.models import (
    ActivityRole, ApprovalRoles, Brand, DesignReviewVoiceNote, DesignWorkflowTransition,
    Model, PatternChatMessage, PatternDesignApproval, PatternDesignImage, SubModel,
    WorkflowRoles, YearRange,
)
assert not User.objects.exists(), f'Expected empty migration test DB, got {list(User.objects.values_list("username", flat=True))}'
apps_0059 = MigrationExecutor(connection).loader.project_state([('management', '0059_bug013_design_workflow_transition')]).apps
HistVoiceNote = apps_0059.get_model('management', 'DesignReviewVoiceNote')

des = User.objects.create_user('m_des', password='x')
des.workflow_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER; des.workflow_profile.save()
cad = User.objects.create_user('m_cad', password='x')
cad.workflow_profile.role = WorkflowRoles.APPROVER; cad.workflow_profile.approval_role = ApprovalRoles.CAD; cad.workflow_profile.save()
ed = User.objects.create_user('m_ed', password='x')
ed.workflow_profile.role = WorkflowRoles.APPROVER; ed.workflow_profile.approval_role = ApprovalRoles.ED; ed.workflow_profile.save()

b = Brand.objects.create(name='MigB'); m = Model.objects.create(brand=b, name='MigM'); s = SubModel.objects.create(model=m, name='S')
yr = YearRange.objects.create(sub_model=s, year_start=2025, layout_code='MIG-1', serial_number='MIG1')
img = PatternDesignImage.objects.create(vehicle=yr, uploaded_by=des, title='Mig.png', image=ContentFile(b'PNG', 'mig.png'), approval_status='pending', file_size=3)
now = timezone.now()
appr = PatternDesignApproval.objects.create(
    design_image=img, designer=des, cycle=1, status='partially_approved',
    cad_status='approved', cad_reviewer=cad, cad_decided_at=now, cad_comment='Pre0060 CAD',
    ptm_status='pending', ed_status='not_required', md_status='not_required',
)
vn_dir = media_dir / 'private_design_voice_notes'
vn_dir.mkdir(parents=True, exist_ok=True)
(vn_dir / 'v.wav').write_bytes(b'WAV')
vn = HistVoiceNote.objects.create(
    approval_id=appr.pk, reviewer_id=cad.pk, reviewer_name='m_cad', stage='CAD',
    file='private_design_voice_notes/v.wav', duration_ms=1200, waveform=[0.1, 0.2],
)
tr = DesignWorkflowTransition.objects.create(
    approval=appr, design_image=img, cycle=1, execution_id='mig-tr-1',
    transitioned_by=cad, transitioned_by_username='m_cad',
    previous_status='partially_approved', previous_image_approval_status='pending',
    previous_cad_status='approved', previous_cad_reviewer=cad, previous_cad_decided_at=now,
    previous_ptm_status='not_required', previous_ed_status='pending', previous_md_status='pending',
    pre_snapshot_sha256='a'*64, post_snapshot_sha256='b'*64,
)
msg = PatternChatMessage.objects.create(pattern=yr, sender=ed, message='Pre0060 chat')
admin_role_before = dict(ActivityRole.objects.get(system_code='admin').permissions)
cad_role_before = dict(ActivityRole.objects.get(system_code='CAD').permissions)

call_command('migrate', 'management', '0060', verbosity=0)

appr.refresh_from_db(); tr.refresh_from_db(); msg.refresh_from_db()
live_vn = DesignReviewVoiceNote.objects.get(pk=vn.pk)
assert (appr.cad_status, appr.cad_comment, appr.ptm_status, appr.status) == ('approved', 'Pre0060 CAD', 'pending', 'partially_approved')
assert live_vn.stage == 'CAD' and live_vn.duration_ms == 1200 and live_vn.archived_by_reset_id is None
assert tr.execution_id == 'mig-tr-1' and tr.previous_ed_status == 'pending'
assert msg.message == 'Pre0060 chat'
admin_role_after = dict(ActivityRole.objects.get(system_code='admin').permissions)
assert admin_role_after == {**admin_role_before, 'design_approval.reset': True}
assert dict(ActivityRole.objects.get(system_code='CAD').permissions) == cad_role_before
print('MIG_0059_TO_0060_VERIFIED')
"""
            env = {
                **os.environ,
                'PYTHONPATH': os.pathsep.join([str(tmp_path), str(Path(__file__).resolve().parents[1]), os.environ.get('PYTHONPATH', '')]).strip(os.pathsep),
                'E2E_TESTING': 'False',
                'USE_POSTGRES': 'False',
                'DATABASE_URL': '',
                'USE_S3_STORAGE': 'False',
                'USE_SUPABASE_STORAGE': 'False',
            }
            proc = subprocess.run([sys.executable, '-c', setup_script, str(media_dir)], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertIn('MIG_0059_TO_0060_VERIFIED', proc.stdout)
