import { describe, expect, it } from 'vitest';
import { assignQuadrants, groupBy, mergeItems, monthlySeries, quantile, toCsv, totals, type ProductStore } from './products';

const item = (kind: string, name: string, sales: number, cost: number | null, extra: Partial<ProductStore['items'][number]> = {}) => ({
  kind, name, vendor: 'LARSON', uses: 1, jobs: 1, feet: 5, sales, cost_sales: cost == null ? null : sales, cost,
  first: '2026-01-01', last: '2026-06-01', ...extra,
});

const store = (id: string, items: ProductStore['items'], monthly: ProductStore['monthly'] = []): ProductStore => ({
  id, name: id, tier: 'on-prem', slot: 0, on_prem: true, data_through: '2026-12-01', error: null, has_costs: true, items, monthly,
});

const stores = [
  store('a', [item('Moulding', 'L1', 1000, 300), item('Moulding', 'L2', 100, 70), item('Glazing', 'Museum', 500, null),
    item('Moulding', 'INSTOCK', 200, 210, { vendor: 'STORE' })],
  [{ month: '2026-01', kind: 'Moulding', sales: 1100, cost_sales: 1100, cost: 370 }, { month: '2026-01', kind: 'Glazing', sales: 500, cost_sales: null, cost: null }]),
  store('b', [item('Moulding', 'L1', 500, 150, { vendor: null, first: '2025-03-01', last: '2026-11-01' }), item('Mat', 'A1', 50, 20)],
    [{ month: '2026-02', kind: 'Mat', sales: 50, cost_sales: 50, cost: 20 }]),
];

describe('mergeItems', () => {
  it('combines the same item across the selected stores only', () => {
    const both = mergeItems(stores, new Set(['a', 'b']));
    const l1 = both.find((x) => x.name === 'L1')!;
    expect(l1.sales).toBe(1500);
    expect(l1.cost).toBe(450);
    expect(l1.byStore).toEqual({ a: 1000, b: 500 });
    expect(l1.vendor).toBe('LARSON');
    expect([l1.first, l1.last]).toEqual(['2025-03-01', '2026-11-01']);
    expect(l1.marginPct).toBeCloseTo(0.7);
    expect(mergeItems(stores, new Set(['b'])).find((x) => x.name === 'L1')!.sales).toBe(500);
  });

  it('treats a cost at about the price as no real cost', () => {
    const it = mergeItems(stores, new Set(['a'])).find((x) => x.name === 'INSTOCK')!;
    expect(it.suspect).toBe(true);
    expect(it.hasCost).toBe(false);
    expect(it.margin).toBeNull();
  });

  it('gives glazing no cost or margin', () => {
    const g = mergeItems(stores, new Set(['a'])).find((x) => x.kind === 'Glazing')!;
    expect(g.hasCost).toBe(false);
    expect(g.marginPct).toBeNull();
  });
});

describe('totals and groups', () => {
  it('counts cost only where it is real', () => {
    const t = totals(mergeItems(stores, new Set(['a'])));
    expect(t.sales).toBe(1800);
    expect(t.costSales).toBe(1100);  // L1 + L2; INSTOCK and glazing left out
    expect(t.cost).toBe(370);
    expect(t.marginPct).toBeCloseTo(730 / 1100);
    expect(t.costCoverage).toBeCloseTo(1100 / 1800);
  });

  it('groups by kind', () => {
    const g = groupBy(mergeItems(stores, new Set(['a', 'b'])), (x) => x.kind);
    expect(g.map((r) => r.key)).toEqual(['Moulding', 'Glazing', 'Mat']);
    expect(g[0].cost).toBe(520);
  });
});

describe('assignQuadrants', () => {
  it('splits costed items by top-quarter sales and overall margin', () => {
    const items = mergeItems(stores, new Set(['a', 'b']));
    const { salesCut, marginCut, lowCut } = assignQuadrants(items);
    const q = Object.fromEntries(items.map((x) => [x.name, x.quadrant]));
    expect(salesCut).toBe(100);
    expect(marginCut).toBeCloseTo((1650 - 540) / 1650);
    expect(lowCut).toBeCloseTo(marginCut! - 0.05);
    expect(q).toMatchObject({ L1: 'star', L2: 'reprice', A1: 'review', Museum: 'nocost', INSTOCK: 'suspect' });
  });

  it('a margin a point or two under average is not low', () => {
    const s = [store('a', [item('Moulding', 'BIG', 1000, 300), item('Moulding', 'BIG2', 900, 290), item('Moulding', 'X', 10, 3),
      item('Moulding', 'Y', 10, 3)])];
    const items = mergeItems(s, new Set(['a']));
    assignQuadrants(items);  // overall ~69.6%; BIG2 at 67.8% is within 5 points
    expect(items.find((x) => x.name === 'BIG2')!.quadrant).toBe('star');
  });

  it('quantile picks from the sorted list', () => {
    expect(quantile([5, 1, 3, 2, 4], 0.75)).toBe(4);
    expect(quantile([], 0.5)).toBe(0);
  });
});

describe('monthlySeries and csv', () => {
  it('sums the selected stores and kinds per month', () => {
    const m = monthlySeries(stores, new Set(['a', 'b']), new Set(['Moulding', 'Mat']));
    expect(m.get('2026-01')).toEqual({ sales: 1100, costSales: 1100, cost: 370 });
    expect(m.get('2026-02')!.cost).toBe(20);
  });

  it('writes a csv with a column per store', () => {
    const items = mergeItems(stores, new Set(['a', 'b']));
    assignQuadrants(items);
    const csv = toCsv(items.filter((x) => x.name === 'L1'), { a: 'A', b: 'B' });
    const [head, row] = csv.split('\n');
    expect(head.endsWith('sales_a,sales_b')).toBe(true);
    expect(row.startsWith('Moulding,L1,LARSON,2,2,10,1500,1500,450,1050,70,Feature')).toBe(true);
  });
});
