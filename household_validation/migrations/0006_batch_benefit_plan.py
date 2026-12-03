from django.db import migrations, models
import django.db.models.deletion


def backfill_benefit_plan(apps, schema_editor):
    BenefitPlan = apps.get_model("social_protection", "BenefitPlan")
    Batch = apps.get_model("household_validation", "HouseholdValidationBatch")
    HistoricalBatch = apps.get_model(
        "household_validation", "HistoricalHouseholdValidationBatch"
    )

    database = schema_editor.connection.alias
    ownership = {}
    ambiguous = set()
    plans = BenefitPlan.objects.using(database).values_list("pk", "code", "is_deleted")
    for plan_id, code, deleted in plans.iterator():
        key = (code or "").strip().casefold()
        if not key:
            continue
        if deleted:
            # A retired plan may have owned batches before the code was reused.
            ambiguous.add(key)
            continue
        if key in ownership:
            ambiguous.add(key)
        else:
            ownership[key] = plan_id
    for key in ambiguous:
        ownership.pop(key, None)

    for model in (Batch, HistoricalBatch):
        batches = model.objects.using(database).filter(
            benefit_plan_id__isnull=True, generated_at__isnull=False,
        )
        for row in batches.only("pk", "json_ext").iterator(chunk_size=1000):
            metadata = row.json_ext if isinstance(row.json_ext, dict) else {}
            code = metadata.get("benefit_plan_code")
            key = code.strip().casefold() if isinstance(code, str) else ""
            plan_id = ownership.get(key)
            if plan_id:
                batches.filter(pk=row.pk).update(benefit_plan_id=plan_id)


class Migration(migrations.Migration):
    dependencies = [
        ("household_validation", "0005_add_rejected_batch_row_status"),
        ("social_protection", "0029_userbenefitplanaccess"),
    ]

    operations = [
        migrations.AddField(
            model_name="householdvalidationbatch",
            name="benefit_plan",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="household_validation_batches",
                to="social_protection.benefitplan",
            ),
        ),
        migrations.AddField(
            model_name="historicalhouseholdvalidationbatch",
            name="benefit_plan",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="social_protection.benefitplan",
            ),
        ),
        migrations.RunPython(backfill_benefit_plan, migrations.RunPython.noop),
    ]
