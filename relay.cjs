const SEGMENT_LIMIT = 12;
const PLAYLIST_LIMIT = 6;

function makePlaylist(segments, duration) {
  const visible = segments.slice(-PLAYLIST_LIMIT);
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

module.exports = { makePlaylist, SEGMENT_LIMIT, PLAYLIST_LIMIT };
