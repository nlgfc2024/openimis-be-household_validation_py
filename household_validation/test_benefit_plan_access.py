import base64
from datetime import date
from importlib import import_module
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.core.signing import Signer
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from openpyxl import Workbook

from core.test_helpers import create_test_technical_user
from individual.models import Group, GroupIndividual, Individual
from location.models import Location
from project_social_protection.models import Project
from social_protection.apps import SocialProtectionConfig
from social_protection.models import BenefitPlan, UserBenefitPlanAccess

from household_validation.benefit_plan_access import (
    access_control_enabled,
    filter_batches,
    require_batch_access,
    resolve_benefit_plan,
)
from household_validation.apps import DEFAULT_CONFIG, HouseholdValidationConfig
from household_validation.gql_mutations import GenerateHouseholdValidationListMutation
from household_validation.individual_lists import IndividualValidationListService
from household_validation.individual_upload import IndividualValidationUploadService
from household_validation.models import HouseholdValidationBatch, HouseholdValidationBatchRow
from household_validation.programmes import configured_programmes
from household_validation.schema import Query
from household_validation.services import (
    EligibleHouseholdSelectionService, HouseholdValidationProjectLookupService, HouseholdValidationUploadService,
)
from household_validation.upload import REQUIRED_UPLOAD_COLUMNS, VALIDATION_LIST_SHEET


class HouseholdValidationAccessFlagTests(SimpleTestCase):
    def test_reads_social_protection_access_control_flag(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                with patch.object(SocialProtectionConfig, "enable_benefit_plan_access_control", enabled):
                    self.assertEqual(access_control_enabled(), enabled)

    def test_access_control_is_disabled_without_social_protection(self):
        with patch("household_validation.benefit_plan_access.apps.is_installed", return_value=False):
            self.assertFalse(access_control_enabled())

    def test_programmes_load_when_access_control_is_disabled(self):
        with patch.object(SocialProtectionConfig, "enable_benefit_plan_access_control", False):
            with patch.object(HouseholdValidationConfig, "program_eligibility_rules", {"UPG": {}}):
                self.assertEqual(
                    [item["benefit_plan_code"] for item in configured_programmes()],
                    ["UPG"],
                )


@override_settings(ROW_SECURITY=False)
class HouseholdValidationBenefitPlanAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = create_test_technical_user(username="t10-upg-user")
        cls.other_user = create_test_technical_user(
            username="t10-rmep-user"
        )
        cls.superuser = create_test_technical_user(
            username="t10-superuser", super_user=True
        )
        cls.upg = BenefitPlan(code="UPG", name="UPG")
        cls.upg.save(user=cls.superuser)
        cls.rmep = BenefitPlan(code="RMEP", name="RMEP")
        cls.rmep.save(user=cls.superuser)

    def setUp(self):
        self.enabled = SocialProtectionConfig.enable_benefit_plan_access_control
        self.all_access = SocialProtectionConfig.gql_benefit_plan_all_access_perms
        SocialProtectionConfig.enable_benefit_plan_access_control = True
        SocialProtectionConfig.gql_benefit_plan_all_access_perms = ["160006"]
        original = HouseholdValidationConfig.program_eligibility_rules
        self.addCleanup(setattr, HouseholdValidationConfig, "program_eligibility_rules", original)
        HouseholdValidationConfig.program_eligibility_rules = {"UPG": {}, "RMEP": {}}
        columns = patch.object(HouseholdValidationConfig, "program_specific_export_columns", {
            code: DEFAULT_CONFIG["program_specific_export_columns"]["PWP"] for code in ("UPG", "RMEP")
        })
        columns.start()
        self.addCleanup(columns.stop)

    def tearDown(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = self.enabled
        SocialProtectionConfig.gql_benefit_plan_all_access_perms = self.all_access

    def assign(self, user, plan):
        access = UserBenefitPlanAccess(user=user, benefit_plan=plan)
        access.save(user=self.superuser)
        return access

    def batch(self, plan, user=None, code=None):
        batch = HouseholdValidationBatch(
            benefit_plan=plan,
            generated_at=timezone.now(),
            json_ext={"benefit_plan_code": code or plan.code},
        )
        batch.save(user=user or self.user)
        return batch

    def test_programme_resolution_is_isolated_in_both_directions(self):
        self.assign(self.user, self.upg)
        self.assign(self.other_user, self.rmep)

        self.assertEqual(resolve_benefit_plan("upg", self.user), self.upg)
        with self.assertRaises(PermissionDenied):
            resolve_benefit_plan("RMEP", self.user)
        self.assertEqual(resolve_benefit_plan("rmep", self.other_user), self.rmep)
        with self.assertRaises(PermissionDenied):
            resolve_benefit_plan("UPG", self.other_user)

    def test_multiple_assignments_and_superuser_access(self):
        self.assign(self.user, self.upg)
        self.assign(self.user, self.rmep)
        self.assertEqual(resolve_benefit_plan("UPG", self.user), self.upg)
        self.assertEqual(resolve_benefit_plan("RMEP", self.user), self.rmep)
        self.assertEqual(resolve_benefit_plan("RMEP", self.superuser), self.rmep)

    def test_all_plan_permission_does_not_replace_validation_role_rights(self):
        info = SimpleNamespace(context=SimpleNamespace(user=self.user))
        with patch.object(type(self.user), "has_perms", side_effect=lambda perms: list(perms) == ["160006"]):
            self.assertEqual(resolve_benefit_plan("RMEP", self.user), self.rmep)
            with self.assertRaises(PermissionDenied):
                Query.resolve_validation_programmes(None, info)

    def test_no_assignment_cannot_preview_or_create_a_batch(self):
        with self.assertRaises(PermissionDenied):
            EligibleHouseholdSelectionService(self.user).preview(
                benefit_plan_code="UPG"
            )
        with self.assertRaises(PermissionDenied):
            self.batch(self.upg)

    def test_history_filter_and_direct_batch_access_use_plan_ownership(self):
        self.assign(self.user, self.upg)
        upg_batch = self.batch(self.upg)
        rmep_batch = self.batch(self.rmep, user=self.superuser)

        self.assertEqual(list(filter_batches(
            HouseholdValidationBatch.objects.all(), self.user
        )), [upg_batch])
        self.assertEqual(require_batch_access(upg_batch, self.user), upg_batch)
        with self.assertRaises(PermissionDenied):
            require_batch_access(rmep_batch, self.user)

    def test_unresolved_historical_ownership_is_fail_closed_for_restricted_user(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = False
        batch = HouseholdValidationBatch(json_ext={"benefit_plan_code": "UNKNOWN"})
        batch.save(user=self.superuser)
        SocialProtectionConfig.enable_benefit_plan_access_control = True
        self.assign(self.user, self.upg)

        with self.assertRaises(PermissionDenied):
            require_batch_access(batch, self.user)
        self.assertEqual(require_batch_access(batch, self.superuser), batch)

    def test_migration_backfills_only_unambiguous_generated_batch_metadata(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = False
        retired = BenefitPlan(code="rmep", name="T10 retired plan", is_deleted=True)
        retired.save(user=self.superuser)
        batches = []
        for code, generated_at in ((" upg ", timezone.now()), ("RMEP", timezone.now()), ("UPG", None)):
            batch = HouseholdValidationBatch(
                generated_at=generated_at, json_ext={"benefit_plan_code": code},
            )
            batch.save(user=self.superuser)
            batches.append(batch)
        migration = import_module("household_validation.migrations.0006_batch_benefit_plan")
        migration.backfill_benefit_plan(apps, SimpleNamespace(connection=connection))
        for batch, expected in zip(batches, (self.upg.pk, None, None)):
            batch.refresh_from_db()
            self.assertEqual(batch.benefit_plan_id, expected)
            self.assertEqual(batch.history.latest().benefit_plan_id, expected)

    def test_ownership_cannot_change_to_an_unassigned_plan(self):
        self.assign(self.user, self.upg)
        batch = self.batch(self.upg)
        batch.benefit_plan = self.rmep
        with self.assertRaises(PermissionDenied):
            batch.save(user=self.user)

    def test_programme_list_omits_unassigned_plans(self):
        self.assign(self.user, self.upg)
        self.assertEqual(
            [item["benefit_plan_code"] for item in configured_programmes(self.user)],
            ["UPG"],
        )

    def test_feature_disabled_keeps_legacy_programmes_without_plan_rows(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = False
        legacy_user = SimpleNamespace(is_anonymous=False)
        service = EligibleHouseholdSelectionService(legacy_user)
        self.assertEqual(
            service._resolve_eligibility_rule(None),
            DEFAULT_CONFIG["program_eligibility_rules"]["PWP"],
        )
        self.assertTrue(service._resolve_export_columns(None))
        self.assertIsNone(resolve_benefit_plan(None, legacy_user))
        self.assertIsNone(resolve_benefit_plan("NOT-IN-DATABASE", legacy_user))

    def test_enabled_access_control_requires_an_explicit_programme_code(self):
        before = HouseholdValidationBatch.objects.count()
        with self.assertRaisesMessage(
            PermissionDenied, "A Benefit Plan programme is required."
        ):
            EligibleHouseholdSelectionService(self.user).preview()
        self.assertEqual(HouseholdValidationBatch.objects.count(), before)

    @staticmethod
    def workbook(*rows):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = VALIDATION_LIST_SHEET
        sheet.append(list(REQUIRED_UPLOAD_COLUMNS))
        for row in rows:
            sheet.append([row.get(key) for key in REQUIRED_UPLOAD_COLUMNS])
        content = BytesIO()
        workbook.save(content)
        return content.getvalue()

    def test_cross_plan_endpoints_deny_before_returning_data_or_writing(self):
        for user, assigned, other in (
            (self.user, self.upg, self.rmep), (self.other_user, self.rmep, self.upg),
        ):
            self.assign(user, assigned)
            batch = self.batch(other, self.superuser)
            info = SimpleNamespace(context=SimpleNamespace(user=user))
            original_counts = (HouseholdValidationBatch.objects.count(), HouseholdValidationBatchRow.objects.count())
            content = self.workbook({"batch_id": str(batch.pk)})
            with patch.object(type(user), "has_perms", side_effect=lambda perms: list(perms) != ["160006"]):
                result = Query.resolve_household_validation_batches(None, info)
                self.assertNotIn(batch, result.batches)
                for action in (
                    lambda: Query.resolve_household_validation_preview(None, info, benefit_plan_code=other.code),
                    lambda: GenerateHouseholdValidationListMutation.mutate(None, info, benefit_plan_code=other.code),
                    lambda: Query.resolve_household_validation_batch_rows(None, info, batch_id=batch.pk),
                    lambda: Query.resolve_household_validation_rejected_batch_rows(
                        None, info, batch_id=batch.pk, upload_attempt_id=uuid4(),
                    ),
                    lambda: Query.resolve_household_validation_batch_error_report(None, info, batch_id=batch.pk),
                    lambda: HouseholdValidationUploadService(user).upload(content),
                    lambda: HouseholdValidationUploadService(user).upload(content, dry_run=True),
                ):
                    with self.assertRaises(PermissionDenied):
                        action()
            self.assertEqual(original_counts, (
                HouseholdValidationBatch.objects.count(), HouseholdValidationBatchRow.objects.count(),
            ))

    def test_unissued_workbook_identifiers_are_rejected_without_audit_rows(self):
        self.assign(self.user, self.upg)
        batch = self.batch(self.upg)
        group = Group(code="T10-HOUSEHOLD")
        group.save(user=self.superuser)
        member = Individual(first_name="Test", last_name="Member", dob=date(1990, 1, 1))
        member.save(user=self.superuser)
        HouseholdValidationBatchRow(
            batch=batch, group=group, individual=member, row_number=2,
            json_ext={"kind": "HOUSEHOLD_SELECTION"},
        ).save(user=self.superuser)
        row = {
            "batch_id": str(batch.pk), "group_uuid": str(group.pk), "member_uuid": str(member.pk),
        }
        for content in (
            self.workbook({**row, "batch_id": str(uuid4())}),
            self.workbook(row, {**row, "batch_id": None}),
            self.workbook(row, {**row, "batch_id": str(uuid4())}),
            self.workbook({**row, "member_uuid": str(uuid4())}),
            self.workbook({**row, "project_id": str(uuid4()), "project": "Unavailable", "primary_worker": "YES"}),
        ):
            for dry_run in (True, False):
                with self.assertRaises(PermissionDenied):
                    HouseholdValidationUploadService(self.user).upload(content, dry_run=dry_run)
        self.assertEqual(batch.rows.count(), 1)
        batch.refresh_from_db()
        self.assertIsNone(batch.uploaded_at)

    def test_previously_signed_workbook_is_rejected_without_side_effects(self):
        self.assign(self.user, self.upg)
        batch = self.batch(self.upg)
        signed_id = Signer(salt="household-validation-issued-batch").sign(
            str(batch.pk)
        )
        content = self.workbook({"batch_id": signed_id})

        before = (batch.rows.count(), batch.uploaded_at, batch.status)
        for dry_run in (True, False):
            with self.assertRaises(PermissionDenied):
                HouseholdValidationUploadService(self.user).upload(
                    content, dry_run=dry_run
                )
        batch.refresh_from_db()
        self.assertEqual(
            (batch.rows.count(), batch.uploaded_at, batch.status),
            before,
        )

    def test_issued_selection_round_trips_without_existing_beneficiary_records(self):
        self.assign(self.user, self.upg)
        group = Group(code="T10-ISSUED")
        group.save(user=self.superuser)
        member = Individual(
            first_name="Test", last_name="Issued", dob=date(1990, 1, 1),
            json_ext={"fit_for_work": True},
        )
        member.save(user=self.superuser)
        GroupIndividual(group=group, individual=member, role=GroupIndividual.Role.HEAD).save(user=self.superuser)
        info = SimpleNamespace(context=SimpleNamespace(user=self.user))
        with (
            patch.object(type(self.user), "has_perms", side_effect=lambda perms: list(perms) != ["160006"]),
            patch.object(EligibleHouseholdSelectionService, "_base_queryset", return_value=Group.objects.filter(
                pk=group.pk,
            )),
        ):
            result = GenerateHouseholdValidationListMutation.mutate(None, info, benefit_plan_code="UPG")
        batch = HouseholdValidationBatch.objects.get(pk=result.batch_id)
        self.assertEqual(batch.benefit_plan_id, self.upg.pk)
        self.assertEqual(batch.rows.get().individual_id, member.pk)
        dry_run = HouseholdValidationUploadService(self.user).upload(base64.b64decode(result.file_base64), dry_run=True)
        self.assertEqual(dry_run["rows_read"], 1)
        self.assertEqual(batch.rows.count(), 1)

    def test_individual_list_owner_cannot_read_or_upload_after_assignment_revoked(self):
        umep = BenefitPlan(code="UMEP", name="Track 10 UMEP")
        umep.save(user=self.superuser)
        assignment = self.assign(self.user, umep)
        HouseholdValidationConfig.program_eligibility_rules = {"UMEP": {"subject": "INDIVIDUAL"}}
        lists = IndividualValidationListService(self.user)
        uploads = IndividualValidationUploadService(self.user)
        with patch.object(type(self.user), "has_perms", side_effect=lambda perms: list(perms) != ["160006"]):
            batch, workbook = lists.generate("UMEP", target_count=0)
            self.assertEqual(batch.benefit_plan_id, umep.pk)
            assignment.delete(user=self.superuser)
            self.assertEqual(uploads.batches()["count"], 0)
            for action in (
                lambda: lists.preview(batch.pk),
                lambda: lists.export(batch.pk),
                lambda: uploads.history(batch.pk),
                lambda: uploads.upload(workbook, dry_run=True),
                lambda: uploads.upload(workbook),
            ):
                with self.assertRaises(PermissionDenied):
                    action()
        batch.refresh_from_db()
        self.assertIsNone(batch.uploaded_at)
        self.assertFalse(batch.rows.exists())

    @override_settings(ROW_SECURITY=True)
    def test_project_lookup_intersects_geography_and_benefit_plan(self):
        self.assign(self.user, self.upg)
        districts = [
            Location.objects.create(code=code, name=code, type="R", audit_user_id=1)
            for code in ("T10-IN", "T10-OUT")
        ]
        projects = []
        for plan, location in ((self.upg, districts[0]), (self.upg, districts[1]), (self.rmep, districts[0])):
            project = Project(
                benefit_plan=plan, name=f"T10 {plan.code} {location.code}", location=location, working_days=1,
            )
            project.save(user=self.superuser)
            projects.append(project)
        with patch(
            "project_social_protection.scope.allowed_micro_catchment_district_ids", return_value=[districts[0].pk],
        ):
            options = HouseholdValidationProjectLookupService(self.user).list_projects()
        self.assertEqual([option.id for option in options], [str(projects[0].pk)])
