from datetime import date
from importlib import import_module

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import PROTECT
from django.test import TransactionTestCase

from .services.sku_attributes import ATTRIBUTES


BASE = ("management", "0061_protect_complaint_sku")
SCHEMA = ("management", "0062_sku_attribute_schema")
SEED = ("management", "0063_sku_master_release")
release = import_module("management.migrations.0063_sku_master_release")


class SKUCatalogMigrationTests(TransactionTestCase):
    def migrate(self, target):
        return MigrationExecutor(connection).migrate([target]).apps

    def snapshot(self, apps):
        sku = apps.get_model("management", "SKU")
        complaint = apps.get_model("management", "Complaint")
        self.assertIs(complaint._meta.get_field("sku").remote_field.on_delete, PROTECT)
        return {
            "skus": list(sku.objects.order_by("pk").values("id", "code", "description", "region_id")),
            "complaints": list(complaint.objects.order_by("pk").values()),
        }

    def test_populated_forward_reverse_and_reapply(self):
        leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
        try:
            apps = self.migrate(BASE)
            region = apps.get_model("management", "MasterSetting").objects.create(category="Region", name="Backend Region")
            sku = apps.get_model("management", "SKU")
            a = sku.objects.create(code=" 0a-OLD ", description="  Original\ntext  ", region=region)
            b = sku.objects.create(code="0002", description=None)
            complaint = apps.get_model("management", "Complaint")
            for i, linked in enumerate((a, b, None)):
                complaint.objects.create(complaint_id=f"PAT-2607{i:04}", date=date(2026, 7, 1), sku=linked)
            before = self.snapshot(apps)
            self.assertEqual(len(before["skus"]), 2)
            self.assertEqual(len(before["complaints"]), 3)
            for target in (SCHEMA, SEED, SCHEMA, BASE, SEED):
                apps = self.migrate(target)
                self.assertEqual(before, self.snapshot(apps))
                connection.check_constraints()
                if target == BASE:
                    continue
                sku = apps.get_model("management", "SKU")
                absent = dict.fromkeys((*ATTRIBUTES, "format_version"))
                self.assertEqual(sku.objects.filter(**absent).count(), 2)
                for name in release.RELEASE:
                    catalog = apps.get_model("management", name)
                    expected = list(release.records(name)) if target == SEED else []
                    actual = list(catalog.objects.order_by("id").values())
                    for entry in actual:
                        entry.pop("id")
                    self.assertEqual(actual, expected)
            # A failed reverse must preserve previously visited catalogs too.
            measurement = apps.get_model("management", "SKUMeasurement")
            measurement.objects.filter(code="11").update(active=False)
            with self.assertRaisesMessage(RuntimeError, "modified SKU catalog"):
                self.migrate(SCHEMA)
            self.assertEqual(apps.get_model("management", "SKUVehicle").objects.count(), 124)
            measurement.objects.filter(code="11").update(active=True)

            tokens = ("TL", "F", "P", "0", "29", "01", "00", "X", "B", "11")
            selected = {
                name: sku._meta.get_field(name).remote_field.model.objects.get(code=token)
                for name, token in zip(ATTRIBUTES, tokens)
            }
            structured = sku.objects.create(
                code="TL-FP0-2901-00XB11", format_version=1, region_id=region.pk, **selected,
            )
            with self.assertRaisesMessage(RuntimeError, "structured records present"):
                self.migrate(SCHEMA)
            structured.refresh_from_db()
            self.assertEqual(structured.measurement.code, "11")
            structured.delete()
        finally:
            MigrationExecutor(connection).migrate(leaves)
