import { orderSpreads, spreadFor } from "./spread.mjs";

const $ = id => document.getElementById(id);
const books = {
  polymarket: "Polymarket", pinnacle: "Pinnacle", fonbet: "Fonbet",
  betboom: "BetBoom", winline: "Winline", pari: "PARI"
};
const states = {online: "Онлайн", connecting: "Подключение", disabled: "Отключён", error: "Ошибка", idle: "Ожидание"};
const statuses = {live: "LIVE", prematch: "Prematch", ended: "Завершён"};
const palette = ["#d3ef75", "#90c3fc", "#e7a795", "#c5a5ea", "#7ad5c2", "#f0cc71"];
const pageSize = 30;
const state = { board: null, detail: null, detailId: null, status: "", page: 0,
  syncing: false, refreshQueued: false, lastBoardAt: 0, reviewBusy: new Set(), detailError: "",
  archiveOffset: 0, archiveRequest: 0, archiveData: null };

function node(tag, className = "", content = null) {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (content !== null) item.textContent = String(content);
  return item;
}

function append(parent, ...items) {
  for (const item of items) if (item !== null && item !== undefined) parent.append(item);
  return parent;
}

function link(text, href, className = "") {
  const a = node("a", className, text);
  a.href = href;
  return a;
}

function btn(text, onClick, className = "small-btn") {
  const button = node("button", className, text);
  button.type = "button";
  button.addEventListener("click", onClick);
  return button;
}

function empty(title, note, action = null) {
  return append(node("div", "empty"), node("h3", "", title), note ? node("p", "", note) : null, action);
}

const valid = n => typeof n === "number" && Number.isFinite(n);
const fmt = (n, digits = 2) => valid(n) ? n.toLocaleString("ru-RU", {
  minimumFractionDigits: digits, maximumFractionDigits: digits
}) : "—";
const signed = (n, digits = 2) => valid(n) ? (n > 0 ? "+" : "") + fmt(n, digits) : "—";
const labels = key => books[key] ?? key;
const marketName = n => Number(n) === 0 ? "Матч" : "Карта " + n;
const byValue = (a, b) => String(a).localeCompare(String(b), "ru", {numeric: true});
const fmtTime = new Intl.DateTimeFormat("ru-RU", {hour: "2-digit", minute: "2-digit", second: "2-digit"});
const fmtDate = new Intl.DateTimeFormat("ru-RU", {day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit"});
const time = ms => valid(ms) ? fmtTime.format(ms) : "—";
const date = ms => valid(ms) ? fmtDate.format(ms) : "—";

function age(seconds) {
  if (!valid(seconds)) return "—";
  const value = Math.max(0, Math.floor(seconds));
  if (value < 60) return value + " с";
  if (value < 3600) return Math.floor(value / 60) + " мин";
  if (value < 86400) return Math.floor(value / 3600) + " ч";
  return Math.floor(value / 86400) + " д";
}

function now() {
  return state.board?.now_ms != null ? state.board.now_ms + performance.now() - state.lastBoardAt : Date.now();
}

function ageSeconds(q) {
  return valid(q?.received_ms) ? Math.max(0, (now() - (q.observed_ms ?? q.received_ms)) / 1000) : null;
}

function isStale(q) {
  return Boolean(q.stale || (valid(state.board?.stale_s) && ageSeconds(q) > state.board.stale_s));
}

function quality(q) {
  if (!q) return "Нет котировки";
  if (q.active === false) return "Приостановлена";
  if (isStale(q)) return "Устарела";
  return "";
}

function price(n) {
  return valid(n) ? fmt(n * 100, 2) + " ¢" : "—";
}

function formatMoney(n) {
  if (!valid(n)) return "—";
  return "$" + fmt(n, n < 100 ? 2 : 0);
}

function options(id, entries) {
  const select = $(id);
  const old = select.value;
  const signature = JSON.stringify(entries);
  if (select.dataset.options === signature) return;
  select.replaceChildren(...entries.map(([key, text]) => new Option(text, key)));
  select.dataset.options = signature;
  if ([...select.options].some(option => option.value === old)) select.value = old;
}

function table(headers, rows, className = "") {
  const wrapper = node("div", "scrollbox");
  wrapper.tabIndex = 0;
  wrapper.setAttribute("role", "region");
  wrapper.setAttribute("aria-label", headers.slice(0, 3).join(", "));
  const grid = node("table", className);
  const head = grid.createTHead().insertRow();
  for (const header of headers) {
    const th = node("th", "", header);
    th.scope = "col";
    head.append(th);
  }
  const body = grid.createTBody();
  for (const data of rows) {
    const tr = body.insertRow();
    for (const datum of data) {
      const td = tr.insertCell();
      td.append(datum ?? "—");
    }
  }
  return append(wrapper, grid);
}

function cell(value, sub, className = "", title = "") {
  const div = node("div", className);
  append(div, value, sub ? node("small", "cell-sub", sub) : null);
  if (title) div.title = title;
  return div;
}

function eventLink(r) {
  return link(r.home + " / " + r.away, "#event/" + encodeURIComponent(r.event_id));
}

function exportLink(format, id) {
  const a = link("Скачать " + format.toUpperCase(), "/api/export?format=" + format + "&event_id=" + encodeURIComponent(id));
  a.download = "";
  return a;
}

function route() {
  const hash = location.hash.slice(1);
  const match = /^event\/(\d+)$/.exec(hash);
  if (match) return {view: "detail", id: match[1]};
  return {view: ["sources", "review", "archive"].includes(hash) ? hash : "board"};
}

function navigate() {
  const {view, id} = route();
  for (const section of document.querySelectorAll(".view")) section.hidden = section.id !== view;
  for (const tab of document.querySelectorAll("[data-tab]")) {
    if (tab.dataset.tab === (view === "detail" ? "board" : view)) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  if (view === "detail" && id !== state.detailId) {
    state.detailId = id;
    state.detail = null;
    state.detailError = "";
  }
  if (view === "detail") renderDetail();
  if (view === "archive") loadArchive();
  if (view === "sources") renderSources();
  if (view === "review") renderReview();
  if (view === "board" && state.board) renderBoard();
  document.querySelectorAll(".export[open]").forEach(el => { el.open = false; });
  refresh();
}

async function request(path, init) {
  const resp = await fetch(path, {cache: "no-store", signal: AbortSignal.timeout(15000), ...init});
  if (!resp.ok) throw new Error("HTTP " + resp.status);
  return resp.status === 204 ? null : resp.json();
}

function message(text) {
  const box = $("banner");
  box.hidden = !text;
  box.textContent = text;
}

async function refresh() {
  if (state.syncing) { state.refreshQueued = true; return; }
  state.syncing = true;
  try {
    const {view, id} = route();
    const [main, detail] = await Promise.allSettled([
      request("/api/board"), view === "detail" ? request("/api/events/" + encodeURIComponent(id)) : null
    ]);
    if (main.status === "fulfilled" && Array.isArray(main.value?.rows)) {
      state.board = main.value;
      state.lastBoardAt = performance.now();
      $("sync").className = "sync ok";
      $("sync").lastElementChild.textContent = "Снимок " + time(main.value.now_ms);
      message("");
    } else {
      $("sync").className = "sync failed";
      $("sync").lastElementChild.textContent = "Связь прервана";
      message(state.board ? "Сервер недоступен. На экране последний полученный снимок." : "Сервер недоступен. Повторяем подключение автоматически.");
    }
    const current = route();
    if (view === "detail" && current.view === "detail" && id === current.id) {
      state.detailError = detail.status === "rejected" ? String(detail.reason.message) : "";
      if (detail.status === "fulfilled") state.detail = detail.value;
    }
    updateCount();
    if (current.view === "board") {
      if (state.board) renderBoard();
      else $("board-table").replaceChildren(empty("Ожидание сервера", "Панель загрузит линию после восстановления соединения."));
    }
    if (current.view === "sources") renderSources();
    if (current.view === "review") renderReview();
    if (current.view === "detail") renderDetail();
  } finally {
    state.syncing = false;
    if (state.refreshQueued) { state.refreshQueued = false; setTimeout(refresh, 0); }
  }
}

function updateCount() {
  const count = state.board?.review_count ?? 0;
  $("review-count").hidden = !count;
  $("review-count").textContent = count;
}

function comparisons(row, book) {
  return (row.comparisons ?? []).filter(comp => (!book || book === comp.bookmaker) &&
    valid(comp.gap_pp) && !quality(row.quotes?.[comp.bookmaker]) && !quality(row.quotes?.polymarket));
}

function strongest(list) {
  return list.reduce((best, comp) => !best || Math.abs(comp.gap_pp) > Math.abs(best.gap_pp) ? comp : best, null);
}

function newest(row) {
  return Object.values(row.quotes ?? {}).reduce((max, q) => Math.max(max, q.received_ms ?? 0), 0);
}

function metrics(rows, matching) {
  const eventIds = new Set(rows.map(r => r.event_id));
  $("metric-events").textContent = eventIds.size;
  $("metric-live").textContent = new Set(rows.filter(r => r.status === "live").map(r => r.event_id)).size;
  const sources = state.board.sources ?? [];
  $("metric-sources").textContent = sources.filter(s => s.status === "online").length + " / " + sources.length;
  $("metric-sources-note").textContent = "из всех источников";
  const best = matching.reduce((top, {spread}) =>
    spread && !spread.stale && orderSpreads(spread, top) < 0 ? spread : top, null);
  $("metric-spread").textContent = best ? signed(best.percent) + " %" : "—";
  $("metric-spread").className = best?.percent < 0 ? "negative" : "";
  $("metric-spread-note").textContent = best ? labels(best.source) + " · до комиссии" : "Нет пары свежих цен";
}

function filteredRows(rows, book) {
  const search = $("query").value.trim().toLocaleLowerCase("ru");
  const min = Math.max(0, Number($("threshold").value) || 0);
  const selectedMarket = $("market").value;
  const tournament = $("tournament").value;
  const matching = [];
  const rowKey = (r, side) => r.event_id + "/" + r.market + "/" + side;
  const byOutcome = new Map(rows.map(row => [rowKey(row, row.side), row]));
  for (const row of rows) {
    if (state.status && row.status !== state.status) continue;
    const opposite = byOutcome.get(rowKey(row, 1 - row.side));
    if (book && !row.quotes?.[book] && !opposite?.quotes?.[book]) continue;
    if (selectedMarket && String(row.market) !== selectedMarket) continue;
    if (tournament && row.tournament !== tournament) continue;
    if (search && !(row.home + " " + row.away + " " + row.home).toLocaleLowerCase("ru").includes(search)) continue;
    const comp = strongest(comparisons(row, book));
    if (min && (!comp || Math.abs(comp.gap_pp) < min)) continue;
    matching.push({row, comp, spread: spreadFor(row, opposite, book, isStale)});
  }
  const sort = $("sort").value;
  return matching.sort((a,b) => {
    if (sort === "spread") {
      const delta = orderSpreads(a.spread, b.spread);
      if (delta) return delta;
    } else if (sort === "gap") {
      const delta = Math.abs(b.comp?.gap_pp ?? 0) - Math.abs(a.comp?.gap_pp ?? 0);
      if (delta) return delta;
    } else if (sort === "fresh") {
      const delta = newest(b.row) - newest(a.row);
      if (delta) return delta;
    } else if (sort === "team") {
      const delta = byValue(a.row.home, b.row.home);
      if (delta) return delta;
    }
    return (a.row.start_ms ?? Infinity) - (b.row.start_ms ?? Infinity) || byValue(a.row.event_id, b.row.event_id)
      || a.row.market - b.row.market || a.row.side - b.row.side;
  });
}

function quoteCell(q, poly = false) {
  if (!q) return node("span", "unavailable", "—");
  const status = quality(q);
  const main = poly ? price(q.ask) : fmt(q.decimal);
  const detail = poly ? "Сделка " + price(q.last) : age(ageSeconds(q));
  const title = ["Получено " + date(q.received_ms) + " " + time(q.received_ms), "Время источника " + time(q.source_ms)];
  if (poly) title.push("Bid " + price(q.bid), "Ask " + price(q.ask));
  if (status) title.push(status);
  return cell(main, [detail, status].filter(Boolean).join(" · "), status ? "unavailable" : "num", title.join("\n"));
}

function spreadCell(pair) {
  if (!pair) return cell("—", null, "unavailable", "Нет пары активных цен на противоположные исходы");
  const status = [];
  if (pair.stale) status.push("Устарело");
  if (!pair.rulesMatch) status.push("Правила не сверены");
  const color = pair.stale ? "unavailable" : pair.percent > 0 ? "positive" : pair.percent < 0 ? "negative" : "";
  return cell(signed(pair.percent) + " %", status.join(" · ") || "До комиссии", "spread-value " + color,
    "Спред за сделку до комиссий, на $1 возможной выплаты");
}

function boardRow(entry, available) {
  const r = entry.row;
  const c = entry.comp;
  const poly = r.quotes?.polymarket;
  const updated = newest(r) || null;
  const status = node("span", "pill " + (r.status === "live" ? "live" : ""), statuses[r.status] ?? r.status);
  const n = c?.gap_pp;
  const pair = entry.spread;
  const bookLeg = pair ? cell(labels(pair.source) + " · " + fmt(pair.book.decimal, 3),
    pair.opponent + " · " + price(1 / pair.book.decimal), isStale(pair.book) ? "unavailable" : "num",
    "Коэффициент на соперника и стоимость этой стороны на $1 выплаты") : node("span", "unavailable", "—");
  return [
    cell(eventLink(r), r.tournament || "Турнир не указан"), spreadCell(pair),
    cell(price(poly?.ask), r.outcome, quality(poly) ? "unavailable" : "num",
      "Лучшая цена покупки · последний трейд " + price(poly?.last)), bookLeg, cell(status, date(r.start_ms)),
    cell(marketName(r.market), r.outcome), ...available.map(key => quoteCell(r.quotes?.[key])),
    cell(fmt(poly?.decimal), "Сделка " + price(poly?.last), "num"),
    cell(signed(n), c ? labels(c.bookmaker) : null, valid(n) ? n >= 0 ? "positive" : "negative" : "unavailable",
      "Вероятность БК без маржи минус стоимость покупки контракта с комиссией"),
    cell(fmt(c?.absolute), valid(c?.relative) ? fmt(c.relative * 100, 2) + " %" : "", "num"),
    cell(formatMoney(poly?.liquidity), "", "num"), cell(time(updated), updated ? age((now() - updated) / 1000) : "")
  ];
}

function paginate(pageCount) {
  const pager = $("pager");
  if (pageCount <= 1) { pager.replaceChildren(); return; }
  const move = shift => { state.page += shift; renderBoard(); };
  const prev = btn("Назад", () => move(-1));
  const next = btn("Далее", () => move(1));
  prev.disabled = state.page === 0;
  next.disabled = state.page >= pageCount - 1;
  pager.replaceChildren(prev, node("span", "", (state.page + 1) + " / " + pageCount), next);
}

function replaceTable(id, content) {
  const oldScroll = $(id).querySelector(".scrollbox")?.scrollLeft ?? 0;
  $(id).replaceChildren(content);
  const next = $(id).querySelector(".scrollbox");
  if (next && oldScroll) next.scrollLeft = oldScroll;
}

function renderBoard() {
  const rows = state.board.rows.filter(r => r.status !== "ended");
  options("book", [["", "Все букмекеры"], ...Object.keys(books).filter(k => k !== "polymarket").map(k => [k, books[k]])]);
  options("tournament", [["", "Все турниры"], ...[...new Set(rows.map(r => r.tournament).filter(Boolean))].sort(byValue).map(v => [v,v])]);
  const book = $("book").value;
  const matching = filteredRows(rows, book);
  metrics(rows, matching);
  const pages = Math.ceil(matching.length / pageSize);
  state.page = Math.max(0, Math.min(state.page, pages - 1));
  const start = state.page * pageSize;
  const end = Math.min(start + pageSize, matching.length);
  const container = $("board-table");
  container.setAttribute("aria-busy", "false");
  if (matching.length) {
    const quoted = new Set(rows.flatMap(r => Object.keys(r.quotes ?? {})));
    const offered = book ? [book] : Object.keys(books).filter(b => b !== "polymarket" && quoted.has(b));
    replaceTable("board-table", table(["Матч / турнир", "APR / спред, %", "Polymarket · Ask", "БК · соперник",
      "Статус / начало", "Рынок / исход", ...offered.map(b => labels(b) + " · тот же исход"),
      "K = 1 / Ask", "Δ с комиссией, п.п.", "|Δ K|", "Ликвидность", "Обновление"],
      matching.slice(start,end).map(entry => boardRow(entry, offered)), "board-table"));
    $("row-count").textContent = "Исходы " + (start + 1) + "–" + end + " из " + matching.length;
  } else {
    const defaultView = !$("query").value && !book && !$("tournament").value && !$("market").value &&
      !Number($("threshold").value) && !state.status;
    container.replaceChildren(defaultView ?
      empty("В линии пока нет матчей", "Здесь появятся котировки открытых рынков CS2, когда сборщик получит данные.",
        link("Состояние источников", "#sources", "inline-link")) :
      empty("Нет подходящих исходов", "Измените условия поиска или вернитесь к полной линии.", btn("Сбросить фильтры", resetFilters)));
    $("row-count").textContent = "Исходов в выборке · 0";
  }
  paginate(pages);
}

function resetFilters() {
  $("filters").reset();
  state.status = "";
  state.page = 0;
  reflectStatus();
  renderBoard();
}

function reflectStatus() {
  for (const button of $("statuses").querySelectorAll("button")) button.setAttribute("aria-pressed", String(button.dataset.status === state.status));
}

function renderSources() {
  const sources = state.board?.sources ?? [];
  $("source-list").replaceChildren(...sources.map(source => {
    const status = node("span", "source-status " + (Object.hasOwn(states, source.status) ? source.status : ""), states[source.status] ?? source.status);
    const head = append(node("header"), node("h2", "", labels(source.name)), status);
    return append(node("article", "source-card"), head, node("p", "", source.detail || "Сообщений пока нет."),
      source.rest_quota ? node("small", "meta", "Общие REST-запросы за 24 ч · " + source.rest_quota.used + " / " + source.rest_quota.limit) : null,
      node("small", "meta", "Обновление · " + date(source.updated_ms)));
  }));
  if (!sources.length) $("source-list").append(empty("Состояния ещё не получены", "Ожидаем первый ответ сборщика."));
}

async function decide(id, approve) {
  if (state.reviewBusy.has(id)) return;
  state.reviewBusy.add(id);
  renderReview();
  try {
    await request("/api/reviews/" + encodeURIComponent(id), {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({approve})
    });
    if (state.board) {
      state.board.reviews = state.board.reviews.filter(r => r.id !== id);
      state.board.review_count = Math.max(0, state.board.review_count - 1);
    }
    updateCount();
    await refresh();
  } catch (error) {
    message("Не удалось сохранить решение. " + error.message);
  } finally {
    state.reviewBusy.delete(id);
    renderReview();
  }
}

function renderReview() {
  const rows = state.board?.reviews ?? [];
  if (!rows.length) {
    $("review-list").replaceChildren(empty(state.board ? "Совпадений на проверке нет" : "Загрузка очереди…",
      state.board ? "Сюда попадут матчи, для которых требуется сверка команд и события." : ""));
    return;
  }
  $("review-list").replaceChildren(...rows.map(r => {
    const incoming = cell(r.home + " / " + r.away, labels(r.source) + " · " + r.external_id);
    incoming.append(node("small","cell-sub",[r.tournament, date(r.start_ms)].filter(Boolean).join(" · ")));
    const candidate = cell(r.candidate ?? "—", "Уверенность · " + fmt(r.score, 1) + " %");
    candidate.append(node("small","cell-sub",[r.candidate_tournament,date(r.candidate_start_ms)].filter(Boolean).join(" · ")));
    const yes = btn("Подтвердить", () => decide(r.id, true), "small-btn approve");
    const no = btn("Отклонить", () => decide(r.id, false));
    yes.disabled = no.disabled = state.reviewBusy.has(r.id);
    return append(node("article", "review-item"), incoming, candidate, append(node("div", "actions"), yes, no));
  }));
}

async function loadArchive() {
  const serial = ++state.archiveRequest;
  const query = new URLSearchParams({q: $("archive-query").value.trim(), limit: "50", offset: String(state.archiveOffset)});
  if (!state.archiveData) $("archive-table").replaceChildren(empty("Загрузка архива…", ""));
  try {
    const data = await request("/api/archive?" + query);
    if (serial !== state.archiveRequest || route().view !== "archive") return;
    state.archiveData = data;
    replaceTable("archive-table", data.events.length ? table(["Матч", "Турнир", "Начало", "Статус"], data.events.map(e => [
      eventLink(e), e.tournament || "—", date(e.start_ms), statuses[e.status] ?? e.status
    ])) : empty("Матчи не найдены", $("archive-query").value.trim() ? "Попробуйте другое название команды." : "Сохранённые события появятся после получения первых котировок."));
    $("archive-count").textContent = data.total ? (state.archiveOffset + 1) + "–" + (state.archiveOffset + data.events.length) + " из " + data.total : "Матчей · 0";
    const previous = btn("Назад", () => { state.archiveOffset = Math.max(0, state.archiveOffset - 50); loadArchive(); });
    const next = btn("Далее", () => { state.archiveOffset += 50; loadArchive(); });
    previous.disabled = !state.archiveOffset;
    next.disabled = state.archiveOffset + data.events.length >= data.total;
    $("archive-pager").replaceChildren(...(data.total > 50 ? [previous,next] : []));
  } catch (error) {
    if (serial !== state.archiveRequest) return;
    $("archive-table").replaceChildren(empty("Не удалось загрузить архив", error.message, btn("Повторить", loadArchive)));
    $("archive-count").textContent = "";
    $("archive-pager").replaceChildren();
  }
}

function seriesKey(market, side) {
  return Number(market) + "/" + Number(side);
}

function nameForSide(event, side) {
  return Number(side) === 0 ? event.home : event.away;
}

function seriesChoices(data) {
  const values = new Map();
  for (const q of [...(data.rows ?? []), ...(data.history ?? []), ...(data.prices ?? [])]) {
    if (q.market == null || q.side == null) continue;
    const key = seriesKey(q.market, q.side);
    if (!values.has(key)) values.set(key, marketName(q.market) + " · " + (q.outcome ?? nameForSide(data.event, q.side)));
  }
  return [...values].sort(([a],[b]) => byValue(a,b));
}

function matchingSeries(row) {
  return seriesKey(row.market, row.side) === $("series").value;
}

function svg(tag, attrs, content) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, val] of Object.entries(attrs)) element.setAttribute(key, val);
  if (content !== undefined) element.textContent = content;
  return element;
}

function plot(dataSets, isPrice) {
  const entries = [...dataSets.entries()].filter(([, values]) => values.some(p => valid(p.y)));
  if (!entries.length) return empty("История пока пуста", "График появится после записи данных для выбранного исхода.");
  const times = entries.flatMap(([,points]) => points.map(p => p.x));
  const values = entries.flatMap(([,points]) => points.map(p => p.y)).filter(valid);
  let minX = times.reduce((a,b) => Math.min(a,b), Infinity);
  let maxX = times.reduce((a,b) => Math.max(a,b), -Infinity);
  let minY = values.reduce((a,b) => Math.min(a,b), Infinity);
  let maxY = values.reduce((a,b) => Math.max(a,b), -Infinity);
  const sameTime = maxX === minX;
  if (sameTime) { minX -= 1000; maxX += 1000; }
  const pad = (maxY - minY) * .1 || (isPrice ? .005 : Math.max(.02, maxY * .01));
  minY = Math.max(0, minY - pad);
  maxY = isPrice ? Math.min(1, maxY + pad) : maxY + pad;
  if (maxY <= minY) maxY = minY + .01;
  const width = Math.max(290, Math.min(1150, $("chart").clientWidth - 35));
  const height = 220;
  const left = isPrice ? 63 : 53;
  const right = 12;
  const bottom = height - 33;
  const top = 14;
  const x = t => left + (t - minX) / (maxX - minX) * (width - left - right);
  const y = v => bottom - (v - minY) / (maxY - minY) * (bottom - top);
  const chart = svg("svg", {viewBox: "0 0 " + width + " " + height, class: "chart-svg", role: "img",
    "aria-label": isPrice ? "История цен контрактов Polymarket в центах" : "Изменения десятичного коэффициента по источникам"});
  for (let i = 0; i <= 3; i++) {
    const value = minY + (maxY - minY) * i / 3;
    chart.append(svg("line", {x1: left, x2: width-right, y1: y(value), y2: y(value), stroke: "#323a31", "stroke-dasharray": "4 5"}),
      svg("text", {x: left-8, y: y(value)+4, "text-anchor": "end"}, isPrice ? fmt(value * 100, 1) + "¢" : fmt(value)));
  }
  const tickLabel = t => maxX - minX >= 86400000 ? new Intl.DateTimeFormat("ru-RU", {day:"2-digit", month:"2-digit", hour:"2-digit", minute:"2-digit"}).format(t) : time(t);
  const ticks = sameTime ? [[(minX + maxX) / 2, "middle"]] : [[minX, "start"], [maxX, "end"]];
  for (const [t, anchor] of ticks) chart.append(svg("text", {x: x(t), y: height - 7, "text-anchor": anchor}, tickLabel(t)));
  const legend = node("div", "legend");
  for (const [index, [source, points]] of entries.entries()) {
    const colorIndex = Object.keys(books).indexOf(source);
    const color = palette[(colorIndex < 0 ? index : colorIndex) % palette.length];
    const sorted = points.slice().sort((a,b) => a.x - b.x);
    let path = [];
    function addPath() {
      if (!path.length) return;
      if (path.length === 1) {
        chart.append(svg("circle", {cx:x(path[0].x), cy:y(path[0].y), r:3, fill:color}));
      } else {
        const d = path.map((p,i) => (i ? "L" : "M") + x(p.x).toFixed(2) + "," + y(p.y).toFixed(2)).join(" ");
        chart.append(svg("path", {d, fill:"none", stroke:color, "stroke-width":2, "stroke-linejoin":"round"}));
      }
      path = [];
    }
    for (const p of sorted) { if (valid(p.y)) path.push(p); else addPath(); }
    addPath();
    const swatch = node("i", "swatch");
    swatch.style.backgroundColor = color;
    legend.append(append(node("span"), swatch, labels(source)));
  }
  return append(node("div","history-chart"),chart,legend);
}

function showSeries() {
  const data = state.detail;
  if (!data) return;
  const history = (data.history ?? []).filter(matchingSeries);
  const isPrice = $("measure").value === "price";
  const points = new Map();
  const raw = isPrice ? (data.prices ?? []).filter(matchingSeries) : history;
  for (const q of raw) {
    const source = isPrice ? "polymarket" : q.source;
    const t = isPrice ? q.time_ms : q.received_ms;
    if (!valid(t)) continue;
    if (!points.has(source)) points.set(source, []);
    points.get(source).push({x: t, y: isPrice ? q.price : (q.active === false ? null : q.decimal)});
  }
  $("chart").replaceChildren(plot(points, isPrice));
  showRules(data);
  showEpisodes(data);
  const sorted = history.slice().sort((a,b) => b.received_ms - a.received_ms);
  const maxPage = Math.max(0, Math.ceil(sorted.length / pageSize) - 1);
  state.historyPage = Math.min(state.historyPage ?? 0, maxPage);
  const start = state.historyPage * pageSize;
  const end = Math.min(start + pageSize, sorted.length);
  if (!sorted.length) {
    $("detail-history").replaceChildren(empty("Изменений ещё нет", "Журнал заполняется при получении новых данных."));
    return;
  }
  const historyTable = table(["Получено", "Время источника", "Источник", "Коэффициент", "Bid", "Ask", "Сделка"], sorted.slice(start, end).map(q => [
    cell(time(q.received_ms), date(q.received_ms)), time(q.source_ms), labels(q.source), fmt(q.decimal), price(q.bid), price(q.ask), price(q.last)
  ]));
  const pager = node("div", "pager");
  if (maxPage) {
    const previous = btn("Назад", () => { state.historyPage--; showSeries(); });
    const next = btn("Далее", () => { state.historyPage++; showSeries(); });
    previous.disabled = !state.historyPage;
    next.disabled = state.historyPage >= maxPage;
    pager.append(previous, next);
  }
  const foot = append(node("div", "table-foot"), "Записи " + (start + 1) + "–" + end + " из " + sorted.length, pager);
  replaceTable("detail-history",append(node("div"), historyTable, foot));
}

function comparisonStatus(rows, row, source) {
  const pair = (row.comparisons ?? []).find(c => c.bookmaker === source);
  const poly = row.quotes?.polymarket;
  const bk = row.quotes?.[source];
  if (!poly) return "Котировка Polymarket отсутствует";
  if (row.status === "ended") return "Матч завершён";
  const opposite = rows.find(r => r.market === row.market && r.side !== row.side)?.quotes?.[source];
  if (!opposite) return "Нет котировки БК на второй исход";
  if ([bk, poly, opposite].some(q => quality(q) === "Приостановлена")) return "Рынок приостановлен";
  if ([bk, poly, opposite].some(q => quality(q) === "Устарела")) return "Котировка устарела";
  if (!bk.rule || !poly.rule || bk.rule !== poly.rule || bk.rule !== opposite.rule) return "Профили расчёта различаются";
  if (!valid(poly.ask) || !poly.ask_size) return "Отсутствует исполнимая заявка на продажу";
  if (poly.fee_rate == null || (poly.fee_rate && poly.fee_exponent !== 1)) return "Условия комиссии недостаточны для расчёта";
  if (!bk.decimal || !opposite.decimal) return "Неполная линия букмекера";
  return pair ? "Сравнение доступно" : "Недостаточно данных или глубины по лучшей цене";
}

function showRules(data) {
  const row = (data.rows ?? []).find(matchingSeries);
  if (!row) {
    $("detail-rules").replaceChildren(empty("Условия отсутствуют", "Для выбранного исхода нет текущих рынков."));
    return;
  }
  const sources = Object.entries(row.quotes ?? {});
  const fragment = document.createDocumentFragment();
  const opened = new Set([...$("detail-rules").querySelectorAll("details[open]")].map(el => el.dataset.source));
  for (const [source, q] of sources) {
    const details = node("details", "rule-item");
    details.dataset.source = source;
    details.open = opened.has(source);
    const summary = append(node("summary"), node("strong","",labels(source)),
      node("span","cell-sub", source === "polymarket" ? "Условия контракта" : comparisonStatus(data.rows,row,source)));
    append(details, summary, node("p","rule-id","ID правила · " + (q.rule_id || "—")),
      node("p","rule-id","Профиль · " + (q.rule || "—")),
      q.condition_id ? node("p","rule-id","Condition ID · " + q.condition_id) : null,
      node("p","terms",q.terms || "Текст условий отсутствует у источника."));
    fragment.append(details);
  }
  if (!sources.length) fragment.append(empty("Условия отсутствуют",""));
  $("detail-rules").replaceChildren(fragment);
}

function showEpisodes(data) {
  const episodes = (data.discrepancies ?? []).filter(matchingSeries);
  replaceTable("detail-gaps", episodes.length ? table(["Букмекер","Начало","Окончание","Длительность","Δ, п.п.","Пик |Δ|, п.п."],
    episodes.map(d => {
      const ended = d.ended_ms ?? (valid(d.expires_ms) && d.expires_ms <= now() ? d.expires_ms : null);
      return [labels(d.bookmaker), cell(time(d.started_ms),date(d.started_ms)),
        valid(ended) ? time(ended) : "Открыт", age(((ended ?? now()) - d.started_ms) / 1000), signed(d.gap_pp),fmt(d.peak_pp)];
    })) : empty("Эпизодов пока нет","Здесь отображаются сохранённые расхождения, достигшие порога регистрации."));
}

function detailQuotes(rows) {
  const data = [];
  for (const row of rows) {
    for (const [source, q] of Object.entries(row.quotes ?? {})) {
      const flags = quality(q);
      const comparison = comparisons(row, source)[0];
      const rule = q.rule ? String(q.rule) : "";
      data.push([cell(marketName(row.market),row.outcome), cell(labels(source), flags || ""),
        cell(fmt(q.decimal), valid(q.speed) ? signed(q.speed,4) + " / с" : "", "num"),
        cell(price(q.ask), "Bid " + price(q.bid)), price(q.last), formatMoney(q.liquidity),
        formatMoney(q.volume), valid(q.fee_rate) ? fmt(q.fee_rate * 100, 2) + " %" : "—",
        valid(q.decimal) && q.decimal > 0 ? fmt(100 / q.decimal, 2) + " %" : "—",
        valid(q.fair_prob) ? fmt(q.fair_prob * 100, 2) + " %" : "—",
        cell(signed(comparison?.gap_pp), valid(comparison?.duration_s) ? age(comparison.duration_s) : null),
        valid(q.confidence) ? fmt(q.confidence, 1) + " %" : "—",
        cell(time(q.received_ms), age(ageSeconds(q))), time(q.source_ms),
        cell(rule || "—", null, "ellip", rule), cell(q.token_id || "—", null, "ellip", q.token_id || "")]);
    }
  }
  return data.length ? table(["Рынок / исход", "Источник", "K / скорость", "Ask / Bid", "Сделка", "Ликвидность",
    "Объём", "Ставка комиссии", "P = 1 / K", "P БК без маржи", "Δ с комиссией / длительность", "Совпадение",
    "Получено / возраст", "Время источника", "Правило расчёта", "Токен"], data) : empty("Нет текущих котировок", "Исторические значения доступны в журнале.");
}

function renderDetail() {
  const data = state.detail;
  const id = route().id;
  $("detail-export").replaceChildren(exportLink("csv", id), exportLink("json", id));
  if (!data?.event) {
    $("detail-title").textContent = "Матч";
    $("detail-sub").textContent = state.detailError ? "Не удалось загрузить матч · " + state.detailError : "Загрузка данных матча…";
    options("series", []);
    for (const el of ["chart","detail-quotes","detail-latency","detail-history","detail-rules","detail-gaps"]) $(el).replaceChildren();
    return;
  }
  const e = data.event;
  $("detail-title").textContent = e.home + " / " + e.away;
  $("detail-sub").textContent = [e.tournament, statuses[e.status], valid(e.best_of) ? "BO" + e.best_of : "",
    date(e.start_ms), state.detailError ? "Снимок матча недоступен · " + state.detailError : ""].filter(Boolean).join("  /  ");
  options("series", seriesChoices(data));
  showSeries();
  replaceTable("detail-quotes", detailQuotes(data.rows ?? []));
  const latency = (data.latency ?? []).slice().sort((a,b) => b.observed_ms - a.observed_ms);
  replaceTable("detail-latency",latency.length ? table(["Наблюдение","Рынок / исход","Первое изменение","Следующий источник","Разница получения"],
    latency.map(l => [cell(time(l.observed_ms), date(l.observed_ms)), cell(marketName(l.market), nameForSide(e,l.side)),
      labels(l.leader), labels(l.follower), fmt(l.lag_ms,0) + " мс"])) :
    empty("Связанные изменения ещё не обнаружены", "Разница времени получения появится после сопоставимых изменений у двух источников."));
}

$("filters").addEventListener("submit", e => e.preventDefault());
$("filters").addEventListener("input", () => { state.page = 0; if (state.board) renderBoard(); });
$("statuses").addEventListener("click", e => {
  const button = e.target.closest("button");
  if (!button) return;
  state.status = button.dataset.status;
  state.page = 0;
  reflectStatus();
  if (state.board) renderBoard();
});
$("series").addEventListener("change", () => { state.historyPage = 0; showSeries(); });
$("archive-query").addEventListener("input", () => {
  clearTimeout(state.archiveTimer);
  state.archiveRequest++;
  state.archiveOffset = 0;
  state.archiveTimer = setTimeout(loadArchive, 200);
});
$("measure").addEventListener("change", showSeries);
window.addEventListener("hashchange", navigate);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
document.addEventListener("click", e => {
  if (!e.target.closest(".export")) document.querySelectorAll(".export[open]").forEach(el => { el.open = false; });
});
$("timezone").textContent = "Время браузера · " + Intl.DateTimeFormat().resolvedOptions().timeZone;
navigate();
setInterval(() => { if (!document.hidden && !state.syncing) refresh(); }, 3000);
