import { $, fmt, time, node, get, magnitude, map, drawWave, waveAmplitude, reviewLabel, depthDetailText, intensityBadge } from "./common.js?v=20261221-depth-mechanism";
import { mountSection } from "./section.js?v=20261216-reset";
import { motionReasons, agreementText, jobLines, mechanismCard, reasonLabel, selectionSummary } from "./mechanisms.js?v=20261221-aqua-fallback";
const id = decodeURIComponent(location.pathname.split("/").pop()),
  base = "/api/earthquakes/" + encodeURIComponent(id);
let event = null,
  end = null,
  lastRevision = 0,
  waveURL = "",
  waveFrame = null,
  waveRequest = 0,
  waveLayout = localStorage.getItem("tighnari-wave-layout") === "section" ? "section" : "rows",
  sectionView = null;
const ROWS_LEGEND = "逐站自動增益 · 速度 µm/s · 實線 P/S 為定位採用 · 虛線 P?/S? 與觸發為候選",
  SECTION_LEGEND = "縱軸為震央距 · 黃線 P、紫線 S 為理論走時 · 實線標記為定位採用 · 虛線為候選 · 滑過測站看拾取與曲線差";
const travelModels = {
  "iasp91-first-arrival-v1": "IASP91 一維模型（初達波）",
  "wu2007-first-arrival-v1": "台灣 Wu et al. (2007) 一維模型（初達波）",
  "tw-ps-h14-3d-v1": "台灣 TW-PS-H14 三維模型（Huang et al., 2014）",
};
const magnitudeReasons = {
  "low-horizontal-SNR": "水平分量訊噪比不足",
  "incomplete-S-window-or-outside-domain": "S 波時窗不完整或超出適用範圍",
  "surface-short-period-excluded": "地表短週期站（寬頻站已足夠）",
  "missing-horizontal-component": "缺少水平分量",
  "co-located-alternative": "同址已有較佳儀器",
  clipped: "波形截波",
  "network-magnitude-outlier": "與測網規模差異過大",
  "distance-outside-30-90-deg": "震央距不在 30°–90°",
  "incomplete-baseline-or-P-window": "基線或 P 波時窗不完整",
  "invalid-broadband-quality-trace": "寬頻波形品質不合格",
  "P-SNR-below-five": "P 波訊噪比低於 5",
  "monotonic-or-unresolved-integral": "位移積分無法判定峰值",
  "nonfinite-magnitude": "規模無法計算",
  "station-identity-unavailable": "測站資訊不足",
  "no-P-pick-near-theory": "理論到時附近無 P 波",
  "fewer-than-three-quality-sites": "合格測站少於 3 站",
  "fewer-than-five-quality-far-stations": "合格遠距測站少於 5 站",
};
// "Shin1993-Taiwan/WA6800-horizontal-RSS" and "Tsuboi-physical-SI/HP0.008Hz" in plain words.
function magnitudeMethod(method) {
  if (!method) return "";
  const ml = /^Shin1993-Taiwan\/WA(\d+)/.exec(method);
  if (ml) return `Shin (1993) 臺灣 ML 公式 · Wood-Anderson 增益 ${ml[1]} · 雙水平分量合成`;
  const mwp = /^Tsuboi.*HP([\d.]+)Hz/.exec(method);
  if (mwp) return `Tsuboi Mwp · ${mwp[1]} Hz 高通`;
  return method;
}
function table(id, rows) {
  $(id).replaceChildren(
    ...rows.map((values) => {
      const tr = node("tr");
      for (const v of values) tr.append(node("td", {}, String(v ?? "—")));
      return tr;
    }),
  );
}
function depthChart() {
  const canvas = $("depth-chart"),
    w = canvas.clientWidth || 600,
    h = 190,
    dpr = devicePixelRatio || 1;
  canvas.width = w * dpr;
  canvas.height = h * dpr;
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  const data = event.depth_profile || [];
  if (!data.length) {
    ctx.fillStyle = "#8fa5a5";
    ctx.fillText("沒有深度診斷資料", 20, 50);
    return;
  }
  const maxX = Math.max(...data.map((p) => p.depth_km)),
    maxY = Math.max(0.5, ...data.map((p) => p.rms_s));
  ctx.strokeStyle = "#294047";
  for (let i = 0; i < 5; i++) {
    const y = 20 + i * 32;
    ctx.beginPath();
    ctx.moveTo(40, y);
    ctx.lineTo(w - 20, y);
    ctx.stroke();
  }
  ctx.strokeStyle = "#8edbc3";
  ctx.lineWidth = 2;
  ctx.beginPath();
  data.forEach((p, i) => {
    const x = 40 + (p.depth_km / maxX) * (w - 65),
      y = 155 - (p.rms_s / maxY) * 130;
    i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
  });
  ctx.stroke();
  ctx.fillStyle = "#8fa5a5";
  ctx.font = "14px sans-serif";
  ctx.fillText("0 km", 35, 177);
  ctx.fillText(maxX + " km", w - 55, 177);
  ctx.fillText("RMS s", 5, 12);
}
async function waves() {
  if (!event) return;
  const request = ++waveRequest;
  try {
    const section = waveLayout === "section";
    $("layout-rows").setAttribute("aria-pressed", String(!section));
    $("layout-section").setAttribute("aria-pressed", String(section));
    $("wave-legend").textContent = section ? SECTION_LEGEND : ROWS_LEGEND;
    const url = `/api/waveforms?event_id=${encodeURIComponent(id)}&include_candidates=${$("show-candidates").checked}&seconds=${$("window").value}${end !== null ? "&end=" + end : ""}&revision=${event.revision}${section ? "&layout=section&bins=1200" : ""}`;
    // The section redraws itself on resize; remounting would drop the user's zoom.
    if (section && sectionView && url === waveURL) return;
    const data = url === waveURL && waveFrame ? waveFrame : await get(url);
    if (request !== waveRequest) return;
    waveURL = url;
    waveFrame = data;
    const archived = data.storage === "image";
    for (const control of ["window", "show-candidates", "earlier", "later", "reset"])
      $(control).disabled = archived;
    // Archives made before record sections existed have only the per-station image.
    $("layout-section").disabled = archived && !data.section_image_url;
    sectionView?.destroy();
    sectionView = null;
    if (archived) {
      const sectionImage = section && data.section_image_url;
      $("layout-rows").setAttribute("aria-pressed", String(!sectionImage));
      $("layout-section").setAttribute("aria-pressed", String(Boolean(sectionImage)));
      $("wave-legend").textContent = sectionImage ? SECTION_LEGEND.replace(" · 滑過測站看拾取與曲線差", "") : ROWS_LEGEND;
      const src = sectionImage ? data.section_image_url : data.image_url;
      $("detail-waves").replaceChildren(
        node(
          "p",
          { class: "wave-note" },
          sectionImage
            ? `此地震已超過 24 小時，震央距剖面封存為圖片（1–10 Hz 帶通，${data.section_stations.length} 站）；此修訂不再提供原始數值與互動時間窗。`
            : `此地震已超過 24 小時，波形封存為圖片，保留最佳 ${data.stations.length} 站；此修訂不再提供原始數值與互動時間窗。` +
                (section ? "此修訂封存時尚未產生震央距剖面。" : ""),
        ),
        node("img", { src, alt: sectionImage ? "事件震央距剖面封存圖" : "事件最佳測站波形封存圖", class: "report-image", loading: "lazy" }),
        node("a", { href: src, download: `${id}-r${event.revision}-waveform${sectionImage ? "-section" : ""}.${data.image_format || "png"}`, class: "quiet" }, sectionImage ? "下載剖面圖片" : "下載波形圖片"),
      );
      $("wave-time").textContent = time(data.start) + " — " + time(data.end) + " UTC+8 · 圖片封存";
      return;
    }
    if (data.layout === "section") {
      if (data.rows.length) sectionView = mountSection($("detail-waves"), data);
      else $("detail-waves").replaceChildren(node("p", { class: "empty" }, "此修訂沒有可繪製剖面的波形。"));
      $("wave-time").textContent = time(data.start) + " — " + time(data.end) + " UTC+8";
      return;
    }
    $("detail-waves").replaceChildren(
      ...data.rows.map((row) => {
        const div = node("div", { class: "wave-row" }),
          canvas = node("canvas", { "aria-label": row.id + " 波形" }),
          label = node("span", { class: "wave-label" }, row.id + " · Z · µm/s");
        div.append(canvas, label);
        requestAnimationFrame(() => {
          const amp = drawWave(canvas, row, data);
          label.textContent = row.id + " · Z · ±" + waveAmplitude(amp) + " µm/s";
        });
        return div;
      }),
    );
    if (!data.rows.length)
      $("detail-waves").append(
        node("p", { class: "empty" }, "此修訂沒有保存的波形資料。"),
      );
    $("wave-time").textContent =
      time(data.start) + " — " + time(data.end) + " UTC+8";
  } catch (e) {
    if (request !== waveRequest) return;
    $("detail-waves").replaceChildren(
      node("p", { class: "empty" }, "波形讀取失敗：" + e.message),
    );
  }
}
let revisionHistory = null;
// The history is independent of the shown revision, so it is requested alongside the
// event instead of after the waveforms, and reused when another revision is selected.
async function showRevisions(request) {
  let revisions;
  try {
    revisions = await request;
  } catch (e) {
    if (request === revisionHistory) {
      revisionHistory = null;
      table("revision-rows", [["修訂歷程讀取失敗：" + e.message]]);
    }
    return;
  }
  if (request !== revisionHistory) return;
  const selected = $("revision").value;
  $("revision").replaceChildren(
    node("option", { value: "" }, "最新修訂"),
    ...revisions.map((r) =>
      node("option", { value: r.revision }, "第 " + r.revision + " 次"),
    ),
  );
  $("revision").value = selected;
  table(
    "revision-rows",
    revisions.map((r) => [
      r.revision,
      time(r.saved_at),
      fmt(r.lat, 4),
      fmt(r.lon, 4),
      depthDetailText(r),
      fmt(magnitude(r), 2),
      fmt(r.rms_s, 3),
    ]),
  );
}
async function load(refreshHistory = true) {
  try {
    const rev = $("revision").value;
    if (refreshHistory || !revisionHistory) revisionHistory = get(base + "/revisions");
    const history = revisionHistory;
    history.catch(() => {});
    event = await get(base + (rev ? "?revision=" + rev : ""));
    lastRevision = event.revision;
    const review = event.review || {};
    const reviewText = [review.error ? "此事件已標記為錯誤事件。" : reviewLabel(event),
      review.magnitude_override != null ? "ML 已由管理員手動修訂。" : "", review.comment || ""].filter(Boolean).join("\n");
    $("review-notice").textContent = reviewText;
    $("review-notice").hidden = !reviewText;
    const landslide = event.source_type?.label === "possible_landslide";
    $("source-type-notice").textContent = landslide
      ? "自動判斷為疑似山崩：訊號緩慢增強、以低頻為主、能量集中在推估位置附近，不像一般斷層地震。" +
        "位置、深度與規模仍以地震方法計算，僅供參考。"
      : "";
    $("source-type-notice").hidden = !landslide;
    const overlap = event.flags?.overlap;
    const overlapOthers = (overlap?.others || [])
      .map((o) => `${time(o.origin)} ML ${fmt(o.magnitude, 1)}`).join("、");
    $("overlap-notice").textContent = overlap?.flagged
      ? `規模可能受其他地震影響：${overlap.stations_used} 個規模測站中有 ${overlap.stations_affected} 站，` +
        `量測時段內有另一地震（${overlapOthers}）的震波，ML 可能偏大。`
      : "";
    $("overlap-notice").hidden = !overlap?.flagged;
    const cwa = event.cwa_report;
    $("cwa-notice").replaceChildren();
    if (cwa) {
      const parts = [
        cwa.number ? `第 ${cwa.number} 號` : "",
        `規模 ${fmt(cwa.magnitude, 1)}`,
        `深度 ${fmt(cwa.depth_km, 1)} km`,
        cwa.place,
      ].filter(Boolean);
      $("cwa-notice").append(
        `已自動匹配 CWA 報告（${cwa.dataset_name}）：${parts.join("、")}。` +
          `與本事件時間差 ${fmt(cwa.dt_s, 1)} 秒、震央相距 ${fmt(cwa.distance_km, 1)} km。`,
      );
      if (cwa.url?.startsWith("https://scweb.cwa.gov.tw/")) {
        const link = document.createElement("a");
        link.href = cwa.url;
        link.target = "_blank";
        link.rel = "noopener";
        link.textContent = "CWA 報告頁";
        $("cwa-notice").append(" ", link);
      }
      const dyfi = cwa.dyfi;
      if (dyfi) {
        const grade = dyfi.max_grade ? `，最大 ${dyfi.max_grade} 級` : "";
        $("cwa-notice").append(
          document.createElement("br"),
          `TWERG DYFI：${dyfi.total} 筆回報（有感 ${dyfi.felt}）、${dyfi.towns} 鄉鎮${grade}。`,
        );
        if (dyfi.url?.startsWith("https://www.twerg.org/")) {
          const link = document.createElement("a");
          link.href = dyfi.url;
          link.target = "_blank";
          link.rel = "noopener";
          link.textContent = "TWERG 體感回報";
          $("cwa-notice").append(" ", link);
        }
      }
    }
    $("cwa-notice").hidden = !cwa;
    const compact = Boolean(event.summary_only);
    for (const selector of ["#phases", "#magnitudes", "#waveforms", "#revisions", "#depth-chart", "#depth-note", "#depth-diagnostics-title", ".map-view-control"])
      document.querySelector(selector).hidden = compact;
    $("report").hidden = compact; $("summary-map").hidden = !compact; $("download-image").hidden = compact;
    if (compact) {
      $("support-section").hidden = true;
      $("mechanism-section").hidden = true;
      $("regional-cmt-section").hidden = true;
      hideResearch();
      $("title").textContent = event.place || "推估震央";
      $("subtitle").textContent = time(event.origin) + " UTC+8 · 地震記錄摘要";
      $("notice").textContent = "此地震已逾 30 天，僅保留摘要；相位、波形、圖片與修訂歷程已移除。";
      $("download-json").href = base + "/download";
      const fields = [["發震時間", time(event.origin) + " UTC+8"], ["震央位置", event.place || "推估震央"], ["經緯度", `${fmt(event.lat, 4)}°N / ${fmt(event.lon, 4)}°E`]];
      if (Number.isFinite(event.magnitude)) fields.push([event.magnitude_type || "規模", fmt(event.magnitude)]);
      fields.push(["深度", depthDetailText(event)]);
      fields.push(["品質", event.quality_grade || "未分級"]);
      if (Number.isFinite(event.count)) fields.push(["定位資料", `${event.count} 站 / ${event.phase_count || 0} 相位`]);
      if (Number.isFinite(event.rms_s)) fields.push(["RMS / 方位缺口", `${fmt(event.rms_s, 3)} s / ${fmt(event.gap_deg, 0)}°`]);
      const others = (event.magnitudes || []).filter((m) => Number.isFinite(m.value) && m.type !== event.magnitude_type);
      if (others.length) fields.push(["其他規模", others.map((m) => `${m.type} ${fmt(m.value)}`).join("、")]);
      const sources = event.data_sources;
      if (sources?.providers?.length || sources?.networks?.length)
        fields.push(["資料來源", [...(sources.providers || []), ...(sources.networks?.length ? ["測網 " + sources.networks.join("、")] : [])].join(" · ")]);
      $("parameters").replaceChildren(...fields.flatMap(([key,value]) => [node("dt", {}, key), node("dd", {}, value)]));
      $("connection").textContent = "摘要已載入";
      refreshTabs();
      void loadIntensity();
      await map($("summary-map"), event);
      return;
    }
    void showRevisions(history);
    $("title").textContent = event.place || "推估震央";
    $("subtitle").textContent =
      time(event.origin) +
      " UTC+8 · " +
      (event.mode === "historical" ? "歷史驗證" : "自動觀測") +
      " · 第 " +
      event.revision +
      " 次修訂";
    // Depth reasons already appear beside the depth itself.
    const qualityReasons = (event.quality_reasons || []).filter((value) => !value.includes("深度"));
    $("notice").textContent =
      (event.mode === "historical"
        ? "歷史波形驗證，非即時通報。"
        : event.review?.status === "confirmed" ? "已人工確認。" : "自動定位，未經人工覆核。") +
      `品質等級 ${event.quality_grade || "D"}（非機率）` +
      (qualityReasons.length ? "：" + qualityReasons.join("、") : "") + "。";
    updateMapView();
    $("download-json").href = base + "/download?revision=" + event.revision;
    const fields = [
      ["發震時間", time(event.origin) + " UTC+8"],
      ["震央", `${fmt(event.lat, 4)}°N / ${fmt(event.lon, 4)}°E`],
      [
        "深度",
        depthDetailText(event),
      ],
      ["品質等級", event.quality_grade || "D"],
      ...(landslide ? [["事件類型", "疑似山崩（自動判斷）"]] : []),
      ...(cwa ? [["CWA 報告", `已自動匹配 CWA 報告 · 規模 ${fmt(cwa.magnitude, 1)} · 深度 ${fmt(cwa.depth_km, 1)} km`]] : []),
      ["定位資料", `${event.count} 站 / ${event.phase_count || 0} 相位`],
      [
        "RMS / 方位缺口",
        `${fmt(event.rms_s, 3)} s / ${fmt(event.gap_deg, 0)}°`,
      ],
      ["走時模型", travelModels[event.travel_model] || event.travel_model || "—"],
      ...(event.enrichment ? [
        ["震後補強", event.enrichment.source],
        ["補強更新時間", time(event.enrichment.updated_at) + " UTC+8"],
        ["採用補強站", event.enrichment.adopted_stations.join("、")],
      ] : []),
    ];
    if (event.near_solution) fields.push([
      "近站獨立定位", `${event.near_solution.count} 站 / ${event.near_solution.phase_count} 相位 · ${event.near_solution.status === "located" ? "通過" : "未通過"}`,
    ]);
    const decisions = event.support_decisions || [];
    const reasons = {
      "near-solution-not-qualified": "近站尚未通過定位門檻",
      "beyond-support-distance-corroboration-only": "超過 600 km，僅供佐證",
      "low-support-phase-score": "候選分數不足",
      "support-S-without-matching-P": "S 波缺少同站 P 波佐證",
      "inconsistent-support-SP-interval": "P／S 到時間隔不符",
      "support-fit-degraded-near-solution": "加入後近站品質退步或解偏移",
      "support-outlier": "反演未採用",
      "support-candidate": "輔助定位，半權重",
    };
    $("support-section").hidden = !decisions.length;
    table("support-rows", decisions.map(d => [d.id, d.phase, fmt(d.distance_km),
      d.accepted ? "採用" : "未採用", reasons[d.reason] || d.reason]));
    for (const m of event.magnitudes || [])
      fields.push([
        m.type,
        [Number.isFinite(m.value) ? fmt(m.value, 2) : "—", `${m.count ?? 0} 站`,
          magnitudeMethod(m.method) || magnitudeReasons[m.reason] || m.reason].filter(Boolean).join(" · "),
      ]);
    $("parameters").replaceChildren(
      ...fields.flatMap(([k, v]) => [node("dt", {}, k), node("dd", {}, v)]),
    );
    table(
      "phase-rows",
      (event.residuals || []).map((p) => [
        p.id,
        p.phase,
        time(p.observed ?? p.time),
        fmt(p.residual_s, 3),
        fmt(p.score, 3),
        p.used ? "採用" : "拒收",
      ]),
    );
    const accepted = (m, s) =>
      m.short_period_policy === "fallback" && (s.id || "").endsWith(".EH")
        ? "採用（地表短週期補位）"
        : "採用";
    table(
      "mag-rows",
      (event.magnitudes || []).flatMap((m) =>
        (m.stations || []).map((s) => [
          m.type,
          s.id || s.network + "." + s.station,
          fmt(s.magnitude, 2),
          s.distance_deg
            ? fmt(s.distance_deg) + "°"
            : fmt(s.distance_km) + " km",
          fmt(s.snr, 1),
          s.accepted ? accepted(m, s) : magnitudeReasons[s.reason] || s.reason || "拒收",
        ]),
      ),
    );
    $("depth-note").textContent =
      "可接受深度 " + (event.depth_range_km || []).map((v) => fmt(v)).join("–") +
      " km（到時 RMS 不超過最小值 0.3 s）";
    const fm = event.focal_mechanism;
    const preferredMechanism = event.preferred_mechanism;
    $("first-motion-role").textContent = preferredMechanism === "first_motion" ? "主圖代表解" : "";
    $("mechanism-section").hidden = !fm;
    if (fm) {
      const fmReasons = fm.reasons || [];
      $("mechanism-note").textContent =
        "P 波初動自動判讀，未經人工覆核。" + (fmReasons.length ? fmReasons.join("、") + "。" : "");
      if (!preferredMechanism && !event.mechanism_conflict) {
        $("mechanism-note").textContent += "定位圖暫無代表機制：初動解未達品質門檻，" +
          (event.regional_cmt?.status === "ambiguous" ? "區域 CMT 有多組候選。" : "亦無已核准的區域 CMT。");
      }
      if (event.mechanism_conflict) {
        const angle = event.mechanism_conflict.kagan_deg;
        const misfit = event.mechanism_conflict.polarity_misfit;
        $("mechanism-note").textContent += "初動與區域 CMT 不一致，定位圖暫無代表機制。" +
          (angle == null ? "" : " Kagan 角 " + fmt(angle, 0) + "°。") +
          (misfit == null ? "" : " CMT 預測初動不符 " + fmt(misfit * 100, 0) + "%（" +
            event.mechanism_conflict.polarity_count + " 站）。");
      }
      const regional = fm.regional_comparison;
      if (regional && fm.status !== "stale") {
        const joint = regional.joint;
        const plane = joint.plane ? joint.plane.join("° / ") + "°（研究候選）" : "觀測不足";
        const note = $("mechanism-note").textContent;
        $("mechanism-note").textContent += (/[。．.]$/.test(note) ? "" : "。") + "臺灣一維模型射線比較：初動 " +
          regional.polarity.station_count + " 站" +
          (regional.polarity.plane ? "（" + [regional.polarity.plane.strike, regional.polarity.plane.dip, regional.polarity.plane.rake].join("° / ") + "°）" : "") +
          "，合格 S/P " + joint.ratio_count +
          " 站，聯合解 " + plane + (joint.plane ? "，初動不符 " + Math.round(joint.polarity_misfit * 100) + "%" : "");
      }
    }
    const cmt = event.regional_cmt;
    $("regional-cmt-role").textContent = preferredMechanism === "regional_cmt" ? "主圖代表解" : "";
    const candidates = $("regional-cmt-candidates");
    const competing = cmt?.status === "ambiguous" ? cmt.solutions || [] : [];
    const comparison = $("regional-cmt-comparison");
    const revisionLabel = String(event.revision);
    if (comparison.dataset.revision !== revisionLabel) {
      comparison.open = false;
      comparison.dataset.revision = revisionLabel;
    }
    comparison.hidden = !competing.length;
    $("regional-cmt-comparison-label").textContent = `比較 ${competing.length} 組候選機制`;
    candidates.replaceChildren();
    const cmtImage = base + "/regional-cmt-image?revision=" + event.revision;
    const strategies = { balanced: "方位均衡", high_snr: "高訊噪比", nearby: "近站" };
    for (const solution of competing) {
      const figure = document.createElement("figure");
      const ball = document.createElement("img");
      ball.src = cmtImage + "&candidate=" + encodeURIComponent(solution.id);
      ball.alt = "候選區域矩張量海灘球";
      ball.width = ball.height = 130;
      ball.loading = "lazy";
      const description = document.createElement("figcaption");
      const strategy = strategies[solution.strategy] || solution.strategy;
      description.textContent = `${strategy} · ${solution.model} · Mw ${fmt(solution.mw, 2)} · ${fmt(solution.centroid_depth_km, 0)} km · 共同留站 VR ${fmt(solution.validation_vr_pct, 0)}%`;
      figure.append(ball, description);
      candidates.append(figure);
    }
    $("regional-cmt-section").hidden = !cmt;
    $("regional-cmt-solution").hidden = cmt?.status !== "experimental";
    if (cmt) {
      const labels = {
        too_few_stations: "合格寬頻站不足", azimuth_gap: "方位缺口過大",
        rank_deficient: "資料無法約束矩張量", unresolved_dc: "雙力偶方向無法約束",
        waveform_fit: "波形擬合不足", holdout_fit: "留一站預測未達標",
        unstable_mechanism: "機制方向不穩定", unresolved_centroid: "矩心深度或延遲尚未約束",
        sensitivity_model_missing: "缺少速度模型敏感度驗證",
        inputs_updated: "定位或波形已更新，等待重新評估",
        calculation_failed: "機制試算暫不可用",
        too_few_validation_stations: "共同留站比較所需的寬頻站不足",
        validation_geometry: "測站幾何不足以保留獨立驗證站",
        no_validated_candidate: "候選解未通過共同留站及機制品質門檻",
        competing_mechanisms: "多組機制對共同留站的預測相近",
      };
      $("regional-cmt-note").textContent = cmt.status === "experimental"
        ? `${cmt.station_count} 站 · VR ${fmt(cmt.vr_pct, 0)}% · 留一站 VR ${fmt(cmt.holdout_vr_pct, 0)}% · Kagan 角 P90 ${fmt(cmt.kagan_p90_deg, 0)}°` +
          (cmt.first_motion_check?.misfit == null ? "" :
            ` · 預測初動不符 ${fmt(cmt.first_motion_check.misfit * 100, 0)}%（${cmt.first_motion_check.count} 站）`)
        : (cmt.reasons || []).map((reason) => labels[reason] || reason).join("、");
      if (cmt.status === "experimental") {
        $("regional-cmt-ball").src = cmtImage;
        const depthRange = cmt.centroid_depth_range_km.map((value) => fmt(value, 0)).join("–");
        $("regional-cmt-source").textContent =
          `CMT Mw ${fmt(cmt.mw, 2)} · 矩心深度 ${fmt(cmt.centroid_depth_km, 0)} km（擾動範圍 ${depthRange} km${cmt.centroid_depth_resolved === false ? "，深度未約束" : ""}） · 矩心延遲 ${fmt(cmt.centroid_delay_s, 0)} 秒` +
          (cmt.validation_vr_pct == null || cmt.validation_method === "leave_one_station_out"
            ? "" : ` · 共同留站 VR ${fmt(cmt.validation_vr_pct, 0)}%`);
        $("regional-cmt-planes").textContent = "最佳雙力偶節面（走向／傾角／滑移角） " +
          cmt.nodal_planes.map((plane) => plane.map((angle) => fmt(angle, 0) + "°").join("／")).join(" · ");
        table("regional-cmt-stations", (cmt.fit_stations || []).map((site) =>
          [site.id, fmt(site.distance_km, 0), fmt(site.snr, 1), fmt(site.holdout_vr_pct, 0)],
        ));
      }
    }
    const gdms = fm?.gdms_diagnostics;
    $("gdms-polarity-details").hidden = !gdms || fm.status === "stale";
    if (gdms && fm.status !== "stale") {
      const labels = {
        used: "採用", conflicting_polarities: "同站極性衝突", not_independent: "未通過獨立站篩選", waveform_quality: "波形品質",
        measurement_rejected: "未通過判讀", geometry_rejected: "未通過走時檢查", no_waveform: "無波形",
      };
      $("gdms-polarity-summary").textContent =
        "GDMS 逐站初動診斷 · " + gdms.stations + " 站，採用 " +
        (gdms.dispositions.used || 0) + " 站";
      table("gdms-polarity-rows", (fm.refinement_diagnostics || [])
        .filter((row) => row.provider === "gdms")
        .map((row) => {
          const evidence = row.probabilistic;
          const p = evidence?.polarity_probabilities;
          const offset = (t) => Number.isFinite(t) && Number.isFinite(row.predicted_time)
            ? fmt(t - row.predicted_time, 3) : "—";
          const sign = row.disposition === "used" ? (row.polarity > 0 ? " ↑" : " ↓") : "";
          return [row.id, offset(row.original_time), offset(evidence?.refined_time ?? row.refined_time),
            p ? [p.up, p.down, p.unresolved].map((v) => Math.round(100 * v) + "%").join(" / ") : "—",
            (labels[row.disposition] || row.disposition) + sign, (row.reasons || []).map((reason) => motionReasons[reason] || reason).join(" · ")];
        }));
    }
    depthChart();
    refreshTabs();
    void loadIntensity();
    void loadResearch();
    await waves();
    $("connection").textContent = "資料已載入";
  } catch (e) {
    $("connection").textContent = "讀取失敗";
    $("notice").textContent = "無法取得事件資料：" + e.message;
  }
}
let researchKey = "",
  researchRequest = null,
  researchPick = "";
// Refresh both images even when a method keeps its ID but its result changes.
function setResearchPick(pick) {
  if (pick === researchPick) return;
  researchPick = pick;
  updateMapView();
}
function hideResearch() {
  $("research-section").hidden = true;
  refreshTabs();
  researchKey = "";
  if (!$("revision").value) setResearchPick("");
}
// No candidate passed: say so once, with the reasons most methods share.
function unresolvedVerdict(data, rows) {
  const counts = new Map();
  for (const row of rows) for (const code of new Set(row.reasons || [])) counts.set(code, (counts.get(code) || 0) + 1);
  const common = [...counts].filter(([, n]) => n * 2 >= rows.length).map(([code]) => reasonLabel(code)).slice(0, 3);
  const running = Object.values(data.jobs || {}).some((job) => ["running", "waiting"].includes(job.status));
  return "本事件的機制尚未能可靠決定" + (common.length ? "：" + common.join("、") : "") + "。" +
    (running ? "仍有方法在計算中。" : "");
}
// Automatic mechanism research of the latest revision, refreshed while the page is open.
async function loadResearch() {
  if (!event || event.summary_only || $("revision").value) return hideResearch();
  if (researchRequest || document.hidden) return;
  researchRequest = fetch(base + "/mechanisms", { cache: "no-store" });
  let data = null;
  try {
    const response = await researchRequest;
    if (response.ok) data = await response.json();
  } catch {
    data = undefined;
  } finally {
    researchRequest = null;
  }
  if (data === undefined) return; // Keep the last result through a network error.
  if (!data || !data.candidates?.length || data.revision !== event.revision) return hideResearch();
  $("research-section").hidden = false;
  refreshTabs();
  setResearchPick(data.mechanism_image_tag || data.selection.representative || "");
  const key = JSON.stringify(data);
  if (key === researchKey) return;
  researchKey = key;
  $("research-state").textContent = selectionSummary(data);
  const imageBase = base + "/mechanisms/";
  const representative = data.selection.representative;
  // The server marks what passed; failed candidates arrive without a tensor (no ball).
  const current = data.candidates.filter((row) => !row.previous_location);
  const previous = data.candidates.filter((row) => row.previous_location);
  const primary = current
    .filter((row) => row.passed)
    .sort((a, b) => (b.id === representative) - (a.id === representative));
  const others = current.filter((row) => !row.passed);
  const card = (row) => {
    const element = mechanismCard(row, imageBase, data.selection);
    if (row.id === representative) element.classList.add("representative");
    if (row.id === event.preferred_mechanism)
      element.append(node("strong", {}, "主圖代表解 " + (event.mechanism_grade || "")));
    return element;
  };
  const agreement = agreementText(data.agreement);
  $("research-primary").replaceChildren(
    ...(primary.length
      ? primary.map(card)
      : [node("p", { class: "research-verdict" }, previous.length
        ? "定位已更新，機制重算中。"
        : unresolvedVerdict(data, others))]),
    ...(agreement ? [node("p", { class: "muted" }, agreement)] : []),
    ...(previous.length
      ? [node("p", { class: "muted" }, `依前次定位的結果（${previous.length}），僅供參考`), ...previous.map(card)]
      : []),
  );
  $("research-more").hidden = !others.length;
  $("research-more-label").textContent = `研究診斷：未通過的候選（${others.length}）`;
  $("research-others").replaceChildren(...others.map(card));
  $("research-jobs").replaceChildren(...jobLines(data));
}
setInterval(loadResearch, 60000);
document.addEventListener("visibilitychange", () => void loadResearch());
$("revision").onchange = () => load(false);
$("window").onchange = waves;
$("show-candidates").onchange = waves;
$("earlier").onclick = () => {
  end = (end ?? event.origin + 100) - Number($("window").value) / 2;
  waves();
};
$("later").onclick = () => {
  end = (end ?? event.origin + 100) + Number($("window").value) / 2;
  waves();
};
$("reset").onclick = () => {
  end = null;
  waves();
};
for (const layout of ["rows", "section"])
  $("layout-" + layout).onclick = () => {
    if (waveLayout === layout) return;
    waveLayout = layout;
    localStorage.setItem("tighnari-wave-layout", layout);
    waves();
  };
window.addEventListener("resize", () => {
  if (event?.summary_only) { map($("summary-map"), event).catch(() => {}); return; }
  if (event) {
    depthChart();
    waves();
  }
});
const stream = new EventSource("/api/stream?event_id=" + encodeURIComponent(id));
stream.onmessage = (m) => {
  try {
    const r = JSON.parse(m.data);
    if (r.id === id && r.revision === null) {
      $("notice").textContent = "此事件已移除或無法公開存取。";
      $("report").hidden = true; $("download-image").hidden = true; $("download-json").hidden = true;
      return;
    }
    if (r.summary_only && !event?.summary_only) { $("revision").value = ""; load(); return; }
    if ($("revision").value) return;
    if (r.id === id && r.revision && r.revision !== lastRevision) load();
  } catch {}
};
stream.onerror = () => {
  $("connection").textContent = "連線中斷 · 保留最後結果";
};
load();

function updateMapView() {
  if (!event) return;
  const url = base + "/image?revision=" + event.revision + "&view=" + $("map-view").value +
    (researchPick && !$("revision").value ? "&research=" + encodeURIComponent(researchPick) : "");
  if (event.focal_mechanism) {
    const image = base + "/mechanism-image?revision=" + event.revision + "&v=6&research=" +
      encodeURIComponent($("revision").value ? "" : researchPick);
    if ($("mechanism-report").getAttribute("src") !== image) $("mechanism-report").src = image;
  }
  $("report").src = url;
  $("download-image").href = url;
  // The social card is always PNG; the report keeps the server's own filename.
  if ($("map-view").value === "social") $("download-image").download = `${id}-social.png`;
  else $("download-image").removeAttribute("download");
}
$("map-view").addEventListener("change", updateMapView);

// ---- In-page tabs ----
const tabs = [...document.querySelectorAll(".detail-tabs [data-tab]")];
// Old section anchors still open the tab that now holds the section.
const anchorTabs = {
  location: "location", intensity: "intensity", mechanism: "mechanism",
  waveforms: "waveforms", stations: "stations", phases: "phases",
  revisions: "phases", magnitudes: "stations", "support-section": "stations",
  "regional-cmt-section": "mechanism", "research-section": "mechanism",
};
let activeTab = "location",
  wantedTab = anchorTabs[location.hash.slice(1)] || "location";
function panelOf(name) {
  return document.querySelector(`[data-panel="${name}"]`);
}
function tabAvailable(name) {
  return [...panelOf(name).children].some((child) => !child.hidden);
}
function selectTab(name, remember = true) {
  if (!tabAvailable(name)) name = "location";
  activeTab = name;
  for (const tab of tabs) {
    const selected = tab.dataset.tab === name;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    panelOf(tab.dataset.tab).hidden = !selected;
  }
  if (remember) history.replaceState(null, "", name === "location" ? location.pathname + location.search : "#" + name);
  // Canvases measure their width when drawn, so redraw what just became visible.
  if (!event) return;
  if (name === "waveforms" && !event.summary_only) waves();
  if (name === "location" && !event.summary_only) depthChart();
}
function refreshTabs() {
  for (const tab of tabs) tab.hidden = tab.dataset.tab !== "location" && !tabAvailable(tab.dataset.tab);
  // A linked tab may become available later (the intensity record arrives after load).
  if (wantedTab && tabAvailable(wantedTab)) {
    const name = wantedTab;
    wantedTab = null;
    selectTab(name, false);
  } else if (!tabAvailable(activeTab)) selectTab("location", false);
}
for (const tab of tabs) {
  tab.addEventListener("click", () => {
    wantedTab = null;
    selectTab(tab.dataset.tab);
  });
  tab.addEventListener("keydown", (e) => {
    if (!["ArrowLeft", "ArrowRight"].includes(e.key)) return;
    const visible = tabs.filter((t) => !t.hidden);
    const next = visible[(visible.indexOf(tab) + (e.key === "ArrowRight" ? 1 : visible.length - 1)) % visible.length];
    wantedTab = null;
    selectTab(next.dataset.tab);
    next.focus();
  });
}
selectTab("location", false);

// ---- P-Alert station intensity ----
const intensityReasons = {
  below_level_1: "未達 1 級",
  not_above_background: "未明顯高於事件前背景",
  no_neighbor_confirmation: "20 km 內鄰站未同時有感",
  isolated_below_level_2: "附近無鄰站且未達 2 級",
  quieter_nearer_stations: "較靠近震央的測站大多更弱，不符距離衰減",
  overlapped_by_later_event: "下一個地震的 P 波先到，無法分離",
  overlapped_by_earlier_event: "前一個地震仍在搖晃，無法分離",
};
// One sentence naming the events of a sequence that were cut out of this record.
function sequenceNote(record) {
  const events = record.overlapping_events || [];
  if (!events.length) return "";
  const names = events.map((e) => {
    const mag = Number.isFinite(e.magnitude) ? ` ML ${fmt(e.magnitude, 1)}` : "";
    const label = `${e.relation === "later" ? "其後" : "其前"} ${time(e.origin)}${mag}`;
    return e.id ? `<a href="/events/${encodeURIComponent(e.id)}#intensity">${label}</a>` : label;
  });
  const parts = [];
  if (record.truncated_count) parts.push(`${record.truncated_count} 站於下一個地震 P 波到達前截斷`);
  if (record.overlapped_count) parts.push(`${record.overlapped_count} 站與相鄰地震重疊而不計入`);
  return `與相鄰地震時間重疊（${names.join("、")}），已分開擷取` + (parts.length ? "：" + parts.join("，") : "") + "。";
}
// Computation time plus the last manual station exclusion: either changes the record.
function recordEdition(record) {
  if (!record) return null;
  const manual = record.manual_exclusions?.updated_at;
  return manual ? `${record.computed_at}-${manual}` : String(record.computed_at);
}
let intensityRecord = null,
  intensityKey = "",
  intensityPoll = null;
function cell(content) {
  const td = node("td");
  td.append(content ?? "—");
  return td;
}
function intensityRows() {
  const record = intensityRecord;
  if (!record) return;
  const rows = [...record.stations, ...($("intensity-show-quiet").checked ? record.quiet_stations || [] : [])];
  $("intensity-station-rows").replaceChildren(...rows.map((s) => {
    const tr = node("tr", s.reason ? { class: "quiet" } : {});
    tr.append(
      cell(s.reason ? s.intensity : intensityBadge(s.intensity_index, s.intensity)),
      cell(fmt(s.pga_gal, 2)),
      cell(s.id),
      cell(s.name),
      cell([s.county, s.town].filter(Boolean).join("") || "—"),
      cell(fmt(s.distance_km, 1)),
      cell(time(s.peak_time)),
      cell(fmt(s.background_gal, 2)),
      cell(s.floor == null ? "—" : String(s.floor)),
      cell(s.reason ? intensityReasons[s.reason] || s.reason : s.truncated ? "有感（已截斷）" : "有感"),
    );
    return tr;
  }));
}
function showIntensity(record) {
  intensityRecord = record;
  const has = Boolean(record);
  $("intensity-section").hidden = !has;
  $("intensity-county-section").hidden = !has;
  $("intensity-station-section").hidden = !has;
  refreshTabs();
  if (!has) return;
  const key = JSON.stringify([recordEdition(record), event?.revision]);
  if (key === intensityKey) return;
  intensityKey = key;
  updateIntensityView();
  $("download-intensity-json").href = base + "/intensity";
  $("download-intensity-json").download = `${id}-intensity.json`;
  const basedOn = record.revision && record.revision !== event.revision ? `（依第 ${record.revision} 次修訂的定位擷取）` : "";
  $("intensity-note").textContent =
    "此處仍以 PGA 換算，並非 CWA 2020 分級門檻，僅供參考。" + basedOn +
    (record.manual_exclusions?.count ? `已人工排除 ${record.manual_exclusions.count} 站。` : "");
  const sequence = sequenceNote(record);
  $("intensity-sequence").hidden = !sequence;
  $("intensity-sequence").innerHTML = sequence;
  const top = record.max_station || {};
  const fields = [
    ["最大震度", intensityBadge(record.max_intensity_index, record.max_intensity)],
    ["最大 PGA", fmt(record.max_pga_gal, 2) + " gal"],
    ["最大震度測站", `${top.name || top.id || "—"}（${top.id || ""}${top.county ? " · " + top.county + (top.town || "") : ""}）`],
    ["有感測站", `${record.felt_count} 站 · 共 ${record.station_count} 站有資料`],
    ["最近測站震央距", fmt(record.nearest_station_km, 1) + " km"],
    ["資料完整度", fmt(record.coverage * 100, 0) + "%"],
    ["擷取時間", time(record.computed_at) + " UTC+8"],
    ["震度資料來源", "中央研究院 P-Alert"],
  ];
  $("intensity-summary").replaceChildren(...fields.flatMap(([k, v]) => {
    const dd = node("dd");
    dd.append(v);
    return [node("dt", {}, k), dd];
  }));
  $("intensity-county-rows").replaceChildren(...(record.counties || []).map((c) => {
    const tr = node("tr");
    const station = (record.stations || []).find((s) => s.id === c.station_id);
    tr.append(cell(c.county), cell(intensityBadge(c.intensity_index, c.intensity)), cell(fmt(c.pga_gal, 2)),
      cell(`${c.station}（${c.station_id}）`), cell(station?.town || "—"));
    return tr;
  }));
  intensityRows();
}
async function fetchIntensity() {
  try {
    const response = await fetch(base + "/intensity", { cache: "no-store" });
    if (response.ok) return await response.json();
    return response.status === 404 ? null : undefined;
  } catch {
    return undefined;
  }
}
// Records appear a few minutes after the origin, without a new location revision.
async function loadIntensity() {
  if (!event) return;
  if (event.intensity || intensityRecord) {
    const record = await fetchIntensity();
    if (record !== undefined) showIntensity(record);
  } else showIntensity(null);
  const recent = Date.now() / 1000 - event.origin < 1800;
  if (recent && !intensityPoll && !event.summary_only) {
    intensityPoll = setInterval(async () => {
      if (document.hidden || !event) return;
      if (Date.now() / 1000 - event.origin > 1800) {
        clearInterval(intensityPoll);
        intensityPoll = null;
      }
      const record = await fetchIntensity();
      if (record !== undefined && recordEdition(record) !== recordEdition(intensityRecord)) showIntensity(record);
    }, 30000);
  }
}
function updateIntensityView() {
  if (!intensityRecord || !event) return;
  const view = $("intensity-view").value;
  const url = base + "/intensity-image?revision=" + event.revision + "&view=" + view +
    "&v=" + encodeURIComponent(recordEdition(intensityRecord));
  $("intensity-report").src = url;
  $("download-intensity").href = url;
  $("download-intensity").download = `${id}-intensity${view === "overview" ? "" : "-" + view}.png`;
}
$("intensity-view").addEventListener("change", updateIntensityView);
$("intensity-show-quiet").addEventListener("change", intensityRows);
