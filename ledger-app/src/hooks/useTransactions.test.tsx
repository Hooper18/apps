import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const supaState = vi.hoisted(() => ({
  // data 是服务端的全部行（已按服务端排序排好），每次请求按 range 切出一页回给调用方
  selectResult: { data: null as unknown[] | null, error: null as unknown },
  filters: [] as Array<{ method: string; args: unknown[] }>,
  // 模拟 PostgREST 的 max_rows：一次请求最多回这么多行，没带 range 也一样（生产项目是 1000）
  maxRows: 1000,
  // 从第几行起的那一页返回错误（模拟翻到第二页时断网）
  failFrom: null as number | null,
  // 每回完一页调一次（模拟两页之间别处又记了一笔）
  afterPage: null as ((from: number) => void) | null,
}))

vi.mock('../lib/supabase', () => {
  function makeBuilder() {
    // 没调 range 时和 PostgREST 一样：从第 0 行起，最多回 max_rows 行
    let offset = 0
    let limit = Number.POSITIVE_INFINITY
    function respond() {
      if (supaState.selectResult.error) return { data: null, error: supaState.selectResult.error }
      if (supaState.failFrom === offset) return { data: null, error: { message: 'page failed' } }
      const all = supaState.selectResult.data ?? []
      const page = all.slice(offset, offset + Math.min(limit, supaState.maxRows))
      supaState.afterPage?.(offset)
      return { data: page, error: null }
    }
    const builder = {
      select(cols: string) {
        supaState.filters.push({ method: 'select', args: [cols] })
        return builder
      },
      eq(field: string, value: unknown) {
        supaState.filters.push({ method: 'eq', args: [field, value] })
        return builder
      },
      order(col: string, opts?: unknown) {
        supaState.filters.push({ method: 'order', args: [col, opts] })
        return builder
      },
      range(from: number, to: number) {
        supaState.filters.push({ method: 'range', args: [from, to] })
        offset = from
        limit = to - from + 1
        return builder
      },
      // 调用方 await 整条链时才「发请求」：按 range 切出这一页
      then(resolve: (v: unknown) => unknown, reject?: (e: unknown) => unknown) {
        return Promise.resolve().then(respond).then(resolve, reject)
      },
    }
    return builder
  }
  return {
    supabase: {
      from(table: string) {
        supaState.filters.push({ method: 'from', args: [table] })
        return makeBuilder()
      },
    },
  }
})

const authState = vi.hoisted(() => ({ user: { id: 'user-1' } as { id: string } | null }))

vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({ user: authState.user }),
}))

vi.mock('../lib/sync', () => ({
  subscribeRefresh: vi.fn(() => () => {}),
  sync: vi.fn(() => Promise.resolve()),
}))

import { useTransactions } from './useTransactions'
import * as outbox from '../lib/outbox'
import { sync as runSync, subscribeRefresh } from '../lib/sync'
import { loadCache, saveCache } from '../lib/dataCache'

function setOnline(val: boolean) {
  Object.defineProperty(navigator, 'onLine', {
    configurable: true,
    get: () => val,
  })
}

/** n 笔假流水，按「新 → 旧」排好（和服务端的排序一致），id 是 t0、t1…，t0 最新。 */
function makeRows(n: number) {
  const newest = Date.UTC(2026, 11, 9, 12)
  return Array.from({ length: n }, (_, i) => {
    const at = new Date(newest - i * 6 * 3_600_000).toISOString()
    return {
      id: `t${i}`,
      user_id: 'user-1',
      type: 'expense',
      amount: 1,
      currency: 'CNY',
      category_id: 'c1',
      description: null,
      date: at.slice(0, 10),
      exchange_rate: null,
      created_at: at,
      updated_at: at,
    }
  })
}

beforeEach(() => {
  supaState.selectResult = { data: [], error: null }
  supaState.filters = []
  supaState.maxRows = 1000
  supaState.failFrom = null
  supaState.afterPage = null
  authState.user = { id: 'user-1' }
  setOnline(true)
  outbox.clear()
  vi.mocked(runSync).mockClear()
  vi.mocked(subscribeRefresh).mockClear()
})

afterEach(() => {
  setOnline(true)
})

describe('useTransactions: initial load', () => {
  it('reads from Supabase filtered by current user', async () => {
    supaState.selectResult = {
      data: [
        {
          id: 't1',
          user_id: 'user-1',
          type: 'expense',
          amount: 50,
          currency: 'CNY',
          category_id: 'c1',
          description: null,
          date: '2026-05-29',
          exchange_rate: null,
          created_at: '2026-05-29T10:00:00Z',
          updated_at: '2026-05-29T10:00:00Z',
        },
      ],
      error: null,
    }
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    expect(result.current.transactions).toHaveLength(1)
    expect(result.current.transactions[0].id).toBe('t1')
    expect(supaState.filters).toEqual(
      expect.arrayContaining([
        { method: 'from', args: ['transactions'] },
        { method: 'eq', args: ['user_id', 'user-1'] },
      ]),
    )
  })

  it("normalizes legacy 'TWD' → 'NTD' on read", async () => {
    supaState.selectResult = {
      data: [
        {
          id: 't1',
          user_id: 'user-1',
          type: 'expense',
          amount: 100,
          currency: 'TWD',
          category_id: 'c1',
          description: null,
          date: '2026-05-29',
          exchange_rate: null,
          created_at: '2026-05-29T10:00:00Z',
          updated_at: '2026-05-29T10:00:00Z',
        },
      ],
      error: null,
    }
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    expect(result.current.transactions[0].currency).toBe('NTD')
  })

  it('skips network fetch when offline (preserves cached state)', async () => {
    setOnline(false)
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    expect(supaState.filters.some((f) => f.method === 'from')).toBe(false)
  })

  it('clears transactions and stops loading when no user', async () => {
    authState.user = null
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    expect(result.current.transactions).toEqual([])
  })

  it('surfaces Supabase error via error field', async () => {
    supaState.selectResult = { data: null, error: { message: 'rls denied' } }
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    expect(result.current.error).toBe('rls denied')
  })
})

// 服务端一次最多回 1000 行（PostgREST 的 max_rows）。超过以后不分页拉，
// 按日期倒序截掉的正是最旧的那些账。
describe('useTransactions: more than one page of rows', () => {
  it('loads every row instead of stopping at the first 1000', async () => {
    supaState.selectResult = { data: makeRows(1265), error: null }
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    expect(result.current.transactions).toHaveLength(1265)
    // 最旧的那笔也在
    expect(result.current.transactions.some((t) => t.id === 't1264')).toBe(true)
    // 本地缓存也是全的，不会被截短的列表覆盖
    expect(loadCache<unknown[]>('transactions')).toHaveLength(1265)
  })

  it('orders every page by date, created_at, then id so pages line up', async () => {
    supaState.selectResult = { data: makeRows(1265), error: null }
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    const orderCols = supaState.filters
      .filter((f) => f.method === 'order')
      .map((f) => f.args[0])
    // 两页，每页都按 date → created_at → id 排；id 唯一，翻页时顺序才是确定的
    expect(orderCols).toEqual(['date', 'created_at', 'id', 'date', 'created_at', 'id'])
  })

  it('does not list a row twice when a new one lands between page requests', async () => {
    const rows = makeRows(1265)
    supaState.selectResult = { data: rows, error: null }
    // 第一页回完以后，别处（比如电脑同步）又记了一笔最新的：后面的行整体往后挪一位，
    // 第一页的最后一行会在第二页开头再出现一次
    supaState.afterPage = (from) => {
      if (from === 0) {
        const fresh = { ...rows[0], id: 'fresh', created_at: '2026-12-10T00:00:00.000Z' }
        supaState.selectResult = { data: [fresh, ...rows], error: null }
      }
    }
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    const ids = result.current.transactions.map((t) => t.id)
    expect(new Set(ids).size).toBe(ids.length)
    expect(ids).toHaveLength(1265)
  })

  it('keeps the cached list and reports the error when a later page fails', async () => {
    // 上次同步成功留下的本地缓存
    saveCache('transactions', makeRows(3))
    supaState.selectResult = { data: makeRows(1265), error: null }
    supaState.failFrom = 1000
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.error).toBe('page failed'))
    // 不能拿只拉到一半的列表去覆盖
    expect(result.current.transactions).toHaveLength(3)
    expect(loadCache<unknown[]>('transactions')).toHaveLength(3)
  })
})

describe('useTransactions: insert', () => {
  it('optimistically prepends row to local state', async () => {
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    let id = ''
    await act(async () => {
      const r = await result.current.insert({
        type: 'expense',
        amount: 25,
        currency: 'CNY',
        category_id: 'c1',
        description: '咖啡',
        date: '2026-05-29',
      })
      id = r.id!
    })
    expect(result.current.transactions[0]).toMatchObject({
      id,
      type: 'expense',
      amount: 25,
      currency: 'CNY',
      description: '咖啡',
    })
  })

  it('enqueues outbox insert and triggers runSync', async () => {
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    await act(async () => {
      await result.current.insert({
        type: 'expense',
        amount: 25,
        currency: 'CNY',
        category_id: 'c1',
        date: '2026-05-29',
      })
    })
    const queue = outbox.list()
    expect(queue).toHaveLength(1)
    expect(queue[0].op).toBe('insert')
    expect(queue[0].table).toBe('transactions')
    expect(runSync).toHaveBeenCalled()
  })

  it('persists optimistic state to localStorage cache', async () => {
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    await act(async () => {
      await result.current.insert({
        type: 'expense',
        amount: 25,
        currency: 'CNY',
        category_id: 'c1',
        date: '2026-05-29',
      })
    })
    const cache = loadCache<unknown[]>('transactions')
    expect(cache).toHaveLength(1)
  })

  it('returns error when no user is logged in', async () => {
    authState.user = null
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    const r = await act(async () =>
      result.current.insert({
        type: 'expense',
        amount: 1,
        currency: 'CNY',
        category_id: 'c1',
        date: '2026-05-29',
      }),
    )
    expect(r.error).toBe('未登录')
    expect(outbox.list()).toHaveLength(0)
  })
})

describe('useTransactions: update', () => {
  it('mutates row in place and enqueues outbox update with updated_at', async () => {
    supaState.selectResult = {
      data: [
        {
          id: 't1',
          user_id: 'user-1',
          type: 'expense',
          amount: 50,
          currency: 'CNY',
          category_id: 'c1',
          description: null,
          date: '2026-05-29',
          exchange_rate: null,
          created_at: '2026-05-29T10:00:00Z',
          updated_at: '2026-05-29T10:00:00Z',
        },
      ],
      error: null,
    }
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    await act(async () => {
      await result.current.update('t1', { amount: 75, description: 'updated' })
    })
    const t = result.current.transactions.find((x) => x.id === 't1')!
    expect(t.amount).toBe(75)
    expect(t.description).toBe('updated')
    const queue = outbox.list()
    expect(queue[0].op).toBe('update')
    expect(queue[0].rowId).toBe('t1')
    expect((queue[0].row as { updated_at?: string }).updated_at).toBeDefined()
    expect(runSync).toHaveBeenCalled()
  })
})

describe('useTransactions: remove', () => {
  it('removes row optimistically and enqueues outbox delete', async () => {
    supaState.selectResult = {
      data: [
        {
          id: 't1',
          user_id: 'user-1',
          type: 'expense',
          amount: 50,
          currency: 'CNY',
          category_id: 'c1',
          description: null,
          date: '2026-05-29',
          exchange_rate: null,
          created_at: '2026-05-29T10:00:00Z',
          updated_at: '2026-05-29T10:00:00Z',
        },
      ],
      error: null,
    }
    const { result } = renderHook(() => useTransactions())
    await waitFor(() => expect(result.current.loading).toBe(false))
    await act(async () => {
      await result.current.remove('t1')
    })
    expect(result.current.transactions.find((x) => x.id === 't1')).toBeUndefined()
    const queue = outbox.list()
    expect(queue[0].op).toBe('delete')
    expect(queue[0].rowId).toBe('t1')
    expect(runSync).toHaveBeenCalled()
  })
})

describe('useTransactions: refresh subscription', () => {
  it('subscribes to refresh bus on mount, unsubscribes on unmount', () => {
    const unsub = vi.fn()
    vi.mocked(subscribeRefresh).mockReturnValueOnce(unsub)
    const { unmount } = renderHook(() => useTransactions())
    expect(subscribeRefresh).toHaveBeenCalledTimes(1)
    unmount()
    expect(unsub).toHaveBeenCalledTimes(1)
  })
})
