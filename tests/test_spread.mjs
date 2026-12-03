import assert from "node:assert/strict";
import test from "node:test";

import { orderSpreads, spreadFor } from "../frontend/spread.mjs";

const shared = {active: true, source_start_ms: 10000000, event_status: "prematch", source_best_of: 3};
const poly = {...shared, ask: .40, ask_size: 10, rule: "polymarket/profile"};
const pari = {...shared, decimal: 1.7, rule: "pari/profile"};
const row = {event_id: 1, market: 0, side: 0, status: "prematch", outcome: "NAVI",
  quotes: {polymarket: poly, pari: {...pari, decimal: 2.4}}};
const other = {...row, side: 1, outcome: "Spirit", quotes: {pari}};
const stale = q => Boolean(q.stale);
const calc = (a = row, b = other, book = "") => spreadFor(a, b, book, stale);

test("two opposite prices sum to 99.8 cents in the screenshot example", () => {
  const cheap = {...row, quotes: {polymarket: {...poly, ask: .003}}};
  const costly = {...other, quotes: {pari: {...pari, decimal: 1 / .995}}};
  assert.ok(Math.abs(calc(cheap, costly).percent - .2) < 1e-10);
  const pair = calc();
  assert.ok(Math.abs(pair.percent - 100 * (1 - .40 - 1 / 1.7)) < 1e-10);
  assert.equal(pair.opponent, "Spirit");
  assert.equal(pair.rulesMatch, false);
  assert.equal(calc({...row, quotes: {polymarket: poly}}).percent, pair.percent);
});

test("book selection, rule flag, freshness and signed sorting", () => {
  const betboom = {...pari, decimal: 1.9, rule: poly.rule};
  const quotes = {pari, betboom};
  assert.equal(calc(row, {...other, quotes}).source, "betboom");
  assert.equal(calc(row, {...other, quotes}).rulesMatch, true);
  assert.equal(calc(row, {...other, quotes}, "pari").source, "pari");
  assert.equal(calc(row, other, "betboom"), null);
  const competing = {...other, quotes: {pari, betboom: {...betboom, stale: true}}};
  assert.equal(calc(row, competing).source, "pari");
  assert.equal(calc(row, competing, "betboom").stale, true);
  const loss = calc(row, {...other, quotes: {pari: {...pari, decimal: 1.5}}});
  const staleWin = calc(row, competing, "betboom");
  assert.deepEqual([null, loss, staleWin, calc()].sort(orderSpreads), [calc(), loss, staleWin, null]);
});

test("each price must belong to the same event, market and stage and be available", () => {
  for (const fields of [{side: 0}, {market: 1}, {event_id: 2}, {quotes: {}}]) {
    assert.equal(calc(row, {...other, ...fields}), null);
  }
  for (const fields of [{active: false}, {decimal: null}, {decimal: Infinity}, {ambiguous: true},
    {source_best_of: 1}, {source_start_ms: 22000000}, {event_status: "live"}]) {
    assert.equal(calc(row, {...other, quotes: {pari: {...pari, ...fields}}}), null);
  }
  for (const fields of [{ask: null}, {ask: 0}, {ask_size: 0}, {active: false}, {ambiguous: true}]) {
    assert.equal(calc({...row, quotes: {polymarket: {...poly, ...fields}}}), null);
  }
  assert.equal(calc({...row, status: "ended"}), null);
});
