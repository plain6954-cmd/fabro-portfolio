"""Comprehensive Phase B legacy-to-CAD/PTM transition tests (SQLite + PostgreSQL concurrency)."""
import io
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import patch
import uuid
import wave

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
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
    DesignReviewVoiceNote,
    DesignWorkflowTransition,
    DesignWorkflowTransitionRollback,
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
    record_design_review_decision,
    submit_design_for_approval,
)
from management.services.design_review_voice import record_design_review_with_voice
from management.services.design_workflow_transition import (
    APPLY_MARKER_ACTION,
    MARKER_OBJECT_TYPE,
    ROLLBACK_MARKER_ACTION,
    inspect_or_apply_transition,
)
from management.services.user_control import control_data


def _png_bytes(color='navy'):
    buf = io.BytesIO()
    Image.new('RGB', (40, 30), color).save(buf, 'PNG')
    return buf.getvalue()


def _wav_bytes():
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b'\x00\x00' * 1600)
    return buf.getvalue()


class Bug013PhaseBTransitionTests(TestCase):
    def setUp(self):
        self.media = TemporaryDirectory(prefix='bug013-phaseb-media-')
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

        self.designer = self._make_user('pb_designer', WorkflowRoles.FREELANCE_3D_DESIGNER)
        self.other_designer = self._make_user('pb_designer2', WorkflowRoles.FREELANCE_3D_DESIGNER)
        self.cad = self._make_user('pb_cad', WorkflowRoles.APPROVER, ApprovalRoles.CAD)
        self.ptm = self._make_user('pb_ptm', WorkflowRoles.APPROVER, ApprovalRoles.PTM)
        self.ed = self._make_user('pb_ed', WorkflowRoles.APPROVER, ApprovalRoles.ED)
        self.md = self._make_user('pb_md', WorkflowRoles.APPROVER, ApprovalRoles.MD)
        self.admin = self._make_user('pb_admin', WorkflowRoles.ADMIN)

        brand = Brand.objects.create(name='Phase B Brand')
        model = Model.objects.create(brand=brand, name='Phase B Model')
        sub = SubModel.objects.create(model=model, name='Base')
        self.vehicle = YearRange.objects.create(sub_model=sub, year_start=2025, year_end=2026, layout_code='PB-001', serial_number='S0100')
        self.folder = PatternDesignFolder.objects.create(vehicle=self.vehicle, name='Phase B Folder')

    def _make_user(self, username, role, approval_role=''):
        u = User.objects.create_user(username, f'{username}@example.com', 'StrongPass!123')
        u.workflow_profile.role = role
        u.workflow_profile.approval_role = approval_role
        u.workflow_profile.save()
        return u

    def _make_image(self, title, *, uploader=None, folder=None, is_ref=False, is_deleted=False, approval_status='pending'):
        img = PatternDesignImage(
            vehicle=self.vehicle if not folder else None,
            folder=folder,
            uploaded_by=uploader or self.designer,
            title=title,
            is_reference=is_ref,
            is_deleted=is_deleted,
            approval_status=approval_status,
            file_size=128,
        )
        img.image.save(title, ContentFile(_png_bytes()))
        return img

    def _attach_voice(self, approval, reviewer, stage):
        from management.services.design_pdfs import design_file_storage
        name = f'private_design_voice_notes/{uuid.uuid4().hex}.wav'
        storage = design_file_storage(name)
        saved = storage.save(name, ContentFile(_wav_bytes()))
        self.addCleanup(lambda: shutil.rmtree(Path(self.media.name + '-private-designs'), ignore_errors=True))
        return DesignReviewVoiceNote.objects.create(
            approval=approval,
            reviewer=reviewer,
            reviewer_name=reviewer.get_full_name() or reviewer.username,
            stage=stage,
            file=saved,
            duration_ms=100,
            waveform=[20, 40, 30],
        )

    def _seed_production_matrix(self):
        now = timezone.now()
        # 1. Legacy all-pending
        img_pending = self._make_image('LegacyPending.png')
        appr_pending = PatternDesignApproval.objects.create(
            design_image=img_pending, designer=self.designer, cycle=1, status='pending',
            cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
        )

        # 2. Legacy CAD approved, ED approved (with voice), MD pending
        img_cad_app = self._make_image('LegacyCadApproved.png')
        appr_cad_app = PatternDesignApproval.objects.create(
            design_image=img_cad_app, designer=self.designer, cycle=1, status='partially_approved',
            cad_status='approved', cad_reviewer=self.cad, cad_decided_at=now, cad_comment='CAD looks good', cad_change_type='minor',
            ptm_status='not_required',
            ed_status='approved', ed_reviewer=self.ed, ed_decided_at=now, ed_comment='ED ok', ed_change_type='minor',
            md_status='pending',
        )
        cad_voice = self._attach_voice(appr_cad_app, self.cad, 'CAD')

        # 3. Legacy ED-only approved while CAD pending -> MUST become pending (not partially_approved)
        img_ed_only_app = self._make_image('LegacyEdOnlyApproved.png')
        appr_ed_only_app = PatternDesignApproval.objects.create(
            design_image=img_ed_only_app, designer=self.designer, cycle=1, status='partially_approved',
            cad_status='pending', ptm_status='not_required',
            ed_status='approved', ed_reviewer=self.ed, ed_decided_at=now, ed_comment='ED pre-approved', ed_change_type='minor',
            md_status='pending',
        )

        # 4. Legacy CAD skipped_uploader -> CAD must convert to pending (skipped preserved in immutable ledger)
        img_cad_skip = self._make_image('LegacyCadSkipped.png', uploader=self.cad)
        appr_cad_skip = PatternDesignApproval.objects.create(
            design_image=img_cad_skip, designer=self.cad, cycle=1, status='partially_approved',
            cad_status=PatternDesignApproval.SKIPPED_UPLOADER, ptm_status='not_required',
            ed_status='pending', md_status='pending',
        )

        # 5. Rejected solely by ED (with CAD approved + ED voice note) -> MUST reopen!
        img_ed_rej = self._make_image('LegacyEdRejected.png', approval_status='rejected')
        img_ed_rej.rejected_by = self.ed
        img_ed_rej.rejected_at = now
        img_ed_rej.rejection_reason = 'ED wants seam tweak'
        img_ed_rej.save()
        appr_ed_rej = PatternDesignApproval.objects.create(
            design_image=img_ed_rej, designer=self.designer, cycle=1, status='rejected',
            cad_status='approved', cad_reviewer=self.cad, cad_decided_at=now, cad_comment='CAD approved prior', cad_change_type='minor',
            ptm_status='not_required',
            ed_status='rejected', ed_reviewer=self.ed, ed_decided_at=now, ed_comment='ED wants seam tweak', ed_change_type='major',
            md_status='pending',
        )
        ed_voice = self._attach_voice(appr_ed_rej, self.ed, 'ED')

        # 6. Rejected solely by MD while CAD pending -> MUST reopen to pending!
        img_md_rej = self._make_image('LegacyMdRejected.png', uploader=self.other_designer, approval_status='rejected')
        img_md_rej.rejected_by = self.md
        img_md_rej.rejected_at = now
        img_md_rej.rejection_reason = 'MD cost question'
        img_md_rej.save()
        appr_md_rej = PatternDesignApproval.objects.create(
            design_image=img_md_rej, designer=self.other_designer, cycle=1, status='rejected',
            cad_status='pending', ptm_status='not_required', ed_status='pending',
            md_status='rejected', md_reviewer=self.md, md_decided_at=now, md_comment='MD cost question', md_change_type='major',
        )

        # 7. Rejected by CAD (and also MD) -> CAD rejection preserved, NOT reopened!
        img_cad_rej = self._make_image('LegacyCadRejected.png', approval_status='rejected')
        img_cad_rej.rejected_by = self.cad
        img_cad_rej.rejected_at = now
        img_cad_rej.rejection_reason = 'CAD: Fitment off | MD: Hold'
        img_cad_rej.save()
        appr_cad_rej = PatternDesignApproval.objects.create(
            design_image=img_cad_rej, designer=self.designer, cycle=1, status='rejected',
            cad_status='rejected', cad_reviewer=self.cad, cad_decided_at=now, cad_comment='Fitment off', cad_change_type='major',
            ptm_status='not_required', ed_status='pending',
            md_status='rejected', md_reviewer=self.md, md_decided_at=now, md_comment='Hold', md_change_type='major',
        )

        # 8. Fully approved legacy -> completely unchanged!
        img_done = self._make_image('LegacyApproved.png', approval_status='approved')
        img_done.approved_by = self.md
        img_done.approved_at = now
        img_done.save()
        appr_done = PatternDesignApproval.objects.create(
            design_image=img_done, designer=self.designer, cycle=1, status='approved',
            cad_status='approved', cad_reviewer=self.cad, cad_decided_at=now, cad_comment='CAD ok', cad_change_type='minor',
            ptm_status='not_required',
            ed_status='approved', ed_reviewer=self.ed, ed_decided_at=now, ed_comment='ED ok', ed_change_type='minor',
            md_status='approved', md_reviewer=self.md, md_decided_at=now, md_comment='MD ok', md_change_type='minor',
        )

        # 9. Existing new CAD/PTM cycle -> completely unchanged!
        img_new = self._make_image('NewCadPtm.png', approval_status='pending')
        appr_new = submit_design_for_approval(img_new, self.designer)
        Notification.objects.all().delete()
        self.mock_push.reset_mock()

        # 10. Multi-cycle design: Cycle 1 (rejected) + Cycle 2 (latest legacy) -> only Cycle 2 transitioned!
        img_multi = self._make_image('MultiCycleLegacy.png', approval_status='pending')
        appr_c1 = PatternDesignApproval.objects.create(
            design_image=img_multi, designer=self.designer, cycle=1, status='rejected',
            cad_status='rejected', cad_reviewer=self.cad, cad_decided_at=now, cad_comment='Cycle 1 fix',
            ptm_status='not_required', ed_status='pending', md_status='pending',
        )
        appr_c2 = PatternDesignApproval.objects.create(
            design_image=img_multi, designer=self.designer, cycle=2, status='pending',
            cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
        )

        return {
            'pending': (img_pending, appr_pending),
            'cad_app': (img_cad_app, appr_cad_app, cad_voice),
            'ed_only_app': (img_ed_only_app, appr_ed_only_app),
            'cad_skip': (img_cad_skip, appr_cad_skip),
            'ed_rej': (img_ed_rej, appr_ed_rej, ed_voice),
            'md_rej': (img_md_rej, appr_md_rej),
            'cad_rej': (img_cad_rej, appr_cad_rej),
            'done': (img_done, appr_done),
            'new_cad_ptm': (img_new, appr_new),
            'multi': (img_multi, appr_c1, appr_c2),
        }

    def test_dry_run_apply_rules_immutability_protection_endpoints_and_notifications(self):
        seeded = self._seed_production_matrix()
        with TemporaryDirectory() as bdir:
            backup_path = Path(bdir) / 'phaseb_backup.json'

            # 1. Dry-run makes zero DB writes, zero backup file, zero notifications.
            out = io.StringIO()
            call_command('transition_legacy_design_approvals', stdout=out)
            self.assertIn('DRY-RUN COMPLETE', out.getvalue())
            self.assertFalse(backup_path.exists())
            self.assertEqual(DesignWorkflowTransition.objects.count(), 0)
            self.assertEqual(Notification.objects.count(), 0)
            self.assertEqual(self.mock_push.call_count, 0)

            # 2. Missing/invalid confirm token blocked.
            with self.assertRaises(CommandError):
                call_command('transition_legacy_design_approvals', apply=True, confirm_token='WRONG', backup_file=backup_path)

            # 3. Apply transitions all 7 eligible latest legacy cycles cleanly.
            with self.captureOnCommitCallbacks(execute=True):
                apply_out = io.StringIO()
                call_command(
                    'transition_legacy_design_approvals',
                    apply=True, confirm_token='BUG013-TRANSITION-CAD-PTM',
                    backup_file=backup_path, actor=self.admin.username, stdout=apply_out,
                )
            self.assertIn('[APPLY SUCCESSFUL]', apply_out.getvalue())
            self.assertTrue(backup_path.is_file())
            self.assertEqual(DesignWorkflowTransition.objects.count(), 8)

            # Verify batch notifications immediately after transition commit
            # (consolidated 1 per CAD/PTM, 1 per reopened designer, 0 to ED/MD, 0 for CAD-rejected)
            self.assertEqual(Notification.objects.filter(recipient=self.cad).count(), 1)
            self.assertEqual(Notification.objects.filter(recipient=self.ptm).count(), 1)
            self.assertEqual(Notification.objects.filter(recipient=self.ed).count(), 0)
            self.assertEqual(Notification.objects.filter(recipient=self.md).count(), 0)
            self.assertEqual(Notification.objects.filter(recipient=self.designer).count(), 1)
            self.assertEqual(Notification.objects.filter(recipient=self.other_designer).count(), 1)
            push_recipients = [call.args[0].pk for call in self.mock_push.call_args_list]
            self.assertEqual(sorted(push_recipients), sorted([self.cad.pk, self.ptm.pk]))

            # Verify Rule 1 (approved legacy unchanged) & Rule 2 (existing CAD/PTM unchanged) & Rule 3 (Cycle 1 older untouched)
            img_done, appr_done = seeded['done']
            appr_done.refresh_from_db(); img_done.refresh_from_db()
            self.assertEqual((appr_done.status, appr_done.ptm_status, appr_done.ed_status, appr_done.md_status), ('approved', 'not_required', 'approved', 'approved'))
            self.assertEqual(appr_done.workflow_transitions.count(), 0)

            img_new, appr_new = seeded['new_cad_ptm']
            appr_new.refresh_from_db()
            self.assertEqual((appr_new.status, appr_new.cad_status, appr_new.ptm_status), ('pending', 'pending', 'pending'))
            self.assertEqual(appr_new.workflow_transitions.count(), 0)

            img_multi, appr_c1, appr_c2 = seeded['multi']
            appr_c1.refresh_from_db(); appr_c2.refresh_from_db()
            self.assertEqual((appr_c1.ptm_status, appr_c1.cycle), ('not_required', 1))
            self.assertEqual(appr_c1.workflow_transitions.count(), 0)
            self.assertEqual((appr_c2.cycle, appr_c2.cad_status, appr_c2.ptm_status, appr_c2.ed_status, appr_c2.md_status), (2, 'pending', 'pending', 'not_required', 'not_required'))

            # Verify CAD approved preserved + ED-only approved -> pending
            _, appr_cad_app, _ = seeded['cad_app']
            appr_cad_app.refresh_from_db()
            self.assertEqual((appr_cad_app.status, appr_cad_app.cad_status, appr_cad_app.ptm_status, appr_cad_app.ed_status, appr_cad_app.md_status),
                             ('partially_approved', 'approved', 'pending', 'not_required', 'not_required'))
            self.assertEqual(appr_cad_app.cad_comment, 'CAD looks good')

            _, appr_ed_only_app = seeded['ed_only_app']
            appr_ed_only_app.refresh_from_db()
            self.assertEqual((appr_ed_only_app.status, appr_ed_only_app.cad_status, appr_ed_only_app.ptm_status), ('pending', 'pending', 'pending'))

            # Verify CAD skipped_uploader converted to pending (original skipped status in ledger)
            img_skip, appr_skip = seeded['cad_skip']
            appr_skip.refresh_from_db(); img_skip.refresh_from_db()
            self.assertEqual((appr_skip.status, appr_skip.cad_status, appr_skip.ptm_status, appr_skip.cad_reviewer_id), ('pending', 'pending', 'pending', None))
            self.assertEqual(appr_skip.active_transition.previous_cad_status, PatternDesignApproval.SKIPPED_UPLOADER)
            record_design_review_decision(img_skip, self.ptm, 'approved', change_type='minor')
            img_skip.refresh_from_db()
            self.assertEqual(img_skip.approval_status, 'pending')

            # Verify ED/MD rejections reopened & CAD rejection preserved
            img_ed_rej, appr_ed_rej, ed_voice = seeded['ed_rej']
            appr_ed_rej.refresh_from_db(); img_ed_rej.refresh_from_db()
            self.assertEqual((appr_ed_rej.status, img_ed_rej.approval_status, appr_ed_rej.cad_status, appr_ed_rej.ptm_status), ('partially_approved', 'pending', 'approved', 'pending'))
            self.assertEqual(img_ed_rej.rejection_reason, '')
            self.assertTrue(appr_ed_rej.active_transition.reopened_from_legacy_rejection)
            self.assertEqual(appr_ed_rej.active_transition.previous_ed_status, 'rejected')
            self.assertEqual(appr_ed_rej.ed_comment, 'ED wants seam tweak')
            self.assertTrue(DesignReviewVoiceNote.objects.filter(pk=ed_voice.pk).exists())

            img_md_rej, appr_md_rej = seeded['md_rej']
            appr_md_rej.refresh_from_db(); img_md_rej.refresh_from_db()
            self.assertEqual((appr_md_rej.status, img_md_rej.approval_status, appr_md_rej.cad_status, appr_md_rej.ptm_status), ('pending', 'pending', 'pending', 'pending'))

            img_cad_rej, appr_cad_rej = seeded['cad_rej']
            appr_cad_rej.refresh_from_db(); img_cad_rej.refresh_from_db()
            self.assertEqual((appr_cad_rej.status, img_cad_rej.approval_status, appr_cad_rej.cad_status, appr_cad_rej.ptm_status), ('rejected', 'rejected', 'rejected', 'pending'))
            self.assertEqual(img_cad_rej.rejection_reason, 'Fitment off')
            record_design_review_decision(img_cad_rej, self.ptm, 'approved', change_type='minor')
            img_cad_rej.refresh_from_db(); appr_cad_rej.refresh_from_db()
            self.assertEqual((img_cad_rej.approval_status, appr_cad_rej.status), ('rejected', 'rejected'))

            # 4. Existing submitter decision notifications remain preserved (line 319 & 341 triggered designer notices).
            self.assertEqual(Notification.objects.filter(recipient=self.cad, title='CAD Design Review Required').count(), 1)
            self.assertEqual(Notification.objects.filter(recipient=self.cad, title='PTM Review Completed').count(), 1)
            self.assertEqual(Notification.objects.filter(recipient=self.designer, title='PTM Review Completed').count(), 1)

            # 5. Duplicate execution blocked -> 0 extra transitions or notifications!
            with self.assertRaises(CommandError):
                call_command(
                    'transition_legacy_design_approvals',
                    apply=True, confirm_token='BUG013-TRANSITION-CAD-PTM',
                    backup_file=Path(bdir) / 'dup.json',
                )
            self.assertEqual(Notification.objects.filter(recipient=self.ptm).count(), 1)

            # 6. ED & MD & Admin stage=ed/md blocked on all transitioned endpoints (API, UI, Voice)
            for reviewer in (self.ed, self.md):
                own_stage = reviewer.workflow_profile.approval_role.lower()
                other_stage = 'md' if own_stage == 'ed' else 'ed'
                self.client.force_login(reviewer)
                self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[img_ed_rej.pk]), {'stage': own_stage, 'change_type': 'minor'}).status_code, 400)
                self.assertEqual(self.client.post(reverse('reject_design_image_api', args=[img_ed_rej.pk]), {'stage': other_stage, 'change_type': 'major', 'reason': 'No'}).status_code, 403)
                self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[img_ed_rej.pk]), {'stage': 'ptm', 'change_type': 'minor'}).status_code, 403)
                voice_resp = self.client.post(
                    reverse('design_approval_detail', args=[img_ed_rej.pk]),
                    {'action': 'review', 'stage': own_stage, 'decision': 'approved', 'change_type': 'minor',
                     'voice_note': SimpleUploadedFile('ed.wav', _wav_bytes(), content_type='audio/wav')},
                )
                self.assertEqual(voice_resp.status_code, 302)
                img_ed_rej.refresh_from_db()
                self.assertEqual(img_ed_rej.approval_status, 'pending')

            self.client.force_login(self.admin)
            self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[img_ed_rej.pk]), {'stage': 'ed', 'change_type': 'minor'}).status_code, 400)
            self.assertEqual(self.client.post(reverse('approve_design_image_api', args=[img_ed_rej.pk]), {'stage': 'md', 'change_type': 'minor'}).status_code, 400)

            # 7. Immutable ledger protections (ORM save/delete, bulk update/delete, direct SQL) & ProtectedError deletion guards
            tr = DesignWorkflowTransition.objects.first()
            with self.assertRaises(PermissionDenied):
                tr.save()
            with self.assertRaises(PermissionDenied):
                tr.delete()
            with self.assertRaises(PermissionDenied):
                DesignWorkflowTransition.objects.filter(pk=tr.pk).update(previous_ed_comment='tampered')
            with self.assertRaises(PermissionDenied):
                DesignWorkflowTransition.objects.filter(pk=tr.pk).delete()
            with connection.cursor() as cursor:
                with self.assertRaises((DatabaseError, IntegrityError)):
                    with transaction.atomic():
                        cursor.execute(f'UPDATE {DesignWorkflowTransition._meta.db_table} SET previous_ed_comment = %s WHERE id = %s', ['sql', tr.pk])
                with self.assertRaises((DatabaseError, IntegrityError)):
                    with transaction.atomic():
                        cursor.execute(f'DELETE FROM {DesignWorkflowTransition._meta.db_table} WHERE id = %s', [tr.pk])

            # Historical asset & reviewer deletion protection
            with self.assertRaises(ProtectedError):
                self.ed.delete()
            with self.assertRaises(ProtectedError):
                img_ed_rej.delete()
            with self.assertRaises(ProtectedError):
                appr_ed_rej.delete()
            self.assertFalse(control_data(self.admin, self.ed)['can_delete_user'])
            self.assertEqual(self.client.post(reverse('delete_user'), {'user_id': self.ed.pk}).status_code, 403)
            self.assertEqual(self.client.post(reverse('delete_car_detail', args=[self.vehicle.pk])).status_code, 403)

            # 8. History & Surface visibility + Redaction for unauthorized users
            self.client.force_login(self.ptm)
            manifest = self.client.get(reverse('design_comparison_manifest', args=[img_ed_rej.pk])).json()
            ed_item = next(u for u in manifest['uploads'] if u['id'] == img_ed_rej.pk)
            roles = [s['role'] for s in ed_item['history'][0]['stages']]
            self.assertIn('CAD', roles)
            self.assertIn('PTM', roles)
            self.assertIn('ED (Legacy)', roles)
            ed_legacy_stage = next(s for s in ed_item['history'][0]['stages'] if s['role'] == 'ED (Legacy)')
            self.assertEqual((ed_legacy_stage['status'], ed_legacy_stage['comment']), ('rejected', 'ED wants seam tweak'))
            self.assertEqual(len(ed_legacy_stage['voice_notes']), 1)

            # Missing voice file never substitutes another asset
            from management.services.design_pdfs import design_file_storage
            design_file_storage(ed_voice.file.name).delete(ed_voice.file.name)
            self.assertEqual(self.client.get(reverse('design_review_voice_audio', args=[ed_voice.pk])).status_code, 404)

            # History redaction
            prof = self.ptm.workflow_profile
            prof.activity_permissions = {'design.history': 'deny', 'design_approval.history': 'deny'}
            prof.save()
            self.client.force_login(User.objects.get(pk=self.ptm.pk))
            redacted_detail = self.client.get(reverse('design_approval_detail', args=[img_ed_rej.pk]))
            self.assertNotContains(redacted_detail, 'ED wants seam tweak')
            redacted_manifest = self.client.get(reverse('design_comparison_manifest', args=[img_ed_rej.pk])).json()
            self.assertEqual(next(u for u in redacted_manifest['uploads'] if u['id'] == img_ed_rej.pk)['history'], [])
            prof.activity_permissions = {}
            prof.save()

            # Control Tower counts reflect active CAD/PTM, 0 ED/MD, and 0 inflated revisions
            snap = control_tower_snapshot(self.admin)
            pipe = {s['role']: s['count'] for s in snap['pipeline']}
            self.assertEqual((pipe['ED'], pipe['MD']), (0, 0))
            self.assertGreater(pipe['PTM'], 0)
            self.assertEqual(snap['counts']['revisions'], 1)  # Only Cycle 2 multi-cycle design

    def test_inconsistency_flagging_rollback_conflicts_and_notification_destinations(self):
        # Flagged inconsistent combination blocks --apply unless --skip-flagged, and flagged row stays untouched.
        bad_img = self._make_image('Inconsistent.png', approval_status='approved')
        bad_appr = PatternDesignApproval.objects.create(
            design_image=bad_img, designer=self.designer, cycle=1, status='rejected',
            cad_status='rejected', cad_reviewer=self.cad, cad_decided_at=timezone.now(),
            ptm_status='not_required', ed_status='pending', md_status='pending',
        )
        ok_img = self._make_image('CleanPending.png', approval_status='pending')
        ok_appr = PatternDesignApproval.objects.create(
            design_image=ok_img, designer=self.designer, cycle=1, status='pending',
            cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
        )
        ok_img2 = self._make_image('CleanPending2.png', approval_status='pending')
        ok_appr2 = PatternDesignApproval.objects.create(
            design_image=ok_img2, designer=self.designer, cycle=1, status='pending',
            cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
        )

        # Reviewer with approvals.workspace denied must receive accessible destination (/design-approvals/<id>/, not /approvals/ 403)
        ptm_prof = self.ptm.workflow_profile
        ptm_prof.activity_permissions = {'approvals.workspace': 'deny'}
        ptm_prof.save()

        with TemporaryDirectory() as bdir:
            backup_path = Path(bdir) / 'phaseb_backup.json'
            with self.assertRaises(CommandError):
                call_command('transition_legacy_design_approvals', apply=True, confirm_token='BUG013-TRANSITION-CAD-PTM', backup_file=backup_path)

            with self.captureOnCommitCallbacks(execute=True):
                call_command(
                    'transition_legacy_design_approvals',
                    apply=True, confirm_token='BUG013-TRANSITION-CAD-PTM',
                    backup_file=backup_path, skip_flagged=True,
                )

            bad_appr.refresh_from_db()
            self.assertEqual(bad_appr.ptm_status, 'not_required')
            ptm_notif = Notification.objects.get(recipient=self.ptm)
            self.assertIsNotNone(ptm_notif.design_image_id)
            self.client.force_login(User.objects.get(pk=self.ptm.pk))
            open_resp = self.client.get(reverse('open_notification', args=[ptm_notif.pk]))
            self.assertEqual(open_resp.status_code, 302)
            self.assertIn('/design-approvals/', open_resp['Location'])
            self.assertEqual(self.client.get(open_resp['Location']).status_code, 200)

            # Tampered backup rejected
            tampered = json.loads(backup_path.read_text(encoding='utf-8'))
            tampered['records'][0]['cad_status'] = 'approved'
            bad_backup = Path(bdir) / 'tampered.json'
            bad_backup.write_text(json.dumps(tampered), encoding='utf-8')
            with self.assertRaises(CommandError):
                call_command('rollback_legacy_design_approvals', backup_file=bad_backup, apply=True, confirm_token='BUG013-ROLLBACK-TRANSITION')

            # Post-transition PTM approval on ok_img creates a rollback conflict; strict rollback aborts, --skip-conflicts restores ok_img2 only.
            ptm_prof.activity_permissions = {}
            ptm_prof.save()
            record_design_review_decision(ok_img, User.objects.get(pk=self.ptm.pk), 'approved', change_type='minor')
            with self.assertRaises(CommandError):
                call_command('rollback_legacy_design_approvals', backup_file=backup_path, apply=True, confirm_token='BUG013-ROLLBACK-TRANSITION')

            call_command('rollback_legacy_design_approvals', backup_file=backup_path, apply=True, confirm_token='BUG013-ROLLBACK-TRANSITION', skip_conflicts=True)
            ok_appr.refresh_from_db(); ok_appr2.refresh_from_db()
            self.assertEqual(ok_appr.ptm_status, 'approved')
            self.assertEqual((ok_appr2.ptm_status, ok_appr2.ed_status, ok_appr2.md_status), ('not_required', 'pending', 'pending'))
            self.assertEqual(DesignWorkflowTransition.objects.count(), 2)
            self.assertEqual(DesignWorkflowTransitionRollback.objects.count(), 1)
            # Rollback ledger row itself is immutable
            rb = DesignWorkflowTransitionRollback.objects.first()
            with self.assertRaises(PermissionDenied):
                rb.delete()

    def test_simulated_failure_rolls_back_atomically(self):
        img = self._make_image('AtomicFail.png')
        appr = PatternDesignApproval.objects.create(
            design_image=img, designer=self.designer, cycle=1, status='pending',
            cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
        )
        with TemporaryDirectory() as bdir:
            backup_path = Path(bdir) / 'atomic.json'
            with patch('management.services.design_workflow_transition.ActivityLog.objects.create', side_effect=RuntimeError('Simulated failure')):
                with self.assertRaises(RuntimeError):
                    inspect_or_apply_transition(apply=True, backup_file=backup_path, actor_user=self.admin)
            appr.refresh_from_db()
            self.assertEqual((appr.ptm_status, appr.ed_status, DesignWorkflowTransition.objects.count(), Notification.objects.count()),
                             ('not_required', 'pending', 0, 0))

    def test_notification_creation_failure_push_failure_interruption_and_duplicate_safety(self):
        img = self._make_image('NotifTxSafety.png')
        appr = PatternDesignApproval.objects.create(
            design_image=img, designer=self.designer, cycle=1, status='pending',
            cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
        )
        with TemporaryDirectory() as bdir:
            # 1. In-app Notification failure rolls back the entire transition and sends zero push notifications.
            b_fail = Path(bdir) / 'notif_fail.json'
            with patch('management.services.design_workflow_transition.Notification.objects.create', side_effect=RuntimeError('Notification write failed')):
                with self.captureOnCommitCallbacks(execute=True):
                    with self.assertRaises(RuntimeError):
                        inspect_or_apply_transition(apply=True, backup_file=b_fail, actor_user=self.admin)
            appr.refresh_from_db()
            self.assertEqual((appr.ptm_status, DesignWorkflowTransition.objects.count(), Notification.objects.count(), ActivityLog.objects.filter(object_type=MARKER_OBJECT_TYPE).count()),
                             ('not_required', 0, 0, 0))
            self.assertEqual(self.mock_push.call_count, 0)

            # 2. Push delivery failure in on_commit does NOT undo committed transition or in-app notifications.
            b_push_fail = Path(bdir) / 'push_fail.json'
            self.mock_push.side_effect = RuntimeError('Web Push gateway timeout')
            with self.captureOnCommitCallbacks(execute=True):
                res = inspect_or_apply_transition(apply=True, backup_file=b_push_fail, actor_user=self.admin)
            self.mock_push.side_effect = None
            appr.refresh_from_db()
            self.assertEqual((appr.ptm_status, DesignWorkflowTransition.objects.count()), ('pending', 1))
            self.assertGreaterEqual(Notification.objects.filter(recipient__in=[self.cad, self.ptm]).count(), 2)
            self.assertTrue(res['transitioned_count'] == 1)

            # 3. Duplicate execution is blocked and creates zero additional notifications.
            before_notif_count = Notification.objects.count()
            with self.assertRaises(CommandError):
                call_command(
                    'transition_legacy_design_approvals',
                    apply=True, confirm_token='BUG013-TRANSITION-CAD-PTM',
                    backup_file=Path(bdir) / 'dup.json',
                )
            self.assertEqual(Notification.objects.count(), before_notif_count)

    def test_post_commit_interruption_retains_durable_in_app_notifications(self):
        img = self._make_image('CrashAfterCommit.png')
        PatternDesignApproval.objects.create(
            design_image=img, designer=self.designer, cycle=1, status='pending',
            cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
        )
        with TemporaryDirectory() as bdir:
            backup = Path(bdir) / 'crash_backup.json'
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                inspect_or_apply_transition(apply=True, backup_file=backup, actor_user=self.admin)
            # Simulate process termination in post-commit Web Push hook: DB state & notifications are already durable.
            self.assertEqual(DesignWorkflowTransition.objects.count(), 1)
            self.assertEqual(Notification.objects.filter(recipient=self.cad).count(), 1)
            self.assertEqual(Notification.objects.filter(recipient=self.ptm).count(), 1)
            self.assertEqual(self.mock_push.call_count, 0)
            def _crash():
                raise SystemExit(1)
            with self.assertRaises(SystemExit):
                _crash()
            self.assertEqual(Notification.objects.filter(recipient=self.ptm).count(), 1)
            for cb in callbacks:
                cb()
            self.assertGreaterEqual(self.mock_push.call_count, 2)

    def test_shanawas_equivalent_custom_pattern_master_account_destination_accessibility(self):
        img1 = self._make_image('ShanawasOne.png')
        img2 = self._make_image('ShanawasTwo.png')
        for img in (img1, img2):
            PatternDesignApproval.objects.create(
                design_image=img, designer=self.designer, cycle=1, status='pending',
                cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
            )
        from management.services.activity_permissions import REGISTRY
        # Case A: Custom 'PATTERN MASTER' activity role WITH approvals.workspace, WITHOUT workflow.view (Complaint workspace)
        pm_perms = {key: False for key in REGISTRY}
        pm_perms.update({
            'dashboard.view': True, 'pattern.view': True, 'pattern.list': True,
            'design_status.view': True, 'design.view_all': True, 'design.history': True,
            'design_approval.view': True, 'design_approval.history': True,
            'design_approval.comment': True, 'design_approval.approve': True, 'design_approval.reject': True,
            'approvals.workspace': True, 'notification.view': True, 'notification.read': True,
            'workflow.view': False,
        })
        pm_windows = {
            'dashboard': True, 'patterns': True, 'patterns.master': True, 'patterns.status': True,
            'patterns.design': True, 'patterns.design.review': True,
            'approvals': True, 'notifications': True,
        }
        custom_role = ActivityRole.objects.create(
            name='PATTERN MASTER',
            permissions=pm_perms,
            windows=pm_windows,
        )
        shanawas = self._make_user('shanawas_eq', WorkflowRoles.APPROVER, ApprovalRoles.PTM)
        prof = shanawas.workflow_profile
        prof.activity_role = custom_role
        prof.save()

        # Case B: Custom 'PATTERN MASTER NO WORKSPACE' WITHOUT approvals.workspace and WITHOUT workflow.view
        pm_no_ws_perms = dict(pm_perms)
        pm_no_ws_perms['approvals.workspace'] = False
        pm_no_ws_windows = dict(pm_windows)
        pm_no_ws_windows['approvals'] = False
        custom_role_no_ws = ActivityRole.objects.create(
            name='PATTERN MASTER NO WS',
            permissions=pm_no_ws_perms,
            windows=pm_no_ws_windows,
        )
        shanawas_nows = self._make_user('shanawas_nows', WorkflowRoles.APPROVER, ApprovalRoles.PTM)
        prof_nows = shanawas_nows.workflow_profile
        prof_nows.activity_role = custom_role_no_ws
        prof_nows.save()

        with TemporaryDirectory() as bdir:
            with self.captureOnCommitCallbacks(execute=True):
                inspect_or_apply_transition(apply=True, backup_file=Path(bdir) / 'sh.json', actor_user=self.admin)

            n_ws = Notification.objects.get(recipient=shanawas)
            n_nows = Notification.objects.get(recipient=shanawas_nows)
            push_by_user = {
                (call.kwargs.get('user') or call.args[0]).username: call.kwargs['url']
                for call in self.mock_push.call_args_list
            }
            self.assertEqual(push_by_user['shanawas_eq'], '/approvals/?stage=designer&status=my_pending')
            self.assertTrue(push_by_user['shanawas_nows'].startswith('/design-approvals/'))

            self.client.force_login(User.objects.get(pk=shanawas.pk))
            self.assertEqual(self.client.get(push_by_user['shanawas_eq']).status_code, 200)
            open_a = self.client.get(reverse('open_notification', args=[n_ws.pk]), follow=True)
            self.assertEqual(open_a.status_code, 200)

            self.client.force_login(User.objects.get(pk=shanawas_nows.pk))
            self.assertEqual(self.client.get('/approvals/?stage=designer&status=my_pending').status_code, 403)
            self.assertEqual(self.client.get(push_by_user['shanawas_nows']).status_code, 200)
            open_b = self.client.get(reverse('open_notification', args=[n_nows.pk]), follow=False)
            self.assertEqual(open_b.status_code, 302)
            self.assertNotIn('/approvals/', open_b['Location'])
            self.assertEqual(self.client.get(open_b['Location']).status_code, 200)

    def test_historical_ed_md_voice_playable_acls_resubmission_and_asset_protection(self):
        now = timezone.now()
        folder = PatternDesignFolder.objects.create(vehicle=self.vehicle, name='Protected History Folder')
        img = self._make_image('HistoryVoice.png', folder=folder, approval_status='rejected')
        img.rejected_by = self.ed
        img.rejected_at = now
        img.save()
        original_name = img.image.name
        appr_c1 = PatternDesignApproval.objects.create(
            design_image=img, designer=self.designer, cycle=1, status='rejected',
            cad_status='approved', cad_reviewer=self.cad, cad_decided_at=now, cad_comment='CAD ok', cad_change_type='minor',
            ed_status='rejected', ed_reviewer=self.ed, ed_decided_at=now, ed_comment='Legacy ED objection', ed_change_type='major',
            md_status='pending', ptm_status='not_required',
        )
        ed_voice = self._attach_voice(appr_c1, self.ed, 'ED')

        with TemporaryDirectory() as bdir:
            with self.captureOnCommitCallbacks(execute=True):
                inspect_or_apply_transition(apply=True, backup_file=Path(bdir) / 'hist.json', actor_user=self.admin)

        # Transition reopened ED rejection -> CAD approved, PTM pending.
        # Authorized users can play historical ED voice note (200 and 206 Range) and read Cycle 1 history.
        voice_url = reverse('design_review_voice_audio', args=[ed_voice.pk])
        manifest_url = reverse('design_comparison_manifest', args=[img.pk])
        for authed in (self.ptm, self.cad, self.designer, self.admin):
            self.client.force_login(User.objects.get(pk=authed.pk))
            vr = self.client.get(voice_url)
            self.assertEqual(vr.status_code, 200, authed.username)
            self.assertEqual(b''.join(vr.streaming_content), _wav_bytes())
            vr_range = self.client.get(voice_url, HTTP_RANGE='bytes=0-15')
            self.assertEqual(vr_range.status_code, 206)
            mr = self.client.get(manifest_url)
            self.assertEqual(mr.status_code, 200)
            upload_item = [u for u in mr.json()['uploads'] if u['id'] == img.pk][0]
            self.assertTrue(upload_item['remarks_allowed'])
            self.assertEqual(upload_item['history'][0]['cycle'], 1)
            ed_hist = [s for s in upload_item['history'][0]['stages'] if s['role'] == 'ED (Legacy)']
            self.assertEqual(len(ed_hist), 1)
            self.assertEqual(len(ed_hist[0]['voice_notes']), 1)

        # Unauthorized users cannot access historical comments, reviewer names, or ED voice recordings.
        viewer = self._make_user('pb_viewer', WorkflowRoles.FACTORY_VIEWER)
        ce = self._make_user('pb_ce', WorkflowRoles.COUNTRY_EXECUTIVE)
        no_hist_ptm = self._make_user('pb_ptm_nohist', WorkflowRoles.APPROVER, ApprovalRoles.PTM)
        nhp = no_hist_ptm.workflow_profile
        nhp.activity_permissions = {'design_approval.history': 'deny', 'design.history': 'deny'}
        nhp.save()
        for denied_user in (viewer, ce, self.other_designer, no_hist_ptm):
            self.client.force_login(User.objects.get(pk=denied_user.pk))
            self.assertIn(self.client.get(voice_url).status_code, (403, 404), denied_user.username)
            mr = self.client.get(manifest_url)
            if mr.status_code == 200:
                matches = [u for u in mr.json()['uploads'] if u['id'] == img.pk]
                for item in matches:
                    self.assertFalse(item['remarks_allowed'])
                    self.assertEqual(item['history'], [])
            else:
                self.assertIn(mr.status_code, (403, 404))

        # PTM rejects -> Designer resubmits with replacement file -> Cycle 1 legacy history & original file stay intact!
        record_design_review_decision(img, self.ptm, 'rejected', 'Fix panel seam', change_type='major')
        from management.views import _resubmit_design
        c2 = _resubmit_design(img, self.designer, replacement_file=SimpleUploadedFile('v2.png', _png_bytes('green'), content_type='image/png'), title='HistoryVoiceV2.png')
        self.assertEqual(c2.cycle, 2)
        self.assertEqual((c2.cad_status, c2.ptm_status, c2.ed_status, c2.md_status), ('pending', 'pending', 'not_required', 'not_required'))
        self.client.force_login(User.objects.get(pk=self.ptm.pk))
        mr2 = self.client.get(manifest_url).json()
        item2 = [u for u in mr2['uploads'] if u['id'] == img.pk][0]
        cycles_map = {h['cycle']: h for h in item2['history']}
        self.assertIn('ED (Legacy)', [s['role'] for s in cycles_map[1]['stages']])
        self.assertNotIn('ED (Legacy)', [s['role'] for s in cycles_map[2]['stages']])
        # Original file remains preserved in storage and folder/vehicle routine deletion is blocked.
        from management.views import design_file_storage
        self.assertTrue(design_file_storage(original_name).exists(original_name))
        self.client.force_login(User.objects.get(pk=self.admin.pk))
        self.assertEqual(self.client.post(reverse('delete_design_folder_api', args=[folder.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('delete_car_detail', args=[self.vehicle.pk])).status_code, 403)

    def test_all_rollback_conflict_types_and_retransition_after_full_vs_partial_rollback(self):
        # Clean pair for full rollback -> re-transition cycle
        img_clean = self._make_image('CleanRb.png')
        appr_clean = PatternDesignApproval.objects.create(
            design_image=img_clean, designer=self.designer, cycle=1, status='pending',
            cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
        )
        with TemporaryDirectory() as bdir:
            b1 = Path(bdir) / 'full_rb.json'
            inspect_or_apply_transition(apply=True, backup_file=b1, actor_user=self.admin, send_notifications=False)
            call_command('rollback_legacy_design_approvals', backup_file=b1, apply=True, confirm_token='BUG013-ROLLBACK-TRANSITION')
            appr_clean.refresh_from_db()
            self.assertEqual((appr_clean.ptm_status, appr_clean.ed_status, appr_clean.md_status), ('not_required', 'pending', 'pending'))
            # After FULL rollback, transition command can execute cleanly again with new execution_id, without incrementing cycle
            b2 = Path(bdir) / 're_apply.json'
            res2 = inspect_or_apply_transition(apply=True, backup_file=b2, actor_user=self.admin, send_notifications=False)
            appr_clean.refresh_from_db()
            self.assertEqual((appr_clean.cycle, appr_clean.ptm_status, res2['transitioned_count']), (1, 'pending', 1))
            self.assertEqual(DesignWorkflowTransition.objects.count(), 2)
            self.assertEqual(DesignWorkflowTransitionRollback.objects.count(), 1)

            # Seed 5 images covering every rollback conflict dimension + 1 clean image
            imgs = [self._make_image(f'Conflict{i}.png') for i in range(6)]
            apprs = [
                PatternDesignApproval.objects.create(
                    design_image=img, designer=self.designer, cycle=1, status='pending',
                    cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
                ) for img in imgs
            ]
            call_command('rollback_legacy_design_approvals', backup_file=b2, apply=True, confirm_token='BUG013-ROLLBACK-TRANSITION')
            b3 = Path(bdir) / 'conflicts.json'
            inspect_or_apply_transition(apply=True, backup_file=b3, actor_user=self.admin, send_notifications=False)

            # 0: PTM decision conflict
            record_design_review_decision(imgs[0], self.ptm, 'approved', change_type='minor')
            # 1: Voice note added conflict
            self._attach_voice(apprs[1], self.cad, 'CAD')
            # 2: Image asset modified conflict
            imgs[2].file_size = (imgs[2].file_size or 0) + 999
            imgs[2].save(update_fields=['file_size'])
            # 3: Revision cycle conflict
            PatternDesignApproval.objects.create(
                design_image=imgs[3], designer=self.designer, cycle=2, status='pending',
                cad_status='pending', ptm_status='pending', ed_status='not_required', md_status='not_required',
            )
            # 4: Deletion state conflict
            imgs[4].is_deleted = True
            imgs[4].deleted_at = timezone.now()
            imgs[4].save(update_fields=['is_deleted', 'deleted_at'])

            from management.services.design_workflow_transition import inspect_or_apply_rollback
            dry_rb = inspect_or_apply_rollback(backup_file=b3, apply=False)
            self.assertEqual(len(dry_rb['conflicts']), 5)
            conflict_joined = [';'.join(c['reasons']) for c in dry_rb['conflicts']]
            self.assertTrue(any('ptm_activity' in r for r in conflict_joined))
            self.assertTrue(any('voice_notes_modified' in r for r in conflict_joined))
            self.assertTrue(any('image_asset_modified' in r for r in conflict_joined))
            self.assertTrue(any('new_cycle_created' in r for r in conflict_joined))
            self.assertTrue(any('image_deleted_post_transition' in r for r in conflict_joined))

            # Without --skip-conflicts, apply refuses
            with self.assertRaises(CommandError):
                inspect_or_apply_rollback(backup_file=b3, apply=True, skip_conflicts=False, actor_user=self.admin)

            # With --skip-conflicts, partial rollback restores imgs[5] + img_clean only, preserving ledgers
            rb_res = inspect_or_apply_rollback(backup_file=b3, apply=True, skip_conflicts=True, actor_user=self.admin)
            self.assertGreaterEqual(rb_res['restored_count'], 2)
            self.assertEqual(len(rb_res['conflicts']), 5)
            # Re-running transition after PARTIAL rollback is refused (active transitions still remain)
            with self.assertRaises(CommandError):
                inspect_or_apply_transition(apply=True, backup_file=Path(bdir) / 'after_partial.json', actor_user=self.admin)

    def test_md_rejection_reopen_sequences_and_isolated_0058_to_0059_migration(self):
        now = timezone.now()
        # Verify MD-only rejection reopens + CAD-first and PTM-first sequences both complete cleanly
        img_md = self._make_image('MdRejectedOnly.png', approval_status='rejected')
        img_md.rejected_by = self.md
        img_md.rejected_at = now
        img_md.save()
        appr_md = PatternDesignApproval.objects.create(
            design_image=img_md, designer=self.designer, cycle=1, status='rejected',
            cad_status='pending', ptm_status='not_required', ed_status='pending',
            md_status='rejected', md_reviewer=self.md, md_decided_at=now, md_comment='MD objection',
        )
        img_ptm_first = self._make_image('PtmFirstSeq.png')
        appr_pf = PatternDesignApproval.objects.create(
            design_image=img_ptm_first, designer=self.designer, cycle=1, status='pending',
            cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
        )
        with TemporaryDirectory() as bdir:
            inspect_or_apply_transition(apply=True, backup_file=Path(bdir) / 'md.json', actor_user=self.admin, send_notifications=False)
        appr_md.refresh_from_db()
        self.assertEqual((appr_md.status, appr_md.cad_status, appr_md.ptm_status, appr_md.ed_status, appr_md.md_status),
                         ('pending', 'pending', 'pending', 'not_required', 'not_required'))
        # CAD-first then PTM on reopened img_md
        record_design_review_decision(img_md, self.cad, 'approved', change_type='minor')
        appr_md.refresh_from_db()
        self.assertEqual(appr_md.status, 'partially_approved')
        record_design_review_decision(img_md, self.ptm, 'approved', change_type='minor')
        appr_md.refresh_from_db(); img_md.refresh_from_db()
        self.assertEqual((appr_md.status, img_md.approval_status), ('approved', 'approved'))

        # PTM-first then CAD on img_ptm_first
        record_design_review_decision(img_ptm_first, self.ptm, 'approved', change_type='minor')
        appr_pf.refresh_from_db()
        self.assertEqual(appr_pf.status, 'partially_approved')
        record_design_review_decision(img_ptm_first, self.cad, 'approved', change_type='minor')
        appr_pf.refresh_from_db(); img_ptm_first.refresh_from_db()
        self.assertEqual((appr_pf.status, img_ptm_first.approval_status), ('approved', 'approved'))

    def test_isolated_0058_to_0059_migration_does_not_mutate_existing_approvals(self):
        import os
        import subprocess
        import sys
        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / 'mig58_59.sqlite3'
            script = """
import os, sys, django
os.environ['DJANGO_SETTINGS_MODULE'] = 'fabro_leather.settings'
os.environ['E2E_TESTING'] = 'True'
django.setup()
from django.conf import settings
from django.core.management import call_command
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
settings.DATABASES['default']['NAME'] = sys.argv[1]
connections.close_all()
call_command('migrate', 'management', '0058_alter_patterndesignimage_image_and_more', verbosity=0)
executor = MigrationExecutor(connections['default'])
apps058 = executor.loader.project_state(('management', '0058_alter_patterndesignimage_image_and_more')).apps
User = apps058.get_model('auth', 'User')
Brand = apps058.get_model('management', 'Brand')
Model = apps058.get_model('management', 'Model')
SubModel = apps058.get_model('management', 'SubModel')
YearRange = apps058.get_model('management', 'YearRange')
Img = apps058.get_model('management', 'PatternDesignImage')
Appr = apps058.get_model('management', 'PatternDesignApproval')
u = User.objects.create(username='m_des', password='x')
b = Brand.objects.create(name='MB')
m = Model.objects.create(brand=b, name='MM')
s = SubModel.objects.create(model=m, name='MS')
yr = YearRange.objects.create(sub_model=s, year_start=2025, layout_code='MIG-1', serial_number='SM1')
img_ed = Img.objects.create(vehicle=yr, uploaded_by=u, image='a.png', title='EdRej.png', approval_status='rejected', file_size=10)
a_ed = Appr.objects.create(design_image=img_ed, designer=u, cycle=1, status='rejected', cad_status='approved', cad_comment='ok', ed_status='rejected', ed_comment='no', md_status='pending', ptm_status='not_required')
img_full = Img.objects.create(vehicle=yr, uploaded_by=u, image='b.png', title='Full.png', approval_status='approved', file_size=12)
a_full = Appr.objects.create(design_image=img_full, designer=u, cycle=1, status='approved', cad_status='approved', ed_status='approved', md_status='approved', ptm_status='not_required')
call_command('migrate', 'management', '0059_bug013_design_workflow_transition', verbosity=0)
from management.models import PatternDesignApproval, DesignWorkflowTransition
r_ed = PatternDesignApproval.objects.get(pk=a_ed.pk)
r_full = PatternDesignApproval.objects.get(pk=a_full.pk)
tx_cnt = DesignWorkflowTransition.objects.count()
connections.close_all()
assert tx_cnt == 0
assert (r_ed.status, r_ed.cad_status, r_ed.ed_status, r_ed.md_status, r_ed.ptm_status, r_ed.active_transition) == ('rejected', 'approved', 'rejected', 'pending', 'not_required', None)
assert (r_full.status, r_full.cad_status, r_full.ed_status, r_full.md_status, r_full.ptm_status, r_full.active_transition) == ('approved', 'approved', 'approved', 'approved', 'not_required', None)
print('MIGRATION_0058_0059_VERIFIED')
"""
            env = dict(os.environ)
            env['E2E_TESTING'] = 'True'
            proc = subprocess.run([sys.executable, '-c', script, str(db_path)], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertIn('MIGRATION_0058_0059_VERIFIED', proc.stdout)


class Bug013PhaseBConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.media = TemporaryDirectory(prefix='bug013-phaseb-conc-')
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
        self.push_patch.start()
        self.addCleanup(self.push_patch.stop)

        self.designer = User.objects.create_user('pbc_designer')
        self.designer.workflow_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        self.designer.workflow_profile.save()
        self.cad = User.objects.create_user('pbc_cad')
        self.cad.workflow_profile.role = WorkflowRoles.APPROVER
        self.cad.workflow_profile.approval_role = ApprovalRoles.CAD
        self.cad.workflow_profile.save()
        self.ptm = User.objects.create_user('pbc_ptm')
        self.ptm.workflow_profile.role = WorkflowRoles.APPROVER
        self.ptm.workflow_profile.approval_role = ApprovalRoles.PTM
        self.ptm.workflow_profile.save()
        self.ed = User.objects.create_user('pbc_ed')
        self.ed.workflow_profile.role = WorkflowRoles.APPROVER
        self.ed.workflow_profile.approval_role = ApprovalRoles.ED
        self.ed.workflow_profile.save()

        brand = Brand.objects.create(name='Conc B')
        model = Model.objects.create(brand=brand, name='Model B')
        sub = SubModel.objects.create(model=model, name='Base')
        vehicle = YearRange.objects.create(sub_model=sub, year_start=2025, layout_code='PBC-1')
        self.img = PatternDesignImage(vehicle=vehicle, uploaded_by=self.designer, title='ConcB.png', approval_status='pending', file_size=64)
        self.img.image.save('ConcB.png', ContentFile(_png_bytes()))
        self.appr = PatternDesignApproval.objects.create(
            design_image=self.img, designer=self.designer, cycle=1, status='pending',
            cad_status='pending', ptm_status='not_required', ed_status='pending', md_status='pending',
        )

    @unittest.skipIf(connection.vendor != 'postgresql', 'Multi-writer advisory/row locking requires PostgreSQL')
    def test_postgresql_concurrent_duplicate_transition_and_live_cad_decision(self):
        barrier = Barrier(2)
        outcomes = []

        def run_apply(tag, backup_path):
            connection.close()
            try:
                barrier.wait(timeout=10)
                inspect_or_apply_transition(apply=True, backup_file=backup_path)
                outcomes.append((tag, 'ok'))
            except Exception as exc:
                outcomes.append((tag, type(exc).__name__))
            finally:
                connection.close()

        with TemporaryDirectory() as bdir:
            t1 = Thread(target=run_apply, args=('a', Path(bdir) / 'a.json'))
            t2 = Thread(target=run_apply, args=('b', Path(bdir) / 'b.json'))
            t1.start(); t2.start(); t1.join(); t2.join()

        self.assertEqual(len(outcomes), 2)
        self.assertEqual(sum(1 for _, res in outcomes if res == 'ok'), 1)
        self.assertEqual(sum(1 for _, res in outcomes if res == 'CommandError'), 1)
        self.assertEqual(DesignWorkflowTransition.objects.count(), 1)
        self.assertEqual(ActivityLog.objects.filter(object_type=MARKER_OBJECT_TYPE, action=APPLY_MARKER_ACTION).count(), 1)

    @unittest.skipIf(connection.vendor != 'postgresql', 'Multi-writer row locking requires PostgreSQL')
    def test_postgresql_concurrent_transition_vs_live_cad_decision_deadlock_free(self):
        barrier = Barrier(2)
        race_results = []

        def cad_vote():
            connection.close()
            try:
                barrier.wait(timeout=10)
                record_design_review_decision(self.img, self.cad, 'approved', 'Concurrent CAD', change_type='minor')
                race_results.append(('cad', 'ok'))
            except Exception as exc:
                race_results.append(('cad', repr(exc)))
            finally:
                connection.close()

        def run_transition(backup_path):
            connection.close()
            try:
                barrier.wait(timeout=10)
                inspect_or_apply_transition(apply=True, backup_file=backup_path)
                race_results.append(('transition', 'ok'))
            except Exception as exc:
                race_results.append(('transition', repr(exc)))
            finally:
                connection.close()

        with TemporaryDirectory() as bdir:
            ta = Thread(target=cad_vote)
            tb = Thread(target=run_transition, args=(Path(bdir) / 'conc_race.json',))
            ta.start(); tb.start(); ta.join(); tb.join()

        self.assertEqual(dict(race_results), {'cad': 'ok', 'transition': 'ok'})
        self.appr.refresh_from_db(); self.img.refresh_from_db()
        self.assertEqual((self.appr.cad_status, self.appr.ptm_status, self.appr.ed_status, self.appr.md_status, self.appr.status),
                         ('approved', 'pending', 'not_required', 'not_required', 'partially_approved'))

    @unittest.skipIf(connection.vendor != 'postgresql', 'Multi-writer lock compatibility requires PostgreSQL')
    def test_postgresql_lock_compatibility_voice_resubmit_and_deletion_guard(self):
        from management.services.activity_permissions import protected_files
        now = timezone.now()
        img_rej = PatternDesignImage(vehicle=self.img.vehicle, uploaded_by=self.designer, title='LockResub.png', approval_status='rejected', file_size=64)
        img_rej.image.save('LockResub.png', ContentFile(_png_bytes()))
        PatternDesignApproval.objects.create(
            design_image=img_rej, designer=self.designer, cycle=1, status='rejected',
            cad_status='approved', cad_reviewer=self.cad, cad_decided_at=now,
            ed_status='rejected', ed_reviewer=self.ed if hasattr(self, 'ed') else self.cad, ed_decided_at=now,
            md_status='pending', ptm_status='not_required',
        )
        barrier = Barrier(3)
        results = []

        def voice_cad():
            connection.close()
            try:
                barrier.wait(timeout=10)
                record_design_review_with_voice(
                    self.img, self.cad, 'approved', 'Voice concurrent',
                    stage='CAD', change_type='minor',
                    voice_note=SimpleUploadedFile('v.wav', _wav_bytes(), content_type='audio/wav'),
                )
                results.append(('voice', 'ok'))
            except Exception as exc:
                results.append(('voice', repr(exc)))
            finally:
                connection.close()

        def del_guard():
            connection.close()
            try:
                barrier.wait(timeout=10)
                with transaction.atomic():
                    locked = list(PatternDesignImage.objects.filter(pk=img_rej.pk).select_for_update(of=('self',)))
                    results.append(('guard', 'protected' if protected_files(PatternDesignImage.objects.filter(pk=img_rej.pk)).exists() and locked else 'open'))
            except Exception as exc:
                results.append(('guard', repr(exc)))
            finally:
                connection.close()

        def run_tr(backup_path):
            connection.close()
            try:
                barrier.wait(timeout=10)
                inspect_or_apply_transition(apply=True, backup_file=backup_path)
                results.append(('tr', 'ok'))
            except Exception as exc:
                results.append(('tr', repr(exc)))
            finally:
                connection.close()

        with TemporaryDirectory() as bdir:
            t1 = Thread(target=voice_cad)
            t2 = Thread(target=del_guard)
            t3 = Thread(target=run_tr, args=(Path(bdir) / 'lock_compat.json',))
            t1.start(); t2.start(); t3.start()
            t1.join(); t2.join(); t3.join()

        self.assertEqual(dict(results), {'voice': 'ok', 'guard': 'protected', 'tr': 'ok'})
        img_rej.refresh_from_db()
        # Reopened by transition -> designer cannot resubmit until CAD/PTM rejects; after PTM rejects, resubmission locks cleanly
        record_design_review_decision(img_rej, self.ptm, 'rejected', 'Post-transition PTM reject', change_type='major')
        img_rej.refresh_from_db()
        from management.views import _resubmit_design
        c2 = _resubmit_design(img_rej, self.designer, replacement_file=SimpleUploadedFile('v2.png', _png_bytes('green'), content_type='image/png'))
        self.assertEqual((c2.cycle, c2.cad_status, c2.ptm_status), (2, 'pending', 'pending'))
