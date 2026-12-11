"""Database regressions for mirrored household Primary Worker assignments."""
from dataclasses import replace
from datetime import date, datetime
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import TestCase

from core.models import User
from individual.models import Group, GroupIndividual, Individual
from individual.services import IndividualService

from household_validation.identity import get_household_form_number
from household_validation.models import HouseholdValidationBatch
from household_validation.selection import is_truthy
from household_validation.services import HouseholdValidationUploadService
from household_validation.upload import UploadedValidationRow


class PrimaryWorkerPersistenceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = User.objects.create(username="primary-worker-persistence")
        cls.group = Group(code="UAT055-HOUSEHOLD")
        cls.group.save(user=cls.actor)
        cls.people = []
        cls.members = []
        for index in range(3):
            person = Individual(
                first_name=f"Synthetic{index}", last_name="Worker", dob=date(1990, 1, 1),
                json_ext={"preserve_individual": index, "national_id": f"SYNTHETIC-{index}"},
            )
            person.save(user=cls.actor)
            member = GroupIndividual(
                group=cls.group, individual=person,
                role="HEAD" if index == 0 else "SON",
                recipient_type="PRIMARY" if index == 0 else None,
                json_ext={"preserve_membership": index, "primary_worker": index == 0},
            )
            member.save(user=cls.actor)
            cls.people.append(person)
            cls.members.append(member)

    def setUp(self):
        self.actor.has_perms = lambda perms: True
        self.service = HouseholdValidationUploadService(self.actor)

    def row(self, index, worker):
        return UploadedValidationRow(
            row_number=index + 2,
            values={
                "group_uuid": str(self.group.pk), "member_uuid": str(self.people[index].pk),
                "form_number": get_household_form_number(self.group, self.people[index]),
                "row_type": "MAIN",
                "relationship": self.members[index].role,
            },
            primary_worker=worker, verified=None, validation_date=None,
            project_name=None, project_id=None, notes=None,
        )

    def assert_assignment(self, expected):
        for index, value in enumerate(expected):
            self.members[index].refresh_from_db()
            self.people[index].refresh_from_db()
            self.assertIs(is_truthy(self.members[index].json_ext.get("primary_worker")), value)
            self.assertIs(is_truthy(self.people[index].json_ext.get("primary_worker")), value)
            self.assertEqual(self.members[index].json_ext["preserve_membership"], index)
            self.assertEqual(self.people[index].json_ext["preserve_individual"], index)

    def test_transfer_clears_both_old_flags_and_preserves_membership_roles(self):
        self.assertTrue(self.service._replace_primary_worker([self.row(1, True)]))
        self.assert_assignment([False, True, False])
        self.assertEqual(self.members[0].role, "HEAD")
        self.assertEqual(self.members[0].recipient_type, "PRIMARY")
        # The membership flag remains available to existing enrolment/KYC readers.
        self.assertEqual(list(GroupIndividual.objects.filter(
            group=self.group, json_ext__primary_worker=True,
        ).values_list("individual_id", flat=True)), [self.people[1].pk])

    def test_existing_assignment_repairs_missing_or_stale_individual_flags(self):
        Individual.objects.filter(pk=self.people[1].pk).update(json_ext={
            **self.people[1].json_ext, "primary_worker": True,
        })
        self.assertTrue(self.service._replace_primary_worker([self.row(0, True)]))
        self.assert_assignment([True, False, False])

    def test_identical_reupload_does_not_repeat_worker_writes(self):
        self.service._replace_primary_worker([self.row(1, True)])
        with patch.object(self.service, "_apply_primary_worker") as write:
            self.assertFalse(self.service._replace_primary_worker([self.row(1, True)]))
        write.assert_not_called()

    def test_followup_id_and_detail_updates_keep_mirror_after_prefetch(self):
        self.service._group(self.group.pk)  # The upload preflight warms this cache.
        self.service._replace_primary_worker([self.row(1, True)])
        row = replace(self.row(1, True), verified=True, participant_status="VERIFIED",
                      household_status="VERIFIED", business_updates={"savings_experience": "Yes"})
        row.values["national_id"] = "SYNTHETIC-CORRECTED"
        batch = HouseholdValidationBatch()
        batch.save(user=self.actor)
        errors, updated = self.service._apply_row(
            row, batch, date.today(), datetime.now(), allow_participant_update=True,
        )
        self.assertEqual(errors, [])
        self.assertTrue(updated)
        self.assert_assignment([False, True, False])
        self.assertEqual(self.people[1].json_ext["national_id"], "SYNTHETIC-CORRECTED")
        self.assertEqual(self.people[1].json_ext["savings_experience"], "Yes")

    def test_explicit_no_clears_both_flags_without_a_replacement(self):
        row = replace(self.row(0, False), verified=False, participant_status="VERIFIED",
                      household_status="NOT_VERIFIED")
        batch = HouseholdValidationBatch()
        batch.save(user=self.actor)
        errors, updated = self.service._apply_row(
            row, batch, date.today(), datetime.now(), allow_participant_update=True,
        )
        self.assertEqual(errors, [])
        self.assertFalse(updated)  # National ID update count is unchanged.
        self.members[0].refresh_from_db()
        self.people[0].refresh_from_db()
        self.assertIs(self.members[0].json_ext["primary_worker"], False)
        self.assertIs(self.people[0].json_ext["primary_worker"], False)

    def test_no_on_unassigned_member_does_not_write_flags_or_history(self):
        batch = HouseholdValidationBatch()
        batch.save(user=self.actor)
        for membership_flag, individual_flag in (
            ({}, {}),
            ({"primary_worker": False}, {}),
            ({}, {"primary_worker": False}),
            ({"primary_worker": None}, {"primary_worker": None}),
            ({"primary_worker": "NO"}, {"primary_worker": 0}),
        ):
            with self.subTest(membership=membership_flag, individual=individual_flag):
                GroupIndividual.objects.filter(pk=self.members[1].pk).update(json_ext=membership_flag)
                Individual.objects.filter(pk=self.people[1].pk).update(json_ext=individual_flag)
                self.members[1].refresh_from_db()
                self.people[1].refresh_from_db()
                self.service._group_cache.clear()
                membership_history = self.members[1].history.count()
                individual_history = self.people[1].history.count()
                with patch.object(self.service, "_apply_primary_worker") as write:
                    errors, updated = self.service._apply_row(
                        self.row(1, False), batch, date.today(), datetime.now(), allow_participant_update=True,
                    )
                self.assertEqual(errors, [])
                self.assertFalse(updated)
                write.assert_not_called()
                self.members[1].refresh_from_db()
                self.people[1].refresh_from_db()
                self.assertEqual(self.members[1].json_ext, membership_flag)
                self.assertEqual(self.people[1].json_ext, individual_flag)
                self.assertEqual(self.members[1].history.count(), membership_history)
                self.assertEqual(self.people[1].history.count(), individual_history)
                self.assertEqual(batch.rows.order_by("date_created").last().status, "SKIPPED")

    def test_no_clears_truthy_flag_in_either_record(self):
        batch = HouseholdValidationBatch()
        batch.save(user=self.actor)
        for membership_flag, individual_flag in (
            ({}, {"primary_worker": "YES"}),
            ({"primary_worker": 1}, {}),
        ):
            with self.subTest(membership=membership_flag, individual=individual_flag):
                GroupIndividual.objects.filter(pk=self.members[1].pk).update(json_ext=membership_flag)
                Individual.objects.filter(pk=self.people[1].pk).update(json_ext=individual_flag)
                self.service._group_cache.clear()
                errors, _ = self.service._apply_row(
                    self.row(1, False), batch, date.today(), datetime.now(), allow_participant_update=True,
                )
                self.assertEqual(errors, [])
                self.members[1].refresh_from_db()
                self.people[1].refresh_from_db()
                self.assertIs(self.members[1].json_ext["primary_worker"], False)
                self.assertIs(self.people[1].json_ext["primary_worker"], False)

    def test_blank_answer_preserves_existing_worker_and_mirror(self):
        self.service._replace_primary_worker([self.row(0, True)])
        batch = HouseholdValidationBatch()
        batch.save(user=self.actor)
        errors, _ = self.service._apply_row(
            self.row(0, None), batch, date.today(), datetime.now(), allow_participant_update=True,
        )
        self.assertEqual(errors, [])
        self.assert_assignment([True, False, False])

    def test_failed_individual_save_rolls_back_membership_save(self):
        before_membership = dict(self.members[1].json_ext)
        before_individual = dict(self.people[1].json_ext)
        with patch("household_validation.services.IndividualService.update", return_value={
            "success": False, "detail": "Synthetic individual save failure",
        }), self.assertRaisesMessage(ValidationError, "Synthetic individual save failure"):
            self.service._apply_primary_worker(self.members[1], True)
        self.members[1].refresh_from_db()
        self.people[1].refresh_from_db()
        self.assertEqual(self.members[1].json_ext, before_membership)
        self.assertEqual(self.people[1].json_ext, before_individual)

    def test_failed_membership_save_does_not_write_individual(self):
        with patch("household_validation.services.GroupIndividualService.update", return_value={
            "success": False, "detail": "Synthetic membership save failure",
        }), patch("household_validation.services.IndividualService.update") as write, \
                self.assertRaisesMessage(ValidationError, "Synthetic membership save failure"):
            self.service._apply_primary_worker(self.members[1], True)
        write.assert_not_called()

    def test_failed_transfer_rolls_back_clearing_the_previous_worker(self):
        original = IndividualService(self.actor).update

        def update(payload):
            if payload["id"] == self.people[1].pk:
                return {"success": False, "detail": "Synthetic transfer failure"}
            return original(payload)

        with patch("household_validation.services.IndividualService.update", side_effect=update), \
                self.assertRaisesMessage(ValidationError, "Synthetic transfer failure"):
            with transaction.atomic():
                self.service._replace_primary_worker([self.row(1, True)])
        for index, member in enumerate(self.members):
            member.refresh_from_db()
            self.people[index].refresh_from_db()
            self.assertIs(member.json_ext["primary_worker"], index == 0)
            self.assertNotIn("primary_worker", self.people[index].json_ext)
