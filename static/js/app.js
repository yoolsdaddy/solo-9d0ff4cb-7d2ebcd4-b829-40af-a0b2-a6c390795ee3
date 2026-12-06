/* ============ 教室 IPv4 组播离组演练台 · 前端逻辑（原生 JS，无依赖） ============ */
'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const KIND_META = {
  join:        { label: '入组',     cls: 'ev-join' },
  leave:       { label: '离组',     cls: 'ev-leave' },
  'leave-round': { label: '同轮离组', cls: 'ev-leave-round' },
  query:       { label: '查询',     cls: 'ev-query' },
  report:      { label: '回报',     cls: 'ev-report' },
  window_end:  { label: '窗口',     cls: 'ev-window_end' },
  keep:        { label: '继续送流', cls: 'ev-keep' },
  stop:        { label: '停转',     cls: 'ev-stop' },
  restore:     { label: '恢复',     cls: 'ev-restore' },
  frame:       { label: '直播帧',   cls: 'ev-frame' },
  config:      { label: '参数',     cls: 'ev-config' },
  system:      { label: '系统',     cls: 'ev-system' },
};

const FILTER_KINDS = {
  all: null,
  membership: new Set(['join', 'leave', 'leave-round']),
  query: new Set(['query', 'report', 'window_end']),
  verdict: new Set(['keep', 'stop', 'restore']),
  frame: new Set(['frame']),
};

let S = null;                 // 最近一次 /api/state 快照
let eventFilter = 'all';
let selectedFrameId = null;
let autoOn = false;
let autoTimer = null;
let autoBusy = false;
let focusKey = null;           // 重渲染后需要恢复焦点的延时输入框
let focusSel = { start: null, end: null };
let followTimeline = true;

// 数字去掉多余的 .0（3.0 -> "3"，2.6 -> "2.6"）
const fmtNum = (n) => {
  const v = Number(n);
  return Number.isInteger(v) ? String(v) : v.toFixed(1);
};

/* --------------------------------------------------------------- 网络 */
async function api(path, options = {}) {
  const res = await fetch(path, {
    method: options.method || 'GET',
    headers: { 'Content-Type': 'application/json' },
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch (_) {
    throw new Error(`服务器响应无法解析（HTTP ${res.status}）`);
  }
  if (!res.ok || data.ok === false) throw new Error(data.error || `请求失败（HTTP ${res.status}）`);
  return data;
}

async function refresh() {
  S = await api('/api/state');
  renderAll();
}

async function postAction(path, body) {
  const data = await api(path, { method: 'POST', body: body || {} });
  if (data.snapshot) { S = data.snapshot; renderAll(); }
  return data;
}

/* --------------------------------------------------------------- Toast */
function toast(message, type = 'info', ttl = 3600) {
  const stack = $('#toastStack');
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  const icon = type === 'ok' ? '✓' : type === 'err' ? '✕' : 'ℹ';
  el.innerHTML = `<span aria-hidden="true">${icon}</span><span></span>`;
  el.querySelector('span:last-child').textContent = message;
  stack.appendChild(el);
  setTimeout(() => {
    el.classList.add('leaving');
    setTimeout(() => el.remove(), 260);
  }, ttl);
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

/* --------------------------------------------------------------- 渲染：时钟 / 参数 */
function renderClock() {
  $('#clockT').textContent = `T+${Number(S.now).toFixed(1)}s`;
  $('#clockWall').textContent = S.clock_text;
  $('#clockPending').textContent = `待触发定时事件 ${S.pending_timers} 个`;
  syncInputValue($('#cfgWindow'), S.config.response_window);
  syncInputValue($('#cfgDeadline'), S.config.stop_deadline);
}

function syncInputValue(input, value) {
  if (document.activeElement !== input) input.value = String(value);
}

function renderGroups() {
  const sel = $('#frameGroup');
  const prev = sel.value;
  if (sel.options.length !== S.groups.length) {
    sel.innerHTML = S.groups
      .map((g) => `<option value="${g.id}">${g.addr} · ${escapeHtml(g.name)}</option>`)
      .join('');
  }
  if (prev && S.groups.some((g) => g.id === prev)) sel.value = prev;
}

/* --------------------------------------------------------------- 渲染：端口拓扑 */
function pgMeta(pg) {
  if (!pg.tracked) return { cls: 'pg-na', text: '无样例终端' };
  const r = pg.active_round || pg.last_round;
  if (pg.active_round) {
    return { cls: 'pg-check', text: `${pg.group_addr} · 核对中` };
  }
  if (!pg.forwarding) return { cls: 'pg-stop', text: `${pg.group_addr} · 已停转` };
  if (r && r.status === 'kept') return { cls: 'pg-ok', text: `${pg.group_addr} · 已核对转发` };
  return { cls: 'pg-ok', text: `${pg.group_addr} · 转发中` };
}

function renderPorts() {
  const grid = $('#portsGrid');
  grid.innerHTML = S.ports.map((p) => {
    const pgs = S.port_groups.filter((x) => x.port_id === p.id);
    const terms = S.terminals.filter((t) => t.port_id === p.id);
    const pills = pgs.map((pg) => {
      const m = pgMeta(pg);
      return `<span class="pg-pill ${m.cls}" title="${escapeHtml(pg.group_name)}"><span class="dot"></span>${escapeHtml(m.text)}</span>`;
    }).join('');

    const rows = terms.map((t) => {
      const g = S.groups.find((x) => x.id === t.group_id);
      const stateText = t.member ? '组内在线' : '已离组';
      return `
        <div class="terminal-row" data-terminal="${t.id}">
          <div class="term-main">
            <div class="term-name">
              <span class="term-status-dot ${t.member ? 'on' : 'off'}"></span>
              <span title="${escapeHtml(t.name)}">${escapeHtml(t.name)}</span>
            </div>
            <div class="term-meta">
              <span class="term-group-tag" style="color:${g.color}">${g.addr}</span>
              <span class="term-state-text ${t.member ? 'on' : 'off'}">${stateText}</span>
              <label class="term-delay" title="收到查询后延时多少秒回报">
                延时
                <input type="number" data-key="delay-${t.id}" data-tid="${t.id}"
                       min="0" max="30" step="0.1" value="${t.answer_delay.toFixed(1)}"
                       aria-label="${escapeHtml(t.name)}的应答延时（秒）">s
              </label>
            </div>
          </div>
          <div class="term-actions">
            <button type="button" class="btn btn-sm btn-join" data-action="join" data-tid="${t.id}"
                    ${t.member ? 'disabled' : ''}>入组</button>
            <button type="button" class="btn btn-sm btn-leave" data-action="leave" data-tid="${t.id}"
                    ${!t.member ? 'disabled' : ''}>离组</button>
          </div>
        </div>`;
    }).join('');

    return `
      <div class="port-card" data-port="${p.id}">
        <div class="port-head">
          <div class="port-title-row">
            <span class="port-name">${p.name}</span>
            <span class="port-label">${escapeHtml(p.label)}</span>
          </div>
          <div class="port-location">${escapeHtml(p.location)}</div>
          <div class="pg-pills">${pills}</div>
        </div>
        <div class="terminal-list">${rows}</div>
      </div>`;
  }).join('');

  // 自动推进等场景会整体重建端口 DOM：若用户正在编辑延时框，恢复焦点与光标
  if (focusKey) {
    const input = grid.querySelector(`input[data-key="${focusKey}"]`);
    if (input) {
      input.focus();
      if (focusSel.start != null && typeof input.setSelectionRange === 'function') {
        try { input.setSelectionRange(focusSel.start, focusSel.end ?? focusSel.start); } catch (_) {}
      }
    }
  }
}

/* --------------------------------------------------------------- 渲染：轮次时刻 */
function outcomeBadge(r) {
  if (r.status === 'verifying') return '<span class="badge badge-verifying">● 核对中</span>';
  if (r.status === 'kept') {
    const why = r.outcome === 'join' ? '核对期新入组 · 继续送流' : '成员已回报 · 继续送流';
    return `<span class="badge badge-kept">✓ ${why}</span>`;
  }
  return '<span class="badge badge-stopped">■ 无人回报 · 已停转</span>';
}

function renderRounds() {
  const panel = $('#roundsPanel');
  if (!S.rounds.length) {
    panel.innerHTML = '<div class="placeholder">还没有核对轮次。在左侧让某台终端「离组」，这里会出现本轮的首离起点、查询时刻、应答截止与停转时刻。</div>';
    return;
  }

  panel.innerHTML = [...S.rounds].reverse().map((r) => {
    const span = Math.max(0.001, r.stop_at_t - r.start_t);
    const pct = (t) => Math.max(0, Math.min(100, ((t - r.start_t) / span) * 100));
    const winWidth = (r.response_window / r.stop_deadline) * 100;

    const markers = [
      `<span class="rb-marker m-start" style="left:0%" title="首条离组 / 查询时刻 ${r.query_clock}"></span>`,
      `<span class="rb-marker m-deadline" style="left:${pct(r.response_deadline).toFixed(2)}%" title="应答截止 ${r.response_deadline_clock}"></span>`,
    ];
    if (r.status === 'stopped' && r.stop_t != null) {
      markers.push(`<span class="rb-marker m-stop" style="left:100%" title="停转时刻 ${r.stop_clock}"></span>`);
    } else if (r.status === 'kept' && r.end_t != null) {
      markers.push(`<span class="rb-marker m-end" style="left:${pct(r.end_t).toFixed(2)}%" title="本轮结论时刻 ${r.end_clock}"></span>`);
    }

    const reports = r.reports.length
      ? r.reports.map((rp) => `<span class="report-chip ${rp.accepted ? 'accept' : 'reject'}"
            title="${escapeHtml(rp.terminal_name)} 计划延时 ${rp.delay}s${rp.reason ? '；原因：' + rp.reason : ''}">
          ${escapeHtml(rp.terminal_name)} @${Number(rp.t).toFixed(1)}s ${rp.accepted ? '✓有效' : '✗无效'}</span>`).join('')
      : '<span class="member-none">暂无回报事件</span>';

    const leaves = r.leaves.map((lf) =>
      `<span class="leaf-chip" title="${escapeHtml(lf.terminal_name)}">离组 ${escapeHtml(lf.terminal_name)} @${Number(lf.t).toFixed(1)}s</span>`).join('');

    return `
    <article class="round-card status-${r.status}">
      <div class="round-head">
        <span class="round-id">${r.id}</span>
        <span class="round-title">${escapeHtml(r.port_name)} · ${escapeHtml(r.port_label)} ／
          <span class="addr">${r.group_addr}</span> ${escapeHtml(r.group_name)}</span>
        ${outcomeBadge(r)}
      </div>
      <div class="round-times">
        <div class="rt-item">
          <label>首条离组（本轮起点 t0）</label>
          <b>${Number(r.start_t).toFixed(1)}s</b><span>${r.start_clock}</span>
        </div>
        <div class="rt-item rt-query is-done">
          <label>📨 查询时刻（交换机发出）</label>
          <b>${Number(r.query_t).toFixed(1)}s</b><span>${r.query_clock}</span>
        </div>
        <div class="rt-item">
          <label>应答截止（W=${fmtNum(r.response_window)}s）</label>
          <b>${Number(r.response_deadline).toFixed(1)}s</b><span>${r.response_deadline_clock}</span>
        </div>
        <div class="rt-item">
          <label>停转时限（t0 + D=${fmtNum(r.stop_deadline)}s）</label>
          <b>${Number(r.stop_at_t).toFixed(1)}s</b><span>${r.stop_at_clock}</span>
        </div>
        <div class="rt-item ${r.status === 'stopped' ? 'rt-stop is-done' : ''}">
          <label>⏻ 实际停转时刻</label>
          <b>${r.stop_t != null ? Number(r.stop_t).toFixed(1) + 's' : '— 未停转'}</b>
          <span>${r.stop_clock || '端口仍在送流'}</span>
        </div>
        <div class="rt-item">
          <label>本轮结论时刻</label>
          <b>${r.end_t != null ? Number(r.end_t).toFixed(1) + 's' : '等待中…'}</b>
          <span>${r.end_clock || '核对进行中'}</span>
        </div>
      </div>
      <div class="round-bar-wrap">
        <div class="round-bar">
          <span class="rb-seg-window" style="width:${winWidth.toFixed(2)}%"></span>
          <span class="rb-seg-wait" style="left:${winWidth.toFixed(2)}%;right:0"></span>
          ${markers.join('')}
        </div>
        <div class="rb-legend">
          <span><i style="background:var(--info)"></i>首离/查询 t0</span>
          <span><i style="background:#60a5fa"></i>应答窗口 W</span>
          <span><i style="background:#f59e0b"></i>应答截止</span>
          <span><i style="background:#fbd9a3"></i>核对等待至 D</span>
          <span><i style="background:var(--danger)"></i>停转</span>
          <span><i style="background:var(--ok)"></i>保留结论</span>
        </div>
      </div>
      <div class="round-detail">
        <span class="detail-label">离组通知 ×${r.leave_count}：</span>${leaves}
      </div>
      <div class="round-detail" style="margin-top:6px">
        <span class="detail-label">成员回报：</span>${reports}
      </div>
    </article>`;
  }).join('');
}

/* --------------------------------------------------------------- 渲染：帧 */
function renderFrames() {
  const box = $('#frameResult');
  const hist = $('#frameHistory');
  if (!S.frames.length) {
    box.className = 'frame-result empty';
    box.innerHTML = '<div class="frame-empty-hint">尚未发送帧。选择组播组后点击按钮，可看到这一帧到达哪些交换机端口、哪些在线终端。</div>';
    hist.hidden = true;
    return;
  }

  const frame = S.frames.find((f) => f.id === selectedFrameId) || S.frames[0];
  selectedFrameId = frame.id;
  const total = frame.candidate_ports;
  const cls = frame.delivered_ports === total ? 'good' : 'partial';
  box.className = 'frame-result';
  box.innerHTML = `
    <div class="frame-summary">
      <span class="frame-id">${frame.id}</span>
      <span class="frame-meta">${escapeHtml(frame.group_addr)} · ${escapeHtml(frame.group_name)}</span>
      <span class="frame-meta">${Number(frame.t).toFixed(1)}s / ${frame.clock}</span>
      <span class="frame-meta">${escapeHtml(frame.payload)}</span>
      <span class="frame-count ${cls}">送达 ${frame.delivered_ports}/${total} 相关端口</span>
    </div>
    <div class="delivery-grid">
      ${frame.deliveries.map((d) => {
        const cls = d.state === 'delivered' ? 'ok' : d.state;
        return `
        <div class="delivery ${cls}">
          <div class="delivery-head">
            <span class="delivery-icon">${d.state === 'delivered' ? '✓' : d.state === 'stopped' ? '✕' : '–'}</span>
            <span class="delivery-port">${d.port_name} · ${escapeHtml(d.port_label)}<small>${escapeHtml(d.location)}</small></span>
          </div>
          <div class="delivery-reason">${escapeHtml(d.reason)}</div>
          <div class="delivery-members">
            ${d.member_names.length
              ? d.member_names.map((n) => `<span class="member-chip">${escapeHtml(n)}</span>`).join('')
              : '<span class="member-none">当前无在线终端</span>'}
          </div>
        </div>`;
      }).join('')}
    </div>`;

  hist.hidden = false;
  hist.innerHTML = `<div class="frame-history-title">最近帧（点击回看投递结果）</div>` +
    S.frames.slice(0, 8).map((f) => `
      <button type="button" class="frame-history-row ${f.id === frame.id ? 'is-selected' : ''}" data-frame="${f.id}">
        <span class="fh-id">${f.id}</span>
        <span class="fh-t">T+${Number(f.t).toFixed(1)}s</span>
        <span class="fh-group">${f.group_addr}</span>
        <span class="fh-count ${f.delivered_ports >= f.candidate_ports ? 'good' : 'bad'}">${f.delivered_ports}/${f.candidate_ports} 端口</span>
      </button>`).join('');
}

/* --------------------------------------------------------------- 渲染：时间线 */
function renderEvents() {
  const list = $('#eventList');
  const allowed = FILTER_KINDS[eventFilter];
  const events = S.events.filter((e) => !allowed || allowed.has(e.kind));
  list.innerHTML = events.map((e) => {
    const meta = KIND_META[e.kind] || { label: e.kind, cls: 'ev-system' };
    return `
      <div class="ev-row ${meta.cls}">
        <div class="ev-time"><b>${Number(e.t).toFixed(1)}s</b><span>${e.clock}</span></div>
        <span class="ev-tag">${meta.label}</span>
        <div class="ev-msg">${escapeHtml(e.message)}</div>
      </div>`;
  }).join('');
  if (followTimeline) list.scrollTop = list.scrollHeight;
}

/* --------------------------------------------------------------- 剧本按钮 */
function renderScenarios() {
  const wrap = $('#scenarioList');
  if (wrap.children.length) return;
  wrap.innerHTML = S.scenarios.map((sc) => `
    <button type="button" class="scenario-btn" data-scenario="${sc.id}">
      <span class="sc-title"><span class="sc-play">▶</span>${escapeHtml(sc.title)}</span>
      <span class="sc-desc">${escapeHtml(sc.desc)}</span>
    </button>`).join('');
}

function renderAll() {
  if (!S) return;
  renderClock();
  renderGroups();
  renderPorts();
  renderRounds();
  renderFrames();
  renderEvents();
  renderScenarios();
  $('#healthBadge').classList.add('is-ok');
  $('#healthText').textContent = '引擎在线';
}

/* --------------------------------------------------------------- 剧本弹窗 */
const dialog = $('#scriptDialog');
function closeScriptDialog() {
  if (typeof dialog.close === 'function') {
    try { dialog.close(); return; } catch (_) { /* 落到属性兜底 */ }
  }
  dialog.removeAttribute('open');
}
function showScriptDialog(scenario) {
  $('#scriptDialogTitle').textContent = scenario.title;
  $('#scriptDialogDesc').textContent = scenario.desc;
  $('#scriptSteps').innerHTML = scenario.steps.map((st) => `
    <li>
      <span class="step-index">${st.i}</span>
      <div>
        <div class="step-title">${escapeHtml(st.title)}
          <span class="step-t">T+${Number(st.t).toFixed(1)}s · ${st.clock}</span>
        </div>
        <div class="step-detail">${escapeHtml(st.detail)}</div>
      </div>
    </li>`).join('');
  if (typeof dialog.showModal === 'function') {
    try { dialog.showModal(); } catch (_) { dialog.setAttribute('open', ''); }
  } else {
    dialog.setAttribute('open', '');
  }
}

/* --------------------------------------------------------------- 自动推进 */
function setAuto(on) {
  autoOn = on;
  const btn = $('#autoBtn');
  btn.classList.toggle('is-on', on);
  btn.setAttribute('aria-pressed', String(on));
  btn.textContent = on ? '⏸ 暂停自动推进' : '▶ 自动推进';
  if (on) autoLoop();
  else if (autoTimer) { clearTimeout(autoTimer); autoTimer = null; }
}

async function autoLoop() {
  if (!autoOn) return;
  if (!autoBusy) {
    autoBusy = true;
    try {
      const step = Math.min(60, Math.max(0.1, parseFloat($('#stepInput').value) || 1));
      const data = await api('/api/clock/advance', { method: 'POST', body: { seconds: step } });
      S = data.snapshot;
      renderAll();
    } catch (e) {
      toast(`自动推进失败：${e.message}`, 'err');
      setAuto(false);
    } finally {
      autoBusy = false;
    }
  }
  if (autoOn) autoTimer = setTimeout(autoLoop, 900);
}

/* --------------------------------------------------------------- 事件绑定 */
function bindEvents() {
  // 焦点跟踪（延时输入框重渲染保焦）
  document.addEventListener('focusin', (e) => {
    if (e.target.matches('input[data-key]')) {
      focusKey = e.target.dataset.key;
      focusSel = { start: e.target.selectionStart, end: e.target.selectionEnd };
    }
  });
  document.addEventListener('focusout', (e) => {
    if (e.target.matches('input[data-key]')) { focusKey = null; focusSel = { start: null, end: null }; }
  });
  $('#portsGrid').addEventListener('input', (e) => {
    if (e.target.matches('input[data-key]')) {
      focusSel = { start: e.target.selectionStart, end: e.target.selectionEnd };
    }
  });

  // 时间线跟随滚动
  const list = $('#eventList');
  list.addEventListener('scroll', () => {
    const nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 48;
    followTimeline = nearBottom;
  });

  // 参数应用
  const applyConfig = async () => {
    const msg = $('#cfgMsg');
    const w = parseFloat($('#cfgWindow').value);
    const d = parseFloat($('#cfgDeadline').value);
    try {
      const data = await postAction('/api/config', { response_window: w, stop_deadline: d });
      S = data.snapshot; renderAll();
      msg.textContent = '已应用，对新一轮核对生效';
      msg.className = 'form-msg ok';
      setTimeout(() => { msg.textContent = ''; }, 2600);
      toast(`参数已应用：应答 ${S.config.response_window}s / 停转 ${S.config.stop_deadline}s`, 'ok');
    } catch (e) {
      msg.textContent = e.message;
      msg.className = 'form-msg err';
      toast(e.message, 'err', 5000);
      if (S) { $('#cfgWindow').value = S.config.response_window; $('#cfgDeadline').value = S.config.stop_deadline; }
    }
  };
  $('#applyConfigBtn').addEventListener('click', applyConfig);
  ['#cfgWindow', '#cfgDeadline'].forEach((sel) => {
    $(sel).addEventListener('keydown', (e) => { if (e.key === 'Enter') applyConfig(); });
  });

  // 时钟
  $('#advStepBtn').addEventListener('click', () => {
    const step = Math.min(3600, Math.max(0, parseFloat($('#stepInput').value) || 0));
    postAction('/api/clock/advance', { seconds: step }).catch(() => {});
  });
  $('#adv1Btn').addEventListener('click', () => postAction('/api/clock/advance', { seconds: 1 }).catch(() => {}));
  $('#adv5Btn').addEventListener('click', () => postAction('/api/clock/advance', { seconds: 5 }).catch(() => {}));
  $('#advNextBtn').addEventListener('click', async () => {
    try {
      const data = await api('/api/clock/next', { method: 'POST' });
      if (!data.advanced) toast('当前没有待触发的定时事件（可先让终端离组）', 'info');
      S = data.snapshot; renderAll();
    } catch (e) { toast(e.message, 'err'); }
  });
  $('#autoBtn').addEventListener('click', () => setAuto(!autoOn));

  // 重置
  $('#resetBtn').addEventListener('click', async () => {
    if (!window.confirm('确定重置演练？所有入组/离组、时钟、轮次与帧记录都会恢复为初始样例。')) return;
    setAuto(false);
    selectedFrameId = null;
    try {
      const data = await api('/api/clock/reset', { method: 'POST' });
      S = data.snapshot; renderAll();
      toast('演练已重置为初始样例', 'ok');
    } catch (e) { toast(e.message, 'err'); }
  });

  // 端口卡片：入组 / 离组（事件委托）
  $('#portsGrid').addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const tid = btn.dataset.tid;
    const action = btn.dataset.action;
    btn.disabled = true;
    try {
      const data = await postAction(`/api/terminals/${encodeURIComponent(tid)}/${action}`, {});
      const t = S.terminals.find((x) => x.id === tid);
      if (action === 'leave') {
        const r = data.round;
        toast(`已发送离组通知${r ? `：本轮 ${r.id} 起点 T+${r.start_t.toFixed(1)}s，查询已发出` : ''}`, 'info', 4200);
      } else {
        toast(`「${t ? t.name : tid}」入组通知已处理`, 'ok');
      }
    } catch (err) {
      toast(err.message, 'err');
      if (S) renderPorts();
    }
  });

  // 终端应答延时（change / Enter 提交）
  $('#portsGrid').addEventListener('change', async (e) => {
    const input = e.target.closest('input[data-key]');
    if (!input) return;
    const tid = input.dataset.tid;
    const delay = parseFloat(input.value);
    if (Number.isNaN(delay) || delay < 0 || delay > 30) {
      toast('应答延时需在 0 ~ 30 秒之间', 'err');
      input.value = (S.terminals.find((t) => t.id === tid)?.answer_delay ?? 1.5).toFixed(1);
      return;
    }
    try {
      const data = await postAction(`/api/terminals/${encodeURIComponent(tid)}/delay`, { delay });
      S = data.snapshot; renderAll();
      toast(`应答延时已设为 ${delay.toFixed(1)}s（对之后的查询生效）`, 'ok', 2200);
    } catch (err) {
      toast(err.message, 'err');
    }
  });
  $('#portsGrid').addEventListener('keydown', (e) => {
    if (e.target.matches('input[data-key]') && e.key === 'Enter') e.target.blur();
  });

  // 发帧
  $('#sendFrameBtn').addEventListener('click', async () => {
    const groupId = $('#frameGroup').value;
    const btn = $('#sendFrameBtn');
    btn.disabled = true;
    try {
      const data = await api('/api/frame', { method: 'POST', body: { group_id: groupId } });
      S = data.snapshot;
      selectedFrameId = data.frame.id;
      renderAll();
      const f = data.frame;
      toast(`帧 ${f.id} 已发送：送达 ${f.delivered_ports}/${f.candidate_ports} 个相关端口`,
        f.delivered_ports === f.candidate_ports ? 'ok' : 'info', 4200);
    } catch (e) {
      toast(e.message, 'err');
    } finally {
      btn.disabled = false;
    }
  });

  // 帧历史回看
  $('#frameHistory').addEventListener('click', (e) => {
    const row = e.target.closest('[data-frame]');
    if (!row) return;
    selectedFrameId = row.dataset.frame;
    renderFrames();
    $$('.frame-history-row').forEach((r) => r.classList.toggle('is-selected', r.dataset.frame === selectedFrameId));
  });

  // 时间线过滤
  $('#eventFilter').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip[data-filter]');
    if (!chip) return;
    eventFilter = chip.dataset.filter;
    $$('#eventFilter .chip').forEach((c) => c.classList.toggle('is-active', c === chip));
    followTimeline = true;
    renderEvents();
  });

  // 剧本
  $('#scenarioList').addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-scenario]');
    if (!btn) return;
    const name = btn.dataset.scenario;
    btn.disabled = true;
    try {
      const data = await api(`/api/scenario/${encodeURIComponent(name)}`, { method: 'POST' });
      S = data.snapshot;
      selectedFrameId = null;
      renderAll();
      showScriptDialog(data.scenario);
      toast(`剧本「${data.scenario.title}」执行完成`, 'ok', 3000);
    } catch (err) {
      toast(err.message, 'err', 5000);
    } finally {
      btn.disabled = false;
    }
  });

  // 弹窗
  $('#scriptDialogClose').addEventListener('click', () => closeScriptDialog());
  $('#scriptDialogTimeline').addEventListener('click', () => {
    closeScriptDialog();
    eventFilter = 'all';
    $$('#eventFilter .chip').forEach((c) => c.classList.toggle('is-active', c.dataset.filter === 'all'));
    followTimeline = true;
    renderEvents();
    $('#eventList').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  });
  dialog.addEventListener('click', (e) => { if (e.target === dialog) closeScriptDialog(); });

  // 页面隐藏时暂停自动推进，避免后台堆积请求
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && autoOn) setAuto(false);
  });
}

/* --------------------------------------------------------------- 启动 */
(async function init() {
  bindEvents();
  try {
    await refresh();
    try {
      const health = await api('/api/health');
      $('#healthBadge').classList.toggle('is-ok', !!health.ok);
      $('#healthText').textContent = health.ok ? '引擎在线' : '引擎异常';
    } catch (_) { /* 状态接口已能反映 */ }
  } catch (e) {
    $('#healthBadge').classList.add('is-bad');
    $('#healthText').textContent = '无法连接';
    toast(`加载演练状态失败：${e.message}`, 'err', 6000);
  }
})();
