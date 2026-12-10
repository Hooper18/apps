// 把选定的图标（余额环 A）导出成项目里用到的全部图标文件。
// 用法（在 ledger-app 目录下）：node design/icons/export.cjs
//
// 输出：
//   public/icons/apple-touch-icon.png  180  方形不带圆角（iPhone 主屏幕，圆角由系统裁）
//   public/icons/pwa-192.png / pwa-512.png   带圆角（浏览器和桌面直接显示，不会再裁）
//   public/icons/pwa-maskable.png      512  方形不带圆角（安卓会自己裁形状）
//   public/icons/icon-192.svg / icon-512.svg / public/favicon.svg   矢量版
//   public/favicon.png                  32  带圆角
//   android/.../mipmap-*/ic_launcher*.png    安卓壳的图标
const path = require('path')
const fs = require('fs')
const { chromium } = require('playwright')
const { RINGS, svg } = require('./ring.cjs')

const ICON = RINGS.find(r => r.key === 'A')
const ROOT = path.join(__dirname, '..', '..')
const PUB = path.join(ROOT, 'public')
const RES = path.join(ROOT, 'android', 'app', 'src', 'main', 'res')

// 安卓自适应图标：108dp 的画布只露出中间 72dp，所以前景整体缩到 72/108
const ADAPTIVE_SCALE = 72 / 108

const jobs = [
  { out: path.join(PUB, 'icons', 'apple-touch-icon.png'), size: 180, opt: { shape: 'square' } },
  { out: path.join(PUB, 'icons', 'pwa-192.png'), size: 192, opt: { shape: 'squircle' } },
  { out: path.join(PUB, 'icons', 'pwa-512.png'), size: 512, opt: { shape: 'squircle' } },
  { out: path.join(PUB, 'icons', 'pwa-maskable.png'), size: 512, opt: { shape: 'square' } },
  { out: path.join(PUB, 'favicon.png'), size: 32, opt: { shape: 'squircle' } },
]
const densities = { mdpi: 1, hdpi: 1.5, xhdpi: 2, xxhdpi: 3, xxxhdpi: 4 }
for (const [name, k] of Object.entries(densities)) {
  const dir = path.join(RES, `mipmap-${name}`)
  jobs.push({ out: path.join(dir, 'ic_launcher.png'), size: 48 * k, opt: { shape: 'squircle' } })
  jobs.push({ out: path.join(dir, 'ic_launcher_round.png'), size: 48 * k, opt: { shape: 'circle' } })
  jobs.push({
    out: path.join(dir, 'ic_launcher_foreground.png'),
    size: 108 * k,
    opt: { shape: 'square', glyphScale: ADAPTIVE_SCALE },
  })
}

;(async () => {
  const browser = await chromium.launch()
  const page = await browser.newPage({ deviceScaleFactor: 1 })
  for (const [i, job] of jobs.entries()) {
    await page.setViewportSize({ width: job.size, height: job.size })
    await page.setContent(
      `<body style="margin:0;background:transparent">${svg(ICON, `e${i}`, job.size, undefined, job.opt)}</body>`,
    )
    await page.screenshot({
      path: job.out,
      omitBackground: true,
      clip: { x: 0, y: 0, width: job.size, height: job.size },
    })
    console.log(`${job.size}\t${path.relative(ROOT, job.out)}`)
  }
  await browser.close()

  const vec = px => svg(ICON, 'v', px, undefined, { shape: 'squircle' }) + '\n'
  fs.writeFileSync(path.join(PUB, 'icons', 'icon-192.svg'), vec(192))
  fs.writeFileSync(path.join(PUB, 'icons', 'icon-512.svg'), vec(512))
  fs.writeFileSync(path.join(PUB, 'favicon.svg'), vec(32))
  console.log('svg\tpublic/icons/icon-192.svg, icon-512.svg, public/favicon.svg')
})()
