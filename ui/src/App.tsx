import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Activity as ActivityIcon, ArrowDownLeft, ArrowLeftRight, ArrowUpRight, Ban, Bot, ChevronDown, ExternalLink,
  ShieldAlert, Sparkles, TrendingDown, TrendingUp,
} from 'lucide-react'
import { Area, AreaChart, CartesianGrid, Line, XAxis, YAxis } from 'recharts'

import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { ChartContainer, ChartTooltip, type ChartConfig } from '@/components/ui/chart'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
import {
  agentName, ago, assetName, axisDate, axisNumber, fullDate, money, pct, qty, type Unit, UNIT_LABEL,
} from '@/lib/format'
import { cn } from '@/lib/utils'

// ------------------------------------------------------------------ types
type Activity = {
  ts: number; agent: string; kind: 'buy' | 'sell' | 'convert' | 'trend_on' | 'trend_off' | 'stop' | 'skipped'
  market: string; symbol: string; qty?: number; amount?: number | null; fee?: number; effect?: number | null
  strategy?: 'core' | 'satellite' | 'convert'; detail?: string; confidence?: number
}
type Summary = {
  now: number; unit: 'USDT' | 'TMN'
  agents: { id: string; capital: number | null; alive: boolean; paused: boolean; mode: string; last_seen: number
            markets_tracked?: number; markets_eligible?: number; trends?: Record<string, boolean | null>
            drawdown_pct?: number | null }[]
  markets: string[]
  capital: { points: [number, number][]; start: number | null; end: number | null; change: number | null
             change_pct: number | null; benchmark_hold_btc: [number, number][] }
  stats: { trades: number; buys: number; sells: number; realized: number; fees: number; converts: number }
  activity: Activity[]
  holdings: { agent: string; asset: string; qty: number; value: number }[]
  llm: { calls: number; failed: number; cost: number | null; cost_usd: number; per_day: number | null
         input_tokens: number; output_tokens: number
         by_purpose: { purpose: string; calls: number; cost: number | null; cost_usd: number }[] }
  events: { ts: number; level: string; kind: string; message: string; agent: string }[]
}

const TOGGLE = 'px-3 data-[state=on]:bg-primary data-[state=on]:text-primary-foreground'
const RANGES: [string, string][] = [['1d', '۲۴ ساعت'], ['7d', '۷ روز'], ['30d', '۳۰ روز'], ['all', 'همه']]
const RANGE_PHRASE: Record<string, string> = { '1d': 'در ۲۴ ساعت گذشته', '7d': 'در ۷ روز گذشته',
  '30d': 'در ۳۰ روز گذشته', all: 'از ابتدا' }

function useStored<T extends string>(key: string, initial: T) {
  const [v, setV] = useState<T>(() => (localStorage.getItem(key) as T) || initial)
  const set = useCallback((x: T) => { setV(x); localStorage.setItem(key, x) }, [key])
  return [v, set] as const
}

function useSummary(q: Record<string, string>) {
  const [data, setData] = useState<Summary | null>(null)
  const [error, setError] = useState<string | null>(null)
  const query = new URLSearchParams(q).toString()
  useEffect(() => {
    let alive = true
    const load = () => fetch(`/api/summary?${query}`, { cache: 'no-store' })
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(String(r.status)))))
      .then((d) => { if (alive) { setData(d); setError(null) } })
      .catch(() => alive && setError('ارتباط با عامل برقرار نیست'))
    load()
    const t = setInterval(load, 30_000)
    return () => { alive = false; clearInterval(t) }
  }, [query])
  return { data, error }
}

// ------------------------------------------------------------------ app
export default function App() {
  const [unit, setUnit] = useStored<Unit>('unit', 'usdt')
  const [range, setRange] = useStored<string>('range', '7d')
  const [agent, setAgent] = useStored<string>('agent', 'all')
  const [market, setMarket] = useStored<string>('market', 'all')
  const { data, error } = useSummary({ unit, range, agent, market })
  const multiAgent = (data?.agents.length ?? 0) > 1

  return (
    <div className="mx-auto max-w-5xl space-y-4 p-4 pb-12 md:p-6">
      <header className="flex flex-wrap items-center gap-3">
        <h1 className="text-xl font-bold">عامل معامله‌گر</h1>
        {data?.agents.map((a) => (
          <Badge key={a.id} variant="secondary" className="gap-1.5">
            <span className={cn('size-2 rounded-full', a.alive ? (a.paused ? 'bg-amber-500' : 'bg-emerald-500') : 'bg-red-500')} />
            {agentName(a.id)} · {a.alive ? (a.paused ? 'متوقف (بدون ورود جدید)' : 'فعال') : 'قطع'}
          </Badge>
        ))}
        <span className="ms-auto text-xs text-muted-foreground">
          {error ? `⚠ ${error}` : data ? `به‌روزرسانی ${ago(data.now)}` : 'در حال بارگذاری…'}
        </span>
      </header>

      {/* filters: one row above everything they scope */}
      <div className="flex flex-wrap items-center gap-2">
        <ToggleGroup type="single" variant="outline" value={unit} onValueChange={(v) => v && setUnit(v as Unit)}>
          <ToggleGroupItem value="usdt" className={TOGGLE}>دلار (تتر)</ToggleGroupItem>
          <ToggleGroupItem value="tmn" className={TOGGLE}>تومان</ToggleGroupItem>
        </ToggleGroup>
        <ToggleGroup type="single" variant="outline" value={range} onValueChange={(v) => v && setRange(v)}>
          {RANGES.map(([k, l]) => <ToggleGroupItem key={k} value={k} className={TOGGLE}>{l}</ToggleGroupItem>)}
        </ToggleGroup>
        <div className="flex gap-2 ms-auto">
          {multiAgent && (
            <Select value={agent} onValueChange={setAgent}>
              <SelectTrigger className="w-36"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">همه عامل‌ها</SelectItem>
                {data!.agents.map((a) => <SelectItem key={a.id} value={a.id}>{agentName(a.id)}</SelectItem>)}
              </SelectContent>
            </Select>
          )}
          <Select value={market} onValueChange={setMarket}>
            <SelectTrigger className="w-40"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="all">همه بازارها</SelectItem>
              {(data?.markets ?? []).map((m) => <SelectItem key={m} value={m}>{assetName(m)} ({m})</SelectItem>)}
            </SelectContent>
          </Select>
        </div>
      </div>

      {!data ? <Loading /> : (
        <>
          <CapitalCard data={data} unit={unit} range={range} market={market} />
          <Stats data={data} unit={unit} range={range} />
          <div className="grid gap-4 md:grid-cols-2">
            <StatusCard data={data} multiAgent={multiAgent} />
            <ClaudeCard data={data} unit={unit} range={range} />
          </div>
          <div className="grid gap-4 md:grid-cols-5">
            <ActivityCard className="md:col-span-3" items={data.activity} unit={unit} multiAgent={multiAgent} />
            <HoldingsCard className="md:col-span-2" data={data} unit={unit} multiAgent={multiAgent} />
          </div>
        </>
      )}

      <footer className="flex justify-center pt-2">
        <a href="/advanced" className="inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground">
          نمای فنی کامل (انگلیسی) <ExternalLink className="size-3" />
        </a>
      </footer>
    </div>
  )
}

function Loading() {
  return (
    <div className="space-y-4">
      <Skeleton className="h-80 w-full rounded-xl" />
      <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
        {[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-24 rounded-xl" />)}
      </div>
    </div>
  )
}

// ------------------------------------------------------------------ capital
const chartConfig = {
  capital: { label: 'سرمایه شما', theme: { light: '#257de0', dark: '#338ced' } },
  bench: { label: 'اگر فقط بیت‌کوین نگه می‌داشتید', theme: { light: '#f47230', dark: '#e76624' } },
} satisfies ChartConfig

function CapitalCard({ data, unit, range, market }: { data: Summary; unit: Unit; range: string; market: string }) {
  const c = data.capital
  const rows = useMemo(() => {
    const bench = new Map(c.benchmark_hold_btc)
    return c.points.map(([ts, v]) => ({ ts, capital: v, bench: bench.get(ts) }))
  }, [c])
  const hasBench = market === 'all' && c.benchmark_hold_btc.length > 1
  const span = rows.length > 1 ? rows[rows.length - 1].ts - rows[0].ts : 0
  const axisMode = span <= 2 * 86400 ? '1d' : '7d'
  const up = (c.change ?? 0) >= 0
  const title = market === 'all' ? 'سرمایه کل' : `ارزش ${assetName(market)} در حساب`
  return (
    <Card>
      <CardHeader className="pb-2">
        <CardDescription>{title}</CardDescription>
        <CardTitle className="text-3xl font-bold tabular-nums">{money(c.end, unit)}</CardTitle>
        <div className={cn('flex items-center gap-1 text-sm', up ? 'text-emerald-600 dark:text-emerald-400' : 'text-red-600 dark:text-red-400')}>
          {up ? <TrendingUp className="size-4" /> : <TrendingDown className="size-4" />}
          <span className="tabular-nums">{money(c.change, unit, { sign: true })} ({pct(c.change_pct)})</span>
          <span className="text-muted-foreground">{RANGE_PHRASE[range]}</span>
        </div>
      </CardHeader>
      <CardContent>
        {hasBench && (
          <div className="mb-2 flex flex-wrap gap-4 text-xs text-muted-foreground">
            <Legend className="bg-[#257de0] dark:bg-[#338ced]" label={chartConfig.capital.label} />
            <Legend className="bg-[#f47230] dark:bg-[#e76624]" label={chartConfig.bench.label} />
          </div>
        )}
        {rows.length < 2 ? (
          <div className="grid h-64 place-items-center text-sm text-muted-foreground">داده‌ی کافی برای نمودار در این بازه نیست</div>
        ) : (
          <ChartContainer config={chartConfig} className="aspect-auto h-64 w-full" dir="ltr">
            <AreaChart data={rows} margin={{ top: 8, right: 14, left: 4, bottom: 0 }}>
              <defs>
                <linearGradient id="fillCapital" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor="var(--color-capital)" stopOpacity={0.22} />
                  <stop offset="100%" stopColor="var(--color-capital)" stopOpacity={0} />
                </linearGradient>
              </defs>
              <CartesianGrid vertical={false} />
              <XAxis dataKey="ts" type="number" domain={['dataMin', 'dataMax']} scale="time" tickLine={false}
                     axisLine={false} minTickGap={48} tickFormatter={(t) => axisDate(t, axisMode)} />
              <YAxis orientation="right" width={58} tickLine={false} axisLine={false} tick={{ fontSize: 11 }}
                     domain={['auto', 'auto']} tickFormatter={axisNumber} />
              <ChartTooltip cursor={{ strokeWidth: 1 }} content={<ChartTip unit={unit} />} />
              <Area dataKey="capital" type="monotone" stroke="var(--color-capital)" strokeWidth={2}
                    fill="url(#fillCapital)" isAnimationActive={false} />
              {hasBench && <Line dataKey="bench" type="monotone" stroke="var(--color-bench)" strokeWidth={2}
                                 dot={false} connectNulls isAnimationActive={false} />}
            </AreaChart>
          </ChartContainer>
        )}
      </CardContent>
    </Card>
  )
}

function Legend({ className, label }: { className: string; label: string }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      <span className={cn('inline-block h-0.5 w-4 rounded', className)} />{label}
    </span>
  )
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function ChartTip({ active, payload, unit }: any) {
  if (!active || !payload?.length) return null
  const row = payload[0].payload as { ts: number; capital: number; bench?: number }
  return (
    <div dir="rtl" className="rounded-lg border bg-popover px-3 py-2 text-xs shadow-md">
      <div className="text-sm font-bold tabular-nums">{money(row.capital, unit)}</div>
      {row.bench != null && (
        <div className="flex items-center gap-1.5 text-muted-foreground">
          <span className="inline-block h-0.5 w-3 rounded" style={{ background: 'var(--color-bench)' }} />
          <span className="tabular-nums text-foreground">{money(row.bench, unit)}</span> فقط بیت‌کوین
        </div>
      )}
      <div className="mt-1 text-muted-foreground">{fullDate(row.ts)}</div>
    </div>
  )
}

// ------------------------------------------------------------------ stats
function Stats({ data, unit, range }: { data: Summary; unit: Unit; range: string }) {
  const s = data.stats
  const tiles: [string, string, string, number | null][] = [
    ['تغییر سرمایه', money(data.capital.change, unit, { sign: true }), RANGE_PHRASE[range], data.capital.change],
    ['سود / زیان قطعی', money(s.realized, unit, { sign: true }), 'از معاملات بسته‌شده', s.realized],
    ['کارمزد پرداختی', money(s.fees, unit), 'به صرافی', null],
    ['تعداد معامله', new Intl.NumberFormat('fa-IR').format(s.trades),
      `${new Intl.NumberFormat('fa-IR').format(s.buys)} خرید · ${new Intl.NumberFormat('fa-IR').format(s.sells)} فروش`, null],
  ]
  return (
    <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
      {tiles.map(([label, value, sub, signed]) => (
        <Card key={label} className="gap-1 py-4">
          <CardContent className="space-y-1 px-4">
            <div className="text-xs text-muted-foreground">{label}</div>
            <div className={cn('text-lg font-bold tabular-nums',
              signed != null && signed > 0 && 'text-emerald-600 dark:text-emerald-400',
              signed != null && signed < 0 && 'text-red-600 dark:text-red-400')}>{value}</div>
            <div className="text-xs text-muted-foreground">{sub}</div>
          </CardContent>
        </Card>
      ))}
    </div>
  )
}

// ------------------------------------------------------------------ activity
const STRATEGY_FA = { core: 'هسته: روند بیت‌کوین و طلا', satellite: 'ماهواره: شکست قیمت', convert: 'تبدیل نقدینگی' }

function describe(a: Activity, unit: Unit): { icon: React.ReactNode; title: string; sub: string; tone: string } {
  const name = assetName(a.market)
  switch (a.kind) {
    case 'buy':
      return { icon: <ArrowDownLeft className="size-4" />, tone: 'text-sky-600 dark:text-sky-400',
        title: `خرید ${qty(a.qty ?? 0)} ${name}`, sub: `${money(a.amount, unit)} · ${STRATEGY_FA[a.strategy ?? 'satellite']}` }
    case 'sell':
      return { icon: <ArrowUpRight className="size-4" />, tone: 'text-violet-600 dark:text-violet-400',
        title: `فروش ${qty(a.qty ?? 0)} ${name}`, sub: `${money(a.amount, unit)} · ${STRATEGY_FA[a.strategy ?? 'satellite']}` }
    case 'convert':
      return { icon: <ArrowLeftRight className="size-4" />, tone: 'text-teal-600 dark:text-teal-400',
        title: 'تبدیل تومان به تتر', sub: `${money(a.amount, unit)} · نگه‌داری نقدینگی به دلار` }
    case 'trend_on':
      return { icon: <TrendingUp className="size-4" />, tone: 'text-emerald-600 dark:text-emerald-400',
        title: `روند ${name} صعودی شد`, sub: 'بالای میانگین ۱۰۰ روزه؛ هسته خرید می‌کند' }
    case 'trend_off':
      return { icon: <TrendingDown className="size-4" />, tone: 'text-red-600 dark:text-red-400',
        title: `روند ${name} نزولی شد`, sub: 'زیر میانگین ۱۰۰ روزه؛ هسته در تتر منتظر می‌ماند' }
    case 'stop':
      return { icon: <ShieldAlert className="size-4" />, tone: 'text-amber-600 dark:text-amber-400',
        title: `حد ضرر اضطراری ${name} فعال شد`, sub: 'تا ریست شدن روند، خرید دوباره انجام نمی‌شود' }
    case 'skipped':
      return { icon: <Ban className="size-4" />, tone: 'text-muted-foreground',
        title: `ورود به ${name} رد شد`,
        sub: `Claude با اطمینان ${new Intl.NumberFormat('fa-IR').format(Math.round((a.confidence ?? 0) * 100))}٪ تأیید نکرد` }
  }
}

function ActivityCard({ items, unit, multiAgent, className }: { items: Activity[]; unit: Unit; multiAgent: boolean; className?: string }) {
  return (
    <Card className={className}>
      <CardHeader>
        <CardTitle>آخرین کارهای عامل‌ها</CardTitle>
        <CardDescription>هر کار و اثر آن روی سرمایه</CardDescription>
      </CardHeader>
      <CardContent className="max-h-[28rem] overflow-y-auto">
        {items.length === 0 ? (
          <div className="py-10 text-center text-sm text-muted-foreground">در این بازه کاری انجام نشده است</div>
        ) : (
          <ul className="divide-y">
            {items.map((a, i) => {
              const d = describe(a, unit)
              return (
                <li key={`${a.ts}-${i}`} className="flex items-start gap-3 py-3" title={a.detail || fullDate(a.ts)}>
                  <span className={cn('mt-0.5 grid size-8 shrink-0 place-items-center rounded-full bg-muted', d.tone)}>{d.icon}</span>
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
                      {d.title}
                      {multiAgent && <Badge variant="outline" className="text-[10px]">{agentName(a.agent)}</Badge>}
                    </div>
                    <div className="truncate text-xs text-muted-foreground">{d.sub}</div>
                  </div>
                  <div className="shrink-0 text-left">
                    {a.effect != null ? (
                      <div className={cn('text-sm font-bold tabular-nums', a.effect >= 0 ? 'text-emerald-600 dark:text-emerald-400' : 'text-red-600 dark:text-red-400')}>
                        {money(a.effect, unit, { sign: true })}
                      </div>
                    ) : null}
                    <div className="text-xs text-muted-foreground">{ago(a.ts)}</div>
                  </div>
                </li>
              )
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  )
}

// ------------------------------------------------------------------ holdings
function HoldingsCard({ data, unit, multiAgent, className }: { data: Summary; unit: Unit; multiAgent: boolean; className?: string }) {
  const total = data.holdings.reduce((s, h) => s + h.value, 0)
  return (
    <Card className={className}>
      <CardHeader>
        <CardTitle>دارایی‌های فعلی</CardTitle>
        <CardDescription>{UNIT_LABEL[unit] === 'تتر' ? 'ارزش به تتر' : 'ارزش به تومان'}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {data.holdings.length === 0 && <div className="py-6 text-center text-sm text-muted-foreground">دارایی‌ای نیست</div>}
        {data.holdings.map((h) => {
          const share = total ? (h.value / total) * 100 : 0
          return (
            <div key={`${h.agent}-${h.asset}`} className="space-y-1">
              <div className="flex items-center justify-between text-sm">
                <span className="font-medium">{assetName(h.asset)} {multiAgent && <span className="text-xs text-muted-foreground">· {agentName(h.agent)}</span>}</span>
                <span className="tabular-nums">{money(h.value, unit)}</span>
              </div>
              <div className="h-1.5 overflow-hidden rounded-full bg-muted">
                <div className="h-full rounded-full bg-[#257de0] dark:bg-[#338ced]" style={{ width: `${Math.max(share, 1)}%` }} />
              </div>
              <div className="text-xs text-muted-foreground tabular-nums">{pct(share).replace('+', '')} از سرمایه</div>
            </div>
          )
        })}
      </CardContent>
    </Card>
  )
}

// ------------------------------------------------------------------ agent status
const fa = (n: number) => new Intl.NumberFormat('fa-IR').format(n)
const EVENT_FA: Record<string, string> = {
  engine: 'موتور', trade: 'معامله', core: 'هسته', universe: 'بازارها', sweep: 'تبدیل تومان', experiment: 'آزمایش',
  exchange: 'صرافی', learning: 'یادگیری', signals: 'سیگنال', macro: 'اخبار', portfolio: 'سبد', migration: 'انتقال',
}

function StatusCard({ data, multiAgent }: { data: Summary; multiAgent: boolean }) {
  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="flex items-center gap-2 text-base"><Bot className="size-4" /> وضعیت عامل</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        {data.agents.map((a) => {
          const state = !a.alive ? ['قطع است', 'bg-red-500', 'text-red-600 dark:text-red-400']
            : a.paused ? ['کار می‌کند، ورود جدید متوقف', 'bg-amber-500', 'text-amber-600 dark:text-amber-400']
            : ['در حال کار', 'bg-emerald-500', 'text-emerald-600 dark:text-emerald-400']
          const trends = Object.entries(a.trends ?? {})
          return (
            <div key={a.id} className="space-y-2">
              <div className="flex items-center gap-2">
                <span className={cn('relative flex size-2.5')}>
                  {a.alive && !a.paused && <span className="absolute inline-flex size-full animate-ping rounded-full bg-emerald-400 opacity-60" />}
                  <span className={cn('relative inline-flex size-2.5 rounded-full', state[1])} />
                </span>
                <span className={cn('font-bold', state[2])}>{state[0]}</span>
                {multiAgent && <Badge variant="outline">{agentName(a.id)}</Badge>}
                <span className="ms-auto text-xs text-muted-foreground">
                  {a.last_seen ? `آخرین گزارش ${ago(a.last_seen)}` : 'هنوز گزارشی نداده'}
                </span>
              </div>
              <dl className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-sm">
                <dt className="text-muted-foreground">حالت</dt>
                <dd>{a.mode === 'live' ? 'معامله با پول واقعی' : 'آزمایشی (بدون پول واقعی)'}</dd>
                {a.markets_eligible != null && <>
                  <dt className="text-muted-foreground">بازارهای قابل معامله</dt>
                  <dd className="tabular-nums">{fa(a.markets_eligible)} از {fa(a.markets_tracked ?? 0)} بازار</dd>
                </>}
                {trends.length > 0 && <>
                  <dt className="text-muted-foreground">روند هسته</dt>
                  <dd className="flex flex-wrap gap-1">
                    {trends.map(([asset, on]) => (
                      <Badge key={asset} variant={on ? 'default' : 'secondary'} className="font-normal">
                        {assetName(asset)}: {on ? 'صعودی، نگه‌داری' : 'نزولی، در تتر'}
                      </Badge>
                    ))}
                  </dd>
                </>}
                {a.drawdown_pct != null && <>
                  <dt className="text-muted-foreground">فاصله از بیشترین سرمایه</dt>
                  <dd className="tabular-nums">{pct(-a.drawdown_pct)}</dd>
                </>}
              </dl>
            </div>
          )
        })}
        {data.events.length > 0 && (
          <details className="group rounded-lg border px-3 py-2 text-sm">
            <summary className="flex cursor-pointer list-none items-center gap-1.5 text-muted-foreground">
              <ActivityIcon className="size-3.5" /> آخرین رویدادها
              <ChevronDown className="ms-auto size-4 transition-transform group-open:rotate-180" />
            </summary>
            <ul className="mt-2 space-y-1.5">
              {data.events.map((e, i) => (
                <li key={i} className="flex items-baseline gap-2 text-xs">
                  <span className="shrink-0 text-muted-foreground">{ago(e.ts)}</span>
                  <Badge variant={e.level === 'error' ? 'destructive' : 'outline'} className="shrink-0 font-normal">
                    {EVENT_FA[e.kind] ?? e.kind}
                  </Badge>
                  <span dir="ltr" className="truncate text-start" title={e.message}>{e.message}</span>
                </li>
              ))}
            </ul>
          </details>
        )}
      </CardContent>
    </Card>
  )
}

// ------------------------------------------------------------------ Claude cost
const PURPOSE_FA: Record<string, string> = {
  review: 'بررسی ورود به معامله', macro: 'تحلیل کانال‌های خبری', signals: 'خواندن سیگنال کانال‌ها',
  lesson: 'درس‌گرفتن از معاملات',
}

function ClaudeCard({ data, unit, range }: { data: Summary; unit: Unit; range: string }) {
  const l = data.llm
  const max = Math.max(...l.by_purpose.map((p) => p.cost_usd), 1e-9)
  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="flex items-center gap-2 text-base"><Sparkles className="size-4" /> هزینه هوش مصنوعی (Claude)</CardTitle>
        <CardDescription>برآورد به قیمت API · با اشتراک Claude پرداخت می‌شود</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div>
          <div className="text-2xl font-bold tabular-nums">{money(l.cost, unit)}</div>
          <div className="text-xs text-muted-foreground">
            {RANGE_PHRASE[range]} · {fa(l.calls)} درخواست{l.failed ? ` (${fa(l.failed)} ناموفق)` : ''}
            {l.per_day != null && ` · میانگین روزانه ${money(l.per_day, unit)}`}
          </div>
        </div>
        {l.by_purpose.length === 0 ? (
          <div className="text-sm text-muted-foreground">در این بازه درخواستی ثبت نشده</div>
        ) : (
          <ul className="space-y-2">
            {l.by_purpose.map((p) => (
              <li key={p.purpose} className="space-y-1 text-sm">
                <div className="flex justify-between gap-2">
                  <span>{PURPOSE_FA[p.purpose] ?? p.purpose} <span className="text-xs text-muted-foreground">({fa(p.calls)})</span></span>
                  <span className="tabular-nums">{money(p.cost, unit)}</span>
                </div>
                <div className="h-1.5 rounded-full bg-muted">
                  <div className="h-full rounded-full bg-primary/70" style={{ width: `${(p.cost_usd / max) * 100}%` }} />
                </div>
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  )
}
