"""Benefit Plan ownership helpers for validation batches.

Imports are deliberately local: household validation is also installed in
deployments where the shared access-control feature is disabled.
"""

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError


def access_control_enabled():
    if not apps.is_installed("social_protection"):
        return False
    from social_protection.apps import SocialProtectionConfig

    return bool(SocialProtectionConfig.enable_benefit_plan_access_control)


def resolve_benefit_plan(benefit_plan_code, user):
    """Resolve one active programme and enforce its assignment when enabled.

    The disabled path deliberately performs no additional database work, so
    legacy configured programmes without a Benefit Plan row keep working.
    """
    code = str(benefit_plan_code or "").strip()
    if not access_control_enabled():
        return None
    if not code:
        raise PermissionDenied("A Benefit Plan programme is required.")

    from social_protection.models import BenefitPlan

    queryset = BenefitPlan.objects.filter(code__iexact=code, is_deleted=False)
    plans = list(queryset.order_by("pk")[:2])
    if len(plans) != 1:
        raise PermissionDenied("Programme ownership is missing or ambiguous.")

    plan = plans[0]
    from social_protection.benefit_plan_access import require_benefit_plan_access

    require_benefit_plan_access(user, plan.pk)
    return plan


def require_batch_access(batch, user):
    if not access_control_enabled():
        return batch
    if batch is None:
        raise PermissionDenied("Validation batch access is required.")
    if batch.benefit_plan_id is None:
        from social_protection.benefit_plan_access import get_accessible_benefit_plan_ids

        # All-plan users and superusers are intentionally unrestricted.  An
        # empty/assigned scope must never gain access through NULL ownership.
        if get_accessible_benefit_plan_ids(user) is not None:
            raise PermissionDenied("Validation batch ownership is unresolved.")
        return batch
    from social_protection.benefit_plan_access import require_benefit_plan_access

    require_benefit_plan_access(user, batch.benefit_plan_id)
    return batch


def filter_batches(queryset, user, field_name="benefit_plan_id"):
    if not access_control_enabled():
        return queryset
    from social_protection.benefit_plan_access import filter_queryset_by_benefit_plan

    return filter_queryset_by_benefit_plan(queryset, user, field_name=field_name)


def require_matching_project(project, batch):
    if not access_control_enabled() or project is None:
        return project
    if batch is None or project.benefit_plan_id != batch.benefit_plan_id:
        raise ValidationError("Project does not belong to the validation programme.")
    return project
