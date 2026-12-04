"""Atomic catalog deletion shared by the web, API and Django admin."""
from contextlib import contextmanager
import sqlite3

from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models.deletion import ProtectedError
from django.utils.translation import gettext_lazy as _

from management.models import ActivityLog, Complaint, SKU


class SKUReferenced(Exception):
    message = _("Cannot delete this SKU because a complaint references it.")


class SKUDeletionBusy(Exception):
    message = _("SKU deletion is temporarily busy. Please try again.")


def _complaint_fk_violation(error):
    # A deferred PostgreSQL error can surface at commit. Match the actual
    # constraint, not every 23503 or a localized error string. SQLite does
    # not name the failed FK, so never guess from its generic exception.
    cause = error.__cause__
    diag = getattr(cause, "diag", None)
    if (connection.vendor != "postgresql" or getattr(diag, "sqlstate", None) != "23503"
            or diag.table_name != Complaint._meta.db_table):
        return False
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, diag.table_name)
    fk = constraints.get(diag.constraint_name, {})
    return (fk.get("columns") == ["sku_id"]
            and fk.get("foreign_key") == (SKU._meta.db_table, "id"))


@contextmanager
def sku_deletion_transaction():
    """Include admin logging in the rollback and classify errors outside atomic."""
    try:
        with transaction.atomic():
            yield
    except ProtectedError as error:
        if any(isinstance(obj, Complaint) for obj in error.protected_objects):
            raise SKUReferenced from error
        raise
    except IntegrityError as error:
        if _complaint_fk_violation(error):
            raise SKUReferenced from error
        raise
    except OperationalError as error:
        code = getattr(error.__cause__, "sqlite_errorcode", 0)
        if connection.vendor == "sqlite" and code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise SKUDeletionBusy from error
        raise


def delete_skus(queryset, *, audit_user=None):
    with sku_deletion_transaction():
        # Freeze the selection and acquire PostgreSQL FOR UPDATE locks in
        # a consistent order before Django collects protected references.
        targets = list(queryset.order_by("pk").select_for_update().values_list("pk", "code"))
        SKU.objects.filter(pk__in=[pk for pk, _ in targets]).delete()
        if audit_user is not None:
            for _, code in targets:
                ActivityLog.objects.create(
                    user=audit_user, action="deleted", object_type="SKU", object_name=code,
                )
