import html
import logging
from datetime import timedelta
import re

import httpx
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps import ai
from apps.chats import events
from apps.chats.models import Contact, Message, WhatsAppAccount
from apps.agents.services import next_ai_opening
from apps.chats.services import (
    CONVERSATION_IDLE, resume_ai,
    _field_keys, _merge_import_fields, find_contact, get_template_send_info, normalize_number, send_template_message,
)
from apps.companies import plans
from apps.crm import pipedrive
from apps.crm.models import DealOpening, PipedriveAccount, PipedriveEvent
from core.exceptions import DomainError, NotFound, PipedriveError, ValidationError

logger = logging.getLogger(__name__)


def _webhook_url(account: PipedriveAccount) -> str:
    return f'{settings.FRONTEND_URL}/api/companies/pipedrive/webhook/{account.webhook_token}'


def _register_webhooks(account: PipedriveAccount) -> list[int]:
    url = _webhook_url(account)
    ids: list[int] = []
    for action in ('create', 'change'):
        try:
            ids.append(pipedrive.register_webhook(account.api_key, url, action, 'deal'))
        except PipedriveError:
            pass
    return ids


def _delete_webhooks(company) -> None:
    account = PipedriveAccount.objects.filter(company=company).first()
    if not account:
        return
    for webhook_id in account.webhook_ids:
        try:
            pipedrive.delete_webhook(account.api_key, webhook_id)
        except (PipedriveError, NotFound):
            pass


def _first_phone(person: dict) -> str:
    phones = person.get('phones') or []
    if not phones:
        return ''
    primary = next((p for p in phones if p.get('primary')), phones[0])
    return primary.get('value') or ''


AUDIT_KEEP = timedelta(days=30)


def audit(pd: PipedriveAccount, step: str, message: str, *, deal_id=None, contact=None, level=PipedriveEvent.ERROR) -> None:
    """Registra na auditoria da integração o que falhou ou ficou de fora; o log do servidor ninguém vê."""
    logger.warning('pipedrive %s (negócio %s): %s', step, deal_id, message)
    PipedriveEvent.objects.create(pipedrive_account=pd, step=step, message=message[:2000], deal_id=deal_id, contact=contact, level=level)


def list_events(company) -> list[PipedriveEvent]:
    pd = get_pipedrive_account(company)
    return list(pd.events.select_related('contact')[:200])


def reprocess_event(company, event_id: int, phone: str = '', fields: dict | None = None) -> str:
    """Roda de novo o passo que falhou, com o negócio como está agora no Pipedrive. Devolve o resultado em texto."""
    pd = get_pipedrive_account(company)
    event = pd.events.filter(pk=event_id).first()
    if event is None:
        raise NotFound('evento não encontrado')
    started = timezone.now()
    if fields and event.contact_id:
        _merge_import_fields(event.contact, fields, _field_keys(company))
    if event.step == 'Nota da IA' and event.contact_id:
        from apps.crm import tasks  # tasks importa services

        tasks.note_ai_conversation.delay(event.contact_id)
        result = 'nota da IA na fila'
    elif event.step.startswith('Follow-up') and event.deal_id:
        # follow-up que falhou ficou sem data: volta pra agora e o dispatch decide (respondeu, fechou, horário)
        if not DealOpening.objects.filter(pipedrive_account=pd, deal_id=event.deal_id).update(followup_at=started):
            raise ValidationError('esse negócio não tem mais abertura registrada')
        dispatch_deal_openings()
        result = 'follow-up processado'
    elif event.deal_id:
        deal = pipedrive.get_deal(pd.api_key, event.deal_id)
        ingest_deal_event(pd, 'create', deal, None, fix={'phone': phone, 'fields': fields or {}})
        opening = DealOpening.objects.filter(pipedrive_account=pd, deal_id=event.deal_id).first()
        if opening and opening.sent_at and opening.sent_at >= started:
            result = 'abertura enviada'
        elif opening and opening.sent_at:
            result = 'a abertura desse negócio já tinha saído antes'
        elif opening and opening.send_at:
            result = 'abertura agendada'
        else:
            result = 'processado, sem abertura (fora das etapas, sem template ou já aberto antes)'
    else:
        raise ValidationError('esse evento não dá para reprocessar')
    event.reprocessed_at = started
    event.save(update_fields=['reprocessed_at'])
    if pd.events.filter(created_at__gte=started).exists():
        return 'falhou de novo, veja o motivo no topo da lista'
    return result


def ingest_deal_event(
    pd: PipedriveAccount, action: str, data: dict, previous: dict | None, change_source: str = '',
    fix: dict | None = None,
) -> Contact | None:
    """fix: reprocessamento pela auditoria, com correção opcional (phone no lugar do da pessoa, fields por cima
    dos do Pipedrive). Reprocessar não dispara os fluxos de automação de novo."""
    deal_id = data.get('id')
    if pd.lead_account is None:
        audit(pd, 'Negócio recebido', 'nenhum número configurado para receber leads do Pipedrive', deal_id=deal_id, level=PipedriveEvent.SKIPPED)
        return None

    person_id = data.get('person_id')
    if not person_id:
        person_id = pipedrive.get_deal(pd.api_key, data['id']).get('person_id')
    if not person_id:
        audit(pd, 'Negócio recebido', 'negócio sem pessoa vinculada no Pipedrive', deal_id=deal_id, level=PipedriveEvent.SKIPPED)
        return None

    linked = Contact.objects.filter(account=pd.lead_account, pipedrive_person_id=person_id).first()
    if linked:
        contact = linked
    else:
        person = pipedrive.get_person(pd.api_key, person_id)
        raw_phone = (fix or {}).get('phone') or _first_phone(person)
        try:
            wa_id = normalize_number(raw_phone)
        except ValidationError:
            reason = f'telefone inválido: "{raw_phone}"' if raw_phone else 'pessoa sem telefone no Pipedrive'
            audit(pd, 'Negócio recebido', f'{person.get("name") or "Sem nome"}: {reason}', deal_id=deal_id)
            return None
        contact = find_contact(pd.lead_account, wa_id)
        if contact:
            link_person(contact, person_id)
        else:
            try:
                with transaction.atomic():
                    contact = Contact.objects.create(account=pd.lead_account, wa_id=wa_id, name=person.get('name') or '', pipedrive_person_id=person_id)
            except IntegrityError:
                # Pipedrive manda criação e alteração do mesmo negócio juntas: o outro webhook criou o contato agora
                contact = Contact.objects.get(account=pd.lead_account, wa_id=wa_id)
                link_person(contact, person_id)
        events.publish(pd.company.pk, {'type': 'contact_synced', 'contact_id': contact.pk})

    if not (change_source == 'api' and pipedrive.is_own_change(data['id'])):
        _sync_fields(pd, contact, data, person_id)
        if fix and fix.get('fields'):
            _merge_import_fields(contact, fix['fields'], _field_keys(pd.company))
        _auto_open(pd, contact, action, data, previous)
        if fix is None:
            from apps.automations import services as flow_services

            flow_services.dispatch_pipedrive_event(contact, action, data, previous)
    return contact


CUSTOM_KEY = re.compile(r'[0-9a-f]{40}')  # campo personalizado do Pipedrive tem chave hash; os nativos, nome


def _field_value(raw, options: dict) -> str:
    """Valor do Pipedrive em texto: opção vira o nome dela, várias opções viram lista, moeda/endereço o `value`."""
    if raw is None:
        return ''
    if isinstance(raw, dict):
        raw = raw.get('value', '')
    if isinstance(raw, list):
        return ', '.join(options.get(str(v), str(v)) for v in raw)
    return options.get(str(raw), str(raw))


def _sync_fields(pd: PipedriveAccount, contact: Contact, deal: dict, person_id: int) -> None:
    """Copia os campos mapeados (negócio e pessoa) pro contato antes da abertura: o template e a IA já usam."""
    if not pd.field_map:
        return
    try:
        custom = {}
        if any(m['source'] == 'deal' for m in pd.field_map):
            source = deal if 'custom_fields' in deal else pipedrive.get_deal(pd.api_key, deal['id'])
            custom['deal'] = source.get('custom_fields') or {}
        if any(m['source'] == 'person' for m in pd.field_map):
            custom['person'] = pipedrive.get_person(pd.api_key, person_id).get('custom_fields') or {}
    except DomainError as e:
        audit(pd, 'Campos', f'campos do Pipedrive não copiados: {e}', deal_id=deal.get('id'), contact=contact)
        return
    values = {m['contact_field']: _field_value(custom[m['source']].get(m['key']), m['options']) for m in pd.field_map}
    _merge_import_fields(contact, values, _field_keys(pd.company))


def list_custom_fields(company) -> list[dict]:
    account = get_pipedrive_account(company)
    return [
        {'source': source, 'key': f['key'], 'name': f.get('name') or f['key'],
         'options': {str(o['id']): o['label'] for o in f.get('options') or []}}
        for source in ('deal', 'person')
        for f in pipedrive.list_fields(account.api_key, source)
        if CUSTOM_KEY.fullmatch(f.get('key') or '')
    ]


def update_field_map(company, items: list[dict]) -> PipedriveAccount:
    account = get_pipedrive_account(company)
    available = {(f['source'], f['key']): f for f in list_custom_fields(company)} if items else {}
    known = _field_keys(company)
    field_map = []
    for item in items:
        field = available.get((item['source'], item['key']))
        if field is None:
            raise ValidationError('campo do Pipedrive não encontrado')
        if item['contact_field'] not in known:
            raise ValidationError('campo do contato não encontrado')
        # ponytail: opções copiadas ao salvar; opção criada depois no Pipedrive chega como id até salvar de novo
        field_map.append({**field, 'contact_field': item['contact_field']})
    account.field_map = field_map
    account.save(update_fields=['field_map'])
    return account


def _pick_template(pd: PipedriveAccount, contact: Contact) -> dict:
    """Primeira regra cujo campo do contato está entre os valores; nenhuma: o template padrão."""
    for rule in pd.auto_rules:
        value = str(contact.custom_fields.get(rule['field'], '')).strip().lower()
        if value and value in {v.strip().lower() for v in rule['values']}:
            return rule['template']
    return pd.auto_template


def _skip_reason(pd: PipedriveAccount, deal: dict) -> str:
    """Por que o negócio não é atendido pelos filtros de origem/etiqueta; vazio = pode atender."""
    if deal.get('origin') in pd.auto_skip_origins:
        return f'origem do negócio excluída ({deal["origin"]})'
    if set(deal.get('label_ids') or []) & set(pd.auto_skip_label_ids):
        return 'etiqueta do negócio excluída'
    return ''


def _auto_open(pd: PipedriveAccount, contact: Contact, action: str, deal: dict, previous: dict | None) -> None:
    """Negócio entrou numa etapa configurada: manda o template de abertura e a IA assume as respostas.
    Mudança feita pelo próprio chatly nem chega aqui: a conversa já existe."""
    template = _pick_template(pd, contact)
    if deal.get('stage_id') not in pd.auto_stage_ids or not template.get('template_name'):
        return
    if deal.get('status', 'open') != 'open':
        return
    if action == 'change' and 'stage_id' not in (previous or {}):
        return  # mudou outra coisa no negócio, não a etapa
    if (pd.auto_skip_origins or pd.auto_skip_label_ids) and 'origin' not in deal:
        deal = {**pipedrive.get_deal(pd.api_key, deal['id']), **deal}  # evento sem origem/etiquetas: busca o negócio
    if reason := _skip_reason(pd, deal):
        audit(pd, 'Abertura', reason, deal_id=deal['id'], contact=contact, level=PipedriveEvent.SKIPPED)
        return
    if pd.auto_only_in_hours and next_ai_opening(pd.lead_account.agent, timezone.now()) is not None:
        # fora do horário da IA: fica de fora, não espera abrir
        audit(pd, 'Abertura', 'fora do horário da IA ("só no horário" ligado)', deal_id=deal['id'], contact=contact, level=PipedriveEvent.SKIPPED)
        return
    delay = pd.auto_delay_seconds
    try:
        with transaction.atomic():
            opening = DealOpening.objects.create(
                pipedrive_account=pd, deal_id=deal['id'], contact=contact,
                send_at=timezone.now() + timedelta(seconds=delay) if delay else None,
            )
    except IntegrityError:
        return
    if not delay:
        _send_opening(pd, opening)
        return
    from apps.crm import tasks  # tasks importa services

    # com atraso quem manda é o dispatch_deal_openings: agendado pro segundo certo, o beat de minuto é a rede
    transaction.on_commit(lambda: tasks.dispatch_deal_openings.apply_async(countdown=delay + 1))


def _send_template(pd: PipedriveAccount, contact: Contact, template: dict, deal_id: int, step: str = 'Abertura') -> bool:
    if not plans.is_active(pd.company):
        # plano vencido: abertura automática e follow-up param
        audit(pd, step, 'plano vencido, envio automático parado', deal_id=deal_id, contact=contact, level=PipedriveEvent.SKIPPED)
        return False
    try:
        send_template_message(
            pd.company, contact.pk, template['template_name'], template.get('language', ''),
            template.get('body_params', []), template.get('header_media_id', ''),
        )
    except (DomainError, httpx.HTTPError) as e:
        audit(pd, step, f'template {template["template_name"]} não enviado: {e}', deal_id=deal_id, contact=contact)
        return False
    return True


def _send_opening(pd: PipedriveAccount, opening: DealOpening) -> None:
    template = _pick_template(pd, opening.contact)  # na hora do envio: os campos podem ter chegado durante a espera
    if not template.get('template_name'):
        return
    if not _send_template(pd, opening.contact, template, opening.deal_id):
        opening.delete()  # sem envio não conta como aberto: a próxima mudança de etapa tenta de novo
        return
    opening.sent_at = timezone.now()
    opening.followup_at = _next_followup_at(pd, 0, opening.sent_at)
    opening.save(update_fields=['sent_at', 'followup_at'])
    if opening.contact.ai_paused:
        # contato antigo, pausado por atendimento anterior: negócio novo é atendimento novo, a IA assume
        resume_ai(opening.contact)


def _next_followup_at(pd: PipedriveAccount, step: int, after):
    """Quando sai o follow-up `step` (0 = primeiro), contando da mensagem anterior; None = acabou a sequência."""
    if step >= len(pd.auto_followups):
        return None
    return after + timedelta(hours=pd.auto_followups[step]['after_hours'])


def _deal_open(pd: PipedriveAccount, deal_id: int, stage_ids: list[int] | None = None) -> bool | None:
    """Negócio ainda aberto, sem origem/etiqueta excluída (e numa das etapas, se pedir)?
    None: Pipedrive fora do ar, tenta no próximo minuto. Etiqueta posta durante a espera também barra."""
    try:
        deal = pipedrive.get_deal(pd.api_key, deal_id)
    except NotFound:
        return False
    except PipedriveError:
        return None
    return deal.get('status') == 'open' and (stage_ids is None or deal.get('stage_id') in stage_ids) and not _skip_reason(pd, deal)


def dispatch_deal_openings() -> None:
    """Beat, a cada minuto: aberturas que esperavam o atraso e follow-ups de quem não respondeu.
    Lead que já conversou, atendente no controle ou negócio fechado/fora da etapa: descarta.
    Fora do horário da IA (com "só no horário"): adia pra quando abrir."""
    now = timezone.now()
    PipedriveEvent.objects.filter(created_at__lt=now - AUDIT_KEEP).delete()
    related = ('pipedrive_account__company', 'pipedrive_account__lead_account__agent', 'contact__account')
    for opening in DealOpening.objects.filter(send_at__lte=now).select_related(*related):
        # update condicional: dois beats não mandam a mesma abertura duas vezes
        if not DealOpening.objects.filter(pk=opening.pk, send_at=opening.send_at).update(send_at=None):
            continue
        pd, contact = opening.pipedrive_account, opening.contact
        if contact.messages.filter(created_at__gte=opening.created_at).exists():
            # a conversa começou durante a espera: não abre por cima. Pausa antiga não conta: negócio novo reativa a IA
            audit(pd, 'Abertura', 'conversa começou durante a espera', deal_id=opening.deal_id, contact=contact, level=PipedriveEvent.SKIPPED)
            continue
        if later := _outside_hours(pd, now):
            DealOpening.objects.filter(pk=opening.pk).update(send_at=later)
            continue
        is_open = _deal_open(pd, opening.deal_id, pd.auto_stage_ids)
        if is_open is None:
            DealOpening.objects.filter(pk=opening.pk).update(send_at=now + timedelta(minutes=1))
        elif is_open:
            _send_opening(pd, opening)
        else:
            audit(pd, 'Abertura', 'negócio fechado, fora das etapas ou excluído pelos filtros na hora de enviar', deal_id=opening.deal_id, contact=contact, level=PipedriveEvent.SKIPPED)

    for opening in DealOpening.objects.filter(followup_at__lte=now).select_related(*related):
        if not DealOpening.objects.filter(pk=opening.pk, followup_at=opening.followup_at).update(followup_at=None):
            continue
        pd, contact = opening.pipedrive_account, opening.contact
        if opening.followups_sent >= len(pd.auto_followups) or contact.ai_paused:
            continue  # sequência encurtada na configuração, ou atendente no controle
        template = pd.auto_followups[opening.followups_sent]
        if contact.messages.filter(direction='in', created_at__gt=opening.sent_at).exists():
            continue  # respondeu a abertura: sem follow-up
        if later := _outside_hours(pd, now):
            DealOpening.objects.filter(pk=opening.pk).update(followup_at=later)
            continue
        is_open = _deal_open(pd, opening.deal_id)
        if is_open is None:
            DealOpening.objects.filter(pk=opening.pk).update(followup_at=now + timedelta(minutes=1))
        elif is_open and _send_template(pd, contact, template, opening.deal_id, f'Follow-up {opening.followups_sent + 1}'):
            step = opening.followups_sent + 1
            DealOpening.objects.filter(pk=opening.pk).update(followups_sent=step, followup_at=_next_followup_at(pd, step, now))


def _outside_hours(pd: PipedriveAccount, now):
    if pd.auto_only_in_hours and pd.lead_account and pd.lead_account.agent:
        return next_ai_opening(pd.lead_account.agent, now)
    return None


def update_auto_open(
    company, stage_ids: list[int], template: dict, only_in_hours: bool, rules: list[dict] = (),
    delay_seconds: int = 0, followups: list[dict] = (), skip_origins: list[str] = (), skip_label_ids: list[int] = (),
) -> PipedriveAccount:
    account = get_pipedrive_account(company)
    rules = [{**r, 'values': [v.strip() for v in r['values'] if v.strip()]} for r in rules]
    if stage_ids:
        if account.lead_account is None:
            raise ValidationError('escolha a conta de WhatsApp dos leads antes')
        # sem padrão vale, desde que haja regra: quem não casa com nenhuma fica sem mensagem
        if not rules and not template.get('template_name'):
            raise ValidationError('escolha o template de abertura')
        for rule in rules:
            if not rule['field'] or not rule['values'] or not rule['template'].get('template_name'):
                raise ValidationError('cada regra precisa de campo, valores e template')
        for i, f in enumerate(followups, 1):
            if not f.get('template_name') or not f.get('after_hours'):
                raise ValidationError(f'follow-up {i}: escolha o template e depois de quantas horas sai')
        for t in [template, *(r['template'] for r in rules), *followups]:
            if t.get('template_name'):
                get_template_send_info(account.lead_account, t['template_name'], t.get('language', ''))  # aprovado?
    account.auto_stage_ids = list(dict.fromkeys(stage_ids))
    account.auto_template = template
    account.auto_rules = rules
    account.auto_only_in_hours = only_in_hours
    account.auto_delay_seconds = delay_seconds
    account.auto_followups = list(followups)
    account.auto_skip_origins = list(dict.fromkeys(skip_origins))
    account.auto_skip_label_ids = list(dict.fromkeys(skip_label_ids))
    account.save(update_fields=[
        'auto_stage_ids', 'auto_template', 'auto_rules', 'auto_only_in_hours', 'auto_delay_seconds', 'auto_followups',
        'auto_skip_origins', 'auto_skip_label_ids',
    ])
    return account


def get_pipedrive_account(company) -> PipedriveAccount:
    account = PipedriveAccount.objects.filter(company=company).first()
    if not account:
        raise NotFound('pipedrive not connected')
    return account


def get_account_by_webhook_token(token: str) -> PipedriveAccount | None:
    return PipedriveAccount.objects.filter(webhook_token=token).first()


def connect(company, api_key: str) -> PipedriveAccount:
    pipedrive.validate(api_key)
    _delete_webhooks(company)
    account, _ = PipedriveAccount.objects.update_or_create(company=company, defaults={'api_key': api_key})
    if account.lead_account is None:
        account.lead_account = WhatsAppAccount.objects.filter(company=company).first()
    account.webhook_ids = _register_webhooks(account)
    account.save(update_fields=['lead_account', 'webhook_ids'])
    return account


def disconnect(company):
    _delete_webhooks(company)
    PipedriveAccount.objects.filter(company=company).delete()


def update_defaults(company, pipeline_id: int | None, stage_id: int | None, lead_account_id: int | None = None) -> PipedriveAccount:
    account = get_pipedrive_account(company)
    account.default_pipeline_id = pipeline_id
    account.default_stage_id = stage_id
    fields = ['default_pipeline_id', 'default_stage_id']
    if lead_account_id is not None:
        lead = WhatsAppAccount.objects.filter(id=lead_account_id, company=company).first()
        if lead is None:
            raise ValidationError('invalid lead account')
        account.lead_account = lead
        fields.append('lead_account')
    account.save(update_fields=fields)
    return account


def get_contact(company, contact_id: int) -> Contact:
    contact = Contact.objects.filter(id=contact_id, account__company=company).first()
    if not contact:
        raise NotFound('contact not found')
    return contact


def pipeline_with_stages(pd: PipedriveAccount) -> list[dict]:
    pipelines = pipedrive.list_pipelines(pd.api_key)
    stages = pipedrive.list_stages(pd.api_key)
    for pipeline in pipelines:
        pipeline['stages'] = [s for s in stages if s['pipeline_id'] == pipeline['id']]
    return pipelines


def resolve_person(pd: PipedriveAccount, contact: Contact) -> dict:
    if contact.pipedrive_person_id:
        try:
            person = pipedrive.get_person(pd.api_key, contact.pipedrive_person_id)
            return {'person': person, 'suggestions': []}
        except NotFound:
            contact.pipedrive_person_id = None
            contact.save(update_fields=['pipedrive_person_id'])
    suggestions = pipedrive.search_persons(pd.api_key, contact.wa_id)
    return {'person': None, 'suggestions': suggestions}


def link_person(contact: Contact, person_id: int):
    contact.pipedrive_person_id = person_id
    contact.save(update_fields=['pipedrive_person_id'])


def create_person_for_contact(pd: PipedriveAccount, contact: Contact, name: str) -> dict:
    person = pipedrive.create_person(pd.api_key, name, contact.wa_id)
    link_person(contact, person['id'])
    return person


def find_or_create_person(pd: PipedriveAccount, contact: Contact) -> int:
    if contact.pipedrive_person_id:
        return contact.pipedrive_person_id
    matches = pipedrive.search_persons(pd.api_key, contact.wa_id)
    if matches:
        person_id = matches[0]['id']
    else:
        person = pipedrive.create_person(pd.api_key, contact.name or contact.wa_id, contact.wa_id)
        person_id = person['id']
    link_person(contact, person_id)
    return person_id


def save_ai_note(pd: PipedriveAccount, contact: Contact, content: str) -> None:
    """A IA mantém uma única anotação por negócio: chamada nova reescreve a nota em vez de criar outra.
    Sem negócio aberto, a nota fica na pessoa; quando surgir um negócio, ele ganha a nota dele."""
    person_id = find_or_create_person(pd, contact)
    deals = pipedrive.list_open_deals(pd.api_key, person_id)
    deal_id = deals[0]['id'] if deals else None
    if contact.pipedrive_note_id and contact.pipedrive_note_deal_id == deal_id:
        try:
            note = pipedrive.update_note(pd.api_key, contact.pipedrive_note_id, content)
            if note.get('active_flag', True):
                return
        except NotFound:
            pass  # a equipe apagou a nota: cria outra
    # ponytail: duas chamadas simultâneas do mesmo contato podem criar duas notas; lock por contato se acontecer
    target = {'deal_id': deal_id} if deal_id else {'person_id': person_id}
    note = pipedrive.create_note(pd.api_key, content, pin=True, **target)
    contact.pipedrive_note_id, contact.pipedrive_note_deal_id = note['id'], deal_id
    contact.save(update_fields=['pipedrive_note_id', 'pipedrive_note_deal_id'])


def note_ai_conversation(contact_id: int):
    """Conversa que a IA atendeu (fora do expediente) parada há 30 min: vira nota no Pipedrive,
    na pessoa e no negócio aberto dela. Devolve quando olhar de novo se a conversa ainda não parou."""
    contact = Contact.objects.select_related('account__agent__credential').filter(pk=contact_id).first()
    pd = PipedriveAccount.objects.filter(company_id=contact.account.company_id).first() if contact else None
    if pd is None:
        return None
    ai.trace_contact(contact)
    noted_at = contact.crm_noted_at
    # ponytail: primeira nota pega só as últimas 24h, não o histórico inteiro
    since = noted_at or timezone.now() - timedelta(days=1)
    messages = list(contact.messages.filter(created_at__gt=since).order_by('created_at', 'pk'))
    if not any(_from_ai(m) for m in messages):
        return None
    last = messages[-1]
    if last.created_at > timezone.now() - CONVERSATION_IDLE:
        # resposta nova da IA já agendou a própria checagem; mensagem de outro (cliente, equipe) não agenda
        return None if _from_ai(last) else last.created_at + CONVERSATION_IDLE
    # update condicional: duas checagens da mesma conversa não anotam duas vezes
    if not Contact.objects.filter(pk=contact.pk, crm_noted_at=noted_at).update(crm_noted_at=last.created_at):
        return None
    try:
        person_id = find_or_create_person(pd, contact)
        deals = pipedrive.list_open_deals(pd.api_key, person_id)
        pipedrive.create_note(
            pd.api_key, _conversation_note(contact, messages), person_id=person_id, deal_id=deals[0]['id'] if deals else None, pin=True,
        )
    except Exception as e:
        Contact.objects.filter(pk=contact.pk).update(crm_noted_at=noted_at)  # a nova tentativa pega a mesma conversa
        audit(pd, 'Nota da IA', f'nota da conversa não criada: {e}', contact=contact)
        raise
    return None


def _from_ai(m: Message) -> bool:
    return m.direction == 'out' and not m.from_human and m.campaign_id is None


def _conversation_note(contact: Contact, messages: list[Message]) -> str:
    lines = []
    for m in messages:
        who = (contact.name or 'Cliente') if m.direction == 'in' else 'IA' if _from_ai(m) else 'Campanha' if m.campaign_id else 'Equipe'
        lines.append(f'[{timezone.localtime(m.created_at):%d/%m %H:%M}] {who}: {m.content or f"[{m.get_message_type_display()}]"}')
    conversation = '\n'.join(lines)
    start, end = timezone.localtime(messages[0].created_at), timezone.localtime(messages[-1].created_at)
    until = f'{end:%H:%M}' if start.date() == end.date() else f'{end:%d/%m %H:%M}'
    title = f'Resumo do atendimento da IA (fora do horário) · {start:%d/%m}, {start:%H:%M} às {until}'
    try:
        body = ai.summarize_conversation(contact.account.agent, conversation)
        if not body:
            raise ValueError('resumo vazio')
    except Exception as exc:
        # sem resumo a equipe não fica sem nota: vai a conversa inteira
        logger.warning('resumo da conversa do contato %s falhou: %s', contact.pk, exc)
        title, body = 'Conversa com a IA fora do horário comercial', conversation
    body = re.sub(r'(?m)^([^:\n\[]{1,30}):', r'<b>\1:</b>', html.escape(body, quote=False))
    return f'<b>{html.escape(title)}</b><br><br>' + body.replace('\n', '<br>')


def get_or_create_open_deal(pd: PipedriveAccount, contact: Contact, title: str) -> tuple[dict, bool]:
    """Pra IA e fluxos: se a pessoa já tem negócio aberto no funil padrão, usa ele em vez de duplicar.
    Ganho/perdido não conta, nem negócio aberto em outro funil (ex.: recuperação): aí cria no padrão."""
    if not pd.default_pipeline_id or not pd.default_stage_id:
        raise ValidationError('default pipeline and stage not set')  # antes de tocar no Pipedrive
    person_id = find_or_create_person(pd, contact)
    open_deals = [d for d in pipedrive.list_open_deals(pd.api_key, person_id) if d.get('pipeline_id') == pd.default_pipeline_id]
    if open_deals:
        return open_deals[0], False
    return create_deal_for_contact(pd, contact, title), True


def create_deal_for_contact(
    pd: PipedriveAccount, contact: Contact, title: str, value: float | None = None, pipeline_id: int | None = None, stage_id: int | None = None
) -> dict:
    pipeline_id = pipeline_id or pd.default_pipeline_id
    stage_id = stage_id or pd.default_stage_id
    if not pipeline_id or not stage_id:
        raise ValidationError('default pipeline and stage not set')
    person_id = find_or_create_person(pd, contact)
    return pipedrive.create_deal(pd.api_key, title, person_id, pipeline_id, stage_id, value)
