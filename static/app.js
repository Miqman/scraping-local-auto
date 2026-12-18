/* Scraping Lokal Otomatis — interaksi shell (htmx + lucide + toast + modal). */
(function () {
  "use strict";

  function icons() { if (window.lucide) lucide.createIcons(); }
  document.addEventListener("DOMContentLoaded", icons);
  document.body.addEventListener("htmx:afterSwap", function (e) {
    icons();
    // Setelah daftar opsi akun dimuat ulang (ganti POS), reset pilihan akun & segarkan cabang/FTP
    if (e.detail.target && e.detail.target.id === "account-options-list") {
      var accInp = document.getElementById("account-select");
      var accBox = accInp && accInp.closest("[data-pos-combo]");
      var accLbl = accBox && accBox.querySelector("[data-pos-label]");
      if (accLbl) accLbl.textContent = "Pilih akun…";
      if (accInp) {
        accInp.value = "";
        accInp.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }
    if (e.detail.target && e.detail.target.id === "modal-root") {
      if (window.htmx) htmx.process(e.detail.target);  // pastikan form modal ter-bind hx-post
      var first = document.querySelector("#modal-root input:not([type=hidden]):not([data-pos-filter]), #modal-root select");
      if (first) first.focus();
    }
  });

  // ---------- Sidebar mobile ----------
  window.toggleSidebar = function () {
    document.getElementById("sidebar").classList.toggle("-translate-x-full");
    document.getElementById("sidebar-backdrop").classList.toggle("hidden");
  };

  // ---------- Sidebar mini (ikon-saja), persist localStorage ----------
  window.toggleSidebarMini = function () {
    var sb = document.getElementById("sidebar");
    var mini = sb.classList.toggle("sidebar-mini");
    try { localStorage.setItem("sla-sidebar-mini", mini ? "1" : "0"); } catch (e) {}
    var btn = document.getElementById("sidebar-mini-toggle");
    if (btn) btn.title = mini ? "Lebarkan sidebar" : "Ciutkan sidebar";
  };
  document.addEventListener("DOMContentLoaded", function () {
    var mini = false;
    try { mini = localStorage.getItem("sla-sidebar-mini") === "1"; } catch (e) {}
    if (mini) {
      document.getElementById("sidebar").classList.add("sidebar-mini");
      var btn = document.getElementById("sidebar-mini-toggle");
      if (btn) btn.title = "Lebarkan sidebar";
    }
  });

  // ---------- Modal ----------
  // tunda satu tick: event HX-Trigger lain (refreshAccounts) harus bubble dulu sebelum form dilepas
  var _modalCancelCb = null;
  window.closeModal = function (confirmed) {
    var cb = _modalCancelCb;
    _modalCancelCb = null;
    if (!confirmed && cb) cb();
    setTimeout(function () { document.getElementById("modal-root").innerHTML = ""; }, 0);
  };
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") {
      // Bila dropdown searchable terbuka (termasuk di dalam modal), tutup dropdown dulu
      if (document.querySelector("[data-pos-menu]:not(.hidden)")) {
        closePosCombos();
        return;
      }
      closeModal();
    }
  });
  document.body.addEventListener("closeModal", function () { closeModal(true); });

  // ---------- Konfirmasi HTMX (ganti native window.confirm dengan modal aplikasi) ----------
  document.body.addEventListener("htmx:confirm", function (e) {
    if (!e.detail || !e.detail.question) return;
    e.preventDefault();
    var srcEl = e.target;
    var root = document.getElementById("modal-root");
    if (!root) { e.detail.issueRequest(true); return; }
    _modalCancelCb = function () {
      if (srcEl && srcEl.type === "checkbox") srcEl.checked = !srcEl.checked;
    };
    var wrap = document.createElement("div");
    wrap.className = "fixed inset-0 z-50 bg-slate-900/30 backdrop-blur-[1px] flex items-center justify-center p-4";
    wrap.onclick = function (ev) { if (ev.target === wrap) closeModal(false); };
    wrap.innerHTML =
      '<div class="card w-full max-w-md shadow-modal" role="dialog" aria-modal="true" aria-label="Konfirmasi tindakan">' +
        '<div class="p-5">' +
          '<div class="flex items-start gap-3.5">' +
            '<span class="w-10 h-10 rounded-full bg-warning-bg text-warning flex items-center justify-center shrink-0">' +
              '<i data-lucide="help-circle" class="w-5 h-5"></i>' +
            '</span>' +
            '<div class="min-w-0">' +
              '<h2 class="text-[16px] font-semibold text-ink">Konfirmasi</h2>' +
              '<p data-confirm-msg class="mt-1.5 text-[13px] text-muted leading-relaxed"></p>' +
            '</div>' +
          '</div>' +
          '<div class="flex items-center justify-end gap-2.5 mt-5">' +
            '<button type="button" data-confirm-no class="btn-secondary">Batal</button>' +
            '<button type="button" data-confirm-yes class="btn-primary"><i data-lucide="check" class="w-4 h-4"></i> Lanjutkan</button>' +
          '</div>' +
        '</div>' +
      '</div>';
    wrap.querySelector("[data-confirm-msg]").textContent = e.detail.question;
    wrap.querySelector("[data-confirm-no]").onclick = function () { closeModal(false); };
    wrap.querySelector("[data-confirm-yes]").onclick = function () {
      closeModal(true);
      e.detail.issueRequest(true);
    };
    root.innerHTML = "";
    root.appendChild(wrap);
    icons();
    wrap.querySelector("[data-confirm-yes]").focus();
  });

  // ---------- Toast ----------
  var TONE = {
    success: { border: "border-l-success", icon: "circle-check", text: "text-success" },
    error: { border: "border-l-danger", icon: "circle-alert", text: "text-danger" },
    info: { border: "border-l-primary", icon: "info", text: "text-primary" },
    warning: { border: "border-l-warning", icon: "triangle-alert", text: "text-warning" }
  };
  window.showToast = function (msg, kind) {
    var t = TONE[kind] || TONE.info;
    var root = document.getElementById("toast-root");
    var el = document.createElement("div");
    el.className = "card border-l-4 " + t.border + " px-4 py-3 flex items-start gap-3 shadow-modal " +
      "opacity-0 translate-y-2 transition-all duration-200";
    el.setAttribute("role", "status");
    var ic = document.createElement("i");
    ic.setAttribute("data-lucide", t.icon);
    ic.className = "w-4 h-4 mt-0.5 shrink-0 " + t.text;
    var span = document.createElement("span");
    span.className = "text-[13px] text-ink leading-snug flex-1";
    span.textContent = msg;
    var x = document.createElement("button");
    x.className = "text-subtle hover:text-ink cursor-pointer shrink-0";
    x.setAttribute("aria-label", "Tutup notifikasi");
    x.innerHTML = '<i data-lucide="x" class="w-3.5 h-3.5"></i>';
    x.onclick = function () { el.remove(); };
    el.appendChild(ic); el.appendChild(span); el.appendChild(x);
    root.appendChild(el);
    icons();
    requestAnimationFrame(function () { el.classList.remove("opacity-0", "translate-y-2"); });
    setTimeout(function () {
      el.classList.add("opacity-0", "translate-y-2");
      setTimeout(function () { el.remove(); }, 220);
    }, 4500);
  };
  document.body.addEventListener("toast", function (e) {
    var d = e.detail || {};
    showToast(d.msg || "", d.kind || "info");
  });

  // ---------- Salin detail error / log (redacted, S2) ----------
  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).catch(function () { return fallbackCopy(text); });
    }
    return fallbackCopy(text);
  }
  function fallbackCopy(text) {
    return new Promise(function (resolve, reject) {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try {
        if (document.execCommand("copy")) resolve();
        else reject(new Error("copy failed"));
      } catch (err) { reject(err); }
      ta.remove();
    });
  }
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-copy]");
    if (!btn) return;
    e.stopPropagation();
    var msg = btn.getAttribute("data-copy-toast") || "Detail error disalin (redacted) — siap dikirim ke developer";
    fetch(btn.getAttribute("data-copy"), { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); })
      .then(function (text) { return copyText(text); })
      .then(function () { showToast(msg, "success"); })
      .catch(function () { showToast("Gagal menyalin log", "error"); });
  });

  // ---------- Popup notifikasi error background (pojok kanan bawah, 20s + hover pause + ×) ----------
  function showErrorAlert(ev) {
    var root = document.getElementById("toast-root");
    if (!root) return;
    var existing = root.querySelectorAll("[data-error-alert]");
    while (existing.length >= 3) {
      existing[0].remove();
      existing = root.querySelectorAll("[data-error-alert]");
    }
    var el = document.createElement("div");
    el.setAttribute("data-error-alert", "1");
    el.setAttribute("role", "alert");
    el.className = "card border-l-4 border-l-danger px-4 py-3 shadow-modal opacity-0 translate-y-2 transition-all duration-200";
    var title = ev.kind === "ftp" ? "Kirim FTP gagal" : "Scraping gagal";
    var meta = [ev.pos_code, ev.account_label].filter(Boolean).join(" · ");
    var cleanMsg = (ev.summary || "").replace(/^\[[^\]]+\]\s*/, "");
    el.innerHTML =
      '<div class="flex items-start gap-2.5">' +
        '<i data-lucide="circle-alert" class="w-4 h-4 mt-0.5 shrink-0 text-danger"></i>' +
        '<div class="min-w-0 flex-1">' +
          '<div class="flex items-center justify-between gap-2">' +
            '<span data-err-title class="text-[13px] font-semibold text-ink truncate"></span>' +
            '<button type="button" data-err-close aria-label="Tutup notifikasi" class="text-subtle hover:text-ink cursor-pointer shrink-0"><i data-lucide="x" class="w-3.5 h-3.5"></i></button>' +
          '</div>' +
          '<div class="mt-0.5 flex items-center gap-1.5 flex-wrap">' +
            '<span data-err-code class="font-mono text-[11px] font-semibold text-danger bg-danger-bg px-1.5 py-0.5 rounded"></span>' +
            '<span data-err-meta class="text-[11px] text-muted truncate"></span>' +
          '</div>' +
          '<p data-err-msg class="mt-1 text-[12px] text-muted leading-snug line-clamp-2"></p>' +
          '<div class="mt-2.5 flex items-center gap-2.5">' +
            '<button type="button" data-err-copy class="inline-flex items-center gap-1.5 h-7 px-2.5 rounded-control border border-hairline text-[11px] font-medium text-ink hover:bg-surface-hover transition-colors cursor-pointer"><i data-lucide="copy" class="w-3 h-3"></i> Salin Log</button>' +
            '<a data-err-link class="text-[11px] font-medium text-primary hover:underline">Detail →</a>' +
          '</div>' +
        '</div>' +
      '</div>';
    el.querySelector("[data-err-title]").textContent = title;
    el.querySelector("[data-err-code]").textContent = ev.code || "unknown";
    el.querySelector("[data-err-meta]").textContent = meta;
    el.querySelector("[data-err-msg]").textContent = cleanMsg || ev.summary || "Terjadi error";
    var copyBtn = el.querySelector("[data-err-copy]");
    copyBtn.setAttribute("data-copy", ev.copy_url || "/settings/app-log");
    var link = el.querySelector("[data-err-link]");
    link.setAttribute("href", ev.detail_url || "/");
    var timer = null, remaining = 20000, started = 0;
    function dismiss() {
      if (timer) clearTimeout(timer);
      el.classList.add("opacity-0", "translate-y-2");
      setTimeout(function () { el.remove(); }, 220);
    }
    function arm() {
      started = Date.now();
      timer = setTimeout(dismiss, remaining);
    }
    el.querySelector("[data-err-close]").onclick = dismiss;
    el.addEventListener("mouseenter", function () {
      if (timer) { clearTimeout(timer); timer = null; remaining = Math.max(3000, remaining - (Date.now() - started)); }
    });
    el.addEventListener("mouseleave", function () { if (!timer) arm(); });
    root.appendChild(el);
    icons();
    requestAnimationFrame(function () { el.classList.remove("opacity-0", "translate-y-2"); });
    arm();
  }

  document.addEventListener("DOMContentLoaded", function () {
    var KEY = "sla-last-err-id";
    var busy = false;
    function getLast() { try { return sessionStorage.getItem(KEY); } catch (e) { return null; } }
    function setLast(v) { try { sessionStorage.setItem(KEY, String(v)); } catch (e) {} }
    function pollErrors() {
      if (busy || document.hidden) return;
      busy = true;
      var last = getLast();
      var url = last === null ? "/api/error-alerts" : ("/api/error-alerts?after_id=" + encodeURIComponent(last));
      fetch(url, { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          if (!d) return;
          if (d.latest_id != null) setLast(d.latest_id);
          if (last !== null && Array.isArray(d.events)) {
            d.events.forEach(showErrorAlert);
          }
        })
        .catch(function () {})
        .finally(function () { busy = false; });
    }
    pollErrors();
    setInterval(pollErrors, 4000);
  });

  // ---------- Sinkronisasi filter/sort/halaman dengan polling 2 detik ----------
  function setVal(id, v) { var el = document.getElementById(id); if (el) el.value = v == null ? "" : v; }
  document.body.addEventListener("htmx:configRequest", function (e) {
    var path = e.detail.path || "";
    if (path.indexOf("/partials/jobs") !== 0 || path.indexOf("/partials/jobs/") === 0) return;
    var p = e.detail.parameters;
    var elt = e.detail.elt;
    var fromToolbar = elt && ["q", "f-status", "f-pos", "f-from", "f-to"].indexOf(elt.id) >= 0;
    if (fromToolbar) p.page = "1";
    setVal("f-page", p.page || "1");
    setVal("f-sort", p.sort || "id");
    setVal("f-dir", p.dir || "desc");
    if (p.view) setVal("f-view", p.view);
    if (elt && elt.classList && (elt.classList.contains("stat-card") || elt.classList.contains("status-filter-btn"))) {
      setVal("f-status", p.status || "");
    }
    var n = ["q", "status", "pos", "date_from", "date_to"].filter(function (k) { return p[k]; }).length;
    var badge = document.getElementById("filter-count");
    if (badge) { badge.textContent = n; badge.classList.toggle("hidden", n === 0); }
  });

  window.resetJobFilters = function () {
    ["q", "f-status", "f-pos", "f-from", "f-to"].forEach(function (id) { setVal(id, ""); });
    setVal("f-page", "1"); setVal("f-sort", "id"); setVal("f-dir", "desc"); setVal("f-view", "latest");
    if (window.htmx) {
      htmx.ajax("GET", "/partials/jobs", {
        target: "#jobs-table", swap: "outerHTML",
        values: { page: "1", sort: "id", dir: "desc", view: "latest" }
      });
    }
  };

  // ---------- Tambah cabang manual (E14) ----------
  window.addManualBranch = function () {
    var kEl = document.getElementById("manual-key");
    var nEl = document.getElementById("manual-name");
    var k = kEl.value.trim(), n = nEl.value.trim();
    if (!k) { showToast("Isi key cabang dulu (mis. outlet-01)", "error"); kEl.focus(); return; }
    var label = document.createElement("label");
    label.className = "flex items-center gap-3 px-3 py-2.5 rounded-control border border-hairline cursor-pointer " +
      "transition-colors has-[:checked]:bg-primary-subtle has-[:checked]:border-primary/30 hover:bg-surface-hover";
    var cb = document.createElement("input");
    cb.type = "checkbox"; cb.name = "branches"; cb.value = k + "|" + (n || k); cb.checked = true;
    cb.className = "w-4 h-4 rounded accent-primary cursor-pointer";
    var key = document.createElement("span");
    key.className = "font-mono text-[12px] text-muted"; key.textContent = k;
    var name = document.createElement("span");
    name.className = "text-[13px] font-medium text-ink"; name.textContent = n || k;
    label.appendChild(cb); label.appendChild(key); label.appendChild(name);
    document.getElementById("manual-branches").appendChild(label);
    kEl.value = ""; nEl.value = ""; kEl.focus();
  };

  // ---------- Preset tanggal & prefill dari job terakhir ----------
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function iso(d) { return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()); }
  function shiftDays(n) { var d = new Date(); d.setDate(d.getDate() + n); return iso(d); }

  function applyJobDates(j) {
    setVal("date-from", j.date_from);
    setVal("date-to", j.date_to);
    var info = document.getElementById("last-job-info");
    var last = document.getElementById("preset-last");
    var has = !!(j.last_from && j.last_to);
    if (info) {
      info.textContent = has ? "Job terakhir: " + j.last_from + " → " + j.last_to : "";
      info.classList.toggle("hidden", !has);
    }
    if (last) last.classList.toggle("hidden", !has);
  }

  function fetchJobDates(accountId) {
    if (!accountId) return Promise.resolve();
    return fetch("/partials/job-dates?account_id=" + encodeURIComponent(accountId), { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); });
  }

  window.setDatePreset = function (kind) {
    var from, to;
    if (kind === "yesterday") { from = to = shiftDays(-1); }
    else if (kind === "7d") { from = shiftDays(-6); to = shiftDays(0); }
    else if (kind === "30d") { from = shiftDays(-29); to = shiftDays(0); }
    else if (kind === "month") { var d = new Date(); from = iso(new Date(d.getFullYear(), d.getMonth(), 1)); to = iso(d); }
    else if (kind === "last") {
      var sel = document.getElementById("account-select");
      fetchJobDates(sel && sel.value)
        .then(function (j) { if (j) applyJobDates(j); })
        .catch(function () { showToast("Gagal memuat rentang job terakhir", "error"); });
      return;
    } else { return; }
    setVal("date-from", from);
    setVal("date-to", to);
  };

  // Saat akun dipilih: isi tanggal sambung job terakhir (htmx swap cabang tetap jalan terpisah)
  document.addEventListener("change", function (e) {
    if (!e.target || e.target.id !== "account-select") return;
    if (!e.target.value) {
      var info = document.getElementById("last-job-info");
      var last = document.getElementById("preset-last");
      if (info) { info.textContent = ""; info.classList.add("hidden"); }
      if (last) last.classList.add("hidden");
      return;
    }
    fetchJobDates(e.target.value)
      .then(function (j) { if (j) applyJobDates(j); })
      .catch(function () { /* biarkan tanggal saat ini bila fetch gagal */ });
  });
  // Muat state job terakhir utk akun terpilih saat halaman pertama dibuka
  document.addEventListener("DOMContentLoaded", function () {
    var sel = document.getElementById("account-select");
    if (sel && sel.value) {
      fetchJobDates(sel.value).then(function (j) { if (j) applyJobDates(j); }).catch(function () {});
    }
  });

  // ---------- Pilih semua / kosongkan cabang ----------
  window.toggleAllBranches = function (checked, selector) {
    var q = selector || "#branch-candidates input[name=branches], #manual-branches input[name=branches]";
    var boxes = document.querySelectorAll(q);
    for (var i = 0; i < boxes.length; i++) boxes[i].checked = checked;
  };

  // ---------- Searchable dropdown POS & Akun (delegated — aman setelah htmx swap) ----------
  function closePosCombos() {
    document.querySelectorAll("[data-pos-menu]").forEach(function (m) { m.classList.add("hidden"); });
    document.querySelectorAll("[data-pos-trigger]").forEach(function (b) { b.setAttribute("aria-expanded", "false"); });
  }
  document.addEventListener("click", function (e) {
    var trig = e.target.closest("[data-pos-trigger]");
    if (trig && !trig.disabled) {
      var box = trig.closest("[data-pos-combo]");
      var menu = box && box.querySelector("[data-pos-menu]");
      var wasOpen = menu && !menu.classList.contains("hidden");
      closePosCombos();
      if (menu && !wasOpen) {
        menu.classList.remove("hidden");
        trig.setAttribute("aria-expanded", "true");
        var inp = menu.querySelector("[data-pos-filter]");
        if (inp) { inp.value = ""; inp.dispatchEvent(new Event("input", { bubbles: true })); inp.focus(); }
      }
      return;
    }
    var opt = e.target.closest("[data-pos-value]");
    if (opt && !opt.disabled) {
      var box2 = opt.closest("[data-pos-combo]");
      var val = opt.getAttribute("data-pos-value");
      var txt = opt.getAttribute("data-pos-text") || opt.textContent.trim();
      var hidden = box2 && box2.querySelector("[data-pos-input]");
      var lbl = box2 && box2.querySelector("[data-pos-label]");
      if (lbl) lbl.textContent = txt;
      if (box2) {
        box2.querySelectorAll("[data-pos-value]").forEach(function (b) {
          var on = b === opt;
          b.classList.toggle("bg-primary-subtle", on);
          b.classList.toggle("text-primary", on);
          b.classList.toggle("font-semibold", on);
          b.classList.toggle("text-ink", !on);
        });
      }
      closePosCombos();
      if (hidden && hidden.value !== val) {
        hidden.value = val;
        hidden.dispatchEvent(new Event("change", { bubbles: true }));
      }
      return;
    }
    if (!e.target.closest("[data-pos-menu]")) closePosCombos();
  });
  document.addEventListener("input", function (e) {
    var inp = e.target.closest("[data-pos-filter]");
    if (!inp) return;
    var menu = inp.closest("[data-pos-menu]");
    var q = inp.value.trim().toLowerCase();
    var shown = 0;
    menu.querySelectorAll("[data-pos-item]").forEach(function (el) {
      var ok = !q || el.getAttribute("data-pos-item").indexOf(q) >= 0;
      el.classList.toggle("hidden", !ok);
      if (ok) shown++;
    });
    var empty = menu.querySelector("[data-pos-empty]");
    if (empty) empty.classList.toggle("hidden", shown > 0);
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && e.target && e.target.matches("[data-pos-filter]")) {
      e.preventDefault();
      var menu = e.target.closest("[data-pos-menu]");
      var first = menu && menu.querySelector("[data-pos-item]:not(.hidden):not([disabled])");
      if (first) first.click();
    }
  });

  // ---------- Pengaturan Auto-Run saat PC nyala (Electron IPC preload) ----------
  document.addEventListener("DOMContentLoaded", function () {
    var cb = document.getElementById("autostart-toggle");
    var note = document.getElementById("autostart-note");
    if (!cb) return;
    function setNote(text, active) {
      if (note) note.textContent = text;
      cb.classList.toggle("opacity-50", !active);
    }
    if (!window.slaDesktop || typeof window.slaDesktop.getAutoStart !== "function") {
      cb.disabled = true;
      setNote("Hanya aktif di aplikasi desktop terpasang (.exe)", false);
      return;
    }
    window.slaDesktop.getAutoStart().then(function (res) {
      if (!res || !res.supported) {
        cb.disabled = true;
        cb.checked = false;
        var reason = res && res.reason === "dev"
          ? "Hanya aktif di aplikasi desktop terpasang (.exe)"
          : "Tidak didukung pada sistem operasi ini";
        setNote(reason, false);
        return;
      }
      cb.disabled = false;
      cb.checked = !!res.enabled;
      setNote(res.enabled ? "Aktif — aplikasi otomatis terbuka saat PC nyala" : "Nonaktif", true);
    }).catch(function () {
      cb.disabled = true;
      setNote("Gagal membaca status startup OS", false);
    });
    cb.addEventListener("change", function () {
      var want = cb.checked;
      cb.disabled = true;
      window.slaDesktop.setAutoStart(want).then(function (res) {
        cb.disabled = false;
        var actual = !!(res && res.enabled);
        cb.checked = actual;
        setNote(actual ? "Aktif — aplikasi otomatis terbuka saat PC nyala" : "Nonaktif", true);
        if (actual === want) {
          showToast(actual
            ? "Auto-run saat PC nyala diaktifkan"
            : "Auto-run saat PC nyala dinonaktifkan", "success");
        } else {
          showToast("OS menolak perubahan startup — cek Task Manager → Startup Apps", "warning");
        }
      }).catch(function () {
        cb.disabled = false;
        cb.checked = !want;
        showToast("Gagal mengubah pengaturan startup OS", "error");
      });
    });
  });
})();