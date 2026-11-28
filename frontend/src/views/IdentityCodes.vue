<template>
  <section class="page" data-testid="identity-codes-page">
    <header class="page-head">
      <div>
        <h2>样品身份对应表</h2>
        <p class="page-desc">
          样品编号到实物身份的唯一受控入口。同号样品按航次、站位和类型区分；无法区分的保留待核，
          不会被默认并成一份实物。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="migrate-preview" type="button" @click="migrate(true)">预览存量迁移</button>
        <button class="btn primary" data-testid="migrate" type="button" :disabled="busy" @click="migrate(false)">
          {{ busy ? '迁移中…' : '执行存量迁移' }}
        </button>
        <button class="btn" data-testid="rollback" type="button" :disabled="busy" @click="rollback">回滚最近一次</button>
      </div>
    </header>

    <p v-if="message" class="notice" data-testid="migration-message">{{ message }}</p>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">对应关系</span>
        <strong class="stat-value">{{ codes.length }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已核对</span>
        <strong class="stat-value">{{ countBy('已核对') }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">可能冲突（待核/歧义）</span>
        <strong class="stat-value">{{ countBy('待核对') + countBy('歧义待核') }}</strong>
      </article>
    </div>

    <h3>迁移回执</h3>
    <form class="receipt-query" @submit.prevent="loadReceipt">
      <label>
        申请单号
        <input v-model="requestId" data-testid="receipt-request-id" placeholder="如 4" />
      </label>
      <button class="btn" type="submit">查签收结论</button>
    </form>
    <div v-if="receipt" class="receipt" data-testid="receipt">
      <p><strong>{{ receipt.receipt_id || '暂无回执' }}</strong> · {{ receipt.status }}</p>
      <p v-if="receipt.summary">
        新建身份 {{ receipt.summary.created_identities }} · 挂接登记 {{ receipt.summary.linked_registry_rows }} ·
        回填申请 {{ receipt.summary.updated_requests }} · 待核 {{ (receipt.pending_review || []).length }}
      </p>
      <div v-if="(receipt.pending_review || []).length" class="pending">
        <p>待核项：</p>
        <ul>
          <li v-for="(item, index) in receipt.pending_review" :key="index">
            {{ item.样品编号 }}：{{ item.说明 }}
          </li>
        </ul>
      </div>
      <div v-if="signOffs.length" class="sign-off">
        <p>申请签收提示：</p>
        <ul>
          <li v-for="item in signOffs" :key="item.request_id">
            #{{ item.request_id }} {{ item.申请样品 }}：
            {{ item.可以沿原引用签收 ? '可沿原引用签收' : '暂不能签收' }}；
            {{ item.原因 || (item.还需补充 && item.还需补充.join('、')) || '—' }}
          </li>
        </ul>
      </div>
      <div v-if="receipt.sign_off" class="sign-off" data-testid="sign-off">
        <p>
          申请 #{{ receiptRequestId }}：
          <strong>{{ receipt.sign_off.可以沿原引用签收 ? '可沿原引用签收' : '暂不能签收' }}</strong>
        </p>
        <p v-if="receipt.sign_off.新身份编号">
          新身份 {{ receipt.sign_off.新身份编号 }} · 登记状态 {{ receipt.sign_off.登记状态 }}
        </p>
        <p v-else>原因：{{ receipt.sign_off.原因 }}</p>
        <p v-if="receipt.sign_off.还需补充 && receipt.sign_off.还需补充.length">
          还需补充：{{ receipt.sign_off.还需补充.join('、') }}
        </p>
        <p v-if="receipt.sign_off.旧号码及来源">
          旧号码：{{ receipt.sign_off.旧号码及来源.旧号码 }}（来源 {{ receipt.sign_off.旧号码及来源.来源 }}）
        </p>
      </div>
    </div>
    <p v-else class="page-desc">还没有迁移回执。</p>

    <table class="data-table">
      <thead>
        <tr>
          <th>样品编号</th><th>对应身份</th><th>类型</th><th>航次</th><th>站位</th>
          <th>状态</th><th>核对人</th><th>说明</th><th>操作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in codes" :key="String(row.id)" :data-testid="`code-${row.id}`" :data-status="row.状态">
          <td>{{ row.样品编号 }}</td>
          <td>{{ identityLabel(row.身份_id) }}</td>
          <td>{{ row.样品类型 || '—' }}</td>
          <td>{{ row.航次编号 || '—' }}</td>
          <td>{{ row.采集站位 || '—' }}</td>
          <td>{{ row.状态 }}</td>
          <td>{{ row.核对人 || '—' }}</td>
          <td>{{ row.说明 || '—' }}</td>
          <td>
            <button v-if="row.状态 !== '已核对'" class="link" type="button"
              :data-testid="`verify-${row.id}`" @click="verify(row)">补来源并核对</button>
            <span v-else>—</span>
          </td>
        </tr>
        <tr v-if="!codes.length">
          <td colspan="9" class="empty-state">还没有对应关系，先执行存量迁移或登记样品身份</td>
        </tr>
      </tbody>
    </table>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { fetchJson, request } from '@/api/client'

type CodeRow = {
  id: number
  样品编号: string
  身份_id: number
  样品类型?: string
  航次编号?: string
  采集站位?: string
  状态: string
  核对人?: string
  说明?: string
}

type SignOff = {
  request_id: number
  申请样品: string
  可以沿原引用签收: boolean
  原因?: string
  还需补充?: string[]
  新身份编号?: string
  登记状态?: string
  旧号码及来源?: { 旧号码: string; 来源: string }
}

type Receipt = {
  receipt_id?: string
  status: string
  summary?: {
    created_identities: number
    linked_registry_rows: number
    updated_requests: number
    pending_review: unknown[]
    deferred_requests: unknown[]
  }
  pending_review?: { 样品编号: string; 说明: string }[]
  requests?: (SignOff | string)[]
  sign_off?: SignOff
}

const codes = ref<CodeRow[]>([])
const identities = ref<Record<string, string>>({})
const receipt = ref<Receipt | null>(null)
const message = ref('')
const busy = ref(false)
const requestId = ref('')
const receiptRequestId = ref('')

const signOffs = computed<SignOff[]>(() =>
  (receipt.value?.requests || []).filter((item): item is SignOff => typeof item === 'object'),
)

function countBy(status: string): number {
  return codes.value.filter((row) => row.状态 === status).length
}

function identityLabel(id: number): string {
  return identities.value[String(id)] || `#${id}`
}

async function load() {
  try {
    const payload = await fetchJson<{ items: CodeRow[] }>('/api/sample-identity/codes')
    codes.value = payload.items
    const list = await fetchJson<{ items: { id: number; 身份编号: string }[] }>(
      '/api/sample_identity?size=200',
    )
    identities.value = Object.fromEntries(list.items.map((item) => [String(item.id), item.身份编号]))
    receipt.value = await fetchJson<Receipt>('/api/sample-identity/migration-receipt')
  } catch (error) {
    message.value = error instanceof Error ? error.message : '对应表读取失败'
  }
}

async function migrate(dryRun: boolean) {
  busy.value = true
  try {
    const response = await request(`/api/sample-identity/migrate?dry_run=${dryRun}`, { method: 'POST' })
    const result = await response.json()
    message.value = dryRun
      ? `预览：将新建 ${result.created_identities ?? 0} 个身份、回填 ${result.updated_requests ?? 0} 条申请`
      : `迁移完成：新建 ${result.created_identities ?? 0} 个身份、挂接 ${result.linked_registry_rows ?? 0} 条登记`
    await load()
  } catch (error) {
    message.value = error instanceof Error ? error.message : '迁移失败'
  } finally {
    busy.value = false
  }
}

async function loadReceipt() {
  const id = requestId.value.trim()
  if (!id) {
    message.value = '请先填写申请单号'
    return
  }
  try {
    const query = new URLSearchParams({ request_id: id }).toString()
    receipt.value = await fetchJson<Receipt>(`/api/sample-identity/migration-receipt?${query}`)
    receiptRequestId.value = id
  } catch (error) {
    message.value = error instanceof Error ? error.message : '回执读取失败'
  }
}

async function rollback() {
  busy.value = true
  try {
    const response = await request('/api/sample-identity/rollback', { method: 'POST' })
    const result = await response.json()
    message.value = result.message
    await load()
  } catch (error) {
    message.value = error instanceof Error ? error.message : '回滚失败'
  } finally {
    busy.value = false
  }
}

async function verify(row: CodeRow) {
  const station = window.prompt('补齐采集站位（必填）', row.采集站位 || '')
  if (station === null) return
  const cruise = window.prompt('补齐航次编号（可留空）', row.航次编号 || '') ?? ''
  try {
    const response = await request(`/api/sample-identity/codes/${row.id}/verify`, {
      method: 'POST',
      body: JSON.stringify({ values: { 采集站位: station, 航次编号: cruise, 核对人: '库管' } }),
    })
    const result = await response.json()
    message.value = result.message
    await load()
  } catch (error) {
    message.value = error instanceof Error ? error.message : '核对失败'
  }
}

onMounted(load)
</script>

<style scoped>
.receipt-query { display: flex; gap: 8px; align-items: flex-end; margin-bottom: 8px; font-size: 12px; color: var(--muted); }
.receipt-query label { display: flex; flex-direction: column; gap: 4px; }
.receipt-query input { border: 1px solid var(--border); border-radius: 6px; padding: 6px 8px; width: 120px; }
.notice { background: #eff6ff; border: 1px solid #bfdbfe; color: #1e3a8a; padding: 8px 12px; border-radius: 6px; font-size: 13px; }
.receipt { background: #fff; border: 1px solid var(--border); border-radius: 8px; padding: 10px 14px; margin-bottom: 12px; font-size: 13px; }
.pending ul, .sign-off ul { margin: 4px 0 8px; padding-left: 18px; }
</style>
