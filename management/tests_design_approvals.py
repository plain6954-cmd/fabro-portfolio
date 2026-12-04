import json
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from management.models import (
    ActivityLog,
    ApprovalRoles,
    Brand,
    ChatMessage,
    Model,
    Notification,
    PatternDesignFolder,
    PatternDesignImage,
    PatternDesignApproval,
    SubModel,
    UserProfile,
    WorkflowRoles,
    YearRange,
)


class DesignApprovalWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # 1. Freelance 3D Designer
        cls.designer = User.objects.create_user(
            username='freelance_designer_1',
            password='Password123!',
            email='designer@fabro.test',
        )
        cls.designer_profile = cls.designer.workflow_profile
        cls.designer_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        cls.designer_profile.save()

        # 2. Second Designer (unrelated)
        cls.other_designer = User.objects.create_user(
            username='other_designer_2',
            password='Password123!',
            email='other_designer@fabro.test',
        )
        cls.other_designer_profile = cls.other_designer.workflow_profile
        cls.other_designer_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        cls.other_designer_profile.save()

        # 3. CAD Approver
        cls.cad_user = User.objects.create_user(
            username='cad_approver_1',
            password='Password123!',
            email='cad@fabro.test',
        )
        cls.cad_profile = cls.cad_user.workflow_profile
        cls.cad_profile.role = WorkflowRoles.APPROVER
        cls.cad_profile.approval_role = ApprovalRoles.CAD
        cls.cad_profile.save()

        # 4. PTM Approver
        cls.ptm_user = User.objects.create_user(
            username='ptm_approver_1',
            password='Password123!',
            email='ptm@fabro.test',
        )
        cls.ptm_profile = cls.ptm_user.workflow_profile
        cls.ptm_profile.role = WorkflowRoles.APPROVER
        cls.ptm_profile.approval_role = ApprovalRoles.PTM
        cls.ptm_profile.save()

        # Legacy ED Approver (retained for backward compatibility tests)
        cls.ed_user = User.objects.create_user(
            username='ed_approver_1',
            password='Password123!',
            email='ed@fabro.test',
        )
        cls.ed_profile = cls.ed_user.workflow_profile
        cls.ed_profile.role = WorkflowRoles.APPROVER
        cls.ed_profile.approval_role = ApprovalRoles.ED
        cls.ed_profile.save()

        cls.md_user = User.objects.create_user(
            username='md_approver_1', password='Password123!', email='md@fabro.test',
        )
        cls.md_profile = cls.md_user.workflow_profile
        cls.md_profile.role = WorkflowRoles.APPROVER
        cls.md_profile.approval_role = ApprovalRoles.MD
        cls.md_profile.save()

        # 5. Unrelated users: PM Approver & Country Executive
        cls.pm_user = User.objects.create_user(
            username='pm_approver_1',
            password='Password123!',
            email='pm@fabro.test',
        )
        cls.pm_profile = cls.pm_user.workflow_profile
        cls.pm_profile.role = WorkflowRoles.APPROVER
        cls.pm_profile.approval_role = ApprovalRoles.PM
        cls.pm_profile.save()

        cls.country_user = User.objects.create_user(
            username='country_exec_1',
            password='Password123!',
            email='country@fabro.test',
        )
        cls.country_profile = cls.country_user.workflow_profile
        cls.country_profile.role = WorkflowRoles.COUNTRY_EXECUTIVE
        cls.country_profile.save()

        # Catalog setup
        cls.brand = Brand.objects.create(name='Lexus Design')
        cls.model = Model.objects.create(brand=cls.brand, name='RX')
        cls.sub_model = SubModel.objects.create(model=cls.model, name='350')
        cls.vehicle = YearRange.objects.create(
            sub_model=cls.sub_model,
            year_start=2024,
            year_end=2025,
            layout_code='RX-2425',
        )
        cls.folder = PatternDesignFolder.objects.create(
            vehicle=cls.vehicle,
            name='Seat Patterns 3D',
        )

    def setUp(self):
        super().setUp()
        tiny_gif = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        self.upload_patcher = patch('management.storage_backends.upload_content', return_value='ok')
        self.url_patcher = patch('management.storage_backends.create_signed_download_url', return_value='/media/test.gif')
        self.download_patcher = patch('management.storage_backends.download_content', return_value=tiny_gif)
        self.upload_mock = self.upload_patcher.start()
        self.url_mock = self.url_patcher.start()
        self.download_mock = self.download_patcher.start()
        self.addCleanup(self.upload_patcher.stop)
        self.addCleanup(self.url_patcher.stop)
        self.addCleanup(self.download_patcher.stop)

    def _create_sample_design_image(self, uploaded_by=None, initial_status='pending'):
        uploaded_by = uploaded_by or self.designer
        tiny_gif = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        file_obj = SimpleUploadedFile('seat_cushion_3d.gif', tiny_gif, content_type='image/gif')
        img = PatternDesignImage.objects.create(
            folder=self.folder,
            vehicle=self.vehicle,
            image=file_obj,
            title='seat_cushion_3d.gif',
            file_size=len(tiny_gif),
            uploaded_by=uploaded_by,
            approval_status=initial_status,
        )
        return img

    # Test 1 & 2 & 3: Designer submits design → CAD receives request, ED receives request, Unrelated users do NOT receive
    @patch('management.services.push_notifications.send_push_to_user')
    def test_01_02_03_designer_submits_design_notifies_cad_and_ed_only(self, mock_push):
        self.client.force_login(self.designer)
        tiny_gif = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        file_obj = SimpleUploadedFile('headrest_3d.gif', tiny_gif, content_type='image/gif')

        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                reverse('upload_design_images_api', args=[self.folder.id]),
                {'images': [file_obj]}
            )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['status'], 'success')
        img_id = data['images'][0]['id']

        img = PatternDesignImage.objects.get(id=img_id)
        self.assertEqual(img.approval_status, 'pending')
        self.assertEqual(img.uploaded_by, self.designer)

        # Explicit approval request created
        appr = img.latest_approval
        self.assertIsNotNone(appr)
        self.assertEqual(appr.cycle, 1)
        self.assertEqual(appr.cad_status, 'pending')
        self.assertEqual(appr.ptm_status, 'pending')

        # Check notifications: CAD & PTM received, PM & Country exec did NOT receive
        notifs = Notification.objects.filter(design_image=img, notification_type='design_approval')
        recipients = set(notifs.values_list('recipient__username', flat=True))
        self.assertIn(self.cad_user.username, recipients)
        self.assertIn(self.ptm_user.username, recipients)
        self.assertNotIn(self.pm_user.username, recipients)
        self.assertNotIn(self.country_user.username, recipients)
        self.assertNotIn(self.designer.username, recipients)

        # Web Push mock verified for CAD and PTM
        pushed_users = [(call.kwargs.get('user') or (call.args[0] if call.args else None)) for call in mock_push.call_args_list]
        self.assertIn(self.cad_user, pushed_users)
        self.assertIn(self.ptm_user, pushed_users)
        self.assertNotIn(self.pm_user, pushed_users)

    # Test 4: CAD can approve
    def test_04_cad_can_approve(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        self.client.force_login(self.cad_user)
        res = self.client.post(reverse('approve_design_image_api', args=[img.id]), {'comment': 'Pattern matches CAD template', 'change_type': 'minor'})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['cad_status'], 'approved')

        appr = img.latest_approval
        self.assertEqual(appr.cad_status, 'approved')
        self.assertEqual(appr.cad_reviewer, self.cad_user)
        self.assertEqual(appr.cad_comment, 'Pattern matches CAD template')

    # Test 5: CAD can decline
    def test_05_cad_can_decline(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        self.client.force_login(self.cad_user)
        decline_reason = "Left bolster seam allowance is insufficient."
        res = self.client.post(
            reverse('reject_design_image_api', args=[img.id]),
            json.dumps({'reason': decline_reason, 'change_type': 'major'}),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['status'], 'success')

        img.refresh_from_db()
        appr = img.latest_approval
        self.assertEqual(appr.cad_status, 'rejected')
        self.assertEqual(appr.cad_comment, decline_reason)
        self.assertEqual(img.approval_status, 'rejected')

    # Test 6: PTM can approve
    def test_06_ptm_can_approve(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        self.client.force_login(self.ptm_user)
        res = self.client.post(reverse('approve_design_image_api', args=[img.id]), {'comment': 'Pattern dimensions verified', 'change_type': 'minor'})
        self.assertEqual(res.status_code, 200)

        appr = img.latest_approval
        self.assertEqual(appr.ptm_status, 'approved')
        self.assertEqual(appr.ptm_reviewer, self.ptm_user)
        self.assertEqual(appr.ptm_comment, 'Pattern dimensions verified')

    # Test 7: PTM can decline
    def test_07_ptm_can_decline(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        self.client.force_login(self.ptm_user)
        decline_reason = "Airbag deploy seam notch must be 15mm from center."
        res = self.client.post(
            reverse('reject_design_image_api', args=[img.id]),
            json.dumps({'reason': decline_reason, 'change_type': 'major'}),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)

        img.refresh_from_db()
        appr = img.latest_approval
        self.assertEqual(appr.ptm_status, 'rejected')
        self.assertEqual(appr.ptm_comment, decline_reason)
        self.assertEqual(img.approval_status, 'rejected')

    # Test 8 & 9: CAD cannot submit PTM decision, PTM cannot submit CAD decision
    def test_08_09_reviewer_cannot_submit_other_reviewer_decision(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval, record_design_review_decision
        submit_design_for_approval(img, self.designer)

        # CAD approves -> only cad_status is affected, ptm_status remains pending
        self.client.force_login(self.cad_user)
        self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})
        appr = img.latest_approval
        self.assertEqual(appr.cad_status, 'approved')
        self.assertEqual(appr.ptm_status, 'pending')

        # CAD attempting to approve again gets 409 Conflict
        repeat_cad = self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})
        self.assertEqual(repeat_cad.status_code, 409)

    # Test 10: Designer cannot approve their own design
    def test_10_designer_cannot_approve_own_design(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        self.client.force_login(self.designer)
        res = self.client.post(reverse('approve_design_image_api', args=[img.id]))
        self.assertEqual(res.status_code, 403)

    # Test 11: Unauthorized user cannot approve design
    def test_11_unauthorized_user_cannot_approve_design(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        # Country Executive
        self.client.force_login(self.country_user)
        res_country = self.client.post(reverse('approve_design_image_api', args=[img.id]))
        self.assertEqual(res_country.status_code, 403)

        # PM Approver (not CAD or ED)
        self.client.force_login(self.pm_user)
        res_pm = self.client.post(reverse('approve_design_image_api', args=[img.id]))
        self.assertEqual(res_pm.status_code, 403)

    # Test 12: Remarks are optional, but classification is required.
    def test_12_decline_without_classification_is_rejected(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        self.client.force_login(self.cad_user)
        res = self.client.post(
            reverse('reject_design_image_api', args=[img.id]),
            json.dumps({'reason': '   '}),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 400)

        # Image remains pending
        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'pending')

    @patch('management.services.push_notifications.send_push_to_user')
    def test_optional_remarks_all_reviewers_and_submission_paths(self, push):
        """JSON, form APIs and detail forms share optional, lossless remarks."""
        from management.services.design_approvals import submit_design_for_approval

        for stage, reviewer in [('cad', self.cad_user), ('ptm', self.ptm_user)]:
            for decision in ('approved', 'rejected'):
                for remarks in ('', '  Stitch seam\n  align edges.  '):
                    for path in ('json', 'form', 'detail'):
                        with self.subTest(stage=stage, decision=decision, remarks=remarks, path=path):
                            img = PatternDesignImage.objects.create(
                                vehicle=self.vehicle, uploaded_by=self.designer,
                                image='pattern_designs/optional-remarks.obj',
                                title=f'Optional {stage} {decision} {path} {bool(remarks)}',
                            )
                            submit_design_for_approval(img, self.designer)
                            classification = 'major' if remarks else 'minor'
                            payload = {'stage': stage, 'change_type': classification, 'comment': remarks}
                            endpoint = reverse(
                                'approve_design_image_api' if decision == 'approved' else 'reject_design_image_api',
                                args=[img.id],
                            )
                            self.client.force_login(reviewer)
                            push.reset_mock()
                            with self.captureOnCommitCallbacks(execute=True):
                                if path == 'json':
                                    response = self.client.post(endpoint, json.dumps(payload), content_type='application/json')
                                elif path == 'form':
                                    # Preserve the existing rejection API's reason alias too.
                                    if decision == 'rejected':
                                        payload['reason'] = payload.pop('comment')
                                    response = self.client.post(endpoint, payload)
                                else:
                                    endpoint = reverse('design_approval_detail', args=[img.id])
                                    response = self.client.post(endpoint, dict(payload, action='review', decision=decision))
                                push.assert_not_called()  # Delivery happens only after commit.
                            self.assertEqual(response.status_code, 302 if path == 'detail' else 200)
                            approval = img.latest_approval
                            self.assertEqual(getattr(approval, f'{stage}_status'), decision)
                            self.assertEqual(getattr(approval, f'{stage}_comment'), remarks)
                            self.assertEqual(getattr(approval, f'{stage}_change_type'), classification)
                            self.assertEqual(getattr(approval, f'{stage}_reviewer'), reviewer)
                            self.assertIsNotNone(getattr(approval, f'{stage}_decided_at'))
                            for other in {'cad', 'ptm'} - {stage}:
                                self.assertEqual(getattr(approval, f'{other}_status'), 'pending')
                                self.assertEqual(getattr(approval, f'{other}_change_type'), '')
                            img.refresh_from_db()
                            self.assertEqual(img.approval_status, 'rejected' if decision == 'rejected' else 'pending')
                            notifications = Notification.objects.filter(design_image=img, recipient=self.designer)
                            self.assertEqual(notifications.count(), 1)
                            self.assertFalse(Notification.objects.filter(design_image=img, recipient=self.other_designer).exists())
                            self.assertIn(stage.upper(), notifications.get().title)
                            if remarks:
                                self.assertIn(remarks, notifications.get().message)
                            else:
                                self.assertNotIn('Comment:', notifications.get().message)
                            push.assert_called_once()
                            self.assertEqual(push.call_args.args[0], self.designer)
                            self.assertEqual(push.call_args.kwargs['url'], reverse('design_approval_detail', args=[img.id]))
                            self.assertNotIn('Stitch seam', push.call_args.args[2])
                            self.assertEqual(ActivityLog.objects.filter(
                                user=reviewer, action=f'design_{decision}_{stage}',
                                object_type='Design Image', object_name__startswith=img.title,
                            ).count(), 1)
                            # Repeated/stale requests cannot overwrite the decision or notify twice.
                            if path != 'detail':
                                with self.captureOnCommitCallbacks(execute=True):
                                    repeat = self.client.post(endpoint, {'stage': stage, 'change_type': 'minor', 'comment': 'Overwrite'})
                                self.assertEqual(repeat.status_code, 409)
                                approval.refresh_from_db()
                                self.assertEqual(getattr(approval, f'{stage}_comment'), remarks)
                                self.assertEqual(getattr(approval, f'{stage}_change_type'), classification)
                                push.assert_called_once()
                                self.assertEqual(notifications.count(), 1)
                            self.client.force_login(self.designer)
                            detail = self.client.get(reverse('design_approval_detail', args=[img.id]))
                            self.assertEqual(detail.status_code, 200)
                            self.assertContains(detail, classification.title() + ' Change')
                            if remarks:
                                self.assertContains(detail, remarks.strip())
                            self.assertNotContains(detail, f'id="{stage}ReviewForm"')

    def test_review_rejects_missing_decision_and_csrf(self):
        from django.test import Client
        from django.core.exceptions import ValidationError
        from management.services.design_approvals import record_design_review_decision, submit_design_for_approval

        img = self._create_sample_design_image()
        submit_design_for_approval(img, self.designer)
        with self.assertRaises(ValidationError):
            record_design_review_decision(img, self.cad_user, '', change_type='minor')
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.cad_user)
        response = csrf_client.post(reverse('reject_design_image_api', args=[img.id]), {'change_type': 'minor'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(img.latest_approval.cad_status, 'pending')

    # Test 13 & 14: CAD and PTM comments are visible to submitting Designer
    def test_13_14_cad_and_ptm_comments_visible_to_submitting_designer(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        # CAD approves with comment
        self.client.force_login(self.cad_user)
        self.client.post(reverse('approve_design_image_api', args=[img.id]), {'comment': 'CAD approved dimensions.', 'change_type': 'minor'})

        # PTM declines with comment
        self.client.force_login(self.ptm_user)
        self.client.post(
            reverse('reject_design_image_api', args=[img.id]),
            json.dumps({'reason': 'PTM requires seat belt cut modification.', 'change_type': 'major'}),
            content_type='application/json'
        )

        # Designer visits review detail page
        self.client.force_login(self.designer)
        res = self.client.get(reverse('design_approval_detail', args=[img.id]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'CAD approved dimensions.')
        self.assertContains(res, 'PTM requires seat belt cut modification.')

    # Test 15 & 16: CAD and PTM decisions notify submitting Designer
    @patch('management.services.push_notifications.send_push_to_user')
    def test_15_16_cad_and_ptm_decisions_notify_submitting_designer(self, mock_push):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        # CAD approves
        self.client.force_login(self.cad_user)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('approve_design_image_api', args=[img.id]), {'comment': 'Looks solid.', 'change_type': 'minor'})

        cad_notif = Notification.objects.filter(recipient=self.designer, design_image=img).latest('created_at')
        self.assertIn('CAD', cad_notif.title)

        # PTM declines
        self.client.force_login(self.ptm_user)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse('reject_design_image_api', args=[img.id]),
                json.dumps({'reason': 'Adjust margin.', 'change_type': 'major'}),
                content_type='application/json'
            )

        ptm_notif = Notification.objects.filter(recipient=self.designer, design_image=img).latest('created_at', 'id')
        self.assertIn('PTM', ptm_notif.title)

        # Web Push mock verified for designer
        pushed_users = [(call.kwargs.get('user') or (call.args[0] if call.args else None)) for call in mock_push.call_args_list]
        self.assertIn(self.designer, pushed_users)

    # Test 17 & 18: Single approval alone does NOT fully approve design
    def test_17_18_single_approval_alone_does_not_fully_approve(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        # CAD approves alone
        self.client.force_login(self.cad_user)
        self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})
        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'pending')
        self.assertEqual(img.latest_approval.status, 'partially_approved')

        # Reset and test PTM alone
        img2 = self._create_sample_design_image()
        submit_design_for_approval(img2, self.designer)
        self.client.force_login(self.ptm_user)
        self.client.post(reverse('approve_design_image_api', args=[img2.id]), {'change_type': 'minor'})
        img2.refresh_from_db()
        self.assertEqual(img2.approval_status, 'pending')
        self.assertEqual(img2.latest_approval.status, 'partially_approved')

    # Test 19: Both CAD and PTM approval results in overall approved state
    def test_19_both_cad_and_ptm_approval_results_in_overall_approved(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        self.client.force_login(self.cad_user)
        self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})

        self.client.force_login(self.ptm_user)
        self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})

        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'approved')
        self.assertEqual(img.latest_approval.status, 'approved')

    # Test 20: Either CAD or PTM decline results in changes-required state
    def test_20_either_decline_results_in_changes_required(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.designer)

        # CAD approves, PTM declines
        self.client.force_login(self.cad_user)
        self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})

        self.client.force_login(self.ptm_user)
        self.client.post(
            reverse('reject_design_image_api', args=[img.id]),
            json.dumps({'reason': 'Thickness wrong', 'change_type': 'major'}),
            content_type='application/json'
        )

        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'rejected')
        self.assertEqual(img.latest_approval.status, 'rejected')

    # Test 21: Designer resubmission notifies both CAD and ED
    @patch('management.services.push_notifications.send_push_to_user')
    def test_21_designer_resubmission_notifies_both_cad_and_ed(self, mock_push):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval, record_design_review_decision
        submit_design_for_approval(img, self.designer)
        record_design_review_decision(img, self.cad_user, 'rejected', 'Fix outer border', change_type='major')

        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'rejected')

        # Designer resubmits
        self.client.force_login(self.designer)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(reverse('resubmit_design_image_api', args=[img.id]))
        self.assertEqual(res.status_code, 200)

        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'pending')
        self.assertEqual(img.latest_approval.cycle, 2)
        self.assertEqual(img.latest_approval.cad_status, 'pending')
        self.assertEqual(img.latest_approval.ptm_status, 'pending')

        # Both CAD and PTM received new notification
        notifs = Notification.objects.filter(design_image=img, title='Design Resubmitted for Approval')
        recipients = set(notifs.values_list('recipient__username', flat=True))
        self.assertIn(self.cad_user.username, recipients)
        self.assertIn(self.ptm_user.username, recipients)

    # Test 22: Old review comments/history are not incorrectly treated as approval of a new revision
    def test_22_old_history_preserved_and_does_not_approve_new_revision(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval, record_design_review_decision
        submit_design_for_approval(img, self.designer)

        # CAD approved in Cycle 1, PTM rejected in Cycle 1
        record_design_review_decision(img, self.cad_user, 'approved', 'CAD approved in rev 1', change_type='minor')
        record_design_review_decision(img, self.ptm_user, 'rejected', 'PTM rejected in rev 1', change_type='major')

        # Designer resubmits -> Cycle 2
        submit_design_for_approval(img, self.designer, is_resubmission=True)

        img.refresh_from_db()
        self.assertEqual(img.latest_approval.cycle, 2)
        self.assertEqual(img.latest_approval.cad_status, 'pending')
        self.assertEqual(img.latest_approval.ptm_status, 'pending')

        # Cycle 1 is preserved
        cycle1 = img.approval_requests.get(cycle=1)
        self.assertEqual(cycle1.cad_status, 'approved')
        self.assertEqual(cycle1.cad_comment, 'CAD approved in rev 1')
        self.assertEqual(cycle1.ptm_status, 'rejected')
        self.assertEqual(cycle1.ptm_comment, 'PTM rejected in rev 1')

        # Current overall status is pending (NOT approved by CAD's cycle 1 approval)
        self.assertEqual(img.approval_status, 'pending')

    # Test 23: Web Push failure does not prevent approval/decline from being saved
    @patch('management.services.push_notifications.send_push_to_user', side_effect=Exception('Network error'))
    def test_23_push_failure_does_not_break_review_operation(self, mock_push):
        from management.services.design_approvals import submit_design_for_approval
        for endpoint, decision in [('approve_design_image_api', 'approved'), ('reject_design_image_api', 'rejected')]:
            with self.subTest(decision=decision):
                img = self._create_sample_design_image()
                submit_design_for_approval(img, self.designer)
                self.client.force_login(self.cad_user)
                with self.captureOnCommitCallbacks(execute=True):
                    res = self.client.post(reverse(endpoint, args=[img.id]), {'change_type': 'minor'})
                self.assertEqual(res.status_code, 200)
                img.refresh_from_db()
                self.assertEqual(img.latest_approval.cad_status, decision)
                self.assertEqual(Notification.objects.filter(design_image=img, recipient=self.designer).count(), 1)

    # Test 24: In-app notification remains available even if Web Push is unavailable
    @patch('management.services.push_notifications.is_web_push_configured', return_value=False)
    def test_24_in_app_notification_available_when_push_unconfigured(self, mock_configured):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval, record_design_review_decision
        submit_design_for_approval(img, self.designer)

        with self.captureOnCommitCallbacks(execute=True):
            record_design_review_decision(img, self.cad_user, 'approved', 'Looks good', change_type='minor')

        notif = Notification.objects.filter(recipient=self.designer, design_image=img).first()
        self.assertIsNotNone(notif)
        self.assertIn('CAD Review Completed', notif.title)

    # Test 25: Only submitting Designer receives reviewer-result notification
    def test_25_only_submitting_designer_receives_reviewer_result_notification(self):
        img = self._create_sample_design_image(uploaded_by=self.designer)
        from management.services.design_approvals import submit_design_for_approval, record_design_review_decision
        submit_design_for_approval(img, self.designer)

        record_design_review_decision(img, self.cad_user, 'approved', 'Approved!', change_type='minor')

        # Submitting designer received notification
        self.assertTrue(Notification.objects.filter(recipient=self.designer, design_image=img).exists())

        # Other designer did NOT receive notification
        self.assertFalse(Notification.objects.filter(recipient=self.other_designer, design_image=img).exists())

    # Test 26: CAD rejects then ED approves: CAD is correctly credited as rejecter
    def test_26_cad_rejects_ed_approves_rejection_attribution(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval, record_design_review_decision
        submit_design_for_approval(img, self.designer)

        record_design_review_decision(img, self.cad_user, 'rejected', 'Wrong stitch line', change_type='major')
        record_design_review_decision(img, self.ptm_user, 'approved', 'Engineering geometry is fine', change_type='minor')

        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'rejected')
        self.assertEqual(img.rejected_by, self.cad_user)
        self.assertEqual(img.rejection_reason, 'Wrong stitch line')
        approval = img.latest_approval
        self.assertEqual(approval.cad_status, 'rejected')
        self.assertEqual(approval.ptm_status, 'approved')
        self.assertEqual(approval.cad_comment, 'Wrong stitch line')
        self.assertEqual(approval.ptm_comment, 'Engineering geometry is fine')

    # Test 27: Both CAD and PTM reject: both comments combined in rejection_reason
    def test_27_both_cad_and_ptm_reject_combines_comments(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval, record_design_review_decision
        submit_design_for_approval(img, self.designer)

        record_design_review_decision(img, self.cad_user, 'rejected', 'CAD issue', change_type='major')
        record_design_review_decision(img, self.ptm_user, 'rejected', 'PTM issue', change_type='major')

        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'rejected')
        self.assertIn('CAD: CAD issue', img.rejection_reason)
        self.assertIn('PTM: PTM issue', img.rejection_reason)

    # Test 28: CAD rejects first, PTM still sees item in pending queue
    def test_28_cad_rejects_first_item_remains_pending_for_ptm_queue(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval, record_design_review_decision
        submit_design_for_approval(img, self.designer)

        record_design_review_decision(img, self.cad_user, 'rejected', 'CAD rejected first', change_type='major')

        self.client.force_login(self.ptm_user)
        res = self.client.get(reverse('approvals_list') + '?stage=designer&status=my_pending')
        self.assertEqual(res.status_code, 200)
        self.assertIn(img.pk, [item['id'] for item in res.context['designer_items']])

    # Test 29: Resubmit with new photo replaces image and resets cycle
    def test_29_resubmit_with_new_photo(self):
        img = self._create_sample_design_image()
        from management.services.design_approvals import submit_design_for_approval, record_design_review_decision
        submit_design_for_approval(img, self.designer)
        record_design_review_decision(img, self.cad_user, 'rejected', 'Needs thicker margin', change_type='major')

        new_photo = SimpleUploadedFile(
            'revised_cushion.jpg',
            b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t\x08\n\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a\x1f\x1e\x1d\x1a\x1c\x1c $.\' ",#\x1c\x1c(7),01444\x1f\'9=82<.342\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xc4\x00\x1f\x00\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xbf\x00\xff\xd9',
            content_type='image/jpeg'
        )

        self.client.force_login(self.designer)
        res = self.client.post(
            reverse('resubmit_design_image_api', args=[img.id]),
            {'image': new_photo, 'title': 'Revised Cushion Front'},
        )
        self.assertEqual(res.status_code, 200)
        img.refresh_from_db()
        self.assertEqual(img.title, 'Revised Cushion Front')
        self.assertEqual(img.latest_approval.cycle, 2)
        self.assertEqual(img.latest_approval.cad_status, 'pending')
        self.assertEqual(img.latest_approval.ptm_status, 'pending')
        self.assertEqual(img.approval_status, 'pending')
        self.assertEqual(img.approval_status, 'pending')

    @patch('management.services.push_notifications.send_push_to_user')
    def test_upload_retry_returns_same_image_without_duplicate_notifications(self, mock_push):
        tiny_gif = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        self.client.force_login(self.designer)
        url = reverse('upload_vehicle_design_images_api', args=[self.vehicle.pk])
        def upload():
            return self.client.post(
                url,
                {'images': SimpleUploadedFile('retry.gif', tiny_gif, content_type='image/gif')},
                HTTP_X_UPLOAD_ID='audit-retry-123',
            )
        with self.captureOnCommitCallbacks(execute=True):
            first = upload()
        with self.captureOnCommitCallbacks(execute=True):
            second = upload()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()['images'][0]['id'], second.json()['images'][0]['id'])
        self.assertEqual(PatternDesignImage.objects.filter(vehicle=self.vehicle).count(), 1)
        self.assertEqual(Notification.objects.filter(design_image_id=first.json()['images'][0]['id']).count(), 2)
        self.assertEqual(mock_push.call_count, 2)

    @patch('management.views.submit_design_for_approval', side_effect=RuntimeError('simulated failure'))
    def test_failed_upload_rolls_back_records_and_reports_server_error(self, unused_mock):
        tiny_gif = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        self.client.force_login(self.designer)
        response = self.client.post(
            reverse('upload_vehicle_design_images_api', args=[self.vehicle.pk]),
            {'images': SimpleUploadedFile('failure.gif', tiny_gif, content_type='image/gif')},
            HTTP_X_UPLOAD_ID='audit-failure-123',
        )
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('session', response.json()['message'].lower())
        self.assertFalse(PatternDesignImage.objects.filter(vehicle=self.vehicle).exists())
        self.assertFalse(Notification.objects.filter(notification_type='design_approval').exists())

    def test_stale_resubmit_does_not_create_another_cycle(self):
        from management.services.design_approvals import submit_design_for_approval, record_design_review_decision
        image = self._create_sample_design_image()
        submit_design_for_approval(image, self.designer)
        record_design_review_decision(image, self.cad_user, 'rejected', 'Needs revision', change_type='major')
        self.client.force_login(self.designer)
        url = reverse('resubmit_design_image_api', args=[image.pk])
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(self.client.post(url).status_code, 409)
        self.assertEqual(image.approval_requests.count(), 2)

    def test_pending_design_download_and_review_are_role_scoped(self):
        from management.services.design_approvals import submit_design_for_approval
        image = self._create_sample_design_image()
        submit_design_for_approval(image, self.designer)
        self.client.force_login(self.other_designer)
        self.assertEqual(self.client.get(reverse('design_approval_detail', args=[image.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('pattern_design_image_download', args=[image.pk])).status_code, 404)
        self.client.force_login(self.country_user)
        self.assertEqual(self.client.get(reverse('design_approvals_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('design_approval_detail', args=[image.pk])).status_code, 403)

    def test_prefetched_review_matrix_avoids_per_card_queries(self):
        images = [PatternDesignImage.objects.create(
            vehicle=self.vehicle, image=f'pattern_designs/audit-{index}.png',
            uploaded_by=self.designer, approval_status='pending',
        ) for index in range(12)]
        for image in images:
            PatternDesignApproval.objects.create(design_image=image, designer=self.designer, cycle=1)
        prefetched = list(PatternDesignImage.objects.filter(pk__in=[image.pk for image in images]).prefetch_related('approval_requests'))
        with CaptureQueriesContext(connection) as previous_pattern:
            for image in prefetched:
                image.approval_requests.order_by('-cycle').first()
        with CaptureQueriesContext(connection) as current_pattern:
            for image in prefetched:
                self.assertIsNotNone(image.latest_approval)
                self.assertEqual(image.current_cad_status, 'pending')
                self.assertEqual(image.current_ptm_status, 'pending')
        self.assertEqual(len(previous_pattern), 12)
        self.assertEqual(len(current_pattern), 0)
