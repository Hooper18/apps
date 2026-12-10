// 图标草稿：每个函数返回一段 1024×1024 的 SVG 内容（不含外层 <svg>）。
// p 是 id 前缀，同一页放多个实例时避免 id 撞车。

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

function shell(p, bgStops, inner, opts) {
  const o = opts || {}
  const hl = o.highlight === undefined ? 0.28 : o.highlight
  const stops = bgStops
    .map(([off, col]) => `<stop offset="${off}" stop-color="${col}"/>`)
    .join('')
  return `
  <defs>
    <clipPath id="${p}clip"><path d="${SQ}"/></clipPath>
    <linearGradient id="${p}bg" gradientUnits="userSpaceOnUse" x1="${o.x1 ?? 512}" y1="0" x2="${o.x2 ?? 512}" y2="1024">${stops}</linearGradient>
    <radialGradient id="${p}hl" gradientUnits="userSpaceOnUse" cx="330" cy="-60" r="900">
      <stop offset="0" stop-color="#fff" stop-opacity="${hl}"/>
      <stop offset="1" stop-color="#fff" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="${p}rim" gradientUnits="userSpaceOnUse" x1="512" y1="0" x2="512" y2="1024">
      <stop offset="0" stop-color="#fff" stop-opacity=".55"/>
      <stop offset=".18" stop-color="#fff" stop-opacity="0"/>
      <stop offset=".85" stop-color="#000" stop-opacity="0"/>
      <stop offset="1" stop-color="#000" stop-opacity=".18"/>
    </linearGradient>
  </defs>
  <g clip-path="url(#${p}clip)">
    <rect width="1024" height="1024" fill="url(#${p}bg)"/>
    <rect width="1024" height="1024" fill="url(#${p}hl)"/>
    ${inner}
    <path d="${SQ}" fill="none" stroke="url(#${p}rim)" stroke-width="10"/>
  </g>`
}

// ① 余额环：一枚硬币，边缘是预算进度环，中间是 ¥
function iconRing(p) {
  const inner = `
  <defs>
    <linearGradient id="${p}w" gradientUnits="userSpaceOnUse" x1="512" y1="200" x2="512" y2="824">
      <stop offset="0" stop-color="#FFFFFF"/><stop offset="1" stop-color="#FFE3DA"/>
    </linearGradient>
    <filter id="${p}sh" x="-30%" y="-30%" width="160%" height="170%">
      <feDropShadow dx="0" dy="20" stdDeviation="24" flood-color="#8F120E" flood-opacity=".32"/>
    </filter>
  </defs>
  <g filter="url(#${p}sh)" fill="none" stroke-linecap="round" stroke-linejoin="round">
    <circle cx="512" cy="512" r="288" stroke="#fff" stroke-opacity=".26" stroke-width="62"/>
    <circle cx="512" cy="512" r="288" stroke="url(#${p}w)" stroke-width="62"
      stroke-dasharray="1320 1810" transform="rotate(-90 512 512)"/>
    <g stroke="url(#${p}w)" stroke-width="46">
      <path d="M404 362 L512 506 L620 362"/>
      <path d="M512 506 V672"/>
      <path d="M432 540 H592"/>
      <path d="M432 614 H592"/>
    </g>
  </g>`
  return shell(p, [[0, '#FF9068'], [0.55, '#F4503F'], [1, '#E0302B']], inner)
}

// ② 口袋：磨砂白的口袋里露出一枚金币
function iconPocket(p) {
  const inner = `
  <defs>
    <linearGradient id="${p}coin" gradientUnits="userSpaceOnUse" x1="512" y1="180" x2="512" y2="520">
      <stop offset="0" stop-color="#FFE9A6"/><stop offset="1" stop-color="#F6A623"/>
    </linearGradient>
    <linearGradient id="${p}coin2" gradientUnits="userSpaceOnUse" x1="512" y1="230" x2="512" y2="470">
      <stop offset="0" stop-color="#FFF4CF"/><stop offset="1" stop-color="#FBBF45"/>
    </linearGradient>
    <linearGradient id="${p}pk" gradientUnits="userSpaceOnUse" x1="512" y1="400" x2="512" y2="850">
      <stop offset="0" stop-color="#FFFFFF"/><stop offset="1" stop-color="#FFE0D6"/>
    </linearGradient>
    <linearGradient id="${p}hem" gradientUnits="userSpaceOnUse" x1="512" y1="404" x2="512" y2="500">
      <stop offset="0" stop-color="#FFFFFF"/><stop offset="1" stop-color="#FFEDE6"/>
    </linearGradient>
    <filter id="${p}sh" x="-30%" y="-30%" width="160%" height="170%">
      <feDropShadow dx="0" dy="24" stdDeviation="28" flood-color="#8F120E" flood-opacity=".34"/>
    </filter>
    <filter id="${p}sh2" x="-30%" y="-30%" width="160%" height="160%">
      <feDropShadow dx="0" dy="10" stdDeviation="14" flood-color="#8F120E" flood-opacity=".28"/>
    </filter>
    <clipPath id="${p}pkclip">
      <path d="M236 446 a44 44 0 0 1 44 -44 H744 a44 44 0 0 1 44 44 V640 Q788 682 752 706 L560 836 Q512 868 464 836 L272 706 Q236 682 236 640 Z"/>
    </clipPath>
  </defs>
  <g filter="url(#${p}sh2)">
    <circle cx="512" cy="346" r="178" fill="url(#${p}coin)"/>
    <circle cx="512" cy="346" r="128" fill="url(#${p}coin2)"/>
  </g>
  <g filter="url(#${p}sh)">
    <path d="M236 446 a44 44 0 0 1 44 -44 H744 a44 44 0 0 1 44 44 V640 Q788 682 752 706 L560 836 Q512 868 464 836 L272 706 Q236 682 236 640 Z" fill="url(#${p}pk)"/>
  </g>
  <g clip-path="url(#${p}pkclip)">
    <rect x="236" y="402" width="552" height="104" fill="url(#${p}hem)"/>
    <rect x="236" y="504" width="552" height="6" fill="#E9A090" opacity=".55"/>
  </g>
  <g fill="none" stroke="#EDA493" stroke-width="8" stroke-linecap="round" stroke-dasharray="26 20" opacity=".8">
    <path d="M284 548 V632 Q284 660 308 676 L486 796 Q512 814 538 796 L716 676 Q740 660 740 632 V548"/>
  </g>`
  return shell(p, [[0, '#FF8E66'], [0.55, '#F24E3E'], [1, '#DE2F2A']], inner)
}

// ③ 小票：深色底上一张白色小票，最后一行合计是暖色
function iconReceipt(p) {
  const teeth = []
  const x0 = 322
  const x1 = 702
  const n = 6
  const w = (x1 - x0) / n
  for (let i = 0; i < n; i++) {
    const a = x1 - i * w
    teeth.push(`L${(a - w / 2).toFixed(1)} 790 L${(a - w).toFixed(1)} 832`)
  }
  const body = `M${x0} 254 a46 46 0 0 1 46 -46 H${x1 - 46} a46 46 0 0 1 46 46 V832 ${teeth.join(' ')} Z`
  const inner = `
  <defs>
    <linearGradient id="${p}pp" gradientUnits="userSpaceOnUse" x1="512" y1="208" x2="512" y2="832">
      <stop offset="0" stop-color="#FFFFFF"/><stop offset="1" stop-color="#E9E9EE"/>
    </linearGradient>
    <linearGradient id="${p}tot" gradientUnits="userSpaceOnUse" x1="382" y1="0" x2="642" y2="0">
      <stop offset="0" stop-color="#FF9A62"/><stop offset="1" stop-color="#F0443A"/>
    </linearGradient>
    <filter id="${p}sh" x="-40%" y="-30%" width="180%" height="170%">
      <feDropShadow dx="0" dy="30" stdDeviation="34" flood-color="#000" flood-opacity=".5"/>
    </filter>
  </defs>
  <g transform="rotate(-7 512 512) translate(512 520) scale(1.12) translate(-512 -520)">
    <path d="${body}" fill="url(#${p}pp)" filter="url(#${p}sh)"/>
    <rect x="382" y="300" width="190" height="40" rx="20" fill="#1C1C1E" opacity=".86"/>
    <rect x="382" y="392" width="260" height="40" rx="20" fill="#1C1C1E" opacity=".28"/>
    <rect x="382" y="484" width="150" height="40" rx="20" fill="#1C1C1E" opacity=".28"/>
    <rect x="382" y="620" width="260" height="60" rx="30" fill="url(#${p}tot)"/>
  </g>`
  return shell(p, [[0, '#45454B'], [1, '#141416']], inner, { highlight: 0.16 })
}

// ④ 日出：半枚金币落进一道缝，也像海平线上的太阳
function iconSunrise(p) {
  const inner = `
  <defs>
    <linearGradient id="${p}sun" gradientUnits="userSpaceOnUse" x1="512" y1="300" x2="512" y2="590">
      <stop offset="0" stop-color="#FFFBEA"/><stop offset="1" stop-color="#FFD071"/>
    </linearGradient>
    <linearGradient id="${p}slot" gradientUnits="userSpaceOnUse" x1="512" y1="560" x2="512" y2="650">
      <stop offset="0" stop-color="#86100E"/><stop offset="1" stop-color="#B3221E"/>
    </linearGradient>
    <linearGradient id="${p}ref" gradientUnits="userSpaceOnUse" x1="512" y1="650" x2="512" y2="900">
      <stop offset="0" stop-color="#FFE7B0" stop-opacity=".5"/><stop offset="1" stop-color="#FFE7B0" stop-opacity="0"/>
    </linearGradient>
    <clipPath id="${p}half"><rect x="0" y="0" width="1024" height="604"/></clipPath>
    <filter id="${p}glow" x="-50%" y="-50%" width="200%" height="200%">
      <feGaussianBlur stdDeviation="46"/>
    </filter>
  </defs>
  <circle cx="512" cy="590" r="270" fill="#FFE6A0" opacity=".42" filter="url(#${p}glow)"/>
  <rect x="186" y="566" width="652" height="76" rx="38" fill="url(#${p}slot)"/>
  <g clip-path="url(#${p}half)">
    <circle cx="512" cy="604" r="252" fill="url(#${p}sun)"/>
    <circle cx="512" cy="604" r="184" fill="none" stroke="#fff" stroke-opacity=".5" stroke-width="14"/>
  </g>
  <rect x="302" y="676" width="420" height="22" rx="11" fill="url(#${p}ref)"/>
  <rect x="362" y="728" width="300" height="20" rx="10" fill="url(#${p}ref)" opacity=".7"/>
  <rect x="422" y="778" width="180" height="18" rx="9" fill="url(#${p}ref)" opacity=".45"/>`
  return shell(p, [[0, '#FFB067'], [0.5, '#F5593F'], [1, '#D52A2A']], inner, { highlight: 0.22 })
}

// ⑤ 夜环：深色底，发光的渐变进度环
function iconNightRing(p) {
  const inner = `
  <defs>
    <linearGradient id="${p}arc" gradientUnits="userSpaceOnUse" x1="250" y1="760" x2="780" y2="250">
      <stop offset="0" stop-color="#F23B34"/><stop offset=".55" stop-color="#FF7A4D"/><stop offset="1" stop-color="#FFC56B"/>
    </linearGradient>
    <linearGradient id="${p}w" gradientUnits="userSpaceOnUse" x1="512" y1="380" x2="512" y2="660">
      <stop offset="0" stop-color="#FFFFFF"/><stop offset="1" stop-color="#D9D9DE"/>
    </linearGradient>
    <filter id="${p}glow" x="-50%" y="-50%" width="200%" height="200%">
      <feGaussianBlur stdDeviation="30"/>
    </filter>
  </defs>
  <g fill="none" stroke-linecap="round" stroke-linejoin="round">
    <circle cx="512" cy="512" r="288" stroke="#fff" stroke-opacity=".09" stroke-width="62"/>
    <circle cx="512" cy="512" r="288" stroke="url(#${p}arc)" stroke-width="62" opacity=".55"
      stroke-dasharray="1320 1810" transform="rotate(-90 512 512)" filter="url(#${p}glow)"/>
    <circle cx="512" cy="512" r="288" stroke="url(#${p}arc)" stroke-width="62"
      stroke-dasharray="1320 1810" transform="rotate(-90 512 512)"/>
    <g stroke="url(#${p}w)" stroke-width="46">
      <path d="M404 362 L512 506 L620 362"/>
      <path d="M512 506 V672"/>
      <path d="M432 540 H592"/>
      <path d="M432 614 H592"/>
    </g>
  </g>`
  return shell(p, [[0, '#3A3A40'], [1, '#101012']], inner, { highlight: 0.14 })
}

const ICONS = [
  { key: 'ring', name: '① 余额环', draw: iconRing },
  { key: 'pocket', name: '② 口袋', draw: iconPocket },
  { key: 'receipt', name: '③ 小票', draw: iconReceipt },
  { key: 'sunrise', name: '④ 日出', draw: iconSunrise },
  { key: 'night', name: '⑤ 夜环', draw: iconNightRing },
]

function svg(icon, prefix, px) {
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="${px}" height="${px}">${icon.draw(prefix)}</svg>`
}

if (typeof module !== 'undefined') module.exports = { ICONS, svg }
