from io import BytesIO

from django.core.exceptions import ValidationError
from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Font, PatternFill
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from core.excel import add_list_validation, create_options_sheet, format_protected_worksheet
from household_validation.apps import DEFAULT_WORKBOOK_COLUMN_LABELS, HouseholdValidationConfig
from household_validation.identity import get_household_form_number
from household_validation.verification import (
    PARTICIPANT_STATUS_COLUMN, HOUSEHOLD_STATUS_COLUMN, BUSINESS_REJECTION_CODE,
    NOT_VERIFIED, YES_VALUES, NO_VALUES,
)


PRIMARY_WORKER_ANSWERS_RANGE = "HouseholdPrimaryWorkerAnswers"
PRIMARY_WORKER_NO_RANGE = "HouseholdPrimaryWorkerNo"
HOUSEHOLD_ROW_COLORS = ("FFA9D18E", "FFE2F0D9")

LOCATION_COLUMN_TYPES = {
    "District": "R",
    "TA": "D",
    "GVH": "W",
    "Village": "V",
}

MICRO_CATCHMENT_COLUMN = "Micro-Catchment"
HOTSPOT_COLUMN = "Hotspot"

# Extra, program-specific columns are inserted after this column.
EXTRA_COLUMNS_INSERT_AFTER = "project_id"

EXTRA_COLUMN_OPTIONS_SHEET = "Extra Column Options"

# Base/structural schema, always present regardless of which program's extra
# columns are configured in. Each exporter inserts the resolved program's
# extra columns after EXTRA_COLUMNS_INSERT_AFTER via `additional_columns`.
EXCEL_COLUMNS = [
    "batch_id",
    "group_uuid",
    "member_uuid",
    "row_type",
    "District",
    MICRO_CATCHMENT_COLUMN,
    "TA",
    "GVH",
    HOTSPOT_COLUMN,
    "Village",
    "form_number",
    "member_name",
    "relationship",
    "member_dob",
    "national_id",
    # Captured by field staff in this workbook, but deliberately submitted
    # through the protected KYC workflow rather than applied by validation.
    "kyc_account_number",
    "kyc_account_name",
    "kyc_bank",
    "primary_worker",
    "member_gender",
    "member_age",
    "marital_status",
    "disability",
    "fit_for_work",
    "pmt_score",
    "household_wealth_quintile",
    "project",
    "project_id",
    "validation_notes",
    PARTICIPANT_STATUS_COLUMN,
    HOUSEHOLD_STATUS_COLUMN,
]

EXCEL_COLUMN_LABELS = DEFAULT_WORKBOOK_COLUMN_LABELS


def get_workbook_column_labels():
    return {
        **EXCEL_COLUMN_LABELS,
        **(HouseholdValidationConfig.workbook_column_labels or {}),
    }


def _normalize_header(value):
    return " ".join(value.replace("_", " ").split()).casefold()


def validate_workbook_column_config(config):
    labels = config.get("workbook_column_labels", {})
    if not isinstance(labels, dict):
        raise ValidationError({"workbook_column_labels": "Must be an object."})

    unknown_columns = {
        column for column in labels
        if not isinstance(column, str) or column not in EXCEL_COLUMN_LABELS
    }
    if unknown_columns:
        raise ValidationError({
            "workbook_column_labels": (
                "Unknown column keys: " + ", ".join(sorted(map(str, unknown_columns)))
            )
        })

    for column, label in labels.items():
        if not isinstance(label, str) or not label.strip():
            raise ValidationError({
                "workbook_column_labels": f"Label for '{column}' must be a non-empty string."
            })

    resolved_labels = {**EXCEL_COLUMN_LABELS, **labels}
    base_headers = {}
    for column in EXCEL_COLUMNS:
        for header in (
            column,
            EXCEL_COLUMN_LABELS.get(column, column),
            resolved_labels.get(column, column),
        ):
            normalized = _normalize_header(header)
            if normalized in base_headers and base_headers[normalized] != column:
                raise ValidationError({
                    "workbook_column_labels": (
                        f"Labels for '{base_headers[normalized]}' and '{column}' must be unique."
                    )
                })
            base_headers[normalized] = column

    programme_columns = config.get("program_specific_export_columns", {})
    if not isinstance(programme_columns, dict):
        raise ValidationError({
            "program_specific_export_columns": "Must be an object."
        })

    extra_headers = {}
    for programme, columns in programme_columns.items():
        if not isinstance(columns, list):
            raise ValidationError({
                "program_specific_export_columns": (
                    f"Columns for '{programme}' must be a list."
                )
            })
        for column in columns:
            if not isinstance(column, dict):
                continue
            column_name = column.get("column_name")
            if not isinstance(column_name, str) or not column_name.strip():
                continue
            normalized = _normalize_header(column_name)
            if normalized in base_headers:
                raise ValidationError({
                    "program_specific_export_columns": (
                        f"Extra column '{column_name}' for '{programme}' collides with "
                        f"the standard '{base_headers[normalized]}' column."
                    )
                })
            column_key = column.get("key")
            if normalized in extra_headers and extra_headers[normalized][0] != column_key:
                raise ValidationError({
                    "program_specific_export_columns": (
                        f"Extra column '{column_name}' is ambiguous across programmes."
                    )
                })
            extra_headers[normalized] = (column_key, programme)

# Display-only columns a programme may leave out of its workbook (rule key
# excluded_export_columns). Leaving out "project" also leaves out project_id.
EXCLUDABLE_EXPORT_COLUMNS = (
    "relationship",
    "marital_status",
    "disability",
    "fit_for_work",
    "pmt_score",
    "project",
)


def excluded_export_columns(rule):
    excluded = set((rule or {}).get("excluded_export_columns") or [])
    if "project" in excluded:
        excluded.add("project_id")
    return frozenset(excluded)


PROJECT_OPTIONS_SHEET = "Project Options"
PROJECT_OPTIONS_HEADERS = ["project_id", "project", "project_label"]
EMPTY_DROPDOWN_RANGE = f"'{PROJECT_OPTIONS_SHEET}'!$D$2"
KYC_PROVIDER_OPTIONS_SHEET = "KYC Provider Options"

EDITABLE_COLUMNS = {
    "national_id",
    "kyc_account_number",
    "kyc_account_name",
    "kyc_bank",
    "primary_worker",
    "project",
    "validation_notes",
}

TEXT_COLUMNS = {
    "form_number",
    "national_id",
    "kyc_account_number",
    "kyc_account_name",
    "kyc_bank",
}

PRIMARY_WORKER_REJECTION_CODE = "MULTIPLE_PRIMARY_WORKERS"
PRIMARY_WORKER_REJECTION_MESSAGE = (
    "household has more than one primary worker"
)
LEGACY_PRIMARY_WORKER_REJECTION_MESSAGE = (
    "Rejected: household would have more than one primary worker"
)


def is_primary_worker_rejection(row):
    json_ext = row.json_ext or {}
    return (
        json_ext.get("error_code") == PRIMARY_WORKER_REJECTION_CODE
        or row.error_message
        in {
            PRIMARY_WORKER_REJECTION_MESSAGE,
            LEGACY_PRIMARY_WORKER_REJECTION_MESSAGE,
        }
    )


def _rejected_household_rows(rows):
    households = {}
    for row in rows:
        json_ext = row.json_ext or {}
        reasons = set()
        if row.error_message:
            reasons.add(row.error_message)
        if json_ext.get("household_status") == NOT_VERIFIED:
            reasons.add("household has no primary worker selected")
        if json_ext.get("participant_status") == NOT_VERIFIED:
            reasons.add("participant primary worker status was not recorded")
        reasons.update(
            str(message)
            for message in (json_ext.get("kyc_warnings") or [])
            if message
        )
        if not (
            is_primary_worker_rejection(row)
            or json_ext.get("error_code") == BUSINESS_REJECTION_CODE
            or reasons
        ):
            continue

        raw_row = row.raw_row or {}
        group_uuid = str(
            getattr(row, "group_id", None)
            or raw_row.get("group_uuid")
            or f"row-{row.row_number}"
        )
        household = households.setdefault(
            group_uuid,
            {
                "form_number": (
                    raw_row.get("form_number")
                    or raw_row.get("group_code")
                    or group_uuid
                ),
                "group_uuid": group_uuid,
                "row_numbers": set(),
                "rejection_reasons": set(),
            },
        )
        if row.row_number is not None:
            household["row_numbers"].add(row.row_number)
        household["rejection_reasons"].update(reasons)
    return list(households.values())


def build_rejected_households_workbook_bytes(rows):
    households = _rejected_household_rows(rows)

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Rejected Households"
    headers = [
        "form_number",
        "group_uuid",
        "workbook_rows",
        "rejection_reason",
    ]
    worksheet.append(headers)

    for household in households:
        values = [
            household["form_number"],
            household["group_uuid"],
            ", ".join(
                str(row_number)
                for row_number in sorted(household["row_numbers"])
            ),
            "; ".join(sorted(household["rejection_reasons"])),
        ]
        worksheet.append(values)
        for cell in worksheet[worksheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"

    for cell in worksheet[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill(fill_type="solid", fgColor="D9EAF7")
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    for column_index, column_cells in enumerate(worksheet.columns, start=1):
        max_length = max(
            len(str(cell.value)) if cell.value is not None else 0
            for cell in column_cells
        )
        worksheet.column_dimensions[get_column_letter(column_index)].width = min(
            max(max_length + 2, 12),
            50,
        )

    output = BytesIO()
    workbook.save(output)
    return output.getvalue(), len(households)


def build_upload_error_workbook_bytes(
    validation_rows,
    uploaded_rows,
    errors_by_group,
    unmapped_errors=None,
):
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Errors"
    headers = [
        "form_number",
        "household_id",
        "workbook_row",
        "member_name",
        "relationship",
        "primary_worker",
        "national_id",
        "kyc_account_number",
        "kyc_account_name",
        "kyc_bank",
        "error_message",
    ]
    worksheet.append(headers)

    for household in _rejected_household_rows(validation_rows):
        worksheet.append([
            household["form_number"],
            household["group_uuid"],
            ", ".join(str(row_number) for row_number in sorted(household["row_numbers"])),
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "; ".join(sorted(household["rejection_reasons"])),
        ])

    for error_message in unmapped_errors or []:
        worksheet.append([None, None, None, None, None, None, None, None, None, None, error_message])

    for uploaded_row in uploaded_rows:
        values = uploaded_row.values or {}
        group_key = str(values.get("group_uuid") or "").strip()
        messages = errors_by_group.get(group_key)
        if not messages:
            continue
        worksheet.append([
            values.get("form_number"),
            group_key,
            uploaded_row.row_number,
            values.get("member_name"),
            values.get("relationship"),
            uploaded_row.primary_worker,
            values.get("national_id"),
            values.get("kyc_account_number"),
            values.get("kyc_account_name"),
            values.get("kyc_bank"),
            "; ".join(dict.fromkeys(messages)),
        ])
        for cell in worksheet[worksheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"

    for cell in worksheet[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill(fill_type="solid", fgColor="FCE4D6")
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    for column_index, column_cells in enumerate(worksheet.columns, start=1):
        max_length = max(
            len(str(cell.value)) if cell.value is not None else 0
            for cell in column_cells
        )
        worksheet.column_dimensions[get_column_letter(column_index)].width = min(
            max(max_length + 2, 12),
            60,
        )

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


class ExcelValidationListExporter:
    def __init__(
        self,
        selection_result,
        batch_id,
        projects=None,
        additional_columns=None,
        require_primary_worker_national_id=False,
        payment_providers=None,
        kyc_enabled=False,
        excluded_columns=frozenset(),
        prefill_primary_worker=False,
    ):
        self.selection_result = selection_result
        self.batch_id = batch_id
        self.projects = projects or []
        self.additional_columns = additional_columns or []
        self.require_primary_worker_national_id = require_primary_worker_national_id
        self.payment_providers = payment_providers or []
        self.kyc_enabled = kyc_enabled
        self.prefill_primary_worker = prefill_primary_worker
        self._column_by_key = {col["key"]: col for col in self.additional_columns}
        base_columns = [column for column in EXCEL_COLUMNS if self.kyc_enabled or not column.startswith("kyc_")]
        insert_at = base_columns.index(EXTRA_COLUMNS_INSERT_AFTER) + 1
        self.columns = [
            column
            for column in (
                base_columns[:insert_at]
                + [col["column_name"] for col in self.additional_columns]
                + base_columns[insert_at:]
            )
            if column not in excluded_columns
        ]
        self._editable_columns = ({column for column in EDITABLE_COLUMNS if self.kyc_enabled or not column.startswith("kyc_")}) | {
            col["column_name"] for col in self.additional_columns
        }
        self._select_ranges = {}
        self._micro_catchment_cache = {}
        self._hotspot_cache = {}

    def export_workbook(self):
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "Validation List"
        workbook.calculation.calcMode = "auto"
        workbook.calculation.fullCalcOnLoad = True

        self._write_header(worksheet)
        self._write_rows(worksheet)
        self._write_status_formulas(worksheet)
        project_options_worksheet = self._write_project_options(workbook)
        self._write_kyc_provider_options(workbook)
        extra_options_worksheet, primary_worker_col_index = self._write_extra_column_options(workbook)
        if extra_options_worksheet is not None:
            self._write_primary_worker_options(extra_options_worksheet, primary_worker_col_index)
            self._autosize_columns(extra_options_worksheet)
        else:
            # Historical position, kept so the workbook shape is stable when
            # a program has no select-type extra columns to allocate a sheet for.
            self._write_primary_worker_options(project_options_worksheet, 5)
        self._apply_validation(worksheet)
        format_protected_worksheet(
            worksheet,
            editable_column_indices={
                index
                for index, column in enumerate(self.columns, start=1)
                if column in self._editable_columns
            },
            row_fills=None,
            max_width=40,
        )
        self._autosize_columns(project_options_worksheet)

        # Keep identifiers in each row for reliable upload matching and formulas,
        # but omit these internal fields from the field officer's visible sheet.
        # Row type remains visible so MAIN and RESERVE rows can be distinguished.
        for column in ("batch_id", "group_uuid", "member_uuid", "project_id"):
            if column in self.columns:
                worksheet.column_dimensions[self._column_letter(column)].hidden = True
        for selection in worksheet.sheet_view.selection:
            selection.activeCell = "E2"
            selection.sqref = "E2"
        return workbook

    def export_bytes(self):
        output = BytesIO()
        self.export_workbook().save(output)
        output.seek(0)
        return output.getvalue()

    def _write_header(self, worksheet):
        labels = get_workbook_column_labels()
        for column_number, title in enumerate(self.columns, start=1):
            worksheet.cell(
                row=1,
                column=column_number,
                value=labels.get(title, title),
            )

    def _write_rows(self, worksheet):
        household_fills = {}
        for row_number, selected_member in enumerate(self.selection_result.member_rows, start=2):
            household_key = str(selected_member.household.id)
            if household_key not in household_fills:
                color = HOUSEHOLD_ROW_COLORS[
                    len(household_fills) % len(HOUSEHOLD_ROW_COLORS)
                ]
                household_fills[household_key] = PatternFill(
                    fill_type="solid",
                    fgColor=color,
                )
            household_fill = household_fills[household_key]
            values = self._build_row(selected_member)
            for column_number, title in enumerate(self.columns, start=1):
                value = values.get(title)
                if title in TEXT_COLUMNS and value is not None:
                    value = str(value)
                cell = worksheet.cell(
                    row=row_number,
                    column=column_number,
                    value=value,
                )
                if title in TEXT_COLUMNS:
                    cell.number_format = "@"
                cell.fill = household_fill

    def _write_project_options(self, workbook):
        worksheet = workbook.create_sheet(PROJECT_OPTIONS_SHEET)
        for column_number, title in enumerate(PROJECT_OPTIONS_HEADERS, start=1):
            worksheet.cell(row=1, column=column_number, value=title)
        project_labels = self._project_labels()
        for row_number, project in enumerate(self.projects, start=2):
            worksheet.cell(row=row_number, column=1, value=self._project_id(project))
            worksheet.cell(row=row_number, column=2, value=self._project_name(project))
            worksheet.cell(row=row_number, column=3, value=project_labels[id(project)])
        # Shared empty source for every dropdown whose dependency is not met.
        # This lives on the always-present Project Options sheet so it is also
        # available when the program has no select-type extra columns. An
        # explicit empty string prevents LibreOffice Calc from showing 0.
        worksheet.cell(row=1, column=4, value="unavailable")
        worksheet.cell(row=2, column=4, value='=""')
        worksheet.sheet_state = "hidden"
        return worksheet

    def _write_kyc_provider_options(self, workbook):
        """Provide active payment providers as the Bank dropdown source."""
        names = sorted({
            str(getattr(provider, "name", provider)).strip()
            for provider in self.payment_providers
            if str(getattr(provider, "name", provider)).strip()
        })
        self._kyc_provider_range = create_options_sheet(
            workbook,
            KYC_PROVIDER_OPTIONS_SHEET,
            names,
            header="bank",
        )
        return workbook[KYC_PROVIDER_OPTIONS_SHEET] if self._kyc_provider_range else None

    def _write_status_formulas(self, worksheet):
        worker = self._column_letter("primary_worker")
        group = self._column_letter("group_uuid")
        last = worksheet.max_row
        groups = f'${group}$2:${group}${last}'
        workers = f'${worker}$2:${worker}${last}'
        for row in range(2, last + 1):
            # Use the same accepted spellings as the upload parser (YES/NO_VALUES).
            def matches(column, options):
                cell = f'UPPER(TRIM({column}{row}&""))'
                return 'OR(' + ','.join(f'{cell}="{value}"' for value in options) + ')'
            # A member is VERIFIED once Primary Worker is answered at all (Yes
            # or No) -- that means they were checked on the ground, whether or
            # not they were chosen as the primary worker. Matches
            # verification.py::resolve_participant_status.
            primary_answered = matches(worker, YES_VALUES + NO_VALUES)
            participant_formula = f'=IF({primary_answered},"VERIFIED","NOT_VERIFIED")'
            worksheet.cell(
                row, self.columns.index(PARTICIPANT_STATUS_COLUMN) + 1, participant_formula,
            )
            worker_matches = '+'.join(
                f'(UPPER(TRIM({workers}&""))="{value}")'
                for value in YES_VALUES
            )
            # Household VERIFIED/REJECTED depend on the count of members
            # actually designated as the primary worker (Yes), not merely
            # answered -- unlike participant_status above, this can't be
            # read off the participant_status column any more since that
            # now also turns VERIFIED on a plain "No" answer.
            worker_count = f'SUMPRODUCT(--({groups}=${group}{row}),--(({worker_matches})>0))'
            household_formula = (
                f'=IF({worker_count}>1,"REJECTED",'
                f'IF({worker_count}>0,"VERIFIED","NOT_VERIFIED"))'
            )
            worksheet.cell(row, self.columns.index(HOUSEHOLD_STATUS_COLUMN) + 1, household_formula)

    def _write_extra_column_options(self, workbook):
        """Hidden sheet holding every select-type extra column's option list.

        Returns ``(worksheet, next_free_column_index)`` -- the latter so the
        caller can place the Primary Worker options past whatever columns
        this used, or ``(None, None)`` when there are no select-type extra
        columns to allocate a sheet for.
        """
        select_columns = [col for col in self.additional_columns if col.get("type") == "select"]
        if not select_columns:
            return None, None
        worksheet = workbook.create_sheet(EXTRA_COLUMN_OPTIONS_SHEET)
        for column_index, col in enumerate(select_columns, start=1):
            letter = get_column_letter(column_index)
            worksheet.cell(row=1, column=column_index, value=col["key"])
            options = col.get("options") or []
            for row_number, option in enumerate(options, start=2):
                worksheet.cell(row=row_number, column=column_index, value=option)
            self._select_ranges[col["key"]] = (
                f"'{EXTRA_COLUMN_OPTIONS_SHEET}'!${letter}$2:${letter}${len(options) + 1}"
            )
        worksheet.sheet_state = "hidden"
        return worksheet, len(select_columns) + 1

    def _write_primary_worker_options(self, worksheet, column_index):
        letter = get_column_letter(column_index)
        worksheet[f"{letter}1"] = "Primary Worker answers"
        worksheet[f"{letter}2"] = "YES"
        worksheet[f"{letter}3"] = "NO"
        for name, reference in (
            (PRIMARY_WORKER_ANSWERS_RANGE, f"${letter}$2:${letter}$3"),
            (PRIMARY_WORKER_NO_RANGE, f"${letter}$3"),
        ):
            worksheet.parent.defined_names.add(DefinedName(
                name, attr_text=f"'{worksheet.title}'!{reference}",
            ))

    def _build_row(self, selected_member):
        household = selected_member.household
        member = selected_member.member
        group = household.source
        group_individual = member.source
        individual = getattr(group_individual, "individual", None)
        location = getattr(group, "location", None)

        return {
            "batch_id": str(self.batch_id),
            "row_type": selected_member.row_type,
            **{
                column: self._location_name(location, location_type)
                for column, location_type in LOCATION_COLUMN_TYPES.items()
            },
            MICRO_CATCHMENT_COLUMN: self._micro_catchment_name(location),
            HOTSPOT_COLUMN: self._hotspot_name(location),
            "form_number": get_household_form_number(group, individual),
            "group_uuid": str(household.id),
            "member_uuid": str(member.id),
            "member_name": self._member_name(individual),
            "national_id": self._national_id(individual),
            "kyc_account_number": None,
            "kyc_account_name": None,
            "kyc_bank": None,
            "member_gender": member.gender,
            "member_dob": member.dob,
            "member_age": member.age,
            "marital_status": self._marital_status(individual),
            "disability": self._disability(individual),
            "fit_for_work": "YES" if member.fit_for_work else "NO",
            "relationship": self._relationship(member.role),
            "pmt_score": household.pmt_score,
            "household_wealth_quintile": household.wealth_quintile,
            # Field-validation inputs start fresh on every export, even when
            # the individual already has stored answers from a previous visit,
            # unless the programme takes the primary worker from its source.
            "primary_worker": "YES" if self.prefill_primary_worker and member.primary_worker else None,
            "project": None,
            "project_id": None,
            "validation_notes": None,
        }

    def _apply_validation(self, worksheet):
        max_row = max(worksheet.max_row, 2)
        primary_worker_col = self._column_letter("primary_worker")

        group_col = self._column_letter("group_uuid")
        groups = f"${group_col}$2:${group_col}${max_row}"
        workers = f"${primary_worker_col}$2:${primary_worker_col}${max_row}"
        worker_count = f'COUNTIFS({groups},${group_col}2,{workers},"YES")'
        # Exclude this cell, so the selected worker can keep YES or change to NO.
        other_workers = f'{worker_count}-COUNTIF(${primary_worker_col}2,"YES")'
        primary_worker_validation = DataValidation(
            type="list",
            formula1=(
                f'INDIRECT(IF({other_workers}=0,'
                f'"{PRIMARY_WORKER_ANSWERS_RANGE}","{PRIMARY_WORKER_NO_RANGE}"))'
            ),
            allow_blank=True,
            showDropDown=False,
            showInputMessage=True,
            promptTitle="One Primary Worker only",
            prompt=(
                'Only one member per household can be YES. To change the '
                'Primary Worker, set the current worker to NO or clear it first.'
                + (' Enter national_id before selecting YES.'
                   if self.require_primary_worker_national_id else '')
            ),
            showErrorMessage=True,
            errorStyle="stop",
            errorTitle="Primary Worker already selected",
            error=(
                'This household already has a Primary Worker. Select NO, '
                "or clear the other member's YES before selecting this member."
            ),
        )
        worksheet.add_data_validation(primary_worker_validation)
        primary_worker_validation.add(
            f"{primary_worker_col}2:{primary_worker_col}{max_row}"
        )
        worksheet.conditional_formatting.add(
            f"{primary_worker_col}2:{primary_worker_col}{max_row}",
            FormulaRule(
                formula=[f'AND(${primary_worker_col}2="YES",{worker_count}>1)'],
                fill=PatternFill(fill_type="solid", fgColor="FFFFC7CE"),
                font=Font(color="FF9C0006"),
            ),
        )
        if self.require_primary_worker_national_id:
            national_id_col = self._column_letter("national_id")
            worksheet.conditional_formatting.add(
                f"{national_id_col}2:{national_id_col}{max_row}",
                FormulaRule(
                    formula=[
                        f'AND(UPPER(TRIM(${primary_worker_col}2&""))="YES",'
                        f'LEN(TRIM(${national_id_col}2&""))=0)'
                    ],
                    fill=PatternFill(fill_type="solid", fgColor="FFFFC7CE"),
                    font=Font(color="FF9C0006"),
                ),
            )

        if self.kyc_enabled:
            national_id_col = self._column_letter("national_id")
            account_number_col = self._column_letter("kyc_account_number")
            same_identifier_formula = (
                f'AND(LEN(TRIM(${national_id_col}2&""))>0,'
                f'LEN(TRIM(${account_number_col}2&""))>0,'
                f'UPPER(TRIM(${national_id_col}2&""))='
                f'UPPER(TRIM(${account_number_col}2&"")))'
            )
            for column in (national_id_col, account_number_col):
                worksheet.conditional_formatting.add(
                    f"{column}2:{column}{max_row}",
                    FormulaRule(
                        formula=[same_identifier_formula],
                        fill=PatternFill(fill_type="solid", fgColor="FFFFC7CE"),
                        font=Font(color="FF9C0006"),
                    ),
                )
            for column in (national_id_col, account_number_col):
                duplicate_formula = (
                    f'AND(LEN(TRIM(${column}2&""))>0,'
                    f'SUMPRODUCT(--(UPPER(TRIM(${column}$2:${column}${max_row}&""))='
                    f'UPPER(TRIM(${column}2&""))))>1)'
                )
                worksheet.conditional_formatting.add(
                    f"{column}2:{column}{max_row}",
                    FormulaRule(
                        formula=[duplicate_formula],
                        fill=PatternFill(fill_type="solid", fgColor="FFFFC7CE"),
                        font=Font(color="FF9C0006"),
                    ),
                )

        if self._kyc_provider_range:
            add_list_validation(
                worksheet,
                self.columns.index("kyc_bank") + 1,
                self._kyc_provider_range,
                max_row=max_row,
                allow_blank=True,
                error_title="Select a payment provider",
                error="Select a bank or mobile-money provider from the list.",
            )

        project_count = len([project for project in self.projects if self._project_name(project)])
        if project_count and "project" in self.columns:
            project_col = self._column_letter("project")
            project_options_range = (
                f"'{PROJECT_OPTIONS_SHEET}'!$C$2:$C${project_count + 1}"
            )
            primary_worker_is_yes = (
                f'UPPER(TRIM(${primary_worker_col}2&""))="YES"'
            )
            self._apply_conditional_dropdown_validation(
                worksheet=worksheet,
                column_letter=project_col,
                max_row=max_row,
                options_range=project_options_range,
                dependency_formula=primary_worker_is_yes,
                allow_blank=True,
                prompt_title="Select Primary Worker first",
                prompt=(
                    "Set Primary Worker to YES on this row before selecting "
                    "a project."
                ),
                error_title="Project not available",
                error=(
                    "Select a project from the list. Only the household's "
                    "Primary Worker can be assigned a project."
                ),
            )

        for col in self.additional_columns:
            self._apply_extra_column_validation(worksheet, col, max_row)

    def _dep_met_formula(self, depends_on):
        dep_column = self._column_by_key[depends_on["key"]]["column_name"]
        dep_letter = self._column_letter(dep_column)
        equals = str(depends_on["equals"]).upper()
        return f'UPPER(TRIM(${dep_letter}2&""))="{equals}"'

    def _apply_conditional_dropdown_validation(
        self,
        worksheet,
        column_letter,
        max_row,
        options_range,
        dependency_formula,
        allow_blank,
        prompt_title,
        prompt,
        error_title,
        error,
    ):
        target = f"{column_letter}2:{column_letter}{max_row}"
        validation = DataValidation(
            type="list",
            formula1=(
                f'INDIRECT(IF({dependency_formula},'
                f'"{options_range}","{EMPTY_DROPDOWN_RANGE}"))'
            ),
            allow_blank=allow_blank,
            showDropDown=False,
            showInputMessage=True,
            promptTitle=prompt_title,
            prompt=prompt,
            showErrorMessage=True,
            errorStyle="stop",
            errorTitle=error_title,
            error=error,
        )
        worksheet.add_data_validation(validation)
        validation.add(target)
        self._apply_dependency_highlight(
            worksheet,
            target=target,
            column_letter=column_letter,
            dependency_formula=dependency_formula,
        )

    @staticmethod
    def _apply_dependency_highlight(
        worksheet,
        target,
        column_letter,
        dependency_formula,
    ):
        # Highlight stale answers after the dependency changes; never erase
        # them silently.
        worksheet.conditional_formatting.add(target, FormulaRule(
            formula=[
                f'AND(NOT({dependency_formula}),'
                f'LEN(TRIM(${column_letter}2&""))>0)'
            ],
            fill=PatternFill(fill_type="solid", fgColor="FFFFC7CE"),
            font=Font(color="FF9C0006"), stopIfTrue=True,
        ))

    def _apply_extra_column_validation(self, worksheet, col, max_row):
        column_letter = self._column_letter(col["column_name"])
        target = f"{column_letter}2:{column_letter}{max_row}"
        depends_on = col.get("depends_on")
        dep_met = self._dep_met_formula(depends_on) if depends_on else None
        required = bool(col.get("required"))
        col_type = col.get("type")

        dep_label = self._column_by_key[depends_on["key"]]["column_name"] if depends_on else None
        prompt_title = f"Select {dep_label} first" if dep_met else None
        prompt = (
            f'Select "{depends_on["equals"]}" for {dep_label} on this row before entering '
            f"{col['column_name']}."
            if dep_met else None
        )

        validation = None
        if col_type == "select":
            options_range = self._select_ranges.get(col["key"], EMPTY_DROPDOWN_RANGE)
            if dep_met:
                self._apply_conditional_dropdown_validation(
                    worksheet=worksheet,
                    column_letter=column_letter,
                    max_row=max_row,
                    options_range=options_range,
                    dependency_formula=dep_met,
                    allow_blank=not required,
                    prompt_title=prompt_title,
                    prompt=prompt,
                    error_title=f"{col['column_name']} not applicable",
                    error=f"Select a valid option for {col['column_name']}.",
                )
                return
            formula1 = options_range
            validation = DataValidation(
                type="list",
                formula1=formula1,
                allow_blank=not required,
                showDropDown=False,
                showErrorMessage=True,
                errorStyle="stop",
                errorTitle=f"{col['column_name']} not applicable",
                error=f"Select a valid option for {col['column_name']}.",
            )
        elif col_type == "number":
            cell = f"${column_letter}2"
            blank = f'LEN(TRIM({cell}&""))=0'
            bounds = f'{cell}>={col.get("min", 0)}'
            if col.get("max") is not None:
                bounds += f',{cell}<={col["max"]}'
            valid_number = f'AND(ISNUMBER({cell}),{bounds})'
            if dep_met:
                if required:
                    formula = f'OR(AND(NOT({dep_met}),{blank}),AND({dep_met},{valid_number}))'
                else:
                    formula = f'OR(NOT({dep_met}),{blank},{valid_number})'
            else:
                formula = valid_number if required else f'OR({blank},{valid_number})'
            validation = DataValidation(
                type="custom",
                formula1=formula,
                allow_blank=not required,
                showInputMessage=dep_met is not None,
                promptTitle=prompt_title,
                prompt=prompt,
                showErrorMessage=True,
                errorStyle="stop",
                errorTitle=f"{col['column_name']} invalid",
                error=f"Enter a valid number for {col['column_name']}.",
            )
        # type == "text": freeform, no DataValidation.

        if validation is not None:
            worksheet.add_data_validation(validation)
            validation.add(target)

        if dep_met:
            self._apply_dependency_highlight(
                worksheet,
                target=target,
                column_letter=column_letter,
                dependency_formula=dep_met,
            )

    def _autosize_columns(self, worksheet):
        for column_cells in worksheet.columns:
            max_length = 0
            column_letter = column_cells[0].column_letter
            for cell in column_cells:
                value = cell.value
                if value is not None:
                    max_length = max(max_length, len(str(value)))
            worksheet.column_dimensions[column_letter].width = min(max(max_length + 2, 12), 40)

    def _column_letter(self, column_name):
        return get_column_letter(self.columns.index(column_name) + 1)

    def _location_name(self, location, location_type):
        current = location
        while current is not None:
            if getattr(current, "type", None) == location_type:
                return getattr(current, "name", None) or getattr(current, "code", None)
            current = getattr(current, "parent", None)
        return None

    def _micro_catchment_name(self, location):
        """Micro-catchment for the row's location.

        A micro-catchment isn't a level in the Region/TA/GVH/Village chain — it's
        a separate grouping of specific GVHs (and TAs) defined in ``location.MicroCatchment``.
        Prefer a GVH-level link (more specific) and fall back to the TA-level link.
        """
        gvh_location = self._location_ancestor(location, "W")
        if gvh_location is not None:
            name = self._micro_catchment_link_name(gvh_location, "micro_catchments_gvh")
            if name:
                return name

        ta_location = self._location_ancestor(location, "D")
        if ta_location is not None:
            return self._micro_catchment_link_name(ta_location, "micro_catchments_ta")

        return None

    def _location_ancestor(self, location, location_type):
        current = location
        while current is not None:
            if getattr(current, "type", None) == location_type:
                return current
            current = getattr(current, "parent", None)
        return None

    def _micro_catchment_link_name(self, location, related_name):
        related_manager = getattr(location, related_name, None)
        location_id = getattr(location, "id", None)
        if related_manager is None or location_id is None:
            return None
        cache_key = (related_name, location_id)
        if cache_key not in self._micro_catchment_cache:
            link = related_manager.filter(
                validity_to__isnull=True,
                micro_catchment__validity_to__isnull=True,
            ).select_related("micro_catchment").first()
            micro_catchment = link.micro_catchment if link else None
            name = None
            if micro_catchment is not None:
                name = micro_catchment.name or micro_catchment.code
            self._micro_catchment_cache[cache_key] = name
        return self._micro_catchment_cache[cache_key]

    def _hotspot_name(self, location):
        """Hotspot for the row's location.

        A hotspot links to specific villages (``location.HotspotVillage``), so unlike
        the micro-catchment lookup there's no ancestor tier to fall back through —
        just resolve the village-level ancestor's hotspot link, if any.
        """
        village_location = self._location_ancestor(location, "V")
        if village_location is None:
            return None

        related_manager = getattr(village_location, "hotspot_links", None)
        location_id = getattr(village_location, "id", None)
        if related_manager is None or location_id is None:
            return None
        if location_id not in self._hotspot_cache:
            link = related_manager.filter(
                validity_to__isnull=True,
                hotspot__validity_to__isnull=True,
            ).select_related("hotspot").first()
            hotspot = link.hotspot if link else None
            name = None
            if hotspot is not None:
                name = hotspot.name or hotspot.code
            self._hotspot_cache[location_id] = name
        return self._hotspot_cache[location_id]

    def _member_name(self, individual):
        if not individual:
            return None
        first_name = getattr(individual, "first_name", "") or ""
        last_name = getattr(individual, "last_name", "") or ""
        return f"{first_name} {last_name}".strip()

    def _national_id(self, individual):
        if not individual:
            return None
        return (getattr(individual, "json_ext", None) or {}).get("national_id")

    def _marital_status(self, individual):
        if not individual:
            return None
        return (getattr(individual, "json_ext", None) or {}).get("marital_status")

    def _disability(self, individual):
        if not individual:
            return None
        return (getattr(individual, "json_ext", None) or {}).get("disability")

    def _relationship(self, role):
        if role is None:
            return None
        return str(role).strip() or None

    def _is_head(self, member):
        return str(member.role or "").upper() == "HEAD"

    def _project_name(self, project):
        return getattr(project, "name", None)

    def _project_id(self, project):
        return str(getattr(project, "id", "") or getattr(project, "uuid", "") or "")

    def _project_labels(self):
        name_counts = {}
        for project in self.projects:
            project_name = self._project_name(project)
            if project_name:
                name_counts[project_name] = name_counts.get(project_name, 0) + 1

        labels = {}
        for project in self.projects:
            project_name = self._project_name(project)
            project_id = self._project_id(project)
            if project_name and name_counts.get(project_name, 0) > 1 and project_id:
                labels[id(project)] = f"{project_name} ({project_id})"
            else:
                labels[id(project)] = project_name
        return labels
