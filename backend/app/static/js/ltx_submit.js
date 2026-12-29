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
    lastTotal: 0,
    items: [],
    counts: {},
    fanhaoStats: {},
    sehuatangBase: "https://www.sehuatang.net",
    fhModalSearch: "",
    fhModalReason: "",
    fhModalPage: 1,
    paused: false,
    crawlActive: false,
    pollTimer: null,
    qrTimer: null,
    cfgLoaded: false,
    tgAuthorized: false,
  };

  function currentPageSize() {
    return st.filterStatus === "ready_review" ? 12 : 50;
  }

  function pillLabel(key) {
    const hit = PILLS.find(([k]) => k === key);
    return hit ? hit[1] : (key || "全部");
  }

  function fmtTimeShort(ts) {
    const n = Number(ts || 0);
    if (!n) return "-";
    const d = new Date(n * 1000);
    const p = (x) => String(x).padStart(2, "0");
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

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

  function buildSehuatangSearchUrl(fanhao) {
    const base = String(st.sehuatangBase || "https://www.sehuatang.net").trim().replace(/\/+$/, "") || "https://www.sehuatang.net";
    const kw = String(fanhao || "").trim();
    if (!kw) return `${base}/search.php?mod=forum`;
    return `${base}/search.php?mod=forum&srchtxt=${encodeURIComponent(kw)}&searchsubmit=yes`;
  }

  function numVal(id, def) {
    const el = $(id);
    if (!el) return def;
    const raw = String(el.value == null ? "" : el.value).trim();
    if (raw === "") return def;
    const n = Number(raw);
    return Number.isFinite(n) ? Math.max(0, n) : def;
  }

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
    if (data.fanhao_stats) st.fanhaoStats = data.fanhao_stats;
    if (data.sehuatang_base) st.sehuatangBase = data.sehuatang_base;
    const wk = data.worker || {};
    st.paused = !!wk.paused;
    st.crawlActive = !!(wk.crawl_active || wk.crawling);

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
      const ds = wk.daily_submitted || 0;
      const dl = Number(wk.daily_limit != null ? wk.daily_limit : 30);
      dailyBadge.textContent = dl > 0
        ? `今日 ${ds}/${dl}` + (wk.auto_stopped_by_limit ? " (已停)" : "")
        : `今日 ${ds}/不限`;
      dailyBadge.className = "ltx-badge" + (wk.daily_limit_reached ? " warn" : "");
    }
    const offDailyBadge = $("ltxs-offline-daily-badge");
    if (offDailyBadge) {
      const osCnt = wk.daily_offlined || 0;
      const ol = Number(wk.daily_offline_limit || 0);
      offDailyBadge.textContent = ol > 0
        ? `今日离线 ${osCnt}/${ol}` + (wk.stopped_by_offline_limit ? " (已停)" : "")
        : `今日离线 ${osCnt}/不限`;
      offDailyBadge.className = "ltx-badge" + (wk.daily_offline_limit_reached ? " warn" : "");
    }
    const fhBadge = $("ltxs-fanhao-badge");
    if (fhBadge) {
      const fs = st.fanhaoStats || {};
      fhBadge.textContent = `已记录番号 ${fs.total || 0}`;
      fhBadge.title = `点击管理已记录番号 · 投稿成功 ${fs.submitted || 0} · 已存在资源 ${fs.exists || 0} · 手动标记 ${fs.manual || 0}`;
    }
    const actEl = $("ltxs-worker-action");
    if (actEl) {
      if (wk.crawling) {
        actEl.textContent = "正在巡检 JavDB（获取下一条）…";
      } else if (wk.crawl_active && wk.action && wk.action !== "空闲") {
        actEl.textContent = wk.action.includes("下一条") ? wk.action : `${wk.action} · 巡检等待下一条`;
      } else {
        actEl.textContent = wk.action || "空闲";
      }
    }
    const crawlBtn = $("ltxs-crawl-btn");
    if (crawlBtn) {
      crawlBtn.textContent = st.crawlActive ? "⏹️ 停止巡检" : "🔍 立即巡检";
      crawlBtn.className = st.crawlActive ? "btn btn-danger btn-sm" : "btn btn-primary btn-sm";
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
      } else if (wk.stopped_by_offline_limit) {
        alertEl.textContent = `🛑 已达今日离线上限（${wk.daily_offlined || 0}/${wk.daily_offline_limit || 0}），离线抽帧与巡检已自动停止；次日零点自动恢复，或调高上限（0 为不限）保存后继续。`;
        alertEl.hidden = false;
      } else if (wk.auto_stopped_by_limit) {
        alertEl.textContent = `🛑 已达今日投稿上限（${wk.daily_submitted || 0}/${wk.daily_limit || 30}），全自动投稿已自动停止；次日零点自动恢复，或调高上限保存后继续。`;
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
    st.lastTotal = Number(res.total || 0);
    renderPills();

    const isReview = st.filterStatus === "ready_review";
    if ($("ltxs-shortcuts-tip")) {
      $("ltxs-shortcuts-tip").hidden = !isReview;
    }
    box.className = isReview ? "ltx-submit-grid" : "ltx-submit-list";

    if (!st.items.length) {
      box.innerHTML = `<div class="empty-hint">当前筛选下没有条目。</div>`;
    } else {
      box.innerHTML = isReview
        ? st.items.map(renderCard).join("")
        : st.items.map(renderListRow).join("");
      bindItemEvents(box);
    }

    const ps = res.page_size || currentPageSize();
    const meta = $("ltxs-meta");
    if (meta) {
      meta.textContent = `共 ${st.lastTotal} 条 · 第 ${res.page || 1} 页`;
    }
    const pager = $("ltxs-pager");
    if (pager) {
      const totalPages = Math.max(1, Math.ceil(st.lastTotal / ps));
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

  function statusBadgeCls(status) {
    if (status === "submitted") return "ok";
    if (status === "failed") return "bad";
    if (status === "ready_review" || status === "queued_submit" || status === "submitting") return "warn";
    return "";
  }

  function renderCard(it) {
    const id = esc(it.id);
    const dec = it.decision || {};
    const probe = it.probe || {};
    const frames = it.frames || [];
    const corners = it.corners || [];
    const statusText = STATUS_LABELS[it.status] || it.status;
    const badgeCls = statusBadgeCls(it.status);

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

    const rawBytes = Number(it.size || 0);
    const sizeTip = rawBytes ? `${fmtSize(rawBytes)}（${rawBytes} B）` : "-";
    const subTypeVal = (dec.sub_type === "hard" || dec.sub_type === "soft" || dec.sub_type === "none")
      ? dec.sub_type
      : (probe.has_cn_sub_stream ? "soft" : (dec.is_cn_sub ? "hard" : "none"));
    const shtUrlVal = dec.sehuatang_url || it.sehuatang_url || "";
    const shtTitleVal = it.sehuatang_title || "";
    const ed2kText = it.ed2k || "";

    const ed2kHtml = ed2kText
      ? `<div class="ltx-submit-ed2k-box">
           <code class="ltx-submit-ed2k-text" title="${esc(ed2kText)}">${esc(ed2kText)}</code>
           <button type="button" class="btn btn-ghost btn-xs js-copy-ed2k" data-ed2k="${esc(ed2kText)}">📋 复制ED2K</button>
         </div>`
      : "";

    const shtSearchUrl = buildSehuatangSearchUrl(it.fanhao || "");
    const shtRowHtml = `<div class="ltx-submit-sht-row">
        <input type="text" class="js-sht-url ltx-submit-mini-input ctl-sm mono" placeholder="色花堂帖子链接（手动输入即保存）" value="${esc(shtUrlVal)}" data-saved-val="${esc(shtUrlVal)}">
        <span class="ltx-submit-sht-saved js-sht-save-state"></span>
        <a class="btn btn-ghost btn-sm js-search-sht" href="${esc(shtSearchUrl)}" target="_blank" rel="noopener" title="在新标签页打开 98 堂搜索该番号">🔍 搜98堂</a>
        <a class="btn btn-ghost btn-sm js-sht-open" href="${esc(shtUrlVal || "#")}" target="_blank" rel="noopener" title="${esc(shtTitleVal || shtUrlVal)}"${shtUrlVal ? "" : " hidden"}>帖子 ↗</a>
      </div>` +
      (shtTitleVal ? `<div class="ltx-submit-sht-title" title="${esc(shtTitleVal)}">🌸 ${esc(shtTitleVal)}</div>` : "");

    const canDecide = it.status === "ready_review" || it.status === "failed";
    const controls = canDecide
      ? `${shtRowHtml}
         <div class="ltx-submit-flags">
           <label class="skill-check"><input type="checkbox" class="js-4k" ${dec.is_4k ? "checked" : ""}><span>4K</span></label>
           <label class="skill-check"><input type="checkbox" class="js-60" ${dec.is_60fps ? "checked" : ""}><span>60帧</span></label>
           <select class="js-sub-type ltx-submit-sub-select ctl-sm" aria-label="字幕类型">
             <option value="none"${subTypeVal === "none" ? " selected" : ""}>无字幕</option>
             <option value="hard"${subTypeVal === "hard" ? " selected" : ""}>硬字幕</option>
             <option value="soft"${subTypeVal === "soft" ? " selected" : ""}>软字幕</option>
           </select>
           <input type="text" class="js-wm ltx-submit-mini-input ctl-sm" placeholder="自定义水印(选填)" value="${esc(dec.custom_watermark || "")}">
           <input type="text" class="js-rm ltx-submit-mini-input ctl-sm" placeholder="备注(选填)" value="${esc(dec.remark || "")}">
         </div>
         <div class="ltx-submit-ops">
           <button type="button" class="btn btn-primary btn-sm" data-act="submit_none">✅ 无水印投稿</button>
           <button type="button" class="btn btn-ghost btn-sm" data-act="submit_98t">🌸 98T色花堂投稿</button>
           <button type="button" class="btn btn-ghost btn-sm" data-act="submit_custom">🏷️ 自定义水印</button>
           <button type="button" class="btn btn-subtle btn-sm" data-act="skip_98t">⏭️ 98T跳过</button>
           <button type="button" class="btn btn-subtle btn-sm" data-act="ignore">忽略</button>
           ${it.status === "failed" ? `<button type="button" class="btn btn-subtle btn-sm" data-retry="1">🔁 重试</button>` : ""}
           <button type="button" class="btn btn-subtle btn-sm" data-del="1">删除</button>
         </div>`
      : `<div class="ltx-submit-ops">
           ${it.status === "failed" ? `<button type="button" class="btn btn-primary btn-sm" data-retry="1">🔁 重试</button>` : ""}
           <button type="button" class="btn btn-subtle btn-sm" data-del="1">删除</button>
         </div>`;

    return `
      <article class="ltx-submit-card" data-item-id="${id}">
        <header class="ltx-submit-card-head">
          <div class="ltx-submit-card-title">
            <strong class="ltx-fanhao">${esc(it.fanhao || it.id.slice(0, 8))}</strong>
            <span class="ltx-badge ${badgeCls}">${esc(statusText)}</span>
            <span class="ltx-submit-size" title="${esc(sizeTip)}">${esc(fmtSize(it.size))} · ${esc(probeText)}</span>
          </div>
          <div class="ltx-submit-card-links">
            ${corners.length ? `<button type="button" class="btn btn-ghost btn-xs js-toggle-corners">🔍 四角放大</button>` : ""}
            ${it.javdb_url ? `<a class="btn btn-ghost btn-xs" href="${esc(it.javdb_url)}" target="_blank" rel="noopener">JavDB ↗</a>` : ""}
          </div>
        </header>
        <div class="ltx-submit-fname" title="${esc(it.raw_filename || it.filename)}">${esc(it.filename || it.title || "")}</div>
        ${ed2kHtml}
        ${inspHtml}
        ${it.error ? `<div class="ltx-submit-err">${esc(it.error)}</div>` : ""}
        ${frameHtml}
        ${controls}
      </article>`;
  }

  function renderListRow(it) {
    const id = esc(it.id);
    const dec = it.decision || {};
    const insp = it.inspect || {};
    const statusText = STATUS_LABELS[it.status] || it.status;
    const badgeCls = statusBadgeCls(it.status);
    const tags = [];
    if (it.status === "queued_submit" && Number(it.priority || 0) > 0) tags.push(`<span class="ltx-submit-tag is-priority">⚡ 插队</span>`);
    if (dec.source === "sehuatang" || dec.watermark === "98t") tags.push(`<span class="ltx-submit-tag">98T</span>`);
    if (dec.is_4k) tags.push(`<span class="ltx-submit-tag">4K</span>`);
    if (dec.is_60fps) tags.push(`<span class="ltx-submit-tag">60帧</span>`);
    if (dec.sub_type === "hard") tags.push(`<span class="ltx-submit-tag">硬字幕</span>`);
    else if (dec.sub_type === "soft") tags.push(`<span class="ltx-submit-tag">软字幕</span>`);
    else if (dec.is_cn_sub) tags.push(`<span class="ltx-submit-tag">中字</span>`);

    const noteText = it.error || insp.summary || it.bot_reply || "";
    const noteCls = it.error
      ? (it.status === "failed" ? " is-err" : " is-warn")
      : "";
    const ts = it.status === "submitted" && it.submitted_at ? it.submitted_at : (it.updated_at || it.created_at);

    const ops = [];
    if (it.status === "failed") {
      ops.push(`<button type="button" class="btn btn-primary btn-sm" data-retry="1">🔁 重试</button>`);
    } else if (it.status === "ready_review") {
      ops.push(`<button type="button" class="btn btn-ghost btn-sm" data-goto-review="1">👁️ 去审核</button>`);
    }
    ops.push(`<button type="button" class="btn btn-subtle btn-sm" data-del="1">删除</button>`);

    const shtLink = (dec.sehuatang_url || it.sehuatang_url)
      ? `<a class="ltx-submit-row-link" href="${esc(dec.sehuatang_url || it.sehuatang_url)}" target="_blank" rel="noopener" title="打开色花堂帖子">🌸</a>`
      : "";

    return `
      <div class="ltx-submit-row" data-item-id="${id}">
        <div class="ltx-submit-row-code">
          <strong class="ltx-fanhao" title="${esc(it.fanhao || it.id)}">${esc(it.fanhao || it.id.slice(0, 8))}</strong>
          ${it.javdb_url ? `<a class="ltx-submit-row-link" href="${esc(it.javdb_url)}" target="_blank" rel="noopener" title="打开 JavDB">↗</a>` : ""}
          ${shtLink}
        </div>
        <div class="ltx-submit-row-status"><span class="ltx-badge ${badgeCls}">${esc(statusText)}</span></div>
        <div class="ltx-submit-row-file">
          ${tags.join("")}
          <span class="ltx-submit-row-fname" title="${esc(it.raw_filename || it.filename || it.title || "")}">${esc(it.filename || it.title || "-")}</span>
          <span class="ltx-submit-row-size">${esc(fmtSize(it.size))}</span>
        </div>
        <div class="ltx-submit-row-note${noteCls}" title="${esc(noteText)}">${esc(noteText || "-")}</div>
        <div class="ltx-submit-row-time">${esc(fmtTimeShort(ts))}</div>
        <div class="ltx-submit-row-ops">${ops.join("")}</div>
      </div>`;
  }

  function bindItemEvents(root) {
    root.querySelectorAll("[data-item-id]").forEach((el) => {
      const id = el.dataset.itemId;
      const toggleBtn = el.querySelector(".js-toggle-corners");
      if (toggleBtn) {
        toggleBtn.addEventListener("click", () => {
          const f = el.querySelector(".ltx-submit-frames");
          const c = el.querySelector(".ltx-submit-corners");
          if (!f || !c) return;
          const showCorners = c.hidden;
          c.hidden = !showCorners;
          f.hidden = showCorners;
          toggleBtn.textContent = showCorners ? "🖼️ 四帧全览" : "🔍 四角放大";
        });
      }
      el.querySelectorAll("[data-zoom]").forEach((btn) => {
        btn.addEventListener("click", () => openLightbox(btn.dataset.zoom, btn.dataset.title || "抽帧预览"));
      });
      el.querySelectorAll("[data-act]").forEach((btn) => {
        btn.addEventListener("click", () => submitDecision(id, btn.dataset.act, el));
      });
      const copyEd2kBtn = el.querySelector(".js-copy-ed2k");
      if (copyEd2kBtn) {
        copyEd2kBtn.addEventListener("click", () => copyText(copyEd2kBtn.dataset.ed2k || "", "已复制 ED2K 链接"));
      }
      const shtInput = el.querySelector(".js-sht-url");
      if (shtInput) {
        const stateEl = el.querySelector(".js-sht-save-state");
        const openLink = el.querySelector(".js-sht-open");
        let saveTimer = null;
        let lastSaved = String(shtInput.dataset.savedVal || "").trim();
        let seq = 0;

        const syncOpenLink = (val) => {
          if (!openLink) return;
          if (val) {
            openLink.href = val;
            openLink.title = val;
            openLink.hidden = false;
          } else {
            openLink.href = "#";
            openLink.hidden = true;
          }
        };

        const doSaveSht = async () => {
          clearTimeout(saveTimer);
          const val = shtInput.value.trim();
          if (val === lastSaved) return;
          const mySeq = ++seq;
          if (stateEl) {
            stateEl.textContent = "保存中…";
            stateEl.className = "ltx-submit-sht-saved js-sht-save-state";
          }
          const { okHttp, data } = await api(`/api/ltx/submit/items/${encodeURIComponent(id)}/sehuatang_url`, {
            method: "POST",
            body: JSON.stringify({ sehuatang_url: val }),
          });
          if (mySeq !== seq) return;
          if (okHttp && data.ok) {
            lastSaved = val;
            shtInput.dataset.savedVal = val;
            syncOpenLink(val);
            if (stateEl) {
              stateEl.textContent = val ? "已保存" : "已清空";
              stateEl.className = "ltx-submit-sht-saved js-sht-save-state is-ok";
            }
          } else if (stateEl) {
            stateEl.textContent = "保存失败";
            stateEl.className = "ltx-submit-sht-saved js-sht-save-state is-err";
          }
        };

        shtInput.addEventListener("input", () => {
          syncOpenLink(shtInput.value.trim());
          clearTimeout(saveTimer);
          if (stateEl) {
            stateEl.textContent = "待保存…";
            stateEl.className = "ltx-submit-sht-saved js-sht-save-state";
          }
          saveTimer = setTimeout(doSaveSht, 400);
        });
        shtInput.addEventListener("change", doSaveSht);
        shtInput.addEventListener("blur", doSaveSht);
      }
      const gotoBtn = el.querySelector("[data-goto-review]");
      if (gotoBtn) {
        gotoBtn.addEventListener("click", () => {
          st.filterStatus = "ready_review";
          st.page = 1;
          renderPills();
          loadItems();
        });
      }
      const retryBtn = el.querySelector("[data-retry]");
      if (retryBtn) {
        retryBtn.addEventListener("click", async () => {
          const { okHttp, data } = await api(`/api/ltx/submit/items/${encodeURIComponent(id)}/retry`, { method: "POST", body: "{}" });
          if (okHttp && data.ok) {
            showToast("已重新入队");
            loadItems();
            loadStatus(false);
          } else {
            showToast("重试失败: " + (data.error || ""));
          }
        });
      }
      const delBtn = el.querySelector("[data-del]");
      if (delBtn) {
        delBtn.addEventListener("click", async () => {
          if (!confirm("确认删除这条记录吗？（默认保留番号投稿状态记录，JavDB 巡检仍会自动跳过该番号）")) return;
          const { okHttp, data } = await api(`/api/ltx/submit/items/${encodeURIComponent(id)}`, { method: "DELETE" });
          if (okHttp && data.ok) {
            if (data.fanhao_stats) st.fanhaoStats = data.fanhao_stats;
            showToast("已删除");
            loadItems();
            loadStatus(false);
          } else {
            showToast("删除失败: " + (data.error || ""));
          }
        });
      }
    });
  }

  function copyText(text, okMsg) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(
        () => showToast(okMsg || "已复制"),
        () => fallbackCopy(text, okMsg)
      );
    } else {
      fallbackCopy(text, okMsg);
    }
  }

  function fallbackCopy(text, okMsg) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      showToast(okMsg || "已复制");
    } catch (_e) {
      showToast("复制失败，请手动复制");
    }
    document.body.removeChild(ta);
  }

  async function submitDecision(id, action, card) {
    const subTypeEl = card && card.querySelector(".js-sub-type");
    const subType = subTypeEl ? subTypeEl.value : "none";
    const shtUrlEl = card && card.querySelector(".js-sht-url");
    const payload = {
      action,
      is_4k: !!(card && card.querySelector(".js-4k") && card.querySelector(".js-4k").checked),
      is_60fps: !!(card && card.querySelector(".js-60") && card.querySelector(".js-60").checked),
      sub_type: subType,
      is_cn_sub: subType === "hard" || subType === "soft",
      sehuatang_url: shtUrlEl ? shtUrlEl.value.trim() : "",
      custom_watermark: card && card.querySelector(".js-wm") ? card.querySelector(".js-wm").value.trim() : "",
      remark: card && card.querySelector(".js-rm") ? card.querySelector(".js-rm").value.trim() : "",
    };
    const { okHttp, data } = await api(`/api/ltx/submit/items/${encodeURIComponent(id)}/decide`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (okHttp && data.ok) {
      const msg = action === "skip_98t"
        ? "已标记 98T 跳过"
        : action === "ignore"
          ? "已忽略"
          : action === "submit_98t"
            ? "已插队加入色花堂投稿队列（等待当前投稿结束后优先执行）"
            : "已插队加入投稿队列（等待当前投稿结束后优先执行）";
      showToast(msg);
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

  function isEditingInItemsBox() {
    const box = $("ltxs-items-box");
    const active = document.activeElement;
    if (!box || !active || !box.contains(active)) return false;
    const tag = active.tagName || "";
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
  }

  async function loadItems(opts) {
    if (opts && opts.fromPoll && isEditingInItemsBox()) return;
    const params = new URLSearchParams({
      status: st.filterStatus,
      q: st.search,
      page: String(st.page),
      page_size: String(currentPageSize()),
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
      BOT_REPLY_TIMEOUT: numVal("ltxs-bot-timeout", 90),
      CD2_BASE: ($("ltxs-cd2-base") && $("ltxs-cd2-base").value.trim()) || "",
      CD2_OFFLINE_DIR: ($("ltxs-cd2-dir") && $("ltxs-cd2-dir").value.trim()) || "",
      CD2_USER: ($("ltxs-cd2-user") && $("ltxs-cd2-user").value.trim()) || "",
      CD2_PASS: ($("ltxs-cd2-pass") && $("ltxs-cd2-pass").value) || "",
      CD2_TOKEN: ($("ltxs-cd2-token") && $("ltxs-cd2-token").value.trim()) || "",
      OFFLINE_WAIT_SECONDS: numVal("ltxs-offline-wait", 180),
      AUTO_CLEAN_OFFLINE: !!($("ltxs-auto-clean") && $("ltxs-auto-clean").checked),
      JAVDB_BASE: ($("ltxs-javdb-base") && $("ltxs-javdb-base").value.trim()) || "https://javdb.com",
      JAVDB_CRON: ($("ltxs-javdb-cron") && $("ltxs-javdb-cron").value.trim()) || "",
      JAVDB_MAX_LINKS: numVal("ltxs-javdb-max-links", 20),
      EXCLUDE_KEYWORDS: ($("ltxs-exclude-kw") && $("ltxs-exclude-kw").value) || "",
      MIN_SIZE_GB: numVal("ltxs-min-size-gb", 0),
      JAVDB_ENTRY_URLS: ($("ltxs-javdb-entries") && $("ltxs-javdb-entries").value) || "",
      JAVDB_COOKIE: ($("ltxs-javdb-cookie") && $("ltxs-javdb-cookie").value.trim()) || "",
      SEHUATANG_BASE: ($("ltxs-sht-base") && $("ltxs-sht-base").value.trim()) || "https://www.sehuatang.net",
      SEHUATANG_COOKIE: ($("ltxs-sht-cookie") && $("ltxs-sht-cookie").value.trim()) || "",
      STEP_DELAY_MIN: numVal("ltxs-delay-min", 1.5),
      STEP_DELAY_MAX: numVal("ltxs-delay-max", 3.0),
      SUBMIT_GAP_SEC: numVal("ltxs-submit-gap", 20),
      DAILY_LIMIT: numVal("ltxs-daily-limit", 30),
      DAILY_OFFLINE_LIMIT: numVal("ltxs-daily-offline-limit", 0),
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
    setVal("ltxs-bot-timeout", c.BOT_REPLY_TIMEOUT != null ? c.BOT_REPLY_TIMEOUT : 90);
    setVal("ltxs-cd2-base", c.CD2_BASE);
    setVal("ltxs-cd2-dir", c.CD2_OFFLINE_DIR);
    setVal("ltxs-cd2-user", c.CD2_USER);
    setVal("ltxs-cd2-pass", c.CD2_PASS);
    setVal("ltxs-cd2-token", c.CD2_TOKEN);
    setVal("ltxs-offline-wait", c.OFFLINE_WAIT_SECONDS);
    setChk("ltxs-auto-clean", c.AUTO_CLEAN_OFFLINE);
    setVal("ltxs-javdb-base", c.JAVDB_BASE);
    setVal("ltxs-javdb-cron", c.JAVDB_CRON);
    setVal("ltxs-javdb-max-links", c.JAVDB_MAX_LINKS != null ? c.JAVDB_MAX_LINKS : 20);
    setVal("ltxs-exclude-kw", (c.EXCLUDE_KEYWORDS || []).join(", "));
    setVal("ltxs-min-size-gb", c.MIN_SIZE_GB != null ? c.MIN_SIZE_GB : 0);
    setVal("ltxs-javdb-entries", (c.JAVDB_ENTRY_URLS || []).join("\n"));
    setVal("ltxs-javdb-cookie", c.JAVDB_COOKIE);
    setVal("ltxs-sht-base", c.SEHUATANG_BASE || "https://www.sehuatang.net");
    if (c.SEHUATANG_BASE) st.sehuatangBase = c.SEHUATANG_BASE;
    setVal("ltxs-sht-cookie", c.SEHUATANG_COOKIE);
    setVal("ltxs-delay-min", c.STEP_DELAY_MIN);
    setVal("ltxs-delay-max", c.STEP_DELAY_MAX);
    setVal("ltxs-submit-gap", c.SUBMIT_GAP_SEC);
    setVal("ltxs-daily-limit", c.DAILY_LIMIT);
    setVal("ltxs-daily-offline-limit", c.DAILY_OFFLINE_LIMIT != null ? c.DAILY_OFFLINE_LIMIT : 0);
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
      if (st.subView === "queue") loadItems({ fromPoll: true });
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

  function openClearModal() {
    const label = pillLabel(st.filterStatus);
    const searchTip = st.search ? `（搜索「${st.search}」）` : "";
    const fhTotal = (st.fanhaoStats && st.fanhaoStats.total) || 0;
    if ($("ltxs-clear-desc")) {
      $("ltxs-clear-desc").textContent =
        `将清空「${label}」${searchTip}筛选下的队列记录（当前共 ${st.lastTotal} 条）。`;
    }
    if ($("ltxs-clear-fanhao")) {
      $("ltxs-clear-fanhao").checked = false;
    }
    if ($("ltxs-clear-fanhao-label")) {
      $("ltxs-clear-fanhao-label").textContent =
        st.filterStatus || st.search
          ? `同时清空该筛选范围内对应的番号投稿状态记录（清空后 JavDB 巡检将不再自动跳过这些番号）`
          : `同时清空全部番号投稿状态记录（当前已记录 ${fhTotal} 个，清空后 JavDB 巡检将重新抓取）`;
    }
    setMsg("ltxs-clear-msg", "", "");
    if ($("ltxs-clear-modal")) $("ltxs-clear-modal").hidden = false;
  }

  function closeClearModal() {
    if ($("ltxs-clear-modal")) $("ltxs-clear-modal").hidden = true;
  }

  const FH_REASON_PILLS = [
    ["", "全部"],
    ["submitted", "投稿成功"],
    ["exists", "已存在资源"],
    ["manual", "手动标记"],
  ];

  function openFanhaoModal() {
    st.fhModalPage = 1;
    setMsg("ltxs-fh-msg", "", "");
    if ($("ltxs-fanhao-modal")) $("ltxs-fanhao-modal").hidden = false;
    loadFanhaoRecords();
  }

  function closeFanhaoModal() {
    if ($("ltxs-fanhao-modal")) $("ltxs-fanhao-modal").hidden = true;
  }

  function renderFanhaoPills(stats) {
    const box = $("ltxs-fh-pills");
    if (!box) return;
    const s = stats || st.fanhaoStats || {};
    const counts = {
      "": s.total || 0,
      submitted: s.submitted || 0,
      exists: s.exists || 0,
      manual: s.manual || 0,
    };
    box.innerHTML = FH_REASON_PILLS.map(([key, label]) => {
      const on = st.fhModalReason === key;
      return `<button type="button" class="ltx-pill${on ? " is-active" : ""}" data-fh-reason="${esc(key)}">${esc(label)} <span class="ltx-pill-n">${counts[key] || 0}</span></button>`;
    }).join("");
    box.querySelectorAll("[data-fh-reason]").forEach((btn) => {
      btn.addEventListener("click", () => {
        st.fhModalReason = btn.dataset.fhReason || "";
        st.fhModalPage = 1;
        loadFanhaoRecords();
      });
    });
  }

  function reasonBadgeHtml(rec) {
    const rt = rec.reason_type || "";
    const label = rec.reason_label || (rt === "submitted" ? "投稿成功" : rt === "exists" ? "已存在资源" : "手动标记");
    const cls = rt === "submitted" ? "ok" : rt === "exists" ? "warn" : "";
    const ico = rt === "submitted" ? "✅ " : rt === "exists" ? "📦 " : "🏷️ ";
    return `<span class="ltx-badge ${cls}">${ico}${esc(label)}</span>`;
  }

  async function loadFanhaoRecords() {
    const params = new URLSearchParams({
      q: st.fhModalSearch,
      reason_type: st.fhModalReason,
      page: String(st.fhModalPage),
      page_size: "50",
    });
    const { okHttp, data } = await api("/api/ltx/submit/fanhao_records?" + params.toString());
    if (!okHttp || !data.ok) {
      setMsg("ltxs-fh-msg", (data && data.error) || "加载失败", "err");
      return;
    }
    if (data.stats) st.fanhaoStats = data.stats;
    renderFanhaoPills(data.stats);
    const listEl = $("ltxs-fh-list");
    const rows = data.records || [];
    if (listEl) {
      if (!rows.length) {
        listEl.innerHTML = `<div class="empty-hint">当前筛选下没有已记录番号。</div>`;
      } else {
        listEl.innerHTML = rows.map((rec) => {
          const fh = rec.fanhao || "";
          const link = rec.javdb_url
            ? `<a class="ltx-submit-row-link" href="${esc(rec.javdb_url)}" target="_blank" rel="noopener" title="打开 JavDB">↗</a>`
            : "";
          return `
            <div class="ltx-fh-row">
              <div class="ltx-fh-code">
                <strong class="ltx-fanhao">${esc(fh)}</strong>
                ${link}
              </div>
              <div class="ltx-fh-reason">${reasonBadgeHtml(rec)}</div>
              <div class="ltx-fh-detail" title="${esc(rec.reason_detail || "")}">${esc(rec.reason_detail || "-")}</div>
              <div class="ltx-fh-time">${esc(fmtTimeShort(rec.updated_at || rec.created_at))}</div>
              <div class="ltx-fh-ops">
                <button type="button" class="btn btn-ghost btn-xs" data-del-fh="${esc(fh)}">剔除</button>
              </div>
            </div>`;
        }).join("");
        listEl.querySelectorAll("[data-del-fh]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const fh = btn.dataset.delFh || "";
            if (!fh) return;
            const { okHttp: okD, data: d } = await api(`/api/ltx/submit/fanhao_records/${encodeURIComponent(fh)}`, {
              method: "DELETE",
            });
            if (okD && d.ok) {
              if (d.stats) st.fanhaoStats = d.stats;
              showToast(`已剔除番号 ${fh}`);
              loadFanhaoRecords();
              loadStatus(false);
            } else {
              setMsg("ltxs-fh-msg", (d && d.error) || "剔除失败", "err");
            }
          });
        });
      }
    }
    const total = Number(data.total || 0);
    const ps = Number(data.page_size || 50);
    const meta = $("ltxs-fh-meta");
    if (meta) meta.textContent = `共 ${total} 条 · 第 ${data.page || 1} 页`;
    const pager = $("ltxs-fh-pager");
    if (pager) {
      const totalPages = Math.max(1, Math.ceil(total / ps));
      if (totalPages <= 1) {
        pager.hidden = true;
      } else {
        pager.hidden = false;
        pager.innerHTML =
          `<button type="button" class="btn btn-ghost btn-xs" id="ltxs-fh-prev" ${st.fhModalPage <= 1 ? "disabled" : ""}>上一页</button>` +
          `<span class="ltx-pager-info">${st.fhModalPage} / ${totalPages}</span>` +
          `<button type="button" class="btn btn-ghost btn-xs" id="ltxs-fh-next" ${st.fhModalPage >= totalPages ? "disabled" : ""}>下一页</button>`;
        if ($("ltxs-fh-prev")) $("ltxs-fh-prev").onclick = () => { if (st.fhModalPage > 1) { st.fhModalPage--; loadFanhaoRecords(); } };
        if ($("ltxs-fh-next")) $("ltxs-fh-next").onclick = () => { if (st.fhModalPage < totalPages) { st.fhModalPage++; loadFanhaoRecords(); } };
      }
    }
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
        if (st.crawlActive) {
          const { okHttp, data } = await api("/api/ltx/submit/crawl/stop", { method: "POST", body: JSON.stringify({}) });
          showToast(okHttp && data.ok ? "已停止本轮巡检" : (data.error || "停止巡检失败"));
        } else {
          const { okHttp, data } = await api("/api/ltx/submit/crawl", { method: "POST", body: JSON.stringify({}) });
          showToast(okHttp && data.ok ? "已启动 JavDB 巡检（单条串行）" : (data.error || "巡检启动失败"));
        }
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

    // 色花堂搜索连通测试
    if ($("ltxs-sht-test-btn")) {
      $("ltxs-sht-test-btn").addEventListener("click", async () => {
        setMsg("ltxs-sht-msg", "测试中…", "");
        const { okHttp, data } = await api("/api/ltx/submit/sehuatang/test", { method: "POST", body: JSON.stringify(formPayload()) });
        const r = (data && data.result) || {};
        if (okHttp && data.ok) {
          setMsg("ltxs-sht-msg", `成功（搜索 ${r.keyword || ""} 命中 ${r.count || 0} 条）`, "ok");
        } else {
          setMsg("ltxs-sht-msg", data.error || r.error || "测试失败", "err");
        }
      });
    }

    // 清空记录弹窗
    if ($("ltxs-clear-btn")) $("ltxs-clear-btn").addEventListener("click", openClearModal);
    if ($("ltxs-clear-close")) $("ltxs-clear-close").addEventListener("click", closeClearModal);
    if ($("ltxs-clear-cancel")) $("ltxs-clear-cancel").addEventListener("click", closeClearModal);
    if ($("ltxs-clear-modal")) {
      $("ltxs-clear-modal").addEventListener("click", (e) => {
        if (e.target === $("ltxs-clear-modal")) closeClearModal();
      });
    }
    if ($("ltxs-clear-confirm")) {
      $("ltxs-clear-confirm").addEventListener("click", async () => {
        const clearFanhao = !!($("ltxs-clear-fanhao") && $("ltxs-clear-fanhao").checked);
        setMsg("ltxs-clear-msg", "清空中…", "");
        const { okHttp, data } = await api("/api/ltx/submit/items/clear", {
          method: "POST",
          body: JSON.stringify({
            status: st.filterStatus,
            q: st.search,
            clear_fanhao: clearFanhao,
          }),
        });
        if (okHttp && data.ok) {
          if (data.fanhao_stats) st.fanhaoStats = data.fanhao_stats;
          const msg = clearFanhao
            ? `已清空 ${data.deleted || 0} 条记录，同时清空番号记录 ${data.cleared_fanhao || 0} 条`
            : `已清空 ${data.deleted || 0} 条记录（保留番号状态记录）`;
          showToast(msg);
          st.page = 1;
          closeClearModal();
          loadItems();
          loadStatus(false);
        } else {
          setMsg("ltxs-clear-msg", data.error || "清空失败", "err");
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

    // 已记录番号管理弹窗
    if ($("ltxs-fanhao-badge")) $("ltxs-fanhao-badge").addEventListener("click", openFanhaoModal);
    if ($("ltxs-fanhao-manage-btn")) $("ltxs-fanhao-manage-btn").addEventListener("click", openFanhaoModal);
    if ($("ltxs-fh-close")) $("ltxs-fh-close").addEventListener("click", closeFanhaoModal);
    if ($("ltxs-fanhao-modal")) {
      $("ltxs-fanhao-modal").addEventListener("click", (e) => {
        if (e.target === $("ltxs-fanhao-modal")) closeFanhaoModal();
      });
    }
    if ($("ltxs-fh-search")) {
      let ft = null;
      $("ltxs-fh-search").addEventListener("input", () => {
        clearTimeout(ft);
        ft = setTimeout(() => {
          st.fhModalSearch = $("ltxs-fh-search").value.trim();
          st.fhModalPage = 1;
          loadFanhaoRecords();
        }, 220);
      });
    }
    if ($("ltxs-fh-add-btn")) {
      $("ltxs-fh-add-btn").addEventListener("click", async () => {
        const codes = ($("ltxs-fh-add-input") && $("ltxs-fh-add-input").value.trim()) || "";
        const detail = ($("ltxs-fh-add-detail") && $("ltxs-fh-add-detail").value.trim()) || "";
        if (!codes) {
          setMsg("ltxs-fh-msg", "请输入要标记的番号", "err");
          return;
        }
        setMsg("ltxs-fh-msg", "保存中…", "");
        const { okHttp, data } = await api("/api/ltx/submit/fanhao_records", {
          method: "POST",
          body: JSON.stringify({ fanhao: codes, detail }),
        });
        if (okHttp && data.ok) {
          if ($("ltxs-fh-add-input")) $("ltxs-fh-add-input").value = "";
          if ($("ltxs-fh-add-detail")) $("ltxs-fh-add-detail").value = "";
          if (data.stats) st.fanhaoStats = data.stats;
          setMsg("ltxs-fh-msg", `已标记 ${data.count || 0} 个番号`, "ok");
          loadFanhaoRecords();
          loadStatus(false);
        } else {
          setMsg("ltxs-fh-msg", (data && data.error) || "添加失败", "err");
        }
      });
    }

    // 审图快捷键：1=无水印投稿, 2=98T跳过, 3=忽略
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeLightbox();
        closeImport();
        closeClearModal();
        closeFanhaoModal();
        return;
      }
      if (!st.active || st.subView !== "queue" || st.filterStatus !== "ready_review") return;
      const tag = (e.target && e.target.tagName) || "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (
        !$("ltxs-lightbox").hidden ||
        !$("ltxs-import-modal").hidden ||
        ($("ltxs-clear-modal") && !$("ltxs-clear-modal").hidden) ||
        ($("ltxs-fanhao-modal") && !$("ltxs-fanhao-modal").hidden)
      ) return;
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
