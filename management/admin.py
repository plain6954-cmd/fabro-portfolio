from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected
from django.db import IntegrityError
from django.shortcuts import redirect
from .models import (
    ActivityLog,
    Brand,
    Complaint,
    ComplaintApproval,
    ComplaintEditLog,
    ComplaintMedia,
    ComplaintTimeline,
    MasterSetting,
    Model,
    Notification,
    PatternEditLog,
    SKU,
    SubModel,
    UserProfile,
    UserAccessAudit,
    YearRange,
)
from django.contrib.sessions.models import Session
from .services.sku_deletion import SKUDeletionBusy, SKUReferenced, delete_skus, sku_deletion_transaction
from .services.sku_attributes import DUPLICATE, regional_conflict


admin.site.register(Session)
admin.site.register(MasterSetting)


@admin.register(SKU)
class SKUAdmin(admin.ModelAdmin):
    actions = ["delete_selected"]
    fields = ("code", "description", "region")
    list_display = ("code", "region")

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except IntegrityError as error:
            if not regional_conflict(error):
                raise
            self.message_user(request, DUPLICATE, messages.ERROR)
            return redirect("admin:management_sku_changelist")

    def get_deleted_objects(self, objs, request):
        objects, counts, permissions, protected = super().get_deleted_objects(objs, request)
        if protected:
            # Do not expose complaint details in catalog confirmations.
            protected = [str(SKUReferenced.message)]
            if permissions:
                # Django shows missing related permissions instead of the protected list.
                self.message_user(request, SKUReferenced.message, messages.ERROR)
        return objects, counts, permissions, protected

    def delete_model(self, request, obj):
        delete_skus(SKU.objects.filter(pk=obj.pk))

    def delete_queryset(self, request, queryset):
        delete_skus(SKU.objects.filter(pk__in=[obj.pk for obj in queryset]))

    def delete_view(self, request, object_id, extra_context=None):
        if request.method != "POST":
            return super().delete_view(request, object_id, extra_context)
        try:
            with sku_deletion_transaction():
                return super().delete_view(request, object_id, extra_context)
        except (SKUReferenced, SKUDeletionBusy) as error:
            self.message_user(request, error.message, messages.ERROR)
            return redirect("admin:management_sku_changelist")

    @admin.action(permissions=["delete"], description=delete_selected.short_description)
    def delete_selected(self, request, queryset):
        # Django logs before deleting. Keep its confirmation, permissions and
        # log entries in the same transaction as the entire selected batch.
        try:
            with sku_deletion_transaction():
                return delete_selected(self, request, queryset)
        except (SKUReferenced, SKUDeletionBusy) as error:
            self.message_user(request, error.message, messages.ERROR)


class CatalogAssetAdmin(admin.ModelAdmin):
    def _protect(self, request, queryset):
        from management.services.activity_permissions import protect_vehicle_files
        paths = {Brand: 'sub_model__model__brand', Model: 'sub_model__model', SubModel: 'sub_model', YearRange: 'pk'}
        vehicles = YearRange.objects.filter(**{paths[self.model] + '__in': queryset.values('pk')})
        protect_vehicle_files(list(vehicles.values_list('pk', flat=True)), request.user)

    def save_model(self, request, obj, form, change):
        old_drive = ''
        if self.model is YearRange and change and 'drive' in getattr(form, 'changed_data', ()):
            old_drive = (
                YearRange.objects.filter(pk=obj.pk).values_list('drive', flat=True).first() or ''
            ).strip().upper()
            obj.drive = (obj.drive or '').strip().upper()
        super().save_model(request, obj, form, change)
        if self.model is YearRange and change and 'drive' in getattr(form, 'changed_data', ()):
            new_drive = (obj.drive or '').strip().upper()
            if new_drive != old_drive:
                PatternEditLog.objects.create(
                    year_range=obj,
                    pattern_serial=obj.serial_number or f'S{obj.pk:04d}',
                    user=request.user if getattr(request.user, 'is_authenticated', False) else None,
                    action='drive_updated',
                    summary=f"Drive updated via Django Admin to {new_drive or 'Cleared'}",
                    details={'drive': {'old': old_drive, 'new': new_drive}},
                )

    def delete_model(self, request, obj):
        self._protect(request, self.model.objects.filter(pk=obj.pk))
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        self._protect(request, queryset)
        super().delete_queryset(request, queryset)

for catalog_model in (Brand, Model, SubModel, YearRange):
    admin.site.register(catalog_model, CatalogAssetAdmin)


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'role', 'country', 'department', 'approval_role', 'can_receive_factory_assignments')
    list_filter = ('role', 'approval_role', 'country', 'can_receive_factory_assignments')
    search_fields = ('user__username', 'user__email', 'department')
    readonly_fields = ('activity_permissions',)


@admin.register(Complaint)
class ComplaintAdmin(admin.ModelAdmin):
    list_display = (
        'complaint_id',
        'complaint_type',
        'workflow_status',
        'status',
        'country',
        'created_by',
        'assigned_factory_executive',
        'factory_priority',
        'date',
    )
    list_filter = ('complaint_type', 'workflow_status', 'status', 'factory_priority', 'country')
    search_fields = ('complaint_id', 'complaint_description', 'created_by__username', 'assigned_factory_executive__username')
    def get_readonly_fields(self, request, obj=None):
        return tuple(field.name for field in self.model._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class WorkflowAuditAdmin(admin.ModelAdmin):
    """Keep workflow evidence visible while preventing out-of-band mutation."""

    def get_readonly_fields(self, request, obj=None):
        return tuple(field.name for field in self.model._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ComplaintMedia)
class ComplaintMediaAdmin(WorkflowAuditAdmin):
    list_display = ('complaint', 'file')
    search_fields = ('complaint__complaint_id', 'file')


@admin.register(ComplaintApproval)
class ComplaintApprovalAdmin(WorkflowAuditAdmin):
    list_display = ('complaint', 'approval_round', 'review_stage', 'approver_role', 'approver_user', 'required', 'status', 'decided_at')
    list_filter = ('review_stage', 'approver_role', 'status', 'required')
    search_fields = ('complaint__complaint_id', 'approver_user__username')


@admin.register(ComplaintTimeline)
class ComplaintTimelineAdmin(WorkflowAuditAdmin):
    list_display = ('complaint', 'action_type', 'title', 'user', 'created_at')
    list_filter = ('action_type',)
    search_fields = ('complaint__complaint_id', 'title', 'description', 'user__username')


@admin.register(Notification)
class NotificationAdmin(WorkflowAuditAdmin):
    list_display = ('recipient', 'complaint', 'title', 'notification_type', 'is_read', 'created_at')
    list_filter = ('notification_type', 'is_read')
    search_fields = ('recipient__username', 'complaint__complaint_id', 'title', 'message')


@admin.register(ComplaintEditLog)
class ComplaintEditLogAdmin(WorkflowAuditAdmin):
    list_display = ('complaint', 'edited_by', 'field_name', 'created_at')
    search_fields = ('complaint__complaint_id', 'edited_by__username', 'field_name')


@admin.register(ActivityLog)
class ActivityLogAdmin(WorkflowAuditAdmin):
    list_display = ('timestamp', 'user', 'action', 'object_type', 'object_name')
    list_filter = ('action', 'object_type')
    search_fields = ('user__username', 'object_name')


@admin.register(UserAccessAudit)
class UserAccessAuditAdmin(WorkflowAuditAdmin):
    list_display = ('timestamp', 'actor', 'target_username')
    search_fields = ('target_username', 'actor__username')
