"""UMEP candidate selection; independent of household validation decisions."""
from dataclasses import dataclass
from datetime import date, datetime

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.db.models.fields.json import KeyTextTransform

from individual.data_source import DEFAULT_DATA_SOURCE, data_source_q
from individual.models import GroupIndividual, Individual

from household_validation.geography import ValidationGeographyMixin
from household_validation.benefit_plan_access import resolve_benefit_plan
from household_validation.programmes import INDIVIDUAL, json_ext_requirement_q, resolve_programme_rule


@dataclass(frozen=True)
class IndividualSelectionResult:
    individuals: QuerySet
    eligible_individuals: int
    selected_individuals: int


class EligibleIndividualSelectionService(ValidationGeographyMixin):
    def __init__(self, user):
        self.user = user

    def candidates(self, benefit_plan_code, exclude_verified_after=None, **geography):
        if not self.user or getattr(self.user, "is_anonymous", False) or not getattr(self.user, "id", None):
            raise PermissionDenied("An authenticated user is required for individual validation.")
        if exclude_verified_after is not None and (
            not isinstance(exclude_verified_after, date) or isinstance(exclude_verified_after, datetime)
        ):
            raise ValidationError("exclude_verified_after must be a date.")
        rule = resolve_programme_rule(benefit_plan_code)
        if rule.get("subject") != INDIVIDUAL:
            raise ValidationError("Individual selection requires an INDIVIDUAL programme.")
        resolve_benefit_plan(benefit_plan_code, self.user)
        queryset = Individual.get_queryset(Individual.objects.filter(is_deleted=False), self.user)
        # Use the same source-key and legacy untagged-record semantics as enrolment.
        queryset = queryset.filter(data_source_q(rule.get("data_source", DEFAULT_DATA_SOURCE)))
        # e.g. only applicants the UMEP desk appraisal shortlisted
        queryset = queryset.filter(json_ext_requirement_q(rule))
        if exclude_verified_after is not None:
            # As for households: leave out people verified after the date and keep
            # everyone verified on or before it or never verified. Uploads store ISO
            # dates, so text order is date order; a SQL NULL comparison alone would
            # drop people with no date.
            queryset = queryset.annotate(
                _last_verified_date=KeyTextTransform("last_verified_date", "json_ext"),
            ).filter(
                Q(_last_verified_date__isnull=True) | Q(_last_verified_date="")
                | Q(_last_verified_date__lte=exclude_verified_after.isoformat())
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
        eligible_ids = list(self.candidates(benefit_plan_code, **geography).values_list("pk", flat=True))
        selected_ids = eligible_ids if target_count is None else eligible_ids[:target_count]
        # Counts and identity choice come from one evaluation. Later registry
        # edits cannot replace selected people by re-evaluating eligibility.
        individuals = Individual.objects.filter(pk__in=selected_ids).order_by("pk")
        return IndividualSelectionResult(individuals, len(eligible_ids), len(selected_ids))
