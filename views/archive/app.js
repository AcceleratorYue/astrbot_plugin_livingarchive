(() => {
  const getBridge = () => window.AstrBotPluginView || window.AstrBotPluginPage;
  const AUDIT_LIMIT = 50;
  const state = { offset: 0, limit: 30, total: 0, items: [], sessions: [], stats: null, auditOffset: 0, auditItems: [], auditTotal: 0 };

  const $ = (id) => document.getElementById(id);
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;",
  }[ch]));

  function unwrap(response) {
    if (response && response.status === "ok" && Object.prototype.hasOwnProperty.call(response, "data")) {
      return response.data;
    }
    if (response && response.status === "error") {
      throw new Error(response.message || "请求失败");
    }
    return response || {};
  }

  async function apiGet(path, params = {}) {
    const bridge = getBridge();
    if (!bridge) throw new Error("插件页面 Bridge 不可用");
    return unwrap(await bridge.apiGet("page/" + path, params));
  }

  async function apiPost(path, body = {}) {
    const bridge = getBridge();
    if (!bridge) throw new Error("插件页面 Bridge 不可用");
    return unwrap(await bridge.apiPost("page/" + path, body));
  }

  function setStatus(text, isError = false) {
    const el = $("status");
    el.textContent = text || "";
    el.classList.toggle("error", isError);
  }

  function toast(text) {
    const el = document.createElement("div");
    el.className = "toast";
    el.textContent = text;
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  function bytes(n) {
    const value = Number(n || 0);
    if (value > 1024 * 1024 * 1024) return (value / 1024 / 1024 / 1024).toFixed(1) + " GB";
    if (value > 1024 * 1024) return (value / 1024 / 1024).toFixed(1) + " MB";
    if (value > 1024) return (value / 1024).toFixed(1) + " KB";
    return value + " B";
  }

  function timeText(ts) {
    if (!ts) return "未备份";
    const d = new Date(Number(ts) * 1000);
    return d.toLocaleString();
  }

  function renderStats() {
    const s = state.stats || {};
    const m = s.maintenance || {};
    const cards = [
      ["消息", s.messages ?? "—", "原文条数"],
      ["会话", s.sessions ?? "—", "已归档会话"],
      ["窗口", s.windows ?? "—", `${s.windows_done ?? 0} 已 embedding / ${s.windows_pending ?? 0} 待处理`],
      ["数据库", bytes(s.db_bytes), "archive.db"],
      ["作用域", s.scope_mode || "—", `黑名单 ${s.blacklist_count ?? 0} / 隔离 ${s.isolated_count ?? 0}`],
      ["保留", m.retention_days ? `${m.retention_days} 天` : "永久", `备份保留 ${m.backup_keep_days ?? 0} 天`],
      ["最近备份", m.last_backup_at ? timeText(m.last_backup_at) : "未备份", m.backup_enabled ? "自动备份开启" : "自动备份关闭"],
      ["Embedding", s.embedding_model || "未就绪", `${s.embedding_dim ? "dim=" + s.embedding_dim : "—"} · ${s.embedding_mode || "window"}`],
    ];
    $("stats").innerHTML = cards.map(([k, v, h]) => `
      <div class="stat"><div class="k">${esc(k)}</div><div class="v">${esc(v)}</div><div class="h">${esc(h)}</div></div>
    `).join("");
  }

  async function loadStats() {
    state.stats = await apiGet("stats");
    renderStats();
    const backups = state.stats?.maintenance?.backups || [];
    const select = $("s-restore");
    const previous = select.value;
    select.innerHTML = '<option value="">选择备份…</option>' + backups
      .map((item) => `<option value="${esc(item.name)}">${esc(item.name)} · ${bytes(item.size_bytes)}</option>`)
      .join("");
    if (backups.some((item) => item.name === previous)) select.value = previous;
    const hint = $("official-hint");
    if (hint) {
      const enabled = Boolean(state.stats?.official_history_enabled);
      hint.hidden = !enabled;
      hint.textContent = enabled
        ? `检测到 AstrBot 内置 get_group_message_history 已开启（上限 ${state.stats.official_history_max_cnt || 500} 条），与 Archive 的 range/stats 工具重叠；建议在 AstrBot 配置中关闭 group_message_history_enable。`
        : "";
    }
  }

  async function loadSettings() {
    const data = await apiGet("settings");
    $("s-retention").value = data.retention_days ?? 0;
    $("s-backup-keep").value = data.backup_keep_days ?? 7;
    $("s-maintenance-hour").value = data.maintenance_hour ?? 4;
    $("s-audit-keep").value = data.audit_keep_days ?? 30;
    $("s-max-messages").value = data.max_messages ?? 0;
    $("s-max-db-mb").value = data.max_db_mb ?? 0;
    $("s-auto-compact").checked = data.auto_compact !== false;
    $("s-backup-enabled").checked = Boolean(data.backup_enabled);
  }

  async function loadAudit(reset = false) {
    if (reset) state.auditOffset = 0;
    $("audit-status").textContent = "加载中…";
    try {
      const data = await apiGet("audit", {
        limit: AUDIT_LIMIT,
        offset: state.auditOffset,
        viewer: $("a-viewer").value.trim(),
        session: $("a-session").value.trim(),
        error_only: $("a-error").checked ? "1" : "",
      });
      const items = data.items || [];
      state.auditItems = items;
      state.auditTotal = Number(data.total || 0);
      $("audit-rows").innerHTML = items.length
        ? items.map((item) => `
          <tr>
            <td>${esc(item.time)}</td>
            <td>${esc(item.viewer_identity)}</td>
            <td>${esc(item.current_session)}</td>
            <td>${esc(item.scope_mode)}</td>
            <td>${item.cross_session ? "是" : "否"}</td>
            <td>${item.result_count}</td>
            <td>${item.latency_ms} ms</td>
            <td>${esc(item.error)}</td>
          </tr>`).join("")
        : `<tr><td colspan="8" class="status">暂无工具调用审计。</td></tr>`;
      const start = state.auditTotal ? state.auditOffset + 1 : 0;
      const end = state.auditOffset + items.length;
      const auditPage = Math.floor(state.auditOffset / AUDIT_LIMIT) + 1;
      const auditTotalPages = Math.max(1, Math.ceil(state.auditTotal / AUDIT_LIMIT));
      $("audit-status").textContent = `共 ${state.auditTotal} 条，当前 ${start}-${end}`;
      const auditPageInfo = $("audit-page-info");
      if (auditPageInfo) auditPageInfo.textContent = `${auditPage} / ${auditTotalPages}`;
      $("btn-audit-prev").disabled = state.auditOffset <= 0;
      $("btn-audit-next").disabled = end >= state.auditTotal;
      const auditJumpInput = $("audit-page-jump");
      if (auditJumpInput) {
        auditJumpInput.max = String(auditTotalPages);
        auditJumpInput.value = String(auditPage);
        auditJumpInput.disabled = auditTotalPages <= 1;
      }
      const auditJumpBtn = $("btn-audit-jump");
      if (auditJumpBtn) auditJumpBtn.disabled = auditTotalPages <= 1;
    } catch (error) {
      $("audit-status").textContent = "加载失败：" + error.message;
    }
  }

  function jumpToAuditPage() {
    const totalPages = Math.max(1, Math.ceil(state.auditTotal / AUDIT_LIMIT));
    const raw = $("audit-page-jump").value.trim();
    const parsed = Number.parseInt(raw, 10);
    if (!Number.isFinite(parsed) || parsed < 1) {
      $("audit-status").textContent = `请输入 1 到 ${totalPages} 之间的页码。`;
      return;
    }
    const targetPage = Math.min(totalPages, Math.max(1, parsed));
    $("audit-page-jump").value = String(targetPage);
    state.auditOffset = (targetPage - 1) * AUDIT_LIMIT;
    loadAudit();
  }

  function exportAuditCsv() {
    const header = ["time", "viewer_identity", "current_session", "scope_mode", "cross_session", "result_count", "latency_ms", "error"];
    const rows = state.auditItems.map((item) => header.map((key) => `"${String(item[key] ?? "").replace(/"/g, '""')}"`).join(","));
    const blob = new Blob(["\ufeff" + [header.join(","), ...rows].join("\n")], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "livingarchive_audit.csv";
    link.click();
    URL.revokeObjectURL(url);
  }

  async function saveSettings() {
    $("btn-save-settings").disabled = true;
    $("settings-status").textContent = "保存中…";
    try {
      await apiPost("settings/update", {
        retention_days: Number($("s-retention").value || 0),
        backup_keep_days: Number($("s-backup-keep").value || 7),
        maintenance_hour: Number($("s-maintenance-hour").value || 4),
        audit_keep_days: Number($("s-audit-keep").value || 30),
        max_messages: Number($("s-max-messages").value || 0),
        max_db_mb: Number($("s-max-db-mb").value || 0),
        auto_compact: $("s-auto-compact").checked,
        backup_enabled: $("s-backup-enabled").checked,
      });
      $("settings-status").textContent = "已保存。";
      await loadStats();
    } catch (error) {
      $("settings-status").textContent = "保存失败：" + error.message;
    } finally {
      $("btn-save-settings").disabled = false;
    }
  }

  async function loadSessions() {
    const data = await apiGet("sessions");
    state.sessions = data.items || [];
    const select = $("f-session");
    const current = select.value;
    select.innerHTML = `<option value="">全部会话</option>` + state.sessions.map((item) =>
      `<option value="${esc(item.session_id)}">${esc(item.label)} (${item.count})</option>`
    ).join("");
    if (current) select.value = current;
  }

  async function loadSenderOptions() {
    try {
      const data = await apiGet("senders", { limit: 50 });
      const items = data.items || [];
      const list = $("sender-options");
      if (!list) return;
      list.innerHTML = items.map((item) => {
        const label = item.label || item.display_name || item.sender_id;
        const names = (item.names || []).filter((name) => name && name !== item.display_name);
        const hint = names.length ? `（旧称 ${names.slice(0, 2).join("、")}）` : "";
        return `<option value="${esc(item.sender_id)}">${esc(label + hint)}</option>`;
      }).join("");
    } catch (error) {
      /* autocomplete is best-effort */
    }
  }

  function filters() {
    return {
      q: $("f-query").value.trim(),
      session_id: $("f-session").value,
      sender: $("f-sender").value.trim(),
      start: $("f-start").value,
      end: $("f-end").value,
    };
  }

  function renderRows() {
    const rows = $("rows");
    if (!state.items.length) {
      rows.innerHTML = `<tr><td colspan="5" class="status">没有匹配的原文。</td></tr>`;
      return;
    }
    rows.innerHTML = state.items.map((item) => `
      <tr data-id="${item.id}">
        <td class="col-time">${esc(item.time)}</td>
        <td class="col-session">${esc(item.group_id || item.session_id)}</td>
        <td class="col-sender">${esc(item.sender_label || item.sender_name || item.sender_id)}</td>
        <td class="col-role">${esc(item.role)}</td>
        <td class="content">${esc(item.content)}</td>
      </tr>
    `).join("");
    rows.querySelectorAll("tr[data-id]").forEach((tr) => {
      tr.addEventListener("click", () => openDetail(Number(tr.dataset.id)));
    });
  }

  function renderPager() {
    const page = Math.floor(state.offset / state.limit) + 1;
    const totalPages = Math.max(1, Math.ceil(state.total / state.limit));
    $("page-info").textContent = `${page} / ${totalPages} · 共 ${state.total} 条`;
    $("btn-prev").disabled = state.offset <= 0;
    $("btn-next").disabled = state.offset + state.limit >= state.total;
    const jumpInput = $("page-jump");
    if (jumpInput) {
      jumpInput.max = String(totalPages);
      jumpInput.value = String(page);
      jumpInput.disabled = totalPages <= 1;
    }
    const jumpBtn = $("btn-jump");
    if (jumpBtn) jumpBtn.disabled = totalPages <= 1;
  }

  function jumpToPage() {
    const totalPages = Math.max(1, Math.ceil(state.total / state.limit));
    const raw = $("page-jump").value.trim();
    const parsed = Number.parseInt(raw, 10);
    if (!Number.isFinite(parsed) || parsed < 1) {
      setStatus(`请输入 1 到 ${totalPages} 之间的页码。`, true);
      return;
    }
    const targetPage = Math.min(totalPages, Math.max(1, parsed));
    $("page-jump").value = String(targetPage);
    state.offset = (targetPage - 1) * state.limit;
    search(false);
  }

  async function search(reset = true) {
    if (reset) state.offset = 0;
    state.limit = Number($("f-limit").value || 30);
    $("btn-search").disabled = true;
    setStatus("正在检索…");
    try {
      const data = await apiGet("messages", { ...filters(), limit: state.limit, offset: state.offset });
      state.items = data.items || [];
      state.total = Number(data.total || 0);
      renderRows();
      renderPager();
      setStatus(`返回 ${state.items.length} 条，共 ${state.total} 条。`);
    } catch (error) {
      setStatus("检索失败：" + error.message, true);
    } finally {
      $("btn-search").disabled = false;
    }
  }

  async function openDetail(id) {
    const dialog = $("detail");
    $("detail-meta").textContent = "加载中…";
    $("detail-body").innerHTML = "";
    if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.setAttribute("open", "open");
    try {
      const data = await apiGet("messages/detail", { id, before: 5, after: 5 });
      const target = data.target || {};
      $("detail-meta").textContent = `${target.time} · ${target.sender_label || target.sender_name || target.sender_id} · ${target.session_id}`;
      $("detail-body").innerHTML = (data.context || []).map((item) => `
        <div class="msg ${item.id === target.id ? "target" : ""}">
          <div class="head">${esc(item.time)} · ${esc(item.sender_label || item.sender_name || item.sender_id)} · #${item.id}</div>
          <div class="body">${esc(item.content)}</div>
        </div>
      `).join("");
    } catch (error) {
      $("detail-meta").textContent = "加载失败：" + error.message;
    }
  }

  async function exportData(format) {
    setStatus("正在导出…");
    try {
      const data = await apiGet("export", filters());
      const items = data.items || [];
      let payload;
      let mime;
      let ext;
      if (format === "csv") {
        const header = ["id", "time", "session_id", "sender_name", "sender_id", "role", "content"];
        const lines = [header.join(",")];
        for (const item of items) {
          const cells = [item.id, item.time, item.session_id, item.sender_name || item.sender_id, item.sender_id, item.role, item.content]
            .map((v) => `"${String(v ?? "").replace(/"/g, '""')}"`);
          lines.push(cells.join(","));
        }
        payload = "\ufeff" + lines.join("\r\n");
        mime = "text/csv;charset=utf-8";
        ext = "csv";
      } else {
        payload = JSON.stringify(items, null, 2);
        mime = "application/json;charset=utf-8";
        ext = "json";
      }
      const blob = new Blob([payload], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `livingarchive_${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.${ext}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      setStatus(`已导出 ${items.length} 条（上限 5000）。`);
    } catch (error) {
      setStatus("导出失败：" + error.message, true);
    }
  }

  function rangeParams() {
    const sessionId = $("f-session").value;
    if (!sessionId) throw new Error("请先在下方会话筛选器选择会话");
    const afterValue = $("range-after").value;
    const beforeValue = $("range-before").value;
    return {
      session_id: sessionId,
      after: afterValue ? new Date(afterValue).toISOString() : "",
      before: beforeValue ? new Date(beforeValue).toISOString() : "",
      bucket: $("range-bucket").value,
    };
  }

  async function runRangeStats() {
    $("btn-range-stats").disabled = true;
    $("range-status").textContent = "统计中…";
    try {
      const data = await apiGet("range/stats", rangeParams());
      $("range-status").textContent = `${data.total} 条 · 会话总计 ${data.archive_total} 条`;
      $("range-output").textContent = [
        `会话: ${data.session_id}`,
        `范围: ${data.after || "不限"} ~ ${data.before || "不限"}`,
        `条数: ${data.total}`,
        `首条: ${data.first || "—"}`,
        `末条: ${data.last || "—"}`,
        `唯一发送者: ${data.unique_senders}`,
        `角色: ${JSON.stringify(data.roles)}`,
        `Top 发送者: ${(data.top_senders || []).map((x) => `${x.label || x.sender}(${x.count})`).join("、")}`,
        ...(data.buckets && data.buckets.length
          ? ["", "分桶:", ...data.buckets.map((b) => `${b.bucket}: ${b.count}`)]
          : []),
      ].join("\n");
    } catch (error) {
      $("range-status").textContent = "失败：" + error.message;
    } finally {
      $("btn-range-stats").disabled = false;
    }
  }

  async function runRangeMessages() {
    $("btn-range-messages").disabled = true;
    $("range-status").textContent = "查询中…";
    try {
      const params = rangeParams();
      const data = await apiGet("range/messages", { ...params, limit: 100, offset: 0 });
      $("range-status").textContent = `${data.total} 条，显示 ${data.returned} 条${data.has_more ? "（还有更多）" : ""}`;
      $("range-output").textContent = (data.messages || [])
        .map((item) => `[${item.timestamp}] ${item.sender_label || item.sender}: ${item.content}`)
        .join("\n") || "该时段没有消息。";
    } catch (error) {
      $("range-status").textContent = "失败：" + error.message;
    } finally {
      $("btn-range-messages").disabled = false;
    }
  }

  async function runRecallTest() {
    const query = $("r-query").value.trim();
    const sessionId = $("f-session").value;
    if (!query) {
      $("r-status").textContent = "请输入查询";
      return;
    }
    if (!sessionId) {
      $("r-status").textContent = "请先在下方会话筛选器选择会话";
      return;
    }
    $("btn-recall").disabled = true;
    $("r-status").textContent = "检索中…";
    $("r-output").textContent = "";
    try {
      const data = await apiPost("recall/test", { query, session_id: sessionId, limit: 5 });
      $("r-status").textContent = `${data.latency_ms} ms · ${data.count} 条 · ${data.scope}`;
      $("r-output").textContent = data.text || data.error || "无结果";
    } catch (error) {
      $("r-status").textContent = "失败：" + error.message;
    } finally {
      $("btn-recall").disabled = false;
    }
  }

  async function runVerify() {
    const memoryId = $("v-memory").value.trim();
    if (!memoryId) {
      $("v-status").textContent = "请输入记忆 ID";
      return;
    }
    $("btn-verify").disabled = true;
    $("v-status").textContent = "核对中…";
    $("v-output").textContent = "";
    try {
      const data = await apiGet("verify", { memory_id: memoryId });
      $("v-status").textContent = `事实命中 ${data.fact_hits}/${data.fact_total} · 源 ${data.source_count} 条 · 归档 ${data.archive_count} 条`;
      const lines = [
        `#${data.memory_id} ${data.created_at || ""}`,
        `摘要: ${data.summary || ""}`,
        `关键事实: ${(data.key_facts || []).join("；")}`,
        "",
        "— LivingMemory 源窗口 —",
        ...(data.source || []).map((item) => `${item.sender_label || item.sender_name || item.role}: ${item.content}`),
        "",
        "— Archive 原文匹配 —",
        ...(data.archive || []).map((item) => `${item.sender_label || item.sender_name || item.role}: ${item.content}`),
      ];
      $("v-output").textContent = lines.join("\n");
    } catch (error) {
      $("v-status").textContent = "失败：" + error.message;
    } finally {
      $("btn-verify").disabled = false;
    }
  }

  async function restoreBackup() {
    const name = $("s-restore").value;
    if (!name) {
      toast("请先选择备份");
      return;
    }
    if (!confirm(`恢复 ${name}？当前数据库会先自动备份，然后被覆盖。`)) return;
    $("btn-restore").disabled = true;
    try {
      const data = await apiPost("restore", { name });
      const checks = data.checks || {};
      toast(`恢复完成：${data.restored}；完整性 ${checks.integrity}，消息 ${checks.messages}，FTS ${checks.fts}`);
      await loadStats();
      await loadSessions();
      await loadSenderOptions();
      await search(true);
    } catch (error) {
      toast("恢复失败：" + error.message);
    } finally {
      $("btn-restore").disabled = false;
    }
  }

  async function backupNow() {    $("btn-backup").disabled = true;
    try {
      const result = await apiPost("backup");
      toast(`备份完成：${result.path || ""}（${bytes(result.size_bytes)}）`);
      await loadStats();
    } catch (error) {
      toast("备份失败：" + error.message);
    } finally {
      $("btn-backup").disabled = false;
    }
  }

  async function compactNow() {
    if (!confirm("压缩会短暂占用数据库（VACUUM），是否继续？")) return;
    $("btn-compact").disabled = true;
    try {
      const result = await apiPost("compact");
      toast(`压缩完成：${bytes(result.before_bytes)} → ${bytes(result.after_bytes)}`);
      await loadStats();
    } catch (error) {
      toast("压缩失败：" + error.message);
    } finally {
      $("btn-compact").disabled = false;
    }
  }

  async function pruneNow() {    const days = state.stats?.maintenance?.retention_days ?? 0;
    if (!days) {
      toast("当前保留期为 0（永久保存），请先在插件配置里设置 storage.retention_days。");
      return;
    }
    if (!confirm(`将删除 ${days} 天前的原文并重建受影响窗口，是否继续？`)) return;
    $("btn-prune").disabled = true;
    try {
      const result = await apiPost("prune", { days });
      toast(`清理完成：删除 ${result.deleted ?? 0} 条。`);
      await loadStats();
      await loadSessions();
      await search(true);
    } catch (error) {
      toast("清理失败：" + error.message);
    } finally {
      $("btn-prune").disabled = false;
    }
  }

  function bind() {
    $("btn-search").addEventListener("click", () => search(true));
    $("btn-reset").addEventListener("click", () => {
      $("f-session").value = "";
      $("f-sender").value = "";
      $("f-query").value = "";
      $("f-start").value = "";
      $("f-end").value = "";
      $("f-limit").value = "30";
      search(true);
    });
    $("f-query").addEventListener("keydown", (event) => { if (event.key === "Enter") search(true); });
    $("f-sender").addEventListener("keydown", (event) => { if (event.key === "Enter") search(true); });
    $("btn-prev").addEventListener("click", () => { state.offset = Math.max(0, state.offset - state.limit); search(false); });
    $("btn-next").addEventListener("click", () => { state.offset += state.limit; search(false); });
    $("btn-jump").addEventListener("click", jumpToPage);
    $("page-jump").addEventListener("keydown", (event) => { if (event.key === "Enter") jumpToPage(); });
    $("btn-export-json").addEventListener("click", () => exportData("json"));
    $("btn-export-csv").addEventListener("click", () => exportData("csv"));
    $("btn-backup").addEventListener("click", backupNow);
    $("btn-compact").addEventListener("click", compactNow);
    $("btn-prune").addEventListener("click", pruneNow);
    $("btn-recall").addEventListener("click", runRecallTest);
    $("r-query").addEventListener("keydown", (event) => { if (event.key === "Enter") runRecallTest(); });
    $("btn-verify").addEventListener("click", runVerify);
    $("v-memory").addEventListener("keydown", (event) => { if (event.key === "Enter") runVerify(); });
    $("btn-range-stats").addEventListener("click", runRangeStats);
    $("btn-range-messages").addEventListener("click", runRangeMessages);
    $("btn-save-settings").addEventListener("click", saveSettings);
    $("btn-restore").addEventListener("click", restoreBackup);
    $("btn-audit").addEventListener("click", () => loadAudit(true));
    $("btn-audit-prev").addEventListener("click", () => {
      state.auditOffset = Math.max(0, state.auditOffset - AUDIT_LIMIT);
      loadAudit();
    });
    $("btn-audit-next").addEventListener("click", () => {
      state.auditOffset += AUDIT_LIMIT;
      loadAudit();
    });
    $("btn-audit-jump").addEventListener("click", jumpToAuditPage);
    $("audit-page-jump").addEventListener("keydown", (event) => { if (event.key === "Enter") jumpToAuditPage(); });
    $("btn-audit-export").addEventListener("click", exportAuditCsv);
    $("btn-close").addEventListener("click", () => {
      const dialog = $("detail");
      if (typeof dialog.close === "function") dialog.close(); else dialog.removeAttribute("open");
    });
  }

  async function waitForBridge(timeout = 4000) {
    const started = Date.now();
    while (!getBridge()) {
      if (Date.now() - started > timeout) throw new Error("插件页面 Bridge 不可用");
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    return getBridge();
  }

  async function init() {
    try {
      const bridge = await waitForBridge();
      await bridge.ready();
      bind();
      await loadStats();
      await loadSettings();
      await loadSessions();
      await search(true);
      await loadAudit();
    } catch (error) {
      setStatus("页面初始化失败：" + error.message, true);
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
