"""Give existing rows their own codes: a column default is shared by all of them."""
from django.db import migrations

from ops.models import new_code, new_token


def fill(apps, schema_editor):
    Batch = apps.get_model("ops", "Batch")
    for batch in Batch.objects.all():
        batch.rep_token = new_token()
        batch.save(update_fields=["rep_token"])
    ClassSession = apps.get_model("ops", "ClassSession")
    rows = list(ClassSession.objects.all())
    for row in rows:
        row.start_code, row.end_code = new_code(), new_code()
    ClassSession.objects.bulk_update(rows, ["start_code", "end_code"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [("ops", "0002_class_discipline")]
    operations = [migrations.RunPython(fill, migrations.RunPython.noop)]
