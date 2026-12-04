"""Complaint links must survive every catalog deletion path."""
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from queue import Queue
import sqlite3
from time import monotonic, sleep
from unittest.mock import patch

from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models import PROTECT, SET_NULL
from django.db.models.deletion import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from .models import ActivityLog, Complaint, SKU
from .services.sku_deletion import (
    SKUDeletionBusy, SKUReferenced, delete_skus, sku_deletion_transaction,
)


MESSAGE = "Cannot delete this SKU because a complaint references it."


class SKUDeletionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("sku-admin", password=None)
        cls.viewer = get_user_model().objects.create_user("sku-viewer")
        cls.linked = SKU.objects.create(code="BACKEND-SKU")
        cls.free = SKU.objects.create(code="BACKEND-NEW-SKU")
        cls.complaint = Complaint.objects.create(sku=cls.linked)

    def setUp(self):
        self.client.force_login(self.admin)

    def assert_protected(self):
        self.complaint.refresh_from_db()
        self.assertEqual(self.complaint.sku_id, self.linked.pk)
        self.assertTrue(SKU.objects.filter(pk=self.linked.pk).exists())
        self.assertFalse(ActivityLog.objects.filter(action="deleted", object_type="SKU").exists())
        self.assertFalse(LogEntry.objects.filter(action_flag=DELETION).exists())

    def test_direct_web_post_and_audit(self):
        url = reverse("delete_sku", args=[self.linked.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertContains(self.client.post(url, follow=True), MESSAGE)
        self.assert_protected()
        self.assertRedirects(self.client.post(reverse("delete_sku", args=[self.free.pk])), reverse("add_sku"))
        self.assertFalse(SKU.objects.filter(pk=self.free.pk).exists())
        log = ActivityLog.objects.get(action="deleted", object_type="SKU")
        self.assertEqual((log.user_id, log.object_name), (self.admin.pk, self.free.code))

    def test_api_conflict_and_success(self):
        response = self.client.delete(reverse("api_sku_detail", args=[self.linked.pk]))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"detail": MESSAGE})
        self.assert_protected()
        self.assertEqual(self.client.delete(reverse("api_sku_detail", args=[self.free.pk])).status_code, 204)
        self.assertFalse(SKU.objects.filter(pk=self.free.pk).exists())

    def bulk(self, *skus):
        return self.client.post(reverse("admin:management_sku_changelist"), {
            "action": "delete_selected", "_selected_action": [sku.pk for sku in skus], "post": "yes",
        })

    def test_admin_single(self):
        url = reverse("admin:management_sku_delete", args=[self.linked.pk])
        self.assertContains(self.client.get(url), MESSAGE)
        self.assertContains(self.client.post(url, {"post": "yes"}), MESSAGE)
        self.assert_protected()
        url = reverse("admin:management_sku_delete", args=[self.free.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 302)
        self.assertFalse(SKU.objects.filter(pk=self.free.pk).exists())
        self.assertEqual(LogEntry.objects.filter(action_flag=DELETION).count(), 1)

    def test_admin_bulk_is_all_or_nothing(self):
        self.assertContains(self.bulk(self.free, self.linked), MESSAGE)
        self.assert_protected()
        self.assertTrue(SKU.objects.filter(pk=self.free.pk).exists())
        self.assertEqual(self.bulk(self.free).status_code, 302)
        self.assertFalse(SKU.objects.filter(pk=self.free.pk).exists())
        self.assertEqual(LogEntry.objects.filter(action_flag=DELETION).count(), 1)

    def test_stale_admin_preview_rolls_back_deletion_log(self):
        with patch("management.admin.SKUAdmin.get_deleted_objects", return_value=([], {}, set(), [])):
            self.assertEqual(self.bulk(self.free, self.linked).status_code, 302)
            self.assertEqual(self.client.post(reverse("admin:management_sku_delete", args=[self.linked.pk]),
                                              {"post": "yes"}).status_code, 302)
        self.assert_protected()
        self.assertTrue(SKU.objects.filter(pk=self.free.pk).exists())

    def test_denied_and_anonymous_requests(self):
        for user in (self.viewer, None, self.admin):
            self.client.logout()
            if user == self.admin:
                profile = user.workflow_profile
                profile.activity_permissions = {"sku.delete": "deny"}
                profile.save(update_fields=["activity_permissions"])
            if user:
                self.client.force_login(user)
            self.assertIn(self.client.post(reverse("delete_sku", args=[self.free.pk])).status_code, (302, 403))
            self.assertIn(self.client.delete(reverse("api_sku_detail", args=[self.free.pk])).status_code, (401, 403))
            url = reverse("admin:management_sku_delete", args=[self.free.pk])
            self.assertIn(self.client.post(url, {"post": "yes"}).status_code, (302, 403))
            self.assertIn(self.bulk(self.free).status_code, (302, 403))
            self.assertTrue(SKU.objects.filter(pk=self.free.pk).exists())
            self.assert_protected()

    def test_orm_single_and_mixed_queryset(self):
        with self.assertRaises(ProtectedError):
            self.linked.delete()
        with self.assertRaises(ProtectedError):
            SKU.objects.all().delete()
        self.assert_protected()
        self.assertEqual(SKU.objects.filter(pk=self.free.pk).delete()[0], 1)

    def test_edit_and_explicit_reassignment(self):
        response = self.client.post(reverse("edit_sku", args=[self.linked.pk]), {
            "code": self.linked.code, "description": "Backend test SKU",
        })
        self.assertEqual(response.status_code, 302)
        self.assert_protected()
        self.linked.refresh_from_db()
        self.assertEqual(self.linked.description, "Backend test SKU")
        self.complaint.sku = self.free
        self.complaint.save(update_fields=["sku"])
        delete_skus(SKU.objects.filter(pk=self.linked.pk))
        with self.assertRaises(SKUReferenced):
            delete_skus(SKU.objects.filter(pk=self.free.pk))
        self.complaint.refresh_from_db()
        self.assertEqual(self.complaint.sku_id, self.free.pk)

    def test_unrelated_errors_are_not_reference_conflicts(self):
        with self.assertRaises(IntegrityError), sku_deletion_transaction():
            SKU.objects.create(code=self.free.code)
        with self.assertRaises(OperationalError), sku_deletion_transaction():
            raise OperationalError("Unexpected failure")
        if connection.vendor == "sqlite":
            busy = sqlite3.OperationalError()
            busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
            with self.assertRaises(SKUDeletionBusy), sku_deletion_transaction():
                raise OperationalError from busy
        self.assert_protected()

    def test_audit_failure_rolls_back_the_delete(self):
        with patch.object(ActivityLog.objects, "create", side_effect=IntegrityError("audit failed")):
            with self.assertRaisesMessage(IntegrityError, "audit failed"):
                delete_skus(SKU.objects.filter(pk=self.free.pk), audit_user=self.admin)
        self.assertTrue(SKU.objects.filter(pk=self.free.pk).exists())
        self.assert_protected()


class SKUDatabaseTests(TransactionTestCase):
    def setUp(self):
        self.sku = SKU.objects.create(code="BACKEND-SKU")
        self.complaint = Complaint.objects.create(sku=self.sku)

    def check_fk(self):
        with connection.cursor() as cursor:
            if connection.vendor == "sqlite":
                cursor.execute("PRAGMA foreign_keys")
                self.assertEqual(cursor.fetchone(), (1,))
                cursor.execute("PRAGMA foreign_key_list(management_complaint)")
                self.assertIn(("management_sku", "sku_id", "id", "NO ACTION", "NO ACTION"),
                              [row[2:7] for row in cursor.fetchall()])
                cursor.execute("PRAGMA foreign_key_check(management_complaint)")
                self.assertFalse(cursor.fetchall())
            else:
                cursor.execute("""
                    SELECT convalidated, confdeltype, condeferrable, condeferred
                    FROM pg_constraint
                    WHERE contype = 'f' AND conrelid = 'management_complaint'::regclass
                      AND confrelid = 'management_sku'::regclass
                """)
                self.assertEqual(cursor.fetchall(), [(True, "a", True, True)])

    def raw_delete(self):
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM management_sku WHERE id = %s", [self.sku.pk])

    def test_database_rejects_direct_sql_at_commit(self):
        self.check_fk()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.raw_delete()
        self.complaint.refresh_from_db()
        self.assertEqual(self.complaint.sku_id, self.sku.pk)
        self.assertTrue(SKU.objects.filter(pk=self.sku.pk).exists())

    def test_commit_errors_identify_only_the_specific_constraint(self):
        expected = SKUReferenced if connection.vendor == "postgresql" else IntegrityError
        with self.assertRaises(expected), sku_deletion_transaction():
            self.raw_delete()
        with self.assertRaises(IntegrityError), sku_deletion_transaction():
            Complaint.objects.filter(pk=self.complaint.pk).update(brand_id=-1)
        self.complaint.refresh_from_db()
        self.assertEqual(self.complaint.sku_id, self.sku.pk)
        self.assertIsNone(self.complaint.brand_id)

    def test_migration_round_trip_preserves_records_and_fk(self):
        Complaint.objects.create(sku=None)

        def snapshot():
            # Query every SKU column in the historical 0061 contract, even
            # when later schema extensions are absent during rollback.
            state = MigrationExecutor(connection).loader.project_state([("management", "0061_protect_complaint_sku")])
            sku = state.apps.get_model("management", "SKU")
            return (list(sku.objects.order_by("pk").values()), list(Complaint.objects.order_by("pk").values()))

        before = snapshot()
        old = ("management", "0060_bug014_admin_approval_reset")
        new = ("management", "0061_protect_complaint_sku")
        leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
        try:
            for target, policy in ((old, SET_NULL), (new, PROTECT)):
                sql = StringIO()
                call_command("sqlmigrate", *new, backwards=(target == old), stdout=sql)
                statements = [s for s in sql.getvalue().splitlines() if s and not s.startswith("--")]
                self.assertEqual(statements, ["BEGIN;", "COMMIT;"])
                state = MigrationExecutor(connection).migrate([target])
                field = state.apps.get_model("management", "Complaint")._meta.get_field("sku")
                self.assertIs(field.remote_field.on_delete, policy)
                self.assertEqual(before, snapshot())
                self.check_fk()
        finally:
            MigrationExecutor(connection).migrate(leaves)


class SKUConcurrencyTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks")
        self.sku = SKU.objects.create(code="BACKEND-SKU")
        self.original = SKU.objects.create(code="BACKEND-NEW-SKU")

    def race(self, *, link_first, reassign):
        previous = Complaint.objects.create(sku=self.original) if reassign else None

        def link():
            if previous:
                Complaint.objects.filter(pk=previous.pk).update(sku_id=self.sku.pk)
            else:
                Complaint.objects.create(sku_id=self.sku.pk)

        def delete():
            delete_skus(SKU.objects.filter(pk=self.sku.pk))

        pids = Queue()

        def contender():
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '15s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    pids.put(cursor.fetchone()[0])
                    (delete if link_first else link)()
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                (link if link_first else delete)()
                if link_first:
                    # Acquire the FK key-share lock before releasing the first transaction.
                    cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
                future = pool.submit(contender)
                pid = pids.get(timeout=10)
                deadline = monotonic() + 10
                while True:
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                    if cursor.fetchone()[0]:
                        break
                    self.assertFalse(future.done(), "Second connection did not wait for the first")
                    self.assertLess(monotonic(), deadline)
                    sleep(0.01)
            with self.assertRaises(SKUReferenced if link_first else IntegrityError):
                future.result(timeout=15)
        self.assertEqual(SKU.objects.filter(pk=self.sku.pk).exists(), link_first)
        expected = [self.sku.pk] if link_first else ([self.original.pk] if reassign else [])
        self.assertEqual(list(Complaint.objects.values_list("sku_id", flat=True)), expected)

    def test_creation_commits_first(self):
        self.race(link_first=True, reassign=False)

    def test_delete_before_creation(self):
        self.race(link_first=False, reassign=False)

    def test_reassignment_commits_first(self):
        self.race(link_first=True, reassign=True)

    def test_delete_before_reassignment(self):
        self.race(link_first=False, reassign=True)
