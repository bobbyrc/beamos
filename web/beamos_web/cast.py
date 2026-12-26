"""Cast job: check the TV, start a relay stream, wait for it, hand its playlist to the TV."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
import urllib.parse
from contextlib import suppress
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Sequence

from beamos_web import devices
from beamos_web.config import needs_airplay
from beamos_web.relay import RelayClient, RelayError
from beamos_web.tv import TvAppClosed, TvCheck, TvCommandFailed, TvNeedsPairing, TvState, TvUnreachable, TvWakeRefused

if TYPE_CHECKING:
    from beamos_web.config import TvConfig

PHASES = ("idle", "checking_tv", "waking_tv", "starting_stream", "waiting_for_stream",
          "launching", "moving", "reconnecting", "playing", "paused", "ended", "failed", "cancelled")
ACTIVE = {"checking_tv", "waking_tv", "starting_stream", "waiting_for_stream", "launching", "moving", "reconnecting"}
# How long a found TV's new name stays in the status.
FOUND_FOR = 60.0

MESSAGES = {
    "tv_needs_pairing": "<TV> needs to be paired again before it can play. Open Settings and choose Pair again.",
    "tv_lost": "Lost the connection to <TV> and couldn't get the video back on it.",
    "tv_busy": "<TV> is playing something, so nothing was sent to it.",
    "tv_unknown": "Couldn't tell whether <TV> is playing, so nothing was sent to it.",
    "tv_unreachable": "Can't reach <TV>. Check that it is on and connected.",
    "tv_wake_failed": "<TV> didn't wake up.",
    "launch_failed": "Couldn't start the video on <TV>.",
    "browser_ready": "The browser for this page is ready now. Cast again to start on <TV>.",
    "clients_not_applied": "Couldn't apply the allowed devices list on the Beamos service, so nothing was sent to <TV>.",
    "relay_busy": "Another stream is already running. Stop it first.",
    "relay_rejected": "The Beamos service couldn't use that link.",
    "relay_unreachable": "Can't reach the Beamos service.",
    "relay_auth": "The Beamos service refused this controller. Check its token.",
    "relay_bad_response": "The Beamos service sent an unexpected reply.",
    "stream_failed": "The stream failed to start.",
    "stream_stopped": "The stream stopped before it was ready.",
    "stream_replaced": "Another stream replaced this one before it was ready.",
    "stream_timeout": "The stream wasn't ready after 90 seconds.",
    "stream_not_ready": "The stream isn't ready right now. Try again in a moment.",
    "cast_expired": "This cast is more than 3 hours old. Start a new one.",
    "tv_asleep": "<TV> is asleep, so nothing was sent to it. Wake it and try again.",
    "internal": "Something went wrong. Try again.",
}
for _device in devices.DEVICES:
    MESSAGES.update(_device.cast_messages)

# Fixed text for the relay's stream error codes; raw relay text is never shown.
STREAM_ERRORS = {
    "startup_timeout": "It didn't start in time.",
    "stream_stale": "It stopped sending video.",
    "source_error": "The source page returned an error.",
    "source_unavailable": "The source page couldn't be loaded.",
    "no_stream_found": "No video stream was found on that page.",
    "encrypted_media": "It is encrypted or DRM-protected, which isn't supported.",
    "unsupported_media": "Its video format isn't supported.",
    "not_live": "It isn't a live stream.",
    "blocked_address": "That link points to an address that isn't allowed.",
    "browser_unavailable": "The Beamos service's browser couldn't start.",
    "browser_missing": "The browser that this page needs could not be downloaded.",
}

# A TV that did not take the launch: the code to report for each state it was found in.
_NOT_LAUNCHED = {TvState.BUSY: "tv_busy", TvState.UNKNOWN: "tv_unknown", TvState.ASLEEP: "tv_wake_failed"}

log = logging.getLogger("beamos_web")


class CastBusy(Exception):
    """A cast job is already active."""


class CastNotFound(Exception):
    """No current cast with that castId and owner."""


class CastConflict(Exception):
    """The cast exists but cannot do that now. code: not_playing, not_paused, cast_expired,
    cast_in_progress or stream_changed."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _Failed(Exception):
    """Raised inside a job step; _run turns it into the failed phase. stop: release own stream."""

    def __init__(self, code: str, detail: Any = None, stop: bool = False):
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.stop = stop


class _ViewerLeft(Exception):
    """Raised inside a job step: the viewer closed the player while the stream was still starting."""


class _MoveFailed(Exception):
    """Raised inside a move step; the cast stays on its TV. code: a MESSAGES key."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _blank(phase: str) -> dict[str, Any]:
    return {"phase": phase, "tv": None, "streamId": None, "error": None, "startedAt": None, "waitedSeconds": None,
            "cancel_requested": False, "castId": None, "owner": None, "source": None, "created": None,
            "pausedAt": None, "resume": False, "stopped": False, "moveError": None, "moveTarget": None,
            "playlist": None, "heal_since": None, "heal_delay": None, "healed_at": None, "heal_starts": [], "reading": None,
            "finding": None, "found": None, "found_at": None, "leftOpen": None, "began": None, "times": {},
            "launched": False, "screen": None, "closed": None, "waitingFor": None, "late": False}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _playlist_ok(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    parts = urllib.parse.urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname) and parts.path.endswith("/live.m3u8")


class CastManager:
    def __init__(self, relay: RelayClient, tv: Any, tvs: Sequence[TvConfig],
                 ready_timeout: float = 90.0, poll_interval: float = 0.25,
                 tv_timeout: float = 30.0, clock: Callable[[], float] = time.monotonic,
                 cast_lifetime: float = 10800.0,
                 before_launch: Callable[[], Awaitable[None]] | None = None,
                 persist: Callable[[tuple[str, str] | None], None] | None = None,
                 monitor_interval: float = 5.0, stall_after: float = 20.0, recover_first: float = 2.0,
                 recover_max_delay: float = 15.0, recover_timeout: float = 120.0, confirm_after: float = 15.0,
                 flap_heals: int = 10, flap_window: float = 600.0, settle_after: float = 30.0,
                 finder: Any = None):
        self._relay = relay
        self._tv = tv
        self._tv_list = tuple(tvs)
        self._tvs = {t.id: t for t in tvs}
        self._ready_timeout = ready_timeout
        self._poll_interval = poll_interval
        self._tv_timeout = tv_timeout
        self._clock = clock
        self._lifetime = cast_lifetime
        # Held by pause and stop_cast; start and resume refuse while it is held.
        self._control = asyncio.Lock()
        self._timer: asyncio.TimerHandle | None = None
        self._task: asyncio.Task | None = None
        # One dict per job: a finished job's cleanup keeps writing to its own dict, never the next job's.
        self._state = _blank("idle")
        self._before_launch = before_launch
        # Best-effort TV end calls after a pause or stop; close() waits for them.
        self._background: set[asyncio.Task] = set()
        self._persist = persist
        self._monitor: asyncio.Task | None = None
        self._monitor_interval = monitor_interval
        self._stall_after = stall_after
        self._recover_first = recover_first
        self._recover_max_delay = recover_max_delay
        self._recover_timeout = recover_timeout
        # A TV without a position counts as recovered after this long healthy; one with a position as soon as it advances.
        self._confirm_after = confirm_after
        # Flap bound: this many heals starting within flap_window give up, however each of them ended.
        self._flap_heals = flap_heals
        self._flap_window = flap_window
        # A heal waits (no replay) until the relay has been ready this long: after a relay freeze the TV refills its
        # buffer and plays again by itself (about 18 s on a real Apple TV), and a replay would restart it.
        self._settle_after = settle_after
        self._finder = finder
        self._closing = False

    def _saved(self, st: dict) -> None:
        """Keep the restart file in step with the current cast: one that plays, heals or was launched early is remembered."""
        if self._persist is None or self._closing or st is not self._state:
            return
        on_tv = st["phase"] in ("playing", "reconnecting") or (st["launched"] and st["phase"] in ACTIVE)
        keep = on_tv and st["tv"] is not None and st["streamId"] is not None
        try:
            self._persist((st["tv"]["id"], st["streamId"]) if keep else None)
        except Exception:
            log.warning("cast state not saved")

    def restore(self, tv_id: str, stream_id: str) -> None:
        """Resume a cast that was playing before a restart, if the relay still has its stream."""
        tv = self._tvs.get(tv_id)
        if tv is None or needs_airplay(tv) or self._state["phase"] != "idle":
            self._saved(self._state)  # forgets the saved cast unless a current one is playing
            return
        st = _blank("reconnecting")
        st["tv"] = {"id": tv.id, "name": tv.name, "kind": tv.kind}
        st["streamId"] = stream_id
        st["startedAt"] = _now()
        self._state = st
        restored = getattr(self._tv, "restored", None)  # a Fire TV keeps the mark a later Stop needs
        if restored is not None:
            restored(tv)
        self._task = asyncio.get_running_loop().create_task(self._heal(st, tv, "attach", restored=True))

    def _start_monitor(self, st: dict, tv: TvConfig) -> None:
        if self._monitor is not None and not self._monitor.done():
            self._monitor.cancel()
        self._monitor = asyncio.get_running_loop().create_task(self._watch(st, tv))

    async def _watch(self, st: dict, tv: TvConfig) -> None:
        """Polls the relay and the TV while the cast plays. Ends a cast whose stream is over, and hands a stall, failure or
        lost session to _heal."""
        last_pos: float | None = None
        progress_at = self._clock()
        while True:
            await asyncio.sleep(self._monitor_interval)
            if st is not self._state or st["phase"] != "playing" or st["playlist"] is None:
                return
            if self._control.locked() or (self._task is not None and not self._task.done()):
                continue
            try:
                body = await self._relay.current()
            except RelayError:
                body = None
            if st is not self._state or st["phase"] != "playing":
                return
            if body is not None and not self._control.locked() and self._stream_over(st, body):
                return
            if body is not None:
                st["screen"] = body.get("screen")
            try:
                pb = await asyncio.wait_for(self._tv.playback(tv, st["playlist"]), self._tv_timeout)
            except (TimeoutError, TvUnreachable, TvCommandFailed):
                log.info("cast tv=%s monitor=unknown", tv.id)  # can't read: never a reason to replay
                continue
            if st is not self._state or st["phase"] != "playing":
                return
            self._note(st, tv, pb)
            now = self._clock()
            if pb.state == "playing" and st["began"] is not None and not {"picture", "screen"} & st["times"].keys():
                self._mark(st, "picture")
                log.info("cast tv=%s picture elapsed=%.1f within=%.0f", tv.id, st["times"]["picture"], self._monitor_interval)
            if pb.state == "stopped":
                log.info("cast tv=%s viewer_stopped", tv.id)
                self._end(st, on_tv=False)  # the viewer left: only a Fire TV's own controller may still close our page
                self._spawn(self._stop_own(st))
                return
            if pb.state in ("gone", "error", "dropped"):
                log.info("cast tv=%s stall reason=%s elapsed=%ds", tv.id, pb.state, int(now - progress_at))
                self._task = asyncio.get_running_loop().create_task(
                    self._heal(st, tv, "reconnect" if pb.state == "gone" else "replay", stall_pos=last_pos))
                return
            moved = pb.position is not None and (last_pos is None or abs(pb.position - last_pos) > 0.5)
            if pb.state == "paused" or (pb.state == "playing" and (pb.position is None or moved)):
                progress_at = now  # a viewer's pause is never a stall
            # A moving screen is not the picture.
            if st["heal_since"] is not None and st["healed_at"] is not None and st["screen"] is None:
                advancing = (pb.state == "playing" and pb.position is not None and last_pos is not None
                             and pb.position - last_pos > 0.5)
                no_position_healthy = pb.state == "paused" or (pb.state == "playing" and pb.position is None)
                if advancing or (no_position_healthy and now - st["healed_at"] >= self._confirm_after):
                    # The picture is confirmed back: the next heal gets a fresh clock and backoff.
                    log.info("cast tv=%s recovery confirmed", tv.id)
                    st["heal_since"] = st["heal_delay"] = st["healed_at"] = None
            if pb.position is not None:
                last_pos = pb.position
            if now - progress_at >= self._stall_after:
                reason = "buffering" if pb.state == "buffering" else "no_progress"
                log.info("cast tv=%s stall reason=%s elapsed=%ds", tv.id, reason, int(now - progress_at))
                self._task = asyncio.get_running_loop().create_task(self._heal(st, tv, "wait", stall_pos=last_pos))
                return

    def _stream_over(self, st: dict, body: dict) -> bool:
        """Ends the cast when its stream is gone or failed: the TV may still play the screen or its buffer."""
        if body["state"] == "idle" or body.get("streamId") != st["streamId"]:
            self._end(st)
            return True
        if body["state"] == "failed":
            self._fail(st, "stream_failed", body.get("error"))
            self._end_on_tv(st)  # close a session still open on the TV
            self._spawn(self._stop_own(st))
            return True
        return False

    async def _heal(self, st: dict, tv: TvConfig, step: str, stall_pos: float | None = None,
                    restored: bool = False) -> None:
        """One recovery policy for every TV kind: check the relay, then wait, replay on the open session, reconnect.
        The give-up clock and backoff carry over between heals until _watch confirms the picture is back."""
        st["phase"] = "reconnecting"
        self._saved(st)
        started = self._clock()
        # The give-up clock runs while the picture keeps failing to come back: it carries over from a heal whose
        # result was never confirmed (see _watch) and starts fresh after a confirmed recovery.
        if st["heal_since"] is None:
            st["heal_since"] = started
            st["heal_delay"] = self._recover_first
        st["heal_starts"] = [t for t in st["heal_starts"] if started - t < self._flap_window] + [started]
        flapping = len(st["heal_starts"]) > self._flap_heals
        deadline = st["heal_since"] + self._recover_timeout
        own = st["streamId"]
        log.info("cast tv=%s phase=reconnecting step=%s", tv.id, step)
        # When the relay has been ready since: a stall was detected after stall_after with the relay presumably fine.
        relay_ok_since: float | None = started - self._stall_after
        try:
            first = True
            while True:
                if not first or self._clock() < deadline and not flapping:
                    await asyncio.sleep(st["heal_delay"])
                    st["heal_delay"] = min(st["heal_delay"] * 2, self._recover_max_delay)
                first = False
                elapsed = int(self._clock() - started)  # time in this heal
                try:
                    body = await self._relay.current()
                except RelayError:
                    body = None
                if body is None or body["state"] != "ready":
                    relay_ok_since = None  # frozen, unanswered or not ready: the TV gets a fresh grace once it is back
                elif relay_ok_since is None:
                    relay_ok_since = self._clock()
                gone = body is not None and (body["state"] == "idle" or body.get("streamId") != own)
                # The relay is checked first, so a stream that is gone ends the cast, never as tv_lost.
                if not gone and (self._clock() >= deadline or flapping):
                    log.info("cast tv=%s heal result=gave_up elapsed=%ds failing=%ds heals=%d", tv.id, elapsed,
                             int(self._clock() - st["heal_since"]), len(st["heal_starts"]))
                    self._fail(st, "tv_lost")
                    self._end_on_tv(st)  # close a session still open on the TV
                    await self._stop_own(st)
                    return
                if body is not None:
                    if gone:
                        log.info("cast tv=%s heal result=stream_gone elapsed=%ds", tv.id, elapsed)
                        if restored:  # the stream saved before the restart is gone: nothing to resume
                            self._state = _blank("idle")
                            self._saved(self._state)
                        else:
                            self._end(st)
                        return
                    restored = False  # the relay confirmed the stream is still this cast's
                    if body["state"] == "failed":
                        self._fail(st, "stream_failed", body.get("error"))
                        self._end_on_tv(st)  # close a session still open on the TV
                        await self._stop_own(st)
                        return
                    playlist = body.get("playlistUrl")
                    if body["state"] == "ready" and _playlist_ok(playlist):
                        st["playlist"] = playlist
                        settled = self._clock() - relay_ok_since >= self._settle_after
                        step = await self._heal_round(st, tv, step, stall_pos, elapsed, settled)
                        if step is None:
                            return
        except asyncio.CancelledError:
            if not self._closing:
                self._cancelled(st)
            raise

    async def _heal_round(self, st: dict, tv: TvConfig, step: str, stall_pos: float | None, elapsed: int,
                          settled: bool = True) -> str | None:
        """Reads the TV, then takes the current step. Returns the next step, or None when the heal is over."""
        try:
            pb = await asyncio.wait_for(self._tv.playback(tv, st["playlist"]), self._tv_timeout)
        except (TimeoutError, TvUnreachable, TvCommandFailed):
            pb = None
        if pb is not None:
            self._note(st, tv, pb)
            if pb.state == "stopped":
                log.info("cast tv=%s viewer_stopped", tv.id)
                self._end(st, on_tv=False)  # the viewer left: only a Fire TV's own controller may still close our page
                await self._stop_own(st)
                return None
            if step == "attach" and pb.state in ("playing", "buffering", "paused"):
                self._playing_again(st, tv, "attached", elapsed)  # still playing this cast: nothing is replayed
                return None
            moved = pb.position is None or stall_pos is None or abs(pb.position - stall_pos) > 0.5
            if pb.state == "paused" or (pb.state == "playing" and moved):
                self._playing_again(st, tv, "healed", elapsed)
                return None
            if pb.state == "gone":
                step = "reconnect"
            elif step == "attach":
                step = "replay" if pb.state in ("error", "dropped") else "reconnect"
        if pb is not None and pb.state == "dropped" and step == "wait":  # the TV never resumes a dropped video: no grace
            step = "replay"
        if step == "attach":  # couldn't read the TV yet
            log.info("cast tv=%s heal step=attach result=unknown elapsed=%ds", tv.id, elapsed)
            return "attach"
        if step == "wait":
            log.info("cast tv=%s heal step=wait result=not_yet elapsed=%ds", tv.id, elapsed)
            return "replay" if settled else "wait"  # no replay until the relay has been ready for settle_after
        if step == "replay":
            try:
                await asyncio.wait_for(self._replay(tv, st["playlist"]), self._tv_timeout)
                result = "sent"
            except (TimeoutError, TvUnreachable, TvCommandFailed):
                result = "failed"
            log.info("cast tv=%s heal step=replay result=%s elapsed=%ds", tv.id, result, elapsed)
            return "reconnect" if result == "failed" else "replayed"
        if step == "replayed":  # the replay didn't bring progress back
            step = "reconnect"
        try:
            await asyncio.wait_for(self._end_own(tv), self._tv_timeout)
        except Exception:
            pass
        check = None
        if await self._clients_applied():
            try:
                check = await asyncio.wait_for(self._launch(tv, st["playlist"]), self._tv_timeout)
            except (TimeoutError, TvUnreachable, TvCommandFailed):
                check = None
        if check is not None and check.state is TvState.IDLE:
            log.info("cast tv=%s heal step=reconnect result=ok elapsed=%ds", tv.id, elapsed)
            self._playing_again(st, tv, "reconnected", elapsed)
            return None
        log.info("cast tv=%s heal step=reconnect result=%s elapsed=%ds", tv.id, "no_answer" if check is None else check.state.value, elapsed)
        return "reconnect"

    @staticmethod
    def _note(st: dict, tv: TvConfig, pb: Playback) -> None:
        """Log the receiver names a reading carries, and the reading's kind when it changes (names only)."""
        if pb.events:
            log.info("cast tv=%s receiver=%s", tv.id, ",".join(pb.events))
        if pb.state != st["reading"]:
            st["reading"] = pb.state
            log.info("cast tv=%s reading=%s", tv.id, pb.state)

    def _playing_again(self, st: dict, tv: TvConfig, how: str, elapsed: int) -> None:
        st["phase"] = "playing"
        st["healed_at"] = self._clock()
        self._saved(st)
        log.info("cast tv=%s phase=playing %s elapsed=%ds", tv.id, how, elapsed)
        self._start_monitor(st, tv)

    def start(self, tv_id: str, url: str | dict[str, str], owner: str | None = None) -> dict:
        tv = self._tvs[tv_id]
        if self._control.locked():
            raise CastBusy()
        # A finished job's cleanup (its scoped stop) may still be running after its phase is no longer active.
        if self._state["phase"] in ACTIVE or (self._task is not None and not self._task.done()):
            raise CastBusy()
        # A playing project cast is never superseded, so its owner can always pause or stop it.
        if self._state["phase"] == "playing" and self._state["owner"] is not None:
            raise CastBusy()
        st = _blank("checking_tv")
        st["tv"] = {"id": tv.id, "name": tv.name, "kind": tv.kind}
        st["startedAt"] = _now()
        st["castId"] = secrets.token_urlsafe(18)
        st["owner"] = owner
        st["source"] = url if owner is not None else None
        st["created"] = self._clock()
        self._supersede()
        self._state = st
        self._saved(st)
        self._task = asyncio.get_running_loop().create_task(self._run(st, tv, url))
        return self.snapshot()

    def snapshot(self) -> dict:
        st = self._state
        return {
            "phase": st["phase"],
            "tv": dict(st["tv"]) if st["tv"] else None,
            "streamId": st["streamId"],
            "error": dict(st["error"]) if st["error"] else None,
            "startedAt": st["startedAt"],
            "waitedSeconds": st["waitedSeconds"],
            "moveError": dict(st["moveError"]) if st["moveError"] else None,
            "finding": st["finding"],
            "found": st["found"] if st["found_at"] is not None and self._clock() - st["found_at"] < FOUND_FOR else None,
            "screen": st["screen"],  # "reconnecting" while the TV shows that screen instead of the picture
            "waitingFor": st["waitingFor"] if st["phase"] in ACTIVE else None,  # "browser" while the app downloads one that the page needs
            "leftOpen": st["leftOpen"],  # the TV's name when its screen was left behind after a stop, else None
        }

    @property
    def cast_id(self) -> str | None:
        return self._state["castId"]

    @property
    def stream_id(self) -> str | None:
        return self._state["streamId"]

    @property
    def tvs(self) -> tuple[TvConfig, ...]:
        return self._tv_list

    def replace_tvs(self, tvs: Sequence[TvConfig]) -> None:
        self._tv_list = tuple(tvs)
        self._tvs = {t.id: t for t in tvs}

    def tv_in_use(self, tv_id: str) -> bool:
        st = self._state
        if st["phase"] == "moving" and st["moveTarget"] == tv_id:
            return True
        busy = st["phase"] in ACTIVE or st["phase"] in ("playing", "paused")
        return busy and st["tv"] is not None and st["tv"]["id"] == tv_id

    def move(self, tv_id: str) -> dict:
        """Move the page cast's playback to another TV: the old TV is handed back after the new one plays."""
        target = self._tvs[tv_id]
        st = self._state
        if st["owner"] is not None or st["phase"] != "playing" or self._control.locked():
            raise CastConflict("not_playing")
        if tv_id == st["tv"]["id"]:
            raise CastConflict("same_tv")
        old = self._tvs[st["tv"]["id"]]
        st["phase"] = "moving"
        st["moveError"] = None
        st["moveTarget"] = tv_id
        self._task = asyncio.get_running_loop().create_task(self._move_run(st, old, target))
        return self.snapshot()

    async def cancel(self) -> bool:
        st = self._state
        task = self._task
        if st["phase"] not in ACTIVE or task is None:
            return False
        if st["phase"] == "starting_stream":
            # The relay may already be creating the stream: let the call finish, then the job stops it.
            st["cancel_requested"] = True
        else:
            task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        if st["phase"] in ACTIVE:  # the task was cancelled before its first step
            self._cancelled(st)
        return True

    def view(self, cast_id: str, owner: str) -> dict:
        st = self._find(cast_id, owner)
        self._expire_due(st)
        return self._view(st)

    async def pause(self, cast_id: str, owner: str) -> dict:
        """Stop delivery with a scoped DELETE of the cast's own stream and keep the source for resume."""
        self._find(cast_id, owner)
        async with self._control:
            st = self._find(cast_id, owner)
            if self._expire_due(st):
                raise CastConflict("cast_expired")
            if st["phase"] != "playing":
                raise CastConflict("not_playing")
            try:
                await self._relay.stop(st["streamId"])
            except RelayError as err:
                if err.code == "stream_changed":
                    self._end(st)
                    raise CastConflict("stream_changed")
                raise
            if st["phase"] != "playing":  # the poll saw the stream end while the DELETE was in flight
                raise CastConflict("not_playing")
            st.update(phase="paused", streamId=None, pausedAt=_now(), error=None, waitedSeconds=None)
            self._saved(st)
            self._arm_timer(st)
            self._end_on_tv(st)
            log.info("cast tv=%s phase=paused", st["tv"]["id"])
            return self._view(st)

    def resume(self, cast_id: str, owner: str) -> dict:
        """Start a new job under the same castId: fresh extraction at the live edge, never a wake."""
        st = self._find(cast_id, owner)
        expired = self._expire_due(st)
        if self._control.locked() or (self._task is not None and not self._task.done()):
            raise CastConflict("cast_in_progress")
        if expired or st["source"] is None and st["phase"] == "paused":
            raise CastConflict("cast_expired")
        if st["phase"] != "paused":
            raise CastConflict("not_paused")
        new = _blank("checking_tv")
        for key in ("castId", "owner", "source", "created", "startedAt", "pausedAt"):
            new[key] = st[key]
        new["tv"] = dict(st["tv"])
        new["resume"] = True
        st["source"] = None
        self._state = new
        self._arm_timer(new)  # the 3 h bound keeps running while the resume job starts the new stream
        # The job reads the source from its state, so the timer can drop it mid-startup.
        self._task = asyncio.get_running_loop().create_task(self._run(new, self._tvs[new["tv"]["id"]], None))
        return self._view(new)

    async def stop_cast(self, cast_id: str, owner: str) -> dict:
        self._find(cast_id, owner)
        async with self._control:
            st = self._find(cast_id, owner)
            self._expire_due(st)
            if st["phase"] in ACTIVE:
                healing = st["phase"] == "reconnecting"
                await self.cancel()
                if st["phase"] == "cancelled":
                    if healing:  # the TV may still hold this cast's session
                        self._end_on_tv(st)
                    await self._stop_own(st)
            if st["phase"] == "paused":
                self._cancelled(st)
            elif st["phase"] == "playing":
                try:
                    await self._relay.stop(st["streamId"])
                except RelayError as err:
                    if err.code != "stream_changed":
                        raise  # state unchanged
                    self._end(st)
                else:
                    self._cancelled(st)
                    self._end_on_tv(st)
            if st["phase"] in ("cancelled", "ended"):
                st["source"] = None
                if st is self._state:
                    self._cancel_timer()
            return self._view(st)

    async def close(self) -> None:
        """Shutdown: settle the job without leaving its own stream running or touching any other stream."""
        self._closing = True
        st, task = self._state, self._task
        self._cancel_timer()
        monitor = self._monitor
        if monitor is not None:
            monitor.cancel()
        try:
            if monitor is not None:
                with suppress(asyncio.CancelledError):
                    await monitor
            if task is not None and not task.done():  # idle, playing or finished: playback is left alone
                phase = st["phase"]
                if phase == "reconnecting" or st["launched"]:
                    task.cancel()  # no cancel(): the state and the restart file stay, so the next start resumes
                elif phase in ACTIVE:
                    # starting_stream: waits for the start reply (bounded by the relay client timeout), then the job
                    # stops its own new stream. launching is not stopped: the TV may already be playing it.
                    await self.cancel()
                    if phase in ("checking_tv", "waking_tv", "waiting_for_stream"):
                        await self._stop_own(st)  # scoped by streamId: a replacement gets 409 and keeps running
                with suppress(asyncio.CancelledError):
                    await task  # a finished job may still be running its own scoped cleanup; let it complete
        finally:
            await asyncio.gather(*self._background, return_exceptions=True)

    def release_tv(self, stream_id: str) -> None:
        """The browser stop route calls this: end playback on the TV of the stream being stopped."""
        st = self._state
        if st["streamId"] == stream_id and st["tv"] is not None:
            self._end_on_tv(st)

    def mark_ended(self) -> None:
        st = self._state
        # While pause or stop holds the lock, its own DELETE is what made the relay idle.
        if st["phase"] == "playing" and not self._control.locked():
            self._end(st)

    def _end_on_tv(self, st: dict) -> None:
        """Ends playback on the TV of this cast without making the reply wait for it. Once for each stream: a stop and the
        monitor can both see its end, and a second Home could close what the viewer opened since."""
        tv = self._tvs.get(st["tv"]["id"]) if st["tv"] is not None else None
        if tv is None or st["closed"] == (tv.id, st["streamId"]):
            return
        st["closed"] = (tv.id, st["streamId"])
        self._spawn(self._end_quietly(tv, st))

    def _spawn(self, coro: Awaitable[None]) -> None:
        """Runs a best-effort task that close() waits for."""
        task = asyncio.get_running_loop().create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _end_quietly(self, tv: TvConfig, st: dict) -> bool:
        try:
            left = await asyncio.wait_for(self._tv.end(tv), self._tv_timeout)
        except Exception:
            log.warning("cast tv=%s end_failed", tv.id)
            st["closed"] = None  # a later stop may try again
            return False
        if left is None or st["phase"] == "paused":  # nothing ended here, or paused: an earlier answer stands
            return True
        st["leftOpen"] = tv.name if left is True else None  # this cast's own state, never a newer cast's
        return True

    async def _clients_applied(self) -> bool:
        """Runs the before-launch hook; False means the relay's allowed-devices list is not in place."""
        if self._before_launch is None:
            return True
        try:
            await self._before_launch()
        except Exception:
            return False
        return True

    def _find(self, cast_id: str, owner: str) -> dict:
        st = self._state
        if (owner is None or st["owner"] != owner or st["castId"] is None
                or not secrets.compare_digest(cast_id.encode(), st["castId"].encode())):
            raise CastNotFound()
        return st

    @staticmethod
    def _view(st: dict) -> dict:
        phase = "launching" if st["phase"] == "reconnecting" else st["phase"]
        return {"castId": st["castId"], "tvId": st["tv"]["id"], "phase": phase,
                "error": CastManager._error(st, st["error"]["code"]) if st["error"] else None,
                "startedAt": st["startedAt"], "pausedAt": st["pausedAt"], "waitedSeconds": st["waitedSeconds"]}

    def _expired(self, st: dict) -> bool:
        return st["created"] is not None and self._clock() >= st["created"] + self._lifetime

    def _expire_due(self, st: dict) -> bool:
        """Lazy expiry: past its lifetime the source is dropped and a paused cast ends."""
        if not self._expired(st):
            return False
        st["source"] = None
        if st["phase"] == "paused":
            self._end(st)
        return True

    def _end(self, st: dict, on_tv: bool = True) -> None:
        st["phase"] = "ended"
        st["source"] = None
        if on_tv and st["tv"] is not None:  # the stream is over, so the TV's player must not keep the stopped stream
            self._end_on_tv(st)
        log.info("cast tv=%s phase=ended", st["tv"]["id"])
        self._saved(st)

    def _cancelled(self, st: dict) -> None:
        st["phase"] = "cancelled"
        st["source"] = None
        log.info("cast tv=%s phase=cancelled", st["tv"]["id"])
        self._saved(st)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm_timer(self, st: dict) -> None:
        """Drop the source when the lifetime ends even if nobody asks."""
        self._cancel_timer()
        if st["source"] is not None:
            # asyncio may fire one clock step early (16 ms on Windows), and _expire_due would then do nothing.
            delay = max(st["created"] + self._lifetime - self._clock(), 0.0) + time.get_clock_info("monotonic").resolution
            self._timer = asyncio.get_running_loop().call_later(delay, self._expire_due, st)

    def _supersede(self) -> None:
        self._state["source"] = None
        self._cancel_timer()

    def _mark(self, st: dict, name: str) -> None:
        """When a step of the start was first reached, in seconds since the job began."""
        st["times"].setdefault(name, self._clock() - st["began"])

    def _log_times(self, st: dict, result: str) -> None:
        times = " ".join(f"{name}={at:.1f}" for name, at in st["times"].items())
        log.info("cast tv=%s start_times result=%s %s total=%.1f", st["tv"]["id"], result, times, self._clock() - st["began"])

    async def _run(self, st: dict, tv: TvConfig, url: str | dict[str, str]) -> None:
        st["began"] = self._clock()
        try:
            await self._job(st, tv, url)
        except _ViewerLeft:
            log.info("cast tv=%s viewer_stopped", tv.id)
            self._log_times(st, "viewer_stopped")
            self._end(st, on_tv=False)  # as in _watch
            await self._stop_own(st)
        except _Failed as failure:
            self._log_times(st, failure.code)
            self._close_early(st)
            if st["resume"]:
                await self._back_to_paused(st, failure.code, failure.detail)
            else:
                self._fail(st, failure.code, failure.detail)
                if failure.stop:
                    await self._stop_own(st)
        except asyncio.CancelledError:
            if not (self._closing and st["launched"]):  # a restart resumes a cast that is already on its TV
                self._close_early(st)
                self._cancelled(st)
            raise
        except Exception:
            self._log_times(st, "internal")
            self._close_early(st)
            if st["resume"]:
                await self._back_to_paused(st, "internal", None)
            else:
                self._fail(st, "internal")
                await self._stop_own(st)

    def _close_early(self, st: dict) -> None:
        """A start that did not make it must not leave its screen on the TV."""
        if st["launched"]:
            st["launched"] = False
            self._end_on_tv(st)

    async def _back_to_paused(self, st: dict, code: str, detail: Any) -> None:
        """A failed resume releases its own new stream and leaves the cast paused so the client can retry."""
        own, st["streamId"] = st["streamId"], None
        st["error"] = self._error(st, code, detail)
        st["waitedSeconds"] = None
        if st["cancel_requested"]:
            self._cancelled(st)
        elif self._expired(st):
            self._end(st)
        else:
            st["phase"] = "paused"
            self._saved(st)
            if self._state is st:
                self._arm_timer(st)
        log.info("cast tv=%s phase=%s code=%s", st["tv"]["id"], st["phase"], code)
        if own is not None and not st["stopped"]:
            st["stopped"] = True
            await self._stop_id(own)

    async def _job(self, st: dict, tv: TvConfig, url: str | dict[str, str]) -> None:
        if needs_airplay(tv):
            raise _Failed("tv_needs_pairing")
        # 1. Ask the relay for a stream. First, so a TV is never touched for a cast the relay refuses.
        if st["resume"]:
            self._check_lifetime(st)
            url = st["source"]
        st["phase"] = "starting_stream"
        try:
            body = await self._relay.start(url)
        except RelayError as err:
            raise _Failed(err.code)
        st["streamId"] = body.get("streamId")
        self._mark(st, "accepted")
        if st["cancel_requested"]:
            await self._stop_own(st)
            self._cancelled(st)
            return

        # 2. Get the TV ready while the stream starts. The phase is the TV's until the TV is ready.
        st["phase"] = "checking_tv"
        tv_ready = asyncio.get_running_loop().create_task(self._ready_tv(st, tv))
        try:
            tv, playlist = await self._wait_for_both(st, tv_ready)
        finally:
            tv_ready.cancel()  # a failed or stopped cast sends its TV nothing more than closing its screen
            await asyncio.gather(tv_ready, return_exceptions=True)
        self._mark(st, "stream_ready")

        # 3. Hand the playlist to the TV, unless it already has it.
        if not _playlist_ok(playlist):
            raise _Failed("stream_failed", stop=True)
        if st["resume"]:
            self._check_lifetime(st)  # last gate: nothing is launched after the cast's lifetime
        if not st["launched"]:
            await self._hand_over(st, tv, playlist)

        st["launched"] = False
        st["phase"] = "playing"
        st["pausedAt"] = None
        st["playlist"] = playlist
        self._saved(st)
        self._arm_timer(st)
        self._start_monitor(st, tv)
        log.info("cast tv=%s phase=playing", tv.id)
        self._log_times(st, "playing")

    async def _hand_over(self, st: dict, tv: TvConfig, playlist: str, early: bool = False) -> None:
        """Launches the playlist, waking the TV once if it went to sleep."""
        st["phase"] = "launching"
        if st["late"]:  # the person who asked may be gone by now
            nobody_asks = getattr(self._tv, "nobody_asks", None)
            if nobody_asks is not None:
                nobody_asks(tv)
        if not await self._clients_applied():
            raise _Failed("clients_not_applied", stop=True)
        self._mark(st, "launching")
        if early:  # before the call: a launch that is cut off may still have opened the player
            st["launched"] = True
            st["playlist"] = playlist
            self._saved(st)
        check = await self._tv_call(st, self._launch(tv, playlist), "launch_failed")
        if check.state is TvState.ASLEEP:
            if st["late"] and devices.of(tv).wake_interrupts:
                raise self._tv_failure(st, "browser_ready")
            if st["resume"] and not devices.of(tv).resume_wakes:
                raise self._tv_failure(st, "tv_asleep")
            await self._wake(st, tv)
            st["phase"] = "launching"
            check = await self._tv_call(st, self._launch(tv, playlist), "launch_failed")
        if check.state is not TvState.IDLE:
            raise self._tv_failure(st, _NOT_LAUNCHED[check.state])

    async def _ready_tv(self, st: dict, tv: TvConfig) -> TvConfig:
        """Checks the TV, waking it once if asleep, then opens the player on it if the stream is still starting.
        Returns the TV, with its new address if it had moved."""
        try:
            check = await self._tv_call(st, self._check_tv(tv), "tv_unknown")
        except _Failed as failure:
            found = await self._find_tv(st, tv, failure.code)
            if found is None:
                raise
            tv = found
            check = await self._tv_call(st, self._check_tv(tv), "tv_unknown")
        if check.state is TvState.ASLEEP:
            if st["resume"] and not devices.of(tv).resume_wakes:
                raise self._tv_failure(st, "tv_asleep")
            self._mark(st, "tv_checked")
            await self._wake(st, tv)
            self._mark(st, "tv_woken")
            check = await self._tv_call(st, self._check_tv(tv), "tv_unknown")
        if check.state is not TvState.IDLE:
            raise self._tv_failure(st, _NOT_LAUNCHED[check.state])
        self._mark(st, "tv_ready")
        if devices.of(tv).early_launch and not st["late"]:
            try:
                body = await self._relay.current()
            except RelayError:
                body = {}
            playlist = body.get("earlyPlaylistUrl")  # only while starting; a relay without screens never sends it
            if body.get("streamId") == st["streamId"] and _playlist_ok(playlist):
                if st["resume"]:
                    self._check_lifetime(st)
                await self._hand_over(st, tv, playlist, early=True)
                self._mark(st, "screen")
        return tv

    async def _until_viewer_leaves(self, st: dict, tv: TvConfig) -> None:
        while True:
            await asyncio.sleep(self._monitor_interval)
            with suppress(TimeoutError, TvUnreachable, TvCommandFailed):
                pb = await asyncio.wait_for(self._tv.playback(tv, st["playlist"]), self._tv_timeout)
                if pb.state == "stopped":
                    return

    async def _wait_for_both(self, st: dict, tv_ready: asyncio.Task) -> tuple[TvConfig, Any]:
        """Polls the relay until the TV and the stream are ready, or either fails. The stream is read again after the
        TV is ready, so a stream that was lost meanwhile is never launched."""
        own = st["streamId"]
        accepted = self._clock()
        deadline = accepted + self._ready_timeout
        leaving: asyncio.Task | None = None
        read_at = close_at = accepted
        waits = False  # whether the last reading said so: time without an answer from the relay counts
        try:
            while True:
                if st["resume"]:
                    self._check_lifetime(st)
                if waits:  # the relay ends this wait after 10 minutes, and its time does not count
                    accepted += self._clock() - read_at
                    deadline += self._clock() - read_at
                read_at = self._clock()
                st["waitedSeconds"] = int(read_at - accepted)
                tv = tv_ready.result() if tv_ready.done() else None
                if tv is not None:
                    st["phase"] = "waiting_for_stream"
                    if st["launched"] and leaving is None:
                        leaving = asyncio.get_running_loop().create_task(self._until_viewer_leaves(st, tv))
                if leaving is not None and leaving.done():
                    leaving.result()
                    if not st["waitingFor"]:
                        raise _ViewerLeft()
                    st["launched"], leaving = False, None  # our own close, although the TV's answer to it was lost
                    self._saved(st)
                try:
                    body = await self._relay.current()
                except RelayError:
                    body = None  # tolerated until the deadline
                state = body["state"] if body is not None else None
                if state == "idle":
                    raise _Failed("stream_stopped")
                if body is not None and body.get("streamId") != own:
                    raise _Failed("stream_replaced")
                if state == "failed":
                    raise _Failed("stream_failed", body.get("error"))
                waits = body is not None and body.get("waitingFor") == "browser"
                if body is not None:
                    st["waitingFor"] = "browser" if waits else None
                if waits:
                    st["late"] = True
                    if leaving is not None and self._clock() >= close_at:  # the starting screen would stay for minutes
                        close_at = self._clock() + self._monitor_interval
                        if await self._close_for_wait(st, tv):
                            leaving.cancel()
                            await asyncio.gather(leaving, return_exceptions=True)
                            leaving = None
                if state == "ready":
                    if tv is not None:
                        return tv, body.get("playlistUrl")
                    deadline = self._clock() + self._ready_timeout  # a slow TV does not use up the stream's time
                elif self._clock() >= deadline:
                    raise _Failed("stream_timeout", stop=True)
                if tv is None:
                    await asyncio.wait({tv_ready}, timeout=self._poll_interval)
                else:
                    await asyncio.sleep(self._poll_interval)
        finally:
            if leaving is not None:
                leaving.cancel()
                await asyncio.gather(leaving, return_exceptions=True)

    async def _close_for_wait(self, st: dict, tv: TvConfig) -> bool:
        """Takes the starting screen off the TV. Awaited, so that it cannot end what a later launch opens.
        False: the TV did not do it, so its player is still ours and goes on when the stream is ready."""
        if not await self._end_quietly(tv, st):
            return False
        st["launched"], st["leftOpen"] = False, None
        self._saved(st)
        return True

    def _check_lifetime(self, st: dict) -> None:
        """A resume past the cast's lifetime stops before any new stream or launch, releasing its own stream."""
        if self._expired(st) or st["source"] is None:
            raise _Failed("cast_expired", stop=st["streamId"] is not None)

    async def _wake(self, st: dict, tv: TvConfig) -> None:
        st["phase"] = "waking_tv"
        await self._tv_call(st, self._tv.wake(tv), "tv_wake_failed")

    async def _tv_call(self, st: dict, awaitable: Any, command_code: str) -> TvCheck:
        try:
            return await asyncio.wait_for(awaitable, self._tv_timeout)
        except TvNeedsPairing:
            raise self._tv_failure(st, "tv_needs_pairing")
        except (TimeoutError, TvUnreachable):
            raise self._tv_failure(st, "tv_unreachable")
        except TvWakeRefused:
            raise self._tv_failure(st, "tv_wake_refused")
        except TvAppClosed:
            raise self._tv_failure(st, "tv_app_closed")
        except TvCommandFailed:
            raise self._tv_failure(st, command_code)

    async def _move_run(self, st: dict, old: TvConfig, target: TvConfig) -> None:
        moved = False
        try:
            async with self._control:
                try:
                    moved = await self._move_steps(st, target)
                except _MoveFailed as failure:
                    self._move_failed(st, target, failure.code)
                except Exception:
                    self._move_failed(st, target, "internal")
        except asyncio.CancelledError:
            self._cancelled(st)
            raise
        finally:
            st["moveTarget"] = None
        if not moved and st is self._state and st["phase"] == "playing":
            self._start_monitor(st, old)  # the monitor stopped when the move began; the cast still plays on the old TV
        if moved:
            # Outside the lock and best effort: the cast already plays on the new TV.
            try:
                await asyncio.wait_for(self._tv.home(old), self._tv_timeout)
            except Exception:
                log.warning("cast tv=%s home_failed", old.id)

    async def _move_steps(self, st: dict, target: TvConfig) -> bool:
        if needs_airplay(target):
            raise _MoveFailed("tv_needs_pairing")
        try:
            body = await self._relay.current()
        except RelayError as err:
            raise _MoveFailed(err.code)
        if body["state"] == "idle" or body.get("streamId") != st["streamId"]:
            self._end(st)  # the stream is no longer this cast's
            return False
        if body["state"] != "ready" or not _playlist_ok(body.get("playlistUrl")):
            raise _MoveFailed("stream_not_ready")
        playlist = body["playlistUrl"]

        try:
            check = await self._move_call(self._check_tv(target), "tv_unknown")
        except _MoveFailed as failure:
            found = await self._find_tv(st, target, failure.code)
            if found is None:
                raise
            target = found
            check = await self._move_call(self._check_tv(target), "tv_unknown")
        if check.state is TvState.ASLEEP:
            await self._move_call(self._tv.wake(target), "tv_wake_failed")
            check = await self._move_call(self._check_tv(target), "tv_unknown")
        if check.state is not TvState.IDLE:
            raise _MoveFailed(_NOT_LAUNCHED[check.state])

        if not await self._clients_applied():
            raise _MoveFailed("clients_not_applied")
        check = await self._move_call(self._launch(target, playlist), "launch_failed")
        if check.state is TvState.ASLEEP:
            await self._move_call(self._tv.wake(target), "tv_wake_failed")
            check = await self._move_call(self._launch(target, playlist), "launch_failed")
        if check.state is not TvState.IDLE:
            raise _MoveFailed(_NOT_LAUNCHED[check.state])

        log.info("cast tv=%s phase=playing moved_from=%s", target.id, st["tv"]["id"])
        st["tv"] = {"id": target.id, "name": target.name, "kind": target.kind}
        st["phase"] = "playing"
        st["moveError"] = None
        st["playlist"] = playlist
        self._saved(st)
        self._start_monitor(st, target)
        return True

    async def _check_tv(self, tv: TvConfig) -> TvCheck:
        """The TV's state, only if the device at the address is that TV."""
        check = await self._tv.check(tv)
        if self._finder is not None:
            if not await self._finder.confirm(tv):
                raise TvUnreachable("another device answers there")
            self._finder.learn(tv)
        return check

    async def _end_own(self, tv: TvConfig) -> None:
        if self._finder is None or await self._finder.confirm(tv):  # another TV may be playing at this address
            await self._tv.end(tv)

    async def _launch(self, tv: TvConfig, playlist: str) -> TvCheck:
        if self._finder is not None and not await self._finder.confirm(tv):
            raise TvUnreachable("another device answers there")
        return await self._tv.launch_if_idle(tv, playlist)

    async def _replay(self, tv: TvConfig, playlist: str) -> None:
        if self._finder is not None and not await self._finder.confirm(tv):
            raise TvUnreachable("another device answers there")
        await self._tv.replay(tv, playlist)

    async def _find_tv(self, st: dict, tv: TvConfig, code: str) -> TvConfig | None:
        """Looks for a TV that did not answer, or whose address another device has now."""
        if self._finder is None or not (code == "tv_unreachable" or (code == "tv_needs_pairing" and devices.of(tv).search_unpaired)):
            return None
        st["finding"] = tv.name
        try:
            found = await self._finder.locate(tv)
        except Exception:
            log.info("cast tv=%s find=failed", tv.id)
            found = None
        finally:
            st["finding"] = None
        if found is not None:
            st["found"] = tv.name
            st["found_at"] = self._clock()
        return found

    async def _move_call(self, awaitable: Any, command_code: str) -> TvCheck:
        try:
            return await asyncio.wait_for(awaitable, self._tv_timeout)
        except TvNeedsPairing:
            raise _MoveFailed("tv_needs_pairing")
        except (TimeoutError, TvUnreachable):
            raise _MoveFailed("tv_unreachable")
        except TvWakeRefused:
            raise _MoveFailed("tv_wake_refused")
        except TvAppClosed:
            raise _MoveFailed("tv_app_closed")
        except TvCommandFailed:
            raise _MoveFailed(command_code)

    def _move_failed(self, st: dict, target: TvConfig, code: str) -> None:
        st["phase"] = "playing"
        st["moveError"] = {"code": code, "message": MESSAGES[code].replace("<TV>", target.name)}
        log.info("cast tv=%s move_failed code=%s", st["tv"]["id"], code)

    @staticmethod
    def _tv_failure(st: dict, code: str) -> _Failed:
        # Every TV failure after the relay start releases the job's own stream.
        return _Failed(code, stop=st["streamId"] is not None)

    @staticmethod
    def _error(st: dict, code: str, detail: Any = None) -> dict:
        message = MESSAGES[code]
        if st["tv"] is not None:
            message = message.replace("<TV>", st["tv"]["name"])
        if code == "stream_failed" and isinstance(detail, str) and detail in STREAM_ERRORS:
            message += " " + STREAM_ERRORS[detail]
        return {"code": code, "message": message}

    def _fail(self, st: dict, code: str, detail: Any = None) -> None:
        st["phase"] = "failed"
        st["source"] = None
        st["error"] = self._error(st, code, detail)
        tv_id = st["tv"]["id"] if st["tv"] is not None else "-"
        if code == "internal":
            log.error("cast tv=%s phase=failed code=%s", tv_id, code)
        else:
            log.info("cast tv=%s phase=failed code=%s", tv_id, code)
        self._saved(st)

    async def _stop_own(self, st: dict) -> None:
        own = st["streamId"]
        if own is None or st["stopped"]:  # each stream is stopped at most once
            return
        st["stopped"] = True
        await self._stop_id(own)

    async def _stop_id(self, own: str) -> None:
        try:
            await self._relay.stop(own)
        except RelayError as err:
            log.warning("cleanup code=%s", err.code)
