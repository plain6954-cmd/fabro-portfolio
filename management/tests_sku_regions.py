from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from threading import Barrier
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework.exceptions import ValidationError

from .models import Complaint, MasterSetting, SKU
from .serializers import SKUSerializer
from .services.sku_attributes import ATTRIBUTES


class RegionalWrites(TestCase):
    def test_web_admin_api_csv_and_id_lookup(self):
        self.client.force_login(get_user_model().objects.create_superuser("regional", password=None))
        a, b, c = [MasterSetting.objects.create(name=name, category="Region") for name in ("East", "West", "North")]
        url = reverse("add_sku")
        data = dict(add_sku="1", code="Case", region=a.id)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        first = SKU.objects.get(region=a)
        complaint = Complaint.objects.create(sku=first)
        self.assertContains(self.client.post(url, {**data, "code": "CASE"}), "already exists")
        admin = reverse("admin:management_sku_add")
        self.assertContains(self.client.post(admin, dict(code="case", region=a.id)), "already exists")
        self.assertEqual(self.client.post(admin, dict(code="Case", region=b.id)).status_code, 302)
        api = reverse("api_skus_list_create")
        self.assertEqual(self.client.post(api, dict(code="CASE", region=a.id)).status_code, 400)
        self.assertEqual(self.client.post(api, dict(code="Case")).status_code, 201)
        detail = reverse("api_sku_detail", args=[first.id])
        for target in (b.id, None):
            self.assertEqual(self.client.patch(detail, {"region": target}, content_type="application/json").status_code, 400)
        lookup = reverse("get_filtered_skus")
        self.assertEqual(self.client.get(lookup, {"q": "Case", "region": c.id}).json(), [])
        result = self.client.get(lookup, {"q": "Case", "region": a.id}).json()
        self.assertEqual(result, [{"id": first.id, "name": "Case [East]"}])
        upload = SimpleUploadedFile("test.csv", b"code,region\ncase,East\nCASE,West\ncase,\nCase,North\ncAse,North\n")
        self.assertContains(self.client.post(url, {"upload_csv": "1", "csv_file": upload}), "1 SKUs added. 4 duplicates")
        complaint.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual((complaint.sku_id, first.region_id, first.code), (first.id, a.id, "Case"))


class RegionalRace(TransactionTestCase):
    @skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL concurrent writers")
    def test_simultaneous_validated_inserts(self):
        a, b = [MasterSetting.objects.create(category="Region", name=n).id for n in ("East", "West")]
        for i, regions in enumerate(((a, a), (None, None), (a, b))):
            barrier = Barrier(2, timeout=20)

            def insert(code, region):
                try:
                    serializer = SKUSerializer(data={"code": code, "region": region})
                    serializer.is_valid(raise_exception=True)
                    barrier.wait()
                    try:
                        serializer.save()
                        return True
                    except ValidationError as exc:
                        self.assertIn("already exists", str(exc))
                        return False
                finally:
                    connection.close()

            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(insert, [f"Race{i}", f"rACE{i}"], regions))
            expected = 1 if regions[0] == regions[1] else 2
            self.assertEqual(sum(results), expected)
            self.assertEqual(SKU.objects.filter(code__iexact=f"Race{i}").count(), expected)


class RegionalMigration(TransactionTestCase):
    def test_populated_round_trip_conflicts_and_rollback_guards(self):
        base = ("management", "0063_sku_master_release")
        target = ("management", "0064_regional_sku_catalog")
        leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

        def move(migration):
            return MigrationExecutor(connection).migrate([migration]).apps

        def snapshot():
            return list(SKU.objects.order_by("id").values()), list(Complaint.objects.order_by("pk").values())

        try:
            apps = move(base)
            if not apps.get_model("management", "SKUVehicle").objects.exists():
                import_module("management.migrations." + base[1]).seed(apps, connection.schema_editor())
            region = MasterSetting.objects.create(category="Region", name="East")
            legacy = SKU.objects.create(code=" MiXeD ", description="  original\n")
            tokens = ("TL", "F", "P", "0", "29", "01", "00", "X", "B", "11")
            attrs = {s: SKU._meta.get_field(s).related_model.objects.get(code=t) for s, t in zip(ATTRIBUTES, tokens)}
            structured = SKU.objects.create(format_version=1, code="TL-FP0-2901-00XB11", region=region, **attrs)
            for record in (legacy, structured, None):
                Complaint.objects.create(sku=record)
            before = snapshot()
            for code, reg in ((legacy.code.lower(), None), (structured.code.lower(), region)):
                conflict = SKU.objects.create(code=code, region=reg)
                with self.assertRaisesMessage(RuntimeError, "regional SKU uniqueness"):
                    move(target)
                self.assertEqual(SKU.objects.get(pk=conflict.pk).code, code)
                conflict.delete()
            for state in (target, base, target):
                move(state)
                self.assertEqual(snapshot(), before)
                connection.check_constraints()
            other = SKU.objects.create(code=legacy.code, region=region)
            with self.assertRaisesMessage(RuntimeError, "global SKU uniqueness"):
                move(base)
            other.delete()
            self.assertEqual(snapshot(), before)
            universal = SKU._meta.get_field("model_start").related_model.objects.get(kind="universal")
            SKU.objects.filter(pk=structured.pk).update(model_start=universal)
            with self.assertRaisesMessage(RuntimeError, "still referenced"):
                move(base)
            structured.refresh_from_db()
            self.assertEqual(structured.model_start_id, universal.id)
        finally:
            MigrationExecutor(connection).migrate(leaves)
