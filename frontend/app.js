/* Super-agent V1 console — plain JS, no framework, no router.
 *
 * Views in one page: the event list, one event's detail, persona versions,
 * memories, chat and accounts. The two things that must never happen:
 *   - a poll that spins forever after a task has failed, and
 *   - an API error that is swallowed instead of shown.
 * Identity comes from the server's login session; no id is typed by hand.
 */
(function () {
  "use strict";

  const SOURCE_KEY = "super-agent:source-id";
  const EVENTS_FILTER_KEY = "super-agent:events-filter";
  const POLL_MS = 2000;
  const CANDIDATE_WAIT_MS = 90 * 1000; // stop waiting for candidates after 90s
  const PERSONA_WAIT_MS = 10 * 60 * 1000; // stop polling a distillation after 10min
  const EVENT_POLL_MAX_MS = 15 * 60 * 1000; // stop watching a stuck event after 15min

  // Same-origin by default (the backend serves frontend/). A dev server on
  // another port can point at the API with ?api=http://host:port.
  const query = new URLSearchParams(window.location.search);
  const API_BASE = (query.get("api") || "").replace(/\/+$/, "");

  const EVENT_STATUS = {
    received: { label: "待分析", cls: "pending" },
    analyzing: { label: "分析中", cls: "working" },
    ready: { label: "已分析", cls: "done" },
    analysis_failed: { label: "分析失败", cls: "failed" },
  };
  const VERSION_STATUS = {
    building: { label: "构建中", cls: "building" },
    ready: { label: "就绪", cls: "ready" },
    failed: { label: "失败", cls: "failed" },
  };
  const ACTION_LABEL = {
    accepted: "确认",
    edited: "已修改",
    rejected: "拒绝",
    regenerated: "重新生成",
  };
  const ACTIVE_EVENT_STATUSES = new Set(["received", "analyzing"]);

  const state = {
    userId: "",
    email: "",
    view: "events",
    detailEventId: null,
    timers: { events: null, detail: null, persona: null, chat: null },
    pollStarted: { events: null, detail: null, persona: null, chat: null }, // cap long polls
    busy: { events: false, detail: false, persona: false },
    candidateToken: 0, // bumping this cancels an in-flight candidate poll
    personaWait: null, // { started, taskId, versionId, fingerprint }
    feedback: new Map(), // candidateId -> recorded action
    lastRequestIds: new Map(), // eventId -> latest generation request_id
    expandedVersions: new Set(),
    versionDetailHtml: new Map(),
    usageMonth: null, // { year, month } — UTC month shown in the usage panel
    eventsQuery: "",
    eventsDays: 0,
    eventsStatus: "",
    chat: { key: null, display: null, isGroup: false, platform: null },
    conversations: [],
    //: Our own sent messages for the open thread, fetched alongside the
    //: received ones. Kept on state so a re-render keeps both halves.
    outbound: [],
    chatFilter: "",
    memoryIndex: null, // id -> content, fetched lazily for candidates
  };

  // Filters survive a reload; a page that forgets what you were looking at
  // makes you redo the search every time.
  try {
    const savedFilter = JSON.parse(readSaved(EVENTS_FILTER_KEY) || "{}");
    if (savedFilter && typeof savedFilter === "object") {
      state.eventsQuery = String(savedFilter.q || "");
      state.eventsDays = Number(savedFilter.days) || 0;
      state.eventsStatus = String(savedFilter.status || "");
    }
  } catch (_) {
    /* a corrupt entry just means default filters */
  }

  /* ---------- tiny helpers ---------- */

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  function esc(value) {
    return String(value == null ? "" : value).replace(
      /[&<>"']/g,
      (c) =>
        ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
    );
  }

  function readSaved(key) {
    try {
      return (localStorage.getItem(key) || "").trim();
    } catch (_) {
      return "";
    }
  }

  function writeSaved(key, value) {
    try {
      if (value) localStorage.setItem(key, value);
      else localStorage.removeItem(key);
    } catch (_) {
      /* private mode: the id just won't persist */
    }
  }

  function fmtTime(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString("zh-CN", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  function elapsedSince(value) {
    if (!value) return null;
    const started = new Date(value).getTime();
    if (Number.isNaN(started)) return null;
    return Math.max(0, Math.round((Date.now() - started) / 1000));
  }

  function fmtSeconds(total) {
    if (total == null) return "—";
    if (total < 60) return total + " 秒";
    const m = Math.floor(total / 60);
    const s = total % 60;
    return s ? `${m} 分 ${s} 秒` : `${m} 分`;
  }

  /* ---------- banner + inline messages ---------- */

  let bannerTimer = null;

  function showBanner(message, kind, autoHide) {
    const el = $("#banner");
    if (!el) return;
    el.hidden = false;
    el.dataset.kind = kind || "info";
    el.innerHTML = '<span class="banner-text"></span><button type="button" aria-label="关闭">×</button>';
    el.querySelector(".banner-text").textContent = message;
    el.querySelector("button").addEventListener("click", clearBanner);
    if (bannerTimer) clearTimeout(bannerTimer);
    if (autoHide !== false) {
      bannerTimer = setTimeout(clearBanner, 6500);
    }
  }

  function clearBanner() {
    const el = $("#banner");
    if (el) {
      el.hidden = true;
      el.textContent = "";
      el.removeAttribute("data-kind");
    }
    if (bannerTimer) {
      clearTimeout(bannerTimer);
      bannerTimer = null;
    }
  }

  function setMsg(id, text, kind) {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = text || "";
    el.dataset.kind = kind || "info";
  }

  function setIndicator(id, text) {
    const el = document.getElementById(id);
    if (!el) return;
    el.innerHTML = text ? '<span class="spin"></span> ' + esc(text) : "";
  }

  /* ---------- timers (polling never runs unlimited) ---------- */

  function startTimer(name, fn, ms, indicatorId) {
    if (state.timers[name]) return;
    if (indicatorId) setIndicator(indicatorId, "自动刷新中…");
    state.timers[name] = setInterval(fn, ms);
  }

  function stopTimer(name, indicatorId) {
    if (state.timers[name]) {
      clearInterval(state.timers[name]);
      state.timers[name] = null;
    }
    if (indicatorId) setIndicator(indicatorId, "");
  }

  function stopAllTimers() {
    stopTimer("events", "events-poll");
    stopTimer("detail", "detail-poll");
    stopTimer("persona", "persona-poll");
    stopTimer("chat", "chat-poll");
    state.candidateToken += 1;
    state.pollStarted.events = null;
    state.pollStarted.detail = null;
    state.pollStarted.persona = null;
    state.pollStarted.chat = null;
  }

  /* ---------- HTTP ---------- */

  async function api(path, options) {
    options = options || {};
    const init = { method: options.method || "GET", headers: {} };
    if (options.json !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.json);
    }
    if (options.form !== undefined) {
      init.body = options.form;
    }

    let response;
    try {
      response = await fetch(API_BASE + path, init);
    } catch (err) {
      throw new Error("无法连接后端：" + err.message);
    }

    if (!response.ok) {
      let detail = "";
      try {
        const data = await response.json();
        detail = data && data.detail !== undefined ? data.detail : data;
      } catch (_) {
        try {
          detail = await response.text();
        } catch (__) {
          detail = "";
        }
      }
      if (Array.isArray(detail)) {
        detail = detail.map((d) => d.msg || JSON.stringify(d)).join("；");
      } else if (detail && typeof detail === "object") {
        detail = JSON.stringify(detail);
      }
      const error = new Error(
        "HTTP " + response.status + (detail ? "：" + detail : "")
      );
      error.status = response.status;
      throw error;
    }

    if (response.status === 204) return null;
    const text = await response.text();
    return text ? JSON.parse(text) : null;
  }

  /* ---------- session gate ---------- */

  // Every action funnels through this: no call is made without a session.
  function requireUserId() {
    if (state.userId) return state.userId;
    showBanner("请先登录，再操作。", "error", false);
    return null;
  }

  /* ---------- view shell ---------- */

  function render() {
    const app = $("#app");
    if (!app) return;
    if (!state.userId) {
      app.innerHTML =
        '<section class="panel"><div class="empty">请先登录。</div></section>';
      return;
    }
    if (state.view === "persona") {
      renderPersonaView();
      return;
    }
    if (state.view === "memories") {
      renderMemoriesView();
      return;
    }
    if (state.view === "chat") {
      renderChatView();
      return;
    }
    if (state.view === "contacts") {
      renderContactsView();
      return;
    }
    if (state.view === "assets") {
      renderAssetsView();
      return;
    }
    if (state.view === "evaluation") {
      renderEvaluationView();
      return;
    }
    if (state.view === "channels") {
      renderChannelsView();
      return;
    }
    if (state.view === "account") {
      renderAccountView();
      return;
    }
    if (state.detailEventId != null) {
      renderDetailView();
      return;
    }
    renderEventsView();
  }

  function switchView(view) {
    if (view === state.view && state.detailEventId == null) return;
    stopAllTimers();
    state.view = view;
    state.detailEventId = null;
    $$(".tab").forEach((tab) =>
      tab.classList.toggle("active", tab.dataset.view === view)
    );
    render();
  }


  /* ---------- channels view ---------- */

  var CHANNEL_FIELDS = {
    telegram: [
      { name: "bot_token", label: "Bot Token", secret: true,
        hint: "BotFather 给的完整 token，形如 123456:AAH…" },
      { name: "secret_token", label: "Webhook Secret", secret: true,
        hint: "setWebhook 时用的 secret_token，用来验签" },
    ],
    whatsapp: [
      { name: "phone_number_id", label: "Phone Number ID", secret: false,
        hint: "Meta 后台的号码 ID（不是手机号）" },
      { name: "wa_credential", label: "Access Token", secret: true,
        hint: "系统用户永久 token 或临时 token" },
      { name: "app_secret", label: "App Secret", secret: true,
        hint: "App 设置页的密钥，用来验签" },
      { name: "verify_token", label: "Verify Token", secret: true,
        hint: "你自己定的字符串，订阅时填同一个" },
    ],
    facebook: [
      { name: "page_credential", label: "Page Access Token", secret: true,
        hint: "主页的访问 token" },
      { name: "app_secret", label: "App Secret", secret: true,
        hint: "App 设置页的密钥，用来验签" },
      { name: "verify_token", label: "Verify Token", secret: true,
        hint: "你自己定的字符串，订阅时填同一个" },
    ],
  };

  var PLATFORM_LABEL = {
    telegram: "Telegram",
    whatsapp: "WhatsApp",
    facebook: "Messenger",
  };

  function renderChannelsView() {
    stopAllTimers();
    $("#app").innerHTML =
      '<section class="panel">' +
      '<div class="panel-head"><h2>接入</h2>' +
      '<span class="sub">每个账号可以接入自己的机器人；没配的继续用服务器上的全局值</span>' +
      '<button id="channels-refresh" class="btn small" type="button">刷新</button></div>' +
      '<p class="hint">密钥只在保存时提交一次，之后只显示后四位。' +
      "「验证」会真的调用平台接口，告诉你连的是哪个机器人，而不是只回一句“已保存”。</p>" +
      '<div id="channels-body"><div class="empty">读取中…</div></div>' +
      "</section>" +
      renderModelBlock();

    $("#channels-refresh").addEventListener("click", loadChannels);
    $("#model-refresh").addEventListener("click", loadModelSection);
    loadChannels();
    loadModelSection();
  }

  async function loadChannels() {
    if (!requireUserId()) return;
    const box = $("#channels-body");
    if (!box) return;
    let rows;
    try {
      rows = await api("/api/channels?user_id=" + encodeURIComponent(state.userId));
    } catch (err) {
      box.innerHTML =
        '<div class="usage-error">读取失败：' + esc(err.message) + "</div>";
      return;
    }
    box.innerHTML = rows.map(renderChannelCard).join("");
    rows.forEach(function (c) {
      bindChannelCard(c);
    });
  }

  function renderChannelCard(c) {
    const platform = c.platform;
    const label = PLATFORM_LABEL[platform] || platform;
    const sourceText =
      c.source === "database" ? "使用这里保存的配置"
      : c.source === "env" ? "使用服务器全局配置"
      : "未配置";
    const statusText = c.configured ? "可用" : "不可用";
    const verified = c.verified_at
      ? (c.last_verify_ok ? "上次验证成功" : "上次验证失败") +
        " · " + esc(fmtTime(c.verified_at)) +
        (c.last_verify_detail ? " · " + esc(c.last_verify_detail) : "")
      : "还没有验证过";

    const fields = (CHANNEL_FIELDS[platform] || [])
      .map(function (f) {
        const stored = c[f.name + "_set"] || c[f.name];
        const hintValue = c[f.name + "_hint"] || (typeof c[f.name] === "string" ? c[f.name] : null);
        return (
          '<div class="field"><label for="ch-' + esc(platform) + "-" + esc(f.name) + '">' +
          esc(f.label) +
          (stored ? ' <span class="event-meta">（已保存：' + esc(hintValue || "已设置") + "）</span>" : "") +
          "</label>" +
          '<input id="ch-' + esc(platform) + "-" + esc(f.name) + '" type="' +
          (f.secret ? "password" : "text") +
          '" autocomplete="off" placeholder="' + esc(stored ? "留空表示不修改" : f.hint) + '" />' +
          "</div>"
        );
      })
      .join("");

    return (
      '<article class="version" data-channel="' + esc(platform) + '">' +
      '<div class="version-head">' +
      '<span class="version-title">' + esc(label) + "</span>" +
      '<span class="badge ' + (c.configured ? "active" : "") + '">' + statusText + "</span>" +
      '<span class="event-meta">' + esc(sourceText) + "</span>" +
      "</div>" +
      '<div class="version-meta"><span>' + verified + "</span></div>" +
      '<div class="row">' + fields + "</div>" +
      '<div class="action-bar">' +
      '<button class="btn primary" type="button" data-ch-save="' + esc(platform) + '">保存</button>' +
      '<button class="btn" type="button" data-ch-verify="' + esc(platform) + '">验证</button>' +
      (c.enabled === false
        ? '<button class="btn" type="button" data-ch-enable="' + esc(platform) + '">启用</button>'
        : c.enabled === true
        ? '<button class="btn ghost danger" type="button" data-ch-disable="' + esc(platform) + '">停用</button>'
        : "") +
      '<span class="msg" id="ch-' + esc(platform) + '-msg"></span>' +
      "</div>" +
      "</article>"
    );
  }

  function bindChannelCard(c) {
    const platform = c.platform;
    const save = $('[data-ch-save="' + platform + '"]');
    const verify = $('[data-ch-verify="' + platform + '"]');
    if (save) save.addEventListener("click", function () { saveChannel(platform); });
    // Verify and enable save what is on screen first. An operator who typed a
    // token and pressed "验证" meant to test what they typed, not whatever was
    // stored before — and the form gives no sign that those two buttons
    // discard the box contents.
    if (verify) {
      verify.addEventListener("click", async function () {
        if (await saveChannel(platform, { quiet: true })) verifyChannel(platform);
      });
    }
    const enable = $('[data-ch-enable="' + platform + '"]');
    if (enable) {
      enable.addEventListener("click", async function () {
        if (await saveChannel(platform, { quiet: true })) setChannelEnabled(platform, true);
      });
    }
    const disable = $('[data-ch-disable="' + platform + '"]');
    if (disable) disable.addEventListener("click", function () { setChannelEnabled(platform, false); });
  }

  async function saveChannel(platform, opts) {
    if (!requireUserId()) return false;
    const quiet = opts && opts.quiet;
    const body = { user_id: Number(state.userId), platform: platform };
    (CHANNEL_FIELDS[platform] || []).forEach(function (f) {
      const input = $("#ch-" + platform + "-" + f.name);
      if (!input) return;
      const value = input.value.trim();
      // An empty box means "leave what is stored alone" — that is what makes
      // saving a toggle, or re-saving the form, unable to wipe a token.
      if (value) body[f.name] = value;
    });

    const existing = await channelsCurrent();
    const found = existing.find(function (c) { return c.platform === platform; });
    const method = found && found.source === "database" ? "PATCH" : "POST";
    const path = method === "PATCH"
      ? "/api/channels/" + platform + "?user_id=" + encodeURIComponent(state.userId)
      : "/api/channels?user_id=" + encodeURIComponent(state.userId);

    try {
      await api(path, { method: method, json: body });
      if (!quiet) {
        setMsg("ch-" + platform + "-msg", "已保存。建议点「验证」确认能连上。", "success");
        loadChannels();
      }
      return true;
    } catch (err) {
      setMsg("ch-" + platform + "-msg", "保存失败：" + err.message, "error");
      return false;
    }
  }

  async function channelsCurrent() {
    try {
      return await api("/api/channels?user_id=" + encodeURIComponent(state.userId));
    } catch (_) {
      return [];
    }
  }

  async function verifyChannel(platform) {
    if (!requireUserId()) return;
    setMsg("ch-" + platform + "-msg", "验证中…", "info");
    try {
      const result = await api(
        "/api/channels/" + platform + "/verify?user_id=" + encodeURIComponent(state.userId),
        { method: "POST" }
      );
      setMsg(
        "ch-" + platform + "-msg",
        (result.ok ? "✓ " : "✗ ") + result.detail,
        result.ok ? "success" : "error"
      );
      // The card reloads so the stored verification time matches the message.
      setTimeout(loadChannels, 1200);
    } catch (err) {
      setMsg("ch-" + platform + "-msg", "验证失败：" + err.message, "error");
    }
  }

  async function setChannelEnabled(platform, enabled) {
    if (!requireUserId()) return;
    try {
      await api(
        "/api/channels/" + platform + "?user_id=" + encodeURIComponent(state.userId),
        { method: "PATCH", json: { user_id: Number(state.userId), enabled: enabled } }
      );
      loadChannels();
    } catch (err) {
      showBanner("操作失败：" + err.message, "error", false);
    }
  }


  function renderModelBlock() {
    return (
      '<section class="panel" id="model-panel">' +
      '<div class="panel-head"><h2>模型</h2>' +
      '<span class="sub">这个账号用哪个模型；没配就用服务器上的全局模型</span>' +
      '<button id="model-refresh" class="btn small" type="button">刷新</button></div>' +
      '<p class="hint">填 OpenAI 兼容的地址（例如 https://api.deepseek.com/v1）。' +
      "「验证」会真的发一次一个 token 的请求——能连通不等于能回答，所以要真发。</p>" +
      '<div id="model-body"><div class="empty">读取中…</div></div>' +
      "</section>"
    );
  }

  async function loadModelSection() {
    const box = $("#model-body");
    if (!box) return;
    let data;
    try {
      data = await api("/api/models?user_id=" + encodeURIComponent(state.userId));
    } catch (err) {
      box.innerHTML =
        '<div class="usage-error">读取失败：' + esc(err.message) + "</div>";
      return;
    }

    const sourceText =
      data.source === "database" ? "使用这里保存的模型"
      : data.source === "env" ? "使用服务器全局模型"
      : "未配置";
    const rows = (data.configs || [])
      .map(function (c) {
        return (
          '<div class="version">' +
          '<div class="version-head">' +
          '<span class="version-title">' + esc(c.label) + "</span>" +
          (c.is_default ? '<span class="badge active">默认</span>' : "") +
          '<span class="event-meta">' + esc(c.model) + "</span>" +
          "</div>" +
          '<div class="version-meta"><span>' + esc(c.base_url) + "</span>" +
          "<span>" + (c.api_key_set ? "密钥已保存 " + esc(c.api_key_hint || "") : "无密钥") +
          "</span></div>" +
          '<div class="action-bar">' +
          (c.is_default ? "" :
            '<button class="btn small" type="button" data-model-default="' + c.id + '">设为默认</button>') +
          '<button class="btn small" type="button" data-model-verify="' + c.id + '">验证</button>' +
          '<button class="btn small danger" type="button" data-model-delete="' + c.id +
          '" data-label="' + esc(c.label) + '">删除</button>' +
          '<span class="msg" id="model-msg-' + c.id + '"></span>' +
          "</div></div>"
        );
      })
      .join("");

    box.innerHTML =
      '<div class="version-meta" style="margin-bottom:10px"><span>' +
      esc(sourceText) +
      (data.model ? " · " + esc(data.model) : "") +
      "</span></div>" +
      (rows || '<div class="empty">还没有保存过模型配置。</div>') +
      '<div class="row">' +
      '<div class="field"><label for="model-label">名字</label>' +
      '<input id="model-label" type="text" placeholder="例如 我的 DeepSeek" /></div>' +
      '<div class="field"><label for="model-base">接口地址</label>' +
      '<input id="model-base" type="text" placeholder="https://api.deepseek.com/v1" /></div>' +
      '<div class="field"><label for="model-name">模型名</label>' +
      '<input id="model-name" type="text" placeholder="deepseek-flash" /></div>' +
      '<div class="field"><label for="model-key">API Key（本地模型可空）</label>' +
      '<input id="model-key" type="password" autocomplete="off" /></div>' +
      '<div class="field"><label for="model-max">最大输出 tokens（可空）</label>' +
      '<input id="model-max" type="number" min="1" step="1" /></div>' +
      '<button id="model-save" class="btn primary" type="button">保存并设为默认</button>' +
      '<span id="model-msg" class="msg"></span>' +
      "</div>";

    $("#model-save").addEventListener("click", saveModel);
    box.querySelectorAll("[data-model-verify]").forEach(function (b) {
      b.addEventListener("click", function () {
        verifyModel(Number(b.dataset.modelVerify));
      });
    });
    box.querySelectorAll("[data-model-default]").forEach(function (b) {
      b.addEventListener("click", function () {
        setDefaultModel(Number(b.dataset.modelDefault));
      });
    });
    box.querySelectorAll("[data-model-delete]").forEach(function (b) {
      b.addEventListener("click", function () {
        deleteModel(Number(b.dataset.modelDelete), b.dataset.label);
      });
    });
  }

  async function saveModel() {
    if (!requireUserId()) return;
    const body = {
      user_id: Number(state.userId),
      label: ($("#model-label").value || "default").trim(),
      base_url: $("#model-base").value.trim(),
      model: $("#model-name").value.trim(),
      is_default: true,
    };
    const key = $("#model-key").value.trim();
    if (key) body.api_credential = key;
    const maxRaw = $("#model-max").value.trim();
    if (maxRaw) body.max_tokens = Number(maxRaw);

    if (!body.base_url || !body.model) {
      setMsg("model-msg", "接口地址和模型名都要填。", "error");
      return;
    }
    try {
      await api("/api/models?user_id=" + encodeURIComponent(state.userId), {
        method: "POST",
        json: body,
      });
      setMsg("model-msg", "已保存。建议点「验证」确认能连上。", "success");
      $("#model-key").value = "";
      loadModelSection();
    } catch (err) {
      setMsg(
        "model-msg",
        err.status === 409 ? "同名配置已存在，换个名字。" : "保存失败：" + err.message,
        "error"
      );
    }
  }

  async function verifyModel(id) {
    if (!requireUserId()) return;
    setMsg("model-msg-" + id, "验证中…", "info");
    try {
      const result = await api(
        "/api/models/" + id + "/verify?user_id=" + encodeURIComponent(state.userId),
        { method: "POST" }
      );
      setMsg(
        "model-msg-" + id,
        (result.ok ? "✓ " : "✗ ") + result.detail,
        result.ok ? "success" : "error"
      );
    } catch (err) {
      setMsg("model-msg-" + id, "验证失败：" + err.message, "error");
    }
  }

  async function setDefaultModel(id) {
    if (!requireUserId()) return;
    try {
      await api(
        "/api/models/" + id + "?user_id=" + encodeURIComponent(state.userId),
        { method: "PATCH", json: { user_id: Number(state.userId), is_default: true } }
      );
      loadModelSection();
    } catch (err) {
      showBanner("设置失败：" + err.message, "error", false);
    }
  }

  async function deleteModel(id, label) {
    if (!window.confirm("删除模型配置「" + label + "」？删掉后会回到服务器全局模型。")) {
      return;
    }
    try {
      await api(
        "/api/models/" + id + "?user_id=" + encodeURIComponent(state.userId),
        { method: "DELETE" }
      );
      loadModelSection();
    } catch (err) {
      showBanner("删除失败：" + err.message, "error", false);
    }
  }


  // The original file, when the message had one. A photo whose OCR found
  // nothing is still worth looking at, which is why this renders off
  // ``has_media`` rather than off whether any text came out.
  function mediaHtml(event, opts) {
    if (!event.has_media) return "";
    // Our own messages have their own media route: the bytes belong to an
    // outbound row, not to an event, and the event route would 404 on it.
    const src =
      event.direction === "out"
        ? "/api/conversations/outbound/" + event.id + "/media?user_id=" +
          encodeURIComponent(state.userId)
        : "/api/events/" + event.id + "/media?user_id=" +
          encodeURIComponent(state.userId);
    const type = event.media_type || "";
    if (type.indexOf("video/") === 0) {
      return '<video class="event-media" controls preload="metadata" src="' +
        src + '"></video>';
    }
    if (type.indexOf("audio/") === 0) {
      return '<audio class="event-media" controls preload="metadata" src="' +
        src + '"></audio>';
    }
    if (type.indexOf("image/") === 0) {
      const small = opts && opts.small;
      return '<a href="' + src + '" target="_blank" rel="noopener">' +
        '<img class="event-media' + (small ? " small" : "") +
        '" loading="lazy" src="' + src + '" alt="图片消息" /></a>';
    }
    return '<a class="btn small" href="' + src + '" target="_blank" rel="noopener">' +
      "查看原文件</a>";
  }


  /* ---------- evaluation view ---------- */

  var SAMPLE_LABEL = {
    none: "还没有人评过，暂时没有比率可看",
    insufficient: "样本太少，比率只作参考",
    ok: "",
  };

  function renderEvaluationView() {
    stopAllTimers();
    $("#app").innerHTML =
      '<section class="panel">' +
      '<div class="panel-head"><h2>回复质量</h2>' +
      '<span class="sub">只看你对草稿的处理：接受、修改、拒绝</span>' +
      '<button id="eval-refresh" class="btn small" type="button">刷新</button></div>' +
      '<p class="hint">这些数字回答的是「生成出来的回复到底有没有用」。' +
      "没被打开过的草稿单独统计，不会算成拒绝，也不会算成接受。</p>" +
      '<div class="row">' +
      '<div class="field"><label for="eval-days">统计最近</label>' +
      '<select id="eval-days">' +
      '<option value="7">7 天</option>' +
      '<option value="30" selected>30 天</option>' +
      '<option value="90">90 天</option>' +
      '<option value="365">一年</option>' +
      "</select></div></div>" +
      '<div id="eval-body"><div class="empty">读取中…</div></div>' +
      "</section>";

    $("#eval-refresh").addEventListener("click", loadEvaluation);
    $("#eval-days").addEventListener("change", loadEvaluation);
    loadEvaluation();
  }

  async function loadEvaluation() {
    if (!requireUserId()) return;
    const box = $("#eval-body");
    if (!box) return;
    const days = $("#eval-days") ? $("#eval-days").value : "30";
    let m;
    try {
      m = await api(
        "/api/evaluation/replies?user_id=" +
          encodeURIComponent(state.userId) +
          "&days=" + encodeURIComponent(days)
      );
    } catch (err) {
      box.innerHTML = '<div class="usage-error">读取失败：' + esc(err.message) + "</div>";
      return;
    }

    function pct(v) {
      return v === null || v === undefined ? "—" : (v * 100).toFixed(0) + "%";
    }

    const label = SAMPLE_LABEL[m.sample] || "";
    box.innerHTML =
      (label ? '<p class="hint">' + esc(label) + "</p>" : "") +
      '<dl class="kv">' +
      "<dt>已评估</dt><dd>" + esc(m.judged) + " 条（另有 " +
      esc(m.unreviewed) + " 条没人评）</dd>" +
      "<dt>接受率</dt><dd>" + pct(m.rate_accepted) + "（" + esc(m.accepted) + " 条直接用了）</dd>" +
      "<dt>修改率</dt><dd>" + pct(m.rate_edited) + "（" + esc(m.edited) + " 条改了后用）</dd>" +
      "<dt>拒绝率</dt><dd>" + pct(m.rate_rejected) + "（" + esc(m.rejected) + " 条弃用）</dd>" +
      "<dt>要求重生成</dt><dd>" + esc(m.regenerated) + " 次（不计入比率）</dd>" +
      "</dl>" +
      '<p class="hint">修改率高通常说明「语气对了但话不对」，是要调提示词，不是换模型。</p>';
  }


  /* ---------- image library view ---------- */

  function renderAssetsView() {
    stopAllTimers();
    $("#app").innerHTML =
      '<section class="panel">' +
      '<div class="panel-head"><h2>图库</h2>' +
      '<span class="sub">只有你上传并写清描述的图，AI 才可能发出去</span>' +
      '<button id="assets-refresh" class="btn small" type="button">刷新</button></div>' +
      '<p class="hint">消息明确要图（要链接、要单号、要流程）且这里有对得上的图时，' +
      "AI 才可能附图。描述写清楚它是什么，模型靠它判断。</p>" +
      '<div class="row">' +
      '<div class="field"><label for="asset-desc">描述（必填）</label>' +
      '<input id="asset-desc" type="text" placeholder="例如 发货单模板 / 退款流程图" /></div>' +
      '<div class="field"><label for="asset-file">图片（JPG/PNG/WebP，≤10MB）</label>' +
      '<input id="asset-file" type="file" accept="image/jpeg,image/png,image/webp" /></div>' +
      '<button id="asset-upload" class="btn primary" type="button">上传</button>' +
      '<span id="asset-msg" class="msg"></span>' +
      "</div></section>" +
      '<section class="panel"><div id="assets-body"><div class="empty">加载中…</div></div></section>';

    $("#assets-refresh").addEventListener("click", loadAssets);
    $("#asset-upload").addEventListener("click", uploadAsset);
    loadAssets();
  }

  async function uploadAsset() {
    if (!requireUserId()) return;
    const desc = $("#asset-desc").value.trim();
    const fileInput = $("#asset-file");
    if (!desc) {
      setMsg("asset-msg", "描述不能为空。", "error");
      return;
    }
    if (!fileInput.files.length) {
      setMsg("asset-msg", "请选择一张图片。", "error");
      return;
    }
    const form = new FormData();
    form.append("user_id", state.userId);
    form.append("description", desc);
    form.append("file", fileInput.files[0]);

    const button = $("#asset-upload");
    button.disabled = true;
    try {
      await api("/api/image-assets", { method: "POST", form: form });
      setMsg("asset-msg", "已上传。", "success");
      $("#asset-desc").value = "";
      fileInput.value = "";
      loadAssets();
    } catch (err) {
      setMsg("asset-msg", "上传失败：" + err.message, "error");
    } finally {
      button.disabled = false;
    }
  }

  async function loadAssets() {
    if (!requireUserId()) return;
    const box = $("#assets-body");
    if (!box) return;
    let rows;
    try {
      rows = await api(
        "/api/image-assets?user_id=" + encodeURIComponent(state.userId)
      );
    } catch (err) {
      box.innerHTML = '<div class="usage-error">读取失败：' + esc(err.message) + "</div>";
      return;
    }
    if (!rows.length) {
      box.innerHTML = '<div class="empty">图库是空的。上传一张，AI 才有图可选。</div>';
      return;
    }
    box.innerHTML =
      '<div class="asset-grid">' +
      rows
        .map(function (a) {
          const src =
            a.url + "?user_id=" + encodeURIComponent(state.userId);
          return (
            '<div class="asset-card">' +
            '<img class="asset-thumb" loading="lazy" src="' + src +
            '" alt="' + esc(a.description || "未描述") + '" />' +
            '<div class="asset-desc">' + esc(a.description || "（无描述，不会被选中）") + "</div>" +
            '<div class="asset-actions">' +
            (a.enabled ? "" :
              '<span class="badge">已停用</span>') +
            '<button class="btn small" type="button" data-asset-edit="' + a.id +
            '" data-desc="' + esc(a.description || "") + '">改描述</button>' +
            '<button class="btn small" type="button" data-asset-toggle="' + a.id +
            '" data-enabled="' + (a.enabled ? "1" : "0") + '">' +
            (a.enabled ? "停用" : "启用") + "</button>" +
            '<button class="btn small danger" type="button" data-asset-del="' + a.id +
            '">删除</button>' +
            "</div></div>"
          );
        })
        .join("") +
      "</div>";

    box.querySelectorAll("[data-asset-edit]").forEach(function (b) {
      b.addEventListener("click", function () {
        editAsset(Number(b.dataset.assetEdit), b.dataset.desc);
      });
    });
    box.querySelectorAll("[data-asset-toggle]").forEach(function (b) {
      b.addEventListener("click", function () {
        toggleAsset(Number(b.dataset.assetToggle), b.dataset.enabled !== "1");
      });
    });
    box.querySelectorAll("[data-asset-del]").forEach(function (b) {
      b.addEventListener("click", function () {
        deleteAsset(Number(b.dataset.assetDel));
      });
    });
  }

  async function editAsset(id, current) {
    const next = window.prompt("新的描述（写清楚这张图是什么）：", current || "");
    if (next === null) return;
    const desc = next.trim();
    if (!desc) return;
    try {
      await api("/api/image-assets/" + id, {
        method: "PATCH",
        json: { user_id: Number(state.userId), description: desc },
      });
      loadAssets();
    } catch (err) {
      showBanner("修改失败：" + err.message, "error", false);
    }
  }

  async function toggleAsset(id, enabled) {
    try {
      await api("/api/image-assets/" + id, {
        method: "PATCH",
        json: { user_id: Number(state.userId), enabled: enabled },
      });
      loadAssets();
    } catch (err) {
      showBanner("操作失败：" + err.message, "error", false);
    }
  }

  async function deleteAsset(id) {
    if (!window.confirm("删除这张图？删掉后 AI 就不会再发它。")) return;
    try {
      await api(
        "/api/image-assets/" + id + "?user_id=" + encodeURIComponent(state.userId),
        { method: "DELETE" }
      );
      loadAssets();
    } catch (err) {
      showBanner("删除失败：" + err.message, "error", false);
    }
  }

  /* ---------- events view ---------- */

  function renderEventsView() {
    stopTimer("persona", "persona-poll");
    const savedSource = readSaved(SOURCE_KEY);
    $("#app").innerHTML =
      '<section class="panel usage-panel">' +
      '<div class="panel-head"><h2>用量</h2>' +
      '<div class="usage-nav">' +
      '<button id="usage-prev" class="btn small" type="button" title="上一个月" aria-label="上一个月">‹</button>' +
      '<span id="usage-month" class="usage-month"></span>' +
      '<button id="usage-next" class="btn small" type="button" title="下一个月" aria-label="下一个月">›</button>' +
      "</div>" +
      '<button id="refresh-usage" class="btn small" type="button">刷新</button></div>' +
      '<div id="usage-body" class="usage-body"><span class="usage-loading">读取中…</span></div>' +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>导入聊天记录</h2><span class="sub">单个文件 ≤ 5 MB</span></div>' +
      '<div class="row">' +
      '<div class="field"><label for="source-id">数据源 ID（source_id）</label>' +
      '<div class="inline-add">' +
      '<input id="source-id" type="number" min="1" step="1" value="' +
      esc(savedSource) +
      '" />' +
      '<button id="new-source" class="btn ghost" type="button" title="新建一个数据源并自动填入">' +
      "新建" +
      "</button>" +
      '<button id="revoke-source" class="btn ghost danger" type="button" title="撤销这个数据源，之后导入会被拒绝">' +
      "撤销" +
      "</button>" +
      "</div></div>" +
      '<div class="field"><label for="import-file">导出文件</label>' +
      '<input id="import-file" type="file" accept=".txt,text/plain" /></div>' +
      '<button id="import-btn" class="btn primary" type="button">导入</button>' +
      '<span id="import-msg" class="msg"></span>' +
      "</div>" +
      '<div id="source-list" class="version-list" style="margin-top:12px">' +
      '<div class="empty">加载数据源…</div></div>' +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>事件</h2><span class="sub" id="events-poll"></span>' +
      '<button id="refresh-events" class="btn small" type="button">刷新</button></div>' +
      '<div class="row" style="margin-bottom:10px">' +
      '<div class="field"><label for="events-q">搜索</label>' +
      '<input id="events-q" type="text" placeholder="按内容或发送人" value="' +
      esc(state.eventsQuery) +
      '" /></div>' +
      '<div class="field"><label for="events-days">时间</label>' +
      '<select id="events-days">' +
      '<option value="0">全部</option>' +
      '<option value="1">今天</option>' +
      '<option value="7">近 7 天</option>' +
      '<option value="30">近 30 天</option>' +
      "</select></div>" +
      '<div class="field"><label for="events-status">状态</label>' +
      '<select id="events-status">' +
      '<option value="">全部</option>' +
      '<option value="received">待分析</option>' +
      '<option value="analyzing">分析中</option>' +
      '<option value="ready">已分析</option>' +
      '<option value="analysis_failed">分析失败</option>' +
      "</select></div>" +
      '<button id="events-search" class="btn" type="button">搜索</button>' +
      '<button id="events-clear" class="btn ghost" type="button">清除</button>' +
      "</div>" +
      '<div id="events-msg" class="msg"></div>' +
      '<div id="event-list" class="event-list"><div class="empty">加载中…</div></div>' +
      "</section>";

    $("#import-btn").addEventListener("click", importFile);
    $("#refresh-usage").addEventListener("click", loadUsage);
    $("#usage-prev").addEventListener("click", function () {
      shiftUsageMonth(-1);
    });
    $("#usage-next").addEventListener("click", function () {
      shiftUsageMonth(1);
    });
    $("#new-source").addEventListener("click", createDataSource);
    $("#revoke-source").addEventListener("click", revokeDataSource);
    $("#refresh-events").addEventListener("click", function () {
      loadEvents();
    });
    const daysSelect = $("#events-days");
    if (daysSelect) daysSelect.value = String(state.eventsDays);
    const statusSelect = $("#events-status");
    if (statusSelect) statusSelect.value = state.eventsStatus;
    $("#events-search").addEventListener("click", function () {
      applyEventFilters();
    });
    $("#events-q").addEventListener("keydown", function (e) {
      if (e.key === "Enter") applyEventFilters();
    });
    $("#events-clear").addEventListener("click", function () {
      $("#events-q").value = "";
      if (daysSelect) daysSelect.value = "0";
      if (statusSelect) statusSelect.value = "";
      applyEventFilters();
    });
    $("#import-file").addEventListener("change", function () {
      setMsg("import-msg", "", "info");
    });
    loadEvents();
    loadSources();
    loadUsage();
  }

  function applyEventFilters() {
    state.eventsQuery = ($("#events-q").value || "").trim();
    state.eventsDays = Number(($("#events-days").value || "0"));
    state.eventsStatus = $("#events-status").value || "";
    writeSaved(
      EVENTS_FILTER_KEY,
      JSON.stringify({
        q: state.eventsQuery,
        days: state.eventsDays,
        status: state.eventsStatus,
      })
    );
    loadEvents();
  }

  /* ---------- usage ---------- */

  // Months are UTC months: the API buckets calls by UTC day, so a local-time
  // month boundary would file a late-evening call into the wrong month.
  const USAGE_TYPE_LABEL = {
    event_analysis: "事件分析",
    reply_generation: "回复生成",
    memory_proposal: "记忆提案",
    persona_distillation: "人格蒸馏",
  };

  function _currentUsageMonth() {
    const now = new Date();
    return { year: now.getUTCFullYear(), month: now.getUTCMonth() + 1 };
  }

  function _usageMonth() {
    if (!state.usageMonth) state.usageMonth = _currentUsageMonth();
    return state.usageMonth;
  }

  function _isoDay(d) {
    return d.toISOString().slice(0, 10);
  }

  function _fmtTokens(n) {
    return (Number(n) || 0).toLocaleString("zh-CN");
  }

  function _usageRange(month) {
    const first = new Date(Date.UTC(month.year, month.month - 1, 1));
    const last = new Date(Date.UTC(month.year, month.month, 0));
    const now = _currentUsageMonth();
    const isCurrent = month.year === now.year && month.month === now.month;
    return { from: first, to: isCurrent ? new Date() : last, isCurrent };
  }

  function shiftUsageMonth(delta) {
    const cur = _usageMonth();
    const moved = new Date(Date.UTC(cur.year, cur.month - 1 + delta, 1));
    const target = { year: moved.getUTCFullYear(), month: moved.getUTCMonth() + 1 };
    const now = _currentUsageMonth();
    // Never move past the current month: the future has no usage.
    if (
      target.year > now.year ||
      (target.year === now.year && target.month > now.month)
    ) {
      return;
    }
    state.usageMonth = target;
    loadUsage();
  }

  function _usageBars(byDay) {
    const rows = byDay || [];
    const max = rows.reduce((m, r) => Math.max(m, r.calls), 0);
    if (!max) return "";
    const cols = "grid-template-columns:repeat(" + rows.length + ",1fr)";
    const bars = rows
      .map((r) => {
        const pct = r.calls ? Math.max(Math.round((r.calls / max) * 100), 10) : 2;
        return (
          '<span class="usage-bar' +
          (r.calls ? "" : " empty") +
          '" style="height:' +
          pct +
          '%" title="' +
          esc(r.date.slice(5)) +
          " · " +
          r.calls +
          ' 次"></span>'
        );
      })
      .join("");
    // Day ticks at the 1st, 10th, 20th and last day, aligned to their columns.
    const tickDays = [1, 10, 20, rows.length].filter((d, i, all) => all.indexOf(d) === i);
    const ticks = tickDays
      .map((d) => '<span style="grid-column:' + d + '">' + d + "</span>")
      .join("");
    return (
      '<p class="usage-cap">每日调用（最高 ' + max + " 次/天）</p>" +
      '<div class="usage-bars" style="' + cols + '">' + bars + "</div>" +
      '<div class="usage-ticks" style="' + cols + '">' + ticks + "</div>"
    );
  }

  function _usageTypes(byType) {
    const entries = Object.entries(byType || {});
    if (!entries.length) return "";
    return (
      '<p class="usage-cap">按任务类型</p><ul class="usage-types">' +
      entries
        .sort((a, b) => b[1].calls - a[1].calls)
        .map(
          ([type, c]) =>
            "<li><span>" +
            esc(USAGE_TYPE_LABEL[type] || type) +
            '</span><span class="usage-type-num">' +
            _fmtTokens(c.calls) +
            " 次 · 入 " +
            _fmtTokens(c.input_tokens) +
            " / 出 " +
            _fmtTokens(c.output_tokens) +
            "</span></li>"
        )
        .join("") +
      "</ul>"
    );
  }

  async function loadUsage() {
    if (!state.userId) return;
    const body = $("#usage-body");
    if (!body) return;

    const month = _usageMonth();
    const { from, to, isCurrent } = _usageRange(month);

    const label = $("#usage-month");
    if (label) label.textContent = month.year + " 年 " + month.month + " 月";
    const nextBtn = $("#usage-next");
    if (nextBtn) nextBtn.disabled = isCurrent; // no usage in the future

    body.innerHTML = '<span class="usage-loading">读取中…</span>';

    let data;
    try {
      data = await api(
        "/api/usage?user_id=" +
          encodeURIComponent(state.userId) +
          "&from=" +
          _isoDay(from) +
          "&to=" +
          _isoDay(to)
      );
    } catch (err) {
      body.innerHTML =
        '<span class="usage-error">用量读取失败：' + esc(err.message) + "</span>";
      return;
    }

    if (!data.total_calls) {
      body.innerHTML =
        '<span class="usage-empty">' +
        (isCurrent
          ? "本月还没有模型调用。导入并分析事件后会在这里累计。"
          : "这个月没有模型调用。") +
        "</span>";
      return;
    }

    const failing =
      (data.recording_failures || 0) + (data.uncounted_calls || 0) > 0;
    const costHtml =
      data.estimated_cost === null || data.estimated_cost === undefined
        ? ""
        : "<span>估算 <strong>" +
          Number(data.estimated_cost).toFixed(4) +
          " " +
          esc((data.pricing && data.pricing.currency) || "") +
          "</strong></span>";

    body.innerHTML =
      '<div class="usage-row">' +
      "<span><strong>" + _fmtTokens(data.total_calls) + "</strong> 次调用</span>" +
      "<span>输入 <strong>" + _fmtTokens(data.total_input_tokens) + "</strong> tokens</span>" +
      "<span>输出 <strong>" + _fmtTokens(data.total_output_tokens) + "</strong> tokens</span>" +
      costHtml +
      "</div>" +
      (failing
        ? '<p class="usage-warn">有 ' +
          (data.recording_failures || 0) +
          " 次记账失败、" +
          (data.uncounted_calls || 0) +
          " 次调用未归属，上面的数字偏低。这是本进程的计数，服务端日志里有明细。</p>"
        : "") +
      _usageBars(data.by_day) +
      _usageTypes(data.by_type);
  }

  async function revokeDataSource() {
    if (!requireUserId()) return;

    const sourceId = Number($("#source-id") && $("#source-id").value);
    if (!Number.isInteger(sourceId) || sourceId < 1) {
      setMsg("import-msg", "请先填写要撤销的数据源 ID。", "error");
      return;
    }
    await _revokeSource(sourceId, $("#revoke-source"));
  }

  async function _revokeSource(sourceId, button) {
    if (!requireUserId()) return;

    const confirmed = window.confirm(
      "撤销数据源 " + sourceId + "？\n撤销后这个来源的新导入会被拒绝；已导入的事件保留。"
    );
    if (!confirmed) return;

    if (button) button.disabled = true;
    try {
      await api("/api/data-sources/" + sourceId + "/revoke", {
        method: "POST",
        json: { user_id: Number(state.userId) },
      });
      setMsg(
        "import-msg",
        "数据源 " + sourceId + " 已撤销，之后从这个来源导入会被拒绝。",
        "success"
      );
      loadSources();
    } catch (err) {
      setMsg("import-msg", "撤销失败：" + err.message, "error");
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function loadSources() {
    if (!requireUserId()) return;
    const box = $("#source-list");
    if (!box) return;
    let sources;
    try {
      sources = await api(
        "/api/data-sources?user_id=" + encodeURIComponent(state.userId)
      );
    } catch (err) {
      box.innerHTML =
        '<div class="empty">读取数据源失败：' + esc(err.message) + "</div>";
      return;
    }
    if (!sources.length) {
      box.innerHTML =
        '<div class="empty">还没有数据源；点上面的“新建”创建第一个。</div>';
      return;
    }
    box.innerHTML = sources
      .map(function (source) {
        return (
          '<div class="version"><div class="version-head">' +
          '<span class="badge ' +
          (source.revoked ? "failed" : "active") +
          '">' +
          (source.revoked ? "已撤销" : "可用") +
          "</span>" +
          '<span class="version-title">' +
          esc(source.label) +
          "</span>" +
          '<span class="event-meta">#' +
          source.id +
          " · " +
          esc(source.kind) +
          "</span></div>" +
          '<div class="version-meta"><span>' +
          source.event_count +
          " 条消息</span></div>" +
          (source.revoked
            ? ""
            : '<div class="version-actions">' +
              '<button class="btn small" type="button" data-use-source="' +
              source.id +
              '">使用</button>' +
              '<button class="btn small danger" type="button" data-revoke-source="' +
              source.id +
              '">撤销</button></div>') +
          "</div>"
        );
      })
      .join("");
    box.querySelectorAll("[data-use-source]").forEach(function (button) {
      button.addEventListener("click", function () {
        useSource(Number(button.dataset.useSource));
      });
    });
    box.querySelectorAll("[data-revoke-source]").forEach(function (button) {
      button.addEventListener("click", function () {
        _revokeSource(Number(button.dataset.revokeSource), button);
      });
    });
  }

  function useSource(sourceId) {
    const input = $("#source-id");
    if (input) input.value = sourceId;
    writeSaved(SOURCE_KEY, String(sourceId));
    setMsg("import-msg", "已选用数据源 " + sourceId + "。", "success");
  }

  async function createDataSource() {
    if (!requireUserId()) return;

    const kind = window.prompt(
      "数据源类型（例如 wechat_export 或 generic_text）：",
      "wechat_export"
    );
    if (kind === null) return;
    const kindValue = kind.trim();
    if (!kindValue) {
      setMsg("import-msg", "数据源类型不能为空。", "error");
      return;
    }

    const label = window.prompt("给这个数据源起个名字（例如：微信导出 2024）：", "微信导出");
    if (label === null) return;

    try {
      const data = await api("/api/data-sources", {
        method: "POST",
        json: {
          user_id: Number(state.userId),
          kind: kindValue,
          label: label.trim() || kindValue,
        },
      });
      writeSaved(SOURCE_KEY, String(data.id));
      const input = $("#source-id");
      if (input) input.value = data.id;
      setMsg(
        "import-msg",
        "已创建数据源 " + data.id + "（" + data.label + "），现在可以导入文件了。",
        "success"
      );
      loadSources();
    } catch (err) {
      setMsg("import-msg", "创建数据源失败：" + err.message, "error");
    }
  }

  async function importFile() {
    if (!requireUserId()) return;
    const sourceInput = $("#source-id");
    const fileInput = $("#import-file");
    const sourceId = Number(sourceInput.value);
    if (!Number.isInteger(sourceId) || sourceId <= 0) {
      setMsg("import-msg", "请填写正整数数据源 ID。", "error");
      sourceInput.focus();
      return;
    }
    if (!fileInput.files || fileInput.files.length === 0) {
      setMsg("import-msg", "请选择要导入的文件。", "error");
      return;
    }

    const button = $("#import-btn");
    button.disabled = true;
    setMsg("import-msg", "导入中…", "info");
    const form = new FormData();
    form.append("source_id", String(sourceId));
    form.append("file", fileInput.files[0]);

    try {
      const data = await api("/api/events/import", { method: "POST", form: form });
      writeSaved(SOURCE_KEY, String(sourceId));
      setMsg(
        "import-msg",
        "导入完成：新增 " + data.imported + " 条，跳过 " + data.skipped + " 条。",
        "success"
      );
      fileInput.value = "";
      await loadEvents();
      loadSources();
    } catch (err) {
      setMsg("import-msg", "导入失败：" + err.message, "error");
    } finally {
      button.disabled = false;
    }
  }

  async function loadEvents(options) {
    const silent = !!(options && options.silent);
    if (!requireUserId()) return;
    if (state.busy.events) return;
    const listEl = $("#event-list");
    if (!listEl) return;

    state.busy.events = true;
    if (!silent) {
      setMsg("events-msg", "", "info");
      state.pollStarted.events = Date.now();
    }
    try {
      let path = "/api/events?user_id=" + encodeURIComponent(state.userId);
      if (state.eventsQuery) {
        path += "&q=" + encodeURIComponent(state.eventsQuery);
      }
      if (state.eventsDays) path += "&days=" + state.eventsDays;
      if (state.eventsStatus) {
        path += "&status=" + encodeURIComponent(state.eventsStatus);
      }
      const events = await api(path);
      if (!$("#event-list")) return; // navigated away mid-request
      renderEvents(events);
      const active = events.some((e) => ACTIVE_EVENT_STATUSES.has(e.status));
      if (!active) {
        state.pollStarted.events = null;
        stopTimer("events", "events-poll");
      } else {
        if (!state.pollStarted.events) state.pollStarted.events = Date.now();
        if (Date.now() - state.pollStarted.events > EVENT_POLL_MAX_MS) {
          // A dead worker would otherwise leave this list refreshing forever.
          state.pollStarted.events = null;
          stopTimer("events", "events-poll");
          setMsg(
            "events-msg",
            "事件已连续分析超过 15 分钟，页面停止自动刷新。可能是 worker 未运行或模型调用一直卡住；请检查后点“刷新”。",
            "error"
          );
        } else {
          startTimer("events", function () {
            loadEvents({ silent: true });
          }, POLL_MS, "events-poll");
        }
      }
    } catch (err) {
      // A failed list load must stop the poll, not hammer a broken backend.
      stopTimer("events", "events-poll");
      setMsg("events-msg", "加载事件失败：" + err.message, "error");
    } finally {
      state.busy.events = false;
    }
  }

  function renderEvents(events) {
    const listEl = $("#event-list");
    if (!listEl) return;
    if (!events.length) {
      listEl.innerHTML =
        '<div class="empty">还没有事件。用上面的导入框上传一份聊天导出。</div>';
      return;
    }
    listEl.innerHTML = "";
    events.forEach(function (event) {
      const meta = EVENT_STATUS[event.status] || {
        label: event.status,
        cls: "pending",
      };
      const row = document.createElement("article");
      row.className = "event-row";
      row.tabIndex = 0;
      row.setAttribute("role", "button");
      row.innerHTML =
        '<span class="badge ' +
        esc(meta.cls) +
        '">' +
        esc(meta.label) +
        "</span>" +
        '<div class="event-main">' +
        '<div class="event-sender">' +
        esc(event.sender_name || event.sender) +
        ' <span class="event-meta">#' +
        esc(event.id) +
        (event.source_label
          ? " · " + esc(event.source_label)
          : event.source_kind
            ? " · " + esc(event.source_kind)
            : "") +
        "</span></div>" +
        '<div class="event-preview">' +
        esc(event.content_preview || "") +
        "</div>" +
        (event.analysis_summary
          ? '<div class="event-meta">分析：' + esc(event.analysis_summary) + "</div>"
          : "") +
        "</div>" +
        '<div class="event-side">' +
        "<span>" +
        esc(fmtTime(event.happened_at)) +
        "</span>" +
        '<span class="count-pill">候选 ' +
        esc(event.candidate_count) +
        "</span>" +
        "</div>";
      function open() {
        openEvent(event.id);
      }
      row.addEventListener("click", open);
      row.addEventListener("keydown", function (e) {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          open();
        }
      });
      listEl.appendChild(row);
    });
  }

  /* ---------- event detail view ---------- */

  function openEvent(id) {
    if (!requireUserId()) return;
    stopAllTimers();
    state.detailEventId = id;
    render();
  }

  // Evidence toggles are plain HTML; every place that injects them must bind
  // them, including the cached detail re-render below.
  function attachEvidenceHandlers(scope) {
    scope.querySelectorAll("[data-evidence-toggle]").forEach(function (toggle) {
      toggle.addEventListener("click", function () {
        const panel = scope.querySelector(
          '[data-evidence-list="' + toggle.dataset.evidenceToggle + '"]'
        );
        if (panel) panel.hidden = !panel.hidden;
      });
    });
    scope.querySelectorAll("[data-open-event]").forEach(function (link) {
      link.addEventListener("click", function () {
        openEventFromAnywhere(Number(link.dataset.openEvent));
      });
    });
  }

  // Switching tabs normally re-renders the active view; a memory's evidence
  // link must also move the tab selection to 事件 or the detail would never
  // be shown.
  function openEventFromAnywhere(id) {
    state.view = "events";
    $$(".tab").forEach(function (tab) {
      tab.classList.toggle("active", tab.dataset.view === "events");
    });
    openEvent(id);
  }

  function closeDetail() {
    stopAllTimers();
    state.detailEventId = null;
    render();
  }

  function renderDetailView() {
    const id = state.detailEventId;
    $("#app").innerHTML =
      '<div class="back-row">' +
      '<button id="back-events" class="btn small" type="button">← 返回事件列表</button>' +
      '<span class="sub" id="detail-poll"></span>' +
      '<button id="delete-event" class="btn small danger" type="button" style="margin-left:auto">删除这条消息</button>' +
      "</div>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2 id="detail-title">事件 #' +
      esc(id) +
      "</h2><span id=\"detail-status\"></span></div>" +
      '<div id="detail-msg" class="msg"></div>' +
      '<div class="detail-grid">' +
      '<div id="detail-message"><div class="empty">加载中…</div></div>' +
      '<div id="detail-analysis"></div>' +
      '<div id="detail-generate"></div>' +
      "</div>" +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>候选回复</h2><span class="sub" id="candidates-poll"></span></div>' +
      '<div id="candidates-msg" class="msg"></div>' +
      '<div id="candidates" class="candidates"><div class="empty">加载中…</div></div>' +
      "</section>";

    $("#back-events").addEventListener("click", closeDetail);
    $("#delete-event").addEventListener("click", deleteCurrentEvent);
    loadDetail();
    loadCandidates();
  }

  async function deleteCurrentEvent() {
    if (!requireUserId()) return;
    const id = state.detailEventId;
    if (id == null) return;
    if (
      !window.confirm(
        "删除这条消息？它会从事件列表、对话和可生成回复的消息中消失（软删除，库里仍保留审计记录）。"
      )
    ) {
      return;
    }
    const button = $("#delete-event");
    button.disabled = true;
    try {
      await api(
        "/api/events/" +
          encodeURIComponent(id) +
          "?user_id=" +
          encodeURIComponent(state.userId),
        { method: "DELETE" }
      );
      showBanner("消息已删除。", "success");
      closeDetail();
    } catch (err) {
      button.disabled = false;
      setMsg("detail-msg", "删除失败：" + err.message, "error");
    }
  }

  async function loadDetail(options) {
    const silent = !!(options && options.silent);
    if (!requireUserId()) return;
    if (state.busy.detail) return;
    const id = state.detailEventId;
    if (id == null) return;

    state.busy.detail = true;
    if (!silent) {
      setMsg("detail-msg", "", "info");
      state.pollStarted.detail = Date.now();
    }
    try {
      const event = await api(
        "/api/events/" +
          encodeURIComponent(id) +
          "?user_id=" +
          encodeURIComponent(state.userId)
      );
      if (state.detailEventId !== id) return;
      applyDetail(event);
      if (!ACTIVE_EVENT_STATUSES.has(event.status)) {
        state.pollStarted.detail = null;
        stopTimer("detail", "detail-poll");
      } else {
        if (!state.pollStarted.detail) state.pollStarted.detail = Date.now();
        if (Date.now() - state.pollStarted.detail > EVENT_POLL_MAX_MS) {
          state.pollStarted.detail = null;
          stopTimer("detail", "detail-poll");
          setMsg(
            "detail-msg",
            "这条事件已连续分析超过 15 分钟，页面停止自动刷新。可能是 worker 未运行或模型调用一直卡住；请检查后返回列表刷新。",
            "error"
          );
        } else {
          startTimer("detail", function () {
            loadDetail({ silent: true });
          }, POLL_MS, "detail-poll");
        }
      }
    } catch (err) {
      stopTimer("detail", "detail-poll");
      setMsg("detail-msg", "加载事件失败：" + err.message, "error");
    } finally {
      state.busy.detail = false;
    }
  }

  function applyDetail(event) {
    const status = EVENT_STATUS[event.status] || {
      label: event.status,
      cls: "pending",
    };
    $("#detail-title").textContent =
      "事件 #" + event.id + " · " + (event.sender_name || event.sender);
    $("#detail-status").innerHTML =
      '<span class="badge ' + esc(status.cls) + '">' + esc(status.label) + "</span>";

    $("#detail-message").innerHTML =
      '<dl class="kv">' +
      "<dt>发送者</dt><dd>" +
      esc(
        event.sender_name
          ? event.sender_name + "（" + event.sender + "）"
          : event.sender
      ) +
      "</dd>" +
      "<dt>发生时间</dt><dd>" +
      esc(fmtTime(event.happened_at)) +
      "</dd>" +
      "<dt>数据源</dt><dd>" +
      (event.source_label || event.source_kind
        ? esc(event.source_label || event.source_kind) +
          "（" +
          esc(event.source_kind || "") +
          "）#" 
        : "#") +
      esc(event.source_id) +
      "</dd>" +
      "<dt>候选数</dt><dd>" +
      esc(event.candidate_count) +
      "</dd>" +
      "</dl>" +
      '<div class="message-box" style="margin-top:10px">' +
      esc(event.content) +
      "</div>" +
      mediaHtml(event) + "";

    renderAnalysis(event);
    renderGenerateArea(event);
  }

  function renderAnalysis(event) {
    const el = $("#detail-analysis");
    if (!el) return;
    if (event.status === "received" || event.status === "analyzing") {
      el.innerHTML =
        '<div class="hint">事件还在分析中，分析完成后才能生成回复。页面每 ' +
        POLL_MS / 1000 +
        " 秒自动刷新。</div>";
      return;
    }
    if (event.status === "analysis_failed") {
      el.innerHTML =
        '<div class="hint bad">分析失败，无法生成回复。可检查模型配置后点击“重新分析”再试一次。</div>' +
        '<div class="action-bar">' +
        '<button id="reanalyze-btn" class="btn primary" type="button">重新分析</button>' +
        '<span id="reanalyze-msg" class="msg"></span>' +
        "</div>";
      const button = $("#reanalyze-btn");
      if (button) {
        button.addEventListener("click", function () {
          reanalyzeEvent(event.id);
        });
      }
      return;
    }
    if (!event.has_analysis || !event.analysis) {
      el.innerHTML = '<div class="hint warn">事件标记为已分析，但没有找到分析结果。</div>';
      return;
    }
    const analysis = event.analysis;
    el.innerHTML =
      '<dl class="kv">' +
      "<dt>摘要</dt><dd>" +
      esc(analysis.summary) +
      "</dd>" +
      "<dt>意图</dt><dd>" +
      esc(analysis.intent || "—") +
      "</dd>" +
      "<dt>模型</dt><dd>" +
      esc(analysis.provider + " / " + analysis.model) +
      "</dd>" +
      "</dl>";
  }

  function renderGenerateArea(event) {
    const el = $("#detail-generate");
    if (!el) return;
    const canGenerate = event.status === "ready";
    let hint;
    if (event.status === "received" || event.status === "analyzing") {
      hint = "";
    } else if (event.status === "analysis_failed") {
      hint = "";
    } else if (event.has_candidates) {
      hint = '<div class="hint ok">已有候选回复，可继续生成一批新的。</div>';
    } else {
      hint = '<div class="hint">分析已完成，可以生成候选回复。</div>';
    }
    el.innerHTML =
      hint +
      '<div class="action-bar">' +
      '<button id="generate-btn" class="btn primary" type="button"' +
      (canGenerate ? "" : " disabled") +
      ">生成候选回复</button>" +
      '<button id="reload-candidates" class="btn small" type="button">刷新候选</button>' +
      '<span id="generate-msg" class="msg"></span>' +
      "</div>" +
      '<div id="generate-request">' +
      (state.lastRequestIds.has(event.id)
        ? '<span class="request-id">request_id：' +
          esc(state.lastRequestIds.get(event.id)) +
          "</span>"
        : "") +
      "</div>";

    $("#generate-btn").addEventListener("click", function () {
      generateReplies(event.id);
    });
    $("#reload-candidates").addEventListener("click", function () {
      // A manual refresh starts a clean state; drop a stale "cancelled" note.
      setMsg("candidates-msg", "", "info");
      loadCandidates();
    });
    annotateCandidateMemories(rows);
  }

  async function annotateCandidateMemories(rows) {
    const ids = new Set();
    rows.forEach(function (candidate) {
      (candidate.used_memory_ids || []).forEach(function (id) {
        ids.add(id);
      });
    });
    if (!ids.size) return;
    if (!state.memoryIndex) {
      try {
        const list = await api(
          "/api/memories?user_id=" + encodeURIComponent(state.userId)
        );
        state.memoryIndex = new Map(
          list.map(function (memory) {
            return [memory.id, memory.content];
          })
        );
      } catch (_) {
        return; // a missing index only hides the annotation
      }
    }
    rows.forEach(function (candidate) {
      const used = candidate.used_memory_ids || [];
      if (!used.length) return;
      const card = document.querySelector(
        '.candidate[data-candidate="' + candidate.id + '"]'
      );
      if (!card || card.querySelector(".candidate-memory")) return;
      const texts = used.map(function (id) {
        const content = state.memoryIndex.get(id) || "（已删除或归档）";
        return content.length > 60 ? content.slice(0, 60) + "…" : content;
      });
      const hint = document.createElement("p");
      hint.className = "hint candidate-memory";
      hint.innerHTML = "引用记忆：" + texts.map(esc).join("；");
      const actions = card.querySelector(".candidate-actions");
      if (actions) card.insertBefore(hint, actions);
    });
  }

  async function loadCandidates() {
    if (!requireUserId()) return;
    const id = state.detailEventId;
    if (id == null) return;
    try {
      const rows = await api(
        "/api/events/" +
          encodeURIComponent(id) +
          "/replies?user_id=" +
          encodeURIComponent(state.userId)
      );
      if (state.detailEventId !== id) return;
      renderCandidates(rows);
    } catch (err) {
      setMsg("candidates-msg", "加载候选失败：" + err.message, "error");
    }
  }

  function renderCandidates(rows) {
    const container = $("#candidates");
    if (!container) return;
    if (!rows.length) {
      container.innerHTML =
        '<div class="empty">还没有候选回复。分析完成后点上面的“生成候选回复”。</div>';
      return;
    }
    container.innerHTML = "";
    rows.forEach(function (candidate) {
      const handled = state.feedback.get(candidate.id);
      const card = document.createElement("article");
      card.className = "candidate";
      card.dataset.candidate = String(candidate.id);
      card.innerHTML =
        '<div class="candidate-head"><span>#' +
        esc(candidate.id) +
        " · " +
        esc(candidate.provider + "/" + candidate.model) +
        " · " +
        esc(fmtTime(candidate.created_at)) +
        "</span></div>" +
        '<div class="candidate-body">' +
        esc(candidate.content) +
        "</div>" +
        '<textarea data-role="edit" aria-label="修改候选回复 #' +
        esc(candidate.id) +
        '">' +
        esc(candidate.content) +
        "</textarea>" +
        '<div class="candidate-actions">' +
        '<button class="btn ok small" type="button" data-action="accepted">确认</button>' +
        '<button class="btn small" type="button" data-action="edited">保存修改</button>' +
        '<button class="btn danger small" type="button" data-action="rejected">拒绝</button>' +
        '<span class="candidate-feedback" data-role="feedback"></span>' +
        "</div>";

      const feedbackEl = card.querySelector('[data-role="feedback"]');
      if (handled) {
        feedbackEl.textContent = "已记录：" + (ACTION_LABEL[handled] || handled);
        $$("button[data-action]", card).forEach(function (b) {
          b.disabled = true;
        });
      } else {
        $$("button[data-action]", card).forEach(function (button) {
          button.addEventListener("click", function () {
            submitFeedback(card, candidate.id, button.dataset.action);
          });
        });
      }
      container.appendChild(card);
    });
  }

  function showCandidateFeedback(el, text, kind) {
    if (!el) return;
    el.textContent = text;
    el.dataset.kind = kind === "error" ? "error" : "ok";
  }

  async function submitFeedback(card, candidateId, action) {
    if (!requireUserId()) return;
    const feedbackEl = card.querySelector('[data-role="feedback"]');
    const textarea = card.querySelector('textarea[data-role="edit"]');
    const buttons = $$("button[data-action]", card);

    let finalContent;
    if (action === "edited") {
      finalContent = (textarea.value || "").trim();
      if (!finalContent) {
        // Block empty edits client-side; the API would 422 it too.
        showCandidateFeedback(feedbackEl, "修改后的内容不能为空。", "error");
        textarea.focus();
        return;
      }
    }

    buttons.forEach(function (b) {
      b.disabled = true;
    });
    showCandidateFeedback(feedbackEl, "提交中…", "ok");
    try {
      const body = {
        user_id: Number(state.userId),
        candidate_id: candidateId,
        action: action,
      };
      if (action === "edited") body.final_content = finalContent;
      await api("/api/feedback", { method: "POST", json: body });
      state.feedback.set(candidateId, action);
      showCandidateFeedback(
        feedbackEl,
        "已记录：" + (ACTION_LABEL[action] || action),
        "ok"
      );
    } catch (err) {
      showCandidateFeedback(feedbackEl, "提交失败：" + err.message, "error");
      buttons.forEach(function (b) {
        b.disabled = false;
      });
    }
  }

  async function reanalyzeEvent(eventId) {
    if (!requireUserId()) return;
    const button = $("#reanalyze-btn");
    if (button) button.disabled = true;
    setMsg("reanalyze-msg", "正在提交重新分析…", "info");
    try {
      await api(
        "/api/events/" +
          encodeURIComponent(eventId) +
          "/analyze?user_id=" +
          encodeURIComponent(state.userId),
        { method: "POST" }
      );
      setMsg("reanalyze-msg", "已重新提交，正在等待分析…", "info");
      // The event is ``analyzing`` again now, so a fresh load restarts the
      // detail poll and replaces this "failed" panel with the live one.
      loadDetail();
    } catch (err) {
      setMsg("reanalyze-msg", "重新分析失败：" + err.message, "error");
      if (button) button.disabled = false;
    }
  }

  async function generateReplies(eventId) {
    if (!requireUserId()) return;
    const button = $("#generate-btn");
    if (button) button.disabled = true;
    setMsg("generate-msg", "提交生成请求…", "info");
    try {
      const data = await api(
        "/api/events/" +
          encodeURIComponent(eventId) +
          "/replies?user_id=" +
          encodeURIComponent(state.userId),
        { method: "POST" }
      );
      setMsg("generate-msg", "", "info");
      state.lastRequestIds.set(eventId, data.request_id);
      const requestEl = $("#generate-request");
      if (requestEl) {
        requestEl.innerHTML =
          '<span class="request-id">request_id：' + esc(data.request_id) + "</span>";
      }

      state.candidateToken += 1;
      const token = state.candidateToken;
      const container = $("#candidates");
      if (container) {
        container.innerHTML =
          '<div class="hint" id="gen-wait">已提交生成请求，正在等待候选… <span class="spin"></span>' +
          '<div class="request-id">request_id：' +
          esc(data.request_id) +
          "</div></div>" +
          '<div class="action-bar"><button id="cancel-wait" class="btn small" type="button">取消等待</button></div>';
        const cancel = $("#cancel-wait");
        if (cancel) {
          cancel.addEventListener("click", cancelCandidateWait);
        }
      }
      setMsg("candidates-msg", "", "info");
      pollGeneration(eventId, data.request_id, token, Date.now());
    } catch (err) {
      setMsg("generate-msg", "生成请求失败：" + err.message, "error");
      if (button) button.disabled = false;
    }
  }

  function cancelCandidateWait() {
    state.candidateToken += 1;
    setMsg("candidates-msg", "已取消等待。可点“刷新候选”查看结果。", "info");
    const container = $("#candidates");
    if (container) container.innerHTML = '<div class="empty">已取消等待。</div>';
    const button = $("#generate-btn");
    if (button) button.disabled = false;
  }

  // Poll one request id's candidates. Bounded: after CANDIDATE_WAIT_MS it
  // stops with a visible explanation instead of spinning forever.
  async function pollGeneration(eventId, requestId, token, started) {
    async function tick() {
      if (token !== state.candidateToken || state.detailEventId !== eventId) {
        return;
      }
      try {
        const rows = await api(
          "/api/events/" +
            encodeURIComponent(eventId) +
            "/replies?request_id=" +
            encodeURIComponent(requestId) +
            "&user_id=" +
            encodeURIComponent(state.userId)
        );
        if (token !== state.candidateToken) return;
        if (rows.length > 0) {
          setMsg(
            "candidates-msg",
            "生成完成：本次得到 " + rows.length + " 条候选。",
            "success"
          );
          const button = $("#generate-btn");
          if (button) button.disabled = false;
          await loadCandidates();
          // Refresh the detail so the candidate count and hint stay accurate;
          // the request_id is restored from state.lastRequestIds.
          await loadDetail({ silent: true });
          return;
        }
        const seconds = Math.round((Date.now() - started) / 1000);
        if (Date.now() - started >= CANDIDATE_WAIT_MS) {
          const wait = $("#gen-wait");
          if (wait) {
            // Retire the spinner: the wait is over, do not imply activity.
            wait.className = "hint warn";
            wait.textContent = "已停止等待：超过 90 秒仍没有候选。";
          }
          setMsg(
            "candidates-msg",
            "等待 " +
              seconds +
              " 秒仍没有候选。生成任务可能失败或仍在排队；可以点“刷新候选”，或重新生成。",
            "error"
          );
          const button = $("#generate-btn");
          if (button) button.disabled = false;
          return;
        }
        const wait = $("#gen-wait");
        if (wait) {
          wait.innerHTML =
            "正在等待候选…（已等待 " +
            seconds +
            " 秒 / 最多 " +
            CANDIDATE_WAIT_MS / 1000 +
            ' 秒）<span class="spin"></span><div class="request-id">request_id：' +
            esc(requestId) +
            "</div>";
        }
        setTimeout(tick, POLL_MS);
      } catch (err) {
        if (token !== state.candidateToken) return;
        const wait = $("#gen-wait");
        if (wait) {
          wait.className = "hint bad";
          wait.textContent = "查询候选失败，已停止等待。";
        }
        setMsg("candidates-msg", "查询候选失败：" + err.message, "error");
        const button = $("#generate-btn");
        if (button) button.disabled = false;
      }
    }
    setTimeout(tick, 1200);
  }

  /* ---------- memories view ---------- */

  function renderMemoriesView() {
    stopTimer("events", "events-poll");
    stopTimer("detail", "detail-poll");
    stopTimer("persona", "persona-poll");
    $("#app").innerHTML =
      '<section class="panel">' +
      '<div class="panel-head"><h2>待审核的记忆</h2>' +
      '<span class="sub" id="memories-count"></span>' +
      '<button id="refresh-memories" class="btn small" type="button">刷新</button></div>' +
      '<p class="hint">这些是从你的聊天里整理出的候选记忆。批准后会写入长期记忆，并在之后的回复里被当作已知事实使用；拒绝则不保存，同样的内容日后还可以再被提出。</p>' +
      '<div id="memories-msg" class="msg"></div>' +
      '<div id="memory-list" class="version-list"><div class="empty">加载中…</div></div>' +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>已批准的记忆</h2>' +
      '<span class="sub" id="approved-count"></span>' +
      '<button id="refresh-approved" class="btn small" type="button">刷新</button></div>' +
      '<p class="hint">这些是系统目前真正记得的内容，会参与之后的回复生成。批准=进入这里，不再需要其它步骤。</p>' +
      '<div id="approved-list" class="version-list"><div class="empty">加载中…</div></div>' +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>已归档的记忆</h2>' +
      '<span class="sub" id="archived-count"></span>' +
      '<button id="refresh-archived" class="btn small" type="button">刷新</button></div>' +
      '<p class="hint">删除只是归档：这里的记忆不参与回复，但可以随时恢复。</p>' +
      '<div id="archived-list" class="version-list"><div class="empty">加载中…</div></div>' +
      "</section>";

    $("#refresh-memories").addEventListener("click", function () {
      loadMemories();
    });
    $("#refresh-approved").addEventListener("click", function () {
      loadApprovedMemories();
    });
    $("#refresh-archived").addEventListener("click", function () {
      loadArchivedMemories();
    });
    loadMemories();
    loadApprovedMemories();
    loadArchivedMemories();
  }

  async function loadApprovedMemories() {
    if (!requireUserId()) return;
    const list = $("#approved-list");
    const count = $("#approved-count");
    if (!list) return;

    let memories;
    try {
      memories = await api(
        "/api/memories?user_id=" + encodeURIComponent(state.userId)
      );
    } catch (err) {
      list.innerHTML =
        '<div class="empty">读取失败：' + esc(err.message) + "</div>";
      return;
    }
    if (count) count.textContent = memories.length ? memories.length + " 条" : "";
    if (!memories.length) {
      list.innerHTML =
        '<div class="empty">还没有已批准的记忆。上面批准一条后这里会出现。</div>';
      return;
    }
    list.innerHTML = memories
      .map(function (memory) {
        return (
          '<div class="version"><div class="memory-text">' +
          esc(memory.content) + "</div>" +
          '<div class="version-meta"><span>批准于 ' +
          esc(fmtTime(memory.approved_at)) + "</span>" +
          '<span>证据 ' + (memory.source_event_ids || []).length + " 条</span></div>" +
          '<div class="version-actions">' +
          ((memory.source_event_ids || []).length
            ? '<button class="btn small" type="button" data-evidence-toggle="' +
              memory.id +
              '">查看证据</button>'
            : "") +
          '<button class="btn small" type="button" data-edit-memory="' +
          memory.id +
          '">编辑</button>' +
          '<button class="btn small danger" type="button" data-delete-memory="' +
          memory.id +
          '">删除</button>' +
          "</div>" +
          ((memory.source_event_ids || []).length
            ? '<div class="claim-group" data-evidence-list="' +
              memory.id +
              '" hidden><h4>证据消息</h4><ul>' +
              memory.source_event_ids
                .map(function (eventId) {
                  return (
                    '<li><button class="btn small ghost" type="button" data-open-event="' +
                    eventId +
                    '">事件 #' +
                    eventId +
                    "</button></li>"
                  );
                })
                .join("") +
              "</ul></div>"
            : "") +
          "</div>"
        );
      })
      .join("");

    list.querySelectorAll("[data-edit-memory]").forEach(function (button) {
      button.addEventListener("click", function () {
        editMemory(Number(button.dataset.editMemory), button);
      });
    });
    list.querySelectorAll("[data-delete-memory]").forEach(function (button) {
      button.addEventListener("click", function () {
        deleteMemory(Number(button.dataset.deleteMemory));
      });
    });
    list.querySelectorAll("[data-evidence-toggle]").forEach(function (button) {
      button.addEventListener("click", function () {
        const panel = list.querySelector(
          '[data-evidence-list="' + button.dataset.evidenceToggle + '"]'
        );
        if (panel) panel.hidden = !panel.hidden;
      });
    });
    list.querySelectorAll("[data-open-event]").forEach(function (button) {
      button.addEventListener("click", function () {
        openEventFromAnywhere(Number(button.dataset.openEvent));
      });
    });
  }

  async function loadArchivedMemories() {
    if (!requireUserId()) return;
    const list = $("#archived-list");
    const count = $("#archived-count");
    if (!list) return;
    let memories;
    try {
      memories = await api(
        "/api/memories/archived?user_id=" + encodeURIComponent(state.userId)
      );
    } catch (err) {
      list.innerHTML =
        '<div class="empty">读取失败：' + esc(err.message) + "</div>";
      return;
    }
    if (count) count.textContent = memories.length ? memories.length + " 条" : "";
    if (!memories.length) {
      list.innerHTML = '<div class="empty">没有归档的记忆。</div>';
      return;
    }
    list.innerHTML = memories
      .map(function (memory) {
        return (
          '<div class="version"><div class="memory-text">' +
          esc(memory.content) + "</div>" +
          '<div class="version-meta"><span>归档于 ' +
          esc(fmtTime(memory.archived_at)) + "</span></div>" +
          '<div class="version-actions">' +
          '<button class="btn small ok" type="button" data-restore-memory="' +
          memory.id +
          '">恢复</button></div></div>'
        );
      })
      .join("");
    list.querySelectorAll("[data-restore-memory]").forEach(function (button) {
      button.addEventListener("click", function () {
        restoreMemory(Number(button.dataset.restoreMemory), button);
      });
    });
  }

  async function restoreMemory(memoryId, button) {
    if (!requireUserId()) return;
    button.disabled = true;
    try {
      await api("/api/memories/" + memoryId + "/restore?user_id=" +
        encodeURIComponent(state.userId), {
        method: "POST",
        json: { user_id: Number(state.userId) },
      });
      state.memoryIndex = null;
      showBanner("记忆已恢复，重新参与回复。", "success");
      loadApprovedMemories();
      loadArchivedMemories();
    } catch (err) {
      button.disabled = false;
      showBanner("恢复失败：" + err.message, "error", false);
    }
  }

  async function editMemory(memoryId, button) {
    if (!requireUserId()) return;
    const card = button.closest(".version");
    const current = card ? card.querySelector(".memory-text") : null;
    const next = window.prompt(
      "修改这条记忆（改完立即生效，并会重新计算检索向量）：",
      current ? current.textContent : ""
    );
    if (next === null) return;
    const content = next.trim();
    if (!content) {
      showBanner("记忆内容不能为空。", "error", false);
      return;
    }
    button.disabled = true;
    try {
      await api("/api/memories/" + memoryId, {
        method: "PATCH",
        json: { user_id: Number(state.userId), content: content },
      });
      state.memoryIndex = null;
      showBanner("记忆已更新。", "success");
      loadApprovedMemories();
    } catch (err) {
      button.disabled = false;
      showBanner("修改失败：" + err.message, "error", false);
    }
  }

  async function deleteMemory(memoryId) {
    if (!requireUserId()) return;
    if (!window.confirm("删除后这条记忆不再参与回复，确认删除？")) return;
    try {
      await api(
        "/api/memories/" +
          memoryId +
          "?user_id=" +
          encodeURIComponent(state.userId),
        { method: "DELETE" }
      );
      state.memoryIndex = null;
      showBanner("记忆已删除，不再参与回复。", "success");
      loadApprovedMemories();
      loadArchivedMemories();
    } catch (err) {
      showBanner("删除失败：" + err.message, "error", false);
    }
  }

  async function loadMemories() {
    if (!requireUserId()) return;
    const list = $("#memory-list");
    if (!list) return;

    let proposals;
    try {
      proposals = await api(
        "/api/memories/proposals?user_id=" + encodeURIComponent(state.userId)
      );
    } catch (err) {
      list.innerHTML = '<div class="empty">加载失败：' + esc(err.message) + "</div>";
      return;
    }

    const count = $("#memories-count");
    if (count) count.textContent = proposals.length ? proposals.length + " 条待审核" : "";

    if (!proposals.length) {
      list.innerHTML =
        '<div class="empty">没有待审核的候选记忆。记录一条反馈（接受或修改）后，系统会异步整理出候选。</div>';
      return;
    }

    list.innerHTML = proposals
      .map(function (p) {
        return (
          '<article class="version">' +
          (p.contact_name
            ? '<div class="version-meta"><span>联系人：' +
              esc(p.contact_name) +
              "</span></div>"
            : "") +
          (p.conflict_memory_id
            ? '<div class="version-meta"><span class="warn">⚠ 与现有记忆 #' +
              esc(p.conflict_memory_id) +
              " 可能冲突，批准前请先核对</span></div>"
            : "") +
          '<div class="memory-text">' +
          esc(p.content) +
          "</div>" +
          '<div class="version-meta">' +
          "<span>候选 #" + esc(p.id) + "</span>" +
          "<span>来源事件 " + esc((p.source_event_ids || []).length) + " 条</span>" +
          "<span>" + esc(fmtTime(p.created_at)) + "</span>" +
          "</div>" +
          ((p.source_event_ids || []).length
            ? '<div class="version-actions">' +
              '<button class="btn small" type="button" data-evidence-toggle="p' +
              esc(p.id) +
              '">查看证据</button></div>' +
              '<div class="claim-group" data-evidence-list="p' +
              esc(p.id) +
              '" hidden><h4>证据消息</h4><ul>' +
              p.source_event_ids
                .map(function (eventId) {
                  return (
                    '<li><button class="btn small ghost" type="button" data-open-event="' +
                    eventId +
                    '">事件 #' +
                    eventId +
                    "</button></li>"
                  );
                })
                .join("") +
              "</ul></div>"
            : "") +
          '<div class="action-bar">' +
          '<button class="btn primary" type="button" data-review="approved" data-id="' +
          esc(p.id) +
          '">批准</button>' +
          '<button class="btn ghost" type="button" data-review="rejected" data-id="' +
          esc(p.id) +
          '">拒绝</button>' +
          "</div>" +
          "</article>"
        );
      })
      .join("");

    list.querySelectorAll("button[data-review]").forEach(function (button) {
      button.addEventListener("click", function () {
        reviewProposal(Number(button.dataset.id), button.dataset.review);
      });
    });
    list.querySelectorAll("[data-evidence-toggle]").forEach(function (button) {
      button.addEventListener("click", function () {
        const panel = list.querySelector(
          '[data-evidence-list="' + button.dataset.evidenceToggle + '"]'
        );
        if (panel) panel.hidden = !panel.hidden;
      });
    });
    list.querySelectorAll("[data-open-event]").forEach(function (button) {
      button.addEventListener("click", function () {
        openEventFromAnywhere(Number(button.dataset.openEvent));
      });
    });
  }

  async function reviewProposal(proposalId, action) {
    if (!requireUserId()) return;
    const buttons = $$('#memory-list button[data-id="' + proposalId + '"]');
    buttons.forEach(function (b) {
      b.disabled = true;
    });
    setMsg(
      "memories-msg",
      action === "approved" ? "批准中…" : "拒绝中…",
      "info"
    );

    try {
      const data = await api("/api/memories/proposals/" + proposalId + "/review", {
        method: "POST",
        json: { action: action, user_id: Number(state.userId) },
      });
      setMsg(
        "memories-msg",
        action === "approved"
          ? "已批准，写入长期记忆（memory #" + data.memory_id + "）。"
          : "已拒绝，这条候选不会保存。",
        "success"
      );
      loadMemories();
    } catch (err) {
      setMsg("memories-msg", "操作失败：" + err.message, "error");
      buttons.forEach(function (b) {
        b.disabled = false;
      });
    }
  }

  /* ---------- persona view ---------- */

  function renderPersonaView() {
    stopTimer("events", "events-poll");
    stopTimer("detail", "detail-poll");
    $("#app").innerHTML =
      '<section class="panel">' +
      '<div class="panel-head"><h2>人格蒸馏</h2><span class="sub" id="persona-poll"></span></div>' +
      '<p class="hint">需要至少 3 条已分析（ready）的事件。蒸馏是异步任务：提交后页面会自动轮询版本状态。</p>' +
      '<div class="action-bar">' +
      '<button id="distill-btn" class="btn primary" type="button">开始蒸馏</button>' +
      '<button id="refresh-versions" class="btn small" type="button">刷新</button>' +
      '<span id="distill-msg" class="msg"></span>' +
      "</div>" +
      '<div id="distill-task"></div>' +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>版本列表</h2><span class="sub" id="versions-count"></span></div>' +
      '<div id="persona-msg" class="msg"></div>' +
      '<div id="version-list" class="version-list"><div class="empty">加载中…</div></div>' +
      "</section>";

    $("#distill-btn").addEventListener("click", distillPersona);
    $("#refresh-versions").addEventListener("click", function () {
      loadPersona();
    });
    loadPersona();
  }

  async function distillPersona() {
    if (!requireUserId()) return;
    const button = $("#distill-btn");
    if (button) button.disabled = true;
    setMsg("distill-msg", "提交蒸馏任务…", "info");
    try {
      const data = await api("/api/persona/distill", {
        method: "POST",
        json: { user_id: Number(state.userId) },
      });
      state.personaWait = {
        started: Date.now(),
        taskId: data.task_id,
        versionId: data.version_id == null ? null : data.version_id,
        fingerprint: data.material_fingerprint || null,
      };
      $("#distill-task").innerHTML =
        '<span class="request-id">task_id：' +
        esc(String(data.task_id)) +
        "</span>";
      setMsg(
        "distill-msg",
        "已排队蒸馏（材料 " + data.material_count + " 条）。正在轮询版本状态…",
        "success"
      );
      await loadPersona();
    } catch (err) {
      setMsg("distill-msg", "蒸馏请求失败：" + err.message, "error");
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function loadPersona(options) {
    const silent = !!(options && options.silent);
    if (!requireUserId()) return;
    if (state.busy.persona) return;
    state.busy.persona = true;
    if (!silent) {
      setMsg("persona-msg", "", "info");
      state.pollStarted.persona = Date.now();
    }
    try {
      const versions = await api(
        "/api/persona/versions?user_id=" + encodeURIComponent(state.userId)
      );
      if (!$("#version-list")) return;
      renderVersions(versions);
      updatePersonaPolling(versions);
    } catch (err) {
      stopTimer("persona", "persona-poll");
      setMsg("persona-msg", "加载人格版本失败：" + err.message, "error");
    } finally {
      state.busy.persona = false;
    }
  }

  function updatePersonaPolling(versions) {
    const building = versions.some((v) => v.status === "building");
    const wait = state.personaWait;

    if (wait) {
      const ours = versions.find(function (v) {
        if (wait.versionId != null && v.id === wait.versionId) return true;
        return wait.fingerprint && v.material_fingerprint === wait.fingerprint;
      });
      if (ours && ours.status !== "building") {
        state.personaWait = null;
        if (ours.status === "ready") {
          showBanner("人格版本 #" + ours.id + " 已构建完成。", "success");
        } else if (ours.status === "failed") {
          showBanner(
            "人格版本 #" + ours.id + " 构建失败：" + (ours.error || "未知错误"),
            "error",
            false
          );
        }
      } else if (!ours && Date.now() - wait.started > PERSONA_WAIT_MS) {
        state.personaWait = null;
        state.pollStarted.persona = null;
        stopTimer("persona", "persona-poll");
        setMsg(
          "persona-msg",
          "已等待 10 分钟仍没有新版本。任务可能仍在排队，或在等待模型供应商限流后自动重试；请稍后点“刷新”。",
          "error"
        );
        return;
      }
    }

    if (!state.personaWait && !building) {
      state.pollStarted.persona = null;
      stopTimer("persona", "persona-poll");
      return;
    }
    if (!state.pollStarted.persona) state.pollStarted.persona = Date.now();
    if (Date.now() - state.pollStarted.persona > PERSONA_WAIT_MS) {
      // A version stuck in `building` (or a task that never creates one) must
      // not keep the page polling forever.
      state.pollStarted.persona = null;
      state.personaWait = null;
      stopTimer("persona", "persona-poll");
      setMsg(
        "persona-msg",
        "自动刷新已持续 10 分钟，页面停止轮询。版本可能仍在构建或等待供应商限流；请稍后点“刷新”继续查看。",
        "error"
      );
      return;
    }
    startTimer("persona", function () {
      loadPersona({ silent: true });
    }, POLL_MS, "persona-poll");
  }

  function coverageLabel(coverage) {
    if (coverage == null) return "—";
    const n = Number(coverage);
    if (!Number.isFinite(n)) return "—";
    return (n <= 1 ? Math.round(n * 100) : Math.round(n)) + "%";
  }

  function renderVersions(versions) {
    const listEl = $("#version-list");
    if (!listEl) return;
    const countEl = $("#versions-count");
    if (countEl) countEl.textContent = "共 " + versions.length + " 个版本";
    if (!versions.length) {
      listEl.innerHTML =
        '<div class="empty">还没有人格版本。准备至少 3 条 ready 事件后点“开始蒸馏”。</div>';
      return;
    }

    // Newest version first.
    const ordered = versions.slice().sort(function (a, b) {
      return (b.version || 0) - (a.version || 0);
    });
    listEl.innerHTML = "";
    ordered.forEach(function (v) {
      const meta = VERSION_STATUS[v.status] || {
        label: v.status,
        cls: "pending",
      };
      const expanded = state.expandedVersions.has(v.id);
      const buildingSeconds =
        v.status === "building" ? elapsedSince(v.created_at) : null;
      const card = document.createElement("article");
      card.className = "version";
      card.dataset.version = v.id;

      let html =
        '<div class="version-head">' +
        '<span class="version-title">版本 #' +
        esc(v.version) +
        "</span>" +
        '<span class="badge ' +
        esc(meta.cls) +
        '">' +
        esc(meta.label) +
        "</span>" +
        (v.active ? '<span class="badge active">当前生效</span>' : "") +
        "</div>" +
        '<div class="version-meta">' +
        "<span>材料 " +
        esc(v.material_count) +
        " 条</span>" +
        "<span>覆盖 " +
        esc(coverageLabel(v.coverage)) +
        "</span>" +
        "<span>创建 " +
        esc(fmtTime(v.created_at)) +
        "</span>" +
        (v.finished_at
          ? "<span>完成 " + esc(fmtTime(v.finished_at)) + "</span>"
          : "") +
        (buildingSeconds != null
          ? "<span>已构建 " + esc(fmtSeconds(buildingSeconds)) + "</span>"
          : "") +
        "</div>";

      if (v.error) {
        html += '<div class="hint bad">错误：' + esc(v.error) + "</div>";
      }
      if (buildingSeconds != null && buildingSeconds > 60) {
        // Distinguish "working" from "waiting for the provider": a task parked
        // by a 429 stays building with no progress, so say so out loud.
        html +=
          '<div class="hint warn">仍在构建。若持续数分钟没有进展，可能是在等待模型供应商限流（429 后会自动重试，任务不会丢失）。</div>';
      }

      html +=
        '<div class="version-actions">' +
        '<button class="btn small" type="button" data-expand="' +
        esc(v.id) +
        '">' +
        (expanded ? "收起结论" : "查看结论") +
        "</button>" +
        (v.status === "ready" && !v.active
          ? '<button class="btn small primary" type="button" data-activate="' +
            esc(v.id) +
            '">使用这一版</button>'
          : "") +
        "</div>";

      card.innerHTML = html;

      const expandButton = card.querySelector('[data-expand="' + v.id + '"]');
      if (expandButton) {
        expandButton.addEventListener("click", function () {
          toggleVersionDetail(v.id);
        });
      }
      const activateButton = card.querySelector('[data-activate="' + v.id + '"]');
      if (activateButton) {
        activateButton.addEventListener("click", function () {
          activateVersion(v.id);
        });
      }

      if (expanded) {
        const box = document.createElement("div");
        box.className = "version-detail";
        box.dataset.detailBox = v.id;
        box.innerHTML =
          state.versionDetailHtml.get(v.id) ||
          '<div class="empty">展开以加载结论…</div>';
        attachEvidenceHandlers(box);
        card.appendChild(box);
      }

      listEl.appendChild(card);
    });
  }

  async function toggleVersionDetail(versionId) {
    if (!requireUserId()) return;
    const card = document.querySelector('[data-version="' + versionId + '"]');
    if (!card) return;

    if (state.expandedVersions.has(versionId)) {
      state.expandedVersions.delete(versionId);
      const box = card.querySelector('[data-detail-box="' + versionId + '"]');
      if (box) box.remove();
      const button = card.querySelector('[data-expand="' + versionId + '"]');
      if (button) button.textContent = "查看结论";
      return;
    }

    state.expandedVersions.add(versionId);
    let box = card.querySelector('[data-detail-box="' + versionId + '"]');
    if (!box) {
      box = document.createElement("div");
      box.className = "version-detail";
      box.dataset.detailBox = versionId;
      card.appendChild(box);
    }
    const button = card.querySelector('[data-expand="' + versionId + '"]');
    if (button) button.textContent = "收起结论";
    box.innerHTML = '<div class="empty">加载中…</div>';

    try {
      const detail = await api(
        "/api/persona/versions/" +
          encodeURIComponent(versionId) +
          "?user_id=" +
          encodeURIComponent(state.userId)
      );
      const html = renderVersionDetail(detail);
      state.versionDetailHtml.set(versionId, html);
      box.innerHTML = html;
      attachEvidenceHandlers(box);
    } catch (err) {
      box.innerHTML =
        '<div class="hint bad">加载版本详情失败：' + esc(err.message) + "</div>";
    }
  }

  function renderVersionDetail(detail) {
    const claims = detail.claims || [];
    if (!claims.length) {
      return '<div class="empty">该版本没有结论（claims 为空）。</div>';
    }
    const order = ["interaction", "personality", "procedure", "memory"];
    const DIMENSION_LABEL = {
      personality: "性格与价值观",
      procedure: "做事方式",
      interaction: "说话风格",
      memory: "记忆与经历",
      other: "未分类",
    };
    const EVIDENCE_LABEL = {
      verbatim: "原话",
      artifact: "文本材料",
      impression: "推断",
    };
    const groups = new Map();
    claims.forEach(function (claim) {
      const key = claim.dimension || "other";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(claim);
    });
    const dimensions = order
      .filter((d) => groups.has(d))
      .concat(Array.from(groups.keys()).filter((d) => order.indexOf(d) === -1));

    let html = "";
    dimensions.forEach(function (dimension) {
      html +=
        '<div class="claim-group"><h4>' +
        esc(DIMENSION_LABEL[dimension] || dimension) +
        "（" + groups.get(dimension).length + "）" +
        "</h4><ul>";
      groups.get(dimension).forEach(function (claim) {
        const ids = claim.evidence_event_ids || [];
        html +=
          "<li>" +
          esc(claim.text) +
          ' <span class="event-meta">（' +
          esc(EVIDENCE_LABEL[claim.evidence_level] || claim.evidence_level || "?") +
          " · 证据 " +
          ids.length +
          " 条）</span>" +
          (ids.length
            ? ' <button class="btn small ghost" type="button" data-evidence-toggle="c' +
              esc(claim.id) +
              '">查看证据</button>' +
              '<div class="claim-group" data-evidence-list="c' +
              esc(claim.id) +
              '" hidden><ul>' +
              ids
                .map(function (eventId) {
                  return (
                    '<li><button class="btn small ghost" type="button" data-open-event="' +
                    eventId +
                    '">事件 #' +
                    eventId +
                    "</button></li>"
                  );
                })
                .join("") +
              "</ul></div>"
            : "") +
          "</li>";
      });
      html += "</ul></div>";
    });

    const conflicts = detail.conflicts || [];
    if (conflicts.length) {
      html += '<div class="claim-group"><h4>未解决的冲突</h4><ul class="conflict-list">';
      conflicts.forEach(function (conflict) {
        html +=
          "<li>" +
          esc(conflict.a) +
          " ↔ " +
          esc(conflict.b) +
          (conflict.note ? "（" + esc(conflict.note) + "）" : "") +
          "</li>";
      });
      html += "</ul></div>";
    }
    return html;
  }

  async function activateVersion(versionId) {
    if (!requireUserId()) return;
    const buttons = $$('[data-activate="' + versionId + '"]');
    buttons.forEach(function (b) {
      b.disabled = true;
    });
    try {
      await api(
        "/api/persona/versions/" +
          encodeURIComponent(versionId) +
          "/activate",
        { method: "POST", json: { user_id: Number(state.userId) } }
      );
      showBanner("已切换生效版本为 #" + versionId + "。", "success");
      await loadPersona();
    } catch (err) {
      showBanner("切换版本失败：" + err.message, "error", false);
      buttons.forEach(function (b) {
        b.disabled = false;
      });
    }
  }

  /* ---------- boot ---------- */

  function init() {
    $$(".tab").forEach(function (tab) {
      tab.addEventListener("click", function () {
        switchView(tab.dataset.view);
      });
    });
    const apiBaseEl = $("#api-base");
    if (apiBaseEl) {
      apiBaseEl.textContent = API_BASE ? "API " + API_BASE : "同源 API";
    }
    const signOut = $("#sign-out");
    if (signOut) signOut.addEventListener("click", signOutRemote);
    bootstrapSession();
  }

  /* ---------- login ---------- */

  async function bootstrapSession() {
    try {
      const me = await api("/api/auth/me");
      state.userId = String(me.user_id);
      state.email = me.email;
      const who = $("#who");
      if (who) who.textContent = me.email;
      const out = $("#sign-out");
      if (out) out.hidden = false;
      render();
    } catch (_) {
      state.userId = "";
      state.email = "";
      renderLogin("");
    }
  }

  function renderLogin(message) {
    const who = $("#who");
    if (who) who.textContent = "";
    const out = $("#sign-out");
    if (out) out.hidden = true;
    $("#app").innerHTML =
      '<section class="panel login-card">' +
      "<h2>登录</h2>" +
      '<p class="hint">用邮箱和密码登录。身份由服务端的登录会话决定，不再需要手填用户 ID。</p>' +
      '<div class="field"><label for="login-email">邮箱</label>' +
      '<input id="login-email" type="email" autocomplete="username" /></div>' +
      '<div class="field"><label for="login-password">密码</label>' +
      '<input id="login-password" type="password" autocomplete="current-password" /></div>' +
      '<div class="action-bar">' +
      '<button id="login-submit" class="btn primary" type="button">登录</button>' +
      '<span id="login-msg" class="msg"></span></div>' +
      (message ? '<p class="hint bad">' + esc(message) + "</p>" : "") +
      "</section>";
    $("#login-submit").addEventListener("click", doLogin);
    $("#login-password").addEventListener("keydown", function (e) {
      if (e.key === "Enter") doLogin();
    });
    const email = $("#login-email");
    if (email) email.focus();
  }

  async function doLogin() {
    const emailEl = $("#login-email");
    const passwordEl = $("#login-password");
    const email = emailEl ? emailEl.value.trim() : "";
    const password = passwordEl ? passwordEl.value : "";
    if (!email || !password) {
      setMsg("login-msg", "邮箱和密码都要填。", "error");
      return;
    }
    const button = $("#login-submit");
    if (button) button.disabled = true;
    try {
      await api("/api/auth/login", {
        method: "POST",
        json: { email: email, password: password },
      });
      await bootstrapSession();
    } catch (err) {
      if (button) button.disabled = false;
      setMsg(
        "login-msg",
        err.status === 429
          ? "尝试次数太多，请过几分钟再试。"
          : err.message || "登录失败",
        "error"
      );
    }
  }

  async function signOutRemote() {
    try {
      await api("/api/auth/logout", { method: "POST" });
    } catch (_) {
      /* signing out locally is enough */
    }
    state.userId = "";
    location.reload();
  }

  /* ---------- account view ---------- */

  /* ---------- contacts view ---------- */

  const RELATION_LABEL = {
    family: "家人",
    friend: "朋友",
    colleague: "同事",
    client: "客户",
    other: "其他",
  };

  var AUTO_REPLY_LABEL = {
    0: "不自动回复",
    1: "只出草稿",
    2: "自动发送",
  };

  function renderContactsView() {
    stopAllTimers();
    $("#app").innerHTML =
      '<section class="panel">' +
      '<div class="panel-head"><h2>联系人</h2>' +
      '<span class="sub">同一个人的多个平台账号合并成一个联系人；记忆按联系人归属</span>' +
      '<button id="contacts-refresh" class="btn small" type="button">刷新</button></div>' +
      '<p class="hint">只有你手动建立的联系人，系统不会自己猜。建档后，这个人的消息会自动挂到他名下；给他记的事实只影响和他的回复。</p>' +
      '<div class="row">' +
      '<div class="field"><label for="contact-name">名字</label>' +
      '<input id="contact-name" type="text" placeholder="例如 妈妈 / 客户王" /></div>' +
      '<div class="field"><label for="contact-relation">关系</label>' +
      '<select id="contact-relation">' +
      Object.entries(RELATION_LABEL)
        .map(([k, v]) => '<option value="' + k + '">' + v + "</option>")
        .join("") +
      "</select></div>" +
      '<div class="field"><label for="contact-platform">平台</label>' +
      '<select id="contact-platform">' +
      '<option value="whatsapp">WhatsApp</option>' +
      '<option value="telegram">Telegram</option>' +
      '<option value="facebook">Messenger</option>' +
      '<option value="import">导入</option>' +
      "</select></div>" +
      '<div class="field"><label for="contact-handle">账号（对方 ID）</label>' +
      '<input id="contact-handle" type="text" placeholder="手机号或数字 ID" /></div>' +
      '<button id="contact-create" class="btn primary" type="button">新建联系人</button>' +
      '<span id="contact-msg" class="msg"></span>' +
      "</div></section>" +
      '<section class="panel"><div id="contacts-body"><div class="empty">加载中…</div></div></section>';

    $("#contacts-refresh").addEventListener("click", loadContacts);
    $("#contact-create").addEventListener("click", createContact);
    loadContacts();
  }

  async function createContact() {
    if (!requireUserId()) return;
    const name = $("#contact-name").value.trim();
    const handle = $("#contact-handle").value.trim();
    if (!name) {
      setMsg("contact-msg", "名字不能为空。", "error");
      return;
    }
    const body = {
      user_id: Number(state.userId),
      display_name: name,
      relation: $("#contact-relation").value,
      accounts: handle
        ? [{ platform: $("#contact-platform").value, handle: handle }]
        : [],
    };
    const button = $("#contact-create");
    button.disabled = true;
    try {
      await api("/api/contacts?user_id=" + encodeURIComponent(state.userId), {
        method: "POST",
        json: body,
      });
      $("#contact-name").value = "";
      $("#contact-handle").value = "";
      setMsg("contact-msg", "已建立联系人：" + name, "success");
      loadContacts();
    } catch (err) {
      setMsg(
        "contact-msg",
        err.status === 409 ? "同名联系人已存在，或这个账号已属于别人。" : "创建失败：" + err.message,
        "error"
      );
    } finally {
      button.disabled = false;
    }
  }

  async function loadContacts() {
    if (!requireUserId()) return;
    const box = $("#contacts-body");
    if (!box) return;
    let rows;
    try {
      rows = await api(
        "/api/contacts?user_id=" + encodeURIComponent(state.userId)
      );
    } catch (err) {
      box.innerHTML =
        '<div class="usage-error">读取失败：' + esc(err.message) + "</div>";
      return;
    }
    if (!rows.length) {
      box.innerHTML =
        '<div class="empty">还没有联系人。上面的表单建一个，或先给某个账号补上平台账号。</div>';
      return;
    }
    box.innerHTML = rows
      .map(function (c) {
        const accounts = (c.accounts || [])
          .map((a) => esc(a.platform) + " · " + esc(a.handle))
          .join("，");
        return (
          '<div class="version"><div class="version-head">' +
          '<span class="version-title">' + esc(c.display_name) + "</span>" +
          (c.relation
            ? '<span class="badge active">' +
              esc(RELATION_LABEL[c.relation] || c.relation) +
              "</span>"
            : "") +
          '<span class="event-meta">#' + esc(c.id) + "</span></div>" +
          '<div class="version-meta"><span>账号：' +
          (accounts || "（未绑定）") +
          "</span></div>" +
          (c.note
            ? '<div class="version-meta"><span>备注：' + esc(c.note) + "</span></div>"
            : "") +
          '<div class="version-meta"><span' +
          (c.auto_reply_level >= 2 ? ' class="warn"' : "") +
          ">自动回复：" +
          esc(AUTO_REPLY_LABEL[c.auto_reply_level] || c.auto_reply_level) +
          "</span></div>" +
          '<div class="version-actions">' +
          '<button class="btn small" type="button" data-contact-memories="' +
          c.id +
          '">看他的记忆</button>' +
          '<button class="btn small" type="button" data-contact-level="' +
          c.id +
          '" data-current="' + esc(c.auto_reply_level) +
          '">改自动回复</button>' +
          '<button class="btn small" type="button" data-contact-rename="' +
          c.id +
          '" data-current="' + esc(c.display_name) +
          '">改名</button>' +
          '<button class="btn small danger" type="button" data-contact-delete="' +
          c.id +
          '" data-name="' + esc(c.display_name) +
          '">删除</button>' +
          "</div>" +
          '<div class="claim-group" data-contact-panel="' + c.id + '" hidden></div>' +
          "</div>"
        );
      })
      .join("");

    box.querySelectorAll("[data-contact-memories]").forEach(function (b) {
      b.addEventListener("click", function () {
        showContactMemories(Number(b.dataset.contactMemories), b);
      });
    });
    box.querySelectorAll("[data-contact-rename]").forEach(function (b) {
      b.addEventListener("click", function () {
        renameContact(Number(b.dataset.contactRename), b.dataset.current);
      });
    });
    box.querySelectorAll("[data-contact-level]").forEach(function (b) {
      b.addEventListener("click", function () {
        setAutoReplyLevel(Number(b.dataset.contactLevel), Number(b.dataset.current));
      });
    });
    box.querySelectorAll("[data-contact-delete]").forEach(function (b) {
      b.addEventListener("click", function () {
        deleteContact(Number(b.dataset.contactDelete), b.dataset.name);
      });
    });
  }

  async function showContactMemories(contactId, button) {
    const panel = document.querySelector('[data-contact-panel="' + contactId + '"]');
    if (!panel) return;
    if (!panel.hidden) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    panel.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const rows = await api(
        "/api/memories?user_id=" + encodeURIComponent(state.userId) +
          "&contact_id=" + contactId
      );
      panel.innerHTML = rows.length
        ? "<h4>这个人的记忆（" + rows.length + " 条）</h4><ul>" +
          rows.map((m) => "<li>" + esc(m.content) + "</li>").join("") +
          "</ul>"
        : '<div class="hint">这个人名下还没有记忆。全局记忆不显示在这里。</div>';
    } catch (err) {
      panel.innerHTML = '<div class="hint bad">读取失败：' + esc(err.message) + "</div>";
    }
  }

  async function renameContact(contactId, current) {
    const next = window.prompt("新的名字：", current || "");
    if (next === null) return;
    const name = next.trim();
    if (!name) return;
    try {
      await api(
        "/api/contacts/" + contactId + "?user_id=" + encodeURIComponent(state.userId),
        { method: "PATCH", json: { user_id: Number(state.userId), display_name: name } }
      );
      showBanner("已改名为 " + name + "。", "success");
      loadContacts();
    } catch (err) {
      showBanner("改名失败：" + err.message, "error", false);
    }
  }

  async function setAutoReplyLevel(contactId, current) {
    // Level 2 sends real messages in the user's name, so it gets a warning the
    // other two do not; a mis-click there is not undoable.
    const answer = window.prompt(
      "自动回复级别（0 不自动 / 1 只出草稿 / 2 自动发送）：\n\n" +
        "2 会以你的身份直接把回复发给对方，发错了收不回来。",
      String(current || 0)
    );
    if (answer === null) return;
    const level = Number(String(answer).trim());
    if (![0, 1, 2].includes(level)) {
      showBanner("级别只能是 0、1 或 2。", "error", false);
      return;
    }
    if (level === 2 && !window.confirm("确定让系统自动回复这个人吗？")) return;
    try {
      await api(
        "/api/contacts/" + contactId + "?user_id=" + encodeURIComponent(state.userId),
        {
          method: "PATCH",
          json: { user_id: Number(state.userId), auto_reply_level: level },
        }
      );
      showBanner("已设为：" + AUTO_REPLY_LABEL[level], "success");
      loadContacts();
    } catch (err) {
      showBanner("设置失败：" + err.message, "error", false);
    }
  }

  async function deleteContact(contactId, name) {
    if (
      !window.confirm(
        "删除联系人「" + name + "」？\n\n他名下的记忆会变成全局记忆，他的消息保留但不再有档案。"
      )
    ) {
      return;
    }
    try {
      await api(
        "/api/contacts/" + contactId + "?user_id=" + encodeURIComponent(state.userId),
        { method: "DELETE" }
      );
      showBanner("联系人已删除。", "success");
      loadContacts();
    } catch (err) {
      showBanner("删除失败：" + err.message, "error", false);
    }
  }

  function renderAccountView() {
    stopAllTimers();
    $("#app").innerHTML =
      '<section class="panel">' +
      '<div class="panel-head"><h2>当前账号</h2></div>' +
      '<p class="usage-body">' +
      esc(state.email) +
      ' <span class="event-meta">ID ' +
      esc(state.userId) +
      "</span></p>" +
      '<div class="action-bar">' +
      '<button id="logout-others" class="btn" type="button">登出其他设备</button>' +
      '<span id="logout-msg" class="msg"></span>' +
      "</div>" +
      '<p class="hint">在其他设备上登录过、现在想让它们全部下线时用这个；本机保持登录。</p>' +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>登录记录</h2>' +
      '<span class="sub">最近 20 次，新→旧</span>' +
      '<button id="login-history-refresh" class="btn small" type="button">刷新</button></div>' +
      '<p class="hint">看到不认识的地址或设备，说明密码可能已泄露：先改密码，再「登出其他设备」。</p>' +
      '<div id="login-history"><div class="empty">读取中…</div></div>' +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>修改密码</h2>' +
      '<span class="sub">需要先填当前密码</span></div>' +
      '<div class="row">' +
      '<div class="field"><label for="pwd-old">当前密码</label>' +
      '<input id="pwd-old" type="password" autocomplete="current-password" /></div>' +
      '<div class="field"><label for="pwd-new">新密码（至少 8 位）</label>' +
      '<input id="pwd-new" type="password" autocomplete="new-password" /></div>' +
      '<div class="field"><label for="pwd-confirm">再填一次新密码</label>' +
      '<input id="pwd-confirm" type="password" autocomplete="new-password" /></div>' +
      '<button id="pwd-submit" class="btn primary" type="button">保存新密码</button>' +
      '<span id="pwd-msg" class="msg"></span>' +
      "</div></section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>系统状态</h2></div>' +
      '<div id="system-status"><div class="empty">读取中…</div></div>' +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>导出我的数据</h2>' +
      '<span class="sub">全部消息、回复、记忆与人格版本，打包成一个 JSON</span></div>' +
      '<div class="action-bar">' +
      '<button id="export-submit" class="btn" type="button">导出 JSON</button>' +
      '<span id="export-msg" class="msg"></span></div>' +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>新建账号</h2>' +
      '<span class="sub">不填密码的账号暂时无法登录，需在服务器用 set_password 设置</span></div>' +
      '<div class="row">' +
      '<div class="field"><label for="new-user-email">邮箱</label>' +
      '<input id="new-user-email" type="email" autocomplete="off" /></div>' +
      '<div class="field"><label for="new-user-password">初始密码（可空，至少 8 位）</label>' +
      '<input id="new-user-password" type="password" autocomplete="new-password" /></div>' +
      '<button id="new-user-submit" class="btn primary" type="button">创建</button>' +
      '<span id="new-user-msg" class="msg"></span>' +
      "</div></section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>所有账号</h2>' +
      '<button id="accounts-refresh" class="btn small" type="button">刷新</button></div>' +
      '<div id="accounts-body"><div class="empty">加载中…</div></div>' +
      "</section>" +
      '<section class="panel">' +
      '<div class="panel-head"><h2>删除我的账号</h2>' +
      '<span class="sub">连同全部消息、记忆与人格版本，无法恢复；建议先导出</span></div>' +
      '<div class="row">' +
      '<div class="field"><label for="delete-password">输入当前密码确认</label>' +
      '<input id="delete-password" type="password" autocomplete="current-password" /></div>' +
      '<button id="delete-submit" class="btn danger" type="button">永久删除我的账号</button>' +
      '<span id="delete-msg" class="msg"></span>' +
      "</div></section>";

    $("#pwd-submit").addEventListener("click", changeOwnPassword);
    $("#logout-others").addEventListener("click", logoutOtherDevices);
    $("#login-history-refresh").addEventListener("click", loadLoginHistory);
    $("#export-submit").addEventListener("click", exportMyData);
    $("#new-user-submit").addEventListener("click", createAccount);
    $("#accounts-refresh").addEventListener("click", loadAccounts);
    $("#delete-submit").addEventListener("click", deleteMyAccount);
    loadAccounts();
    loadSystemStatus();
    loadLoginHistory();
  }

  async function loadLoginHistory() {
    const box = $("#login-history");
    if (!box) return;
    let data;
    try {
      data = await api(
        "/api/auth/login-history?user_id=" +
          encodeURIComponent(state.userId) +
          "&limit=20"
      );
    } catch (err) {
      box.innerHTML =
        '<div class="usage-error">读取失败：' + esc(err.message) + "</div>";
      return;
    }
    const attempts = data.attempts || [];
    if (!attempts.length) {
      box.innerHTML = '<div class="empty">还没有登录记录。</div>';
      return;
    }
    box.innerHTML = attempts
      .map(function (a) {
        const agent = a.user_agent || "（未提供）";
        return (
          '<div class="version">' +
          '<div class="version-head">' +
          '<span class="badge ' +
          (a.success ? "active" : "") +
          '">' +
          (a.success ? "成功" : "失败") +
          "</span>" +
          '<span class="version-title">' + esc(a.ip || "（未知地址）") + "</span>" +
          '<span class="event-meta">' + esc(fmtTime(a.created_at)) + "</span>" +
          "</div>" +
          '<div class="version-meta"><span title="' + esc(agent) + '">' +
          esc(agent.length > 90 ? agent.slice(0, 90) + "…" : agent) +
          "</span></div>" +
          "</div>"
        );
      })
      .join("");
  }

  async function loadSystemStatus() {
    if (!requireUserId()) return;
    const box = $("#system-status");
    if (!box) return;
    let status;
    try {
      status = await api(
        "/api/system-status?user_id=" + encodeURIComponent(state.userId)
      );
    } catch (err) {
      box.innerHTML =
        '<div class="usage-error">读取失败：' + esc(err.message) + "</div>";
      return;
    }
    const pairs = [];
    const gateways = status.gateways || {};
    [
      ["telegram", "Telegram"],
      ["whatsapp", "WhatsApp"],
      ["facebook", "Messenger"],
    ].forEach(function (entry) {
      const on = !!(gateways[entry[0]] && gateways[entry[0]].configured);
      pairs.push([
        entry[1],
        '<span class="badge ' + (on ? "done" : "pending") + '">' +
          (on ? "已配置" : "未配置") + "</span>",
      ]);
    });
    const media = status.media || {};
    [
      ["图片识别（OCR）", media.ocr],
      ["语音转写（ASR）", media.asr],
    ].forEach(function (entry) {
      pairs.push([
        entry[0],
        '<span class="badge ' + (entry[1] ? "done" : "pending") + '">' +
          (entry[1] ? "已配置" : "未配置") + "</span>",
      ]);
    });
    const digest = status.digest || {};
    pairs.push([
      "每日摘要",
      digest.enabled
        ? "开启 · 每天 " + esc(digest.hour) + ":00（" + esc(digest.timezone) + "）"
        : "关闭",
    ]);
    if (digest.enabled && digest.last_enqueued_at) {
      pairs.push(["上次摘要任务", esc(fmtTime(digest.last_enqueued_at))]);
    }
    const notify = status.notify || {};
    pairs.push([
      "新消息提醒",
      notify.enabled ? "开启 · 免打扰 " + esc(notify.quiet) : "关闭",
    ]);
    const tasks = status.tasks || {};
    const failed = Number(tasks.failed_24h || 0);
    let taskText = failed ? failed + " 条" : "0 条";
    if (failed && tasks.last_error) {
      taskText +=
        ' <span class="event-meta">最近错误：' +
        esc(String(tasks.last_error).slice(0, 60)) +
        "</span>";
    }
    pairs.push(["24 小时失败任务", taskText]);
    box.innerHTML =
      '<dl class="kv">' +
      pairs
        .map(function (p) {
          return "<dt>" + esc(p[0]) + "</dt><dd>" + p[1] + "</dd>";
        })
        .join("") +
      "</dl>";
  }

  async function deleteMyAccount() {
    const password = $("#delete-password").value;
    if (!password) {
      setMsg("delete-msg", "请输入当前密码。", "error");
      return;
    }
    if (
      !window.confirm(
        "确定永久删除这个账号？消息、记忆、人格版本都会一起消失，无法恢复。"
      )
    ) {
      return;
    }
    const button = $("#delete-submit");
    button.disabled = true;
    try {
      await api("/api/users/me", {
        method: "DELETE",
        json: { password: password },
      });
      state.userId = "";
      location.reload();
    } catch (err) {
      button.disabled = false;
      setMsg(
        "delete-msg",
        err.status === 401 ? "密码不对，没有删除任何东西。" : "删除失败：" + err.message,
        "error"
      );
    }
  }

  async function changeOwnPassword() {
    const oldEl = $("#pwd-old");
    const newEl = $("#pwd-new");
    const confirmEl = $("#pwd-confirm");
    const oldPassword = oldEl.value;
    const newPassword = newEl.value;
    if (!oldPassword || !newPassword) {
      setMsg("pwd-msg", "当前密码和新密码都要填。", "error");
      return;
    }
    if (newPassword.length < 8) {
      setMsg("pwd-msg", "新密码至少 8 位。", "error");
      return;
    }
    if (newPassword !== confirmEl.value) {
      setMsg("pwd-msg", "两次填写的新密码不一致。", "error");
      return;
    }
    const button = $("#pwd-submit");
    button.disabled = true;
    try {
      await api("/api/auth/password", {
        method: "POST",
        json: { old_password: oldPassword, new_password: newPassword },
      });
      oldEl.value = newEl.value = confirmEl.value = "";
      setMsg("pwd-msg", "密码已更换。", "success");
    } catch (err) {
      setMsg("pwd-msg", "修改失败：" + err.message, "error");
    } finally {
      button.disabled = false;
    }
  }

  async function logoutOtherDevices() {
    if (!window.confirm("让其他设备上已登录的会话全部失效？本机不受影响。")) return;
    const button = $("#logout-others");
    button.disabled = true;
    try {
      await api("/api/auth/logout-all", { method: "POST" });
      setMsg("logout-msg", "其他设备已全部登出。", "success");
    } catch (err) {
      setMsg("logout-msg", "操作失败：" + err.message, "error");
    } finally {
      button.disabled = false;
    }
  }

  async function exportMyData() {
    const button = $("#export-submit");
    button.disabled = true;
    setMsg("export-msg", "打包中…", "info");
    try {
      const data = await api("/api/export");
      const blob = new Blob([JSON.stringify(data, null, 2)], {
        type: "application/json",
      });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download =
        "super-agent-export-" +
        new Date().toISOString().slice(0, 10) +
        ".json";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(function () {
        URL.revokeObjectURL(url);
      }, 1000);
      setMsg("export-msg", "已导出。", "success");
    } catch (err) {
      setMsg("export-msg", "导出失败：" + err.message, "error");
    } finally {
      button.disabled = false;
    }
  }

  async function createAccount() {
    const email = $("#new-user-email").value.trim();
    const password = $("#new-user-password").value;
    if (!email) {
      setMsg("new-user-msg", "邮箱不能为空。", "error");
      return;
    }
    if (password && password.length < 8) {
      setMsg("new-user-msg", "初始密码至少 8 位，或留空。", "error");
      return;
    }
    const button = $("#new-user-submit");
    button.disabled = true;
    try {
      const payload = { email: email };
      if (password) payload.password = password;
      const data = await api("/api/users", { method: "POST", json: payload });
      $("#new-user-email").value = "";
      $("#new-user-password").value = "";
      setMsg(
        "new-user-msg",
        "已创建 " + data.email + "（ID " + data.id + "）。",
        "success"
      );
      loadAccounts();
    } catch (err) {
      setMsg(
        "new-user-msg",
        err.status === 409 ? "这个邮箱已经存在。" : "创建失败：" + err.message,
        "error"
      );
    } finally {
      button.disabled = false;
    }
  }

  async function loadAccounts() {
    const body = $("#accounts-body");
    if (!body) return;
    try {
      const data = await api("/api/users");
      const rows = data.users || [];
      if (!rows.length) {
        body.innerHTML = '<div class="empty">还没有账号。</div>';
        return;
      }
      body.innerHTML = rows
        .map(function (user) {
          return (
            '<div class="event-row" style="cursor:default">' +
            '<div class="badge ' +
            (user.has_password ? "done" : "pending") +
            '">' +
            (user.has_password ? "可登录" : "无密码") +
            "</div>" +
            '<div class="event-main"><div class="event-sender">' +
            esc(user.email) +
            '</div><div class="event-meta">ID ' +
            esc(user.id) +
            "</div></div></div>"
          );
        })
        .join("");
    } catch (err) {
      body.innerHTML =
        '<div class="usage-error">读取账号失败：' + esc(err.message) + "</div>";
    }
  }

  /* ---------- chat view ---------- */

  const SENDABLE = ["telegram", "whatsapp", "facebook"];

  //: What each analysis state means to a reader. The raw values are internal
  //: names; a thread that says "analysis_failed" under a message is talking to
  //: the machine, not to the person.
  const STATUS_LABEL = {
    received: "已收到",
    analyzing: "分析中",
    analysis_failed: "分析失败",
  };

  // Platform → a short Chinese label and the colour token the avatar uses, so
  // a thread is recognisable before reading a word of it.
  const PLATFORM_META = {
    telegram: { label: "Telegram", cls: "tg" },
    whatsapp: { label: "WhatsApp", cls: "wa" },
    facebook: { label: "Messenger", cls: "fb" },
  };

  function platformMeta(platform) {
    return PLATFORM_META[platform] || { label: platform || "文件", cls: "file" };
  }

  //: Deterministic avatar tint, so the same person keeps the same colour
  //: across reloads without storing anything.
  function avatarTint(text) {
    let hash = 0;
    const value = String(text || "");
    for (let i = 0; i < value.length; i++) {
      hash = (hash * 31 + value.charCodeAt(i)) % 360;
    }
    return hash;
  }

  function initials(name) {
    const value = String(name || "").trim();
    if (!value) return "?";
    // A CJK name reads best as its last character; a latin one as initials.
    if (/[一-龥]/.test(value)) return value.slice(-1);
    const parts = value.split(/\s+/).filter(Boolean);
    if (parts.length >= 2) {
      return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
    }
    return value.slice(0, 2).toUpperCase();
  }

  function avatarHtml(name, platform, size) {
    const meta = platformMeta(platform);
    return (
      '<span class="avatar ' + meta.cls + (size === "lg" ? " lg" : "") +
      '" style="--hue:' + avatarTint(name) + '" aria-hidden="true">' +
      esc(initials(name)) + "</span>"
    );
  }

  //: Day boundary in the browser's own timezone — "2026-11-27" for a local
  //: calendar day. The thread splits on this, not on a 24-hour window, so a
  //: message at 23:59 and one at 00:01 land under different headings.
  function dayKey(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value || "");
    return (
      date.getFullYear() +
      "-" + String(date.getMonth() + 1).padStart(2, "0") +
      "-" + String(date.getDate()).padStart(2, "0")
    );
  }

  function dayLabel(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value || "");
    const today = dayKey(new Date());
    const yesterday = dayKey(new Date(Date.now() - 86400000));
    const key = dayKey(date);
    if (key === today) return "今天";
    if (key === yesterday) return "昨天";
    const sameYear = date.getFullYear() === new Date().getFullYear();
    return date.toLocaleDateString("zh-CN", {
      year: sameYear ? undefined : "numeric",
      month: "long",
      day: "numeric",
      weekday: "short",
    });
  }

  function clockTime(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function renderChatView() {
    stopAllTimers();
    $("#app").innerHTML =
      '<div class="chat">' +
      '<aside class="chat-list">' +
      '<div class="chat-list-head">' +
      '<h2>对话</h2>' +
      '<button id="chat-refresh" class="icon-btn" type="button" title="刷新">' +
      '<span aria-hidden="true">↻</span><span class="sr-only">刷新</span>' +
      "</button></div>" +
      '<div class="chat-search">' +
      '<input id="chat-filter" type="search" placeholder="搜索对话" value="' +
      esc(state.chatFilter) + '" />' +
      "</div>" +
      '<div id="chat-list-body" class="chat-list-body"><div class="empty">加载中…</div></div>' +
      "</aside>" +
      '<section class="chat-thread">' +
      '<header class="chat-thread-head" id="chat-thread-head">' +
      '<div class="chat-thread-id" id="chat-thread-id"></div>' +
      '<div class="chat-thread-actions">' +
      '<button id="chat-reload" class="icon-btn" type="button" title="重新载入这条对话">' +
      '<span aria-hidden="true">⟳</span><span class="sr-only">重新载入</span>' +
      "</button></div></header>" +
      '<div id="chat-thread-body" class="chat-thread-body">' +
      '<div class="chat-empty"><div class="chat-empty-art" aria-hidden="true">💬</div>' +
      "<p>左侧选一个人开始对话</p></div></div>" +
      '<div class="composer" id="composer" hidden>' +
      '<div class="composer-attach" id="composer-attach" hidden>' +
      '<select id="composer-asset"><option value="">不附图</option></select>' +
      "</div>" +
      '<div class="composer-row">' +
      '<button id="composer-toggle-attach" class="icon-btn" type="button" ' +
      'title="附加图片">🖼<span class="sr-only">附加图片</span></button>' +
      '<button id="composer-record" class="icon-btn" type="button" ' +
      'title="按住说话">🎤<span class="sr-only">录音</span></button>' +
      '<span id="composer-recording" class="recording-hint" hidden>' +
      '<span class="recording-dot"></span>录音中 <span id="recording-time">0:00</span></span>' +
      '<textarea id="composer-text" rows="1" placeholder="写一条发过去…（Enter 发送，Shift+Enter 换行）"></textarea>' +
      '<button id="composer-send" class="btn primary send" type="button">发送</button>' +
      "</div></div>" +
      "</section>" +
      "</div>";

    $("#chat-refresh").addEventListener("click", function () {
      loadConversations();
      if (state.chat.key) loadThread();
    });
    $("#chat-reload").addEventListener("click", function () {
      if (state.chat.key) loadThread();
    });
    $("#chat-filter").addEventListener("input", function () {
      state.chatFilter = this.value.trim();
      renderConversations();
    });
    $("#composer-send").addEventListener("click", sendCompose);
    $("#composer-toggle-attach").addEventListener("click", function () {
      const row = $("#composer-attach");
      if (!row) return;
      row.hidden = !row.hidden;
      if (!row.hidden) loadComposerAssets();
    });
    $("#composer-record").addEventListener("click", toggleRecording);
    $("#composer-text").addEventListener("keydown", function (e) {
      // Enter sends, Shift+Enter keeps the newline.
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendCompose();
      }
    });
    // Grow the box with its content, up to a cap, so a long message is
    // readable while typing without the composer swallowing the thread.
    $("#composer-text").addEventListener("input", function () {
      this.style.height = "auto";
      this.style.height = Math.min(this.scrollHeight, 160) + "px";
    });

    loadConversations();
    if (state.chat.key) {
      renderThreadHead();
      loadThread();
    }
    startTimer(
      "chat",
      function () {
        if (state.view === "chat") loadConversations();
      },
      10000,
      "chat-poll"
    );
  }

  //: The thread header: who you are talking to, on which platform, and how to
  //: reach them. Rebuilt on its own because selecting a conversation re-renders
  //: the view, and the header must not depend on the thread body having loaded.
  function renderThreadHead() {
    const holder = $("#chat-thread-id");
    if (!holder) return;
    if (!state.chat.key) {
      holder.innerHTML = '<span class="chat-thread-placeholder">选择一个对话</span>';
      return;
    }
    const meta = platformMeta(state.chat.platform);
    const name = state.chat.display || state.chat.key;
    holder.innerHTML =
      avatarHtml(name, state.chat.platform, "lg") +
      '<div class="chat-thread-meta">' +
      '<strong>' + esc(name) + "</strong>" +
      '<span class="chat-thread-sub">' +
      '<span class="platform-pill ' + meta.cls + '">' + esc(meta.label) + "</span>" +
      (state.chat.isGroup ? '<span class="platform-pill group">群聊</span>' : "") +
      '<span class="mono">' + esc(state.chat.key) + "</span>" +
      "</span></div>";
  }

  async function loadConversations() {
    if (!requireUserId()) return;
    const box = $("#chat-list-body");
    if (!box) return;
    let rows;
    try {
      rows = await api(
        "/api/conversations?user_id=" + encodeURIComponent(state.userId)
      );
    } catch (err) {
      box.innerHTML =
        '<div class="empty">读取失败：' + esc(err.message) + "</div>";
      return;
    }
    state.conversations = rows;
    renderConversations();

    // A new message in the open thread must show up without a manual click,
    // but re-rendering the thread on every tick would wipe the reply
    // candidates the user is looking at — so only reload when something moved.
    //
    // The signals are the *latest* activity, not the message count: a count
    // covers what the other side sent, but our own replies go to
    // outbound_messages and leave ``count`` untouched, so counting alone
    // would never notice a message we sent from another tab or by a draft.
    if (state.chat.key) {
      const mine = rows.find((row) => row.key === state.chat.key);
      if (mine) {
        const count = Number(mine.count);
        const stamp = String(mine.last_at || "");
        if (count !== state.chat.count || stamp !== state.chat.stamp) {
          state.chat.count = count;
          state.chat.stamp = stamp;
          loadThread();
        }
      }
    }
  }

  function renderConversations() {
    const box = $("#chat-list-body");
    if (!box) return;
    const rows = state.conversations;
    if (!rows.length) {
      box.innerHTML =
        '<div class="chat-empty small"><div class="chat-empty-art" aria-hidden="true">📥</div>' +
        "<p>还没有对话</p><span>导入文件或接入一个网关后，这里会按对方分组。</span></div>";
      return;
    }
    const needle = state.chatFilter.toLowerCase();
    const shown = needle
      ? rows.filter(function (row) {
          return (
            String(row.display || "").toLowerCase().indexOf(needle) !== -1 ||
            String(row.platform || "").toLowerCase().indexOf(needle) !== -1
          );
        })
      : rows;
    if (!shown.length) {
      box.innerHTML = '<div class="chat-empty small"><p>没有匹配的对话</p></div>';
      return;
    }
    box.innerHTML = shown
      .map(function (row) {
        const active = state.chat.key === row.key ? " active" : "";
        const meta = platformMeta(row.platform);
        return (
          '<button class="conv' + active + '" type="button" data-key="' +
          esc(row.key) + '" data-display="' + esc(row.display) +
          '" data-group="' + (row.is_group ? "1" : "0") +
          '" data-platform="' + esc(row.platform) +
          '" data-count="' + row.count +
          '" data-stamp="' + esc(row.last_at || "") + '">' +
          avatarHtml(row.display, row.platform) +
          '<span class="conv-body">' +
          '<span class="conv-top"><strong>' + esc(row.display) +
          (row.is_group ? ' <span class="conv-group">群</span>' : "") +
          "</strong>" +
          '<span class="conv-time">' + esc(shortTime(row.last_at)) + "</span></span>" +
          '<span class="conv-preview">' + esc(row.last_preview) + "</span>" +
          '<span class="conv-foot">' +
          '<span class="platform-pill ' + meta.cls + '">' + esc(meta.label) + "</span>" +
          "<span>" + row.count + " 条</span>" +
          "</span></span>" +
          "</button>"
        );
      })
      .join("");
    $$(".conv", box).forEach(function (el) {
      el.addEventListener("click", function () {
        state.chat = {
          key: el.dataset.key,
          display: el.dataset.display,
          isGroup: el.dataset.group === "1",
          platform: el.dataset.platform,
          count: Number(el.dataset.count) || 0,
          //: The newest activity in this thread, so the poll can tell a fresh
          //: message (ours included) from an unchanged thread.
          stamp: el.dataset.stamp || "",
        };
        render();
      });
    });
  }

  //: A list row only has space for a glance: time-of-day for today, otherwise
  //: the date. The full timestamp is in the thread.
  function shortTime(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    const key = dayKey(date);
    if (key === dayKey(new Date())) return clockTime(date);
    if (key === dayKey(new Date(Date.now() - 86400000))) return "昨天";
    const sameYear = date.getFullYear() === new Date().getFullYear();
    return date.toLocaleDateString("zh-CN", {
      year: sameYear ? undefined : "2-digit",
      month: "2-digit",
      day: "2-digit",
    });
  }

  async function loadThread() {
    const body = $("#chat-thread-body");
    if (!body) return;
    // Switching threads mid-recording must not leave the mic open or a timer
    // running against a conversation that is no longer on screen.
    if (recorder && recorder.state === "recording") stopRecording(false);
    renderThreadHead();
    const composer = $("#composer");
    if (composer) composer.hidden = SENDABLE.indexOf(state.chat.platform) < 0;
    // The record button shows wherever the backend can carry a voice note:
    // Telegram sends a bubble, WhatsApp and Messenger send audio. A file-only
    // conversation has nowhere to send it.
    const recordBtn = $("#composer-record");
    if (recordBtn) recordBtn.hidden = SENDABLE.indexOf(state.chat.platform) < 0;
    // Keep the reader where they were: auto-scroll only on the first paint or
    // when they were already at the bottom.
    const nearBottom =
      body.scrollHeight - body.scrollTop - body.clientHeight < 80;
    const hadContent = body.scrollHeight > body.clientHeight;
    //: Read the open reply panels off the DOM *before* it is replaced. Doing
    //: it later reads an already-emptied page and silently restores nothing —
    //: which looks exactly like the feature not existing.
    const openReplies = $$("[data-replies-for]", body)
      .filter(function (el) {
        return el.children.length > 0;
      })
      .map(function (el) {
        return Number(el.dataset.repliesFor);
      });
    body.innerHTML = '<div class="empty">加载中…</div>';

    let events;
    try {
      const scope = state.chat.isGroup
        ? "&chat_id=" + encodeURIComponent(state.chat.key)
        : "&sender=" + encodeURIComponent(state.chat.key);
      // Both halves of the conversation, in one request each: what came in
      // (events) and what went out (outbound_messages). A thread with only
      // the other person's side is not a conversation.
      const results = await Promise.all([
        api("/api/events?user_id=" + encodeURIComponent(state.userId) + scope),
        api(
          "/api/conversations/" +
            encodeURIComponent(state.chat.key) +
            "/outbound?user_id=" +
            encodeURIComponent(state.userId)
        ).catch(function () {
          // A thread still reads without our side of it; losing the outbound
          // half must not blank the page.
          return [];
        }),
      ]);
      events = results[0];
      state.outbound = results[1] || [];
    } catch (err) {
      body.innerHTML = '<div class="empty">读取失败：' + esc(err.message) + "</div>";
      return;
    }
    if (!events.length && !state.outbound.length) {
      body.innerHTML =
        '<div class="chat-empty"><div class="chat-empty-art" aria-hidden="true">🕊</div>' +
        "<p>这个对话还没有消息</p></div>";
      return;
    }
    // Both lists arrive newest first; a thread reads oldest first. Merging by
    // time (not concatenating) is what puts our reply between their two
    // messages instead of after everything they said.
    const merged = events
      .map(function (e) {
        return Object.assign({}, e, { direction: "in" });
      })
      .concat(state.outbound)
      .sort(function (a, b) {
        const at = new Date(a.happened_at).getTime();
        const bt = new Date(b.happened_at).getTime();
        if (at !== bt) return at - bt;
        // A tie is our reply to their message: show theirs first.
        return (a.direction === "out" ? 1 : 0) - (b.direction === "out" ? 1 : 0);
      });
    // An inner wrapper is what sticks to the bottom: a short conversation sits
    // just above the composer, as in any chat app, while a long one scrolls
    // normally. Putting justify-content:flex-end on the scroller itself would
    // clip the top of a long thread instead.
    //
    // Replies already on screen survive the repaint: the poll reloads this
    // thread whenever activity moves, and wiping a set of candidates someone
    // is in the middle of reading would make the page hostile to the very task
    // it exists for.
    body.innerHTML = '<div class="thread-stack">' + threadHtml(merged) + "</div>";
    openReplies.forEach(function (eventId) {
      restoreReplies(eventId);
    });
    $$("[data-gen]", body).forEach(function (btn) {
      btn.addEventListener("click", function () {
        generateReplies(Number(btn.dataset.gen));
      });
    });
    $$("[data-delete-thread]", body).forEach(function (btn) {
      btn.addEventListener("click", function () {
        deleteFromThread(Number(btn.dataset.deleteThread), btn);
      });
    });
    if (!hadContent || nearBottom) body.scrollTop = body.scrollHeight;
  }

  //: A day heading, then that day's messages. Two consecutive messages from
  //: one side collapse into a group: only the first carries the name and
  //: avatar, and only the last carries the time and actions — so a burst of
  //: short lines reads as one thought instead of a wall of repeated chrome.
  function threadHtml(events) {
    let out = "";
    let lastDay = null;
    let prevSide = null;
    for (let i = 0; i < events.length; i++) {
      const ev = events[i];
      const day = dayKey(ev.happened_at);
      if (day !== lastDay) {
        out +=
          '<div class="day-sep"><span>' + esc(dayLabel(ev.happened_at)) +
          "</span></div>";
        lastDay = day;
        prevSide = null;
      }
      //: Grouping follows the side, and in a group it also follows the
      //: speaker: two people talking in one room must not merge into one run.
      const side = ev.direction === "out" ? "out" : "in";
      const speakerKey =
        side === "out"
          ? "out"
          : state.chat.isGroup
            ? "in:" + String(ev.sender || "")
            : "in";
      const startsGroup = speakerKey !== prevSide;
      const next = events[i + 1];
      const nextSide = next ? (next.direction === "out" ? "out" : "in") : null;
      const nextKey = next
        ? nextSide === "out"
          ? "out"
          : state.chat.isGroup
            ? "in:" + String(next.sender || "")
            : "in"
        : null;
      const nextSame = next && dayKey(next.happened_at) === day && nextKey === speakerKey;
      const endsGroup = !nextSame;
      prevSide = speakerKey;

      out += messageHtml(ev, {
        startsGroup: startsGroup,
        endsGroup: endsGroup,
      });
    }
    return out;
  }
  async function deleteFromThread(eventId, button) {
    if (!window.confirm("删除这条消息？它会从对话、事件列表与回复生成里消失。")) {
      return;
    }
    button.disabled = true;
    try {
      await api(
        "/api/events/" +
          encodeURIComponent(eventId) +
          "?user_id=" +
          encodeURIComponent(state.userId),
        { method: "DELETE" }
      );
      showBanner("消息已删除。", "success");
      loadThread();
      loadConversations();
    } catch (err) {
      button.disabled = false;
      showBanner("删除失败：" + err.message, "error", false);
    }
  }

  function messageHtml(ev, opts) {
    const o = opts || {};
    const ready = ev.status === "ready";
    // In a group the speaker is not the conversation; without a label the
    // thread reads as one anonymous voice. Only the first message of a run
    // repeats it.
    const mine = ev.direction === "out";
    //: In a group every run is labelled, including ours — "我" is the label,
    //: because an unlabelled bubble in a room of three voices has no owner.
    const name = mine ? "我" : ev.sender_name || ev.sender;
    const showName = state.chat.isGroup && o.startsGroup;
    const media = mediaHtml(ev, { small: true });
    //: A media message often carries only a "[图片] " / "[视频] " prefix and
    //: a reading. Showing the raw prefix as text reads as noise beside the
    //: actual picture, so it is dropped when there is media to show.
    let content = ev.content || "";
    if (media) content = content.replace(/^\[(图片|语音|视频)\]\s*/, "");
    //: A picture we sent with no caption was recorded as the placeholder
    //: 「（图片）」 so the row would not read as empty. Beside the picture
    //: itself that label says nothing, so it is dropped here.
    if (media && content === "（图片）") content = "";

    const head = showName
      ? '<div class="msg-name">' + esc(name) + "</div>"
      : "";
    //: Our own messages have no one to identify — the avatar column is what
    //: tells the reader which side a bubble belongs to. It is drawn once per
    //: run: a face on every bubble in a burst is noise, and the side is
    //: already unambiguous from the bubble's position and colour.
    const avatar = o.startsGroup ? avatarHtml(name, state.chat.platform) : "";

    //: Actions only exist for what arrived: there is nothing to reply to on a
    //: message we sent, and deleting it would misrepresent history.
    const actions = mine
      ? ""
      : '<span class="msg-actions">' +
        (ready
          ? '<button class="msg-action" data-gen="' + ev.id + '" title="生成回复">回复</button>'
          : "") +
        '<button class="msg-action danger" data-delete-thread="' + ev.id +
        '" title="删除这条消息">删除</button></span>';

    const statusNote =
      mine && ev.status === "failed"
        ? '<span class="msg-status analysis_failed">发送失败</span>'
        : ev.status && ev.status !== "ready" && !mine
          ? '<span class="msg-status ' + esc(ev.status) + '">' +
            esc(STATUS_LABEL[ev.status] || ev.status) + "</span>"
          : "";

    return (
      '<div class="msg' + (mine ? " mine" : "") +
      (mine && ev.status === "failed" ? " failed" : "") +
      (o.startsGroup ? " starts" : "") +
      (o.endsGroup ? " ends" : "") + '">' +
      avatar +
      '<div class="msg-body">' + head +
      '<div class="bubble">' + esc(content) + media + "</div>" +
      (o.endsGroup
        ? '<div class="msg-meta">' +
          '<span class="msg-time">' + esc(clockTime(ev.happened_at)) + "</span>" +
          statusNote + actions + "</div>"
        : "") +
      (mine
        ? ""
        : '<div class="replies" data-replies-for="' + ev.id + '"></div>') +
      "</div></div>"
    );
  }

  async function generateReplies(eventId) {
    const holder = document.querySelector('[data-replies-for="' + eventId + '"]');
    if (holder) holder.innerHTML = '<div class="hint">正在生成…</div>';
    try {
      await api(
        "/api/events/" + eventId + "/replies?user_id=" +
          encodeURIComponent(state.userId),
        { method: "POST" }
      );
    } catch (err) {
      if (holder) {
        holder.innerHTML = '<div class="hint bad">' + esc(err.message) + "</div>";
      }
      return;
    }
    pollReplies(eventId, holder, 0);
  }

  //: Put a message's candidates back after the thread was repainted.
  //: Best effort: a failed fetch leaves the message without its candidate
  //: panel, which is what it looks like before anyone asks for a draft.
  async function restoreReplies(eventId) {
    const holder = document.querySelector('[data-replies-for="' + eventId + '"]');
    if (!holder) return;
    try {
      const items = await api(
        "/api/events/" + eventId + "/replies?user_id=" +
          encodeURIComponent(state.userId)
      );
      if (items.length) renderReplies(holder, items);
    } catch (_) {
      /* the panel simply stays empty */
    }
  }

  function pollReplies(eventId, holder, attempt) {
    setTimeout(async function () {
      if (!holder || !document.body.contains(holder)) return;
      let items = [];
      try {
        items = await api(
          "/api/events/" + eventId + "/replies?user_id=" +
            encodeURIComponent(state.userId)
        );
      } catch (_) {
        // transient failure; the retry below covers it
      }
      if (!items.length && attempt < 40) {
        pollReplies(eventId, holder, attempt + 1);
        return;
      }
      renderReplies(holder, items);
    }, 3000);
  }

  function renderReplies(holder, items) {
    if (!items.length) {
      holder.innerHTML = '<div class="hint">还没有候选，稍后点「刷新」。</div>';
      return;
    }
    const canSend = SENDABLE.indexOf(state.chat.platform) >= 0;
    holder.innerHTML = items
      .map(function (c) {
        return (
          '<div class="reply"><span class="reply-text">' + esc(c.content) +
          "</span>" +
          (canSend
            ? '<button class="btn small primary" type="button" data-send-candidate="' +
              c.id +
              '" data-event="' + c.event_id +
              '" data-text="' + esc(c.content) + '">发送</button>'
            : '<span class="hint">文件来源不支持直接发送，请复制使用</span>') +
          "</div>"
        );
      })
      .join("");
    $$("[data-send-candidate]", holder).forEach(function (btn) {
      btn.addEventListener("click", function () {
        sendCandidate(btn);
      });
    });
  }

  // Sending a candidate goes through the audited endpoint, not the raw
  // gateway one: that row is what the hourly cap counts and what makes
  // "who did we write to, and which draft was it" answerable later.
  async function sendCandidate(btn) {
    if (!requireUserId()) return;
    const text = btn.dataset.text;
    const answer = window.prompt("要发送的内容（可以改）：", text);
    if (answer === null) return;
    const finalText = answer.trim();
    if (!finalText) return;
    btn.disabled = true;
    try {
      await api("/api/events/" + btn.dataset.event + "/replies/send", {
        method: "POST",
        json: {
          user_id: Number(state.userId),
          candidate_id: Number(btn.dataset.sendCandidate),
          content: finalText,
        },
      });
      btn.textContent = "已发送";
      showBanner("已发送：" + finalText, "success", 4000);
      // The reply now lives in outbound_messages, so the thread can show it —
      // but only after a reload. The 10s poll would get there eventually; a
      // sent message should be visible the moment it is sent, the same as one
      // typed into the composer.
      loadThread();
      loadConversations();
    } catch (err) {
      btn.disabled = false;
      btn.textContent = "发送";
      showBanner("发送失败：" + err.message, "error");
    }
  }

  async function sendReply(btn) {
    const text = btn.dataset.text;
    btn.disabled = true;
    try {
      await api("/api/gateways/" + state.chat.platform + "/send", {
        method: "POST",
        json: { to: state.chat.key, text: text },
      });
      btn.textContent = "已发送";
      showBanner("已发送到 " + state.chat.platform + "：" + text, "success", 4000);
    } catch (err) {
      btn.disabled = false;
      btn.textContent = "发送";
      showBanner("发送失败：" + err.message, "error");
    }
  }

  async function loadComposerAssets() {
    const select = $("#composer-asset");
    if (!select || !requireUserId()) return;
    let rows;
    try {
      rows = await api(
        "/api/image-assets?user_id=" + encodeURIComponent(state.userId)
      );
    } catch (_) {
      return; // the composer still works without an image
    }
    const usable = rows.filter(function (a) { return a.enabled; });
    select.innerHTML =
      '<option value="">不附图</option>' +
      usable
        .map(function (a) {
          return (
            '<option value="' + a.id + '">' +
            esc(a.description || "（无描述）") +
            "</option>"
          );
        })
        .join("");
  }

  //: Recording state lives outside `state.chat` on purpose: switching threads
  //: while recording would otherwise leave a MediaRecorder running with no
  //: button to stop it.
  var recorder = null;
  var recordedChunks = [];
  var recordTimer = null;
  var recordStartedAt = 0;

  function recordingSupported() {
    return !!(
      navigator.mediaDevices &&
      navigator.mediaDevices.getUserMedia &&
      window.MediaRecorder
    );
  }

  //: Chrome/Firefox can do Ogg/Opus, which Telegram takes as a real voice
  //: bubble. Safari cannot, and sends WebM — Telegram still accepts it and
  //: shows it as an audio file rather than a bubble.
  function pickMimeType() {
    var candidates = [
      "audio/ogg;codecs=opus",
      "audio/webm;codecs=opus",
      "audio/webm",
    ];
    for (var i = 0; i < candidates.length; i++) {
      if (MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(candidates[i])) {
        return candidates[i];
      }
    }
    return "";
  }

  function toggleRecording() {
    if (recorder && recorder.state === "recording") {
      stopRecording(true);
    } else {
      startRecording();
    }
  }

  async function startRecording() {
    if (!recordingSupported()) {
      showBanner("这个浏览器不支持录音（需要麦克风权限和 MediaRecorder）。", "error");
      return;
    }
    if (SENDABLE.indexOf(state.chat.platform) < 0) {
      showBanner("这个会话不能发送消息。", "error");
      return;
    }
    var stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      showBanner(
        "拿不到麦克风：" + (err && err.message ? err.message : err) +
          "（检查浏览器的麦克风权限）",
        "error"
      );
      return;
    }

    var mime = pickMimeType();
    try {
      recorder = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
    } catch (err) {
      stream.getTracks().forEach(function (t) { t.stop(); });
      showBanner("无法开始录音：" + err.message, "error");
      return;
    }
    recordedChunks = [];
    recorder.ondataavailable = function (e) {
      if (e.data && e.data.size) recordedChunks.push(e.data);
    };
    recorder.onstop = function () {
      // Release the mic immediately; a light left on is alarming.
      stream.getTracks().forEach(function (t) { t.stop(); });
    };
    recorder.start();

    recordStartedAt = Date.now();
    var hint = $("#composer-recording");
    var btn = $("#composer-record");
    if (hint) hint.hidden = false;
    if (btn) {
      btn.classList.add("recording");
      btn.title = "停止并发送";
    }
    recordTimer = setInterval(function () {
      var el = $("#recording-time");
      if (el) el.textContent = formatDuration(Date.now() - recordStartedAt);
    }, 500);
  }

  function formatDuration(ms) {
    var total = Math.floor(ms / 1000);
    var m = Math.floor(total / 60);
    var s = total % 60;
    return m + ":" + (s < 10 ? "0" : "") + s;
  }

  function stopRecording(send) {
    if (recordTimer) {
      clearInterval(recordTimer);
      recordTimer = null;
    }
    var hint = $("#composer-recording");
    var btn = $("#composer-record");
    if (hint) hint.hidden = true;
    if (btn) {
      btn.classList.remove("recording");
      btn.title = "按住说话";
    }

    if (!recorder) return;
    var finished = new Promise(function (resolve) {
      recorder.addEventListener("stop", function () { resolve(); }, { once: true });
    });
    try {
      recorder.stop();
    } catch (_) {
      recorder = null;
      return;
    }
    var duration = Date.now() - recordStartedAt;
    recorder = null;

    finished.then(function () {
      var chunks = recordedChunks;
      recordedChunks = [];
      if (!send) return;
      var blob = new Blob(chunks, { type: chunks[0] ? chunks[0].type : "audio/ogg" });
      if (!blob.size) {
        showBanner("没有录到声音。", "error");
        return;
      }
      if (duration < 700) {
        // A tap, not a recording. Sending 0.3s of room tone is worse than
        // saying nothing happened.
        showBanner("按住时间太短，没有发送。", "info");
        return;
      }
      sendVoiceBlob(blob);
    });
  }

  async function sendVoiceBlob(blob) {
    var form = new FormData();
    form.append("to", state.chat.key);
    form.append("user_id", String(state.userId));
    // The extension is cosmetic — Telegram sniffs the container itself. Named
    // by the recorded type so a stashed copy is recognisable.
    var ext = blob.type.indexOf("ogg") >= 0 ? "ogg" : "webm";
    form.append("voice", blob, "note." + ext);

    var btn = $("#composer-record");
    if (btn) btn.disabled = true;
    try {
      await api("/api/gateways/" + state.chat.platform + "/send-voice", {
        method: "POST",
        form: form,
      });
      showBanner("语音已发送。", "success", 3000);
      loadThread();
      loadConversations();
    } catch (err) {
      showBanner("语音发送失败：" + err.message, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function sendCompose() {
    const box = $("#composer-text");
    if (!box) return;
    const text = box.value.trim();
    const assetSelect = $("#composer-asset");
    const assetId = assetSelect && assetSelect.value ? Number(assetSelect.value) : null;
    // Text may be empty when an image is the whole reply.
    if (!text && assetId === null) return;

    const button = $("#composer-send");
    if (button) button.disabled = true;
    try {
      const payload = {
        to: state.chat.key,
        text: text,
        user_id: Number(state.userId),
      };
      if (assetId !== null) payload.asset_id = assetId;
      await api("/api/gateways/" + state.chat.platform + "/send", {
        method: "POST",
        json: payload,
      });
      box.value = "";
      if (assetSelect) assetSelect.value = "";
      showBanner(
        assetId !== null ? "已发送图片" : "已发送：" + text,
        "success",
        4000
      );
      // Show it now. The thread reads our side from outbound_messages, so the
      // row the send just wrote is there — but the 10s poll compares the
      // *received* count, which our own message does not change, so waiting
      // for the poll would never repaint this thread. Reload straight away.
      loadThread();
      loadConversations();
    } catch (err) {
      showBanner("发送失败：" + err.message, "error");
    } finally {
      if (button) button.disabled = false;
    }
  }

  // A bug in one handler must not leave the page half-drawn with no way to
  // find out why: the console is the only place an operator can report from,
  // and a silent freeze looks like the server being down. The four *expected*
  // failures (a refused request, a 4xx from a route) are handled where they
  // happen and never reach here.
  window.addEventListener("unhandledrejection", function (event) {
    const reason = event.reason;
    const message = reason && reason.message ? reason.message : String(reason);
    // Console for the stack, banner for the person.
    console.error("unhandled:", reason);
    if (typeof reason === "object" && reason && reason.status) {
      // An API error that reached here was not awaited by its caller; the
      // banner already covers the request path, so do not double-report.
      return;
    }
    showBanner(
      "页面出错了：" + message + "（可以刷新重试；若反复出现请把控制台内容发我）",
      "error",
      false
    );
  });
  window.addEventListener("error", function (event) {
    if (!event.error) return; // a failed <img>/<script> load is not a页面 bug
    console.error("uncaught:", event.error);
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
