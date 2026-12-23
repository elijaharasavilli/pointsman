"use strict";
// The live board. Everything on it comes from /api/state and /api/events of this gateway.
const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";
const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
let key = new URLSearchParams(location.search).get("key") || "";
let state = null, panels = {}, trains = new Map(), known = new Set();

function el(tag, attrs = {}, ...kids) {
  const svg = ["svg", "g", "path", "line", "rect", "circle", "text", "tspan"].includes(tag);
  const e = svg ? document.createElementNS(SVG, tag) : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  e.append(...kids.filter((k) => k !== null));
  return e;
}
const headers = () => (key ? { authorization: "Bearer " + key } : {});
const money = (n) => n && n < 0.0001 ? "under $0.0001" : "$" + (n >= 1 ? n.toFixed(2) : !n ? "0" : n.toFixed(n >= 0.01 ? 3 : 4));
const secs = (s) => (s >= 90 ? Math.round(s / 60) + " min" : s >= 10 ? Math.round(s) + " s" : s.toFixed(1) + " s");
const many = (n, one, more) => `${n.toLocaleString("en")} ${n === 1 ? one : more}`;
const WHY = { rate_limit: "rate limit", quota: "quota used up", server: "server error", timeout: "too slow", network: "connection lost", retired: "model is gone",
  auth: "key refused", outrun: "too slow, outrun", bad_answer: "useless answer", context: "text too long", bad_request: "bad request" };

// ------------------------------------------------------------------ one panel per route
const small = () => innerWidth <= 640;
function drawPanel(route) {
  const box = el("article", { class: "panel" }, ...[1, 2, 3, 4].map(() => el("span", { class: "screw" })));
  box.append(el("header", {}, el("span", { class: "plate" }, route.name),
    el("p", {}, route.strategy === "fastest" ? "The quickest model goes first" : "Tried from the top down")));
  $("lines").append(box);
  const W = box.clientWidth - (small() ? 24 : 52), gap = small() ? 82 : 84, top = 70, n = route.targets.length;
  const x0 = small() ? 34 : W * 0.2, slope = small() ? 0.3 : 0.9, at = (i) => x0 + i * gap * slope, y = (i) => top + i * gap;
  const signalX = Math.max(at(n - 1) + (small() ? 34 : 70), small() ? 0 : W * 0.44);
  const svg = el("svg", { viewBox: `0 0 ${W} ${y(n - 1) + 30}`, height: y(n - 1) + 30, role: "img", "aria-label": `Models of ${route.name}: ${route.targets.join(", ")}` });
  box.append(svg);
  const p = { svg, tracks: {}, stop: x0 - 26 };
  svg.append(el("path", { class: "rail", d: `M-20 ${top}H${signalX}` }));
  if (n > 1) svg.append(el("path", { class: "rail", d: `M${x0} ${top}L${at(n - 1)} ${y(n - 1)}` }));
  route.targets.forEach((id, i) => {
    const Y = y(i), g = el("g", { class: "track" });
    if (i) g.append(el("path", { class: "rail", d: `M${at(i)} ${Y}H${signalX}` }));
    const rest = el("path", { class: "rail", d: `M${signalX} ${Y}H${W + 20}` });
    const arm = el("g", { class: "arm" }, el("rect", { x: signalX - 3, y: Y - 45, width: 36, height: 11, rx: 1 }), el("rect", { class: "band", x: signalX + 20, y: Y - 45, width: 5, height: 11 }));
    arm.style.transformOrigin = `${signalX}px ${Y - 39.5}px`;
    const note = el("text", { class: "note" }), slash = id.indexOf("/");
    const model = id.slice(slash + 1), labelX = signalX + 46, room = Math.floor((W - labelX) / 9);
    const name = el("text", { class: "name", x: labelX, y: Y - 32 }, el("tspan", {}, id.slice(0, slash) + " "), model.length + slash > room ? "…" + model.slice(-(room - slash - 2)) : model);
    const count = el("text", { class: "count", x: W - 14, y: Y - 13 });
    note.setAttribute("x", labelX); note.setAttribute("y", Y - 13);
    g.append(rest, el("line", { class: "gap", x1: signalX, x2: signalX, y1: Y - 6, y2: Y + 6 }),
      el("line", { class: "post", x1: signalX, x2: signalX, y1: Y - 5, y2: Y - 48 }), arm, el("circle", { class: "lamp", cx: signalX - 10, cy: Y - 39, r: 6.5 }), name, note, count);
    svg.append(g);
    const line = el("path", { d: i ? `M-120 ${top}H${x0}L${at(i)} ${Y}H${W + 160}` : `M-120 ${top}H${W + 160}`, fill: "none" });
    svg.append(line);
    p.tracks[id] = { g, arm, rest, note, count, line, signal: 120 + x0 + (i ? Math.hypot(at(i) - x0, Y - top) : 0) + signalX - at(i) - 14 };
  });
  p.trains = el("g"); svg.append(p.trains);
  p.wait = 120 + x0 - 8;
  panels[route.name] = p;
}
function drawAll() {
  $("lines").replaceChildren(); panels = {}; trains.clear();
  state.routes.forEach(drawPanel);
  paintSignals();
}
function paintSignals() {
  const passed = (Date.now() - state.at) / 1000;
  $("mast").classList.toggle("stop", state.tracks.some((t) => t.signal === "red" && t.opens_in > passed));
  for (const t of state.tracks) for (const p of Object.values(panels)) {
    const s = p.tracks[t.id]; if (!s) continue;
    const left = t.opens_in - passed, color = t.signal === "red" && left <= 0 ? "amber" : t.signal;
    s.g.setAttribute("class", "track " + color);
    s.arm.style.transform = `rotate(${{ green: -48, amber: -20, red: 0 }[color]}deg)`;
    s.rest.setAttribute("class", "rail" + (color === "red" ? " shut" : ""));
    s.count.textContent = t.answered + t.failed ? `${many(t.answered, "answer", "answers")}, ${many(t.failed, "failure", "failures")}` : "";
    s.note.textContent = color === "red" ? `closed, opens in ${secs(left)}` : color === "amber" ? "failed lately, tried last" : t.latency === null ? "clear, not used yet" : `clear, answers in ${secs(t.latency)}`;
  }
}

// ------------------------------------------------------------------ trains: one per call
class Train {
  constructor(e) {
    this.p = panels[e.route]; this.pos = 20; this.todo = []; this.line = Object.values(this.p.tracks)[0].line;
    this.cars = [["engine", 26], ["car", 22], ["car", 22]].map(([c, w]) => el("rect", { class: c, x: -w / 2, y: -9, width: w, height: 18, rx: c === "engine" ? 6 : 3 }));
    this.tag = el("text", {}, "");
    this.g = el("g", { class: "train" }, ...this.cars, this.tag);
    this.p.trains.append(this.g); this.goal = this.p.wait - trains.size % 3 * 6; this.speed = 0;
  }
  attempt(a) { this.todo.push(a); }
  step(dt) {
    const d = this.goal - this.pos, dir = Math.sign(d), far = Math.abs(d);
    this.speed = Math.min(this.speed + 1500 * dt, 760, 90 + far * 5);
    if (far > 1.5) this.pos += dir * Math.min(far, this.speed * dt);
    else { this.speed = 0; this.next(); }
    let at = this.pos;
    this.cars.forEach((c, i) => {
      const a = this.line.getPointAtLength(Math.max(0, at)), b = this.line.getPointAtLength(Math.max(0, at - 8));
      c.setAttribute("transform", `translate(${a.x} ${a.y}) rotate(${Math.atan2(a.y - b.y, a.x - b.x) * 180 / Math.PI})`);
      if (!i) { this.tag.setAttribute("x", Math.max(a.x - 24, 50)); this.tag.setAttribute("y", a.y + 24); }
      at -= i ? 24 : 27;
    });
  }
  next() {
    if (this.leaving) return this.end();
    if (this.back) { this.back = false; this.goal = this.p.wait; return; }
    const now = performance.now();
    if (now < (this.hold || 0)) return;
    if (this.at) {  // standing at a signal, the answer is known
      const a = this.at; this.at = null;
      if (a.result === "ok") { if (this.failed) this.g.classList.add("saved"); this.tag.textContent = this.failed ? "saved" : ""; this.leaving = true; this.goal = this.line.getTotalLength(); return; }
      this.failed = true; this.tag.textContent = WHY[a.result] || a.result; this.goal = this.p.wait; this.hold = now + 500; return;
    }
    const a = this.todo.shift();
    if (a) {
      const t = this.p.tracks[a.target]; if (!t) return;
      this.line = t.line; this.goal = t.signal; this.at = a; if (a.result === "ok" && !this.failed) this.tag.textContent = "";
    } else if (this.over) this.end();
  }
  end() { this.g.remove(); trains.delete(this.id); }
}
let before = 0;
function frame(now) {
  const dt = Math.min(0.05, (now - before) / 1000); before = now;
  for (const t of [...trains.values()]) t.step(dt);
  requestAnimationFrame(frame);
}

// ------------------------------------------------------------------ words, book, tickets
function paintWords() {
  const t = state.totals, h = $("headline");
  if (!t.calls) h.replaceChildren("Waiting for the first call");
  else if (t.saved) h.replaceChildren(el("b", {}, many(t.saved, "call", "calls")), " saved by a switch today");
  else h.replaceChildren(many(t.answered, "call", "calls") + " answered, no switch needed");
  const lost = t.calls - t.answered - t.refused;
  $("figures").textContent = t.calls ? [many(t.calls, "call", "calls") + " in 24 hours", many(lost, "failed", "failed"), t.refused ? many(t.refused, "over a limit", "over a limit") : "",
    many(t.tokens, "token", "tokens"), money(t.cost), `half answered within ${secs(t.median_seconds)}`].filter(Boolean).join("  ·  ") : "The tracks are ready.";
}
function row(c, fresh) {
  const way = el("span", { class: "way" });
  c.attempts.forEach((a) => a.result === "ok" ? way.append(el("b", {}, a.target)) : way.append(el("s", { title: a.detail }, a.target), el("i", {}, WHY[a.result] || a.result)));
  if (c.status === 429) way.append(el("span", { class: "lost" }, "over its limit"));
  else if (c.status === 499) way.append(el("span", { class: "lost" }, "the app hung up"));
  else if (c.status !== 200) way.append(el("span", { class: "lost" }, "no answer"));
  if (c.saved) way.append(el("span", { class: "stamp" }, "SAVED"));
  const time = new Date(c.at * 1000).toLocaleTimeString("en-GB");
  return el("div", { class: "row" + (fresh ? " new" : "") }, el("time", {}, time), el("span", { class: "team" }, c.team), way,
    el("span", {}, secs(c.seconds)), el("span", { class: "cost" }, money(c.cost)));
}
function paintBook() {
  const box = $("register"), rows = state.recent.slice(0, 16);
  if (!rows.length) {
    box.replaceChildren(el("div", { class: "empty" }, "The book is empty. Send the first call:", el("pre", {},
      `curl ${location.origin}/v1/chat/completions \\\n  -H "Authorization: Bearer YOUR_TEAM_KEY" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model": "${state.routes[0].name}", "messages": [{"role": "user", "content": "Hello"}]}'`)));
    return;
  }
  const head = el("div", { class: "row head" }, ...["Time", "Team", "The way it took", "Seconds", "Cost"].map((t) => el("span", {}, t)));
  box.replaceChildren(head, ...rows.map((c) => row(c, known.size && !known.has(c.id))));
  known = new Set(rows.map((c) => c.id));
}
function paintTickets() {
  $("tickets").replaceChildren(...state.teams.map((t) => {
    const b = t.budgets[0], used = b ? Math.min(1, b.spent / b.budget) : 0;
    const card = el("article", { class: "ticket" + (used >= 0.97 ? " full" : "") }, el("h3", {}, t.name));
    for (const x of t.budgets) card.append(el("p", {}, `${money(x.spent)} of ${money(x.budget)} ${x.period === "day" ? "today" : "this month"}`));
    if (!b) card.append(el("p", {}, "No budget set"));
    if (t.requests_per_minute) card.append(el("p", {}, `${t.requests_per_minute} calls a minute`));
    if (b) card.append(el("div", { class: "holes", role: "img", "aria-label": Math.round(used * 100) + "% used" }, ...Array.from({ length: 10 }, (_, i) => el("span", { class: i < Math.floor(used * 10 + 0.05) ? "out" : "" }))));
    return card;
  }));
}

// ------------------------------------------------------------------ talking to the gateway
async function refresh() {
  const r = await fetch("/api/state", { headers: headers() });
  if (r.status === 401) { if (!$("door").open) $("door").showModal(); return false; }
  const first = !state, old = state && JSON.stringify(state.routes);
  state = await r.json(); state.at = Date.now();
  if (first || old !== JSON.stringify(state.routes)) drawAll(); else paintSignals();
  paintWords(); paintBook(); paintTickets();
  return true;
}
function contact(cls, text) { $("contact").className = "contact " + cls; $("contact").textContent = text; }
let due = 0;
const soon = () => { if (!due) due = setTimeout(() => { due = 0; refresh().catch(() => {}); }, 700); };
function hear(e) {
  if (e.kind === "start" && !calm && !document.hidden && panels[e.route] && trains.size < 14) { const t = new Train(e); t.id = e.id; trains.set(e.id, t); }
  if (e.kind === "attempt") trains.get(e.id)?.attempt(e);
  if (e.kind === "done") { const t = trains.get(e.id); if (t) t.over = true; }
  if (e.kind !== "start") soon();
}
async function listen() {
  for (;;) {
    try {
      if (!(await refresh())) return;
      const r = await fetch("/api/events", { headers: headers() });
      contact("on", "Live");
      const lines = r.body.pipeThrough(new TextDecoderStream()).getReader();
      for (let rest = ""; ;) {
        const { value, done } = await lines.read(); if (done) break;
        const parts = (rest + value).split("\n\n"); rest = parts.pop();
        for (const p of parts) if (p.startsWith("data: ")) hear(JSON.parse(p.slice(6)));
      }
    } catch { /* the gateway stopped: say so and keep trying */ }
    contact("off", "No contact with the gateway, trying again");
    await new Promise((f) => setTimeout(f, 2000));
  }
}
$("door").addEventListener("close", () => { key = $("key").value.trim(); if (key) listen(); });
let width = innerWidth;
addEventListener("resize", () => { if (state && innerWidth !== width) { width = innerWidth; drawAll(); } });
setInterval(() => { if (state) paintSignals(); }, 500);
requestAnimationFrame(frame);
document.fonts.ready.then(listen);
