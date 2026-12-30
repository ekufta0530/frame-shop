// Product performance: merge the selected stores' item rows, judge which costs are real, and sort
// items into quadrants. Pure functions, so the page stays thin and this is unit-tested.

export interface ProductItem {
  kind: string; name: string; vendor: string | null; uses: number; jobs: number; feet: number | null;
  sales: number | null; cost_sales: number | null; cost: number | null; first: string; last: string;
}
export interface ProductMonth { month: string; kind: string; sales: number | null; cost_sales: number | null; cost: number | null }
export interface ProductStore {
  id: string; name: string; tier: string; slot: number; on_prem: boolean; data_through: string | null;
  error: string | null; has_costs: boolean; items: ProductItem[]; monthly: ProductMonth[];
}
export interface ProductsResponse { stores: ProductStore[]; date_from: string; date_to: string }

/** A "cost" at or above this share of the item's sales is the price copied into the cost field
 * (in-stock items with no cost entered), not a real cost. */
export const SUSPECT_COST_RATIO = 0.95;

export type Quadrant = 'star' | 'reprice' | 'niche' | 'review' | 'nocost' | 'suspect';
export const QUADRANTS: Record<Quadrant, { label: string; hint: string }> = {
  star: { label: 'Feature', hint: 'Top-quarter sales with a healthy margin: market it' },
  reprice: { label: 'Reprice', hint: 'Top-quarter sales but a margin well below average: check its price or markup' },
  niche: { label: 'Keep', hint: 'Lower sales with a healthy margin: worth keeping on the wall' },
  review: { label: 'Review', hint: 'Lower sales and a margin well below average' },
  nocost: { label: 'No cost', hint: 'No real cost recorded: glazing, mounting and services never have one, and some old cloud orders have items no longer in the catalog' },
  suspect: { label: 'Check cost', hint: 'Its recorded cost is about its price, so no real cost was entered' },
};

export interface Item {
  key: string; kind: string; name: string; vendor: string; uses: number; jobs: number; feet: number;
  sales: number; costSales: number; cost: number; first: string; last: string;
  byStore: Record<string, number>;  // store id -> sales
  hasCost: boolean; suspect: boolean;
  margin: number | null; marginPct: number | null; quadrant: Quadrant;
}

export interface Totals {
  sales: number; costSales: number; cost: number; margin: number; marginPct: number | null;
  items: number; costCoverage: number | null;  // share of sales with a real cost
}

const n = (v: number | null | undefined) => v ?? 0;

/** Merge the item rows of the selected stores: one row per (kind, name). */
export function mergeItems(stores: ProductStore[], selected: Set<string>): Item[] {
  const by = new Map<string, Item>();
  for (const s of stores) {
    if (!selected.has(s.id)) continue;
    for (const r of s.items) {
      const key = `${r.kind}\u0001${r.name}`;
      let it = by.get(key);
      if (!it) {
        it = { key, kind: r.kind, name: r.name, vendor: '', uses: 0, jobs: 0, feet: 0, sales: 0, costSales: 0,
          cost: 0, first: r.first, last: r.last, byStore: {}, hasCost: false, suspect: false, margin: null,
          marginPct: null, quadrant: 'nocost' };
        by.set(key, it);
      }
      if (!it.vendor && r.vendor && r.vendor !== '(none)') it.vendor = r.vendor;
      it.uses += r.uses; it.jobs += r.jobs; it.feet += n(r.feet); it.sales += n(r.sales);
      it.costSales += n(r.cost_sales); it.cost += n(r.cost);
      if (r.first < it.first) it.first = r.first;
      if (r.last > it.last) it.last = r.last;
      it.byStore[s.id] = (it.byStore[s.id] ?? 0) + n(r.sales);
    }
  }
  const items = [...by.values()];
  for (const it of items) {
    it.suspect = it.costSales > 0 && it.cost >= SUSPECT_COST_RATIO * it.costSales;
    it.hasCost = it.costSales > 0 && !it.suspect;
    if (it.hasCost) {
      it.margin = it.costSales - it.cost;
      it.marginPct = it.margin / it.costSales;
    }
  }
  return items;
}

/** Totals over items; cost and margin only from items with a real cost. */
export function totals(items: Item[]): Totals {
  let sales = 0, costSales = 0, cost = 0;
  for (const it of items) {
    sales += it.sales;
    if (it.hasCost) { costSales += it.costSales; cost += it.cost; }
  }
  return { sales, costSales, cost, margin: costSales - cost, marginPct: costSales ? (costSales - cost) / costSales : null,
    items: items.length, costCoverage: sales ? costSales / sales : null };
}

/** Value at quantile q (0..1) of a list. */
export function quantile(xs: number[], q: number): number {
  if (!xs.length) return 0;
  const s = [...xs].sort((a, b) => a - b);
  const i = Math.min(s.length - 1, Math.max(0, Math.floor(q * (s.length - 1))));
  return s[i];
}

/** How far under the selection's overall margin an item must be to count as low margin. A point or
 * two under average is noise, not a pricing problem. */
export const MARGIN_SLACK = 0.05;

/** Sort items into quadrants. "High sales" = top quarter by sales among items with a real cost;
 * "low margin" = more than MARGIN_SLACK under the margin % of all those items together.
 * Mutates and returns the cut-offs (marginCut is the overall margin; lowCut the low-margin line). */
export function assignQuadrants(items: Item[]): { salesCut: number; marginCut: number | null; lowCut: number | null } {
  const costed = items.filter((it) => it.hasCost);
  const salesCut = quantile(costed.map((it) => it.sales), 0.75);
  const marginCut = totals(costed).marginPct;
  const lowCut = marginCut == null ? null : marginCut - MARGIN_SLACK;
  for (const it of items) {
    if (it.suspect) it.quadrant = 'suspect';
    else if (!it.hasCost || marginCut == null) it.quadrant = 'nocost';
    else {
      const hi = it.sales >= salesCut && it.sales > 0;
      const good = (it.marginPct ?? 0) >= lowCut!;
      it.quadrant = hi ? (good ? 'star' : 'reprice') : (good ? 'niche' : 'review');
    }
  }
  return { salesCut, marginCut, lowCut };
}

export interface GroupRow { key: string; sales: number; costSales: number; cost: number; items: number; uses: number }

/** Roll items up by a field (kind or vendor), real costs only for cost/margin. */
export function groupBy(items: Item[], field: (it: Item) => string): GroupRow[] {
  const by = new Map<string, GroupRow>();
  for (const it of items) {
    const k = field(it);
    const g = by.get(k) ?? { key: k, sales: 0, costSales: 0, cost: 0, items: 0, uses: 0 };
    g.sales += it.sales; g.items += 1; g.uses += it.uses;
    if (it.hasCost) { g.costSales += it.costSales; g.cost += it.cost; }
    by.set(k, g);
  }
  return [...by.values()].sort((a, b) => b.sales - a.sales);
}

/** Monthly material sales, cost and margin % over the selected stores and kinds. */
export function monthlySeries(stores: ProductStore[], selected: Set<string>, kinds: Set<string> | null) {
  const by = new Map<string, { sales: number; costSales: number; cost: number }>();
  for (const s of stores) {
    if (!selected.has(s.id)) continue;
    for (const r of s.monthly) {
      if (kinds && !kinds.has(r.kind)) continue;
      const m = by.get(r.month) ?? { sales: 0, costSales: 0, cost: 0 };
      m.sales += n(r.sales); m.costSales += n(r.cost_sales); m.cost += n(r.cost);
      by.set(r.month, m);
    }
  }
  return by;
}

export function toCsv(items: Item[], storeNames: Record<string, string>): string {
  const stores = Object.keys(storeNames);
  const head = ['kind', 'item', 'vendor', 'uses', 'jobs', 'feet', 'sales', 'sales_with_cost', 'cost', 'margin',
    'margin_pct', 'rating', 'first_sold', 'last_sold', ...stores.map((id) => `sales_${id}`)];
  const esc = (v: unknown) => {
    const s = v == null ? '' : String(v);
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  const r2 = (v: number | null) => (v == null ? '' : Math.round(v * 100) / 100);
  const rows = items.map((it) => [it.kind, it.name, it.vendor, it.uses, it.jobs, r2(it.feet || null), r2(it.sales),
    r2(it.hasCost ? it.costSales : null), r2(it.hasCost ? it.cost : null), r2(it.margin),
    it.marginPct == null ? '' : Math.round(it.marginPct * 1000) / 10, QUADRANTS[it.quadrant].label, it.first, it.last,
    ...stores.map((id) => r2(it.byStore[id] ?? null))]);
  return [head, ...rows].map((r) => r.map(esc).join(',')).join('\n');
}
