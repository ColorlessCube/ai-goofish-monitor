<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  disconnectPlan, getAnalysisStatus, listPlanModels, saveAnalysisConfig, testPlanModel,
  type AnalysisConfig, type AnalysisStatus, type PlanModel,
} from '@/api/chatgpt'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { toast } from '@/components/ui/toast'

const { t, locale } = useI18n()
const status = ref<AnalysisStatus>()
const draft = ref<AnalysisConfig>()
const models = ref<PlanModel[]>([])
const tested = ref('')
const busy = ref(false)
const error = ref('')
const usingPlan = computed(() => draft.value?.provider === 'chatgpt')
const limit = computed(() => Number(draft.value?.daily_limit))
const validLimit = computed(() => Number.isInteger(limit.value) && limit.value >= 1 && limit.value <= 1000)
const blocked = computed(() => (status.value?.blocked_until ?? 0) * 1000 > Date.now())
const atLimit = computed(() => !!status.value && status.value.used_today >= status.value.daily_limit)
const modelReady = computed(() => {
  const model = draft.value?.model
  return !!model && (tested.value === model ||
    (status.value?.provider === 'chatgpt' && !status.value.needs_rebind && status.value.model === model))
})
const canSave = computed(() => {
  const current = status.value
  const form = draft.value
  if (!current || !form || busy.value) return false
  if (form.provider === 'api') {
    return current.provider !== 'api' ||
      (current.authorized && validLimit.value && current.daily_limit !== limit.value)
  }
  return current.authorized && validLimit.value && modelReady.value &&
    (current.needs_rebind || current.provider !== form.provider ||
      current.model !== form.model || current.daily_limit !== limit.value)
})

function applyStatus(next: AnalysisStatus) {
  status.value = next
  draft.value = { provider: next.provider, model: next.model, daily_limit: next.daily_limit }
  models.value = []
  tested.value = ''
}

async function run(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await action()
  } catch (e) {
    error.value = e instanceof Error ? e.message : t('chatgptPlan.failed')
  } finally {
    busy.value = false
  }
}

function refresh() {
  return run(async () => {
    const next = await getAnalysisStatus()
    applyStatus(next)
  })
}

function loadModels() {
  return run(async () => {
    if (!status.value?.authorized) return
    try {
      models.value = (await listPlanModels()).models
    } catch (e) {
      const next = await getAnalysisStatus()
      if (next.authorized) status.value = next
      else applyStatus(next)
      throw e
    }
    if (!models.value.length) error.value = t('chatgptPlan.empty')
  })
}

function testModel() {
  const model = draft.value?.model
  if (!status.value?.authorized || !model || busy.value || blocked.value || atLimit.value) return
  if (!window.confirm(t('chatgptPlan.testConfirm', { model }))) return
  return run(async () => {
    tested.value = ''
    try {
      if (!(await testPlanModel(model)).ok) throw new Error(t('chatgptPlan.testFailed'))
      tested.value = model
      toast({ title: t('chatgptPlan.tested') })
    } finally {
      // A failed inference can also consume quota. Leave the current selection intact.
      const next = await getAnalysisStatus()
      if (next.authorized) status.value = next
      else applyStatus(next)
    }
  })
}

function save() {
  if (!canSave.value || !status.value || !draft.value) return
  const config: AnalysisConfig = usingPlan.value || status.value.provider === 'api'
    ? { ...draft.value, daily_limit: limit.value }
    : { provider: 'api', model: status.value.model, daily_limit: status.value.daily_limit }
  return run(async () => {
    applyStatus(await saveAnalysisConfig(config))
    toast({ title: t('chatgptPlan.saved') })
  })
}

function disconnect() {
  if (busy.value || !status.value?.authorized || status.value.provider !== 'api' || usingPlan.value) return
  if (!window.confirm(t('chatgptPlan.disconnectConfirm'))) return
  return run(async () => {
    const { revoked } = await disconnectPlan()
    status.value = undefined
    draft.value = undefined
    toast({ title: t(revoked ? 'chatgptPlan.removed' : 'chatgptPlan.notRevoked') })
    applyStatus(await getAnalysisStatus())
  })
}

onMounted(refresh)
</script>

<template>
  <Card :aria-busy="busy">
    <CardHeader>
      <div class="flex flex-wrap items-center justify-between gap-2">
        <CardTitle>{{ t('chatgptPlan.title') }}</CardTitle>
        <Button size="sm" variant="outline" :disabled="busy" @click="refresh">
          {{ t(busy ? 'chatgptPlan.working' : 'chatgptPlan.refresh') }}
        </Button>
      </div>
      <CardDescription>{{ t('chatgptPlan.scope') }}</CardDescription>
    </CardHeader>
    <CardContent class="space-y-4">
      <p v-if="error" role="alert" class="app-alert-error">{{ error }}</p>
      <template v-if="status && draft">
        <div class="grid gap-2">
          <Label for="analysis-provider">{{ t('chatgptPlan.source') }}</Label>
          <Select v-model="draft.provider" :disabled="busy">
            <SelectTrigger id="analysis-provider"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="api">{{ t('chatgptPlan.api') }}</SelectItem>
              <SelectItem value="chatgpt">{{ t('chatgptPlan.plan') }}</SelectItem>
            </SelectContent>
          </Select>
          <p class="text-xs text-muted-foreground">
            {{ t(status.needs_rebind ? 'chatgptPlan.configured' : 'chatgptPlan.active', { provider: t(status.provider === 'api' ? 'chatgptPlan.api' : 'chatgptPlan.plan') }) }}
            {{ status.provider === 'chatgpt' ? status.model : '' }}
          </p>
        </div>

        <div class="rounded-lg border bg-muted/30 p-4 text-sm">
          <div class="flex flex-wrap items-center gap-x-4 gap-y-2">
            <span class="font-medium" :class="{ 'text-emerald-700': status.authorized }">
              {{ t(status.authorized ? 'chatgptPlan.authorized' : 'chatgptPlan.disconnected') }}
            </span>
            <span v-if="status.authorized">
              {{ t('chatgptPlan.used', { used: status.used_today, limit: status.daily_limit }) }}
            </span>
            <a class="text-primary underline underline-offset-4 sm:ml-auto" target="_blank"
               rel="noopener noreferrer" href="https://chatgpt.com/settings/usage">{{ t('chatgptPlan.manage') }}</a>
          </div>
          <div v-if="!status.authorized" class="mt-3 space-y-2 text-muted-foreground">
            <p>{{ t('chatgptPlan.login') }}</p>
            <code class="block break-all rounded bg-muted p-2 text-xs text-foreground">python -m scripts.chatgpt_login</code>
            <p>{{ t('chatgptPlan.nas') }}</p>
            <code class="block break-all rounded bg-muted p-2 text-xs text-foreground">python3 -m scripts.chatgpt_login --nas</code>
            <p class="text-xs">{{ t('chatgptPlan.privacy') }}</p>
          </div>
          <p v-else-if="blocked && status.blocked_until" role="status" class="mt-2 text-amber-700">
            {{ t('chatgptPlan.blocked', { time: new Date(status.blocked_until * 1000).toLocaleString(locale) }) }}
          </p>
          <p v-else-if="atLimit" role="status" class="mt-2 text-amber-700">{{ t('chatgptPlan.atLimit') }}</p>
        </div>

        <div v-if="status.authorized && (usingPlan || status.provider === 'api')" class="grid gap-4">
          <p v-if="status.needs_rebind && usingPlan" role="status" class="text-sm font-medium text-amber-700">
            {{ t(modelReady ? 'chatgptPlan.rebindSave' : 'chatgptPlan.rebindTest') }}
          </p>
          <p v-if="usingPlan" class="text-sm text-muted-foreground">{{ t('chatgptPlan.use') }}</p>
          <div class="grid gap-4" :class="{ 'sm:grid-cols-[minmax(0,1fr)_12rem]': usingPlan }">
            <div v-if="usingPlan" class="grid min-w-0 gap-2">
              <Label for="plan-model">{{ t('chatgptPlan.model') }}</Label>
              <div class="flex min-w-0 items-center gap-2">
                <Select v-model="draft.model" :disabled="busy || !models.length">
                  <SelectTrigger id="plan-model" class="min-w-0">
                    <SelectValue :placeholder="t('chatgptPlan.chooseModel')">
                      {{ models.find(entry => entry.slug === draft?.model)?.display_name || draft.model || t('chatgptPlan.chooseModel') }}
                    </SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem v-for="entry in models" :key="entry.slug" :value="entry.slug">
                      {{ entry.display_name || entry.slug }}
                    </SelectItem>
                  </SelectContent>
                </Select>
                <Button variant="outline" :disabled="busy" @click="loadModels">{{ t('chatgptPlan.loadModels') }}</Button>
              </div>
            </div>
            <div class="grid gap-2">
              <Label for="plan-limit">{{ t('chatgptPlan.limit') }}</Label>
              <Input id="plan-limit" v-model="draft.daily_limit" type="number" min="1" max="1000"
                     step="1" :disabled="busy" :aria-invalid="!validLimit" />
              <p v-if="!validLimit" role="alert" class="text-xs text-destructive">{{ t('chatgptPlan.limitRange') }}</p>
            </div>
          </div>
          <p v-if="usingPlan" class="text-xs text-muted-foreground">{{ t('chatgptPlan.testRequired') }}</p>
        </div>
      </template>
    </CardContent>
    <CardFooter v-if="status && draft" class="flex flex-wrap gap-2">
      <Button v-if="usingPlan && status.authorized" variant="outline"
              :disabled="busy || !draft.model || blocked || atLimit" @click="testModel">
        {{ t('chatgptPlan.test') }}
      </Button>
      <Button :disabled="!canSave" @click="save">{{ t('chatgptPlan.save') }}</Button>
      <Button v-if="status.authorized && !usingPlan && status.provider === 'api'"
              class="sm:ml-auto" variant="ghost" :disabled="busy" @click="disconnect">
        {{ t('chatgptPlan.disconnect') }}
      </Button>
      <span v-else-if="status.authorized && status.provider === 'chatgpt'" class="text-xs text-muted-foreground">
        {{ t('chatgptPlan.switchFirst') }}
      </span>
    </CardFooter>
  </Card>
</template>
