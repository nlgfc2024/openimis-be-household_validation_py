# openIMIS Backend Household Validation Reference Module

`openimis-be-household_validation` provides household validation workflows for openIMIS.

The module enables:
 
- Household selection using configurable eligibility rules
- Validation workbook generation and preview
- Excel-based field validation
- Validation workbook upload and processing
- Batch tracking and audit history
- Program-specific selection and export rules
- Primary worker assignment management
- Error reporting and upload validation
- GraphQL APIs for frontend integration

---

## Table of Contents

- [Installation](#installation)
- [Overview](#overview)
- [Architecture](#architecture)
- [Permissions](#permissions)
- [Selection Logic](#selection-logic)
- [Program-Based Selection](#program-based-selection)
- [Configuration](#configuration)
- [UMEP Individual Validation](#umep-individual-validation)
- [Program-Specific Export Columns](#program-specific-export-columns)
- [GraphQL API](#graphql-api)
- [Excel Export and Upload](#excel-export-and-upload)
- [Testing](#testing)

---

## Installation

For local development, place this repository alongside `openimis-be_py` and register it in `openimis.json`:

```json
{
  "name": "household_validation",
  "pip": "-e /path/to/openimis-be-household_validation_py"
}
```

Install or refresh backend requirements from `openimis-be_py` as usual.

---

## Overview

The household validation module enables field officers to validate households and members through an Excel-based workflow.

### Workflow

```text
Generate Validation List
          │
          ▼
Household Selection Engine
          │
          ▼
Excel Workbook Export
          │
          ▼
Field Validation
          │
          ▼
Workbook Upload
          │
          ▼
Validation Processing
          │
          ▼
Batch History & Error Reporting
```

---

## Architecture

### Core Components

| Component | Purpose |
|------------|----------|
| Selection Engine | Household eligibility and selection |
| Excel Service | Workbook generation and upload processing |
| GraphQL API | Preview, export, upload, and reporting endpoints |
| Batch Tracking | Export and upload history |
| Permission Layer | Validation-specific access control |
| Configuration Layer | Program rules and export column definitions |

### Package Structure

```text
household_validation/
├── admin.py
├── apps.py
├── excel.py
├── gql_mutations.py
├── gql_permissions.py
├── gql_queries.py
├── models.py
├── project_lookup.py
├── schema.py
├── selection.py
├── services.py
├── upload.py
└── tests.py
```

---

## Permissions

### Rights

| Right ID | Description |
|-----------|-------------|
| `958001` | Query and export validation lists |
| `958002` | Upload and apply validation lists |
| `958003` | Query validation upload history |
| `958004` | Download validation upload error reports |

### GraphQL Permission Keys

```text
gql_query_household_validation_rule_perms
gql_mutation_generate_household_validation_list_perms
gql_mutation_upload_household_validation_list_perms
gql_query_household_validation_history_perms
gql_query_household_validation_error_report_perms
```

### Default Role Assignments

The module automatically assigns household validation rights to:

- IMIS Administrator
- District Administrator
- District Program Manager
- District User

---

## Selection Logic

The module supports two selection modes:

1. Quota-Based Selection (PWP)
2. Program-Based Selection (e.g. RMEP, UPG)

The selection algorithm is implemented centrally in:

```python
household_validation.selection.select_households
```

and is used by:

- `generateHouseholdValidationList`
- `householdValidationPreview`
- Excel export generation

This guarantees that preview and export always return the same selection.

---

### Rule Resolution

Selection rules are resolved from:

```text
program_eligibility_rules
```

using the provided:

```graphql
benefitPlanCode
```

Resolution order:

1. Use the matching program configuration.
2. Use `PWP` when `benefitPlanCode` is omitted.
3. Raise a validation error if the supplied code is unknown.

---

### Quota-Based Selection (PWP)

Used when:

- `benefitPlanCode` is omitted
- `benefitPlanCode = PWP`

#### Process

1. Identify eligible households.
2. Sort households by wealth quintile (poorest first).
3. Categorize households as:
   - Female-headed
   - Youth
   - Other
4. Allocate targets proportionally across villages.
5. Apply demographic quotas.
6. Backfill quota shortfalls.
7. Build a reserve list.

#### Default Quotas

| Category | Percentage |
|-----------|-----------|
| Female-headed | 40% |
| Youth | 40% |
| Other | 20% |

#### Reserve List

Default reserve size:

```text
20% of targetCount
```

Reserve households are selected from households not included in the main list.

---

## Program-Based Selection

Program-based selection is used when the matching rule does not define a `selection_strategy`.

Examples:

```text
RMEP
UPG
```

### Characteristics

#### Program-Specific Eligibility

Eligibility is determined using configurable rules such as:

- Data source requirements
- Recipient type requirements
- Age restrictions
- Required member flags

#### No Quotas

The following are not applied:

- Wealth ranking
- PMT proxy calculations
- Female-headed quotas
- Youth quotas
- Reserve lists

#### Priority Ordering

A configured `priority_flag` can prioritize otherwise eligible households.

#### Selection Logic

The first `targetCount` eligible households are selected.

---

## Configuration

The module exposes these primary configuration sections:

```text
program_eligibility_rules
program_specific_export_columns
workbook_column_labels
individual_workbook_fields
individual_workbook_column_order
export_column_options_overrides
kyc_workbook_programmes
```

These values are stored in the module's `ModuleConfiguration`.

The configuration remains backend-owned. The permission-checked
`validationProgrammes` query exposes programme codes, resolved subjects,
effective export columns and the individual decision contract to the frontend.

`kyc_workbook_programmes` is an optional list of programme codes whose
household validation workbooks include KYC fields. It is empty by default.
Set it in the module configuration to enable capture for specific programmes:

```json
{
  "kyc_workbook_programmes": ["PWP"]
}
```

KYC details are submitted through the existing protected approval workflow and
are never applied by the validation upload itself.
The workbook highlights identical National ID and account-number values, as
well as duplicate National IDs or account numbers across household rows. KYC
submission is blocked for affected records until those values are corrected.

When an upload has validation or KYC errors, users with permission `958004`
also receive one Excel error report containing affected household rows and
error messages. The GraphQL upload result exposes this as `errorReportFileName`
and `errorReportFileBase64`.

---

### Program Eligibility Rules

Defines:

- Eligibility requirements
- Selection strategy
- Priority ordering

#### Default Configuration

```python
"program_eligibility_rules": {
    "PWP": {
        "member_flag": "fit_for_work",
        "require_primary_worker_national_id": True,
        "selection_strategy": {
            "female_headed_percentage": 40,
            "youth_headed_percentage": 40,
            "reserve_percentage": 20,
        },
    },
}
```

#### Supported Rule Properties

```text
selection_strategy
requires_data_source
requires_recipient_type
member_flag
requires_primary_worker
member_min_age
member_max_age
priority_flag
require_primary_worker_national_id
prefill_primary_worker
excluded_export_columns
```

`requires_primary_worker` is an optional JSON boolean for household programmes.
When `true`, only members with a truthy
`GroupIndividual.json_ext.primary_worker` are eligible. Missing, null or false
worker flags exclude a member. Omitted or `false` preserves existing selection
behaviour. A primary recipient or household head does not qualify without this
membership flag. Existing `member_flag` rules continue to read
`Individual.json_ext`; `member_flag: "primary_worker"` does not read the
membership's worker designation.

For an instance using existing PWP-sourced records for RMEP, update its RMEP rule
under `program_eligibility_rules`:

```json
"RMEP": {
    "requires_data_source": "PWP",
    "requires_primary_worker": true,
    "priority_flag": "business_experience"
}
```

The worker filter applies before household selection, so eligible-member counts,
preview and Excel rows all use the same restricted members. A household with five
members and one qualifying worker produces one member row; households with no
qualifying members are excluded. Population totals still describe all active
members in scope, and `target_count` still counts households. Multiple flagged
members remain eligible; this rule does not choose a replacement worker.

This uses the flag already stored in the instance, without checking remote PWP
enrolment or changing imports, worker assignments or upload decisions. Keep
`subject` omitted or `HOUSEHOLD`; `INDIVIDUAL` validation does not support this
rule. Select RMEP explicitly (`benefitPlanCode: "RMEP"`); an omitted programme
code retains the existing PWP fallback. Apply the RMEP override only after
deploying backend support, preserve the other programme rules and export-column
settings, and reload the affected application processes after updating the
`household_validation` backend ModuleConfiguration. No database migration is
required.

PWP enables `require_primary_worker_national_id` by default. A selected primary
worker must therefore have a national ID either in the uploaded workbook or
already on their Individual record. Other programmes keep the previous behavior
unless the rule is explicitly set to `true`.

#### Workbook options

Two optional rule keys shape a household programme's validation workbook. Both
default to the existing behaviour.

- `prefill_primary_worker` (boolean): export `primary_worker` as `YES` for
  members whose `GroupIndividual.json_ext.primary_worker` is truthy, instead of
  leaving it blank. Use it when the source already named the worker (e.g. RMEP
  from PWP). The field officer can still change it.
- `excluded_export_columns` (list): display-only columns left out of the
  workbook. Allowed: `relationship`, `marital_status`, `disability`,
  `fit_for_work`, `pmt_score`, `project` (which also drops the hidden
  `project_id`). Uploads of that programme's batches do not require them, and
  the protected-field check skips them.

```json
"RMEP": {
    "requires_data_source": "PWP",
    "requires_primary_worker": true,
    "priority_flag": "business_experience",
    "prefill_primary_worker": true,
    "excluded_export_columns": ["relationship", "marital_status", "fit_for_work", "pmt_score", "project"]
}
```

An instance-level `program_eligibility_rules.PWP` setting replaces the complete
PWP default rule; it is not merged field by field. Deployments with a saved PWP
rule must explicitly include `"require_primary_worker_national_id": true` to
retain this requirement. Set it to `false` (or omit it for non-PWP programmes)
only when the previous behavior is intended.

#### Selection Strategy

When present:

```text
Quota-based selection runs
```

When absent:

```text
Program-based selection runs
```

---

### Migrating from Legacy Configuration

The following legacy configuration keys are no longer used:

```text
female_headed_percentage
youth_percentage
reserve_percentage
```

Use:

```python
program_eligibility_rules["PWP"]["selection_strategy"]
```

instead.

Also retired, with no replacement needed (folded into `program_specific_export_columns`):

```text
business_columns_enabled
business_type_options
```

The module logs warnings when retired configuration keys are detected.

---

## UMEP Individual Validation

Add `"UMEP": {"subject": "INDIVIDUAL", "data_source": "ubr"}` to the
existing `program_eligibility_rules`. Omitted subjects remain `HOUSEHOLD`; other
subject values are rejected. Individual rules accept `subject`, an optional
non-empty `data_source`, an optional `requires_json_ext` and an optional `priority_flag` only. Set the source to the UMEP Phase's
`json_ext.data_source`; when omitted, both validation and enrolment default to
`ubr`, including legacy missing, null and empty source tags. Surrounding whitespace
in a configured individual source is stripped when read; case is preserved and
other source keys match exactly. Candidates are accessible, non-deleted individuals
outside active households, filtered through `Individual.location` and ordered by primary key.
Targets count people.

`requires_json_ext` keeps only individuals whose `json_ext` carries every listed
top-level key with exactly that string, number or boolean, e.g.
`{"umep_2026_r1_desk_appraisal": "SHORTLISTED"}` for applicants the UMEP 2026-R1
desk appraisal shortlisted (the appraisal's `shortlist.individual_field`). It is saved with the list, and upload rejects rows whose individual
no longer matches it. Omitted, selection is unchanged.

`priority_flag` names an individual `json_ext` key, e.g. `"business_experience"` for RMEP.
Candidates whose value is truthy (`true`, `1`, `"Yes"`, `"Y"`, `"True"`, `"1"`) are selected
before the others, so a target fills with them first; each part keeps primary-key order and
counts are unchanged. Omitted, selection is unchanged.

The source-rule names deliberately retain different matching contracts:
household `requires_data_source` is an optional member eligibility requirement,
with case-insensitive matching and no implicit source default. Individual
`data_source` scopes candidates through enrolment's `data_source_q` semantics,
including the UBR default and legacy-tag handling above. Keeping both contracts
preserves existing household deployments while aligning individual validation
with the UMEP enrolment population.

Deployment configuration is maintained in
[nlgfc2024/coremis-configs](https://github.com/nlgfc2024/coremis-configs/blob/main/household_validation/umep.household_validation.config.json).
Its per-instance file contains the complete UMEP rules, programme-specific columns
and option overrides. Saved top-level blocks **replace** defaults, without deep
merge. Use the instance file as a whole; retain other programme entries explicitly
if configuring a shared deployment. The default module configuration remains
household-only. Configuration rules are validated on save through the core module
configuration registry and again at startup.

### Enabling an individual programme

Configure these blocks in the `household_validation` ModuleConfiguration, using
the same programme code as the selected Phase:

| Configuration block | Contract |
| --- | --- |
| `program_eligibility_rules["UMEP"]` | Set `subject` to `INDIVIDUAL` and optionally set `data_source` to the Phase's source and `requires_json_ext` to the required individual values. Omitted subjects retain the household workflow. |
| `program_specific_export_columns["UMEP"]` | Define editable answers with the [supported column properties](#supported-properties). Match JSON field names, types and option strings to the enrolment profile's score inputs. |
| `individual_workbook_fields["UMEP"]` | Define protected descriptive columns with `column_name` and exactly one `json_ext_key` or `location_type`; see the [workbook example](#saved-individual-lists-and-workbooks). |
| `individual_workbook_column_order["UMEP"]` | Set the complete Excel column order, including identity, display fields, answers, notes and Decision; see below. |
| `export_column_options_overrides` | Override dropdowns by editable column `key` across programmes. Use distinct keys when programmes need different options. |

Build complete blocks before saving: top-level dictionaries replace defaults and
are not deeply merged. In a shared instance, retain the PWP, UPG and RMEP entries
alongside the individual programme. The maintained UMEP file describes an
individual-only instance; copying its blocks alone would replace those household
entries. Keep business definitions and ranking values in instance configuration,
rather than application code. Save through ModuleConfiguration validation and
restart backend workers to load the saved values. Changing a Phase's type alone
does not enable individual validation.

Configure enrolment separately with
`registry_individual_verification_field: "validation_status"` and
`registry_verified_individual_value: "VERIFIED"`, and match the Phase source and
profile to the validation configuration. The maintained
[UMEP enrolment configuration](https://github.com/nlgfc2024/coremis-configs/blob/main/enrolment/umep.enrollment.config.json)
provides an instance example. Enrolment still applies its own eligibility,
ranking threshold and capacity: VERIFIED does not enrol a person or guarantee a
place. A person below the score threshold can remain in the unranked eligibility
pool while being excluded from ranked selection. Phase capacity does not limit
validation-list size.

On the frontend, retain the R/D/W/V picker chain in `validationListFilters`.
Individual defaults are `district`, `ta`, `gvh`, `village` and `targetCount`, with
`excludeValidated` as an opt-in filter. Picker labels come from the instance
language pack (`location.Location0Picker.label` through
`location.Location3Picker.label`); omitting a workbook display column does not
remove that geographic filter level. The contributed **Validate** action requires
an individual programme, an editable context and rights `958001` and `958002`.
Retain ordinary Individuals **Upload** and **Upload History** actions. Old
`953xxx` rights do not authorize validation. Programme-discovery failures must
offer a retry and preserve the household generation path. Saved history and error
reports use `958003` and `958004` respectively, as detailed below.

### Decision and household compatibility

The individual decision contract is **VERIFIED / NOT_VERIFIED only**. Leading and
trailing whitespace is trimmed and case normalised. Blank/null decisions skip the
whole row without changes; unsupported values, including REJECTED and Yes/No, are
invalid. VERIFIED decisions must satisfy applicable configured required fields.
NOT_VERIFIED decisions allow blank business answers (for example, when a business
does not exist or a person cannot be reached); omitted answers preserve stored
values, subject to the configured dependency rules. Supplied answers for either
decision must satisfy dependencies, types, options and numeric bounds. Household
Primary Worker/status rules are unchanged.

Household uploads exclude individual programme columns from their registry. A
known generated household batch selects columns from its stored programme code;
an empty or null code uses the default PWP columns, matching list generation.
Required fields remain enforced even if their header is removed. Upload fails
with a configuration error if an explicit programme code no longer has configured
columns. Older household files without issued programme metadata retain the
existing permissive merge of household definitions. Individual workbooks continue
to use their saved column snapshots. This prevents enabling UMEP from adding
unrelated required fields to PWP, UPG or RMEP uploads, or loosening their select options.

The read-only queries below reuse right `958001`. They expose programme metadata
and current candidates; candidate results are not a saved workbook list.

```graphql
query {
  validationProgrammes {
    benefitPlanCode subject dataSource columns decisionValues blankDecisionBehavior
  }
  individualValidationCandidates(
    benefitPlanCode: "UMEP", districtCode: "CITY_CODE",
    excludeValidated: true, targetCount: 100, first: 20, offset: 0
  ) {
    eligibleIndividuals selectedIndividuals hasNextPage
    items { id firstName lastName dob locationId }
  }
}
```

`benefitPlanCode` is required for individual candidates. `first` defaults to 20
and accepts 0–100; `offset` is non-negative. Geographic filters use each person's
own location, with no household fallback. `targetCount: 0` selects none; omitting
the target selects all eligible candidates before pagination. Programme discovery
exposes configured entries only. Existing household queries and mutations retain
their household behavior.

`excludeValidated: true` excludes people whose individual `validation_status` is
`VERIFIED` or `NOT_VERIFIED`, before counting, targeting and pagination. Missing,
null, blank and unsupported statuses remain candidates. The default is `false`
so existing calls can still select people for revalidation. This is an explicit
status filter, not a date cutoff. Live candidate counts are computed per request;
the query is not a persisted list or cached snapshot.

### Saved individual lists and workbooks

`generateIndividualValidationList` uses the individual programme's selection
service and creates an existing validation batch. `batch.json_ext` stores the
programme, effective rule/source, resolved editable columns (including option
overrides), protected display-field definitions, filters and issued counts.
Ordered identities and descriptive snapshots are stored in existing
`HouseholdValidationBatchRow` records, marked `INDIVIDUAL_SELECTION` with a null
`upload_attempt_id`; later upload attempts use different rows. Generation writes
selection rows and their history in chunks of 500 within the same transaction.
Preview and re-export read the saved values; later registry or configuration
edits do not change those values. Decision cells start blank, including on
revalidation lists.

Editable business cells also start blank, regardless of existing registry
answers. Only deliberately supplied answers are parsed into updates; issuing a
list does not pre-fill old values that could later overwrite newer registry
changes or clear dependants. VERIFIED requires fresh applicable answers, while
NOT_VERIFIED can leave business cells blank to preserve current values. An
explicit dependency answer may still clear an inapplicable dependent field.
Protected descriptive columns continue to carry their configured saved values.

Candidate identities are materialized once for selection and issued counts.
Snapshots are built from those selected IDs rather than re-evaluating eligibility.
If a selected identity disappears before its snapshot can be saved, generation
rolls back and asks the caller to generate again instead of substituting people
or silently shortening the issued list.

```graphql
mutation {
  generateIndividualValidationList(
    benefitPlanCode: "UMEP", districtCode: "CITY_CODE",
    excludeValidated: true, targetCount: 100
  ) { batchId fileName fileBase64 eligibleIndividuals selectedIndividuals generatedAt }
}
```

```graphql
query SavedIndividualList($id: UUID!) {
  individualValidationList(batchId: $id, first: 20, offset: 0) {
    batchId columns displayFields items eligibleIndividuals selectedIndividuals hasNextPage
    availableIndividuals deletedIndividuals missingIndividuals inaccessibleIndividuals
  }
  individualValidationListExport(batchId: $id) {
    batchId fileName fileBase64 eligibleIndividuals selectedIndividuals
    availableIndividuals deletedIndividuals missingIndividuals inaccessibleIndividuals
  }
}
```

`items` contains saved row dictionaries for individuals who are currently active
and within the caller's access. Preview uses SQL `LIMIT`/`OFFSET` over those saved
rows rather than loading every snapshot or constructing an in-memory ID list.
It does not rerun candidate selection. `eligibleIndividuals` and
`selectedIndividuals` remain the issued counts. Current availability is reported
separately: `availableIndividuals`, soft-deleted `deletedIndividuals`, physically
missing `missingIndividuals`, and active `inaccessibleIndividuals` outside the
caller's scope. `hasNextPage` and offsets refer to the available rows. Re-export
includes the same available subset in the saved order, with omission counts in
both the GraphQL response and hidden workbook metadata. A deletion or scope
change to one person does not block the remaining list.

Generation requires `958001`. Saved preview and re-export require the configured
history right (`958003`), while parsing requires the upload right (`958002`).
A reader must have at least one currently accessible selected person, or be the
batch creator or an administrator. A creator/admin with no accessible people may
read omission counts and export an empty workbook, but cannot retrieve personal
snapshots outside their current scope. Historical household batches and workbook
APIs retain their existing behaviour.

There is no confirmed production UMEP list-size estimate. The paging regression
covers 2,004 selected individuals. With no `targetCount`, generation still selects
all eligible individuals; use geographic filters or a target for operational
workbook sizes. Export and parsing necessarily process the whole workbook in
memory; this change bounds preview snapshot loading, not workbook memory use.

Protected display columns are configured per programme through
`individual_workbook_fields`. Each definition supplies `column_name` and exactly
one of `json_ext_key` or `location_type` (`R`, `D`, `W` or `V`). Labels and identity
source keys are deployment choices; the backend supplies no UMEP-specific labels.
UMEP maps `R` to City, `D` (TA) to Constituency, `W` (GVH) to Ward and `V`
to Neighbourhood. The individual validation workbook intentionally omits
Constituency: its configured geography columns are City, Ward and Neighbourhood.
This workbook subset does not remove `D` from the location hierarchy. Its
workbook display configuration is:

```json
{
  "individual_workbook_fields": {
    "UMEP": [
      {"column_name": "National ID", "json_ext_key": "national_id"},
      {"column_name": "Gender", "json_ext_key": "gender"},
      {"column_name": "City", "location_type": "R"},
      {"column_name": "Ward", "location_type": "W"},
      {"column_name": "Neighbourhood", "location_type": "V"}
    ]
  }
}
```

The source keys and location types must match that deployment's registry. An
absent programme entry means no extra protected display columns. These
read-only fields are saved with the issued list and checked during parsing;
editable business fields continue to use `program_specific_export_columns` and
`export_column_options_overrides`. Duplicate or reserved display names, invalid
sources and collisions with editable columns prevent list generation.

`individual_workbook_column_order` optionally sets the **entire** Excel order per
programme. Each list must contain every column exactly once, using:

- Core field names: `batch_id`, `individual_uuid`, `first_name`, `last_name`,
  `dob`, `decision`, `validation_notes`.
- Protected display fields: their exact `column_name` in `individual_workbook_fields`.
- Editable assessment fields: their stable `key` in `program_specific_export_columns`,
  rather than their label or `target_individual_json_ext_key`.

The two identity columns count towards Excel letters even when hidden. Identifiers
are exact and case-sensitive; programme codes are trimmed and case-insensitive.
There are no implicit appended columns or wildcard entries. Missing, duplicate,
unknown or ambiguous identifiers fail at configuration load/save and generation.
When changing the configured field set, update its complete order in the same save.
An absent programme entry retains the existing order: identity, display fields,
Decision, notes, then assessment fields. An empty list is an error.

The deployment-specific [UMEP UAT-049 configuration](https://github.com/nlgfc2024/coremis-configs/blob/mw/develop/household_validation/umep.household_validation.config.json)
is maintained separately in `coremis-configs`. Its 40-column order places identity/residence in A–J, assessment answers
in K–AG, Business address in AH, Business GPS location in AI, the existing name,
designation and date fields in AJ–AL, notes in AM and Decision in AN. The existing
`dd_approver_*` labels/targets are preserved; UAT's assessor terminology does not
silently rename approval data. Header labels can be changed through `column_name`
if the programme confirms that terminology.

The resolved header order is saved as `batch.json_ext.column_order`. Re-export
uses that snapshot, and historical batches without it keep their original layout
even after live configuration changes. Generate a new batch to issue the new
layout. Saved-list preview responses expose the resolved headers as `columnOrder`
for clients that need to match Excel; existing frontend clients may continue using
their own preview layout. Upload still maps cells by header, so a valid workbook's
columns may be rearranged without changing the selected identities, permissions,
protected values, decision meaning or required-answer checks. Dropdowns, numeric
rules, dependencies, protection and hidden identities follow the actual positions.
Frozen panes follow any leading hidden identity columns and always freeze row 1.
This setting applies only to individual workbooks and requires no schema migration.

The individual workbook contains protected batch/individual identity and
descriptive fields, plus editable decisions, notes and configured programme
columns. It does not require a household, household head or Primary Worker.
`IndividualValidationListService(user).parse(bytes_or_file)` requires the upload
right (`958002`) and an existing accessible individual batch. It returns global
file errors and per-row errors/raw values, decisions, notes and parsed JSON-field
updates; it does **not** save upload attempts or apply updates. `valid_rows` is
empty on global file errors and otherwise excludes erroneous rows; a valid row
with `decision is None` must be skipped without applying any fields.

Parsing uses only the batch's saved columns and identity set, checks protected
values, rejects unknown/mixed batches, foreign/duplicate IDs, unexpected/missing
headers and formulas, and enforces applicable types, options, numeric bounds,
dependencies and required fields for VERIFIED decisions. NOT_VERIFIED decisions
may omit business answers. Excel permits blank business cells; parsing enforces
the decision-specific requiredness. A blank decision skips programme-field
validation and updates; a submitted invalid row has no parsed updates to apply.

Current deletion and access checks are per submitted row: a deleted, missing or
inaccessible individual receives a row error with no parsed updates, while other
valid rows remain usable. A removed individual's saved protected fields are
never returned through preview or re-export. Parsing itself creates no upload
attempts or individual updates.

Household uploads reject an existing batch tagged INDIVIDUAL, including deleted
or unsupported individual-list formats. This applies to dry run and commit,
before household attempt rows or batch status can be written. Legacy household
batches retain their existing upload behaviour.

### Applying individual decisions

`uploadIndividualValidationList` requires `958002` and a known generated individual
batch. It uses the saved rule, columns and selected identities, then rechecks each
person's current access, deletion state, source, active-household membership and
saved geography. It does not reapply `excludeValidated` during upload, so retries
and corrections remain possible after an accepted decision.

Upload intersects every saved geographic scope. A matching neighbourhood does
not bypass the saved Ward, Constituency or City scope if a location or its
parents have moved since generation. For UMEP, Constituency is the existing
`D`/TA level: saved `taId`, `taCode` or `taCodes` filters are checked through the
current parent chain even though the workbook omits the Constituency column.
ID/code alternatives within the same level retain their existing matching
behaviour. Dry runs and committed uploads perform the same geographic checks;
an out-of-scope individual receives a row error while other valid rows proceed.
A City-only batch does not impose an additional Constituency restriction, so a
move between constituencies within that City can remain valid. Uploading does
not change the individual's location or the location hierarchy.
If a batch was generated with conflicting parent/child scopes, regenerate it
with consistent filters; upload will not silently drop a saved scope.

```graphql
mutation ValidateIndividuals($file: String!) {
  uploadIndividualValidationList(fileBase64: $file, dryRun: true, sourceFileName: "checked.xlsx") {
    batchId dryRun status rowsRead rowsApplied rowsSkipped errors errorMessages
    wouldUpdate individualsUpdated uploadAttemptId
  }
}
```

Dry run performs parsing and current eligibility checks without changing an
individual, batch, row or history record. `wouldUpdate` predicts changed individuals;
`individualsUpdated` is zero in a dry run and counts actual writes after commit.
Submit again with `dryRun: false` to commit; current state is checked again.

Each committed upload uses one transaction and a new `uploadAttemptId`. These
commits lock their batch row before reading its attempt summaries and current
individual state, so simultaneous uploads for the same batch serialize rather
than overwrite each other's attempt metadata. Committed uploads also lock currently
accessible selected individual rows in primary-key order before reading their JSON.
Overlapping batches therefore merge into the latest locked values instead of
overwriting each other's unrelated updates. Eligibility is checked after acquiring
these locks. Other writers must also read under a row lock or use an atomic update
to protect their own merges; this does not repair stale writes by unrelated code.
Dry runs do not acquire write locks or persist changes; committing still rechecks
current state.

Valid submitted decisions are recorded as APPLIED even if the individual already has
the same values; blank decisions are SKIPPED. Expected row errors are recorded
as ERROR while other valid rows apply, producing PARTIAL_SUCCESS. All-error files
are FAILED; a file with no errors is PROCESSED. Unknown batches are rejected and
never created by upload. Unexpected write failures roll back the entire attempt.

Those outcomes describe individual attempts. Once a batch is PROCESSED or
PARTIAL_SUCCESS, a retry applying zero decisions retains that batch status, including
all-error and blank-only retries. An attempt applying decisions sets the batch to
that attempt's outcome; the batch status is not a cumulative count of verified people.
Every committed attempt still saves its own outcome, and batch JSON records
`last_upload_attempt_id` and `last_upload_status`. The batch picker shows the retained
batch status; immediate results and attempt history show the retry's actual outcome.
Batch upload time, filename and compact error summary describe the latest attempt.

Decisions update `Individual.json_ext.validation_status` directly, together with
valid configured fields and notes. On a decided row, blank or whitespace-only notes
clear an existing `validation_notes` value to JSON null; supplied notes replace it.
Blank-decision rows leave notes and all other values unchanged. Unrelated JSON, household status,
membership and primary workers are preserved. An identical retry creates an audit
attempt and result rows without an unnecessary individual save/history entry.
Corrections create new attempts without replacing earlier decisions. Existing
Individual history and validation batch rows supply the audit trail.

```graphql
query IndividualValidationHistory($batch: UUID!, $attempt: UUID!) {
  individualValidationBatches(first: 20, offset: 0) {
    count hasNextPage
    items { batchId benefitPlanCode generatedAt uploadedAt sourceFileName status selectedIndividuals }
  }
  individualValidationAttempts(batchId: $batch) { count attempts }
  individualValidationAttemptRows(batchId: $batch, uploadAttemptId: $attempt, first: 20, offset: 0) {
    count items hasNextPage
  }
  individualValidationErrorReport(batchId: $batch, uploadAttemptId: $attempt) {
    fileName fileBase64 errorCount
  }
}
```

`individualValidationBatches` requires `958003` and lists recent issued individual
batch summaries in generation order. It returns programme, dates, filename,
status and issued-person count, with no selected identities or raw snapshots.
Creators/admins can see their batch metadata; other readers need current access
to at least one active selected person. Scope filtering occurs before counts and
SQL pagination (`first` defaults to 20, maximum 100). This supports choosing an
issued list in the frontend without entering its UUID.

Attempt history/rows require `958003`; the attempt-specific CSV error report requires
`958004`. No new rights are introduced. Batch creators, administrators or users
with current access to selected individuals may access attempt metadata, subject
to those rights. Personal row data is returned only for individuals currently
visible to the reader; other rows have `redacted: true`, no individual ID and empty
raw/JSON values. CSV reports use the saved programme columns and the same redaction.
Rows without a linked individual (for example, invalid or foreign workbook identities)
retain their correction error message, while their submitted raw/JSON values and
identity remain hidden. Linked individuals who are deleted or outside current access
still have their row-specific error message redacted along with their personal data.
Deleted or inaccessible people produce individual row errors rather than blocking
processing of the rest of an authorized upload.

Attempt summaries retain counters, outcome, actor, filename and timing metadata;
new summaries do not duplicate the full `error_messages` list. The immediate
upload/dry-run response still includes those messages. Detailed committed errors
remain on their attempt rows and in the CSV report, with a compact current-attempt
error summary on the batch.

Attempt rows use SQL pagination: `first` defaults to 20 and accepts integers from
0 to 100; `offset` defaults to 0 and must be a non-negative integer. Invalid
ranges are rejected. `count` is the total number of rows in that
attempt, including redacted rows; `items` is the requested page and `hasNextPage`
indicates whether more rows remain. Clients that previously assumed all rows were
returned must paginate. The attempt-specific CSV always includes every error row,
independent of the result page size, and applies the same current-access redaction.

---

## Program-Specific Export Columns

Additional Excel columns can be configured per program using:

```text
program_specific_export_columns
```

Standard validation workbook headings can be overridden using
`workbook_column_labels`, keyed by the stable internal column names. Any
omitted keys retain their existing labels. The same effective labels are used
when exporting and parsing workbooks, so uploaded workbooks match their
configured headings. Previous default headings remain accepted for workbooks
already issued before a label override:

```json
{
  "workbook_column_labels": {
    "member_name": "Participant full name"
  }
}
```

Labels must be non-empty and unique after normalization. Program-specific
`column_name` values must not collide with standard headings or create an
ambiguous extra-column heading.

Example:

```python
{
    "key": "business_type",
    "column_name": "Type of Business",
    "target_individual_json_ext_key": "type_of_business",
    "type": "select",
    "options": ["Crop farming", "Livestock farming", "Grocery shop"],
    "required": True
}
```

### Supported Types

```text
select
number
text
```

### Supported Properties

```text
key
column_name
target_individual_json_ext_key
type
options
required
depends_on
min
max
```

### Dependencies

Example:

```python
"depends_on": {
    "key": "has_business",
    "equals": "Yes"
}
```

The field becomes active only when the dependency condition is satisfied.

---

### Export Column Option Overrides

For simple dropdown customizations:

```json
{
  "export_column_options_overrides": {
    "business_type": [
      "Rice farming",
      "Retail shop",
      "Transport services"
    ]
  }
}
```

This avoids redefining the complete column configuration.

---

## GraphQL API

### Available Queries

```text
householdValidationProjects
householdValidationPreview
householdValidationBatches
householdValidationBatchRows
householdValidationBatchErrorReport
```

### Available Mutations

```text
generateHouseholdValidationList
uploadHouseholdValidationList
```

---

### Project Lookup

```graphql
query {
  householdValidationProjects(locationCode: "DISTRICT_CODE") {
    count
    projects {
      id
      name
      status
      locationId
    }
  }
}
```

---

### Generate Validation Workbook

```graphql
mutation {
  generateHouseholdValidationList(
    districtCode: "DISTRICT_CODE"
    targetCount: 100
  ) {
    batchId
    fileName
    fileBase64
    selectedHouseholds
    selectedIndividuals
    generatedAt
  }
}
```

The returned `fileBase64` contains the Excel workbook content.

---

### Preview Selection

```graphql
query {
  householdValidationPreview(
    districtCode: "DISTRICT_CODE"
    targetCount: 100
  ) {
    totalCount
    edges {
      node {
        groupCode
        headName
        village
        wealthQuintile
      }
    }
  }
}
```

---

### Batch History

```graphql
query {
  householdValidationBatches {
    count
    batches {
      id
      status
      generatedAt
      uploadedAt
    }
  }
}
```

---

### Upload Validation Workbook

```graphql
mutation UploadValidationList($fileBase64: String!) {
  uploadHouseholdValidationList(
    fileBase64: $fileBase64
    dryRun: true
    sourceFileName: "validation_list.xlsx"
  ) {
    batchId
    rowsRead
    errors
  }
}
```

Recommended workflow:

1. Upload with `dryRun: true`
2. Resolve validation errors
3. Upload again with `dryRun: false`

---

## Excel Export and Upload

### Verification Rules

#### Participant Status

| Condition | Status |
|------------|---------|
| Primary Worker answered (`YES` or `NO`) | VERIFIED |
| Primary Worker blank | NOT_VERIFIED |

#### Household Status

| Condition | Status |
|------------|---------|
| Exactly one Primary Worker | VERIFIED |
| No Primary Worker selected | NOT_VERIFIED |
| Multiple Primary Workers selected | REJECTED |

Each household can have only one Primary Worker. A Project can be selected only
on that Primary Worker's row; Project cells on other rows have an empty dropdown,
and stale selections are highlighted for correction.

---

### Workbook Integrity Rules

- Hidden identifier columns must not be removed.
- The visible `Row Type` column identifies `MAIN` and `RESERVE` rows and is locked
  against editing.
- Protected fields must not be modified.
- Duplicate headers are rejected.
- Upload recalculates verification status.
- Protected data is validated for tampering.

---

### Additional Columns Rules

- Additional columns are configurable per program.
- Upload validation enforces configured business rules.
- Invalid business data results in row-level validation errors.

---

### Upload Processing

The upload process:

1. Parses workbook contents.
2. Validates workbook structure.
3. Validates household and participant data.
4. Applies updates.
5. Records batch outcomes.
6. Generates error reports when required.

If any row in a household has invalid upload data, including a Project assigned
to someone other than its Primary Worker, the household is rejected rather than
partially applied.

Primary Worker assignments are saved to both `GroupIndividual.json_ext.primary_worker`
and `Individual.json_ext.primary_worker` as JSON booleans. The membership remains
the authoritative assignment used by enrolment and KYC. A single workbook YES
clears both flags on the other active members before selecting the worker,
including members omitted from the workbook. Re-uploading an existing selection
repairs missing or stale individual flags for the selected worker. Explicit NO
answers clear both flags only when either is truthy; absent or false flags are
left unchanged, avoiding unnecessary writes and history rows. Blank answers
preserve the assignment unless a valid replacement is selected.
Rejected/invalid households and dry runs do not change either flag. A failed
service result raises an error so the transaction rolls back both assignments.
Existing unrelated JSON fields and membership roles/recipient types are preserved.

---

## Testing

### Lint

```bash
flake8 --max-line-length=120 openimis-be-household_validation_py/household_validation
```

### Compilation Check

```bash
python3 -m compileall -q openimis-be-household_validation_py/household_validation
```

### Test Suite

```bash
cd openimis-be_py/openIMIS

PYTHONPATH="<path-to-this-checkout>:$PYTHONPATH" \
../.venv/bin/python manage.py test household_validation --keepdb
```

### Individual programme acceptance

The acceptance suite uses synthetic records and real SQL update procedures.
It runs with a self-contained synthetic configuration by default. To exercise
an instance's validation columns and enrolment profile, supply both optional
configuration paths together. From the assembled backend's `openIMIS` directory,
using isolated test PostgreSQL:

```bash
UMEP_VALIDATION_CONFIG=/path/to/coremis-configs/household_validation/umep.household_validation.config.json \
UMEP_ENROLMENT_CONFIG=/path/to/coremis-configs/enrolment/umep.enrollment.config.json \
python manage.py test household_validation.test_umep_acceptance --keepdb --noinput
python manage.py test social_protection.tests.test_beneficiary_update_validation_preservation \
  social_protection.tests.test_workflows_beneficiaries_update \
  enrolment.tests.test_services enrolment.tests.test_data_source --keepdb --noinput
```

Use compatible installed module revisions for cross-module checks. A skip for
missing enrolment support or PostgreSQL does not verify acceptance.
