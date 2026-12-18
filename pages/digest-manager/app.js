(function () {
  "use strict";

  const bridge = window.AstrBotPluginPage;
  const $ = (id) => document.getElementById(id);
  const STATUS_LABELS = { sent: "已发送", pending: "待发送", failed: "失败" };
  const KIND_LABELS = {
    at_all: "@全体成员",
    notice: "群公告",
    file: "群文件",
    important: "重要",
    other: "其他",
  };
  const state = {
    page: 1,
    pageSize: 20,
    total: 0,
    pages: 0,
    selectedId: null,
    selectedDigest: null,
    selectedItemIndex: null,
  };

  function h(tag, props, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key.startsWith("on") && typeof value === "function") {
        node.addEventListener(key.slice(2).toLowerCase(), value);
      } else if (value === true) node.setAttribute(key, "");
      else node.setAttribute(key, String(value));
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function showGlobalError(message) {
    const box = $("globalNotice");
    if (!message) {
      box.classList.add("hidden");
      box.textContent = "";
      return;
    }
    box.textContent = message;
    box.classList.remove("hidden");
  }

  function errorMessage(error) {
    return (error && (error.message || error.msg)) || "请求失败";
  }

  function unwrap(response) {
    if (response && response.status === "ok" && Object.prototype.hasOwnProperty.call(response, "data")) {
      return response.data;
    }
    if (response && response.status === "error") {
      throw new Error(response.message || "请求失败");
    }
    return response;
  }

  async function apiGet(endpoint, params) {
    if (!bridge || typeof bridge.apiGet !== "function") {
      throw new Error("AstrBot 页面桥接不可用，请从 AstrBot 仪表盘的插件页面打开");
    }
    try {
      return unwrap(await bridge.apiGet(endpoint, params || {}));
    } catch (error) {
      throw new Error(errorMessage(error));
    }
  }

  function statusBadge(status) {
    const label = STATUS_LABELS[status] || status || "未知";
    return h("span", { class: `badge ${status || "unknown"}`, text: label });
  }

  function renderOverview(info) {
    const box = $("overview");
    box.replaceChildren();
    const cards = [
      ["摘要记录", info.digest_count, `待发送 ${info.status_counts.pending || 0} · 失败 ${info.status_counts.failed || 0}`],
      ["可浏览条目", info.digest_item_count, `${info.digest_part_count} 个发送分段`],
      ["已保存原文", info.original_count, info.originals_enabled ? `保留 ${info.original_retention_days} 天` : "原文库未启用"],
      ["主库 schema", `v${info.main_schema_version}`, `摘要保留 ${info.retention_days} 天`],
      ["原文库 schema", info.originals_enabled ? `v${info.originals_schema_version}` : "未启用", info.originals_enabled ? "original_docs" : ""],
      ["插件版本", info.plugin_version, "只读数据管理"],
    ];
    for (const [label, value, sub] of cards) {
      box.append(
        h("div", { class: "stat" },
          h("div", { class: "label", text: label }),
          h("div", { class: "value", text: value }),
          h("div", { class: "sub", text: sub }),
        ),
      );
    }
    $("storagePath").textContent = info.storage_dir ? `数据目录：${info.storage_dir}` : "";
    const notice = $("storageNotice");
    if (info.storage_error) {
      notice.textContent = `存储目录状态异常：${info.storage_error}`;
      notice.classList.remove("hidden");
    } else {
      notice.classList.add("hidden");
    }
  }

  async function loadOverview() {
    const info = await apiGet("page/overview");
    renderOverview(info);
    return info;
  }

  function currentFilters() {
    return {
      date_from: $("dateFrom").value || "",
      date_to: $("dateTo").value || "",
      status: $("statusFilter").value || "",
      keyword: $("keyword").value.trim(),
    };
  }

  function renderDigestList(data) {
    const box = $("digestList");
    box.replaceChildren();
    state.total = data.total;
    state.pages = data.pages;
    state.page = data.page;
    if (!data.items.length) {
      box.append(h("div", { class: "empty", text: "没有符合条件的摘要。" }));
    }
    for (const item of data.items) {
      const card = h("div", {
        class: `digest-item${state.selectedId === item.id ? " active" : ""}`,
        role: "button",
        tabindex: "0",
        onClick: () => selectDigest(item.id),
        onKeydown: (event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            selectDigest(item.id);
          }
        },
      });
      card.append(
        h("div", { class: "row1" },
          h("span", { class: "id", text: `摘要 #${item.id}` }),
          statusBadge(item.status),
        ),
        h("div", { class: "time", text: `${item.window_start_text} ~ ${item.window_end_text}` }),
        h("div", { class: "preview", text: item.overview || "（无概览）" }),
        h("div", { class: "muted", text: `${item.item_count} 条 · 原文 ${item.original_count} 条${item.sent_at_text ? ` · 发送于 ${item.sent_at_text}` : ""}` }),
      );
      box.append(card);
    }
    $("listSummary").textContent = data.total ? `共 ${data.total} 条` : "0 条";
    $("pageInfo").textContent = data.pages ? `第 ${data.page} / ${data.pages} 页` : "共 0 页";
    $("prevPage").disabled = data.page <= 1;
    $("nextPage").disabled = !data.pages || data.page >= data.pages;
  }

  async function loadDigests() {
    showGlobalError("");
    $("digestList").replaceChildren(h("div", { class: "loading", text: "正在读取摘要…" }));
    const filters = currentFilters();
    try {
      const data = await apiGet("page/digests", {
        ...filters,
        page: state.page,
        page_size: state.pageSize,
      });
      renderDigestList(data);
      if (state.selectedId && !data.items.some((item) => item.id === state.selectedId)) {
        clearDetail();
      }
    } catch (error) {
      $("digestList").replaceChildren(h("div", { class: "empty", text: `读取失败：${error.message}` }));
      $("listSummary").textContent = "";
      $("pageInfo").textContent = "";
      $("prevPage").disabled = true;
      $("nextPage").disabled = true;
      showGlobalError(`读取摘要列表失败：${error.message}`);
    }
  }

  function clearDetail() {
    state.selectedId = null;
    state.selectedDigest = null;
    state.selectedItemIndex = null;
    $("detailEmpty").classList.remove("hidden");
    $("detailEmpty").textContent = "从左侧选择一条摘要查看内容。";
    $("detailBody").classList.add("hidden");
    $("originalsPanel").classList.add("hidden");
    for (const node of document.querySelectorAll(".digest-item.active")) node.classList.remove("active");
  }

  async function selectDigest(digestId) {
    showGlobalError("");
    state.selectedId = digestId;
    state.selectedItemIndex = null;
    for (const node of document.querySelectorAll(".digest-item")) node.classList.remove("active");
    for (const item of document.querySelectorAll(".item-card")) item.classList.remove("active");
    $("originalsPanel").classList.add("hidden");
    $("detailEmpty").classList.remove("hidden");
    $("detailEmpty").textContent = "正在读取摘要详情…";
    $("detailBody").classList.add("hidden");
    try {
      const data = await apiGet(`page/digests/${digestId}`);
      state.selectedDigest = data;
      renderDetail(data);
    } catch (error) {
      $("detailEmpty").textContent = `读取摘要详情失败：${error.message}`;
      showGlobalError(`读取摘要详情失败：${error.message}`);
    }
  }

  function renderDetail(data) {
    const digest = data.digest;
    $("detailEmpty").classList.add("hidden");
    $("detailBody").classList.remove("hidden");
    $("detailTitle").textContent = `摘要 #${digest.id}`;
    $("detailMeta").textContent =
      `时段：${digest.window_start_text} ~ ${digest.window_end_text} · 创建于 ${digest.created_at_text}` +
      (digest.sent_at_text ? ` · 发送于 ${digest.sent_at_text}` : "");
    const badge = $("detailStatus");
    badge.className = `badge ${digest.status || "unknown"}`;
    badge.textContent = STATUS_LABELS[digest.status] || digest.status || "未知";
    $("detailOverview").textContent = digest.overview || "（无概览）";
    $("renderedText").textContent = digest.rendered_text || "";
    const note = $("detailNote");
    if (data.items_note) {
      note.textContent = data.items_note;
      note.classList.remove("hidden");
    } else {
      note.classList.add("hidden");
    }
    const list = $("itemList");
    list.replaceChildren();
    if (!data.items.length) {
      list.append(h("div", { class: "empty", text: data.items_note || "该摘要没有保留条目。" }));
    }
    for (const item of data.items) {
      const card = h("div", { class: "item-card", "data-item-index": item.index });
      const kicker = [
        KIND_LABELS[item.kind] || item.kind || "其他",
        item.group || "",
        item.start_time || item.time || "",
        item.location || "",
      ].filter(Boolean).join(" · ");
      const sourceIds = Array.isArray(item.source_ids) ? item.source_ids : [];
      const actionButton = h("button", {
        class: "btn secondary small",
        type: "button",
        text: "查看原文",
        onClick: () => loadOriginals(item.index),
      });
      card.append(
        h("div", { class: "item-top" },
          h("div", { class: "item-title", text: `${item.index}. ${item.title || "未命名条目"}` }),
          actionButton,
        ),
        h("div", { class: "item-kicker", text: kicker }),
        h("p", { class: "item-summary", text: item.summary || "" }),
        h("div", { class: "item-actions" },
          h("span", {
            class: `badge ${item.has_originals ? "sent" : "unknown"}`,
            text: item.has_originals ? `已存原文 ${item.original_count} 条` : "未保存原文",
          }),
          h("span", { class: "source-ids", text: sourceIds.length ? `来源：${sourceIds.join("、")}` : "无可关联来源" }),
        ),
      );
      list.append(card);
    }
    $("originalsPanel").classList.add("hidden");
  }

  async function loadOriginals(itemIndex) {
    if (!state.selectedId) return;
    showGlobalError("");
    state.selectedItemIndex = itemIndex;
    for (const node of document.querySelectorAll(".item-card")) {
      node.classList.toggle("active", Number(node.getAttribute("data-item-index")) === itemIndex);
    }
    const panel = $("originalsPanel");
    const body = $("originalsBody");
    panel.classList.remove("hidden");
    $("originalsTitle").textContent = `第 ${itemIndex} 条原文`;
    body.replaceChildren(h("div", { class: "loading", text: "正在读取原文…" }));
    try {
      const data = await apiGet(`page/digests/${state.selectedId}/items/${itemIndex}/originals`);
      renderOriginals(data);
    } catch (error) {
      body.replaceChildren(h("div", { class: "empty", text: `读取原文失败：${error.message}` }));
      showGlobalError(`读取原文失败：${error.message}`);
    }
  }

  function formatDocMeta(doc) {
    const lines = [];
    lines.push(`来源：${doc.source_id || "未知"}` + (doc.source_type ? ` · 类型 ${doc.source_type}` : ""));
    lines.push(`群：${doc.group_name || ""}${doc.group_id ? ` (${doc.group_id})` : ""}`);
    lines.push(`发送者：${doc.sender_name || ""}${doc.sender_id ? ` (${doc.sender_id})` : ""}`);
    lines.push(`事件时间：${doc.event_time_text || "未知"}`);
    lines.push(`保存时间：${doc.captured_at_text || "未知"} · 到期：${doc.expires_at_text || "未知"}`);
    return lines.join("\n");
  }

  function renderOriginals(data) {
    const body = $("originalsBody");
    body.replaceChildren();
    $("originalsTitle").textContent = `第 ${data.item_index} 条原文：${data.title || ""}`;
    if (data.missing || !data.originals.length) {
      body.append(h("div", { class: "empty", text: data.message || "未保存原文" }));
      return;
    }
    for (const doc of data.originals) {
      const card = h("div", { class: "original-card" });
      if (doc.expired) {
        card.append(h("div", { class: "original-expired", text: "原文已过期，以下内容仅为库内仍留存的数据。" }));
      }
      card.append(
        h("div", { class: "original-meta", text: formatDocMeta(doc) }),
        h("pre", { class: "original-content", text: doc.content_text || "（原文内容为空）" }),
      );
      const meta = doc.meta && typeof doc.meta === "object" ? doc.meta : {};
      if (Object.keys(meta).length) {
        card.append(
          h("details", { class: "rendered-box", style: "margin:8px 0 0" },
            h("summary", { text: "查看元数据" }),
            h("pre", { text: JSON.stringify(meta, null, 2) }),
          ),
        );
      }
      body.append(card);
    }
  }

  function localStamp() {
    const d = new Date();
    const pad = (v) => String(v).padStart(2, "0");
    return `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
  }

  async function exportArchive(scope, button) {
    if (!bridge || typeof bridge.download !== "function") {
      showGlobalError("当前 AstrBot 页面桥接不支持下载，请确认 AstrBot 版本或查看插件日志。");
      return;
    }
    const previous = button.textContent;
    button.disabled = true;
    button.textContent = "正在生成…";
    showGlobalError("");
    try {
      await bridge.download(
        "page/export",
        { scope },
        `qq_digest_${scope}_${localStamp()}.zip`,
      );
    } catch (error) {
      showGlobalError(`导出失败：${errorMessage(error)}`);
    } finally {
      button.disabled = false;
      button.textContent = previous;
    }
  }

  async function boot() {
    if (!bridge) {
      $("detailEmpty").textContent = "AstrBot 页面桥接不可用，请从 AstrBot 仪表盘的插件页面打开本页面。";
      showGlobalError("AstrBot 页面桥接不可用。");
      return;
    }
    try {
      if (typeof bridge.ready === "function") await bridge.ready();
    } catch (error) {
      showGlobalError(`页面桥接初始化失败：${errorMessage(error)}`);
    }

    $("refreshBtn").addEventListener("click", async () => {
      try {
        await loadOverview();
      } catch (error) {
        showGlobalError(`读取数据概览失败：${error.message}`);
      }
      await loadDigests();
      if (state.selectedId) await selectDigest(state.selectedId);
    });
    $("searchBtn").addEventListener("click", () => {
      state.page = 1;
      loadDigests();
    });
    $("clearBtn").addEventListener("click", () => {
      $("dateFrom").value = "";
      $("dateTo").value = "";
      $("statusFilter").value = "";
      $("keyword").value = "";
      state.page = 1;
      loadDigests();
    });
    $("keyword").addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        state.page = 1;
        loadDigests();
      }
    });
    $("prevPage").addEventListener("click", () => {
      if (state.page > 1) {
        state.page -= 1;
        loadDigests();
      }
    });
    $("nextPage").addEventListener("click", () => {
      if (state.page < state.pages) {
        state.page += 1;
        loadDigests();
      }
    });
    $("closeOriginals").addEventListener("click", () => {
      state.selectedItemIndex = null;
      $("originalsPanel").classList.add("hidden");
      for (const node of document.querySelectorAll(".item-card")) node.classList.remove("active");
    });
    $("exportDigestsBtn").addEventListener("click", (event) => exportArchive("digests", event.currentTarget));
    $("exportFullBtn").addEventListener("click", (event) => exportArchive("full", event.currentTarget));

    try {
      await loadOverview();
    } catch (error) {
      showGlobalError(`读取数据概览失败：${error.message}`);
    }
    await loadDigests();
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
