/**
 * Turn the hourly bulletin off. Partial playlist updates only. Safe to run again.
 * Playlists 1, 2, 3 and 5 are never written. Files stay on the server.
 * Does not print the API key.
 */

import path from "node:path";
import { DATA } from "./lib/paths.js";
import { readJson } from "./lib/io.js";
import { requireKey, listPlaylists, patchPlaylist, getFile, listDir, setManagedPlaylists } from "./lib/azura.js";
import { emptySystem, knownIdSet } from "./lib/playlists.js";
import { MANAGED_MARKER } from "../site/js/pure.js";

const FORBIDDEN = new Set([1, 2, 3, 5]);
const BULLETIN_ID = 6;
const BRIEFS_ID = 7;
const BASE = "https://radiocast.kikar.co.il/api";

function idsOf(media) {
  return (media?.playlists || []).map((pl) => Number(pl.id)).filter((id) => Number.isFinite(id));
}

function isBulletinFile(row) {
  const filePath = String(row.path || row.azuraPath || "").replace(/\\/g, "/");
  const title = String(row.title || row.text || "");
  return filePath.includes("kikar-auto/bulletins/") || /מבזק חדשות/.test(title);
}

async function readQueue(key) {
  let res;
  try {
    res = await fetch(`${BASE}/station/1/queue`, {
      headers: { Authorization: `Bearer ${key}`, Accept: "application/json" },
      signal: AbortSignal.timeout(20000),
    });
  } catch (err) {
    return { status: 0, error: String(err.message || err).slice(0, 120) };
  }
  if (!res.ok) return { status: res.status };
  const data = await res.json().catch(() => null);
  const rows = Array.isArray(data) ? data : [];
  const bulletin = rows.filter((row) => {
    const name = typeof row.playlist === "string" ? row.playlist : row.playlist?.name || "";
    const id = Number(row.playlist?.id);
    const title = row.song?.title || row.song?.text || "";
    return id === BULLETIN_ID || id === BRIEFS_ID || /מבזק/.test(name) || /מבזק חדשות/.test(title);
  }).length;
  return { status: 200, length: rows.length, bulletin };
}

async function nowPlaying() {
  const res = await fetch(`${BASE}/nowplaying/1`, { signal: AbortSignal.timeout(20000) });
  if (!res.ok) return { status: res.status };
  const data = await res.json();
  const current = data.now_playing || {};
  const next = data.playing_next || {};
  const name = (row) => (typeof row.playlist === "string" ? row.playlist : row.playlist?.name || "");
  const title = (row) => row.song?.title || row.song?.text || "";
  return {
    status: 200,
    title: title(current).slice(0, 140),
    playlist: name(current).slice(0, 80),
    nextTitle: title(next).slice(0, 140),
    nextPlaylist: name(next).slice(0, 80),
  };
}

async function collectFiles(key) {
  const found = new Map();
  const add = (fileId, hint) => {
    const id = Number(fileId);
    if (!id) return;
    if (!found.has(id)) found.set(id, hint || {});
  };
  const status = readJson(path.join(DATA, "status/bulletin.json"), {});
  for (const row of [...(status.history || []), status.active].filter(Boolean)) add(row.fileId, row);
  for (const dir of ["kikar-auto/bulletins", "kikar-auto/bulletins/expired"]) {
    let rows = [];
    try {
      rows = await listDir(key, dir);
    } catch (err) {
      console.log(JSON.stringify({ list: dir, error: String(err.message || err).slice(0, 140) }));
      continue;
    }
    for (const row of rows) {
      const media = row.media || row;
      add(media.id || row.id, { path: row.path || media.path || "", title: media.title || row.text || "" });
    }
  }
  return found;
}

async function detach(key, fileId, playlistId, managed) {
  if (FORBIDDEN.has(Number(playlistId))) {
    throw new Error("refusing to touch a protected playlist");
  }
  const media = await getFile(key, fileId);
  if (!media?.id) return { missing: true };
  const lists = idsOf(media);
  if (!lists.includes(Number(playlistId))) return { absent: true, title: media.title || "" };
  const desired = lists.filter((id) => id !== Number(playlistId) && managed.has(id) && !FORBIDDEN.has(id));
  if (desired.some((id) => FORBIDDEN.has(id))) throw new Error("refusing to assign a protected playlist");
  await setManagedPlaylists(key, fileId, desired, managed);
  const after = await getFile(key, fileId);
  if (!after?.id) throw new Error(`file ${fileId} disappeared`);
  if (idsOf(after).includes(Number(playlistId))) throw new Error(`file ${fileId} is still on playlist ${playlistId}`);
  const beforeProtected = lists.filter((id) => FORBIDDEN.has(id)).sort().join(",");
  const afterProtected = idsOf(after).filter((id) => FORBIDDEN.has(id)).sort().join(",");
  if (beforeProtected !== afterProtected) throw new Error(`protected membership changed for file ${fileId}`);
  return { title: String(media.title || media.path || "").slice(0, 140), path: String(media.path || "").slice(0, 140) };
}

export async function disableBulletins() {
  const key = requireKey();
  const system = readJson(path.join(DATA, "system.json"), emptySystem());
  const ads = readJson(path.join(DATA, "ads.json"), {});
  const managed = knownIdSet(system, ads);
  for (const id of FORBIDDEN) managed.delete(id);
  managed.add(BULLETIN_ID);

  const live = await listPlaylists(key);
  const playlist = (id) => live.find((row) => Number(row.id) === id);
  const pl6 = playlist(BULLETIN_ID);
  if (!pl6) throw new Error("playlist 6 is missing");
  if (FORBIDDEN.has(BULLETIN_ID)) throw new Error("refusing to modify a protected playlist");
  if (!String(pl6.name || "").includes("מבזק שעתי")) {
    throw new Error(`playlist 6 is ${String(pl6.name || "").slice(0, 80)}, not the hourly bulletin`);
  }

  await patchPlaylist(key, BULLETIN_ID, { is_enabled: false });

  const candidates = await collectFiles(key);
  const removed = [];
  for (const [fileId, hint] of candidates) {
    const media = await getFile(key, fileId).catch(() => null);
    if (!media?.id) continue;
    const lists = idsOf(media);
    if (!lists.includes(BULLETIN_ID)) continue;
    const result = await detach(key, fileId, BULLETIN_ID, managed);
    removed.push({ fileId, playlistId: BULLETIN_ID, title: result.title || hint.title || "", path: result.path || hint.path || "" });
  }

  const pl7 = playlist(BRIEFS_ID);
  const briefs = { id: BRIEFS_ID, present: !!pl7, disabled: false, reason: "" };
  if (pl7) {
    const description = String(pl7.description || "");
    const ours = description.includes(MANAGED_MARKER) && String(pl7.name || "").startsWith("כיכר אוטו");
    const onBriefs = [];
    for (const [fileId, hint] of candidates) {
      if (!isBulletinFile(hint) && !String(hint.path || "").includes("bulletins")) continue;
      const media = await getFile(key, fileId).catch(() => null);
      if (!media?.id || !idsOf(media).includes(BRIEFS_ID)) continue;
      if (!isBulletinFile({ ...hint, path: media.path, title: media.title })) continue;
      onBriefs.push({ fileId, media });
    }
    if (!ours) briefs.reason = "not managed by this system";
    else if (!onBriefs.length) briefs.reason = "no bulletin files";
    else {
      await patchPlaylist(key, BRIEFS_ID, { is_enabled: false });
      briefs.disabled = true;
      for (const row of onBriefs) {
        const result = await detach(key, row.fileId, BRIEFS_ID, managed);
        removed.push({ fileId: row.fileId, playlistId: BRIEFS_ID, title: result.title || "", path: result.path || "" });
      }
    }
    briefs.name = pl7.name;
    briefs.ours = ours;
    briefs.bulletinFiles = onBriefs.length;
  } else {
    briefs.reason = "missing";
  }

  const after = await listPlaylists(key);
  const again = (id) => after.find((row) => Number(row.id) === id);
  const verify = [BULLETIN_ID, BRIEFS_ID, ...FORBIDDEN].map((id) => {
    const row = again(id);
    return row
      ? { id, name: row.name, is_enabled: row.is_enabled !== false, songs: Number(row.num_songs ?? 0) }
      : { id, missing: true };
  });
  const queue = await readQueue(key);
  const playing = await nowPlaying();
  const report = {
    disabled: verify.filter((row) => row.id === BULLETIN_ID || (row.id === BRIEFS_ID && briefs.disabled)),
    briefs,
    removed,
    verify,
    queue,
    playing,
  };
  console.log(JSON.stringify(report, null, 2));
  const bulletin = verify.find((row) => row.id === BULLETIN_ID);
  if (!bulletin || bulletin.is_enabled !== false) {
    throw new Error("playlist 6 is still enabled");
  }
  if (briefs.disabled) {
    const briefsRow = verify.find((row) => row.id === BRIEFS_ID);
    if (!briefsRow || briefsRow.is_enabled !== false) throw new Error("playlist 7 is still enabled");
  }
  return report;
}

if (process.argv[1] && path.resolve(process.argv[1]).endsWith(`${path.sep}disable-bulletins.js`)) {
  disableBulletins().catch((err) => {
    console.error(String(err.message || err).slice(0, 300));
    process.exit(1);
  });
}
