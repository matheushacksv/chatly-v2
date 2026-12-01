import httpx
from django.core.cache import cache

from core.exceptions import NotFound, PipedriveError

V1_URL = 'https://api.pipedrive.com/v1'
V2_URL = 'https://api.pipedrive.com/api/v2'
WEBHOOK_VERSION = '2.0'


def _send(api_key: str, method: str, url: str, params: dict | None, json: dict | None) -> httpx.Response:
    """Pipedrive às vezes passa dos 10 s: tenta mais uma vez. Leitura sempre; escrita só se nem conectou,
    porque timeout no meio pode já ter gravado (nota ou pessoa duplicada)."""
    try:
        return httpx.request(method, url, headers={'x-api-token': api_key}, params=params, json=json, timeout=10)
    except httpx.RequestError as exc:
        if method != 'GET' and not isinstance(exc, httpx.ConnectError):
            raise
        return httpx.request(method, url, headers={'x-api-token': api_key}, params=params, json=json, timeout=10)


def _req(api_key: str, method: str, url: str, *, params: dict | None = None, json: dict | None = None) -> dict:
    try:
        response = _send(api_key, method, url, params, json)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code == 401:
            raise PipedriveError('invalid Pipedrive api key')
        if code == 404:
            raise NotFound('not found on Pipedrive')
        if code == 429:
            raise PipedriveError('Pipedrive rate limit reached, try again soon')
        try:
            detail = exc.response.json().get('error')
        except (ValueError, AttributeError):
            detail = None
        # vai pra auditoria: o motivo do Pipedrive ajuda mais que só o código
        raise PipedriveError(f'Pipedrive returned {code}' + (f': {detail}' if isinstance(detail, str) and detail else ''))
    except httpx.RequestError:
        raise PipedriveError('could not reach Pipedrive')
    return response.json()


def _paginate(api_key: str, url: str, params: dict | None = None) -> list[dict]:
    items: list[dict] = []
    cursor = None
    while True:
        page_params = {'limit': 100, **(params or {})}
        if cursor:
            page_params['cursor'] = cursor
        body = _req(api_key, 'GET', url, params=page_params)
        items.extend(body.get('data') or [])
        cursor = (body.get('additional_data') or {}).get('next_cursor')
        if not cursor:
            return items


def validate(api_key: str) -> dict:
    return _req(api_key, 'GET', f'{V1_URL}/users/me')['data']


def list_pipelines(api_key: str) -> list[dict]:
    return _paginate(api_key, f'{V2_URL}/pipelines')


def list_stages(api_key: str) -> list[dict]:
    return [s for s in _paginate(api_key, f'{V2_URL}/stages') if not s.get('is_deleted')]


def search_persons(api_key: str, term: str, limit: int = 10) -> list[dict]:
    body = _req(api_key, 'GET', f'{V2_URL}/persons/search', params={'term': term, 'fields': 'name,phone', 'limit': limit})
    return [item['item'] for item in (body.get('data') or {}).get('items') or []]


def get_person(api_key: str, person_id: int) -> dict:
    return _req(api_key, 'GET', f'{V2_URL}/persons/{person_id}')['data']


def update_person(api_key: str, person_id: int, *, custom_fields: dict) -> dict:
    return _req(api_key, 'PATCH', f'{V2_URL}/persons/{person_id}', json={'custom_fields': custom_fields})['data']


def create_person(api_key: str, name: str, phone: str) -> dict:
    payload: dict = {'name': name}
    if phone:
        payload['phones'] = [{'value': phone, 'primary': True}]
    return _req(api_key, 'POST', f'{V2_URL}/persons', json=payload)['data']


# O webhook só diz change_source 'api', que vale pra qualquer integração (o formulário do site também).
# Pra separar o eco do chatly, cada negócio que a gente cria ou altera fica marcado uns minutos.
# ponytail: chave só pelo id do negócio; duas contas Pipedrive com o mesmo id no mesmo minuto se confundem
OWN_CHANGE_TTL = 120


def mark_own_change(deal_id: int) -> None:
    cache.set(f'pipedrive:own_deal:{deal_id}', 1, OWN_CHANGE_TTL)


def is_own_change(deal_id: int) -> bool:
    return cache.get(f'pipedrive:own_deal:{deal_id}') is not None


def list_open_deals(api_key: str, person_id: int) -> list[dict]:
    return _paginate(api_key, f'{V2_URL}/deals', {'person_id': person_id, 'status': 'open'})


def create_deal(api_key: str, title: str, person_id: int, pipeline_id: int, stage_id: int, value: float | None = None) -> dict:
    payload: dict = {'title': title, 'person_id': person_id, 'pipeline_id': pipeline_id, 'stage_id': stage_id}
    if value:
        payload['value'] = value
    deal = _req(api_key, 'POST', f'{V2_URL}/deals', json=payload)['data']
    mark_own_change(deal['id'])
    return deal


def update_deal(
    api_key: str, deal_id: int, *, stage_id: int | None = None, status: str | None = None, label_ids: list[int] | None = None,
    custom_fields: dict | None = None,
) -> dict:
    payload: dict = {}
    if custom_fields:
        payload['custom_fields'] = custom_fields
    if label_ids is not None:
        payload['label_ids'] = label_ids
    if stage_id:
        payload['stage_id'] = stage_id
    if status:
        payload['status'] = status
    mark_own_change(deal_id)
    return _req(api_key, 'PATCH', f'{V2_URL}/deals/{deal_id}', json=payload)['data']


def list_notes(api_key: str, deal_id: int) -> list[dict]:
    body = _req(api_key, 'GET', f'{V1_URL}/notes', params={'deal_id': deal_id, 'sort': 'add_time DESC'})
    return body.get('data') or []


def create_note(api_key: str, content: str, *, deal_id: int | None = None, person_id: int | None = None, pin: bool = False) -> dict:
    payload: dict = {'content': content}
    if deal_id:
        payload['deal_id'] = deal_id
        if pin:
            payload['pinned_to_deal_flag'] = 1
    if person_id:
        payload['person_id'] = person_id
    return _req(api_key, 'POST', f'{V1_URL}/notes', json=payload)['data']


def update_note(api_key: str, note_id: int, content: str) -> dict:
    return _req(api_key, 'PUT', f'{V1_URL}/notes/{note_id}', json={'content': content})['data']


def list_open_activities(api_key: str, deal_id: int) -> list[dict]:
    body = _req(api_key, 'GET', f'{V1_URL}/deals/{deal_id}/activities', params={'done': 0, 'limit': 20})
    return body.get('data') or []


def mark_activity_done(api_key: str, activity_id: int) -> dict:
    return _req(api_key, 'PATCH', f'{V2_URL}/activities/{activity_id}', json={'done': True})['data']


def list_fields(api_key: str, source: str) -> list[dict]:
    # ponytail: uma página de 500 campos, paginar se alguém passar disso
    body = _req(api_key, 'GET', f'{V1_URL}/{source}Fields', params={'limit': 500})
    return body.get('data') or []


def list_deal_labels(api_key: str) -> list[dict]:
    # etiquetas do negócio são as opções do campo nativo 'label'
    field = next((f for f in list_fields(api_key, 'deal') if f.get('key') == 'label'), None)
    return [{'id': o['id'], 'name': o['label']} for o in (field or {}).get('options') or []]


def get_deal(api_key: str, deal_id: int) -> dict:
    return _req(api_key, 'GET', f'{V2_URL}/deals/{deal_id}')['data']


def register_webhook(api_key: str, subscription_url: str, event_action: str, event_object: str) -> int:
    payload = {'subscription_url': subscription_url, 'event_action': event_action, 'event_object': event_object, 'version': WEBHOOK_VERSION}
    return _req(api_key, 'POST', f'{V1_URL}/webhooks', json=payload)['data']['id']


def delete_webhook(api_key: str, webhook_id: int) -> None:
    _req(api_key, 'DELETE', f'{V1_URL}/webhooks/{webhook_id}')
