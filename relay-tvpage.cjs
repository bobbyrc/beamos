// Runs in the TV's browser, served as /<token>/player.js; .cjs so the image's COPY *.cjs takes it.
(function () {
  'use strict';

  const REPORT_MS = 2000;
  const POST_TIMEOUT_MS = 4000;
  const STUCK_MS = 3000;
  const NUDGE_AFTER_MS = 8000;
  const NUDGE_GAP_MS = 10000;
  const MAX_NUDGES = 5;
  const NETWORK_GIVE_UP_MS = 60000;
  const RETRY_DELAYS_MS = [1000, 2000, 4000, 5000];
  const MEDIA_FIXES = 3;
  const MEDIA_WINDOW_MS = 60000;
  const KEY_GUARD_MS = 2000;
  const SAME_PRESS_MS = 1000;
  const HOME_NOTE_MS = 10000;
  const STEADY_MS = 30000;
  const HINT_MS = 6000;
  const TICK_MS = 500;
  const MOVE_S = 0.05;
  const MAX_BEHIND = 9; // segments; hls.js goes to live when playback is further behind

  const video = document.querySelector('video');
  const noteEl = document.getElementById('note');
  const page = Math.round(performance.timeOrigin);
  const now = () => performance.now();
  const noop = () => {};

  let hls = null;
  let finished = null; // null | 'left' | 'over' | 'error'
  let started = false;
  let timer = null;
  let lastTime = 0;
  let lastProgress = now();
  let steadyAt = 0;
  let waiting = false;
  let nudges = 0;
  let lastNudge = -Infinity;
  const outage = { playlist: { since: 0, retries: 0 }, segment: { since: 0, retries: 0 } };
  let lastFrames = 0;
  let movingRun = 0;
  let seekedSince = false;
  let mediaFixes = [];
  let recoveries = 0;
  let soundAt = -Infinity;
  let lastPress = { type: '', at: -Infinity };
  let everVisible = document.visibilityState === 'visible';
  let wasFull = false;
  let hintFrom = 0;
  let lastKey = '';
  let lastSent = -Infinity;
  let flight = null;
  let queued = null;
  let notFound = 0;

  const live = () => !finished || finished === 'error';

  function currentState() {
    if (finished === 'left') return 'left';
    if (finished === 'error') return 'error';
    if (!started) return 'loading';
    if (video.paused) return 'paused';
    if (now() - lastProgress > STUCK_MS || waiting) return 'buffering';
    return 'playing';
  }

  function reportBody() {
    return {
      page,
      state: currentState(),
      position: Number.isFinite(video.currentTime) ? video.currentTime : 0,
      muted: video.muted,
      visible: document.visibilityState === 'visible',
      fullscreen: !!document.fullscreenElement,
      recoveries,
    };
  }

  function post() {
    return fetch('player/status', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(reportBody()),
      keepalive: true,
      signal: AbortSignal.timeout(POST_TIMEOUT_MS),
    }).then(r => {
      notFound = r.status === 404 ? notFound + 1 : 0;
      if (notFound >= 2 && live()) over();
    }, noop);
  }

  // One POST at a time; a send that arrives meanwhile goes out right after the one in flight.
  function send() {
    if (finished === 'over') return Promise.resolve();
    if (queued) return queued;
    if (flight) {
      queued = flight.then(() => { queued = null; return send(); });
      return queued;
    }
    lastSent = now();
    flight = post().finally(() => { flight = null; });
    return flight;
  }

  function reportIfChanged() {
    if (!live()) return;
    const state = currentState();
    const key = [state, video.muted, document.visibilityState === 'visible', !!document.fullscreenElement].join();
    if (key !== lastKey || now() - lastSent >= REPORT_MS) {
      lastKey = key;
      send();
    }
  }

  function destroyHls() {
    hls?.destroy();
    hls = null;
  }

  function stopTimers() {
    clearInterval(timer);
    timer = null;
  }

  function note(text) {
    if (noteEl) noteEl.textContent = text;
  }

  function leave(pageGoing) {
    if (!live()) return;
    finished = 'left';
    stopTimers();
    video.pause();
    destroyHls();
    if (document.visibilityState === 'visible') {
      // Back: the page cannot close its own tab, so Beamos sends the TV home when it reads this report.
      note('Returning to the home screen…');
      setTimeout(() => note('Stopped.'), HOME_NOTE_MS);
    } else {
      note('Stopped.');
    }
    // pagehide: the page is going, so do not queue behind a POST in flight.
    if (pageGoing) post();
    else send();
  }

  function over() {
    finished = 'over';
    stopTimers();
    destroyHls();
    if (document.fullscreenElement) document.exitFullscreen?.().catch(noop);
    note('The stream has ended.');
  }

  function fail() {
    finished = 'error';
    destroyHls();
    note('Playback stopped. Beamos is trying to restart it.');
  }

  function resume() {
    const sync = hls?.liveSyncPosition;
    const behind = Number.isFinite(sync) && video.currentTime < sync - 20;
    const early = video.seekable.length > 0 && video.currentTime < video.seekable.start(0);
    if ((behind || early) && Number.isFinite(sync)) video.currentTime = sync;
    video.play().catch(noop);
  }

  function soundOn() {
    soundAt = now();
    video.muted = false;
    video.requestFullscreen?.().catch(noop);
    video.play().catch(() => {
      video.muted = true;
      video.play().catch(noop);
    });
  }

  // The remote's Select arrives as a key or as a click, depending on the TV. One press that sends both acts once.
  function press(type) {
    const t = now();
    const samePress = type !== lastPress.type && t - lastPress.at < SAME_PRESS_MS;
    lastPress = samePress ? { type: '', at: -Infinity } : { type, at: t };
    if (samePress) return;
    if (video.muted) soundOn();
    else if (t - soundAt > KEY_GUARD_MS) (video.paused ? resume() : video.pause());
  }

  function onHlsError(_, data) {
    if (!data.fatal || !live() || !hls) return;
    const t = now();
    if (data.type === Hls.ErrorTypes.NETWORK_ERROR) {
      const o = outage[/^(manifest|level|audioTrack)/.test(data.details) ? 'playlist' : 'segment'];
      o.since ||= t;
      // hls.js spaces its own retries, so the give-up can come some time after the limit.
      if (t - o.since > NETWORK_GIVE_UP_MS) return fail();
      recoveries++;
      const delay = RETRY_DELAYS_MS[Math.min(o.retries++, RETRY_DELAYS_MS.length - 1)];
      setTimeout(() => {
        if (!live() || !hls) return;
        if (hls.levels.length) hls.startLoad();
        else hls.loadSource('live.m3u8');
      }, delay);
    } else if (data.type === Hls.ErrorTypes.MEDIA_ERROR) {
      mediaFixes = mediaFixes.filter(at => t - at < MEDIA_WINDOW_MS);
      if (mediaFixes.length >= MEDIA_FIXES) return fail();
      mediaFixes.push(t);
      recoveries++;
      hls.recoverMediaError();
      video.play().catch(noop);
    } else {
      fail();
    }
  }

  function updateNote(t) {
    if (finished) return;
    const state = currentState();
    if (!started) note('Loading the stream…');
    else if (state === 'buffering' && t - lastProgress > STUCK_MS) note('Buffering…');
    else if (state === 'playing' && video.muted && t - hintFrom >= HINT_MS) note('Press Play/Pause on the remote for sound and full screen.');
    else note('');
  }

  function tick() {
    const t = now();
    // The frame count shows a picture that stopped, even while currentTime is nudged. A lower count means it restarted.
    const frames = video.getVideoPlaybackQuality?.().totalVideoFrames;
    const risen = frames === undefined || frames > lastFrames;
    if (frames !== undefined) lastFrames = frames;
    // hls.js jumps over missing data by itself; a jump is not playback.
    const moved = !video.paused && !video.seeking && video.readyState >= 3 && Math.abs(video.currentTime - lastTime) > MOVE_S;
    // A seek decodes frames too, so a nudge inside buffered data raises the count; it is not playback.
    const moving = moved && risen && !seekedSince;
    seekedSince = false;
    lastTime = video.currentTime;
    movingRun = moving ? movingRun + 1 : 0;
    if (movingRun >= 2) started = true;
    if (video.paused) {
      lastProgress = t;
      steadyAt = 0;
    } else if (moving) {
      lastProgress = t;
      waiting = false;
      steadyAt ||= t;
      if (t - steadyAt >= STEADY_MS) {
        nudges = 0;
        mediaFixes = [];
      }
    } else {
      steadyAt = 0;
    }
    if (started && !video.paused && live() && hls && t - lastProgress > NUDGE_AFTER_MS && t - lastNudge > NUDGE_GAP_MS && nudges < MAX_NUDGES) {
      nudges++;
      recoveries++;
      lastNudge = t;
      hls.startLoad();
      if (Number.isFinite(hls.liveSyncPosition) && hls.liveSyncPosition > video.currentTime + 0.5) video.currentTime = hls.liveSyncPosition;
      lastTime = video.currentTime; // our own seek is not progress
      video.play().catch(noop);
    }
    if (currentState() === 'playing' && video.muted) hintFrom ||= t;
    else hintFrom = 0;
    updateNote(t);
    reportIfChanged();
  }

  if (video) video.muted = true;
  if (!video) {
    fail();
  } else if (!window.Hls || !Hls.isSupported()) {
    fail();
  } else {
    hls = new Hls({ backBufferLength: 30, maxBufferLength: 30, liveSyncDurationCount: 3, liveMaxLatencyDurationCount: MAX_BEHIND });
    hls.loadSource('live.m3u8');
    hls.attachMedia(video);
    hls.on(Hls.Events.MANIFEST_PARSED, () => video.play().catch(noop));
    hls.on(Hls.Events.ERROR, onHlsError);
    // A playlist load ends only the playlist outage, a segment only the segment outage.
    const endOutage = kind => () => { outage[kind].since = 0; outage[kind].retries = 0; };
    hls.on(Hls.Events.MANIFEST_LOADED, endOutage('playlist'));
    hls.on(Hls.Events.LEVEL_LOADED, endOutage('playlist'));
    hls.on(Hls.Events.FRAG_LOADED, endOutage('segment'));
  }

  if (video) {
    video.addEventListener('seeking', () => { seekedSince = true; });
    // hls.js catches up with live while paused too, which would change the still picture.
    video.addEventListener('pause', () => { if (hls) hls.config.liveMaxLatencyDurationCount = Infinity; });
    video.addEventListener('play', () => { if (hls) hls.config.liveMaxLatencyDurationCount = MAX_BEHIND; });
    video.addEventListener('waiting', () => {
      waiting = true;
      reportIfChanged();
    });
    navigator.wakeLock?.request('screen').catch(noop);
    navigator.mediaSession?.setActionHandler('play', resume);
    navigator.mediaSession?.setActionHandler('pause', () => video.pause());
  }

  document.addEventListener('keydown', e => {
    if (e.repeat && lastPress.type === 'key') lastPress.at = now(); // still the same press
    if (e.repeat || finished) return;
    if (e.key === 'Enter' || e.key === ' ' || e.key === 'MediaPlayPause') {
      e.preventDefault();
      press('key');
    } else if (e.key === 'MediaPlay') {
      resume();
    } else if (e.key === 'MediaPause') {
      video.pause();
    }
  });

  document.addEventListener('click', () => {
    if (!finished) press('click');
  });

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') everVisible = true;
    else if (everVisible) leave(false);
    reportIfChanged();
  });

  document.addEventListener('fullscreenchange', () => {
    if (document.fullscreenElement) wasFull = true;
    else if (wasFull) leave(false);
    reportIfChanged();
  });

  window.addEventListener('pagehide', () => leave(true));

  timer = setInterval(tick, TICK_MS);
  reportIfChanged();
})();
