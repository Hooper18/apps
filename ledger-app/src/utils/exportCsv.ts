import { supabase } from '../lib/supabase'
import { fetchAllRows } from '../lib/fetchAllRows'
import { formatExchangeRate } from './format'

export type ExportRange = 'all' | 'thisMonth' | 'custom'

export interface ExportOptions {
  userId: string
  baseCurrency: string
  range: ExportRange
  customFrom?: string
  customTo?: string
}

function escapeField(value: string): string {
  if (/[,"\n\r]/.test(value)) {
    return '"' + value.replace(/"/g, '""') + '"'
  }
  return value
}

function todayStr(): string {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

interface TxRow {
  id: string
  type: string
  amount: number
  currency: string
  description: string | null
  date: string
  exchange_rate: number | null
  categories: { name: string; icon: string } | null
}

export async function exportTransactionsCsv(options: ExportOptions): Promise<{
  success: boolean
  error?: string
  rowCount?: number
}> {
  try {
    const { userId, baseCurrency, range, customFrom, customTo } = options

    // 日期范围只算一次，每一页都用同一个
    let dateGte: string | null = null
    let dateLt: string | null = null
    let dateLte: string | null = null
    if (range === 'thisMonth') {
      const now = new Date()
      const year = now.getFullYear()
      const month = now.getMonth() + 1
      dateGte = `${year}-${String(month).padStart(2, '0')}-01`
      const nm = month === 12 ? 1 : month + 1
      const ny = month === 12 ? year + 1 : year
      dateLt = `${ny}-${String(nm).padStart(2, '0')}-01`
    } else if (range === 'custom' && customFrom && customTo) {
      dateGte = customFrom
      dateLte = customTo
    }

    // 服务端一次最多回 1000 行，要一页一页拉（同 useTransactions），否则「全部」只导出最新的 1000 笔。
    // 选上 id：排序兜底和翻页去重都靠它。
    const { data, error } = await fetchAllRows((from, to) => {
      let query = supabase
        .from('transactions')
        .select('id, type, amount, currency, description, date, exchange_rate, categories(name, icon)')
        .eq('user_id', userId)
      if (dateGte) query = query.gte('date', dateGte)
      if (dateLt) query = query.lt('date', dateLt)
      if (dateLte) query = query.lte('date', dateLte)
      return query
        .order('date', { ascending: false })
        .order('created_at', { ascending: false })
        .order('id', { ascending: false })
        .range(from, to)
    })

    if (error) return { success: false, error: error.message }
    if (!data || data.length === 0) return { success: true, rowCount: 0 }

    const rows = (data as TxRow[]).map(tx => {
      const amountBase = tx.exchange_rate != null
        ? tx.amount / tx.exchange_rate
        : tx.amount
      return [
        tx.date,
        tx.type,
        escapeField(tx.categories?.name ?? ''),
        tx.amount.toFixed(2),
        tx.currency,
        formatExchangeRate(tx.exchange_rate, 'export'),
        amountBase.toFixed(2),
        baseCurrency,
        escapeField(tx.description ?? ''),
      ].join(',')
    })

    const header = 'date,type,category_name,amount,currency,exchange_rate,amount_base,base_currency,description'
    const csv = '\uFEFF' + header + '\n' + rows.join('\n')

    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `ledger-export-${todayStr()}.csv`
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)

    return { success: true, rowCount: data.length }
  } catch (e) {
    return { success: false, error: e instanceof Error ? e.message : String(e) }
  }
}
