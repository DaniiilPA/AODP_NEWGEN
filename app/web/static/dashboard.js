"use strict";

/* Albion Market Platform Web UI Client
 * Security invariants:
 * - Zero raw innerHTML with dynamic/DB/AODP data (all DOM built via textContent/createElement).
 * - Double-submit X-CSRF-Token attached automatically on all POST/PUT/PATCH/DELETE calls.
 * - Single shared refreshPromise deduplicates concurrent 401 token refreshes (no false reuse revocation).
 */

const CSRF_COOKIE_NAME = "albion_csrf_token";
const REFRESH_LOCK_NAME = "albion-auth-refresh";
const REFRESH_TS_KEY = "albion_last_refresh_at";
const REFRESH_REUSE_WINDOW_MS = 10000;
let activeRefreshPromise = null;
let toastTimer = null;

function getCookie(name) {
  const prefix = name + "=";
  const parts = document.cookie ? document.cookie.split(";") : [];
  for (const raw of parts) {
    const trimmed = raw.trim();
    if (trimmed.startsWith(prefix)) {
      return decodeURIComponent(trimmed.slice(prefix.length));
    }
  }
  return "";
}

function el(tag, attrs, children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = String(v);
      else if (k === "text") node.textContent = String(v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : String(v));
    }
  }
  if (children) {
    const list = Array.isArray(children) ? children : [children];
    for (const child of list) {
      if (child === null || child === undefined) continue;
      if (typeof child === "string" || typeof child === "number") {
        node.appendChild(document.createTextNode(String(child)));
      } else {
        node.appendChild(child);
      }
    }
  }
  return node;
}

function clearNode(node) {
  while (node.firstChild) {
    node.removeChild(node.firstChild);
  }
}

function fmtSilver(val) {
  if (val === null || val === undefined) return "—";
  const num = Number(val);
  if (!Number.isFinite(num)) return "—";
  return Math.round(num).toLocaleString("ru-RU");
}

function fmtDec(val) {
  if (val === null || val === undefined) return "—";
  const num = Number(val);
  if (!Number.isFinite(num)) return "—";
  return num.toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function showToast(msg) {
  const box = document.getElementById("toast");
  if (!box) return;
  box.textContent = msg;
  box.classList.remove("hidden");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => box.classList.add("hidden"), 2600);
}

async function copyText(text) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    showToast("Скопировано: " + text);
  } catch {
    showToast("Не удалось скопировать");
  }
}

function extractErrorMessage(data, statusCode) {
  if (data) {
    if (typeof data.message === "string" && data.message.trim()) return data.message.trim();
    if (typeof data.detail === "string" && data.detail.trim()) return data.detail.trim();
    if (Array.isArray(data.detail) && data.detail.length > 0) {
      const first = data.detail[0];
      if (first && typeof first.msg === "string") {
        const loc = Array.isArray(first.loc) ? first.loc[first.loc.length - 1] : "";
        return loc ? loc + ": " + first.msg : first.msg;
      }
    }
  }
  return "Ошибка HTTP " + statusCode;
}

function readLastRefreshTs() {
  try {
    const raw = window.localStorage.getItem(REFRESH_TS_KEY);
    const val = raw ? Number(raw) : 0;
    return Number.isFinite(val) ? val : 0;
  } catch {
    return 0;
  }
}

function writeLastRefreshTs(ts) {
  try {
    window.localStorage.setItem(REFRESH_TS_KEY, String(ts));
  } catch {
    // Ignore storage quota/private mode errors
  }
}

function clearLastRefreshTs() {
  try {
    window.localStorage.removeItem(REFRESH_TS_KEY);
  } catch {
    // Ignore storage errors
  }
}

async function performCrossTabRefresh(force = false) {
  if (!force && Date.now() - readLastRefreshTs() < REFRESH_REUSE_WINDOW_MS) {
    return true;
  }
  const csrf = getCookie(CSRF_COOKIE_NAME);
  if (!csrf) return false;
  try {
    const resp = await fetch("/api/v1/auth/refresh", {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-CSRF-Token": csrf },
    });
    if (resp.ok) {
      writeLastRefreshTs(Date.now());
      return true;
    }
    clearLastRefreshTs();
    return false;
  } catch {
    return false;
  }
}

async function silentRefresh(force = false) {
  if (activeRefreshPromise) return activeRefreshPromise;
  activeRefreshPromise = (async () => {
    try {
      if (navigator.locks && typeof navigator.locks.request === "function") {
        return await navigator.locks.request(REFRESH_LOCK_NAME, () => performCrossTabRefresh(force));
      }
      return await performCrossTabRefresh(force);
    } finally {
      activeRefreshPromise = null;
    }
  })();
  return activeRefreshPromise;
}

async function apiFetch(url, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const headers = new Headers(options.headers || {});
  if (options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
    const csrf = getCookie(CSRF_COOKIE_NAME);
    if (csrf) headers.set("X-CSRF-Token", csrf);
  }

  let resp = await fetch(url, { ...options, method, headers, credentials: "same-origin" });
  if (resp.status === 401 && !url.startsWith("/api/v1/auth/")) {
    const refreshed = await silentRefresh(false);
    if (refreshed) {
      if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
        const nextCsrf = getCookie(CSRF_COOKIE_NAME);
        if (nextCsrf) headers.set("X-CSRF-Token", nextCsrf);
      }
      resp = await fetch(url, { ...options, method, headers, credentials: "same-origin" });
      if (resp.status === 401) {
        clearLastRefreshTs();
        window.location.href = "/login?next=" + encodeURIComponent(window.location.pathname);
        throw new Error("Unauthorized");
      }
    } else {
      clearLastRefreshTs();
      window.location.href = "/login?next=" + encodeURIComponent(window.location.pathname);
      throw new Error("Unauthorized");
    }
  }
  return resp;
}

async function apiJson(url, options = {}) {
  const resp = await apiFetch(url, options);
  if (resp.status === 204) return null;
  const data = await resp.json().catch(() => null);
  if (!resp.ok) {
    throw new Error(extractErrorMessage(data, resp.status));
  }
  return data;
}

async function saveInlineOverride(itemId, priceInput, onDone) {
  const raw = Number(priceInput.value);
  if (!Number.isInteger(raw) || raw <= 0) {
    showToast("Введи целое число > 0");
    return;
  }
  try {
    await apiJson("/api/v1/math/overrides", {
      method: "PUT",
      body: JSON.stringify({ item_id: itemId, location_id: "", unit_price: raw }),
    });
    showToast("Цена " + itemId + " сохранена: " + fmtSilver(raw));
    if (onDone) await onDone();
  } catch (err) {
    showToast(err.message);
  }
}

function buildInlineOverrideWidget(itemId, currentPrice, onSaved) {
  const input = el("input", {
    type: "number",
    min: "1",
    placeholder: "своя цена",
    value: currentPrice ? String(currentPrice) : "",
  });
  const btn = el("button", {
    type: "button",
    class: "btn btn-secondary btn-xs",
    text: "OK",
    onclick: () => saveInlineOverride(itemId, input, onSaved),
  });
  return el("span", { class: "inline-override" }, [input, btn]);
}

function renderChecklist(boxId, summaryId, listId, items, onSaved) {
  const box = document.getElementById(boxId);
  const summary = document.getElementById(summaryId);
  const list = document.getElementById(listId);
  if (!box || !summary || !list) return;
  clearNode(list);
  if (!items || items.length === 0) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  summary.textContent = "Scan Checklist: не хватает цен (" + items.length + " шт.)";
  for (const item of items) {
    const label = item.display_name_ru || item.display_name_en || item.item_id;
    const left = el("span", {}, [
      el("span", { class: "copyable", text: label, onclick: () => copyText(label) }),
      el("span", { class: "muted mono", text: " (" + item.item_id + ")" }),
    ]);
    const right = buildInlineOverrideWidget(item.item_id, null, onSaved);
    list.appendChild(el("div", { class: "checklist-row" }, [left, right]));
  }
}

const ALLOWED_NEXT_PATHS = new Set([
  "/dashboard",
  "/dashboard/capes",
  "/dashboard/cooking",
  "/dashboard/enchant",
  "/dashboard/overrides",
]);

/* ================= LOGIN PAGE ================= */
function initLoginPage() {
  const nextPath = (document.body.dataset.next || "/dashboard/capes").trim();
  const safeNext = ALLOWED_NEXT_PATHS.has(nextPath) ? nextPath : "/dashboard/capes";

  // Attempt seamless 14-day session restore if CSRF cookie is present (always verify against server).
  if (getCookie(CSRF_COOKIE_NAME)) {
    silentRefresh(true).then((ok) => {
      if (ok) window.location.replace(safeNext);
    });
  }

  const form = document.getElementById("login-form");
  const errBox = document.getElementById("login-error");
  const submitBtn = document.getElementById("login-submit");
  if (!form) return;

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    errBox.classList.add("hidden");
    submitBtn.disabled = true;
    const username = document.getElementById("login-username").value.trim();
    const password = document.getElementById("login-password").value;
    try {
      const resp = await fetch("/api/v1/auth/login", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => null);
        errBox.textContent = extractErrorMessage(err, resp.status);
        errBox.classList.remove("hidden");
        return;
      }
      window.location.replace(safeNext);
    } catch {
      errBox.textContent = "Сервер недоступен";
      errBox.classList.remove("hidden");
    } finally {
      submitBtn.disabled = false;
    }
  });
}

/* ================= CAPES BM + LIVE RUN ================= */
function initCapesPage() {
  let lastMissingIds = [];
  let lastCapesData = null;
  let expandedKey = null;
  let runLoading = false;
  let runRequestSeq = 0;

  function buildTaxParams() {
    const params = new URLSearchParams();
    params.set("is_premium", String(document.getElementById("capes-premium").checked));
    params.set("include_buy_order_fee", String(document.getElementById("capes-buy-fee").checked));
    params.set("use_my_buy_orders", String(document.getElementById("capes-my-buys").checked));
    const bmTax = document.getElementById("capes-bm-tax").value.trim();
    if (bmTax) params.set("bm_fast_sell_tax_pct", bmTax);
    return params;
  }

  async function addToRun(row, bucket, triggerBtn) {
    if (triggerBtn) triggerBtn.disabled = true;
    const b = bucket === "q3_q4" ? row.q3_q4 : row.q1_q2;
    const qty = Math.max(1, b.profitable_qty || 1);
    const comps = {};
    for (const c of row.components || []) {
      comps[c.item_id] = (comps[c.item_id] || 0) + c.count;
    }
    const label = "T" + row.tier + "." + row.enchant + " " + (row.display_name_ru || row.faction_name_ru);
    try {
      await apiJson("/api/v1/math/run/items", {
        method: "POST",
        body: JSON.stringify({
          item_id: row.item_id,
          display_name: label,
          tier: row.tier,
          enchant: row.enchant,
          faction: row.faction_key,
          quantity: qty,
          quality_bucket: bucket,
          craft_method: row.craft_method,
          components: comps,
          expected_unit_cost: row.unit_cost || 0,
          expected_unit_sell: b.best_buy_price || 0,
          expected_total_profit: b.total_profit || 0,
        }),
      });
      showToast("Добавлено в ходку: " + label + " ×" + qty);
      await loadRun(true);
    } catch (err) {
      showToast(err.message);
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  function freshnessBadge(status, ageMin) {
    const map = {
      fresh: ["badge badge-fresh", "🟢 " + (ageMin !== null ? ageMin + "м" : "свеж")],
      warn: ["badge badge-warn", "🟡 " + (ageMin !== null ? ageMin + "м" : "15-45м")],
      stale: ["badge badge-stale", "🔴 " + (ageMin !== null ? ageMin + "м" : ">45м")],
      unverified: ["badge badge-muted", "⚪ не сканен"],
    };
    const [cls, txt] = map[status] || map.unverified;
    return el("span", { class: cls, text: txt });
  }

  function buildBucketCell(row, bucketKey) {
    const b = row[bucketKey];
    if (!b || !b.best_buy_price) return el("span", { class: "muted", text: "—" });
    const profitCls = b.total_profit > 0 ? "pos" : "muted";
    const profitSign = b.total_profit > 0 ? "+" : "";
    const qLowLabel = bucketKey === "q3_q4" ? "Q3" : "Q1";
    const qHighLabel = bucketKey === "q3_q4" ? "Q4" : "Q2";
    const lines = [
      el("div", {}, [
        el("span", { class: "mono", text: fmtSilver(b.best_buy_price) }),
        el("span", { class: "muted", text: " · " + b.profitable_qty + "/" + b.total_buy_qty + " шт." }),
      ]),
      el("div", {
        class: profitCls,
        text: profitSign + fmtSilver(b.total_profit) + (b.roi_pct ? " (" + b.roi_pct + "%)" : ""),
      }),
    ];
    if (b.profitable_qty > 0) {
      lines.push(
        el("div", {
          class: "muted",
          text: qLowLabel + ": " + (b.q_low_profitable_qty || 0) + " · " + qHighLabel + ": " + (b.q_high_profitable_qty || 0),
        }),
      );
    }
    if (b.profitable_qty > 0 && row.unit_cost) {
      const btn = el("button", {
        type: "button",
        class: "btn btn-secondary btn-xs",
        text: "+ В ходку (" + b.profitable_qty + ")",
      });
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        addToRun(row, bucketKey, btn);
      });
      lines.push(btn);
    }
    return el("div", {}, lines);
  }

  function buildDetailRow(row) {
    const compList = el("div", {}, [
      el("h3", { text: "Компоненты (инлайн-правка цены)" }),
      el("div", {
        class: "muted",
        text:
          "Путь A (база+герб): " +
          fmtSilver(row.path_a_cost) +
          " · Путь B (зачар): " +
          fmtSilver(row.path_b_cost),
      }),
    ]);
    for (const c of row.components || []) {
      const cName = c.display_name_ru || c.display_name_en || c.item_id;
      compList.appendChild(
        el("div", { class: "checklist-row" }, [
          el("span", {}, [
            el("span", { text: c.count + "× " + cName }),
            el("span", { class: "muted", text: " [" + c.source + (c.location_name ? ", " + c.location_name : "") + "]" }),
          ]),
          buildInlineOverrideWidget(c.item_id, c.unit_price, loadCapes),
        ]),
      );
    }
    if (row.missing_items && row.missing_items.length > 0) {
      for (const mid of row.missing_items) {
        compList.appendChild(
          el("div", { class: "checklist-row" }, [
            el("span", { class: "neg", text: "Нет цены: " + mid }),
            buildInlineOverrideWidget(mid, null, loadCapes),
          ]),
        );
      }
    }

    const ladderBox = el("div", {}, [el("h3", { text: "Лесенка ордеров BM (Q1+Q2 / Q3+Q4)" })]);
    let hasAnyLevels = false;
    for (const [title, qLow, qHigh, b] of [
      ["Q1+Q2", "Q1", "Q2", row.q1_q2],
      ["Q3+Q4", "Q3", "Q4", row.q3_q4],
    ]) {
      if (!b.levels || b.levels.length === 0) continue;
      hasAnyLevels = true;
      ladderBox.appendChild(
        el("div", {
          class: "muted",
          text:
            title +
            " (" +
            qLow +
            ": " +
            (b.q_low_profitable_qty || 0) +
            " · " +
            qHigh +
            ": " +
            (b.q_high_profitable_qty || 0) +
            "):",
        }),
      );
      for (const lvl of b.levels.slice(0, 8)) {
        ladderBox.appendChild(
          el("div", { class: "shopping-item" }, [
            el("span", { class: "mono", text: fmtSilver(lvl.unit_price) + " × " + lvl.amount + " [Q" + lvl.quality + "]" }),
            el("span", { class: lvl.level_profit > 0 ? "pos" : "muted", text: fmtSilver(lvl.level_profit) }),
          ]),
        );
      }
    }
    if (!hasAnyLevels) {
      ladderBox.appendChild(el("p", { class: "muted", text: "Нет прибыльных ордеров на BM." }));
    }

    const td = el("td", { colspan: "5" }, [el("div", { class: "detail-grid" }, [compList, ladderBox])]);
    return el("tr", { class: "detail-row" }, [td]);
  }

  function renderCapes(data) {
    const tbody = document.getElementById("capes-tbody");
    clearNode(tbody);
    if (!data || !data.rows || data.rows.length === 0) {
      tbody.appendChild(el("tr", {}, [el("td", { colspan: "5", class: "muted center", text: "Нет строк по фильтрам." })]));
      return;
    }

    const copyLang = document.getElementById("capes-copy-lang").value;
    for (const row of data.rows) {
      const displayName =
        copyLang === "en"
          ? row.display_name_en || row.faction_name_en
          : row.display_name_ru || row.faction_name_ru;
      const tag = "T" + row.tier + "." + row.enchant + " ";
      const nameCell = el("td", {}, [
        el("div", {}, [
          el("span", {
            class: "copyable",
            text: tag + displayName,
            onclick: (ev) => {
              ev.stopPropagation();
              copyText(displayName);
            },
          }),
        ]),
        el("div", { class: "muted mono", text: row.item_id }),
      ]);

      const methodLabel =
        row.craft_method === "craft_from_base"
          ? "Путь A (база+герб)"
          : row.craft_method === "enchant_faction"
            ? "Путь B (зачар)"
            : "нет цен";
      const costCell = el("td", {}, [
        el("div", { class: "mono", text: fmtSilver(row.unit_cost) }),
        el("div", { class: "muted", text: methodLabel }),
      ]);

      const freshCell = el("td", {}, [
        freshnessBadge(row.bm_freshness, row.bm_age_minutes),
        el("div", {
          class: "muted",
          text: row.bm_daily_volume ? "~" + row.bm_daily_volume + "/день" : "объём —",
        }),
      ]);

      const tr = el(
        "tr",
        {
          onclick: () => {
            expandedKey = expandedKey === row.item_id ? null : row.item_id;
            renderCapes(lastCapesData);
          },
        },
        [nameCell, costCell, el("td", {}, buildBucketCell(row, "q1_q2")), el("td", {}, buildBucketCell(row, "q3_q4")), freshCell],
      );
      tbody.appendChild(tr);
      if (expandedKey === row.item_id) {
        tbody.appendChild(buildDetailRow(row));
      }
    }
  }

  async function loadCapes() {
    const tiers = Array.from(document.querySelectorAll(".tier-cb:checked")).map((c) => c.value);
    if (tiers.length === 0) {
      showToast("Выбери хотя бы один тир");
      return;
    }
    const params = buildTaxParams();
    params.set("tiers", tiers.join(","));
    const fac = document.getElementById("capes-faction").value;
    if (fac) params.set("factions", fac);
    params.set("only_profitable", String(document.getElementById("capes-only-prof").checked));

    try {
      const data = await apiJson("/api/v1/math/capes-bm?" + params.toString());
      lastCapesData = data;
      lastMissingIds = (data.scan_checklist || []).map((i) => i.item_id);
      const prog = document.getElementById("capes-progress");
      prog.textContent =
        "Вариантов: " +
        data.total_variants +
        " · 🟢 " +
        data.scanned_fresh_count +
        " свеж. · 🟡 " +
        data.scanned_warn_count +
        " (15–45м) · Профитных Q1+Q2: " +
        data.profitable_q1_q2_count +
        " · Q3+Q4: " +
        data.profitable_q3_q4_count;

      renderChecklist("capes-checklist-box", "capes-checklist-summary", "capes-checklist-list", data.scan_checklist, loadCapes);
      renderCapes(data);
    } catch (err) {
      showToast(err.message);
    }
  }

  async function loadRun(force = false) {
    if (!force && document.visibilityState === "hidden") return;
    if (runLoading && !force) return;
    const itemsEl = document.getElementById("run-items-list");
    if (!force && itemsEl && document.activeElement && itemsEl.contains(document.activeElement)) {
      return;
    }

    runLoading = true;
    const reqId = ++runRequestSeq;
    try {
      const data = await apiJson("/api/v1/math/run?" + buildTaxParams().toString());
      if (reqId !== runRequestSeq) return;
      if (!force && itemsEl && document.activeElement && itemsEl.contains(document.activeElement)) {
        return;
      }

      const totalsEl = document.getElementById("run-totals");
      clearNode(totalsEl);
      totalsEl.appendChild(el("div", {}, [el("span", { class: "muted", text: "Штук: " }), el("b", { text: data.uncrafted_quantity + "/" + data.total_quantity })]));
      totalsEl.appendChild(el("div", {}, [el("span", { class: "muted", text: "Закуп: " }), el("b", { class: "mono", text: fmtSilver(data.total_expected_cost) })]));
      totalsEl.appendChild(el("div", {}, [el("span", { class: "muted", text: "Профит: " }), el("b", { class: "pos mono", text: fmtSilver(data.total_expected_profit) })]));
      totalsEl.appendChild(
        el("div", {}, [
          el("span", { class: "muted", text: "Дрейф BM: " }),
          el("b", { class: data.drifted_count > 0 ? "warn-text" : "pos", text: String(data.drifted_count) }),
        ]),
      );

      clearNode(itemsEl);
      if (!data.items || data.items.length === 0) {
        itemsEl.appendChild(el("p", { class: "muted", text: "Корзина ходки пуста." }));
      } else {
        for (const item of data.items) {
          const isDrifted = !item.is_crafted && item.drift && item.drift.is_drifted;
          const cardCls = "run-item" + (item.is_crafted ? " crafted" : "") + (isDrifted ? " drifted" : "");
          const qtyInput = el("input", { type: "number", min: "1", value: String(item.quantity), class: "input-xs" });
          qtyInput.addEventListener("change", async () => {
            const val = Number(qtyInput.value);
            if (!Number.isInteger(val) || val < 1) {
              showToast("Количество должно быть >= 1");
              qtyInput.value = String(item.quantity);
              return;
            }
            try {
              await apiJson("/api/v1/math/run/items/" + item.id, {
                method: "PATCH",
                body: JSON.stringify({ quantity: val }),
              });
              await loadRun(true);
            } catch (err) {
              showToast(err.message);
              await loadRun(true);
            }
          });

          const metaParts = [
            item.quality_bucket.toUpperCase(),
            "профит " + fmtSilver(item.expected_total_profit),
            item.created_by ? "автор: " + item.created_by : "",
          ].filter(Boolean);

          const children = [
            el("div", { class: "run-item-top" }, [
              el("b", { text: item.display_name }),
              el("span", { class: "badge badge-muted", text: "×" + item.quantity }),
            ]),
            el("div", { class: "run-item-meta", text: metaParts.join(" · ") }),
          ];
          if (isDrifted) {
            const bestPart =
              item.drift.current_best_buy !== null && item.drift.current_best_buy !== undefined
                ? " · лучш. buy: " + fmtSilver(item.drift.current_best_buy)
                : "";
            children.push(
              el("div", {
                class: "warn-text",
                text:
                  "⚠️ Дрейф BM: осталось " +
                  item.drift.current_profitable_qty +
                  " шт. (не хватает " +
                  item.drift.shortfall_qty +
                  ")" +
                  bestPart,
              }),
            );
          }
          children.push(
            el("div", { class: "run-item-actions" }, [
              qtyInput,
              el("button", {
                type: "button",
                class: "btn btn-secondary btn-xs",
                text: item.is_crafted ? "Вернуть" : "Скрафчено",
                onclick: async () => {
                  try {
                    await apiJson("/api/v1/math/run/items/" + item.id, {
                      method: "PATCH",
                      body: JSON.stringify({ is_crafted: !item.is_crafted }),
                    });
                    await loadRun(true);
                  } catch (err) {
                    showToast(err.message);
                    await loadRun(true);
                  }
                },
              }),
              el("button", {
                type: "button",
                class: "btn btn-danger btn-xs",
                text: "×",
                onclick: async () => {
                  try {
                    await apiJson("/api/v1/math/run/items/" + item.id, { method: "DELETE" });
                    await loadRun(true);
                  } catch (err) {
                    showToast(err.message);
                    await loadRun(true);
                  }
                },
              }),
            ]),
          );
          itemsEl.appendChild(el("div", { class: cardCls }, children));
        }
      }

      const shopEl = document.getElementById("run-shopping-list");
      clearNode(shopEl);
      if (!data.shopping_list || data.shopping_list.length === 0) {
        shopEl.appendChild(el("p", { class: "muted", text: "Нет нераскрафченных компонентов." }));
      } else {
        for (const s of data.shopping_list) {
          const name = s.display_name_ru || s.display_name_en || s.item_id;
          shopEl.appendChild(
            el("div", { class: "shopping-item" }, [
              el("span", {}, [
                el("span", { class: "copyable", text: s.quantity + "× " + name, onclick: () => copyText(name) }),
                el("span", { class: "muted", text: s.location_name ? " (" + s.location_name + ")" : "" }),
              ]),
              el("span", { class: "mono", text: fmtSilver(s.total_cost) }),
            ]),
          );
        }
      }
    } catch {
      // Quietly ignore transient background poll errors
    } finally {
      if (reqId === runRequestSeq) {
        runLoading = false;
      }
    }
  }

  document.getElementById("capes-refresh-btn").addEventListener("click", () => {
    loadCapes();
    loadRun(true);
  });
  for (const cb of document.querySelectorAll(".tier-cb")) {
    cb.addEventListener("change", () => loadCapes());
  }
  document.getElementById("capes-faction").addEventListener("change", () => loadCapes());
  document.getElementById("capes-only-prof").addEventListener("change", () => loadCapes());
  for (const id of ["capes-my-buys", "capes-premium", "capes-buy-fee"]) {
    document.getElementById(id).addEventListener("change", () => {
      loadCapes();
      loadRun(true);
    });
  }
  document.getElementById("capes-bm-tax").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      loadCapes();
      loadRun(true);
    }
  });
  document.getElementById("capes-copy-lang").addEventListener("change", () => {
    if (lastCapesData) renderCapes(lastCapesData);
  });
  const capesAodpBtn = document.getElementById("capes-aodp-btn");
  capesAodpBtn.addEventListener("click", async () => {
    if (lastMissingIds.length === 0) {
      showToast("Недостающих компонентов нет");
      return;
    }
    capesAodpBtn.disabled = true;
    try {
      const res = await apiJson("/api/v1/math/refresh-aodp", {
        method: "POST",
        body: JSON.stringify({ item_ids: lastMissingIds.slice(0, 200) }),
      });
      showToast(
        res.partial_failure && res.warning
          ? res.warning
          : "AODP: обновлено " + res.snapshots_upserted + " снапшотов (пропущено по cooldown: " + res.skipped_cooldown_count + ")",
      );
      await loadCapes();
    } catch (err) {
      showToast(err.message);
    } finally {
      capesAodpBtn.disabled = false;
    }
  });
  document.getElementById("run-clear-btn").addEventListener("click", async () => {
    if (!window.confirm("Очистить всю текущую ходку?")) return;
    try {
      await apiJson("/api/v1/math/run", { method: "DELETE" });
      showToast("Ходка очищена");
      await loadRun(true);
    } catch (err) {
      showToast(err.message);
    }
  });

  loadCapes();
  loadRun(true);
  setInterval(() => loadRun(false), 3000);
}

/* ================= COOKING & SAUCES ================= */
function initCookingPage() {
  let filletDelta = 0;
  let lastAodpIds = [];
  let lastCookingData = null;
  let expandedDishId = null;

  function renderDishes(data) {
    const tbody = document.getElementById("cook-tbody");
    clearNode(tbody);
    if (!data || !data.dishes || data.dishes.length === 0) {
      const emptyMsg =
        data && data.total_recipes > 0
          ? "По текущему фильтру ничего не найдено."
          : "Рецепты не загружены (запусти python -m scripts.sync_catalog --recipes-only).";
      tbody.appendChild(el("tr", {}, [el("td", { colspan: "6", class: "muted center", text: emptyMsg })]));
      return;
    }
    const useFocus = document.getElementById("cook-use-focus").checked;
    for (const dish of data.dishes) {
      const title = (dish.is_pinned ? "⭐ " : "") + "T" + dish.tier + "." + dish.enchant + " " + (dish.display_name_ru || dish.display_name_en || dish.item_id);
      const profCls = dish.profit_per_batch !== null ? (dish.profit_per_batch > 0 ? "pos" : "neg") : "muted";
      const focusCost = dish.effective_focus_cost || dish.crafting_focus;
      const focusCellText = !useFocus
        ? "без фокуса"
        : dish.silver_per_focus !== null
          ? fmtDec(dish.silver_per_focus) + " (" + focusCost + " ф.)"
          : "—";
      const tr = el(
        "tr",
        {
          onclick: () => {
            expandedDishId = expandedDishId === dish.item_id ? null : dish.item_id;
            renderDishes(lastCookingData);
          },
        },
        [
          el("td", {}, [el("div", { text: title }), el("div", { class: "muted mono", text: dish.item_id })]),
          el("td", {
            class: "mono",
            text: fmtSilver(dish.total_batch_cost) + " (×" + dish.amount_crafted + ") / " + fmtSilver(dish.unit_cost),
          }),
          el("td", { class: "mono", text: fmtSilver(dish.station_fee) }),
          el("td", {}, [
            el("div", { class: "mono", text: fmtSilver(dish.best_sell_price) }),
            el("div", { class: "muted", text: (dish.best_sell_location_name || "—") + (dish.daily_volume ? " · ~" + dish.daily_volume + "/д" : "") }),
          ]),
          el("td", { class: profCls, text: fmtSilver(dish.profit_per_batch) + (dish.roi_pct !== null ? " (" + dish.roi_pct + "%)" : "") }),
          el("td", { class: "mono", text: focusCellText }),
        ],
      );
      tbody.appendChild(tr);

      if (expandedDishId === dish.item_id) {
        const list = el("div", { class: "checklist-grid" });
        for (const ing of dish.ingredients || []) {
          const name = ing.display_name_ru || ing.display_name_en || ing.item_id;
          const rrrTag = ing.returnable ? "RRR" : "БЕЗ RRR";
          const effPart = ing.effective_buy_price !== null && ing.effective_buy_price !== undefined ? " · эфф. " + fmtSilver(ing.effective_buy_price) : "";
          list.appendChild(
            el("div", { class: "checklist-row" }, [
              el("span", {}, [
                el("span", { text: ing.count + "× " + name + " (" + rrrTag + ")" }),
                el("span", { class: "muted", text: effPart + " [" + ing.source + (ing.location_name ? ", " + ing.location_name : "") + "]" }),
              ]),
              buildInlineOverrideWidget(ing.item_id, ing.unit_price, loadCooking),
            ]),
          );
        }
        tbody.appendChild(el("tr", { class: "detail-row" }, [el("td", { colspan: "6" }, [list])]));
      }
    }
  }

  async function loadCooking() {
    const params = new URLSearchParams();
    params.set("rrr_pct", document.getElementById("cook-rrr").value || "47.9");
    params.set("station_fee_per_100", document.getElementById("cook-station").value || "400");
    params.set("focus_cost_efficiency", document.getElementById("cook-fce").value || "0");
    params.set("use_focus", String(document.getElementById("cook-use-focus").checked));
    params.set("is_premium", String(document.getElementById("cook-premium").checked));
    params.set("include_buy_order_fee", String(document.getElementById("cook-buy-fee").checked));
    params.set("use_my_buy_orders", String(document.getElementById("cook-my-buys").checked));
    params.set("fillet_delta", String(filletDelta));
    const q = document.getElementById("cook-query").value.trim();
    if (q) params.set("query", q);
    const manualFillet = document.getElementById("fillet-manual").value.trim();
    if (manualFillet) params.set("manual_fillet_price", manualFillet);

    document.getElementById("fillet-delta-badge").textContent = "Δ " + (filletDelta >= 0 ? "+" : "") + filletDelta;

    try {
      const data = await apiJson("/api/v1/math/cooking?" + params.toString());
      lastCookingData = data;
      lastAodpIds =
        data.missing_aodp_item_ids && data.missing_aodp_item_ids.length > 0
          ? data.missing_aodp_item_ids
          : (data.scan_checklist || []).map((i) => i.item_id);

      // Fillet analysis with localized best fish name + city column
      const fa = data.fillet_analysis;
      const bestOpt = (fa.options || []).find((o) => o.item_id === fa.best_market_item_id);
      const bestLabel = bestOpt
        ? bestOpt.display_name_ru || bestOpt.display_name_en || bestOpt.item_id
        : fa.best_market_item_id;
      document.getElementById("fillet-summary").textContent =
        "Активная цена 1 филе: " +
        fmtDec(fa.chosen_fillet_price) +
        (bestLabel ? " · Лучший рынок: " + bestLabel + " (" + fmtDec(fa.best_market_cost_per_fillet) + ")" : "");

      const fTbody = document.getElementById("fillet-tbody");
      clearNode(fTbody);
      for (const opt of (fa.options || []).slice(0, 10)) {
        const name = opt.display_name_ru || opt.display_name_en || opt.item_id;
        fTbody.appendChild(
          el("tr", {}, [
            el("td", { text: name + (opt.kind === "chopped_sell" ? " (sell)" : "") }),
            el("td", { class: "muted", text: opt.location_name || "—" }),
            el("td", { text: String(opt.fillets_per_unit) }),
            el("td", { class: "mono", text: fmtSilver(opt.raw_unit_price) }),
            el("td", { class: "mono", text: fmtDec(opt.cost_per_fillet) }),
          ]),
        );
      }

      // Seaweed (T1_SEAWEED) price + inline override
      const seaweedBar = document.getElementById("cook-seaweed-bar");
      if (seaweedBar) {
        clearNode(seaweedBar);
        const sw = data.seaweed_quote;
        const swLabel = sw ? sw.display_name_ru || sw.display_name_en || sw.item_id : "T1_SEAWEED";
        const swPrice = sw ? fmtSilver(sw.effective_buy_price) : "—";
        const swMeta = sw ? " [" + sw.source + (sw.location_name ? ", " + sw.location_name : "") + "]" : "";
        seaweedBar.appendChild(
          el("span", {}, [
            el("b", { text: swLabel + ": " }),
            el("span", { class: "mono", text: swPrice }),
            el("span", { class: "muted", text: swMeta }),
          ]),
        );
        seaweedBar.appendChild(buildInlineOverrideWidget("T1_SEAWEED", sw ? sw.unit_price : null, loadCooking));
      }

      // Sauces
      const sBox = document.getElementById("sauces-cards");
      clearNode(sBox);
      for (const s of data.sauces || []) {
        const methodBadge =
          s.recommended_method === "craft"
            ? el("span", { class: "badge badge-fresh", text: "КРАФТ (0% RRR)" })
            : s.recommended_method === "buy"
              ? el("span", { class: "badge badge-warn", text: "ПОКУПКА BUY" })
              : el("span", { class: "badge badge-muted", text: "НЕТ ЦЕН" });
        sBox.appendChild(
          el("div", { class: "sauce-card" }, [
            el("div", { class: "run-item-top" }, [el("b", { text: "Соус ." + s.level }), methodBadge]),
            el("div", { class: "muted", text: s.fillets_required + " филе + " + s.seaweed_required + " водор." }),
            el("div", { class: "mono", text: "Крафт: " + fmtSilver(s.craft_cost) }),
            el("div", { class: "mono", text: "Покупка: " + fmtSilver(s.buy_cost) }),
          ]),
        );
      }

      renderChecklist("cook-checklist-box", "cook-checklist-summary", "cook-checklist-list", data.scan_checklist, loadCooking);
      renderDishes(data);
    } catch (err) {
      showToast(err.message);
    }
  }

  document.getElementById("cook-refresh-btn").addEventListener("click", loadCooking);
  document.getElementById("cook-use-focus").addEventListener("change", () => {
    const rrrInput = document.getElementById("cook-rrr");
    const useFocus = document.getElementById("cook-use-focus").checked;
    if (useFocus && rrrInput.value === "15.2") rrrInput.value = "47.9";
    else if (!useFocus && rrrInput.value === "47.9") rrrInput.value = "15.2";
    loadCooking();
  });
  for (const id of ["cook-premium", "cook-buy-fee", "cook-my-buys"]) {
    document.getElementById(id).addEventListener("change", loadCooking);
  }
  for (const id of ["cook-query", "cook-rrr", "cook-fce", "cook-station", "fillet-manual"]) {
    document.getElementById(id).addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        loadCooking();
      }
    });
  }
  document.getElementById("fillet-minus-btn").addEventListener("click", () => {
    filletDelta -= 20;
    loadCooking();
  });
  document.getElementById("fillet-plus-btn").addEventListener("click", () => {
    filletDelta += 20;
    loadCooking();
  });
  document.getElementById("fillet-reset-btn").addEventListener("click", () => {
    filletDelta = 0;
    document.getElementById("fillet-manual").value = "";
    loadCooking();
  });
  const cookAodpBtn = document.getElementById("cook-aodp-btn");
  cookAodpBtn.addEventListener("click", async () => {
    if (lastAodpIds.length === 0) {
      showToast("Недостающих позиций нет");
      return;
    }
    cookAodpBtn.disabled = true;
    try {
      const res = await apiJson("/api/v1/math/refresh-aodp", {
        method: "POST",
        body: JSON.stringify({ item_ids: lastAodpIds.slice(0, 200), include_sell_cities: true }),
      });
      showToast(
        res.partial_failure && res.warning
          ? res.warning
          : "AODP: обновлено " + res.snapshots_upserted + " снапшотов (пропущено по cooldown: " + res.skipped_cooldown_count + ")",
      );
      await loadCooking();
    } catch (err) {
      showToast(err.message);
    } finally {
      cookAodpBtn.disabled = false;
    }
  });

  loadCooking();
}

/* ================= ENCHANTING ================= */
function initEnchantPage() {
  let searchTimer = null;

  async function loadEnchant() {
    const params = new URLSearchParams();
    params.set("tier", document.getElementById("ench-tier").value);
    params.set("artifact_count", document.getElementById("ench-slot").value);
    params.set("sell_tax_mode", document.getElementById("ench-tax-mode").value);
    params.set("is_premium", String(document.getElementById("ench-premium").checked));
    params.set("include_buy_order_fee", String(document.getElementById("ench-buy-fee").checked));
    params.set("use_my_buy_orders", String(document.getElementById("ench-my-buys").checked));
    const itemId = document.getElementById("ench-item-id").value.trim();
    if (itemId) params.set("item_id", itemId);
    const basePrice = document.getElementById("ench-base-price").value.trim();
    if (basePrice) params.set("base_price", basePrice);

    try {
      const data = await apiJson("/api/v1/math/enchant?" + params.toString());
      document.getElementById("ench-title").textContent =
        "Зачарование T" +
        data.tier +
        " · " +
        data.artifact_count +
        " артефактов" +
        (data.display_name_ru ? " — " + data.display_name_ru : data.item_id ? " — " + data.item_id : "");

      const matsBox = document.getElementById("ench-materials");
      clearNode(matsBox);
      for (const [label, q] of [
        ["Руны (.1)", data.rune_quote],
        ["Души (.2)", data.soul_quote],
        ["Реликты (.3)", data.relic_quote],
      ]) {
        matsBox.appendChild(
          el("div", { class: "card" }, [
            el("div", { class: "muted", text: label + " (" + q.item_id + ")" }),
            el("div", { class: "mono", text: fmtSilver(q.effective_buy_price) + " / шт." }),
            buildInlineOverrideWidget(q.item_id, q.unit_price, loadEnchant),
          ]),
        );
      }

      const tbody = document.getElementById("ench-tbody");
      clearNode(tbody);
      for (const s of data.steps || []) {
        const savCls = s.savings_vs_buying_target !== null ? (s.savings_vs_buying_target > 0 ? "pos" : "neg") : "muted";
        const profCls = s.profit_vs_market !== null ? (s.profit_vs_market > 0 ? "pos" : "neg") : "muted";
        tbody.appendChild(
          el("tr", {}, [
            el("td", { text: "." + s.from_enchant + " → ." + s.to_enchant }),
            el("td", { class: "mono", text: fmtSilver(s.materials_cost) }),
            el("td", { class: "mono", text: fmtSilver(s.start_item_price) }),
            el("td", { class: "mono", text: fmtSilver(s.total_cost) }),
            el("td", { class: "mono", text: fmtSilver(s.target_market_price) }),
            el("td", { class: savCls + " mono", text: fmtSilver(s.savings_vs_buying_target) }),
            el("td", { class: profCls + " mono", text: fmtSilver(s.profit_vs_market) + (s.roi_pct !== null ? " (" + s.roi_pct + "%)" : "") }),
          ]),
        );
      }
    } catch (err) {
      showToast(err.message);
    }
  }

  const searchInput = document.getElementById("ench-item-search");
  const resultsBox = document.getElementById("ench-search-results");
  searchInput.addEventListener("input", () => {
    if (searchTimer) clearTimeout(searchTimer);
    const q = searchInput.value.trim();
    if (q.length < 2) {
      resultsBox.classList.add("hidden");
      return;
    }
    searchTimer = setTimeout(async () => {
      try {
        const hits = await apiJson(
          "/api/v1/math/items/search?q=" + encodeURIComponent(q) + "&limit=50&base_only=true&min_tier=4",
        );
        clearNode(resultsBox);
        const seenBases = new Set();
        const filtered = (hits || []).filter((hit) => {
          if (!hit.tier || hit.tier < 4 || hit.tier > 8 || !hit.enchant_slot) return false;
          const base = hit.unique_name.split("@")[0];
          if (seenBases.has(base)) return false;
          seenBases.add(base);
          return true;
        });
        if (filtered.length === 0) {
          resultsBox.classList.add("hidden");
          return;
        }
        for (const hit of filtered.slice(0, 10)) {
          const baseId = hit.unique_name.split("@")[0];
          const label =
            "T" +
            hit.tier +
            " " +
            (hit.name_ru || hit.name_en || baseId) +
            " (" +
            baseId +
            ") [" +
            hit.enchant_slot +
            "]";
          resultsBox.appendChild(
            el("button", {
              type: "button",
              class: "search-hit",
              text: label,
              onclick: () => {
                document.getElementById("ench-item-id").value = baseId;
                document.getElementById("ench-tier").value = String(hit.tier);
                document.getElementById("ench-slot").value = String(hit.enchant_slot);
                document.getElementById("ench-base-price").value = "";
                searchInput.value = hit.name_ru || hit.name_en || baseId;
                resultsBox.classList.add("hidden");
                loadEnchant();
              },
            }),
          );
        }
        resultsBox.classList.remove("hidden");
      } catch {
        resultsBox.classList.add("hidden");
      }
    }, 250);
  });

  document.getElementById("ench-tier").addEventListener("change", () => {
    const itemIdEl = document.getElementById("ench-item-id");
    if (itemIdEl.value.trim()) {
      itemIdEl.value = "";
      searchInput.value = "";
      resultsBox.classList.add("hidden");
    }
    loadEnchant();
  });
  for (const id of ["ench-slot", "ench-tax-mode", "ench-premium", "ench-buy-fee", "ench-my-buys"]) {
    document.getElementById(id).addEventListener("change", loadEnchant);
  }
  document.getElementById("ench-base-price").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      loadEnchant();
    }
  });
  document.getElementById("ench-calc-btn").addEventListener("click", loadEnchant);
  const enchAodpBtn = document.getElementById("ench-aodp-btn");
  enchAodpBtn.addEventListener("click", async () => {
    const t = document.getElementById("ench-tier").value;
    const itemIds = ["T" + t + "_RUNE", "T" + t + "_SOUL", "T" + t + "_RELIC"];
    const selItem = document.getElementById("ench-item-id").value.trim();
    if (selItem) {
      itemIds.push(selItem, selItem + "@1", selItem + "@2", selItem + "@3");
    }
    enchAodpBtn.disabled = true;
    try {
      const res = await apiJson("/api/v1/math/refresh-aodp", {
        method: "POST",
        body: JSON.stringify({ item_ids: itemIds }),
      });
      showToast(
        res.partial_failure && res.warning
          ? res.warning
          : "AODP: обновлено " + res.snapshots_upserted + " снапшотов (пропущено по cooldown: " + res.skipped_cooldown_count + ")",
      );
      await loadEnchant();
    } catch (err) {
      showToast(err.message);
    } finally {
      enchAodpBtn.disabled = false;
    }
  });
  document.getElementById("ench-clear-item-btn").addEventListener("click", () => {
    document.getElementById("ench-item-id").value = "";
    document.getElementById("ench-base-price").value = "";
    searchInput.value = "";
    resultsBox.classList.add("hidden");
    loadEnchant();
  });

  loadEnchant();
}

/* ================= OVERRIDES ================= */
function initOverridesPage() {
  let searchTimer = null;

  async function loadOverrides() {
    const tbody = document.getElementById("overrides-tbody");
    try {
      const rows = await apiJson("/api/v1/math/overrides");
      clearNode(tbody);
      if (!rows || rows.length === 0) {
        tbody.appendChild(el("tr", {}, [el("td", { colspan: "7", class: "muted center", text: "Ручных цен нет." })]));
        return;
      }
      for (const r of rows) {
        const localizedName = r.display_name_ru || r.display_name_en;
        const itemCell = localizedName
          ? el("td", {}, [el("div", { text: localizedName }), el("div", { class: "muted mono", text: r.item_id })])
          : el("td", { class: "mono", text: r.item_id });
        const locLabel = r.location_name || (r.location_id ? r.location_id : "Везде");
        tbody.appendChild(
          el("tr", {}, [
            itemCell,
            el("td", { text: locLabel }),
            el("td", { class: "mono", text: fmtSilver(r.unit_price) }),
            el("td", { text: r.note || "—" }),
            el("td", { text: r.updated_by || "—" }),
            el("td", { class: "muted", text: new Date(r.updated_at).toLocaleString("ru-RU") }),
            el("td", {}, [
              el("button", {
                type: "button",
                class: "btn btn-danger btn-xs",
                text: "Удалить",
                onclick: async () => {
                  try {
                    await apiJson(
                      "/api/v1/math/overrides?item_id=" +
                        encodeURIComponent(r.item_id) +
                        "&location_id=" +
                        encodeURIComponent(r.location_id),
                      { method: "DELETE" },
                    );
                    showToast("Удалено");
                    await loadOverrides();
                  } catch (err) {
                    showToast(err.message);
                  }
                },
              }),
            ]),
          ]),
        );
      }
    } catch (err) {
      showToast(err.message);
    }
  }

  const ovSearch = document.getElementById("ov-item-search");
  const ovResults = document.getElementById("ov-search-results");
  if (ovSearch && ovResults) {
    ovSearch.addEventListener("input", () => {
      if (searchTimer) clearTimeout(searchTimer);
      const q = ovSearch.value.trim();
      if (q.length < 2) {
        ovResults.classList.add("hidden");
        return;
      }
      searchTimer = setTimeout(async () => {
        try {
          const hits = await apiJson("/api/v1/math/items/search?q=" + encodeURIComponent(q) + "&limit=12");
          clearNode(ovResults);
          if (!hits || hits.length === 0) {
            ovResults.classList.add("hidden");
            return;
          }
          for (const hit of hits) {
            const name = hit.name_ru || hit.name_en || hit.unique_name;
            const tierTag = hit.tier ? "T" + hit.tier + (hit.enchant ? "." + hit.enchant : "") + " " : "";
            ovResults.appendChild(
              el("button", {
                type: "button",
                class: "search-hit",
                text: tierTag + name + " (" + hit.unique_name + ")",
                onclick: () => {
                  document.getElementById("ov-item-id").value = hit.unique_name;
                  ovSearch.value = name;
                  ovResults.classList.add("hidden");
                  document.getElementById("ov-price").focus();
                },
              }),
            );
          }
          ovResults.classList.remove("hidden");
        } catch {
          ovResults.classList.add("hidden");
        }
      }, 250);
    });
  }

  document.getElementById("override-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try {
      await apiJson("/api/v1/math/overrides", {
        method: "PUT",
        body: JSON.stringify({
          item_id: document.getElementById("ov-item-id").value.trim(),
          location_id: document.getElementById("ov-location-id").value,
          unit_price: Number(document.getElementById("ov-price").value),
          note: document.getElementById("ov-note").value.trim() || null,
        }),
      });
      document.getElementById("ov-item-id").value = "";
      if (ovSearch) ovSearch.value = "";
      document.getElementById("ov-price").value = "";
      document.getElementById("ov-note").value = "";
      showToast("Оверрайд сохранён");
      await loadOverrides();
    } catch (err) {
      showToast(err.message);
    }
  });

  loadOverrides();
}

/* ================= BOOTSTRAP ================= */
document.addEventListener("DOMContentLoaded", () => {
  const logoutBtn = document.getElementById("logout-btn");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      clearLastRefreshTs();
      try {
        await apiFetch("/api/v1/auth/logout", { method: "POST" });
      } finally {
        window.location.replace("/login");
      }
    });
  }

  const page = document.body.dataset.page;
  if (page === "login") initLoginPage();
  else if (page === "capes") initCapesPage();
  else if (page === "cooking") initCookingPage();
  else if (page === "enchant") initEnchantPage();
  else if (page === "overrides") initOverridesPage();
});
