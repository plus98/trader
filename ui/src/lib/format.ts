// Persian formatting helpers: digits, money in USDT or Toman, Jalali dates, relative times.
export type Unit = 'usdt' | 'tmn'

const num = (digits: number) => new Intl.NumberFormat('fa-IR', { maximumFractionDigits: digits })
const compact = new Intl.NumberFormat('fa-IR', { notation: 'compact', maximumFractionDigits: 2 })

export const UNIT_LABEL: Record<Unit, string> = { usdt: 'تتر', tmn: 'تومان' }

export function money(v: number | null | undefined, unit: Unit, opts: { compact?: boolean; sign?: boolean } = {}) {
  if (v == null || Number.isNaN(v)) return '—'
  const abs = Math.abs(v)
  let s: string
  if (unit === 'tmn') s = opts.compact || abs >= 1e7 ? compact.format(abs) : num(0).format(abs)
  else s = num(abs >= 1000 ? 0 : 2).format(abs)
  const sign = opts.sign ? (v > 0 ? '+' : v < 0 ? '−' : '') : v < 0 ? '−' : ''
  return `${sign}${s} ${UNIT_LABEL[unit]}`
}

export function axisNumber(v: number) {
  return compact.format(v)
}

export function pct(v: number | null | undefined) {
  if (v == null || Number.isNaN(v)) return '—'
  const sign = v > 0 ? '+' : v < 0 ? '−' : ''
  return `${sign}${num(2).format(Math.abs(v))}٪`
}

export function qty(v: number) {
  return num(v >= 1 ? 4 : 8).format(v)
}

const dayFmt = new Intl.DateTimeFormat('fa-IR-u-ca-persian', { month: 'long', day: 'numeric' })
const fullFmt = new Intl.DateTimeFormat('fa-IR-u-ca-persian', {
  year: 'numeric', month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit',
})
const timeFmt = new Intl.DateTimeFormat('fa-IR', { hour: '2-digit', minute: '2-digit' })

export const fullDate = (ts: number) => fullFmt.format(new Date(ts * 1000))
export const axisDate = (ts: number, range: string) =>
  range === '1d' ? timeFmt.format(new Date(ts * 1000)) : dayFmt.format(new Date(ts * 1000))

const rel = new Intl.RelativeTimeFormat('fa', { numeric: 'auto' })
export function ago(ts: number, now = Date.now() / 1000) {
  const d = ts - now
  const a = Math.abs(d)
  if (a < 60) return 'همین حالا'
  if (a < 3600) return rel.format(Math.round(d / 60), 'minute')
  if (a < 86400) return rel.format(Math.round(d / 3600), 'hour')
  return rel.format(Math.round(d / 86400), 'day')
}

export const ASSET_FA: Record<string, string> = {
  BTC: 'بیت‌کوین', XAUT: 'طلا', PAXG: 'طلا (PAXG)', ETH: 'اتریوم', SOL: 'سولانا', XRP: 'ریپل',
  DOGE: 'دوج‌کوین', BCH: 'بیت‌کوین کش', TRX: 'ترون', BNB: 'بی‌ان‌بی', USDT: 'تتر', TMN: 'تومان',
  PEPE: 'پپه', USOON: 'نفت (USO)', ADA: 'کاردانو', LTC: 'لایت‌کوین', TON: 'تون',
}
export const assetName = (a: string) => ASSET_FA[a] ?? a
export const AGENT_FA: Record<string, string> = { wallex: 'والکس', nobitex: 'نوبیتکس' }
export const agentName = (id: string) => AGENT_FA[id] ?? id
