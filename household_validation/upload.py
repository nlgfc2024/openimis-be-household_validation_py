from dataclasses import dataclass, field
import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from io import StringIO

from django.core.exceptions import ValidationError
from openpyxl import load_workbook

from household_validation.benefit_plan_access import access_control_enabled
from household_validation.excel import (
    excluded_export_columns,
    EXCEL_COLUMNS,
    EXCEL_COLUMN_LABELS,
    PROJECT_OPTIONS_SHEET,
    PROJECT_OPTIONS_HEADERS,
    get_workbook_column_labels,
)
from household_validation.household_batches import resolve_household_batch
from household_validation.identity import get_household_form_number
from household_validation.wealth import get_household_wealth_quintile
from household_validation.verification import (
    PARTICIPANT_STATUS_COLUMN, HOUSEHOLD_STATUS_COLUMN, YES_VALUES, NO_VALUES,
)
from household_validation.apps import HouseholdValidationConfig, apply_column_option_overrides


VALIDATION_LIST_SHEET = "Validation List"
PROJECT_SELECTION_TYPE_INTENT = "INTENT"
VALIDATION_STATUS_VERIFIED = "VERIFIED"
VALIDATION_STATUS_NOT_VERIFIED = "NOT_VERIFIED"
VALIDATION_ERROR_CODE = "VALIDATION_ERROR"
PRIMARY_WORKER_NATIONAL_ID_REQUIRED = "PRIMARY_WORKER_NATIONAL_ID_REQUIRED"

OPTIONAL_UPLOAD_COLUMNS = {
    PARTICIPANT_STATUS_COLUMN,
    HOUSEHOLD_STATUS_COLUMN,
    "Micro-Catchment",
    "Hotspot",
    "marital_status",
    "disability",
    "pmt_score",
    # KYC is optional at field-validation time. Supplied values are extracted
    # after validation and sent to its own approval workflow.
    "kyc_account_number",
    "kyc_account_name",
    "kyc_bank",
}
REQUIRED_UPLOAD_COLUMNS = tuple(
    column for column in EXCEL_COLUMNS if column not in OPTIONAL_UPLOAD_COLUMNS
)

# Header text used by workbooks exported before program_specific_export_columns
# existed, mapped to the semantic key of whichever configured column now
# covers that field (so old exports keep parsing correctly).
LEGACY_COLUMN_ALIASES = {
    "business experience": "has_business",
    "has business": "has_business",
    "does member have a business": "has_business",
    "does member has a business": "has_business",
    "type of business": "business_type",
    "business type": "business_type",
    "business period": "business_duration",
}


@dataclass(frozen=True)
class UploadedValidationRow:
    row_number: int
    values: dict
    verified: bool | None
    primary_worker: bool | None
    validation_date: date | None
    project_name: str | None
    project_id: str | None
    notes: str | None
    business_updates: dict = field(default_factory=dict)
    participant_status: str | None = None
    household_status: str | None = None
    excluded_columns: frozenset = frozenset()


@dataclass(frozen=True)
class InvalidWorkbookRow:
    uploaded_row: UploadedValidationRow
    errors: list[str]
    error_code: str = VALIDATION_ERROR_CODE


@dataclass(frozen=True)
class WorkbookParseResult:
    rows: list[UploadedValidationRow] = field(default_factory=list)
    invalid_rows: list[InvalidWorkbookRow] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    error_row_numbers: frozenset[int] = field(default_factory=frozenset)
    invalid_group_keys: frozenset[str] = field(default_factory=frozenset)
    project_options: dict = field(default_factory=dict)
    total_rows_read: int | None = None

    @property
    def rows_read(self):
        return (
            len(self.rows)
            if self.total_rows_read is None
            else self.total_rows_read
        )


def _merge_columns(first, second):
    """Merge two program's column definitions that share a `key`.

    Different programs can define the same column `key` (and `column_name`
    header) with different `options`/bounds/`required. Unissued legacy household
    files have no reliable programme metadata, so that fallback validates
    permissively against the union of household programmes defining this key,
    rather than picking one arbitrarily (which would silently reject valid
    values from whichever program lost the merge). Issued batches select their
    programme's registry directly instead.
    """
    merged = dict(first)
    if first.get("type") == "select" and second.get("type") == "select":
        seen = {str(option).casefold() for option in first.get("options") or []}
        merged_options = list(first.get("options") or [])
        for option in second.get("options") or []:
            if str(option).casefold() not in seen:
                seen.add(str(option).casefold())
                merged_options.append(option)
        merged["options"] = merged_options
    if first.get("type") == "number" and second.get("type") == "number":
        first_min, second_min = first.get("min"), second.get("min")
        if first_min is not None and second_min is not None:
            merged["min"] = min(first_min, second_min)
        else:
            merged["min"] = None
        first_max, second_max = first.get("max"), second.get("max")
        if first_max is not None and second_max is not None:
            merged["max"] = max(first_max, second_max)
        else:
            merged["max"] = None
    # A value valid for either program's (possibly looser) rule should pass,
    # so only keep "required" when every definition that shares this key
    # agrees it's required.
    merged["required"] = bool(first.get("required")) and bool(second.get("required"))
    return merged


def _column_registry(benefit_plan_code=None):
    # The individual parser reads its saved columns separately. Its definitions
    # must never add required answers or loosen a household programme's rules.
    from household_validation.programmes import INDIVIDUAL, programme_rules, resolve_programme_columns

    if benefit_plan_code is not None:
        # PWP generation omits the code; use the same default columns as export.
        columns = resolve_programme_columns(benefit_plan_code)
        if benefit_plan_code and not columns and not access_control_enabled():
            raise ValidationError(
                f"No household upload column configuration for issued benefit plan code '{benefit_plan_code}'."
            )
        return {col["key"]: col for col in columns}
    programs = getattr(HouseholdValidationConfig, "program_specific_export_columns", None) or {}
    rules = programme_rules(HouseholdValidationConfig.program_eligibility_rules or {})
    registry = {}
    for code, columns in programs.items():
        if rules.get(str(code).strip().upper(), {}).get("subject") == INDIVIDUAL:
            continue
        for col in columns:
            existing = registry.get(col["key"])
            registry[col["key"]] = _merge_columns(existing, col) if existing else col
    overridden = apply_column_option_overrides(list(registry.values()))
    return {col["key"]: col for col in overridden}


def parse_validation_workbook(file_or_bytes, user=None):
    workbook = load_workbook(_to_bytes_io(file_or_bytes), data_only=True)
    errors = []
    if VALIDATION_LIST_SHEET not in workbook.sheetnames:
        return WorkbookParseResult(errors=[f"Missing worksheet: {VALIDATION_LIST_SHEET}"])

    column_registry = _column_registry()
    extra_columns = {col["key"]: col["column_name"] for col in column_registry.values()}
    worksheet = workbook[VALIDATION_LIST_SHEET]
    try:
        headers = _read_headers(worksheet, extra_columns)
    except ValueError as exc:
        return WorkbookParseResult(errors=[str(exc)])
    # The batch gives the programme's column rules, so batch_id can't be one of its excluded columns
    if "batch_id" not in headers:
        return WorkbookParseResult(errors=["Missing required columns: batch_id"])
    batch_ids = (
        cells[headers["batch_id"] - 1]
        for cells in worksheet.iter_rows(min_row=2, values_only=True)
        if any(value not in (None, "") for value in cells)
    )
    _, batch = resolve_household_batch(batch_ids, user=user)
    metadata = (batch.json_ext or {}) if batch and batch.generated_at else {}
    if "benefit_plan_code" in metadata:
        column_registry = _column_registry(metadata["benefit_plan_code"] or "")
        extra_columns = {col["key"]: col["column_name"] for col in column_registry.values()}
        try:
            headers = _read_headers(worksheet, extra_columns)
        except ValueError as exc:
            return WorkbookParseResult(errors=[str(exc)])
    excluded_columns = _programme_excluded_columns(metadata)
    missing_columns = [
        column for column in REQUIRED_UPLOAD_COLUMNS
        if column not in headers and column not in excluded_columns
    ]
    if missing_columns:
        return WorkbookParseResult(
            errors=[f"Missing required columns: {', '.join(missing_columns)}"]
        )

    project_options = _read_project_options(workbook)
    rows = []
    invalid_rows = []
    error_row_numbers = set()
    invalid_group_keys = set()
    total_rows_read = 0
    all_columns = [*EXCEL_COLUMNS, *extra_columns.values()]
    for row_number in range(2, worksheet.max_row + 1):
        values = {
            column: (
                _cell_value(
                    worksheet.cell(row=row_number, column=headers[column])
                )
                if column in headers
                else None
            )
            for column in all_columns
        }
        if _is_blank_row(values):
            continue
        total_rows_read += 1
        row_errors = _validate_structural_values(row_number, values)
        business_updates, extra_errors = _parse_extra_columns(row_number, values, column_registry)
        row_errors.extend(extra_errors)
        primary_worker = _parse_yes_no(values.get("primary_worker"))
        validation_date = _parse_date(values.get("validation_date"))
        project_label = _clean(values.get("project"))
        project_name = _resolve_project_name(project_label, project_options)
        project_id = _resolve_project_id(
            project_label=project_label,
            workbook_project_id=_clean(values.get("project_id")),
            project_options=project_options,
        )
        if values.get("project_id") and not project_label:
            row_errors.append(f"Row {row_number}: project_id cannot be set without project")
        if values.get("primary_worker") not in (None, "") and _parse_yes_no(
            values.get("primary_worker")
        ) is None:
            row_errors.append(f"Row {row_number}: primary_worker must be YES or NO")
        if values.get("validation_date") and validation_date is None:
            row_errors.append(f"Row {row_number}: validation_date is invalid")
        if project_label and not project_id:
            row_errors.append(f"Row {row_number}: project is not in the project options")
        if project_label and primary_worker is not True:
            row_errors.append(
                f"Row {row_number}: project can only be selected for the Primary Worker"
            )
        uploaded_row = UploadedValidationRow(
            row_number=row_number,
            values=values,
            # Verification is derived for the whole household by the upload
            # service after projecting all Primary Worker values.
            verified=None,
            primary_worker=primary_worker,
            validation_date=validation_date,
            project_name=project_name,
            project_id=project_id,
            notes=_clean(values.get("validation_notes")),
            business_updates=business_updates,
            excluded_columns=excluded_columns,
        )
        if row_errors:
            errors.extend(row_errors)
            error_row_numbers.add(row_number)
            group_key = str(values.get("group_uuid") or "").strip()
            if group_key:
                invalid_group_keys.add(group_key)
            invalid_rows.append(InvalidWorkbookRow(uploaded_row, row_errors))
            continue
        rows.append(uploaded_row)
    return WorkbookParseResult(
        rows=rows,
        invalid_rows=invalid_rows,
        errors=errors,
        error_row_numbers=frozenset(error_row_numbers),
        invalid_group_keys=frozenset(invalid_group_keys),
        project_options=project_options,
        total_rows_read=total_rows_read,
    )


def _to_bytes_io(file_or_bytes):
    if isinstance(file_or_bytes, bytes):
        return BytesIO(file_or_bytes)
    if hasattr(file_or_bytes, "read"):
        content = file_or_bytes.read()
        if hasattr(file_or_bytes, "seek"):
            file_or_bytes.seek(0)
        return BytesIO(content)
    return file_or_bytes


def _read_headers(worksheet, extra_columns):
    def normalize(value):
        return " ".join(value.replace("_", " ").split()).casefold()

    canonical = {normalize(column): column for column in EXCEL_COLUMNS}
    canonical.update({
        normalize(label): column
        for column, label in EXCEL_COLUMN_LABELS.items()
    })
    canonical.update({
        normalize(label): column
        for column, label in get_workbook_column_labels().items()
    })
    for column_name in extra_columns.values():
        canonical[normalize(column_name)] = column_name
    for alias, key in LEGACY_COLUMN_ALIASES.items():
        column_name = extra_columns.get(key)
        if column_name:
            canonical[alias] = column_name
    headers = {}
    for column_number in range(1, worksheet.max_column + 1):
        value = _clean(worksheet.cell(row=1, column=column_number).value)
        if value:
            value = canonical.get(normalize(value), value)
            if value in headers:
                raise ValueError(f"Duplicate column: {value}")
            headers[value] = column_number
    return headers


def _dependency_state(col, values, column_registry):
    """("unanswered"|"applicable"|"not_applicable", dependency column def)
    for ``col``'s ``depends_on`` (or ``("applicable", None)`` when it has
    none)."""
    depends_on = col.get("depends_on")
    if not depends_on:
        return "applicable", None
    dep_col = column_registry.get(depends_on["key"])
    dep_raw = _clean(values.get(dep_col["column_name"])) if dep_col else None
    if dep_raw is None:
        return "unanswered", dep_col
    if dep_raw.casefold() == str(depends_on["equals"]).casefold():
        return "applicable", dep_col
    return "not_applicable", dep_col


def _parse_extra_columns(row_number, values, column_registry, *, require_fields=True):
    """Generic parser for household_validation.apps's
    ``program_specific_export_columns`` column definitions: validates each
    configured column's cell against its ``type``/``options``/``min``/``max``
    and ``required``/``depends_on`` rules, producing the ``Individual.json_ext``
    updates for valid rows (see ``UploadedValidationRow.business_updates``).
    ``require_fields=False`` allows blank answers for an individual NOT_VERIFIED
    decision, while preserving validation of supplied values and dependencies.
    """
    updates = {}
    errors = []
    for col in column_registry.values():
        raw_value = _clean(values.get(col["column_name"]))
        target_key = col["target_individual_json_ext_key"]
        depends_on = col.get("depends_on")
        state, dep_col = _dependency_state(col, values, column_registry)

        if state == "unanswered":
            # The dependency hasn't been answered at all yet -- leave any
            # previously stored value for this column untouched.
            continue

        if state == "not_applicable":
            dep_label = dep_col["column_name"] if dep_col else depends_on["key"]
            if raw_value is not None:
                errors.append(
                    f"Row {row_number}: {col['column_name']} is only available when "
                    f"{dep_label} is {depends_on['equals']}"
                )
                continue
            # An explicit non-matching answer (e.g. has_business = No) clears
            # any previously stored value for this column.
            updates[target_key] = None
            continue

        if raw_value is None:
            if require_fields and col.get("required"):
                errors.append(f"Row {row_number}: {col['column_name']} is required")
            continue

        col_type = col.get("type")
        if col_type == "select":
            options = {str(option).casefold(): option for option in col.get("options") or []}
            if raw_value.casefold() not in options:
                errors.append(f"Row {row_number}: {col['column_name']} is not a valid option")
                continue
            updates[target_key] = options[raw_value.casefold()]
        elif col_type == "number":
            try:
                number = Decimal(raw_value)
                minimum = col.get("min")
                maximum = col.get("max")
                if not number.is_finite():
                    raise ValueError
                if minimum is not None and number < minimum:
                    raise ValueError
                if maximum is not None and number > maximum:
                    raise ValueError
                updates[target_key] = float(number)
            except (InvalidOperation, ValueError):
                errors.append(f"Row {row_number}: {col['column_name']} must be a valid number")
        else:
            updates[target_key] = raw_value
    return updates, errors


def _read_project_options(workbook):
    if PROJECT_OPTIONS_SHEET not in workbook.sheetnames:
        return {}
    worksheet = workbook[PROJECT_OPTIONS_SHEET]
    headers = _read_headers(worksheet, {})
    if not all(header in headers for header in PROJECT_OPTIONS_HEADERS[:2]):
        return {}
    options = {}
    for row_number in range(2, worksheet.max_row + 1):
        project_id = _clean(worksheet.cell(row=row_number, column=headers["project_id"]).value)
        project_name = _clean(worksheet.cell(row=row_number, column=headers["project"]).value)
        project_label = project_name
        if "project_label" in headers:
            project_label = _clean(worksheet.cell(row=row_number, column=headers["project_label"]).value)
        if project_id and project_name:
            options[project_label or project_name] = {
                "id": project_id,
                "name": project_name,
            }
    return options


def _validate_structural_values(row_number, values):
    errors = []
    for column in ("batch_id", "group_uuid", "member_uuid"):
        if not _clean(values.get(column)):
            errors.append(f"Row {row_number}: {column} is required")
    return errors


def _programme_excluded_columns(batch_metadata):
    """Columns the batch's programme leaves out of its workbook (none for an unknown batch)."""
    from household_validation.programmes import resolve_programme_rule

    if "benefit_plan_code" not in batch_metadata:
        return frozenset()
    try:
        rule = resolve_programme_rule(batch_metadata["benefit_plan_code"] or None)
    except ValidationError:
        return frozenset()
    return excluded_export_columns(rule)


def _is_blank_row(values):
    return all(value in (None, "") for value in values.values())


def _cell_value(cell):
    value = cell.value
    if isinstance(value, datetime):
        return value.date()
    return value


def _clean(value):
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _parse_yes_no(value):
    value = _clean(value)
    if value is None:
        return None
    normalized = value.upper()
    if normalized in YES_VALUES:
        return True
    if normalized in NO_VALUES:
        return False
    return None


def _parse_date(value):
    if isinstance(value, date):
        return value
    value = _clean(value)
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _resolve_project_name(project_label, project_options):
    if not project_label:
        return None
    option = project_options.get(project_label)
    if isinstance(option, dict):
        return option.get("name")
    if option:
        return project_label
    return None


def _resolve_project_id(project_label, workbook_project_id, project_options):
    if not project_label:
        return workbook_project_id
    option = project_options.get(project_label)
    project_id = option.get("id") if isinstance(option, dict) else option
    if workbook_project_id and project_id and workbook_project_id != project_id:
        return None
    return project_id or workbook_project_id


def build_validation_json_ext(uploaded_row, project, upload_date, uploaded_at, user_id):
    validation_date = uploaded_row.validation_date or upload_date
    validation_status = uploaded_row.household_status or (
        VALIDATION_STATUS_VERIFIED
        if uploaded_row.verified is True
        else VALIDATION_STATUS_NOT_VERIFIED
    )
    return {
        "validation_status": validation_status,
        "last_verified_date": validation_date.isoformat(),
        "validation_project_id": str(project.id) if project else uploaded_row.project_id,
        "validation_project_name": project.name if project else uploaded_row.project_name,
        "validation_project_selection_type": PROJECT_SELECTION_TYPE_INTENT,
        "validation_uploaded_at": uploaded_at.isoformat(),
        "validation_uploaded_by_id": str(user_id) if user_id else None,
        "validation_notes": uploaded_row.notes,
    }


def member_structural_errors(uploaded_row, group_individual, group=None):
    errors = []
    row_number = uploaded_row.row_number
    individual = getattr(group_individual, "individual", None)
    individual_json_ext = getattr(individual, "json_ext", None) or {}
    group = group or getattr(group_individual, "group", None)

    expected = {
        "form_number": get_household_form_number(group, individual),
        "member_name": _member_name(individual),
        "member_gender": individual_json_ext.get("gender"),
        "member_dob": _date_value(getattr(individual, "dob", None)),
        "member_age": _age(getattr(individual, "dob", None)),
        "fit_for_work": "YES" if _truthy(individual_json_ext.get("fit_for_work")) else "NO",
        "relationship": _relationship(getattr(group_individual, "role", None)),
        "head": "YES" if str(getattr(group_individual, "role", "")).upper() == "HEAD" else "NO",
        "household_wealth_quintile": get_household_wealth_quintile(group),
    }
    strict_columns = {
        "form_number",
        "relationship",
        "household_wealth_quintile",
    }
    for column, expected_value in expected.items():
        if column in uploaded_row.excluded_columns:
            continue
        uploaded_value = uploaded_row.values.get(column)
        if expected_value in (None, ""):
            continue
        if column not in strict_columns and uploaded_value in (None, ""):
            continue
        if _normalize(uploaded_value) != _normalize(expected_value):
            errors.append(f"Row {row_number}: {column} does not match the household member")
    return errors


def build_validation_error_report_csv(batch_id, rows):
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "batch_id",
            "row_number",
            "status",
            "form_number",
            "group_uuid",
            "member_uuid",
            "error_message",
        ]
    )
    for row in rows:
        raw_row = row.raw_row or {}
        writer.writerow(
            [
                str(batch_id),
                row.row_number,
                row.status,
                raw_row.get("form_number") or raw_row.get("group_code"),
                raw_row.get("group_uuid"),
                raw_row.get("member_uuid"),
                row.error_message,
            ]
        )
    return output.getvalue()


def _member_name(individual):
    if individual is None:
        return None
    return f"{getattr(individual, 'first_name', '') or ''} {getattr(individual, 'last_name', '') or ''}".strip()


def _relationship(role):
    if role is None:
        return None
    return str(role).strip() or None


def _date_value(value):
    if isinstance(value, date):
        return value.isoformat()
    return value


def _age(dob):
    if not isinstance(dob, date):
        return None
    today = date.today()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def _truthy(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return bool(value)


def _normalize(value):
    if value is None:
        return None
    if isinstance(value, date):
        value = value.isoformat()
    elif isinstance(value, float) and value.is_integer():
        value = int(value)
    value = str(value).strip().casefold()
    return value or None
