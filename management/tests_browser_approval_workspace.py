"""Browser E2E verification of CAD + PTM Approval Workspace and Pattern Chat."""
import io
import os
import re
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlparse

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.files.base import ContentFile
from django.test import Client, override_settings
from django.utils import timezone
from PIL import Image
from playwright.sync_api import expect, sync_playwright

from management import tests_browser_swatch_photos as browser_support
from management.models import (
    ApprovalRoles, Brand, Model, PatternChatMessage, PatternDesignApproval,
    PatternDesignImage, SubModel, WorkflowRoles, YearRange
)
from management.services.design_approvals import (
    record_design_review_decision, submit_design_for_approval
)

ARTIFACTS_DIR = Path(r"C:\Users\POWER-13\.gemini\antigravity\brain\a3834655-7097-45f2-9706-06b7662d4700")


class ApprovalWorkspaceBrowserTests(StaticLiveServerTestCase):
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
        self.media = TemporaryDirectory(prefix='approval-browser-')
        self.addCleanup(self.media.cleanup)
        config = override_settings(
            MEDIA_ROOT=self.media.name,
            USE_S3_STORAGE=False,
            USE_SUPABASE_STORAGE=False,
            STORAGES={
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
            }
        )
        config.enable()
        self.addCleanup(config.disable)
        push = patch('management.services.push_notifications.send_push_to_user')
        push.start()
        self.addCleanup(push.stop)

        # 1. Create accounts
        self.designer = self._create_user('browser_designer', WorkflowRoles.FREELANCE_3D_DESIGNER)
        self.cad_user = self._create_user('browser_cad', WorkflowRoles.APPROVER, ApprovalRoles.CAD)
        self.ptm_user = self._create_user('browser_ptm', WorkflowRoles.APPROVER, ApprovalRoles.PTM)

        # 2. Create vehicle
        brand = Brand.objects.create(name='FABRO Studio')
        model = Model.objects.create(brand=brand, name='Apex')
        sub = SubModel.objects.create(model=model, name='GTX')
        self.vehicle = YearRange.objects.create(
            sub_model=sub, br='Apex GTX', year_start=2024, year_end=2026,
            serial_number='PAT-E2E-001', layout_code='APEX-GTX-2024'
        )

        # 3. Create reference image
        self.ref_image = PatternDesignImage(
            vehicle=self.vehicle, title='Apex_Reference_Front.png',
            is_reference=True, uploaded_by=self.cad_user, approval_status='approved'
        )
        self.ref_image.image.save('Apex_Reference_Front.png', ContentFile(self._raw_image('gray')))
        self.ref_image.save()

        # 4. Create uploaded design image
        self.upload_image = PatternDesignImage(
            vehicle=self.vehicle, title='Apex_Design_v1.png',
            is_reference=False, uploaded_by=self.designer, approval_status='pending'
        )
        self.upload_image.image.save('Apex_Design_v1.png', ContentFile(self._raw_image('royalblue')))
        self.upload_image.save()

        # 4b. Create second uploaded design image for persistent chat across uploads verification
        self.upload_image_v2 = PatternDesignImage(
            vehicle=self.vehicle, title='Apex_Design_v2.png',
            is_reference=False, uploaded_by=self.designer, approval_status='pending'
        )
        self.upload_image_v2.image.save('Apex_Design_v2.png', ContentFile(self._raw_image('darkgreen')))
        self.upload_image_v2.save()
        submit_design_for_approval(self.upload_image_v2, self.designer)

        # Ensure upload_image (v1) has a later timestamp so it opens first as latest
        self.upload_image.uploaded_at = timezone.now() + timedelta(seconds=10)
        self.upload_image.save(update_fields=['uploaded_at'])

        # 5. Submit for approval & record CAD approval (leaving PTM pending)
        submit_design_for_approval(self.upload_image, self.designer)
        record_design_review_decision(
            self.upload_image, self.cad_user, 'approved',
            'CAD geometry check verified. Pattern lines align cleanly.', change_type='minor'
        )
        self.upload_image.refresh_from_db()

        # 6. Seed pattern chat messages
        PatternChatMessage.objects.create(
            pattern=self.vehicle, sender=self.cad_user,
            message='CAD geometry check complete. PTM please verify seam margins and stitch density.'
        )
        PatternChatMessage.objects.create(
            pattern=self.vehicle, sender=self.designer,
            message='Acknowledged. Outer seam margins have been set to 8mm with reinforced double stitch.'
        )

        self.context = None
        self.errors = []
        self.console_errors = []
        self.http_errors = []

    def tearDown(self):
        if self.context:
            self.context.close()
        self.assertTrue(self.server_thread.httpd.drain())
        super().tearDown()

    def _create_user(self, username, role, approval_role=''):
        user = get_user_model().objects.create_user(username, password='TestPassword123!')
        profile = user.workflow_profile
        profile.role = role
        profile.approval_role = approval_role
        profile.save()
        return user

    def _raw_image(self, color='royalblue'):
        stream = io.BytesIO()
        Image.new('RGB', (160, 100), color).save(stream, 'PNG')
        return stream.getvalue()

    def _login(self, user):
        if self.context:
            self.context.close()
            self.assertTrue(self.server_thread.httpd.drain())
        self.context = self.browser.new_context(
            viewport={'width': 1440, 'height': 900},
            has_touch=True, reduced_motion='reduce'
        )
        client = Client()
        client.force_login(user)
        self.context.add_cookies([{
            'name': 'sessionid',
            'value': client.session.session_key,
            'domain': urlparse(self.live_server_url).hostname,
            'path': '/'
        }])
        self.page = self.context.new_page()
        self.page.on('pageerror', lambda error: self.errors.append(str(error)))
        self.page.on('console', lambda msg: self.console_errors.append(msg.text) if msg.type == 'error' and not msg.text.startswith('Failed to load resource:') else None)
        self.page.on('response', lambda resp: self.http_errors.append((resp.status, resp.url)) if resp.url.startswith(self.live_server_url) and resp.status >= 400 and resp.status != 404 else None)
        self.page.on('dialog', lambda dialog: dialog.accept())

    def test_cad_ptm_approval_workspace_and_chat(self):
        # 1. Login as PTM Approver
        self._login(self.ptm_user)

        # 2. Navigate to car details 3D Design tab
        target_url = f"{self.live_server_url}/car-details/?vehicle_id={self.vehicle.pk}#3d-design"
        self.page.goto(target_url)
        self.page.wait_for_load_state('networkidle')
        expect(self.page.locator(f'#design3DFilesGallery [data-file-id="{self.upload_image.pk}"]')).to_be_visible()

        # 3. Open Design Comparison Viewer
        self.page.evaluate('(id) => window.openDesignComparison(id)', self.upload_image.pk)
        viewer = self.page.locator('#designComparisonViewer')
        expect(viewer).to_be_visible()

        # 4. Wait for Approval Workspace host and shadow root contents to mount
        approval_panel = self.page.locator('.comparison-approval-panel')
        expect(approval_panel).to_be_visible()

        top_region = self.page.locator('.comparison-approval-top-region')
        expect(top_region).to_be_visible()

        # --- REGION A VERIFICATION ---
        # Eyebrow check
        eyebrow = self.page.locator('.workspace-eyebrow')
        expect(eyebrow).to_contain_text('DESIGN APPROVAL')

        # Status badge: partially approved
        status_badge = self.page.locator('.workspace-approval-heading .review-status')
        expect(status_badge).to_contain_text('Partially Approved')

        # Parallel review cards: CAD (approved) and PTM (pending)
        cad_card = self.page.locator('.cad-ptm-card[data-review-card="cad"]')
        expect(cad_card).to_be_visible()
        expect(cad_card).to_contain_text('Approved')
        expect(cad_card).to_contain_text('CAD geometry check verified')

        ptm_card = self.page.locator('.cad-ptm-card[data-review-card="ptm"]')
        expect(ptm_card).to_be_visible()
        expect(ptm_card).to_contain_text('Pending')

        # ED and MD cards must NOT be displayed
        expect(self.page.locator('.cad-ptm-card[data-review-card="ed"]')).not_to_be_visible()
        expect(self.page.locator('.cad-ptm-card[data-review-card="md"]')).not_to_be_visible()

        # Approval action form for PTM
        ptm_form = self.page.locator('#ptmReviewForm')
        expect(ptm_form).to_be_visible()
        expect(self.page.locator('#ptmReviewForm input[name="change_type"][value="minor"]')).to_be_visible()
        expect(self.page.locator('#ptmReviewForm input[name="change_type"][value="major"]')).to_be_visible()
        expect(self.page.locator('#ptmReviewForm button[name="decision"][value="approved"]')).to_be_visible()
        expect(self.page.locator('#ptmReviewForm button[name="decision"][value="rejected"]')).to_be_visible()

        # --- REGION B VERIFICATION (Pattern Chat & Scrollbar Invisibility) ---
        chat_messages = self.page.locator('#patternChatMessages')
        expect(chat_messages).to_be_visible()

        # Verify chat messages are loaded
        expect(chat_messages).to_contain_text('CAD geometry check complete')
        expect(chat_messages).to_contain_text('Outer seam margins have been set')

        # Verify COMPLETELY INVISIBLE scrollbar properties
        scrollbar_props = chat_messages.evaluate("""(el) => {
            const style = window.getComputedStyle(el);
            return {
                scrollbarWidth: style.scrollbarWidth,
                msOverflowStyle: style.msOverflowStyle,
                clientWidth: el.clientWidth,
                offsetWidth: el.offsetWidth,
                hasZeroGutter: el.clientWidth === el.offsetWidth
            };
        }""")
        self.assertEqual(scrollbar_props['scrollbarWidth'], 'none')
        self.assertTrue(scrollbar_props['hasZeroGutter'], f"Scrollbar takes up horizontal space: clientWidth={scrollbar_props['clientWidth']}, offsetWidth={scrollbar_props['offsetWidth']}")

        # Verify Bug #005 Date separator and message timestamp format
        date_divider = self.page.locator('.chat-date-divider').first
        expect(date_divider).to_be_visible()
        date_text = date_divider.text_content().strip()
        self.assertTrue(re.match(r'^\d{2}/\d{2}/\d{2}$', date_text), f"Date divider {date_text} does not match DD/MM/YY")
        self.assertNotIn("Today", date_text)
        self.assertNotIn("Yesterday", date_text)

        # Verify Message timestamp format (h:mm AM/PM) and rightmost position in bubble footer
        bubble_time = self.page.locator('.bubble-time').first
        expect(bubble_time).to_be_visible()
        time_text = bubble_time.text_content().strip()
        self.assertTrue(re.match(r'^\d{1,2}:\d{2}\s+(AM|PM)$', time_text), f"Message time {time_text} does not match h:mm AM/PM")

        footer_elements = bubble_time.evaluate("""(el) => {
            const footer = el.parentElement;
            const children = Array.from(footer.children);
            const timeIdx = children.indexOf(el);
            const actions = footer.querySelector('.bubble-actions');
            const actionsIdx = actions ? children.indexOf(actions) : -1;
            return {
                isLastChild: timeIdx === children.length - 1,
                comesAfterActions: actionsIdx === -1 || timeIdx > actionsIdx
            };
        }""")
        self.assertTrue(footer_elements['isLastChild'], "bubble-time must be rightmost child in bubble-footer")
        self.assertTrue(footer_elements['comesAfterActions'], "bubble-time must appear after bubble-actions")

        # --- REGION C VERIFICATION (WhatsApp-style Input Bar) ---
        emoji_btn = self.page.locator('#chatEmojiBtn')
        expect(emoji_btn).to_be_visible()

        chat_input = self.page.locator('#chatInputText')
        expect(chat_input).to_be_visible()

        # Verify Bug #004 focus override prevents second rectangular border
        chat_input.focus()
        outline_style = chat_input.evaluate("el => window.getComputedStyle(el).outlineStyle")
        self.assertIn(outline_style, ['none', ''])

        action_btn = self.page.locator('#chatActionBtn')
        expect(action_btn).to_be_visible()
        self.assertEqual(action_btn.get_attribute('data-mode'), 'mic')

        # --- SCREENSHOT 1: Initial state (Mic button visible, parallel CAD+PTM cards, Chat history) ---
        shot_initial = ARTIFACTS_DIR / "approval-workspace-initial-1440.png"
        self.page.screenshot(path=str(shot_initial))
        self.assertTrue(shot_initial.exists() and shot_initial.stat().st_size > 1000)

        # --- DYNAMIC INTERACTION: Typing text transforms Mic into Send ---
        chat_input.fill('PTM verification: Seam margins and stitch density confirmed.')
        # Wait for input event to change mode to send
        expect(action_btn).to_have_attribute('data-mode', 'send')

        # --- SCREENSHOT 2: Typing state (Send button visible, Mic hidden) ---
        shot_typing = ARTIFACTS_DIR / "approval-workspace-typing-1440.png"
        self.page.screenshot(path=str(shot_typing))
        self.assertTrue(shot_typing.exists() and shot_typing.stat().st_size > 1000)

        # --- SCREENSHOT 3: Full viewport capture of the Design Comparison Viewer ---
        shot_full = ARTIFACTS_DIR / "approval-workspace-full-1440.png"
        self.page.screenshot(path=str(shot_full))
        self.assertTrue(shot_full.exists() and shot_full.stat().st_size > 1000)

        # Test erasing text reverts Send back into Mic
        chat_input.fill('')
        expect(action_btn).to_have_attribute('data-mode', 'mic')

        # --- BUG #006 VERIFICATION: PERSISTENT PATTERN CHAT ACROSS DESIGNER UPLOADS ---
        # 1. Type an unsent draft message into chat input
        chat_input.fill('Persistent draft across uploads: checking stitch clearance.')
        expect(action_btn).to_have_attribute('data-mode', 'send')

        # 2. Mark the messages DOM element to verify DOM continuity
        chat_messages.evaluate('(el) => { el.dataset.domContinuity = "persisted-node"; }')

        # 3. Switch to Apex_Design_v2.png by clicking its thumbnail in designer carousel
        self.page.locator('[data-comparison-carousel="upload"] button[title="Apex_Design_v2.png"]').click()

        # Region A updates to show Apex_Design_v2.png
        expect(self.page.locator('.workspace-design-name:visible')).to_have_text('Apex_Design_v2.png')

        # Region B and C (Pattern Chat) are NOT destroyed or recreated!
        # - The draft text is preserved across upload switching
        self.assertEqual(chat_input.input_value(), 'Persistent draft across uploads: checking stitch clearance.')
        expect(action_btn).to_have_attribute('data-mode', 'send')
        # - The DOM node was not recreated
        self.assertEqual(chat_messages.evaluate('(el) => el.dataset.domContinuity'), 'persisted-node')
        # - Chat messages remain loaded
        expect(chat_messages).to_contain_text('CAD geometry check complete')

        # 4. Switch back to Apex_Design_v1.png
        target_btn = self.page.locator('[data-comparison-carousel="upload"] button[title="Apex_Design_v1.png"]')
        expect(target_btn).to_be_visible()
        target_btn.click()

        # Region A updates back to Apex_Design_v1.png
        expect(self.page.locator('.workspace-design-name:visible')).to_have_text('Apex_Design_v1.png')
        self.assertEqual(chat_input.input_value(), 'Persistent draft across uploads: checking stitch clearance.')
        self.assertEqual(chat_messages.evaluate('(el) => el.dataset.domContinuity'), 'persisted-node')

        # Clear draft before sending final verification message
        chat_input.fill('')
        expect(action_btn).to_have_attribute('data-mode', 'mic')

        # --- SENDING A CHAT MESSAGE ---
        chat_input.fill('PTM verification: Seam margins and stitch density confirmed.')
        expect(action_btn).to_have_attribute('data-mode', 'send')
        action_btn.click()

        # Message appears in Region B
        expect(chat_messages).to_contain_text('PTM verification: Seam margins and stitch density confirmed.')
        # Input clears and reverts to Mic button
        expect(action_btn).to_have_attribute('data-mode', 'mic')

        # --- SUBMITTING PTM APPROVAL DECISION ---
        self.page.locator('#ptmReviewForm:visible label:has-text("Minor")').click()
        self.page.locator('#ptmReviewForm:visible button[name="decision"][value="approved"]').click()

        # Wait for review submission to settle
        expect(self.page.locator('.cad-ptm-card[data-review-card="ptm"]:visible')).to_contain_text('Approved')
        expect(self.page.locator('.workspace-approval-heading:visible .review-status')).to_contain_text('Approved')

        # Chat history is preserved after approval submission!
        expect(chat_messages).to_contain_text('PTM verification: Seam margins and stitch density confirmed.')
        expect(chat_messages).to_contain_text('CAD geometry check complete')

        # Check database records
        self.upload_image.refresh_from_db()
        self.assertEqual(self.upload_image.approval_status, 'approved')
        approval = PatternDesignApproval.objects.get(design_image=self.upload_image, cycle=1)
        self.assertEqual(approval.cad_status, 'approved')
        self.assertEqual(approval.ptm_status, 'approved')
        self.assertEqual(approval.status, 'approved')
