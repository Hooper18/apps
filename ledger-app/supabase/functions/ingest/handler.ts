// 自动记账入口的请求处理。数据库访问全部走 Db 接口：线上由 index.ts 用 service role 实现，
// 测试里用内存假库。除了 ./logic.ts 不能有别的 import。

import {
  describeTx,
  learnRules,
  normalizeRequest,
  pickCategory,
  type CategoryLite,
  type TxLite,
} from './logic.ts'

/** 写进 transactions 的一行。 */
export interface IngestRow {
  id: string
  user_id: string
  type: string
  amount: number
  currency: string
  category_id: string
  description: string | null
  date: string
  exchange_rate: number | null
  source: string
  external_id: string | null
  merchant: string | null
  needs_review: boolean
  created_at: string
  updated_at: string
}

/** 一台设备的推送订阅。 */
export interface PushSubscriptionRow {
  id: string
  endpoint: string
  p256dh: string
  auth: string
}

export interface Db {
  findUserByTokenHash(hash: string): Promise<{ user_id: string; token_id: string } | null>
  touchToken(tokenId: string): Promise<void>
  listCategories(userId: string): Promise<CategoryLite[]>
  listRules(userId: string): Promise<Array<{ merchant_key: string; category_id: string }>>
  findExistingExternalIds(userId: string, source: string, ids: string[]): Promise<string[]>
  insertTransaction(row: IngestRow): Promise<{ status: 'inserted' } | { status: 'duplicate' } | { status: 'error'; error: string }>
  listTransactionsBetween(userId: string, from: string, to: string): Promise<TxLite[]>
  upsertRules(userId: string, rules: Array<{ merchant_key: string; category_id: string }>): Promise<void>
  /** 1 人民币 = 多少该币种（和客户端 exchange_rate 的含义一致）。拿不到返回 null。 */
  getRate(currency: string): Promise<number | null>
  listPushSubscriptions(userId: string): Promise<PushSubscriptionRow[]>
  /** 发一条推送。gone = 这个订阅已经失效（设备取消了或过期了），应该删掉。 */
  sendPush(sub: PushSubscriptionRow, text: string): Promise<'ok' | 'gone' | 'error'>
  deletePushSubscription(id: string): Promise<void>
}

/** 一个请求里各类调用累计花了多少毫秒。index.ts 放进回话的 timing，电脑同步记进日志，查「付完多久收到提醒」时间花在哪。 */
export interface Spent {
  db: number
  push: number
  rate: number
}

/**
 * 给 Db 的每个方法包一层计时：发推送算 push，查汇率算 rate，其余（查库写库）都算 db。结果和报错原样传回。
 * 同一类调用重叠时（一起发出去的几次查库）算墙上时间：从第一次开始忙到最后一次结束，不把几次加起来。
 * 用 Proxy 包：类写的 Db（方法里用 this）照样能用，以后 Db 加了方法也自动计时。
 */
export function timeDb(base: Db, spent: Spent, clock: () => number = () => performance.now()): Db {
  const running: Spent = { db: 0, push: 0, rate: 0 }
  const busySince: Spent = { db: 0, push: 0, rate: 0 }
  return new Proxy(base, {
    get(target, prop, receiver) {
      const value = Reflect.get(target, prop, receiver)
      if (typeof value !== 'function') return value
      const bucket: keyof Spent = prop === 'sendPush' ? 'push' : prop === 'getRate' ? 'rate' : 'db'
      return async (...args: unknown[]) => {
        if (running[bucket]++ === 0) busySince[bucket] = clock()
        try {
          return await value.apply(target, args)
        } finally {
          if (--running[bucket] === 0) spent[bucket] += clock() - busySince[bucket]
        }
      }
    },
  })
}

/** 回话里的 timing：都取整到毫秒；cold_boot_ms 只在这个后台实例接的第一个请求里有。 */
export function timingBody(totalMs: number, coldBootMs: number | null, spent: Spent): Record<string, number> {
  const out: Record<string, number> = {
    total_ms: Math.round(totalMs),
    db_ms: Math.round(spent.db),
    push_ms: Math.round(spent.push),
    rate_ms: Math.round(spent.rate),
  }
  if (coldBootMs !== null) out.cold_boot_ms = Math.round(coldBootMs)
  return out
}

export interface IngestRequest {
  method: string
  header(name: string): string | null
  body: unknown
}

export interface IngestResponse {
  status: number
  body: Record<string, unknown>
}

interface ItemResult {
  id?: string
  external_id: string | null
  status: 'inserted' | 'duplicate' | 'error'
  category?: string
  needs_review?: boolean
  error?: string
}

/** 推送里带的内容。客户端的 push-sw.js 按这个结构显示通知、处理点击。 */
export interface PushPayload {
  title: string
  body: string
  /** 点通知后打开的地址。单笔是 /?confirm=<流水 id>，客户端据此弹出确认页。 */
  url: string
  tag: string
}

/** 一次请求里新入账超过这么多笔，就合并成一条汇总推送，免得手机连着响。 */
const MAX_SINGLE_PUSHES = 3

export async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('')
}

function readToken(req: IngestRequest): string | null {
  const direct = req.header('x-ledger-token')
  if (direct && direct.trim()) return direct.trim()
  const auth = req.header('authorization')
  const m = auth ? auth.match(/^Bearer\s+(.+)$/i) : null
  return m ? m[1].trim() : null
}

function money(amount: number): string {
  return amount.toFixed(2)
}

interface Inserted {
  id: string
  category: string
  amount: number
  currency: string
  merchant: string
  note: string
}

export function buildPushPayloads(inserted: Inserted[]): PushPayload[] {
  if (inserted.length === 0) return []
  if (inserted.length > MAX_SINGLE_PUSHES) {
    return [{ title: `自动记了 ${inserted.length} 笔`, body: '点开逐笔确认', url: '/', tag: 'ledger-batch' }]
  }
  return inserted.map((r) => ({
    title: `已记 ${r.currency} ${money(r.amount)} · ${r.category}`,
    body: [[r.merchant, r.note].filter((s) => s).join(' · '), '点开确认或修改'].filter((s) => s).join('，'),
    url: `/?confirm=${r.id}`,
    tag: `ledger-${r.id}`,
  }))
}

/**
 * 给这个用户的每台已订阅设备发推送。任何失败都不影响入账，只在返回值里报个数。
 * subs 是早就发出去的「读订阅」（和别的查库一起发的）；null 表示读不到订阅表（比如 004 迁移还没跑），当作没有订阅。
 */
async function pushAll(db: Db, subs: Promise<PushSubscriptionRow[] | null>, payloads: PushPayload[]): Promise<number> {
  if (payloads.length === 0) return 0
  const list = await subs
  if (!list) return 0
  let sent = 0
  for (const sub of list) {
    for (const payload of payloads) {
      let outcome: 'ok' | 'gone' | 'error'
      try {
        outcome = await db.sendPush(sub, JSON.stringify(payload))
      } catch {
        outcome = 'error'
      }
      if (outcome === 'ok') sent += 1
      if (outcome === 'gone') {
        try {
          await db.deletePushSubscription(sub.id)
        } catch {
          // 删不掉下次再删
        }
        break // 这台设备的订阅没了，后面的也不用发
      }
    }
  }
  return sent
}

export async function handleIngest(req: IngestRequest, db: Db, now: Date): Promise<IngestResponse> {
  if (req.method !== 'POST') return { status: 405, body: { ok: false, error: 'method_not_allowed' } }

  const token = readToken(req)
  if (!token) return { status: 401, body: { ok: false, error: 'missing_token' } }
  const who = await db.findUserByTokenHash(await sha256Hex(token))
  if (!who) return { status: 401, body: { ok: false, error: 'bad_token' } }

  const parsed = normalizeRequest(req.body, now)
  if (!parsed.ok) return { status: 400, body: { ok: false, error: parsed.error } }

  if (parsed.mode === 'learn') {
    const [, categories, ruleRows] = await Promise.all([
      db.touchToken(who.token_id),
      db.listCategories(who.user_id),
      db.listRules(who.user_id),
    ])
    const items = parsed.learnItems
    if (items.length === 0) return { status: 200, body: { ok: true, learned: 0 } }
    const dates = items.map((i) => i.date).sort()
    const history = await db.listTransactionsBetween(who.user_id, dates[0], dates[dates.length - 1])
    const learned = learnRules(items, history, categories, new Set(ruleRows.map((r) => r.merchant_key)))
    if (learned.length) await db.upsertRules(who.user_id, learned)
    return { status: 200, body: { ok: true, learned: learned.length } }
  }

  // 用户要付完几秒内收到提醒（2026-12-09）：后台每查一次库要 0.1～0.4 秒，互不依赖的几件事一起发出去——
  // 记令牌使用时间、读类目、读商户记忆、查哪些交易号已经记过、读推送订阅、查汇率（人民币以外的币种）。
  const ids = parsed.items.flatMap((i) => (i.ok && i.external_id ? [i.external_id] : []))
  const currencies = [...new Set(parsed.items.flatMap((i) => (i.ok && i.currency !== 'CNY' ? [i.currency] : [])))]
  const rates = new Map(
    currencies.map((c) => [c, db.getRate(c).then((rate) => (rate && rate > 0 ? rate : null), () => null)] as const),
  )
  const subs = db.listPushSubscriptions(who.user_id).then(
    (rows) => rows,
    () => null,
  )
  const [, categories, ruleRows, existing] = await Promise.all([
    db.touchToken(who.token_id),
    db.listCategories(who.user_id),
    db.listRules(who.user_id),
    ids.length ? db.findExistingExternalIds(who.user_id, parsed.source, ids) : Promise.resolve([] as string[]),
  ])

  const rules = new Map(ruleRows.map((r) => [r.merchant_key, r.category_id]))
  const categoryName = new Map(categories.map((c) => [c.id, c.name]))
  const seen = new Set(existing)

  async function rateFor(currency: string): Promise<number | null> {
    if (currency === 'CNY') return null // 和本位币相同，不存快照
    return (await rates.get(currency)) ?? null
  }

  const results: ItemResult[] = []
  const inserted: Inserted[] = []

  for (const item of parsed.items) {
    if (!item.ok) {
      results.push({ external_id: item.external_id, status: 'error', error: item.error })
      continue
    }
    if (item.external_id && seen.has(item.external_id)) {
      results.push({ external_id: item.external_id, status: 'duplicate' })
      continue
    }
    const picked = pickCategory({ type: item.type, merchant: item.merchant, hint: item.category_hint }, categories, rules)
    if (!picked) {
      results.push({ external_id: item.external_id, status: 'error', error: 'no_category' })
      continue
    }
    const row: IngestRow = {
      id: crypto.randomUUID(),
      user_id: who.user_id,
      type: item.type,
      amount: item.amount,
      currency: item.currency,
      category_id: picked.category_id,
      description: describeTx(item.merchant, item.note),
      date: item.date,
      exchange_rate: await rateFor(item.currency),
      source: parsed.source,
      external_id: item.external_id,
      merchant: item.merchant || null,
      // 自动记的每一笔都等用户看一眼（确认金额、类目，或者 AA），确认后客户端把它清掉
      needs_review: true,
      created_at: item.occurred_at,
      updated_at: now.toISOString(),
    }
    const outcome = await db.insertTransaction(row)
    if (outcome.status === 'error') {
      results.push({ external_id: item.external_id, status: 'error', error: outcome.error })
      continue
    }
    if (item.external_id) seen.add(item.external_id)
    if (outcome.status === 'duplicate') {
      results.push({ external_id: item.external_id, status: 'duplicate' })
      continue
    }
    const category = categoryName.get(picked.category_id) ?? ''
    results.push({ id: row.id, external_id: item.external_id, status: 'inserted', category, needs_review: true })
    inserted.push({ id: row.id, category, amount: item.amount, currency: item.currency, merchant: item.merchant, note: item.note })
  }

  const insertedCount = inserted.length
  const duplicates = results.filter((r) => r.status === 'duplicate').length
  const errors = results.filter((r) => r.status === 'error').length

  let message: string
  if (parsed.items.length === 1) {
    const one = inserted[0]
    if (one) {
      message = ['已记', one.category, `${one.currency} ${money(one.amount)}`, one.merchant].filter((s) => s).join(' ')
    } else if (duplicates) {
      message = '这笔已经记过了'
    } else {
      message = `没记上：${results[0]?.error ?? 'unknown'}`
    }
  } else {
    const parts = [`新入账 ${insertedCount} 笔`]
    if (duplicates) parts.push(`已存在 ${duplicates} 笔`)
    if (errors) parts.push(`失败 ${errors} 笔`)
    message = parts.join('，')
  }

  const pushed = await pushAll(db, subs, buildPushPayloads(inserted))

  return { status: 200, body: { ok: true, inserted: insertedCount, duplicates, errors, pushed, results, message } }
}
