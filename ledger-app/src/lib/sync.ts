import type { SupabaseClient } from '@supabase/supabase-js'
import { supabase } from './supabase'
import * as outbox from './outbox'
import type { OutboxEntry } from './outbox'
import { showToast } from './toast'

// 同步引擎：负责把 outbox 里的本地写操作冲到 Supabase，并在适当时机
// 让所有数据 hook 重新拉取最新数据。
//
// 触发顺序：push 先 pull 后。push 完了再 pull 才能保证服务端数据包括
// 刚刚推上去的本地写入。
//
// hooks 不直接调 supabase 拉数据 —— 而是订阅 ledger:sync-trigger 事件，
// 由这里在合适时机统一派发，避免 hooks 各自重复拉 + 时序乱掉。

const REFRESH_EVENT = 'ledger:sync-trigger'
const STATE_EVENT = 'ledger:sync-state'

export type SyncState = 'idle' | 'pushing' | 'pulling'

let currentState: SyncState = 'idle'
let inFlight: Promise<void> | null = null

function setState(s: SyncState) {
  currentState = s
  window.dispatchEvent(new CustomEvent(STATE_EVENT, { detail: s }))
}

export function getSyncState(): SyncState {
  return currentState
}

export function subscribeSyncState(cb: (s: SyncState) => void): () => void {
  const handler = (e: Event) => cb((e as CustomEvent).detail as SyncState)
  window.addEventListener(STATE_EVENT, handler)
  return () => window.removeEventListener(STATE_EVENT, handler)
}

/**
 * 触发所有数据 hook 重新拉取（hook 里要 useEffect 订阅这个事件）。
 */
export function triggerRefresh(): void {
  window.dispatchEvent(new CustomEvent(REFRESH_EVENT))
}

export function subscribeRefresh(cb: () => void): () => void {
  window.addEventListener(REFRESH_EVENT, cb)
  return () => window.removeEventListener(REFRESH_EVENT, cb)
}

/**
 * 把单条 outbox 记录冲到 Supabase。返回 true 表示成功 / 服务端已同步。
 * 4xx 视为"失败但不应重试"（数据问题，重试也救不回来），返回 true 让
 * 队列把它移除避免一直堵在前面卡后面的请求。
 * 没连上（status 0）和服务端临时故障（5xx）返回 false，留着下次再发。
 */
async function flushOne(entry: OutboxEntry): Promise<boolean> {
  // outbox 里的表名和行是运行时才知道的（而且不是每张表都有 id 列，比如 merchant_rules），
  // 所以这里不走按表生成的类型。
  const table = () => (supabase as unknown as SupabaseClient).from(entry.table)
  try {
    if (entry.op === 'insert' && entry.row) {
      const { error, status } = await table().insert(entry.row)
      if (error) return classifyError(entry, error, status)
      return true
    }
    if (entry.op === 'update' && entry.row && entry.rowId) {
      const { error, status } = await table()
        .update(entry.row)
        .eq('id', entry.rowId)
      if (error) return classifyError(entry, error, status)
      return true
    }
    if (entry.op === 'upsert' && entry.row) {
      const { error, status } = await table()
        .upsert(entry.row, entry.onConflict ? { onConflict: entry.onConflict } : undefined)
      if (error) return classifyError(entry, error, status)
      return true
    }
    if (entry.op === 'delete' && entry.rowId) {
      const { error, status } = await table()
        .delete()
        .eq('id', entry.rowId)
      if (error) return classifyError(entry, error, status)
      return true
    }
    // 不认识的 op，直接 drop 避免堵队列
    return true
  } catch {
    // 网络异常 / fetch 抛错；保留重试
    return false
  }
}

type DbError = { message?: string; code?: string; details?: string | null; hint?: string | null }

/**
 * 插入撞上的是主键：说明这一行上次其实已经写进去了，只是 App 没收到回复
 * （刚记完就切到后台 / 被系统杀掉 / 回复路上断网），这条留在队列里又发了一次。
 * 主键是本地生成的 UUID，撞主键只可能是「同一行已经在了」。
 * PostgREST 会在 details 里写 `Key (id)=(…) already exists.`，message 里写约束名 `xxx_pkey`。
 */
export function isReplayedInsert(entry: OutboxEntry, err: DbError): boolean {
  if (entry.op !== 'insert' || err.code !== '23505') return false
  return (err.details ?? '').startsWith('Key (id)=') || /_pkey"/.test(err.message ?? '')
}

/**
 * 暂时性失败，留着下次再发：
 * - status 0：fetch 本身失败（没网、信号差、超时、App 被切到后台），supabase-js 给的 code 是空的，
 *   message 是 `TypeError: <浏览器原话>`——Chrome 是 Failed to fetch，iPhone 的 Safari 是 Load failed。
 * - 5xx：网关出错、数据库暂时连不上之类，过一会儿再发就好。
 * 拿不到 status 时只能看原话。
 */
export function isTransient(err: DbError, status?: number): boolean {
  if (status === 0 || (typeof status === 'number' && status >= 500)) return true
  const msg = (err.message ?? '').toLowerCase()
  return msg.includes('failed to fetch') || msg.includes('network') || msg.includes('load failed')
}

function classifyError(entry: OutboxEntry, err: DbError, status?: number): boolean {
  // 网络没通 / 服务端临时故障：保留重试。
  // 业务错误（4xx：PGRST 系列、约束违反等）则视为已确认失败，直接出队避免堵后续，
  // 同时弹一个 toast 让用户感知（这条数据没存上）。
  if (isTransient(err, status)) return false
  // 重发的插入：数据早就在服务端了，当成功出队，不弹「同步被拒」吓人。
  if (isReplayedInsert(entry, err)) return true
  // 把完整错误丢进 console，让用户在 DevTools 看具体哪个约束失败（PG 的
  // check_violation 23514 会带 constraint name；FK 23503 会带表名等）。
  console.error('[sync] outbox entry rejected by supabase', err)
  const reason = err.code ?? err.message ?? '未知错误'
  // 6 秒让用户读得清；ToastHost 允许点击提前关。
  showToast(`同步被拒：${reason}`, { durationMs: 6000 })
  return true
}

/**
 * 顺序刷 outbox 队列。失败的留在原位，下次再试。
 * 至少有一条成功推送时，清掉 supabase-api 的 SW 缓存 —— 因为接下来
 * pull 用 NetworkFirst，网络慢时会 timeout 回退到旧缓存（里面不含刚
 * push 的数据），UI 会被旧数据覆盖，看起来"同步按钮没用"。
 */
export async function pushOutbox(): Promise<void> {
  setState('pushing')
  let pushedAny = false
  try {
    // 复制 list，因为期间可能有新条目入队
    const snapshot = outbox.list()
    for (const entry of snapshot) {
      const ok = await flushOne(entry)
      if (ok) {
        outbox.remove(entry.id)
        pushedAny = true
      } else {
        outbox.bumpRetry(entry.id)
        // 一旦遇到网络失败，停止后续尝试 —— 网都断了再发也是徒劳
        break
      }
    }
  } finally {
    setState('idle')
  }
  if (pushedAny) {
    await invalidateSupabaseCache()
  }
}

/**
 * 清掉 Workbox runtime cache 里的 supabase-api。push 完成后调一次，
 * 强迫接下来的 pull 走真网络拿到包含刚 push 的最新数据。
 */
async function invalidateSupabaseCache(): Promise<void> {
  if (typeof caches === 'undefined') return
  try {
    await caches.delete('supabase-api')
  } catch {
    // 不可用就算了，不影响主流程
  }
}

/**
 * 触发所有 hook 重新拉数据。
 */
export async function pullAll(): Promise<void> {
  setState('pulling')
  try {
    triggerRefresh()
    // 让 hooks 有机会响应这个事件并各自跑 reload；不阻塞返回
  } finally {
    // 状态立即回到 idle，hooks 自己内部 loading 才是数据的"是否在加载"
    setState('idle')
  }
}

/**
 * 一次完整的同步：先 push 再 pull。
 * 同一时刻只允许一个 sync 在跑，避免并发跑两次 push 把同一条记录提交两次。
 *
 * 注：清 inFlight 必须放在 IIFE 外的 .finally() 链上，**不能** 写成 IIFE 内
 * try/finally。原因：离线分支整个 IIFE 体里没有 await，会同步跑完，finally 里
 * `inFlight = null` 的赋值发生在外层 `inFlight = <iife>` 赋值之前；结果离线
 * 一跑完 inFlight 反被这个已 resolved 的 Promise 卡住，下次 sync 直接命中 if
 * (inFlight) return 永远不再推送。
 */
export async function sync(): Promise<void> {
  if (inFlight) return inFlight
  const work = (async () => {
    if (typeof navigator !== 'undefined' && !navigator.onLine) {
      // 离线：跳过 push（fetch 会被 fast-abort），只触发本地缓存读取
      return
    }
    await pushOutbox()
    await pullAll()
  })()
  inFlight = work
  work.finally(() => {
    if (inFlight === work) inFlight = null
  })
  return work
}
