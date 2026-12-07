/* 卡内原片核对页：
 * - 选目标批次 + 从卡上挑 1–24 张原片；
 * - 在浏览器本地用 Web Crypto 算每张原片的 SHA-256；
 * - 只把 {filename, sha256} POST 给 /api/verify，原片字节不上传；
 * - 结果标明本批已有 / 仅在别批（列批次）/ 库里未找到，并提示改名与同名异图；
 * - 核对依据（state_version）在出结果前有变时，结果标记过期，
 *   可沿用本页已选照片（哈希已算好）一键再查。
 */
(function () {
  "use strict";

  var form = document.getElementById("verify-form");
  if (!form) return;

  var fileInput = document.getElementById("verify-file-input");
  var pickBtn = document.getElementById("verify-pick-btn");
  var clearBtn = document.getElementById("verify-clear");
  var submitBtn = document.getElementById("verify-submit");
  var pickHint = document.getElementById("verify-pick-hint");
  var selectionHost = document.getElementById("verify-selection");
  var resultHost = document.getElementById("verify-result");
  var staleHost = document.getElementById("verify-stale");
  var againBtn = document.getElementById("verify-again");

  var MAX_PHOTOS = 24;
  // 已选照片：{ file, filename, sha256, hashing, error }
  var selected = [];
  var hashingNow = false;
  var lastResult = null;
  var autoRecheckTimer = null;
  var autoRecheckCount = 0;

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function hasWebCrypto() {
    return !!(window.crypto && window.crypto.subtle && window.crypto.subtle.digest);
  }

  function bufferToHex(buf) {
    var bytes = new Uint8Array(buf);
    var out = "";
    for (var i = 0; i < bytes.length; i++) {
      out += bytes[i].toString(16).padStart(2, "0");
    }
    return out;
  }

  function hashFile(file) {
    return file.arrayBuffer().then(function (buf) {
      return window.crypto.subtle.digest("SHA-256", buf);
    }).then(bufferToHex);
  }

  // ---------------------------------------------------------- 已选列表

  function renderSelection() {
    var ready = selected.filter(function (s) { return s.sha256 && !s.error; });
    var n = selected.length;
    if (!n) {
      selectionHost.innerHTML =
        '<div class="verify-empty">还没有选择原片。点「选择原片…」从相机卡挑 1–24 张。</div>';
    } else {
      var rows = selected.map(function (s, i) {
        var stateText;
        if (s.error) {
          stateText = '<span class="vstate vstate-bad">读取失败：' + esc(s.error) + "</span>";
        } else if (s.hashing) {
          stateText = '<span class="vstate vstate-wait">计算 SHA-256…</span>';
        } else {
          stateText = '<span class="vstate vstate-ok">SHA-256 已就绪</span>';
        }
        return '<li class="verify-chip" data-idx="' + i + '">' +
          '<span class="verify-chip-name" title="' + esc(s.filename) + '">' + esc(s.filename) + "</span>" +
          stateText +
          '<button type="button" class="verify-chip-remove" data-idx="' + i +
          '" aria-label="移除">×</button>' +
          '<code class="verify-chip-hash" title="' + esc(s.sha256 || "") + '">' +
          esc(s.sha256 ? s.sha256.slice(0, 12) + "…" : "—") + "</code></li>";
      }).join("");
      selectionHost.innerHTML = '<ul class="verify-chips">' + rows + "</ul>";
    }

    pickHint.textContent = n
      ? "已选 " + n + " 张（上限 " + MAX_PHOTOS + "）。" +
        (ready.length < n ? "正在计算 SHA-256…" : "哈希已全部就绪，可开始核对。")
      : "尚未选择。任意原片文件（含 RAW）均可，只按内容指纹比对。";

    clearBtn.disabled = !n;
    updateSubmitState();
  }

  function updateSubmitState() {
    var batch = document.getElementById("verify-batch");
    var ready = selected.every(function (s) { return s.sha256 && !s.error; });
    submitBtn.disabled = hashingNow || !batch.value || !selected.length || !ready;
  }

  function addFiles(files) {
    if (!hasWebCrypto()) {
      resultHost.innerHTML =
        '<div class="verify-error"><strong>当前浏览器无法计算 SHA-256。</strong>' +
        "请用 localhost / HTTPS 访问，或换用支持 Web Crypto 的浏览器。原片不会被上传。</div>";
      return;
    }
    var incoming = Array.prototype.slice.call(files || []);
    if (selected.length + incoming.length > MAX_PHOTOS) {
      incoming = incoming.slice(0, Math.max(0, MAX_PHOTOS - selected.length));
      resultHost.innerHTML = '<div class="verify-warn">一次最多核对 ' + MAX_PHOTOS +
        " 张原片，超出的文件未加入。</div>";
    }
    var added = incoming.map(function (file) {
      return {
        file: file,
        filename: file.name || "photo",
        sha256: "",
        hashing: true,
        error: null,
      };
    });
    selected = selected.concat(added);
    added.forEach(function (entry) {
      hashFile(entry.file).then(function (hex) {
        entry.sha256 = hex;
        entry.hashing = false;
        renderSelection();
      }).catch(function (err) {
        entry.hashing = false;
        entry.error = (err && err.message) || "无法读取文件";
        renderSelection();
      });
    });
    renderSelection();
  }

  pickBtn.addEventListener("click", function () { fileInput.click(); });
  fileInput.addEventListener("change", function () {
    addFiles(fileInput.files);
    fileInput.value = "";
  });

  selectionHost.addEventListener("click", function (ev) {
    var btn = ev.target.closest(".verify-chip-remove");
    if (!btn) return;
    var idx = Number(btn.getAttribute("data-idx"));
    selected.splice(idx, 1);
    renderSelection();
  });

  clearBtn.addEventListener("click", function () {
    selected = [];
    resultHost.innerHTML = "";
    staleHost.hidden = true;
    lastResult = null;
    autoRecheckCount = 0;
    if (autoRecheckTimer) { clearTimeout(autoRecheckTimer); autoRecheckTimer = null; }
    renderSelection();
  });

  document.getElementById("verify-batch").addEventListener("change", updateSubmitState);

  // ---------------------------------------------------------- 核对

  function payload() {
    return {
      batch_id: document.getElementById("verify-batch").value,
      items: selected.map(function (s) {
        return { filename: s.filename, sha256: s.sha256 };
      }),
    };
  }

  function postJSON(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body),
    }).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        if (!res.ok) {
          var err = new Error((data && data.message) || "请求失败（HTTP " + res.status + "）");
          err.payload = data;
          throw err;
        }
        return data;
      });
    });
  }

  function runVerify() {
    if (hashingNow) return;
    if (!hasWebCrypto()) {
      resultHost.innerHTML = '<div class="verify-error">当前浏览器无法计算 SHA-256，无法核对。</div>';
      return;
    }
    var ready = selected.length && selected.every(function (s) { return s.sha256 && !s.error; });
    if (!ready) {
      resultHost.innerHTML = '<div class="verify-error">仍有文件未完成哈希，请稍候。</div>';
      return;
    }
    var batch = document.getElementById("verify-batch");
    if (!batch.value) {
      resultHost.innerHTML = '<div class="verify-error">请先选择目标批次。</div>';
      return;
    }

    hashingNow = true;
    updateSubmitState();
    submitBtn.textContent = "核对中…";
    staleHost.hidden = true;
    resultHost.innerHTML = '<div class="verify-progress">正在逐张读取库内原片并比对 SHA-256…</div>';

    postJSON("/api/verify", payload()).then(function (data) {
      lastResult = data.result;
      renderResult(data.result);
      scheduleAutoRecheck(data.result);
    }).catch(function (err) {
      resultHost.innerHTML = '<div class="verify-error"><strong>核对失败：</strong>' +
        esc(err.message) + "</div>";
    }).then(function () {
      hashingNow = false;
      submitBtn.textContent = "开始核对";
      updateSubmitState();
    });
  }

  // 若结果过期，自动沿用同一批已选照片重核一次（哈希已在内存，无需重读卡）。
  // 仅主动再查一次即停：之后仍过期就交给摄影师点按钮，避免与正在进行的
  // 上传/删除形成无休止的自动重试。
  function scheduleAutoRecheck(result) {
    if (autoRecheckTimer) { clearTimeout(autoRecheckTimer); autoRecheckTimer = null; }
    if (!result || !result.stale || !selected.length) return;
    if (!selected.every(function (s) { return s.sha256 && !s.error; })) return;
    if (autoRecheckCount >= 1) return;
    autoRecheckTimer = setTimeout(function () {
      autoRecheckTimer = null;
      if (lastResult && lastResult.stale) {
        autoRecheckCount += 1;
        runVerify();
      }
    }, 2500);
  }

  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    if (autoRecheckTimer) { clearTimeout(autoRecheckTimer); autoRecheckTimer = null; }
    autoRecheckCount = 0;
    runVerify();
  });

  againBtn.addEventListener("click", function () {
    if (autoRecheckTimer) { clearTimeout(autoRecheckTimer); autoRecheckTimer = null; }
    autoRecheckCount = 0;
    if (!selected.length) {
      resultHost.innerHTML = '<div class="verify-error">没有可复用的已选照片，请重新选择。</div>';
      return;
    }
    if (selected.some(function (s) { return !s.sha256 || s.error; })) {
      resultHost.innerHTML = '<div class="verify-error">有文件哈希未就绪，请重新选择后再查。</div>';
      return;
    }
    runVerify();
  });

  // ---------------------------------------------------------- 结果渲染

  function statusBadge(item) {
    if (item.status === "in_batch") {
      return '<span class="vbadge vbadge-in">本批已有</span>';
    }
    if (item.status === "other_batch") {
      return '<span class="vbadge vbadge-other">仅在别批</span>';
    }
    return '<span class="vbadge vbadge-missing">库里未找到</span>';
  }

  function renderItem(item) {
    var tags = [];
    if (item.renamed) tags.push('<span class="vtag vtag-rename">改名识别</span>');
    if (item.same_name_conflicts && item.same_name_conflicts.length) {
      tags.push('<span class="vtag vtag-conflict">同名异图</span>');
    }
    if (item.same_name_unreadable && item.same_name_unreadable.length) {
      tags.push('<span class="vtag vtag-unreadable">同名但原片读不到</span>');
    }
    var notes = (item.notes || []).map(function (n) {
      return '<p class="verify-note">' + esc(n) + "</p>";
    }).join("");
    var batches = "";
    if (item.other_batches && item.other_batches.length) {
      batches = '<p class="verify-note verify-note-other">所在批次：' +
        item.other_batches.map(function (b) { return esc(b.name); }).join("、") + "</p>";
    }
    var hashes = '<details class="verify-hash-detail"><summary>SHA-256</summary><code>' +
      esc(item.sha256) + "</code></details>";
    return '<li class="verify-item verify-' + item.status + '">' +
      '<div class="verify-item-main"><span class="verify-item-name" title="' +
      esc(item.filename) + '">' + esc(item.filename) + "</span>" +
      statusBadge(item) + tags.join("") + "</div>" +
      batches + notes + hashes + "</li>";
  }

  function renderResult(result) {
    lastResult = result;
    if (!result) { resultHost.innerHTML = ""; return; }

    var counts = result.counts || {};
    var chips =
      '<span class="vcount"><b>' + counts.submitted + "</b> 已核对</span>" +
      '<span class="vcount vcount-in"><b>' + counts.in_batch + "</b> 本批已有</span>" +
      '<span class="vcount vcount-other"><b>' + counts.other_batch + "</b> 仅在别批</span>" +
      '<span class="vcount vcount-missing"><b>' + counts.missing + "</b> 未找到</span>" +
      (counts.renamed ? '<span class="vcount vcount-rename"><b>' + counts.renamed + "</b> 改名识别</span>" : "") +
      (counts.same_name_conflict ? '<span class="vcount vcount-conflict"><b>' + counts.same_name_conflict + "</b> 同名异图</span>" : "") +
      (counts.unreadable_registered ? '<span class="vcount vcount-unreadable"><b>' + counts.unreadable_registered + "</b> 登记但原片读不到</span>" : "");

    var title = result.stale
      ? '<span class="verify-verdict verify-verdict-stale">结果已过期</span>'
      : result.complete
        ? '<span class="verify-verdict verify-verdict-ok">✓ 齐全</span>'
        : '<span class="verify-verdict verify-verdict-bad">未齐全</span>';

    var staleNote = result.stale
      ? '<p class="verify-stale-line">本结果依据 v' + result.basis_version +
        " 计算，但当前库已变为 v" + result.current_version +
        "，<strong>不能作为最终结论</strong>；请点下方「用已选照片再查一次」。</p>"
      : "";

    var unreadableBlock = "";
    var lib = result.library || {};
    if (lib.unreadable_records && lib.unreadable_records.length) {
      unreadableBlock = '<div class="verify-library-warn"><strong>已登记但原片读不到的记录（' +
        lib.unreadable_records.length + " 条，均不能算作已有）：</strong><ul>" +
        lib.unreadable_records.map(function (r) {
          return "<li>" + esc(r.original_name) + "（" + esc(r.batch_name) +
            " · #" + r.photo_id + "）</li>";
        }).join("") + "</ul></div>";
    }

    resultHost.innerHTML =
      '<div class="verify-summary' + (result.stale ? " is-stale" : "") + '">' +
      '<div class="verify-summary-head"><div>' + title +
      '<p class="verify-message">' + esc(result.message) + "</p></div>" +
      '<div class="verify-target">目标批次：<strong>' +
      esc(result.target_batch.name) + "</strong> · 库内登记 " + lib.registered +
      " 张，其中可读 " + lib.readable + " 张" +
      (lib.unreadable ? "、读不到 " + lib.unreadable + " 张" : "") + "</div></div>" +
      '<div class="verify-counts">' + chips + "</div>" + staleNote +
      unreadableBlock + "</div>" +
      '<ul class="verify-items">' + result.items.map(renderItem).join("") + "</ul>";

    staleHost.hidden = !result.stale;
  }

  // 初始渲染
  renderSelection();
  updateSubmitState();

  // 允许从批次入口直接带入目标批次：/verify?batch_id=N
  var preset = new URLSearchParams(window.location.search).get("batch_id");
  if (preset) {
    var sel = document.getElementById("verify-batch");
    if (sel && Array.from(sel.options).some(function (o) { return o.value === preset; })) {
      sel.value = preset;
      updateSubmitState();
    }
  }
})();
