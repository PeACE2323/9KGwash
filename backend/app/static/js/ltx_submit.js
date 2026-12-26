/* LTX 频道投稿：独立前端模块（审图墙、配置、TG 扫码/手机登录、CD2 自检、快捷键） */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const st = {
    active: false,
    subView: "queue", // queue / config
    filterStatus: "ready_review",
    search: "",
    page: 1,
    pageSize: 12,
    items: [],
    counts: {},
    paused: false,
    pollTimer: null,
    qrTimer: null,
    cfgLoaded: false,
    tgAuthorized: false,
  };

  const STATUS_LABELS = {
    collected: "待查重",
    checking: "查重中",
    skipped_dup: "已收录/重复",
    need_preview: "待抽帧",
    previewing: "离线抽帧中",
    ready_review: "待审核",
    queued_submit: "排队投稿",
    skipped_98t: "98T跳过",
    ignored: "已忽略",
    submitting: "投稿中",
    submitted: "已投稿",
    failed: "失败",
  };

  const PILLS = [
    ["ready_review", "待审核"],
    ["queued", "排队中"],
    ["processing", "处理中"],
    ["submitted", "已投稿"],
    ["skipped", "已跳过"],
    ["failed", "失败"],
    ["", "全部"],
  ];

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtSize(bytes) {
    const n = Number(bytes || 0);
    if (!n) return "-";
    if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + " GB";
    if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(1) + " MB";
    return n + " B";
  }

  function setMsg(id, text, cls) {
    const el = $(id);
    if (!el) return;
    el.textContent = text || "";
    el.className = "status-msg" + (cls ? " " + cls : "");
  }

  function showToast(text) {
    const el = $("toast");
    if (!el) return;
    el.textContent = text;
    el.classList.add("show");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => el.classList.remove("show"), 2600);
  }

  async function api(url, opts) {
    const r = await fetch(url, Object.assign({ headers: { "Content-Type": "application/json" } }, opts || {}));
    const data = await r.json().catch(() => ({}));
    if (!r.ok && !data.error) data.error = "HTTP " + r.status;
    return { okHttp: r.ok, data };
  }

  function switchSubView(name) {
    st.subView = name === "config" ? "config" : "queue";
    document.querySelectorAll("[data-ltxs-view]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.ltxsView === st.subView);
    });
    if ($("ltxs-view-queue")) $("ltxs-view-queue").hidden = st.subView !== "queue";
    if ($("ltxs-view-config")) $("ltxs-view-config").hidden = st.subView !== "config";
    if (st.subView === "config" && !st.cfgLoaded) {
      loadConfig();
    }
  }

  function renderTgState(tg, opts) {
    tg = tg || {};
    const badge = $("ltxs-tg-badge");
    const msg = $("ltxs-tg-status-msg");
    const logoutBtn = $("ltxs-tg-logout-btn");
    const qrBox = $("ltxs-tg-qr-box");
    const qrImg = $("ltxs-tg-qr-img");
    const codeRow = $("ltxs-tg-code-row");
    const twofaRow = $("ltxs-tg-2fa-row");

    if (tg.authorized && tg.user) {
      const wasAuthed = st.tgAuthorized;
      st.tgAuthorized = true;
      const label = tg.user.username ? "@" + tg.user.username : (tg.user.first_name || tg.user.id);
      if (badge) {
        badge.textContent = "TG: " + label;
        badge.className = "ltx-badge ok";
      }
      setMsg("ltxs-tg-status-msg", "已登录：" + label, "ok");
      if (logoutBtn) logoutBtn.hidden = false;
      if (qrBox) qrBox.hidden = true;
      if (codeRow) codeRow.hidden = true;
      if (twofaRow) twofaRow.hidden = true;
      stopQrPoll();
      if (!wasAuthed && st.cfgLoaded) {
        loadConfig({ skipTgRender: true });
      }
      return;
    }

    if (opts && opts.fromSnapshotOnly && st.tgAuthorized) {
      return;
    }
    st.tgAuthorized = false;

    if (logoutBtn) logoutBtn.hidden = true;
    if (badge) {
      if (tg.session_exists) {
        badge.textContent = "TG: 有会话(待连)";
        badge.className = "ltx-badge warn";
      } else {
        badge.textContent = "TG: 未登录";
        badge.className = "ltx-badge";
      }
    }

    if (tg.login_state === "qr_pending" && tg.qr_svg_data_uri) {
      if (qrImg) qrImg.src = tg.qr_svg_data_uri;
      if (qrBox) qrBox.hidden = false;
      if (codeRow) codeRow.hidden = true;
      if (twofaRow) twofaRow.hidden = true;
      setMsg("ltxs-tg-status-msg", "等待手机扫码确认…", "");
      startQrPoll();
    } else if (tg.login_state === "code_pending") {
      if (qrBox) qrBox.hidden = true;
      if (codeRow) codeRow.hidden = false;
      if (twofaRow) twofaRow.hidden = true;
      setMsg("ltxs-tg-status-msg", "验证码已发送，请填写", "");
    } else if (tg.login_state === "need_2fa") {
      if (qrBox) qrBox.hidden = true;
      if (codeRow) codeRow.hidden = true;
      if (twofaRow) twofaRow.hidden = false;
      setMsg("ltxs-tg-status-msg", "需要输入 2FA 两步验证密码", "warn");
      stopQrPoll();
    } else if (tg.error) {
      if (qrBox) qrBox.hidden = true;
      if (msg) setMsg("ltxs-tg-status-msg", tg.error, "err");
      stopQrPoll();
    } else if (tg.session_exists) {
      setMsg("ltxs-tg-status-msg", "本地有会话，等待连接校验…", "");
    } else {
      setMsg("ltxs-tg-status-msg", "未登录", "");
    }
  }

  function renderStatus(data) {
    if (!data) return;
    st.counts = data.counts || st.counts;
    const wk = data.worker || {};
    st.paused = !!wk.paused;

    renderTgState(data.tg);

    const cd2Badge = $("ltxs-cd2-badge");
    if (cd2Badge) {
      cd2Badge.textContent = data.cd2_configured ? "CD2: 已配置" : "CD2: 未配置";
      cd2Badge.className = "ltx-badge" + (data.cd2_configured ? " ok" : "");
    }
    const modeBadge = $("ltxs-mode-badge");
    if (modeBadge) {
      modeBadge.textContent = data.dry_run ? "演练模式" : "实弹投稿";
      modeBadge.className = "ltx-badge " + (data.dry_run ? "warn" : "bad");
    }
    const submitModeBadge = $("ltxs-submit-mode-badge");
    if (submitModeBadge) {
      const isAuto = data.submit_mode === "auto";
      submitModeBadge.textContent = isAuto ? "全自动投稿" : "手动投稿";
      submitModeBadge.className = "ltx-badge" + (isAuto ? " ok" : "");
    }
    const dailyBadge = $("ltxs-daily-badge");
    if (dailyBadge) {
      dailyBadge.textContent = `今日 ${wk.daily_submitted || 0}/${wk.daily_limit || 30}`;
    }
    const actEl = $("ltxs-worker-action");
    if (actEl) {
      actEl.textContent = wk.crawling ? "正在巡检 JavDB…" : (wk.action || "空闲");
    }
    const pauseBtn = $("ltxs-pause-btn");
    if (pauseBtn) {
      pauseBtn.textContent = st.paused ? "▶️ 恢复" : "⏸️ 暂停";
    }
    const alertEl = $("ltxs-alert");
    if (alertEl) {
      if (st.paused) {
        alertEl.textContent = "⛔ 队列已暂停：" + (wk.circuit_reason || "手动暂停");
        alertEl.hidden = false;
      } else if (wk.last_crawl_result && wk.last_crawl_result.ok === false && wk.last_crawl_result.error) {
        alertEl.textContent = "⚠️ 最近一次 JavDB 巡检失败：" + wk.last_crawl_result.error;
        alertEl.hidden = false;
      } else {
        alertEl.hidden = true;
      }
    }
    renderPills();
  }

  function renderPills() {
    const box = $("ltxs-pills");
    if (!box) return;
    const c = st.counts || {};
    box.innerHTML = PILLS.map(([key, label]) => {
      const n = key ? Number(c[key] || 0) : Number(c.total || 0);
      const on = st.filterStatus === key;
      return `<button type="button" class="ltx-pill${on ? " is-active" : ""}" data-ltxs-pill="${esc(key)}">${esc(label)} <span class="ltx-pill-n">${n}</span></button>`;
    }).join("");
    box.querySelectorAll("[data-ltxs-pill]").forEach((btn) => {
      btn.addEventListener("click", () => {
        st.filterStatus = btn.dataset.ltxsPill || "";
        st.page = 1;
        renderPills();
        loadItems();
      });
    });
  }

  function renderItems(res) {
    const box = $("ltxs-items-box");
    if (!box) return;
    st.items = res.items || [];
    st.counts = res.counts || st.counts;
    renderPills();

    if (!st.items.length) {
      box.innerHTML = `<div class="empty-hint">当前筛选下没有条目。</div>`;
    } else {
      box.innerHTML = st.items.map(renderCard).join("");
      bindCardEvents(box);
    }

    const meta = $("ltxs-meta");
    if (meta) {
      meta.textContent = `共 ${res.total || 0} 条 · 第 ${res.page || 1} 页`;
    }
    const pager = $("ltxs-pager");
    if (pager) {
      const totalPages = Math.max(1, Math.ceil((res.total || 0) / (res.page_size || st.pageSize)));
      if (totalPages <= 1) {
        pager.hidden = true;
      } else {
        pager.hidden = false;
        pager.innerHTML =
          `<button type="button" class="btn btn-ghost btn-xs" id="ltxs-prev" ${st.page <= 1 ? "disabled" : ""}>上一页</button>` +
          `<span class="ltx-pager-info">${st.page} / ${totalPages}</span>` +
          `<button type="button" class="btn btn-ghost btn-xs" id="ltxs-next" ${st.page >= totalPages ? "disabled" : ""}>下一页</button>`;
        if ($("ltxs-prev")) $("ltxs-prev").onclick = () => { if (st.page > 1) { st.page--; loadItems(); } };
        if ($("ltxs-next")) $("ltxs-next").onclick = () => { if (st.page < totalPages) { st.page++; loadItems(); } };
      }
    }
  }

  function renderCard(it) {
    const id = esc(it.id);
    const dec = it.decision || {};
    const probe = it.probe || {};
    const frames = it.frames || [];
    const corners = it.corners || [];
    const statusText = STATUS_LABELS[it.status] || it.status;
    const badgeCls =
      it.status === "submitted" ? "ok" :
      it.status === "failed" ? "bad" :
      (it.status === "ready_review" || it.status === "queued_submit" || it.status === "submitting") ? "warn" : "";

    const probeText = probe.width
      ? `${probe.width}×${probe.height} · ${probe.fps || "?"}fps`
      : "未探测";

    const frameHtml = frames.length
      ? `<div class="ltx-submit-frames" data-mode="frames">` +
        frames.map((f, idx) =>
          `<button type="button" class="ltx-submit-frame-btn" data-zoom="/api/ltx/submit/frame/${id}/${esc(f)}" data-title="${esc(it.fanhao || it.id)} · 第 ${idx + 1} 帧">` +
          `<img loading="lazy" src="/api/ltx/submit/frame/${id}/${esc(f)}" alt="frame ${idx + 1}">` +
          `</button>`
        ).join("") +
        `</div>` +
        (corners.length
          ? `<div class="ltx-submit-corners" hidden>` +
            corners.map((c) => {
              const label = c.includes("_tl") ? "左上" : c.includes("_tr") ? "右上" : c.includes("_bl") ? "左下" : "右下";
              return `<button type="button" class="ltx-submit-frame-btn" data-zoom="/api/ltx/submit/frame/${id}/${esc(c)}" data-title="${esc(it.fanhao || it.id)} · ${label}角">` +
                `<img loading="lazy" src="/api/ltx/submit/frame/${id}/${esc(c)}" alt="${label}"><span>${label}</span></button>`;
            }).join("") +
            `</div>`
          : "")
      : `<div class="ltx-submit-no-frames">${it.status === "previewing" ? "正在离线并抽取关键帧…" : "暂无抽帧"}</div>`;

    const insp = it.inspect || {};
    const inspHtml = insp.summary
      ? `<div class="ltx-submit-inspect${insp.has_98t_watermark ? " is-warn" : (insp.ok ? " is-ok" : "")}">${esc(insp.summary)}</div>`
      : "";

    const canDecide = it.status === "ready_review" || it.status === "failed";
    const controls = canDecide
      ? `<div class="ltx-submit-flags">
           <label class="skill-check"><input type="checkbox" class="js-4k" ${dec.is_4k ? "checked" : ""}><span>4K</span></label>
           <label class="skill-check"><input type="checkbox" class="js-60" ${dec.is_60fps ? "checked" : ""}><span>60帧</span></label>
           <label class="skill-check"><input type="checkbox" class="js-cnsub" ${dec.is_cn_sub ? "checked" : ""}><span>中字</span></label>
           <input type="text" class="js-wm ltx-submit-mini-input" placeholder="自定义水印(选填)" value="${esc(dec.custom_watermark || "")}">
           <input type="text" class="js-rm ltx-submit-mini-input" placeholder="备注(选填)" value="${esc(dec.remark || "")}">
         </div>
         <div class="ltx-submit-ops">
           <button type="button" class="btn btn-primary btn-xs" data-act="submit_none">✅ 无水印投稿</button>
           <button type="button" class="btn btn-ghost btn-xs" data-act="submit_custom">🏷️ 自定义水印</button>
           <button type="button" class="btn btn-ghost btn-xs" data-act="skip_98t">🌸 98T跳过</button>
           <button type="button" class="btn btn-ghost btn-xs" data-act="ignore">⏭️ 忽略</button>
         </div>`
      : `<div class="ltx-submit-ops">
           ${it.status === "failed" ? `<button type="button" class="btn btn-primary btn-xs" data-retry="1">🔁 重试</button>` : ""}
           <button type="button" class="btn btn-ghost btn-xs" data-del="1">🗑️ 删除</button>
         </div>`;

    return `
      <article class="ltx-submit-card" data-item-id="${id}">
        <header class="ltx-submit-card-head">
          <div class="ltx-submit-card-title">
            <strong class="ltx-fanhao">${esc(it.fanhao || it.id.slice(0, 8))}</strong>
            <span class="ltx-badge ${badgeCls}">${esc(statusText)}</span>
            <span class="ltx-submit-size">${esc(fmtSize(it.size))} · ${esc(probeText)}</span>
          </div>
          <div class="ltx-submit-card-links">
            ${corners.length ? `<button type="button" class="btn btn-ghost btn-xs js-toggle-corners">🔍 四角放大</button>` : ""}
            ${it.javdb_url ? `<a class="btn btn-ghost btn-xs" href="${esc(it.javdb_url)}" target="_blank" rel="noopener">JavDB ↗</a>` : ""}
          </div>
        </header>
        <div class="ltx-submit-fname" title="${esc(it.raw_filename || it.filename)}">${esc(it.filename || it.title || "")}</div>
        ${inspHtml}
        ${it.error ? `<div class="ltx-submit-err">${esc(it.error)}</div>` : ""}
        ${frameHtml}
        ${controls}
      </article>`;
  }

  function bindCardEvents(root) {
    root.querySelectorAll(".ltx-submit-card").forEach((card) => {
      const id = card.dataset.itemId;
      const toggleBtn = card.querySelector(".js-toggle-corners");
      if (toggleBtn) {
        toggleBtn.addEventListener("click", () => {
          const f = card.querySelector(".ltx-submit-frames");
          const c = card.querySelector(".ltx-submit-corners");
          if (!f || !c) return;
          const showCorners = c.hidden;
          c.hidden = !showCorners;
          f.hidden = showCorners;
          toggleBtn.textContent = showCorners ? "🖼️ 四帧全览" : "🔍 四角放大";
        });
      }
      card.querySelectorAll("[data-zoom]").forEach((btn) => {
        btn.addEventListener("click", () => openLightbox(btn.dataset.zoom, btn.dataset.title || "抽帧预览"));
      });
      card.querySelectorAll("[data-act]").forEach((btn) => {
        btn.addEventListener("click", () => submitDecision(id, btn.dataset.act, card));
      });
      const retryBtn = card.querySelector("[data-retry]");
      if (retryBtn) {
        retryBtn.addEventListener("click", async () => {
          const { okHttp, data } = await api(`/api/ltx/submit/items/${encodeURIComponent(id)}/retry`, { method: "POST", body: "{}" });
          if (okHttp && data.ok) {
            showToast("已重新入队");
            loadItems();
          } else {
            showToast("重试失败: " + (data.error || ""));
          }
        });
      }
      const delBtn = card.querySelector("[data-del]");
      if (delBtn) {
        delBtn.addEventListener("click", async () => {
          if (!confirm("确认删除这条投稿队列记录吗？")) return;
          const { okHttp, data } = await api(`/api/ltx/submit/items/${encodeURIComponent(id)}`, { method: "DELETE" });
          if (okHttp && data.ok) {
            showToast("已删除");
            loadItems();
          } else {
            showToast("删除失败: " + (data.error || ""));
          }
        });
      }
    });
  }

  async function submitDecision(id, action, card) {
    const payload = {
      action,
      is_4k: !!(card && card.querySelector(".js-4k") && card.querySelector(".js-4k").checked),
      is_60fps: !!(card && card.querySelector(".js-60") && card.querySelector(".js-60").checked),
      is_cn_sub: !!(card && card.querySelector(".js-cnsub") && card.querySelector(".js-cnsub").checked),
      custom_watermark: card && card.querySelector(".js-wm") ? card.querySelector(".js-wm").value.trim() : "",
      remark: card && card.querySelector(".js-rm") ? card.querySelector(".js-rm").value.trim() : "",
    };
    const { okHttp, data } = await api(`/api/ltx/submit/items/${encodeURIComponent(id)}/decide`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (okHttp && data.ok) {
      showToast(action === "skip_98t" ? "已标记 98T 跳过" : action === "ignore" ? "已忽略" : "已加入投稿队列");
      loadItems();
      loadStatus(false);
    } else {
      showToast("操作失败: " + (data.error || ""));
    }
  }

  async function loadStatus(probeTg) {
    const q = probeTg ? "?probe_tg=1" : "";
    const { okHttp, data } = await api("/api/ltx/submit/status" + q);
    if (okHttp && data.ok) renderStatus(data);
  }

  async function loadItems() {
    const params = new URLSearchParams({
      status: st.filterStatus,
      q: st.search,
      page: String(st.page),
      page_size: String(st.pageSize),
    });
    const { okHttp, data } = await api("/api/ltx/submit/items?" + params.toString());
    if (okHttp && data.ok) renderItems(data);
  }

  function formPayload() {
    return {
      TG_API_ID: ($("ltxs-tg-api-id") && $("ltxs-tg-api-id").value.trim()) || "",
      TG_API_HASH: ($("ltxs-tg-api-hash") && $("ltxs-tg-api-hash").value.trim()) || "",
      TG_BOT_USERNAME: ($("ltxs-tg-bot") && $("ltxs-tg-bot").value.trim()) || "",
      PROXY_URL: ($("ltxs-proxy-url") && $("ltxs-proxy-url").value.trim()) || "",
      CD2_BASE: ($("ltxs-cd2-base") && $("ltxs-cd2-base").value.trim()) || "",
      CD2_OFFLINE_DIR: ($("ltxs-cd2-dir") && $("ltxs-cd2-dir").value.trim()) || "",
      CD2_USER: ($("ltxs-cd2-user") && $("ltxs-cd2-user").value.trim()) || "",
      CD2_PASS: ($("ltxs-cd2-pass") && $("ltxs-cd2-pass").value) || "",
      CD2_TOKEN: ($("ltxs-cd2-token") && $("ltxs-cd2-token").value.trim()) || "",
      OFFLINE_WAIT_SECONDS: Number(($("ltxs-offline-wait") && $("ltxs-offline-wait").value) || 180),
      AUTO_CLEAN_OFFLINE: !!($("ltxs-auto-clean") && $("ltxs-auto-clean").checked),
      JAVDB_BASE: ($("ltxs-javdb-base") && $("ltxs-javdb-base").value.trim()) || "https://javdb.com",
      JAVDB_CRON: ($("ltxs-javdb-cron") && $("ltxs-javdb-cron").value.trim()) || "",
      JAVDB_MAX_PAGES: Number(($("ltxs-javdb-pages") && $("ltxs-javdb-pages").value) || 3),
      EXCLUDE_KEYWORDS: ($("ltxs-exclude-kw") && $("ltxs-exclude-kw").value) || "",
      JAVDB_ENTRY_URLS: ($("ltxs-javdb-entries") && $("ltxs-javdb-entries").value) || "",
      JAVDB_COOKIE: ($("ltxs-javdb-cookie") && $("ltxs-javdb-cookie").value.trim()) || "",
      STEP_DELAY_MIN: Number(($("ltxs-delay-min") && $("ltxs-delay-min").value) || 1.5),
      STEP_DELAY_MAX: Number(($("ltxs-delay-max") && $("ltxs-delay-max").value) || 3.0),
      SUBMIT_GAP_SEC: Number(($("ltxs-submit-gap") && $("ltxs-submit-gap").value) || 20),
      DAILY_LIMIT: Number(($("ltxs-daily-limit") && $("ltxs-daily-limit").value) || 30),
      DRY_RUN: !!($("ltxs-dry-run") && $("ltxs-dry-run").checked),
      SUBMIT_MODE: ($("ltxs-submit-mode") && $("ltxs-submit-mode").value) || "manual",
      VLM_API_BASE: ($("ltxs-vlm-base") && $("ltxs-vlm-base").value.trim()) || "",
      VLM_API_KEY: ($("ltxs-vlm-key") && $("ltxs-vlm-key").value.trim()) || "",
      VLM_MODEL: ($("ltxs-vlm-model") && $("ltxs-vlm-model").value.trim()) || "",
      ENABLED: !!($("ltxs-enabled") && $("ltxs-enabled").checked),
    };
  }

  async function loadConfig(opts) {
    const { okHttp, data } = await api("/api/ltx/submit/config");
    if (!okHttp || !data.ok) return;
    st.cfgLoaded = true;
    const c = data.config || {};
    const setVal = (id, v) => { if ($(id)) $(id).value = v == null ? "" : String(v); };
    const setChk = (id, v) => { if ($(id)) $(id).checked = !!v; };

    setVal("ltxs-tg-api-id", c.TG_API_ID);
    setVal("ltxs-tg-api-hash", c.TG_API_HASH);
    setVal("ltxs-tg-bot", c.TG_BOT_USERNAME ? "@" + c.TG_BOT_USERNAME : "");
    setVal("ltxs-proxy-url", c.PROXY_URL);
    setVal("ltxs-cd2-base", c.CD2_BASE);
    setVal("ltxs-cd2-dir", c.CD2_OFFLINE_DIR);
    setVal("ltxs-cd2-user", c.CD2_USER);
    setVal("ltxs-cd2-pass", c.CD2_PASS);
    setVal("ltxs-cd2-token", c.CD2_TOKEN);
    setVal("ltxs-offline-wait", c.OFFLINE_WAIT_SECONDS);
    setChk("ltxs-auto-clean", c.AUTO_CLEAN_OFFLINE);
    setVal("ltxs-javdb-base", c.JAVDB_BASE);
    setVal("ltxs-javdb-cron", c.JAVDB_CRON);
    setVal("ltxs-javdb-pages", c.JAVDB_MAX_PAGES);
    setVal("ltxs-exclude-kw", (c.EXCLUDE_KEYWORDS || []).join(", "));
    setVal("ltxs-javdb-entries", (c.JAVDB_ENTRY_URLS || []).join("\n"));
    setVal("ltxs-javdb-cookie", c.JAVDB_COOKIE);
    setVal("ltxs-delay-min", c.STEP_DELAY_MIN);
    setVal("ltxs-delay-max", c.STEP_DELAY_MAX);
    setVal("ltxs-submit-gap", c.SUBMIT_GAP_SEC);
    setVal("ltxs-daily-limit", c.DAILY_LIMIT);
    setChk("ltxs-dry-run", c.DRY_RUN);
    setVal("ltxs-submit-mode", c.SUBMIT_MODE || "manual");
    setVal("ltxs-vlm-base", c.VLM_API_BASE);
    setVal("ltxs-vlm-key", c.VLM_API_KEY);
    setVal("ltxs-vlm-model", c.VLM_MODEL);
    setChk("ltxs-enabled", c.ENABLED);

    if ($("ltxs-mount-preview")) {
      $("ltxs-mount-preview").textContent = data.resolved_mount_dir
        ? "本地挂载抽帧目录：" + data.resolved_mount_dir
        : "本地挂载抽帧目录：尚未配置（基于网盘根目录 " + (data.mount_base || "") + "）";
    }
    if (!(opts && opts.skipTgRender)) {
      renderTgState(data.tg, { fromSnapshotOnly: true });
    }
  }

  async function saveConfig() {
    setMsg("ltxs-save-msg", "保存中…", "");
    const { okHttp, data } = await api("/api/ltx/submit/config", {
      method: "POST",
      body: JSON.stringify(formPayload()),
    });
    if (okHttp && data.ok) {
      setMsg("ltxs-save-msg", "已保存", "ok");
      if ($("ltxs-mount-preview")) {
        $("ltxs-mount-preview").textContent = data.resolved_mount_dir
          ? "本地挂载抽帧目录：" + data.resolved_mount_dir
          : "本地挂载抽帧目录：尚未配置";
      }
      loadStatus(false);
    } else {
      setMsg("ltxs-save-msg", data.error || "保存失败", "err");
    }
  }

  function startQrPoll() {
    if (st.qrTimer) return;
    st.qrTimer = setInterval(() => loadStatus(false), 2000);
  }

  function stopQrPoll() {
    if (st.qrTimer) {
      clearInterval(st.qrTimer);
      st.qrTimer = null;
    }
  }

  function startPoll() {
    if (st.pollTimer) return;
    st.pollTimer = setInterval(() => {
      if (!st.active) return;
      loadStatus(false);
      if (st.subView === "queue") loadItems();
    }, 5000);
  }

  function stopPoll() {
    if (st.pollTimer) {
      clearInterval(st.pollTimer);
      st.pollTimer = null;
    }
    stopQrPoll();
  }

  function openLightbox(src, title) {
    if ($("ltxs-lightbox-title")) $("ltxs-lightbox-title").textContent = title || "抽帧预览";
    if ($("ltxs-lightbox-img")) $("ltxs-lightbox-img").src = src;
    if ($("ltxs-lightbox")) $("ltxs-lightbox").hidden = false;
  }

  function closeLightbox() {
    if ($("ltxs-lightbox")) $("ltxs-lightbox").hidden = true;
    if ($("ltxs-lightbox-img")) $("ltxs-lightbox-img").src = "";
  }

  function openImport() {
    setMsg("ltxs-import-msg", "", "");
    if ($("ltxs-import-modal")) $("ltxs-import-modal").hidden = false;
    if ($("ltxs-import-url")) $("ltxs-import-url").focus();
  }

  function closeImport() {
    if ($("ltxs-import-modal")) $("ltxs-import-modal").hidden = true;
  }

  function bindEvents() {
    document.querySelectorAll("[data-ltxs-view]").forEach((btn) => {
      btn.addEventListener("click", () => switchSubView(btn.dataset.ltxsView));
    });
    if ($("ltxs-save-btn")) $("ltxs-save-btn").addEventListener("click", saveConfig);
    if ($("ltxs-refresh-btn")) $("ltxs-refresh-btn").addEventListener("click", () => { loadStatus(false); loadItems(); });
    if ($("ltxs-search")) {
      let t = null;
      $("ltxs-search").addEventListener("input", () => {
        clearTimeout(t);
        t = setTimeout(() => {
          st.search = $("ltxs-search").value.trim();
          st.page = 1;
          loadItems();
        }, 250);
      });
    }
    if ($("ltxs-crawl-btn")) {
      $("ltxs-crawl-btn").addEventListener("click", async () => {
        const { okHttp, data } = await api("/api/ltx/submit/crawl", { method: "POST", body: JSON.stringify({}) });
        showToast(okHttp && data.ok ? "已启动 JavDB 巡检" : (data.error || "巡检启动失败"));
        loadStatus(false);
      });
    }
    if ($("ltxs-pause-btn")) {
      $("ltxs-pause-btn").addEventListener("click", async () => {
        const url = st.paused ? "/api/ltx/submit/resume" : "/api/ltx/submit/pause";
        const { okHttp, data } = await api(url, { method: "POST", body: JSON.stringify({}) });
        if (okHttp && data.ok) {
          showToast(st.paused ? "已恢复队列" : "已暂停队列");
          loadStatus(false);
        }
      });
    }

    // TG 登录
    if ($("ltxs-tg-qr-btn")) {
      $("ltxs-tg-qr-btn").addEventListener("click", async () => {
        setMsg("ltxs-tg-status-msg", "正在生成二维码…", "");
        const { okHttp, data } = await api("/api/ltx/submit/tg/qr", { method: "POST", body: JSON.stringify(formPayload()) });
        if (okHttp && data.ok) renderTgState(data.tg);
        else setMsg("ltxs-tg-status-msg", data.error || "生成二维码失败", "err");
      });
    }
    if ($("ltxs-tg-phone-btn")) {
      $("ltxs-tg-phone-btn").addEventListener("click", async () => {
        const payload = formPayload();
        payload.phone = ($("ltxs-tg-phone") && $("ltxs-tg-phone").value.trim()) || "";
        const { okHttp, data } = await api("/api/ltx/submit/tg/phone", { method: "POST", body: JSON.stringify(payload) });
        if (okHttp && data.ok) renderTgState(data.tg);
        else setMsg("ltxs-tg-status-msg", data.error || "发送验证码失败", "err");
      });
    }
    if ($("ltxs-tg-code-btn")) {
      $("ltxs-tg-code-btn").addEventListener("click", async () => {
        const payload = formPayload();
        payload.code = ($("ltxs-tg-code") && $("ltxs-tg-code").value.trim()) || "";
        const { okHttp, data } = await api("/api/ltx/submit/tg/code", { method: "POST", body: JSON.stringify(payload) });
        if (okHttp && data.ok) renderTgState(data.tg);
        else setMsg("ltxs-tg-status-msg", data.error || "验证失败", "err");
      });
    }
    if ($("ltxs-tg-2fa-btn")) {
      $("ltxs-tg-2fa-btn").addEventListener("click", async () => {
        const payload = formPayload();
        payload.password = ($("ltxs-tg-2fa") && $("ltxs-tg-2fa").value) || "";
        const { okHttp, data } = await api("/api/ltx/submit/tg/2fa", { method: "POST", body: JSON.stringify(payload) });
        if (okHttp && data.ok) renderTgState(data.tg);
        else setMsg("ltxs-tg-status-msg", data.error || "2FA 验证失败", "err");
      });
    }
    if ($("ltxs-tg-logout-btn")) {
      $("ltxs-tg-logout-btn").addEventListener("click", async () => {
        if (!confirm("确定退出 Telegram 登录并删除本地会话吗？")) return;
        const { okHttp, data } = await api("/api/ltx/submit/tg/logout", { method: "POST", body: "{}" });
        if (okHttp && data.ok) renderTgState(data.tg);
      });
    }

    // CD2 自检
    if ($("ltxs-cd2-test-btn")) {
      $("ltxs-cd2-test-btn").addEventListener("click", async () => {
        setMsg("ltxs-cd2-msg", "测试中…", "");
        const { okHttp, data } = await api("/api/ltx/submit/cd2/test", { method: "POST", body: JSON.stringify(formPayload()) });
        if (okHttp && data.ok) {
          const r = data.result || {};
          setMsg("ltxs-cd2-msg", `成功（目录可读写，配额 ${r.quota || 0}）`, "ok");
        } else {
          setMsg("ltxs-cd2-msg", data.error || "测试失败", "err");
        }
      });
    }

    // 自动识图引擎自检
    if ($("ltxs-inspector-test-btn")) {
      $("ltxs-inspector-test-btn").addEventListener("click", async () => {
        setMsg("ltxs-inspector-msg", "测试中…", "");
        const { okHttp, data } = await api("/api/ltx/submit/inspector/test", { method: "POST", body: JSON.stringify(formPayload()) });
        const r = (data && data.result) || {};
        const ocrTxt = r.ocr_ok ? "OCR 就绪" : `OCR 不可用(${r.ocr_error || ""})`;
        const vlmTxt = r.vlm_configured ? `VLM: ${r.vlm_message || ""}` : "VLM 未配置";
        if (okHttp && data.ok) {
          setMsg("ltxs-inspector-msg", `${ocrTxt} · ${vlmTxt}`, "ok");
        } else {
          setMsg("ltxs-inspector-msg", `${ocrTxt} · ${vlmTxt}`, "err");
        }
      });
    }

    // 补录弹窗
    if ($("ltxs-import-btn")) $("ltxs-import-btn").addEventListener("click", openImport);
    if ($("ltxs-import-close")) $("ltxs-import-close").addEventListener("click", closeImport);
    if ($("ltxs-import-cancel")) $("ltxs-import-cancel").addEventListener("click", closeImport);
    if ($("ltxs-import-confirm")) {
      $("ltxs-import-confirm").addEventListener("click", async () => {
        const url = ($("ltxs-import-url") && $("ltxs-import-url").value.trim()) || "";
        setMsg("ltxs-import-msg", "抓取中…", "");
        const { okHttp, data } = await api("/api/ltx/submit/import_url", { method: "POST", body: JSON.stringify({ url }) });
        if (okHttp && data.ok) {
          setMsg("ltxs-import-msg", data.message || "已导入", "ok");
          showToast(data.message || "导入成功");
          loadItems();
          loadStatus(false);
          if (data.added > 0) setTimeout(closeImport, 600);
        } else {
          setMsg("ltxs-import-msg", data.error || "导入失败", "err");
        }
      });
    }

    // 灯箱
    if ($("ltxs-lightbox-close")) $("ltxs-lightbox-close").addEventListener("click", closeLightbox);
    if ($("ltxs-lightbox")) {
      $("ltxs-lightbox").addEventListener("click", (e) => {
        if (e.target === $("ltxs-lightbox")) closeLightbox();
      });
    }

    // 审图快捷键：1=无水印投稿, 2=98T跳过, 3=忽略
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeLightbox();
        closeImport();
        return;
      }
      if (!st.active || st.subView !== "queue" || st.filterStatus !== "ready_review") return;
      const tag = (e.target && e.target.tagName) || "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (!$("ltxs-lightbox").hidden || !$("ltxs-import-modal").hidden) return;
      const firstCard = document.querySelector("#ltxs-items-box .ltx-submit-card[data-item-id]");
      if (!firstCard) return;
      const id = firstCard.dataset.itemId;
      if (e.key === "1") submitDecision(id, "submit_none", firstCard);
      else if (e.key === "2") submitDecision(id, "skip_98t", firstCard);
      else if (e.key === "3") submitDecision(id, "ignore", firstCard);
    });
  }

  window.LtxSubmit = {
    onTabChange(active) {
      st.active = !!active;
      if (st.active) {
        if (!st.cfgLoaded) loadConfig();
        loadStatus(true);
        loadItems();
        startPoll();
      } else {
        stopPoll();
      }
    },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  } else {
    bindEvents();
  }
})();
