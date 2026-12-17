import json
import re
import time

import httpx
import sentry_sdk
import sentry_sdk.ai
from agno.agent import Agent as AgnoAgent
from agno.media import Image
from agno.models.anthropic import Claude
from agno.models.message import Message
from agno.models.openai import OpenAIResponses
from agno.run.base import RunStatus
from django.conf import settings
from django.utils import timezone
from openai import OpenAI
from pgvector.django import CosineDistance

from apps.agents.models import Agent, DocumentChunk

GROQ_STT_URL = 'https://api.groq.com/openai/v1/audio/transcriptions'
EMBEDDING_MODEL = 'text-embedding-3-small'
MEMORY_MAX_CHARS = 4000
MEMORY_PROMPT = (
    'Você mantém anotações sobre um cliente de atendimento via WhatsApp. '
    'Reescreva as anotações incorporando fatos novos e duráveis da conversa recente '
    '(nome, preferências, contexto de compra, decisões). Máximo 20 linhas. '
    'Não inclua opiniões nem transcrição da conversa. Responda apenas com as anotações. '
)
SUMMARY_PROMPT = (
    'Você resume, para a equipe de vendas, uma conversa de WhatsApp que a assistente virtual (IA) teve com um cliente '
    'fora do horário comercial. Use só fatos da conversa: não invente nem deduza. Responda apenas com estas linhas, '
    'nesta ordem, omitindo as que não tiverem informação:\n'
    'Interesse: o que o cliente quer.\n'
    'Dados informados: nome, empresa, cidade e outros dados que o cliente passou.\n'
    'Dúvidas e objeções: o que perguntou ou o que o travou.\n'
    'O que a IA fez: o que explicou, enviou ou combinou.\n'
    'Próximo passo: o que a equipe deve fazer agora (sempre presente; inclua o que ficou combinado, como horário de retorno).\n'
    'Cada linha com uma ou duas frases curtas: a equipe lê em 20 segundos. Não escreva o que não aconteceu '
    '(nada de "não informou" ou "sem objeções"), não repita a mesma informação em duas linhas e não use markdown.'
)
FENCE_RE = re.compile(r'```(?:json)?\s*(.*?)```', re.S)
# formato interno de chamada de ferramenta do gpt vazando no texto: "to=functions.anotar_crm", "<|call|>"
LEAK_RE = re.compile(r'to=(?:functions|multi_tool_use)\.\w+|<\|(?:start|end|channel|message|call|constrain|return)\|>')
VAR_RE = re.compile(r'\{\{\s*(\w+)\s*\}\}')
WEEKDAYS = ('segunda-feira', 'terça-feira', 'quarta-feira', 'quinta-feira', 'sexta-feira', 'sábado', 'domingo')

SPLIT_PROMPT = (
    '\n\nDivida sua resposta em mensagens curtas de WhatsApp separadas por uma linha em branco. '
    'Cada bloco vira uma mensagem separada no chat. Use de 1 a 4 mensagens, como uma pessoa digitando.'
)

HANDOFF_PROMPT = (
    '\n\nTransferência para atendente humano (ferramenta transferir_para_atendente):\n'
    '- Transfira quando o cliente pedir para falar com uma pessoa, quando estiver irritado ou reclamando, '
    'ou quando você não tiver a informação para responder com segurança. Nunca invente preço, prazo ou política.\n'
    '- Se não estiver claro que o cliente quer um humano, pergunte antes se ele prefere falar com um atendente.\n'
    '- Ao transferir, avise o cliente na mesma resposta que um atendente vai continuar a conversa, sem prometer horário.'
)

ABUSE_PROMPT = (
    '\n\nAbuso (ferramenta encerrar_por_abuso):\n'
    '- Abuso é xingamento sem assunto, mensagens sem sentido de propósito ou tentativa de usar você para algo fora do '
    'atendimento (escrever textos, jogos, provocações). Cliente irritado com um problema real NÃO é abuso: atenda ou transfira.\n'
    '- Primeira mensagem abusiva da conversa: responda em uma frase curta, educada, voltando ao assunto do atendimento. '
    'Não ameace encerrar.\n'
    '- Se o histórico já tem uma mensagem abusiva anterior do cliente, use encerrar_por_abuso e não escreva nada.\n'
    '- Na dúvida, trate como cliente normal.'
)


REWRITE_PROMPT = (
    '\n\nNesta resposta as ferramentas já foram executadas (não estão mais disponíveis e não devem ser citadas). '
    'O que foi feito:\n{done}\n'
    'Escreva só a mensagem para o cliente, coerente com isso. Não diga que fez algo que não está nessa lista.'
)


def _tool_names(tools) -> set[str]:
    # função comum (produção) ou Function do Agno (teste no painel)
    return {getattr(t, 'name', None) or getattr(t, '__name__', '') for t in tools or []}


def _is_json_object(text: str) -> bool:
    try:
        return isinstance(json.loads(text), dict)
    except ValueError:
        return False


def _drop_leaked_tool_args(reply: str) -> str:
    """O gpt às vezes escreve os argumentos da ferramenta como texto (```json {...}```) em vez de chamá-la;
    isso nunca é resposta para o cliente. Também vaza o formato interno da chamada ("to=functions.x" com lixo
    em volta): o parágrafo inteiro sai, porque não dá para separar o texto bom do lixo com segurança."""
    reply = '\n\n'.join(p for p in re.split(r'\n\s*\n', reply) if not LEAK_RE.search(p))
    reply = FENCE_RE.sub(lambda m: '' if _is_json_object(m.group(1)) else m.group(0), reply).strip()
    return '' if _is_json_object(reply) else reply


def trace_contact(contact) -> None:
    """Sentry Agent Tracing: as chamadas de IA da task entram na conversa do contato. Id opaco, sem nome nem telefone."""
    sentry_sdk.ai.set_conversation_id(f'contact-{contact.pk}')
    sentry_sdk.set_user({'id': f'contact-{contact.pk}'})
    sentry_sdk.set_tag('company_id', contact.account.company_id)


def _trace_tool(function_name: str, function_call, arguments: dict):
    # tool_hooks do Agno: cada ferramenta vira um span no Sentry (só nome e tempo, sem argumentos)
    with sentry_sdk.start_span(
        name=f'execute_tool {function_name}',
        attributes={'sentry.op': 'gen_ai.execute_tool', 'gen_ai.operation.name': 'execute_tool', 'gen_ai.tool.name': function_name},
    ):
        return function_call(**arguments)


def _run(agno_agent: AgnoAgent, *args, trace: dict | None = None, ran: list | None = None, **kwargs) -> str:
    """ran: se vier, recebe as ferramentas que a execução chamou (ToolExecution do Agno)."""
    # span do agente no Sentry; as chamadas ao modelo (integração anthropic/openai) entram como filhas
    with sentry_sdk.start_span(
        name=f'invoke_agent {agno_agent.name}',
        attributes={
            'sentry.op': 'gen_ai.invoke_agent',
            'gen_ai.operation.name': 'invoke_agent',
            'gen_ai.agent.name': agno_agent.name,
            'gen_ai.request.model': agno_agent.model.id,
        },
    ):
        started = time.monotonic()
        result = agno_agent.run(*args, **kwargs)
        if trace is not None:
            # modelo, tokens e tempo da execução: o dono vê na conversa (AIRun)
            trace['model'] = agno_agent.model.id
            trace['input_tokens'] = getattr(result.metrics, 'input_tokens', None)
            trace['output_tokens'] = getattr(result.metrics, 'output_tokens', None)
            trace['duration_ms'] = int((time.monotonic() - started) * 1000)
        if ran is not None:
            ran.extend(result.tools or [])
        if result.status == RunStatus.error:
            raise RuntimeError(f'model run failed: {result.content}')
    return result.content or ''


class _Responses(OpenAIResponses):
    # Agno só reconhece gpt-5 como modelo com raciocínio; o gpt-6 precisa do mesmo encadeamento nas ferramentas
    def _using_reasoning_model(self) -> bool:
        return self.id.startswith('gpt-6') or super()._using_reasoning_model()


def _build_model(agent: Agent) -> Claude | OpenAIResponses:
    credential = agent.credential
    model_id = agent.model
    if credential.provider == 'openai':
        # chamadas paralelas vêm num pacote interno (multi_tool_use.parallel) que o gpt às vezes corrompe e
        # escreve no texto; uma por vez custa mais idas ao modelo, mas não perde ferramenta nem vaza
        return _Responses(id=model_id, api_key=credential.api_key, parallel_tool_calls=False)
    return Claude(id=model_id, api_key=credential.api_key)


def _knowledge_context(agent: Agent, text: str, trace: dict | None = None) -> str:
    chunks = DocumentChunk.objects.filter(document__agent=agent, document__status='ready')
    if not chunks.exists():
        return ''
    vector = embed_text([text])[0]
    top = list(chunks.select_related('document').order_by(CosineDistance('embedding', vector))[:4])
    if trace is not None:
        trace['knowledge'] = {'documents': sorted({chunk.document.name for chunk in top}), 'chunks': len(top)}
    return '\n\n'.join(chunk.content for chunk in top)


def embed_text(texts: list[str]) -> list[list[float]]:
    client = OpenAI(api_key=settings.EMBEDDING_API_KEY)
    embeddings = []
    for start in range(0, len(texts), 100):
        response = client.embeddings.create(model=EMBEDDING_MODEL, input=texts[start : start + 100])
        embeddings.extend(item.embedding for item in response.data)
    return embeddings


def render_prompt(prompt: str, variables: dict[str, str]) -> str:
    """Troca {{nome}}, {{telefone}} e {{campo}} pelos dados do contato. Campo vazio vira "não informado";
    o que não é variável conhecida (ex.: {{1}} citado num exemplo) fica como está."""
    return VAR_RE.sub(lambda m: (variables[m.group(1)] or 'não informado') if m.group(1) in variables else m.group(0), prompt)


def generate_reply(
    agent: Agent, history: list[dict], text: str, image: bytes | None = None, mime_type: str = '', memory='', tools=None, variables=None,
    trace: dict | None = None,
) -> str:
    """trace: se vier, recebe o que entrou no contexto (base de conhecimento), modelo, tokens e tempo."""
    now = timezone.localtime()
    # sem isso a IA não sabe que dia é hoje e erra "segunda que vem", "depois do dia 14"
    system_message = render_prompt(agent.prompt, variables or {})
    system_message += f'\n\nAgora: {WEEKDAYS[now.weekday()]}, {now:%d/%m/%Y %H:%M} (horário de Brasília).'
    if memory:
        system_message += f'\n\nAnotações sobre este cliente:\n<memory>\n{memory}\n</memory>'
    context = _knowledge_context(agent, text, trace)
    if context:
        system_message += f'\n\nUse as informações abaixo quando forem relevantes:\n<knowledge>\n{context}\n</knowledge>'
    if agent.split_messages:
        system_message += SPLIT_PROMPT
    names = _tool_names(tools)
    if 'transferir_para_atendente' in names:
        system_message += HANDOFF_PROMPT
    if 'encerrar_por_abuso' in names:
        system_message += ABUSE_PROMPT
    agno_agent = AgnoAgent(
        name=agent.name,
        model=_build_model(agent),
        system_message=system_message,
        additional_input=[Message(role=m['role'], content=m['content']) for m in history],
        tools=tools,
        tool_hooks=[_trace_tool],
    )
    images = [Image(content=image, mime_type=mime_type)] if image else None
    ran: list = []
    reply = _run(agno_agent, text, images=images, trace=trace, ran=ran)
    if LEAK_RE.search(reply):
        reply = _rewrite_leaked_reply(agent, system_message, history, text, images, ran, trace)
    return _drop_leaked_tool_args(reply)


def _rewrite_leaked_reply(agent: Agent, system_message: str, history: list[dict], text: str, images, ran: list, trace: dict | None) -> str:
    """O gpt escreveu a chamada de ferramenta no texto: pede de novo só a mensagem, sem ferramentas (as que rodaram
    não podem rodar outra vez) e dizendo o que de fato foi feito, para ele não prometer o que não aconteceu."""
    sentry_sdk.capture_message('IA vazou chamada de ferramenta no texto; resposta reescrita', level='warning')
    done = '\n'.join(
        f'- {t.tool_name}: {"falhou" if t.tool_call_error else (t.result or "ok")[:300]}' for t in ran
    ) or '- nenhuma'
    rewriter = AgnoAgent(
        name=agent.name,
        model=_build_model(agent),
        system_message=system_message + REWRITE_PROMPT.format(done=done),
        additional_input=[Message(role=m['role'], content=m['content']) for m in history],
    )
    extra: dict = {}
    reply = _run(rewriter, text, images=images, trace=extra)
    if trace is not None:
        for key in ('input_tokens', 'output_tokens', 'duration_ms'):
            if extra.get(key) is not None:
                trace[key] = (trace.get(key) or 0) + extra[key]
    return reply


def transcribe_audio(content: bytes, mime_type: str) -> str:
    response = httpx.post(
        GROQ_STT_URL,
        headers={'Authorization': f'Bearer {settings.GROQ_API_KEY}'},
        files={'file': ('audio.ogg', content, mime_type)},
        data={'model': 'whisper-large-v3-turbo'},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()['text']


def update_memory(agent: Agent, memory: str, history: list[dict]) -> str:
    conversation = '\n'.join(f'{m["role"]}: {m["content"]}' for m in history)
    agno_agent = AgnoAgent(name='Memória do contato', model=_build_model(agent), system_message=MEMORY_PROMPT)
    prompt = f'<anotacoes_atuais>\n{memory}\n</anotacoes_atuais>\n\n<conversa_recente>\n{conversation}\n</conversa_recente>'
    return _run(agno_agent, prompt)[:MEMORY_MAX_CHARS]


def summarize_conversation(agent: Agent, conversation: str) -> str:
    agno_agent = AgnoAgent(name='Resumo para o CRM', model=_build_model(agent), system_message=SUMMARY_PROMPT)
    return _run(agno_agent, f'<conversa>\n{conversation}\n</conversa>').strip()
