// 把 icons.js 里的草稿渲染成一张对比图 options.png。
// 用法：node design/icons/render.cjs [key1,key2,...]
const path = require('path')
const fs = require('fs')
const { chromium } = require('playwright')
const { ICONS, svg } = require('./icons.cjs')

const only = process.argv[2] ? process.argv[2].split(',') : null
const list = only ? ICONS.filter(i => only.includes(i.key)) : ICONS

const big = list
  .map(
    (ic, i) => `
  <div class="cell">
    <div class="big">${svg(ic, `b${i}`, 230)}</div>
    <div class="name">${ic.name}</div>
  </div>`,
  )
  .join('')

const row = (cls, tag) => `
  <div class="home ${cls}">
    ${list
      .map(
        (ic, i) => `
      <div class="app">${svg(ic, `${tag}${i}`, 62)}<span>记账</span></div>`,
      )
      .join('')}
  </div>`

const html = `<!doctype html><meta charset="utf-8">
<style>
  body{margin:0;padding:36px 40px 40px;background:#F2F2F7;font-family:-apple-system,"SF Pro Text","PingFang SC","Microsoft YaHei",sans-serif;color:#1C1C1E;width:${list.length * 270}px}
  .grid{display:flex;gap:40px}
  .cell{width:230px;text-align:center}
  .big svg{display:block;filter:drop-shadow(0 14px 24px rgba(0,0,0,.18))}
  .name{margin-top:18px;font-size:17px;font-weight:500}
  .cap{font-size:13px;color:#6E6E73;margin:34px 0 10px}
  .home{display:flex;gap:40px;padding:22px 0;border-radius:28px}
  .home .app{width:230px;display:flex;flex-direction:column;align-items:center;gap:6px;font-size:12px}
  .home.light{background:linear-gradient(160deg,#DCE6F2,#F3E4DC)}
  .home.dark{background:linear-gradient(160deg,#1B2333,#3A2030);color:#fff;margin-top:14px}
  .home svg{filter:drop-shadow(0 3px 6px rgba(0,0,0,.22))}
</style>
<div class="grid">${big}</div>
<div class="cap">主屏幕上的实际大小</div>
${row('light', 'l')}
${row('dark', 'd')}
`

;(async () => {
  const out = path.join(__dirname, only ? `options-${only.join('-')}.png` : 'options.png')
  const browser = await chromium.launch()
  const page = await browser.newPage({ deviceScaleFactor: 2 })
  await page.setContent(html)
  await page.screenshot({ path: out, fullPage: true })
  await browser.close()
  fs.writeFileSync(path.join(__dirname, 'options.html'), html)
  console.log(out)
})()
