"""Permanent Playwright browser regression tests for BUG #013 CAD/PTM approval workflow."""
import importlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlparse
import wave

from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import Client, override_settings
from django.utils import timezone
from PIL import Image
from playwright.sync_api import expect, sync_playwright

from management import tests_browser_swatch_photos as browser_support
from management.models import (
    ApprovalRoles,
    Brand,
    DesignReviewVoiceNote,
    Model,
    PatternDesignApproval,
    PatternDesignImage,
    SubModel,
    WorkflowRoles,
    YearRange,
)
from management.services.design_approvals import submit_design_for_approval

ARTIFACT_DIR = Path(r'C:\Users\POWER-13\.gemini\antigravity\brain\4d12d8df-c492-422c-a2d8-c47da1435c7c')


class Bug013ReleaseGateMissingBrowserTests(StaticLiveServerTestCase):
    """Browser E2E tests for PTM-first -> CAD approval and independent Pattern Master pagination."""

    server_thread_class = browser_support.SwatchLiveServerThread

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(channel='chrome', headless=True)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
            cls.playwright.stop()
        finally:
            super().tearDownClass()

    def setUp(self):
        self.media = TemporaryDirectory(prefix='bug013-browser-media-')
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

        self.designer = User.objects.create_user('bug013_browser_designer')
        self.designer.workflow_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        self.designer.workflow_profile.save()

        self.cad = User.objects.create_user('bug013_browser_cad')
        self.cad.workflow_profile.role = WorkflowRoles.APPROVER
        self.cad.workflow_profile.approval_role = ApprovalRoles.CAD
        self.cad.workflow_profile.save()

        self.ptm = User.objects.create_user('bug013_browser_ptm')
        self.ptm.workflow_profile.role = WorkflowRoles.APPROVER
        self.ptm.workflow_profile.approval_role = ApprovalRoles.PTM
        self.ptm.workflow_profile.save()

        self.brand = Brand.objects.create(name='Gate Brand')
        self.model = Model.objects.create(brand=self.brand, name='Gate Model')
        self.sub = SubModel.objects.create(model=self.model, name='Base')
        self.errors, self.console_errors, self.http_errors = [], [], []
        self.context = None

    def tearDown(self):
        if self.context:
            self.context.close()
        self.assertTrue(self.server_thread.httpd.drain())
        self.assertEqual((self.errors, self.console_errors, self.http_errors), ([], [], []))
        super().tearDown()

    def _fixture_teardown(self):
        if connection.vendor == 'sqlite':
            mig = importlib.import_module('management.migrations.0059_bug013_design_workflow_transition')
            with connection.schema_editor() as editor:
                mig.remove_immutability_triggers(None, editor)
            try:
                super()._fixture_teardown()
            finally:
                with connection.schema_editor() as editor:
                    mig.install_immutability_triggers(None, editor)
        else:
            super()._fixture_teardown()

    def _login(self, user):
        if self.context:
            self.context.close()
            self.assertTrue(self.server_thread.httpd.drain())
        self.context = self.browser.new_context(
            viewport={'width': 1440, 'height': 900},
            reduced_motion='reduce',
        )
        client = Client()
        client.force_login(user)
        self.context.add_cookies([{
            'name': 'sessionid',
            'value': client.session.session_key,
            'domain': urlparse(self.live_server_url).hostname,
            'path': '/',
        }])
        page = self.context.new_page()
        page.on('pageerror', lambda e: self.errors.append(str(e)))
        page.on(
            'console',
            lambda m: self.console_errors.append(m.text)
            if m.type == 'error' and not m.text.startswith('Failed to load resource:')
            else None,
        )
        page.on(
            'response',
            lambda r: self.http_errors.append((r.status, r.url))
            if r.url.startswith(self.live_server_url) and r.status >= 400
            else None,
        )
        return page

    def test_ptm_first_then_cad_approval_in_chrome_and_independent_pattern_pagination(self):
        # Create 22 vehicles -> Pattern Master paginator splits 20 on Page 1 and 2 on Page 2.
        vehicles = [
            YearRange.objects.create(
                sub_model=self.sub,
                br=f'Trim{i:02d}',
                year_start=2025,
                year_end=2026,
                layout_code=f'GATE-{i:02d}',
            )
            for i in range(22)
        ]
        target = vehicles[0]
        buf = io.BytesIO()
        Image.new('RGB', (120, 80), 'teal').save(buf, 'PNG')
        img = PatternDesignImage(
            vehicle=target,
            title='PtmFirstDesign.png',
            uploaded_by=self.designer,
            approval_status='pending',
        )
        img.image.save('PtmFirstDesign.png', ContentFile(buf.getvalue()))
        submit_design_for_approval(img, self.designer)

        # 1. PTM approves first in real Chrome Comparison Workspace -> overall stays Pending, stamp hidden.
        page = self._login(self.ptm)
        page.goto(f'{self.live_server_url}/car-details/?subwindow=3d-status')
        page.evaluate('(id)=>window.openDesignComparison(id)', img.pk)
        expect(page.locator('#designComparisonViewer')).to_be_visible()
        form = page.locator('[data-approval-file] .review-decision-form')
        form.locator('button[name="decision"][value="approved"]').click()
        expect(page.locator('[data-approval-file] .workspace-feedback.success')).to_be_visible()
        expect(page.locator('[data-comparison-stamp]')).not_to_be_visible()
        page.locator('[data-comparison-action="close"]').click()
        row = page.locator(f'tr[data-status-upload="{img.pk}"]')
        expect(row).to_contain_text('PTM: Approved')
        expect(row).to_contain_text('CAD: Pending')
        expect(row).to_contain_text('Overall: Pending')

        img.refresh_from_db()
        appr = img.latest_approval
        self.assertEqual((img.approval_status, appr.ptm_status, appr.cad_status), ('pending', 'approved', 'pending'))

        # 2. CAD approves second in real Chrome -> unanimous APPROVED stamp appears, 3D Status shows Overall: Approved.
        page = self._login(self.cad)
        page.goto(f'{self.live_server_url}/car-details/?subwindow=3d-status')
        page.evaluate('(id)=>window.openDesignComparison(id)', img.pk)
        expect(page.locator('#designComparisonViewer')).to_be_visible()
        form = page.locator('[data-approval-file] .review-decision-form')
        form.locator('button[name="decision"][value="approved"]').click()
        expect(page.locator('[data-approval-file] .workspace-feedback.success')).to_be_visible()
        expect(page.locator('[data-comparison-stamp]')).to_have_text('APPROVED')
        page.locator('[data-comparison-action="close"]').click()
        expect(page.locator(f'tr[data-status-upload="{img.pk}"]')).to_contain_text('Overall: Approved')

        img.refresh_from_db()
        appr = img.latest_approval
        self.assertEqual((img.approval_status, appr.ptm_status, appr.cad_status), ('approved', 'approved', 'approved'))

        # 3. Pattern Master pagination (subwindow=patterns&page=2) remains independent of 3D Status pagination.
        page.goto(f'{self.live_server_url}/car-details/?subwindow=patterns')
        expect(page.locator('#tab-pane-pattern-list')).to_be_visible()
        expect(page.locator('#tab-pane-pattern-list tr[id^="row-view-"]')).to_have_count(20)
        next_link = page.locator('#tab-pane-pattern-list a.pattern-pagination__control--next').last
        expect(next_link).to_be_visible()
        next_href = next_link.get_attribute('href')
        self.assertIn('subwindow=patterns', next_href)
        self.assertIn('page=2', next_href)
        self.assertNotIn('status_page', next_href)
        next_link.click()
        expect(page.locator('#tab-pane-pattern-list')).to_be_visible()
        expect(page.locator('#tab-pane-pattern-list tr[id^="row-view-"]')).to_have_count(2)
        self.assertIn('subwindow=patterns', page.url)
        self.assertIn('page=2', page.url)
        self.assertNotIn('status_page', page.url)


class Bug013PhaseBBrowserTests(StaticLiveServerTestCase):
    """Browser E2E tests for Phase B transitioned CAD/PTM workflows across all surfaces."""

    server_thread_class = browser_support.SwatchLiveServerThread

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(channel='chrome', headless=True)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
            cls.playwright.stop()
        finally:
            super().tearDownClass()

    def setUp(self):
        self.media = TemporaryDirectory(prefix='bug013-pb-browser-')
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

        self.designer = self._user('pbb_designer', WorkflowRoles.FREELANCE_3D_DESIGNER)
        self.cad = self._user('pbb_cad', WorkflowRoles.APPROVER, ApprovalRoles.CAD)
        self.ptm = self._user('pbb_ptm', WorkflowRoles.APPROVER, ApprovalRoles.PTM)
        self.ed = self._user('pbb_ed', WorkflowRoles.APPROVER, ApprovalRoles.ED)
        self.md = self._user('pbb_md', WorkflowRoles.APPROVER, ApprovalRoles.MD)

        brand = Brand.objects.create(name='PhaseB Chrome')
        model = Model.objects.create(brand=brand, name='Apex')
        sub = SubModel.objects.create(model=model, name='LX')
        self.v_reopen = YearRange.objects.create(sub_model=sub, br='Reopen', year_start=2025, year_end=2026, serial_number='S0901', layout_code='PB-B1')
        self.v_cad_rej = YearRange.objects.create(sub_model=sub, br='CadRej', year_start=2025, year_end=2026, serial_number='S0902', layout_code='PB-B2')
        self.v_skip = YearRange.objects.create(sub_model=sub, br='CadSkip', year_start=2025, year_end=2026, serial_number='S0903', layout_code='PB-B3')

        self.errors, self.console_errors, self.http_errors = [], [], []
        self.context = None
        if ARTIFACT_DIR.is_dir():
            self.shot_dir = ARTIFACT_DIR
        else:
            self._tmp_shots = TemporaryDirectory(prefix='bug013-pb-shots-')
            self.addCleanup(self._tmp_shots.cleanup)
            self.shot_dir = Path(self._tmp_shots.name)

    def tearDown(self):
        if self.context:
            self.context.close()
        self.assertTrue(self.server_thread.httpd.drain())
        self.assertEqual((self.errors, self.console_errors, self.http_errors), ([], [], []))
        super().tearDown()

    def _fixture_teardown(self):
        if connection.vendor == 'sqlite':
            mig = importlib.import_module('management.migrations.0059_bug013_design_workflow_transition')
            with connection.schema_editor() as editor:
                mig.remove_immutability_triggers(None, editor)
            try:
                super()._fixture_teardown()
            finally:
                with connection.schema_editor() as editor:
                    mig.install_immutability_triggers(None, editor)
        else:
            super()._fixture_teardown()

    def _user(self, username, role, approval_role=''):
        u = User.objects.create_user(username)
        u.workflow_profile.role = role
        u.workflow_profile.approval_role = approval_role
        u.workflow_profile.save()
        return u

    def _login(self, user, width=1440, height=900):
        if self.context:
            self.context.close()
            self.assertTrue(self.server_thread.httpd.drain())
        self.context = self.browser.new_context(
            viewport={'width': width, 'height': height},
            reduced_motion='reduce',
        )
        client = Client()
        client.force_login(user)
        self.context.add_cookies([{
            'name': 'sessionid',
            'value': client.session.session_key,
            'domain': urlparse(self.live_server_url).hostname,
            'path': '/',
        }])
        page = self.context.new_page()
        page.on('pageerror', lambda e: self.errors.append(str(e)))
        page.on(
            'console',
            lambda m: self.console_errors.append(m.text)
            if m.type == 'error' and not m.text.startswith('Failed to load resource:')
            else None,
        )
        page.on(
            'response',
            lambda r: self.http_errors.append((r.status, r.url))
            if r.url.startswith(self.live_server_url) and r.status >= 400
            else None,
        )
        return page

    def _img(self, vehicle, title, uploader=None, status='pending'):
        buf = io.BytesIO()
        Image.new('RGB', (160, 100), 'steelblue').save(buf, 'PNG')
        im = PatternDesignImage(vehicle=vehicle, title=title, uploaded_by=uploader or self.designer, approval_status=status, file_size=256)
        im.image.save(title, ContentFile(buf.getvalue()))
        return im

    def _wav(self):
        buf = io.BytesIO()
        with wave.open(buf, 'wb') as wf:
            wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000); wf.writeframes(b'\x00\x00' * 800)
        return SimpleUploadedFile('ed_legacy.wav', buf.getvalue(), content_type='audio/wav')

    def test_phase_b_transitioned_workflows_and_history_across_surfaces_in_chrome(self):
        now = timezone.now()
        img_reopen = self._img(self.v_reopen, 'ReopenEdRejection.png', status='rejected')
        img_reopen.rejected_by = self.ed; img_reopen.rejected_at = now; img_reopen.rejection_reason = 'ED prior objection'
        img_reopen.save()
        appr_reopen = PatternDesignApproval.objects.create(
            design_image=img_reopen, designer=self.designer, cycle=1, status='rejected',
            cad_status='approved', cad_reviewer=self.cad, cad_decided_at=now, cad_comment='CAD ok prior', cad_change_type='minor',
            ptm_status='not_required',
            ed_status='rejected', ed_reviewer=self.ed, ed_decided_at=now, ed_comment='ED prior objection', ed_change_type='major',
            md_status='pending',
        )
        DesignReviewVoiceNote.objects.create(
            approval=appr_reopen, reviewer=self.ed, reviewer_name=self.ed.username,
            stage='ED', file=self._wav(), duration_ms=100, waveform=[15, 30, 20],
        )

        img_cad_rej = self._img(self.v_cad_rej, 'CadRejectedRetained.png', status='rejected')
        img_cad_rej.rejected_by = self.cad; img_cad_rej.rejected_at = now; img_cad_rej.rejection_reason = 'CAD geometry fix'
        img_cad_rej.save()
        PatternDesignApproval.objects.create(
            design_image=img_cad_rej, designer=self.designer, cycle=1, status='rejected',
            cad_status='rejected', cad_reviewer=self.cad, cad_decided_at=now, cad_comment='CAD geometry fix', cad_change_type='major',
            ptm_status='not_required', ed_status='approved', ed_reviewer=self.ed, ed_decided_at=now, ed_comment='ED approved prior', ed_change_type='minor',
            md_status='pending',
        )

        img_skip = self._img(self.v_skip, 'CadSkippedConverted.png', uploader=self.cad, status='pending')
        PatternDesignApproval.objects.create(
            design_image=img_skip, designer=self.cad, cycle=1, status='partially_approved',
            cad_status=PatternDesignApproval.SKIPPED_UPLOADER, ptm_status='not_required', ed_status='pending', md_status='pending',
        )

        with TemporaryDirectory() as bdir:
            call_command(
                'transition_legacy_design_approvals',
                apply=True, confirm_token='BUG013-TRANSITION-CAD-PTM',
                backup_file=Path(bdir) / 'chrome_phaseb.json',
            )

        # 1. Desktop 3D Status: only CAD & PTM pills appear; reopened design is Pending, CAD-rejected is Rejected.
        page = self._login(self.ptm, 1440, 900)
        page.goto(f'{self.live_server_url}/car-details/?subwindow=3d-status')
        reopen_row = page.locator(f'tr[data-status-upload="{img_reopen.pk}"]')
        expect(reopen_row).to_contain_text('CAD: Approved')
        expect(reopen_row).to_contain_text('PTM: Pending')
        expect(reopen_row).to_contain_text('Overall: Pending')
        self.assertEqual(reopen_row.locator('[data-stage-role="ED"], [data-stage-role="MD"]').count(), 0)
        cad_rej_row = page.locator(f'tr[data-status-upload="{img_cad_rej.pk}"]')
        expect(cad_rej_row).to_contain_text('CAD: Rejected')
        expect(cad_rej_row).to_contain_text('Overall: Rejected')
        skip_row = page.locator(f'tr[data-status-upload="{img_skip.pk}"]')
        expect(skip_row).to_contain_text('CAD: Pending')
        expect(skip_row).to_contain_text('PTM: Pending')
        page.screenshot(path=str(self.shot_dir / 'phaseb_desktop_3d_status.png'))

        # 2. Comparison Viewer & History Drawer on reopened design: active CAD+PTM cards, preserved ED (Legacy) in History!
        page.evaluate('(id)=>window.openDesignComparison(id)', img_reopen.pk)
        expect(page.locator('#designComparisonViewer')).to_be_visible()
        expect(page.locator('[data-review-card="cad"]')).to_be_visible()
        expect(page.locator('[data-review-card="ptm"]')).to_be_visible()
        self.assertEqual(page.locator('[data-review-card="ed"], [data-review-card="md"]').count(), 0)
        history_drawer = page.locator('details.approval-history-drawer')
        history_drawer.locator('> summary').click()
        expect(history_drawer).to_contain_text('Transitioned CAD/ED/MD')
        expect(history_drawer).to_contain_text('ED prior objection')
        page.screenshot(path=str(self.shot_dir / 'phaseb_comparison_workspace_history.png'))

        # 3. Approvals Workspace (my_pending for PTM): active CAD+PTM grid + preserved legacy transition note
        page.goto(f'{self.live_server_url}/approvals/?stage=designer&status=my_pending')
        card = page.locator(f'#card-design-{img_reopen.pk}')
        expect(card).to_be_visible()
        expect(card).to_contain_text('CAD')
        expect(card).to_contain_text('PTM')
        expect(card.locator('[data-legacy-transition]')).to_contain_text('Reopened from legacy ED/MD rejection')
        page.screenshot(path=str(self.shot_dir / 'phaseb_approvals_workspace.png'))

        # 4. Pattern 3D Gallery & Drawer: only CAD & PTM dots + drawer timeline preserves ED (Legacy) & transition banner
        page.goto(f'{self.live_server_url}/car-details/?vehicle_id={self.v_reopen.pk}&design_only=1#3d-design')
        tile = page.locator(f'.fabro-design-tile[data-file-id="{img_reopen.pk}"]')
        expect(tile).to_be_visible()
        self.assertEqual(tile.locator('.approver-dot-badge').count(), 2)
        tile.locator('.btn-open-tile-drawer').click()
        drawer = page.locator('#designApprovalDrawer')
        expect(drawer).to_be_visible()
        expect(drawer.locator('#drawerCadCard')).to_be_visible()
        expect(drawer.locator('#drawerPtmCard')).to_be_visible()
        expect(drawer.locator('#drawerEdCard')).not_to_be_visible()
        expect(drawer.locator('#drawerMdCard')).not_to_be_visible()
        expect(drawer.locator('#drawerHistoryTimeline')).to_contain_text('ED (Legacy)')
        page.screenshot(path=str(self.shot_dir / 'phaseb_gallery_and_drawer.png'))

        # 5. PTM completes approval via Comparison Workspace -> Overall becomes Approved, then ED sees read-only detail (zero forms).
        page.goto(f'{self.live_server_url}/car-details/?subwindow=3d-status')
        page.evaluate('(id)=>window.openDesignComparison(id)', img_reopen.pk)
        form = page.locator('[data-approval-file] .review-decision-form')
        form.locator('button[name="decision"][value="approved"]').click()
        expect(page.locator('[data-comparison-stamp]')).to_have_text('APPROVED')

        page = self._login(self.ed, 1440, 900)
        page.goto(f'{self.live_server_url}/design-approvals/{img_skip.pk}/')
        self.assertEqual(page.locator('.review-decision-form').count(), 0)

        # 6. Mobile 3D Status at 390px
        page = self._login(self.ptm, 390, 844)
        page.goto(f'{self.live_server_url}/car-details/?subwindow=3d-status')
        mobile_row = page.locator(f'tr[data-status-upload="{img_skip.pk}"]')
        expect(mobile_row).to_be_visible()
        expect(mobile_row).to_contain_text('CAD: Pending')
        expect(mobile_row).to_contain_text('PTM: Pending')
        page.screenshot(path=str(self.shot_dir / 'phaseb_mobile_3d_status.png'))
