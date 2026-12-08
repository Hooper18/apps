import { describe, expect, it } from 'vitest'
import { fetchAllRows } from './fetchAllRows'

/**
 * 假的服务端：`total` 行按顺序排好，请求按 range 切页，
 * 一次最多回 1000 行（和生产项目的 PostgREST max_rows 一样）。记下每次请求的 range。
 */
function fakeServer(total: number) {
  const rows = Array.from({ length: total }, (_, i) => ({ id: `r${i}` }))
  const calls: Array<[number, number]> = []
  const page = async (from: number, to: number) => {
    calls.push([from, to])
    return { data: rows.slice(from, Math.min(to + 1, from + 1000)), error: null }
  }
  return { rows, calls, page }
}

function ids(n: number, start = 0) {
  return Array.from({ length: n }, (_, i) => ({ id: `r${start + i}` }))
}

describe('fetchAllRows', () => {
  it('asks once and stops when the first page is not full', async () => {
    const s = fakeServer(3)
    const { data, error } = await fetchAllRows(s.page)
    expect(error).toBeNull()
    expect(data).toEqual(s.rows)
    expect(s.calls).toEqual([[0, 999]])
  })

  it('returns an empty list for an empty table', async () => {
    const s = fakeServer(0)
    const { data, error } = await fetchAllRows(s.page)
    expect(error).toBeNull()
    expect(data).toEqual([])
    expect(s.calls).toEqual([[0, 999]])
  })

  it('keeps asking page by page until a page comes back short', async () => {
    const s = fakeServer(2265)
    const { data } = await fetchAllRows(s.page)
    expect(data).toEqual(s.rows)
    expect(s.calls).toEqual([
      [0, 999],
      [1000, 1999],
      [2000, 2999],
    ])
  })

  it('asks once more after an exactly full last page and stops on the empty one', async () => {
    const s = fakeServer(2000)
    const { data } = await fetchAllRows(s.page)
    expect(data).toEqual(s.rows)
    expect(s.calls).toEqual([
      [0, 999],
      [1000, 1999],
      [2000, 2999],
    ])
  })

  it('returns the error and no partial rows when a later page fails', async () => {
    const calls: number[] = []
    const page = async (from: number) => {
      calls.push(from)
      if (from === 1000) return { data: null, error: { message: 'boom' } }
      return { data: ids(1000, from), error: null }
    }
    const res = await fetchAllRows(page)
    expect(res).toEqual({ data: null, error: { message: 'boom' } })
    // 出错就停，不再往后翻
    expect(calls).toEqual([0, 1000])
  })

  it('keeps one copy of a row that shows up again at the start of the next page', async () => {
    // 两页之间别处插了一行：后面整体挪一位，第一页的最后一行在第二页开头又出现
    const page = async (from: number) =>
      from === 0
        ? { data: ids(1000), error: null }
        : { data: [{ id: 'r999' }, { id: 'r1000' }], error: null }
    const { data } = await fetchAllRows(page)
    expect(data!.map((r) => r.id)).toEqual([...ids(1000).map((r) => r.id), 'r1000'])
  })
})
