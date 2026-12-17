// Record section: traces at their epicentral distance with 1-D P/S travel-time curves.

function node(tag, attrs = {}, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  n.append(...children);
  return n;
}

const MARGIN = { left: 64, right: 16, top: 14, bottom: 34 },
  LANES = 70,
  COLORS = { trace: "#7ab8d6", dim: "#4f7a8f", grid: "#253b42", muted: "#8a98a3", P: "#ffc857", S: "#b8b8e6" };

function niceStep(span, target) {
  const raw = span / target,
    mag = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
}

function curveAt(curve, d) {
  for (let i = 1; i < curve.length; i++)
    if (curve[i][0] >= d) {
      const [d0, t0] = curve[i - 1],
        [d1, t1] = curve[i];
      return t0 + ((d - d0) / (d1 - d0)) * (t1 - t0);
    }
  return null;
}

// Per-trace offset and peak are fixed for a frame, so compute them once.
function prepare(rows) {
  for (const r of rows) {
    const pts = r.segments.flat(),
      mids = pts.map((p) => (p[1] + p[2]) / 2).sort((a, b) => a - b);
    r.offset = mids[mids.length >> 1] || 0;
    r.peak = Math.max(1e-9, ...pts.map((p) => Math.max(Math.abs(p[1] - r.offset), Math.abs(p[2] - r.offset))));
  }
}

export function mountSection(host, data) {
  const origin = data.origin,
    canvas = node("canvas", { class: "section-canvas", "aria-label": "震央距剖面" }),
    tip = node("div", { class: "section-tip", hidden: "" }),
    gain = node("input", { type: "range", min: "0.5", max: "4", step: "0.1", value: "1", "aria-label": "振幅" }),
    adoptedOnly = node("input", { type: "checkbox" }),
    reset = node("button", { type: "button", disabled: "" }, "還原縮放"),
    note = node("p", { class: "wave-note section-note" });
  let view = null,
    hover = null,
    brush = null,
    hidden = 0;
  prepare(data.rows);

  const rows = () => data.rows.filter((r) => r.segments.length && (!adoptedOnly.checked || r.picks.some((p) => p.adopted)));
  function fullView() {
    const ds = rows().map((r) => r.distance_km);
    if (!ds.length) return { t0: data.start - origin, t1: data.end - origin, d0: 0, d1: 100 };
    const pad = Math.max(5, (Math.max(...ds) - Math.min(...ds)) * 0.04);
    return { t0: data.start - origin, t1: data.end - origin, d0: Math.max(0, Math.min(...ds) - pad), d1: Math.max(...ds) + pad };
  }
  function geometry() {
    const w = canvas.clientWidth,
      h = canvas.clientHeight,
      pw = w - MARGIN.left - MARGIN.right,
      ph = h - MARGIN.top - MARGIN.bottom;
    return {
      w, h, ph,
      x: (t) => MARGIN.left + ((t - view.t0) / (view.t1 - view.t0)) * pw,
      y: (d) => MARGIN.top + ((d - view.d0) / (view.d1 - view.d0)) * ph,
      t: (px) => view.t0 + ((px - MARGIN.left) / pw) * (view.t1 - view.t0),
      d: (py) => view.d0 + ((py - MARGIN.top) / ph) * (view.d1 - view.d0),
    };
  }
  // At most LANES traces in view, preferring adopted picks then SNR; zooming in reveals the rest.
  function visibleRows() {
    const gap = (view.d1 - view.d0) / LANES,
      inView = rows().filter((r) => r.distance_km >= view.d0 - gap && r.distance_km <= view.d1 + gap),
      ranked = [...inView].sort(
        (a, b) => b.picks.some((p) => p.adopted) - a.picks.some((p) => p.adopted) || (b.snr || 0) - (a.snr || 0),
      ),
      kept = [];
    for (const r of ranked)
      if (r === hover || kept.every((k) => Math.abs(k.distance_km - r.distance_km) >= gap)) kept.push(r);
    hidden = inView.length - kept.length;
    return kept.sort((a, b) => a.distance_km - b.distance_km);
  }

  function draw() {
    if (!canvas.isConnected || !canvas.clientWidth) return;
    const dpr = devicePixelRatio || 1,
      g = geometry();
    canvas.width = g.w * dpr;
    canvas.height = g.h * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.font = "12px 'Noto Sans TC', sans-serif";
    ctx.strokeStyle = COLORS.grid;
    ctx.fillStyle = COLORS.muted;
    ctx.lineWidth = 1;
    const ds = niceStep(view.d1 - view.d0, 8);
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let d = Math.ceil(view.d0 / ds) * ds; d <= view.d1; d += ds) {
      ctx.beginPath();
      ctx.moveTo(MARGIN.left, g.y(d));
      ctx.lineTo(g.w - MARGIN.right, g.y(d));
      ctx.stroke();
      ctx.fillText(+d.toFixed(1) + " km", MARGIN.left - 6, g.y(d));
    }
    const ts = niceStep(view.t1 - view.t0, 10);
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    for (let t = Math.ceil(view.t0 / ts) * ts; t <= view.t1; t += ts) {
      ctx.beginPath();
      ctx.moveTo(g.x(t), MARGIN.top);
      ctx.lineTo(g.x(t), g.h - MARGIN.bottom);
      ctx.stroke();
      ctx.fillText(+t.toFixed(1) + " s", g.x(t), g.h - MARGIN.bottom + 6);
    }
    ctx.save();
    ctx.beginPath();
    ctx.rect(MARGIN.left, MARGIN.top, g.w - MARGIN.left - MARGIN.right, g.ph);
    ctx.clip();
    const visible = visibleRows(),
      half = Math.min(40, (1.6 * +gain.value * g.ph) / LANES);
    for (const r of visible) {
      const yc = g.y(r.distance_km),
        on = hover === r,
        v = (a) => yc - Math.max(-1, Math.min(1, (a - r.offset) / r.peak)) * half;
      ctx.strokeStyle = on ? "#ffffff" : hover ? COLORS.dim : COLORS.trace;
      ctx.lineWidth = on ? 1.4 : 0.8;
      ctx.beginPath();
      for (const seg of r.segments) {
        let prev = null;
        for (const [t, lo, hi] of seg) {
          const px = g.x(t - origin),
            mid = v((lo + hi) / 2);
          if (prev !== null && t - prev <= data.bin_s * 2.1) ctx.lineTo(px, mid);
          else ctx.moveTo(px, mid);
          ctx.moveTo(px, v(lo));
          ctx.lineTo(px, v(hi));
          ctx.moveTo(px, mid);
          prev = t;
        }
      }
      ctx.stroke();
      for (const p of r.picks) {
        const px = g.x(p.time - origin);
        ctx.strokeStyle = p.adopted ? COLORS[p.phase] || COLORS.P : COLORS.muted;
        ctx.lineWidth = p.adopted ? 2.5 : 1.2;
        ctx.setLineDash(p.adopted ? [] : [3, 3]);
        ctx.beginPath();
        ctx.moveTo(px, yc - half * 0.9);
        ctx.lineTo(px, yc + half * 0.9);
        ctx.stroke();
        ctx.setLineDash([]);
      }
    }
    ctx.globalAlpha = 0.85;
    for (const phase of ["P", "S"]) {
      ctx.strokeStyle = COLORS[phase];
      ctx.lineWidth = 2;
      ctx.beginPath();
      data.curves[phase].forEach(([d, t], i) => (i ? ctx.lineTo(g.x(t), g.y(d)) : ctx.moveTo(g.x(t), g.y(d))));
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
    ctx.textAlign = "left";
    ctx.textBaseline = "bottom";
    ctx.font = "11px 'Noto Sans TC', sans-serif";
    let last = -1e9;
    for (const r of visible) {
      const yc = g.y(r.distance_km);
      if (r === hover || yc - last >= 14) {
        ctx.fillStyle = r === hover ? "#ffffff" : "#bec8d0";
        ctx.fillText(r.name || r.id, MARGIN.left + 4, yc - 2);
        last = yc;
      }
    }
    if (brush) {
      const [x0, y0, x1, y1] = brush;
      ctx.fillStyle = "#7ab8d622";
      ctx.strokeStyle = COLORS.trace;
      ctx.fillRect(x0, y0, x1 - x0, y1 - y0);
      ctx.strokeRect(x0, y0, x1 - x0, y1 - y0);
    }
    ctx.restore();
    const total = data.rows.length + (data.hidden_beyond_window || 0);
    note.textContent =
      `顯示 ${visible.length} 站` +
      (hidden ? `（${hidden} 站因間距過近暫隱，放大可見）` : "") +
      ` · 共 ${total} 站` +
      (data.hidden_beyond_window ? `，${data.hidden_beyond_window} 站 P 波未進入時間窗` : "") +
      ` · ${data.band_hz[0]}–${data.band_hz[1]} Hz 帶通 · 各站獨立縮放 · 曲線：${data.curve_model}，深度 ${data.depth_km.toFixed(0)} km` +
      " · 定位採用三維模型，拾取與一維曲線相差 1 秒左右屬正常 · 拖曳框選放大，按「還原縮放」回到全景";
  }

  function nearest(py) {
    const g = geometry(),
      d = g.d(py);
    let best = null;
    for (const r of visibleRows())
      if (!best || Math.abs(r.distance_km - d) < Math.abs(best.distance_km - d)) best = r;
    return best && Math.abs(g.y(best.distance_km) - py) < 20 ? best : null;
  }
  function showTip(r, px, py) {
    if (!r) {
      tip.hidden = true;
      return;
    }
    const lines = r.picks.map((p) => {
      const pred = curveAt(data.curves[p.phase] || [], r.distance_km),
        res = pred == null ? null : p.time - origin - pred;
      return node(
        "div",
        {},
        `${p.adopted ? "採用" : "候選"} ${p.phase} ${(p.time - origin).toFixed(2)} s` +
          (res == null ? "" : ` · 與曲線差 ${res >= 0 ? "+" : "−"}${Math.abs(res).toFixed(2)} s`) +
          (p.score != null ? ` · score ${p.score.toFixed(2)}` : ""),
      );
    });
    tip.replaceChildren(
      node("b", {}, r.id),
      node("div", {}, `震央距 ${r.distance_km.toFixed(1)} km · SNR ${r.snr ?? "—"}`),
      ...(lines.length ? lines : [node("div", {}, "無拾取")]),
    );
    tip.hidden = false;
    tip.style.left = Math.max(0, Math.min(px + 14, canvas.clientWidth - tip.offsetWidth - 4)) + "px";
    tip.style.top = py + 14 + "px";
  }

  canvas.addEventListener("pointermove", (e) => {
    if (brush) {
      brush[2] = e.offsetX;
      brush[3] = e.offsetY;
      draw();
      return;
    }
    const r = nearest(e.offsetY);
    if (r !== hover) {
      hover = r;
      draw();
    }
    showTip(r, e.offsetX, e.offsetY);
  });
  canvas.addEventListener("pointerleave", () => {
    if (brush) return;
    hover = null;
    tip.hidden = true;
    draw();
  });
  canvas.addEventListener("pointerdown", (e) => {
    canvas.setPointerCapture(e.pointerId);
    brush = [e.offsetX, e.offsetY, e.offsetX, e.offsetY];
  });
  canvas.addEventListener("pointerup", () => {
    if (!brush) return;
    const [x0, y0, x1, y1] = brush,
      g = geometry();
    brush = null;
    if (Math.abs(x1 - x0) > 10 && Math.abs(y1 - y0) > 10) {
      view = { t0: g.t(Math.min(x0, x1)), t1: g.t(Math.max(x0, x1)), d0: g.d(Math.min(y0, y1)), d1: g.d(Math.max(y0, y1)) };
      reset.disabled = false;
    }
    draw();
  });
  reset.addEventListener("click", () => {
    view = fullView();
    reset.disabled = true;
    draw();
  });
  gain.addEventListener("input", draw);
  adoptedOnly.addEventListener("change", () => {
    view = fullView();
    reset.disabled = true;
    draw();
  });
  const resize = new ResizeObserver(() => draw());
  resize.observe(canvas);

  view = fullView();
  host.replaceChildren(
    node(
      "div",
      { class: "section-controls" },
      node("label", {}, "振幅 ", gain),
      node("label", {}, adoptedOnly, "僅顯示有採用拾取的測站"),
      reset,
    ),
    node("div", { class: "section-wrap" }, canvas, tip),
    note,
  );
  requestAnimationFrame(draw);
  return { destroy: () => resize.disconnect() };
}
