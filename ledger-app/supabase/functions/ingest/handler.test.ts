import { beforeEach, describe, expect, it } from 'vitest'
import { handleIngest, sha256Hex, timeDb, timingBody, type Db, type IngestRow, type PushSubscriptionRow, type Spent } from './handler.ts'
import type { CategoryLite, TxLite } from './logic.ts'

const TOKEN = 'lgr_test-token'
const NOW = new Date('2026-11-15T02:00:00Z')

const cats: CategoryLite[] = [
  { id: 'c-food', name: '三餐', type: 'expense', created_at: '2026-01-01T00:00:00Z' },
  { id: 'c-daily', name: '日用品', type: 'expense', created_at: '2026-01-02T00:00:00Z' },
  { id: 'c-other', name: '其它', type: 'expense', created_at: '2026-01-03T00:00:00Z' },
]

class FakeDb implements Db {
  tokenHash = ''
  touched: string[] = []
  categories = cats
  rules: Array<{ merchant_key: string; category_id: string }> = [{ merchant_key: 'DEMO CAFE', category_id: 'c-food' }]
  rows: IngestRow[] = []
  history: TxLite[] = []
  rates: Record<string, number> = { MYR: 0.61 }
  failInsert: string | null = null
  historyRange: [string, string] | null = null
  subs: PushSubscriptionRow[] = []
  pushes: Array<{ sub: string; payload: { title: string; body: string; url: string; tag: string } }> = []
  pushOutcome: Record<string, 'ok' | 'gone' | 'error' | 'throw'> = {}
  failListSubs = false

  async findUserByTokenHash(hash: string) {
    return hash === this.tokenHash ? { user_id: 'u1', token_id: 'tok1' } : null
  }
  async touchToken(id: string) {
    this.touched.push(id)
  }
  async listCategories() {
    return this.categories
  }
  async listRules() {
    return this.rules
  }
  async findExistingExternalIds(_user: string, source: string, ids: string[]) {
    return this.rows.filter((r) => r.source === source && r.external_id && ids.includes(r.external_id)).map((r) => r.external_id!)
  }
  async insertTransaction(row: IngestRow) {
    if (this.failInsert) return { status: 'error' as const, error: this.failInsert }
    if (row.external_id && this.rows.some((r) => r.source === row.source && r.external_id === row.external_id)) {
      return { status: 'duplicate' as const }
    }
    this.rows.push(row)
    return { status: 'inserted' as const }
  }
  async listTransactionsBetween(_user: string, from: string, to: string) {
    this.historyRange = [from, to]
    return this.history
  }
  async upsertRules(_user: string, rules: Array<{ merchant_key: string; category_id: string }>) {
    this.rules = [...this.rules, ...rules]
  }
  async getRate(currency: string) {
    return this.rates[currency] ?? null
  }
  async listPushSubscriptions() {
    if (this.failListSubs) throw new Error('relation "push_subscriptions" does not exist')
    return this.subs
  }
  async sendPush(sub: PushSubscriptionRow, text: string) {
    const outcome = this.pushOutcome[sub.id] ?? 'ok'
    if (outcome === 'throw') throw new Error('network down')
    if (outcome === 'ok') this.pushes.push({ sub: sub.id, payload: JSON.parse(text) })
    return outcome
  }
  async deletePushSubscription(id: string) {
    this.subs = this.subs.filter((s) => s.id !== id)
  }
}

let db: FakeDb

function req(body: unknown, headers: Record<string, string> = { authorization: `Bearer ${TOKEN}` }, method = 'POST') {
  return { method, header: (name: string) => headers[name.toLowerCase()] ?? null, body }
}

beforeEach(async () => {
  db = new FakeDb()
  db.tokenHash = await sha256Hex(TOKEN)
})

describe('sha256Hex', () => {
  it('matches the known digest', async () => {
    expect(await sha256Hex('abc')).toBe('ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad')
  })
})

describe('auth', () => {
  it('rejects a missing or wrong token', async () => {
    expect((await handleIngest(req({ amount: 5 }, {}), db, NOW)).status).toBe(401)
    expect((await handleIngest(req({ amount: 5 }, { authorization: 'Bearer lgr_nope' }), db, NOW)).status).toBe(401)
    expect(db.rows).toHaveLength(0)
  })

  it('accepts the token in x-ledger-token', async () => {
    const res = await handleIngest(req({ amount: 5 }, { 'x-ledger-token': TOKEN }), db, NOW)
    expect(res.status).toBe(200)
    expect(db.touched).toEqual(['tok1'])
  })

  it('only allows POST', async () => {
    expect((await handleIngest(req(null, {}, 'GET'), db, NOW)).status).toBe(405)
  })

  it('answers 400 for a malformed body', async () => {
    const res = await handleIngest(req({ source: 'wechat', items: [] }), db, NOW)
    expect(res.status).toBe(400)
    expect(res.body).toMatchObject({ ok: false, error: 'no_items' })
  })
})

describe('ingest', () => {
  const wechatItem = {
    external_id: 'tx-1',
    amount: '30.84',
    currency: 'CNY',
    merchant: 'DEMO CAFE',
    note: 'RM18.90',
    date: '2026-11-14',
    occurred_at: '2026-11-14T13:15:15+08:00',
    type: 'expense',
  }

  it('writes a row with the remembered category', async () => {
    const res = await handleIngest(req({ source: 'wechat', items: [wechatItem] }), db, NOW)
    expect(res.status).toBe(200)
    expect(res.body).toMatchObject({ ok: true, inserted: 1, duplicates: 0, errors: 0 })
    expect(db.rows).toEqual([
      {
        id: expect.stringMatching(/^[0-9a-f-]{36}$/),
        user_id: 'u1',
        type: 'expense',
        amount: 30.84,
        currency: 'CNY',
        category_id: 'c-food',
        description: 'DEMO CAFE · RM18.90',
        date: '2026-11-14',
        exchange_rate: null,
        source: 'wechat',
        external_id: 'tx-1',
        merchant: 'DEMO CAFE',
        needs_review: true,
        created_at: '2026-11-14T05:15:15.000Z',
        updated_at: NOW.toISOString(),
      },
    ])
  })

  it('does not write the same payment twice', async () => {
    await handleIngest(req({ source: 'wechat', items: [wechatItem] }), db, NOW)
    const res = await handleIngest(req({ source: 'wechat', items: [wechatItem, { ...wechatItem, external_id: 'tx-2' }] }), db, NOW)
    expect(res.body).toMatchObject({ ok: true, inserted: 1, duplicates: 1 })
    expect(db.rows.map((r) => r.external_id)).toEqual(['tx-1', 'tx-2'])
  })

  it('treats a repeated id inside one request as a duplicate', async () => {
    const res = await handleIngest(req({ source: 'wechat', items: [wechatItem, wechatItem] }), db, NOW)
    expect(res.body).toMatchObject({ inserted: 1, duplicates: 1 })
  })

  it('files an unknown merchant under 其它', async () => {
    const res = await handleIngest(req({ source: 'wechat', items: [{ ...wechatItem, merchant: 'NEW SHOP' }] }), db, NOW)
    expect(db.rows[0]).toMatchObject({ category_id: 'c-other', needs_review: true })
    expect(res.body).toMatchObject({ results: [{ external_id: 'tx-1', status: 'inserted', category: '其它', needs_review: true }] })
  })

  it('snapshots the exchange rate for a foreign-currency payment', async () => {
    await handleIngest(req({ source: 'applepay', amount: 'RM 12.50', merchant: 'Shell', category: '日用品' }), db, NOW)
    expect(db.rows[0]).toMatchObject({
      amount: 12.5,
      currency: 'MYR',
      exchange_rate: 0.61,
      category_id: 'c-daily',
      source: 'applepay',
      external_id: null,
      date: '2026-11-15',
    })
  })

  it('leaves the rate empty when it cannot be fetched', async () => {
    db.rates = {}
    await handleIngest(req({ source: 'applepay', amount: 'RM 12.50' }), db, NOW)
    expect(db.rows[0].exchange_rate).toBeNull()
  })

  it('reports per-item problems and still writes the good ones', async () => {
    const res = await handleIngest(req({ source: 'wechat', items: [{ amount: 'abc', external_id: 'bad' }, wechatItem] }), db, NOW)
    expect(res.status).toBe(200)
    expect(res.body).toMatchObject({ ok: true, inserted: 1, errors: 1 })
    expect((res.body as { results: unknown[] }).results[0]).toMatchObject({ external_id: 'bad', status: 'error', error: 'bad_amount' })
  })

  it('reports a database failure on the item', async () => {
    db.failInsert = 'boom'
    const res = await handleIngest(req({ source: 'wechat', items: [wechatItem] }), db, NOW)
    expect(res.body).toMatchObject({ ok: true, inserted: 0, errors: 1 })
    expect((res.body as { results: unknown[] }).results[0]).toMatchObject({ status: 'error', error: 'boom' })
  })

  it('says so when the user has no category to file under', async () => {
    db.categories = []
    const res = await handleIngest(req({ source: 'wechat', items: [wechatItem] }), db, NOW)
    expect((res.body as { results: unknown[] }).results[0]).toMatchObject({ status: 'error', error: 'no_category' })
  })

  it('gives a one-line message for a single item', async () => {
    const res = await handleIngest(req({ source: 'applepay', amount: 'RM 12.50', merchant: 'Shell', category: '日用品' }), db, NOW)
    expect((res.body as { message: string }).message).toBe('已记 日用品 MYR 12.50 Shell')
  })

  it('books an Alipay notice under 支付宝 and still asks for review even if 支付宝 has a remembered category', async () => {
    db.rules = [{ merchant_key: '支付宝', category_id: 'c-food' }]
    const res = await handleIngest(req({ source: 'alipay', text: '你有一笔12.00元的支出' }), db, NOW)
    expect(res.body).toMatchObject({ inserted: 1 })
    expect(db.rows[0]).toMatchObject({
      amount: 12,
      currency: 'CNY',
      exchange_rate: null,
      merchant: '支付宝',
      description: '支付宝',
      source: 'alipay',
      category_id: 'c-other',
      needs_review: true,
    })
  })

  it('summarises a batch', async () => {
    const res = await handleIngest(req({ source: 'wechat', items: [wechatItem, { ...wechatItem, external_id: 'tx-2' }] }), db, NOW)
    expect((res.body as { message: string }).message).toBe('新入账 2 笔')
  })
})

describe('push', () => {
  const item = (n: number) => ({
    external_id: `tx-${n}`,
    amount: '30.84',
    currency: 'CNY',
    merchant: 'DEMO CAFE',
    note: 'RM18.90',
    date: '2026-11-14',
    occurred_at: '2026-11-14T13:15:15+08:00',
  })
  const phone = { id: 's1', endpoint: 'https://push.example/1', p256dh: 'k', auth: 'a' }
  const laptop = { id: 's2', endpoint: 'https://push.example/2', p256dh: 'k', auth: 'a' }

  it('tells every subscribed device about each new row, pointing at its confirm page', async () => {
    db.subs = [phone, laptop]
    const res = await handleIngest(req({ source: 'wechat', items: [item(1)] }), db, NOW)
    expect(res.body).toMatchObject({ inserted: 1, pushed: 2 })
    expect(db.pushes.map((p) => p.sub)).toEqual(['s1', 's2'])
    const id = db.rows[0].id
    expect(db.pushes[0].payload).toEqual({
      title: '已记 CNY 30.84 · 三餐',
      body: 'DEMO CAFE · RM18.90，点开确认或修改',
      url: `/?confirm=${id}`,
      tag: `ledger-${id}`,
    })
    expect((res.body as { results: Array<{ id?: string }> }).results[0].id).toBe(id)
  })

  it('stays quiet for duplicates and failed items', async () => {
    db.subs = [phone]
    await handleIngest(req({ source: 'wechat', items: [item(1)] }), db, NOW)
    db.pushes = []
    const res = await handleIngest(req({ source: 'wechat', items: [item(1), { amount: 'abc' }] }), db, NOW)
    expect(res.body).toMatchObject({ inserted: 0, pushed: 0 })
    expect(db.pushes).toEqual([])
  })

  it('sends one summary instead of a burst when many rows land at once', async () => {
    db.subs = [phone]
    const res = await handleIngest(req({ source: 'wechat', items: [item(1), item(2), item(3), item(4)] }), db, NOW)
    expect(res.body).toMatchObject({ inserted: 4, pushed: 1 })
    expect(db.pushes).toHaveLength(1)
    expect(db.pushes[0].payload).toEqual({ title: '自动记了 4 笔', body: '点开逐笔确认', url: '/', tag: 'ledger-batch' })
  })

  it('drops a subscription the push service says is gone, and keeps going', async () => {
    db.subs = [phone, laptop]
    db.pushOutcome = { s1: 'gone' }
    const res = await handleIngest(req({ source: 'wechat', items: [item(1), item(2)] }), db, NOW)
    expect(res.body).toMatchObject({ inserted: 2, pushed: 2 })
    expect(db.subs.map((s) => s.id)).toEqual(['s2'])
    expect(db.pushes.map((p) => p.sub)).toEqual(['s2', 's2'])
  })

  it('never lets a push problem fail the booking', async () => {
    db.subs = [phone, laptop]
    db.pushOutcome = { s1: 'throw', s2: 'error' }
    const res = await handleIngest(req({ source: 'wechat', items: [item(1)] }), db, NOW)
    expect(res.status).toBe(200)
    expect(res.body).toMatchObject({ ok: true, inserted: 1, pushed: 0 })
    expect(db.rows).toHaveLength(1)

    db.failListSubs = true
    const again = await handleIngest(req({ source: 'wechat', items: [item(2)] }), db, NOW)
    expect(again.body).toMatchObject({ ok: true, inserted: 1, pushed: 0 })
  })

  it('does nothing when no device is subscribed', async () => {
    const res = await handleIngest(req({ source: 'wechat', items: [item(1)] }), db, NOW)
    expect(res.body).toMatchObject({ inserted: 1, pushed: 0 })
  })
})

describe('learn', () => {
  it('writes rules learned from hand-entered history and inserts nothing', async () => {
    db.history = [
      { date: '2026-10-03', amount: 4, currency: 'MYR', category_id: 'c-daily', type: 'expense', source: null },
      { date: '2026-10-02', amount: 24.47, currency: 'CNY', category_id: 'c-food', type: 'expense', source: null },
    ]
    const res = await handleIngest(
      req({
        mode: 'learn',
        items: [
          { merchant: 'Laundro', date: '2026-10-03', amount: '6.52', currency: 'CNY', alt_amount: '4.00', alt_currency: 'MYR' },
          { merchant: 'NOODLE BAR', date: '2026-10-02', amount: '24.47', currency: 'CNY' },
          { merchant: 'DEMO CAFE', date: '2026-10-02', amount: '24.47', currency: 'CNY' },
          { merchant: 'Nobody', date: '2026-09-01', amount: '1.00', currency: 'CNY' },
        ],
      }),
      db,
      NOW,
    )
    expect(res.status).toBe(200)
    expect(res.body).toMatchObject({ ok: true, learned: 2 })
    expect(db.rows).toHaveLength(0)
    expect(db.rules).toEqual([
      { merchant_key: 'DEMO CAFE', category_id: 'c-food' },
      { merchant_key: 'LAUNDRO', category_id: 'c-daily' },
      { merchant_key: 'NOODLE BAR', category_id: 'c-food' },
    ])
    expect(db.historyRange).toEqual(['2026-09-01', '2026-10-03'])
  })

  it('handles a learn request with nothing usable', async () => {
    const res = await handleIngest(req({ mode: 'learn', items: [{ merchant: '', date: 'x' }] }), db, NOW)
    expect(res.body).toMatchObject({ ok: true, learned: 0 })
  })
})

describe('timeDb', () => {
  const phone = { id: 's1', endpoint: 'https://push.example/1', p256dh: 'k', auth: 'a' }

  it('adds up the time per kind of call and passes results and errors through', async () => {
    let t = 0
    const stub = {
      async listCategories() {
        t += 30
        return cats
      },
      async sendPush() {
        t += 400
        return 'ok' as const
      },
      async getRate() {
        t += 50
        return 0.61
      },
      async touchToken() {
        t += 10
        throw new Error('boom')
      },
    } as unknown as Db
    const spent: Spent = { db: 0, push: 0, rate: 0 }
    const timed = timeDb(stub, spent, () => t)
    expect(await timed.listCategories('u1')).toBe(cats)
    expect(await timed.sendPush(phone, '{}')).toBe('ok')
    expect(await timed.getRate('MYR')).toBe(0.61)
    await expect(timed.touchToken('tok1')).rejects.toThrow('boom')
    expect(spent).toEqual({ db: 40, push: 400, rate: 50 })
  })

  it('keeps a class-based Db working (its methods use this) and times a whole ingest', async () => {
    db.subs = [phone]
    let t = 0
    const spent: Spent = { db: 0, push: 0, rate: 0 }
    const item = {
      external_id: 'tx-9',
      amount: '12.00',
      currency: 'CNY',
      merchant: 'DEMO CAFE',
      date: '2026-11-14',
      occurred_at: '2026-11-14T13:15:15+08:00',
    }
    const res = await handleIngest(req({ source: 'wechat', items: [item] }), timeDb(db, spent, () => (t += 1)), NOW)
    expect(res.body).toMatchObject({ inserted: 1, pushed: 1 })
    expect(db.rows).toHaveLength(1)
    expect(spent.push).toBe(1) // 每次调用前后各读一次时钟，时钟每读一次走 1
    expect(spent.db).toBeGreaterThan(0)
    expect(spent.rate).toBe(0) // 人民币不查汇率
  })
})

describe('timingBody', () => {
  it('rounds to whole milliseconds and reports a cold boot only when there was one', () => {
    expect(timingBody(812.4, null, { db: 301.6, push: 499.5, rate: 0 })).toEqual({
      total_ms: 812,
      db_ms: 302,
      push_ms: 500,
      rate_ms: 0,
    })
    expect(timingBody(812.4, 640.2, { db: 0, push: 0, rate: 0 })).toMatchObject({ cold_boot_ms: 640 })
  })
})

describe('speed', () => {
  // 2026-12-09 实测：后台每查一次库要 0.1～0.4 秒，一笔付款原来要一次等一次查 7 次
  it('sends the independent database reads together instead of one after another', async () => {
    const started: string[] = []
    let release!: () => void
    const gate = new Promise<void>((resolve) => (release = resolve))
    let timedOut = false
    const timer = setTimeout(() => {
      timedOut = true
      release()
    }, 300)
    const together = ['touchToken', 'listCategories', 'listRules', 'findExistingExternalIds', 'listPushSubscriptions']
    for (const name of together) {
      const original = (db as unknown as Record<string, (...a: unknown[]) => Promise<unknown>>)[name].bind(db)
      ;(db as unknown as Record<string, unknown>)[name] = async (...args: unknown[]) => {
        started.push(name)
        if (started.length === together.length) release()
        await gate // 一次等一次的话，第一次就卡在这里，要等 300 毫秒超时才放行
        return original(...args)
      }
    }
    db.subs = [{ id: 's1', endpoint: 'https://push.example/1', p256dh: 'k', auth: 'a' }]
    const item = {
      external_id: 'tx-fast',
      amount: '9.90',
      currency: 'CNY',
      merchant: 'DEMO CAFE',
      date: '2026-11-14',
      occurred_at: '2026-11-14T13:15:15+08:00',
    }
    const res = await handleIngest(req({ source: 'wechat', items: [item] }), db, NOW)
    clearTimeout(timer)
    expect(timedOut).toBe(false)
    expect([...started].sort()).toEqual([...together].sort())
    expect(res.body).toMatchObject({ inserted: 1, pushed: 1 })
  })

  it('looks up the exchange rate at the same time as the database reads', async () => {
    let rateStartedBeforeReadsFinished = false
    let readsDone = false
    const listRules = db.listRules.bind(db)
    db.listRules = async () => {
      await new Promise((resolve) => setTimeout(resolve, 20))
      readsDone = true
      return listRules()
    }
    const getRate = db.getRate.bind(db)
    db.getRate = async (currency: string) => {
      rateStartedBeforeReadsFinished = !readsDone
      return getRate(currency)
    }
    const item = { external_id: 'tx-myr', amount: '4.00', currency: 'MYR', merchant: 'NEW SHOP', date: '2026-11-14', occurred_at: '2026-11-14T13:15:15+08:00' }
    const res = await handleIngest(req({ source: 'tng', items: [item] }), db, NOW)
    expect(res.body).toMatchObject({ inserted: 1 })
    expect(db.rows[0].exchange_rate).toBe(0.61)
    expect(rateStartedBeforeReadsFinished).toBe(true)
  })

  it('counts overlapping calls of the same kind once: wall time, not the sum', async () => {
    let t = 0
    let finishCategories!: () => void
    let finishRules!: () => void
    const stub = {
      listCategories: () => new Promise((resolve) => (finishCategories = () => resolve(cats))),
      listRules: () => new Promise((resolve) => (finishRules = () => resolve([]))),
    } as unknown as Db
    const spent: Spent = { db: 0, push: 0, rate: 0 }
    const timed = timeDb(stub, spent, () => t)
    const a = timed.listCategories('u1') // t = 0 开始
    t = 10
    const b = timed.listRules('u1') // t = 10 开始
    t = 100
    finishCategories()
    await a // t = 100 结束，listRules 还在跑
    t = 150
    finishRules()
    await b // t = 150 结束
    expect(spent.db).toBe(150) // 从 0 忙到 150；不是 100 + 140
  })
})
