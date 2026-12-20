// Prices and settlement compatibility come from the same server snapshot.
export function spreadFor(row, opposite, selectedBook, stale) {
  let best = null;
  for (const pair of row.spreads ?? []) {
    if (selectedBook && pair.source !== selectedBook) continue;
    const book = opposite?.quotes?.[pair.source];
    const poly = row.quotes?.polymarket;
    if (!book || !poly) continue;
    const candidate = {...pair, book, stale: pair.stale || stale(poly) || stale(book)};
    if (orderSpreads(candidate, best) < 0) best = candidate;
  }
  return best;
}

// Fresh pairs first, then last observed pairs, then rows without both prices.
export function orderSpreads(a, b) {
  if (!a || !b) return Number(Boolean(b)) - Number(Boolean(a));
  return Number(a.stale) - Number(b.stale) || b.percent - a.percent;
}
