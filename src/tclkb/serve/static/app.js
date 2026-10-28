"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const state = {
    categories: [], category: "", query: "", products: [], total: 0,
    documents: [], documentCategory: "", documentQuery: "", documentTotal: 0,
    selected: [], cache: new Map(), catalogRequest: 0, documentRequest: 0,
    lastAnswer: null, lastQuestion: "", asking: false, askController: null,
    history: [], dialogTrigger: null, dialogRequest: 0
  };
  const HISTORY_KEY = "tclkb.questions.v1";
  const CATEGORY_ORDER = ["tv", "air_conditioner", "refrigerator", "washer", "monitor", "smart_lock"];
  const PAGE_SIZE = 9;
  const uploads = { files: [], jobs: [], pending: [], busy: false, requesting: false, timer: null, trigger: null, statuses: new Map(), loaded: false, rendered: "", revision: 0 };
  const UPLOAD_MAX_SIZE = 25 * 1024 * 1024;
  const UPLOAD_EXTENSIONS = new Set(["pdf", "docx", "txt", "md", "html", "csv"]);
  const UPLOAD_STAGES = { queued: "等待整理", validating: "检查文件", parsing: "读取文档内容", extracting: "整理产品信息", embedding: "整理资料知识", indexing: "更新可查询内容", completed: "整理完成", failed: "导入未完成" };
  const embedding = { data: null, choice: "", busy: false, requesting: false, refreshAgain: false, timer: null, trigger: null, revision: 0, stale: false, budgetDirty: false, budgetProfileId: "", fetchError: false };
  let toastTimer;
  let artSerial = 0;

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
  }

  // API values are plain text. The browser never receives raw document HTML.
  function safeLink(value, page) {
    if (typeof value !== "string" || !value.trim()) return "";
    const candidate = value.trim();
    try {
      const url = new URL(candidate, window.location.origin);
      if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) return "";
      if (url.origin === window.location.origin) {
        if (!/^\/api\/documents\/(?:\d+|k-[a-f0-9]{20})\/file$/.test(url.pathname) || url.search) return "";
      } else if (!/^https?:\/\//i.test(candidate)) {
        return "";
      }
      if (page && Number.isInteger(Number(page)) && Number(page) > 0 && !url.hash) url.hash = `page=${Number(page)}`;
      return url.origin === window.location.origin ? `${url.pathname}${url.hash}` : url.href;
    } catch { return ""; }
  }

  function sourceLink(source) {
    return safeLink(source.open_url, source.page) || safeLink(source.source_url, source.page);
  }

  function linkMarkup(url, label, className = "") {
    return url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" class="${esc(className)}">${esc(label)}<span class="sr-only">（在新窗口打开）</span></a>` : "";
  }

  async function api(path, options = {}) {
    const response = await fetch(path, { ...options, headers: { Accept: "application/json", ...(options.headers || {}) } });
    if (!response.ok) {
      const error = new Error(response.status === 404 ? "not_found" : "unavailable");
      error.status = response.status;
      try {
        const body = await response.json();
        if (typeof body.detail === "string") error.userMessage = body.detail;
      } catch { /* A non-JSON error still gets the normal retry state. */ }
      throw error;
    }
    return response.json();
  }

  function valueText(parameter) {
    if (parameter.value === null || parameter.value === undefined || parameter.value === "") return "暂未收录";
    const original = String(parameter.value);
    // Display-only typography for four unambiguous units observed in the 360-row parameter snapshot.
    // Ranges, compound specifications and every other unit keep their exact original spelling.
    const simple = original.match(/^([+-]?\d+(?:\.\d+)?)\s*(w|l|db|kg)$/i);
    if (!simple) return original;
    const units = { w: "W", l: "L", db: "dB", kg: "kg" };
    return `${simple[1].replace(/\.0+$/, "")} ${units[simple[2].toLowerCase()]}`;
  }
  const countText = (value) => Number.isFinite(Number(value)) ? Number(value).toLocaleString("zh-CN") : "—";

  function productArt(category, small = false) {
    const uid = `p${++artSerial}`;
    const common = `<defs><linearGradient id="${uid}-metal" x1=".1" y1="0" x2="1" y2="1"><stop stop-color="#fff"/><stop offset=".55" stop-color="#e8edf2"/><stop offset="1" stop-color="#bccbd7"/></linearGradient><linearGradient id="${uid}-glass" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#2f5367"/><stop offset=".6" stop-color="#8baeb3"/><stop offset="1" stop-color="#d8e5da"/></linearGradient></defs><ellipse cx="110" cy="143" rx="74" ry="8" fill="#c8d3df" opacity=".25"/>`;
    const metal = `url(#${uid}-metal)`;
    const glass = `url(#${uid}-glass)`;
    const drawings = {
      tv: `<path d="m53 126-10 14h9l12-14m94 0 12 14h9l-10-14" fill="#596e7f"/><rect x="20" y="29" width="180" height="102" rx="3" fill="#344552"/><rect x="24" y="33" width="172" height="92" fill="${glass}"/><path d="m24 103 38-33 36 28 39-44 59 48v23H24v-22Z" fill="#84aaa9"/><path d="m24 115 73-23 42 17 57-35v51H24v-10Z" fill="#bfd4ca"/><path d="M24 120c47-17 79 1 108-7s43-4 64 4v8H24v-5Z" fill="#e0e8dc"/>`,
      monitor: `<rect x="23" y="22" width="174" height="106" rx="5" fill="#31414e"/><path d="M28 27h164v92H28z" fill="${glass}"/><path d="m28 99 51-37 30 27 41-44 42 55v19H28V99Z" fill="#b0ccca"/><path d="M99 128h22v14H99z" fill="#8c9ba8"/><path d="m83 142 54-1 16 6H67l16-5Z" fill="#a6b6c4"/>`,
      air_conditioner: `<path d="m35 51 143-3 13 7v57l-157 3-8-9V61q0-9 9-10Z" fill="#c4d1dd"/><path d="m33 52 146 2q10 0 10 10v35q0 11-11 11l-144-3q-9 0-9-9V63q0-11 8-11Z" fill="${metal}"/><path d="m33 91 147 3-3 10-140-2-4-11Z" fill="#a9bac8"/><path d="m40 96 130 2m-129 3 128 2" stroke="#849bad" stroke-width=".7"/><path d="m36 57 140 2" stroke="#fff" stroke-width="2"/><circle cx="172" cy="73" r="1.6" fill="#7fa6ba"/>`,
      refrigerator: `<path d="m77 10 63-4 10 7v127l-64 7-10-7V10Z" fill="#c0ccd7"/><path d="m76 10 64 4v129l-64-3V10Z" fill="${metal}"/><path d="m78 78 60 2" stroke="#b2c0cd"/><path d="M131 25v43m0 25v34" stroke="#94a7b7" stroke-width="2.1" stroke-linecap="round"/><path d="m80 15 55 4" stroke="#fff"/><path d="M82 141v5m51-2v4" stroke="#71889c" stroke-width="2"/>`,
      washer: `<path d="m64 31 88-7 11 10v104l-89 6-10-7V31Z" fill="#b7c7d5"/><path d="m64 31 89 3v107l-89-4V31Z" fill="${metal}"/><path d="m66 54 85 2" stroke="#b8c6d2"/><rect x="72" y="40" width="31" height="8" rx="1" fill="#d4dee6"/><circle cx="135" cy="45" r="5" fill="#9aacbc"/><circle cx="110" cy="95" r="30" fill="#a9bac8"/><circle cx="110" cy="95" r="25" fill="#3d5669"/><circle cx="110" cy="95" r="20" fill="${glass}"/><path d="M96 87c5-9 15-10 23-5" stroke="#a6c4d0" stroke-width="2" stroke-linecap="round"/><path d="m70 34 78 3" stroke="#fff"/>`,
      smart_lock: `<rect x="88" y="11" width="47" height="133" rx="10" fill="#7f8f9e"/><rect x="85" y="9" width="45" height="133" rx="9" fill="#2c3e4d"/><rect x="90" y="15" width="34" height="70" rx="6" fill="#1c2b37"/><circle cx="107" cy="31" r="7" fill="#536d82"/><circle cx="107" cy="31" r="4" fill="#273e50"/><path d="M97 48h3m7 0h3m7 0h1m-21 9h3m7 0h3m7 0h1m-21 9h3m7 0h3m7 0h1" stroke="#8b9ead" stroke-width="1.5" stroke-linecap="round"/><rect x="98" y="90" width="65" height="12" rx="6" fill="#62798c"/><circle cx="107" cy="121" r="5" fill="#182b39"/>`
    };
    return `<svg class="${small ? "category-art" : "product-svg"}" viewBox="0 0 220 160" fill="none" aria-hidden="true">${common}${drawings[category] || drawings.tv}</svg>`;
  }

  function renderCategories() {
    const ordered = [...state.categories].sort((a, b) => {
      const ai = CATEGORY_ORDER.indexOf(a.id), bi = CATEGORY_ORDER.indexOf(b.id);
      return (ai < 0 ? 100 : ai) - (bi < 0 ? 100 : bi);
    });
    $("category-list").innerHTML = ordered.map((category) => `<button type="button" class="category-button" data-category="${esc(category.id)}" aria-pressed="${category.id === state.category}">${productArt(category.id, true)}<strong>${esc(category.name)}</strong><span>${category.product_count ? `${countText(category.product_count)} 款产品` : `${countText(category.document_count)} 份资料`}</span></button>`).join("");
    const current = $("document-category").value;
    $("document-category").innerHTML = `<option value="">全部品类</option>${ordered.map((category) => `<option value="${esc(category.id)}">${esc(category.name)}</option>`).join("")}`;
    $("document-category").value = current;
    const uploadCategory = $("upload-category").value;
    $("upload-category").innerHTML = `<option value="">自动识别</option>${ordered.map((category) => `<option value="${esc(category.id)}">${esc(category.name)}</option>`).join("")}`;
    $("upload-category").value = uploadCategory;
  }

  function updateStats(stats) {
    if (!stats) return;
    $("stat-products").textContent = countText(stats.products);
    $("stat-parameters").textContent = countText(stats.parameters);
    $("stat-documents").textContent = countText(stats.documents);
  }

  function productCard(product) {
    const isSelected = state.selected.some((item) => item.id === product.id);
    const parameters = Array.isArray(product.parameters) ? product.parameters.slice(0, 3) : [];
    return `<article class="product-card"><div class="product-visual">${productArt(product.category_id)}<span class="illustration-note">品类示意</span></div><div class="product-card-body"><div class="product-category">${esc(product.category_name)}</div><h4>${esc(product.model)}</h4><p class="product-param-count">${countText(product.param_count)} 项已收录参数</p><div class="product-preview">${parameters.length ? parameters.map((p) => `<div class="preview-row"><span>${esc(p.name || p.key)}</span><strong>${esc(valueText(p))}</strong></div>`).join("") : `<div class="preview-row"><span>参数暂未收录</span></div>`}</div></div><div class="product-card-footer"><button class="product-detail-button" type="button" data-product="${esc(product.id)}">查看参数 <span aria-hidden="true">↗</span></button><button class="compare-add${isSelected ? " is-selected" : ""}" type="button" data-compare="${esc(product.id)}" aria-pressed="${isSelected}" aria-label="${isSelected ? "从对比中移除" : "加入对比"} ${esc(product.model)}"><span aria-hidden="true">${isSelected ? "✓" : "+"}</span>${isSelected ? "已加入" : "对比"}</button></div></article>`;
  }

  function emptyMarkup(title, description, button = "") {
    return `<div class="empty-state"><div class="empty-icon" aria-hidden="true">⌕</div><h3>${esc(title)}</h3><p>${esc(description)}</p>${button}</div>`;
  }

  function errorMarkup(action) {
    return `<div class="error-state"><h3>暂时无法获取内容</h3><p>请稍后重试，或检查服务是否已启动。</p><button type="button" class="secondary-button" data-retry="${esc(action)}">重新加载 ↻</button></div>`;
  }

  function renderProducts() {
    const category = state.categories.find((item) => item.id === state.category);
    $("catalog-title").textContent = category ? category.name : "全部产品";
    $("catalog-count").textContent = `${countText(state.total)} 款${state.query ? "匹配产品" : "已收录产品"}`;
    let resetButton = $("reset-category");
    if (state.category && !resetButton) {
      resetButton = document.createElement("button");
      resetButton.id = "reset-category"; resetButton.type = "button"; resetButton.className = "text-button"; resetButton.textContent = "全部产品 ×";
      resetButton.addEventListener("click", () => chooseCategory(""));
      $("catalog-title").parentElement.appendChild(resetButton);
    } else if (!state.category && resetButton) resetButton.remove();
    if (state.products.length) {
      $("product-grid").innerHTML = state.products.map(productCard).join("");
    } else if (category && !Number(category.product_count)) {
      $("product-grid").innerHTML = emptyMarkup("这类产品的参数正在补充", `已收录 ${countText(category.document_count)} 份${category.name}资料，可以先查看原始说明与使用指南。`, `<button type="button" class="primary-button" data-view-docs="${esc(category.id)}">查看${esc(category.name)}资料 ↗</button>`);
    } else {
      $("product-grid").innerHTML = emptyMarkup("没有找到匹配的型号", "试着缩短型号关键词，或者切换产品品类。", `<button type="button" class="secondary-button" data-clear-search>清除筛选</button>`);
    }
    $("load-more").hidden = state.products.length >= state.total;
    $("load-more").disabled = false;
    $("load-more").innerHTML = `查看更多产品 <span aria-hidden="true">↓</span>`;
  }

  async function loadCatalog(append = false) {
    const requestId = ++state.catalogRequest;
    const button = $("load-more");
    if (!append) {
      $("product-grid").innerHTML = `<div class="product-skeleton skeleton"></div><div class="product-skeleton skeleton"></div><div class="product-skeleton skeleton"></div>`;
      button.hidden = true;
    } else { button.disabled = true; button.textContent = "正在加载…"; }
    const params = new URLSearchParams({ category: state.category, q: state.query, limit: PAGE_SIZE, offset: append ? state.products.length : 0 });
    try {
      const data = await api(`/api/catalog?${params}`);
      if (requestId !== state.catalogRequest) return;
      const incoming = Array.isArray(data.products) ? data.products : [];
      state.products = append ? [...state.products, ...incoming] : incoming;
      state.total = Number(data.total) || 0;
      state.categories = Array.isArray(data.categories) ? data.categories : [];
      for (const product of incoming) state.cache.set(Number(product.id), product);
      renderCategories(); updateStats(data.stats); renderProducts();
    } catch {
      if (requestId !== state.catalogRequest) return;
      if (!state.categories.length) $("category-list").innerHTML = `<p class="category-error">品类信息暂未加载</p>`;
      if (append) { toast("加载遇到问题，请稍后再试。"); button.disabled = false; button.textContent = "重新加载更多 ↓"; }
      else { $("product-grid").innerHTML = errorMarkup("catalog"); $("catalog-count").textContent = ""; }
    }
  }

  function chooseCategory(category) {
    state.category = state.category === category && category ? "" : category;
    state.query = ""; $("catalog-query").value = "";
    renderCategories(); loadCatalog();
  }

  function documentCard(doc) {
    const url = sourceLink(doc);
    const fileType = typeof doc.file_type === "string" ? doc.file_type.trim().toLowerCase() : "";
    const isPdf = fileType ? fileType === "pdf" : /\/file(?:#|$)|\.pdf(?:[#?]|$)/i.test(url);
    const typeLabels = { manual: "产品资料", product: "产品资料", blog: "使用指南", faq: "常见问题", html: "网页资料", pdf: "产品资料" };
    // Some imported web articles carry the historical "manual" type. Label the real resource, not that stale tag.
    const originalUrl = safeLink(doc.source_url);
    const isBlog = originalUrl && /\/blog(?:\/|$)/i.test(new URL(originalUrl, location.origin).pathname);
    const kind = doc.doc_type === "faq" ? "常见问题" : isPdf ? "产品说明书" : isBlog ? "使用指南" : (typeLabels[doc.doc_type] || "产品资料");
    const content = `<span class="file-icon" aria-hidden="true">${isPdf ? "PDF" : "DOC"}</span><div class="document-info"><h3>${esc(doc.title || "产品资料")}</h3><p>${esc(doc.category_name || "综合资料")} <span aria-hidden="true">·</span> ${esc(kind)}${!url ? " · 原文暂不可用" : ""}</p></div><span class="document-open" aria-hidden="true">${url ? "↗" : "—"}</span>`;
    return url ? `<a class="document-card" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${content}<span class="sr-only">在新窗口打开原文</span></a>` : `<article class="document-card document-card-unavailable">${content}</article>`;
  }

  async function loadDocuments(append = false) {
    const requestId = ++state.documentRequest;
    const button = $("more-documents");
    if (!append) {
      $("document-grid").innerHTML = `<div class="document-skeleton skeleton"></div><div class="document-skeleton skeleton"></div><div class="document-skeleton skeleton"></div>`;
      button.hidden = true;
    } else { button.disabled = true; button.textContent = "正在加载…"; }
    const params = new URLSearchParams({ category: state.documentCategory, q: state.documentQuery, limit: PAGE_SIZE, offset: append ? state.documents.length : 0 });
    try {
      const data = await api(`/api/documents?${params}`);
      if (requestId !== state.documentRequest) return;
      const incoming = Array.isArray(data.documents) ? data.documents : [];
      state.documents = append ? [...state.documents, ...incoming] : incoming;
      state.documentTotal = Number(data.total) || 0;
      $("document-count").textContent = `共 ${countText(state.documentTotal)} 份${state.documentQuery ? "匹配资料" : "参考资料"}`;
      $("document-grid").innerHTML = state.documents.length ? state.documents.map(documentCard).join("") : emptyMarkup("暂时没有匹配资料", "换一个型号关键词，或选择其他产品品类。", `<button type="button" class="secondary-button" data-clear-docs>清除筛选</button>`);
      button.hidden = state.documents.length >= state.documentTotal;
      button.disabled = false; button.innerHTML = `查看更多资料 <span aria-hidden="true">↓</span>`;
    } catch {
      if (requestId !== state.documentRequest) return;
      if (append) { toast("资料加载遇到问题，请稍后再试。"); button.disabled = false; button.textContent = "重新加载更多 ↓"; }
      else { $("document-grid").innerHTML = errorMarkup("documents"); $("document-count").textContent = "资料暂未加载"; }
    }
  }

  function viewDocuments(category) {
    state.documentCategory = category; state.documentQuery = "";
    $("document-category").value = category; $("document-query").value = "";
    loadDocuments(); $("library").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function inlineMarkdown(text) {
    // Escape before applying a deliberately small Markdown subset. Links remain in the verified sources area.
    return esc(text).replace(/`([^`\n]+)`/g, "<code>$1</code>").replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  }

  function markdown(text) {
    const lines = String(text || "").replace(/\r\n?/g, "\n").split("\n");
    let html = "", listType = "", inCode = false, code = [];
    const closeList = () => { if (listType) { html += `</${listType}>`; listType = ""; } };
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (/^\s*```/.test(line)) {
        closeList();
        if (inCode) { html += `<pre><code>${esc(code.join("\n"))}</code></pre>`; code = []; }
        inCode = !inCode; continue;
      }
      if (inCode) { code.push(line); continue; }
      if (line.includes("|") && i + 1 < lines.length && /^\s*\|?\s*:?-{3,}/.test(lines[i + 1])) {
        closeList();
        const cells = (row) => {
          const value = row.trim(), parts = [];
          let cell = "", escaped = false;
          for (const char of value) {
            if (escaped) { cell += char === "|" || char === "\\" ? char : "\\" + char; escaped = false; }
            else if (char === "\\") escaped = true;
            else if (char === "|") { parts.push(cell); cell = ""; }
            else cell += char;
          }
          if (escaped) cell += "\\";
          parts.push(cell);
          if (value.startsWith("|")) parts.shift();
          if (parts[parts.length - 1] === "" && value.endsWith("|")) parts.pop();
          return parts.map((part) => inlineMarkdown(part.trim()));
        };
        html += `<div class="param-table-wrap"><table class="markdown-table"><thead><tr>${cells(line).map((cell) => `<th>${cell}</th>`).join("")}</tr></thead><tbody>`;
        i += 2;
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
          html += `<tr>${cells(lines[i]).map((cell) => `<td>${cell}</td>`).join("")}</tr>`; i++;
        }
        i--; html += "</tbody></table></div>"; continue;
      }
      const bullet = line.match(/^\s*(?:[-*•]|\d+[.、])\s+(.+)$/);
      if (bullet) {
        const nextType = /^\s*\d/.test(line) ? "ol" : "ul";
        if (listType !== nextType) { closeList(); html += `<${nextType}>`; listType = nextType; }
        html += `<li>${inlineMarkdown(bullet[1])}</li>`; continue;
      }
      closeList();
      if (/^\s*#{1,6}\s/.test(line)) html += `<h4>${inlineMarkdown(line.replace(/^\s*#{1,6}\s+/, ""))}</h4>`;
      else if (line.trim()) html += `<p>${inlineMarkdown(line)}</p>`;
    }
    closeList();
    if (inCode) html += `<pre><code>${esc(code.join("\n"))}</code></pre>`;
    return html;
  }

  function groupSources(sources) {
    const groups = new Map();
    sources.forEach((source, index) => {
      let key = "";
      const id = source.document_id;
      if (Number.isSafeInteger(id) && id > 0) key = `id:${id}`;
      else if (typeof id === "string" && id.trim()) {
        const trimmed = id.trim();
        if (/^[0-9]+$/.test(trimmed)) {
          if (Number.isSafeInteger(Number(trimmed)) && Number(trimmed) > 0) key = `id:${Number(trimmed)}`;
        } else key = `id:${trimmed}`;
      }
      if (!key) {
        const path = source.canonical_source_path || source.source_path;
        if (typeof path === "string" && path.trim()) {
          // Normalize redundant ./ segments only. Do not equate basenames,
          // case, backslashes or .. paths without filesystem evidence.
          const normalized = path.trim().split("/").filter(part => part !== ".").join("/");
          if (normalized) key = `path:${normalized}`;
        }
      }
      if (!key) {
        const link = sourceLink(source);
        if (link) {
          const url = new URL(link, window.location.origin);
          url.hash = "";
          key = `url:${url.href}`; // Query strings may identify different files.
        }
      }
      const identified = Boolean(key);
      if (!key) key = `unknown:${index}`;
      if (!groups.has(key)) groups.set(key, { identified, entries: [] });
      groups.get(key).entries.push({ source, index });
    });
    return [...groups.values()];
  }

  function renderSource(source, index) {
    const url = sourceLink(source);
    const page = source.page ? `第 ${source.page} 页` : (source.param_name || source.param_key ? "产品参数" : "网页资料");
    const snippet = source.text || source.excerpt || "";
    const label = [source.model, source.param_name || source.param_key].filter(Boolean).join(" · ") || "引用片段";
    return `<li class="source-reference" data-source-ref="${index + 1}"><div class="source-reference-title"><span class="source-number">[${index + 1}]</span><strong>${esc(label)}</strong></div><div class="source-page"><span>${esc(page)}</span>${url ? linkMarkup(url, "查看此处原文 ↗") : `<span>原文暂不可用</span>`}</div>${snippet ? `<p>${esc(snippet)}</p>` : ""}</li>`;
  }

  function renderSourceGroup(group, index) {
    const sources = group.entries.map(entry => entry.source);
    const title = sources.find(source => source.doc_title)?.doc_title || "原始资料";
    const models = [...new Set(sources.map(source => source.model).filter(Boolean))];
    const pages = [...new Set(sources.map(source => Number(source.page)).filter(page => Number.isInteger(page) && page > 0))].sort((a, b) => a - b);
    const page = pages.length ? `第 ${pages.join("、")} 页` : "未标页码";
    const url = sources.map(sourceLink).find(Boolean);
    return `<article class="source-card" data-source-group="${index + 1}"><div class="source-title"><span class="source-file-label">${group.identified ? "原始资料" : "来源待确认"}</span><strong>${esc(title)}</strong></div>${models.length ? `<p class="source-models">引用型号：${esc(models.join("、"))}</p>` : ""}<div class="source-page"><span>${esc(page)} · ${sources.length} 条引用</span>${url ? linkMarkup(url, "查看原文 ↗") : `<span>原文暂不可用</span>`}</div><details class="source-citations"><summary>查看 ${sources.length} 条引用及参数出处</summary><ol class="source-reference-list">${group.entries.map(entry => renderSource(entry.source, entry.index)).join("")}</ol></details></article>`;
  }

  function renderAnswer(answer, question) {
    const sources = Array.isArray(answer.sources) ? answer.sources : [];
    const groups = groupSources(sources);
    const documentCount = groups.filter(group => group.identified).length;
    const unknownCount = sources.length - groups.filter(group => group.identified).reduce((count, group) => count + group.entries.length, 0);
    const sourceHeading = [documentCount ? `${documentCount} 份原始资料` : "", `${sources.length} 条引用`, unknownCount ? `${unknownCount} 条来源待确认` : ""].filter(Boolean).join(" · ");
    const type = answer.refused ? "资料边界" : answer.intent === "param_query" || answer.intent === "compare" ? "产品参数" : "知识解答";
    $("answer-region").innerHTML = `<article class="answer-card"><div class="answer-header"><div><div class="answer-kicker"><span class="status-dot"></span>${esc(type)}</div><h3>${esc(question)}</h3></div><div class="answer-actions"><button type="button" class="small-button" data-copy-answer>复制答案</button><button type="button" class="small-button" data-close-answer aria-label="收起答案">收起</button></div></div><div class="answer-body">${answer.refused ? `<div class="answer-empty-note">现有资料还不足以确认这个问题。你可以尝试补充完整型号，或查看相关原文。</div>` : ""}${markdown(answer.text || "暂时没有可展示的答案，请换一种方式提问。")}</div>${sources.length ? `<div class="answer-sources"><h4>${esc(sourceHeading)}</h4><div class="source-grid">${groups.map(renderSourceGroup).join("")}</div></div>` : ""}</article>`;
  }

  async function askQuestion(question) {
    question = String(question || "").trim().slice(0, 500);
    if (!question || state.asking) return;
    state.asking = true; state.lastQuestion = question; state.lastAnswer = null;
    $("question").value = question; $("ask-submit").disabled = true;
    const region = $("answer-region"); region.hidden = false;
    region.innerHTML = `<div class="answer-card loading-answer" role="status"><div class="loading-orb" aria-hidden="true"></div><div><h3>正在查阅相关资料</h3><p>核对产品信息，并为你整理有出处的答案。</p></div><button type="button" class="text-button" data-cancel-ask>取消</button></div>`;
    region.scrollIntoView({ behavior: "smooth", block: "nearest" });
    const controller = new AbortController(); state.askController = controller;
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; controller.abort(); }, 90000);
    try {
      const data = await api("/api/ask", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question, top_k: 5 }), signal: controller.signal });
      state.lastAnswer = data;
      renderAnswer(data, question); saveHistory(question);
    } catch (error) {
      if (error.name === "AbortError" && !timedOut) {
        region.innerHTML = `<div class="answer-card loading-answer"><div><h3>已取消本次查询</h3><p>你可以调整问题后重新查找。</p></div><button type="button" class="text-button" data-close-answer>收起</button></div>`;
      } else {
        region.innerHTML = `<div class="answer-card"><div class="error-state"><h3>${timedOut ? "这次查询花的时间有些久" : "暂时没有连上问答服务"}</h3><p>${timedOut ? "可以缩短问题，或者稍后重新查询。" : "你的问题已保留，请稍后重试。"}</p><button type="button" class="primary-button" data-retry="ask">重新查询 ↻</button></div></div>`;
      }
    } finally {
      clearTimeout(timer); state.asking = false; state.askController = null; $("ask-submit").disabled = false;
    }
  }

  function loadHistory() {
    try {
      const parsed = JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]");
      state.history = Array.isArray(parsed) ? parsed.filter((entry) => entry && typeof entry.q === "string" && entry.q.length <= 500 && typeof entry.at === "number").slice(0, 20) : [];
    } catch { state.history = []; }
  }

  function saveHistory(question) {
    state.history = [{ q: question, at: Date.now() }, ...state.history.filter((entry) => entry.q !== question)].slice(0, 20);
    try { localStorage.setItem(HISTORY_KEY, JSON.stringify(state.history)); } catch { /* Private mode still keeps this session's history. */ }
  }

  function showDialog(title, content, history = false) {
    const dialog = $("detail-dialog");
    if (!dialog.open) state.dialogTrigger = document.activeElement;
    $("dialog-title").textContent = title; $("dialog-content").innerHTML = content;
    dialog.classList.toggle("history-dialog", history);
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0; document.body.classList.add("modal-open");
    $("dialog-close").focus({ preventScroll: true });
  }

  function closeDialog() { $("detail-dialog").close(); }

  function renderHistory() {
    ++state.dialogRequest;
    const formatDate = (value) => new Date(value).toLocaleString("zh-CN", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
    showDialog("最近提问", `<div class="history-intro"><span>仅保存在当前浏览器，最多保留 20 条。</span>${state.history.length ? `<button type="button" class="text-button" data-clear-history>清空记录</button>` : ""}</div>${state.history.length ? `<div class="history-list">${state.history.map((entry, i) => `<button class="history-item" type="button" data-history="${i}"><span><strong>${esc(entry.q)}</strong><time datetime="${new Date(entry.at).toISOString()}">${esc(formatDate(entry.at))}</time></span><span aria-hidden="true">↗</span></button>`).join("")}</div>` : emptyMarkup("还没有提问记录", "从一个产品型号或日常使用问题开始吧。")}`, true);
  }

  async function getProduct(id) {
    const product = await api(`/api/products/${Number(id)}`);
    state.cache.set(Number(product.id), product);
    return product;
  }

  function parameterSource(parameter) {
    const url = sourceLink(parameter);
    const title = parameter.doc_title || "原始说明书";
    const page = parameter.page ? `第 ${parameter.page} 页` : "原文资料";
    return `<div class="param-source">${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" title="${esc(title)}">${esc(page)} ↗<span class="sr-only">，${esc(title)}，在新窗口打开</span></a>` : `<span>${parameter.page ? `${esc(page)} · ` : ""}出处待补充</span>`}</div>`;
  }

  function productDetail(product) {
    const selected = state.selected.some((item) => item.id === product.id);
    const parameters = Array.isArray(product.parameters) ? product.parameters : [];
    return `<div class="detail-top"><div class="detail-art">${productArt(product.category_id)}</div><div><div class="product-category">${esc(product.category_name)}</div><h3>${esc(product.model)}</h3><p class="detail-meta">${parameters.length} 项已收录参数 · 产品图为品类示意</p><div class="detail-actions"><button type="button" class="primary-button" data-compare="${product.id}">${selected ? "移出对比" : "+ 加入对比"}</button><button type="button" class="secondary-button" data-ask-model="${esc(product.model)}">了解这款产品 ↗</button></div></div></div>${parameters.length ? `<div class="param-table-wrap"><table class="param-table"><thead><tr><th scope="col">产品参数</th><th scope="col">已收录信息</th><th scope="col">参考来源</th></tr></thead><tbody>${parameters.map((p) => `<tr><td>${esc(p.name || p.key)}</td><td><span class="param-value">${esc(valueText(p))}</span></td><td>${parameterSource(p)}</td></tr>`).join("")}</tbody></table></div>` : emptyMarkup("参数暂未收录", "可以在资料中心查看这款产品的原始资料。", `<button type="button" class="secondary-button" data-view-docs="${esc(product.category_id)}">查看产品资料 ↗</button>`)}<p class="detail-note">这里展示已收录的原始信息。未列出的参数，表示当前资料尚未收录，不能据此判断产品功能。</p>`;
  }

  async function openProduct(id) {
    const requestId = ++state.dialogRequest;
    showDialog("产品参数", `<div class="inline-spinner" role="status">正在读取产品资料…</div>`);
    try {
      const product = await getProduct(id);
      if (requestId !== state.dialogRequest || !$("detail-dialog").open) return;
      $("dialog-content").innerHTML = productDetail(product);
      $("dialog-content").dataset.productId = String(product.id);
    } catch {
      if (requestId === state.dialogRequest && $("detail-dialog").open) $("dialog-content").innerHTML = `<div class="error-state"><h3>暂时无法读取产品参数</h3><p>稍后再试，或者前往资料中心查阅原文。</p><button type="button" class="secondary-button" data-product="${Number(id)}">重新加载 ↻</button></div>`;
    }
  }

  function syncCompareButtons() {
    document.querySelectorAll(".compare-add[data-compare]").forEach((button) => {
      const product = state.cache.get(Number(button.dataset.compare));
      const selected = state.selected.some((item) => item.id === Number(button.dataset.compare));
      button.classList.toggle("is-selected", selected); button.setAttribute("aria-pressed", String(selected));
      button.setAttribute("aria-label", `${selected ? "从对比中移除" : "加入对比"} ${product ? product.model : "产品"}`);
      button.innerHTML = `<span aria-hidden="true">${selected ? "✓" : "+"}</span>${selected ? "已加入" : "对比"}`;
    });
    const dialogCompare = $("dialog-content").querySelector(".detail-actions [data-compare]");
    if (dialogCompare) dialogCompare.textContent = state.selected.some((p) => p.id === Number(dialogCompare.dataset.compare)) ? "移出对比" : "+ 加入对比";
  }

  function renderCompareTray() {
    $("compare-tray").hidden = !state.selected.length;
    document.body.classList.toggle("has-compare", Boolean(state.selected.length));
    $("compare-count").textContent = `${state.selected.length}/3`;
    $("compare-items").innerHTML = state.selected.map((product) => `<div class="compare-chip"><span title="${esc(product.model)}">${esc(product.model)}</span><button type="button" data-remove-compare="${product.id}" aria-label="移除 ${esc(product.model)}">×</button></div>`).join("");
    $("compare-open").disabled = state.selected.length < 2;
    syncCompareButtons();
  }

  async function toggleCompare(id) {
    id = Number(id);
    if (state.selected.some((item) => item.id === id)) {
      state.selected = state.selected.filter((item) => item.id !== id); renderCompareTray(); return;
    }
    if (state.selected.length >= 3) { toast("一次最多对比 3 款产品，请先移除一款。"); return; }
    let product = state.cache.get(id);
    try { if (!product) product = await getProduct(id); }
    catch { toast("暂时无法添加这款产品，请稍后再试。"); return; }
    // Check again after the request in case the user added another product meanwhile.
    if (state.selected.some((item) => item.id === id)) return;
    if (state.selected.length >= 3) { toast("一次最多对比 3 款产品。"); return; }
    if (state.selected.length && state.selected[0].category_id !== product.category_id) { toast("请选择同一品类的产品，参数更便于比较。"); return; }
    state.selected.push(product); renderCompareTray();
    if (state.selected.length === 1) toast("已加入对比，再选一款同品类产品即可比较。");
  }

  async function openComparison() {
    if (state.selected.length < 2) return;
    const requestId = ++state.dialogRequest;
    const selection = [...state.selected];
    showDialog("产品参数对比", `<div class="inline-spinner" role="status">正在核对所选产品参数…</div>`);
    try {
      const products = await Promise.all(selection.map((item) => getProduct(item.id)));
      if (requestId !== state.dialogRequest || !$("detail-dialog").open) return;
      const keys = new Map();
      for (const product of products) for (const p of product.parameters || []) if (!keys.has(p.key)) keys.set(p.key, p.name || p.key);
      $("dialog-content").innerHTML = `<p class="comparison-intro">${esc(products[0].category_name)} · ${products.length} 款产品。每项数值保留原始来源；「暂未收录」表示资料缺口。</p><div class="comparison-scroll" tabindex="0" role="region" aria-label="产品参数对比表，可横向滚动"><table class="param-table comparison-table"><thead><tr><th scope="col">产品参数</th>${products.map((p) => `<th scope="col">${productArt(p.category_id)}<span class="model-name">${esc(p.model)}</span></th>`).join("")}</tr></thead><tbody>${[...keys].map(([key, name]) => `<tr><td>${esc(name)}</td>${products.map((product) => { const p = (product.parameters || []).find((item) => item.key === key); return p ? `<td><span class="param-value">${esc(valueText(p))}</span>${parameterSource(p)}</td>` : `<td><span class="param-value is-missing">暂未收录</span></td>`; }).join("")}</tr>`).join("")}</tbody></table></div><p class="detail-note">重要参数请点击对应页码核对原文。不同型号的参数独立展示，不会用同系列的数据补齐。</p>`;
    } catch {
      if (requestId === state.dialogRequest && $("detail-dialog").open) $("dialog-content").innerHTML = `<div class="error-state"><h3>暂时无法完成对比</h3><p>所选型号已保留，请稍后重新读取。</p><button type="button" class="secondary-button" data-retry="compare">重新加载 ↻</button></div>`;
    }
  }

  function toast(message) {
    clearTimeout(toastTimer); $("toast").textContent = message; $("toast").hidden = false;
    toastTimer = setTimeout(() => { $("toast").hidden = true; }, 3600);
  }

  function uploadMessage(message = "") {
    $("upload-message").textContent = message;
    $("upload-message").hidden = !message;
  }

  function renderUploadSelection() {
    $("upload-selection").hidden = !uploads.files.length;
    $("upload-selection").innerHTML = uploads.files.map((file, index) => `<div class="upload-selection-row"><span title="${esc(file.name)}">${esc(file.name)}</span><span>${(file.size / (1024 * 1024)).toFixed(1)} MB</span><button type="button" class="upload-remove" data-remove-upload="${index}" aria-label="移除 ${esc(file.name)}" ${uploads.busy ? "disabled" : ""}>×</button></div>`).join("");
    $("upload-start").disabled = uploads.busy || !uploads.files.length;
    $("upload-start").innerHTML = uploads.busy ? "正在上传…" : `开始导入${uploads.files.length ? `（${uploads.files.length}）` : ""} <span aria-hidden="true">↑</span>`;
    $("upload-file-input").disabled = uploads.busy;
    $("upload-category").disabled = uploads.busy;
    $("upload-dropzone").setAttribute("aria-disabled", String(uploads.busy));
  }

  function selectUploadFiles(fileList) {
    if (uploads.busy) return;
    const files = Array.from(fileList || []);
    if (!files.length) return;
    if (files.length > 10) { uploadMessage("每批最多选择 10 个文件，请减少文件后重新选择。"); return; }
    const invalid = files.find((file) => !UPLOAD_EXTENSIONS.has(file.name.split(".").pop().toLowerCase()));
    if (invalid) { uploadMessage(`「${invalid.name}」的格式暂无法导入。请选择 PDF、DOCX、TXT、MD、HTML 或 CSV 文件。`); return; }
    const oversized = files.find((file) => file.size > UPLOAD_MAX_SIZE);
    if (oversized) { uploadMessage(`「${oversized.name}」超过 25 MB，请拆分或压缩后重新选择。`); return; }
    const empty = files.find((file) => !file.size);
    if (empty) { uploadMessage(`「${empty.name}」是空文件，请检查后重新选择。`); return; }
    uploads.files = files; uploadMessage(); renderUploadSelection();
  }

  function activeUploadJobs() {
    return uploads.jobs.filter((job) => job.status === "queued" || job.status === "processing");
  }

  function updateUploadSummary() {
    const active = activeUploadJobs().length;
    $("upload-nav-count").textContent = String(active); $("upload-nav-count").hidden = !active;
    $("upload-library-status").textContent = active ? `${active} 份资料正在整理 · 点击「导入资料」查看进度` : "PDF、DOCX、TXT、MD、HTML、CSV · 单个文件不超过 25 MB";
    $("upload-jobs-count").textContent = active ? `${active} 项进行中` : uploads.jobs.length ? `${uploads.jobs.length} 条记录` : "";
  }

  function uploadJobMarkup(job) {
    const status = ["queued", "processing", "completed", "failed"].includes(job.status) ? job.status : "queued";
    const labels = { queued: "等待中", processing: "整理中", completed: "已完成", failed: "未完成" };
    const progress = Math.max(0, Math.min(100, Number(job.progress) || 0));
    const stage = typeof job.stage_label === "string" && job.stage_label ? job.stage_label : (UPLOAD_STAGES[job.stage] || labels[status]);
    const result = job.result && typeof job.result === "object" ? job.result : {};
    const conflicts = Array.isArray(result.conflicts) ? result.conflicts.length : Number(result.conflicts) || 0;
    const warnings = Array.isArray(job.warnings) ? job.warnings.filter((item) => typeof item === "string" && item) : [];
    const documentUrl = safeLink(job.open_url) || (job.document_id ? safeLink(`/api/documents/${encodeURIComponent(job.document_id)}/file`) : "");
    return `<article class="upload-job"><div class="upload-job-top"><h4>${esc(job.filename || "导入文档")}</h4><span class="upload-job-status${status === "completed" ? " is-completed" : status === "failed" ? " is-failed" : ""}">${labels[status]}</span></div><div class="upload-job-subtitle"><span>${esc(stage)}</span>${status === "queued" || status === "processing" ? `<span>${Math.round(progress)}%</span>` : ""}</div>${status === "queued" || status === "processing" ? `<progress max="100" value="${progress}" aria-label="${esc(job.filename || "文档")}导入进度">${Math.round(progress)}%</progress>` : ""}${status === "completed" ? `<div class="upload-job-result">${Number.isFinite(Number(result.chunks)) ? `<span>整理 <strong>${countText(result.chunks)}</strong> 段内容</span>` : ""}${Number.isFinite(Number(result.products)) ? `<span>新增 <strong>${countText(result.products)}</strong> 款产品</span>` : ""}${Number.isFinite(Number(result.parameters)) ? `<span>新增 <strong>${countText(result.parameters)}</strong> 项参数</span>` : ""}</div>${conflicts ? `<p class="upload-job-note">${countText(conflicts)} 项参数与现有资料不同，已保留原值，可结合原文核对。</p>` : ""}${Number(result.parameters) === 0 ? `<p class="upload-job-note">本次未提取到可确认的产品参数。</p>` : ""}` : ""}${status === "failed" ? `<p class="upload-job-error">${esc(typeof job.error === "string" && job.error ? job.error : "本次导入未完成，请稍后重试。")}</p>` : ""}${warnings.length ? `<details><summary>${warnings.length} 条整理提示</summary><ul>${warnings.map((warning) => `<li>${esc(warning)}</li>`).join("")}</ul></details>` : ""}${status === "completed" && documentUrl || status === "failed" ? `<div class="upload-job-actions">${status === "completed" && documentUrl ? linkMarkup(documentUrl, "查看原文 ↗") : ""}${status === "failed" ? `<button type="button" class="small-button" data-retry-upload="${esc(job.id)}">重新导入 ↻</button>` : ""}</div>` : ""}</article>`;
  }

  function renderUploadJobs() {
    updateUploadSummary();
    const pending = uploads.pending.map((item) => `<article class="upload-job is-pending-upload"><div class="upload-job-top"><h4>${esc(item.file.name)}</h4><span class="upload-job-status${item.status === "failed" ? " is-failed" : ""}">${item.status === "uploading" ? "上传中" : item.status === "failed" ? "未上传" : "等待上传"}</span></div>${item.status === "failed" ? `<p class="upload-job-error">${esc(item.error || "文件尚未上传成功，请重试。")}</p><div class="upload-job-actions"><button type="button" class="small-button" data-retry-local-upload="${esc(item.id)}" ${uploads.busy ? "disabled" : ""}>重新上传 ↻</button></div>` : `<p class="upload-job-subtitle">${item.status === "uploading" ? "正在发送原始文件，完成后将自动开始整理。" : "同批文件将逐个发送。"}</p>`}</article>`).join("");
    const markup = pending + uploads.jobs.map(uploadJobMarkup).join("") || `<p class="upload-empty">还没有导入记录，选择一份产品资料开始吧。</p>`;
    if (markup !== uploads.rendered) { $("upload-jobs").innerHTML = markup; uploads.rendered = markup; }
  }

  function mergeUploadJobs(jobs, force = false) {
    let completed = false;
    const byId = new Map(uploads.jobs.map((job) => [String(job.id), job]));
    for (const job of jobs) {
      if (!job || !job.id) continue;
      const id = String(job.id), previous = uploads.statuses.get(id), existing = byId.get(id);
      if (!force && existing?.status === "completed" && job.status !== "completed") continue;
      if (!force && existing?.status === "processing" && job.status === "queued") continue;
      if (job.status === "completed" && previous && previous !== "completed") completed = true;
      uploads.statuses.set(id, job.status); byId.set(id, job);
    }
    const incomingIds = jobs.map((job) => String(job?.id));
    uploads.jobs = [...byId.values()].sort((a, b) => {
      const ai = incomingIds.indexOf(String(a.id)), bi = incomingIds.indexOf(String(b.id));
      return (ai < 0 ? 100000 : ai) - (bi < 0 ? 100000 : bi);
    });
    renderUploadJobs();
    if (completed) { loadCatalog(); loadDocuments(); toast("资料整理完成，产品与知识内容已更新。"); }
  }

  function scheduleUploadPoll() {
    clearTimeout(uploads.timer);
    if ($("upload-dialog").open || activeUploadJobs().length || uploads.busy) uploads.timer = setTimeout(refreshUploads, 2000);
  }

  async function refreshUploads() {
    if (uploads.requesting) return;
    uploads.requesting = true;
    const revision = uploads.revision;
    try {
      const data = await api("/api/uploads");
      if (revision !== uploads.revision) return;
      uploads.loaded = true;
      mergeUploadJobs(Array.isArray(data.jobs) ? data.jobs : []);
    } catch {
      if (!uploads.loaded && $("upload-dialog").open) {
        $("upload-jobs").innerHTML = `<p class="upload-empty">暂时无法读取导入记录。<button type="button" class="text-button" data-refresh-uploads>重新加载 ↻</button></p>`;
        uploads.rendered = "";
      }
    } finally { uploads.requesting = false; scheduleUploadPoll(); }
  }

  function openUploads() {
    const dialog = $("upload-dialog");
    if (!dialog.open) uploads.trigger = document.activeElement;
    $("main-nav").classList.remove("is-open"); $("menu-button").setAttribute("aria-expanded", "false"); $("menu-button").setAttribute("aria-label", "打开导航");
    renderUploadSelection();
    if (uploads.loaded) renderUploadJobs();
    if (!dialog.open) dialog.showModal();
    document.body.classList.add("modal-open"); $("upload-close").focus({ preventScroll: true });
    refreshUploads();
  }

  async function startUploadBatch(files = uploads.files, retryId = "") {
    if (uploads.busy || !files.length) return;
    const selected = [...files];
    const category = $("upload-category").value;
    uploads.busy = true; uploads.files = []; uploadMessage();
    if (retryId) uploads.pending = uploads.pending.filter((item) => item.id !== retryId);
    const batch = selected.map((file, index) => ({ id: `local-${Date.now()}-${index}`, file, status: "waiting", error: "" }));
    uploads.pending.push(...batch); renderUploadSelection(); renderUploadJobs();
    for (const item of batch) {
      item.status = "uploading"; renderUploadJobs();
      const form = new FormData(); form.append("file", item.file); form.append("category", category);
      try {
        const data = await api("/api/uploads", { method: "POST", body: form });
        if (!data.job || !data.job.id) throw new Error("missing_job");
        ++uploads.revision;
        uploads.pending = uploads.pending.filter((pending) => pending.id !== item.id);
        mergeUploadJobs([data.job], true);
        if (data.duplicate) uploadMessage(`「${item.file.name}」已有导入记录，已显示原任务。可查看进度，或重试未完成的任务。`);
        if (data.job.status === "completed") { loadCatalog(); loadDocuments(); }
        scheduleUploadPoll();
      } catch (error) {
        item.status = "failed"; item.error = error.userMessage || "文件尚未上传成功，请稍后重试。"; renderUploadJobs();
      }
    }
    uploads.busy = false; renderUploadSelection(); renderUploadJobs(); refreshUploads();
  }

  async function retryUpload(id, button) {
    button.disabled = true; button.textContent = "正在重试…";
    try {
      const data = await api(`/api/uploads/${encodeURIComponent(id)}/retry`, { method: "POST" });
      if (!data.job) throw new Error("missing_job");
      ++uploads.revision;
      mergeUploadJobs([data.job], true); uploadMessage(); scheduleUploadPoll();
    } catch (error) { uploadMessage(error.userMessage || "暂时无法重新导入，请稍后再试。"); }
    finally { if (button.isConnected) { button.disabled = false; button.textContent = "重新导入 ↻"; } }
  }

  function embeddingNumber(value) {
    if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) return null;
    return Math.max(0, Number(value));
  }

  function embeddingCount(value) {
    const number = embeddingNumber(value);
    return number === null ? "—" : number.toLocaleString("zh-CN");
  }

  function embeddingProfile(id) {
    return (embedding.data?.profiles || []).find((profile) => String(profile.id) === String(id));
  }

  function embeddingMessage(message = "", kind = "") {
    $("embedding-message").textContent = message;
    $("embedding-message").hidden = !message;
    $("embedding-message").className = `embedding-message${kind ? ` is-${kind}` : ""}`;
  }

  function setEmbeddingNote(id, value) {
    const text = Array.isArray(value) ? value.filter((item) => typeof item === "string").join("\n") : typeof value === "string" ? value : "";
    $(id).textContent = text; $(id).hidden = !text;
  }

  function renderEmbedding() {
    const data = embedding.data;
    if (!data) return;
    $("embedding-loading").hidden = true; $("embedding-body").hidden = false;
    const profiles = Array.isArray(data.profiles) ? data.profiles : [];
    const selected = embeddingProfile(data.selected_profile_id);
    const active = embeddingProfile(data.active_profile_id);
    const selectedId = selected ? String(selected.id) : "";
    if (!profiles.some((profile) => String(profile.id) === embedding.choice)) embedding.choice = selectedId || (profiles[0] ? String(profiles[0].id) : "");
    const optionMarkup = profiles.length ? profiles.map((profile) => `<option value="${esc(profile.id)}">${esc(profile.name)} · ${esc(profile.dimensions)} 维</option>`).join("") : `<option value="">暂无已配置模型</option>`;
    if ($("embedding-profile").innerHTML !== optionMarkup) $("embedding-profile").innerHTML = optionMarkup;
    $("embedding-profile").value = embedding.choice;
    $("embedding-selected-name").textContent = selected?.name || "尚未选择";
    $("embedding-active-name").textContent = active?.name || (data.active_profile_id ? "模型信息待更新" : "关键词检索");
    $("embedding-dimensions").textContent = selected ? `${selected.dimensions} 维` : "";
    const statusNames = { idle: "尚未准备", queued: "等待准备", building: "正在准备", paused: "已暂停", partial: "部分就绪", ready: "已就绪", failed: "未完成", error: "未完成" };
    const isBuilding = ["queued", "building"].includes(data.status);
    $("embedding-status").textContent = statusNames[data.status] || "等待准备";
    $("embedding-status").className = `embedding-status${["ready", "paused", "error"].includes(data.status) ? ` is-${data.status}` : ""}`;
    $("embedding-runtime-title").textContent = active ? "语义与关键词检索" : "关键词检索与参数查询";
    const runtimeNotes = {
      building: "正在为所选模型准备资料；期间关键词检索与参数查询照常可用。",
      queued: "正在等待开始准备；期间关键词检索与参数查询照常可用。",
      paused: active ? "准备已暂停；已覆盖部分可用于语义检索，其余继续关键词检索。" : "准备已暂停，成功进度已保留；当前可使用关键词检索与参数查询。",
      partial: "部分资料已准备语义检索，其余仍可按关键词查找；可手动继续准备。",
      ready: "已准备的资料可用于语义检索，产品参数仍按完整型号查询。",
      failed: "本次准备尚未完成。关键词检索与参数查询仍可使用。",
      error: "本次准备尚未完成。关键词检索与参数查询仍可使用。",
      idle: "切换模型后需手动准备对应资料；已有缓存可以复用。"
    };
    $("embedding-runtime-note").textContent = runtimeNotes[data.status] || runtimeNotes.idle;
    const usage = selected?.usage || {};
    $("embedding-used").textContent = embeddingCount(usage.used_tokens ?? usage.used);
    $("embedding-reserved").textContent = embeddingCount(usage.reserved_tokens ?? usage.reserved);
    $("embedding-remaining").textContent = embeddingCount(usage.remaining_tokens ?? usage.remaining);
    if (embedding.budgetProfileId !== selectedId) { embedding.budgetProfileId = selectedId; embedding.budgetDirty = false; }
    if (!embedding.budgetDirty) $("embedding-budget").value = usage.limit ?? selected?.token_budget ?? 1000000;
    const estimate = data.estimate || {};
    $("embedding-uncached").textContent = embeddingCount(estimate.uncached_texts ?? estimate.pending_unique_texts);
    $("embedding-cached").textContent = embeddingCount(estimate.cached_texts);
    $("embedding-estimated-tokens").textContent = embeddingCount(estimate.estimated_tokens);
    const coverage = data.coverage || {};
    const covered = embeddingNumber(coverage.embedded), total = embeddingNumber(coverage.total);
    const done = covered ?? embeddingNumber(data.progress?.done), all = total ?? embeddingNumber(data.progress?.total);
    $("embedding-coverage").textContent = done !== null && all !== null ? `已准备 ${embeddingCount(done)} / ${embeddingCount(all)} 段` : "准备进度待更新";
    $("embedding-progress").value = all && done !== null ? Math.min(100, (done / all) * 100) : 0;
    const remaining = embeddingNumber(usage.remaining_tokens ?? usage.remaining);
    const estimateTooLarge = estimate.within_budget === false || (embeddingNumber(estimate.estimated_tokens) !== null && remaining !== null && Number(estimate.estimated_tokens) > remaining);
    $("embedding-estimate-note").textContent = estimateTooLarge ? "当前预算可能无法覆盖全部资料，可分批准备。用量按保守方式估算，不等于云端官方计量。" : "准备前用量采用保守估算，不等于云端官方计量。缓存复用不会重复准备同一内容。";
    setEmbeddingNote("embedding-server-warning", data.warning);
    setEmbeddingNote("embedding-server-error", data.error);
    const locked = embedding.busy || embedding.stale;
    $("embedding-profile").disabled = locked || !profiles.length;
    $("embedding-select").disabled = locked || !embedding.choice || embedding.choice === selectedId;
    $("embedding-budget").disabled = locked || !selected;
    $("embedding-budget-save").disabled = locked || !selected;
    $("embedding-prepare").disabled = locked || !selected || isBuilding || remaining === null || remaining <= 0;
    $("embedding-pause").disabled = locked || !isBuilding;
    $("embedding-prepare").textContent = isBuilding ? "正在准备…" : ["paused", "partial", "failed", "error"].includes(data.status) ? "继续按预算准备" : "按预算准备";
    $("embedding-prepare-hint").textContent = embedding.stale ? "请先刷新最新状态" : !selected ? "先选择或添加一个模型" : remaining === null ? "请先刷新预算状态" : remaining <= 0 ? "预算已用尽；可调整上限，或继续使用基本查询" : isBuilding ? "可关闭窗口，准备会继续进行" : "点击准备后，将按本应用预算向云端整理资料";
    ["embedding-new-name", "embedding-new-dimensions", "embedding-new-budget", "embedding-add"].forEach((id) => { $(id).disabled = locked; });
    $("embedding-refresh").disabled = embedding.busy;
  }

  function scheduleEmbeddingPoll() {
    clearTimeout(embedding.timer);
    if ($("embedding-dialog").open || ["queued", "building"].includes(embedding.data?.status) || embedding.data?.building_profile_id) embedding.timer = setTimeout(refreshEmbedding, 2000);
  }

  async function refreshEmbedding() {
    if (embedding.requesting) { embedding.refreshAgain = true; return; }
    embedding.requesting = true;
    const revision = embedding.revision;
    try {
      const data = await api("/api/embedding");
      if (revision !== embedding.revision) { embedding.refreshAgain = true; return; }
      if (!data || !Array.isArray(data.profiles)) throw new Error("invalid_state");
      embedding.data = data; embedding.stale = false;
      if (embedding.fetchError) { embedding.fetchError = false; embeddingMessage(); }
      renderEmbedding();
    } catch (error) {
      embedding.stale = true; embedding.fetchError = true;
      $("embedding-loading").hidden = true;
      embeddingMessage(error.userMessage || "暂时无法读取模型与用量状态，请点击右上角刷新后重试。", "error");
      renderEmbedding();
    } finally {
      embedding.requesting = false;
      if (embedding.refreshAgain) { embedding.refreshAgain = false; clearTimeout(embedding.timer); embedding.timer = setTimeout(refreshEmbedding, 0); }
      else scheduleEmbeddingPoll();
    }
  }

  function openEmbedding() {
    const dialog = $("embedding-dialog");
    if (!dialog.open) embedding.trigger = document.activeElement;
    if (embedding.data) renderEmbedding();
    else { $("embedding-loading").hidden = false; embeddingMessage(); }
    if (!dialog.open) dialog.showModal();
    document.body.classList.add("modal-open"); $("embedding-close").focus({ preventScroll: true });
    refreshEmbedding();
  }

  async function embeddingAction(path, body, method = "POST", success = "") {
    if (embedding.busy) return false;
    embedding.busy = true; embeddingMessage(); renderEmbedding();
    try {
      const data = await api(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      ++embedding.revision;
      embedding.budgetDirty = false;
      if (data && Array.isArray(data.profiles)) {
        embedding.data = data; embedding.stale = false;
        if (path.endsWith("/select") || path.endsWith("/profiles")) embedding.choice = String(data.selected_profile_id || "");
      }
      if (success) embeddingMessage(success, "success");
      await refreshEmbedding();
      return true;
    } catch (error) {
      embeddingMessage(error.userMessage || "操作未完成，请稍后重试。基本查询仍可继续使用。", "error");
      return false;
    } finally { embedding.busy = false; renderEmbedding(); scheduleEmbeddingPoll(); }
  }

  function validEmbeddingInteger(value, minimum = 0) {
    const number = Number(value);
    return String(value).trim() !== "" && Number.isSafeInteger(number) && number >= minimum;
  }

  async function copyAnswer() {
    if (!state.lastAnswer) return;
    const text = `${state.lastQuestion}\n\n${state.lastAnswer.text || ""}\n\n${(state.lastAnswer.sources || []).map((source, index) => `${index + 1}. ${[source.doc_title || "原始资料", source.model, source.param_name || source.param_key].filter(Boolean).join(" · ")}${source.page ? ` · 第 ${source.page} 页` : ""}${sourceLink(source) ? `\n${new URL(sourceLink(source), location.origin).href}` : ""}`).join("\n")}`;
    try {
      await navigator.clipboard.writeText(text); toast("答案与参考来源已复制。");
    } catch {
      toast("浏览器暂未允许复制，请直接选中答案文字复制。");
    }
  }

  $("ask-form").addEventListener("submit", (event) => { event.preventDefault(); askQuestion($("question").value); });
  $("catalog-form").addEventListener("submit", (event) => { event.preventDefault(); state.query = $("catalog-query").value.trim(); loadCatalog(); });
  $("document-form").addEventListener("submit", (event) => { event.preventDefault(); state.documentQuery = $("document-query").value.trim(); loadDocuments(); });
  $("catalog-query").addEventListener("search", () => { if (!$("catalog-query").value) { state.query = ""; loadCatalog(); } });
  $("document-query").addEventListener("search", () => { if (!$("document-query").value) { state.documentQuery = ""; loadDocuments(); } });
  $("document-category").addEventListener("change", () => { state.documentCategory = $("document-category").value; loadDocuments(); });
  $("load-more").addEventListener("click", () => loadCatalog(true));
  $("more-documents").addEventListener("click", () => loadDocuments(true));
  $("history-button").addEventListener("click", renderHistory);
  $("dialog-close").addEventListener("click", closeDialog);
  $("detail-dialog").addEventListener("close", () => {
    ++state.dialogRequest; document.body.classList.toggle("modal-open", $("upload-dialog").open || $("embedding-dialog").open);
    delete $("dialog-content").dataset.productId;
    if (state.dialogTrigger && state.dialogTrigger.isConnected) state.dialogTrigger.focus({ preventScroll: true });
  });
  $("detail-dialog").addEventListener("click", (event) => {
    if (event.target === $("detail-dialog")) {
      const bounds = $("detail-dialog").getBoundingClientRect();
      if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) closeDialog();
    }
  });
  $("compare-clear").addEventListener("click", () => { state.selected = []; renderCompareTray(); });
  $("compare-open").addEventListener("click", openComparison);
  $("upload-file-input").addEventListener("change", () => { selectUploadFiles($("upload-file-input").files); $("upload-file-input").value = ""; });
  $("upload-start").addEventListener("click", () => startUploadBatch());
  $("upload-close").addEventListener("click", () => $("upload-dialog").close());
  $("upload-dialog").addEventListener("close", () => {
    document.body.classList.toggle("modal-open", $("detail-dialog").open || $("embedding-dialog").open); scheduleUploadPoll();
    if (uploads.trigger && uploads.trigger.isConnected) uploads.trigger.focus({ preventScroll: true });
  });
  $("upload-dialog").addEventListener("click", (event) => {
    if (event.target !== $("upload-dialog")) return;
    const bounds = $("upload-dialog").getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) $("upload-dialog").close();
  });
  $("upload-dropzone").addEventListener("keydown", (event) => { if ((event.key === "Enter" || event.key === " ") && !uploads.busy) { event.preventDefault(); $("upload-file-input").click(); } });
  ["dragenter", "dragover"].forEach((name) => $("upload-dropzone").addEventListener(name, (event) => { event.preventDefault(); if (!uploads.busy) $("upload-dropzone").classList.add("is-dragover"); }));
  ["dragleave", "drop"].forEach((name) => $("upload-dropzone").addEventListener(name, () => $("upload-dropzone").classList.remove("is-dragover")));
  $("upload-dropzone").addEventListener("drop", (event) => { event.preventDefault(); selectUploadFiles(event.dataTransfer?.files); });
  ["dragover", "drop"].forEach((name) => $("upload-dialog").addEventListener(name, (event) => event.preventDefault()));
  $("embedding-button").addEventListener("click", openEmbedding);
  $("embedding-refresh").addEventListener("click", refreshEmbedding);
  $("embedding-close").addEventListener("click", () => $("embedding-dialog").close());
  $("embedding-dialog").addEventListener("close", () => {
    document.body.classList.toggle("modal-open", $("detail-dialog").open || $("upload-dialog").open); scheduleEmbeddingPoll();
    if (embedding.trigger && embedding.trigger.isConnected) embedding.trigger.focus({ preventScroll: true });
  });
  $("embedding-dialog").addEventListener("click", (event) => {
    if (event.target !== $("embedding-dialog")) return;
    const bounds = $("embedding-dialog").getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) $("embedding-dialog").close();
  });
  $("embedding-profile").addEventListener("change", () => { embedding.choice = $("embedding-profile").value; renderEmbedding(); });
  $("embedding-select").addEventListener("click", () => {
    if (embedding.choice) embeddingAction("/api/embedding/select", { profile_id: embedding.choice }, "POST", "模型已切换。点击「按预算准备」可手动准备对应资料。");
  });
  $("embedding-prepare").addEventListener("click", () => embeddingAction("/api/embedding/prepare", {}, "POST", "已提交准备请求，将在本应用预算内逐批推进。"));
  $("embedding-pause").addEventListener("click", () => embeddingAction("/api/embedding/pause", {}, "POST", "已请求暂停；正在进行的批次结束后停止继续准备，缓存会保留。"));
  $("embedding-budget").addEventListener("input", () => { embedding.budgetDirty = true; });
  $("embedding-budget-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const id = embedding.data?.selected_profile_id, value = $("embedding-budget").value;
    if (!id || !validEmbeddingInteger(value)) { embeddingMessage("请填写大于或等于 0 的整数用量上限。", "error"); return; }
    embeddingAction(`/api/embedding/profiles/${encodeURIComponent(id)}/budget`, { token_budget: Number(value) }, "PUT", "用量上限已更新，历史记录保留。继续准备需要手动启动。");
  });
  $("embedding-add-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = $("embedding-new-name").value.trim(), dimensions = $("embedding-new-dimensions").value, budget = $("embedding-new-budget").value;
    if (!name || !validEmbeddingInteger(dimensions, 1) || Number(dimensions) > 8192 || !validEmbeddingInteger(budget)) { embeddingMessage("请填写模型名称、1 至 8192 的整数维度，以及大于或等于 0 的整数用量上限。", "error"); return; }
    const ok = await embeddingAction("/api/embedding/profiles", { name, dimensions: Number(dimensions), token_budget: Number(budget) }, "POST", "模型配置已保存。已有模型会复用原记录，云端准备需要手动启动。");
    if (ok) $("embedding-new-name").value = "";
  });
  $("menu-button").addEventListener("click", () => {
    const open = $("menu-button").getAttribute("aria-expanded") !== "true";
    $("menu-button").setAttribute("aria-expanded", String(open)); $("menu-button").setAttribute("aria-label", open ? "关闭导航" : "打开导航"); $("main-nav").classList.toggle("is-open", open);
  });
  $("main-nav").addEventListener("click", (event) => {
    if (event.target.closest("a")) { $("main-nav").classList.remove("is-open"); $("menu-button").setAttribute("aria-expanded", "false"); $("menu-button").setAttribute("aria-label", "打开导航"); }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && $("main-nav").classList.contains("is-open")) { $("main-nav").classList.remove("is-open"); $("menu-button").setAttribute("aria-expanded", "false"); $("menu-button").setAttribute("aria-label", "打开导航"); $("menu-button").focus(); }
  });

  document.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.hasAttribute("data-open-upload")) openUploads();
    else if (button.hasAttribute("data-remove-upload")) { if (!uploads.busy) { uploads.files.splice(Number(button.dataset.removeUpload), 1); renderUploadSelection(); } }
    else if (button.hasAttribute("data-retry-upload")) retryUpload(button.dataset.retryUpload, button);
    else if (button.hasAttribute("data-retry-local-upload")) { const pending = uploads.pending.find((item) => item.id === button.dataset.retryLocalUpload); if (pending) startUploadBatch([pending.file], pending.id); }
    else if (button.hasAttribute("data-refresh-uploads")) refreshUploads();
    else if (button.hasAttribute("data-question")) { $("question").value = button.dataset.question; askQuestion(button.dataset.question); }
    else if (button.hasAttribute("data-category")) chooseCategory(button.dataset.category);
    else if (button.hasAttribute("data-product")) openProduct(button.dataset.product);
    else if (button.hasAttribute("data-compare")) toggleCompare(button.dataset.compare);
    else if (button.hasAttribute("data-remove-compare")) { state.selected = state.selected.filter((item) => item.id !== Number(button.dataset.removeCompare)); renderCompareTray(); }
    else if (button.hasAttribute("data-view-docs")) { if ($("detail-dialog").open) closeDialog(); viewDocuments(button.dataset.viewDocs); }
    else if (button.hasAttribute("data-ask-model")) { state.dialogTrigger = $("question"); closeDialog(); $("question").value = `${button.dataset.askModel} 的`; $("question").scrollIntoView({ behavior: "smooth", block: "center" }); $("question").focus({ preventScroll: true }); }
    else if (button.hasAttribute("data-clear-search")) { state.query = ""; state.category = ""; $("catalog-query").value = ""; renderCategories(); loadCatalog(); }
    else if (button.hasAttribute("data-clear-docs")) { state.documentQuery = ""; state.documentCategory = ""; $("document-query").value = ""; $("document-category").value = ""; loadDocuments(); }
    else if (button.hasAttribute("data-cancel-ask")) state.askController?.abort();
    else if (button.hasAttribute("data-copy-answer")) copyAnswer();
    else if (button.hasAttribute("data-close-answer")) { $("answer-region").hidden = true; $("question").focus({ preventScroll: true }); }
    else if (button.hasAttribute("data-history")) { const entry = state.history[Number(button.dataset.history)]; if (entry) { closeDialog(); askQuestion(entry.q); } }
    else if (button.hasAttribute("data-clear-history")) { state.history = []; try { localStorage.removeItem(HISTORY_KEY); } catch { /* Session history is already clear. */ } renderHistory(); }
    else if (button.hasAttribute("data-retry")) {
      if (button.dataset.retry === "catalog") loadCatalog();
      else if (button.dataset.retry === "documents") loadDocuments();
      else if (button.dataset.retry === "ask") askQuestion(state.lastQuestion);
      else if (button.dataset.retry === "compare") openComparison();
    }
  });

  if ("IntersectionObserver" in window) {
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) if (entry.isIntersecting) document.querySelectorAll(".nav-link").forEach((link) => link.classList.toggle("is-active", link.getAttribute("href") === `#${entry.target.id}`));
    }, { rootMargin: "-15% 0px -65% 0px", threshold: 0 });
    ["home", "explore", "library"].forEach((id) => observer.observe($(id)));
  }

  loadHistory();
  loadCatalog();
  loadDocuments();
  refreshUploads();
  refreshEmbedding();
  api("/api/health").then((health) => {
    if (!health.ok) { $("service-notice").textContent = "部分内容暂时无法查询，你仍可以浏览已加载的资料。请稍后再试。"; $("service-notice").hidden = false; }
  }).catch(() => { $("service-notice").textContent = "暂时无法连接知识库服务，请稍后重新加载页面。"; $("service-notice").hidden = false; });
})();
