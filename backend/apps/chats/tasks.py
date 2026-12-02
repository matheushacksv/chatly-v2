import time

import httpx
from celery import shared_task
from django.db.models import F
from django.utils import timezone

from apps import ai
from apps.agents import services as agents_services
from apps.chats import ai_tools, events, services, whatsapp
from apps.chats.models import AIRun, Campaign, Contact, ContactField, FollowUp, Message
from apps.companies import plans
from apps.crm import tasks as crm_tasks
from core.exceptions import ValidationError


@shared_task(bind=True, max_retries=3)
def process_incoming_message(
    self, message_id: int, deferred: bool = False, pending: list[str] | None = None, handed_off: bool = False, run_id: int | None = None
):
    message = Message.objects.select_related('contact__account__agent__credential', 'contact__account__company').filter(pk=message_id).first()
    if message is None:
        return
    contact = message.contact
    account = contact.account
    ai.trace_contact(contact)
    if pending:
        # retry de envio parcial: termina a resposta que já começou a sair, sem gerar outra
        _send_parts(self, message_id, contact, pending, deferred, handed_off, run_id)
        update_contact_memory.delay(contact.pk)
        return
    steps: list[dict] = []  # o que entrou no contexto da IA, pro dono ver na conversa
    run = None
    try:
        if message.message_type == 'audio' and not message.content:
            audio_bytes, audio_mime = whatsapp.download_media(account, message.media_id)
            message.content = ai.transcribe_audio(audio_bytes, audio_mime)
            message.save(update_fields=['content'])
            steps.append({'type': 'audio', 'text': message.content})

        from apps.automations import services as flow_services

        # adiada pelo horário da IA: o fluxo já viu essa mensagem
        if not deferred and flow_services.dispatch_incoming(message):
            return _skip(message, steps, 'Um fluxo de automação assumiu a conversa')

        if not plans.is_active(account.company):
            return _skip(message, steps, 'Plano da empresa vencido')  # a mensagem fica gravada, mas a IA não responde
        if not account.ai_enabled:
            # só a equipe responde, sem resposta atrasada quando religar
            return _skip(message, steps, 'IA desligada neste número de WhatsApp')
        if contact.ai_paused and contact.ai_resume_at and contact.ai_resume_at <= timezone.now():
            services.resume_ai(contact)
        if contact.ai_paused:
            return _skip(message, steps, 'IA pausada nesta conversa (atendimento humano)')
        if Message.objects.filter(contact=contact, direction='in', pk__gt=message.pk).exists():
            return  # o cliente mandou outra em seguida: a resposta sai pela última, sem registro aqui
        if services.not_worth_ai(message):
            return _skip(message, steps, 'Mensagem sem nada para responder (só pontuação ou repetida)')
        if services.ai_rate_exceeded(contact):
            ai_tools.hand_over_rate_limit(contact)
            return _skip(message, steps, f'Mais de {services.AI_MAX_MESSAGES_PER_HOUR} respostas da IA na última hora: transferido')
        # task entregue de novo depois de responder (o retry de envio parcial vem com `pending`)
        if self.request.retries and Message.objects.filter(contact=contact, direction='out', from_human=False, pk__gt=message.pk).exists():
            return
        # esperou o horário da IA e alguém já respondeu nesse meio-tempo
        if deferred and Message.objects.filter(contact=contact, direction='out', pk__gt=message.pk).exists():
            return _skip(message, steps, 'A equipe respondeu antes de a IA voltar')
        # agendada antes de o contato virar lead de campanha: também não sai
        if deferred and contact.ai_no_catchup:
            return _skip(message, steps, 'Lead de campanha: sem resposta atrasada da IA')
        opens_at = agents_services.next_ai_opening(account.agent, timezone.now())
        if opens_at and contact.ai_no_catchup:
            # fica pra equipe, sem resposta atrasada
            return _skip(message, steps, 'Fora do horário da IA, e lead de campanha não recebe resposta atrasada')
        if opens_at:
            process_incoming_message.apply_async(args=(message.pk,), kwargs={'deferred': True}, eta=opens_at)
            return _skip(message, steps, f'Fora do horário da IA: resposta agendada para {timezone.localtime(opens_at):%d/%m %H:%M}')
        history = services.build_history(contact, exclude_pk=message.pk)
        image, mime_type = None, ''
        if message.message_type in ('image', 'sticker'):
            image, mime_type = whatsapp.download_media(account, message.media_id)
            steps.append({'type': 'image', 'kind': message.message_type})

        memory = _memory_with_fields(contact)
        if memory:
            steps.append({'type': 'memory', 'text': memory})
        run = _record_run(message, steps, AIRun.Status.RUNNING)
        tools, tool_state = ai_tools.build_tools(contact, run=run)
        trace: dict = {}
        context = {'memory': memory, 'tools': tools, 'variables': _prompt_variables(contact), 'trace': trace}
        try:
            reply = ai.generate_reply(account.agent, history, message.content, image=image, mime_type=mime_type, **context)
        except Exception:
            if message.message_type != 'sticker':
                raise
            # figurinha animada pode ser recusada pelo modelo: responde só ao "[figurinha]"
            reply = ai.generate_reply(account.agent, history, message.content, **context)
        parts = [p.strip() for p in (reply.split('\n\n') if account.agent.split_messages else [reply]) if p.strip()]
        if 'knowledge' in trace:
            steps.append({'type': 'knowledge', **trace.pop('knowledge')})
        _update_run(run, status=AIRun.Status.REPLIED, steps=steps, replies=len(parts), **trace)
    except Exception as exc:
        if run is not None:
            last = self.request.retries >= self.max_retries
            _update_run(run, status=AIRun.Status.FAILED, reason=f'{exc}{"" if last else " (nova tentativa)"}'[:255])
        raise self.retry(exc=exc, countdown=2**self.request.retries)
    _send_parts(self, message_id, contact, parts, deferred, tool_state['handed_off'], run.pk)
    update_contact_memory.delay(contact.pk)


def _record_run(message: Message, steps: list[dict], status: str, reason: str = '') -> AIRun:
    run = AIRun.objects.create(contact=message.contact, message=message, status=status, reason=reason, steps=steps)
    events.publish(message.contact.account.company_id, {'type': 'ai_run', 'contact_id': message.contact_id})
    return run


def _update_run(run: AIRun, **fields) -> None:
    for name, value in fields.items():
        setattr(run, name, value)
    run.save(update_fields=list(fields))
    events.publish(run.contact.account.company_id, {'type': 'ai_run', 'contact_id': run.contact_id})


def _skip(message: Message, steps: list[dict], reason: str) -> None:
    """A IA não respondeu: o dono vê o motivo na conversa."""
    _record_run(message, steps, AIRun.Status.SKIPPED, reason)


def _send_parts(task, message_id: int, contact: Contact, parts: list[str], deferred: bool, handed_off: bool, run_id: int | None) -> None:
    for i, part in enumerate(parts):
        if i:
            time.sleep(min(1 + len(part) / 25, 5))
        # atendente (ou handoff de fluxo) pode ter pausado durante a geração; a pausa da própria
        # ferramenta de transferência não conta, a despedida dela precisa sair
        contact.refresh_from_db(fields=['ai_paused'])
        if contact.ai_paused and not handed_off:
            return
        try:
            wamid = whatsapp.send_text(contact.account, contact.wa_id, part)
        except Exception as exc:
            # o retry leva só o que falta: o que já saiu não repete e o resto não se perde
            pending = {'deferred': deferred, 'pending': parts[i:], 'handed_off': handed_off, 'run_id': run_id}
            raise task.retry(exc=exc, countdown=2**task.request.retries, args=(message_id,), kwargs=pending)
        services.record_outgoing_message(contact, wamid, part, ai_run_id=run_id)
    # a IA respondeu: o lead de campanha volta ao normal
    Contact.objects.filter(pk=contact.pk, ai_no_catchup=True).update(ai_no_catchup=False)
    if contact.account.agent.ai_schedule:
        # IA com horário = atende fora do expediente: conversa parada vira nota no Pipedrive
        crm_tasks.note_ai_conversation.apply_async((contact.pk,), countdown=services.CONVERSATION_IDLE.seconds)


@shared_task(bind=True, max_retries=3)
def update_contact_memory(self, contact_id: int):
    contact = Contact.objects.select_related('account__agent__credential').filter(pk=contact_id).first()
    if contact is None:
        return
    ai.trace_contact(contact)
    try:
        history = services.build_history(contact)
        contact.memory = ai.update_memory(contact.account.agent, contact.memory, history)
    except Exception as exc:
        raise self.retry(exc=exc, countdown=2**self.request.retries)
    contact.save(update_fields=['memory'])


def _prompt_variables(contact: Contact) -> dict[str, str]:
    """Variáveis do prompt do agente: todo campo cadastrado entra (vazio = "não informado"), mais nome e telefone."""
    keys = ContactField.objects.filter(company_id=contact.account.company_id).values_list('key', flat=True)
    return {key: '' for key in keys} | services.contact_variables(contact)


def _memory_with_fields(contact: Contact) -> str:
    """Memória da IA + campos personalizados preenchidos, pra IA saber o que já está cadastrado."""
    labels = dict(ContactField.objects.filter(company_id=contact.account.company_id).values_list('key', 'label'))
    data = '\n'.join(f'{labels[k]}: {v}' for k, v in contact.custom_fields.items() if k in labels)
    return '\n\n'.join(filter(None, [contact.memory, data and f'Dados cadastrados:\n{data}']))


@shared_task
def run_campaign(campaign_id: int, contact_ids: list[int]):
    campaign = Campaign.objects.select_related('account__company').filter(pk=campaign_id).first()
    if campaign is None:
        return
    if not plans.allows(campaign.account.company, 'campaigns'):  # agendada antes de o plano vencer
        Campaign.objects.filter(pk=campaign_id).update(status='failed')
        return
    try:
        body, _ = services.get_template_send_info(campaign.account, campaign.template_name, campaign.template_language)
    except (ValidationError, httpx.HTTPStatusError):
        Campaign.objects.filter(pk=campaign_id).update(status='failed')
        return
    for contact in Contact.objects.filter(pk__in=contact_ids):
        try:
            params = services.resolve_params(campaign.body_params, contact)
            wamid = whatsapp.send_template(
                campaign.account,
                contact.wa_id,
                campaign.template_name,
                campaign.template_language,
                params,
                campaign.header_media_id,
                campaign.header_media_type,
            )
        except (httpx.HTTPStatusError, ValidationError):  # ValidationError: contato sem valor num campo usado
            Campaign.objects.filter(pk=campaign_id).update(failed=F('failed') + 1)
            continue
        services.record_outgoing_message(
            contact, wamid, services.render_template(body, campaign.body_params, contact), from_human=True, campaign=campaign
        )
        Contact.objects.filter(pk=contact.pk).update(ai_no_catchup=True)
        Campaign.objects.filter(pk=campaign_id).update(sent=F('sent') + 1)
        time.sleep(0.1)
    Campaign.objects.filter(pk=campaign_id).update(status='done')


@shared_task
def dispatch_scheduled_campaigns():
    """Beat, a cada minuto: dispara as campanhas agendadas que venceram. O update condicional garante um disparo só."""
    due = Campaign.objects.filter(status=Campaign.Status.SCHEDULED, scheduled_at__lte=timezone.now())
    for campaign in due:
        if Campaign.objects.filter(pk=campaign.pk, status=Campaign.Status.SCHEDULED).update(status=Campaign.Status.SENDING):
            run_campaign.delay(campaign.pk, campaign.recipient_ids)


@shared_task
def dispatch_followups():
    """Beat, a cada minuto: envia as retomadas agendadas pela IA. Atendente no controle (IA pausada) cancela."""
    due = FollowUp.objects.filter(status=FollowUp.Status.PENDING, send_at__lte=timezone.now()).select_related('contact__account__company')
    for followup in due:
        # update condicional: dois beats (ou um retry) não mandam a mesma retomada duas vezes
        if not FollowUp.objects.filter(pk=followup.pk, status=FollowUp.Status.PENDING).update(status=FollowUp.Status.SENT):
            continue
        contact = followup.contact
        if not plans.is_active(contact.account.company):
            FollowUp.objects.filter(pk=followup.pk).update(status=FollowUp.Status.CANCELED, error='plano expirado')
            continue
        if contact.ai_paused:
            FollowUp.objects.filter(pk=followup.pk).update(status=FollowUp.Status.CANCELED, error='atendente assumiu a conversa')
            continue
        if not contact.account.ai_enabled:
            FollowUp.objects.filter(pk=followup.pk).update(status=FollowUp.Status.CANCELED, error='IA desligada no número')
            continue
        try:
            wamid = whatsapp.send_text(contact.account, contact.wa_id, followup.text)
        except httpx.HTTPError as exc:
            detail = whatsapp.graph_error_message(exc.response) if isinstance(exc, httpx.HTTPStatusError) else str(exc)
            FollowUp.objects.filter(pk=followup.pk).update(status=FollowUp.Status.FAILED, error=detail[:255])
            continue
        services.record_outgoing_message(contact, wamid, followup.text)
