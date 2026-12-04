from rest_framework import serializers, status
from rest_framework.exceptions import APIException
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from django.utils import timezone
from .models import (
    Brand,
    Complaint,
    ComplaintApproval,
    ComplaintEditLog,
    ComplaintMedia,
    ComplaintTimeline,
    MasterSetting,
    Model,
    Notification,
    DecisionStatuses,
    FactoryPriorities,
    PatternEditLog,
    SKU,
    SubModel,
    UserProfile,
    YearRange,
    ColorMaster,
    complaint_type_master_category,
    complaint_type_from_master_setting,
)

class DashboardStatsSerializer(serializers.Serializer):
    total_complaints = serializers.IntegerField()
    open_complaints = serializers.IntegerField()
    closed_complaints = serializers.IntegerField()
    on_hold_complaints = serializers.IntegerField()
    total_vehicles = serializers.IntegerField()
    total_skus = serializers.IntegerField()
    total_settings = serializers.IntegerField()
    total_master_settings = serializers.IntegerField()

class UserSerializer(serializers.ModelSerializer):
    workflow_role = serializers.SerializerMethodField()
    approval_role = serializers.SerializerMethodField()
    country = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'username', 'first_name', 'last_name', 'email', 'is_staff', 'is_superuser',
            'workflow_role', 'approval_role', 'country',
        ]
        read_only_fields = ['id', 'username', 'is_staff', 'is_superuser']

    def _profile(self, obj):
        try:
            return obj.workflow_profile
        except UserProfile.DoesNotExist:
            return None

    def get_workflow_role(self, obj):
        profile = self._profile(obj)
        return profile.role if profile else None

    def get_approval_role(self, obj):
        profile = self._profile(obj)
        return profile.approval_role if profile else None

    def get_country(self, obj):
        profile = self._profile(obj)
        return profile.country.name if profile and profile.country_id else None


class WorkflowUserProfileSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    country_name = serializers.CharField(source='country.name', read_only=True)

    class Meta:
        model = UserProfile
        fields = '__all__'
        read_only_fields = ['activity_permissions']

class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(
        write_only=True,
        style={'input_type': 'password'},
        validators=[validate_password],
    )

    class Meta:
        model = User
        fields = ['username', 'email', 'password']

    def create(self, validated_data):
        user = User.objects.create_user(
            username=validated_data['username'],
            email=validated_data.get('email', ''),
            password=validated_data['password']
        )
        return user

class UserProfileUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email']

class BrandSerializer(serializers.ModelSerializer):
    class Meta:
        model = Brand
        fields = '__all__'

class ModelSerializer(serializers.ModelSerializer):
    brand_name = serializers.CharField(source='brand.name', read_only=True)
    class Meta:
        model = Model
        fields = '__all__'

class SubModelSerializer(serializers.ModelSerializer):
    model_name = serializers.CharField(source='model.name', read_only=True)
    class Meta:
        model = SubModel
        fields = '__all__'

class DriveConflictException(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = 'Drive was updated by another user. Please refresh and try again.'
    default_code = 'conflict'


class YearRangeSerializer(serializers.ModelSerializer):
    sub_model_name = serializers.CharField(source='sub_model.name', read_only=True)

    class Meta:
        model = YearRange
        fields = '__all__'

    def validate_drive(self, value):
        normalized = (value or '').strip().upper()
        if normalized not in {'', 'LHD', 'RHD'}:
            raise serializers.ValidationError('Drive must be LHD, RHD, or blank.')
        return normalized

    def update(self, instance, validated_data):
        raw_input = getattr(self, 'initial_data', None)
        has_raw_mapping = hasattr(raw_input, '__contains__')
        drive_omitted = has_raw_mapping and ('drive' not in raw_input)
        if drive_omitted:
            validated_data.pop('drive', None)

        expected_drive = None
        if has_raw_mapping:
            for key in ('expected_drive', 'initial_drive'):
                if key in raw_input and raw_input.get(key) is not None:
                    expected_drive = str(raw_input.get(key)).strip().upper()
                    break

        with transaction.atomic():
            locked = YearRange.objects.select_for_update().get(pk=instance.pk)
            current_db_drive = (locked.drive or '').strip().upper()

            if 'drive' in validated_data and expected_drive is not None:
                submitted_drive = validated_data['drive']
                if submitted_drive == expected_drive:
                    # Unchanged relative to what the user loaded; preserve concurrent updates.
                    validated_data.pop('drive', None)
                elif current_db_drive != expected_drive and submitted_drive != current_db_drive:
                    raise DriveConflictException({
                        'detail': f'Drive was updated to {current_db_drive or "None"} by another user.',
                        'current_drive': current_db_drive,
                    })

            for attr, val in validated_data.items():
                setattr(locked, attr, val)
            if validated_data:
                locked.save(update_fields=list(validated_data.keys()))
                new_db_drive = (locked.drive or '').strip().upper()
                if 'drive' in validated_data and new_db_drive != current_db_drive:
                    request = self.context.get('request') if hasattr(self, 'context') else None
                    actor = request.user if (request and getattr(request.user, 'is_authenticated', False)) else None
                    PatternEditLog.objects.create(
                        year_range=locked,
                        pattern_serial=locked.serial_number or f'S{locked.pk:04d}',
                        user=actor,
                        action='drive_updated',
                        summary=f"Drive updated via REST API to {new_db_drive or 'Cleared'}",
                        details={'drive': {'old': current_db_drive, 'new': new_db_drive}},
                    )
            return locked

class MasterSettingSerializer(serializers.ModelSerializer):
    class Meta:
        model = MasterSetting
        fields = '__all__'

class SKUSerializer(serializers.ModelSerializer):
    region_name = serializers.CharField(source='region.name', read_only=True)
    class Meta:
        model = SKU
        fields = ('id', 'region_name', 'code', 'description', 'region')

    def validate(self, attrs):
        from .services.sku_attributes import DUPLICATE, duplicate

        code = attrs.get("code", getattr(self.instance, "code", None))
        region = attrs.get("region", getattr(self.instance, "region", None))
        if "region" in attrs and region and region.category != "Region":
            raise serializers.ValidationError({"region": "Select a valid region."})
        if code is not None and duplicate(code, region, getattr(self.instance, "pk", None)):
            raise serializers.ValidationError({"code": str(DUPLICATE)})
        if self.instance and self.instance.format_version is not None:
            if (attrs.get("code", self.instance.code) != self.instance.code
                    or ("region" in attrs and (not attrs["region"] or attrs["region"].category != "Region"))):
                raise serializers.ValidationError("Structured SKUs require their encoded code and a valid region.")
        return attrs

    def save(self, **kwargs):
        from django.db import IntegrityError
        from .services.sku_attributes import DUPLICATE, regional_conflict

        try:
            with transaction.atomic():
                return super().save(**kwargs)
        except IntegrityError as error:
            if not regional_conflict(error):
                raise
            raise serializers.ValidationError({"code": str(DUPLICATE)}) from error

class ComplaintMediaSerializer(serializers.ModelSerializer):
    url = serializers.CharField(read_only=True)
    is_available = serializers.BooleanField(read_only=True)

    class Meta:
        model = ComplaintMedia
        fields = '__all__'


class ComplaintApprovalSerializer(serializers.ModelSerializer):
    approver_username = serializers.CharField(source='approver_user.username', read_only=True)

    class Meta:
        model = ComplaintApproval
        fields = '__all__'


class ComplaintTimelineSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)

    class Meta:
        model = ComplaintTimeline
        fields = '__all__'


class NotificationSerializer(serializers.ModelSerializer):
    complaint_id = serializers.CharField(source='complaint.complaint_id', read_only=True)

    class Meta:
        model = Notification
        fields = '__all__'


class ComplaintEditLogSerializer(serializers.ModelSerializer):
    edited_by_username = serializers.CharField(source='edited_by.username', read_only=True)

    class Meta:
        model = ComplaintEditLog
        fields = '__all__'


class FactoryReviewInputSerializer(serializers.Serializer):
    factory_reason = serializers.CharField(max_length=5000, allow_blank=False, trim_whitespace=True)
    factory_action_plan = serializers.CharField(max_length=5000, allow_blank=False, trim_whitespace=True)
    factory_priority = serializers.ChoiceField(choices=FactoryPriorities.CHOICES)


class ApprovalDecisionInputSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=[
        DecisionStatuses.APPROVED,
        DecisionStatuses.REJECTED,
    ])
    comment = serializers.CharField(max_length=2000, required=False, allow_blank=True, trim_whitespace=True)

    def validate(self, attrs):
        if attrs.get('decision') == DecisionStatuses.REJECTED and not attrs.get('comment'):
            raise serializers.ValidationError({
                'comment': 'Explain what must be corrected when rejecting.'
            })
        return attrs


class FinalComplaintUpdateSerializer(serializers.Serializer):
    cad_date = serializers.DateField()
    production_updates_container = serializers.CharField(
        max_length=100,
        required=False,
        allow_blank=True,
        trim_whitespace=True,
    )

    def validate_cad_date(self, value):
        if value > timezone.localdate():
            raise serializers.ValidationError('CAD Updated Date cannot be in the future.')
        return value

class ComplaintSerializer(serializers.ModelSerializer):
    brand_name = serializers.CharField(source='brand.name', read_only=True)
    model_name = serializers.CharField(source='model.name', read_only=True)
    sub_model_name = serializers.CharField(source='sub_model.name', read_only=True)
    year_range = serializers.CharField(source='year.__str__', read_only=True)
    sku_code = serializers.CharField(source='sku.code', read_only=True)
    channel_name = serializers.CharField(source='channel.name', read_only=True)
    country_name = serializers.CharField(source='country.name', read_only=True)
    reported_by_name = serializers.SerializerMethodField()
    case_type_name = serializers.CharField(source='case_sub_category.name', read_only=True)
    series_name = serializers.CharField(source='series.name', read_only=True)
    material_name = serializers.CharField(source='material.name', read_only=True)
    media = serializers.SerializerMethodField()

    def get_media(self, obj):
        from management.services.activity_permissions import granted
        request = self.context.get('request')
        if request and not granted(request.user, 'complaint.media_view'):
            return []
        return ComplaintMediaSerializer(obj.media_files.all(), many=True, context=self.context).data
    approvals = ComplaintApprovalSerializer(many=True, read_only=True)
    timeline_events = ComplaintTimelineSerializer(many=True, read_only=True)

    def get_reported_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.username
        return obj.person.name if obj.person else ''

    def to_internal_value(self, data):
        if isinstance(data, dict) and 'batch_order' in data and 'batch_no' not in data:
            data = data.copy()
            data['batch_no'] = data['batch_order']
        return super().to_internal_value(data)

    def validate(self, attrs):
        case_type = attrs.get(
            'case_sub_category',
            getattr(self.instance, 'case_sub_category', None),
        )
        complaint_type = attrs.get(
            'complaint_type',
            getattr(self.instance, 'complaint_type', None),
        )
        if self.instance is None and 'complaint_type' not in self.initial_data:
            complaint_type = complaint_type_from_master_setting(case_type) or complaint_type
        if case_type and complaint_type:
            expected_category = complaint_type_master_category(complaint_type)
            if case_type.category != expected_category:
                raise serializers.ValidationError({
                    'case_sub_category': 'Select a Type from the selected complaint category.'
                })
        return attrs

    def validate_serial_no(self, value):
        if not value or not str(value).strip():
            raise serializers.ValidationError('Serial No is required.')
        return str(value).strip()

    def validate_batch_no(self, value):
        return str(value).strip() if value else ''

    def validate_shipment_order_no(self, value):
        return str(value).strip() if value else ''

    class Meta:
        model = Complaint
        fields = '__all__'
        read_only_fields = [
            'complaint_id',
            'date',
            'workflow_status',
            'created_by',
            'person',
            'country',
            'assigned_factory_executive',
            'status',
            'justification_from_factory',
            'action_from_factory',
            'factory_reason',
            'factory_action_plan',
            'factory_priority',
            'execution_notes',
            'production_updates_container',
            'factory_review_started_at',
            'last_submitted_for_approval_at',
            'fully_approved_at',
            'closed_at',
            'closed_by',
            'updated_order_no',
        ]


class ComplaintListSerializer(serializers.ModelSerializer):
    """Lean serializer for paginated lists; nested workflow data stays on detail."""

    brand_name = serializers.CharField(source='brand.name', read_only=True)
    model_name = serializers.CharField(source='model.name', read_only=True)
    year_range = serializers.CharField(source='year.__str__', read_only=True)
    sku_code = serializers.CharField(source='sku.code', read_only=True)
    country_name = serializers.CharField(source='country.name', read_only=True)
    channel_name = serializers.CharField(source='channel.name', read_only=True)
    reported_by_name = serializers.SerializerMethodField()
    media_count = serializers.IntegerField(read_only=True)
    approval_count = serializers.IntegerField(read_only=True)

    def get_reported_by_name(self, obj):
        return obj.created_by.username if obj.created_by_id else (obj.person.name if obj.person_id else '')

    class Meta:
        model = Complaint
        fields = [
            'complaint_id', 'complaint_type', 'workflow_status', 'status', 'priority',
            'date', 'brand_name', 'model_name', 'year_range', 'sku_code',
            'country_name', 'channel_name', 'reported_by_name',
            'complaint_description', 'media_count', 'approval_count',
        ]


class ColorMasterSerializer(serializers.ModelSerializer):
    """Authoritative DRF serializer for ColorMaster records."""

    display_label = serializers.SerializerMethodField()

    class Meta:
        model = ColorMaster
        fields = [
            'id', 'color_code', 'name', 'hex_code', 'pantone_code',
            'rgb_code', 'cmyk_code', 'color_category', 'material_series',
            'compatible_models', 'status', 'display_label',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'display_label']

    def get_display_label(self, obj):
        return f"#{obj.color_code} {obj.name} ({obj.hex_code})"
