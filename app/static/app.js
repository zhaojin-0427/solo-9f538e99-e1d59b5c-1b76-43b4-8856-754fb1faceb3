/* 环拍排图台前端：
 * - 上传行管理（逐行文件 + 整数读数、多选自动建行、缩略图预览）
 * - 所有排图动作走 /api/* JSON；成功后用快照无刷新重渲染
 * - 旧页确认收到 409(stale) 时，用服务器最新快照重渲染并置顶提示：
 *   服务器未做任何修改，当前排图保持不变
 * 禁用 JS 时，页面上的普通表单仍可直接 POST 到 /ui/* 完成全部操作。
 */
(function () {
  "use strict";

  const dataEl = document.getElementById("snapshot-data");
  let STATE = null;
  try {
    STATE = JSON.parse(dataEl.textContent || "null");
  } catch (err) {
    console.error("快照解析失败", err);
  }

  const SVG_LOCK =
    '<svg viewBox="0 0 16 16" width="11" height="11" aria-hidden="true"><path fill="currentColor" d="M8 1a3 3 0 0 0-3 3v2H4a1 1 0 0 0-1 1v7a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1V7a1 1 0 0 0-1-1h-1V4a3 3 0 0 0-3-3Zm-2 5V4a2 2 0 1 1 4 0v2H6Z"/></svg>';
  const SVG_EMPTY =
    '<svg viewBox="0 0 24 24" width="34" height="34" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.6" d="M4 7h16v12H4z"/><path fill="none" stroke="currentColor" stroke-width="1.6" d="M4 7l3-3h10l3 3"/><circle cx="12" cy="13" r="3"/></svg>';

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function showBanner(kind, message, sticky) {
    const host = document.getElementById("banner-slot");
    if (!host) return;
    const el = document.createElement("div");
    el.className = "flash flash-" + kind;
    const icon = kind === "success" ? "✓" : kind === "error" ? "!" : "i";
    el.innerHTML =
      '<span class="flash-icon" aria-hidden="true"></span>' +
      "<span class='banner-text'></span>" +
      '<button type="button" class="flash-close" aria-label="关闭提示">×</button>';
    el.querySelector(".flash-icon").textContent = icon;
    el.querySelector(".banner-text").textContent = message;
    el.querySelector(".flash-close").addEventListener("click", () => el.remove());
    host.appendChild(el);
    if (!sticky) setTimeout(() => el.remove(), 7000);
    return el;
  }

  async function apiJSON(url, method, body) {
    const opts = { method: method || "GET", headers: { Accept: "application/json" } };
    if (body instanceof FormData) {
      opts.body = body;
    } else if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(url, opts);
    let payload = null;
    try { payload = await res.json(); } catch (_) { /* 非 JSON */ }
    if (!res.ok) {
      const err = new Error((payload && payload.message) || "请求失败（HTTP " + res.status + "）");
      err.status = res.status;
      err.payload = payload;
      throw err;
    }
    return payload;
  }

  function setBusy(btn, busy) {
    if (!btn) return;
    btn.disabled = !!busy;
    if (busy) {
      btn.dataset.label = btn.textContent;
      btn.textContent = "处理中…";
    } else if (btn.dataset.label) {
      btn.textContent = btn.dataset.label;
    }
  }

  // ---------------------------------------------------------- 渲染

  function slotCard(s) {
    let badge;
    if (s.confirmed) {
      badge = '<span class="badge badge-lock">' + SVG_LOCK + "已确认</span>";
    } else if (s.photo) {
      badge = '<span class="badge badge-auto">自动排位</span>';
    } else {
      badge = '<span class="badge badge-empty">欠拍</span>';
    }

    let media;
    if (s.photo) {
      media = '<div class="slot-media"><img src="' + esc(s.photo.thumb_url) +
        '" alt="' + esc(s.photo.original_name) + '" loading="lazy"></div>';
    } else {
      media = '<div class="slot-media"><div class="slot-placeholder">' + SVG_EMPTY +
        "<span>无合规照片</span></div></div>";
    }

    let body;
    if (s.photo) {
      const tier = s.diff <= 10 ? "good" : "ok";
      let action;
      if (s.confirmed) {
        action =
          '<form method="post" action="/ui/slots/' + s.angle + '/unconfirm" ' +
          'class="slot-form js-unconfirm-form" data-slot="' + s.angle + '">' +
          '<input type="hidden" name="base_version" value="' + STATE.version + '">' +
          '<button type="submit" class="btn btn-ghost btn-sm btn-block">解除确认</button></form>';
      } else {
        action =
          '<form method="post" action="/ui/slots/' + s.angle + '/confirm" ' +
          'class="slot-form js-confirm-form" data-slot="' + s.angle + '">' +
          '<input type="hidden" name="base_version" value="' + STATE.version + '">' +
          '<input type="hidden" name="photo_id" value="' + s.photo.id + '">' +
          '<button type="submit" class="btn btn-primary btn-sm btn-block">确认此配对</button></form>';
      }
      body =
        '<div class="slot-info">' +
        '<p class="photo-name" title="' + esc(s.photo.original_name) + '">' + esc(s.photo.original_name) + "</p>" +
        '<p class="photo-meta">' + esc(s.photo.batch_name) + " · 读数 " + s.photo.reading +
        "° → " + s.photo.angle + "°</p>" +
        '<p class="diff diff-' + tier + '">圆周角差 <strong>' + s.diff + "°</strong></p></div>" +
        '<div class="slot-actions">' + action + "</div>";
    } else {
      body = '<div class="slot-actions"><span class="hint-text">该角位待补拍或修正标定</span></div>';
    }

    const cls = "slot-card " + (s.confirmed ? "is-confirmed" : s.photo ? "is-auto" : "is-empty");
    return '<article class="' + cls + '" data-angle="' + s.angle + '">' +
      '<header class="slot-head"><span class="slot-angle">' + s.angle + "°</span>" + badge + "</header>" +
      media + body + "</article>";
  }

  function photoRow(p) {
    const placed = STATE.slots.find((s) => s.photo && s.photo.id === p.id);
    let slotCell;
    if (placed) {
      const cls = placed.confirmed ? "tag-lock" : "tag-auto";
      const lock = placed.confirmed ? " 🔒" : "";
      slotCell = '<span class="slot-tag ' + cls + '">' + placed.angle + "°" + lock +
        " · 差 " + placed.diff + "°</span>";
    } else {
      slotCell = '<span class="slot-tag tag-none">未排位</span>';
    }
    return (
      '<tr data-photo-id="' + p.id + '">' +
      '<td><img class="table-thumb" src="' + esc(p.thumb_url) + '" alt="" loading="lazy"></td>' +
      '<td class="cell-name" title="' + esc(p.original_name) + '">' + esc(p.original_name) + "</td>" +
      "<td>" + esc(p.batch_name) + "</td>" +
      '<td><form method="post" action="/ui/photos/' + p.id + '/reading" class="inline-form js-reading-form">' +
      '<input type="number" name="reading" value="' + p.reading + '" step="1" inputmode="numeric" ' +
      'aria-label="' + esc(p.original_name) + ' 的度盘读数">' +
      '<button type="submit" class="btn btn-ghost btn-sm">保存</button></form></td>' +
      "<td>" + p.angle + "°</td>" +
      "<td>" + slotCell + "</td>" +
      '<td><form method="post" action="/ui/photos/' + p.id + '/delete" class="inline-form js-delete-form" ' +
      'data-confirm="确定删除照片「' + esc(p.original_name) + '」？该操作会删除文件并重新排图。">' +
      '<button type="submit" class="btn btn-danger-ghost btn-sm">删除</button></form></td>' +
      "</tr>"
    );
  }

  function renderAll(s) {
    if (!s) return;
    STATE = s;

    const versionNum = document.getElementById("version-num");
    if (versionNum) versionNum.textContent = s.version;

    const setText = (id, text) => { const el = document.getElementById(id); if (el) el.textContent = text; };
    setText("stat-photos", s.stats.photo_count + "");
    // stat-photos 内有 <small>/24</small>，重建以保留后缀
    const sp = document.getElementById("stat-photos");
    if (sp) sp.innerHTML = s.stats.photo_count + '<small>/' + s.limits.max_photos + "</small>";
    const sf = document.getElementById("stat-filled");
    if (sf) sf.innerHTML = s.stats.filled + "<small>/" + s.limits.slot_count + "</small>";
    setText("stat-missing", s.stats.missing_count);
    setText("stat-confirmed", s.stats.confirmed_count);
    const std = document.getElementById("stat-total-diff");
    if (std) std.innerHTML = s.stats.total_diff + "<small>°</small>";
    setText("stat-batches", s.stats.batch_count);

    // 选法单选与说明
    document.querySelectorAll('#tie-form input[name="mode"]').forEach((r) => {
      r.checked = r.value === s.tie_break;
      const label = r.closest(".tie-option");
      if (label) label.classList.toggle("is-active", r.checked);
    });
    const note = document.getElementById("tie-current-note");
    if (note) {
      const detail = s.tie_break === "stability"
        ? "（以保持上一版排图为主，仅在标定变更或确认变动导致必须调整时移动照片）"
        : "（在最大覆盖前提下最小化圆周角差之和；总角差相同时再优先少换图）";
      note.innerHTML = "当前选法：<strong>" + esc(s.tie_break_labels[s.tie_break]) + "</strong> <span id=\"tie-detail\">" + detail + "</span>";
    }

    const grid = document.getElementById("slot-grid");
    if (grid) grid.innerHTML = s.slots.map(slotCard).join("");

    const missing = document.getElementById("missing-list");
    if (missing) {
      if (!s.missing.length) {
        missing.innerHTML = '<li class="missing-ok">✓ 12 个角位均已有合规照片，没有欠拍角度。</li>';
      } else {
        missing.innerHTML = s.missing.map((m) => {
          const hint = m.nearest
            ? "最近：" + esc(m.nearest.original_name) + "（换算 " + m.nearest.angle +
              "°，角差 " + m.nearest.diff + "°" +
              (m.nearest.used_slot == null ? "" : "，现排于 " + m.nearest.used_slot + "°") + "）"
            : "库中暂无照片";
          return '<li class="missing-item"><span class="missing-angle">' + m.angle +
            "°</span><span class=\"missing-hint\">" + hint + "</span></li>";
        }).join("");
      }
    }

    const tbody = document.getElementById("photo-tbody");
    if (tbody) {
      tbody.innerHTML = s.photos.length
        ? s.photos.map(photoRow).join("")
        : '<tr><td colspan="7" class="table-empty">尚无照片。</td></tr>';
    }
  }

  // ---------------------------------------------------------- 上传行管理

  const rowsHost = document.getElementById("photo-rows");
  let rowSeq = rowsHost ? rowsHost.querySelectorAll(".photo-row").length : 0;

  function updateRowCount() {
    const el = document.getElementById("row-count");
    if (el && rowsHost) el.textContent = String(rowsHost.querySelectorAll(".photo-row").length);
  }

  function wireRow(row) {
    const fileInput = row.querySelector(".row-file-input");
    const label = row.querySelector(".row-file-label");
    const thumb = row.querySelector(".row-thumb img");
    const removeBtn = row.querySelector(".row-remove");

    fileInput.addEventListener("change", () => {
      const file = fileInput.files && fileInput.files[0];
      if (!file) return;
      label.textContent = file.name;
      label.title = file.name;
      if (thumb) {
        thumb.hidden = false;
        thumb.src = URL.createObjectURL(file);
      }
    });
    removeBtn.addEventListener("click", () => {
      row.remove();
      renumberRows();
      updateRowCount();
    });
  }

  function renumberRows() {
    if (!rowsHost) return;
    const rows = rowsHost.querySelectorAll(".photo-row");
    rows.forEach((row, i) => {
      row.dataset.rowIndex = String(i);
      const fi = row.querySelector(".row-file-input");
      const ri = row.querySelector(".row-reading input");
      if (fi) fi.name = "photo_" + i;
      if (ri) ri.name = "reading_" + i;
    });
  }

  function addRow(file) {
    if (!rowsHost) return null;
    const idx = rowsHost.querySelectorAll(".photo-row").length;
    if (idx >= 24) {
      showBanner("error", "最多添加 24 行（全站照片上限 24 张）。", true);
      return null;
    }
    const row = document.createElement("div");
    row.className = "photo-row";
    row.dataset.rowIndex = String(idx);
    row.innerHTML =
      '<div class="row-thumb"><img alt="" hidden></div>' +
      '<label class="row-file"><input type="file" name="photo_' + idx +
      '" accept="image/*" class="row-file-input"><span class="row-file-label">选择图片</span></label>' +
      '<label class="row-reading"><span>度盘读数(°)</span>' +
      '<input type="number" name="reading_' + idx + '" step="1" inputmode="numeric" placeholder="整数，如 120"></label>' +
      '<button type="button" class="row-remove" aria-label="删除此行" title="删除此行">×</button>';
    rowsHost.appendChild(row);
    wireRow(row);
    if (file) {
      const fi = row.querySelector(".row-file-input");
      try {
        const dt = new DataTransfer();
        dt.items.add(file);
        fi.files = dt.files;
        fi.dispatchEvent(new Event("change", { bubbles: true }));
      } catch (_) {
        // 个别浏览器不支持 DataTransfer 赋值时，用户可手动选择
      }
    }
    renumberRows();
    updateRowCount();
    return row;
  }

  if (rowsHost) {
    rowsHost.querySelectorAll(".photo-row").forEach(wireRow);
    updateRowCount();
  }
  const addRowBtn = document.getElementById("add-row-btn");
  if (addRowBtn) addRowBtn.addEventListener("click", () => addRow());

  const pickMultiBtn = document.getElementById("pick-multi-btn");
  const batchPicker = document.getElementById("batch-file-picker");
  if (pickMultiBtn && batchPicker) {
    pickMultiBtn.addEventListener("click", () => batchPicker.click());
    batchPicker.addEventListener("change", () => {
      const files = Array.from(batchPicker.files || []);
      const current = rowsHost ? rowsHost.querySelectorAll(".photo-row").length : 0;
      if (current + files.length > 24) {
        showBanner("error", "加上已有的行将超过 24 张上限，请先删除多余行。", true);
      }
      files.slice(0, Math.max(0, 24 - current)).forEach((f) => addRow(f));
      batchPicker.value = "";
    });
  }

  // ---------------------------------------------------------- 上传提交

  async function handleUpload(form) {
    const rows = Array.from(rowsHost.querySelectorAll(".photo-row"));
    const files = [];
    const readings = [];
    for (const row of rows) {
      const fileInput = row.querySelector(".row-file-input");
      const readingInput = row.querySelector(".row-reading input");
      const file = fileInput.files && fileInput.files[0];
      const rv = (readingInput.value || "").trim();
      if (!file && !rv) continue;
      if (!file) throw new Error("有一行填写了读数但未选择照片文件");
      if (!/^[+-]?\d+$/.test(rv)) throw new Error("每张照片都必须填写整数度读数（不接受小数）");
      files.push(file);
      readings.push(rv);
    }
    if (!files.length) throw new Error("请至少选择一张照片并填写读数");
    if (files.length > 24) throw new Error("一次最多上传 24 张照片");
    if (STATE && STATE.stats.photo_count + files.length > 24) {
      throw new Error("照片总数将超过 24 张上限（当前已有 " + STATE.stats.photo_count + " 张），请先删除部分照片");
    }

    const fd = new FormData();
    files.forEach((f) => fd.append("photos", f));
    readings.forEach((r) => fd.append("readings", r));
    const batchSelect = document.getElementById("upload-batch-id");
    fd.append("batch_id", batchSelect ? batchSelect.value : "");
    fd.append("new_batch_name", (form.querySelector('[name="new_batch_name"]') || {}).value || "");
    fd.append("new_ref_reading", (form.querySelector('[name="new_ref_reading"]') || {}).value || "");
    fd.append("new_direction", (form.querySelector('[name="new_direction"]') || {}).value || "cw");

    const btn = form.querySelector('button[type="submit"]');
    setBusy(btn, true);
    try {
      const r = await apiJSON("/api/upload", "POST", fd);
      if (r && r.snapshot) {
        renderAll(r.snapshot);
        showBanner("success", "已上传 " + r.added + " 张照片并完成排图，页面即将刷新…");
        setTimeout(() => window.location.reload(), 800);
      }
    } finally {
      setBusy(btn, false);
    }
  }

  // ---------------------------------------------------------- 动作处理

  async function handleConfirm(form) {
    const slot = Number(form.dataset.slot);
    const photoId = Number(form.querySelector('[name="photo_id"]').value);
    const btn = form.querySelector("button");
    setBusy(btn, true);
    try {
      const r = await apiJSON("/api/slots/" + slot + "/confirm", "POST", {
        base_version: STATE ? STATE.version : null,
        photo_id: photoId,
      });
      renderAll(r.snapshot);
      showBanner("success", slot + "° 角位的配对已确认并固定；其余照片已重新排位。");
    } catch (e) {
      if (e.status === 409 && e.payload && e.payload.snapshot) {
        renderAll(e.payload.snapshot);
        showBanner("error", "旧页面确认被拒绝：" + e.message +
          "。已按最新标定和已确认配对核对，当前排图保持不变，页面已刷新为最新状态。", true);
      } else if (e.status === 422) {
        showBanner("error", "确认被拒绝：" + e.message, true);
      } else {
        showBanner("error", e.message || "确认失败", true);
      }
    } finally {
      setBusy(btn, false);
    }
  }

  async function handleUnconfirm(form) {
    const slot = Number(form.dataset.slot);
    const btn = form.querySelector("button");
    setBusy(btn, true);
    try {
      const r = await apiJSON("/api/slots/" + slot + "/unconfirm", "POST", {
        base_version: STATE ? STATE.version : null,
      });
      renderAll(r.snapshot);
      showBanner("success", "已解除 " + slot + "° 角位的确认并重新排图。");
    } catch (e) {
      if (e.status === 409 && e.payload && e.payload.snapshot) {
        renderAll(e.payload.snapshot);
        showBanner("error", "旧页面操作被拒绝：" + e.message + "。当前排图保持不变并已刷新。", true);
      } else {
        showBanner("error", e.message || "操作失败", true);
      }
    } finally {
      setBusy(btn, false);
    }
  }

  async function handleTie(form) {
    const mode = (form.querySelector('input[name="mode"]:checked') || {}).value || "stability";
    const btn = form.querySelector('button[type="submit"]');
    setBusy(btn, true);
    try {
      const r = await apiJSON("/api/tie-break", "POST", { mode: mode });
      renderAll(r.snapshot);
      showBanner("success", "并列选法已切换为「" + r.snapshot.tie_break_labels[mode] + "」并重新排图。");
    } catch (e) {
      showBanner("error", e.message || "切换失败", true);
    } finally {
      setBusy(btn, false);
    }
  }

  async function handleReading(form) {
    const photoId = (form.action.match(/\/photos\/(\d+)\//) || [])[1];
    const input = form.querySelector('input[name="reading"]');
    const btn = form.querySelector("button");
    if (!photoId) return;
    if (!/^[+-]?\d+$/.test((input.value || "").trim())) {
      showBanner("error", "读数必须是整数度。", true);
      return;
    }
    setBusy(btn, true);
    try {
      const r = await apiJSON("/api/photos/" + photoId + "/reading", "POST", { reading: input.value.trim() });
      renderAll(r.snapshot);
      if (r.invalidated && r.invalidated.length) {
        showBanner("warning", r.message || "读数已更新，部分确认因超出容差被解除并重排。", true);
      } else {
        showBanner("success", "读数已更新并重新排图。");
      }
    } catch (e) {
      showBanner("error", e.message || "保存失败", true);
    } finally {
      setBusy(btn, false);
    }
  }

  async function handleDelete(form) {
    const photoId = (form.action.match(/\/photos\/(\d+)\//) || [])[1];
    if (!photoId) return;
    const msg = form.dataset.confirm || "确定删除这张照片？";
    if (!window.confirm(msg)) return;
    const btn = form.querySelector("button");
    setBusy(btn, true);
    try {
      const r = await apiJSON("/api/photos/" + photoId, "DELETE");
      renderAll(r.snapshot);
      showBanner("success", "照片已删除并重新排图。");
    } catch (e) {
      showBanner("error", e.message || "删除失败", true);
      setBusy(btn, false);
    }
  }

  // 统一提交委托（动态重渲染后的表单同样生效）
  document.addEventListener("submit", (ev) => {
    const form = ev.target;
    if (!(form instanceof HTMLFormElement)) return;
    try {
      if (form.id === "upload-form") {
        ev.preventDefault();
        handleUpload(form).catch((err) => showBanner("error", err.message || "上传失败", true));
      } else if (form.classList.contains("js-confirm-form")) {
        ev.preventDefault();
        handleConfirm(form);
      } else if (form.classList.contains("js-unconfirm-form")) {
        ev.preventDefault();
        handleUnconfirm(form);
      } else if (form.id === "tie-form") {
        ev.preventDefault();
        handleTie(form);
      } else if (form.classList.contains("js-reading-form")) {
        ev.preventDefault();
        handleReading(form);
      } else if (form.classList.contains("js-delete-form")) {
        ev.preventDefault();
        handleDelete(form);
      }
      // 其余表单（批次标定更正）走原生 POST /ui/*，由服务器重定向回页面
    } catch (err) {
      ev.preventDefault();
      showBanner("error", err.message || "操作失败", true);
    }
  });

  // 选法单选切换即应用（仍保留按钮供无 JS 或点击使用）
  document.querySelectorAll('#tie-form input[name="mode"]').forEach((radio) => {
    radio.addEventListener("change", () => {
      const form = document.getElementById("tie-form");
      if (form) form.requestSubmit();
    });
  });
})();
