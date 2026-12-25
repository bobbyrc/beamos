const SEGMENT_LIMIT = 12; // recent segments a plugin, a held backlog and the replay check work with; not the playlist window
const PLAYLIST_SECONDS = 120; // an Apple TV refuses to pause a live stream with a short window: 60 s refused, 90 s accepted
const LONGEST_SECONDS = 1800; // the window of a chosen buffer size, if its memory holds that much
const PLAYLIST_MIN = 6;
const OLDER_LIMIT = 6; // held but no longer listed, for a player that read the previous playlist

const MiB = 1024 * 1024;

// The sizes, in MB, that a machine or container with this many bytes of memory allows. A browser may share the memory.
function bufferSizes(memory) {
  const mb = memory / MiB;
  const automatic = Math.floor(Math.min(1024, Math.max(128, mb / 8)));
  return { automatic, min: 64, max: Math.max(automatic, Math.floor(mb / 4)) };
}

// Index of the oldest listed segment. It never moves back: a new segment only adds to the seconds after it.
function playlistStart(segments, duration, window = PLAYLIST_SECONDS) {
  let start = segments.length;
  for (let seconds = 0; start > 0 && seconds < window;) seconds += segments[--start].duration ?? duration;
  const dropped = segments[0]?.seq > 1 && segments.length >= PLAYLIST_MIN; // then the next to go must be unlisted
  if (dropped) start = Math.max(start, OLDER_LIMIT);
  return Math.max(dropped ? 1 : 0, Math.min(start, segments.length - PLAYLIST_MIN));
}

// Drops the oldest segments until the rest fits limit.bytes and only OLDER_LIMIT are held before the listed limit.seconds.
// The PLAYLIST_MIN newest stay however large they are. Returns the bytes left.
function trim(segments, bytes, limit, duration) {
  while (segments.length > PLAYLIST_MIN && (bytes > limit.bytes || playlistStart(segments, duration, limit.seconds) > OLDER_LIMIT)) bytes -= segments.shift().bytes.length;
  return bytes;
}

const targetDuration = (listed, duration) => Math.ceil(listed.reduce((most, segment) => Math.max(most, segment.duration ?? duration), listed.length ? 1 : duration));

function makePlaylist(segments, duration, window) {
  const visible = segments.slice(playlistStart(segments, duration, window));
  const first = visible[0]?.seq || 1;
  const target = targetDuration(visible, duration);
  const lines = ['#EXTM3U', '#EXT-X-VERSION:3', `#EXT-X-TARGETDURATION:${target}`, `#EXT-X-MEDIA-SEQUENCE:${first}`];
  if (visible[0]?.dsn !== undefined) lines.push(`#EXT-X-DISCONTINUITY-SEQUENCE:${visible[0].dsn - (visible[0].discontinuity ? 1 : 0)}`);
  for (const segment of visible) {
    if (segment.discontinuity) lines.push('#EXT-X-DISCONTINUITY');
    lines.push(`#EXTINF:${(segment.duration ?? duration).toFixed(3)},`, `${segment.seq}.ts`);
  }
  return [...lines, ''].join('\n');
}

module.exports = { makePlaylist, playlistStart, targetDuration, trim, bufferSizes, MiB, SEGMENT_LIMIT, OLDER_LIMIT, PLAYLIST_SECONDS, LONGEST_SECONDS };
