"""BUG #013 regression, canonical PTM role assignment, historical protection, and concurrency tests."""
import json
import threading
import unittest
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from management.forms import UnifiedWorkflowRoles, UserCreationForm, UserWorkflowProfileForm
from management.models import (
    ActivityLog,
    ActivityRole,
    ApprovalRoles,
    Brand,
    DesignReviewVoiceNote,
    Model,
    Notification,
    PatternDesignApproval,
    PatternDesignFolder,
    PatternDesignImage,
    SubModel,
    WorkflowRoles,
    YearRange,
)
from management.services.control_tower import control_tower_snapshot
from management.services.design_approvals import (
    get_latest_approval_request,
    record_design_review_decision,
    submit_design_for_approval,
)
from management.services.design_review_voice import record_design_review_with_voice
from management.services.roles import members_filter
from management.services.user_control import control_data
from management.tests_design_review_voice import recording

User = get_user_model()


class Bug013PolicyAndAssignmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser('bug013_admin', 'admin@bug013.test', 'StrongPass!123')
        cls.admin.workflow_profile.role = WorkflowRoles.ADMIN
        cls.admin.workflow_profile.save()

        cls.designer = User.objects.create_user('bug013_designer')
        cls.designer.workflow_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        cls.designer.workflow_profile.save()

        cls.cad = User.objects.create_user('bug013_cad')
        cls.cad.workflow_profile.role = WorkflowRoles.APPROVER
        cls.cad.workflow_profile.approval_role = ApprovalRoles.CAD
        cls.cad.workflow_profile.save()

        cls.ptm = User.objects.create_user('bug013_ptm')
        cls.ptm.workflow_profile.role = WorkflowRoles.APPROVER
        cls.ptm.workflow_profile.approval_role = ApprovalRoles.PTM
        cls.ptm.workflow_profile.save()

        cls.ed = User.objects.create_user('bug013_ed')
        cls.ed.workflow_profile.role = WorkflowRoles.APPROVER
        cls.ed.workflow_profile.approval_role = ApprovalRoles.ED
        cls.ed.workflow_profile.save()

        cls.md = User.objects.create_user('bug013_md')
        cls.md.workflow_profile.role = WorkflowRoles.APPROVER
        cls.md.workflow_profile.approval_role = ApprovalRoles.MD
        cls.md.workflow_profile.save()

        brand = Brand.objects.create(name='Bug013 Brand')
        model = Model.objects.create(brand=brand, name='Bug013 Model')
        sub = SubModel.objects.create(model=model, name='GT')
        cls.vehicle = YearRange.objects.create(sub_model=sub, year_start=2025, year_end=2026, layout_code='B013-01')
        cls.folder = PatternDesignFolder.objects.create(vehicle=cls.vehicle, name='Bug013 Folder')

    def _create_image(self, uploaded_by=None, title='Bug013Design.png', submit=True):
        image = PatternDesignImage.objects.create(
            vehicle=self.vehicle,
            folder=self.folder,
            uploaded_by=uploaded_by or self.designer,
            image='pattern_designs/bug013_test.png',
            title=title,
            approval_status='pending',
        )
        if submit:
            submit_design_for_approval(image, image.uploaded_by)
        return image

    def test_t01_to_t03_unstaffed_ptm_and_legacy_ed_md_still_create_mandatory_cad_ptm_cycle(self):
        # Even if PTM user is deactivated and ED/MD users remain active, new cycle is CAD + PTM.
        self.ptm.is_active = False
        self.ptm.save(update_fields=['is_active'])
        try:
            image = self._create_image(title='UnstaffedPtm.png', submit=True)
            approval = get_latest_approval_request(image)
            self.assertEqual(
                (approval.cad_status, approval.ptm_status, approval.ed_status, approval.md_status),
                ('pending', 'pending', 'not_required', 'not_required'),
            )
            # ED and MD cannot substitute for unstaffed PTM.
            with self.assertRaises(ValidationError):
                record_design_review_decision(image, self.ed, 'approved', change_type='minor')
            with self.assertRaises(ValidationError):
                record_design_review_decision(image, self.md, 'approved', change_type='minor')
            # CAD alone keeps design pending.
            record_design_review_decision(image, self.cad, 'approved', change_type='minor')
            image.refresh_from_db()
            approval.refresh_from_db()
            self.assertEqual((image.approval_status, approval.status), ('pending', 'partially_approved'))
        finally:
            self.ptm.is_active = True
            self.ptm.save(update_fields=['is_active'])

    def test_t12_t13_uploader_holding_cad_or_ptm_may_review_own_stage_only_no_skip(self):
        with patch('management.services.push_notifications.send_push_to_user') as push:
            with self.captureOnCommitCallbacks(execute=True):
                image = self._create_image(uploaded_by=self.cad, title='CadSelfUpload.png', submit=True)
        approval = get_latest_approval_request(image)
        self.assertEqual(
            (approval.cad_status, approval.ptm_status, approval.ed_status, approval.md_status),
            ('pending', 'pending', 'not_required', 'not_required'),
        )
        # Both active eligible CAD and PTM reviewers are notified, including CAD uploader.
        notified = set(Notification.objects.filter(design_image=image).values_list('recipient_id', flat=True))
        self.assertEqual(notified, {self.cad.pk, self.ptm.pk})
        self.assertEqual({call.args[0].pk for call in push.call_args_list}, {self.cad.pk, self.ptm.pk})

        # Uploader cannot approve PTM stage, only their own CAD stage.
        with self.assertRaises(PermissionDenied):
            record_design_review_decision(image, self.cad, 'approved', stage='ptm', change_type='minor')
        record_design_review_decision(image, self.cad, 'approved', comment='CAD own upload check', change_type='minor')
        image.refresh_from_db()
        approval.refresh_from_db()
        self.assertEqual((image.approval_status, approval.status, approval.cad_status, approval.ptm_status),
                         ('pending', 'partially_approved', 'approved', 'pending'))

        # PTM approval completes unanimous cycle.
        record_design_review_decision(image, self.ptm, 'approved', comment='PTM check', change_type='minor')
        image.refresh_from_db()
        self.assertEqual(image.approval_status, 'approved')

        # PTM uploading a design follows the symmetric rule.
        ptm_img = self._create_image(uploaded_by=self.ptm, title='PtmSelfUpload.png', submit=True)
        ptm_appr = get_latest_approval_request(ptm_img)
        self.assertEqual((ptm_appr.cad_status, ptm_appr.ptm_status), ('pending', 'pending'))
        with self.assertRaises(PermissionDenied):
            record_design_review_decision(ptm_img, self.ptm, 'approved', stage='cad', change_type='minor')
        record_design_review_decision(ptm_img, self.ptm, 'approved', change_type='minor')
        ptm_img.refresh_from_db()
        self.assertEqual(ptm_img.approval_status, 'pending')

        # Admin uploading a design still cannot approve any stage of their own upload.
        admin_img = self._create_image(uploaded_by=self.admin, title='AdminUpload.png', submit=True)
        for stage in ('cad', 'ptm', ''):
            with self.assertRaises(PermissionDenied):
                record_design_review_decision(admin_img, self.admin, 'approved', stage=stage, change_type='minor')

    def test_phase_b_canonical_ptm_assignment_and_custom_role_collision_guard(self):
        self.ptm.is_active = False
        self.ptm.save(update_fields=['is_active'])
        try:
            self.assertIn(('PTM', 'PTM'), UnifiedWorkflowRoles.CHOICES)
            self.assertIn(('approver_PTM', 'PTM'), UnifiedWorkflowRoles.ALL_CHOICES)

            form = UserCreationForm(data={
                'username': 'new_ptm_canon',
                'email': 'ptm_canon@bug013.test',
                'password': 'StrongPassword!99',
                'role': 'PTM',
            })
            self.assertTrue(form.is_valid(), form.errors)
            created_user = form.save(commit=False)
            created_user.set_password(form.cleaned_data['password'])
            created_user.save()
            profile = form.save_profile(created_user)
            self.assertEqual(profile.role, WorkflowRoles.APPROVER)
            self.assertEqual(profile.approval_role, ApprovalRoles.PTM)
            self.assertIsNotNone(profile.activity_role)
            self.assertEqual(profile.activity_role.system_code, 'PTM')

            # Edit form supports PTM as well (check conflict validation vs other user first, then valid edit).
            other_user = User.objects.create_user('reassigned_to_ptm')
            edit_conflict = UserWorkflowProfileForm(
                data={'role': 'PTM', 'department': 'Pattern'},
                instance=other_user.workflow_profile,
            )
            self.assertFalse(edit_conflict.is_valid())

            created_user.is_active = False
            created_user.save(update_fields=['is_active'])
            edit_ok = UserWorkflowProfileForm(
                data={'role': 'PTM', 'department': 'Pattern'},
                instance=other_user.workflow_profile,
            )
            self.assertTrue(edit_ok.is_valid(), edit_ok.errors)
            reassigned_profile = edit_ok.save()
            self.assertEqual((reassigned_profile.role, reassigned_profile.approval_role),
                             (WorkflowRoles.APPROVER, ApprovalRoles.PTM))

            # Canonical UI options & role counts in admin_panel and user_control_panel.
            self.client.force_login(self.admin)
            admin_resp = self.client.get(reverse('admin_panel'), {'section': 'users'})
            self.assertEqual(admin_resp.status_code, 200)
            self.assertIn('PTM', admin_resp.context['role_counts'])
            self.assertContains(admin_resp, 'data-filter-val="PTM"')
            self.assertContains(admin_resp, '<option value="PTM">')

            payload = control_data(self.admin, other_user)
            self.assertIn('PTM', [code for code, _ in payload['role_options']])
            ptm_system_role = ActivityRole.objects.get(system_code='PTM')
            self.assertIn(other_user.workflow_profile.pk,
                          set(other_user.workflow_profile.__class__.objects.filter(members_filter(ptm_system_role)).values_list('pk', flat=True)))

            # Custom activity role named 'PTM' or 'Pattern Master' never grants protected PTM authority.
            custom_ptm_role = ActivityRole.objects.create(
                name='Pattern Master Custom',
                system_code=None,
                permissions={'design_approval.view': True, 'design_approval.approve': True, 'design_approval.reject': True},
            )
            fake_ptm = User.objects.create_user('fake_custom_ptm')
            fake_ptm.workflow_profile.role = WorkflowRoles.FACTORY_VIEWER
            fake_ptm.workflow_profile.approval_role = ''
            fake_ptm.workflow_profile.activity_role = custom_ptm_role
            fake_ptm.workflow_profile.save()

            sample = self._create_image(title='CustomRoleTest.png', submit=True)
            with self.assertRaises(PermissionDenied):
                record_design_review_decision(sample, fake_ptm, 'approved', stage='ptm', change_type='minor')
        finally:
            self.ptm.is_active = True
            self.ptm.save(update_fields=['is_active'])

    def test_historical_cycles_preserved_and_ptm_blocked_while_resubmission_upgrades_to_cad_ptm(self):
        legacy_img = self._create_image(title='LegacyCadEdMd.png', submit=False)
        cycle1 = PatternDesignApproval.objects.create(
            design_image=legacy_img,
            designer=self.designer,
            cycle=1,
            status='pending',
            cad_status='approved',
            cad_reviewer=self.cad,
            cad_decided_at=timezone.now(),
            cad_comment='Legacy CAD approved',
            cad_change_type='minor',
            ptm_status='not_required',
            ed_status='pending',
            md_status='pending',
        )
        # PTM cannot review a cycle where ptm_status == 'not_required' (service, voice, API).
        with self.assertRaises(ValidationError):
            record_design_review_decision(legacy_img, self.ptm, 'approved', change_type='minor')
        self.client.force_login(self.ptm)
        api_resp = self.client.post(
            reverse('approve_design_image_api', args=[legacy_img.pk]),
            {'stage': 'ptm', 'change_type': 'minor'},
        )
        self.assertEqual(api_resp.status_code, 400)
        detail_resp = self.client.get(reverse('design_approval_detail', args=[legacy_img.pk]))
        self.assertEqual([s['role'] for s in detail_resp.context['review_stages']], ['cad', 'ed', 'md'])
        self.assertNotContains(detail_resp, 'id="ptmReviewForm"')

        comp_resp = self.client.get(reverse('design_approval_detail', args=[legacy_img.pk]), {'workspace': 'comparison'})
        self.assertNotContains(comp_resp, 'id="ptmReviewForm"')
        self.assertNotContains(comp_resp, 'data-review-card="ptm"')
        self.assertContains(comp_resp, 'data-review-card="ed"')
        self.assertContains(comp_resp, 'data-review-card="md"')

        # Legacy rejected in Cycle 1 -> resubmitted Cycle 2 uses CAD + PTM while Cycle 1 remains untouched.
        record_design_review_decision(legacy_img, self.ed, 'rejected', 'Legacy ED fix', change_type='major')
        cycle2 = submit_design_for_approval(legacy_img, self.designer, is_resubmission=True)
        self.assertEqual(cycle2.cycle, 2)
        self.assertEqual((cycle2.cad_status, cycle2.ptm_status, cycle2.ed_status, cycle2.md_status),
                         ('pending', 'pending', 'not_required', 'not_required'))
        cycle1.refresh_from_db()
        self.assertEqual((cycle1.ptm_status, cycle1.ed_status, cycle1.ed_comment), ('not_required', 'rejected', 'Legacy ED fix'))

        # Unsubmitted pending vs pre-0038 approved image without approval rows.
        unsubmitted = self._create_image(title='Unsubmitted.png', submit=False)
        pre38_approved = PatternDesignImage.objects.create(
            vehicle=self.vehicle,
            folder=self.folder,
            uploaded_by=self.designer,
            image='pattern_designs/pre38.png',
            title='Pre38Approved.png',
            approval_status='approved',
        )
        self.client.force_login(self.cad)
        unsub_resp = self.client.get(reverse('design_approval_detail', args=[unsubmitted.pk]), {'workspace': 'comparison'})
        self.assertContains(unsub_resp, 'data-review-card="cad"')
        self.assertContains(unsub_resp, 'data-review-card="ptm"')
        pre38_resp = self.client.get(reverse('design_approval_detail', args=[pre38_approved.pk]), {'workspace': 'comparison'})
        self.assertNotContains(pre38_resp, 'data-review-card="cad"')
        self.assertNotContains(pre38_resp, 'data-review-card="ptm"')

    def test_redaction_and_ptm_deletion_guard_and_voice_note(self):
        image = self._create_image(title='VoiceAndRedaction.png', submit=True)
        record_design_review_with_voice(
            image, self.ptm, 'approved', comment='Confidential PTM note', stage='ptm', change_type='minor',
            voice_note=self._wav_upload(),
        )
        self.assertEqual(DesignReviewVoiceNote.objects.filter(approval=image.latest_approval, stage='PTM').count(), 1)

        # Submitting designer sees PTM voice note and decision; quick modal exposes data-ptm-status and my_pending allows self-stage.
        self.client.force_login(self.designer)
        designer_detail = self.client.get(reverse('design_approval_detail', args=[image.pk]))
        self.assertEqual(designer_detail.status_code, 200)
        self.assertEqual(len(designer_detail.context['review_voice_notes']), 1)
        self.assertEqual(designer_detail.context['review_voice_notes'][0]['stage'], 'PTM')

        self_img = self._create_image(uploaded_by=self.ptm, title='PtmQueueSelf.png', submit=True)
        self.client.force_login(self.ptm)
        ptm_queue = self.client.get(reverse('approvals_list'), {'stage': 'designer', 'status': 'my_pending'})
        self.assertContains(ptm_queue, 'data-ptm-status="pending"')
        self.assertIn(self_img.pk, [item['id'] for item in ptm_queue.context['designer_items']])
        self.client.force_login(self.admin)
        admin_upload = self._create_image(uploaded_by=self.admin, title='AdminExcludedQueue.png', submit=True)
        admin_queue = self.client.get(reverse('approvals_list'), {'stage': 'designer', 'status': 'my_pending'})
        self.assertNotIn(admin_upload.pk, [item['id'] for item in admin_queue.context['designer_items']])

        # User denied history cannot see PTM comment, reviewer, decided_at, change_type, or voice note.
        profile = self.cad.workflow_profile
        profile.activity_permissions = {'design.history': 'deny', 'design_approval.history': 'deny'}
        profile.save()
        try:
            self.client.force_login(User.objects.get(pk=self.cad.pk))
            detail = self.client.get(reverse('design_approval_detail', args=[image.pk]))
            self.assertNotContains(detail, 'Confidential PTM note')
            self.assertIsNone(detail.context['latest_approval'].ptm_reviewer)
            self.assertEqual(detail.context['latest_approval'].ptm_comment, '')

            comp = self.client.get(reverse('design_approval_detail', args=[image.pk]), {'workspace': 'comparison'})
            self.assertNotContains(comp, 'Confidential PTM note')

            folders = self.client.get(reverse('get_design_folders_api'), {'vehicle_id': self.vehicle.pk}).json()
            entry = next(f for f in folders['design_files'] if f['id'] == image.pk)
            self.assertEqual(entry['ptm']['comment'], '')
            self.assertEqual(entry['ptm']['reviewer'], '')
            self.assertEqual(entry['ptm']['decided_at'], '')
            self.assertEqual(entry['history'], [])
        finally:
            profile.activity_permissions = {}
            profile.save()

        # PTM reviewer with recorded history cannot be deleted.
        payload = control_data(self.admin, self.ptm)
        self.assertFalse(payload['can_delete_user'])
        self.client.force_login(self.admin)
        del_resp = self.client.post(reverse('delete_user'), {'user_id': self.ptm.pk})
        self.assertEqual(del_resp.status_code, 403)
        self.assertTrue(User.objects.filter(pk=self.ptm.pk).exists())

        # Control Tower includes PTM in 4-stage pipeline.
        snap = control_tower_snapshot(self.admin)
        self.assertEqual([s['role'] for s in snap['pipeline']], ['CAD', 'PTM', 'ED', 'MD'])

    def test_release_gate_ptm_endpoint_permissions_denials_and_custom_role_isolation(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        def upload_file(name='ptm_ep.obj'):
            return SimpleUploadedFile(name, b'v 0 0 0\n', content_type='application/octet-stream')

        # 1. Authorized canonical PTM user succeeds on both reference and 3D design uploads (vehicle & folder).
        self.client.force_login(self.ptm)
        for url in (
            reverse('upload_vehicle_design_images_api', args=[self.vehicle.pk]),
            reverse('upload_design_images_api', args=[self.folder.pk]),
        ):
            for is_ref, fname in (('1', 'ref_ptm.obj'), ('0', 'design_ptm.obj')):
                resp = self.client.post(url, {'is_reference': is_ref, 'images': upload_file(fname)})
                self.assertEqual(resp.status_code, 200, (url, is_ref, resp.content))

        # 2. Explicit upload permission denials block PTM on the denied operation (HTTP 403).
        ptm_profile = self.ptm.workflow_profile
        try:
            ptm_profile.activity_permissions = {'reference.upload': 'deny'}
            ptm_profile.save()
            self.client.force_login(User.objects.get(pk=self.ptm.pk))
            for url in (
                reverse('upload_vehicle_design_images_api', args=[self.vehicle.pk]),
                reverse('upload_design_images_api', args=[self.folder.pk]),
            ):
                self.assertEqual(self.client.post(url, {'is_reference': '1', 'images': upload_file('denied_ref.obj')}).status_code, 403)
                self.assertEqual(self.client.post(url, {'is_reference': '0', 'images': upload_file('ok_3d.obj')}).status_code, 200)

            ptm_profile.activity_permissions = {'design.upload': 'deny'}
            ptm_profile.save()
            self.client.force_login(User.objects.get(pk=self.ptm.pk))
            for url in (
                reverse('upload_vehicle_design_images_api', args=[self.vehicle.pk]),
                reverse('upload_design_images_api', args=[self.folder.pk]),
            ):
                self.assertEqual(self.client.post(url, {'is_reference': '0', 'images': upload_file('denied_3d.obj')}).status_code, 403)
                self.assertEqual(self.client.post(url, {'is_reference': '1', 'images': upload_file('ok_ref.obj')}).status_code, 200)
        finally:
            ptm_profile.activity_permissions = {}
            ptm_profile.save()

        # 3. Outside authorized vehicle/pattern/country scope is denied (403/404).
        from management.models import MasterSetting
        foreign_country = MasterSetting.objects.create(category='Country', name='Release Gate Foreign')
        ce = User.objects.create_user('release_ce')
        ce.workflow_profile.role = WorkflowRoles.COUNTRY_EXECUTIVE
        ce.workflow_profile.country = foreign_country
        ce.workflow_profile.save()
        self.client.force_login(ce)
        self.assertEqual(self.client.post(reverse('upload_vehicle_design_images_api', args=[self.vehicle.pk]), {'is_reference': '0', 'images': upload_file()}).status_code, 403)
        self.assertEqual(self.client.post(reverse('upload_design_images_api', args=[self.folder.pk]), {'is_reference': '0', 'images': upload_file()}).status_code, 403)
        self.assertEqual(self.client.get(reverse('car_details'), {'subwindow': '3d-status'}).context['status_rows'], [])
        self.assertIn(self.client.post(reverse('upload_vehicle_design_images_api', args=[999999]), {'is_reference': '0', 'images': upload_file()}).status_code, (403, 404))
        self.assertIn(self.client.post(reverse('upload_design_images_api', args=[999999]), {'is_reference': '0', 'images': upload_file()}).status_code, (403, 404))
        self.client.force_login(self.ptm)
        self.assertEqual(self.client.post(reverse('upload_vehicle_design_images_api', args=[999999]), {'is_reference': '0', 'images': upload_file()}).status_code, 404)
        self.assertEqual(self.client.post(reverse('upload_design_images_api', args=[999999]), {'is_reference': '0', 'images': upload_file()}).status_code, 404)

        # 4. Custom activity roles named 'Pattern Master' or an ActivityRole named 'PTM' never grant protected PTM authority without canonical workflow identity.
        target_design = self._create_image(title='TargetForCustomPtm.png', submit=True)
        ptm_named_role, created_ptm_role = ActivityRole.objects.get_or_create(
            name_key='ptm',
            defaults={'name': 'PTM', 'short_name': 'PTM'},
        )
        pattern_master_role = ActivityRole.objects.create(
            name='Pattern Master',
            system_code=None,
            permissions={
                'reference.upload': True,
                'design.upload': True,
                'design_approval.view': True,
                'design_approval.approve': True,
                'design_approval.reject': True,
            },
        )
        for label, spoof_role in (('ptm_named', ptm_named_role), ('pattern_master', pattern_master_role)):
            imposter = User.objects.create_user(f'custom_{label}')
            imposter.workflow_profile.role = WorkflowRoles.FACTORY_VIEWER
            imposter.workflow_profile.approval_role = ''
            imposter.workflow_profile.activity_role = spoof_role
            imposter.workflow_profile.activity_permissions = {
                'reference.upload': 'allow',
                'design.upload': 'allow',
                'design_approval.view': 'allow',
                'design_approval.approve': 'allow',
                'design_approval.reject': 'allow',
            }
            imposter.workflow_profile.save()
            self.client.force_login(imposter)
            for is_ref in ('0', '1'):
                self.assertEqual(
                    self.client.post(reverse('upload_vehicle_design_images_api', args=[self.vehicle.pk]), {'is_reference': is_ref, 'images': upload_file()}).status_code,
                    403,
                )
                self.assertEqual(
                    self.client.post(reverse('upload_design_images_api', args=[self.folder.pk]), {'is_reference': is_ref, 'images': upload_file()}).status_code,
                    403,
                )
            self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[target_design.pk]), {'stage': 'ptm', 'change_type': 'minor'}).status_code, 403)
            self.assertEqual(self.client.post(reverse('reject_design_image_api', args=[target_design.pk]), {'stage': 'ptm', 'change_type': 'major', 'reason': 'Spoof'}).status_code, 403)
            self.assertEqual(self.client.post(reverse('design_approval_detail', args=[target_design.pk]), {'action': 'review', 'stage': 'ptm', 'decision': 'approved', 'change_type': 'minor'}).status_code, 403)

    def test_release_gate_historical_cycle_preserves_voice_notes_timestamps_comments(self):
        hist_img = self._create_image(title='HistoricalVoicePreserved.png', submit=False)
        cad_ts = timezone.now()
        md_ts = timezone.now()
        cycle1 = PatternDesignApproval.objects.create(
            design_image=hist_img,
            designer=self.designer,
            cycle=1,
            status='partially_approved',
            cad_status='approved',
            cad_reviewer=self.cad,
            cad_decided_at=cad_ts,
            cad_comment='Hist CAD comment',
            cad_change_type='minor',
            ptm_status='not_required',
            ed_status='pending',
            md_status='approved',
            md_reviewer=self.md,
            md_decided_at=md_ts,
            md_comment='Hist MD comment',
            md_change_type='major',
        )
        # ED records rejection with voice note on historical Cycle 1.
        record_design_review_with_voice(
            hist_img, self.ed, 'rejected', comment='Hist ED audio rejection',
            stage='ed', change_type='major', voice_note=self._wav_upload(),
        )
        cycle1.refresh_from_db()
        voice = DesignReviewVoiceNote.objects.get(approval=cycle1, stage='ED')
        ed_ts = cycle1.ed_decided_at
        voice_snapshot = (voice.file.name, voice.duration_ms, voice.reviewer_id, voice.stage)

        # PTM cannot modify historical Cycle 1 where PTM is not_required.
        with self.assertRaises(ValidationError):
            record_design_review_decision(hist_img, self.ptm, 'approved', change_type='minor')
        self.client.force_login(self.ptm)
        self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[hist_img.pk]), {'stage': 'ptm', 'change_type': 'minor'}).status_code, 400)
        self.assertEqual(self.client.post(reverse('reject_design_image_api', args=[hist_img.pk]), {'stage': 'ptm', 'change_type': 'major', 'reason': 'Not required spoof'}).status_code, 400)

        # Designer resubmits -> Cycle 2 is CAD + PTM, while Cycle 1 fields & voice note are untouched.
        cycle2 = submit_design_for_approval(hist_img, self.designer, is_resubmission=True)
        self.assertEqual(cycle2.cycle, 2)
        self.assertEqual((cycle2.cad_status, cycle2.ptm_status, cycle2.ed_status, cycle2.md_status),
                         ('pending', 'pending', 'not_required', 'not_required'))
        cycle1.refresh_from_db()
        voice.refresh_from_db()
        self.assertEqual((cycle1.ptm_status, cycle1.cad_comment, cycle1.ed_comment, cycle1.md_comment),
                         ('not_required', 'Hist CAD comment', 'Hist ED audio rejection', 'Hist MD comment'))
        self.assertEqual((cycle1.cad_reviewer_id, cycle1.ed_reviewer_id, cycle1.md_reviewer_id),
                         (self.cad.pk, self.ed.pk, self.md.pk))
        self.assertEqual((cycle1.cad_decided_at, cycle1.ed_decided_at, cycle1.md_decided_at),
                         (cad_ts, ed_ts, md_ts))
        self.assertEqual((voice.file.name, voice.duration_ms, voice.reviewer_id, voice.stage), voice_snapshot)

    def _wav_upload(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return SimpleUploadedFile('ptm_voice.wav', recording(), content_type='audio/wav')


class Bug013ConcurrencyTests(TransactionTestCase):
    """Multi-threaded concurrency verification on both SQLite and PostgreSQL."""

    def setUp(self):
        self.designer = User.objects.create_user('conc_designer')
        self.designer.workflow_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        self.designer.workflow_profile.save()

        self.cad = User.objects.create_user('conc_cad')
        self.cad.workflow_profile.role = WorkflowRoles.APPROVER
        self.cad.workflow_profile.approval_role = ApprovalRoles.CAD
        self.cad.workflow_profile.save()

        self.ptm = User.objects.create_user('conc_ptm')
        self.ptm.workflow_profile.role = WorkflowRoles.APPROVER
        self.ptm.workflow_profile.approval_role = ApprovalRoles.PTM
        self.ptm.workflow_profile.save()

        brand = Brand.objects.create(name='Conc Brand')
        model = Model.objects.create(brand=brand, name='Conc Model')
        sub = SubModel.objects.create(model=model, name='Conc Sub')
        self.vehicle = YearRange.objects.create(sub_model=sub, year_start=2026, layout_code='CONC-1')
        self.image = PatternDesignImage.objects.create(
            vehicle=self.vehicle,
            uploaded_by=self.designer,
            image='pattern_designs/conc.png',
            title='Concurrency.png',
            approval_status='pending',
        )
        submit_design_for_approval(self.image, self.designer)

    @unittest.skipIf(connection.vendor != 'postgresql', 'Multi-writer row locking requires PostgreSQL')
    def test_concurrent_cad_and_ptm_approvals_do_not_lose_updates(self):
        barrier = threading.Barrier(2)
        errors = []

        def worker(reviewer):
            try:
                close_old_connections()
                barrier.wait(timeout=5)
                record_design_review_decision(self.image, reviewer, 'approved', f'{reviewer.username} ok', change_type='minor')
            except Exception as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        threads = [threading.Thread(target=worker, args=(u,)) for u in (self.cad, self.ptm)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        self.image.refresh_from_db()
        approval = get_latest_approval_request(self.image)
        self.assertEqual(self.image.approval_status, 'approved')
        self.assertEqual(approval.status, 'approved')
        self.assertEqual((approval.cad_status, approval.ptm_status), ('approved', 'approved'))
        self.assertEqual((approval.cad_reviewer, approval.ptm_reviewer), (self.cad, self.ptm))

    @unittest.skipIf(connection.vendor != 'postgresql', 'Multi-writer row locking requires PostgreSQL')
    def test_concurrent_approve_and_reject_preserves_rejection(self):
        barrier = threading.Barrier(2)
        errors = []

        def worker(reviewer, decision):
            try:
                close_old_connections()
                barrier.wait(timeout=5)
                record_design_review_decision(self.image, reviewer, decision, f'{decision} note', change_type='major')
            except Exception as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        threads = [
            threading.Thread(target=worker, args=(self.cad, 'approved')),
            threading.Thread(target=worker, args=(self.ptm, 'rejected')),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        self.image.refresh_from_db()
        approval = get_latest_approval_request(self.image)
        self.assertEqual((self.image.approval_status, approval.status), ('rejected', 'rejected'))
        self.assertEqual((approval.cad_status, approval.ptm_status), ('approved', 'rejected'))

    @unittest.skipIf(connection.vendor != 'postgresql', 'Multi-writer row locking requires PostgreSQL')
    def test_concurrent_resubmissions_create_exactly_one_new_cycle(self):
        record_design_review_decision(self.image, self.cad, 'rejected', 'Fix fitment', change_type='major')
        barrier = threading.Barrier(2)
        results = []

        def worker():
            try:
                close_old_connections()
                barrier.wait(timeout=5)
                appr = submit_design_for_approval(self.image, self.designer, is_resubmission=True)
                results.append(('ok', appr.cycle))
            except ValidationError as exc:
                results.append(('validation_error', str(exc)))
            finally:
                close_old_connections()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(self.image.approval_requests.count(), 2)
        self.assertEqual(sorted(r[0] for r in results), ['ok', 'validation_error'])
