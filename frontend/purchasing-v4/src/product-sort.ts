/** Display ordering only. Saved identities and explicit worksheet order are unchanged. */
const strength = /(?<![\w.])(\d+(?:\.\d+)?)\s*mg\b/i;
const normal = (value: string) => value.toLowerCase().trim().replace(/\s+/g, ' ');
const label = (value: string) => normal(value.replace(strength, '')).replace(/^[ *\-–—/|(),]+|[ *\-–—/|(),]+$/g, '');
const text = (a: string, b: string) => a < b ? -1 : a > b ? 1 : 0;
export function compareVariation(a: string, b: string): number {
  const am = strength.exec(a), bm = strength.exec(b);
  return text(label(a), label(b)) || Number(!am) - Number(!bm)
    || Number(am?.[1] ?? 0) - Number(bm?.[1] ?? 0) || text(normal(a), normal(b));
}
export function compareProduct(a: {name: string; variation: string}, b: {name: string; variation: string}): number {
  const am = strength.exec(a.variation) ?? strength.exec(a.name);
  const bm = strength.exec(b.variation) ?? strength.exec(b.name);
  return text(label(a.name), label(b.name)) || text(label(a.variation), label(b.variation))
    || Number(!am) - Number(!bm) || Number(am?.[1] ?? 0) - Number(bm?.[1] ?? 0)
    || text(normal(a.name), normal(b.name)) || text(normal(a.variation), normal(b.variation));
}
