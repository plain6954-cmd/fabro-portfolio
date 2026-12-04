"""Zero-regression protection contract registry and verification suite.

Protects FABRO's behavioral, routing, API serializer, window/subwindow, real-time sync,
RBAC, migration linearity, and cross-module import contracts with zero runtime overhead.
"""
import inspect
from pathlib import Path
import re

from django.contrib.auth import get_user_model
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TestCase
from django.urls import get_resolver, reverse
from rest_framework import serializers as drf_serializers

from management.models import ApprovalRoles, MasterSetting, WorkflowRoles as R
from management.serializers import (
    ColorMasterSerializer,
    ComplaintApprovalSerializer,
    ComplaintListSerializer,
    ComplaintMediaSerializer,
    ComplaintSerializer,
    ComplaintTimelineSerializer,
    DashboardStatsSerializer,
    DriveConflictException,
    MasterSettingSerializer,
    NotificationSerializer,
    SKUSerializer,
    UserSerializer,
    YearRangeSerializer,
)
from management.services.activity_permissions import CATEGORIES, REGISTRY, granted
from management.services.activity_routes import ESSENTIAL_ROUTES, ROUTES
from management.services.role_hierarchy import paths, tree as role_hierarchy_tree, window_keys
from management.services.workflow import can_user_view_approvals, reporting_country_for_user

User = get_user_model()
BASE_DIR = Path(__file__).resolve().parent.parent


PROTECTED_ROOT_URLS = {
    'health_check': 'health/',
    'javascript-catalog': 'jsi18n/',
}

PROTECTED_MANAGEMENT_URLS = {
    'api_login': 'api/auth/login/',
    'api_logout': 'api/auth/logout/',
    'api_register': 'api/auth/register/',
    'api_profile': 'api/user/profile/',
    'api_dashboard': 'api/dashboard/',
    'api_complaints_list_create': 'api/complaints/',
    'api_complaint_detail': 'api/complaints/<str:complaint_id>/',
    'api_factory_review': 'api/complaints/<str:complaint_id>/factory-review/',
    'api_approval_inbox': 'api/approvals/',
    'api_approval_decision': 'api/approvals/<int:approval_id>/decision/',
    'api_start_action': 'api/complaints/<str:complaint_id>/start-action/',
    'api_submit_execution_verification': 'api/complaints/<str:complaint_id>/submit-execution-verification/',
    'api_final_update': 'api/complaints/<str:complaint_id>/final-update/',
    'complaint_media_signed_upload': 'api/complaint-media/sign-upload/',
    'complaint_media_discard_uploads': 'api/complaint-media/discard/',
    'api_notifications': 'api/notifications/',
    'api_notification_read': 'api/notifications/<int:notification_id>/read/',
    'api_skus_list_create': 'api/skus/',
    'api_sku_detail': 'api/skus/<int:pk>/',
    'api_vehicles_list_create': 'api/vehicles/',
    'api_vehicle_detail': 'api/vehicles/<int:pk>/',
    'edit_complaint': 'complaint/edit/<str:complaint_id>/',
    'complaint_media_download': 'complaint/media/<int:media_id>/',
    'factory_review_complaint': 'complaint/factory-review/<str:complaint_id>/',
    'approvals_list': 'approvals/',
    'approval_inbox': 'approvals/inbox/',
    'approval_review': 'approvals/<int:approval_id>/',
    'quick_approval_decision_api': 'api/approvals/quick-decide/<int:approval_id>/',
    'execute_complaint': 'complaint/execute/<str:complaint_id>/',
    'notification_list': 'notifications/',
    'open_notification': 'notifications/<int:notification_id>/open/',
    'mark_all_notifications_read': 'notifications/mark-all-read/',
    'push_subscribe': 'notifications/push/subscribe/',
    'push_unsubscribe': 'notifications/push/unsubscribe/',
    'push_status': 'notifications/push/status/',
    'service_worker': 'sw.js',
    'chat_view': 'chat/',
    'chat_users_api': 'api/chat/users/',
    'chat_messages_api': 'api/chat/messages/<int:user_id>/',
    'chat_send_api': 'api/chat/send/',
    'delete_complaint': 'complaint/delete/<str:complaint_id>/',
    'login': 'login/',
    'logout': 'logout/',
    'logout_success': 'logout-success/',
    'set_portal_language': 'language/set/',
    'complaint_list': 'complaints/',
    'user_activity_state': 'account/activity-access/',
    'profile_settings': 'profile/',
    'index': '',
    'car_details': 'car-details/',
    'delete_car_detail': 'delete-car-detail/<int:year_range_id>/',
    'edit_car_detail': 'edit-car/<int:car_id>/',
    'get_next_pattern_serial_api': 'api/next-pattern-serial/',
    'pattern_vehicle_list_api': 'api/pattern-vehicles/',
    'pattern_vehicle_count_api': 'api/pattern-vehicles/count/',
    'update_fitting_confirmation_api': 'api/year-range/<int:year_range_id>/update-fitting/',
    'update_vehicle_country_api': 'api/year-range/<int:year_range_id>/update-vehicle-country/',
    'update_measurement_country_api': 'api/year-range/<int:year_range_id>/update-measurement-country/',
    'update_drive_api': 'api/year-range/<int:year_range_id>/update-drive/',
    'bulk_delete_patterns_api': 'api/patterns/bulk-delete/',
    'decide_pattern_alteration_api': 'api/pattern-alterations/<int:alteration_id>/decide/',
    'pattern_logs_api': 'api/pattern/<int:year_range_id>/logs/',
    'create_color_api': 'api/colors/',
    'master_colors_api': 'api/colors/master/',
    'update_color_api': 'api/colors/<int:color_id>/update/',
    'delete_color_api': 'api/colors/<int:color_id>/delete/',
    'get_design_folders_api': 'api/design-folders/',
    'create_design_folder_api': 'api/design-folders/create/',
    'get_design_folder_detail_api': 'api/design-folders/<int:folder_id>/',
    'rename_design_folder_api': 'api/design-folders/<int:folder_id>/rename/',
    'delete_design_folder_api': 'api/design-folders/<int:folder_id>/delete/',
    'upload_design_images_api': 'api/design-folders/<int:folder_id>/upload/',
    'upload_vehicle_design_images_api': 'api/vehicles/<int:vehicle_id>/design-images/upload/',
    'update_vehicle_google_drive_api': 'api/vehicles/<int:vehicle_id>/google-drive/',
    'vehicle_drive_links_api': 'api/vehicles/<int:vehicle_id>/drive-links/',
    'delete_vehicle_drive_link_api': 'api/vehicles/drive-links/<int:link_id>/delete/',
    'delete_design_image_api': 'api/design-images/<int:image_id>/delete/',
    'approve_design_image_api': 'api/design-images/<int:image_id>/approve/',
    'reject_design_image_api': 'api/design-images/<int:image_id>/reject/',
    'reset_design_stage_api': 'api/design-images/<int:image_id>/reset-stage/',
    'resubmit_design_image_api': 'api/design-images/<int:image_id>/resubmit/',
    'design_approvals_list': 'design-approvals/',
    'design_approval_detail': 'design-approvals/<int:image_id>/',
    'pattern_design_image_download': 'design-images/<int:image_id>/download/',
    'design_comparison_manifest': 'api/design-images/<int:image_id>/comparison/',
    'design_comparison_file': 'design-images/<int:image_id>/comparison-file/',
    'design_review_voice_audio': 'design-review-voice/<int:voice_id>/',
    'pattern_chat_list_api': 'api/patterns/<int:vehicle_id>/chat/',
    'pattern_chat_send_text_api': 'api/patterns/<int:vehicle_id>/chat/send-text/',
    'pattern_chat_send_voice_api': 'api/patterns/<int:vehicle_id>/chat/send-voice/',
    'pattern_chat_edit_api': 'api/patterns/chat/<int:message_id>/edit/',
    'pattern_chat_delete_api': 'api/patterns/chat/<int:message_id>/delete/',
    'pattern_chat_voice_file': 'patterns/chat/<int:message_id>/voice/',
    'upload_measurement_files_api': 'api/measurement-files/upload/',
    'get_measurement_files_api': 'api/measurement-files/',
    'delete_measurement_file_api': 'api/measurement-files/<int:file_id>/delete/',
    'measurement_file_download': 'measurement-files/<int:file_id>/download/',
    'save_color_selection_api': 'api/pattern-color-selection/save/',
    'list_picked_colors': 'api/picked-colors/',
    'edit_picked_color': 'api/picked-colors/<int:selection_id>/edit/',
    'delete_picked_color': 'api/picked-colors/<int:selection_id>/delete/',
    'picked_color_swatch': 'picked-colors/<int:selection_id>/swatch/',
    'list_picked_color_photos': 'api/picked-colors/<int:selection_id>/photos/',
    'upload_picked_color_photo': 'api/picked-colors/<int:selection_id>/photos/upload/',
    'cancel_picked_color_photo_upload': 'api/picked-colors/<int:selection_id>/photos/cancel/',
    'remove_picked_color_photo': 'api/picked-colors/<int:selection_id>/photos/<int:photo_id>/remove/',
    'picked_color_photo_file': 'picked-colors/<int:selection_id>/photos/<int:photo_id>/file/',
    'color_selection_photo_file': 'color-selections/<int:selection_id>/photos/<int:photo_id>/file/',
    'color_selection_file': 'color-selections/<int:selection_id>/file/',
    'get_color_selection_details_api': 'api/pattern-color-selection/details/',
    'submit_color_decision_api': 'api/pattern-color-selection/decide/',
    'upload_vehicle_photo': 'api/vehicles/<int:vehicle_id>/upload-photo/',
    'master_settings': 'master-settings/',
    'get_material_variants': 'master-settings/materials/<int:setting_id>/variants/',
    'edit_master_setting': 'edit-master-setting/<int:setting_id>/',
    'delete_master_setting': 'delete-master-setting/<int:setting_id>/',
    'add_complaint': 'add-complaint/',
    'get_models': 'api/models/<int:brand_id>/',
    'get_sub_models': 'api/sub_models/<int:model_id>/',
    'get_year_ranges': 'api/year_ranges/<int:sub_model_id>/',
    'get_available_years': 'api/available-years/',
    'get_complaint_type_options': 'api/complaint-types/<str:complaint_type>/',
    'get_filtered_skus': 'api/filtered-skus/',
    'export_complaints': 'export_complaints/',
    'upload_car_csv': 'upload-cars/',
    'add_sku': 'add-sku/',
    'delete_sku': 'delete-sku/<int:sku_id>/',
    'edit_sku': 'edit-sku/<int:sku_id>/',
    'admin_panel': 'admin_panel/',
    'admin_panel_alias': 'admin-panel/',
    'admin_control_tower': 'admin-panel/control-tower/',
    'admin_brand_tree': 'admin-panel/brands/<int:brand_id>/',
    'user_control_data': 'admin-panel/users/control/',
    'user_control_save': 'admin-panel/users/save/',
    'role_control_data': 'admin-panel/roles/control/',
    'role_control_save': 'admin-panel/roles/save/',
    'role_control_delete': 'admin-panel/roles/delete/',
    'edit_user': 'admin-panel/edit-user/',
    'delete_user_photo': 'admin-panel/users/<int:user_id>/photo/',
    'delete_user': 'admin-panel/delete-user/',
    'terminate_session': 'admin-panel/terminate-session/<str:session_key>/',
    'terminate_all_sessions': 'admin-panel/terminate-all-sessions/',
}

PROTECTED_SERIALIZER_FIELDS = {
    DashboardStatsSerializer: {
        'total_complaints', 'open_complaints', 'closed_complaints', 'on_hold_complaints',
        'total_vehicles', 'total_skus', 'total_settings', 'total_master_settings',
    },
    UserSerializer: {
        'id', 'username', 'first_name', 'last_name', 'email', 'is_staff', 'is_superuser',
        'workflow_role', 'approval_role', 'country',
    },
    YearRangeSerializer: {
        'id', 'sub_model', 'sub_model_name', 'year_start', 'year_end', 'number_of_seats',
        'number_of_doors', 'layout_code', 'serial_number', 'drive', 'br', 'x_code',
        'fitting_confirmation', 'vehicle_country', 'measurement_country', 'photo',
        'google_drive_url',
    },
    SKUSerializer: {
        'id', 'code', 'description', 'region', 'region_name',
    },
    ComplaintSerializer: {
        'complaint_id', 'complaint_type', 'workflow_status', 'status', 'priority',
        'date', 'serial_no', 'batch_no', 'shipment_order_no', 'complaint_description',
        'brand', 'brand_name', 'model', 'model_name', 'sub_model', 'sub_model_name',
        'year', 'year_range', 'sku', 'sku_code', 'channel', 'channel_name',
        'country', 'country_name', 'reported_by_name', 'case_sub_category', 'case_type_name',
        'series', 'series_name', 'material', 'material_name', 'media', 'approvals',
        'timeline_events', 'factory_reason', 'factory_action_plan', 'factory_priority',
        'cad_date', 'production_updates_container',
    },
    ComplaintListSerializer: {
        'complaint_id', 'complaint_type', 'workflow_status', 'status', 'priority',
        'date', 'brand_name', 'model_name', 'year_range', 'sku_code',
        'country_name', 'channel_name', 'reported_by_name',
        'complaint_description', 'media_count', 'approval_count',
    },
    ComplaintApprovalSerializer: {
        'id', 'complaint', 'approver_user', 'approver_username', 'approver_role',
        'review_stage', 'approval_round', 'status', 'required', 'comment', 'decided_at',
    },
    ComplaintMediaSerializer: {'id', 'complaint', 'file', 'url', 'is_available'},
    ComplaintTimelineSerializer: {'id', 'complaint', 'user', 'username', 'action_type', 'title', 'description', 'created_at'},
    NotificationSerializer: {'id', 'recipient', 'complaint', 'complaint_id', 'message', 'is_read', 'created_at'},
    ColorMasterSerializer: {
        'id', 'color_code', 'name', 'hex_code', 'pantone_code', 'rgb_code', 'cmyk_code',
        'color_category', 'material_series', 'compatible_models', 'status', 'display_label',
    },
    MasterSettingSerializer: {'id', 'category', 'name'},
}

PROTECTED_VIEW_SIGNATURES = {
    '_visible_design_images_qs': ['user', 'base_qs'],
    '_comparison_visible_files': ['user'],
    '_get_pagination_bubbles': ['current_page', 'total_pages', 'on_each_side', 'on_ends'],
    '_can_user_access_designer_approvals': ['user'],
    '_invalidate_user_authentication': ['user_id'],
}


class RouteAndAPIContractTests(SimpleTestCase):
    def test_root_and_management_urls_not_dropped_or_renamed(self):
        from fabro_leather.urls import urlpatterns as root_patterns
        from management.urls import urlpatterns as mgmt_patterns

        root_map = {p.name: str(p.pattern) for p in root_patterns if getattr(p, 'name', None)}
        for name, expected_route in PROTECTED_ROOT_URLS.items():
            self.assertIn(name, root_map, f'Root URL "{name}" was dropped.')
            self.assertEqual(root_map[name], expected_route, f'Root URL "{name}" route changed.')

        mgmt_map = {}
        for p in mgmt_patterns:
            self.assertTrue(getattr(p, 'name', None), f'Unnamed route in management/urls.py: {p.pattern}')
            self.assertNotIn(p.name, mgmt_map, f'Duplicate management URL name: {p.name}')
            mgmt_map[p.name] = str(p.pattern)

        for name, expected_route in PROTECTED_MANAGEMENT_URLS.items():
            self.assertIn(name, mgmt_map, f'Protected URL "{name}" was dropped or renamed.')
            self.assertEqual(
                mgmt_map[name],
                expected_route,
                f'Protected URL "{name}" pattern changed from "{expected_route}" to "{mgmt_map[name]}".',
            )

        self.assertEqual(reverse('index'), '/')
        self.assertEqual(reverse('car_details'), '/car-details/')
        self.assertEqual(reverse('approvals_list'), '/approvals/')
        self.assertEqual(reverse('api_vehicles_list_create'), '/api/vehicles/')
        self.assertEqual(reverse('api_vehicle_detail', args=[1]), '/api/vehicles/1/')
        self.assertEqual(reverse('api_complaints_list_create'), '/api/complaints/')
        self.assertEqual(reverse('api_complaint_detail', args=['PAT-26070001']), '/api/complaints/PAT-26070001/')

    def test_all_drf_api_routes_resolve(self):
        resolver = get_resolver()
        api_names = [name for name, path in PROTECTED_MANAGEMENT_URLS.items() if path.startswith('api/')]
        self.assertGreaterEqual(len(api_names), 55)
        for name in api_names:
            self.assertIn(name, resolver.reverse_dict, f'API route "{name}" missing from URL resolver.')

    def test_serializer_backward_compatible_fields_and_read_only_locks(self):
        for serializer_cls, required_fields in PROTECTED_SERIALIZER_FIELDS.items():
            with self.subTest(serializer=serializer_cls.__name__):
                instance = serializer_cls()
                actual_fields = set(instance.get_fields().keys())
                missing = required_fields - actual_fields
                self.assertFalse(missing, f'{serializer_cls.__name__} dropped fields: {sorted(missing)}')

        self.assertEqual(DriveConflictException.status_code, 409)
        complaint_ro = set(ComplaintSerializer.Meta.read_only_fields)
        for ro_field in ('complaint_id', 'workflow_status', 'country', 'created_by', 'status'):
            self.assertIn(ro_field, complaint_ro)
        user_ro = set(UserSerializer.Meta.read_only_fields)
        self.assertTrue({'id', 'username', 'is_staff', 'is_superuser'}.issubset(user_ro))
        self.assertIsInstance(YearRangeSerializer().get_fields()['sub_model_name'], drf_serializers.Field)


class WindowAndSyncContractTests(SimpleTestCase):
    def _read_text(self, rel_path):
        full_path = BASE_DIR / rel_path
        self.assertTrue(full_path.exists(), f'Missing protected file: {rel_path}')
        return full_path.read_text(encoding='utf-8')

    def test_car_details_four_subwindows_and_3d_files_rename_contract(self):
        html = self._read_text('management/templates/management/car_details.html')
        for token in (
            'id="subtaskbarBtnPatterns"',
            "switchSubwindow('patterns')",
            'id="tab-pane-pattern-list"',
            'id="subtaskbarBtnColors"',
            "switchSubwindow('colors')",
            'id="tab-pane-color-master"',
            'id="subtaskbarBtn3DStatus"',
            "switchSubwindow('3d-status')",
            'subwindow=3d-status',
            'id="tab-pane-3d-status"',
            'id="subtaskbar3DStatusCount"',
            '3D Files',
            'id="tab-pane-design-options"',
        ):
            self.assertIn(token, html, f'car_details.html missing subwindow contract token: {token}')
        btn_match = re.search(r'id="subtaskbarBtn3DStatus"[\s\S]{0,800}?</button>', html)
        self.assertIsNotNone(btn_match)
        self.assertIn('3D Files', btn_match.group(0))
        self.assertNotIn('3D Status', btn_match.group(0))
        self.assertIn('id="app-content"', html)

    def test_approvals_list_and_admin_panel_contracts(self):
        approvals_html = self._read_text('management/templates/management/approvals_list.html')
        for token in (
            '?stage=plan', '?stage=verification', '?stage=designer', '?stage=colors',
            'Before Execution', 'Verify Execution', 'Designer Uploads', 'New Color Approvals',
        ):
            self.assertIn(token, approvals_html, f'approvals_list.html missing stage token: {token}')

        admin_html = self._read_text('management/templates/management/admin_panel.html')
        for tab in ('dashboard', 'users', 'roles', 'skus', 'brands', 'master', 'sessions', 'logs'):
            self.assertIn(f"switchErpTab('{tab}')", admin_html)
            self.assertIn(f'id="tab-{tab}"', admin_html)

    def test_design_comparison_and_realtime_sync_contracts(self):
        approval_html = self._read_text('management/templates/management/includes/design_comparison_approval.html')
        for token in (
            'data-chat-contract="bug015-voice-preview-v2"',
            'data-design-id=',
            'data-pattern-id=',
            'data-reset-url=',
            'data-pattern-chat-js=',
            'data-pattern-chat-css=',
        ):
            self.assertIn(token, approval_html)

        chat_css = self._read_text('management/static/management/css/pattern_chat.css')
        self.assertIn(':host [hidden]', chat_css)
        self.assertIn('.comparison-pattern-chat-container [hidden]', chat_css)

        base_html = self._read_text('management/templates/management/base.html')
        for token in ("getElementById('app-content')", 'fabroOnPageLoad', 'fabro:before-page-swap', 'fabro:page-ready', 'data-fabro-page-head'):
            self.assertIn(token, base_html)

        self.assertIn('fabroCreatePageScope', self._read_text('static/js/fabro-page.js'))
        activity_js = self._read_text('management/static/management/js/activity_ui.js')
        for token in ('fabroActivityAllowed', 'fabroActivityAccess', 'fabro:access-changed', 'fabro:access-revalidated', 'BroadcastChannel'):
            self.assertIn(token, activity_js)

        self.assertIn('fabroCreateGallerySync', self._read_text('management/static/management/js/gallery_sync.js'))
        chat_js = self._read_text('management/static/management/js/pattern_chat.js')
        for token in ('bug015-voice-preview-v2', 'fabroInitPatternChat', 'POLL_INTERVAL_MS'):
            self.assertIn(token, chat_js)

        status_js = self._read_text('management/static/management/js/design_status.js')
        for token in ('status_count', 'status_fragment', 'subtaskbar3DStatusCount', '3D Files is unavailable'):
            self.assertIn(token, status_js)


class CrossModuleAndMigrationContractTests(SimpleTestCase):
    def test_high_blast_radius_view_symbols_and_signatures_intact(self):
        from management import views

        for symbol_name, expected_params in PROTECTED_VIEW_SIGNATURES.items():
            fn = getattr(views, symbol_name, None)
            self.assertIsNotNone(fn, f'High-blast-radius symbol management.views.{symbol_name} missing.')
            self.assertTrue(callable(fn))
            actual_params = list(inspect.signature(fn).parameters.keys())
            self.assertEqual(actual_params, expected_params)

    def test_migration_linearity_single_leaf_head_and_no_duplicate_numbers(self):
        migrations_dir = BASE_DIR / 'management' / 'migrations'
        files = sorted(
            p.name for p in migrations_dir.iterdir()
            if p.is_file() and re.match(r'^\d{4}_.+\.py$', p.name)
        )
        self.assertTrue(files)
        prefixes = [f[:4] for f in files]
        self.assertEqual(len(prefixes), len(set(prefixes)), f'Duplicate migration numbers: {prefixes}')
        self.assertIn('0060_bug014_admin_approval_reset.py', files)

        loader = MigrationLoader(None, ignore_no_migrations=True)
        leaf_nodes = loader.graph.leaf_nodes('management')
        self.assertEqual(len(leaf_nodes), 1, f'Multiple migration heads found: {leaf_nodes}')
        leaf_app, leaf_name = leaf_nodes[0]
        self.assertEqual(leaf_app, 'management')
        self.assertGreaterEqual(int(leaf_name[:4]), 60)
        ancestors = set(loader.graph.forwards_plan(leaf_nodes[0]))
        self.assertIn(('management', '0060_bug014_admin_approval_reset'), ancestors)
        self.assertIn(('management', '0061_protect_complaint_sku'), ancestors)
        self.assertIn(('management', '0062_sku_attribute_schema'), ancestors)
        self.assertIn(('management', '0063_sku_master_release'), ancestors)
        self.assertIn(('management', '0064_regional_sku_catalog'), ancestors)

    def test_sku_catalog_contract(self):
        from django.db.models import PROTECT
        from management.models import SKU
        from management.services.sku_attributes import ATTRIBUTES

        self.assertEqual(len(ATTRIBUTES), 10)
        targets = []
        for name in ATTRIBUTES:
            field = SKU._meta.get_field(name)
            self.assertTrue(field.null and field.db_constraint and not field.editable)
            self.assertIs(field.remote_field.on_delete, PROTECT)
            targets.append(field.related_model)
        self.assertEqual(len(set(targets)), 9)
        self.assertIs(targets[4], targets[5])
        self.assertTrue(SKU._meta.get_field("format_version").null)
        from django.db.models import F, Q, UniqueConstraint
        from django.db.models.functions import Lower
        self.assertFalse(SKU._meta.get_field("code").unique)
        constraints = {c.name: c for c in SKU._meta.constraints}
        for name, unassigned, expressions in (
            ("sku_region_code_ci", False, (Lower("code"), F("region"))),
            ("sku_unassigned_code_ci", True, (Lower("code"),)),
        ):
            self.assertIsInstance(constraints[name], UniqueConstraint)
            self.assertEqual(constraints[name].condition, Q(region__isnull=unassigned))
            self.assertEqual(constraints[name].expressions, expressions)
        self.assertEqual(set(SKUSerializer().fields), {"id", "code", "description", "region", "region_name"})

    def test_complaint_sku_is_nullable_and_protected(self):
        from django.db.models import PROTECT
        from management.models import Complaint

        field = Complaint._meta.get_field('sku')
        self.assertTrue(field.null and field.blank and field.db_constraint)
        self.assertIs(field.remote_field.on_delete, PROTECT)


class RBACAndHierarchyContractTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.usa = MasterSetting.objects.create(category='Country', name='Contract USA')
        MasterSetting.objects.get_or_create(category='Country', name='India')
        cls.viewer = cls._make_user('contract_viewer', R.FACTORY_VIEWER, country=cls.usa)
        cls.designer = cls._make_user('contract_designer', R.FREELANCE_3D_DESIGNER, country=cls.usa)
        cls.factory_exec = cls._make_user('contract_fe', R.FACTORY_EXECUTIVE, country=cls.usa)
        cls.registrar = cls._make_user('contract_reg', R.FACTORY_COMPLAINT_REGISTRAR, country=cls.usa)
        cls.approver_cad = cls._make_user('contract_cad', R.APPROVER, ApprovalRoles.CAD, country=cls.usa)
        cls.admin = cls._make_user('contract_admin', R.ADMIN, country=cls.usa)
        cls.country_exec = cls._make_user('contract_ce', R.COUNTRY_EXECUTIVE, country=cls.usa)
        cls.country_exec_unset = cls._make_user('contract_ce_unset', R.COUNTRY_EXECUTIVE, country=None)

    @classmethod
    def _make_user(cls, username, role, approval_role='', country=None):
        user = User.objects.create_user(username, f'{username}@example.com', 'StrongContract!123')
        profile = user.workflow_profile
        profile.role = role
        profile.approval_role = approval_role
        profile.country = country
        profile.save()
        return User.objects.get(pk=user.pk)

    def test_activity_registry_routes_and_role_hierarchy_100_percent_invariant(self):
        mapped_paths = paths()
        self.assertEqual(set(mapped_paths.keys()), set(REGISTRY.keys()))
        self.assertEqual(len(mapped_paths), len(REGISTRY))
        self.assertGreaterEqual(len(CATEGORIES), 22)
        self.assertIn('patterns.status', window_keys())
        self.assertIn('admin.roles', window_keys())
        self.assertTrue(role_hierarchy_tree())

        for key, item in REGISTRY.items():
            self.assertIn(key.split('.')[0], dict(CATEGORIES))
            for dep in item.requires:
                self.assertIn(dep, REGISTRY, f'Activity {key} depends on missing key {dep}')

        from management.urls import urlpatterns as mgmt_patterns
        url_names = {p.name for p in mgmt_patterns}
        unmapped = url_names - set(ROUTES.keys()) - set(ESSENTIAL_ROUTES)
        self.assertFalse(unmapped, f'Unmapped routes in activity_routes: {sorted(unmapped)}')

        for route_name, (read_key, write_key) in ROUTES.items():
            if read_key is not None:
                self.assertIn(read_key, REGISTRY, f'ROUTES[{route_name}] read key {read_key} not in REGISTRY')
            if write_key is not None:
                self.assertIn(write_key, REGISTRY, f'ROUTES[{route_name}] write key {write_key} not in REGISTRY')

    def test_factory_viewer_strict_denials(self):
        for key in (
            'workflow.view', 'complaint.create', 'complaint.edit',
            'complaint.delete', 'erp.view', 'users.manage', 'roles.view', 'master.view',
            'design.upload', 'design_approval.approve', 'design_approval.reject', 'design_approval.reset',
        ):
            self.assertFalse(granted(self.viewer, key))
        self.assertFalse(can_user_view_approvals(self.viewer))
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(reverse('approvals_list')).status_code, 403)

    def test_3d_designer_freelancer_isolation(self):
        for key in ('erp.view', 'master.view', 'complaint.create', 'workflow.approve', 'design_approval.reset'):
            self.assertFalse(granted(self.designer, key))
        self.client.force_login(self.designer)
        for stage in ('plan', 'verification', 'colors'):
            self.assertEqual(self.client.get(reverse('approvals_list') + f'?stage={stage}').status_code, 403)

    def test_non_country_executive_india_reporting_rule(self):
        for non_ce in (self.viewer, self.designer, self.factory_exec, self.registrar, self.approver_cad, self.admin):
            country = reporting_country_for_user(non_ce)
            self.assertEqual(country.name.lower(), 'india', f'{non_ce.username} must report under India.')
        self.assertEqual(reporting_country_for_user(self.country_exec).pk, self.usa.pk)
        with self.assertRaises(PermissionError):
            reporting_country_for_user(self.country_exec_unset)
