/*
 * Always Allow 自动确认 —— 设置页逻辑
 * 配置模型即 UI：所有控件直接读写 state.draft，保存时整体写回 storage。
 */
(function () {
  'use strict';

  const Config = globalThis.AAConfig;
  const Core = globalThis.AACore;

  const state = {
    draft: null,
    dirty: false,
    selectedTabId: null,
    selfTabId: null,
    activePane: 'rules',
    openRuleIds: new Set()
  };

  const $ = function (id) { return document.getElementById(id); };

  /* ------------------------------------------------------------ DOM 助手 */

  function make(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  }

  function field(labelText, control, hint) {
    const row = make('div', 'field');
    const label = make('label', null, labelText);
    const box = make('div');
    box.appendChild(control);
    if (hint) box.appendChild(make('span', 'hint', hint));
    row.appendChild(label);
    row.appendChild(box);
    return row;
  }

  function textInput(getter, setter, placeholder) {
    const input = document.createElement('input');
    input.type = 'text';
    input.value = getter() == null ? '' : getter();
    input.placeholder = placeholder || '';
    input.addEventListener('input', function () {
      setter(input.value);
      markDirty();
    });
    return input;
  }

  function numberInput(getter, setter, min, max) {
    const input = document.createElement('input');
    input.type = 'number';
    input.value = getter() == null ? '' : getter();
    if (min != null) input.min = String(min);
    if (max != null) input.max = String(max);
    input.addEventListener('input', function () {
      const v = Number(input.value);
      setter(isNaN(v) ? 0 : v);
      markDirty();
    });
    return input;
  }

  function listInput(getter, setter, rows) {
    const ta = document.createElement('textarea');
    ta.rows = rows || 3;
    ta.value = (getter() || []).join('\n');
    ta.addEventListener('input', function () {
      setter(ta.value.split('\n').map(function (s) { return s.trim(); }).filter(Boolean));
      markDirty();
    });
    return ta;
  }

  function switchControl(getter, setter, small) {
    const wrap = make('label', small ? 'switch sm' : 'switch');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = !!getter();
    cb.addEventListener('change', function () {
      setter(cb.checked);
      markDirty();
    });
    wrap.appendChild(cb);
    wrap.appendChild(make('span', 'slider'));
    return { wrap: wrap, input: cb };
  }

  function settingToggleRow(title, desc, getter, setter) {
    const row = make('div', 'setting-row');
    const copy = make('div', 'setting-copy');
    copy.appendChild(make('span', 'setting-title', title));
    if (desc) copy.appendChild(make('span', 'setting-desc', desc));
    const sw = switchControl(getter, setter, false);
    row.appendChild(copy);
    row.appendChild(sw.wrap);
    return row;
  }

  function selectInput(options, getter, setter) {
    const sel = document.createElement('select');
    options.forEach(function (opt) {
      const o = document.createElement('option');
      o.value = opt[0];
      o.textContent = opt[1];
      sel.appendChild(o);
    });
    sel.value = getter();
    sel.addEventListener('change', function () {
      setter(sel.value);
      markDirty();
    });
    return sel;
  }

  /* --------------------------------------------------------------- 导航 / 状态 */

  function switchPane(paneId) {
    state.activePane = paneId;
    document.querySelectorAll('#sideNav .nav-item').forEach(function (btn) {
      btn.classList.toggle('active', btn.dataset.pane === paneId);
    });
    document.querySelectorAll('.pane').forEach(function (pane) {
      pane.classList.toggle('active', pane.id === 'pane-' + paneId);
    });
  }

  function markDirty() {
    state.dirty = true;
    const d = $('dirty');
    d.textContent = '有未保存修改';
    d.classList.add('on');
  }

  function markClean() {
    state.dirty = false;
    const d = $('dirty');
    d.textContent = '已同步';
    d.classList.remove('on');
  }

  let toastTimer = 0;
  function toast(text, ms) {
    const el = $('toast');
    el.textContent = text;
    el.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.hidden = true; }, ms || 2600);
  }

  function notifyBackground(payload) {
    try {
      const p = chrome.runtime.sendMessage(payload);
      if (p && typeof p.catch === 'function') p.catch(function () {});
    } catch (e) { /* 后台未唤醒时忽略 */ }
  }

  function showLog(obj, openDiagPane) {
    const wrap = $('consoleWrap');
    const el = $('log');
    if (wrap) wrap.hidden = false;
    el.textContent = typeof obj === 'string' ? obj : JSON.stringify(obj, null, 2);
    if (openDiagPane) switchPane('diagnostics');
  }

  /* --------------------------------------------------------- 目标标签页 */

  async function listTargetTabs() {
    const tabs = await chrome.tabs.query({});
    return (tabs || [])
      .filter(function (tab) {
        return tab && tab.id && tab.id !== state.selfTabId && tab.url && Config.isHttpUrl(tab.url);
      })
      .sort(function (a, b) {
        const at = a.lastAccessed || 0;
        const bt = b.lastAccessed || 0;
        if (at !== bt) return bt - at;
        return (b.active ? 1 : 0) - (a.active ? 1 : 0);
      });
  }

  function formatTabOption(tab) {
    const title = (tab.title || '网页').trim().slice(0, 32);
    const shortUrl = String(tab.url || '').replace(/^https?:\/\//i, '').slice(0, 42);
    return title + ' — ' + shortUrl;
  }

  async function refreshTargetTabs() {
    const sel = $('targetTab');
    if (!sel) return [];
    const tabs = await listTargetTabs();
    const prev = state.selectedTabId;

    sel.innerHTML = '';
    const autoOpt = document.createElement('option');
    autoOpt.value = '';
    autoOpt.textContent = tabs.length
      ? '自动选择（' + tabs.length + ' 个已授权标签页）'
      : '未检测到已打开的已授权标签页';
    sel.appendChild(autoOpt);

    let prevStillExists = false;
    tabs.forEach(function (tab) {
      const o = document.createElement('option');
      o.value = String(tab.id);
      o.textContent = formatTabOption(tab);
      sel.appendChild(o);
      if (prev && tab.id === prev) prevStillExists = true;
    });

    if (prevStillExists) {
      sel.value = String(prev);
    } else {
      state.selectedTabId = null;
      sel.value = '';
    }
    return tabs;
  }

  async function getTargetTab(rule) {
    const tabs = await listTargetTabs();
    if (!tabs.length) return null;

    if (state.selectedTabId) {
      const chosen = tabs.find(function (t) { return t.id === state.selectedTabId; });
      if (chosen) return chosen;
    }

    if (rule && rule.urlPatterns && rule.urlPatterns.length && Core) {
      const matched = tabs.find(function (t) { return Core.matchesUrl(t.url, rule.urlPatterns); });
      if (matched) return matched;
    }

    return tabs[0];
  }

  /* --------------------------------------------------------- 全局快捷开关 */

  function renderGlobal() {
    const box = $('globalBox');
    box.innerHTML = '';
    const d = state.draft;

    const items = [
      ['启用自动点击', function () { return d.enabled; }, function (v) { d.enabled = v; }],
      ['试运行模式', function () { return d.dryRun; }, function (v) { d.dryRun = v; }],
      ['调试日志', function () { return d.debug; }, function (v) { d.debug = v; }]
    ];

    items.forEach(function (item) {
      const row = make('label', 'quick-row');
      row.appendChild(make('span', null, item[0]));
      const sw = switchControl(item[1], item[2], true);
      row.appendChild(sw.wrap);
      box.appendChild(row);
    });
  }

  /* --------------------------------------------------------- 时序与限流 */

  const TIMING_GROUPS = [
    {
      title: '扫描与轮询',
      specs: [
        ['initialDelayMs', '首次扫描延迟', 'ms', 0, 60000, '页面加载后等待 SPA 渲染的时间'],
        ['mutationDebounceMs', 'DOM 变化防抖', 'ms', 0, 5000, '流式输出频繁更新 DOM 时的合并窗口'],
        ['minScanIntervalMs', '扫描最小间隔', 'ms', 0, 5000, '两次扫描之间的硬节流'],
        ['fastPollWindowMs', '快速轮询窗口', 'ms', 0, 300000, '页面刚打开时的高频捕捉窗口'],
        ['fastPollMs', '快速轮询间隔', 'ms', 50, 10000, '窗口期内的轮询频率'],
        ['idlePollMs', '空闲心跳间隔', 'ms', 200, 30000, '静默期的兜底检查周期']
      ]
    },
    {
      title: '点击校验与重试',
      specs: [
        ['verifyAfterClickMs', '点击后校验延迟', 'ms', 100, 10000, '点击后检查卡片是否消失的等待时间'],
        ['retryBackoffMs', '重试退避基数', 'ms', 0, 10000, '第 n 次重试等待 n × 该值'],
        ['maxAttempts', '最大点击尝试', '次', 1, 5, '同一按钮最多尝试次数（含首次）']
      ]
    },
    {
      title: '限流保护',
      specs: [
        ['maxClicksPerCard', '同卡片点击上限', '次', 1, 100, '按卡片文案指纹计数，防死循环'],
        ['cardWindowMs', '卡片计数窗口', 'ms', 1000, 600000, '同卡片计数的滑动时间窗'],
        ['minIntervalMs', '两次点击最小间隔', 'ms', 0, 60000, '全局节流，防止误连点'],
        ['maxClicksPerMinute', '每分钟点击上限', '次', 1, 300, '超出后自动暂停等待下个窗口']
      ]
    }
  ];

  function renderTiming() {
    const box = $('timingBox');
    box.innerHTML = '';
    const t = state.draft.timing;

    TIMING_GROUPS.forEach(function (group) {
      const panel = make('div', 'panel');
      panel.appendChild(make('div', 'panel-title-bar', group.title));
      const body = make('div', 'panel-body');
      const grid = make('div', 'timing-grid');

      group.specs.forEach(function (spec) {
        const key = spec[0];
        const item = make('div', 'timing-item');
        item.appendChild(make('label', null, spec[1]));

        const numWrap = make('div', 'num-wrap');
        numWrap.appendChild(numberInput(function () { return t[key]; }, function (v) { t[key] = v; }, spec[3], spec[4]));
        numWrap.appendChild(make('span', 'num-unit', spec[2]));
        item.appendChild(numWrap);
        item.appendChild(make('span', 'hint', spec[5]));
        grid.appendChild(item);
      });

      body.appendChild(grid);
      panel.appendChild(body);
      box.appendChild(panel);
    });
  }

  /* ------------------------------------------------------------ 安全策略 */

  function renderSafety() {
    const box = $('safetyBox');
    box.innerHTML = '';
    const s = state.draft.safety;

    const togglesPanel = make('div', 'panel');
    togglesPanel.appendChild(make('div', 'panel-title-bar', '行为护栏'));
    const list = make('div', 'setting-list');
    list.appendChild(settingToggleRow('必须位于容器内', '仅允许点击落在规则容器选择器内部的按钮，是防误触的第一道边界。',
      function () { return s.requireContainer; }, function (v) { s.requireContainer = v; }));
    list.appendChild(settingToggleRow('自动展开折叠卡片', '当授权卡片默认折叠时，先点击展开行再触发允许按钮。',
      function () { return s.autoExpand !== false; }, function (v) { s.autoExpand = v; }));
    list.appendChild(settingToggleRow('鼠标悬停时让路', '检测到指针正停留在目标按钮附近时暂停自动点击，避免与手动操作冲突。',
      function () { return s.skipIfUserHovering; }, function (v) { s.skipIfUserHovering = v; }));
    list.appendChild(settingToggleRow('后台标签页也点击', '开启后切走标签页仍会自动确认，且长输出把折叠卡片顶出视口时也会尝试展开。',
      function () { return !s.onlyWhenVisible; }, function (v) { s.onlyWhenVisible = !v; }));
    list.appendChild(settingToggleRow('页面保活（仅防冻结，默认关闭）', '仅阻止浏览器对后台标签页发送 freeze 事件。不再伪造 document.hidden / hasFocus，因此不会留下“页面在说谎”的指纹；默认关闭。',
      function () { return s.keepPageAwake === true; }, function (v) { s.keepPageAwake = v; }));
    list.appendChild(settingToggleRow('点击前高亮描边', '点击前给目标按钮叠加 500ms 蓝色轮廓，便于肉眼确认命中位置。',
      function () { return s.debugHighlight !== false; }, function (v) { s.debugHighlight = v; }));
    togglesPanel.appendChild(list);
    box.appendChild(togglesPanel);

    const rulesPanel = make('div', 'panel');
    rulesPanel.appendChild(make('div', 'panel-title-bar', '结构与文本校验'));
    const body = make('div', 'panel-body');

    const hoverWrap = make('div', 'num-wrap');
    hoverWrap.appendChild(numberInput(function () { return s.hoverWindowMs; }, function (v) { s.hoverWindowMs = v; }, 0, 10000));
    hoverWrap.appendChild(make('span', 'num-unit', 'ms'));
    body.appendChild(field('悬停让路窗口', hoverWrap, '指针离开按钮后等待多久恢复自动点击。'));

    const minBtnWrap = make('div', 'num-wrap');
    minBtnWrap.appendChild(numberInput(function () { return s.minCardButtons; }, function (v) { s.minCardButtons = v; }, 1, 10));
    minBtnWrap.appendChild(make('span', 'num-unit', '个'));
    body.appendChild(field('卡片最少按钮数', minBtnWrap, '按钮组内至少包含该数量按钮才视作授权确认卡片（语言无关）。'));

    body.appendChild(field('禁用词（每行一个）', listInput(function () { return s.denyKeywords; }, function (v) { s.denyKeywords = v; }, 5),
      '按钮文字命中任意禁用词即直接拒绝，优先级高于一切定位策略。'));
    body.appendChild(field('卡片文案要求（可选）', listInput(function () { return s.cardTextIncludes; }, function (v) { s.cardTextIncludes = v; }, 4),
      '留空表示纯结构判定（推荐，不随语言变化）；填写后支持普通子串或 re: 前缀正则。'));
    body.appendChild(field('文案匹配模式', selectInput(
      [['any', '任一命中（any）'], ['all', '全部命中（all）']],
      function () { return s.cardTextIncludesMode || 'any'; },
      function (v) { s.cardTextIncludesMode = v; }
    )));

    rulesPanel.appendChild(body);
    box.appendChild(rulesPanel);
  }

  /* --------------------------------------------------------------- 规则 */

  function renderRules() {
    const box = $('rulesBox');
    box.innerHTML = '';
    state.draft.rules.forEach(function (rule, idx) {
      box.appendChild(ruleCard(rule, idx));
    });
  }

  function ruleCard(rule, idx) {
    const details = make('details', 'rule');
    if (state.openRuleIds.has(rule.id)) details.open = true;
    details.addEventListener('toggle', function () {
      if (details.open) state.openRuleIds.add(rule.id);
      else state.openRuleIds.delete(rule.id);
    });

    const summary = make('summary');
    const sw = switchControl(
      function () { return rule.enabled !== false; },
      function (checked) {
        rule.enabled = checked;
        badge.className = 'badge ' + (checked ? 'on' : 'off');
        badge.textContent = checked ? '启用' : '停用';
      },
      true
    );
    sw.wrap.addEventListener('click', function (e) { e.stopPropagation(); });

    const nameSpan = make('span', 'rname', rule.name || '未命名规则');
    const badge = make('span', 'badge ' + (rule.enabled !== false ? 'on' : 'off'), rule.enabled !== false ? '启用' : '停用');
    const meta = make('span', 'meta', (rule.urlPatterns || []).join(' · ') || '未设置 URL');

    summary.appendChild(sw.wrap);
    summary.appendChild(nameSpan);
    summary.appendChild(badge);
    summary.appendChild(meta);
    details.appendChild(summary);

    const body = make('div', 'rule-body');

    body.appendChild(field('规则名称', textInput(function () { return rule.name; }, function (v) {
      rule.name = v;
      nameSpan.textContent = v || '未命名规则';
    }, '例如：Google Gemini · 工具确认卡片')));

    body.appendChild(field('URL 匹配（每行一条）', listInput(function () { return rule.urlPatterns; }, function (v) {
      rule.urlPatterns = v;
      meta.textContent = v.join(' · ') || '未设置 URL';
    }, 3), '支持通配 https://example.com/*、前缀或 re: 正则。非 Gemini 站点请点击下方「授权站点」授予访问权限。'));

    body.appendChild(field('容器选择器（每行一条）', listInput(function () { return rule.containerSelectors; }, function (v) {
      rule.containerSelectors = v;
    }, 2), '按钮必须落在这些容器内才允许点击。Gemini 默认使用 remy-confirmation-card-v2。'));

    const stTitle = make('div', 'field');
    stTitle.appendChild(make('label', null, '定位策略'));
    const stWrap = make('div');
    const stBox = make('div', 'strategies');
    stWrap.appendChild(stBox);
    stWrap.appendChild(make('span', 'hint', '按从上到下优先级依次尝试，取第一个通过所有安全校验的按钮。'));
    stTitle.appendChild(stWrap);
    body.appendChild(stTitle);

    renderStrategies(stBox, rule);

    const foot = make('div', 'rule-foot');

    const addSt = make('button', 'btn subtle mini', '+ 添加策略');
    addSt.type = 'button';
    addSt.addEventListener('click', function () {
      rule.strategies.push({
        id: Config.uid('s'),
        type: 'text',
        matchMode: 'exact',
        value: '',
        scope: '',
        enabled: true
      });
      renderStrategies(stBox, rule);
      markDirty();
    });

    const testBtn = make('button', 'btn subtle mini', '测试此规则');
    testBtn.type = 'button';
    testBtn.addEventListener('click', function () { testRule(rule); });

    const pickBtn = make('button', 'btn subtle mini', '拾取页面按钮');
    pickBtn.type = 'button';
    pickBtn.addEventListener('click', function () { pickForRule(rule); });

    const permBtn = make('button', 'btn subtle mini', '授权站点');
    permBtn.type = 'button';
    permBtn.addEventListener('click', function () { requestPermission(rule); });

    const delBtn = make('button', 'btn subtle mini danger', '删除规则');
    delBtn.type = 'button';
    delBtn.addEventListener('click', function () {
      if (!confirm('确定删除规则「' + (rule.name || '未命名') + '」？')) return;
      state.draft.rules.splice(idx, 1);
      renderRules();
      markDirty();
    });

    foot.appendChild(addSt);
    foot.appendChild(testBtn);
    foot.appendChild(pickBtn);
    foot.appendChild(permBtn);
    foot.appendChild(make('span', 'spacer'));
    foot.appendChild(delBtn);

    body.appendChild(foot);
    details.appendChild(body);
    return details;
  }

  const STRATEGY_TYPES = [
    ['card-last', '卡片最右（不分语言）'],
    ['text', '文字（text）'],
    ['css', '选择器（css）'],
    ['aria', '无障碍（aria）']
  ];

  const MATCH_MODES = [
    ['exact', '精确'],
    ['contains', '包含'],
    ['regex', '正则']
  ];

  function renderStrategies(container, rule) {
    container.innerHTML = '';

    const head = make('div', 'strategy-head');
    ['类型', '匹配方式', '值 / 选择器', '作用域（可选）', '启用', ''].forEach(function (t) {
      head.appendChild(make('span', null, t));
    });
    container.appendChild(head);

    rule.strategies.forEach(function (st, i) {
      const row = make('div', 'strategy');

      const typeSel = selectInput(STRATEGY_TYPES,
        function () { return st.type || 'text'; },
        function (v) {
          st.type = v;
          syncStrategyInputs();
        });
      row.appendChild(typeSel);

      const modeSel = selectInput(MATCH_MODES,
        function () { return st.matchMode || 'exact'; },
        function (v) { st.matchMode = v; });
      row.appendChild(modeSel);

      const valueInput = document.createElement('input');
      valueInput.type = 'text';
      valueInput.value = st.value || '';
      valueInput.addEventListener('input', function () { st.value = valueInput.value; markDirty(); });
      row.appendChild(valueInput);

      const scopeInput = document.createElement('input');
      scopeInput.type = 'text';
      scopeInput.value = st.scope || '';
      scopeInput.placeholder = '限定范围选择器';
      scopeInput.addEventListener('input', function () { st.scope = scopeInput.value; markDirty(); });
      row.appendChild(scopeInput);

      function syncStrategyInputs() {
        const isCardLast = (st.type || 'text') === 'card-last';
        const isCss = (st.type || 'text') === 'css';
        modeSel.disabled = isCardLast || isCss;
        modeSel.title = isCardLast ? 'card-last 策略按结构定位，无需匹配方式' : (isCss ? 'CSS 选择器不使用文本匹配方式' : '');
        valueInput.disabled = isCardLast;
        valueInput.title = isCardLast ? 'card-last 策略自动取卡片最右侧按钮，无需填写值' : '';
        valueInput.placeholder = isCardLast
          ? '自动取卡片最右侧按钮'
          : (isCss ? '.button-group button.primary' : 'Always allow');
        scopeInput.disabled = isCardLast;
        scopeInput.title = isCardLast ? 'card-last 策略使用上方容器选择器作为范围' : '';
      }
      syncStrategyInputs();

      const on = document.createElement('input');
      on.type = 'checkbox';
      on.checked = st.enabled !== false;
      on.title = '启用该策略';
      on.addEventListener('change', function () { st.enabled = on.checked; markDirty(); });
      row.appendChild(on);

      const ops = make('div', 'ops');
      const up = make('button', 'icon-btn', '↑');
      up.type = 'button';
      up.title = '上移（提高优先级）';
      up.addEventListener('click', function () {
        if (i === 0) return;
        rule.strategies.splice(i - 1, 0, rule.strategies.splice(i, 1)[0]);
        renderStrategies(container, rule);
        markDirty();
      });
      const down = make('button', 'icon-btn', '↓');
      down.type = 'button';
      down.title = '下移';
      down.addEventListener('click', function () {
        if (i === rule.strategies.length - 1) return;
        rule.strategies.splice(i + 1, 0, rule.strategies.splice(i, 1)[0]);
        renderStrategies(container, rule);
        markDirty();
      });
      const del = make('button', 'icon-btn danger', '✕');
      del.type = 'button';
      del.title = '删除';
      del.addEventListener('click', function () {
        rule.strategies.splice(i, 1);
        renderStrategies(container, rule);
        markDirty();
      });
      ops.appendChild(up);
      ops.appendChild(down);
      ops.appendChild(del);
      row.appendChild(ops);

      container.appendChild(row);
    });
  }

  /* --------------------------------------------------------- 页面内测试 */

  async function ensureCoreInjected(tabId) {
    await chrome.scripting.executeScript({
      target: { tabId: tabId },
      files: ['src/content/core.js']
    });
  }

  async function testRule(rule, presetTab) {
    const tab = presetTab || (await getTargetTab(rule));
    if (!tab) {
      toast('找不到已打开的已授权标签页，请先打开目标页面或点「授权站点」');
      return;
    }
    try {
      await ensureCoreInjected(tab.id);
      const [out] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: function (rule, safety) {
          const C = globalThis.AACore;
          if (!C) return { error: 'core-not-loaded' };
          const res = C.findTarget(document, rule, safety);
          return {
            url: location.href,
            found: !!res.target,
            target: res.target ? {
              text: res.text,
              strategy: res.strategy && (res.strategy.id || res.strategy.type),
              path: C.describe(res.target),
              alternatives: res.alternatives || 0
            } : null,
            containers: res.containers,
            tried: res.tried,
            rejected: res.rejected.slice(0, 10).map(function (r) {
              return { path: r.path, reason: r.reason, strategy: r.strategy };
            })
          };
        },
        args: [JSON.parse(JSON.stringify(rule)), JSON.parse(JSON.stringify(state.draft.safety))]
      });
      showLog({ 目标标签页: tab.title || tab.url, rule: rule.name, 结果: out && out.result }, true);
      if (out && out.result && out.result.found) {
        toast('命中：' + (out.result.target.text || '按钮'));
      } else {
        toast('未命中，已切换到诊断输出');
      }
    } catch (e) {
      showLog('测试失败：' + (e && e.message ? e.message : e) +
        '\n\n请确认目标标签页已加载完成，且已通过「授权站点」授予该域名主机权限。', true);
    }
  }

  /* ------------------------------------------------------------- 元素拾取 */

  function pickElementInPage(timeoutMs) {
    return new Promise(function (resolve) {
      const OLD = document.getElementById('__aa_picker__');
      if (OLD) OLD.remove();

      const layer = document.createElement('div');
      layer.id = '__aa_picker__';
      layer.style.cssText = 'position:fixed;inset:0;z-index:2147483646;pointer-events:none;';

      const hl = document.createElement('div');
      hl.style.cssText = 'position:fixed;border:2px solid #0f62fe;background:rgba(15,98,254,.12);border-radius:4px;pointer-events:none;z-index:2147483647;transition:all .05s;';

      const tip = document.createElement('div');
      tip.style.cssText = 'position:fixed;left:50%;top:16px;transform:translateX(-50%);padding:8px 14px;background:#111827;color:#f9fafb;border-radius:7px;font:500 12.5px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;box-shadow:0 8px 24px rgba(0,0,0,.28);z-index:2147483647;pointer-events:none;';
      tip.textContent = '点击需要自动点击的按钮 · Esc 取消';

      layer.appendChild(hl);
      document.documentElement.appendChild(layer);
      document.documentElement.appendChild(tip);

      let done = false;

      function snapTarget(rawEl) {
        if (!rawEl) return null;
        return (rawEl.closest && rawEl.closest('button, [role="button"], a')) || rawEl;
      }

      function cssPath(el) {
        if (el.id && document.querySelectorAll('#' + CSS.escape(el.id)).length === 1) {
          return '#' + CSS.escape(el.id);
        }
        const parts = [];
        let node = el;
        let depth = 0;
        while (node && node.nodeType === 1 && depth < 6) {
          if (node.id && document.querySelectorAll('#' + CSS.escape(node.id)).length === 1) {
            parts.unshift('#' + CSS.escape(node.id));
            break;
          }
          let part = node.tagName.toLowerCase();
          const cls = Array.prototype.slice.call(node.classList || [])
            .filter(function (c) {
              return c && c.indexOf('_ngcontent') === -1 && c.indexOf('_nghost') === -1 &&
                c.indexOf('ng-') !== 0 && c.length < 32;
            })
            .slice(0, 2);
          if (cls.length) part += '.' + cls.map(function (c) { return CSS.escape(c); }).join('.');
          const parent = node.parentElement;
          if (parent) {
            const same = Array.prototype.slice.call(parent.children).filter(function (c) {
              return c.tagName === node.tagName;
            });
            if (same.length > 1) part += ':nth-of-type(' + (same.indexOf(node) + 1) + ')';
          }
          parts.unshift(part);
          node = parent;
          depth++;
        }
        return parts.join(' > ');
      }

      function cleanup() {
        done = true;
        document.removeEventListener('mousemove', onMove, true);
        document.removeEventListener('click', onClick, true);
        document.removeEventListener('keydown', onKey, true);
        document.removeEventListener('pointerdown', block, true);
        document.removeEventListener('mousedown', block, true);
        if (layer.parentNode) layer.parentNode.removeChild(layer);
        if (tip.parentNode) tip.parentNode.removeChild(tip);
      }

      function block(e) {
        e.preventDefault();
        e.stopPropagation();
      }

      function onMove(e) {
        const el = document.elementFromPoint(e.clientX, e.clientY);
        if (!el || el === layer || el === tip) return;
        const target = snapTarget(el);
        const r = target.getBoundingClientRect();
        hl.style.left = r.left + 'px';
        hl.style.top = r.top + 'px';
        hl.style.width = r.width + 'px';
        hl.style.height = r.height + 'px';
      }

      function onClick(e) {
        e.preventDefault();
        e.stopPropagation();
        if (done) return;
        const rawEl = document.elementFromPoint(e.clientX, e.clientY);
        const target = snapTarget(rawEl);
        if (!target) { cleanup(); resolve(null); return; }
        const card = (target.closest && target.closest('remy-confirmation-card-v2, [role="dialog"], [class*="confirmation"]')) || null;
        const result = {
          selector: cssPath(target),
          tag: target.tagName.toLowerCase(),
          text: (target.innerText || target.textContent || '').trim().slice(0, 60),
          aria: target.getAttribute ? (target.getAttribute('aria-label') || '') : '',
          cardText: card ? (card.innerText || '').trim().slice(0, 200) : ''
        };
        cleanup();
        resolve(result);
      }

      function onKey(e) {
        if (e.key === 'Escape') {
          cleanup();
          resolve(null);
        }
      }

      document.addEventListener('mousemove', onMove, true);
      document.addEventListener('click', onClick, true);
      document.addEventListener('keydown', onKey, true);
      document.addEventListener('pointerdown', block, true);
      document.addEventListener('mousedown', block, true);

      setTimeout(function () {
        if (done) return;
        cleanup();
        resolve(null);
      }, timeoutMs || 20000);
    });
  }

  async function pickForRule(rule) {
    const tab = await getTargetTab(rule);
    if (!tab) {
      toast('找不到已打开的已授权标签页，请先打开目标页面或点「授权站点」');
      return;
    }

    let selfTab = null;
    try {
      selfTab = await chrome.tabs.getCurrent();
    } catch (e) { /* ignore */ }

    try {
      if (tab.windowId != null) {
        try { await chrome.windows.update(tab.windowId, { focused: true }); } catch (e) { /* ignore */ }
      }
      await chrome.tabs.update(tab.id, { active: true });

      const [out] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: pickElementInPage,
        args: [20000],
        awaitPromise: true
      });
      const picked = out && out.result;

      if (selfTab && selfTab.id) {
        try {
          if (selfTab.windowId != null) await chrome.windows.update(selfTab.windowId, { focused: true });
          await chrome.tabs.update(selfTab.id, { active: true });
        } catch (e) { /* ignore */ }
      }

      if (!picked) {
        toast('已取消拾取');
        return;
      }

      const text = (picked.text || '').replace(/\s+/g, ' ').trim();
      if (text && text.length <= 30) {
        rule.strategies.push({
          id: Config.uid('s'),
          type: 'text',
          matchMode: 'exact',
          value: text,
          scope: '',
          enabled: true
        });
      }
      if (picked.aria && picked.aria.length <= 40 && picked.aria.toLowerCase() !== text.toLowerCase()) {
        rule.strategies.push({
          id: Config.uid('s'),
          type: 'aria',
          matchMode: 'exact',
          value: picked.aria,
          scope: '',
          enabled: true
        });
      }
      rule.strategies.push({
        id: Config.uid('s'),
        type: 'css',
        matchMode: 'exact',
        value: picked.selector,
        scope: '',
        enabled: true
      });
      renderRules();
      markDirty();
      showLog({ 目标标签页: tab.title || tab.url, 拾取结果: picked }, false);
      toast('已添加定位策略，记得点击「保存更改」');
    } catch (e) {
      showLog('拾取失败：' + (e && e.message ? e.message : e) + '\n\n请确认已为该站点点击「授权站点」授予访问权限。', true);
    }
  }

  /* --------------------------------------------------------------- 权限 */

  async function requestPermission(rule) {
    const origins = Array.from(new Set(
      (rule.urlPatterns || []).map(function (p) { return Config.toMatchPattern(p); }).filter(Boolean)
    ));
    if (!origins.length) {
      toast('该规则没有可用于授权的 http(s) URL 模式');
      return;
    }
    try {
      const granted = await chrome.permissions.request({ origins: origins });
      if (granted) {
        notifyBackground({ type: 'AA_RECONCILE', config: state.draft });
        await refreshTargetTabs();
        toast('已授权：' + origins.join(' , '));
      } else {
        toast('未授权，该站点的自动注入不会生效');
      }
    } catch (e) {
      toast('授权失败：' + (e && e.message ? e.message : e));
    }
  }

  /* --------------------------------------------------------- 导入 / 导出 */

  function exportConfig() {
    const blob = new Blob([JSON.stringify(state.draft, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'always-allow-config.json';
    a.click();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }

  function importConfig(file) {
    const reader = new FileReader();
    reader.onload = function () {
      try {
        const parsed = JSON.parse(String(reader.result));
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          toast('配置文件格式无效（需要 JSON 对象）');
          return;
        }
        state.draft = Config.sanitizeConfig(parsed);
        state.openRuleIds.clear();
        if (state.draft.rules[0]) state.openRuleIds.add(state.draft.rules[0].id);
        renderAll();
        markDirty();
        toast('已导入草稿，点击「保存更改」生效');
      } catch (e) {
        toast('JSON 解析失败');
      }
    };
    reader.readAsText(file);
  }

  /* ----------------------------------------------------------------- 保存 */

  async function save() {
    try {
      await Config.save(state.draft);
      notifyBackground({ type: 'AA_RECONCILE', config: state.draft });
      markClean();

      let hasPendingOrigin = false;
      for (const r of (state.draft.rules || [])) {
        if (!r || r.enabled === false) continue;
        for (const p of (r.urlPatterns || [])) {
          const mp = Config.toMatchPattern(p);
          if (!mp) continue;
          try {
            const ok = await chrome.permissions.contains({ origins: [mp] });
            if (!ok) { hasPendingOrigin = true; break; }
          } catch (e) { /* ignore */ }
        }
        if (hasPendingOrigin) break;
      }

      if (hasPendingOrigin) {
        toast('已保存（新站点请点对应规则的「授权站点」并刷新目标页生效）', 3600);
      } else {
        toast('已保存，已打开的页面会立刻热更新');
      }
    } catch (e) {
      toast('保存失败：' + (e && e.message ? e.message : e));
    }
  }

  /* ----------------------------------------------------------------- 渲染 */

  function renderAll() {
    renderGlobal();
    renderRules();
    renderTiming();
    renderSafety();
  }

  async function boot() {
    try {
      const selfTab = await chrome.tabs.getCurrent();
      state.selfTabId = selfTab && selfTab.id ? selfTab.id : null;
    } catch (e) { /* ignore */ }

    state.draft = await Config.load();
    if (state.draft.rules && state.draft.rules[0]) {
      state.openRuleIds.add(state.draft.rules[0].id);
    }
    renderAll();
    markClean();
    await refreshTargetTabs();

    document.querySelectorAll('#sideNav .nav-item').forEach(function (btn) {
      btn.addEventListener('click', function () {
        switchPane(btn.dataset.pane);
      });
    });

    $('targetTab').addEventListener('change', function () {
      const v = $('targetTab').value;
      state.selectedTabId = v ? Number(v) : null;
    });
    $('refreshTabs').addEventListener('click', function () {
      refreshTargetTabs().then(function (tabs) {
        toast('已刷新：找到 ' + tabs.length + ' 个已授权标签页');
      });
    });
    $('openTargetTop').addEventListener('click', function () {
      chrome.tabs.create({ url: 'https://gemini.google.com/app' });
    });

    window.addEventListener('focus', function () {
      refreshTargetTabs();
    });

    $('save').addEventListener('click', save);
    $('reset').addEventListener('click', function () {
      if (!confirm('恢复默认配置？当前自定义规则会被替换（点击「保存更改」前不会覆盖已保存配置）。')) return;
      state.draft = Config.clone(Config.DEFAULTS);
      state.openRuleIds.clear();
      if (state.draft.rules[0]) state.openRuleIds.add(state.draft.rules[0].id);
      renderAll();
      markDirty();
      toast('已恢复默认草稿，点击「保存更改」生效');
    });
    $('addRule').addEventListener('click', function () {
      const newId = Config.uid('rule');
      state.draft.rules.push({
        id: newId,
        name: '新站点规则',
        enabled: true,
        urlPatterns: ['https://example.com/*'],
        requireContainer: true,
        containerSelectors: ['[role="dialog"]'],
        strategies: [{
          id: Config.uid('s'),
          type: 'text',
          matchMode: 'exact',
          value: 'Always allow',
          scope: '',
          enabled: true
        }]
      });
      state.openRuleIds.add(newId);
      renderRules();
      markDirty();
    });

    $('testBtn').addEventListener('click', async function () {
      const tab = await getTargetTab(null);
      if (!tab) {
        toast('找不到已打开的已授权标签页，请先打开目标页面或点「授权站点」');
        return;
      }
      let picked = null;
      try {
        await ensureCoreInjected(tab.id);
        const [out] = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: function (rules) {
            const C = globalThis.AACore;
            const url = location.href;
            if (!C) return { url: url, id: null, note: 'core 未注入' };
            const hit = rules.filter(function (r) {
              return r.enabled !== false && C.matchesUrl(url, r.urlPatterns);
            })[0];
            return {
              url: url,
              id: hit ? hit.id : null,
              rules: rules.map(function (r) { return { name: r.name, patterns: r.urlPatterns }; })
            };
          },
          args: [JSON.parse(JSON.stringify(state.draft.rules))]
        });
        picked = out && out.result;
      } catch (e) {
        showLog('测试失败：' + (e && e.message ? e.message : e) +
          '\n\n请确认目标标签页为已加载完成的 Gemini 页面。', true);
        return;
      }

      const rule = picked && state.draft.rules.filter(function (r) { return r.id === picked.id; })[0];
      if (!rule) {
        showLog({ 结论: '目标页面没有命中任何启用规则的 URL 模式', url: picked && picked.url, 已配置规则: picked && picked.rules }, true);
        toast('目标页没有命中规则');
        return;
      }
      testRule(rule, tab);
    });

    $('copyLog').addEventListener('click', function () {
      const text = $('log').textContent || '';
      if (!text) return;
      navigator.clipboard.writeText(text).then(function () {
        toast('已复制诊断输出');
      }).catch(function () {
        toast('复制失败');
      });
    });

    $('openTarget').addEventListener('click', function () {
      chrome.tabs.create({ url: 'https://gemini.google.com/app' });
    });
    $('exportBtn').addEventListener('click', exportConfig);
    $('importFile').addEventListener('change', function (e) {
      const f = e.target.files && e.target.files[0];
      if (f) importConfig(f);
      e.target.value = '';
    });

    document.addEventListener('keydown', function (e) {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
        e.preventDefault();
        save();
      }
    });

    window.addEventListener('beforeunload', function (e) {
      if (!state.dirty) return;
      e.preventDefault();
      e.returnValue = '';
    });
  }

  boot();
})();
