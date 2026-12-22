import { $, node, time, fmt, magnitude, depthText } from './common.js?v=20261221-depth-mechanism';
import { jobLines, mechanismCard, selectionSummary } from './mechanisms.js?v=20261221-aqua-fallback';
let csrf = '', offset = 0, selected = null, requestVersion = 0, csrfWidget = null, bridgeFrame = null, bridgeToken = '', busy = false;
let detailVersion = 0, mechanismRequest = null, displayedMechanisms = null, view = 'events', pane = 'pane-review';
const size = 30, labels = {pending:'待確認', automatic:'', confirmed:'已人工確認'};

function message(text, error = false) { $('message').textContent = text; $('message').hidden = !text; $('message').classList.toggle('danger', error); }
async function api(path, options = {}) {
  const response = await fetch('/hoshi/api/' + path, {cache:'no-store', ...options, headers:{'Content-Type':'application/json', ...(csrf ? {'X-CSRF-Token':csrf} : {}), ...options.headers}});
  let data = {}; try { data = await response.json(); } catch {}
  if (!response.ok) { if (response.status === 401 && path !== 'login') signedOut(); throw Error(typeof data.detail === 'string' ? data.detail : '資料格式有誤，請檢查輸入內容。'); }
  return data;
}
const fail = error => message(error.message, true);

// ---- tabs ----
function showView(name) {
  view = name;
  for (const v of ['events', 'stations', 'logins']) {
    $('tab-' + v).setAttribute('aria-selected', String(v === name));
    $('view-' + v).hidden = v !== name;
  }
  if (name === 'stations') loadStations().catch(fail);
  if (name === 'logins') loginLog().catch(fail);
}
for (const v of ['events', 'stations', 'logins']) $('tab-' + v).onclick = () => showView(v);
function showPane(name) {
  pane = name;
  document.querySelectorAll('.hoshi-subtabs [role=tab]').forEach(tab => tab.setAttribute('aria-selected', String(tab.dataset.pane === name)));
  document.querySelectorAll('.hoshi-pane').forEach(section => { section.hidden = section.dataset.paneId !== name; });
}
document.querySelectorAll('.hoshi-subtabs [role=tab]').forEach(tab => { tab.onclick = () => showPane(tab.dataset.pane); });
function badge(id, base, count) { $(id).textContent = count ? `${base}（${count}）` : base; }

// ---- confirmation dialog ----
async function confirmAction({title, subject, text, action}) {
  const dialog = $('confirm-dialog');
  if (dialog.open) return null;
  $('confirm-title').textContent = title;
  $('confirm-event').textContent = subject;
  $('confirm-text').textContent = text;
  $('confirm-action').textContent = action;
  $('confirm-reason').value = '';
  dialog.returnValue = 'cancel';
  dialog.showModal();
  const choice = await new Promise(resolve => dialog.addEventListener('close', () => resolve(dialog.returnValue), {once:true}));
  return choice === 'confirm' ? $('confirm-reason').value : null;
}

// ---- session ----
function signedOut() { csrf = ''; $('account').hidden = true; selected = null; detailVersion++; $('workspace').hidden = true; $('logout').hidden = true; $('login-panel').hidden = false; $('editor').hidden = true; $('empty-selection').hidden = false; }
async function signedIn(data) {
  csrf = data.csrf_token; $('account').textContent = data.username || ''; $('account').hidden = !data.username; $('password').value = '';
  $('login-panel').hidden = true; $('workspace').hidden = false; $('logout').hidden = false;
  showView(view);
  await listing();
}
const outcomes = {success:'登入成功', logout:'登出', bad_credentials:'帳號或密碼錯誤', rate_limited:'嘗試過多被擋', rejected:'驗證或來源被拒', invalid_request:'資料格式無效', unavailable:'服務未設定', failed:'登入失敗'};
async function loginLog() {
  const data = await api('logins?limit=50');
  $('logins').replaceChildren(...data.items.map(item => {
    const entry = node('div', {class:'audit-entry' + (['success', 'logout'].includes(item.outcome) ? '' : ' hoshi-login-fail')});
    entry.append(node('small', {class:'muted'}, [time(item.created_at), item.username, item.client].filter(Boolean).join(' · ')), node('p', {}, outcomes[item.outcome] || item.outcome), node('p', {class:'muted'}, item.user_agent));
    return entry;
  }));
  if (!data.items.length) $('logins').append(node('p', {class:'muted'}, '尚無登入紀錄。'));
}

// ---- event list ----
function tags(review, cwaMatched = false) {
  const out = node('div', {class:'tags'});
  if (labels[review.status]) out.append(node('span', {class:'hoshi-tag ' + review.status}, labels[review.status]));
  if (review.error) out.append(node('span', {class:'hoshi-tag error'}, '錯誤事件'));
  if (review.deleted) out.append(node('span', {class:'hoshi-tag'}, '已刪除'));
  if (cwaMatched) out.append(node('span', {class:'hoshi-tag cwa'}, '已匹配 CWA 報告'));
  if (review.expire_details) out.append(node('span', {class:'hoshi-tag'}, '30 天後精簡'));
  if (review.magnitude_override !== null && review.magnitude_override !== undefined) out.append(node('span', {class:'hoshi-tag'}, '人工 ML'));
  return out;
}
async function listing() {
  const version = ++requestVersion;
  const data = await api('events?' + new URLSearchParams({q:$('search').value, review:$('filter').value, offset, limit:size}));
  if (version !== requestVersion) return;
  $('total').textContent = `共 ${data.total} 筆`;
  $('page').textContent = `${Math.floor(offset / size) + 1} / ${Math.max(1, Math.ceil(data.total / size))}`;
  $('prev').disabled = offset === 0; $('next').disabled = offset + size >= data.total;
  $('events').replaceChildren(...data.items.map(eventRow));
  if (!data.items.length) $('events').append(node('p', {class:'muted'}, '沒有符合條件的事件。'));
}
function eventRow(event) {
  const row = node('div', {class:'hoshi-row'});
  const place = event.place || '推估震央';
  const detail = node('button', {type:'button', class:'hoshi-event' + (selected?.id === event.id ? ' selected' : ''), 'data-event-id':event.id});
  const line = node('span', {class:'hoshi-event-line'});
  line.append(node('strong', {}, place), node('span', {class:'ml'}, 'ML ' + fmt(magnitude(event))));
  detail.append(line, node('small', {}, time(event.origin) + ' · r' + event.revision), tags(event.review, event.cwa_matched));
  detail.onclick = () => openEvent(event.id).catch(fail);
  row.append(detail);
  if (!event.review.deleted) {
    const remove = node('button', {type:'button', class:'danger hoshi-row-delete', title:'刪除事件', 'aria-label':`刪除事件 ${place} ${time(event.origin)} ${event.id}`}, '刪除');
    remove.onclick = () => toggleDeleted(true, event);
    row.append(remove);
  }
  return row;
}
async function openEvent(id) {
  if (busy) return;
  const version = ++detailVersion;
  const data = await api('events/' + encodeURIComponent(id));
  if (version !== detailVersion) return;
  renderEditor(data);
  document.querySelectorAll('.hoshi-event').forEach(button => button.classList.toggle('selected', button.dataset.eventId === id));
}

// ---- mechanisms ----
function renderMechanisms(eid, data) {
  if (!data) {
    displayedMechanisms = null;
    $('mechanism-research-state').textContent = '此事件沒有機制試算。';
    $('mechanism-research-candidates').replaceChildren();
    badge('subtab-mechanism', '機制', 0);
    return;
  }
  const key = JSON.stringify([eid, data]);
  if (key === displayedMechanisms) return;
  displayedMechanisms = key;
  badge('subtab-mechanism', '機制', data.candidates.length);
  $('mechanism-research-state').textContent = selectionSummary(data) + ' · 後台診斷';
  const imageBase = '/hoshi/api/events/' + encodeURIComponent(eid) + '/mechanisms/';
  $('mechanism-research-candidates').replaceChildren(...jobLines(data), ...data.candidates.map(row => mechanismCard(row, imageBase, data.selection)));
}
async function loadMechanisms() {
  if (!selected || mechanismRequest || document.hidden) return;
  const id = selected.id;
  const request = api('events/' + encodeURIComponent(id) + '/mechanisms');
  mechanismRequest = request;
  try {
    const result = await request;
    if (selected?.id === id) renderMechanisms(id, result);
  } catch {
    if (selected?.id === id && displayedMechanisms) {
      displayedMechanisms = null;
      $('mechanism-research-state').textContent = '暫時無法更新，稍後重試。';
    }
  } finally {
    mechanismRequest = null;
    if (selected && selected.id !== id) void loadMechanisms();
  }
}
setInterval(loadMechanisms, 10000);

// ---- P-Alert ----
const palertReasons = {
  below_level_1:'未達 1 級', not_above_background:'未明顯高於背景', no_neighbor_confirmation:'鄰站未同時有感',
  isolated_below_level_2:'孤立且未達 2 級', quieter_nearer_stations:'較近測站更弱', overlapped_by_later_event:'與後一地震重疊',
  overlapped_by_earlier_event:'與前一地震重疊',
};
let palertData = null, palertImageKey = '';
function palertEmpty(text) { palertData = null; $('palert-body').hidden = true; $('palert-state').textContent = text; badge('subtab-palert', 'P-Alert', 0); }
async function loadPalert() {
  if (!selected) return;
  const id = selected.id;
  try {
    const data = await api('events/' + encodeURIComponent(id) + '/intensity');
    if (selected?.id === id) renderPalert(data);
  } catch {
    if (selected?.id === id) palertEmpty('此事件沒有 P-Alert 震度紀錄。');
  }
}
function renderPalert(data) {
  palertData = data;
  $('palert-body').hidden = false;
  const published = data.published;
  const excluded = data.stations.filter(s => s.excluded).length;
  badge('subtab-palert', 'P-Alert', published ? published.max_intensity + ' 級' : '');
  $('palert-state').textContent = (published
    ? `公開：最大 ${published.max_intensity} 級（${fmt(published.max_pga_gal, 2)} gal，${published.max_station?.name || published.max_station?.id}）· ${published.felt_count} 站有感`
    : `公開頁不顯示：有感測站少於 ${data.min_felt} 站`) + (excluded ? ` · 人工不採用 ${excluded} 站` : '');
  palertRows();
  const key = JSON.stringify([selected.id, data.updated_at, $('palert-view').value, Boolean(published)]);
  if (key !== palertImageKey) {
    palertImageKey = key;
    $('palert-image').hidden = !published;
    $('palert-image-empty').hidden = Boolean(published);
    if (published) $('palert-image').src = '/hoshi/api/events/' + encodeURIComponent(selected.id) + '/intensity-image?' + new URLSearchParams({view:$('palert-view').value, v:String(data.updated_at ?? published.computed_at)});
  }
}
const cell = content => { const td = node('td'); td.append(content ?? '—'); return td; };
const emptyRow = (columns, text) => { const tr = node('tr'); tr.append(node('td', {colspan:String(columns), class:'muted'}, text)); return tr; };
function palertRows() {
  if (!palertData) return;
  const showQuiet = $('palert-show-quiet').checked;
  const rows = palertData.stations.filter(s => showQuiet || !s.reason || s.excluded);
  $('palert-rows').replaceChildren(...rows.map(s => {
    const tr = node('tr', {class: s.excluded ? 'excluded' : s.reason ? 'quiet' : ''});
    const status = s.excluded ? '人工不採用' + (s.exclusion_reason ? '：' + s.exclusion_reason : '') : s.reason ? palertReasons[s.reason] || s.reason : s.truncated ? '有感（已截斷）' : '有感';
    const button = node('button', {type:'button', class: s.excluded ? '' : 'danger', 'aria-label': `${s.excluded ? '恢復採用' : '不採用'}測站 ${s.id} ${s.name}`}, s.excluded ? '恢復' : '不採用');
    button.onclick = () => togglePalertStation(s, !s.excluded);
    tr.append(cell(s.intensity), cell(fmt(s.pga_gal, 2)), cell(s.id), cell(s.name), cell([s.county, s.town].filter(Boolean).join('') || '—'), cell(fmt(s.distance_km, 1)), cell(status));
    const action = node('td'); action.append(button); tr.append(action);
    return tr;
  }));
  if (!rows.length) $('palert-rows').append(emptyRow(8, '沒有測站。'));
}
async function togglePalertStation(station, excluded) {
  if (busy || !selected) return;
  const id = selected.id;
  busy = true;
  document.querySelectorAll('#palert-rows button').forEach(button => button.disabled = true);
  try {
    const result = await api('events/' + encodeURIComponent(id) + '/intensity/stations/' + encodeURIComponent(station.id), {
      method:'PUT', body:JSON.stringify({excluded, reason: excluded ? $('palert-reason').value : ''}),
    });
    if (selected?.id !== id) return;
    $('palert-reason').value = '';
    renderPalert(result);
    renderAudit(result.audit);
    message(excluded ? `測站 ${station.id} 已標記為不採用，公開列表與震度圖已更新。` : `測站 ${station.id} 已恢復採用。`);
  } catch (error) {
    fail(error);
  } finally {
    busy = false;
    document.querySelectorAll('#palert-rows button').forEach(button => button.disabled = false);
  }
}
$('palert-show-quiet').onchange = palertRows;
$('palert-view').onchange = () => { if (palertData) renderPalert(palertData); };

// ---- editor ----
const auditFields = [['status', '確認狀態'], ['magnitude_override', '手動 ML'], ['comment', '公開註解'], ['error', '錯誤標記'], ['expire_details', '30 天後不保留詳細'], ['deleted', '刪除狀態']];
function renderAudit(audit) {
  badge('subtab-audit', '紀錄', audit.length);
  $('audit').replaceChildren(...audit.map(a => {
    const entry = node('div', {class:'audit-entry'});
    entry.append(node('small', {class:'muted'}, time(a.created_at) + ' · ' + (a.actor || (a.action === 'auto-cancel' ? '系統自動' : '帳號未記錄'))), a.reason ? node('p', {}, a.reason) : node('p', {class:'muted'}, '（未填寫原因）'));
    const changes = [];
    if (a.action === 'palert-station') changes.push(`P-Alert 測站 ${a.after.palert_station}：${a.before.palert_excluded ? '不採用' : '採用'} → ${a.after.palert_excluded ? '不採用' : '採用'}`);
    for (const [key, label] of auditFields) {
      const norm = v => v ?? (key === 'expire_details' ? false : undefined);
      if (norm(a.before[key]) === norm(a.after[key])) continue;
      const display = v => key === 'status' ? (labels[v] || '自動（無標記）') : typeof v === 'boolean' ? (v ? '是' : '否') : v ?? '自動';
      changes.push(`${label}：${display(a.before[key])} → ${display(a.after[key])}`);
    }
    entry.append(node('p', {class:'muted'}, changes.join('\n')));
    return entry;
  }));
  if (!audit.length) $('audit').append(node('p', {class:'muted'}, '尚無人工操作紀錄。'));
}
function renderEditor(data) {
  if (selected?.id !== data.event.id) {
    renderMechanisms(data.event.id, null);
    palertEmpty('載入中…');
  }
  selected = data.event;
  void loadMechanisms();
  void loadPalert();
  const r = selected.review;
  $('empty-selection').hidden = true; $('editor').hidden = false;
  showPane(pane);
  $('event-title').textContent = selected.place || '推估震央';
  $('event-info').textContent = `${time(selected.origin)} UTC+8 · ML ${fmt(magnitude(selected))} · ${fmt(selected.lat, 4)}°N / ${fmt(selected.lon, 4)}°E · 深度 ${depthText(selected)}\n${selected.id} · 第 ${selected.revision} 次修訂`;
  $('public-link').href = '/events/' + encodeURIComponent(selected.id); $('public-link').hidden = r.deleted; $('deleted-notice').hidden = !r.deleted;
  $('review-status').value = r.status; $('comment').value = r.comment; $('error-event').checked = r.error; $('expire-details').checked = Boolean(r.expire_details);
  $('manual-ml').checked = r.magnitude_override !== null; $('ml').value = r.magnitude_override ?? magnitude(selected) ?? ''; $('ml').disabled = !$('manual-ml').checked;
  $('reason').value = ''; $('delete').hidden = r.deleted; $('restore').hidden = !r.deleted;
  renderAudit(data.audit);
}
async function save(changes, reason, event = selected) {
  if (busy || !event) return;
  busy = true;
  detailVersion++;
  document.querySelectorAll('#edit-form button, .hoshi-row-delete').forEach(button => button.disabled = true);
  try {
    const result = await api('events/' + encodeURIComponent(event.id), {
      method:'PATCH', body:JSON.stringify({expected_revision:event.revision, reason, ...changes}),
    });
    if (selected?.id === event.id) renderEditor(result);
    await listing();
    message(changes.deleted === true ? '事件已刪除。' : changes.deleted === false ? '事件已還原。' : '變更已儲存，公開資料已更新。');
  } catch (error) {
    fail(error);
  } finally {
    busy = false;
    document.querySelectorAll('#edit-form button, .hoshi-row-delete').forEach(button => button.disabled = false);
  }
}
$('edit-form').onsubmit = async e => {
  e.preventDefault();
  if ($('manual-ml').checked && !$('ml').value) { message('請填寫手動規模。', true); return; }
  await save({status:$('review-status').value, comment:$('comment').value, error:$('error-event').checked, expire_details:$('expire-details').checked, magnitude_override:$('manual-ml').checked ? Number($('ml').value) : null}, $('reason').value);
};
$('manual-ml').onchange = () => { $('ml').disabled = !$('manual-ml').checked; };
async function toggleDeleted(deleted, event = selected) {
  if (!event || busy) return;
  const reason = await confirmAction({
    title: deleted ? '刪除事件？' : '還原事件？',
    subject: `${event.place || '推估震央'} · ${time(event.origin)} · ${event.id}`,
    text: deleted ? '事件將從公開頁及列表隱藏，可隨時從後台還原。' : '事件將恢復公開可見；若仍標記為錯誤事件，則繼續從公開列表排除。',
    action: deleted ? '刪除事件' : '還原事件',
  });
  if (reason !== null) await save({deleted}, reason, event);
}
$('delete').onclick = () => toggleDeleted(true); $('restore').onclick = () => toggleDeleted(false);

// ---- stations ----
let stationData = null;
const suspicious = s => (s.median_abs_residual_s ?? 0) > 1.5 || (s.rejected > 2 && s.rejected > s.used) || (s.events >= 5 && s.picked === 0);
function instrumentRule(id) { return id.split('.').length === 4 ? id : ''; }
async function loadStations() {
  renderStations(await api('stations'));
}
function renderStations(data) {
  stationData = data;
  const admin = data.admin_rules.map(rule => {
    const row = node('div', {class:'hoshi-rule'});
    const text = node('span');
    text.append(node('code', {}, rule.rule), ' ', node('span', {class:'muted'}, [rule.reason, rule.actor, rule.created_at ? time(rule.created_at) : ''].filter(Boolean).join(' · ')));
    const restore = node('button', {type:'button', 'aria-label':`恢復 ${rule.rule}`}, '恢復');
    restore.onclick = () => setRule(rule.rule, false);
    row.append(text, restore);
    return row;
  });
  const env = data.env_rules.map(rule => {
    const row = node('div', {class:'hoshi-rule'});
    row.append(node('code', {}, rule), node('span', {class:'muted small'}, '.env（需在主機修改）'));
    return row;
  });
  $('rules').replaceChildren(...admin, ...env);
  if (!admin.length && !env.length) $('rules').append(node('p', {class:'muted'}, '目前沒有停用任何測站。'));
  $('rule-history').replaceChildren(...data.history.map(h => node('div', {class:'audit-entry'}, `${time(h.at)} · ${h.actor || '—'} · ${h.excluded ? '停用' : '恢復'} ${h.rule}${h.reason ? '：' + h.reason : ''}`)));
  if (!data.history.length) $('rule-history').append(node('p', {class:'muted'}, '尚無異動。'));
  stationRows();
}
function stationRows() {
  if (!stationData) return;
  const q = $('station-search').value.trim().toUpperCase();
  const problems = $('station-problems').checked;
  const rows = stationData.stations.filter(s => (!q || s.id.toUpperCase().includes(q) || (s.provider || '').toUpperCase().includes(q)) && (!problems || suspicious(s) || s.excluded.length));
  const off = stationData.stations.filter(s => s.excluded.length).length;
  $('station-summary').textContent = `${stationData.stations.length} 站（即時 ${stationData.stations.filter(s => s.live).length}）· 停用 ${off} · 統計自最近 ${stationData.recent_events} 筆事件`;
  $('station-rows').replaceChildren(...rows.map(s => {
    const full = s.excluded.length === 3;
    const tr = node('tr', {class: s.excluded.length ? 'excluded' : ''});
    const state = node('span');
    state.append(node('span', {class:'hoshi-dot ' + (s.excluded.length ? 'off' : s.live ? 'live' : '')}), s.excluded.length ? (full ? '停用' : '停用 ' + s.excluded.join('')) : s.live ? '即時' : '近期');
    const flag = suspicious(s) ? node('span', {class:'hoshi-flag', title:'殘差大、剔除多或長期挑不到 P'}, ' ⚑') : '';
    const id = node('span'); id.append(s.id, flag);
    const rule = instrumentRule(s.id);
    const action = node('td');
    if (rule && !s.excluded.length) {
      const button = node('button', {type:'button', class:'danger', 'aria-label':`停用測站 ${s.id}`}, '停用');
      button.onclick = () => disableStation(s);
      action.append(button);
    } else {
      for (const own of s.admin_rules) {
        const button = node('button', {type:'button', title:own, 'aria-label':`恢復規則 ${own}`}, s.admin_rules.length > 1 ? '恢復 ' + own : '恢復');
        button.onclick = () => setRule(own, false);
        action.append(button);
      }
      if (!s.admin_rules.length && s.excluded.length) action.append(node('span', {class:'muted small'}, '.env'));
    }
    tr.append(cell(state), cell(id), cell(s.provider || '—'), cell(s.events), cell(s.picked), cell(`${s.used} / ${s.rejected}`), cell(s.median_abs_residual_s === null ? '—' : fmt(s.median_abs_residual_s, 2) + ' s'), cell(s.median_snr === null ? '—' : fmt(s.median_snr, 1)), action);
    return tr;
  }));
  if (!rows.length) $('station-rows').append(emptyRow(9, '沒有符合條件的測站。'));
}
async function disableStation(station) {
  const reason = await confirmAction({
    title: '停用測站？',
    subject: station.id,
    text: '此儀器將不再參與挑相、定位、規模、極性與機制計算，立即對之後的計算生效；可隨時恢復。',
    action: '停用測站',
  });
  if (reason !== null) await setRule(instrumentRule(station.id), true, reason);
}
async function setRule(rule, excluded, reason = '') {
  if (busy) return;
  busy = true;
  try {
    renderStations(await api('stations/exclusions', {method:'PUT', body:JSON.stringify({rule, excluded, reason})}));
    message(excluded ? `已停用 ${rule}。` : `已恢復 ${rule}。`);
    return true;
  } catch (error) {
    fail(error);
    return false;
  } finally {
    busy = false;
  }
}
$('rule-form').onsubmit = async e => {
  e.preventDefault();
  if (await setRule($('rule-input').value.trim(), true, $('rule-reason').value.trim())) { $('rule-input').value = ''; $('rule-reason').value = ''; }
};
$('station-search').oninput = stationRows;
$('station-problems').onchange = stationRows;

// ---- toolbar ----
$('filters').onsubmit = e => { e.preventDefault(); offset = 0; listing().catch(fail); };
$('refresh').onclick = () => {
  if (view === 'stations') loadStations().catch(fail);
  else if (view === 'logins') loginLog().catch(fail);
  else listing().then(() => selected ? openEvent(selected.id) : null).catch(fail);
};
$('prev').onclick = () => { offset = Math.max(0, offset - size); listing().catch(fail); };
$('next').onclick = () => { offset += size; listing().catch(fail); };

// ---- login ----
$('login-form').onsubmit = async e => {
  e.preventDefault(); $('login-submit').disabled = true; message('');
  try {
    const token = bridgeFrame ? bridgeToken : csrfWidget !== null ? window.turnstile.getResponse(csrfWidget) : '';
    const result = await api('login', {method:'POST', body:JSON.stringify({username:$('username').value, password:$('password').value, turnstile_token:token})});
    await signedIn(result);
  } catch (error) { fail(error); }
  finally {
    $('password').value = ''; $('login-submit').disabled = false;
    if (bridgeFrame) { bridgeToken = ''; bridgeFrame.contentWindow.postMessage({type:'hoshi-turnstile-reset'}, new URL(bridgeFrame.src).origin); }
    else if (csrfWidget !== null) window.turnstile.reset(csrfWidget);
  }
};
$('logout').onclick = async () => { try { await api('logout', {method:'POST', body:'{}'}); signedOut(); message('已安全登出。'); } catch (error) { fail(error); } };
async function init() {
  const config = await api('config');
  if (config.turnstile_required) {
    if (!config.turnstile_site_key) { $('login-submit').disabled = true; message('人機驗證尚未完成設定，請聯絡維護者。', true); return; }
    if (config.turnstile_frame_origin && config.turnstile_frame_origin !== location.origin) {
      bridgeFrame = document.createElement('iframe'); bridgeFrame.title = 'Cloudflare 人機驗證'; bridgeFrame.className = 'hoshi-captcha-frame';
      bridgeFrame.src = config.turnstile_frame_origin + '/hoshi/challenge?' + new URLSearchParams({parent_origin:location.origin}); $('captcha').append(bridgeFrame);
      window.addEventListener('message', event => { if (event.origin === config.turnstile_frame_origin && event.source === bridgeFrame.contentWindow && event.data?.type === 'hoshi-turnstile' && typeof event.data.token === 'string') bridgeToken = event.data.token; });
    } else {
      const script = document.createElement('script'); script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit'; script.async = true;
      script.onload = () => { csrfWidget = window.turnstile.render('#captcha', {sitekey:config.turnstile_site_key, action:'hoshi_login', theme:'dark'}); };
      script.onerror = () => message('人機驗證載入失敗，請重新整理。', true); document.head.append(script);
    }
  }
  try { await signedIn(await api('session')); }
  catch (error) { if (!error.message.includes('請先登入') && !error.message.includes('登入已到期')) fail(error); }
}
init().catch(fail);
