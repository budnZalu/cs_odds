const el = id => document.getElementById(id);
const rub = value => value == null ? "—" : (value/100).toLocaleString("ru-RU", {
  style:"currency",currency:"RUB"
});
const time = ms => ms ? new Date(ms).toLocaleTimeString("ru-RU",{fractionalSecondDigits:3,
  hour:"2-digit",minute:"2-digit",second:"2-digit"}) : "—";

function operation(op) {
  const s = op.signal;
  const tr = document.createElement("tr");
  const add = (title, sub) => {
    const td = tr.insertCell();
    td.textContent = title;
    if (sub) {
      const small = document.createElement("small");
      small.className = "cell-sub";
      small.textContent = sub;
      td.append(small);
    }
    return td;
  };
  add(s.match, (s.market ? "Карта "+s.market : "Матч") + " · " + s.bookmaker.toUpperCase());
  add(op.state,op.reason);
  add(time(s.detected_ms), new Date(s.detected_ms).toLocaleDateString("ru-RU"));
  for (const [leg, team, price, unit] of [[op.poly, s.team, s.ask,"шт."],[op.book,s.opponent,s.odds,"₽"]]) {
    const td = add(team+" · "+leg.state, price+" → "+(leg.price ?? "—")+" · "+leg.filled+" "+unit);
    const stamp = document.createElement("small");
    stamp.className = "cell-sub";
    stamp.textContent = time(leg.sent_ms)+" → "+time(leg.confirmed_ms);
    td.append(stamp);
  }
  add(rub(op.pnl),op.latency_ms == null ? "В процессе" : op.latency_ms+" мс");
  add(op.id);
  return tr;
}

function render(data) {
  const {funds,stats,active,running} = data;
  el("auto-state").textContent = running ? "Симуляция запущена" : data.reason || "Остановлено";
  el("auto-start").disabled = running || Boolean(active);
  el("auto-stop").disabled = !running;
  el("auto-demo").disabled = !running || Boolean(active);
  el("auto-browser").textContent = data.browser ? "Подключён" : "Отключён";
  el("auto-poly").textContent = data.mock ? "Mock API доступен" : "Mock API отключён";
  el("auto-balance").textContent = rub(funds.poly+funds.book);
  el("auto-pnl").textContent = rub(stats.pnl);
  el("auto-total").textContent = "Завершено "+stats.completed+" из "+stats.total;
  el("auto-wallets").textContent = "БК "+rub(funds.book)+" · Polymarket "+rub(funds.poly);
  el("auto-executors").textContent = Object.entries(data.executors).map(([name,open]) =>
    name.toUpperCase()+" · "+(open ? "вкладка открыта" : "ожидание")).join("  /  ");
  const t = stats.latency;
  el("auto-times").textContent = t.mean == null ? "" :
    "Последние операции, мс · среднее "+t.mean+" · медиана "+t.median+" · p95 "+t.p95+" · p99 "+t.p99;
  el("auto-active").textContent = active ? active.signal.match+" · "+active.state : "Нет активных операций";
  el("auto-queue").textContent = "В очереди "+data.queued;
  el("auto-rows").replaceChildren(...[active,...data.history.filter(x => x.id !== active?.id)].filter(Boolean).map(operation));
}

let socket;
let reconnect;
export function automation(visible) {
  clearTimeout(reconnect);
  if (!visible) {
    if (socket) socket.close();
    socket = null;
    return;
  }
  if (socket) return;
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://")+location.host+"/api/automation/events");
  socket = ws;
  ws.onmessage = event => {
    const data = JSON.parse(event.data);
    if (!data.heartbeat && ws === socket) render(data);
  };
  ws.onclose = () => {
    if (socket !== ws) return;
    socket = null;
    el("auto-state").textContent = "Связь с панелью потеряна";
    el("auto-start").disabled = el("auto-demo").disabled = true;
    reconnect = setTimeout(()=>automation(!el("automation").hidden),2000);
  };
}

for (const command of ["start","stop","emergency","demo"]) {
  const button = el("auto-"+command);
  button.onclick = async () => {
    el("auto-error").textContent = "";
    button.disabled = true;
    try {
      const body = command === "demo" ? JSON.stringify({bookmaker:el("auto-source").value,
        scenario:el("auto-scenario").value, request_id:crypto.randomUUID()}) : undefined;
      const response = await fetch("/api/automation/"+command, {
        method:"POST", headers:{"Content-Type":"application/json"}, body, signal:AbortSignal.timeout(25000)
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || "Ошибка управления");
      if (result.funds) render(result);
    } catch (error) {
      el("auto-error").textContent = error.message;
      button.disabled = false;
    } finally {
      if (command === "emergency") button.disabled = false;
    }
  };
}
