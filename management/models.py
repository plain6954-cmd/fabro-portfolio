import os
import uuid
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.core.files.storage import default_storage
from django.db import IntegrityError, models, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


class WorkflowRoles:
    COUNTRY_EXECUTIVE = 'country_executive'
    FACTORY_VIEWER = 'factory_viewer'
    FACTORY_EXECUTIVE = 'factory_executive'
    FACTORY_COMPLAINT_REGISTRAR = 'factory_complaint_registrar'
    APPROVER = 'approver'
    ADMIN = 'admin'
    FREELANCE_3D_DESIGNER = 'freelance_3d_designer'

    CHOICES = [
        (COUNTRY_EXECUTIVE, _('Country Executive')),
        (FACTORY_VIEWER, _('Factory Viewer')),
        (FACTORY_EXECUTIVE, _('Factory Executive')),
        (FACTORY_COMPLAINT_REGISTRAR, _('Factory Complaint Registrar')),
        (APPROVER, _('Approver')),
        (ADMIN, _('Admin')),
        (FREELANCE_3D_DESIGNER, _('3D Designer Freelancer')),
    ]


class ApprovalRoles:
    PM = 'PM'
    OM = 'OM'
    CAD = 'CAD'
    ED = 'ED'
    MD = 'MD'
    PTM = 'PTM'

    CHOICES = [
        (PM, 'PM'),
        (OM, 'OM'),
        (CAD, 'CAD'),
        (ED, 'ED'),
        (MD, 'MD'),
        (PTM, 'PTM'),
    ]


class ComplaintTypes:
    PATTERN = 'pattern'
    PRODUCTION = 'production'
    QUALITY = 'quality'
    LINE = 'line'

    CHOICES = [
        (PATTERN, _('Pattern Complaint')),
        (PRODUCTION, _('Production Complaint')),
        (QUALITY, _('Quality Complaint')),
        (LINE, _('Factory Complaint')),
    ]

    PREFIXES = {
        PATTERN: 'PAT',
        PRODUCTION: 'PRO',
        QUALITY: 'QUA',
        LINE: 'FAC',
    }

    HISTORICAL_PREFIXES = {
        LINE: ('LIN', 'LINE'),
    }

    @classmethod
    def get_prefixes(cls, complaint_type):
        current = cls.PREFIXES.get(complaint_type)
        historical = cls.HISTORICAL_PREFIXES.get(complaint_type, ())
        return (current,) + historical if current else historical


COMPLAINT_TYPE_MASTER_CATEGORIES = {
    ComplaintTypes.PATTERN: 'Pattern Complaint Type',
    ComplaintTypes.PRODUCTION: 'Production Complaint Type',
    ComplaintTypes.QUALITY: 'Quality Complaint Type',
    ComplaintTypes.LINE: 'Factory Complaint Type',
}


def complaint_type_master_category(complaint_type):
    return COMPLAINT_TYPE_MASTER_CATEGORIES.get(complaint_type)


def complaint_type_from_master_setting(setting):
    if not setting:
        return None
    category_to_type = {
        category: complaint_type
        for complaint_type, category in COMPLAINT_TYPE_MASTER_CATEGORIES.items()
    }
    return category_to_type.get(setting.category)


class WorkflowStatuses:
    SUBMITTED = 'submitted'
    ASSIGNED_TO_FACTORY = 'assigned_to_factory'
    FACTORY_REVIEW = 'factory_review'
    AWAITING_APPROVAL = 'awaiting_approval'
    PARTIALLY_APPROVED = 'partially_approved'
    REWORK_REQUIRED = 'rework_required'
    APPROVED = 'approved'
    ACTION_IN_PROGRESS = 'action_in_progress'
    AWAITING_EXECUTION_VERIFICATION = 'awaiting_execution_verification'
    EXECUTION_PARTIALLY_VERIFIED = 'execution_partially_verified'
    PENDING_FINAL_UPDATE = 'pending_final_update'
    CLOSED = 'closed'
    ON_HOLD = 'on_hold'

    CHOICES = [
        (SUBMITTED, _('Submitted')),
        (ASSIGNED_TO_FACTORY, _('Assigned to Factory')),
        (FACTORY_REVIEW, _('Factory Review')),
        (AWAITING_APPROVAL, _('Awaiting Approval')),
        (PARTIALLY_APPROVED, _('Partially Approved')),
        (REWORK_REQUIRED, _('Rework Required')),
        (APPROVED, _('Approved')),
        (ACTION_IN_PROGRESS, _('Action In Progress')),
        (AWAITING_EXECUTION_VERIFICATION, _('Awaiting Execution Verification')),
        (EXECUTION_PARTIALLY_VERIFIED, _('Execution Partially Verified')),
        (PENDING_FINAL_UPDATE, _('Pending Final Update')),
        (CLOSED, _('Closed')),
        (ON_HOLD, _('On Hold')),
    ]


class FactoryPriorities:
    LOW = 'low'
    MEDIUM = 'medium'
    TOP = 'top'

    CHOICES = [
        (LOW, _('Low')),
        (MEDIUM, _('Medium')),
        (TOP, _('Top')),
    ]


class DecisionStatuses:
    PENDING = 'pending'
    APPROVED = 'approved'
    REJECTED = 'rejected'
    SUPERSEDED = 'superseded'

    CHOICES = [
        (PENDING, _('Pending')),
        (APPROVED, _('Approved')),
        (REJECTED, _('Rejected')),
        (SUPERSEDED, _('Superseded')),
    ]


class ApprovalStages:
    INITIAL = 'initial'
    RECONSIDERATION = 'reconsideration'
    EXECUTION_VERIFICATION = 'execution_verification'

    CHOICES = [
        (INITIAL, _('Initial approval')),
        (RECONSIDERATION, _('Rejection reconsideration')),
        (EXECUTION_VERIFICATION, _('Execution verification')),
    ]


def infer_complaint_type(type_name):
    value = (type_name or '').strip().lower()
    if 'line' in value or 'factory' in value:
        return ComplaintTypes.LINE
    if 'quality' in value:
        return ComplaintTypes.QUALITY
    if 'production' in value:
        return ComplaintTypes.PRODUCTION
    return ComplaintTypes.PATTERN

class Brand(models.Model):
    name = models.CharField(max_length=100, unique=True)
    logo = models.ImageField(upload_to='brand_logos/', blank=True, null=True)

    def __str__(self):
        return self.name

class Model(models.Model):
    brand = models.ForeignKey(Brand, on_delete=models.CASCADE, related_name="models")
    name = models.CharField(max_length=100)

    class Meta:
        unique_together = ('brand', 'name')  # Ensure models are unique within each brand

    def __str__(self):
        return self.name

class SubModel(models.Model):
    model = models.ForeignKey(Model, on_delete=models.CASCADE, related_name="submodels", null=True, blank=True)
    name = models.CharField(max_length=100)

    class Meta:
        unique_together = ('model', 'name')

    def __str__(self):
        return self.name

def get_country_letter(country):
    if not country:
        return 'S'  # Default Saudi Arabia
    name = getattr(country, 'name', str(country)).strip()
    if not name or name == '-':
        return 'S'
    clean = name.lower()
    if clean in ('ksa', 'saudi arabia', 'saudi', 'kingdom of saudi arabia', 'gcc'):
        return 'S'
    if clean in ('uae', 'united arab emirates'):
        return 'U'
    if clean in ('usa', 'united states', 'united states of america'):
        return 'U'
    if clean in ('india',):
        return 'I'
    for ch in name:
        if ch.isalpha():
            return ch.upper()
    return 'S'


def format_pattern_serial(num, country=None):
    letter = get_country_letter(country)
    if isinstance(num, str):
        val_str = num.strip()
        if val_str:
            import re
            digits = re.findall(r'\d+', val_str)
            if digits:
                int_val = int(digits[0])
                match_letter = re.match(r'^([A-Za-z])', val_str)
                if match_letter and not country:
                    letter = match_letter.group(1).upper()
                return f"{letter}{int_val:04d}"
    try:
        int_val = int(num)
        return f"{letter}{int_val:04d}"
    except (ValueError, TypeError):
        return f"{letter}0001"


def get_next_pattern_serial(country=None, exclude_id=None):
    letter = get_country_letter(country)
    qs = YearRange.objects.filter(serial_number__startswith=letter)
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    max_num = 0
    import re
    # Imported serials are not guaranteed to be padded consistently. Inspect
    # every matching value so a short, high serial cannot be skipped.
    for s in qs.values_list('serial_number', flat=True).iterator(chunk_size=2000):
        digits = re.findall(r'\d+', s)
        if digits:
            val = int(digits[0])
            if val > max_num:
                max_num = val
    return f"{letter}{max_num + 1:04d}"


class YearRange(models.Model):
    sub_model = models.ForeignKey(SubModel, on_delete=models.CASCADE, related_name="year_ranges")
    serial_number = models.CharField(max_length=50, blank=True, default='', verbose_name=_('Serial Number'))
    year_start = models.PositiveSmallIntegerField(null=True, blank=True)
    year_end = models.PositiveSmallIntegerField(null=True, blank=True)
    br = models.CharField(max_length=20, blank=True, default='', verbose_name=_('BR'))
    number_of_seats = models.PositiveSmallIntegerField(null=True, blank=True)
    number_of_doors = models.PositiveSmallIntegerField(null=True, blank=True)
    layout_code = models.CharField(max_length=100, unique=True, null=True, blank=True)
    x_code = models.CharField(max_length=100, blank=True, default='', verbose_name=_('X-Code'))
    fitting_confirmation = models.CharField(max_length=100, blank=True, default='', verbose_name=_('Fitting Confirmation'))
    drive = models.CharField(max_length=10, blank=True, default='', verbose_name=_('Drive'))
    vehicle_country = models.ForeignKey('MasterSetting', on_delete=models.SET_NULL, null=True, blank=True, related_name='year_ranges_by_vehicle_country')
    measurement_country = models.ForeignKey('MasterSetting', on_delete=models.SET_NULL, null=True, blank=True, related_name='year_ranges_by_measurement_country')
    google_drive_url = models.URLField(max_length=500, blank=True, default='', verbose_name=_('Google Drive URL'))
    photo = models.ImageField(upload_to='vehicle_photos/', blank=True, null=True, verbose_name=_('Vehicle Photograph'))

    def save(self, *args, **kwargs):
        country = self.measurement_country or self.vehicle_country
        expected_letter = get_country_letter(country)
        clean_serial = (self.serial_number or '').strip()

        needs_auto = False
        if not clean_serial or clean_serial.lower() in ('auto', '-', 'none', 'null'):
            needs_auto = True
        else:
            import re
            match = re.match(r'^([A-Za-z])', clean_serial)
            if not match or match.group(1).upper() != expected_letter:
                needs_auto = True
            else:
                formatted = format_pattern_serial(clean_serial, country)
                if YearRange.objects.filter(serial_number=formatted).exclude(pk=self.pk).exists():
                    needs_auto = True
                else:
                    self.serial_number = formatted

        if needs_auto:
            self.serial_number = get_next_pattern_serial(country, exclude_id=self.pk)

        if not self.layout_code:
            base = (self.x_code or '').strip()
            if base and not YearRange.objects.filter(layout_code=base).exclude(pk=self.pk).exists():
                self.layout_code = base
        super().save(*args, **kwargs)

    def __str__(self):
        start = self.year_start if self.year_start is not None else ''
        end = self.year_end if self.year_end is not None else ''
        if start and end:
            return f" {start} - {end}"
        elif start:
            return f" {start}"
        elif end:
            return f" {end}"
        return ""

    @property
    def photograph_url(self):
        if self.photo:
            try:
                return self.photo.url
            except Exception:
                pass
        direct = self.direct_design_images.filter(approval_status='approved').order_by('-uploaded_at').first()
        if not direct:
            direct = self.direct_design_images.order_by('-uploaded_at').first()
        if direct and direct.image:
            try:
                return direct.image.url
            except Exception:
                pass
        return ''

class SKUAttribute(models.Model):
    """Only released, active entries are eligible for new selections."""
    name = models.CharField(max_length=255)
    source_key = models.CharField(max_length=100, unique=True, editable=False)
    source_page = models.PositiveSmallIntegerField()
    active = models.BooleanField(default=False)

    class Meta:
        abstract = True

    def __str__(self):
        return self.name


class SKUVehicle(SKUAttribute):
    code = models.CharField(max_length=2, unique=True)


class SKUMaterial(SKUAttribute):
    code = models.CharField(max_length=1, unique=True)


class SKUEmbroidery(SKUAttribute):
    code = models.CharField(max_length=1, unique=True)


class SKUSeatType(SKUAttribute):
    code = models.CharField(max_length=1, unique=True)


class SKUColour(SKUAttribute):
    code = models.CharField(max_length=2, unique=True)
    historical_code = models.CharField(max_length=2, blank=True)


class SKUModelStart(SKUAttribute):
    code = models.CharField(max_length=2)
    YEAR = "year"
    UNIVERSAL = "universal"
    kind = models.CharField(max_length=9, choices=[(YEAR, "Year"), (UNIVERSAL, "Universal")])
    year = models.PositiveSmallIntegerField(null=True, blank=True, unique=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["kind", "code"], name="sku_start_kind_code"),
            models.CheckConstraint(
                condition=(models.Q(kind="year", year__isnull=False)
                           | models.Q(kind="universal", year__isnull=True, code="00")),
                name="sku_start_kind_year",
            ),
        ]


class SKUSeries(SKUAttribute):
    code = models.CharField(max_length=1, unique=True)


class SKUSeatCount(SKUAttribute):
    code = models.CharField(max_length=1, unique=True)
    count = models.PositiveSmallIntegerField(unique=True)


class SKUMeasurement(SKUAttribute):
    code = models.CharField(max_length=2, unique=True)


def _sku_reference(model):
    return models.ForeignKey(model, on_delete=models.PROTECT, related_name="+",
                             null=True, blank=True, editable=False)


class SKU(models.Model):
    code = models.CharField(max_length=100)
    description = models.CharField(max_length=255, blank=True, null=True)
    region = models.ForeignKey('MasterSetting', on_delete=models.SET_NULL, null=True, blank=True, related_name='skus_by_region')
    # NULL is the legacy format. Nothing is inferred from existing strings.
    format_version = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    vehicle = _sku_reference(SKUVehicle)
    material = _sku_reference(SKUMaterial)
    embroidery = _sku_reference(SKUEmbroidery)
    seat_type = _sku_reference(SKUSeatType)
    primary_colour = _sku_reference(SKUColour)
    secondary_colour = _sku_reference(SKUColour)
    model_start = _sku_reference(SKUModelStart)
    series = _sku_reference(SKUSeries)
    seats = _sku_reference(SKUSeatCount)
    measurement = _sku_reference(SKUMeasurement)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                models.functions.Lower("code"), "region", condition=models.Q(region__isnull=False),
                name="sku_region_code_ci", violation_error_message="This SKU code already exists in this region.",
            ),
            models.UniqueConstraint(
                models.functions.Lower("code"), condition=models.Q(region__isnull=True),
                name="sku_unassigned_code_ci", violation_error_message="This SKU code already exists without a region.",
            ),
        ]

    def clean(self):
        super().clean()
        from .services.sku_attributes import validate_sku

        validate_sku(self)

    def __str__(self):
        return self.code


class MasterSetting(models.Model):
    CATEGORY_CHOICES = [
        ('Channel', _('Channel')),
        ('Country', _('Country')),
        ('Reported By', _('Reported By')),
        ('Pattern Complaint Type', _('Pattern Complaint Types')),
        ('Production Complaint Type', _('Production Complaint Types')),
        ('Quality Complaint Type', _('Quality Complaint Types')),
        ('Factory Complaint Type', _('Factory Complaint Types')),
        ('Series', _('Series')),
        ('Material', _('Material')),
        ('Region', _('Region')),
    ]

    category = models.CharField(max_length=50, choices=CATEGORY_CHOICES)
    name = models.CharField(max_length=100)
    class Meta:
        unique_together = ('category', 'name')

    def __str__(self):
        return self.name


class MaterialVariant(models.Model):
    material = models.ForeignKey(
        MasterSetting,
        on_delete=models.CASCADE,
        related_name='variants',
        limit_choices_to={'category': 'Material'}
    )
    name = models.CharField(max_length=100)
    display_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'id']
        unique_together = ('material', 'name')

    def __str__(self):
        return f"{self.material.name} - {self.name}"


class ActivityRole(models.Model):
    """Activity defaults only; never a replacement for workflow identity."""
    name = models.CharField(max_length=150)
    name_key = models.CharField(max_length=450, unique=True, editable=False)
    short_name = models.CharField(max_length=20, blank=True)
    system_code = models.CharField(max_length=40, unique=True, null=True, blank=True, editable=False)
    permissions = models.JSONField(default=dict, blank=True)
    windows = models.JSONField(default=dict, blank=True)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ('name_key',)

    def save(self, *args, **kwargs):
        self.name = self.name.strip()
        self.name_key = self.name.casefold()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class RoleAccessAudit(models.Model):
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='role_access_changes')
    role = models.ForeignKey(ActivityRole, null=True, on_delete=models.SET_NULL, related_name='audit_records')
    action = models.CharField(max_length=30)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class UserProfile(models.Model):
    LANGUAGE_CHOICES = [
        ('en', 'English'),
        ('ar', 'العربية'),
        ('hi', 'हिन्दी'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='workflow_profile')
    role = models.CharField(max_length=30, choices=WorkflowRoles.CHOICES, default=WorkflowRoles.FACTORY_VIEWER)
    country = models.ForeignKey(
        MasterSetting,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        limit_choices_to={'category': 'Country'},
        related_name='workflow_users'
    )
    department = models.CharField(max_length=100, blank=True)
    phone_number = models.CharField(max_length=30, blank=True)
    approval_role = models.CharField(max_length=10, choices=ApprovalRoles.CHOICES, blank=True)
    can_receive_factory_assignments = models.BooleanField(default=False)
    # Missing entries inherit role defaults; no existing roles/groups are rewritten.
    activity_permissions = models.JSONField(default=dict, blank=True)
    activity_role = models.ForeignKey(ActivityRole, null=True, blank=True, on_delete=models.PROTECT, related_name='members')
    photo = models.ImageField(upload_to='profile_photos/', null=True, blank=True)
    preferred_language = models.CharField(
        max_length=5,
        choices=LANGUAGE_CHOICES,
        default='en',
    )
    timezone = models.CharField(
        max_length=64,
        default='Asia/Kolkata',
        blank=True,
    )

    @property
    def avatar_url(self):
        if self.photo:
            try:
                return self.photo.url
            except Exception:
                return None
        return None

    @property
    def country_flag_url(self):
        # Country executives are scoped to their configured country. Every other
        # role reports for India, regardless of any legacy profile-country value.
        if self.role == WorkflowRoles.COUNTRY_EXECUTIVE:
            country = self.country
        else:
            country = None

        if self.role == WorkflowRoles.COUNTRY_EXECUTIVE and not country:
            return None
        country_name = country.name.strip().lower() if country else 'india'
        mapping = {
            'ksa': 'sa',
            'saudi arabia': 'sa',
            'india': 'in',
            'usa': 'us',
            'united states': 'us',
            'united states of america': 'us',
            'uae': 'ae',
            'united arab emirates': 'ae',
            'thailand': 'th',
            'malaysia': 'my',
            'germany': 'de',
            'united kingdom': 'gb',
            'uk': 'gb',
        }
        code = mapping.get(country_name)
        if not code:
            code = country_name[:2]
        return f"https://flagcdn.com/w40/{code}.png"

    class Meta:
        ordering = ['user__username']

    @property
    def display_role(self):
        if self.role == WorkflowRoles.APPROVER and self.approval_role:
            return self.approval_role
        return self.get_role_display() or 'User'

    @property
    def activity_role_value(self):
        if self.activity_role_id:
            return self.activity_role.system_code or f'activity:{self.activity_role_id}'
        return self.approval_role if self.role == WorkflowRoles.APPROVER else self.role

    @property
    def activity_role_label(self):
        return self.activity_role.name if self.activity_role_id else self.display_role

    @property
    def net_role_display(self):
        return self.display_role

    def __str__(self):
        return f"{self.user.username} - {self.display_role}"

    def save(self, *args, **kwargs):
        """Keep the profile country authoritative, even for non-form callers."""
        # Bind new legacy accounts to one built-in activity role. Custom activity
        # roles never follow workflow-identity changes automatically.
        code = self.approval_role if self.role == WorkflowRoles.APPROVER and self.approval_role else self.role
        current_role = self.activity_role if self.activity_role_id else None
        if current_role is None or (current_role.system_code and current_role.system_code != code and not self.user.is_superuser):
            binding = ActivityRole.objects.filter(system_code=WorkflowRoles.ADMIN if self.user.is_superuser and current_role is None else code).first()
            if binding:
                self.activity_role = binding
                if kwargs.get('update_fields') is not None:
                    kwargs['update_fields'] = set(kwargs['update_fields']) | {'activity_role'}
        if self.role != WorkflowRoles.COUNTRY_EXECUTIVE:
            india, _ = MasterSetting.objects.get_or_create(
                category='Country', name='India'
            )
            self.country = india
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = set(update_fields) | {'country'}
        super().save(*args, **kwargs)


class ComplaintQuerySet(models.QuerySet):
    def _remap_kwargs(self, kwargs):
        new_kwargs = {}
        for k, v in kwargs.items():
            if k == 'batch_order':
                new_kwargs['batch_no'] = v
            elif k.startswith('batch_order__'):
                new_kwargs['batch_no__' + k[len('batch_order__'):]] = v
            else:
                new_kwargs[k] = v
        return new_kwargs

    def filter(self, *args, **kwargs):
        return super().filter(*args, **self._remap_kwargs(kwargs))

    def get(self, *args, **kwargs):
        return super().get(*args, **self._remap_kwargs(kwargs))

    def exclude(self, *args, **kwargs):
        return super().exclude(*args, **self._remap_kwargs(kwargs))


class Complaint(models.Model):
    objects = ComplaintQuerySet.as_manager()
    complaint_id = models.CharField(primary_key=True, max_length=20, unique=True, editable=False)
    complaint_type = models.CharField(max_length=20, choices=ComplaintTypes.CHOICES, default=ComplaintTypes.PATTERN, db_index=True)
    workflow_status = models.CharField(max_length=40, choices=WorkflowStatuses.CHOICES, default=WorkflowStatuses.SUBMITTED, db_index=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_complaints')
    assigned_factory_executive = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_factory_complaints'
    )
    date = models.DateField(auto_now_add=False, db_index=True)
    channel = models.ForeignKey(
        'management.MasterSetting',
        on_delete=models.SET_NULL,
        null=True,
        limit_choices_to={'category': 'Channel'},
        related_name="complaints_as_channel"
    )
    country = models.ForeignKey(
        'management.MasterSetting',
        on_delete=models.SET_NULL,
        null=True,
        limit_choices_to={'category': 'Country'},
        related_name="complaints_as_country"
    )
    person = models.ForeignKey(
        'management.MasterSetting',
        on_delete=models.SET_NULL,
        null=True,
        limit_choices_to={'category': 'Reported By'},
        related_name="complaints_as_person"
    )
    case_sub_category = models.ForeignKey(
        'management.MasterSetting',
        on_delete=models.SET_NULL,
        null=True,
        limit_choices_to={'category__in': list(COMPLAINT_TYPE_MASTER_CATEGORIES.values())},
        related_name="complaints_as_case_sub_category"
    )
    series = models.ForeignKey(
        'management.MasterSetting',
        on_delete=models.SET_NULL,
        null=True,
        limit_choices_to={'category': 'Series'},
        related_name="complaints_as_series"
    )
    material = models.ForeignKey(
        'management.MasterSetting',
        on_delete=models.SET_NULL,
        null=True,
        limit_choices_to={'category': 'Material'},
        related_name="complaints_as_material"
    )
    sku = models.ForeignKey(SKU, on_delete=models.PROTECT, null=True, blank=True, related_name="complaints")
    brand = models.ForeignKey('management.Brand', on_delete=models.SET_NULL, null=True)
    model = models.ForeignKey('management.Model', on_delete=models.SET_NULL, null=True)
    sub_model = models.ForeignKey('management.SubModel', on_delete=models.SET_NULL, null=True, blank=True)
    year = models.ForeignKey('management.YearRange', on_delete=models.SET_NULL, null=True)
    status = models.CharField(max_length=10, choices=[('Open', _('Open')), ('Closed', _('Closed')), ('On Hold', _('On Hold'))], default='Open', db_index=True)
    priority = models.CharField(max_length=10, choices=[('High', _('High')), ('Medium', _('Medium')), ('Low', _('Low'))], default='Medium', db_index=True)
    complaint_description = models.TextField(default="Not Provided")
    serial_no = models.CharField(max_length=100, blank=False, default='')
    batch_no = models.CharField(max_length=100, blank=True, default='')
    shipment_order_no = models.CharField(max_length=100, blank=True, null=True, default='')
    justification_from_factory = models.TextField(blank=True, null=True, default="Not Provided")
    action_from_factory = models.TextField(blank=True, null=True,  default="Not Provided")
    cad_date = models.DateField(auto_now_add=False, null=True, blank=True)
    updated_order_no = models.CharField(max_length=100, blank=True, null=True)

    def __init__(self, *args, **kwargs):
        if 'batch_order' in kwargs and 'batch_no' not in kwargs:
            kwargs['batch_no'] = kwargs.pop('batch_order')
        super().__init__(*args, **kwargs)

    @property
    def batch_order(self):
        return self.batch_no

    @batch_order.setter
    def batch_order(self, value):
        self.batch_no = value
    factory_reason = models.TextField(blank=True, null=True)
    factory_action_plan = models.TextField(blank=True, null=True)
    factory_priority = models.CharField(max_length=10, choices=FactoryPriorities.CHOICES, blank=True)
    execution_notes = models.TextField(blank=True, null=True)
    production_updates_container = models.TextField(blank=True, null=True)
    factory_review_started_at = models.DateTimeField(null=True, blank=True)
    last_submitted_for_approval_at = models.DateTimeField(null=True, blank=True)
    fully_approved_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='closed_complaints')

    class Meta:
        indexes = [
            models.Index(fields=['country', 'workflow_status', '-date'], name='idx_cmp_country_flow_date'),
            models.Index(fields=['assigned_factory_executive', 'workflow_status'], name='idx_cmp_factory_flow'),
            models.Index(fields=['created_by', '-date'], name='idx_cmp_creator_date'),
            models.Index(fields=['complaint_type', '-date'], name='idx_cmp_type_date'),
        ]

    def _build_next_complaint_id(self):
        target_date = self.date or timezone.now().date()
        if isinstance(target_date, str):
            from django.utils.dateparse import parse_date
            parsed = parse_date(target_date)
            if parsed:
                target_date = parsed
            else:
                target_date = timezone.now().date()
        date_str = target_date.strftime('%d%m%Y')
        type_prefix = ComplaintTypes.PREFIXES.get(
            self.complaint_type,
            ComplaintTypes.PREFIXES[ComplaintTypes.PATTERN],
        )
        base_seq = Complaint.objects.filter(
            complaint_type=self.complaint_type,
            date=target_date
        ).count() + 1
        seq = base_seq
        while True:
            candidate = f"{type_prefix}-{seq}{date_str}"
            if not Complaint.objects.filter(pk=candidate).exists():
                return candidate
            seq += 1

    def save(self, *args, **kwargs):
        if self.case_sub_category_id and not self.complaint_type:
            self.complaint_type = infer_complaint_type(self.case_sub_category.name)

        if not self.date:
            self.date = timezone.now().date()

        if self.complaint_id:
            return super().save(*args, **kwargs)

        # Concurrent submissions can calculate the same daily sequence. Retry
        # only when that generated primary key was the conflicting value.
        for attempt in range(5):
            candidate = self._build_next_complaint_id()
            self.complaint_id = candidate
            try:
                with transaction.atomic():
                    return super().save(*args, **kwargs)
            except IntegrityError:
                if not Complaint.objects.filter(pk=candidate).exists():
                    raise
                self.complaint_id = ''
        raise IntegrityError('Unable to allocate a unique complaint ID after several retries.')

    def __str__(self):
        return self.complaint_id

def media_upload_path(instance, filename):
    return f'complaint_media/complaint_{instance.complaint.complaint_id}/{filename}'

class ComplaintMedia(models.Model):
    complaint = models.ForeignKey(Complaint, on_delete=models.CASCADE, related_name='media_files')
    file = models.CharField()

    @property
    def storage_name(self):
        value = (self.file or '').strip()
        if not value or value.startswith(('https://', 'http://')):
            return ''
        media_prefix = settings.MEDIA_URL.rstrip('/') + '/'
        return value[len(media_prefix):] if value.startswith(media_prefix) else value.lstrip('/')

    @property
    def url(self):
        value = (self.file or '').strip()
        if not value:
            return ''
        if value.startswith(('https://', 'http://')):
            return value
        if settings.USE_S3_STORAGE and self.pk:
            return reverse('complaint_media_download', args=[self.pk])
        try:
            return default_storage.url(self.storage_name)
        except (NotImplementedError, ValueError):
            return ''

    @property
    def is_available(self):
        value = (self.file or '').strip()
        if not value:
            return False
        if value.startswith(('https://', 'http://')):
            return True

        if settings.USE_S3_STORAGE:
            return True
        media_root = Path(settings.MEDIA_ROOT).resolve()
        candidate = (media_root / self.storage_name).resolve()
        try:
            candidate.relative_to(media_root)
        except ValueError:
            return False
        return candidate.is_file()

    def __str__(self):
        return os.path.basename(self.file)


def complaint_media_upload_expiry():
    ttl = getattr(settings, 'S3_SIGNED_UPLOAD_TTL_SECONDS', 7200)
    return timezone.now() + timedelta(seconds=ttl)


class ComplaintMediaUploadBatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='complaint_media_upload_batches')
    complaint = models.ForeignKey(
        Complaint,
        on_delete=models.CASCADE,
        related_name='media_upload_batches',
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(default=complaint_media_upload_expiry)

    class Meta:
        indexes = [models.Index(fields=['user', 'expires_at'])]


class ComplaintMediaUpload(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        ATTACHED = 'attached', 'Attached'
        REJECTED = 'rejected', 'Rejected'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch = models.ForeignKey(
        ComplaintMediaUploadBatch,
        on_delete=models.CASCADE,
        related_name='uploads',
    )
    complaint = models.ForeignKey(
        Complaint,
        on_delete=models.SET_NULL,
        related_name='verified_media_uploads',
        null=True,
        blank=True,
    )
    storage_path = models.CharField(max_length=500, unique=True)
    original_name = models.CharField(max_length=255)
    expected_size = models.PositiveBigIntegerField()
    expected_content_type = models.CharField(max_length=100)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    attached_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['status', 'created_at'])]


class ComplaintApproval(models.Model):
    complaint = models.ForeignKey(Complaint, on_delete=models.CASCADE, related_name='approvals')
    approval_round = models.PositiveIntegerField(default=1)
    review_stage = models.CharField(
        max_length=30,
        choices=ApprovalStages.CHOICES,
        default=ApprovalStages.INITIAL,
    )
    trigger_approval = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reconsideration_approvals',
    )
    approver_role = models.CharField(max_length=10, choices=ApprovalRoles.CHOICES)
    approver_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='complaint_approvals')
    required = models.BooleanField(default=True)
    status = models.CharField(max_length=10, choices=DecisionStatuses.CHOICES, default=DecisionStatuses.PENDING)
    comment = models.TextField(blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('complaint', 'approval_round', 'approver_role')
        ordering = ['complaint_id', 'approval_round', 'approver_role']
        indexes = [
            models.Index(fields=['approver_user', 'status'], name='idx_approval_user_status'),
            models.Index(fields=['approver_user', 'status', 'review_stage'], name='idx_appr_user_state_stage'),
            models.Index(fields=['complaint', 'approval_round', 'review_stage'], name='idx_appr_cmp_round_stage'),
        ]

    def __str__(self):
        return f"{self.complaint_id} - {self.approver_role} - {self.status}"


class ComplaintTimeline(models.Model):
    complaint = models.ForeignKey(Complaint, on_delete=models.CASCADE, related_name='timeline_events')
    action_type = models.CharField(max_length=50)
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='complaint_timeline_events')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"{self.complaint_id} - {self.title}"


class PatternAlteration(models.Model):
    ACTION_CHOICES = [
        ('update', _('Update Pattern')),
        ('delete', _('Delete Pattern')),
        ('bulk_delete', _('Bulk Delete Patterns')),
    ]
    STATUS_CHOICES = [
        ('pending', _('Pending Approval')),
        ('approved', _('Approved')),
        ('rejected', _('Rejected')),
    ]
    requested_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='pattern_alterations')
    action_type = models.CharField(max_length=20, choices=ACTION_CHOICES)
    pattern_ids = models.JSONField(default=list)
    summary = models.TextField()
    payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_alterations')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.action_type} by {self.requested_by.username} ({self.status})"


class Notification(models.Model):
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='workflow_notifications')
    complaint = models.ForeignKey(Complaint, on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    alteration = models.ForeignKey(PatternAlteration, on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    design_image = models.ForeignKey('PatternDesignImage', on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    color_selection = models.ForeignKey('PatternColorSelection', on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    title = models.CharField(max_length=150)
    message = models.TextField(blank=True)
    notification_type = models.CharField(max_length=50, default='workflow')
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['recipient', 'is_read'], name='idx_notif_recipient_read'),
            models.Index(fields=['recipient', '-created_at'], name='idx_notif_recipient_created'),
        ]

    def __str__(self):
        return f"{self.recipient.username} - {self.title}"


class ComplaintEditLog(models.Model):
    complaint = models.ForeignKey(Complaint, on_delete=models.CASCADE, related_name='edit_logs')
    edited_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='complaint_edits')
    field_name = models.CharField(max_length=100)
    old_value = models.TextField(blank=True)
    new_value = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.complaint_id} - {self.field_name}"


class PatternEditLog(models.Model):
    year_range = models.ForeignKey('YearRange', on_delete=models.SET_NULL, null=True, blank=True, related_name='edit_logs')
    pattern_serial = models.CharField(max_length=50, blank=True, default='')
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='pattern_edits')
    action = models.CharField(max_length=50, default='updated')
    summary = models.CharField(max_length=255, blank=True)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Pattern {self.year_range_id} {self.action} by {self.user}"

# Activity Log Model

class ActivityLog(models.Model):
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    action = models.CharField(max_length=100)
    object_type = models.CharField(max_length=100)
    object_name = models.CharField(max_length=255)
    timestamp = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.timestamp} - {self.user} - {self.action} {self.object_type} {self.object_name}"


class ChatMessage(models.Model):
    sender = models.ForeignKey(User, on_delete=models.CASCADE, related_name='sent_chat_messages')
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='received_chat_messages')
    complaint = models.ForeignKey(Complaint, on_delete=models.SET_NULL, null=True, blank=True, related_name='chat_messages')
    message = models.TextField()
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['sender', 'recipient', 'created_at'], name='idx_chat_participants_time'),
            models.Index(fields=['recipient', 'is_read'], name='idx_chat_recipient_read'),
            models.Index(fields=['recipient', 'sender', '-created_at'], name='idx_chat_incoming_time'),
            models.Index(fields=['recipient', '-created_at'], condition=models.Q(is_read=False), name='idx_chat_unread_time'),
        ]

    def __str__(self):
        return f"Chat from {self.sender.username} to {self.recipient.username} at {self.created_at}"


class PatternDesignFolder(models.Model):
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    vehicle = models.ForeignKey('YearRange', on_delete=models.CASCADE, null=True, blank=True, related_name='design_folders')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='design_folders')

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['vehicle', '-created_at'], name='idx_design_folder_vehicle')]

    def __str__(self):
        return self.name

    @property
    def image_count(self):
        return self.images.count()

    def get_preview_images(self):
        return self.images.all()[:4]


class PatternDesignImage(models.Model):
    folder = models.ForeignKey(PatternDesignFolder, on_delete=models.CASCADE, null=True, blank=True, related_name='images')
    vehicle = models.ForeignKey(YearRange, on_delete=models.CASCADE, null=True, blank=True, related_name='direct_design_images')
    image = models.FileField(upload_to='pattern_designs/%Y/%m/',
    max_length=500
    )
    thumbnail = models.FileField(upload_to='pattern_design_thumbnails/%Y/%m/',max_length=500, blank=True, default='')
    title = models.CharField(max_length=255, blank=True, default='')
    file_size = models.PositiveIntegerField(default=0)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='uploaded_design_images')
    client_upload_key = models.CharField(max_length=120, null=True, blank=True, unique=True, editable=False)
    APPROVAL_CHOICES = [
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]
    approval_status = models.CharField(
        max_length=20,
        choices=APPROVAL_CHOICES,
        default='approved',
        db_index=True,
    )
    approved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_design_images',
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    rejected_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='rejected_design_images',
    )
    rejected_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default='')
    completed_at = models.DateTimeField(null=True, blank=True)
    designer_remarks = models.TextField(blank=True, default='')
    is_reference = models.BooleanField(default=False, db_index=True)
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    deleted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='deleted_design_images',
    )

    class Meta:
        ordering = ['-uploaded_at']
        indexes = [
            models.Index(fields=['vehicle', 'folder', '-uploaded_at'], name='idx_design_image_vehicle'),
            models.Index(fields=['approval_status', '-uploaded_at'], name='idx_design_img_approval'),
            models.Index(fields=['is_deleted', '-uploaded_at'], name='idx_design_img_deleted'),
        ]

    def __str__(self):
        if self.title:
            return self.title
        if self.folder:
            return f"Design Image {self.pk} in {self.folder.name}"
        if self.vehicle:
            return f"Design Image {self.pk} for Vehicle {self.vehicle_id}"
        return f"Design Image {self.pk}"

    @property
    def is_pdf(self):
        return bool(self.image and self.image.name.lower().endswith('.pdf'))

    @property
    def latest_approval(self):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('approval_requests')
        if prefetched is not None:
            return max(prefetched, key=lambda approval: approval.cycle, default=None)
        return self.approval_requests.order_by('-cycle').first()

    @property
    def current_cad_status(self):
        appr = self.latest_approval
        return appr.cad_status if appr else ('approved' if self.approval_status == 'approved' else 'pending')

    @property
    def current_cad_comment(self):
        appr = self.latest_approval
        return appr.cad_comment if appr else ''

    @property
    def current_cad_change_type(self):
        appr = self.latest_approval
        return appr.cad_change_type if appr else ''

    @property
    def current_ed_status(self):
        appr = self.latest_approval
        return appr.ed_status if appr else ('approved' if self.approval_status == 'approved' else 'pending')

    @property
    def current_ed_comment(self):
        appr = self.latest_approval
        return appr.ed_comment if appr else ''

    @property
    def current_ed_change_type(self):
        appr = self.latest_approval
        return appr.ed_change_type if appr else ''

    @property
    def current_md_status(self):
        appr = self.latest_approval
        return appr.md_status if appr else ('not_required' if self.approval_status == 'approved' else 'pending')

    @property
    def current_md_comment(self):
        appr = self.latest_approval
        return appr.md_comment if appr else ''

    @property
    def current_md_change_type(self):
        appr = self.latest_approval
        return appr.md_change_type if appr else ''

    @property
    def current_ptm_status(self):
        appr = self.latest_approval
        return appr.ptm_status if appr else ('approved' if self.approval_status == 'approved' else 'pending')

    @property
    def current_ptm_comment(self):
        appr = self.latest_approval
        return appr.ptm_comment if appr else ''

    @property
    def current_ptm_change_type(self):
        appr = self.latest_approval
        return appr.ptm_change_type if appr else ''


class PatternDesignApproval(models.Model):
    SKIPPED_UPLOADER = 'skipped_uploader'

    @staticmethod
    def review_status_label(status):
        if status == PatternDesignApproval.SKIPPED_UPLOADER:
            return _('Skipped — Uploader')
        if status == 'not_required':
            return _('Not required (historical)')
        return status.replace('_', ' ').title()

    def get_cad_status_display(self):
        return self.review_status_label(self.cad_status)

    def get_ed_status_display(self):
        return self.review_status_label(self.ed_status)

    def get_md_status_display(self):
        return self.review_status_label(self.md_status)

    def get_ptm_status_display(self):
        return self.review_status_label(self.ptm_status)

    design_image = models.ForeignKey(
        PatternDesignImage,
        on_delete=models.CASCADE,
        related_name='approval_requests',
    )
    designer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='designer_approval_requests',
    )
    cycle = models.PositiveIntegerField(default=1)
    STATUS_CHOICES = [
        ('pending', 'Pending Review'),
        ('partially_approved', 'Partially Approved'),
        ('approved', 'Approved'),
        ('rejected', 'Changes Required'),
    ]
    status = models.CharField(
        max_length=25,
        choices=STATUS_CHOICES,
        default='pending',
        db_index=True,
    )

    cad_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cad_design_reviews',
    )
    cad_status = models.CharField(max_length=20, default='pending')
    cad_comment = models.TextField(blank=True, default='')
    cad_change_type = models.CharField(max_length=20, blank=True, default='')
    cad_decided_at = models.DateTimeField(null=True, blank=True)

    ed_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ed_design_reviews',
    )
    ed_status = models.CharField(max_length=20, default='pending')
    ed_comment = models.TextField(blank=True, default='')
    ed_change_type = models.CharField(max_length=20, blank=True, default='')
    ed_decided_at = models.DateTimeField(null=True, blank=True)

    md_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='md_design_reviews',
    )
    md_status = models.CharField(max_length=20, default='pending')
    md_comment = models.TextField(blank=True, default='')
    md_change_type = models.CharField(max_length=20, blank=True, default='')
    md_decided_at = models.DateTimeField(null=True, blank=True)

    ptm_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ptm_design_reviews',
    )
    ptm_status = models.CharField(max_length=20, default='pending')
    ptm_comment = models.TextField(blank=True, default='')
    ptm_change_type = models.CharField(max_length=20, blank=True, default='')
    ptm_decided_at = models.DateTimeField(null=True, blank=True)

    submitted_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-submitted_at']
        unique_together = [('design_image', 'cycle')]
        indexes = [
            models.Index(fields=['design_image', 'cycle'], name='idx_design_appr_cycle'),
            models.Index(fields=['status', '-submitted_at'], name='idx_design_appr_status'),
        ]

    def __str__(self):
        return f"PatternDesignApproval(image={self.design_image_id}, cycle={self.cycle}, status={self.status})"

    @property
    def active_transition(self):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('workflow_transitions')
        if prefetched is not None:
            for item in sorted(prefetched, key=lambda row: (row.transitioned_at, row.pk), reverse=True):
                if not item.is_rolled_back:
                    return item
            return None
        return self.workflow_transitions.filter(rollback_record__isnull=True).order_by('-transitioned_at', '-pk').first()



class VoiceNoteQuerySet(models.QuerySet):
    """Prevent bulk modification or deletion of reset-archived voice notes."""

    def update(self, **kwargs):
        if self.filter(archived_by_reset__isnull=False).exists():
            raise PermissionDenied(_('Archived design review voice notes are immutable and cannot be modified.'))
        return super().update(**kwargs)

    def delete(self):
        if self.filter(archived_by_reset__isnull=False).exists():
            raise PermissionDenied(_('Archived design review voice notes are immutable and cannot be deleted.'))
        return super().delete()


class VoiceNoteManager(models.Manager.from_queryset(VoiceNoteQuerySet)):
    pass


class DesignReviewVoiceNote(models.Model):
    approval = models.ForeignKey(PatternDesignApproval, on_delete=models.CASCADE, related_name='voice_notes')
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    reviewer_name = models.CharField(max_length=255)
    stage = models.CharField(max_length=3, choices=[('CAD', 'CAD'), ('PTM', 'PTM'), ('ED', 'ED'), ('MD', 'MD')])
    file = models.FileField(upload_to='private_design_voice_notes/')
    duration_ms = models.PositiveIntegerField()
    waveform = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    archived_by_reset = models.ForeignKey(
        'DesignApprovalResetAudit',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='archived_voice_notes',
    )
    archived_decided_at = models.DateTimeField(null=True, blank=True)

    objects = VoiceNoteManager()

    class Meta:
        ordering = ['created_at', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['approval', 'stage'],
                condition=models.Q(archived_by_reset__isnull=True),
                name='uniq_active_design_review_voice_stage',
            )
        ]

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            was_archived = DesignReviewVoiceNote.objects.filter(
                pk=self.pk, archived_by_reset__isnull=False,
            ).exists()
            if was_archived:
                raise PermissionDenied(_('Archived design review voice notes are immutable and cannot be modified.'))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.archived_by_reset_id is not None or (
            self.pk
            and DesignReviewVoiceNote.objects.filter(
                pk=self.pk, archived_by_reset__isnull=False,
            ).exists()
        ):
            raise PermissionDenied(_('Archived design review voice notes are immutable and cannot be deleted.'))
        return super().delete(*args, **kwargs)


class ImmutableTransitionQuerySet(models.QuerySet):
    """Block ORM bulk mutations and deletions on immutable transition ledger records."""

    def update(self, **kwargs):
        raise PermissionDenied(_('Historical workflow transition evidence is immutable and cannot be updated.'))

    def delete(self):
        raise PermissionDenied(_('Historical workflow transition evidence is immutable and cannot be deleted.'))


class ImmutableTransitionManager(models.Manager.from_queryset(ImmutableTransitionQuerySet)):
    pass


class DesignWorkflowTransition(models.Model):
    """Append-only snapshot of an unfinished legacy CAD/ED/MD cycle transitioned to CAD/PTM."""

    approval = models.ForeignKey(
        PatternDesignApproval,
        on_delete=models.PROTECT,
        related_name='workflow_transitions',
    )
    design_image = models.ForeignKey(
        PatternDesignImage,
        on_delete=models.PROTECT,
        related_name='workflow_transitions',
    )
    cycle = models.PositiveIntegerField()
    execution_id = models.CharField(max_length=64, db_index=True)
    transitioned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='performed_design_transitions',
    )
    transitioned_by_username = models.CharField(max_length=150, blank=True, default='')
    transitioned_at = models.DateTimeField(default=timezone.now)
    source_workflow = models.CharField(max_length=20, default='cad_ed_md')
    target_workflow = models.CharField(max_length=20, default='cad_ptm')
    reopened_from_legacy_rejection = models.BooleanField(default=False)

    previous_status = models.CharField(max_length=25)
    previous_image_approval_status = models.CharField(max_length=20)
    previous_image_title = models.CharField(max_length=255, blank=True, default='')
    previous_image_name = models.CharField(max_length=500, blank=True, default='')
    previous_image_file_size = models.BigIntegerField(null=True, blank=True)
    previous_thumbnail_name = models.CharField(max_length=500, blank=True, default='')
    previous_image_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='+',
    )
    previous_image_approved_at = models.DateTimeField(null=True, blank=True)
    previous_image_rejected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='+',
    )
    previous_image_rejected_at = models.DateTimeField(null=True, blank=True)
    previous_image_rejection_reason = models.TextField(blank=True, default='')

    previous_cad_status = models.CharField(max_length=20)
    previous_cad_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='+',
    )
    previous_cad_reviewer_name = models.CharField(max_length=255, blank=True, default='')
    previous_cad_decided_at = models.DateTimeField(null=True, blank=True)
    previous_cad_comment = models.TextField(blank=True, default='')
    previous_cad_change_type = models.CharField(max_length=20, blank=True, default='')

    previous_ptm_status = models.CharField(max_length=20)
    previous_ptm_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='+',
    )
    previous_ptm_decided_at = models.DateTimeField(null=True, blank=True)
    previous_ptm_comment = models.TextField(blank=True, default='')
    previous_ptm_change_type = models.CharField(max_length=20, blank=True, default='')

    previous_ed_status = models.CharField(max_length=20)
    previous_ed_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='+',
    )
    previous_ed_reviewer_name = models.CharField(max_length=255, blank=True, default='')
    previous_ed_decided_at = models.DateTimeField(null=True, blank=True)
    previous_ed_comment = models.TextField(blank=True, default='')
    previous_ed_change_type = models.CharField(max_length=20, blank=True, default='')

    previous_md_status = models.CharField(max_length=20)
    previous_md_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='+',
    )
    previous_md_reviewer_name = models.CharField(max_length=255, blank=True, default='')
    previous_md_decided_at = models.DateTimeField(null=True, blank=True)
    previous_md_comment = models.TextField(blank=True, default='')
    previous_md_change_type = models.CharField(max_length=20, blank=True, default='')

    voice_notes_snapshot = models.JSONField(default=list, blank=True)
    pre_snapshot_sha256 = models.CharField(max_length=64)
    post_snapshot_sha256 = models.CharField(max_length=64)

    objects = ImmutableTransitionManager()

    class Meta:
        ordering = ['-transitioned_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['approval', 'execution_id'],
                name='uniq_design_transition_approval_exec',
            ),
        ]

    @property
    def is_rolled_back(self):
        try:
            return self.rollback_record is not None
        except ObjectDoesNotExist:
            return False

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            raise PermissionDenied(_('DesignWorkflowTransition records are immutable and cannot be modified.'))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionDenied(_('DesignWorkflowTransition records are immutable and cannot be deleted.'))


class DesignWorkflowTransitionRollback(models.Model):
    """Append-only rollback audit record linked to an immutable DesignWorkflowTransition."""

    transition = models.OneToOneField(
        DesignWorkflowTransition,
        on_delete=models.PROTECT,
        related_name='rollback_record',
    )
    execution_id = models.CharField(max_length=64, db_index=True)
    rolled_back_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='performed_design_rollbacks',
    )
    rolled_back_by_username = models.CharField(max_length=150, blank=True, default='')
    rolled_back_at = models.DateTimeField(default=timezone.now)
    backup_sha256 = models.CharField(max_length=64)
    conflict_mode = models.CharField(max_length=32, default='strict')

    objects = ImmutableTransitionManager()

    class Meta:
        ordering = ['-rolled_back_at', '-pk']

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            raise PermissionDenied(_('DesignWorkflowTransitionRollback records are immutable and cannot be modified.'))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionDenied(_('DesignWorkflowTransitionRollback records are immutable and cannot be deleted.'))


class DesignApprovalResetAudit(models.Model):
    """Append-only immutable audit log of administrator stage approval resets."""

    STAGE_CHOICES = [
        ('CAD', 'CAD'),
        ('PTM', 'PTM'),
        ('ED', 'ED'),
        ('MD', 'MD'),
    ]

    approval = models.ForeignKey(
        PatternDesignApproval,
        on_delete=models.PROTECT,
        related_name='reset_audits',
    )
    design_image = models.ForeignKey(
        PatternDesignImage,
        on_delete=models.PROTECT,
        related_name='approval_reset_audits',
    )
    cycle = models.PositiveIntegerField()
    stage = models.CharField(max_length=10, choices=STAGE_CHOICES)
    execution_id = models.CharField(max_length=64, db_index=True)

    reset_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='performed_design_resets',
    )
    reset_by_username = models.CharField(max_length=150)
    reset_at = models.DateTimeField(default=timezone.now)
    reason = models.TextField(blank=True, default='')

    previous_status = models.CharField(max_length=20)
    previous_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='+',
    )
    previous_reviewer_name = models.CharField(max_length=255, blank=True, default='')
    previous_decided_at = models.DateTimeField(null=True, blank=True)
    previous_comment = models.TextField(blank=True, default='')
    previous_change_type = models.CharField(max_length=20, blank=True, default='')

    previous_overall_status = models.CharField(max_length=25)
    previous_image_approval_status = models.CharField(max_length=20)
    new_overall_status = models.CharField(max_length=25)
    new_image_approval_status = models.CharField(max_length=20)

    preserved_voice_notes = models.JSONField(default=list, blank=True)
    pre_snapshot_sha256 = models.CharField(max_length=64)
    post_snapshot_sha256 = models.CharField(max_length=64)

    objects = ImmutableTransitionManager()

    class Meta:
        ordering = ['reset_at', 'pk']
        indexes = [
            models.Index(fields=['approval', 'cycle', 'reset_at'], name='idx_design_reset_cycle'),
            models.Index(fields=['design_image', '-reset_at'], name='idx_design_reset_img'),
        ]

    @property
    def previous_status_label(self):
        return PatternDesignApproval.review_status_label(self.previous_status)

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            raise PermissionDenied(_('DesignApprovalResetAudit records are immutable and cannot be modified.'))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionDenied(_('DesignApprovalResetAudit records are immutable and cannot be deleted.'))


class PatternChatMessage(models.Model):
    pattern = models.ForeignKey(
        'YearRange',
        on_delete=models.CASCADE,
        related_name='chat_messages',
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='pattern_chat_messages',
    )
    message = models.TextField(blank=True, default='')
    voice_file = models.FileField(upload_to='private_pattern_chat_voice/', blank=True, null=True)
    voice_duration_ms = models.PositiveIntegerField(null=True, blank=True)
    voice_waveform = models.JSONField(default=list, blank=True)
    is_edited = models.BooleanField(default=False)
    edited_at = models.DateTimeField(null=True, blank=True)
    is_deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['created_at', 'pk']
        indexes = [
            models.Index(fields=['pattern', 'created_at'], name='idx_pat_chat_pat_created'),
        ]

    def __str__(self):
        return f"PatternChatMessage(id={self.pk}, pattern={self.pattern_id}, sender={self.sender_id})"


class PatternChatMessageAudit(models.Model):
    message = models.ForeignKey(
        PatternChatMessage,
        on_delete=models.CASCADE,
        related_name='audit_logs',
    )
    action = models.CharField(max_length=20)  # 'edited', 'deleted'
    previous_text = models.TextField(blank=True, default='')
    new_text = models.TextField(blank=True, default='')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='pattern_chat_audits',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class PushSubscription(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='push_subscriptions',
    )
    endpoint = models.TextField(unique=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    user_agent = models.CharField(max_length=500, blank=True, default='')
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    failure_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'is_active'], name='idx_push_user_active'),
        ]

    def __str__(self):
        return f"PushSubscription(user={self.user_id}, active={self.is_active})"


class VehicleDriveLink(models.Model):
    vehicle = models.ForeignKey(YearRange, on_delete=models.CASCADE, related_name='drive_links')
    url = models.URLField(max_length=500, verbose_name=_('Drive URL'))
    title = models.CharField(max_length=255, blank=True, default='', verbose_name=_('Title / Description'))
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_drive_links',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['vehicle', '-created_at'], name='idx_v_drive_link_created'),
        ]

    def __str__(self):
        return self.title or self.url


class ColorMaster(models.Model):
    STATUS_CHOICES = [
        ('Active', _('Active')),
        ('Sampling', _('Sampling')),
        ('Discontinued', _('Discontinued')),
    ]

    color_code = models.CharField(max_length=50, unique=True, verbose_name=_('Color Code / Internal Code'))
    name = models.CharField(max_length=100, verbose_name=_('Color Name'))
    hex_code = models.CharField(max_length=20, default='#000000', verbose_name=_('HEX Code'))
    pantone_code = models.CharField(max_length=50, blank=True, default='', verbose_name=_('Pantone Code'))
    rgb_code = models.CharField(max_length=50, blank=True, default='', verbose_name=_('RGB Code'))
    cmyk_code = models.CharField(max_length=50, blank=True, default='', verbose_name=_('CMYK Code'))
    color_category = models.CharField(max_length=100, blank=True, default='', verbose_name=_('Color Category'))
    material_series = models.CharField(max_length=100, blank=True, default='', verbose_name=_('Material Series'))
    compatible_models = models.CharField(max_length=255, blank=True, default='', verbose_name=_('Compatible Models'))
    status = models.CharField(max_length=50, default='Active', choices=STATUS_CHOICES, verbose_name=_('Status'))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['color_code', 'id']
        indexes = [
            models.Index(fields=['status'], name='idx_color_master_status'),
        ]

    def __str__(self):
        return f"{self.color_code} - {self.name} ({self.hex_code})"


class ColorMaterialOption(models.Model):
    color = models.ForeignKey(ColorMaster, on_delete=models.CASCADE, related_name='material_options')
    material = models.ForeignKey(MasterSetting, on_delete=models.CASCADE, limit_choices_to={'category': 'Material'})
    variant = models.ForeignKey(MaterialVariant, on_delete=models.CASCADE, related_name='color_options')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('color', 'material', 'variant')
        ordering = ['id']

    def __str__(self):
        return f"{self.color.name}: {self.material.name} · {self.variant.name}"


class PatternMeasurementFile(models.Model):
    CATEGORY_SCANNED = 'scanned_pattern'
    CATEGORY_INTERIOR = 'interior_media'
    CATEGORY_REFERENCE = 'reference_image'
    CATEGORY_CHOICES = [
        (CATEGORY_SCANNED, _('Scanned Patterns & Data')),
        (CATEGORY_INTERIOR, _('Interior Pictures & Videos')),
        (CATEGORY_REFERENCE, _('Reference Images (Match Swatch Photo)')),
    ]
    vehicle = models.ForeignKey(YearRange, on_delete=models.CASCADE, related_name='measurement_files')
    category = models.CharField(max_length=30, choices=CATEGORY_CHOICES, db_index=True)
    file = models.FileField(upload_to='measurement_files/%Y/%m/')
    filename = models.CharField(max_length=255)
    file_size = models.PositiveBigIntegerField(default=0)
    file_type = models.CharField(max_length=50, blank=True, default='')  # 'dxf', 'pdf', 'image', 'video'
    file_ext = models.CharField(max_length=20, blank=True, default='')
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='uploaded_measurement_files')
    uploaded_at = models.DateTimeField(auto_now_add=True)
    client_upload_key = models.CharField(max_length=120, null=True, blank=True, unique=True)

    class Meta:
        ordering = ['-uploaded_at', '-id']
        indexes = [
            models.Index(fields=['vehicle', 'category', '-uploaded_at'], name='idx_meas_file_veh_cat'),
        ]

    def __str__(self):
        return f"{self.filename} ({self.category}) for Vehicle {self.vehicle_id}"


class PatternColorSelection(models.Model):
    TONE_SINGLE = 'single'
    TONE_DUAL = 'dual'
    TONE_CHOICES = [
        (TONE_SINGLE, _('Single Tone')),
        (TONE_DUAL, _('Dual Tone')),
    ]

    SOURCE_EXISTING = 'existing'
    SOURCE_NEW = 'new'
    SOURCE_CHOICES = [
        (SOURCE_EXISTING, _('From Existing')),
        (SOURCE_NEW, _('New Color')),
    ]

    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, _('Pending Approval')),
        (STATUS_APPROVED, _('Approved')),
        (STATUS_REJECTED, _('Rejected')),
    ]

    vehicle = models.ForeignKey(YearRange, on_delete=models.CASCADE, related_name='color_selections')
    tone_type = models.CharField(max_length=20, choices=TONE_CHOICES, default=TONE_SINGLE)

    # Inner Color (or Single Tone Color)
    inner_source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_EXISTING)
    inner_existing_color = models.ForeignKey(
        ColorMaster,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='inner_color_selections'
    )
    inner_pantone_code = models.CharField(max_length=50, blank=True, default='')
    inner_hex_code = models.CharField(max_length=20, blank=True, default='')
    inner_color_name = models.CharField(max_length=100, blank=True, default='')

    # Outer Color (Dual Tone only)
    outer_source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_EXISTING, blank=True)
    outer_existing_color = models.ForeignKey(
        ColorMaster,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='outer_color_selections'
    )
    outer_pantone_code = models.CharField(max_length=50, blank=True, default='')
    outer_hex_code = models.CharField(max_length=20, blank=True, default='')
    outer_color_name = models.CharField(max_length=100, blank=True, default='')

    swatch_image = models.ImageField(upload_to='color_swatches/%Y/%m/', blank=True, null=True)

    status = models.CharField(max_length=25, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    is_new_color = models.BooleanField(default=False, db_index=True)

    submitted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='submitted_color_selections'
    )
    client_submission_key = models.CharField(max_length=120, null=True, blank=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['vehicle', '-created_at'], name='idx_color_sel_veh_created'),
            models.Index(fields=['status', '-created_at'], name='idx_color_sel_status_created'),
        ]

    def __str__(self):
        return f"ColorSelection #{self.id} for Vehicle {self.vehicle_id} ({self.status})"

    @property
    def is_dual(self):
        return self.tone_type == self.TONE_DUAL

    @property
    def has_new_color(self):
        if self.inner_source == self.SOURCE_NEW:
            return True
        if self.is_dual and self.outer_source == self.SOURCE_NEW:
            return True
        return False


class PickedColorSelection(models.Model):
    """Editable vehicle snapshots; approval subjects and shared media stay intact."""
    CATEGORY_INTERIOR_MATCH = 'interior_match'
    CATEGORY_FABRO_COLOR = 'fabro_color'
    CATEGORY_CHOICES = [(CATEGORY_INTERIOR_MATCH, 'Interior Match'), (CATEGORY_FABRO_COLOR, 'Fabro Color')]
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default=CATEGORY_INTERIOR_MATCH)
    vehicle = models.ForeignKey(YearRange, null=True, on_delete=models.SET_NULL, related_name='picked_colors')
    source_selection = models.OneToOneField(PatternColorSelection, null=True, on_delete=models.SET_NULL, related_name='picked_color')
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='picked_colors')
    creator_name = models.CharField(max_length=320)
    snapshot = models.JSONField(default=dict)
    remarks = models.TextField(max_length=2000, blank=True, default='')
    client_submission_key = models.CharField(max_length=120, unique=True, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)
    edited_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='edited_picked_colors')
    deleted_at = models.DateTimeField(null=True, blank=True)
    audit_events = models.JSONField(default=list, editable=False)

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [models.Index(fields=['vehicle', 'deleted_at', '-created_at'], name='picked_vehicle_active_idx')]
        constraints = [models.CheckConstraint(condition=models.Q(category__in=['interior_match', 'fabro_color']),
                                              name='picked_color_category_valid')]


class PickedColorPhoto(models.Model):
    """Private gallery assets; removal never erases an approval's media."""
    selection = models.ForeignKey(PickedColorSelection, null=True, on_delete=models.SET_NULL, related_name='swatch_photos')
    approval_selections = models.ManyToManyField(PatternColorSelection, related_name='swatch_photos', blank=True)
    legacy_source = models.OneToOneField(PatternColorSelection, null=True, blank=True, on_delete=models.SET_NULL, related_name='imported_swatch_photo')
    image = models.FileField(upload_to='picked_color_photos/%Y/%m/', blank=True, default='')
    pending_storage_key = models.CharField(max_length=255, blank=True, default='')
    filename = models.CharField(max_length=255, blank=True, default='')
    content_type = models.CharField(max_length=100, blank=True, default='')
    file_size = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default='')
    upload_key = models.CharField(max_length=160, unique=True)
    uploaded_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='picked_color_photos')
    uploader_name = models.CharField(max_length=320, blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    uploaded_at = models.DateTimeField(null=True, blank=True)
    initial_upload_expires_at = models.DateTimeField(null=True, blank=True)
    removed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at', 'pk']
        indexes = [models.Index(fields=['selection', 'removed_at', 'created_at'], name='picked_photo_gallery_idx')]
        constraints = [models.UniqueConstraint(fields=['selection', 'sha256'],
            condition=models.Q(removed_at__isnull=True) & ~models.Q(sha256=''), name='picked_photo_live_content')]


class PatternColorApprovalDecision(models.Model):
    DEPT_MD = 'MD'
    DEPT_ED = 'ED'
    DEPT_CAD = 'CAD'
    DEPT_CHOICES = [
        (DEPT_MD, 'MD'),
        (DEPT_ED, 'ED'),
        (DEPT_CAD, 'CAD'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, _('Pending')),
        (STATUS_APPROVED, _('Approved')),
        (STATUS_REJECTED, _('Rejected')),
    ]

    selection = models.ForeignKey(PatternColorSelection, on_delete=models.CASCADE, related_name='decisions')
    department = models.CharField(max_length=10, choices=DEPT_CHOICES)
    approver = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='color_approval_decisions')
    decision = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    remarks = models.TextField(blank=True, default='')
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ('selection', 'department')
        ordering = ['id']

    def __str__(self):
        return f"{self.department} decision on #{self.selection_id}: {self.decision}"


class UserAccessAudit(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='access_changes_made')
    target = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='access_changes_received')
    target_username = models.CharField(max_length=150)
    old_role = models.JSONField(default=dict)
    new_role = models.JSONField(default=dict)
    changes = models.JSONField(default=dict)
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-timestamp', '-pk']
