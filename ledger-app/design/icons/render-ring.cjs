// 渲染余额环精修稿的对比图 ring-options.png。
// 用法：node design/icons/render-ring.cjs
const path = require('path')
const { chromium } = require('playwright')
const { RINGS, svg } = require('./ring.cjs')
const { ICONS, svg: oldSvg } = require('./icons.cjs')

const prev = ICONS.find(i => i.key === 'ring')
const cells = [
  { name: '上一版', big: oldSvg(prev, 'pb', 300), mid: oldSvg(prev, 'pm', 120), l: oldSvg(prev, 'pl', 62), d: oldSvg(prev, 'pd', 62) },
  ...RINGS.map((r, i) => ({
    name: r.name,
    big: svg(r, `b${i}`, 300),
    mid: svg(r, `m${i}`, 120),
    l: svg(r, `l${i}`, 62),
    d: svg(r, `d${i}`, 62),
  })),
]

const html = `<!doctype html><meta charset="utf-8">
<style>
  body{margin:0;padding:40px 44px 44px;background:#F2F2F7;font-family:-apple-system,"SF Pro Text","PingFang SC","Microsoft YaHei",sans-serif;color:#1C1C1E;width:${cells.length * 340}px}
  .grid{display:flex;gap:40px}
  .cell{width:300px;text-align:center}
  .cell.prev{opacity:.55}
  .big svg{display:block;filter:drop-shadow(0 16px 26px rgba(0,0,0,.18))}
  .name{margin-top:18px;font-size:18px;font-weight:500}
  .cap{font-size:13px;color:#6E6E73;margin:34px 0 10px}
  .home{display:flex;gap:40px;padding:22px 0;border-radius:28px}
  .home .app{width:300px;display:flex;flex-direction:column;align-items:center;gap:6px;font-size:12px}
  .home.mid{background:#E9E9EE}
  .home.light{background:linear-gradient(160deg,#DCE6F2,#F3E4DC);margin-top:14px}
  .home.dark{background:linear-gradient(160deg,#1B2333,#3A2030);color:#fff;margin-top:14px}
  .home svg{filter:drop-shadow(0 3px 6px rgba(0,0,0,.22))}
</style>
<div class="grid">${cells.map((c, i) => `<div class="cell${i === 0 ? ' prev' : ''}"><div class="big">${c.big}</div><div class="name">${c.name}</div></div>`).join('')}</div>
<div class="cap">设置、搜索里的大小</div>
<div class="home mid">${cells.map(c => `<div class="app">${c.mid}</div>`).join('')}</div>
<div class="cap">主屏幕上的实际大小</div>
<div class="home light">${cells.map(c => `<div class="app">${c.l}<span>记账</span></div>`).join('')}</div>
<div class="home dark">${cells.map(c => `<div class="app">${c.d}<span>记账</span></div>`).join('')}</div>
`

;(async () => {
  const out = path.join(__dirname, 'ring-options.png')
  const browser = await chromium.launch()
  const page = await browser.newPage({ deviceScaleFactor: 2 })
  await page.setContent(html)
  await page.screenshot({ path: out, fullPage: true })
  await browser.close()
  console.log(out)
})()
