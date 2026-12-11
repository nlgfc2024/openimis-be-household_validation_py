import json
import csv
import logging
from dataclasses import dataclass, replace
from datetime import date
from io import StringIO
from uuid import UUID, uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.core.files.uploadedfile import SimpleUploadedFile

from individual.models import Group, GroupIndividual
from individual.services import GroupIndividualService, IndividualService
from project_social_protection.models import Project

from household_validation.household_batches import resolve_household_batch
from household_validation.apps import kyc_workbook_enabled
from household_validation.geography import ValidationGeographyMixin
from household_validation.programmes import (
    HOUSEHOLD, resolve_programme_rule, resolve_programme_columns,
    requires_primary_worker_national_id,
)
from household_validation.excel import (
    LOCATION_COLUMN_TYPES,
    build_upload_error_workbook_bytes,
    is_primary_worker_rejection,
)
from household_validation.models import (
    HouseholdValidationBatch,
    HouseholdValidationBatchRow,
)
from household_validation.benefit_plan_access import (
    access_control_enabled,
    require_batch_access,
    require_matching_project,
    resolve_benefit_plan,
)
from household_validation.project_lookup import (
    ACTIVE_PROJECT_STATUSES,
    project_option_from_project,
)
from household_validation.selection import (
    EligibleHousehold,
    EligibleMember,
    is_truthy,
    select_households,
)

from household_validation.upload import (
    PRIMARY_WORKER_NATIONAL_ID_REQUIRED,
    InvalidWorkbookRow,
    WorkbookParseResult,
    build_validation_error_report_csv,
    build_validation_json_ext,
    member_structural_errors,
    parse_validation_workbook,
)
from household_validation.wealth import get_household_pmt_score, get_household_wealth_quintile
from household_validation.verification import (
    VERIFIED, NOT_VERIFIED, REJECTED, BUSINESS_REJECTION_CODE,
    resolve_participant_status, resolve_household_status,
)

logger = logging.getLogger(__name__)


def _local_date(value):
    """Local date of ``value``, tolerating naive datetimes.

    openIMIS runs with ``USE_TZ = False``, so ``timezone.now()`` is naive and
    ``timezone.localdate()``/``timezone.localtime()`` raise ValueError. Mirrors
    the guard used in ``core.services.userServices``.
    """
    return timezone.localtime(value).date() if timezone.is_aware(value) else value.date()


def _json_safe(value):
    """Return a JSON-native copy suitable for storage in a JSONField."""
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


class HouseholdValidationUploadService:
    def __init__(self, user=None):
        self.user = user
        self._group_cache = {}
        self._upload_attempt_id = None
        self._member_details_changed_group_ids = set()
        self._batch = None
        self.upload_error_report_bytes = None
        self._upload_error_messages_by_group = {}
        self._validation_row_ids = {}

    def upload(self, file_or_bytes, dry_run=False, source_file_name=None):
        self._group_cache = {}
        self._member_details_changed_group_ids = set()
        self._upload_attempt_id = None
        self.upload_error_report_bytes = None
        self._upload_error_messages_by_group = {}
        parsed = parse_validation_workbook(file_or_bytes, user=self.user)
        if dry_run:
            _, batch = resolve_household_batch(self._batch_ids(parsed), user=self.user)
        else:
            batch = self._get_or_create_batch(parsed, source_file_name=source_file_name)
        require_batch_access(batch, self.user)
        self._batch = batch
        self._validate_issued_selection(parsed, batch)
        parsed = self._validate_primary_worker_national_ids(parsed, batch)
        totals = {
            "rows_read": parsed.rows_read,
            "households_verified": 0,
            "participants_verified": 0,
            "participants_not_verified": 0,
            "participants_rejected": 0,
            "households_not_verified": 0,
            "households_rejected": 0,
            "participant_updates": 0,
            "households_with_multiple_primary_workers": 0,
            "errors": len(parsed.errors),
            "error_messages": list(parsed.errors),
            "error_codes": sorted({
                invalid_row.error_code
                for invalid_row in getattr(parsed, "invalid_rows", [])
            }),
            "kyc_warnings": [],
        }
        participant_update_group_keys = (
            self._accepted_validation_group_keys(parsed.rows)
            - set(getattr(parsed, "invalid_group_keys", ()))
        )
        primary_worker_rejections = self._primary_worker_rejections(
            parsed.rows,
            eligible_group_keys=participant_update_group_keys,
        )
        if primary_worker_rejections:
            totals["error_codes"] = sorted({
                *totals["error_codes"],
                "MULTIPLE_PRIMARY_WORKERS",
            })
        totals["households_with_multiple_primary_workers"] = len(
            primary_worker_rejections
        )
        totals["participants_rejected"] = len(
            {
                str(uploaded_row.values["member_uuid"]).strip()
                for uploaded_row in parsed.rows
                if self._uploaded_group_key(uploaded_row)
                in primary_worker_rejections
                and uploaded_row.primary_worker is True
            }
        )
        decision_rows = {}
        for row in parsed.rows:
            group_key = self._uploaded_group_key(row)
            if group_key in participant_update_group_keys:
                decision_rows.setdefault(group_key, []).append(row.primary_worker)
        decisions = {
            key: resolve_household_status(primary_workers)
            for key, primary_workers in decision_rows.items()
        }
        totals["households_rejected"] = sum(
            status == REJECTED for status in decisions.values()
        )
        business_rejection_group_keys = {
            group_key
            for group_key, status in decisions.items()
            if status == REJECTED and group_key not in primary_worker_rejections
        }
        if business_rejection_group_keys:
            totals["error_codes"] = sorted({
                *totals["error_codes"],
                BUSINESS_REJECTION_CODE,
            })
        verification_statuses = self._primary_worker_verification_statuses(
            parsed.rows,
            eligible_group_keys=participant_update_group_keys,
            rejected_group_keys=set(primary_worker_rejections),
        )
        uploaded_rows = [
            replace(
                uploaded_row,
                verified=verification_statuses.get(
                    self._uploaded_group_key(uploaded_row)
                ),
                household_status=decisions.get(self._uploaded_group_key(uploaded_row)),
                participant_status=(
                    resolve_participant_status(uploaded_row.primary_worker)
                    if self._uploaded_group_key(uploaded_row) in participant_update_group_keys
                    else None
                ),
            )
            for uploaded_row in parsed.rows
        ]
        uploaded_rows_by_group = {}
        for uploaded_row in uploaded_rows:
            uploaded_rows_by_group.setdefault(
                self._uploaded_group_key(uploaded_row),
                [],
            ).append(uploaded_row)

        totals["participants_rejected"] += len({
            str(row.values["member_uuid"]).strip() for row in uploaded_rows
            if row.participant_status == REJECTED
            and self._uploaded_group_key(row) not in primary_worker_rejections
        })
        if dry_run:
            totals["households_verified"] = sum(status == VERIFIED for status in decisions.values())
            totals["households_not_verified"] = sum(status == NOT_VERIFIED for status in decisions.values())
            for status, key in ((VERIFIED, "participants_verified"), (NOT_VERIFIED, "participants_not_verified")):
                totals[key] = len({
                    str(row.values["member_uuid"]).strip() for row in uploaded_rows
                    if row.participant_status == status
                    and self._uploaded_group_key(row) not in primary_worker_rejections
                })
            return totals

        self._upload_attempt_id = uuid4()
        self._validation_row_ids = {}
        totals["batch_id"] = batch.id
        totals["upload_attempt_id"] = self._upload_attempt_id
        uploaded_at = timezone.now()
        upload_date = _local_date(uploaded_at)
        verified_group_ids = set()
        verified_participant_ids = set()
        not_verified_group_ids = set()
        not_verified_participant_ids = set()
        primary_worker_changed_group_ids = set()
        national_id_changed_group_ids = set()
        successful_rows_by_group = {}

        with transaction.atomic():
            for invalid_row in getattr(parsed, "invalid_rows", []):
                _, group, group_individual, project = self._resolve_row(
                    invalid_row.uploaded_row
                )
                self._save_batch_row(
                    batch,
                    invalid_row.uploaded_row,
                    group=group,
                    group_individual=group_individual,
                    project=project,
                    status=HouseholdValidationBatchRow.Status.ERROR,
                    error_message="; ".join(invalid_row.errors),
                    error_code=invalid_row.error_code,
                )
            for group_key, verified in verification_statuses.items():
                if verified is True and self._replace_primary_worker(
                    uploaded_rows_by_group[group_key]
                ):
                    primary_worker_changed_group_ids.add(group_key)

            for uploaded_row in uploaded_rows:
                group_key = self._uploaded_group_key(uploaded_row)
                primary_worker_rejection = primary_worker_rejections.get(group_key)
                if primary_worker_rejection:
                    self._save_primary_worker_rejection(
                        uploaded_row,
                        batch=batch,
                    )
                    continue
                row_errors, national_id_updated = self._apply_row(
                    uploaded_row,
                    batch=batch,
                    upload_date=upload_date,
                    uploaded_at=uploaded_at,
                    allow_participant_update=group_key in participant_update_group_keys,
                )
                if row_errors:
                    totals["errors"] += len(row_errors)
                    totals["error_messages"].extend(row_errors)
                    continue
                successful_rows_by_group.setdefault(group_key, []).append(
                    uploaded_row
                )
                if uploaded_row.household_status == VERIFIED:
                    verified_group_ids.add(group_key)
                elif uploaded_row.household_status == NOT_VERIFIED:
                    not_verified_group_ids.add(group_key)
                if uploaded_row.participant_status == VERIFIED:
                    verified_participant_ids.add(str(uploaded_row.values["member_uuid"]).strip())
                elif uploaded_row.participant_status == NOT_VERIFIED:
                    not_verified_participant_ids.add(
                        str(uploaded_row.values["member_uuid"]).strip()
                    )
                if national_id_updated:
                    totals["participant_updates"] += 1
                    national_id_changed_group_ids.add(group_key)

            for group_key, group_rows in successful_rows_by_group.items():
                verified = verification_statuses.get(group_key)
                if verified is None:
                    continue
                representative_row = next(
                    (
                        row
                        for row in group_rows
                        if row.primary_worker is True
                    ),
                    group_rows[0],
                )
                self._apply_group_validation_if_changed(
                    group=self._group(group_key),
                    uploaded_row=representative_row,
                    project=self._project(representative_row.project_id),
                    upload_date=upload_date,
                    uploaded_at=uploaded_at,
                    force=(
                        group_key in primary_worker_changed_group_ids
                        or group_key in national_id_changed_group_ids
                        or group_key in self._member_details_changed_group_ids
                    ),
                )

            totals["households_verified"] = len(verified_group_ids)
            totals["participants_verified"] = len(verified_participant_ids)
            totals["households_not_verified"] = len(not_verified_group_ids)
            totals["participants_not_verified"] = len(
                not_verified_participant_ids
            )
            batch.uploaded_at = uploaded_at
            batch.status = self._batch_status(totals)
            batch.error_summary = "\n".join(totals["error_messages"]) or None
            batch.save(user=self.user)
        # Validation has committed independently. KYC must never roll it back:
        # this call only creates protected, approval-gated KYC submissions.
        totals["kyc_warnings"] = self._submit_workbook_kyc(
            batch, uploaded_rows, successful_rows_by_group,
        )
        try:
            missing_kyc_warning_groups = self._persist_kyc_warnings(
                batch,
                uploaded_rows,
            )
            if missing_kyc_warning_groups:
                logger.error(
                    "KYC warnings could not be linked to validation rows for households %s",
                    sorted(missing_kyc_warning_groups),
                )
                totals["kyc_warnings"].append(
                    "Some KYC messages could not be saved to the batch history report.",
                )
        except Exception:
            logger.exception("Could not save KYC messages to household validation history")
            totals["kyc_warnings"].append(
                "KYC messages could not be saved to the batch history report.",
            )
        has_upload_errors = bool(
            self._upload_error_messages_by_group
            or any(totals.get(field) for field in (
                "errors",
                "participants_rejected",
                "households_rejected",
                "households_with_multiple_primary_workers",
            ))
        )
        if has_upload_errors:
            try:
                validation_rows = list(
                    batch.rows.filter(
                        upload_attempt_id=self._upload_attempt_id,
                        is_deleted=False,
                    ).order_by("row_number")
                )
                invalid_row_errors = {
                    error
                    for invalid_row in getattr(parsed, "invalid_rows", [])
                    for error in invalid_row.errors
                }
                unmapped_errors = [
                    error
                    for error in getattr(parsed, "errors", [])
                    if error not in invalid_row_errors
                ]
                self.upload_error_report_bytes = build_upload_error_workbook_bytes(
                    validation_rows,
                    uploaded_rows,
                    self._upload_error_messages_by_group,
                    unmapped_errors,
                )
            except Exception:
                logger.exception("Could not generate the household validation error workbook")
                totals["errors"] += 1
                totals["error_messages"].append(
                    "The error workbook could not be generated; validation was still saved.",
                )
        return totals

    def _persist_kyc_warnings(self, batch, uploaded_rows):
        warnings_by_group = self._upload_error_messages_by_group
        if not warnings_by_group:
            return set()

        batch_id = str(getattr(batch, "pk", getattr(batch, "id", "")))
        row_ids_by_group = {}
        for uploaded_row in uploaded_rows:
            group_key = str(self._uploaded_group_key(uploaded_row) or "")
            if group_key not in warnings_by_group:
                continue
            row_id = self._validation_row_ids.get(
                (batch_id, group_key, uploaded_row.row_number),
            )
            if row_id:
                row_ids_by_group.setdefault(group_key, str(row_id))

        rows_by_id = {
            str(row.pk): row
            for row in HouseholdValidationBatchRow.objects.filter(
                batch=batch,
                is_deleted=False,
                pk__in=list(row_ids_by_group.values()),
            )
        }
        missing_groups = set(warnings_by_group) - set(row_ids_by_group)
        missing_groups.update(
            group_key
            for group_key, row_id in row_ids_by_group.items()
            if row_id not in rows_by_id
        )
        with transaction.atomic():
            for group_key, row_id in row_ids_by_group.items():
                row = rows_by_id.get(row_id)
                if row is None:
                    continue
                json_ext = row.json_ext or {}
                messages = list(json_ext.get("kyc_warnings") or [])
                for message in warnings_by_group[group_key]:
                    if message not in messages:
                        messages.append(message)
                if messages != json_ext.get("kyc_warnings"):
                    row.json_ext = {**json_ext, "kyc_warnings": messages}
                    row.save(user=self.user)
        return missing_groups

    def _submit_workbook_kyc(self, batch, uploaded_rows, successful_rows_by_group):
        """Submit complete primary-recipient KYC rows after validation commits."""
        kyc_columns = ("kyc_account_number", "kyc_account_name", "kyc_bank")
        typed_rows_by_group = {}
        for row in uploaded_rows:
            if not any(row.values.get(column) not in (None, "") for column in kyc_columns):
                continue
            group_key = self._uploaded_group_key(row)
            if group_key:
                typed_rows_by_group.setdefault(group_key, []).append(row)
        if not typed_rows_by_group:
            return []

        warnings = []
        warning_set = set()
        correction_groups = set()
        open_submission_groups = set()
        self._upload_error_messages_by_group = {}

        def add_warning(group_key, message):
            rows = typed_rows_by_group.get(group_key, [])
            source_row = rows[0] if rows else None
            form_number = source_row.values.get("form_number") if source_row else None
            household = form_number or group_key
            row_number = getattr(source_row, "row_number", None)
            location = f"Household {household}"
            if row_number is not None:
                location += f" (workbook row {row_number})"
            warning = f"{location}: {message}"
            warning_key = (str(group_key), message)
            if warning_key not in warning_set:
                warning_set.add(warning_key)
                warnings.append(warning)
            group_messages = self._upload_error_messages_by_group.setdefault(
                str(group_key),
                [],
            )
            if message not in group_messages:
                group_messages.append(message)

        def mark_for_correction(group_key, message):
            correction_groups.add(group_key)
            add_warning(group_key, message)

        programme = (batch.json_ext or {}).get("benefit_plan_code")
        if not kyc_workbook_enabled(programme):
            for group_key in typed_rows_by_group:
                add_warning(
                    group_key,
                    "KYC details were not submitted because workbook KYC capture is not enabled for this programme.",
                )
            return warnings

        try:
            from individual.apps import IndividualConfig

            if not self._kyc_permissions_granted(IndividualConfig):
                for group_key in typed_rows_by_group:
                    add_warning(
                        group_key,
                        "KYC details were not submitted because the uploader lacks the required KYC permissions.",
                    )
                return warnings

            from individual.data_source import (
                KYC_DETAILS_WORKFLOW_NAME,
                payment_details_required_columns,
                payment_details_template_columns,
            )
            from individual.services import IndividualImportService
            from workflow.services import WorkflowService

            open_submission_groups = self._open_kyc_submission_group_ids(
                set(typed_rows_by_group),
            )
            records = []
            duplicate_candidates = {}

            for group_key, typed_rows in typed_rows_by_group.items():
                rows = successful_rows_by_group.get(group_key, [])
                if not rows:
                    mark_for_correction(
                        group_key,
                        "KYC details were not submitted because the household validation row was not applied.",
                    )
                    continue
                primary_row = next((row for row in rows if row.primary_worker is True), None)
                if primary_row is None or primary_row.household_status != VERIFIED:
                    mark_for_correction(
                        group_key,
                        "KYC details were not submitted because the household does not have a verified primary recipient.",
                    )
                    continue

                non_primary_kyc = any(
                    row is not primary_row
                    and any(row.values.get(column) not in (None, "") for column in kyc_columns)
                    for row in typed_rows
                )
                if non_primary_kyc:
                    mark_for_correction(
                        group_key,
                        "KYC details were entered on a non-primary household member and were not submitted.",
                    )
                    continue

                values = primary_row.values
                supplied = {
                    column: self._normalize_national_id(values.get(column))
                    for column in kyc_columns
                }
                if not any(supplied.values()):
                    continue

                national_id = self._normalize_national_id(values.get("national_id"))
                duplicate_candidates[group_key] = {
                    "national_id": national_id,
                    "account_number": supplied["kyc_account_number"],
                }
                if any(not supplied[column] for column in kyc_columns) or not national_id:
                    mark_for_correction(
                        group_key,
                        "KYC details are incomplete; provide the National ID, account number, account name, and bank/provider.",
                    )
                    continue

                if national_id.casefold() == supplied["kyc_account_number"].casefold():
                    mark_for_correction(
                        group_key,
                        "National ID and account number must be different; KYC details were not submitted.",
                    )
                    continue

                member = self._group_individual(values["member_uuid"], group=self._group(group_key))
                individual = getattr(member, "individual", None)
                if individual is None or not str(individual.first_name or "").strip() or not str(individual.last_name or "").strip():
                    mark_for_correction(
                        group_key,
                        "KYC details were not submitted because the primary recipient's first or last name is missing.",
                    )
                    continue

                if group_key in open_submission_groups:
                    add_warning(
                        group_key,
                        "A KYC submission is already awaiting resolution; the new KYC details were not submitted.",
                    )
                    continue

                batch_id = getattr(batch, "pk", getattr(batch, "id", None))
                validation_row_id = self._validation_row_ids.get(
                    (str(batch_id), str(group_key), primary_row.row_number)
                )

                record = {
                    "form_number": values.get("form_number"),
                    "district": values.get("District"),
                    "ta": values.get("TA"),
                    "gvh": values.get("GVH"),
                    "village": values.get("Village"),
                    "catchment": values.get("Micro-Catchment"),
                    "first_name": individual.first_name.strip(),
                    "last_name": individual.last_name.strip(),
                    "nid": national_id,
                    "gender": values.get("member_gender"),
                    "account_number": supplied["kyc_account_number"],
                    "account_name": supplied["kyc_account_name"],
                    "bank": supplied["kyc_bank"],
                    "household_id": str(group_key),
                    "validation_batch_id": str(batch_id) if batch_id else None,
                    "validation_row_id": validation_row_id,
                }

                required_columns = payment_details_required_columns()
                missing = [
                    column for column in required_columns
                    if not str(record.get(column) or "").strip()
                ]
                if missing:
                    mark_for_correction(
                        group_key,
                        "KYC details do not contain all fields required by the configured KYC workflow.",
                    )
                    continue
                records.append(record)

            duplicate_groups = set()
            for field, label in (
                ("national_id", "National ID"),
                ("account_number", "Account number"),
            ):
                groups_by_value = {}
                for group_key, candidate in duplicate_candidates.items():
                    value = candidate[field]
                    if value:
                        groups_by_value.setdefault(value.casefold(), set()).add(group_key)
                for group_keys in groups_by_value.values():
                    if len(group_keys) < 2:
                        continue
                    for group_key in group_keys:
                        duplicate_groups.add(group_key)
                        mark_for_correction(
                            group_key,
                            f"{label} is duplicated across households in this workbook; "
                            "KYC details were not submitted.",
                        )
            records = [
                record for record in records
                if record["household_id"] not in duplicate_groups
            ]

            for group_key in correction_groups:
                self._set_kyc_correction_status(group_key)
            if not records:
                return warnings

            active_provider_names = self._active_kyc_provider_names()
            provider_names = {
                str(name).strip().casefold()
                for name in (active_provider_names or ())
                if str(name).strip()
            }
            if not provider_names:
                for record in records:
                    add_warning(
                        record["household_id"],
                        "KYC details were not submitted because no active payment providers are configured.",
                    )
                return warnings

            invalid_records = [
                record for record in records
                if str(record.get("bank") or "").strip().casefold() not in provider_names
            ]
            for record in invalid_records:
                group_key = record["household_id"]
                mark_for_correction(
                    group_key,
                    "The selected bank/provider is not active and the KYC details were not submitted.",
                )
                self._set_kyc_correction_status(group_key)
            records = [record for record in records if record not in invalid_records]
            if not records:
                return warnings

            workflow_result = WorkflowService.get_workflows(KYC_DETAILS_WORKFLOW_NAME, "individual")
            workflows = workflow_result.get("data", {}).get("workflows") if workflow_result.get("success") else None
            if not workflows or len(workflows) != 1:
                for record in records:
                    add_warning(
                        record["household_id"],
                        "KYC details were not submitted because the KYC approval workflow is unavailable.",
                    )
                return warnings

            template_columns = [
                column for column in payment_details_template_columns()
                if column in records[0]
            ]
            internal_columns = ["household_id", "validation_batch_id", "validation_row_id"]
            fieldnames = template_columns + [column for column in internal_columns if column not in template_columns]
            output = StringIO()
            writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(records)
            upload_file = SimpleUploadedFile(
                "household_validation_kyc.csv", output.getvalue().encode("utf-8"), "text/csv",
            )
            result = IndividualImportService(self.user).import_individuals(upload_file, workflows[0], None)
            if result and result.get("success"):
                for group_key in {
                    record["household_id"] for record in records
                }:
                    try:
                        self._clear_kyc_correction_status(group_key)
                    except Exception:
                        logger.exception(
                            "Could not clear stale KYC correction status for household %s",
                            group_key,
                        )
                        add_warning(
                            group_key,
                            "KYC was submitted, but the household status could not be refreshed.",
                        )
            else:
                for record in records:
                    add_warning(
                        record["household_id"],
                        "KYC details were not submitted successfully; correct and upload them again.",
                    )
        except Exception:
            logger.exception("Household validation KYC submission failed after validation commit")
            failed_groups = set(typed_rows_by_group) - open_submission_groups
            for group_key in failed_groups:
                add_warning(
                    group_key,
                    "KYC details could not be submitted because of a processing error; validation was still saved.",
                )
        return warnings

    @staticmethod
    def _active_kyc_provider_names():
        try:
            from payroll.models import PaymentProvider
        except (ImportError, LookupError):
            return None
        return set(PaymentProvider.objects.filter(
            is_deleted=False, is_active=True,
        ).values_list("name", flat=True))

    def _kyc_permissions_granted(self, individual_config):
        if self.user is None:
            return False
        create_permissions = getattr(individual_config, "gql_individual_create_perms", None) or []
        payment_permissions = getattr(individual_config, "gql_kyc_payment_details_perms", None) or []
        return bool(
            create_permissions
            and payment_permissions
            and self.user.has_perms(create_permissions)
            and self.user.has_perms(payment_permissions)
        )

    @staticmethod
    def _has_open_kyc_submission(group_key):
        return str(group_key) in HouseholdValidationUploadService._open_kyc_submission_group_ids(
            [group_key],
        )

    @staticmethod
    def _open_kyc_submission_group_ids(group_keys):
        group_ids = {str(group_key) for group_key in group_keys if group_key}
        if not group_ids:
            return set()

        try:
            from django.contrib.contenttypes.models import ContentType
            from individual.data_source import KYC_DETAILS_WORKFLOW_NAME
            from individual.models import (
                IndividualDataSource,
                IndividualDataSourceUpload,
                IndividualDataUploadRecords,
            )
            from tasks_management.models import Task
        except ImportError:
            return set()

        source_rows = IndividualDataSource.objects.filter(
            is_deleted=False,
            json_ext__household_id__in=group_ids,
        ).values_list(
            "json_ext__household_id",
            "upload_id",
            "upload__status",
        )
        processing_statuses = {
            IndividualDataSourceUpload.Status.PENDING,
            IndividualDataSourceUpload.Status.TRIGGERED,
            IndividualDataSourceUpload.Status.IN_PROGRESS,
        }
        open_group_ids = set()
        waiting_sources = []
        for group_id, upload_id, status in source_rows:
            group_id = str(group_id)
            if status in processing_statuses:
                open_group_ids.add(group_id)
            elif status == IndividualDataSourceUpload.Status.WAITING_FOR_VERIFICATION:
                waiting_sources.append((group_id, upload_id))

        pending_upload_ids = {upload_id for _, upload_id in waiting_sources}
        if not pending_upload_ids:
            return open_group_ids

        upload_records = list(
            IndividualDataUploadRecords.objects.filter(
                workflow=KYC_DETAILS_WORKFLOW_NAME,
                data_upload_id__in=pending_upload_ids,
            ).values_list("id", "data_upload_id")
        )
        upload_id_by_record = {
            str(record_id): upload_id
            for record_id, upload_id in upload_records
        }
        if not upload_id_by_record:
            return open_group_ids

        open_record_ids = Task.objects.filter(
            entity_type=ContentType.objects.get_for_model(IndividualDataUploadRecords),
            entity_id__in=upload_id_by_record,
            status__in=(Task.Status.ACCEPTED, Task.Status.RECEIVED),
        ).values_list("entity_id", flat=True)
        open_upload_ids = {
            upload_id_by_record[record_id]
            for record_id in open_record_ids
            if record_id in upload_id_by_record
        }
        open_group_ids.update(
            group_id
            for group_id, upload_id in waiting_sources
            if upload_id in open_upload_ids
        )
        return open_group_ids

    def _set_kyc_correction_status(self, group_key):
        group = self._group(group_key)
        if group is None:
            return
        group.json_ext = {**(group.json_ext or {}), "kyc_status": "NEEDS_CORRECTION"}
        group.save(user=self.user)

    def _clear_kyc_correction_status(self, group_key):
        group = self._group(group_key)
        if group is None:
            return
        json_ext = group.json_ext or {}
        if json_ext.get("kyc_status") != "NEEDS_CORRECTION":
            return
        group.json_ext = {
            key: value
            for key, value in json_ext.items()
            if key != "kyc_status"
        }
        group.save(user=self.user)


    def _accepted_validation_group_keys(self, uploaded_rows):
        group_is_valid = {}
        for uploaded_row in uploaded_rows:
            errors, _, _, _ = self._resolve_row(uploaded_row)
            group_key = self._uploaded_group_key(uploaded_row)
            group_is_valid[group_key] = (
                group_is_valid.get(group_key, True) and not errors
            )
        return {
            group_key
            for group_key, is_valid in group_is_valid.items()
            if is_valid
        }

    def _validate_primary_worker_national_ids(self, parsed, batch):
        """Apply the programme rule after resolving the uploaded batch.

        Use the generated batch's programme and accept an ID already stored on
        the selected member when the workbook cell is blank.
        """
        # Upload parsing always returns WorkbookParseResult.  Keeping this
        # guard also allows callers that supply a lightweight parser result
        # for reporting-only workflows to retain their established contract.
        if not isinstance(parsed, WorkbookParseResult):
            return parsed

        benefit_plan_code = (
            (getattr(batch, "json_ext", None) or {}).get("benefit_plan_code")
        )
        if not requires_primary_worker_national_id(benefit_plan_code):
            return parsed

        rows = []
        invalid_rows = list(parsed.invalid_rows)
        errors = list(parsed.errors)
        error_row_numbers = set(parsed.error_row_numbers)
        invalid_group_keys = set(parsed.invalid_group_keys)

        for uploaded_row in parsed.rows:
            if uploaded_row.primary_worker is not True:
                rows.append(uploaded_row)
                continue
            resolution_errors, _, group_individual, _ = self._resolve_row(uploaded_row)
            # Preserve the more useful structural error (for example, an
            # unknown member) instead of masking it with a missing-ID error.
            if resolution_errors:
                rows.append(uploaded_row)
                continue
            individual = getattr(group_individual, "individual", None)
            stored_national_id = self._normalize_national_id(
                (getattr(individual, "json_ext", None) or {}).get("national_id")
            )
            uploaded_national_id = self._normalize_national_id(
                uploaded_row.values.get("national_id")
            )
            if uploaded_national_id or stored_national_id:
                rows.append(uploaded_row)
                continue

            error = (
                f"Row {uploaded_row.row_number}: national_id is required "
                "for the selected primary worker"
            )
            errors.append(error)
            error_row_numbers.add(uploaded_row.row_number)
            group_key = self._uploaded_group_key(uploaded_row)
            if group_key:
                invalid_group_keys.add(group_key)
            invalid_rows.append(InvalidWorkbookRow(
                uploaded_row,
                [error],
                error_code=PRIMARY_WORKER_NATIONAL_ID_REQUIRED,
            ))

        return replace(
            parsed,
            rows=rows,
            invalid_rows=invalid_rows,
            errors=errors,
            error_row_numbers=frozenset(error_row_numbers),
            invalid_group_keys=frozenset(invalid_group_keys),
        )

    def _primary_worker_verification_statuses(
        self,
        uploaded_rows,
        eligible_group_keys,
        rejected_group_keys=None,
    ):
        """Derive household verification from its projected primary workers."""
        rejected_group_keys = rejected_group_keys or set()
        rows_by_group = {}
        for uploaded_row in uploaded_rows:
            rows_by_group.setdefault(
                self._uploaded_group_key(uploaded_row),
                [],
            ).append(uploaded_row)

        statuses = {}
        for group_key, group_rows in rows_by_group.items():
            if (
                group_key not in eligible_group_keys
                or group_key in rejected_group_keys
            ):
                continue
            projected = self._projected_primary_workers(group_rows)
            if projected is not None:
                statuses[group_key] = resolve_household_status(
                    row.primary_worker for row in group_rows
                ) == VERIFIED
        return statuses

    def _primary_worker_rejections(
        self,
        uploaded_rows,
        eligible_group_keys=None,
    ):
        rows_by_group = {}
        for uploaded_row in uploaded_rows:
            rows_by_group.setdefault(
                self._uploaded_group_key(uploaded_row),
                [],
            ).append(uploaded_row)

        rejections = {}
        for group_key, group_rows in rows_by_group.items():
            if (
                eligible_group_keys is not None
                and group_key not in eligible_group_keys
            ):
                continue
            projected = self._projected_primary_workers(group_rows)
            if projected is None:
                continue

            primary_worker_count = sum(projected.values())
            if primary_worker_count <= 1:
                continue

            rejections[group_key] = {
                "row_count": len(group_rows),
                "row_numbers": {
                    uploaded_row.row_number for uploaded_row in group_rows
                },
            }
        return rejections

    def _projected_primary_workers(self, group_rows):
        group = self._group(group_rows[0].values["group_uuid"])
        if group is None:
            return None
        # The workbook is the complete validation decision for the selected
        # participants. Stored Primary Worker flags must not turn blank cells
        # into implicit selections.
        projected = {}
        for uploaded_row in group_rows:
            group_individual = self._group_individual(
                uploaded_row.values["member_uuid"],
                group=group,
            )
            if group_individual is None:
                continue
            if self._structural_errors(
                uploaded_row,
                group,
                group_individual=group_individual,
            ):
                continue
            if (
                uploaded_row.project_id
                and self._project(uploaded_row.project_id) is None
            ):
                continue
            projected[str(group_individual.individual_id)] = (
                uploaded_row.primary_worker is True
            )
        return projected

    def _replace_primary_worker(self, group_rows):
        """Replace a household's assignment from its single workbook YES."""
        selected_rows = [
            uploaded_row
            for uploaded_row in group_rows
            if uploaded_row.primary_worker is True
        ]
        if len(selected_rows) != 1:
            raise ValidationError(
                "A Primary Worker replacement requires exactly one selected participant"
            )

        group = self._group(selected_rows[0].values["group_uuid"])
        selected_member_id = str(selected_rows[0].values["member_uuid"])
        active_members = list(
            GroupIndividual.objects.select_for_update().filter(
                group=group,
                is_deleted=False,
            ).select_related("individual")
        )
        selected_members = [
            member
            for member in active_members
            if str(member.individual_id) == selected_member_id
        ]
        if len(selected_members) != 1:
            raise ValidationError(
                "The selected Primary Worker is not an active household member"
            )

        # Clear every previous assignment first, including members that were
        # not present in the workbook, then assign the selected participant.
        changed = False
        for member in active_members:
            if (
                str(member.individual_id) != selected_member_id
                and self._primary_worker_changed(member, False)
            ):
                self._apply_primary_worker(member, False)
                changed = True

        selected_member = selected_members[0]
        if self._primary_worker_changed(selected_member, True):
            self._apply_primary_worker(selected_member, True)
            changed = True
        return changed

    def _save_primary_worker_rejection(self, uploaded_row, batch):
        uploaded_row = replace(
            uploaded_row,
            verified=None,
            participant_status=REJECTED if uploaded_row.primary_worker is True else None,
            household_status=REJECTED,
        )
        group = self._group(uploaded_row.values["group_uuid"])
        group_individual = self._group_individual(
            uploaded_row.values["member_uuid"],
            group=group,
        )
        self._save_batch_row(
            batch=batch,
            uploaded_row=uploaded_row,
            group=group,
            group_individual=group_individual,
            project=self._project(uploaded_row.project_id),
            status=HouseholdValidationBatchRow.Status.REJECTED,
            error_message="household has more than one primary worker",
            error_code="MULTIPLE_PRIMARY_WORKERS",
        )

    @staticmethod
    def _uploaded_group_key(uploaded_row):
        return str(uploaded_row.values.get("group_uuid") or "").strip()

    def _get_or_create_batch(self, parsed, source_file_name=None):
        batch_id, existing = resolve_household_batch(
            self._batch_ids(parsed), user=self.user
        )
        if existing is not None:
            return existing
        if access_control_enabled():
            raise PermissionDenied("Uploads require an authorized issued validation batch.")
        batch = HouseholdValidationBatch(
            source_file_name=source_file_name,
            status=HouseholdValidationBatch.Status.PENDING,
        )
        if batch_id:
            batch.id = batch_id
        batch.save(user=self.user)
        return batch

    def _validate_issued_selection(self, parsed, batch):
        if not access_control_enabled():
            return
        issued = set(
            batch.rows.filter(
                is_deleted=False,
                upload_attempt_id__isnull=True,
                json_ext__kind="HOUSEHOLD_SELECTION",
            ).values_list("group_id", "individual_id")
        )
        if not issued:
            raise PermissionDenied("The issued validation selection cannot be verified.")
        rows = [
            *parsed.rows,
            *(row.uploaded_row for row in getattr(parsed, "invalid_rows", [])),
        ]
        submitted = {
            (
                str(row.values.get("group_uuid") or "").strip(),
                str(row.values.get("member_uuid") or "").strip(),
            )
            for row in rows
        }
        allowed = {(str(group_id), str(individual_id)) for group_id, individual_id in issued}
        if (
            not submitted
            or len(submitted) != len(rows)
            or any(pair not in allowed for pair in submitted)
        ):
            raise PermissionDenied("Workbook rows are outside the issued validation selection.")
        for row in rows:
            workbook_project_id = str(
                row.values.get("project_id") or ""
            ).strip()
            if (workbook_project_id or row.project_id) and (
                not row.project_id or self._project(row.project_id) is None
            ):
                raise PermissionDenied(
                    "Workbook project identifiers are outside the authorized options."
                )

    @staticmethod
    def _batch_ids(parsed):
        return (
            row.values.get("batch_id")
            for row in [
                *parsed.rows,
                *[
                    invalid_row.uploaded_row
                    for invalid_row in getattr(parsed, "invalid_rows", [])
                ],
            ]
        )

    def _resolve_row(self, uploaded_row):
        errors = []
        group = self._group(uploaded_row.values["group_uuid"])
        group_individual = self._group_individual(
            uploaded_row.values["member_uuid"],
            group=group,
        )
        project = self._project(uploaded_row.project_id)

        if group is None:
            errors.append(f"Row {uploaded_row.row_number}: group was not found")
        else:
            errors.extend(
                self._structural_errors(
                    uploaded_row,
                    group,
                    group_individual=group_individual,
                )
            )
        if group_individual is None:
            errors.append(f"Row {uploaded_row.row_number}: member was not found in group")
        if uploaded_row.project_id and project is None:
            errors.append(f"Row {uploaded_row.row_number}: project was not found")

        return errors, group, group_individual, project

    def _apply_row(
        self,
        uploaded_row,
        batch,
        upload_date,
        uploaded_at,
        allow_participant_update=False,
    ):
        errors, group, group_individual, project = self._resolve_row(uploaded_row)

        if errors:
            self._save_batch_row(
                batch=batch,
                uploaded_row=uploaded_row,
                group=group,
                group_individual=group_individual,
                project=project,
                status=HouseholdValidationBatchRow.Status.ERROR,
                error_message="\n".join(errors),
            )
            return errors, False

        national_id_updated = (
            allow_participant_update
            and "national_id" in uploaded_row.values
            and self._normalize_national_id(uploaded_row.values.get("national_id")) is not None
            and self._national_id_changed(
                group_individual,
                uploaded_row.values.get("national_id"),
            )
        )
        if national_id_updated:
            self._apply_national_id(
                group_individual,
                uploaded_row.values.get("national_id"),
            )
        worker_updated = False
        if (
            allow_participant_update
            and uploaded_row.primary_worker is False
            and self._primary_worker_changed(group_individual, False)
        ):
            # YES assignments are applied household-wide before processing
            # rows. An explicit NO must also clear an old assignment when
            # the file has no replacement YES; blank cells preserve it.
            self._apply_primary_worker(group_individual, False)
            worker_updated = True
        details_updated = False
        if allow_participant_update:
            details_updated = self._apply_member_details(group_individual, uploaded_row)
            if details_updated or worker_updated:
                self._member_details_changed_group_ids.add(self._uploaded_group_key(uploaded_row))
        self._save_batch_row(
            batch=batch,
            uploaded_row=uploaded_row,
            group=group,
            group_individual=group_individual,
            project=project,
            status=(
                HouseholdValidationBatchRow.Status.REJECTED
                if uploaded_row.household_status == REJECTED
                else
                HouseholdValidationBatchRow.Status.APPLIED
                if (
                    uploaded_row.verified is not None
                    or national_id_updated
                    or details_updated
                    or worker_updated
                )
                else HouseholdValidationBatchRow.Status.SKIPPED
            ),
            error_code=(BUSINESS_REJECTION_CODE if uploaded_row.household_status == REJECTED else None),
            error_message=(
                "household has a business-owning member without Primary Worker = Yes"
                if uploaded_row.household_status == REJECTED else None
            ),
        )
        # The public participant_updates result is labelled National IDs
        # Updated. Primary Worker changes are deliberately excluded.
        return [], national_id_updated

    @staticmethod
    def _primary_worker_changed(group_individual, primary_worker):
        membership_value = is_truthy((group_individual.json_ext or {}).get("primary_worker"))
        individual_value = is_truthy((group_individual.individual.json_ext or {}).get("primary_worker"))
        # A YES repairs a missing individual mirror. A NO only clears an
        # existing truthy assignment, without materializing absent false flags.
        return membership_value != primary_worker or individual_value != primary_worker

    @classmethod
    def _national_id_changed(cls, group_individual, national_id):
        individual = getattr(group_individual, "individual", None)
        if individual is None:
            return False
        current_value = (individual.json_ext or {}).get("national_id")
        return cls._normalize_national_id(current_value) != cls._normalize_national_id(
            national_id
        )

    @staticmethod
    def _normalize_national_id(value):
        if value is None:
            return None
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        value = str(value).strip()
        return value or None

    def _apply_group_validation_if_changed(
        self,
        group,
        uploaded_row,
        project,
        upload_date,
        uploaded_at,
        force=False,
    ):
        json_ext = dict(group.json_ext or {})
        candidate = build_validation_json_ext(
            uploaded_row=uploaded_row,
            project=project,
            upload_date=upload_date,
            uploaded_at=uploaded_at,
            user_id=getattr(self.user, "id", None),
        )
        meaningful_keys = (
            "validation_status",
            "validation_project_id",
            "validation_project_name",
            "validation_project_selection_type",
            "validation_notes",
        )
        changed = (
            force
            or not json_ext.get("last_verified_date")
            or any(
                json_ext.get(key) != candidate.get(key)
                for key in meaningful_keys
            )
        )
        if not changed:
            return False
        json_ext.update(candidate)
        group.json_ext = json_ext
        group.save(user=self.user)
        return True

    def _apply_primary_worker(self, group_individual, primary_worker):
        json_ext = dict(group_individual.json_ext or {})
        json_ext["primary_worker"] = primary_worker
        individual = group_individual.individual
        individual_json_ext = {**(individual.json_ext or {}), "primary_worker": primary_worker}
        # Both service calls return failure dictionaries rather than always
        # raising. Promote a failed result so neither half can commit alone.
        with transaction.atomic():
            result = GroupIndividualService(self.user).update({
                "id": group_individual.id,
                "group_id": group_individual.group_id,
                "json_ext": json_ext,
            })
            self._require_primary_worker_save(result)
            result = IndividualService(self.user).update({
                "id": individual.id,
                "json_ext": individual_json_ext,
            })
            self._require_primary_worker_save(result)
        group_individual.json_ext = json_ext
        individual.json_ext = individual_json_ext
        # Row detail/ID updates must not merge a prefetched, pre-transfer
        # individual JSON object and overwrite the newly saved worker flag.
        self._group_cache.pop(str(group_individual.group_id), None)

    @staticmethod
    def _require_primary_worker_save(result):
        if not isinstance(result, dict) or result.get("success") is not True:
            detail = (result.get("detail") or result.get("message")) if isinstance(result, dict) else None
            raise ValidationError(detail or "Unable to save the primary worker assignment.")

    def _apply_national_id(self, group_individual, national_id):
        individual = group_individual.individual
        json_ext = dict(individual.json_ext or {})
        json_ext["national_id"] = self._normalize_national_id(national_id)
        IndividualService(self.user).update(
            {
                "id": individual.id,
                "json_ext": json_ext,
            }
        )
        individual.json_ext = json_ext

    def _apply_member_details(self, group_individual, uploaded_row):
        updates = dict(uploaded_row.business_updates)
        if "validation_notes" in uploaded_row.values:
            updates["validation_notes"] = uploaded_row.notes
        if uploaded_row.participant_status:
            updates["validation_status"] = uploaded_row.participant_status
        if not updates:
            return False
        individual = group_individual.individual
        json_ext = dict(individual.json_ext or {})
        if not any(json_ext.get(key) != value for key, value in updates.items()):
            return False
        json_ext.update(updates)
        IndividualService(self.user).update({"id": individual.id, "json_ext": json_ext})
        individual.json_ext = json_ext
        return True

    def _save_batch_row(
        self,
        batch,
        uploaded_row,
        group=None,
        group_individual=None,
        project=None,
        status=HouseholdValidationBatchRow.Status.PENDING,
        error_message=None,
        error_code=None,
    ):
        batch_row = HouseholdValidationBatchRow(
            batch=batch,
            upload_attempt_id=self._upload_attempt_id,
            group=group,
            group_individual=group_individual,
            individual=getattr(group_individual, "individual", None),
            project=project,
            row_number=uploaded_row.row_number,
            verified=(
                uploaded_row.participant_status == VERIFIED
                if uploaded_row.participant_status else uploaded_row.verified
            ),
            validation_date=uploaded_row.validation_date,
            status=status,
            error_message=error_message,
            raw_row=_json_safe(uploaded_row.values),
            json_ext={
                "primary_worker": uploaded_row.primary_worker,
                "project_name": uploaded_row.project_name,
                "validation_notes": uploaded_row.notes,
                "error_code": error_code,
                "participant_status": uploaded_row.participant_status,
                "household_status": uploaded_row.household_status,
            },
        )
        batch_row.save(user=self.user)
        if not hasattr(self, "_validation_row_ids"):
            self._validation_row_ids = {}
        self._validation_row_ids[
            (str(batch.pk), str(batch_row.group_id), uploaded_row.row_number)
        ] = str(batch_row.pk)

    def _project(self, project_id):
        if not project_id:
            return None
        try:
            queryset = Project.objects.filter(id=project_id)
            if access_control_enabled():
                queryset = Project.get_queryset(
                    queryset.filter(is_deleted=False, status__in=ACTIVE_PROJECT_STATUSES),
                    self.user,
                )
            project = queryset.first()
            project = require_matching_project(project, self._batch)
            if access_control_enabled() and project is not None:
                allowed = {
                    str(value)
                    for value in (self._batch.json_ext or {}).get(
                        "authorized_project_ids", []
                    )
                }
                if str(project.pk) not in allowed:
                    return None
            return project
        except (ValueError, ValidationError):
            return None

    def _group(self, group_id):
        cache_key = str(group_id)
        if cache_key in self._group_cache:
            return self._group_cache[cache_key]
        try:
            queryset = Group.objects.filter(id=group_id)
            if access_control_enabled():
                queryset = Group.get_queryset(queryset.filter(is_deleted=False), self.user)
            group = (
                queryset
                .select_related("location")
                .prefetch_related("groupindividuals__individual")
                .first()
            )
        except (ValueError, ValidationError):
            group = None
        self._group_cache[cache_key] = group
        return group

    def _group_individual(self, individual_id, group):
        prefetched_members = getattr(
            group,
            "_prefetched_objects_cache",
            {},
        ).get("groupindividuals")
        if prefetched_members is not None:
            for group_individual in prefetched_members:
                if (
                    str(group_individual.individual_id) == str(individual_id)
                    and not group_individual.is_deleted
                ):
                    return group_individual
            return None
        try:
            return (
                GroupIndividual.objects.filter(
                    individual_id=individual_id,
                    group=group,
                    is_deleted=False,
                )
                .select_related("individual")
                .first()
            )
        except (ValueError, ValidationError):
            return None

    def _structural_errors(self, uploaded_row, group, group_individual=None):
        errors = []
        row_number = uploaded_row.row_number

        if uploaded_row.values.get("row_type") not in ("MAIN", "RESERVE"):
            errors.append(f"Row {row_number}: row_type is invalid")
        location = getattr(group, "location", None)
        for column, location_type in LOCATION_COLUMN_TYPES.items():
            uploaded_value = self._normalize(uploaded_row.values.get(column))
            database_value = self._normalize(self._location_name(location, location_type))
            if uploaded_value and database_value and uploaded_value != database_value:
                errors.append(f"Row {row_number}: {column} does not match the household")
        if group_individual is not None:
            errors.extend(
                member_structural_errors(
                    uploaded_row,
                    group_individual=group_individual,
                    group=group,
                )
            )
        return errors

    def _location_name(self, location, location_type):
        current = location
        while current is not None:
            if getattr(current, "type", None) == location_type:
                return getattr(current, "name", None) or getattr(current, "code", None)
            current = getattr(current, "parent", None)
        return None

    def _normalize(self, value):
        if value is None:
            return None
        if isinstance(value, date):
            value = value.isoformat()
        value = str(value).strip().casefold()
        return value or None

    def _batch_status(self, totals):
        if totals["errors"] and totals["errors"] >= totals["rows_read"]:
            return HouseholdValidationBatch.Status.FAILED
        if totals["errors"]:
            return HouseholdValidationBatch.Status.PARTIAL_SUCCESS
        return HouseholdValidationBatch.Status.PROCESSED


def build_validation_error_report(batch):
    rows = [
        row
        for row in batch.rows.filter(
            status=HouseholdValidationBatchRow.Status.ERROR,
            is_deleted=False,
        ).order_by("row_number")
        if not is_primary_worker_rejection(row)
    ]
    return build_validation_error_report_csv(batch.id, rows)


class HouseholdValidationProjectLookupService:
    def __init__(self, user=None):
        self.user = user

    def list_projects(
        self,
        location_id=None,
        location_code=None,
        hotspot_id=None,
        hotspot_code=None,
        catchment_id=None,
        benefit_plan_id=None,
    ):
        queryset = Project.objects.select_related("location")
        if access_control_enabled():
            queryset = Project.get_queryset(queryset.filter(is_deleted=False), self.user)
        queryset = queryset.filter(
            status__in=ACTIVE_PROJECT_STATUSES,
        )
        if benefit_plan_id is not None:
            queryset = queryset.filter(benefit_plan_id=benefit_plan_id)
        queryset = self._apply_location_filter(
            queryset,
            location_id=location_id,
            location_code=location_code,
        )
        # Hotspot and public works catchment models do not exist yet. Keep the
        # nullable filter signature stable and add relation filters when they do.
        return [
            project_option_from_project(project)
            for project in queryset.order_by("name", "id")
        ]

    def _apply_location_filter(self, queryset, location_id=None, location_code=None):
        location_filter = Q()
        if location_id:
            location_filter |= (
                Q(location_id=location_id)
                | Q(location__parent_id=location_id)
                | Q(location__parent__parent_id=location_id)
                | Q(location__children__id=location_id)
                | Q(location__children__children__id=location_id)
            )
        if location_code:
            location_filter |= (
                Q(location__code=location_code)
                | Q(location__parent__code=location_code)
                | Q(location__parent__parent__code=location_code)
                | Q(location__children__code=location_code)
                | Q(location__children__children__code=location_code)
            )
        if not location_filter:
            return queryset
        return queryset.filter(location_filter).distinct()


@dataclass(frozen=True)
class HouseholdValidationPreviewRow:
    row_type: str
    category: str
    group_uuid: str
    group_code: str | None
    head_name: str | None
    individual_uuid: str
    individual_first_name: str | None
    individual_last_name: str | None
    individual_dob: date | None
    individual_age: int | None
    individual_gender: str | None
    fit_for_work: bool
    current_recipient_type: str | None
    region: str | None
    district: str | None
    municipality: str | None
    village: str | None
    wealth_quintile: str | int | None
    last_verified_date: date | None
    validation_status: str | None
    kyc_status: str
    prospective_projects: list[str]


class EligibleHouseholdSelectionService(ValidationGeographyMixin):
    def __init__(self, user=None):
        self.user = user
        self._project_name_cache = {}
        self._eligibility_rule = None
        self._export_columns = None
        self._benefit_plan = None

    @property
    def benefit_plan(self):
        return self._benefit_plan

    @property
    def eligibility_rule(self):
        """The rule resolved by the most recent select/candidates/generate
        call (``program_eligibility_rules["PWP"]`` unless a matching
        ``benefit_plan_code`` was given). ``None`` before any of those have
        run."""
        return self._eligibility_rule

    @property
    def export_columns(self):
        """The extra Excel columns resolved by the most recent
        select/candidates/generate call. ``None`` before any of those have
        run."""
        return self._export_columns

    def select(
        self,
        region_id=None,
        region_code=None,
        district_id=None,
        district_code=None,
        ta_id=None,
        ta_code=None,
        ta_codes=None,
        gvh_codes=None,
        village_id=None,
        village_code=None,
        village_codes=None,
        hotspot_id=None,
        hotspot_code=None,
        catchment_id=None,
        catchment_code=None,
        exclude_verified_after=None,
        target_count=None,
        benefit_plan_code=None,
    ):
        candidates = self.candidates(
            region_id=region_id,
            region_code=region_code,
            district_id=district_id,
            district_code=district_code,
            ta_id=ta_id,
            ta_code=ta_code,
            ta_codes=ta_codes,
            gvh_codes=gvh_codes,
            village_id=village_id,
            village_code=village_code,
            village_codes=village_codes,
            hotspot_id=hotspot_id,
            hotspot_code=hotspot_code,
            catchment_id=catchment_id,
            catchment_code=catchment_code,
            benefit_plan_code=benefit_plan_code,
        )
        selection_result, _ = select_households(
            candidates,
            target_count=target_count,
            exclude_verified_after=exclude_verified_after,
            allocate_by_village=bool(
                catchment_id
                or catchment_code
                or hotspot_id
                or hotspot_code
            ),
            rule=self._eligibility_rule,
        )
        return selection_result

    def candidates(
        self,
        region_id=None,
        region_code=None,
        district_id=None,
        district_code=None,
        ta_id=None,
        ta_code=None,
        ta_codes=None,
        gvh_codes=None,
        village_id=None,
        village_code=None,
        village_codes=None,
        hotspot_id=None,
        hotspot_code=None,
        catchment_id=None,
        catchment_code=None,
        benefit_plan_code=None,
    ):
        self._eligibility_rule = self._resolve_eligibility_rule(benefit_plan_code)
        self._export_columns = self._resolve_export_columns(benefit_plan_code)
        queryset = self._base_queryset()
        queryset = self._apply_location_filters(
            queryset,
            region_id=region_id,
            region_code=region_code,
            district_id=district_id,
            district_code=district_code,
            ta_id=ta_id,
            ta_code=ta_code,
            ta_codes=ta_codes,
            gvh_codes=gvh_codes,
            village_id=village_id,
            village_code=village_code,
            village_codes=village_codes,
            hotspot_id=hotspot_id,
            hotspot_code=hotspot_code,
            catchment_id=catchment_id,
            catchment_code=catchment_code,
        )
        return [
            household
            for household in (self._build_household(group) for group in queryset)
            if household is not None
        ]

    def generate(self, **filters):
        """
        The ``generateHouseholdValidationList`` mutation exposes both: the
        ``SelectionResult`` to export the workbook, and the summary counts inline
        on the same response, so callers get a single request/response.
        """
        self._eligibility_rule = self._resolve_eligibility_rule(filters.get("benefit_plan_code"))
        self._export_columns = self._resolve_export_columns(filters.get("benefit_plan_code"))
        base_queryset = self._base_queryset()
        catchment_id = filters.get("catchment_id")
        catchment_code = filters.get("catchment_code")

        # The headline totals always describe the complete selected micro-
        # catchment. Optional TA/GVH/hotspot/village filters narrow only the
        # validation selection and must not change those two totals.
        if catchment_id or catchment_code:
            catchment_queryset = self._apply_micro_catchment_scope(
                base_queryset,
                catchment_id=catchment_id,
                catchment_code=catchment_code,
            )
            queryset = self._apply_location_filters(
                catchment_queryset,
                region_id=filters.get("region_id"),
                region_code=filters.get("region_code"),
                district_id=filters.get("district_id"),
                district_code=filters.get("district_code"),
                ta_id=filters.get("ta_id"),
                ta_code=filters.get("ta_code"),
                ta_codes=filters.get("ta_codes"),
                gvh_codes=filters.get("gvh_codes"),
                village_id=filters.get("village_id"),
                village_code=filters.get("village_code"),
                village_codes=filters.get("village_codes"),
                hotspot_id=filters.get("hotspot_id"),
                hotspot_code=filters.get("hotspot_code"),
            )
            total_groups = list(catchment_queryset)
        else:
            queryset = self._apply_location_filters(
                base_queryset,
                region_id=filters.get("region_id"),
                region_code=filters.get("region_code"),
                district_id=filters.get("district_id"),
                district_code=filters.get("district_code"),
                ta_id=filters.get("ta_id"),
                ta_code=filters.get("ta_code"),
                ta_codes=filters.get("ta_codes"),
                gvh_codes=filters.get("gvh_codes"),
                village_id=filters.get("village_id"),
                village_code=filters.get("village_code"),
                village_codes=filters.get("village_codes"),
                hotspot_id=filters.get("hotspot_id"),
                hotspot_code=filters.get("hotspot_code"),
            )
            total_groups = list(queryset)

        groups = list(queryset)
        total_households = len(total_groups)
        total_individual_ids = {
            member.individual_id
            for group in total_groups
            for member in group.groupindividuals.all()
            if self._is_active_group_individual(member)
        }
        total_individuals = len(total_individual_ids)
        eligible_individuals = 0
        candidates = []
        for group in groups:
            household = self._build_household(group)
            if household is None:
                continue
            candidates.append(household)
            eligible_individuals += len(household.eligible_members)

        selection_result, selection_summary = select_households(
            candidates,
            target_count=filters.get("target_count"),
            exclude_verified_after=filters.get("exclude_verified_after"),
            allocate_by_village=bool(
                catchment_id
                or catchment_code
                or filters.get("hotspot_id")
                or filters.get("hotspot_code")
            ),
            rule=self._eligibility_rule,
        )
        summary = {
            "total_households": total_households,
            "total_individuals": total_individuals,
            "eligible_households": len(candidates),
            "eligible_individuals": eligible_individuals,
            **selection_summary,
            "generated_at": timezone.now(),
        }
        return selection_result, summary

    def preview(self, **filters):
        selection_result = self.select(**filters)
        group_ids = list(dict.fromkeys(
            str(selected_member.household.id)
            for selected_member in selection_result.member_rows
        ))
        kyc_statuses = self._kyc_statuses(group_ids)
        return [
            self._preview_row(
                selected_member,
                kyc_status=kyc_statuses.get(str(selected_member.household.id), "NOT_STARTED"),
            )
            for selected_member in selection_result.member_rows
        ]

    def _base_queryset(self):
        queryset = (
            Group.objects.filter(is_deleted=False)
            .select_related("location")
            .prefetch_related("groupindividuals__individual")
        )
        if self.user is not None:
            queryset = Group.get_queryset(queryset, self.user)
        return queryset

    def _resolve_eligibility_rule(self, benefit_plan_code):
        rule = resolve_programme_rule(benefit_plan_code)
        if rule.get("subject", HOUSEHOLD) != HOUSEHOLD:
            raise ValidationError("Use individual validation selection for this programme.")
        self._benefit_plan = resolve_benefit_plan(benefit_plan_code, self.user)
        self._project_name_cache.clear()
        return rule

    def _resolve_export_columns(self, benefit_plan_code):
        resolve_benefit_plan(benefit_plan_code, self.user)
        return resolve_programme_columns(benefit_plan_code)

    def _build_household(self, group):
        groupindividuals = [
            group_individual
            for group_individual in group.groupindividuals.all()
            if self._is_active_group_individual(group_individual)
        ]
        eligible_members = []
        for group_individual in groupindividuals:
            member = self._build_member(group_individual)
            if member and member.is_eligible(self._eligibility_rule):
                eligible_members.append(member)
        if not eligible_members:
            return None

        head = self._find_head(group, groupindividuals)
        # Wealth ranking / PMT scoring only feed PWP's demographic-quota
        # selection. Skip the work only for a *resolved* rule with no
        # selection_strategy (program-based/"simple"); self._eligibility_rule
        # is None before select/candidates/generate resolves it (including
        # direct _build_household() calls, e.g. in tests), which must behave
        # like the original PWP default, not like "simple".
        if self._eligibility_rule is None or self._eligibility_rule.get("selection_strategy") is not None:
            wealth_quintile = get_household_wealth_quintile(
                group,
                group_individuals=groupindividuals,
            )
            pmt_score = get_household_pmt_score(
                group,
                group_individuals=groupindividuals,
            )
        else:
            wealth_quintile = None
            pmt_score = None

        group_json_ext = group.json_ext or {}
        location = getattr(group, "location", None)
        village = location if getattr(location, "type", None) == "V" else None

        return EligibleHousehold(
            id=group.id,
            code=group.code,
            wealth_quintile=wealth_quintile,
            pmt_score=pmt_score,
            last_verified_date=self._parse_date(group_json_ext.get("last_verified_date")),
            head=head,
            eligible_members=eligible_members,
            source=group,
            village_id=getattr(village, "id", None),
            village_code=getattr(village, "code", None),
            village_name=getattr(village, "name", None),
        )

    def _is_active_group_individual(self, group_individual):
        individual = getattr(group_individual, "individual", None)
        return (
            not getattr(group_individual, "is_deleted", False)
            and individual is not None
            and not getattr(individual, "is_deleted", False)
        )

    def _find_head(self, group, groupindividuals):
        head_id = (group.json_ext or {}).get("head_id")
        for group_individual in groupindividuals:
            if group_individual.role == GroupIndividual.Role.HEAD:
                return self._build_member(group_individual)
        if head_id:
            for group_individual in groupindividuals:
                if str(group_individual.individual_id) == str(head_id):
                    return self._build_member(group_individual)
        return None

    def _build_member(self, group_individual):
        individual = group_individual.individual
        if individual is None:
            return None
        json_ext = individual.json_ext or {}
        return EligibleMember(
            id=individual.id,
            gender=json_ext.get("gender"),
            dob=individual.dob,
            fit_for_work=self._is_fit_for_work(group_individual),
            role=group_individual.role,
            recipient_type=group_individual.recipient_type,
            data_source=json_ext.get("data_source"),
            json_ext=json_ext,
            source=group_individual,
            primary_worker=is_truthy(
                (group_individual.json_ext or {}).get("primary_worker")
            ),
        )

    def _is_fit_for_work(self, group_individual):
        individual = group_individual.individual
        if individual is None:
            return False
        return is_truthy((individual.json_ext or {}).get("fit_for_work"))

    def _parse_date(self, value):
        if isinstance(value, date):
            return value
        if not value:
            return None
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None

    def _preview_row(self, selected_member, kyc_status=None):
        household = selected_member.household
        member = selected_member.member
        group = household.source
        group_individual = member.source
        individual = getattr(group_individual, "individual", None)
        location = getattr(group, "location", None)
        group_json_ext = getattr(group, "json_ext", None) or {}
        return HouseholdValidationPreviewRow(
            row_type=selected_member.row_type,
            category=selected_member.category,
            group_uuid=str(household.id),
            group_code=household.code,
            head_name=self._member_name(getattr(household.head, "source", None)),
            individual_uuid=str(member.id),
            individual_first_name=getattr(individual, "first_name", None),
            individual_last_name=getattr(individual, "last_name", None),
            individual_dob=getattr(individual, "dob", None),
            individual_age=member.age,
            individual_gender=member.gender,
            fit_for_work=member.fit_for_work,
            current_recipient_type=member.recipient_type,
            region=self._location_name(location, "R"),
            district=self._location_name(location, "D"),
            municipality=self._location_name(location, "W"),
            village=self._location_name(location, "V"),
            wealth_quintile=household.wealth_quintile,
            last_verified_date=household.last_verified_date,
            validation_status=group_json_ext.get("validation_status"),
            kyc_status=(
                kyc_status
                if kyc_status is not None
                else self._kyc_status(group.id)
            ),
            prospective_projects=self._project_names(location),
        )

    @staticmethod
    def _kyc_status(group_id):
        return EligibleHouseholdSelectionService._kyc_statuses([group_id]).get(
            str(group_id), "NOT_STARTED",
        )

    @staticmethod
    def _kyc_statuses(group_ids):
        """Resolve statuses with one batched lookup for all KYC sources."""
        valid_ids = []
        for group_id in group_ids:
            try:
                valid_ids.append(str(UUID(str(group_id))))
            except (TypeError, ValueError, AttributeError):
                continue
        if not valid_ids:
            return {}

        from individual.models import IndividualDataSource

        valid_ids = list(dict.fromkeys(valid_ids))
        groups = Group.objects.filter(id__in=valid_ids).values(
            "id", "is_deleted", "json_ext",
        )
        groups_by_id = {str(row["id"]): row for row in groups}

        sources = (
            IndividualDataSource.objects.filter(
                json_ext__household_id__in=valid_ids,
            )
            .order_by("date_created", "pk")
            .values(
                "json_ext__household_id",
                "is_deleted",
                "validations",
                "upload__status",
                "individual_id",
            )
        )
        latest_sources = {}
        for source in sources:
            latest_sources[str(source["json_ext__household_id"])] = {
                "is_deleted": source["is_deleted"],
                "validations": source["validations"],
                "upload_status": source["upload__status"],
                "individual_id": source["individual_id"],
            }

        statuses = {}
        for group_id in valid_ids:
            row = groups_by_id.get(group_id)
            if row is None:
                statuses[group_id] = "NOT_STARTED"
                continue
            if (
                not row["is_deleted"]
                and (row["json_ext"] or {}).get("kyc_status") == "NEEDS_CORRECTION"
            ):
                statuses[group_id] = "NEEDS_CORRECTION"
                continue
            source = latest_sources.get(group_id)
            if source is None:
                statuses[group_id] = "NOT_STARTED"
            elif source["is_deleted"]:
                statuses[group_id] = "REJECTED"
            elif source["upload_status"] == "PARTIAL_SUCCESS":
                statuses[group_id] = (
                    "APPROVED"
                    if source["individual_id"] is not None
                    else "NEEDS_CORRECTION"
                )
            elif (source["validations"] or {}).get("validation_errors"):
                statuses[group_id] = "NEEDS_CORRECTION"
            elif source["upload_status"] == "SUCCESS":
                statuses[group_id] = "APPROVED"
            elif source["upload_status"] == "FAIL":
                statuses[group_id] = "NEEDS_CORRECTION"
            else:
                statuses[group_id] = "PENDING_APPROVAL"
        return statuses

    def _member_name(self, group_individual):
        individual = getattr(group_individual, "individual", None)
        if not individual:
            return None
        first_name = getattr(individual, "first_name", "") or ""
        last_name = getattr(individual, "last_name", "") or ""
        return f"{first_name} {last_name}".strip() or None

    def _location_name(self, location, location_type):
        current = location
        while current is not None:
            if getattr(current, "type", None) == location_type:
                return getattr(current, "name", None) or getattr(current, "code", None)
            current = getattr(current, "parent", None)
        return None

    def _project_names(self, location):
        location_id = getattr(location, "id", None)
        if not location_id:
            return []
        if location_id in self._project_name_cache:
            return self._project_name_cache[location_id]
        project_names = [
            project.name
            for project in HouseholdValidationProjectLookupService(self.user).list_projects(
                location_id=location_id,
                benefit_plan_id=getattr(self._benefit_plan, "pk", None),
            )
            if project.name
        ]
        self._project_name_cache[location_id] = project_names
        return project_names
