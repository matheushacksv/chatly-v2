import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('chats', '0028_contact_crm_noted_at'),
        ('crm', '0007_delay_seconds'),
    ]

    operations = [
        migrations.CreateModel(
            name='PipedriveEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('level', models.CharField(choices=[('error', 'Erro'), ('skipped', 'Ignorado')], default='error', max_length=10)),
                ('step', models.CharField(max_length=40)),
                ('message', models.TextField()),
                ('deal_id', models.IntegerField(blank=True, null=True)),
                ('reprocessed_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('contact', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='chats.contact')),
                ('pipedrive_account', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='events', to='crm.pipedriveaccount')),
            ],
            options={'ordering': ['-created_at', '-pk']},
        ),
    ]
