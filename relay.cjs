const SEGMENT_LIMIT = 12; // recent segments a plugin, a held backlog and the replay check work with; not the playlist window
const PLAYLIST_SECONDS = 120; // an Apple TV refuses to pause a live stream with a short window: 60 s refused, 90 s accepted
const PLAYLIST_MIN = 6;
const OLDER_LIMIT = 6; // held but no longer listed, for a player that read the previous playlist

// Index of the oldest listed segment. It never moves back: a new segment only adds to the seconds after it.
function playlistStart(segments, duration) {
  let start = segments.length;
  for (let seconds = 0; start > 0 && seconds < PLAYLIST_SECONDS;) seconds += segments[--start].duration ?? duration;
  if (segments[0]?.seq > 1) start = Math.max(start, OLDER_LIMIT); // some were dropped already, so the next to go must be unlisted
  return Math.max(0, Math.min(start, segments.length - PLAYLIST_MIN));
}

function makePlaylist(segments, duration) {
  const visible = segments.slice(playlistStart(segments, duration));
  const first = visible[0]?.seq || 1;
  const target = visible.length ? Math.ceil(Math.max(1, ...visible.map(segment => segment.duration ?? duration))) : Math.ceil(duration);
  const lines = ['#EXTM3U', '#EXT-X-VERSION:3', `#EXT-X-TARGETDURATION:${target}`, `#EXT-X-MEDIA-SEQUENCE:${first}`];
  if (visible[0]?.dsn !== undefined) lines.push(`#EXT-X-DISCONTINUITY-SEQUENCE:${visible[0].dsn - (visible[0].discontinuity ? 1 : 0)}`);
  for (const segment of visible) {
    if (segment.discontinuity) lines.push('#EXT-X-DISCONTINUITY');
    lines.push(`#EXTINF:${(segment.duration ?? duration).toFixed(3)},`, `${segment.seq}.ts`);
  }
  return [...lines, ''].join('\n');
}

module.exports = { makePlaylist, playlistStart, SEGMENT_LIMIT, OLDER_LIMIT };
