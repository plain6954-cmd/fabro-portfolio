from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from management.models import (
    ActivityLog, Notification,
    PatternDesignFolder,
    ApprovalRoles, Brand, Model, PatternDesignApproval,
    PatternDesignImage, SubModel, WorkflowRoles, YearRange,
)


class ReferenceDesignUploadTests(TestCase):
    def setUp(self):
        self.storage = patch(
            'django.core.files.storage.default_storage.save',
            side_effect=lambda name, content, max_length=None: name,
        )
        self.storage.start()
        self.addCleanup(self.storage.stop)

        User = get_user_model()

        self.superuser = User.objects.create_superuser(
            username='ref_superuser', email='super@example.invalid', password='testpass'
        )

        self.designer = User.objects.create_user(username='ref_designer')
        self.designer.workflow_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        self.designer.workflow_profile.save()

        self.admin = User.objects.create_user(username='ref_admin')
        self.admin.workflow_profile.role = WorkflowRoles.ADMIN
        # A retained approver value must not skip any stage for an Admin upload.
        self.admin.workflow_profile.approval_role = ApprovalRoles.CAD
        self.admin.workflow_profile.save()

        self.reviewers = []
        for role in (ApprovalRoles.MD, ApprovalRoles.CAD, ApprovalRoles.ED):
            user = User.objects.create_user(username='ref_' + role.lower())
            user.workflow_profile.role = WorkflowRoles.APPROVER
            user.workflow_profile.approval_role = role
            user.workflow_profile.save()
            self.reviewers.append(user)

        self.ptm = User.objects.create_user(username='ref_ptm')
        self.ptm.workflow_profile.role = WorkflowRoles.APPROVER
        self.ptm.workflow_profile.approval_role = ApprovalRoles.PTM
        self.ptm.workflow_profile.save()
        self.active_reviewers = [self.reviewers[1], self.ptm]

        self.pm = User.objects.create_user(username='ref_pm')
        self.pm.workflow_profile.role = WorkflowRoles.APPROVER
        self.pm.workflow_profile.approval_role = ApprovalRoles.PM
        self.pm.workflow_profile.save()

        self.om = User.objects.create_user(username='ref_om')
        self.om.workflow_profile.role = WorkflowRoles.APPROVER
        self.om.workflow_profile.approval_role = ApprovalRoles.OM
        self.om.workflow_profile.save()

        brand = Brand.objects.create(name='Reference Test Brand')
        model = Model.objects.create(brand=brand, name='Reference Test Model')
        submodel = SubModel.objects.create(model=model, name='Reference Test Submodel')
        self.vehicle = YearRange.objects.create(
            sub_model=submodel, year_start=2025, year_end=2026,
            layout_code='REF-TEST',
        )
        self.url = reverse('upload_vehicle_design_images_api', args=[self.vehicle.pk])

    def upload(self, user, reference, name='sample.obj'):
        self.client.force_login(user)
        return self.client.post(self.url, {
            'is_reference': '1' if reference else '0',
            'images': SimpleUploadedFile(name, b'v 0 0 0\n', content_type='application/octet-stream'),
        })

    def test_reference_upload_permissions_and_no_approval(self):
        for user in [self.superuser] + self.reviewers:
            with self.subTest(user=user.username):
                response = self.upload(user, True)
                self.assertEqual(response.status_code, 200)
                image = PatternDesignImage.objects.latest('pk')
                self.assertTrue(image.is_reference)
                self.assertEqual(PatternDesignApproval.objects.filter(design_image=image).count(), 0)

        for user in (self.designer, self.pm, self.om):
            with self.subTest(user=user.username):
                self.assertEqual(self.upload(user, True).status_code, 403)

    @patch('management.services.push_notifications.send_push_to_user')
    def test_seven_upload_roles_visibility_endpoints_and_existing_notifications(self, push):
        from django.core.exceptions import PermissionDenied
        from management.services.design_approvals import record_design_review_decision

        folder = PatternDesignFolder.objects.create(vehicle=self.vehicle, name='Role upload tests')
        self.assertFalse(self.admin.is_superuser)
        self.assertFalse(self.admin.is_staff)
        for user in [self.designer, self.pm, self.om, self.admin] + self.active_reviewers + [self.reviewers[0], self.reviewers[2]]:
            self.client.force_login(user)
            page = self.client.get(reverse('car_details'), {'vehicle_id': self.vehicle.pk})
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, 'id="btnUpload3DDesigns"', count=1)
            self.assertContains(page, 'id="design3DUploadInput"', count=1)
            self.assertEqual(page.context['is_designer'], user == self.designer)
            for url in (self.url, reverse('upload_design_images_api', args=[folder.pk])):
                with self.subTest(user=user.username, url=url):
                    push.reset_mock()
                    with self.captureOnCommitCallbacks(execute=True):
                        response = self.client.post(url, {
                            'is_reference': '0',
                            'images': SimpleUploadedFile('role-design.obj', b'v 0 0 0', content_type='application/octet-stream'),
                        })
                        push.assert_not_called()
                    self.assertEqual(response.status_code, 200)
                    image = PatternDesignImage.objects.get(pk=response.json()['images'][0]['id'])
                    self.assertEqual(image.uploaded_by, user)
                    self.assertFalse(image.is_reference)
                    self.assertEqual(image.approval_status, 'pending')
                    approval = image.latest_approval
                    self.assertEqual(approval.designer, user)
                    self.assertEqual((approval.cad_status, approval.ptm_status, approval.ed_status, approval.md_status),
                                     ('pending', 'pending', 'not_required', 'not_required'))
                    expected = {reviewer.pk for reviewer in self.active_reviewers}
                    notifications = Notification.objects.filter(design_image=image)
                    self.assertEqual(set(notifications.values_list('recipient_id', flat=True)), expected)
                    self.assertEqual(notifications.count(), len(expected))
                    self.assertEqual(push.call_count, len(expected))
                    self.assertEqual({call.args[0].pk for call in push.call_args_list}, expected)
                    for call in push.call_args_list:
                        self.assertEqual(call.kwargs['url'], reverse('design_approval_detail', args=[image.pk]))
                    self.assertEqual(ActivityLog.objects.filter(user=user, action='submitted', object_type='Design Image').count(),
                                     1 if url == self.url else 2)
                    from django.core.exceptions import ValidationError
                    if user in (self.reviewers[0], self.reviewers[2]):
                        with self.assertRaises(ValidationError):
                            record_design_review_decision(image, user, 'approved', change_type='minor')
                    elif user in self.active_reviewers:
                        other_stage = 'ptm' if user == self.active_reviewers[0] else 'cad'
                        with self.assertRaises(PermissionDenied):
                            record_design_review_decision(image, user, 'approved', stage=other_stage, change_type='minor')
                    else:
                        with self.assertRaises(PermissionDenied):
                            record_design_review_decision(image, user, 'approved', change_type='minor')

    def test_other_roles_cannot_see_or_use_design_upload(self):
        User = get_user_model()
        self.superuser.workflow_profile.role = WorkflowRoles.COUNTRY_EXECUTIVE
        self.superuser.workflow_profile.approval_role = ApprovalRoles.CAD
        self.superuser.workflow_profile.save()
        users = [self.superuser]
        for role in (WorkflowRoles.COUNTRY_EXECUTIVE, WorkflowRoles.FACTORY_VIEWER,
                     WorkflowRoles.FACTORY_EXECUTIVE, WorkflowRoles.FACTORY_COMPLAINT_REGISTRAR, WorkflowRoles.APPROVER):
            user = User.objects.create_user(username='upload_denied_' + role)
            profile = user.workflow_profile
            profile.role = role
            # A stale approval role on a non-approver must not grant upload access.
            profile.approval_role = '' if role == WorkflowRoles.APPROVER else ApprovalRoles.CAD
            profile.save()
            users.append(user)
        folder = PatternDesignFolder.objects.create(vehicle=self.vehicle, name='Denied uploads')
        for user in users:
            with self.subTest(user=user.username):
                self.client.force_login(user)
                page = self.client.get(reverse('car_details'))
                self.assertEqual(page.status_code, 200)
                self.assertNotContains(page, 'id="btnUpload3DDesigns"')
                self.assertEqual(self.upload(user, False).status_code, 403)
                self.assertEqual(self.client.post(reverse('upload_design_images_api', args=[folder.pk]), {}).status_code, 403)
        from management.views import _can_upload_3d_designs
        for user in (self.pm, self.admin):
            user.is_active = False
            user.save(update_fields=['is_active'])
            self.assertFalse(_can_upload_3d_designs(user))
        self.client.logout()
        self.assertEqual(self.client.post(self.url, {}).status_code, 302)

    def test_upload_access_does_not_grant_review_rights_or_block_complaint_reviews(self):
        self.upload(self.designer, False)
        image = PatternDesignImage.objects.latest('pk')
        for user in (self.pm, self.om):
            self.client.force_login(user)
            self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[image.pk]), {'change_type': 'minor'}).status_code, 403)
        # Reaching the lookup (404) preserves complaint-review access for approvers.
        for user in [self.pm, self.om] + self.reviewers:
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse('approval_review', args=[999999])).status_code, 404)
        self.client.force_login(self.designer)
        self.assertEqual(self.client.get(reverse('approval_review', args=[999999])).status_code, 403)

    @patch('management.services.push_notifications.send_push_to_user', side_effect=RuntimeError('offline'))
    def test_new_uploader_push_failure_does_not_break_upload(self, push):
        for user in (self.pm, self.admin):
            with self.subTest(user=user.username):
                push.reset_mock()
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.upload(user, False)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(push.call_count, 2)

    def test_om_notification_destination_and_pending_gallery_are_readable(self):
        self.upload(self.om, False)
        image = PatternDesignImage.objects.latest('pk')
        self.assertEqual(self.client.get(reverse('design_approval_detail', args=[image.pk])).status_code, 200)
        gallery = self.client.get(reverse('get_design_folders_api'), {'vehicle_id': self.vehicle.pk}).json()
        self.assertIn(image.pk, {entry['id'] for entry in gallery['design_files']})

    def test_new_uploaders_still_require_valid_files_and_csrf(self):
        from django.test import Client
        for user in (self.pm, self.admin):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                for filename, content in [('unsafe.exe', b'content'), ('empty.obj', b'')]:
                    with self.subTest(filename=filename):
                        response = self.client.post(self.url, {'images': SimpleUploadedFile(filename, content)})
                        self.assertEqual(response.status_code, 400)
                self.assertEqual(self.client.post(self.url, {}).status_code, 400)
                files = [SimpleUploadedFile(f'file{i}.obj', b'v 0 0 0') for i in range(11)]
                self.assertEqual(self.client.post(self.url, {'images': files}).status_code, 400)
                csrf_client = Client(enforce_csrf_checks=True)
                csrf_client.force_login(user)
                self.assertEqual(csrf_client.post(self.url, {'images': SimpleUploadedFile('safe.obj', b'v 0 0 0')}).status_code, 403)
        self.assertFalse(PatternDesignImage.objects.exists())

    @patch('management.services.push_notifications.send_push_to_user')
    def test_new_uploaders_receive_existing_review_result_notifications(self, push):
        for uploader in (self.pm, self.om, self.admin):
            with self.subTest(uploader=uploader.username):
                self.upload(uploader, False)
                image = PatternDesignImage.objects.latest('pk')
                self.client.force_login(self.reviewers[1])  # Existing CAD reviewer.
                push.reset_mock()
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(reverse('approve_design_image_api', args=[image.pk]), {'change_type': 'minor'})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Notification.objects.filter(design_image=image, recipient=uploader).count(), 1)
                push.assert_called_once()
                self.assertEqual(push.call_args.args[0], uploader)
                self.assertEqual(push.call_args.kwargs['url'], reverse('design_approval_detail', args=[image.pk]))

    @patch('management.services.push_notifications.send_push_to_user')
    def test_admin_upload_requires_independent_reviews_through_existing_endpoints(self, push):
        self.assertEqual(self.upload(self.admin, False).status_code, 200)
        image = PatternDesignImage.objects.latest('pk')
        approval = image.latest_approval
        for stage in ('cad', 'ptm', 'ed', 'md'):
            self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[image.pk]), {
                'stage': stage, 'change_type': 'minor',
            }).status_code, 403)
        for index, reviewer in enumerate(self.active_reviewers):
            role = reviewer.workflow_profile.approval_role.lower()
            comment = '  Keep these remarks exactly.\n' if index == 1 else ''
            change_type = 'major' if index == 1 else 'minor'
            self.client.force_login(reviewer)
            response = self.client.post(reverse('approve_design_image_api', args=[image.pk]), {
                'change_type': change_type, 'comment': comment,
            })
            self.assertEqual(response.status_code, 200)
            approval.refresh_from_db()
            image.refresh_from_db()
            self.assertEqual(image.approval_status, 'approved' if index == 1 else 'pending')
            self.assertEqual(getattr(approval, role + '_reviewer'), reviewer)
            self.assertIsNotNone(getattr(approval, role + '_decided_at'))
            self.assertEqual(getattr(approval, role + '_comment'), comment)
            self.assertEqual(getattr(approval, role + '_change_type'), change_type)
            for prior in self.active_reviewers[:index + 1]:
                self.assertEqual(getattr(approval, prior.workflow_profile.approval_role.lower() + '_status'), 'approved')

    @patch('management.services.push_notifications.send_push_to_user')
    def test_required_stages_complete_for_every_uploader_role(self, push):
        from django.core.exceptions import PermissionDenied, ValidationError
        from management.services.design_approvals import record_design_review_decision, submit_design_for_approval

        for uploader in [self.designer, self.om, self.pm, self.admin] + self.active_reviewers + [self.reviewers[0], self.reviewers[2]]:
            with self.subTest(uploader=uploader.username):
                self.upload(uploader, False)
                image = PatternDesignImage.objects.latest('pk')
                approval = image.latest_approval
                self.assertEqual((approval.cad_status, approval.ptm_status, approval.ed_status, approval.md_status),
                                 ('pending', 'pending', 'not_required', 'not_required'))
                self.assertEqual(image.approval_status, 'pending')
                self.assertEqual(approval.status, 'pending')
                other_stage = 'ptm' if uploader == self.active_reviewers[0] else 'cad'
                with self.assertRaises(PermissionDenied if uploader not in (self.reviewers[0], self.reviewers[2]) or other_stage else ValidationError):
                    record_design_review_decision(image, uploader, 'approved', stage=other_stage, change_type='minor')
                with self.assertRaises(ValidationError):
                    record_design_review_decision(image, self.reviewers[2], 'approved', change_type='minor')
                for index, reviewer in enumerate(self.active_reviewers):
                    record_design_review_decision(image, reviewer, 'approved', 'Optional review text', change_type='major')
                    image.refresh_from_db()
                    self.assertEqual(image.approval_status, 'approved' if index == 1 else 'pending')
                    approval.refresh_from_db()
                    self.assertEqual(approval.status, 'approved' if index == 1 else 'partially_approved')
                approval.refresh_from_db()
                self.assertEqual(approval.status, 'approved')
                self.assertEqual((approval.cad_status, approval.ptm_status), ('approved', 'approved'))
                # Replaying submission does not re-route or reset the completed cycle.
                before = list(Notification.objects.filter(design_image=image).values_list('pk', flat=True))
                audit_count = ActivityLog.objects.count()
                completed = PatternDesignApproval.objects.filter(pk=approval.pk).values().get()
                with self.assertRaises(ValueError):
                    record_design_review_decision(image, self.active_reviewers[0], 'rejected', change_type='major')
                with self.assertRaises(ValidationError):
                    submit_design_for_approval(image, uploader, is_resubmission=True)
                self.assertEqual(submit_design_for_approval(image, uploader).pk, approval.pk)
                self.assertEqual(PatternDesignApproval.objects.filter(pk=approval.pk).values().get(), completed)
                self.assertEqual(ActivityLog.objects.count(), audit_count)
                image.refresh_from_db()
                self.assertEqual(image.approval_status, 'approved')
                self.assertEqual(list(Notification.objects.filter(design_image=image).values_list('pk', flat=True)), before)
                self.assertEqual(image.approval_requests.count(), 1)

    @patch('management.services.push_notifications.send_push_to_user')
    def test_required_rejection_dominates_earlier_and_later_approvals(self, push):
        from management.services.design_approvals import record_design_review_decision

        for uploader in [self.admin] + self.active_reviewers:
            for rejecter in self.active_reviewers:
                for rejection_first in (True, False):
                    with self.subTest(uploader=uploader.username, rejecter=rejecter.username, rejection_first=rejection_first):
                        self.assertEqual(self.upload(uploader, False).status_code, 200)
                        image = PatternDesignImage.objects.latest('pk')
                        approval = image.latest_approval
                        others = [reviewer for reviewer in self.active_reviewers if reviewer != rejecter]
                        ordered = [rejecter] + others if rejection_first else others + [rejecter]
                        rejected = False
                        for reviewer in ordered:
                            decision = 'rejected' if reviewer == rejecter else 'approved'
                            record_design_review_decision(image, reviewer, decision, change_type='minor')
                            rejected = rejected or decision == 'rejected'
                            image.refresh_from_db()
                            approval.refresh_from_db()
                            self.assertEqual(image.approval_status, 'rejected' if rejected else 'pending')
                            self.assertEqual(approval.status, 'rejected' if rejected else 'partially_approved')
                        self.assertEqual(image.rejected_by, rejecter)
                        self.assertEqual(image.rejection_reason, '')
                        self.assertIsNone(image.approved_by)
                        self.assertIsNone(image.approved_at)
                        for reviewer in self.active_reviewers:
                            role = reviewer.workflow_profile.approval_role.lower()
                            expected = 'rejected' if reviewer == rejecter else 'approved'
                            self.assertEqual(getattr(approval, role + '_status'), expected)
                        # Later approvals do not reopen, reset, or supersede this cycle.
                        self.assertEqual(image.approval_requests.count(), 1)
                        recorded = PatternDesignApproval.objects.filter(pk=approval.pk).values().get()
                        with self.assertRaises(ValueError):
                            record_design_review_decision(image, rejecter, 'approved', change_type='major')
                        self.assertEqual(PatternDesignApproval.objects.filter(pk=approval.pk).values().get(), recorded)

    @patch('management.services.push_notifications.send_push_to_user')
    def test_skipped_role_is_not_notified_or_reviewable_by_another_account(self, push):
        from management.services.design_approvals import submit_design_for_approval
        cad = self.reviewers[1]
        alternate = get_user_model().objects.create_user(username='alternate_cad')
        profile = alternate.workflow_profile
        profile.role, profile.approval_role = WorkflowRoles.APPROVER, ApprovalRoles.CAD
        profile.save()
        self.client.force_login(cad)
        def upload():
            return self.client.post(self.url, {'title': 'x' * 255, 'images': SimpleUploadedFile('retry.obj', b'v 0 0 0')}, HTTP_X_UPLOAD_ID='skip-stage-retry')
        with self.captureOnCommitCallbacks(execute=True):
            first = upload()
        with self.captureOnCommitCallbacks(execute=True):
            second = upload()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()['images'][0]['id'], second.json()['images'][0]['id'])
        image = PatternDesignImage.objects.get(pk=first.json()['images'][0]['id'])
        self.assertEqual(image.approval_requests.count(), 1)
        expected = {cad.pk, alternate.pk, self.ptm.pk}
        self.assertEqual(set(Notification.objects.filter(design_image=image).values_list('recipient_id', flat=True)), expected)
        self.assertEqual(push.call_count, 3)
        self.assertEqual({call.args[0].pk for call in push.call_args_list}, expected)
        self.assertFalse(ActivityLog.objects.filter(action='submitted', object_name__contains='Skipped').exists())
        self.assertEqual(image.latest_approval.cad_status, 'pending')
        self.assertEqual(image.latest_approval.ptm_status, 'pending')
        # Uploader holding CAD role can review CAD explicitly, but cannot approve PTM.
        self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[image.pk]), {'stage': 'ptm', 'change_type': 'minor'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[image.pk]), {'stage': 'cad', 'change_type': 'minor'}).status_code, 200)
        image.refresh_from_db()
        self.assertEqual(image.approval_status, 'pending')
        # Admin's multi-role capability still never bypasses the uploader identity check.
        profile = cad.workflow_profile
        profile.role = WorkflowRoles.ADMIN
        profile.save()
        self.client.force_login(cad)
        self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[image.pk]), {'stage': 'ptm', 'change_type': 'minor'}).status_code, 403)
        approval = image.latest_approval
        self.assertEqual(submit_design_for_approval(image, cad).pk, approval.pk)

    @patch('management.services.push_notifications.send_push_to_user')
    def test_rejection_and_resubmission_preserve_new_matrix_and_historical_records(self, push):
        from management.services.design_approvals import record_design_review_decision, submit_design_for_approval
        cad, ptm = self.reviewers[1], self.ptm
        self.upload(cad, False)
        image = PatternDesignImage.objects.latest('pk')
        record_design_review_decision(image, ptm, 'rejected', 'Revise seam', change_type='major')
        first = image.latest_approval
        self.assertEqual(first.status, 'rejected')
        timestamp = first.ptm_decided_at
        # A profile change must not alter the matrix chosen when resubmitted.
        profile = cad.workflow_profile
        profile.approval_role = ApprovalRoles.OM
        profile.save()
        push.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            second = submit_design_for_approval(image, cad, is_resubmission=True)
        self.assertEqual(second.cycle, 2)
        self.assertEqual((second.cad_status, second.ptm_status, second.ed_status, second.md_status), ('pending', 'pending', 'not_required', 'not_required'))
        self.assertEqual(push.call_count, 1)
        self.assertEqual({call.args[0].pk for call in push.call_args_list}, {ptm.pk})
        first.refresh_from_db()
        self.assertEqual((first.ptm_comment, first.ptm_decided_at, first.ptm_reviewer), ('Revise seam', timestamp, ptm))
        # Resubmit requires CAD and PTM approval again; Admin approves CAD explicitly.
        record_design_review_decision(image, self.admin, 'approved', stage='cad', change_type='minor')
        record_design_review_decision(image, ptm, 'approved', change_type='minor')
        image.refresh_from_db()
        self.assertEqual(image.approval_status, 'approved')
        # Preserved historical CAD/ED/MD record stays untouched on idempotent cycle-1 submit,
        # while a rejected historical record resubmits into a new CAD/PTM cycle.
        md = self.reviewers[0]
        legacy = PatternDesignImage.objects.create(vehicle=self.vehicle, image='pattern_designs/legacy.obj', uploaded_by=md)
        historical = PatternDesignApproval.objects.create(design_image=legacy, designer=md, cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending')
        submit_design_for_approval(legacy, md)
        historical.refresh_from_db()
        self.assertEqual((historical.cad_status, historical.ptm_status, historical.ed_status, historical.md_status), ('pending', 'not_required', 'pending', 'pending'))
        record_design_review_decision(legacy, md, 'rejected', 'Legacy issue', change_type='major')
        cycle2 = submit_design_for_approval(legacy, md, is_resubmission=True)
        self.assertEqual((cycle2.cad_status, cycle2.ptm_status, cycle2.ed_status, cycle2.md_status), ('pending', 'pending', 'not_required', 'not_required'))
        historical.refresh_from_db()
        self.assertEqual((historical.ptm_status, historical.md_status, historical.md_comment), ('not_required', 'rejected', 'Legacy issue'))

    def test_om_pm_all_design_states_details_media_and_mutation_denials(self):
        from django.core.files.base import ContentFile
        from django.core.files.storage import InMemoryStorage
        from django.utils import timezone
        storage = InMemoryStorage()
        media = b'private design media'
        storage.save('pattern_designs/read-only.png', ContentFile(media))
        images = []
        for uploader in [self.designer, self.om, self.pm] + self.reviewers:
            for status in ('pending', 'approved', 'rejected'):
                image = PatternDesignImage.objects.create(vehicle=self.vehicle, uploaded_by=uploader,
                    image='pattern_designs/read-only.png', thumbnail='pattern_design_thumbnails/read-only.webp',
                    title=f'{uploader.username} {status}.png', approval_status=status)
                PatternDesignApproval.objects.create(design_image=image, designer=uploader, status=status,
                    cad_status='approved', cad_reviewer=self.reviewers[1], cad_decided_at=timezone.now(),
                    cad_comment='CAD dimensions verified', cad_change_type='major',
                    ed_status='rejected' if status == 'rejected' else 'approved' if status == 'approved' else 'pending',
                    md_status='approved' if status == 'approved' else 'pending')
                images.append(image)
        expected = {image.pk for image in images}
        for viewer in (self.om, self.pm):
            self.client.force_login(viewer)
            gallery = self.client.get(reverse('get_design_folders_api'), {'vehicle_id': self.vehicle.pk}).json()
            self.assertEqual({item['id'] for item in gallery['design_files']}, expected)
            for image in images:
                with self.subTest(viewer=viewer.username, image=image.pk):
                    detail_url = reverse('design_approval_detail', args=[image.pk])
                    page = self.client.get(detail_url)
                    self.assertEqual(page.status_code, 200)
                    self.assertContains(page, 'CAD dimensions verified')
                    self.assertContains(page, 'Major Change')
                    self.assertContains(page, self.vehicle.serial_number)
                    self.assertContains(page, 'Reference Test Brand')
                    self.assertContains(page, 'id="designImageViewer"')
                    self.assertNotContains(page, 'name="decision"')
                    self.assertFalse(page.context['can_resubmit'])
                    with patch('management.views.design_file_storage', return_value=storage):
                        response = self.client.get(reverse('pattern_design_image_download', args=[image.pk]))
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response['Content-Type'], 'image/png')
                        directives = {part.strip() for part in response['Cache-Control'].split(',')}
                        self.assertTrue({'private', 'no-store'} <= directives)
                        self.assertNotIn('Location', response)
                        self.assertEqual(b''.join(response.streaming_content), media)
                    before = image.latest_approval.cad_comment
                    for endpoint in ('approve_design_image_api', 'reject_design_image_api', 'resubmit_design_image_api'):
                        self.assertEqual(self.client.post(reverse(endpoint, args=[image.pk]), {'change_type': 'minor'}).status_code, 403)
                    self.assertEqual(self.client.post(detail_url, {'action': 'review', 'decision': 'approved', 'change_type': 'minor'}).status_code, 403)
                    self.assertEqual(image.approval_requests.count(), 1)
                    self.assertEqual(image.latest_approval.cad_comment, before)
            for status in ('pending', 'approved', 'rejected', 'all'):
                page = self.client.get(reverse('design_approvals_list'), {'tab': status}, follow=True)
                self.assertEqual(page.status_code, 200)
                self.assertTrue(all(not item['can_review_by_user'] for item in page.context['designer_items']))

    def test_reference_and_design_gallery_separation(self):
        self.assertEqual(self.upload(self.superuser, True).status_code, 200)
        self.assertEqual(self.upload(self.designer, False).status_code, 200)

        self.client.force_login(self.superuser)
        response = self.client.get(
            reverse('get_design_folders_api'), {'vehicle_id': self.vehicle.pk}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        reference_ids = {item['id'] for item in data['reference_images']}
        design_ids = {item['id'] for item in data['design_files']}
        self.assertEqual(len(reference_ids), 1)
        self.assertEqual(len(design_ids), 1)
        self.assertFalse(reference_ids & design_ids)

    def test_delete_requires_explicit_permission(self):
        image = PatternDesignImage.objects.create(
            vehicle=self.vehicle, image='pattern_designs/test.obj',
            title='test.obj', uploaded_by=self.designer, approval_status='pending',
        )
        url = reverse('delete_design_image_api', args=[image.pk])

        # Reviewers and PM cannot delete the designer's uploaded file without permission
        for user in [self.pm] + self.reviewers:
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.client.post(url).status_code, 403)
                self.assertTrue(PatternDesignImage.objects.filter(pk=image.pk).exists())

        # Deleting 3D design files requires the explicit 'design.delete_uploaded' permission;
        # users without this permission (including the uploading designer) receive 403.
        self.client.force_login(self.designer)
        self.assertEqual(self.client.post(url).status_code, 403)

        # When granted 'design.delete_uploaded', the designer can delete (soft-delete) the file.
        self.designer.workflow_profile.activity_permissions = {'design.delete_uploaded': 'allow'}
        self.designer.workflow_profile.save()
        self.designer.__dict__.pop('_activity_grants', None)
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertTrue(PatternDesignImage.objects.filter(pk=image.pk, is_deleted=True).exists())
        self.assertFalse(PatternDesignImage.objects.filter(pk=image.pk, is_deleted=False).exists())

        # Explicit delete permission still requires business-record visibility.
        image2 = PatternDesignImage.objects.create(
            vehicle=self.vehicle, image='pattern_designs/test2.obj',
            title='test2.obj', uploaded_by=self.designer, approval_status='pending',
        )
        url2 = reverse('delete_design_image_api', args=[image2.pk])
        permission = Permission.objects.get(
            content_type__app_label='management',
            codename='delete_patterndesignimage',
        )
        manager = get_user_model().objects.create_user(username='ref_asset_manager')
        manager.user_permissions.add(permission)
        manager.workflow_profile.activity_permissions = {'design.delete_uploaded': 'allow'}
        manager.workflow_profile.save()
        self.client.force_login(manager)
        self.assertEqual(self.client.post(url2).status_code, 404)
        self.assertTrue(PatternDesignImage.objects.filter(pk=image2.pk).exists())
        manager.workflow_profile.role = WorkflowRoles.APPROVER
        manager.workflow_profile.approval_role = ApprovalRoles.OM
        manager.workflow_profile.save()
        manager.__dict__.pop('_activity_grants', None)
        self.assertEqual(self.client.post(url2).status_code, 200)
        self.assertTrue(PatternDesignImage.objects.filter(pk=image2.pk, is_deleted=True).exists())
        self.assertFalse(PatternDesignImage.objects.filter(pk=image2.pk, is_deleted=False).exists())

    def test_folder_deletion_requires_explicit_permission(self):
        folder = PatternDesignFolder.objects.create(
            vehicle=self.vehicle,
            name='Protected 3D Designs',
            created_by=self.designer,
        )
        image = PatternDesignImage.objects.create(
            folder=folder,
            image='pattern_designs/protected.obj',
            title='protected.obj',
            uploaded_by=self.designer,
            approval_status='pending',
        )
        url = reverse('delete_design_folder_api', args=[folder.pk])

        for user in [self.designer, self.pm] + self.reviewers:
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.post(url)
                self.assertEqual(response.status_code, 403)
                self.assertTrue(PatternDesignFolder.objects.filter(pk=folder.pk).exists())
                self.assertTrue(PatternDesignImage.objects.filter(pk=image.pk).exists())

        self.client.force_login(self.superuser)
        with patch('management.views.default_storage.delete'):
            response = self.client.post(url)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(PatternDesignFolder.objects.filter(pk=folder.pk).exists())
        self.assertFalse(PatternDesignImage.objects.filter(pk=image.pk).exists())
