import graphene
from graphene.types.generic import GenericScalar


class ValidationProgrammeGQLType(graphene.ObjectType):
    benefit_plan_code = graphene.String(required=True)
    subject = graphene.String(required=True)
    data_source = graphene.String()
    columns = GenericScalar()
    decision_values = graphene.List(graphene.String)
    blank_decision_behavior = graphene.String()


class IndividualValidationCandidateGQLType(graphene.ObjectType):
    id = graphene.UUID()
    first_name = graphene.String()
    last_name = graphene.String()
    dob = graphene.Date()
    location_id = graphene.Int()


class IndividualValidationCandidatesGQLType(graphene.ObjectType):
    eligible_individuals = graphene.Int()
    selected_individuals = graphene.Int()
    items = graphene.List(IndividualValidationCandidateGQLType)
    has_next_page = graphene.Boolean()


class IndividualValidationSavedListGQLType(graphene.ObjectType):
    batch_id = graphene.UUID()
    eligible_individuals = graphene.Int()
    selected_individuals = graphene.Int()
    available_individuals = graphene.Int()
    deleted_individuals = graphene.Int()
    missing_individuals = graphene.Int()
    inaccessible_individuals = graphene.Int()
    display_fields = GenericScalar()
    column_order = graphene.List(graphene.String)
    columns = GenericScalar()
    items = graphene.List(GenericScalar)
    has_next_page = graphene.Boolean()


class IndividualValidationBatchSummaryGQLType(graphene.ObjectType):
    batch_id = graphene.UUID()
    benefit_plan_code = graphene.String()
    generated_at = graphene.DateTime()
    uploaded_at = graphene.DateTime()
    source_file_name = graphene.String()
    status = graphene.String()
    selected_individuals = graphene.Int()


class IndividualValidationBatchesGQLType(graphene.ObjectType):
    count = graphene.Int()
    has_next_page = graphene.Boolean()
    items = graphene.List(IndividualValidationBatchSummaryGQLType)


class IndividualValidationAttemptsGQLType(graphene.ObjectType):
    count = graphene.Int()
    attempts = graphene.List(GenericScalar)


class IndividualValidationAttemptRowsGQLType(graphene.ObjectType):
    count = graphene.Int()
    items = graphene.List(GenericScalar)
    has_next_page = graphene.Boolean()


class IndividualValidationErrorReportGQLType(graphene.ObjectType):
    batch_id = graphene.UUID()
    upload_attempt_id = graphene.UUID()
    file_name = graphene.String()
    file_base64 = graphene.String()
    error_count = graphene.Int()


class HouseholdValidationProjectGQLType(graphene.ObjectType):
    id = graphene.String()
    name = graphene.String()
    status = graphene.String()
    location_id = graphene.String()


class HouseholdValidationBatchGQLType(graphene.ObjectType):
    id = graphene.UUID()
    source_file_name = graphene.String()
    status = graphene.String()
    district_id = graphene.Int()
    ta_id = graphene.Int()
    village_id = graphene.Int()
    hotspot_code = graphene.String()
    catchment_code = graphene.String()
    exclude_verified_after = graphene.Date()
    target_count = graphene.Int()
    generated_at = graphene.DateTime()
    uploaded_at = graphene.DateTime()
    error_summary = graphene.String()
    json_ext = GenericScalar()


class HouseholdValidationBatchRowGQLType(graphene.ObjectType):
    id = graphene.UUID()
    batch_id = graphene.UUID()
    upload_attempt_id = graphene.UUID()
    group_id = graphene.UUID()
    group_individual_id = graphene.UUID()
    individual_id = graphene.UUID()
    project_id = graphene.UUID()
    row_number = graphene.Int()
    verified = graphene.Boolean()
    validation_date = graphene.Date()
    status = graphene.String()
    error_message = graphene.String()
    raw_row = GenericScalar()
    json_ext = GenericScalar()


class HouseholdValidationPreviewRowGQLType(graphene.ObjectType):
    row_type = graphene.String()
    category = graphene.String()
    group_uuid = graphene.String()
    group_code = graphene.String()
    head_name = graphene.String()
    individual_uuid = graphene.String()
    individual_first_name = graphene.String()
    individual_last_name = graphene.String()
    individual_dob = graphene.Date()
    individual_age = graphene.Int()
    individual_gender = graphene.String()
    fit_for_work = graphene.Boolean()
    current_recipient_type = graphene.String()
    region = graphene.String()
    district = graphene.String()
    municipality = graphene.String()
    village = graphene.String()
    wealth_quintile = graphene.String()
    last_verified_date = graphene.Date()
    validation_status = graphene.String()
    kyc_status = graphene.String()
    prospective_projects = graphene.List(graphene.String)


class HouseholdValidationPreviewEdgeGQLType(graphene.ObjectType):
    node = graphene.Field(HouseholdValidationPreviewRowGQLType)


class HouseholdValidationPreviewPageInfoGQLType(graphene.ObjectType):
    has_next_page = graphene.Boolean()
    has_previous_page = graphene.Boolean()
    start_cursor = graphene.String()
    end_cursor = graphene.String()


class HouseholdValidationPreviewGQLType(graphene.ObjectType):
    edges = graphene.List(HouseholdValidationPreviewEdgeGQLType)
    total_count = graphene.Int()
    page_info = graphene.Field(HouseholdValidationPreviewPageInfoGQLType)


class HouseholdValidationProjectsGQLType(graphene.ObjectType):
    projects = graphene.List(HouseholdValidationProjectGQLType)
    count = graphene.Int()


class HouseholdValidationBatchesGQLType(graphene.ObjectType):
    batches = graphene.List(HouseholdValidationBatchGQLType)
    count = graphene.Int()


class HouseholdValidationBatchRowsGQLType(graphene.ObjectType):
    rows = graphene.List(HouseholdValidationBatchRowGQLType)
    count = graphene.Int()
    file_name = graphene.String()
    file_base64 = graphene.String()


class HouseholdValidationErrorReportGQLType(graphene.ObjectType):
    batch_id = graphene.UUID()
    file_name = graphene.String()
    file_base64 = graphene.String()
    error_count = graphene.Int()
