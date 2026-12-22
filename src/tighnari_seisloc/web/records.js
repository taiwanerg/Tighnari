import { $, fmt, time, node, get, map, grade, reviewLabel, depthText, intensityBadge } from "./common.js?v=20261221-depth-mechanism";
let data = null, page = 0, selected = null, requestVersion = 0, baseView = null, limits = null;
const pageSize = 30, svg = $("records-map"), NS = "http://www.w3.org/2000/svg";
const taiwanDate = (date = new Date()) => new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit" }).format(date);
function preset(days) {
  const end = taiwanDate(), start = new Date(end + "T00:00:00+08:00");
  start.setTime(start.getTime() - (days - 1) * 86400000);
  $("start-date").value = taiwanDate(start); $("end-date").value = end;
  document.querySelectorAll("[data-days]").forEach(b => b.classList.toggle("active", Number(b.dataset.days) === days));
}
function magLabel(e) { return Number.isFinite(e.magnitude) ? `${e.magnitude_type || "M"} ${fmt(e.magnitude)}` : "無規模"; }
function select(e) {
  selected = e.id;
  const block = node("div", { class: "record-selection-body" }), values = node("dl");
  const heading = node("div", { class: "record-selection-heading" });
  heading.append(node("h3", {}, e.place || "推估震央"), node("strong", { class: "record-selection-magnitude" }, magLabel(e)));
  block.append(heading, node("time", {}, time(e.origin) + " UTC+8"));
  for (const [label, value] of [["經緯度", `${fmt(e.lat, 4)}°N / ${fmt(e.lon, 4)}°E`], ["深度", depthText(e)], ["品質", e.quality_grade || "未分級"]]) values.append(node("dt", {}, label), node("dd", {}, value));
  block.append(values, node("a", { href: "/events/" + encodeURIComponent(e.id), class: "summary-link" }, e.summary_only ? "查看地震摘要 →" : "查看地震詳情 →"));
  $("selected-record").replaceChildren(block);
  svg.querySelectorAll(".record-marker").forEach(marker => marker.classList.toggle("selected", marker.dataset.eventId === selected));
  document.querySelectorAll("#record-table tr[data-event-id]").forEach(row => row.classList.toggle("selected", row.dataset.eventId === selected));
}
async function drawMap() {
  const current = data;
  const result = await map(svg, null, [], { events: current?.items || [], fitEvents: $("fit-records").checked, onSelect: select });
  if (current !== data) return;
  baseView = svg.getAttribute("viewBox").split(" ").map(Number);
  limits = panLimits(result.bounds, baseView);
  resizeMarkers();
  $("map-empty").hidden = Boolean(current?.total);
  $("map-note").hidden = result.visible === result.total;
  $("map-note").textContent = `${result.visible} / ${result.total} 筆在圖內`;
  if (selected && current) { const item = current.items.find(e => e.id === selected); if (item) select(item); }
}
function renderTable() {
  const items = data?.items || [], count = Math.ceil(items.length / pageSize);
  $("record-page").textContent = count ? `${page + 1} / ${count}` : "0 / 0";
  $("record-prev").disabled = page === 0; $("record-next").disabled = page + 1 >= count;
  const rows = items.slice(page * pageSize, (page + 1) * pageSize).map(e => {
    const row = node("tr", { "data-event-id": e.id, class: e.id === selected ? "selected" : "" });
    const when = node("td"), place = node("td"), quality = node("td"), link = node("td");
    const button = node("button", { type: "button", class: "record-select" }, time(e.origin));
    button.onclick = () => select(e); when.append(button);
    place.append(node("strong", {}, e.place || "推估震央"), node("small", {}, `${fmt(e.lat, 4)}°N / ${fmt(e.lon, 4)}°E`));
    if (reviewLabel(e)) place.append(node("small", {}, reviewLabel(e)));
    quality.append(e.quality_grade ? grade(e) : node("span", { class: "muted" }, "未分級"));
    link.append(node("a", { href: "/events/" + encodeURIComponent(e.id) }, e.summary_only ? "摘要" : "詳細資料"));
    const gdms = node("td");
    gdms.append(e.gdms_enriched ? "是" : node("span", { class: "muted" }, "否"));
    const intensity = node("td");
    intensity.append(e.palert_intensity ? intensityBadge(e.palert_intensity_index, e.palert_intensity) : node("span", { class: "muted" }, "—"));
    row.append(when, place, node("td", {}, magLabel(e)), node("td", {}, depthText(e)), intensity, gdms, quality, link);
    return row;
  });
  if (!rows.length) { const cell = node("td", { colspan: "8", class: "empty" }, "此日期範圍沒有符合條件的地震記錄。"); const row = node("tr"); row.append(cell); rows.push(row); }
  $("record-table").replaceChildren(...rows);
}
function chart() {
  const monthly = (Date.parse(data.end) - Date.parse(data.start)) / 86400000 > 120;
  const counts = new Map();
  for (const entry of data.daily) { const key = monthly ? entry.date.slice(0, 7) : entry.date; counts.set(key, (counts.get(key) || 0) + entry.count); }
  const labels = [], values = [], cursor = new Date(data.start + "T00:00:00Z"), end = new Date(data.end + "T00:00:00Z");
  if (monthly) cursor.setUTCDate(1);
  while (cursor <= end) { const key = cursor.toISOString().slice(0, monthly ? 7 : 10); labels.push(key); values.push(counts.get(key) || 0); monthly ? cursor.setUTCMonth(cursor.getUTCMonth() + 1) : cursor.setUTCDate(cursor.getUTCDate() + 1); }
  const out = document.createDocumentFragment(), width = $("count-chart").clientWidth || 440, height = 180, max = Math.max(3, Math.ceil(Math.max(0, ...values) / 3) * 3), step = (width - 64) / Math.max(1, labels.length);
  function shape(tag, attrs, text = "") { const element = document.createElementNS(NS, tag); for (const [key,value] of Object.entries(attrs)) element.setAttribute(key, value); element.textContent = text; return element; }
  for (let i = 0; i <= 3; i++) { const y = 20 + i * 40; out.append(shape("path", { d: `M48 ${y}H${width - 14}`, stroke: "#294047" })); out.append(shape("text", { x: 40, y: y + 4, "text-anchor": "end", fill: "#8fa5a5", "font-size": 16 }, String(Math.round(max * (3 - i) / 3)))); }
  values.forEach((value, i) => { const h = value / max * 120, bar = shape("rect", { x: 50 + i * step, y: 140 - h, width: Math.max(0.6, step * 0.75), height: h, rx: Math.min(3, step / 4), fill: "#8edbc3" }); bar.append(shape("title", {}, `${labels[i]}：${value} 筆`)); out.append(bar); });
  if (labels.length) { out.append(shape("text", { x: 50, y: 166, fill: "#8fa5a5", "font-size": 16 }, labels[0])); out.append(shape("text", { x: width - 14, y: 166, fill: "#8fa5a5", "font-size": 16, "text-anchor": "end" }, labels.at(-1))); }
  $("count-chart").setAttribute("viewBox", `0 0 ${width} ${height}`); $("count-chart").replaceChildren(out);
  $("count-chart-title").textContent = monthly ? "每月記錄數" : "每日記錄數";
}
function distribution() {
  const labels = [["at_least5", "≥5.0"], ["from4to5", "4.0–4.9"], ["from3to4", "3.0–3.9"], ["under3", "≤2.9"], ["unknown", "無規模"]];
  $("magnitude-distribution").replaceChildren(...labels.map(([key,label]) => {
    const row = node("div", { class: "distribution-row" }), track = node("div", { class: "distribution-track" }), bar = node("span");
    bar.style.width = `${data.total ? data.magnitude_counts[key] / data.total * 100 : 0}%`; track.append(bar);
    row.append(node("span", {}, label), track, node("strong", {}, data.magnitude_counts[key].toLocaleString())); return row;
  }));
}
async function load() {
  const version = ++requestVersion, params = new URLSearchParams({ start: $("start-date").value, end: $("end-date").value, status: $("record-state").value, min_quality: $("record-quality").value });
  params.set("exclude_no_magnitude", String(excludeChoice));
  $("record-error").hidden = true;
  if (params.get("start") > params.get("end")) { $("record-error").textContent = "開始日期不得晚於結束日期。"; $("record-error").hidden = false; return; }
  const minMagnitude = $("min-magnitude").value.trim();
  if (minMagnitude) {
    const value = Number(minMagnitude);
    if (!Number.isFinite(value) || value < 0.1 || value > 9.9 || !$("min-magnitude").validity.valid) { $("record-error").textContent = "規模請輸入 0.1 至 9.9 之間、最多一位小數的數值。"; $("record-error").hidden = false; return; }
    params.set("min_magnitude", value.toFixed(1));
  }
  $("record-query").disabled = true; $("records-status").textContent = "查詢中…";
  try {
    const result = await get("/api/records?" + params);
    if (version !== requestVersion) return;
    data = result; page = 0; selected = data.items[0]?.id || null;
    history.replaceState(null, "", "/records?" + params);
    $("metric-total").textContent = data.total.toLocaleString(); $("metric-magnitude").textContent = data.with_magnitude.toLocaleString(); $("metric-unknown").textContent = data.without_magnitude.toLocaleString();
    $("metric-largest").textContent = data.largest ? magLabel(data.largest) : "—"; $("metric-largest").title = data.largest?.place || "";

    $("selected-record").replaceChildren(node("p", { class: "muted" }, "此範圍沒有可選取的記錄"));
    renderTable(); chart(); distribution();
    if (data.items.length) select(data.items[0]);
    $("records-status").textContent = "記錄已更新";
    try { await drawMap(); } catch { $("map-note").hidden = false; $("map-note").textContent = "地圖載入失敗，請重新查詢。"; }
  } catch (error) {
    if (version !== requestVersion) return;
    $("record-error").textContent = "無法取得記錄，請確認日期範圍不超過十年，稍後再試。"; $("record-error").hidden = false; $("records-status").textContent = "查詢失敗";
  } finally { if (version === requestVersion) $("record-query").disabled = false; }
}
$("record-filters").onsubmit = event => { event.preventDefault(); load(); };
document.querySelectorAll("[data-days]").forEach(button => button.onclick = () => { preset(Number(button.dataset.days)); load(); });
for (const id of ["start-date", "end-date"]) $(id).addEventListener("input", () => document.querySelectorAll("[data-days]").forEach(button => button.classList.remove("active")));
$("record-prev").onclick = () => { page = Math.max(0, page - 1); renderTable(); };
$("record-next").onclick = () => { page++; renderTable(); };
$("fit-records").onchange = () => drawMap().catch(() => {});
$("exclude-no-magnitude").onchange = () => { excludeChoice = $("exclude-no-magnitude").checked; load(); };
// A magnitude floor always drops events without a magnitude, so the checkbox is shown checked and locked.
let excludeChoice = false;
function syncMagnitudeFilter() {
  const active = Boolean($("min-magnitude").value.trim()) || $("min-magnitude").validity.badInput;
  $("exclude-no-magnitude").disabled = active;
  $("exclude-no-magnitude").checked = active || excludeChoice;
}
$("min-magnitude").addEventListener("input", syncMagnitudeFilter);
$("min-magnitude").onchange = () => load();
$("record-quality").onchange = () => load();
function resizeMarkers() {
  const matrix = svg.getScreenCTM();
  if (!matrix) return;
  const scale = Math.hypot(matrix.a, matrix.b);
  if (!scale) return;
  svg.querySelectorAll(".record-marker").forEach(marker => marker.setAttribute("r", Number(marker.dataset.radius) / scale));
}
// The area the view may show: the location boundary plus a margin, never less than the initial view
// (which already fits the window and any events plotted outside the boundary).
function panLimits(bounds, base) {
  if (!bounds?.every(Number.isFinite)) return null;
  const [bx, by, bw, bh] = bounds, margin = 0.08 * Math.max(bw, bh);
  const left = Math.min(base[0], bx - margin), top = Math.min(base[1], by - margin);
  const right = Math.max(base[0] + base[2], bx + bw + margin), bottom = Math.max(base[1] + base[3], by + bh + margin);
  return [left, top, right - left, bottom - top];
}
// Widest view allowed: zooming out stops once the whole allowed area is visible.
function maxWidth() {
  if (!limits) return baseView[2] * 2;
  return Math.max(baseView[2], limits[2], limits[3] * baseView[2] / baseView[3]);
}
function clampAxis(start, size, min, extent) {
  return size >= extent ? min + (extent - size) / 2 : Math.min(Math.max(start, min), min + extent - size);
}
function clampView([x, y, w, h]) {
  if (!limits) return [x, y, w, h];
  return [clampAxis(x, w, limits[0], limits[2]), clampAxis(y, h, limits[1], limits[3]), w, h];
}
function setView(box) {
  svg.setAttribute("viewBox", clampView(box).join(" "));
  resizeMarkers();
}
const viewBox = () => svg.getAttribute("viewBox").split(" ").map(Number);
function toView(clientX, clientY) {
  const matrix = svg.getScreenCTM();
  return matrix ? new DOMPoint(clientX, clientY).matrixTransform(matrix.inverse()) : null;
}
// Zoom about a point in viewBox coordinates (the centre when omitted), within the button limits.
function zoomAt(factor, point) {
  if (!baseView) return;
  const [x,y,w,h] = viewBox(), nextWidth = Math.min(maxWidth(), Math.max(baseView[2] / 12, w * factor)), k = nextWidth / w;
  const px = point ? point.x : x + w / 2, py = point ? point.y : y + h / 2;
  setView([px - (px - x) * k, py - (py - y) * k, nextWidth, h * k]);
}
$("map-zoom-in").onclick = () => zoomAt(0.7); $("map-zoom-out").onclick = () => zoomAt(1 / 0.7); $("map-reset").onclick = () => { if (baseView) setView(baseView); };
svg.addEventListener("wheel", event => {
  if (!baseView) return;
  event.preventDefault();
  const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 400 : 1);
  zoomAt(Math.exp(Math.max(-100, Math.min(100, delta)) * 0.002), toView(event.clientX, event.clientY));
}, { passive: false });
// One pointer pans; two pointers (touch) pinch-zoom about their midpoint.
let drag = null, pinch = null;
const pointers = new Map();
function startDrag(x, y) { drag = { x, y, box: viewBox() }; }
function pinchState() {
  const [a, b] = [...pointers.values()];
  return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2, distance: Math.hypot(a.x - b.x, a.y - b.y) };
}
svg.addEventListener("pointerdown", event => {
  const onMarker = Boolean(event.target.closest(".record-marker"));
  if (onMarker && !pointers.size) return;
  pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  if (!onMarker) svg.setPointerCapture(event.pointerId);
  if (pointers.size === 2) { drag = null; pinch = pinchState(); }
  else if (pointers.size === 1) startDrag(event.clientX, event.clientY);
});
svg.addEventListener("pointermove", event => {
  if (!pointers.has(event.pointerId)) return;
  pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  if (pinch && pointers.size >= 2) {
    const next = pinchState(), before = toView(pinch.x, pinch.y), after = toView(next.x, next.y);
    if (!before || !after) return;
    const [x,y,w,h] = viewBox();
    setView([x + before.x - after.x, y + before.y - after.y, w, h]);
    if (pinch.distance > 0 && next.distance > 0) zoomAt(pinch.distance / next.distance, before);
    pinch = next;
    return;
  }
  if (!drag) return;
  const [x,y,w,h] = drag.box, rect = svg.getBoundingClientRect();
  setView([x - (event.clientX - drag.x) * w / rect.width, y - (event.clientY - drag.y) * h / rect.height, w, h]);
});
for (const name of ["pointerup", "pointercancel"]) svg.addEventListener(name, event => {
  pointers.delete(event.pointerId);
  if (pointers.size >= 2) { pinch = pinchState(); return; }
  pinch = null; drag = null;
  // Continue panning with the remaining finger without a jump.
  if (pointers.size === 1) { const [rest] = pointers.values(); startDrag(rest.x, rest.y); }
});
let resizeTimer; window.addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(() => { if (data) chart(); drawMap().catch(() => {}); }, 200); });
preset(7);
const query = new URLSearchParams(location.search);
excludeChoice = query.get("exclude_no_magnitude") === "true";
if (query.has("min_magnitude")) $("min-magnitude").value = query.get("min_magnitude");
syncMagnitudeFilter();
for (const [key,id] of [["start", "start-date"], ["end", "end-date"], ["status", "record-state"], ["min_quality", "record-quality"]]) if (query.has(key)) $(id).value = query.get(key);
if (query.has("start") || query.has("end")) document.querySelectorAll("[data-days]").forEach(button => button.classList.remove("active"));
load();
