"""The inline SKU editor uses existing catalog identities and never parses codes."""
import hashlib
import json

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _

from management.models import ActivityLog, MasterSetting, SKU
from .activity_permissions import require
from .sku_attributes import ATTRIBUTES, DUPLICATE, automatic_description, duplicate, encoded_code, regional_conflict


def choices(slot, current=None):
    model = SKU._meta.get_field(slot).remote_field.model
    available = Q(active=True)
    if current is not None:
        available |= Q(pk=current)
    rows = model.objects.filter(available)
    if slot == "primary_colour":
        rows = rows.exclude(code="00")
    return rows


def catalogs():
    options = {}
    for slot in ATTRIBUTES:
        if slot == "primary_colour":
            continue  # Browser shares the secondary list, excluding None.
        order = {"seats": "count", "model_start": "year"}.get(slot, "name")
        extra = ("kind",) if slot == "model_start" else ()
        options[slot] = list(choices(slot).order_by(order).values("id", "code", "name", *extra))
    options["region"] = list(MasterSetting.objects.filter(category="Region").order_by("name").values("id", "name"))
    return {"slots": ATTRIBUTES, "options": options}


def revision(sku):
    state = [sku.pk, sku.code, sku.description, sku.region_id]
    state.extend(getattr(sku, slot + "_id") for slot in ATTRIBUTES)
    return hashlib.sha256(json.dumps(state).encode()).hexdigest()


def prepare_rows(rows):
    for sku in rows:
        if sku.format_version == 1:
            sku.selections = [getattr(sku, slot) for slot in ATTRIBUTES]
            sku.editor_revision = revision(sku)
            sku.manual_description = sku.description != automatic_description(sku.selections)


class StructuredSKUForm(forms.Form):
    code = forms.CharField(max_length=100, strip=False)
    description = forms.CharField(max_length=255, required=False, strip=False)
    description_mode = forms.ChoiceField(choices=[("auto", "auto"), ("manual", "manual")])
    region = forms.ModelChoiceField(queryset=MasterSetting.objects.filter(category="Region"))
    revision = forms.CharField(required=False)

    def __init__(self, data, instance):
        super().__init__(data)
        self.instance = instance
        for slot in ATTRIBUTES:
            self.fields[slot] = forms.ModelChoiceField(
                queryset=choices(slot, getattr(instance, slot + "_id")),
            )

    def clean(self):
        data = super().clean()
        sku = self.instance
        if sku.pk:
            if sku.format_version != 1:
                raise ValidationError(_("Legacy SKUs cannot be converted in this editor."))
            if data.get("revision") != revision(sku):
                raise ValidationError(_("This SKU changed. Refresh the page and reopen it."))
        if self.errors:
            return data
        values = [data[slot] for slot in ATTRIBUTES]
        code = encoded_code(values)
        if data["code"] != code:
            raise ValidationError(_("SKU code does not match the selected attributes."))
        if duplicate(code, data["region"], sku.pk):
            raise ValidationError(DUPLICATE)
        sku.format_version = 1
        sku.code = code
        sku.region = data["region"]
        sku.description = (automatic_description(values) if data["description_mode"] == "auto"
                           else data["description"])
        for slot in ATTRIBUTES:
            setattr(sku, slot, data[slot])
        sku.full_clean()
        return data


def is_editor_post(data):
    return any(key in data for key in ("structured_sku", "format_version", *ATTRIBUTES))


def save_legacy_form(form, user, action):
    try:
        with transaction.atomic():
            sku = form.save()
            ActivityLog.objects.create(user=user, action=action, object_type="SKU", object_name=sku.code)
    except IntegrityError as error:
        if not regional_conflict(error):
            raise
        form.add_error("code", DUPLICATE)
        return False
    return True


def save_editor(request, sku_id=None):
    creating = sku_id is None
    require(request.user, "sku.create" if creating else "sku.edit")
    try:
        with transaction.atomic():
            sku = SKU() if creating else get_object_or_404(SKU.objects.select_for_update(), pk=sku_id)
            form = StructuredSKUForm(request.POST, sku)
            if not form.is_valid():
                errors = [str(error) if key == "__all__" else f"{key.replace('colour', 'color').replace('_', ' ').title()} — {error}"
                          for key, field_errors in form.errors.items() for error in field_errors]
                return JsonResponse({"error": " ".join(errors)}, status=400)
            sku.save(force_insert=creating, force_update=not creating)
            ActivityLog.objects.create(user=request.user, action="created" if creating else "updated",
                                       object_type="SKU", object_name=sku.code)
    except IntegrityError as exc:
        if regional_conflict(exc):
            return JsonResponse({"error": str(DUPLICATE)}, status=409)
        return JsonResponse({"error": _("Save conflicted with another change. Check the code and selections.")},
                            status=409)
    except OperationalError as error:
        if connection.vendor != "sqlite" or "locked" not in str(error).lower():
            raise
        return JsonResponse({"error": _("Catalog busy. Please try again.")}, status=409)
    messages.success(request, _("Saved SKU %(code)s.") % {"code": sku.code})
    return JsonResponse({"id": sku.pk, "code": sku.code})
