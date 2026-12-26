(function () {
  "use strict";

  // Settings view: TV list, add-TV search, the PIN panel shared by Apple TV and Roku, remove confirmation,
  // password, sign out. Each kind's own panel is set up by static/devices/<kind>.js (see DEVICES.md).
  // All state is in memory; bw:signedout resets it (seq makes late responses no-ops).

  var NETWORK = "Couldn't reach Beamos. Check your connection.";
  var IPV4 = /^\d{1,3}(\.\d{1,3}){3}$/;
  // For a TV from the search, whose address the person never saw.
  var FOUND_SILENT = "The TV didn't answer. Check that it is on, then search again.";
  var FOUND_BAD = "Beamos can't use this TV's address. Search again.";

  function $(id) {
    return document.getElementById(id);
  }

  var els = {
    readonly: $("settings-readonly"),
    list: $("tv-list"),
    result: $("tv-result"),
    addStart: $("add-start"),
    addTv: $("add-tv"),
    findPanel: $("find-panel"),
    findTitle: $("find-title"),
    findMain: $("find-main"),
    findSpinner: $("find-spinner"),
    findStatus: $("find-status"),
    findList: $("find-list"),
    findError: $("find-error"),
    findTips: $("find-tips"),
    findNetworkList: $("find-network-list"),
    findNetworkOpen: $("find-network-open"),
    findFirst: $("find-first"),
    findNetworkForm: $("find-network-form"),
    findNetwork: $("find-network"),
    findNetworkError: $("find-network-error"),
    findNetworkSubmit: $("find-network-submit"),
    findNetworkCancel: $("find-network-cancel"),
    findAgain: $("find-again"),
    findManual: $("find-manual"),
    findCancel: $("find-cancel"),
    kindPanel: $("kind-panel"),
    kindCancel: $("kind-cancel"),
    panel: $("pair-panel"),
    step1: $("pair-step1"),
    step1Title: $("pair-step1-title"),
    step1Count: $("pair-step1-count"),
    name: $("pair-name"),
    nameError: $("pair-name-error"),
    host: $("pair-host"),
    hostHelp: $("pair-host-help"),
    hostError: $("pair-host-error"),
    showPin: $("pair-show-pin"),
    showPinText: $("pair-show-pin-text"),
    cancel1: $("pair-cancel1"),
    error1: $("pair-error1"),
    step2: $("pair-step2"),
    step2Title: $("pair-step2-title"),
    step2Count: $("pair-step2-count"),
    accepted: $("pair-accepted"),
    pinLabel: $("pair-pin-label"),
    codeHelp: $("pair-code-help"),
    pin: $("pair-pin"),
    pinError: $("pair-pin-error"),
    expiry: $("pair-expiry"),
    bar: $("pair-expiry-bar"),
    submit: $("pair-submit"),
    cancel2: $("pair-cancel2"),
    error2: $("pair-error2"),
    pwForm: $("password-form"),
    pwCurrent: $("pw-current"),
    pwCurrentError: $("pw-current-error"),
    pwNew: $("pw-new"),
    pwNewError: $("pw-new-error"),
    pwRepeat: $("pw-repeat"),
    pwRepeatError: $("pw-repeat-error"),
    pwSubmit: $("pw-submit"),
    pwError: $("pw-error"),
    pwResult: $("pw-result"),
    signOut: $("sign-out"),
    clForm: $("clients-form"),
    clReadonly: $("clients-readonly"),
    clLoadError: $("clients-load-error"),
    clAny: $("clients-any"),
    clListed: $("clients-listed"),
    clDetail: $("clients-detail"),
    clTvs: $("clients-tvs"),
    clList: $("clients-list"),
    clListError: $("clients-list-error"),
    clSubmit: $("clients-submit"),
    clError: $("clients-error"),
    clResult: $("clients-result"),
    clWarning: $("clients-warning"),
    bufOff: $("buffer-off"),
    bufLoadError: $("buffer-load-error"),
    bufForm: $("buffer-form"),
    bufSize: $("buffer-size"),
    bufAbout: $("buffer-about"),
    bufError: $("buffer-error"),
    bufSubmit: $("buffer-submit"),
    bufResult: $("buffer-result"),
    bufWarning: $("buffer-warning"),
    updates: $("updates"),
    upInstalled: $("updates-installed"),
    upStatus: $("updates-status"),
    upProgress: $("updates-progress"),
    upNotes: $("updates-notes"),
    upError: $("updates-error"),
    upAuto: $("updates-auto"),
    upInstall: $("updates-install"),
    upCancel: $("updates-cancel"),
    upCheck: $("updates-check")
  };

  var seq = 0;
  var tvs = [];
  var pairing = null; // {id, tvName, tvId, deadline (ms), repair, expired, protocol, pins, code, second}
  var pinOptions = null; // the options of the kind the shared PIN panel is adding
  var pinKinds = []; // every kind's PIN options, so openPin shows only the chosen kind's note
  var panels = []; // {kind, panel} for each registered device, in its order
  var adding = false; // a panel is adding a TV: a row's pairing would hide it
  var confirmId = null;
  var rowErrors = {};
  var freshId = null;
  var freshTimer = null;
  var timer = null;
  var find = null; // last view from GET /api/discovery
  var findRun = 0; // bumped whenever the find panel opens or closes; a late answer for an older run is ignored
  var findTimer = null;
  var foundTv = null; // the search result the open panel is for; null when it was opened by hand
  var SVG_NS = "http://www.w3.org/2000/svg";

  function kindIcon(tv) {
    var svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", "tv-kind-icon");
    svg.setAttribute("viewBox", "0 0 20 20");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    var use = document.createElementNS(SVG_NS, "use");
    use.setAttribute("href", "#i-" + BW.kindIcon(tv));
    svg.appendChild(use);
    return svg;
  }

  // invalid_tv carries one generic message, so say which field is wrong from what the page knows.
  function explainInvalidTv(host, name, fallback) {
    var lower = name.toLowerCase();
    for (var i = 0; i < tvs.length; i++) {
      if (tvs[i].host === host) {
        return { field: "host", text: host + " is already saved as " + tvs[i].name + ".", found: "This TV is already saved as " + tvs[i].name + "." };
      }
      if (name && tvs[i].name.toLowerCase() === lower) return { field: "name", text: "Another TV is already called " + tvs[i].name + ". Choose another name." };
    }
    if (/^(0|127|169\.254|22[4-9]|23\d|255)\./.test(host)) {
      return { field: "host", text: host + " can't be a TV on your network. Check the address.", found: FOUND_BAD };
    }
    return { field: "host", text: fallback, found: "Beamos couldn't add this TV. Check its name, or search again." };
  }

  // A TV from the search has no address field to show, so its errors go under the buttons, in words of their own.
  function hostError(form, text, foundText) {
    if (foundTv) {
      BW.setError(form.error, null, foundText);
      form.submit.focus();
      return;
    }
    BW.setError(form.hostError, form.host, text);
    form.host.focus();
  }

  function publishTvs() {
    BW.setTvs(tvs.map(function (t) { return { id: t.id, name: t.name, kind: t.kind }; }));
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function setBusy(button, on) {
    if (!button) return;
    button.disabled = on;
    button.setAttribute("aria-busy", on ? "true" : "false");
    var spinner = button.querySelector(".spinner");
    if (spinner) spinner.hidden = !on;
  }

  function setResult(text) {
    els.result.textContent = text;
  }

  function header(res, name) {
    var h = res.headers;
    if (!h) return null;
    if (typeof h.get === "function") return h.get(name);
    return h[name] || h[name.toLowerCase()] || null;
  }

  // 401 means the session is gone, except bad_password (a wrong current password), which the caller shows.
  function send(method, path, body) {
    return BW.request(method, path, body).then(function (res) {
      if (res.status === 401 && BW.errorCode(res) !== "bad_password") {
        BW.unauthorized();
        return null;
      }
      return res;
    });
  }

  function findTv(id) {
    for (var i = 0; i < tvs.length; i++) {
      if (tvs[i].id === id) return tvs[i];
    }
    return null;
  }

  function rowFor(id) {
    var items = els.list.children;
    for (var i = 0; i < items.length; i++) {
      if (items[i].getAttribute("data-id") === id) return items[i];
    }
    return null;
  }

  function rowControl(id, action) {
    var row = rowFor(id);
    return row ? row.querySelector('[data-action="' + action + '"]') : null;
  }

  // The panel of that kind, or the first kind's for an unknown kind.
  function panelFor(kind) {
    for (var i = 0; i < panels.length; i++) {
      if (panels[i].kind === kind) return panels[i].panel;
    }
    return panels[0].panel;
  }

  function panelOpen() {
    return !els.findPanel.hidden || panels.some(function (p) { return !p.panel.el.hidden; });
  }

  // Shows one panel and hides the others. The shown panel is never hidden first: it may hold the focus.
  function showOnly(shown) {
    stopFind();
    panels.forEach(function (p) {
      if (p.panel.el !== shown) p.panel.el.hidden = true;
    });
    els.kindPanel.hidden = true;
    els.addStart.hidden = true;
    shown.hidden = false;
  }

  // The shared PIN panel for one kind (Apple TV or Roku): its title and texts come from options.
  function pinPanel(options) {
    pinKinds.push(options);
    return {
      el: els.panel,
      open: function (found) { openPin(options, found); },
      resume: function () {
        pairing.pins = options.pins;
        pairing.code = options.code;
        goStep2();
      },
      clear: function () {
        els.name.value = "";
        els.host.value = "";
      },
      reset: function () {
        els.panel.hidden = true;
        els.step1.hidden = false;
        els.step2.hidden = true;
        els.cancel2.textContent = "Cancel";
        els.pin.value = "";
        els.name.value = "";
        els.host.value = "";
        [els.nameError, els.hostError, els.error1, els.pinError, els.error2].forEach(function (node) {
          BW.setError(node, null, "");
        });
        setBusy(els.showPin, false);
        setBusy(els.submit, false);
      }
    };
  }

  function focusListEntry() {
    if (!els.addStart.hidden) {
      els.addTv.focus();
      return;
    }
    var first = els.list.querySelector("button");
    if (first) first.focus();
  }

  function actionButton(label, classes, action, handler, aria) {
    var b = el("button", "btn " + classes, label);
    b.type = "button";
    b.setAttribute("data-action", action);
    if (aria) b.setAttribute("aria-label", aria);
    b.addEventListener("click", handler);
    return b;
  }

  function buildRow(tv, index) {
    var li = el("li", "tv-item");
    li.setAttribute("data-id", tv.id);
    if (tv.id === freshId) li.classList.add("is-new");

    var main = el("div", "tv-main");
    main.appendChild(el("span", "tv-name", tv.name));
    // The kind is an icon plus words, never colour alone.
    var kind = BW.kindLabel(tv);
    var host = el("span", "tv-host", tv.host ? kind + " \u00b7 " + tv.host : kind);
    host.insertBefore(kindIcon(tv), host.firstChild);
    main.appendChild(host);
    var beingPaired = pairing && pairing.tvId === tv.id; // its pairing is under way in the panel
    if (tv.needsPairing && !beingPaired) main.appendChild(el("p", "tv-needs-pairing", "Needs pairing again before it can play. Choose Pair again."));
    li.appendChild(main);

    var confirming = confirmId === tv.id;
    var pairs = !!panelFor(tv.kind).resume; // a kind without resume (Chromecast) is added, not paired
    var actions = el("div", "tv-actions");
    actions.hidden = confirming;
    if (BW.canSave) {
      if (pairs) {
        var again = actionButton("Pair again", tv.needsPairing ? "btn-primary btn-small" : "btn-secondary btn-small", "again",
          function () { pairAgain(tv.id); }, "Pair " + tv.name + " again");
        again.disabled = adding || beingPaired; // the pairing panel would hide an add still in flight
        actions.appendChild(again);
      }
      if (tvs.length > 1 || BW.allowNoTvs) {
        actions.appendChild(actionButton("Remove", "btn-secondary btn-small btn-danger-text", "remove",
          function () { openConfirm(tv.id); }, "Remove " + tv.name));
      } else {
        actions.appendChild(el("p", "help", "The only TV can't be removed."));
      }
    }
    li.appendChild(actions);

    var confirm = el("div", "tv-confirm");
    confirm.hidden = !confirming;
    confirm.appendChild(el("p", null, "Remove " + tv.name + "? You will need to " +
      (pairs ? "pair" : "add") + " it again to cast to it."));
    var buttons = el("div", "button-row");
    buttons.appendChild(actionButton("Remove", "btn-danger btn-small", "confirm-remove",
      function () { removeTv(tv.id); }));
    buttons.appendChild(actionButton("Keep", "btn-quiet btn-small", "keep",
      function () { closeConfirm(tv.id); }));
    confirm.appendChild(buttons);
    li.appendChild(confirm);

    var errId = "tv-error-" + index;
    var err = el("p", "field-error tv-error");
    err.id = errId;
    BW.setError(err, null, rowErrors[tv.id] || "");
    li.appendChild(err);
    // Tie the error to Remove so screen readers announce it when that button gets focus.
    var remove = actions.querySelector('[data-action="remove"]');
    if (remove && rowErrors[tv.id]) remove.setAttribute("aria-describedby", errId);
    return li;
  }

  function renderList() {
    while (els.list.firstChild) els.list.removeChild(els.list.firstChild);
    BW.byName(tvs).forEach(function (tv, i) {
      els.list.appendChild(buildRow(tv, i));
    });
    renderClientTvs();
  }

  function highlight(id) {
    freshId = id;
    renderList();
    clearTimeout(freshTimer);
    freshTimer = setTimeout(function () {
      freshId = null;
      var row = id ? rowFor(id) : null;
      if (row) row.classList.remove("is-new");
    }, 1500);
  }

  function applyAccess() {
    var can = BW.canSave;
    els.readonly.hidden = can;
    els.pwForm.hidden = !can;
    var pwSection = document.getElementById("password-form").closest("section");
    if (pwSection) pwSection.hidden = !can || BW.app;
    els.signOut.closest("section").hidden = BW.app;
    if (can) {
      els.addStart.hidden = panelOpen() || !els.kindPanel.hidden;
    } else {
      stopTimer();
      stopFind();
      pairing = null;
      panels.forEach(function (p) { p.panel.el.hidden = true; });
      els.kindPanel.hidden = true;
      els.addStart.hidden = true;
    }
    renderList();
  }

  function loadTvs() {
    var my = seq;
    send("GET", "/api/tvs").then(function (res) {
      if (!res || my !== seq) return;
      if (res.status === 200 && res.data && Array.isArray(res.data.tvs)) {
        tvs = res.data.tvs;
        renderList();
        return;
      }
      setResult("Couldn't load the TV list.");
    }).catch(function () {
      if (my === seq) setResult("Couldn't load the TV list.");
    });
  }

  function onEnter() {
    applyAccess();
    loadTvs();
    loadClients();
    loadBuffer();
    pollUpdate();
  }

  // Remove flow

  function openConfirm(id) {
    confirmId = id;
    delete rowErrors[id];
    renderList();
    var keep = rowControl(id, "keep");
    if (keep) keep.focus();
  }

  function closeConfirm(id) {
    confirmId = null;
    renderList();
    var remove = rowControl(id, "remove");
    if (remove) remove.focus();
  }

  // The failed row is rebuilt by renderList, so the focused button is gone; move focus back.
  function focusAfterRemoveFailure(id) {
    var remove = rowControl(id, "remove");
    if (remove) {
      remove.focus();
      return;
    }
    if (!els.addStart.hidden) {
      els.addTv.focus();
      return;
    }
    var first = els.list.querySelector("button");
    if (first) first.focus();
  }

  function removeTv(id) {
    var tv = findTv(id);
    if (!tv) return;
    var my = seq;
    setBusy(rowControl(id, "confirm-remove"), true);
    send("DELETE", "/api/tvs/" + encodeURIComponent(id)).then(function (res) {
      if (!res || my !== seq) return;
      confirmId = null;
      if (res.status === 200 && res.data && Array.isArray(res.data.tvs)) {
        tvs = res.data.tvs;
        publishTvs();
        delete rowErrors[id];
        renderList();
        setResult("Removed " + tv.name + ".");
        focusListEntry();
        return;
      }
      rowErrors[id] = BW.errorMessage(res, "Couldn't remove " + tv.name + ".");
      renderList();
      focusAfterRemoveFailure(id);
    }).catch(function () {
      if (my !== seq) return;
      confirmId = null;
      rowErrors[id] = NETWORK;
      renderList();
      focusAfterRemoveFailure(id);
    });
  }

  // Pairing panel

  function stopTimer() {
    if (timer) {
      clearInterval(timer);
      timer = null;
    }
  }

  // A Fire TV (wait) has no PIN to expire: at zero it says so and keeps waiting for the server's answer.
  function tick(expiry, wait) {
    if (!pairing) {
      stopTimer();
      return;
    }
    var remaining = Math.ceil((pairing.deadline - Date.now()) / 1000);
    if (remaining <= 0 && !wait) {
      expire();
      return;
    }
    remaining = Math.max(0, remaining);
    var m = Math.floor(remaining / 60);
    var s = remaining % 60;
    var clock = m + ":" + (s < 10 ? "0" : "") + s;
    expiry.textContent = wait ? "Waiting for the TV. " + clock + " left" : "Expires in " + clock;
  }

  function startCountdown(expiry, bar, wait) {
    stopTimer();
    var remaining = Math.max(1, Math.ceil((pairing.deadline - Date.now()) / 1000));
    bar.style.setProperty("--expiry-duration", remaining + "s");
    bar.classList.remove("is-running");
    void bar.offsetWidth; // restart the CSS animation
    bar.classList.add("is-running");
    tick(expiry, wait);
    timer = setInterval(function () { tick(expiry, wait); }, 1000);
  }

  function expire() {
    if (!pairing) return;
    pairing.expired = true;
    stopTimer();
    els.expiry.textContent = pairing.code ? "This took too long." : "The PIN expired.";
    els.submit.disabled = true;
    els.cancel2.textContent = "Start again";
  }

  function goStep2() {
    showOnly(els.panel);
    els.step1.hidden = true;
    els.step2.hidden = false;
    var airplay = pairing.protocol === "airplay";
    var first = pairing.pins === 2 && !airplay;
    var code = !!pairing.code;
    els.pin.classList.toggle("is-code", code);
    els.pin.maxLength = code ? 20 : 4;
    els.pin.inputMode = code ? "text" : "numeric";
    els.codeHelp.hidden = !code;
    els.accepted.hidden = !pairing.second;
    els.step2Count.hidden = pairing.second || first ? false : pairing.repair || airplay;
    if (first) {
      els.step2Title.textContent = "Enter the first PIN";
      els.step2Count.textContent = "PIN 1 of 2";
      els.pinLabel.textContent = "Enter the 4-digit PIN shown on " + pairing.tvName + ". A second one follows.";
    } else if (pairing.second) {
      els.step2Title.textContent = "Enter the second PIN";
      els.step2Count.textContent = "PIN 2 of 2";
      els.pinLabel.textContent = pairing.tvName + " now shows another PIN, for AirPlay. Enter it to finish.";
    } else if (code) {
      els.step2Title.textContent = "Enter the code";
      els.step2Count.textContent = "Step 2 of 2";
      els.pinLabel.textContent = "Enter the code shown on " + pairing.tvName + ".";
    } else {
      els.step2Title.textContent = airplay ? "Enter the AirPlay PIN" : "Enter the PIN";
      els.step2Count.textContent = "Step 2 of 2";
      els.pinLabel.textContent = "Enter the 4-digit " + (airplay ? "AirPlay " : "") + "PIN shown on " + pairing.tvName + ".";
    }
    els.pin.value = "";
    BW.setError(els.pinError, els.pin, "");
    BW.setError(els.error1, null, "");
    BW.setError(els.error2, null, "");
    els.submit.disabled = false;
    els.cancel2.textContent = "Cancel";
    els.pin.focus();
    startCountdown(els.expiry, els.bar, false);
  }

  function closePanel() {
    stopTimer();
    pairing = null;
    renderList();
    els.panel.hidden = true;
    els.addStart.hidden = false;
    els.addTv.focus();
  }

  function backToStep1(message) {
    stopTimer();
    pairing = null;
    renderList();
    els.step2.hidden = true;
    els.step1.hidden = false;
    BW.setError(els.error1, null, message || "");
    els.name.focus();
  }

  function onPaired(p, list) {
    stopTimer();
    pairing = null;
    tvs = list;
    publishTvs();
    var fresh = p.tvId || null;
    if (!p.repair) {
      tvs.forEach(function (t) {
        if (t.name === p.tvName) fresh = t.id;
      });
    }
    var row = null;
    tvs.forEach(function (t) {
      if (p.tvId ? t.id === p.tvId : t.name === p.tvName) row = t;
    });
    if (p.tvId) delete rowErrors[p.tvId];
    els.name.value = "";
    els.host.value = "";
    els.pin.value = "";
    els.panel.hidden = true;
    els.addStart.hidden = false;
    setBusy(els.submit, false);
    highlight(fresh);
    setResult(row && row.needsPairing
      ? "Paired " + p.tvName + " for control, but AirPlay pairing didn't start. Choose Pair again on " + p.tvName + "."
      : p.switched ? p.tvName + " now uses the Beamos app. You can turn off ADB Debugging on the TV."
      : "Paired " + p.tvName + ".");
    els.addTv.focus();
  }

  // kind: the kind a saved TV switches to; without it the TV is paired again as it is.
  function pairAgain(id, kind) {
    var tv = findTv(id);
    if (!tv) return;
    var my = seq;
    delete rowErrors[id];
    var btn = rowControl(id, "again");
    setBusy(btn, true);
    send("POST", "/api/pairing", kind ? { id: id, kind: kind } : { id: id }).then(function (res) {
      if (!res || my !== seq) return;
      setBusy(btn, false);
      if (res.status === 201 && res.data && res.data.pairing) {
        var pr = res.data.pairing;
        pairing = {
          id: pr.id,
          tvName: tv.name,
          tvId: id,
          deadline: Date.now() + pr.expiresIn * 1000,
          repair: true,
          switched: !!kind,
          expired: false,
          protocol: pr.protocol || "companion",
          host: tv.host
        };
        renderList();
        panelFor(kind || tv.kind).resume();
        return;
      }
      rowErrors[id] = BW.errorMessage(res, "Couldn't start pairing with " + tv.name + ".");
      renderList();
    }).catch(function () {
      if (my !== seq) return;
      rowErrors[id] = NETWORK;
      renderList();
    });
  }

  // found is {name, host} from a search result; without it the panel is opened by hand.
  function openPin(options, found) {
    pinOptions = options;
    els.step1Title.textContent = options.title;
    els.step1Count.hidden = options.pins === 2; // its PINs are counted instead
    els.hostHelp.textContent = options.hostHelp;
    els.showPinText.textContent = options.code ? "Continue" : "Show PIN on TV";
    pinKinds.forEach(function (o) {
      if (o.note) o.note.hidden = o !== options;
    });
    fillFields(found, els.name, els.host);
    BW.setError(els.nameError, els.name, "");
    BW.setError(els.hostError, els.host, "");
    BW.setError(els.error1, null, "");
    els.kindPanel.hidden = true;
    els.panel.hidden = false;
    els.step1.hidden = false;
    els.step2.hidden = true;
    if (found) els.showPin.focus();
    else els.name.focus();
  }

  els.cancel1.addEventListener("click", closePanel);

  // Adding a TV starts with a search; a kind's own panel opens from a result or from the kind list.
  els.addTv.addEventListener("click", openFind);

  function openManual() {
    stopFind();
    setResult("");
    els.addStart.hidden = true;
    els.kindPanel.hidden = false;
    els.kindPanel.querySelector(".kind-option").focus(); // the first kind is Apple TV
  }

  els.findManual.addEventListener("click", openManual);

  // Add TV searches the networks first. The search itself runs on the server; this page polls it.

  // Fields filled from a search result are cleared when a panel is opened by hand. The address of a result is
  // sent but not shown: the person chose a TV, not an address.
  function fillFields(found, nameField, hostField) {
    var was = foundTv;
    foundTv = found || null;
    hostField.closest(".field").hidden = !!found;
    if (found) {
      nameField.value = found.name;
      hostField.value = found.host;
      return;
    }
    if (!was) return;
    panels.forEach(function (p) { p.panel.clear(); });
  }

  function stopFind() {
    findRun++;
    clearTimeout(findTimer);
    els.findPanel.hidden = true;
  }

  function clearFind() {
    find = null;
    while (els.findList.firstChild) els.findList.removeChild(els.findList.firstChild);
    while (els.findNetworkList.firstChild) els.findNetworkList.removeChild(els.findNetworkList.firstChild);
    els.findStatus.textContent = "";
    els.findSpinner.hidden = true;
    BW.setError(els.findError, null, "");
    BW.setError(els.findNetworkError, els.findNetwork, "");
    setBusy(els.findNetworkSubmit, false);
    els.findNetworkForm.hidden = true;
    els.findNetworkOpen.hidden = false;
    els.findMain.hidden = false;
    els.findFirst.hidden = true;
    els.findAgain.hidden = false;
  }

  function openFind() {
    stopFind();
    clearFind();
    setResult("");
    els.addStart.hidden = true;
    els.findPanel.hidden = false;
    els.findTitle.focus();
    checkFind(findRun);
  }

  function closeFind() {
    stopFind();
    els.addStart.hidden = false;
    els.addTv.focus();
  }

  els.findCancel.addEventListener("click", closeFind);
  els.findPanel.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    e.preventDefault();
    closeFind();
  });

  // Reads the search. A search that is idle is started; one that is running is polled once a second.
  function checkFind(my) {
    send("GET", "/api/discovery").then(function (res) {
      if (!res || my !== findRun) return;
      if (res.status === 200 && res.data) {
        BW.setError(els.findError, null, "");
        onFindView(res.data, my);
        return;
      }
      findFailed(my);
    }).catch(function () {
      if (my === findRun) findFailed(my);
    });
  }

  function findFailed(my) {
    BW.setError(els.findError, null, NETWORK);
    findTimer = setTimeout(function () { checkFind(my); }, 2000);
  }

  function onFindView(view, my) {
    clearTimeout(findTimer);
    var was = find ? find.state : "";
    find = view;
    if (!view.networks.length) {
      showFirstTime();
      return;
    }
    if (view.state === "idle") {
      startSearch();
      return;
    }
    showFind(view);
    if (was === "searching" && view.state === "done") loadTvs();
    if (view.state === "searching") findTimer = setTimeout(function () { checkFind(my); }, 1000);
  }

  function startSearch() {
    var my = findRun;
    BW.setError(els.findError, null, "");
    send("POST", "/api/discovery", {}).then(function (res) {
      if (!res || my !== findRun) return;
      if (res.status === 202 && res.data) {
        onFindView(res.data, my);
        return;
      }
      if (res.status === 400 && BW.errorCode(res) === "no_networks") {
        showFirstTime();
        return;
      }
      if (find) showFind(find);
      BW.setError(els.findError, null, BW.errorMessage(res, "Couldn't start the search. Try again."));
    }).catch(function () {
      if (my !== findRun) return;
      if (find) showFind(find);
      BW.setError(els.findError, null, NETWORK);
    });
  }

  els.findAgain.addEventListener("click", function () {
    els.findTitle.focus();  // the button is disabled once the search starts, so focus would be lost
    startSearch();
  });

  function findText(view) {
    // Only the Mac app says this. It cannot tell a question that is still open from a no.
    if (view.blocked) {
      return "macOS asks whether Beamos may find devices on your local network. Choose Allow, and the search starts by itself. "
        + "No question on the screen? Turn on Beamos in System Settings \u203a Privacy & Security \u203a Local Network.";
    }
    if (view.state === "searching") return "Looking for TVs on your network. This can take 20 seconds.";
    var n = view.tvs.filter(function (t) { return !t.saved && !t.switch; }).length;
    var text = n === 1 ? "Found 1 TV you can add."
      : n > 1 ? "Found " + n + " TVs you can add."
      : view.tvs.length ? "No new TVs found." : "No TVs found.";
    if (view.partial) text += " The search stopped early, so some may be missing.";
    return text;
  }

  function showFind(view) {
    var searching = view.state === "searching";
    els.findMain.hidden = false;
    els.findFirst.hidden = true;
    els.findAgain.hidden = false;
    els.findSpinner.hidden = !searching;
    var text = view.state === "idle" ? "" : findText(view);
    if (els.findStatus.textContent !== text) els.findStatus.textContent = text;
    els.findTips.hidden = view.state !== "done" || !!view.blocked;
    els.findAgain.disabled = searching;
    els.findNetworkOpen.disabled = searching;
    els.findNetworkSubmit.disabled = searching;
    renderFindTvs(view.tvs);
    renderFindNetworks(view.networks, searching);
  }

  function showFirstTime() {
    clearTimeout(findTimer);
    els.findMain.hidden = true;
    els.findFirst.hidden = false;
    els.findNetworkForm.hidden = false;
    els.findNetworkCancel.hidden = true;
    els.findAgain.hidden = true;
    els.findNetworkSubmit.disabled = false;
    els.findNetwork.focus();
  }

  // Rows that are already listed are kept, so focus stays put while results arrive.
  function renderFindTvs(list) {
    var keys = {};
    list.forEach(function (t) { keys[findKey(t)] = true; });
    Array.prototype.slice.call(els.findList.children).forEach(function (li) {
      if (!keys[li.getAttribute("data-key")]) els.findList.removeChild(li);
    });
    list.forEach(function (t) {
      var key = findKey(t);
      var li = findRowFor(key);
      if (!li) {
        li = findRow(t, key);
        els.findList.appendChild(li);
      }
      // The address tells two results apart that look the same. A second one can arrive later.
      var alike = list.filter(function (o) { return o.kind === t.kind && findName(o) === findName(t); }).length > 1;
      var text = t.switch ? "Switch to the Beamos app" : (t.possible ? "Possible " : "") + BW.kindLabel({ kind: t.kind }) + (alike ? " \u00b7 " + t.host : "");
      var line = li.querySelector(".help");
      if (line.textContent !== text) line.textContent = text;
    });
  }

  function findName(t) {
    return t.name || BW.kindLabel({ kind: t.kind });
  }

  function findKey(t) {
    return t.host + "|" + t.kind + "|" + (t.saved || "");
  }

  function findRowFor(key) {
    var items = els.findList.children;
    for (var i = 0; i < items.length; i++) {
      if (items[i].getAttribute("data-key") === key) return items[i];
    }
    return null;
  }

  function findRow(t, key) {
    var li = el("li");
    li.setAttribute("data-key", key);
    var inner = el("span", "kind-option-text");
    inner.appendChild(el("span", "kind-option-name", findName(t)));
    inner.appendChild(el("span", "help"));
    if (t.saved) {
      li.className = "find-saved";
      var saved = el("div", "kind-option is-saved");
      saved.appendChild(kindIcon({ kind: t.kind }));
      saved.appendChild(inner);
      saved.appendChild(el("span", "find-add", "Added"));
      li.appendChild(saved);
      return li;
    }
    var button = el("button", "kind-option find-option");
    button.type = "button";
    button.appendChild(kindIcon({ kind: t.kind }));
    button.appendChild(inner);
    button.appendChild(el("span", "find-add", t.switch ? "Switch" : "Add"));
    button.addEventListener("click", function () { chooseFind(t); });
    li.appendChild(button);
    return li;
  }

  // Choosing a result closes the search and opens that kind's panel with the name and address filled in.
  function chooseFind(t) {
    var found = { name: t.name, host: t.host };
    stopFind();
    if (t.switch) {
      els.addStart.hidden = false;
      els.addTv.focus();
      pairAgain(t.switch, t.kind);
      return;
    }
    panelFor(t.kind).open(found);
  }

  function renderFindNetworks(networks, searching) {
    els.findNetworkList.textContent = "";
    networks.forEach(function (n) {
      var li = el("li");
      li.appendChild(el("span", "", n.network));
      if (n.saved) {
        var remove = el("button", "btn btn-secondary btn-small", "Remove");
        remove.type = "button";
        remove.setAttribute("aria-label", "Remove " + n.network);
        remove.disabled = searching;
        remove.addEventListener("click", function () { removeNetwork(n.network); });
        li.appendChild(remove);
      } else {
        li.appendChild(el("span", "help", "From your saved TVs"));
      }
      els.findNetworkList.appendChild(li);
    });
  }

  // The networks the user saved: PUT replaces the whole list, so the page sends these back.
  function savedNetworks(without) {
    var list = [];
    if (find) {
      find.networks.forEach(function (n) {
        if (n.saved && n.network !== without) list.push(n.network);
      });
    }
    return list;
  }

  els.findNetworkOpen.addEventListener("click", function () {
    BW.setError(els.findNetworkError, els.findNetwork, "");
    els.findNetworkForm.hidden = false;
    els.findNetworkOpen.hidden = true;
    els.findNetworkCancel.hidden = false;
    els.findNetwork.focus();
  });

  els.findNetworkCancel.addEventListener("click", function () {
    els.findNetworkForm.hidden = true;
    els.findNetworkOpen.hidden = false;
    els.findNetworkOpen.focus();
  });

  els.findNetworkForm.addEventListener("submit", function (e) {
    e.preventDefault();
    var typed = els.findNetwork.value.trim();
    var ok = /^\d{1,3}(\.\d{1,3}){3}(\/24)?$/.test(typed);
    BW.setError(els.findNetworkError, els.findNetwork, ok ? "" : "Enter an IPv4 address like 192.168.1.20.");
    if (!ok) return;
    var my = findRun;
    setBusy(els.findNetworkSubmit, true);
    send("PUT", "/api/settings/networks", { networks: savedNetworks("").concat([typed]) }).then(function (res) {
      if (!res || my !== findRun) return;
      setBusy(els.findNetworkSubmit, false);
      if (res.status === 200 && res.data) {
        els.findNetwork.value = "";
        els.findNetworkForm.hidden = true;
        els.findNetworkOpen.hidden = false;
        find = res.data;
        showFind(find);
        startSearch();
        els.findTitle.focus();
        return;
      }
      BW.setError(els.findNetworkError, els.findNetwork, BW.errorMessage(res, "Couldn't save the network. Try again."));
      els.findNetwork.focus();
    }).catch(function () {
      if (my !== findRun) return;
      setBusy(els.findNetworkSubmit, false);
      BW.setError(els.findNetworkError, els.findNetwork, NETWORK);
      els.findNetwork.focus();
    });
  });

  function removeNetwork(network) {
    var my = findRun;
    BW.setError(els.findError, null, "");
    send("PUT", "/api/settings/networks", { networks: savedNetworks(network) }).then(function (res) {
      if (!res || my !== findRun) return;
      if (res.status === 200 && res.data) {
        find = res.data;
        if (!find.networks.length) {
          showFirstTime();
          return;
        }
        showFind(find);
        els.findTitle.focus();
        return;
      }
      BW.setError(els.findError, null, BW.errorMessage(res, "Couldn't remove the network. Try again."));
    }).catch(function () {
      if (my === findRun) BW.setError(els.findError, null, NETWORK);
    });
  }

  function closeKindPanel() {
    els.kindPanel.hidden = true;
    els.addStart.hidden = false;
    els.addTv.focus();
  }

  els.kindCancel.addEventListener("click", closeKindPanel);
  els.kindPanel.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    e.preventDefault();
    closeKindPanel();
  });

  els.step1.addEventListener("submit", function (e) {
    e.preventDefault();
    var name = els.name.value.trim();
    var host = els.host.value.trim();
    var nameOk = name.length >= 1 && name.length <= 40;
    var hostOk = IPV4.test(host);
    var form = { host: els.host, hostError: els.hostError, error: els.error1, submit: els.showPin };
    BW.setError(els.nameError, els.name, nameOk ? "" : "Enter a name of 1 to 40 characters.");
    BW.setError(els.hostError, els.host, hostOk ? "" : "Enter an IPv4 address like 192.168.1.20.");
    BW.setError(els.error1, null, "");
    if (!nameOk) {
      els.name.focus();
      return;
    }
    if (!hostOk) {
      hostError(form, els.hostError.textContent, FOUND_BAD);
      return;
    }
    var my = seq;
    var options = pinOptions;
    setBusy(els.showPin, true);
    send("POST", "/api/pairing", options.body(name, host)).then(function (res) {
      if (!res || my !== seq) return;
      setBusy(els.showPin, false);
      if (res.status === 201 && res.data && res.data.pairing) {
        var pr = res.data.pairing;
        pairing = {
          id: pr.id,
          tvName: name,
          tvId: null,
          deadline: Date.now() + pr.expiresIn * 1000,
          repair: false,
          expired: false,
          protocol: pr.protocol || "companion",
          code: options.code,
          pins: options.pins // not pinOptions: a late answer can arrive after another kind was chosen
        };
        goStep2();
        return;
      }
      var msg = BW.errorMessage(res, "Couldn't start pairing. Try again.");
      if (BW.errorCode(res) === "invalid_tv") {
        var why = explainInvalidTv(host, name, msg);
        if (why.field === "name") {
          BW.setError(els.nameError, els.name, why.text);
          els.name.focus();
        } else {
          hostError(form, why.text, why.found);
        }
        return;
      }
      if ((foundTv ? !options.code : options.unreachable) && BW.errorCode(res) === "tv_unreachable") {
        hostError(form, foundTv ? "" : options.unreachable(host), FOUND_SILENT);
        return;
      }
      BW.setError(els.error1, null, msg);
    }).catch(function () {
      if (my !== seq) return;
      setBusy(els.showPin, false);
      BW.setError(els.error1, null, NETWORK);
    });
  });

  // Re-enable Pair unless the PIN expired or was cancelled while the request was in flight.
  function releaseSubmit() {
    setBusy(els.submit, false);
    if (!pairing || pairing.expired) els.submit.disabled = true;
  }

  els.step2.addEventListener("submit", function (e) {
    e.preventDefault();
    if (!pairing || pairing.expired) return;
    var pin = els.pin.value;
    BW.setError(els.error2, null, "");
    if (pairing.code ? !pin.trim() : !/^\d{4}$/.test(pin)) {
      BW.setError(els.pinError, els.pin, pairing.code ? "Enter the code shown on the TV." : "Enter the 4 digits shown on the TV.");
      els.pin.focus();
      return;
    }
    BW.setError(els.pinError, els.pin, "");
    var p = pairing;
    var my = seq;
    setBusy(els.submit, true);
    send("POST", "/api/pairing/" + encodeURIComponent(p.id) + "/pin", { pin: pin }).then(function (res) {
      if (!res || my !== seq) return;
      if (res.status === 200 && res.data && Array.isArray(res.data.tvs)) {
        if (res.data.pairing) {
          // The TV is saved; the AirPlay step is the next PIN on the same panel.
          var np = res.data.pairing;
          tvs = res.data.tvs;
          publishTvs();
          var tvId = p.tvId;
          if (!tvId) tvs.forEach(function (t) { if (t.name === p.tvName) tvId = t.id; });
          pairing = {
            id: np.id,
            tvName: p.tvName,
            tvId: tvId,
            deadline: Date.now() + np.expiresIn * 1000,
            repair: p.repair,
            expired: false,
            protocol: np.protocol || "airplay",
            second: true
          };
          renderList(); // after pairing is set, so the row being paired drops its Pair again prompt
          setBusy(els.submit, false);
          goStep2();
          return;
        }
        onPaired(p, res.data.tvs);
        return;
      }
      releaseSubmit();
      var code = BW.errorCode(res);
      var msg = BW.errorMessage(res, "Couldn't pair " + p.tvName + ".");
      if (code === "bad_pin" || code === "wrong_code" || code === "code_expired" || code === "too_many_tries") {
        BW.setError(els.pinError, els.pin, msg);
        els.pin.focus();
      } else if (code === "pairing_failed" && p.protocol === "airplay") {
        // The TV is already saved, so the panel closes and the row says what to do.
        rowErrors[p.tvId] = p.tvName + " refused the AirPlay PIN. Choose Pair again to finish.";
        closePanel();
        renderList();
        loadTvs();
      } else if (code === "pairing_failed") {
        var refused = p.tvName + (p.code ? " didn't finish the pairing. Start again." : " refused the PIN. Start again to get a new one.");
        if (p.repair) {
          rowErrors[p.tvId] = refused;
          closePanel();
          renderList();
        } else {
          backToStep1(refused);
        }
      } else if (code === "pairing_not_found") {
        expire();
      } else {
        BW.setError(els.error2, null, msg);
      }
    }).catch(function () {
      if (my !== seq) return;
      releaseSubmit();
      BW.setError(els.error2, null, NETWORK);
    });
  });

  els.cancel2.addEventListener("click", function () {
    var p = pairing;
    stopTimer();
    if (!p) return;
    if (!p.expired) {
      send("DELETE", "/api/pairing/" + encodeURIComponent(p.id)).then(null, function () {});
    }
    if (p.protocol === "airplay") {
      // The TV exists by now, so never go back to the TV name step.
      closePanel();
      loadTvs();
    } else if (p.repair) {
      closePanel();
    } else {
      backToStep1("");
    }
  });

  els.panel.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    e.preventDefault();
    (els.step1.hidden ? els.cancel2 : els.cancel1).click();
  });

  els.list.addEventListener("keydown", function (e) {
    if (e.key !== "Escape" || confirmId === null) return;
    var li = e.target.closest ? e.target.closest(".tv-item") : null;
    if (li && li.getAttribute("data-id") === confirmId) {
      e.preventDefault();
      closeConfirm(confirmId);
    }
  });

  // Who can play streams: off (any home device) or the saved TVs plus a list of addresses and ranges.

  var OCTET = "(25[0-5]|2[0-4]\\d|1\\d\\d|[1-9]?\\d)";
  var CLIENT = new RegExp("^" + OCTET + "(\\." + OCTET + "){3}(/(3[0-2]|[12]?\\d))?$");

  function renderClientTvs() {
    while (els.clTvs.firstChild) els.clTvs.removeChild(els.clTvs.firstChild);
    BW.byName(tvs).forEach(function (tv) {
      var li = el("li", null);
      li.appendChild(el("span", "tv-name", tv.name));
      li.appendChild(el("span", "tv-host", tv.host || ""));
      els.clTvs.appendChild(li);
    });
  }

  function showClientsDetail() {
    els.clDetail.hidden = !els.clListed.checked;
  }

  function showApplied(data, saved) {
    var text = "";
    if (data.applied === false) {
      var lead = saved ? "Saved, but the streaming service didn't answer" : "The streaming service hasn't been told this setting yet";
      text = data.restrict
        ? lead + ", so the list isn't in force. Beamos won't start a cast until it can apply it."
        : lead + ". Beamos tells it before the next cast.";
    }
    els.clWarning.textContent = text;
    els.clWarning.hidden = !text;
  }

  function fillClients(data, saved) {
    els.clAny.checked = !data.restrict;
    els.clListed.checked = !!data.restrict;
    els.clList.value = (data.clients || []).join("\n");
    showClientsDetail();
    showApplied(data, saved);
  }

  function loadClients() {
    var can = BW.canSave;
    els.clReadonly.hidden = can;
    els.clForm.hidden = true;
    BW.setError(els.clLoadError, null, "");
    if (!can) return;
    var my = seq;
    send("GET", "/api/settings/clients").then(function (res) {
      if (!res || my !== seq) return;
      if (res.status === 200 && res.data && typeof res.data.restrict === "boolean") {
        fillClients(res.data);
        els.clForm.hidden = false;
        return;
      }
      BW.setError(els.clLoadError, null, "Couldn't load this setting. Reload the page to try again.");
    }).catch(function () {
      if (my === seq) BW.setError(els.clLoadError, null, NETWORK);
    });
  }

  els.clAny.addEventListener("change", showClientsDetail);
  els.clListed.addEventListener("change", showClientsDetail);

  els.clForm.addEventListener("submit", function (e) {
    e.preventDefault();
    var restrict = els.clListed.checked;
    var clients = els.clList.value.split(/[\s,]+/).filter(function (v) { return v; });
    var bad = clients.filter(function (v) { return !CLIENT.test(v); })[0];
    var msg = "";
    if (bad) {
      msg = "\u201c" + bad + "\u201d isn't an IPv4 address or range. Use a form like 10.20.30.125 or 10.20.30.0/24.";
    } else if (clients.length > 32) {
      msg = "List at most 32 addresses or ranges.";
    }
    BW.setError(els.clListError, els.clList, msg);
    BW.setError(els.clError, null, "");
    els.clResult.textContent = "";
    if (msg) {
      els.clDetail.hidden = false; // the list is kept while off, so a bad line must be visible to fix
      els.clList.focus();
      return;
    }
    var my = seq;
    setBusy(els.clSubmit, true);
    // The list is saved even while off, so turning it back on restores it.
    send("PUT", "/api/settings/clients", { restrict: restrict, clients: clients }).then(function (res) {
      if (!res || my !== seq) return;
      setBusy(els.clSubmit, false);
      if (res.status === 200 && res.data && typeof res.data.restrict === "boolean") {
        fillClients(res.data, true);
        if (res.data.applied !== false) els.clResult.textContent = "Saved.";
        return;
      }
      var text = BW.errorMessage(res, "Couldn't save. Try again.");
      if (BW.errorCode(res) === "invalid_clients") {
        els.clDetail.hidden = false;
        BW.setError(els.clListError, els.clList, text);
        els.clList.focus();
      } else {
        BW.setError(els.clError, null, text);
      }
    }).catch(function () {
      if (my !== seq) return;
      setBusy(els.clSubmit, false);
      BW.setError(els.clError, null, NETWORK);
    });
  });

  // Video buffer: Automatic, or how much memory the relay may use for the video it keeps.

  var ASSUMED_MBIT = 6; // a usual bit rate for 1080p, used while nothing plays
  var ASSUMED_UNLISTED = 24; // 6 segments of 4 s
  var PAUSE_SECONDS = 90; // measured: an Apple TV refuses to pause with a shorter window
  var bufferRelay = null; // the relay's limits and the bit rate of its stream

  function sizeText(mb) {
    return mb >= 1024 && mb % 1024 === 0 ? mb / 1024 + " GB" : mb + " MB";
  }

  function showBufferAbout() {
    var relay = bufferRelay;
    var mb = Number(els.bufSize.value);
    var most = mb ? relay.maxSeconds : relay.automaticSeconds;
    var held = (mb || relay.automatic) * 1024 * 1024 * 8 / (relay.bitsPerSecond || ASSUMED_MBIT * 1e6) - (relay.unlistedSeconds || ASSUMED_UNLISTED);
    var seconds = Math.min(held, most);
    var text = "About " + (seconds < PAUSE_SECONDS ? Math.max(10, Math.round(seconds / 10) * 10) + " seconds" : Math.round(seconds / 60) + " minutes");
    if (relay.bitsPerSecond) text += " at the quality of the current stream";
    else text += " for HD video at " + ASSUMED_MBIT + " Mbit/s, as nothing is playing to measure";
    if (!mb) text += ". Uses up to " + sizeText(relay.automatic);
    else if (held >= most) text += ". Beamos never keeps more than that";
    if (seconds < PAUSE_SECONDS) text += ". An Apple TV can't pause with so little";
    els.bufAbout.textContent = text + ".";
  }

  function fillBuffer(data, saved) {
    var size = data.megabytes;
    if (data.relay) bufferRelay = data.relay;
    var sizes = [];
    for (var mb = bufferRelay.min; mb <= bufferRelay.max; mb *= 2) sizes.push(mb);
    if (size && sizes.indexOf(size) < 0) sizes.push(size);
    els.bufSize.textContent = "";
    els.bufSize.appendChild(new Option("Automatic", ""));
    sizes.sort(function (a, b) { return a - b; }).forEach(function (n) {
      els.bufSize.appendChild(new Option(sizeText(n), String(n)));
    });
    els.bufSize.value = size ? String(size) : "";
    showBufferAbout();
    var warning = "";
    if (!data.applied) {
      if (data.relay && size > data.relay.max) warning = "This server no longer allows " + sizeText(size) + ". Choose another size.";
      else warning = (saved ? "Saved, but the streaming service didn't answer" : "The streaming service hasn't been told this setting yet") + ". Beamos tells it before the next cast.";
    }
    els.bufWarning.textContent = warning;
    els.bufWarning.hidden = !warning;
  }

  function isBuffer(res) {
    return res.status === 200 && !!res.data && typeof res.data.applied === "boolean";
  }

  function loadBuffer() {
    els.bufForm.hidden = true;
    els.bufOff.hidden = BW.canSave;
    els.bufOff.textContent = "This server has no place to save settings, so this can't be changed.";
    els.bufResult.textContent = "";
    BW.setError(els.bufLoadError, null, "");
    BW.setError(els.bufError, els.bufSize, "");
    if (!BW.canSave) return;
    var my = seq;
    send("GET", "/api/settings/buffer").then(function (res) {
      if (!res || my !== seq) return;
      if (!isBuffer(res)) {
        BW.setError(els.bufLoadError, null, "Couldn't load this setting. Reload the page to try again.");
      } else if (!res.data.supported) {
        els.bufOff.textContent = "The streaming service is an older version without this setting. Update it to choose a size.";
        els.bufOff.hidden = false;
      } else if (!res.data.relay) {
        BW.setError(els.bufLoadError, null, "The streaming service didn't answer. Reload the page to try again.");
      } else {
        fillBuffer(res.data);
        els.bufForm.hidden = false;
      }
    }).catch(function () {
      if (my === seq) BW.setError(els.bufLoadError, null, NETWORK);
    });
  }

  els.bufSize.addEventListener("change", function () {
    els.bufResult.textContent = "";
    BW.setError(els.bufError, els.bufSize, "");
    showBufferAbout();
  });

  els.bufForm.addEventListener("submit", function (e) {
    e.preventDefault();
    BW.setError(els.bufError, els.bufSize, "");
    els.bufResult.textContent = "";
    var my = seq;
    setBusy(els.bufSubmit, true);
    send("PUT", "/api/settings/buffer", { megabytes: Number(els.bufSize.value) || null }).then(function (res) {
      if (!res || my !== seq) return;
      setBusy(els.bufSubmit, false);
      if (!isBuffer(res)) {
        BW.setError(els.bufError, els.bufSize, BW.errorMessage(res, "Couldn't save. Try again."));
        return;
      }
      fillBuffer(res.data, true);
      if (res.data.applied) els.bufResult.textContent = "Saved.";
    }).catch(function () {
      if (my !== seq) return;
      setBusy(els.bufSubmit, false);
      BW.setError(els.bufError, null, NETWORK);
    });
  });

  // Password

  els.pwForm.addEventListener("submit", function (e) {
    e.preventDefault();
    var current = els.pwCurrent.value;
    var next = els.pwNew.value;
    var repeat = els.pwRepeat.value;
    var currentOk = current.length > 0;
    var nextOk = next.length >= 12 && next.length <= 1024;
    var repeatOk = repeat === next;
    BW.setError(els.pwCurrentError, els.pwCurrent, currentOk ? "" : "Enter your current password.");
    BW.setError(els.pwNewError, els.pwNew, nextOk ? "" : "Use 12 to 1024 characters.");
    BW.setError(els.pwRepeatError, els.pwRepeat, repeatOk ? "" : "The new passwords don't match.");
    BW.setError(els.pwError, null, "");
    els.pwResult.textContent = "";
    if (!currentOk) {
      els.pwCurrent.focus();
      return;
    }
    if (!nextOk) {
      els.pwNew.focus();
      return;
    }
    if (!repeatOk) {
      els.pwRepeat.focus();
      return;
    }
    var my = seq;
    setBusy(els.pwSubmit, true);
    send("POST", "/api/password", { current: current, new: next }).then(function (res) {
      if (!res || my !== seq) return;
      setBusy(els.pwSubmit, false);
      if (res.status === 204) {
        els.pwCurrent.value = "";
        els.pwNew.value = "";
        els.pwRepeat.value = "";
        els.pwResult.textContent = "Password changed. Other devices were signed out.";
        return;
      }
      var code = BW.errorCode(res);
      if (code === "bad_password") {
        BW.setError(els.pwCurrentError, els.pwCurrent, "Wrong password.");
        els.pwCurrent.focus();
      } else if (code === "rate_limited") {
        var secs = Number(header(res, "Retry-After"));
        var mins = secs > 0 ? Math.ceil(secs / 60) : 1;
        BW.setError(els.pwCurrentError, els.pwCurrent, "Too many attempts. Try again in " + mins + " min.");
      } else if (code === "weak_password") {
        BW.setError(els.pwNewError, els.pwNew, BW.errorMessage(res, "Choose a stronger password."));
      } else {
        BW.setError(els.pwError, null, BW.errorMessage(res, "Couldn't change the password. Try again."));
      }
    }).catch(function () {
      if (my !== seq) return;
      setBusy(els.pwSubmit, false);
      BW.setError(els.pwError, null, NETWORK);
    });
  });

  // Sign out (errors ignored: the local session is dropped either way)

  els.signOut.addEventListener("click", function () {
    function done() {
      BW.unauthorized();
    }
    BW.request("POST", "/api/logout", {}).then(done, done);
  });

  // Reset everything on sign-out

  function reset() {
    seq++;
    clearTimeout(updateTimer);
    els.updates.hidden = true;
    stopTimer();
    stopFind();
    clearFind();
    foundTv = null;
    clearTimeout(freshTimer);
    tvs = [];
    pairing = null;
    confirmId = null;
    rowErrors = {};
    freshId = null;
    while (els.list.firstChild) els.list.removeChild(els.list.firstChild);
    setResult("");
    els.kindPanel.hidden = true;
    els.addStart.hidden = false;
    panels.forEach(function (p) { p.panel.reset(); });
    els.pwCurrent.value = "";
    els.pwNew.value = "";
    els.pwRepeat.value = "";
    els.pwResult.textContent = "";
    els.clForm.hidden = true;
    els.clList.value = "";
    els.clResult.textContent = "";
    els.clWarning.hidden = true;
    setBusy(els.clSubmit, false);
    BW.setError(els.clListError, els.clList, "");
    BW.setError(els.clError, null, "");
    BW.setError(els.clLoadError, null, "");
    els.bufForm.hidden = true;
    els.bufOff.hidden = true;
    els.bufWarning.hidden = true;
    els.bufResult.textContent = "";
    setBusy(els.bufSubmit, false);
    BW.setError(els.bufLoadError, null, "");
    BW.setError(els.bufError, els.bufSize, "");
    [els.findError, els.findNetworkError,
     els.pwCurrentError, els.pwNewError, els.pwRepeatError, els.pwError].forEach(function (node) {
      BW.setError(node, null, "");
    });
    setBusy(els.pwSubmit, false);
  }

  // Updates of the desktop app. The app does the work and sends this text; an install waits for a click in its own dialog.
  var UPDATE_STATUS = {
    off: "This build does not update itself.",
    checking: "Checking\u2026",
    asking: "Beamos asks in its window on your computer whether to install.",
    waiting: "Beamos installs the update when playback stops.",
    downloading: "Downloading\u2026",
    installing: "Installing. Beamos opens again by itself."
  };
  var updateTimer = null;

  // Written only when changed: this runs every second, and a status line is read out when it is written.
  function put(node, property, value) {
    if (node[property] !== value) node[property] = value;
  }

  function showUpdate(data) {
    var idle = data.phase === "idle" || data.phase === "available";
    var checked = data.lastCheck ? "Last checked " + new Date(data.lastCheck * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) + "." : "Not checked yet.";
    var status = data.phase === "available" ? "Beamos " + data.version + " is available."
      : data.phase === "idle" ? (data.lastCheck && !data.error ? "Beamos is up to date." : "") : UPDATE_STATUS[data.phase];
    put(els.upInstalled, "textContent", "Beamos " + data.installed + (data.phase === "off" ? "." : ". " + checked));
    put(els.upStatus, "textContent", status || "");
    put(els.upProgress, "hidden", data.phase !== "downloading");
    put(els.upProgress, "value", data.percent);
    put(els.upNotes, "textContent", data.notes || "");
    put(els.upNotes, "hidden", !data.notes);
    put(els.upError, "textContent", data.error);
    put(els.upError, "hidden", !data.error);
    put(els.upAuto, "checked", data.auto);
    put(els.upAuto.parentNode, "hidden", data.phase === "off");
    put(els.upInstall, "hidden", data.phase !== "available");
    put(els.upCancel, "hidden", data.phase !== "waiting");
    put(els.upCheck, "hidden", data.phase === "off");
    put(els.upCheck, "disabled", !idle);
    put(els.updates, "hidden", false);
  }

  function pollUpdate() {
    clearTimeout(updateTimer);
    if (!BW.app || els.updates.closest("main").hidden) return;
    var my = seq;
    send("GET", "/api/app/update").then(function (res) {
      if (my !== seq || !res) return;
      if (res.status === 200 && res.data.phase) showUpdate(res.data);
      updateTimer = setTimeout(pollUpdate, 1000);
    }, function () {
      if (my === seq) updateTimer = setTimeout(pollUpdate, 1000);
    });
  }

  function askUpdate(method, path, body) {
    send(method, "/api/app/update/" + path, body).then(pollUpdate, function () {
      BW.setError(els.upError, null, NETWORK);
    });
  }

  els.upCheck.addEventListener("click", function () { askUpdate("POST", "check", {}); });
  els.upInstall.addEventListener("click", function () { askUpdate("POST", "install", {}); });
  els.upCancel.addEventListener("click", function () { askUpdate("POST", "cancel", {}); });
  els.upAuto.addEventListener("change", function () { askUpdate("PUT", "auto", { on: els.upAuto.checked }); });

  // The panel helpers each kind's file gets as its ui argument (see static/devices/<kind>.js).
  var ui = {
    $: $,
    NETWORK: NETWORK,
    IPV4: IPV4,
    addStart: els.addStart,
    addTv: els.addTv,
    kindPanel: els.kindPanel,
    send: send,
    setBusy: setBusy,
    setResult: setResult,
    renderList: renderList,
    highlight: highlight,
    publishTvs: publishTvs,
    rowControl: rowControl,
    FOUND_SILENT: FOUND_SILENT,
    FOUND_BAD: FOUND_BAD,
    explainInvalidTv: explainInvalidTv,
    hostError: hostError,
    fillFields: fillFields,
    stopTimer: stopTimer,
    startCountdown: startCountdown,
    stopFind: stopFind,
    showOnly: showOnly,
    panelOpen: panelOpen,
    pinPanel: pinPanel,
    setAdding: function (on) {
      adding = on;
      renderList();
    },
    rowError: function (id, text) {
      if (text) rowErrors[id] = text;
      else delete rowErrors[id];
    }
  };
  Object.defineProperties(ui, {
    tvs: {
      get: function () { return tvs; },
      set: function (list) { tvs = list; }
    },
    pairing: {
      get: function () { return pairing; },
      set: function (p) { pairing = p; }
    },
    seq: {
      get: function () { return seq; }
    },
    found: {
      get: function () { return foundTv; }
    }
  });
  BW.devices.forEach(function (d) {
    panels.push({ kind: d.kind, panel: d.setup(ui) });
  });

  document.addEventListener("bw:signedin", onEnter);
  document.addEventListener("bw:view", function (e) {
    if (e.detail && e.detail.view === "settings") onEnter();
  });
  document.addEventListener("bw:signedout", reset);
})();
