"""Real headless Chromium browser tests for BUG #012 Pattern Master Drive persistence."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlparse

os.environ['DJANGO_ALLOW_ASYNC_UNSAFE'] = 'true'

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.cache import cache
from django.test import Client, override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from management import tests_browser_swatch_photos as support
from management.models import (
    Brand,
    MasterSetting,
    Model,
    SubModel,
    UserProfile,
    WorkflowRoles,
    YearRange,
)

User = get_user_model()
SCREENSHOT_DIR = Path(__file__).resolve().parents[1] / 'docs' / 'bug-012-screenshots'


class Bug012DriveBrowserTests(StaticLiveServerTestCase):
    server_thread_class = support.SwatchLiveServerThread

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
            cls.playwright.stop()
        finally:
            super().tearDownClass()

    def setUp(self):
        super().setUp()
        cache.clear()
        self.media = TemporaryDirectory(prefix='bug012-browser-media-')
        self.addCleanup(self.media.cleanup)
        override = override_settings(
            MEDIA_ROOT=self.media.name,
            USE_S3_STORAGE=False,
            USE_SUPABASE_STORAGE=False,
            STORAGES={
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
            },
        )
        override.enable()
        self.addCleanup(override.disable)

        push_patch = patch('management.services.push_notifications.send_push_to_user')
        push_patch.start()
        self.addCleanup(push_patch.stop)

        self.admin = User.objects.create_superuser('b012_admin', 'b012a@example.com', 'StrongPass!123')
        ap, _ = UserProfile.objects.get_or_create(user=self.admin)
        ap.role = WorkflowRoles.ADMIN
        ap.save()

        self.second_admin = User.objects.create_superuser('b012_admin2', 'b012b@example.com', 'StrongPass!123')
        ap2, _ = UserProfile.objects.get_or_create(user=self.second_admin)
        ap2.role = WorkflowRoles.ADMIN
        ap2.save()

        self.brand = Brand.objects.create(name='TOYOTA')
        self.model = Model.objects.create(brand=self.brand, name='FORTUNER')
        self.sub_model = SubModel.objects.create(model=self.model, name='SR5')
        self.gcc, _ = MasterSetting.objects.get_or_create(category='Country', name='GCC')
        self.ksa, _ = MasterSetting.objects.get_or_create(category='Country', name='KSA')

        self.vehicles = []
        for idx in range(1, 24):
            drive_val = 'RHD' if idx == 22 else ('LHD' if idx % 2 == 1 else '')
            yr = YearRange.objects.create(
                sub_model=self.sub_model,
                serial_number=f'S{idx:04d}',
                year_start=2020,
                year_end=2025,
                br=f'BR{idx}',
                number_of_seats=5,
                number_of_doors=4,
                x_code=f'XB{idx:04d}',
                fitting_confirmation='Confirmed',
                vehicle_country=self.gcc,
                measurement_country=self.ksa,
                drive=drive_val,
            )
            self.vehicles.append(yr)

        self.row_p1_lhd = self.vehicles[-1]   # S0023 -> page 1, LHD
        self.row_p1_rhd = self.vehicles[-2]   # S0022 -> page 1, RHD
        self.row_p1_blank = self.vehicles[-4] # S0020 -> page 1, ''
        self.row_p2_lhd = self.vehicles[0]    # S0001 -> page 2, LHD

    def tearDown(self):
        cache.clear()
        super().tearDown()

    def _new_context(self, user, viewport):
        ctx = self.browser.new_context(viewport=viewport)
        self.addCleanup(ctx.close)
        c = Client()
        c.force_login(user)
        parsed = urlparse(self.live_server_url)
        ctx.add_cookies([{
            'name': 'sessionid',
            'value': c.session.session_key,
            'domain': parsed.hostname,
            'path': '/',
        }])
        page = ctx.new_page()
        page.on('dialog', lambda d: d.accept())
        return ctx, page

    def test_desktop_end_to_end_persistence_concurrency_and_error_recovery(self):
        _, page = self._new_context(self.admin, {'width': 1440, 'height': 900})

        # 1. Initial DB values rendered accurately on Page 1 & Page 2
        page.goto(f'{self.live_server_url}{reverse("car_details")}')
        btn_lhd = page.locator(f'td[data-drive-id="{self.row_p1_lhd.id}"] .drive-dropdown-btn')
        btn_rhd = page.locator(f'td[data-drive-id="{self.row_p1_rhd.id}"] .drive-dropdown-btn')
        btn_blank = page.locator(f'td[data-drive-id="{self.row_p1_blank.id}"] .drive-dropdown-btn')
        expect(btn_lhd.locator('.drive-badge-text')).to_have_text('LHD')
        expect(btn_rhd.locator('.drive-badge-text')).to_have_text('RHD')
        expect(btn_blank.locator('.drive-badge-text')).to_have_text('-')
        page.screenshot(path=str(SCREENSHOT_DIR / '01_desktop_table_persisted.png'))

        # Page 2 check
        page.goto(f'{self.live_server_url}{reverse("car_details")}?page=2&subwindow=patterns')
        btn_p2 = page.locator(f'td[data-drive-id="{self.row_p2_lhd.id}"] .drive-dropdown-btn')
        expect(btn_p2.locator('.drive-badge-text')).to_have_text('LHD')

        # 2. Quick dropdown change on Page 2 (LHD -> RHD) + reload persistence
        with page.expect_response(lambda r: f'/api/year-range/{self.row_p2_lhd.id}/update-drive/' in r.url and r.status == 200):
            btn_p2.click()
            page.locator('#driveMenu .fitting-option-item[data-value="RHD"]').click()
        expect(btn_p2.locator('.drive-badge-text')).to_have_text('RHD')
        page.reload()
        expect(page.locator(f'td[data-drive-id="{self.row_p2_lhd.id}"] .drive-dropdown-btn .drive-badge-text')).to_have_text('RHD')
        self.row_p2_lhd.refresh_from_db()
        self.assertEqual(self.row_p2_lhd.drive, 'RHD')

        # Back to Page 1 for rapid clicks, error recovery, inline edit, and cross-session checks
        page.goto(f'{self.live_server_url}{reverse("car_details")}')

        # 3. Quick dropdown both directions + clear
        with page.expect_response(lambda r: f'/api/year-range/{self.row_p1_lhd.id}/update-drive/' in r.url and r.status == 200):
            btn_lhd.click()
            page.locator('#driveMenu .fitting-option-item[data-value="RHD"]').click()
        expect(btn_lhd.locator('.drive-badge-text')).to_have_text('RHD')
        page.screenshot(path=str(SCREENSHOT_DIR / '02_desktop_dropdown_updated.png'))

        # Explicit clear
        with page.expect_response(lambda r: f'/api/year-range/{self.row_p1_lhd.id}/update-drive/' in r.url and r.status == 200):
            btn_lhd.click()
            page.locator('#driveMenu .fitting-option-clear').click()
        expect(btn_lhd.locator('.drive-badge-text')).to_have_text('-')
        self.row_p1_lhd.refresh_from_db()
        self.assertEqual(self.row_p1_lhd.drive, '')

        # 4. Rapid consecutive clicks: '-' -> 'LHD' -> 'RHD' -> 'LHD' -> 'RHD'
        for target_val in ('LHD', 'RHD', 'LHD', 'RHD'):
            btn_lhd.click()
            page.locator(f'#driveMenu .fitting-option-item[data-value="{target_val}"]').click()
        expect(btn_lhd.locator('.drive-badge-text')).to_have_text('RHD')
        page.wait_for_timeout(400)
        page.reload()
        expect(page.locator(f'td[data-drive-id="{self.row_p1_lhd.id}"] .drive-dropdown-btn .drive-badge-text')).to_have_text('RHD')
        self.row_p1_lhd.refresh_from_db()
        self.assertEqual(self.row_p1_lhd.drive, 'RHD')

        # 5. Failed save UI recovery (intercept returning HTTP 500)
        def fail_route(route):
            route.fulfill(status=500, content_type='application/json', body=json.dumps({'success': False, 'error': 'Simulated DB failure'}))

        page.route(f'**/api/year-range/{self.row_p1_lhd.id}/update-drive/', fail_route)
        btn_lhd = page.locator(f'td[data-drive-id="{self.row_p1_lhd.id}"] .drive-dropdown-btn')
        btn_lhd.click()
        page.locator('#driveMenu .fitting-option-item[data-value="LHD"]').click()
        # Must revert back to RHD
        expect(btn_lhd.locator('.drive-badge-text')).to_have_text('RHD')
        page.unroute(f'**/api/year-range/{self.row_p1_lhd.id}/update-drive/')
        self.row_p1_lhd.refresh_from_db()
        self.assertEqual(self.row_p1_lhd.drive, 'RHD')

        # 6. Desktop inline edit: unrelated edit preserves RHD, then explicit inline edit changes RHD -> LHD
        row_view = page.locator(f'#row-view-{self.row_p1_lhd.id}')
        row_view.locator('.pattern-row-select').check()
        page.locator('#patternActionsToggleBtn').click()
        page.locator('#actionBtnEdit').click()
        edit_row = page.locator(f'#row-edit-{self.row_p1_lhd.id}')
        expect(edit_row).to_be_visible()
        expect(edit_row.locator('select[name="drive"]')).to_have_value('RHD')
        page.screenshot(path=str(SCREENSHOT_DIR / '03_desktop_inline_edit_preselected.png'))

        edit_row.locator('input[name="number_of_seats"]').fill('7')
        with page.expect_response(lambda r: f'/edit-car/{self.row_p1_lhd.id}/' in r.url and r.status == 200):
            edit_row.locator('.save-btn').click()
        expect(row_view.locator('.col-seats')).to_have_text('7')
        expect(row_view.locator('.drive-badge-text')).to_have_text('RHD')

        # Now change Drive via inline edit RHD -> LHD
        row_view.locator('.pattern-row-select').check()
        page.locator('#patternActionsToggleBtn').click()
        page.locator('#actionBtnEdit').click()
        edit_row.locator('select[name="drive"]').select_option('LHD')
        with page.expect_response(lambda r: f'/edit-car/{self.row_p1_lhd.id}/' in r.url and r.status == 200):
            edit_row.locator('.save-btn').click()
        expect(row_view.locator('.drive-badge-text')).to_have_text('LHD')
        page.reload()
        expect(page.locator(f'#row-view-{self.row_p1_lhd.id} .drive-badge-text')).to_have_text('LHD')

        # 7. Dedicated edit page + Two-session concurrency in separate browser contexts
        _, page_b = self._new_context(self.second_admin, {'width': 1440, 'height': 900})
        page.goto(f'{self.live_server_url}{reverse("edit_car_detail", args=[self.row_p1_lhd.id])}')
        expect(page.locator('select[name="drive"]')).to_have_value('LHD')

        # Context B changes Drive from LHD to RHD via Pattern Master dropdown
        page_b.goto(f'{self.live_server_url}{reverse("car_details")}')
        btn_b = page_b.locator(f'td[data-drive-id="{self.row_p1_lhd.id}"] .drive-dropdown-btn')
        with page_b.expect_response(lambda r: f'/api/year-range/{self.row_p1_lhd.id}/update-drive/' in r.url and r.status == 200):
            btn_b.click()
            page_b.locator('#driveMenu .fitting-option-item[data-value="RHD"]').click()

        # Context A changes unrelated field (x_code) and saves stale form -> Drive stays RHD!
        page.locator('input[name="x_code"]').fill('X_STALE_OK')
        page.locator('button[type="submit"]:has-text("Save Changes")').click()
        expect(page).to_have_url(f'{self.live_server_url}{reverse("car_details")}')
        expect(page.locator(f'#row-view-{self.row_p1_lhd.id} .drive-badge-text')).to_have_text('RHD')
        self.row_p1_lhd.refresh_from_db()
        self.assertEqual(self.row_p1_lhd.drive, 'RHD')
        self.assertEqual(self.row_p1_lhd.x_code, 'X_STALE_OK')

        # Now test intentional stale conflict on dedicated edit page -> 409 conflict banner!
        page.goto(f'{self.live_server_url}{reverse("edit_car_detail", args=[self.row_p1_lhd.id])}')
        # Context B flips RHD -> LHD while Context A has edit page open
        with page_b.expect_response(lambda r: f'/api/year-range/{self.row_p1_lhd.id}/update-drive/' in r.url and r.status == 200):
            btn_b.click()
            page_b.locator('#driveMenu .fitting-option-item[data-value="LHD"]').click()
        # Context A intentionally tries to clear Drive on stale form
        page.locator('select[name="drive"]').select_option('')
        page.locator('button[type="submit"]:has-text("Save Changes")').click()
        expect(page.locator('.alert.alert-danger')).to_be_visible()
        expect(page.locator('.alert.alert-danger')).to_contain_text('LHD')
        page.screenshot(path=str(SCREENSHOT_DIR / '04_desktop_concurrency_conflict_409.png'))
        self.row_p1_lhd.refresh_from_db()
        self.assertEqual(self.row_p1_lhd.drive, 'LHD')

        # 8. Sort & Search by Drive in desktop browser
        page.goto(f'{self.live_server_url}{reverse("car_details")}')
        page.locator('th.col-drive button[data-sort-key="drive"]').click()
        first_drive = page.locator('tbody tr[id^="row-view-"] .drive-badge-text').first.inner_text().strip()
        self.assertIn(first_drive, ('LHD', 'RHD'))

        page.locator('#vehicle-search-input').fill('RHD')
        page.locator('#vehicle-search-options [data-search-by="drive"]').click()
        expect(page.locator(f'#row-view-{self.row_p1_rhd.id}')).to_be_visible()
        expect(page.locator(f'#row-view-{self.row_p1_lhd.id}')).to_have_count(0)

    def test_responsive_mobile_card_sheet_and_filter_persistence(self):
        _, page = self._new_context(self.admin, {'width': 390, 'height': 844})
        page.goto(f'{self.live_server_url}{reverse("car_details")}')

        mobile_val = page.locator(f'#row-view-{self.row_p1_lhd.id} [data-mobile-drive-value]')
        expect(mobile_val).to_have_text('LHD')
        page.screenshot(path=str(SCREENSHOT_DIR / '05_mobile_cards_persisted.png'))

        # Open mobile edit sheet -> check #msDrive preselected -> edit seats only -> Drive preserved
        page.locator(f'#cardActionsBtn-{self.row_p1_lhd.id}').click()
        page.locator(f'#cardActionsMenu-{self.row_p1_lhd.id} .action-edit').click()
        expect(page.locator('#mobilePatternSheet')).to_have_class('mobile-sheet-container is-open')
        expect(page.locator('#msDrive')).to_have_value('LHD')
        page.screenshot(path=str(SCREENSHOT_DIR / '06_mobile_edit_sheet_drive.png'))

        page.locator('#msSeats').fill('8')
        with page.expect_response(lambda r: f'/edit-car/{self.row_p1_lhd.id}/' in r.url and r.status == 200):
            page.locator('#msSubmitBtn').click()
        expect(mobile_val).to_have_text('LHD')
        self.row_p1_lhd.refresh_from_db()
        self.assertEqual(self.row_p1_lhd.drive, 'LHD')
        self.assertEqual(self.row_p1_lhd.number_of_seats, 8)

        # Open mobile edit sheet again -> change Drive LHD -> RHD -> save -> reload
        page.locator(f'#cardActionsBtn-{self.row_p1_lhd.id}').click()
        page.locator(f'#cardActionsMenu-{self.row_p1_lhd.id} .action-edit').click()
        page.locator('#msDrive').select_option('RHD')
        with page.expect_response(lambda r: f'/edit-car/{self.row_p1_lhd.id}/' in r.url and r.status == 200):
            page.locator('#msSubmitBtn').click()
        expect(mobile_val).to_have_text('RHD')
        page.reload()
        expect(page.locator(f'#row-view-{self.row_p1_lhd.id} [data-mobile-drive-value]')).to_have_text('RHD')
        self.row_p1_lhd.refresh_from_db()
        self.assertEqual(self.row_p1_lhd.drive, 'RHD')

        # Mobile filters sheet Drive filter
        page.locator('#mobileFiltersBtn').click()
        page.locator('#mfDrive').select_option('RHD')
        page.locator('#mfApplyBtn').click()
        expect(page.locator(f'#row-view-{self.row_p1_lhd.id}')).to_be_visible()
        expect(page.locator(f'#row-view-{self.row_p1_blank.id}')).to_be_hidden()
