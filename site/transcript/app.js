const REPO = "shyberko/kikar-radio";
const BRANCH = "main";
const WORKFLOW = "transcribe.yml";
const RADIO_SETTINGS_KEY = "kikar-settings-v1";
const TOKEN_KEY = "kikar-transcript-token-v1";
const JOB_KEY = "kikar-transcript-job-v1";
const POLL_MS = 5000;

const $ = (sel) => document.querySelector(sel);

const state = {
  token: loadToken(),
  job: loadJob(),
  timer: null,
};

function loadToken() {
  const own = localStorage.getItem(TOKEN_KEY) || "";
  if (own) return own;
  try {
    const radio = JSON.parse(localStorage.getItem(RADIO_SETTINGS_KEY) || "{}");
    return radio.githubToken || "";
  } catch {
    return "";
  }
}

function saveToken(token) {
  state.token = token;
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
}

function loadJob() {
  try {
    return JSON.parse(localStorage.getItem(JOB_KEY) || "null");
  } catch {
    return null;
  }
}

function saveJob(job) {
  state.job = job;
  if (job) localStorage.setItem(JOB_KEY, JSON.stringify(job));
  else localStorage.removeItem(JOB_KEY);
}

function toast(message) {
  const el = $("#toast");
  el.hidden = false;
  el.textContent = message;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => {
    el.hidden = true;
  }, 2400);
}

function headers(json) {
  const h = {
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
  };
  if (state.token) h.Authorization = `Bearer ${state.token}`;
  if (json) h["Content-Type"] = "application/json";
  return h;
}

async function github(path, options = {}) {
  const res = await fetch(`https://api.github.com${path}`, {
    ...options,
    headers: { ...headers(Boolean(options.body)), ...(options.headers || {}) },
  });
  return res;
}

async function readRepoJson(path) {
  const res = await fetch(`https://raw.githubusercontent.com/${REPO}/${BRANCH}/${path}?t=${Date.now()}`);
  if (res.status === 404) return null;
  if (!res.ok) throw new Error("לא הצלחנו לקרוא את התמלול");
  return res.json();
}

function setStatus(text, detail = "", isError = false) {
  $("#status-card").hidden = false;
  $("#status-text").textContent = text;
  $("#status-text").classList.toggle("error", isError);
  $("#status-detail").textContent = detail;
}

function showTranscript(record) {
  $("#result-card").hidden = false;
  $("#result-title").textContent = record.title || "תמלול";
  const bits = [];
  if (record.durationSec) bits.push(`${Math.round(record.durationSec / 60)} דקות`);
  if (record.finishedAt) bits.push(new Date(record.finishedAt).toLocaleString("he-IL"));
  $("#result-meta").textContent = bits.join(" · ");
  $("#transcript").textContent = formatTranscript(record);
  $("#copy-btn").dataset.text = formatTranscript(record);
  $("#download-btn").dataset.name = `${record.id || "transcript"}.txt`;
}

function formatTranscript(record) {
  if (record.segments && record.segments.length) {
    return record.segments
      .map((seg) => `[${stamp(seg.start)}] ${seg.text}`)
      .join("\n");
  }
  return record.text || "";
}

function stamp(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function allowedUrl(raw) {
  let url;
  try {
    url = new URL(raw.trim());
  } catch {
    return false;
  }
  const host = url.hostname.toLowerCase();
  return host === "kikar.co.il" || host === "www.kikar.co.il" || host === "stream.kikar.co.il" || host === "audios.kikar.co.il";
}

function newJobId() {
  const rand = Math.random().toString(36).slice(2, 8);
  return `tx-${Date.now().toString(36)}-${rand}`;
}

async function dispatchJob(url, jobId) {
  const res = await github(`/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`, {
    method: "POST",
    body: JSON.stringify({
      ref: BRANCH,
      inputs: { url, job_id: jobId },
    }),
  });
  if (res.status === 204) return;
  let message = "לא הצלחנו להפעיל את התמלול";
  try {
    const data = await res.json();
    if (data.message) message = data.message;
  } catch {
    /* keep default */
  }
  if (res.status === 401 || res.status === 403) {
    message = "הטוקן לא מורשה להפעיל תהליכים. צריך Contents ו־Actions לכתיבה.";
  }
  if (res.status === 404) {
    message = "תהליך התמלול עדיין לא פורסם במאגר, או שהטוקן לא רואה אותו.";
  }
  throw new Error(message);
}

async function findRun(jobId) {
  const res = await github(`/repos/${REPO}/actions/workflows/${WORKFLOW}/runs?per_page=15`);
  if (!res.ok) return null;
  const data = await res.json();
  return (data.workflow_runs || []).find((run) => String(run.display_title || "").includes(jobId)) || null;
}

async function currentStep(runId) {
  const res = await github(`/repos/${REPO}/actions/runs/${runId}/jobs`);
  if (!res.ok) return "";
  const data = await res.json();
  const job = (data.jobs || [])[0];
  if (!job) return "";
  const step = (job.steps || []).find((item) => item.status === "in_progress");
  return step ? step.name : "";
}

function stepLabel(name) {
  if (!name) return "התמלול רץ ב־GitHub";
  if (name.includes("התקנה") || name.includes("מטמון") || name.includes("Set up") || name.includes("checkout")) {
    return "מכינים את סביבת התמלול";
  }
  if (name.includes("תמלול")) return "מורידים את הווידאו ומתמללים את הדיבור";
  if (name.includes("גיבוי") || name.includes("Whisper")) return "התמלול הראשי לא הצליח, מנסים מנוע גיבוי";
  if (name.includes("שמירת")) return "שומרים את התמלול במאגר";
  return name;
}

async function pollOnce() {
  const job = state.job;
  if (!job) return;
  const record = await readRepoJson(`data/transcripts/${job.id}.json`);
  if (record && record.status === "done") {
    stopPoll();
    saveJob(null);
    setStatus("התמלול מוכן");
    showTranscript(record);
    await renderHistory();
    $("#go-btn").disabled = false;
    return;
  }
  if (record && record.status === "error") {
    stopPoll();
    saveJob(null);
    setStatus(record.error || "התמלול נכשל", "", true);
    $("#go-btn").disabled = false;
    await renderHistory();
    return;
  }
  const run = await findRun(job.id);
  if (!run) {
    setStatus("הבקשה נשלחה", "ממתינים ש־GitHub יתחיל את התמלול");
    return;
  }
  if (run.status === "queued" || run.status === "waiting" || run.status === "pending") {
    setStatus("בתור", "יש תמלול אחר שרץ עכשיו, או שהמכונה עוד לא עלתה");
    return;
  }
  if (run.status === "in_progress") {
    const step = await currentStep(run.id);
    setStatus(stepLabel(step), "אפשר להשאיר את הדף פתוח. התמלול נשמר גם אם סוגרים אותו.");
    return;
  }
  if (run.conclusion && run.conclusion !== "success") {
    stopPoll();
    saveJob(null);
    setStatus("התמלול נכשל", "אפשר לנסות שוב. אם זה חוזר, בדקו את יומן התהליך ב־GitHub.", true);
    $("#go-btn").disabled = false;
  }
}

function stopPoll() {
  if (state.timer) {
    clearInterval(state.timer);
    state.timer = null;
  }
}

function startPoll() {
  stopPoll();
  pollOnce().catch((err) => setStatus(err.message || "הבדיקה נכשלה", "", true));
  state.timer = setInterval(() => {
    pollOnce().catch((err) => setStatus(err.message || "הבדיקה נכשלה", "", true));
  }, POLL_MS);
}

async function renderHistory() {
  const index = await readRepoJson("data/transcripts/index.json");
  const items = (index && index.items) || [];
  const list = $("#history");
  list.innerHTML = "";
  $("#history-empty").hidden = items.length > 0;
  for (const item of items) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    const title = item.title || item.sourceUrl || item.id;
    const when = item.finishedAt ? new Date(item.finishedAt).toLocaleString("he-IL") : "";
    const status = item.status === "error" ? "נכשל" : "מוכן";
    btn.innerHTML = `${escapeHtml(title)}<small>${escapeHtml([status, when].filter(Boolean).join(" · "))}</small>`;
    btn.addEventListener("click", async () => {
      const record = await readRepoJson(`data/transcripts/${item.id}.json`);
      if (!record) {
        toast("התמלול לא נמצא");
        return;
      }
      if (record.status === "error") {
        setStatus(record.error || "התמלול נכשל", "", true);
        return;
      }
      setStatus("תמלול שמור");
      showTranscript(record);
    });
    li.appendChild(btn);
    list.appendChild(li);
  }
}

function escapeHtml(value) {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function refreshTokenUi() {
  const has = Boolean(state.token);
  $("#token-status").textContent = has
    ? "הטוקן שמור בדפדפן הזה."
    : "עדיין אין טוקן. בלי טוקן אפשר לקרוא תמלולים קודמים, ואי אפשר להתחיל תמלול חדש.";
}

$("#token-btn").addEventListener("click", () => {
  $("#token-card").hidden = !$("#token-card").hidden;
  refreshTokenUi();
});

$("#token-save").addEventListener("click", () => {
  const token = $("#token-input").value.trim();
  if (!token) {
    toast("הדביקו טוקן");
    return;
  }
  saveToken(token);
  $("#token-input").value = "";
  refreshTokenUi();
  toast("הטוקן נשמר בדפדפן");
});

$("#token-clear").addEventListener("click", () => {
  saveToken("");
  refreshTokenUi();
  toast("הטוקן נמחק מהדפדפן");
});

$("#job-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const url = $("#url-input").value.trim();
  if (!allowedUrl(url)) {
    setStatus("הקישור לא נתמך", "הדביקו דף מכיכר או קובץ מדיה של כיכר.", true);
    return;
  }
  if (!state.token) {
    $("#token-card").hidden = false;
    refreshTokenUi();
    setStatus("חסר טוקן GitHub", "הזינו טוקן פעם אחת, והוא יישמר בדפדפן.", true);
    return;
  }
  const jobId = newJobId();
  $("#go-btn").disabled = true;
  $("#result-card").hidden = true;
  setStatus("שולחים את הבקשה");
  try {
    await dispatchJob(url, jobId);
    saveJob({ id: jobId, url, startedAt: Date.now() });
    startPoll();
  } catch (err) {
    $("#go-btn").disabled = false;
    setStatus(err.message || "השליחה נכשלה", "", true);
  }
});

$("#copy-btn").addEventListener("click", async () => {
  const text = $("#copy-btn").dataset.text || $("#transcript").textContent;
  try {
    await navigator.clipboard.writeText(text);
    toast("התמלול הועתק");
  } catch {
    toast("ההעתקה נכשלה");
  }
});

$("#download-btn").addEventListener("click", () => {
  const text = $("#transcript").textContent || "";
  const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = $("#download-btn").dataset.name || "transcript.txt";
  a.click();
  URL.revokeObjectURL(a.href);
});

refreshTokenUi();
if (!state.token) $("#token-card").hidden = false;
renderHistory().catch(() => {
  $("#history-empty").hidden = false;
});
if (state.job) {
  $("#go-btn").disabled = true;
  $("#url-input").value = state.job.url || "";
  setStatus("ממשיכים תמלול קודם");
  startPoll();
}
