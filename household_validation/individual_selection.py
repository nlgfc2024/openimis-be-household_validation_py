"""UMEP candidate selection; independent of household validation decisions."""
from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.db.models.fields.json import KeyTextTransform

from individual.data_source import DEFAULT_DATA_SOURCE, data_source_q
from individual.models import GroupIndividual, Individual

from household_validation.geography import ValidationGeographyMixin
from household_validation.benefit_plan_access import resolve_benefit_plan
from household_validation.programmes import INDIVIDUAL, json_ext_requirement_q, resolve_programme_rule
from household_validation.selection import is_truthy
from household_validation.verification import INDIVIDUAL_DECISIONS


@dataclass(frozen=True)
class IndividualSelectionResult:
    individuals: QuerySet
    eligible_individuals: int
    selected_individuals: int


class EligibleIndividualSelectionService(ValidationGeographyMixin):
    def __init__(self, user):
        self.user = user

    def candidates(self, benefit_plan_code, exclude_validated=False, **geography):
        if not self.user or getattr(self.user, "is_anonymous", False) or not getattr(self.user, "id", None):
            raise PermissionDenied("An authenticated user is required for individual validation.")
        if type(exclude_validated) is not bool:
            raise ValidationError("exclude_validated must be a boolean.")
        rule = resolve_programme_rule(benefit_plan_code)
        if rule.get("subject") != INDIVIDUAL:
            raise ValidationError("Individual selection requires an INDIVIDUAL programme.")
        resolve_benefit_plan(benefit_plan_code, self.user)
        queryset = Individual.get_queryset(Individual.objects.filter(is_deleted=False), self.user)
        # Use the same source-key and legacy untagged-record semantics as enrolment.
        queryset = queryset.filter(data_source_q(rule.get("data_source", DEFAULT_DATA_SOURCE)))
        # e.g. only applicants the UMEP desk appraisal shortlisted
        queryset = queryset.filter(json_ext_requirement_q(rule))
        if exclude_validated:
            # JSON key exclusion alone drops missing keys through SQL NULL;
            # unassessed people must remain candidates.
            queryset = queryset.filter(
                Q(json_ext__validation_status__isnull=True)
                | ~Q(json_ext__validation_status__in=INDIVIDUAL_DECISIONS)
            )
        # Matches enrolment.membership.active_household_memberships without
        # adding an enrolment-module dependency to registry validation.
        active_membership = GroupIndividual.objects.filter(
            individual_id=OuterRef("pk"),
            is_deleted=False,
            group__is_deleted=False,
            individual__is_deleted=False,
        )
        queryset = queryset.annotate(_validation_active_household=Exists(active_membership)).filter(
            _validation_active_household=False,
        )
        return self._apply_location_filters(queryset, **geography).select_related("location").distinct().order_by("pk")

    def select(self, benefit_plan_code, target_count=None, **geography):
        if target_count is not None and (type(target_count) is not int or target_count < 0):
            raise ValidationError("target_count must be a non-negative integer.")
        candidates = self.candidates(benefit_plan_code, **geography)
        priority_flag = resolve_programme_rule(benefit_plan_code).get("priority_flag")
        if priority_flag:
            # People carrying the flag come first, so a target keeps them; each part stays in pk order.
            rows = list(candidates.annotate(
                _priority_value=KeyTextTransform(priority_flag, "json_ext"),
            ).values_list("pk", "_priority_value"))
            eligible_ids = ([pk for pk, value in rows if is_truthy(value)]
                            + [pk for pk, value in rows if not is_truthy(value)])
        else:
            eligible_ids = list(candidates.values_list("pk", flat=True))
        selected_ids = eligible_ids if target_count is None else eligible_ids[:target_count]
        # Counts and identity choice come from one evaluation. Later registry
        # edits cannot replace selected people by re-evaluating eligibility.
        individuals = Individual.objects.filter(pk__in=selected_ids).order_by("pk")
        return IndividualSelectionResult(individuals, len(eligible_ids), len(selected_ids))
