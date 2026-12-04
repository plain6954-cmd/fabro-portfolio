"""Playwright Chrome E2E tests for BUG #014 Administrator Approval Reset Control."""
from datetime import timedelta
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
from django.db import connection
from django.test import Client, override_settings
from PIL import Image
from playwright.sync_api import expect, sync_playwright

from management import tests_browser_swatch_photos as browser_support
from management.models import (
    ActivityRole,
    ApprovalRoles,
    Brand,
    DesignApprovalResetAudit,
    Model,
    PatternDesignImage,
    SubModel,
    WorkflowRoles,
    YearRange,
)
from management.services.activity_permissions import REGISTRY, legacy_role_defaults
from management.services.role_hierarchy import window_keys
from management.services.design_approvals import (
    record_design_review_decision,
    submit_design_for_approval,
)
from management.services.design_review_voice import record_design_review_with_voice


ARTIFACT_DIR = Path(r'C:\Users\POWER-13\.gemini\antigravity\brain\4d12d8df-c492-422c-a2d8-c47da1435c7c')


def _png_bytes(color='steelblue'):
    buf = io.BytesIO()
    Image.new('RGB', (120, 80), color).save(buf, 'PNG')
    return buf.getvalue()


def _wav_bytes():
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b'\x02\x00' * 1600)
    return buf.getvalue()


class Bug014AdminApprovalResetBrowserTests(StaticLiveServerTestCase):
    """Verify desktop and mobile admin undo controls, modal flows, live chat safety, and negative screens."""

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

    def _fixture_teardown(self):
        # StaticLiveServerTestCase runs TransactionTestCase flush between tests; SQLite
        # invokes BEFORE DELETE triggers on DELETE FROM rows during test-DB wipe.
        if connection.vendor == 'sqlite':
            mig = importlib.import_module('management.migrations.0060_bug014_admin_approval_reset')
            with connection.schema_editor() as schema_editor:
                mig.remove_reset_immutability_triggers(None, schema_editor)
            try:
                super()._fixture_teardown()
            finally:
                with connection.schema_editor() as schema_editor:
                    mig.install_reset_immutability_triggers(None, schema_editor)
        else:
            super()._fixture_teardown()

    def setUp(self):
        self.media = TemporaryDirectory(prefix='bug014-browser-media-')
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

        self.designer = self._make_user('br14_designer', WorkflowRoles.FREELANCE_3D_DESIGNER)
        self.cad = self._make_user('br14_cad', WorkflowRoles.APPROVER, ApprovalRoles.CAD)
        self.ptm = self._make_user('br14_ptm', WorkflowRoles.APPROVER, ApprovalRoles.PTM)
        self.ed = self._make_user('br14_ed', WorkflowRoles.APPROVER, ApprovalRoles.ED)
        self.md = self._make_user('br14_md', WorkflowRoles.APPROVER, ApprovalRoles.MD)
        self.pm = self._make_user('br14_pm', WorkflowRoles.APPROVER, ApprovalRoles.PM)
        self.admin = self._make_user('br14_admin', WorkflowRoles.ADMIN)

        brand = Brand.objects.create(name='Browser Brand 14')
        model = Model.objects.create(brand=brand, name='Browser Model 14')
        sub = SubModel.objects.create(model=model, name='Base')
        self.vehicle = YearRange.objects.create(
            sub_model=sub, year_start=2025, year_end=2026,
            serial_number='PAT-BR14', layout_code='BR14-01',
        )

        self.ref_img = PatternDesignImage(vehicle=self.vehicle, uploaded_by=self.ptm, title='Reference.png', is_reference=True, file_size=64)
        self.ref_img.image.save('Reference.png', ContentFile(_png_bytes('navy')))

        self.design = PatternDesignImage(vehicle=self.vehicle, uploaded_by=self.designer, title='DoorTrim.png', approval_status='pending', file_size=64)
        self.design.image.save('DoorTrim.png', ContentFile(_png_bytes('teal')))
        submit_design_for_approval(self.design, self.designer)
        record_design_review_with_voice(
            self.design, self.cad, 'approved', 'CAD approved initially',
            stage='CAD', change_type='minor',
            voice_note=SimpleUploadedFile('cad_note.wav', _wav_bytes(), content_type='audio/wav'),
        )
        record_design_review_decision(self.design, self.ptm, 'approved', 'PTM approved initially', change_type='major')
        self.design.refresh_from_db()

        self.errors, self.console_errors, self.http_errors = [], [], []
        self.context = None

    def tearDown(self):
        if self.context:
            self.context.close()
        self.assertTrue(self.server_thread.httpd.drain())
        self.assertEqual((self.errors, self.console_errors, self.http_errors), ([], [], []))
        super().tearDown()

    @staticmethod
    def _make_user(username, role, approval_role=''):
        user = User.objects.create_user(username=username, password='pw')
        user.workflow_profile.role = role
        user.workflow_profile.approval_role = approval_role
        user.workflow_profile.save()
        return user

    def _new_page(self, user, viewport=None):
        if self.context:
            self.context.close()
        self.context = self.browser.new_context(viewport=viewport or {'width': 1280, 'height': 860})
        page = self.context.new_page()
        page.set_default_timeout(15000)
        page.on('pageerror', lambda err: self.errors.append(str(err)))
        page.on('console', lambda msg: self.console_errors.append(msg.text) if msg.type == 'error' else None)
        page.on('response', lambda res: self.http_errors.append((res.status, res.url))
                if res.status >= 400 and '/favicon.ico' not in res.url else None)
        client = Client()
        client.force_login(user)
        host = urlparse(self.live_server_url).hostname
        cookies = [{'name': k, 'value': v.value, 'domain': host, 'path': '/'} for k, v in client.cookies.items()]
        self.context.add_cookies(cookies)
        return page

    def test_standalone_admin_reset_modal_cancel_confirm_history_and_md_denial(self):
        # Non-admin MD sees zero undo controls
        md_page = self._new_page(self.md)
        md_page.goto(f'{self.live_server_url}/design-approvals/{self.design.pk}/')
        md_page.locator('#review-tab-cad').click()
        expect(md_page.locator('[data-reset-stage-btn]')).to_have_count(0)
        md_page.screenshot(path=str(ARTIFACT_DIR / 'bug014_09_unauthorized_md_no_undo.png'))

        # Admin sees undo control on standalone workflow page
        page = self._new_page(self.admin)
        page.goto(f'{self.live_server_url}/design-approvals/{self.design.pk}/')
        page.locator('#review-tab-cad').click()
        undo_btn = page.locator('[data-reset-stage-btn="cad"]')
        expect(undo_btn).to_be_visible()
        page.screenshot(path=str(ARTIFACT_DIR / 'bug014_01_standalone_undo.png'))

        # Cancel leaves CAD Approved unchanged
        undo_btn.click()
        dialog = page.locator('[data-reset-confirm-dialog]')
        expect(dialog).to_be_visible()
        expect(dialog.locator('[data-reset-dialog-title]')).to_contain_text('CAD')
        page.screenshot(path=str(ARTIFACT_DIR / 'bug014_04_confirm_dialog_blank_reason.png'))
        dialog.locator('[data-reset-cancel]').click()
        expect(dialog).not_to_be_visible()
        expect(page.locator('#review-cad')).to_have_attribute('data-stage-status', 'approved')

        # Confirm with reason resets CAD only, preserves PTM Approved, logs immutable audit & archived voice note
        undo_btn.click()
        dialog.locator('#resetReasonInput').fill('CAD edge tolerance review needed')
        dialog.locator('[data-reset-submit]').click()
        page.wait_for_load_state('networkidle')

        page.locator('#review-tab-cad').click()
        expect(page.locator('#review-cad')).to_have_attribute('data-stage-status', 'pending')
        expect(page.locator('#review-tab-cad')).to_contain_text('Pending')
        expect(page.locator('#review-tab-ptm')).to_contain_text('Approved')
        expect(page.locator('[data-reset-stage-btn="cad"]')).to_have_count(0)
        expect(page.locator('[data-reset-stage-btn="ptm"]')).to_have_count(1)
        page.screenshot(path=str(ARTIFACT_DIR / 'bug014_05_after_reset_pending.png'))

        history = page.locator('.review-history')
        if history.get_attribute('open') is None:
            history.locator('summary').click()
        expect(history).to_contain_text('Decision Reset')
        expect(history).to_contain_text('CAD edge tolerance review needed')
        expect(history.locator('.review-history-reset-entry .review-voice-bubble')).to_have_count(1)
        page.screenshot(path=str(ARTIFACT_DIR / 'bug014_06_history_archived_voice.png'))

    def test_comparison_workspace_desktop_and_mobile_reset_preserves_live_chat_and_hides_non_target_screens(self):
        # Open Pattern Master page -> ensure zero undo buttons on gallery cards -> open Comparison Viewer
        page = self._new_page(self.admin, viewport={'width': 1280, 'height': 860})
        page.goto(f'{self.live_server_url}/design-approvals/{self.design.pk}/')
        expect(page.locator('[data-design-comparison]')).to_be_visible()
        page.locator('[data-design-comparison]').click()

        comp_dialog = page.locator('#designComparisonViewer')
        expect(comp_dialog).to_be_visible()

        # Send a live Pattern Chat message AND type an unsent draft before resetting, plus record DOM identities
        chat_input = comp_dialog.locator('#chatInputText')
        expect(chat_input).to_be_visible()
        chat_input.fill('Check seam offset before resetting CAD')
        comp_dialog.locator('#chatActionBtn').click()
        expect(comp_dialog.locator('#patternChatMessages')).to_contain_text('Check seam offset before resetting CAD')
        chat_input.fill('Unsent admin draft survives reset')
        comp_dialog.evaluate("""() => {
            const getChatRoot = () => {
                const shared = document.querySelector('#designComparisonViewer [data-comparison-pattern-chat]');
                if (shared?.shadowRoot?.querySelector('#patternChatMessages')) return shared.shadowRoot;
                if (shared?.querySelector('#patternChatMessages')) return shared;
                const fileRoot = document.querySelector('#designComparisonViewer [data-approval-file]')?.shadowRoot;
                return fileRoot || document;
            };
            window.__bug014GetChatRoot = getChatRoot;
            const r = getChatRoot();
            window.__bug014MsgsEl = r.querySelector('#patternChatMessages');
            window.__bug014InpEl = r.querySelector('#chatInputText');
        }""")

        # Admin sees undo icon inside comparison workspace and resets CAD with blank reason + double-submit guard
        cad_undo = comp_dialog.locator('[data-reset-stage-btn="cad"]')
        expect(cad_undo).to_be_visible()
        page.screenshot(path=str(ARTIFACT_DIR / 'bug014_02_comparison_undo.png'))
        cad_undo.click()

        reset_modal = comp_dialog.locator('[data-reset-confirm-dialog]')
        expect(reset_modal).to_be_visible()
        reset_posts = []
        page.on('request', lambda req: reset_posts.append(req.url) if '/reset-stage/' in req.url and req.method == 'POST' else None)
        reset_modal.locator('[data-reset-submit]').evaluate("btn => { btn.click(); btn.click(); }")

        # CAD becomes pending, PTM remains Approved, unsent chat draft + DOM node identities survive reset
        expect(comp_dialog.locator('[data-review-card="cad"]')).to_have_attribute('data-stage-status', 'pending')
        self.assertEqual(len(reset_posts), 1, 'Double-click submit must dispatch at most one reset POST')
        expect(comp_dialog.locator('[data-review-card="ptm"]')).to_have_attribute('data-stage-status', 'approved')
        expect(comp_dialog.locator('#patternChatMessages')).to_contain_text('Check seam offset before resetting CAD')
        expect(chat_input).to_have_value('Unsent admin draft survives reset')
        same_dom = comp_dialog.evaluate("""() => {
            const r = window.__bug014GetChatRoot();
            return Boolean(window.__bug014MsgsEl) && Boolean(window.__bug014InpEl)
                && window.__bug014MsgsEl === r.querySelector('#patternChatMessages')
                && window.__bug014InpEl === r.querySelector('#chatInputText');
        }""")
        self.assertTrue(same_dom, 'Live chat region was replaced or reinitialized during reset')
        history_drawer = comp_dialog.locator('.approval-history-drawer')
        history_drawer.locator('summary').first.click()
        expect(history_drawer).to_contain_text('Decision Reset')

        # Switch to 390px Mobile layout -> Approval tab -> PTM undo icon is visible and works without horizontal overflow
        page.set_viewport_size({'width': 390, 'height': 844})
        comp_dialog.locator('[data-mobile-side="approval"]').click()
        ptm_undo = comp_dialog.locator('[data-reset-stage-btn="ptm"]')
        expect(ptm_undo).to_be_visible()
        page.screenshot(path=str(ARTIFACT_DIR / 'bug014_03_mobile_approval_undo.png'))
        ptm_undo.click()
        mobile_modal = comp_dialog.locator('[data-reset-confirm-dialog]')
        expect(mobile_modal).to_be_visible()
        # Check dialog fits within 390px mobile viewport
        box = mobile_modal.locator('.comparison-reset-dialog').bounding_box()
        self.assertLessEqual(box['x'] + box['width'], 390.5)
        mobile_modal.locator('#comparisonResetReason').fill('Mobile verify PTM reset')
        mobile_modal.locator('[data-reset-submit]').click()
        expect(comp_dialog.locator('[data-review-card="ptm"]')).to_have_attribute('data-stage-status', 'pending')
        expect(comp_dialog.locator('.workspace-heading-title-row')).to_contain_text('Pending')

        # Switch back to desktop to verify stale 409 response in browser without losing UI state
        page.set_viewport_size({'width': 1280, 'height': 860})
        comp_dialog.locator('[data-comparison-action="close"]').click()

        # Non-target screens show ZERO undo buttons even for Admin
        page.goto(f'{self.live_server_url}/car-details/?subwindow=3d-status')
        expect(page.locator('[data-reset-stage-btn]')).to_have_count(0)
        page.screenshot(path=str(ARTIFACT_DIR / 'bug014_07_3d_status_no_undo.png'))

        page.goto(f'{self.live_server_url}/car-details/?vehicle_id={self.vehicle.pk}&tab=design-options')
        page.locator('#sidebarNav3DDesignBtn').click()
        expect(page.locator(f'#design3DFilesGallery [data-file-id="{self.design.pk}"]')).to_be_visible()
        expect(page.locator('[data-reset-stage-btn]')).to_have_count(0)
        page.screenshot(path=str(ARTIFACT_DIR / 'bug014_08_uploaded_cards_no_undo.png'))

        for path in (
            '/approvals/?stage=designer&status=all',
            '/admin-panel/control-tower/',
        ):
            page.goto(f'{self.live_server_url}{path}')
            expect(page.locator('[data-reset-stage-btn]')).to_have_count(0)

        self.assertEqual(DesignApprovalResetAudit.objects.filter(design_image=self.design).count(), 2)

    def test_phase3_custom_role_admin_reset_and_chat_independence_in_browser(self):
        # Custom ActivityRole predating BUG #014 (omits design_approval.reset) assigned to an Admin
        perms = legacy_role_defaults({'role': WorkflowRoles.ADMIN, 'is_superuser': False})
        perms.pop('design_approval.reset', None)
        wins = {wkey: True for wkey in window_keys()}
        custom_admin_role = ActivityRole.objects.create(
            name='Legacy Custom Admin', short_name='LCA', permissions=perms, windows=wins,
        )
        custom_admin = self._make_user('br14_custom_admin', WorkflowRoles.ADMIN)
        custom_admin.workflow_profile.activity_role = custom_admin_role
        custom_admin.workflow_profile.save()

        # Seed chat message from ED on a CAD/PTM design + authorize non-reviewer viewer for chat
        ed_page = self._new_page(self.ed)
        ed_page.goto(f'{self.live_server_url}/design-approvals/{self.design.pk}/')
        ed_page.locator('[data-design-comparison]').click()
        ed_comp = ed_page.locator('#designComparisonViewer')
        expect(ed_comp.locator('#chatInputText')).to_be_visible()
        expect(ed_comp.locator('[data-reset-stage-btn]')).to_have_count(0)
        ed_comp.locator('#chatInputText').fill('ED retains independent chat on CAD/PTM')
        ed_comp.locator('#chatActionBtn').click()
        expect(ed_comp.locator('#patternChatMessages')).to_contain_text('ED retains independent chat on CAD/PTM')

        # Approved sibling upload (older than self.design so self.design stays latest_upload_id)
        # lets an authorized non-reviewer (Factory Viewer) open Comparison Chat from #3d-design.
        approved_design = PatternDesignImage(
            vehicle=self.vehicle, uploaded_by=self.designer, title='ApprovedSibling.png',
            approval_status='approved', approved_by=self.ptm, file_size=64,
        )
        approved_design.image.save('ApprovedSibling.png', ContentFile(_png_bytes('forestgreen')))
        PatternDesignImage.objects.filter(pk=approved_design.pk).update(
            uploaded_at=self.design.uploaded_at - timedelta(minutes=5),
        )
        approved_design.refresh_from_db()
        submit_design_for_approval(approved_design, self.designer)
        record_design_review_decision(approved_design, self.cad, 'approved', 'Sibling CAD ok', change_type='minor')
        record_design_review_decision(approved_design, self.ptm, 'approved', 'Sibling PTM ok', change_type='minor')

        # Custom-role Admin sees undo button without manual opt-in and resets CAD; chat stays live
        adm_page = self._new_page(custom_admin)
        adm_page.goto(f'{self.live_server_url}/design-approvals/{self.design.pk}/')
        adm_page.locator('[data-design-comparison]').click()
        adm_comp = adm_page.locator('#designComparisonViewer')
        expect(adm_comp.locator('[data-reset-stage-btn="cad"]')).to_be_visible()
        expect(adm_comp.locator('#patternChatMessages')).to_contain_text('ED retains independent chat on CAD/PTM')
        adm_comp.locator('[data-reset-stage-btn="cad"]').click()
        adm_comp.locator('[data-reset-confirm-dialog] [data-reset-submit]').click()
        expect(adm_comp.locator('[data-review-card="cad"]')).to_have_attribute('data-stage-status', 'pending')
        expect(adm_comp.locator('#patternChatMessages')).to_contain_text('ED retains independent chat on CAD/PTM')

        # CAD, PTM, ED, MD, Designer, and authorized non-reviewer (PM) all read & send chat after reset
        # while ED/MD/Designer/PM have zero reset controls and chat remains completely intact.
        for actor, msg in (
            (self.cad, 'CAD post-reset chat works independently'),
            (self.ptm, 'PTM post-reset chat works independently'),
            (self.ed, 'ED post-reset chat works independently'),
            (self.md, 'MD post-reset chat works independently'),
            (self.designer, 'Designer post-reset chat works independently'),
            (self.pm, 'PM non-reviewer post-reset chat works independently'),
        ):
            p = self._new_page(actor)
            p.goto(f'{self.live_server_url}/design-approvals/{self.design.pk}/')
            p.locator('[data-design-comparison]').first.click()
            comp = p.locator('#designComparisonViewer')
            expect(comp.locator('#patternChatMessages')).to_contain_text('ED retains independent chat on CAD/PTM')
            expect(comp.locator('[data-reset-stage-btn]')).to_have_count(0)
            comp.locator('#chatInputText').fill(msg)
            comp.locator('#chatActionBtn').click()
            expect(comp.locator('#patternChatMessages')).to_contain_text(msg)

        # Stale browser request handling: open PTM undo modal, reset via backend first, then submit stale modal
        from management.services.design_approvals import reset_design_review_stage
        stale_page = self._new_page(custom_admin)
        stale_page.goto(f'{self.live_server_url}/design-approvals/{self.design.pk}/')
        stale_page.locator('[data-design-comparison]').click()
        stale_comp = stale_page.locator('#designComparisonViewer')
        stale_comp.locator('[data-reset-stage-btn="ptm"]').click()
        reset_design_review_stage(self.design, self.admin, 'ptm', reason='Concurrent reset before stale click')
        stale_comp.locator('[data-reset-confirm-dialog] [data-reset-submit]').click()
        expect(stale_comp.locator('.workspace-feedback.error')).to_be_visible()
        expect(stale_comp.locator('.workspace-feedback.error')).to_contain_text('already pending or was already reset')
        # Exclude expected 409 conflict (and Chrome's corresponding network status log) from unexpected errors
        self.http_errors = [err for err in self.http_errors if not (err[0] == 409 and '/reset-stage/' in err[1])]
        self.console_errors = [msg for msg in self.console_errors if 'status of 409 (Conflict)' not in msg]
