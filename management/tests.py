import json
import os
import subprocess
import sys
from datetime import date, timedelta
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token
from PIL import Image

from .models import (
    ActivityLog,
    Brand,
    ChatMessage,
    Complaint,
    ComplaintApproval,
    ComplaintEditLog,
    ComplaintMedia,
    ComplaintMediaUpload,
    ComplaintMediaUploadBatch,
    ComplaintTypes,
    ApprovalRoles,
    ApprovalStages,
    DecisionStatuses,
    FactoryPriorities,
    MasterSetting,
    Model,
    Notification,
    PatternEditLog,
    SKU,
    SubModel,
    UserProfile,
    WorkflowRoles,
    WorkflowStatuses,
    YearRange,
)
from .services.workflow import (
    close_complaint_after_execution,
    complaint_journey_steps,
    create_approval_round,
    prepare_complaint_for_create,
    record_approval_decision,
    required_approval_roles,
    start_action_execution,
    submit_execution_for_verification,
    submit_factory_review,
    visible_complaints_for_user,
)
from .views import _validate_complaint_media_files, get_sorted_chat_users
from .services.media_uploads import create_upload_batch
from .services.s3_storage import S3StorageError


class FabroBackendTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username="backend_test_admin",
            email="backend@example.com",
            password="BackendTest!234",
        )
        self.client = Client()

        self.channel = MasterSetting.objects.create(category="Channel", name="WhatsApp")
        self.country = MasterSetting.objects.create(category="Country", name="KSA")
        self.person = MasterSetting.objects.create(category="Reported By", name="Backend Reporter")
        self.case_type = MasterSetting.objects.create(
            category="Pattern Complaint Type",
            name="Stitching",
        )
        self.series = MasterSetting.objects.create(category="Series", name="Luxe")
        self.material = MasterSetting.objects.create(category="Material", name="Rexin")
        self.region = MasterSetting.objects.create(category="Region", name="Backend Region")
        self.sku = SKU.objects.create(code="BACKEND-SKU", description="Backend test SKU", region=self.region)
        self.brand = Brand.objects.create(name="BACKEND BRAND")
        self.model = Model.objects.create(brand=self.brand, name="BACKEND MODEL")
        self.sub_model = SubModel.objects.create(model=self.model, name="BACKEND SUB")
        self.year = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2024,
            year_end=2026,
            number_of_seats=5,
            number_of_doors=4,
            layout_code="BACKEND-LAYOUT",
        )

    def login(self):
        self.client.force_login(self.user)

    def valid_complaint_form_data(self, **overrides):
        data = {
            'status': 'Open',
            'priority': 'Medium',
            'channel': self.channel.id,
            'case_sub_category': self.case_type.id,
            'series': self.series.id,
            'material': self.material.id,
            'sku': self.sku.id,
            'brand': self.brand.id,
            'model': self.model.id,
            'sub_model': self.sub_model.id,
            'year': self.year.id,
            'serial_no': 'SN-BACKEND-01',
            'complaint_description': 'Valid test complaint description',
        }
        data.update(overrides)
        return data

    def create_workflow_user(self, username, role, approval_role=''):
        User = get_user_model()
        user = User.objects.create_user(
            username=username,
            email=f'{username}@example.com',
            password='WorkflowTest!234',
        )
        UserProfile.objects.filter(user=user).update(
            role=role,
            approval_role=approval_role,
            can_receive_factory_assignments=role == WorkflowRoles.FACTORY_EXECUTIVE,
        )
        return user

    def create_approval_accounts(self, roles, suffix):
        return {
            role: self.create_workflow_user(
                f'{suffix}_{role.lower()}',
                WorkflowRoles.APPROVER,
                role,
            )
            for role in roles
        }

    def test_required_approval_roles_follow_the_agreed_priority_matrix(self):
        self.assertEqual(
            required_approval_roles(FactoryPriorities.LOW),
            [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD],
        )
        self.assertEqual(
            required_approval_roles(FactoryPriorities.MEDIUM),
            [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD, ApprovalRoles.ED],
        )
        self.assertEqual(
            required_approval_roles(FactoryPriorities.TOP),
            [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD, ApprovalRoles.ED, ApprovalRoles.MD],
        )

    def test_protected_routes_redirect_anonymous_users(self):
        for route_name in ["index", "complaint_list", "add_complaint", "car_details", "add_sku", "master_settings", "profile_settings"]:
            response = self.client.get(reverse(route_name))
            self.assertEqual(response.status_code, 302, route_name)
            self.assertIn("/login/", response["Location"])

    def test_health_endpoint_and_security_headers(self):
        response = self.client.get(reverse('health_check'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'ok'})
        self.assertIn('Content-Security-Policy', response.headers)
        self.assertIn('Permissions-Policy', response.headers)

    @override_settings(
        LOGIN_MAX_ATTEMPTS=2,
        LOGIN_RATE_WINDOW_SECONDS=60,
        LOGIN_LOCKOUT_SECONDS=60,
    )
    def test_web_login_is_rate_limited(self):
        cache.clear()
        payload = {'username': self.user.username, 'password': 'wrong-password'}
        self.assertEqual(self.client.post(reverse('login'), payload).status_code, 200)
        self.assertEqual(self.client.post(reverse('login'), payload).status_code, 200)
        self.assertEqual(self.client.post(reverse('login'), payload).status_code, 429)
        cache.clear()

    def test_dashboard_and_main_pages_render_for_authenticated_user(self):
        self.login()
        for route_name in ["index", "complaint_list", "add_complaint", "car_details", "add_sku", "master_settings", "profile_settings"]:
            response = self.client.get(reverse(route_name))
            self.assertEqual(response.status_code, 200, route_name)

    def test_add_complaint_recognition_defaults_and_preserves_submitted_type(self):
        self.login()

        default_response = self.client.get(reverse('add_complaint'))
        self.assertContains(default_response, 'id="complaint-type-indicator"')
        self.assertContains(default_response, 'Pattern Complaint')
        self.assertContains(default_response, 'Save Pattern Complaint')
        self.assertContains(default_response, 'FACTORY COMPLAINT')
        self.assertNotContains(default_response, 'LINE COMPLAINT')
        self.assertNotContains(default_response, 'id="id_person"')
        self.assertContains(default_response, 'id="mediaPreviewStrip"')
        self.assertContains(default_response, 'media-remove-btn')
        self.assertContains(default_response, 'https://flagcdn.com/w40/in.png')

        test_complaint = Complaint.objects.create(
            date=timezone.localdate(),
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            status='Open',
            priority='Medium',
            complaint_description='Test complaint for edit media',
            batch_order='BATCH-EDIT-MEDIA',
        )
        edit_response = self.client.get(reverse('edit_complaint', args=[test_complaint.complaint_id]))
        self.assertContains(edit_response, 'id="mediaPreviewStrip"')
        self.assertContains(edit_response, 'media-remove-btn')

        master_response = self.client.get(reverse('master_settings'))
        self.assertEqual(master_response.status_code, 200)
        self.assertNotContains(master_response, '>Reported By<', html=False)
        self.assertNotIn('Reported By', master_response.context['master_settings'])
        self.assertNotIn('Country', master_response.context['master_settings'])

        invalid_production_response = self.client.post(reverse('add_complaint'), {
            'complaint_type': ComplaintTypes.PRODUCTION,
        })
        self.assertEqual(invalid_production_response.status_code, 200)
        self.assertEqual(
            invalid_production_response.context['selected_complaint_type'],
            ComplaintTypes.PRODUCTION,
        )
        self.assertContains(invalid_production_response, 'type-production')
        self.assertContains(invalid_production_response, 'Save Production Complaint')

        invalid_quality_response = self.client.post(reverse('add_complaint'), {
            'complaint_type': ComplaintTypes.QUALITY,
        })
        self.assertEqual(invalid_quality_response.status_code, 200)
        self.assertEqual(
            invalid_quality_response.context['selected_complaint_type'],
            ComplaintTypes.QUALITY,
        )
        self.assertContains(invalid_quality_response, 'id="complaint-type-quality"')
        self.assertContains(invalid_quality_response, 'Save Quality Complaint')

    def test_complaint_type_master_catalogs_are_independent_and_enforced(self):
        production_type = MasterSetting.objects.create(
            category='Production Complaint Type',
            name='Stitching',
        )
        quality_type = MasterSetting.objects.create(
            category='Quality Complaint Type',
            name='Surface Inspection',
        )
        factory_type = MasterSetting.objects.create(
            category='Factory Complaint Type',
            name='Installation Fitment',
        )
        self.login()

        master_response = self.client.get(reverse('master_settings'))
        self.assertEqual(master_response.status_code, 200)
        for category in (
            'Pattern Complaint Type',
            'Production Complaint Type',
            'Quality Complaint Type',
            'Factory Complaint Type',
        ):
            self.assertIn(category, master_response.context['master_settings'])
        self.assertNotIn('Type', master_response.context['master_settings'])

        expected_options = {
            ComplaintTypes.PATTERN: [self.case_type.name],
            ComplaintTypes.PRODUCTION: [production_type.name],
            ComplaintTypes.QUALITY: [quality_type.name],
            ComplaintTypes.LINE: [factory_type.name],
        }
        for complaint_type, expected_names in expected_options.items():
            response = self.client.get(
                reverse('get_complaint_type_options', args=[complaint_type])
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual([item['name'] for item in response.json()], expected_names)

        mismatched_response = self.client.post(reverse('add_complaint'), {
            'complaint_type': ComplaintTypes.PRODUCTION,
            'status': 'Open',
            'priority': 'Medium',
            'case_sub_category': self.case_type.id,
            'complaint_description': 'Wrong catalog must be rejected',
            'batch_order': 'TYPE-MISMATCH-WEB',
        })
        self.assertEqual(mismatched_response.status_code, 200)
        self.assertFormError(
            mismatched_response.context['form'],
            'case_sub_category',
            'Select a valid choice. That choice is not one of the available choices.',
        )
        self.assertFalse(Complaint.objects.filter(batch_order='TYPE-MISMATCH-WEB').exists())

        valid_response = self.client.post(
            reverse('add_complaint'),
            self.valid_complaint_form_data(
                complaint_type=ComplaintTypes.PRODUCTION,
                case_sub_category=production_type.id,
                complaint_description='Correct production catalog',
                batch_order='TYPE-PRODUCTION-WEB',
            ),
        )
        if valid_response.status_code != 302:
            print('DEBUG ERRORS:', valid_response.context['form'].errors)
        self.assertEqual(valid_response.status_code, 302)
        complaint = Complaint.objects.get(batch_order='TYPE-PRODUCTION-WEB')
        self.assertEqual(complaint.complaint_type, ComplaintTypes.PRODUCTION)
        self.assertEqual(complaint.case_sub_category, production_type)

        token = Token.objects.create(user=self.user)
        api_response = self.client.post(
            reverse('api_complaints_list_create'),
            data=json.dumps({
                'complaint_type': ComplaintTypes.QUALITY,
                'case_sub_category': production_type.id,
                'priority': 'Medium',
                'complaint_description': 'Wrong API catalog',
                'batch_order': 'TYPE-MISMATCH-API',
            }),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Token {token.key}',
        )
        self.assertEqual(api_response.status_code, 400)
        self.assertIn('case_sub_category', api_response.json())

    def test_complaint_create_edit_delete_and_media_fallback(self):
        self.login()
        upload = SimpleUploadedFile("backend-test.png", b"fake-png", content_type="image/png")
        video_upload = SimpleUploadedFile("backend-video.mp4", b"fake-video", content_type="video/mp4")
        response = self.client.post(reverse("add_complaint"), {
            "status": "Open",
            "priority": "Medium",
            "channel": self.channel.id,
            "country": self.country.id,
            "case_sub_category": self.case_type.id,
            "series": self.series.id,
            "material": self.material.id,
            "sku": self.sku.id,
            "brand": self.brand.id,
            "model": self.model.id,
            "sub_model": self.sub_model.id,
            "year": self.year.id,
            "complaint_description": "Backend complaint",
            "serial_no": "SN-BACKEND-1",
            "batch_order": "BATCH-1",
            "media_files": [upload, video_upload],
        })
        self.assertEqual(response.status_code, 302)
        complaint = Complaint.objects.get(complaint_description="Backend complaint")
        self.assertEqual(complaint.created_by, self.user)
        self.assertIsNone(complaint.person)
        self.assertEqual(complaint.country.name, 'India')
        self.assertEqual(complaint.media_files.count(), 2)
        media = complaint.media_files.first()
        self.assertTrue(media.file.startswith("complaint_media/"))
        self.assertTrue(media.url.startswith("/media/"))
        self.assertTrue(media.is_available)

        response = self.client.post(
            reverse("edit_complaint", args=[complaint.complaint_id]),
            self.valid_complaint_form_data(
                status="Closed",
                priority="High",
                complaint_description="Backend complaint updated",
                batch_order="BATCH-2",
            ),
        )
        self.assertEqual(response.status_code, 302)
        complaint.refresh_from_db()
        self.assertEqual(complaint.status, "Open")
        self.assertEqual(complaint.priority, "High")

        response = self.client.post(reverse("delete_complaint", args=[complaint.complaint_id]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Complaint.objects.filter(complaint_id=complaint.complaint_id).exists())

    @patch('management.signals.default_storage.delete')
    def test_admin_can_delete_complaint_when_video_file_is_locked(self, storage_delete):
        self.login()
        storage_delete.side_effect = PermissionError(
            32,
            'The process cannot access the file because it is being used by another process.',
        )
        complaint = Complaint.objects.create(
            date='2026-08-30',
            status='Open',
            priority='Medium',
            complaint_description='Locked video cleanup regression.',
            batch_order='LOCKED-VIDEO',
        )
        ComplaintMedia.objects.create(
            complaint=complaint,
            file=f'complaint_media/complaint_{complaint.complaint_id}/locked-video.mov',
        )

        with self.assertLogs('management.signals', level='WARNING'):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse('delete_complaint', args=[complaint.complaint_id]),
                    follow=True,
                )

        self.assertEqual(response.status_code, 200)
        self.assertRedirects(response, reverse('complaint_list'))
        self.assertContains(response, 'id="flash-messages" hidden')
        self.assertContains(response, 'Complaint deleted successfully.')
        self.assertFalse(Complaint.objects.filter(pk=complaint.complaint_id).exists())
        storage_delete.assert_called_once()

    def test_complaint_media_accepts_100_mb_and_rejects_larger_files(self):
        class UploadedMediaStub:
            def __init__(self, size):
                self.name = 'factory-video.mp4'
                self.content_type = 'video/mp4'
                self.size = size

        _validate_complaint_media_files([UploadedMediaStub(100 * 1024 * 1024)])
        with self.assertRaisesMessage(ValidationError, 'file size exceeds 100 MB'):
            _validate_complaint_media_files([UploadedMediaStub((100 * 1024 * 1024) + 1)])

    def test_vehicle_sku_and_master_crud_routes(self):
        self.login()
        response = self.client.post(reverse("car_details"), {
            "layout_code": "BACKEND-NEW-CAR",
            "brand_name": "BACKEND NEW BRAND",
            "model_name": "BACKEND NEW MODEL",
            "sub_model_name": "BACKEND NEW SUB",
            "year_start": 2020,
            "year_end": 2022,
            "number_of_seats": 5,
            "number_of_doors": 4,
        })
        self.assertEqual(response.status_code, 302)
        new_year = YearRange.objects.get(layout_code="BACKEND-NEW-CAR")

        response = self.client.post(reverse("add_sku"), {
            "add_sku": "1",
            "code": "BACKEND-NEW-SKU",
            "description": "New SKU",
            "region": self.region.id,
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(SKU.objects.filter(code="BACKEND-NEW-SKU").exists())

        response = self.client.post(reverse("master_settings"), {
            "category": "Channel",
            "name": "Backend Channel",
        })
        self.assertEqual(response.status_code, 302)
        setting = MasterSetting.objects.get(name="Backend Channel")

        response = self.client.post(reverse("delete_master_setting", args=[setting.id]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(MasterSetting.objects.filter(id=setting.id).exists())

        response = self.client.post(reverse("delete_car_detail", args=[new_year.id]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(YearRange.objects.filter(id=new_year.id).exists())

    def test_catalog_search_filtering(self):
        user = self.create_workflow_user("audit_country", "country_executive")
        self.client.force_login(user)
        # Create test vehicles and SKUs
        brand1 = Brand.objects.create(name="Toyota")
        model1 = Model.objects.create(brand=brand1, name="Camry")
        sub_model1 = SubModel.objects.create(model=model1, name="Hybrid")
        yr1 = YearRange.objects.create(
            sub_model=sub_model1,
            year_start=2021,
            year_end=2023,
            number_of_seats=5,
            number_of_doors=4,
            layout_code="CAMRY-HYBRID",
            x_code="CAMRY-HYBRID",
        )

        brand2 = Brand.objects.create(name="Ford")
        model2 = Model.objects.create(brand=brand2, name="Mustang")
        sub_model2 = SubModel.objects.create(model=model2, name="GT")
        yr2 = YearRange.objects.create(
            sub_model=sub_model2,
            year_start=2022,
            year_end=2024,
            number_of_seats=4,
            number_of_doors=2,
            layout_code="MUSTANG-GT",
            x_code="MUSTANG-GT",
        )

        sku1 = SKU.objects.create(code="TOY-123", description="Toyota part", region=self.region)
        sku2 = SKU.objects.create(code="FRD-456", description="Ford part", region=self.region)

        # Test SKU search by code
        response = self.client.get(reverse("add_sku"), {"search": "TOY", "column": "code"})
        self.assertContains(response, "TOY-123")
        self.assertNotContains(response, "FRD-456")

        # Test SKU search by description
        response = self.client.get(reverse("add_sku"), {"search": "Ford", "column": "description"})
        self.assertContains(response, "FRD-456")
        self.assertNotContains(response, "TOY-123")

        # Test SKU search all columns
        response = self.client.get(reverse("add_sku"), {"search": "part", "column": "all"})
        self.assertContains(response, "TOY-123")
        self.assertContains(response, "FRD-456")

        # Test Vehicle search by layout_code
        response = self.client.get(reverse("car_details"), {"search": "MUSTANG", "column": "layout_code"})
        self.assertContains(response, "MUSTANG-GT")
        self.assertNotContains(response, "CAMRY-HYBRID")

        # Test Vehicle search by brand
        response = self.client.get(reverse("car_details"), {"search": "Toyota", "column": "brand"})
        self.assertContains(response, "CAMRY-HYBRID")
        self.assertNotContains(response, "MUSTANG-GT")

        # Scoped catalog search must be available to every signed-in user, not
        # only the account that originally received the interface rollout.
        regular_user = self.create_workflow_user("catalog_search_user", "country_executive")
        self.client.force_login(regular_user)

        response = self.client.get(reverse("add_sku"), {"search": "Ford", "column": "description"})
        self.assertTrue(response.context["scoped_search_enabled"])
        self.assertContains(response, 'id="sku-search-options"')
        self.assertContains(response, "FRD-456")
        self.assertNotContains(response, "TOY-123")

        response = self.client.get(reverse("car_details"), {"search": "Toyota", "column": "brand"})
        self.assertTrue(response.context["scoped_search_enabled"])
        self.assertContains(response, 'id="vehicle-search-options"')
        self.assertContains(response, "CAMRY-HYBRID")
        self.assertNotContains(response, "MUSTANG-GT")

        response = self.client.get(reverse("complaint_list"))
        self.assertContains(
            response,
            f'href="{reverse("add_complaint")}" class="btn btn-primary icon-btn"',
        )
        self.assertNotContains(response, "Add Complaint\n                </a>")

    def test_vehicle_csv_validation_does_not_raise_server_errors(self):
        self.login()
        empty_csv = SimpleUploadedFile(
            'empty.csv',
            b'',
            content_type='text/csv',
        )
        response = self.client.post(reverse('upload_car_csv'), {'csv_file': empty_csv})
        self.assertEqual(response.status_code, 200)

        partial_headers = SimpleUploadedFile(
            'partial-columns.csv',
            b'brand,model\nFABRO,TEST_PARTIAL\n',
            content_type='text/csv',
        )
        response = self.client.post(reverse('upload_car_csv'), {'csv_file': partial_headers})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Brand.objects.filter(name='FABRO').exists())
        self.assertTrue(Model.objects.filter(name='TEST_PARTIAL').exists())

        malformed_row = SimpleUploadedFile(
            'malformed-row.csv',
            (
                b'brand,model,sub_model,year_start,year_end,number_of_seats,'
                b'number_of_doors,layout_code\n'
                b'MALFORMED BRAND,MODEL,SUB,not-a-year,2026,5,4,MALFORMED-LAYOUT\n'
            ),
            content_type='text/csv',
        )
        response = self.client.post(reverse('upload_car_csv'), {'csv_file': malformed_row})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(YearRange.objects.filter(layout_code='MALFORMED-LAYOUT').exists())

    def test_pattern_master_csv_import_behaviors(self):
        self.login()
        # 1. Full-column CSV with Fitment.csv headers
        full_csv = SimpleUploadedFile(
            'fitment_full.csv',
            (
                '#,Brand,Model,Sub Model,Year Start,Year End,Seats,Doors,X,Fitting Confirm,First Sample Container\n'
                '1,Honda,Civic,EX,2016,2021,5,4,CIV-EX-1621,Confirmed,CONT-999\n'
            ).encode('utf-8'),
            content_type='text/csv',
        )
        resp = self.client.post(reverse('upload_car_csv'), {'csv_file': full_csv}, follow=True)
        self.assertEqual(resp.status_code, 200)
        civic_yr = YearRange.objects.filter(x_code='CIV-EX-1621').first()
        self.assertIsNotNone(civic_yr)
        self.assertEqual(civic_yr.sub_model.model.brand.name, 'Honda')
        self.assertEqual(civic_yr.sub_model.model.name, 'Civic')
        self.assertEqual(civic_yr.sub_model.name, 'EX')
        self.assertEqual(civic_yr.year_start, 2016)
        self.assertEqual(civic_yr.year_end, 2021)
        self.assertEqual(civic_yr.number_of_seats, 5)
        self.assertEqual(civic_yr.number_of_doors, 4)
        self.assertEqual(civic_yr.fitting_confirmation, 'Confirmed')

        # 2. Reuploading the same file (duplicates skipped, no overwrite, no error)
        full_csv_re = SimpleUploadedFile(
            'fitment_full.csv',
            (
                '#,Brand,Model,Sub Model,Year Start,Year End,Seats,Doors,X,Fitting Confirm,First Sample Container\n'
                '1,Honda,Civic,EX,2016,2021,5,4,CIV-EX-1621,Confirmed,CONT-999\n'
            ).encode('utf-8'),
            content_type='text/csv',
        )
        resp_re = self.client.post(reverse('upload_car_csv'), {'csv_file': full_csv_re}, follow=True)
        self.assertEqual(resp_re.status_code, 200)
        # Verify count is still exactly 1
        self.assertEqual(YearRange.objects.filter(x_code='CIV-EX-1621').count(), 1)

        # 3. Partial-column CSV (only Brand, Model, Year Start, X)
        partial_csv = SimpleUploadedFile(
            'fitment_partial.csv',
            (
                'Brand,Model,Year Start,X\n'
                'Mazda,CX-5,2017,MAZ-CX5-17\n'
            ).encode('utf-8'),
            content_type='text/csv',
        )
        resp_partial = self.client.post(reverse('upload_car_csv'), {'csv_file': partial_csv}, follow=True)
        self.assertEqual(resp_partial.status_code, 200)
        cx5_yr = YearRange.objects.filter(x_code='MAZ-CX5-17').first()
        self.assertIsNotNone(cx5_yr)
        self.assertEqual(cx5_yr.sub_model.model.brand.name, 'Mazda')
        self.assertEqual(cx5_yr.sub_model.model.name, 'CX-5')
        self.assertEqual(cx5_yr.sub_model.name, '')  # Left blank
        self.assertEqual(cx5_yr.year_start, 2017)
        self.assertIsNone(cx5_yr.year_end)  # Left null
        self.assertIsNone(cx5_yr.number_of_seats)  # Left null
        self.assertIsNone(cx5_yr.number_of_doors)  # Left null
        self.assertEqual(cx5_yr.fitting_confirmation, '')  # Left blank

        # 4. Columns in a different order & unknown extra columns
        diff_order_csv = SimpleUploadedFile(
            'diff_order.csv',
            (
                'UnknownCol1,X,Year End,Model,Seats,Brand,Year Start,CustomField\n'
                'ExtraVal,NIS-ALTI-19,2022,Altima,5,Nissan,2019,IgnoredVal\n'
            ).encode('utf-8'),
            content_type='text/csv',
        )
        resp_diff = self.client.post(reverse('upload_car_csv'), {'csv_file': diff_order_csv}, follow=True)
        self.assertEqual(resp_diff.status_code, 200)
        altima_yr = YearRange.objects.filter(x_code='NIS-ALTI-19').first()
        self.assertIsNotNone(altima_yr)
        self.assertEqual(altima_yr.sub_model.model.brand.name, 'Nissan')
        self.assertEqual(altima_yr.sub_model.model.name, 'Altima')
        self.assertEqual(altima_yr.year_start, 2019)
        self.assertEqual(altima_yr.year_end, 2022)
        self.assertEqual(altima_yr.number_of_seats, 5)

        # 5. Blank optional values & quoted values containing commas
        quoted_csv = SimpleUploadedFile(
            'quoted_commas.csv',
            (
                'Brand,Model,Sub Model,Year Start,Year End,Seats,Doors,X,Fitting Confirm\n'
                '"Subaru, Inc.","Outback, AWD","Limited, Touring",2020,,5,,SUB-OUT-20,"Confirmed, Verified"\n'
            ).encode('utf-8'),
            content_type='text/csv',
        )
        resp_quoted = self.client.post(reverse('upload_car_csv'), {'csv_file': quoted_csv}, follow=True)
        self.assertEqual(resp_quoted.status_code, 200)
        subaru_yr = YearRange.objects.filter(x_code='SUB-OUT-20').first()
        self.assertIsNotNone(subaru_yr)
        self.assertEqual(subaru_yr.sub_model.model.brand.name, 'Subaru, Inc.')
        self.assertEqual(subaru_yr.sub_model.model.name, 'Outback, AWD')
        self.assertEqual(subaru_yr.sub_model.name, 'Limited, Touring')
        self.assertEqual(subaru_yr.year_start, 2020)
        self.assertIsNone(subaru_yr.year_end)
        self.assertEqual(subaru_yr.number_of_seats, 5)
        self.assertIsNone(subaru_yr.number_of_doors)
        self.assertEqual(subaru_yr.fitting_confirmation, 'Confirmed, Verified')

    def test_dropdown_json_endpoints(self):
        self.login()
        response = self.client.get(reverse("get_models", args=[self.brand.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["name"], "BACKEND MODEL")

        response = self.client.get(reverse("get_sub_models", args=[self.model.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["name"], "BACKEND SUB")

        response = self.client.get(reverse("get_year_ranges", args=[self.sub_model.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["range"], "24-26")

    def test_sku_filter_includes_selected_vehicle_year(self):
        self.login()
        matching_sku = SKU.objects.create(
            code='BACKEND-24260',
            description='BACKEND BRAND BACKEND MODEL BACKEND SUB 24-26',
            region=self.region,
        )
        SKU.objects.create(
            code='BACKEND-20230',
            description='BACKEND BRAND BACKEND MODEL BACKEND SUB 20-23',
            region=self.region,
        )

        response = self.client.get(reverse('get_filtered_skus'), {
            'brand': self.brand.id,
            'model': self.model.id,
            'sub_model': self.sub_model.id,
            'year': self.year.id,
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [sku['id'] for sku in response.json()],
            [matching_sku.id],
        )

    def test_get_available_years_filtered_by_sku_for_brand_and_model(self):
        self.login()
        # Create second year range 2020-2023 for this model
        year_2023 = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2020,
            year_end=2023,
            number_of_seats=5,
            number_of_doors=4,
            layout_code="BACKEND-LAYOUT-2023",
        )
        # Create third year range 2017-2019 without any SKU
        year_2019 = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2017,
            year_end=2019,
            number_of_seats=5,
            number_of_doors=4,
            layout_code="BACKEND-LAYOUT-2019",
        )
        # Create SKUs only for 24-26 and 20-23
        SKU.objects.create(
            code='SKU-24-26',
            description='BACKEND BRAND BACKEND MODEL 24-26 Seat Cover',
            region=self.region,
        )
        SKU.objects.create(
            code='SKU-20-23',
            description='BACKEND BRAND BACKEND MODEL 20-23 Seat Cover',
            region=self.region,
        )

        response = self.client.get(reverse('get_available_years'), {
            'brand': self.brand.id,
            'model': self.model.id,
        })
        self.assertEqual(response.status_code, 200)
        returned_ranges = [item['range'] for item in response.json()]
        self.assertIn("20-23", returned_ranges)
        self.assertIn("24-26", returned_ranges)
        # 17-19 was not in any SKU so it should not be returned
        self.assertNotIn("17-19", returned_ranges)

        # Now test that choosing a year filters the SKUs accordingly
        sku_response = self.client.get(reverse('get_filtered_skus'), {
            'brand': self.brand.id,
            'model': self.model.id,
            'year': year_2023.id,
        })
        self.assertEqual(sku_response.status_code, 200)
        sku_codes = [s['name'] for s in sku_response.json()]
        self.assertTrue(any('SKU-20-23' in name for name in sku_codes))
        self.assertFalse(any('SKU-24-26' in name for name in sku_codes))

    def test_complaint_creation_auto_fills_sub_model_from_year(self):
        self.login()
        # Post form data with brand, model, and year, but omit sub_model
        data = self.valid_complaint_form_data(
            brand=self.brand.id,
            model=self.model.id,
            year=self.year.id,
        )
        data.pop('sub_model', None)
        data['media_upload_batch'] = create_upload_batch(self.user).id
        response = self.client.post(reverse('add_complaint'), data)
        self.assertEqual(response.status_code, 302)
        complaint = Complaint.objects.order_by('-created_at' if hasattr(Complaint, 'created_at') else '-date').first()
        self.assertEqual(complaint.brand, self.brand)
        self.assertEqual(complaint.model, self.model)
        self.assertEqual(complaint.year, self.year)
        self.assertEqual(complaint.sub_model, self.sub_model)

    def test_complaint_creation_rejects_year_from_another_model(self):
        self.login()
        other_model = Model.objects.create(brand=self.brand, name='DIFFERENT MODEL')
        other_sub_model = SubModel.objects.create(model=other_model, name='OTHER TRIM')
        other_year = YearRange.objects.create(
            sub_model=other_sub_model, year_start=2020, year_end=2022,
            layout_code='BACKEND-OTHER-YEAR',
        )
        data = self.valid_complaint_form_data(
            brand=self.brand.id, model=self.model.id, year=other_year.id,
        )
        data.pop('sub_model', None)
        data['media_upload_batch'] = create_upload_batch(self.user).id
        before = Complaint.objects.count()
        response = self.client.post(reverse('add_complaint'), data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Complaint.objects.count(), before)
        self.assertIn('year', response.context['form'].errors)


    def test_export_complaints_csv(self):
        self.login()
        Complaint.objects.create(
            date="2026-07-02",
            status="Open",
            priority="Medium",
            complaint_description="CSV complaint",
            batch_order="CSV-BATCH",
        )
        response = self.client.get(reverse("export_complaints"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertIn(b"CSV complaint", response.content)

    def test_api_register_is_disabled_by_default(self):
        response = self.client.post(
            reverse("api_register"),
            data=json.dumps({
                "username": "blocked_mobile_user",
                "email": "blocked@example.com",
                "password": "MobileUser!234",
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(get_user_model().objects.filter(username="blocked_mobile_user").exists())

    @override_settings(ALLOW_PUBLIC_REGISTRATION=True)
    def test_api_register_never_grants_staff_or_superuser(self):
        User = get_user_model()
        response = self.client.post(
            reverse("api_register"),
            data=json.dumps({
                "username": "mobile_regular_user",
                "email": "mobile@example.com",
                "password": "MobileUser!234",
                "is_staff": True,
                "is_superuser": True,
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201)
        created_user = User.objects.get(username="mobile_regular_user")
        self.assertFalse(created_user.is_staff)
        self.assertFalse(created_user.is_superuser)

    def test_sku_toolbar_protects_complaint_links_and_read_only_access(self):
        self.login()
        self.client.post(reverse('add_complaint'), self.valid_complaint_form_data())
        complaint = Complaint.objects.get(sku=self.sku)
        for headers in ({}, {'HTTP_HX_REQUEST': 'true'}):
            response = self.client.get(reverse('add_sku'), **headers)
            self.assertContains(response, reverse('edit_sku', args=[self.sku.pk]))
            self.assertNotContains(response, reverse('delete_sku', args=[self.sku.pk]))
        self.client.force_login(self.create_workflow_user('viewer', WorkflowRoles.FACTORY_VIEWER))
        response = self.client.get(reverse('add_sku'))
        self.assertContains(response, self.sku.description)
        for control in ('btnToggleAddSku', 'btnToggleCsvUpload', 'skuSelectionActions'):
            self.assertNotContains(response, f'id="{control}"')
        self.assertEqual(self.client.post(reverse('delete_sku', args=[self.sku.pk])).status_code, 403)
        complaint.refresh_from_db()
        self.assertEqual(complaint.sku_id, self.sku.pk)

    def test_destructive_catalog_routes_reject_get(self):
        self.login()
        for route_name, object_id in [
            ("delete_car_detail", self.year.id),
            ("delete_sku", self.sku.id),
            ("delete_master_setting", self.channel.id),
        ]:
            response = self.client.get(reverse(route_name, args=[object_id]))
            self.assertEqual(response.status_code, 405, route_name)

    def test_non_admin_cannot_delete_complaints_or_write_catalog_api(self):
        User = get_user_model()
        viewer = User.objects.create_user(
            username="read_only_factory_user",
            password="ReadOnly!234",
        )
        complaint = Complaint.objects.create(
            date="2026-07-10",
            status="Open",
            priority="Medium",
            complaint_description="Protected complaint",
            batch_order="PROTECTED",
        )
        self.client.force_login(viewer)
        response = self.client.post(reverse("delete_complaint", args=[complaint.complaint_id]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Complaint.objects.filter(pk=complaint.pk).exists())

        token, _ = Token.objects.get_or_create(user=viewer)
        response = self.client.post(
            reverse("api_skus_list_create"),
            data=json.dumps({"code": "FORBIDDEN-SKU"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {token.key}",
        )
        self.assertEqual(response.status_code, 403)

    def test_factory_viewer_cannot_edit_the_original_report_step(self):
        User = get_user_model()
        viewer = User.objects.create_user(
            username="factory_report_viewer",
            password="ReadOnly!234",
        )
        complaint = Complaint.objects.create(
            date="2026-07-10",
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            status="Open",
            priority="Medium",
            complaint_description="Read-only reporter step",
            batch_order="READ-ONLY",
        )

        self.client.force_login(viewer)
        response = self.client.get(reverse("edit_complaint", args=[complaint.complaint_id]))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("complaint_list"))

    def test_missing_legacy_media_is_not_exposed_as_available(self):
        complaint = Complaint.objects.create(
            date="2026-07-10",
            status="Open",
            priority="Medium",
            complaint_description="Legacy media",
            batch_order="LEGACY-MEDIA",
        )
        media = ComplaintMedia.objects.create(
            complaint=complaint,
            file="complaint_media/missing/legacy-image.jpg",
        )

        self.assertFalse(media.is_available)
        self.assertEqual(media.url, "/media/complaint_media/missing/legacy-image.jpg")

    def test_invalid_complaint_search_field_does_not_raise_server_error(self):
        self.login()
        response = self.client.get(reverse("complaint_list"), {
            "search": "test",
            "search_by": "created_by__password",
        })
        self.assertEqual(response.status_code, 200)

    def test_complaint_search_does_not_submit_none_for_blank_filters(self):
        self.login()

        response = self.client.get(reverse('complaint_list'))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'value="None"', html=False)

    def test_api_profile_can_be_viewed_and_updated_with_token(self):
        token, _ = Token.objects.get_or_create(user=self.user)
        response = self.client.patch(
            reverse("api_profile"),
            data=json.dumps({
                "first_name": "Fabro",
                "last_name": "Tester",
                "email": "updated-backend@example.com",
            }),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {token.key}",
        )

        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Fabro")
        self.assertEqual(self.user.last_name, "Tester")
        self.assertEqual(self.user.email, "updated-backend@example.com")
        self.assertTrue(response.json()["is_staff"])

    def test_api_dashboard_requires_auth_and_returns_stats(self):
        anonymous_response = self.client.get(reverse("api_dashboard"))
        self.assertIn(anonymous_response.status_code, [401, 403])

        Complaint.objects.create(date="2026-07-08", status="Open", priority="Medium", complaint_description="Open API complaint")
        Complaint.objects.create(date="2026-07-08", status="Closed", priority="Medium", complaint_description="Closed API complaint")
        Complaint.objects.create(date="2026-07-08", status="On Hold", priority="High", complaint_description="Hold API complaint")

        token, _ = Token.objects.get_or_create(user=self.user)
        response = self.client.get(
            reverse("api_dashboard"),
            HTTP_AUTHORIZATION=f"Token {token.key}",
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["total_complaints"], 3)
        self.assertEqual(data["open_complaints"], 1)
        self.assertEqual(data["closed_complaints"], 1)
        self.assertEqual(data["on_hold_complaints"], 1)
        self.assertEqual(data["total_vehicles"], 1)
        expected_settings = MasterSetting.objects.count()
        self.assertEqual(data["total_settings"], expected_settings)
        self.assertEqual(data["total_master_settings"], expected_settings)

    def test_country_executive_sees_own_country_pattern_production_and_quality_complaints(self):
        User = get_user_model()
        country_user = User.objects.create_user(
            username="ksa_country_exec",
            email="ksa.exec@example.com",
            password="CountryExec!234",
        )
        UserProfile.objects.filter(user=country_user).update(
            role=WorkflowRoles.COUNTRY_EXECUTIVE,
            country=self.country,
        )
        other_country = MasterSetting.objects.create(category="Country", name="UAE")

        own_pattern = Complaint.objects.create(
            date="2026-07-09",
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            status="Open",
            priority="Medium",
            complaint_description="Own country pattern complaint",
            batch_order="OWN-PATTERN",
        )
        own_production = Complaint.objects.create(
            date="2026-07-09",
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            status="Open",
            priority="Medium",
            complaint_description="Own country production complaint",
            batch_order="OWN-PRODUCTION",
        )
        own_quality = Complaint.objects.create(
            date="2026-07-09",
            country=self.country,
            complaint_type=ComplaintTypes.QUALITY,
            status="Open",
            priority="Medium",
            complaint_description="Own country quality complaint",
            batch_order="OWN-QUALITY",
        )
        Complaint.objects.create(
            date="2026-07-09",
            country=self.country,
            complaint_type=ComplaintTypes.LINE,
            status="Open",
            priority="Medium",
            complaint_description="Hidden line complaint",
            batch_order="HIDDEN-LINE",
        )
        Complaint.objects.create(
            date="2026-07-09",
            country=other_country,
            complaint_type=ComplaintTypes.PATTERN,
            status="Open",
            priority="Medium",
            complaint_description="Hidden other country complaint",
            batch_order="HIDDEN-COUNTRY",
        )

        visible_ids = set(
            visible_complaints_for_user(country_user).values_list("complaint_id", flat=True)
        )

        self.assertEqual(
            visible_ids,
            {own_pattern.complaint_id, own_production.complaint_id, own_quality.complaint_id},
        )
        self.assertTrue(own_quality.complaint_id.startswith('QUA-'))

    def test_factory_executive_sees_only_assigned_complaints_and_unknown_roles_fail_closed(self):
        factory_user = self.create_workflow_user(
            'scoped_factory',
            WorkflowRoles.FACTORY_EXECUTIVE,
        )
        other_factory = self.create_workflow_user(
            'other_factory',
            WorkflowRoles.FACTORY_EXECUTIVE,
        )
        factory_user = get_user_model().objects.get(pk=factory_user.pk)
        other_factory = get_user_model().objects.get(pk=other_factory.pk)
        assigned = Complaint.objects.create(
            date='2026-07-09',
            assigned_factory_executive=factory_user,
            complaint_type=ComplaintTypes.PRODUCTION,
            complaint_description='Assigned factory complaint',
            batch_order='FACTORY-ASSIGNED',
        )
        hidden = Complaint.objects.create(
            date='2026-07-09',
            assigned_factory_executive=other_factory,
            complaint_type=ComplaintTypes.PRODUCTION,
            complaint_description='Other factory complaint',
            batch_order='FACTORY-HIDDEN',
        )

        visible_ids = set(
            visible_complaints_for_user(factory_user).values_list('complaint_id', flat=True)
        )
        self.assertEqual(visible_ids, {assigned.complaint_id})

        token = Token.objects.create(user=factory_user)
        response = self.client.get(
            reverse('api_complaint_detail', args=[hidden.complaint_id]),
            HTTP_AUTHORIZATION=f'Token {token.key}',
        )
        self.assertEqual(response.status_code, 404)

        UserProfile.objects.filter(user=factory_user).update(role='unexpected_role')
        unconfigured_user = get_user_model().objects.get(pk=factory_user.pk)
        self.assertFalse(visible_complaints_for_user(unconfigured_user).exists())

    def test_country_executive_api_forces_own_country_and_rejects_line_complaints(self):
        User = get_user_model()
        country_user = User.objects.create_user(
            username='api_country_exec',
            email='api.country@example.com',
            password='CountryExec!234',
        )
        UserProfile.objects.filter(user=country_user).update(
            role=WorkflowRoles.COUNTRY_EXECUTIVE,
            country=self.country,
        )
        other_country = MasterSetting.objects.create(category='Country', name='API UAE')
        token = Token.objects.create(user=country_user)
        headers = {'HTTP_AUTHORIZATION': f'Token {token.key}'}
        payload = {
            'date': '2026-07-09',
            'country': other_country.id,
            'person': self.person.id,
            'case_sub_category': self.case_type.id,
            'priority': 'Medium',
            'complaint_description': 'Country must be forced by the API',
            'batch_order': 'API-COUNTRY-FORCE',
        }

        response = self.client.post(
            reverse('api_complaints_list_create'),
            data=json.dumps(payload),
            content_type='application/json',
            **headers,
        )
        self.assertEqual(response.status_code, 201)
        complaint = Complaint.objects.get(complaint_description=payload['complaint_description'])
        self.assertEqual(complaint.country, self.country)
        self.assertEqual(complaint.created_by, country_user)
        self.assertIsNone(complaint.person)
        self.assertEqual(response.json()['reported_by_name'], country_user.username)

        line_type = MasterSetting.objects.create(
            category='Factory Complaint Type',
            name='Factory Complaint',
        )
        payload.update({
            'case_sub_category': line_type.id,
            'complaint_description': 'Country line attempt',
            'batch_order': 'API-LINE-BLOCKED',
        })
        response = self.client.post(
            reverse('api_complaints_list_create'),
            data=json.dumps(payload),
            content_type='application/json',
            **headers,
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Complaint.objects.filter(batch_order='API-LINE-BLOCKED').exists())

    def test_reporting_country_flags_follow_role_and_non_country_api_uses_india(self):
        country_user = self.create_workflow_user(
            'flag_country_exec',
            WorkflowRoles.COUNTRY_EXECUTIVE,
        )
        UserProfile.objects.filter(user=country_user).update(country=self.country)
        country_user.workflow_profile.refresh_from_db()
        self.assertEqual(
            country_user.workflow_profile.country_flag_url,
            'https://flagcdn.com/w40/sa.png',
        )

        factory_user = self.create_workflow_user(
            'india_factory_exec',
            WorkflowRoles.FACTORY_EXECUTIVE,
        )
        self.assertEqual(
            factory_user.workflow_profile.country_flag_url,
            'https://flagcdn.com/w40/in.png',
        )
        token = Token.objects.create(user=factory_user)
        response = self.client.post(
            reverse('api_complaints_list_create'),
            data=json.dumps({
                'country': self.country.id,
                'case_sub_category': self.case_type.id,
                'priority': 'Medium',
                'complaint_description': 'Non-country API reports under India',
                'serial_no': 'SN-API-INDIA-1',
                'batch_order': 'API-INDIA-FORCE',
            }),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Token {token.key}',
        )

        self.assertEqual(response.status_code, 201)
        complaint = Complaint.objects.get(batch_order='API-INDIA-FORCE')
        self.assertEqual(complaint.country.name, 'India')
        self.assertEqual(response.json()['country_name'], 'India')

    def test_country_executive_complaint_list_hides_line_and_other_country_records(self):
        User = get_user_model()
        country_user = User.objects.create_user(
            username="portal_country_exec",
            email="portal.exec@example.com",
            password="CountryExec!234",
        )
        UserProfile.objects.filter(user=country_user).update(
            role=WorkflowRoles.COUNTRY_EXECUTIVE,
            country=self.country,
        )
        other_country = MasterSetting.objects.create(category="Country", name="QATAR")

        Complaint.objects.create(
            date="2026-07-09",
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            status="Open",
            priority="Medium",
            complaint_description="Visible production complaint",
            batch_order="VISIBLE-PRODUCTION",
        )
        Complaint.objects.create(
            date="2026-07-09",
            country=self.country,
            complaint_type=ComplaintTypes.LINE,
            status="Open",
            priority="Medium",
            complaint_description="Invisible line complaint",
            batch_order="INVISIBLE-LINE",
        )
        Complaint.objects.create(
            date="2026-07-09",
            country=other_country,
            complaint_type=ComplaintTypes.PATTERN,
            status="Open",
            priority="Medium",
            complaint_description="Invisible country complaint",
            batch_order="INVISIBLE-COUNTRY",
        )

        self.client.force_login(country_user)
        response = self.client.get(reverse("complaint_list"))

        self.assertContains(response, "Visible production complaint")
        self.assertNotContains(response, "Invisible line complaint")
        self.assertNotContains(response, "Invisible country complaint")

    def test_dashboard_replaces_master_stat_with_scoped_monthly_summary_for_non_admins(self):
        country_user = self.create_workflow_user(
            'monthly_country_exec',
            WorkflowRoles.COUNTRY_EXECUTIVE,
        )
        UserProfile.objects.filter(user=country_user).update(country=self.country)
        other_country = MasterSetting.objects.create(category='Country', name='MONTHLY-UAE')
        today = timezone.localdate()

        Complaint.objects.create(
            date=today,
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            status='Open',
            priority='Medium',
            complaint_description='Visible monthly complaint',
            batch_order='MONTHLY-OPEN',
        )
        Complaint.objects.create(
            date=today,
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            workflow_status=WorkflowStatuses.CLOSED,
            status='Closed',
            priority='Low',
            complaint_description='Visible resolved complaint',
            batch_order='MONTHLY-CLOSED',
            closed_at=timezone.now(),
        )
        Complaint.objects.create(
            date=today,
            country=other_country,
            complaint_type=ComplaintTypes.PATTERN,
            status='Open',
            priority='Medium',
            complaint_description='Other country monthly complaint',
            batch_order='MONTHLY-HIDDEN',
        )

        self.client.force_login(country_user)
        response = self.client.get(reverse('index'))

        self.assertEqual(response.context['complaints_this_month'], 2)
        self.assertEqual(response.context['pattern_this_month'], 1)
        self.assertEqual(response.context['production_this_month'], 1)
        self.assertEqual(response.context['quality_this_month'], 0)
        self.assertContains(response, 'monthly-complaint-summary-card')
        self.assertContains(response, 'Complaints This Month')
        self.assertNotContains(response, '<div class="stat-icon-compact settings">')

        self.client.force_login(self.user)
        admin_response = self.client.get(reverse('index'))
        self.assertContains(admin_response, 'monthly-complaint-summary-card')
        self.assertNotContains(
            admin_response,
            '<div class="stat-icon-compact settings">',
            html=False,
        )

    def test_dashboard_complaint_type_summary_links_apply_real_filters(self):
        viewer = self.create_workflow_user('type_summary_viewer', WorkflowRoles.FACTORY_VIEWER)
        for complaint_type, batch_order in [
            (ComplaintTypes.LINE, 'TYPE-LINE'),
            (ComplaintTypes.PATTERN, 'TYPE-PATTERN'),
            (ComplaintTypes.PRODUCTION, 'TYPE-PRODUCTION'),
            (ComplaintTypes.QUALITY, 'TYPE-QUALITY'),
        ]:
            Complaint.objects.create(
                date='2026-07-16',
                country=self.country,
                complaint_type=complaint_type,
                status='Open',
                priority='Medium',
                complaint_description=f'{complaint_type} summary complaint',
                batch_order=batch_order,
            )

        self.client.force_login(viewer)
        dashboard = self.client.get(reverse('index'))

        self.assertEqual(dashboard.context['line_complaints'], 1)
        self.assertEqual(dashboard.context['pattern_complaints'], 1)
        self.assertEqual(dashboard.context['production_complaints'], 1)
        self.assertEqual(dashboard.context['quality_complaints'], 1)
        self.assertContains(dashboard, f'{reverse("complaint_list")}?complaint_type=line')
        self.assertContains(dashboard, f'{reverse("complaint_list")}?complaint_type=pattern')
        self.assertContains(dashboard, f'{reverse("complaint_list")}?complaint_type=production')
        self.assertContains(dashboard, f'{reverse("complaint_list")}?complaint_type=quality')

        line_response = self.client.get(reverse('complaint_list'), {'complaint_type': ComplaintTypes.LINE})
        self.assertEqual(line_response.context['selected_complaint_type'], ComplaintTypes.LINE)
        self.assertEqual(len(line_response.context['complaints']), 1)
        self.assertEqual(line_response.context['complaints'][0].complaint_type, ComplaintTypes.LINE)
        self.assertEqual(line_response.context['complaints'][0].get_complaint_type_display(), 'Factory Complaint')

    def test_visible_complaints_preserves_an_empty_supplied_queryset(self):
        empty_ordered_queryset = Complaint.objects.filter(
            batch_order='DOES-NOT-EXIST',
        ).order_by('-complaint_id')

        visible = visible_complaints_for_user(self.user, empty_ordered_queryset)

        self.assertTrue(visible.ordered)
        self.assertFalse(visible.exists())

    def test_factory_review_requires_mandatory_fields(self):
        User = get_user_model()
        factory_user = User.objects.create_user(
            username="factory_exec_required",
            email="factory.required@example.com",
            password="FactoryExec!234",
        )
        UserProfile.objects.filter(user=factory_user).update(
            role=WorkflowRoles.FACTORY_EXECUTIVE,
            can_receive_factory_assignments=True,
        )
        complaint = Complaint.objects.create(
            date="2026-07-09",
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            workflow_status=WorkflowStatuses.ASSIGNED_TO_FACTORY,
            assigned_factory_executive=factory_user,
            status="Open",
            priority="Medium",
            complaint_description="Needs factory review validation",
            batch_order="FACTORY-VALIDATION",
        )

        self.client.force_login(factory_user)
        response = self.client.post(reverse("factory_review_complaint", args=[complaint.complaint_id]), {
            "factory_reason": "",
            "factory_action_plan": "",
            "factory_priority": "",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This field is required")
        self.assertFalse(ComplaintApproval.objects.filter(complaint=complaint).exists())

    def test_factory_review_submission_creates_parallel_approval_round(self):
        User = get_user_model()
        factory_user = User.objects.create_user(
            username="factory_exec_submit",
            email="factory.submit@example.com",
            password="FactoryExec!234",
        )
        UserProfile.objects.filter(user=factory_user).update(
            role=WorkflowRoles.FACTORY_EXECUTIVE,
            can_receive_factory_assignments=True,
        )

        for role in [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD, ApprovalRoles.ED]:
            approver = User.objects.create_user(
                username=f"approver_{role.lower()}",
                email=f"{role.lower()}@example.com",
                password="Approver!234",
            )
            UserProfile.objects.filter(user=approver).update(
                role=WorkflowRoles.APPROVER,
                approval_role=role,
            )

        complaint = Complaint.objects.create(
            date="2026-07-09",
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            workflow_status=WorkflowStatuses.ASSIGNED_TO_FACTORY,
            assigned_factory_executive=factory_user,
            status="Open",
            priority="Medium",
            complaint_description="Needs factory review submit",
            batch_order="FACTORY-SUBMIT",
        )

        self.client.force_login(factory_user)
        response = self.client.post(reverse("factory_review_complaint", args=[complaint.complaint_id]), {
            "factory_reason": "Seat pattern measurement mismatch found in side panel.",
            "factory_action_plan": "Revise pattern allowance and send corrected CAD for approval.",
            "factory_priority": FactoryPriorities.MEDIUM,
        })

        self.assertEqual(response.status_code, 302)
        complaint.refresh_from_db()
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.AWAITING_APPROVAL)
        self.assertEqual(complaint.factory_priority, FactoryPriorities.MEDIUM)
        self.assertEqual(complaint.justification_from_factory, complaint.factory_reason)
        self.assertEqual(complaint.action_from_factory, complaint.factory_action_plan)
        self.assertIsNotNone(complaint.factory_review_started_at)
        self.assertIsNotNone(complaint.last_submitted_for_approval_at)

        approvals = ComplaintApproval.objects.filter(complaint=complaint)
        self.assertEqual(approvals.count(), 4)
        self.assertEqual(
            set(approvals.values_list("approver_role", flat=True)),
            {ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD, ApprovalRoles.ED},
        )
        self.assertEqual(approvals.filter(status=DecisionStatuses.PENDING).count(), 4)
        self.assertEqual(Notification.objects.filter(complaint=complaint, notification_type="approval").count(), 4)

    def test_opening_factory_review_is_read_only(self):
        User = get_user_model()
        country_user = User.objects.create_user(
            username="country_locked_edit",
            email="country.locked@example.com",
            password="CountryExec!234",
        )
        UserProfile.objects.filter(user=country_user).update(
            role=WorkflowRoles.COUNTRY_EXECUTIVE,
            country=self.country,
        )
        factory_user = User.objects.create_user(
            username="factory_lock_edit",
            email="factory.lock@example.com",
            password="FactoryExec!234",
        )
        UserProfile.objects.filter(user=factory_user).update(
            role=WorkflowRoles.FACTORY_EXECUTIVE,
            can_receive_factory_assignments=True,
        )
        complaint = Complaint.objects.create(
            date="2026-07-09",
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            workflow_status=WorkflowStatuses.ASSIGNED_TO_FACTORY,
            created_by=country_user,
            assigned_factory_executive=factory_user,
            status="Open",
            priority="Medium",
            complaint_description="Country edit should lock after review starts",
            batch_order="COUNTRY-LOCK",
        )

        self.client.force_login(factory_user)
        response = self.client.get(reverse("factory_review_complaint", args=[complaint.complaint_id]))
        self.assertEqual(response.status_code, 200)
        complaint.refresh_from_db()
        self.assertIsNone(complaint.factory_review_started_at)
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.ASSIGNED_TO_FACTORY)

        self.client.force_login(country_user)
        response = self.client.get(reverse("edit_complaint", args=[complaint.complaint_id]))
        self.assertEqual(response.status_code, 200)

    def test_country_report_edit_is_audited_and_notifies_factory_executive(self):
        country_user = self.create_workflow_user('report_editor', WorkflowRoles.COUNTRY_EXECUTIVE)
        UserProfile.objects.filter(user=country_user).update(country=self.country)
        factory_user = self.create_workflow_user('report_edit_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        complaint = Complaint.objects.create(
            date='2026-07-14',
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            workflow_status=WorkflowStatuses.ASSIGNED_TO_FACTORY,
            created_by=country_user,
            assigned_factory_executive=factory_user,
            channel=self.channel,
            person=self.person,
            case_sub_category=self.case_type,
            status='Open',
            priority='Medium',
            complaint_description='Original country report',
            batch_order='REPORT-EDIT-1',
        )

        self.client.force_login(country_user)
        response = self.client.post(
            reverse('edit_complaint', args=[complaint.complaint_id]),
            self.valid_complaint_form_data(
                channel=self.channel.id,
                person=self.person.id,
                priority='High',
                serial_no='SN-REPORT-1',
                complaint_description='Updated after checking the fitment photos',
                batch_order='REPORT-EDIT-2',
            ),
        )

        self.assertEqual(response.status_code, 302)
        complaint.refresh_from_db()
        self.assertEqual(complaint.priority, 'High')
        self.assertEqual(complaint.batch_order, 'REPORT-EDIT-2')
        self.assertTrue(ComplaintEditLog.objects.filter(
            complaint=complaint,
            edited_by=country_user,
            field_name='complaint_description',
        ).exists())
        self.assertTrue(complaint.timeline_events.filter(action_type='report_updated').exists())
        self.assertTrue(Notification.objects.filter(
            recipient=factory_user,
            complaint=complaint,
            notification_type='report_updated',
        ).exists())

    def test_report_edit_is_locked_during_approval_and_after_closure(self):
        country_user = self.create_workflow_user('locked_reporter', WorkflowRoles.COUNTRY_EXECUTIVE)
        UserProfile.objects.filter(user=country_user).update(country=self.country)
        complaint = Complaint.objects.create(
            date='2026-07-14',
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            workflow_status=WorkflowStatuses.AWAITING_APPROVAL,
            created_by=country_user,
            status='Open',
            priority='Medium',
            complaint_description='Approval snapshot must remain immutable',
            batch_order='LOCKED-REPORT',
        )

        self.client.force_login(country_user)
        response = self.client.get(reverse('edit_complaint', args=[complaint.complaint_id]))
        self.assertEqual(response.status_code, 302)

        self.client.force_login(self.user)
        response = self.client.get(reverse('edit_complaint', args=[complaint.complaint_id]))
        self.assertEqual(response.status_code, 302)

        complaint.workflow_status = WorkflowStatuses.CLOSED
        complaint.status = 'Closed'
        complaint.save(update_fields=['workflow_status', 'status'])
        response = self.client.get(reverse('edit_complaint', args=[complaint.complaint_id]))
        self.assertEqual(response.status_code, 302)

    def test_api_report_edit_uses_the_same_audit_and_workflow_lock(self):
        country_user = self.create_workflow_user('api_report_editor', WorkflowRoles.COUNTRY_EXECUTIVE)
        UserProfile.objects.filter(user=country_user).update(country=self.country)
        factory_user = self.create_workflow_user('api_report_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        complaint = Complaint.objects.create(
            date=timezone.localdate(),
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            workflow_status=WorkflowStatuses.ASSIGNED_TO_FACTORY,
            created_by=country_user,
            assigned_factory_executive=factory_user,
            status='Open',
            priority='Medium',
            complaint_description='Original API report',
            batch_order='API-REPORT-EDIT',
        )
        token = Token.objects.create(user=country_user)
        headers = {'HTTP_AUTHORIZATION': f'Token {token.key}'}

        response = self.client.patch(
            reverse('api_complaint_detail', args=[complaint.complaint_id]),
            data=json.dumps({'complaint_description': 'Audited API report update'}),
            content_type='application/json',
            **headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(ComplaintEditLog.objects.filter(
            complaint=complaint,
            edited_by=country_user,
            field_name='complaint_description',
        ).exists())
        self.assertTrue(Notification.objects.filter(
            recipient=factory_user,
            complaint=complaint,
            notification_type='report_updated',
        ).exists())

        complaint.workflow_status = WorkflowStatuses.AWAITING_APPROVAL
        complaint.save(update_fields=['workflow_status'])
        response = self.client.patch(
            reverse('api_complaint_detail', args=[complaint.complaint_id]),
            data=json.dumps({'complaint_description': 'Forbidden approval-stage edit'}),
            content_type='application/json',
            **headers,
        )
        self.assertEqual(response.status_code, 403)
        complaint.refresh_from_db()
        self.assertEqual(complaint.complaint_description, 'Audited API report update')

    def test_rejection_opens_reconsideration_for_every_other_approver(self):
        factory_user = self.create_workflow_user('wait_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        approvers = self.create_approval_accounts(
            [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD],
            'wait',
        )
        complaint = Complaint.objects.create(
            date='2026-07-14',
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            workflow_status=WorkflowStatuses.FACTORY_REVIEW,
            assigned_factory_executive=factory_user,
            factory_reason='Pattern allowance is incorrect.',
            factory_action_plan='Correct the CAD and verify the revised sample.',
            factory_priority=FactoryPriorities.LOW,
            status='Open',
            priority='Low',
            complaint_description='Wait for every opinion',
            batch_order='WAIT-ALL',
        )
        approvals = create_approval_round(complaint, factory_user)
        approvals_by_role = {approval.approver_role: approval for approval in approvals}

        _, outcome = record_approval_decision(
            approvals_by_role[ApprovalRoles.PM].pk,
            approvers[ApprovalRoles.PM],
            DecisionStatuses.REJECTED,
            'Increase the side-panel allowance before release.',
        )
        complaint.refresh_from_db()
        self.assertEqual(outcome, 'reconsideration')
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.AWAITING_APPROVAL)
        reconsideration = ComplaintApproval.objects.filter(
            complaint=complaint,
            approval_round=2,
            review_stage=ApprovalStages.RECONSIDERATION,
        )
        self.assertEqual(
            set(reconsideration.values_list('approver_role', flat=True)),
            {ApprovalRoles.OM, ApprovalRoles.CAD},
        )
        self.assertTrue(reconsideration.filter(
            trigger_approval=approvals_by_role[ApprovalRoles.PM],
        ).exists())
        self.assertEqual(Notification.objects.filter(
            complaint=complaint,
            notification_type='approval_reconsideration',
        ).count(), 2)

        reconsideration_by_role = {
            approval.approver_role: approval for approval in reconsideration
        }
        _, outcome = record_approval_decision(
            reconsideration_by_role[ApprovalRoles.OM].pk,
            approvers[ApprovalRoles.OM],
            DecisionStatuses.APPROVED,
            'Operations chooses to proceed.',
        )
        complaint.refresh_from_db()
        self.assertEqual(outcome, 'pending')
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.PARTIALLY_APPROVED)
        self.assertFalse(Notification.objects.filter(complaint=complaint, notification_type='rework').exists())

        _, outcome = record_approval_decision(
            reconsideration_by_role[ApprovalRoles.CAD].pk,
            approvers[ApprovalRoles.CAD],
            DecisionStatuses.APPROVED,
            'CAD also chooses to proceed.',
        )
        complaint.refresh_from_db()
        self.assertEqual(outcome, 'approved')
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.APPROVED)
        self.assertEqual(ComplaintApproval.objects.filter(complaint=complaint).count(), 5)
        self.assertTrue(Notification.objects.filter(
            recipient=factory_user,
            complaint=complaint,
            notification_type='fully_approved',
        ).exists())

    def test_reconsideration_waits_for_all_then_returns_for_rework(self):
        factory_user = self.create_workflow_user('return_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        approvers = self.create_approval_accounts(
            [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD],
            'return',
        )
        complaint = Complaint.objects.create(
            date='2026-07-14',
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            workflow_status=WorkflowStatuses.FACTORY_REVIEW,
            assigned_factory_executive=factory_user,
            factory_reason='Pattern allowance is incorrect.',
            factory_action_plan='Correct the CAD and verify the revised sample.',
            factory_priority=FactoryPriorities.LOW,
            status='Open',
            priority='Low',
            complaint_description='Reconsideration return test',
            batch_order='RETURN-ALL',
        )
        first_round = create_approval_round(complaint, factory_user)
        pm_approval = next(item for item in first_round if item.approver_role == ApprovalRoles.PM)
        record_approval_decision(
            pm_approval.pk,
            approvers[ApprovalRoles.PM],
            DecisionStatuses.REJECTED,
            'The allowance must be corrected.',
        )
        reconsideration = {
            item.approver_role: item
            for item in ComplaintApproval.objects.filter(complaint=complaint, approval_round=2)
        }
        _, outcome = record_approval_decision(
            reconsideration[ApprovalRoles.OM].pk,
            approvers[ApprovalRoles.OM],
            DecisionStatuses.REJECTED,
            'Return this to the factory executive.',
        )
        self.assertEqual(outcome, 'pending')
        complaint.refresh_from_db()
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.PARTIALLY_APPROVED)

        _, outcome = record_approval_decision(
            reconsideration[ApprovalRoles.CAD].pk,
            approvers[ApprovalRoles.CAD],
            DecisionStatuses.APPROVED,
            'CAD would proceed.',
        )
        complaint.refresh_from_db()
        self.assertEqual(outcome, 'rejected')
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.REWORK_REQUIRED)

    def test_rework_submission_creates_a_fresh_parallel_approval_round(self):
        factory_user = self.create_workflow_user('rework_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        approvers = self.create_approval_accounts(
            [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD],
            'rework_round',
        )
        complaint = Complaint.objects.create(
            date='2026-07-14',
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            workflow_status=WorkflowStatuses.FACTORY_REVIEW,
            assigned_factory_executive=factory_user,
            factory_priority=FactoryPriorities.LOW,
            status='Open',
            priority='Low',
            complaint_description='Rework round test',
            batch_order='REWORK-ROUND',
        )
        first_round = create_approval_round(complaint, factory_user)
        pm_approval = next(item for item in first_round if item.approver_role == ApprovalRoles.PM)
        record_approval_decision(
            pm_approval.pk,
            approvers[ApprovalRoles.PM],
            DecisionStatuses.REJECTED,
            'PM rejected the first review.',
        )
        reconsideration = {
            item.approver_role: item
            for item in ComplaintApproval.objects.filter(complaint=complaint, approval_round=2)
        }
        record_approval_decision(
            reconsideration[ApprovalRoles.OM].pk,
            approvers[ApprovalRoles.OM],
            DecisionStatuses.APPROVED,
            'OM would proceed.',
        )
        record_approval_decision(
            reconsideration[ApprovalRoles.CAD].pk,
            approvers[ApprovalRoles.CAD],
            DecisionStatuses.REJECTED,
            'CAD requests rework.',
        )

        complaint.refresh_from_db()
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.REWORK_REQUIRED)
        second_round = submit_factory_review(
            complaint,
            factory_user,
            'The rejected pattern allowance has been corrected.',
            'Issue the revised CAD and verify a replacement sample.',
            FactoryPriorities.LOW,
        )

        complaint.refresh_from_db()
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.AWAITING_APPROVAL)
        self.assertEqual({approval.approval_round for approval in second_round}, {3})
        self.assertEqual(ComplaintApproval.objects.filter(complaint=complaint).count(), 8)
        self.assertEqual(
            ComplaintApproval.objects.filter(
                complaint=complaint,
                approval_round=3,
                status=DecisionStatuses.PENDING,
            ).count(),
            3,
        )

    def test_unanimous_medium_approval_requires_execution_verification_before_closure(self):
        reporter = self.create_workflow_user('green_reporter', WorkflowRoles.COUNTRY_EXECUTIVE)
        factory_user = self.create_workflow_user('green_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        roles = [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD, ApprovalRoles.ED]
        approvers = self.create_approval_accounts(roles, 'green')
        complaint = Complaint.objects.create(
            date='2026-07-14',
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            workflow_status=WorkflowStatuses.FACTORY_REVIEW,
            created_by=reporter,
            assigned_factory_executive=factory_user,
            factory_reason='Production stitching guide was offset.',
            factory_action_plan='Correct the guide and issue a replacement batch.',
            factory_priority=FactoryPriorities.MEDIUM,
            status='Open',
            priority='Medium',
            complaint_description='Unanimous approval closes after execution',
            batch_order='GREEN-LIGHT',
        )
        approvals = create_approval_round(complaint, factory_user)

        outcome = None
        for approval in approvals:
            _, outcome = record_approval_decision(
                approval.pk,
                approvers[approval.approver_role],
                DecisionStatuses.APPROVED,
                f'{approval.approver_role} approves the action plan.',
            )
        complaint.refresh_from_db()
        self.assertEqual(outcome, 'approved')
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.APPROVED)
        self.assertIsNotNone(complaint.fully_approved_at)
        self.assertTrue(Notification.objects.filter(
            recipient=factory_user,
            complaint=complaint,
            notification_type='fully_approved',
        ).exists())

        start_action_execution(complaint, factory_user)
        complaint.refresh_from_db()
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.ACTION_IN_PROGRESS)

        with self.assertRaisesMessage(ValueError, 'locked until every required approver verifies'):
            close_complaint_after_execution(
                complaint,
                factory_user,
                date(2026, 7, 14),
                'LOCKED-CONTAINER',
            )

        verification_approvals = submit_execution_for_verification(complaint, factory_user)
        complaint.refresh_from_db()
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.AWAITING_EXECUTION_VERIFICATION)
        self.assertEqual(
            {approval.approver_role: approval.approver_user_id for approval in verification_approvals},
            {role: approvers[role].id for role in roles},
        )
        self.assertTrue(all(
            approval.review_stage == ApprovalStages.EXECUTION_VERIFICATION
            for approval in verification_approvals
        ))

        verification_outcome = None
        for approval in verification_approvals:
            _, verification_outcome = record_approval_decision(
                approval.pk,
                approvers[approval.approver_role],
                DecisionStatuses.APPROVED,
                f'{approval.approver_role} verified execution.',
            )
        complaint.refresh_from_db()
        self.assertEqual(verification_outcome, 'execution_verified')
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.PENDING_FINAL_UPDATE)

        close_complaint_after_execution(
            complaint,
            factory_user,
            date(2026, 7, 14),
            'FABRO-CONTAINER-2026-0714',
        )
        complaint.refresh_from_db()
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.CLOSED)
        self.assertEqual(complaint.status, 'Closed')
        self.assertEqual(complaint.production_updates_container, 'FABRO-CONTAINER-2026-0714')
        self.assertEqual(complaint.closed_by, factory_user)
        self.assertTrue(Notification.objects.filter(
            recipient=reporter,
            complaint=complaint,
            notification_type='closed',
        ).exists())

    def test_execution_verification_rejection_returns_case_for_correction(self):
        factory_user = self.create_workflow_user('verify_rework_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        roles = [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD]
        approvers = self.create_approval_accounts(roles, 'verify_rework')
        complaint = Complaint.objects.create(
            date=timezone.localdate(),
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            workflow_status=WorkflowStatuses.ACTION_IN_PROGRESS,
            assigned_factory_executive=factory_user,
            factory_priority=FactoryPriorities.LOW,
            status='Open',
            priority='Low',
            complaint_description='Execution verification rejection path',
            batch_order='VERIFY-REWORK',
        )
        for role in roles:
            ComplaintApproval.objects.create(
                complaint=complaint,
                approval_round=1,
                review_stage=ApprovalStages.INITIAL,
                approver_role=role,
                approver_user=approvers[role],
                status=DecisionStatuses.APPROVED,
            )

        verification = submit_execution_for_verification(complaint, factory_user)
        pm_verification = next(item for item in verification if item.approver_role == ApprovalRoles.PM)
        _, outcome = record_approval_decision(
            pm_verification.pk,
            approvers[ApprovalRoles.PM],
            DecisionStatuses.REJECTED,
            'The corrective stitch was not applied to the full batch.',
        )

        complaint.refresh_from_db()
        self.assertEqual(outcome, 'execution_rejected')
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.ACTION_IN_PROGRESS)
        self.assertFalse(ComplaintApproval.objects.filter(
            complaint=complaint,
            approval_round=verification[0].approval_round,
            status=DecisionStatuses.PENDING,
        ).exists())
        self.assertTrue(Notification.objects.filter(
            recipient=factory_user,
            complaint=complaint,
            notification_type='execution_verification_rejected',
        ).exists())

    def test_line_complaint_closes_without_production_container(self):
        factory_user = self.create_workflow_user('line_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        complaint = Complaint.objects.create(
            date='2026-07-14',
            country=self.country,
            complaint_type=ComplaintTypes.LINE,
            workflow_status=WorkflowStatuses.PENDING_FINAL_UPDATE,
            assigned_factory_executive=factory_user,
            status='Open',
            priority='Low',
            complaint_description='Line complaint final update',
            batch_order='LINE-FINAL',
        )

        close_complaint_after_execution(complaint, factory_user, date(2026, 7, 14), '')
        complaint.refresh_from_db()
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.CLOSED)
        self.assertEqual(complaint.production_updates_container, '')

    def test_production_closure_rejects_future_date_and_missing_container(self):
        factory_user = self.create_workflow_user('final_guard_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        complaint = Complaint.objects.create(
            date=timezone.localdate(),
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            workflow_status=WorkflowStatuses.PENDING_FINAL_UPDATE,
            assigned_factory_executive=factory_user,
            status='Open',
            priority='Medium',
            complaint_description='Final update guards',
            batch_order='FINAL-GUARDS',
        )

        with self.assertRaisesMessage(ValueError, 'cannot be in the future'):
            close_complaint_after_execution(
                complaint,
                factory_user,
                timezone.localdate() + timedelta(days=1),
                'FUTURE-CONTAINER',
            )
        with self.assertRaisesMessage(ValueError, 'Container Number is mandatory'):
            close_complaint_after_execution(
                complaint,
                factory_user,
                timezone.localdate(),
                '',
            )

        complaint.refresh_from_db()
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.PENDING_FINAL_UPDATE)
        self.assertEqual(complaint.status, 'Open')

    def test_approval_api_allows_blank_approval_comment_and_requires_rejection_comment(self):
        factory_user = self.create_workflow_user('api_flow_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        approvers = self.create_approval_accounts(
            [ApprovalRoles.PM, ApprovalRoles.OM, ApprovalRoles.CAD],
            'api_flow',
        )
        complaint = Complaint.objects.create(
            date='2026-07-14',
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            workflow_status=WorkflowStatuses.FACTORY_REVIEW,
            assigned_factory_executive=factory_user,
            factory_priority=FactoryPriorities.LOW,
            status='Open',
            priority='Low',
            complaint_description='API approval permission test',
            batch_order='API-APPROVAL',
        )
        approval = next(
            item for item in create_approval_round(complaint, factory_user)
            if item.approver_role == ApprovalRoles.PM
        )
        om_approval = ComplaintApproval.objects.get(
            complaint=complaint,
            approver_role=ApprovalRoles.OM,
        )

        pm_token = Token.objects.create(user=approvers[ApprovalRoles.PM])
        response = self.client.post(
            reverse('api_approval_decision', args=[approval.pk]),
            data=json.dumps({'decision': DecisionStatuses.REJECTED, 'comment': ''}),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Token {pm_token.key}',
        )
        self.assertEqual(response.status_code, 400)

        om_token = Token.objects.create(user=approvers[ApprovalRoles.OM])
        response = self.client.post(
            reverse('api_approval_decision', args=[approval.pk]),
            data=json.dumps({'decision': DecisionStatuses.APPROVED, 'comment': 'Wrong approver'}),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Token {om_token.key}',
        )
        self.assertEqual(response.status_code, 403)

        response = self.client.post(
            reverse('api_approval_decision', args=[approval.pk]),
            data=json.dumps({'decision': DecisionStatuses.APPROVED, 'comment': ''}),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Token {pm_token.key}',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['outcome'], 'pending')

        response = self.client.post(
            reverse('api_approval_decision', args=[om_approval.pk]),
            data=json.dumps({'decision': DecisionStatuses.REJECTED, 'comment': 'Correct the CAD allowance.'}),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Token {om_token.key}',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['outcome'], 'reconsideration')

        cad_approval = ComplaintApproval.objects.get(
            complaint=complaint,
            approver_role=ApprovalRoles.CAD,
            review_stage=ApprovalStages.RECONSIDERATION,
        )
        self.client.force_login(approvers[ApprovalRoles.CAD])
        response = self.client.post(
            reverse('approval_review', args=[cad_approval.pk]),
            data={'decision': DecisionStatuses.APPROVED, 'comment': ''},
        )
        self.assertRedirects(response, reverse('approval_inbox'))
        cad_approval.refresh_from_db()
        self.assertEqual(cad_approval.status, DecisionStatuses.APPROVED)
        self.assertEqual(cad_approval.comment, '')

    def test_admin_panel_creates_and_updates_workflow_roles(self):
        self.client.force_login(self.user)
        panel = self.client.get(reverse('admin_panel'))
        self.assertContains(panel, 'id="userSearchInput"')
        self.assertContains(panel, 'oninput="filterUserCards()"')
        self.assertContains(panel, 'window.erpActiveFilters = {')

        response = self.client.post(reverse('admin_panel'), {
            'add_user': '1',
            'username': 'configured_approver',
            'email': 'configured.approver@example.com',
            'password': 'ConfiguredApprover!234',
            'role': WorkflowRoles.APPROVER,
            'approval_role': ApprovalRoles.PM,
            'department': 'Management',
        })
        self.assertEqual(response.status_code, 200)
        configured = get_user_model().objects.get(username='configured_approver')
        self.assertEqual(configured.workflow_profile.role, WorkflowRoles.APPROVER)
        self.assertEqual(configured.workflow_profile.approval_role, ApprovalRoles.PM)

        response = self.client.post(reverse('edit_user'), {
            'user_id': configured.pk,
            'username': configured.username,
            'email': configured.email,
            'first_name': 'Updated',
            'last_name': 'Operator',
            'role': WorkflowRoles.COUNTRY_EXECUTIVE,
            'country': self.country.pk,
            'department': 'KSA Operations',
            'phone_number': '+966500000000',
            'approval_role': '',
            'is_staff': 'on',
        })
        self.assertEqual(response.status_code, 302)
        configured.refresh_from_db()
        configured.workflow_profile.refresh_from_db()
        self.assertEqual(configured.first_name, 'Updated')
        self.assertEqual(configured.last_name, 'Operator')
        self.assertTrue(configured.is_staff)
        self.assertEqual(configured.workflow_profile.role, WorkflowRoles.COUNTRY_EXECUTIVE)
        self.assertEqual(configured.workflow_profile.country, self.country)
        self.assertEqual(configured.workflow_profile.phone_number, '+966500000000')
        self.assertEqual(configured.workflow_profile.approval_role, '')

        # Password reset is a separate action and needs no profile fields.
        response = self.client.post(reverse('edit_user'), {
            'user_id': configured.pk,
            'new_password': 'UpdatedPassword!999',
            'confirm_password': 'UpdatedPassword!999',
            'reset_password': '1',
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Password reset successfully for configured_approver.')
        self.assertContains(response, 'edit-user-feedback success')
        self.assertContains(response, "const editUserToReopen = '%s'" % configured.pk)
        configured.refresh_from_db()
        configured.workflow_profile.refresh_from_db()
        self.assertTrue(configured.check_password('UpdatedPassword!999'))
        self.assertTrue(Client().login(
            username=configured.username,
            password='UpdatedPassword!999',
        ))
        self.assertEqual(configured.first_name, 'Updated')
        self.assertEqual(configured.workflow_profile.role, WorkflowRoles.COUNTRY_EXECUTIVE)

        response = self.client.post(reverse('edit_user'), {
            'user_id': configured.pk,
            'reset_password': '1',
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter a new password.')
        self.assertContains(response, 'edit-user-feedback error')
        configured.refresh_from_db()
        self.assertTrue(configured.check_password('UpdatedPassword!999'))

        response = self.client.post(reverse('edit_user'), {
            'user_id': configured.pk,
            'new_password': 'password',
            'confirm_password': 'password',
            'reset_password': '1',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['success'])
        self.assertIn('This password is too common.', response.json()['messages'])

        response = self.client.post(reverse('edit_user'), {
            'user_id': configured.pk,
            'new_password': 'AnotherUpdatedPassword!998',
            'confirm_password': 'AnotherUpdatedPassword!998',
            'reset_password': '1',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.assertEqual(
            response.json()['messages'],
            ['Password reset successfully for configured_approver.'],
        )
        configured.refresh_from_db()
        self.assertTrue(configured.check_password('AnotherUpdatedPassword!998'))

        # Test creating user via unified role choice 'approver_CAD'
        response_cad = self.client.post(reverse('admin_panel'), {
            'add_user': '1',
            'username': 'cad_approver_unified',
            'email': 'cad.approver@example.com',
            'password': 'CadApprover!234',
            'role': 'approver_CAD',
            'department': 'CAD Engineering',
        })
        self.assertEqual(response_cad.status_code, 200)
        cad_user = get_user_model().objects.get(username='cad_approver_unified')
        self.assertEqual(cad_user.workflow_profile.role, WorkflowRoles.APPROVER)
        self.assertEqual(cad_user.workflow_profile.approval_role, ApprovalRoles.CAD)

    def test_admin_password_reset_requires_confirmation_and_revokes_target_authentication(self):
        self.client.force_login(self.user)
        target = get_user_model().objects.create_user(
            username='reset_target', password='BeforeReset!234'
        )
        token = Token.objects.create(user=target)
        target_client = Client()
        self.assertTrue(target_client.login(username=target.username, password='BeforeReset!234'))
        target_session_key = target_client.session.session_key

        mismatch = self.client.post(reverse('edit_user'), {
            'user_id': target.pk,
            'new_password': 'AfterReset!234',
            'confirm_password': 'different',
            'reset_password': '1',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(mismatch.status_code, 400)
        target.refresh_from_db()
        self.assertTrue(target.check_password('BeforeReset!234'))

        response = self.client.post(reverse('edit_user'), {
            'user_id': target.pk,
            'new_password': 'AfterReset!234',
            'confirm_password': 'AfterReset!234',
            'reset_password': '1',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200)
        target.refresh_from_db()
        self.assertTrue(target.check_password('AfterReset!234'))
        self.assertFalse(Session.objects.filter(session_key=target_session_key).exists())
        self.assertFalse(Token.objects.filter(pk=token.pk).exists())

    def test_admin_photo_deletion_is_post_csrf_protected_and_does_not_edit_profile_fields(self):
        self.client.force_login(self.user)
        target = get_user_model().objects.create_user(username='photo_target', password='PhotoTarget!234')
        profile = target.workflow_profile
        profile.department = 'Keep this value'
        # Avoid external storage in this authorization test; the view must
        # safely tolerate a missing storage object during its cleanup step.
        profile.photo.name = 'profile_photos/target.png'
        profile.save(update_fields=['photo', 'department'])
        url = reverse('delete_user_photo', args=[target.pk])
        self.assertEqual(self.client.get(url).status_code, 405)

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(url).status_code, 403)
        csrf_client.get(reverse('admin_panel'))
        with patch('management.views.default_storage.delete'):
            response = csrf_client.post(url, HTTP_X_CSRFTOKEN=csrf_client.cookies['csrftoken'].value)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        profile.refresh_from_db()
        self.assertFalse(profile.photo)
        self.assertEqual(profile.department, 'Keep this value')

    def test_create_preparation_preserves_explicit_complaint_category(self):
        production_case_type = MasterSetting.objects.create(
            category='Production Complaint Type',
            name='Production Stitching',
        )
        complaint = Complaint(
            date='2026-07-14',
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            case_sub_category=production_case_type,
            status='Open',
            priority='Low',
            complaint_description='Explicit category must not be inferred from the defect type.',
            batch_order='EXPLICIT-CATEGORY',
        )

        prepare_complaint_for_create(complaint, self.user)

        self.assertEqual(complaint.complaint_type, ComplaintTypes.PRODUCTION)
        self.assertEqual(complaint.workflow_status, WorkflowStatuses.SUBMITTED)

    def test_complaint_list_handles_unconfigured_legacy_approver(self):
        complaint = Complaint.objects.create(
            date='2026-07-14',
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            workflow_status=WorkflowStatuses.CLOSED,
            status='Closed',
            priority='Low',
            complaint_description='Legacy approval without a linked user.',
            batch_order='LEGACY-APPROVER',
        )
        ComplaintApproval.objects.create(
            complaint=complaint,
            approval_round=1,
            approver_role=ApprovalRoles.PM,
            approver_user=None,
            status=DecisionStatuses.PENDING,
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse('complaint_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Not configured')
        self.assertNotContains(
            response,
            reverse('factory_review_complaint', args=[complaint.complaint_id]),
        )

    def test_complaint_journey_tracker_maps_and_renders_workflow_progress(self):
        complaint = Complaint.objects.create(
            date='2026-07-16',
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            workflow_status=WorkflowStatuses.PARTIALLY_APPROVED,
            status='Open',
            priority='Medium',
            complaint_description='Journey tracker regression complaint.',
            batch_order='JOURNEY-TRACKER',
        )
        ComplaintMedia.objects.create(
            complaint=complaint,
            file='https://media.example.com/journey-video.mp4',
        )

        steps = complaint_journey_steps(complaint)
        self.assertEqual([step['state'] for step in steps], [
            'completed', 'completed', 'current', 'pending', 'pending', 'pending', 'pending',
        ])

        complaint.workflow_status = WorkflowStatuses.REWORK_REQUIRED
        self.assertEqual(complaint_journey_steps(complaint)[2]['state'], 'attention')

        complaint.workflow_status = WorkflowStatuses.CLOSED
        self.assertTrue(all(
            step['state'] == 'completed'
            for step in complaint_journey_steps(complaint)
        ))

        complaint.workflow_status = WorkflowStatuses.PARTIALLY_APPROVED
        complaint.save(update_fields=['workflow_status'])
        self.client.force_login(self.user)
        response = self.client.get(reverse('complaint_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Complaint Journey')
        self.assertContains(response, 'Partially Approved')
        self.assertContains(response, 'journey-step current')
        self.assertContains(response, 'class="complaint-record-layout"')
        self.assertContains(response, 'class="complaint-record-details"')
        self.assertContains(response, 'class="complaint-media-pane"')
        self.assertContains(response, 'Product and source')
        self.assertContains(response, 'Factory response')
        self.assertContains(response, 'class="media-thumbnail complaint-video" preload="none"')
        self.assertContains(response, 'class="video-play-button"')
        self.assertContains(response, 'data-src="https://media.example.com/journey-video.mp4"')
        self.assertNotContains(response, '<source src="https://media.example.com/journey-video.mp4"')
        rendered = response.content.decode()
        self.assertLess(
            rendered.index('class="modal-journey-panel"'),
            rendered.index('class="complaint-record-layout"'),
        )

    def test_profile_admin_button_and_panel_follow_workflow_admin_permission(self):
        workflow_admin = self.create_workflow_user('workflow_admin', WorkflowRoles.ADMIN)
        self.client.force_login(workflow_admin)

        profile_response = self.client.get(reverse('profile_settings'))
        panel_response = self.client.get(reverse('admin_panel'))

        self.assertEqual(profile_response.status_code, 200)
        self.assertContains(profile_response, 'data-testid="open-admin-panel"')
        self.assertContains(profile_response, reverse('admin_panel'))
        self.assertEqual(panel_response.status_code, 200)
        self.assertContains(panel_response, 'Factory Complaint Registrar')

        create_response = self.client.post(reverse('admin_panel'), {
            'add_user': '1',
            'username': 'workflow_created_user',
            'email': 'workflow.created@example.com',
            'password': 'WorkflowCreated!234',
            'role': WorkflowRoles.FACTORY_VIEWER,
            'is_staff': 'on',
            'is_superuser': 'on',
        })
        self.assertEqual(create_response.status_code, 200)
        created_user = get_user_model().objects.get(username='workflow_created_user')
        self.assertFalse(created_user.is_staff)
        self.assertFalse(created_user.is_superuser)

        registrar_response = self.client.post(reverse('admin_panel'), {
            'add_user': '1',
            'username': 'workflow_created_registrar',
            'email': 'workflow.registrar@example.com',
            'password': 'WorkflowRegistrar!234',
            'role': WorkflowRoles.FACTORY_COMPLAINT_REGISTRAR,
            'can_receive_factory_assignments': 'on',
        })
        self.assertEqual(registrar_response.status_code, 200)
        registrar = get_user_model().objects.get(username='workflow_created_registrar')
        self.assertEqual(
            registrar.workflow_profile.role,
            WorkflowRoles.FACTORY_COMPLAINT_REGISTRAR,
        )
        self.assertFalse(registrar.workflow_profile.can_receive_factory_assignments)

        normal_user = self.create_workflow_user('factory_viewer', WorkflowRoles.FACTORY_VIEWER)
        self.client.force_login(normal_user)

        normal_profile_response = self.client.get(reverse('profile_settings'))
        normal_panel_response = self.client.get(reverse('admin_panel'))

        self.assertNotContains(normal_profile_response, 'data-testid="open-admin-panel"')
        self.assertEqual(normal_panel_response.status_code, 403)

    def test_profile_settings_save_and_pill_rendering(self):
        self.login()
        # GET profile page - should contain save icon button and not contain Back to Dashboard
        response = self.client.get(reverse('profile_settings'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'btn-icon-save')
        self.assertNotContains(response, 'Back to Dashboard')
        self.assertNotContains(response, 'id="flash-messages"')

        # POST profile update
        post_response = self.client.post(reverse('profile_settings'), {
            'update_profile': '1',
            'email': 'updated_admin@fabro.com',
            'first_name': 'Hadi',
            'last_name': 'Muhammed',
            'phone_number': '+971 50 123 4567',
        }, follow=True)
        self.assertEqual(post_response.status_code, 200)
        self.assertContains(post_response, 'save-status-pill')
        self.assertContains(post_response, 'Your profile details have been updated successfully.')
        self.assertNotContains(post_response, 'id="flash-messages"')
        self.user.workflow_profile.refresh_from_db()
        self.assertEqual(self.user.workflow_profile.phone_number, '+971 50 123 4567')
        self.assertContains(post_response, 'value="+971 50 123 4567"')

        clear_response = self.client.post(reverse('profile_settings'), {
            'update_profile': '1',
            'email': 'updated_admin@fabro.com',
            'first_name': 'Hadi',
            'last_name': 'Muhammed',
            'phone_number': '',
        }, follow=True)
        self.assertEqual(clear_response.status_code, 200)
        self.user.workflow_profile.refresh_from_db()
        self.assertEqual(self.user.workflow_profile.phone_number, '')

    def test_profile_photo_upload_and_reflection(self):
        self.login()
        image_buffer = BytesIO()
        Image.new('RGB', (2, 2), color='red').save(image_buffer, format='PNG')
        photo = SimpleUploadedFile(
            'avatar.png',
            image_buffer.getvalue(),
            content_type='image/png',
        )

        # Upload photo via profile update
        response = self.client.post(reverse('profile_settings'), {
            'update_profile': '1',
            'email': 'admin_photo@fabro.com',
            'first_name': 'Hadi',
            'last_name': 'Muhammed',
            'photo': photo,
        }, follow=True)
        self.assertEqual(response.status_code, 200)

        # Verify photo saved to profile
        self.user.workflow_profile.refresh_from_db()
        self.assertTrue(bool(self.user.workflow_profile.photo))
        photo_url = self.user.workflow_profile.photo.url

        # Verify photo and updated name reflected in base navbar and profile page
        dashboard_response = self.client.get(reverse('index'))
        self.assertContains(dashboard_response, photo_url)
        self.assertContains(dashboard_response, 'Hadi Muhammed')

        profile_response = self.client.get(reverse('profile_settings'))
        self.assertContains(profile_response, photo_url)
        self.assertContains(profile_response, 'Hadi Muhammed')

        # Verify photo reflected in chat users api
        chat_api_response = self.client.get(reverse('chat_users_api'))
        self.assertEqual(chat_api_response.status_code, 200)

    def test_profile_photo_rejects_non_image_content(self):
        self.login()
        fake_photo = SimpleUploadedFile(
            'avatar.png',
            b'<script>alert("not an image")</script>',
            content_type='image/png',
        )

        response = self.client.post(reverse('profile_settings'), {
            'update_profile': '1',
            'email': self.user.email,
            'photo': fake_photo,
        }, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Upload a valid image')
        self.user.workflow_profile.refresh_from_db()
        self.assertFalse(bool(self.user.workflow_profile.photo))

    def test_role_aware_navigation_and_creation_access(self):
        country_user = self.create_workflow_user(
            'role_country',
            WorkflowRoles.COUNTRY_EXECUTIVE,
        )
        country_user.workflow_profile.country = self.country
        country_user.workflow_profile.save(update_fields=['country'])
        self.client.force_login(country_user)

        country_dashboard = self.client.get(reverse('index'))
        self.assertContains(country_dashboard, 'Country Executive')
        self.assertContains(country_dashboard, reverse('add_complaint'))
        self.assertNotIn(
            f'href="{reverse("master_settings")}"',
            country_dashboard.content.decode(),
        )
        self.assertEqual(self.client.get(reverse('add_complaint')).status_code, 200)
        country_add_response = self.client.get(reverse('add_complaint'))
        self.assertNotIn(
            ComplaintTypes.LINE,
            country_add_response.context['allowed_complaint_types'],
        )
        self.assertNotContains(country_add_response, 'id="complaint-type-line"')

        # Country Executive can view vehicle details read-only
        car_details_response = self.client.get(reverse('car_details'))
        self.assertEqual(car_details_response.status_code, 200)
        self.assertFalse(car_details_response.context['can_manage_catalog'])

        viewer = self.create_workflow_user('role_viewer', WorkflowRoles.FACTORY_VIEWER)
        self.client.force_login(viewer)
        viewer_dashboard = self.client.get(reverse('index'))
        self.assertContains(viewer_dashboard, 'Factory Viewer')
        self.assertNotContains(viewer_dashboard, f'href="{reverse("add_complaint")}"')
        self.assertNotIn(
            f'href="{reverse("master_settings")}"',
            viewer_dashboard.content.decode(),
        )
        self.assertEqual(self.client.get(reverse('add_complaint')).status_code, 403)

        factory = self.create_workflow_user('role_factory', WorkflowRoles.FACTORY_EXECUTIVE)
        self.client.force_login(factory)
        self.assertContains(self.client.get(reverse('index')), f'href="{reverse("add_complaint")}"')
        self.assertEqual(self.client.get(reverse('add_complaint')).status_code, 200)

        approver = self.create_workflow_user(
            'role_approver',
            WorkflowRoles.APPROVER,
            ApprovalRoles.PM,
        )
        self.client.force_login(approver)
        approver_dashboard = self.client.get(reverse('index'))
        self.assertContains(approver_dashboard, 'Approver')
        self.assertContains(approver_dashboard, f'href="{reverse("approvals_list")}"')
        self.assertNotContains(approver_dashboard, f'href="{reverse("add_complaint")}"')
        self.assertEqual(self.client.get(reverse('add_complaint')).status_code, 403)

    def test_factory_complaint_registrar_creation_permissions_are_enforced(self):
        factory_type = MasterSetting.objects.create(
            category='Factory Complaint Type',
            name='Registrar Factory Issue',
        )
        factory_executor = self.create_workflow_user(
            'registrar_assignment_target',
            WorkflowRoles.FACTORY_EXECUTIVE,
        )
        registrar = self.create_workflow_user(
            'factory_complaint_registrar',
            WorkflowRoles.FACTORY_COMPLAINT_REGISTRAR,
        )

        self.client.force_login(registrar)
        add_page = self.client.get(reverse('add_complaint'))
        self.assertEqual(add_page.status_code, 200)
        self.assertEqual(
            add_page.context['allowed_complaint_types'],
            (ComplaintTypes.LINE,),
        )
        self.assertEqual(add_page.context['selected_complaint_type'], ComplaintTypes.LINE)
        self.assertContains(add_page, 'id="complaint-type-line"')
        self.assertNotContains(add_page, 'id="complaint-type-pattern"')
        self.assertNotContains(add_page, 'id="complaint-type-production"')
        self.assertNotContains(add_page, 'id="complaint-type-quality"')
        self.assertContains(add_page, '--complaint-type-dock-width: 280px;')

        forbidden_web = self.client.post(reverse('add_complaint'), {
            'complaint_type': ComplaintTypes.PATTERN,
            'case_sub_category': self.case_type.id,
            'priority': 'Medium',
            'complaint_description': 'Registrar forged pattern complaint',
            'batch_order': 'REGISTRAR-FORGED-WEB',
        })
        self.assertEqual(forbidden_web.status_code, 403)
        self.assertFalse(
            Complaint.objects.filter(batch_order='REGISTRAR-FORGED-WEB').exists()
        )

        valid_web = self.client.post(
            reverse('add_complaint'),
            self.valid_complaint_form_data(
                complaint_type=ComplaintTypes.LINE,
                case_sub_category=factory_type.id,
                priority='Medium',
                complaint_description='Registrar factory complaint',
                serial_no='SN-REG-1',
                batch_order='REGISTRAR-VALID-WEB',
            ),
        )
        self.assertEqual(valid_web.status_code, 302)
        complaint = Complaint.objects.get(batch_order='REGISTRAR-VALID-WEB')
        self.assertEqual(complaint.complaint_type, ComplaintTypes.LINE)
        self.assertEqual(complaint.created_by, registrar)
        self.assertEqual(complaint.country.name, 'India')
        self.assertEqual(complaint.assigned_factory_executive, factory_executor)

        token = Token.objects.create(user=registrar)
        valid_api = self.client.post(
            reverse('api_complaints_list_create'),
            data=json.dumps({
                'complaint_type': ComplaintTypes.LINE,
                'case_sub_category': factory_type.id,
                'priority': 'Medium',
                'complaint_description': 'Registrar factory API complaint',
                'serial_no': 'SN-REG-API-1',
                'batch_order': 'REGISTRAR-VALID-API',
            }),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Token {token.key}',
        )
        self.assertEqual(valid_api.status_code, 201)
        self.assertEqual(valid_api.json()['complaint_type'], ComplaintTypes.LINE)

        forbidden_api = self.client.post(
            reverse('api_complaints_list_create'),
            data=json.dumps({
                'complaint_type': ComplaintTypes.QUALITY,
                'priority': 'Medium',
                'complaint_description': 'Registrar forged API complaint',
                'batch_order': 'REGISTRAR-FORGED-API',
            }),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Token {token.key}',
        )
        self.assertEqual(forbidden_api.status_code, 403)
        self.assertFalse(
            Complaint.objects.filter(batch_order='REGISTRAR-FORGED-API').exists()
        )

    def test_factory_and_admin_complaint_type_docks_follow_role_policy(self):
        factory = self.create_workflow_user(
            'factory_creation_policy',
            WorkflowRoles.FACTORY_EXECUTIVE,
        )
        self.client.force_login(factory)
        factory_page = self.client.get(reverse('add_complaint'))
        self.assertEqual(
            factory_page.context['allowed_complaint_types'],
            (
                ComplaintTypes.PATTERN,
                ComplaintTypes.PRODUCTION,
                ComplaintTypes.QUALITY,
            ),
        )
        self.assertNotContains(factory_page, 'id="complaint-type-line"')
        self.assertContains(factory_page, '--complaint-type-dock-width: 760px;')

        factory_type = MasterSetting.objects.create(
            category='Factory Complaint Type',
            name='Forbidden Factory Type',
        )
        forbidden = self.client.post(reverse('add_complaint'), {
            'complaint_type': ComplaintTypes.LINE,
            'case_sub_category': factory_type.id,
            'priority': 'Medium',
            'complaint_description': 'Factory executive forged factory complaint',
            'batch_order': 'FACTORY-EXEC-FORGED-LINE',
        })
        self.assertEqual(forbidden.status_code, 403)

        token = Token.objects.create(user=factory)
        forbidden_api = self.client.post(
            reverse('api_complaints_list_create'),
            data=json.dumps({
                'complaint_type': ComplaintTypes.LINE,
                'case_sub_category': factory_type.id,
                'priority': 'Medium',
                'complaint_description': 'Factory executive forged API factory complaint',
                'batch_order': 'FACTORY-EXEC-FORGED-API-LINE',
            }),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Token {token.key}',
        )
        self.assertEqual(forbidden_api.status_code, 403)

        self.client.force_login(self.user)
        admin_page = self.client.get(reverse('add_complaint'))
        self.assertEqual(len(admin_page.context['allowed_complaint_types']), 4)
        self.assertContains(admin_page, 'id="complaint-type-line"')
        self.assertContains(admin_page, '--complaint-type-dock-width: 980px;')

    def test_factory_complaint_registrar_keeps_normal_complaint_visibility(self):
        registrar = self.create_workflow_user(
            'registrar_visibility',
            WorkflowRoles.FACTORY_COMPLAINT_REGISTRAR,
        )
        pattern = Complaint.objects.create(
            date='2026-09-01',
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            complaint_description='Visible pattern to registrar',
            batch_order='REGISTRAR-VISIBLE-PATTERN',
        )
        factory = Complaint.objects.create(
            date='2026-09-01',
            country=self.country,
            complaint_type=ComplaintTypes.LINE,
            complaint_description='Visible factory to registrar',
            batch_order='REGISTRAR-VISIBLE-FACTORY',
        )

        visible_ids = set(
            visible_complaints_for_user(registrar).values_list('complaint_id', flat=True)
        )
        self.assertEqual(visible_ids, {pattern.complaint_id, factory.complaint_id})

    def test_freelance_3d_designer_permissions_and_workflow(self):
        freelancer = self.create_workflow_user(
            'designer_freelancer',
            WorkflowRoles.FREELANCE_3D_DESIGNER,
        )
        self.client.force_login(freelancer)

        # 1. Car details page is accessible
        response = self.client.get(reverse('car_details'))
        self.assertEqual(response.status_code, 200)

        # 2. Approvals opens only the designer workspace
        approvals_response = self.client.get(reverse('approvals_list'))
        self.assertEqual(approvals_response.status_code, 200)
        self.assertEqual(approvals_response.context['workspace_stage'], 'designer')

        # 3. Cannot add complaints (forbidden)
        self.assertEqual(self.client.get(reverse('add_complaint')).status_code, 403)

        # 4. Feature denials return explicit 403 responses.
        self.assertEqual(self.client.get(reverse('admin_panel')).status_code, 403)
        self.assertEqual(self.client.get(reverse('master_settings')).status_code, 403)

        # 5. Visible complaints scoped to Pattern complaints only
        pattern_complaint = Complaint.objects.create(
            date='2026-09-01',
            country=self.country,
            complaint_type=ComplaintTypes.PATTERN,
            complaint_description='Visible pattern to 3d designer',
            batch_order='DESIGNER-VISIBLE-PATTERN',
        )
        production_complaint = Complaint.objects.create(
            date='2026-09-01',
            country=self.country,
            complaint_type=ComplaintTypes.PRODUCTION,
            complaint_description='Hidden production to 3d designer',
            batch_order='DESIGNER-HIDDEN-PROD',
        )
        visible_ids = set(
            visible_complaints_for_user(freelancer).values_list('complaint_id', flat=True)
        )
        self.assertIn(pattern_complaint.complaint_id, visible_ids)
        self.assertNotIn(production_complaint.complaint_id, visible_ids)
        assigned_approval = ComplaintApproval.objects.create(
            complaint=pattern_complaint,
            approver_role=ApprovalRoles.PM,
            approver_user=freelancer,
        )
        self.assertEqual(
            self.client.get(reverse('approval_review', args=[assigned_approval.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse('approval_review', args=[assigned_approval.pk]), {
                'decision': DecisionStatuses.APPROVED,
            }).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse('quick_approval_decision_api', args=[assigned_approval.pk]), {
                'decision': DecisionStatuses.APPROVED,
            }).status_code,
            403,
        )

        # 6. Can create design folder and upload design assets
        create_folder_res = self.client.post(reverse('create_design_folder_api'), {
            'name': 'Test 3D Folder',
            'vehicle_id': self.year.id,
        })
        self.assertEqual(create_folder_res.status_code, 200)

        # 7. Dashboard, complaints list, and add_sku redirect to car_details
        self.assertRedirects(self.client.get(reverse('index')), reverse('car_details'))
        self.assertRedirects(self.client.get(reverse('complaint_list')), reverse('car_details'))
        self.assertRedirects(self.client.get(reverse('add_sku')), reverse('car_details'))

        # 8. Chat view is accessible
        chat_res = self.client.get(reverse('chat_view'))
        self.assertEqual(chat_res.status_code, 200)

        # 9. Navbar has only Patterns and Chat for freelance designer
        car_details_res = self.client.get(reverse('car_details'))
        self.assertTrue(car_details_res.context['is_designer_freelancer'])
        self.assertTrue(car_details_res.context['can_manage_design_assets'])
        car_html = car_details_res.content.decode('utf-8')
        self.assertIn('actionBtnDesign', car_html)
        self.assertNotIn('id="actionBtnAddComplaint"', car_html)

    def test_pattern_row_selection_behavior(self):
        self.login()
        res = self.client.get(reverse('car_details'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')
        self.assertIn('selectPatternRow', html)
        self.assertNotIn('openPatternRow', html)
        self.assertIn('Select vehicle', html)
        self.assertNotIn('Open design options for', html)

    def test_pattern_logs_api_with_logs(self):
        self.login()
        log = PatternEditLog.objects.create(
            year_range=self.year,
            pattern_serial=self.year.serial_number or f"S{self.year.id:04d}",
            user=self.user,
            action="updated",
            summary="Updated fitting confirmation",
            details={"fitting_confirmation": {"old": "Pending", "new": "Confirmed"}}
        )
        url = reverse('pattern_logs_api', kwargs={'year_range_id': self.year.id})
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data.get('status'), 'success')
        self.assertTrue(data.get('success'))
        self.assertEqual(len(data.get('logs', [])), 1)
        log_entry = data['logs'][0]
        self.assertEqual(log_entry['id'], log.id)
        self.assertEqual(log_entry['action'], 'updated')
        self.assertEqual(log_entry['summary'], 'Updated fitting confirmation')
        self.assertEqual(log_entry['description'], 'Updated fitting confirmation')
        self.assertIn('fitting_confirmation', log_entry['details'])

    def test_pattern_logs_api_empty_logs(self):
        self.login()
        url = reverse('pattern_logs_api', kwargs={'year_range_id': self.year.id})
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data.get('status'), 'success')
        self.assertTrue(data.get('success'))
        self.assertEqual(data.get('logs'), [])

    def test_pattern_logs_api_unauthenticated(self):
        url = reverse('pattern_logs_api', kwargs={'year_range_id': self.year.id})
        res = self.client.get(url)
        self.assertEqual(res.status_code, 302)

    def test_pattern_selection_and_audit_ui_elements(self):
        self.login()
        res = self.client.get(reverse('car_details'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')
        # Audit log UI components
        self.assertIn('patternLogPopover', html)
        self.assertIn('openPatternLogPopover', html)
        self.assertIn('No change history recorded yet for this vehicle pattern.', html)
        self.assertIn('actionBtnLog', html)
        # Multi-selection UI components
        self.assertIn('patternSelectAll', html)
        self.assertIn('pattern-row-select', html)
        self.assertIn('deleteMultiBadge', html)
        self.assertIn('patternActionsToggleBtn', html)
        self.assertIn('patternActionsDrawer', html)

    def test_admin_can_create_and_edit_freelance_3d_designer_user(self):
        admin_user = self.create_workflow_user('admin_tester', WorkflowRoles.ADMIN)
        self.client.force_login(admin_user)

        # 1. Admin creates a user with role freelance_3d_designer
        response = self.client.post(reverse('admin_panel'), {
            'add_user': '1',
            'username': 'new_3d_freelancer',
            'password': 'FreelancerPass!123',
            'first_name': 'Freelance',
            'last_name': 'Designer',
            'email': 'freelance3d@example.com',
            'role': WorkflowRoles.FREELANCE_3D_DESIGNER,
        }, follow=True)
        self.assertEqual(response.status_code, 200)

        created_user = get_user_model().objects.get(username='new_3d_freelancer')
        self.assertEqual(created_user.workflow_profile.role, WorkflowRoles.FREELANCE_3D_DESIGNER)
        self.assertEqual(created_user.workflow_profile.country.name.lower(), 'india')

        # 2. Admin panel user list displays freelance_3d_designer in faceted filter counts
        panel_res = self.client.get(reverse('admin_panel') + '?section=users')
        self.assertEqual(panel_res.status_code, 200)
        self.assertContains(panel_res, 'data-filter-val="freelance_3d_designer"')
        self.assertContains(panel_res, '3D Designer Freelancer')



    def test_workflow_admin_can_manage_catalog_and_master_without_superuser_flag(self):
        workflow_admin = self.create_workflow_user('catalog_admin', WorkflowRoles.ADMIN)
        self.assertFalse(workflow_admin.is_staff)
        self.assertFalse(workflow_admin.is_superuser)
        self.client.force_login(workflow_admin)

        dashboard = self.client.get(reverse('index'))
        self.assertContains(dashboard, reverse('master_settings'))
        self.assertEqual(self.client.get(reverse('master_settings')).status_code, 200)
        self.assertEqual(self.client.get(reverse('car_details')).status_code, 200)

        response = self.client.post(reverse('api_skus_list_create'), {
            'code': 'ROLE-ADMIN-SKU',
            'description': 'Created by workflow administrator',
            'region': self.region.pk,
        }, content_type='application/json')
        self.assertEqual(response.status_code, 201)
        self.assertTrue(SKU.objects.filter(code='ROLE-ADMIN-SKU').exists())

    def test_session_termination_requires_post_and_csrf_protected_forms(self):
        self.client.force_login(self.user)
        other_client = self.client_class()
        other_client.force_login(self.user)
        session = Session.objects.get(session_key=self.client.session.session_key)

        single_get = self.client.get(reverse('terminate_session', args=[session.session_key]))
        all_get = self.client.get(reverse('terminate_all_sessions'))
        panel = self.client.get(reverse('admin_panel'))

        self.assertEqual(single_get.status_code, 405)
        self.assertEqual(all_get.status_code, 405)
        self.assertContains(panel, 'method="post"')
        self.assertContains(panel, reverse('terminate_all_sessions'))
        self.assertContains(
            panel,
            reverse('terminate_session', args=[other_client.session.session_key]),
        )

        response = self.client.post(reverse('terminate_all_sessions'), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Only your current session remains active.')
        self.assertContains(response, 'class="erp-toast-close"')
        self.assertContains(response, 'onclick="dismissErpToast(this)"')

    def test_dashboard_split_layout_for_approvers_and_admins(self):
        # 1. Non-approver/non-admin user (e.g. country executive) sees only single card
        country_user = self.create_workflow_user("country_user_dash", WorkflowRoles.COUNTRY_EXECUTIVE)
        UserProfile.objects.filter(user=country_user).update(country=self.country)
        self.client.force_login(country_user)
        res_country = self.client.get(reverse('index'))
        self.assertEqual(res_country.status_code, 200)
        self.assertFalse(res_country.context['is_approver_or_admin'])
        self.assertNotContains(res_country, '<div class="dashboard-split-column">')
        self.assertNotContains(res_country, 'Pending Approvals')

        # 2. Approver user with pending ticket sees split column with pending approvals table
        approver_user = self.create_workflow_user(
            "cad_approver_dash",
            WorkflowRoles.APPROVER,
            approval_role=ApprovalRoles.CAD,
        )
        complaint = Complaint.objects.create(
            complaint_type=ComplaintTypes.PATTERN,
            channel=self.channel,
            country=self.country,
            person=self.person,
            brand=self.brand,
            model=self.model,
            sub_model=self.sub_model,
            year=self.year,
            sku=self.sku,
            series=self.series,
            material=self.material,
            case_sub_category=self.case_type,
            status="Open",
            workflow_status=WorkflowStatuses.AWAITING_APPROVAL,
            priority="Medium",
            factory_priority="medium",
        )
        approval = ComplaintApproval.objects.create(
            complaint=complaint,
            approval_round=1,
            review_stage=ApprovalStages.INITIAL,
            approver_role=ApprovalRoles.CAD,
            approver_user=approver_user,
            status=DecisionStatuses.PENDING,
        )

        self.client.force_login(approver_user)
        res_approver = self.client.get(reverse('index'))
        self.assertEqual(res_approver.status_code, 200)
        self.assertTrue(res_approver.context['is_approver_or_admin'])
        self.assertContains(res_approver, '<div class="dashboard-split-column">')
        self.assertContains(res_approver, 'Pending Approvals')
        self.assertContains(res_approver, complaint.complaint_id)
        self.assertContains(res_approver, reverse('approval_review', args=[approval.id]))

        # 3. Admin user sees split column with all pending tickets
        admin_user = self.create_workflow_user("admin_user_dash", WorkflowRoles.ADMIN)
        self.client.force_login(admin_user)
        res_admin = self.client.get(reverse('index'))
        self.assertEqual(res_admin.status_code, 200)
        self.assertTrue(res_admin.context['is_approver_or_admin'])
        self.assertContains(res_admin, '<div class="dashboard-split-column">')
        self.assertContains(res_admin, 'Pending Approvals')
        self.assertContains(res_admin, complaint.complaint_id)


@override_settings(
    USE_S3_STORAGE=True,
    S3_BUCKET_NAME='fabro-craft',
    S3_REGION='garage',
    S3_ENDPOINT_URL='http://fabro-garage:3900',
    S3_PUBLIC_ENDPOINT_URL='https://storage.example.com',
    S3_ACCESS_KEY_ID='test-access-key',
    S3_SECRET_ACCESS_KEY='test-secret-key',
)
class DirectComplaintMediaUploadTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username='direct_upload_admin',
            email='direct@example.com',
            password='DirectUpload!234',
        )
        self.other_user = User.objects.create_superuser(
            username='other_direct_upload_admin',
            email='other-direct@example.com',
            password='DirectUpload!234',
        )
        self.viewer = User.objects.create_user(
            username='direct_upload_viewer',
            password='DirectUpload!234',
        )
        UserProfile.objects.filter(user=self.viewer).update(role=WorkflowRoles.FACTORY_VIEWER)
        self.case_type = MasterSetting.objects.create(
            category='Pattern Complaint Type',
            name='Direct upload type',
        )
        self.channel, _ = MasterSetting.objects.get_or_create(category='Channel', name='Direct Channel')
        self.series, _ = MasterSetting.objects.get_or_create(category='Series', name='Direct Series')
        self.material, _ = MasterSetting.objects.get_or_create(category='Material', name='Direct Material')
        self.region, _ = MasterSetting.objects.get_or_create(category='Region', name='Direct Region')
        self.sku = SKU.objects.create(code='DIRECT-SKU', description='Direct SKU', region=self.region)
        self.brand = Brand.objects.create(name='DIRECT BRAND')
        self.model = Model.objects.create(brand=self.brand, name='DIRECT MODEL')
        self.sub_model = SubModel.objects.create(model=self.model, name='DIRECT SUB')
        self.year = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2024,
            year_end=2026,
            number_of_seats=5,
            number_of_doors=4,
            layout_code='DIRECT-LAYOUT',
        )

    def complaint_payload(self, **overrides):
        payload = {
            'complaint_type': ComplaintTypes.PATTERN,
            'status': 'Open',
            'priority': 'Medium',
            'channel': self.channel.id,
            'case_sub_category': self.case_type.id,
            'series': self.series.id,
            'material': self.material.id,
            'sku': self.sku.id,
            'brand': self.brand.id,
            'model': self.model.id,
            'sub_model': self.sub_model.id,
            'year': self.year.id,
            'serial_no': 'SN-DIRECT-1',
            'complaint_description': 'Direct upload complaint',
            'batch_order': 'DIRECT-UPLOAD',
        }
        payload.update(overrides)
        return payload

    def create_complaint(self, description='Editable direct complaint'):
        return Complaint.objects.create(
            complaint_type=ComplaintTypes.PATTERN,
            status='Open',
            priority='Medium',
            complaint_description=description,
            batch_order='DIRECT-EDIT',
            case_sub_category=self.case_type,
            created_by=self.user,
        )

    def create_pending_upload(self, user=None, complaint=None, *, size=12, content_type='image/png'):
        user = user or self.user
        batch = create_upload_batch(user, complaint=complaint)
        upload = ComplaintMediaUpload.objects.create(
            batch=batch,
            storage_path=(
                f'complaint_media/uploads/user_{user.pk}/{batch.id}/'
                f'00000000-0000-0000-0000-000000000001/test.png'
            ),
            original_name='test.png',
            expected_size=size,
            expected_content_type=content_type,
        )
        # The verifier requires the upload UUID to be embedded in the path.
        upload.storage_path = upload.storage_path.replace(
            '00000000-0000-0000-0000-000000000001',
            str(upload.id),
        )
        upload.save(update_fields=['storage_path'])
        return batch, upload

    def object_info(self, size=12, content_type='image/png'):
        return {'size': size, 'contentType': content_type}

    def test_signed_upload_endpoint_requires_authentication(self):
        response = self.client.post(
            reverse('complaint_media_signed_upload'),
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    @override_settings(S3_SECRET_ACCESS_KEY='server-only-secret-value')
    def test_secret_access_key_is_never_rendered_in_complaint_form(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('add_complaint'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'server-only-secret-value')
        self.assertContains(response, 'data-direct-media-uploads="true"')

    def test_viewer_cannot_request_signed_upload(self):
        batch = create_upload_batch(self.viewer)
        self.client.force_login(self.viewer)
        response = self.client.post(
            reverse('complaint_media_signed_upload'),
            data=json.dumps({
                'batch_id': str(batch.id),
                'filename': 'photo.png',
                'size': 10,
                'content_type': 'image/png',
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(batch.uploads.exists())

    @patch('management.services.media_uploads.create_signed_upload_url')
    def test_valid_signed_upload_is_verified_and_attached(self, create_url):
        create_url.return_value = 'https://storage.example.com/fabro-craft/complaint_media/uploads/test.png?token=test'
        batch = create_upload_batch(self.user)
        self.client.force_login(self.user)
        sign_response = self.client.post(
            reverse('complaint_media_signed_upload'),
            data=json.dumps({
                'batch_id': str(batch.id),
                'filename': 'photo.png',
                'size': 12,
                'content_type': 'image/png',
            }),
            content_type='application/json',
        )
        self.assertEqual(sign_response.status_code, 200)
        upload = ComplaintMediaUpload.objects.get(id=sign_response.json()['upload_id'])
        self.assertTrue(upload.storage_path.startswith(f'complaint_media/uploads/user_{self.user.pk}/'))

        with patch('management.services.media_uploads.get_object_info', return_value=self.object_info()):
            response = self.client.post(reverse('add_complaint'), {
                **self.complaint_payload(),
                'media_upload_batch': str(batch.id),
                'media_upload_ids': [str(upload.id)],
            })
        self.assertEqual(response.status_code, 302)
        complaint = Complaint.objects.get(batch_order='DIRECT-UPLOAD')
        self.assertEqual(complaint.media_files.count(), 1)
        upload.refresh_from_db()
        self.assertEqual(upload.status, ComplaintMediaUpload.Status.ATTACHED)
        self.assertEqual(upload.complaint, complaint)

    @patch('management.services.media_uploads.create_signed_upload_url')
    def test_oversized_and_unsupported_files_are_rejected_before_signing(self, create_url):
        batch = create_upload_batch(self.user)
        self.client.force_login(self.user)
        requests = [
            {'filename': 'large.mp4', 'size': (100 * 1024 * 1024) + 1, 'content_type': 'video/mp4'},
            {'filename': 'document.pdf', 'size': 100, 'content_type': 'application/pdf'},
            {'filename': 'fake.png', 'size': 100, 'content_type': 'video/mp4'},
        ]
        for item in requests:
            response = self.client.post(
                reverse('complaint_media_signed_upload'),
                data=json.dumps({'batch_id': str(batch.id), **item}),
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 400)
        create_url.assert_not_called()
        self.assertFalse(batch.uploads.exists())

    @patch('management.services.media_uploads.delete_objects')
    @patch('management.services.media_uploads.get_object_info')
    def test_tampered_storage_path_is_rejected_and_cleaned(self, object_info, delete_objects_mock):
        batch, upload = self.create_pending_upload()
        upload.storage_path = f'complaint_media/uploads/user_{self.other_user.pk}/stolen.png'
        upload.save(update_fields=['storage_path'])
        self.client.force_login(self.user)
        response = self.client.post(reverse('add_complaint'), {
            **self.complaint_payload(),
            'media_upload_batch': str(batch.id),
            'media_upload_ids': [str(upload.id)],
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Complaint.objects.filter(batch_order='DIRECT-UPLOAD').exists())
        object_info.assert_not_called()
        delete_objects_mock.assert_called_once()

    @patch('management.services.media_uploads.delete_objects')
    def test_foreign_upload_id_cannot_be_attached(self, delete_objects_mock):
        own_batch = create_upload_batch(self.other_user)
        _, foreign_upload = self.create_pending_upload(user=self.user)
        self.client.force_login(self.other_user)
        response = self.client.post(reverse('add_complaint'), {
            **self.complaint_payload(),
            'media_upload_batch': str(own_batch.id),
            'media_upload_ids': [str(foreign_upload.id)],
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Complaint.objects.filter(batch_order='DIRECT-UPLOAD').exists())
        # Cleanup is ownership-scoped, so it must not delete the other user's object.
        delete_objects_mock.assert_not_called()

    @patch('management.services.media_uploads.delete_objects')
    @patch('management.services.media_uploads.get_object_info')
    def test_missing_object_and_mime_mismatch_are_rejected(self, object_info, delete_objects_mock):
        self.client.force_login(self.user)
        for side_effect in (
            S3StorageError('missing'),
            self.object_info(content_type='video/mp4'),
        ):
            batch, upload = self.create_pending_upload()
            object_info.side_effect = side_effect if isinstance(side_effect, Exception) else None
            object_info.return_value = side_effect if isinstance(side_effect, dict) else None
            response = self.client.post(reverse('add_complaint'), {
                **self.complaint_payload(batch_order=f'DIRECT-{upload.id}'),
                'media_upload_batch': str(batch.id),
                'media_upload_ids': [str(upload.id)],
            })
            self.assertEqual(response.status_code, 200)
            upload.refresh_from_db()
            self.assertEqual(upload.status, ComplaintMediaUpload.Status.REJECTED)
        self.assertEqual(delete_objects_mock.call_count, 2)

    @patch('management.services.media_uploads.create_signed_upload_url')
    def test_ten_file_limit_counts_existing_media_and_planned_removals(self, create_url):
        create_url.return_value = 'https://storage.example.com/signed'
        complaint = self.create_complaint()
        for index in range(10):
            ComplaintMedia.objects.create(complaint=complaint, file=f'complaint_media/{index}.png')
        batch = create_upload_batch(self.user, complaint=complaint)
        self.client.force_login(self.user)
        payload = {
            'batch_id': str(batch.id),
            'filename': 'new.png',
            'size': 12,
            'content_type': 'image/png',
        }
        blocked = self.client.post(
            reverse('complaint_media_signed_upload'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        self.assertEqual(blocked.status_code, 400)

        removable_id = complaint.media_files.first().id
        allowed = self.client.post(
            reverse('complaint_media_signed_upload'),
            data=json.dumps({**payload, 'delete_media_ids': [removable_id]}),
            content_type='application/json',
        )
        self.assertEqual(allowed.status_code, 200)

    @patch('management.signals.default_storage.delete')
    @patch('management.services.media_uploads.get_object_info')
    def test_edit_preserves_unselected_media_and_removes_only_selected(
        self,
        object_info,
        storage_delete,
    ):
        object_info.return_value = self.object_info()
        complaint = self.create_complaint()
        kept = ComplaintMedia.objects.create(complaint=complaint, file='complaint_media/kept.png')
        removed = ComplaintMedia.objects.create(complaint=complaint, file='complaint_media/removed.png')
        batch, upload = self.create_pending_upload(complaint=complaint)
        self.client.force_login(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('edit_complaint', args=[complaint.pk]), {
                **self.complaint_payload(
                    status='Open',
                    priority='High',
                    complaint_description='Edited direct complaint',
                    batch_order='DIRECT-EDIT',
                ),
                'delete_media': [removed.id],
                'media_upload_batch': str(batch.id),
                'media_upload_ids': [str(upload.id)],
            })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ComplaintMedia.objects.filter(pk=kept.pk).exists())
        self.assertFalse(ComplaintMedia.objects.filter(pk=removed.pk).exists())
        self.assertEqual(complaint.media_files.count(), 2)
        storage_delete.assert_called_once_with('complaint_media/removed.png')

    @patch('management.services.media_uploads.delete_objects')
    @patch('management.services.media_uploads.get_object_info')
    @patch('management.views.initialize_created_complaint')
    def test_uploaded_object_is_deleted_when_complaint_save_fails(
        self,
        initialize_complaint,
        object_info,
        delete_objects_mock,
    ):
        initialize_complaint.side_effect = RuntimeError('forced save failure')
        object_info.return_value = self.object_info()
        batch, upload = self.create_pending_upload()
        self.client.force_login(self.user)
        response = self.client.post(reverse('add_complaint'), {
            **self.complaint_payload(),
            'media_upload_batch': str(batch.id),
            'media_upload_ids': [str(upload.id)],
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Complaint.objects.filter(batch_order='DIRECT-UPLOAD').exists())
        delete_objects_mock.assert_called_once_with([upload.storage_path])

    @patch('management.services.media_uploads.delete_objects')
    def test_cleanup_command_deletes_expired_unattached_objects(self, delete_objects_mock):
        batch, upload = self.create_pending_upload()
        batch.expires_at = timezone.now() - timedelta(minutes=1)
        batch.save(update_fields=['expires_at'])
        output = StringIO()
        call_command('cleanup_abandoned_media_uploads', stdout=output)
        upload.refresh_from_db()
        self.assertEqual(upload.status, ComplaintMediaUpload.Status.REJECTED)
        delete_objects_mock.assert_called_once_with([upload.storage_path])
        self.assertIn('Cleaned 1 abandoned media upload', output.getvalue())

    @override_settings(USE_S3_STORAGE=False)
    def test_local_fallback_keeps_multipart_upload_path(self):
        self.client.force_login(self.user)
        upload = SimpleUploadedFile('local.png', b'local-image', content_type='image/png')
        response = self.client.post(reverse('add_complaint'), {
            **self.complaint_payload(batch_order='LOCAL-FALLBACK'),
            'media_files': [upload],
        })
        self.assertEqual(response.status_code, 302)
        complaint = Complaint.objects.get(batch_order='LOCAL-FALLBACK')
        self.assertEqual(complaint.media_files.count(), 1)
        self.assertTrue(complaint.media_files.first().file.startswith('complaint_media/'))


class S3StorageBackendAndServiceTests(TestCase):
    def setUp(self):
        from management.storage_backends import S3Storage
        self.storage = S3Storage()

    @patch('management.storage_backends.upload_content')
    def test_s3_storage_save_calls_upload_content(self, mock_upload):
        content = SimpleUploadedFile('brand_logo.png', b'fake-logo-content', content_type='image/png')
        result = self.storage._save('logos/brand_logo.png', content)
        self.assertEqual(result, 'logos/brand_logo.png')
        mock_upload.assert_called_once_with('logos/brand_logo.png', b'fake-logo-content', 'image/png')

    @patch('management.storage_backends.delete_objects')
    def test_s3_storage_delete_calls_delete_objects(self, mock_delete):
        self.storage.delete('logos/old_logo.png')
        mock_delete.assert_called_once_with(['logos/old_logo.png'])

    @patch('management.storage_backends.get_object_info')
    def test_s3_storage_exists(self, mock_info):
        mock_info.return_value = {'size': 1234}
        self.assertTrue(self.storage.exists('logos/test.png'))

        mock_info.side_effect = S3StorageError('Object not found')
        self.assertFalse(self.storage.exists('logos/nonexistent.png'))

    @patch('management.storage_backends.get_object_info')
    def test_s3_storage_size(self, mock_info):
        mock_info.return_value = {'size': 54321}
        self.assertEqual(self.storage.size('logos/test.png'), 54321)

    @patch('management.storage_backends.create_signed_download_url')
    def test_s3_storage_url(self, mock_url):
        mock_url.return_value = 'https://storage.example.com/signed-download'
        self.assertEqual(self.storage.url('logos/test.png'), 'https://storage.example.com/signed-download')
        mock_url.assert_called_once_with('logos/test.png')

    @patch('management.services.s3_storage.get_s3_client')
    def test_create_signed_upload_url_uses_public_client(self, mock_get_client):
        from management.services.s3_storage import create_signed_upload_url
        client_mock = mock_get_client.return_value
        client_mock.generate_presigned_url.return_value = 'https://storage.example.com/presigned'

        url = create_signed_upload_url('path/to/file.png', content_type='image/png')
        self.assertEqual(url, 'https://storage.example.com/presigned')
        mock_get_client.assert_called_once_with(public=True)
        client_mock.generate_presigned_url.assert_called_once()
        call_kwargs = client_mock.generate_presigned_url.call_args[1]
        self.assertEqual(call_kwargs['ClientMethod'], 'put_object')
        self.assertEqual(call_kwargs['HttpMethod'], 'PUT')
        self.assertEqual(call_kwargs['Params']['ContentType'], 'image/png')
        self.assertEqual(call_kwargs['Params']['Key'], 'path/to/file.png')

    @patch('management.services.s3_storage.get_s3_client')
    def test_read_only_credentials_raise_s3_storage_error(self, mock_get_client):
        from botocore.exceptions import ClientError
        from management.services.s3_storage import upload_content, delete_objects

        client_mock = mock_get_client.return_value
        client_mock.put_object.side_effect = ClientError(
            {'Error': {'Code': 'AccessDenied', 'Message': 'Access Denied'}},
            'PutObject',
        )
        with self.assertRaises(S3StorageError) as cm:
            upload_content('test.png', b'data')
        self.assertIn('AccessDenied', str(cm.exception))

        client_mock.delete_object.side_effect = ClientError(
            {'Error': {'Code': 'AccessDenied', 'Message': 'Access Denied'}},
            'DeleteObjects',
        )
        with self.assertRaises(S3StorageError) as cm2:
            delete_objects(['test.png'])
        self.assertIn('AccessDenied', str(cm2.exception))


class ChatSystemTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.sender = User.objects.create_user(username='chat_sender', password='password123')
        self.recipient = User.objects.create_user(username='chat_recipient', password='password123')
        self.complaint = Complaint.objects.create(
            complaint_id='PAT-26089999',
            date='2026-08-23',
            complaint_type='pattern',
            status='Open',
            priority='High',
            complaint_description='Chat test complaint'
        )

    def test_chat_page_and_send_message_api(self):
        self.client.force_login(self.sender)
        response = self.client.get(reverse('chat_view'))
        self.assertEqual(response.status_code, 200)

        # Send message via API
        send_response = self.client.post(reverse('chat_send_api'), {
            'recipient_id': self.recipient.id,
            'message': 'Hello there regarding PAT-26089999',
            'complaint_id': self.complaint.complaint_id,
        })
        self.assertEqual(send_response.status_code, 200)
        self.assertTrue(ChatMessage.objects.filter(sender=self.sender, recipient=self.recipient).exists())

        # Check messages API
        msg_response = self.client.get(reverse('chat_messages_api', args=[self.recipient.id]))
        self.assertEqual(msg_response.status_code, 200)
        json_data = msg_response.json()
        self.assertEqual(json_data['status'], 'ok')
        self.assertEqual(len(json_data['messages']), 1)
        self.assertEqual(json_data['messages'][0]['complaint_id'], 'PAT-26089999')

    def test_unread_messages_sorted_to_top_by_latest(self):
        User = get_user_model()
        user_a = User.objects.create_user(username='alpha_user', password='password123')
        user_b = User.objects.create_user(username='beta_user', password='password123')
        user_c = User.objects.create_user(username='gamma_user', password='password123')

        # User B sends message to sender first
        msg1 = ChatMessage.objects.create(
            sender=user_b,
            recipient=self.sender,
            message='Older unread from Beta',
            is_read=False,
        )

        # User A sends message to sender later (latest unread)
        msg2 = ChatMessage.objects.create(
            sender=user_a,
            recipient=self.sender,
            message='Latest unread from Alpha',
            is_read=False,
        )

        # User C has read messages
        msg3 = ChatMessage.objects.create(
            sender=user_c,
            recipient=self.sender,
            message='Read message from Gamma',
            is_read=True,
        )

        self.client.force_login(self.sender)
        api_res = self.client.get(reverse('chat_users_api'))
        self.assertEqual(api_res.status_code, 200)
        users = api_res.json()['users']

        # Alpha should be first (latest unread), then Beta (older unread), then Gamma (read), then recipient (no msg)
        usernames = [u['username'] for u in users]
        self.assertEqual(usernames[0], 'alpha_user')
        self.assertEqual(usernames[1], 'beta_user')
        self.assertEqual(usernames[2], 'gamma_user')
        self.assertEqual(users[0]['unread_count'], 1)
        self.assertEqual(users[1]['unread_count'], 1)
        self.assertEqual(users[2]['unread_count'], 0)

    def test_chat_user_sorting_uses_a_bounded_query_count(self):
        User = get_user_model()
        extra_user = User.objects.create_user(username='query_count_user', password='password123')
        ChatMessage.objects.create(
            sender=extra_user,
            recipient=self.sender,
            message='Unread query-count message',
        )

        with self.assertNumQueries(2):
            users_data = get_sorted_chat_users(self.sender)

        self.assertEqual(users_data[0]['user'], extra_user)
        self.assertEqual(users_data[0]['unread_count'], 1)

    def test_chat_rejects_unavailable_complaint_context_and_oversized_messages(self):
        UserProfile.objects.filter(user=self.sender).update(
            role=WorkflowRoles.FACTORY_EXECUTIVE,
        )
        other_factory = get_user_model().objects.create_user(
            username='chat_other_factory',
            password='password123',
        )
        self.complaint.assigned_factory_executive = other_factory
        self.complaint.save(update_fields=['assigned_factory_executive'])
        self.client.force_login(self.sender)

        hidden_context = self.client.post(reverse('chat_send_api'), {
            'recipient_id': self.recipient.id,
            'message': 'Attempt to link hidden complaint',
            'complaint_id': self.complaint.complaint_id,
        })
        self.assertEqual(hidden_context.status_code, 404)
        self.assertFalse(ChatMessage.objects.filter(message='Attempt to link hidden complaint').exists())

        oversized = self.client.post(reverse('chat_send_api'), {
            'recipient_id': self.recipient.id,
            'message': 'x' * 5001,
        })
        self.assertEqual(oversized.status_code, 400)


class ApprovalsWorkspaceTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.country_ksa = MasterSetting.objects.create(category='Country', name='KSA')
        self.country_uae = MasterSetting.objects.create(category='Country', name='UAE')

        # Create Country Executive for KSA
        self.country_exec = User.objects.create_user(username='ksa_exec', password='password123')
        UserProfile.objects.filter(user=self.country_exec).update(role=WorkflowRoles.COUNTRY_EXECUTIVE, country=self.country_ksa)

        # Create Factory Executive
        self.factory_exec = User.objects.create_user(username='fac_exec', password='password123')
        UserProfile.objects.filter(user=self.factory_exec).update(role=WorkflowRoles.FACTORY_EXECUTIVE, can_receive_factory_assignments=True)

        # Create Approver (PM)
        self.pm_approver = User.objects.create_user(username='pm_user', password='password123')
        UserProfile.objects.filter(user=self.pm_approver).update(role=WorkflowRoles.APPROVER, approval_role=ApprovalRoles.PM)

        # Create Approver (OM)
        self.om_approver = User.objects.create_user(username='om_user', password='password123')
        UserProfile.objects.filter(user=self.om_approver).update(role=WorkflowRoles.APPROVER, approval_role=ApprovalRoles.OM)

        # Create Admin
        self.admin_user = User.objects.create_user(username='wf_admin', password='password123', is_superuser=True)
        UserProfile.objects.filter(user=self.admin_user).update(role=WorkflowRoles.ADMIN)

        # Create Factory Viewer (restricted)
        self.viewer_user = User.objects.create_user(username='fac_viewer', password='password123')
        UserProfile.objects.filter(user=self.viewer_user).update(role=WorkflowRoles.FACTORY_VIEWER)

        # Create Complaint in KSA awaiting approval
        self.complaint_ksa = Complaint.objects.create(
            complaint_id='PAT-26081001',
            date='2026-08-23',
            complaint_type=ComplaintTypes.PATTERN,
            country=self.country_ksa,
            workflow_status=WorkflowStatuses.AWAITING_APPROVAL,
            factory_priority='top',
            factory_reason='Dimension mismatch on cushion',
            factory_action_plan='Recalibrate CNC cutter and update CAD',
            assigned_factory_executive=self.factory_exec,
        )

        # Create Complaint in UAE awaiting approval
        self.complaint_uae = Complaint.objects.create(
            complaint_id='PRO-26081002',
            date='2026-08-23',
            complaint_type=ComplaintTypes.PRODUCTION,
            country=self.country_uae,
            workflow_status=WorkflowStatuses.AWAITING_APPROVAL,
            factory_priority='medium',
            factory_reason='Leather discoloration',
            factory_action_plan='Replace hide batch',
            assigned_factory_executive=self.factory_exec,
        )

        # Create approvals for KSA complaint (PM & OM)
        self.approval_pm = ComplaintApproval.objects.create(
            complaint=self.complaint_ksa,
            approval_round=1,
            approver_role=ApprovalRoles.PM,
            approver_user=self.pm_approver,
            status=DecisionStatuses.PENDING,
            required=True,
        )
        self.approval_om = ComplaintApproval.objects.create(
            complaint=self.complaint_ksa,
            approval_round=1,
            approver_role=ApprovalRoles.OM,
            approver_user=self.om_approver,
            status=DecisionStatuses.PENDING,
            required=True,
        )

    def test_factory_viewer_is_forbidden_from_approvals_workspace(self):
        self.client.force_login(self.viewer_user)
        response = self.client.get(reverse('approvals_list'))
        self.assertEqual(response.status_code, 403)
        partial = self.client.get(reverse('approvals_list'), HTTP_HX_REQUEST='true')
        self.assertEqual(partial.status_code, 403)

        # Check navbar does not include Approvals for viewer
        index_res = self.client.get(reverse('index'))
        self.assertNotContains(index_res, f'href="{reverse("approvals_list")}"')

    def test_country_executive_sees_only_own_country_approvals(self):
        self.client.force_login(self.country_exec)
        response = self.client.get(reverse('approvals_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'PAT-26081001')
        self.assertNotContains(response, 'PRO-26081002')

    def test_approver_and_admin_see_approvals_workspace(self):
        self.client.force_login(self.pm_approver)
        response = self.client.get(reverse('approvals_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'PAT-26081001')
        self.assertContains(response, 'Recalibrate CNC cutter')
        self.assertContains(response, 'Live Approver Status Matrix')

        self.client.force_login(self.admin_user)
        admin_response = self.client.get(reverse('approvals_list'))
        self.assertEqual(admin_response.status_code, 200)
        self.assertContains(admin_response, 'PAT-26081001')
        self.assertContains(admin_response, 'PRO-26081002')

    def test_factory_executive_sees_approvals_workspace(self):
        self.client.force_login(self.factory_exec)
        response = self.client.get(reverse('approvals_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'PAT-26081001')

    def test_execution_verification_has_a_separate_approval_sub_workspace(self):
        self.complaint_ksa.workflow_status = WorkflowStatuses.AWAITING_EXECUTION_VERIFICATION
        self.complaint_ksa.save(update_fields=['workflow_status'])
        ComplaintApproval.objects.create(
            complaint=self.complaint_ksa,
            approval_round=2,
            review_stage=ApprovalStages.EXECUTION_VERIFICATION,
            approver_role=ApprovalRoles.PM,
            approver_user=self.pm_approver,
            status=DecisionStatuses.PENDING,
            required=True,
        )
        self.client.force_login(self.pm_approver)

        verification_response = self.client.get(
            reverse('approvals_list'),
            {'stage': 'verification', 'status': 'active'},
        )
        self.assertEqual(verification_response.status_code, 200)
        self.assertContains(verification_response, 'PAT-26081001')
        self.assertContains(verification_response, 'Execution Verification')
        self.assertContains(verification_response, 'Verify Execution')
        self.assertNotContains(verification_response, 'PRO-26081002')

        plan_response = self.client.get(
            reverse('approvals_list'),
            {'stage': 'plan', 'status': 'active'},
        )
        self.assertNotContains(plan_response, 'PAT-26081001')

    def test_quick_approval_decision_api(self):
        self.client.force_login(self.pm_approver)
        response = self.client.post(
            reverse('quick_approval_decision_api', args=[self.approval_pm.id]),
            data={'decision': DecisionStatuses.APPROVED, 'comment': 'Looks good to go'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])

        self.approval_pm.refresh_from_db()
        self.assertEqual(self.approval_pm.status, DecisionStatuses.APPROVED)
        self.assertEqual(self.approval_pm.comment, 'Looks good to go')


class ComplaintServerSideFilterTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(
            username='filter_admin', email='filters@example.com', password='Filters!234'
        )
        self.reporter = User.objects.create_user(username='filter_reporter', password='Filters!234')
        self.country = MasterSetting.objects.create(category='Country', name='FILTER-KSA')
        self.other_country = MasterSetting.objects.create(category='Country', name='FILTER-UAE')
        self.channel = MasterSetting.objects.create(category='Channel', name='FILTER-WEB')
        self.category = MasterSetting.objects.create(
            category='Pattern Complaint Type', name='FILTER-STITCHING'
        )
        self.brand = Brand.objects.create(name='FILTER BRAND')
        self.model = Model.objects.create(brand=self.brand, name='FILTER MODEL')
        self.client.force_login(self.admin)

    def create_complaint(self, index, **overrides):
        values = {
            'complaint_id': f'PAT-FLT{index:04d}',
            'date': '2026-09-03',
            'country': self.country,
            'channel': self.channel,
            'case_sub_category': self.category,
            'brand': self.brand,
            'model': self.model,
            'created_by': self.reporter,
            'complaint_type': ComplaintTypes.PATTERN,
            'workflow_status': WorkflowStatuses.SUBMITTED,
            'status': 'Open',
            'priority': 'Medium',
            'complaint_description': f'Filter complaint {index}',
            'batch_order': f'FILTER-{index}',
        }
        values.update(overrides)
        return Complaint.objects.create(**values)

    def test_filter_matches_complaint_beyond_first_unfiltered_page(self):
        for index in range(1, 31):
            self.create_complaint(index, priority='High' if index == 1 else 'Medium')

        unfiltered = self.client.get(reverse('complaint_list'))
        self.assertEqual(len(unfiltered.context['complaints']), 10)
        self.assertNotIn(
            'PAT-FLT0001',
            {complaint.complaint_id for complaint in unfiltered.context['complaints']},
        )

        filtered = self.client.get(reverse('complaint_list'), {'cf_priority': 'High'})
        self.assertEqual(filtered.context['page_obj'].paginator.count, 1)
        self.assertContains(filtered, 'PAT-FLT0001')

    def test_multiple_column_filters_use_and_with_or_inside_a_column(self):
        self.create_complaint(1, priority='High', workflow_status=WorkflowStatuses.APPROVED)
        self.create_complaint(2, priority='Low', workflow_status=WorkflowStatuses.APPROVED)
        self.create_complaint(3, priority='Medium', workflow_status=WorkflowStatuses.SUBMITTED)

        response = self.client.get(
            reverse('complaint_list'),
            [('cf_priority', 'High'), ('cf_priority', 'Low'), ('cf_workflow_status', WorkflowStatuses.APPROVED)],
        )

        self.assertEqual(response.context['page_obj'].paginator.count, 2)
        result_ids = {complaint.complaint_id for complaint in response.context['complaints']}
        self.assertEqual(result_ids, {'PAT-FLT0001', 'PAT-FLT0002'})

    def test_keyword_search_combines_with_column_filters(self):
        self.create_complaint(1, priority='High', complaint_description='needle visible')
        self.create_complaint(2, priority='Low', complaint_description='needle excluded')
        self.create_complaint(3, priority='High', complaint_description='different text')

        response = self.client.get(reverse('complaint_list'), {
            'search': 'needle', 'search_by': 'description', 'cf_priority': 'High',
        })

        self.assertEqual(response.context['page_obj'].paginator.count, 1)
        self.assertContains(response, 'PAT-FLT0001')

    def test_filters_and_search_persist_across_pagination(self):
        for index in range(1, 31):
            self.create_complaint(index, priority='High', complaint_description='persistent needle')

        response = self.client.get(reverse('complaint_list'), {
            'search': 'needle', 'search_by': 'description', 'cf_priority': 'High',
        })

        self.assertEqual(len(response.context['complaints']), 10)
        query = response.context['pagination_querystring']
        self.assertIn('search=needle', query)
        self.assertIn('search_by=description', query)
        self.assertIn('cf_priority=High', query)
        escaped_query = query.replace('&', '&amp;')
        self.assertContains(response, f'?page=2&amp;{escaped_query}', html=False)

    def test_clear_one_and_clear_all_preserve_other_safe_parameters(self):
        self.create_complaint(1, priority='High', workflow_status=WorkflowStatuses.APPROVED)
        response = self.client.get(reverse('complaint_list'), {
            'search': 'Filter',
            'search_by': 'description',
            'status': 'Open',
            'cf_priority': 'High',
            'cf_workflow_status': WorkflowStatuses.APPROVED,
            'unsafe_parameter': 'discard-me',
        })

        clear_all = response.context['clear_all_column_filters_querystring']
        self.assertIn('search=Filter', clear_all)
        self.assertIn('status=Open', clear_all)
        self.assertNotIn('cf_priority', clear_all)
        self.assertNotIn('cf_workflow_status', clear_all)
        self.assertNotIn('unsafe_parameter', clear_all)
        self.assertContains(response, "url.searchParams.delete(param);", html=False)

    def test_invalid_filter_values_are_ignored_and_not_persisted(self):
        self.create_complaint(1)
        response = self.client.get(reverse('complaint_list'), {
            'cf_priority': "High') OR 1=1 --",
            'cf_vehicle': '999999:999999',
            'search_by': 'not-a-field',
            'country': 'not-an-id',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['page_obj'].paginator.count, 1)
        self.assertEqual(response.context['search_by'], 'complaint_id')
        self.assertNotIn('cf_priority', response.context['pagination_querystring'])
        self.assertNotIn('cf_vehicle', response.context['pagination_querystring'])

    def test_valid_filter_can_return_empty_results(self):
        self.create_complaint(1, priority='High', workflow_status=WorkflowStatuses.SUBMITTED)
        self.create_complaint(2, priority='Low', workflow_status=WorkflowStatuses.APPROVED)

        response = self.client.get(reverse('complaint_list'), {
            'cf_priority': 'High', 'cf_workflow_status': WorkflowStatuses.APPROVED,
        })

        self.assertEqual(response.context['page_obj'].paginator.count, 0)
        self.assertContains(response, 'No complaints found')

    def test_filter_options_and_results_respect_country_visibility(self):
        visible = self.create_complaint(1)
        hidden = self.create_complaint(2, country=self.other_country)
        country_user = get_user_model().objects.create_user(
            username='filter_country_exec', password='Filters!234'
        )
        UserProfile.objects.filter(user=country_user).update(
            role=WorkflowRoles.COUNTRY_EXECUTIVE, country=self.country
        )
        self.client.force_login(country_user)

        response = self.client.get(reverse('complaint_list'), {'cf_complaint': hidden.complaint_id})

        self.assertEqual(response.context['page_obj'].paginator.count, 1)
        config = response.context['column_filter_config'][0]
        option_values = {option['value'] for option in config['options']}
        self.assertIn(visible.complaint_id, option_values)
        self.assertNotIn(hidden.complaint_id, option_values)
        self.assertEqual(config['selected'], [])

    def test_filter_options_and_results_respect_factory_assignment(self):
        factory_user = get_user_model().objects.create_user(
            username='filter_factory_exec', password='Filters!234'
        )
        UserProfile.objects.filter(user=factory_user).update(role=WorkflowRoles.FACTORY_EXECUTIVE)
        assigned = self.create_complaint(1, assigned_factory_executive=factory_user)
        hidden = self.create_complaint(2)
        self.client.force_login(factory_user)

        response = self.client.get(reverse('complaint_list'))

        self.assertEqual(response.context['page_obj'].paginator.count, 1)
        self.assertContains(response, assigned.complaint_id)
        self.assertNotContains(response, hidden.complaint_id)
        options = {item['value'] for item in response.context['column_filter_config'][0]['options']}
        self.assertEqual(options, {assigned.complaint_id})

    def test_normal_and_htmx_requests_keep_active_filter_state(self):
        self.create_complaint(1, priority='High')
        params = {'cf_priority': 'High', 'search': 'Filter', 'search_by': 'description'}

        normal = self.client.get(reverse('complaint_list'), params)
        htmx = self.client.get(reverse('complaint_list'), params, HTTP_HX_REQUEST='true')

        for response in (normal, htmx):
            self.assertEqual(response.status_code, 200)
            priority_config = next(
                item for item in response.context['column_filter_config']
                if item['param'] == 'cf_priority'
            )
            self.assertEqual(priority_config['selected'], ['High'])
            self.assertContains(response, '"selected": ["High"]', html=False)
        self.assertContains(normal, '<!DOCTYPE html>', html=False)
        self.assertNotContains(htmx, '<!DOCTYPE html>', html=False)


class HtmxNavigationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username='htmx_admin',
            email='htmx@example.com',
            password='HtmxTest!234',
        )
        self.client.force_login(self.user)

    def test_normal_navigation_keeps_complete_documents(self):
        response = self.client.get(reverse('index'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<!DOCTYPE html>', html=False)
        self.assertContains(response, 'class="navbar"', html=False)
        self.assertContains(response, 'id="app-content"', html=False)
        self.assertContains(response, 'vendor/htmx/', html=False)
        self.assertContains(response, 'class="fabro-page-transition-layer"', html=False)
        self.assertContains(response, 'class="fabro-loader-grid"', html=False)
        self.assertContains(response, 'id="sq1"', html=False)
        self.assertContains(response, 'id="sq9"', html=False)
        self.assertIn('HX-Request', response.headers.get('Vary', ''))
        self.assertIn('Cookie', response.headers.get('Vary', ''))

    def test_direct_chat_url_keeps_complete_document_and_shell(self):
        response = self.client.get(reverse('chat_view'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<!DOCTYPE html>', html=False)
        self.assertContains(response, 'class="navbar"', html=False)
        self.assertContains(response, 'id="app-content"', html=False)

    def test_complaint_search_has_clear_control(self):
        response = self.client.get(reverse('complaint_list'), {'search': 'PAT-26070001'})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="header-search-clear"', html=False)
        self.assertContains(response, 'aria-label="Clear search"', html=False)
        self.assertContains(response, 'class="fas fa-times"', html=False)

    def test_vehicle_search_styles_are_included_for_htmx_navigation(self):
        response = self.client.get(reverse('car_details'), HTTP_HX_REQUEST='true')

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            '<style data-fabro-page-asset>',
            html=False,
        )
        self.assertContains(response, 'id="vehicle-search-picker"', html=False)

    def test_vehicle_csv_button_opens_direct_file_upload(self):
        response = self.client.get(reverse('car_details'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'action="{reverse("upload_car_csv")}" enctype="multipart/form-data"',
            html=False,
        )
        self.assertContains(response, 'id="vehicle-csv-file"', html=False)
        self.assertContains(response, 'name="csv_file"', html=False)
        self.assertContains(response, 'accept=".csv,text/csv"', html=False)
        self.assertContains(response, 'vehicle-csv-upload-button', html=False)
        self.assertNotContains(
            response,
            f'<a href="{reverse("upload_car_csv")}"',
            html=False,
        )

    def test_sku_search_options_initialize_after_htmx_navigation(self):
        response = self.client.get(reverse('add_sku'), HTTP_HX_REQUEST='true')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="sku-search-picker"', html=False)
        self.assertContains(response, 'id="sku-search-options"', html=False)
        self.assertContains(response, 'data-search-by="code"', html=False)
        self.assertContains(response, 'data-search-by="description"', html=False)
        self.assertContains(response, 'data-search-by="region"', html=False)
        self.assertContains(response, 'data-search-by="all"', html=False)
        self.assertContains(response, 'window.fabroOnPageLoad(function() {', html=False)

    def test_complaint_column_filters_work_after_htmx_navigation(self):
        response = self.client.get(reverse('complaint_list'), HTTP_HX_REQUEST='true')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'th[data-filter-col]', html=False)
        self.assertContains(response, 'id="complaint-column-filter-config"', html=False)
        self.assertContains(response, 'function navigateWithColumnFilters(param, values)', html=False)
        self.assertContains(response, 'url.searchParams.delete(param);', html=False)
        self.assertNotContains(response, 'infoRow.hidden = !isVisible;', html=False)
        self.assertContains(response, 'window.__fabroComplaintPageController?.abort();', html=False)
        self.assertContains(response, "trigger.setAttribute('aria-expanded', 'false');", html=False)
        self.assertContains(response, 'window.fabroOnPageLoad(function () {', html=False)

    def test_interactive_shell_pages_use_navigation_safe_initializers(self):
        interactive_pages = (
            'complaint_list',
            'car_details',
            'add_sku',
            'approvals_list',
        )

        for url_name in interactive_pages:
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name), HTTP_HX_REQUEST='true')
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'window.fabroOnPageLoad', html=False)
                self.assertNotContains(response, 'DOMContentLoaded', html=False)

    def test_htmx_navigation_returns_only_page_head_and_content(self):
        shell_pages = [
            'index',
            'add_complaint',
            'complaint_list',
            'car_details',
            'add_sku',
            'master_settings',
            'approvals_list',
            'notification_list',
            'profile_settings',
            'chat_view',
        ]

        for url_name in shell_pages:
            with self.subTest(url_name=url_name):
                response = self.client.get(
                    reverse(url_name),
                    HTTP_HX_REQUEST='true',
                )
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'data-fabro-page-head', html=False)
                self.assertContains(response, 'id="app-content"', html=False)
                self.assertNotContains(response, '<!DOCTYPE html>', html=False)
                self.assertNotContains(response, 'class="navbar"', html=False)
                self.assertNotContains(response, 'vendor/htmx/htmx.min.js', html=False)
                self.assertIn('HX-Request', response.headers.get('Vary', ''))
                self.assertIn('Cookie', response.headers.get('Vary', ''))

class PortalLanguageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username='language_user',
            email='language@example.com',
            password='LanguageTest!234',
        )
        self.client.force_login(self.user)

    def test_profile_menu_contains_all_supported_languages(self):
        response = self.client.get(reverse('index'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="language-menu"', html=False)
        self.assertContains(response, 'class="language-menu-trigger"', html=False)
        self.assertContains(response, 'aria-controls="language-menu-options"', html=False)
        self.assertNotContains(response, '<details class="language-menu">', html=False)
        self.assertContains(
            response,
            'onsubmit="this.elements.next.value = window.location.pathname + window.location.search + window.location.hash"',
            html=False,
        )
        self.assertContains(response, 'value="en" class="language-menu-option is-selected"', html=False)
        self.assertContains(response, '<span>English</span>', html=False)
        self.assertContains(response, '<span>العربية</span>', html=False)
        self.assertContains(response, '<span>हिन्दी</span>', html=False)
        self.assertContains(response, 'static/js/fabro-i18n.js', html=False)

    def test_language_choice_is_saved_and_sets_cookie(self):
        response = self.client.post(
            reverse('set_portal_language'),
            {'language': 'ar', 'next': reverse('complaint_list')},
        )

        self.assertRedirects(response, reverse('complaint_list'), fetch_redirect_response=False)
        self.user.workflow_profile.refresh_from_db()
        self.assertEqual(self.user.workflow_profile.preferred_language, 'ar')
        self.assertEqual(response.cookies['fabro_language'].value, 'ar')

        page = self.client.get(reverse('index'))
        self.assertContains(page, "window.FABRO_LANGUAGE = 'ar'", html=False)

    def test_invalid_language_falls_back_to_english_and_rejects_external_redirect(self):
        response = self.client.post(
            reverse('set_portal_language'),
            {'language': 'unsupported', 'next': 'https://example.com/redirect'},
        )

        self.assertRedirects(response, reverse('index'), fetch_redirect_response=False)
        self.user.workflow_profile.refresh_from_db()
        self.assertEqual(self.user.workflow_profile.preferred_language, 'en')
        self.assertEqual(response.cookies['fabro_language'].value, 'en')

    def test_saved_hindi_language_is_activated_on_a_new_request(self):
        UserProfile.objects.filter(user=self.user).update(preferred_language='hi')

        response = self.client.get(reverse('index'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "window.FABRO_LANGUAGE = 'hi'", html=False)

    def test_all_languages_render_ltr_layout(self):
        UserProfile.objects.filter(user=self.user).update(preferred_language='ar')
        arabic = self.client.get(reverse('index'))
        self.assertContains(arabic, '<html lang="ar" dir="ltr">', html=False)
        self.assertContains(arabic, 'لوحة التحكم', html=False)

        UserProfile.objects.filter(user=self.user).update(preferred_language='hi')
        hindi = self.client.get(reverse('index'))
        self.assertContains(hindi, '<html lang="hi" dir="ltr">', html=False)
        self.assertContains(hindi, 'डैशबोर्ड', html=False)

    def test_normal_and_htmx_navigation_are_server_translated(self):
        UserProfile.objects.filter(user=self.user).update(preferred_language='ar')
        normal = self.client.get(reverse('complaint_list'))
        fragment = self.client.get(reverse('complaint_list'), HTTP_HX_REQUEST='true')

        self.assertContains(normal, '<html lang="ar" dir="ltr">', html=False)
        self.assertContains(normal, 'الشكاوى', html=False)
        self.assertContains(fragment, 'الشكاوى', html=False)
        self.assertContains(fragment, 'data-fabro-page-head', html=False)
        self.assertNotContains(fragment, '<!DOCTYPE html>', html=False)

    def test_server_validation_message_uses_saved_language(self):
        UserProfile.objects.filter(user=self.user).update(preferred_language='ar')
        response = self.client.post(reverse('admin_panel'), {
            'add_user': '1',
            'username': 'country_without_country',
            'email': 'country@example.com',
            'password': 'CountryExecutive!234',
            'role': WorkflowRoles.COUNTRY_EXECUTIVE,
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            'يجب تعيين المسؤولين التنفيذيين للبلد إلى بلد.',
            html=False,
        )

    def test_javascript_catalog_and_lifecycle_use_structured_translation(self):
        UserProfile.objects.filter(user=self.user).update(preferred_language='ar')
        catalog = self.client.get(reverse('javascript-catalog'))
        helper_path = settings.BASE_DIR / 'static' / 'js' / 'fabro-i18n.js'
        helper = helper_path.read_text(encoding='utf-8')

        self.assertEqual(catalog.status_code, 200)
        self.assertIn('"Read": "\\u0645\\u0642\\u0631\\u0648\\u0621"', catalog.content.decode())
        self.assertIn("querySelectorAll('[data-i18n]')", helper)
        self.assertIn('window.__fabroI18nLifecycleBound', helper)
        self.assertIn("document.addEventListener('htmx:afterSwap'", helper)
        self.assertNotIn('TreeWalker', helper)
        self.assertNotIn('MutationObserver', helper)

    def test_missing_translation_falls_back_to_english_and_data_is_unchanged(self):
        UserProfile.objects.filter(user=self.user).update(preferred_language='ar')
        MasterSetting.objects.create(category='Channel', name='Dashboard')

        dashboard = self.client.get(reverse('index'))
        settings_page = self.client.get(reverse('master_settings'))

        # This catalog entry intentionally has no Arabic msgstr and therefore
        # exercises Django's safe source-language fallback.
        self.assertContains(dashboard, 'System Dashboard', html=False)
        # Database content is never passed through gettext, even if its value
        # happens to match a translated interface label.
        self.assertContains(settings_page, '>Dashboard<', html=False)

    def test_primary_pages_render_in_every_supported_language(self):
        pages = [
            'index', 'add_complaint', 'complaint_list', 'car_details',
            'add_sku', 'master_settings', 'approvals_list',
            'notification_list', 'profile_settings', 'admin_panel', 'chat_view',
        ]

        for language in ('en', 'ar', 'hi'):
            UserProfile.objects.filter(user=self.user).update(preferred_language=language)
            for url_name in pages:
                with self.subTest(language=language, page=url_name):
                    response = self.client.get(reverse(url_name))
                    self.assertEqual(response.status_code, 200)
                    self.assertContains(
                        response,
                        f"window.FABRO_LANGUAGE = '{language}'",
                        html=False,
                    )


class ComplaintFormFieldsAndValidationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username="complaint_field_admin",
            email="complaint_fields@example.com",
            password="FieldTest!234",
        )
        self.client = Client()
        self.case_type = MasterSetting.objects.create(category="Pattern Complaint Type", name="Template Issue")
        self.series = MasterSetting.objects.create(category="Series", name="Luxe")
        self.material = MasterSetting.objects.create(category="Material", name="Nappa")
        self.region = MasterSetting.objects.create(category="Region", name="Middle East")
        self.sku = SKU.objects.create(code="SKU-FIELD-TEST", description="Field Test SKU", region=self.region)
        self.brand = Brand.objects.create(name="Toyota")
        self.model = Model.objects.create(brand=self.brand, name="Camry")
        self.sub_model = SubModel.objects.create(model=self.model, name="LE")
        self.year = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2022,
            year_end=2024,
            number_of_seats=5,
            number_of_doors=4,
            layout_code="CAMRY-22-24",
        )

    def login(self):
        self.client.force_login(self.user)

    def test_complaint_creation_success_with_serial_no_only(self):
        self.login()
        data = {
            'complaint_type': 'pattern',
            'date': timezone.localdate().isoformat(),
            'priority': 'Medium',
            'case_sub_category': self.case_type.id,
            'series': self.series.id,
            'material': self.material.id,
            'brand': self.brand.id,
            'model': self.model.id,
            'sub_model': self.sub_model.id,
            'year': self.year.id,
            'sku': self.sku.id,
            'serial_no': '  SN-TEST-001  ',
            'batch_no': '',
            'shipment_order_no': '',
            'complaint_description': 'Test complaint with serial only',
        }
        response = self.client.post(reverse('add_complaint'), data)
        self.assertEqual(response.status_code, 302)
        complaint = Complaint.objects.get(complaint_description='Test complaint with serial only')
        self.assertEqual(complaint.serial_no, 'SN-TEST-001')
        self.assertEqual(complaint.batch_no, '')
        self.assertEqual(complaint.shipment_order_no, '')

    def test_complaint_creation_fails_when_serial_no_missing_or_whitespace(self):
        self.login()
        for invalid_serial in ['', '   ']:
            with self.subTest(invalid_serial=invalid_serial):
                data = {
                    'complaint_type': 'pattern',
                    'date': timezone.localdate().isoformat(),
                    'priority': 'Medium',
                    'case_sub_category': self.case_type.id,
                    'series': self.series.id,
                    'material': self.material.id,
                    'brand': self.brand.id,
                    'model': self.model.id,
                    'sub_model': self.sub_model.id,
                    'year': self.year.id,
                    'sku': self.sku.id,
                    'serial_no': invalid_serial,
                    'batch_no': '',
                    'shipment_order_no': '',
                    'complaint_description': 'Should fail',
                }
                response = self.client.post(reverse('add_complaint'), data)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(Complaint.objects.filter(complaint_description='Should fail').exists())

    def test_batch_no_and_shipment_order_no_can_be_saved_independently_or_together(self):
        self.login()
        base_data = {
            'complaint_type': 'pattern',
            'date': timezone.localdate().isoformat(),
            'priority': 'Medium',
            'case_sub_category': self.case_type.id,
            'series': self.series.id,
            'material': self.material.id,
            'brand': self.brand.id,
            'model': self.model.id,
            'sub_model': self.sub_model.id,
            'year': self.year.id,
            'sku': self.sku.id,
        }

        # 1. Batch only
        data1 = dict(base_data, serial_no='SN-BATCH-ONLY', batch_no='  BATCH-001  ', shipment_order_no='', complaint_description='Batch only')
        self.client.post(reverse('add_complaint'), data1)
        c1 = Complaint.objects.get(serial_no='SN-BATCH-ONLY')
        self.assertEqual(c1.batch_no, 'BATCH-001')
        self.assertEqual(c1.shipment_order_no, '')

        # 2. Shipment only
        data2 = dict(base_data, serial_no='SN-SHIP-ONLY', batch_no='', shipment_order_no='  SHIP-001  ', complaint_description='Shipment only')
        self.client.post(reverse('add_complaint'), data2)
        c2 = Complaint.objects.get(serial_no='SN-SHIP-ONLY')
        self.assertEqual(c2.batch_no, '')
        self.assertEqual(c2.shipment_order_no, 'SHIP-001')

        # 3. Both together
        data3 = dict(base_data, serial_no='SN-BOTH', batch_no='BATCH-002', shipment_order_no='SHIP-002', complaint_description='Both together')
        self.client.post(reverse('add_complaint'), data3)
        c3 = Complaint.objects.get(serial_no='SN-BOTH')
        self.assertEqual(c3.batch_no, 'BATCH-002')
        self.assertEqual(c3.shipment_order_no, 'SHIP-002')

    def test_batch_order_property_backwards_compatibility(self):
        c = Complaint(serial_no='SN-PROP-TEST', batch_no='ORIGINAL-BATCH')
        self.assertEqual(c.batch_order, 'ORIGINAL-BATCH')
        c.batch_order = 'UPDATED-BATCH'
        self.assertEqual(c.batch_no, 'UPDATED-BATCH')

    def test_updated_order_no_removed_from_forms_and_add_page(self):
        from .forms import ComplaintForm
        form = ComplaintForm()
        self.assertNotIn('updated_order_no', form.fields)
        self.assertNotIn('batch_order', form.fields)
        self.assertIn('serial_no', form.fields)
        self.assertIn('batch_no', form.fields)
        self.assertIn('shipment_order_no', form.fields)

        self.login()
        res = self.client.get(reverse('add_complaint'))
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'updated_order_no')
        self.assertNotContains(res, 'Update Order #')
        self.assertContains(res, 'Serial No')
        self.assertContains(res, 'Complaint Product')
        self.assertContains(res, 'Batch No')
        self.assertContains(res, 'Shipment/Order No')


class DesignOptionsFolderAndImageTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='design_admin',
            email='design.admin@example.com',
            password='AdminPassword123!',
        )
        self.designer_user = User.objects.create_user(
            username='design_upload_freelancer',
            email='design.upload@example.com',
            password='DesignerPassword123!',
            is_active=True,
        )
        designer_profile = self.designer_user.workflow_profile
        designer_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        designer_profile.save()
        self.client.force_login(self.admin_user)

    def test_design_folder_lifecycle_and_image_upload(self):
        from .models import PatternDesignApproval, PatternDesignFolder, PatternDesignImage
        from django.core.files.uploadedfile import SimpleUploadedFile

        # 1. Create folder
        create_res = self.client.post(reverse('create_design_folder_api'), {'name': 'Diamond Stitching Pattern'})
        self.assertEqual(create_res.status_code, 200)
        folder_id = create_res.json()['folder']['id']
        self.assertTrue(PatternDesignFolder.objects.filter(id=folder_id).exists())

        # 2. List folders
        list_res = self.client.get(reverse('get_design_folders_api'))
        self.assertEqual(list_res.status_code, 200)
        folders = list_res.json()['folders']
        self.assertEqual(len(folders), 1)
        self.assertEqual(folders[0]['name'], 'Diamond Stitching Pattern')

        # 3. Rename folder
        rename_res = self.client.post(reverse('rename_design_folder_api', args=[folder_id]), {'name': 'Luxury Diamond Pattern'})
        self.assertEqual(rename_res.status_code, 200)
        self.assertEqual(PatternDesignFolder.objects.get(id=folder_id).name, 'Luxury Diamond Pattern')

        # 4. Upload images (test 2 images)
        tiny_gif = (
            b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        )
        f1 = SimpleUploadedFile('pattern_1.gif', tiny_gif, content_type='image/gif')
        f2 = SimpleUploadedFile('pattern_2.gif', tiny_gif, content_type='image/gif')

        self.client.force_login(self.designer_user)
        upload_res = self.client.post(
            reverse('upload_design_images_api', args=[folder_id]),
            {'images': [f1, f2]}
        )
        self.assertEqual(upload_res.status_code, 200)
        self.assertEqual(upload_res.json()['uploaded_count'], 2)
        self.assertEqual(len(upload_res.json()['images']), 2)
        self.assertEqual(PatternDesignImage.objects.filter(folder_id=folder_id).count(), 2)

        # 5. Detail API (used for 2x2 matrix display)
        self.client.force_login(self.admin_user)
        detail_res = self.client.get(reverse('get_design_folder_detail_api', args=[folder_id]))
        self.assertEqual(detail_res.status_code, 200)
        detail_data = detail_res.json()
        self.assertEqual(len(detail_data['images']), 2)
        self.assertEqual(
            {image['id'] for image in detail_data['images']},
            {image['id'] for image in upload_res.json()['images']},
        )

        # 6. Upload submits each designer file into a protected review cycle.
        approvals = PatternDesignApproval.objects.filter(design_image__folder_id=folder_id)
        approval_ids = set(approvals.values_list('id', flat=True))
        self.assertEqual(len(approval_ids), 2)
        self.assertTrue(all(not image['can_delete'] for image in detail_data['images']))
        img_id = detail_data['images'][0]['id']
        del_img_res = self.client.post(reverse('delete_design_image_api', args=[img_id]))
        self.assertEqual(del_img_res.status_code, 403)
        self.assertEqual(PatternDesignImage.objects.filter(folder_id=folder_id).count(), 2)
        self.assertFalse(ActivityLog.objects.filter(action='deleted', object_type='Design Image').exists())

        # 7. Deleting the parent cannot bypass submitted-file protection.
        del_folder_res = self.client.post(reverse('delete_design_folder_api', args=[folder_id]))
        self.assertEqual(del_folder_res.status_code, 403)
        self.assertTrue(PatternDesignFolder.objects.filter(id=folder_id).exists())
        self.assertEqual(PatternDesignImage.objects.filter(folder_id=folder_id).count(), 2)
        self.assertEqual(set(approvals.values_list('id', flat=True)), approval_ids)
        self.assertFalse(ActivityLog.objects.filter(action='deleted', object_type='Design Folder').exists())

        # 8. An eligible empty folder still supports authorized, audited deletion.
        empty_res = self.client.post(reverse('create_design_folder_api'), {'name': 'Empty Draft Folder'})
        self.assertEqual(empty_res.status_code, 200)
        empty_id = empty_res.json()['folder']['id']
        del_folder_res = self.client.post(reverse('delete_design_folder_api', args=[empty_id]))
        self.assertEqual(del_folder_res.status_code, 200)
        self.assertFalse(PatternDesignFolder.objects.filter(id=empty_id).exists())
        self.assertTrue(ActivityLog.objects.filter(
            user=self.admin_user, action='deleted', object_type='Design Folder',
            object_name='Empty Draft Folder',
        ).exists())


class FittingConfirmationDropdownTests(TestCase):
    def setUp(self):
        from .models import Brand, Model, SubModel, YearRange
        self.admin_user = get_user_model().objects.create_superuser(
            username='fitting_admin',
            email='fitting_admin@example.com',
            password='AdminPassword123!',
        )
        self.regular_user = get_user_model().objects.create_user(
            username='viewer_user',
            email='viewer_user@example.com',
            password='ViewerPassword123!',
        )
        self.brand = Brand.objects.create(name='Test Fitting Brand')
        self.model = Model.objects.create(brand=self.brand, name='TF Model')
        self.sub_model = SubModel.objects.create(model=self.model, name='TF Sub')
        self.year_range = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2022,
            year_end=2025,
            number_of_seats=5,
            number_of_doors=4,
            layout_code='TF-2022-2025',
            x_code='TF-X01',
            fitting_confirmation='',
        )

    def test_update_fitting_confirmation_statuses(self):
        self.client.force_login(self.admin_user)
        url = reverse('update_fitting_confirmation_api', args=[self.year_range.id])

        for status in ['Confirmed', 'Pending', 'Rework', 'Sampling']:
            res = self.client.post(url, data=json.dumps({'fitting_confirmation': status}), content_type='application/json')
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()['fitting_confirmation'], status)
            self.year_range.refresh_from_db()
            self.assertEqual(self.year_range.fitting_confirmation, status)

        # Clear to empty
        res_clear = self.client.post(url, data=json.dumps({'fitting_confirmation': ''}), content_type='application/json')
        self.assertEqual(res_clear.status_code, 200)
        self.assertEqual(res_clear.json()['fitting_confirmation'], '')
        self.year_range.refresh_from_db()
        self.assertEqual(self.year_range.fitting_confirmation, '')

    def test_unauthorized_user_cannot_update_fitting(self):
        self.client.force_login(self.regular_user)
        url = reverse('update_fitting_confirmation_api', args=[self.year_range.id])
        res = self.client.post(url, data=json.dumps({'fitting_confirmation': 'Confirmed'}), content_type='application/json')
        self.assertEqual(res.status_code, 403)
        self.year_range.refresh_from_db()
        self.assertEqual(self.year_range.fitting_confirmation, '')


class PatternMasterCsvUploadTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username='csv_admin',
            email='csv_admin@example.com',
            password='Password123!',
        )
        self.url = reverse('upload_car_csv')

    def test_pattern_master_csv_import_behaviors(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import YearRange

        self.client.force_login(self.admin)

        # 1. Full-column CSV with Fitment.csv headers
        full_csv = (
            "#,Brand,Model,Year Start,Year End,Sub Model,Seats,Doors,X,Fitting Confirm,First Sample Container\n"
            '1,Toyota,Camry,2015,2020,Sedan,5,4,X-101,Confirmed,CONT-01\n'
            '2,Honda,Civic,2018,2022,Hatchback,5,5,X-102,Pending,CONT-02\n'
        )
        csv_file = SimpleUploadedFile("fitment.csv", full_csv.encode("utf-8"), content_type="text/csv")
        res = self.client.post(self.url, {"csv_file": csv_file}, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(YearRange.objects.filter(x_code="X-101", fitting_confirmation="Confirmed").exists())
        self.assertTrue(YearRange.objects.filter(x_code="X-102", fitting_confirmation="Pending").exists())

        # 2. Reuploading same file - skipped duplicates
        csv_file2 = SimpleUploadedFile("fitment.csv", full_csv.encode("utf-8"), content_type="text/csv")
        res2 = self.client.post(self.url, {"csv_file": csv_file2}, follow=True)
        self.assertEqual(res2.status_code, 200)
        self.assertContains(res2, "Duplicates skipped: 2")

        # 3. Partial columns (Brand, Model, Year Start, X)
        partial_csv = (
            "Brand,Model,Year Start,X\n"
            "Ford,Mustang,2020,X-M01\n"
        )
        csv_file3 = SimpleUploadedFile("partial.csv", partial_csv.encode("utf-8"), content_type="text/csv")
        res3 = self.client.post(self.url, {"csv_file": csv_file3}, follow=True)
        self.assertEqual(res3.status_code, 200)
        yr = YearRange.objects.get(x_code="X-M01")
        self.assertEqual(yr.sub_model.model.name, "Mustang")
        self.assertEqual(yr.year_start, 2020)
        self.assertIsNone(yr.year_end)
        self.assertIsNone(yr.number_of_seats)
        self.assertIsNone(yr.number_of_doors)
        self.assertEqual(yr.fitting_confirmation, "")

        # 4. Column order differences + unknown extra columns
        diff_csv = (
            "RandomCol,X,Doors,Model,Seats,Brand\n"
            "IgnoreMe,X-T01,4,Model 3,5,Tesla\n"
        )
        csv_file4 = SimpleUploadedFile("diff.csv", diff_csv.encode("utf-8"), content_type="text/csv")
        res4 = self.client.post(self.url, {"csv_file": csv_file4}, follow=True)
        self.assertEqual(res4.status_code, 200)
        yr_tesla = YearRange.objects.get(x_code="X-T01")
        self.assertEqual(yr_tesla.sub_model.model.brand.name, "Tesla")
        self.assertEqual(yr_tesla.number_of_doors, 4)
        self.assertEqual(yr_tesla.number_of_seats, 5)

        # 5. Blank optional values and quoted values containing commas
        quote_csv = (
            'Brand,Model,Sub Model,Year Start,Year End,X\n'
            '"BMW","3 Series","Sedan, Touring",2019,,X-B01\n'
        )
        csv_file5 = SimpleUploadedFile("quote.csv", quote_csv.encode("utf-8"), content_type="text/csv")
        res5 = self.client.post(self.url, {"csv_file": csv_file5}, follow=True)
        self.assertEqual(res5.status_code, 200)
        yr_bmw = YearRange.objects.get(x_code="X-B01")
        self.assertEqual(yr_bmw.sub_model.name, "Sedan, Touring")
        self.assertEqual(yr_bmw.year_start, 2019)
        self.assertIsNone(yr_bmw.year_end)

    def test_pattern_serial_number_formatting_and_country_prefix(self):
        from .models import format_pattern_serial, get_country_letter, MasterSetting, YearRange, Brand, Model, SubModel

        # 1. Country letter helper
        ksa, _ = MasterSetting.objects.get_or_create(category='Country', name='KSA')
        india, _ = MasterSetting.objects.get_or_create(category='Country', name='India')
        usa, _ = MasterSetting.objects.get_or_create(category='Country', name='USA')

        self.assertEqual(get_country_letter(ksa), 'S')
        self.assertEqual(get_country_letter(india), 'I')
        self.assertEqual(get_country_letter(usa), 'U')
        self.assertEqual(get_country_letter(None), 'S')

        # 2. Format serial number helper
        self.assertEqual(format_pattern_serial(1, ksa), 'S0001')
        self.assertEqual(format_pattern_serial('1', None), 'S0001')
        self.assertEqual(format_pattern_serial(214, ksa), 'S0214')
        self.assertEqual(format_pattern_serial(1, india), 'I0001')
        self.assertEqual(format_pattern_serial(55, usa), 'U0055')
        self.assertEqual(format_pattern_serial('S0001'), 'S0001')

        # 3. Model save auto-generates serial number
        brand = Brand.objects.create(name='TestSerialBrand')
        model = Model.objects.create(brand=brand, name='TestSerialModel')
        sub = SubModel.objects.create(model=model, name='Base')

        yr1 = YearRange.objects.create(
            sub_model=sub,
            year_start=2020,
            year_end=2021,
            vehicle_country=ksa,
        )
        self.assertEqual(yr1.serial_number, 'S0001')

        yr2 = YearRange.objects.create(
            sub_model=sub,
            year_start=2022,
            year_end=2023,
            vehicle_country=india,
        )
        self.assertEqual(yr2.serial_number, 'I0001')

        # 4. car_details view renders serial_number in table
        self.client.force_login(self.admin)
        res = self.client.get(reverse('car_details'))
        self.assertContains(res, 'S0001')
        self.assertContains(res, 'I0001')

        # 5. Search by serial_number
        res_search = self.client.get(reverse('car_details'), {'search': 'I0001', 'search_by': 'serial_number'})
        self.assertContains(res_search, 'I0001')
        # Display ranks always start at S0001; assert the actual matching records.
        self.assertEqual([row['id'] for row in res_search.context['car_data']], [yr2.pk])

    def test_inline_vehicle_edit_and_row_rendering(self):
        self.client.force_login(self.admin)
        saudi, _ = MasterSetting.objects.get_or_create(category='Country', name='Saudi Arabia')
        brand = Brand.objects.create(name='Lexus')
        model = Model.objects.create(brand=brand, name='LX600')
        sub = SubModel.objects.create(model=model, name='VIP')
        yr = YearRange.objects.create(
            sub_model=sub,
            year_start=2022,
            year_end=2024,
            number_of_seats=4,
            number_of_doors=5,
            x_code='LX-22-01',
            fitting_confirmation='Confirmed',
            vehicle_country=saudi,
        )

        # 1. Check car_details renders inline edit row and trigger
        res = self.client.get(reverse('car_details'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, f'id="row-view-{yr.id}"')
        self.assertContains(res, f'id="row-edit-{yr.id}"')
        self.assertContains(res, f'id="edit-vehicle-form-{yr.id}"')
        self.assertContains(res, 'window.startInlineEdit = function(carId)')
        self.assertContains(res, f"openMobilePatternSheet('edit', '{yr.id}')")
        self.assertContains(res, f"cancelInlineEdit('{yr.id}')")

        # 2. Submit inline edit POST via AJAX to edit_car_detail without page reload
        edit_url = reverse('edit_car_detail', args=[yr.id])
        post_data = {
            'serial_number': 'S0999',
            'brand_name': 'Lexus',
            'model_name': 'LX600',
            'sub_model_name': 'Executive VIP',
            'year_start': 2023,
            'year_end': 2025,
            'number_of_seats': 5,
            'number_of_doors': 5,
            'x_code': 'LX-23-EX',
            'fitting_confirmation': 'Confirmed',
            'vehicle_country': saudi.id,
            'measurement_country': saudi.id,
            'is_ajax': '1',
        }
        res_post = self.client.post(edit_url, post_data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(res_post.status_code, 200)
        data = res_post.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['car']['serial_number'], 'S0999')
        self.assertEqual(data['car']['sub_model'], 'Executive VIP')

        yr.refresh_from_db()
        self.assertEqual(yr.serial_number, 'S0999')
        self.assertEqual(yr.sub_model.name, 'Executive VIP')
        self.assertEqual(yr.year_start, 2023)
        self.assertEqual(yr.year_end, 2025)
        self.assertEqual(yr.number_of_seats, 5)
        self.assertEqual(yr.x_code, 'LX-23-EX')

        # 3. Edit vehicle to another country (e.g. India) -> serial auto-adjusts to new country prefix and sequence
        india, _ = MasterSetting.objects.get_or_create(category='Country', name='India')
        post_data_india = dict(post_data, vehicle_country=india.id, measurement_country=india.id, serial_number='S0999')
        res_india = self.client.post(edit_url, post_data_india, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(res_india.status_code, 200)
        data_india = res_india.json()
        self.assertTrue(data_india['success'])
        self.assertEqual(data_india['car']['serial_number'], 'I0001')

        yr.refresh_from_db()
        self.assertEqual(yr.serial_number, 'I0001')

        # 4. Adding a new vehicle with Auto or blank serial continues from last sequence
        yr_s = YearRange.objects.create(
            sub_model=sub,
            year_start=2024,
            year_end=2025,
            vehicle_country=saudi,
            serial_number='S0999',
        )
        self.assertEqual(yr_s.serial_number, 'S0999')

        yr_next_ksa = YearRange.objects.create(
            sub_model=sub,
            year_start=2025,
            year_end=2026,
            vehicle_country=saudi,
            serial_number='',
        )
        # Last S was S0999, so next is S1000
        self.assertEqual(yr_next_ksa.serial_number, 'S1000')

        # 5. Test next pattern serial API endpoint
        api_url = reverse('get_next_pattern_serial_api')
        res_api_ksa = self.client.get(f"{api_url}?country_id={saudi.id}")
        self.assertEqual(res_api_ksa.status_code, 200)
        self.assertEqual(res_api_ksa.json()['next_serial'], 'S1001')

        res_api_india = self.client.get(f"{api_url}?country_id={india.id}")
        self.assertEqual(res_api_india.status_code, 200)
        self.assertEqual(res_api_india.json()['next_serial'], 'I0002')


class FactoryComplaintCodeFormatTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(
            username="fac_test_admin",
            email="fac_admin@example.com",
            password="FacPassword123!",
        )
        self.client = Client()
        self.client.force_login(self.admin)

        self.country, _ = MasterSetting.objects.get_or_create(category="Country", name="India")
        self.channel, _ = MasterSetting.objects.get_or_create(category="Channel", name="Portal")
        self.fac_case_type, _ = MasterSetting.objects.get_or_create(
            category="Factory Complaint Type",
            name="Fitment Alignment",
        )
        self.pat_case_type, _ = MasterSetting.objects.get_or_create(
            category="Pattern Complaint Type",
            name="Template Deviation",
        )
        self.pro_case_type, _ = MasterSetting.objects.get_or_create(
            category="Production Complaint Type",
            name="Stitching Error",
        )
        self.qua_case_type, _ = MasterSetting.objects.get_or_create(
            category="Quality Complaint Type",
            name="Leather Scuff",
        )

    def test_factory_complaint_receives_fac_prefix(self):
        complaint = Complaint.objects.create(
            complaint_type=ComplaintTypes.LINE,
            case_sub_category=self.fac_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-FAC-01",
            complaint_description="Factory fitment issue test",
        )
        self.assertTrue(
            complaint.complaint_id.startswith('FAC-'),
            f"Expected ID to start with 'FAC-', got {complaint.complaint_id}",
        )
        self.assertFalse(complaint.complaint_id.startswith('LIN-'))
        self.assertFalse(complaint.complaint_id.startswith('LINE-'))

    def test_factory_complaint_never_receives_line_prefix(self):
        ids = []
        for i in range(3):
            c = Complaint.objects.create(
                complaint_type=ComplaintTypes.LINE,
                case_sub_category=self.fac_case_type,
                country=self.country,
                channel=self.channel,
                created_by=self.admin,
                serial_no=f"SN-MULTI-{i}",
                complaint_description=f"Multi test {i}",
            )
            ids.append(c.complaint_id)
        for cid in ids:
            self.assertTrue(cid.startswith('FAC-'))
            self.assertFalse('LIN' in cid.split('-')[0])
            self.assertFalse('LINE' in cid.split('-')[0])

    def test_other_complaint_types_retain_existing_prefixes(self):
        pat = Complaint.objects.create(
            complaint_type=ComplaintTypes.PATTERN,
            case_sub_category=self.pat_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-PAT-01",
            complaint_description="Pattern test",
        )
        pro = Complaint.objects.create(
            complaint_type=ComplaintTypes.PRODUCTION,
            case_sub_category=self.pro_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-PRO-01",
            complaint_description="Production test",
        )
        qua = Complaint.objects.create(
            complaint_type=ComplaintTypes.QUALITY,
            case_sub_category=self.qua_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-QUA-01",
            complaint_description="Quality test",
        )
        self.assertTrue(pat.complaint_id.startswith('PAT-'))
        self.assertTrue(pro.complaint_id.startswith('PRO-'))
        self.assertTrue(qua.complaint_id.startswith('QUA-'))

    def test_numbering_sequence_continuity_with_historical_records(self):
        target_date = timezone.now().date()
        date_str = target_date.strftime('%d%m%Y')
        # Simulate a historical LINE complaint on the same date
        Complaint.objects.create(
            complaint_id=f"LIN-1{date_str}",
            complaint_type=ComplaintTypes.LINE,
            case_sub_category=self.fac_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-HIST-01",
            complaint_description="Historical LIN complaint",
            date=target_date,
        )
        # Creating a new factory complaint on the same date should not collide and continue sequence
        new_complaint = Complaint.objects.create(
            complaint_type=ComplaintTypes.LINE,
            case_sub_category=self.fac_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-NEW-02",
            complaint_description="New FAC complaint",
            date=target_date,
        )
        self.assertTrue(new_complaint.complaint_id.startswith('FAC-'))
        # Must not equal the historical ID
        self.assertNotEqual(new_complaint.complaint_id, f"LIN-1{date_str}")
        self.assertIn(f"FAC-2{date_str}", new_complaint.complaint_id)

    def test_duplicate_prevention_and_uniqueness(self):
        c1 = Complaint.objects.create(
            complaint_type=ComplaintTypes.LINE,
            case_sub_category=self.fac_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-UNIQ-01",
            complaint_description="Uniqueness test 1",
        )
        c2 = Complaint.objects.create(
            complaint_type=ComplaintTypes.LINE,
            case_sub_category=self.fac_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-UNIQ-02",
            complaint_description="Uniqueness test 2",
        )
        self.assertNotEqual(c1.complaint_id, c2.complaint_id)
        self.assertTrue(c1.complaint_id.startswith('FAC-'))
        self.assertTrue(c2.complaint_id.startswith('FAC-'))

    def test_search_and_filter_fac_and_historical_codes(self):
        target_date = timezone.now().date()
        date_str = target_date.strftime('%d%m%Y')
        hist = Complaint.objects.create(
            complaint_id=f"LINE-HIST01",
            complaint_type=ComplaintTypes.LINE,
            case_sub_category=self.fac_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-SRCH-01",
            complaint_description="Historical search test",
            date=target_date,
        )
        fac = Complaint.objects.create(
            complaint_type=ComplaintTypes.LINE,
            case_sub_category=self.fac_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-SRCH-02",
            complaint_description="FAC search test",
            date=target_date,
        )

        # Search by complaint_id
        res_fac = self.client.get(reverse('complaint_list'), {'search': fac.complaint_id, 'search_by': 'complaint_id'})
        self.assertContains(res_fac, fac.complaint_id)

        res_hist = self.client.get(reverse('complaint_list'), {'search': hist.complaint_id, 'search_by': 'complaint_id'})
        self.assertContains(res_hist, hist.complaint_id)

        # Search by complaint_type query 'fac'
        res_type_fac = self.client.get(reverse('complaint_list'), {'search': 'fac', 'search_by': 'complaint_type'})
        self.assertContains(res_type_fac, fac.complaint_id)

    def test_csv_export_contains_fac_code(self):
        fac = Complaint.objects.create(
            complaint_type=ComplaintTypes.LINE,
            case_sub_category=self.fac_case_type,
            country=self.country,
            channel=self.channel,
            created_by=self.admin,
            serial_no="SN-CSV-01",
            complaint_description="CSV export test",
        )
        res = self.client.get(reverse('export_complaints'))
        self.assertEqual(res.status_code, 200)
        self.assertIn(fac.complaint_id, res.content.decode('utf-8'))


class PatternMasterSortingTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(
            username="pattern_sort_admin",
            email="sort_admin@example.com",
            password="SortAdmin!234",
        )
        self.client = Client()
        self.client.force_login(self.admin)

        self.brand = Brand.objects.create(name="CHEVROLET")
        self.model = Model.objects.create(brand=self.brand, name="CAPTIVA")
        self.sub_model = SubModel.objects.create(model=self.model, name="PREMIER")
        self.year = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2020,
            year_end=2024,
            number_of_seats=7,
            number_of_doors=5,
            layout_code="CAPTIVA-01",
        )

    def test_pattern_master_renders_column_sort_buttons(self):
        response = self.client.get(reverse('car_details'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # Check sort buttons exist for Serial, Brand, Model, Vehicle Country, and Measurement Country
        self.assertIn('data-sort-key="serial_number"', content)
        self.assertIn('data-sort-key="brand"', content)
        self.assertIn('data-sort-key="model"', content)
        self.assertIn('data-sort-key="vehicle_country"', content)
        self.assertIn('data-sort-key="measurement_country"', content)
        self.assertIn('col-sort-btn', content)
        self.assertIn('sortPatternTable', content)
        self.assertIn('fa-arrow-up-1-9', content)
        self.assertIn('fa-arrow-down-9-1', content)


class PatternMasterReversedOrderTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(
            username="pattern_rev_admin",
            email="rev_admin@example.com",
            password="RevAdmin!234",
        )
        self.client = Client()
        self.client.force_login(self.admin)

        self.brand = Brand.objects.create(name="TEST BRAND")
        self.model = Model.objects.create(brand=self.brand, name="TEST MODEL")
        self.sub_model = SubModel.objects.create(model=self.model, name="BASE")

        # Create 3 patterns in chronological order
        self.yr_oldest = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2015,
            year_end=2018,
            number_of_seats=5,
            number_of_doors=4,
            layout_code="OLD-01",
        )
        self.yr_middle = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2019,
            year_end=2021,
            number_of_seats=5,
            number_of_doors=4,
            layout_code="MID-01",
        )
        self.yr_newest = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2022,
            year_end=2025,
            number_of_seats=5,
            number_of_doors=4,
            layout_code="NEW-01",
        )

    def test_reversed_order_and_dynamic_serial_numbers(self):
        response = self.client.get(reverse('car_details'))
        self.assertEqual(response.status_code, 200)
        car_data = response.context['car_data']

        # The newest pattern is first and keeps its persistent serial number.
        self.assertEqual(car_data[0]['id'], self.yr_newest.id)
        self.assertEqual(car_data[0]['serial_number'], 'S0003')

        # Older records retain their identifiers instead of being renumbered.
        self.assertEqual(car_data[1]['id'], self.yr_middle.id)
        self.assertEqual(car_data[1]['serial_number'], 'S0002')

        # The oldest record remains S0001.
        self.assertEqual(car_data[2]['id'], self.yr_oldest.id)
        self.assertEqual(car_data[2]['serial_number'], 'S0001')

    def test_new_pattern_creation_shifts_existing_down(self):
        # Add brand new pattern
        yr_super_new = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2026,
            year_end=2027,
            number_of_seats=5,
            number_of_doors=4,
            layout_code="SUPERNEW-01",
        )
        response = self.client.get(reverse('car_details'))
        self.assertEqual(response.status_code, 200)
        car_data = response.context['car_data']

        # The newly added pattern is first and receives the next stable serial.
        self.assertEqual(car_data[0]['id'], yr_super_new.id)
        self.assertEqual(car_data[0]['serial_number'], 'S0004')

        # The previous newest pattern keeps its serial number.
        self.assertEqual(car_data[1]['id'], self.yr_newest.id)
        self.assertEqual(car_data[1]['serial_number'], 'S0003')

    def test_default_order_uses_serial_number_before_creation_id(self):
        self.yr_oldest.serial_number = 'S0200'
        self.yr_oldest.save()
        self.yr_newest.serial_number = 'S0010'
        self.yr_newest.save()

        response = self.client.get(reverse('car_details'))
        self.assertEqual(response.status_code, 200)
        serials = [row['serial_number'] for row in response.context['car_data']]

        self.assertEqual(serials, ['S0200', 'S0010', 'S0002'])

    def test_blank_x_code_never_displays_internal_layout_code(self):
        self.yr_newest.x_code = ''
        self.yr_newest.layout_code = 'INTERNAL-LAYOUT-ONLY'
        self.yr_newest.save()

        response = self.client.get(reverse('car_details'))

        row = next(item for item in response.context['car_data'] if item['id'] == self.yr_newest.id)
        self.assertEqual(row['x_code'], '-')
        self.assertEqual(row['raw_x_code'], '')
        self.assertNotContains(response, '>INTERNAL-LAYOUT-ONLY</td>', html=False)

    def test_cancel_inline_add_button_rendered(self):
        response = self.client.get(reverse('car_details'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertIn('cancelInlineAdd()', content)
        self.assertIn('cancel-inline-add-btn', content)


class PatternMasterPaginationBubblesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin = User.objects.create_superuser(
            username="pattern_bubble_admin",
            email="bubble_admin@example.com",
            password="BubbleAdmin!234",
        )
        cls.brand = Brand.objects.create(name="HYUNDAI")
        cls.model = Model.objects.create(brand=cls.brand, name="TUCSON")
        cls.sub_model = SubModel.objects.create(model=cls.model, name="GLS")

        # Create 105 vehicles once so we have 3 pages (50 per page)
        vehicles = [
            YearRange(
                sub_model=cls.sub_model,
                year_start=1800 + i,
                year_end=1800 + i,
                number_of_seats=5,
                number_of_doors=4,
                layout_code=f"PGBUBBLE-{i:04d}",
            )
            for i in range(1, 106)
        ]
        YearRange.objects.bulk_create(vehicles)

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.admin)

    def test_pagination_bubbles_helper_various_ranges(self):
        from management.views import _get_pagination_bubbles
        # 5 pages, current page 4 -> all numbers shown
        self.assertEqual(_get_pagination_bubbles(4, 5), [1, 2, 3, 4, 5])

        # 10 pages, page 1 -> start window with trailing ellipsis
        self.assertEqual(_get_pagination_bubbles(1, 10), [1, 2, 3, '...', 10])

        # 10 pages, page 10 -> end window with leading ellipsis
        self.assertEqual(_get_pagination_bubbles(10, 10), [1, '...', 8, 9, 10])

        # 20 pages, page 10 -> middle window with both ellipses
        self.assertEqual(_get_pagination_bubbles(10, 20), [1, '...', 8, 9, 10, 11, 12, '...', 20])

    def test_car_details_renders_pagination_bubbles(self):
        response = self.client.get(reverse('car_details') + '?page=2')
        self.assertEqual(response.status_code, 200)
        self.assertIn('pagination_bubbles', response.context)
        self.assertEqual(response.context['pagination_bubbles'], [1, 2, 3, 4, 5, 6])

        content = response.content.decode('utf-8')
        # Active bubble for page 2
        self.assertIn('class="pattern-pagination__bubble is-active"', content)
        self.assertIn('>2</span>', content)

        # Inactive clickable bubbles for page 1 and page 3
        self.assertIn('href="?page=1&amp;subwindow=patterns"', content)
        self.assertIn('href="?page=3&amp;subwindow=patterns"', content)

        # Flanking Prev and Next buttons are present
        self.assertIn('pattern-pagination__control--previous', content)
        self.assertIn('pattern-pagination__control--next', content)

    def test_car_details_pagination_bubbles_preserve_query_params(self):
        response = self.client.get(reverse('car_details') + '?page=2&search=PGBUBBLE&search_by=layout_code')
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # Bubble link for page 1 should include the query parameters
        self.assertIn('page=1&amp;search=PGBUBBLE&amp;search_by=layout_code', content)

    def test_car_details_forms_contain_csrf_and_valid_dom_structure(self):
        response = self.client.get(reverse('car_details'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # add-vehicle-form exists and has csrf token
        self.assertIn('id="add-vehicle-form"', content)
        self.assertIn('name="csrfmiddlewaretoken"', content)

        # inline-add-row contains explicit CSRF token with form="add-vehicle-form"
        self.assertIn('form="add-vehicle-form"', content)

        # tbody does NOT contain invalid <form id="add-vehicle-form" child tags
        tbody_start = content.find('<tbody>')
        tbody_end = content.find('</tbody>')
        self.assertNotEqual(tbody_start, -1)
        self.assertNotEqual(tbody_end, -1)
        tbody_content = content[tbody_start:tbody_end]
        self.assertNotIn('<form id="add-vehicle-form"', tbody_content)
        self.assertNotIn('<form id="edit-vehicle-form-', tbody_content)


class MobileResponsiveDesignTests(TestCase):
    def setUp(self):
        self.client = Client()
        user_model = get_user_model()
        self.admin_user = user_model.objects.create_superuser(
            username='admin_mobile_test',
            email='admin_mobile@test.com',
            password='testpassword123'
        )
        self.client.login(username='admin_mobile_test', password='testpassword123')

        self.brand = Brand.objects.create(name='MobileBrand')
        self.model = Model.objects.create(name='MobileModel', brand=self.brand)
        self.sub_model = SubModel.objects.create(name='Standard', model=self.model)
        self.year = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2021,
            year_end=2024,
            number_of_seats=5,
            number_of_doors=4,
            layout_code='MB001',
            fitting_confirmation='Confirmed'
        )

    def test_base_html_renders_mobile_bottom_navigation_bar(self):
        response = self.client.get(reverse('index'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # Check mobile bottom nav container is present
        self.assertIn('<nav class="mobile-bottom-nav"', content)
        # Check all core tabs
        self.assertIn(reverse('index'), content)
        self.assertIn(reverse('complaint_list'), content)
        self.assertIn(reverse('car_details'), content)
        self.assertIn(reverse('approvals_list'), content)
        self.assertIn(reverse('chat_view'), content)

    def test_car_details_renders_mobile_cards_and_slide_up_sheet(self):
        response = self.client.get(reverse('car_details'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # Verify mobile card presentation td is rendered inside row-view
        self.assertIn('class="mobile-pattern-card-view"', content)
        self.assertIn('pattern-mobile-card', content)
        self.assertIn('pattern-mobile-card__header', content)
        self.assertIn('pattern-mobile-card__chips', content)
        self.assertIn('pattern-mobile-card__actions', content)

        # Verify slide-up bottom sheet is rendered for mobile
        self.assertIn('id="mobilePatternSheetBackdrop"', content)
        self.assertIn('id="mobilePatternSheet"', content)
        self.assertIn('id="mobilePatternSheetForm"', content)
        self.assertIn('openMobilePatternSheet', content)
        self.assertIn('closeMobilePatternSheet', content)

    def test_dashboard_renders_mobile_responsive_elements(self):
        response = self.client.get(reverse('index'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # Check dashboard structure and toggle function
        self.assertIn('dashboard-layout', content)
        self.assertIn('stats-sidebar-section', content)
        self.assertIn('stats-sidebar-list', content)
        self.assertIn('toggleComplaintDetails', content)
        self.assertIn('management/css/dashboard.css', content)
        self.assertIn('workflow-btn-mobile-2', content)

    def test_pattern_master_mobile_optimized_elements(self):
        response = self.client.get(reverse('car_details'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # Mobile toolbar structure
        self.assertIn('pattern-toolbar__header', content)
        self.assertIn('pattern-toolbar__search-row', content)
        self.assertIn('id="mobileFiltersBtn"', content)
        self.assertIn('id="mobileFilterBadge"', content)

        # CSV status row
        self.assertIn('id="csv-selected-status-row"', content)
        self.assertIn('class="vehicle-csv-file-input"', content)

        # Progressive disclosure card elements
        self.assertIn('pattern-mobile-card__summary-grid', content)
        self.assertIn('pattern-card-details-toggle', content)
        self.assertIn('pattern-card-expanded-details', content)
        self.assertIn('pattern-card-more-btn', content)
        self.assertIn('pattern-card-actions-menu', content)

        # Dedicated mobile filters bottom sheet
        self.assertIn('id="mobileFiltersSheetBackdrop"', content)
        self.assertIn('id="mobileFiltersSheet"', content)
        self.assertIn('id="mfSearchBy"', content)
        self.assertIn('id="mfBrand"', content)
        self.assertIn('id="mfModel"', content)
        self.assertIn('id="mfYear"', content)
        self.assertIn('id="mfSubModel"', content)
        self.assertIn('id="mfFitting"', content)
        self.assertIn('id="mfVehicleCountry"', content)
        self.assertIn('id="mfMeasurementCountry"', content)
        self.assertIn('openMobileFiltersSheet', content)
        self.assertIn('closeMobileFiltersSheet', content)
        self.assertIn('applyMobileFilters', content)
        self.assertIn('resetMobileFilters', content)

    def test_admin_panel_renders_mobile_responsive_elements(self):
        response = self.client.get(reverse('admin_panel'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # Verify layout elements
        self.assertIn('erp-layout-container', content)
        self.assertIn('erp-icon-sidebar', content)
        self.assertIn('erp-workspace', content)

        # Verify responsive wrappers in topbar
        self.assertIn('erp-portal-link-text', content)
        self.assertIn('erp-user-name', content)

        # Verify all 7 tabs are present
        self.assertIn('id="tab-dashboard"', content)
        self.assertIn('id="tab-users"', content)
        self.assertIn('id="tab-skus"', content)
        self.assertIn('id="tab-brands"', content)
        self.assertIn('id="tab-master"', content)
        self.assertIn('id="tab-sessions"', content)
        self.assertIn('id="tab-logs"', content)

        # Verify modal checkbox responsive group
        self.assertIn('erp-checkbox-group', content)

        # Verify brands grid responsive class
        self.assertIn('erp-brands-grid', content)

        # Verify smooth scroll logic on tab switch
        self.assertIn('scrollIntoView', content)

    def test_admin_panel_css_contains_mobile_rules(self):
        import os
        from django.conf import settings
        css_path = os.path.join(settings.BASE_DIR, 'management', 'static', 'management', 'css', 'admin-panel.css')
        self.assertTrue(os.path.exists(css_path))
        with open(css_path, 'r', encoding='utf-8') as f:
            css_content = f.read()

        # Check mobile media query blocks
        self.assertIn('@media (max-width: 768px)', css_content)
        self.assertIn('@media (max-width: 480px)', css_content)

        # Check layout overflow trap fix
        self.assertIn('calc(100dvh - 48px)', css_content)
        self.assertIn('scrollbar-width: none', css_content)

        # Check faceted chips scroll
        self.assertIn('.erp-filter-pane > div', css_content)
        self.assertIn('overflow-x: auto', css_content)

        # Check touch momentum scrolling
        self.assertIn('-webkit-overflow-scrolling: touch', css_content)

        # Check mobile search container order and sizing
        self.assertIn('.erp-search-container', css_content)



class PatternMasterSheetImportTests(TestCase):
    CSV = """#,Brand,Model,Year Start,Year End,BR,Sub Model,Doors,Seats,X,First Sample Container,Fitting Confirm
1,TOYOTA,COROLLA,2020,2024,BR1,N1,4,5,X100,,Confirmed
2,TOYOTA,COROLLA,2020,2024,BR2,N1,4,5,X101,Container 1,Pending
"""

    def run_import(self, apply=False, backup_file=None):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'vehicles.csv'
            path.write_text(self.CSV, encoding='utf-8')
            output = StringIO()
            args = [str(path)]
            if apply:
                args.append('--apply')
            if backup_file is not None:
                args.extend(['--backup-file', str(backup_file)])
            call_command('import_pattern_master_csv', *args, stdout=output)
            return output.getvalue()

    def test_import_requires_restorable_backup_before_touching_patterns(self):
        from django.core.management.base import CommandError
        with TemporaryDirectory() as directory:
            with self.assertRaisesMessage(CommandError, 'Restorable backup file'):
                self.run_import(backup_file=Path(directory) / 'missing-backup.json')
        self.assertEqual(YearRange.objects.count(), 0)

    def test_apply_requires_explicit_token_before_touching_patterns(self):
        from django.core.management.base import CommandError
        MasterSetting.objects.create(category='Country', name='GCC')
        MasterSetting.objects.create(category='Country', name='KSA')
        with TemporaryDirectory() as directory:
            backup = Path(directory) / 'verified-backup.json'
            backup.write_text('[{"model":"management.yearrange","pk":1,"fields":{}}]', encoding='utf-8')
            with self.assertRaisesMessage(CommandError, '--confirm-token REPLACE-PATTERNS-OCT17'):
                self.run_import(apply=True, backup_file=backup)
        self.assertEqual(YearRange.objects.count(), 0)


class SkuManagementCompactDesignTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username="sku_test_admin",
            email="sku_admin@example.com",
            password="SkuTestAdmin!234",
        )
        self.client = Client()
        self.client.force_login(self.user)
        self.region = MasterSetting.objects.create(category="Region", name="Middle East")
        for i in range(1, 60):
            SKU.objects.create(
                code=f"SKU-TEST-{i:03d}",
                description=f"Test SKU Description {i}",
                region=self.region,
            )

    def test_add_sku_page_renders_compact_pattern_theme(self):
        response = self.client.get(reverse('add_sku'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('pagination_bubbles', response.context)
        self.assertIn('page_obj', response.context)
        content = response.content.decode('utf-8')
        self.assertIn('sku-workspace', content)
        self.assertIn('sku-toolbar__header', content)
        self.assertIn('sku-table--compact', content)
        self.assertIn('sku-action-btn--edit', content)
        self.assertIn('sku-action-btn--delete', content)
        self.assertIn('pattern-pagination', content)
        self.assertIn('pattern-pagination__bubble is-active', content)

    def test_sku_toolbar_routes_and_pagination(self):
        response = self.client.get(reverse('add_sku'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertIn('id="inlineAddSkuForm"', content)
        self.assertIn('id="btnToggleCsvUpload"', content)
        self.assertIn('id="skuSelectionActions" hidden', content)
        self.assertEqual(len(response.context['skus']), 50)
        first_sku = response.context['skus'][0]
        for action in ('edit', 'delete'):
            url = reverse(f'{action}_sku', args=[first_sku.id])
            self.assertIn(f'data-{action}-url="{url}"', content)
        self.assertEqual(content.count('<td class="sku-unavailable">—</td>'), 500)
        for scope in ('region', 'all'):
            page = self.client.get(reverse('add_sku'), {
                'search_by': scope, 'search': self.region.name, 'page': 2,
            })
            self.assertEqual(list(page.context['skus']), list(SKU.objects.order_by('code')[50:]))
            self.assertContains(page, '<td class="sku-col-num">51</td>')
            self.assertContains(page, 'search_by=' + scope)

    def test_sku_csv_invalid_header_keeps_feedback_and_catalog(self):
        response = self.client.post(reverse('add_sku'), {
            'upload_csv': '1', 'csv_file': SimpleUploadedFile('upload.csv', b'description\n'),
        })
        self.assertIn('csv_file', response.context['upload_form'].errors)
        self.assertContains(response, 'sku-workspace--csv-open')
        self.assertEqual(SKU.objects.count(), 59)

    def test_sku_actions_respect_independent_activity_denials(self):
        profile = self.user.workflow_profile
        profile.activity_permissions = {'sku.delete': 'deny', 'sku.create': 'deny'}
        profile.save(update_fields=['activity_permissions'])
        response = self.client.get(reverse('add_sku'))
        self.assertContains(response, 'data-edit-url="')
        for control in ('btnToggleAddSku', 'btnToggleCsvUpload', 'inlineAddSkuForm', 'skuDeleteForm'):
            self.assertNotContains(response, f'id="{control}"')
        self.assertNotContains(response, 'data-delete-url="')
        profile.activity_permissions = {'sku.edit': 'deny'}
        profile.save(update_fields=['activity_permissions'])
        response = self.client.get(reverse('add_sku'))
        self.assertNotContains(response, 'data-edit-url="')
        self.assertContains(response, 'data-delete-url="')
        self.assertContains(response, 'id="btnToggleCsvUpload"')



class MasterSettingsResponsiveDesignTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username="master_test_admin",
            email="master_admin@example.com",
            password="MasterAdminPass!234",
        )
        self.client = Client()
        self.client.force_login(self.user)
        self.channel = MasterSetting.objects.create(category="Channel", name="Web Portal")
        self.series = MasterSetting.objects.create(category="Series", name="Luxe Edition")

    def test_master_settings_renders_compact_responsive_grid(self):
        response = self.client.get(reverse('master_settings'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('master_settings', response.context)
        content = response.content.decode('utf-8')
        self.assertIn('category-grid', content)
        self.assertIn('category-card', content)
        self.assertIn('category-title-text', content)
        self.assertIn('repeat(4, minmax(0, 1fr))', content)
        self.assertIn('height: fit-content', content)
        self.assertIn('max-height: 210px', content)
        self.assertIn('action-btn edit', content)
        self.assertIn('action-btn delete', content)

    def test_master_settings_crud_create_and_delete(self):
        # Create
        create_res = self.client.post(reverse('master_settings'), {
            'category': 'Material',
            'name': 'Italian Nappa Leather',
        })
        self.assertEqual(create_res.status_code, 302)
        new_setting = MasterSetting.objects.get(name='Italian Nappa Leather', category='Material')
        self.assertIsNotNone(new_setting)

        # Delete
        del_res = self.client.post(reverse('delete_master_setting', args=[new_setting.id]))
        self.assertEqual(del_res.status_code, 302)
        self.assertFalse(MasterSetting.objects.filter(id=new_setting.id).exists())


class AdminPanelUsersSectionTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(username='admin_test', email='admin@test.com', password='password123')
        self.country_exec = User.objects.create_user(username='country_exec', email='ce@test.com', password='password123')
        self.factory_exec = User.objects.create_user(username='factory_exec', email='fe@test.com', password='password123')

        # Exercise normal profile saves so workflow identity and the built-in
        # activity-role binding are initialized together, as in the actual form.
        for user,role in ((self.admin,WorkflowRoles.ADMIN),
                          (self.country_exec,WorkflowRoles.COUNTRY_EXECUTIVE),
                          (self.factory_exec,WorkflowRoles.FACTORY_EXECUTIVE)):
            profile=user.workflow_profile;profile.role=role;profile.save()

    def test_role_counts_populated_for_users_section(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin_panel'), {'section': 'users'})
        self.assertEqual(response.status_code, 200)

        role_counts = response.context['role_counts']
        self.assertEqual(role_counts[WorkflowRoles.COUNTRY_EXECUTIVE], 1)
        self.assertEqual(role_counts[WorkflowRoles.FACTORY_EXECUTIVE], 1)
        self.assertGreaterEqual(role_counts[WorkflowRoles.ADMIN], 1)

        content = response.content.decode('utf-8')
        html_body = content.split('<script>\n    // Faceted')[0]
        self.assertIn('data-filter-val="country_executive"', html_body)
        self.assertIn('data-filter-val="factory_executive"', html_body)
        self.assertIn('erp-user-card', html_body)
        self.assertNotIn('Loading users directory...', html_body)

    def test_role_counts_and_loading_placeholder_for_dashboard_section(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin_panel'), {'section': 'dashboard'})
        self.assertEqual(response.status_code, 200)

        role_counts = response.context['role_counts']
        self.assertEqual(role_counts[WorkflowRoles.COUNTRY_EXECUTIVE], 1)
        self.assertEqual(role_counts[WorkflowRoles.FACTORY_EXECUTIVE], 1)

        html_body = response.content.decode('utf-8').split('<script>\n    // Faceted')[0]
        self.assertIn('Loading users directory...', html_body)
        self.assertNotIn('No users found.', html_body)

    def test_brands_and_skus_counts_and_loading_placeholders(self):
        Brand.objects.create(name='TOYOTA')
        SKU.objects.create(code='SKU-001', description='Test Seat Cover')

        self.client.force_login(self.admin)
        # 1. When on dashboard, brands and skus tabs show loading indicators, not empty messages
        resp_dash = self.client.get(reverse('admin_panel'), {'section': 'dashboard'})
        self.assertEqual(resp_dash.status_code, 200)
        self.assertGreaterEqual(resp_dash.context['total_brands_count'], 1)
        self.assertGreaterEqual(resp_dash.context['total_skus_count'], 1)

        dash_body = resp_dash.content.decode('utf-8').split('<script>\n    // Faceted')[0]
        self.assertIn('Loading vehicle catalog...', dash_body)
        self.assertNotIn('No brands found.', dash_body)
        self.assertIn('Loading SKU catalog...', dash_body)
        self.assertNotIn('No SKUs loaded.', dash_body)
        self.assertNotIn('No SKUs found.', dash_body)

        # 2. When on brands section, brands are loaded and no loading placeholder in body
        resp_brands = self.client.get(reverse('admin_panel'), {'section': 'brands'})
        self.assertEqual(resp_brands.status_code, 200)
        self.assertEqual(len(resp_brands.context['brands']), 1)
        brands_body = resp_brands.content.decode('utf-8').split('<script>\n    // Faceted')[0]
        self.assertIn('TOYOTA', brands_body)

        # 3. When on skus section, skus are loaded and no loading placeholder in body
        resp_skus = self.client.get(reverse('admin_panel'), {'section': 'skus'})
        self.assertEqual(resp_skus.status_code, 200)
        self.assertEqual(len(resp_skus.context['skus']), 1)
        skus_body = resp_skus.content.decode('utf-8').split('<script>\n    // Faceted')[0]
        self.assertIn('SKU-001', skus_body)

    def test_admin_section_pagination_bubbles(self):
        # Create 60 SKUs to trigger pagination (50 per page -> 2 pages)
        SKU.objects.bulk_create([
            SKU(code=f'SKU-BATCH-{i:03d}', description=f'Batch SKU {i}')
            for i in range(1, 61)
        ])

        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin_panel'), {'section': 'skus', 'section_page': 2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['section_pagination_bubbles'], [1, 2])

        content = response.content.decode('utf-8')
        html_body = content.split('<script>\n    // Faceted')[0]
        self.assertIn('pattern-pagination', html_body)
        self.assertIn('pattern-pagination__bubbles', html_body)
        self.assertIn('pattern-pagination__bubble is-active', html_body)
        self.assertIn('pattern-pagination__control--previous', html_body)
        self.assertIn('pattern-pagination__control--next', html_body)
        # Verify old clunky text pagination buttons are not used
        self.assertNotIn('class="btn-erp-new" href="?section=skus', html_body)
        self.assertIn('data-section="skus"', html_body)

    def test_pagination_is_scoped_to_section_and_not_on_dashboard(self):
        SKU.objects.bulk_create([
            SKU(code=f'SKU-TEST-PAG-{i:03d}', description=f'Test SKU {i}')
            for i in range(1, 61)
        ])
        ActivityLog.objects.bulk_create([
            ActivityLog(user=self.admin, action='created', object_type='SKU', object_name=f'SKU-{i}')
            for i in range(1, 61)
        ])
        self.client.force_login(self.admin)

        # 1. Dashboard must never have pagination
        dash_res = self.client.get(reverse('admin_panel'), {'section': 'dashboard'})
        dash_body = dash_res.content.decode('utf-8').split('<script>\n    // Faceted')[0]
        self.assertNotIn('pattern-pagination', dash_body)

        # 2. SKUs section has pagination inside tab-skus
        skus_res = self.client.get(reverse('admin_panel'), {'section': 'skus'})
        skus_body = skus_res.content.decode('utf-8').split('<script>\n    // Faceted')[0]
        tab_skus_html = skus_body.split('id="tab-skus"')[1].split('id="tab-brands"')[0]
        self.assertIn('pattern-pagination', tab_skus_html)
        self.assertIn('data-section="skus"', tab_skus_html)

        # 3. Logs section has pagination inside tab-logs
        logs_res = self.client.get(reverse('admin_panel'), {'section': 'logs'})
        logs_body = logs_res.content.decode('utf-8').split('<script>\n    // Faceted')[0]
        tab_logs_html = logs_body.split('id="tab-logs"')[1].split('</main>')[0]
        self.assertIn('pattern-pagination', tab_logs_html)
        self.assertIn('data-section="logs"', tab_logs_html)

    def test_active_sessions_count_always_available_and_rendered(self):
        self.client.force_login(self.admin)
        for sec in ['dashboard', 'skus', 'sessions', 'brands']:
            resp = self.client.get(reverse('admin_panel'), {'section': sec})
            self.assertEqual(resp.status_code, 200)
            self.assertIn('active_sessions_count', resp.context)
            content = resp.content.decode('utf-8')
            self.assertIn('id="nav-sessions-count"', content)
            self.assertNotIn('Active Sessions (0)', content)

    def test_ajax_edit_user_updates_in_place_and_returns_json_payload(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('edit_user'),
            {
                'user_id': self.country_exec.pk,
                'username': 'country_exec_updated',
                'email': 'ce_updated@test.com',
                'first_name': 'UpdatedFirst',
                'last_name': 'UpdatedLast',
                'phone_number': '+966512345678',
                'role': WorkflowRoles.FACTORY_VIEWER,
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertIn('user', data)
        self.assertEqual(data['user']['username'], 'country_exec_updated')
        self.assertEqual(data['user']['full_name'], 'UpdatedFirst UpdatedLast')
        self.assertEqual(data['user']['email'], 'ce_updated@test.com')
        self.assertEqual(data['user']['role'], WorkflowRoles.FACTORY_VIEWER)

        self.country_exec.refresh_from_db()
        self.assertEqual(self.country_exec.username, 'country_exec_updated')
        self.assertEqual(self.country_exec.email, 'ce_updated@test.com')

    def test_ajax_edit_user_with_new_password_updates_password(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('edit_user'),
            {
                'user_id': self.country_exec.pk,
                'username': 'country_exec',
                'email': 'ce@test.com',
                'first_name': 'CE',
                'last_name': 'User',
                'role': WorkflowRoles.FACTORY_VIEWER,
                'new_password': 'BrandNewPassword!123',
                'confirm_password': 'BrandNewPassword!123',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertTrue(data['user']['password_changed'])

        self.country_exec.refresh_from_db()
        self.assertTrue(self.country_exec.check_password('BrandNewPassword!123'))

    def test_ajax_edit_user_password_mismatch_returns_error(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('edit_user'),
            {
                'user_id': self.country_exec.pk,
                'username': 'country_exec',
                'email': 'ce@test.com',
                'role': WorkflowRoles.COUNTRY_EXECUTIVE,
                'new_password': 'PasswordOne!123',
                'confirm_password': 'PasswordTwo!123',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data['success'])
        self.assertIn('The two password fields did not match.', data['messages'])

    def test_md_approver_can_edit_users_in_admin_panel(self):
        User = get_user_model()
        md_user = User.objects.create_user(username='md_exec', email='md@test.com', password='password123')
        UserProfile.objects.filter(user=md_user).update(role=WorkflowRoles.APPROVER, approval_role=ApprovalRoles.MD)

        self.client.force_login(md_user)
        response = self.client.post(
            reverse('edit_user'),
            {
                'user_id': self.factory_exec.pk,
                'username': 'factory_exec_by_md',
                'email': 'fe_md@test.com',
                'role': WorkflowRoles.FACTORY_EXECUTIVE,
                'is_superuser': 'on',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.factory_exec.refresh_from_db()
        self.assertEqual(self.factory_exec.username, 'factory_exec_by_md')
        self.assertFalse(self.factory_exec.is_superuser)

    def test_ajax_edit_user_with_approver_role_md_saves_successfully(self):
        User = get_user_model()
        md_user = User.objects.create_user(username='existing_md', email='md_exist@test.com', password='password123')
        UserProfile.objects.filter(user=md_user).update(role=WorkflowRoles.APPROVER, approval_role=ApprovalRoles.MD)

        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('edit_user'),
            {
                'user_id': md_user.pk,
                'username': 'shabeervayoli',
                'email': 'shabeer@example.com',
                'first_name': 'Shabeer',
                'last_name': 'Vayoli',
                'role': 'MD',
                'department': 'Audit',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        md_user.refresh_from_db()
        self.assertEqual(md_user.username, 'shabeervayoli')
        self.assertEqual(md_user.workflow_profile.role, WorkflowRoles.APPROVER)
        self.assertEqual(md_user.workflow_profile.approval_role, ApprovalRoles.MD)
        self.assertEqual(data['user']['role'], 'MD')


class ComplaintsListMobileFilterSheetTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(username='admin_filter_test', email='admin_filter@test.com', password='password123')
        UserProfile.objects.filter(user=self.admin).update(role=WorkflowRoles.ADMIN)
        self.channel = MasterSetting.objects.create(category='Channel', name='WhatsApp')
        self.country = MasterSetting.objects.create(category='Country', name='KSA')

    def test_mobile_filter_sheet_elements_rendered_in_complaint_list(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('complaint_list'))
        self.assertEqual(response.status_code, 200)

        content = response.content.decode('utf-8')

        # Check mobile bottom sheet structure
        self.assertIn('id="mobileFiltersSheetBackdrop"', content)
        self.assertIn('class="mobile-sheet-backdrop"', content)
        self.assertIn('id="mobileFiltersSheet"', content)
        self.assertIn('class="mobile-sheet-container"', content)
        self.assertIn('class="mobile-sheet-handle-bar"', content)
        self.assertIn('class="mobile-sheet-handle"', content)
        self.assertIn('class="mobile-sheet-close-btn"', content)
        self.assertIn('id="mobileFiltersSheetTitle"', content)

        # Check all 8 mobile filter fields
        self.assertIn('id="mfcComplaintType"', content)
        self.assertIn('id="mfcChannel"', content)
        self.assertIn('id="mfcPerson"', content)
        self.assertIn('id="mfcCountry"', content)
        self.assertIn('id="mfcStatus"', content)
        self.assertIn('id="mfcPriority"', content)
        self.assertIn('id="mfcFromDate"', content)
        self.assertIn('id="mfcToDate"', content)

        # Check sticky bottom actions
        self.assertIn('id="mfResetBtn"', content)
        self.assertIn('id="mfApplyBtn"', content)
        self.assertIn('Clear Filters', content)
        self.assertIn('Apply Filters', content)

        # Check mobile filter badge on filter-toggle button
        self.assertIn('id="mobileFilterBadge"', content)

        # Check JavaScript functions exist
        self.assertIn('window.openMobileFiltersSheet', content)
        self.assertIn('window.closeMobileFiltersSheet', content)
        self.assertIn('window.clearMobileComplaintFilters', content)
        self.assertIn('window.applyMobileComplaintFilters', content)

        # Check desktop inline filter section is also preserved
        self.assertIn('id="advanced-filter-section"', content)

    def test_complaints_filter_query_preserves_and_applies(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('complaint_list'), {
            'complaint_type': 'pattern',
            'status': 'Open',
            'from_date': '2026-01-01',
            'to_date': '2026-12-31',
        })
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertIn('value="pattern"', content)
        self.assertIn('value="Open"', content)


class DeploymentSettingsTests(SimpleTestCase):
    def test_server_environment_takes_precedence_over_dotenv(self):
        environment = os.environ.copy()
        environment.update({
            'DJANGO_SETTINGS_MODULE': 'fabro_leather.settings',
            'E2E_TESTING': 'True',
            'DEBUG': 'False',
            'DJANGO_SECRET_KEY': 'deployment-check-only-7b6e2f838c6d49f78a35ed2b9c709b41',
        })
        process = subprocess.run(
            [sys.executable, '-c',
             'import json; from django.conf import settings; '
             'print(json.dumps({"debug": settings.DEBUG, '
             '"session_secure": settings.SESSION_COOKIE_SECURE, '
             '"csrf_secure": settings.CSRF_COOKIE_SECURE}))'],
            cwd=settings.BASE_DIR,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertEqual(result, {
            'debug': False,
            'session_secure': True,
            'csrf_secure': True,
        })


class Freelance3DDesignerWorkflowTests(TestCase):
    def setUp(self):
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
        from .models import (
            Brand, Model, SubModel, YearRange,
            PatternDesignFolder, PatternDesignImage,
            WorkflowRoles, ApprovalRoles, UserProfile,
            MasterSetting, Notification, ChatMessage
        )
        self.brand = Brand.objects.create(name='Aero Brand')
        self.model = Model.objects.create(brand=self.brand, name='GTX')
        self.sub_model = SubModel.objects.create(model=self.model, name='Sport')
        self.vehicle = YearRange.objects.create(
            sub_model=self.sub_model,
            year_start=2024,
            year_end=2026,
            number_of_seats=5,
            number_of_doors=4,
            layout_code='GTX-2024',
            serial_number='S1001',
        )
        self.folder = PatternDesignFolder.objects.create(
            name='Seat Cover CAD v1',
            vehicle=self.vehicle,
        )

        # 1. Freelancer user
        self.freelancer = get_user_model().objects.create_user(
            username='freelance_designer_1',
            password='TestPassword123!',
        )
        self.freelance_profile = self.freelancer.workflow_profile
        self.freelance_profile.role = WorkflowRoles.FREELANCE_3D_DESIGNER
        self.freelance_profile.save()

        # 2. Approver: CAD
        self.cad_user = get_user_model().objects.create_user(
            username='cad_approver_1',
            password='TestPassword123!',
        )
        self.cad_profile = self.cad_user.workflow_profile
        self.cad_profile.role = WorkflowRoles.APPROVER
        self.cad_profile.approval_role = ApprovalRoles.CAD
        self.cad_profile.save()

        # 2.5 Approver: PTM
        self.ptm_user = get_user_model().objects.create_user(
            username='ptm_approver_1',
            password='TestPassword123!',
        )
        self.ptm_profile = self.ptm_user.workflow_profile
        self.ptm_profile.role = WorkflowRoles.APPROVER
        self.ptm_profile.approval_role = ApprovalRoles.PTM
        self.ptm_profile.save()

        # 3. Approver: ED
        self.ed_user = get_user_model().objects.create_user(
            username='ed_approver_1',
            password='TestPassword123!',
        )
        self.ed_profile = self.ed_user.workflow_profile
        self.ed_profile.role = WorkflowRoles.APPROVER
        self.ed_profile.approval_role = ApprovalRoles.ED
        self.ed_profile.save()

        # 4. Approver: MD
        self.md_user = get_user_model().objects.create_user(
            username='md_approver_1',
            password='TestPassword123!',
        )
        self.md_profile = self.md_user.workflow_profile
        self.md_profile.role = WorkflowRoles.APPROVER
        self.md_profile.approval_role = ApprovalRoles.MD
        self.md_profile.save()

        # 5. Regular User: Country Executive
        self.country_user = get_user_model().objects.create_user(
            username='country_exec_1',
            password='TestPassword123!',
        )
        self.country_profile = self.country_user.workflow_profile
        self.country_profile.role = WorkflowRoles.COUNTRY_EXECUTIVE
        self.country_profile.save()

        # 6. Admin
        self.admin_user = get_user_model().objects.create_superuser(
            username='super_admin_1',
            password='TestPassword123!',
            email='admin@example.com',
        )

    def test_freelancer_upload_creates_pending_image_and_notifies_approvers(self):
        self.client.force_login(self.freelancer)
        tiny_gif = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        file_obj = SimpleUploadedFile('cad_spec.gif', tiny_gif, content_type='image/gif')

        res = self.client.post(
            reverse('upload_design_images_api', args=[self.folder.id]),
            {'images': [file_obj]}
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['images'][0]['approval_status'], 'pending')

        from .models import PatternDesignImage, Notification
        img = PatternDesignImage.objects.get(id=data['images'][0]['id'])
        self.assertEqual(img.approval_status, 'pending')
        self.assertEqual(img.uploaded_by, self.freelancer)

        # Check notifications for mandatory CAD + PTM only (ED/MD retired for new cycles)
        notif_recipients = set(Notification.objects.filter(notification_type='design_approval').values_list('recipient__username', flat=True))
        self.assertIn(self.cad_user.username, notif_recipients)
        self.assertIn(self.ptm_user.username, notif_recipients)
        self.assertNotIn(self.ed_user.username, notif_recipients)
        self.assertNotIn(self.md_user.username, notif_recipients)
        self.assertNotIn(self.country_user.username, notif_recipients)

    def test_visibility_gating_for_pending_images(self):
        from .models import PatternDesignImage
        tiny_gif = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        file_obj = SimpleUploadedFile('pending_design.gif', tiny_gif, content_type='image/gif')
        img = PatternDesignImage.objects.create(
            folder=self.folder,
            image=file_obj,
            title='pending_design.gif',
            file_size=len(tiny_gif),
            uploaded_by=self.freelancer,
            approval_status='pending',
        )
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.freelancer)

        # 1. Freelancer who uploaded can view
        self.client.force_login(self.freelancer)
        res = self.client.get(reverse('get_design_folder_detail_api', args=[self.folder.id]))
        self.assertEqual(len(res.json()['images']), 1)
        self.assertEqual(res.json()['images'][0]['approval_status'], 'pending')
        self.assertFalse(res.json()['images'][0]['can_approve'])

        # 2. Approver (CAD) can view and approve
        self.client.force_login(self.cad_user)
        res = self.client.get(reverse('get_design_folder_detail_api', args=[self.folder.id]))
        self.assertEqual(len(res.json()['images']), 1)
        self.assertTrue(res.json()['images'][0]['can_approve'])

        # 3. Country Executive CANNOT view unapproved image
        self.client.force_login(self.country_user)
        res = self.client.get(reverse('get_design_folder_detail_api', args=[self.folder.id]))
        self.assertEqual(len(res.json()['images']), 0)

    def test_approve_design_image_api(self):
        from .models import PatternDesignImage, Notification
        tiny_gif = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        file_obj = SimpleUploadedFile('pending_design.gif', tiny_gif, content_type='image/gif')
        img = PatternDesignImage.objects.create(
            folder=self.folder,
            image=file_obj,
            title='pending_design.gif',
            file_size=len(tiny_gif),
            uploaded_by=self.freelancer,
            approval_status='pending',
        )
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.freelancer)

        # Unauthorized user cannot approve
        self.client.force_login(self.country_user)
        res = self.client.post(reverse('approve_design_image_api', args=[img.id]))
        self.assertEqual(res.status_code, 403)

        # CAD approver approves
        self.client.force_login(self.cad_user)
        res = self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['status'], 'success')
        self.assertEqual(res.json()['approval_status'], 'pending')

        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'pending')

        # Legacy ED/MD stages are not required on new CAD+PTM submissions
        self.client.force_login(self.ed_user)
        res_ed = self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})
        self.assertEqual(res_ed.status_code, 400)
        self.client.force_login(self.md_user)
        res_md = self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})
        self.assertEqual(res_md.status_code, 400)

        # PTM approval completes the mandatory CAD+PTM review cycle
        self.client.force_login(self.ptm_user)
        res_ptm = self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})
        self.assertEqual(res_ptm.status_code, 200)
        self.assertEqual(res_ptm.json()['approval_status'], 'approved')

        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'approved')
        self.assertEqual(img.approved_by, self.ptm_user)
        self.assertIsNotNone(img.approved_at)

        repeat_res = self.client.post(reverse('approve_design_image_api', args=[img.id]), {'change_type': 'minor'})
        self.assertEqual(repeat_res.status_code, 409)
        reject_after_approval = self.client.post(
            reverse('reject_design_image_api', args=[img.id]),
            json.dumps({'reason': 'Late objection', 'change_type': 'minor'}),
            content_type='application/json',
        )
        self.assertEqual(reject_after_approval.status_code, 409)
        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'approved')

        # Notification sent to freelancer
        notif = Notification.objects.filter(recipient=self.freelancer, notification_type='design_approval').first()
        self.assertIsNotNone(notif)
        self.assertIn('Review Completed', notif.title)

        # Once approved, regular users can view it
        self.client.force_login(self.country_user)
        res = self.client.get(reverse('get_design_folder_detail_api', args=[self.folder.id]))
        self.assertEqual(len(res.json()['images']), 1)

    def test_reject_design_image_api_dispatches_chat_and_notification(self):
        from .models import PatternDesignImage, Notification, ChatMessage
        tiny_gif = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        file_obj = SimpleUploadedFile('pending_design.gif', tiny_gif, content_type='image/gif')
        img = PatternDesignImage.objects.create(
            folder=self.folder,
            image=file_obj,
            title='leather_cut.gif',
            file_size=len(tiny_gif),
            uploaded_by=self.freelancer,
            approval_status='pending',
        )
        from management.services.design_approvals import submit_design_for_approval
        submit_design_for_approval(img, self.freelancer)

        self.client.force_login(self.ptm_user)

        # Classification is still required when remarks are empty.
        res = self.client.post(
            reverse('reject_design_image_api', args=[img.id]),
            json.dumps({'reason': '   '}),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 400)

        # Valid rejection with reason
        rejection_reason = "Headrest pattern dimensions do not align with 2024 seat frames."
        res = self.client.post(
            reverse('reject_design_image_api', args=[img.id]),
            json.dumps({'reason': rejection_reason, 'change_type': 'major'}),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['status'], 'success')
        self.assertEqual(res.json()['approval_status'], 'rejected')

        img.refresh_from_db()
        self.assertEqual(img.approval_status, 'rejected')
        self.assertEqual(img.rejected_by, self.ptm_user)
        self.assertEqual(img.rejection_reason, rejection_reason)

        # ChatMessage sent to freelancer from PTM approver
        chat_msg = ChatMessage.objects.filter(
            sender=self.ptm_user,
            recipient=self.freelancer,
        ).first()
        self.assertIsNotNone(chat_msg)
        self.assertIn(rejection_reason, chat_msg.message)
        self.assertIn('leather_cut.gif', chat_msg.message)

        # Notification sent to freelancer
        notif = Notification.objects.filter(
            recipient=self.freelancer,
            notification_type='design_approval'
        ).latest('created_at')
        self.assertIn('Review Completed', notif.title)
        self.assertIn(rejection_reason, notif.message)

    def test_freelancer_chat_scoped_to_md_ed_cad_and_admin_only(self):
        from .views import get_sorted_chat_users

        # Freelancer chat users list
        freelancer_chat_users = [x['user'].username for x in get_sorted_chat_users(self.freelancer)]
        self.assertIn(self.cad_user.username, freelancer_chat_users)
        self.assertIn(self.ed_user.username, freelancer_chat_users)
        self.assertIn(self.md_user.username, freelancer_chat_users)
        self.assertIn(self.admin_user.username, freelancer_chat_users)
        self.assertNotIn(self.country_user.username, freelancer_chat_users)

        # Country executive chat users list does not include freelancer
        country_chat_users = [x['user'].username for x in get_sorted_chat_users(self.country_user)]
        self.assertNotIn(self.freelancer.username, country_chat_users)

        # Country executive attempting to send direct message to freelancer gets 403
        self.client.force_login(self.country_user)
        send_res = self.client.post(reverse('chat_send_api'), {
            'recipient_id': self.freelancer.id,
            'message': 'Hello Freelancer',
        })
        self.assertEqual(send_res.status_code, 403)

        # Country executive requesting chat messages with freelancer gets 403
        msg_res = self.client.get(reverse('chat_messages_api', args=[self.freelancer.id]))
        self.assertEqual(msg_res.status_code, 403)

        # CAD approver can chat with freelancer
        self.client.force_login(self.cad_user)
        cad_send_res = self.client.post(reverse('chat_send_api'), {
            'recipient_id': self.freelancer.id,
            'message': 'Hi Freelancer, please check CAD seam details.',
        })
        self.assertEqual(cad_send_res.status_code, 200)

    def test_pattern_master_pending_designs_annotation_and_badge(self):
        from .models import PatternDesignImage
        tiny_gif = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
        file_obj = SimpleUploadedFile('pending_design.gif', tiny_gif, content_type='image/gif')
        img = PatternDesignImage.objects.create(
            folder=self.folder,
            image=file_obj,
            title='pending_design.gif',
            file_size=len(tiny_gif),
            uploaded_by=self.freelancer,
            approval_status='pending',
        )

        # CAD approver visits Pattern Master: has_pending_designs is True
        self.client.force_login(self.cad_user)
        res = self.client.get(reverse('car_details'))
        self.assertEqual(res.status_code, 200)
        car_item = next(c for c in res.context['car_data'] if c['id'] == self.vehicle.id)
        self.assertTrue(car_item['has_pending_designs'])
        self.assertContains(res, 'pending-design-dot')

        # Regular user visits Pattern Master: has_pending_designs is False
        self.client.force_login(self.country_user)
        res = self.client.get(reverse('car_details'))
        self.assertEqual(res.status_code, 200)
        car_item = next(c for c in res.context['car_data'] if c['id'] == self.vehicle.id)
        self.assertFalse(car_item['has_pending_designs'])

        # After approval, pending dot disappears for CAD approver as well
        img.approval_status = 'approved'
        img.save()
        self.client.force_login(self.cad_user)
        res = self.client.get(reverse('car_details'))
        car_item = next(c for c in res.context['car_data'] if c['id'] == self.vehicle.id)
        self.assertFalse(car_item['has_pending_designs'])
