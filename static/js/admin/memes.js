// Tab 1: 梗图管理 (static/js/admin/memes.js)
// 对应规格 21.3、16.1~16.4、16.7~16.10、18.2 (admin_memes)，修复 B-02、B-32

export function createMemesTab(container, ctx) {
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
    pollStatus,
    extractHighlightTerms,
    highlightText,
    openLightbox,
  } = ctx;

  const state = {
    page: 1,
    pageSize: 24,
    total: 0,
    items: [],
    sources: [],
    filters: {
      status: '',
      source_id: '',
      type: '',
      q: '',
      sort: 'created_at',
      manual_edited: false,
      outdated_prompt: false,
      sensitive: false,
    },
    // 按选择先后顺序维护 ID 数组（供“按选择顺序合并”使用）
    selectedIds: [],
    lastClickedIndex: null,
    revealedIds: new Set(),
    loading: false,
  };

  let els = {};

  function mount() {
    clearNode(container);

    const statusSelect = el('select', { class: 'adm-select adm-select-sm', 'aria-label': '分析状态筛选' }, [
      el('option', { value: '', text: '全部状态' }),
      el('option', { value: 'success', text: '成功 (success)' }),
      el('option', { value: 'pending', text: '待处理 (pending)' }),
      el('option', { value: 'failed', text: '失败 (failed)' }),
      el('option', { value: 'rejected', text: '被拒绝 (rejected)' }),
    ]);

    const sourceSelect = el('select', { class: 'adm-select adm-select-sm', 'aria-label': '来源筛选' }, [
      el('option', { value: '', text: '全部来源' }),
    ]);

    const typeSelect = el('select', { class: 'adm-select adm-select-sm', 'aria-label': '图片类型筛选' }, [
      el('option', { value: '', text: '全部类型' }),
      el('option', { value: 'single', text: '单图' }),
      el('option', { value: 'multi', text: '多图组' }),
      el('option', { value: 'animated', text: '动图 (GIF/WebP/APNG)' }),
    ]);

    const sortSelect = el('select', { class: 'adm-select adm-select-sm', 'aria-label': '排序依据' }, [
      el('option', { value: 'created_at', text: '按入库时间' }),
      el('option', { value: 'posted_at', text: '按原帖时间' }),
      el('option', { value: 'relevance', text: '按相关度' }),
    ]);

    const searchInput = el('input', {
      type: 'search',
      class: 'adm-input adm-input-sm',
      placeholder: '搜索关键词 / tag:猫猫 / text:文字 / -排除词',
    });

    const manualCheck = el('input', { type: 'checkbox' });
    const outdatedCheck = el('input', { type: 'checkbox' });
    const sensitiveCheck = el('input', { type: 'checkbox' });

    const pageSizeSelect = el('select', { class: 'adm-select adm-select-sm', 'aria-label': '每页数量' }, [
      el('option', { value: '24', text: '每页 24 条' }),
      el('option', { value: '48', text: '每页 48 条' }),
      el('option', { value: '96', text: '每页 96 条' }),
    ]);

    const filterCard = el('div', { class: 'panel-card' }, [
      el('div', { class: 'memes-filter-bar' }, [
        statusSelect,
        sourceSelect,
        typeSelect,
        sortSelect,
        el('div', { class: 'filter-search-box' }, [
          searchInput,
          el('button', { type: 'button', class: 'adm-btn adm-btn-primary adm-btn-sm', dataset: { memeAction: 'apply-filter' }, text: '搜索' }),
          el('button', { type: 'button', class: 'adm-btn adm-btn-ghost adm-btn-sm', dataset: { memeAction: 'reset-filter' }, text: '重置筛选' }),
        ]),
        pageSizeSelect,
      ]),
      el('div', { class: 'filter-checks' }, [
        el('label', { class: 'check-label' }, [manualCheck, '仅看人工编辑过']),
        el('label', { class: 'check-label' }, [outdatedCheck, '提示词非当前版本']),
        el('label', { class: 'check-label' }, [sensitiveCheck, '敏感内容（剧透 / NSFW）']),
        el('span', { class: 'text-muted text-xs', style: 'margin-left:auto;', text: '提示：按住 Shift 点击卡片复选框可连选' }),
      ]),
    ]);

    const summarySpan = el('span', { class: 'text-secondary text-xs', text: '加载中…' });
    const toolbar = el('div', { class: 'memes-toolbar' }, [
      summarySpan,
      el('div', { style: 'display:flex; gap:6px; flex-wrap:wrap;' }, [
        el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-sm', dataset: { memeAction: 'select-page' }, text: '全选本页' }),
        el('button', { type: 'button', class: 'adm-btn adm-btn-ghost adm-btn-sm', dataset: { memeAction: 'clear-selection' }, text: '清空已选' }),
        el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-sm', dataset: { memeAction: 'refresh' }, text: '刷新' }),
      ]),
    ]);

    const grid = el('div', { class: 'adm-memes-grid' });
    const pagination = el('div', { class: 'pagination-bar', hidden: true });
    const batchBar = el('div', { class: 'batch-float-bar', hidden: true });

    els = {
      statusSelect,
      sourceSelect,
      typeSelect,
      sortSelect,
      searchInput,
      manualCheck,
      outdatedCheck,
      sensitiveCheck,
      pageSizeSelect,
      summarySpan,
      grid,
      pagination,
      batchBar,
    };

    container.appendChild(filterCard);
    container.appendChild(toolbar);
    container.appendChild(grid);
    container.appendChild(pagination);
    container.appendChild(batchBar);

    bindEvents();
    loadSourcesForFilter();
    loadMemes();
  }

  function onActivate(options = {}) {
    if (options && options.focusMemeId) {
      state.filters.q = '';
      els.searchInput.value = '';
      openEditModal(options.focusMemeId);
    }
    loadSourcesForFilter();
    loadMemes();
  }

  function bindEvents() {
    const triggerFilter = () => {
      state.filters.status = els.statusSelect.value;
      state.filters.source_id = els.sourceSelect.value;
      state.filters.type = els.typeSelect.value;
      state.filters.sort = els.sortSelect.value;
      state.filters.q = els.searchInput.value.trim();
      state.filters.manual_edited = els.manualCheck.checked;
      state.filters.outdated_prompt = els.outdatedCheck.checked;
      state.filters.sensitive = els.sensitiveCheck.checked;
      state.pageSize = Number(els.pageSizeSelect.value) || 24;
      state.page = 1;
      state.lastClickedIndex = null;
      loadMemes();
    };

    [
      els.statusSelect,
      els.sourceSelect,
      els.typeSelect,
      els.sortSelect,
      els.manualCheck,
      els.outdatedCheck,
      els.sensitiveCheck,
      els.pageSizeSelect,
    ].forEach((ctrl) => ctrl.addEventListener('change', triggerFilter));

    els.searchInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        triggerFilter();
      }
    });

    container.addEventListener('click', (e) => {
      // 处理卡片选择（支持 Shift 连选）
      const selectWrap = e.target.closest('[data-select-id]');
      if (selectWrap) {
        const checkbox = selectWrap.querySelector('input[type="checkbox"]');
        if (e.target !== checkbox) {
          e.preventDefault();
          checkbox.checked = !checkbox.checked;
        }
        const id = Number(selectWrap.dataset.selectId);
        const idx = Number(selectWrap.dataset.index);
        handleCardSelect(id, idx, checkbox.checked, e.shiftKey);
        return;
      }

      const actionBtn = e.target.closest('[data-meme-action]');
      if (!actionBtn) return;
      const action = actionBtn.dataset.memeAction;
      const id = actionBtn.dataset.id ? Number(actionBtn.dataset.id) : null;

      switch (action) {
        case 'apply-filter':
          triggerFilter();
          break;
        case 'reset-filter':
          resetFilters();
          break;
        case 'refresh':
          loadMemes();
          break;
        case 'select-page':
          selectAllOnPage();
          break;
        case 'clear-selection':
          clearSelection();
          break;
        case 'reveal-media':
          if (id) {
            state.revealedIds.add(id);
            const media = actionBtn.closest('.adm-card-media');
            if (media) media.classList.remove('is-blurred');
            actionBtn.remove();
          }
          break;
        case 'preview': {
          const targetMeme = state.items.find((m) => m.id === id);
          if (targetMeme && typeof openLightbox === 'function') {
            openLightbox(targetMeme);
          }
          break;
        }
        case 'edit':
          if (id) openEditModal(id);
          break;
        case 'reanalyze-one':
          if (id) handleSingleReanalyze(id);
          break;
        case 'split-one':
          if (id) handleSplitMeme(id);
          break;
        case 'delete-one':
          if (id) handleSingleDelete(id);
          break;
        case 'goto-page': {
          const targetPage = Number(actionBtn.dataset.page);
          if (targetPage >= 1 && targetPage !== state.page) {
            state.page = targetPage;
            state.lastClickedIndex = null;
            loadMemes();
          }
          break;
        }
        case 'jump-page': {
          const jumpInput = els.pagination.querySelector('[data-role="jump-input"]');
          const totalPages = Math.max(1, Math.ceil(state.total / state.pageSize));
          const p = Math.min(totalPages, Math.max(1, Number(jumpInput?.value) || 1));
          if (p !== state.page) {
            state.page = p;
            state.lastClickedIndex = null;
            loadMemes();
          }
          break;
        }
        case 'batch-delete':
          handleBatchDelete();
          break;
        case 'batch-reanalyze':
          handleBatchReanalyze();
          break;
        case 'batch-add-tags':
          handleBatchTags('add_tags');
          break;
        case 'batch-remove-tags':
          handleBatchTags('remove_tags');
          break;
        case 'batch-sensitive':
          handleBatchSensitive();
          break;
        case 'batch-merge':
          handleBatchMerge();
          break;
        case 'batch-split':
          handleBatchSplit();
          break;
        default:
          break;
      }
    });
  }

  function resetFilters() {
    els.statusSelect.value = '';
    els.sourceSelect.value = '';
    els.typeSelect.value = '';
    els.sortSelect.value = 'created_at';
    els.searchInput.value = '';
    els.manualCheck.checked = false;
    els.outdatedCheck.checked = false;
    els.sensitiveCheck.checked = false;
    state.filters = {
      status: '',
      source_id: '',
      type: '',
      q: '',
      sort: 'created_at',
      manual_edited: false,
      outdated_prompt: false,
      sensitive: false,
    };
    state.page = 1;
    state.lastClickedIndex = null;
    loadMemes();
  }

  async function loadSourcesForFilter() {
    try {
      const data = await api.get('/api/admin/sources');
      const rawList = Array.isArray(data) ? data : data?.items || data?.sources || [];
      const flat = [];
      const walk = (list, prefix = '') => {
        for (const s of list) {
          const label = prefix + (s.note || s.name || s.channel_id || `来源 #${s.id}`);
          flat.push({ id: s.id, label });
          if (Array.isArray(s.children) && s.children.length > 0) {
            walk(s.children, '  └ ');
          }
        }
      };
      walk(rawList);
      state.sources = flat;
      const curVal = els.sourceSelect.value;
      clearNode(els.sourceSelect);
      els.sourceSelect.appendChild(el('option', { value: '', text: '全部来源' }));
      flat.forEach((s) => {
        els.sourceSelect.appendChild(el('option', { value: String(s.id), text: s.label }));
      });
      els.sourceSelect.value = curVal;
    } catch {
      // 忽略来源下拉加载失败
    }
  }

  async function loadMemes() {
    if (state.loading) return;
    state.loading = true;
    els.summarySpan.textContent = '正在加载梗图列表…';

    const params = new URLSearchParams();
    params.set('page', String(state.page));
    params.set('page_size', String(state.pageSize));
    if (state.filters.status) params.set('status', state.filters.status);
    if (state.filters.source_id) params.set('source_id', state.filters.source_id);
    if (state.filters.type) params.set('type', state.filters.type);
    if (state.filters.q) params.set('q', state.filters.q);
    if (state.filters.sort) params.set('sort', state.filters.sort);
    if (state.filters.manual_edited) params.set('manual_edited', 'true');
    if (state.filters.outdated_prompt) params.set('outdated_prompt', 'true');
    if (state.filters.sensitive) params.set('sensitive', 'true');

    try {
      const data = await api.get(`/api/admin/memes?${params.toString()}`);
      state.items = Array.isArray(data?.items) ? data.items : [];
      state.total = Number(data?.total) || 0;

      // 若当前页超出最大页码（例如批量删除后），自动回退到最后一页
      const totalPages = Math.max(1, Math.ceil(state.total / state.pageSize));
      if (state.page > totalPages) {
        state.page = totalPages;
        state.loading = false;
        return loadMemes();
      }

      renderGrid();
      renderPagination();
      renderBatchBar();
    } catch (err) {
      clearNode(els.grid);
      els.grid.appendChild(el('div', { class: 'empty-state text-danger', text: `加载梗图失败：${errMsg(err)}` }));
      els.summarySpan.textContent = '加载失败';
    } finally {
      state.loading = false;
    }
  }

  function createBadgeSvg(kind) {
    const NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('width', '12');
    svg.setAttribute('height', '12');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2.2');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    if (kind === 'multi') {
      const r = document.createElementNS(NS, 'rect');
      r.setAttribute('x', '3');
      r.setAttribute('y', '4');
      r.setAttribute('width', '13');
      r.setAttribute('height', '13');
      r.setAttribute('rx', '2');
      const p = document.createElementNS(NS, 'path');
      p.setAttribute('d', 'M8 20h10a2 2 0 0 0 2-2V8');
      svg.appendChild(r);
      svg.appendChild(p);
    } else if (kind === 'long') {
      const r = document.createElementNS(NS, 'rect');
      r.setAttribute('x', '6');
      r.setAttribute('y', '2');
      r.setAttribute('width', '12');
      r.setAttribute('height', '20');
      r.setAttribute('rx', '2');
      const l1 = document.createElementNS(NS, 'line');
      l1.setAttribute('x1', '9');
      l1.setAttribute('y1', '8');
      l1.setAttribute('x2', '15');
      l1.setAttribute('y2', '8');
      const l2 = document.createElementNS(NS, 'line');
      l2.setAttribute('x1', '9');
      l2.setAttribute('y1', '12');
      l2.setAttribute('x2', '15');
      l2.setAttribute('y2', '12');
      const l3 = document.createElementNS(NS, 'line');
      l3.setAttribute('x1', '9');
      l3.setAttribute('y1', '16');
      l3.setAttribute('x2', '13');
      l3.setAttribute('y2', '16');
      svg.appendChild(r);
      svg.appendChild(l1);
      svg.appendChild(l2);
      svg.appendChild(l3);
    }
    return svg;
  }

  function statusBadgeNode(status) {
    const map = {
      success: { cls: 'adm-badge-success', label: '成功' },
      pending: { cls: 'adm-badge-accent', label: '待处理' },
      failed: { cls: 'adm-badge-danger', label: '失败' },
      rejected: { cls: 'adm-badge-warning', label: '被拒绝' },
    };
    const info = map[status] || { cls: 'adm-badge-muted', label: status || '未知' };
    return el('span', { class: `adm-badge ${info.cls}`, text: info.label });
  }

  function renderGrid() {
    clearNode(els.grid);
    const totalPages = Math.max(1, Math.ceil(state.total / state.pageSize));
    els.summarySpan.textContent = `共 ${state.total} 条记录 · 第 ${state.page}/${totalPages} 页`;

    if (state.items.length === 0) {
      els.grid.appendChild(el('div', { class: 'empty-state', style: 'grid-column: 1 / -1;', text: '没有符合筛选条件的梗图' }));
      return;
    }

    const selectedSet = new Set(state.selectedIds);
    const hlTerms = typeof extractHighlightTerms === 'function' ? extractHighlightTerms(state.filters.q) : [];

    state.items.forEach((meme, idx) => {
      const isSelected = selectedSet.has(meme.id);
      const cover = Array.isArray(meme.assets) && meme.assets.length > 0 ? meme.assets[0] : null;
      const thumbSrc = cover ? cover.thumb_url || cover.url : '';
      const isSensitive = Boolean(meme.is_spoiler || meme.is_nsfw);
      const shouldBlur = isSensitive && !state.revealedIds.has(meme.id);

      const selectIdx = state.selectedIds.indexOf(meme.id);
      const checkbox = el('input', { type: 'checkbox', checked: isSelected });
      const selectLabel = el(
        'label',
        {
          class: 'adm-card-select',
          dataset: { selectId: meme.id, index: idx },
        },
        [checkbox, el('span', { text: isSelected ? `#${meme.id} (${selectIdx + 1})` : `#${meme.id}` })]
      );

      const mediaBadges = [];
      const imgCount = meme.image_count ?? (Array.isArray(meme.assets) ? meme.assets.length : 1);
      if (imgCount > 1) {
        mediaBadges.push(el('span', { class: 'media-pill' }, [createBadgeSvg('multi'), String(imgCount)]));
      }
      if (meme.is_animated) mediaBadges.push(el('span', { class: 'media-pill', text: 'GIF' }));
      if (meme.is_long) {
        mediaBadges.push(el('span', { class: 'media-pill' }, [createBadgeSvg('long'), '长图']));
      }
      if (meme.is_spoiler) mediaBadges.push(el('span', { class: 'media-pill', text: '剧透' }));
      if (meme.is_nsfw) mediaBadges.push(el('span', { class: 'media-pill', text: 'NSFW' }));

      const mediaNode = el('div', { class: `adm-card-media${shouldBlur ? ' is-blurred' : ''}` }, [
        selectLabel,
        mediaBadges.length > 0 ? el('div', { class: 'adm-card-badges' }, mediaBadges) : null,
        thumbSrc
          ? el('img', {
              src: thumbSrc,
              alt: meme.title || `梗图 #${meme.id}`,
              loading: 'lazy',
              style: 'cursor:pointer;',
              dataset: { memeAction: 'preview', id: meme.id },
            })
          : el('span', { class: 'text-muted text-xs', text: '无图片资源' }),
        shouldBlur
          ? el('button', {
              type: 'button',
              class: 'adm-btn adm-btn-secondary adm-btn-xs',
              style: 'position:absolute; bottom:8px; right:8px; z-index:2;',
              dataset: { memeAction: 'reveal-media', id: meme.id },
              text: '显示敏感图',
            })
          : null,
      ]);

      const metaLines = [];
      metaLines.push(
        el('div', {}, [
          `原帖：${format.localTime(meme.posted_at)}`,
          meme.created_at ? ` · 入库：${format.localTime(meme.created_at)}` : '',
        ])
      );

      const statusExtra = [];
      if (meme.retry_count > 0) statusExtra.push(`重试 ${meme.retry_count} 次`);
      if (meme.next_attempt_at) statusExtra.push(`下次尝试：${format.localTime(meme.next_attempt_at)}`);
      if (meme.is_manual_edited) statusExtra.push('已人工编辑');
      if (meme.prompt_version) statusExtra.push(`提示词:${meme.prompt_version}`);
      if (statusExtra.length > 0) {
        metaLines.push(el('div', { text: statusExtra.join(' · ') }));
      }

      // ROUND2 §4.2: 移除“原消息↗ / 原图链接↗”按钮，保留来源名与分享页链接
      const linksRow = el('div', { style: 'display:flex; gap:8px; flex-wrap:wrap;' });
      if (meme.source && meme.source.name) {
        linksRow.appendChild(el('span', { text: `来源：${meme.source.name}` }));
      }
      if (meme.analysis_status === 'success') {
        linksRow.appendChild(el('a', { href: meme.share_url || `/m/${meme.id}`, target: '_blank', rel: 'noopener', text: '分享页↗' }));
      }
      if (linksRow.childNodes.length > 0) {
        metaLines.push(linksRow);
      }

      // ROUND2 §5.3: 卡片最多展示 5 个柔和色底胶囊标签，超出显示 +N（编辑弹窗内查看编辑全部）
      const tagsWrap = el('div', { class: 'adm-card-tags' });
      const allTags = Array.isArray(meme.tags) ? meme.tags : [];
      allTags.slice(0, 5).forEach((t) => {
        tagsWrap.appendChild(el('span', { class: 'tag-chip', text: t }));
      });
      if (allTags.length > 5) {
        tagsWrap.appendChild(
          el('span', {
            class: 'tag-chip tag-chip-more',
            title: allTags.slice(5).join('、'),
            text: `+${allTags.length - 5}`,
          })
        );
      }

      const titleContent =
        hlTerms.length > 0 && typeof highlightText === 'function'
          ? highlightText(meme.title || '（无标题）', hlTerms)
          : meme.title || '（无标题）';
      const descContent =
        meme.description && hlTerms.length > 0 && typeof highlightText === 'function'
          ? highlightText(meme.description, hlTerms)
          : meme.description;

      const card = el('article', { class: `adm-meme-card${isSelected ? ' is-selected' : ''}`, dataset: { cardId: meme.id } }, [
        mediaNode,
        el('div', { class: 'adm-card-body' }, [
          el('div', { class: 'adm-card-title-row' }, [
            el('h4', { class: 'adm-card-title' }, [titleContent]),
            statusBadgeNode(meme.analysis_status),
          ]),
          meme.description ? el('p', { class: 'adm-card-desc' }, [descContent]) : null,
          meme.error_message ? el('div', { class: 'adm-card-error', text: `错误：${meme.error_message}` }) : null,
          tagsWrap.childNodes.length > 0 ? tagsWrap : null,
          el('div', { class: 'adm-card-meta' }, metaLines),
        ]),
        el('div', { class: 'adm-card-actions' }, [
          el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-xs', dataset: { memeAction: 'edit', id: meme.id }, text: '编辑' }),
          el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-xs', dataset: { memeAction: 'reanalyze-one', id: meme.id }, text: '重分析' }),
          imgCount > 1
            ? el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-xs', dataset: { memeAction: 'split-one', id: meme.id }, text: '拆分' })
            : null,
          el('button', { type: 'button', class: 'adm-btn adm-btn-danger-outline adm-btn-xs', dataset: { memeAction: 'delete-one', id: meme.id }, text: '删除' }),
        ]),
      ]);

      els.grid.appendChild(card);
    });
  }

  // 页码分页（修复 B-32：真实页码 + 总页数 + 任意页跳转）
  function renderPagination() {
    clearNode(els.pagination);
    const totalPages = Math.max(1, Math.ceil(state.total / state.pageSize));
    if (state.total === 0) {
      els.pagination.hidden = true;
      return;
    }
    els.pagination.hidden = false;

    const nums = el('div', { class: 'page-numbers' });
    nums.appendChild(
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-secondary adm-btn-sm',
        disabled: state.page <= 1,
        dataset: { memeAction: 'goto-page', page: state.page - 1 },
        text: '上一页',
      })
    );

    const pagesToShow = new Set([1, totalPages, state.page - 2, state.page - 1, state.page, state.page + 1, state.page + 2]);
    const sortedPages = Array.from(pagesToShow)
      .filter((p) => p >= 1 && p <= totalPages)
      .sort((a, b) => a - b);

    let prev = 0;
    for (const p of sortedPages) {
      if (p - prev > 1) {
        nums.appendChild(el('span', { class: 'text-muted', style: 'padding:0 4px;', text: '…' }));
      }
      nums.appendChild(
        el('button', {
          type: 'button',
          class: `adm-btn adm-btn-sm ${p === state.page ? 'adm-btn-primary' : 'adm-btn-secondary'}`,
          dataset: { memeAction: 'goto-page', page: p },
          text: String(p),
        })
      );
      prev = p;
    }

    nums.appendChild(
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-secondary adm-btn-sm',
        disabled: state.page >= totalPages,
        dataset: { memeAction: 'goto-page', page: state.page + 1 },
        text: '下一页',
      })
    );

    const jumpInput = el('input', {
      type: 'number',
      min: 1,
      max: totalPages,
      value: String(state.page),
      class: 'adm-input adm-input-sm',
      style: 'width: 72px;',
      dataset: { role: 'jump-input' },
    });
    jumpInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        const p = Math.min(totalPages, Math.max(1, Number(jumpInput.value) || 1));
        if (p !== state.page) {
          state.page = p;
          state.lastClickedIndex = null;
          loadMemes();
        }
      }
    });

    const jumpBox = el('div', { class: 'page-jump' }, [
      el('span', { class: 'text-secondary', text: `共 ${totalPages} 页，跳至` }),
      jumpInput,
      el('button', { type: 'button', class: 'adm-btn adm-btn-secondary adm-btn-sm', dataset: { memeAction: 'jump-page' }, text: '跳转' }),
    ]);

    els.pagination.appendChild(nums);
    els.pagination.appendChild(jumpBox);
  }

  // ---------- 多选与浮动操作栏 ----------

  function setSelected(id, checked) {
    const idx = state.selectedIds.indexOf(id);
    if (checked && idx === -1) {
      state.selectedIds.push(id);
    } else if (!checked && idx !== -1) {
      state.selectedIds.splice(idx, 1);
    }
  }

  function handleCardSelect(id, index, checked, shiftKey) {
    if (shiftKey && state.lastClickedIndex !== null && state.items.length > 0) {
      const start = Math.min(state.lastClickedIndex, index);
      const end = Math.max(state.lastClickedIndex, index);
      const step = state.lastClickedIndex <= index ? 1 : -1;
      for (let i = state.lastClickedIndex; step > 0 ? i <= end : i >= start; i += step) {
        const item = state.items[i];
        if (item) setSelected(item.id, checked);
      }
    } else {
      setSelected(id, checked);
    }
    state.lastClickedIndex = index;
    renderGrid();
    renderBatchBar();
  }

  function selectAllOnPage() {
    state.items.forEach((m) => setSelected(m.id, true));
    renderGrid();
    renderBatchBar();
  }

  function clearSelection() {
    state.selectedIds = [];
    state.lastClickedIndex = null;
    renderGrid();
    renderBatchBar();
  }

  function renderBatchBar() {
    clearNode(els.batchBar);
    const count = state.selectedIds.length;
    if (count === 0) {
      els.batchBar.hidden = true;
      return;
    }
    els.batchBar.hidden = false;

    const previewOrder = state.selectedIds.slice(0, 4).map((id) => `#${id}`).join(' → ');
    const orderHint = count > 4 ? `${previewOrder} …` : previewOrder;

    els.batchBar.appendChild(el('span', { class: 'batch-count', text: `已选 ${count} 项 (${orderHint})` }));
    els.batchBar.appendChild(
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-secondary adm-btn-sm',
        dataset: { memeAction: 'batch-reanalyze' },
        text: '重新分析',
      })
    );
    els.batchBar.appendChild(
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-secondary adm-btn-sm',
        dataset: { memeAction: 'batch-add-tags' },
        text: '+ 加标签',
      })
    );
    els.batchBar.appendChild(
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-secondary adm-btn-sm',
        dataset: { memeAction: 'batch-remove-tags' },
        text: '- 减标签',
      })
    );
    els.batchBar.appendChild(
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-secondary adm-btn-sm',
        dataset: { memeAction: 'batch-sensitive' },
        text: '剧透/NSFW',
      })
    );
    els.batchBar.appendChild(
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-secondary adm-btn-sm',
        disabled: count < 2,
        dataset: { memeAction: 'batch-merge' },
        title: count < 2 ? '至少按顺序选择 2 个梗图才能合并' : '按选择顺序合并为一个多图梗图',
        text: '合并',
      })
    );
    els.batchBar.appendChild(
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-secondary adm-btn-sm',
        dataset: { memeAction: 'batch-split' },
        text: '拆分',
      })
    );
    els.batchBar.appendChild(
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-danger adm-btn-sm',
        dataset: { memeAction: 'batch-delete' },
        text: '删除',
      })
    );
    els.batchBar.appendChild(
      el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-ghost adm-btn-sm',
        dataset: { memeAction: 'clear-selection' },
        text: '取消',
      })
    );
  }

  // ---------- 单条与批量操作 ----------

  async function handleSingleDelete(id) {
    const ok = await confirmDialog({
      title: '永久删除梗图',
      message: `确定永久删除梗图 #${id} 吗？删除后不可恢复，并将写入墓碑防止下次自动抓取复活。`,
      confirmText: '永久删除',
      danger: true,
    });
    if (!ok) return;
    try {
      await api.del(`/api/admin/memes/${id}`);
      setSelected(id, false);
      toast(`已永久删除 #${id}`, 'success');
      loadMemes();
    } catch (err) {
      toast(`删除失败：${errMsg(err)}`, 'error');
    }
  }

  async function handleBatchDelete() {
    const ids = [...state.selectedIds];
    if (ids.length === 0) return;
    const ok = await confirmDialog({
      title: '批量永久删除',
      message: `即将永久删除 ${ids.length} 个梗图，写入墓碑且不可恢复！确定继续吗？`,
      confirmText: `永久删除 ${ids.length} 个`,
      danger: true,
    });
    if (!ok) return;
    try {
      await api.post('/api/admin/memes/batch', { ids, action: 'delete' });
      state.selectedIds = [];
      toast(`已永久删除 ${ids.length} 个梗图`, 'success');
      loadMemes();
    } catch (err) {
      toast(`批量删除失败：${errMsg(err)}`, 'error');
    }
  }

  async function handleSingleReanalyze(id, memeObj = null) {
    const item = memeObj || state.items.find((m) => m.id === id);
    const isManual = Boolean(item?.is_manual_edited);
    const ok = await confirmDialog({
      title: isManual ? '覆盖人工编辑确认' : '重新分析梗图',
      message: isManual
        ? `梗图 #${id} 曾被人工编辑过，重新分析成功后将覆盖人工编辑内容并重置标记，确定继续吗？`
        : `确定将梗图 #${id} 重新加入 AI 分析队列吗？（重新分析完成前前台仍保留现有内容）`,
      confirmText: isManual ? '确认覆盖并重分析' : '加入队列',
      danger: isManual,
    });
    if (!ok) return false;
    try {
      await api.post(`/api/admin/memes/${id}/reanalyze`, { force: isManual });
      toast(`#${id} 已加入 AI 分析队列`, 'success');
      pollStatus();
      loadMemes();
      return true;
    } catch (err) {
      // 如果后端提示需要 force=true，再二次确认
      if (!isManual && (err?.status === 409 || String(errMsg(err)).includes('manual') || String(errMsg(err)).includes('人工'))) {
        return handleSingleReanalyze(id, { id, is_manual_edited: true });
      }
      toast(`重新分析失败：${errMsg(err)}`, 'error');
      return false;
    }
  }

  async function handleBatchReanalyze() {
    const ids = [...state.selectedIds];
    const includeManualInput = el('input', { type: 'checkbox' });
    const extra = el('label', { class: 'check-label', style: 'margin-top:8px;' }, [
      includeManualInput,
      '包括人工编辑过的梗图（将覆盖人工编辑结果）',
    ]);
    const ok = await confirmDialog({
      title: `批量重新分析 (${ids.length} 项)`,
      message: '默认跳过已人工编辑过的梗图；如需一并重跑请勾选下方选项：',
      confirmText: '加入队列',
      extraNode: extra,
    });
    if (!ok) return;
    try {
      await api.post('/api/admin/memes/batch', {
        ids,
        action: 'reanalyze',
        include_manual: includeManualInput.checked,
      });
      toast('已提交批量重新分析请求', 'success');
      pollStatus();
      loadMemes();
    } catch (err) {
      toast(`批量重新分析失败：${errMsg(err)}`, 'error');
    }
  }

  function handleBatchTags(action) {
    const ids = [...state.selectedIds];
    const isAdd = action === 'add_tags';
    const input = el('input', {
      type: 'text',
      class: 'adm-input',
      placeholder: '输入标签，多个标签用空格或逗号分隔',
    });

    const cancelBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary', text: '取消' });
    const submitBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-primary', text: isAdd ? '批量添加' : '批量移除' });

    cancelBtn.addEventListener('click', closeModal);
    submitBtn.addEventListener('click', async () => {
      const tags = input.value
        .split(/[,，\s]+/)
        .map((s) => s.trim())
        .filter(Boolean);
      if (tags.length === 0) {
        toast('请至少输入一个标签', 'warning');
        return;
      }
      submitBtn.disabled = true;
      try {
        await api.post('/api/admin/memes/batch', { ids, action, tags });
        closeModal();
        toast(isAdd ? '已批量添加标签' : '已批量移除标签', 'success');
        loadMemes();
      } catch (err) {
        toast(`操作失败：${errMsg(err)}`, 'error');
      } finally {
        submitBtn.disabled = false;
      }
    });

    openModal({
      title: `${isAdd ? '批量添加标签' : '批量移除标签'}（${ids.length} 项）`,
      size: 'sm',
      body: [
        el('div', { class: 'form-field' }, [
          el('label', { class: 'field-label', text: '标签列表' }),
          input,
        ]),
      ],
      footer: [cancelBtn, submitBtn],
    });
    input.focus();
  }

  function handleBatchSensitive() {
    const ids = [...state.selectedIds];
    const spoilerSelect = el('select', { class: 'adm-select' }, [
      el('option', { value: '', text: '保持不变' }),
      el('option', { value: 'true', text: '设为剧透 (Spoiler)' }),
      el('option', { value: 'false', text: '取消剧透' }),
    ]);
    const nsfwSelect = el('select', { class: 'adm-select' }, [
      el('option', { value: '', text: '保持不变' }),
      el('option', { value: 'true', text: '设为 NSFW' }),
      el('option', { value: 'false', text: '取消 NSFW' }),
    ]);

    const cancelBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary', text: '取消' });
    const saveBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-primary', text: '应用设置' });

    cancelBtn.addEventListener('click', closeModal);
    saveBtn.addEventListener('click', async () => {
      const payload = { ids, action: 'set_sensitive' };
      if (spoilerSelect.value !== '') payload.is_spoiler = spoilerSelect.value === 'true';
      if (nsfwSelect.value !== '') payload.is_nsfw = nsfwSelect.value === 'true';
      if (payload.is_spoiler === undefined && payload.is_nsfw === undefined) {
        toast('请至少选择一项要修改的敏感标记', 'warning');
        return;
      }
      saveBtn.disabled = true;
      try {
        await api.post('/api/admin/memes/batch', payload);
        closeModal();
        toast('已批量更新敏感标记', 'success');
        loadMemes();
      } catch (err) {
        toast(`更新失败：${errMsg(err)}`, 'error');
      } finally {
        saveBtn.disabled = false;
      }
    });

    openModal({
      title: `批量设置敏感内容标记（${ids.length} 项）`,
      size: 'sm',
      body: [
        el('div', { class: 'form-field' }, [el('label', { class: 'field-label', text: '剧透标记' }), spoilerSelect]),
        el('div', { class: 'form-field' }, [el('label', { class: 'field-label', text: 'NSFW 标记' }), nsfwSelect]),
      ],
      footer: [cancelBtn, saveBtn],
    });
  }

  function handleBatchMerge() {
    if (state.selectedIds.length < 2) {
      toast('请至少选择 2 个梗图进行合并', 'warning');
      return;
    }
    const orderedIds = [...state.selectedIds];
    const keepCheck = el('input', { type: 'checkbox', checked: true });
    const orderListBox = el('div', { class: 'edit-assets-list' });

    const renderOrderItems = () => {
      clearNode(orderListBox);
      orderedIds.forEach((id, idx) => {
        const found = state.items.find((m) => m.id === id);
        const title = found?.title ? ` · ${found.title}` : '';
        const upBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-ghost adm-btn-xs', disabled: idx === 0, text: '↑' });
        const downBtn = el('button', {
          type: 'button',
          class: 'adm-btn adm-btn-ghost adm-btn-xs',
          disabled: idx === orderedIds.length - 1,
          text: '↓',
        });
        upBtn.addEventListener('click', () => {
          [orderedIds[idx - 1], orderedIds[idx]] = [orderedIds[idx], orderedIds[idx - 1]];
          renderOrderItems();
        });
        downBtn.addEventListener('click', () => {
          [orderedIds[idx + 1], orderedIds[idx]] = [orderedIds[idx], orderedIds[idx + 1]];
          renderOrderItems();
        });

        orderListBox.appendChild(
          el('div', { class: 'edit-asset-item', style: 'cursor:default;' }, [
            el('span', { class: 'adm-badge adm-badge-accent', text: idx === 0 ? '目标封面' : `第 ${idx + 1} 组` }),
            el('div', { class: 'edit-asset-info', text: `#${id}${title}` }),
            upBtn,
            downBtn,
          ])
        );
      });
    };
    renderOrderItems();

    const cancelBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary', text: '取消' });
    const mergeBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-primary', text: '确认合并' });

    cancelBtn.addEventListener('click', closeModal);
    mergeBtn.addEventListener('click', async () => {
      mergeBtn.disabled = true;
      try {
        await api.post('/api/admin/memes/merge', {
          ids: orderedIds,
          keep_analysis: keepCheck.checked,
        });
        closeModal();
        state.selectedIds = [];
        toast(`已合并到梗图 #${orderedIds[0]}`, 'success');
        pollStatus();
        loadMemes();
      } catch (err) {
        toast(`合并失败：${errMsg(err)}`, 'error');
      } finally {
        mergeBtn.disabled = false;
      }
    });

    openModal({
      title: `合并 ${orderedIds.length} 个梗图`,
      body: [
        el('p', {
          class: 'text-secondary text-xs',
          style: 'margin:0 0 10px;',
          text: '第一个梗图为保留目标，其余梗图的图片资产将按以下顺序追加到目标后（不写墓碑）：',
        }),
        orderListBox,
        el('label', { class: 'check-label', style: 'margin-top:10px;' }, [
          keepCheck,
          '保留目标梗图现有分析结果并将标签取并集（不勾选则重新加入 AI 分析队列）',
        ]),
      ],
      footer: [cancelBtn, mergeBtn],
    });
  }

  // 拆分与单张移出冲突对话框（规格 16.4 & 16.8）
  function askConflictResolution(conflicts, actionTitle) {
    return new Promise((resolve) => {
      let settled = false;
      const conflictDesc = Array.isArray(conflicts)
        ? conflicts
            .map((c) => (typeof c === 'object' ? `第 ${c.index ?? c.sort_order ?? '?'} 张与已有梗图 #${c.existing_meme_id ?? c.meme_id ?? '?'}` : String(c)))
            .join('；')
        : String(conflicts);

      const abortBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary', text: '取消操作 (abort)' });
      const mergeBtn = el('button', {
        type: 'button',
        class: 'adm-btn adm-btn-primary',
        text: '合并到已有梗图（清理重复资产）',
      });

      abortBtn.addEventListener('click', () => {
        settled = true;
        closeModal();
        resolve('abort');
      });
      mergeBtn.addEventListener('click', () => {
        settled = true;
        closeModal();
        resolve('merge_into_existing');
      });

      openModal({
        title: `${actionTitle}发现重复图冲突`,
        size: 'sm',
        body: [
          el('p', { style: 'margin:0 0 8px;', text: '拆出的部分图片已存在于其他单图梗图中：' }),
          el('div', { class: 'test-result-box', text: conflictDesc }),
          el('p', { class: 'text-secondary text-xs', style: 'margin:10px 0 0;', text: '选择“合并到已有梗图”将移除重复资产行且不写墓碑；选择“取消”则不做任何修改。' }),
        ],
        footer: [abortBtn, mergeBtn],
        onClose: () => {
          if (!settled) resolve(null);
        },
      });
    });
  }

  async function executeSplitRequest(id, onConflict = undefined) {
    const body = onConflict ? { on_conflict: onConflict } : {};
    try {
      const res = await api.post(`/api/admin/memes/${id}/split`, body);
      if (res && Array.isArray(res.conflicts) && res.conflicts.length > 0 && !onConflict) {
        const choice = await askConflictResolution(res.conflicts, `拆分 #${id} `);
        if (!choice || choice === 'abort') return false;
        return executeSplitRequest(id, choice);
      }
      return true;
    } catch (err) {
      if (err?.status === 409 && err?.data?.conflicts && !onConflict) {
        const choice = await askConflictResolution(err.data.conflicts, `拆分 #${id} `);
        if (!choice || choice === 'abort') return false;
        return executeSplitRequest(id, choice);
      }
      throw err;
    }
  }

  async function handleSplitMeme(id) {
    const ok = await confirmDialog({
      title: `拆分多图梗图 #${id}`,
      message: `将 #${id} 拆分为多个单图梗图并各自加入 AI 分析队列（不写墓碑），确定拆分吗？`,
      confirmText: '确认拆分',
    });
    if (!ok) return;
    try {
      const done = await executeSplitRequest(id);
      if (done) {
        toast(`梗图 #${id} 已拆分`, 'success');
        pollStatus();
        loadMemes();
      }
    } catch (err) {
      toast(`拆分失败：${errMsg(err)}`, 'error');
    }
  }

  async function handleBatchSplit() {
    const ids = [...state.selectedIds];
    const ok = await confirmDialog({
      title: '批量拆分多图梗图',
      message: `确定对选中的 ${ids.length} 项中的多图梗图逐个执行拆分吗？`,
      confirmText: '开始拆分',
    });
    if (!ok) return;
    let successCount = 0;
    for (const id of ids) {
      const item = state.items.find((m) => m.id === id);
      if (item && (item.image_count ?? item.assets?.length ?? 1) <= 1) continue;
      try {
        const okItem = await executeSplitRequest(id);
        if (okItem) successCount += 1;
      } catch (err) {
        toast(`拆分 #${id} 失败：${errMsg(err)}`, 'error');
      }
    }
    if (successCount > 0) {
      toast(`已完成 ${successCount} 个多图梗图的拆分`, 'success');
      state.selectedIds = [];
      pollStatus();
      loadMemes();
    } else {
      toast('所选条目中没有可拆分的多图梗图', 'warning');
    }
  }

  // ---------- 编辑弹窗（拖动排序、单张移出、编辑字段与标签、单张重新分析） ----------

  async function openEditModal(id) {
    let meme;
    try {
      meme = await api.get(`/api/admin/memes/${id}`);
    } catch (err) {
      toast(`加载梗图详情失败：${errMsg(err)}`, 'error');
      return;
    }

    let assets = Array.isArray(meme.assets) ? [...meme.assets] : [];
    let tags = Array.isArray(meme.tags) ? [...meme.tags] : [];
    let dragSrcIndex = null;

    const titleInput = el('input', {
      type: 'text',
      class: 'adm-input',
      maxlength: 30,
      value: meme.title || '',
      placeholder: '1–30 字必填标题',
    });

    const descInput = el('textarea', {
      class: 'adm-textarea',
      placeholder: '梗图含义、笑点或使用场景描述（必填）',
      text: meme.description || '',
    });

    const textContentInput = el('textarea', {
      class: 'adm-textarea',
      placeholder: '图片中的文字内容（可留空）',
      text: meme.text_content || '',
    });

    const spoilerCheck = el('input', { type: 'checkbox', checked: Boolean(meme.is_spoiler) });
    const nsfwCheck = el('input', { type: 'checkbox', checked: Boolean(meme.is_nsfw) });

    // 标签交互编辑器
    const tagBox = el('div', { class: 'tag-editor-box' });
    const tagTextInput = el('input', {
      type: 'text',
      placeholder: '输入标签后按回车添加（1–15 个）',
    });

    const renderTagChips = () => {
      clearNode(tagBox);
      tags.forEach((t, i) => {
        const rmBtn = el('button', { type: 'button', class: 'tag-chip-remove', text: '×', title: '移除标签' });
        rmBtn.addEventListener('click', () => {
          tags.splice(i, 1);
          renderTagChips();
        });
        tagBox.appendChild(el('span', { class: 'tag-chip' }, [t, rmBtn]));
      });
      tagBox.appendChild(tagTextInput);
    };

    const addTagFromInput = () => {
      const parts = tagTextInput.value
        .split(/[,，]+/)
        .map((s) => s.trim().replace(/^#+/, ''))
        .filter(Boolean);
      for (const p of parts) {
        if (tags.length >= 15) {
          toast('最多保留 15 个标签', 'warning');
          break;
        }
        if (p.length > 20) {
          toast(`标签“${p}”超过 20 字上限`, 'warning');
          continue;
        }
        if (!tags.includes(p)) {
          tags.push(p);
        }
      }
      tagTextInput.value = '';
      renderTagChips();
    };

    tagTextInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ',') {
        e.preventDefault();
        addTagFromInput();
      } else if (e.key === 'Backspace' && tagTextInput.value === '' && tags.length > 0) {
        tags.pop();
        renderTagChips();
      }
    });
    tagTextInput.addEventListener('blur', () => {
      if (tagTextInput.value.trim()) addTagFromInput();
    });
    renderTagChips();

    // 组内资产拖动排序与移出单张
    const assetsWrap = el('div', { class: 'edit-assets-list' });

    const persistAssetOrder = async () => {
      const assetIds = assets.map((a) => a.id).filter((v) => v !== undefined && v !== null);
      if (assetIds.length !== assets.length) return;
      try {
        await api.put(`/api/admin/memes/${meme.id}/order`, { asset_ids: assetIds });
        toast('已更新组内图片顺序', 'success');
        loadMemes();
      } catch (err) {
        toast(`调整顺序失败：${errMsg(err)}`, 'error');
      }
    };

    const detachSingleAsset = async (asset, onConflict = undefined) => {
      if (asset.id === undefined || asset.id === null) {
        toast('缺少资产 ID，无法单独移出', 'error');
        return;
      }
      if (!onConflict) {
        const ok = await confirmDialog({
          title: '移出单张图片',
          message: `确定将此图片从 #${meme.id} 移出并新建为独立单图梗图吗？`,
          confirmText: '确认移出',
        });
        // 注意：confirmDialog 关闭了前一个模态框，移出后重新打开编辑弹窗或刷新
        if (!ok) {
          openEditModal(meme.id);
          return;
        }
      }
      try {
        const res = await api.post(
          `/api/admin/memes/${meme.id}/assets/${asset.id}/detach`,
          onConflict ? { on_conflict: onConflict } : {}
        );
        if (res && Array.isArray(res.conflicts) && res.conflicts.length > 0 && !onConflict) {
          const choice = await askConflictResolution(res.conflicts, '移出图片');
          if (choice && choice !== 'abort') {
            await detachSingleAsset(asset, choice);
          }
          openEditModal(meme.id);
          return;
        }
        toast('已移出图片为独立梗图', 'success');
        pollStatus();
        await loadMemes();
        openEditModal(meme.id);
      } catch (err) {
        if (err?.status === 409 && err?.data?.conflicts && !onConflict) {
          const choice = await askConflictResolution(err.data.conflicts, '移出图片');
          if (choice && choice !== 'abort') {
            await detachSingleAsset(asset, choice);
            return;
          }
        } else {
          toast(`移出失败：${errMsg(err)}`, 'error');
        }
        openEditModal(meme.id);
      }
    };

    const renderAssetRows = () => {
      clearNode(assetsWrap);
      assets.forEach((asset, idx) => {
        const row = el('div', {
          class: 'edit-asset-item',
          draggable: assets.length > 1 ? 'true' : 'false',
        });

        if (assets.length > 1) {
          row.addEventListener('dragstart', (e) => {
            dragSrcIndex = idx;
            row.classList.add('is-dragging');
            e.dataTransfer.effectAllowed = 'move';
          });
          row.addEventListener('dragend', () => {
            row.classList.remove('is-dragging');
            assetsWrap.querySelectorAll('.is-drag-over').forEach((n) => n.classList.remove('is-drag-over'));
          });
          row.addEventListener('dragover', (e) => {
            e.preventDefault();
            e.dataTransfer.dropEffect = 'move';
            row.classList.add('is-drag-over');
          });
          row.addEventListener('dragleave', () => {
            row.classList.remove('is-drag-over');
          });
          row.addEventListener('drop', (e) => {
            e.preventDefault();
            row.classList.remove('is-drag-over');
            if (dragSrcIndex === null || dragSrcIndex === idx) return;
            const [moved] = assets.splice(dragSrcIndex, 1);
            assets.splice(idx, 0, moved);
            dragSrcIndex = null;
            renderAssetRows();
            persistAssetOrder();
          });
        }

        const upBtn = el('button', {
          type: 'button',
          class: 'adm-btn adm-btn-ghost adm-btn-xs',
          disabled: idx === 0,
          title: '上移',
          text: '↑',
        });
        const downBtn = el('button', {
          type: 'button',
          class: 'adm-btn adm-btn-ghost adm-btn-xs',
          disabled: idx === assets.length - 1,
          title: '下移',
          text: '↓',
        });
        upBtn.addEventListener('click', () => {
          [assets[idx - 1], assets[idx]] = [assets[idx], assets[idx - 1]];
          renderAssetRows();
          persistAssetOrder();
        });
        downBtn.addEventListener('click', () => {
          [assets[idx + 1], assets[idx]] = [assets[idx], assets[idx + 1]];
          renderAssetRows();
          persistAssetOrder();
        });

        const detachBtn =
          assets.length > 1
            ? el('button', {
                type: 'button',
                class: 'adm-btn adm-btn-danger-outline adm-btn-xs',
                text: '移出单张',
              })
            : null;
        if (detachBtn) {
          detachBtn.addEventListener('click', () => detachSingleAsset(asset));
        }

        row.appendChild(el('span', { class: 'text-muted mono', text: assets.length > 1 ? `:: #${idx + 1}` : '#1' }));
        row.appendChild(
          el('img', {
            class: 'edit-asset-thumb',
            src: asset.thumb_url || asset.url,
            alt: `图 ${idx + 1}`,
          })
        );
        row.appendChild(
          el('div', { class: 'edit-asset-info' }, [
            el('div', {}, [
              `${asset.width || '?'}×${asset.height || '?'} · ${asset.mime_type || ''}`,
              asset.is_animated ? ' · 动图' : '',
              idx === 0 ? ' · [封面]' : '',
            ]),
            el('div', { class: 'text-muted mono' }, [
              asset.sha256 ? `SHA256: ${String(asset.sha256).slice(0, 12)}… ` : '',
              asset.url ? el('a', { href: asset.url, target: '_blank', rel: 'noopener', text: '查看原图↗' }) : null,
            ]),
          ])
        );
        if (assets.length > 1) {
          row.appendChild(upBtn);
          row.appendChild(downBtn);
          row.appendChild(detachBtn);
        }

        assetsWrap.appendChild(row);
      });
    };
    renderAssetRows();

    const reanalyzeBtn = el('button', {
      type: 'button',
      class: 'adm-btn adm-btn-secondary',
      style: 'margin-right:auto;',
      text: '单张重新分析',
    });
    const cancelBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-secondary', text: '取消' });
    const saveBtn = el('button', { type: 'button', class: 'adm-btn adm-btn-primary', text: '保存编辑' });

    reanalyzeBtn.addEventListener('click', async () => {
      closeModal();
      await handleSingleReanalyze(meme.id, meme);
    });
    cancelBtn.addEventListener('click', closeModal);

    saveBtn.addEventListener('click', async () => {
      if (tagTextInput.value.trim()) addTagFromInput();
      const title = titleInput.value.trim();
      const description = descInput.value.trim();
      const text_content = textContentInput.value;

      if (!title || title.length > 30) {
        toast('标题不能为空且不能超过 30 字', 'warning');
        titleInput.focus();
        return;
      }
      if (!description) {
        toast('描述不能为空', 'warning');
        descInput.focus();
        return;
      }
      if (tags.length === 0) {
        toast('请至少保留 1 个标签', 'warning');
        tagTextInput.focus();
        return;
      }

      saveBtn.disabled = true;
      try {
        await api.put(`/api/admin/memes/${meme.id}`, {
          title,
          description,
          text_content,
          tags,
          is_spoiler: spoilerCheck.checked,
          is_nsfw: nsfwCheck.checked,
        });
        closeModal();
        toast(`已保存梗图 #${meme.id}`, 'success');
        loadMemes();
      } catch (err) {
        toast(`保存失败：${errMsg(err)}`, 'error');
      } finally {
        saveBtn.disabled = false;
      }
    });

    openModal({
      title: `编辑梗图 #${meme.id}`,
      size: 'lg',
      body: [
        el('div', { class: 'form-field' }, [
          el('label', { class: 'field-label', text: assets.length > 1 ? `组内图片（共 ${assets.length} 张，可拖动调整顺序或单独移出）` : '图片资源' }),
          assetsWrap,
        ]),
        el('div', { class: 'form-field' }, [
          el('label', { class: 'field-label', text: '标题（1–30 字）' }),
          titleInput,
        ]),
        el('div', { class: 'form-field' }, [
          el('label', { class: 'field-label', text: '描述（必填）' }),
          descInput,
        ]),
        el('div', { class: 'form-field' }, [
          el('label', { class: 'field-label', text: '图中文字（可选）' }),
          textContentInput,
        ]),
        el('div', { class: 'form-field' }, [
          el('label', { class: 'field-label', text: '标签（1–15 个，自动清洗与别名映射）' }),
          tagBox,
        ]),
        el('div', { style: 'display:flex; gap:18px; margin-top:8px;' }, [
          el('label', { class: 'check-label' }, [spoilerCheck, '剧透内容 (Spoiler)']),
          el('label', { class: 'check-label' }, [nsfwCheck, 'NSFW 敏感内容']),
        ]),
      ],
      footer: [reanalyzeBtn, cancelBtn, saveBtn],
    });
  }

  return {
    mount,
    onActivate,
    reload: loadMemes,
  };
}
