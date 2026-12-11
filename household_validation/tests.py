import base64
import re
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timezone as datetime_timezone
from io import BytesIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, call, patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.test import TestCase as DjangoTestCase
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from core.models import User
from individual.models import Group, GroupIndividual, Individual
from location.models import Hotspot, HotspotVillage, Location, MicroCatchment

from household_validation.apps import (
    DEFAULT_CONFIG,
    DISTRICT_VALIDATION_ROLE_RIGHTS,
    apply_column_option_overrides,
    DISTRICT_VALIDATION_ROLES,
    GROUP_RIGHTS,
    HOUSEHOLD_VALIDATION_RIGHTS,
    ROLE_DISTRICT_ADMINISTRATOR,
    ROLE_DISTRICT_PROGRAM_MANAGER,
    ROLE_DISTRICT_USER,
    RIGHT_GROUP_SEARCH,
    RIGHT_GROUP_UPDATE,
    RIGHT_HOUSEHOLD_VALIDATION_ERROR_REPORT,
    RIGHT_HOUSEHOLD_VALIDATION_HISTORY,
    RIGHT_HOUSEHOLD_VALIDATION_QUERY_EXPORT,
    RIGHT_HOUSEHOLD_VALIDATION_UPLOAD,
    HouseholdValidationConfig,
    kyc_workbook_enabled,
    kyc_workbook_programmes,
)
from household_validation.excel import (
    EMPTY_DROPDOWN_RANGE,
    EXCEL_COLUMNS,
    EXCEL_COLUMN_LABELS,
    EXTRA_COLUMN_OPTIONS_SHEET,
    EXTRA_COLUMNS_INSERT_AFTER,
    HOUSEHOLD_ROW_COLORS,
    HOTSPOT_COLUMN,
    MICRO_CATCHMENT_COLUMN,
    PROJECT_OPTIONS_SHEET,
    ExcelValidationListExporter,
    get_workbook_column_labels,
    build_rejected_households_workbook_bytes,
    build_upload_error_workbook_bytes,
    excluded_export_columns,
)
from household_validation.gql_permissions import (
    HouseholdValidationPermissionError,
    require_permissions,
)
from household_validation.gql_mutations import (
    GenerateHouseholdValidationListMutation,
    UploadHouseholdValidationListMutation,
)
from household_validation.models import HouseholdValidationBatchRow
from household_validation.project_lookup import (
    ACTIVE_PROJECT_STATUSES,
    ProjectOption,
    project_option_from_project,
)
from household_validation.programmes import programme_rules
from household_validation.selection import (
    CATEGORY_FEMALE_HEADED,
    CATEGORY_OTHER,
    CATEGORY_YOUTH,
    ROW_TYPE_MAIN,
    ROW_TYPE_RESERVE,
    EligibleHousehold,
    EligibleMember,
    SelectedHousehold,
    SelectionResult,
    is_truthy,
    select_households,
)
from household_validation.services import (
    EligibleHouseholdSelectionService,
    HouseholdValidationUploadService,
    _json_safe,
    _local_date,
    build_validation_error_report,
)
from household_validation.schema import Query
from household_validation.upload import (
    InvalidWorkbookRow,
    PRIMARY_WORKER_NATIONAL_ID_REQUIRED,
    PROJECT_SELECTION_TYPE_INTENT,
    VALIDATION_STATUS_NOT_VERIFIED,
    VALIDATION_LIST_SHEET,
    UploadedValidationRow,
    WorkbookParseResult,
    _read_headers,
    build_validation_error_report_csv,
    build_validation_json_ext,
    member_structural_errors,
    parse_validation_workbook,
)
from household_validation.wealth import get_household_pmt_score, get_household_wealth_quintile

PWP_EXPORT_COLUMNS = [
    DEFAULT_CONFIG["program_specific_export_columns"]["PWP"][0],
    {
        "key": "business_type",
        "column_name": "Type of Business",
        "target_individual_json_ext_key": "type_of_business",
        "type": "select",
        "options": ["Crop farming", "Livestock farming", "Grocery shop"],
        "required": True,
        "depends_on": {"key": "has_business", "equals": "Yes"},
    },
    {
        "key": "business_duration",
        "column_name": "Business Period (in years)",
        "target_individual_json_ext_key": "business_period",
        "type": "number",
        "min": 0,
        "max": 100,
        "required": True,
        "depends_on": {"key": "has_business", "equals": "Yes"},
    },
]

# A generic non-PWP eligibility rule, not shipped as a default but the kind
# of thing a deployment adds via a ModuleConfiguration override.
# isolation.
PROGRAM_ELIGIBILITY_RULE = {
    "requires_data_source": "PWP",
    "member_flag": "fit_for_work",
    "member_min_age": 18,
    "member_max_age": 60,
    "priority_flag": "business_experience",
}
# Single generic stand-in for "some other program's additional_columns"
# only used to prove the exporter handles an arbitrary non-PWP column list
# structurally (header insertion, options sheet).
OTHER_PROGRAM_EXPORT_COLUMNS = [
    {
        "key": "other_program_choice",
        "column_name": "Other Program Choice",
        "target_individual_json_ext_key": "other_program_choice",
        "type": "select",
        "options": ["Option A", "Option B"],
        "required": False,
    },
]
HAS_BUSINESS_COLUMN = "Does member have a business"
BUSINESS_TYPE_COLUMN = "Type of Business"
BUSINESS_DURATION_COLUMN = "Business Period (in years)"
BUSINESS_COLUMNS = {HAS_BUSINESS_COLUMN, BUSINESS_TYPE_COLUMN, BUSINESS_DURATION_COLUMN}


def _all_columns(extra_columns=PWP_EXPORT_COLUMNS, kyc_enabled=False):
    """EXCEL_COLUMNS with `extra_columns`' column_name values inserted the
    same way ExcelValidationListExporter does, for building test fixtures."""
    columns = [column for column in EXCEL_COLUMNS if kyc_enabled or not column.startswith("kyc_")]
    insert_at = columns.index(EXTRA_COLUMNS_INSERT_AFTER) + 1
    return columns[:insert_at] + [col["column_name"] for col in extra_columns] + columns[insert_at:]


class HouseholdValidationConfigTest(TestCase):
    def test_pwp_is_the_only_shipped_default_program(self):
        self.assertEqual(list(DEFAULT_CONFIG["program_eligibility_rules"]), ["PWP"])
        self.assertEqual(list(DEFAULT_CONFIG["program_specific_export_columns"]), ["PWP"])
        self.assertEqual(DEFAULT_CONFIG["kyc_workbook_programmes"], [])
        self.assertEqual(
            [
                col["key"]
                for col in DEFAULT_CONFIG["program_specific_export_columns"]["PWP"]
            ],
            ["has_business", "business_type", "business_duration"],
        )

    def test_kyc_programmes_are_validated_and_normalized(self):
        self.assertEqual(kyc_workbook_programmes([" pwp ", "umep"]), ["PWP", "UMEP"])
        with self.assertRaises(ValidationError):
            kyc_workbook_programmes(["PWP", "pwp"])
        with self.assertRaises(ValidationError):
            kyc_workbook_programmes("PWP")

    def test_workbook_column_label_override_is_loaded_and_used_for_upload_headers(self):
        previous = HouseholdValidationConfig.workbook_column_labels
        self.addCleanup(
            setattr, HouseholdValidationConfig, "workbook_column_labels", previous
        )

        HouseholdValidationConfig._load_config({
            "workbook_column_labels": {"member_name": "Participant full name"},
        })

        self.assertEqual(
            get_workbook_column_labels()["member_name"],
            "Participant full name",
        )
        workbook = Workbook()
        worksheet = workbook.active
        exporter = ExcelValidationListExporter.__new__(ExcelValidationListExporter)
        exporter.columns = ["member_name"]
        exporter._write_header(worksheet)
        self.assertEqual(worksheet.cell(row=1, column=1).value, "Participant full name")
        self.assertEqual(_read_headers(worksheet, {}), {"member_name": 1})

        legacy_worksheet = Workbook().active
        legacy_worksheet.cell(row=1, column=1, value=EXCEL_COLUMN_LABELS["member_name"])
        self.assertEqual(_read_headers(legacy_worksheet, {}), {"member_name": 1})

    def test_extra_column_cannot_collide_with_standard_workbook_label(self):
        for column_name in ("Name", "Participant full name"):
            with self.subTest(column_name=column_name), self.assertRaisesRegex(
                ValidationError, "collides with the standard"
            ):
                HouseholdValidationConfig._load_config({
                    "workbook_column_labels": {
                        "member_name": "Participant full name",
                    },
                    "program_specific_export_columns": {
                        "PWP": [{
                            "key": "alternate_name",
                            "column_name": column_name,
                        }],
                    },
                })

    def test_workbook_column_labels_must_be_known_and_non_empty(self):
        invalid_labels = (
            {"unknown_column": "Label"},
            {1: "Label"},
            {"member_name": ""},
            {"member_name": "Age"},
            {"member_name": 5},
        )
        for labels in invalid_labels:
            with self.subTest(labels=labels), self.assertRaises(ValidationError):
                HouseholdValidationConfig._load_config({
                    "workbook_column_labels": labels,
                })

    def test_kyc_enablement_matches_programmes_case_insensitively(self):
        previous = HouseholdValidationConfig.kyc_workbook_programmes
        self.addCleanup(setattr, HouseholdValidationConfig, "kyc_workbook_programmes", previous)
        HouseholdValidationConfig.kyc_workbook_programmes = ["PWP"]
        self.assertTrue(kyc_workbook_enabled(" pwp "))
        self.assertTrue(kyc_workbook_enabled(None))
        self.assertTrue(kyc_workbook_enabled(""))
        self.assertFalse(kyc_workbook_enabled("UMEP"))
        self.assertFalse(kyc_workbook_enabled("202693377"))

    def test_kyc_workbook_capture_is_disabled_by_default(self):
        self.assertEqual(DEFAULT_CONFIG["kyc_workbook_programmes"], [])
        previous = HouseholdValidationConfig.kyc_workbook_programmes
        self.addCleanup(setattr, HouseholdValidationConfig, "kyc_workbook_programmes", previous)
        HouseholdValidationConfig.kyc_workbook_programmes = DEFAULT_CONFIG["kyc_workbook_programmes"]
        self.assertFalse(kyc_workbook_enabled("PWP"))

    def test_kyc_status_reflects_approval_and_validation_results(self):
        group_id = uuid4()
        group_row = {
            "id": group_id,
            "is_deleted": False,
            "json_ext": {},
        }
        source_row = {
            "json_ext__household_id": str(group_id),
            "is_deleted": False,
            "validations": {},
            "upload__status": "SUCCESS",
            "individual_id": "individual-1",
        }

        def resolve_status():
            with (
                patch("household_validation.services.Group.objects.filter") as group_filter,
                patch("individual.models.IndividualDataSource.objects.filter") as source_filter,
            ):
                group_filter.return_value.values.return_value = [group_row]
                source_filter.return_value.order_by.return_value.values.return_value = [source_row]
                return EligibleHouseholdSelectionService._kyc_statuses([group_id])

        self.assertEqual(resolve_status()[str(group_id)], "APPROVED")

        source_row["validations"] = {"validation_errors": ["Invalid account"]}
        self.assertEqual(resolve_status()[str(group_id)], "NEEDS_CORRECTION")

        source_row["validations"] = {}
        source_row["upload__status"] = "PARTIAL_SUCCESS"
        self.assertEqual(resolve_status()[str(group_id)], "APPROVED")

        group_row["json_ext"] = {"kyc_status": "NEEDS_CORRECTION"}
        self.assertEqual(resolve_status()[str(group_id)], "NEEDS_CORRECTION")

    def test_partial_success_uses_individual_id_to_confirm_applied_rows(self):
        accepted_id = uuid4()
        unapplied_id = uuid4()
        groups = [
            {
                "id": accepted_id,
                "is_deleted": False,
                "json_ext": {},
            },
            {
                "id": unapplied_id,
                "is_deleted": False,
                "json_ext": {},
            },
        ]
        sources = [
            {
                "json_ext__household_id": str(accepted_id),
                "is_deleted": False,
                "validations": {"validation_errors": ["another record was rejected"]},
                "upload__status": "PARTIAL_SUCCESS",
                "individual_id": "individual-accepted",
            },
            {
                "json_ext__household_id": str(unapplied_id),
                "is_deleted": False,
                "validations": {"validation_errors": []},
                "upload__status": "PARTIAL_SUCCESS",
                "individual_id": None,
            },
        ]
        with (
            patch("household_validation.services.Group.objects.filter") as group_filter,
            patch("individual.models.IndividualDataSource.objects.filter") as source_filter,
        ):
            group_filter.return_value.values.return_value = groups
            source_filter.return_value.order_by.return_value.values.return_value = sources
            self.assertEqual(
                EligibleHouseholdSelectionService._kyc_statuses([accepted_id, unapplied_id]),
                {
                    str(accepted_id): "APPROVED",
                    str(unapplied_id): "NEEDS_CORRECTION",
                },
            )

    def test_new_kyc_submission_clears_stale_correction_status(self):
        group = SimpleNamespace(
            json_ext={
                "kyc_status": "NEEDS_CORRECTION",
                "validation_status": "VERIFIED",
            },
            save=MagicMock(),
        )
        service = HouseholdValidationUploadService(user=MagicMock())
        with patch.object(service, "_group", return_value=group):
            service._clear_kyc_correction_status("group-1")

        self.assertEqual(group.json_ext, {"validation_status": "VERIFIED"})
        group.save.assert_called_once_with(user=service.user)

    def test_retired_business_columns_enabled_warns_on_load(self):
        with self.assertLogs("household_validation.apps", level="WARNING") as logs:
            HouseholdValidationConfig._load_config({
                "business_columns_enabled": True,
                "business_type_options": ["Other"],
            })
        [message] = logs.output
        self.assertIn("business_columns_enabled", message)
        self.assertIn("business_type_options", message)

    def test_retired_quota_percentage_keys_warn_on_load(self):
        # These flat keys stopped being read once the PWP quota percentages
        # moved into program_eligibility_rules["PWP"]["selection_strategy"];
        # a deployment whose saved ModuleConfiguration still sets them should
        # be warned that the override is now silently ignored.
        with self.assertLogs("household_validation.apps", level="WARNING") as logs:
            HouseholdValidationConfig._load_config({
                "female_headed_percentage": 55,
                "reserve_percentage": 10,
            })
        [message] = logs.output
        self.assertIn("female_headed_percentage", message)
        self.assertIn("reserve_percentage", message)
        self.assertNotIn("youth_headed_percentage", message)

    def test_current_config_keys_do_not_warn_on_load(self):
        with self.assertNoLogs("household_validation.apps", level="WARNING"):
            HouseholdValidationConfig._load_config(DEFAULT_CONFIG)

    def test_default_config_exposes_permission_lists(self):
        self.assertEqual(
            DEFAULT_CONFIG["gql_query_household_validation_rule_perms"],
            [str(RIGHT_HOUSEHOLD_VALIDATION_QUERY_EXPORT)],
        )
        self.assertEqual(
            DEFAULT_CONFIG["gql_mutation_generate_household_validation_list_perms"],
            [str(RIGHT_HOUSEHOLD_VALIDATION_QUERY_EXPORT)],
        )
        self.assertEqual(
            DEFAULT_CONFIG["gql_mutation_upload_household_validation_list_perms"],
            [str(RIGHT_HOUSEHOLD_VALIDATION_UPLOAD)],
        )
        self.assertEqual(
            DEFAULT_CONFIG["gql_query_household_validation_history_perms"],
            [str(RIGHT_HOUSEHOLD_VALIDATION_HISTORY)],
        )
        self.assertEqual(
            DEFAULT_CONFIG["gql_query_household_validation_error_report_perms"],
            [str(RIGHT_HOUSEHOLD_VALIDATION_ERROR_REPORT)],
        )
        self.assertEqual(
            DEFAULT_CONFIG["group_search_perms"],
            [str(RIGHT_GROUP_SEARCH)],
        )
        self.assertEqual(
            DEFAULT_CONFIG["group_update_perms"],
            [str(RIGHT_GROUP_UPDATE)],
        )

    def test_default_config_exposes_selection_percentages(self):
        quota_config = DEFAULT_CONFIG["program_eligibility_rules"]["PWP"]["selection_strategy"]
        self.assertEqual(quota_config["female_headed_percentage"], 40)
        self.assertEqual(quota_config["youth_headed_percentage"], 40)
        self.assertEqual(quota_config["reserve_percentage"], 20)

    def test_right_sets_match_default_config_scope(self):
        self.assertEqual(
            HOUSEHOLD_VALIDATION_RIGHTS,
            [
                RIGHT_HOUSEHOLD_VALIDATION_QUERY_EXPORT,
                RIGHT_HOUSEHOLD_VALIDATION_UPLOAD,
                RIGHT_HOUSEHOLD_VALIDATION_HISTORY,
                RIGHT_HOUSEHOLD_VALIDATION_ERROR_REPORT,
            ],
        )
        self.assertIn(RIGHT_GROUP_SEARCH, GROUP_RIGHTS)
        self.assertIn(RIGHT_GROUP_UPDATE, GROUP_RIGHTS)

    def test_district_validation_roles_have_validation_and_group_update_rights(self):
        self.assertEqual(
            DISTRICT_VALIDATION_ROLES,
            [
                ROLE_DISTRICT_ADMINISTRATOR,
                ROLE_DISTRICT_PROGRAM_MANAGER,
                ROLE_DISTRICT_USER,
            ],
        )
        for role_name in DISTRICT_VALIDATION_ROLES:
            role_rights = DISTRICT_VALIDATION_ROLE_RIGHTS[role_name]
            for right in HOUSEHOLD_VALIDATION_RIGHTS:
                self.assertIn(right, role_rights)
            self.assertIn(RIGHT_GROUP_SEARCH, role_rights)
            self.assertIn(RIGHT_GROUP_UPDATE, role_rights)


class ColumnOptionOverridesTest(TestCase):
    """A deployment happy with PWP's built-in rule/columns can still swap
    just a select column's options (e.g. business_type) via
    export_column_options_overrides, without redeclaring program_eligibility_rules
    or program_specific_export_columns at all."""

    def test_apply_overrides_replaces_matching_select_column_options_only(self):
        columns = [
            {"key": "has_business", "type": "select", "options": ["Yes", "No"]},
            {"key": "business_type", "type": "select", "options": ["Crop farming"]},
            {"key": "business_duration", "type": "number", "min": 0},
        ]
        with patch.object(HouseholdValidationConfig, "export_column_options_overrides", {
            "business_type": ["Retail shop", "Transport"],
        }):
            result = apply_column_option_overrides(columns)
        self.assertEqual(result[0], columns[0])
        self.assertEqual(result[1]["options"], ["Retail shop", "Transport"])
        self.assertEqual(result[2], columns[2])

    def test_no_overrides_configured_returns_columns_unchanged(self):
        columns = [{"key": "business_type", "type": "select", "options": ["Crop farming"]}]
        with patch.object(HouseholdValidationConfig, "export_column_options_overrides", {}):
            self.assertEqual(apply_column_option_overrides(columns), columns)
        with patch.object(HouseholdValidationConfig, "export_column_options_overrides", None):
            self.assertEqual(apply_column_option_overrides(columns), columns)

    def test_export_columns_reflect_the_override(self):
        service = EligibleHouseholdSelectionService()
        configured_column = {
            "key": "custom_choice",
            "column_name": "Custom Choice",
            "target_individual_json_ext_key": "custom_choice",
            "type": "select",
            "options": ["Option A"],
            "required": False,
        }
        with (
            patch.object(
                HouseholdValidationConfig,
                "program_specific_export_columns",
                {"PWP": [configured_column]},
            ),
            patch.object(HouseholdValidationConfig, "export_column_options_overrides", {
                "custom_choice": ["Option A", "Option B"],
            }),
        ):
            service._export_columns = service._resolve_export_columns(None)
        custom_choice = next(col for col in service._export_columns if col["key"] == "custom_choice")
        self.assertEqual(custom_choice["options"], ["Option A", "Option B"])

    def test_saved_business_columns_are_exported_from_saved_configuration(self):
        service = EligibleHouseholdSelectionService()
        with patch.object(
            HouseholdValidationConfig,
            "program_specific_export_columns",
            {"PWP": PWP_EXPORT_COLUMNS},
        ):
            columns = service._resolve_export_columns("PWP")

        self.assertEqual(
            [column["key"] for column in columns],
            ["has_business", "business_type", "business_duration"],
        )

    def test_upload_validates_against_the_override_not_the_original_default(self):
        workbook = ValidationUploadParserTest()._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        columns = _all_columns()
        worksheet.cell(2, columns.index(HAS_BUSINESS_COLUMN) + 1, "Yes")
        worksheet.cell(2, columns.index(BUSINESS_TYPE_COLUMN) + 1, "Retail shop")
        worksheet.cell(2, columns.index(BUSINESS_DURATION_COLUMN) + 1, 1)
        content = ValidationUploadParserTest()._workbook_bytes(workbook)
        with (
            patch.object(
                HouseholdValidationConfig,
                "program_specific_export_columns",
                {"PWP": PWP_EXPORT_COLUMNS},
            ),
            patch.object(HouseholdValidationConfig, "export_column_options_overrides", {
                "business_type": ["Retail shop", "Transport"],
            }),
        ):
            parsed = parse_validation_workbook(content)
        self.assertEqual(parsed.errors, [])
        self.assertEqual(parsed.rows[0].business_updates["type_of_business"], "Retail shop")
        # The pre-override default option is no longer accepted once overridden.
        worksheet.cell(2, columns.index(BUSINESS_TYPE_COLUMN) + 1, "Crop farming")
        content = ValidationUploadParserTest()._workbook_bytes(workbook)
        with (
            patch.object(
                HouseholdValidationConfig,
                "program_specific_export_columns",
                {"PWP": PWP_EXPORT_COLUMNS},
            ),
            patch.object(HouseholdValidationConfig, "export_column_options_overrides", {
                "business_type": ["Retail shop", "Transport"],
            }),
        ):
            parsed = parse_validation_workbook(content)
        self.assertIn("Row 2: Type of Business is not a valid option", parsed.errors)


class LegacyBusinessColumnsTestMixin:
    def setUp(self):
        super().setUp()
        for field, value in (
            ("program_specific_export_columns", {"PWP": PWP_EXPORT_COLUMNS}),
            ("export_column_options_overrides", {}),
        ):
            patcher = patch.object(HouseholdValidationConfig, field, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class RejectedBatchRowsQueryTest(TestCase):
    @patch("household_validation.schema.HouseholdValidationBatchRow.objects.filter")
    def test_rejected_rows_use_upload_permission_without_changing_history_query(
        self,
        filter_mock,
    ):
        user = MagicMock()
        info = MagicMock()
        info.context.user = user
        rejected_row = MagicMock()
        rejected_row.json_ext = {"error_code": "VALIDATION_ERROR"}
        rejected_row.raw_row = {
            "form_number": "FORM-001",
            "group_uuid": "group-1",
        }
        rejected_row.group_id = "group-1"
        rejected_row.row_number = 2
        rejected_row.error_message = (
            "Row 2: Please fill in a valid national_id for the selected primary worker"
        )
        upload_attempt_id = "01a03ab4-c5ac-7b78-a485-f321e7d092f8"
        filter_mock.return_value.filter.return_value.order_by.return_value = [rejected_row]

        with patch.object(Query, "_check_permissions") as check_permissions_mock:
            result = Query.resolve_household_validation_rejected_batch_rows(
                None,
                info,
                batch_id="01a03aae-4896-7f00-9357-78f69fb8e6ca",
                upload_attempt_id=upload_attempt_id,
            )

        check_permissions_mock.assert_called_once_with(
            user,
            HouseholdValidationConfig.gql_mutation_upload_household_validation_list_perms,
        )
        filter_mock.assert_called_once_with(
            batch_id="01a03aae-4896-7f00-9357-78f69fb8e6ca",
            upload_attempt_id=upload_attempt_id,
            is_deleted=False,
        )
        filter_mock.return_value.filter.assert_called_once()
        filter_mock.return_value.filter.return_value.order_by.assert_called_once_with("row_number")
        self.assertEqual(result.rows, [rejected_row])
        self.assertEqual(result.count, 1)
        self.assertEqual(
            result.file_name,
            (
                "rejected_households_01a03aae-4896-7f00-9357-78f69fb8e6ca_"
                "01a03ab4-c5ac-7b78-a485-f321e7d092f8.xlsx"
            ),
        )
        workbook = load_workbook(BytesIO(base64.b64decode(result.file_base64)))
        self.assertEqual(workbook.active.title, "Rejected Households")
        self.assertEqual(workbook.active.max_row, 2)
        self.assertEqual(
            workbook.active.cell(2, 4).value,
            rejected_row.error_message,
        )


class RejectedHouseholdsWorkbookTest(TestCase):
    def test_contains_upload_rows_with_a_validation_issue(self):
        rejection_message = (
            "household has more than one primary worker"
        )
        rows = [
            SimpleNamespace(
                row_number=4,
                group_id="group-1",
                raw_row={"form_number": "FORM-001", "member_name": "Member One"},
                json_ext={"error_code": "MULTIPLE_PRIMARY_WORKERS"},
                error_message=rejection_message,
            ),
            SimpleNamespace(
                row_number=5,
                group_id="group-1",
                raw_row={"form_number": "FORM-001", "member_name": "Member Two"},
                json_ext={"error_code": "MULTIPLE_PRIMARY_WORKERS"},
                error_message=rejection_message,
            ),
            SimpleNamespace(
                row_number=6,
                group_id="group-2",
                raw_row={"form_number": "FORM-002", "member_name": "Other Error"},
                json_ext={"error_code": "MEMBER_NOT_FOUND"},
                error_message="Member was not found",
            ),
            SimpleNamespace(
                row_number=7,
                group_id="group-3",
                raw_row={"form_number": "FORM-003", "member_name": "Not Verified"},
                json_ext={"household_status": "NOT_VERIFIED"},
                error_message=None,
            ),
        ]

        report, rejected_row_count = build_rejected_households_workbook_bytes(rows)
        workbook = load_workbook(BytesIO(report))
        worksheet = workbook["Rejected Households"]
        values = list(worksheet.values)

        self.assertEqual(rejected_row_count, 3)
        self.assertEqual(worksheet.max_row, 4)
        self.assertIn("rejection_reason", values[0])
        self.assertEqual(values[1][0], "FORM-001")
        self.assertEqual(values[1][1], "group-1")
        self.assertEqual(values[1][2], "4, 5")
        self.assertIn("FORM-002", str(values))
        self.assertIn("FORM-003", str(values))
        self.assertIn("household has no primary worker selected", str(values))


class UploadErrorWorkbookTest(TestCase):
    def test_combines_validation_errors_and_all_rows_for_affected_households(self):
        validation_rows = [
            SimpleNamespace(
                row_number=2,
                group_id="validation-group",
                raw_row={
                    "form_number": "FORM-000",
                    "group_uuid": "validation-group",
                },
                json_ext={},
                error_message="National ID is invalid.",
            ),
        ]
        uploaded_rows = [
            SimpleNamespace(
                row_number=4,
                primary_worker=False,
                values={
                    "form_number": "FORM-001",
                    "group_uuid": "group-1",
                    "member_name": "Mary Member",
                    "relationship": "SPOUSE",
                    "national_id": "NID-001",
                    "kyc_account_number": "12345",
                    "kyc_account_name": "Mary Member",
                    "kyc_bank": "Airtel Money",
                },
            ),
            SimpleNamespace(
                row_number=5,
                primary_worker=True,
                values={
                    "form_number": "FORM-001",
                    "group_uuid": "group-1",
                    "member_name": "Primary Member",
                    "relationship": "HEAD",
                    "national_id": "NID-002",
                    "kyc_account_number": "67890",
                    "kyc_account_name": "Primary Member",
                    "kyc_bank": "Airtel Money",
                },
            ),
            SimpleNamespace(
                row_number=6,
                primary_worker=True,
                values={
                    "form_number": "FORM-002",
                    "group_uuid": "group-2",
                    "member_name": "Other Household",
                },
            ),
        ]
        warning = "KYC details were entered on a non-primary household member."

        report = build_upload_error_workbook_bytes(
            validation_rows,
            uploaded_rows,
            {"group-1": [warning]},
            ["Missing required columns: member_uuid"],
        )
        worksheet = load_workbook(BytesIO(report), data_only=True)["Errors"]

        self.assertEqual(worksheet.max_row, 5)
        self.assertEqual(worksheet.cell(2, 1).value, "FORM-000")
        self.assertEqual(worksheet.cell(2, 11).value, "National ID is invalid.")
        self.assertEqual(
            worksheet.cell(3, 11).value,
            "Missing required columns: member_uuid",
        )
        self.assertEqual(worksheet.cell(4, 1).value, "FORM-001")
        self.assertEqual(worksheet.cell(4, 4).value, "Mary Member")
        self.assertEqual(worksheet.cell(4, 11).value, warning)
        self.assertEqual(worksheet.cell(5, 4).value, "Primary Member")
        self.assertNotIn("FORM-002", [row[0] for row in worksheet.iter_rows(
            min_row=2, max_col=1, values_only=True,
        )])


class ErrorReportMutationTest(TestCase):
    def test_merges_kyc_errors_and_includes_report_only_with_permission(self):
        batch_id = uuid4()

        def mutate_with_permission(granted):
            user = SimpleNamespace(has_perms=MagicMock(return_value=granted))
            info = SimpleNamespace(context=SimpleNamespace(user=user))
            upload_service = SimpleNamespace(
                upload=MagicMock(return_value={
                    "batch_id": batch_id,
                    "errors": 0,
                    "error_messages": [],
                    "kyc_warnings": ["KYC error"],
                }),
                upload_error_report_bytes=b"workbook",
            )
            with (
                patch.object(GenerateHouseholdValidationListMutation, "_validate_user"),
                patch(
                    "household_validation.gql_mutations.HouseholdValidationUploadService",
                    return_value=upload_service,
                ),
            ):
                return UploadHouseholdValidationListMutation.mutate(
                    None,
                    info,
                    file_base64=base64.b64encode(b"source workbook").decode("ascii"),
                )

        permitted_result = mutate_with_permission(True)
        self.assertEqual(
            permitted_result.error_report_file_name,
            f"household_validation_errors_{batch_id}.xlsx",
        )
        self.assertEqual(permitted_result.errors, 1)
        self.assertEqual(permitted_result.error_messages, ["KYC error"])
        self.assertEqual(
            base64.b64decode(permitted_result.error_report_file_base64),
            b"workbook",
        )

        denied_result = mutate_with_permission(False)
        self.assertEqual(denied_result.errors, 1)
        self.assertEqual(denied_result.error_messages, ["KYC error"])
        self.assertIsNone(denied_result.error_report_file_name)
        self.assertIsNone(denied_result.error_report_file_base64)


def _dob_for_age(age):
    today = date.today()
    return date(today.year - age, today.month, today.day)


def _member(
    member_id,
    gender="Male",
    age=40,
    fit_for_work=True,
    role=None,
    recipient_type=None,
    data_source=None,
    json_ext=None,
):
    return EligibleMember(
        id=member_id,
        gender=gender,
        dob=_dob_for_age(age),
        fit_for_work=fit_for_work,
        role=role,
        recipient_type=recipient_type,
        data_source=data_source,
        json_ext=json_ext if json_ext is not None else {},
    )


def _household(
    household_id,
    wealth_quintile,
    head_gender="Male",
    eligible_member_age=40,
    last_verified_date=None,
    eligible_members=None,
    village_id=None,
    village_code=None,
    village_name=None,
    head_age=50,
):
    head = _member(
        f"{household_id}-head",
        gender=head_gender,
        age=head_age,
        role="HEAD",
    )
    if eligible_members is None:
        eligible_members = [
            _member(
                f"{household_id}-worker",
                gender="Male",
                age=eligible_member_age,
            )
        ]
    return EligibleHousehold(
        id=household_id,
        code=str(household_id),
        wealth_quintile=wealth_quintile,
        last_verified_date=last_verified_date,
        head=head,
        eligible_members=eligible_members,
        village_id=village_id,
        village_code=village_code,
        village_name=village_name,
    )


class HouseholdSelectionTest(TestCase):
    def test_select_households_allocates_target_proportionally_by_village(self):
        households = (
            [
                _household(f"a-{index}", "Poorest", village_code="A", village_name="Village A")
                for index in range(30)
            ]
            + [
                _household(f"b-{index}", "Poorest", village_code="B", village_name="Village B")
                for index in range(15)
            ]
            + [
                _household(f"c-{index}", "Poorest", village_code="C", village_name="Village C")
                for index in range(10)
            ]
        )

        result, summary = select_households(
            households,
            target_count=20,
            allocate_by_village=True,
            rule={"selection_strategy": {}},
        )

        selected_by_village = {
            code: len([
                row
                for row in result.main
                if row.household.village_code == code
            ])
            for code in ("A", "B", "C")
        }
        self.assertEqual(selected_by_village, {"A": 11, "B": 5, "C": 4})
        self.assertEqual(summary["selected_households"], 20)
        self.assertEqual(
            {
                row["village_code"]: row["allocated_households"]
                for row in summary["village_breakdown"]
            },
            {"A": 11, "B": 5, "C": 4},
        )

    def test_village_allocation_guarantees_one_household_when_target_allows(self):
        households = (
            [
                _household(f"a-{index}", "Poorest", village_code="A")
                for index in range(98)
            ]
            + [_household("b-1", "Poorest", village_code="B")]
            + [_household("c-1", "Poorest", village_code="C")]
        )

        result, _ = select_households(
            households,
            target_count=3,
            allocate_by_village=True,
            rule={"selection_strategy": {}},
        )

        self.assertEqual(
            {row.household.village_code for row in result.main},
            {"A", "B", "C"},
        )

    def test_allocate_by_village_config_can_disable_village_allocation(self):
        households = (
            [
                _household(f"a-{index}", "Poorest", village_code="A")
                for index in range(98)
            ]
            + [_household("b-1", "Poorest", village_code="B")]
            + [_household("c-1", "Poorest", village_code="C")]
        )

        result, _ = select_households(
            households,
            target_count=3,
            allocate_by_village=True,
            rule={"selection_strategy": {"allocate_by_village": False}},
        )

        # With village allocation disabled via config, the request-level
        # allocate_by_village=True is overridden: selection falls back to
        # the flat, wealth-ranked quota algorithm, so village B/C no longer
        # get a guaranteed slot.
        self.assertEqual(
            {row.household.village_code for row in result.main},
            {"A"},
        )

    def test_village_reserve_is_proportional_and_excludes_main_households(self):
        households = [
            _household(
                f"{code}-{index}",
                "Poorest",
                village_code=code,
            )
            for code in ("A", "B")
            for index in range(10)
        ]

        result, summary = select_households(
            households,
            target_count=10,
            allocate_by_village=True,
            rule={"selection_strategy": {"reserve_percentage": 20}},
        )

        self.assertEqual(
            {
                code: len([
                    row
                    for row in result.main
                    if row.household.village_code == code
                ])
                for code in ("A", "B")
            },
            {"A": 5, "B": 5},
        )
        self.assertEqual(
            {
                code: len([
                    row
                    for row in result.reserve
                    if row.household.village_code == code
                ])
                for code in ("A", "B")
            },
            {"A": 1, "B": 1},
        )
        self.assertFalse(
            {row.household.id for row in result.main}
            & {row.household.id for row in result.reserve}
        )
        self.assertEqual(summary["reserve_households"], 2)

    def test_select_households_applies_quota_categories(self):
        households = [
            _household("female", "Poorest", head_gender="Female"),
            _household("youth", "Poorest", eligible_member_age=25, head_age=25),
            _household("other", "Poorest"),
        ]

        result, _ = select_households(
            households,
            target_count=3,
            rule={"selection_strategy": {}},
        )

        self.assertEqual([row.row_type for row in result.main], [ROW_TYPE_MAIN] * 3)
        self.assertEqual(
            [row.category for row in result.main],
            [CATEGORY_FEMALE_HEADED, CATEGORY_YOUTH, CATEGORY_OTHER],
        )

    def test_select_households_prioritizes_poorest_within_category(self):
        households = [
            _household("female-richer", "Richer", head_gender="Female"),
            _household("female-poorest", "Poorest", head_gender="Female"),
            _household("youth", "Poorest", eligible_member_age=20, head_age=20),
        ]

        result, _ = select_households(
            households,
            target_count=1,
            rule={"selection_strategy": {}},
        )

        self.assertEqual(result.main[0].household.id, "female-poorest")

    def test_select_households_defaults_target_to_all_eligible_and_caps_reserve(self):
        households = [
            _household("female", "Poorest", head_gender="Female"),
            _household("youth", "Poorer", eligible_member_age=20, head_age=20),
        ]

        result, _ = select_households(households, rule={"selection_strategy": {}})

        self.assertEqual(len(result.main), 2)
        self.assertEqual(result.reserve, [])

    def test_select_households_adds_reserve_from_remaining_households(self):
        households = [
            _household("female", "Poorest", head_gender="Female"),
            _household("youth", "Poorer", eligible_member_age=20, head_age=20),
            _household("other", "Middle"),
        ]

        result, summary = select_households(
            households,
            target_count=2,
            rule={"selection_strategy": {"reserve_percentage": 50}},
        )

        self.assertEqual(len(result.main), 2)
        self.assertEqual(len(result.reserve), 1)
        self.assertEqual(result.reserve[0].row_type, ROW_TYPE_RESERVE)
        self.assertEqual(result.reserve[0].household.id, "other")
        self.assertEqual(summary["selected_households"], 2)
        self.assertEqual(summary["selected_individuals"], 2)
        self.assertEqual(summary["reserve_households"], 1)

    def test_select_households_adds_default_twenty_percent_reserve(self):
        households = [
            _household(index, "Poorest")
            for index in range(1, 21)
        ]

        result, _ = select_households(
            households,
            target_count=10,
            rule={"selection_strategy": {}},
        )

        self.assertEqual(len(result.main), 10)
        self.assertEqual(len(result.reserve), 2)
        self.assertEqual(result.reserve[0].row_type, ROW_TYPE_RESERVE)

    def test_reserve_capacity_uses_actual_main_selection_count(self):
        households = [
            _household(f"household-{index}", "Poorest")
            for index in range(3)
        ]
        selected_main = [
            SelectedHousehold(
                household=household,
                category=CATEGORY_OTHER,
                row_type=ROW_TYPE_MAIN,
            )
            for household in households[:2]
        ]
        category_counts = {
            CATEGORY_FEMALE_HEADED: 0,
            CATEGORY_YOUTH: 0,
            CATEGORY_OTHER: 2,
        }
        household_categories = {
            household.id: CATEGORY_OTHER for household in households
        }

        with patch(
            "household_validation.selection._select_main_households",
            return_value=(
                selected_main,
                {household.id for household in households[:2]},
                category_counts,
                sum(
                    len(household.eligible_members)
                    for household in households[:2]
                ),
                household_categories,
            ),
        ):
            result, summary = select_households(
                households,
                target_count=3,
                rule={"selection_strategy": {"reserve_percentage": 100}},
            )

        self.assertEqual(
            [row.household.id for row in result.reserve],
            [households[2].id],
        )
        self.assertEqual(summary["reserve_households"], 1)

    def test_select_households_excludes_recently_verified_households(self):
        households = [
            _household(
                "recent",
                "Poorest",
                last_verified_date=date(2026, 7, 2),
            ),
            _household(
                "old",
                "Poorer",
                last_verified_date=date(2026, 6, 1),
            ),
        ]

        result, _ = select_households(
            households,
            exclude_verified_after=date(2026, 6, 30),
        )

        self.assertEqual([row.household.id for row in result.main], ["old"])

    def test_select_households_ignores_households_without_eligible_members(self):
        households = [
            EligibleHousehold(
                id="no-workers",
                code="no-workers",
                wealth_quintile="Poorest",
                eligible_members=[],
            ),
            _household("worker", "Poorer"),
        ]

        result, _ = select_households(households)

        self.assertEqual([row.household.id for row in result.main], ["worker"])

    def test_select_households_backfills_quota_shortage_from_other_categories(self):
        households = [
            _household("female", "Poorest", head_gender="Female"),
            _household("other-1", "Poorer"),
            _household("other-2", "Middle"),
        ]

        result, summary = select_households(
            households,
            target_count=3,
            rule={"selection_strategy": {}},
        )

        self.assertEqual(len(result.main), 3)
        self.assertEqual(
            [row.household.id for row in result.main],
            ["female", "other-1", "other-2"],
        )
        # "other-2" is only picked up by the backfill loop (there's no youth
        # household to fill that quota slot), so the summary counts must
        # reflect it too, not just the households chosen during quota-fill.
        self.assertEqual(summary["selected_households"], 3)
        self.assertEqual(summary["selected_female_headed_households"], 1)
        self.assertEqual(summary["selected_youth_households"], 0)
        self.assertEqual(summary["selected_other_households"], 2)

    def test_selection_result_expands_selected_households_to_member_rows(self):
        households = [
            _household(
                "household",
                "Poorest",
                eligible_members=[
                    _member("worker-1", age=24),
                    _member("worker-2", age=45),
                ],
            )
        ]

        result, _ = select_households(households)

        self.assertEqual(len(result.member_rows), 2)
        self.assertEqual(
            [row.member.id for row in result.member_rows],
            ["worker-1", "worker-2"],
        )
        self.assertEqual(
            {row.household.id for row in result.member_rows},
            {"household"},
        )

    def test_select_households_treats_ages_18_to_35_as_youth(self):
        households = [
            _household("age-18", "Poorest", eligible_member_age=18, head_age=18),
            _household("age-35", "Poorest", eligible_member_age=35, head_age=35),
            _household("age-36", "Poorest", eligible_member_age=36, head_age=36),
        ]

        result, _ = select_households(
            households,
            target_count=3,
            rule={"selection_strategy": {}},
        )

        categories = {
            row.household.id: row.category
            for row in result.main
        }
        self.assertEqual(categories["age-18"], CATEGORY_YOUTH)
        self.assertEqual(categories["age-35"], CATEGORY_YOUTH)
        self.assertEqual(categories["age-36"], CATEGORY_OTHER)

    def test_youth_category_uses_the_head_age_rather_than_the_eligible_workers_age(self):
        households = [
            _household("young-worker", "Poorest", head_age=50, eligible_member_age=25),
            _household("young-head", "Poorest", head_age=25, eligible_member_age=50),
        ]
        result, _ = select_households(households, target_count=2, rule={"selection_strategy": {}})
        categories = {row.household.id: row.category for row in result.main}
        self.assertEqual(categories["young-worker"], CATEGORY_OTHER)
        self.assertEqual(categories["young-head"], CATEGORY_YOUTH)

    def test_is_truthy_accepts_ubr_boolean_shapes(self):
        for value in (True, 1, "1", "true", "TRUE", "yes", "Y"):
            self.assertTrue(is_truthy(value))
        for value in (False, 0, "0", "false", "no", None, ""):
            self.assertFalse(is_truthy(value))

    def test_select_households_uses_configured_percentages(self):
        households = [
            _household("female", "Poorest", head_gender="Female"),
            _household("youth", "Poorest", eligible_member_age=25, head_age=25),
            _household("other", "Poorest"),
        ]

        result, _ = select_households(
            households,
            target_count=2,
            rule={"selection_strategy": {"female_headed_percentage": 0, "youth_headed_percentage": 100}},
        )

        self.assertEqual(
            [row.category for row in result.main],
            [CATEGORY_YOUTH, CATEGORY_FEMALE_HEADED],
        )

    def test_other_quota_absorbs_the_remainder_when_configured_percentages_total_below_100(self):
        households = (
            [_household(f"female-{i}", "Poorest", head_gender="Female") for i in range(5)]
            + [_household(f"youth-{i}", "Poorest", eligible_member_age=25, head_age=25) for i in range(5)]
            + [_household(f"other-{i}", "Poorest") for i in range(5)]
        )

        result, summary = select_households(
            households,
            target_count=10,
            rule={"selection_strategy": {"female_headed_percentage": 30, "youth_headed_percentage": 30}},
        )

        self.assertEqual(len(result.main), 10)
        self.assertEqual(summary["selected_female_headed_households"], 3)
        self.assertEqual(summary["selected_youth_households"], 3)
        self.assertEqual(summary["selected_other_households"], 4)

    def test_female_and_youth_quotas_are_normalized_when_configured_percentages_exceed_100(self):
        households = (
            [_household(f"female-{i}", "Poorest", head_gender="Female") for i in range(10)]
            + [_household(f"youth-{i}", "Poorest", eligible_member_age=25, head_age=25) for i in range(10)]
        )

        result, summary = select_households(
            households,
            target_count=10,
            rule={"selection_strategy": {"female_headed_percentage": 70, "youth_headed_percentage": 60}},
        )

        self.assertEqual(len(result.main), 10)
        self.assertEqual(summary["selected_other_households"], 0)
        self.assertEqual(
            summary["selected_female_headed_households"] + summary["selected_youth_households"],
            10,
        )


class EligibleMemberIsEligibleTest(TestCase):
    def test_no_rule_falls_back_to_fit_for_work(self):
        self.assertTrue(_member("m1", fit_for_work=True).is_eligible(None))
        self.assertFalse(_member("m1", fit_for_work=False).is_eligible(None))
        self.assertTrue(_member("m1", fit_for_work=True).is_eligible({}))

    def test_requires_data_source_matches_case_insensitively(self):
        member = _member("m1", data_source="pwp")
        self.assertTrue(member.is_eligible({"requires_data_source": "PWP"}))
        self.assertFalse(member.is_eligible({"requires_data_source": "SCTP"}))

    def test_requires_data_source_fails_when_member_has_none(self):
        member = _member("m1", data_source=None)
        self.assertFalse(member.is_eligible({"requires_data_source": "PWP"}))

    def test_requires_recipient_type_matches_case_insensitively(self):
        member = _member("m1", recipient_type="primary")
        self.assertTrue(member.is_eligible({"requires_recipient_type": "PRIMARY"}))
        self.assertFalse(member.is_eligible({"requires_recipient_type": "SECONDARY"}))

    def test_member_flag_requires_truthy_json_ext_value(self):
        rule = {"member_flag": "business_experience"}
        eligible = _member("m1", json_ext={"business_experience": True})
        ineligible = _member("m2", json_ext={"business_experience": False})
        missing = _member("m3", json_ext={})
        self.assertTrue(eligible.is_eligible(rule))
        self.assertFalse(ineligible.is_eligible(rule))
        self.assertFalse(missing.is_eligible(rule))

    def test_age_bounds_are_inclusive(self):
        rule = {"member_min_age": 18, "member_max_age": 60}
        self.assertTrue(_member("m1", age=18).is_eligible(rule))
        self.assertTrue(_member("m2", age=60).is_eligible(rule))
        self.assertFalse(_member("m3", age=17).is_eligible(rule))
        self.assertFalse(_member("m4", age=61).is_eligible(rule))

    def test_age_bounds_exclude_members_with_no_dob(self):
        member = replace(_member("m1", age=30), dob=None)
        self.assertFalse(member.is_eligible({"member_min_age": 18}))

    def test_rmep_like_rule_requires_data_source_but_not_business_experience(self):
        rule = {"requires_data_source": "PWP", "priority_flag": "business_experience"}
        without_business = _member("m1", data_source="PWP", json_ext={"business_experience": False})
        self.assertTrue(without_business.is_eligible(rule))
        wrong_source = _member("m2", data_source="SCTP", json_ext={"business_experience": True})
        self.assertFalse(wrong_source.is_eligible(rule))

    def test_upg_like_rule_requires_data_source_fit_for_work_and_age_range(self):
        rule = {
            "requires_data_source": "SCTP",
            "member_flag": "fit_for_work",
            "member_min_age": 18,
            "member_max_age": 60,
        }
        eligible = _member("m1", age=30, data_source="SCTP", json_ext={"fit_for_work": True})
        self.assertTrue(eligible.is_eligible(rule))
        too_young = _member("m2", age=17, data_source="SCTP", json_ext={"fit_for_work": True})
        self.assertFalse(too_young.is_eligible(rule))
        not_fit = _member("m3", age=30, data_source="SCTP", json_ext={"fit_for_work": False})
        self.assertFalse(not_fit.is_eligible(rule))


class ResolveEligibilityRuleTest(TestCase):
    def test_no_benefit_plan_code_resolves_to_pwp(self):
        service = EligibleHouseholdSelectionService()
        rule = service._resolve_eligibility_rule(None)
        self.assertEqual(rule, DEFAULT_CONFIG["program_eligibility_rules"]["PWP"])
        self.assertIn("selection_strategy", rule)

    def test_unmatched_benefit_plan_code_raises(self):
        # A non-empty code that matches nothing is a caller error and should raise,
        # because it indicates a misconfiguration or a bug in the caller's code.
        service = EligibleHouseholdSelectionService()
        with self.assertRaises(ValidationError):
            service._resolve_eligibility_rule("SOME_OTHER_PROGRAM")

    def test_matched_benefit_plan_code_is_case_insensitive(self):
        service = EligibleHouseholdSelectionService()
        expected = PROGRAM_ELIGIBILITY_RULE
        with patch.object(HouseholdValidationConfig, "program_eligibility_rules", {
            "PWP": DEFAULT_CONFIG["program_eligibility_rules"]["PWP"],
            "RMEP": PROGRAM_ELIGIBILITY_RULE,
        }):
            self.assertEqual(service._resolve_eligibility_rule("RMEP"), expected)
            self.assertEqual(service._resolve_eligibility_rule("rmep"), expected)
            self.assertEqual(service._resolve_eligibility_rule("Rmep"), expected)

    def test_missing_program_eligibility_rules_config_still_falls_back_to_pwp(self):
        # Even a completely missing (not just PWP-less) program_eligibility_rules
        # config must not silently resolve to an empty {} rule -- that would make
        # select_households run the "simple" algorithm instead of PWP's, for
        # every request that never sends a benefitPlanCode.
        service = EligibleHouseholdSelectionService()
        with patch.object(HouseholdValidationConfig, "program_eligibility_rules", None):
            self.assertEqual(
                service._resolve_eligibility_rule(None),
                DEFAULT_CONFIG["program_eligibility_rules"]["PWP"],
            )
            with self.assertRaises(ValidationError):
                service._resolve_eligibility_rule("RMEP")

    def test_pwp_less_override_still_falls_back_to_pwp(self):
        # A deployment's ModuleConfiguration override of program_eligibility_rules
        # replaces the whole dict (it isn't deep-merged with the default), so an
        # override that only configures RMEP/UPG and forgets "PWP" must still
        # resolve to a working PWP rule when benefitPlanCode is empty.
        service = EligibleHouseholdSelectionService()
        override = {"RMEP": PROGRAM_ELIGIBILITY_RULE}
        with patch.object(HouseholdValidationConfig, "program_eligibility_rules", override):
            self.assertEqual(
                service._resolve_eligibility_rule(None),
                DEFAULT_CONFIG["program_eligibility_rules"]["PWP"],
            )
            self.assertEqual(
                service._resolve_eligibility_rule("RMEP"),
                override["RMEP"],
            )
            with self.assertRaises(ValidationError):
                service._resolve_eligibility_rule("UPG")


class HouseholdValidationPreviewServiceTest(TestCase):
    def test_generate_and_preview_share_selection_result(self):
        service = _FakeSelectionService(
            [
                _fake_group("group-1", "HH-001", "Female", 30, "Poorest"),
                _fake_group("group-2", "HH-002", "Male", 22, "Poorer"),
                _fake_group("group-3", "HH-003", "Male", 45, "Middle"),
            ]
        )

        filters = {
            "target_count": 2,
        }
        _, summary = service.generate(**filters)
        preview_rows = service.preview(**filters)

        self.assertEqual(summary["total_households"], 3)
        self.assertEqual(summary["total_individuals"], 3)
        self.assertEqual(summary["eligible_households"], 3)
        self.assertEqual(summary["selected_households"], 2)
        self.assertEqual(summary["selected_individuals"], 2)
        self.assertEqual(summary["reserve_households"], 1)
        self.assertEqual(len(preview_rows), 3)
        self.assertEqual(
            len([row for row in preview_rows if row.row_type == ROW_TYPE_MAIN]),
            summary["selected_individuals"],
        )

    def test_generate_totals_cover_full_catchment_before_optional_filters(self):
        catchment_groups = [
            _fake_group("group-1", "HH-001", "Female", 30, "Poorest"),
            _fake_group("group-2", "HH-002", "Male", 22, "Poorer"),
        ]
        service = _FakeSelectionService(catchment_groups)
        filtered_queryset = _FakeQuerySet([catchment_groups[0]])

        with (
            patch.object(
                service,
                "_apply_micro_catchment_scope",
                return_value=_FakeQuerySet(catchment_groups),
            ) as catchment_scope_mock,
            patch.object(
                service,
                "_apply_location_filters",
                return_value=filtered_queryset,
            ),
        ):
            _, summary = service.generate(
                catchment_code="MC01",
                village_codes=["V01"],
                target_count=1,
            )

        catchment_scope_mock.assert_called_once()
        self.assertEqual(summary["total_households"], 2)
        self.assertEqual(summary["total_individuals"], 2)
        self.assertEqual(summary["eligible_households"], 1)
        self.assertEqual(summary["selected_households"], 1)

    def test_preview_rows_include_location_and_validation_fields(self):
        service = _FakeSelectionService(
            [
                _fake_group(
                    "group-1",
                    "HH-001",
                    "Female",
                    30,
                    "Poorest",
                    validation_status="VERIFIED",
                )
            ]
        )

        row = service.preview(target_count=1)[0]

        self.assertEqual(row.group_uuid, "group-1")
        self.assertEqual(row.group_code, "HH-001")
        self.assertEqual(row.head_name, "Head Person")
        self.assertEqual(row.individual_first_name, "Head")
        self.assertEqual(row.region, "Region")
        self.assertEqual(row.district, "District")
        self.assertEqual(row.municipality, "Traditional Authority")
        self.assertEqual(row.village, "Village")
        self.assertEqual(row.wealth_quintile, "Poorest")
        self.assertEqual(row.validation_status, "VERIFIED")


class ProgramBasedGenerationIntegrationTest(TestCase):
    """End-to-end coverage through EligibleHouseholdSelectionService.generate,
    exercising _resolve_eligibility_rule, EligibleMember.is_eligible, and
    select_households together — including the no-benefitPlanCode path, which
    is the actual backward-compatibility guarantee for existing PWP
    deployments."""

    def setUp(self):
        patcher = patch.object(HouseholdValidationConfig, "program_eligibility_rules", {
            "PWP": DEFAULT_CONFIG["program_eligibility_rules"]["PWP"],
            "RMEP": PROGRAM_ELIGIBILITY_RULE,
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_benefit_plan_code_runs_the_quota_algorithm(self):
        groups = [
            _fake_group("g-female", "HH-F", "Female", 30, "Poorest"),
            _fake_group("g-youth", "HH-Y", "Male", 22, "Poorer"),
            _fake_group("g-other", "HH-O", "Male", 45, "Middle"),
            _fake_group(
                "g-not-fit",
                "HH-N",
                "Male",
                40,
                "Poorest",
                individual_json_ext={"fit_for_work": False},
            ),
        ]
        service = _FakeSelectionService(groups)

        selection_result, summary = service.generate(target_count=2)

        # The not-fit-for-work household has no eligible members at all under
        # the default (no benefitPlanCode) rule, so it's dropped entirely —
        # this is the actual backward-compatibility guarantee: unchanged
        # fit-for-work-only eligibility, running through the quota/reserve
        # algorithm exactly as before this change.
        self.assertEqual(summary["eligible_households"], 3)
        self.assertNotIn(
            "g-not-fit",
            {row.household.id for row in selection_result.selected},
        )
        self.assertEqual(summary["selected_households"], 2)
        self.assertEqual(summary["reserve_households"], 1)
        self.assertEqual(
            {row.household.id for row in selection_result.reserve},
            {"g-other"},
        )
        # Demographic categorization only happens under the quota algorithm.
        self.assertEqual(summary["selected_female_headed_households"], 1)
        self.assertEqual(summary["selected_youth_households"], 1)

    def test_benefit_plan_code_runs_the_simple_algorithm_with_hard_filters_and_priority(self):
        # Exercises every field PROGRAM_ELIGIBILITY_RULE sets at once: wrong
        # data_source, missing member_flag, and out-of-range age each
        # independently exclude a household (hard filters); among the
        # remaining eligible households, priority_flag ranks first.
        groups = [
            _fake_group(
                "g-priority", "HH-P", "Male", 30, "Poorest",
                individual_json_ext={
                    "data_source": "PWP", "fit_for_work": True, "business_experience": True,
                },
            ),
            _fake_group(
                "g-eligible", "HH-E", "Male", 30, "Poorest",
                individual_json_ext={
                    "data_source": "PWP", "fit_for_work": True, "business_experience": False,
                },
            ),
            _fake_group(
                "g-wrong-source", "HH-WS", "Male", 30, "Poorest",
                individual_json_ext={"data_source": "SCTP", "fit_for_work": True},
            ),
            _fake_group(
                "g-not-fit", "HH-NF", "Male", 30, "Poorest",
                individual_json_ext={"data_source": "PWP", "fit_for_work": False},
            ),
            _fake_group(
                "g-too-old", "HH-TO", "Male", 65, "Poorest",
                individual_json_ext={"data_source": "PWP", "fit_for_work": True},
            ),
        ]
        service = _FakeSelectionService(groups)

        selection_result, summary = service.generate(
            target_count=10,
            benefit_plan_code="RMEP",
        )

        selected_ids = [row.household.id for row in selection_result.main]
        self.assertEqual(set(selected_ids), {"g-priority", "g-eligible"})
        # Business-experienced (priority_flag) household ranked first.
        self.assertEqual(selected_ids[0], "g-priority")
        # No reserve list and no demographic categorization under this strategy.
        self.assertEqual(selection_result.reserve, [])
        self.assertEqual(summary["reserve_households"], 0)
        self.assertEqual(summary["selected_female_headed_households"], 0)


class PrimaryWorkerSelectionTest(TestCase):
    def setUp(self):
        self.rule = {
            "requires_data_source": "PWP",
            "requires_primary_worker": True,
            "priority_flag": "business_experience",
        }
        self.rules = {
            "PWP": DEFAULT_CONFIG["program_eligibility_rules"]["PWP"],
            "RMEP": self.rule,
            "UPG": {"requires_data_source": "SCTP", "member_flag": "fit_for_work"},
        }
        patcher = patch.object(HouseholdValidationConfig, "program_eligibility_rules", self.rules)
        patcher.start()
        self.addCleanup(patcher.stop)

    def member(self, name, membership_json=None, source="pwp", individual_json=None):
        group = _fake_group(
            name, name, "Male", 40, "Middle",
            individual_json_ext={"data_source": source, **(individual_json or {})},
        )
        membership = group.groupindividuals.all()[0]
        membership.json_ext = membership_json
        membership.role = None
        membership.recipient_type = None
        return membership

    def households(self):
        group = _fake_group("household", "HH-001", "Male", 40, "Middle")
        head = self.member("head", {"primary_worker": False}, individual_json={"primary_worker": True})
        head.role = "HEAD"
        recipient = self.member("recipient", {"primary_worker": False})
        recipient.recipient_type = "PRIMARY"
        self.worker = self.member("worker", {"primary_worker": True})
        group.groupindividuals = _FakeRelatedManager([
            head, recipient, self.worker, self.member("missing"),
            self.member("other-source", {"primary_worker": True}, source="sctp"),
        ])
        no_worker = _fake_group("no-worker", "HH-002", "Male", 40, "Middle")
        no_worker.groupindividuals = _FakeRelatedManager([
            self.member("unflagged"), self.member("false", {"primary_worker": False}),
        ])
        return [group, no_worker]

    def test_generation_preview_and_excel_include_only_membership_worker(self):
        service = _FakeSelectionService(self.households())
        result, summary = service.generate(benefit_plan_code="RMEP")
        self.assertEqual([row.member.id for row in result.member_rows], [self.worker.individual_id])
        self.assertEqual(summary["total_households"], 2)
        self.assertEqual(summary["total_individuals"], 7)
        self.assertEqual(summary["eligible_households"], 1)
        self.assertEqual(summary["eligible_individuals"], 1)
        self.assertEqual(summary["selected_households"], 1)
        self.assertEqual(summary["selected_individuals"], 1)
        preview = service.preview(benefit_plan_code="RMEP")
        self.assertEqual([row.individual_uuid for row in preview], [str(self.worker.individual_id)])
        workbook = load_workbook(BytesIO(ExcelValidationListExporter(result, batch_id="batch").export_bytes()))
        sheet = workbook[VALIDATION_LIST_SHEET]
        headers = [cell.value for cell in sheet[1]]
        self.assertEqual(sheet.max_row, 2)
        member_uuid_header = EXCEL_COLUMN_LABELS.get("member_uuid", "member_uuid")
        self.assertEqual(
            sheet.cell(2, headers.index(member_uuid_header) + 1).value,
            str(self.worker.individual_id),
        )

    def test_worker_requirement_does_not_accept_individual_flag_head_or_primary_recipient(self):
        service = _FakeSelectionService(self.households())
        members = [service._build_member(member) for member in service.groups[0].groupindividuals.all()]
        self.assertEqual([member.id for member in members if member.is_eligible(self.rule)],
                         [self.worker.individual_id])

    def test_membership_worker_flag_uses_existing_truthy_normalisation(self):
        service = EligibleHouseholdSelectionService()
        for value in (True, 1, "true", "YES", "1"):
            with self.subTest(value=value):
                member = service._build_member(self.member("worker", {"primary_worker": value}))
                self.assertTrue(member.is_eligible(self.rule))
        for payload in (None, {}, {"primary_worker": None}, {"primary_worker": False},
                        {"primary_worker": 0}, {"primary_worker": "false"}, {"primary_worker": "No"}):
            with self.subTest(payload=payload):
                member = service._build_member(self.member("not-worker", payload))
                self.assertFalse(member.is_eligible(self.rule))

    def test_member_flag_still_reads_individual_json(self):
        service = EligibleHouseholdSelectionService()
        worker = service._build_member(self.member("worker", {"primary_worker": True}))
        self.assertFalse(worker.is_eligible({"member_flag": "primary_worker"}))
        individual_flag = service._build_member(self.member(
            "individual-flag", {}, individual_json={"primary_worker": True},
        ))
        self.assertTrue(individual_flag.is_eligible({"member_flag": "primary_worker"}))
        self.assertFalse(individual_flag.is_eligible(self.rule))

    def test_false_or_omitted_requirement_preserves_existing_rmep_selection(self):
        for rule in ({key: value for key, value in self.rule.items() if key != "requires_primary_worker"},
                     {**self.rule, "requires_primary_worker": False}):
            with self.subTest(rule=rule):
                self.rules["RMEP"] = rule
                result, summary = _FakeSelectionService(self.households()).generate(benefit_plan_code="RMEP")
                self.assertEqual(len(result.member_rows), 6)
                self.assertEqual(summary["selected_households"], 2)

    def test_false_worker_only_rule_preserves_empty_rule_fit_for_work_fallback(self):
        for fit_for_work in (True, False):
            member = EligibleMember(id="member", fit_for_work=fit_for_work)
            self.assertFalse(member.primary_worker)
            self.assertEqual(member.is_eligible({"requires_primary_worker": False}), member.is_eligible({}))

    def test_pwp_default_and_upg_selection_are_unchanged(self):
        service = _FakeSelectionService(self.households())
        result, _ = service.generate()
        self.assertEqual(len(result.member_rows), 7)
        # UPG must still accept an unflagged SCTP member.
        sctp_member = service.groups[0].groupindividuals.all()[-1]
        sctp_member.json_ext = {}
        result, _ = service.generate(benefit_plan_code="UPG")
        self.assertEqual([row.member.id for row in result.member_rows], [sctp_member.individual_id])

    def test_deleted_memberships_and_individuals_are_excluded(self):
        for deleted_field in ("membership", "individual"):
            with self.subTest(deleted_field=deleted_field):
                service = _FakeSelectionService(self.households())
                deleted = self.worker if deleted_field == "membership" else self.worker.individual
                deleted.is_deleted = True
                result, summary = service.generate(benefit_plan_code="RMEP")
                self.assertEqual(result.member_rows, [])
                self.assertEqual(summary["eligible_households"], 0)

    def test_multiple_flagged_members_are_not_silently_replaced_or_dropped(self):
        groups = self.households()
        second = self.member("second-worker", {"primary_worker": True})
        groups[0].groupindividuals.rows.append(second)
        result, summary = _FakeSelectionService(groups).generate(benefit_plan_code="RMEP", target_count=1)
        self.assertEqual({row.member.id for row in result.member_rows},
                         {self.worker.individual_id, second.individual_id})
        self.assertEqual(summary["selected_households"], 1)
        self.assertEqual(summary["selected_individuals"], 2)

    def test_config_accepts_only_json_booleans(self):
        for value in (True, False):
            self.assertEqual(programme_rules({"RMEP": {"requires_primary_worker": value}}),
                             {"RMEP": {"requires_primary_worker": value}})
        for value in (None, 0, 1, "true", "false", "", [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValidationError, "must be a boolean"):
                programme_rules({"RMEP": {"requires_primary_worker": value}})

    def test_invalid_flag_rejected_on_load_before_existing_rules_change(self):
        with self.assertRaises(ValidationError):
            HouseholdValidationConfig._load_config({
                "program_eligibility_rules": {"RMEP": {"requires_primary_worker": "true"}},
            })
        self.assertEqual(HouseholdValidationConfig.program_eligibility_rules, self.rules)

    def test_invalid_flag_rejected_by_save_validator(self):
        from django.apps import apps

        with self.assertRaises(ValidationError) as error:
            apps.get_app_config("household_validation")._validate_module_config(SimpleNamespace(_cfg={
                "program_eligibility_rules": {"RMEP": {"requires_primary_worker": 1}},
            }))
        self.assertIn("config", error.exception.message_dict)

    def test_individual_subject_does_not_silently_ignore_worker_requirement(self):
        with self.assertRaises(ValidationError):
            programme_rules({"RMEP": {"subject": "INDIVIDUAL", "requires_primary_worker": True}})


class HotspotAndMicroCatchmentResolutionTest(TestCase):
    @patch("household_validation.geography.Hotspot.objects.filter")
    def test_resolve_hotspot_filters_by_uuid_code_and_validity(self, filter_mock):
        filter_mock.return_value.first.return_value = "hotspot-instance"
        service = EligibleHouseholdSelectionService()

        result = service._resolve_hotspot("hotspot-uuid", "HS01")

        self.assertEqual(result, "hotspot-instance")
        self.assertEqual(filter_mock.call_args[0][0], Q(uuid="hotspot-uuid") | Q(code="HS01"))
        self.assertEqual(filter_mock.call_args[1], {"validity_to__isnull": True})

    def test_resolve_hotspot_returns_none_without_identifiers(self):
        service = EligibleHouseholdSelectionService()
        self.assertIsNone(service._resolve_hotspot(None, None))

    @patch("household_validation.geography.MicroCatchment.objects.filter")
    def test_resolve_micro_catchment_filters_by_uuid_code_and_validity(self, filter_mock):
        filter_mock.return_value.first.return_value = "catchment-instance"
        service = EligibleHouseholdSelectionService()

        result = service._resolve_micro_catchment("catchment-uuid", "MC01")

        self.assertEqual(result, "catchment-instance")
        self.assertEqual(filter_mock.call_args[0][0], Q(uuid="catchment-uuid") | Q(code="MC01"))
        self.assertEqual(filter_mock.call_args[1], {"validity_to__isnull": True})

    def test_resolve_micro_catchment_returns_none_without_identifiers(self):
        service = EligibleHouseholdSelectionService()
        self.assertIsNone(service._resolve_micro_catchment(None, None))


class LocationFilterHotspotAndCatchmentTest(TestCase):
    def test_scopes_to_hotspot_villages(self):
        service = EligibleHouseholdSelectionService()
        hotspot = SimpleNamespace(
            villages=SimpleNamespace(values_list=lambda *a, **k: ["V01", "V02"]),
        )
        queryset = MagicMock()

        with patch.object(service, "_resolve_hotspot", return_value=hotspot) as resolve_mock:
            result = service._apply_location_filters(queryset, hotspot_code="HS01")

        resolve_mock.assert_called_once_with(None, "HS01")
        queryset.filter.assert_called_once_with(location__code__in=["V01", "V02"])
        self.assertIs(result, queryset.filter.return_value)

    def test_unknown_hotspot_yields_no_households(self):
        service = EligibleHouseholdSelectionService()
        queryset = MagicMock()

        with patch.object(service, "_resolve_hotspot", return_value=None):
            result = service._apply_location_filters(queryset, hotspot_id="missing")

        queryset.none.assert_called_once()
        self.assertIs(result, queryset.none.return_value)

    def test_hotspot_with_no_villages_yields_no_households(self):
        service = EligibleHouseholdSelectionService()
        hotspot = SimpleNamespace(villages=SimpleNamespace(values_list=lambda *a, **k: []))
        queryset = MagicMock()

        with patch.object(service, "_resolve_hotspot", return_value=hotspot):
            result = service._apply_location_filters(queryset, hotspot_code="HS01")

        queryset.none.assert_called_once()
        self.assertIs(result, queryset.none.return_value)

    def test_explicit_village_selection_overrides_hotspot(self):
        service = EligibleHouseholdSelectionService()
        queryset = MagicMock()

        with patch.object(service, "_resolve_hotspot") as resolve_mock:
            service._apply_location_filters(
                queryset,
                village_codes=["V01"],
                hotspot_code="HS01",
            )

        resolve_mock.assert_not_called()

    def test_scopes_to_micro_catchment_hotspot_villages_before_broader_links(self):
        service = EligibleHouseholdSelectionService()
        micro_catchment = SimpleNamespace(
            traditional_authorities=MagicMock(),
            gvhs=MagicMock(),
        )
        queryset = MagicMock()
        hotspot_queryset = MagicMock()
        hotspot_queryset.values_list.return_value.distinct.return_value = ["V01", "V02"]

        with (
            patch.object(service, "_resolve_micro_catchment", return_value=micro_catchment) as resolve_mock,
            patch("household_validation.geography.Hotspot.objects.filter", return_value=hotspot_queryset),
        ):
            result = service._apply_location_filters(queryset, catchment_code="MC01")

        resolve_mock.assert_called_once_with(None, "MC01")
        queryset.filter.assert_called_once_with(Q(location__code__in=["V01", "V02"]))
        micro_catchment.gvhs.filter.assert_not_called()
        micro_catchment.traditional_authorities.filter.assert_not_called()
        self.assertIs(result, queryset.filter.return_value)

    def test_micro_catchment_falls_back_to_active_gvhs_without_villages(self):
        service = EligibleHouseholdSelectionService()
        micro_catchment = SimpleNamespace(
            gvhs=MagicMock(),
            traditional_authorities=MagicMock(),
        )
        hotspot_queryset = MagicMock()
        hotspot_queryset.values_list.return_value.distinct.return_value = []
        micro_catchment.gvhs.filter.return_value.values_list.return_value = ["GVH01"]

        with patch(
            "household_validation.geography.Hotspot.objects.filter",
            return_value=hotspot_queryset,
        ):
            location_filter = service._micro_catchment_location_filter(micro_catchment)

        self.assertEqual(
            location_filter,
            Q(location__code__in=["GVH01"])
            | Q(location__parent__code__in=["GVH01"]),
        )
        micro_catchment.traditional_authorities.filter.assert_not_called()

    def test_unknown_micro_catchment_yields_no_households(self):
        service = EligibleHouseholdSelectionService()
        queryset = MagicMock()

        with patch.object(service, "_resolve_micro_catchment", return_value=None):
            result = service._apply_location_filters(queryset, catchment_id="missing")

        queryset.none.assert_called_once()
        self.assertIs(result, queryset.none.return_value)

    def test_explicit_ta_selection_is_intersected_with_micro_catchment(self):
        service = EligibleHouseholdSelectionService()
        queryset = MagicMock()
        catchment_queryset = MagicMock()
        queryset.filter.return_value = catchment_queryset
        catchment_filter = Q(location__code__in=["V01"])

        with patch.object(
            service,
            "_micro_catchment_location_filter",
            return_value=catchment_filter,
        ):
            with patch.object(service, "_resolve_micro_catchment", return_value=SimpleNamespace()):
                result = service._apply_location_filters(
                    queryset,
                    ta_codes=["TA01"],
                    catchment_code="MC01",
                )

        queryset.filter.assert_called_once_with(catchment_filter)
        catchment_queryset.filter.assert_called_once_with(
            Q(location__code__in=["TA01"])
            | Q(location__parent__code__in=["TA01"])
            | Q(location__parent__parent__code__in=["TA01"])
        )
        self.assertIs(result, catchment_queryset.filter.return_value)


class CatchmentAndHotspotSelectionIntegrationTest(DjangoTestCase):
    """Prove GraphQL generation and preview exclude out-of-scope households."""

    @classmethod
    def setUpTestData(cls):
        cls.audit_user = User.objects.create(username="household-validation-scope-test")
        cls.district = Location.objects.create(
            code="HV-TEST-DISTRICT",
            name="Validation test district",
            type="R",
            audit_user_id=1,
        )
        cls.ta = Location.objects.create(
            code="HV-TEST-TA",
            name="Validation test TA",
            type="D",
            parent=cls.district,
            audit_user_id=1,
        )
        cls.gvh = Location.objects.create(
            code="HV-TEST-GVH",
            name="Validation test GVH",
            type="W",
            parent=cls.ta,
            audit_user_id=1,
        )
        cls.inside_village = Location.objects.create(
            code="HV-TEST-V-IN",
            name="Inside village",
            type="V",
            parent=cls.gvh,
            audit_user_id=1,
        )
        cls.outside_village = Location.objects.create(
            code="HV-TEST-V-OUT",
            name="Outside village",
            type="V",
            parent=cls.gvh,
            audit_user_id=1,
        )
        cls.catchment = MicroCatchment.objects.create(
            code="HV-TEST-MC",
            name="Validation test micro-catchment",
            district=cls.district,
            audit_user_id=1,
        )
        cls.hotspot = Hotspot.objects.create(
            code="HV-TEST-HS",
            name="Validation test hotspot",
            micro_catchment=cls.catchment,
            audit_user_id=1,
        )
        HotspotVillage.objects.create(
            hotspot=cls.hotspot,
            location=cls.inside_village,
            audit_user_id=1,
        )
        cls.inside_group = cls._create_eligible_household(
            "HV-HH-IN",
            cls.inside_village,
        )
        cls.outside_group = cls._create_eligible_household(
            "HV-HH-OUT",
            cls.outside_village,
        )

    @classmethod
    def _create_eligible_household(cls, code, village):
        group = Group(
            code=code,
            location=village,
            json_ext={
                "form_number": f"FORM-{code}",
                "household_wealth_quintile": "Poorest",
            },
        )
        group.save(user=cls.audit_user)
        individual = Individual(
            first_name=code,
            last_name="Worker",
            dob=date(1990, 1, 1),
            location=village,
            json_ext={"fit_for_work": True, "gender": "Male"},
        )
        individual.save(user=cls.audit_user)
        GroupIndividual.objects.bulk_create(
            [
                GroupIndividual(
                    id=uuid4(),
                    group=group,
                    individual=individual,
                    role=GroupIndividual.Role.HEAD,
                    user_created=cls.audit_user,
                    user_updated=cls.audit_user,
                )
            ]
        )
        return group

    def test_micro_catchment_excludes_district_households_from_generation_and_preview_without_ta(self):
        self._assert_generation_and_preview_scope(
            catchment_code=self.catchment.code,
        )

    def test_hotspot_excludes_households_in_other_villages_in_same_district_from_generation_and_preview(self):
        self._assert_generation_and_preview_scope(
            hotspot_code=self.hotspot.code,
        )

    def _assert_generation_and_preview_scope(self, **scope):
        info = SimpleNamespace(context=SimpleNamespace(user=self.audit_user))
        filters = {
            "district_id": self.district.id,
            "target_count": 10,
            **scope,
        }
        with (
            patch.object(
                Group,
                "get_queryset",
                side_effect=lambda queryset, user: queryset,
            ),
            patch.object(
                GenerateHouseholdValidationListMutation,
                "_validate_user",
            ),
            patch.object(Query, "_check_permissions"),
            patch(
                "household_validation.gql_mutations.HouseholdValidationProjectLookupService.list_projects",
                return_value=[],
            ),
            patch.object(
                EligibleHouseholdSelectionService,
                "_project_names",
                return_value=[],
            ),
        ):
            generated = GenerateHouseholdValidationListMutation.mutate(
                None,
                info,
                **filters,
            )
            preview = Query.resolve_household_validation_preview(
                None,
                info,
                **filters,
            )

        self.assertEqual(generated.total_households, 1)
        self.assertEqual(generated.selected_households, 1)
        self.assertEqual(len(generated.village_breakdown), 1)
        self.assertEqual(
            generated.village_breakdown[0]["village_code"],
            self.inside_village.code,
        )
        self.assertEqual(
            generated.village_breakdown[0]["selected_households"],
            1,
        )
        workbook = load_workbook(
            BytesIO(base64.b64decode(generated.file_base64)),
            read_only=True,
        )
        worksheet = workbook[VALIDATION_LIST_SHEET]
        headers = [cell.value for cell in worksheet[1]]
        group_uuid_column = headers.index(EXCEL_COLUMN_LABELS.get("group_uuid", "group_uuid")) + 1
        generated_group_ids = {
            str(row[group_uuid_column - 1].value)
            for row in worksheet.iter_rows(min_row=2)
        }
        self.assertEqual(generated_group_ids, {str(self.inside_group.id)})
        self.assertNotIn(str(self.outside_group.id), generated_group_ids)

        preview_group_codes = {edge.node.group_code for edge in preview.edges}
        self.assertEqual(preview_group_codes, {self.inside_group.code})
        self.assertNotIn(self.outside_group.code, preview_group_codes)


class _FakeSelectionService(EligibleHouseholdSelectionService):
    def __init__(self, groups):
        super().__init__(user=None)
        self.groups = groups

    def _base_queryset(self):
        return _FakeQuerySet(self.groups)

    def _project_names(self, location):
        return []


class _FakeQuerySet:
    def __init__(self, groups):
        self.groups = groups

    def __iter__(self):
        return iter(self.groups)

    def filter(self, *args, **kwargs):
        return self

    def select_related(self, *args, **kwargs):
        return self

    def prefetch_related(self, *args, **kwargs):
        return self


class _FakeRelatedManager:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


def _fake_group(
    group_id,
    code,
    head_gender,
    worker_age,
    wealth_quintile,
    validation_status=None,
    individual_json_ext=None,
    recipient_type="PRIMARY",
):
    location = _fake_location_tree()
    individual_json = {
        "gender": head_gender,
        "fit_for_work": True,
        "household_wealth_quintile": wealth_quintile,
    }
    if individual_json_ext:
        individual_json.update(individual_json_ext)
    individual = SimpleNamespace(
        id=f"{group_id}-individual",
        first_name="Head",
        last_name="Person",
        dob=_dob_for_age(worker_age),
        json_ext=individual_json,
    )
    group_individual = SimpleNamespace(
        id=f"{group_id}-member",
        is_deleted=False,
        json_ext={},
        role="HEAD",
        recipient_type=recipient_type,
        individual=individual,
        individual_id=individual.id,
    )
    json_ext = {
        "head_id": individual.id,
        "household_wealth_quintile": wealth_quintile,
    }
    if validation_status:
        json_ext["validation_status"] = validation_status
    return SimpleNamespace(
        id=group_id,
        code=code,
        json_ext=json_ext,
        location=location,
        groupindividuals=_FakeRelatedManager([group_individual]),
    )


def _fake_location_tree():
    region = SimpleNamespace(type="R", name="Region", code="R01", parent=None, id=1)
    district = SimpleNamespace(type="D", name="District", code="D01", parent=region, id=2)
    ta = SimpleNamespace(type="W", name="Traditional Authority", code="TA01", parent=district, id=3)
    return SimpleNamespace(type="V", name="Village", code="V01", parent=ta, id=4)


class ProjectLookupTest(TestCase):
    def test_active_project_statuses_match_mvp_dropdown_scope(self):
        self.assertEqual(ACTIVE_PROJECT_STATUSES, ("PREPARATION", "IN_PROGRESS"))

    def test_project_option_from_project_serializes_project_fields(self):
        project = SimpleNamespace(
            id="project-1",
            name="Road Works",
            status="PREPARATION",
            location_id=12,
        )

        self.assertEqual(
            project_option_from_project(project),
            ProjectOption(
                id="project-1",
                name="Road Works",
                status="PREPARATION",
                location_id="12",
            ),
        )

    def test_project_option_from_project_falls_back_to_location_object(self):
        project = SimpleNamespace(
            id="project-2",
            name="Drainage",
            status="IN_PROGRESS",
            location=SimpleNamespace(id=21),
        )

        self.assertEqual(project_option_from_project(project).location_id, "21")


class GraphQLPermissionTest(TestCase):
    def test_require_permissions_allows_user_with_required_rights(self):
        user = SimpleNamespace(
            id="user-1",
            is_anonymous=False,
            has_perms=lambda perms: perms == ["958001"],
        )

        self.assertIsNone(require_permissions(user, ["958001"]))

    def test_require_permissions_rejects_missing_rights(self):
        user = SimpleNamespace(
            id="user-1",
            is_anonymous=False,
            has_perms=lambda perms: False,
        )

        with self.assertRaises(HouseholdValidationPermissionError):
            require_permissions(user, ["958002"])

    def test_require_permissions_rejects_anonymous_or_missing_user(self):
        anonymous_user = SimpleNamespace(
            id=None,
            is_anonymous=True,
            has_perms=lambda perms: True,
        )

        with self.assertRaises(HouseholdValidationPermissionError):
            require_permissions(anonymous_user, ["958001"])
        with self.assertRaises(HouseholdValidationPermissionError):
            require_permissions(None, ["958001"])


class ValidationUploadParserTest(LegacyBusinessColumnsTestMixin, TestCase):
    def test_business_header_aliases_and_whitespace(self):
        workbook = self._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        columns = _all_columns()
        for column, label, value in (
            (HAS_BUSINESS_COLUMN, " business_experience ", "YES"),
            (BUSINESS_TYPE_COLUMN, "TYPE OF\nBUSINESS", "crop farming"),
            (BUSINESS_DURATION_COLUMN, "business_period", 2.5),
        ):
            index = columns.index(column) + 1
            worksheet.cell(1, index, label)
            worksheet.cell(2, index, value)
        parsed = parse_validation_workbook(self._workbook_bytes(workbook))
        self.assertEqual(parsed.errors, [])
        self.assertEqual(parsed.rows[0].business_updates, {
            "business_experience": "Yes",
            "type_of_business": "Crop farming",
            "business_period": 2.5,
        })

    def test_duplicate_editable_header_is_rejected(self):
        workbook = self._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        worksheet.cell(1, worksheet.max_column + 1, "NATIONAL ID")
        parsed = parse_validation_workbook(self._workbook_bytes(workbook))
        self.assertEqual(parsed.errors, ["Duplicate column: national_id"])

    def test_invalid_business_values_block_household(self):
        columns = _all_columns()
        for column, value in (
            (HAS_BUSINESS_COLUMN, "MAYBE"),
            (BUSINESS_TYPE_COLUMN, "Unknown business"),
            (BUSINESS_DURATION_COLUMN, -1),
            (BUSINESS_DURATION_COLUMN, 101),
            (BUSINESS_DURATION_COLUMN, "NaN"),
            (BUSINESS_DURATION_COLUMN, "forever"),
        ):
            with self.subTest(column=column, value=value):
                workbook = self._upload_workbook()
                worksheet = workbook[VALIDATION_LIST_SHEET]
                worksheet.cell(2, columns.index(HAS_BUSINESS_COLUMN) + 1, "Yes")
                worksheet.cell(2, columns.index(column) + 1, value)
                parsed = parse_validation_workbook(self._workbook_bytes(workbook))
                self.assertTrue(parsed.errors)
                self.assertEqual(parsed.rows, [])
                self.assertEqual(parsed.invalid_group_keys, frozenset({"group-1"}))

    def test_business_period_is_required_only_for_business_yes(self):
        columns = _all_columns()
        for business, period, valid in (
            ("Yes", None, False), ("Yes", "  ", False),
            ("Yes", 0, True), ("Yes", 0.5, True),
            ("No", None, True), (None, None, True),
        ):
            with self.subTest(business=business, period=period):
                workbook = self._upload_workbook()
                sheet = workbook[VALIDATION_LIST_SHEET]
                sheet.cell(2, columns.index(HAS_BUSINESS_COLUMN) + 1, business)
                if business == "Yes":
                    sheet.cell(
                        2, columns.index(BUSINESS_TYPE_COLUMN) + 1,
                        "Crop farming",
                    )
                sheet.cell(2, columns.index(BUSINESS_DURATION_COLUMN) + 1, period)
                parsed = parse_validation_workbook(self._workbook_bytes(workbook))
                if valid:
                    self.assertEqual(parsed.errors, [])
                else:
                    self.assertEqual(parsed.rows, [])
                    self.assertIn("is required", parsed.errors[0])
                    self.assertEqual(parsed.invalid_group_keys, frozenset({"group-1"}))

    def test_business_no_clears_old_details_and_blank_preserves_them(self):
        workbook = self._upload_workbook()
        parsed = parse_validation_workbook(self._workbook_bytes(workbook))
        self.assertEqual(parsed.rows[0].business_updates, {})
        worksheet = workbook[VALIDATION_LIST_SHEET]
        worksheet.cell(2, _all_columns().index(HAS_BUSINESS_COLUMN) + 1, "No")
        parsed = parse_validation_workbook(self._workbook_bytes(workbook))
        self.assertEqual(parsed.errors, [])
        self.assertEqual(parsed.rows[0].business_updates, {
            "business_experience": "No",
            "type_of_business": None,
            "business_period": None,
        })

    def test_parse_validation_workbook_resolves_project_name_to_hidden_project_id(self):
        workbook = self._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        project_column = _all_columns().index("project") + 1
        primary_worker_column = _all_columns().index("primary_worker") + 1
        national_id_column = _all_columns().index("national_id") + 1
        worksheet.cell(row=2, column=project_column, value="Road Works")
        worksheet.cell(row=2, column=primary_worker_column, value="YES")
        worksheet.cell(row=2, column=national_id_column, value="NAT-001")

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.errors, [])
        self.assertEqual(parsed.rows_read, 1)
        self.assertEqual(parsed.rows[0].project_id, "project-1")
        self.assertIsNone(parsed.rows[0].verified)
        self.assertEqual(parsed.rows[0].primary_worker, True)
        self.assertEqual(PROJECT_SELECTION_TYPE_INTENT, "INTENT")

    def test_parser_does_not_globally_require_primary_worker_national_id(self):
        columns = _all_columns()
        for primary_worker, national_id in (
            ("YES", None),
            ("YES", " NAT-001 "),
            ("NO", None),
            (None, None),
        ):
            with self.subTest(primary_worker=primary_worker, national_id=national_id):
                workbook = self._upload_workbook()
                worksheet = workbook[VALIDATION_LIST_SHEET]
                worksheet.cell(2, columns.index("primary_worker") + 1, primary_worker)
                worksheet.cell(2, columns.index("national_id") + 1, national_id)

                parsed = parse_validation_workbook(self._workbook_bytes(workbook))

                self.assertEqual(parsed.errors, [])

    def test_removed_business_columns_are_optional_when_absent_from_workbook(self):
        workbook = self._upload_workbook(extra_columns=[PWP_EXPORT_COLUMNS[0]])

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.errors, [])
        self.assertEqual(parsed.rows[0].business_updates, {})

    def test_parse_validation_workbook_reports_missing_required_columns(self):
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = VALIDATION_LIST_SHEET
        worksheet.append(["batch_id", "group_uuid"])

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.rows, [])
        self.assertTrue(parsed.errors[0].startswith("Missing required columns:"))
        self.assertIn("member_uuid", parsed.errors[0])

    def test_parse_validation_workbook_reports_a_missing_batch_id_column(self):
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = VALIDATION_LIST_SHEET
        worksheet.append(["group_uuid", "member_uuid"])
        worksheet.append(["group-1", "member-1"])

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.rows, [])
        self.assertEqual(parsed.errors, ["Missing required columns: batch_id"])

    def test_parse_validation_workbook_preserves_primary_worker_no_and_blank(self):
        workbook = self._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        primary_worker_column = _all_columns().index("primary_worker") + 1
        worksheet.cell(row=2, column=primary_worker_column, value="NO")
        worksheet.append(
            [
                "batch-1" if column == "batch_id"
                else "group-2" if column == "group_uuid"
                else "member-2" if column == "member_uuid"
                else None
                for column in _all_columns()
            ]
        )

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.errors, [])
        self.assertEqual(parsed.rows[0].primary_worker, False)
        self.assertIsNone(parsed.rows[1].primary_worker)

    def test_parse_validation_workbook_rejects_invalid_editable_values(self):
        workbook = self._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        primary_worker_column = _all_columns().index("primary_worker") + 1
        worksheet.cell(row=2, column=primary_worker_column, value="LATER")

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.rows, [])
        self.assertIn("Row 2: primary_worker must be YES or NO", parsed.errors)
        self.assertEqual(parsed.error_row_numbers, frozenset({2}))
        self.assertEqual(parsed.invalid_group_keys, frozenset({"group-1"}))
        self.assertEqual(parsed.rows_read, 1)

    def test_parse_validation_workbook_ignores_legacy_verified_column(self):
        workbook = self._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        legacy_column = worksheet.max_column + 1
        worksheet.cell(row=1, column=legacy_column, value="verified")
        worksheet.cell(row=2, column=legacy_column, value="MAYBE")

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.errors, [])
        self.assertEqual(parsed.rows_read, 1)
        self.assertIsNone(parsed.rows[0].verified)

    def test_parse_validation_workbook_rejects_unknown_project_names(self):
        workbook = self._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        project_column = _all_columns().index("project") + 1
        worksheet.cell(row=2, column=project_column, value="Unknown Project")

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.rows, [])
        self.assertIn("Row 2: project is not in the project options", parsed.errors)

    def test_parse_validation_workbook_rejects_hidden_project_id_without_project(self):
        workbook = self._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        project_id_column = _all_columns().index("project_id") + 1
        worksheet.cell(row=2, column=project_id_column, value="project-1")

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.rows, [])
        self.assertIn("Row 2: project_id cannot be set without project", parsed.errors)

    def test_parse_validation_workbook_rejects_hidden_project_id_mismatch(self):
        workbook = self._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        project_column = _all_columns().index("project") + 1
        project_id_column = _all_columns().index("project_id") + 1
        worksheet.cell(row=2, column=project_column, value="Road Works")
        worksheet.cell(row=2, column=project_id_column, value="different-project")

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.rows, [])
        self.assertIn("Row 2: project is not in the project options", parsed.errors)

    def test_parse_validation_workbook_resolves_duplicate_project_name_labels(self):
        workbook = self._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        project_options = workbook[PROJECT_OPTIONS_SHEET]
        project_options.cell(row=1, column=3, value="project_label")
        project_options.cell(row=2, column=3, value="Road Works (project-1)")
        project_options.append(["project-2", "Road Works", "Road Works (project-2)"])
        project_column = _all_columns().index("project") + 1
        primary_worker_column = _all_columns().index("primary_worker") + 1
        worksheet.cell(row=2, column=project_column, value="Road Works (project-2)")
        worksheet.cell(row=2, column=primary_worker_column, value="YES")

        parsed = parse_validation_workbook(self._workbook_bytes(workbook))

        self.assertEqual(parsed.errors, [])
        self.assertEqual(parsed.rows[0].project_id, "project-2")
        self.assertEqual(parsed.rows[0].project_name, "Road Works")

    def test_parse_validation_workbook_rejects_project_for_non_primary_worker(self):
        for primary_worker in (None, "NO"):
            with self.subTest(primary_worker=primary_worker):
                workbook = self._upload_workbook()
                worksheet = workbook[VALIDATION_LIST_SHEET]
                worksheet.cell(
                    row=2,
                    column=_all_columns().index("project") + 1,
                    value="Road Works",
                )
                worksheet.cell(
                    row=2,
                    column=_all_columns().index("primary_worker") + 1,
                    value=primary_worker,
                )

                parsed = parse_validation_workbook(self._workbook_bytes(workbook))

                self.assertEqual(parsed.rows, [])
                self.assertIn(
                    "Row 2: project can only be selected for the Primary Worker",
                    parsed.errors,
                )
                self.assertEqual(parsed.invalid_group_keys, frozenset({"group-1"}))

    def _upload_workbook(self, extra_columns=PWP_EXPORT_COLUMNS):
        columns = _all_columns(extra_columns)
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = VALIDATION_LIST_SHEET
        worksheet.append(columns)
        values = {column: None for column in columns}
        values.update(
            {
                "batch_id": "batch-1",
                "group_uuid": "group-1",
                "member_uuid": "member-1",
                "District": "District",
                "TA": "Traditional Authority",
                "GVH": "Group Village Head",
                "Village": "Village",
            }
        )
        worksheet.append([values[column] for column in columns])
        project_options = workbook.create_sheet(PROJECT_OPTIONS_SHEET)
        project_options.append(["project_id", "project"])
        project_options.append(["project-1", "Road Works"])
        return workbook

    def _workbook_bytes(self, workbook):
        output = BytesIO()
        workbook.save(output)
        return output.getvalue()


class ExcelValidationListExporterTest(LegacyBusinessColumnsTestMixin, TestCase):
    def test_export_uses_ui_017_header_labels(self):
        expected_labels = {
            "form_number": "Form number",
            "member_name": "Name",
            "relationship": "Relationship to household head",
            "member_dob": "Date of birth",
            "primary_worker": "Primary worker",
            "member_gender": "Gender",
            "member_age": "Age",
            "marital_status": "Marital status",
            "fit_for_work": "Fit for work",
            "pmt_score": "PMT score",
            "validation_notes": "Validation notes",
            "participant_status": "Participant status",
            "household_status": "Household status",
            "batch_id": "Batch ID",
            "group_uuid": "Household ID",
            "member_uuid": "Member ID",
            "row_type": "Record type",
            "project_id": "Project ID",
        }

        self.assertEqual(
            {column: EXCEL_COLUMN_LABELS[column] for column in expected_labels},
            expected_labels,
        )

    def test_export_highlights_blank_national_id_only_when_programme_requires_it(self):
        workbook = ExcelValidationListExporter(
            self._selection_result(member_count=2),
            "batch-1",
            require_primary_worker_national_id=True,
        ).export_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        worker_col = self._cell(worksheet, "primary_worker").column_letter
        national_id_col = self._cell(worksheet, "national_id").column_letter
        required_formula = (
            f'AND(UPPER(TRIM(${worker_col}2&""))="YES",'
            f'LEN(TRIM(${national_id_col}2&""))=0)'
        )

        self.assertTrue(any(
            str(formatting.sqref) == f"{national_id_col}2:{national_id_col}3"
            and any(
                rule.formula == [required_formula]
                for rule in worksheet.conditional_formatting[formatting]
            )
            for formatting in worksheet.conditional_formatting
        ))

    def test_export_without_extra_columns_preserves_core_workbook_and_upload(self):
        from household_validation.excel import (
            PRIMARY_WORKER_ANSWERS_RANGE, PRIMARY_WORKER_NO_RANGE,
        )

        projects = [SimpleNamespace(id="project-1", name="Road Works")]
        content = ExcelValidationListExporter(
            self._selection_result(member_count=2), "batch-1", projects=projects,
        ).export_bytes()
        workbook = load_workbook(BytesIO(content))
        worksheet = workbook[VALIDATION_LIST_SHEET]
        headers = [cell.value for cell in worksheet[1]]
        self.assertEqual(
            headers,
            [EXCEL_COLUMN_LABELS.get(column, column) for column in _all_columns([])],
        )
        self.assertNotIn(EXTRA_COLUMN_OPTIONS_SHEET, workbook.sheetnames)
        self.assertEqual(worksheet.max_row, 3)
        self.assertTrue(worksheet.protection.sheet)
        self.assertFalse(self._cell(worksheet, "validation_notes").protection.locked)
        self.assertEqual(self._value(worksheet, "member_uuid"), "member-1")
        self.assertEqual(self._value(worksheet, "national_id"), "NAT-001")
        self.assertEqual(self._cell(worksheet, "national_id").number_format, "@")
        for column in ("batch_id", "group_uuid", "member_uuid", "project_id"):
            self.assertTrue(worksheet.column_dimensions[self._cell(worksheet, column).column_letter].hidden)
        self.assertFalse(
            worksheet.column_dimensions[self._cell(worksheet, "row_type").column_letter].hidden,
        )
        for column in ("participant_status", "household_status"):
            cell = self._cell(worksheet, column)
            self.assertEqual(cell.data_type, "f")
            self.assertTrue(cell.protection.locked)
            self.assertNotIn("#REF!", cell.value)
        self.assertEqual(
            self._value(worksheet, "participant_status"),
            f'=IF(OR(UPPER(TRIM({self._cell(worksheet, "primary_worker").column_letter}2&""))="YES",'
            f'UPPER(TRIM({self._cell(worksheet, "primary_worker").column_letter}2&""))="Y",'
            f'UPPER(TRIM({self._cell(worksheet, "primary_worker").column_letter}2&""))="TRUE",'
            f'UPPER(TRIM({self._cell(worksheet, "primary_worker").column_letter}2&""))="1",'
            f'UPPER(TRIM({self._cell(worksheet, "primary_worker").column_letter}2&""))="NO",'
            f'UPPER(TRIM({self._cell(worksheet, "primary_worker").column_letter}2&""))="N",'
            f'UPPER(TRIM({self._cell(worksheet, "primary_worker").column_letter}2&""))="FALSE",'
            f'UPPER(TRIM({self._cell(worksheet, "primary_worker").column_letter}2&""))="0"),"VERIFIED","NOT_VERIFIED")',
        )
        worker_col = self._cell(worksheet, "primary_worker").column_letter
        self.assertIn(f"${worker_col}$2:${worker_col}$3", self._value(worksheet, "household_status"))

        # Only the primary-worker and project dropdowns exist; no extra columns.
        rules = worksheet.data_validations.dataValidation
        self.assertEqual(len(rules), 2)
        self.assertEqual(len(worksheet.conditional_formatting), 2)
        self.assertTrue(any("HouseholdPrimaryWorkerAnswers" in rule.formula1 for rule in rules))
        self.assertTrue(any(
            "'Project Options'!$C$2:$C$2" in rule.formula1
            and "'Project Options'!$D$2" in rule.formula1
            and "INDIRECT(IF(" in rule.formula1
            for rule in rules
        ))
        self.assertEqual(set(workbook.defined_names), {PRIMARY_WORKER_ANSWERS_RANGE, PRIMARY_WORKER_NO_RANGE})
        for name, reference in (
            (PRIMARY_WORKER_ANSWERS_RANGE, "$E$2:$E$3"),
            (PRIMARY_WORKER_NO_RANGE, "$E$3"),
        ):
            self.assertEqual(list(workbook.defined_names[name].destinations), [(PROJECT_OPTIONS_SHEET, reference)])
        options = workbook[PROJECT_OPTIONS_SHEET]
        self.assertEqual(options.sheet_state, "hidden")
        self.assertEqual([options["E2"].value, options["E3"].value], ["YES", "NO"])

        self._cell(worksheet, "primary_worker").value = "YES"
        self._cell(worksheet, "validation_notes").value = "Confirmed"
        output = BytesIO()
        workbook.save(output)
        parsed = parse_validation_workbook(output.getvalue())
        self.assertEqual(parsed.errors, [])
        self.assertTrue(parsed.rows[0].primary_worker)
        self.assertEqual(parsed.rows[0].values["validation_notes"], "Confirmed")
        for column in BUSINESS_COLUMNS:
            self.assertIsNone(parsed.rows[0].values[column])

    def test_kyc_enabled_export_includes_editable_fields_and_provider_dropdown(self):
        from household_validation.excel import KYC_PROVIDER_OPTIONS_SHEET

        workbook = ExcelValidationListExporter(
            self._selection_result(), "batch-1",
            kyc_enabled=True,
            payment_providers=[SimpleNamespace(name="TNM Mpamba"), SimpleNamespace(name="Airtel Money")],
        ).export_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]

        self.assertTrue(worksheet.protection.sheet)
        self.assertFalse(worksheet.protection.autoFilter)
        self.assertFalse(worksheet.protection.sort)
        self.assertFalse(worksheet.protection.formatColumns)
        self.assertEqual(
            [self._cell(worksheet, key).value for key in (
                "kyc_account_number", "kyc_account_name", "kyc_bank",
            )],
            [None, None, None],
        )
        self.assertTrue(all(
            not self._cell(worksheet, key).protection.locked
            for key in ("kyc_account_number", "kyc_account_name", "kyc_bank")
        ))
        self.assertEqual(workbook[KYC_PROVIDER_OPTIONS_SHEET].sheet_state, "hidden")
        self.assertEqual(
            [workbook[KYC_PROVIDER_OPTIONS_SHEET].cell(row, 1).value for row in (2, 3)],
            ["Airtel Money", "TNM Mpamba"],
        )
        bank = self._cell(worksheet, "kyc_bank").column_letter
        provider_validation = next(
            validation
            for validation in worksheet.data_validations.dataValidation
            if (
                f"{bank}2" in str(validation.sqref)
                and KYC_PROVIDER_OPTIONS_SHEET in validation.formula1
            )
        )
        self.assertEqual(
            provider_validation.errorTitle,
            "Select a payment provider",
        )
        national_id = self._cell(worksheet, "national_id").column_letter
        account_number = self._cell(worksheet, "kyc_account_number").column_letter
        same_identifier_formula = (
            f'AND(LEN(TRIM(${national_id}2&""))>0,'
            f'LEN(TRIM(${account_number}2&""))>0,'
            f'UPPER(TRIM(${national_id}2&""))=UPPER(TRIM(${account_number}2&"")))'
        )
        duplicate_formulas = {
            column: (
                f'AND(LEN(TRIM(${column}2&""))>0,'
                f'SUMPRODUCT(--(UPPER(TRIM(${column}$2:${column}${worksheet.max_row}&""))='
                f'UPPER(TRIM(${column}2&""))))>1)'
            )
            for column in (national_id, account_number)
        }
        for column in (national_id, account_number):
            target = (
                f"{column}2"
                if worksheet.max_row == 2
                else f"{column}2:{column}{worksheet.max_row}"
            )
            self.assertTrue(any(
                str(formatting.sqref) == target
                and any(
                    rule.formula == [same_identifier_formula]
                    for rule in worksheet.conditional_formatting[formatting]
                )
                for formatting in worksheet.conditional_formatting
            ))
            self.assertTrue(any(
                str(formatting.sqref) == target
                and any(
                    rule.formula == [duplicate_formulas[column]]
                    for rule in worksheet.conditional_formatting[formatting]
                )
                for formatting in worksheet.conditional_formatting
            ))

    def test_default_export_omits_kyc_fields(self):
        worksheet = ExcelValidationListExporter(
            self._selection_result(), "batch-1",
        ).export_workbook()[VALIDATION_LIST_SHEET]
        self.assertNotIn("kyc_account_number", [cell.value for cell in worksheet[1]])

    def test_household_status_formula_does_not_depend_on_participant_status(self):
        # participant_status is VERIFIED on any answered primary_worker cell
        # (Yes or No -- see verification.py::resolve_participant_status), so
        # it can no longer be used to infer whether a primary worker was
        # actually designated. household_status must derive VERIFIED/REJECTED
        # straight from the count of Yes answers per household instead of
        # reading the participant_status column at all.
        content = ExcelValidationListExporter(
            self._selection_result(member_count=2), "batch-1",
        ).export_bytes()
        worksheet = load_workbook(BytesIO(content))[VALIDATION_LIST_SHEET]
        formula = self._value(worksheet, "household_status")
        self.assertNotIn("COUNTIFS", formula)
        self.assertTrue(formula.startswith('=IF(SUMPRODUCT('))
        self.assertIn('>1,"REJECTED",IF(SUMPRODUCT(', formula)

    def test_verified_status_formula_accepts_the_same_spellings_as_the_upload_parser(self):
        from household_validation.upload import _parse_yes_no
        from household_validation.verification import YES_VALUES, NO_VALUES, resolve_participant_status

        content = ExcelValidationListExporter(
            self._selection_result(), "batch-1",
        ).export_bytes()
        worksheet = load_workbook(BytesIO(content))[VALIDATION_LIST_SHEET]
        formula = self._value(worksheet, "participant_status")
        # Every value the live in-sheet formula treats as an answered cell
        # must be exactly what the upload-time parser accepts too (Yes or
        # No) -- otherwise the preview a field officer sees in Excel can
        # disagree with the status actually saved once the file is uploaded.
        embedded_values = set(re.findall(r'&""\)\)="([^"]+)"', formula))
        self.assertEqual(embedded_values, set(YES_VALUES) | set(NO_VALUES))

        for raw_value, expected in (
            ("YES", "VERIFIED"), (" yes ", "VERIFIED"), ("Y", "VERIFIED"),
            ("TRUE", "VERIFIED"), ("1", "VERIFIED"),
            ("NO", "VERIFIED"), ("n", "VERIFIED"), ("FALSE", "VERIFIED"), ("0", "VERIFIED"),
            ("", "NOT_VERIFIED"), (None, "NOT_VERIFIED"),
            ("MAYBE", "NOT_VERIFIED"),
        ):
            with self.subTest(raw_value=raw_value):
                self.assertEqual(
                    resolve_participant_status(_parse_yes_no(raw_value)), expected,
                )

    def test_export_with_different_programs_columns_produces_the_right_headers(self):
        for label, extra_columns in (
            ("PWP", PWP_EXPORT_COLUMNS), ("other program", OTHER_PROGRAM_EXPORT_COLUMNS),
        ):
            with self.subTest(program=label):
                workbook = ExcelValidationListExporter(
                    self._selection_result(), "batch-1", additional_columns=extra_columns,
                ).export_workbook()
                headers = [cell.value for cell in workbook[VALIDATION_LIST_SHEET][1]]
                self.assertEqual(
                    headers,
                    [EXCEL_COLUMN_LABELS.get(column, column) for column in _all_columns(extra_columns)],
                )
                self.assertEqual(
                    EXTRA_COLUMN_OPTIONS_SHEET in workbook.sheetnames,
                    any(col["type"] == "select" for col in extra_columns),
                )

    def test_empty_export_without_extra_columns(self):
        content = ExcelValidationListExporter(
            SelectionResult(main=[], reserve=[]), "batch-1",
        ).export_bytes()
        workbook = load_workbook(BytesIO(content))
        worksheet = workbook[VALIDATION_LIST_SHEET]
        self.assertEqual(worksheet.max_row, 1)
        self.assertEqual(worksheet.max_column, len(_all_columns([])))
        self.assertNotIn(EXTRA_COLUMN_OPTIONS_SHEET, workbook.sheetnames)
        self.assertEqual(len(worksheet.data_validations.dataValidation), 1)

    def test_upload_accepts_an_exported_business_workbook(self):
        workbook = ExcelValidationListExporter(
            self._selection_result(), "batch-1", additional_columns=PWP_EXPORT_COLUMNS,
        ).export_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        for column, value in {
            "primary_worker": "YES",
            HAS_BUSINESS_COLUMN: "Yes",
            BUSINESS_TYPE_COLUMN: "Crop farming",
            BUSINESS_DURATION_COLUMN: 2,
        }.items():
            self._cell(worksheet, column).value = value
        output = BytesIO()
        workbook.save(output)
        parsed = parse_validation_workbook(output.getvalue())
        self.assertEqual(parsed.errors, [])
        self.assertEqual(parsed.rows[0].values[BUSINESS_TYPE_COLUMN], "Crop farming")
        self.assertEqual(parsed.rows[0].values[BUSINESS_DURATION_COLUMN], 2)

    @patch("household_validation.services.IndividualService")
    def test_export_edit_upload_persists_member_fields(self, service_mock):
        workbook = ExcelValidationListExporter(
            self._selection_result(), batch_id="batch-1", additional_columns=PWP_EXPORT_COLUMNS,
        ).export_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        for column, value in {
            "national_id": "00123456",
            "primary_worker": "YES",
            HAS_BUSINESS_COLUMN: "Yes",
            BUSINESS_TYPE_COLUMN: "Crop farming",
            BUSINESS_DURATION_COLUMN: 0.5,
            "validation_notes": "Visited and confirmed",
        }.items():
            self._cell(worksheet, column).value = value
        output = BytesIO()
        workbook.save(output)
        parsed = parse_validation_workbook(output.getvalue())
        self.assertEqual(parsed.errors, [])
        row = parsed.rows[0]
        self.assertTrue(row.primary_worker)
        member = SimpleNamespace(individual=SimpleNamespace(
            id="individual-1", json_ext={"existing": "preserved"},
        ))
        service = HouseholdValidationUploadService()
        with (
            patch.object(service, "_resolve_row", return_value=([], MagicMock(), member, None)),
            patch.object(service, "_save_batch_row"),
        ):
            errors, national_id_updated = service._apply_row(
                row, MagicMock(), date.today(), datetime.now(),
                allow_participant_update=True,
            )
        self.assertEqual(errors, [])
        self.assertTrue(national_id_updated)
        self.assertEqual(service_mock.return_value.update.call_args.args[0]["json_ext"], {
            "existing": "preserved",
            "national_id": "00123456",
            "business_experience": "Yes",
            "type_of_business": "Crop farming",
            "business_period": 0.5,
            "validation_notes": "Visited and confirmed",
        })
        self.assertFalse(service._apply_member_details(member, row))
        service_mock.reset_mock()
        with (
            patch.object(service, "_resolve_row", return_value=([], MagicMock(), member, None)),
            patch.object(service, "_save_batch_row"),
        ):
            service._apply_row(
                row, MagicMock(), date.today(), datetime.now(),
                allow_participant_update=False,
            )
        service_mock.return_value.update.assert_not_called()

    def test_export_workbook_writes_headers_and_member_rows(self):
        result = self._selection_result()

        workbook = ExcelValidationListExporter(result, batch_id="batch-1").export_workbook()
        worksheet = workbook["Validation List"]

        self.assertEqual(
            [worksheet.cell(row=1, column=index).value for index in range(1, len(_all_columns([])) + 1)],
            [EXCEL_COLUMN_LABELS.get(column, column) for column in _all_columns([])],
        )
        self.assertIn("primary_worker", EXCEL_COLUMNS)
        self.assertNotIn("verified", EXCEL_COLUMNS)
        self.assertNotIn("head", EXCEL_COLUMNS)
        self.assertNotIn("validation_date", EXCEL_COLUMNS)
        self.assertNotIn("current_recipient_type", EXCEL_COLUMNS)
        form_number_index = EXCEL_COLUMNS.index("form_number")
        self.assertEqual(
            EXCEL_COLUMNS[form_number_index:form_number_index + 9],
            [
                "form_number",
                "member_name",
                "relationship",
                "member_dob",
                "national_id",
                "kyc_account_number",
                "kyc_account_name",
                "kyc_bank",
                "primary_worker",
            ],
        )
        self.assertNotIn("participant", EXCEL_COLUMNS)
        self.assertNotIn("group_code", EXCEL_COLUMNS)
        self.assertEqual(worksheet["A2"].value, "batch-1")
        self.assertEqual(self._value(worksheet, "row_type"), ROW_TYPE_MAIN)
        self.assertEqual(self._value(worksheet, "District"), "District")
        self.assertEqual(self._value(worksheet, "TA"), "Traditional Authority")
        self.assertEqual(self._value(worksheet, "GVH"), "Group Village Head")
        self.assertEqual(self._value(worksheet, "Village"), "Village")
        self.assertEqual(self._value(worksheet, "form_number"), "FORM-001")
        self.assertEqual(self._value(worksheet, "group_uuid"), "group-1")
        self.assertEqual(self._value(worksheet, "member_uuid"), "member-1")
        self.assertEqual(self._value(worksheet, "member_name"), "Ada Worker")
        self.assertEqual(self._value(worksheet, "national_id"), "NAT-001")
        self.assertEqual(self._value(worksheet, "marital_status"), "Married")
        self.assertEqual(self._value(worksheet, "disability"), "Not disabled")
        self.assertEqual(self._value(worksheet, "fit_for_work"), "YES")
        self.assertEqual(self._value(worksheet, "relationship"), "HEAD")
        self.assertEqual(self._value(worksheet, "pmt_score"), -1.234)
        self.assertEqual(
            self._value(worksheet, "household_wealth_quintile"),
            "Poorest",
        )

        group = result.main[0].household.source
        self.assertEqual(group.code, "HH-001")

    def test_export_workbook_writes_exact_relationship_roles(self):
        workbook = ExcelValidationListExporter(
            self._selection_result(member_count=3),
            batch_id="batch-1",
        ).export_workbook()
        worksheet = workbook["Validation List"]
        relationship_column = EXCEL_COLUMNS.index("relationship") + 1

        self.assertEqual(worksheet.cell(2, relationship_column).value, "HEAD")
        self.assertEqual(worksheet.cell(3, relationship_column).value, "SPOUSE")
        self.assertEqual(worksheet.cell(4, relationship_column).value, "SON")

    def test_export_hides_internal_ids_shows_row_type_and_preserves_upload_matching(self):
        workbook = ExcelValidationListExporter(
            self._selection_result(member_count=2), batch_id="batch-1",
        ).export_workbook()
        content = BytesIO()
        workbook.save(content)
        workbook = load_workbook(BytesIO(content.getvalue()))
        worksheet = workbook[VALIDATION_LIST_SHEET]
        for column in ("batch_id", "group_uuid", "member_uuid", "project_id"):
            cell = self._cell(worksheet, column)
            self.assertTrue(worksheet.column_dimensions[cell.column_letter].hidden)
            self.assertTrue(cell.protection.locked)
        for column in ("row_type", "District", "form_number", "member_name", "national_id"):
            cell = self._cell(worksheet, column)
            self.assertFalse(worksheet.column_dimensions[cell.column_letter].hidden)
        self.assertTrue(self._cell(worksheet, "row_type").protection.locked)
        parsed = parse_validation_workbook(content.getvalue())
        self.assertEqual(parsed.errors, [])
        self.assertEqual(len(parsed.rows), 2)
        self.assertEqual(parsed.rows[0].values["row_type"], ROW_TYPE_MAIN)
        self.assertEqual(parsed.rows[0].values["batch_id"], "batch-1")
        self.assertEqual(parsed.rows[0].values["group_uuid"], "group-1")
        self.assertEqual(parsed.rows[0].values["member_uuid"], "member-1")
        self.assertEqual(parsed.rows[1].values["member_uuid"], "member-2")

    def test_export_workbook_has_hidden_project_id_and_dropdowns(self):
        result = self._selection_result()
        projects = [SimpleNamespace(id="project-1", name="Road Works, Phase 1")]

        workbook = ExcelValidationListExporter(
            result,
            batch_id="batch-1",
            projects=projects,
        ).export_workbook()
        worksheet = workbook["Validation List"]
        project_options = workbook[PROJECT_OPTIONS_SHEET]
        project_id_letter = self._cell(worksheet, "project_id").column_letter

        self.assertTrue(worksheet.column_dimensions[project_id_letter].hidden)
        self.assertEqual(project_options.sheet_state, "hidden")
        self.assertEqual(project_options["A2"].value, "project-1")
        self.assertEqual(project_options["B2"].value, "Road Works, Phase 1")
        self.assertEqual(project_options["C2"].value, "Road Works, Phase 1")
        self.assertEqual(project_options["D2"].value, '=""')
        validations = worksheet.data_validations.dataValidation
        self.assertTrue(any(
            "HouseholdPrimaryWorkerAnswers" in validation.formula1
            for validation in validations
        ))
        project_column = self._cell(worksheet, "project").column_letter
        primary_worker_column = self._cell(
            worksheet, "primary_worker",
        ).column_letter
        project_validation = next(
            validation for validation in validations
            if f"{project_column}2" in validation.sqref
        )
        self.assertEqual(
            project_validation.formula1,
            f'INDIRECT(IF(UPPER(TRIM(${primary_worker_column}2&""))="YES",'
            '"\'Project Options\'!$C$2:$C$2",'
            '"\'Project Options\'!$D$2"))',
        )
        self.assertTrue(project_validation.showErrorMessage)
        self.assertEqual(project_validation.errorStyle, "stop")
        self.assertTrue(project_validation.showInputMessage)
        self.assertEqual(
            project_validation.error,
            "Select a project from the list. Only the household's Primary "
            "Worker can be assigned a project.",
        )

    def test_primary_worker_dropdown_prevents_second_yes_per_household(self):
        from household_validation.excel import (
            PRIMARY_WORKER_ANSWERS_RANGE, PRIMARY_WORKER_NO_RANGE,
        )

        workbook = ExcelValidationListExporter(
            self._selection_result(member_count=3), batch_id="batch-1",
        ).export_workbook()
        content = BytesIO()
        workbook.save(content)
        workbook = load_workbook(BytesIO(content.getvalue()))
        worksheet = workbook[VALIDATION_LIST_SHEET]
        worker = self._cell(worksheet, "primary_worker").column_letter
        group = self._cell(worksheet, "group_uuid").column_letter
        rule = next(v for v in worksheet.data_validations.dataValidation
                    if f"{worker}2" in v.sqref)
        self.assertEqual(str(rule.sqref), f"{worker}2:{worker}4")
        self.assertEqual(
            rule.formula1,
            f'INDIRECT(IF(COUNTIFS(${group}$2:${group}$4,${group}2,'
            f'${worker}$2:${worker}$4,"YES")-COUNTIF(${worker}2,"YES")=0,'
            f'"{PRIMARY_WORKER_ANSWERS_RANGE}","{PRIMARY_WORKER_NO_RANGE}"))',
        )
        self.assertLessEqual(len(rule.formula1), 255)
        self.assertTrue(rule.showErrorMessage)
        self.assertEqual(rule.errorStyle, "stop")
        self.assertTrue(rule.showInputMessage)
        self.assertTrue(rule.allow_blank)
        # No select-type extra columns are configured, so Primary Worker's
        # options fall back to their historical position on Project Options.
        self.assertEqual(list(workbook.defined_names[PRIMARY_WORKER_NO_RANGE].destinations),
                         [(PROJECT_OPTIONS_SHEET, "$E$3")])
        options = workbook[PROJECT_OPTIONS_SHEET]
        self.assertEqual([options["E2"].value, options["E3"].value], ["YES", "NO"])
        self.assertTrue(any(f"{worker}2" in item.sqref
                            for item in worksheet.conditional_formatting))

    def test_has_business_dropdown_is_always_available(self):
        workbook = ExcelValidationListExporter(
            self._selection_result(member_count=2), batch_id="batch-1",
            additional_columns=PWP_EXPORT_COLUMNS,
        ).export_workbook()
        content = BytesIO()
        workbook.save(content)
        workbook = load_workbook(BytesIO(content.getvalue()))
        worksheet = workbook[VALIDATION_LIST_SHEET]
        column = self._cell(worksheet, HAS_BUSINESS_COLUMN).column_letter
        validation = next(
            item for item in worksheet.data_validations.dataValidation
            if f"{column}2" in item.sqref
        )
        self.assertEqual(str(validation.sqref), f"{column}2:{column}3")
        # has_business has no depends_on: a plain range reference, no
        # INDIRECT/IF gating on primary_worker or anything else.
        self.assertNotIn("INDIRECT", validation.formula1)
        self.assertIn(f"'{EXTRA_COLUMN_OPTIONS_SHEET}'!$A$2:$A$3", validation.formula1)
        self.assertTrue(validation.allow_blank)
        self.assertFalse(validation.showDropDown)
        options = workbook[EXTRA_COLUMN_OPTIONS_SHEET]
        self.assertEqual(options.sheet_state, "hidden")
        self.assertEqual([options["A2"].value, options["A3"].value], ["Yes", "No"])

    def test_business_type_dropdown_requires_has_business_yes(self):
        workbook = ExcelValidationListExporter(
            self._selection_result(member_count=2), batch_id="batch-1",
            additional_columns=PWP_EXPORT_COLUMNS,
        ).export_workbook()
        content = BytesIO()
        workbook.save(content)
        workbook = load_workbook(BytesIO(content.getvalue()))
        worksheet = workbook[VALIDATION_LIST_SHEET]
        has_business_col = self._cell(worksheet, HAS_BUSINESS_COLUMN).column_letter
        column = self._cell(worksheet, BUSINESS_TYPE_COLUMN).column_letter
        validation = next(
            item for item in worksheet.data_validations.dataValidation
            if f"{column}2" in item.sqref
        )
        self.assertEqual(str(validation.sqref), f"{column}2:{column}3")
        self.assertIn("INDIRECT", validation.formula1)
        self.assertIn(f'UPPER(TRIM(${has_business_col}2&""))="YES"', validation.formula1)
        business_type_option_count = next(
            len(col["options"]) for col in PWP_EXPORT_COLUMNS if col["key"] == "business_type"
        )
        self.assertIn(
            f"'{EXTRA_COLUMN_OPTIONS_SHEET}'!$B$2:$B${business_type_option_count + 1}",
            validation.formula1,
        )
        self.assertIn(f'"{EMPTY_DROPDOWN_RANGE}"', validation.formula1)
        self.assertLessEqual(len(validation.formula1), 255)
        self.assertTrue(validation.showInputMessage)
        self.assertEqual(validation.promptTitle, f"Select {HAS_BUSINESS_COLUMN} first")
        self.assertTrue(validation.showErrorMessage)
        self.assertEqual(validation.errorStyle, "stop")
        self.assertFalse(validation.allow_blank)
        self.assertFalse(validation.showDropDown)
        options = workbook[EXTRA_COLUMN_OPTIONS_SHEET]
        self.assertEqual(options.sheet_state, "hidden")
        self.assertEqual(options["B2"].value, "Crop farming")
        self.assertEqual(options["C1"].value, "Primary Worker answers")
        self.assertEqual(workbook[PROJECT_OPTIONS_SHEET]["D2"].value, '=""')

    def test_business_period_has_required_prompt_and_missing_value_highlight(self):
        workbook = ExcelValidationListExporter(
            self._selection_result(), batch_id="batch-1", additional_columns=PWP_EXPORT_COLUMNS,
        ).export_workbook()
        content = BytesIO()
        workbook.save(content)
        worksheet = load_workbook(BytesIO(content.getvalue()))[VALIDATION_LIST_SHEET]
        cell = self._cell(worksheet, BUSINESS_DURATION_COLUMN)
        validation = next(v for v in worksheet.data_validations.dataValidation
                          if cell.coordinate in v.sqref)
        self.assertFalse(validation.allow_blank)
        self.assertEqual(validation.errorStyle, "stop")
        self.assertTrue(validation.showInputMessage)
        self.assertTrue(validation.showErrorMessage)
        self.assertEqual(validation.promptTitle, f"Select {HAS_BUSINESS_COLUMN} first")
        self.assertTrue(any(cell.coordinate in rule.sqref
                            for rule in worksheet.conditional_formatting))

    def test_export_workbook_disambiguates_duplicate_project_names(self):
        result = self._selection_result()
        projects = [
            SimpleNamespace(id="project-1", name="Road Works"),
            SimpleNamespace(id="project-2", name="Road Works"),
        ]

        workbook = ExcelValidationListExporter(
            result,
            batch_id="batch-1",
            projects=projects,
        ).export_workbook()
        project_options = workbook[PROJECT_OPTIONS_SHEET]

        self.assertEqual(project_options["C2"].value, "Road Works (project-1)")
        self.assertEqual(project_options["C3"].value, "Road Works (project-2)")

    def test_export_workbook_locks_structural_cells_and_unlocks_field_inputs(self):
        workbook = ExcelValidationListExporter(
            self._selection_result(),
            batch_id="batch-1",
        ).export_workbook()
        worksheet = workbook["Validation List"]

        self.assertTrue(worksheet.protection.sheet)
        for column in (
            "group_uuid",
            "relationship",
            "household_wealth_quintile",
        ):
            self.assertTrue(self._cell(worksheet, column).protection.locked)
        for column in (
            "national_id",
            "primary_worker",
            "validation_notes",
        ):
            self.assertFalse(self._cell(worksheet, column).protection.locked)

    def test_export_workbook_writes_one_row_per_selected_eligible_member(self):
        result = self._selection_result(member_count=2)

        workbook = ExcelValidationListExporter(result, batch_id="batch-1").export_workbook()
        worksheet = workbook["Validation List"]

        self.assertEqual(worksheet.max_row, 3)
        self.assertEqual(self._value(worksheet, "member_uuid", 2), "member-1")
        self.assertEqual(self._value(worksheet, "member_uuid", 3), "member-2")

    def test_export_workbook_alternates_row_colours_by_household(self):
        first = self._selection_result(member_count=2)
        second = self._selection_result(member_count=1)
        third = self._selection_result(member_count=1)
        second.main[0].household.id = "group-2"
        third.main[0].household.id = "group-3"
        result = SelectionResult(
            main=[*first.main, *second.main, *third.main],
            reserve=[],
        )

        worksheet = ExcelValidationListExporter(
            result,
            batch_id="batch-1",
        ).export_workbook()["Validation List"]

        self.assertEqual(worksheet["A2"].fill.fgColor.rgb, HOUSEHOLD_ROW_COLORS[0])
        self.assertEqual(worksheet["A3"].fill.fgColor.rgb, HOUSEHOLD_ROW_COLORS[0])
        self.assertEqual(worksheet["A4"].fill.fgColor.rgb, HOUSEHOLD_ROW_COLORS[1])
        self.assertEqual(worksheet["A5"].fill.fgColor.rgb, HOUSEHOLD_ROW_COLORS[0])
        for row_number in range(2, 6):
            expected_fill = worksheet.cell(row_number, 1).fill.fgColor.rgb
            self.assertTrue(
                all(
                    cell.fill.fgColor.rgb == expected_fill
                    for cell in worksheet[row_number]
                )
            )

    def test_export_workbook_preserves_identifier_columns_as_text(self):
        result = self._selection_result()
        member = result.main[0].household.eligible_members[0]
        individual = member.source.individual
        individual.json_ext["form_number"] = "001234"
        individual.json_ext["national_id"] = "00123456"

        exported = ExcelValidationListExporter(
            result,
            batch_id="batch-1",
        ).export_bytes()
        worksheet = load_workbook(BytesIO(exported))["Validation List"]

        for column, expected in (
            ("form_number", "001234"),
            ("national_id", "00123456"),
        ):
            cell = self._cell(worksheet, column)
            self.assertEqual(cell.value, expected)
            self.assertEqual(cell.data_type, "s")
            self.assertEqual(cell.number_format, "@")

    def test_export_starts_business_fields_and_notes_blank_despite_stored_answers(self):
        result = self._selection_result(member_count=2)
        for member in result.main[0].household.eligible_members:
            member.source.individual.json_ext.update({
                "business_experience": "Yes",
                "type_of_business": "Crop farming",
                "business_period": 3,
                "validation_notes": "Previous visit notes",
            })
        workbook = ExcelValidationListExporter(
            result, batch_id="batch-1", additional_columns=PWP_EXPORT_COLUMNS,
        ).export_workbook()
        content = BytesIO()
        workbook.save(content)
        worksheet = load_workbook(BytesIO(content.getvalue()))[VALIDATION_LIST_SHEET]
        for row in range(2, worksheet.max_row + 1):
            for column in ("primary_worker", HAS_BUSINESS_COLUMN, BUSINESS_TYPE_COLUMN,
                           BUSINESS_DURATION_COLUMN, "validation_notes"):
                self.assertIsNone(self._value(worksheet, column, row))
                self.assertFalse(self._cell(worksheet, column, row).protection.locked)
        # Generating a fresh form does not erase the saved answers.
        for member in result.main[0].household.eligible_members:
            self.assertEqual(member.source.individual.json_ext["business_period"], 3)
            self.assertEqual(member.source.individual.json_ext["validation_notes"],
                             "Previous visit notes")

    def test_export_workbook_leaves_primary_worker_blank(self):
        result = self._selection_result(member_count=3)
        stored_values = (
            (True, "SECONDARY"),
            (False, "PRIMARY"),
            (None, "PRIMARY"),
        )
        for selected_member, (stored_value, recipient_type) in zip(
            result.main[0].household.eligible_members,
            stored_values,
        ):
            selected_member.source.json_ext = (
                {"primary_worker": stored_value}
                if stored_value is not None
                else {}
            )
            selected_member.source.recipient_type = recipient_type

        worksheet = ExcelValidationListExporter(
            result,
            batch_id="batch-1",
        ).export_workbook()["Validation List"]

        self.assertIsNone(self._value(worksheet, "primary_worker", 2))
        self.assertIsNone(self._value(worksheet, "primary_worker", 3))
        self.assertIsNone(self._value(worksheet, "primary_worker", 4))

    def test_export_workbook_resolves_micro_catchment_from_gvh_link(self):
        micro_catchment = SimpleNamespace(name="Catchment A", code="MC-A")
        link = SimpleNamespace(micro_catchment=micro_catchment)
        gvh_manager = MagicMock()
        gvh_manager.filter.return_value.select_related.return_value.first.return_value = link

        district = SimpleNamespace(type="R", name="District", code="D01", parent=None)
        ta = SimpleNamespace(
            type="D", name="Traditional Authority", code="TA01", parent=district, id=2,
        )
        gvh = SimpleNamespace(
            type="W", name="Group Village Head", code="GVH01", parent=ta, id=3,
            micro_catchments_gvh=gvh_manager,
        )
        village = SimpleNamespace(type="V", name="Village", code="V01", parent=gvh)

        result = self._selection_result(location=village)
        worksheet = ExcelValidationListExporter(
            result,
            batch_id="batch-1",
        ).export_workbook()["Validation List"]

        self.assertEqual(self._value(worksheet, MICRO_CATCHMENT_COLUMN), "Catchment A")
        gvh_manager.filter.assert_called_once_with(
            validity_to__isnull=True,
            micro_catchment__validity_to__isnull=True,
        )

    def test_export_workbook_falls_back_to_ta_micro_catchment_link(self):
        micro_catchment = SimpleNamespace(name=None, code="MC-B")
        link = SimpleNamespace(micro_catchment=micro_catchment)
        ta_manager = MagicMock()
        ta_manager.filter.return_value.select_related.return_value.first.return_value = link
        gvh_manager = MagicMock()
        gvh_manager.filter.return_value.select_related.return_value.first.return_value = None

        district = SimpleNamespace(type="R", name="District", code="D01", parent=None)
        ta = SimpleNamespace(
            type="D", name="Traditional Authority", code="TA01", parent=district, id=2,
            micro_catchments_ta=ta_manager,
        )
        gvh = SimpleNamespace(
            type="W", name="Group Village Head", code="GVH01", parent=ta, id=3,
            micro_catchments_gvh=gvh_manager,
        )
        village = SimpleNamespace(type="V", name="Village", code="V01", parent=gvh)

        result = self._selection_result(location=village)
        worksheet = ExcelValidationListExporter(
            result,
            batch_id="batch-1",
        ).export_workbook()["Validation List"]

        # No name on the micro-catchment, so the code is used as the label.
        self.assertEqual(self._value(worksheet, MICRO_CATCHMENT_COLUMN), "MC-B")

    def test_export_workbook_leaves_micro_catchment_blank_without_a_link(self):
        result = self._selection_result()

        worksheet = ExcelValidationListExporter(
            result,
            batch_id="batch-1",
        ).export_workbook()["Validation List"]

        self.assertIsNone(self._value(worksheet, MICRO_CATCHMENT_COLUMN))

    def test_export_workbook_resolves_hotspot_from_village_link(self):
        hotspot = SimpleNamespace(name="Hotspot A", code="HS-A")
        link = SimpleNamespace(hotspot=hotspot)
        village_manager = MagicMock()
        village_manager.filter.return_value.select_related.return_value.first.return_value = link

        district = SimpleNamespace(type="R", name="District", code="D01", parent=None)
        ta = SimpleNamespace(type="D", name="Traditional Authority", code="TA01", parent=district)
        gvh = SimpleNamespace(type="W", name="Group Village Head", code="GVH01", parent=ta)
        village = SimpleNamespace(
            type="V", name="Village", code="V01", parent=gvh, id=4,
            hotspot_links=village_manager,
        )

        result = self._selection_result(location=village)
        worksheet = ExcelValidationListExporter(
            result,
            batch_id="batch-1",
        ).export_workbook()["Validation List"]

        self.assertEqual(self._value(worksheet, HOTSPOT_COLUMN), "Hotspot A")
        village_manager.filter.assert_called_once_with(
            validity_to__isnull=True,
            hotspot__validity_to__isnull=True,
        )

    def test_export_workbook_leaves_hotspot_blank_without_a_link(self):
        result = self._selection_result()

        worksheet = ExcelValidationListExporter(
            result,
            batch_id="batch-1",
        ).export_workbook()["Validation List"]

        self.assertIsNone(self._value(worksheet, HOTSPOT_COLUMN))

    def _selection_result(self, member_count=1, location=None):
        location = location or self._location_tree()
        group = SimpleNamespace(id="group-1", code="HH-001", location=location)
        selected_members = []
        for index in range(1, member_count + 1):
            individual = SimpleNamespace(
                first_name="Ada" if index == 1 else "Grace",
                last_name="Worker",
                json_ext={
                    "form_number": "FORM-001",
                    "national_id": f"NAT-{index:03d}",
                    "marital_status": "Married" if index == 1 else "Never married",
                    "disability": "Not disabled",
                },
            )
            group_individual = SimpleNamespace(individual=individual)
            selected_members.append(
                EligibleMember(
                    id=f"member-{index}",
                    gender="Female",
                    dob=date(1990, 1, index),
                    fit_for_work=True,
                    role=("HEAD" if index == 1 else "SPOUSE" if index == 2 else "SON"),
                    recipient_type="PRIMARY" if index == 1 else None,
                    source=group_individual,
                )
            )
        household = EligibleHousehold(
            id="group-1",
            code="HH-001",
            wealth_quintile="Poorest",
            pmt_score=-1.234,
            head=selected_members[0],
            eligible_members=selected_members,
            source=group,
        )
        return SelectionResult(
            main=[
                SelectedHousehold(
                    household=household,
                    category=CATEGORY_FEMALE_HEADED,
                    row_type=ROW_TYPE_MAIN,
                )
            ],
            reserve=[],
        )

    def _cell(self, worksheet, column_name, row_number=2):
        headers = [cell.value for cell in worksheet[1]]
        return worksheet.cell(
            row_number,
            headers.index(EXCEL_COLUMN_LABELS.get(column_name, column_name)) + 1,
        )

    def _value(self, worksheet, column_name, row_number=2):
        return self._cell(worksheet, column_name, row_number).value

    def _location_tree(self):
        district = SimpleNamespace(type="R", name="District", code="D01", parent=None)
        ta = SimpleNamespace(type="D", name="Traditional Authority", code="TA01", parent=district)
        gvh = SimpleNamespace(type="W", name="Group Village Head", code="GVH01", parent=ta)
        return SimpleNamespace(type="V", name="Village", code="V01", parent=gvh)


class UploadHardeningTest(TestCase):
    @staticmethod
    def _uploaded_row(row_number, member_uuid, primary_worker):
        return UploadedValidationRow(
            row_number=row_number,
            values={
                "group_uuid": "group-1",
                "member_uuid": member_uuid,
                "form_number": "FORM-001",
                HAS_BUSINESS_COLUMN: "No",
            },
            verified=True,
            primary_worker=primary_worker,
            validation_date=None,
            project_name=None,
            project_id=None,
            notes=None,
        )

    @staticmethod
    def _group_with_primary_workers(*primary_worker_values):
        members = [
            SimpleNamespace(
                individual_id=f"member-{index}",
                is_deleted=False,
                json_ext={"primary_worker": primary_worker},
            )
            for index, primary_worker in enumerate(primary_worker_values, start=1)
        ]
        return SimpleNamespace(
            id="group-1",
            code="HH-001",
            _prefetched_objects_cache={"groupindividuals": members},
        )

    def test_complete_kyc_is_submitted_only_for_an_enabled_programme(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values.update({
            "national_id": "NAT-001",
            "kyc_account_number": "001234",
            "kyc_account_name": "Ada Worker",
            "kyc_bank": "TNM Mpamba",
            "District": "District",
            "TA": "TA",
            "GVH": "GVH",
            "Village": "Village",
            "Micro-Catchment": "Catchment",
            "member_gender": "Female",
        })
        row = replace(row, household_status="VERIFIED")
        group = SimpleNamespace(id="group-1")
        member = SimpleNamespace(individual=SimpleNamespace(first_name="Ada", last_name="Worker"))
        service = HouseholdValidationUploadService(user=MagicMock())
        service._validation_row_ids = {
            ("batch-1", "group-1", row.row_number): "validation-row-1",
        }
        providers = MagicMock()
        providers.values_list.return_value = ["TNM Mpamba"]

        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=True),
            patch("payroll.models.PaymentProvider.objects.filter", return_value=providers),
            patch("workflow.services.WorkflowService.get_workflows", return_value={
                "success": True, "data": {"workflows": [MagicMock()]},
            }),
            patch("individual.services.IndividualImportService") as import_service,
            patch.object(service, "_group", return_value=group),
            patch.object(service, "_group_individual", return_value=member),
            patch.object(service, "_open_kyc_submission_group_ids", return_value=set()),
            patch.object(service, "_clear_kyc_correction_status") as clear_correction,
        ):
            import_service.return_value.import_individuals.return_value = {"success": True}
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(pk="batch-1", json_ext={"benefit_plan_code": "pwp"}),
                [row], {"group-1": [row]},
            )

        upload = import_service.return_value.import_individuals.call_args.args[0]
        upload_text = upload.read().decode("utf-8")
        self.assertIn("account_number", upload_text)
        self.assertIn("validation_batch_id", upload_text)
        self.assertIn("batch-1", upload_text)
        self.assertIn("validation-row-1", upload_text)
        clear_correction.assert_called_once_with("group-1")
        self.assertEqual(warnings, [])

    def test_saved_validation_row_id_is_available_for_kyc_linkage(self):
        uploaded_row = self._uploaded_row(2, "member-1", True)
        batch = SimpleNamespace(pk="batch-1")
        saved_row = SimpleNamespace(pk="validation-row-1", group_id="group-1", save=MagicMock())
        service = HouseholdValidationUploadService(user=MagicMock())
        service._upload_attempt_id = "attempt-1"

        with patch(
            "household_validation.services.HouseholdValidationBatchRow",
            return_value=saved_row,
        ):
            service._save_batch_row(
                batch,
                uploaded_row,
                group=SimpleNamespace(id="group-1"),
            )

        self.assertEqual(
            service._validation_row_ids[("batch-1", "group-1", uploaded_row.row_number)],
            "validation-row-1",
        )

    def test_equal_national_id_and_account_number_blocks_kyc_submission(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values.update({
            "national_id": "NAT-001",
            "kyc_account_number": "nat-001",
            "kyc_account_name": "Ada Worker",
            "kyc_bank": "TNM Mpamba",
            "member_gender": "Female",
        })
        row = replace(row, household_status="VERIFIED")
        service = HouseholdValidationUploadService(user=MagicMock())
        providers = MagicMock()
        providers.values_list.return_value = ["TNM Mpamba"]
        member = SimpleNamespace(individual=SimpleNamespace(first_name="Ada", last_name="Worker"))

        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=True),
            patch("payroll.models.PaymentProvider.objects.filter", return_value=providers),
            patch("workflow.services.WorkflowService.get_workflows", return_value={
                "success": True, "data": {"workflows": [MagicMock()]},
            }),
            patch("individual.services.IndividualImportService") as import_service,
            patch.object(service, "_group", return_value=SimpleNamespace(id="group-1")),
            patch.object(service, "_group_individual", return_value=member),
            patch.object(service, "_open_kyc_submission_group_ids", return_value=set()),
            patch.object(service, "_set_kyc_correction_status") as correction,
        ):
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(json_ext={"benefit_plan_code": "PWP"}),
                [row], {"group-1": [row]},
            )

        self.assertEqual(len(warnings), 1)
        self.assertIn("National ID and account number must be different", warnings[0])
        self.assertIn("KYC details were not submitted", warnings[0])
        import_service.return_value.import_individuals.assert_not_called()
        correction.assert_called_once_with("group-1")

    def test_duplicate_national_ids_and_account_numbers_across_households_block_kyc(self):
        rows = []
        rows_by_group = {}
        for index, group_key in enumerate(("group-1", "group-2"), start=1):
            row = self._uploaded_row(index + 1, f"member-{index}", True)
            row.values.update({
                "group_uuid": group_key,
                "form_number": f"FORM-00{index}",
                "national_id": "NAT-SHARED",
                "kyc_account_number": "ACCOUNT-SHARED",
                "kyc_account_name": f"Member {index}",
                "kyc_bank": "TNM Mpamba",
                "member_gender": "Female",
            })
            row = replace(row, household_status="VERIFIED")
            rows.append(row)
            rows_by_group[group_key] = [row]

        service = HouseholdValidationUploadService(user=MagicMock())
        providers = MagicMock()
        providers.values_list.return_value = ["TNM Mpamba"]
        member = SimpleNamespace(individual=SimpleNamespace(first_name="Ada", last_name="Worker"))

        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=True),
            patch("payroll.models.PaymentProvider.objects.filter", return_value=providers),
            patch("workflow.services.WorkflowService.get_workflows", return_value={
                "success": True, "data": {"workflows": [MagicMock()]},
            }),
            patch("individual.services.IndividualImportService") as import_service,
            patch.object(service, "_group", side_effect=lambda key: SimpleNamespace(id=key)),
            patch.object(service, "_group_individual", return_value=member),
            patch.object(service, "_open_kyc_submission_group_ids", return_value=set()) as open_submissions,
            patch.object(service, "_set_kyc_correction_status") as correction,
        ):
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(json_ext={"benefit_plan_code": "PWP"}),
                rows,
                rows_by_group,
            )

        self.assertEqual(len(warnings), 4)
        self.assertTrue(any("National ID is duplicated" in warning for warning in warnings))
        self.assertTrue(any("Account number is duplicated" in warning for warning in warnings))
        import_service.return_value.import_individuals.assert_not_called()
        self.assertEqual(
            {call.args[0] for call in correction.call_args_list},
            {"group-1", "group-2"},
        )
        open_submissions.assert_called_once_with({"group-1", "group-2"})

    def test_partial_kyc_marks_the_household_for_correction_without_submission(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values.update({"national_id": "NAT-001", "kyc_account_number": "001234"})
        row = replace(row, household_status="VERIFIED")
        service = HouseholdValidationUploadService()

        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=True),
            patch.object(service, "_kyc_permissions_granted", return_value=True),
            patch.object(service, "_set_kyc_correction_status") as correction,
        ):
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(json_ext={"benefit_plan_code": "PWP"}),
                [row], {"group-1": [row]},
            )

        correction.assert_called_once_with("group-1")
        self.assertEqual(len(warnings), 1)

    def test_kyc_is_ignored_for_programmes_not_enabled_for_kyc(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values.update({"kyc_account_number": "001234"})
        row = replace(row, household_status="VERIFIED")
        service = HouseholdValidationUploadService()
        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=False),
            patch.object(service, "_set_kyc_correction_status") as correction,
        ):
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(json_ext={"benefit_plan_code": "UMEP"}),
                [row], {"group-1": [row]},
            )
        correction.assert_not_called()
        self.assertIn("not enabled", warnings[0])

    def test_kyc_typed_on_non_primary_or_unverified_row_marks_correction(self):
        for primary, household_status in ((False, "VERIFIED"), (True, "NOT_VERIFIED")):
            with self.subTest(primary=primary, household_status=household_status):
                row = self._uploaded_row(2, "member-1", primary)
                row.values.update({
                    "national_id": "NAT-001",
                    "kyc_account_number": "001234",
                    "kyc_account_name": "Ada Worker",
                    "kyc_bank": "TNM Mpamba",
                })
                row = replace(row, household_status=household_status)
                service = HouseholdValidationUploadService()
                with (
                    patch("household_validation.services.kyc_workbook_enabled", return_value=True),
                    patch.object(service, "_kyc_permissions_granted", return_value=True),
                    patch.object(service, "_set_kyc_correction_status") as correction,
                ):
                    warnings = service._submit_workbook_kyc(
                        SimpleNamespace(json_ext={"benefit_plan_code": "PWP"}),
                        [row], {"group-1": [row]},
                    )
                correction.assert_called_once_with("group-1")
                self.assertEqual(len(warnings), 1)

    def test_non_primary_kyc_is_rejected_when_primary_row_is_valid(self):
        primary = self._uploaded_row(2, "member-1", True)
        primary = replace(primary, household_status="VERIFIED")
        secondary = self._uploaded_row(3, "member-2", False)
        secondary.values.update({
            "kyc_account_number": "001234",
            "kyc_account_name": "Ada Worker",
            "kyc_bank": "TNM Mpamba",
        })
        secondary = replace(secondary, household_status="VERIFIED")
        service = HouseholdValidationUploadService()
        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=True),
            patch.object(service, "_kyc_permissions_granted", return_value=True),
            patch.object(service, "_set_kyc_correction_status") as correction,
            patch("individual.services.IndividualImportService") as import_service,
        ):
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(json_ext={"benefit_plan_code": "PWP"}),
                [primary, secondary],
                {"group-1": [primary, secondary]},
            )
        correction.assert_called_once_with("group-1")
        import_service.assert_not_called()
        self.assertIn("non-primary", warnings[0])

    def test_blank_kyc_groups_are_not_flagged_when_uploader_lacks_kyc_rights(self):
        blank = replace(self._uploaded_row(2, "member-1", True), household_status="VERIFIED")
        kyc = self._uploaded_row(3, "member-2", True)
        kyc.values["group_uuid"] = "group-2"
        kyc.values.update({"kyc_account_number": "001234"})
        kyc = replace(kyc, household_status="VERIFIED")
        service = HouseholdValidationUploadService()
        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=True),
            patch.object(service, "_kyc_permissions_granted", return_value=False),
            patch.object(service, "_set_kyc_correction_status") as correction,
        ):
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(json_ext={"benefit_plan_code": "PWP"}),
                [blank, kyc],
                {"group-1": [blank], "group-2": [kyc]},
            )
        correction.assert_not_called()
        self.assertIn("Household FORM-001", warnings[0])

    def test_existing_open_kyc_submission_skips_duplicate_with_warning(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values.update({
            "national_id": "NAT-001",
            "kyc_account_number": "001234",
            "kyc_account_name": "Ada Worker",
            "kyc_bank": "TNM Mpamba",
        })
        row = replace(row, household_status="VERIFIED")
        service = HouseholdValidationUploadService()
        member = SimpleNamespace(individual=SimpleNamespace(first_name="Ada", last_name="Worker"))
        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=True),
            patch.object(service, "_kyc_permissions_granted", return_value=True),
            patch.object(service, "_group", return_value=SimpleNamespace(id="group-1")),
            patch.object(service, "_group_individual", return_value=member),
            patch.object(
                service,
                "_open_kyc_submission_group_ids",
                return_value={"group-1"},
            ),
            patch.object(service, "_set_kyc_correction_status") as correction,
            patch("individual.services.IndividualImportService") as import_service,
        ):
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(json_ext={"benefit_plan_code": "PWP"}),
                [row], {"group-1": [row]},
            )
        correction.assert_not_called()
        import_service.assert_not_called()
        self.assertIn("already awaiting resolution", warnings[0])

    def test_blank_primary_name_marks_only_that_record_for_correction(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values.update({
            "national_id": "NAT-001",
            "kyc_account_number": "001234",
            "kyc_account_name": "Ada Worker",
            "kyc_bank": "TNM Mpamba",
        })
        row = replace(row, household_status="VERIFIED")
        service = HouseholdValidationUploadService()
        member = SimpleNamespace(individual=SimpleNamespace(first_name=" ", last_name="Worker"))
        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=True),
            patch.object(service, "_kyc_permissions_granted", return_value=True),
            patch.object(service, "_group", return_value=SimpleNamespace(id="group-1")),
            patch.object(service, "_group_individual", return_value=member),
            patch.object(service, "_set_kyc_correction_status") as correction,
        ):
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(json_ext={"benefit_plan_code": "PWP"}),
                [row], {"group-1": [row]},
            )
        correction.assert_called_once_with("group-1")
        self.assertIn("first or last name is missing", warnings[0])

    def test_kyc_submission_exception_is_isolated_after_validation_commit(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values.update({
            "national_id": "NAT-001",
            "kyc_account_number": "001234",
            "kyc_account_name": "Ada Worker",
            "kyc_bank": "TNM Mpamba",
        })
        row = replace(row, household_status="VERIFIED")
        blank_row = self._uploaded_row(3, "member-2", False)
        blank_row.values["group_uuid"] = "group-2"
        blank_row.values["form_number"] = "FORM-002"
        blank_row = replace(blank_row, household_status="VERIFIED")
        service = HouseholdValidationUploadService(user=MagicMock())
        member = SimpleNamespace(individual=SimpleNamespace(first_name="Ada", last_name="Worker"))
        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=True),
            patch.object(service, "_kyc_permissions_granted", return_value=True),
            patch.object(service, "_group", return_value=SimpleNamespace(id="group-1")),
            patch.object(service, "_group_individual", return_value=member),
            patch.object(service, "_open_kyc_submission_group_ids", return_value=set()),
            patch.object(service, "_active_kyc_provider_names", return_value={"TNM Mpamba"}),
            patch("workflow.services.WorkflowService.get_workflows", side_effect=RuntimeError("workflow unavailable")),
            patch.object(service, "_set_kyc_correction_status") as correction,
        ):
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(json_ext={"benefit_plan_code": "PWP"}),
                [row, blank_row], {"group-1": [row], "group-2": [blank_row]},
            )
        correction.assert_not_called()
        self.assertIn("processing error", warnings[0])

    def test_missing_payment_providers_warn_without_marking_household_for_correction(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values.update({
            "national_id": "NAT-001", "kyc_account_number": "001234",
            "kyc_account_name": "Ada Worker", "kyc_bank": "TNM Mpamba",
        })
        row = replace(row, household_status="VERIFIED")
        service = HouseholdValidationUploadService()
        member = SimpleNamespace(individual=SimpleNamespace(first_name="Ada", last_name="Worker"))
        with (
            patch("household_validation.services.kyc_workbook_enabled", return_value=True),
            patch.object(service, "_kyc_permissions_granted", return_value=True),
            patch.object(service, "_group", return_value=SimpleNamespace(id="group-1")),
            patch.object(service, "_group_individual", return_value=member),
            patch.object(service, "_open_kyc_submission_group_ids", return_value=set()),
            patch.object(service, "_active_kyc_provider_names", return_value=None),
            patch.object(service, "_set_kyc_correction_status") as correction,
        ):
            warnings = service._submit_workbook_kyc(
                SimpleNamespace(json_ext={"benefit_plan_code": "PWP"}),
                [row], {"group-1": [row]},
            )
        correction.assert_not_called()
        self.assertIn("no active payment providers", warnings[0])

    def test_configured_national_id_requirement_accepts_stored_individual_id(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values["national_id"] = None
        parsed = WorkbookParseResult(rows=[row])
        batch = SimpleNamespace(json_ext={"benefit_plan_code": "PWP"})
        group_individual = SimpleNamespace(
            individual=SimpleNamespace(json_ext={"national_id": "NAT-001"})
        )
        service = HouseholdValidationUploadService()

        with patch.object(service, "_resolve_row", return_value=([], None, group_individual, None)):
            validated = service._validate_primary_worker_national_ids(parsed, batch)

        self.assertEqual(validated.rows, [row])
        self.assertEqual(validated.errors, [])

    def test_configured_national_id_requirement_rejects_when_upload_and_registry_are_blank(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values["national_id"] = None
        parsed = WorkbookParseResult(rows=[row])
        batch = SimpleNamespace(json_ext={"benefit_plan_code": "PWP"})
        group_individual = SimpleNamespace(individual=SimpleNamespace(json_ext={}))
        service = HouseholdValidationUploadService()

        with patch.object(service, "_resolve_row", return_value=([], None, group_individual, None)):
            validated = service._validate_primary_worker_national_ids(parsed, batch)

        self.assertEqual(validated.rows, [])
        self.assertEqual(
            validated.errors,
            ["Row 2: national_id is required for the selected primary worker"],
        )
        self.assertEqual(
            validated.invalid_rows[0].error_code,
            "PRIMARY_WORKER_NATIONAL_ID_REQUIRED",
        )
        self.assertEqual(validated.invalid_group_keys, frozenset({"group-1"}))

    def test_unconfigured_programme_fails_configuration_validation(self):
        row = self._uploaded_row(2, "member-1", True)
        parsed = WorkbookParseResult(rows=[row])
        batch = SimpleNamespace(json_ext={"benefit_plan_code": "OTHER"})
        service = HouseholdValidationUploadService()

        with self.assertRaises(ValidationError):
            service._validate_primary_worker_national_ids(parsed, batch)

    def test_missing_programme_code_uses_pwp_national_id_requirement(self):
        row = self._uploaded_row(2, "member-1", True)
        row.values["national_id"] = None
        parsed = WorkbookParseResult(rows=[row])
        group_individual = SimpleNamespace(individual=SimpleNamespace(json_ext={}))
        service = HouseholdValidationUploadService()

        with patch.object(service, "_resolve_row", return_value=([], None, group_individual, None)):
            validated = service._validate_primary_worker_national_ids(parsed, None)

        self.assertEqual(validated.rows, [])
        self.assertEqual(
            validated.invalid_rows[0].error_code,
            PRIMARY_WORKER_NATIONAL_ID_REQUIRED,
        )

    def test_primary_worker_preflight_ignores_stored_value_for_blank_cell(self):
        group = self._group_with_primary_workers(True, False)
        rows = [
            self._uploaded_row(2, "member-1", None),
            self._uploaded_row(3, "member-2", True),
        ]
        service = HouseholdValidationUploadService()

        with (
            patch.object(service, "_group", return_value=group),
            patch.object(service, "_structural_errors", return_value=[]),
        ):
            rejections = service._primary_worker_rejections(rows)

        self.assertEqual(rejections, {})

    def test_primary_worker_preflight_accepts_explicit_worker_transfer(self):
        group = self._group_with_primary_workers(True, False)
        rows = [
            self._uploaded_row(2, "member-1", False),
            self._uploaded_row(3, "member-2", True),
        ]
        service = HouseholdValidationUploadService()

        with (
            patch.object(service, "_group", return_value=group),
            patch.object(service, "_structural_errors", return_value=[]),
        ):
            rejections = service._primary_worker_rejections(rows)

        self.assertEqual(rejections, {})

    def test_primary_worker_status_is_verified_with_exactly_one_worker(self):
        service = HouseholdValidationUploadService()
        rows = [self._uploaded_row(2, "member-1", True)]

        with patch.object(
            service,
            "_projected_primary_workers",
            return_value={"member-1": True, "member-2": False},
        ):
            statuses = service._primary_worker_verification_statuses(
                rows,
                eligible_group_keys={"group-1"},
            )

        self.assertEqual(statuses, {"group-1": True})

    def test_primary_worker_status_is_not_verified_without_a_worker(self):
        service = HouseholdValidationUploadService()
        rows = [self._uploaded_row(2, "member-1", False)]

        with patch.object(
            service,
            "_projected_primary_workers",
            return_value={"member-1": False, "member-2": False},
        ):
            statuses = service._primary_worker_verification_statuses(
                rows,
                eligible_group_keys={"group-1"},
            )

        self.assertEqual(statuses, {"group-1": False})

    def test_primary_worker_status_skips_rejected_household(self):
        service = HouseholdValidationUploadService()
        rows = [self._uploaded_row(2, "member-1", True)]

        statuses = service._primary_worker_verification_statuses(
            rows,
            eligible_group_keys={"group-1"},
            rejected_group_keys={"group-1"},
        )

        self.assertEqual(statuses, {})

    def test_primary_worker_preflight_ignores_ineligible_households(self):
        group = self._group_with_primary_workers(True, False)
        rows = [
            UploadedValidationRow(
                row_number=2,
                values={
                    "group_uuid": "group-1",
                    "member_uuid": "member-2",
                    "form_number": "FORM-001",
                },
                verified=None,
                primary_worker=True,
                validation_date=None,
                project_name=None,
                project_id=None,
                notes=None,
            ),
        ]
        service = HouseholdValidationUploadService()

        with patch.object(service, "_group", return_value=group):
            rejections = service._primary_worker_rejections(
                rows,
                eligible_group_keys=set(),
            )

        self.assertEqual(rejections, {})

    @patch("household_validation.services.parse_validation_workbook")
    def test_dry_run_reports_unique_rejected_household_without_writes(
        self,
        parse_workbook_mock,
    ):
        rows = [
            self._uploaded_row(2, "member-1", True),
            self._uploaded_row(3, "member-2", True),
        ]
        parse_workbook_mock.return_value = SimpleNamespace(
            rows=rows,
            rows_read=2,
            errors=[],
        )
        group = self._group_with_primary_workers(False, False)
        service = HouseholdValidationUploadService()

        with (
            patch.object(service, "_group", return_value=group),
            patch.object(service, "_structural_errors", return_value=[]),
            patch.object(service, "_get_or_create_batch") as create_batch_mock,
        ):
            result = service.upload(b"workbook", dry_run=True)

        self.assertEqual(result["households_with_multiple_primary_workers"], 1)
        self.assertEqual(result["participants_rejected"], 2)
        self.assertEqual(result["participants_not_verified"], 0)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["error_messages"], [])
        create_batch_mock.assert_not_called()

    @patch("household_validation.services.parse_validation_workbook")
    def test_dry_run_keeps_parse_errors_separate_from_rejections(
        self,
        parse_workbook_mock,
    ):
        rows = [
            self._uploaded_row(2, "member-1", True),
            self._uploaded_row(3, "member-2", True),
        ]
        parse_workbook_mock.return_value = SimpleNamespace(
            rows=rows,
            rows_read=2,
            errors=["Row 2: invalid value"],
            error_row_numbers=frozenset({2}),
        )
        group = self._group_with_primary_workers(False, False)
        service = HouseholdValidationUploadService()

        with (
            patch.object(service, "_group", return_value=group),
            patch.object(service, "_structural_errors", return_value=[]),
        ):
            result = service.upload(b"workbook", dry_run=True)

        self.assertEqual(result["participants_rejected"], 2)
        self.assertEqual(result["errors"], 1)

    def test_primary_worker_rejection_explains_reason(self):
        service = HouseholdValidationUploadService()
        uploaded_row = self._uploaded_row(2, "member-1", True)

        with (
            patch.object(service, "_group", return_value=None),
            patch.object(service, "_group_individual", return_value=None),
            patch.object(service, "_project", return_value=None),
            patch.object(service, "_save_batch_row") as save_row_mock,
        ):
            service._save_primary_worker_rejection(
                uploaded_row,
                batch=MagicMock(),
            )

        self.assertEqual(
            save_row_mock.call_args.kwargs["error_message"],
            "household has more than one primary worker",
        )
        self.assertEqual(
            save_row_mock.call_args.kwargs["error_code"],
            "MULTIPLE_PRIMARY_WORKERS",
        )
        self.assertEqual(
            save_row_mock.call_args.kwargs["status"],
            HouseholdValidationBatchRow.Status.REJECTED,
        )
        self.assertEqual(
            save_row_mock.call_args.kwargs["uploaded_row"].participant_status,
            "REJECTED",
        )

    @patch("household_validation.services.HouseholdValidationBatchRow")
    def test_saved_rows_are_scoped_to_current_upload_attempt(self, batch_row_mock):
        service = HouseholdValidationUploadService()
        service._upload_attempt_id = uuid4()

        service._save_batch_row(
            batch=MagicMock(),
            uploaded_row=self._uploaded_row(2, "member-1", True),
        )

        self.assertEqual(
            batch_row_mock.call_args.kwargs["upload_attempt_id"],
            service._upload_attempt_id,
        )

    @patch("household_validation.services.parse_validation_workbook")
    def test_upload_rejects_every_row_without_partial_household_updates(
        self,
        parse_workbook_mock,
    ):
        rows = [
            self._uploaded_row(2, "member-1", True),
            self._uploaded_row(3, "member-2", True),
        ]
        parse_workbook_mock.return_value = SimpleNamespace(
            rows=rows,
            rows_read=2,
            errors=[],
        )
        group = self._group_with_primary_workers(False, False)
        batch = MagicMock()
        batch.id = "batch-1"
        service = HouseholdValidationUploadService()

        with (
            patch.object(service, "_group", return_value=group),
            patch.object(service, "_structural_errors", return_value=[]),
            patch.object(service, "_get_or_create_batch", return_value=batch),
            patch.object(
                service,
                "_save_primary_worker_rejection",
            ) as reject_mock,
            patch.object(service, "_apply_row") as apply_row_mock,
            patch(
                "household_validation.services.transaction.atomic",
                return_value=nullcontext(),
            ),
        ):
            result = service.upload(b"workbook")

        self.assertEqual(result["households_with_multiple_primary_workers"], 1)
        self.assertEqual(result["participants_rejected"], 2)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["households_verified"], 0)
        self.assertEqual(result["households_not_verified"], 0)
        self.assertEqual(result["batch_id"], "batch-1")
        self.assertEqual(result["upload_attempt_id"], service._upload_attempt_id)
        self.assertIsNotNone(result["upload_attempt_id"])
        self.assertEqual(reject_mock.call_count, 2)
        apply_row_mock.assert_not_called()

    @patch("household_validation.services.transaction.atomic", side_effect=lambda: nullcontext())
    @patch("household_validation.services.IndividualService")
    @patch("household_validation.services.GroupIndividualService")
    def test_primary_worker_update_preserves_json_and_recipient_type(
        self,
        service_class_mock,
        individual_service_mock,
        atomic_mock,
    ):
        group_individual = SimpleNamespace(
            id="membership-1",
            group_id="group-1",
            recipient_type="SECONDARY",
            json_ext={"existing": "value"},
            individual=SimpleNamespace(id="member-1", json_ext={"individual_key": "keep"}),
        )
        service_class_mock.return_value.update.return_value = {"success": True}
        individual_service_mock.return_value.update.return_value = {"success": True}

        service = HouseholdValidationUploadService()
        service._apply_primary_worker(group_individual, True)
        service._apply_primary_worker(group_individual, False)

        service_class_mock.return_value.update.assert_has_calls(
            [
                call(
                    {
                        "id": "membership-1",
                        "group_id": "group-1",
                        "json_ext": {
                            "existing": "value",
                            "primary_worker": True,
                        },
                    }
                ),
                call(
                    {
                        "id": "membership-1",
                        "group_id": "group-1",
                        "json_ext": {
                            "existing": "value",
                            "primary_worker": False,
                        },
                    }
                ),
            ]
        )
        self.assertEqual(group_individual.recipient_type, "SECONDARY")
        self.assertIs(group_individual.individual.json_ext["primary_worker"], False)
        self.assertEqual(group_individual.individual.json_ext["individual_key"], "keep")

    @patch("household_validation.services.IndividualService")
    def test_national_id_update_preserves_individual_json(self, service_class_mock):
        individual = SimpleNamespace(
            id="individual-1",
            json_ext={"existing": "value", "national_id": "OLD-001"},
        )
        group_individual = SimpleNamespace(individual=individual)
        service = HouseholdValidationUploadService()

        service._apply_national_id(group_individual, " NEW-002 ")

        service_class_mock.return_value.update.assert_called_once_with(
            {
                "id": "individual-1",
                "json_ext": {
                    "existing": "value",
                    "national_id": "NEW-002",
                },
            }
        )

    def test_apply_row_counts_changed_national_id_as_participant_update(self):
        group = SimpleNamespace(id="group-1")
        group_individual = SimpleNamespace(
            individual=SimpleNamespace(
                id="individual-1",
                json_ext={"national_id": "OLD-001"},
            ),
        )
        uploaded_row = UploadedValidationRow(
            row_number=2,
            values={
                "group_uuid": "group-1",
                "member_uuid": "member-1",
                "form_number": "FORM-001",
                "national_id": "NEW-002",
            },
            verified=None,
            primary_worker=None,
            validation_date=None,
            project_name=None,
            project_id=None,
            notes=None,
        )
        service = HouseholdValidationUploadService()

        with (
            patch.object(
                service,
                "_resolve_row",
                return_value=([], group, group_individual, None),
            ),
            patch.object(service, "_apply_national_id") as apply_national_id_mock,
            patch.object(service, "_save_batch_row") as save_row_mock,
        ):
            errors, participant_updated = service._apply_row(
                uploaded_row,
                batch=MagicMock(),
                upload_date=date.today(),
                uploaded_at=datetime.now(),
                allow_participant_update=True,
            )

        self.assertEqual(errors, [])
        self.assertTrue(participant_updated)
        apply_national_id_mock.assert_called_once_with(
            group_individual,
            "NEW-002",
        )
        self.assertEqual(
            save_row_mock.call_args.kwargs["status"],
            HouseholdValidationBatchRow.Status.APPLIED,
        )

    def test_apply_row_keeps_stored_national_id_when_upload_cell_is_blank(self):
        group = SimpleNamespace(id="group-1")
        group_individual = SimpleNamespace(
            individual=SimpleNamespace(id="individual-1", json_ext={"national_id": "OLD-001"}),
        )
        uploaded_row = UploadedValidationRow(
            row_number=2,
            values={
                "group_uuid": "group-1",
                "member_uuid": "member-1",
                "form_number": "FORM-001",
                "national_id": None,
            },
            verified=None,
            primary_worker=None,
            validation_date=None,
            project_name=None,
            project_id=None,
            notes=None,
        )
        service = HouseholdValidationUploadService()

        with (
            patch.object(service, "_resolve_row", return_value=([], group, group_individual, None)),
            patch.object(service, "_apply_national_id") as apply_national_id_mock,
            patch.object(service, "_save_batch_row"),
        ):
            _, participant_updated = service._apply_row(
                uploaded_row,
                batch=MagicMock(),
                upload_date=date.today(),
                uploaded_at=datetime.now(),
                allow_participant_update=True,
            )

        self.assertFalse(participant_updated)
        apply_national_id_mock.assert_not_called()

    def test_apply_row_preserves_primary_worker_for_blank_cell(self):
        group = SimpleNamespace(id="group-1")
        group_individual = SimpleNamespace(
            individual_id="member-1",
            json_ext={"primary_worker": True},
        )
        service = HouseholdValidationUploadService()

        def uploaded_row(primary_worker):
            return UploadedValidationRow(
                row_number=2,
                values={
                    "group_uuid": "group-1",
                    "member_uuid": "member-1",
                    "form_number": "FORM-001",
                },
                verified=None,
                primary_worker=primary_worker,
                validation_date=None,
                project_name=None,
                project_id=None,
                notes=None,
            )

        with (
            patch.object(service, "_group", return_value=group),
            patch.object(
                service,
                "_group_individual",
                return_value=group_individual,
            ),
            patch.object(service, "_project", return_value=None),
            patch.object(service, "_structural_errors", return_value=[]),
            patch.object(service, "_apply_primary_worker") as apply_worker_mock,
            patch.object(service, "_save_batch_row") as save_row_mock,
        ):
            unchanged_errors, unchanged = service._apply_row(
                uploaded_row(True),
                batch=MagicMock(),
                upload_date=date.today(),
                uploaded_at=datetime.now(),
                allow_participant_update=True,
            )
            blank_errors, blank = service._apply_row(
                uploaded_row(None),
                batch=MagicMock(),
                upload_date=date.today(),
                uploaded_at=datetime.now(),
                allow_participant_update=True,
            )

        self.assertEqual(unchanged_errors, [])
        self.assertFalse(unchanged)
        self.assertEqual(blank_errors, [])
        self.assertFalse(blank)
        apply_worker_mock.assert_not_called()
        self.assertEqual(
            [
                recorded_call.kwargs["status"]
                for recorded_call in save_row_mock.call_args_list
            ],
            [
                HouseholdValidationBatchRow.Status.SKIPPED,
                HouseholdValidationBatchRow.Status.SKIPPED,
            ],
        )

    @patch("household_validation.services.GroupIndividual.objects.select_for_update")
    def test_replace_primary_worker_clears_old_worker_before_assigning_new_one(
        self,
        select_for_update_mock,
    ):
        previous_worker = SimpleNamespace(
            individual_id="member-1",
            json_ext={"primary_worker": True},
            individual=SimpleNamespace(json_ext={"primary_worker": True}),
        )
        selected_worker = SimpleNamespace(
            individual_id="member-2",
            json_ext={"primary_worker": False},
            individual=SimpleNamespace(json_ext={"primary_worker": False}),
        )
        other_member = SimpleNamespace(
            individual_id="member-3",
            json_ext={"primary_worker": False},
            individual=SimpleNamespace(json_ext={"primary_worker": False}),
        )
        select_for_update_mock.return_value.filter.return_value.select_related.return_value = [
            previous_worker,
            selected_worker,
            other_member,
        ]
        rows = [
            self._uploaded_row(2, "member-1", None),
            self._uploaded_row(3, "member-2", True),
        ]
        service = HouseholdValidationUploadService()

        with (
            patch.object(service, "_group", return_value=SimpleNamespace(id="group-1")),
            patch.object(service, "_apply_primary_worker") as apply_worker_mock,
        ):
            changed = service._replace_primary_worker(rows)

        self.assertTrue(changed)
        self.assertEqual(
            apply_worker_mock.call_args_list,
            [
                call(previous_worker, False),
                call(selected_worker, True),
            ],
        )

    def test_unchanged_household_preserves_existing_verification_date(self):
        group = SimpleNamespace(
            json_ext={
                "validation_status": "VERIFIED",
                "last_verified_date": "2026-09-10",
                "validation_project_id": None,
                "validation_project_name": None,
                "validation_project_selection_type": PROJECT_SELECTION_TYPE_INTENT,
                "validation_notes": None,
            },
            save=MagicMock(),
        )
        uploaded_row = self._uploaded_row(2, "member-1", True)
        uploaded_row = replace(uploaded_row, verified=True)
        service = HouseholdValidationUploadService()

        changed = service._apply_group_validation_if_changed(
            group=group,
            uploaded_row=uploaded_row,
            project=None,
            upload_date=date(2026, 9, 11),
            uploaded_at=datetime(2026, 9, 11, 9, 0),
        )

        self.assertFalse(changed)
        self.assertEqual(group.json_ext["last_verified_date"], "2026-09-10")
        group.save.assert_not_called()

    def test_apply_row_does_not_update_participant_without_accepted_validation(self):
        group = SimpleNamespace(id="group-1")
        group_individual = SimpleNamespace(
            individual_id="member-1",
            json_ext={"primary_worker": False},
        )
        uploaded_row = UploadedValidationRow(
            row_number=2,
            values={
                "group_uuid": "group-1",
                "member_uuid": "member-1",
                "form_number": "FORM-001",
            },
            verified=None,
            primary_worker=True,
            validation_date=None,
            project_name=None,
            project_id=None,
            notes=None,
        )
        service = HouseholdValidationUploadService()

        with (
            patch.object(service, "_group", return_value=group),
            patch.object(service, "_group_individual", return_value=group_individual),
            patch.object(service, "_project", return_value=None),
            patch.object(service, "_structural_errors", return_value=[]),
            patch.object(service, "_apply_primary_worker") as apply_worker_mock,
            patch.object(service, "_save_batch_row") as save_row_mock,
        ):
            errors, participant_updated = service._apply_row(
                uploaded_row,
                batch=MagicMock(),
                upload_date=date.today(),
                uploaded_at=datetime.now(),
            )

        self.assertEqual(errors, [])
        self.assertFalse(participant_updated)
        apply_worker_mock.assert_not_called()
        self.assertEqual(
            save_row_mock.call_args.kwargs["status"],
            HouseholdValidationBatchRow.Status.SKIPPED,
        )

    def test_only_valid_rows_enable_household_participant_updates(self):
        verified_row = self._uploaded_row(2, "member-1", True)
        unverified_row = UploadedValidationRow(
            row_number=3,
            values={
                "group_uuid": "group-2",
                "member_uuid": "member-2",
                "form_number": "FORM-002",
            },
            verified=None,
            primary_worker=True,
            validation_date=None,
            project_name=None,
            project_id=None,
            notes=None,
        )
        invalid_verified_row = UploadedValidationRow(
            row_number=4,
            values={
                "group_uuid": "group-3",
                "member_uuid": "member-3",
                "form_number": "FORM-003",
            },
            verified=True,
            primary_worker=True,
            validation_date=None,
            project_name=None,
            project_id=None,
            notes=None,
        )
        service = HouseholdValidationUploadService()

        with patch.object(
            service,
            "_resolve_row",
            side_effect=[
                ([], MagicMock(), MagicMock(), None),
                ([], MagicMock(), MagicMock(), None),
                (["Row 4: member was not found in group"], None, None, None),
            ],
        ):
            accepted = service._accepted_validation_group_keys(
                [verified_row, unverified_row, invalid_verified_row]
            )

        self.assertEqual(accepted, {"group-1", "group-2"})

    @patch("household_validation.services.parse_validation_workbook")
    def test_upload_counts_only_national_id_updates(self, parse_workbook_mock):
        rows = [
            self._uploaded_row(2, "member-1", True),
            self._uploaded_row(3, "member-2", False),
            self._uploaded_row(4, "member-3", None),
        ]
        parse_workbook_mock.return_value = SimpleNamespace(
            rows=rows,
            rows_read=3,
            errors=[],
        )
        batch = MagicMock(id="batch-1")
        service = HouseholdValidationUploadService()

        with (
            patch.object(service, "_accepted_validation_group_keys", return_value={"group-1"}),
            patch.object(service, "_primary_worker_rejections", return_value={}),
            patch.object(
                service,
                "_primary_worker_verification_statuses",
                return_value={"group-1": True},
            ),
            patch.object(service, "_replace_primary_worker"),
            patch.object(service, "_apply_group_validation_if_changed"),
            patch.object(service, "_get_or_create_batch", return_value=batch),
            patch.object(
                service,
                "_apply_row",
                side_effect=[([], False), ([], True), ([], False)],
            ),
            patch(
                "household_validation.services.transaction.atomic",
                return_value=nullcontext(),
            ),
        ):
            result = service.upload(b"workbook")

        self.assertEqual(result["participant_updates"], 1)
        self.assertEqual(result["households_verified"], 1)
        # member-1 (True) and member-2 (False) are both answered -> VERIFIED;
        # member-3 (None/blank) is the only NOT_VERIFIED participant.
        self.assertEqual(result["participants_verified"], 2)
        self.assertEqual(result["participants_not_verified"], 1)
        self.assertEqual(result["households_not_verified"], 0)

    @patch("household_validation.services.parse_validation_workbook")
    def test_parser_error_prevents_updates_for_the_whole_household(
        self,
        parse_workbook_mock,
    ):
        row = self._uploaded_row(2, "member-1", True)
        invalid_row = self._uploaded_row(3, "member-2", True)
        national_id_error = (
            "Row 3: Please fill in a valid national_id for the selected primary worker"
        )
        parse_workbook_mock.return_value = SimpleNamespace(
            rows=[row],
            invalid_rows=[
                InvalidWorkbookRow(
                    uploaded_row=invalid_row,
                    errors=[national_id_error],
                    error_code=PRIMARY_WORKER_NATIONAL_ID_REQUIRED,
                ),
            ],
            rows_read=2,
            errors=[national_id_error],
            invalid_group_keys=frozenset({"group-1"}),
        )
        batch = MagicMock(id="batch-1")
        service = HouseholdValidationUploadService()

        with (
            patch.object(
                service,
                "_accepted_validation_group_keys",
                return_value={"group-1"},
            ),
            patch.object(
                service,
                "_primary_worker_rejections",
                return_value={},
            ) as rejection_mock,
            patch.object(service, "_get_or_create_batch", return_value=batch),
            patch.object(service, "_replace_primary_worker") as replace_worker_mock,
            patch.object(service, "_apply_row", return_value=([], False)),
            patch.object(service, "_apply_group_validation_if_changed"),
            patch.object(service, "_save_batch_row") as save_batch_row_mock,
            patch.object(service, "_resolve_row", return_value=([], None, None, None)),
            patch(
                "household_validation.services.transaction.atomic",
                return_value=nullcontext(),
            ),
        ):
            result = service.upload(b"workbook")

        self.assertEqual(
            rejection_mock.call_args.kwargs["eligible_group_keys"],
            set(),
        )
        replace_worker_mock.assert_not_called()
        save_batch_row_mock.assert_called_once_with(
            batch,
            invalid_row,
            group=None,
            group_individual=None,
            project=None,
            status=HouseholdValidationBatchRow.Status.ERROR,
            error_message=national_id_error,
            error_code=PRIMARY_WORKER_NATIONAL_ID_REQUIRED,
        )
        self.assertEqual(result["rows_read"], 2)
        self.assertEqual(result["households_verified"], 0)
        self.assertEqual(result["participants_verified"], 0)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(
            result["error_codes"],
            [PRIMARY_WORKER_NATIONAL_ID_REQUIRED],
        )

    @patch("household_validation.services.parse_validation_workbook")
    def test_upload_counts_only_successful_participants_as_not_verified(
        self,
        parse_workbook_mock,
    ):
        # member-1/2 have blank (unanswered) primary_worker cells, so they
        # stay NOT_VERIFIED; member-3 is answered (False, which would count
        # as participant-VERIFIED -- but not household-VERIFIED, since that
        # still requires a Yes -- if it weren't excluded) but its row errors
        # out, proving errored rows are excluded from the counts entirely.
        rows = [
            self._uploaded_row(2, "member-1", None),
            self._uploaded_row(3, "member-2", None),
            self._uploaded_row(4, "member-3", False),
        ]
        parse_workbook_mock.return_value = SimpleNamespace(
            rows=rows,
            rows_read=3,
            errors=[],
        )
        batch = MagicMock(id="batch-1")
        service = HouseholdValidationUploadService()

        with (
            patch.object(service, "_accepted_validation_group_keys", return_value={"group-1"}),
            patch.object(service, "_primary_worker_rejections", return_value={}),
            patch.object(
                service,
                "_primary_worker_verification_statuses",
                return_value={"group-1": False},
            ),
            patch.object(service, "_replace_primary_worker") as replace_worker_mock,
            patch.object(service, "_apply_group_validation_if_changed"),
            patch.object(service, "_get_or_create_batch", return_value=batch),
            patch.object(
                service,
                "_apply_row",
                side_effect=[([], False), ([], False), (["invalid row"], False)],
            ),
            patch(
                "household_validation.services.transaction.atomic",
                return_value=nullcontext(),
            ),
        ):
            result = service.upload(b"workbook")

        self.assertEqual(result["households_verified"], 0)
        self.assertEqual(result["participants_verified"], 0)
        self.assertEqual(result["households_not_verified"], 1)
        self.assertEqual(result["participants_not_verified"], 2)
        self.assertEqual(result["participants_rejected"], 0)
        self.assertEqual(result["errors"], 1)
        replace_worker_mock.assert_not_called()

    @patch("household_validation.services.parse_validation_workbook")
    def test_upload_summary_uses_explicit_workbook_primary_workers(
        self,
        parse_workbook_mock,
    ):
        household_workers = {
            "group-1": [True],
            "group-2": [True, None],
            "group-3": [True, True, None],
            "group-4": [True, None],
            "group-5": [None, None],
            "group-6": [True],
            "group-7": [None, True],
            "group-8": [None, True],
        }
        rows = []
        row_number = 2
        for group_key, primary_workers in household_workers.items():
            for member_number, primary_worker in enumerate(
                primary_workers,
                start=1,
            ):
                row = self._uploaded_row(
                    row_number,
                    f"{group_key}-member-{member_number}",
                    primary_worker,
                )
                row.values["group_uuid"] = group_key
                rows.append(row)
                row_number += 1

        parse_workbook_mock.return_value = SimpleNamespace(
            rows=rows,
            rows_read=15,
            errors=[],
        )
        rejected = {
            "group-3": {
                "row_count": 3,
                "row_numbers": {5, 6, 7},
            }
        }
        statuses = {
            "group-1": True,
            "group-2": True,
            "group-4": True,
            "group-5": False,
            "group-6": True,
            "group-7": True,
            "group-8": True,
        }
        batch = MagicMock(id="batch-1")
        service = HouseholdValidationUploadService()

        with (
            patch.object(
                service,
                "_accepted_validation_group_keys",
                return_value=set(household_workers),
            ),
            patch.object(
                service,
                "_primary_worker_rejections",
                return_value=rejected,
            ),
            patch.object(
                service,
                "_primary_worker_verification_statuses",
                return_value=statuses,
            ),
            patch.object(service, "_replace_primary_worker") as replace_worker_mock,
            patch.object(service, "_apply_group_validation_if_changed"),
            patch.object(service, "_get_or_create_batch", return_value=batch),
            patch.object(service, "_save_primary_worker_rejection"),
            patch.object(service, "_apply_row", return_value=([], False)),
            patch(
                "household_validation.services.transaction.atomic",
                return_value=nullcontext(),
            ),
        ):
            result = service.upload(b"workbook")

        self.assertEqual(result["rows_read"], 15)
        self.assertEqual(result["participants_verified"], 6)
        self.assertEqual(result["participants_not_verified"], 6)
        self.assertEqual(result["participants_rejected"], 2)
        self.assertEqual(result["households_verified"], 6)
        self.assertEqual(result["households_not_verified"], 1)
        self.assertEqual(result["households_with_multiple_primary_workers"], 1)
        self.assertEqual(result["participant_updates"], 0)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(replace_worker_mock.call_count, 6)

    @patch("household_validation.services.Group.objects.filter")
    def test_group_lookup_prefetches_members_and_individuals(self, filter_mock):
        group = SimpleNamespace(id="group-1")
        filtered_queryset = MagicMock()
        location_queryset = MagicMock()
        prefetched_queryset = MagicMock()
        filter_mock.return_value = filtered_queryset
        filtered_queryset.select_related.return_value = location_queryset
        location_queryset.prefetch_related.return_value = prefetched_queryset
        prefetched_queryset.first.return_value = group

        service = HouseholdValidationUploadService()
        result = service._group("group-1")
        cached_result = service._group("group-1")

        self.assertIs(result, group)
        self.assertIs(cached_result, group)
        filter_mock.assert_called_once_with(id="group-1")
        filtered_queryset.select_related.assert_called_once_with("location")
        location_queryset.prefetch_related.assert_called_once_with(
            "groupindividuals__individual"
        )

    def test_group_individual_lookup_reuses_prefetched_members(self):
        member = SimpleNamespace(
            individual_id="individual-1",
            is_deleted=False,
        )
        group = SimpleNamespace(
            _prefetched_objects_cache={"groupindividuals": [member]},
        )
        service = HouseholdValidationUploadService()

        with patch(
            "household_validation.services.GroupIndividual.objects.filter"
        ) as filter_mock:
            result = service._group_individual("individual-1", group)

        self.assertIs(result, member)
        filter_mock.assert_not_called()

    @patch("household_validation.services.GroupIndividual.objects.filter")
    def test_group_individual_lookup_uses_exported_individual_id(
        self,
        filter_mock,
    ):
        group = SimpleNamespace(id="group-1")
        group_individual = SimpleNamespace(
            id="membership-1",
            individual_id="individual-1",
            group=group,
        )
        queryset = MagicMock()
        queryset.select_related.return_value.first.return_value = group_individual
        filter_mock.return_value = queryset

        result = HouseholdValidationUploadService()._group_individual(
            "individual-1",
            group=group,
        )

        self.assertIs(result, group_individual)
        filter_mock.assert_called_once_with(
            individual_id="individual-1",
            group=group,
            is_deleted=False,
        )
        queryset.select_related.assert_called_once_with("individual")

    def test_json_safe_converts_nested_dates_to_iso_strings(self):
        raw_row = {
            "member_dob": date(1963, 10, 21),
            "validation": {
                "validation_date": date(2026, 7, 29),
            },
        }

        serialized = _json_safe(raw_row)

        self.assertEqual(serialized["member_dob"], "1963-10-21")
        self.assertEqual(
            serialized["validation"]["validation_date"],
            "2026-07-29",
        )

    def test_build_validation_json_ext_persists_not_verified_status(self):
        uploaded_row = UploadedValidationRow(
            row_number=2,
            values={},
            verified=False,
            primary_worker=None,
            validation_date=date(2026, 7, 3),
            project_name="Road Works",
            project_id="project-1",
            notes="Not available",
        )

        json_ext = build_validation_json_ext(
            uploaded_row=uploaded_row,
            project=None,
            upload_date=date(2026, 7, 4),
            uploaded_at=SimpleNamespace(isoformat=lambda: "2026-07-04T09:00:00+00:00"),
            user_id="user-1",
        )

        self.assertEqual(json_ext["validation_status"], VALIDATION_STATUS_NOT_VERIFIED)
        self.assertEqual(json_ext["last_verified_date"], "2026-07-03")
        self.assertEqual(json_ext["validation_project_selection_type"], PROJECT_SELECTION_TYPE_INTENT)

    def test_member_structural_errors_detect_protected_field_tampering(self):
        group = SimpleNamespace(
            json_ext={
                "form_number": "FORM-001",
                "household_wealth_quintile": "Poorest",
            },
        )
        group_individual = SimpleNamespace(
            role="HEAD",
            recipient_type="PRIMARY",
            group=group,
            individual=SimpleNamespace(
                first_name="Ada",
                last_name="Worker",
                dob=date(1990, 1, 1),
                json_ext={
                    "gender": "Female",
                    "fit_for_work": True,
                    "national_id": "NAT-001",
                },
            ),
        )
        uploaded_row = UploadedValidationRow(
            row_number=2,
            values={
                "form_number": "FORM-999",
                "member_name": "Grace Worker",
                "national_id": "NAT-999",
                "member_gender": "Male",
                "member_dob": "1991-01-01",
                "member_age": "18",
                "fit_for_work": "NO",
                "relationship": "SPOUSE",
                "head": "NO",
                "household_wealth_quintile": "Richest",
            },
            verified=None,
            primary_worker=None,
            validation_date=None,
            project_name=None,
            project_id=None,
            notes=None,
        )

        errors = member_structural_errors(uploaded_row, group_individual)

        self.assertIn("Row 2: form_number does not match the household member", errors)
        self.assertIn("Row 2: member_name does not match the household member", errors)
        self.assertNotIn("Row 2: national_id does not match the household member", errors)
        self.assertIn("Row 2: member_gender does not match the household member", errors)
        self.assertIn("Row 2: fit_for_work does not match the household member", errors)
        self.assertIn("Row 2: relationship does not match the household member", errors)
        self.assertIn(
            "Row 2: household_wealth_quintile does not match the household member",
            errors,
        )

    def test_structural_errors_accept_integer_like_excel_ids(self):
        group = SimpleNamespace(
            json_ext={
                "form_number": "123456",
                "household_wealth_quintile": "Poorest",
            },
        )
        group_individual = SimpleNamespace(
            role="HEAD",
            recipient_type=None,
            group=group,
            individual=SimpleNamespace(
                first_name="Ada",
                last_name="Worker",
                dob=None,
                json_ext={
                    "fit_for_work": True,
                    "national_id": "123456",
                },
            ),
        )
        uploaded_row = UploadedValidationRow(
            row_number=2,
            values={
                "form_number": 123456.0,
                "national_id": 123456.0,
                "relationship": "HEAD",
                "household_wealth_quintile": "Poorest",
            },
            verified=None,
            primary_worker=None,
            validation_date=None,
            project_name=None,
            project_id=None,
            notes=None,
        )

        errors = member_structural_errors(uploaded_row, group_individual)

        self.assertNotIn(
            "Row 2: form_number does not match the household member",
            errors,
        )
        self.assertNotIn(
            "Row 2: national_id does not match the household member",
            errors,
        )

    def test_form_number_maps_to_group_without_using_group_code(self):
        group = SimpleNamespace(
            code="INTERNAL-GROUP-CODE",
            json_ext={},
        )
        group_individual = SimpleNamespace(
            role="HEAD",
            recipient_type=None,
            group=group,
            individual=SimpleNamespace(
                first_name="Ada",
                last_name="Worker",
                dob=None,
                json_ext={
                    "fit_for_work": True,
                    "form_number": "FORM-001",
                    "national_id": "NAT-001",
                },
            ),
        )
        group.groupindividuals = _FakeRelatedManager([group_individual])
        uploaded_row = UploadedValidationRow(
            row_number=2,
            values={
                "form_number": "FORM-001",
                "national_id": "NAT-001",
                "relationship": "HEAD",
            },
            verified=None,
            primary_worker=None,
            validation_date=None,
            project_name=None,
            project_id=None,
            notes=None,
        )

        errors = member_structural_errors(
            uploaded_row,
            group_individual,
            group=group,
        )

        self.assertNotIn(
            "Row 2: form_number does not match the household member",
            errors,
        )
        self.assertEqual(group.code, "INTERNAL-GROUP-CODE")

    def test_upload_wealth_validation_uses_head_before_first_member(self):
        other_member = self._wealth_member(
            "other",
            role="SPOUSE",
            fit_for_work=True,
            wealth_quintile="Richest",
        )
        head = self._wealth_member(
            "head",
            role="HEAD",
            fit_for_work=True,
            wealth_quintile="Poorer",
        )
        group = SimpleNamespace(
            json_ext={},
            groupindividuals=_FakeRelatedManager([other_member, head]),
        )
        other_member.group = group
        uploaded_row = UploadedValidationRow(
            row_number=2,
            values={
                "relationship": "SPOUSE",
                "household_wealth_quintile": "Poorer",
            },
            verified=None,
            primary_worker=None,
            validation_date=None,
            project_name=None,
            project_id=None,
            notes=None,
        )

        errors = member_structural_errors(uploaded_row, other_member)

        self.assertNotIn(
            "Row 2: household_wealth_quintile does not match "
            "the household member",
            errors,
        )

    def test_wealth_resolver_ignores_members_who_are_not_fit_for_work(self):
        ineligible_member = self._wealth_member(
            "ineligible",
            role="SPOUSE",
            fit_for_work=False,
            wealth_quintile="Richest",
        )
        eligible_member = self._wealth_member(
            "eligible",
            role="SON",
            fit_for_work=True,
            wealth_quintile="Middle",
        )
        group = SimpleNamespace(
            json_ext={},
            groupindividuals=_FakeRelatedManager(
                [ineligible_member, eligible_member]
            ),
        )

        self.assertEqual(get_household_wealth_quintile(group), "Middle")

    def test_pmt_score_resolver_ignores_members_who_are_not_fit_for_work(self):
        ineligible_member = self._wealth_member(
            "ineligible",
            role="SPOUSE",
            fit_for_work=False,
            wealth_quintile="Richest",
            pmt_score=9.9,
        )
        eligible_member = self._wealth_member(
            "eligible",
            role="SON",
            fit_for_work=True,
            wealth_quintile="Middle",
            pmt_score=-1.5,
        )
        group = SimpleNamespace(
            json_ext={},
            groupindividuals=_FakeRelatedManager(
                [ineligible_member, eligible_member]
            ),
        )

        self.assertEqual(get_household_pmt_score(group), -1.5)

    def test_export_selection_uses_shared_wealth_precedence(self):
        other_member = self._wealth_member(
            "other",
            role="SPOUSE",
            fit_for_work=True,
            wealth_quintile="Richest",
            pmt_score=9.9,
        )
        head = self._wealth_member(
            "head",
            role="HEAD",
            fit_for_work=True,
            wealth_quintile="Poorest",
            pmt_score=-2.1,
        )
        group = SimpleNamespace(
            id="group-1",
            code="HH-001",
            json_ext={},
            groupindividuals=_FakeRelatedManager([other_member, head]),
        )

        household = EligibleHouseholdSelectionService()._build_household(group)

        self.assertEqual(household.wealth_quintile, "Poorest")
        self.assertEqual(household.pmt_score, -2.1)

    def _wealth_member(self, member_id, role, fit_for_work, wealth_quintile, pmt_score=None):
        json_ext = {
            "fit_for_work": fit_for_work,
            "household_wealth_quintile": wealth_quintile,
        }
        if pmt_score is not None:
            json_ext["household_pmt_score"] = pmt_score
        individual = SimpleNamespace(
            id=f"individual-{member_id}",
            dob=date(1990, 1, 1),
            json_ext=json_ext,
        )
        return SimpleNamespace(
            id=f"membership-{member_id}",
            json_ext={},
            individual_id=individual.id,
            individual=individual,
            role=role,
            recipient_type=None,
        )

    def test_build_validation_error_report_writes_error_rows_csv(self):
        batch = SimpleNamespace(
            id="batch-1",
            rows=_FakeRows(
                [
                    SimpleNamespace(
                        row_number=2,
                        status="ERROR",
                        raw_row={
                            "form_number": "FORM-001",
                            "group_uuid": "group-1",
                            "member_uuid": "member-1",
                        },
                        error_message="form_number does not match",
                    )
                ]
            ),
        )

        report = build_validation_error_report_csv(batch.id, batch.rows.order_by("row_number"))

        self.assertIn("batch_id,row_number,status,form_number,group_uuid,member_uuid,error_message", report)
        self.assertIn("batch-1,2,ERROR,FORM-001,group-1,member-1,form_number does not match", report)

    def test_validation_error_report_excludes_legacy_rejection_rows(self):
        system_error = SimpleNamespace(
            row_number=2,
            status="ERROR",
            raw_row={
                "form_number": "FORM-001",
                "group_uuid": "group-1",
                "member_uuid": "member-1",
            },
            json_ext={},
            error_message="form_number does not match",
        )
        rejection = SimpleNamespace(
            row_number=3,
            status="ERROR",
            raw_row={
                "form_number": "FORM-002",
                "group_uuid": "group-2",
                "member_uuid": "member-2",
            },
            json_ext={"error_code": "MULTIPLE_PRIMARY_WORKERS"},
            error_message="household has more than one primary worker",
        )
        batch = SimpleNamespace(
            id="batch-1",
            rows=_FakeRows([system_error, rejection]),
        )

        report = build_validation_error_report(batch)

        self.assertIn("form_number does not match", report)
        self.assertNotIn("household has more than one primary worker", report)

    def test_error_report_uses_legacy_group_code_as_form_number(self):
        row = SimpleNamespace(
            row_number=2,
            status="ERROR",
            raw_row={
                "group_code": "LEGACY-001",
                "group_uuid": "group-1",
                "member_uuid": "member-1",
            },
            error_message="legacy upload error",
        )

        report = build_validation_error_report_csv("batch-1", [row])

        self.assertIn(
            "batch-1,2,ERROR,LEGACY-001,group-1,member-1,legacy upload error",
            report,
        )


class BusinessVerificationRulesTest(LegacyBusinessColumnsTestMixin, TestCase):
    def test_business_answers_no_longer_require_primary_worker(self):
        # Corrected behaviour: has_business (and the rest of PWP's extra
        # columns) are optional, informational fields -- entering them on a
        # non-Primary-Worker row is accepted, not a row error.
        fixture = ExcelValidationListExporterTest()
        workbook = ExcelValidationListExporter(
            fixture._selection_result(member_count=2), "batch-1", additional_columns=PWP_EXPORT_COLUMNS,
        ).export_workbook()
        sheet = workbook[VALIDATION_LIST_SHEET]
        fixture._cell(sheet, "primary_worker", 3).value = "NO"
        fixture._cell(sheet, HAS_BUSINESS_COLUMN, 3).value = "Yes"
        fixture._cell(sheet, BUSINESS_TYPE_COLUMN, 3).value = "Crop farming"
        fixture._cell(sheet, BUSINESS_DURATION_COLUMN, 3).value = 1
        content = ValidationUploadParserTest()._workbook_bytes(workbook)
        parsed = parse_validation_workbook(content)
        self.assertEqual(parsed.errors, [])
        self.assertNotIn("group-1", parsed.invalid_group_keys)

    def test_business_rejections_are_included_in_download(self):
        from household_validation.verification import BUSINESS_REJECTION_CODE

        rows = [SimpleNamespace(
            json_ext={"error_code": BUSINESS_REJECTION_CODE},
            error_message="business owner is not a primary worker",
            group_id="group-1", row_number=number,
            raw_row={"form_number": "FORM-001", "group_uuid": "group-1"},
        ) for number in (2, 3)]
        content, count = build_rejected_households_workbook_bytes(rows)
        sheet = load_workbook(BytesIO(content)).active
        self.assertEqual(count, 1)
        self.assertEqual(sheet.cell(2, 1).value, "FORM-001")
        self.assertEqual(sheet.cell(2, 3).value, "2, 3")
        self.assertEqual(sheet.cell(2, 4).value, rows[0].error_message)

    def test_completed_workbook_rules_match_dry_run_and_persistence(self):
        from household_validation.verification import VERIFIED, NOT_VERIFIED, REJECTED

        # business no longer affects VERIFIED status at all -- included here
        # only to prove it's still accepted/stored without changing the
        # expected statuses. Participant status is VERIFIED whenever
        # primary_worker is answered at all (Yes or No); household status
        # stays VERIFIED only once a primary worker is actually designated
        # (Yes), so the two diverge on a plain "No" answer.
        scenarios = (
            ("YES", "Yes", VERIFIED, VERIFIED),
            ("YES", "No", VERIFIED, VERIFIED),
            ("YES", None, VERIFIED, VERIFIED),
            ("NO", None, VERIFIED, NOT_VERIFIED),
            (None, None, NOT_VERIFIED, NOT_VERIFIED),
        )
        for worker, business, expected_participant, expected_household in scenarios:
            with self.subTest(worker=worker, business=business):
                workbook = ValidationUploadParserTest()._upload_workbook()
                sheet = workbook[VALIDATION_LIST_SHEET]
                columns = _all_columns()
                for column, value in (("primary_worker", worker), (HAS_BUSINESS_COLUMN, business)):
                    sheet.cell(2, columns.index(column) + 1, value)
                if worker == "YES":
                    sheet.cell(2, columns.index("national_id") + 1, "NAT-001")
                if business == "Yes":
                    sheet.cell(2, columns.index(BUSINESS_TYPE_COLUMN) + 1, "Crop farming")
                    sheet.cell(2, columns.index(BUSINESS_DURATION_COLUMN) + 1, 1)
                # Never trust status text or cached formula values supplied by the client.
                for column in ("participant_status", "household_status"):
                    sheet.cell(2, columns.index(column) + 1, "FORGED")
                content = ValidationUploadParserTest()._workbook_bytes(workbook)
                individual = SimpleNamespace(id="member-1", json_ext={})
                member = SimpleNamespace(
                    individual_id="member-1", individual=individual, is_deleted=False,
                    json_ext={},
                )
                group = SimpleNamespace(
                    id="group-1", json_ext={}, save=MagicMock(),
                    _prefetched_objects_cache={"groupindividuals": [member]},
                )
                service = HouseholdValidationUploadService()
                with (
                    patch.object(service, "_group", return_value=group),
                    patch.object(service, "_structural_errors", return_value=[]),
                    patch.object(service, "_get_or_create_batch",
                                 return_value=MagicMock(json_ext={"benefit_plan_code": "PWP"})) as batch,
                    patch.object(service, "_replace_primary_worker", return_value=False) as replace_worker,
                    patch.object(service, "_save_batch_row") as audit,
                    patch("household_validation.services.IndividualService") as individual_service,
                    patch("household_validation.services.transaction.atomic", return_value=nullcontext()),
                ):
                    dry_run = service.upload(content, dry_run=True)
                    batch.assert_not_called()
                    individual_service.assert_not_called()
                    result = service.upload(content)
                self.assertEqual(result["errors"], 0)
                for status, suffix in ((VERIFIED, "verified"), (NOT_VERIFIED, "not_verified"), (REJECTED, "rejected")):
                    self.assertEqual(result[f"participants_{suffix}"], int(expected_participant == status))
                    self.assertEqual(result[f"households_{suffix}"], int(expected_household == status))
                    self.assertEqual(dry_run[f"participants_{suffix}"], result[f"participants_{suffix}"])
                    self.assertEqual(dry_run[f"households_{suffix}"], result[f"households_{suffix}"])
                self.assertEqual(individual.json_ext["validation_status"], expected_participant)
                self.assertEqual(group.json_ext["validation_status"], expected_household)
                self.assertEqual(replace_worker.call_count, int(expected_household == VERIFIED))
                self.assertEqual(
                    audit.call_args.kwargs["status"],
                    HouseholdValidationBatchRow.Status.REJECTED if expected_household == REJECTED
                    else HouseholdValidationBatchRow.Status.APPLIED,
                )

    def test_rejection_takes_priority_in_household_with_mixed_members(self):
        from household_validation.verification import resolve_household_status

        self.assertEqual(resolve_household_status([True, False]), "VERIFIED")
        self.assertEqual(resolve_household_status([True, None]), "VERIFIED")
        self.assertEqual(resolve_household_status([False, None]), "NOT_VERIFIED")
        self.assertEqual(resolve_household_status([True, True]), "REJECTED")

    def test_export_has_protected_calculated_status_columns(self):
        workbook = ExcelValidationListExporter(
            ExcelValidationListExporterTest()._selection_result(), "batch-1",
        ).export_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        headers = [cell.value for cell in worksheet[1]]
        for column in ("participant_status", "household_status"):
            display_label = EXCEL_COLUMN_LABELS.get(column, column)
            cell = worksheet.cell(2, headers.index(display_label) + 1)
            self.assertEqual(cell.data_type, "f")
            self.assertTrue(cell.protection.locked)
        self.assertEqual(workbook.calculation.calcMode, "auto")


class PwpVerificationRulesTest(TestCase):
    def test_pwp_verification_depends_only_on_primary_worker(self):
        from household_validation.verification import resolve_participant_status, resolve_household_status

        # A member is VERIFIED once Primary Worker is answered at all (Yes or
        # No) -- they were checked on the ground, whether or not chosen as
        # the primary worker. Blank is the only NOT_VERIFIED case.
        for worker, expected in ((True, "VERIFIED"), (False, "VERIFIED"), (None, "NOT_VERIFIED")):
            with self.subTest(worker=worker):
                self.assertEqual(resolve_participant_status(worker), expected)

        # Household status stays keyed on an actual primary worker being
        # designated (Yes), not merely answered.
        for worker, expected in ((True, "VERIFIED"), (False, "NOT_VERIFIED"), (None, "NOT_VERIFIED")):
            with self.subTest(worker=worker):
                self.assertEqual(resolve_household_status([worker, False]), expected)
        self.assertEqual(resolve_household_status([True, True]), "REJECTED")

    def test_pwp_generated_workbook_upload_matches_dry_run_and_saved_statuses(self):
        fixture = ExcelValidationListExporterTest()
        for worker in ("YES", " yes ", "Y", "TRUE", "1", "NO", None):
            with self.subTest(worker=worker):
                # Household VERIFIED still requires an actually-designated
                # (Yes) primary worker; participant VERIFIED now just
                # requires the cell to be answered at all (Yes or No).
                verified = worker not in ("NO", None)
                answered = worker is not None
                expected = "VERIFIED" if verified else "NOT_VERIFIED"
                expected_participant = "VERIFIED" if answered else "NOT_VERIFIED"
                workbook = ExcelValidationListExporter(
                    fixture._selection_result(member_count=2), "batch-1",
                ).export_workbook()
                sheet = workbook[VALIDATION_LIST_SHEET]
                fixture._cell(sheet, "primary_worker").value = worker
                # Upload must recompute decisions, not trust status cells.
                for row in (2, 3):
                    for column in ("participant_status", "household_status"):
                        fixture._cell(sheet, column, row).value = "FORGED"
                content = ValidationUploadParserTest()._workbook_bytes(workbook)
                individuals = [SimpleNamespace(
                    id=f"member-{n}", json_ext={
                        "business_experience": "Yes", "business_period": 2, "primary_worker": False,
                    },
                ) for n in (1, 2)]
                members = [SimpleNamespace(
                    individual_id=individual.id, individual=individual, is_deleted=False,
                    json_ext={"primary_worker": False},
                ) for individual in individuals]
                group = SimpleNamespace(
                    id="group-1", json_ext={}, save=MagicMock(),
                    _prefetched_objects_cache={"groupindividuals": members},
                )
                service = HouseholdValidationUploadService()
                with (
                    patch.object(service, "_group", return_value=group),
                    patch.object(service, "_structural_errors", return_value=[]),
                    patch.object(service, "_get_or_create_batch",
                                 return_value=MagicMock(json_ext={"benefit_plan_code": "PWP"})) as batch,
                    patch.object(service, "_replace_primary_worker", return_value=False) as replace_worker,
                    patch.object(service, "_save_batch_row"),
                    patch("household_validation.services.IndividualService") as individual_service,
                    patch("household_validation.services.transaction.atomic", return_value=nullcontext()),
                ):
                    dry_run = service.upload(content, dry_run=True)
                    batch.assert_not_called()
                    individual_service.assert_not_called()
                    result = service.upload(content)
                self.assertEqual(result["errors"], 0, result["error_messages"])
                for key, count in {
                    "participants_verified": int(answered),
                    "participants_not_verified": 2 - int(answered),
                    "participants_rejected": 0,
                    "households_verified": int(verified),
                    "households_not_verified": int(not verified),
                    "households_rejected": 0,
                }.items():
                    self.assertEqual(result[key], count)
                    self.assertEqual(dry_run[key], count)
                self.assertEqual(individuals[0].json_ext["validation_status"], expected_participant)
                self.assertEqual(individuals[1].json_ext["validation_status"], "NOT_VERIFIED")
                self.assertEqual(group.json_ext["validation_status"], expected)
                self.assertEqual(replace_worker.call_count, int(verified))
                for individual in individuals:
                    self.assertEqual(individual.json_ext["business_experience"], "Yes")
                    self.assertEqual(individual.json_ext["business_period"], 2)

    def test_pwp_upload_rejects_multiple_primary_workers_without_updates(self):
        fixture = ExcelValidationListExporterTest()
        workbook = ExcelValidationListExporter(
            fixture._selection_result(member_count=2), "batch-1",
        ).export_workbook()
        sheet = workbook[VALIDATION_LIST_SHEET]
        for row in (2, 3):
            fixture._cell(sheet, "primary_worker", row).value = "YES"
        content = ValidationUploadParserTest()._workbook_bytes(workbook)
        members = [SimpleNamespace(
            individual_id=f"member-{n}", is_deleted=False,
            individual=SimpleNamespace(id=f"member-{n}", json_ext={}),
        ) for n in (1, 2)]
        group = SimpleNamespace(
            id="group-1", json_ext={},
            _prefetched_objects_cache={"groupindividuals": members},
        )
        service = HouseholdValidationUploadService()
        with (
            patch.object(service, "_group", return_value=group),
            patch.object(service, "_structural_errors", return_value=[]),
            patch.object(service, "_get_or_create_batch",
                         return_value=MagicMock(json_ext={"benefit_plan_code": "PWP"})),
            patch.object(service, "_save_primary_worker_rejection"),
            patch.object(service, "_apply_row") as apply_row,
            patch.object(service, "_replace_primary_worker") as replace_worker,
            patch("household_validation.services.transaction.atomic", return_value=nullcontext()),
        ):
            dry_run = service.upload(content, dry_run=True)
            result = service.upload(content)
        apply_row.assert_not_called()
        replace_worker.assert_not_called()
        for summary in (dry_run, result):
            self.assertEqual(summary["households_rejected"], 1)
            self.assertEqual(summary["participants_rejected"], 2)
            self.assertEqual(summary["households_verified"], 0)


class LocalDateTests(TestCase):
    """openIMIS runs with USE_TZ = False, so timezone.now() is naive.

    Passing a naive datetime to timezone.localdate()/localtime() raises
    ValueError("localtime() cannot be applied to a naive datetime"), which
    previously aborted every non-dry-run validation-list upload.
    """

    def test_naive_datetime_returns_its_date(self):
        naive = datetime(2026, 7, 29, 12, 27)
        self.assertIsNone(naive.tzinfo)
        self.assertEqual(_local_date(naive), date(2026, 7, 29))

    def test_aware_datetime_is_converted_to_local_date(self):
        aware = datetime(2026, 7, 29, 12, 27, tzinfo=datetime_timezone.utc)
        self.assertEqual(_local_date(aware), timezone.localtime(aware).date())


class _FakeRows:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, **kwargs):
        return self

    def order_by(self, *fields):
        return self.rows


RMEP_EXCLUDED = ["relationship", "marital_status", "fit_for_work", "pmt_score", "project"]


class ProgrammeWorkbookOptionsTest(TestCase):
    """excluded_export_columns and prefill_primary_worker programme rule keys."""

    def _exporter_test(self):
        return ExcelValidationListExporterTest()

    def _selection_result(self, primary_worker_index=None):
        result = self._exporter_test()._selection_result(member_count=2)
        if primary_worker_index is None:
            return result
        household = result.main[0].household
        members = [
            replace(member, primary_worker=index == primary_worker_index)
            for index, member in enumerate(household.eligible_members, start=1)
        ]
        return SelectionResult(
            main=[replace(result.main[0], household=replace(household, eligible_members=members))],
            reserve=[],
        )

    def test_rule_keys_are_validated(self):
        programme_rules({"RMEP": {"excluded_export_columns": RMEP_EXCLUDED, "prefill_primary_worker": True}})
        for rule, message in (
            ({"excluded_export_columns": ["national_id"]}, "not national_id"),
            ({"excluded_export_columns": "relationship"}, "must be a list"),
            ({"prefill_primary_worker": "yes"}, "must be a boolean"),
        ):
            with self.subTest(rule=rule), self.assertRaisesRegex(ValidationError, message):
                programme_rules({"RMEP": rule})

    def test_excluded_columns_are_left_out_with_the_project_id(self):
        exporter = ExcelValidationListExporter(
            self._selection_result(),
            "batch-1",
            projects=[SimpleNamespace(id="project-1", name="Road Works")],
            excluded_columns=excluded_export_columns({"excluded_export_columns": RMEP_EXCLUDED}),
        )
        worksheet = load_workbook(BytesIO(exporter.export_bytes()))[VALIDATION_LIST_SHEET]

        headers = [cell.value for cell in worksheet[1]]
        for column in [*RMEP_EXCLUDED, "project_id"]:
            self.assertNotIn(column, headers)
        self.assertEqual(headers, [
            EXCEL_COLUMN_LABELS.get(column, column)
            for column in _all_columns([]) if column not in {*RMEP_EXCLUDED, "project_id"}
        ])
        self.assertEqual(worksheet.max_row, 3)

    def test_primary_worker_is_prefilled_only_when_the_programme_asks(self):
        for prefill, expected in ((True, ["YES", None]), (False, [None, None])):
            with self.subTest(prefill=prefill):
                worksheet = ExcelValidationListExporter(
                    self._selection_result(primary_worker_index=1), "batch-1", prefill_primary_worker=prefill,
                ).export_workbook()[VALIDATION_LIST_SHEET]
                column = [cell.value for cell in worksheet[1]].index(EXCEL_COLUMN_LABELS["primary_worker"]) + 1
                self.assertEqual([worksheet.cell(row, column).value for row in (2, 3)], expected)

    def test_upload_accepts_a_workbook_without_the_programme_excluded_columns(self):
        parser_test = ValidationUploadParserTest()
        workbook = parser_test._upload_workbook()
        worksheet = workbook[VALIDATION_LIST_SHEET]
        for column in sorted(
            (index for index, cell in enumerate(worksheet[1], start=1)
             if cell.value in {*RMEP_EXCLUDED, "project_id"}),
            reverse=True,
        ):
            worksheet.delete_cols(column)
        content = parser_test._workbook_bytes(workbook)
        rules = {"RMEP": {"excluded_export_columns": RMEP_EXCLUDED}, "PWP": {}}

        with patch.object(HouseholdValidationConfig, "program_eligibility_rules", rules):
            for code, expect_ok in (("RMEP", True), ("PWP", False)):
                with self.subTest(code=code), patch(
                    "household_validation.upload.resolve_household_batch",
                    return_value=(None, SimpleNamespace(json_ext={"benefit_plan_code": code}, generated_at=True)),
                ), patch("household_validation.upload._column_registry", return_value={}):
                    parsed = parse_validation_workbook(content)
                    if expect_ok:
                        self.assertEqual(parsed.errors, [])
                        self.assertEqual(parsed.rows[0].excluded_columns, excluded_export_columns(rules["RMEP"]))
                    else:
                        self.assertTrue(parsed.errors[0].startswith("Missing required columns"))

    def test_structural_check_skips_excluded_columns(self):
        individual = SimpleNamespace(json_ext={"form_number": "FORM-001"}, first_name="Ada", last_name="Worker", dob=None)
        group_individual = SimpleNamespace(individual=individual, role="HEAD", group=SimpleNamespace(json_ext={}))
        row = UploadedValidationRow(
            row_number=2, values={"form_number": "FORM-001", "member_name": "Ada Worker", "relationship": None},
            verified=None, primary_worker=None, validation_date=None, project_name=None, project_id=None, notes=None,
        )

        with patch("household_validation.upload.get_household_wealth_quintile", return_value=None), \
                patch("household_validation.upload.get_household_form_number", return_value="FORM-001"):
            self.assertTrue(any("relationship" in error for error in member_structural_errors(row, group_individual)))
            excluded = replace(row, excluded_columns=frozenset({"relationship"}))
            self.assertEqual(member_structural_errors(excluded, group_individual), [])
