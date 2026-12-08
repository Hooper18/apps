/**
 * 每页要多少行。Supabase 的 PostgREST 一次最多回 max_rows 行（这个项目是 1000，
 * 2026-12-09 查过）。页大小不能超过它：超过的话每页都会被截成 max_rows 行，
 * 下面「不满一页就停」会在第一页就停，又回到只拿到前 1000 行。
 */
const PAGE_SIZE = 1000

type PageResult<T> = { data: T[] | null; error: { message: string } | null }

/**
 * 一页一页把查询结果全拉回来。
 *
 * `page(from, to)` 返回带 `.range(from, to)` 的同一个查询。查询必须有确定的全序
 * （最后按 id 排），否则同一个位置两次请求可能是不同的行，翻页会漏行或重复。
 *
 * 两页请求之间别处新记了一笔（电脑同步、Apple Pay 随时会进账），后面的行整体往后挪一位，
 * 上一页的最后一行会在下一页开头再出现一次：按 id 只留第一次出现的那份。
 * （反过来两页之间删了一笔，会漏掉一行，下次同步就补回来了；这种很少见，不专门处理。）
 *
 * 任何一页出错就返回这个错误、不返回已经拉到的半截——调用方别拿半截去覆盖本地缓存。
 */
export async function fetchAllRows<T extends { id: string }>(
  page: (from: number, to: number) => PromiseLike<PageResult<T>>,
): Promise<PageResult<T>> {
  const rows: T[] = []
  const seen = new Set<string>()
  for (let from = 0; ; from += PAGE_SIZE) {
    const { data, error } = await page(from, from + PAGE_SIZE - 1)
    if (error) return { data: null, error }
    const batch = data ?? []
    for (const row of batch) {
      if (seen.has(row.id)) continue
      seen.add(row.id)
      rows.push(row)
    }
    if (batch.length < PAGE_SIZE) return { data: rows, error: null }
  }
}
