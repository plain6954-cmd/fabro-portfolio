from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase
from django.urls import reverse

from .forms import SKUForm
from .models import (
    ActivityLog, Complaint, MasterSetting, SKU, SKUColour, SKUEmbroidery, SKUMaterial,
    SKUMeasurement, SKUModelStart, SKUSeatCount, SKUSeatType, SKUSeries, SKUVehicle,
)
from .serializers import SKUSerializer
from .services.sku_attributes import ATTRIBUTES
from .services.sku_editor import revision


class SKUAttributeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.region = MasterSetting.objects.create(category="Region", name="Backend Region")
        cls.user = get_user_model().objects.create_superuser("sku-owner", password=None)

    def structured(self):
        return SKU(
            format_version=1, code="TL-FP0-2901-00XB11", region=self.region,
            vehicle=SKUVehicle.objects.get(code="TL"), material=SKUMaterial.objects.get(code="F"),
            embroidery=SKUEmbroidery.objects.get(code="P"), seat_type=SKUSeatType.objects.get(code="0"),
            primary_colour=SKUColour.objects.get(code="29"), secondary_colour=SKUColour.objects.get(code="01"),
            model_start=SKUModelStart.objects.get(year=2000), series=SKUSeries.objects.get(code="X"),
            seats=SKUSeatCount.objects.get(count=11), measurement=SKUMeasurement.objects.get(code="11"),
        )

    def test_release_and_holds(self):
        expected = {SKUVehicle: 124, SKUMaterial: 5, SKUEmbroidery: 2, SKUSeatType: 3, SKUColour: 43,
                    SKUModelStart: 36, SKUSeries: 7, SKUSeatCount: 20, SKUMeasurement: 6}
        for model, count in expected.items():
            self.assertEqual(model.objects.count(), count + int(model in (SKUColour, SKUModelStart)))
            self.assertEqual(model.objects.filter(active=True, source_page__in=(1, 2)).count(), count)
        held = "HW N4 KR HL LR KS HR HG L3 LU K5 NA XX T3 MY".split() + ["MY "]
        self.assertFalse(SKUVehicle.objects.filter(code__in=held).exists())
        self.assertEqual(SKUVehicle.objects.get(code="TL").source_page, 2)
        self.assertEqual(SKUColour.objects.get(code="01").historical_code, "G")
        self.assertEqual(set(SKUColour.objects.values_list("code", flat=True)),
                         {f"{i:02}" for i in range(45) if i != 41})
        self.assertEqual(list(SKUModelStart.objects.filter(kind="year").order_by("year").values_list("year", "code")),
                         [(year, str(year)[-2:]) for year in range(1990, 2026)])
        self.assertEqual("".join(SKUSeatCount.objects.order_by("count").values_list("code", flat=True)),
                         "123456789ABCDEFGHIJK")
        self.assertEqual(dict(SKUMeasurement.objects.values_list("name", "code")),
                         {"NONE": "0", "N1": "1", "N2": "2", "N3": "3", "N5": "5", "N11": "11"})

    def editor_data(self):
        self.client.force_login(self.user)
        sku = self.structured()
        return dict(structured_sku="1", code=sku.code, region=self.region.pk, description_mode="auto",
                    description="Ignored for automatic descriptions",
                    **{key: getattr(sku, key + "_id") for key in ATTRIBUTES})

    def test_inline_create_edit_and_stale_revision(self):
        data = self.editor_data()
        response = self.client.post(reverse("add_sku"), data)
        self.assertEqual(response.status_code, 200)
        sku = SKU.objects.get(pk=response.json()["id"])
        self.assertEqual(sku.format_version, 1)
        self.assertEqual(sku.description, " · ".join(getattr(sku, key).name for key in ATTRIBUTES))
        complaint = Complaint.objects.create(sku=sku)
        url = reverse("edit_sku", args=[sku.pk])
        data.update(revision=revision(sku), code="TL-FP0-2901-00XB0", description_mode="manual",
                    measurement=SKUMeasurement.objects.get(code="0").pk, description="  My\ntext  ")
        result = self.client.post(url, data)
        self.assertEqual(result.json()["id"], sku.pk)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        complaint.refresh_from_db()
        sku.refresh_from_db()
        self.assertEqual((complaint.sku_id, sku.description, sku.code), (sku.pk, data["description"], data["code"]))
        self.assertEqual(ActivityLog.objects.filter(object_type="SKU", action="updated").count(), 1)
        self.assertContains(self.client.get(reverse("add_sku")), 'data-mode="manual"')

    def test_inline_rejects_forgery_missing_values_and_conversion(self):
        data = self.editor_data()
        url = reverse("add_sku")
        other = MasterSetting.objects.create(category="Material", name="Wrong category")
        for changes in ({"vehicle": ""}, {"secondary_colour": 99999}, {"region": ""},
                        {"region": other.pk}, {"code": "XX-XXX-XXXX-XXXXX"},
                        {"description": "x" * 256}, {"vehicle": SKUVehicle.objects.get(code="UN").id}):
            self.assertEqual(self.client.post(url, {**data, **changes}).status_code, 400)
        self.assertFalse(SKU.objects.exists())
        legacy = SKU.objects.create(code=data["code"].lower(), description="Legacy", region=self.region)
        self.assertIn("in this region", self.client.post(url, data).json()["error"])
        self.assertEqual(self.client.post(reverse("edit_sku", args=[legacy.id]), data).status_code, 400)
        legacy.refresh_from_db()
        self.assertIsNone(legacy.format_version)
        self.assertEqual(legacy.description, "Legacy")

    def test_inline_permissions_are_independent_and_saves_atomic(self):
        data = self.editor_data()
        url = reverse("add_sku")
        with patch.object(ActivityLog.objects, "create", side_effect=IntegrityError):
            self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertFalse(SKU.objects.exists())
        profile = self.user.workflow_profile
        profile.activity_permissions = {"sku.create": "deny"}
        profile.save(update_fields=["activity_permissions"])
        self.assertEqual(self.client.post(url, data).status_code, 403)
        sku = self.structured()
        sku.save()
        edit = reverse("edit_sku", args=[sku.id])
        data["revision"] = revision(sku)
        self.assertEqual(self.client.post(edit, data).status_code, 200)
        profile.activity_permissions = {"sku.edit": "deny", "sku.create": "deny"}
        profile.save(update_fields=["activity_permissions"])
        self.assertNotContains(self.client.get(url), 'id="sku-catalogs"')
        self.assertEqual(self.client.post(edit, data).status_code, 403)

    def test_missing_and_explicit_none_are_distinct(self):
        sku = self.structured()
        self.assertEqual(sku.seat_type.name, "NONE")
        sku.measurement = SKUMeasurement.objects.get(name="NONE")
        sku.code = "TL-FP0-2901-00XB0"
        sku.full_clean()
        sku.save()
        for field in (*ATTRIBUTES, "region"):
            with self.subTest(field=field):
                original = getattr(sku, field)
                setattr(sku, field, None)
                with self.assertRaises(ValidationError):
                    sku.clean()
                with self.assertRaises(IntegrityError), transaction.atomic():
                    SKU.objects.filter(pk=sku.pk).update(**{field: None})
                setattr(sku, field, original)

    def test_year_identity_and_collision_in_same_region(self):
        universal = SKUModelStart.objects.get(kind="universal", code="00", name="Universal", active=True)
        self.assertNotEqual(universal.pk, SKUModelStart.objects.get(year=2000).pk)
        self.structured().save()
        sku = self.structured()
        sku.model_start = universal
        with self.assertRaises(ValidationError):
            sku.full_clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            sku.save()
        sku.region = MasterSetting.objects.create(category="Region", name="Other")
        sku.full_clean()
        sku.save()

    def test_new_values_have_slot_and_vehicle_guards(self):
        sku = self.structured()
        sku.secondary_colour = SKUColour.objects.get(code="00", name="None", active=True)
        sku.vehicle = SKUVehicle.objects.get(code="UN")
        sku.code = "UN-FP0-2900-00XB11"
        with self.assertRaises(ValidationError):
            sku.clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            sku.save()
        sku.model_start = SKUModelStart.objects.get(kind="universal")
        sku.full_clean()
        sku.save()
        sku.primary_colour = sku.secondary_colour
        sku.code = "UN-FP0-0000-00XB11"
        with self.assertRaisesMessage(ValidationError, "Primary Color"):
            sku.clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            sku.save()

    def test_references_and_tokens_are_protected(self):
        sku = self.structured()
        sku.full_clean()
        sku.save()
        for field in ATTRIBUTES:
            obj = getattr(sku, field)
            with self.subTest(field=field):
                with self.assertRaises(ProtectedError):
                    obj.delete()
                with self.assertRaises(IntegrityError), transaction.atomic():
                    type(obj).objects.filter(pk=obj.pk).update(code="?")
        with self.assertRaises(IntegrityError), transaction.atomic():
            SKUSeatCount.objects.filter(pk=sku.seats_id).update(count=21)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SKUModelStart.objects.filter(pk=sku.model_start_id).update(year=2100)
        complaint = Complaint.objects.create(sku=sku)
        with self.assertRaises(ProtectedError):
            sku.delete()
        complaint.refresh_from_db()
        self.assertEqual(complaint.sku_id, sku.pk)

    def test_retirement_permits_unchanged_selection_only(self):
        sku = self.structured()
        sku.save()
        SKUVehicle.objects.filter(pk=sku.vehicle_id).update(active=False)
        sku.refresh_from_db()
        sku.description = "Editable"
        sku.full_clean()
        sku.save(update_fields=["description"])
        another = self.structured()
        another.measurement = SKUMeasurement.objects.get(code="0")
        another.code = "TL-FP0-2901-00XB0"
        with self.assertRaises(ValidationError):
            another.clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            SKU.objects.bulk_create([another])

    def test_deferred_fk_cannot_be_bypassed_by_replacing_a_referenced_id(self):
        sku = self.structured()
        sku.save()
        original = sku.secondary_colour
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("DELETE FROM management_skucolour WHERE id = %s", [original.pk])
            original.code = "?"
            original.save(force_insert=True)
        original.refresh_from_db()
        self.assertEqual(original.code, "01")

    def test_bulk_paths_cannot_write_partial_or_mismatched_skus(self):
        nonregion = MasterSetting.objects.create(category="Channel", name="WhatsApp")
        for changes in ({"format_version": None}, {"format_version": 2}, {"vehicle": None},
                        {"code": "legacy"}, {"region": nonregion}):
            sku = self.structured()
            for name, value in changes.items():
                setattr(sku, name, value)
            with self.assertRaises(ValidationError):
                sku.clean()
            with self.assertRaises(IntegrityError), transaction.atomic():
                SKU.objects.bulk_create([sku])
        sku = self.structured()
        sku.save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            MasterSetting.objects.filter(pk=self.region.pk).update(category="Channel")
        with self.assertRaises(IntegrityError), transaction.atomic():
            SKU.objects.filter(pk=sku.pk).update(format_version=None, **dict.fromkeys(ATTRIBUTES))

    def test_existing_editors_and_api_contract(self):
        self.assertEqual(set(SKUForm().fields), {"code", "description", "region"})
        self.assertEqual(set(admin.site._registry[SKU].fields), set(SKUForm().fields))
        self.client.force_login(self.user)
        sku = self.structured()
        sku.save()
        url = reverse("api_sku_detail", args=[sku.pk])
        self.assertEqual(set(self.client.get(url).json()), {"id", "code", "description", "region", "region_name"})
        self.assertEqual(self.client.patch(url, {"description": "Updated"}, content_type="application/json").status_code, 200)
        self.assertFalse(SKUSerializer(sku, data={"code": "different"}, partial=True).is_valid())
        self.assertFalse(SKUForm(data={"code": "different"}, instance=sku).is_valid())
        sku.refresh_from_db()
        self.assertEqual((sku.description, sku.code), ("Updated", "TL-FP0-2901-00XB11"))

    def test_csv_and_api_create_only_legacy_records(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("add_sku"), {
            "upload_csv": "1", "csv_file": SimpleUploadedFile("sku.csv", b"code,description\nBACKEND-SKU,Legacy\n"),
        })
        self.assertEqual(response.status_code, 200)
        sku = SKU.objects.get(code="BACKEND-SKU")
        self.assertEqual(sku.description, "Legacy")
        response = self.client.post(reverse("api_skus_list_create"),
                                    {"code": "BACKEND-NEW-SKU"}, content_type="application/json")
        self.assertEqual(response.status_code, 201)
        for obj in SKU.objects.all():
            self.assertIsNone(obj.format_version)
            self.assertTrue(all(getattr(obj, name + "_id") is None for name in ATTRIBUTES))
        SKU.objects.create(code=sku.code, region=self.region)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SKU.objects.create(code=sku.code.lower(), region=None)
