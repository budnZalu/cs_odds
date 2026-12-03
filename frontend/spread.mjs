// Cost of two opposite outcomes per $1 of nominal payout, before fees.
export function spreadFor(row, opposite, selectedBook, stale) {
  const poly = row.quotes?.polymarket;
  if (!poly?.active || poly.ambiguous || !(poly.ask > 0 && poly.ask <= 1) || !(poly.ask_size > 0)) return null;
  if (!opposite || row.event_id !== opposite.event_id || row.market !== opposite.market ||
      opposite.side !== 1 - row.side || row.status === "ended") return null;

  let best = null;
  for (const [source, book] of Object.entries(opposite.quotes)) {
    if (source === "polymarket" || (selectedBook && source !== selectedBook)) continue;
    if (!book.active || book.ambiguous || !Number.isFinite(book.decimal) || book.decimal < 1) continue;
    if (poly.event_status !== book.event_status || poly.event_status !== row.status) continue;
    if (poly.source_best_of && book.source_best_of && poly.source_best_of !== book.source_best_of) continue;
    if (Math.abs(poly.source_start_ms - book.source_start_ms) > 7200000) continue;
    const candidate = {
      source, book, opponent: opposite.outcome,
      percent: 100 * (1 - poly.ask - 1 / book.decimal),
      stale: stale(poly) || stale(book),
      rulesMatch: Boolean(poly.rule && poly.rule === book.rule)
    };
    if (orderSpreads(candidate, best) < 0) best = candidate;
  }
  return best;
}

// Fresh pairs first, then last observed pairs, then rows without both prices.
export function orderSpreads(a, b) {
  if (!a || !b) return Number(Boolean(b)) - Number(Boolean(a));
  return Number(a.stale) - Number(b.stale) || b.percent - a.percent;
}
