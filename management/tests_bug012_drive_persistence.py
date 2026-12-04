"""Comprehensive backend, concurrency, API, CSV, restart, and command tests for BUG #012."""
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from management.models import (
    ActivityLog,
    Brand,
    Complaint,
    MasterSetting,
    Model,
    PatternAlteration,
    PatternDesignFolder,
    PatternDesignImage,
    PatternEditLog,
    SubModel,
    UserProfile,
    VehicleDriveLink,
    WorkflowRoles,
    YearRange,
)

User = get_user_model()


class DrivePersistenceAndConcurrencyTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser('drive-admin', 'admin@example.com', 'StrongPass!123')
        profile, _ = UserProfile.objects.get_or_create(user=self.admin)
        profile.role = WorkflowRoles.ADMIN
        profile.save()

        self.second_admin = User.objects.create_superuser('drive-admin-2', 'admin2@example.com', 'StrongPass!123')
        p2, _ = UserProfile.objects.get_or_create(user=self.second_admin)
        p2.role = WorkflowRoles.ADMIN
        p2.save()

        self.viewer = User.objects.create_user('drive-viewer', 'viewer@example.com', 'StrongPass!123')
        vp, _ = UserProfile.objects.get_or_create(user=self.viewer)
        vp.role = WorkflowRoles.FACTORY_VIEWER
        vp.save()

        self.country_exec = User.objects.create_user('drive-country', 'ce@example.com', 'StrongPass!123')
        cp, _ = UserProfile.objects.get_or_create(user=self.country_exec)
        cp.role = WorkflowRoles.COUNTRY_EXECUTIVE
        cp.save()

        self.designer = User.objects.create_user('drive-designer', 'des@example.com', 'StrongPass!123')
        dp, _ = UserProfile.objects.get_or_create(user=self.designer)
        dp.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        dp.save()

        self.brand = Brand.objects.create(name='TOYOTA')
        self.model = Model.objects.create(brand=self.brand, name='LAND CRUISER')
        self.sub_model = SubModel.objects.create(model=self.model, name='VX')

        self.gcc, _ = MasterSetting.objects.get_or_create(category='Country', name='GCC')
        self.ksa, _ = MasterSetting.objects.get_or_create(category='Country', name='KSA')

        self.vehicles = []
        for idx in range(1, 26):
            drive_val = 'RHD' if idx % 5 == 0 else ('LHD' if idx % 2 == 1 else '')
            yr = YearRange.objects.create(
                sub_model=self.sub_model,
                serial_number=f'S{idx:04d}',
                year_start=2020,
                year_end=2025,
                br=f'BR{idx}',
                number_of_seats=5,
                number_of_doors=4,
                x_code=f'X{idx:04d}',
                fitting_confirmation='Confirmed',
                vehicle_country=self.gcc,
                measurement_country=self.ksa,
                drive=drive_val,
            )
            self.vehicles.append(yr)

        self.primary = self.vehicles[-1]  # S0025 -> page 1 (ordered -serial_number), RHD
        self.page2_item = self.vehicles[0]  # S0001 -> page 2 (20 per page), LHD
        self.client.force_login(self.admin)

    def tearDown(self):
        cache.clear()

    def test_car_details_renders_drive_across_pagination_and_edit_rows(self):
        # Page 1: S0025 (RHD), S0024 (''), S0023 (LHD)
        res_p1 = self.client.get(reverse('car_details'))
        self.assertEqual(res_p1.status_code, 200)
        html_p1 = res_p1.content.decode('utf-8')
        self.assertIn(f'data-drive-id="{self.primary.id}"', html_p1)
        self.assertIn('data-current="RHD"', html_p1)
        self.assertIn('drive-dropdown-btn drive-badge is-rhd', html_p1)
        self.assertIn('<option value="RHD" selected>RHD</option>', html_p1)
        self.assertIn('subwindow=patterns', html_p1)

        # Page 2: S0001 (LHD)
        res_p2 = self.client.get(reverse('car_details'), {'page': 2, 'subwindow': 'patterns'})
        self.assertEqual(res_p2.status_code, 200)
        html_p2 = res_p2.content.decode('utf-8')
        self.assertIn(f'data-drive-id="{self.page2_item.id}"', html_p2)
        self.assertIn('data-current="LHD"', html_p2)
        self.assertIn('drive-dropdown-btn drive-badge is-lhd', html_p2)

    def test_csrf_and_permissions_enforced_on_drive_api(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)
        url = reverse('update_drive_api', args=[self.page2_item.id])

        # Missing CSRF -> 403
        res_no_csrf = csrf_client.post(url, data=json.dumps({'drive': 'RHD'}), content_type='application/json')
        self.assertEqual(res_no_csrf.status_code, 403)
        self.page2_item.refresh_from_db()
        self.assertEqual(self.page2_item.drive, 'LHD')

        # Valid CSRF -> 200
        page = csrf_client.get(reverse('car_details'))
        csrf_token = page.context['csrf_token']
        res_ok = csrf_client.post(
            url,
            data=json.dumps({'drive': 'RHD'}),
            content_type='application/json',
            HTTP_X_CSRFTOKEN=str(csrf_token),
        )
        self.assertEqual(res_ok.status_code, 200)
        self.page2_item.refresh_from_db()
        self.assertEqual(self.page2_item.drive, 'RHD')

        # Unauthorized roles -> 403
        for user in (self.viewer, self.country_exec, self.designer):
            c = Client()
            c.force_login(user)
            denied = c.post(url, data=json.dumps({'drive': 'LHD'}), content_type='application/json')
            self.assertEqual(denied.status_code, 403)
        self.page2_item.refresh_from_db()
        self.assertEqual(self.page2_item.drive, 'RHD')

    def test_update_drive_api_validates_omitted_and_invalid_and_persists_across_logout_and_accounts(self):
        url = reverse('update_drive_api', args=[self.page2_item.id])

        # Omitted drive key must NOT clear existing value
        res_omitted = self.client.post(url, data=json.dumps({}), content_type='application/json')
        self.assertEqual(res_omitted.status_code, 400)
        self.page2_item.refresh_from_db()
        self.assertEqual(self.page2_item.drive, 'LHD')

        # Malformed JSON -> 400
        res_bad_json = self.client.post(url, data='{bad', content_type='application/json')
        self.assertEqual(res_bad_json.status_code, 400)

        # Invalid value -> 400
        res_invalid = self.client.post(url, data=json.dumps({'drive': 'CENTER'}), content_type='application/json')
        self.assertEqual(res_invalid.status_code, 400)

        # Update LHD -> RHD (lowercase normalized)
        res_rhd = self.client.post(url, data=json.dumps({'drive': 'rhd'}), content_type='application/json')
        self.assertEqual(res_rhd.status_code, 200)
        self.assertEqual(res_rhd.json()['drive'], 'RHD')

        # Logout / login persistence + visibility from second admin & viewer
        self.client.logout()
        self.assertTrue(self.client.login(username='drive-admin', password='StrongPass!123'))
        page_relogin = self.client.get(reverse('car_details'), {'page': 2})
        self.assertContains(page_relogin, f'data-drive-id="{self.page2_item.id}"')
        self.assertContains(page_relogin, 'data-current="RHD"')

        other = Client()
        other.force_login(self.second_admin)
        other_page = other.get(reverse('car_details'), {'page': 2})
        self.assertContains(other_page, 'data-current="RHD"')

        viewer_client = Client()
        viewer_client.force_login(self.viewer)
        viewer_page = viewer_client.get(reverse('car_details'), {'page': 2})
        self.assertContains(viewer_page, 'drive-badge is-rhd')

        # Explicit clear
        res_clear = self.client.post(url, data=json.dumps({'drive': ''}), content_type='application/json')
        self.assertEqual(res_clear.status_code, 200)
        self.page2_item.refresh_from_db()
        self.assertEqual(self.page2_item.drive, '')

    def test_unrelated_edit_omitted_drive_preserves_drive_and_ajax_returns_drive(self):
        target = self.primary  # RHD
        url = reverse('edit_car_detail', args=[target.id])

        # Omit 'drive' completely in POST
        res = self.client.post(
            url,
            {
                'serial_number': target.serial_number,
                'brand_name': 'TOYOTA',
                'model_name': 'LAND CRUISER',
                'sub_model_name': 'VX',
                'year_start': 2020,
                'year_end': 2025,
                'br': 'BR25',
                'number_of_seats': 7,
                'number_of_doors': 4,
                'x_code': target.x_code,
                'fitting_confirmation': 'Confirmed',
                'vehicle_country': self.gcc.id,
                'measurement_country': self.ksa.id,
                'is_ajax': '1',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body['success'])
        self.assertEqual(body['car']['drive'], 'RHD')
        self.assertEqual(body['car']['seats'], 7)
        target.refresh_from_db()
        self.assertEqual(target.drive, 'RHD')
        self.assertEqual(target.number_of_seats, 7)

    def test_two_session_stale_form_concurrency_and_conflict_handling(self):
        target = self.page2_item  # Initially LHD
        edit_url = reverse('edit_car_detail', args=[target.id])
        drive_url = reverse('update_drive_api', args=[target.id])

        client_a = Client()
        client_b = Client()
        client_a.force_login(self.admin)
        client_b.force_login(self.second_admin)

        # 1. Employee A opens edit form (captures initial_drive='LHD')
        get_a = client_a.get(edit_url)
        self.assertEqual(get_a.status_code, 200)
        self.assertContains(get_a, 'name="initial_drive" value="LHD"')

        # 2. Employee B changes Drive from LHD to RHD
        res_b = client_b.post(drive_url, data=json.dumps({'drive': 'RHD'}), content_type='application/json')
        self.assertEqual(res_b.status_code, 200)
        target.refresh_from_db()
        self.assertEqual(target.drive, 'RHD')

        # 3. Employee A changes an unrelated field (seats -> 8) and saves with stale form (drive='LHD', initial_drive='LHD')
        res_a_unrelated = client_a.post(
            edit_url,
            {
                'serial_number': target.serial_number,
                'brand_name': 'TOYOTA',
                'model_name': 'LAND CRUISER',
                'sub_model_name': 'VX',
                'year_start': 2020,
                'year_end': 2025,
                'br': target.br,
                'number_of_seats': 8,
                'number_of_doors': 4,
                'x_code': 'X_CONC_1',
                'fitting_confirmation': 'Confirmed',
                'vehicle_country': self.gcc.id,
                'measurement_country': self.ksa.id,
                'drive': 'LHD',
                'initial_drive': 'LHD',
                'is_ajax': '1',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_a_unrelated.status_code, 200)
        self.assertEqual(res_a_unrelated.json()['car']['drive'], 'RHD')

        # 4. Drive MUST remain RHD while seats & x_code updated!
        target.refresh_from_db()
        self.assertEqual(target.drive, 'RHD')
        self.assertEqual(target.number_of_seats, 8)
        self.assertEqual(target.x_code, 'X_CONC_1')

        # 5. Stale intentional Drive change: Employee A tries to clear Drive using initial_drive='LHD' -> 409 Conflict!
        res_a_conflict_ajax = client_a.post(
            edit_url,
            {
                'serial_number': target.serial_number,
                'brand_name': 'TOYOTA',
                'model_name': 'LAND CRUISER',
                'sub_model_name': 'VX',
                'year_start': 2020,
                'year_end': 2025,
                'br': target.br,
                'number_of_seats': 9,
                'number_of_doors': 4,
                'x_code': 'X_CONC_1',
                'fitting_confirmation': 'Confirmed',
                'vehicle_country': self.gcc.id,
                'measurement_country': self.ksa.id,
                'drive': '',
                'initial_drive': 'LHD',
                'is_ajax': '1',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_a_conflict_ajax.status_code, 409)
        self.assertTrue(res_a_conflict_ajax.json()['conflict'])
        self.assertEqual(res_a_conflict_ajax.json()['current_drive'], 'RHD')
        target.refresh_from_db()
        self.assertEqual(target.drive, 'RHD')
        self.assertEqual(target.number_of_seats, 8)  # Unsaved due to atomic rollback on 409

        # Dedicated HTML edit page conflict also returns 409 with conflict notice
        res_a_conflict_html = client_a.post(
            edit_url,
            {
                'serial_number': target.serial_number,
                'brand_name': 'TOYOTA',
                'model_name': 'LAND CRUISER',
                'sub_model_name': 'VX',
                'year_start': 2020,
                'year_end': 2025,
                'br': target.br,
                'number_of_seats': 9,
                'number_of_doors': 4,
                'x_code': 'X_CONC_1',
                'fitting_confirmation': 'Confirmed',
                'vehicle_country': self.gcc.id,
                'measurement_country': self.ksa.id,
                'drive': '',
                'initial_drive': 'LHD',
            },
        )
        self.assertEqual(res_a_conflict_html.status_code, 409)
        self.assertContains(res_a_conflict_html, 'RHD', status_code=409)
        target.refresh_from_db()
        self.assertEqual(target.drive, 'RHD')

        # Quick dropdown stale conflict with expected_drive
        res_api_conflict = client_a.post(
            drive_url,
            data=json.dumps({'drive': '', 'expected_drive': 'LHD'}),
            content_type='application/json',
        )
        self.assertEqual(res_api_conflict.status_code, 409)
        self.assertEqual(res_api_conflict.json()['current_drive'], 'RHD')
        target.refresh_from_db()
        self.assertEqual(target.drive, 'RHD')

    def test_edit_car_detail_records_drive_audit_and_preserves_alteration_workflow(self):
        target = self.page2_item  # LHD
        res = self.client.post(
            reverse('edit_car_detail', args=[target.id]),
            {
                'serial_number': target.serial_number,
                'brand_name': 'TOYOTA',
                'model_name': 'LAND CRUISER',
                'sub_model_name': 'VX',
                'year_start': 2020,
                'year_end': 2025,
                'br': target.br,
                'number_of_seats': 5,
                'number_of_doors': 4,
                'x_code': target.x_code,
                'fitting_confirmation': 'Confirmed',
                'vehicle_country': self.gcc.id,
                'measurement_country': self.ksa.id,
                'drive': 'RHD',
                'initial_drive': 'LHD',
                'is_ajax': '1',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 200)
        log = PatternEditLog.objects.filter(year_range=target, action='updated').first()
        self.assertIsNotNone(log)
        self.assertEqual(log.details.get('drive'), {'old': 'LHD', 'new': 'RHD'})

        alt = next(
            (a for a in PatternAlteration.objects.filter(action_type='update') if target.id in (a.pattern_ids or [])),
            None,
        )
        self.assertIsNotNone(alt)
        self.assertEqual(alt.payload.get('drive'), {'old': 'LHD', 'new': 'RHD'})
        self.assertEqual(alt.status, 'approved')

    def test_search_and_pattern_vehicle_list_api_and_rest_api_consistency(self):
        # Search by drive
        res_search = self.client.get(reverse('car_details'), {'search': 'RHD', 'search_by': 'drive'})
        self.assertEqual(res_search.status_code, 200)
        self.assertContains(res_search, self.primary.serial_number)
        self.assertNotContains(res_search, 'S0023')

        # pattern_vehicle_list_api exposes drive
        res_plist = self.client.get(reverse('pattern_vehicle_list_api'))
        self.assertEqual(res_plist.status_code, 200)
        by_id = {row['id']: row for row in res_plist.json()['results']}
        self.assertEqual(by_id[self.primary.id]['drive'], 'RHD')

        # REST API create/read/patch/put/conflict
        detail_url = reverse('api_vehicle_detail', args=[self.page2_item.id])
        res_get = self.client.get(detail_url)
        self.assertEqual(res_get.status_code, 200)
        self.assertEqual(res_get.json()['drive'], 'LHD')

        # PATCH changing drive lowercase -> normalized
        res_patch = self.client.patch(
            detail_url,
            data=json.dumps({'drive': 'rhd'}),
            content_type='application/json',
        )
        self.assertEqual(res_patch.status_code, 200)
        self.assertEqual(res_patch.json()['drive'], 'RHD')

        # PUT omitting drive must NOT clear existing RHD
        res_put = self.client.put(
            detail_url,
            data=json.dumps({
                'sub_model': self.sub_model.id,
                'year_start': 2020,
                'year_end': 2025,
                'number_of_seats': 6,
                'number_of_doors': 4,
            }),
            content_type='application/json',
        )
        self.assertEqual(res_put.status_code, 200)
        self.page2_item.refresh_from_db()
        self.assertEqual(self.page2_item.drive, 'RHD')
        self.assertEqual(self.page2_item.number_of_seats, 6)

        # Invalid REST drive -> 400
        res_bad = self.client.patch(
            detail_url,
            data=json.dumps({'drive': 'INVALID'}),
            content_type='application/json',
        )
        self.assertEqual(res_bad.status_code, 400)

        # REST stale conflict -> 409
        res_rest_conflict = self.client.patch(
            detail_url,
            data=json.dumps({'drive': 'LHD', 'expected_drive': ''}),
            content_type='application/json',
        )
        self.assertEqual(res_rest_conflict.status_code, 409)
        self.page2_item.refresh_from_db()
        self.assertEqual(self.page2_item.drive, 'RHD')

    def test_web_csv_import_handles_drive_and_never_erases_existing_records(self):
        csv_content = (
            'Brand,Model,Variant,Year Start,Year End,Seats,Doors,X-Code,Drive\n'
            'HONDA,CIVIC,RS,2022,2025,5,4,X_CSV_1,rhd\n'
            'HONDA,ACCORD,EX,2022,2025,5,4,X_CSV_2,LHD\n'
            'HONDA,PILOT,SE,2022,2025,7,4,X_CSV_3,CENTER\n'
            'TOYOTA,LAND CRUISER,VX,2020,2025,5,4,X0025,\n'
        ).encode('utf-8')
        uploaded = SimpleUploadedFile('vehicles.csv', csv_content, content_type='text/csv')
        res = self.client.post(reverse('upload_car_csv'), {'csv_file': uploaded})
        self.assertEqual(res.status_code, 302)

        civic = YearRange.objects.get(x_code='X_CSV_1')
        accord = YearRange.objects.get(x_code='X_CSV_2')
        self.assertEqual(civic.drive, 'RHD')
        self.assertEqual(accord.drive, 'LHD')
        self.assertFalse(YearRange.objects.filter(x_code='X_CSV_3').exists())
        # Duplicate existing row (S0025) must retain its existing RHD value
        self.primary.refresh_from_db()
        self.assertEqual(self.primary.drive, 'RHD')

        # Upload CSV without Drive column -> creates with default '', does not affect others
        csv_no_drive = (
            'Brand,Model,Variant,Year Start,Year End,Seats,Doors,X-Code\n'
            'MAZDA,CX-5,GT,2023,2026,5,4,X_CSV_4\n'
        ).encode('utf-8')
        res2 = self.client.post(
            reverse('upload_car_csv'),
            {'csv_file': SimpleUploadedFile('vehicles2.csv', csv_no_drive, content_type='text/csv')},
        )
        self.assertEqual(res2.status_code, 302)
        cx5 = YearRange.objects.get(x_code='X_CSV_4')
        self.assertEqual(cx5.drive, '')


class OneTimeLhdInitializationCommandTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser('cmd-admin', 'cmd@example.com', 'StrongPass!123')
        self.brand = Brand.objects.create(name='NISSAN')
        self.model = Model.objects.create(brand=self.brand, name='PATROL')
        self.sub_model = SubModel.objects.create(model=self.model, name='LE')

        self.rows = []
        for idx in range(1, 28):
            drive_val = 'RHD' if idx % 3 == 0 else ('' if idx % 3 == 1 else 'LHD')
            yr = YearRange.objects.create(
                sub_model=self.sub_model,
                serial_number=f'S{idx:04d}',
                year_start=2021,
                year_end=2025,
                br=f'BR{idx}',
                number_of_seats=7,
                number_of_doors=4,
                x_code=f'X{idx:04d}',
                drive=drive_val,
            )
            self.rows.append(yr)

        # Related records that must remain intact
        self.complaint = Complaint.objects.create(
            complaint_type='pattern',
            brand=self.brand,
            model=self.model,
            sub_model=self.sub_model,
            year=self.rows[2],  # originally RHD
            complaint_description='Test pattern issue',
        )
        self.folder = PatternDesignFolder.objects.create(name='Base', vehicle=self.rows[0])
        self.design_img = PatternDesignImage.objects.create(
            vehicle=self.rows[0],
            folder=self.folder,
            title='Front.png',
        )
        self.drive_link = VehicleDriveLink.objects.create(
            vehicle=self.rows[2],
            url='https://drive.google.com/drive/folders/test123',
            title='CAD Folder',
        )
        self.edit_log = PatternEditLog.objects.create(
            year_range=self.rows[2],
            pattern_serial=self.rows[2].serial_number,
            user=self.admin,
            action='created',
            summary='Initial log',
        )

    def tearDown(self):
        cache.clear()

    def test_dry_run_apply_once_only_preserves_future_rhd_and_targeted_rollback(self):
        with TemporaryDirectory() as tmp:
            backup_path = Path(tmp) / 'bug012_backup.json'
            out = io.StringIO()

            # 1. Dry-run leaves DB untouched and creates no marker or backup
            call_command('initialize_pattern_drive_lhd', stdout=out)
            self.assertFalse(backup_path.exists())
            self.assertFalse(ActivityLog.objects.filter(action='bug012_lhd_initialized').exists())
            self.assertGreater(YearRange.objects.exclude(drive='LHD').count(), 0)

            # 2. Apply without token is rejected
            with self.assertRaises(CommandError):
                call_command('initialize_pattern_drive_lhd', apply=True, backup_file=backup_path, stdout=out)
            self.assertGreater(YearRange.objects.exclude(drive='LHD').count(), 0)

            # 3. Apply with valid token succeeds
            original_ids = list(YearRange.objects.order_by('id').values_list('id', flat=True))
            original_rhd_id = self.rows[2].id
            original_blank_id = self.rows[0].id

            call_command(
                'initialize_pattern_drive_lhd',
                apply=True,
                confirm_token='BUG012-INIT-LHD',
                backup_file=backup_path,
                actor='cmd-admin',
                stdout=out,
            )
            self.assertTrue(backup_path.is_file())
            backup_data = json.loads(backup_path.read_text(encoding='utf-8'))
            self.assertEqual(backup_data['total_count'], 27)
            self.assertEqual(len(backup_data['records']), 27)
            self.assertEqual(YearRange.objects.exclude(drive='LHD').count(), 0)
            self.assertEqual(list(YearRange.objects.order_by('id').values_list('id', flat=True)), original_ids)
            self.assertTrue(ActivityLog.objects.filter(
                object_type='SystemDataCorrection',
                action='bug012_lhd_initialized',
            ).exists())

            # Unrelated relationships intact
            self.complaint.refresh_from_db()
            self.assertEqual(self.complaint.year_id, original_rhd_id)
            self.folder.refresh_from_db()
            self.assertEqual(self.folder.vehicle_id, original_blank_id)
            self.drive_link.refresh_from_db()
            self.assertEqual(self.drive_link.vehicle_id, original_rhd_id)
            self.edit_log.refresh_from_db()
            self.assertEqual(self.edit_log.year_range_id, original_rhd_id)

            # 4. Employee later changes one row to RHD
            edited_row = self.rows[5]  # originally RHD -> initialized LHD -> employee sets RHD
            c = Client()
            c.force_login(self.admin)
            res = c.post(
                reverse('update_drive_api', args=[edited_row.id]),
                data=json.dumps({'drive': 'RHD'}),
                content_type='application/json',
            )
            self.assertEqual(res.status_code, 200)

            # 5. Repeated --apply MUST refuse and preserve employee's RHD change
            second_backup = Path(tmp) / 'bug012_backup_2.json'
            with self.assertRaises(CommandError):
                call_command(
                    'initialize_pattern_drive_lhd',
                    apply=True,
                    confirm_token='BUG012-INIT-LHD',
                    backup_file=second_backup,
                    stdout=out,
                )
            edited_row.refresh_from_db()
            self.assertEqual(edited_row.drive, 'RHD')
            self.assertFalse(second_backup.exists())

            # 6. Tampered backup rejected on rollback
            tampered_path = Path(tmp) / 'tampered.json'
            tampered_data = dict(backup_data)
            tampered_data['sha256'] = '0' * 64
            tampered_path.write_text(json.dumps(tampered_data), encoding='utf-8')
            with self.assertRaises(CommandError):
                call_command(
                    'restore_pattern_drive_from_backup',
                    backup_file=tampered_path,
                    apply=True,
                    confirm_token='BUG012-ROLLBACK-DRIVE',
                    stdout=out,
                )

            # 7. Default rollback aborts on post-init employee edit conflict
            with self.assertRaises(CommandError):
                call_command(
                    'restore_pattern_drive_from_backup',
                    backup_file=backup_path,
                    apply=True,
                    confirm_token='BUG012-ROLLBACK-DRIVE',
                    stdout=out,
                )
            # Untouched rows were NOT partially modified (rolled back atomically)
            self.rows[0].refresh_from_db()
            self.assertEqual(self.rows[0].drive, 'LHD')

            # 8. Rollback with --skip-conflicts restores untouched rows and preserves employee edit
            call_command(
                'restore_pattern_drive_from_backup',
                backup_file=backup_path,
                apply=True,
                confirm_token='BUG012-ROLLBACK-DRIVE',
                skip_conflicts=True,
                stdout=out,
            )
            self.rows[0].refresh_from_db()
            self.rows[2].refresh_from_db()
            edited_row.refresh_from_db()
            self.assertEqual(self.rows[0].drive, '')     # restored original blank
            self.assertEqual(self.rows[2].drive, 'RHD')  # restored original RHD
            self.assertEqual(edited_row.drive, 'RHD')    # post-init employee edit preserved!


class IsolatedConcurrencyAndRestartTests(TransactionTestCase):
    def test_concurrent_command_execution_and_process_restart_persistence(self):
        """Use a dedicated isolated SQLite file DB to test true concurrent command locks and server restart."""
        repo_root = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'isolated_bug012.sqlite3'
            backup1 = Path(tmp) / 'race1.json'
            backup2 = Path(tmp) / 'race2.json'

            env = os.environ.copy()
            env['DJANGO_SETTINGS_MODULE'] = 'scripts.offline_settings'
            env['PYTHONPATH'] = str(repo_root)

            # Helper subprocess script running against the persistent temp SQLite DB
            init_script = f"""
import os, json
os.environ['DJANGO_SETTINGS_MODULE'] = 'scripts.offline_settings'
import django
django.setup()
from django.conf import settings
settings.DATABASES['default']['NAME'] = r'{db_path}'
from django.db import connections
connections.close_all()
from django.core.management import call_command
call_command('migrate', run_syncdb=True, verbosity=0)
from django.contrib.auth import get_user_model
from management.models import Brand, Model, SubModel, YearRange, UserProfile, WorkflowRoles
User = get_user_model()
u = User.objects.create_superuser('restart_admin', 'r@example.com', 'StrongPass!123')
p, _ = UserProfile.objects.get_or_create(user=u)
p.role = WorkflowRoles.ADMIN
p.save()
b = Brand.objects.create(name='BMW')
m = Model.objects.create(brand=b, name='X5')
sm = SubModel.objects.create(model=m, name='M')
for i in range(1, 6):
    YearRange.objects.create(sub_model=sm, serial_number=f'S{{i:04d}}', year_start=2022, year_end=2025, number_of_seats=5, number_of_doors=4, drive='RHD' if i == 1 else '')
"""
            subprocess.run([sys.executable, '-c', init_script], cwd=repo_root, env=env, check=True)

            # Race two concurrent subprocesses calling initialize_pattern_drive_lhd --apply
            cmd_script = """
import os, sys
os.environ['DJANGO_SETTINGS_MODULE'] = 'scripts.offline_settings'
import django
django.setup()
from django.conf import settings
settings.DATABASES['default']['NAME'] = sys.argv[1]
from django.db import connections
connections.close_all()
from django.core.management import call_command
call_command('initialize_pattern_drive_lhd', apply=True, confirm_token='BUG012-INIT-LHD', backup_file=sys.argv[2])
"""
            p1 = subprocess.Popen([sys.executable, '-c', cmd_script, str(db_path), str(backup1)], cwd=repo_root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            p2 = subprocess.Popen([sys.executable, '-c', cmd_script, str(db_path), str(backup2)], cwd=repo_root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out1, err1 = p1.communicate(timeout=30)
            out2, err2 = p2.communicate(timeout=30)

            codes = sorted([p1.returncode, p2.returncode])
            self.assertEqual(codes, [0, 1], f'Expected one success and one refusal, got {p1.returncode}/{p2.returncode}: {err1} | {err2}')

            # Process 1: update S0003 to RHD via HTTP Client and exit
            write_script = f"""
import os, json
os.environ['DJANGO_SETTINGS_MODULE'] = 'scripts.offline_settings'
import django
django.setup()
from django.conf import settings
settings.DATABASES['default']['NAME'] = r'{db_path}'
from django.db import connections
connections.close_all()
from django.test import Client
from django.contrib.auth import get_user_model
from management.models import YearRange
u = get_user_model().objects.get(username='restart_admin')
yr = YearRange.objects.get(serial_number='S0003')
c = Client()
c.force_login(u)
r = c.post(f'/api/year-range/{{yr.id}}/update-drive/', data=json.dumps({{'drive': 'RHD'}}), content_type='application/json')
assert r.status_code == 200 and r.json()['drive'] == 'RHD', r.content
"""
            subprocess.run([sys.executable, '-c', write_script], cwd=repo_root, env=env, check=True)

            # Process 2 (fresh restart): verify DB and /car-details/ HTML both still show RHD for S0003 and LHD for others
            verify_script = f"""
import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'scripts.offline_settings'
import django
django.setup()
from django.conf import settings
settings.DATABASES['default']['NAME'] = r'{db_path}'
from django.db import connections
connections.close_all()
from django.test import Client
from django.contrib.auth import get_user_model
from management.models import ActivityLog, YearRange
assert ActivityLog.objects.filter(object_type='SystemDataCorrection', action='bug012_lhd_initialized').count() == 1
assert YearRange.objects.get(serial_number='S0003').drive == 'RHD'
assert YearRange.objects.get(serial_number='S0001').drive == 'LHD'
u = get_user_model().objects.get(username='restart_admin')
c = Client()
c.force_login(u)
r = c.get('/car-details/')
html = r.content.decode('utf-8')
assert r.status_code == 200
assert 'data-current="RHD"' in html
assert 'data-current="LHD"' in html
"""
            subprocess.run([sys.executable, '-c', verify_script], cwd=repo_root, env=env, check=True)


class SafetyHardeningAndRollbackTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser('safety-admin', 'safety@example.com', 'StrongPass!123')
        profile, _ = UserProfile.objects.get_or_create(user=self.admin)
        profile.role = WorkflowRoles.ADMIN
        profile.save()
        self.brand = Brand.objects.create(name='AUDI')
        self.model = Model.objects.create(brand=self.brand, name='Q7')
        self.sub_model = SubModel.objects.create(model=self.model, name='QUATTRO')
        self.r1 = YearRange.objects.create(
            sub_model=self.sub_model,
            serial_number='SA001',
            year_start=2023,
            year_end=2025,
            number_of_seats=5,
            number_of_doors=4,
            drive='',
        )
        self.r2 = YearRange.objects.create(
            sub_model=self.sub_model,
            serial_number='SA002',
            year_start=2023,
            year_end=2025,
            number_of_seats=5,
            number_of_doors=4,
            drive='RHD',
        )
        self.r3 = YearRange.objects.create(
            sub_model=self.sub_model,
            serial_number='SA003',
            year_start=2023,
            year_end=2025,
            number_of_seats=5,
            number_of_doors=4,
            drive='',
        )

    def tearDown(self):
        cache.clear()

    def test_rest_patch_and_admin_save_create_audit_logs_and_block_rollback(self):
        with TemporaryDirectory() as tmp:
            backup_path = Path(tmp) / 'init_backup.json'
            call_command(
                'initialize_pattern_drive_lhd',
                apply=True,
                confirm_token='BUG012-INIT-LHD',
                backup_file=backup_path,
                stdout=io.StringIO(),
            )
            self.assertEqual(YearRange.objects.exclude(drive='LHD').count(), 0)

            # 1. REST PATCH drive update must write PatternEditLog
            c = Client()
            c.force_login(self.admin)
            resp = c.patch(
                reverse('api_vehicle_detail', args=[self.r1.id]),
                data=json.dumps({'drive': 'rhd'}),
                content_type='application/json',
            )
            self.assertEqual(resp.status_code, 200)
            self.r1.refresh_from_db()
            self.assertEqual(self.r1.drive, 'RHD')
            self.assertTrue(
                PatternEditLog.objects.filter(
                    year_range=self.r1,
                    action='drive_updated',
                    details__drive={'old': 'LHD', 'new': 'RHD'},
                ).exists()
            )

            # 2. Django Admin save_model drive update must normalize and write PatternEditLog
            from django.contrib.admin.sites import site as admin_site
            from django.test import RequestFactory
            from management.admin import CatalogAssetAdmin

            model_admin = CatalogAssetAdmin(YearRange, admin_site)
            req = RequestFactory().post('/admin/management/yearrange/')
            req.user = self.admin
            self.r2.refresh_from_db()
            self.r2.drive = 'rhd'

            class DummyForm:
                changed_data = ['drive']

            model_admin.save_model(req, self.r2, DummyForm(), change=True)
            self.r2.refresh_from_db()
            self.assertEqual(self.r2.drive, 'RHD')
            self.assertTrue(
                PatternEditLog.objects.filter(
                    year_range=self.r2,
                    action='drive_updated',
                    details__drive={'old': 'LHD', 'new': 'RHD'},
                ).exists()
            )

            # 3. Default rollback aborts on REST/Admin post-init edits; --skip-conflicts preserves both
            with self.assertRaises(CommandError):
                call_command(
                    'restore_pattern_drive_from_backup',
                    backup_file=backup_path,
                    apply=True,
                    confirm_token='BUG012-ROLLBACK-DRIVE',
                    stdout=io.StringIO(),
                )
            call_command(
                'restore_pattern_drive_from_backup',
                backup_file=backup_path,
                apply=True,
                confirm_token='BUG012-ROLLBACK-DRIVE',
                skip_conflicts=True,
                stdout=io.StringIO(),
            )
            self.r1.refresh_from_db()
            self.r2.refresh_from_db()
            self.r3.refresh_from_db()
            self.assertEqual(self.r1.drive, 'RHD')
            self.assertEqual(self.r2.drive, 'RHD')
            self.assertEqual(self.r3.drive, '')

    def test_restore_rejects_mismatched_database_name_and_execution_id(self):
        import hashlib

        with TemporaryDirectory() as tmp:
            backup_path = Path(tmp) / 'init_backup.json'
            call_command(
                'initialize_pattern_drive_lhd',
                apply=True,
                confirm_token='BUG012-INIT-LHD',
                backup_file=backup_path,
                stdout=io.StringIO(),
            )
            original = json.loads(backup_path.read_text(encoding='utf-8'))

            def _write_rehashed(filename, **overrides):
                payload = {k: v for k, v in original.items() if k != 'sha256'}
                payload.update(overrides)
                canonical = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
                payload['sha256'] = hashlib.sha256(canonical).hexdigest()
                target = Path(tmp) / filename
                target.write_text(json.dumps(payload), encoding='utf-8')
                return target

            wrong_db = _write_rehashed('wrong_db.json', database_name='wrong_db_name')
            with self.assertRaises(CommandError):
                call_command(
                    'restore_pattern_drive_from_backup',
                    backup_file=wrong_db,
                    apply=True,
                    confirm_token='BUG012-ROLLBACK-DRIVE',
                    stdout=io.StringIO(),
                )

            wrong_exec = _write_rehashed('wrong_exec.json', execution_id='f' * 32)
            with self.assertRaises(CommandError):
                call_command(
                    'restore_pattern_drive_from_backup',
                    backup_file=wrong_exec,
                    apply=True,
                    confirm_token='BUG012-ROLLBACK-DRIVE',
                    stdout=io.StringIO(),
                )

    def test_initialize_rolls_back_atomically_on_simulated_failure(self):
        from unittest.mock import patch

        with TemporaryDirectory() as tmp:
            backup_path = Path(tmp) / 'failed_backup.json'
            with patch('management.models.ActivityLog.objects.create', side_effect=RuntimeError('Simulated failure')):
                with self.assertRaises(RuntimeError):
                    call_command(
                        'initialize_pattern_drive_lhd',
                        apply=True,
                        confirm_token='BUG012-INIT-LHD',
                        backup_file=backup_path,
                        stdout=io.StringIO(),
                    )
            self.r1.refresh_from_db()
            self.r2.refresh_from_db()
            self.r3.refresh_from_db()
            self.assertEqual(self.r1.drive, '')
            self.assertEqual(self.r2.drive, 'RHD')
            self.assertEqual(self.r3.drive, '')
            self.assertFalse(
                ActivityLog.objects.filter(
                    object_type='SystemDataCorrection',
                    action='bug012_lhd_initialized',
                ).exists()
            )
