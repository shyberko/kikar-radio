function decode(s) {
  return String(s || "")
    .replace(/&amp;/g, "&")
    .replace(/&quot;/g, '"')
    .replace(/&#0?39;|&apos;/g, "'")
    .replace(/\\u0026/g, "&");
}

function walk(node, acc) {
  if (!node || typeof node !== "object") return;
  if (Array.isArray(node)) {
    for (const x of node) walk(x, acc);
    return;
  }
  const type = node["@type"];
  const types = Array.isArray(type) ? type : [type];
  if (types.includes("VideoObject") || types.includes("AudioObject")) {
    const url = typeof node.contentUrl === "string" ? node.contentUrl : "";
    if (url.includes("/play_480p.mp4")) acc.mediaUrl = url;
    if (node.duration && !acc.durationIso) acc.durationIso = String(node.duration);
    const thumb = node.thumbnailUrl;
    if (thumb && !acc.poster) acc.poster = Array.isArray(thumb) ? thumb[0] : thumb;
  }
  if (typeof node.articleSection === "string" && !acc.section) acc.section = node.articleSection;
  if (typeof node.headline === "string" && !acc.headline) acc.headline = node.headline;
  for (const v of Object.values(node)) walk(v, acc);
}

export function extractMedia(html) {
  const acc = { mediaUrl: null, durationIso: null, poster: null, section: null, headline: null };
  const re = /<script[^>]*type=["']application\/ld\+json["'][^>]*>([\s\S]*?)<\/script>/gi;
  let m;
  while ((m = re.exec(html))) {
    try {
      walk(JSON.parse(m[1].trim()), acc);
    } catch {
      /* next block */
    }
  }
  if (!acc.mediaUrl) {
    const found = html.match(/https:\/\/stream\.kikar\.co\.il\/[0-9a-fA-F-]{36}\/play_480p\.mp4/);
    if (found) acc.mediaUrl = found[0];
  }
  // No stream video: use the article's own MP3 player (audios.kikar.co.il), not related audio.
  if (!acc.mediaUrl) {
    const audio = extractArticleAudio(html);
    if (audio.mediaUrl) {
      acc.mediaUrl = audio.mediaUrl;
      if (!acc.durationIso && audio.durationIso) acc.durationIso = audio.durationIso;
    }
  }
  if (acc.mediaUrl) acc.mediaUrl = decode(acc.mediaUrl);
  if (typeof acc.poster === "string") acc.poster = decode(acc.poster);
  return acc;
}

/**
 * The article body runs from the <h1> to the article-end marker. Audio players
 * outside it (related / recommended blocks) are ignored. The first player in the
 * body is the article's own; later ones are extra tracks embedded in the text.
 */
export function extractArticleAudio(html) {
  const text = String(html || "");
  const h1 = text.search(/<h1[\s>]/i);
  const from = h1 >= 0 ? h1 : 0;
  const endMarker = text.indexOf("data-ga-article-end", from);
  const body = text.slice(from, endMarker > from ? endMarker : text.length);
  const re = /<audio\b[^>]*>[\s\S]*?<source\b[^>]*\bsrc=["'](https:\/\/audios\.kikar\.co\.il\/[^"'\s]+\.mp3)["']/i;
  const m = body.match(re);
  if (!m) return { mediaUrl: null, durationIso: null };
  const mediaUrl = decode(m[1]);
  const d = mediaUrl.match(/__d(\d+)\.mp3$/i);
  const secs = d ? Number(d[1]) : 0;
  return { mediaUrl, durationIso: secs > 0 ? `PT${secs}S` : null };
}
