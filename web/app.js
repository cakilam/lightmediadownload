(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const ACTIVE_STATUSES = new Set(["queued", "analyzing", "downloading", "merging", "cancelling"]);
  const STATUS_LABELS = {
    queued: "等待中",
    analyzing: "解析中",
    downloading: "下载中",
    merging: "合并中",
    cancelling: "停止中",
    completed: "已完成",
    failed: "异常",
    cancelled: "已取消",
  };
  const VIEW_NAMES = { queue: "下载队列", library: "媒体库", settings: "偏好设置" };

  const storedSettings = readStoredSettings();
  const state = {
    tasks: [],
    files: [],
    stats: {},
    storage: {},
    paths: {},
    engine: {},
    defaults: { quality: "best", format: "mp4", concurrency: 8 },
    authEnabled: false,
    token: localStorage.getItem("lmd_token") || "",
    activeTaskId: localStorage.getItem("lmd_active_task") || "",
    selectedFile: null,
    taskFilter: "all",
    taskSearch: "",
    fileSearch: "",
    view: "queue",
    booted: false,
    refreshing: false,
    pollTimer: null,
    taskStatusSnapshot: new Map(),
    settings: storedSettings,
  };

  class AuthError extends Error {}

  function readStoredSettings() {
    let saved = {};
    try {
      saved = JSON.parse(localStorage.getItem("lmd_settings") || "{}");
    } catch (_) {
      saved = {};
    }
    return {
      quality: saved.quality || "best",
      format: saved.format || "mp4",
      concurrency: clamp(Number(saved.concurrency || 8), 1, 32),
      autoRefresh: saved.autoRefresh !== false,
    };
  }

  function persistSettings() {
    localStorage.setItem("lmd_settings", JSON.stringify(state.settings));
  }

  function clamp(value, min, max) {
    return Math.max(min, Math.min(max, value));
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function icon(name) {
    return `<svg class="icon"><use href="#i-${name}"/></svg>`;
  }

  function withToken(url) {
    if (!url) return "";
    if (!state.token) return url;
    return `${url}${url.includes("?") ? "&" : "?"}token=${encodeURIComponent(state.token)}`;
  }

  function fileDownloadUrl(name) {
    return withToken(`/api/files/${encodeURIComponent(name)}`);
  }

  function fileStreamUrl(name) {
    return withToken(`/api/files/${encodeURIComponent(name)}?inline=1`);
  }

  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (options.body && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    if (state.token) headers.set("Authorization", `Bearer ${state.token}`);
    let response;
    try {
      response = await fetch(path, { ...options, headers });
    } catch (_) {
      throw new Error("无法连接 Docker 服务");
    }
    let payload = {};
    try {
      payload = await response.json();
    } catch (_) {
      payload = {};
    }
    if (response.status === 401) {
      state.authEnabled = true;
      throw new AuthError("需要访问令牌");
    }
    if (!response.ok) {
      throw new Error(payload.error || `请求失败 (${response.status})`);
    }
    return payload;
  }

  function formatBytes(bytes) {
    const value = Number(bytes || 0);
    if (value <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const index = Math.min(Math.floor(Math.log(value) / Math.log(1024)), units.length - 1);
    const amount = value / 1024 ** index;
    const decimals = index === 0 || amount >= 100 ? 0 : amount >= 10 ? 1 : 2;
    return `${amount.toFixed(decimals)} ${units[index]}`;
  }

  function formatSpeed(bytes) {
    return bytes > 0 ? `${formatBytes(bytes)}/s` : "--";
  }

  function formatDuration(seconds) {
    const total = Math.max(0, Math.round(Number(seconds || 0)));
    if (!total) return "--:--";
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    if (hours) return `${hours}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
    return `${minutes}:${String(secs).padStart(2, "0")}`;
  }

  function formatRelative(isoValue) {
    if (!isoValue) return "--";
    const date = new Date(isoValue);
    if (Number.isNaN(date.getTime())) return "--";
    const seconds = Math.max(0, (Date.now() - date.getTime()) / 1000);
    if (seconds < 45) return "刚刚";
    if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
    if (seconds < 86400 * 7) return `${Math.floor(seconds / 86400)} 天前`;
    return new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric" }).format(date);
  }

  function hostFromUrl(url) {
    try {
      return new URL(url).hostname.replace(/^www\./, "");
    } catch (_) {
      return "M3U8";
    }
  }

  function taskIsActive(task) {
    return ACTIVE_STATUSES.has(task.status);
  }

  function taskStatusClass(status) {
    if (["analyzing", "downloading", "merging", "queued", "cancelling"].includes(status)) return "active";
    if (status === "completed") return "completed";
    if (["failed", "cancelled"].includes(status)) return "failed";
    return "";
  }

  function taskResolutionLabel(task) {
    const width = Number(task.width || 0);
    const height = Number(task.height || 0);
    if (width && height) {
      return height > width ? `${width}x${height}` : `${height}P`;
    }
    const match = String(task.resolution || "").match(/(\d+)\s*[xX]\s*(\d+)/);
    if (match) {
      return Number(match[2]) > Number(match[1])
        ? `${match[1]}x${match[2]}`
        : `${match[2]}P`;
    }
    if (taskIsActive(task)) return "分辨率检测中";
    return "";
  }

  function taskHdrLabel(task) {
    if (task.hdr) return task.hdr;
    if (taskIsActive(task)) return "HDR 检测中";
    return "";
  }

  function taskMediaChips(task) {
    const resolution = taskResolutionLabel(task);
    const hdr = taskHdrLabel(task);
    const chips = [];
    if (resolution) {
      chips.push(
        `<span class="media-chip resolution-chip ${resolution.includes("检测") ? "is-detecting" : ""}">${escapeHtml(resolution)}</span>`
      );
    }
    if (hdr) {
      const normalized = hdr.toUpperCase();
      const isHdr = !normalized.includes("SDR") && !normalized.includes("检测");
      chips.push(
        `<span class="media-chip hdr-chip ${isHdr ? "is-hdr" : ""} ${normalized.includes("检测") ? "is-detecting" : ""}">${escapeHtml(hdr)}</span>`
      );
    }
    return chips.join("");
  }

  function toast(message, type = "success") {
    const stack = $("#toast-stack");
    const node = document.createElement("div");
    node.className = `toast ${type === "error" ? "error" : ""}`;
    node.innerHTML = `${icon(type === "error" ? "alert" : "check")}<span>${escapeHtml(message)}</span><button type="button" aria-label="关闭">${icon("x")}</button>`;
    stack.appendChild(node);
    const remove = () => node.remove();
    $("button", node).addEventListener("click", remove);
    window.setTimeout(remove, 4300);
  }

  function applyTheme(theme) {
    const next = theme === "dark" ? "dark" : "light";
    document.documentElement.dataset.theme = next;
    localStorage.setItem("lmd_theme", next);
    $("#theme-toggle").setAttribute("aria-label", next === "dark" ? "切换浅色模式" : "切换深色模式");
    $$("#theme-choice button").forEach((button) => {
      button.classList.toggle("is-active", button.dataset.themeChoice === next);
    });
  }

  function initialTheme() {
    const saved = localStorage.getItem("lmd_theme");
    if (saved === "dark" || saved === "light") return saved;
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }

  function setView(view) {
    if (!VIEW_NAMES[view]) return;
    state.view = view;
    $$(".view").forEach((node) => node.classList.toggle("is-active", node.dataset.view === view));
    $$("[data-view-target]").forEach((node) => {
      node.classList.toggle("is-active", node.dataset.viewTarget === view);
    });
    $("#topbar-view-name").textContent = VIEW_NAMES[view];
    if (view === "library") renderFiles();
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function setCaptureValue(value) {
    $("#quick-url").value = value;
    $("#quick-url").closest(".capture-field").classList.toggle("has-value", Boolean(value));
  }

  function openTaskDialog(prefill = "") {
    const dialog = $("#task-dialog");
    $("#task-form").reset();
    $("#dialog-url").value = prefill;
    $("#dialog-format").value = state.settings.format;
    $("#dialog-concurrency").value = state.settings.concurrency;
    $("#dialog-concurrency-output").textContent = state.settings.concurrency;
    const quality = $(`#quality-picker input[value="${state.settings.quality}"]`);
    if (quality) quality.checked = true;
    $("#inspect-result").hidden = true;
    $("#inspect-result").innerHTML = "";
    if (!dialog.open) dialog.showModal();
    window.setTimeout(() => $("#dialog-url").focus(), 80);
  }

  function closeDialog(id) {
    const dialog = document.getElementById(id);
    if (dialog?.open) dialog.close();
  }

  function parseHeaderLines(raw) {
    const headers = {};
    raw.split(/\r?\n/).forEach((line) => {
      const text = line.trim();
      if (!text) return;
      const colon = text.indexOf(":");
      if (colon <= 0) throw new Error(`请求头格式错误: ${text}`);
      const name = text.slice(0, colon).trim();
      const value = text.slice(colon + 1).trim();
      if (name && value) headers[name] = value;
    });
    return headers;
  }

  function collectTaskPayload(fromDialog) {
    const prefix = fromDialog ? "dialog-" : "";
    const url = fromDialog ? $("#dialog-url").value.trim() : $("#quick-url").value.trim();
    if (!url) throw new Error("请输入 M3U8 地址");
    const payload = {
      url,
      format: state.settings.format,
      quality: state.settings.quality,
      concurrency: state.settings.concurrency,
      headers: {},
    };
    if (!fromDialog) return payload;

    payload.filename = $("#dialog-filename").value.trim();
    payload.format = $("#dialog-format").value;
    payload.quality = $('input[name="quality"]:checked')?.value || "best";
    payload.concurrency = Number($("#dialog-concurrency").value || 8);
    payload.proxy = $("#dialog-proxy").value.trim();
    payload.headers = parseHeaderLines($("#dialog-headers").value);
    const referer = $("#dialog-referer").value.trim();
    const userAgent = $("#dialog-user-agent").value.trim();
    const cookie = $("#dialog-cookie").value.trim();
    if (referer) payload.headers.Referer = referer;
    if (userAgent) payload.headers["User-Agent"] = userAgent;
    if (cookie) payload.headers.Cookie = cookie;
    return payload;
  }

  async function createTask(payload, submitButton) {
    if (submitButton) submitButton.disabled = true;
    try {
      const result = await api("/api/tasks", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      state.activeTaskId = result.task.id;
      localStorage.setItem("lmd_active_task", state.activeTaskId);
      setCaptureValue("");
      closeDialog("task-dialog");
      setView("queue");
      toast("任务已加入队列");
      await refreshBootstrap({ silent: true });
      schedulePoll(true);
    } finally {
      if (submitButton) submitButton.disabled = false;
    }
  }

  function renderStats() {
    const tasks = state.tasks;
    const activeTasks = tasks.filter(taskIsActive);
    const completed = tasks.filter((task) => task.status === "completed").length;
    const active = activeTasks.length;
    $("#metric-active").textContent = String(active);
    $("#metric-completed").textContent = String(completed);
    $("#metric-bytes").textContent = formatBytes(state.stats.completedBytes || 0);
    $("#metric-concurrency").textContent = String(state.settings.concurrency || state.defaults.concurrency || 8);
    $("#metric-active-note").textContent = active ? STATUS_LABELS[activeTasks[0].status] || "进行中" : "队列空闲";
    $("#metric-completed-note").textContent = `${state.stats.total || tasks.length} 个任务`;
    $("#nav-active-count").textContent = String(active);
    $("#nav-file-count").textContent = String(state.files.length);

    const storage = state.storage || {};
    const total = Number(storage.total || 0);
    const used = Number(storage.used || 0);
    const percent = total ? clamp((used / total) * 100, 0, 100) : 0;
    $("#storage-percent").textContent = total ? `${percent.toFixed(0)}%` : "--";
    $("#storage-bar").style.width = `${percent}%`;
    $("#storage-copy").textContent = total ? `${formatBytes(storage.free)} 可用` : "不可用";
  }

  function taskMatches(task) {
    if (state.taskFilter === "active" && !taskIsActive(task)) return false;
    if (state.taskFilter === "completed" && task.status !== "completed") return false;
    if (state.taskFilter === "failed" && !["failed", "cancelled"].includes(task.status)) return false;
    if (!state.taskSearch) return true;
    const haystack = `${task.title} ${task.outputName} ${task.url} ${task.resolution}`.toLowerCase();
    return haystack.includes(state.taskSearch.toLowerCase());
  }

  function taskActions(task) {
    if (taskIsActive(task)) {
      return `<button class="task-action" type="button" data-task-action="cancel" data-task-id="${task.id}" title="停止任务" aria-label="停止任务">${icon("stop")}</button>`;
    }
    if (["failed", "cancelled"].includes(task.status)) {
      return `<button class="task-action" type="button" data-task-action="retry" data-task-id="${task.id}" title="重试" aria-label="重试">${icon("refresh")}</button>`;
    }
    if (task.status === "completed" && task.outputName) {
      return `<button class="task-action" type="button" data-task-action="preview" data-task-id="${task.id}" title="预览" aria-label="预览">${icon("play")}</button>`;
    }
    return "";
  }

  function renderTasks() {
    const list = $("#task-list");
    const filtered = state.tasks.filter(taskMatches);
    if (!filtered.length) {
      const hasAny = state.tasks.length > 0;
      list.innerHTML = `
        <div class="list-empty">
          <span class="list-empty-icon">${icon(hasAny ? "search" : "folder-down")}</span>
          <strong>${hasAny ? "没有匹配的任务" : "队列是空的"}</strong>
          <span>${hasAny ? "尝试调整筛选条件" : "新建下载后会显示在这里"}</span>
        </div>`;
      return;
    }

    list.innerHTML = filtered.map((task) => {
      const statusClass = taskStatusClass(task.status);
      const progress = clamp(Number(task.progress || 0), 0, 100);
      const metaParts = [
        `<span class="domain">${escapeHtml(task.site || hostFromUrl(task.url))}</span>`,
      ];
      if (task.duration) metaParts.push(`<span>${formatDuration(task.duration)}</span>`);
      if (task.totalSegments) metaParts.push(`<span>${task.completedSegments}/${task.totalSegments} 分片</span>`);
      const meta = metaParts.join('<span class="separator"></span>');
      const sideMain = task.status === "completed"
        ? formatBytes(findFileSize(task.outputName))
        : taskIsActive(task)
          ? formatSpeed(task.speed)
          : formatRelative(task.updatedAt);
      return `
        <article class="task-item status-${escapeHtml(task.status)} ${task.id === state.activeTaskId ? "is-selected" : ""}"
                 data-task-id="${task.id}" tabindex="0" style="--progress:${progress}%">
          <span class="task-type">${icon(task.status === "completed" ? "film" : "download")}</span>
          <div class="task-main">
            <div class="task-title-row">
              <span class="task-title" title="${escapeHtml(task.title)}">${escapeHtml(task.title)}</span>
              <span class="media-chips">${taskMediaChips(task)}</span>
            </div>
            <div class="task-meta">${meta}</div>
            <div class="task-progress-row">
              <span class="task-progress"><span style="width:${progress}%"></span></span>
              <span class="task-progress-label">${progress.toFixed(0)}%</span>
            </div>
          </div>
          <div class="task-side">
            <span class="status-badge ${statusClass}">${STATUS_LABELS[task.status] || task.status}</span>
            <span class="task-speed">${sideMain}</span>
            <span class="task-actions">
              ${taskActions(task)}
              <button class="task-action danger" type="button" data-task-action="delete" data-task-id="${task.id}" title="删除任务" aria-label="删除任务">${icon("trash")}</button>
            </span>
          </div>
        </article>`;
    }).join("");
  }

  function findFileSize(name) {
    const file = state.files.find((item) => item.name === name);
    return file?.size || 0;
  }

  function detailAction(task) {
    if (task.status === "completed" && task.outputName) {
      return `<button class="button button-primary" type="button" data-detail-action="preview" data-task-id="${task.id}">${icon("play")}<span>预览成品</span></button>`;
    }
    if (["failed", "cancelled"].includes(task.status)) {
      return `<button class="button button-primary" type="button" data-detail-action="retry" data-task-id="${task.id}">${icon("refresh")}<span>重新下载</span></button>`;
    }
    if (taskIsActive(task)) {
      return `<button class="button button-primary" type="button" data-detail-action="cancel" data-task-id="${task.id}">${icon("stop")}<span>停止任务</span></button>`;
    }
    return `<button class="button button-primary" type="button" data-detail-action="copy" data-task-id="${task.id}">${icon("copy")}<span>复制链接</span></button>`;
  }

  function renderDetail() {
    const panel = $("#detail-panel");
    if (!state.activeTaskId || !state.tasks.some((task) => task.id === state.activeTaskId)) {
      const candidate = state.tasks.find(taskIsActive) || state.tasks[0];
      state.activeTaskId = candidate?.id || "";
    }
    const task = state.tasks.find((item) => item.id === state.activeTaskId);
    if (!task) {
      panel.innerHTML = `
        <div class="detail-empty">
          <span class="detail-empty-icon">${icon("film")}</span>
          <strong>当前无任务</strong>
          <span>选择一个任务查看详情</span>
        </div>`;
      return;
    }

    const progress = clamp(Number(task.progress || 0), 0, 100);
    const circumference = 389.56;
    const offset = circumference * (1 - progress / 100);
    const logs = (task.logs || []).slice(-5).reverse();
    const logHtml = logs.length
      ? logs.map((entry) => `<p>${escapeHtml(entry.message)}</p>`).join("")
      : "<p>等待任务输出...</p>";
    const segments = task.totalSegments ? `${task.completedSegments}/${task.totalSegments}` : "--";
    const sizeOrSpeed = taskIsActive(task) ? formatSpeed(task.speed) : formatBytes(task.downloadedBytes);
    const detailLabel = task.status === "completed"
      ? "COMPLETED FILE"
      : ["failed", "cancelled"].includes(task.status)
        ? "FAILED TRANSFER"
        : "ACTIVE TRANSFER";
    panel.innerHTML = `
      <div class="detail-content">
        <div class="detail-topline">
          <span class="detail-label">${detailLabel}</span>
          <button type="button" data-detail-action="copy" data-task-id="${task.id}" title="复制链接">${icon("copy")}</button>
        </div>
        <div class="progress-orb">
          <svg viewBox="0 0 142 142" aria-hidden="true">
            <circle class="orb-track" cx="71" cy="71" r="62"></circle>
            <circle class="orb-value" cx="71" cy="71" r="62" style="stroke-dashoffset:${offset}"></circle>
          </svg>
          <div class="progress-center">
            <strong>${progress.toFixed(0)}%</strong>
            <span>${escapeHtml(task.stage || STATUS_LABELS[task.status] || "")}</span>
          </div>
        </div>
        <h3 class="detail-title" title="${escapeHtml(task.title)}">${escapeHtml(task.title)}</h3>
        <span class="detail-subtitle">${escapeHtml(task.site || hostFromUrl(task.url))} · ${escapeHtml(task.resolution || task.format.toUpperCase())}${task.hdr ? ` · ${escapeHtml(task.hdr)}` : ""}</span>
        <div class="detail-stats">
          <div class="detail-stat"><span>速度 / 体积</span><strong>${sizeOrSpeed}</strong></div>
          <div class="detail-stat"><span>分片</span><strong>${segments}</strong></div>
          <div class="detail-stat"><span>时长</span><strong>${formatDuration(task.duration)}</strong></div>
        </div>
        <div class="detail-log">
          <div class="detail-log-head"><span>任务记录</span><small>${escapeHtml(STATUS_LABELS[task.status] || "")}</small></div>
          <div class="log-lines">${logHtml}</div>
        </div>
        <div class="detail-actions">
          ${detailAction(task)}
          <button class="button button-quiet" type="button" data-detail-action="delete" data-task-id="${task.id}" aria-label="删除任务">${icon("trash")}</button>
        </div>
      </div>`;
  }

  function renderEngine() {
    const engine = state.engine || {};
    const pairs = [
      ["engine-ffmpeg", engine.ffmpegAvailable, engine.ffmpegVersion],
      ["engine-ffprobe", engine.ffprobeAvailable, engine.ffprobeVersion],
      ["engine-openssl", engine.opensslAvailable, engine.opensslVersion],
      ["engine-ytdlp", engine.ytdlpAvailable, engine.ytdlpVersion],
      ["engine-deno", engine.denoAvailable, engine.denoVersion],
    ];
    pairs.forEach(([id, available, version]) => {
      const node = document.getElementById(id);
      if (!node) return;
      node.classList.toggle("ok", Boolean(available));
      node.classList.toggle("bad", !available);
      node.innerHTML = `<span class="status-dot"></span>${available ? "可用" : "缺失"}`;
      node.title = version || "";
    });
    const ready = Boolean(engine.ffmpegAvailable && engine.ffprobeAvailable);
    const pill = $("#engine-pill");
    const pillDot = $(".status-dot", pill);
    pillDot.classList.toggle("is-online", ready);
    $("#engine-pill-text").textContent = ready ? "引擎在线" : "引擎缺失";
    pill.title = ready ? "FFmpeg 与 FFprobe 均可用" : "请在 Docker 镜像中检查 FFmpeg/FFprobe";
    $("#system-version").textContent = `v${document.querySelector("meta[name='app-version']")?.content || "1.0.0"}`;
    const downloadPath = state.paths.downloadDir || "/downloads";
    $("#library-path").textContent = downloadPath;
    $("#system-download-path").textContent = downloadPath;
    $("#system-active-limit").textContent = String(engine.maxActiveTasks || "--");
    $("#system-segment-limit").textContent = String(engine.maxSegmentConcurrency || "--");
    $("#system-auth").textContent = state.authEnabled ? "已启用" : "关闭";
  }

  function renderSettings() {
    $("#default-quality").value = state.settings.quality;
    $("#default-format").value = state.settings.format;
    $("#default-concurrency").value = state.settings.concurrency;
    $("#auto-refresh").checked = state.settings.autoRefresh;
    applyTheme(document.documentElement.dataset.theme || initialTheme());
    renderEngine();
  }

  function renderFiles() {
    const grid = $("#file-grid");
    const query = state.fileSearch.trim().toLowerCase();
    const files = state.files.filter((file) => !query || file.name.toLowerCase().includes(query));
    const totalSize = state.files.reduce((sum, file) => sum + Number(file.size || 0), 0);
    $("#library-count").textContent = String(state.files.length);
    $("#library-size").textContent = formatBytes(totalSize);
    if (!files.length) {
      grid.innerHTML = `
        <div class="list-empty" style="grid-column:1/-1">
          <span class="list-empty-icon">${icon("film")}</span>
          <strong>${query ? "没有匹配文件" : "媒体库是空的"}</strong>
          <span>${query ? "尝试其他关键词" : "完成下载后会显示在这里"}</span>
        </div>`;
      return;
    }
    grid.innerHTML = files.map((file) => {
      const thumbnail = file.thumbnailUrl ? withToken(file.thumbnailUrl) : "";
      const visual = thumbnail
        ? `<img src="${escapeHtml(thumbnail)}" alt="" loading="lazy">`
        : `<video src="${escapeHtml(fileStreamUrl(file.name))}" muted preload="metadata"></video>`;
      return `
        <article class="file-tile" data-file-name="${escapeHtml(file.name)}">
          <div class="file-visual" data-file-action="preview" title="预览">
            <span class="file-fallback"></span>
            ${visual}
            <span class="file-format">${escapeHtml(file.format || "")}</span>
            <span class="file-play">${icon("play")}</span>
            <span class="file-duration">${formatDuration(file.duration)}</span>
          </div>
          <div class="file-info">
            <div class="file-copy">
              <strong title="${escapeHtml(file.name)}">${escapeHtml(file.name)}</strong>
              <span>${formatBytes(file.size)}${file.resolution ? ` · ${escapeHtml(file.resolution)}` : ""} · ${formatRelative(file.modifiedAt)}</span>
            </div>
            <div class="file-menu">
              <a href="${escapeHtml(fileDownloadUrl(file.name))}" download title="下载" aria-label="下载">${icon("download")}</a>
              <button type="button" data-file-action="delete" title="删除" aria-label="删除">${icon("trash")}</button>
            </div>
          </div>
        </article>`;
    }).join("");
  }

  function renderAll() {
    renderStats();
    renderTasks();
    renderDetail();
    renderFiles();
    renderSettings();
  }

  function updateStatusSnapshot() {
    const next = new Map();
    state.tasks.forEach((task) => {
      const previous = state.taskStatusSnapshot.get(task.id);
      if (previous && previous !== task.status && task.status === "completed") {
        toast(`已完成: ${task.title}`);
      }
      if (previous && previous !== task.status && task.status === "failed") {
        toast(task.error || "任务处理失败", "error");
      }
      next.set(task.id, task.status);
    });
    state.taskStatusSnapshot = next;
  }

  async function refreshBootstrap({ silent = false } = {}) {
    if (state.refreshing) return;
    state.refreshing = true;
    try {
      const data = await api("/api/bootstrap");
      state.tasks = data.tasks || [];
      state.files = data.files || [];
      state.stats = data.stats || {};
      state.storage = data.storage || {};
      state.paths = data.paths || {};
      state.engine = data.engine || {};
      state.defaults = data.defaults || state.defaults;
      state.authEnabled = Boolean(data.authEnabled);
      if (state.booted) updateStatusSnapshot();
      else state.taskStatusSnapshot = new Map(state.tasks.map((task) => [task.id, task.status]));
      state.booted = true;
      renderAll();
      schedulePoll();
    } catch (error) {
      if (error instanceof AuthError) {
        showAuth();
      } else if (!silent) {
        toast(error.message, "error");
      }
    } finally {
      state.refreshing = false;
    }
  }

  function schedulePoll(immediate = false) {
    if (state.pollTimer) window.clearTimeout(state.pollTimer);
    if (document.hidden || !state.settings.autoRefresh) return;
    const hasActive = state.tasks.some(taskIsActive);
    const delay = immediate ? 350 : hasActive ? 1200 : 4500;
    state.pollTimer = window.setTimeout(async () => {
      if (document.hidden) {
        schedulePoll();
        return;
      }
      await refreshBootstrap({ silent: true });
    }, delay);
  }

  function showAuth(message = "") {
    const dialog = $("#auth-dialog");
    $("#auth-error").textContent = message;
    if (!dialog.open) dialog.showModal();
    $("#auth-token").value = "";
    window.setTimeout(() => $("#auth-token").focus(), 60);
  }

  async function handleAuthSubmit(event) {
    event.preventDefault();
    const token = $("#auth-token").value.trim();
    if (!token) return;
    state.token = token;
    try {
      const data = await api("/api/bootstrap");
      localStorage.setItem("lmd_token", token);
      state.authEnabled = true;
      state.tasks = data.tasks || [];
      state.files = data.files || [];
      state.stats = data.stats || {};
      state.storage = data.storage || {};
      state.paths = data.paths || {};
      state.engine = data.engine || {};
      state.defaults = data.defaults || state.defaults;
      state.booted = true;
      state.taskStatusSnapshot = new Map(state.tasks.map((task) => [task.id, task.status]));
      closeDialog("auth-dialog");
      $("#auth-error").textContent = "";
      renderAll();
      schedulePoll();
    } catch (error) {
      state.token = "";
      $("#auth-error").textContent = error instanceof AuthError ? "令牌不正确" : error.message;
    }
  }

  async function handleTaskAction(action, taskId) {
    const task = state.tasks.find((item) => item.id === taskId);
    if (!task) return;
    try {
      if (action === "cancel") {
        await api(`/api/tasks/${taskId}/cancel`, { method: "POST", body: "{}" });
        toast("已发送停止请求");
      } else if (action === "retry") {
        await api(`/api/tasks/${taskId}/retry`, { method: "POST", body: "{}" });
        state.activeTaskId = taskId;
        toast("任务已重新排队");
      } else if (action === "delete") {
        const completed = task.status === "completed";
        const ok = await askConfirm(
          "删除任务",
          completed ? "任务记录和已下载文件都会被删除。" : "确定删除这条任务记录吗？",
          "删除"
        );
        if (!ok) return;
        await api(`/api/tasks/${taskId}`, {
          method: "DELETE",
          body: JSON.stringify({ deleteFile: completed }),
        });
        if (state.activeTaskId === taskId) {
          state.activeTaskId = "";
          localStorage.removeItem("lmd_active_task");
        }
        toast("任务已删除");
      } else if (action === "copy") {
        await copyText(task.url);
        toast("链接已复制");
      } else if (action === "preview") {
        openPreview({
          name: task.outputName,
          size: findFileSize(task.outputName),
          duration: task.duration,
          resolution: task.resolution,
          format: task.format,
        });
        return;
      }
      await refreshBootstrap({ silent: true });
    } catch (error) {
      if (error instanceof AuthError) showAuth();
      else toast(error.message, "error");
    }
  }

  async function askConfirm(title, message, confirmText = "确认") {
    const dialog = $("#confirm-dialog");
    $("#confirm-title").textContent = title;
    $("#confirm-message").textContent = message;
    $("#confirm-accept").textContent = confirmText;
    dialog.returnValue = "";
    dialog.showModal();
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
    });
  }

  async function copyText(text) {
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch (_) {
        // Fall through for non-secure HTTP contexts.
      }
    }
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.appendChild(textarea);
    textarea.select();
    document.execCommand("copy");
    textarea.remove();
  }

  function openPreview(file) {
    if (!file?.name) return;
    state.selectedFile = file;
    const dialog = $("#preview-dialog");
    $("#preview-title").textContent = file.name;
    $("#preview-meta").textContent = [
      file.resolution,
      file.size ? formatBytes(file.size) : "",
      file.duration ? formatDuration(file.duration) : "",
      file.format?.toUpperCase(),
    ].filter(Boolean).join("  ·  ");
    const video = $("#preview-video");
    video.src = fileStreamUrl(file.name);
    $("#preview-download").href = fileDownloadUrl(file.name);
    $("#preview-download").download = file.name;
    if (!dialog.open) dialog.showModal();
    video.play().catch(() => {});
  }

  async function deleteFile(name) {
    const ok = await askConfirm("删除文件", "文件会从持久化下载目录中移除，此操作无法撤销。", "删除");
    if (!ok) return;
    await api(`/api/files/${encodeURIComponent(name)}`, { method: "DELETE" });
    if (state.selectedFile?.name === name) {
      closeDialog("preview-dialog");
      state.selectedFile = null;
    }
    toast("文件已删除");
    await refreshBootstrap({ silent: true });
  }

  async function inspectLink(button) {
    const payload = collectTaskPayload(true);
    const result = $("#inspect-result");
    button.disabled = true;
    const label = $("span", button);
    const oldText = label.textContent;
    label.textContent = "解析中";
    try {
      const data = await api("/api/inspect", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      const media = data.media || {};
      result.innerHTML = `
        <div class="inspect-result-grid">
          <div><span>画质</span><strong>${escapeHtml(media.resolution || "AUTO")}${media.hdr ? ` · ${escapeHtml(media.hdr)}` : ""}</strong></div>
          <div><span>时长</span><strong>${formatDuration(media.duration)}</strong></div>
          <div><span>来源</span><strong>${escapeHtml(media.sourceType === "hls" || !media.sourceType ? "HLS" : media.site || "网络视频")}</strong></div>
          <div><span>媒体项</span><strong>${Number(media.segmentCount || media.variantCount || 1)}</strong></div>
        </div>`;
      result.hidden = false;
    } catch (error) {
      result.hidden = true;
      if (error instanceof AuthError) showAuth();
      else toast(error.message, "error");
    } finally {
      button.disabled = false;
      label.textContent = oldText;
    }
  }

  function wireEvents() {
    $$("[data-view-target]").forEach((button) => {
      button.addEventListener("click", (event) => {
        event.preventDefault();
        setView(button.dataset.viewTarget);
      });
    });

    $("#theme-toggle").addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      applyTheme(next);
    });

    $("#open-task-dialog").addEventListener("click", () => openTaskDialog($("#quick-url").value.trim()));
    $("#quick-options").addEventListener("click", () => openTaskDialog($("#quick-url").value.trim()));
    $$("[data-close-dialog]").forEach((button) => {
      button.addEventListener("click", () => closeDialog(button.dataset.closeDialog));
    });

    $("#quick-url").addEventListener("input", (event) => {
      event.target.closest(".capture-field").classList.toggle("has-value", Boolean(event.target.value));
    });
    $("#capture-clear").addEventListener("click", () => {
      setCaptureValue("");
      $("#quick-url").focus();
    });
    $("#quick-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const submit = $(".capture-submit", event.currentTarget);
      try {
        await createTask(collectTaskPayload(false), submit);
      } catch (error) {
        if (error instanceof AuthError) showAuth();
        else toast(error.message, "error");
      }
    });

    $("#task-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      try {
        await createTask(collectTaskPayload(true), $("#dialog-submit"));
      } catch (error) {
        if (error instanceof AuthError) showAuth();
        else toast(error.message, "error");
      }
    });
    $("#dialog-concurrency").addEventListener("input", (event) => {
      $("#dialog-concurrency-output").textContent = event.target.value;
    });
    $("#inspect-button").addEventListener("click", (event) => {
      inspectLink(event.currentTarget);
    });

    $("#task-filters").addEventListener("click", (event) => {
      const button = event.target.closest("[data-filter]");
      if (!button) return;
      state.taskFilter = button.dataset.filter;
      $$("#task-filters button").forEach((node) => node.classList.toggle("is-active", node === button));
      renderTasks();
    });
    $("#task-search").addEventListener("input", (event) => {
      state.taskSearch = event.target.value.trim();
      renderTasks();
    });
    $("#task-list").addEventListener("click", async (event) => {
      const actionButton = event.target.closest("[data-task-action]");
      if (actionButton) {
        event.stopPropagation();
        await handleTaskAction(actionButton.dataset.taskAction, actionButton.dataset.taskId);
        return;
      }
      const row = event.target.closest("[data-task-id]");
      if (!row) return;
      state.activeTaskId = row.dataset.taskId;
      localStorage.setItem("lmd_active_task", state.activeTaskId);
      renderTasks();
      renderDetail();
    });
    $("#task-list").addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      const row = event.target.closest("[data-task-id]");
      if (!row || event.target.closest("button")) return;
      event.preventDefault();
      state.activeTaskId = row.dataset.taskId;
      localStorage.setItem("lmd_active_task", state.activeTaskId);
      renderTasks();
      renderDetail();
    });
    $("#detail-panel").addEventListener("click", async (event) => {
      const button = event.target.closest("[data-detail-action]");
      if (!button) return;
      await handleTaskAction(button.dataset.detailAction, button.dataset.taskId);
    });

    $("#file-search").addEventListener("input", (event) => {
      state.fileSearch = event.target.value.trim();
      renderFiles();
    });
    $("#refresh-files").addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        const data = await api("/api/files");
        state.files = data.files || [];
        renderFiles();
        renderStats();
        toast("媒体库已刷新");
      } catch (error) {
        if (error instanceof AuthError) showAuth();
        else toast(error.message, "error");
      } finally {
        button.disabled = false;
      }
    });
    $("#file-grid").addEventListener("click", async (event) => {
      const tile = event.target.closest("[data-file-name]");
      if (!tile) return;
      const file = state.files.find((item) => item.name === tile.dataset.fileName);
      if (!file) return;
      if (event.target.closest('[data-file-action="delete"]')) {
        try {
          await deleteFile(file.name);
        } catch (error) {
          if (error instanceof AuthError) showAuth();
          else toast(error.message, "error");
        }
        return;
      }
      if (event.target.closest('[data-file-action="preview"]')) openPreview(file);
    });

    $("#preview-delete").addEventListener("click", async () => {
      if (!state.selectedFile) return;
      try {
        await deleteFile(state.selectedFile.name);
      } catch (error) {
        if (error instanceof AuthError) showAuth();
        else toast(error.message, "error");
      }
    });
    $("#preview-dialog").addEventListener("close", () => {
      const video = $("#preview-video");
      video.pause();
      video.removeAttribute("src");
      video.load();
      state.selectedFile = null;
    });

    $("#default-quality").addEventListener("change", (event) => {
      state.settings.quality = event.target.value;
      persistSettings();
      renderStats();
    });
    $("#default-format").addEventListener("change", (event) => {
      state.settings.format = event.target.value;
      persistSettings();
    });
    $("#default-concurrency").addEventListener("input", (event) => {
      state.settings.concurrency = clamp(Number(event.target.value || 8), 1, 32);
      event.target.value = state.settings.concurrency;
      persistSettings();
      renderStats();
    });
    $$("[data-step-target]").forEach((button) => {
      button.addEventListener("click", () => {
        const input = document.getElementById(button.dataset.stepTarget);
        input.value = clamp(Number(input.value || 8) + Number(button.dataset.delta), 1, 32);
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
    });
    $("#auto-refresh").addEventListener("change", (event) => {
      state.settings.autoRefresh = event.target.checked;
      persistSettings();
      schedulePoll(true);
    });
    $("#theme-choice").addEventListener("click", (event) => {
      const button = event.target.closest("[data-theme-choice]");
      if (button) applyTheme(button.dataset.themeChoice);
    });
    $("#refresh-engine").addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        const data = await api("/api/system");
        state.engine = data.engine || {};
        state.storage = data.storage || {};
        renderEngine();
        renderStats();
        toast("引擎状态已更新");
      } catch (error) {
        if (error instanceof AuthError) showAuth();
        else toast(error.message, "error");
      } finally {
        button.disabled = false;
      }
    });

    $("#auth-form").addEventListener("submit", handleAuthSubmit);
    document.addEventListener("visibilitychange", () => schedulePoll(document.hidden));
    window.addEventListener("beforeunload", () => {
      if (state.pollTimer) window.clearTimeout(state.pollTimer);
    });
  }

  function init() {
    applyTheme(initialTheme());
    $("#today-label").textContent = new Intl.DateTimeFormat("zh-CN", {
      month: "long",
      day: "numeric",
      weekday: "short",
    }).format(new Date());
    wireEvents();
    renderSettings();
    refreshBootstrap();
  }

  init();
})();

