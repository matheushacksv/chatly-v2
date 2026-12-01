<script setup lang="ts">
import type { AIRun, AIRunStep, ToolCall } from '~/types/api'

// o que a IA fez a partir de uma mensagem do cliente: aparece na conversa, embaixo dela (só para o dono)
const props = defineProps<{ run: AIRun }>()

const HEADER = {
  running: { icon: 'i-lucide-loader-circle', class: 'text-primary animate-spin', label: 'IA gerando a resposta' },
  replied: { icon: 'i-lucide-sparkles', class: 'text-primary', label: 'IA respondeu' },
  skipped: { icon: 'i-lucide-circle-pause', class: 'text-warning', label: 'IA não respondeu' },
  failed: { icon: 'i-lucide-circle-alert', class: 'text-error', label: 'IA falhou' }
} as const

const header = computed(() => HEADER[props.run.status])

const meta = computed(() => {
  const r = props.run
  const parts: string[] = []
  if (r.model) parts.push(r.model)
  if (r.input_tokens != null && r.output_tokens != null) {
    parts.push(`${r.input_tokens.toLocaleString('pt-BR')} → ${r.output_tokens.toLocaleString('pt-BR')} tokens`)
  }
  if (r.duration_ms != null) parts.push(`${(r.duration_ms / 1000).toLocaleString('pt-BR', { maximumFractionDigits: 1 })} s`)
  return parts.join(' · ')
})

function stepLine(step: AIRunStep): { icon: string, label: string, detail?: string } {
  switch (step.type) {
    case 'audio':
      return { icon: 'i-lucide-mic', label: 'Transcreveu o áudio', detail: step.text }
    case 'image':
      return { icon: 'i-lucide-image', label: step.kind === 'sticker' ? 'Analisou a figurinha' : 'Analisou a imagem' }
    case 'memory':
      return { icon: 'i-lucide-brain', label: 'Consultou a memória do contato', detail: step.text }
    case 'knowledge':
      return {
        icon: 'i-lucide-book-open',
        label: `Buscou na base de conhecimento: ${step.documents.join(', ')} (${step.chunks} ${step.chunks === 1 ? 'trecho' : 'trechos'})`
      }
  }
}

function toolDetail(call: ToolCall) {
  const args = Object.entries(call.arguments).map(([key, value]) => `${key}: ${typeof value === 'string' ? value : JSON.stringify(value)}`)
  return [...args, `Resultado: ${call.result}`].join('\n')
}
</script>

<template>
  <div class="max-w-[75%] rounded-lg border border-dashed border-default bg-default/80 px-3 py-2 text-xs space-y-1">
    <p class="flex items-center gap-1.5 font-medium">
      <UIcon :name="header.icon" class="size-3.5 shrink-0" :class="header.class" />
      <span>{{ header.label }}<template v-if="run.reason">: {{ run.reason }}</template></span>
      <span v-if="meta" class="ml-auto pl-2 font-normal text-muted font-mono text-[10px] whitespace-nowrap">{{ meta }}</span>
    </p>

    <template v-for="(step, i) in run.steps" :key="i">
      <details v-if="stepLine(step).detail" class="text-muted">
        <summary class="cursor-pointer flex items-center gap-1.5 list-none">
          <UIcon :name="stepLine(step).icon" class="size-3.5 shrink-0" />
          {{ stepLine(step).label }}
        </summary>
        <p class="mt-1 ml-5 whitespace-pre-wrap break-words">{{ stepLine(step).detail }}</p>
      </details>
      <p v-else class="text-muted flex items-center gap-1.5">
        <UIcon :name="stepLine(step).icon" class="size-3.5 shrink-0" />
        {{ stepLine(step).label }}
      </p>
    </template>

    <details v-for="call in run.tool_calls" :key="call.id" class="text-muted">
      <summary class="cursor-pointer flex items-center gap-1.5 list-none">
        <UIcon :name="call.ok ? 'i-lucide-wrench' : 'i-lucide-circle-x'" class="size-3.5 shrink-0" :class="call.ok ? '' : 'text-error'" />
        Usou <span class="font-mono">{{ call.name }}</span>
      </summary>
      <p class="mt-1 ml-5 whitespace-pre-wrap break-words">{{ toolDetail(call) }}</p>
    </details>

    <p v-if="run.status === 'replied'" class="text-muted flex items-center gap-1.5">
      <UIcon name="i-lucide-send" class="size-3.5 shrink-0" />
      {{ run.replies ? `Enviou ${run.replies} ${run.replies === 1 ? 'mensagem' : 'mensagens'}` : 'Não enviou texto' }}
    </p>
  </div>
</template>
