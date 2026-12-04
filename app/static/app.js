/* DJ-T M6.1 player — vanilla JS, no build step.
 *
 * Playback is client-paced against the server-owned queue: the server claims the
 * next recording only when the client asks, and completes it only when the media
 * element ends. The displayed/Now Playing track is the track the audio element is
 * actually playing, not a server-side pointer that can run ahead of a buffered
 * Safari stream. The old /stream endpoint remains available but is not used by
 * the PWA.
 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const audio = $("audio");
  const isMobile = () => window.matchMedia("(max-width: 800px)").matches;
  const AUTH = { user: null, required: true, needsBootstrap: false, setup: null };
  const S = {
    session: null,
    stations: [],
    stationQuery: "",
    stationMode: "edit",
    editingStationId: null,
    stationBase: null,
    poll: null,
    lastUid: null,
    userPaused: false,
    playingItem: null,
    playingItemId: null,
    loadedItemId: null,
    playingPosition: 0,
    positionBase: 0,
    pendingSeek: 0,
    lastProgressAt: 0,
    audioUnlocked: false,
    unlocking: false,
    advancing: false,
    recovering: false,
    recoveryTimer: null,
    seeking: false,
    singleTrack: false,
    previousBusy: false,
    metadata: {
      artists: [],
      artist: null,
      albums: [],
      tracks: [],
      track: null,
      status: null,
      lastAfterId: 0,
      job: null,
      jobPoll: null,
    },
  };

  // ---------- small helpers ----------
  function setStatus(text, kind = "") {
    const el = $("status");
    if (!el) return;
    el.textContent = text;
    el.className = "status" + (kind ? " " + kind : "");
  }

  function setConn(text, kind = "") {
    const el = $("conn");
    if (!el) return;
    el.textContent = text;
    el.className = "conn" + (kind ? " " + kind : "");
  }

  function fmtDuration(seconds) {
    const n = Math.max(0, Math.round(Number(seconds) || 0));
    const m = Math.floor(n / 60);
    return `${m}:${String(n % 60).padStart(2, "0")}`;
  }

  function esc(text) {
    return String(text ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function initials(text) {
    const parts = String(text || "").trim().split(/\s+/).filter(Boolean);
    if (!parts.length) return "♪";
    return (parts[0][0] + (parts.length > 1 ? parts[1][0] : "")).toUpperCase();
  }

  function setFormStatus(id, text, ok = false) {
    const el = $(id);
    if (!el) return;
    el.textContent = text || "";
    el.className = "form-error" + (ok ? " ok" : "");
  }

  function closeProfileMenu() {
    const menu = $("profile-menu");
    const button = $("profile-button");
    if (menu) menu.hidden = true;
    if (button) button.setAttribute("aria-expanded", "false");
  }

  function toggleProfileMenu() {
    const menu = $("profile-menu");
    const button = $("profile-button");
    if (!menu || !button) return;
    const open = menu.hidden;
    menu.hidden = !open;
    button.setAttribute("aria-expanded", String(open));
  }

  function syncProfile() {
    const user = AUTH.user || {};
    const name = user.username || "Account";
    const role = user.is_admin ? "Administrator" : "Listener";
    for (const id of ["profile-avatar", "menu-avatar", "account-avatar"]) {
      const el = $(id);
      if (el) el.textContent = initials(name) || "M";
    }
    if ($("profile-name")) $("profile-name").textContent = name;
    if ($("menu-name")) $("menu-name").textContent = name;
    if ($("menu-role")) $("menu-role").textContent = role;
    if ($("account-username")) $("account-username").textContent = name;
    if ($("account-role")) $("account-role").textContent = role;
    if ($("account-username-copy")) $("account-username-copy").textContent = name;
    if ($("account-role-copy")) $("account-role-copy").textContent = role;
    if ($("metadata-menu")) $("metadata-menu").hidden = !user.is_admin;
    if ($("streamers-menu")) $("streamers-menu").hidden = !user.is_admin;
    if ($("ai-menu")) $("ai-menu").hidden = !user.is_admin;
    if ($("admin-menu")) $("admin-menu").hidden = !user.is_admin;
    if ($("admin-tab")) $("admin-tab").hidden = !user.is_admin;
  }

  // ---------- auth ----------
  function csrfCookie() {
    return (document.cookie.split("; ").find((item) => item.startsWith("djt_csrf=")) || "")
      .split("=").slice(1).join("=");
  }

  async function loadSetupStatus() {
    try {
      const status = await fetch("/api/setup/status", { cache: "no-store" })
        .then((response) => response.json());
      AUTH.setup = status;
      const summary = $("setup-library-summary");
      if (summary) {
        if (!status.music_exists) {
          summary.textContent = `Music folder is not mounted: ${status.music_dir}`;
          summary.className = "form-error";
        } else {
          const tracks = Number(status.tracks || 0);
          summary.textContent = `Music folder: ${status.music_dir} · ${tracks} indexed track${tracks === 1 ? "" : "s"}`;
          summary.className = "muted";
        }
      }
      const scan = $("setup-start-scan");
      if (scan) scan.checked = Number(status.tracks || 0) === 0;
    } catch (error) {
      const summary = $("setup-library-summary");
      if (summary) {
        summary.textContent = `Could not check the music mount: ${error.message}`;
        summary.className = "form-error";
      }
    }
  }

  function showLogin(needsBootstrap = false) {
    AUTH.needsBootstrap = Boolean(needsBootstrap);
    const screen = $("login-screen");
    if (!screen) return;
    audio.pause();
    screen.hidden = false;
    $("login-title").textContent = needsBootstrap ? "Set up DJ-T" : "Sign in";
    $("login-sub").textContent = needsBootstrap
      ? "Use the one-time token from the container logs to create the first administrator."
      : "Your self-hosted radio.";
    $("login-confirm-wrap").hidden = !needsBootstrap;
    $("login-confirm").required = Boolean(needsBootstrap);
    $("setup-token-wrap").hidden = !needsBootstrap;
    $("setup-token").required = Boolean(needsBootstrap);
    $("setup-library").hidden = !needsBootstrap;
    $("setup-optional-note").hidden = !needsBootstrap;
    $("login-submit").textContent = needsBootstrap ? "Complete setup" : "Sign In";
    $("login-password").autocomplete = needsBootstrap ? "new-password" : "current-password";
    $("login-error").textContent = "";
    if (needsBootstrap) loadSetupStatus();
    (needsBootstrap ? $("setup-token") : $("login-username")).focus();
  }

  function hideLogin() {
    const screen = $("login-screen");
    if (screen) screen.hidden = true;
  }

  async function authStatus() {
    const response = await fetch("/api/auth/status", {
      credentials: "same-origin", cache: "no-store",
    });
    if (!response.ok) throw new Error(`Auth status failed (${response.status})`);
    return response.json();
  }

  async function submitAuth(event) {
    event.preventDefault();
    const username = $("login-username").value.trim();
    const password = $("login-password").value;
    const confirm = $("login-confirm").value;
    const error = $("login-error");
    error.textContent = "";
    if (AUTH.needsBootstrap && password !== confirm) {
      error.textContent = "Passwords do not match.";
      return;
    }
    const path = AUTH.needsBootstrap ? "/api/setup/complete" : "/api/auth/login";
    const body = AUTH.needsBootstrap ? {
      token: $("setup-token").value.trim(),
      username, password,
      start_scan: Boolean($("setup-start-scan").checked),
    } : { username, password };
    try {
      const response = await fetch(path, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || "Sign in failed");
      if (AUTH.needsBootstrap) sessionStorage.setItem("djt.setupComplete", "1");
      window.location.reload();
    } catch (err) {
      error.textContent = err.message || "Sign in failed";
    }
  }

  function showAccountPanel(name, loadAdmin = true) {
    const panel = ["account", "weather", "password", "admin"].includes(name) ? name : "account";
    if (panel === "admin" && !(AUTH.user && AUTH.user.is_admin)) return;
    for (const tab of document.querySelectorAll(".account-tab")) {
      const active = tab.dataset.accountTab === panel;
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-selected", String(active));
    }
    for (const section of document.querySelectorAll(".account-panel")) {
      section.hidden = section.id !== `panel-${panel}`;
    }
    if (panel === "weather") syncDjPrefs(S.session || {});
    if (panel === "admin" && loadAdmin) {
      loadUsers().catch((err) => setFormStatus("settings-status", err.message));
    }
  }

  function openAccount(panel = "account") {
    const modal = $("account-modal");
    if (!modal) return;
    modal.hidden = false;
    closeProfileMenu();
    syncProfile();
    $("account-title").textContent = panel === "admin" ? "Users"
      : panel === "weather" ? "Weather preferences"
      : panel === "password" ? "Change password" : "Account";
    showAccountPanel(panel);
    if (panel === "password") {
      $("current-password").value = "";
      $("new-password").value = "";
      $("confirm-password").value = "";
      setFormStatus("password-status", "");
    }
  }

  function closeAccount() {
    const modal = $("account-modal");
    if (modal) modal.hidden = true;
  }

  function renderUsers(items) {
    const list = $("user-list");
    if (!list) return;
    list.innerHTML = "";
    for (const user of items) {
      const row = document.createElement("div");
      row.className = "user-row";
      const self = Boolean(AUTH.user && Number(AUTH.user.id) === Number(user.id));
      row.innerHTML = `<strong>${esc(user.username)}</strong>` +
        `<span class="muted">${user.is_admin ? "admin" : "listener"} · ${user.enabled ? "enabled" : "disabled"} · ${user.auth_sessions} login${user.auth_sessions === 1 ? "" : "s"}</span>` +
        `<button class="ghost" type="button" data-user-action="password" data-user-id="${user.id}">Reset password</button>` +
        (self ? "" : `<button class="ghost" type="button" data-user-action="enabled" data-user-id="${user.id}" data-enabled="${user.enabled ? "1" : "0"}">${user.enabled ? "Disable" : "Enable"}</button>`) +
        `<button class="ghost" type="button" data-user-action="revoke" data-user-id="${user.id}">Revoke sessions</button>` +
        (self ? "" : `<button class="ghost" type="button" data-user-action="delete" data-user-id="${user.id}">Delete</button>`);
      list.appendChild(row);
    }
  }

  async function loadUsers() {
    const response = await api("/api/admin/users");
    renderUsers(response.items || []);
  }

  async function userAction(action, id, enabled) {
    if (action === "password") {
      const password = window.prompt("New password (at least 8 characters):");
      if (!password) return;
      await api(`/api/admin/users/${id}/password`, {
        method: "POST", body: { password },
      });
    } else if (action === "enabled") {
      await api(`/api/admin/users/${id}/enabled`, {
        method: "POST", body: { enabled: !enabled },
      });
    } else if (action === "revoke") {
      await api(`/api/admin/users/${id}/revoke-sessions`, { method: "POST" });
    } else if (action === "delete") {
      if (!window.confirm("Delete this account? Playback sessions are preserved.")) return;
      await api(`/api/admin/users/${id}`, { method: "DELETE" });
    }
    await loadUsers();
  }

  async function submitPasswordChange(event) {
    event.preventDefault();
    const currentPassword = $("current-password").value;
    const newPassword = $("new-password").value;
    const confirm = $("confirm-password").value;
    setFormStatus("password-status", "");
    if (newPassword !== confirm) {
      setFormStatus("password-status", "New passwords do not match.");
      return;
    }
    if (newPassword.length < 8) {
      setFormStatus("password-status", "Use at least 8 characters.");
      return;
    }
    try {
      await api("/api/auth/password", {
        method: "POST",
        body: { current_password: currentPassword, new_password: newPassword },
      });
      $("current-password").value = "";
      $("new-password").value = "";
      $("confirm-password").value = "";
      setFormStatus("password-status", "Password updated. Other devices were signed out.", true);
    } catch (err) {
      setFormStatus("password-status", err.message);
    }
  }

  function wireAuth() {
    $("login-form").addEventListener("submit", submitAuth);
    $("profile-button").addEventListener("click", (event) => {
      event.stopPropagation();
      toggleProfileMenu();
    });
    $("profile-menu").addEventListener("click", (event) => event.stopPropagation());
    document.addEventListener("click", (event) => {
      if (!event.target.closest(".profile-wrap")) closeProfileMenu();
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        closeProfileMenu();
        closeAccount();
        $("station-modal").hidden = true;
        if ($("metadata-screen") && !$("metadata-screen").hidden) closeMetadata();
        if ($("streamers-screen") && !$("streamers-screen").hidden) closeStreamers();
        if ($("ai-screen") && !$("ai-screen").hidden) closeAI();
      }
    });
    for (const item of document.querySelectorAll("[data-account-panel]")) {
      item.addEventListener("click", () => openAccount(item.dataset.accountPanel));
    }
    for (const tab of document.querySelectorAll(".account-tab")) {
      tab.addEventListener("click", () => {
        $("account-title").textContent = tab.dataset.accountTab === "admin" ? "Users"
          : tab.dataset.accountTab === "weather" ? "Weather preferences"
          : tab.dataset.accountTab === "password" ? "Change password" : "Account";
        showAccountPanel(tab.dataset.accountTab);
      });
    }
    $("account-close").addEventListener("click", closeAccount);
    $("account-modal").addEventListener("click", (event) => {
      if (event.target === $("account-modal")) closeAccount();
    });
    $("logout").addEventListener("click", async () => {
      try { await api("/api/auth/logout", { method: "POST" }); } catch (_) { /* clear locally */ }
      window.location.reload();
    });
    $("password-form").addEventListener("submit", submitPasswordChange);
    $("weather-save").addEventListener("click", saveWeatherPrefs);
    $("user-add").addEventListener("submit", async (event) => {
      event.preventDefault();
      setFormStatus("settings-status", "");
      try {
        await api("/api/admin/users", { method: "POST", body: {
          username: $("user-name").value.trim(),
          password: $("user-password").value,
          is_admin: $("user-admin").checked,
        }});
        $("user-name").value = "";
        $("user-password").value = "";
        $("user-admin").checked = false;
        await loadUsers();
        setFormStatus("settings-status", "User added.", true);
      } catch (err) {
        setFormStatus("settings-status", err.message);
      }
    });
    $("user-list").addEventListener("click", async (event) => {
      const button = event.target.closest("[data-user-action]");
      if (!button) return;
      setFormStatus("settings-status", "");
      try {
        await userAction(
          button.dataset.userAction,
          Number(button.dataset.userId),
          button.dataset.enabled === "1",
        );
      } catch (err) {
        setFormStatus("settings-status", err.message);
      }
    });
  }

  async function boot() {
    wireAuth();
    try {
      const status = await authStatus();
      AUTH.required = Boolean(status.auth_required);
      AUTH.user = status.user || null;
      if (AUTH.required && !status.authenticated) {
        showLogin(Boolean(status.needs_bootstrap));
        return;
      }
      hideLogin();
      syncProfile();
      await init();
      if (AUTH.user && AUTH.user.is_admin
          && sessionStorage.getItem("djt.setupComplete")) {
        sessionStorage.removeItem("djt.setupComplete");
        openAI();
        aiStatus("Setup complete. Configure AI providers, DJ personality, or weather now, or close this screen to enter the player.", true);
      }
    } catch (err) {
      showLogin(false);
      $("login-error").textContent = `Could not connect: ${err.message}`;
    }
  }

  async function api(path, options = {}) {
    const opts = { ...options, headers: { ...(options.headers || {}) } };
    const method = String(opts.method || "GET").toUpperCase();
    if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
      const csrf = csrfCookie();
      if (csrf) opts.headers["X-CSRF-Token"] = csrf;
    }
    if (opts.body !== undefined && typeof opts.body !== "string") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const response = await fetch(path, opts);
    const type = response.headers.get("content-type") || "";
    let data = null;
    if (type.includes("application/json")) {
      data = await response.json().catch(() => null);
    } else {
      data = await response.text().catch(() => "");
    }
    if (!response.ok) {
      if (response.status === 401) showLogin(false);
      const detail = data && typeof data === "object" ? data.detail : data;
      const error = new Error(detail || `Request failed (${response.status})`);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  // ---------- session / client-paced playback ----------
  function audioUrl(item) {
    if (item.kind === "commentary") {
      return item.audio_url || `/api/commentary/${encodeURIComponent(item.segment_id)}/audio`;
    }
    return `/api/tracks/${encodeURIComponent(item.uid)}/audio`;
  }

  function reportClientEvent(event, extra = {}) {
    if (!S.session) return;
    const item = S.playingItem || S.session.current || {};
    const body = {
      event,
      uid: item.uid || null,
      format: item.format || null,
      position: Number.isFinite(currentPosition()) ? currentPosition() : null,
      duration: Number.isFinite(audio.duration) ? audio.duration : null,
      ready_state: audio.readyState,
      network_state: audio.networkState,
      error_code: audio.error ? audio.error.code : null,
      error_message: audio.error ? audio.error.message : null,
      src: audio.currentSrc || audio.getAttribute("src") || null,
      visibility: document.visibilityState,
      ...extra,
    };
    api(`/api/sessions/${S.session.id}/client-event`, {
      method: "POST", body, keepalive: true,
    }).catch(() => {});
  }

  function currentPosition() {
    return Math.max(0, (S.positionBase || 0) + (Number(audio.currentTime) || 0));
  }

  function trackDuration() {
    const media = Number(audio.duration);
    if (Number.isFinite(media) && media > 0) return media;
    const item = S.playingItem || (S.session && S.session.current);
    const known = Number(item && item.duration);
    return Number.isFinite(known) && known > 0 ? known : 0;
  }

  function updateSeekUI() {
    const seek = $("seek");
    const duration = trackDuration();
    const item = S.playingItem || (S.session && S.session.current);
    const position = Math.max(0, Math.min(duration || 0, currentPosition()));
    seek.max = String(duration || 0);
    seek.disabled = !item || !duration;
    if (!S.seeking) {
      seek.value = String(position);
      $("seek-now").textContent = fmtDuration(position);
    }
    $("seek-duration").textContent = fmtDuration(duration);
    if ("mediaSession" in navigator && navigator.mediaSession.setPositionState
        && duration > 0) {
      try {
        navigator.mediaSession.setPositionState({
          duration,
          playbackRate: audio.playbackRate || 1,
          position: Math.min(position, Math.max(0, duration - 0.05)),
        });
      } catch (_) { /* best effort */ }
    }
  }

  function applySeek(value) {
    const duration = trackDuration();
    if (!duration || !S.playingItemId) return;
    const target = Math.max(0, Math.min(duration, Number(value) || 0));
    S.seeking = true;
    try {
      audio.currentTime = target;
    } catch (_) {
      return;
    }
    $("seek-now").textContent = fmtDuration(target);
  }

  function commitSeek() {
    if (!S.seeking) return;
    S.seeking = false;
    sendProgress(true);
    updateSeekUI();
  }

  async function unlockAudio() {
    if (S.audioUnlocked) return true;
    try {
      S.unlocking = true;
      audio.preload = "auto";
      audio.src = "/static/silence.mp3";
      await audio.play();
      await new Promise((resolve) => setTimeout(resolve, 30));
      audio.pause();
      S.audioUnlocked = true;
      return true;
    } catch (_) {
      return false;
    } finally {
      S.unlocking = false;
      audio.removeAttribute("src");
      audio.load();
    }
  }

  function loadItem(item, position = 0, play = true) {
    if (!item || !item.uid) return;
    const start = Math.max(0, Number(position) || 0);
    S.playingItem = item;
    S.playingItemId = item.item_id;
    S.loadedItemId = item.item_id;
    S.playingPosition = start;
    S.positionBase = 0;
    S.pendingSeek = start;
    S.lastProgressAt = 0;
    audio.preload = "auto";
    audio.src = audioUrl(item);
    audio.load();
    updateSeekUI();
    updateMediaSession(item);
    renderNow(S.session || {});
    setStatus(play ? "Loading track…" : "Tap Play to resume.", "");
    reportClientEvent("load", { seek: start, play });
    if (play) {
      const promise = audio.play();
      if (promise && promise.catch) {
        promise.catch(() => setStatus("Tap Play to start audio.", "error"));
      }
    }
  }

  function sendProgress(force = false) {
    if (!S.session || !S.playingItemId) return;
    const now = Date.now();
    if (!force && now - S.lastProgressAt < 4000) return;
    const position = currentPosition();
    if (!Number.isFinite(position)) return;
    S.lastProgressAt = now;
    S.playingPosition = position;
    api(`/api/sessions/${S.session.id}/progress`, {
      method: "POST",
      body: { item_id: S.playingItemId, position },
      keepalive: true,
    }).catch(() => {});
  }

  async function claimAndPlay(play = true) {
    if (!S.session) return null;
    S.advancing = true;
    try {
      const session = await api(`/api/sessions/${S.session.id}/claim`, { method: "POST" });
      S.session = session;
      if (!session.current) {
        S.playingItem = null;
        S.playingItemId = null;
        S.loadedItemId = null;
        applyState(session);
        setStatus("Queue empty", "");
        return null;
      }
      const item = session.current;
      applyState(session);
      if (S.loadedItemId === item.item_id && S.playingItem) {
        if (play && audio.paused) {
          try { await audio.play(); } catch (_) { setStatus("Tap Play to start audio.", "error"); }
        }
        return item;
      }
      loadItem(item, Number(session.position_seconds) || 0, play);
      return item;
    } finally {
      S.advancing = false;
    }
  }

  async function ensureSession() {
    const saved = (() => {
      try { return JSON.parse(localStorage.getItem("djt.session") || "null"); }
      catch (_) { return null; }
    })();
    if (saved && saved.id) {
      try {
        const session = await api(`/api/sessions/${saved.id}`);
        S.session = session;
        if (session.current) {
          S.playingItem = session.current;
          S.playingItemId = session.current.item_id;
          S.loadedItemId = null;
          loadItem(session.current, Number(session.position_seconds) || 0, false);
          setStatus(session.state === "paused" ? "Paused — tap Play to resume." : "Tap Play to resume.", "");
        }
        return;
      } catch (_) { /* create a new session below */ }
    }
    const created = await api("/api/sessions", { method: "POST", body: { name: "Player" } });
    S.session = { ...created, current: null, queue: [], history: [], position_seconds: 0 };
    localStorage.setItem("djt.session", JSON.stringify({ id: created.id, token: created.token }));
  }

  async function resetSession() {
    localStorage.removeItem("djt.session");
    S.session = null;
    S.playingItem = null;
    S.playingItemId = null;
    S.loadedItemId = null;
    S.lastUid = null;
    S.singleTrack = false;
    S.seeking = false;
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    await ensureSession();
    setStatus("Session reset. Pick a station to start.", "");
    renderNow(S.session);
    renderQueue(S.session);
  }

  // ---------- audio controls (gesture-safe) ----------
  async function playTrack(uid) {
    if (!S.session) return;
    await unlockAudio();
    setStatus("Starting…", "good");
    try {
      const session = await api(`/api/sessions/${S.session.id}/queue`, {
        method: "POST", body: { track_uid: uid, replace: true },
      });
      S.session = session;
      S.singleTrack = Boolean(session.station);
      S.playingItem = null;
      S.playingItemId = null;
      S.loadedItemId = null;
      applyState(session);
      const item = await claimAndPlay(true);
      setStatus(
        item && S.singleTrack
          ? `Playing single track · ${session.station.name} continues`
          : (item ? "Playing track" : "Track has no audio."),
        item ? "good" : "error",
      );
    } catch (error) {
      setStatus(error.message, "error");
    }
    refreshSoon();
  }

  async function togglePlay() {
    if (!S.session) return;
    if (audio.paused) {
      api(`/api/sessions/${S.session.id}/play`, { method: "POST" }).catch(() => {});
      if (S.playingItemId && S.loadedItemId === S.playingItemId && audio.getAttribute("src")) {
        try {
          if (audio.ended) audio.currentTime = 0;
          await audio.play();
          setStatus("Playing", "good");
        } catch (_) {
          setStatus("Could not start audio. Tap Play again.", "error");
        }
      } else {
        await unlockAudio();
        try {
          await claimAndPlay(true);
        } catch (error) {
          setStatus(error.message, "error");
        }
      }
    } else {
      S.userPaused = true;
      sendProgress(true);
      audio.pause();
      api(`/api/sessions/${S.session.id}/pause`, { method: "POST" }).catch(() => {});
      setStatus("Paused", "");
    }
  }

  async function skipTrack() {
    if (!S.session) return;
    setStatus("Skipping…", "");
    try {
      sendProgress(true);
      audio.pause();
      S.singleTrack = false;
      S.playingItem = null;
      S.playingItemId = null;
      S.loadedItemId = null;
      const session = await api(`/api/sessions/${S.session.id}/skip`, { method: "POST" });
      S.session = session;
      applyState(session);
      await claimAndPlay(true);
    } catch (error) {
      setStatus(error.message, "error");
    }
  }

  async function previousTrack() {
    if (!S.session || S.previousBusy) return;
    // The familiar music-player rule: more than three seconds in restarts the
    // current recording; earlier than that goes to the previous session track.
    if (S.playingItemId && Number.isFinite(audio.currentTime) && audio.currentTime > 3) {
      try {
        audio.currentTime = 0;
        S.seeking = false;
        sendProgress(true);
        updateSeekUI();
        setStatus("Restarted current track", "good");
      } catch (_) {
        setStatus("Could not restart track.", "error");
      }
      return;
    }
    S.previousBusy = true;
    setStatus("Going back…", "");
    const wasPaused = audio.paused;
    try {
      sendProgress(true);
      audio.pause();
      S.singleTrack = false;
      S.playingItem = null;
      S.playingItemId = null;
      S.loadedItemId = null;
      const data = await api(`/api/sessions/${S.session.id}/previous`, {
        method: "POST",
      });
      S.session = data;
      if (!data.previous) {
        applyState(data);
        if (data.current) {
          S.playingItem = data.current;
          S.playingItemId = data.current.item_id;
          S.loadedItemId = null;
          loadItem(data.current, Number(data.position_seconds) || 0, !wasPaused);
        }
        setStatus("No earlier track in this session", "");
        return;
      }
      applyState(data);
      await claimAndPlay(true);
    } catch (error) {
      setStatus(error.message, "error");
    } finally {
      S.previousBusy = false;
    }
  }

  // ---------- stations ----------
  const DISCOVERY_LABELS = ["Off", "Low", "Medium", "High"];
  const SAFE_LABELS = {
    off: "OFF",
    exclude_unsafe: "Legacy: known unsafe excluded, unknown included (not fully work-safe)",
    strict: "ON (verified safe only)",
  };

  function stationDescription(station) {
    return station.summary || station.description || "Radio station";
  }

  function closeStationMenus() {
    for (const panel of document.querySelectorAll(".station-menu")) panel.hidden = true;
    for (const button of document.querySelectorAll("[data-station-menu]")) {
      button.setAttribute("aria-expanded", "false");
    }
  }

  function renderStationList() {
    const list = $("station-list");
    if (!list) return;
    const needle = S.stationQuery.trim().toLowerCase();
    const items = S.stations.filter((station) => {
      if (!needle) return true;
      return `${station.name || ""} ${station.summary || station.description || ""} ${(station.families || []).join(" ")}`
        .toLowerCase().includes(needle);
    });
    if (!items.length) {
      list.innerHTML = `<div class="station-empty">${needle ? "No stations match your search." : "No stations yet. Create one to start listening."}</div>`;
      return;
    }
    const activeId = S.session && S.session.station ? Number(S.session.station.id) : null;
    const canDelete = Boolean(AUTH.user && AUTH.user.is_admin);
    list.innerHTML = items.map((station) => {
      const active = Number(station.id) === activeId;
      const desc = stationDescription(station);
      return `
        <div class="station-row${active ? " active" : ""}" data-station-id="${station.id}">
          <button class="station-main" type="button" data-station-play="${station.id}"
                  ${active ? 'aria-current="true"' : ""} title="Play ${esc(station.name)}">
            <strong>${esc(station.name)}</strong>
            <span>${esc(desc)}</span>
          </button>
          <button class="station-menu-button" type="button" data-station-menu="${station.id}"
                  aria-label="Menu for ${esc(station.name)}" aria-expanded="false">
            <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><circle cx="5" cy="12" r="1.6" fill="currentColor"/><circle cx="12" cy="12" r="1.6" fill="currentColor"/><circle cx="19" cy="12" r="1.6" fill="currentColor"/></svg>
          </button>
          <div class="station-menu" data-station-menu-panel="${station.id}" hidden>
            <button type="button" data-station-action="rename" data-station-id="${station.id}">Rename</button>
            <button type="button" data-station-action="edit" data-station-id="${station.id}">Edit</button>
            ${canDelete ? `<button class="danger" type="button" data-station-action="delete" data-station-id="${station.id}">Delete</button>` : ""}
          </div>
        </div>`;
    }).join("");
  }

  function syncStationActive() {
    const activeId = S.session && S.session.station ? Number(S.session.station.id) : null;
    for (const row of document.querySelectorAll("#station-list .station-row")) {
      const active = Number(row.dataset.stationId) === activeId;
      row.classList.toggle("active", active);
      const main = row.querySelector(".station-main");
      if (main) {
        if (active) main.setAttribute("aria-current", "true");
        else main.removeAttribute("aria-current");
      }
    }
  }

  async function loadStations() {
    try {
      const data = await api("/api/stations");
      S.stations = data.items || [];
      renderStationList();
      syncStationActive();
    } catch (error) {
      const list = $("station-list");
      if (list) list.innerHTML = `<div class="station-empty">${esc(error.message)}</div>`;
    }
  }

  function toggleStationMenu(id) {
    const panel = document.querySelector(`[data-station-menu-panel="${id}"]`);
    if (!panel) return;
    const wasHidden = panel.hidden;
    closeStationMenus();
    if (wasHidden) {
      panel.hidden = false;
      const button = document.querySelector(`[data-station-menu="${id}"]`);
      if (button) button.setAttribute("aria-expanded", "true");
    }
  }

  async function playStation(id) {
    if (!S.session) return;
    closeStationMenus();
    closeDrawer();
    await unlockAudio();
    setStatus("Starting station…", "good");
    try {
      const session = await api(`/api/sessions/${S.session.id}/station`, {
        method: "POST",
        body: { station_id: id },
      });
      S.session = session;
      S.singleTrack = false;
      S.playingItem = null;
      S.playingItemId = null;
      S.loadedItemId = null;
      applyState(session);
      const item = await claimAndPlay(true);
      setStatus(item ? "Playing station" : "Station has no eligible tracks.", item ? "good" : "error");
    } catch (error) {
      setStatus(error.message, "error");
    }
    refreshSoon();
  }

  async function leaveStation() {
    if (!S.session || !S.session.station) return;
    try {
      sendProgress(true);
      audio.pause();
      S.singleTrack = false;
      S.playingItem = null;
      S.playingItemId = null;
      S.loadedItemId = null;
      const session = await api(`/api/sessions/${S.session.id}/station`, { method: "DELETE" });
      S.session = session;
      audio.removeAttribute("src");
      audio.load();
      applyState(session);
      setStatus("Left station. Pick a station to start again.", "");
    } catch (error) {
      setStatus(error.message, "error");
    }
  }

  function eraLabels(ranges) {
    return (ranges || []).map((range) => {
      const start = Number(range[0]);
      const end = Number(range[1]);
      if (!Number.isFinite(start) || !Number.isFinite(end)) return "";
      if (start % 10 === 0 && end === start + 9) {
        return start >= 2000 ? `${start}s` : `${String(start).slice(2)}s`;
      }
      return start === end ? String(start) : `${start}–${end}`;
    }).filter(Boolean).join(", ");
  }

  function criteriaMarkup(station) {
    if (!station) return "";
    const rows = [];
    const criteria = station.criteria || {};
    const requested = station.requested_artists || criteria.requested_artists || [];
    const unmatched = station.unmatched_artists || criteria.unmatched_artists || [];
    const enrichmentOnly = station.enrichment_only_artists || criteria.enrichment_only_artists || [];
    if ((station.artists || []).length) {
      rows.push(`<span class="criteria-row"><strong>Artists</strong> ${esc(station.artists.join(", "))}</span>`);
    }
    if (requested.length) {
      rows.push(`<span class="criteria-row"><strong>Requested</strong> ${esc(requested.join(", "))}</span>`);
    }
    if (unmatched.length) {
      rows.push(`<span class="criteria-row"><strong>Not in library</strong> ${esc(unmatched.join(", "))}</span>`);
    }
    if (enrichmentOnly.length) {
      rows.push(`<span class="criteria-row"><strong>Recognized, no tracks</strong> ${esc(enrichmentOnly.join(", "))}</span>`);
    }
    if ((station.related_artists || []).length) {
      rows.push(`<span class="criteria-row"><strong>Related</strong> ${esc(station.related_artists.slice(0, 6).join(", "))}</span>`);
    }
    const lanes = station.lanes || criteria.lanes || [];
    if (lanes.length) {
      const laneText = lanes.map((lane) => {
        const note = lane.limited
          ? ` (limited: ${lane.match_count ?? 0})`
          : (lane.degraded ? " (family fallback)" : "");
        return `${lane.label || "Lane"}${note}`;
      }).join(" + ");
      rows.push(`<span class="criteria-row"><strong>Lanes</strong> ${esc(laneText)}</span>`);
    }
    const popularity = station.popularity || criteria.popularity;
    if (popularity && popularity.label) {
      const note = popularity.catalog_supported
        ? "" : " (no verified chart data; retained as a preference)";
      rows.push(`<span class="criteria-row"><strong>Popularity</strong> ${esc(popularity.label + note)}</span>`);
    }
    const knowledge = station.knowledge || criteria.knowledge;
    if (knowledge && knowledge.require_verified) {
      const available = Number(knowledge.available_tracks || 0);
      const note = knowledge.limited
        ? ` · limited: only ${available} verified local match${available === 1 ? "" : "es"}`
        : ` · ${available} verified local track${available === 1 ? "" : "s"}`;
      const label = knowledge.label || "Billboard Hot 100";
      rows.push(`<span class="criteria-row"><strong>Hit evidence</strong> ${esc(label)}${esc(note)}</span>`);
      rows.push(`<span class="criteria-row"><strong>Evidence scope</strong> ${esc(knowledge.note || "Chart evidence.")}</span>`);
    } else if (knowledge && knowledge.status === "error") {
      rows.push(`<span class="criteria-row"><strong>Hit evidence</strong> unavailable; no unrelated substitution applied.</span>`);
    }
    const genres = station.genres || station.families || [];
    if (genres.length) {
      rows.push(`<span class="criteria-row"><strong>Genres</strong> ${esc(genres.join(", "))}</span>`);
    }
    const eras = eraLabels(station.year_ranges);
    if (eras) rows.push(`<span class="criteria-row"><strong>Eras</strong> ${esc(eras)}</span>`);
    if ((station.moods || []).length) {
      rows.push(`<span class="criteria-row"><strong>Moods</strong> ${esc(station.moods.join(", "))}</span>`);
    }
    if (station.energy_min !== null && station.energy_min !== undefined) {
      rows.push(`<span class="criteria-row"><strong>Energy</strong> ${esc(String(station.energy_min))}–${esc(String(station.energy_max))}</span>`);
    }
    const exclusions = [
      ...(station.exclude_families || []).map((item) => `no ${item}`),
      ...(station.exclude_artists || []).map((item) => `no ${item}`),
      ...(station.exclude_years || []).map((range) => `no ${eraLabels([range])}`),
    ];
    if (exclusions.length) {
      rows.push(`<span class="criteria-row"><strong>Excludes</strong> ${esc(exclusions.join(" · "))}</span>`);
    }
    rows.push(`<span class="criteria-row"><strong>Discovery</strong> ${esc(DISCOVERY_LABELS[station.discovery] || String(station.discovery ?? 0))}</span>`);
    rows.push(`<span class="criteria-row"><strong>Work-safe</strong> ${esc(SAFE_LABELS[station.work_safe] || station.work_safe || "OFF")}</span>`);
    if (station.work_safe === "strict" && station.safety
        && Number(station.safety.policies?.strict?.included || 0) === 0) {
      rows.push(`<span class="criteria-row"><strong>Safety limit</strong> No verified-safe tracks match this station.</span>`);
    }
    const diagnostics = station.diagnostics;
    if (diagnostics) {
      const seed = diagnostics.seed;
      rows.push(
        `<span class="criteria-row"><strong>Eligibility</strong> ${esc(String(diagnostics.eligible ?? 0))} now · ${esc(String(diagnostics.eligible_after_history ?? 0))} after recent history</span>`
      );
      if (seed && seed.message) {
        rows.push(`<span class="criteria-row"><strong>Seed artist</strong> ${esc(seed.message)}</span>`);
      }
      if (diagnostics.message && diagnostics.status !== "ok") {
        rows.push(`<span class="criteria-row"><strong>Station note</strong> ${esc(diagnostics.message)}</span>`);
      }
    }
    const filterWarnings = station.filter_warnings || [];
    if (filterWarnings.length) {
      rows.push(`<span class="criteria-row"><strong>Filter correction</strong> ${esc(filterWarnings.join(" "))}</span>`);
    }
    if (station.holiday_allowed) rows.push(`<span class="criteria-row"><strong>Holiday</strong> allowed</span>`);
    return rows.join("");
  }

  function renderSafeToggle() {
    const toggle = $("station-edit-safe-toggle");
    const label = $("station-edit-safe-label");
    const note = $("station-edit-safe-note");
    if (!toggle || !label || !note) return;
    if (toggle.indeterminate) {
      label.textContent = "Work-safe: LEGACY";
      note.textContent = "Known unsafe is excluded, but unknown tracks are included. This is not fully work-safe. Toggle ON/OFF to convert.";
    } else if (toggle.checked) {
      label.textContent = "Work-safe: ON";
      note.textContent = "Only positively verified-safe tracks are eligible.";
    } else {
      label.textContent = "Work-safe: OFF";
      note.textContent = "No profanity-based exclusion.";
    }
  }

  async function openStationModal(mode, id = null) {
    S.stationMode = mode;
    S.editingStationId = id;
    const modal = $("station-modal");
    let station = id ? S.stations.find((item) => Number(item.id) === Number(id)) : null;
    if (!station) return;
    modal.hidden = false;
    if (mode === "edit") {
      try {
        const full = await api(`/api/stations/${id}`);
        if (full) station = full;
      } catch (_) { /* use the brief list payload */ }
    }
    modal.classList.toggle("rename-mode", mode === "rename");
    $("station-modal-title").textContent = mode === "rename" ? "Rename station" : "Edit station";
    $("station-create").textContent = mode === "rename" ? "Rename" : "Apply change";
    $("station-name").value = station.name || "";
    $("station-refine").value = "";
    $("station-effective-summary").textContent = station.summary || station.description || "";
    $("station-name-warning").hidden = !station.name_warning;
    if (station.name_warning) {
      const suggestion = station.suggested_name ? ` Suggested: “${station.suggested_name}”.` : "";
      $("station-name-warning").textContent =
        `This title looks like a refinement instruction. Use Rename to correct it without changing the selection criteria.${suggestion}`;
    }
    $("station-edit-discovery").value = String(station.discovery ?? 0);
    const safe = station.work_safe || "off";
    const safeToggle = $("station-edit-safe-toggle");
    safeToggle.checked = safe === "strict";
    safeToggle.indeterminate = safe === "exclude_unsafe";
    S.workSafeDirty = false;
    renderSafeToggle();
    $("station-criteria").innerHTML = criteriaMarkup(station);
    S.stationBase = {
      discovery: Number(station.discovery ?? 0),
      work_safe: safe,
    };
    setFormStatus("station-status", "");
    setTimeout(() => {
      if (mode === "rename") $("station-name").focus();
      else $("station-refine").focus();
    }, 0);
  }

  function closeStationModal() {
    $("station-modal").hidden = true;
    S.editingStationId = null;
    S.stationMode = "edit";
    S.stationBase = null;
    S.workSafeDirty = false;
  }

  async function saveStation() {
    const mode = S.stationMode;
    const id = S.editingStationId;
    const name = $("station-name").value.trim();
    const request = $("station-refine").value.trim();
    const discovery = Number($("station-edit-discovery").value);
    const safeToggle = $("station-edit-safe-toggle");
    if (!id) return;
    if (mode === "rename" && !name) {
      setFormStatus("station-status", "Enter a station name.");
      return;
    }
    const discoveryChanged = Boolean(S.stationBase && discovery !== S.stationBase.discovery);
    const settingsChanged = discoveryChanged || S.workSafeDirty;
    if (mode !== "rename" && !request && !settingsChanged) {
      setFormStatus("station-status", "Describe the change first.");
      return;
    }
    const button = $("station-create");
    button.disabled = true;
    setFormStatus("station-status", "");
    try {
      let station;
      if (mode === "rename") {
        station = await api(`/api/stations/${id}`, { method: "PATCH", body: { name } });
        closeStationModal();
        setStatus("Station renamed.", "good");
        await loadStations();
        await refresh();
      } else {
        const body = {};
        if (discoveryChanged) body.discovery = discovery;
        if (S.workSafeDirty) {
          body.work_safe = safeToggle.checked ? "strict" : "off";
        }
        if (request) {
          body.request = request;
          station = await api(`/api/stations/${id}/refine`, {
            method: "POST",
            body,
          });
        } else {
          station = await api(`/api/stations/${id}`, {
            method: "PATCH",
            body,
          });
        }
        $("station-name").value = station.name;
        $("station-effective-summary").textContent = station.summary || "";
        $("station-criteria").innerHTML = criteriaMarkup(station);
        $("station-refine").value = "";
        const safe = station.work_safe || "off";
        safeToggle.checked = safe === "strict";
        safeToggle.indeterminate = safe === "exclude_unsafe";
        S.workSafeDirty = false;
        renderSafeToggle();
        S.stationBase = {
          discovery: Number(station.discovery ?? 0),
          work_safe: safe,
        };
        const changes = [
          ...(station.applied_changes || []),
          ...(station.filter_warnings || []),
        ];
        if (station.diagnostics?.status && station.diagnostics.status !== "ok") {
          changes.push(station.diagnostics.message);
        }
        const message = changes.length ? changes.join(" ") : "Station updated.";
        setFormStatus("station-status", message, true);
        setStatus(message, "good");
        await loadStations();
        await refresh();
      }
    } catch (error) {
      setFormStatus("station-status", error.message);
    } finally {
      button.disabled = false;
    }
  }

  async function createAndPlayStation(description) {
    if (!S.session) return;
    const text = (description || $("station-prompt").value).trim();
    if (!text) {
      setFormStatus("station-create-status", "Describe what you want to hear.");
      $("station-prompt").focus();
      return;
    }
    const button = $("station-create-play");
    button.disabled = true;
    setFormStatus("station-create-status", "");
    await unlockAudio();
    setStatus("Interpreting your station…", "good");
    try {
      const body = {
        description: text,
        discovery: Number($("station-discovery").value),
        work_safe: $("station-safe").checked ? "strict" : "off",
      };
      const data = await api(`/api/sessions/${S.session.id}/station/create`, {
        method: "POST",
        body,
      });
      S.session = data.session;
      S.singleTrack = false;
      S.playingItem = null;
      S.playingItemId = null;
      S.loadedItemId = null;
      applyState(S.session);
      const item = await claimAndPlay(true);
      await loadStations();
      $("station-prompt").value = "";
      setStatus(
        item ? `Playing “${data.station.name}”` : "Station created; no eligible tracks.",
        item ? "good" : "error",
      );
    } catch (error) {
      setFormStatus("station-create-status", error.message);
      setStatus(error.message, "error");
    } finally {
      button.disabled = false;
    }
  }

  async function createSurpriseStation() {
    const button = $("station-surprise");
    button.disabled = true;
    await createAndPlayStation("Surprise me");
    button.disabled = false;
  }

  async function deleteStation(id) {
    const station = S.stations.find((item) => Number(item.id) === id);
    const name = station && station.name ? station.name : `station ${id}`;
    if (!window.confirm(`Permanently delete station “${name}”? Its active sessions will stop and its queue state will be removed. This cannot be undone.`)) return;
    closeStationMenus();
    try {
      await api(`/api/stations/${id}`, { method: "DELETE" });
      if (S.editingStationId === id) closeStationModal();
      await loadStations();
      await refresh();
      setStatus(`Station “${name}” deleted.`, "");
    } catch (error) {
      setStatus(error.message, "error");
    }
  }

  // ---------- profile preferences ----------
  function syncDjPrefs(session) {
    const pref = (session && session.dj) || {};
    const weather = $("weather-enabled");
    const zip = $("weather-zip");
    if (weather) weather.checked = pref.weather_enabled !== false;
    if (zip && document.activeElement !== zip) {
      zip.value = pref.weather_zip || "";
    }
  }

  async function saveWeatherPrefs() {
    if (!S.session) return;
    const enabled = $("weather-enabled").checked;
    const zip = $("weather-zip").value.trim();
    if (zip && !/^\d{5}$/.test(zip)) {
      setFormStatus("weather-status", "Weather ZIP must be five digits.");
      return;
    }
    setFormStatus("weather-status", "");
    try {
      const data = await api(`/api/sessions/${S.session.id}/dj`, {
        method: "PATCH",
        body: { weather_enabled: enabled, weather_zip: zip || "" },
      });
      S.session.dj = data.prefs;
      syncDjPrefs(S.session);
      setFormStatus("weather-status", "DJ preferences saved.", true);
      setStatus("DJ preferences saved.", "good");
    } catch (error) {
      setFormStatus("weather-status", error.message);
    }
  }

  // ---------- rendering ----------
  function announcementMarkup(weather, sponsor = false) {
    return `<div class="announcement-art">
      <span class="announcement-icon" aria-hidden="true">${weather ? "☁" : sponsor ? "▣" : "◉"}</span>
      <span class="announcement-kind">${weather ? "WEATHER" : sponsor ? "SPONSOR" : "COMMENTARY"}</span>
      <div class="wave" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></div>
    </div>`;
  }

  function renderNow(session) {
    const current = S.playingItem || (session && session.current);
    const art = $("art");
    const card = $("player-card");
    const badge = $("now-badge");
    const station = session && session.station;
    const leave = $("leave-station");
    card.classList.remove("is-commentary");
    badge.hidden = true;
    if (leave) leave.hidden = !station;

    if (!current) {
      art.className = "art placeholder";
      art.innerHTML = `<span id="art-initials">♪</span>`;
      $("now-title").textContent = "Nothing playing";
      $("now-artist").textContent = session && session.state === "paused"
        ? "Paused" : "Pick a station to start listening";
      $("now-detail").textContent = "";
      $("now-detail").className = "now-detail";
      $("source-label").textContent = station
        ? `STATION · ${station.name}` : "DJ-T RADIO";
    } else if (current.kind === "commentary") {
      const weather = current.artist === "Weather";
      const sponsor = current.artist === "Sponsor";
      card.classList.add("is-commentary");
      badge.hidden = false;
      badge.textContent = weather ? "Weather" : sponsor ? "Sponsor" : "Commentary";
      art.className = "art announcement";
      art.innerHTML = announcementMarkup(weather, sponsor);
      $("now-title").textContent = weather
        ? "Weather Update" : sponsor ? (current.title || "Fake Sponsor") : "Commentary";
      $("now-artist").textContent = station
        ? `${station.name} · ${weather ? "Weather" : sponsor ? "Sponsor" : "Commentary"}` : "DJ-T Radio";
      $("now-detail").textContent = current.text || "Live from DJ-T Radio.";
      $("now-detail").className = "now-detail commentary";
      $("source-label").textContent = weather
        ? `WEATHER · ${station ? station.name : "DJ-T RADIO"}`
        : sponsor
          ? `SPONSOR · ${station ? station.name : "DJ-T RADIO"}`
          : `COMMENTARY · ${station ? station.name : "DJ-T RADIO"}`;
    } else {
      art.className = "art";
      art.innerHTML = current.artwork_id
        ? `<img src="/api/artwork/${current.artwork_id}" alt="">`
        : `<span id="art-initials">${esc(initials(current.artist || current.title))}</span>`;
      $("now-title").textContent = current.title || "Unknown title";
      $("now-artist").textContent = current.artist || "Unknown artist";
      const bits = [current.album, current.year, current.genre]
        .filter(Boolean);
      $("now-detail").textContent = bits.join(" · ");
      $("now-detail").className = "now-detail";
      $("source-label").textContent = S.singleTrack && station
        ? `SINGLE TRACK · ${station.name} continues`
        : (station ? `NOW PLAYING · ${station.name}` : "DJ-T RADIO");
    }
    syncStationActive();
    updatePlayIcon();
  }

  function renderQueue(session) {
    const queue = (session && session.queue) || [];
    const upcoming = queue.filter((item) => item.status === "queued");
    $("queue-count").textContent = String(upcoming.length);
    $("queue").innerHTML = upcoming.length
      ? upcoming.map((item, index) => item.kind === "commentary" ? `
        <li class="q-commentary">
          <span class="q-num">${item.artist === "Weather" ? "WX" : "DJ"}</span>
          <span class="q-title">
            <b>${item.artist === "Weather" ? "Weather" : "Commentary"}</b>
            <span>${esc((item.text || "").slice(0, 110))}</span>
          </span>
        </li>` : `
        <li>
          <span class="q-num">${index + 1}</span>
          <span class="q-title">
            <b>${esc(item.title || "Unknown")}${item.explicit === 1 ? ' <span class="badge">E</span>' : ""}</b>
            <span>${esc(item.artist || "")}${item.album ? " — " + esc(item.album) : ""}</span>
          </span>
        </li>`).join("")
      : `<li class="empty">Up Next is filling itself as you listen.</li>`;
  }

  function updatePlayIcon() {
    const button = $("play");
    const playing = !audio.paused && !audio.ended && !audio.error;
    button.innerHTML = playing
      ? `<svg viewBox="0 0 24 24" width="26" height="26" aria-hidden="true"><path d="M7 5h4v14H7zM13 5h4v14h-4z" fill="currentColor"/></svg>`
      : `<svg viewBox="0 0 24 24" width="26" height="26" aria-hidden="true"><path d="M8 5v14l11-7z" fill="currentColor"/></svg>`;
    button.setAttribute("aria-label", playing ? "Pause" : "Play");
  }

  function applyState(session) {
    renderNow(session);
    renderQueue(session);
    const current = S.playingItem || (session && session.current);
    if (current && current.uid !== S.lastUid) {
      S.lastUid = current.uid;
      updateMediaSession(current);
    }
    updatePlayIcon();
    updateSeekUI();
    syncDjPrefs(session);
    syncProfile();
  }

  function updateMediaSession(item) {
    if (!("mediaSession" in navigator)) return;
    try {
      const commentary = item.kind === "commentary";
      const weather = commentary && item.artist === "Weather";
      navigator.mediaSession.metadata = new MediaMetadata({
        title: commentary ? (weather ? "Weather Update" : "Commentary") : (item.title || "DJ-T"),
        artist: commentary
          ? (S.session && S.session.station ? S.session.station.name : "DJ-T Radio")
          : (item.artist || ""),
        album: commentary ? "DJ-T Radio" : (item.album || ""),
        artwork: item.artwork_id
          ? [{ src: `/api/artwork/${item.artwork_id}`, sizes: "512x512" }]
          : [],
      });
      navigator.mediaSession.playbackState = audio.paused ? "paused" : "playing";
    } catch (_) { /* best effort */ }
  }

  // ---------- sidebar / up next ----------
  function openDrawer() {
    const app = $("app");
    app.classList.add("nav-open");
    $("sidebar-scrim").hidden = false;
    $("sidebar-toggle").setAttribute("aria-expanded", "true");
  }

  function closeDrawer() {
    const app = $("app");
    app.classList.remove("nav-open");
    $("sidebar-scrim").hidden = true;
    $("sidebar-toggle").setAttribute("aria-expanded", "false");
  }

  function toggleSidebar() {
    if (isMobile()) {
      if ($("app").classList.contains("nav-open")) closeDrawer();
      else openDrawer();
      return;
    }
    const app = $("app");
    app.classList.toggle("sidebar-collapsed");
    try {
      localStorage.setItem("djt.sidebar", app.classList.contains("sidebar-collapsed") ? "closed" : "open");
    } catch (_) {}
    $("sidebar-toggle").setAttribute("aria-expanded", String(!app.classList.contains("sidebar-collapsed")));
  }

  function setUpNextCollapsed(collapsed) {
    const panel = $("upnext-panel");
    panel.classList.toggle("collapsed", collapsed);
    $("upnext-toggle").setAttribute("aria-expanded", String(!collapsed));
    try { localStorage.setItem("djt.upnext", collapsed ? "closed" : "open"); } catch (_) {}
  }

  // ---------- refresh loop ----------
  async function refresh() {
    if (!S.session) return;
    try {
      const session = await api(`/api/sessions/${S.session.id}`);
      S.session = session;
      if (!S.advancing) {
        if (session.current) {
          if (!S.playingItemId) {
            S.playingItem = session.current;
            S.playingItemId = session.current.item_id;
            S.loadedItemId = null;
            loadItem(session.current, Number(session.position_seconds) || 0, false);
            setStatus(session.state === "paused"
              ? "Paused — tap Play to resume." : "Tap Play to resume.", "");
          } else if (session.current.item_id !== S.playingItemId) {
            // Another client/station change moved the server queue. Adopt it
            // explicitly; never let the server silently run ahead of the audio.
            const wasPlaying = !audio.paused;
            S.playingItem = session.current;
            S.playingItemId = session.current.item_id;
            S.loadedItemId = null;
            loadItem(session.current, Number(session.position_seconds) || 0, wasPlaying);
          }
        } else if (S.playingItemId &&
                   ["idle", "paused", "stopped"].includes(session.state)) {
          S.playingItem = null;
          S.playingItemId = null;
          S.loadedItemId = null;
          audio.pause();
          audio.removeAttribute("src");
          audio.load();
          setStatus(session.state === "paused"
            ? "Paused — tap Play to resume." : "Playback stopped.", "");
        } else if (!S.advancing && session.state === "playing"
                   && S.audioUnlocked && !S.userPaused && !S.playingItemId
                   && (session.queue || []).length) {
          // An external queue/station change filled the server queue but has
          // no current item yet. Claim it now that playback is already active.
          await claimAndPlay(true);
        }
      }
      applyState(session);
      setConn("connected", "ok");
    } catch (error) {
      if (error.status === 404) {
        setConn("session lost", "bad");
        setStatus("Session lost. Pick a station to start a new one.", "error");
        await resetSession();
        await loadStations();
      } else {
        setConn("server unreachable", "bad");
      }
    }
  }

  let refreshTimer = null;
  function refreshSoon() {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(refresh, 300);
  }

  // ---------- recovery ----------
  function clearRecovery() {
    if (S.recoveryTimer) {
      clearTimeout(S.recoveryTimer);
      S.recoveryTimer = null;
    }
  }

  function scheduleRecovery() {
    if (!S.playingItemId || S.recovering || S.advancing || S.recoveryTimer) return;
    reportClientEvent("recovery_scheduled");
    S.recoveryTimer = setTimeout(() => {
      S.recoveryTimer = null;
      recoverCurrent();
    }, 12000);
  }

  async function recoverCurrent() {
    if (!S.session || !S.playingItemId || S.advancing || S.recovering) return;
    S.recovering = true;
    const position = currentPosition();
    reportClientEvent("recovery_start", { position });
    setStatus("Reconnecting current track…", "");
    try {
      const session = await api(`/api/sessions/${S.session.id}`);
      S.session = session;
      if (session.current && session.current.item_id === S.playingItemId) {
        loadItem(session.current, position, !S.userPaused);
      } else if (!session.current) {
        await claimAndPlay(!S.userPaused);
      } else {
        S.playingItem = session.current;
        S.playingItemId = session.current.item_id;
        S.loadedItemId = null;
        loadItem(session.current, Number(session.position_seconds) || 0, !S.userPaused);
      }
    } catch (error) {
      setStatus(`Track recovery failed: ${error.message}`, "error");
      scheduleRecovery();
    } finally {
      S.recovering = false;
    }
  }

  async function onEnded() {
    if (!S.session || !S.playingItemId || S.advancing) return;
    S.advancing = true;
    S.singleTrack = false;
    const itemId = S.playingItemId;
    setStatus("Loading next track…", "");
    try {
      await api(`/api/sessions/${S.session.id}/complete`, {
        method: "POST", body: { item_id: itemId },
      });
      await claimAndPlay(true);
    } catch (error) {
      setStatus(`Could not advance: ${error.message}`, "error");
      try { await refresh(); } catch (_) { /* keep the UI alive */ }
    } finally {
      S.advancing = false;
    }
  }

  // ---------- metadata control center ----------
  let metadataPoll = null;

  function metaTag(label, kind = "") {
    return `<span class="metadata-tag ${esc(kind)}">${esc(label)}</span>`;
  }

  function metaLyricsTag(item) {
    const row = item && item.lyrics ? item.lyrics : {};
    const status = row.status || "missing";
    const kind = status === "complete" || status === "instrumental" ? "complete" : "missing";
    return metaTag(status.replaceAll("_", " "), kind);
  }

  function metaSafetyTag(status) {
    const value = status || "unknown";
    return metaTag(value, value);
  }

  function metaList(entries, attr, selected) {
    return entries.map((item) => {
      const value = esc(item[attr]);
      const active = selected && String(selected) === String(item[attr]) ? " active" : "";
      return `<button class="metadata-artist${active}" type="button" data-meta-${attr.replace("name", "artist")}="${value}">
        <span>${esc(item.name || item.album || item.artist || "")}</span>
        <small>${esc(String(item.tracks ?? item.albums ?? ""))}</small>
      </button>`;
    }).join("");
  }

  function metadataMessage(text, ok = false) {
    setFormStatus("metadata-message", text, ok);
  }

  function jobLabel(status) {
    return ({
      queued: "Queued",
      processing: "Processing",
      completed: "Completed",
      partially_completed: "Partially completed",
      failed: "Failed",
    }[status] || status || "Unknown");
  }

  function renderMetadataJob(job) {
    const panel = $("metadata-job");
    if (!panel || !job) return;
    panel.hidden = false;
    panel.className = `metadata-job ${job.status || "queued"}`;
    const details = job.details || {};
    $("metadata-job-head").innerHTML = `
      <strong>${esc(jobLabel(job.status))} · ${esc(job.scope || "job")}${job.album ? " · " + esc(job.album) : job.artist ? " · " + esc(job.artist) : ""}</strong>
      <span class="muted">${esc(job.message || "")}</span>`;
    $("metadata-job-progress").innerHTML = [
      `${job.processed_tracks || 0} of ${job.requested_tracks || 0} tracks processed`,
      `${job.lyrics_found || 0} lyrics found`,
      `${job.metadata_updated || 0} metadata updated`,
      `${job.skipped_tracks || 0} skipped`,
      `${job.failed_tracks || 0} failed`,
      details.missing_lyrics != null ? `${details.missing_lyrics} still missing/ambiguous lyrics` : "",
      details.missing_metadata != null ? `${details.missing_metadata} still missing metadata` : "",
    ].filter(Boolean).map(esc).join(" · ");
  }

  async function refreshMetadataJob() {
    const job = S.metadata.job;
    if (!job || !job.id) return;
    try {
      const fresh = await api(`/api/admin/metadata/jobs/${job.id}`);
      S.metadata.job = fresh;
      renderMetadataJob(fresh);
      if (["completed", "partially_completed", "failed"].includes(fresh.status)) {
        if (S.metadata.jobPoll) clearInterval(S.metadata.jobPoll);
        S.metadata.jobPoll = null;
        await refreshMetadataAfterJob(fresh);
      }
    } catch (error) {
      metadataMessage(error.message);
    }
  }

  function startMetadataJob(job, deduplicated = false) {
    if (!job) return;
    S.metadata.job = job;
    renderMetadataJob(job);
    if (deduplicated) {
      metadataMessage("This request is already queued; showing its live progress.", true);
    } else {
      metadataMessage("Request accepted. Enrichment is queued.", true);
    }
    if (S.metadata.jobPoll) clearInterval(S.metadata.jobPoll);
    S.metadata.jobPoll = setInterval(refreshMetadataJob, 2000);
    refreshMetadataJob();
  }

  async function refreshMetadataAfterJob(job) {
    await loadMetadataStatus();
    if (job.scope === "track" && job.track_uid) {
      try { await selectMetadataTrack(job.track_uid); return; } catch (_) {}
    }
    if (job.scope === "album" && S.metadata.album) {
      await selectMetadataAlbum(S.metadata.album);
      return;
    }
    if (job.scope === "artist" && job.artist) {
      await selectMetadataArtist(job.artist);
      return;
    }
    if (S.metadata.artist && !S.metadata.album) {
      await selectMetadataArtist(S.metadata.artist.artist_name);
    } else {
      await loadMetadataArtists($("metadata-search")?.value.trim() || "");
    }
  }

  function dashStatusLabel(state) {
    return ({
      running: "Running",
      idle: "Idle",
      waiting_for_rate_limit: "Waiting for rate limit",
      paused: "Paused",
      error: "Error",
    }[state] || state || "Unknown");
  }

  function shortTime(value) {
    if (!value) return "—";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function renderMetadataDashboard(data) {
    const worker = data?.worker || {};
    const current = worker.current;
    const state = worker.state || "idle";
    const workerEl = $("metadata-worker");
    if (workerEl) {
      const currentText = current
        ? [current.artist, current.album, current.title].filter(Boolean).join(" · ")
        : "No track/artist currently processing";
      workerEl.innerHTML = `
        <div><span class="metadata-dash-status ${esc(state)}">${esc(dashStatusLabel(state))}</span>
        <span class="metadata-dash-muted"> · last activity ${esc(shortTime(worker.last_activity))}</span></div>
        <div class="metadata-dash-muted">${esc(currentText)}</div>
        ${worker.provider_wait ? `<div class="metadata-dash-muted">MusicBrainz backoff: ${esc(String(worker.provider_wait.remaining_seconds ?? 0))}s · attempt ${esc(String(worker.provider_wait.attempts || 0))}</div>` : ""}
        ${worker.last_error ? `<div class="metadata-dash-recent-row"><span class="meta-fail">${esc(worker.last_error)}</span></div>` : ""}`;
    }
    const todayEl = $("metadata-today");
    if (todayEl) {
      const today = data?.today || {};
      todayEl.innerHTML = `
        <div>${Number(today.tracks_processed || 0)} tracks processed</div>
        <div class="metadata-dash-muted">${Number(today.lyrics_found || 0)} lyrics found · ${Number(today.metadata_updated || 0)} metadata updated</div>
        <div class="metadata-dash-muted">${Number(today.failures || 0)} failures</div>`;
    }
    const coverage = data?.coverage || {};
    const coverageEl = $("metadata-coverage-cards");
    if (coverageEl) {
      coverageEl.innerHTML = `
        <div>Metadata ${Number(coverage.metadata_enriched || 0)} / ${Number(coverage.tracks || 0)} (${Math.round(Number(coverage.metadata_coverage || 0) * 100)}%)</div>
        <div class="metadata-dash-muted">Lyrics ${Number(coverage.lyrics?.with_lyrics || 0)} / ${Number(coverage.lyrics?.total_tracks || 0)} (${Math.round(Number(coverage.lyrics?.coverage || 0) * 100)}%)</div>
        <div class="metadata-dash-muted">Safe ${Number(coverage.safety?.safe || 0)} · Unsafe ${Number(coverage.safety?.unsafe || 0)} · Unknown ${Number(coverage.safety?.unknown || 0)}</div>`;
    }
    const apiEl = $("metadata-api");
    if (apiEl) {
      apiEl.innerHTML = `<div>${Number(data?.api?.used || 0)} used / ${Number(data?.api?.limit || 0)} today</div>
        <div class="metadata-dash-muted">${Number(data?.api?.remaining || 0)} remaining</div>`;
    }
    const jobsEl = $("metadata-dash-jobs");
    if (jobsEl) {
      const queue = data?.queue || {};
      const jobs = data?.manual_jobs || [];
      jobsEl.innerHTML = `
        <div class="metadata-dash-muted">Queue: ${Number(queue.queued || 0)} queued · ${Number(queue.running || 0)} running · ${Number(queue.done || 0)} done</div>
        ${jobs.length ? jobs.map((job) => `<div class="metadata-dash-job-row">
          <span>${esc(jobLabel(job.status))} · ${esc(job.scope || "")}${job.album ? " · " + esc(job.album) : job.artist ? " · " + esc(job.artist) : ""}</span>
          <span class="metadata-dash-muted">${Number(job.processed_tracks || 0)} / ${Number(job.requested_tracks || 0)} tracks · ${Number(job.lyrics_found || 0)} lyrics · ${Number(job.failed_tracks || 0)} failed</span>
        </div>`).join("") : `<div class="metadata-dash-muted">No manual jobs yet.</div>`}`;
    }
    const recentEl = $("metadata-dash-recent");
    if (recentEl) {
      const recent = data?.recent || [];
      recentEl.innerHTML = recent.length ? recent.slice(0, 8).map((item) => `
        <div class="metadata-dash-recent-row">
          <span>${esc(shortTime(item.at))} · ${esc(item.artist || "Unknown")}${item.title ? " — " + esc(item.title) : ""}</span>
          <span class="${item.result === "failed" ? "meta-fail" : "meta-result"}">${esc(item.result)}${item.detail ? " · " + esc(item.detail) : ""}</span>
        </div>`).join("") : `<div class="metadata-dash-muted">No activity yet.</div>`;
    }
  }

  async function loadMetadataStatus() {
    try {
      const status = await api("/api/admin/metadata/dashboard");
      S.metadata.status = status;
      const worker = status.worker || {};
      const coverage = status.coverage || {};
      const paused = worker.state === "paused";
      const badge = $("metadata-coverage");
      if (badge) badge.textContent = `Auto enrichment: ${dashStatusLabel(worker.state)}`;
      const pause = $("metadata-pause");
      if (pause) pause.textContent = paused ? "Resume" : "Pause";
      const summary = $("metadata-coverage-summary");
      if (summary) {
        summary.innerHTML = [
          `Metadata ${coverage.metadata_enriched || 0} / ${coverage.tracks || 0} (${Math.round((coverage.metadata_coverage || 0) * 100)}%)`,
          `Lyrics ${coverage.lyrics?.with_lyrics || 0} / ${coverage.lyrics?.total_tracks || 0} (${Math.round((coverage.lyrics?.coverage || 0) * 100)}%)`,
          `Queue ${status.queue?.queued || 0} queued · ${status.queue?.running || 0} running`,
        ].map(esc).join("<br>");
      }
      renderMetadataDashboard(status);
    } catch (error) {
      metadataMessage(error.message);
    }
  }

  async function loadMetadataArtists(q = "") {
    try {
      const data = await api(`/api/admin/metadata/artists?q=${encodeURIComponent(q)}&limit=200`);
      S.metadata.artists = data.items || [];
      const list = $("metadata-artists");
      if (!list) return;
      list.innerHTML = S.metadata.artists.length
        ? S.metadata.artists.map((item) => `<button class="metadata-artist${S.metadata.artist && S.metadata.artist.artist_name === item.name ? " active" : ""}" type="button" data-meta-artist="${esc(item.name)}">
            <span>${esc(item.name)}</span><small>${item.tracks} tracks · ${item.lyrics_ready || 0} lyrics</small>
          </button>`).join("")
        : `<div class="metadata-empty">No artists match.</div>`;
    } catch (error) {
      metadataMessage(error.message);
    }
  }

  function clearMetadataJobPanel() {
    if (S.metadata.jobPoll) clearInterval(S.metadata.jobPoll);
    S.metadata.jobPoll = null;
    S.metadata.job = null;
    if ($("metadata-job")) $("metadata-job").hidden = true;
  }

  async function loadAlbumJob(artist, album) {
    try {
      const data = await api(`/api/admin/metadata/jobs?scope=album&artist=${encodeURIComponent(artist)}&album=${encodeURIComponent(album)}&limit=1`);
      const job = (data.items || [])[0];
      if (!job) {
        clearMetadataJobPanel();
        return;
      }
      if (["queued", "processing"].includes(job.status)) {
        startMetadataJob(job, true);
      } else {
        S.metadata.job = job;
        renderMetadataJob(job);
      }
    } catch (_) {
      clearMetadataJobPanel();
    }
  }

  async function selectMetadataArtist(name) {
    try {
      metadataMessage("");
      clearMetadataJobPanel();
      const detail = await api(`/api/admin/metadata/artist?name=${encodeURIComponent(name)}`);
      S.metadata.artist = detail;
      S.metadata.album = null;
      S.metadata.track = null;
      const albums = await api(`/api/admin/metadata/albums?artist=${encodeURIComponent(name)}&limit=200`);
      S.metadata.albums = albums.items || [];
      S.metadata.tracks = [];
      $("metadata-detail").hidden = true;
      $("metadata-browser").hidden = false;
      $("metadata-browser-head").innerHTML = `
        <div>
          <h2>${esc(name)}</h2>
          <p class="muted">${esc(String(detail.catalog?.tracks || 0))} tracks · ${esc(String(detail.catalog?.lyrics_ready || 0))} lyrics ready · ${esc(String(detail.catalog?.lyrics_missing || 0))} missing lyrics</p>
          <p class="metadata-note">${esc(detail.status || "no enrichment record")}${detail.last_error ? " · " + esc(detail.last_error) : ""}</p>
        </div>
        <div class="metadata-actions">
          <button class="primary small" type="button" data-meta-action="artist-enrich">Enrich artist</button>
          <button class="ghost small" type="button" data-meta-action="artist-lyrics">Missing lyrics</button>
        </div>`;
      renderMetadataAlbums();
      renderMetadataTracks();
      await loadMetadataArtists($("metadata-search").value.trim());
    } catch (error) {
      metadataMessage(error.message);
    }
  }

  function renderMetadataAlbums() {
    const list = $("metadata-albums");
    if (!list) return;
    const items = S.metadata.albums || [];
    $("metadata-album-count").textContent = `${items.length}`;
    list.innerHTML = items.length ? items.map((item) => {
      const active = S.metadata.album === item.name ? " active" : "";
      return `<button class="metadata-item${active}" type="button" data-meta-album="${esc(item.name)}">
        <strong>${esc(item.name)}</strong>
        <small>${esc(String(item.year || "year unknown"))} · ${item.tracks} tracks · ${item.lyrics_ready || 0} lyrics</small>
      </button>`;
    }).join("") : `<div class="metadata-empty">No albums.</div>`;
  }

  async function selectMetadataAlbum(album) {
    if (!S.metadata.artist) return;
    S.metadata.album = album;
    S.metadata.track = null;
    renderMetadataAlbums();
    try {
      const data = await api(`/api/admin/metadata/tracks?artist=${encodeURIComponent(S.metadata.artist.artist_name)}&album=${encodeURIComponent(album)}&limit=200`);
      S.metadata.tracks = data.items || [];
      $("metadata-detail").hidden = true;
      $("metadata-browser").hidden = false;
      $("metadata-browser-head").innerHTML = `
        <div>
          <h2>${esc(album)}</h2>
          <p class="muted">${esc(S.metadata.artist.artist_name)}</p>
        </div>
        <div class="metadata-actions">
          <button class="primary small" type="button" data-meta-action="album-enrich">Enrich album</button>
          <button class="ghost small" type="button" data-meta-action="album-lyrics">Missing lyrics</button>
        </div>`;
      renderMetadataTracks();
      await loadAlbumJob(S.metadata.artist.artist_name, album);
    } catch (error) {
      metadataMessage(error.message);
    }
  }

  function renderMetadataTracks() {
    const list = $("metadata-tracks");
    if (!list) return;
    const items = S.metadata.tracks || [];
    $("metadata-track-count").textContent = `${items.length}`;
    list.innerHTML = items.length ? items.map((item) => `
      <button class="metadata-item" type="button" data-meta-track="${esc(item.uid)}">
        <strong>${esc(item.title || "Untitled")}</strong>
        <small>${esc(item.artist || "")}${item.album ? " · " + esc(item.album) : ""}</small>
        <small>${metaLyricsTag(item)} ${metaSafetyTag(item.safety_status)} ${item.enriched ? "<span class=\"metadata-tag complete\">metadata</span>" : "<span class=\"metadata-tag missing\">metadata missing</span>"}</small>
      </button>`).join("") : `<div class="metadata-empty">Select an album.</div>`;
  }

  async function selectMetadataTrack(uid) {
    try {
      metadataMessage("");
      const detail = await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}`);
      S.metadata.track = detail;
      $("metadata-browser").hidden = true;
      $("metadata-detail").hidden = false;
      renderMetadataTrack(detail);
    } catch (error) {
      metadataMessage(error.message);
    }
  }

  function metaInput(id, label, value, type = "text", wide = false) {
    return `<label class="${wide ? "wide" : ""}">${esc(label)}
      <input id="${id}" type="${type}" value="${esc(value ?? "")}">
    </label>`;
  }

  function renderMetadataTrack(detail) {
    const track = detail.track || {};
    const enrichment = detail.enrichment || {};
    const artist = detail.artist || {};
    const lyrics = detail.lyrics || {};
    const effective = detail.effective || {};
    const original = detail.original || {};
    const safe = track.safety_status || "unknown";
    const families = [enrichment.family, enrichment.family2].filter(Boolean);
    const artistFamilies = artist.families || [];
    $("metadata-detail").innerHTML = `
      <div class="metadata-back">
        <button class="ghost small" type="button" data-meta-action="back">← Back to tracks</button>
      </div>
      <div class="metadata-detail-head">
        <div>
          <div class="eyebrow">${esc(track.artist || "Unknown artist")}</div>
          <h2>${esc(track.title || "Untitled")}</h2>
          <p class="muted">${esc(track.album || "No album")} · ${esc(track.duration ? fmtDuration(track.duration) : "duration unknown")}</p>
          <p>${metaLyricsTag({ lyrics })} ${metaSafetyTag(safe)} ${detail.missing?.length ? metaTag("missing: " + detail.missing.join(", "), "missing") : ""}</p>
        </div>
        <div class="metadata-actions">
          <button class="primary small" type="button" data-meta-action="track-enrich">Enrich track</button>
          <button class="ghost small" type="button" data-meta-action="safety-reclassify">Reclassify safety</button>
        </div>
      </div>

      <section class="metadata-section">
        <h3>Metadata · original and effective</h3>
        <dl class="metadata-grid">
          <div class="metadata-fact"><dt>Original tags</dt><dd>${esc(original.year || "year unknown")} · ${esc(original.genre || "genre unknown")} · ${esc(original.album_artist || original.artist || "")}</dd></div>
          <div class="metadata-fact"><dt>Effective genre</dt><dd>${esc(effective.genre_family || "—")} ${effective.genre_family2 ? " / " + esc(effective.genre_family2) : ""}</dd></div>
          <div class="metadata-fact"><dt>Subgenre</dt><dd>${esc(effective.subgenre || "—")}</dd></div>
          <div class="metadata-fact"><dt>Moods / energy</dt><dd>${esc((effective.moods || []).join(", ") || "—")} · ${esc(String(effective.energy ?? "—"))}</dd></div>
          <div class="metadata-fact"><dt>Enrichment</dt><dd>${esc(enrichment.status || "missing")} · ${esc(enrichment.source || "—")} · ${esc(String(enrichment.confidence ?? "—"))}</dd></div>
          <div class="metadata-fact"><dt>Lyrics</dt><dd>${esc(lyrics.status || "missing")} · ${esc(lyrics.source || "—")} · ${esc(String(lyrics.chars || 0))} chars</dd></div>
        </dl>
        <div class="metadata-form">
          ${metaInput("meta-genre", "Genre", enrichment.genre || "")}
          ${metaInput("meta-subgenre", "Subgenre", enrichment.subgenre || "")}
          ${metaInput("meta-families", "Families (comma separated)", families.join(", "))}
          ${metaInput("meta-moods", "Moods (comma separated)", (enrichment.moods || []).join(", "))}
          ${metaInput("meta-energy", "Energy 0–1", enrichment.energy ?? "", "number")}
          ${metaInput("meta-note", "Override note", "")}
        </div>
        <div class="metadata-actions">
          <button class="primary small" type="button" data-meta-action="track-metadata-save">Save metadata override</button>
          <button class="ghost small" type="button" data-meta-action="track-metadata-clear">Clear override</button>
        </div>
      </section>

      <section class="metadata-section">
        <h3>Work Safe classification</h3>
        <p class="metadata-note">Effective: ${metaSafetyTag(effective.safety_status || safe)} ${esc(track.safety_reason || "")} · source ${esc(track.safety_source || "—")}.</p>
        <div class="metadata-form">
          <label>Manual override
            <select id="meta-safety">
              <option value="">Use automatic classification</option>
              <option value="safe" ${safe === "safe" ? "selected" : ""}>Safe</option>
              <option value="unsafe" ${safe === "unsafe" ? "selected" : ""}>Unsafe</option>
              <option value="unknown" ${safe === "unknown" ? "selected" : ""}>Unknown</option>
            </select>
          </label>
        </div>
        <div class="metadata-actions">
          <button class="primary small" type="button" data-meta-action="safety-save">Apply manual override</button>
          <button class="ghost small" type="button" data-meta-action="safety-clear">Clear manual override</button>
        </div>
      </section>

      <section class="metadata-section">
        <h3>Lyrics</h3>
        <p class="metadata-note">${esc(lyrics.status || "missing")} · ${esc(lyrics.source || "none")}${lyrics.match_score != null ? " · match " + esc(String(lyrics.match_score)) : ""}${lyrics.retry_after ? " · retry after " + esc(lyrics.retry_after) : ""}${lyrics.last_error ? " · " + esc(lyrics.last_error) : ""}</p>
        <textarea id="meta-lyrics" class="metadata-lyrics" placeholder="Paste lyrics or load from the local file.">${esc(lyrics.text || "")}</textarea>
        <label class="inline-check"><input id="meta-lyrics-complete" type="checkbox" ${lyrics.status === "complete" || lyrics.manual_override ? "checked" : ""}> Mark these lyrics as complete</label>
        <div class="metadata-actions">
          <button class="primary small" type="button" data-meta-action="lyrics-save">Save lyrics</button>
          <button class="ghost small" type="button" data-meta-action="lyrics-import">Import local lyrics</button>
          <button class="ghost small" type="button" data-meta-action="lyrics-fetch">Fetch from LRCLIB</button>
          <button class="ghost small" type="button" data-meta-action="lyrics-reclassify">Reclassify</button>
          <button class="ghost small" type="button" data-meta-action="lyrics-clear">Clear lyrics</button>
        </div>
      </section>

      <section class="metadata-section">
        <h3>Artist relationships</h3>
        <p class="metadata-note">These are artist-level corrections and apply to this artist’s catalog.</p>
        <div class="metadata-form">
          ${metaInput("meta-artist-genres", "Genres (comma separated)", (artist.genres || []).map((x) => typeof x === "string" ? x : x.name).join(", "), "text", true)}
          ${metaInput("meta-artist-families", "Families", artistFamilies.join(", "))}
          ${metaInput("meta-artist-moods", "Moods", (artist.moods || []).join(", "))}
          ${metaInput("meta-artist-energy", "Energy", artist.energy ?? "", "number")}
          ${metaInput("meta-artist-related", "Related artists", (artist.related || []).map((x) => typeof x === "string" ? x : x.name).join(", "), "text", true)}
        </div>
        <div class="metadata-actions">
          <button class="primary small" type="button" data-meta-action="artist-metadata-save">Save artist metadata</button>
          <button class="ghost small" type="button" data-meta-action="artist-metadata-clear">Clear artist override</button>
        </div>
      </section>`;
  }

  function splitList(value) {
    return String(value || "").split(",").map((x) => x.trim()).filter(Boolean);
  }

  function metadataPayload(prefix) {
    const body = {};
    const genre = $(`${prefix}-genre`)?.value.trim();
    const subgenre = $(`${prefix}-subgenre`)?.value.trim();
    const families = $(`${prefix}-families`)?.value;
    const moods = $(`${prefix}-moods`)?.value;
    const energy = $(`${prefix}-energy`)?.value;
    const note = $(`${prefix}-note`)?.value.trim();
    if (genre) body.genre = genre;
    if (subgenre) body.subgenre = subgenre;
    if (families !== undefined) body.families = splitList(families);
    if (moods !== undefined) body.moods = splitList(moods);
    if (energy !== undefined && energy !== "") body.energy = Number(energy);
    if (note) body.note = note;
    return body;
  }

  async function metadataAction(action) {
    const trackActions = new Set([
      "track-enrich", "safety-reclassify", "track-metadata-save",
      "track-metadata-clear", "safety-save", "safety-clear",
      "lyrics-save", "lyrics-import", "lyrics-fetch", "lyrics-reclassify",
      "lyrics-clear", "artist-metadata-save", "artist-metadata-clear",
    ]);
    const uid = S.metadata.track?.track?.uid;
    if (trackActions.has(action) && !uid) return;
    try {
      metadataMessage("");
      if (action === "back") {
        $("metadata-detail").hidden = true;
        $("metadata-browser").hidden = false;
        return;
      }
      if (action === "track-enrich") {
        const result = await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}/enrich`, { method: "POST" });
        startMetadataJob(result.job, result.deduplicated);
      } else if (action === "safety-reclassify") {
        await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}/reclassify`, { method: "POST" });
        metadataMessage("Safety reclassified.", true);
      } else if (action === "track-metadata-save") {
        await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}`, {
          method: "PUT", body: metadataPayload("meta"),
        });
        metadataMessage("Metadata override saved.", true);
      } else if (action === "track-metadata-clear") {
        await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}`, { method: "DELETE" });
        metadataMessage("Track override cleared.", true);
      } else if (action === "safety-save") {
        const status = $("meta-safety").value;
        await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}/safety`, {
          method: "PUT", body: { safety_status: status || null },
        });
        metadataMessage("Safety override updated.", true);
      } else if (action === "safety-clear") {
        await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}/safety`, {
          method: "PUT", body: { safety_status: null },
        });
        metadataMessage("Safety override cleared.", true);
      } else if (action === "lyrics-save") {
        await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}/lyrics`, {
          method: "PUT", body: {
            text: $("meta-lyrics").value,
            complete: $("meta-lyrics-complete").checked,
          },
        });
        metadataMessage("Lyrics saved and classified.", true);
      } else if (action === "lyrics-import") {
        await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}/lyrics/import`, { method: "POST" });
        metadataMessage("Local lyrics imported.", true);
      } else if (action === "lyrics-fetch") {
        await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}/lyrics/fetch?force=true`, { method: "POST" });
        metadataMessage("External lyrics lookup complete.", true);
      } else if (action === "lyrics-reclassify") {
        await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}/reclassify`, { method: "POST" });
        metadataMessage("Lyrics reclassified.", true);
      } else if (action === "lyrics-clear") {
        if (!window.confirm("Clear stored lyrics for this track?")) return;
        await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}/lyrics`, { method: "DELETE" });
        metadataMessage("Lyrics cleared.", true);
      } else if (action === "artist-metadata-save") {
        const name = S.metadata.track.track.artist;
        await api(`/api/admin/metadata/artist?name=${encodeURIComponent(name)}`, {
          method: "PUT", body: {
            genres: splitList($("meta-artist-genres").value),
            families: splitList($("meta-artist-families").value),
            moods: splitList($("meta-artist-moods").value),
            energy: $("meta-artist-energy").value === "" ? undefined : Number($("meta-artist-energy").value),
            related_artists: splitList($("meta-artist-related").value),
          },
        });
        metadataMessage("Artist metadata saved.", true);
      } else if (action === "artist-metadata-clear") {
        const name = S.metadata.track.track.artist;
        await api(`/api/admin/metadata/artist?name=${encodeURIComponent(name)}`, { method: "DELETE" });
        metadataMessage("Artist override cleared.", true);
      } else if (action === "artist-enrich" || action === "artist-lyrics") {
        const artist = S.metadata.artist?.artist_name || S.metadata.track?.track.artist;
        const result = await api("/api/admin/metadata/batch", {
          method: "POST", body: {
            scope: "artist", mode: action === "artist-lyrics" ? "lyrics" : "metadata",
            artist, limit: 50,
          },
        });
        startMetadataJob(result.job, result.deduplicated);
      } else if (action === "album-enrich" || action === "album-lyrics") {
        const artist = S.metadata.artist?.artist_name;
        const album = S.metadata.album;
        const result = await api("/api/admin/metadata/batch", {
          method: "POST", body: {
            scope: "album", mode: action === "album-lyrics" ? "lyrics" : "metadata",
            artist, album, limit: 50,
          },
        });
        startMetadataJob(result.job, result.deduplicated);
      } else if (action === "library-enrich" || action === "library-lyrics") {
        const result = await api("/api/admin/metadata/batch", {
          method: "POST", body: {
            scope: "library", mode: action === "library-lyrics" ? "lyrics" : "metadata",
            after_id: S.metadata.lastAfterId || 0, limit: 25,
          },
        });
        S.metadata.lastAfterId = result.next_after_id || S.metadata.lastAfterId;
        startMetadataJob(result.job, result.deduplicated);
      }
      if (uid && S.metadata.track && action !== "back"
          && !["artist-enrich", "artist-lyrics", "album-enrich",
               "album-lyrics", "library-enrich", "library-lyrics"].includes(action)) {
        const fresh = await api(`/api/admin/metadata/tracks/${encodeURIComponent(uid)}`);
        S.metadata.track = fresh;
        renderMetadataTrack(fresh);
      }
      await loadMetadataStatus();
    } catch (error) {
      metadataMessage(error.message);
    }
  }

  function openMetadata() {
    if (!(AUTH.user && AUTH.user.is_admin)) return;
    closeProfileMenu();
    closeStreamers();
    closeAI();
    $("metadata-screen").hidden = false;
    $("metadata-detail").hidden = true;
    $("metadata-browser").hidden = false;
    $("metadata-browser-head").innerHTML = `<div><h2>Choose an artist</h2><p class="muted">Browse the collection, inspect lyrics, and correct metadata.</p></div>`;
    $("metadata-artists").innerHTML = "";
    $("metadata-job").hidden = true;
    S.metadata.job = null;
    if (S.metadata.jobPoll) clearInterval(S.metadata.jobPoll);
    S.metadata.jobPoll = null;
    loadMetadataStatus();
    loadMetadataArtists("");
    if (metadataPoll) clearInterval(metadataPoll);
    metadataPoll = setInterval(loadMetadataStatus, 4000);
  }

  function closeMetadata() {
    $("metadata-screen").hidden = true;
    if (metadataPoll) clearInterval(metadataPoll);
    metadataPoll = null;
    if (S.metadata.jobPoll) clearInterval(S.metadata.jobPoll);
    S.metadata.jobPoll = null;
  }

  function wireMetadata() {
    $("metadata-menu")?.addEventListener("click", openMetadata);
    $("metadata-close")?.addEventListener("click", closeMetadata);
    $("metadata-pause")?.addEventListener("click", async () => {
      try {
        const paused = !(S.metadata.status?.worker?.state === "paused");
        await api("/api/admin/metadata/coverage", { method: "POST", body: { paused } });
        await loadMetadataStatus();
      } catch (error) { metadataMessage(error.message); }
    });
    $("metadata-retry")?.addEventListener("click", async () => {
      try {
        await api("/api/admin/metadata/retry", { method: "POST" });
        metadataMessage("Failed enrichment jobs re-queued.", true);
        await loadMetadataStatus();
      } catch (error) { metadataMessage(error.message); }
    });
    let searchTimer = null;
    $("metadata-search")?.addEventListener("input", (event) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => loadMetadataArtists(event.target.value.trim()), 180);
    });
    $("metadata-artists")?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-meta-artist]");
      if (button) selectMetadataArtist(button.dataset.metaArtist);
    });
    $("metadata-albums")?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-meta-album]");
      if (button) selectMetadataAlbum(button.dataset.metaAlbum);
    });
    $("metadata-tracks")?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-meta-track]");
      if (button) selectMetadataTrack(button.dataset.metaTrack);
    });
    $("metadata-screen")?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-meta-action]");
      if (button) metadataAction(button.dataset.metaAction);
    });
  }

  // ---------- active streamers ----------
  let streamersPoll = null;

  function fmtLongDuration(seconds) {
    if (seconds == null) return "—";
    const n = Math.max(0, Math.round(Number(seconds) || 0));
    if (n < 60) return `${n}s`;
    const m = Math.floor(n / 60);
    if (m < 60) return `${m}m`;
    const h = Math.floor(m / 60);
    const rem = m % 60;
    return rem ? `${h}h ${rem}m` : `${h}h`;
  }

  function ageLabel(seconds) {
    if (seconds == null) return "unknown";
    const n = Math.max(0, Math.round(Number(seconds) || 0));
    if (n < 10) return "just now";
    if (n < 60) return `${n}s ago`;
    if (n < 3600) return `${Math.floor(n / 60)}m ago`;
    if (n < 86400) return `${Math.floor(n / 3600)}h ago`;
    return `${Math.floor(n / 86400)}d ago`;
  }

  function streamerIdentity(item) {
    const user = item.username || "Unlinked account";
    const device = item.device_name || "Unknown device";
    const kind = item.device_type ? ` · ${item.device_type}` : "";
    return { user, device: `${device}${kind}` };
  }

  function renderStreamers(data) {
    const summary = data?.summary || {};
    $("streamers-active").textContent = String(summary.active_listeners || 0);
    $("streamers-playing").textContent = String(summary.currently_streaming || 0);
    $("streamers-recent").textContent = String(summary.recently_active || 0);
    $("streamers-problems").textContent = String(summary.suspected_problems || 0);
    $("streamers-refreshed").textContent = data?.generated_at
      ? `Updated ${shortTime(data.generated_at)}` : "Waiting for data";

    const items = data?.items || [];
    const list = $("streamers-list");
    if (!items.length) {
      list.innerHTML = `<div class="streamers-empty">
        <strong>No listeners right now.</strong>
        <span>Sessions appear after a signed-in device connects. Playback needs recent client progress before it is marked as playing.</span>
      </div>`;
    } else {
      const activeCount = Number(summary.active_listeners || 0);
      const emptyBanner = activeCount === 0
        ? `<div class="streamers-empty compact">
            <strong>No active listeners right now.</strong>
            <span>${items.length} recent session${items.length === 1 ? "" : "s"} remain below; none have confirmed playback.</span>
          </div>`
        : "";
      list.innerHTML = emptyBanner + items.map((item) => {
        const identity = streamerIdentity(item);
        const current = item.current;
        const track = current
          ? `${current.artist || "Unknown artist"} — ${current.title || "Unknown title"}`
          : "No current item";
        const station = item.station ? item.station : "No station selected";
        const position = item.position_seconds == null
          ? `<span class="streamer-muted">Position unavailable</span>`
          : (() => {
              const duration = item.duration_seconds;
              const pct = duration > 0
                ? Math.max(0, Math.min(100, Math.round((item.position_seconds / duration) * 100)))
                : 0;
              return `<div class="streamer-progress-track"><span style="width:${pct}%"></span></div>
                <span class="streamer-muted">${esc(fmtDuration(item.position_seconds))}${duration ? ` / ${esc(fmtDuration(duration))}` : ""}</span>`;
            })();
        return `<article class="streamer-card ${esc(item.status || "")}">
          <div class="streamer-head">
            <div>
              <strong>${esc(identity.user)}</strong>
              <span class="streamer-device">${esc(identity.device)}</span>
            </div>
            <span class="streamer-status ${esc(item.status || "")}">${esc(item.status_label || item.status || "Unknown")}</span>
          </div>
          <div class="streamer-station">${esc(station)}</div>
          <div class="streamer-track">${esc(track)}</div>
          <div class="streamer-progress">${position}</div>
          <div class="streamer-meta">
            <span>Session ${esc(fmtLongDuration(item.session_seconds))}</span>
            <span>Last activity ${esc(ageLabel(item.last_activity_seconds))}</span>
            <span>${item.progress_age_seconds == null ? "No progress report" : `Progress ${esc(ageLabel(item.progress_age_seconds))}`}</span>
            <span>Connection: ${esc(item.connection || "unknown")}</span>
          </div>
        </article>`;
      }).join("");
    }
    const disconnected = Number(summary.disconnected || 0);
    const stale = Number(data?.thresholds?.stale_minutes || 30);
    $("streamers-footnote").textContent = disconnected
      ? `${disconnected} disconnected session${disconnected === 1 ? "" : "s"} shown below, excluded from active counts. Sessions with no activity for ${stale} minutes are disconnected.`
      : `Sessions with no activity for ${stale} minutes are disconnected and excluded from active counts.`;
  }

  async function loadStreamers() {
    try {
      const data = await api("/api/admin/streamers");
      renderStreamers(data);
      setFormStatus("streamers-message", "");
    } catch (error) {
      setFormStatus("streamers-message", error.message);
    }
  }

  function openStreamers() {
    if (!(AUTH.user && AUTH.user.is_admin)) return;
    closeProfileMenu();
    closeMetadata();
    closeAI();
    $("streamers-screen").hidden = false;
    $("streamers-refreshed").textContent = "Checking…";
    loadStreamers();
    if (streamersPoll) clearInterval(streamersPoll);
    streamersPoll = setInterval(() => {
      if (document.visibilityState === "visible") loadStreamers();
    }, 5000);
  }

  function closeStreamers() {
    if ($("streamers-screen")) $("streamers-screen").hidden = true;
    if (streamersPoll) clearInterval(streamersPoll);
    streamersPoll = null;
  }

  function wireStreamers() {
    $("streamers-menu")?.addEventListener("click", openStreamers);
    $("streamers-close")?.addEventListener("click", closeStreamers);
  }

  // ---------- admin AI providers ----------
  let aiLoaded = null;
  const AI_MANAGED_FIELDS = {
    "llm.enabled": "ai-llm-enabled", "llm.provider": "ai-llm-provider",
    "llm.endpoint": "ai-llm-endpoint", "llm.model": "ai-llm-model",
    "llm.key_file": "ai-llm-key", "llm.timeout": "ai-llm-timeout",
    "llm.max_tokens": "ai-llm-max-tokens", "llm.temperature": "ai-llm-temperature",
    "llm.top_p": "ai-llm-top-p",
    "tts.enabled": "ai-tts-enabled", "tts.provider": "ai-tts-provider",
    "tts.fallback": "ai-tts-fallback", "tts.endpoint": "ai-tts-endpoint",
    "tts.model": "ai-tts-model", "tts.voice": "ai-tts-voice",
    "tts.reference": "ai-tts-reference", "tts.key_file": "ai-tts-key",
    "tts.timeout": "ai-tts-timeout", "tts.speed": "ai-tts-speed",
    "persona.commentary_enabled": "ai-commentary-enabled",
    "persona.dj_name": "ai-dj-name",
    "persona.personality": "ai-personality",
    "persona.speaking_style": "ai-speaking-style",
    "persona.frequency": "ai-frequency",
    "weather.enabled": "ai-weather-enabled",
    "weather.zip": "ai-weather-zip", "weather.timezone": "ai-weather-timezone",
  };

  function markAIManaged(managed) {
    const names = new Set(managed || []);
    for (const [field, id] of Object.entries(AI_MANAGED_FIELDS)) {
      const el = $(id);
      if (!el) continue;
      const controlled = names.has(field);
      el.disabled = controlled;
      const label = el.closest("label");
      if (label) {
        label.classList.toggle("env-managed", controlled);
        label.title = controlled ? "Controlled by an environment variable" : "";
      }
    }
  }

  function aiValue(id) { return $(id)?.value ?? ""; }
  function aiChecked(id) { return Boolean($(id)?.checked); }
  function aiSet(id, value) {
    const el = $(id);
    if (!el) return;
    if (el.type === "checkbox") el.checked = Boolean(value);
    else el.value = value ?? "";
  }

  function aiStatus(text, ok = false) {
    setFormStatus("ai-message", text, ok);
  }

  function renderAISettings(data) {
    const settings = data?.settings || {};
    aiLoaded = settings;
    const llm = settings.llm || {};
    const tts = settings.tts || {};
    const persona = settings.persona || {};
    const weather = settings.weather || {};
    aiSet("ai-llm-enabled", llm.enabled);
    aiSet("ai-llm-provider", llm.provider || "none");
    aiSet("ai-llm-endpoint", llm.endpoint);
    aiSet("ai-llm-model", llm.model);
    aiSet("ai-llm-timeout", llm.timeout ?? 45);
    aiSet("ai-llm-max-tokens", llm.max_tokens ?? 300);
    aiSet("ai-llm-temperature", llm.temperature ?? 0.7);
    aiSet("ai-llm-top-p", llm.top_p ?? 1.0);
    aiSet("ai-tts-enabled", tts.enabled);
    aiSet("ai-tts-provider", tts.provider || "none");
    aiSet("ai-tts-fallback", tts.fallback || "none");
    aiSet("ai-tts-endpoint", tts.endpoint);
    aiSet("ai-tts-model", tts.model);
    aiSet("ai-tts-voice", tts.voice);
    aiSet("ai-tts-reference", tts.reference);
    aiSet("ai-tts-timeout", tts.timeout ?? 120);
    aiSet("ai-tts-speed", tts.speed ?? 1.0);
    aiSet("ai-dj-name", persona.dj_name || "DJ-T");
    aiSet("ai-personality", persona.personality);
    aiSet("ai-speaking-style", persona.speaking_style);
    aiSet("ai-frequency", persona.frequency || "normal");
    aiSet("ai-commentary-enabled", persona.commentary_enabled);
    aiSet("ai-weather-enabled", weather.enabled);
    aiSet("ai-weather-zip", weather.zip);
    aiSet("ai-weather-timezone", weather.timezone || "UTC");
    const managed = data?.managed || [];
    const badge = $("ai-status-badge");
    if (badge) {
      const keyState = [
        llm.has_key ? "LLM key" : "",
        tts.has_key ? "TTS key" : "",
      ].filter(Boolean).join(" · ");
      badge.textContent = keyState || "No keys configured";
    }
    markAIManaged(managed);
    const skip = $("ai-skip");
    if (skip) skip.textContent = (llm.enabled || tts.enabled)
      ? "Back to player" : "Skip for now — configure later";
    aiStatus(managed.length ? `Environment-managed: ${managed.join(", ")}` : "", false);
  }

  async function loadAISettings() {
    try {
      const data = await api("/api/admin/ai/settings");
      renderAISettings(data);
    } catch (error) {
      aiStatus(error.message);
    }
  }

  function collectAISettings() {
    return {
      llm: {
        enabled: aiChecked("ai-llm-enabled"),
        provider: aiValue("ai-llm-provider"),
        endpoint: aiValue("ai-llm-endpoint").trim(),
        model: aiValue("ai-llm-model").trim(),
        timeout: Number(aiValue("ai-llm-timeout")),
        max_tokens: Number(aiValue("ai-llm-max-tokens")),
        temperature: Number(aiValue("ai-llm-temperature")),
        top_p: Number(aiValue("ai-llm-top-p")),
      },
      tts: {
        enabled: aiChecked("ai-tts-enabled"),
        provider: aiValue("ai-tts-provider"),
        fallback: aiValue("ai-tts-fallback"),
        endpoint: aiValue("ai-tts-endpoint").trim(),
        model: aiValue("ai-tts-model").trim(),
        voice: aiValue("ai-tts-voice").trim(),
        reference: aiValue("ai-tts-reference").trim(),
        timeout: Number(aiValue("ai-tts-timeout")),
        speed: Number(aiValue("ai-tts-speed")),
      },
      persona: {
        commentary_enabled: aiChecked("ai-commentary-enabled"),
        dj_name: aiValue("ai-dj-name").trim(),
        personality: aiValue("ai-personality").trim(),
        speaking_style: aiValue("ai-speaking-style").trim(),
        frequency: aiValue("ai-frequency"),
      },
      weather: {
        enabled: aiChecked("ai-weather-enabled"),
        zip: aiValue("ai-weather-zip").trim(),
        timezone: aiValue("ai-weather-timezone").trim() || "UTC",
      },
    };
  }

  async function saveAISettings() {
    aiStatus("");
    try {
      const data = collectAISettings();
      const saved = await api("/api/admin/ai/settings", { method: "PUT", body: data });
      const llmKey = aiValue("ai-llm-key");
      const ttsKey = aiValue("ai-tts-key");
      if (llmKey) {
        await api("/api/admin/ai/credential", {
          method: "POST", body: { target: "llm", api_key: llmKey },
        });
      }
      if (ttsKey) {
        await api("/api/admin/ai/credential", {
          method: "POST", body: { target: "tts", api_key: ttsKey },
        });
      }
      aiSet("ai-llm-key", "");
      aiSet("ai-tts-key", "");
      renderAISettings(saved);
      aiStatus("AI settings saved. Commentary will use them without an app restart.", true);
    } catch (error) {
      aiStatus(error.message);
    }
  }

  async function testAI(target) {
    aiStatus(`Testing ${target.toUpperCase()}…`);
    try {
      const result = await api("/api/admin/ai/test", {
        method: "POST", body: { target },
      });
      aiStatus(result.message || (result.ok ? "Connected" : "Connection failed"), result.ok);
    } catch (error) {
      aiStatus(error.message);
    }
  }

  async function fetchAIModels() {
    try {
      const result = await api("/api/admin/ai/models");
      const list = $("ai-models");
      if (list) list.innerHTML = (result.items || []).map((item) => `<option value="${esc(item.id)}"></option>`).join("");
      aiStatus((result.items || []).length ? `Found ${result.items.length} model(s).` : (result.message || "No models found."), (result.items || []).length > 0);
    } catch (error) { aiStatus(error.message); }
  }

  async function fetchAIVoices() {
    try {
      const result = await api("/api/admin/ai/voices");
      const list = $("ai-voices");
      if (list) list.innerHTML = (result.items || []).map((item) => `<option value="${esc(item.id)}"></option>`).join("");
      aiStatus((result.items || []).length ? `Found ${result.items.length} voice(s).` : (result.message || "No voices found."), (result.items || []).length > 0);
    } catch (error) { aiStatus(error.message); }
  }

  async function previewAIVoice() {
    aiStatus("Generating voice preview…");
    try {
      const result = await api("/api/admin/ai/preview", { method: "POST", body: {} });
      const audioEl = $("ai-preview-audio");
      if (audioEl) {
        audioEl.hidden = false;
        audioEl.src = result.audio_url;
        audioEl.play().catch(() => {});
      }
      aiStatus(`Preview ready (${Number(result.duration || 0).toFixed(1)}s).`, true);
    } catch (error) { aiStatus(error.message); }
  }

  function openAI() {
    if (!(AUTH.user && AUTH.user.is_admin)) return;
    closeProfileMenu();
    closeMetadata();
    closeStreamers();
    $("ai-screen").hidden = false;
    loadAISettings();
  }

  function closeAI() {
    if ($("ai-screen")) $("ai-screen").hidden = true;
    const audioEl = $("ai-preview-audio");
    if (audioEl) {
      audioEl.pause();
      audioEl.removeAttribute("src");
      audioEl.hidden = true;
    }
  }

  function wireAI() {
    $("ai-menu")?.addEventListener("click", openAI);
    $("ai-close")?.addEventListener("click", closeAI);
    $("ai-skip")?.addEventListener("click", closeAI);
    $("ai-save")?.addEventListener("click", saveAISettings);
    $("ai-llm-test")?.addEventListener("click", () => testAI("llm"));
    $("ai-tts-test")?.addEventListener("click", () => testAI("tts"));
    $("ai-llm-models")?.addEventListener("click", fetchAIModels);
    $("ai-tts-voices")?.addEventListener("click", fetchAIVoices);
    $("ai-tts-preview")?.addEventListener("click", previewAIVoice);
  }

  // ---------- wiring ----------
  function wire() {
    wireMetadata();
    wireStreamers();
    wireAI();
    $("play").addEventListener("click", togglePlay);
    $("prev").addEventListener("click", previousTrack);
    $("skip").addEventListener("click", skipTrack);
    $("seek").addEventListener("pointerdown", () => { S.seeking = true; });
    $("seek").addEventListener("input", (event) => applySeek(event.target.value));
    $("seek").addEventListener("change", commitSeek);
    $("seek").addEventListener("pointerup", commitSeek);
    $("seek").addEventListener("pointercancel", commitSeek);
    $("volume").addEventListener("input", () => {
      audio.volume = Number($("volume").value);
      try { localStorage.setItem("djt.volume", String(audio.volume)); } catch (_) {}
    });

    $("sidebar-toggle").addEventListener("click", toggleSidebar);
    $("sidebar-collapse").addEventListener("click", () => {
      if (isMobile()) closeDrawer();
      else toggleSidebar();
    });
    $("sidebar-scrim").addEventListener("click", closeDrawer);
    window.addEventListener("resize", () => {
      if (!isMobile()) {
        closeDrawer();
        $("sidebar-toggle").setAttribute(
          "aria-expanded", String(!$("app").classList.contains("sidebar-collapsed")));
      }
    });

    $("station-create-play").addEventListener("click", () => createAndPlayStation());
    $("station-surprise").addEventListener("click", createSurpriseStation);
    $("station-advanced-toggle").addEventListener("click", () => {
      const panel = $("station-advanced");
      const open = panel.hidden;
      panel.hidden = !open;
      $("station-advanced-toggle").setAttribute("aria-expanded", String(open));
    });
    $("station-prompt").addEventListener("keydown", (event) => {
      if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
        event.preventDefault();
        createAndPlayStation();
      }
    });
    $("station-search").addEventListener("input", (event) => {
      S.stationQuery = event.target.value;
      renderStationList();
    });
    $("station-list").addEventListener("click", async (event) => {
      const play = event.target.closest("[data-station-play]");
      if (play) {
        await playStation(Number(play.dataset.stationPlay));
        return;
      }
      const menu = event.target.closest("[data-station-menu]");
      if (menu) {
        event.stopPropagation();
        toggleStationMenu(menu.dataset.stationMenu);
        return;
      }
      const action = event.target.closest("[data-station-action]");
      if (action) {
        const id = Number(action.dataset.stationId);
        closeStationMenus();
        if (action.dataset.stationAction === "rename") openStationModal("rename", id);
        else if (action.dataset.stationAction === "edit") openStationModal("edit", id);
        else if (action.dataset.stationAction === "delete") await deleteStation(id);
      }
    });
    document.addEventListener("click", (event) => {
      if (!event.target.closest(".station-row")) closeStationMenus();
    });

    $("station-modal-close").addEventListener("click", closeStationModal);
    $("station-cancel").addEventListener("click", closeStationModal);
    $("station-modal").addEventListener("click", (event) => {
      if (event.target === $("station-modal")) closeStationModal();
    });
    $("station-create").addEventListener("click", saveStation);
    $("station-edit-safe-toggle").addEventListener("change", () => {
      S.workSafeDirty = true;
      $("station-edit-safe-toggle").indeterminate = false;
      renderSafeToggle();
    });

    $("leave-station").addEventListener("click", leaveStation);

    $("upnext-toggle").addEventListener("click", () => {
      setUpNextCollapsed(!$("upnext-panel").classList.contains("collapsed"));
    });

    audio.addEventListener("loadstart", () => reportClientEvent("loadstart"));
    audio.addEventListener("loadedmetadata", () => {
      if (S.pendingSeek > 0 && Number.isFinite(audio.duration)
          && S.pendingSeek < audio.duration - 0.2) {
        try { audio.currentTime = S.pendingSeek; } catch (_) { /* no-op */ }
      }
      S.pendingSeek = 0;
      updateSeekUI();
      reportClientEvent("loadedmetadata");
    });
    audio.addEventListener("canplay", () => reportClientEvent("canplay"));
    audio.addEventListener("timeupdate", () => {
      if (!S.seeking) updateSeekUI();
      if (!audio.paused && S.playingItemId) sendProgress();
    });
    audio.addEventListener("durationchange", updateSeekUI);
    audio.addEventListener("seeked", () => {
      if (!S.seeking) {
        sendProgress(true);
        updateSeekUI();
      }
    });
    audio.addEventListener("playing", () => {
      S.userPaused = false;
      S.audioUnlocked = true;
      clearRecovery();
      setStatus("Playing", "good");
      setConn("connected", "ok");
      reportClientEvent("playing");
      updatePlayIcon();
      updateSeekUI();
      if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "playing";
      if (!S.playingItem) {
        if (S.session && S.session.current) loadItem(
          S.session.current, Number(S.session.position_seconds) || 0, false);
      }
    });
    audio.addEventListener("pause", () => {
      if (S.unlocking || S.advancing || audio.ended) return;
      setStatus("Paused", "");
      reportClientEvent("pause");
      sendProgress(true);
      updatePlayIcon();
      updateSeekUI();
      if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "paused";
    });
    audio.addEventListener("waiting", () => {
      if (S.unlocking) return;
      reportClientEvent("waiting");
      setStatus("Buffering track…", "");
      scheduleRecovery();
    });
    audio.addEventListener("stalled", () => {
      if (S.unlocking) return;
      reportClientEvent("stalled");
      setStatus("Track stalled; recovering…", "");
      scheduleRecovery();
    });
    audio.addEventListener("error", () => {
      if (S.unlocking || S.advancing || !audio.getAttribute("src")) return;
      reportClientEvent("error");
      setStatus("Track load failed; retrying…", "error");
      setConn("track error", "bad");
      scheduleRecovery();
      updatePlayIcon();
    });
    audio.addEventListener("ended", () => {
      reportClientEvent("ended");
      clearRecovery();
      S.seeking = false;
      S.singleTrack = false;
      updateSeekUI();
      onEnded();
    });

    if ("mediaSession" in navigator) {
      try {
        navigator.mediaSession.setActionHandler("play", () => togglePlay());
        navigator.mediaSession.setActionHandler("pause", () => togglePlay());
        navigator.mediaSession.setActionHandler("nexttrack", () => skipTrack());
        navigator.mediaSession.setActionHandler("previoustrack", () => previousTrack());
      } catch (_) { /* unsupported actions */ }
    }

    let savedVolume = null;
    try { savedVolume = localStorage.getItem("djt.volume"); } catch (_) {}
    if (savedVolume !== null) {
      audio.volume = Math.max(0, Math.min(1, Number(savedVolume)));
      $("volume").value = String(audio.volume);
    }

    try {
      const sidebar = localStorage.getItem("djt.sidebar");
      if (sidebar === "closed" && !isMobile()) $("app").classList.add("sidebar-collapsed");
      const upnext = localStorage.getItem("djt.upnext");
      setUpNextCollapsed(upnext === "closed" || (upnext === null && isMobile()));
    } catch (_) { /* storage unavailable */ }

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") refresh();
      else sendProgress(true);
    });
    window.addEventListener("pagehide", () => sendProgress(true));

    if ("serviceWorker" in navigator && (location.protocol === "https:" || location.hostname === "localhost")) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
  }

  async function init() {
    wire();
    syncProfile();
    syncDjPrefs(S.session || {});
    setStatus("Connecting…", "");
    try {
      await ensureSession();
      applyState(S.session);
      await Promise.all([loadStations(), refresh()]);
      S.poll = setInterval(() => {
        if (document.visibilityState === "visible") refresh();
      }, 2500);
      setConn("connected", "ok");
      setStatus(
        S.session && S.session.current
          ? "Tap Play to resume."
          : "Ready",
        "",
      );
    } catch (error) {
      setStatus(`Could not connect: ${error.message}`, "error");
      setConn("offline", "bad");
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
