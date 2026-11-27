// Tab 3: 整理工具 (static/js/admin/tools.js)
// 对应规格 21.5、16.5（标签与别名）、16.6（疑似重复对比）、墓碑列表、维护任务与孤立文件扫描清理、第23节元数据导出

export function createToolsTab(container, ctx) {
  const { api, el, clearNode, format, errMsg, toast, openModal, closeModal, confirmDialog, switchTab, pollStatus } = ctx;

  const state = {
    subTab: 'tags', // tags | duplicates | tombstones | maintenance
    tags: [],
    aliases: [],
    tagSort: 'count', // count | name
    tagSearch: '',
    duplicates: [],
    tombstones: [],
    orphanScanResult: null,
  };

  let contentWrap = null;

  function mount() {
    clearNode(container);

    const subNav = el('div', { class: 'tools-subnav' }, [
      el('button', { type: 'button', class: 'adm-btn adm-btn-primary adm-btn-sm', dataset: { toolSub: 'tags' }, text: '标签与别名治理' }),
      el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-sm', dataset: { toolSub: 'duplicates' }, text: '疑似重复对比' }),
      el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-sm', dataset: { toolSub: 'tombstones' }, text: '已删除墓碑' }),
      el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-sm', dataset: { toolSub: 'maintenance' }, text: '系统维护与导出' }),
    ]);

    contentWrap = el('div');
    container.appendChild(subNav);
    container.appendChild(contentWrap);

    container.addEventListener('click', (e) => {
      const subBtn = e.target.closest('[data-tool-sub]');
      if (subBtn) {
        switchSubTab(subBtn.dataset.toolSub);
        return;
      }

      const jumpMeme = e.target.closest('[data-jump-meme]');
      if (jumpMeme) {
        e.preventDefault();
        const id = Number(jumpMeme.dataset.jumpMeme);
        if (id) switchTab('memes', { focusMemeId: id });
        return;
      }

      const actBtn = e.target.closest('[data-tool-action]');
      if (!actBtn) return;
      const action = actBtn.dataset.toolAction;

      switch (action) {
        case 'rename-tag':
          openRenameTagModal(actBtn.dataset.tag);
          break;
        case 'delete-tag':
          openDeleteTagModal(actBtn.dataset.tag);
          break;
        case 'delete-alias':
          handleDeleteAlias(actBtn.dataset.sourceTag);
          break;
        case 'resolve-dup':
          handleResolveDuplicate(actBtn);
          break;
        case 'dismiss-dup':
          handleDismissDuplicate(actBtn);
          break;
        case 'delete-tombstone':
          handleDeleteTombstone(Number(actBtn.dataset.id));
          break;
        case 'run-maint':
          handleRunMaintenance(actBtn.dataset.task);
          break;
        case 'scan-orphans':
          handleScanOrphans();
          break;
        case 'clean-orphans':
          handleCleanOrphans();
          break;
        default:
          break;
      }
    });

    switchSubTab('tags');
  }

  function onActivate() {
    switchSubTab(state.subTab);
  }

  function switchSubTab(sub) {
    state.subTab = sub;
    container.querySelectorAll('[data-tool-sub]').forEach((b) => {
      const active = b.dataset.toolSub === sub;
      b.className = `adm-btn adm-btn-sm ${active ? 'adm-btn-primary' : 'adm-btn-secondary'}`;
    });

    if (sub === 'tags') loadAndRenderTags();
    else if (sub === 'duplicates') loadAndRenderDuplicates();
    else if (sub === 'tombstones') loadAndRenderTombstones();
    else if (sub === 'maintenance') renderMaintenancePanel();
  }

  // ---------- 1. 标签与别名治理 (16.5) ----------

  async function loadAndRenderTags() {
    clearNode(contentWrap);
    contentWrap.appendChild(el('div', { class: 'empty-state', text: '正在加载标签与别名…' }));
    try {
      const [tagsRes, aliasRes] = await Promise.all([
        api.get('/api/admin/tags'),
        api.get('/api/admin/tag-aliases'),
      ]);
      state.tags = Array.isArray(tagsRes) ? tagsRes : tagsRes?.items || tagsRes?.tags || [];
      state.aliases = Array.isArray(aliasRes) ? aliasRes : aliasRes?.items || aliasRes?.aliases || [];
      renderTagsSection();
    } catch (err) {
      clearNode(contentWrap);
      contentWrap.appendChild(el('div', { class: 'empty-state text-danger', text: `加载标签失败：${errMsg(err)}` }));
    }
  }

  function renderTagsSection() {
    clearNode(contentWrap);

    const searchInput = el('input', {
      type: 'search',
      class: 'adm-input adm-input-sm',
      placeholder: '搜索标签名…',
      value: state.tagSearch,
      style: 'width: 220px;',
    });
    const sortSelect = el('select', { class: 'adm-select adm-select-sm' }, [
      el('option', { value: 'count', selected: state.tagSort === 'count', text: '按使用次数排序' }),
      el('option', { value: 'name', selected: state.tagSort === 'name', text: '按名称字母排序' }),
    ]);

    const tagsTableHolder = el('div', { class: 'adm-table-wrap' });

    const aliasesByTarget = new Map();
    state.aliases.forEach((a) => {
      if (a.target_tag) {
        if (!aliasesByTarget.has(a.target_tag)) aliasesByTarget.set(a.target_tag, []);
        aliasesByTarget.get(a.target_tag).push(a.source_tag);
      }
    });

    const updateTagsListDom = () => {
      clearNode(tagsTableHolder);
      const q = state.tagSearch.toLowerCase();
      const filtered = state.tags
        .filter((t) => !q || String(t.tag || t.name || '').toLowerCase().includes(q))
        .sort((a, b) => {
          if (state.tagSort === 'name') {
            return String(a.tag || a.name).localeCompare(String(b.tag || b.name), 'zh-CN');
          }
          return (Number(b.count) || 0) - (Number(a.count) || 0);
        });

      if (filtered.length === 0) {
        tagsTableHolder.appendChild(el('div', { class: 'empty-state', text: '暂无匹配的标签' }));
        return;
      }

      const tbody = el('tbody');
      filtered.forEach((item) => {
        const tagName = item.tag || item.name;
        const incomingAliases = item.aliases || aliasesByTarget.get(tagName) || [];
        tbody.appendChild(
          el('tr', {}, [
            el('td', {}, [el('span', { class: 'tag-chip', text: tagName })]),
            el('td', { class: 'mono', text: String(item.count ?? 0) }),
            el('td', { class: 'text-xs text-secondary', text: incomingAliases.length > 0 ? incomingAliases.join('、') : '—' }),
            el('td', {}, [
              el('div', { style: 'display:flex; gap:6px;' }, [
                el('button', {
                  type: 'button',
                  class: 'adm-btn adm-btn-secondary adm-btn-xs',
                  dataset: { toolAction: 'rename-tag', tag: tagName },
                  text: '重命名 / 合并',
                }),
                el('button', {
                  type: 'button',
                  class: 'adm-btn adm-btn-danger-outline adm-btn-xs',
                  dataset: { toolAction: 'delete-tag', tag: tagName },
                  text: '删除',
                }),
              ]),
            ]),
          ])
        );
      });

      tagsTableHolder.appendChild(
        el('table', { class: 'adm-table' }, [
          el('thead', {}, [
            el('tr', {}, [
              el('th', { text: '标签' }),
              el('th', { text: '梗图数' }),
              el('th', { text: '同义别名来源' }),
              el('th', { text: '操作' }),
            ]),
          ]),
          tbody,
        ])
      );
    };

    searchInput.addEventListener('input', () => {
      state.tagSearch = searchInput.value.trim();
      updateTagsListDom();
    });
    sortSelect.addEventListener('change', () => {
      state.tagSort = sortSelect.value;
      updateTagsListDom();
    });
    updateTagsListDom();

    contentWrap.appendChild(
      el('div', { class: 'panel-card' }, [
        el('div', { class: 'panel-header' }, [
          el('div', {}, [
            el('h3', { class: 'panel-title', text: `全部标签 (${state.tags.length})` }),
            el('p', { class: 'panel-subtitle', text: '重命名到已有标签即自动合并，并建立永久别名映射影响后续 AI 输出' }),
          ]),
          el('div', { style: 'display:flex; gap:8px; flex-wrap:wrap;' }, [searchInput, sortSelect]),
        ]),
        tagsTableHolder,
      ])
    );

    // 别名列表卡片
    const aliasTbody = el('tbody');
    state.aliases.forEach((a) => {
      aliasTbody.appendChild(
        el('tr', {}, [
          el('td', { class: 'mono', text: a.source_tag }),
          el('td', {}, [
            a.target_tag
              ? el('span', { class: 'adm-badge adm-badge-accent', text: `→ ${a.target_tag}` })
              : el('span', { class: 'adm-badge adm-badge-danger', text: '🚫 自动丢弃 (NULL)' }),
          ]),
          el('td', {}, [
            el('button', {
              type: 'button',
              class: 'adm-btn adm-btn-danger-outline adm-btn-xs',
              dataset: { toolAction: 'delete-alias', sourceTag: a.source_tag },
              text: '删除规则',
            }),
          ]),
        ])
      );
    });

    contentWrap.appendChild(
      el('div', { class: 'panel-card' }, [
        el('div', { class: 'panel-header' }, [
          el('div', {}, [
            el('h3', { class: 'panel-title', text: `标签别名与屏蔽规则 (${state.aliases.length})` }),
            el('p', { class: 'panel-subtitle', text: '目标为空表示以后入库或 AI 分析遇到该标签时自动丢弃' }),
          ]),
        ]),
        state.aliases.length === 0
          ? el('div', { class: 'empty-state', text: '暂无标签别名规则' })
          : el('div', { class: 'adm-table-wrap' }, [
              el('table', { class: 'adm-table' }, [
                el('thead', {}, [
                  el('tr', {}, [el('th', { text: '原标签 (source_tag)' }), el('th', { text: '映射目标 (target_tag)' }), el('th', { text: '操作' })]),
                ]),
                aliasTbody,
              ]),
            ]),
      ])
    );
  }

  function openRenameTagModal(fromTag) {
    const input = el('input', {
      type: 'text',
      class: 'adm-input',
      value: fromTag,
      placeholder: '输入新标签名（若目标标签已存在则合并）',
    });
    const cancelBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary', text: '取消' });
    const saveBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-primary', text: '确认重命名 / 合并' });

    cancelBtn.addEventListener('click', closeModal);
    saveBtn.addEventListener('click', async () => {
      const toTag = input.value.trim().replace(/^#+/, '');
      if (!toTag || toTag === fromTag) {
        toast('请输入不同的目标标签名', 'warning');
        return;
      }
      saveBtn.disabled = true;
      try {
        await api.post('/api/admin/tags/rename', {
          from: fromTag,
          to: toTag,
          from_tag: fromTag,
          to_tag: toTag,
          source_tag: fromTag,
          target_tag: toTag,
        });
        closeModal();
        toast(`已将“${fromTag}”合并/重命名为“${toTag}”并建立别名`, 'success');
        loadAndRenderTags();
      } catch (err) {
        toast(`重命名失败：${errMsg(err)}`, 'error');
      } finally {
        saveBtn.disabled = false;
      }
    });

    openModal({
      title: `重命名或合并标签：${fromTag}`,
      size: 'sm',
      body: [
        el('div', { class: 'form-field' }, [
          el('label', { class: 'field-label', text: '目标标签名' }),
          input,
          el('p', { class: 'form-help', text: '将更新所有梗图中的该标签，并写入别名表自动转换后续 AI 结果。' }),
        ]),
      ],
      footer: [cancelBtn, saveBtn],
    });
    input.select();
  }

  async function openDeleteTagModal(tag) {
    const dropFutureCheck = el('input', { type: 'checkbox', checked: true });
    const ok = await confirmDialog({
      title: `删除标签“${tag}”`,
      message: `确定从所有梗图中移除标签“${tag}”吗？`,
      confirmText: '确认删除标签',
      danger: true,
      extraNode: el('label', { class: 'check-label', style: 'margin-top:8px;' }, [
        dropFutureCheck,
        '以后自动丢弃此标签（写入空目标别名，防止 AI 再次生成）',
      ]),
    });
    if (!ok) return;
    try {
      await api.post('/api/admin/tags/delete', {
        tag,
        drop_future: dropFutureCheck.checked,
      });
      toast(`已删除标签“${tag}”`, 'success');
      loadAndRenderTags();
    } catch (err) {
      toast(`删除标签失败：${errMsg(err)}`, 'error');
    }
  }

  async function handleDeleteAlias(sourceTag) {
    const ok = await confirmDialog({
      title: '删除标签别名规则',
      message: `确定删除标签“${sourceTag}”的别名映射规则吗？（已有梗图已替换的标签不会回退）`,
      confirmText: '删除规则',
      danger: true,
    });
    if (!ok) return;
    try {
      await api.del(`/api/admin/tag-aliases?source_tag=${encodeURIComponent(sourceTag)}`, { source_tag: sourceTag });
      toast('已删除别名规则', 'success');
      loadAndRenderTags();
    } catch (err) {
      // 兼容路径参数形式 /api/admin/tag-aliases/{source_tag}
      try {
        await api.del(`/api/admin/tag-aliases/${encodeURIComponent(sourceTag)}`);
        toast('已删除别名规则', 'success');
        loadAndRenderTags();
      } catch (err2) {
        toast(`删除别名失败：${errMsg(err2)}`, 'error');
      }
    }
  }

  // ---------- 2. 疑似重复并排对比 (16.6 & 21.5) ----------

  async function loadAndRenderDuplicates() {
    clearNode(contentWrap);
    contentWrap.appendChild(el('div', { class: 'empty-state', text: '正在加载疑似重复图片对…' }));
    try {
      const res = await api.get('/api/admin/duplicates');
      state.duplicates = Array.isArray(res) ? res : res?.items || res?.pairs || [];
      renderDuplicatesSection();
    } catch (err) {
      clearNode(contentWrap);
      contentWrap.appendChild(el('div', { class: 'empty-state text-danger', text: `加载疑似重复失败：${errMsg(err)}` }));
    }
  }

  function buildDupSideNode(side, sideTitle) {
    const meme = side?.meme || side || {};
    const asset = side?.asset || side || {};
    const memeId = meme.id ?? side?.meme_id;
    const imgUrl = asset.thumb_url || asset.url || meme.assets?.[0]?.thumb_url || meme.assets?.[0]?.url || '';
    const fullUrl = asset.url || meme.assets?.[0]?.url || imgUrl;
    const width = asset.width ?? meme.assets?.[0]?.width ?? '?';
    const height = asset.height ?? meme.assets?.[0]?.height ?? '?';
    const fileSize = asset.file_size ?? meme.assets?.[0]?.file_size;
    const tags = Array.isArray(meme.tags) ? meme.tags : [];

    return el('div', { class: 'dup-side' }, [
      el('div', { style: 'display:flex; justify-content:space-between; align-items:center;' }, [
        el('strong', { text: `${sideTitle} ` }),
        memeId
          ? el('a', { href: '#memes', dataset: { jumpMeme: memeId }, text: `梗图 #${memeId}` })
          : null,
      ]),
      imgUrl
        ? el('a', { href: fullUrl, target: '_blank', rel: 'noopener' }, [
            el('img', { class: 'dup-side-img', src: imgUrl, alt: meme.title || `#${memeId}` }),
          ])
        : null,
      el('div', { style: 'font-weight:600;', text: meme.title || '（无标题）' }),
      el('div', { class: 'text-xs text-secondary mono' }, [
        `尺寸: ${width}×${height}`,
        fileSize != null ? ` · 体积: ${format.bytes(fileSize)}` : '',
        meme.image_count > 1 ? ` · 多图(${meme.image_count}张)` : '',
      ]),
      el('div', { class: 'adm-card-tags' }, tags.map((t) => el('span', { class: 'tag-chip', text: t }))),
    ]);
  }

  function renderDuplicatesSection() {
    clearNode(contentWrap);

    const listContainer = el('div');
    if (state.duplicates.length === 0) {
      listContainer.appendChild(el('div', { class: 'empty-state', text: '当前阈值下没有待处理的疑似重复对' }));
    } else {
      state.duplicates.forEach((pair) => {
        const left = pair.left || pair.a || {};
        const right = pair.right || pair.b || {};
        const assetA = pair.asset_a ?? left.asset_id ?? left.asset?.id ?? left.id;
        const assetB = pair.asset_b ?? right.asset_id ?? right.asset?.id ?? right.id;
        const memeA = left.meme?.id ?? left.meme_id ?? pair.meme_a_id;
        const memeB = right.meme?.id ?? right.meme_id ?? pair.meme_b_id;

        const mergeTagsCheck = el('input', { type: 'checkbox', checked: true, dataset: { role: 'merge-tags' } });

        const centerCol = el('div', { class: 'dup-center' }, [
          el('span', { class: 'adm-badge adm-badge-warning', text: `pHash 距离: ${pair.phash_dist ?? '?'}` }),
          pair.dhash_dist !== undefined && pair.dhash_dist !== null
            ? el('span', { class: 'adm-badge adm-badge-muted', text: `dHash 距离: ${pair.dhash_dist}` })
            : null,
          el('label', { class: 'check-label text-xs' }, [mergeTagsCheck, '并入被删方标签']),
          el('button', {
            type: 'button',
            class: 'adm-btn adm-btn-primary adm-btn-sm',
            style: 'width:100%;',
            dataset: {
              toolAction: 'resolve-dup',
              keepSide: 'left',
              assetA,
              assetB,
              keepMemeId: memeA,
              deleteMemeId: memeB,
            },
            text: '← 保留左边（删右边）',
          }),
          el('button', {
            type: 'button',
            class: 'adm-btn adm-btn-primary adm-btn-sm',
            style: 'width:100%;',
            dataset: {
              toolAction: 'resolve-dup',
              keepSide: 'right',
              assetA,
              assetB,
              keepMemeId: memeB,
              deleteMemeId: memeA,
            },
            text: '保留右边（删左边） →',
          }),
          el('button', {
            type: 'button',
            class: 'adm-btn adm-btn-secondary adm-btn-sm',
            style: 'width:100%;',
            dataset: { toolAction: 'dismiss-dup', assetA, assetB },
            text: '不是重复（忽略）',
          }),
        ]);

        listContainer.appendChild(
          el('div', { class: 'dup-pair-card' }, [
            buildDupSideNode(left, '左边'),
            centerCol,
            buildDupSideNode(right, '右边'),
          ])
        );
      });
    }

    contentWrap.appendChild(
      el('div', { class: 'panel-card' }, [
        el('div', { class: 'panel-header' }, [
          el('div', {}, [
            el('h3', { class: 'panel-title', text: `疑似重复对比 (${state.duplicates.length})` }),
            el('p', { class: 'panel-subtitle', text: '按系统设置中的 SIMILAR_THRESHOLD 阈值筛选显示；被删除的一侧将永久删除并写入墓碑' }),
          ]),
        ]),
        listContainer,
      ])
    );
  }

  async function handleResolveDuplicate(btn) {
    const keepSide = btn.dataset.keepSide;
    const assetA = Number(btn.dataset.assetA);
    const assetB = Number(btn.dataset.assetB);
    const keepMemeId = Number(btn.dataset.keepMemeId);
    const deleteMemeId = Number(btn.dataset.deleteMemeId);
    const card = btn.closest('.dup-pair-card');
    const mergeTags = Boolean(card?.querySelector('[data-role="merge-tags"]')?.checked);

    const ok = await confirmDialog({
      title: '确认裁决疑似重复',
      message: `将保留梗图 #${keepMemeId}，并永久删除梗图 #${deleteMemeId}（写入墓碑，不可恢复）！确定执行吗？`,
      confirmText: `保留 #${keepMemeId}，永久删除 #${deleteMemeId}`,
      danger: true,
    });
    if (!ok) return;

    try {
      await api.post('/api/admin/duplicates/resolve', {
        asset_a: assetA,
        asset_b: assetB,
        keep: keepSide,
        keep_meme_id: keepMemeId,
        delete_meme_id: deleteMemeId,
        merge_tags: mergeTags,
      });
      toast(`已保留 #${keepMemeId} 并永久删除 #${deleteMemeId}`, 'success');
      loadAndRenderDuplicates();
    } catch (err) {
      toast(`处理重复对失败：${errMsg(err)}`, 'error');
    }
  }

  async function handleDismissDuplicate(btn) {
    const assetA = Number(btn.dataset.assetA);
    const assetB = Number(btn.dataset.assetB);
    try {
      await api.post('/api/admin/duplicates/dismiss', { asset_a: assetA, asset_b: assetB });
      toast('已标记为非重复', 'success');
      loadAndRenderDuplicates();
    } catch (err) {
      toast(`忽略重复对失败：${errMsg(err)}`, 'error');
    }
  }

  // ---------- 3. 墓碑记录列表 ----------

  async function loadAndRenderTombstones() {
    clearNode(contentWrap);
    contentWrap.appendChild(el('div', { class: 'empty-state', text: '正在加载墓碑记录…' }));
    try {
      const res = await api.get('/api/admin/tombstones');
      state.tombstones = Array.isArray(res) ? res : res?.items || res?.tombstones || [];
      renderTombstonesSection();
    } catch (err) {
      clearNode(contentWrap);
      contentWrap.appendChild(el('div', { class: 'empty-state text-danger', text: `加载墓碑失败：${errMsg(err)}` }));
    }
  }

  function renderTombstonesSection() {
    clearNode(contentWrap);
    const tbody = el('tbody');
    state.tombstones.forEach((t) => {
      tbody.appendChild(
        el('tr', {}, [
          el('td', { class: 'mono', text: `#${t.id}` }),
          el('td', { text: t.meme_title || '—' }),
          el('td', { class: 'mono text-xs', text: t.sha256 || '—' }),
          el('td', { class: 'mono text-xs', text: t.discord_item_id || '—' }),
          el('td', { class: 'text-xs text-secondary', text: format.localTime(t.created_at) }),
          el('td', {}, [
            el('button', {
              type: 'button',
              class: 'adm-btn adm-btn-danger-outline adm-btn-xs',
              dataset: { toolAction: 'delete-tombstone', id: t.id },
              text: '移除墓碑',
            }),
          ]),
        ])
      );
    });

    contentWrap.appendChild(
      el('div', { class: 'panel-card' }, [
        el('div', { class: 'panel-header' }, [
          el('div', {}, [
            el('h3', { class: 'panel-title', text: `已删除图片墓碑 (${state.tombstones.length})` }),
            el('p', { class: 'panel-subtitle', text: '移除墓碑后，下次全量重扫或同步遇到该附件/哈希时将允许重新导入' }),
          ]),
        ]),
        state.tombstones.length === 0
          ? el('div', { class: 'empty-state', text: '暂无墓碑记录' })
          : el('div', { class: 'adm-table-wrap' }, [
              el('table', { class: 'adm-table' }, [
                el('thead', {}, [
                  el('tr', {}, [
                    el('th', { text: 'ID' }),
                    el('th', { text: '原梗图标题' }),
                    el('th', { text: 'SHA-256' }),
                    el('th', { text: 'Discord 附件项 ID' }),
                    el('th', { text: '删除时间' }),
                    el('th', { text: '操作' }),
                  ]),
                ]),
                tbody,
              ]),
            ]),
      ])
    );
  }

  async function handleDeleteTombstone(id) {
    const ok = await confirmDialog({
      title: '移除墓碑记录',
      message: `确定移除墓碑 #${id} 吗？移除后该图片在下次全量扫描中可能会被重新导入。`,
      confirmText: '确认移除',
      danger: true,
    });
    if (!ok) return;
    try {
      await api.del(`/api/admin/tombstones/${id}`);
      toast(`已移除墓碑 #${id}`, 'success');
      loadAndRenderTombstones();
    } catch (err) {
      toast(`移除墓碑失败：${errMsg(err)}`, 'error');
    }
  }

  // ---------- 4. 维护任务与导出 JSON (21.5 & 23) ----------

  function renderMaintenancePanel() {
    clearNode(contentWrap);

    const orphanInfoBox = el('div', { class: 'text-xs text-secondary', style: 'margin-top:6px;' });
    const orphanBtnRow = el('div', { style: 'display:flex; gap:6px; flex-wrap:wrap;' }, [
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-secondary adm-btn-sm',
        dataset: { toolAction: 'scan-orphans' },
        text: '扫描孤立文件',
      }),
    ]);

    if (state.orphanScanResult) {
      const cnt = state.orphanScanResult.count ?? state.orphanScanResult.files_count ?? 0;
      const sz = state.orphanScanResult.total_bytes ?? state.orphanScanResult.size_bytes ?? state.orphanScanResult.total_size ?? 0;
      orphanInfoBox.textContent = `最近扫描结果：发现 ${cnt} 个孤立文件，共占用 ${format.bytes(sz)}`;
      if (cnt > 0) {
        orphanBtnRow.appendChild(
          el('button', {
            type: 'button',
            class: 'adm-btn adm-btn-danger adm-btn-sm',
            dataset: { toolAction: 'clean-orphans' },
            text: `确认清理 (${cnt} 个)`,
          })
        );
      }
    }

    contentWrap.appendChild(
      el('div', { class: 'panel-card' }, [
        el('div', { class: 'panel-header' }, [
          el('div', {}, [
            el('h3', { class: 'panel-title', text: '系统维护任务' }),
            el('p', { class: 'panel-subtitle', text: '维护任务同一时间只运行一个，实时进度与预计剩余时间显示在顶部状态条' }),
          ]),
        ]),
        el('div', { class: 'maint-grid' }, [
          el('div', { class: 'maint-item' }, [
            el('div', {}, [
              el('strong', { text: '补全缩略图与哈希' }),
              el('p', { class: 'text-xs text-secondary', style: 'margin:6px 0 0;', text: '为缺少缩略图、动图预览或感知哈希的资产补全生成并更新索引。' }),
            ]),
            el('button', {
              type: 'button',
              class: 'adm-btn adm-btn-secondary adm-btn-sm',
              dataset: { toolAction: 'run-maint', task: 'backfill' },
              text: '执行补全',
            }),
          ]),
          el('div', { class: 'maint-item' }, [
            el('div', {}, [
              el('strong', { text: '重算疑似重复' }),
              el('p', { class: 'text-xs text-secondary', style: 'margin:6px 0 0;', text: '对全库所有图片资产重新执行两两感知哈希比对并更新 similar_pairs。' }),
            ]),
            el('button', {
              type: 'button',
              class: 'adm-btn adm-btn-secondary adm-btn-sm',
              dataset: { toolAction: 'run-maint', task: 'similar' },
              text: '全量重算',
            }),
          ]),
          el('div', { class: 'maint-item' }, [
            el('div', {}, [
              el('strong', { text: '重建全文检索索引' }),
              el('p', { class: 'text-xs text-secondary', style: 'margin:6px 0 0;', text: '清空并重新构建 SQLite FTS5 二元组/单字全文检索表 memes_fts。' }),
            ]),
            el('button', {
              type: 'button',
              class: 'adm-btn adm-btn-secondary adm-btn-sm',
              dataset: { toolAction: 'run-maint', task: 'reindex' },
              text: '重建索引',
            }),
          ]),
          el('div', { class: 'maint-item' }, [
            el('div', {}, [
              el('strong', { text: '清理孤立文件' }),
              el('p', { class: 'text-xs text-secondary', style: 'margin:6px 0 0;', text: '先扫描 uploads/ 与 thumbs/ 中无数据库引用的残留文件，确认后再删除。' }),
              orphanInfoBox,
            ]),
            orphanBtnRow,
          ]),
        ]),
      ])
    );

    contentWrap.appendChild(
      el('div', { class: 'panel-card' }, [
        el('div', { class: 'panel-header' }, [
          el('div', {}, [
            el('h3', { class: 'panel-title', text: '导出全部元数据 (JSON)' }),
            el('p', { class: 'panel-subtitle', text: '流式下载所有非敏感运行设置、来源、梗图及资产信息、标签别名与墓碑（不含任何密钥）' }),
          ]),
          el('a', {
            href: '/api/admin/export.json',
            class: 'adm-btn adm-btn-primary adm-btn-sm',
            download: '',
            text: '⬇ 下载 export.json',
          }),
        ]),
      ])
    );
  }

  async function handleRunMaintenance(task) {
    try {
      const res = await api.post(`/api/admin/maintenance/${task}`, {});
      if (res && res.status === 'busy') {
        toast('已有另一个维护任务正在运行，请等待其完成', 'warning');
      } else {
        toast('维护任务已启动，请查看顶栏进度条', 'success');
        pollStatus();
      }
    } catch (err) {
      toast(`启动维护任务失败：${errMsg(err)}`, 'error');
    }
  }

  async function handleScanOrphans() {
    try {
      const res = await api.post('/api/admin/maintenance/orphans', { dry_run: true, confirm: false, mode: 'scan' });
      if (res && res.status === 'busy') {
        toast('已有维护任务在运行，请稍候', 'warning');
        return;
      }
      state.orphanScanResult = res || { count: 0, total_bytes: 0 };
      renderMaintenancePanel();
      const cnt = state.orphanScanResult.count ?? state.orphanScanResult.files_count ?? 0;
      toast(cnt > 0 ? `扫描发现 ${cnt} 个孤立文件` : '未发现孤立文件', cnt > 0 ? 'warning' : 'success');
    } catch (err) {
      toast(`扫描孤立文件失败：${errMsg(err)}`, 'error');
    }
  }

  async function handleCleanOrphans() {
    const cnt = state.orphanScanResult?.count ?? state.orphanScanResult?.files_count ?? 0;
    const sz = state.orphanScanResult?.total_bytes ?? state.orphanScanResult?.size_bytes ?? state.orphanScanResult?.total_size ?? 0;
    const ok = await confirmDialog({
      title: '确认永久删除孤立文件',
      message: `即将永久删除扫描出的 ${cnt} 个孤立文件（共 ${format.bytes(sz)}），不可恢复！确定删除吗？`,
      confirmText: `删除 ${cnt} 个文件`,
      danger: true,
    });
    if (!ok) return;
    try {
      await api.post('/api/admin/maintenance/orphans', { dry_run: false, confirm: true, delete: true, mode: 'delete' });
      state.orphanScanResult = null;
      renderMaintenancePanel();
      pollStatus();
      toast('已完成孤立文件清理', 'success');
    } catch (err) {
      toast(`清理孤立文件失败：${errMsg(err)}`, 'error');
    }
  }

  return {
    mount,
    onActivate,
  };
}
