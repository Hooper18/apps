import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

type Call = { method: string; args: unknown[] }

const supaState = vi.hoisted(() => ({
  // 服务端的全部行（已按服务端排序排好）；每次请求按 range 切一页
  rows: [] as Array<Record<string, unknown>>,
  // 从第几行起的那一页返回错误
  failFrom: null as number | null,
  // 每次请求（每个 from(...) 开始的链）调用过的方法
  requests: [] as Array<Array<{ method: string; args: unknown[] }>>,
}))

vi.mock('../lib/supabase', () => {
  // 和 PostgREST 一样只回 select 里写了的列：`categories(name, icon)` 这种嵌套的按外层名字算
  function pickColumns(cols: string, row: Record<string, unknown>) {
    if (cols.trim() === '*') return row
    const names = cols
      .split(/,(?![^(]*\))/)
      .map((c) => c.trim().replace(/\(.*\)$/s, ''))
    return Object.fromEntries(names.map((n) => [n, row[n]]))
  }

  function makeBuilder(calls: Call[]) {
    let cols = '*'
    // 没调 range 时和 PostgREST 一样：从第 0 行起，最多回 max_rows（1000）行
    let offset = 0
    let limit = Number.POSITIVE_INFINITY
    function record(method: string, args: unknown[]) {
      calls.push({ method, args })
      return builder
    }
    const builder = {
      select(c: string) {
        cols = c
        return record('select', [c])
      },
      eq: (...a: unknown[]) => record('eq', a),
      gte: (...a: unknown[]) => record('gte', a),
      lt: (...a: unknown[]) => record('lt', a),
      lte: (...a: unknown[]) => record('lte', a),
      order: (...a: unknown[]) => record('order', a),
      range(from: number, to: number) {
        offset = from
        limit = to - from + 1
        return record('range', [from, to])
      },
      then(resolve: (v: unknown) => unknown, reject?: (e: unknown) => unknown) {
        return Promise.resolve()
          .then(() => {
            if (supaState.failFrom === offset) return { data: null, error: { message: 'page failed' } }
            const page = supaState.rows.slice(offset, offset + Math.min(limit, 1000))
            return { data: page.map((r) => pickColumns(cols, r)), error: null }
          })
          .then(resolve, reject)
      },
    }
    return builder
  }

  return {
    supabase: {
      from(table: string) {
        const calls: Call[] = [{ method: 'from', args: [table] }]
        supaState.requests.push(calls)
        return makeBuilder(calls)
      },
    },
  }
})

import { exportTransactionsCsv } from './exportCsv'

/** n 笔假流水，按「新 → 旧」排好，t0 最新。 */
function makeRows(n: number) {
  const newest = Date.UTC(2026, 11, 9, 12)
  return Array.from({ length: n }, (_, i) => {
    const at = new Date(newest - i * 6 * 3_600_000).toISOString()
    return {
      id: `t${i}`,
      type: 'expense',
      amount: 1,
      currency: 'CNY',
      description: `row ${i}`,
      date: at.slice(0, 10),
      exchange_rate: null,
      created_at: at,
      categories: { name: '其它', icon: 'x' },
    }
  })
}

const created: Blob[] = []

beforeEach(() => {
  supaState.rows = []
  supaState.failFrom = null
  supaState.requests = []
  created.length = 0
  // jsdom 没有 createObjectURL；顺便把生成的文件留下来看内容
  URL.createObjectURL = vi.fn((b: Blob | MediaSource) => {
    created.push(b as Blob)
    return 'blob:fake'
  })
  URL.revokeObjectURL = vi.fn()
  // jsdom 不支持下载，点链接会报「Not implemented: navigation」
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('exportTransactionsCsv', () => {
  it('exports every row, not just the first 1000', async () => {
    supaState.rows = makeRows(1265)
    const res = await exportTransactionsCsv({ userId: 'user-1', baseCurrency: 'CNY', range: 'all' })
    expect(res).toEqual({ success: true, rowCount: 1265 })
    expect(created).toHaveLength(1)
    const lines = (await created[0].text()).split('\n')
    // 表头 + 每笔一行
    expect(lines).toHaveLength(1 + 1265)
    // 最旧的那笔也在，而且只出现一次
    expect(lines[lines.length - 1]).toContain('row 1264')
    expect(lines.filter((l) => l.endsWith(',row 999'))).toHaveLength(1)
  })

  it('keeps the user and date filters and a stable order on every page', async () => {
    supaState.rows = makeRows(1265)
    await exportTransactionsCsv({
      userId: 'user-1',
      baseCurrency: 'CNY',
      range: 'custom',
      customFrom: '2026-01-01',
      customTo: '2026-12-31',
    })
    expect(supaState.requests).toHaveLength(2)
    for (const calls of supaState.requests) {
      expect(calls).toEqual(
        expect.arrayContaining([
          { method: 'eq', args: ['user_id', 'user-1'] },
          { method: 'gte', args: ['date', '2026-01-01'] },
          { method: 'lte', args: ['date', '2026-12-31'] },
        ]),
      )
      const orderCols = calls.filter((c) => c.method === 'order').map((c) => c.args[0])
      expect(orderCols).toEqual(['date', 'created_at', 'id'])
    }
  })

  it('reports the error and downloads nothing when a later page fails', async () => {
    supaState.rows = makeRows(1265)
    supaState.failFrom = 1000
    const res = await exportTransactionsCsv({ userId: 'user-1', baseCurrency: 'CNY', range: 'all' })
    expect(res).toEqual({ success: false, error: 'page failed' })
    // 不能给用户一份只有一半的文件
    expect(created).toHaveLength(0)
  })

  it('reports zero rows without downloading when there is nothing to export', async () => {
    const res = await exportTransactionsCsv({ userId: 'user-1', baseCurrency: 'CNY', range: 'thisMonth' })
    expect(res).toEqual({ success: true, rowCount: 0 })
    expect(created).toHaveLength(0)
  })
})
