from django import forms
from django.db.models import Q
from .models import (
    ApprovalStages,
    ApprovalRoles,
    Brand,
    Complaint,
    ComplaintMedia,
    ComplaintTypes,
    complaint_type_master_category,
    DecisionStatuses,
    FactoryPriorities,
    MasterSetting,
    Model,
    SKU,
    SubModel,
    UserProfile,
    WorkflowRoles,
    YearRange,
    ColorMaster,
)
from datetime import date
from django.contrib.auth.password_validation import validate_password
from django.utils.translation import gettext_lazy as _

MAX_CSV_UPLOAD_SIZE = 5 * 1024 * 1024
MAX_BRAND_LOGO_SIZE = 2 * 1024 * 1024
MAX_PROFILE_PHOTO_SIZE = 5 * 1024 * 1024
ALLOWED_IMAGE_CONTENT_TYPES = {'image/jpeg', 'image/png', 'image/webp', 'image/gif'}


def validate_profile_photo(photo):
    if not photo:
        return photo
    if photo.size > MAX_PROFILE_PHOTO_SIZE:
        raise forms.ValidationError(_('Profile photo must be 5 MB or smaller.'))
    content_type = (getattr(photo, 'content_type', '') or '').lower()
    if content_type not in ALLOWED_IMAGE_CONTENT_TYPES:
        raise forms.ValidationError(_('Profile photo must be a JPG, PNG, WEBP, or GIF image.'))
    # ImageField asks Pillow to verify the bytes, not only the filename or MIME header.
    return forms.ImageField().clean(photo)


def validate_csv_upload(csv_file):
    if not csv_file.name.lower().endswith('.csv'):
        raise forms.ValidationError(_('File must be a CSV.'))
    if csv_file.size > MAX_CSV_UPLOAD_SIZE:
        raise forms.ValidationError(_('CSV file must be 5 MB or smaller.'))
    return csv_file

class CarDetailsForm(forms.Form):
    serial_number = forms.CharField(label=_("Serial Number"), max_length=50, required=False)
    layout_code = forms.CharField(label=_("Layout Code"), max_length=100, required=False)
    x_code = forms.CharField(label=_("X-Code"), max_length=100, required=False)
    brand_name = forms.CharField(label=_("Brand Name"), max_length=100)
    brand_logo = forms.ImageField(label=_("Brand Logo"), required=False)
    model_name = forms.CharField(label=_("Model Name"), max_length=100)
    sub_model_name = forms.CharField(label=_("Variant"), max_length=100, required=False,)
    year_start = forms.IntegerField(label=_("Year Start"), min_value=1900, max_value=2100, required=False)
    year_end = forms.IntegerField(label=_("Year End"), min_value=1900, max_value=2100, required=False)
    br = forms.CharField(label=_("Sub Model"), max_length=20, required=False)
    number_of_seats = forms.IntegerField(label=_("Number of Seats"), min_value=1, max_value=100, required=False)
    number_of_doors = forms.IntegerField(label=_("Number of Doors"), min_value=1, max_value=20, required=False)
    FITTING_CONFIRMATION_CHOICES = [
        ('', _('Select Fitting...')),
        ('Confirmed', _('Confirmed')),
        ('Pending', _('Pending')),
        ('Rework', _('Rework')),
        ('Sampling', _('Sampling')),
    ]

    fitting_confirmation = forms.CharField(
        label=_("Fitting Confirmation"),
        max_length=100,
        required=False,
        widget=forms.Select(choices=FITTING_CONFIRMATION_CHOICES, attrs={'class': 'form-select'})
    )
    vehicle_country = forms.ModelChoiceField(
        label=_("Vehicle Country"),
        queryset=MasterSetting.objects.filter(category='Country'),
        required=False,
        empty_label=_("Select Country"),
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    measurement_country = forms.ModelChoiceField(
        label=_("Measurement Country"),
        queryset=MasterSetting.objects.filter(category='Country'),
        required=False,
        empty_label=_("Select Country"),
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    DRIVE_CHOICES = [
        ('', _('Select Drive...')),
        ('LHD', 'LHD'),
        ('RHD', 'RHD'),
    ]

    class NormalizedDriveChoiceField(forms.ChoiceField):
        """Normalize incoming Drive orientation values before choice validation."""

        def to_python(self, value):
            if value is None:
                return ''
            return str(value).strip().upper()

    drive = NormalizedDriveChoiceField(
        label=_("Drive"),
        choices=DRIVE_CHOICES,
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'})
    )

    widgets = {
        'serial_number': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. S0001')}),
        'layout_code': forms.TextInput(attrs={'class': 'form-input'}),
        'brand_name': forms.TextInput(attrs={'class': 'form-input'}),
        'brand_logo': forms.ClearableFileInput(attrs={'class': 'form-input'}),
        'model_name': forms.TextInput(attrs={'class': 'form-input'}),
        'sub_model_name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. N1')}),
        'year_start': forms.NumberInput(attrs={'class': 'form-input'}),
        'year_end': forms.NumberInput(attrs={'class': 'form-input'}),
        'br': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. BR1')}),
        'number_of_seats': forms.NumberInput(attrs={'class': 'form-input'}),
        'number_of_doors': forms.NumberInput(attrs={'class': 'form-input'}),
        'x_code': forms.TextInput(attrs={'class': 'form-input'}),
        'fitting_confirmation': forms.Select(choices=FITTING_CONFIRMATION_CHOICES, attrs={'class': 'form-select'}),
        'vehicle_country': forms.Select(attrs={'class': 'form-select'}),
        'measurement_country': forms.Select(attrs={'class': 'form-select'}),
    }

    def clean(self):
        cleaned_data = super().clean()
        for field in ['serial_number', 'brand_name', 'model_name', 'sub_model_name', 'layout_code', 'x_code', 'br', 'fitting_confirmation']:
            if field in cleaned_data and isinstance(cleaned_data[field], str):
                cleaned_data[field] = cleaned_data[field].strip()
        year_start = cleaned_data.get("year_start")
        year_end = cleaned_data.get("year_end")

        if year_start and year_end and year_start > year_end:
            self.add_error("year_end", _("Year End must be greater than or equal to Year Start."))

        return cleaned_data

    def clean_brand_logo(self):
        logo = self.cleaned_data.get('brand_logo')
        if not logo:
            return logo
        if logo.size > MAX_BRAND_LOGO_SIZE:
            raise forms.ValidationError(_('Brand logo must be 2 MB or smaller.'))
        content_type = (getattr(logo, 'content_type', '') or '').lower()
        if content_type not in ALLOWED_IMAGE_CONTENT_TYPES:
            raise forms.ValidationError(_('Brand logo must be a JPG, PNG, WEBP, or GIF image.'))
        return logo

class MasterSettingForm(forms.ModelForm):
    class Meta:
        model = MasterSetting
        fields = ['category', 'name']
        widgets = {
            'category': forms.Select(attrs={'class': 'form-select'}),
            'name': forms.TextInput(attrs={'class': 'form-input'}),
            }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category'].choices = [
            (value, label)
            for value, label in MasterSetting.CATEGORY_CHOICES
            if value not in {'Country', 'Reported By'}
        ]

class ComplaintForm(forms.ModelForm):
    class Meta:
        model = Complaint
        fields = [
            'date', 'channel', 'case_sub_category', 'series', 'material',
            'brand', 'model', 'sub_model', 'year', 'status', 'priority', 'sku',
            'serial_no', 'batch_no', 'shipment_order_no',
            'complaint_description'
        ]
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}),
            'channel': forms.Select(attrs={'class': 'form-select'}),
            'case_sub_category': forms.Select(attrs={'class': 'form-select'}),
            'series': forms.Select(attrs={'class': 'form-select'}),
            'material': forms.Select(attrs={'class': 'form-select'}),
            'brand': forms.Select(attrs={'class': 'form-select'}),
            'model': forms.Select(attrs={'class': 'form-select'}),
            'sub_model': forms.Select(attrs={'class': 'form-select'}),
            'year': forms.Select(attrs={'class': 'form-select'}),
            'status': forms.Select(attrs={'class': 'form-select'}),
            'priority': forms.Select(attrs={'class': 'form-select'}),
            'sku': forms.Select(attrs={'class': 'form-select'}),
            'serial_no': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Enter serial number'), 'required': 'required'}),
            'batch_no': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Enter batch number (optional)')}),
            'shipment_order_no': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Enter shipment or order number (optional)')}),
            'complaint_description': forms.Textarea(attrs={'rows': 3, 'class': 'form-textarea'}),
        }
        labels = {
            'serial_no': _('Serial No'),
            'batch_no': _('Batch No'),
            'shipment_order_no': _('Shipment/Order No'),
        }

    def clean_serial_no(self):
        val = self.cleaned_data.get('serial_no')
        if val is not None:
            val = val.strip()
        if not val:
            raise forms.ValidationError(_('Serial No is required.'))
        return val

    def clean_batch_no(self):
        val = self.cleaned_data.get('batch_no')
        return val.strip() if val else ''

    def clean_shipment_order_no(self):
        val = self.cleaned_data.get('shipment_order_no')
        return val.strip() if val else ''

    def clean_complaint_description(self):
        val = self.cleaned_data.get('complaint_description')
        if val is not None:
            val = val.strip()
        if not val or val.lower() == 'not provided':
            raise forms.ValidationError(_('Complaint description is required.'))
        return val

    def clean(self):
        cleaned_data = super().clean()
        year = cleaned_data.get('year')
        sub_model = cleaned_data.get('sub_model')
        model = cleaned_data.get('model')
        if year and model and year.sub_model.model_id != model.id:
            self.add_error('year', _('Selected year does not belong to the selected model.'))
        elif year and sub_model and year.sub_model_id != sub_model.id:
            self.add_error('year', _('Selected year does not belong to the selected sub-model.'))
        elif not sub_model and year:
            cleaned_data['sub_model'] = year.sub_model
            self._errors.pop('sub_model', None)
        return cleaned_data

    def __init__(self, *args, complaint_type=None, **kwargs):
        if len(args) > 0 and args[0] is not None:
            data = args[0]
            if 'batch_order' in data and 'batch_no' not in data:
                if hasattr(data, '_mutable') and not data._mutable:
                    data = data.copy()
                elif not hasattr(data, '_mutable'):
                    data = dict(data)
                data['batch_no'] = data['batch_order']
                args = (data,) + args[1:]
        elif 'data' in kwargs and kwargs['data'] is not None:
            data = kwargs['data']
            if 'batch_order' in data and 'batch_no' not in data:
                if hasattr(data, '_mutable') and not data._mutable:
                    data = data.copy()
                elif not hasattr(data, '_mutable'):
                    data = dict(data)
                data['batch_no'] = data['batch_order']
                kwargs['data'] = data
        super().__init__(*args, **kwargs)
        today = date.today()
        if not self.instance.pk:
            self.fields['date'].initial = today
            self.fields['complaint_description'].initial = ''
        self.fields['date'].disabled = True
        if not self.instance.pk:
            self.fields['status'].initial = 'Open'
        self.fields['brand'].queryset = Brand.objects.all()
        self.fields['model'].queryset = Model.objects.none()
        self.fields['sub_model'].queryset = SubModel.objects.none()
        self.fields['year'].queryset = YearRange.objects.none()
        self.fields['sku'].queryset = SKU.objects.none()
        self.fields['sku'].empty_label = _('Select SKU')
        from .services.sku_attributes import choice_label
        self.fields['sku'].label_from_instance = choice_label
        selected_sku_id = self.data.get('sku') if self.is_bound else getattr(self.instance, 'sku_id', None)
        if selected_sku_id:
            self.fields['sku'].queryset = SKU.objects.filter(pk=selected_sku_id)

        selected_complaint_type = complaint_type or getattr(self.instance, 'complaint_type', None)
        type_category = complaint_type_master_category(selected_complaint_type)
        type_queryset = MasterSetting.objects.none()
        if type_category:
            type_queryset = MasterSetting.objects.filter(category=type_category)
        if self.instance.pk and self.instance.case_sub_category_id:
            type_queryset = MasterSetting.objects.filter(
                Q(category=type_category)
                | Q(pk=self.instance.case_sub_category_id)
            )
        self.fields['case_sub_category'].queryset = type_queryset.order_by('name')
        self.fields['case_sub_category'].empty_label = _('Select Type')

        mandatory_fields = [
            'priority', 'case_sub_category', 'series', 'material',
            'brand', 'model', 'sub_model', 'year', 'sku',
            'serial_no', 'complaint_description'
        ]
        for field_name in mandatory_fields:
            if field_name in self.fields:
                self.fields[field_name].required = True

        self.fields['batch_no'].required = False
        self.fields['shipment_order_no'].required = False
        if 'channel' in self.fields:
            self.fields['channel'].required = False

        brand_val = self.data.get('brand') if self.is_bound else self.initial.get('brand')
        if brand_val:
            try:
                brand_id = int(brand_val)
                self.fields['model'].queryset = Model.objects.filter(brand_id=brand_id)
            except (ValueError, TypeError):
                pass
        elif self.instance.pk:
            self.fields['model'].queryset = Model.objects.filter(brand=self.instance.brand)
        model_val = self.data.get('model') if self.is_bound else self.initial.get('model')
        if model_val:
            try:
                model_id = int(model_val)
                self.fields['sub_model'].queryset = SubModel.objects.filter(model_id=model_id)
            except (ValueError, TypeError):
                pass
        elif self.instance.pk:
            self.fields['sub_model'].queryset = SubModel.objects.filter(model=self.instance.model)
        if model_val:
            try:
                model_id = int(model_val)
                self.fields['year'].queryset = YearRange.objects.filter(sub_model__model_id=model_id)
            except (ValueError, TypeError):
                pass
        sub_model_val = self.data.get('sub_model') if self.is_bound else self.initial.get('sub_model')
        if sub_model_val:
            try:
                sub_model_id = int(sub_model_val)
                self.fields['year'].queryset = YearRange.objects.filter(sub_model_id=sub_model_id)
            except (ValueError, TypeError):
                pass
        elif self.instance.pk:
            self.fields['year'].queryset = YearRange.objects.filter(sub_model=self.instance.sub_model)

        year_val = self.data.get('year') if self.is_bound else self.initial.get('year')
        if year_val:
            try:
                yr_id = int(year_val)
                self.fields['year'].queryset = (self.fields['year'].queryset | YearRange.objects.filter(pk=yr_id)).distinct()
                if 'sub_model' in self.fields:
                    self.fields['sub_model'].required = False
            except (ValueError, TypeError):
                pass


class FactoryReviewForm(forms.ModelForm):
    class Meta:
        model = Complaint
        fields = ['factory_reason', 'factory_action_plan', 'factory_priority']
        widgets = {
            'factory_reason': forms.Textarea(attrs={
                'rows': 5,
                'class': 'form-textarea',
                'placeholder': _('Write the real reason behind the defect after reviewing photos/videos.')
            }),
            'factory_action_plan': forms.Textarea(attrs={
                'rows': 5,
                'class': 'form-textarea',
                'placeholder': _('Write the proposed action plan from the factory.')
            }),
            'factory_priority': forms.Select(attrs={'class': 'form-select'}),
        }
        labels = {
            'factory_reason': _('Real reason behind defect'),
            'factory_action_plan': _('Factory action plan'),
            'factory_priority': _('Factory priority'),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['factory_priority'].choices = [('', _('Select Priority'))] + list(FactoryPriorities.CHOICES)
        for field in self.fields.values():
            field.required = True


class ApprovalDecisionForm(forms.Form):
    decision = forms.ChoiceField(
        label=_('Your decision'),
        choices=[
            (DecisionStatuses.APPROVED, _('Approve')),
            (DecisionStatuses.REJECTED, _('Reject')),
        ],
        widget=forms.RadioSelect(attrs={'class': 'decision-radio'}),
    )
    comment = forms.CharField(
        label=_('Review comment'),
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={
            'rows': 5,
            'class': 'form-textarea',
            'placeholder': _('Optional for approval. Required when rejecting.'),
        }),
    )

    def __init__(self, *args, **kwargs):
        approval_stage = kwargs.pop('approval_stage', ApprovalStages.INITIAL)
        super().__init__(*args, **kwargs)
        if approval_stage == ApprovalStages.RECONSIDERATION:
            self.fields['decision'].label = _('Reconsideration decision')
            self.fields['decision'].choices = [
                (DecisionStatuses.APPROVED, _('Proceed with Action Plan')),
                (DecisionStatuses.REJECTED, _('Return to Factory Executive for Rework')),
            ]
            self.fields['comment'].widget.attrs['placeholder'] = (
                _('Optional when proceeding. Required when returning for rework.')
            )
        elif approval_stage == ApprovalStages.EXECUTION_VERIFICATION:
            self.fields['decision'].label = _('Execution verification decision')
            self.fields['decision'].choices = [
                (DecisionStatuses.APPROVED, _('Execution Is Correct')),
                (DecisionStatuses.REJECTED, _('Execution Needs Correction')),
            ]
            self.fields['comment'].widget.attrs['placeholder'] = (
                _('Optional when verifying. Required when requesting an execution correction.')
            )

    def clean(self):
        cleaned_data = super().clean()
        decision = cleaned_data.get('decision')
        comment = (cleaned_data.get('comment') or '').strip()
        cleaned_data['comment'] = comment
        if decision == DecisionStatuses.REJECTED and not comment:
            self.add_error('comment', _('Explain what must be corrected when rejecting.'))
        return cleaned_data


class FinalComplaintUpdateForm(forms.Form):
    cad_date = forms.DateField(
        label=_('CAD Updated Date'),
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-input'}),
    )
    production_updates_container = forms.CharField(
        label=_('New Production Container Number'),
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={
            'class': 'form-input',
            'placeholder': _('Enter the new production container number'),
            'autocomplete': 'off',
        }),
    )

    def __init__(self, *args, complaint=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.complaint = complaint
        if complaint and complaint.complaint_type == ComplaintTypes.LINE:
            self.fields['production_updates_container'].widget = forms.HiddenInput()
        else:
            self.fields['production_updates_container'].required = True

    def clean_cad_date(self):
        cad_date = self.cleaned_data['cad_date']
        if cad_date > date.today():
            raise forms.ValidationError(_('CAD Updated Date cannot be in the future.'))
        return cad_date

# forms.py
class UploadCSVForm(forms.Form):
    csv_file = forms.FileField(label=_("Upload CSV File"))

    def clean_csv_file(self):
        return validate_csv_upload(self.cleaned_data['csv_file'])

class SKUForm(forms.ModelForm):
    class Meta:
        model = SKU
        fields = ['code', 'description', 'region']
        widgets = {
            'code': forms.TextInput(attrs={'class': 'form-input'}),
            'description': forms.Textarea(attrs={'class': 'form-textarea', 'rows': 3}),
            'region': forms.Select(attrs={'class': 'form-select'}),
        }
    def __init__(self, *args, **kwargs):
        super(SKUForm, self).__init__(*args, **kwargs)
        self.fields['region'].queryset = MasterSetting.objects.filter(category='Region')

    def clean(self):
        from .services.sku_attributes import DUPLICATE, duplicate

        data = super().clean()
        if "code" in data and "region" in data and duplicate(data["code"], data["region"], self.instance.pk):
            self.add_error("code", DUPLICATE)
        return data

    def clean_description(self):
        description = self.cleaned_data.get('description')
        return description.strip() if description else description

class SKUUploadForm(forms.Form):
    csv_file = forms.FileField(label=_("Upload CSV File"))
    def clean_csv_file(self):
        return validate_csv_upload(self.cleaned_data['csv_file'])
    widgets = {
        'csv_file': forms.ClearableFileInput(attrs={'class': 'file-input'}),
    }

from django import forms
from django.contrib.auth.models import User, Group, Permission

class UnifiedWorkflowRoles:
    CHOICES = [
        (WorkflowRoles.COUNTRY_EXECUTIVE, _('Country Executive')),
        (WorkflowRoles.FACTORY_VIEWER, _('Factory Viewer')),
        (WorkflowRoles.FACTORY_EXECUTIVE, _('Factory Executive')),
        (WorkflowRoles.FACTORY_COMPLAINT_REGISTRAR, _('Factory Complaint Registrar')),
        ('PM', 'PM'),
        ('OM', 'OM'),
        ('CAD', 'CAD'),
        ('PTM', 'PTM'),
        ('ED', 'ED'),
        ('MD', 'MD'),
        (WorkflowRoles.ADMIN, _('Admin')),
        (WorkflowRoles.FREELANCE_3D_DESIGNER, _('3D Designer Freelancer')),
    ]

    ALL_CHOICES = CHOICES + [
        (WorkflowRoles.APPROVER, _('Approver')),
        ('approver_PM', 'PM'),
        ('approver_OM', 'OM'),
        ('approver_CAD', 'CAD'),
        ('approver_PTM', 'PTM'),
        ('approver_ED', 'ED'),
        ('approver_MD', 'MD'),
    ]


class PermissiveRoleChoiceField(forms.ChoiceField):
    def valid_value(self, value):
        text_value = str(value)
        valid_keys = [str(k) for k, _ in UnifiedWorkflowRoles.ALL_CHOICES]
        if text_value in valid_keys:
            return True
        return super().valid_value(value)


class UserCreationForm(forms.ModelForm):
    password = forms.CharField(widget=forms.PasswordInput, validators=[validate_password])
    first_name = forms.CharField(max_length=150, required=False)
    last_name = forms.CharField(max_length=150, required=False)
    phone_number = forms.CharField(max_length=30, required=False)
    photo = forms.ImageField(required=False)
    role = PermissiveRoleChoiceField(choices=UnifiedWorkflowRoles.CHOICES, initial=WorkflowRoles.FACTORY_VIEWER)
    country = forms.ModelChoiceField(
        queryset=MasterSetting.objects.filter(category='Country').order_by('name'),
        required=False,
    )
    department = forms.CharField(max_length=100, required=False)
    approval_role = forms.CharField(required=False, widget=forms.HiddenInput())
    can_receive_factory_assignments = forms.BooleanField(required=False)

    class Meta:
        model = User
        fields = ['username', 'email', 'first_name', 'last_name', 'password', 'is_staff', 'is_superuser']

    def clean(self):
        cleaned_data = super().clean()
        role = cleaned_data.get('role', '')
        approval_role = cleaned_data.get('approval_role', '')

        if role.startswith('approver_'):
            mapped_role = WorkflowRoles.APPROVER
            mapped_approval = role.split('_', 1)[1]
        elif role == WorkflowRoles.APPROVER:
            mapped_role = WorkflowRoles.APPROVER
            mapped_approval = approval_role or ''
        elif role in [r[0] for r in ApprovalRoles.CHOICES]:
            mapped_role = WorkflowRoles.APPROVER
            mapped_approval = role
        else:
            mapped_role = role
            mapped_approval = ''

        if mapped_role == WorkflowRoles.APPROVER and not mapped_approval:
            self.add_error('role', _('Choose PM, OM, CAD, PTM, ED, or MD for an approver.'))
        elif mapped_role == WorkflowRoles.APPROVER and UserProfile.objects.filter(
            role=WorkflowRoles.APPROVER,
            approval_role=mapped_approval,
            user__is_active=True,
        ).exists():
            self.add_error('role', _('An active %(role)s approver already exists.') % {'role': mapped_approval})

        if mapped_role == WorkflowRoles.COUNTRY_EXECUTIVE and not cleaned_data.get('country'):
            self.add_error('country', _('Country executives must be assigned to a country.'))

        if mapped_role != WorkflowRoles.FACTORY_EXECUTIVE:
            cleaned_data['can_receive_factory_assignments'] = False

        cleaned_data['mapped_role'] = mapped_role
        cleaned_data['mapped_approval_role'] = mapped_approval
        cleaned_data['role'] = mapped_role
        cleaned_data['approval_role'] = mapped_approval
        return cleaned_data

    def clean_photo(self):
        return validate_profile_photo(self.cleaned_data.get('photo'))

    def save_profile(self, user):
        profile, profile_created = UserProfile.objects.get_or_create(user=user)
        profile.role = self.cleaned_data.get('mapped_role', WorkflowRoles.FACTORY_VIEWER)
        profile.approval_role = self.cleaned_data.get('mapped_approval_role', '')
        profile.country = self.cleaned_data.get('country')
        profile.department = self.cleaned_data.get('department', '')
        if self.cleaned_data.get('phone_number'):
            profile.phone_number = self.cleaned_data.get('phone_number')
        if self.cleaned_data.get('photo'):
            profile.photo = self.cleaned_data.get('photo')
        profile.can_receive_factory_assignments = self.cleaned_data.get(
            'can_receive_factory_assignments',
            False,
        )
        profile.save()
        return profile


class UserWorkflowProfileForm(forms.ModelForm):
    role = PermissiveRoleChoiceField(choices=UnifiedWorkflowRoles.CHOICES, initial=WorkflowRoles.FACTORY_VIEWER)
    approval_role = forms.CharField(required=False, widget=forms.HiddenInput())

    class Meta:
        model = UserProfile
        fields = ['role', 'country', 'department', 'phone_number', 'photo', 'approval_role', 'can_receive_factory_assignments']

    def clean(self):
        cleaned_data = super().clean()
        role = cleaned_data.get('role', '')
        approval_role = cleaned_data.get('approval_role', '')

        if role.startswith('approver_'):
            mapped_role = WorkflowRoles.APPROVER
            mapped_approval = role.split('_', 1)[1]
        elif role == WorkflowRoles.APPROVER:
            mapped_role = WorkflowRoles.APPROVER
            mapped_approval = approval_role or ''
        elif role in [r[0] for r in ApprovalRoles.CHOICES]:
            mapped_role = WorkflowRoles.APPROVER
            mapped_approval = role
        else:
            mapped_role = role
            mapped_approval = ''

        if mapped_role == WorkflowRoles.APPROVER and not mapped_approval:
            self.add_error('role', _('Choose PM, OM, CAD, PTM, ED, or MD for an approver.'))
        elif mapped_role == WorkflowRoles.APPROVER and UserProfile.objects.filter(
            role=WorkflowRoles.APPROVER,
            approval_role=mapped_approval,
            user__is_active=True,
        ).exclude(pk=self.instance.pk).exists():
            self.add_error('role', _('An active %(role)s approver already exists.') % {'role': mapped_approval})

        if mapped_role == WorkflowRoles.COUNTRY_EXECUTIVE and not cleaned_data.get('country'):
            self.add_error('country', _('Country executives must be assigned to a country.'))

        if mapped_role != WorkflowRoles.FACTORY_EXECUTIVE:
            cleaned_data['can_receive_factory_assignments'] = False

        cleaned_data['mapped_role'] = mapped_role
        cleaned_data['mapped_approval_role'] = mapped_approval
        cleaned_data['role'] = mapped_role
        cleaned_data['approval_role'] = mapped_approval
        return cleaned_data

    def clean_photo(self):
        # Without a new upload, ModelForm returns the existing stored photo.
        if not self.files.get(self.add_prefix('photo')):
            return self.cleaned_data.get('photo')
        return validate_profile_photo(self.cleaned_data.get('photo'))

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.role = self.cleaned_data.get('mapped_role', instance.role)
        instance.approval_role = self.cleaned_data.get('mapped_approval_role', '')
        # Only country executives may retain a selected country.  The model
        # enforces India as a final guard for all other roles.
        if instance.role != WorkflowRoles.COUNTRY_EXECUTIVE:
            instance.country, _ = MasterSetting.objects.get_or_create(
                category='Country', name='India'
            )
        if commit:
            instance.save()
        return instance

class GroupCreationForm(forms.ModelForm):
    class Meta:
        model = Group
        fields = ['name', 'permissions']
        widgets = {
            'permissions': forms.CheckboxSelectMultiple(attrs={'class': 'permissions-checkbox-list'}),
        }

class AssignUserToGroupForm(forms.Form):
    user = forms.ModelChoiceField(queryset=User.objects.all())
    group = forms.ModelChoiceField(queryset=Group.objects.all())


from django.contrib.auth.forms import AuthenticationForm


class EmailOrUsernameAuthenticationForm(AuthenticationForm):
    """Authentication form accepting either username or email."""

    username = forms.CharField(
        label=_("Username or Email"),
        max_length=254,
        widget=forms.TextInput(attrs={
            'autocomplete': 'username',
            'autofocus': True,
            'class': 'form-input',
            'placeholder': _('Enter your username or email'),
        }),
    )

    error_messages = {
        'invalid_login': _(
            'Invalid username, email, or password. Please try again.'
        ),
        'inactive': _('This account is inactive.'),
    }

    def __init__(self, request=None, *args, **kwargs):
        super().__init__(request=request, *args, **kwargs)
        self.fields['username'].max_length = 254
        self.fields['username'].widget.attrs['maxlength'] = '254'
        self.fields['username'].label = _('Username or Email')
        self.fields['username'].widget.attrs['placeholder'] = _('Enter your username or email')


class MasterColorSelectWidget(forms.Select):
    """
    Select widget that equips options with data-hex, data-code, and data-status
    for rich frontend rendering with color swatches.
    """
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        val = value.value if hasattr(value, 'value') else value
        if val:
            try:
                color = ColorMaster.objects.filter(pk=val).first()
                if color:
                    option['attrs']['data-hex'] = color.hex_code
                    option['attrs']['data-code'] = color.color_code
                    option['attrs']['data-status'] = color.status
            except Exception:
                pass
        return option


class MasterColorChoiceField(forms.ModelChoiceField):
    """
    Reusable ModelChoiceField bound to ColorMaster.
    Defaults to active colors, but preserves historical archived colors when editing.
    """
    widget = MasterColorSelectWidget

    def __init__(self, *args, include_archived=False, current_color_id=None, **kwargs):
        if 'queryset' not in kwargs:
            from management.services.color_service import get_master_colors_for_selection
            kwargs['queryset'] = get_master_colors_for_selection(
                include_archived=include_archived,
                include_color_id=current_color_id
            )
        if 'empty_label' not in kwargs:
            kwargs['empty_label'] = _("Select leather color")
        super().__init__(*args, **kwargs)

    def label_from_instance(self, obj):
        label = f"#{obj.color_code} {obj.name} ({obj.hex_code})"
        if obj.status != 'Active':
            label += f" [{obj.status}]"
        return label
