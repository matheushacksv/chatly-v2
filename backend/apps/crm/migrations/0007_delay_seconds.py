from django.db import migrations
from django.db.models import F


def to_seconds(apps, schema_editor):
    apps.get_model('crm', 'PipedriveAccount').objects.update(auto_delay_seconds=F('auto_delay_seconds') * 60)


def to_minutes(apps, schema_editor):
    apps.get_model('crm', 'PipedriveAccount').objects.update(auto_delay_seconds=F('auto_delay_seconds') / 60)


class Migration(migrations.Migration):
    dependencies = [('crm', '0006_followup_sequence')]

    operations = [
        migrations.RenameField(model_name='pipedriveaccount', old_name='auto_delay_minutes', new_name='auto_delay_seconds'),
        migrations.RunPython(to_seconds, to_minutes),
    ]
