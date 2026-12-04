"""Structured SKU encoding and validation. No legacy parsing."""
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db.models import Value
from django.db.models.functions import Lower
from django.utils.translation import gettext as _, gettext_lazy


ATTRIBUTES = (
    "vehicle", "material", "embroidery", "seat_type", "primary_colour",
    "secondary_colour", "model_start", "series", "seats", "measurement",
)
DUPLICATE = gettext_lazy("This SKU code already exists in this region.")


def duplicate(code, region, pk=None):
    from management.models import SKU

    return SKU.objects.alias(key=Lower("code")).filter(
        region=region, key=Lower(Value(code)),
    ).exclude(pk=pk).exists()


def regional_conflict(error):
    names = ("sku_region_code_ci", "sku_unassigned_code_ci")
    diag = getattr(error.__cause__, "diag", None)
    return (getattr(diag, "constraint_name", None) in names
            or any(str(error) == f"UNIQUE constraint failed: index '{name}'" for name in names))


def choice_label(sku):
    region = sku.region.name if sku.region_id else _("No region")
    label = f"{sku.code} [{region}]"
    return f"{label} - {sku.description}" if sku.description else label


def encoded_code(values):
    vv, m, e, t, aa, bb, yy, s, n, q = (obj.code for obj in values)
    return f"{vv}-{m}{e}{t}-{aa}{bb}-{yy}{s}{n}{q}"


def automatic_description(values):
    return " · ".join(value.name for value in values)


def validate_sku(sku):
    ids = [getattr(sku, name + "_id") for name in ATTRIBUTES]
    if sku.format_version is None:
        if any(pk is not None for pk in ids):
            raise ValidationError(_("Legacy SKUs cannot contain partial or structured attributes."))
        return
    if sku.format_version != 1 or None in ids:
        raise ValidationError(_("A structured SKU requires all ten selections."))
    try:
        if not sku.region_id or sku.region.category != "Region":
            raise ValidationError(_("A structured SKU requires a valid region."))
        values = [getattr(sku, name) for name in ATTRIBUTES]
    except ObjectDoesNotExist as error:
        raise ValidationError(_("A selected SKU value no longer exists.")) from error

    # Retirement prevents new use without invalidating unchanged selections.
    retired = {name + "_id": obj.pk for name, obj in zip(ATTRIBUTES, values) if not obj.active}
    if retired and (sku._state.adding or not type(sku).objects.filter(pk=sku.pk, **retired).exists()):
        raise ValidationError(_("Select active SKU catalog entries."))

    if sku.primary_colour.code == "00":
        raise ValidationError(_("None is only available for Secondary Color. Choose a Primary Color."))
    if sku.vehicle.code == "UN" and sku.model_start.kind != "universal":
        raise ValidationError(_("Vehicle UN requires Universal Model Start."))
    if sku.code != encoded_code(values):
        raise ValidationError(_("SKU code does not match the selected attributes."))
