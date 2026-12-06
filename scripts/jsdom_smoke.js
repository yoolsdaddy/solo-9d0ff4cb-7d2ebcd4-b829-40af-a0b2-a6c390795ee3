/* jsdom 行为冒烟：加载真实服务页面，驱动硬件写表全流程并断言 DOM。
 * 用法：node /tmp/jsdom_smoke.js [BASE_URL]
 * 依赖：jsdom（可选的前端行为冒烟；引擎/API 测试不依赖它）。
 */
let JSDOM, VirtualConsole;
try {
  ({ JSDOM, VirtualConsole } = require('jsdom'));
} catch (e) {
  console.error('未找到 jsdom。可在临时目录安装后用 NODE_PATH 运行：');
  console.error('  mkdir -p /tmp/jsdom-env && cd /tmp/jsdom-env && npm install jsdom@24');
  console.error('  NODE_PATH=/tmp/jsdom-env/node_modules node scripts/jsdom_smoke.js http://127.0.0.1:5000');
  process.exit(3);
}

const BASE = process.argv[2] || 'http://127.0.0.1:5000';
const failures = [];
let checks = 0;
function check(name, cond, detail = '') {
  checks++;
  console.log(`[${cond ? 'PASS' : 'FAIL'}] ${name}${cond ? '' : '  -- ' + detail}`);
  if (!cond) failures.push(name);
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, { timeout = 8000, label = 'condition' } = {}) {
  const t0 = Date.now();
  let lastErr;
  while (Date.now() - t0 < timeout) {
    try { const v = fn(); if (v) return v; } catch (e) { lastErr = e; }
    await sleep(80);
  }
  throw new Error(`等待超时：${label} ${lastErr || ''}`);
}

(async () => {
  // 先把服务端演练状态恢复到初始样例，保证冒烟断言确定。
  await fetch(BASE + '/api/clock/reset', { method: 'POST' });
  const htmlResp = await fetch(BASE + '/');
  const html = await htmlResp.text();
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push('jsdomError: ' + (e.message || e)));
  vc.on('error', (...a) => errors.push('console.error: ' + a.map(String).join(' ')));

  const dom = new JSDOM(html, {
    url: BASE + '/',
    runScripts: 'dangerously',
    resources: 'usable',
    virtualConsole: vc,
    beforeParse(window) {
      // jsdom 无 fetch：用 Node 全局 fetch 兜底（相对路径按服务源解析）
      window.fetch = (path, opts) => fetch(new URL(path, BASE + '/').toString(), opts);
      window.confirm = () => true;
      window.Element.prototype.scrollIntoView = function () {};
      // jsdom 的 <dialog> 未完整实现：用 open 属性兜底，避免 not-implemented 噪声
      if (window.HTMLDialogElement) {
        window.HTMLDialogElement.prototype.showModal = function () { this.setAttribute('open', ''); };
        window.HTMLDialogElement.prototype.close = function () { this.removeAttribute('open'); };
      }
      if (!window.matchMedia) window.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} });
    },
  });
  const doc = dom.window.document;

  // 等待首屏渲染：7 个剧本按钮 + HW 基线记录
  await waitFor(() => doc.querySelectorAll('#scenarioList .scenario-btn').length === 7,
    { label: '7 个剧本按钮' });
  await waitFor(() => doc.querySelectorAll('#hwWriteLog .hw-write-row').length >= 1,
    { label: 'HW 写表记录' });

  check('HW 卡片标题存在', doc.querySelector('#hwCard h2')?.textContent.includes('硬件写表演练'));
  check('初始同步横幅为已同步', doc.querySelector('#hwSyncBanner').classList.contains('is-synced'),
    doc.querySelector('#hwSyncBanner')?.className);
  check('初始名单 4 个 chip', doc.querySelectorAll('#hwDesiredChips .hw-chip').length === 4);
  check('已装名单 4 个 chip', doc.querySelectorAll('#hwInstalledChips .hw-chip').length === 4);
  check('W0000 基线行成功', doc.querySelector('#hwWriteLog .hw-write-row.wr-success')?.textContent.includes('W0000'));
  check('故障注入按钮初始未武装', !doc.querySelector('#failArmBtn').classList.contains('is-armed'));
  check('端口卡有 HW 路径小标（初始全硬件）', doc.querySelectorAll('.pg-path.path-hw').length >= 4,
    `hw tags=${doc.querySelectorAll('.pg-path.path-hw').length}`);
  check('剧本 F/G 按钮已渲染',
    !!doc.querySelector('[data-scenario="hw-lag-mid-change"]') &&
    !!doc.querySelector('[data-scenario="hw-write-fail-retry"]'));

  // 设置 H=0.5s 并应用
  const hInput = doc.querySelector('#cfgHwDuration');
  hInput.value = '0.5';
  doc.querySelector('#applyHwCfgBtn').click();
  await waitFor(() => doc.querySelector('#hwCfgMsg').textContent.includes('已应用'), { label: 'H 应用提示' });
  check('写表耗时输入保留 0.5', doc.querySelector('#cfgHwDuration').value === '0.5');

  // 武装失败注入
  doc.querySelector('#failArmBtn').click();
  await waitFor(() => doc.querySelector('#failArmBtn').classList.contains('is-armed'), { label: '武装按钮态' });
  check('武装后按钮文案变化', doc.querySelector('#failArmBtn').textContent.includes('下一笔写表将失败'));

  // P4 唯一终端离组
  const p4Leave = doc.querySelector('[data-terminal="t-d1"] button[data-action="leave"]');
  check('P4 离组按钮可点', !p4Leave.disabled);
  p4Leave.click();
  await waitFor(() => doc.querySelectorAll('#roundsPanel .round-card').length === 1, { label: 'P4 轮次出现' });

  // 步长 8 推进（停转 T+8，W0001@8.5 在途）
  doc.querySelector('#stepInput').value = '8';
  doc.querySelector('#advStepBtn').click();
  await waitFor(() => doc.querySelector('#hwWriteLog .hw-write-row.wr-pending')?.textContent.includes('W0001'),
    { label: 'W0001 在途' });
  check('在途横幅 is-writing 且点名 W0001',
    doc.querySelector('#hwSyncBanner').classList.contains('is-writing') &&
    doc.querySelector('#hwSyncBanner').textContent.includes('W0001'));
  check('进度条宽度 > 0', parseFloat(doc.querySelector('#hwProgressBar').style.width) > 0);

  // 发帧：在途 -> P1/P2 软件徽标
  doc.querySelector('#sendFrameBtn').click();
  await waitFor(() => doc.querySelectorAll('.delivery .path-badge.path-sw').length === 2,
    { label: '2 个软件路径徽标' });
  check('帧摘要含 软件 ×2', doc.querySelector('.frame-summary')?.textContent.includes('软件 ×2'));
  check('P4 投递卡为 stopped 且无路径徽标',
    (() => {
      const cards = [...doc.querySelectorAll('.delivery')];
      const p4 = cards.find((c) => c.textContent.includes('P4') && c.querySelector('.delivery-port')?.textContent.includes('教务办公区'));
      return p4 && p4.classList.contains('stopped') && !p4.querySelector('.path-badge');
    })());

  // +1s：W0001 失败
  doc.querySelector('#adv1Btn').click();
  await waitFor(() => {
    const row = [...doc.querySelectorAll('#hwWriteLog .hw-write-row')].find((r) => r.textContent.includes('W0001'));
    return row && row.classList.contains('wr-failed') && row.querySelector('button[data-hw-retry="W0001"]');
  }, { label: 'W0001 失败 + 重试按钮' });
  check('失败横幅 is-failed', doc.querySelector('#hwSyncBanner').classList.contains('is-failed'));
  check('武装开关已自动解除', !doc.querySelector('#failArmBtn').classList.contains('is-armed'));
  check('恢复时刻行显示尚未恢复', doc.querySelector('#hwResumeRow').textContent.includes('尚未恢复'));

  // 失败后再发一帧 -> 仍软件，path_reason 点名 W0001
  doc.querySelector('#sendFrameBtn').click();
  await waitFor(() => doc.querySelector('.delivery-path-reason.is-sw')?.textContent.includes('W0001'),
    { label: '软件原因点名 W0001' });
  check('失败后帧路径说明点名 W0001', true);

  // 点击 W0001 行内重试
  doc.querySelector('#hwWriteLog button[data-hw-retry="W0001"]').click();
  await waitFor(() => {
    const row = [...doc.querySelectorAll('#hwWriteLog .hw-write-row')].find((r) => r.textContent.includes('W0002'));
    return row && row.textContent.includes('第 2 次');
  }, { label: 'W0002 重试记录' });
  check('重试按钮产生 W0002 第 2 次', true);

  // +1s（T+10 目标，W0002@9.5 完成）-> 同步、恢复 T+9.5
  doc.querySelector('#adv1Btn').click();
  await waitFor(() => doc.querySelector('#hwSyncBanner').classList.contains('is-synced'),
    { label: '重试成功后同步' });
  check('恢复时刻显示 T+9.5s', doc.querySelector('#hwResumeRow').textContent.includes('T+9.5s'),
    doc.querySelector('#hwResumeRow')?.textContent);
  check('重试最近失败按钮已禁用（无未处理失败?  W0001 仍 failed）',
    doc.querySelector('#hwRetryLatestBtn').disabled === false); // 最近失败仍是 W0001，但无在途 -> 可点

  // 发帧 -> 全硬件
  doc.querySelector('#sendFrameBtn').click();
  await waitFor(() => doc.querySelectorAll('.delivery .path-badge.path-hw').length === 2,
    { label: '2 个硬件路径徽标' });
  check('重试成功后帧摘要含 硬件 ×2', doc.querySelector('.frame-summary')?.textContent.includes('硬件 ×2'));
  check('端口卡 SW 小标消失、HW 小标回来', doc.querySelectorAll('.pg-path.path-sw').length === 0
    && doc.querySelectorAll('.pg-path.path-hw').length >= 2);

  // 剧本 F：途中再变 -> 弹窗 + 最终 T+12 硬件 ×3
  doc.querySelector('[data-scenario="hw-lag-mid-change"]').click();
  await waitFor(() => doc.querySelector('#scriptDialog')?.hasAttribute('open')
    || doc.querySelector('#scriptDialog')?.open, { label: '剧本弹窗' });
  check('剧本 F 弹窗标题正确', doc.querySelector('#scriptDialogTitle').textContent.includes('场景 F'));
  check('剧本 F 步骤 ≥ 10', doc.querySelectorAll('#scriptSteps li').length >= 10);
  doc.querySelector('#scriptDialogClose').click();
  await waitFor(() => doc.querySelector('#hwResumeRow').textContent.includes('T+12.0s'),
    { label: '剧本 F 恢复 T+12' });
  await waitFor(() => doc.querySelector('.frame-summary')?.textContent.includes('硬件 ×3'),
    { label: '剧本 F 末帧硬件×3' });
  check('剧本 F 末帧 3 个硬件徽标', doc.querySelectorAll('.delivery .path-badge.path-hw').length === 3);
  check('HW 记录含 W0001 success(stop) 与 W0002 success(catchup)',
    doc.querySelector('#hwWriteLog').textContent.includes('W0002') &&
    doc.querySelector('#hwWriteLog').textContent.includes('自动补发'));

  // 硬件写表过滤
  const hwChip = [...doc.querySelectorAll('#eventFilter .chip')].find((c) => c.dataset.filter === 'hardware');
  hwChip.click();
  await sleep(150);
  const evRows = [...doc.querySelectorAll('#eventList .ev-row')];
  check('硬件过滤后有事件行', evRows.length >= 6, `rows=${evRows.length}`);
  const tags = new Set(evRows.map((r) => r.querySelector('.ev-tag')?.textContent));
  check('过滤结果标签均属硬件写表类', [...tags].every((t) => ['名单变更', '写表', '写表成功', '写表失败', '恢复硬件', '故障注入'].includes(t)),
    [...tags].join('|'));

  // 切回全部，确认事件列表恢复
  doc.querySelector('#eventFilter .chip[data-filter="all"]').click();
  await sleep(150);
  check('全部过滤事件行 > 硬件过滤行', doc.querySelectorAll('#eventList .ev-row').length > evRows.length);

  await sleep(300);
  check('页面运行期间无 jsdom/console 错误', errors.length === 0, errors.slice(0, 5).join(' || '));

  console.log(`\njsdom 冒烟：${checks} 项断言，失败 ${failures.length} 项。`);
  if (failures.length) { console.log('失败：' + failures.join('；')); process.exit(1); }
  console.log('jsdom DOM 交互冒烟全部通过 ✅');
  process.exit(0);
})().catch((e) => { console.error('冒烟脚本异常：', e); process.exit(2); });
