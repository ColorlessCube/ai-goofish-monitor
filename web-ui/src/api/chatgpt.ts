import { http } from '@/lib/http'

export interface AnalysisConfig {
  provider: 'api' | 'chatgpt'
  model: string
  daily_limit: number
}

export interface AnalysisStatus extends AnalysisConfig {
  authorized: boolean
  needs_rebind: boolean
  used_today: number
  expires_at: number | null
  blocked_until: number | null
}

export interface PlanModel {
  slug: string
  display_name: string
}

const endpoint = '/api/settings/chatgpt'

export function getAnalysisStatus(): Promise<AnalysisStatus> {
  return http(endpoint, { cache: 'no-store' })
}

export function listPlanModels(): Promise<{ models: PlanModel[] }> {
  return http(`${endpoint}/models`, { cache: 'no-store' })
}

export function testPlanModel(model: string): Promise<{ ok: boolean }> {
  return http(`${endpoint}/test`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model }),
  })
}

export function saveAnalysisConfig({ provider, model, daily_limit }: AnalysisConfig): Promise<AnalysisStatus> {
  return http(endpoint, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, model, daily_limit }),
  })
}

export function disconnectPlan(): Promise<{ revoked: boolean }> {
  return http(`${endpoint}/disconnect`, {
    method: 'POST',
    headers: { 'X-Goofish-Action': 'disconnect' },
  })
}
