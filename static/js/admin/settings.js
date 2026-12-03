// Tab 4: 系统设置 (static/js/admin/settings.js)
// 对应规格 21.6、7.2（运行配置注册表）、7.3（环境变量锁定/密钥打码/热生效）、7.4（管理密钥说明）、12.8、13.5、18.2

// 注册表回退元数据（当后端返回简写字典或列表时补全标题与范围约束，严格对齐规格 7.2）
const FALLBACK_REGISTRY = [
  { key: 'DISCORD_BOT_TOKEN', type: 'str', secret: true, label: 'Discord Bot Token', help: '用于抓取频道与帖子消息图片；需开启 Message Content Intent', group: 'discord' },
  { key: 'PROXY_URL', type: 'str', secret: false, label: 'HTTP/SOCKS 代理地址 (PROXY_URL)', help: '例如 http://127.0.0.1:7890；留空表示直连不用代理（修改立即热生效）', group: 'discord' },
  { key: 'PUBLIC_BASE_URL', type: 'str', secret: false, label: '公开访问根地址 (PUBLIC_BASE_URL)', help: '分享页 OpenGraph 生成绝对链接用；留空则从当前请求头推断', group: 'discord' },
  { key: 'FETCH_INTERVAL_MINUTES', type: 'int', min: 5, max: 1440, secret: false, label: '自动抓取间隔（分钟）', help: '范围 5–1440，默认 30 分钟；保存后立即唤醒调度循环', group: 'discord' },
  { key: 'DOWNLOAD_CONCURRENCY', type: 'int', min: 1, max: 32, secret: false, label: '图片下载并发数', help: '范围 1–32，默认 8', group: 'discord' },
  { key: 'OPENAI_API_BASE', type: 'str', secret: false, label: 'OpenAI 兼容接口地址 (OPENAI_API_BASE)', help: '默认 https://api.openai.com/v1（修改立即替换客户端）', group: 'ai' },
  { key: 'OPENAI_API_KEY', type: 'str', secret: true, label: 'AI 接口密钥 (OPENAI_API_KEY)', help: '更新密钥后若 AI 池因鉴权失败处于暂停状态，将自动恢复运行', group: 'ai' },
  { key: 'OPENAI_MODEL', type: 'str', secret: false, label: '多模态模型名称 (OPENAI_MODEL)', help: '默认 gemini-2.5-pro', group: 'ai' },
  { key: 'AI_CONCURRENCY', type: 'int', min: 1, max: 16, secret: false, label: 'AI 分析并发数', help: '范围 1–16，默认 3；修改后立即调整并发信号量', group: 'ai' },
  { key: 'MAX_RETRY_ATTEMPTS', type: 'int', min: 1, max: 50, secret: false, label: '最大重试次数', help: '范围 1–50，默认 10；达到上限后标记为 failed', group: 'ai' },
  { key: 'SIMILAR_THRESHOLD', type: 'int', min: 0, max: 12, secret: false, label: '疑似重复显示阈值 (pHash 汉明距离)', help: '范围 0–12，默认 8；越小越严格', group: 'ai' },
  { key: 'PROMPT_SINGLE', type: 'text', secret: false, label: '单图分析提示词 (PROMPT_SINGLE)', help: '留空表示使用内置 app/prompts/single.md', group: 'prompts' },
  { key: 'PROMPT_MULTI', type: 'text', secret: false, label: '多图组分析提示词 (PROMPT_MULTI)', help: '留空表示使用内置 app/prompts/multi.md', group: 'prompts' },
];

export function createSettingsTab(container, ctx) {
  const { api, el, clearNode, errMsg, toast, confirmDialog, pollStatus } = ctx;

  const state = {
    items: [],
    promptMeta: {
      singleVersion: '',
      multiVersion: '',
      singleDefault: '',
      multiDefault: '',
    },
    inputsByKey: new Map(),
  };

  let discordTestBox = null;
  let aiTestBox = null;

  function mount() {
    container.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-set-action]');
      if (!btn) return;
      const action = btn.dataset.setAction;

      switch (action) {
        case 'save-all':
          handleSaveSettings(btn);
          break;
        case 'test-discord':
          handleTestDiscord(btn);
          break;
        case 'test-ai':
          handleTestAi(btn);
          break;
        case 'reset-prompt':
          handleResetPrompt(btn.dataset.kind);
          break;
        case 'reload':
          loadSettings();
          break;
        default:
          break;
      }
    });

    loadSettings();
  }

  function onActivate() {
    loadSettings();
  }

  function normalizeSettingsResponse(data) {
    const rawList = Array.isArray(data)
      ? data
      : Array.isArray(data?.items)
        ? data.items
        : Array.isArray(data?.settings)
          ? data.settings
          : null;

    const fallbackMap = new Map(FALLBACK_REGISTRY.map((f) => [f.key, f]));
    const normalized = [];

    if (rawList) {
      rawList.forEach((entry) => {
        if (!entry || !entry.key || String(entry.key).startsWith('_')) return;
        const fb = fallbackMap.get(entry.key) || {};
        normalized.push({
          key: entry.key,
          type: entry.type || fb.type || 'str',
          secret: Boolean(entry.secret ?? fb.secret),
          has_value: Boolean(entry.has_value ?? Boolean(entry.value)),
          label: entry.label || fb.label || entry.key,
          help: entry.help || fb.help || '',
          min: entry.min ?? fb.min,
          max: entry.max ?? fb.max,
          value: entry.value ?? '',
          locked: Boolean(entry.locked ?? entry.locked_by_env ?? entry.env_locked),
          lock_reason: entry.lock_reason || '由环境变量锁定',
          default_value: entry.default ?? entry.default_value ?? '',
          prompt_version: entry.prompt_version || '',
          group: fb.group || (entry.key.startsWith('PROMPT_') ? 'prompts' : 'other'),
        });
      });
    } else if (data && typeof data === 'object') {
      const valuesDict = data.settings && typeof data.settings === 'object' ? data.settings : data;
      const lockedSet = new Set(data.locked_keys || data.env_locked || []);
      FALLBACK_REGISTRY.forEach((fb) => {
        const rawVal = valuesDict[fb.key];
        const isObj = rawVal && typeof rawVal === 'object' && !Array.isArray(rawVal);
        const val = isObj ? rawVal.value ?? '' : rawVal ?? '';
        normalized.push({
          ...fb,
          value: val,
          has_value: Boolean(val),
          locked: isObj ? Boolean(rawVal.locked ?? rawVal.locked_by_env) : lockedSet.has(fb.key),
          lock_reason: '由环境变量锁定',
          default_value: isObj ? rawVal.default ?? '' : '',
          prompt_version: isObj ? rawVal.prompt_version ?? '' : '',
        });
      });
    }

    state.promptMeta = {
      singleVersion:
        data?.prompts?.single?.version ||
        data?.prompt_versions?.single ||
        data?.prompt_single_version ||
        normalized.find((x) => x.key === 'PROMPT_SINGLE')?.prompt_version ||
        '',
      multiVersion:
        data?.prompts?.multi?.version ||
        data?.prompt_versions?.multi ||
        data?.prompt_multi_version ||
        normalized.find((x) => x.key === 'PROMPT_MULTI')?.prompt_version ||
        '',
      singleIsCustom: Boolean(data?.prompts?.single?.is_custom),
      multiIsCustom: Boolean(data?.prompts?.multi?.is_custom),
      singleDefault:
        data?.prompts?.single?.default_content ||
        data?.default_prompts?.single ||
        normalized.find((x) => x.key === 'PROMPT_SINGLE')?.default_value ||
        '',
      multiDefault:
        data?.prompts?.multi?.default_content ||
        data?.default_prompts?.multi ||
        normalized.find((x) => x.key === 'PROMPT_MULTI')?.default_value ||
        '',
    };

    // 将内置默认提示词挂载到对应字段以便留空时预览占位提示
    normalized.forEach((item) => {
      if (item.key === 'PROMPT_SINGLE' && !item.default_value && state.promptMeta.singleDefault) {
        item.default_value = state.promptMeta.singleDefault;
      }
      if (item.key === 'PROMPT_MULTI' && !item.default_value && state.promptMeta.multiDefault) {
        item.default_value = state.promptMeta.multiDefault;
      }
    });

    state.items = normalized;
  }

  async function loadSettings() {
    clearNode(container);
    container.appendChild(el('div', { class: 'empty-state', text: '正在读取系统设置…' }));
    try {
      const data = await api.get('/api/admin/settings');
      normalizeSettingsResponse(data);
      renderSettingsForm();
    } catch (err) {
      clearNode(container);
      container.appendChild(el('div', { class: 'empty-state text-danger', text: `读取系统设置失败：${errMsg(err)}` }));
    }
  }

  function buildSettingField(item) {
    const badges = [];
    if (item.locked) {
      badges.push(el('span', { class: 'adm-badge adm-badge-warning', text: '由环境变量锁定' }));
    } else if (item.secret) {
      badges.push(
        el('span', {
          class: `adm-badge ${item.value ? 'adm-badge-success' : 'adm-badge-muted'}`,
          text: item.value ? `已配置 (${item.value})` : '未配置',
        })
      );
    }

    let inputEl;
    if (item.type === 'text') {
      inputEl = el('textarea', {
        class: 'adm-textarea adm-textarea-code',
        readonly: item.locked,
        placeholder: item.default_value ? `当前为空（使用内置默认提示词）：\n${String(item.default_value).slice(0, 220)}…` : '留空则使用内置默认提示词文件',
        text: item.value || '',
      });
    } else if (item.secret) {
      // C-02：secret 字段编辑框默认留空，留空保存表示不修改现有密钥
      inputEl = el('input', {
        type: 'password',
        class: 'adm-input',
        autocomplete: 'new-password',
        readonly: item.locked,
        placeholder: item.locked
          ? `由环境变量锁定 (${item.value || '****'})`
          : item.value
            ? `当前：${item.value}（留空保存表示不修改）`
            : '请输入新密钥',
        value: '',
      });
    } else if (item.type === 'int') {
      inputEl = el('input', {
        type: 'number',
        class: 'adm-input',
        readonly: item.locked,
        min: item.min,
        max: item.max,
        value: item.value !== undefined && item.value !== null ? String(item.value) : '',
      });
    } else {
      inputEl = el('input', {
        type: 'text',
        class: 'adm-input',
        readonly: item.locked,
        value: item.value !== undefined && item.value !== null ? String(item.value) : '',
      });
    }

    state.inputsByKey.set(item.key, { item, inputEl });

    return el('div', { class: 'form-field' }, [
      el('div', { class: 'form-field-head' }, [
        el('label', { class: 'field-label', style: 'margin:0;', text: `${item.label}` }),
        el('div', { style: 'display:flex; gap:6px; align-items:center;' }, [
          el('span', { class: 'text-muted mono text-xs', text: item.key }),
          ...badges,
        ]),
      ]),
      inputEl,
      item.help ? el('p', { class: 'form-help', text: item.help }) : null,
    ]);
  }

  function renderSettingsForm() {
    clearNode(container);
    state.inputsByKey.clear();

    const discordItems = state.items.filter((x) => x.group === 'discord');
    const aiItems = state.items.filter((x) => x.group === 'ai');
    const otherItems = state.items.filter((x) => x.group === 'other');
    const singlePrompt = state.items.find((x) => x.key === 'PROMPT_SINGLE');
    const multiPrompt = state.items.find((x) => x.key === 'PROMPT_MULTI');

    discordTestBox = el('div', { class: 'test-result-box', hidden: true });
    aiTestBox = el('div', { class: 'test-result-box', hidden: true });

    const topSaveBar = el('div', { class: 'panel-card', style: 'display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap;' }, [
      el('div', {}, [
        el('h3', { class: 'panel-title', text: '运行配置中心' }),
        el('p', { class: 'panel-subtitle', text: '所有运行配置保存后立即热生效；存在同名非空环境变量时自动锁定为只读' }),
      ]),
      el('div', { style: 'display:flex; gap:8px;' }, [
        el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-sm', dataset: { setAction: 'reload' }, text: '重新读取' }),
        el('button', { type: 'button', class: 'adm-btn adm-btn-primary adm-btn-sm', dataset: { setAction: 'save-all' }, text: '保存全部设置' }),
      ]),
    ]);

    const mainGrid = el('div', { class: 'settings-grid' }, [
      el('div', { class: 'panel-card', style: 'margin-bottom:0;' }, [
        el('div', { class: 'panel-header' }, [
          el('h3', { class: 'panel-title', text: 'Discord 抓取与网络' }),
          el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-sm', dataset: { setAction: 'test-discord' }, text: '测试 Discord 连接' }),
        ]),
        ...discordItems.map(buildSettingField),
        discordTestBox,
      ]),
      el('div', { class: 'panel-card', style: 'margin-bottom:0;' }, [
        el('div', { class: 'panel-header' }, [
          el('h3', { class: 'panel-title', text: 'AI 分析与查重参数' }),
          el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-sm', dataset: { setAction: 'test-ai' }, text: '测试 AI 接口' }),
        ]),
        ...aiItems.map(buildSettingField),
        ...otherItems.map(buildSettingField),
        aiTestBox,
      ]),
    ]);

    // 提示词卡片
    const promptsCard = el('div', { class: 'panel-card', style: 'margin-top:16px;' }, [
      el('div', { class: 'panel-header' }, [
        el('div', {}, [
          el('h3', { class: 'panel-title', text: 'AI 提示词模板编辑器' }),
          el('p', { class: 'panel-subtitle', text: '支持单图与多图组独立提示词；清空或点击“恢复默认”将回退到内置模板' }),
        ]),
      ]),
      el('div', { class: 'settings-grid' }, [
        singlePrompt
          ? el('div', {}, [
              el('div', { style: 'display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;' }, [
                el('span', {
                  class: 'adm-badge adm-badge-accent mono',
                  text: `单图当前版本: ${state.promptMeta.singleVersion || '默认'}`,
                }),
                el('button', {
                  type: 'button',
                  class: 'adm-btn adm-btn-secondary adm-btn-xs',
                  disabled: singlePrompt.locked,
                  dataset: { setAction: 'reset-prompt', kind: 'single' },
                  text: '恢复默认单图提示词',
                }),
              ]),
              buildSettingField(singlePrompt),
            ])
          : null,
        multiPrompt
          ? el('div', {}, [
              el('div', { style: 'display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;' }, [
                el('span', {
                  class: 'adm-badge adm-badge-accent mono',
                  text: `多图当前版本: ${state.promptMeta.multiVersion || '默认'}`,
                }),
                el('button', {
                  type: 'button',
                  class: 'adm-btn adm-btn-secondary adm-btn-xs',
                  disabled: multiPrompt.locked,
                  dataset: { setAction: 'reset-prompt', kind: 'multi' },
                  text: '恢复默认多图提示词',
                }),
              ]),
              buildSettingField(multiPrompt),
            ])
          : null,
      ]),
      el('div', { style: 'display:flex; justify-content:flex-end; margin-top:8px;' }, [
        el('button', { type: 'button', class: 'adm-btn adm-btn-primary', dataset: { setAction: 'save-all' }, text: '保存全部设置' }),
      ]),
    ]);

    // 规格 7.4 & 21.6：管理密钥修改方式说明
    const adminKeyNoticeCard = el('div', { class: 'panel-card' }, [
      el('h3', { class: 'panel-title', style: 'margin-bottom:8px;', text: '关于管理员密钥 (ADMIN_SECRET_KEY)' }),
      el('p', { class: 'text-secondary', style: 'margin:0; line-height:1.7;' }, [
        '出于安全隔离设计，管理后台本身不提供在线读取或修改管理员登录密钥的接口。如需更换管理员密钥，请任选以下方式之一后重启服务（重启后所有旧浏览器登录 Cookie 将自动失效）：',
      ]),
      el('ul', { class: 'text-secondary text-xs', style: 'margin:8px 0 0; padding-left:20px; line-height:1.8;' }, [
        el('li', { text: '方式一：在项目根目录 .env 文件或容器环境变量中设置 ADMIN_SECRET_KEY=你的强随机密钥，然后重启服务。' }),
        el('li', { text: '方式二：未设置环境变量时，直接修改数据目录下的 data/.admin_key 文件内容（或删除该文件让服务端下次启动时重新生成 32 字节随机密钥并在控制台打印），然后重启服务。' }),
      ]),
    ]);

    container.appendChild(topSaveBar);
    container.appendChild(mainGrid);
    container.appendChild(promptsCard);
    container.appendChild(adminKeyNoticeCard);
  }

  async function handleSaveSettings(btn) {
    const payload = {};
    for (const [key, { item, inputEl }] of state.inputsByKey.entries()) {
      if (item.locked) continue;
      const raw = inputEl.value;
      if (item.secret) {
        // C-02：保存时留空表示不修改
        if (raw.trim() !== '') {
          payload[key] = raw.trim();
        }
      } else if (item.type === 'int') {
        const n = Number(raw);
        if (Number.isNaN(n) || !Number.isInteger(n)) {
          toast(`${item.label} 必须为整数`, 'warning');
          inputEl.focus();
          return;
        }
        if ((item.min !== undefined && n < item.min) || (item.max !== undefined && n > item.max)) {
          toast(`${item.label} 超出允许范围 (${item.min}–${item.max})`, 'warning');
          inputEl.focus();
          return;
        }
        payload[key] = n;
      } else {
        payload[key] = item.type === 'text' ? raw : raw.trim();
      }
    }

    btn.disabled = true;
    try {
      await api.put('/api/admin/settings', payload);
      toast('系统设置已保存并立即生效', 'success');
      await loadSettings();
      pollStatus();
    } catch (err) {
      toast(`保存设置失败：${errMsg(err)}`, 'error');
    } finally {
      btn.disabled = false;
    }
  }

  // 规格 12.8：测试 Discord 连接与 Message Content Intent 检查
  async function handleTestDiscord(btn) {
    btn.disabled = true;
    discordTestBox.hidden = false;
    discordTestBox.className = 'test-result-box';
    discordTestBox.textContent = '正在连接 Discord API 验证 Bot 身份与权限…';
    try {
      const res = await api.post('/api/admin/settings/test-discord', {});
      const ok = res?.ok !== false && !res?.error;
      const botName = res?.bot_name || res?.username || res?.user || '';
      const hasIntent = res?.message_content_intent ?? res?.has_message_content_intent ?? true;

      const lines = [];
      if (ok) {
        lines.push(`[通过] Token 验证通过${botName ? ` · Bot: ${botName}` : ''}`);
      } else {
        lines.push(`[失败] 验证未通过：${res?.message || res?.error || '请检查 DISCORD_BOT_TOKEN 与代理设置'}`);
      }
      if (!hasIntent) {
        lines.push(
          '[警告] 未开启 MESSAGE CONTENT INTENT！请前往：Discord 开发者后台 → 你的应用 → Bot → Privileged Gateway Intents → 打开 MESSAGE CONTENT INTENT'
        );
      } else if (ok) {
        lines.push('[通过] Message Content Intent 已开启');
      }
      if (res?.message && ok) {
        lines.push(res.message);
      }
      discordTestBox.textContent = lines.join('\n');
    } catch (err) {
      discordTestBox.textContent = `[失败] Discord 连接测试失败：${errMsg(err)}`;
    } finally {
      btn.disabled = false;
    }
  }

  // 规格 13.5：测试 AI 接口
  async function handleTestAi(btn) {
    btn.disabled = true;
    aiTestBox.hidden = false;
    aiTestBox.textContent = '正在发送内置测试图请求 AI 模型（最长可能耗时数十秒）…';
    try {
      const res = await api.post('/api/admin/settings/test-ai', {});
      const ok = res?.ok !== false && res?.parsed !== false && !res?.error;
      const latency = res?.elapsed_ms != null
        ? `${res.elapsed_ms} ms`
        : res?.duration_s != null
          ? `${Number(res.duration_s).toFixed(2)} s`
          : res?.latency_ms != null
            ? `${res.latency_ms} ms`
            : '';
      const lines = [
        `${ok ? '[通过] AI 测试通过' : '[异常] AI 测试异常'}${latency ? `（耗时 ${latency}）` : ''}`,
      ];
      if (res?.message || res?.error) {
        lines.push(`说明：${res.message || res.error}`);
      }
      if (res?.result || res?.parsed_result || res?.raw) {
        const preview = res.result || res.parsed_result || res.raw;
        lines.push(`返回内容：${typeof preview === 'string' ? preview : JSON.stringify(preview, null, 2)}`);
      }
      aiTestBox.textContent = lines.join('\n');
    } catch (err) {
      aiTestBox.textContent = `[失败] AI 测试失败：${errMsg(err)}`;
    } finally {
      btn.disabled = false;
    }
  }

  async function handleResetPrompt(kind) {
    if (!['single', 'multi'].includes(kind)) return;
    const label = kind === 'single' ? '单图提示词' : '多图提示词';
    const ok = await confirmDialog({
      title: `恢复默认${label}`,
      message: `确定清空自定义的${label}并恢复为内置默认模板吗？`,
      confirmText: '恢复默认',
    });
    if (!ok) return;
    try {
      await api.post(`/api/admin/settings/prompts/${kind}/reset`, {});
      toast(`已恢复默认${label}`, 'success');
      loadSettings();
    } catch (err) {
      toast(`恢复默认提示词失败：${errMsg(err)}`, 'error');
    }
  }

  return {
    mount,
    onActivate,
  };
}
