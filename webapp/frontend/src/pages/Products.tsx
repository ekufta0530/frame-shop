// Product performance: which mouldings, mats, glazing etc. bring in sales and margin, across the
// stores picked in the facet bar (every card on the page follows it).
import { useMemo, useState } from 'react';
import {
  Bar, CartesianGrid, ComposedChart, Line, ReferenceLine, ResponsiveContainer, Scatter, ScatterChart, Tooltip,
  XAxis, YAxis, ZAxis,
} from 'recharts';
import { storage, useApi } from '../api';
import { Card, monthTicks, storeColor, useColors } from '../charts';
import { dlong, fmtShort, ml, monthRange, usd, usdFull } from '../format';
import {
  QUADRANTS, assignQuadrants, groupBy, mergeItems, monthlySeries, toCsv, totals,
  type Item, type ProductsResponse, type Quadrant,
} from '../products';
import type { StoreInfo } from '../types';

type Period = '12m' | '24m' | 'ytd' | 'all';
const PERIODS: Record<Period, string> = { '12m': 'Last 12 months', '24m': 'Last 24 months', ytd: 'This year', all: 'All time' };
const KIND_ORDER = ['Moulding', 'Mat', 'Fillet', 'Fabric', 'Glazing', 'Mounting', 'Stretching', 'Special', 'Mounting & services'];
const MATERIAL = new Set(['Moulding', 'Mat', 'Fillet', 'Fabric']);

function fromDate(p: Period): string {
  const d = new Date();
  if (p === 'all') return '2000-01-01';
  if (p === 'ytd') return `${d.getFullYear()}-01-01`;
  d.setMonth(d.getMonth() - (p === '12m' ? 12 : 24));
  return d.toISOString().slice(0, 10);
}

const pct = (v: number | null | undefined, digits = 1) => (v == null ? '—' : `${(v * 100).toFixed(digits)}%`);

export default function Products({ stores }: { stores: StoreInfo[] }) {
  const [period, setPeriod] = useState<Period>(() => storage.get('fs.products.period', '24m'));
  const res = useApi<ProductsResponse>(`/api/products?date_from=${fromDate(period)}`);
  const choose = (p: Period) => { setPeriod(p); storage.set('fs.products.period', p); };
  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Product performance</h1>
          <div className="sub">Sales, cost and margin for every moulding, mat, glazing and service sold</div>
        </div>
      </div>
      {res.error && <div className="error">{res.error}</div>}
      {res.loading && !res.data && <div className="loading">Loading…</div>}
      {res.data && <Board data={res.data} stores={stores} period={period} setPeriod={choose} />}
    </div>
  );
}

function Board({ data, stores, period, setPeriod }: {
  data: ProductsResponse; stores: StoreInfo[]; period: Period; setPeriod: (p: Period) => void;
}) {
  const c = useColors();
  const ids = data.stores.map((s) => s.id);
  const [picked, setPicked] = useState<string[]>(() => {
    const saved = storage.get<string[] | null>('fs.products.stores', null);
    const keep = saved?.filter((id) => ids.includes(id));
    return keep && keep.length ? keep : ids;
  });
  const selected = useMemo(() => new Set(picked.filter((id) => ids.includes(id))), [picked, ids]);
  const toggle = (id: string) => {
    const next = selected.has(id) ? picked.filter((x) => x !== id) : [...picked, id];
    setPicked(next); storage.set('fs.products.stores', next);
  };
  const setAll = (on: boolean) => { const next = on ? ids : []; setPicked(next); storage.set('fs.products.stores', next); };

  const [kind, setKind] = useState<string>('Moulding');
  const [vendor, setVendor] = useState('');
  const [q, setQ] = useState('');

  const all = useMemo(() => mergeItems(data.stores, selected), [data.stores, selected]);
  const kinds = useMemo(() => {
    const present = new Set(all.map((it) => it.kind));
    return [...KIND_ORDER.filter((k) => present.has(k)), ...[...present].filter((k) => !KIND_ORDER.includes(k)).sort()];
  }, [all]);
  const activeKind = kind === 'all' || kinds.includes(kind) ? kind : 'all';
  const ofKind = useMemo(() => all.filter((it) => activeKind === 'all' || it.kind === activeKind), [all, activeKind]);
  const vendors = useMemo(() => [...new Set(ofKind.map((it) => it.vendor).filter(Boolean))].sort(), [ofKind]);
  const activeVendor = vendors.includes(vendor) ? vendor : '';
  const view = useMemo(() => ofKind.filter((it) => !activeVendor || it.vendor === activeVendor), [ofKind, activeVendor]);
  const cuts = useMemo(() => assignQuadrants(view), [view]);
  const t = useMemo(() => totals(view), [view]);
  const allTotals = useMemo(() => totals(all), [all]);

  const slot = (id: string) => data.stores.find((s) => s.id === id)?.slot ?? stores.find((s) => s.id === id)?.slot ?? 99;
  const noCost = data.stores.filter((s) => selected.has(s.id) && !s.has_costs && !s.error);
  const broken = data.stores.filter((s) => selected.has(s.id) && s.error);
  const through = data.stores.filter((s) => selected.has(s.id) && s.data_through).map((s) => s.data_through!).sort()[0];

  return (
    <>
      <div className="facets" role="group" aria-label="Stores">
        <span className="lbl">Stores</span>
        {data.stores.map((s) => (
          <button key={s.id} type="button" className="facet" aria-pressed={selected.has(s.id)} onClick={() => toggle(s.id)}
            title={s.error ? `${s.name}: ${s.error}` : undefined}>
            <span className="dot" style={{ background: storeColor(c, s.slot) }} />{s.name}
            <span className="tierlbl">{s.on_prem ? 'on-prem' : 'cloud'}</span>
          </button>
        ))}
        {ids.length > 1 && (
          <span className="facet-all">
            <button type="button" className="btn small" onClick={() => setAll(true)}>All</button>
            <button type="button" className="btn small" onClick={() => setAll(false)}>None</button>
          </span>
        )}
      </div>

      <div className="toolbar">
        <div className="seg" role="group" aria-label="Period">
          {(Object.keys(PERIODS) as Period[]).map((p) => (
            <button key={p} type="button" aria-pressed={period === p} onClick={() => setPeriod(p)}>{PERIODS[p]}</button>
          ))}
        </div>
        {through && <span className="muted">data through {dlong(through)}</span>}
      </div>

      {broken.map((s) => <div className="banner" key={s.id}><b>{s.name}</b>: {s.error}. It's left out below.</div>)}
      {noCost.map((s) => (
        <div className="note" key={s.id}><b>{s.name}</b> has no product costs yet: its cost of goods is captured nightly from Lifesaver Cloud and appears here after the first run.</div>
      ))}
      {!selected.size && <div className="note">Pick at least one store above.</div>}

      {selected.size > 0 && (
        <>
          <div className="tiles" style={{ marginBottom: 12 }}>
            <Tile label="Product sales" value={usd(allTotals.sales)} sub={`${allTotals.items.toLocaleString()} items sold · all kinds`} />
            <Tile label="Material sales" value={usd(allTotals.costSales)} sub={`${pct(allTotals.costCoverage, 0)} of product sales have a real cost`} />
            <Tile label="Cost of goods" value={usd(allTotals.cost)} sub="moulding, mat, fillet & fabric" />
            <Tile label="Gross margin" value={usd(allTotals.margin)} sub={`${pct(allTotals.marginPct)} on material sales`} accent />
          </div>

          <div className="grid two" style={{ marginBottom: 12 }}>
            <KindTable items={all} active={activeKind} onPick={setKind} />
            <Card title="Material sales, cost and margin by month" info="Moulding, mat, fillet and fabric only: the components LifeSaver keeps a real cost for. Bars are sales and cost; the line is margin %.">
              <MonthlyMargin data={data} selected={selected} />
            </Card>
          </div>

          <div className="toolbar" style={{ marginTop: 18 }}>
            <span className="lbl">Kind</span>
            <div className="seg" role="group" aria-label="Kind">
              {[...kinds, 'all'].map((k) => (
                <button key={k} type="button" aria-pressed={activeKind === k} onClick={() => setKind(k)}>{k === 'all' ? 'All kinds' : k}</button>
              ))}
            </div>
            {vendors.length > 1 && (
              <select value={activeVendor} onChange={(e) => setVendor(e.target.value)} aria-label="Vendor">
                <option value="">All vendors</option>
                {vendors.map((v) => <option key={v} value={v}>{v}</option>)}
              </select>
            )}
            <input type="text" placeholder="Search items…" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search items" />
          </div>

          <div className="kpis">
            <Kpi label="Sales" value={usdFull(t.sales)} />
            <Kpi label="Cost" value={t.costSales ? usdFull(t.cost) : '—'} />
            <Kpi label="Margin" value={t.costSales ? usdFull(t.margin) : '—'} />
            <Kpi label="Margin %" value={pct(t.marginPct)} />
            <Kpi label="Items" value={t.items.toLocaleString()} />
          </div>

          <div className="grid two" style={{ marginBottom: 12 }}>
            <Card title="Sales vs margin, item by item"
              blurb={cuts.marginCut == null ? 'No real costs for this kind, so there is no margin to plot.'
                : `Right of the line: top quarter by sales (≥ ${usd(cuts.salesCut)}). Below the line: margin more than 5 points under this selection's ${pct(cuts.marginCut)} (under ${pct(cuts.lowCut)}).`}>
              <QuadrantScatter items={view} salesCut={cuts.salesCut} marginCut={cuts.lowCut} />
            </Card>
            {MATERIAL.has(activeKind) || activeKind === 'all'
              ? <VendorTable items={view} />
              : <Card title={`${activeKind}: no cost to compare`} blurb="LifeSaver records this kind's price as its cost, so there is no margin. Sales and how often it's chosen are below." ><QuadrantLegend items={view} /></Card>}
          </div>

          <ItemTable items={view} q={q} stores={data.stores.filter((s) => selected.has(s.id))} slot={slot} />

          <details className="more method">
            <summary>How these figures are built</summary>
            <ul>
              <li>Sales are each component's price on the work order after the order's discount, before tax. Voided orders and test orders are left out.</li>
              <li>Only moulding, mat, fillet and fabric carry a real cost in LifeSaver. Glazing, mounting and services record their price as "cost", so they show sales but no margin. Items whose recorded cost is about their price (typically in-stock items with no cost entered) are flagged <b>Check cost</b> and left out of cost and margin.</li>
              <li>On-prem stores: from the shop's LifeSaver database, with vendor and footage. Cloud stores: the cost is captured nightly from Lifesaver Cloud's own pricing. That pricing uses today's catalog, so orders whose prices have changed since the sale are scaled back to what was charged; orders with items no longer in the catalog give sales but no cost.</li>
              <li>Ratings compare items within what's selected. <b>Feature</b> = top quarter by sales with a healthy margin; <b>Reprice</b> = top quarter by sales with a margin more than 5 points under the selection's overall margin; <b>Keep</b> = lower sales, healthy margin; <b>Review</b> = lower sales, margin more than 5 points under.</li>
              <li>The same item at two stores is combined by its name; the store dots show where it sold.</li>
            </ul>
          </details>
        </>
      )}
    </>
  );
}

function Tile({ label, value, sub, accent }: { label: string; value: string; sub: string; accent?: boolean }) {
  return (
    <div className="tile">
      <p className="eyebrow">{label}</p>
      <p className={'value' + (accent ? ' good' : '')}>{value}</p>
      <p className="asof">{sub}</p>
    </div>
  );
}

function Kpi({ label, value }: { label: string; value: string }) {
  return <div className="kpi"><div className="muted" style={{ fontSize: 11 }}>{label}</div><div style={{ fontWeight: 650, fontSize: 16 }}>{value}</div></div>;
}

function KindTable({ items, active, onPick }: { items: Item[]; active: string; onPick: (k: string) => void }) {
  const rows = groupBy(items, (it) => it.kind);
  const total = rows.reduce((a, r) => a + r.sales, 0);
  return (
    <Card title="By kind" blurb="Click a row to look at its items">
      <div className="tablewrap"><table className="data">
        <thead><tr><th>Kind</th><th className="num">Sales</th><th className="num">Share</th><th className="num">Cost</th><th className="num">Margin</th><th className="num">Margin %</th></tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.key} className={r.key === active ? 'live' : ''} style={{ cursor: 'pointer' }} onClick={() => onPick(r.key)}>
              <th>{r.key}</th>
              <td className="num">{usdFull(r.sales)}</td>
              <td className="num">{pct(total ? r.sales / total : null, 0)}</td>
              <td className="num">{r.costSales ? usdFull(r.cost) : <span className="muted">no cost</span>}</td>
              <td className="num">{r.costSales ? usdFull(r.costSales - r.cost) : '—'}</td>
              <td className="num">{r.costSales ? pct((r.costSales - r.cost) / r.costSales) : '—'}</td>
            </tr>
          ))}
        </tbody>
      </table></div>
    </Card>
  );
}

function VendorTable({ items }: { items: Item[] }) {
  const rows = groupBy(items, (it) => it.vendor || '(not recorded)');
  return (
    <Card title="By vendor" blurb="Vendor is recorded by on-prem stores only">
      <div className="tablewrap" style={{ maxHeight: 330, overflowY: 'auto' }}><table className="data">
        <thead><tr><th>Vendor</th><th className="num">Items</th><th className="num">Uses</th><th className="num">Sales</th><th className="num">Margin</th><th className="num">Margin %</th></tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.key}>
              <th>{r.key}</th><td className="num">{r.items.toLocaleString()}</td><td className="num">{r.uses.toLocaleString()}</td>
              <td className="num">{usdFull(r.sales)}</td>
              <td className="num">{r.costSales ? usdFull(r.costSales - r.cost) : '—'}</td>
              <td className="num">{r.costSales ? pct((r.costSales - r.cost) / r.costSales) : '—'}</td>
            </tr>
          ))}
        </tbody>
      </table></div>
    </Card>
  );
}

function QuadrantLegend({ items }: { items: Item[] }) {
  const counts = groupBy(items, (it) => QUADRANTS[it.quadrant].label);
  return (
    <ul className="steps">{counts.map((g) => <li key={g.key}><b>{g.key}</b>: {g.items} items, {usdFull(g.sales)} sales</li>)}</ul>
  );
}

function MonthlyMargin({ data, selected }: { data: ProductsResponse; selected: Set<string> }) {
  const c = useColors();
  const by = monthlySeries(data.stores, selected, MATERIAL);
  const keys = [...by.keys()].sort();
  if (!keys.length) return <div className="muted">No material sales with a cost in this period.</div>;
  const months = monthRange(keys[0], keys[keys.length - 1]);
  const rows = months.map((m) => {
    const v = by.get(m);
    return { m, sales: v?.costSales ?? 0, cost: v?.cost ?? 0, pct: v && v.costSales ? (v.costSales - v.cost) / v.costSales : null };
  });
  const { ticks, fmt } = monthTicks(months);
  return (
    <>
      <div className="legend">
        <span><i style={{ background: c.s[0] }} />Material sales</span>
        <span><i style={{ background: c.other }} />Cost</span>
        <span><i className="line" style={{ background: c.good }} />Margin %</span>
      </div>
      <ResponsiveContainer width="100%" height={250}>
        <ComposedChart data={rows} margin={{ top: 8, right: 4, bottom: 0, left: 0 }} barCategoryGap="22%">
          <CartesianGrid stroke={c.grid} vertical={false} />
          <XAxis dataKey="m" ticks={ticks} tickFormatter={fmt} tick={{ fontSize: 11, fill: c.muted }} tickLine={false} axisLine={{ stroke: c.axis }} />
          <YAxis yAxisId="l" tickFormatter={(v) => fmtShort(v, 'money')} width={48} tick={{ fontSize: 11, fill: c.muted }} tickLine={false} axisLine={false} tickCount={4} />
          <YAxis yAxisId="r" orientation="right" domain={[0, 1]} tickFormatter={(v) => `${Math.round(v * 100)}%`} width={40} tick={{ fontSize: 11, fill: c.muted }} tickLine={false} axisLine={false} tickCount={5} />
          <Tooltip cursor={{ fill: c.grid, fillOpacity: 0.5 }} content={({ active, payload, label }) => {
            if (!active || !payload?.length) return null;
            const r = payload[0].payload as (typeof rows)[number];
            return (
              <div className="chart-tip"><b>{ml(String(label))}</b>
                <div>Material sales {usdFull(r.sales)}</div><div>Cost {usdFull(r.cost)}</div>
                <div>Margin {usdFull(r.sales - r.cost)} · {pct(r.pct)}</div></div>
            );
          }} />
          <Bar yAxisId="l" dataKey="sales" fill={c.s[0]} maxBarSize={14} radius={[3, 3, 0, 0]} isAnimationActive={false} />
          <Bar yAxisId="l" dataKey="cost" fill={c.other} maxBarSize={14} radius={[3, 3, 0, 0]} isAnimationActive={false} />
          <Line yAxisId="r" dataKey="pct" stroke={c.good} strokeWidth={2} dot={false} connectNulls isAnimationActive={false} />
        </ComposedChart>
      </ResponsiveContainer>
    </>
  );
}

function QuadrantScatter({ items, salesCut, marginCut }: { items: Item[]; salesCut: number; marginCut: number | null }) {
  const c = useColors();
  const color: Record<Quadrant, string> = { star: c.good, reprice: c.bad, niche: c.s[0], review: c.other, nocost: c.other, suspect: c.bad };
  const pts = items.filter((it) => it.hasCost && it.sales > 0).map((it) => ({ x: it.sales, y: it.marginPct!, z: it.uses, it }));
  if (marginCut == null || !pts.length) return <div className="muted" style={{ padding: '30px 0' }}>Nothing to plot.</div>;
  const ticks = logTicks(Math.min(...pts.map((p) => p.x)), Math.max(...pts.map((p) => p.x)));
  return (
    <ResponsiveContainer width="100%" height={310}>
      <ScatterChart margin={{ top: 8, right: 12, bottom: 8, left: 0 }}>
        <CartesianGrid stroke={c.grid} />
        <XAxis type="number" dataKey="x" scale="log" domain={[ticks[0], ticks[ticks.length - 1]]} ticks={ticks} tickFormatter={(v) => fmtShort(v, 'money')}
          tick={{ fontSize: 11, fill: c.muted }} tickLine={false} axisLine={{ stroke: c.axis }} name="Sales" />
        <YAxis type="number" dataKey="y" domain={[(min: number) => Math.min(0, Math.floor(min * 10) / 10), 1]} tickFormatter={(v) => `${Math.round(v * 100)}%`}
          tick={{ fontSize: 11, fill: c.muted }} tickLine={false} axisLine={false} width={40} name="Margin %" />
        <ZAxis type="number" dataKey="z" range={[14, 160]} />
        <ReferenceLine x={salesCut} stroke={c.axis} strokeDasharray="4 3" />
        <ReferenceLine y={marginCut} stroke={c.axis} strokeDasharray="4 3" />
        <Tooltip cursor={{ strokeDasharray: '3 3' }} content={({ active, payload }) => {
          if (!active || !payload?.length) return null;
          const it = (payload[0].payload as { it: Item }).it;
          return (
            <div className="chart-tip"><b>{it.name}</b>{it.vendor && <span className="muted"> · {it.vendor}</span>}
              <div>{it.uses} uses · sales {usdFull(it.sales)}</div>
              <div>Margin {usdFull(it.margin)} · {pct(it.marginPct)}</div>
              <div className="muted">{QUADRANTS[it.quadrant].label}</div></div>
          );
        }} />
        {(['star', 'reprice', 'niche', 'review'] as Quadrant[]).map((qd) => (
          <Scatter key={qd} data={pts.filter((p) => p.it.quadrant === qd)} fill={color[qd]} fillOpacity={0.7} isAnimationActive={false} />
        ))}
      </ScatterChart>
    </ResponsiveContainer>
  );
}

/** 1-2.5-5 steps covering [lo, hi], for a log axis. */
function logTicks(lo: number, hi: number): number[] {
  const out: number[] = [];
  for (let p = Math.floor(Math.log10(Math.max(lo, 1))); p <= Math.ceil(Math.log10(hi)); p++) {
    for (const m of [1, 2.5, 5]) out.push(m * 10 ** p);
  }
  const first = Math.max(0, out.findIndex((v) => v > lo) - 1);
  const last = out.findIndex((v) => v >= hi);
  return out.slice(first, last < 0 ? out.length : last + 1);
}

type SortKey = 'name' | 'uses' | 'sales' | 'cost' | 'margin' | 'marginPct' | 'last';

function ItemTable({ items, q, stores, slot }: {
  items: Item[]; q: string; stores: ProductsResponse['stores']; slot: (id: string) => number;
}) {
  const c = useColors();
  const [sort, setSort] = useState<{ key: SortKey; desc: boolean }>({ key: 'sales', desc: true });
  const [quad, setQuad] = useState<Quadrant | ''>('');
  const [limit, setLimit] = useState(50);
  const counts = useMemo(() => {
    const m: Partial<Record<Quadrant, number>> = {};
    for (const it of items) m[it.quadrant] = (m[it.quadrant] ?? 0) + 1;
    return m;
  }, [items]);
  const rows = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const val = (it: Item): number | string => {
      switch (sort.key) {
        case 'name': return it.name.toLowerCase();
        case 'cost': return it.hasCost ? it.cost : -1;
        case 'margin': return it.margin ?? -Infinity;
        case 'marginPct': return it.marginPct ?? -Infinity;
        case 'last': return it.last;
        default: return it[sort.key];
      }
    };
    return items
      .filter((it) => (!quad || it.quadrant === quad) && (!needle || it.name.toLowerCase().includes(needle) || it.vendor.toLowerCase().includes(needle)))
      .sort((a, b) => {
        const x = val(a), y = val(b);
        const r = x < y ? -1 : x > y ? 1 : 0;
        return sort.desc ? -r : r;
      });
  }, [items, q, sort, quad]);
  const th = (key: SortKey, label: string, num = true) => (
    <th className={(num ? 'num ' : '') + 'sortable'} onClick={() => setSort((s) => ({ key, desc: s.key === key ? !s.desc : key !== 'name' }))}
      aria-sort={sort.key === key ? (sort.desc ? 'descending' : 'ascending') : 'none'}>
      {label}{sort.key === key ? (sort.desc ? ' ↓' : ' ↑') : ''}
    </th>
  );
  const download = () => {
    const names = Object.fromEntries(stores.map((s) => [s.id, s.name]));
    const blob = new Blob([toCsv(rows, names)], { type: 'text/csv' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'product-performance.csv';
    a.click();
    URL.revokeObjectURL(a.href);
  };
  const multi = stores.length > 1;
  return (
    <Card wide title="Items" blurb={`${rows.length.toLocaleString()} of ${items.length.toLocaleString()} items`}
      right={<button type="button" className="btn small" onClick={download}>Download CSV</button>}>
      <div className="chips" style={{ marginBottom: 8 }}>
        <button type="button" className="btn small" aria-pressed={!quad} onClick={() => setQuad('')}>All</button>
        {(Object.keys(QUADRANTS) as Quadrant[]).filter((k) => counts[k]).map((k) => (
          <button key={k} type="button" className={`btn small qbtn q-${k}`} aria-pressed={quad === k} title={QUADRANTS[k].hint}
            onClick={() => setQuad(quad === k ? '' : k)}>{QUADRANTS[k].label} <span className="muted">{counts[k]}</span></button>
        ))}
      </div>
      <div className="tablewrap"><table className="data">
        <thead><tr>
          {th('name', 'Item', false)}<th>Vendor</th><th>Rating</th>
          {th('uses', 'Uses')}{th('sales', 'Sales')}{th('cost', 'Cost')}{th('margin', 'Margin')}{th('marginPct', 'Margin %')}
          {th('last', 'Last sold', false)}{multi && <th>Stores</th>}
        </tr></thead>
        <tbody>
          {rows.slice(0, limit).map((it) => (
            <tr key={it.key}>
              <th>{it.name}<span className="muted" style={{ fontWeight: 400 }}> {it.kind}</span></th>
              <td>{it.vendor || <span className="muted">—</span>}</td>
              <td><span className={`qtag q-${it.quadrant}`} title={QUADRANTS[it.quadrant].hint}>{QUADRANTS[it.quadrant].label}</span></td>
              <td className="num">{it.uses.toLocaleString()}</td>
              <td className="num">{usdFull(it.sales)}</td>
              <td className="num">{it.hasCost ? usdFull(it.cost) : <span className="muted">—</span>}</td>
              <td className="num">{it.margin == null ? '—' : usdFull(it.margin)}</td>
              <td className="num">{pct(it.marginPct)}</td>
              <td>{dlong(it.last)}</td>
              {multi && (
                <td title={stores.filter((s) => it.byStore[s.id]).map((s) => `${s.name}: ${usdFull(it.byStore[s.id])}`).join('\n')}>
                  {stores.filter((s) => it.byStore[s.id]).map((s) => (
                    <span key={s.id} className="dot" style={{ background: storeColor(c, slot(s.id)), marginRight: 3 }} />
                  ))}
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table></div>
      {rows.length > limit && (
        <div style={{ textAlign: 'center', marginTop: 8 }}>
          <button type="button" className="btn small" onClick={() => setLimit((l) => l + 100)}>Show 100 more</button>{' '}
          <button type="button" className="btn small" onClick={() => setLimit(rows.length)}>Show all {rows.length.toLocaleString()}</button>
        </div>
      )}
    </Card>
  );
}
