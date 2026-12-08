import { useCallback, useEffect, useState } from 'react'
import { supabase } from '../lib/supabase'
import { useAuth } from '../contexts/AuthContext'
import { recordSync, readSync } from '../lib/lastSync'
import { loadCache, saveCache } from '../lib/dataCache'
import { subscribeRefresh, sync as runSync } from '../lib/sync'
import { fetchAllRows } from '../lib/fetchAllRows'
import * as outbox from '../lib/outbox'
import type { Database } from '../lib/database.types'

export type DbTransaction = Database['public']['Tables']['transactions']['Row']
type TransactionInsert = Database['public']['Tables']['transactions']['Insert']
type TransactionUpdate = Database['public']['Tables']['transactions']['Update']

const CACHE_KEY = 'transactions'

// 老版本写入的 transactions.currency = 'TWD'，新版统一用 'NTD'。读路径
// 一律归一，UI 层就不必再考虑遗留值；新写入是 NTD，所以下次同步覆盖
// localStorage 后旧值就自然消失。
function normalizeTwd(rows: DbTransaction[]): DbTransaction[] {
  let dirty = false
  const out = rows.map((t) => {
    if (t.currency === 'TWD') {
      dirty = true
      return { ...t, currency: 'NTD' }
    }
    return t
  })
  return dirty ? out : rows
}

/**
 * 全量加载用户的所有 transactions 进内存 + localStorage。数据量不大
 * （一年一两千条），过滤、聚合都在 JS 里做，比按月一次 query 更适合
 * 离线场景 —— 切换月份不需要再打 Supabase。服务端一次最多回 1000 行，
 * 所以是一页一页拉全的（`lib/fetchAllRows`）。
 *
 * 写操作走 outbox：先更新本地 state + cache 让 UI 立刻反应，再异步推
 * 服务器。离线时也能记账，恢复网络后自动同步。
 */
export function useTransactions() {
  const { user } = useAuth()
  const cached = normalizeTwd(loadCache<DbTransaction[]>(CACHE_KEY) ?? [])
  const [transactions, setTransactions] = useState<DbTransaction[]>(cached)
  const [loading, setLoading] = useState(cached.length === 0)
  const [error, setError] = useState<string | null>(null)
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(() =>
    readSync('transactions'),
  )

  const reload = useCallback(async () => {
    if (!user) {
      setTransactions([])
      setLoading(false)
      return
    }
    // 离线时 skip：留住 useState 初始 cache（包含 outbox 写入）。否则
    // fetch → SW 旧缓存 → setTransactions(旧) 会把本地刚写的覆盖掉。
    if (typeof navigator !== 'undefined' && !navigator.onLine) {
      setLoading(false)
      return
    }
    setError(null)
    // 服务端一次最多回 1000 行，必须分页拉，否则超过 1000 笔后最旧的账会被截掉。
    // 排序最后加 id：同一天、同一时刻记的几笔顺序才固定，翻页不漏不重。
    const { data, error } = await fetchAllRows<DbTransaction>((from, to) =>
      supabase
        .from('transactions')
        .select('*')
        .eq('user_id', user.id)
        .order('date', { ascending: false })
        .order('created_at', { ascending: false })
        .order('id', { ascending: false })
        .range(from, to),
    )
    if (error) setError(error.message)
    if (!error && data) {
      // 把服务端数据跟 outbox 里 pending 的本地写入合并 —— 兜底防 SW
      // 慢网下 NetworkFirst timeout 回退到旧缓存导致丢写入。
      const list = normalizeTwd(outbox.applyOutboxTo('transactions', data as DbTransaction[]))
      setTransactions(list)
      saveCache(CACHE_KEY, list)
      setLastSyncedAt(recordSync('transactions'))
    }
    setLoading(false)
  }, [user])

  useEffect(() => {
    reload()
  }, [reload])

  useEffect(() => subscribeRefresh(reload), [reload])

  /** 创建新 transaction：本地立刻显示 + 入队 outbox + 触发同步。 */
  const insert = useCallback(
    async (input: Omit<TransactionInsert, 'user_id' | 'id' | 'created_at' | 'updated_at'>) => {
      if (!user) return { error: '未登录' as const }
      const id = crypto.randomUUID()
      const now = new Date().toISOString()
      // 基础字段每行必有。direction 仅 type='transfer' 时才附加 —— 生产
      // DB 还没跑 002 迁移时 direction 列不存在，给非转账写 `null` 会被
      // PostgREST 拒成 "column not found" 把支出/收入也连坐。所以条件附加。
      const baseRow = {
        id,
        user_id: user.id,
        type: input.type,
        amount: input.amount,
        currency: input.currency,
        category_id: input.category_id,
        description: input.description ?? null,
        date: input.date,
        exchange_rate: input.exchange_rate ?? null,
        created_at: now,
        updated_at: now,
      }
      const row: DbTransaction =
        input.type === 'transfer'
          ? ({ ...baseRow, direction: input.direction ?? 'in' } as DbTransaction)
          : (baseRow as DbTransaction)
      setTransactions((prev) => {
        const next = [row, ...prev]
        saveCache(CACHE_KEY, next)
        return next
      })
      outbox.enqueue({ op: 'insert', table: 'transactions', row })
      void runSync()
      return { error: null, id }
    },
    [user],
  )

  /** 更新已有 transaction。 */
  const update = useCallback(async (id: string, patch: TransactionUpdate) => {
    const now = new Date().toISOString()
    const cleaned: TransactionUpdate = { ...patch, updated_at: now }
    // 同 insert 的兼容逻辑：未跑 002 迁移时 direction 列不存在；
    // patch 里 direction=null（非转账更新带过来的）会让整条 update 被
    // PostgREST 拒。仅 type='transfer' 的更新才把 direction 真带出去。
    if (cleaned.type !== 'transfer' && 'direction' in cleaned) {
      delete (cleaned as { direction?: unknown }).direction
    }
    setTransactions((prev) => {
      const next = prev.map((t) => (t.id === id ? { ...t, ...cleaned } as DbTransaction : t))
      saveCache(CACHE_KEY, next)
      return next
    })
    outbox.enqueue({ op: 'update', table: 'transactions', rowId: id, row: cleaned })
    void runSync()
    return { error: null }
  }, [])

  const remove = useCallback(async (id: string) => {
    setTransactions((prev) => {
      const next = prev.filter((t) => t.id !== id)
      saveCache(CACHE_KEY, next)
      return next
    })
    outbox.enqueue({ op: 'delete', table: 'transactions', rowId: id })
    void runSync()
    return { error: null }
  }, [])

  return {
    transactions,
    loading,
    error,
    reload,
    lastSyncedAt,
    insert,
    update,
    remove,
  }
}
