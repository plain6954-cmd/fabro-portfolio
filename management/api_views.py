from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated, SAFE_METHODS
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.authtoken.models import Token
from rest_framework.generics import ListAPIView, ListCreateAPIView, RetrieveUpdateDestroyAPIView
from django.contrib.auth import authenticate
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Case, When, Value, IntegerField, Max, OuterRef, Subquery, Q, Prefetch
from django.core.cache import cache
from django.utils import timezone
from .serializers import (
    ApprovalDecisionInputSerializer,
    ComplaintApprovalSerializer,
    ComplaintSerializer,
    ComplaintListSerializer,
    DashboardStatsSerializer,
    FactoryReviewInputSerializer,
    FinalComplaintUpdateSerializer,
    NotificationSerializer,
    UserSerializer,
    RegisterSerializer,
    UserProfileUpdateSerializer,
)
from .models import (
    Complaint,
    ComplaintApproval,
    ComplaintTimeline,
    ComplaintTypes,
    Notification,
    YearRange,
    SKU,
    MasterSetting,
    WorkflowRoles,
    WorkflowStatuses,
    complaint_type_from_master_setting,
    infer_complaint_type,
)
from .services.workflow import (
    REPORT_EDITABLE_FIELDS,
    approval_progress,
    can_user_create_complaint_type,
    can_user_create_complaint,
    can_user_manage_catalog,
    close_complaint_after_execution,
    initialize_created_complaint,
    is_workflow_admin,
    can_user_edit_report_step,
    get_user_profile,
    record_approval_decision,
    record_report_edit,
    reporting_country_for_user,
    start_action_execution,
    submit_execution_for_verification,
    submit_factory_review,
    visible_complaints_for_user,
)
from .services.cache_versions import cache_version


class ActivityAccessMixin:
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        from management.services.activity_routes import enforce_request
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
        try:
            enforce_request(request)
        except DjangoPermissionDenied as exc:
            raise PermissionDenied(str(exc)) from exc


class IsCatalogAdminOrReadOnly(BasePermission):
    """Allow authenticated reads, but restrict catalog writes to staff/admins."""

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return can_user_manage_catalog(request.user)

class LoginAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login'

    def post(self, request, *args, **kwargs):
        username = (request.data.get('username') or request.data.get('email') or '').strip()
        password = request.data.get('password')
        if not username or not password:
            return Response(
                {'error': 'Please provide both username or email and password.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        user = authenticate(request=request, username=username, password=password)
        if not user:
            return Response(
                {'error': 'Invalid credentials.'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        token, created = Token.objects.get_or_create(user=user)
        return Response({
            'token': token.key,
            'user': UserSerializer(user).data
        }, status=status.HTTP_200_OK)

class LogoutAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        try:
            request.user.auth_token.delete()
            return Response({'message': 'Successfully logged out.'}, status=status.HTTP_200_OK)
        except Token.DoesNotExist:
            return Response({'error': 'Token does not exist or user already logged out.'}, status=status.HTTP_400_BAD_REQUEST)

class RegisterAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        if not settings.ALLOW_PUBLIC_REGISTRATION:
            return Response(
                {'error': 'Public registration is disabled. Ask an administrator to create your account.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = RegisterSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.save()
            token, created = Token.objects.get_or_create(user=user)
            return Response({
                'token': token.key,
                'user': UserSerializer(user).data
            }, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class UserProfileAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        return Response(UserSerializer(request.user).data, status=status.HTTP_200_OK)

    def patch(self, request, *args, **kwargs):
        serializer = UserProfileUpdateSerializer(
            request.user,
            data=request.data,
            partial=True
        )
        if serializer.is_valid():
            serializer.save()
            return Response(UserSerializer(request.user).data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class DashboardAPIView(ActivityAccessMixin, APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        visible_complaints = visible_complaints_for_user(request.user, Complaint.objects.all())
        key = f'fabro:api-dashboard:v{cache_version()}:user:{request.user.pk}'
        data = cache.get(key)
        if data is None:
            data = visible_complaints.aggregate(
                total_complaints=Count('pk'),
                open_complaints=Count('pk', filter=Q(status='Open')),
                closed_complaints=Count('pk', filter=Q(status='Closed')),
                on_hold_complaints=Count('pk', filter=Q(status='On Hold')),
            )
            total_settings = MasterSetting.objects.count()
            data.update({
            'total_vehicles': YearRange.objects.count(),
            'total_skus': SKU.objects.count(),
            'total_settings': total_settings,
            'total_master_settings': total_settings,
            })
            cache.set(key, data, settings.DASHBOARD_CACHE_TTL)
        return Response(DashboardStatsSerializer(data).data, status=status.HTTP_200_OK)

from .serializers import SKUSerializer, YearRangeSerializer

class ComplaintListCreateAPIView(ActivityAccessMixin, ListCreateAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = ComplaintSerializer

    def get_serializer_class(self):
        return ComplaintListSerializer if self.request.method == 'GET' else ComplaintSerializer

    def get_queryset(self):
        return visible_complaints_for_user(
            self.request.user,
            Complaint.objects.select_related(
                'channel', 'country', 'person', 'case_sub_category',
                'series', 'material', 'sku', 'brand', 'model', 'sub_model', 'year',
                'created_by', 'assigned_factory_executive', 'closed_by',
            ).all().annotate(
                media_count=Count('media_files', distinct=True),
                approval_count=Count('approvals', distinct=True),
                sort_weight=Case(
                    When(status='Closed', then=Value(1)),
                    When(workflow_status='closed', then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            ).order_by('sort_weight', '-complaint_id')
        )

    @transaction.atomic
    def perform_create(self, serializer):
        if not can_user_create_complaint(self.request.user):
            raise PermissionDenied('Your role can view complaints but cannot create them.')
        case_type = serializer.validated_data.get('case_sub_category')
        complaint_type = (
            serializer.validated_data.get('complaint_type')
            or complaint_type_from_master_setting(case_type)
            or infer_complaint_type(case_type.name if case_type else '')
        )
        create_values = {
            'created_by': self.request.user,
            'complaint_type': complaint_type,
            'workflow_status': WorkflowStatuses.SUBMITTED,
            'date': timezone.localdate(),
        }
        if not can_user_create_complaint_type(self.request.user, complaint_type):
            raise PermissionDenied('Your role cannot create the selected complaint type.')
        try:
            create_values['country'] = reporting_country_for_user(self.request.user)
        except PermissionError as exc:
            raise PermissionDenied(str(exc)) from exc
        complaint = serializer.save(
            **create_values,
        )
        initialize_created_complaint(complaint, self.request.user)

class ComplaintRetrieveUpdateDestroyAPIView(ActivityAccessMixin, RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = ComplaintSerializer
    lookup_field = 'complaint_id'

    def get_queryset(self):
        return visible_complaints_for_user(
            self.request.user,
            Complaint.objects.select_related(
                'brand', 'model', 'sub_model', 'year', 'sku', 'channel', 'country',
                'created_by', 'person', 'case_sub_category', 'series', 'material',
            ).prefetch_related(
                'media_files',
                Prefetch('approvals', queryset=ComplaintApproval.objects.select_related('approver_user')),
                Prefetch('timeline_events', queryset=ComplaintTimeline.objects.select_related('user')),
            ),
        )

    def perform_update(self, serializer):
        complaint = serializer.instance
        if not can_user_edit_report_step(self.request.user, complaint):
            raise PermissionDenied('You are not allowed to edit this complaint at its current workflow step.')
        tracked_fields = {
            field_name: getattr(complaint, field_name)
            for field_name in serializer.validated_data
            if field_name in REPORT_EDITABLE_FIELDS
        }
        complaint = serializer.save(
            country=complaint.country,
            case_sub_category=complaint.case_sub_category,
            complaint_type=complaint.complaint_type,
        )
        record_report_edit(
            complaint,
            self.request.user,
            changes={
                field_name: (old_value, getattr(complaint, field_name))
                for field_name, old_value in tracked_fields.items()
            },
        )

    def perform_destroy(self, instance):
        if not is_workflow_admin(self.request.user):
            raise PermissionDenied('Only workflow administrators can delete complaints.')
        instance.delete()


class FactoryReviewAPIView(ActivityAccessMixin, APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, complaint_id, *args, **kwargs):
        complaint = visible_complaints_for_user(request.user, Complaint.objects.all()).filter(
            complaint_id=complaint_id,
        ).first()
        if not complaint:
            return Response({'error': 'Complaint not found.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = FactoryReviewInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            approvals = submit_factory_review(
                complaint,
                request.user,
                serializer.validated_data['factory_reason'],
                serializer.validated_data['factory_action_plan'],
                serializer.validated_data['factory_priority'],
            )
        except PermissionError as exc:
            raise PermissionDenied(str(exc)) from exc
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            'complaint': ComplaintSerializer(complaint).data,
            'approvals': ComplaintApprovalSerializer(approvals, many=True).data,
        }, status=status.HTTP_200_OK)


class ApprovalInboxAPIView(ActivityAccessMixin, ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = ComplaintApprovalSerializer

    def get_queryset(self):
        profile = get_user_profile(self.request.user)
        if not profile or profile.role != WorkflowRoles.APPROVER:
            raise PermissionDenied('Only configured approvers can access the approval inbox.')
        latest_round = ComplaintApproval.objects.filter(
            complaint_id=OuterRef('complaint_id'),
            review_stage=OuterRef('review_stage'),
        ).values('complaint_id').annotate(latest=Max('approval_round')).values('latest')
        return ComplaintApproval.objects.filter(
            approver_user=self.request.user,
            complaint__workflow_status__in=[
                WorkflowStatuses.AWAITING_APPROVAL,
                WorkflowStatuses.PARTIALLY_APPROVED,
                WorkflowStatuses.AWAITING_EXECUTION_VERIFICATION,
                WorkflowStatuses.EXECUTION_PARTIALLY_VERIFIED,
            ],
            approval_round=Subquery(latest_round[:1]),
        ).select_related('complaint', 'approver_user').order_by('-created_at')


class ApprovalDecisionAPIView(ActivityAccessMixin, APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, approval_id, *args, **kwargs):
        serializer = ApprovalDecisionInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            approval, outcome = record_approval_decision(
                approval_id,
                request.user,
                serializer.validated_data['decision'],
                serializer.validated_data.get('comment', ''),
            )
        except PermissionError as exc:
            raise PermissionDenied(str(exc)) from exc
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            'outcome': outcome,
            'approval': ComplaintApprovalSerializer(approval).data,
            'complaint': ComplaintSerializer(approval.complaint).data,
        })


class ComplaintStartActionAPIView(ActivityAccessMixin, APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, complaint_id, *args, **kwargs):
        complaint = visible_complaints_for_user(request.user, Complaint.objects.all()).filter(
            complaint_id=complaint_id,
        ).first()
        if not complaint:
            return Response({'error': 'Complaint not found.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            complaint = start_action_execution(complaint, request.user)
        except PermissionError as exc:
            raise PermissionDenied(str(exc)) from exc
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ComplaintSerializer(complaint).data)


class ComplaintFinalUpdateAPIView(ActivityAccessMixin, APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, complaint_id, *args, **kwargs):
        complaint = visible_complaints_for_user(request.user, Complaint.objects.all()).filter(
            complaint_id=complaint_id,
        ).first()
        if not complaint:
            return Response({'error': 'Complaint not found.'}, status=status.HTTP_404_NOT_FOUND)
        serializer = FinalComplaintUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            complaint = close_complaint_after_execution(
                complaint,
                request.user,
                serializer.validated_data['cad_date'],
                serializer.validated_data.get('production_updates_container', ''),
            )
        except PermissionError as exc:
            raise PermissionDenied(str(exc)) from exc
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ComplaintSerializer(complaint).data)


class ComplaintSubmitExecutionVerificationAPIView(ActivityAccessMixin, APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, complaint_id, *args, **kwargs):
        complaint = visible_complaints_for_user(request.user, Complaint.objects.all()).filter(
            complaint_id=complaint_id,
        ).first()
        if not complaint:
            return Response({'error': 'Complaint not found.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            approvals = submit_execution_for_verification(complaint, request.user)
        except PermissionError as exc:
            raise PermissionDenied(str(exc)) from exc
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        complaint.refresh_from_db()
        return Response({
            'complaint': ComplaintSerializer(complaint).data,
            'approvals': ComplaintApprovalSerializer(approvals, many=True).data,
        })


class NotificationListAPIView(ActivityAccessMixin, ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = NotificationSerializer

    def get_queryset(self):
        return Notification.objects.filter(recipient=self.request.user).select_related('complaint')


class NotificationReadAPIView(ActivityAccessMixin, APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, notification_id, *args, **kwargs):
        notification = Notification.objects.filter(pk=notification_id, recipient=request.user).first()
        if not notification:
            return Response({'error': 'Notification not found.'}, status=status.HTTP_404_NOT_FOUND)
        if not notification.is_read:
            notification.is_read = True
            notification.save(update_fields=['is_read'])
        return Response(NotificationSerializer(notification).data)

class SKUListCreateAPIView(ActivityAccessMixin, ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCatalogAdminOrReadOnly]
    serializer_class = SKUSerializer
    queryset = SKU.objects.select_related('region').all().order_by('code')

class SKURetrieveUpdateDestroyAPIView(ActivityAccessMixin, RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCatalogAdminOrReadOnly]
    serializer_class = SKUSerializer
    queryset = SKU.objects.all()

    def destroy(self, request, *args, **kwargs):
        from .services.sku_deletion import SKUDeletionBusy, SKUReferenced, delete_skus

        sku = self.get_object()
        try:
            delete_skus(SKU.objects.filter(pk=sku.pk))
        except SKUReferenced as error:
            return Response({"detail": str(error.message)}, status=status.HTTP_409_CONFLICT)
        except SKUDeletionBusy as error:
            return Response({"detail": str(error.message)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response(status=status.HTTP_204_NO_CONTENT)

class VehicleListCreateAPIView(ActivityAccessMixin, ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCatalogAdminOrReadOnly]
    serializer_class = YearRangeSerializer
    queryset = YearRange.objects.select_related('sub_model__model__brand').all().order_by('-id')

class VehicleRetrieveUpdateDestroyAPIView(ActivityAccessMixin, RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCatalogAdminOrReadOnly]
    serializer_class = YearRangeSerializer
    queryset = YearRange.objects.all()


    @transaction.atomic
    def perform_destroy(self, instance):
        from management.services.activity_permissions import protect_vehicle_files
        protect_vehicle_files([instance.pk], self.request.user)
        instance.delete()
