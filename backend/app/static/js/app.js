/* =========================================================================
   9KGwash 控制台前端
   结构：左侧导航 + 右侧视图（单页切换，hash 路由可深链）
   视图：overview / hound / dedup / config / logs
   ========================================================================= */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const VIEW_META = {
    overview: { title: "运行概览", desc: "当前网关状态与运行模式" },
    hound: { title: "空间猎犬", desc: "排查并清理本地无 STRM 的空壳目录" },
    dedup: { title: "影片查重", desc: "全库番号比对与一键洗板清理" },
    deliver: { title: "文件投递", desc: "关键字改名 + 按规则投递到指定目录" },
    ltx: { title: "LTX 洗版", desc: "找出非 LTX 破解影片并从 avdb 补源" },
    washcfg: { title: "洗版权重", desc: "洗板对决的档位优先级与自定义关键字" },
    config: { title: "运行配置", desc: "Webhook、Emby/avdb 连接、存储路径与备份" },
    logs: { title: "活动日志", desc: "洗板全过程实时输出" },
  };

  const state = {
    currentView: "overview",
    logPaused: false,
    lastLogText: "",
    logCategory: "all",
    logQuery: "", // 日志搜索关键字
    logFollow: true, // 是否自动跟随最新日志
    emptyFolders: [],
    houndItems: [], // 猎犬扫描详情（含网盘映射状态）
    houndExts: [], // 猎犬内容后缀白名单
    duplicates: [],
    busy: false,
    loaded: { overview: false, hound: false, dedup: false, deliver: false },
    deliver: null, // 当前投递配置
    weightDefault: [], // 权重默认顺序（用于一键恢复）
    weightCustom: [], // 自定义权重档位（旧模型，保留兼容）
    weightTags: [], // 版本标签定义
    weightCombos: [], // 组合列表（顺序即优先级）
    weightDefaultTags: [], // 默认标签（恢复默认用）
    weightDefaultCombos: [], // 默认组合（恢复默认用）
    selectedTags: new Set(), // 当前勾选的标签 id
    lastStatus: null, // 最近一次 /api/status 结果（路径表单与浏览起点会用到）
    ltxCfg: null, // LTX 配置
    ltxLibs: [], // LTX 媒体库策略草稿
    ltxDefaults: null,
    ltxSections: [], // avdb 板块选项 [{name, count}]
    ltxSectionsLoaded: false,
    ltxSectionsError: "",
    ltxSelectedSections: [], // 全局已选板块（顺序即优先级）
    ltxTimer: null,
    ltxScanning: false,
    ltxStopping: false,
    ltxActiveLibId: "",
    ltxPage: 1, // 候选列表当前页
    ltxPageSize: 50, // 每页条数
    ltxOnly: "", // 筛选条件（对应后端 only）
    ltxQ: "", // 搜索关键字
    ltxLibId: "", // 按媒体库筛选
    ltxTotal: 0, // 当前筛选下总条数
    ltxCounts: null, // 各状态计数
    ltxBatchTimer: null, // 批量下载轮询定时器
    embyRefreshTimer: null, // 独立的 Emby 同步刷新轮询定时器
    ltxTab: "task", // LTX 二级目录：task / settings
    ltxCurrentItems: [], // 当前页影片列表
    ltxSelected: new Set(), // 当前页已选番号集合
  };

  /* ----------------------------- 通用 ----------------------------- */
  function toast(msg) {
    const el = $("toast");
    if (!el) return;
    const msgEl = $("toast-msg");
    if (msgEl) msgEl.textContent = msg;
    else el.textContent = msg;
    el.classList.add("show");
    clearTimeout(el._toastTimer);
    el._toastTimer = setTimeout(() => el.classList.remove("show"), 1700);
  }

  function confirmDialog(title, body, okText, primary) {
    return new Promise((resolve) => {
      const modal = $("modal");
      const okBtn = $("modal-ok");
      $("modal-title").textContent = title;
      $("modal-body").textContent = body;
      okBtn.textContent = okText || "确定执行";
      okBtn.classList.toggle("btn-primary", !!primary);
      okBtn.classList.toggle("btn-danger", !primary);
      modal.hidden = false;

      const cleanup = (val) => {
        modal.hidden = true;
        okBtn.classList.remove("btn-primary");
        okBtn.classList.add("btn-danger");
        okBtn.onclick = null;
        $("modal-cancel").onclick = null;
        resolve(val);
      };
      okBtn.onclick = () => cleanup(true);
      $("modal-cancel").onclick = () => cleanup(false);
    });
  }

  async function api(url, options) {
    const res = await fetch(url, Object.assign({ cache: "no-store" }, options || {}));
    return res.json();
  }

  /** POST JSON 便捷方法 */
  async function apiPost(url, payload) {
    return api(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {}),
    });
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function copyText(text, flagEl) {
    const done = () => {
      if (flagEl) {
        const original = flagEl.innerHTML;
        flagEl.innerHTML = "✅ 已复制";
        flagEl.classList.add("copied");
        setTimeout(() => {
          flagEl.innerHTML = original;
          flagEl.classList.remove("copied");
        }, 1100);
      }
      toast("已复制: " + text);
    };
    const fallback = () => {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand("copy");
        done();
      } catch (e) {
        toast("复制失败: " + text);
      }
      document.body.removeChild(ta);
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done).catch(fallback);
    } else {
      fallback();
    }
  }

  /* ----------------------------- 导航 ----------------------------- */
  function closeDrawer() {
    $("sidebar").classList.remove("open");
    const bd = document.querySelector(".nav-backdrop");
    if (bd) bd.classList.remove("show");
  }

  function openDrawer() {
    $("sidebar").classList.add("open");
    let bd = document.querySelector(".nav-backdrop");
    if (!bd) {
      bd = document.createElement("div");
      bd.className = "nav-backdrop";
      bd.addEventListener("click", closeDrawer);
      document.body.appendChild(bd);
    }
    // 强制重排后再加 show，保证过渡动画生效
    void bd.offsetWidth;
    bd.classList.add("show");
  }

  let activeHelpDot = null;
  let helpTooltipEl = null;
  function hideHelpTip() {
    activeHelpDot = null;
    if (!helpTooltipEl) return;
    helpTooltipEl.classList.remove("is-open");
    helpTooltipEl.setAttribute("aria-hidden", "true");
  }

  function switchView(name) {
    if (!VIEW_META[name]) name = "overview";
    hideHelpTip();
    state.currentView = name;

    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === name);
    });
    if ($("ltx-subnav")) {
      $("ltx-subnav").classList.toggle("is-ltx-view", name === "ltx");
    }
    document.querySelectorAll(".view").forEach((v) => {
      v.classList.toggle("active", v.id === "view-" + name);
    });

    $("view-title").textContent = VIEW_META[name].title;
    $("view-desc").textContent = VIEW_META[name].desc;

    if (location.hash !== "#" + name) {
      history.replaceState(null, "", "#" + name);
    }

    if (window.innerWidth <= 900) closeDrawer();

    // 首次进入某视图时按需加载
    if (name === "overview") loadStatus();
    if (name === "logs") {
      // 视图刚从隐藏变为可见，此时容器才有真实高度，需要重新滚到底部
      state.logFollow = true;
      updateLogFollowUI();
      fetchLogs();
      refreshLogCounts();
      requestAnimationFrame(() => scrollLogToBottom(false));
      setTimeout(() => scrollLogToBottom(false), 60);
    }
    if (name === "deliver") loadDeliverConfig();
    if (name === "ltx") {
      loadLtx();
      syncProgress("ltx");
    }
    if (name === "washcfg") {
      // 洗版权重页：只需要权重档位
      loadWeights();
    }
    if (name === "config") {
      // 运行配置页：Webhook 状态 + LTX 连接设置 + 存储路径表单 + 备份状态
      loadStatus();
      loadLtxConfig();
      loadBackupStatus();
    }
    if (name === "hound" || name === "dedup") {
      loadScanPaths(name);
      // 扫描可能是别的标签页 / 定时任务起的，进页面先同步一次进度
      syncProgress(name);
    }
    if (name === "hound") {
      initHoundExts();
      ensureHoundExts();
    }
  }

  /* ----------------------------- 主题切换 ----------------------------- */
  const THEME_KEY = "9kgwash-theme";

  function currentTheme() {
    // 优先读 html 上的属性（head 内联脚本已提前设置），兜底读 localStorage
    const attr = document.documentElement.getAttribute("data-theme");
    if (attr === "light" || attr === "dark") return attr;
    try {
      const saved = localStorage.getItem(THEME_KEY);
      if (saved === "light" || saved === "dark") return saved;
    } catch (e) {}
    return "dark";
  }

  function applyTheme(theme, persist) {
    const t = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", t);
    const icon = $("theme-icon");
    const label = $("theme-label");
    if (icon) icon.textContent = t === "light" ? "☀️" : "🌙";
    if (label) label.textContent = t === "light" ? "浅色" : "深色";
    if (persist) {
      try {
        localStorage.setItem(THEME_KEY, t);
      } catch (e) {}
    }
  }

  function toggleTheme() {
    applyTheme(currentTheme() === "light" ? "dark" : "light", true);
    toast(currentTheme() === "light" ? "已切换到浅色主题" : "已切换到深色主题");
  }

  /* ----------------------------- 洗板权重 ----------------------------- */
  const WEIGHT_BADGE = {
    UC: ["UC", "w-badge-uc"],
    C: ["C", "w-badge-c"],
    U: ["U", "w-badge-u"],
    NORMAL: ["普通", "w-badge-normal"],
  };

  function weightMsg(text, cls) {
    const el = $("weight-msg");
    el.textContent = text || "";
    el.className = "status-msg" + (cls ? " " + cls : "");
  }

  /** 收集当前界面上的档位顺序 */
  function collectWeightOrder() {
    return [...document.querySelectorAll("#weight-list .weight-item")].map(
      (n) => n.dataset.tier
    );
  }

  /** 按顺序重排序号与权重值显示 */
  function refreshWeightRanks() {
    const items = [...document.querySelectorAll("#weight-list .weight-item")];
    const total = items.length;
    items.forEach((node, idx) => {
      node.querySelector(".weight-rank").textContent = `#${idx + 1}`;
      node.querySelector(".weight-val").textContent = `权重 ${total - 1 - idx}`;
      node.classList.toggle("is-top", idx === 0);
      node.classList.toggle("is-bottom", idx === total - 1);
      node.querySelector(".weight-up").disabled = idx === 0;
      node.querySelector(".weight-down").disabled = idx === total - 1;
    });
  }

  /* --------------------- 洗版权重：自由组合 --------------------- */
  const NORMAL_TAG = "normal";

  function tagName(id) {
    const t = (state.weightTags || []).find((x) => x.id === id);
    return t ? t.name : id;
  }

  function renderTagGrid() {
    const box = $("tag-grid");
    if (!box) return;
    box.innerHTML = "";
    (state.weightTags || []).forEach((t) => {
      const label = document.createElement("label");
      label.className = "tag-check" + (t.is_normal ? " is-normal" : "");
      label.title = t.is_normal
        ? "兜底标签：恒为真，用于「其他都没命中」的默认档"
        : (t.keywords && t.keywords.length ? t.keywords.join(" / ") : (t.regex || "无匹配规则"));

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = t.id;
      cb.checked = state.selectedTags.has(t.id);
      label.classList.toggle("is-checked", cb.checked);
      cb.addEventListener("change", () => {
        if (cb.checked) state.selectedTags.add(t.id);
        else state.selectedTags.delete(t.id);
        label.classList.toggle("is-checked", cb.checked);
        updateComboPreview();
      });

      const span = document.createElement("span");
      span.textContent = t.name;

      label.appendChild(cb);
      label.appendChild(span);

      // 自建标签可以删除（内置标签不可删）
      if (t.is_custom) {
        const del = document.createElement("span");
        del.className = "tag-del";
        del.textContent = "✕";
        del.title = "删除该标签（同时从组合里移除）";
        del.addEventListener("click", (e) => {
          e.preventDefault();
          e.stopPropagation();
          removeTag(t.id);
        });
        label.appendChild(del);
      }

      box.appendChild(label);
    });
  }

  function updateComboPreview() {
    const el = $("combo-preview");
    if (!el) return;
    const sel = (state.weightTags || [])
      .filter((t) => state.selectedTags.has(t.id))
      .map((t) => t.name);
    el.textContent = sel.length ? "添加组合：" + sel.join(" + ") : "未选择标签";
    el.classList.toggle("is-empty", !sel.length);
    const btn = $("combo-add");
    if (btn) btn.disabled = !sel.length;
  }

  function renderComboList() {
    const list = $("weight-list");
    const tpl = $("weight-tpl");
    if (!list || !tpl) return;
    list.innerHTML = "";

    if (!(state.weightCombos || []).length) {
      list.innerHTML =
        '<div class="empty-hint">还没有任何组合，请先勾选标签并点「添加组合」。</div>';
      return;
    }

    state.weightCombos.forEach((c, idx) => {
      const node = tpl.content.firstElementChild.cloneNode(true);
      node.dataset.comboIdx = String(idx);

      const tagsEl = node.querySelector(".weight-tags");
      tagsEl.replaceChildren();
      (c.tags || []).forEach((tid, i) => {
        if (i > 0) {
          const plus = document.createElement("span");
          plus.className = "wplus";
          plus.textContent = "+";
          tagsEl.appendChild(plus);
        }
        const chip = document.createElement("span");
        chip.className = "wtag" + (tid === NORMAL_TAG ? " is-normal" : "");
        chip.textContent = tagName(tid);
        tagsEl.appendChild(chip);
      });

      node.querySelector(".weight-up").addEventListener("click", () => moveWeight(node, -1));
      node.querySelector(".weight-down").addEventListener("click", () => moveWeight(node, 1));
      node.querySelector(".weight-del").addEventListener("click", () => removeCombo(node));

      list.appendChild(node);
    });

    refreshWeightRanks();
    enableWeightDrag();
  }

  /** 按 DOM 当前顺序收集组合（拖动后顺序会变） */
  function collectCombos() {
    return [...document.querySelectorAll("#weight-list .weight-item")]
      .map((node) => Number(node.dataset.comboIdx))
      .filter((i) => !Number.isNaN(i) && state.weightCombos[i])
      .map((i) => ({
        id: state.weightCombos[i].id || "",
        tags: state.weightCombos[i].tags.slice(),
      }));
  }

  function addCombo() {
    const tags = (state.weightTags || [])
      .filter((t) => state.selectedTags.has(t.id))
      .map((t) => t.id);
    if (!tags.length) {
      toast("请先勾选至少一个标签");
      return;
    }
    const key = tags.slice().sort().join(",");
    if ((state.weightCombos || []).some((c) => c.tags.slice().sort().join(",") === key)) {
      toast("该组合已存在");
      return;
    }
    state.weightCombos.push({ id: "", tags });
    state.selectedTags.clear();
    renderTagGrid();
    renderComboList();
    updateComboPreview();
    weightMsg("组合已添加，记得保存", "busy");
  }

  function removeCombo(node) {
    const idx = Number(node.dataset.comboIdx);
    if (Number.isNaN(idx) || !state.weightCombos[idx]) return;
    state.weightCombos.splice(idx, 1);
    renderComboList();
    weightMsg("组合已移除，记得保存", "busy");
  }

  function renderWeights(data) {
    state.weightTags = (data.tags || []).slice();
    state.weightCombos = (data.combos || []).map((c) => ({
      id: c.id,
      tags: (c.tags || []).slice(),
    }));
    state.weightDefaultTags = (data.default_tags || []).slice();
    state.weightDefaultCombos = (data.default_combos || []).slice();
    state.selectedTags = new Set();
    renderTagGrid();
    renderComboList();
    updateComboPreview();
  }

  /* ------------------- 自定义权重档位 ------------------- */
  let weightModalState = { customId: null, kw: null };

  /* ------------------- 自定义版本标签 ------------------- */
  let tagModalState = { kw: null };

  function openTagModal() {
    $("weight-modal-title").textContent = "添加自定义标签";
    $("weight-name").value = "";
    tagModalState.kw = createKeywordInput($("weight-keywords"), []);
    $("weight-modal").hidden = false;
    setTimeout(() => $("weight-name").focus(), 50);
  }

  function closeTagModal() {
    $("weight-modal").hidden = true;
    tagModalState = { kw: null };
  }

  function confirmTagModal() {
    const name = ($("weight-name").value || "").trim();
    const keywords = tagModalState.kw ? tagModalState.kw.get() : [];

    if (!name) {
      toast("请填写标签名称");
      return;
    }
    if (!keywords.length) {
      toast("请至少添加一个关键字");
      return;
    }

    // 重名检查（不区分大小写），避免又出现两个同名标签
    const dup = (state.weightTags || []).some(
      (t) => String(t.name || "").trim().toLowerCase() === name.toLowerCase()
    );
    if (dup) {
      toast("已有同名标签：" + name);
      return;
    }

    state.weightTags.push({
      id: "t" + Date.now().toString(36),
      name,
      keywords,
      regex: "",
      is_custom: true,
      is_normal: false,
    });

    closeTagModal();
    renderTagGrid();
    weightMsg("标签已添加，记得保存", "busy");
  }

  function removeTag(tagId) {
    const tag = (state.weightTags || []).find((x) => x.id === tagId);
    if (!tag || !tag.is_custom) return;

    // 从所有组合里移除该标签；组合因此变空则整条删掉
    state.weightCombos = (state.weightCombos || []).filter((c) => {
      const rest = (c.tags || []).filter((x) => x !== tagId);
      if (!rest.length) return false;
      c.tags = rest;
      return true;
    });

    state.weightTags = (state.weightTags || []).filter((x) => x.id !== tagId);
    state.selectedTags.delete(tagId);

    renderTagGrid();
    renderComboList();
    updateComboPreview();
    weightMsg("标签已删除，记得保存", "busy");
  }

  function removeCustomTier(node) {
    const id = node.dataset.customId;
    if (!id) return;
    const c = (state.weightCustom || []).find((x) => x.id === id);
    if (!confirm(`确定删除自定义档位「${c ? c.name : id}」吗？`)) return;
    state.weightCustom = (state.weightCustom || []).filter((x) => x.id !== id);
    node.remove();
    refreshWeightRanks();
    weightMsg("档位已删除，记得保存", "busy");
  }

  function moveWeight(node, dir) {
    const sib = dir < 0 ? node.previousElementSibling : node.nextElementSibling;
    if (!sib) return;
    if (dir < 0) sib.before(node);
    else sib.after(node);
    refreshWeightRanks();
    weightMsg("顺序已调整，记得保存", "busy");
  }

  let dragWeight = null;

  function enableWeightDrag() {
    const list = $("weight-list");
    if (list.dataset.dragBound === "1") return;
    list.dataset.dragBound = "1";

    list.addEventListener("dragstart", (e) => {
      const item = e.target.closest ? e.target.closest(".weight-item") : null;
      if (!item) return;
      dragWeight = item;
      item.classList.add("is-dragging");
      try {
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", item.dataset.tier || "tier");
        e.dataTransfer.setDragImage(item, 30, 20);
      } catch (_) {}
    });

    list.addEventListener("dragend", () => {
      if (dragWeight) dragWeight.classList.remove("is-dragging");
      dragWeight = null;
      refreshWeightRanks();
      weightMsg("顺序已调整，记得保存", "busy");
    });

    list.addEventListener("dragover", (e) => {
      if (!dragWeight) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "move";
      const over = e.target.closest ? e.target.closest(".weight-item") : null;
      if (!over || over === dragWeight) return;
      const rect = over.getBoundingClientRect();
      if (e.clientY > rect.top + rect.height / 2) over.after(dragWeight);
      else over.before(dragWeight);
      refreshWeightRanks();
    });

    list.addEventListener("drop", (e) => {
      if (dragWeight) e.preventDefault();
    });
  }

  async function loadWeights() {
    try {
      const data = await api("/api/weight");
      if (!data.success) {
        weightMsg("读取失败", "err");
        return;
      }
      state.weightDefault = data.default_order || [];
      renderWeights(data);
      weightMsg("");
    } catch (e) {
      weightMsg("读取异常", "err");
    }
  }

  async function saveWeights() {
    const combos = collectCombos();
    if (!combos.length) {
      weightMsg("❌ 至少保留一个组合", "err");
      return;
    }
    weightMsg("正在保存...", "busy");
    try {
      const res = await api("/api/weight", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          tags: (state.weightTags || []).map((t) => ({
            id: t.id,
            name: t.name,
            keywords: t.keywords || [],
            regex: t.regex || "",
          })),
          combos,
        }),
      });
      if (res.success) {
        const names = (res.combos || []).map((c) =>
          (c.tags || []).map(tagName).join(" + ")
        );
        toast("权重已更新：" + names.join(" > "));
        // 先刷新列表，再写成功提示，避免被 loadWeights 里的清空覆盖
        await loadWeights();
        weightMsg("✅ 已保存并实时生效", "ok");
      } else {
        weightMsg("❌ " + (res.error || "保存失败"), "err");
      }
    } catch (e) {
      weightMsg("❌ 网络异常", "err");
    }
  }

  /* ----------------------------- 文件投递 ----------------------------- */
  function deliverMsg(text, cls) {
    const el = $("deliver-msg");
    el.textContent = text || "";
    el.className = "status-msg" + (cls ? " " + cls : "");
  }

  /* ---------- 规则组渲染 ---------- */
  const KIND_BADGE = {
    jav: ["JAV", "badge-jav"],
    western: ["欧美", "badge-western"],
    amateur: ["素人", "badge-amateur"],
    other: ["普通", "badge-other"],
    fallback: ["兜底", "badge-fallback"],
  };

  function splitKeywords(raw) {
    return (raw || "")
      .replace(/，/g, ",")
      .replace(/、/g, ",")
      .split(/[,\n]/)
      .map((s) => s.trim())
      .filter(Boolean);
  }

  /* ------------------------- 关键字标签输入组件 ------------------------- */
  /**
   * 把任意「关键字来源」规范成去重后的标签数组。
   * 兼容：字符串（英文/中文逗号、顿号、换行）、数组。
   * 旧数据（逗号分隔字符串）会自动拆分，实现无缝迁移。
   */
  function normalizeKeywords(raw) {
    let list = [];
    if (Array.isArray(raw)) {
      raw.forEach((item) => {
        list = list.concat(splitKeywords(String(item)));
      });
    } else {
      list = splitKeywords(String(raw || ""));
    }
    const seen = new Set();
    const out = [];
    list.forEach((k) => {
      const v = k.trim();
      if (!v) return;
      const key = v.toLowerCase();
      if (seen.has(key)) return; // 不分大小写去重
      seen.add(key);
      out.push(v);
    });
    return out;
  }

  /**
   * 初始化一个关键字标签输入框。
   * @param {HTMLElement} host 容器（.kw-input）
   * @param {Array|string} value 初始值
   * @returns {{get:Function, set:Function, onChange:Function}}
   */
  function createKeywordInput(host, value) {
    let tags = normalizeKeywords(value);

    const input = document.createElement("input");
    input.type = "text";
    input.className = "kw-field";
    input.autocomplete = "off";
    input.spellcheck = false;

    const placeholder = host.dataset.placeholder || "输入关键字后回车添加";

    function notify() {
      if (typeof host._onChange === "function") host._onChange(tags.slice());
    }

    function refreshPlaceholder() {
      // 有标签时输入框变窄，placeholder 只在没有标签时显示
      input.placeholder = tags.length ? "" : placeholder;
    }

    function chip(text) {
      const el = document.createElement("span");
      el.className = "kw-chip";
      const label = document.createElement("span");
      label.className = "kw-chip-text";
      label.textContent = text;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "kw-chip-del";
      btn.title = "移除 " + text;
      btn.textContent = "×";
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        tags = tags.filter((t) => t !== text);
        render();
        notify();
      });
      el.appendChild(label);
      el.appendChild(btn);
      return el;
    }

    function render() {
      host.replaceChildren();
      tags.forEach((t) => host.appendChild(chip(t)));
      host.appendChild(input);
      refreshPlaceholder();
    }

    function add(raw) {
      const items = normalizeKeywords(raw);
      if (!items.length) return false;
      let changed = false;
      items.forEach((k) => {
        const exists = tags.some((t) => t.toLowerCase() === k.toLowerCase());
        if (!exists) {
          tags.push(k);
          changed = true;
        }
      });
      if (changed) {
        render();
        notify();
      }
      return changed;
    }

    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        // 回车：把当前输入变成标签
        if (add(input.value)) input.value = "";
        else input.value = "";
        return;
      }
      if (e.key === "," || e.key === "，" || e.key === "、") {
        // 输入逗号/顿号直接确认当前关键字，不写入框内
        e.preventDefault();
        if (add(input.value)) input.value = "";
        return;
      }
      if (e.key === "Backspace" && !input.value && tags.length) {
        // 退格删除最后一个标签
        tags.pop();
        render();
        notify();
        input.focus();
      }
    });

    // 粘贴：自动按逗号/换行拆分成多个标签
    input.addEventListener("paste", (e) => {
      const text = (e.clipboardData || window.clipboardData).getData("text");
      if (!text) return;
      if (/[,，、\n]/.test(text)) {
        e.preventDefault();
        add(text);
        input.value = "";
      }
    });

    // 失焦时把残留输入也转成标签，避免用户忘了回车
    input.addEventListener("blur", () => {
      if (input.value.trim()) {
        add(input.value);
        input.value = "";
      }
    });

    // 点击容器空白处聚焦到输入框
    host.addEventListener("click", (e) => {
      if (e.target === host) input.focus();
    });

    render();

    return {
      get: () => tags.slice(),
      set: (v) => {
        tags = normalizeKeywords(v);
        render();
      },
      onChange: (fn) => {
        host._onChange = fn;
      },
      input,
    };
  }

  /** 组头徽标 / 状态 / 子规则计数 随配置刷新 */
  function refreshGroupHead(node) {
    const kind = node.querySelector(".group-kind").value;
    const enabled = node.querySelector(".group-enabled-cb").checked;
    const childCount = node.querySelectorAll(".child-item").length;
    const name = node.querySelector(".group-name").value.trim();

    const [badgeText, badgeCls] = KIND_BADGE[kind] || KIND_BADGE.jav;
    const badgeEl = node.querySelector(".rule-kind-badge");
    badgeEl.textContent = badgeText;
    badgeEl.className = "rule-kind-badge " + badgeCls;

    // 文件名裁剪开关也进组头摘要，折叠时一眼能看到
    let trimNote = "";
    if (node.querySelector(".group-keep-fanhao").checked) trimNote = " · 只保留番号";
    else if (node.querySelector(".group-strip-before").checked) trimNote = " · 去除番号前";
    node.querySelector(".group-count").textContent = `${childCount} 条子规则${trimNote}`;

    const stateEl = node.querySelector(".rule-state");
    stateEl.textContent = enabled ? "启用" : "已停用";
    stateEl.className = "rule-state" + (enabled ? " on" : " off");
    stateEl.setAttribute("aria-checked", enabled ? "true" : "false");
    stateEl.title = enabled ? "已启用（点击停用）" : "已停用（点击启用）";

    node.classList.toggle("is-disabled", !enabled);
    node.classList.toggle("is-fallback", kind === "fallback");
    node.classList.toggle("is-western", kind === "western");
    node.classList.toggle("is-amateur", kind === "amateur");
    // 欧美/兜底组不提供标记，隐藏子规则里的标记控件
    node.classList.toggle("no-mark", kind === "western" || kind === "fallback");
    node.querySelector(".group-name").title = name;

    // 折叠态的关键字预览：显示前若干个标签，超出折叠为 +N
    refreshGroupKeywordPreview(node, kind);
  }

  /** 汇总组内全部关键字，折叠态用小标签展示 */
  function refreshGroupKeywordPreview(node, kind) {
    let host = node.querySelector(".group-kw-preview");
    if (!host) {
      host = document.createElement("span");
      host.className = "group-kw-preview";
      const metaCell = node.querySelector(".group-head .group-meta-cell");
      if (metaCell) {
        metaCell.appendChild(host);
      } else {
        node.querySelector(".group-head").insertBefore(
          host,
          node.querySelector(".group-head .rule-spacer")
        );
      }
    }
    host.replaceChildren();

    if (kind === "fallback") {
      const t = document.createElement("span");
      t.className = "kw-mini kw-mini-dim";
      t.textContent = "所有未命中的视频";
      host.appendChild(t);
      host.title = "";
      return;
    }

    if (kind === "western") {
      // 欧美组的“关键字”其实是厂牌，标签样式区分一下
      host.classList.add("is-studio");
    } else {
      host.classList.remove("is-studio");
    }

    const all = [];
    node.querySelectorAll(".child-item").forEach((c) => {
      if (!c._kw) return;
      c._kw.get().forEach((k) => {
        if (!all.some((x) => x.toLowerCase() === k.toLowerCase())) all.push(k);
      });
    });

    if (!all.length) {
      const t = document.createElement("span");
      t.className = "kw-mini kw-mini-dim";
      t.textContent = "未设置关键字";
      host.appendChild(t);
      host.title = "";
      return;
    }

    const LIMIT = 3;
    const shown = all.slice(0, LIMIT);
    shown.forEach((k) => {
      const t = document.createElement("span");
      t.className = "kw-mini";
      t.textContent = k;
      host.appendChild(t);
    });
    if (all.length > LIMIT) {
      const more = document.createElement("span");
      more.className = "kw-mini kw-mini-more";
      more.textContent = `+${all.length - LIMIT}`;
      host.appendChild(more);
    }
    host.title = all.join(", ");
  }

  /** 刷新组的序号 */
  function refreshGroupOrder() {
    document.querySelectorAll("#group-list .group-item").forEach((node, idx) => {
      const badge = node.querySelector(".group-order");
      if (badge) badge.textContent = idx + 1;
    });
  }

  /** 刷新组内子规则序号 */
  function refreshChildOrder(groupNode) {
    groupNode.querySelectorAll(".child-item").forEach((node, idx) => {
      const badge = node.querySelector(".child-order");
      if (badge) badge.textContent = idx + 1;
    });
    refreshGroupHead(groupNode);
  }

  /** 渲染单条子规则 */
  function renderChild(groupNode, child) {
    const tpl = $("child-tpl");
    const node = tpl.content.firstElementChild.cloneNode(true);
    node.dataset.id = child.id || "";

    const kwHost = node.querySelector(".child-keywords");
    // 关键字用标签输入；旧数据（逗号分隔字符串）由 normalizeKeywords 自动拆分
    const kw = createKeywordInput(kwHost, child.keywords || []);
    node._kw = kw;
    kw.onChange(() => {
      refreshGroupHead(node.closest(".group-item"));
      deliverMsg("", "");
    });

    node.querySelector(".child-mark-val").value = child.mark || "";
    node.querySelector(".child-mark-pos").value = child.mark_position || "after";
    node.querySelector(".child-enabled-cb").checked = child.enabled !== false;

    if (child.enabled === false) node.classList.add("is-disabled");

    node.querySelector(".child-up").addEventListener("click", () => moveChild(node, -1));
    node.querySelector(".child-down").addEventListener("click", () => moveChild(node, 1));
    node.querySelector(".child-del").addEventListener("click", () => {
      const list = node.parentElement;
      node.remove();
      if (list && list.querySelectorAll(".child-item").length === 0) {
        // 留一条空白子规则，避免组内无可编辑行
        renderChild(groupNode, {});
      }
      refreshChildOrder(groupNode);
      deliverMsg("子规则已移除，记得保存", "busy");
    });
    node.querySelector(".child-enabled-cb").addEventListener("change", (e) => {
      node.classList.toggle("is-disabled", !e.target.checked);
    });

    groupNode.querySelector(".child-list").appendChild(node);
    return node;
  }

  function moveChild(node, dir) {
    const sib = dir < 0 ? node.previousElementSibling : node.nextElementSibling;
    if (!sib) return;
    if (dir < 0) sib.before(node);
    else sib.after(node);
    refreshChildOrder(node.closest(".group-item"));
    deliverMsg("组内顺序已调整，记得保存", "busy");
  }

  /** 渲染一个规则组 */
  function renderGroup(group) {
    const tpl = $("group-tpl");
    const node = tpl.content.firstElementChild.cloneNode(true);
    node.dataset.id = group.id || "";

    node.querySelector(".group-name").value = group.name || "";
    node.querySelector(".group-kind").value = group.kind || "jav";
    node.querySelector(".group-action").value = group.action || "move";
    node.querySelector(".group-enabled-cb").checked = group.enabled !== false;
    node.querySelector(".group-target").value = group.target_dir || "";
    node.querySelector(".group-keep-fanhao").checked = group.keep_fanhao_only === true;
    node.querySelector(".group-strip-before").checked = group.strip_before_fanhao === true;

    // 子规则
    const children = (group.children && group.children.length) ? group.children : [{}];
    children.forEach((c) => renderChild(node, c));

    // 展开状态：默认折叠；新增组自动展开
    if (group._expanded) node.classList.add("is-expanded");

    const toggleExpand = () => {
      const expanded = node.classList.toggle("is-expanded");
      group._expanded = expanded;
    };
    node.querySelector(".group-toggle").addEventListener("click", (e) => {
      e.stopPropagation();
      toggleExpand();
    });
    node.querySelector(".group-head").addEventListener("click", (e) => {
      if (e.target.closest(".group-grip, .rule-move, .group-del, .group-toggle, .group-name, .rule-state")) return;
      toggleExpand();
    });

    const stateBtn = node.querySelector(".rule-state");
    if (stateBtn) {
      stateBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        const cb = node.querySelector(".group-enabled-cb");
        if (!cb) return;
        cb.checked = !cb.checked;
        cb.dispatchEvent(new Event("change", { bubbles: true }));
      });
    }

    // 组头编辑联动
    const onHeadChange = () => {
      refreshGroupHead(node);
      deliverMsg("已修改，记得保存", "busy");
    };
    node.querySelector(".group-kind").addEventListener("change", onHeadChange);
    node.querySelector(".group-action").addEventListener("change", onHeadChange);
    node.querySelector(".group-enabled-cb").addEventListener("change", onHeadChange);
    node.querySelector(".group-keep-fanhao").addEventListener("change", onHeadChange);
    node.querySelector(".group-strip-before").addEventListener("change", onHeadChange);
    node.querySelector(".group-target").addEventListener("input", onHeadChange);
    node.querySelector(".group-name").addEventListener("input", () => refreshGroupHead(node));

    node.querySelector(".group-browse").addEventListener("click", () => {
      browserTargetId = node.querySelector(".group-target");
      $("browser").hidden = false;
      loadBrowser(node.querySelector(".group-target").value || "/");
    });

    node.querySelector(".child-add").addEventListener("click", () => {
      renderChild(node, {});
      refreshChildOrder(node);
      deliverMsg("已添加子规则，记得保存", "busy");
    });

    node.querySelector(".group-up").addEventListener("click", () => moveGroup(node, -1));
    node.querySelector(".group-down").addEventListener("click", () => moveGroup(node, 1));
    node.querySelector(".group-del").addEventListener("click", async () => {
      const name = node.querySelector(".group-name").value.trim() || "未命名组";
      const ok = await confirmDialog("删除规则组", `确定删除规则组「${name}」及其全部子规则吗？`, "删除");
      if (!ok) return;
      node.remove();
      const list = $("group-list");
      if (!list.querySelector(".group-item")) {
        list.innerHTML = '<div class="empty-hint">还没有规则组，点击右上角「添加规则组」</div>';
      } else {
        refreshGroupOrder();
      }
      deliverMsg("规则组已删除，记得保存", "busy");
    });

    refreshGroupHead(node);
    refreshChildOrder(node);
    return node;
  }

  /** 渲染全部规则组 */
  function renderGroups(groups) {
    const list = $("group-list");
    list.innerHTML = "";
    if (!groups || !groups.length) {
      list.innerHTML = '<div class="empty-hint">还没有规则组，点击右上角「添加规则组」</div>';
      return;
    }
    groups.forEach((g) => list.appendChild(renderGroup(g)));
    refreshGroupOrder();
    enableGroupDrag();
    list.querySelectorAll(".group-item").forEach(refreshChildOrder);
  }

  function moveGroup(node, dir) {
    if (!node) return;
    const sib = dir < 0 ? node.previousElementSibling : node.nextElementSibling;
    if (!sib) return;
    if (dir < 0) sib.before(node);
    else sib.after(node);
    refreshGroupOrder();
    deliverMsg("组顺序已调整，记得保存", "busy");
  }

  /* ---------- 组拖动排序（仅 ⠿ 把手可拖） ---------- */
  let dragGroup = null;

  function enableGroupDrag() {
    const list = $("group-list");
    if (list.dataset.dragBound === "1") return;
    list.dataset.dragBound = "1";

    list.addEventListener("dragstart", (e) => {
      const grip = e.target.closest ? e.target.closest(".group-grip") : null;
      if (!grip) {
        e.preventDefault();
        return;
      }
      const node = grip.closest(".group-item");
      if (!node) return;
      dragGroup = node;
      node.classList.add("is-dragging");
      try {
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", node.dataset.id || "group");
        e.dataTransfer.setDragImage(node, 20, 20);
      } catch (_) {}
    });

    list.addEventListener("dragend", () => {
      if (dragGroup) dragGroup.classList.remove("is-dragging");
      dragGroup = null;
      refreshGroupOrder();
      deliverMsg("组顺序已调整，记得保存", "busy");
    });

    list.addEventListener("dragover", (e) => {
      if (!dragGroup) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "move";
      const over = e.target.closest ? e.target.closest(".group-item") : null;
      if (!over || over === dragGroup) return;
      const rect = over.getBoundingClientRect();
      if (e.clientY > rect.top + rect.height / 2) over.after(dragGroup);
      else over.before(dragGroup);
      refreshGroupOrder();
    });

    list.addEventListener("drop", (e) => {
      if (!dragGroup) return;
      e.preventDefault();
    });
  }

  /** 收集全部规则组为配置结构 */
  function collectGroups() {
    const out = [];
    document.querySelectorAll("#group-list .group-item").forEach((node) => {
      const children = [];
      node.querySelectorAll(".child-item").forEach((c) => {
        children.push({
          id: c.dataset.id || "",
          keywords: c._kw ? c._kw.get() : [],
          mark: c.querySelector(".child-mark-val").value.trim(),
          mark_position: c.querySelector(".child-mark-pos").value,
          enabled: c.querySelector(".child-enabled-cb").checked,
        });
      });
      out.push({
        id: node.dataset.id || "",
        name: node.querySelector(".group-name").value.trim(),
        kind: node.querySelector(".group-kind").value,
        action: node.querySelector(".group-action").value,
        enabled: node.querySelector(".group-enabled-cb").checked,
        target_dir: node.querySelector(".group-target").value.trim(),
        keep_fanhao_only: node.querySelector(".group-keep-fanhao").checked,
        strip_before_fanhao: node.querySelector(".group-strip-before").checked,
        children,
        _expanded: node.classList.contains("is-expanded"),
      });
    });
    return out;
  }

  /** 新增组后滚动到可见位置 */
  function promiseScrollToLastGroup() {
    setTimeout(() => {
      const items = document.querySelectorAll("#group-list .group-item");
      const last = items[items.length - 1];
      if (last && last.scrollIntoView) {
        last.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    }, 50);
  }

  function collectDeliverConfig() {
    return {
      ENABLED: $("deliver-enabled").checked,
      SCAN_DIR: $("deliver-scan-dir").value.trim(),
      MIN_SIZE_MB: parseInt($("deliver-min-size").value, 10) || 0,
      WATCH_INTERVAL: parseInt($("deliver-interval").value, 10) || 60,
      SETTLE_SECONDS: parseInt($("deliver-settle").value, 10) || 0,
      RECURSIVE: $("deliver-recursive").checked,
      REMOVE_EMPTY_DIRS: $("deliver-remove-empty").checked,
      OVERWRITE: $("deliver-overwrite").checked,
      WESTERN_DATE_COMPLETE: $("deliver-western-date").checked,
      GROUPS: collectGroups(),
    };
  }

  async function loadDeliverConfig() {
    try {
      const data = await api("/api/deliver/config");
      if (!data.success) {
        deliverMsg("配置读取失败", "err");
        return;
      }
      const cfg = data.config || {};
      state.deliver = cfg;

      $("deliver-enabled").checked = !!cfg.ENABLED;
      $("deliver-scan-dir").value = cfg.SCAN_DIR || "";
      $("deliver-min-size").value = cfg.MIN_SIZE_MB != null ? cfg.MIN_SIZE_MB : 100;
      $("deliver-interval").value = cfg.WATCH_INTERVAL || 60;
      $("deliver-settle").value = cfg.SETTLE_SECONDS != null ? cfg.SETTLE_SECONDS : 10;
      $("deliver-recursive").checked = cfg.RECURSIVE !== false;
      $("deliver-remove-empty").checked = cfg.REMOVE_EMPTY_DIRS !== false;
      $("deliver-overwrite").checked = cfg.OVERWRITE !== false;
      $("deliver-western-date").checked = cfg.WESTERN_DATE_COMPLETE === true;

      renderGroups(cfg.GROUPS || []);
      updateDeliverStatus(data.watcher);
      state.loaded.deliver = true;
    } catch (e) {
      deliverMsg("配置读取异常", "err");
    }
  }

  function updateDeliverStatus(watcher) {
    const dot = $("nav-deliver-dot");
    if (dot) dot.style.display = watcher && watcher.enabled ? "" : "none";

    const el = $("deliver-status-text");
    if (!el) return;
    if (!watcher) {
      el.textContent = "";
      return;
    }
    if (!watcher.enabled) {
      el.textContent = "后台监控：已关闭";
      return;
    }
    const last = watcher.last_run ? new Date(watcher.last_run * 1000).toLocaleString() : "尚未执行";
    el.textContent = `后台监控：运行中（每 ${watcher.interval}s）· 上次执行：${last}`;
  }

  async function saveDeliverConfig(showToast) {
    deliverMsg("正在保存...", "busy");
    try {
      const res = await api("/api/deliver/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(collectDeliverConfig()),
      });
      if (res.success) {
        deliverMsg("✅ 已保存并生效", "ok");
        state.deliver = res.config;
        updateDeliverStatus((await api("/api/deliver/status")).watcher);
        if (showToast) toast("投递配置已保存");
        return true;
      }
      deliverMsg("❌ 保存失败", "err");
      return false;
    } catch (e) {
      deliverMsg("❌ 网络异常", "err");
      return false;
    }
  }

  async function runDeliver(dryRun) {
    const cfg = collectDeliverConfig();
    if (!cfg.SCAN_DIR) {
      toast("请先填写监控目录");
      return;
    }

    if (!dryRun) {
      const ok = await confirmDialog(
        "确认执行投递",
        `即将扫描并处理监控目录：\n${cfg.SCAN_DIR}\n\n` +
          `· 低于 ${cfg.MIN_SIZE_MB}MB 的文件会被删除\n` +
          `· 命中关键字的媒体文件会被改名并移动到目标目录\n\n确定执行吗？`,
        "🚀 确认执行"
      );
      if (!ok) return;
    }

    const btn = dryRun ? $("deliver-preview-btn") : $("deliver-run-btn");
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "⏳ 处理中...";
    deliverMsg(dryRun ? "正在预览..." : "正在执行...", "busy");

    try {
      const stats = await api("/api/deliver/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dry_run: dryRun,
          // 日期补全是一个「勾了就立刻生效」的开关，不强制先保存设置
          WESTERN_DATE_COMPLETE: $("deliver-western-date")
            ? $("deliver-western-date").checked
            : undefined,
        }),
      });
      // 执行结果统一写入「活动日志 → 文件投递」，这里不再单独渲染结果面板
      if (stats.success) {
        deliverMsg(dryRun ? "✅ 预览完成" : "✅ 执行完成", "ok");
        const handled = stats.moved + stats.copied + stats.deleted;
        toast(
          dryRun
            ? `预览完成：将处理 ${handled} 个文件，详见活动日志`
            : `完成：移动 ${stats.moved} · 复制 ${stats.copied} · 删除 ${stats.deleted}，详见活动日志`
        );
        // 有实际动作时顺带刷新日志计数，便于用户点进去看
        if (handled > 0) refreshLogCounts();
      } else {
        deliverMsg("❌ " + (stats.error || "执行失败"), "err");
        toast(stats.error || "执行失败");
      }
    } catch (e) {
      deliverMsg("❌ 请求异常", "err");
      toast("请求异常，请查看日志");
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  }

  /* ----------------------------- 目录选择器 ----------------------------- */
  let browserTargetId = null;
  let browserCurrent = "/";
  let browserRoots = [];

  /** 路径配置表单：存储路径 + 元数据子路径覆盖 */
  const pathForm = { loaded: false, dirty: false };

  /** 把 /api/status 的数据回填到路径表单（用户正在编辑时不覆盖） */
  function fillPathForm(st) {
    const mountEl = $("cfg-mount");
    const metaEl = $("cfg-meta");
    const subEl = $("cfg-meta-sub");
    const bkEl = $("cfg-backup");
    if (!mountEl || !metaEl) return;

    if (!pathForm.loaded || !pathForm.dirty) {
      mountEl.value = st.mount_base_path || "";
      metaEl.value = st.metadata_base_path || "";
      if (subEl) subEl.value = st.meta_subdir_override || "";
      if (bkEl) bkEl.value = st.meta_backup_path || "";
      pathForm.loaded = true;
      updatePathHints(st);
    }
    state.lastStatus = st;
  }

  /** 显示路径的实际解析结果，帮助用户确认映射是否正确 */
  function updatePathHints(st) {
    const s = st || state.lastStatus;
    if (!s) return;
    const watching = s.watched || [];
    const mountHint = $("cfg-mount-hint");
    const metaHint = $("cfg-meta-hint");
    const subHint = $("cfg-meta-sub-hint");

    const mountOk = !!s.mount_base_path && watching.some((w) => w.mount_ok);
    const metaOk = !!s.metadata_base_path && watching.some((w) => w.meta_ok);
    const hasWatch = watching.length > 0;

    if (mountHint) {
      if (!s.mount_base_path) {
        mountHint.textContent = "";
      } else if (!hasWatch) {
        mountHint.textContent = "尚未配置监听目录，无法校验";
      } else if (mountOk) {
        mountHint.textContent = `✅ 视频文件目录可访问（洗板实际扫描这里）：${watching[0].mount_path}`;
      } else {
        mountHint.textContent = `⚠️ 容器内找不到该目录，请检查 Docker 映射：${s.mount_base_path}`;
      }
      mountHint.className = "field-hint" + (hasWatch && !mountOk ? " bad" : "");
    }

    if (metaHint) {
      if (!s.metadata_base_path) {
        metaHint.textContent = "";
      } else if (!hasWatch) {
        metaHint.textContent = "尚未配置监听目录，无法校验";
      } else if (metaOk) {
        metaHint.textContent = `✅ 元数据目录可访问（nfo/poster/strm 所在）：${watching[0].meta_path}`;
      } else {
        metaHint.textContent = `⚠️ 容器内找不到该目录，请检查 Docker 映射：${s.metadata_base_path}`;
      }
      metaHint.className = "field-hint" + (hasWatch && !metaOk ? " bad" : "");
    }

    if (subHint) {
      if (!hasWatch) {
        subHint.textContent = "";
        subHint.className = "field-hint";
      } else {
        const derived = watching[0].meta_path || "";
        if (s.meta_subdir_override) {
          subHint.textContent = `已手动指定，元数据侧实际访问：${derived}`;
        } else {
          subHint.textContent = `留空时自动推导，当前解析为：${derived}`;
        }
        subHint.className = "field-hint" + (hasWatch && !metaOk ? " bad" : "");
      }
    }

    // 投递页的监控目录提示
    updateScanDirHint();
  }

  /** 投递页：校验监控目录是否存在，并给出可读提示 */
  function updateScanDirHint() {
    const hint = $("deliver-scan-dir-hint");
    const input = $("deliver-scan-dir");
    if (!hint || !input) return;
    const v = (input.value || "").trim();
    if (!v) {
      hint.textContent = "";
      hint.className = "field-hint";
      return;
    }
    // 前端只能做基本判断，真实存在性靠后端 /api/path_check
    checkScanDir(v);
  }

  let scanDirTimer = null;
  function checkScanDir(path) {
    const hint = $("deliver-scan-dir-hint");
    clearTimeout(scanDirTimer);
    scanDirTimer = setTimeout(async () => {
      try {
        const data = await apiPost("/api/path_check", {
          MOUNT_BASE_PATH: (state.lastStatus && state.lastStatus.mount_base_path) || undefined,
          METADATA_BASE_PATH: (state.lastStatus && state.lastStatus.metadata_base_path) || undefined,
          WATCHED_DIRS: [path],
        });
        if (!hint) return;
        const r = (data.resolved || [])[0];
        if (r && r.mount_ok) {
          hint.textContent = `✅ 容器内可访问：${r.mount_path}`;
          hint.className = "field-hint";
        } else if (r) {
          hint.textContent = `⚠️ 容器内找不到该目录：${r.mount_path}`;
          hint.className = "field-hint bad";
        } else if (data.errors && data.errors.length) {
          hint.textContent = "⚠️ " + data.errors[0];
          hint.className = "field-hint bad";
        } else {
          hint.textContent = "";
          hint.className = "field-hint";
        }
      } catch (e) {
        /* 静默 */
      }
    }, 350);
  }

  /** 收集路径表单 */
  function collectPathForm() {
    const subEl = $("cfg-meta-sub");
    return {
      MOUNT_BASE_PATH: ($("cfg-mount").value || "").trim(),
      METADATA_BASE_PATH: ($("cfg-meta").value || "").trim(),
      META_SUBDIR_OVERRIDE: subEl ? (subEl.value || "").trim() : "",
    };
  }

  async function savePaths() {
    const payload = collectPathForm();
    if (!payload.MOUNT_BASE_PATH || !payload.METADATA_BASE_PATH) {
      pathMsg("网盘根目录与元数据根目录都不能为空", "bad");
      return;
    }
    // 先做一次后端校验，路径明显有问题时不让保存
    try {
      const chk = await apiPost("/api/path_check", payload);
      if (chk.errors && chk.errors.length) {
        pathMsg(chk.errors[0], "bad");
        return;
      }
    } catch (e) {
      /* 校验失败不阻塞保存 */
    }
    const btn = $("path-save");
    btn.disabled = true;
    try {
      const data = await apiPost("/api/config", payload);
      if (data.success) {
        pathForm.dirty = false;
        pathMsg("已保存并生效", "ok");
        toast("存储路径已更新，立即生效");
        loadStatus();
      } else {
        pathMsg(data.error || "保存失败", "bad");
      }
    } catch (e) {
      pathMsg("保存失败：" + e.message, "bad");
    } finally {
      btn.disabled = false;
    }
  }

  function pathMsg(text, kind) {
    const el = $("path-msg");
    if (!el) return;
    el.textContent = text || "";
    el.className = "status-msg" + (kind ? " " + kind : "");
    if (text) {
      clearTimeout(pathMsg._t);
      pathMsg._t = setTimeout(() => {
        el.textContent = "";
      }, 4000);
    }
  }

  // -------------------------------------------------------------------------
  // 元数据备份
  // -------------------------------------------------------------------------
  function fmtBytes(n) {
    const v = Number(n) || 0;
    if (v < 1024) return v + " B";
    const units = ["KB", "MB", "GB", "TB"];
    let x = v / 1024;
    let i = 0;
    while (x >= 1024 && i < units.length - 1) {
      x /= 1024;
      i++;
    }
    return (x >= 10 ? x.toFixed(0) : x.toFixed(1)) + " " + units[i];
  }

  function bkMsg(text, kind) {
    const el = $("bk-msg");
    if (!el) return;
    el.textContent = text || "";
    el.className = "status-msg" + (kind ? " " + kind : "");
    if (text) {
      clearTimeout(bkMsg._t);
      bkMsg._t = setTimeout(() => {
        el.textContent = "";
      }, 5000);
    }
  }

  async function loadBackupStatus() {
    if (!$("bk-status")) return;
    try {
      const st = await api("/api/meta_backup/status");
      const filesEl = $("bk-files");
      const sizeEl = $("bk-size");
      const lastEl = $("bk-last");
      const syncBtn = $("bk-sync");
      const pruneBtn = $("bk-prune");
      const hint = $("cfg-backup-hint");

      if (filesEl) filesEl.textContent = st.files || 0;
      if (sizeEl) sizeEl.textContent = fmtBytes(st.bytes);
      if (syncBtn) syncBtn.disabled = !st.enabled || !!st.conflict;
      if (pruneBtn) pruneBtn.disabled = !st.enabled || !!st.conflict || !st.dirs;

      if (lastEl) {
        const ls = st.last_sync || {};
        if (!st.enabled) {
          lastEl.textContent = "未启用";
        } else if (ls.at) {
          const d = new Date(ls.at * 1000);
          const hh = String(d.getHours()).padStart(2, "0");
          const mm = String(d.getMinutes()).padStart(2, "0");
          lastEl.textContent = `上次同步 ${hh}:${mm} · 新增 ${ls.copied || 0} / 跳过 ${ls.skipped || 0}`;
        } else {
          lastEl.textContent = "尚未同步";
        }
      }

      if (hint) {
        const nestedTip = st.nested
          ? "（备份目录在元数据根内部，扫描与同步已自动跳过它）"
          : "";
        if (st.conflict) {
          hint.textContent = "⚠️ " + st.conflict;
          hint.className = "field-hint bad";
        } else if (!st.enabled) {
          hint.textContent = "留空则不启用备份；填写后洗板会自动维护快照";
          hint.className = "field-hint";
        } else if (!st.files) {
          hint.textContent = `✅ 已启用（${st.root}），但备份目录还是空的，建议点「立即同步」建立初始快照${nestedTip}`;
          hint.className = "field-hint";
        } else {
          hint.textContent = `✅ 已启用：${st.root} · ${st.dirs} 个目录 / ${st.files} 个文件${nestedTip}`;
          hint.className = "field-hint";
        }
      }
    } catch (e) {
      /* 静默 */
    }
  }

  async function saveBackupPath() {
    const el = $("cfg-backup");
    if (!el) return;
    const btn = $("bk-save");
    btn.disabled = true;
    try {
      const data = await apiPost("/api/config", { META_BACKUP_PATH: (el.value || "").trim() });
      if (data.success) {
        bkMsg("已保存并生效", "ok");
        toast("元数据备份目录已更新");
        await loadStatus();
        await loadBackupStatus();
      } else {
        bkMsg(data.error || "保存失败", "bad");
      }
    } catch (e) {
      bkMsg("保存失败：" + e.message, "bad");
    } finally {
      btn.disabled = false;
    }
  }

  async function syncBackup() {
    const btn = $("bk-sync");
    const old = btn.textContent;
    btn.disabled = true;
    btn.textContent = "⏳ 同步中…";
    bkMsg("正在同步，文件较多时需要一会儿…");
    try {
      const data = await apiPost("/api/meta_backup/sync", {});
      if (data.ok) {
        bkMsg(data.message || "同步完成", "ok");
        toast(data.message || "同步完成");
      } else {
        bkMsg(data.message || "同步失败", "bad");
      }
    } catch (e) {
      bkMsg("同步失败：" + e.message, "bad");
    } finally {
      btn.textContent = old;
      await loadBackupStatus();
    }
  }

  async function pruneBackup() {
    const btn = $("bk-prune");
    if (!btn) return;
    if (!confirm("清理孤儿备份？\n\n会删掉「备份里有、元数据目录里已经不存在」的那一份。\n元数据目录里还在的影片不受影响。")) {
      return;
    }
    const old = btn.textContent;
    btn.disabled = true;
    btn.textContent = "⏳ 清理中…";
    bkMsg("正在清理孤儿备份…");
    try {
      const data = await apiPost("/api/meta_backup/prune", {});
      if (data.ok) {
        bkMsg(data.message || "清理完成", "ok");
        toast(data.message || "清理完成");
      } else {
        bkMsg(data.message || "清理失败", "bad");
      }
    } catch (e) {
      bkMsg("清理失败：" + e.message, "bad");
    } finally {
      btn.textContent = old;
      await loadBackupStatus();
    }
  }

  async function loadBrowser(path) {
    const list = $("browser-list");
    list.innerHTML = '<div class="empty-hint">加载中...</div>';
    try {
      const data = await api("/api/deliver/browse?path=" + encodeURIComponent(path));
      if (!data.success) {
        list.innerHTML = `<div class="empty-hint">${escapeHtml(data.error || "无法读取")}</div>`;
        return;
      }
      browserCurrent = data.path;
      if (data.roots) browserRoots = data.roots;
      $("browser-path").textContent = data.path;

      // 快捷跳转：网盘根 / 元数据根，省去从 / 逐层点进去
      const quick = $("browser-quick");
      if (quick) {
        const cur = (data.path || "").replace(/\/+$/, "");
        quick.innerHTML = browserRoots
          .filter((r) => r && r !== "/")
          .map((r) => {
            const on = cur === r || cur.startsWith(r.replace(/\/+$/, "") + "/");
            return `<button type="button" class="browser-quick-btn${on ? " on" : ""}" data-path="${escapeHtml(
              r
            )}">${escapeHtml(r)}</button>`;
          })
          .join("");
      }

      const parts = [];
      if (data.parent) {
        parts.push('<div class="browser-entry up" data-path="' + escapeHtml(data.parent) + '">⬆️ 上一级</div>');
      }
      if (!(data.dirs || []).length) {
        parts.push('<div class="empty-hint">该目录下没有子文件夹</div>');
      }
      (data.dirs || []).forEach((d) => {
        parts.push(
          '<div class="browser-entry" data-path="' + escapeHtml(d.path) + '">📁 ' + escapeHtml(d.name) + "</div>"
        );
      });
      list.innerHTML = parts.join("");

      list.querySelectorAll(".browser-entry[data-path]").forEach((el) => {
        el.addEventListener("click", () => loadBrowser(el.dataset.path));
      });
    } catch (e) {
      list.innerHTML = '<div class="empty-hint">读取失败</div>';
    }
  }

  function openBrowser(initial) {
    if (arguments.length === 0 || initial === undefined) {
      browserTargetId = $("deliver-scan-dir");
    }
    $("browser").hidden = false;
    // 默认打开网盘根目录，而不是从 / 开始逐层点击
    const start = initial || (state.lastStatus && state.lastStatus.mount_base_path) || "/";
    loadBrowser(start);
  }
  /* -------------------- 猎犬 / 查重的独立扫描路径 -------------------- */
  /* UI 形态：一行一个路径的列表，每行右侧有「浏览」和「删除」按钮，
     顶部有「添加」按钮。留空则自动回退默认（元数据侧监听目录）。 */

  /** 读取并回填某任务页的扫描路径 */
  function loadScanPaths(kind) {
    const st = state.lastStatus;
    if (!st) {
      api("/api/status").then((s) => {
        if (s && s.success) {
          state.lastStatus = s;
          fillScanPaths(kind, s);
        }
      });
      return;
    }
    fillScanPaths(kind, st);
  }

  function fillScanPaths(kind, st) {
    const listEl = $(kind + "-path-list");
    if (!listEl) return;
    const list = (kind === "hound" ? st.hound_scan_paths : st.dedup_scan_paths) || [];

    listEl.replaceChildren();
    if (!list.length) {
      const empty = document.createElement("div");
      empty.className = "scan-path-empty";
      empty.textContent = "尚未设置，将使用默认目录";
      listEl.appendChild(empty);
    } else {
      list.forEach((p) => listEl.appendChild(makeScanPathRow(kind, p)));
    }

    const hint = $(kind + "-paths-hint");
    if (hint) {
      const defaults = st.default_scan_paths || [];
      if (list.length) {
        hint.textContent = `共 ${list.length} 个扫描目录`;
        hint.className = "field-hint";
      } else if (defaults.length) {
        hint.textContent = `未设置，默认扫描：${defaults.join(" , ")}`;
        hint.className = "field-hint";
      } else {
        hint.textContent = "未设置扫描路径，且没有可用的默认目录";
        hint.className = "field-hint bad";
      }
    }
  }

  /** 构造一行路径：输入框 + 浏览 + 删除 */
  function makeScanPathRow(kind, value) {
    const row = document.createElement("div");
    row.className = "scan-path-item";

    const input = document.createElement("input");
    input.type = "text";
    input.className = "scan-path-input";
    input.value = value || "";
    input.placeholder = "/metadata/9KG/STRM";
    input.autocomplete = "off";
    input.spellcheck = false;

    const browse = document.createElement("button");
    browse.type = "button";
    browse.className = "scan-path-btn";
    browse.title = "浏览选择目录";
    browse.textContent = "📁";
    browse.addEventListener("click", () => {
      browserTargetId = input;
      $("browser").hidden = false;
      const st = state.lastStatus || {};
      loadBrowser(st.metadata_base_path || st.mount_base_path || "/");
    });

    const del = document.createElement("button");
    del.type = "button";
    del.className = "scan-path-btn danger";
    del.title = "删除此路径";
    del.textContent = "🗑️";
    del.addEventListener("click", () => {
      row.remove();
      const listEl = $(kind + "-path-list");
      if (listEl && !listEl.querySelector(".scan-path-item")) {
        fillScanPathsEmpty(kind);
      }
    });

    row.appendChild(input);
    row.appendChild(browse);
    row.appendChild(del);
    return row;
  }

  function fillScanPathsEmpty(kind) {
    const listEl = $(kind + "-path-list");
    if (!listEl) return;
    listEl.replaceChildren();
    const empty = document.createElement("div");
    empty.className = "scan-path-empty";
    empty.textContent = "尚未设置，将使用默认目录";
    listEl.appendChild(empty);
  }

  /** 添加一行空白路径 */
  function addScanPathRow(kind) {
    const listEl = $(kind + "-path-list");
    if (!listEl) return;
    const empty = listEl.querySelector(".scan-path-empty");
    if (empty) empty.remove();
    const row = makeScanPathRow(kind, "");
    listEl.appendChild(row);
    const input = row.querySelector(".scan-path-input");
    if (input) input.focus();
  }

  /** 收集当前列表里的路径并保存 */
  async function saveScanPaths(kind) {
    const listEl = $(kind + "-path-list");
    if (!listEl) return;
    const vals = [...listEl.querySelectorAll(".scan-path-input")]
      .map((el) => (el.value || "").trim())
      .filter(Boolean);
    // 去重
    const uniq = [];
    vals.forEach((v) => {
      if (!uniq.includes(v)) uniq.push(v);
    });

    const key = kind === "hound" ? "HOUND_SCAN_PATHS" : "DEDUP_SCAN_PATHS";
    try {
      const res = await apiPost("/api/config", { [key]: uniq });
      if (res.success) {
        toast(kind === "hound" ? "空间猎犬扫描路径已保存" : "影片查重扫描路径已保存");
        const s = await api("/api/status");
        if (s && s.success) {
          state.lastStatus = s;
          fillScanPaths(kind, s);
        }
      } else {
        toast("保存失败：" + (res.error || "未知错误"));
      }
    } catch (e) {
      toast("保存失败：" + e.message);
    }
  }

  /* ----------------------------- 概览 ----------------------------- */
  function setStat(id, text, cls) {
    const el = $(id);
    el.textContent = text;
    el.className = "stat-value" + (cls ? " " + cls : "");
  }

  function renderOverviewLtxlibAlert(alert) {
    const box = $("overview-ltxlib-alert");
    if (!box) return;
    if (!alert || !alert.show) {
      box.hidden = true;
      box.classList.remove("is-danger", "is-warn");
      return;
    }
    const isDanger = alert.level !== "warn";
    box.classList.toggle("is-danger", isDanger);
    box.classList.toggle("is-warn", !isDanger);
    const titleEl = $("overview-ltxlib-alert-title");
    const msgEl = $("overview-ltxlib-alert-msg");
    const btnEl = $("overview-ltxlib-alert-btn");
    if (titleEl) {
      titleEl.textContent = isDanger
        ? (alert.status === "invalid" ? "LTXLib Cookie 已失效" : "LTXLib Cookie 已过期")
        : "LTXLib Cookie 即将过期";
    }
    if (msgEl) {
      msgEl.textContent = alert.message || alert.summary || "";
    }
    if (btnEl) {
      btnEl.classList.toggle("btn-danger", isDanger);
      btnEl.classList.toggle("btn-ghost", !isDanger);
    }
    box.hidden = false;
  }

  async function loadStatus() {
    try {
      const st = await api("/api/status");
      if (!st.success) return;

      renderOverviewLtxlibAlert(st.ltxlib_cookie_alert);

      setStat("stat-mode", st.dry_run ? "DRY RUN" : "实弹武装", st.dry_run ? "warn" : "bad");

      // 自动洗板总开关状态（与运行模式分开显示，避免混淆）
      const modeHint = $("stat-mode-hint");
      if (modeHint) {
        const off = st.wash_enabled === false;
        modeHint.textContent = off
          ? "⏸️ 自动洗板已关闭（不触发对决）"
          : "自动洗板开启（CD2 推送后自动对决）";
      }

      const watched = st.watched || [];
      setStat("stat-watched", watched.length ? watched.length + " 个" : "未配置",
        watched.length ? "" : "bad");

      $("stat-mount-path").textContent = st.mount_base_path || "-";
      $("stat-meta-path").textContent = st.metadata_base_path || "-";

      const mountOk = watched.some((w) => w.mount_ok);
      const metaOk = watched.some((w) => w.meta_ok);
      setStat("stat-mount", mountOk ? "已挂载" : "未挂载", mountOk ? "ok" : "bad");
      setStat("stat-meta", metaOk ? "可访问" : "不可访问", metaOk ? "ok" : "bad");

      // 路径明细
      const list = $("path-list");
      if (!watched.length) {
        list.innerHTML = '<div class="empty-hint">未配置任何监听目录</div>';
      } else {
        list.innerHTML = watched
          .map(
            (w) => `
          <div class="path-item">
            <div class="path-item-head">
              <span class="path-item-title">${escapeHtml(w.watch_path)}</span>
              <span class="${w.mount_ok && w.meta_ok ? "badge-ok" : "badge-bad"}">
                ${w.mount_ok && w.meta_ok ? "正常" : "异常"}
              </span>
            </div>
            <div class="path-row"><span class="k">网盘</span><span>${escapeHtml(w.mount_path)}</span>
              <span class="${w.mount_ok ? "badge-ok" : "badge-bad"}">${w.mount_ok ? "存在" : "缺失"}</span></div>
            <div class="path-row"><span class="k">元数据</span><span>${escapeHtml(w.meta_path)}</span>
              <span class="${w.meta_ok ? "badge-ok" : "badge-bad"}">${w.meta_ok ? "存在" : "缺失"}</span></div>
          </div>`
          )
          .join("");
      }

      // 配置视图的路径表单：只在用户没改动时回填，避免轮询覆盖正在编辑的内容
      fillPathForm(st);

      // 模式指示
      const pill = $("mode-pill");
      pill.textContent = st.dry_run ? "DRY RUN 模拟" : "实弹武装";
      pill.className = "pill " + (st.dry_run ? "pill-warn" : "pill-danger");

      const foot = $("foot-mode");
      foot.textContent = st.dry_run ? "DRY RUN 模拟" : "实弹武装";
      foot.classList.toggle("danger", !st.dry_run);

      const footVer = document.querySelector(".foot-version");
      if (footVer && st.version_full) footVer.textContent = st.version_full;

      // 若页面 HTML 来自浏览器/代理旧缓存导致版本不一致，自动破缓存重载一次
      const htmlVer = document.documentElement.getAttribute("data-app-version");
      if (htmlVer && st.version_full && htmlVer !== st.version_full) {
        try {
          if (sessionStorage.getItem("9kgwash-ver-bust") !== st.version_full) {
            sessionStorage.setItem("9kgwash-ver-bust", st.version_full);
            location.replace(location.pathname + "?_v=" + encodeURIComponent(st.version || Date.now()) + location.hash);
            return;
          }
        } catch (e) {}
      }

      state.loaded.overview = true;
    } catch (e) {
      setStat("stat-mode", "读取失败", "bad");
    }
  }

  /* ----------------------------- 日志 ----------------------------- */
  /** 判断内容变化时要不要自动滚到底部。
   *  规则：用户没手动往回翻（logFollow=true）就自动跟随；搜索时总是滚到首条结果。 */
  function shouldFollowLog() {
    return state.logFollow !== false;
  }

  /** 滚到底部 */
  function scrollLogToBottom(smooth) {
    const box = $("log-box");
    if (!box) return;
    if (smooth && box.scrollTo) {
      box.scrollTo({ top: box.scrollHeight, behavior: "smooth" });
    } else {
      box.scrollTop = box.scrollHeight;
    }
  }

  /** 高亮搜索关键字 */
  function highlightLog(text, q) {
    const safe = escapeHtml(text);
    if (!q) return safe;
    const needle = q.toLowerCase();
    const low = safe.toLowerCase();
    let out = "";
    let i = 0;
    while (true) {
      const idx = low.indexOf(needle, i);
      if (idx < 0) {
        out += safe.slice(i);
        break;
      }
      out += safe.slice(i, idx) + '<mark class="log-hit">' + safe.slice(idx, idx + q.length) + "</mark>";
      i = idx + q.length;
    }
    return out;
  }

  function renderLogs(lines) {
    const box = $("log-box");
    const q = (state.logQuery || "").trim();
    const follow = shouldFollowLog();
    const frag = document.createDocumentFragment();

    for (const raw of lines) {
      const line = String(raw).replace(/\r?\n$/, "");
      const div = document.createElement("div");
      div.className = "log-line";
      const m = line.match(/^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (\[[A-Z]+\]) (.*)$/);
      if (m) {
        if (m[2] === "[ERROR]") div.classList.add("lvl-error");
        else if (m[2] === "[WARNING]") div.classList.add("lvl-warning");
        div.innerHTML =
          '<span class="ts">' + escapeHtml(m[1]) + "</span> " + highlightLog(m[3], q);
      } else {
        div.innerHTML = highlightLog(line, q);
      }
      frag.appendChild(div);
    }
    box.replaceChildren(frag);

    // 渲染后立即滚动：跟随模式滚到底；搜索模式滚到第一条命中
    if (follow) {
      scrollLogToBottom(false);
      // 布局完成后补一次，兼容图片/字体导致的二次回流
      requestAnimationFrame(() => scrollLogToBottom(false));
    }
  }

  function updateLogFollowUI() {
    const btn = $("follow-btn");
    if (!btn) return;
    const on = shouldFollowLog();
    btn.textContent = on ? "⬇️ 自动跟随" : "⏸️ 已锁定";
    btn.classList.toggle("is-on", on);
    btn.title = on ? "新日志会自动滚动到底部（点击锁定）" : "已锁定当前位置（点击恢复自动跟随）";
  }

  function setLogFollow(on, notify) {
    state.logFollow = !!on;
    updateLogFollowUI();
    if (on) {
      scrollLogToBottom(true);
      if (notify) toast("已恢复自动跟随");
    } else if (notify) {
      toast("已锁定日志位置");
    }
  }

  async function fetchLogs() {
    if (state.logPaused) return;
    try {
      const cat = state.logCategory || "all";
      const q = (state.logQuery || "").trim();
      // 搜索时放宽行数上限，尽量多给出命中结果
      const limit = q ? 500 : 200;
      const url =
        `/api/logs?category=${encodeURIComponent(cat)}&limit=${limit}` +
        (q ? `&q=${encodeURIComponent(q)}` : "");
      const data = await api(url);
      const lines = data.logs || [];
      const text = cat + "|" + q + "|" + lines.join("");
      if (text !== state.lastLogText) {
        state.lastLogText = text;
        renderLogs(lines);
        updateLogSearchInfo(lines.length, q);
      }
    } catch (e) {
      /* 静默重试 */
    }
  }

  /** 搜索状态提示：命中条数 / 无结果 */
  function updateLogSearchInfo(count, q) {
    const el = $("log-search-info");
    if (!el) return;
    if (!q) {
      el.textContent = "";
      el.className = "log-search-info";
      return;
    }
    if (count > 0) {
      el.textContent = `命中 ${count} 条`;
      el.className = "log-search-info ok";
    } else {
      el.textContent = "没有匹配的日志";
      el.className = "log-search-info none";
    }
  }

  /** 执行搜索（防抖调用） */
  function applyLogSearch(q) {
    state.logQuery = q || "";
    state.lastLogText = "";
    // 搜索时强制跟随（滚到首条结果）
    if (state.logQuery.trim()) state.logFollow = true;
    updateLogFollowUI();
    fetchLogs();
  }

  /** 刷新各分类的条数徽标 */
  async function refreshLogCounts() {
    try {
      const data = await api("/api/logs/categories");
      (data.categories || []).forEach((c) => {
        const el = document.querySelector(`.log-tab-count[data-count="${c.key}"]`);
        if (el) el.textContent = c.count ? c.count : "";
      });
    } catch (e) {
      /* 忽略 */
    }
  }

  /** 切换日志分类（保留当前搜索词，相当于在该分类内搜索） */
  function switchLogCategory(cat) {
    state.logCategory = cat;
    state.lastLogText = "";
    state.logFollow = true;
    updateLogFollowUI();
    document.querySelectorAll(".log-tab").forEach((t) => {
      t.classList.toggle("active", t.dataset.cat === cat);
    });
    fetchLogs();
  }

  function toggleLogPause() {
    state.logPaused = !state.logPaused;
    const btn = $("pause-btn");
    const ind = $("log-indicator");
    const dot = $("nav-log-dot");
    if (state.logPaused) {
      btn.textContent = "▶️ 恢复";
      ind.textContent = "已暂停";
      ind.classList.add("paused");
      if (dot) dot.style.display = "none";
    } else {
      btn.textContent = "⏸️ 暂停";
      ind.textContent = "实时监控中";
      ind.classList.remove("paused");
      if (dot) dot.style.display = "";
      fetchLogs();
    }
  }

  /* ----------------------------- 空间猎犬 ----------------------------- */
  /* ----------------------------- 空间猎犬 ----------------------------- */
  const HOUND_BADGE = {
    empty: ["网盘也为空", "shell-ok"],
    missing: ["网盘已不存在", "shell-ok"],
    has_video: ["网盘仍有视频", "shell-bad"],
    unknown: ["网盘状态未知", "shell-warn"],
    unmapped: ["无法映射网盘", "shell-dim"],
  };

  /** 后缀归一化：补点、转小写、校验合法性 */
  function normExt(raw) {
    let s = String(raw || "").trim().toLowerCase();
    if (!s) return "";
    if (!s.startsWith(".")) s = "." + s;
    return /^\.[a-z0-9]{1,10}$/.test(s) ? s : "";
  }

  let houndExtInput = null;

  /** 初始化内容后缀标签输入（改动即保存） */
  function initHoundExts() {
    const host = $("hound-exts-list");
    if (!host || houndExtInput) return;
    houndExtInput = createKeywordInput(host, state.houndExts || []);
    houndExtInput.onChange(() => {
      const exts = houndExtInput.get().map(normExt).filter(Boolean);
      saveHoundExts(exts);
    });
  }

  /** 从 /api/status 拉取后缀并回填（没有 status 时先拉一次） */
  function ensureHoundExts() {
    const st = state.lastStatus;
    if (st && st.hound_content_exts) {
      state.houndExts = st.hound_content_exts.slice();
      renderHoundExts(state.houndExts);
      return;
    }
    api("/api/status")
      .then((s) => {
        if (s && s.success) {
          state.lastStatus = s;
          state.houndExts = (s.hound_content_exts || []).slice();
          renderHoundExts(state.houndExts);
        }
      })
      .catch(() => {});
  }

  function renderHoundExts(exts) {
    if (!houndExtInput) return;
    houndExtInput.set(exts || []);
    const hint = $("hound-exts-hint");
    if (hint) {
      hint.textContent = exts && exts.length
        ? `共 ${exts.length} 个后缀；目录内存在任一后缀的文件即视为「有内容」`
        : "未设置，将使用默认后缀（.strm + 常见视频格式）";
      hint.className = "field-hint";
    }
  }

  async function saveHoundExts(exts) {
    try {
      const res = await apiPost("/api/config", { HOUND_CONTENT_EXTS: exts });
      if (res.success) {
        toast(exts.length ? "内容后缀已保存" : "内容后缀已清空，将使用默认值");
        renderHoundExts(exts);
        loadStatus();
      } else {
        toast("保存失败：" + (res.error || "未知错误"));
      }
    } catch (e) {
      toast("保存失败：" + e.message);
    }
  }

  function renderEmptyFolders(items, summary) {
    // 兼容旧格式（纯字符串数组）
    const list = (items || []).map((it) =>
      typeof it === "string"
        ? { local: it, mount: null, mapped: false, mount_state: "unmapped", mount_video_count: 0 }
        : it
    );
    state.houndItems = list;
    state.emptyFolders = list.map((i) => i.local);

    const box = $("hound-results");
    const countEl = $("hound-count");

    if (!list.length) {
      box.innerHTML = '<div class="empty-hint">✅ 完美！未发现任何空壳目录。</div>';
      $("hound-actions").hidden = true;
      if (countEl) countEl.textContent = "";
      return;
    }

    const s = summary || {};
    const parts = [`共 ${list.length} 个`];
    if (s.both_empty) parts.push(`两边都空 ${s.both_empty}`);
    if (s.mount_has_video) parts.push(`网盘有视频 ${s.mount_has_video}`);
    if (s.unmapped) parts.push(`无法映射 ${s.unmapped}`);
    if (countEl) countEl.textContent = parts.join(" · ");

    box.innerHTML = list
      .map((it) => {
        const [text, cls] = HOUND_BADGE[it.mount_state] || HOUND_BADGE.unknown;
        let badge = text;
        if (it.mount_state === "has_video" && it.mount_video_count) {
          badge = `网盘仍有 ${it.mount_video_count} 个视频`;
        }
        const mountLine = it.mount ? "网盘: " + it.mount : "网盘: 无法映射到对应目录";
        return (
          '<div class="shell-item">' +
          '<span class="shell-mark">🗑️</span>' +
          '<span class="shell-info">' +
          '<span class="path" title="' +
          escapeHtml(it.local) +
          '">' +
          escapeHtml(it.local) +
          "</span>" +
          '<span class="shell-mount" title="' +
          escapeHtml(mountLine) +
          '">' +
          escapeHtml(mountLine) +
          "</span>" +
          "</span>" +
          '<span class="shell-badge ' +
          cls +
          '">' +
          escapeHtml(badge) +
          "</span>" +
          "</div>"
        );
      })
      .join("");

    $("hound-actions").hidden = false;
  }

  async function scanEmptyFolders() {
    if (state.busy) return;
    state.busy = true;
    const btn = $("hound-scan-btn");
    const label = btn.textContent;
    btn.textContent = "⏳ 扫描中...";
    btn.disabled = true;
    try {
      beginProgressWatch("hound");
      const data = await api("/api/scan_empty_folders");
      if (!data.success) {
        toast("扫描失败: " + (data.error || "未知错误"));
        return;
      }
      renderEmptyFolders(data.items || data.empty_meta || [], data.summary || {});
      toast("扫描完成，详见活动日志");
    } catch (e) {
      toast("扫描请求失败，请检查后端状态");
    } finally {
      btn.textContent = label;
      btn.disabled = false;
      state.busy = false;
    }
  }

  async function deleteEmptyFolders(includeMount) {
    const items = state.houndItems || [];
    if (!items.length) return;

    let targets = items;
    let title;
    let body;
    let okLabel;

    if (includeMount) {
      targets = items.filter(
        (i) => i.mapped && (i.mount_state === "empty" || i.mount_state === "missing")
      );
      const skipped = items.length - targets.length;
      title = "⚠️ 两边都删";
      body =
        `即将删除 ${targets.length} 个「网盘侧也为空」的目录（本地 + 网盘）。\n` +
        (skipped > 0 ? `其余 ${skipped} 个因「网盘仍有内容」或「无法映射」将被跳过。\n` : "") +
        `操作不可逆，确定执行吗？`;
      okLabel = "确认两边都删";
    } else {
      title = "⚠️ 删除本地目录";
      body =
        `即将永久物理删除列表中的 ${items.length} 个本地空壳文件夹（不动网盘）。\n` +
        `操作不可逆，确定执行吗？`;
      okLabel = "确认删除本地";
    }

    if (!targets.length) {
      toast("没有「两边都空」的条目可删除");
      return;
    }

    const ok = await confirmDialog(title, body, okLabel);
    if (!ok) return;

    const btn = $(includeMount ? "hound-del-both-btn" : "hound-del-btn");
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "⏳ 正在删除...";
    try {
      const data = await api("/api/delete_empty_folders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ items: targets, include_mount: includeMount }),
      });
      if (data.success) {
        const bits = [`本地 ${data.deleted} 个`];
        if (includeMount) bits.push(`网盘 ${data.mount_deleted} 个`);
        toast(`删除完成：${bits.join("，")}`);
        cancelHound();
      } else {
        toast("删除过程异常，请查看日志");
      }
    } catch (e) {
      toast("网络请求失败");
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  }

  function cancelHound() {
    state.emptyFolders = [];
    state.houndItems = [];
    $("hound-results").innerHTML =
      '<div class="empty-hint">暂无空壳扫描数据<br><small>点击右上角「开始扫描」</small></div>';
    $("hound-actions").hidden = true;
    $("hound-count").textContent = "";
  }

  /* ----------------------------- 影片查重 ----------------------------- */
  function renderDuplicates(groups) {
    state.duplicates = groups.slice();
    const box = $("dedup-results");
    $("dedup-count").textContent = groups.length ? `共 ${groups.length} 组` : "";
    if (!groups.length) {
      box.innerHTML = '<div class="empty-hint">✅ 媒体库干干净净！未发现任何本地重复影片。</div>';
      $("dedup-actions").hidden = true;
      return;
    }
    box.innerHTML = groups
      .map((item, idx) => {
        const raws = (item.raw_fanhaos || [])
          .map(
            (rf) =>
              '<span class="chip" data-copy="' +
              escapeHtml(rf) +
              '" title="点击复制 ' +
              escapeHtml(rf) +
              '">📋 ' +
              escapeHtml(rf) +
              "</span>"
          )
          .join("");
        const files = (item.files || [])
          .map((f) => {
            // 扫描完直接显示完整目录，不用悬停才能看到
            const dir = (f.path || "").replace(/[\\/][^\\/]+$/, "");
            return (
              '<div class="dup-file ' +
              (f.is_winner ? "winner" : "loser") +
              '">' +
              '<span class="dup-mark">' +
              (f.is_winner ? "👑" : "🗑️") +
              "</span>" +
              '<span class="dup-info">' +
              '<span class="name" title="' +
              escapeHtml(f.path) +
              '">' +
              escapeHtml(f.name) +
              "</span>" +
              '<span class="dup-dir" title="' +
              escapeHtml(dir) +
              '">' +
              escapeHtml(dir) +
              "</span>" +
              "</span>" +
              '<span class="tag">权:' +
              f.weight +
              "</span></div>"
            );
          })
          .join("");
        return (
          '<div class="dup-group"><div class="dup-head">' +
          '<span class="dup-title" title="重复影片的主番号">#' +
          (idx + 1) +
          " 【" +
          escapeHtml(item.canonical_fanhao) +
          "】</span>" +
          '<div class="dup-raws">' +
          raws +
          "</div></div>" +
          files +
          "</div>"
        );
      })
      .join("");
    $("dedup-actions").hidden = false;
  }

  async function scanDuplicates() {
    if (state.busy) return;
    state.busy = true;
    const btn = $("dedup-scan-btn");
    const label = btn.textContent;
    btn.textContent = "⏳ 扫描中...";
    btn.disabled = true;
    try {
      beginProgressWatch("dedup");
      const data = await api("/api/scan_duplicates");
      if (!data.success) {
        toast("查重失败: " + (data.error || "未知错误"));
        return;
      }
      renderDuplicates(data.duplicates || []);
      toast("查重完成，详见活动日志");
    } catch (e) {
      toast("查重请求异常，请检查后端状态");
    } finally {
      btn.textContent = label;
      btn.disabled = false;
      state.busy = false;
    }
  }

  async function resolveDuplicates() {
    if (!state.duplicates.length) return;
    const ok = await confirmDialog(
      "⚠️ 终极洗板警告",
      `即将清理选定的 ${state.duplicates.length} 组重复影片！\n\n` +
        "【本操作将直接删除被淘汰影片所在的整个本地文件夹以及网盘上对应的整个文件夹】\n" +
        "（若当前为 DRY RUN 模式则仅记录日志，不实施真删）\n\n确定继续执行吗？",
      "⚡ 确认洗板"
    );
    if (!ok) return;

    const btn = $("dedup-wash-btn");
    btn.disabled = true;
    btn.textContent = "🧹 执行中...";
    try {
      const data = await api("/api/resolve_duplicates", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ duplicates: state.duplicates }),
      });
      if (data.success) {
        toast(`查重洗板完成：清退 ${data.deleted} 处`);
        cancelDedup();
      } else {
        toast("执行洗板出现异常，请参阅活动日志");
      }
    } catch (e) {
      toast("网络请求失败");
    } finally {
      btn.disabled = false;
      btn.textContent = "⚡ 一键洗板清理";
    }
  }

  function cancelDedup() {
    state.duplicates = [];
    $("dedup-results").innerHTML =
      '<div class="empty-hint">暂无查重数据<br><small>点击右上角「开始查重」</small></div>';
    $("dedup-actions").hidden = true;
    $("dedup-count").textContent = "";
  }

  /* ----------------------------- 配置 ----------------------------- */
  async function saveConfig(event) {
    event.preventDefault();
    const msg = $("status-msg");
    msg.textContent = "正在保存...";
    msg.className = "status-msg busy";

    const washEl = $("wash_enabled");
    const ignoreEl = $("ignore_digits");
    const payload = {
      DB_ONLINE_WEBHOOK: $("db_webhook").value.trim(),
      STRM_WEBHOOK: $("strm_webhook").value.trim(),
      WASH_ENABLED: washEl.type === "checkbox" ? washEl.checked : washEl.value === "true",
      DRY_RUN: $("dry_run").value === "true",
      IGNORE_LEADING_DIGITS: ignoreEl.type === "checkbox" ? ignoreEl.checked : ignoreEl.value === "true",
    };

    try {
      const res = await api("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res.success) {
        msg.textContent = "✅ 已保存并实时生效";
        msg.className = "status-msg ok";
        toast("配置已热更新");
        loadStatus();
      } else {
        msg.textContent = "❌ 保存失败";
        msg.className = "status-msg err";
      }
    } catch (e) {
      msg.textContent = "❌ 网络异常";
      msg.className = "status-msg err";
    }
  }

  /* ----------------------------- 事件绑定 ----------------------------- */
  function bind() {
    $("nav").addEventListener("click", (e) => {
      const item = e.target.closest(".nav-item");
      if (item) switchView(item.dataset.view);
    });

    document.querySelectorAll("[data-goto]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.goto));
    });

    document.querySelectorAll("[data-cfg-jump]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = $(btn.dataset.cfgJump);
        if (target && target.scrollIntoView) {
          target.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      });
    });

    $("menu-btn").addEventListener("click", openDrawer);

    $("hound-scan-btn").addEventListener("click", scanEmptyFolders);
    $("hound-del-btn").addEventListener("click", () => deleteEmptyFolders(false));
    $("hound-del-both-btn").addEventListener("click", () => deleteEmptyFolders(true));
    $("hound-exts-reset").addEventListener("click", () => {
      const defs = (state.lastStatus && state.lastStatus.default_hound_content_exts) || [];
      renderHoundExts(defs);
      saveHoundExts(defs);
    });
    $("hound-cancel-btn").addEventListener("click", cancelHound);

    // 猎犬/查重的扫描路径：列表式增删 + 保存
    document.querySelectorAll(".scan-path-add").forEach((btn) => {
      btn.addEventListener("click", () => addScanPathRow(btn.dataset.kind));
    });
    document.querySelectorAll(".scan-path-save").forEach((btn) => {
      btn.addEventListener("click", () => saveScanPaths(btn.dataset.kind));
    });

    $("dedup-scan-btn").addEventListener("click", scanDuplicates);
    $("dedup-wash-btn").addEventListener("click", resolveDuplicates);
    $("dedup-cancel-btn").addEventListener("click", cancelDedup);

    $("config-form").addEventListener("submit", saveConfig);
    $("theme-toggle").addEventListener("click", toggleTheme);
    $("weight-save").addEventListener("click", saveWeights);
    $("weight-reset").addEventListener("click", async () => {
      const tags = state.weightDefaultTags && state.weightDefaultTags.length
        ? state.weightDefaultTags
        : null;
      const combos = state.weightDefaultCombos && state.weightDefaultCombos.length
        ? state.weightDefaultCombos
        : null;
      if (!combos) {
        toast("默认配置缺失，请刷新页面");
        return;
      }
      await api("/api/weight", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(tags ? { tags, combos } : { combos }),
      });
      toast("已恢复默认组合");
      loadWeights();
    });

    // 自定义权重档位
    $("combo-add").addEventListener("click", addCombo);
    $("tag-add").addEventListener("click", openTagModal);
    $("weight-modal-cancel").addEventListener("click", closeTagModal);
    if ($("weight-modal-close")) $("weight-modal-close").addEventListener("click", closeTagModal);
    if ($("modal-close")) $("modal-close").addEventListener("click", () => $("modal-cancel").click());
    if ($("browser-close")) $("browser-close").addEventListener("click", () => $("browser-cancel").click());
    $("weight-modal-ok").addEventListener("click", confirmTagModal);
    $("weight-modal").addEventListener("click", (e) => {
      if (e.target.id === "weight-modal") closeTagModal();
    });
    $("pause-btn").addEventListener("click", toggleLogPause);
    $("clear-btn").addEventListener("click", () => {
      $("log-box").replaceChildren();
      state.lastLogText = "\u0000-cleared";
    });

    // 日志自动跟随开关
    $("follow-btn").addEventListener("click", () => {
      setLogFollow(!shouldFollowLog(), true);
    });

    // 用户手动往上翻时自动锁定，翻回底部时恢复跟随
    $("log-box").addEventListener("scroll", () => {
      const box = $("log-box");
      const atBottom = box.scrollHeight - box.clientHeight <= box.scrollTop + 8;
      if (!atBottom && state.logFollow) {
        state.logFollow = false;
        updateLogFollowUI();
      } else if (atBottom && !state.logFollow && state.logQuery === "") {
        state.logFollow = true;
        updateLogFollowUI();
      }
    });

    // 日志搜索（输入防抖 300ms，回车立即执行）
    let searchTimer = null;
    const doSearch = (val) => {
      state.logCategory = state.logCategory || "all";
      applyLogSearch(val);
    };
    $("log-search").addEventListener("input", (e) => {
      const val = e.target.value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => doSearch(val), 300);
    });
    $("log-search").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        clearTimeout(searchTimer);
        doSearch(e.target.value);
      } else if (e.key === "Escape") {
        e.target.value = "";
        clearTimeout(searchTimer);
        doSearch("");
      }
    });
    $("log-search-clear").addEventListener("click", () => {
      const input = $("log-search");
      input.value = "";
      clearTimeout(searchTimer);
      doSearch("");
      input.focus();
    });

    // 日志分类标签页
    $("log-tabs").addEventListener("click", (e) => {
      const tab = e.target.closest(".log-tab");
      if (tab) switchLogCategory(tab.dataset.cat);
    });

    /* ---------- 文件投递 ---------- */
    $("deliver-save-btn").addEventListener("click", () => saveDeliverConfig(true));
    $("deliver-preview-btn").addEventListener("click", () => runDeliver(true));
    $("deliver-run-btn").addEventListener("click", () => runDeliver(false));

    $("deliver-add-group").addEventListener("click", () => {
      const groups = collectGroups();
      groups.push({
        id: "",
        name: `规则组 ${groups.length + 1}`,
        kind: "jav",
        action: "move",
        enabled: true,
        target_dir: "",
        keep_fanhao_only: false,
        strip_before_fanhao: false,
        children: [{ keywords: [], mark: "-U", mark_position: "after", enabled: true }],
        _expanded: true, // 新增组默认展开，方便立即填写
      });
      renderGroups(groups);
      promiseScrollToLastGroup();
      deliverMsg("已新增规则组（排在最后），记得保存", "busy");
    });

    $("deliver-add-fallback").addEventListener("click", () => {
      const groups = collectGroups();
      if (groups.some((g) => g.kind === "fallback")) {
        toast("已存在兜底组，同一时间只生效第一个");
        return;
      }
      groups.push({
        id: "",
        name: "兜底投递",
        kind: "fallback",
        action: "move",
        enabled: true,
        target_dir: "",
        keep_fanhao_only: false,
        strip_before_fanhao: false,
        children: [{ keywords: [], mark: "", mark_position: "after", enabled: true }],
        _expanded: true,
      });
      renderGroups(groups);
      promiseScrollToLastGroup();
      deliverMsg("已添加兜底组，请填写目标目录后保存", "busy");
    });

    // 监控目录的浏览按钮
    document.querySelectorAll('[data-browse="deliver-scan-dir"]').forEach((btn) => {
      btn.addEventListener("click", () => {
        browserTargetId = $("deliver-scan-dir");
        $("browser").hidden = false;
        loadBrowser($("deliver-scan-dir").value || "/");
      });
    });

    $("browser-cancel").addEventListener("click", () => {
      $("browser").hidden = true;
    });
    $("browser").addEventListener("click", (e) => {
      if (e.target.id === "browser") $("browser").hidden = true;
    });
    $("modal").addEventListener("click", (e) => {
      if (e.target.id === "modal") $("modal-cancel").click();
    });
    $("browser-ok").addEventListener("click", () => {
      if (browserTargetId) {
        if (browserTargetId.tagName === "TEXTAREA") {
          // 监听目录是多行文本框：追加一行
          const cur = browserTargetId.value.trim();
          if (!cur.split(/\n/).map((s) => s.trim()).includes(browserCurrent)) {
            browserTargetId.value = (cur ? cur + "\n" : "") + browserCurrent;
          }
        } else {
          browserTargetId.value = browserCurrent;
        }
        browserTargetId.dispatchEvent(new Event("input", { bubbles: true }));
      }
      $("browser").hidden = true;
    });

    // 快捷跳转（网盘根 / 元数据根）
    $("browser-quick").addEventListener("click", (e) => {
      const btn = e.target.closest(".browser-quick-btn");
      if (btn) loadBrowser(btn.dataset.path);
    });

    /* ---------- 存储路径表单 ---------- */
    ["cfg-mount", "cfg-meta", "cfg-meta-sub"].forEach((id) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener("input", () => {
        pathForm.dirty = true;
        pathMsg("");
      });
    });

    /* ---------- 投递页：监控目录实时校验 ---------- */
    const scanDirEl = $("deliver-scan-dir");
    if (scanDirEl) {
      scanDirEl.addEventListener("input", updateScanDirHint);
      scanDirEl.addEventListener("blur", updateScanDirHint);
    }

    document.querySelectorAll(".path-browse").forEach((btn) => {
      btn.addEventListener("click", () => {
        browserTargetId = $(btn.dataset.target);
        $("browser").hidden = false;
        const draft = collectPathForm();
        const start =
          (btn.dataset.target === "cfg-meta" ? draft.METADATA_BASE_PATH : draft.MOUNT_BASE_PATH) ||
          (state.lastStatus && state.lastStatus.mount_base_path) ||
          "/";
        loadBrowser(start);
      });
    });

    $("path-save").addEventListener("click", savePaths);
    $("path-reset").addEventListener("click", () => {
      pathForm.dirty = false;
      pathForm.loaded = false;
      pathMsg("已恢复为当前生效值", "ok");
      loadStatus();
    });

    // 元数据备份
    if ($("bk-save")) $("bk-save").addEventListener("click", saveBackupPath);
    if ($("bk-sync")) $("bk-sync").addEventListener("click", syncBackup);
    if ($("bk-prune")) $("bk-prune").addEventListener("click", pruneBackup);
    if ($("bk-refresh")) $("bk-refresh").addEventListener("click", loadBackupStatus);

    // 全局 body 级悬浮说明气泡：脱离任何祖先 overflow / z-index 裁切
    if (!helpTooltipEl) {
      helpTooltipEl = document.createElement("div");
      helpTooltipEl.id = "help-tooltip";
      helpTooltipEl.className = "help-tooltip";
      helpTooltipEl.setAttribute("role", "tooltip");
      helpTooltipEl.setAttribute("aria-hidden", "true");
      document.body.appendChild(helpTooltipEl);
      document.body.classList.add("has-help-portal");
    }

    // 委托：气泡按视口坐标定位并补偿 root zoom，避免被父容器或视口边缘裁掉
    const placeHelpTip = (dot) => {
      if (!helpTooltipEl || !dot) return;
      const text = (dot.getAttribute("data-tip") || "").trim();
      if (!text) {
        hideHelpTip();
        return;
      }
      helpTooltipEl.textContent = text;
      helpTooltipEl.style.left = "0px";
      helpTooltipEl.style.top = "0px";
      helpTooltipEl.classList.add("is-open");
      helpTooltipEl.setAttribute("aria-hidden", "false");

      const z = parseFloat(getComputedStyle(document.documentElement).zoom) || 1;
      const tipRect = helpTooltipEl.getBoundingClientRect();
      const dotRect = dot.getBoundingClientRect();
      const scale =
        helpTooltipEl.offsetWidth > 0 && tipRect.width > 0
          ? tipRect.width / helpTooltipEl.offsetWidth
          : z;

      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const pad = 10;
      const gap = 9 * scale;

      let vx = dotRect.left + dotRect.width / 2 - tipRect.width / 2;
      vx = Math.max(pad, Math.min(vx, Math.max(pad, vw - tipRect.width - pad)));

      let vy = dotRect.top - tipRect.height - gap;
      if (vy < pad) {
        vy = dotRect.bottom + gap;
      }
      if (vy + tipRect.height > vh - pad) {
        vy = Math.max(pad, vh - tipRect.height - pad);
      }

      helpTooltipEl.style.left = (vx / scale).toFixed(1) + "px";
      helpTooltipEl.style.top = (vy / scale).toFixed(1) + "px";
    };

    // 委托：圆圈问号只是「看说明」，点它不要连带切换所在 label 的开关
    document.addEventListener("click", (e) => {
      const dot = e.target.closest && e.target.closest(".help-dot");
      if (dot) {
        e.preventDefault();
        e.stopPropagation();
        if (activeHelpDot === dot && helpTooltipEl && helpTooltipEl.classList.contains("is-open")) {
          hideHelpTip();
        } else {
          activeHelpDot = dot;
          placeHelpTip(dot);
        }
        return;
      }
      if (activeHelpDot) hideHelpTip();
    });
    document.addEventListener("mouseover", (e) => {
      const dot = e.target.closest && e.target.closest(".help-dot");
      if (dot) {
        activeHelpDot = dot;
        placeHelpTip(dot);
      }
    });
    document.addEventListener("mouseout", (e) => {
      if (!activeHelpDot) return;
      const dot = e.target.closest && e.target.closest(".help-dot");
      if (dot !== activeHelpDot) return;
      if (e.relatedTarget && activeHelpDot.contains(e.relatedTarget)) return;
      if (document.activeElement === activeHelpDot) return;
      hideHelpTip();
    });
    document.addEventListener("focusin", (e) => {
      const dot = e.target.closest && e.target.closest(".help-dot");
      if (dot) {
        activeHelpDot = dot;
        placeHelpTip(dot);
      }
    });
    document.addEventListener("focusout", (e) => {
      if (!activeHelpDot) return;
      const dot = e.target.closest && e.target.closest(".help-dot");
      if (dot === activeHelpDot) hideHelpTip();
    });
    window.addEventListener(
      "scroll",
      () => {
        if (!activeHelpDot) return;
        if (!document.body.contains(activeHelpDot)) {
          hideHelpTip();
          return;
        }
        const r = activeHelpDot.getBoundingClientRect();
        if (r.bottom < 0 || r.top > window.innerHeight || r.right < 0 || r.left > window.innerWidth) {
          hideHelpTip();
          return;
        }
        placeHelpTip(activeHelpDot);
      },
      true
    );

    // 委托：点击带 data-copy 的元素即复制
    document.addEventListener("click", (e) => {
      const el = e.target.closest("[data-copy]");
      if (!el) return;
      e.stopPropagation();
      copyText(el.dataset.copy, el.classList.contains("chip") ? null : el);
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        hideHelpTip();
        if (!$("weight-modal").hidden) {
          closeTagModal();
        } else if (!$("browser").hidden) {
          $("browser").hidden = true;
        } else if (!$("modal").hidden) {
          $("modal-cancel").click();
        } else {
          closeDrawer();
        }
      }
    });

    window.addEventListener("hashchange", () => {
      switchView(location.hash.replace("#", "") || "overview");
    });

    window.addEventListener("resize", () => {
      if (window.innerWidth > 900) closeDrawer();
      if (activeHelpDot) {
        if (document.body.contains(activeHelpDot)) placeHelpTip(activeHelpDot);
        else hideHelpTip();
      }
    });

    bindLtx();
  }

  /* =====================================================================
     LTX 洗版
     ===================================================================== */
  const LTX_JUDGE_LABELS = {
    path: "只看文件名/路径",
    "path+tags": "文件名 + Emby 标签",
    "path+avdb": "文件名 + avdb 来源（推荐）",
    all: "全部三级（最严）",
  };
  const LTX_TAB_LABELS = {
    "": "全部",
    todo: "可补",
    none: "暂无资源",
    submitted: "已提交",
    failed: "提交失败",
    already: "已是 LTX",
  };

  function syncLtxStatusStrip() {
    const strip = $("ltx-status-strip");
    if (!strip) return;
    const scanText = (($("ltx-scan-msg") && $("ltx-scan-msg").textContent) || "").trim();
    const batchText = (($("ltx-batch-msg") && $("ltx-batch-msg").textContent) || "").trim();
    strip.hidden = state.ltxTab !== "task" || (!scanText && !batchText);
  }

  function ltxSetMsg(id, text, kind) {
    const el = $(id);
    if (!el) return;
    el.textContent = text || "";
    el.classList.remove("ok", "bad");
    if (kind) el.classList.add(kind);
    if (id === "ltx-scan-msg") syncLtxStatusStrip();
  }

  /* ---------------------------------------------------------------------
     多选优先级下拉组件（参考图三：标签芯片 + 复选框下拉 + 拖拽排序）
     --------------------------------------------------------------------- */
  const sectionPickers = new Set();
  let globalSectionPicker = null;
  let msGlobalListenersBound = false;

  function closeAllSectionPickers(except) {
    sectionPickers.forEach((p) => {
      if (p !== except) p.close();
    });
  }

  function ensureMsGlobalListeners() {
    if (msGlobalListenersBound) return;
    msGlobalListenersBound = true;
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".ms-picker")) closeAllSectionPickers(null);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeAllSectionPickers(null);
    });
  }

  function formatSectionCount(n) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return "";
    return Number(n).toLocaleString();
  }

  function mountSectionPicker(hostEl, options) {
    if (!hostEl) return null;
    ensureMsGlobalListeners();
    const opts = options || {};
    let values = Array.isArray(opts.values) ? opts.values.filter((x) => String(x || "").trim()) : [];
    let open = false;
    let query = "";
    let dragIdx = -1;

    hostEl.innerHTML = "";
    const root = document.createElement("div");
    root.className = "ms-picker";
    root.innerHTML = `
      <div class="ms-control" role="combobox" aria-expanded="false" tabindex="0">
        <div class="ms-chips"></div>
        <span class="ms-caret" aria-hidden="true">▾</span>
      </div>
      <div class="ms-dropdown" hidden>
        <div class="ms-drop-head">
          <input type="text" class="ms-search" placeholder="搜索板块，或回车手动添加" autocomplete="off">
          <button type="button" class="btn btn-ghost btn-xs ms-drop-refresh" title="从 avdb 刷新板块列表">↻</button>
        </div>
        <div class="ms-list" role="listbox" aria-multiselectable="true"></div>
        <div class="ms-drop-hint" hidden></div>
      </div>`;
    hostEl.appendChild(root);

    const controlEl = root.querySelector(".ms-control");
    const chipsEl = root.querySelector(".ms-chips");
    const dropEl = root.querySelector(".ms-dropdown");
    const searchEl = root.querySelector(".ms-search");
    const refreshBtn = root.querySelector(".ms-drop-refresh");
    const listEl = root.querySelector(".ms-list");
    const hintEl = root.querySelector(".ms-drop-hint");

    function emitChange() {
      if (typeof opts.onChange === "function") opts.onChange(values.slice());
    }

    function renderChips() {
      chipsEl.innerHTML = "";
      if (!values.length) {
        const ph = document.createElement("span");
        ph.className = "ms-placeholder";
        ph.textContent = opts.placeholder || "点击选择资源板块（留空不限）";
        chipsEl.appendChild(ph);
        return;
      }
      values.forEach((name, idx) => {
        const chip = document.createElement("span");
        chip.className = "ms-chip";
        chip.draggable = true;
        chip.dataset.idx = String(idx);
        chip.title = `优先级 #${idx + 1}：拖动可调整顺序`;
        chip.innerHTML =
          `<span class="ms-chip-ord">${idx + 1}</span>` +
          `<span class="ms-chip-label">${escapeHtml(name)}</span>` +
          `<button type="button" class="ms-chip-del" aria-label="移除 ${escapeHtml(name)}">×</button>`;
        chip.querySelector(".ms-chip-del").addEventListener("click", (e) => {
          e.stopPropagation();
          values.splice(idx, 1);
          emitChange();
          renderAll();
        });
        chip.addEventListener("dragstart", (e) => {
          dragIdx = idx;
          chip.classList.add("is-dragging");
          if (e.dataTransfer) {
            e.dataTransfer.effectAllowed = "move";
            e.dataTransfer.setData("text/plain", String(idx));
          }
        });
        chip.addEventListener("dragover", (e) => {
          if (dragIdx < 0 || dragIdx === idx) return;
          e.preventDefault();
          chip.classList.add("is-dragover");
        });
        chip.addEventListener("dragleave", () => {
          chip.classList.remove("is-dragover");
        });
        chip.addEventListener("drop", (e) => {
          e.preventDefault();
          e.stopPropagation();
          chip.classList.remove("is-dragover");
          if (dragIdx < 0 || dragIdx === idx) return;
          const [moved] = values.splice(dragIdx, 1);
          values.splice(idx, 0, moved);
          dragIdx = -1;
          emitChange();
          renderAll();
        });
        chip.addEventListener("dragend", () => {
          dragIdx = -1;
          chipsEl.querySelectorAll(".ms-chip").forEach((el) => {
            el.classList.remove("is-dragging", "is-dragover");
          });
        });
        chipsEl.appendChild(chip);
      });
    }

    function mergedChoices() {
      const raw = typeof opts.getChoices === "function" ? (opts.getChoices() || []) : [];
      const seen = new Set();
      const out = [];
      raw.forEach((it) => {
        const name = String((it && it.name) || it || "").trim();
        if (!name) return;
        const low = name.toLowerCase();
        if (seen.has(low)) return;
        seen.add(low);
        out.push({ name, count: it && typeof it === "object" ? it.count : null });
      });
      // 已选但不在远端列表中的项也保留出来，方便取消勾选
      values.forEach((v) => {
        const name = String(v || "").trim();
        if (!name) return;
        const low = name.toLowerCase();
        if (seen.has(low)) return;
        seen.add(low);
        out.push({ name, count: null });
      });
      return out;
    }

    function renderList() {
      const needle = query.trim().toLowerCase();
      const all = mergedChoices();
      const filtered = needle
        ? all.filter((it) => it.name.toLowerCase().includes(needle))
        : all;
      const selectedLow = new Set(values.map((v) => v.toLowerCase()));

      listEl.innerHTML = "";
      filtered.forEach((it) => {
        const checked = selectedLow.has(it.name.toLowerCase());
        const row = document.createElement("label");
        row.className = "ms-opt" + (checked ? " is-checked" : "");
        const cntText = formatSectionCount(it.count);
        row.innerHTML =
          `<input type="checkbox" class="ms-opt-cb"${checked ? " checked" : ""}>` +
          `<span class="ms-opt-box" aria-hidden="true"></span>` +
          `<span class="ms-opt-name">${escapeHtml(it.name)}</span>` +
          (cntText ? `<span class="ms-opt-count">${escapeHtml(cntText)}</span>` : "");
        row.querySelector(".ms-opt-cb").addEventListener("change", (e) => {
          const on = e.target.checked;
          const idx = values.findIndex((v) => v.toLowerCase() === it.name.toLowerCase());
          if (on && idx < 0) values.push(it.name);
          if (!on && idx >= 0) values.splice(idx, 1);
          emitChange();
          renderAll();
        });
        listEl.appendChild(row);
      });

      const err = typeof opts.getError === "function" ? (opts.getError() || "") : "";
      if (err) {
        hintEl.hidden = false;
        hintEl.className = "ms-drop-hint bad";
        hintEl.textContent = `${err}（仍可在上方输入板块名按回车添加）`;
      } else if (!filtered.length) {
        hintEl.hidden = false;
        hintEl.className = "ms-drop-hint";
        hintEl.textContent = needle
          ? `未匹配到「${query.trim()}」，按回车可手动添加`
          : "暂无板块数据，点右上角 ↻ 从 avdb 读取，或回车手动添加";
      } else {
        hintEl.hidden = true;
        hintEl.textContent = "";
      }
    }

    function renderAll() {
      renderChips();
      renderList();
    }

    function setOpen(next) {
      open = !!next;
      if (open) closeAllSectionPickers(apiObj);
      root.classList.toggle("is-open", open);
      const cardEl = root.closest(".card");
      if (cardEl) cardEl.classList.toggle("has-open-picker", open);
      const libCard = root.closest(".ltx-lib");
      if (libCard) libCard.classList.toggle("has-open-picker", open);
      controlEl.setAttribute("aria-expanded", open ? "true" : "false");
      dropEl.hidden = !open;
      if (open) {
        const scroller = root.closest(".content");
        const bounds = scroller
          ? scroller.getBoundingClientRect()
          : { top: 0, bottom: window.innerHeight || document.documentElement.clientHeight };
        const rect = controlEl.getBoundingClientRect();
        const spaceBelow = bounds.bottom - rect.bottom;
        const spaceAbove = rect.top - bounds.top;
        root.classList.toggle("drop-up", spaceBelow < 260 && spaceAbove > spaceBelow);
        renderList();
        searchEl.focus();
      } else {
        root.classList.remove("drop-up");
      }
    }

    controlEl.addEventListener("click", (e) => {
      if (e.target.closest(".ms-chip-del")) return;
      setOpen(!open);
    });
    controlEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        setOpen(!open);
      }
    });
    searchEl.addEventListener("input", () => {
      query = searchEl.value;
      renderList();
    });
    searchEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        const name = searchEl.value.trim();
        if (!name) return;
        const exists = values.some((v) => v.toLowerCase() === name.toLowerCase());
        if (!exists) {
          values.push(name);
          emitChange();
        }
        searchEl.value = "";
        query = "";
        renderAll();
      }
    });
    refreshBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      if (typeof opts.onRefresh !== "function") return;
      refreshBtn.disabled = true;
      await opts.onRefresh();
      refreshBtn.disabled = false;
      renderList();
    });

    const apiObj = {
      root,
      close() {
        if (open) setOpen(false);
      },
      getValues() {
        return values.slice();
      },
      setValues(next) {
        values = Array.isArray(next)
          ? next.map((x) => String(x || "").trim()).filter(Boolean)
          : [];
        renderAll();
      },
      refreshView() {
        renderAll();
      },
      destroy() {
        sectionPickers.delete(apiObj);
      },
    };

    sectionPickers.add(apiObj);
    renderAll();
    return apiObj;
  }

  function refreshAllSectionPickers() {
    sectionPickers.forEach((p) => p.refreshView());
  }

  function ensureGlobalSectionPicker() {
    const host = $("ltx-sections-picker");
    if (!host) return null;
    if (globalSectionPicker && host.contains(globalSectionPicker.root)) return globalSectionPicker;
    if (globalSectionPicker) globalSectionPicker.destroy();
    globalSectionPicker = mountSectionPicker(host, {
      values: state.ltxSelectedSections,
      placeholder: "点击选择资源板块（顺序即优先级，留空不限板块）",
      getChoices: () => state.ltxSections,
      getError: () => state.ltxSectionsError,
      onRefresh: () => loadLtxSections({ useFormCreds: true, silent: false }),
      onChange: (next) => {
        state.ltxSelectedSections = next;
      },
    });
    return globalSectionPicker;
  }

  async function loadLtxSections(options) {
    const { useFormCreds = false, silent = false } = options || {};
    if (!silent) ltxSetMsg("ltx-sections-msg", "读取板块中…");
    try {
      let res;
      if (useFormCreds && $("ltx-avdb-base")) {
        res = await apiPost("/api/ltx/sections", {
          AVDB_BASE: $("ltx-avdb-base").value.trim(),
          AVDB_TOKEN: $("ltx-avdb-token").value.trim(),
          AVDB_USER: $("ltx-avdb-user").value.trim(),
          AVDB_PASS: $("ltx-avdb-pass").value,
        });
      } else {
        res = await api("/api/ltx/sections");
      }
      if (!res || !res.ok) {
        const err = (res && res.error) || "读取板块失败";
        state.ltxSectionsError = err;
        if (!silent) ltxSetMsg("ltx-sections-msg", err, "bad");
        refreshAllSectionPickers();
        return [];
      }
      state.ltxSections = Array.isArray(res.sections) ? res.sections : [];
      state.ltxSectionsLoaded = true;
      state.ltxSectionsError = "";
      if (!silent) {
        ltxSetMsg("ltx-sections-msg", `已读取 ${state.ltxSections.length} 个板块`, "ok");
      }
      refreshAllSectionPickers();
      return state.ltxSections;
    } catch (e) {
      state.ltxSectionsError = "读取板块失败: " + e.message;
      if (!silent) ltxSetMsg("ltx-sections-msg", state.ltxSectionsError, "bad");
      refreshAllSectionPickers();
      return [];
    }
  }

  async function loadLtxConfig() {
    try {
      const cfgRes = await api("/api/ltx/config");
      if (cfgRes && cfgRes.config) {
        state.ltxCfg = cfgRes.config;
        state.ltxDefaults = cfgRes.defaults || {};
        fillLtxConfig(cfgRes.config, {
          cookieInfo: cfgRes.ltxlib_cookie_info,
          cd2Source: cfgRes.ltxlib_cd2_source,
          proxySource: cfgRes.ltxlib_proxy_source,
        });
        state.ltxLibs = (cfgRes.config.LIBRARIES || []).map((x) => ({
          ...x,
          sections: Array.isArray(x.sections)
            ? x.sections.slice()
            : x.section
              ? [x.section]
              : [],
        }));
        renderLtxLibs();
        syncLtxLibFilter();
        updateLtxNavDot(cfgRes.config);
        if (cfgRes.config.AVDB_BASE) {
          // 异步静默拉取 avdb 板块，不阻塞页面首屏渲染
          loadLtxSections({ silent: true });
        }
      }
      if (cfgRes && cfgRes.refresh_job && cfgRes.refresh_job.running) {
        pollEmbyRefresh();
      } else {
        renderLtxRefreshStatus(cfgRes && cfgRes.refresh);
      }
      return cfgRes;
    } catch (e) {
      ltxSetMsg("ltx-msg", "加载失败: " + e.message, "bad");
      return null;
    }
  }

  async function loadLtx() {
    try {
      await loadLtxConfig();
      await refreshLtxItems(1);
      // 若有任务在跑，接上轮询并切换为停止按钮
      const st = await api("/api/ltx/state");
      const job = (st && st.job) || {};
      if (job.running || (st && st.scan_running)) {
        syncLtxScanBtn(true, !!job.stopping, job.library_id || "");
        startLtxPoll();
      } else {
        syncLtxScanBtn(false, false, "");
      }
    } catch (e) {
      ltxSetMsg("ltx-msg", "加载失败: " + e.message, "bad");
    }
  }

  function renderLtxRefreshStatus(info) {
    const el = $("ltx-refresh-msg");
    if (!el) return;
    if (!info || !info.at) {
      ltxSetMsg("ltx-refresh-msg", "尚未刷新", "");
      return;
    }
    const when = new Date(info.at * 1000).toLocaleString();
    if (info.ok === false) {
      ltxSetMsg("ltx-refresh-msg", `上次刷新失败（${when}）：${info.error || ""}`, "bad");
    } else {
      ltxSetMsg(
        "ltx-refresh-msg",
        `上次刷新：${when} · 同步 ${info.items || 0} 部 · 更新海报 ${info.covers_updated || 0} 张 · 移除 ${info.removed || 0}`,
        "ok"
      );
    }
  }

  function renderLtxlibCookieBadge(info, cd2Source, proxySource) {
    const badge = $("ltx-ltxlib-cookie-badge");
    if (badge) {
      const st = (info && info.status) || "missing";
      const cls =
        st === "ok"
          ? "ok"
          : st === "expiring" || st === "unknown"
            ? "warn"
            : st === "expired"
              ? "bad"
              : "";
      badge.className = "ltx-badge" + (cls ? " " + cls : "");
      badge.textContent = (info && info.summary) || "未配置 Cookie";
      badge.title = info && info.expires_text ? `到期时间：${info.expires_text}` : "";
    }
    const hint = $("ltx-ltxlib-cd2-hint");
    if (hint) {
      const parts = [];
      if (cd2Source) parts.push(`CD2：${cd2Source}`);
      if (proxySource) parts.push(`代理：${proxySource}`);
      hint.textContent = parts.join(" · ");
    }
  }

  function fillLtxConfig(cfg, extra) {
    if (!cfg) return;
    const set = (id, v) => {
      const el = $(id);
      if (el) el.value = v == null ? "" : v;
    };
    set("ltx-emby-base", cfg.EMBY_BASE);
    set("ltx-emby-key", cfg.EMBY_KEY);
    set("ltx-emby-refresh-cron", cfg.EMBY_REFRESH_CRON);
    updateCronHuman($("ltx-emby-refresh-cron"), $("ltx-emby-cron-human"));
    set("ltx-avdb-base", cfg.AVDB_BASE);
    set("ltx-avdb-token", cfg.AVDB_TOKEN);
    set("ltx-avdb-user", cfg.AVDB_USER);
    set("ltx-avdb-pass", cfg.AVDB_PASS);
    set("ltx-avdb-downloader", cfg.AVDB_DOWNLOADER);
    set("ltx-avdb-save-path", cfg.AVDB_SAVE_PATH);
    set("ltx-mark-keywords", (cfg.MARK_KEYWORDS || []).join(", "));
    state.ltxSelectedSections = Array.isArray(cfg.SECTIONS) ? cfg.SECTIONS.slice() : [];
    const picker = ensureGlobalSectionPicker();
    if (picker) picker.setValues(state.ltxSelectedSections);
    set("ltx-max-per-run", cfg.MAX_PER_RUN);
    set("ltx-avdb-extract-min-gb", cfg.AVDB_EXTRACT_MIN_SIZE_GB > 0 ? cfg.AVDB_EXTRACT_MIN_SIZE_GB : "");
    if ($("ltx-dry-run")) $("ltx-dry-run").checked = cfg.DRY_RUN !== false;
    if ($("ltx-avdb-auto-extract")) $("ltx-avdb-auto-extract").checked = !!cfg.AVDB_AUTO_EXTRACT;

    if ($("ltx-ltxlib-enabled")) $("ltx-ltxlib-enabled").checked = !!cfg.LTXLIB_FALLBACK_ENABLED;
    set("ltx-ltxlib-base", cfg.LTXLIB_BASE);
    set("ltx-ltxlib-proxy", cfg.LTXLIB_PROXY);
    set("ltx-ltxlib-cookie", cfg.LTXLIB_COOKIE);
    set("ltx-ltxlib-cd2-dir", cfg.LTXLIB_CD2_OFFLINE_DIR);
    set("ltx-ltxlib-gap", cfg.LTXLIB_GAP != null ? cfg.LTXLIB_GAP : 1);
    set("ltx-ltxlib-cd2-base", cfg.LTXLIB_CD2_BASE);
    set("ltx-ltxlib-cd2-user", cfg.LTXLIB_CD2_USER);
    set("ltx-ltxlib-cd2-pass", cfg.LTXLIB_CD2_PASS);
    set("ltx-ltxlib-cd2-token", cfg.LTXLIB_CD2_TOKEN);
    if (extra) renderLtxlibCookieBadge(extra.cookieInfo, extra.cd2Source, extra.proxySource);
  }

  function collectLtxConnectionConfig() {
    const picker = ensureGlobalSectionPicker();
    const sections = picker ? picker.getValues() : (state.ltxSelectedSections || []).slice();
    const val = (id) => ($(id) ? $(id).value.trim() : "");
    const rawVal = (id) => ($(id) ? $(id).value : "");
    return {
      EMBY_BASE: val("ltx-emby-base"),
      EMBY_KEY: val("ltx-emby-key"),
      EMBY_REFRESH_CRON: val("ltx-emby-refresh-cron"),
      AVDB_BASE: val("ltx-avdb-base"),
      AVDB_TOKEN: val("ltx-avdb-token"),
      AVDB_USER: val("ltx-avdb-user"),
      AVDB_PASS: rawVal("ltx-avdb-pass"),
      AVDB_DOWNLOADER: val("ltx-avdb-downloader"),
      AVDB_SAVE_PATH: val("ltx-avdb-save-path"),
      MARK_KEYWORDS: rawVal("ltx-mark-keywords"),
      SECTIONS: sections,
      MAX_PER_RUN: val("ltx-max-per-run"),
      AVDB_EXTRACT_MIN_SIZE_GB: val("ltx-avdb-extract-min-gb") || "0",
      DRY_RUN: $("ltx-dry-run") ? $("ltx-dry-run").checked : true,
      AVDB_AUTO_EXTRACT: $("ltx-avdb-auto-extract") ? $("ltx-avdb-auto-extract").checked : false,
      LTXLIB_FALLBACK_ENABLED: $("ltx-ltxlib-enabled") ? $("ltx-ltxlib-enabled").checked : false,
      LTXLIB_BASE: val("ltx-ltxlib-base"),
      LTXLIB_PROXY: val("ltx-ltxlib-proxy"),
      LTXLIB_COOKIE: rawVal("ltx-ltxlib-cookie").trim(),
      LTXLIB_CD2_OFFLINE_DIR: val("ltx-ltxlib-cd2-dir"),
      LTXLIB_GAP: val("ltx-ltxlib-gap"),
      LTXLIB_CD2_BASE: val("ltx-ltxlib-cd2-base"),
      LTXLIB_CD2_USER: val("ltx-ltxlib-cd2-user"),
      LTXLIB_CD2_PASS: rawVal("ltx-ltxlib-cd2-pass"),
      LTXLIB_CD2_TOKEN: val("ltx-ltxlib-cd2-token"),
    };
  }

  async function saveLtx() {
    ltxSetMsg("ltx-msg", "保存中…");
    try {
      const res = await apiPost("/api/ltx/config", collectLtxConnectionConfig());
      if (!res.ok) {
        ltxSetMsg("ltx-msg", res.error || "保存失败", "bad");
        return;
      }
      state.ltxCfg = res.config;
      state.ltxLibs = (res.config.LIBRARIES || []).map((x) => ({
        ...x,
        sections: Array.isArray(x.sections)
          ? x.sections.slice()
          : x.section
            ? [x.section]
            : [],
      }));
      fillLtxConfig(res.config, {
        cookieInfo: res.ltxlib_cookie_info,
        cd2Source: res.ltxlib_cd2_source,
        proxySource: res.ltxlib_proxy_source,
      });
      renderLtxLibs();
      syncLtxLibFilter();
      updateLtxNavDot(res.config);
      ltxSetMsg("ltx-msg", "已保存", "ok");
      toast("连接设置已保存");
    } catch (e) {
      ltxSetMsg("ltx-msg", "保存失败: " + e.message, "bad");
    }
  }

  function updateLtxNavDot(cfg) {
    const dot = $("nav-ltx-dot");
    if (!dot) return;
    const anyLib = (cfg.LIBRARIES || []).some((l) => l.enabled && (l.cron_none || "").trim());
    dot.style.display = anyLib ? "" : "none";
  }

  async function ltxSelftest() {
    ltxSetMsg("ltx-msg", "自检中…");
    const box = $("ltx-test-box");
    box.hidden = false;
    box.innerHTML = '<div class="empty-hint">正在连接 Emby 与 avdb…</div>';
    try {
      const res = await apiPost("/api/ltx/selftest", collectLtxConnectionConfig());
      const r = (res && res.result) || {};
      const emby = r.emby || {};
      const avdb = r.avdb || {};
      const rows = [];
      if (emby.ok) {
        const libs = emby.libraries || [];
        rows.push(
          `<div class="ltx-test-row ok"><strong>Emby</strong> 连接正常，发现 <b>${libs.length}</b> 个媒体库：` +
            libs.map((l) => `${escapeHtml(l.name)}${l.type ? `<span class="ltx-dim">(${escapeHtml(l.type)})</span>` : ""}`).join("、") +
            "</div>"
        );
      } else {
        rows.push(`<div class="ltx-test-row bad"><strong>Emby</strong> ${escapeHtml(emby.error || "连接失败")}</div>`);
      }
      if (avdb.ok) {
        const sample = avdb.sample || {};
        const modeNote = avdb.auth_mode === "api_key"
          ? (avdb.manual_target_ready
              ? "访问令牌模式 · 已配下载器"
              : "访问令牌模式 · 未填下载器/路径")
          : (avdb.token_source || "");
        rows.push(
          `<div class="ltx-test-row ok"><strong>avdb</strong> 连接正常（${escapeHtml(modeNote)}），` +
            `用 <code>ABP-123</code> 试搜返回 <b>${sample.count || 0}</b> 条` +
            (sample.keys && sample.keys.length
              ? `<br><span class="ltx-dim">响应字段：${escapeHtml(sample.keys.join(", "))}</span>`
              : "") +
            "</div>"
        );
        // 仅 JWT 模式自动拉取板块列表（纯访问令牌模式该接口返回 401）
        if (avdb.auth_mode !== "api_key") {
          loadLtxSections({ useFormCreds: true, silent: false });
        }
      } else {
        rows.push(`<div class="ltx-test-row bad"><strong>avdb</strong> ${escapeHtml(avdb.error || "连接失败")}</div>`);
      }
      const ltxlib = r.ltxlib || {};
      let ltxlibOk = true;
      if (!ltxlib.skipped && (ltxlib.session || ltxlib.site || ltxlib.cd2)) {
        ltxlibOk = !!ltxlib.ok;
        const ck = ltxlib.cookie || {};
        const px = ltxlib.proxy || {};
        const ss = ltxlib.session || {};
        const st = ltxlib.site || {};
        const cd = ltxlib.cd2 || {};
        const parts = [];
        parts.push(escapeHtml(ck.summary || "未配置 Cookie"));
        if (px.source) {
          parts.push(`代理：${escapeHtml(px.source)}${px.url ? ` (${escapeHtml(px.url)})` : ""}`);
        }
        parts.push(
          ss.ok
            ? "加密会话正常"
            : `加密会话异常：${escapeHtml(ss.error || "握手失败")}`
        );
        parts.push(
          st.ok
            ? `LTXLib 试探${st.found ? `命中 SNIS-614${st.size_label ? " (" + escapeHtml(st.size_label) + ")" : ""}` : "连通（未命中已确认测试番号）"}`
            : `LTXLib 异常：${escapeHtml(st.error || "查询失败")}`
        );
        parts.push(
          cd.ok
            ? `CD2 正常（${escapeHtml(cd.source || "")} · ${escapeHtml(cd.offline_dir || "")}）`
            : `CD2 异常：${escapeHtml(cd.error || "未配置")}`
        );
        rows.push(
          `<div class="ltx-test-row ${ltxlibOk ? "ok" : "bad"}"><strong>LTXLib 兜底</strong> ${parts.join(" · ")}</div>`
        );
        if (ck.status) renderLtxlibCookieBadge(ck, cd.source || "", px.source || "");
      }
      box.innerHTML = rows.join("");
      ltxSetMsg("ltx-msg", "自检完成", emby.ok && avdb.ok && ltxlibOk ? "ok" : "bad");
    } catch (e) {
      box.innerHTML = `<div class="ltx-test-row bad">自检失败: ${escapeHtml(e.message)}</div>`;
      ltxSetMsg("ltx-msg", "自检失败", "bad");
    }
  }

  async function fetchLtxLibs() {
    ltxSetMsg("ltx-lib-msg", "读取中…");
    try {
      const res = await api("/api/ltx/libraries");
      if (!res.ok) {
        ltxSetMsg("ltx-lib-msg", res.error || "读取失败", "bad");
        return;
      }
      const existing = new Map((state.ltxLibs || []).map((l) => [l.id, l]));
      const merged = [];
      (res.libraries || []).forEach((lib) => {
        const old = existing.get(lib.id);
        if (old) {
          merged.push({ ...old, name: lib.name });
        } else {
          merged.push({
            id: lib.id,
            name: lib.name,
            enabled: true,
            judge: "path+avdb",
            sections: [],
            max_per_run: 0,
            cron_none: "",
            ltxlib_fallback: true,
          });
        }
      });
      state.ltxLibs = merged;
      renderLtxLibs();
      ltxSetMsg("ltx-lib-msg", `读取到 ${merged.length} 个媒体库`, "ok");
    } catch (e) {
      ltxSetMsg("ltx-lib-msg", "读取失败: " + e.message, "bad");
    }
  }

  // 服务端把 sites 存成数组，输入框需要字符串；两处都要兼容，避免 .join 报错
  function ltxSitesText(v) {
    if (Array.isArray(v)) return v.join(", ");
    if (typeof v === "string") return v;
    return "";
  }

  /** 纯前端把 5 段 cron 表达式转成简短中文说明（不改变保存格式） */
  function describeCron(expr) {
    const raw = String(expr || "").trim();
    if (!raw) return "未启用定时";
    const parts = raw.split(/\s+/);
    if (parts.length !== 5) return "需 5 段：分 时 日 月 周";
    const [min, hour, dom, mon, dow] = parts;
    const pad = (v) => String(v).padStart(2, "0");
    const wkMap = { "0": "周日", "1": "周一", "2": "周二", "3": "周三", "4": "周四", "5": "周五", "6": "周六", "7": "周日" };
    if (/^\*\/(\d+)$/.test(min) && hour === "*" && dom === "*" && mon === "*" && dow === "*") {
      return `每 ${RegExp.$1} 分钟`;
    }
    if (/^\d+$/.test(min) && /^\*\/(\d+)$/.test(hour) && dom === "*" && mon === "*" && dow === "*") {
      return `每 ${RegExp.$1} 小时（:${pad(min)}）`;
    }
    if (/^\d+$/.test(min) && /^\d+$/.test(hour) && dom === "*" && mon === "*" && dow === "*") {
      return `每天 ${pad(hour)}:${pad(min)}`;
    }
    if (/^\d+$/.test(min) && /^\d+$/.test(hour) && dom === "*" && mon === "*" && wkMap[dow]) {
      return `每${wkMap[dow]} ${pad(hour)}:${pad(min)}`;
    }
    if (/^\d+$/.test(min) && /^\d+$/.test(hour) && /^\d+$/.test(dom) && mon === "*" && dow === "*") {
      return `每月 ${dom} 日 ${pad(hour)}:${pad(min)}`;
    }
    return `计划：${raw}`;
  }

  function updateCronHuman(input, el) {
    if (!el || !input) return;
    const txt = describeCron(input.value);
    el.textContent = txt;
    el.classList.toggle("is-active", !!String(input.value || "").trim() && txt !== "需 5 段：分 时 日 月 周");
  }

  function renderLtxLibs() {
    const box = $("ltx-lib-list");
    if (!box) return;
    // 清理旧的媒体库 picker 实例，避免集合无限增长
    Array.from(sectionPickers).forEach((p) => {
      if (p !== globalSectionPicker) p.destroy();
    });
    const libs = state.ltxLibs || [];
    if (!libs.length) {
      box.innerHTML = '<div class="empty-hint">还没有媒体库。点右上角「从 Emby 读取媒体库」。</div>';
      return;
    }
    box.innerHTML = "";
    libs.forEach((lib, idx) => {
      const row = document.createElement("div");
      row.className = "ltx-lib";
      const opts = Object.keys(LTX_JUDGE_LABELS)
        .map((k) => `<option value="${k}"${(lib.judge || "path+avdb") === k ? " selected" : ""}>${LTX_JUDGE_LABELS[k]}</option>`)
        .join("");
      const initSecs = Array.isArray(lib.sections)
        ? lib.sections.slice()
        : lib.section
          ? [lib.section]
          : [];
      lib.sections = initSecs;
      row.innerHTML = `
        <div class="ltx-lib-head">
          <label class="switch-item ltx-lib-on">
            <input type="checkbox" class="l-enabled switch"${lib.enabled ? " checked" : ""}>
            <span>启用</span>
          </label>
          <strong class="ltx-lib-name">${escapeHtml(lib.name || lib.id)}</strong>
          <span class="ltx-dim ltx-lib-id">${escapeHtml(lib.id)}</span>
          <span class="ltx-lib-ops">
            <label class="switch-item ltx-lib-fallback">
              <input type="checkbox" class="l-ltxlib-fallback switch"${lib.ltxlib_fallback === false ? "" : " checked"}>
              <span>LTXLib 兜底</span>
            </label>
            <button type="button" class="btn btn-ghost btn-sm l-scan" data-lib-id="${escapeHtml(lib.id)}">🔍 扫描此库</button>
            <button type="button" class="btn btn-subtle btn-sm l-del">移除</button>
          </span>
        </div>
        <div class="ltx-lib-grid">
          <label class="field"><span>判据</span><select class="l-judge ctl">${opts}</select></label>
          <label class="field"><span>单次上限</span><input type="text" class="l-max ctl" value="${lib.max_per_run || ""}" placeholder="0 = 用全局值"></label>
          <label class="field">
            <span>暂无资源扫描（cron）
              <span class="help-dot" tabindex="0" role="note" aria-label="暂无资源扫描 cron 说明"
                    data-tip="cron 5 段（分 时 日 月 周），留空 = 关闭。到点后对该媒体库「暂无资源」标签下的影片执行一次扫描，更新是否有 LTX 资源（不自动下载）。例：0 3 * * * 每天 03:00、0 */6 * * * 每 6 小时。">?</span>
            </span>
            <input type="text" class="l-cron-none" value="${escapeHtml(lib.cron_none || "")}" placeholder="0 3 * * *">
            <small class="field-hint ltx-cron-human ltx-cron-hint l-cron-none-human"></small>
          </label>
          <div class="field span-2 field-span-2"><span>资源板块与优先级（留空 = 继承全局）</span><div class="l-sections-host"></div></div>
        </div>`;
      const noneIn = row.querySelector(".l-cron-none");
      const noneHint = row.querySelector(".l-cron-none-human");
      updateCronHuman(noneIn, noneHint);
      noneIn.addEventListener("input", () => updateCronHuman(noneIn, noneHint));
      mountSectionPicker(row.querySelector(".l-sections-host"), {
        values: initSecs,
        placeholder: "留空 = 继承全局板块优先级",
        getChoices: () => state.ltxSections,
        getError: () => state.ltxSectionsError,
        onRefresh: () => loadLtxSections({ useFormCreds: false, silent: true }),
        onChange: (next) => {
          lib.sections = next;
        },
      });
      row.querySelector(".l-del").addEventListener("click", () => {
        state.ltxLibs.splice(idx, 1);
        renderLtxLibs();
      });
      row.querySelector(".l-scan").addEventListener("click", () => {
        if (state.ltxScanning && state.ltxActiveLibId === lib.id) stopLtxScan();
        else startLtxScan(lib.id);
      });
      box.appendChild(row);
    });
    syncLtxScanBtn(state.ltxScanning, state.ltxStopping, state.ltxActiveLibId);
  }

  function collectLtxLibs() {
    const box = $("ltx-lib-list");
    if (!box) return state.ltxLibs || [];
    const out = [];
    box.querySelectorAll(".ltx-lib").forEach((row, idx) => {
      const base = (state.ltxLibs || [])[idx] || {};
      const secs = Array.isArray(base.sections) ? base.sections.slice() : [];
      out.push({
        id: base.id,
        name: base.name,
        enabled: row.querySelector(".l-enabled").checked,
        judge: row.querySelector(".l-judge").value,
        sections: secs,
        max_per_run: row.querySelector(".l-max").value.trim(),
        cron_none: row.querySelector(".l-cron-none").value.trim(),
        ltxlib_fallback: row.querySelector(".l-ltxlib-fallback")
          ? row.querySelector(".l-ltxlib-fallback").checked
          : true,
      });
    });
    return out;
  }

  async function saveLtxLibs() {
    ltxSetMsg("ltx-lib-msg", "保存中…");
    try {
      const res = await apiPost("/api/ltx/config", { LIBRARIES: collectLtxLibs() });
      if (!res.ok) {
        ltxSetMsg("ltx-lib-msg", res.error || "保存失败", "bad");
        return;
      }
      state.ltxCfg = res.config;
      state.ltxLibs = (res.config.LIBRARIES || []).map((x) => ({ ...x }));
      renderLtxLibs();
      syncLtxLibFilter();
      updateLtxNavDot(res.config);
      ltxSetMsg("ltx-lib-msg", "策略已保存", "ok");
      toast("媒体库策略已保存");
    } catch (e) {
      ltxSetMsg("ltx-lib-msg", "保存失败: " + e.message, "bad");
    }
  }

  function syncLtxScanBtn(running, stopping, activeLibId) {
    state.ltxScanning = !!running;
    state.ltxStopping = !!(running && stopping);
    state.ltxActiveLibId = running ? (activeLibId || "") : "";

    const btn = $("ltx-scan-btn");
    if (btn) {
      if (state.ltxScanning) {
        btn.classList.remove("btn-ghost");
        btn.classList.add("btn-danger");
        btn.disabled = state.ltxStopping;
        btn.textContent = state.ltxStopping ? "⏹ 停止中…" : "⏹ 停止扫描";
        btn.title = state.ltxStopping ? "正在停止当前扫描任务" : "点击停止当前 LTX 扫描任务";
      } else {
        btn.classList.remove("btn-danger");
        btn.classList.add("btn-ghost");
        btn.disabled = false;
        btn.textContent = "🔍 扫描";
        btn.title = "扫描当前选中标签下的影片是否有 LTX 资源";
      }
    }

    document.querySelectorAll("#ltx-lib-list .l-scan").forEach((b) => {
      const id = b.dataset.libId || "";
      if (state.ltxScanning && id && id === state.ltxActiveLibId) {
        b.classList.remove("btn-ghost");
        b.classList.add("btn-danger");
        b.disabled = state.ltxStopping;
        b.textContent = state.ltxStopping ? "⏹ 停止中…" : "⏹ 停止";
      } else if (state.ltxScanning) {
        b.classList.remove("btn-danger");
        b.classList.add("btn-ghost");
        b.disabled = true;
        b.textContent = "🔍 扫描此库";
      } else {
        b.classList.remove("btn-danger");
        b.classList.add("btn-ghost");
        b.disabled = false;
        b.textContent = "🔍 扫描此库";
      }
    });
  }

  async function stopLtxScan() {
    syncLtxScanBtn(true, true, state.ltxActiveLibId);
    ltxSetMsg("ltx-scan-msg", "正在停止扫描…");
    try {
      const res = await apiPost("/api/ltx/scan/stop", {});
      if (res && res.running === false) {
        syncLtxScanBtn(false, false, "");
        ltxSetMsg("ltx-scan-msg", res.message || "扫描已停止");
        await refreshLtxItems();
        return;
      }
      startLtxPoll();
    } catch (e) {
      syncLtxScanBtn(true, false, state.ltxActiveLibId);
      ltxSetMsg("ltx-scan-msg", "停止失败: " + e.message, "bad");
    }
  }

  async function startLtxScan(libId) {
    ltxSetMsg("ltx-scan-msg", "启动扫描…");
    try {
      const payload = { library_id: libId };
      const res = await apiPost("/api/ltx/scan", payload);
      if (!res.ok) {
        ltxSetMsg("ltx-scan-msg", res.error || "启动失败", "bad");
        return;
      }
      syncLtxScanBtn(true, false, libId || "");
      ltxSetMsg("ltx-scan-msg", "扫描中…");
      beginProgressWatch("ltx");
      startLtxPoll();
    } catch (e) {
      ltxSetMsg("ltx-scan-msg", "启动失败: " + e.message, "bad");
    }
  }

  async function scanSelectedLtx() {
    const only = state.ltxOnly || "";
    const tabLabel = LTX_TAB_LABELS[only] || "全部";
    ltxSetMsg("ltx-scan-msg", `启动「${tabLabel}」扫描…`);
    try {
      const res = await apiPost("/api/ltx/scan_all", {
        only,
        library_id: state.ltxLibId || "",
      });
      if (!res.ok) {
        ltxSetMsg("ltx-scan-msg", res.error || "启动失败", "bad");
        return;
      }
      syncLtxScanBtn(true, false, state.ltxLibId || "");
      ltxSetMsg("ltx-scan-msg", `「${tabLabel}」扫描中…`);
      beginProgressWatch("ltx");
      startLtxPoll();
    } catch (e) {
      ltxSetMsg("ltx-scan-msg", "启动失败: " + e.message, "bad");
    }
  }

  async function triggerEmbyRefresh() {
    const btn = $("ltx-refresh-emby-btn");
    if (btn) btn.disabled = true;
    ltxSetMsg("ltx-refresh-msg", "正在启动 Emby 刷新…", "");
    try {
      const res = await apiPost("/api/ltx/refresh_emby", {});
      if (!res.ok) {
        ltxSetMsg("ltx-refresh-msg", res.error || "刷新失败", "bad");
        if (btn) btn.disabled = false;
        return;
      }
      ltxSetMsg("ltx-refresh-msg", "Emby 同步中…", "");
      pollEmbyRefresh();
    } catch (e) {
      ltxSetMsg("ltx-refresh-msg", "刷新失败: " + e.message, "bad");
      if (btn) btn.disabled = false;
    }
  }

  function pollEmbyRefresh() {
    if (state.embyRefreshTimer) clearTimeout(state.embyRefreshTimer);
    const tick = async () => {
      const refreshBtn = $("ltx-refresh-emby-btn");
      try {
        const res = await api("/api/ltx/refresh_emby");
        const job = (res && res.refresh_job) || {};
        if (job.running) {
          const secs = Math.max(0, Math.round(Date.now() / 1000 - (job.started_at || 0)));
          const progressText = job.total ? ` ${job.current || 0}/${job.total}` : "";
          const phase = job.phase || "Emby 同步中";
          ltxSetMsg("ltx-refresh-msg", `${phase}${progressText}（${secs}s）…`, "");
          if (refreshBtn) refreshBtn.disabled = true;
          state.embyRefreshTimer = setTimeout(tick, 1800);
          return;
        }
        if (refreshBtn) refreshBtn.disabled = false;
        const info = (res && res.refresh) || job.result;
        if (info) renderLtxRefreshStatus(info);
        if (job.result && job.result.ok) {
          toast(`Emby 刷新完成：同步 ${job.result.items || 0} 部`);
        }
      } catch (e) {
        if (refreshBtn) refreshBtn.disabled = false;
        ltxSetMsg("ltx-refresh-msg", "查询刷新状态失败: " + e.message, "bad");
      }
    };
    state.embyRefreshTimer = setTimeout(tick, 800);
  }

  function startLtxPoll() {
    if (state.ltxTimer) clearTimeout(state.ltxTimer);
    const tick = async () => {
      try {
        const res = await api("/api/ltx/state");
        const job = (res && res.job) || {};
        if (job.running || (res && res.scan_running)) {
          syncLtxScanBtn(true, !!job.stopping, job.library_id || "");
          const secs = Math.max(0, Math.round(Date.now() / 1000 - (job.started_at || 0)));
          const prefix = job.stopping ? "正在停止" : "扫描中";
          ltxSetMsg("ltx-scan-msg", `${prefix}：${job.library_name || ""}（${secs}s）`);
          state.ltxTimer = setTimeout(tick, 2500);
          return;
        }
        syncLtxScanBtn(false, false, "");
        const r = job.result || {};
        if (r && r.ok === false) {
          ltxSetMsg("ltx-scan-msg", "扫描失败：" + (r.error || ""), "bad");
        } else if (r && r.stopped) {
          if (r.scan_scope === "tab") {
            const errTail = r.errors ? ` · 失败 ${r.errors}` : "";
            ltxSetMsg(
              "ltx-scan-msg",
              `「${r.tab_label || "标签"}」扫描已停止：已查 ${r.scanned || 0} 部 · 找到资源 ${r.found || 0} · 暂无资源 ${r.still_none || 0}${errTail}`
            );
          } else {
            ltxSetMsg(
              "ltx-scan-msg",
              `扫描已停止：已处理 ${r.scanned || 0} · 已是 LTX ${r.already || 0} · 找到资源 ${r.found || 0}`
            );
          }
        } else if (r && r.ok) {
          if (r.scan_scope === "tab") {
            const errTail = r.errors ? ` · 失败 ${r.errors}` : "";
            ltxSetMsg(
              "ltx-scan-msg",
              `「${r.tab_label || "标签"}」扫描完成：共 ${r.scanned || 0} 部 · 找到资源 ${r.found || 0} · 暂无资源 ${r.still_none || 0}${errTail}`,
              "ok"
            );
          } else {
            ltxSetMsg(
              "ltx-scan-msg",
              `扫描完成：处理 ${r.scanned || 0} · 已是 LTX ${r.already || 0} · 找到资源 ${r.found || 0}`,
              "ok"
            );
          }
        } else {
          ltxSetMsg("ltx-scan-msg", "");
        }
        await refreshLtxItems();
      } catch (e) {
        ltxSetMsg("ltx-scan-msg", "轮询失败: " + e.message, "bad");
      }
    };
    state.ltxTimer = setTimeout(tick, 1200);
  }

  const LTX_PAGE_SIZES = [20, 50, 100, 200];

  function syncLtxLibFilter() {
    const sel = $("ltx-lib-filter");
    if (!sel) return;
    const libs = (state.ltxCfg && state.ltxCfg.LIBRARIES) || [];
    const cur = state.ltxLibId || "";
    const hasCur = libs.some((l) => l.id === cur);
    if (cur && !hasCur) state.ltxLibId = "";
    sel.innerHTML =
      '<option value="">全部媒体库</option>' +
      libs
        .map(
          (l) =>
            `<option value="${escapeHtml(l.id)}"${l.id === state.ltxLibId ? " selected" : ""}>${escapeHtml(l.name || l.id)}</option>`
        )
        .join("");
  }

  async function refreshLtxItems(page) {
    if (page) state.ltxPage = Number(page) || 1;
    const qs = new URLSearchParams();
    qs.set("page", String(state.ltxPage || 1));
    qs.set("page_size", String(state.ltxPageSize || 50));
    if (state.ltxOnly) qs.set("only", state.ltxOnly);
    if (state.ltxQ) qs.set("q", state.ltxQ);
    if (state.ltxLibId) qs.set("library_id", state.ltxLibId);
    try {
      const res = await api(`/api/ltx/items?${qs.toString()}`);
      if (res && res.ok) {
        state.ltxPage = res.page || 1;
        state.ltxTotal = res.total || 0;
        state.ltxCounts = res.counts || {};
        renderLtxItems(res);
      }
    } catch (e) {
      /* 静默 */
    }
  }

  function renderLtxPager(page, pages, total, pageSize) {
    const box = $("ltx-pager");
    if (!box) return;
    box.hidden = false;

    const jump = (target, label, disabled) =>
      `<button type="button" class="btn btn-ghost btn-sm ltx-page" data-page="${target}"${disabled ? " disabled" : ""}>${label}</button>`;

    const nums = new Set([1, pages]);
    for (let i = Math.max(1, page - 2); i <= Math.min(pages, page + 2); i++) nums.add(i);
    const sorted = [...nums].sort((a, b) => a - b);
    let chain = "";
    let prev = 0;
    sorted.forEach((n) => {
      if (prev && n - prev > 1) chain += '<span class="ltx-page-gap">…</span>';
      chain +=
        n === page
          ? `<span class="ltx-page-cur">${n}</span>`
          : `<button type="button" class="btn btn-ghost btn-icon ltx-page" data-page="${n}">${n}</button>`;
      prev = n;
    });

    const sizes = LTX_PAGE_SIZES.map(
      (n) => `<option value="${n}"${n === pageSize ? " selected" : ""}>${n}</option>`
    ).join("");

    box.innerHTML =
      `<span class="ltx-page-info">共 <b>${total}</b> 条 · 第 ${page} / ${pages} 页</span>` +
      jump(page - 1, "‹ 上一页", page <= 1) +
      chain +
      jump(page + 1, "下一页 ›", page >= pages) +
      `<span class="ltx-page-size">每页 <select class="ltx-size-sel ctl-sm" aria-label="每页条数">${sizes}</select> 条</span>`;

    box.querySelectorAll(".ltx-page").forEach((b) => {
      b.addEventListener("click", () => refreshLtxItems(Number(b.dataset.page)));
    });
    const sel = box.querySelector(".ltx-size-sel");
    if (sel) {
      sel.addEventListener("change", () => {
        state.ltxPageSize = Number(sel.value) || 50;
        refreshLtxItems(1);
      });
    }
  }

  function ltxBatchMsg(text, kind) {
    const el = $("ltx-batch-msg");
    if (!el) return;
    el.textContent = text || "";
    el.className = "status-msg" + (kind ? " " + kind : "");
    syncLtxStatusStrip();
  }

  function clearLtxSelection() {
    state.ltxSelected.clear();
    updateLtxSelectionUI();
  }

  function updateLtxSelectionUI() {
    const items = state.ltxCurrentItems || [];
    const total = items.length;
    const selCount = items.reduce((n, it) => n + (state.ltxSelected.has(it.fanhao) ? 1 : 0), 0);
    const allSelected = total > 0 && selCount === total;

    const box = $("ltx-items-box");
    if (box) {
      box.querySelectorAll(".ltx-card").forEach((card) => {
        const fh = card.dataset.fanhao || "";
        const on = state.ltxSelected.has(fh);
        card.classList.toggle("is-selected", on);
        const cb = card.querySelector(".ltx-card-cb");
        if (cb) cb.checked = on;
      });
    }

    const selBtn = $("ltx-select-page-btn");
    if (selBtn) {
      selBtn.disabled = total === 0;
      selBtn.classList.toggle("is-active", allSelected);
      selBtn.textContent = allSelected ? "☑️ 取消全选" : "☑️ 全选本页";
    }

    const batchBtn = $("ltx-batch-btn");
    if (batchBtn) {
      batchBtn.textContent = selCount > 0 ? `⬇️ 批量下载 (${selCount})` : "⬇️ 批量下载";
    }
  }

  function toggleLtxSelectPage() {
    const items = state.ltxCurrentItems || [];
    if (!items.length) return;
    const allSelected = items.every((it) => state.ltxSelected.has(it.fanhao));
    state.ltxSelected.clear();
    if (!allSelected) {
      items.forEach((it) => state.ltxSelected.add(it.fanhao));
    }
    updateLtxSelectionUI();
  }

  function toggleLtxCardSelect(fanhao, checked) {
    if (!fanhao) return;
    const on = checked == null ? !state.ltxSelected.has(fanhao) : !!checked;
    if (on) state.ltxSelected.add(fanhao);
    else state.ltxSelected.delete(fanhao);
    updateLtxSelectionUI();
  }

  function ltxSkipSummary(obj) {
    const why = [];
    if (obj.skipped_submitted) why.push(`已提交 ${obj.skipped_submitted}`);
    if (obj.skipped_ltx) why.push(`已是 LTX ${obj.skipped_ltx}`);
    if (obj.skipped_none) why.push(`暂无资源 ${obj.skipped_none}`);
    if (obj.skipped_pending) why.push(`待提取 ${obj.skipped_pending}`);
    return obj.skipped ? `跳过 ${obj.skipped} 个${why.length ? `（${why.join("、")}）` : ""}` : "";
  }

  async function startLtxBatch() {
    const btn = $("ltx-batch-btn");
    if (!btn) return;
    const selectedList = (state.ltxCurrentItems || [])
      .map((it) => it.fanhao)
      .filter((fh) => state.ltxSelected.has(fh));
    const fromPage = selectedList.length > 0;
    const payload = fromPage
      ? { fanhaos: selectedList }
      : {
          only: state.ltxOnly || "todo",
          q: state.ltxQ || "",
          library_id: state.ltxLibId || "",
          limit: 200,
        };

    btn.disabled = true;
    ltxBatchMsg("检查可下载资源…", "busy");
    try {
      const pre = await apiPost("/api/ltx/download_batch", { ...payload, preview: true });
      if (!pre || !pre.ok || !pre.total) {
        const msg = (pre && pre.error) || "没有可下载的资源";
        ltxBatchMsg(msg, "err");
        toast(msg);
        btn.disabled = false;
        return;
      }

      const skipText = ltxSkipSummary(pre);
      const sourceText = fromPage ? `本页已选 ${selectedList.length} 部影片` : "当前筛选条件";
      const lines = [
        `范围：${sourceText}`,
        `将要下载的资源数：${pre.total} 个`,
      ];
      if (skipText) lines.push(`自动${skipText}`);
      if (pre.pending_count > 0) {
        lines.push(`其中 ${pre.pending_count} 个需先通过 Avdb 提取链接，可能消耗 Jasna 下载额度。`);
      }
      if (pre.dry_run) lines.push("当前为模拟运行模式，仅记录日志，不会真正提交下载。");
      lines.push("点击「确认」后开始批量下载。");

      ltxBatchMsg("");
      const confirmed = await confirmDialog("确认批量下载", lines.join("\n"), "确认", true);
      if (!confirmed) {
        btn.disabled = false;
        return;
      }

      ltxBatchMsg("提交中…", "busy");
      const res = await apiPost("/api/ltx/download_batch", payload);
      if (!res.ok) {
        ltxBatchMsg(res.error || "批量下载失败", "err");
        btn.disabled = false;
        return;
      }
      if (fromPage) clearLtxSelection();
      const skipNote = ltxSkipSummary(res);
      toast(`开始批量补下载：${res.total} 个${skipNote ? "，" + skipNote : ""}`);
      ltxBatchMsg(`批量下载中：0/${res.total}`, "busy");
      pollLtxBatch();
    } catch (e) {
      ltxBatchMsg("批量下载失败: " + e.message, "err");
      btn.disabled = false;
    }
  }

  async function pollLtxBatch() {
    clearTimeout(state.ltxBatchTimer);
    try {
      const res = await api("/api/ltx/batch");
      const b = (res && res.batch) || {};
      const btn = $("ltx-batch-btn");
      if (b.running) {
        if (btn) btn.disabled = true;
        ltxBatchMsg(
          `批量下载中 ${b.done || 0}/${b.total || 0}（成功 ${b.ok || 0}，失败 ${b.failed || 0}）${
            b.current ? " · " + b.current : ""
          }`,
          "busy"
        );
        state.ltxBatchTimer = setTimeout(pollLtxBatch, 1200);
        return;
      }
      if (btn) btn.disabled = false;
      if (b.total) {
        await refreshLtxItems();
        const ready = (state.ltxCounts && state.ltxCounts.ready) || 0;
        const more = ready > 0 ? `，还有 ${ready} 个可补（单批上限 200，可再点一次）` : "";
        const done = `批量下载完成：成功 ${b.ok || 0}，失败 ${b.failed || 0}${more}`;
        ltxBatchMsg(done, b.failed ? "err" : "ok");
        toast(done);
      }
    } catch (e) {
      if ($("ltx-batch-btn")) $("ltx-batch-btn").disabled = false;
    }
  }

  function ltxStateBadge(item) {
    if (item.is_ltx) return '<span class="ltx-badge ok">已是 LTX ✓</span>';
    const st = item.download_state;
    if (st === "submitted") return '<span class="ltx-badge ok">已提交 ✓</span>';
    if (st === "dry_run") return '<span class="ltx-badge warn">模拟提交</span>';
    if (st === "failed") return `<span class="ltx-badge bad" title="${escapeHtml(item.download_note || "提交失败")}">提交失败</span>`;
    if (item.source_state === "found" && item.source_link_pending) {
      if (item.source_link_status === "resolving") {
        return `<span class="ltx-badge warn" title="${escapeHtml(item.source_note || "Avdb 正在提取链接")}">提取中</span>`;
      }
      return `<span class="ltx-badge warn" title="${escapeHtml(item.source_note || "需先通过 Avdb 提取链接（可能消耗 Jasna 额度）")}">待提取</span>`;
    }
    if (item.source_state === "found") return `<span class="ltx-badge warn">可补 · ${item.source_count || 1}源</span>`;
    if (item.source_state === "none") return '<span class="ltx-badge">暂无资源</span>';
    if (item.source_state === "error") return `<span class="ltx-badge bad" title="${escapeHtml(item.source_note || "搜索失败")}">搜索失败</span>`;
    return '<span class="ltx-badge">待查</span>';
  }

  function ltxShortDate(ts) {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    if (Number.isNaN(d.getTime())) return "";
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    return `${d.getFullYear()}/${mm}/${dd}`;
  }

  function ltxDisplayTitle(it) {
    const raw = String(it.title || it.source_title || "").trim();
    if (!raw) return "未命名影片";
    const fh = String(it.fanhao || "").trim();
    if (fh && raw.toUpperCase().startsWith(fh.toUpperCase())) {
      const rest = raw.slice(fh.length).replace(/^[\s\-_·:：]+/, "");
      return rest || raw;
    }
    return raw;
  }

  function renderLtxItems(res) {
    const items = (res && res.items) || [];
    const scans = (res && res.scans) || {};
    const box = $("ltx-items-box");
    const sum = $("ltx-summary");
    const syncMeta = $("ltx-sync-meta");
    if (!box) return;

    // 各库最近一次扫描摘要（正常时在右上角精简展示，出错时展开提示条）
    const scanRows = Object.keys(scans || {})
      .map((k) => ({ id: k, ...scans[k] }))
      .filter((s) => s && s.at)
      .sort((a, b) => (b.at || 0) - (a.at || 0));

    if (syncMeta) {
      if (!scanRows.length) {
        syncMeta.textContent = "尚未执行扫描";
      } else {
        const latest = new Date((scanRows[0].at || 0) * 1000).toLocaleString();
        syncMeta.textContent = `Emby 判据排重 · 同步于 ${latest}`;
      }
    }

    const failedScans = scanRows.filter((s) => s.ok === false);
    if (sum) {
      if (!failedScans.length) {
        sum.hidden = true;
      } else {
        sum.hidden = false;
        sum.innerHTML = failedScans
          .slice(0, 4)
          .map((s) => {
            const when = new Date((s.at || 0) * 1000).toLocaleString();
            return `<div class="ltx-sum-row"><span class="ltx-badge bad">扫描失败</span><span class="ltx-dim">${when}</span> ${escapeHtml(s.error || "")}</div>`;
          })
          .join("");
      }
    }

    // 海报上方横向胶囊筛选栏（直接显示各项数字）
    const c = (res && res.counts) || {};
    const cnt = $("ltx-counts");
    if (cnt) {
      const cur = state.ltxOnly || "";
      const dry = c.dry_run ? `<em class="ltx-pill-sub">（模拟 ${c.dry_run}）</em>` : "";
      const pills = [
        { key: "", label: `全部 <b>${c.total || 0}</b>`, title: "全部番号" },
        { key: "todo", label: `<span class="ltx-pill-ico">↻</span>可补 <b>${c.ready || 0}</b>`, title: "可补（有资源未提交）" },
        { key: "none", label: `暂无资源 <b>${c.none || 0}</b>`, title: "扫描后未找到任何 LTX 资源" },
        { key: "submitted", label: `<span class="ltx-pill-ico">✓</span>已提交 <b>${c.submitted || 0}</b>${dry}`, title: "已提交下载" },
        { key: "failed", label: `提交失败 <b>${c.failed || 0}</b>`, title: "提交失败" },
        { key: "already", label: `<span class="ltx-pill-ico">✓</span>已是 LTX <b>${c.already || 0}</b>`, title: "已是 LTX" },
      ];
      cnt.innerHTML = pills
        .map(
          (p) =>
            `<button type="button" class="ltx-pill${cur === p.key ? " is-active" : ""}" data-only="${p.key}" role="tab" aria-selected="${cur === p.key ? "true" : "false"}" title="${p.title}">${p.label}</button>`
        )
        .join("");
      cnt.querySelectorAll(".ltx-pill").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.ltxOnly = btn.dataset.only || "";
          if ($("ltx-filter")) $("ltx-filter").value = state.ltxOnly;
          refreshLtxItems(1);
        });
      });
    }

    renderLtxPager(
      (res && res.page) || 1,
      (res && res.pages) || 1,
      (res && res.total) || 0,
      (res && res.page_size) || state.ltxPageSize || 50
    );

    state.ltxCurrentItems = items;
    state.ltxSelected.clear();

    if (!items.length) {
      box.innerHTML = `<div class="empty-hint">${
        res && res.filtered ? "当前筛选下没有条目。" : "还没有扫描记录。"
      }</div>`;
      updateLtxSelectionUI();
      return;
    }

    const cards = items
      .map((it) => {
        const fh = escapeHtml(it.fanhao);
        const libName = it.library_name || "媒体库";
        const srcLabel = it.source_section || it.source_site || "";
        const tagTail = it.is_ltx ? "LTX" : srcLabel;
        const coverTag = tagTail ? `${libName} · ${tagTail}` : libName;
        const coverUrl = `/api/ltx/cover/${encodeURIComponent(it.fanhao)}?v=${encodeURIComponent(it.cover_sig || it.emby_id || "1")}`;
        const coverImg = it.has_cover
          ? `<img class="ltx-cover-img" src="${coverUrl}" alt="${fh}" loading="lazy" decoding="async">`
          : "";

        const metaParts = [libName];
        if (srcLabel) metaParts.push(srcLabel);
        else if (it.source_state === "none") metaParts.push("暂无资源");
        else if (it.source_state === "error") metaParts.push("搜索失败");
        else if ((it.judge_hits || []).length) metaParts.push(it.judge_hits[0]);
        if (it.source_size) metaParts.push(it.source_size);
        if (it.source_file_count > 1) metaParts.push(`${it.source_file_count}集`);
        const dstr = ltxShortDate(it.updated_at);
        if (dstr) metaParts.push(dstr);

        const isPendingLink = !!(it.source_state === "found" && it.source_link_pending && it.download_state !== "submitted");
        const pendingStatus = String(it.source_link_status || "");
        const btnDataAttrs = [
          `data-fanhao="${fh}"`,
          `data-size="${escapeHtml(it.source_size || "")}"`,
          `data-size-bytes="${Number(it.source_size_bytes || 0)}"`,
          `data-file-count="${Number(it.source_file_count || 0)}"`,
          `data-local-size="${escapeHtml(it.local_size || "")}"`,
          `data-local-size-bytes="${Number(it.local_size_bytes || 0)}"`,
          isPendingLink ? `data-pending="1" data-link-status="${escapeHtml(pendingStatus)}"` : "",
        ].filter(Boolean).join(" ");
        const btn = it.is_ltx
          ? ""
          : `<button type="button" class="btn btn-xs ltx-dl" ${btnDataAttrs}>${isPendingLink ? "提取下载" : "下载"}</button>`;

        const sizeTip = (it.local_size && it.source_size)
          ? `本地 ${it.local_size} → 资源 ${it.source_size}`
          : (it.local_size ? `本地 ${it.local_size}` : "");
        const baseMetaTitle = (it.download_state === "failed" && it.download_note)
          ? it.download_note
          : (it.source_note || metaParts.join(" · "));
        const metaTitle = sizeTip && !baseMetaTitle.includes(sizeTip)
          ? `${baseMetaTitle}\n${sizeTip}`
          : baseMetaTitle;

        return `<article class="ltx-card" data-fanhao="${fh}">
            <div class="ltx-cover">
              <div class="ltx-cover-fallback" aria-hidden="true">
                <span class="ltx-cover-code">${fh}</span>
              </div>
              ${coverImg}
            </div>
            <div class="ltx-card-body">
              <div class="ltx-card-badges">
                <span class="ltx-card-lib" title="${escapeHtml(coverTag)}">${escapeHtml(coverTag)}</span>
                ${ltxStateBadge(it)}
              </div>
              <div class="ltx-card-title" title="${escapeHtml(it.title || it.source_title || it.fanhao)}">
                <span class="chip ltx-fanhao" data-copy="${fh}" title="点击复制 ${fh}">${fh}</span>
                <span class="ltx-title-text">${escapeHtml(ltxDisplayTitle(it))}</span>
              </div>
              <div class="ltx-card-foot">
                <label class="ltx-card-check" title="选择此片">
                  <input type="checkbox" class="ltx-card-cb" data-fanhao="${fh}" aria-label="选择 ${fh}">
                </label>
                <span class="ltx-card-meta" title="${escapeHtml(metaTitle)}">${escapeHtml(metaParts.join(" · "))}</span>
                ${btn}
              </div>
            </div>
          </article>`;
      })
      .join("");

    box.innerHTML = `<div class="ltx-poster-grid">${cards}</div>`;
    box.querySelectorAll(".ltx-cover-img").forEach((img) => {
      if (img.complete) {
        if (img.naturalWidth > 0) img.classList.add("is-loaded");
        else img.classList.add("is-missing");
      } else {
        img.addEventListener("load", () => img.classList.add("is-loaded"), { once: true });
        img.addEventListener("error", () => img.classList.add("is-missing"), { once: true });
      }
    });
    box.querySelectorAll(".ltx-dl").forEach((btn) => {
      btn.addEventListener("click", () => downloadLtxOne(btn.dataset.fanhao, btn));
    });
    box.querySelectorAll(".ltx-card-cb").forEach((cb) => {
      cb.addEventListener("change", () => toggleLtxCardSelect(cb.dataset.fanhao, cb.checked));
    });
    box.querySelectorAll(".ltx-cover").forEach((cover) => {
      cover.addEventListener("click", () => {
        const card = cover.closest(".ltx-card");
        if (card) toggleLtxCardSelect(card.dataset.fanhao);
      });
    });
    updateLtxSelectionUI();
  }

  async function ltxConfirmExtract(fanhao, linkStatus, detail, sizeInfo) {
    const resolving = linkStatus === "resolving";
    const title = resolving ? "等待 Avdb 提取链接" : "确认提取链接并下载";
    const lines = [
      `番号：${fanhao}`,
      resolving
        ? "该资源已在 Avdb 取链队列中，继续等待不会重复触发提取或再次扣费。"
        : "该资源尚未提取链接，将使用 Avdb 的 TG 监控账号先提取链接（Jasna 首次取得收费链接会消耗下载额度）。",
    ];
    if (sizeInfo) {
      const fCount = Number(sizeInfo.fileCount || 0);
      const sLabel = String(sizeInfo.size || "");
      const sBytes = Number(sizeInfo.sizeBytes || 0);
      const lLabel = String(sizeInfo.localSize || "");
      const lBytes = Number(sizeInfo.localSizeBytes || 0);
      if (sLabel) {
        lines.push(`资源体积：${sLabel}${fCount > 1 ? `（共 ${fCount} 个文件）` : ""}`);
      }
      if (lLabel) {
        lines.push(`本地体积：${lLabel}`);
      }
      const minGb = Number((state.ltxCfg && state.ltxCfg.AVDB_EXTRACT_MIN_SIZE_GB) || 0);
      if (sBytes > 0 && ((lBytes > 0 && sBytes < lBytes) || (minGb > 0 && sBytes < minGb * 1024 * 1024 * 1024))) {
        lines.push("⚠️ 注意：该待提取资源体积偏小，请确认是否值得消耗额度。");
      }
    }
    if (detail) lines.push(detail);
    lines.push(resolving ? "点击「确认」后开始轮询等待出链并提交下载。" : "点击「确认」后开始提取并提交下载。");
    return await confirmDialog(title, lines.join("\n"), "确认", true);
  }

  async function downloadLtxOne(fanhao, btn) {
    const old = btn.textContent;
    const isPending = btn.dataset.pending === "1";
    const linkStatus = btn.dataset.linkStatus || "";
    const autoExtract = !!(state.ltxCfg && state.ltxCfg.AVDB_AUTO_EXTRACT);
    const sizeInfo = {
      size: btn.dataset.size || "",
      sizeBytes: Number(btn.dataset.sizeBytes || 0),
      fileCount: Number(btn.dataset.fileCount || 0),
      localSize: btn.dataset.localSize || "",
      localSizeBytes: Number(btn.dataset.localSizeBytes || 0),
    };
    let allowExtract = false;

    if (isPending && !autoExtract) {
      const ok = await ltxConfirmExtract(fanhao, linkStatus, "", sizeInfo);
      if (!ok) return;
      allowExtract = true;
    } else if (isPending && autoExtract) {
      allowExtract = true;
    }

    btn.disabled = true;
    btn.textContent = allowExtract ? "提取并下载中…" : "提交中…";
    try {
      let res = await apiPost(
        "/api/ltx/download",
        allowExtract ? { fanhao, allow_extract: true } : { fanhao }
      );
      if (!res.ok && res.needs_extract_confirm && !allowExtract) {
        const resSizeInfo = {
          size: res.size || sizeInfo.size,
          sizeBytes: Number(res.size_bytes || sizeInfo.sizeBytes || 0),
          fileCount: Number(res.file_count || sizeInfo.fileCount || 0),
          localSize: sizeInfo.localSize,
          localSizeBytes: sizeInfo.localSizeBytes,
        };
        const ok = await ltxConfirmExtract(fanhao, res.link_status || "", res.error || "", resSizeInfo);
        if (!ok) {
          btn.disabled = false;
          btn.textContent = old;
          return;
        }
        allowExtract = true;
        btn.textContent = "提取并下载中…";
        res = await apiPost("/api/ltx/download", { fanhao, allow_extract: true });
      }
      if (res.ok) {
        const parts = Array.isArray(res.parts) ? res.parts : [];
        const okParts = parts.filter((p) => p && p.ok).length;
        const partHint = parts.length > 1 ? `分集（${okParts}/${parts.length}）` : "";
        if (res.dry_run) {
          toast(res.provider === "ltxlib" ? `${fanhao} 模拟提交成功（LTXLib 兜底）` : `${fanhao} 模拟提交成功`);
        } else if (res.provider === "ltxlib") {
          toast(`${fanhao} 已通过 LTXLib 兜底提交至 CD2`);
        } else if (res.extracted) {
          toast(partHint ? `${fanhao} 已提取并提交${partHint}` : `${fanhao} 已提取链接并提交下载`);
        } else if (partHint) {
          toast(`${fanhao} 已提交${partHint}`);
        } else if (res.fallback) {
          toast(res.section ? `${fanhao} 已提交下载（回退至 ${res.section}）` : `${fanhao} 已提交下载（已回退提交）`);
        } else {
          toast(`${fanhao} 已提交下载`);
        }
      } else if (res.link_pending && res.link_status === "resolving") {
        toast(`${fanhao} 已触发提取，正在等待 TG 机器人回复，请稍后重试`);
      } else {
        toast(`${fanhao} 失败：${res.error || ""}`);
      }
    } catch (e) {
      toast("提交失败: " + e.message);
    }
    btn.disabled = false;
    btn.textContent = old;
    await refreshLtxItems();
  }

  /* LTX 二级目录：任务 / 频道投稿 / 设置，三选一显示，选择记在 localStorage */
  function switchLtxTab(name) {
    const tab = name === "settings" ? "settings" : (name === "submit" ? "submit" : "task");
    state.ltxTab = tab;
    document.querySelectorAll("#ltx-subnav .subnav-item").forEach((btn) => {
      const on = btn.dataset.ltxTab === tab;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    document.querySelectorAll("#view-ltx .ltx-pane").forEach((pane) => {
      pane.hidden = pane.dataset.ltxPane !== tab;
    });
    if ($("ltx-task-toolbar")) $("ltx-task-toolbar").hidden = tab !== "task";
    syncLtxStatusStrip();
    if (window.LtxSubmit && typeof window.LtxSubmit.onTabChange === "function") {
      window.LtxSubmit.onTabChange(tab === "submit");
    }
    try {
      localStorage.setItem("xiban.ltxTab", tab);
    } catch (e) {
      /* 隐私模式下忽略 */
    }
  }

  function bindLtx() {
    document.querySelectorAll("#ltx-subnav .subnav-item").forEach((btn) => {
      btn.addEventListener("click", () => {
        switchLtxTab(btn.dataset.ltxTab);
        if (state.currentView !== "ltx") {
          switchView("ltx");
        } else if (window.innerWidth <= 900) {
          closeDrawer();
        }
      });
    });
    let savedTab = "task";
    try {
      savedTab = localStorage.getItem("xiban.ltxTab") || "task";
    } catch (e) {
      savedTab = "task";
    }
    switchLtxTab(savedTab);
    if ($("overview-ltxlib-alert-btn")) {
      $("overview-ltxlib-alert-btn").addEventListener("click", () => {
        switchView("config");
        setTimeout(() => {
          const sec = $("cfg-sec-conn");
          if (sec && sec.scrollIntoView) sec.scrollIntoView({ behavior: "smooth", block: "start" });
          const inp = $("ltx-ltxlib-cookie");
          if (inp && inp.focus) inp.focus();
        }, 120);
      });
    }
    if ($("ltx-save-btn")) $("ltx-save-btn").addEventListener("click", saveLtx);
    if ($("ltx-test-btn")) $("ltx-test-btn").addEventListener("click", ltxSelftest);
    if ($("ltx-sections-refresh-btn")) {
      $("ltx-sections-refresh-btn").addEventListener("click", () =>
        loadLtxSections({ useFormCreds: true, silent: false })
      );
    }
    if ($("ltx-refresh-emby-btn")) $("ltx-refresh-emby-btn").addEventListener("click", triggerEmbyRefresh);
    if ($("ltx-fetch-libs-btn")) $("ltx-fetch-libs-btn").addEventListener("click", fetchLtxLibs);
    if ($("ltx-save-libs-btn")) $("ltx-save-libs-btn").addEventListener("click", saveLtxLibs);
    if ($("ltx-scan-btn")) {
      $("ltx-scan-btn").addEventListener("click", () => {
        if (state.ltxScanning) stopLtxScan();
        else scanSelectedLtx();
      });
    }
    if ($("ltx-refresh-btn")) $("ltx-refresh-btn").addEventListener("click", () => refreshLtxItems(1));
    if ($("ltx-filter")) {
      $("ltx-filter").addEventListener("change", () => {
        state.ltxOnly = $("ltx-filter").value;
        refreshLtxItems(1);
      });
    }
    if ($("ltx-lib-filter")) {
      $("ltx-lib-filter").addEventListener("change", () => {
        state.ltxLibId = $("ltx-lib-filter").value;
        refreshLtxItems(1);
      });
    }
    if ($("ltx-search")) {
      let t = null;
      $("ltx-search").addEventListener("input", () => {
        clearTimeout(t);
        t = setTimeout(() => {
          state.ltxQ = $("ltx-search").value.trim();
          refreshLtxItems(1);
        }, 300);
      });
    }
    if ($("ltx-emby-refresh-cron")) {
      const embyCronIn = $("ltx-emby-refresh-cron");
      const embyCronHint = $("ltx-emby-cron-human");
      updateCronHuman(embyCronIn, embyCronHint);
      embyCronIn.addEventListener("input", () => updateCronHuman(embyCronIn, embyCronHint));
    }
    if ($("ltx-select-page-btn")) $("ltx-select-page-btn").addEventListener("click", toggleLtxSelectPage);
    if ($("ltx-batch-btn")) $("ltx-batch-btn").addEventListener("click", startLtxBatch);
  }

  /* --------------------------- 扫描进度条 --------------------------- */
  // 空间猎犬 / 影片查重 / LTX 洗版共用一套进度条。
  // 后端把「一共多少个 / 已扫多少个 / 百分比」登记在 /api/progress，
  // 这里只负责扫描期间轮询并画出来；扫描结束后保留最后一帧显示结果。
  const PROGRESS_UNITS = { hound: "个目录", dedup: "个目录", ltx: "个条目" };
  const progressWatch = new Set();
  let progressTimer = null;

  function progressNodes(kind) {
    const root = document.querySelector(`.progress[data-progress="${kind}"]`);
    if (!root) return null;
    return {
      root,
      phase: root.querySelector(".progress-phase"),
      pct: root.querySelector(".progress-pct"),
      fill: root.querySelector(".progress-fill"),
      num: root.querySelector(".progress-num"),
      detail: root.querySelector(".progress-detail"),
    };
  }

  function paintProgress(kind, snap) {
    const el = progressNodes(kind);
    if (!el) return;
    // 从没跑过：连进度条都不显示
    if (!snap || (!snap.running && !snap.started_at)) {
      el.root.hidden = true;
      return;
    }

    const total = snap.total || 0;
    const current = snap.current || 0;
    const unit = snap.unit || PROGRESS_UNITS[kind] || "";
    // 未跑完时最多显示 99%，避免「100% 但还在转」的困惑
    const percent = snap.running
      ? Math.max(0, Math.min(99, snap.percent || 0))
      : snap.ok === false
        ? Math.max(0, Math.min(100, snap.percent || 0))
        : 100;

    el.root.hidden = false;
    el.root.classList.toggle("is-done", !snap.running && snap.ok !== false);
    el.root.classList.toggle("is-error", !snap.running && snap.ok === false);

    el.phase.textContent = snap.running
      ? snap.phase || "扫描中"
      : snap.ok === false
        ? "扫描失败"
        : "扫描完成";
    el.pct.textContent = percent + "%";
    el.fill.style.width = percent + "%";
    el.num.textContent = total
      ? `已扫描 ${current} / 共 ${total} ${unit}`
      : current
        ? `已扫描 ${current} ${unit}`
        : "";
    el.detail.textContent = snap.running
      ? snap.detail || ""
      : snap.message || snap.detail || "";
    el.root.title = snap.running ? "" : snap.message || "";
  }

  async function progressTick() {
    progressTimer = null;
    if (!progressWatch.size) return;
    try {
      const res = await api("/api/progress");
      const items = (res && res.items) || {};
      for (const kind of Array.from(progressWatch)) {
        const snap = items[kind];
        paintProgress(kind, snap);
        // 这一类已经跑完：保留最后一帧，不再轮询
        if (!snap || !snap.running) progressWatch.delete(kind);
      }
    } catch (e) {
      // 进度条拿不到不影响扫描本身，跳过这一拍
    }
    if (progressWatch.size) {
      progressTimer = setTimeout(progressTick, 800);
    }
  }

  function beginProgressWatch(kind) {
    progressWatch.add(kind);
    const el = progressNodes(kind);
    if (el) {
      el.root.hidden = false;
      el.root.classList.remove("is-done", "is-error");
      el.phase.textContent = "准备中…";
      el.pct.textContent = "0%";
      el.fill.style.width = "0%";
      el.num.textContent = "";
      el.detail.textContent = "";
    }
    if (!progressTimer) progressTimer = setTimeout(progressTick, 250);
  }

  // 进入页面时同步一次：仅在后台任务仍在运行时显示实时进度条；
  // 已结束（完成或失败）的历史快照在刷新网页后不再回显，自动保持隐藏。
  async function syncProgress(kind) {
    try {
      const res = await api(`/api/progress?kind=${encodeURIComponent(kind)}`);
      const snap = res && res.item;
      if (snap && snap.running) {
        paintProgress(kind, snap);
        beginProgressWatch(kind);
      } else if (!progressWatch.has(kind)) {
        const el = progressNodes(kind);
        if (el) el.root.hidden = true;
      }
    } catch (e) {
      /* 静默：进度是锦上添花，失败不影响页面 */
    }
  }

  /* ----------------------------- 启动 ----------------------------- */
  function start() {
    bind();
    // 同步主题按钮文案（主题本身已由 head 内联脚本提前设置）
    applyTheme(currentTheme(), false);
    updateLogFollowUI();
    switchView(location.hash.replace("#", "") || "overview");
    fetchLogs();
    // 仅在日志视图可见时轮询，减少无谓请求
    setInterval(() => {
      if (state.currentView === "logs") fetchLogs();
    }, 2000);
    // 分类条数每 10 秒刷新一次
    setInterval(() => {
      if (state.currentView === "logs") refreshLogCounts();
    }, 10000);
    setInterval(() => {
      if (state.currentView === "overview") loadStatus();
    }, 15000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
