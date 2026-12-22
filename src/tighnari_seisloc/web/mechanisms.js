/* Shared rendering of automatic mechanism research candidates (Hoshi and public detail page). */
import { node, fmt } from './common.js?v=20261221-depth-mechanism';

export const mechanismNames = {
  iris_cap:'IRIS 三分量位移 CMT＋站權重上限', iris_gdms_anchored:'IRIS 基線＋GDMS 補站',
  regional_multiband:'區域多頻帶 CMT', regional_short:'區域較短週期 CMT（逐分量）',
  regional_phase_windows:'區域分波窗加權 CMT', wphase:'GA W-phase',
  global:'全球長週期 CMT', first_motion:'P 波初動',
  global_centroid:'全球 W 相位時窗 CMT（矩心搜尋）',
  regional:'區域波形', joint:'初動＋S/P', joint_sh:'初動＋SH/P',
  regional_cap:'區域短週期 CAP', regional_cap_joint:'區域短週期 CAP＋初動極性',
  regional_aqua:'區域長週期 CMT (AQUA)',
  first_motion_centroid:'P 波初動（以矩心深度重算射線）', global_long:'全球長週期 CMT（較低頻帶對照）',
};
export const capProfiles = {small:'小規模頻帶', moderate:'中規模頻帶', large:'長週期頻帶'};
export const mechanismStates = {
  waiting:'等待資料', running:'計算中', evaluated:'已計算', experimental:'通過事件品質檢查',
  ambiguous:'有多個可信候選', unconstrained:'機制未約束', insufficient_data:'資料不足', failed:'計算失敗',
  stale:'等待重定位後重算', shadow:'研究試算', research_candidate:'研究候選',
};
export const mechanismReasons = {
  waiting_for_regional_waveforms:'等待 IRIS 波形', waiting_for_long_period_waveforms:'等待完整遠震時窗',
  waiting_for_regional_greens:'等待區域格林函數庫', waiting_for_global_greens:'等待全球格林函數庫',
  no_additional_gdms_stations:'尚無合格的 GDMS 補充測站', common_validation_fit:'共同留站預測不足',
  validation_geometry:'無法保留共同驗證站', too_few_stations:'合格站數不足',
  too_few_validation_stations:'共同留站所需的測站不足', too_few_long_period_stations:'合格長週期站數不足',
  waveform_fit:'全站波形擬合不足', holdout_fit:'逐站省略預測不足', azimuth_gap:'方位覆蓋不足',
  unstable_mechanism:'機制擾動不穩定', unresolved_centroid:'矩心未約束',
  horizontal_grid_edge:'矩心落在水平搜尋網格邊緣', unresolved_horizontal_centroid:'矩心水平位置未約束',
  sensitivity_model_missing:'缺少第二個速度模型驗證', calculation_failed:'計算失敗', calculation_timeout:'計算逾時',
  no_validated_candidate:'候選均未通過', competing_mechanisms:'存在不同機制族',
  waiting_for_wphase_setup:'等待 GA W-phase 環境與模型庫',
  waiting_for_short_period_greens:'等待短週期格林函數庫',
  wphase_independent_validation_pending:'等待獨立品質驗證',
  overlapping_large_event_window:'時窗內有其他大型事件，需查驗波形重疊',
  aqua_component_snr:'通過分量訊噪比的站數不足', aqua_stations:'距離範圍內測站不足',
  aqua_grade_C:'AQUA 擬合品質 C', aqua_grade_D:'AQUA 擬合品質 D',
  aqua_amplitude_screen:'振幅篩選後測站不足', aqua_depth:'深度超出模型範圍',
  aqua_mw_disagrees_with_magnitude:'矩規模與事件規模差異過大',
  aqua_failed:'無法求得有效矩張量', aqua_calculation_failed:'長週期反演失敗',
  band_sensitivity:'兩個頻帶的機制不一致',
  polarity_conflict:'初動極性衝突', no_holdout_gain:'留站擬合未改善',
};
export const polarityChecks = {consistent:'初動一致', mixed:'初動部分不符', conflict:'與初動衝突'};
// One line on whether methods agree; the spread itself tells how far to trust any one ball.
export function agreementText(agreement) {
  if (!agreement) return '';
  const angle = Math.round(agreement.max_kagan_deg);
  if (agreement.scope === 'passed')
    return `${agreement.count} 個通過的候選彼此最多相差 ${angle}°（Kagan 角）` +
      (angle <= 30 ? '，機制大致一致。' : '，機制仍有分歧。');
  return `各方法的結果彼此最多相差 ${angle}°（Kagan 角）` +
    (angle > 60 ? '，沒有一致的機制。' : '，但均未通過品質檢查。');
}
// Several CAP bands can share one method name, so the band goes into the title to tell them apart.
export const mechanismName = row => (mechanismNames[row.previous_of || row.id] || mechanismNames[row.method] || row.previous_of || row.id) +
  (row.profile ? ' · ' + (capProfiles[row.profile] || row.profile) : '');
export const reasonLabel = value => mechanismReasons[value] || value;
const reason = reasonLabel;
export function selectionSummary(data) {
  const chosen = data.selection.representative;
  if (!chosen && data.selection.status === 'ambiguous')
    return '候選方向分歧，暫無研究首選';
  if (!chosen && data.selection.first_motion_conflicts?.length)
    return '候選與初動極性衝突，暫無研究首選';
  if (!chosen && data.selection.aqua_withheld)
    return 'AQUA 與其他方法方向不一致，暫無研究首選';
  return chosen
    ? '研究首選候選 · ' + mechanismName(data.candidates.find(row => row.id === chosen) || {id: chosen})
    : mechanismStates[data.selection.status] || data.selection.status;
}
export function jobLines(data) {
  return Object.entries(data.jobs).map(([kind, job]) =>
    node('p', {class:'muted'}, (mechanismNames[kind] || kind) + ' · ' +
      [mechanismStates[job.status], ...(job.reasons || []).map(reason),
        job.previous_result ? '暫列前次定位的結果' : null].filter(Boolean).join(' · ')));
}
export const motionReasons = {
  weak_departure:'首波振幅不足', timing_interval_too_wide:'到時範圍過寬',
  band_polarity_disagreement:'頻帶間極性相反', band_timing_disagreement:'頻帶間到時分歧',
  aic_unresolved:'首波起始不明', bootstrap_onset_unstable:'重抽樣到時不穩定',
  polarity_not_sustained:'初動方向不穩定', no_waveform:'缺少波形',
  clipped: "波形截波", response_uncorrected: "儀器響應未校正",
  vertical_orientation_unverified: "垂直方向未確認", insufficient_window: "波形時窗不足",
  gap_or_nonfinite: "波形缺口或無效樣本", no_p_travel_time: "無預測 P 到時",
  no_p_before_s: "搜尋時窗未避開 S 波", no_coincident_p_onset: "兩頻帶未同時檢出首波",
  repick_timing_disagreement: "候選到時分歧", polarity_probability_low: "極性證據不足",
  polarity_methods_disagree: "兩種判讀的極性相反", p_residual_exceeds_one_second: "P 殘差超過 1 秒",
  pre_P_baseline_ramp: "P 波前有基線斜坡", pre_P_baseline_step: "P 波前有基線跳階",
  P_window_linear_ramp: "P 波時窗有線性斜坡", P_window_level_step: "P 波時窗有跳階",
  sample_rate_unsupported: "取樣率不足", same_site_polarity_conflict: "同站或共址觀測方向相反",
};
function evidence(body, row) {
  const a = row.aqua_diagnostics;
  const motion = row.motion_diagnostics;
  const check = row.first_motion_check;
  const depth = a?.depth_probe;
  const summary = node('div', {class:'mechanism-metrics'});
  const metric = (name, value, caution = false) => {
    const block = node('div', caution ? {class:'caution'} : {});
    block.append(node('span', {}, name), node('b', {}, value));
    summary.append(block);
  };
  if (a && row.vr_pct != null) metric('擬合 VR', fmt(row.vr_pct, 1) + '%');
  if (a && row.azimuth_gap_deg != null)
    metric('波形方位缺口', fmt(row.azimuth_gap_deg, 0) + '°', row.azimuth_gap_deg > 180);
  if (a?.dc != null) metric('雙力偶占比', fmt(a.dc * 100, 1) + '%');
  if (motion?.gap_deg != null) {
    metric('初動向上', motion.up + ' 站');
    metric('初動向下', motion.down + ' 站');
    metric('初動方位缺口', fmt(motion.gap_deg, 0) + '°', motion.gap_deg > 180);
  }
  if (summary.children.length) body.append(summary);
  const note = (message, caution = false) =>
    body.append(node('p', {class:caution ? 'mechanism-caution' : 'muted'}, message));
  if (depth?.edge) {
    const side = depth.edge === 'deep' ? '最深' : '最淺';
    note('矩心位於搜尋範圍（' + depth.range_km.join('–') + ' km）的' + side + '一格，深度需複查。', true);
  }
  const changes = [
    ['移除單站', a?.stability?.site?.max_kagan_deg],
    ['移除方位區', a?.stability?.sector?.max_kagan_deg],
    ['改用第二頻帶', a?.band_probe?.kagan_deg],
  ].filter(([,angle]) => angle > 30);
  if (changes.length) note('機制方向需複查。' + changes.map(([name,angle]) =>
    name + '相差 ' + fmt(angle,1) + '°').join('，') + '。', true);
  if (check?.status === 'insufficient_data' && check.count > 0) {
    const detail = check.matched == null ? '' :
      '吻合 ' + check.matched + '、不符 ' + check.mismatched + '、近節面 ' + check.nodal + '。';
    note('初動 ' + check.count + ' 站，' + detail + '未達 8 站，僅供對照。');
  }
  if (motion?.rejections) {
    const entries = Object.entries(motion.rejections).sort((x,y) => y[1]-x[1]);
    if (entries.length) note('有到時的 ' + motion.timed_records + ' 筆紀錄中，主要未採用原因為' +
      entries.slice(0,3).map(([key,n]) => (motionReasons[key] || key) + ' ' + n + ' 筆').join('、') + '。');
  }
  if (!a) return;
  if (a.inputs != null && a.snr_stations != null)
    note('距離篩選後 ' + a.inputs + ' 站 · 通過訊噪比 ' + a.snr_stations + ' 站' +
      (a.component_count != null ? ' · 最終 ' + row.station_count + ' 站 ' + a.component_count + ' 分量' : ''));
  if (a.legacy) note('舊版結果，無逐站有效分量與穩定性紀錄。');
  const details = node('details', {class:'mechanism-tests'});
  const line = message => details.append(node('p', {class:'muted'}, message));
  details.append(node('summary', {}, '穩定性與逐站擬合'));
  if (depth?.status === 'tested') {
    line('固定水平位置向外搜尋，延伸區最佳深度 ' + depth.extended_depth_km + ' km，VR 變化 ' +
      fmt(depth.delta_vr_pct, 1) + ' 個百分點，Kagan 角 ' + fmt(depth.kagan_deg, 1) + '°。延伸試算不改變原解。');
  } else if (depth?.status) line(depth.status === 'store_limit' ? '深度已達模型邊界。' : '無法延伸深度搜尋。');
  if (depth?.curve?.length) {
    const chart = node('details', {class:'mechanism-depth'});
    chart.append(node('summary', {}, '深度與擬合 VR（固定水平位置）'));
    const min = Math.min(0, ...depth.curve.map(p => Math.floor(p.vr_pct)));
    chart.append(node('p', {class:'muted'}, '各深度分別選取最佳時移。圖示範圍 ' + min + '% 至 100%。'));
    for (const p of depth.curve) {
      const chosen = p.depth_km === row.centroid_depth_km;
      const bar = node('div', {class:chosen ? 'mechanism-caution' : 'muted'});
      const label = p.depth_km + ' km';
      bar.append(node('span', {}, label),
        node('meter', {min, max:100, value:p.vr_pct, 'aria-label':label + ' VR'}),
        node('span', {}, fmt(p.vr_pct,1) + '%'),
        node('span', {}, chosen ? '原解' : p.extended ? '延伸' : ''));
      chart.append(bar);
    }
    details.append(chart);
  }
  if (a.stability) {
    line('固定矩心、時移及入選資料後重新擬合，僅衡量敏感度。');
    for (const [kind, fold] of Object.entries(a.stability)) {
      const name = kind === 'site' ? '逐站移除' : '逐區移除（60°）';
      const peak = fold.most_influential;
      const group = peak == null ? '' : ' · 影響最大 ' +
        (kind === 'site' ? peak : peak + '–' + (peak + 60) + '°');
      line(name + ' ' + fold.completed + '/' + fold.attempted +
        (fold.completed ? ' · 最大角差 ' + fmt(fold.max_kagan_deg, 1) + '° · 最大 Mw 變化 ' +
          fmt(fold.max_delta_mw, 2) + ' · 移除資料的預測 VR ' + fmt(fold.conditional_vr_pct, 1) + '%' +
          group : ' · 資料不足'));
    }
  }
  const band = a.band_probe;
  if (band?.band_hz) line('固定矩心對照 ' + band.band_hz.join('–') + ' Hz · ' + band.station_count + ' 個共同站' +
    (band.status === 'tested' ? ' · Kagan 角 ' + fmt(band.kagan_deg, 1) + '° · Mw ' + fmt(band.mw, 2) +
    ' · VR ' + fmt(band.vr_pct, 1) + '%' : ' · 無法比較'));
  else if (band?.status === 'unavailable') line('第二頻帶暫無法比較。');
  if (a.stations?.length) {
    const table = node('table', {'aria-label':'AQUA 逐站擬合'});
    const head = node('tr');
    for (const col of ['測站','分量','方位','距離','VR','相關係數','觀測／合成振幅']) head.append(node('th', {scope:'col'}, col));
    table.append(head);
    for (const s of [...a.stations].sort((x,y) => x.azimuth-y.azimuth)) {
      const tr = node('tr');
      const ratio = Number.isFinite(s.log_obs_syn) ? fmt(10 ** s.log_obs_syn, 2) : '—';
      for (const value of [s.id, s.components, fmt(s.azimuth,0)+'°', fmt(s.distance_km,1)+' km',
        fmt(s.vr*100,1)+'%', fmt(s.cc,2), ratio])
        tr.append(node('td', {}, value));
      table.append(tr);
    }
    const wrap = node('div', {class:'mechanism-station-table'});
    wrap.append(table);
    details.append(wrap);
  }
  if (details.children.length > 1) body.append(details);
}
export function mechanismCard(row, imageBase, selection) {
  const card = node('article', {class:'mechanism-research-card'});
  if (row.tensor_ned_nm) card.append(node('img', {loading:'lazy', width:'94', height:'94',
    alt:mechanismName(row) + ' 海灘球', src:imageBase + encodeURIComponent(row.id) + '.png'}));
  const body = node('div');
  if (row.previous_location) card.classList.add('previous-location');
  body.append(node("strong", {}, mechanismName(row)));
  if (row.previous_location) body.append(node('p', {class:'muted'}, '依前次定位的結果 · 重算完成後會取代'));
  body.append(node('p', {class:'muted'},
    [mechanismStates[row.status] || row.status,
      row.station_count != null ? row.station_count + ' 站' : null,
      row.band_hz ? row.band_hz.join('–') + ' Hz' : null,
      row.mw != null ? 'Mw ' + fmt(row.mw, 2) : null,
      row.centroid_depth_km != null ? '矩心深度 ' + fmt(row.centroid_depth_km, 0) + ' km' +
        (row.centroid_depth_resolved === false ? '（深度未約束）' : '') : null,
      row.validation_vr_pct != null && row.validation_method !== 'leave_one_station_out'
        ? '共同留站 VR ' + fmt(row.validation_vr_pct, 0) + '%' : null,
      row.holdout_vr_pct != null ? '留一站 VR ' + fmt(row.holdout_vr_pct, 0) + '%' : null,
      row.quality_grade ? (row.method === 'regional_aqua' ? '擬合品質 ' : '品質 ') + row.quality_grade : null,
    ].filter(Boolean).join(' · ')));
  evidence(body, row);
  const extra = [
    row.fixed_depth_mw != null ? '固定深度 ' + fmt(row.fixed_depth_km, 0) + ' km 時 Mw ' + fmt(row.fixed_depth_mw, 2) : null,
    row.fixed_depth_kagan_deg != null ? '與固定深度解差 ' + fmt(row.fixed_depth_kagan_deg, 1) + '°' : null,
    row.offset_km ? '矩心偏移（東、北）' + row.offset_km.join('、') + ' km' : null,
    row.pnl_band_hz ? 'Pnl ' + row.pnl_band_hz.join('–') + ' Hz' : null,
    row.fallback_from ? (capProfiles[row.fallback_from] || row.fallback_from) + '未通過後改用' : null,
    row.polarity_ray_depth_km != null ? '極性射線深度 ' + fmt(row.polarity_ray_depth_km, 0) + ' km' : null,
    row.ray_depth_km != null ? '射線深度 ' + fmt(row.ray_depth_km, 0) + ' km' +
      (row.ray_depth_borrowed && row.ray_depth_source
        ? '（借用 ' + (mechanismNames[row.ray_depth_source.split(':')[0]] || row.ray_depth_source) +
          (row.ray_depth_source.includes(':') ? (capProfiles[row.ray_depth_source.split(':')[1]] || '') : '') + ' 矩心，該解未必通過）' : '') : null,
    row.misfit != null ? '初動不符 ' + fmt(row.misfit * 100, 0) + '%' : null,
    row.tensor_spread_deg != null ? '近最佳解分散 ' + fmt(row.tensor_spread_deg, 0) + '°' : null,
    row.representative_kagan_deg != null ? '與研究首選差 ' + fmt(row.representative_kagan_deg, 0) + '°' : null,
    row.band_kagan_deg != null ? '與較低頻帶差 ' + fmt(row.band_kagan_deg, 0) + '°' : null,
  ].filter(Boolean);
  if (extra.length) body.append(node('p', {class:'muted'}, extra.join(' · ')));
  if (row.id === 'global_centroid' && selection?.centroid_trial) {
    const trial = selection.centroid_trial;
    const label = trial.method === row.id ? '試算選用搜尋矩心' : '試算保留原選解';
    body.append(node('p', {class:'muted'}, [label, ...trial.reasons.map(reason)].join(' · ')));
    for (const [id, comparison] of Object.entries(trial.comparisons)) {
      const name = mechanismName({id, method:id.split(':')[0]});
      const status = mechanismStates[comparison.status] || comparison.status || '狀態未知';
      body.append(node('p', {class:'muted'}, name + ' · ' + status + ' · Mw ' + fmt(comparison.mw, 2) +
        ' · Kagan ' + fmt(comparison.kagan_deg, 1) + '°'));
    }
  }
  const consensus = selection?.consensus;
  if (consensus && !row.previous_location) {
    const names = ids => ids.map(id => mechanismName({id, method:id.split(':')[0]})).join('、');
    const review = consensus.review.find(item => item.id === row.id);
    const notes = [];
    if (consensus.trial === row.id)
      notes.push(consensus.trial_grade === 'C' ? 'C 級 · 多方法暫定候選' : '整體 D 級 · 缺少獨立方法支持');
    if (consensus.members.includes(row.id)) notes.push(consensus.families.length + ' 組方法方向收斂');
    if (consensus.outliers.includes(row.id)) notes.push('與多數方法相差超過 35°');
    if (consensus.trial === row.id && !selection.representative) notes.push('多數解試算，尚未採用');
    if (review) {
      notes.push((review.review_only ? '可覆核，未達發布門檻' : '仍有衝突') +
        ' · 30° 內支持 ' + names(review.support.map(s => s.id)));
      if (review.conflicts.length) notes.push('分歧 ' + names(review.conflicts));
    }
    if (notes.length) body.append(node('p', {class:'muted'}, notes.join(' · ')));
  }
  if (row.fit_image) {
    const line = node('p', {class:'muted'});
    line.append(node('a', {target:'_blank', rel:'noopener', href:imageBase + encodeURIComponent(row.id) + '/fits.png'}, '逐站波形擬合圖'));
    body.append(line);
  }
  const reasons = (row.reasons || []).map(reason);
  const rejected = ['unconstrained', 'insufficient_data', 'failed'].includes(row.status);
  if (!row.previous_location && row.status === 'experimental' && !selection?.candidates?.includes(row.id)) {
    const withheld = selection?.aqua_withheld;
    if (row.first_motion_check?.status === 'conflict') reasons.push('預測極性與實測初動衝突');
    else if (row.id === 'regional_aqua' && withheld)
      reasons.push(`只剩 AQUA 合格，但與其他方法的解都相差超過 35°（最接近：${mechanismName({id: withheld.nearest.split(':')[0], profile: withheld.nearest.split(':')[1]})} ${Math.round(withheld.nearest_kagan_deg)}°），不作為研究首選`);
    else if (row.id === 'regional_aqua') reasons.push('已有其他合格方法，AQUA 僅供對照');
    else if (['iris_cap', 'iris_gdms_anchored', 'regional_phase_windows'].includes(row.id))
      reasons.push('共同留站驗證未入選');
  }
  if (reasons.length) {
    const line = node('p', {class:'muted'});
    const prefix = rejected || row.status === 'experimental' ? '未入選原因' : '說明';
    line.append(node('b', {}, prefix + '　'), reasons.join('、'));
    body.append(line);
  }
  const check = row.first_motion_check;
  if (check?.misfit != null) body.append(node('p', {class:'muted'},
    (polarityChecks[check.status] || check.status) + ' · 預測初動不符 ' +
    fmt(check.misfit * 100, 0) + '%（' + check.count + ' 站' +
    (check.ray_depth_km != null ? '，射線深度 ' + fmt(check.ray_depth_km, 0) + ' km' : '') + '）' +
    (check.ray_model_sensitive ? '。改用 ' + check.alternative_rays.model + ' 射線（含 Pn）時不符 ' +
      fmt(check.alternative_rays.misfit * 100, 0) + '%，衝突取決於速度模型，不據以排除' : '')));
  for (const [kind, validation] of Object.entries(row.joint_validation || {})) {
    const label = kind === 'site' ? '留站' : '留方位區';
    const angle = validation.kagan_p90_deg;
    const baseline = validation.prediction?.polarity_only;
    const joint = validation.prediction?.joint;
    body.append(node('p', {class:'muted'},
      label + ' ' + validation.eligible_folds + '/' + validation.attempted_folds +
      (angle == null ? '' : ' · Kagan P90 ' + fmt(angle, 0) + '°')));
    if (baseline?.polarity_misfit_pct != null && joint?.polarity_misfit_pct != null)
      body.append(node('p', {class:'muted'}, label + '極性不符率 ' +
        fmt(baseline.polarity_misfit_pct, 0) + '% → ' + fmt(joint.polarity_misfit_pct, 0) + '%'));
  }
  card.append(body);
  return card;
  }
