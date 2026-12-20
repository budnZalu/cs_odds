import assert from "node:assert/strict";
import test from "node:test";

import { orderSpreads, spreadFor } from "../frontend/spread.mjs";

const row = {quotes:{polymarket:{ask:.4}},spreads:[
  {source:"pari",opponent:"Spirit",percent:.2,rulesMatch:false,stale:false},
  {source:"betboom",opponent:"Spirit",percent:2.5,rulesMatch:true,stale:false}
]};
const opposite = {quotes:{pari:{decimal:1.7},betboom:{decimal:1.9}}};
const calc = (book="",other=opposite) => spreadFor(row, other, book, q=>Boolean(q.stale));

test("display the server spread and opposing price for the selected book",()=>{
  assert.equal(calc("pari").percent,.2);
  assert.equal(calc("pari").book.decimal,1.7);
  assert.equal(calc("pari").opponent,"Spirit");
  assert.equal(calc("pari").rulesMatch,false);
  assert.equal(calc().source,"betboom");
});
test("prefer fresh prices even if the largest spread has expired locally",()=>{
  const changed = {quotes:{...opposite.quotes,betboom:{stale:true}}};
  assert.equal(calc("",changed).source,"pari");
  const older = calc("betboom",changed);
  const loss = {percent:-1,stale:false};
  assert.deepEqual([null,older,loss,calc()].sort(orderSpreads),[calc(),loss,older,null]);
});
test("missing pair, outcome or bookmaker",()=>{
  assert.equal(calc("missing"),null);
  assert.equal(calc("",{quotes:{}}),null);
  assert.equal(spreadFor({...row,spreads:[]},opposite,"",()=>false),null);
});
