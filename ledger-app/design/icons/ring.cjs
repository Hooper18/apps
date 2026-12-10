// 余额环精修稿。每个函数返回 1024×1024 的 SVG 内容（不含外层 <svg>）。
// 依据苹果图标规范：形状少而圆润、线条够粗、边缘清晰不羽化、
// 背景用柔和的上亮下暗渐变、前景用半透明叠层做出层次、主体居中留白。

const C = 512

function squirclePath(size, n) {
  const r = size / 2
  const pts = []
  for (let i = 0; i <= 360; i++) {
    const t = (i / 360) * Math.PI * 2
    const c = Math.cos(t)
    const s = Math.sin(t)
    const x = r + r * Math.sign(c) * Math.pow(Math.abs(c), 2 / n)
    const y = r + r * Math.sign(s) * Math.pow(Math.abs(s), 2 / n)
    pts.push(`${i === 0 ? 'M' : 'L'}${x.toFixed(2)} ${y.toFixed(2)}`)
  }
  return pts.join(' ') + ' Z'
}
const SQ = squirclePath(1024, 5)

// 角度：0 度在正上方，顺时针
function pt(r, deg) {
  const a = ((deg - 90) * Math.PI) / 180
  return [C + r * Math.cos(a), C + r * Math.sin(a)]
}
function arc(r, a0, a1) {
  const [x0, y0] = pt(r, a0)
  const [x1, y1] = pt(r, a1)
  const large = a1 - a0 > 180 ? 1 : 0
  return `M${x0.toFixed(2)} ${y0.toFixed(2)} A${r} ${r} 0 ${large} 1 ${x1.toFixed(2)} ${y1.toFixed(2)}`
}

const PALETTE = {
  top: '#FF8468',
  mid: '#F5543F',
  bottom: '#E4362E',
  shadow: '#9C1711',
  edgeDark: '#E98B79',
  whiteLow: '#FFE7E0',
}

function defs(p, c) {
  return `
  <defs>
    <clipPath id="${p}clip"><path d="${SQ}"/></clipPath>
    <linearGradient id="${p}bg" gradientUnits="userSpaceOnUse" x1="512" y1="0" x2="512" y2="1024">
      <stop offset="0" stop-color="${c.top}"/><stop offset=".5" stop-color="${c.mid}"/><stop offset="1" stop-color="${c.bottom}"/>
    </linearGradient>
    <radialGradient id="${p}light" gradientUnits="userSpaceOnUse" cx="512" cy="-140" r="820">
      <stop offset="0" stop-color="#fff" stop-opacity=".22"/><stop offset="1" stop-color="#fff" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="${p}w" gradientUnits="userSpaceOnUse" x1="512" y1="210" x2="512" y2="820">
      <stop offset="0" stop-color="#FFFFFF"/><stop offset="1" stop-color="${c.whiteLow}"/>
    </linearGradient>
    <linearGradient id="${p}t" gradientUnits="userSpaceOnUse" x1="512" y1="210" x2="512" y2="820">
      <stop offset="0" stop-color="#fff" stop-opacity=".30"/><stop offset="1" stop-color="#fff" stop-opacity=".16"/>
    </linearGradient>
    <!-- 实心玻璃：贴身的同色系投影 + 下缘一道暗边 -->
    <filter id="${p}solid" filterUnits="userSpaceOnUse" x="0" y="0" width="1024" height="1024">
      <feGaussianBlur in="SourceAlpha" stdDeviation="13" result="b"/>
      <feOffset in="b" dy="12" result="bo"/>
      <feFlood flood-color="${c.shadow}" flood-opacity=".34"/><feComposite in2="bo" operator="in" result="shadow"/>
      <feOffset in="SourceAlpha" dy="-5" result="up"/>
      <feComposite in="SourceAlpha" in2="up" operator="out" result="botEdge"/>
      <feGaussianBlur in="botEdge" stdDeviation="1.2" result="botSoft"/>
      <feFlood flood-color="${c.edgeDark}" flood-opacity=".55"/><feComposite in2="botSoft" operator="in" result="edge"/>
      <feComposite in="edge" in2="SourceAlpha" operator="in" result="edgeIn"/>
      <feMerge><feMergeNode in="shadow"/><feMergeNode in="SourceGraphic"/><feMergeNode in="edgeIn"/></feMerge>
    </filter>
    <!-- 半透明玻璃：上缘一道亮边、下缘一道淡暗边 -->
    <filter id="${p}trans" filterUnits="userSpaceOnUse" x="0" y="0" width="1024" height="1024">
      <feOffset in="SourceAlpha" dy="5" result="dn"/>
      <feComposite in="SourceAlpha" in2="dn" operator="out" result="topEdge"/>
      <feGaussianBlur in="topEdge" stdDeviation="1" result="topSoft"/>
      <feFlood flood-color="#fff" flood-opacity=".7"/><feComposite in2="topSoft" operator="in" result="hl"/>
      <feComposite in="hl" in2="SourceAlpha" operator="in" result="hlIn"/>
      <feOffset in="SourceAlpha" dy="-4" result="up"/>
      <feComposite in="SourceAlpha" in2="up" operator="out" result="botEdge"/>
      <feGaussianBlur in="botEdge" stdDeviation="1" result="botSoft"/>
      <feFlood flood-color="${c.shadow}" flood-opacity=".22"/><feComposite in2="botSoft" operator="in" result="sd"/>
      <feComposite in="sd" in2="SourceAlpha" operator="in" result="sdIn"/>
      <feMerge><feMergeNode in="SourceGraphic"/><feMergeNode in="sdIn"/><feMergeNode in="hlIn"/></feMerge>
    </filter>
  </defs>`
}

// opt.shape：squircle（预览用，模拟系统裁出的圆角）/ square（交付用，不带圆角）/ circle（安卓圆形图标）
// opt.glyphScale：前景整体缩放（安卓自适应图标的前景层要缩到安全区里）
function frame(p, c, inner, opt) {
  const o = opt || {}
  const shape = o.shape || 'squircle'
  const k = o.glyphScale || 1
  const fg = k === 1 ? inner : `<g transform="translate(512 512) scale(${k}) translate(-512 -512)">${inner}</g>`
  const body = `
    <rect width="1024" height="1024" fill="url(#${p}bg)"/>
    <rect width="1024" height="1024" fill="url(#${p}light)"/>
    ${fg}`
  if (shape === 'square') return `${defs(p, c)}<g>${body}</g>`
  if (shape === 'circle')
    return `${defs(p, c)}<defs><clipPath id="${p}round"><circle cx="512" cy="512" r="512"/></clipPath></defs><g clip-path="url(#${p}round)">${body}</g>`
  return `${defs(p, c)}<g clip-path="url(#${p}clip)">${body}</g>`
}

// ¥：斜笔和竖笔粗，两道横略细（字体里横画本来就比竖画细），拉开空隙
function yen(scale, stroke, dy) {
  const main = 60
  const bar = 40
  return `
  <g transform="translate(512 ${518 + (dy || 0)}) scale(${scale}) translate(-512 -518)" fill="none" stroke="${stroke}" stroke-linecap="round" stroke-linejoin="round">
    <path d="M410 366 L512 502 L614 366" stroke-width="${main}"/>
    <path d="M512 502 V670" stroke-width="${main}"/>
    <path d="M432 546 H592" stroke-width="${bar}"/>
    <path d="M432 618 H592" stroke-width="${bar}"/>
  </g>`
}

// A 沉稳：半透明的整圈做底，实心的进度弧压在上面，中间一个粗壮的 ¥
function ringA(p, c, opt) {
  const col = c || PALETTE
  const R = 288
  const W = 68
  const inner = `
  <circle cx="512" cy="512" r="${R}" fill="none" stroke="url(#${p}t)" stroke-width="${W}" filter="url(#${p}trans)"/>
  <g filter="url(#${p}solid)">
    <path d="${arc(R, 0, 270)}" fill="none" stroke="url(#${p}w)" stroke-width="${W}" stroke-linecap="round"/>
    ${yen(1, `url(#${p}w)`, -6)}
  </g>`
  return frame(p, col, inner, opt)
}

// B 流光：进度弧从尾到头由淡变实，像一道扫过去的光
function ringB(p, c) {
  const col = c || PALETTE
  const R = 288
  const W = 68
  const start = 8
  const end = 286
  const [hx, hy] = pt(R, end)
  const inner = `
  <circle cx="512" cy="512" r="${R}" fill="none" stroke="url(#${p}t)" stroke-width="${W}" filter="url(#${p}trans)" opacity=".7"/>
  <foreignObject x="0" y="0" width="1024" height="1024"><div xmlns="http://www.w3.org/1999/xhtml" style="width:1024px;height:1024px;background:conic-gradient(from ${start}deg at 512px 512px, rgba(255,255,255,0) 0deg, rgba(255,255,255,.34) ${((end - start) * 0.35).toFixed(1)}deg, rgba(255,255,255,.8) ${((end - start) * 0.7).toFixed(1)}deg, #fff ${((end - start) * 0.92).toFixed(1)}deg, #fff ${end - start}deg, transparent ${end - start}deg);-webkit-mask:radial-gradient(circle at 512px 512px, transparent ${R - W / 2 - 0.5}px, #000 ${R - W / 2 + 0.5}px, #000 ${R + W / 2 - 0.5}px, transparent ${R + W / 2 + 0.5}px);mask:radial-gradient(circle at 512px 512px, transparent ${R - W / 2 - 0.5}px, #000 ${R - W / 2 + 0.5}px, #000 ${R + W / 2 - 0.5}px, transparent ${R + W / 2 + 0.5}px)"></div></foreignObject>
  <g filter="url(#${p}solid)">
    <circle cx="${hx.toFixed(2)}" cy="${hy.toFixed(2)}" r="${W / 2}" fill="url(#${p}w)"/>
    ${yen(1, `url(#${p}w)`, -6)}
  </g>`
  return frame(p, col, inner)
}

// C 实心币：中间是一枚实心硬币，¥ 镂空透出底色，外面一圈进度弧
function ringC(p, c) {
  const col = c || PALETTE
  const R = 300
  const W = 56
  const inner = `
  <defs>
    <mask id="${p}cut" maskUnits="userSpaceOnUse" x="0" y="0" width="1024" height="1024">
      <rect width="1024" height="1024" fill="#fff"/>
      ${yen(0.66, '#000', -4)}
    </mask>
  </defs>
  <circle cx="512" cy="512" r="${R}" fill="none" stroke="url(#${p}t)" stroke-width="${W}" filter="url(#${p}trans)"/>
  <g filter="url(#${p}solid)">
    <path d="${arc(R, 0, 270)}" fill="none" stroke="url(#${p}w)" stroke-width="${W}" stroke-linecap="round"/>
    <circle cx="512" cy="512" r="196" fill="url(#${p}w)" mask="url(#${p}cut)"/>
  </g>`
  return frame(p, col, inner)
}

// D 叠层：一整片磨砂玻璃圆盘做硬币，进度弧和 ¥ 浮在上面
function ringD(p, c) {
  const col = c || PALETTE
  const R = 282
  const W = 60
  const inner = `
  <circle cx="512" cy="512" r="${R + W / 2 + 22}" fill="url(#${p}t)" filter="url(#${p}trans)"/>
  <g filter="url(#${p}solid)">
    <path d="${arc(R, 0, 270)}" fill="none" stroke="url(#${p}w)" stroke-width="${W}" stroke-linecap="round"/>
    ${yen(0.96, `url(#${p}w)`, -6)}
  </g>`
  return frame(p, col, inner)
}

const RINGS = [
  { key: 'A', name: 'A 沉稳', draw: ringA },
  { key: 'B', name: 'B 流光', draw: ringB },
  { key: 'C', name: 'C 实心币', draw: ringC },
  { key: 'D', name: 'D 叠层', draw: ringD },
]

function svg(icon, prefix, px, colors, opt) {
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="${px}" height="${px}">${icon.draw(prefix, colors, opt)}</svg>`
}

module.exports = { RINGS, svg, PALETTE }
