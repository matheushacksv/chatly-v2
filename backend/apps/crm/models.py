import secrets

from django.contrib.postgres.fields import ArrayField
from django.db import models

from core.fields import EncryptedTextField


def new_webhook_token() -> str:
    return secrets.token_urlsafe(32)


class PipedriveAccount(models.Model):
    company = models.OneToOneField('companies.Company', on_delete=models.CASCADE, related_name='pipedrive_account')
    api_key = EncryptedTextField()
    default_pipeline_id = models.IntegerField(null=True, blank=True)
    default_stage_id = models.IntegerField(null=True, blank=True)
    webhook_token = models.CharField(max_length=64, db_index=True, default=new_webhook_token)
    webhook_ids = models.JSONField(default=list)
    lead_account = models.ForeignKey('chats.WhatsAppAccount', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    # negócio que entra numa dessas etapas recebe o template de abertura e a IA cuida das respostas
    auto_stage_ids = ArrayField(models.IntegerField(), default=list, blank=True)
    auto_template = models.JSONField(default=dict, blank=True)  # {template_name, language, body_params, header_media_id}
    auto_only_in_hours = models.BooleanField(default=True)
    # negócio com uma dessas origens (campo origin do Pipedrive) ou etiquetas fica de fora da abertura e dos follow-ups
    auto_skip_origins = ArrayField(models.CharField(max_length=40), default=list, blank=True)
    auto_skip_label_ids = ArrayField(models.IntegerField(), default=list, blank=True)  # fora do horário da IA o negócio fica de fora (não espera)
    # template por valor de campo do contato, primeira regra que casa; nenhuma casou: auto_template
    auto_rules = models.JSONField(default=list, blank=True)  # [{field, values: [...], template: {...}}]
    # campo personalizado do Pipedrive (negócio ou pessoa) copiado pro campo do contato a cada evento de negócio
    field_map = models.JSONField(default=list, blank=True)  # [{source: deal|person, key, name, options: {id: label}, contact_field}]
    auto_delay_seconds = models.PositiveIntegerField(default=0)  # espera antes da abertura; 0 = na hora
    # sequência pra quem não respondeu a abertura: cada um sai after_hours depois da mensagem anterior
    auto_followups = models.JSONField(default=list, blank=True)  # [{template_name, language, body_params, header_media_id, after_hours}]
    created_at = models.DateTimeField(auto_now_add=True)


class DealOpening(models.Model):
    """Negócio que já recebeu o template de abertura: um envio por negócio, mesmo mudando de etapa."""

    pipedrive_account = models.ForeignKey(PipedriveAccount, on_delete=models.CASCADE, related_name='openings')
    deal_id = models.IntegerField()
    contact = models.ForeignKey('chats.Contact', on_delete=models.CASCADE, related_name='+')
    send_at = models.DateTimeField(null=True, blank=True)  # abertura esperando o atraso; null = enviada ou descartada
    sent_at = models.DateTimeField(null=True, blank=True)
    followup_at = models.DateTimeField(null=True, blank=True)  # follow-up pendente, se o lead não responder até lá
    followups_sent = models.PositiveSmallIntegerField(default=0)  # quantos da sequência já saíram
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['pipedrive_account', 'deal_id'], name='unique_opening_per_deal')]


class PipedriveEvent(models.Model):
    """Auditoria da integração: o que falhou ou ficou de fora, e por quê (erro HTTP, campo faltando, fora do horário)."""

    ERROR, SKIPPED = 'error', 'skipped'

    pipedrive_account = models.ForeignKey(PipedriveAccount, on_delete=models.CASCADE, related_name='events')
    level = models.CharField(max_length=10, choices=[(ERROR, 'Erro'), (SKIPPED, 'Ignorado')], default=ERROR)
    step = models.CharField(max_length=40)  # Negócio recebido, Campos, Abertura, Follow-up 2, Nota da IA
    message = models.TextField()
    deal_id = models.IntegerField(null=True, blank=True)
    contact = models.ForeignKey('chats.Contact', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    reprocessed_at = models.DateTimeField(null=True, blank=True)  # alguém mandou rodar de novo
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-pk']
