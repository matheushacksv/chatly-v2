from django.db import migrations, models


def to_list(apps, schema_editor):
    PipedriveAccount = apps.get_model('crm', 'PipedriveAccount')
    for pd in PipedriveAccount.objects.exclude(auto_followup={}):
        if pd.auto_followup.get('template_name'):
            pd.auto_followups = [pd.auto_followup]
            pd.save(update_fields=['auto_followups'])


def to_dict(apps, schema_editor):
    PipedriveAccount = apps.get_model('crm', 'PipedriveAccount')
    for pd in PipedriveAccount.objects.exclude(auto_followups=[]):
        pd.auto_followup = pd.auto_followups[0]
        pd.save(update_fields=['auto_followup'])


class Migration(migrations.Migration):
    dependencies = [('crm', '0005_pipedrive_delay_followup')]

    operations = [
        migrations.AddField(
            model_name='pipedriveaccount', name='auto_followups', field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='dealopening', name='followups_sent', field=models.PositiveSmallIntegerField(default=0),
        ),
        # o follow-up único vira o primeiro da sequência; aberturas esperando por ele seguem com followups_sent=0
        migrations.RunPython(to_list, to_dict),
        migrations.RemoveField(model_name='pipedriveaccount', name='auto_followup'),
    ]
