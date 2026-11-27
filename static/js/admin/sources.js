// Tab 2: 来源与导入 (static/js/admin/sources.js)
// 对应规格 21.4、9.2 第4步、12.2、12.3、12.6、12.7、18.2 (admin_sources)

export function createSourcesTab(container, ctx) {
  const {
    api,
    el,
    clearNode,
    format,
    errMsg,
    toast,
    openModal,
    closeModal,
    confirmDialog,
    switchTab,
    pollStatus,
    setSourcesNoticeDot,
  } = ctx;

  const state = {
    tree: [],
    migrationNoticeIds: [],
    expandedForums: new Set(),
    uploadFiles: [],
    importTags: [],
    importMerge: false,
    importSpoiler: false,
    importNsfw: false,
    importResults: [],
  };

  let els = {};

  function mount() {
    clearNode(container);

    const migrationBox = el('div', { hidden: true });

    // 来源树面板
    const sourcesTableWrap = el('div', { class: 'adm-table-wrap' });
    const sourcesPanel = el('div', { class: 'panel-card' }, [
      el('div', { class: 'panel-header' }, [
        el('div', {}, [
          el('h3', { class: 'panel-title', text: 'Discord 监控来源' }),
          el('p', { class: 'panel-subtitle', text: '支持频道、独立帖子与 Forum 论坛父子继承；子帖开关灰色表示继承父论坛设置' }),
        ]),
        el('div', { style: 'display:flex; gap:6px; flex-wrap:wrap;' }, [
          el('button', { type: 'button', class: 'adm-btn adm-btn-primary adm-btn-sm', dataset: { srcAction: 'open-add-modal' }, text: '+ 批量添加来源' }),
          el('a', { href: '/api/admin/sources/export?format=txt', class: 'adm-btn adm-btn-secondary adm-btn-sm', target: '_blank', text: '导出 TXT' }),
          el('a', { href: '/api/admin/sources/export?format=json', class: 'adm-btn adm-btn-secondary adm-btn-sm', target: '_blank', text: '导出 JSON' }),
          el('button', { type: 'button', class: 'adm-btn adm-btn-ghost adm-btn-sm', dataset: { srcAction: 'refresh' }, text: '刷新' }),
        ]),
      ]),
      sourcesTableWrap,
    ]);

    // 导入区公共选项与三栏卡片
    const mergeRadioIndependent = el('input', { type: 'radio', name: 'import_merge_mode', value: 'false', checked: true });
    const mergeRadioGroup = el('input', { type: 'radio', name: 'import_merge_mode', value: 'true' });
    const spoilerCheck = el('input', { type: 'checkbox' });
    const nsfwCheck = el('input', { type: 'checkbox' });

    const importTagBox = el('div', { class: 'tag-editor-box', style: 'min-width: 240px; flex:1;' });
    const importTagInput = el('input', { type: 'text', placeholder: '可选初始标签（按回车添加）' });

    const fileInput = el('input', { type: 'file', multiple: true, accept: 'image/*', hidden: true });
    const dropzone = el('div', { class: 'dropzone', tabindex: '0' }, [
      el('div', { style: 'font-weight:600; margin-bottom:4px;', text: '拖入图片、点击选择文件，或在此处 Ctrl+V 粘贴剪贴板图片' }),
      el('div', { class: 'text-xs text-muted', text: '支持 JPEG / PNG / GIF / WebP / APNG / BMP / TIFF，单张 ≤ 30MB' }),
    ]);
    const selectedFilesBox = el('div', { class: 'text-xs text-secondary', style: 'margin-top:8px;' });
    const uploadSubmitBtn = el('button', {
      type: 'button',
      class: 'adm-btn adm-btn-primary adm-btn-sm',
      style: 'margin-top:8px;',
      dataset: { srcAction: 'submit-upload' },
      disabled: true,
      text: '开始上传入库',
    });

    const urlsTextarea = el('textarea', {
      class: 'adm-textarea',
      placeholder: '每行粘贴一个 http/https 图片直链（超过 10 条将自动按每批 10 个分批导入）',
    });
    const urlsProgressSpan = el('span', { class: 'text-xs text-secondary' });
    const urlsSubmitBtn = el('button', {
      type: 'button',
      class: 'adm-btn adm-btn-primary adm-btn-sm',
      dataset: { srcAction: 'submit-urls' },
      text: '导入远程链接',
    });

    const msgUrlInput = el('input', {
      type: 'text',
      class: 'adm-input',
      placeholder: 'https://discord.com/channels/{guild}/{channel}/{message}',
    });
    const msgSubmitBtn = el('button', {
      type: 'button',
      class: 'adm-btn adm-btn-primary adm-btn-sm',
      style: 'margin-top:8px;',
      dataset: { srcAction: 'submit-message' },
      text: '导入该条消息',
    });

    const resultsList = el('div', { class: 'import-results-list', hidden: true });

    const importPanel = el('div', { class: 'panel-card' }, [
      el('div', { class: 'panel-header' }, [
        el('div', {}, [
          el('h3', { class: 'panel-title', text: '手动导入图片' }),
          el('p', { class: 'panel-subtitle', text: '手动导入若命中历史删除墓碑，将自动解除墓碑并重新入库' }),
        ]),
      ]),
      el('div', {
        style: 'display:flex; flex-wrap:wrap; gap:14px; align-items:center; padding-bottom:12px; margin-bottom:14px; border-bottom:1px solid var(--adm-border);',
      }, [
        el('span', { class: 'text-secondary text-xs', style: 'font-weight:600;', text: '多图分组：' }),
        el('label', { class: 'check-label' }, [mergeRadioIndependent, '各自独立单图']),
        el('label', { class: 'check-label' }, [mergeRadioGroup, '合并为一组多图']),
        el('label', { class: 'check-label' }, [spoilerCheck, '剧透']),
        el('label', { class: 'check-label' }, [nsfwCheck, 'NSFW']),
        importTagBox,
      ]),
      el('div', { class: 'import-grid' }, [
        el('div', { class: 'maint-item' }, [
          el('div', {}, [
            el('div', { style: 'font-weight:600; margin-bottom:8px;', text: '1. 本地图片上传' }),
            fileInput,
            dropzone,
            selectedFilesBox,
          ]),
          el('div', {}, [uploadSubmitBtn]),
        ]),
        el('div', { class: 'maint-item' }, [
          el('div', {}, [
            el('div', { style: 'font-weight:600; margin-bottom:8px;', text: '2. 远程图片直链（每批 10 条）' }),
            urlsTextarea,
          ]),
          el('div', { style: 'display:flex; align-items:center; justify-content:space-between; gap:8px;' }, [
            urlsProgressSpan,
            urlsSubmitBtn,
          ]),
        ]),
        el('div', { class: 'maint-item' }, [
          el('div', {}, [
            el('div', { style: 'font-weight:600; margin-bottom:8px;', text: '3. 单条 Discord 消息导入' }),
            el('p', { class: 'text-xs text-muted', style: 'margin:0 0 8px;', text: '提取该消息内的所有附件/Embed 图片并按上方分组选项入库：' }),
            msgUrlInput,
          ]),
          el('div', {}, [msgSubmitBtn]),
        ]),
      ]),
      resultsList,
    ]);

    els = {
      migrationBox,
      sourcesTableWrap,
      mergeRadioIndependent,
      mergeRadioGroup,
      spoilerCheck,
      nsfwCheck,
      importTagBox,
      importTagInput,
      fileInput,
      dropzone,
      selectedFilesBox,
      uploadSubmitBtn,
      urlsTextarea,
      urlsProgressSpan,
      urlsSubmitBtn,
      msgUrlInput,
      resultsList,
    };

    container.appendChild(migrationBox);
    container.appendChild(sourcesPanel);
    container.appendChild(importPanel);

    renderImportTagChips();
    bindEvents();
    loadSources();
  }

  function onActivate() {
    loadSources();
  }

  function renderImportTagChips() {
    clearNode(els.importTagBox);
    state.importTags.forEach((t, i) => {
      const rm = el('button', { type: 'button', class: 'tag-chip-remove', text: '×' });
      rm.addEventListener('click', () => {
        state.importTags.splice(i, 1);
        renderImportTagChips();
      });
      els.importTagBox.appendChild(el('span', { class: 'tag-chip' }, [t, rm]));
    });
    els.importTagBox.appendChild(els.importTagInput);
  }

  function renderSelectedFiles() {
    clearNode(els.selectedFilesBox);
    if (state.uploadFiles.length === 0) {
      els.uploadSubmitBtn.disabled = true;
      return;
    }
    els.uploadSubmitBtn.disabled = false;
    const totalBytes = state.uploadFiles.reduce((acc, f) => acc + f.size, 0);
    const clearBtn = el('button', {
      type: 'button',
      class: 'adm-btn adm-btn-ghost adm-btn-xs',
      style: 'margin-left:8px;',
      text: '清空',
    });
    clearBtn.addEventListener('click', () => {
      state.uploadFiles = [];
      els.fileInput.value = '';
      renderSelectedFiles();
    });
    els.selectedFilesBox.appendChild(
      el('span', { text: `已选 ${state.uploadFiles.length} 个文件（共 ${format.bytes(totalBytes)}）` })
    );
    els.selectedFilesBox.appendChild(clearBtn);
  }

  function addUploadFiles(fileList) {
    const incoming = Array.from(fileList || []).filter((f) => f && f.size > 0);
    if (incoming.length === 0) return;
    state.uploadFiles.push(...incoming);
    renderSelectedFiles();
  }

  function bindEvents() {
    els.importTagInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ',') {
        e.preventDefault();
        const val = els.importTagInput.value.trim().replace(/^#+/, '');
        if (val && !state.importTags.includes(val) && state.importTags.length < 15) {
          state.importTags.push(val);
        }
        els.importTagInput.value = '';
        renderImportTagChips();
      }
    });

    els.dropzone.addEventListener('click', () => els.fileInput.click());
    els.fileInput.addEventListener('change', () => addUploadFiles(els.fileInput.files));

    els.dropzone.addEventListener('dragover', (e) => {
      e.preventDefault();
      els.dropzone.classList.add('is-dragover');
    });
    els.dropzone.addEventListener('dragleave', () => els.dropzone.classList.remove('is-dragover'));
    els.dropzone.addEventListener('drop', (e) => {
      e.preventDefault();
      els.dropzone.classList.remove('is-dragover');
      addUploadFiles(e.dataTransfer?.files);
    });

    // 支持在来源与导入页粘贴图片
    document.addEventListener('paste', (e) => {
      if (container.hidden) return;
      const activeTag = document.activeElement?.tagName;
      if (activeTag === 'INPUT' || activeTag === 'TEXTAREA') return;
      const items = Array.from(e.clipboardData?.items || []);
      const files = items.filter((it) => it.kind === 'file' && it.type.startsWith('image/')).map((it) => it.getAsFile());
      if (files.length > 0) {
        e.preventDefault();
        addUploadFiles(files);
        toast(`已从剪贴板添加 ${files.length} 张图片`, 'info');
      }
    });

    container.addEventListener('click', (e) => {
      // 跳转到某张梗图编辑弹窗
      const jumpMeme = e.target.closest('[data-jump-meme]');
      if (jumpMeme) {
        e.preventDefault();
        const id = Number(jumpMeme.dataset.jumpMeme);
        if (id) switchTab('memes', { focusMemeId: id });
        return;
      }

      const btn = e.target.closest('[data-src-action]');
      if (!btn) return;
      const action = btn.dataset.srcAction;
      const id = btn.dataset.id ? Number(btn.dataset.id) : null;

      switch (action) {
        case 'refresh':
          loadSources();
          break;
        case 'open-add-modal':
          openAddSourcesModal();
          break;
        case 'dismiss-migration':
          dismissMigrationNotice();
          break;
        case 'toggle-forum':
          if (id) {
            if (state.expandedForums.has(id)) state.expandedForums.delete(id);
            else state.expandedForums.add(id);
            renderSourcesTable();
          }
          break;
        case 'patch-bool': {
          const field = btn.dataset.field;
          const rawVal = btn.dataset.val;
          const nextVal = rawVal === 'null' ? null : rawVal === 'true';
          if (id && field) patchSource(id, { [field]: nextVal });
          break;
        }
        case 'edit-note':
          if (id) openEditNoteModal(id);
          break;
        case 'sync-one':
          if (id) syncOneSource(id);
          break;
        case 'rescan-one':
          if (id) rescanOneSource(id);
          break;
        case 'delete-source':
          if (id) openDeleteSourceDialog(id);
          break;
        case 'submit-upload':
          handleUploadSubmit();
          break;
        case 'submit-urls':
          handleUrlsSubmit();
          break;
        case 'submit-message':
          handleMessageSubmit();
          break;
        default:
          break;
      }
    });
  }

  // ---------- 加载与归一化来源树 ----------

  function normalizeTree(data) {
    const rawItems = Array.isArray(data) ? data : data?.items || data?.sources || [];
    const noticeRaw = Array.isArray(data?.migration_notice) ? data.migration_notice : [];
    const noticeIds = noticeRaw.map((x) => (typeof x === 'object' ? x.id : Number(x))).filter(Boolean);

    // 如果后端返回的列表已经是树形（带 children），直接使用；若是平铺列表则按 parent_source_id 组装树
    const hasNested = rawItems.some((item) => Array.isArray(item.children));
    if (hasNested) {
      return { tree: rawItems, noticeIds, noticeObjects: noticeRaw };
    }
    const byId = new Map();
    rawItems.forEach((item) => byId.set(item.id, { ...item, children: [] }));
    const roots = [];
    for (const node of byId.values()) {
      if (node.parent_source_id && byId.has(node.parent_source_id)) {
        byId.get(node.parent_source_id).children.push(node);
      } else {
        roots.push(node);
      }
    }
    return { tree: roots, noticeIds, noticeObjects: noticeRaw };
  }

  function findSourceById(id) {
    for (const s of state.tree) {
      if (s.id === id) return s;
      for (const c of s.children || []) {
        if (c.id === id) return c;
      }
    }
    return null;
  }

  async function loadSources() {
    try {
      const data = await api.get('/api/admin/sources');
      const { tree, noticeIds } = normalizeTree(data);
      state.tree = tree;
      state.migrationNoticeIds = noticeIds;
      setSourcesNoticeDot(noticeIds.length > 0);
      renderMigrationBanner();
      renderSourcesTable();
    } catch (err) {
      clearNode(els.sourcesTableWrap);
      els.sourcesTableWrap.appendChild(el('div', { class: 'empty-state text-danger', text: `加载来源失败：${errMsg(err)}` }));
    }
  }

  // 规格 9.2 第4步：memes.txt 迁移提示条
  function renderMigrationBanner() {
    clearNode(els.migrationBox);
    if (state.migrationNoticeIds.length === 0) {
      els.migrationBox.hidden = true;
      return;
    }
    els.migrationBox.hidden = false;

    const listEl = el('div', { class: 'migration-list' });
    state.migrationNoticeIds.forEach((id) => {
      const src = findSourceById(id) || { id, channel_id: String(id), merge_message_images: false };
      const merged = Boolean(src.merge_message_images);
      listEl.appendChild(
        el('div', { class: 'migration-item' }, [
          el('div', {}, [
            el('strong', { text: src.note || src.name || `频道 ${src.channel_id}` }),
            el('span', { class: 'text-muted mono text-xs', style: 'margin-left:8px;', text: `ID: ${src.channel_id}` }),
          ]),
          el('div', { style: 'display:flex; align-items:center; gap:8px;' }, [
            el('span', { class: 'text-xs text-secondary', text: '单消息多图合并：' }),
            el('button', {
              type: 'button',
              class: `adm-btn adm-btn-xs ${merged ? 'adm-btn-primary' : 'adm-btn-secondary'}`,
              dataset: { srcAction: 'patch-bool', id: src.id, field: 'merge_message_images', val: String(!merged) },
              text: merged ? '已开启' : '已关闭（点击开启）',
            }),
          ]),
        ])
      );
    });

    els.migrationBox.appendChild(
      el('div', { class: 'migration-banner' }, [
        el('div', { style: 'display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap;' }, [
          el('strong', { text: '以下来源从 memes.txt 导入，多图合并默认关闭，请确认：' }),
          el('button', {
            type: 'button',
            class: 'adm-btn adm-btn-primary adm-btn-sm',
            dataset: { srcAction: 'dismiss-migration' },
            text: '知道了',
          }),
        ]),
        listEl,
      ])
    );
  }

  async function dismissMigrationNotice() {
    try {
      await api.post('/api/admin/sources/migration-notice/dismiss', {});
      state.migrationNoticeIds = [];
      setSourcesNoticeDot(false);
      renderMigrationBanner();
      toast('已确认迁移提示', 'success');
    } catch (err) {
      toast(`关闭迁移提示失败：${errMsg(err)}`, 'error');
    }
  }

  function kindLabel(kind) {
    const map = { channel: '文字频道', thread: '子帖/线程', forum: 'Forum 论坛', unknown: '待首次解析' };
    return map[kind] || kind || '未知';
  }

  function renderBoolControl(src, field, parentSrc = null) {
    const isChild = Boolean(src.parent_source_id || parentSrc);
    const val = src[field];

    if (!isChild) {
      const on = Boolean(val);
      return el('button', {
        type: 'button',
        class: `adm-btn adm-btn-xs ${on ? 'adm-btn-primary' : 'adm-btn-secondary'}`,
        dataset: { srcAction: 'patch-bool', id: src.id, field, val: String(!on) },
        text: on ? '开' : '关',
      });
    }

    // 子来源三态控件（继承显示为灰色，并标出继承的有效状态）
    const parentEffective = parentSrc
      ? Boolean(parentSrc[`effective_${field}`] ?? parentSrc[field])
      : Boolean(src[`effective_${field}`]);
    const inheritLabel = `继承(${parentEffective ? '开' : '关'})`;

    return el('div', { class: 'tristate-group' }, [
      el('button', {
        type: 'button',
        class: `tristate-btn is-inherit${val === null || val === undefined ? ' is-active' : ''}`,
        dataset: { srcAction: 'patch-bool', id: src.id, field, val: 'null' },
        text: inheritLabel,
      }),
      el('button', {
        type: 'button',
        class: `tristate-btn${val === true ? ' is-active' : ''}`,
        dataset: { srcAction: 'patch-bool', id: src.id, field, val: 'true' },
        text: '开',
      }),
      el('button', {
        type: 'button',
        class: `tristate-btn${val === false ? ' is-active' : ''}`,
        dataset: { srcAction: 'patch-bool', id: src.id, field, val: 'false' },
        text: '关',
      }),
    ]);
  }

  function buildSourceRow(src, parentSrc = null) {
    const isForum = src.kind === 'forum' || (Array.isArray(src.children) && src.children.length > 0);
    const expanded = state.expandedForums.has(src.id);
    const childCount = Array.isArray(src.children) ? src.children.length : 0;

    const nameCellChildren = [];
    if (isForum && !parentSrc) {
      nameCellChildren.push(
        el('button', {
          type: 'button',
          class: 'adm-btn adm-btn-ghost adm-btn-xs',
          style: 'margin-right:4px;',
          dataset: { srcAction: 'toggle-forum', id: src.id },
          text: `${expanded ? '▾' : '▸'} (${childCount})`,
        })
      );
    }
    nameCellChildren.push(el('strong', { text: src.name || `频道 ${src.channel_id}` }));
    if (src.note) {
      nameCellChildren.push(el('span', { class: 'adm-badge adm-badge-muted', style: 'margin-left:6px;', text: `备注: ${src.note}` }));
    }
    nameCellChildren.push(el('div', { class: 'text-xs text-muted mono', text: `ID: ${src.channel_id}` }));
    if (src.last_error) {
      nameCellChildren.push(el('div', { class: 'text-xs text-danger', text: `最近错误：${src.last_error}` }));
    }

    const memeCount = src.meme_count ?? src.memes_count ?? 0;

    return el('tr', { class: parentSrc ? 'source-row-child' : '' }, [
      el('td', {}, nameCellChildren),
      el('td', {}, [el('span', { class: 'adm-badge adm-badge-muted', text: kindLabel(src.kind) })]),
      el('td', {}, [renderBoolControl(src, 'enabled', parentSrc)]),
      el('td', {}, [renderBoolControl(src, 'merge_message_images', parentSrc)]),
      el('td', {}, [renderBoolControl(src, 'is_nsfw', parentSrc)]),
      el('td', { class: 'mono', text: String(memeCount) }),
      el('td', { class: 'text-xs text-secondary', text: src.last_synced_at ? format.localTime(src.last_synced_at) : '从未同步' }),
      el('td', {}, [
        el('div', { style: 'display:flex; gap:4px; flex-wrap:wrap;' }, [
          el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-xs', dataset: { srcAction: 'sync-one', id: src.id }, text: '立即同步' }),
          el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-xs', dataset: { srcAction: 'rescan-one', id: src.id }, text: '全量重扫' }),
          el('button', { type: 'button', class: 'adm-btn adm-btn-ghost adm-btn-xs', dataset: { srcAction: 'edit-note', id: src.id }, text: '备注' }),
          el('button', { type: 'button', class: 'adm-btn adm-btn-danger-outline adm-btn-xs', dataset: { srcAction: 'delete-source', id: src.id }, text: '删除' }),
        ]),
      ]),
    ]);
  }

  function renderSourcesTable() {
    clearNode(els.sourcesTableWrap);
    if (state.tree.length === 0) {
      els.sourcesTableWrap.appendChild(el('div', { class: 'empty-state', text: '尚未添加任何 Discord 来源，点击右上角“+ 批量添加来源”开始监控' }));
      return;
    }

    const tbody = el('tbody');
    state.tree.forEach((src) => {
      tbody.appendChild(buildSourceRow(src, null));
      if (state.expandedForums.has(src.id) && Array.isArray(src.children)) {
        src.children.forEach((child) => {
          tbody.appendChild(buildSourceRow(child, src));
        });
      }
    });

    const table = el('table', { class: 'adm-table' }, [
      el('thead', {}, [
        el('tr', {}, [
          el('th', { text: '名称 / 频道 ID / 最近错误' }),
          el('th', { text: '类型' }),
          el('th', { text: '启用' }),
          el('th', { text: '单消息多图合并' }),
          el('th', { text: 'NSFW' }),
          el('th', { text: '梗图数' }),
          el('th', { text: '上次同步' }),
          el('th', { text: '操作' }),
        ]),
      ]),
      tbody,
    ]);

    els.sourcesTableWrap.appendChild(table);
  }

  // ---------- 来源单项操作 ----------

  async function patchSource(id, payload) {
    try {
      await api.patch(`/api/admin/sources/${id}`, payload);
      await loadSources();
    } catch (err) {
      toast(`更新来源设置失败：${errMsg(err)}`, 'error');
    }
  }

  function openEditNoteModal(id) {
    const src = findSourceById(id);
    if (!src) return;
    const input = el('input', { type: 'text', class: 'adm-input', value: src.note || '', placeholder: '管理员备注名称（留空则清除）' });
    const cancelBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary', text: '取消' });
    const saveBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-primary', text: '保存备注' });

    cancelBtn.addEventListener('click', closeModal);
    saveBtn.addEventListener('click', async () => {
      saveBtn.disabled = true;
      try {
        await api.patch(`/api/admin/sources/${id}`, { note: input.value.trim() });
        closeModal();
        toast('备注已更新', 'success');
        loadSources();
      } catch (err) {
        toast(`保存失败：${errMsg(err)}`, 'error');
      } finally {
        saveBtn.disabled = false;
      }
    });

    openModal({
      title: `修改备注 - ${src.name || src.channel_id}`,
      size: 'sm',
      body: [el('div', { class: 'form-field' }, [el('label', { class: 'field-label', text: '备注名称' }), input])],
      footer: [cancelBtn, saveBtn],
    });
    input.focus();
  }

  async function syncOneSource(id) {
    try {
      const res = await api.post(`/api/admin/sources/${id}/sync`, {});
      if (res && res.status === 'busy') {
        toast('当前已有抓取任务运行中，请稍候再试', 'warning');
      } else {
        toast('已启动该来源增量同步', 'success');
        pollStatus();
      }
    } catch (err) {
      toast(`同步失败：${errMsg(err)}`, 'error');
    }
  }

  async function rescanOneSource(id) {
    const src = findSourceById(id);
    const ok = await confirmDialog({
      title: '重置游标并全量扫描',
      message: `确定清空来源“${src?.name || id}”的增量游标并从头全量扫描吗？（已有图片与墓碑会自动跳过，不会重复调用 AI）`,
      confirmText: '重置并扫描',
    });
    if (!ok) return;
    try {
      const res = await api.post(`/api/admin/sources/${id}/rescan`, {});
      if (res && res.status === 'busy') {
        toast('游标已重置，当前抓取繁忙，将在下一轮同步执行', 'warning');
      } else {
        toast('已重置游标并触发扫描', 'success');
      }
      pollStatus();
      loadSources();
    } catch (err) {
      toast(`全量重扫失败：${errMsg(err)}`, 'error');
    }
  }

  // 规格 12.6：删除来源二选一确认弹窗
  function openDeleteSourceDialog(id) {
    const src = findSourceById(id);
    if (!src) return;
    const cancelBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary', text: '取消' });
    const keepMemesBtn = el('button', {
      type: 'button',
      class: 'adm-btn adm-btn-primary',
      text: '只删除来源（保留已入库梗图）',
    });
    const deleteAllBtn = el('button', {
      type: 'button',
      class: 'adm-btn adm-btn-danger',
      text: '永久删除来源及下属全部梗图',
    });

    const runDelete = async (withMemes) => {
      if (withMemes) {
        // 对级联永久删除梗图再做强确认提示
        closeModal();
        const sure = await confirmDialog({
          title: '二次确认：永久删除来源及全部梗图',
          message: `即将永久删除来源“${src.name || src.channel_id}”及其下的全部梗图（写入墓碑且不可恢复）！确定继续吗？`,
          confirmText: '确认永久删除全部',
          danger: true,
        });
        if (!sure) return;
      }
      try {
        await api.del(`/api/admin/sources/${id}?with_memes=${withMemes ? 'true' : 'false'}`);
        closeModal();
        toast(withMemes ? '已删除来源及其全部梗图' : '已删除来源（原有梗图已保留）', 'success');
        loadSources();
      } catch (err) {
        toast(`删除来源失败：${errMsg(err)}`, 'error');
      }
    };

    cancelBtn.addEventListener('click', closeModal);
    keepMemesBtn.addEventListener('click', () => runDelete(false));
    deleteAllBtn.addEventListener('click', () => runDelete(true));

    openModal({
      title: `删除来源 - ${src.name || src.channel_id}`,
      body: [
        el('p', { style: 'margin:0 0 10px;', text: '请选择如何处理该来源下已入库的梗图：' }),
        el('ul', { class: 'text-secondary text-xs', style: 'margin:0; padding-left:18px; line-height:1.8;' }, [
          el('li', { text: '只删除来源：停止后续抓取，已入库的梗图保留在图库中（source_id 置空）。' }),
          el('li', { text: '删除来源及全部梗图：按永久删除规则删除下属全部梗图并写入墓碑，不可恢复！' }),
        ]),
      ],
      footer: [cancelBtn, keepMemesBtn, deleteAllBtn],
    });
  }

  // ---------- 批量添加来源对话框（规格 12.2：预检 + 必选多图合并开关） ----------

  function openAddSourcesModal() {
    const pasteArea = el('textarea', {
      class: 'adm-textarea',
      placeholder: '每行粘贴一个 Discord 频道链接、帖子链接、消息链接或纯数字 ID…',
    });
    const previewBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-sm', text: '预检链接' });
    const previewContainer = el('div', { style: 'margin-top:14px;' });
    const confirmBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-primary', disabled: true, text: '确认执行' });
    const cancelBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary', text: '取消' });

    let rowsState = [];

    const isAddableStatus = (st) => ['ok', 'addable', 'valid', 'message', 'message_link'].includes(String(st || '').toLowerCase());
    const isMessageLinkRow = (r) => Boolean(r.is_message_link || r.message_id || ['message', 'message_link'].includes(String(r.status || '').toLowerCase()));

    const syncConfirmButtonState = () => {
      const actionable = rowsState.filter((r) => r.canAct);
      if (actionable.length === 0) {
        confirmBtn.disabled = true;
        return;
      }
      // 12.2 第2条：所有将写入来源表（以及单条消息导入）的行都必须显式选择 merge_message_images 为 true 或 false（无预选）
      const allChosen = actionable.every((r) => typeof r.merge_message_images === 'boolean');
      confirmBtn.disabled = !allChosen;
    };

    const renderPreviewTable = () => {
      clearNode(previewContainer);
      if (rowsState.length === 0) return;

      const batchSetAll = (val) => {
        rowsState.forEach((r) => {
          if (r.canAct) r.merge_message_images = val;
        });
        renderPreviewTable();
        syncConfirmButtonState();
      };

      const batchAllOnBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-xs', text: '全部设为：多图合并 [开]' });
      const batchAllOffBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-xs', text: '全部设为：多图合并 [关]' });
      batchAllOnBtn.addEventListener('click', () => batchSetAll(true));
      batchAllOffBtn.addEventListener('click', () => batchSetAll(false));

      previewContainer.appendChild(
        el('div', { style: 'display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:8px; flex-wrap:wrap;' }, [
          el('span', { class: 'text-xs text-warning', text: '* 必选：请为每个待添加项选择“单消息多图合并”开或关（无默认预选）' }),
          el('div', { style: 'display:flex; gap:6px;' }, [batchAllOnBtn, batchAllOffBtn]),
        ])
      );

      const tbody = el('tbody');
      rowsState.forEach((row) => {
        const statusBadge = (() => {
          const st = String(row.status || '').toLowerCase();
          if (isMessageLinkRow(row) && row.canAct) return el('span', { class: 'adm-badge adm-badge-accent', text: '✉️ 消息链接' });
          if (['ok', 'addable', 'valid'].includes(st)) return el('span', { class: 'adm-badge adm-badge-success', text: '✅ 可添加' });
          if (st === 'exists') return el('span', { class: 'adm-badge adm-badge-warning', text: '⚠️ 已存在' });
          if (['forbidden', 'not_found', 'no_permission', 'locked'].includes(st)) {
            return el('span', { class: 'adm-badge adm-badge-danger', text: '🔒 无权限/不在服务器' });
          }
          return el('span', { class: 'adm-badge adm-badge-danger', text: '❌ 无法识别' });
        })();

        // 消息链接处理模式选择
        let modeNode = el('span', { class: 'text-xs text-muted', text: row.kind ? kindLabel(row.kind) : '—' });
        if (row.canAct && isMessageLinkRow(row)) {
          const modeSel = el('select', { class: 'adm-select adm-select-sm' }, [
            el('option', { value: 'channel', selected: row.msgMode === 'channel', text: '监控整个频道' }),
            el('option', { value: 'message_only', selected: row.msgMode === 'message_only', text: '只导入这一条消息' }),
          ]);
          modeSel.addEventListener('change', () => {
            row.msgMode = modeSel.value;
          });
          modeNode = modeSel;
        }

        // 多图合并必选控件（无预选）
        let mergeNode = el('span', { class: 'text-muted', text: '—' });
        if (row.canAct) {
          const onBtn = el('button', {
            type: 'button',
            class: `tristate-btn${row.merge_message_images === true ? ' is-active' : ''}`,
            text: '合并(开)',
          });
          const offBtn = el('button', {
            type: 'button',
            class: `tristate-btn${row.merge_message_images === false ? ' is-active' : ''}`,
            text: '独立(关)',
          });
          onBtn.addEventListener('click', () => {
            row.merge_message_images = true;
            renderPreviewTable();
            syncConfirmButtonState();
          });
          offBtn.addEventListener('click', () => {
            row.merge_message_images = false;
            renderPreviewTable();
            syncConfirmButtonState();
          });
          mergeNode = el('div', { class: 'tristate-group' }, [onBtn, offBtn]);
        }

        let enabledNode = el('span', { class: 'text-muted', text: '—' });
        let noteNode = el('span', { class: 'text-muted', text: '—' });
        if (row.canAct) {
          const enChk = el('input', { type: 'checkbox', checked: row.enabled });
          enChk.addEventListener('change', () => {
            row.enabled = enChk.checked;
          });
          enabledNode = el('label', { class: 'check-label' }, [enChk, '启用']);

          const noteInp = el('input', { type: 'text', class: 'adm-input adm-input-sm', placeholder: '可选备注', value: row.note });
          noteInp.addEventListener('input', () => {
            row.note = noteInp.value;
          });
          noteNode = noteInp;
        }

        tbody.appendChild(
          el('tr', {}, [
            el('td', {}, [statusBadge]),
            el('td', {}, [
              el('div', { style: 'font-weight:600;', text: row.name || row.raw || row.line || '' }),
              el('div', { class: 'text-xs text-muted mono', text: row.channel_id ? `ID: ${row.channel_id}${row.is_nsfw ? ' · NSFW' : ''}` : row.message || row.error || '' }),
            ]),
            el('td', {}, [modeNode]),
            el('td', {}, [mergeNode]),
            el('td', {}, [enabledNode]),
            el('td', {}, [noteNode]),
          ])
        );
      });

      previewContainer.appendChild(
        el('div', { class: 'adm-table-wrap' }, [
          el('table', { class: 'adm-table' }, [
            el('thead', {}, [
              el('tr', {}, [
                el('th', { text: '预检状态' }),
                el('th', { text: '频道名 / 说明' }),
                el('th', { text: '类型 / 消息处理' }),
                el('th', { text: '单消息多图合并 (必选)' }),
                el('th', { text: '启用' }),
                el('th', { text: '备注' }),
              ]),
            ]),
            tbody,
          ]),
        ])
      );
    };

    previewBtn.addEventListener('click', async () => {
      const lines = pasteArea.value
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean);
      if (lines.length === 0) {
        toast('请先粘贴至少一行链接或频道 ID', 'warning');
        return;
      }
      previewBtn.disabled = true;
      try {
        const res = await api.post('/api/admin/sources/preview', { lines, text: lines.join('\n') });
        const items = Array.isArray(res) ? res : res?.items || res?.results || [];
        rowsState = items.map((it) => ({
          ...it,
          canAct: isAddableStatus(it.status),
          msgMode: isMessageLinkRow(it) ? 'channel' : 'channel',
          // 12.2：无预选！必须由管理员显式点击选择
          merge_message_images: null,
          enabled: true,
          note: '',
        }));
        renderPreviewTable();
        syncConfirmButtonState();
      } catch (err) {
        toast(`预检失败：${errMsg(err)}`, 'error');
      } finally {
        previewBtn.disabled = false;
      }
    });

    cancelBtn.addEventListener('click', closeModal);
    confirmBtn.addEventListener('click', async () => {
      const actionable = rowsState.filter((r) => r.canAct);
      const toCreateSources = actionable.filter((r) => !(isMessageLinkRow(r) && r.msgMode === 'message_only'));
      const toImportMessages = actionable.filter((r) => isMessageLinkRow(r) && r.msgMode === 'message_only');

      confirmBtn.disabled = true;
      try {
        if (toCreateSources.length > 0) {
          const sourcesPayload = toCreateSources.map((r) => ({
            channel_id: r.channel_id,
            guild_id: r.guild_id ?? null,
            parent_channel_id: r.parent_channel_id ?? null,
            kind: r.kind || 'channel',
            name: r.name || '',
            note: (r.note || '').trim(),
            enabled: Boolean(r.enabled),
            merge_message_images: Boolean(r.merge_message_images),
            is_nsfw: Boolean(r.is_nsfw),
            url: r.raw || r.line || r.url,
          }));
          await api.post('/api/admin/sources', { sources: sourcesPayload, items: sourcesPayload });
        }

        const msgResults = [];
        for (const m of toImportMessages) {
          const res = await api.post('/api/admin/import/message', {
            url: m.raw || m.line || m.url,
            merge: Boolean(m.merge_message_images),
          });
          const items = Array.isArray(res) ? res : res?.items || res?.results || [res];
          msgResults.push(...items);
        }

        closeModal();
        toast('已完成来源添加操作', 'success');
        if (msgResults.length > 0) {
          showImportResults(msgResults);
        }
        loadSources();
      } catch (err) {
        toast(`添加来源失败：${errMsg(err)}`, 'error');
      } finally {
        syncConfirmButtonState();
      }
    });

    openModal({
      title: '批量添加 Discord 来源',
      size: 'lg',
      body: [
        el('div', { class: 'form-field' }, [
          el('label', { class: 'field-label', text: '粘贴 Discord 频道 / 帖子 / 论坛 / 消息链接或纯数字 ID（每行一个）' }),
          pasteArea,
        ]),
        el('div', {}, [previewBtn]),
        previewContainer,
      ],
      footer: [cancelBtn, confirmBtn],
    });
    pasteArea.focus();
  }

  // ---------- 手动导入处理与逐条结果渲染 (21.4 & 18.2) ----------

  function getImportCommonOpts() {
    return {
      merge: els.mergeRadioGroup.checked,
      tags: [...state.importTags],
      is_spoiler: els.spoilerCheck.checked,
      is_nsfw: els.nsfwCheck.checked,
    };
  }

  function showImportResults(items, append = false) {
    if (!append) {
      state.importResults = [];
      clearNode(els.resultsList);
    }
    const list = (Array.isArray(items) ? items : [items]).filter(Boolean);
    if (list.length === 0) return;

    els.resultsList.hidden = false;
    list.forEach((item, idx) => {
      state.importResults.push(item);
      const kind = item.kind || 'invalid';
      let badgeCls = 'adm-badge-muted';
      let badgeText = kind;
      if (kind === 'created') {
        badgeCls = 'adm-badge-success';
        badgeText = '新增入库';
      } else if (kind === 'exists') {
        badgeCls = 'adm-badge-warning';
        badgeText = '已存在';
      } else if (kind === 'skipped') {
        badgeCls = 'adm-badge-muted';
        badgeText = '已跳过';
      } else {
        badgeCls = 'adm-badge-danger';
        badgeText = '无效';
      }

      const rowChildren = [
        el('span', { class: 'text-muted mono text-xs', text: `#${(item.index ?? idx) + 1}` }),
        el('span', { class: `adm-badge ${badgeCls}`, text: badgeText }),
      ];

      if (item.meme_id) {
        rowChildren.push(
          el('a', {
            href: `#memes`,
            dataset: { jumpMeme: item.meme_id },
            text: `梗图 #${item.meme_id}`,
          })
        );
      }

      if (item.unblocked) {
        rowChildren.push(el('span', { class: 'adm-badge adm-badge-accent', text: '已解除墓碑' }));
      }

      if (item.message) {
        rowChildren.push(el('span', { text: item.message }));
      }

      if (Array.isArray(item.dropped) && item.dropped.length > 0) {
        const droppedLinks = el('span', { class: 'text-xs text-secondary' }, ['（剔除重复图：']);
        item.dropped.forEach((d, di) => {
          if (di > 0) droppedLinks.appendChild(document.createTextNode('、'));
          droppedLinks.appendChild(document.createTextNode(`第 ${(d.index ?? 0) + 1} 张已存在于 `));
          if (d.meme_id) {
            droppedLinks.appendChild(
              el('a', { href: '#memes', dataset: { jumpMeme: d.meme_id }, text: `#${d.meme_id}` })
            );
          }
        });
        droppedLinks.appendChild(document.createTextNode('）'));
        rowChildren.push(droppedLinks);
      }

      els.resultsList.appendChild(el('div', { class: 'import-result-row' }, rowChildren));
    });
  }

  async function handleUploadSubmit() {
    if (state.uploadFiles.length === 0) return;
    const opts = getImportCommonOpts();
    const fd = new FormData();
    state.uploadFiles.forEach((f) => fd.append('files', f));
    fd.append('merge', String(opts.merge));
    fd.append('tags', JSON.stringify(opts.tags));
    fd.append('is_spoiler', String(opts.is_spoiler));
    fd.append('is_nsfw', String(opts.is_nsfw));

    els.uploadSubmitBtn.disabled = true;
    try {
      const res = await api.upload('/api/admin/import/upload', fd);
      const items = Array.isArray(res) ? res : res?.items || res?.results || [];
      showImportResults(items, false);
      state.uploadFiles = [];
      els.fileInput.value = '';
      renderSelectedFiles();
      pollStatus();
      toast('本地上传处理完成', 'success');
    } catch (err) {
      toast(`上传入库失败：${errMsg(err)}`, 'error');
      els.uploadSubmitBtn.disabled = false;
    }
  }

  // 规格 10.3 & 21.4：远程链接前端按每 10 个分批提交
  async function handleUrlsSubmit() {
    const urls = els.urlsTextarea.value
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (urls.length === 0) {
      toast('请先输入至少一条远程图片链接', 'warning');
      return;
    }

    const opts = getImportCommonOpts();
    const batches = [];
    for (let i = 0; i < urls.length; i += 10) {
      batches.push(urls.slice(i, i + 10));
    }

    els.urlsSubmitBtn.disabled = true;
    clearNode(els.resultsList);
    state.importResults = [];

    try {
      for (let b = 0; b < batches.length; b += 1) {
        els.urlsProgressSpan.textContent = `正在导入第 ${b + 1}/${batches.length} 批（共 ${urls.length} 条）…`;
        const res = await api.post('/api/admin/import/urls', {
          urls: batches[b],
          merge: opts.merge,
          tags: opts.tags,
          is_spoiler: opts.is_spoiler,
          is_nsfw: opts.is_nsfw,
        });
        const items = (Array.isArray(res) ? res : res?.items || res?.results || []).map((it, idx) => ({
          ...it,
          index: b * 10 + (it.index ?? idx),
        }));
        showImportResults(items, true);
      }
      els.urlsProgressSpan.textContent = `全部 ${urls.length} 条链接处理完毕`;
      els.urlsTextarea.value = '';
      pollStatus();
      toast('远程链接导入完成', 'success');
    } catch (err) {
      toast(`远程链接导入出错：${errMsg(err)}`, 'error');
    } finally {
      els.urlsSubmitBtn.disabled = false;
    }
  }

  async function handleMessageSubmit() {
    const url = els.msgUrlInput.value.trim();
    if (!url) {
      toast('请输入 Discord 消息链接', 'warning');
      return;
    }
    const opts = getImportCommonOpts();
    try {
      const res = await api.post('/api/admin/import/message', {
        url,
        merge: opts.merge,
        tags: opts.tags,
        is_spoiler: opts.is_spoiler,
        is_nsfw: opts.is_nsfw,
      });
      const items = Array.isArray(res) ? res : res?.items || res?.results || [res];
      showImportResults(items, false);
      els.msgUrlInput.value = '';
      pollStatus();
      toast('单条消息导入完成', 'success');
    } catch (err) {
      toast(`导入消息失败：${errMsg(err)}`, 'error');
    }
  }

  return {
    mount,
    onActivate,
  };
}
