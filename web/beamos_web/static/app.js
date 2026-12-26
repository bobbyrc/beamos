"use strict";

(function () {
  var BW = window.BW = {};
  var POLL_MS = 2000;
  var HEALTH_MS = 2000;
  var STATUS_TIMEOUT_MS = 5000;
  var ACTIVE = {
    checking_tv: true,
    waking_tv: true,
    starting_stream: true,
    waiting_for_stream: true,
    launching: true,
    reconnecting: true
  };
  // Index of the step that is current for each active phase (steps: TV, Stream, Play).
  var STEP_OF = { checking_tv: 0, waking_tv: 0, starting_stream: 0, waiting_for_stream: 1, launching: 2, reconnecting: 2 };
  var MSG_NETWORK = "Couldn't reach Beamos. Check your connection.";
  // A cast refused because the allowed devices list could not be applied: say where it is set.
  var CLIENTS_HINT = " Try again in a moment, or turn off the list in Settings \u203a Who can play streams.";
  var TAB_KEY = "beamos.watchTab";
  var SVG_NS = "http://www.w3.org/2000/svg";

  function byId(id) {
    return document.getElementById(id);
  }

  var el = {
    boot: byId("boot"),
    loginView: byId("login-view"),
    loginForm: byId("login-form"),
    loginApp: byId("login-app"),
    appNotice: byId("app-notice"),
    updated: byId("updated"),
    updatedText: byId("updated-text"),
    updatedPlays: byId("updated-plays"),
    updatedReload: byId("updated-reload"),
    password: byId("password"),
    loginError: byId("login-error"),
    loginSubmit: byId("login-submit"),
    appView: byId("app-view"),
    navWatch: byId("nav-watch"),
    navPlugins: byId("nav-plugins"),
    navSettings: byId("nav-settings"),
    watchView: byId("watch-view"),
    pluginsView: byId("plugins-view"),
    settingsView: byId("settings-view"),
    watchTitle: document.querySelector("#watch-view h1"),
    pluginsTitle: document.querySelector("#plugins-view .page-title"),
    settingsTitle: document.querySelector("#settings-view .page-title"),
    status: byId("status"),
    statusIcon: byId("status-icon"),
    statusUse: document.querySelector("#status-icon use"),
    stepPlayer: byId("step-player"),
    statusTitle: byId("status-title"),
    statusSeconds: byId("status-seconds"),
    statusDetail: byId("status-detail"),
    statusHealth: byId("status-health"),
    steps: byId("cast-steps"),
    move: byId("move"),
    stop: byId("stop"),
    moveError: byId("move-error"),
    actionError: byId("action-error"),
    tvTarget: byId("tv-target"),
    tvTargetButton: byId("tv-target-button"),
    tvTargetIcon: byId("tv-target-icon"),
    tvTargetName: byId("tv-target-name"),
    tvTargetKind: byId("tv-target-kind"),
    picker: byId("picker"),
    pickerTitle: byId("picker-title"),
    pickerHelp: byId("picker-help"),
    pickerList: byId("picker-list"),
    pickerCancel: byId("picker-cancel"),
    linkPanel: byId("link-panel"),
    linkForm: byId("link-form"),
    url: byId("url"),
    urlError: byId("url-error"),
    linkCast: byId("link-cast"),
    linkCastLabel: byId("link-cast-label"),
    linkReason: byId("link-reason"),
    linkError: byId("link-error"),
    urlKept: byId("url-kept"),
    linkSave: byId("link-save"),
    linkNaming: byId("link-naming"),
    linksResult: byId("links-result"),
    linksError: byId("links-error"),
    savedLinks: byId("saved-links"),
    savedList: byId("saved-list"),
    recentLinks: byId("recent-links"),
    recentClear: byId("recent-clear"),
    recentList: byId("recent-list"),
    recentError: byId("recent-error"),
    watchSources: byId("watch-sources"),
    watchTabs: byId("watch-tabs"),
    tabLink: byId("tab-link"),
    watchPanels: byId("watch-panels")
  };

  // In-memory state only. The one thing written to storage is the id of the last Watch tab (TAB_KEY).
  var csrf = null;
  var appShown = false;
  var lastData = null; // {cast, relay} from the last render
  var lastOk = 0; // ms timestamp of the last successful status response
  var failing = false;
  var pollTimer = null;
  var healthTimer = null;
  var pollInFlight = false;
  var stopInFlight = false;
  var castInFlight = false;
  var moveInFlight = false;
  var movable = false;
  var moveTarget = null; // name of the TV the last move was sent to
  // Bumped on sign-out and sign-in: a response that started in an older session is ignored.
  var generation = 0;

  function clearChildren(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  // Writing the same value again still makes a live region announce or re-render, so only write changes.
  function setAttrIfChanged(node, name, value) {
    if (node.getAttribute(name) !== value) {
      node.setAttribute(name, value);
    }
  }

  function setTextIfChanged(node, text) {
    if (node.textContent !== text) {
      node.textContent = text;
    }
  }

  function setHiddenIfChanged(node, hidden) {
    if (node.hidden !== hidden) {
      node.hidden = hidden;
    }
  }

  // If the focused control was hidden or removed, focus would fall to <body>; move it to the status title.
  function focusIfLost() {
    var active = document.activeElement;
    if (!active || active === document.body || active.closest("[hidden]")) {
      el.statusTitle.focus();
    }
  }

  function emit(name, detail) {
    document.dispatchEvent(new CustomEvent(name, { detail: detail }));
  }

  function setBusy(button, busy) {
    button.setAttribute("aria-busy", busy ? "true" : "false");
    var spinner = button.querySelector(".spinner");
    if (spinner) {
      spinner.hidden = !busy;
    }
  }

  function svgIcon(className, name) {
    var svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", className);
    svg.setAttribute("viewBox", "0 0 20 20");
    svg.setAttribute("width", "20");
    svg.setAttribute("height", "20");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    var use = document.createElementNS(SVG_NS, "use");
    use.setAttribute("href", "#i-" + name);
    svg.appendChild(use);
    return svg;
  }
  BW.svgIcon = svgIcon;

  async function request(method, path, body, signal) {
    var init = { method: method, credentials: "same-origin", cache: "no-store", headers: {} };
    if (method !== "GET" && csrf) {
      init.headers["X-CSRF-Token"] = csrf;
    }
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    if (signal) {
      init.signal = signal;
    }
    var res = await fetch(path, init);
    var data = null;
    if (res.status !== 204) {
      try {
        data = await res.json();
      } catch (err) {
        data = null;
      }
    }
    return { status: res.status, headers: res.headers, data: data };
  }
  BW.request = request;

  BW.errorMessage = function (res, fallback) {
    var err = res.data && res.data.error;
    return err && typeof err.message === "string" ? err.message : fallback;
  };

  BW.errorCode = function (res) {
    var err = res.data && res.data.error;
    return err && typeof err.code === "string" ? err.code : null;
  };

  BW.setError = function (node, input, message) {
    node.textContent = message;
    node.hidden = !message;
    if (input) {
      if (message) {
        input.setAttribute("aria-invalid", "true");
      } else {
        input.removeAttribute("aria-invalid");
      }
    }
  };

  BW.tvs = [];
  BW.canSave = false;
  BW.app = false; // this page belongs to the desktop app

  // The cast target lives in memory only. Until the person picks one, it follows the TV of the
  // latest cast in the status snapshot, else the first saved TV.
  var selectedId = null;
  var userChose = false;

  // "This device" can be chosen like a TV, but is not one: BW.tvs never has it. No saved TV can have this id.
  var DEVICE = { id: "@device", name: "This device", kind: "browser" };
  var deviceKnown = false; // false: the streaming service is too old for it

  BW.selectedTv = function () {
    if (selectedId === DEVICE.id) {
      return DEVICE;
    }
    var found = BW.tvs.filter(function (tv) { return tv.id === selectedId; });
    return found[0] || null;
  };

  // Whether the chosen target is taken. This device is free while a TV plays.
  BW.castActive = function () {
    if (selectedId === DEVICE.id) {
      return false;
    }
    var phase = lastData && lastData.cast ? lastData.cast.phase : null;
    return ACTIVE[phase] === true || phase === "moving";
  };

  BW.formatAge = function (seconds) {
    if (seconds < 60) {
      return "just now";
    }
    if (seconds < 3600) {
      return Math.floor(seconds / 60) + " min";
    }
    if (seconds < 86400) {
      var h = Math.floor(seconds / 3600);
      var m = Math.floor((seconds % 3600) / 60);
      return h + " h" + (m ? " " + m + " min" : "");
    }
    return Math.floor(seconds / 86400) + " d";
  };

  BW.reducedMotion = function () {
    return typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  };

  function tooManyMessage(header) {
    var seconds = parseInt(header, 10);
    if (!isFinite(seconds)) {
      return "Too many attempts. Try again later.";
    }
    return "Too many attempts. Try again in " + Math.ceil(seconds / 60) + " min.";
  }

  // ---- sources ----

  // The tabs of Watch: "Stream link", then one per plugin source in registration order (PLUGINS.md).
  var tabs = [{ id: "link", hash: "#/watch/link", link: el.tabLink, panel: el.linkPanel, readyHint: "" }];
  var shownTab = null;

  function findTab(id) {
    return tabs.filter(function (t) { return t.id === id; })[0] || null;
  }

  // The last tab used in this browser, else the first source, else the link form. Storage may be blocked;
  // the tab then lasts until the page is closed.
  function lastTab() {
    var saved = null;
    try {
      saved = localStorage.getItem(TAB_KEY);
    } catch (err) { /* blocked */ }
    return findTab(saved) || shownTab || tabs[1] || tabs[0];
  }

  // The tabs scroll sideways in one row on a narrow screen. Setting scrollLeft never scrolls the page.
  function revealTab(link) {
    el.watchTabs.scrollLeft = Math.min(link.offsetLeft, link.offsetLeft - (el.watchTabs.clientWidth - link.offsetWidth) / 2);
  }

  function showTab(tab) {
    shownTab = tab;
    tabs.forEach(function (t) {
      t.panel.hidden = t !== tab;
      setCurrent(t.link, t === tab);
    });
    if (tabs.length < 2) {
      return; // no tab list: keep the stored tab for when its plugin is back
    }
    try {
      localStorage.setItem(TAB_KEY, tab.id);
    } catch (err) { /* blocked */ }
    revealTab(tab.link);
    // Back can hide the panel that has the focus.
    if (document.activeElement && document.activeElement.closest("#watch-panels > [hidden]")) {
      tab.link.focus();
    }
  }

  // The first source that gives a readyHint names what to pick; the page shows it as text.
  function readyText() {
    var hint = tabs.map(function (t) { return t.readyHint; }).filter(Boolean)[0];
    return hint ? hint + " or paste a stream link." : "Paste a stream link.";
  }

  BW.registerSource = function (source) {
    if (typeof source.id !== "string" || !/^[a-z][a-z0-9-]*$/.test(source.id) || findTab(source.id)) {
      throw new Error("Bad source id: " + source.id);
    }
    var side = document.createElement("div");
    side.className = "pane-side";
    var main = document.createElement("div");
    main.className = "pane-main";
    source.mount(side, main);

    var hash = "#/watch/" + source.id;
    var link = document.createElement("a");
    link.className = "watch-tab";
    link.href = hash;
    link.textContent = source.label;
    var panel = document.createElement("div");
    panel.className = "watch-panel";
    panel.hidden = true;
    panel.appendChild(side);
    panel.appendChild(main);

    el.watchTabs.appendChild(link);
    el.watchPanels.appendChild(panel);
    tabs.push({ id: source.id, hash: hash, link: link, panel: panel, readyHint: typeof source.readyHint === "string" ? source.readyHint : "" });
    el.watchView.classList.add("has-sources");
    el.watchSources.hidden = false;
  };

  // ---- views and routing ----

  function showLogin(message) {
    appShown = false;
    generation += 1;
    stopPolling();
    lastData = null;
    csrf = null;
    moveTarget = null;
    movable = false;
    closePicker();
    selectedId = null;
    userChose = false;
    setFailing(false);
    resetStatusCard();
    // The stream link can carry a token, so it does not outlive the session.
    el.url.value = "";
    BW.setError(el.urlError, el.url, "");
    BW.setError(el.linkError, null, "");
    resetLinks();
    // The next sign-in starts on Watch; a tab's address is kept, so a bookmarked tab opens after it.
    if (location.hash.indexOf("#/watch/") !== 0) {
      history.replaceState(null, "", "#/");
    }
    el.password.value = "";
    BW.setError(el.loginError, el.password, message);
    el.appView.hidden = true;
    el.loginForm.hidden = BW.app; // the app has no password; it opens a signed-in window itself
    el.loginApp.hidden = !BW.app;
    el.loginView.hidden = false;
    el.password.focus();
    emit("bw:signedout");
  }
  BW.unauthorized = function () {
    showLogin("");
  };

  function showApp() {
    appShown = true;
    lastData = null;
    lastOk = Date.now();
    setFailing(false);
    el.urlKept.hidden = !BW.canSave;
    if (BW.app) {
      el.urlKept.textContent = " Links you cast or save here are kept on this computer.";
    }
    el.linkSave.hidden = !BW.canSave;
    el.loginView.hidden = true;
    el.appView.hidden = false;
  }

  function setCurrent(link, on) {
    if (on) {
      link.setAttribute("aria-current", "page");
    } else {
      link.removeAttribute("aria-current");
    }
  }

  // One row per view; Watch also has an address per tab. Each has its fragment, the name sent in bw:view, its nav link, panel, heading and title.
  var VIEWS = [
    { hash: "#/", name: "watch", link: el.navWatch, panel: el.watchView, heading: el.watchTitle, title: "Beamos" },
    { hash: "#/plugins", name: "plugins", link: el.navPlugins, panel: el.pluginsView, heading: el.pluginsTitle, title: "Plugins \u00b7 Beamos" },
    { hash: "#/settings", name: "settings", link: el.navSettings, panel: el.settingsView, heading: el.settingsTitle, title: "Settings \u00b7 Beamos" }
  ];

  function route(fromHash) {
    var current = VIEWS.filter(function (v) { return v.hash === location.hash; })[0] || VIEWS[0];
    var entered = current.panel.hidden;
    var detail = { view: current.name };
    VIEWS.forEach(function (v) {
      v.panel.hidden = v !== current;
      setCurrent(v.link, v === current);
    });
    document.title = current.title;
    if (current === VIEWS[0]) {
      var tab = tabs.filter(function (t) { return t.hash === location.hash; })[0] || lastTab();
      var hash = tabs.length > 1 ? tab.hash : "#/";
      if (location.hash !== hash) {
        history.replaceState(null, "", hash);
      }
      showTab(tab);
      detail.tab = tab.id;
      if (tab === tabs[0]) {
        loadLinks();
      }
      // A tab chosen from far down a long one starts at its top, not at the old scroll position.
      if (fromHash && !entered && tab.panel.getBoundingClientRect().top < 0) {
        tab.panel.scrollIntoView();
      }
    }
    // A tab link keeps the focus; only a change of view moves it to the heading.
    if (fromHash && entered) {
      current.heading.focus();
    }
    emit("bw:view", detail);
  }

  // ---- TV picker ----

  function updateCastLabel() {
    var tv = BW.selectedTv();
    el.linkCastLabel.textContent = tv === DEVICE ? "Play on this device" : tv ? "Cast to " + tv.name : "Cast";
  }

  // One entry per TV kind, registered by static/devices/<kind>.js (see DEVICES.md).
  BW.devices = [];
  BW.registerDevice = function (device) { BW.devices.push(device); };
  BW.device = function (kind) {
    return BW.devices.filter(function (d) { return d.kind === kind; })[0] || null;
  };
  BW.kindLabel = function (tv) {
    if (tv.kind === DEVICE.kind) {
      return "Plays in this browser";
    }
    var device = BW.device(tv.kind);
    return device ? device.label : "TV";
  };
  BW.kindIcon = function (tv) {
    if (tv.kind === DEVICE.kind) {
      return "device";
    }
    var device = BW.device(tv.kind);
    return device ? device.icon : "tv";
  };
  // People look for a TV by its name ("the bedroom one"), so lists are by name, not by kind.
  BW.byName = function (list) {
    return list.slice().sort(function (a, b) {
      return a.name.localeCompare(b.name, undefined, { sensitivity: "base", numeric: true });
    });
  };

  function targets() {
    return (deviceKnown ? [DEVICE] : []).concat(BW.byName(BW.tvs));
  }

  function hasTv(id) {
    return BW.tvs.some(function (tv) { return tv.id === id; });
  }

  function lastCastTvId() {
    var cast = lastData && lastData.cast;
    return cast && cast.tv && hasTv(cast.tv.id) ? cast.tv.id : null;
  }

  function defaultId() {
    return lastCastTvId() || (BW.tvs[0] ? BW.tvs[0].id : deviceKnown ? DEVICE.id : null);
  }

  function renderTarget() {
    var tv = BW.selectedTv();
    el.tvTarget.hidden = targets().length < 2 || !tv;
    if (tv) {
      el.tvTargetIcon.setAttribute("href", "#i-" + BW.kindIcon(tv));
      el.tvTargetName.textContent = tv.name;
      el.tvTargetKind.textContent = BW.kindLabel(tv);
      el.tvTargetButton.setAttribute("aria-label", "Cast to " + tv.name + ", " + BW.kindLabel(tv) + ". Change device");
    }
    updateCastLabel();
  }

  function selectTv(id) {
    if (id === selectedId) {
      return;
    }
    selectedId = id;
    renderTarget();
    updateControls();
    emit("bw:tvs");
    emit("bw:cast", { active: BW.castActive() });
  }

  BW.setTvs = function (list) {
    BW.tvs = list.slice();
    if (!hasTv(selectedId) && !(userChose && selectedId === DEVICE.id)) {
      userChose = false;
      selectedId = defaultId();
    }
    renderTarget();
    updateControls();
    emit("bw:tvs");
    if (el.picker.open) {
      closePicker(); // the list it showed is gone
    }
  };

  // ---- device picker (one dialog for choosing the cast target and for moving a cast) ----

  var picker = null; // {mode: "target"|"move", opener}

  function pickerOptions() {
    return Array.prototype.slice.call(el.pickerList.querySelectorAll('[role="option"]'));
  }

  function focusOption(option) {
    pickerOptions().forEach(function (o) { o.tabIndex = o === option ? 0 : -1; });
    option.focus();
  }

  function choose(option) {
    if (!option || option.getAttribute("aria-disabled") === "true") {
      return;
    }
    var mode = picker.mode;
    var tv = targets().filter(function (t) { return t.id === option.getAttribute("data-id"); })[0];
    if (mode === "move") {
      picker.opener = el.statusTitle; // Change device is disabled, then hidden, while the move runs
    }
    closePicker();
    if (!tv) {
      return;
    }
    if (mode === "move") {
      moveTo(tv);
    } else {
      userChose = true;
      if (tv === DEVICE) {
        BW.player.load(); // ready by the time something is chosen, so the click itself can start the sound
      }
      selectTv(tv.id);
    }
  }

  BW.openPicker = function (mode, opener) {
    var currentId = mode === "move" ? (lastData && lastData.cast && lastData.cast.tv ? lastData.cast.tv.id : null) : selectedId;
    picker = { mode: mode, opener: opener };
    el.pickerTitle.textContent = mode === "move" ? "Change device" : "Cast to";
    el.pickerHelp.textContent = mode === "move"
      ? "The stream moves to the TV you choose. It keeps playing here until the new TV opens it."
      : "Every Cast button uses the one you choose.";
    clearChildren(el.pickerList);
    var focusTarget = null;
    (mode === "move" ? BW.byName(BW.tvs) : targets()).forEach(function (tv) {
      var current = tv.id === currentId;
      var li = document.createElement("li");
      li.className = "picker-option";
      li.setAttribute("role", "option");
      li.setAttribute("data-id", tv.id);
      li.setAttribute("aria-selected", current ? "true" : "false");
      if (current && mode === "move") {
        li.setAttribute("aria-disabled", "true");
      }
      li.tabIndex = -1;
      li.appendChild(svgIcon("tv-kind-icon", BW.kindIcon(tv)));
      var text = document.createElement("span");
      text.className = "picker-option-text";
      var name = document.createElement("span");
      name.className = "picker-option-name";
      name.textContent = tv.name;
      var kind = document.createElement("span");
      kind.className = "tv-kind";
      kind.textContent = BW.kindLabel(tv) + (current ? (mode === "move" ? " \u00b7 Playing now" : " \u00b7 Chosen") : "");
      text.appendChild(name);
      text.appendChild(kind);
      li.appendChild(text);
      if (current) {
        li.appendChild(svgIcon("picker-check", "check"));
      }
      li.addEventListener("click", function () { choose(li); });
      el.pickerList.appendChild(li);
      if (!focusTarget && (mode === "move" ? !current : current)) {
        focusTarget = li;
      }
    });
    el.picker.showModal();
    focusOption(focusTarget || pickerOptions()[0]);
  };

  function closePicker() {
    if (!picker) {
      return;
    }
    var opener = picker.opener;
    picker = null;
    if (el.picker.open) {
      el.picker.close();
    }
    if (opener && opener.isConnected && !opener.closest("[hidden]")) {
      opener.focus();
    }
  }

  el.pickerList.addEventListener("keydown", function (e) {
    var options = pickerOptions();
    var index = options.indexOf(document.activeElement);
    var next = null;
    if (e.key === "ArrowDown") {
      next = options[Math.min(index + 1, options.length - 1)];
    } else if (e.key === "ArrowUp") {
      next = options[Math.max(index - 1, 0)];
    } else if (e.key === "Home") {
      next = options[0];
    } else if (e.key === "End") {
      next = options[options.length - 1];
    } else if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      choose(document.activeElement);
      return;
    } else {
      return;
    }
    e.preventDefault();
    focusOption(next);
  });
  el.pickerCancel.addEventListener("click", closePicker);
  // Escape fires "cancel" and closes the dialog itself; this returns focus to the opener.
  el.picker.addEventListener("close", closePicker);
  // A click on the backdrop (outside the dialog box) closes it, as Escape does.
  el.picker.addEventListener("click", function (e) {
    if (e.target === el.picker) {
      var r = el.picker.getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) {
        closePicker();
      }
    }
  });
  el.tvTargetButton.addEventListener("click", function () {
    BW.openPicker("target", el.tvTargetButton);
  });

  // ---- status card ----

  function setIcon(kind) {
    setAttrIfChanged(el.statusIcon, "class", "icon icon-" + kind);
    setAttrIfChanged(el.statusUse, "href", "#i-" + kind);
  }

  function setSteps(current) {
    el.steps.hidden = current < 0;
    Array.prototype.forEach.call(el.steps.querySelectorAll("li.step"), function (li, index) {
      li.classList.toggle("is-done", index < current);
      li.classList.toggle("is-current", index === current);
    });
  }

  function resetStatusCard() {
    setIcon("ready");
    el.status.setAttribute("data-kind", "ready");
    el.statusTitle.textContent = "";
    el.statusSeconds.textContent = "";
    el.statusDetail.textContent = "";
    el.statusDetail.hidden = true;
    setSteps(-1);
    el.move.hidden = true;
    el.stop.hidden = true;
    BW.setError(el.moveError, null, "");
    BW.setError(el.actionError, null, "");
    el.statusHealth.hidden = true;
  }

  function showDevice(device) {
    if (device === undefined) {
      return;
    }
    if (deviceKnown !== (device !== null)) {
      deviceKnown = device !== null;
      if (deviceKnown ? selectedId === null : selectedId === DEVICE.id) {
        userChose = false;
        selectTv(defaultId());
      }
      renderTarget();
    }
    BW.player.update(device);
  }

  function render(data) {
    lastData = data;
    showDevice(data.device); // absent from the replies to a cast, a move and a stop
    var cast = data.cast || {};
    var relay = data.relay || {};
    var phase = cast.phase;
    var tv = cast.tv && cast.tv.name ? cast.tv.name : "the TV";
    var active = ACTIVE[phase] === true;
    // Set while the TV is searched for by name because it did not answer at its saved address.
    var finding = typeof cast.finding === "string" ? cast.finding : "";
    var found = typeof cast.found === "string" ? cast.found : "";
    // Set after a Stop when the TV kept its AirPlay screen (a Roku refuses the Home key without Network access).
    var leftOpen = typeof cast.leftOpen === "string" ? cast.leftOpen : "";
    // A failed relay stream holds nothing, except the one this cast is still playing: the TV may still have it open.
    var running =
      relay.streamId != null &&
      (relay.state !== "failed" || (phase === "playing" && relay.streamId === cast.streamId));
    var elsewhere =
      running &&
      (cast.streamId == null || cast.streamId !== relay.streamId) &&
      !active;
    // The TV's player is opened with the starting screen while the stream still starts.
    var opening = phase === "launching" && relay.state === "starting";
    var title = "";
    var seconds = ""; // kept out of the live title so screen readers do not re-announce every tick
    var detail = "";
    var icon = "ready";

    if (active) {
      icon = "working";
      if (finding) {
        title = "Looking for " + finding + "\u2026";
        detail = "It didn't answer at its usual address.";
      } else if (cast.waitingFor === "browser") {
        title = "Getting a browser for this page\u2026";
        detail = "This happens once. " + ((BW.device(cast.tv && cast.tv.kind) || BW.devices[0]).afterWait || "The video then starts on " + tv + " by itself.") + " You can close this page.";
      } else if (phase === "checking_tv") {
        title = "Checking " + tv + "\u2026";
        detail = "Making sure nothing is playing.";
      } else if (phase === "waking_tv") {
        title = "Waking " + tv + "\u2026";
      } else if (phase === "starting_stream") {
        title = "Starting stream\u2026";
      } else if (phase === "waiting_for_stream") {
        var waited = typeof cast.waitedSeconds === "number" ? cast.waitedSeconds : 0;
        title = "Waiting for the stream\u2026";
        seconds = " " + waited + " s";
        detail = "This can take up to 90 seconds. You can close this page.";
      } else if (phase === "reconnecting") {
        title = "Reconnecting to " + tv + "\u2026";
        detail = "Playback stalled or the connection dropped. Trying to get it back for up to 2 minutes.";
      } else {
        title = (opening ? "Opening the player on " : "Starting playback on ") + tv + "\u2026";
      }
    } else if (phase === "moving") {
      var target = moveTarget || "another TV";
      icon = "moving";
      title = "Moving to " + target + "\u2026";
      detail = "Still playing on " + tv + " until " + target + " opens it.";
      if (finding) {
        title = "Looking for " + finding + "\u2026";
        detail = "It didn't answer at its usual address. Still playing on " + tv + ".";
      }
    } else if (elsewhere) {
      icon = "elsewhere";
      title = "A stream is running";
      detail = "Started somewhere else. Stop it to cast something new.";
    } else if (phase === "playing") {
      icon = "playing";
      title = "Playing on " + tv;
      detail = (BW.device(cast.tv && cast.tv.kind) || BW.devices[0]).playing + (relay.state === "recovering" || cast.screen === "reconnecting" ? " Reconnecting\u2026" : "");
      if (relay.state === "failed") {
        icon = "failed";
        title = "Stream failed";
        detail = (relay.error ? relay.error + " " : "") + "Stop it to cast something new.";
      }
    } else if (phase === "ended") {
      icon = "stopped";
      title = "Stream ended";
      detail = "Nothing is playing from Beamos.";
    } else if (phase === "failed") {
      icon = "failed";
      title = "Couldn't cast to " + tv;
      detail = cast.error && cast.error.message ? cast.error.message : "";
      if (cast.error && cast.error.code === "clients_not_applied") {
        detail += CLIENTS_HINT;
      }
    } else if (phase === "paused") {
      icon = "stopped";
      title = "Paused on " + tv;
      detail = cast.error && cast.error.message ? cast.error.message : "Paused by another app. Nothing is streaming.";
    } else if (phase === "cancelled") {
      icon = "stopped";
      title = "Stopped";
      detail = "The cast was stopped.";
    } else if (BW.allowNoTvs && !BW.tvs.length && !deviceKnown) {
      title = "Add your TV";
      detail = "Open Settings and choose Add TV. Then paste a stream link here.";
    } else {
      title = "Ready";
      detail = readyText() + (BW.tvs.length || !deviceKnown ? "" : " It plays on this device. To cast to a TV, add one in Settings.");
      if (relay.state === "failed") {
        detail = "The last stream failed." + (relay.error ? " " + relay.error : "") + " " + detail;
      }
    }

    if (!userChose && !el.picker.open && cast.tv && hasTv(cast.tv.id)) {
      selectTv(cast.tv.id);
    }
    movable = phase === "playing" && BW.tvs.length >= 2 && !elsewhere && relay.state !== "failed";
    if (found && !finding && (active || phase === "playing" || phase === "moving")) {
      detail = (detail ? detail + " " : "") + "Found " + found + " at a new address.";
    }
    if (leftOpen && !elsewhere && (phase === "ended" || phase === "cancelled" || phase === "failed")) {
      detail = (detail ? detail + " " : "") + leftOpen + " stays on its AirPlay screen until you press Home on its remote.";
    }
    setIcon(icon);
    setAttrIfChanged(el.status, "data-kind", icon);
    setTextIfChanged(el.statusTitle, title);
    setTextIfChanged(el.statusSeconds, seconds);
    setTextIfChanged(el.statusDetail, detail);
    setHiddenIfChanged(el.statusDetail, !detail);
    setTextIfChanged(el.stepPlayer, "Play");
    setSteps(active ? (opening || cast.waitingFor === "browser" ? 0 : STEP_OF[phase]) : -1);
    setTextIfChanged(el.stop, BW.player.shown() && cast.tv && !elsewhere ? "Stop on " + tv : "Stop stream");
    el.stop.hidden = !(active || running);
    var moveErr = phase === "playing" && cast.moveError ? cast.moveError : null;
    var moveText = moveErr
      ? "Couldn't move to " + (moveTarget || "the other TV") + ". " + (moveErr.message || "") +
        (moveErr.code === "clients_not_applied" ? CLIENTS_HINT : "")
      : "";
    setTextIfChanged(el.moveError, moveText);
    setHiddenIfChanged(el.moveError, !moveText);
    setTextIfChanged(el.appNotice, data.notice || "");
    setHiddenIfChanged(el.appNotice, !data.notice);
    renderHealth();
    updateControls();
    emit("bw:cast", { active: BW.castActive() });
  }

  function renderHealth() {
    var text = "";
    var tone = "secondary";
    var relay = lastData && lastData.relay;
    if (failing) {
      text = "Status may be out of date. Last update " + Math.floor((Date.now() - lastOk) / 1000) + " s ago.";
      tone = "warning";
    } else if (relay && relay.reachable === true) {
      text = "Service online";
    } else if (relay && relay.reachable === false) {
      text = "Service offline";
      tone = "danger";
    }
    setTextIfChanged(el.statusHealth, text); // each write makes the browser redraw, even an unchanged one
    setHiddenIfChanged(el.statusHealth, !text);
    setAttrIfChanged(el.statusHealth, "class", "health tone-" + tone);
  }

  // The "last update" line ticks every 2 s only while polls are failing.
  function setFailing(value) {
    failing = value;
    if (value && healthTimer === null) {
      healthTimer = setInterval(renderHealth, HEALTH_MS);
    }
    if (!value && healthTimer !== null) {
      clearInterval(healthTimer);
      healthTimer = null;
    }
    renderHealth();
  }

  // ---- move ----

  function updateControls() {
    el.move.hidden = !movable;
    el.move.disabled = moveInFlight;
    if (!movable && picker && picker.mode === "move") {
      closePicker();
    }
    setBusy(el.linkCast, castInFlight);
    el.linkCast.disabled = castInFlight || BW.castActive();
    el.linkReason.hidden = !BW.castActive();
    Array.prototype.forEach.call(el.linkPanel.querySelectorAll('[data-action="cast"]'), function (button) {
      button.disabled = el.linkCast.disabled;
    });
  }

  async function moveTo(tv) {
    if (moveInFlight) {
      return;
    }
    moveInFlight = true;
    moveTarget = tv.name;
    BW.setError(el.actionError, null, "");
    updateControls();
    var message = "";
    var gen = generation;
    try {
      var res = await request("POST", "/api/cast/move", { tv: tv.id });
      if (gen !== generation) {
        return;
      }
      if (res.status === 401) {
        BW.unauthorized();
        return;
      }
      if (res.status === 202 && res.data && res.data.cast) {
        render({ cast: res.data.cast, relay: (lastData && lastData.relay) || {} });
        poll();
      } else {
        message = BW.errorMessage(res, "Couldn't move the cast. Try again.");
      }
    } catch (err) {
      message = MSG_NETWORK;
    } finally {
      moveInFlight = false;
      updateControls();
    }
    if (gen !== generation) {
      return;
    }
    BW.setError(el.actionError, null, message);
    focusIfLost();
  }

  // ---- polling ----

  function startPolling() {
    if (pollTimer === null) {
      pollTimer = setInterval(poll, POLL_MS);
    }
    poll();
  }

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  // The server has other page files than the ones this tab loaded. It never reloads by itself: something may play here.
  function showUpdated(page) {
    var loaded = document.documentElement.getAttribute("data-page");
    var old = !!(loaded && page && page !== loaded);
    setHiddenIfChanged(el.updated, !old);
    setTimeout(function () { // a screen reader reads a text only when it comes after the place that shows it
      setTextIfChanged(el.updatedText, old ? "Beamos was updated." : "");
    }, 100);
    setTextIfChanged(el.updatedPlays, BW.player.shown() ? "Reloading stops what plays on this device." : "");
  }

  el.updatedReload.addEventListener("click", function () {
    location.reload();
  });

  async function poll() {
    if (!appShown || pollInFlight) {
      return;
    }
    pollInFlight = true;
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    var timeout = setTimeout(function () {
      if (controller) {
        controller.abort();
      }
    }, STATUS_TIMEOUT_MS);
    var gen = generation;
    try {
      var res = await request("GET", "/api/status", undefined, controller ? controller.signal : null);
      if (!appShown || gen !== generation) {
        return;
      }
      if (res.status === 401) {
        BW.unauthorized();
        return;
      }
      if (res.status !== 200 || !res.data) {
        throw new Error("status");
      }
      lastOk = Date.now();
      setFailing(false);
      render(res.data);
      showUpdated(res.data.page);
    } catch (err) {
      if (appShown && gen === generation) {
        setFailing(true);
      }
    } finally {
      clearTimeout(timeout);
      pollInFlight = false;
    }
  }

  BW.refresh = poll;
  BW.focusStatus = function () {
    el.statusTitle.focus({ preventScroll: true });
  };

  // ---- cast and stop ----

  // here: only for the player's own buttons. true plays on this device, "instead" also ends what another device plays.
  BW.startCast = async function (body, ui, here) {
    if (castInFlight) {
      return false;
    }
    var tv = here ? DEVICE : BW.selectedTv();
    BW.setError(ui.error, null, tv ? "" : "Add a TV in Settings first.");
    if (!tv) {
      return false;
    }
    castInFlight = true;
    setBusy(ui.button, true);
    ui.button.disabled = true;
    updateControls();
    var message = "";
    var gen = generation;
    try {
      var res = await (tv === DEVICE ? BW.player.begin(body, here === "instead") : request("POST", "/api/cast", Object.assign({ tv: tv.id }, body)));
      if (gen !== generation) {
        return false;
      }
      if (res.status === 401) {
        BW.unauthorized();
        return false;
      }
      if (res.status === 202 && res.data && res.data.cast) {
        render({ cast: res.data.cast, relay: (lastData && lastData.relay) || {} });
        if (window.innerWidth < 1024) {
          el.status.scrollIntoView({ block: "start", behavior: BW.reducedMotion() ? "auto" : "smooth" });
        }
        poll();
        return true;
      }
      if (tv === DEVICE && res.status === 202) {
        render(Object.assign({}, lastData, { device: res.data.device }));
        BW.player.reveal();
        return true;
      }
      if (tv === DEVICE && BW.errorCode(res) === "device_busy") {
        await poll();
        if (gen === generation) {
          BW.player.ask(function () { return startAndList(body, ui, "instead"); });
          BW.player.reveal();
        }
        return false;
      }
      message = BW.errorMessage(res, "Couldn't start the cast. Try again.");
    } catch (err) {
      message = MSG_NETWORK;
    } finally {
      castInFlight = false;
      setBusy(ui.button, false);
      ui.button.disabled = tv !== DEVICE && BW.castActive();
      updateControls();
    }
    if (gen === generation) {
      BW.setError(ui.error, null, message);
    }
    return false;
  };

  function castBusy(cast) {
    return ACTIVE[cast.phase] === true || cast.phase === "moving";
  }

  // A stream_changed 409 means the cast got its stream after our last poll. Retrying with that stream
  // only ever stops the job the user asked to stop, so one retry is safe.
  async function onStop() {
    if (stopInFlight || !lastData) {
      return;
    }
    var relay = lastData.relay || {};
    var cast = lastData.cast || {};
    var streamId = ACTIVE[cast.phase] === true ? cast.streamId || null : relay.streamId || null;
    var sentDuringCast = castBusy(cast);
    var message = "";
    var gen = generation;
    stopInFlight = true;
    el.stop.disabled = true;
    setBusy(el.stop, true);
    BW.setError(el.actionError, null, "");
    try {
      var res = await request("POST", "/api/stop", { streamId: streamId });
      if (gen !== generation) {
        return;
      }
      if (res.status === 401) {
        BW.unauthorized();
        return;
      }
      if (res.status === 409 && BW.errorCode(res) === "stream_changed" && sentDuringCast) {
        var fresh = await request("GET", "/api/status");
        if (gen !== generation) {
          return;
        }
        if (fresh.status === 401) {
          BW.unauthorized();
          return;
        }
        if (fresh.status === 200 && fresh.data) {
          render(fresh.data);
        }
        var retryId = fresh.status === 200 && fresh.data && fresh.data.cast && castBusy(fresh.data.cast) ? fresh.data.cast.streamId : null;
        if (typeof retryId === "string" && retryId !== "" && retryId !== streamId) {
          res = await request("POST", "/api/stop", { streamId: retryId });
          if (gen !== generation) {
            return;
          }
          if (res.status === 401) {
            BW.unauthorized();
            return;
          }
        }
      }
      if (res.status === 200 && res.data && res.data.cast && res.data.relay) {
        render(res.data);
      } else {
        message = BW.errorMessage(res, "Couldn't stop the stream. Try again.");
      }
    } catch (err) {
      message = MSG_NETWORK;
    } finally {
      stopInFlight = false;
      el.stop.disabled = false;
      setBusy(el.stop, false);
    }
    if (gen !== generation) {
      return;
    }
    BW.setError(el.actionError, null, message);
    focusIfLost();
    poll();
  }

  // ---- stream link form ----

  function isHttpUrl(value) {
    try {
      var parsed = new URL(value);
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch (err) {
      return false;
    }
  }

  function checkUrl() {
    var value = el.url.value.trim();
    var ok = isHttpUrl(value);
    BW.setError(el.urlError, el.url, ok ? "" : "Enter a full http or https link.");
    return ok ? value : null;
  }

  function onLinkSubmit(event) {
    event.preventDefault();
    var url = checkUrl();
    if (url === null) {
      el.url.focus();
      return;
    }
    castLink(url, el.linkCast, el.linkError);
  }

  // ---- saved and recent links ----

  // The server keeps both lists; the page holds them only while signed in, because an address can carry a token.
  var links = { saved: [], recent: [] };
  // id -> {key, node}: a row is kept while its link is unchanged, so an open form, an error or a spinner stays.
  var linkRows = {};
  var linksSeq = 0; // a list read before a later change or read is ignored
  var linksBusy = false;
  var linksAgain = false; // a read was asked for during a change

  async function castLink(url, button, error) {
    var focused = document.activeElement === button;
    // remember: only this form and its lists send it, so a cast from a plugin is not kept.
    await startAndList({ url: url, remember: true }, { button: button, error: error });
    // The button was disabled meanwhile, which drops its focus.
    if (focused && (document.activeElement === document.body || document.activeElement === button)) {
      (button.disabled ? el.statusTitle : button).focus({ preventScroll: true });
    }
  }

  async function startAndList(body, ui, here) {
    if (await BW.startCast(body, ui, here) && body.remember) {
      loadLinks();
    }
  }

  function shorten(text) {
    return text.length > 48 ? text.slice(0, 32) + "\u2026" + text.slice(-15) : text;
  }

  function addressParts(url) {
    try {
      var parsed = new URL(url);
      var rest = parsed.pathname + parsed.search + parsed.hash;
      return { host: shorten(parsed.host), rest: rest === "/" ? "" : shorten(rest) };
    } catch (err) {
      return { host: shorten(url), rest: "" };
    }
  }

  function make(tag, className, text) {
    var node = document.createElement(tag);
    node.className = className;
    if (text) {
      node.textContent = text;
    }
    return node;
  }

  function linkButton(text, className, action, label, handler) {
    var button = make("button", "btn btn-small " + className);
    button.type = "button";
    button.setAttribute("data-action", action);
    button.setAttribute("aria-label", label);
    button.appendChild(make("span", "", text));
    var spinner = make("span", "spinner");
    spinner.setAttribute("aria-hidden", "true");
    spinner.hidden = true;
    button.appendChild(spinner);
    button.addEventListener("click", handler);
    return button;
  }

  function closeOnEscape(node, close) {
    node.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        e.preventDefault();
        close();
      }
    });
  }

  // Asks for a name in the page. While it is open it replaces `instead`; closing gives focus back to `opener`.
  function askName(parent, instead, opener, id, about, value, save) {
    var form = make("form", "stack link-name");
    form.noValidate = true;
    var field = make("div", "field");
    var label = make("label", "field-label", "Name");
    label.htmlFor = "link-name-" + id;
    var input = document.createElement("input");
    input.type = "text";
    input.id = "link-name-" + id;
    input.autocomplete = "off";
    input.maxLength = 80;
    input.value = value;
    input.setAttribute("aria-label", "Name for " + about);
    var error = make("p", "field-error");
    error.id = "link-name-error-" + id;
    error.hidden = true;
    input.setAttribute("aria-describedby", error.id);
    field.appendChild(label);
    field.appendChild(input);
    field.appendChild(error);
    form.appendChild(field);
    var buttons = make("div", "button-row");
    var submit = linkButton("Save", "btn-secondary", "save-name", "Save name for " + about, function () {});
    submit.type = "submit";
    buttons.appendChild(submit);
    buttons.appendChild(linkButton("Cancel", "btn-quiet", "cancel-name", "Cancel naming " + about, cancel));
    form.appendChild(buttons);

    function close() {
      form.remove();
      parent.hidden = parent === el.linkNaming;
      instead.hidden = false;
    }
    function cancel() {
      close();
      opener.focus();
    }
    closeOnEscape(form, cancel);
    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      var name = input.value.trim();
      BW.setError(error, input, name ? "" : "Enter a name.");
      if (!name) {
        input.focus();
        return;
      }
      if (await save(name, submit, error)) {
        close();
      }
    });
    instead.hidden = true;
    parent.hidden = false;
    parent.appendChild(form);
    input.focus();
    input.select();
  }

  function linkRow(link) {
    var parts = addressParts(link.url);
    var saved = typeof link.name === "string";
    var title = saved ? link.name : parts.host + parts.rest;
    var path = "/api/links/" + encodeURIComponent(link.id);
    var li = make("li", "tv-item");
    var main = make("div", "tv-main");
    main.appendChild(make("span", "tv-name", saved ? link.name : parts.host));
    if (!saved && parts.rest) {
      main.appendChild(make("span", "tv-host", parts.rest));
    }
    var actions = make("div", "tv-actions");
    var error = make("p", "field-error tv-error");
    error.hidden = true;

    function remove(button) {
      return changeLinks("DELETE", path, undefined, button, error, "Removed " + title + ".");
    }
    function askRemove() {
      var box = make("div", "tv-confirm");
      box.appendChild(make("p", "", "Remove " + title + "? You will need the link to save it again."));
      var buttons = make("div", "button-row");
      var keep = linkButton("Keep", "btn-quiet", "keep", "Keep " + title, close);
      function close() {
        box.remove();
        actions.hidden = false;
        removeButton.focus();
      }
      buttons.appendChild(linkButton("Remove", "btn-danger", "confirm-remove", "Remove " + title, async function (e) {
        if (await remove(e.currentTarget) === false && box.isConnected) {
          close();
        }
      }));
      buttons.appendChild(keep);
      box.appendChild(buttons);
      closeOnEscape(box, close);
      actions.hidden = true;
      li.insertBefore(box, error);
      keep.focus();
    }

    var cast = linkButton("Cast", "btn-secondary", "cast", "Cast " + title, function () {
      castLink(link.url, cast, error);
    });
    var nameButton = linkButton(saved ? "Rename" : "Save", "btn-secondary", "name", (saved ? "Rename " : "Save ") + title, function () {
      BW.setError(error, null, "");
      askName(li, actions, nameButton, link.id, title, saved ? link.name : "", function (name, button, nameError) {
        return saved
          ? nameLink("PUT", path, { name: name }, link.url, button, nameError)
          : nameLink("POST", "/api/links", { name: name, url: link.url }, link.url, button, nameError);
      });
    });
    var removeButton = linkButton("Remove", "btn-secondary btn-danger-text", "remove", "Remove " + title, function () {
      BW.setError(error, null, "");
      if (saved) {
        askRemove();
      } else {
        remove(removeButton);
      }
    });
    [cast, nameButton, removeButton].forEach(function (button) { actions.appendChild(button); });
    [main, actions, error].forEach(function (node) { li.appendChild(node); });
    return li;
  }

  function setLinks(data) {
    links = data;
    var active = document.activeElement;
    var section = active ? active.closest("#saved-links, #recent-links") : null;
    var kept = {};
    [[el.savedLinks, el.savedList, BW.byName(links.saved)], [el.recentLinks, el.recentList, links.recent]].forEach(function (part) {
      var nodes = part[2].map(function (link) {
        var key = JSON.stringify(link);
        var row = linkRows[link.id];
        kept[link.id] = row && row.key === key ? row : { key: key, node: linkRow(link) };
        return kept[link.id].node;
      });
      part[1].replaceChildren.apply(part[1], nodes);
      part[0].hidden = nodes.length === 0;
    });
    linkRows = kept;
    updateControls();
    if (!section) {
      return;
    }
    // Moving a row drops its focus; a row that is gone leaves it on the list's heading, or on the form.
    var gone = !active.isConnected || active.closest("[hidden]") !== null;
    if (!gone) {
      active.focus({ preventScroll: true });
    }
    if (gone || document.activeElement !== active) {
      var form = el.linkSave.hidden ? el.linkNaming.querySelector("input") : el.linkSave;
      (section.hidden && form ? form : section.querySelector("h2")).focus({ preventScroll: true });
    }
  }

  async function loadLinks() {
    if (!BW.canSave) {
      return;
    }
    if (linksBusy) {
      linksAgain = true;
      return;
    }
    linksSeq += 1;
    var seq = linksSeq;
    var res = null;
    try {
      res = await request("GET", "/api/links");
    } catch (err) { /* no answer: shown below */ }
    if (seq !== linksSeq) {
      return;
    }
    if (res && res.status === 401) {
      BW.unauthorized();
      return;
    }
    var ok = res !== null && res.status === 200 && res.data !== null;
    if (ok) {
      setLinks(res.data);
    }
    BW.setError(el.linksError, null, ok ? "" : "Couldn't load your links. Reload the page to try again.");
  }

  // Sends one change; the answer is both lists as they are now. Resolves to true, false after a refusal shown in
  // `error`, or null when nothing was sent or the session ended.
  async function changeLinks(method, path, body, button, error, done) {
    if (linksBusy) {
      return null;
    }
    linksBusy = true;
    linksSeq += 1;
    var gen = generation;
    var message = "";
    var gone = false;
    BW.setError(error, null, "");
    BW.setError(el.linksError, null, "");
    el.linksResult.textContent = "";
    setBusy(button, true);
    try {
      var res = await request(method, path, body);
      if (gen !== generation) {
        return null;
      }
      if (res.status === 401) {
        BW.unauthorized();
        return null;
      }
      if (res.status === 200 && res.data) {
        setLinks(res.data);
        el.linksResult.textContent = done;
        return true;
      }
      message = BW.errorMessage(res, "Couldn't change your links. Try again.");
      gone = res.status === 404;
    } catch (err) {
      message = MSG_NETWORK;
    } finally {
      if (gen === generation) {
        linksBusy = false;
        if (linksAgain) {
          linksAgain = false;
          loadLinks();
        }
      }
      setBusy(button, false);
    }
    if (gen !== generation) {
      return null;
    }
    if (gone) {
      await loadLinks(); // changed on another device, so the row may be about to go
    }
    if (gen === generation) {
      BW.setError(error.isConnected ? error : el.linksError, null, message);
    }
    return false;
  }

  // Saves or renames, then shows the person where the link is now.
  async function nameLink(method, path, body, url, button, error) {
    var ok = await changeLinks(method, path, body, button, error, "Saved " + body.name + ".");
    var link = ok ? links.saved.filter(function (l) { return l.url === url; })[0] : null;
    if (link) {
      linkRows[link.id].node.querySelector('[data-action="name"]').focus();
    }
    return ok;
  }

  function resetLinks() {
    linksSeq += 1;
    linksBusy = false;
    linksAgain = false;
    clearChildren(el.linkNaming);
    el.linkNaming.hidden = true;
    el.linksResult.textContent = "";
    BW.setError(el.linksError, null, "");
    BW.setError(el.recentError, null, "");
    setLinks({ saved: [], recent: [] });
  }

  // ---- sign in and boot ----

  async function onLogin(event) {
    event.preventDefault();
    BW.setError(el.loginError, el.password, "");
    el.loginSubmit.disabled = true;
    setBusy(el.loginSubmit, true);
    var signedIn = false;
    var message = "Couldn't sign in. Try again.";
    try {
      var res = await request("POST", "/api/login", { password: el.password.value });
      if (res.status === 204) {
        signedIn = true;
      } else if (res.status === 401) {
        message = "Wrong password.";
      } else if (res.status === 429) {
        message = tooManyMessage(res.headers.get("Retry-After"));
      }
    } catch (err) {
      message = "Couldn't sign in. Try again.";
    } finally {
      el.loginSubmit.disabled = false;
      setBusy(el.loginSubmit, false);
    }
    if (signedIn) {
      el.password.value = "";
      await boot();
    } else {
      BW.setError(el.loginError, el.password, message);
    }
  }

  async function boot() {
    try {
      var res = await request("GET", "/api/session");
      if (res.status !== 200 || !res.data) {
        throw new Error("session");
      }
      BW.app = res.data.app === true;
      el.boot.hidden = true;
      if (res.data.authenticated === true) {
        generation += 1;
        csrf = res.data.csrfToken;
        BW.canSave = res.data.canSave === true;
        BW.allowNoTvs = res.data.allowNoTvs === true;
        BW.setTvs(res.data.tvs || []);
        showApp();
        route(false);
        if (document.visibilityState === "visible") {
          startPolling();
        }
        emit("bw:signedin");
      } else {
        showLogin("");
      }
    } catch (err) {
      el.boot.hidden = true;
      showLogin(MSG_NETWORK);
    }
  }

  // ---- wiring ----

  el.watchTitle.setAttribute("tabindex", "-1");
  el.settingsTitle.setAttribute("tabindex", "-1");
  el.statusTitle.setAttribute("tabindex", "-1");
  el.loginForm.addEventListener("submit", onLogin);
  el.move.addEventListener("click", function () {
    BW.openPicker("move", el.move);
  });
  el.stop.addEventListener("click", onStop);
  el.linkForm.addEventListener("submit", onLinkSubmit);
  el.linkSave.addEventListener("click", function () {
    if (checkUrl() === null) {
      el.url.focus();
      return;
    }
    askName(el.linkNaming, el.linkSave, el.linkSave, "new", "the new link", "", function (name, button, error) {
      var url = checkUrl();
      if (url === null) {
        el.url.focus();
        return false;
      }
      return nameLink("POST", "/api/links", { name: name, url: url }, url, button, error);
    });
  });
  el.recentClear.addEventListener("click", function () {
    changeLinks("DELETE", "/api/links/recent", undefined, el.recentClear, el.recentError, "Cleared the recent links.");
  });
  // Blur only ever shows the error, so a click on Cast is not moved by a line disappearing.
  el.url.addEventListener("blur", function () {
    var value = el.url.value.trim();
    if (value !== "" && !isHttpUrl(value)) {
      BW.setError(el.urlError, el.url, "Enter a full http or https link.");
    }
  });
  el.url.addEventListener("input", function () {
    if (!el.urlError.hidden && isHttpUrl(el.url.value.trim())) {
      BW.setError(el.urlError, el.url, "");
    }
  });
  // On Watch already, the header link has nowhere to go: keep the tab and add no history entry.
  el.navWatch.addEventListener("click", function (e) {
    if (!el.watchView.hidden && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey) {
      e.preventDefault();
    }
  });
  window.addEventListener("resize", function () {
    if (shownTab) {
      revealTab(shownTab.link);
    }
  });
  // The browser leaves a half-visible tab as it is when it gets the focus. Keyboard focus only: moving
  // the row under a pressed pointer would lose the click.
  el.watchTabs.addEventListener("focusin", function (e) {
    if (e.target.matches(":focus-visible")) {
      revealTab(e.target);
    }
  });
  window.addEventListener("hashchange", function () {
    if (appShown) {
      route(true);
    }
  });
  document.addEventListener("visibilitychange", function () {
    if (!appShown) {
      return;
    }
    if (document.visibilityState === "visible") {
      startPolling();
      if (!el.watchView.hidden && shownTab === tabs[0]) {
        loadLinks(); // another device may have changed them
      }
    } else {
      stopPolling();
    }
  });

  // Deferred scripts all run before DOMContentLoaded, so every source is registered before the page signs in.
  if (document.readyState !== "complete") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
