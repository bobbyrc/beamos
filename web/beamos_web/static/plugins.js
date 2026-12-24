(function () {
  "use strict";

  // Plugins view: the installed list, adding a plugin from a GitHub link (check, review, password), removing one,
  // and the GitHub sign-in card for private plugins. Helpers come from app.js (BW). All state is in memory;
  // bw:signedout resets it (seq makes late responses no-ops).

  var NETWORK = "Couldn't reach Beamos. Check your connection.";
  var GH = "https://github.com/";
  var DEVICE_PAGE = "https://github.com/login/device";
  var POLL_MS = 2000;

  function $(id) {
    return document.getElementById(id);
  }

  var els = {
    view: $("plugins-view"),
    title: document.querySelector("#plugins-view .page-title"),
    result: $("plugins-result"),
    off: $("plugins-off"),
    list: $("plugin-list"),
    empty: $("plugins-empty"),
    loading: $("plugins-loading"),
    loadFailed: $("plugins-load-failed"),
    loadError: $("plugins-load-error"),
    retry: $("plugins-retry"),
    add: $("plugin-add"),
    addTitle: $("plugin-add-title"),
    form: $("plugin-form"),
    link: $("plugin-link"),
    linkError: $("plugin-link-error"),
    check: $("plugin-check"),
    progress: $("plugin-progress"),
    formError: $("plugin-form-error"),
    access: $("plugin-access"),
    accessSignIn: $("plugin-access-sign-in"),
    accessRepos: $("plugin-access-repos"),
    review: $("plugin-review"),
    description: $("plugin-description"),
    repo: $("plugin-review-repo"),
    commit: $("plugin-review-commit"),
    replaces: $("plugin-replaces"),
    replacesCommit: $("plugin-replaces-commit"),
    otherRepo: $("plugin-other-repo"),
    password: $("plugin-password"),
    passwordError: $("plugin-password-error"),
    install: $("plugin-install"),
    installProgress: $("plugin-install-progress"),
    cancel: $("plugin-cancel"),
    reviewError: $("plugin-review-error"),
    card: $("github-card"),
    outPanel: $("github-out"),
    signIn: $("github-sign-in"),
    githubError: $("github-error"),
    pendingPanel: $("github-pending"),
    pendingTitle: $("github-pending-title"),
    code: $("github-code"),
    copy: $("github-copy"),
    hint: $("github-hint"),
    open: $("github-open"),
    wait: $("github-wait"),
    githubCancel: $("github-cancel"),
    inPanel: $("github-in"),
    signedInText: $("github-signed-in"),
    repos: $("github-repos"),
    signOut: $("github-sign-out")
  };

  var seq = 0;
  var canInstall = false;
  var github = null; // the list's GitHub summary: {available, signedIn, login, chooseReposUrl}
  var phase = "out"; // the GitHub card: "out", "pending" or "in"
  var plugins = []; // the list as the server last sent it
  var listLoaded = false;
  var review = null; // {info, from}: the check being reviewed; from is the row's name for an update
  var rowErrors = {};
  var rowAccess = {}; // name -> true when the row's failure needs GitHub access
  var rowResults = {}; // name -> "Up to date."
  var confirmName = null; // the row whose remove confirmation is open
  var pollTimer = null;
  var pollFlight = false;
  var copyTimer = null;
  var pendingResult = null;
  var focusAfterList = null; // a row name whose button gets focus once the list is drawn again

  // A reload after an install, update or remove keeps its result in the history entry; show it once.
  if (history.state && typeof history.state.pluginResult === "string") {
    pendingResult = history.state.pluginResult.slice(0, 200);
    history.replaceState(null, "", location.hash || "#/");
  }
  els.title.setAttribute("tabindex", "-1");

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function clearChildren(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function setBusy(button, on) {
    if (!button) return;
    button.disabled = on;
    button.setAttribute("aria-busy", on ? "true" : "false");
    var spinner = button.querySelector(".spinner");
    if (spinner) spinner.hidden = !on;
    // Disabling the focused button drops focus to the body; give it back when the button works again.
    var active = document.activeElement;
    if (!on && (!active || active === document.body) && button.offsetParent !== null) button.focus();
  }

  function busy(button) {
    return !!button && button.getAttribute("aria-busy") === "true";
  }

  function showProgress(text) {
    els.progress.textContent = text;
    els.progress.hidden = !text;
  }

  function setResult(text) {
    els.result.textContent = text;
  }

  // 401 means the session is gone, except bad_password (a wrong password), which the caller shows.
  function send(method, path, body) {
    return BW.request(method, path, body).then(function (res) {
      if (res.status === 401 && BW.errorCode(res) !== "bad_password") {
        BW.unauthorized();
        return null;
      }
      return res;
    });
  }

  function retryMinutes(res) {
    var secs = Number(res.headers && res.headers.get("Retry-After"));
    return secs > 0 ? Math.ceil(secs / 60) : 1;
  }

  function isGh(url) {
    return typeof url === "string" && url.indexOf(GH) === 0;
  }

  // "owner/repo" of a GitHub link.
  function ownerRepo(url) {
    return url.slice(GH.length).split("/").slice(0, 2).join("/");
  }

  // "owner/repo", or "owner/repo \u00b7 branch" for a /tree/ link.
  function repoText(url) {
    if (!isGh(url)) return String(url);
    var parts = url.slice(GH.length).split("/");
    return parts[2] === "tree" && parts[3] ? ownerRepo(url) + " \u00b7 " + parts.slice(3).join("/") : ownerRepo(url);
  }

  // A link to GitHub, or plain text when the address is not one.
  function link(href, text) {
    if (!isGh(href)) return document.createTextNode(text);
    var a = el("a", null, text);
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return a;
  }

  // A commit as a link to its page on GitHub, or plain text when the repository or id is not one.
  function commitNode(repo, commit, text) {
    if (!isGh(repo) || !/^[0-9a-f]+$/i.test(commit)) return document.createTextNode(text);
    return link(GH + ownerRepo(repo) + "/commit/" + commit, text);
  }

  function actionButton(label, classes, action, handler, aria) {
    var b = el("button", "btn " + classes, label);
    b.type = "button";
    b.setAttribute("data-action", action);
    if (aria) b.setAttribute("aria-label", aria);
    b.addEventListener("click", handler);
    return b;
  }

  function rowNode(name) {
    var items = els.list.children;
    for (var i = 0; i < items.length; i++) {
      if (items[i].getAttribute("data-name") === name) return items[i];
    }
    return null;
  }

  function rowControl(name, action) {
    var row = rowNode(name);
    return row ? row.querySelector('[data-action="' + action + '"]') : null;
  }

  // After the list is rebuilt the focused button is gone; put focus back on the same row's button.
  function focusRow(name, action) {
    (rowControl(name, action) || els.title).focus();
  }

  function installed(name) {
    return plugins.filter(function (p) { return p.name === name && p.source === "installed"; })[0] || null;
  }

  // The GitHub button that fits the state: sign in when signed out, repositories when signed in.
  function accessChoice() {
    if (!github || !github.available) return null;
    if (!github.signedIn) return "sign-in";
    return isGh(github.chooseReposUrl) ? "repos" : null;
  }

  // The GitHub button in a row whose action failed for lack of access. The form has its own copy.
  function rowAccessNode() {
    var row = el("div", "button-row tv-error");
    if (accessChoice() === "sign-in") {
      row.appendChild(actionButton("Sign in to GitHub", "btn-secondary btn-small", "sign-in",
        function (e) { startGithub(e.currentTarget); }));
    } else {
      var repos = el("a", "btn btn-secondary btn-small", "Choose repositories");
      repos.href = github.chooseReposUrl;
      repos.target = "_blank";
      repos.rel = "noopener noreferrer";
      row.appendChild(repos);
    }
    return row;
  }

  function buildRow(p) {
    var li = el("li", "tv-item");
    li.setAttribute("data-name", p.name);
    var main = el("div", "tv-main");
    main.appendChild(el("span", "tv-name", p.title));
    if (p.description) main.appendChild(el("p", "help", p.description));

    var meta = el("span", "tv-host");
    if (p.source === "built-in") {
      meta.textContent = "Part of this server's image. It can't be removed here.";
    } else if (!p.repo) {
      meta.textContent = "Source unknown";
    } else {
      meta.appendChild(link(p.repo, repoText(p.repo)));
      if (p.commit) {
        meta.appendChild(document.createTextNode(" \u00b7 "));
        meta.appendChild(commitNode(p.repo, p.commit, p.commit.slice(0, 7)));
      }
      if (p.private) meta.appendChild(document.createTextNode(" \u00b7 Private"));
    }
    main.appendChild(meta);

    var result = el("p", "help", rowResults[p.name] || "");
    result.setAttribute("role", "status");
    main.appendChild(result);

    // A state is shown with an icon and words, never colour alone.
    if (p.error) {
      var failed = el("p", "plugin-state is-failed");
      failed.appendChild(BW.svgIcon("icon", "failed"));
      failed.appendChild(el("span", null, "Not working. " + p.error));
      main.appendChild(failed);
    } else if (p.loaded) {
      var working = el("p", "plugin-state");
      working.appendChild(BW.svgIcon("icon", "check"));
      working.appendChild(el("span", null, "Working"));
      main.appendChild(working);
    }
    li.appendChild(main);

    if (canInstall && p.source === "installed") {
      var actions = el("div", "tv-actions");
      actions.hidden = confirmName === p.name;
      if (p.commit) {
        actions.appendChild(actionButton("Check for update", "btn-secondary btn-small", "update",
          function (e) { checkUpdate(p, e.currentTarget); }, "Check " + p.title + " for an update"));
      }
      actions.appendChild(actionButton("Remove", "btn-secondary btn-small btn-danger-text", "remove",
        function () { openConfirm(p.name); }, "Remove " + p.title));
      li.appendChild(actions);

      var box = el("div", "tv-confirm");
      box.hidden = confirmName !== p.name;
      box.appendChild(el("p", null, "Remove " + p.title + "? What it adds to Beamos goes away at once."));
      var buttons = el("div", "button-row");
      buttons.appendChild(actionButton("Remove", "btn-danger btn-small", "confirm-remove", function () { removeNow(p); }));
      buttons.appendChild(actionButton("Keep", "btn-quiet btn-small", "keep", function () { closeConfirm(p.name); }));
      box.appendChild(buttons);
      li.appendChild(box);
    }

    var err = el("p", "field-error tv-error", rowErrors[p.name] || "");
    err.hidden = !rowErrors[p.name];
    li.appendChild(err);
    if (rowAccess[p.name] && accessChoice()) li.appendChild(rowAccessNode());
    return li;
  }

  function renderList() {
    var focused = document.activeElement;
    var row = focused && focused.closest ? focused.closest("#plugin-list .tv-item") : null;
    var keep = row && focused.getAttribute("data-action") ? [row.getAttribute("data-name"), focused.getAttribute("data-action")] : null;
    clearChildren(els.list);
    plugins.forEach(function (p) { els.list.appendChild(buildRow(p)); });
    els.empty.hidden = !listLoaded || plugins.length > 0;
    var again = keep && rowControl(keep[0], keep[1]);
    if (again) again.focus();
  }

  // The first form again, with the link still filled in.
  function showForm() {
    review = null;
    els.password.value = "";
    els.review.hidden = true;
    els.form.hidden = false;
    els.addTitle.textContent = "Add a plugin";
    BW.setError(els.passwordError, els.password, "");
    BW.setError(els.reviewError, null, "");
    showProgress("");
  }

  // The review replaces the link form: what the plugin is, before the password is asked for.
  function showReview(info, from) {
    review = { info: info, from: from };
    var old = info.replaces ? installed(info.name) : null;
    els.addTitle.textContent = (info.replaces ? "Update " : "Install ") + info.title + "?";
    els.description.textContent = info.description || "";
    els.description.hidden = !info.description;
    clearChildren(els.repo);
    els.repo.appendChild(link(info.repo, repoText(info.repo)));
    clearChildren(els.commit);
    els.commit.appendChild(commitNode(info.repo, info.commit, info.commit));
    var oldCommit = !!(info.replaces && info.replaces.commit);
    els.replaces.hidden = !oldCommit;
    clearChildren(els.replacesCommit);
    if (oldCommit) {
      var oldRepo = (old && old.repo) || info.repo;
      els.replacesCommit.appendChild(commitNode(oldRepo, info.replaces.commit, info.replaces.commit.slice(0, 7)));
    }
    var other = !!old && isGh(old.repo) && ownerRepo(old.repo) !== ownerRepo(info.repo);
    els.otherRepo.hidden = !other;
    els.otherRepo.textContent = other ? "The installed " + info.title + " came from " + ownerRepo(old.repo) +
      ". This one comes from another repository." : "";
    els.install.querySelector("span").textContent = info.replaces ? "Update" : "Install";
    els.access.hidden = true;
    showProgress("");
    els.form.hidden = true;
    els.review.hidden = false;
    els.password.value = "";
    BW.setError(els.passwordError, els.password, "");
    BW.setError(els.reviewError, null, "");
    els.addTitle.focus();
  }

  function cancelReview() {
    var from = review && review.from;
    showForm();
    if (from) {
      focusRow(from, "update");
    } else {
      els.link.focus();
    }
  }

  // The check is used up on the server. From a link, start again at the link; from an update, the message
  // goes under that row, and its button gets focus once the list is drawn again.
  function backToForm(message) {
    var from = review && review.from;
    showForm();
    if (from) {
      rowErrors[from] = message;
      focusAfterList = from;
    } else {
      BW.setError(els.formError, null, message);
      els.link.focus();
    }
    loadList();
  }

  // The page reloads so that the new scripts and styles load; the result waits in the history entry.
  function finish(text) {
    history.replaceState({ pluginResult: text }, "", "#/plugins");
    location.reload();
  }

  function installDone(body, info) {
    var verb = info.replaces ? "Updated " : "Installed ";
    var now = body.plugins.filter(function (p) { return p.name === info.name; })[0];
    finish(verb + info.title + (now && now.loaded === false ? ", but it isn't working. See below." : "."));
  }

  // Offers the GitHub button that fits, under the link form, after a failure that GitHub access can fix.
  function offerAccess() {
    var choice = accessChoice();
    els.access.hidden = !choice;
    els.accessSignIn.hidden = choice !== "sign-in";
    els.accessRepos.hidden = choice !== "repos";
    if (choice === "repos") els.accessRepos.href = github.chooseReposUrl;
  }

  function onCheck(e) {
    e.preventDefault();
    if (busy(els.check)) return;
    var value = els.link.value.trim();
    BW.setError(els.linkError, els.link, "");
    BW.setError(els.formError, null, "");
    els.access.hidden = true;
    setResult("");
    if (!value) {
      BW.setError(els.linkError, els.link, "Paste the plugin's GitHub link.");
      els.link.focus();
      return;
    }
    var my = seq;
    setBusy(els.check, true);
    showProgress("Downloading and checking. This can take a minute.");
    send("POST", "/api/plugins/check", { repo: value }).then(function (res) {
      if (!res || my !== seq) return;
      setBusy(els.check, false);
      showProgress("");
      if (res.status === 200 && res.data && res.data.checkId) {
        showReview(res.data, null);
        return;
      }
      var code = BW.errorCode(res);
      var message = BW.errorMessage(res, "Couldn't check the plugin. Try again.");
      if (code === "bad_link") {
        BW.setError(els.linkError, els.link, message);
        els.link.focus();
        return;
      }
      BW.setError(els.formError, null, message);
      if (code === "repo_not_found" || code === "github_signed_out") offerAccess();
      if (code === "github_signed_out") loadList();
    }).catch(function () {
      if (my !== seq) return;
      setBusy(els.check, false);
      showProgress("");
      BW.setError(els.formError, null, NETWORK);
    });
  }

  function onInstall(e) {
    e.preventDefault();
    if (!review || busy(els.install)) return;
    var info = review.info;
    var password = els.password.value;
    BW.setError(els.passwordError, els.password, password ? "" : "Enter your Beamos password.");
    BW.setError(els.reviewError, null, "");
    if (!password) {
      els.password.focus();
      return;
    }
    var my = seq;
    setBusy(els.install, true);
    els.cancel.disabled = true;
    els.installProgress.hidden = false;
    send("POST", "/api/plugins/install", { checkId: info.checkId, password: password }).then(function (res) {
      if (!res || my !== seq) return;
      setBusy(els.install, false);
      els.cancel.disabled = false;
      els.installProgress.hidden = true;
      if (res.status === 200 && res.data && Array.isArray(res.data.plugins)) {
        installDone(res.data, info);
        return;
      }
      var code = BW.errorCode(res);
      var message = BW.errorMessage(res, "Couldn't install " + info.title + ". Try again.");
      if (code === "bad_password") {
        BW.setError(els.passwordError, els.password, "Wrong password.");
        els.password.focus();
        els.password.select();
      } else if (code === "rate_limited") {
        BW.setError(els.passwordError, els.password, "Too many attempts. Try again in " + retryMinutes(res) + " min.");
      } else if (code === "casting" || code === "bad_request") {
        BW.setError(els.reviewError, null, message);
      } else {
        backToForm(message);
      }
    }).catch(function () {
      if (my !== seq) return;
      setBusy(els.install, false);
      els.cancel.disabled = false;
      els.installProgress.hidden = true;
      BW.setError(els.reviewError, null, NETWORK);
      loadList();
    });
  }

  // A failed row action: its message under the row, plus GitHub buttons when access is the cause.
  function rowFailed(name, res, fallback) {
    var code = BW.errorCode(res);
    rowErrors[name] = BW.errorMessage(res, fallback);
    rowAccess[name] = code === "repo_not_found" || code === "github_signed_out";
    if (code === "github_signed_out") loadList();
  }

  function checkUpdate(p, button) {
    if (busy(button)) return;
    setResult("");
    delete rowErrors[p.name];
    delete rowResults[p.name];
    delete rowAccess[p.name];
    var my = seq;
    setBusy(button, true);
    send("POST", "/api/plugins/" + encodeURIComponent(p.name) + "/check", {}).then(function (res) {
      if (!res || my !== seq) return;
      setBusy(button, false);
      if (res.status === 200 && res.data && res.data.checkId) {
        showReview(res.data, p.name);
        return;
      }
      if (res.status === 200 && res.data && res.data.upToDate) {
        rowResults[p.name] = "Up to date.";
      } else {
        rowFailed(p.name, res, "Couldn't check " + p.title + ". Try again.");
      }
      renderList();
      focusRow(p.name, "update");
    }).catch(function () {
      if (my !== seq) return;
      setBusy(button, false);
      rowErrors[p.name] = NETWORK;
      renderList();
      focusRow(p.name, "update");
    });
  }

  function openConfirm(name) {
    confirmName = name;
    delete rowErrors[name];
    renderList();
    focusRow(name, "keep");
  }

  function closeConfirm(name) {
    confirmName = null;
    renderList();
    focusRow(name, "remove");
  }

  function removeNow(p) {
    var button = rowControl(p.name, "confirm-remove");
    if (busy(button)) return;
    setResult("");
    var my = seq;
    setBusy(button, true);
    send("DELETE", "/api/plugins/" + encodeURIComponent(p.name)).then(function (res) {
      if (!res || my !== seq) return;
      if (res.status === 200 && res.data && Array.isArray(res.data.plugins)) {
        finish("Removed " + p.title + ".");
        return;
      }
      confirmName = null;
      rowErrors[p.name] = BW.errorMessage(res, "Couldn't remove " + p.title + ".");
      renderList();
      focusRow(p.name, "remove");
    }).catch(function () {
      if (my !== seq) return;
      confirmName = null;
      rowErrors[p.name] = NETWORK;
      renderList();
      focusRow(p.name, "remove");
    });
  }

  function loadList() {
    var my = seq;
    els.loadFailed.hidden = true;
    els.loading.hidden = listLoaded;
    send("GET", "/api/plugins").then(function (res) {
      if (!res || my !== seq) return;
      if (res.status !== 200 || !res.data) {
        els.loading.hidden = true;
        els.loadError.textContent = BW.errorMessage(res, NETWORK);
        els.loadFailed.hidden = false;
        return;
      }
      canInstall = res.data.canInstall === true;
      github = res.data.github || null;
      plugins = res.data.plugins || [];
      listLoaded = true;
      els.loading.hidden = true;
      els.off.hidden = canInstall;
      els.add.hidden = !canInstall;
      renderList();
      renderGithub();
      if (focusAfterList) {
        focusRow(focusAfterList, "update");
        focusAfterList = null;
      }
      if (pendingResult && !els.view.hidden) {
        setResult(pendingResult);
        pendingResult = null;
        els.title.focus();
      }
    }).catch(function () {
      if (my !== seq) return;
      els.loading.hidden = true;
      els.loadError.textContent = NETWORK;
      els.loadFailed.hidden = false;
    });
  }

  // ---- GitHub sign-in card ----

  function showGithub(next, error) {
    phase = next;
    els.outPanel.hidden = next !== "out";
    els.pendingPanel.hidden = next !== "pending";
    els.inPanel.hidden = next !== "in";
    BW.setError(els.githubError, null, error || "");
  }

  function renderGithub() {
    els.card.hidden = !(github && github.available);
    if (!github) return;
    els.signedInText.textContent = github.login ? "Signed in as " + github.login : "Signed in to GitHub";
    var repos = isGh(github.chooseReposUrl);
    els.repos.hidden = !repos;
    if (repos) els.repos.href = github.chooseReposUrl;
    var want = github.signedIn ? "in" : "out";
    if (phase !== "pending" && phase !== want) showGithub(want);
  }

  function startGithub(button) {
    if (busy(button)) return;
    setResult("");
    var my = seq;
    setBusy(button, true);
    send("POST", "/api/plugins/github", {}).then(function (res) {
      if (!res || my !== seq) return;
      setBusy(button, false);
      if (res.data && res.data.userCode) {
        showPending(res.data);
      } else {
        showGithub("out", BW.errorMessage(res, "Couldn't start GitHub sign-in. Try again."));
      }
    }).catch(function () {
      if (my !== seq) return;
      setBusy(button, false);
      showGithub("out", NETWORK);
    });
  }

  function showPending(info) {
    showGithub("pending");
    els.code.textContent = info.userCode;
    els.hint.hidden = true;
    els.copy.textContent = "Copy";
    els.open.hidden = info.verificationUri !== DEVICE_PAGE;
    els.open.href = DEVICE_PAGE;
    var minutes = Math.max(1, Math.floor((info.expiresIn || 0) / 60));
    els.wait.textContent = "Waiting for GitHub. The code works for " + minutes + (minutes === 1 ? " minute." : " minutes.");
    els.pendingTitle.focus();
    startPolling();
  }

  function startPolling() {
    stopPolling();
    pollTimer = setInterval(poll, POLL_MS);
  }

  function stopPolling() {
    clearInterval(pollTimer);
    pollTimer = null;
  }

  // Asks GitHub's answer while the code is pending, but only while this page is visible and on this view.
  function poll() {
    if (pollFlight || pollTimer === null || document.visibilityState !== "visible" || els.view.hidden) return;
    var my = seq;
    pollFlight = true;
    send("GET", "/api/plugins/github").then(function (res) {
      pollFlight = false;
      if (!res || my !== seq || pollTimer === null || res.status !== 200 || !res.data) return;
      if (res.data.state === "pending") return;
      stopPolling();
      if (res.data.state === "signed_in") {
        signedIn();
        return;
      }
      showGithub("out", res.data.error || "GitHub sign-in didn't finish. Try again.");
      els.signIn.focus();
    }).catch(function () {
      pollFlight = false;
    });
  }

  function signedIn() {
    // Only a sign-in started from the form's offer follows a failed check; the card's sign-in shows no line.
    var fromForm = !els.access.hidden;
    showGithub("in");
    els.signedInText.focus();
    els.access.hidden = true;
    Object.keys(rowAccess).forEach(function (name) {
      if (rowAccess[name]) delete rowErrors[name]; // the row said to sign in first
    });
    rowAccess = {};
    if (fromForm) {
      BW.setError(els.formError, null, ""); // it said to sign in first
      showProgress("Signed in. Check the link again.");
    }
    loadList();
  }

  // Cancel (before GitHub answers) and sign out both delete the server's sign-in. A failed delete keeps the
  // panel the person was on: the signed-in panel stays signed in, and a pending sign-in keeps polling.
  function endGithub(button) {
    var my = seq;
    var was = phase;
    setBusy(button, true);
    send("DELETE", "/api/plugins/github").then(function (res) {
      if (!res || my !== seq) return;
      setBusy(button, false);
      if (res.status === 204) {
        stopPolling();
        if (github) {
          github.signedIn = false;
          github.login = null;
        }
        showGithub("out");
        els.signIn.focus();
        return;
      }
      showGithub(was, BW.errorMessage(res, "Couldn't sign out of GitHub. Try again."));
      if (was === "in") els.signOut.focus();
    }).catch(function () {
      if (my !== seq) return;
      setBusy(button, false);
      showGithub(was, NETWORK);
      if (was === "in") els.signOut.focus();
    });
  }

  function copied() {
    els.hint.hidden = true;
    els.copy.textContent = "Copied";
    clearTimeout(copyTimer);
    copyTimer = setTimeout(function () { els.copy.textContent = "Copy"; }, 2000);
  }

  // Without clipboard access the code is selected, so the person can copy it by hand.
  function selectCode() {
    var range = document.createRange();
    range.selectNodeContents(els.code);
    var selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    els.hint.textContent = "The code is selected. Copy it from here.";
    els.hint.hidden = false;
  }

  // ---- wiring ----

  els.form.addEventListener("submit", onCheck);
  els.review.addEventListener("submit", onInstall);
  els.cancel.addEventListener("click", cancelReview);
  els.retry.addEventListener("click", loadList);
  els.accessSignIn.addEventListener("click", function () { startGithub(els.accessSignIn); });
  els.signIn.addEventListener("click", function () { startGithub(els.signIn); });
  els.copy.addEventListener("click", function () {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(els.code.textContent).then(copied, selectCode);
    } else {
      selectCode();
    }
  });
  els.githubCancel.addEventListener("click", function () { endGithub(els.githubCancel); });
  els.signOut.addEventListener("click", function () { endGithub(els.signOut); });
  els.list.addEventListener("keydown", function (e) {
    if (e.key !== "Escape" || confirmName === null) return;
    var row = e.target.closest ? e.target.closest(".tv-item") : null;
    if (row && row.getAttribute("data-name") === confirmName) {
      e.preventDefault();
      closeConfirm(confirmName);
    }
  });
  document.addEventListener("visibilitychange", poll);
  document.addEventListener("bw:view", function (e) {
    if (e.detail && e.detail.view === "plugins") loadList();
  });

  // Everything the signed-in person typed or saw goes on sign-out; late answers are ignored.
  function reset() {
    seq += 1;
    stopPolling();
    pollFlight = false;
    clearTimeout(copyTimer);
    canInstall = false;
    github = null;
    plugins = [];
    listLoaded = false;
    review = null;
    rowErrors = {};
    rowAccess = {};
    rowResults = {};
    confirmName = null;
    pendingResult = null;
    focusAfterList = null;
    clearChildren(els.list);
    setResult("");
    els.link.value = "";
    BW.setError(els.linkError, els.link, "");
    BW.setError(els.formError, null, "");
    els.access.hidden = true;
    showForm();
    setBusy(els.check, false);
    setBusy(els.install, false);
    els.cancel.disabled = false;
    setBusy(els.signIn, false);
    els.code.textContent = "";
    els.copy.textContent = "Copy";
    els.hint.hidden = true;
    els.wait.textContent = "";
    els.repos.hidden = true;
    els.card.hidden = true;
    showGithub("out");
    els.off.hidden = true;
    els.add.hidden = false;
    els.empty.hidden = true;
    els.loading.hidden = true;
    els.loadFailed.hidden = true;
    els.installProgress.hidden = true;
  }
  document.addEventListener("bw:signedout", reset);
})();
