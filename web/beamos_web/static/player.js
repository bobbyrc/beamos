"use strict";

// The player for "This device": plays the relay's second stream in this page. app.js starts it and hands over each status.
(function () {
  var BW = window.BW;
  var HLS_URL = "/static/hls.light.min.js"; // hls.js 1.7.5, checked against the relay's in page.test.cjs
  var LIVE = { starting: true, ready: true, recovering: true };
  var AWAY_MS = 40000; // the relay ends a stream 45 s after the last request
  var RETRY_MS = 2000;
  var IDLE_MS = 3000;
  var LOST_MS = 3000;
  var TOO_OLD = "This browser can't play it here. On an iPhone, that needs iOS 17.1 or newer.";

  function byId(id) {
    return document.getElementById(id);
  }

  var card = byId("player");
  var title = byId("player-title");
  var stopButton = byId("player-stop");
  var frame = byId("player-frame");
  var video = byId("player-video");
  var cover = byId("player-cover");
  var coverTitle = byId("player-cover-title");
  var coverDetail = byId("player-cover-detail");
  var retry = byId("player-retry");
  var sound = byId("player-sound");
  var bar = byId("player-bar");
  var position = byId("player-position");
  var behindText = byId("player-behind");
  var playButton = byId("player-play");
  var backButton = byId("player-back");
  var liveButton = byId("player-live");
  var muteButton = byId("player-mute");
  var volume = byId("player-volume");
  var pipButton = byId("player-pip");
  var fullButton = byId("player-full");
  var text = byId("player-text");
  var actions = byId("player-actions");
  var yes = byId("player-yes");
  var no = byId("player-no");
  var error = byId("player-error");

  var library = null; // the promise of window.Hls
  var hls = null;
  var mine = null; // {id, body}: the stream this page plays; body is null when it only joined
  var ended = null; // {title, detail, body}: why the last one is over
  var question = null; // called when the person lets this device take over from another
  var device = null; // the server's last word on the stream for a browser
  var stoppedId = null; // stopped here; a status read before that must not bring it back
  var visit = 0; // goes up at each sign-out
  var cancelled = false; // Stop watching was pressed while a start was on its way
  var lost = false; // nothing has loaded for a while
  var lostTimer = null;
  var misses = 0;
  var start = 0; // of the window that can be played, in the video's own time
  var length = 1; // of that window, as shown
  var behind = 0; // seconds behind live, as shown; 0 is live
  var steady = 5; // how far the measured values may be off before these two follow; the length has two ends, so twice that
  var lastLoad = 0;
  var lastRecover = 0;
  var retryTimer = null;
  var idleTimer = null;
  var screenLock = null; // the promise of a WakeLockSentinel

  function setText(node, value) {
    if (node.textContent !== value) {
      node.textContent = value; // written only on change, so a live region does not repeat itself
    }
  }

  function load() {
    if (!library) {
      library = new Promise(function (resolve, reject) {
        var script = document.createElement("script");
        script.src = HLS_URL;
        script.onload = resolve;
        script.onerror = function () {
          script.remove();
          library = null; // the next try loads it again
          reject(new Error("player"));
        };
        document.head.appendChild(script);
      });
      library.catch(function () {});
    }
    return library;
  }

  function othersPlay() {
    return !mine && device !== null && LIVE[device.state] === true && device.streamId !== stoppedId;
  }

  // ---- the card ----

  function render() {
    var focused = card.contains(document.activeElement) ? document.activeElement : null;
    var other = othersPlay();
    var framed = !question && (mine !== null || ended !== null);
    card.hidden = !(question || framed || other);
    byId("watch-view").classList.toggle("has-player", !card.hidden);
    frame.hidden = !framed;
    stopButton.hidden = !framed;
    setText(stopButton, mine ? "Stop watching" : "Close");
    cover.hidden = !!mine;
    bar.hidden = !mine;
    actions.hidden = framed;
    var line = "";
    if (question) {
      setText(title, "Something else is playing on another device");
      line = "Playing this here stops it there.";
      setText(yes, "Play this instead");
      setText(no, "Keep it");
    } else if (framed) {
      setText(title, "On this device");
      if (mine && lost) {
        line = "Reconnecting\u2026";
      } else if (mine && device && device.streamId === mine.id) {
        line = device.waitingFor === "browser" ? "Getting a browser for this page. This happens once\u2026" : device.state === "starting" ? "Starting stream\u2026" : device.state === "recovering" || device.screen === "reconnecting" ? "Reconnecting\u2026" : "";
      }
    } else if (other) {
      setText(title, "Playing on another device");
      line = "You can watch it here too.";
      setText(yes, "Watch here");
      setText(no, "Stop");
    }
    no.classList.toggle("btn-danger-text", !question);
    setText(text, line);
    if (ended) {
      setText(coverTitle, ended.title);
      setText(coverDetail, ended.detail);
      retry.hidden = !ended.body;
    }
    if (!framed && document.fullscreenElement === frame) {
      document.exitFullscreen();
    }
    if (focused && !focused.offsetParent) { // it is hidden now, which would drop the focus
      if (card.hidden) {
        BW.focusStatus();
      } else {
        title.focus({ preventScroll: true });
      }
    }
  }

  function end(heading, detail) {
    var body = mine && mine.body;
    var focused = frame.contains(document.activeElement);
    detach();
    stoppedId = mine.id; // over for this page, even if the server still runs it for a moment
    mine = null;
    ended = { title: heading, detail: detail || "", body: body };
    render();
    if (focused) {
      (retry.hidden ? stopButton : retry).focus();
    }
  }

  // Called with every status. undefined: this one said nothing about it.
  function update(view) {
    if (view === undefined) {
      return;
    }
    device = view;
    if (mine && device && device.state !== null) {
      if (device.streamId === mine.id) {
        misses = 0;
        if (device.state === "failed") {
          end("The stream stopped", device.error);
        }
      } else if (++misses > 1) { // the first may be a status read just before the start
        if (LIVE[device.state]) {
          detach(); // another device took over: the card says so
          mine = null;
          ended = null;
        } else if (Date.now() - lastLoad > AWAY_MS) {
          end("Stopped while this device was away", "Beamos ends a stream that nobody is watching.");
        } else {
          end("The stream was stopped");
        }
      }
    }
    if (othersPlay()) {
      ended = null; // what another device plays now matters more than why ours is over
    }
    render();
  }

  // ---- playing ----

  function loaded() {
    lastLoad = Date.now();
    clearTimeout(lostTimer);
    lostTimer = null;
    if (lost) {
      lost = false;
      render();
    }
  }

  // Without the person asking for it now: not when they have left for another view.
  function autoPlay() {
    if (!byId("watch-view").hidden) {
      play();
    }
  }

  function detach() {
    clearTimeout(retryTimer);
    clearTimeout(lostTimer);
    lostTimer = null;
    lost = false;
    if (hls) {
      hls.destroy();
      hls = null;
    }
    if (document.pictureInPictureElement === video) {
      document.exitPictureInPicture().catch(function () {});
    }
    video.pause();
    sound.hidden = true;
    start = 0;
    length = 1;
    behind = 0;
  }

  function play() {
    if (video.currentTime < start) {
      toLive(); // paused for longer than the relay keeps
    }
    video.play().catch(function (reason) {
      if (reason.name === "NotAllowedError" && !video.muted) {
        video.muted = true;
        sound.hidden = false;
        video.play().catch(function () {});
      }
    });
  }

  function attach(id, body) {
    detach();
    mine = { id: id, body: body };
    ended = null;
    question = null;
    stoppedId = null;
    misses = 0;
    lastLoad = Date.now();
    var url = "/api/device/" + id + "/live.m3u8";
    var h = hls = new window.Hls({ enableWorker: false, backBufferLength: 30 }); // no worker: the CSP allows none
    h.on(window.Hls.Events.MANIFEST_PARSED, autoPlay);
    h.on(window.Hls.Events.FRAG_LOADED, loaded);
    h.on(window.Hls.Events.LEVEL_UPDATED, function (_, data) {
      loaded();
      start = data.details.fragmentStart;
      steady = Math.max(5, 1.5 * data.details.targetduration);
      showPosition();
    });
    h.on(window.Hls.Events.ERROR, function (_, data) {
      if (h !== hls) {
        return;
      }
      if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR && !lostTimer) {
        lostTimer = setTimeout(function () {
          lost = true;
          render();
        }, LOST_MS);
      }
      if (data.response && data.response.code === 401) {
        BW.unauthorized();
      } else if (data.fatal) {
        onFatal(h, url, data);
      }
    });
    h.loadSource(url);
    h.attachMedia(video);
    render();
    showPosition();
  }

  function onFatal(h, url, data) {
    if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR) {
      BW.refresh(); // says whether the stream is over
      clearTimeout(retryTimer);
      retryTimer = setTimeout(function () {
        if (h === hls) {
          if (h.levels.length) {
            h.startLoad();
          } else {
            h.loadSource(url);
          }
        }
      }, RETRY_MS);
    } else if (data.type === window.Hls.ErrorTypes.MEDIA_ERROR && data.details !== "manifestIncompatibleCodecsError" && Date.now() - lastRecover > 10000) {
      lastRecover = Date.now();
      h.recoverMediaError();
      autoPlay();
    } else {
      end("This browser can't play this stream", "Its video format may not be supported here. Try casting it to a TV.");
    }
  }

  function failed(message) {
    return { status: 0, data: { error: { code: "player", message: message } } };
  }

  // Starts body here and returns the server's reply. takeOver: the person agreed to end what another device plays.
  async function begin(body, takeOver) {
    cancelled = false;
    video.play().catch(function () {}); // within the click, before anything is awaited: Safari then allows sound later
    try {
      await load();
    } catch (err) {
      return failed("Couldn't load the player. Check your connection and try again.");
    }
    if (!window.Hls.isSupported()) {
      return failed(TOO_OLD);
    }
    var now = visit;
    var replace = mine ? mine.id : takeOver && othersPlay() ? device.streamId : null;
    var res = await BW.request("POST", "/api/device", Object.assign(replace ? { replace: replace } : {}, body));
    if (res.status === 202 && now === visit) {
      device = res.data.device;
      if (cancelled) {
        stop(device.streamId);
      } else {
        attach(device.streamId, { url: body.url, choiceId: body.choiceId });
      }
    }
    return res;
  }

  async function stop(id) {
    var res;
    stoppedId = id;
    BW.setError(error, null, "");
    render();
    try {
      res = await BW.request("POST", "/api/device/stop", { streamId: id });
    } catch (err) {
      res = null;
    }
    if (res && res.status === 401) {
      BW.unauthorized();
    } else if (!res || (res.status !== 200 && res.status !== 409)) { // 409: it is over already
      stoppedId = null;
      render();
      if (!card.hidden) {
        BW.setError(error, null, res ? BW.errorMessage(res, "Couldn't stop it. Try again.") : "Couldn't stop it. Check your connection.");
      }
    } else {
      BW.refresh();
    }
  }

  // ---- controls ----

  function livePoint() {
    return hls && hls.liveSyncPosition ? hls.liveSyncPosition : video.currentTime;
  }

  function seek(time, shown) {
    var live = livePoint();
    var to = Math.max(start, Math.min(time, live));
    video.currentTime = to;
    behind = shown === undefined ? live - to : shown;
    showPosition();
  }

  function toLive() {
    seek(livePoint(), 0);
  }

  function clock(seconds) {
    var s = Math.round(seconds);
    return Math.floor(s / 60) + ":" + (s % 60 < 10 ? "0" : "") + (s % 60);
  }

  // hls.js moves its live point in steps, with the playlist, while the video plays evenly.
  function showPosition() {
    var now = livePoint() - video.currentTime;
    var size = livePoint() - start;
    var there = video.readyState > 2 && !video.seeking; // before the first picture the video still stands at 0
    if (there && (Math.abs(now - behind) >= steady || (video.paused && behind && now > behind))) {
      behind = now;
    }
    if (behind < 0.5) {
      behind = 0;
    }
    if (size > length || size < length - 2 * steady) {
      length = size;
    }
    var live = behind === 0;
    position.max = Math.max(1, Math.round(length));
    position.value = position.max - Math.round(behind);
    position.setAttribute("aria-valuetext", live ? "Live" : clock(behind) + " behind live");
    setText(behindText, live ? "" : "\u2212" + clock(behind));
    liveButton.classList.toggle("is-live", live);
    liveButton.setAttribute("aria-label", live ? "Live" : "Go to live");
  }

  function setIcon(button, icon, label) {
    button.querySelector("use").setAttribute("href", "#i-" + icon);
    button.setAttribute("aria-label", label);
    button.title = label;
  }

  function showPlaying() {
    setIcon(playButton, video.paused ? "playing" : "pause", video.paused ? "Play" : "Pause");
    keepScreenOn();
    wake();
  }

  // The Mac app's web view keeps the screen on by itself only while the sound is on.
  function keepScreenOn() {
    var wanted = BW.app && !video.paused && document.visibilityState === "visible";
    if (wanted && !screenLock && navigator.wakeLock) {
      screenLock = navigator.wakeLock.request("screen");
      screenLock.catch(function () { screenLock = null; });
    } else if (!wanted && screenLock) {
      screenLock.then(function (lock) { lock.release(); }, function () {});
      screenLock = null;
    }
  }

  function togglePlay() {
    if (video.paused) {
      play();
    } else {
      video.pause();
    }
  }

  function setMuted(muted) {
    video.muted = muted;
    if (!muted && video.volume === 0) {
      video.volume = 0.5;
    }
  }

  function toggleFull() {
    if (document.fullscreenElement) {
      document.exitFullscreen();
    } else if (frame.requestFullscreen) {
      frame.requestFullscreen().catch(function () {});
    } else if (video.webkitEnterFullscreen) { // an iPhone gives only the video itself the whole screen
      video.webkitEnterFullscreen();
    }
  }

  // In full screen the controls go away while nothing is touched.
  function wake() {
    clearTimeout(idleTimer);
    frame.classList.remove("is-idle");
    if (document.fullscreenElement === frame && !video.paused) {
      idleTimer = setTimeout(function () { frame.classList.add("is-idle"); }, IDLE_MS);
    }
  }

  playButton.addEventListener("click", togglePlay);
  video.addEventListener("click", togglePlay);
  backButton.addEventListener("click", function () { seek(video.currentTime - 10); });
  liveButton.addEventListener("click", function () {
    toLive();
    play();
  });
  position.addEventListener("input", function () {
    var shown = position.max - position.value;
    if (shown === 0) {
      toLive();
    } else {
      seek(video.currentTime + behind - shown, shown);
    }
  });
  muteButton.addEventListener("click", function () { setMuted(!video.muted); });
  sound.addEventListener("click", function () {
    setMuted(false);
    playButton.focus();
  });
  volume.addEventListener("input", function () {
    video.volume = Number(volume.value) / 100;
    video.muted = video.volume === 0;
  });
  fullButton.addEventListener("click", toggleFull);
  pipButton.hidden = !(document.pictureInPictureEnabled && video.requestPictureInPicture);
  pipButton.addEventListener("click", function () {
    if (document.pictureInPictureElement) {
      document.exitPictureInPicture();
    } else {
      video.requestPictureInPicture().catch(function () {});
    }
  });
  video.addEventListener("play", showPlaying);
  video.addEventListener("pause", showPlaying);
  video.addEventListener("emptied", showPlaying); // unloading a video pauses it without that event
  video.addEventListener("timeupdate", showPosition);
  video.addEventListener("volumechange", function () {
    var silent = video.muted || video.volume === 0;
    setIcon(muteButton, silent ? "muted" : "sound", silent ? "Unmute" : "Mute");
    volume.value = silent ? 0 : Math.round(video.volume * 100);
    if (!silent) {
      sound.hidden = true;
    }
  });
  document.addEventListener("visibilitychange", keepScreenOn); // a hidden page loses the lock
  document.addEventListener("fullscreenchange", function () {
    var full = document.fullscreenElement === frame;
    setIcon(fullButton, "full", full ? "Leave full screen" : "Full screen");
    wake();
  });
  frame.addEventListener("pointermove", wake);
  frame.addEventListener("focusin", wake);
  frame.addEventListener("keydown", function (e) {
    var tag = e.target.tagName;
    wake();
    if (!mine || e.metaKey || e.ctrlKey || e.altKey) {
      return;
    }
    if (e.key === " " && tag !== "BUTTON") {
      togglePlay();
    } else if (e.key === "ArrowLeft" && tag !== "INPUT") {
      seek(video.currentTime - 10);
    } else if (e.key === "ArrowRight" && tag !== "INPUT") {
      seek(video.currentTime + 10);
    } else if ((e.key === "ArrowUp" || e.key === "ArrowDown") && tag !== "INPUT") {
      video.volume = Math.max(0, Math.min(1, video.volume + (e.key === "ArrowUp" ? 0.1 : -0.1)));
    } else if (e.key === "m" || e.key === "M") {
      setMuted(!video.muted);
    } else if (e.key === "f" || e.key === "F") {
      toggleFull();
    } else {
      return;
    }
    e.preventDefault();
  });

  // The button that was pressed is hidden or was disabled by now, and either drops its focus.
  function focusAfter(button) {
    var active = document.activeElement;
    if (question || (active !== document.body && active !== button && active !== title)) {
      return; // moved on meanwhile
    }
    if (mine) {
      playButton.focus();
    } else if (button.offsetParent) {
      button.focus();
    } else {
      BW.focusStatus();
    }
  }

  retry.addEventListener("click", async function () {
    await BW.startCast(ended.body, { button: retry, error: error }, true);
    focusAfter(retry);
  });
  stopButton.addEventListener("click", function () {
    var id = mine && mine.id;
    cancelled = true;
    detach();
    mine = null;
    ended = null;
    BW.setError(error, null, "");
    render();
    if (id) {
      stop(id);
    }
    BW.focusStatus();
  });
  yes.addEventListener("click", async function () {
    if (question) {
      var go = question;
      yes.disabled = no.disabled = true;
      await go();
      yes.disabled = no.disabled = false;
      if (question === go) {
        question = null; // it failed, and the form that asked says why
        render();
      }
      focusAfter(yes);
      return;
    }
    video.play().catch(function () {}); // see begin()
    BW.setError(error, null, "");
    yes.disabled = true;
    try {
      await load();
      if (!window.Hls.isSupported()) {
        BW.setError(error, null, TOO_OLD);
      } else if (othersPlay()) {
        attach(device.streamId, null);
      }
    } catch (err) {
      BW.setError(error, null, "Couldn't load the player. Check your connection and try again.");
    } finally {
      yes.disabled = false;
      focusAfter(yes);
    }
  });
  no.addEventListener("click", function () {
    if (question) {
      question = null;
      render();
      if (!card.hidden) {
        title.focus();
        return;
      }
    } else {
      stop(device.streamId);
    }
    BW.focusStatus();
  });

  document.addEventListener("bw:view", function (e) {
    if (e.detail.view !== "watch" && document.pictureInPictureElement !== video) {
      video.pause();
    }
  });
  document.addEventListener("bw:signedout", function () {
    visit++;
    detach();
    mine = null;
    ended = null;
    question = null;
    device = null;
    stoppedId = null;
    BW.setError(error, null, "");
    render();
  });

  BW.player = {
    load: load,
    begin: begin,
    update: update,
    shown: function () { return mine !== null; },
    // Another device plays something else: asks here before go() ends that.
    ask: function (go) {
      question = go;
      render();
      title.focus();
    },
    reveal: function () {
      card.scrollIntoView({ block: "start", behavior: BW.reducedMotion() ? "auto" : "smooth" });
    }
  };
  showPlaying();
  render();
})();
