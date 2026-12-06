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
  hw_change:   { label: '名单变更', cls: 'ev-hw-change' },
  hw_write:    { label: '写表',     cls: 'ev-hw-write' },
  hw_write_ok: { label: '写表成功', cls: 'ev-hw-ok' },
  hw_write_fail: { label: '写表失败', cls: 'ev-hw-fail' },
  hw_resume:   { label: '恢复硬件', cls: 'ev-hw-resume' },
  hw_arm:      { label: '故障注入', cls: 'ev-hw-arm' },
  frame:       { label: '直播帧',   cls: 'ev-frame' },
  config:      { label: '参数',     cls: 'ev-config' },
  system:      { label: '系统',     cls: 'ev-system' },
};

const FILTER_KINDS = {
  all: null,
  membership: new Set(['join', 'leave', 'leave-round']),
  query: new Set(['query', 'report', 'window_end']),
  verdict: new Set(['keep', 'stop', 'restore']),
  hardware: new Set(['hw_change', 'hw_write', 'hw_write_ok', 'hw_write_fail', 'hw_resume', 'hw_arm']),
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
  const hwSynced = !S.hw || S.hw.synced;
  grid.innerHTML = S.ports.map((p) => {
    const pgs = S.port_groups.filter((x) => x.port_id === p.id);
    const terms = S.terminals.filter((t) => t.port_id === p.id);
    const pills = pgs.map((pg) => {
      const m = pgMeta(pg);
      // 该端口-组当前在转发名单中时，标注本帧口径下的承载路径（全局同步策略）。
      let pathTag = '';
      if (pg.tracked && pg.forwarding) {
        pathTag = hwSynced
          ? '<i class="pg-path path-hw" title="硬件表已装当前名单，走硬件转发">HW</i>'
          : '<i class="pg-path path-sw" title="硬件表在途/失败/过时，本端口走软件兜底">SW</i>';
      }
      return `<span class="pg-pill ${m.cls}" title="${escapeHtml(pg.group_name)}">
        <span class="dot"></span>${escapeHtml(m.text)}${pathTag}</span>`;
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
function pathBadge(d) {
  if (d.state !== 'delivered' || !d.path) return '';
  if (d.path === 'hardware') {
    return '<span class="path-badge path-hw" title="硬件按已装名单转发本帧这一份">⚙ 硬件</span>';
  }
  return '<span class="path-badge path-sw" title="硬件表未就位，软件按当前名单兜底送一份">⇄ 软件</span>';
}

function framePathSummary(frame) {
  const ps = frame.path_summary || { hardware: 0, software: 0 };
  if (!frame.delivered_ports) return '<span class="frame-path-sum path-none">无送达端口</span>';
  const parts = [];
  if (ps.hardware) parts.push(`<span class="fps-tag fps-hw">硬件 ×${ps.hardware}</span>`);
  if (ps.software) parts.push(`<span class="fps-tag fps-sw">软件 ×${ps.software}</span>`);
  return `<span class="frame-path-sum">本帧路径：${parts.join('')}</span>`;
}

function renderFrames() {
  const box = $('#frameResult');
  const hist = $('#frameHistory');
  if (!S.frames.length) {
    box.className = 'frame-result empty';
    box.innerHTML = '<div class="frame-empty-hint">尚未发送帧。选择组播组后点击按钮，可看到这一帧到达哪些交换机端口、哪些在线终端，以及每个端口这一份走<b>硬件</b>还是<b>软件</b>路径。</div>';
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
      ${framePathSummary(frame)}
    </div>
    <div class="delivery-grid">
      ${frame.deliveries.map((d) => {
        const dCls = d.state === 'delivered' ? 'ok' : d.state;
        return `
        <div class="delivery ${dCls}">
          <div class="delivery-head">
            <span class="delivery-icon">${d.state === 'delivered' ? '✓' : d.state === 'stopped' ? '✕' : '–'}</span>
            <span class="delivery-port">${d.port_name} · ${escapeHtml(d.port_label)}<small>${escapeHtml(d.location)}</small></span>
            ${pathBadge(d)}
          </div>
          <div class="delivery-reason">${escapeHtml(d.reason)}</div>
          ${d.path_reason ? `<div class="delivery-path-reason ${d.path === 'hardware' ? 'is-hw' : 'is-sw'}">${escapeHtml(d.path_reason)}</div>` : ''}
          <div class="delivery-members">
            ${d.member_names.length
              ? d.member_names.map((n) => `<span class="member-chip">${escapeHtml(n)}</span>`).join('')
              : '<span class="member-none">当前无在线终端</span>'}
          </div>
        </div>`;
      }).join('')}
    </div>`;

  hist.hidden = false;
  hist.innerHTML = `<div class="frame-history-title">最近帧（点击回看投递路径）</div>` +
    S.frames.slice(0, 8).map((f) => {
      const ps = f.path_summary || {};
      const pathMini = f.delivered_ports
        ? `<span class="fh-path ${ps.software ? 'has-sw' : 'all-hw'}" title="硬件×${ps.hardware || 0} 软件×${ps.software || 0}">${ps.software ? `HW${ps.hardware || 0}/SW${ps.software}` : `HW${ps.hardware || 0}`}</span>`
        : '<span class="fh-path none">—</span>';
      return `
      <button type="button" class="frame-history-row ${f.id === frame.id ? 'is-selected' : ''}" data-frame="${f.id}">
        <span class="fh-id">${f.id}</span>
        <span class="fh-t">T+${Number(f.t).toFixed(1)}s</span>
        <span class="fh-group">${f.group_addr}</span>
        ${pathMini}
        <span class="fh-count ${f.delivered_ports >= f.candidate_ports ? 'good' : 'bad'}">${f.delivered_ports}/${f.candidate_ports} 端口</span>
      </button>`;
    }).join('');
}

/* --------------------------------------------------------------- 渲染：硬件写表 */
function hwKeyLabel(key) {
  const [pid, gid] = key.split('|');
  const p = S.ports.find((x) => x.id === pid);
  const g = S.groups.find((x) => x.id === gid);
  return `${p ? p.name : pid} · ${g ? g.addr : gid}`;
}

function hwChip(key, state) {
  // state: desired（当前名单）/ installed-ok / installed-extra / desired-missing
  const cls = {
    desired: 'hw-chip hw-chip-desired',
    'installed-ok': 'hw-chip hw-chip-installed ok',
    'installed-extra': 'hw-chip hw-chip-installed extra',
    'desired-missing': 'hw-chip hw-chip-desired missing',
  }[state] || 'hw-chip';
  const title = state === 'installed-extra'
    ? '硬件已装但当前名单已移除：等待写表删除'
    : state === 'desired-missing'
      ? '当前名单需要但硬件尚未装入：写表完成前走软件'
      : hwKeyLabel(key);
  return `<span class="${cls}" title="${escapeHtml(title)}">${escapeHtml(hwKeyLabel(key))}</span>`;
}

function renderHw() {
  if (!S.hw) return;
  const hw = S.hw;

  // 写表耗时输入（用户正在编辑时不覆盖）
  syncInputValue($('#cfgHwDuration'), hw.duration);

  // 故障注入按钮状态
  const armBtn = $('#failArmBtn');
  armBtn.classList.toggle('is-armed', !!hw.fail_armed);
  armBtn.setAttribute('aria-pressed', String(!!hw.fail_armed));
  armBtn.textContent = hw.fail_armed ? '⚡ 已注入：下一笔写表将失败（点击取消）' : '⚡ 指定下一笔写表失败';

  // 版本与计数
  $('#hwDesiredVer').textContent = `v${hw.desired_version}`;
  $('#hwInstalledVer').textContent = `v${hw.installed_version}`;
  $('#hwDesiredCount').textContent = `${hw.desired_keys.length} 条`;
  $('#hwInstalledCount').textContent = `${hw.installed_keys.length} 条`;

  const installedSet = new Set(hw.installed_keys);
  const desiredSet = new Set(hw.desired_keys);

  $('#hwDesiredChips').innerHTML = hw.desired_keys.length
    ? hw.desired_keys.map((k) => hwChip(k, installedSet.has(k) ? 'desired' : 'desired-missing')).join('')
    : '<span class="hw-empty">当前名单为空（所有相关端口均停转）</span>';
  $('#hwInstalledChips').innerHTML = hw.installed_keys.length
    ? hw.installed_keys.map((k) => hwChip(k, desiredSet.has(k) ? 'installed-ok' : 'installed-extra')).join('')
    : '<span class="hw-empty">硬件表为空</span>';

  // 差异摘要
  const diffParts = [];
  if (hw.pending_keys.length) {
    diffParts.push(`<span class="hw-diff-tag diff-add">待写入 ${hw.pending_keys.length}：${hw.pending_keys.map(hwKeyLabel).join('、')}</span>`);
  }
  if (hw.stale_keys.length) {
    diffParts.push(`<span class="hw-diff-tag diff-remove">待移除 ${hw.stale_keys.length}：${hw.stale_keys.map(hwKeyLabel).join('、')}</span>`);
  }
  $('#hwDiff').innerHTML = diffParts.length
    ? `<span class="hw-diff-label">名单差异：</span>${diffParts.join('')}`
    : '<span class="hw-diff-label">名单差异：</span><span class="hw-diff-tag diff-sync">已装名单与当前名单完全一致</span>';

  // 同步横幅
  const banner = $('#hwSyncBanner');
  if (hw.synced) {
    const resume = hw.last_resume_t != null
      ? `最近一次恢复硬件转发：<b>T+${Number(hw.last_resume_t).toFixed(1)}s</b>（${escapeHtml(hw.last_resume_clock || '')}），累计恢复 ${hw.resume_count} 次`
      : '初始硬件表即与当前名单一致，T+0 起各端口走硬件转发';
    banner.className = 'hw-sync-banner is-synced';
    banner.innerHTML = `<span class="hsb-icon">✓</span><div><b>硬件表已装好当前名单，数据路径 = 硬件转发</b><small>${resume}</small></div>`;
  } else if (hw.active_write) {
    const w = hw.active_write;
    banner.className = 'hw-sync-banner is-writing';
    banner.innerHTML = `<span class="hsb-icon hsb-spin">●</span><div>
      <b>写表 ${w.id} 进行中（第 ${w.attempt} 次 · ${escapeHtml(w.reason_text)}）</b>
      <small>目标 v${w.target_version} / ${w.target_count} 条；预计 T+${Number(w.finish_at).toFixed(1)}s（${escapeHtml(w.finish_clock)}）出结果；当前帧改走软件兜底</small>
    </div>`;
  } else {
    const failed = hw.writes.find((w) => w.status === 'failed');
    if (failed) {
      banner.className = 'hw-sync-banner is-failed';
      banner.innerHTML = `<span class="hsb-icon">✕</span><div>
        <b>写表 ${failed.id} 失败：硬件表保持旧名单，数据路径 = 软件兜底</b>
        <small>${escapeHtml(failed.error || '写入失败')}；可点下方「重试此笔」写入当前最新名单</small>
      </div>`;
    } else {
      banner.className = 'hw-sync-banner is-stale';
      banner.innerHTML = '<span class="hsb-icon">…</span><div><b>硬件已装名单过时，数据路径 = 软件兜底</b><small>等待下一笔写表完成后恢复硬件转发</small></div>';
    }
  }

  // 在途进度条（按虚拟时钟计算）
  const pw = $('#hwProgressWrap');
  if (hw.active_write) {
    const w = hw.active_write;
    const span = Math.max(0.001, w.finish_at - w.created_t);
    const pct = Math.max(2, Math.min(100, ((S.now - w.created_t) / span) * 100));
    const remain = Math.max(0, w.finish_at - S.now);
    pw.hidden = false;
    $('#hwProgressHead').innerHTML =
      `<span><b>${w.id}</b> 写表进度</span>` +
      `<span class="hw-progress-time">T+${Number(S.now).toFixed(1)}s → T+${Number(w.finish_at).toFixed(1)}s ｜ 剩余约 ${remain.toFixed(1)}s（虚拟）</span>`;
    $('#hwProgressBar').style.width = `${pct.toFixed(1)}%`;
  } else {
    pw.hidden = true;
    $('#hwProgressBar').style.width = '0%';
  }

  // 恢复时刻行（始终展示关键事实）
  const resumeRow = $('#hwResumeRow');
  if (hw.last_resume_t != null) {
    resumeRow.className = 'hw-resume-row is-done';
    resumeRow.innerHTML = `🕒 <span>恢复硬件转发时刻：<b>T+${Number(hw.last_resume_t).toFixed(1)}s</b> · ${escapeHtml(hw.last_resume_clock || '')}（第 ${hw.resume_count} 次追平）</span>`;
  } else if (hw.synced) {
    resumeRow.className = 'hw-resume-row is-done';
    resumeRow.innerHTML = '🕒 <span>恢复硬件转发时刻：<b>T+0.0s</b> · 08:00:00.0（初始表已装，无需追赶）</span>';
  } else {
    resumeRow.className = 'hw-resume-row is-pending';
    resumeRow.innerHTML = '🕒 <span>恢复硬件转发时刻：<b>尚未恢复</b>（当前由软件按当前名单送流）</span>';
  }

  // 重试最近失败按钮可用性
  const latestFailed = hw.writes.find((w) => w.status === 'failed');
  const retryBtn = $('#hwRetryLatestBtn');
  retryBtn.disabled = !latestFailed || !!hw.active_write;
  retryBtn.textContent = latestFailed
    ? `↻ 重试最近失败笔（${latestFailed.id}）`
    : '↻ 重试最近失败笔';

  // 写表记录（最新在前；W0000 基线精简展示）
  const log = $('#hwWriteLog');
  log.innerHTML = hw.writes.map((w) => {
    const statusCls = `wr-${w.status}`;
    const statusText = w.status === 'pending' ? '写表中' : w.status === 'success' ? '✓ 成功' : '✕ 失败';
    const attemptText = w.reason === 'baseline' ? '基线' : `第 ${w.attempt} 次`;
    const reasonMap = {
      baseline: '初始预装', stop: '停转后写表', restore: '入组恢复写表',
      catchup: '途中再变自动补发', retry: '失败后重试',
    };
    const timing = w.reason === 'baseline'
      ? 'T+0.0s 预装完成 · 4 条表项'
      : `发起 T+${Number(w.created_t).toFixed(1)}s · 结果 T+${w.result_t != null ? Number(w.result_t).toFixed(1) : '—'}s · 耗时 ${fmtNum(w.duration)}s · 目标 v${w.target_version} / ${w.target_count} 条`;
    const mid = w.mid_changes ? `<span class="wr-mid" title="写表在途期间当前名单又变化">⚠ 途中再变 ×${w.mid_changes}</span>` : '';
    const retryLink = w.retried_from ? `<span class="wr-retry-link">重试自 ${escapeHtml(w.retried_from)}</span>` : '';
    return `
      <div class="hw-write-row ${statusCls}">
        <div class="hw-wr-head">
          <span class="hw-wr-id">${w.id}</span>
          <span class="hw-wr-attempt">${attemptText}</span>
          <span class="hw-wr-reason" title="${escapeHtml(w.reason_text)}">${escapeHtml(reasonMap[w.reason] || w.reason)}</span>
          ${retryLink}${mid}
          <span class="hw-wr-status">${statusText}</span>
        </div>
        <div class="hw-wr-meta">${timing}</div>
        ${w.error ? `<div class="hw-wr-error">✕ ${escapeHtml(w.error)}</div>` : ''}
        ${w.status === 'failed' ? `<div class="hw-wr-actions"><button type="button" class="btn btn-sm btn-retry" data-hw-retry="${w.id}">↻ 重试此笔</button></div>` : ''}
      </div>`;
  }).join('');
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
  renderFrames();
  renderHw();
  renderRounds();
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
      const ps = f.path_summary || {};
      const pathText = f.delivered_ports
        ? `路径 硬件×${ps.hardware || 0}/软件×${ps.software || 0}`
        : '无送达端口';
      toast(`帧 ${f.id} 已发送：送达 ${f.delivered_ports}/${f.candidate_ports} 个相关端口，${pathText}`,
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

  // 硬件写表：应用写表耗时 H
  const applyHwCfg = async () => {
    const msg = $('#hwCfgMsg');
    const h = parseFloat($('#cfgHwDuration').value);
    if (Number.isNaN(h) || h < 0.2 || h > 30) {
      msg.textContent = '写表耗时需在 0.2 ~ 30 秒之间';
      msg.className = 'form-msg err';
      toast('硬件写表耗时需在 0.2 ~ 30 秒之间', 'err');
      if (S) $('#cfgHwDuration').value = S.hw.duration;
      return;
    }
    try {
      const data = await postAction('/api/config', { hw_write_duration: h });
      S = data.snapshot; renderAll();
      msg.textContent = '已应用，对之后新建的写表生效';
      msg.className = 'form-msg ok';
      setTimeout(() => { msg.textContent = ''; }, 2600);
      toast(`硬件写表耗时已设为 ${fmtNum(S.hw.duration)}s`, 'ok', 2200);
    } catch (e) {
      msg.textContent = e.message;
      msg.className = 'form-msg err';
      toast(e.message, 'err', 5000);
      if (S) $('#cfgHwDuration').value = S.hw.duration;
    }
  };
  $('#applyHwCfgBtn').addEventListener('click', applyHwCfg);
  $('#cfgHwDuration').addEventListener('keydown', (e) => { if (e.key === 'Enter') applyHwCfg(); });

  // 硬件写表：一次性故障注入开关
  $('#failArmBtn').addEventListener('click', async () => {
    const next = !(S && S.hw && S.hw.fail_armed);
    const btn = $('#failArmBtn');
    btn.disabled = true;
    try {
      const data = await api('/api/hw/fail-arm', { method: 'POST', body: { armed: next } });
      S = data.snapshot; renderAll();
      toast(next ? '已指定：下一笔写表完成时将失败' : '已取消写表失败注入', next ? 'err' : 'info', 3600);
    } catch (e) {
      toast(e.message, 'err');
    } finally {
      btn.disabled = false;
    }
  });

  // 硬件写表：重试（写表记录内的单笔按钮，事件委托）
  const doRetry = async (writeId) => {
    try {
      const body = writeId ? { write_id: writeId } : {};
      const data = await api('/api/hw/retry', { method: 'POST', body });
      S = data.snapshot; renderAll();
      toast(`已发起重试 ${data.write.id}（第 ${data.write.attempt} 次尝试，预计 T+${Number(data.write.finish_at).toFixed(1)}s 出结果）`, 'ok', 4200);
    } catch (e) {
      toast(e.message, 'err', 5000);
      if (S) renderHw();
    }
  };
  $('#hwWriteLog').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-hw-retry]');
    if (!btn) return;
    btn.disabled = true;
    doRetry(btn.dataset.hwRetry);
  });
  $('#hwRetryLatestBtn').addEventListener('click', () => doRetry(undefined));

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
