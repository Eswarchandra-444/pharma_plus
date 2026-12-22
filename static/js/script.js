/* ==========================================================================
   MediStock — Client Application Controller
   Connects every template view to Flask REST APIs with clean SVG visuals,
   accessible modals, toast feedback, and role-aware actions.
   ========================================================================== */

(function () {
  "use strict";

  const metaEl = document.getElementById("appMeta");
  const META = metaEl ? JSON.parse(metaEl.textContent || "{}") : {};
  const ROLE = document.body.dataset.role || META.role || "";
  const PAGE = document.body.dataset.page || "";
  const CAN_WRITE = ROLE === "admin" || ROLE === "pharmacist";
  const IS_ADMIN = ROLE === "admin";

  const state = {
    suppliers: [],
    medicines: [],
  };

  /* ------------------------------------------------------------------------
     Utilities
     ------------------------------------------------------------------------ */

  function esc(val) {
    if (val === null || val === undefined) return "";
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtCurrency(n) {
    const num = Number(n || 0);
    return "$" + num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtNum(n) {
    return Number(n || 0).toLocaleString("en-US");
  }

  function fmtDateTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return esc(String(iso).slice(0, 16));
    return d.toLocaleString("en-US", {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function debounce(fn, ms) {
    let timer;
    return function (...args) {
      clearTimeout(timer);
      timer = setTimeout(() => fn.apply(this, args), ms);
    };
  }

  function toast(message, type = "success") {
    const container = document.getElementById("toastContainer");
    if (!container) return;
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transform = "translateY(8px)";
      el.style.transition = "all 180ms ease";
      setTimeout(() => el.remove(), 200);
    }, 3600);
  }

  async function api(url, options = {}) {
    const opts = {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    };
    const res = await fetch(url, opts);
    if (res.status === 401 && !url.includes("/api/auth/login")) {
      window.location.href = "/login?next=" + encodeURIComponent(window.location.pathname);
      throw new Error("Session expired.");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const detail = Array.isArray(data.details) ? " " + data.details.join(" ") : "";
      throw new Error((data.error || `Request failed (${res.status})`) + detail);
    }
    return data;
  }

  function updateAlertBadges(count) {
    const n = Number(count || 0);
    ["sidebarAlertBadge", "topbarAlertBadge"].forEach((id) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = n;
      el.style.display = n > 0 ? "inline-flex" : "none";
    });
  }

  /* ------------------------------------------------------------------------
     Badge Helpers
     ------------------------------------------------------------------------ */

  function stockBadge(status) {
    const map = {
      IN_STOCK: ["badge-success", "In Stock"],
      LOW_STOCK: ["badge-warning", "Low Stock"],
      CRITICAL: ["badge-danger", "Critical"],
      OUT_OF_STOCK: ["badge-danger", "Out of Stock"],
    };
    const [cls, label] = map[status] || ["badge-neutral", status || "Unknown"];
    return `<span class="badge ${cls}">${esc(label)}</span>`;
  }

  function expiryBadge(status, days) {
    if (status === "EXPIRED") {
      return `<span class="badge badge-danger">Expired (${Math.abs(days)}d ago)</span>`;
    }
    if (status === "EXPIRING_SOON") {
      return `<span class="badge ${days <= 7 ? "badge-danger" : "badge-warning"}">Exp. in ${days}d</span>`;
    }
    if (status === "EXPIRING_QUARTER") {
      return `<span class="badge badge-info">${days}d left</span>`;
    }
    return `<span class="text-muted" style="font-size:0.75rem;">${days !== null && days !== undefined ? `${days}d left` : "Valid"}</span>`;
  }

  function severityBadge(sev) {
    const cls = sev === "CRITICAL" ? "badge-danger" : sev === "WARNING" ? "badge-warning" : "badge-info";
    return `<span class="badge ${cls}">${esc(sev || "INFO")}</span>`;
  }

  function movementBadge(type) {
    const map = {
      RESTOCK: ["badge-success", "Restock"],
      DISPENSE: ["badge-warning", "Dispense"],
      RETURN: ["badge-info", "Return"],
      ADJUSTMENT: ["badge-neutral", "Adjustment"],
      EXPIRED_WRITEOFF: ["badge-danger", "Write-off"],
    };
    const [cls, label] = map[type] || ["badge-neutral", type];
    return `<span class="badge ${cls}">${esc(label)}</span>`;
  }

  function orderStatusBadge(status) {
    const map = {
      PENDING: ["badge-warning", "Pending"],
      APPROVED: ["badge-info", "Approved"],
      RECEIVED: ["badge-success", "Received"],
      CANCELLED: ["badge-neutral", "Cancelled"],
    };
    const [cls, label] = map[status] || ["badge-neutral", status];
    return `<span class="badge ${cls}">${esc(label)}</span>`;
  }

  /* ------------------------------------------------------------------------
     Modal Manager
     ------------------------------------------------------------------------ */

  const modalOverlay = document.getElementById("modalOverlay");
  const modalDialog = document.getElementById("modalDialog");
  const modalTitle = document.getElementById("modalTitle");
  const modalBody = document.getElementById("modalBody");
  const modalFooter = document.getElementById("modalFooter");

  function openModal({ title, bodyHtml, footerHtml = "", size = "" }) {
    if (!modalOverlay) return;
    modalTitle.textContent = title;
    modalBody.innerHTML = bodyHtml;
    modalFooter.innerHTML = footerHtml;
    modalDialog.className = "modal-dialog" + (size ? ` modal-${size}` : "");
    modalOverlay.classList.add("open");
  }

  function closeModal() {
    if (modalOverlay) modalOverlay.classList.remove("open");
  }

  function confirmModal({ title = "Confirm Action", message, confirmText = "Confirm", danger = false, onConfirm }) {
    openModal({
      title,
      size: "sm",
      bodyHtml: `<p class="text-secondary" style="font-size:0.88rem;line-height:1.55;">${esc(message)}</p>`,
      footerHtml: `
        <button type="button" class="btn btn-secondary" id="cfmCancelBtn">Cancel</button>
        <button type="button" class="btn ${danger ? "btn-danger" : "btn-primary"}" id="cfmOkBtn">${esc(confirmText)}</button>
      `,
    });
    document.getElementById("cfmCancelBtn")?.addEventListener("click", closeModal);
    document.getElementById("cfmOkBtn")?.addEventListener("click", async () => {
      const btn = document.getElementById("cfmOkBtn");
      if (btn) btn.disabled = true;
      try {
        await onConfirm();
        closeModal();
      } catch (err) {
        toast(err.message, "error");
        if (btn) btn.disabled = false;
      }
    });
  }

  document.getElementById("modalCloseBtn")?.addEventListener("click", closeModal);
  modalOverlay?.addEventListener("click", (e) => {
    if (e.target === modalOverlay) closeModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeModal();
  });

  /* ------------------------------------------------------------------------
     Global Shell (Sidebar toggle, Logout, Tabs)
     ------------------------------------------------------------------------ */

  const sidebar = document.getElementById("sidebar");
  const backdrop = document.getElementById("sidebarBackdrop");
  document.getElementById("mobileMenuBtn")?.addEventListener("click", () => {
    sidebar?.classList.toggle("open");
    backdrop?.classList.toggle("open");
  });
  backdrop?.addEventListener("click", () => {
    sidebar?.classList.remove("open");
    backdrop?.classList.remove("open");
  });

  document.getElementById("logoutBtn")?.addEventListener("click", async () => {
    try {
      await api("/api/auth/logout", { method: "POST" });
    } catch (_) {
      // Redirect regardless
    }
    window.location.href = "/login";
  });

  function wireTabs() {
    document.querySelectorAll(".tab-btn[data-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const targetId = btn.dataset.tab;
        const bar = btn.closest(".tabs");
        bar.querySelectorAll(".tab-btn").forEach((b) => {
          b.classList.remove("active");
          const sec = document.getElementById(b.dataset.tab);
          if (sec) sec.style.display = "none";
        });
        btn.classList.add("active");
        const targetSec = document.getElementById(targetId);
        if (targetSec) targetSec.style.display = "block";
      });
    });
  }

  async function ensureSuppliersLoaded() {
    if (state.suppliers.length) return state.suppliers;
    try {
      const data = await api("/api/suppliers");
      state.suppliers = data.suppliers || [];
    } catch (_) {
      state.suppliers = [];
    }
    return state.suppliers;
  }

  async function ensureMedicinesLoaded() {
    try {
      const data = await api("/api/medicines");
      state.medicines = data.medicines || [];
    } catch (_) {
      state.medicines = [];
    }
    return state.medicines;
  }

  /* ------------------------------------------------------------------------
     Shared Stock Adjustment Modal (Restock / Dispense / Return / Adjust)
     ------------------------------------------------------------------------ */

  function openAdjustModal(med, defaultType, onDone) {
    const allowedOptions = CAN_WRITE
      ? [
          ["RESTOCK", "Restock (Add Delivery)"],
          ["DISPENSE", "Dispense to Ward"],
          ["RETURN", "Ward Return (+)"],
          ["ADJUSTMENT", "Cycle Count Adjustment (+/-)"],
          ["EXPIRED_WRITEOFF", "Expired Batch Write-off (-)"],
        ]
      : [
          ["DISPENSE", "Dispense / Request for Ward"],
          ["RETURN", "Return Unused Stock (+)"],
        ];
    const selectedType = defaultType || (CAN_WRITE ? "RESTOCK" : "DISPENSE");
    const deptOptions = (META.departments || [])
      .map((d) => `<option value="${esc(d)}">${esc(d)}</option>`)
      .join("");

    openModal({
      title: `Adjust Stock · ${med.name}`,
      size: "sm",
      bodyHtml: `
        <div style="margin-bottom:14px;padding:10px 12px;background:var(--bg-subtle);border:1px solid var(--border-light);border-radius:var(--radius-sm);font-size:0.83rem;">
          <div><strong>${esc(med.sku)}</strong> · Batch <span class="mono">${esc(med.batch_number || "N/A")}</span></div>
          <div class="text-muted" style="margin-top:2px;">Current Stock: <strong>${fmtNum(med.quantity)} ${esc(med.unit)}</strong> · Reorder Level: ${fmtNum(med.reorder_level)}</div>
        </div>
        <form id="adjustStockForm" class="form-grid">
          <div class="form-field full">
            <label for="adjType">Movement Type</label>
            <select class="select" id="adjType" required>
              ${allowedOptions.map(([v, l]) => `<option value="${v}" ${v === selectedType ? "selected" : ""}>${esc(l)}</option>`).join("")}
            </select>
          </div>
          <div class="form-field">
            <label for="adjQty" id="adjQtyLabel">Quantity (${esc(med.unit)})</label>
            <input type="number" class="input" id="adjQty" value="10" required>
            <span class="hint" id="adjQtyHint">Positive whole number</span>
          </div>
          <div class="form-field">
            <label for="adjDept">Department / Ward</label>
            <select class="select" id="adjDept">${deptOptions}</select>
          </div>
          <div class="form-field" id="adjBatchWrap" style="display:none;">
            <label for="adjBatch">New Batch (optional)</label>
            <input type="text" class="input" id="adjBatch" placeholder="${esc(med.batch_number || "")}">
          </div>
          <div class="form-field" id="adjExpiryWrap" style="display:none;">
            <label for="adjExpiry">New Expiry (optional)</label>
            <input type="date" class="input" id="adjExpiry">
          </div>
          <div class="form-field full">
            <label for="adjReason">Reason / Reference</label>
            <input type="text" class="input" id="adjReason" placeholder="e.g. Emergency ward requisition or supplier invoice #">
          </div>
        </form>
      `,
      footerHtml: `
        <button type="button" class="btn btn-secondary" id="adjCancelBtn">Cancel</button>
        <button type="button" class="btn btn-primary" id="adjSubmitBtn">Confirm Update</button>
      `,
    });

    const typeSel = document.getElementById("adjType");
    const syncFields = () => {
      const t = typeSel.value;
      const isRestock = t === "RESTOCK";
      document.getElementById("adjBatchWrap").style.display = isRestock ? "flex" : "none";
      document.getElementById("adjExpiryWrap").style.display = isRestock ? "flex" : "none";
      document.getElementById("adjQtyHint").textContent =
        t === "ADJUSTMENT" ? "Use negative (e.g. -5) or positive (e.g. +5)" : "Positive whole number";
    };
    typeSel.addEventListener("change", syncFields);
    syncFields();

    document.getElementById("adjCancelBtn").addEventListener("click", closeModal);
    document.getElementById("adjSubmitBtn").addEventListener("click", async () => {
      const btn = document.getElementById("adjSubmitBtn");
      const payload = {
        movement_type: typeSel.value,
        quantity: Number(document.getElementById("adjQty").value),
        department: document.getElementById("adjDept").value,
        reason: document.getElementById("adjReason").value.trim(),
        batch_number: document.getElementById("adjBatch").value.trim(),
        expiry_date: document.getElementById("adjExpiry").value,
      };
      btn.disabled = true;
      try {
        const res = await api(`/api/medicines/${encodeURIComponent(med.medicine_id)}/adjust`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        toast(res.message, "success");
        if (res.monitor && res.monitor.new_alerts > 0) {
          toast(`${res.monitor.new_alerts} new automated alert(s) triggered & sent to SNS log.`, "warning");
        }
        closeModal();
        if (typeof onDone === "function") onDone();
      } catch (err) {
        toast(err.message, "error");
        btn.disabled = false;
      }
    });
  }

  /* ------------------------------------------------------------------------
     Shared Medicine Add/Edit Modal
     ------------------------------------------------------------------------ */

  async function openMedicineFormModal(existing, onDone) {
    const suppliers = await ensureSuppliersLoaded();
    const isEdit = Boolean(existing);
    const m = existing || {
      category: (META.categories || [])[0] || "Analgesics",
      unit: (META.units || [])[0] || "Tablets",
      storage_condition: (META.storage_conditions || [])[0] || "Room Temp (15-25°C)",
      quantity: 100,
      reorder_level: 30,
      unit_price: 2.5,
      prescription_required: true,
    };

    openModal({
      title: isEdit ? `Edit Medicine · ${m.name}` : "Add New Medicine",
      size: "lg",
      bodyHtml: `
        <form id="medForm" class="form-grid">
          <div class="form-field">
            <label for="medName">Medicine Name *</label>
            <input type="text" class="input" id="medName" value="${esc(m.name || "")}" placeholder="e.g. Amoxicillin 500mg" required>
          </div>
          <div class="form-field">
            <label for="medGeneric">Generic Name</label>
            <input type="text" class="input" id="medGeneric" value="${esc(m.generic_name || "")}" placeholder="e.g. Amoxicillin Trihydrate">
          </div>
          <div class="form-field">
            <label for="medSku">SKU / NDC Code *</label>
            <input type="text" class="input mono" id="medSku" value="${esc(m.sku || "")}" placeholder="e.g. AMX-500-CAP" required>
          </div>
          <div class="form-field">
            <label for="medCategory">Category *</label>
            <select class="select" id="medCategory">
              ${(META.categories || []).map((c) => `<option value="${esc(c)}" ${c === m.category ? "selected" : ""}>${esc(c)}</option>`).join("")}
            </select>
          </div>
          <div class="form-field">
            <label for="medBatch">Batch Number</label>
            <input type="text" class="input mono" id="medBatch" value="${esc(m.batch_number || "")}" placeholder="e.g. AMX26-102A">
          </div>
          <div class="form-field">
            <label for="medSupplier">Supplier</label>
            <select class="select" id="medSupplier">
              <option value="">— Select supplier —</option>
              ${suppliers.map((s) => `<option value="${esc(s.supplier_id)}" ${s.supplier_id === m.supplier_id ? "selected" : ""}>${esc(s.name)}</option>`).join("")}
            </select>
          </div>
          <div class="form-field">
            <label for="medQty">Quantity on Hand *</label>
            <input type="number" class="input" id="medQty" min="0" value="${esc(m.quantity)}" required>
          </div>
          <div class="form-field">
            <label for="medUnit">Unit *</label>
            <select class="select" id="medUnit">
              ${(META.units || []).map((u) => `<option value="${esc(u)}" ${u === m.unit ? "selected" : ""}>${esc(u)}</option>`).join("")}
            </select>
          </div>
          <div class="form-field">
            <label for="medReorder">Reorder Level *</label>
            <input type="number" class="input" id="medReorder" min="0" value="${esc(m.reorder_level)}" required>
          </div>
          <div class="form-field">
            <label for="medPrice">Unit Price (USD) *</label>
            <input type="number" class="input" id="medPrice" min="0" step="0.01" value="${esc(m.unit_price)}" required>
          </div>
          <div class="form-field">
            <label for="medExpiry">Expiry Date *</label>
            <input type="date" class="input" id="medExpiry" value="${esc(m.expiry_date || "")}" required>
          </div>
          <div class="form-field">
            <label for="medStorage">Storage Condition</label>
            <select class="select" id="medStorage">
              ${(META.storage_conditions || []).map((s) => `<option value="${esc(s)}" ${s === m.storage_condition ? "selected" : ""}>${esc(s)}</option>`).join("")}
            </select>
          </div>
          <div class="form-field">
            <label for="medLocation">Rack / Ward Location</label>
            <input type="text" class="input" id="medLocation" value="${esc(m.location || "")}" placeholder="e.g. Rack A1 · Bin 04">
          </div>
          <div class="form-field">
            <label for="medManufacturer">Manufacturer</label>
            <input type="text" class="input" id="medManufacturer" value="${esc(m.manufacturer || "")}" placeholder="e.g. Apex Labs">
          </div>
          <div class="form-field full">
            <label class="checkbox-row">
              <input type="checkbox" id="medRx" ${m.prescription_required !== false ? "checked" : ""}>
              Prescription required (Rx / controlled handling)
            </label>
          </div>
          <div class="form-field full">
            <label for="medNotes">Clinical / Handling Notes</label>
            <textarea class="textarea" id="medNotes" placeholder="Cold-chain notes, high-alert double check, etc.">${esc(m.notes || "")}</textarea>
          </div>
        </form>
      `,
      footerHtml: `
        <button type="button" class="btn btn-secondary" id="medCancelBtn">Cancel</button>
        <button type="button" class="btn btn-primary" id="medSaveBtn">${isEdit ? "Save Changes" : "Add Medicine"}</button>
      `,
    });

    document.getElementById("medCancelBtn").addEventListener("click", closeModal);
    document.getElementById("medSaveBtn").addEventListener("click", async () => {
      const btn = document.getElementById("medSaveBtn");
      const payload = {
        name: document.getElementById("medName").value.trim(),
        generic_name: document.getElementById("medGeneric").value.trim(),
        sku: document.getElementById("medSku").value.trim(),
        category: document.getElementById("medCategory").value,
        batch_number: document.getElementById("medBatch").value.trim(),
        supplier_id: document.getElementById("medSupplier").value,
        quantity: Number(document.getElementById("medQty").value),
        unit: document.getElementById("medUnit").value,
        reorder_level: Number(document.getElementById("medReorder").value),
        unit_price: Number(document.getElementById("medPrice").value),
        expiry_date: document.getElementById("medExpiry").value,
        storage_condition: document.getElementById("medStorage").value,
        location: document.getElementById("medLocation").value.trim(),
        manufacturer: document.getElementById("medManufacturer").value.trim(),
        prescription_required: document.getElementById("medRx").checked,
        notes: document.getElementById("medNotes").value.trim(),
      };
      btn.disabled = true;
      try {
        const res = await api(
          isEdit ? `/api/medicines/${encodeURIComponent(m.medicine_id)}` : "/api/medicines",
          {
            method: isEdit ? "PUT" : "POST",
            body: JSON.stringify(payload),
          }
        );
        toast(res.message, "success");
        closeModal();
        if (typeof onDone === "function") onDone();
      } catch (err) {
        toast(err.message, "error");
        btn.disabled = false;
      }
    });
  }

  /* ------------------------------------------------------------------------
     Shared Medicine Detail & History Modal
     ------------------------------------------------------------------------ */

  async function openMedicineDetailModal(medicineId) {
    openModal({
      title: "Medicine Batch Details",
      size: "lg",
      bodyHtml: `<div class="loading-row"><span class="spinner"></span> Loading record…</div>`,
      footerHtml: `<button type="button" class="btn btn-secondary" id="detCloseBtn">Close</button>`,
    });
    document.getElementById("detCloseBtn").addEventListener("click", closeModal);
    try {
      const { medicine: m, movements } = await api(`/api/medicines/${encodeURIComponent(medicineId)}`);
      modalTitle.textContent = `${m.name} (${m.sku})`;
      modalBody.innerHTML = `
        <div class="grid-2" style="margin-bottom:16px;">
          <div class="kv-list">
            <div class="kv-row"><span class="kv-key">Generic Name</span><span class="kv-val">${esc(m.generic_name || "—")}</span></div>
            <div class="kv-row"><span class="kv-key">Category</span><span class="kv-val">${esc(m.category)}</span></div>
            <div class="kv-row"><span class="kv-key">Batch Number</span><span class="kv-val mono">${esc(m.batch_number || "—")}</span></div>
            <div class="kv-row"><span class="kv-key">Supplier</span><span class="kv-val">${esc(m.supplier_name || "—")}</span></div>
            <div class="kv-row"><span class="kv-key">Storage</span><span class="kv-val">${esc(m.storage_condition || "—")}</span></div>
          </div>
          <div class="kv-list">
            <div class="kv-row"><span class="kv-key">Quantity</span><span class="kv-val">${fmtNum(m.quantity)} ${esc(m.unit)} ${stockBadge(m.stock_status)}</span></div>
            <div class="kv-row"><span class="kv-key">Reorder Level</span><span class="kv-val">${fmtNum(m.reorder_level)} ${esc(m.unit)}</span></div>
            <div class="kv-row"><span class="kv-key">Unit Price / Value</span><span class="kv-val">${fmtCurrency(m.unit_price)} · ${fmtCurrency(m.stock_value)}</span></div>
            <div class="kv-row"><span class="kv-key">Expiry Date</span><span class="kv-val">${esc(m.expiry_date)} ${expiryBadge(m.expiry_status, m.days_to_expiry)}</span></div>
            <div class="kv-row"><span class="kv-key">Location</span><span class="kv-val">${esc(m.location || "—")}</span></div>
          </div>
        </div>
        ${m.notes ? `<div style="padding:10px 12px;background:var(--bg-subtle);border-radius:var(--radius-sm);font-size:0.82rem;margin-bottom:16px;"><strong>Notes:</strong> ${esc(m.notes)}</div>` : ""}
        <h4 style="font-size:0.86rem;margin-bottom:8px;">Audit History (${movements.length})</h4>
        <div class="table-scroll" style="border:1px solid var(--border-light);border-radius:var(--radius-sm);">
          <table class="data-table">
            <thead><tr><th>When</th><th>Type</th><th>Change</th><th>Balance</th><th>Dept / User</th></tr></thead>
            <tbody>
              ${movements.length ? movements.map((mv) => `
                <tr>
                  <td style="font-size:0.78rem;">${fmtDateTime(mv.created_at)}</td>
                  <td>${movementBadge(mv.movement_type)}</td>
                  <td class="mono fw-600 ${mv.quantity_change >= 0 ? "text-success" : "text-danger"}">${mv.quantity_change >= 0 ? "+" : ""}${mv.quantity_change}</td>
                  <td class="mono">${mv.previous_quantity} → ${mv.new_quantity}</td>
                  <td style="font-size:0.78rem;">${esc(mv.department)} <span class="text-muted">(${esc(mv.performed_by)})</span></td>
                </tr>
              `).join("") : `<tr><td colspan="5" class="text-center text-muted">No stock movements recorded yet.</td></tr>`}
            </tbody>
          </table>
        </div>
      `;
    } catch (err) {
      modalBody.innerHTML = `<div class="auth-error" style="display:block;">${esc(err.message)}</div>`;
    }
  }

  /* ------------------------------------------------------------------------
     SVG Chart Builders
     ------------------------------------------------------------------------ */

  function renderMovementBarChart(container, trend) {
    if (!container) return;
    if (!trend || !trend.length) {
      container.innerHTML = `<div class="empty-state"><p>No movement activity recorded in the last 7 days.</p></div>`;
      return;
    }
    const maxVal = Math.max(10, ...trend.flatMap((d) => [d.restocked, d.dispensed]));
    const W = 640;
    const H = 220;
    const padL = 42;
    const padR = 16;
    const padT = 16;
    const padB = 34;
    const chartW = W - padL - padR;
    const chartH = H - padT - padB;
    const slotW = chartW / trend.length;
    const barW = Math.min(20, Math.max(10, slotW * 0.28));

    let grid = "";
    for (let i = 0; i <= 4; i++) {
      const val = Math.round((maxVal * i) / 4);
      const y = padT + chartH - (chartH * i) / 4;
      grid += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#e7edf0" stroke-width="1"/>`;
      grid += `<text x="${padL - 8}" y="${y + 4}" text-anchor="end" font-size="10.5" fill="#70848e">${val}</text>`;
    }

    let bars = "";
    trend.forEach((d, idx) => {
      const cx = padL + slotW * idx + slotW / 2;
      const rH = (d.restocked / maxVal) * chartH;
      const dH = (d.dispensed / maxVal) * chartH;
      const rx1 = cx - barW - 2;
      const rx2 = cx + 2;
      bars += `<g>
        <rect x="${rx1}" y="${padT + chartH - rH}" width="${barW}" height="${Math.max(rH, d.restocked > 0 ? 3 : 0)}" rx="3" fill="#0b6e6e">
          <title>${esc(d.label)} · Restocked: ${d.restocked}</title>
        </rect>
        <rect x="${rx2}" y="${padT + chartH - dH}" width="${barW}" height="${Math.max(dH, d.dispensed > 0 ? 3 : 0)}" rx="3" fill="#e07a24">
          <title>${esc(d.label)} · Dispensed: ${d.dispensed}</title>
        </rect>
        <text x="${cx}" y="${H - 12}" text-anchor="middle" font-size="11" fill="#596d77">${esc(d.label)}</text>
      </g>`;
    });

    container.innerHTML = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block;" role="img" aria-label="7-day stock movement bar chart">${grid}${bars}</svg>`;
  }

  function renderHealthDonut(container, dist) {
    if (!container) return;
    const segments = [
      { key: "IN_STOCK", label: "In Stock", color: "#137950", count: dist.IN_STOCK || 0 },
      { key: "LOW_STOCK", label: "Low Stock", color: "#d97706", count: dist.LOW_STOCK || 0 },
      { key: "CRITICAL", label: "Critical", color: "#dc2626", count: dist.CRITICAL || 0 },
      { key: "OUT_OF_STOCK", label: "Out of Stock", color: "#7f1d1d", count: dist.OUT_OF_STOCK || 0 },
    ];
    const total = segments.reduce((s, x) => s + x.count, 0) || 1;
    const r = 56;
    const circ = 2 * Math.PI * r;
    let offset = 0;

    const arcs = segments
      .filter((s) => s.count > 0)
      .map((s) => {
        const dash = (s.count / total) * circ;
        const arc = `<circle cx="72" cy="72" r="${r}" fill="none" stroke="${s.color}" stroke-width="18" stroke-dasharray="${dash} ${circ - dash}" stroke-dashoffset="${-offset}" transform="rotate(-90 72 72)"/>`;
        offset += dash;
        return arc;
      })
      .join("");

    const healthyPct = Math.round(((dist.IN_STOCK || 0) / total) * 100);

    container.innerHTML = `
      <div class="donut-layout">
        <svg width="144" height="144" viewBox="0 0 144 144" role="img" aria-label="Stock health donut chart">
          <circle cx="72" cy="72" r="${r}" fill="none" stroke="#edf2f4" stroke-width="18"/>
          ${arcs}
          <text x="72" y="69" text-anchor="middle" font-size="22" font-weight="700" fill="#122128">${healthyPct}%</text>
          <text x="72" y="86" text-anchor="middle" font-size="10.5" fill="#697d87">Healthy SKUs</text>
        </svg>
        <div class="donut-stats">
          ${segments.map((s) => `
            <div class="donut-stat-row">
              <span class="legend-item"><span class="legend-swatch" style="background:${s.color};border-radius:50%;"></span>${s.label}</span>
              <strong class="tabular">${s.count}</strong>
            </div>
          `).join("")}
        </div>
      </div>
    `;
  }

  /* ------------------------------------------------------------------------
     PAGE: Dashboard
     ------------------------------------------------------------------------ */

  async function initDashboard() {
    async function load() {
      try {
        const data = await api("/api/dashboard");
        const k = data.kpis;
        updateAlertBadges(k.active_alerts);
        document.getElementById("dashboardUpdatedLabel").textContent =
          `Updated ${new Date().toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit" })} · ${data.mode === "AWS" ? "Amazon DynamoDB" : "Local Demo Store"}`;
        document.getElementById("kpiTotalSkus").textContent = fmtNum(k.total_skus);
        document.getElementById("kpiTotalUnits").textContent = `${fmtNum(k.total_units)} units on hand`;
        document.getElementById("kpiTotalValue").textContent = fmtCurrency(k.total_value);
        document.getElementById("kpiPendingReorders").textContent = `${fmtNum(k.pending_reorders)} open reorder request(s)`;
        document.getElementById("kpiLowStock").textContent = fmtNum(k.low_stock_count);
        document.getElementById("kpiOutOfStock").textContent = `${fmtNum(k.out_of_stock_count)} completely depleted`;
        document.getElementById("kpiActiveAlerts").textContent = fmtNum(k.active_alerts);
        document.getElementById("kpiExpiryDetail").textContent = `${k.expiring_soon_count} expiring soon · ${k.expired_count} expired`;

        const banner = document.getElementById("dashAlertBanner");
        if (k.critical_alerts > 0) {
          banner.innerHTML = `
            <div class="notice-banner">
              <div class="notice-banner-left">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
                <span><strong>${k.critical_alerts} critical alert(s)</strong> require immediate pharmacy action (${k.out_of_stock_count} out of stock, ${k.expired_count} expired).</span>
              </div>
              <a href="/alerts" class="btn btn-danger btn-sm">Review Alerts</a>
            </div>`;
        } else {
          banner.innerHTML = "";
        }

        renderMovementBarChart(document.getElementById("movementChartContainer"), data.movement_trend);
        renderHealthDonut(document.getElementById("healthDonutContainer"), data.status_distribution);

        // Attention table
        const attBody = document.getElementById("attentionTableBody");
        if (!data.attention_medicines.length) {
          attBody.innerHTML = `<tr><td colspan="5" class="empty-state"><p>All medicines are well-stocked and within safe expiry windows.</p></td></tr>`;
        } else {
          attBody.innerHTML = data.attention_medicines.map((m) => `
            <tr>
              <td>
                <div class="cell-primary">${esc(m.name)}</div>
                <div class="cell-sub mono">${esc(m.sku)} · ${esc(m.location || "")}</div>
              </td>
              <td class="tabular"><strong>${fmtNum(m.quantity)}</strong> <span class="text-muted">/ ${fmtNum(m.reorder_level)} ${esc(m.unit)}</span></td>
              <td class="tabular" style="font-size:0.81rem;">${esc(m.expiry_date)}<div>${expiryBadge(m.expiry_status, m.days_to_expiry)}</div></td>
              <td>${stockBadge(m.stock_status)}</td>
              <td class="text-right">
                <button type="button" class="btn btn-soft btn-sm js-quick-adjust" data-id="${esc(m.medicine_id)}">${CAN_WRITE ? "Restock" : "Dispense"}</button>
              </td>
            </tr>
          `).join("");
          attBody.querySelectorAll(".js-quick-adjust").forEach((btn) => {
            btn.addEventListener("click", () => {
              const med = data.attention_medicines.find((x) => x.medicine_id === btn.dataset.id);
              if (med) openAdjustModal(med, CAN_WRITE ? "RESTOCK" : "DISPENSE", load);
            });
          });
        }

        // Active alerts feed
        const alertsFeed = document.getElementById("dashAlertsFeed");
        if (!data.top_alerts.length) {
          alertsFeed.innerHTML = `<div class="empty-state"><p>No active automated alerts right now.</p></div>`;
        } else {
          alertsFeed.innerHTML = data.top_alerts.map((a) => `
            <div class="feed-item">
              <div>
                <div class="feed-title">${esc(a.title)}</div>
                <div class="feed-desc">${esc(a.message)}</div>
              </div>
              ${severityBadge(a.severity)}
            </div>
          `).join("");
        }

        // Category bars
        const catBox = document.getElementById("categoryBarsContainer");
        const maxCatVal = Math.max(1, ...data.category_breakdown.map((c) => c.value));
        catBox.innerHTML = `<div class="cat-bar-list">${data.category_breakdown.slice(0, 7).map((c) => `
          <div class="cat-bar-row">
            <div class="cat-bar-top">
              <span class="fw-500">${esc(c.category)} <span class="text-muted">(${c.skus} SKU)</span></span>
              <span class="tabular fw-600">${fmtCurrency(c.value)}</span>
            </div>
            <div class="cat-bar-track"><div class="cat-bar-fill" style="width:${Math.max(4, (c.value / maxCatVal) * 100)}%;"></div></div>
          </div>
        `).join("")}</div>`;

        // Recent movements
        const mvFeed = document.getElementById("recentMovementsFeed");
        if (!data.recent_movements.length) {
          mvFeed.innerHTML = `<div class="empty-state"><p>No recent movements yet.</p></div>`;
        } else {
          mvFeed.innerHTML = data.recent_movements.map((mv) => `
            <div class="feed-item">
              <div>
                <div class="feed-title">${esc(mv.medicine_name)} ${movementBadge(mv.movement_type)}</div>
                <div class="feed-desc">${esc(mv.department)} · by ${esc(mv.performed_by)} · ${fmtDateTime(mv.created_at)}</div>
              </div>
              <span class="mono fw-600 ${mv.quantity_change >= 0 ? "text-success" : "text-danger"}">${mv.quantity_change >= 0 ? "+" : ""}${mv.quantity_change}</span>
            </div>
          `).join("");
        }
      } catch (err) {
        toast(err.message, "error");
      }
    }

    document.getElementById("dashRunMonitorBtn")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await api("/api/monitor/run", { method: "POST" });
        const r = res.result;
        toast(`Scan complete: ${r.scanned_medicines} SKUs checked, ${r.new_alerts} new alert(s), ${r.auto_resolved} resolved.`, "success");
        load();
      } catch (err) {
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    load();
  }

  /* ------------------------------------------------------------------------
     PAGE: Inventory
     ------------------------------------------------------------------------ */

  async function initInventory() {
    const searchEl = document.getElementById("invSearchInput");
    const catEl = document.getElementById("invCategoryFilter");
    const statusEl = document.getElementById("invStatusFilter");
    const storageEl = document.getElementById("invStorageFilter");
    const sortEl = document.getElementById("invSortSelect");
    const tbody = document.getElementById("inventoryTableBody");
    const countBadge = document.getElementById("inventoryCountBadge");

    const params = new URLSearchParams(window.location.search);
    if (params.get("status")) statusEl.value = params.get("status");

    async function load() {
      const [sort, dir] = sortEl.value.split(":");
      const qs = new URLSearchParams({
        search: searchEl.value.trim(),
        category: catEl.value,
        status: statusEl.value,
        storage: storageEl.value,
        sort,
        dir,
      });
      try {
        const data = await api("/api/medicines?" + qs.toString());
        state.medicines = data.medicines || [];
        countBadge.textContent = `${data.count} medicine${data.count === 1 ? "" : "s"}`;

        if (!state.medicines.length) {
          tbody.innerHTML = `<tr><td colspan="7" class="empty-state"><h4>No matching medicines found</h4><p>Try adjusting your search or filter criteria.</p></td></tr>`;
          return;
        }

        tbody.innerHTML = state.medicines.map((m) => {
          const cap = Math.max(m.max_stock || 0, m.reorder_level * 2, m.quantity, 1);
          const pct = Math.min(100, Math.round((m.quantity / cap) * 100));
          return `
            <tr>
              <td>
                <button type="button" class="link-btn js-view-med" data-id="${esc(m.medicine_id)}">${esc(m.name)}</button>
                <div class="cell-sub mono">${esc(m.sku)} · Batch ${esc(m.batch_number || "N/A")} · ${esc(m.location || "")}</div>
              </td>
              <td>
                <div>${esc(m.category)}</div>
                <div class="cell-sub">${esc(m.storage_condition || "")}</div>
              </td>
              <td>
                <div class="stock-bar-wrap">
                  <div class="stock-bar-meta">
                    <strong>${fmtNum(m.quantity)} ${esc(m.unit)}</strong>
                    <span class="text-muted">min ${fmtNum(m.reorder_level)}</span>
                  </div>
                  <div class="stock-bar-track"><div class="stock-bar-fill ${m.stock_status}" style="width:${pct}%;"></div></div>
                </div>
              </td>
              <td class="tabular">
                <div>${fmtCurrency(m.unit_price)}</div>
                <div class="cell-sub">${fmtCurrency(m.stock_value)} total</div>
              </td>
              <td class="tabular">
                <div>${esc(m.expiry_date)}</div>
                <div>${expiryBadge(m.expiry_status, m.days_to_expiry)}</div>
              </td>
              <td>${stockBadge(m.stock_status)}</td>
              <td class="text-right">
                <div class="row-actions">
                  <button type="button" class="btn btn-soft btn-sm js-adjust-med" data-id="${esc(m.medicine_id)}">${CAN_WRITE ? "Adjust" : "Dispense"}</button>
                  ${CAN_WRITE ? `
                    <button type="button" class="btn btn-secondary btn-sm js-edit-med" data-id="${esc(m.medicine_id)}">Edit</button>
                    <button type="button" class="btn btn-danger-ghost btn-sm js-del-med" data-id="${esc(m.medicine_id)}" title="Delete medicine">Delete</button>
                  ` : ""}
                </div>
              </td>
            </tr>
          `;
        }).join("");

        tbody.querySelectorAll(".js-view-med").forEach((el) => {
          el.addEventListener("click", () => openMedicineDetailModal(el.dataset.id));
        });
        tbody.querySelectorAll(".js-adjust-med").forEach((el) => {
          el.addEventListener("click", () => {
            const med = state.medicines.find((x) => x.medicine_id === el.dataset.id);
            if (med) openAdjustModal(med, CAN_WRITE ? "RESTOCK" : "DISPENSE", load);
          });
        });
        tbody.querySelectorAll(".js-edit-med").forEach((el) => {
          el.addEventListener("click", () => {
            const med = state.medicines.find((x) => x.medicine_id === el.dataset.id);
            if (med) openMedicineFormModal(med, load);
          });
        });
        tbody.querySelectorAll(".js-del-med").forEach((el) => {
          el.addEventListener("click", () => {
            const med = state.medicines.find((x) => x.medicine_id === el.dataset.id);
            if (!med) return;
            confirmModal({
              title: "Delete Medicine Record",
              message: `Delete "${med.name}" (${med.sku}) from inventory? This action cannot be undone.`,
              confirmText: "Delete Medicine",
              danger: true,
              onConfirm: async () => {
                const res = await api(`/api/medicines/${encodeURIComponent(med.medicine_id)}`, { method: "DELETE" });
                toast(res.message, "success");
                load();
              },
            });
          });
        });
      } catch (err) {
        toast(err.message, "error");
      }
    }

    searchEl.addEventListener("input", debounce(load, 220));
    [catEl, statusEl, storageEl, sortEl].forEach((el) => el.addEventListener("change", load));
    document.getElementById("openAddMedBtn")?.addEventListener("click", () => openMedicineFormModal(null, load));

    if (params.get("action") === "add" && CAN_WRITE) {
      openMedicineFormModal(null, load);
    }
    load();
  }

  /* ------------------------------------------------------------------------
     PAGE: Alerts & SNS Log
     ------------------------------------------------------------------------ */

  async function initAlerts() {
    wireTabs();
    const statusEl = document.getElementById("alertStatusFilter");
    const sevEl = document.getElementById("alertSeverityFilter");
    const alertsBody = document.getElementById("alertsTableBody");
    const snsBody = document.getElementById("snsTableBody");

    async function loadAlerts() {
      const qs = new URLSearchParams({ status: statusEl.value, severity: sevEl.value });
      try {
        const data = await api("/api/alerts?" + qs.toString());
        const alerts = data.alerts || [];
        document.getElementById("alertsCountBadge").textContent = `${alerts.length} alert${alerts.length === 1 ? "" : "s"}`;
        const openCount = alerts.filter((a) => a.status === "ACTIVE" || a.status === "ACKNOWLEDGED").length;
        if (statusEl.value === "OPEN") updateAlertBadges(openCount);

        if (!alerts.length) {
          alertsBody.innerHTML = `<tr><td colspan="6" class="empty-state"><h4>No matching alerts</h4><p>All monitored medicines look healthy for this filter.</p></td></tr>`;
          return;
        }
        alertsBody.innerHTML = alerts.map((a) => {
          const stCls = a.status === "RESOLVED" ? "badge-success" : a.status === "ACKNOWLEDGED" ? "badge-info" : "badge-danger";
          return `
            <tr>
              <td>
                ${severityBadge(a.severity)}
                <div class="cell-sub mono">${esc(a.alert_type)}</div>
              </td>
              <td>
                <div class="cell-primary">${esc(a.title)}</div>
                <div class="cell-sub">${esc(a.message)}</div>
              </td>
              <td class="tabular" style="font-size:0.79rem;">
                <div>Qty: <strong>${fmtNum(a.current_quantity)}</strong> / ${fmtNum(a.reorder_level)}</div>
                <div class="cell-sub">Exp: ${esc(a.expiry_date || "—")}</div>
              </td>
              <td>
                <span class="badge ${stCls}">${esc(a.status)}</span>
                ${a.acknowledged_by ? `<div class="cell-sub">by ${esc(a.acknowledged_by)}</div>` : ""}
              </td>
              <td style="font-size:0.78rem;">${fmtDateTime(a.created_at)}</td>
              <td class="text-right">
                ${CAN_WRITE && a.status !== "RESOLVED" ? `
                  <div class="row-actions">
                    ${a.status === "ACTIVE" ? `<button type="button" class="btn btn-secondary btn-sm js-ack" data-id="${esc(a.alert_id)}">Ack</button>` : ""}
                    <button type="button" class="btn btn-soft btn-sm js-res" data-id="${esc(a.alert_id)}">Resolve</button>
                  </div>
                ` : `<span class="text-muted" style="font-size:0.76rem;">—</span>`}
              </td>
            </tr>
          `;
        }).join("");

        alertsBody.querySelectorAll(".js-ack").forEach((btn) => {
          btn.addEventListener("click", async () => {
            try {
              const res = await api(`/api/alerts/${encodeURIComponent(btn.dataset.id)}/acknowledge`, { method: "POST" });
              toast(res.message, "success");
              loadAlerts();
            } catch (err) { toast(err.message, "error"); }
          });
        });
        alertsBody.querySelectorAll(".js-res").forEach((btn) => {
          btn.addEventListener("click", async () => {
            try {
              const res = await api(`/api/alerts/${encodeURIComponent(btn.dataset.id)}/resolve`, { method: "POST" });
              toast(res.message, "success");
              loadAlerts();
            } catch (err) { toast(err.message, "error"); }
          });
        });
      } catch (err) { toast(err.message, "error"); }
    }

    async function loadSns() {
      try {
        const data = await api("/api/notifications");
        const items = data.notifications || [];
        if (!items.length) {
          snsBody.innerHTML = `<tr><td colspan="5" class="empty-state"><p>No SNS notifications dispatched yet.</p></td></tr>`;
          return;
        }
        snsBody.innerHTML = items.map((n) => {
          const stCls = n.status === "DELIVERED" ? "badge-success" : n.status === "SIMULATED" ? "badge-info" : "badge-danger";
          return `
            <tr>
              <td>
                <div class="mono fw-600" style="font-size:0.78rem;">${esc(n.event_type)}</div>
                <div style="margin-top:4px;">${severityBadge(n.severity)}</div>
              </td>
              <td>
                <div class="cell-primary">${esc(n.subject)}</div>
                <div class="cell-sub">${esc(n.message)}</div>
              </td>
              <td class="mono" style="font-size:0.74rem;max-width:190px;word-break:break-all;">${esc(n.message_id)}</td>
              <td><span class="badge ${stCls}">${esc(n.status)}</span></td>
              <td style="font-size:0.78rem;">${fmtDateTime(n.created_at)}</td>
            </tr>
          `;
        }).join("");
      } catch (err) { toast(err.message, "error"); }
    }

    statusEl.addEventListener("change", loadAlerts);
    sevEl.addEventListener("change", loadAlerts);
    document.getElementById("tabSnsBtn")?.addEventListener("click", loadSns);

    document.getElementById("alertsRunMonitorBtn")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await api("/api/monitor/run", { method: "POST" });
        toast(`Scanned ${res.result.scanned_medicines} medicines · ${res.result.new_alerts} new alert(s), ${res.result.auto_resolved} resolved.`, "success");
        loadAlerts();
        loadSns();
      } catch (err) { toast(err.message, "error"); }
      finally { btn.disabled = false; }
    });

    document.getElementById("testSnsBtn")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await api("/api/notifications/test", {
          method: "POST",
          body: JSON.stringify({ message: "Manual verification alert from MediStock Alerts console." }),
        });
        toast(res.message, "success");
        loadSns();
      } catch (err) { toast(err.message, "error"); }
      finally { btn.disabled = false; }
    });

    loadAlerts();
    loadSns();
  }

  /* ------------------------------------------------------------------------
     PAGE: Movements & Reorders
     ------------------------------------------------------------------------ */

  async function initMovements() {
    wireTabs();
    const roStatus = document.getElementById("reorderStatusFilter");
    const roBody = document.getElementById("reordersTableBody");
    const mvSearch = document.getElementById("mvSearchInput");
    const mvType = document.getElementById("mvTypeFilter");
    const mvBody = document.getElementById("movementsTableBody");

    async function loadReorders() {
      const qs = new URLSearchParams({ status: roStatus.value });
      try {
        const data = await api("/api/reorders?" + qs.toString());
        const list = data.reorders || [];
        document.getElementById("reordersCountBadge").textContent = `${list.length} order${list.length === 1 ? "" : "s"}`;
        if (!list.length) {
          roBody.innerHTML = `<tr><td colspan="7" class="empty-state"><p>No reorder requests match this filter.</p></td></tr>`;
          return;
        }
        roBody.innerHTML = list.map((r) => {
          const priCls = r.priority === "URGENT" ? "badge-danger" : r.priority === "HIGH" ? "badge-warning" : "badge-neutral";
          return `
            <tr>
              <td>
                <div class="cell-primary mono">${esc(r.reorder_id)}</div>
                <div class="cell-sub">${esc(r.medicine_name)} (${esc(r.sku)})</div>
              </td>
              <td>${esc(r.supplier_name || "—")}</td>
              <td class="tabular">
                <strong>${fmtNum(r.quantity_ordered)}</strong> units
                <div class="cell-sub">${fmtCurrency(r.estimated_total)}</div>
              </td>
              <td><span class="badge ${priCls}">${esc(r.priority)}</span></td>
              <td>${orderStatusBadge(r.status)}</td>
              <td style="font-size:0.78rem;">${fmtDateTime(r.created_at)}<div class="cell-sub">by ${esc(r.requested_by)}</div></td>
              <td class="text-right">
                ${CAN_WRITE && (r.status === "PENDING" || r.status === "APPROVED") ? `
                  <div class="row-actions">
                    ${r.status === "PENDING" ? `<button type="button" class="btn btn-secondary btn-sm js-approve-ro" data-id="${esc(r.reorder_id)}">Approve</button>` : ""}
                    <button type="button" class="btn btn-primary btn-sm js-receive-ro" data-id="${esc(r.reorder_id)}">Receive</button>
                  </div>
                ` : `<span class="text-muted" style="font-size:0.76rem;">—</span>`}
              </td>
            </tr>
          `;
        }).join("");

        roBody.querySelectorAll(".js-approve-ro").forEach((btn) => {
          btn.addEventListener("click", async () => {
            try {
              const res = await api(`/api/reorders/${encodeURIComponent(btn.dataset.id)}/status`, {
                method: "PATCH",
                body: JSON.stringify({ status: "APPROVED" }),
              });
              toast(res.message, "success");
              loadReorders();
            } catch (err) { toast(err.message, "error"); }
          });
        });

        roBody.querySelectorAll(".js-receive-ro").forEach((btn) => {
          btn.addEventListener("click", () => {
            const order = list.find((x) => x.reorder_id === btn.dataset.id);
            if (!order) return;
            openModal({
              title: `Receive Purchase Order · ${order.reorder_id}`,
              size: "sm",
              bodyHtml: `
                <p class="text-secondary" style="font-size:0.84rem;margin-bottom:14px;">Receiving <strong>${esc(order.medicine_name)}</strong> will increment stock and automatically resolve active low-stock alerts.</p>
                <form class="form-grid">
                  <div class="form-field full">
                    <label for="recQty">Quantity Received</label>
                    <input type="number" class="input" id="recQty" min="1" value="${esc(order.quantity_ordered)}" required>
                  </div>
                  <div class="form-field">
                    <label for="recBatch">New Batch (optional)</label>
                    <input type="text" class="input mono" id="recBatch" placeholder="e.g. CEF26-990X">
                  </div>
                  <div class="form-field">
                    <label for="recExpiry">New Expiry (optional)</label>
                    <input type="date" class="input" id="recExpiry">
                  </div>
                </form>
              `,
              footerHtml: `
                <button type="button" class="btn btn-secondary" id="recCancelBtn">Cancel</button>
                <button type="button" class="btn btn-primary" id="recConfirmBtn">Confirm Receipt</button>
              `,
            });
            document.getElementById("recCancelBtn").addEventListener("click", closeModal);
            document.getElementById("recConfirmBtn").addEventListener("click", async () => {
              try {
                const res = await api(`/api/reorders/${encodeURIComponent(order.reorder_id)}/receive`, {
                  method: "POST",
                  body: JSON.stringify({
                    quantity_received: Number(document.getElementById("recQty").value),
                    batch_number: document.getElementById("recBatch").value.trim(),
                    expiry_date: document.getElementById("recExpiry").value,
                  }),
                });
                toast(res.message, "success");
                closeModal();
                loadReorders();
                loadMovements();
              } catch (err) { toast(err.message, "error"); }
            });
          });
        });
      } catch (err) { toast(err.message, "error"); }
    }

    async function loadMovements() {
      const qs = new URLSearchParams({
        type: mvType.value,
        search: mvSearch.value.trim(),
      });
      try {
        const data = await api("/api/movements?" + qs.toString());
        const list = data.movements || [];
        document.getElementById("movementsCountBadge").textContent = `${list.length} record${list.length === 1 ? "" : "s"}`;
        if (!list.length) {
          mvBody.innerHTML = `<tr><td colspan="7" class="empty-state"><p>No movements match your filters.</p></td></tr>`;
          return;
        }
        mvBody.innerHTML = list.map((mv) => `
          <tr>
            <td style="font-size:0.78rem;white-space:nowrap;">${fmtDateTime(mv.created_at)}</td>
            <td>
              <div class="cell-primary">${esc(mv.medicine_name)}</div>
              <div class="cell-sub mono">${esc(mv.sku)}</div>
            </td>
            <td>${movementBadge(mv.movement_type)}</td>
            <td class="mono fw-600 ${mv.quantity_change >= 0 ? "text-success" : "text-danger"}">${mv.quantity_change >= 0 ? "+" : ""}${mv.quantity_change}</td>
            <td class="mono">${mv.previous_quantity} → ${mv.new_quantity}</td>
            <td style="font-size:0.8rem;">${esc(mv.department)}<div class="cell-sub">by ${esc(mv.performed_by)}</div></td>
            <td style="font-size:0.79rem;max-width:220px;">${esc(mv.reason || "—")}</td>
          </tr>
        `).join("");
      } catch (err) { toast(err.message, "error"); }
    }

    document.getElementById("newReorderBtn")?.addEventListener("click", async () => {
      const meds = await ensureMedicinesLoaded();
      openModal({
        title: "Submit Reorder Request",
        size: "sm",
        bodyHtml: `
          <form class="form-grid">
            <div class="form-field full">
              <label for="roMed">Medicine *</label>
              <select class="select" id="roMed" required>
                ${meds.map((m) => `<option value="${esc(m.medicine_id)}">${esc(m.name)} (${fmtNum(m.quantity)}/${fmtNum(m.reorder_level)} ${esc(m.unit)})</option>`).join("")}
              </select>
            </div>
            <div class="form-field">
              <label for="roQty">Quantity to Order *</label>
              <input type="number" class="input" id="roQty" min="1" value="100" required>
            </div>
            <div class="form-field">
              <label for="roPri">Priority</label>
              <select class="select" id="roPri">
                <option value="NORMAL">Normal</option>
                <option value="HIGH">High</option>
                <option value="URGENT">Urgent</option>
              </select>
            </div>
            <div class="form-field full">
              <label for="roNotes">Procurement Notes</label>
              <textarea class="textarea" id="roNotes" placeholder="Expected delivery window, cold-chain requirement…"></textarea>
            </div>
          </form>
        `,
        footerHtml: `
          <button type="button" class="btn btn-secondary" id="roCancelBtn">Cancel</button>
          <button type="button" class="btn btn-primary" id="roSubmitBtn">Submit Order</button>
        `,
      });
      document.getElementById("roCancelBtn").addEventListener("click", closeModal);
      document.getElementById("roSubmitBtn").addEventListener("click", async () => {
        try {
          const res = await api("/api/reorders", {
            method: "POST",
            body: JSON.stringify({
              medicine_id: document.getElementById("roMed").value,
              quantity_ordered: Number(document.getElementById("roQty").value),
              priority: document.getElementById("roPri").value,
              notes: document.getElementById("roNotes").value.trim(),
            }),
          });
          toast(res.message, "success");
          closeModal();
          loadReorders();
        } catch (err) { toast(err.message, "error"); }
      });
    });

    roStatus.addEventListener("change", loadReorders);
    mvType.addEventListener("change", loadMovements);
    mvSearch.addEventListener("input", debounce(loadMovements, 220));
    document.getElementById("tabLedgerBtn")?.addEventListener("click", loadMovements);

    loadReorders();
    loadMovements();
  }

  /* ------------------------------------------------------------------------
     PAGE: Suppliers
     ------------------------------------------------------------------------ */

  async function initSuppliers() {
    const grid = document.getElementById("suppliersGrid");

    function openSupplierModal(existing) {
      const isEdit = Boolean(existing);
      const s = existing || { lead_time_days: 3, rating: 4.5, status: "Active" };
      openModal({
        title: isEdit ? `Edit Supplier · ${s.name}` : "Add Pharmaceutical Supplier",
        bodyHtml: `
          <form class="form-grid">
            <div class="form-field full">
              <label for="supName">Supplier Name *</label>
              <input type="text" class="input" id="supName" value="${esc(s.name || "")}" required>
            </div>
            <div class="form-field">
              <label for="supContact">Contact Person</label>
              <input type="text" class="input" id="supContact" value="${esc(s.contact_person || "")}">
            </div>
            <div class="form-field">
              <label for="supLead">Lead Time (Days)</label>
              <input type="number" class="input" id="supLead" min="1" value="${esc(s.lead_time_days)}">
            </div>
            <div class="form-field">
              <label for="supEmail">Email</label>
              <input type="email" class="input" id="supEmail" value="${esc(s.email || "")}">
            </div>
            <div class="form-field">
              <label for="supPhone">Phone</label>
              <input type="text" class="input" id="supPhone" value="${esc(s.phone || "")}">
            </div>
            <div class="form-field full">
              <label for="supAddr">Facility Address</label>
              <input type="text" class="input" id="supAddr" value="${esc(s.address || "")}">
            </div>
          </form>
        `,
        footerHtml: `
          <button type="button" class="btn btn-secondary" id="supCancelBtn">Cancel</button>
          <button type="button" class="btn btn-primary" id="supSaveBtn">${isEdit ? "Save Changes" : "Add Supplier"}</button>
        `,
      });
      document.getElementById("supCancelBtn").addEventListener("click", closeModal);
      document.getElementById("supSaveBtn").addEventListener("click", async () => {
        try {
          const payload = {
            name: document.getElementById("supName").value.trim(),
            contact_person: document.getElementById("supContact").value.trim(),
            lead_time_days: Number(document.getElementById("supLead").value),
            email: document.getElementById("supEmail").value.trim(),
            phone: document.getElementById("supPhone").value.trim(),
            address: document.getElementById("supAddr").value.trim(),
          };
          const res = await api(isEdit ? `/api/suppliers/${encodeURIComponent(s.supplier_id)}` : "/api/suppliers", {
            method: isEdit ? "PUT" : "POST",
            body: JSON.stringify(payload),
          });
          toast(res.message, "success");
          closeModal();
          load();
        } catch (err) { toast(err.message, "error"); }
      });
    }

    async function load() {
      try {
        const data = await api("/api/suppliers");
        const list = data.suppliers || [];
        state.suppliers = list;
        document.getElementById("suppliersCountBadge").textContent = `${list.length} supplier${list.length === 1 ? "" : "s"}`;
        grid.innerHTML = list.map((s) => `
          <article class="supplier-card">
            <div class="supplier-card-head">
              <div>
                <h3>${esc(s.name)}</h3>
                <div class="cell-sub mono">${esc(s.supplier_id)}</div>
              </div>
              <span class="badge badge-success">${esc(s.status)}</span>
            </div>
            <div class="supplier-meta">
              <div><strong>Contact:</strong> ${esc(s.contact_person || "—")}</div>
              <div><strong>Email:</strong> ${esc(s.email || "—")}</div>
              <div><strong>Phone:</strong> ${esc(s.phone || "—")}</div>
              <div><strong>Lead time:</strong> ${s.lead_time_days} day(s) · Rating ${s.rating}/5.0</div>
              <div>${esc(s.address || "")}</div>
            </div>
            <div class="supplier-card-foot">
              <span class="badge badge-teal">${s.linked_medicines || 0} linked SKU(s)</span>
              ${CAN_WRITE ? `
                <div class="row-actions">
                  <button type="button" class="btn btn-secondary btn-sm js-edit-sup" data-id="${esc(s.supplier_id)}">Edit</button>
                  <button type="button" class="btn btn-danger-ghost btn-sm js-del-sup" data-id="${esc(s.supplier_id)}">Remove</button>
                </div>
              ` : ""}
            </div>
          </article>
        `).join("");

        grid.querySelectorAll(".js-edit-sup").forEach((b) => {
          b.addEventListener("click", () => {
            const sup = list.find((x) => x.supplier_id === b.dataset.id);
            if (sup) openSupplierModal(sup);
          });
        });
        grid.querySelectorAll(".js-del-sup").forEach((b) => {
          b.addEventListener("click", () => {
            const sup = list.find((x) => x.supplier_id === b.dataset.id);
            if (!sup) return;
            confirmModal({
              title: "Remove Supplier",
              message: `Remove supplier "${sup.name}" from the directory?`,
              confirmText: "Remove Supplier",
              danger: true,
              onConfirm: async () => {
                const res = await api(`/api/suppliers/${encodeURIComponent(sup.supplier_id)}`, { method: "DELETE" });
                toast(res.message, "success");
                load();
              },
            });
          });
        });
      } catch (err) { toast(err.message, "error"); }
    }

    document.getElementById("openAddSupplierBtn")?.addEventListener("click", () => openSupplierModal(null));
    load();
  }

  /* ------------------------------------------------------------------------
     PAGE: Reports & Expiry
     ------------------------------------------------------------------------ */

  async function initReports() {
    try {
      const r = await api("/api/reports/summary");
      document.getElementById("repTotalVal").textContent = fmtCurrency(r.total_valuation);
      document.getElementById("repReplenishCost").textContent = fmtCurrency(r.replenishment_cost);
      document.getElementById("repExpiring30Val").textContent = fmtCurrency(r.expiring_30_value);
      document.getElementById("repExpiredVal").textContent = fmtCurrency(r.expired_value);

      const b = r.expiry_buckets;
      const rows = [
        ["Expired (Quarantine)", b.expired, "#b42c2c"],
        ["Expires in 0–7 Days", b.days_0_7, "#dc2626"],
        ["Expires in 8–30 Days", b.days_8_30, "#d97706"],
        ["Expires in 31–90 Days", b.days_31_90, "#1a5b99"],
        ["Safe (> 90 Days)", b.over_90, "#137950"],
      ];
      const maxC = Math.max(1, ...rows.map((x) => x[1]));
      document.getElementById("expiryBucketsContainer").innerHTML = `<div class="cat-bar-list">${rows.map(([lbl, cnt, col]) => `
        <div class="cat-bar-row">
          <div class="cat-bar-top"><span>${lbl}</span><strong class="tabular">${cnt} batch(es)</strong></div>
          <div class="cat-bar-track"><div class="cat-bar-fill" style="width:${cnt ? Math.max(6, (cnt / maxC) * 100) : 0}%;background:${col};"></div></div>
        </div>
      `).join("")}</div>`;

      document.getElementById("topDispensedBody").innerHTML = r.top_dispensed.length
        ? r.top_dispensed.map((x) => `
          <tr>
            <td><div class="cell-primary">${esc(x.medicine_name)}</div><div class="cell-sub mono">${esc(x.sku)}</div></td>
            <td class="tabular">${x.events}</td>
            <td class="text-right tabular fw-600">${fmtNum(x.units_dispensed)}</td>
          </tr>
        `).join("")
        : `<tr><td colspan="3" class="empty-state"><p>No dispensing events recorded yet.</p></td></tr>`;

      document.getElementById("replenishmentTableBody").innerHTML = r.replenishment_items.length
        ? r.replenishment_items.map((x) => `
          <tr>
            <td><div class="cell-primary">${esc(x.name)}</div><div class="cell-sub mono">${esc(x.sku)}</div></td>
            <td>${esc(x.supplier_name || "—")}</td>
            <td class="tabular">${fmtNum(x.quantity)} / ${fmtNum(x.reorder_level)}</td>
            <td class="tabular fw-600">+${fmtNum(x.suggested_order)}</td>
            <td>${stockBadge(x.stock_status)}</td>
            <td class="text-right tabular fw-600">${fmtCurrency(x.estimated_cost)}</td>
          </tr>
        `).join("")
        : `<tr><td colspan="6" class="empty-state"><p>All medicines are above reorder levels.</p></td></tr>`;

      document.getElementById("expiryWatchTableBody").innerHTML = r.expiry_items.length
        ? r.expiry_items.map((m) => `
          <tr>
            <td><div class="cell-primary">${esc(m.name)}</div><div class="cell-sub mono">Batch ${esc(m.batch_number || "N/A")}</div></td>
            <td>${esc(m.location || "—")}</td>
            <td class="tabular">${fmtNum(m.quantity)} ${esc(m.unit)}</td>
            <td class="tabular">${esc(m.expiry_date)}</td>
            <td>${expiryBadge(m.expiry_status, m.days_to_expiry)}</td>
            <td class="text-right tabular fw-600">${fmtCurrency(m.stock_value)}</td>
          </tr>
        `).join("")
        : `<tr><td colspan="6" class="empty-state"><p>No batches expiring within 90 days.</p></td></tr>`;
    } catch (err) { toast(err.message, "error"); }
  }

  /* ------------------------------------------------------------------------
     PAGE: AWS & Access Settings
     ------------------------------------------------------------------------ */

  async function initSettings() {
    const keySchemas = {
      medicines: "PK: medicine_id (S)",
      movements: "PK: medicine_id (S), SK: timestamp_id (S)",
      alerts: "PK: alert_id (S)",
      suppliers: "PK: supplier_id (S)",
      reorders: "PK: reorder_id (S)",
      users: "PK: username (S)",
      notifications: "PK: notification_id (S)",
    };

    async function loadSystem() {
      try {
        const s = await api("/api/system/status");
        document.getElementById("systemKvList").innerHTML = `
          <div class="kv-row"><span class="kv-key">Runtime Mode</span><span class="kv-val">${esc(s.mode)} (requested: ${esc(s.requested_mode)})</span></div>
          <div class="kv-row"><span class="kv-key">Data Backend</span><span class="kv-val">${esc(s.storage.backend)}</span></div>
          <div class="kv-row"><span class="kv-key">AWS Region</span><span class="kv-val mono">${esc(s.aws_region)}</span></div>
          <div class="kv-row"><span class="kv-key">SNS Mode</span><span class="kv-val">${esc(s.sns_mode)}</span></div>
          <div class="kv-row"><span class="kv-key">SNS Topic ARN</span><span class="kv-val mono" style="font-size:0.75rem;">${esc(s.sns_topic_arn)}</span></div>
          <div class="kv-row"><span class="kv-key">IAM Credential Chain</span><span class="kv-val" style="font-size:0.79rem;">${esc(s.iam_status)}</span></div>
          <div class="kv-row"><span class="kv-key">Expiry Warning Window</span><span class="kv-val">${s.expiry_warning_days} days</span></div>
          <div class="kv-row"><span class="kv-key">Last Checked</span><span class="kv-val">${fmtDateTime(s.checked_at)}</span></div>
        `;
        const tableCounts = s.storage.tables || {};
        document.getElementById("sysTablesBody").innerHTML = Object.entries(s.table_names).map(([col, tbl]) => {
          const info = tableCounts[col];
          const stateText = typeof info === "object" && info !== null
            ? `<span class="badge ${info.status === "ACTIVE" ? "badge-success" : "badge-danger"}">${esc(info.status)}</span>`
            : `<strong class="tabular">${info ?? 0} rows</strong>`;
          return `
            <tr>
              <td class="fw-600" style="text-transform:capitalize;">${esc(col)}</td>
              <td class="mono" style="font-size:0.78rem;">${esc(tbl)}</td>
              <td class="mono text-muted" style="font-size:0.75rem;">${esc(keySchemas[col] || "—")}</td>
              <td class="text-right">${stateText}</td>
            </tr>
          `;
        }).join("");
      } catch (err) { toast(err.message, "error"); }
    }

    async function loadUsers() {
      const tbody = document.getElementById("usersTableBody");
      if (!IS_ADMIN || !tbody) return;
      try {
        const data = await api("/api/users");
        tbody.innerHTML = (data.users || []).map((u) => `
          <tr>
            <td>
              <div class="cell-primary">${esc(u.full_name)}</div>
              <div class="cell-sub mono">${esc(u.username)} · ${esc(u.email || "no email")}</div>
            </td>
            <td>${esc(u.department || "—")}</td>
            <td><span class="badge badge-teal" style="text-transform:capitalize;">${esc(u.role)}</span></td>
            <td><span class="badge ${u.active ? "badge-success" : "badge-neutral"}">${u.active ? "Active" : "Disabled"}</span></td>
            <td class="text-right">
              <button type="button" class="btn btn-secondary btn-sm js-toggle-user" data-user="${esc(u.username)}" data-active="${u.active ? "1" : "0"}">
                ${u.active ? "Deactivate" : "Activate"}
              </button>
            </td>
          </tr>
        `).join("");
        tbody.querySelectorAll(".js-toggle-user").forEach((b) => {
          b.addEventListener("click", async () => {
            try {
              const res = await api(`/api/users/${encodeURIComponent(b.dataset.user)}`, {
                method: "PATCH",
                body: JSON.stringify({ active: b.dataset.active !== "1" }),
              });
              toast(res.message, "success");
              loadUsers();
            } catch (err) { toast(err.message, "error"); }
          });
        });
      } catch (err) { toast(err.message, "error"); }
    }

    document.getElementById("sysTestSnsBtn")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/notifications/test", {
          method: "POST",
          body: JSON.stringify({ message: "SNS connectivity test executed from AWS & Access settings." }),
        });
        toast(res.message, "success");
      } catch (err) { toast(err.message, "error"); }
    });
    document.getElementById("sysRefreshBtn")?.addEventListener("click", () => {
      loadSystem();
      toast("Health check refreshed.", "success");
    });

    document.getElementById("addUserBtn")?.addEventListener("click", () => {
      openModal({
        title: "Create Staff User Account",
        size: "sm",
        bodyHtml: `
          <form class="form-grid">
            <div class="form-field">
              <label for="uUsername">Username *</label>
              <input type="text" class="input" id="uUsername" placeholder="e.g. r.kumar" required>
            </div>
            <div class="form-field">
              <label for="uRole">Role *</label>
              <select class="select" id="uRole">
                <option value="nurse">Nurse / Ward Staff</option>
                <option value="pharmacist">Pharmacist</option>
                <option value="admin">Admin</option>
              </select>
            </div>
            <div class="form-field full">
              <label for="uName">Full Name *</label>
              <input type="text" class="input" id="uName" placeholder="e.g. Ravi Kumar, RN" required>
            </div>
            <div class="form-field full">
              <label for="uEmail">Email</label>
              <input type="email" class="input" id="uEmail" placeholder="name@medistock.hospital">
            </div>
            <div class="form-field full">
              <label for="uDept">Department</label>
              <input type="text" class="input" id="uDept" value="Central Pharmacy">
            </div>
            <div class="form-field full">
              <label for="uPass">Temporary Password (min 6 chars) *</label>
              <input type="password" class="input" id="uPass" required>
            </div>
          </form>
        `,
        footerHtml: `
          <button type="button" class="btn btn-secondary" id="uCancelBtn">Cancel</button>
          <button type="button" class="btn btn-primary" id="uSaveBtn">Create Account</button>
        `,
      });
      document.getElementById("uCancelBtn").addEventListener("click", closeModal);
      document.getElementById("uSaveBtn").addEventListener("click", async () => {
        try {
          const res = await api("/api/users", {
            method: "POST",
            body: JSON.stringify({
              username: document.getElementById("uUsername").value.trim(),
              role: document.getElementById("uRole").value,
              full_name: document.getElementById("uName").value.trim(),
              email: document.getElementById("uEmail").value.trim(),
              department: document.getElementById("uDept").value.trim(),
              password: document.getElementById("uPass").value,
            }),
          });
          toast(res.message, "success");
          closeModal();
          loadUsers();
        } catch (err) { toast(err.message, "error"); }
      });
    });

    loadSystem();
    loadUsers();
  }

  /* ------------------------------------------------------------------------
     Bootstrap
     ------------------------------------------------------------------------ */

  const pageInits = {
    dashboard: initDashboard,
    inventory: initInventory,
    alerts: initAlerts,
    movements: initMovements,
    suppliers: initSuppliers,
    reports: initReports,
    settings: initSettings,
  };

  if (pageInits[PAGE]) {
    pageInits[PAGE]();
  }
})();
