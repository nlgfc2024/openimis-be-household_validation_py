"""Shared batch identity and subject checks for household workbook uploads."""
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.signing import BadSignature, Signer

from household_validation.benefit_plan_access import access_control_enabled, require_batch_access
from household_validation.models import HouseholdValidationBatch
from household_validation.programmes import INDIVIDUAL


def issued_batch_identifier(batch_id):
    return Signer(salt="household-validation-issued-batch").sign(str(batch_id))


def resolve_household_batch(batch_ids, user=None):
    """Return the single file batch ID and existing household batch, if any.

    Unissued legacy files can contain non-UUID identifiers. Keep their fallback
    behavior, but never allow an existing individual batch on the household path.
    """
    enforced = access_control_enabled()
    ids = {str(value).strip() if value is not None else "" for value in batch_ids}
    if enforced and "" in ids:
        raise PermissionDenied("Every workbook row requires an issued validation batch ID.")
    ids.discard("")
    if len(ids) != 1:
        if enforced:
            raise PermissionDenied("A single issued validation batch is required.")
        return None, None
    identifier = ids.pop()
    try:
        if enforced or ":" in identifier:
            identifier = Signer(salt="household-validation-issued-batch").unsign(identifier)
        batch_id = UUID(identifier)
    except (BadSignature, ValueError):
        if enforced:
            raise PermissionDenied("A valid issued validation batch is required.")
        return None, None
    batch = HouseholdValidationBatch.objects.filter(pk=batch_id).first()
    require_batch_access(batch, user)
    if enforced and (batch.is_deleted or not batch.generated_at or not batch.benefit_plan_id):
        raise PermissionDenied("A generated validation batch with known ownership is required.")
    if batch and (batch.json_ext or {}).get("subject") == INDIVIDUAL:
        raise ValidationError("Household uploads cannot use an individual validation batch.")
    return batch_id, batch
