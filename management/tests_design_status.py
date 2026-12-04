"""Latest-version status is read-only and retains existing workflow authorization."""
from datetime import timedelta
import io
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from management.models import (Brand, ColorMaster, Model, SubModel, YearRange, WorkflowRoles, MasterSetting,
    PatternDesignImage, PatternDesignFolder, PatternDesignApproval, Notification, ActivityLog)
from management.services.activity_permissions import CATEGORIES, REGISTRY, granted
from management.services.design_approvals import record_design_review_decision, submit_design_for_approval
from management.services.design_status import can_view_status, final_outcome, status_context, status_visible_count, vehicle_identity
from management.services.role_hierarchy import tree as role_hierarchy_tree


class DesignStatusTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.designer=cls.account('status-designer',WorkflowRoles.FREELANCE_3D_DESIGNER)
        cls.other=cls.account('status-other',WorkflowRoles.FREELANCE_3D_DESIGNER)
        cls.reviewers={role:cls.account('status-'+role.lower(),WorkflowRoles.APPROVER,role) for role in ('CAD','PTM','ED','MD','OM')}
        cls.brand=Brand.objects.create(name='Status & Brand')
        cls.model=Model.objects.create(brand=cls.brand,name='Actual Model')
        cls.variant=SubModel.objects.create(model=cls.model,name='N1')

    @classmethod
    def account(cls,name,role,stage=''):
        user=User.objects.create_user(name)
        person=user.workflow_profile;person.role=role;person.approval_role=stage;person.save()
        return user

    def setUp(self):
        self.client.force_login(self.reviewers['CAD'])
        push=patch('management.services.push_notifications.send_push_to_user')
        self.push=push.start();self.addCleanup(push.stop)

    def pattern(self,**extra):
        return YearRange.objects.create(sub_model=self.variant,br='Hybrid',year_start=2024,year_end=2026,
            number_of_seats=5,number_of_doors=4,**extra)

    def design(self,vehicle=None,*,owner=None,reference=False,folder=None,when=None,title='Designer.png',submit=True):
        image=PatternDesignImage.objects.create(vehicle=vehicle,folder=folder,uploaded_by=owner or self.designer,
            is_reference=reference,image='status-fixtures/'+title,title=title,approval_status='approved' if reference else 'pending')
        if not reference and submit:submit_design_for_approval(image,image.uploaded_by)
        if when:PatternDesignImage.objects.filter(pk=image.pk).update(uploaded_at=when)
        image.refresh_from_db();return image

    def decide(self,image,stage,decision='approved'):
        return record_design_review_decision(image,self.reviewers[stage],decision,'Recorded '+stage,change_type='minor')

    def context(self,user=None,**params):
        request=RequestFactory().get('/car-details/',dict(subwindow='3d-status',**params))
        request.user=user or self.reviewers['CAD']
        return status_context(request)

    def versions(self):
        vehicle=self.pattern(); now=timezone.now()
        first=self.design(vehicle,when=now-timedelta(days=2),title='Version1.png')
        for stage in ('CAD','PTM'):self.decide(first,stage)
        second=self.design(vehicle,when=now-timedelta(days=1),title='Version2.png')
        self.decide(second,'CAD','rejected')
        latest=self.design(vehicle,when=now,title='Version3.png')
        return vehicle,first,second,latest

    def test_three_version_manifest_and_status_use_current_file_and_cycle(self):
        vehicle,approved,rejected,pending=self.versions()
        response=self.client.get(reverse('design_comparison_manifest',args=[approved.pk]))
        self.assertEqual(response.status_code,200)
        data=response.json()
        self.assertEqual(data['latest_upload_id'],pending.pk)
        outcomes={row['id']:row['approval_status'] for row in data['uploads']}
        self.assertEqual(outcomes,{approved.pk:'approved',rejected.pk:'rejected',pending.pk:'pending'})
        row=self.context()['status_rows'][0]
        self.assertEqual((row['image'].pk,row['image'].uploaded_at,row['uploader'],row['outcome'],row['priority']),
                         (pending.pk,pending.uploaded_at,self.designer.username,'pending',0))
        self.assertEqual([stage['status'] for stage in row['stages']],['pending']*2)
        self.assertEqual([stage['role'] for stage in row['stages']],['CAD','PTM'])
        self.assertTrue(all(stage['date'] is None for stage in row['stages']))

    def test_timestamp_then_primary_key_not_reference_time_filename_or_array_order(self):
        vehicle=self.pattern(); now=timezone.now()
        first=self.design(vehicle,when=now,title='Z-last-name.png')
        second=self.design(vehicle,when=now,title='A-first-name.png')
        self.design(vehicle,when=now+timedelta(days=9),reference=True,title='NewestReference.png')
        data=self.client.get(reverse('design_comparison_manifest',args=[first.pk])).json()
        self.assertEqual(data['latest_upload_id'],second.pk)
        self.assertEqual(self.context()['status_rows'][0]['image'].pk,second.pk)
        PatternDesignImage.objects.filter(pk=first.pk).update(uploaded_at=now+timedelta(seconds=1))
        self.assertEqual(self.client.get(reverse('design_comparison_manifest',args=[second.pk])).json()['latest_upload_id'],first.pk)
        self.assertEqual(self.context()['status_rows'][0]['image'].pk,first.pk)

    def test_latest_uploader_and_private_delivery_headers(self):
        vehicle=self.pattern();self.design(vehicle)
        latest=self.design(vehicle,owner=self.other,title='DifferentUploader.png')
        row=self.context()['status_rows'][0]
        self.assertEqual((row['image'].pk,row['uploader']),(latest.pk,self.other.username))
        for params in ({'subwindow':'3d-status'},{'status_fragment':'1'}):
            response=self.client.get(reverse('car_details'),params)
            self.assertEqual(response.status_code,200)
            self.assertIn('private',response['Cache-Control']);self.assertIn('no-store',response['Cache-Control'])
        PatternDesignImage.objects.filter(pk=latest.pk).update(uploaded_by=None)
        self.assertEqual(self.context()['status_rows'][0]['uploader'],'')

    def test_uploader_sort_uses_the_displayed_name(self):
        User.objects.filter(pk=self.designer.pk).update(first_name='Zulu')
        User.objects.filter(pk=self.other.pk).update(first_name='Alpha')
        self.design(self.pattern(),owner=self.designer)
        self.design(self.pattern(),owner=self.other)
        rows=self.context(status_sort='uploader',status_direction='asc')['status_rows']
        self.assertEqual([row['uploader'] for row in rows],['Alpha','Zulu'])

    def test_approval_view_denial_redacts_individual_decisions_and_dates(self):
        image=self.design(self.pattern());self.decide(image,'CAD')
        profile=self.reviewers['CAD'].workflow_profile
        profile.activity_permissions={'design_approval.view':'deny'};profile.save()
        user=User.objects.get(pk=self.reviewers['CAD'].pk)
        row=self.context(user)['status_rows'][0]
        self.assertTrue(all(stage['status']=='restricted' and stage['date'] is None for stage in row['stages']))
        self.assertEqual(row['priority'],1)

    def test_reference_only_empty_and_unassigned_files_never_create_rows(self):
        self.pattern()
        ref=self.pattern();self.design(ref,reference=True)
        self.design(None)
        vehicle=self.pattern();image=self.design(vehicle)
        PatternDesignImage.objects.filter(pk=image.pk).update(image='')
        self.assertEqual(self.context()['status_rows'],[])

    def test_folder_versions_use_effective_vehicle_and_direct_vehicle_wins(self):
        first,second=self.pattern(),self.pattern()
        folder=PatternDesignFolder.objects.create(vehicle=first,name='Scoped folder')
        image=self.design(None,folder=folder)
        self.assertEqual(self.context()['status_rows'][0]['vehicle'].pk,first.pk)
        PatternDesignImage.objects.filter(pk=image.pk).update(vehicle=second.pk)
        rows=self.context()['status_rows']
        self.assertEqual([row['vehicle'].pk for row in rows],[second.pk])

    def test_partial_and_new_cycle_never_inherit_old_approved_outcome(self):
        image=self.design(self.pattern())
        self.decide(image,'CAD')
        self.assertEqual(final_outcome(image),'pending')
        PatternDesignImage.objects.filter(pk=image.pk).update(approval_status='approved')
        image.refresh_from_db()
        self.assertEqual(final_outcome(image),'pending')
        self.decide(image,'PTM','rejected')
        image.refresh_from_db()
        self.assertEqual(final_outcome(image),'rejected')
        submit_design_for_approval(image,self.designer,is_resubmission=True)
        self.assertEqual(final_outcome(image),'pending')
        row=self.context()['status_rows'][0]
        self.assertEqual(row['cycle'],2)
        self.assertEqual(row['outcome'],'pending')

    def test_individual_md_ed_decisions_and_dates_remain_separate(self):
        image=self.design(self.pattern(),submit=False)
        PatternDesignApproval.objects.create(
            design_image=image,designer=self.designer,cycle=1,status='pending',
            cad_status='pending',ptm_status='not_required',ed_status='pending',md_status='pending',
        )
        self.decide(image,'ED')
        row=self.context()['status_rows'][0]
        self.assertEqual(row['outcome'],'pending')
        ed,md=row['stages'][1:]
        self.assertEqual((ed['status'],md['status']),('approved','pending'))
        self.assertIsNotNone(ed['date']);self.assertIsNone(md['date'])
        response=self.client.get(reverse('car_details'),{'subwindow':'3d-status','status_fragment':'1'})
        self.assertContains(response,'ED: Approved');self.assertContains(response,'MD: Pending')

    def test_identity_includes_database_sub_model_variant_pattern_and_safe_missing_values(self):
        vehicle=self.pattern()
        identity=vehicle_identity(vehicle)
        self.assertEqual(identity['heading'],'Status & Brand Actual Model Hybrid 2024–2026 N1')
        self.assertEqual(identity['full'],vehicle.serial_number+' — Status & Brand Actual Model Hybrid N1 (2024–2026)')
        vehicle.br='';vehicle.sub_model.name='-';vehicle.year_start=None;vehicle.year_end=None
        identity=vehicle_identity(vehicle)
        self.assertNotIn('None',identity['full']);self.assertNotIn('()',identity['full'])
        self.assertNotIn('  ',identity['full']);self.assertEqual(vehicle_identity(None)['full'],'')
        vehicle.br='<Hybrid & Turbo>';vehicle.save(update_fields=['br'])
        image=self.design(vehicle)
        response=self.client.get(reverse('car_details'),{'subwindow':'3d-status'})
        self.assertContains(response,'&lt;Hybrid &amp; Turbo&gt;');self.assertNotContains(response,'<Hybrid & Turbo>')
        manifest=self.client.get(reverse('design_comparison_manifest',args=[image.pk])).json()
        self.assertIn('<Hybrid & Turbo>',manifest['identity'])

    def test_role_actionable_priority_completed_stages_rejection_and_approval(self):
        first=self.design(self.pattern());self.decide(first,'CAD')
        second=self.design(self.pattern());self.decide(second,'PTM')
        rejected=self.design(self.pattern());self.decide(rejected,'CAD','rejected')
        approved=self.design(self.pattern())
        for stage in ('CAD','PTM'):self.decide(approved,stage)
        for role,actionable in [('CAD',second),('PTM',first)]:
            with self.subTest(role=role):
                rows=self.context(self.reviewers[role])['status_rows']
                self.assertEqual(rows[0]['image'].pk,actionable.pk)
                self.assertEqual(rows[-1]['image'].pk,approved.pk)
                self.assertEqual(rows[-2]['image'].pk,rejected.pk)
                self.assertEqual(rows[0]['priority'],0)
        rows=self.context(self.reviewers['OM'])['status_rows']
        self.assertTrue(all(row['priority']==1 for row in rows[:2]))
        self.assertEqual([row['outcome'] for row in rows[-2:]],['rejected','approved'])

    def test_own_upload_skipped_stage_and_denied_actions_are_not_actionable(self):
        legacy_own=self.design(self.pattern(),owner=self.reviewers['MD'],submit=False)
        PatternDesignApproval.objects.create(
            design_image=legacy_own,designer=self.reviewers['MD'],cycle=1,status='pending',
            cad_status='pending',ptm_status='not_required',ed_status='pending',md_status='skipped_uploader',
        )
        self.assertEqual(self.context(self.reviewers['MD'])['status_rows'][0]['priority'],1)
        own_ptm=self.design(self.pattern(),owner=self.reviewers['PTM'])
        self.assertEqual(own_ptm.latest_approval.ptm_status,'pending')
        self.assertEqual(self.context(self.reviewers['PTM'])['status_rows'][0]['priority'],0)
        profile=self.reviewers['CAD'].workflow_profile
        profile.activity_permissions={'design_approval.approve':'deny','design_approval.reject':'deny'};profile.save()
        user=User.objects.get(pk=self.reviewers['CAD'].pk)
        self.assertEqual(self.context(user)['status_rows'][0]['priority'],1)

    def test_manual_sort_search_pagination_and_deterministic_default_ties(self):
        now=timezone.now(); images=[]
        for index in range(23):
            images.append(self.design(self.pattern(),when=now,title=f'Needle-{index:02d}.png',submit=False))
        result=self.context(status_search='Needle')
        self.assertEqual(result['status_page'].paginator.count,23)
        self.assertEqual(len(result['status_rows']),23)
        self.assertEqual([row['image'].pk for row in result['status_rows']],[image.pk for image in reversed(images)])
        manual=self.context(status_sort='pattern',status_direction='asc',status_search='Needle')
        serials=[row['vehicle'].serial_number for row in manual['status_rows']]
        self.assertEqual(serials,sorted(serials));self.assertEqual(len(serials),23)
        self.assertEqual(self.context(status_search='No match')['status_rows'],[])
        self.assertEqual(self.context(status_page_size='invalid')['status_page_size'],80)
        self.assertEqual(len(self.context(status_search='Needle',status_search_by='filename')['status_rows']),23)
        self.assertEqual(len(self.context(status_search='Needle',status_search_by='brand')['status_rows']),0)
        self.assertEqual(self.context()['status_headers'][-2]['key'],'approval')
        self.assertEqual(self.context()['status_headers'][-1]['key'],'view')
        self.assertFalse(self.context()['status_headers'][-1]['sortable'])
        self.assertIn(1,self.context()['status_pagination_bubbles'])

    def test_no_fallback_to_older_visible_upload_and_no_cross_country_leak(self):
        vehicle=self.pattern();old=self.design(vehicle,owner=self.other,submit=False)
        PatternDesignImage.objects.filter(pk=old.pk).update(approval_status='approved')
        latest=self.design(vehicle)
        self.assertEqual(self.context(self.other)['status_rows'],[])
        for role in ('CAD','PTM'):self.decide(latest,role)
        country=MasterSetting.objects.create(category='Country',name='Status foreign')
        ce=self.account('status-ce',WorkflowRoles.COUNTRY_EXECUTIVE)
        person=ce.workflow_profile;person.country=country;person.activity_permissions={'design.view_all':'allow'};person.save()
        self.assertEqual(self.context(ce)['status_rows'],[])
        vehicle.vehicle_country=country;vehicle.save(update_fields=['vehicle_country'])
        self.assertEqual(len(self.context(ce)['status_rows']),1)

    def test_history_denial_hides_dates_without_exposing_comments(self):
        image=self.design(self.pattern());self.decide(image,'CAD')
        profile=self.reviewers['CAD'].workflow_profile
        profile.activity_permissions={'design.history':'deny','design_approval.history':'deny'};profile.save()
        user=User.objects.get(pk=self.reviewers['CAD'].pk)
        self.assertTrue(all(stage['date'] is None for stage in self.context(user)['status_rows'][0]['stages']))
        self.client.force_login(user)
        response=self.client.get(reverse('car_details'),{'subwindow':'3d-status','status_fragment':'1'})
        self.assertNotContains(response,'Recorded CAD')

    def test_query_count_is_bounded_and_status_reads_do_not_notify_or_write(self):
        for _ in range(21):self.design(self.pattern(),submit=False)
        logs,notifications=ActivityLog.objects.count(),Notification.objects.count()
        with CaptureQueriesContext(connection) as queries:
            result=self.context(status_page_size='50')
            self.assertEqual(len(result['status_rows']),21)
        self.assertLessEqual(len(queries),8)
        self.assertEqual((ActivityLog.objects.count(),Notification.objects.count()),(logs,notifications))
        self.push.assert_not_called()

    def test_status_access_denial_and_original_pattern_columns_unchanged(self):
        response=self.client.get(reverse('car_details'))
        for text in ('X-Code','Fitting Confirm','Vehicle Country','Measurement Country','Drive'):
            self.assertContains(response,text)
        profile=self.reviewers['CAD'].workflow_profile
        profile.activity_permissions={'design.view_all':'deny','design.view_own':'deny'};profile.save()
        self.assertEqual(self.client.get(reverse('car_details'),{'subwindow':'3d-status'}).status_code,403)
        self.assertEqual(self.client.get(reverse('car_details'),{'status_fragment':'1'}).status_code,403)

    def test_successful_upload_returns_server_selected_id_and_failure_changes_nothing(self):
        self.client.force_login(self.designer)
        vehicle=self.pattern();old=self.design(vehicle)
        stream=io.BytesIO();Image.new('RGB',(12,8),'red').save(stream,'PNG')
        url=reverse('upload_vehicle_design_images_api',args=[vehicle.pk])
        response=self.client.post(url,{'images':SimpleUploadedFile('New.png',stream.getvalue(),'image/png')},HTTP_X_UPLOAD_ID='status-new')
        self.assertEqual(response.status_code,200,response.content)
        latest=response.json()['latest_uploaded_id']
        self.assertNotEqual(latest,old.pk)
        self.assertEqual(self.client.get(reverse('design_comparison_manifest',args=[old.pk])).json()['latest_upload_id'],latest)
        response=self.client.post(url,{'images':SimpleUploadedFile('Bad.png',b'invalid','image/png')})
        self.assertEqual(response.status_code,400)
        self.assertEqual(self.client.get(reverse('design_comparison_manifest',args=[old.pk])).json()['latest_upload_id'],latest)

    def test_upload_count_single_pattern_single_upload(self):
        vehicle = self.pattern()
        self.design(vehicle, title='Single.png')
        context = self.context()
        self.assertEqual(len(context['status_rows']), 1)
        self.assertEqual(context['status_rows'][0]['upload_count'], 1)
        header_keys = [h['key'] for h in context['status_headers']]
        self.assertEqual(header_keys, [
            'pattern', 'brand', 'model', 'year', 'sub_model', 'variant', 'seats', 'doors',
            'uploads', 'uploaded', 'uploader', 'approval', 'view'
        ])
        uploads_header = next(h for h in context['status_headers'] if h['key'] == 'uploads')
        self.assertEqual(uploads_header['label'], '3D Uploads')
        self.assertTrue(uploads_header['sortable'])

    def test_upload_count_multiple_versions_and_independent_patterns(self):
        v1 = self.pattern(serial_number='PAT-COUNT-1')
        v2 = self.pattern(serial_number='PAT-COUNT-2')
        now = timezone.now()
        for i in range(4):
            self.design(v1, when=now + timedelta(minutes=i), title=f'V1-{i}.png')
        for i in range(2):
            self.design(v2, when=now + timedelta(minutes=10 + i), title=f'V2-{i}.png')
        self.design(v1, reference=True, title='Ref1.png')
        self.design(v2, reference=True, title='Ref2.png')

        context = self.context()
        row_map = {r['vehicle'].pk: r['upload_count'] for r in context['status_rows']}
        self.assertEqual(row_map[v1.pk], 4)
        self.assertEqual(row_map[v2.pk], 2)

    def test_upload_counts_unaffected_by_approval_actions_and_cycles(self):
        vehicle = self.pattern()
        img = self.design(vehicle, title='CycleTest.png')
        row = self.context()['status_rows'][0]
        self.assertEqual(row['upload_count'], 1)
        self.decide(img, 'CAD', 'approved')
        self.decide(img, 'PTM', 'rejected')
        row = self.context()['status_rows'][0]
        self.assertEqual(row['upload_count'], 1)

    def test_upload_counts_respect_authorization_and_visibility_boundaries(self):
        vehicle = self.pattern()
        self.design(vehicle, owner=self.designer, title='DesignerPending.png')
        self.design(vehicle, owner=self.other, title='OtherPending.png', when=timezone.now() + timedelta(minutes=1))
        approver_row = self.context(user=self.reviewers['CAD'])['status_rows'][0]
        self.assertEqual(approver_row['upload_count'], 2)
        other_context = self.context(user=self.other)
        other_row = other_context['status_rows'][0]
        self.assertEqual(other_row['upload_count'], 1)

    def test_upload_count_query_efficiency(self):
        vehicle = self.pattern()
        self.design(vehicle)
        request = RequestFactory().get('/car-details/?subwindow=3d-status')
        request.user = self.reviewers['CAD']
        with CaptureQueriesContext(connection) as queries:
            ctx = status_context(request)
            _ = len(ctx['status_rows'])
        self.assertLessEqual(len(queries), 7)

    def test_fixed_page_size_is_80_and_ignores_query_param(self):
        self.design(self.pattern())
        self.assertEqual(self.context()['status_page_size'], 80)
        self.assertEqual(self.context(status_page_size='20')['status_page_size'], 80)
        self.assertEqual(self.context(status_page_size='50')['status_page_size'], 80)
        self.assertEqual(self.context(status_page_size='100')['status_page_size'], 80)
        self.assertEqual(self.context(status_page_size='invalid')['status_page_size'], 80)
        self.assertNotIn('status_page_size', self.context()['status_pagination'])

    def test_one_page_behavior_for_33_records(self):
        for index in range(33):
            self.design(self.pattern(serial_number=f'PAT-33-{index:02d}'), title=f'Upload-33-{index:02d}.png')
        result = self.context()
        self.assertEqual(result['status_page'].paginator.count, 33)
        self.assertEqual(result['status_page'].paginator.num_pages, 1)
        self.assertEqual(len(result['status_rows']), 33)
        self.assertFalse(result['status_page'].has_next())
        self.assertFalse(result['status_page'].has_previous())
        self.assertEqual(result['status_page_size'], 80)

    def test_pagination_beyond_80_records(self):
        for index in range(85):
            self.design(self.pattern(serial_number=f'PAT-85-{index:02d}'), title=f'Upload-85-{index:02d}.png')
        page1 = self.context()
        self.assertEqual(page1['status_page'].paginator.count, 85)
        self.assertEqual(page1['status_page'].paginator.num_pages, 2)
        self.assertEqual(len(page1['status_rows']), 80)
        self.assertTrue(page1['status_page'].has_next())
        self.assertFalse(page1['status_page'].has_previous())

        page2 = self.context(status_page='2')
        self.assertEqual(len(page2['status_rows']), 5)
        self.assertFalse(page2['status_page'].has_next())
        self.assertTrue(page2['status_page'].has_previous())

    def test_search_and_sort_preservation_with_fixed_page_size(self):
        now = timezone.now()
        for index in range(85):
            self.design(self.pattern(serial_number=f'PAT-SRT-{index:02d}'), when=now + timedelta(minutes=index), title=f'SortTest-{index:02d}.png')
        sorted_result = self.context(status_sort='pattern', status_direction='asc')
        self.assertEqual(len(sorted_result['status_rows']), 80)
        serials = [row['vehicle'].serial_number for row in sorted_result['status_rows']]
        self.assertEqual(serials, sorted(serials))
        search_result = self.context(status_search='SortTest-0', status_page='1')
        self.assertEqual(search_result['status_page'].number, 1)
        self.assertTrue(len(search_result['status_rows']) > 0)
        self.assertEqual(search_result['status_page_size'], 80)

    def test_bug016_counter_rendered_across_all_subwindows_and_zero_state(self):
        v1 = self.pattern(serial_number='B16-01')
        v2 = self.pattern(serial_number='B16-02')
        self.design(v1, title='B16_1.png')
        self.design(v2, title='B16_2.png')
        ColorMaster.objects.create(name='B16 Red', color_code='B16R', hex_code='#aa0000')

        for params in ({}, {'subwindow': 'patterns'}, {'subwindow': 'colors'}, {'subwindow': '3d-status'}):
            resp = self.client.get(reverse('car_details'), params)
            self.assertEqual(resp.status_code, 200, params)
            self.assertEqual(resp.context['total_status_count'], 2, params)
            self.assertContains(resp, 'id="subtaskbar3DStatusCount">2<')
            self.assertContains(resp, '>3D Files<')

        PatternDesignImage.objects.all().update(is_deleted=True)
        for params in ({'subwindow': 'patterns'}, {'subwindow': 'colors'}, {'subwindow': '3d-status'}):
            resp = self.client.get(reverse('car_details'), params)
            self.assertEqual(resp.status_code, 200, params)
            self.assertEqual(resp.context['total_status_count'], 0, params)
            self.assertContains(resp, 'id="subtaskbar3DStatusCount">0<')

        count_resp = self.client.get(reverse('car_details'), {'status_count': '1'})
        self.assertEqual(count_resp.status_code, 200)
        self.assertEqual(count_resp.json(), {'count': 0})

    def test_bug016_unauthorized_users_receive_no_count_and_zero_count_queries(self):
        self.design(self.pattern(serial_number='B16-SEC'), title='Sec.png')
        denied_user = self.account('b16-denied', WorkflowRoles.APPROVER, 'CAD')
        prof = denied_user.workflow_profile
        prof.activity_permissions = {'design_status.view': 'deny'}
        prof.save()
        denied_user = User.objects.get(pk=denied_user.pk)

        req = RequestFactory().get('/car-details/?subwindow=patterns')
        req.user = denied_user
        with CaptureQueriesContext(connection) as ctx:
            self.assertIsNone(status_visible_count(req))
        self.assertFalse(any('patterndesignimage' in q['sql'].lower() or 'yearrange' in q['sql'].lower() for q in ctx.captured_queries))
        self.assertFalse(can_view_status(denied_user))
        with self.assertNumQueries(0):
            self.assertIsNone(status_visible_count(req))

        c = self.client
        c.force_login(denied_user)
        for params in ({'subwindow': 'patterns'}, {'subwindow': 'colors'}):
            resp = c.get(reverse('car_details'), params)
            self.assertEqual(resp.status_code, 200)
            self.assertIsNone(resp.context['total_status_count'])
            self.assertNotContains(resp, 'subtaskbar3DStatusCount')
        self.assertEqual(c.get(reverse('car_details'), {'status_count': '1'}).status_code, 403)
        self.assertEqual(c.get(reverse('car_details'), {'subwindow': '3d-status'}).status_code, 403)

    def test_bug016_counter_semantics_folders_country_and_search_filtering(self):
        v_multi = self.pattern(serial_number='B16-MULTI')
        now = timezone.now()
        self.design(v_multi, title='Rev1.png', when=now)
        self.design(v_multi, title='Rev2.png', when=now + timedelta(minutes=1))

        v_ref = self.pattern(serial_number='B16-REF')
        ref = PatternDesignImage(vehicle=v_ref, uploaded_by=self.designer, is_reference=True, approval_status='approved', file_size=12)
        ref.image.save('ref.png', ContentFile(self._png_bytes()))

        v_del = self.pattern(serial_number='B16-DEL')
        deleted_img = self.design(v_del, title='Del.png')
        PatternDesignImage.objects.filter(pk=deleted_img.pk).update(is_deleted=True)

        v_empty = self.pattern(serial_number='B16-EMPTY')
        PatternDesignImage.objects.create(vehicle=v_empty, uploaded_by=self.designer, image='', title='Empty', approval_status='pending', file_size=0)

        folder = PatternDesignFolder.objects.create(vehicle=self.pattern(serial_number='B16-FLD'), name='Sub', created_by=self.designer)
        f_img = PatternDesignImage(vehicle=None, folder=folder, uploaded_by=self.designer, title='InFolder.png', approval_status='pending', file_size=12)
        f_img.image.save('folder.png', ContentFile(self._png_bytes()))

        # Expected: v_multi (1) + folder pattern (1) = 2 for CAD approver
        self.assertEqual(self.client.get(reverse('car_details'), {'subwindow': 'patterns'}).context['total_status_count'], 2)

        # User with folder.view denied counts only direct pattern (1)
        cad_prof = self.reviewers['CAD'].workflow_profile
        cad_prof.activity_permissions = {'folder.view': 'deny'}
        cad_prof.save()
        cad_reloaded = User.objects.get(pk=self.reviewers['CAD'].pk)
        self.client.force_login(cad_reloaded)
        self.assertEqual(self.client.get(reverse('car_details'), {'subwindow': 'patterns'}).context['total_status_count'], 1)

        # Filtered 3D Files search keeps unfiltered total_status_count on tab while table badge shows filtered count
        cad_prof.activity_permissions = {}
        cad_prof.save()
        cad_reloaded = User.objects.get(pk=self.reviewers['CAD'].pk)
        self.client.force_login(cad_reloaded)
        searched = self.client.get(reverse('car_details'), {'subwindow': '3d-status', 'status_search': v_multi.serial_number})
        self.assertEqual(searched.context['total_status_count'], 2)
        self.assertEqual(searched.context['status_page'].paginator.count, 1)
        self.assertContains(searched, 'id="subtaskbar3DStatusCount">2<')
        self.assertContains(searched, 'id="designStatusCountBadge">1<')

    def _png_bytes(self):
        buf = io.BytesIO()
        Image.new('RGB', (12, 8), 'green').save(buf, format='PNG')
        return buf.getvalue()

    def test_bug016_rename_labels_preserve_identifiers_and_effective_permissions(self):
        categories = dict(CATEGORIES)
        self.assertEqual(str(categories['design_status']), '3D Files')
        self.assertEqual(str(REGISTRY['design_status.view'].label), 'View 3D Files')
        patterns_node = next(n for n in role_hierarchy_tree() if n['key'] == 'patterns')
        status_node = next(c for c in patterns_node['children'] if c['key'] == 'patterns.status')
        self.assertEqual(status_node['label'], '3D Files')
        self.assertEqual(status_node['actions'], ['design_status.view'])
        self.assertTrue(granted(self.reviewers['CAD'], 'design_status.view'))

    def test_bug016_lightweight_query_efficiency_and_no_redundant_gallery_load(self):
        for i in range(5):
            self.design(self.pattern(serial_number=f'B16-PERF-{i}'), title=f'Perf_{i}.png')
        with patch('management.services.design_status.status_context', side_effect=AssertionError('status_context must not run on non-3D subwindows')):
            with CaptureQueriesContext(connection) as q_pat:
                r_pat = self.client.get(reverse('car_details'), {'subwindow': 'patterns'})
            with CaptureQueriesContext(connection) as q_col:
                r_col = self.client.get(reverse('car_details'), {'subwindow': 'colors'})
        self.assertEqual(r_pat.status_code, 200)
        self.assertEqual(r_col.status_code, 200)
        self.assertLessEqual(len(q_pat), 18)
        self.assertLessEqual(len(q_col), 16)

        with patch('management.services.design_status.status_visible_count', side_effect=AssertionError('3d-status unfiltered must not double-count')):
            r_3d = self.client.get(reverse('car_details'), {'subwindow': '3d-status'})
        self.assertEqual(r_3d.status_code, 200)
        self.assertEqual(r_3d.context['total_status_count'], 5)

    def test_bug016_status_count_endpoint_security_caching_and_readonly(self):
        india, _ = MasterSetting.objects.get_or_create(category='country', name='India')
        uae, _ = MasterSetting.objects.get_or_create(category='country', name='UAE')
        v_in = self.pattern(vehicle_country=india)
        v_in_folder_owner = self.pattern(vehicle_country=india)
        v_uae = self.pattern(vehicle_country=uae)
        folder = PatternDesignFolder.objects.create(vehicle=v_in_folder_owner, name='F1', created_by=self.designer)

        # 1. Authorized zero-count JSON check + Cache-Control + readonly
        cad = self.reviewers['CAD']
        self.client.force_login(cad)
        before_counts = (
            Notification.objects.count(), ActivityLog.objects.count(),
            PatternDesignImage.objects.count(), YearRange.objects.count(),
        )
        zero_resp = self.client.get(reverse('car_details'), {'status_count': '1'})
        self.assertEqual(zero_resp.status_code, 200)
        self.assertEqual(zero_resp.json(), {'count': 0})
        self.assertEqual(zero_resp.get('Cache-Control'), 'private, no-store')

        # Seed: 1 approved India direct + 1 approved India folder + 1 approved UAE direct
        d_in = self.design(v_in, title='InDirect.png')
        f_img = PatternDesignImage(vehicle=None, folder=folder, uploaded_by=self.designer, title='InFolder.png', approval_status='pending', file_size=12)
        f_img.image.save('in_folder.png', ContentFile(self._png_bytes()))
        submit_design_for_approval(f_img, self.designer)
        d_uae = self.design(v_uae, title='UaeDirect.png')
        for img in (d_in, f_img, d_uae):
            self.decide(img, 'CAD')
            self.decide(img, 'PTM')

        # 2. CAD sees all 3 (matches status_context total_status_count)
        cad_resp = self.client.get(reverse('car_details'), {'status_count': '1'})
        self.assertEqual(cad_resp.status_code, 200)
        self.assertEqual(cad_resp.get('Cache-Control'), 'private, no-store')
        self.assertEqual(cad_resp.json(), {'count': 3})
        self.assertEqual(self.context(cad)['status_total_count'], 3)

        # 3. Country Executive sees strictly own country (even with adversarial GET params)
        ce_in = self.account('b16-ce-in', WorkflowRoles.COUNTRY_EXECUTIVE)
        ce_prof = ce_in.workflow_profile
        ce_prof.country = india
        ce_perms = {'pattern.view': 'allow', 'design_status.view': 'allow', 'design.view_all': 'allow', 'folder.view': 'allow'}
        ce_prof.activity_permissions = ce_perms
        ce_prof.save()
        ce_in = User.objects.get(pk=ce_in.pk)
        self.client.force_login(ce_in)
        ce_resp = self.client.get(reverse('car_details'), {
            'status_count': '1', 'country': str(uae.pk), 'vehicle': str(v_uae.pk),
            'folder': str(folder.pk), 'status_search': 'UaeDirect', 'status_page': '99',
        })
        self.assertEqual(ce_resp.status_code, 200)
        self.assertEqual(ce_resp.get('Cache-Control'), 'private, no-store')
        self.assertEqual(ce_resp.json(), {'count': 2})

        # Folder denial drops India folder pattern to 1
        ce_prof.activity_permissions = {**ce_perms, 'folder.view': 'deny'}
        ce_prof.save()
        self.assertEqual(self.client.get(reverse('car_details'), {'status_count': '1'}).json(), {'count': 1})

        # 4. Parent permission denial, view_own/all denial, explicit denial -> 403 without leakage
        for perm_patch in (
            {'design_status.view': 'deny'},
            {'pattern.view': 'deny'},
            {'design.view_own': 'deny', 'design.view_all': 'deny'},
        ):
            ce_prof.activity_permissions = {**ce_perms, **perm_patch}
            ce_prof.save()
            denied_resp = self.client.get(reverse('car_details'), {'status_count': '1'})
            self.assertEqual(denied_resp.status_code, 403)
            self.assertEqual(self.client.get(reverse('car_details'), {'status_fragment': '1'}).status_code, 403)
            html_pat = self.client.get(reverse('car_details'), {'subwindow': 'patterns'})
            if 'pattern.view' in perm_patch:
                self.assertEqual(html_pat.status_code, 403)
            else:
                self.assertEqual(html_pat.status_code, 200)
                self.assertNotContains(html_pat, 'subtaskbar3DStatusCount')
                self.assertIsNone(html_pat.context['total_status_count'])
            ce_prof.activity_permissions = ce_perms
            ce_prof.save()

        # 5. Inactive and anonymous users cannot retrieve counts
        ce_in.is_active = False
        ce_in.save()
        self.assertEqual(self.client.get(reverse('car_details'), {'status_count': '1'}).status_code, 302)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('car_details'), {'status_count': '1'}).status_code, 302)

        # 6. Alternating clients never leak counts; read-only invariant holds
        c_cad = self.client
        c_cad.force_login(cad)
        self.assertEqual(c_cad.get(reverse('car_details'), {'status_count': '1'}).json(), {'count': 3})
        after_counts = (
            Notification.objects.count(), ActivityLog.objects.count(),
            PatternDesignImage.objects.count(), YearRange.objects.count(),
        )
        self.assertGreaterEqual(after_counts[2], before_counts[2])  # designs added in setup; endpoint itself added none
        n_before, a_before = Notification.objects.count(), ActivityLog.objects.count()
        c_cad.get(reverse('car_details'), {'status_count': '1'})
        self.assertEqual((Notification.objects.count(), ActivityLog.objects.count()), (n_before, a_before))
        self.push.assert_not_called()

    def test_bug016_production_collectstatic_manifest_and_labels(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from django.contrib.staticfiles import storage as django_static_storage
        from django.core.management import call_command
        from django.test import override_settings
        from django.utils.functional import empty as empty_lazy

        self.design(self.pattern(), title='ManifestProd.png')
        with TemporaryDirectory(prefix='bug016-static-') as tmp_static:
            manifest_storages = {
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage'},
            }
            try:
                with override_settings(DEBUG=False, STATIC_ROOT=tmp_static, STORAGES=manifest_storages):
                    django_static_storage.staticfiles_storage._wrapped = empty_lazy
                    call_command('collectstatic', interactive=False, clear=True, verbosity=0)

                    resp = self.client.get(reverse('car_details'), {'subwindow': 'patterns'})
                    self.assertEqual(resp.status_code, 200)
                    html = resp.content.decode('utf-8')
                    self.assertRegex(html, r'design_status\.[0-9a-f]+\.js\?v=20261201-bug016')
                    self.assertRegex(html, r'pattern_chat\.[0-9a-f]+\.js')
                    self.assertRegex(html, r'design_comparison\.[0-9a-f]+\.js')
                    self.assertIn('3D Files', html)
                    self.assertNotIn('3D Status', html)

                    tab_resp = self.client.get(reverse('car_details'), {'subwindow': '3d-status'})
                    self.assertEqual(tab_resp.status_code, 200)
                    tab_html = tab_resp.content.decode('utf-8')
                    self.assertIn('3D Files', tab_html)
                    self.assertNotIn('3D Status', tab_html)

                    hashed_js = list(Path(tmp_static).glob('management/js/design_status.*.js'))
                    self.assertTrue(hashed_js)
                    js_body = hashed_js[0].read_text(encoding='utf-8')
                    self.assertIn('3D Files is unavailable for your current access.', js_body)
                    self.assertIn('status_count', js_body)
                    self.assertNotIn('3D Status', js_body)
            finally:
                django_static_storage.staticfiles_storage._wrapped = empty_lazy
