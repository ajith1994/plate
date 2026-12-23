// Plate's local copy: every task is stored in the browser and all buttons work
// on that copy. sync() exchanges changes with the server whenever it answers.
//
//   base    tasks as the server last sent them
//   outbox  changes made here that the server hasn't confirmed yet
//   queue   sentences waiting to be read by the language model
//
// What you see is always base + outbox, so a change shows at once and simply
// stays when the server confirms it. The server side is server/sync.py.
"use strict";

const Local = (() => {
  let db = null, channel = null;
  let base = new Map(), outbox = [], queue = [], meta = {};
  let view = new Map(), lastAt = 0;
  // One at a time: a reload must never read the disk halfway through a save.
  let last = Promise.resolve();
  const inTurn = fn => (last = last.then(fn, fn));
  const unsaved = {outbox: new Set(), queue: new Set()};   // still being written to disk

  // ---------- IndexedDB, the browser's built-in database ----------
  const done = req => new Promise((ok, no) => {
    req.onsuccess = () => ok(req.result); req.onerror = () => no(req.error);
  });
  async function open(userId) {
    try {
      const req = indexedDB.open("plate-user-" + userId, 1);
      req.onupgradeneeded = () => {
        req.result.createObjectStore("tasks", {keyPath: "uid"});
        req.result.createObjectStore("outbox", {keyPath: "id"});
        req.result.createObjectStore("queue", {keyPath: "id"});
        req.result.createObjectStore("meta");
      };
      db = await done(req);
    } catch (e) {   // e.g. private browsing: works, but forgets on closing
      console.warn("No local storage, Plate won't work offline", e); db = null;
    }
    channel = window.BroadcastChannel ? new BroadcastChannel("plate-user-" + userId) : null;
    if (channel) channel.onmessage = async () => { await load(); onChange(); };
    if (navigator.storage?.persist) navigator.storage.persist().catch(() => {});
    base = new Map(); outbox = []; queue = []; meta = {};
    await load();
  }
  const load = () => inTurn(async () => {
    if (db) {
      const tx = db.transaction(["tasks", "outbox", "queue", "meta"]);
      const all = n => done(tx.objectStore(n).getAll());
      const [t, o, q, m, k] = await Promise.all([all("tasks"), all("outbox"), all("queue"),
        all("meta"), done(tx.objectStore("meta").getAllKeys())]);
      base = new Map(t.map(x => [x.uid, x]));
      const with_ = (saved, key, name) => saved.concat(
        [...unsaved[name]].filter(x => !saved.some(y => y[key] === x[key])));
      outbox = with_(o, "id", "outbox").sort((a, b) => a.at - b.at);
      queue = with_(q, "id", "queue").sort((a, b) => a.typed_at - b.typed_at);
      meta = Object.fromEntries(k.map((key, i) => [key, m[i]]));
    }
    rebuild();
  });
  // write(stores, fn): run fn(store...) in one transaction = all or nothing.
  async function write(names, fn) {
    if (!db) return;
    const tx = db.transaction(names, "readwrite");
    fn(...names.map(n => tx.objectStore(n)));
    await new Promise((ok, no) => {
      tx.oncomplete = ok; tx.onerror = tx.onabort = () => no(tx.error);
    });
    channel?.postMessage(1);   // other open tabs reload their copy
  }
  function rebuild() {
    view = new Map([...base].map(([uid, t]) => [uid, t]));
    for (const c of outbox) {
      const t = view.get(c.uid) || (c.create ? {uid: c.uid, status: "open", priority: "medium",
        notes: "", checklist: [], due_at: null, created_at: c.at, reminded_count: 0} : null);
      // newTime: the server's reminder count no longer applies to this task.
      if (t) view.set(c.uid, {...t, ...c.fields, updated_at: c.at, waiting: true,
        newTime: t.newTime || !!c.create || "due_at" in c.fields || "status" in c.fields});
    }
  }

  // ---------- changing things ----------
  function newId() {
    if (crypto.randomUUID) return crypto.randomUUID();
    const b = crypto.getRandomValues(new Uint8Array(16));   // plain http pages
    b[6] = b[6] & 15 | 64; b[8] = b[8] & 63 | 128;
    return [...b].map((x, i) => ([4, 6, 8, 10].includes(i) ? "-" : "") +
                                x.toString(16).padStart(2, "0")).join("");
  }
  async function change(uid, fields, create = false) {
    lastAt = Math.max(Date.now(), lastAt + 1, (outbox.at(-1)?.at || 0) + 1);
    const c = {id: newId(), uid, at: lastAt, fields: structuredClone(fields)};
    if (create) c.create = true;
    outbox.push(c); unsaved.outbox.add(c); rebuild();
    try { await write(["outbox"], s => s.put(c)); } finally { unsaved.outbox.delete(c); }
  }
  function setMeta(key, value) {
    meta[key] = value;
    return inTurn(() => { meta[key] = value; return write(["meta"], s => s.put(value, key)); });
  }
  async function putQueue(item) {
    queue = queue.filter(q => q.id !== item.id).concat(item)
                 .sort((a, b) => a.typed_at - b.typed_at);
    unsaved.queue.add(item);
    try { await write(["queue"], s => s.put(item)); } finally { unsaved.queue.delete(item); }
  }
  const dropQueue = id => inTurn(async () => {
    queue = queue.filter(q => q.id !== id);
    await write(["queue"], s => s.delete(id));
  });
  const applySync = (sent, r) => inTurn(async () => {
    const sentIds = new Set(sent.map(c => c.id));
    outbox = outbox.filter(c => !sentIds.has(c.id));
    if (r.reset) base = new Map();
    for (const t of r.tasks) base.set(t.uid, t);
    const facts = {cursor: r.cursor, timezone: r.timezone, settings: r.settings};
    Object.assign(meta, facts);
    rebuild();
    await write(["tasks", "outbox", "meta"], (tasks, out, m) => {
      if (r.reset) tasks.clear();
      for (const t of r.tasks) tasks.put(t);
      for (const id of sentIds) out.delete(id);
      for (const [k, v] of Object.entries(facts)) m.put(v, k);
    });
  });
  async function destroy() {
    const name = db?.name;
    db?.close(); db = null; channel?.close(); channel = null;
    base = new Map(); outbox = []; queue = []; meta = {}; rebuild();
    if (name) await new Promise(ok => {
      const r = indexedDB.deleteDatabase(name); r.onsuccess = r.onerror = r.onblocked = ok;
    });
  }
  let onChange = () => {};
  return {
    open, load, change, setMeta, putQueue, dropQueue, applySync, destroy, newId,
    task: uid => view.get(uid), tasks: () => [...view.values()],
    get outbox() { return outbox; }, get queue() { return queue; }, get meta() { return meta; },
    get waiting() { return outbox.length + queue.length; },
    set onChange(fn) { onChange = fn; },
  };
})();

// ---------- times ----------
// Due times are shown in the SERVER's timezone, like everywhere else in Plate,
// even when the phone is in another one.
const Clock = (() => {
  let fmt = null, fmtZone = null;
  const pad = n => String(n).padStart(2, "0");
  function wall(ms) {   // milliseconds -> {date: "2026-07-04", time: "15:00", ...}
    const zone = Local.meta.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (zone !== fmtZone) {
      fmtZone = zone;
      fmt = new Intl.DateTimeFormat("en-GB", {timeZone: zone, hourCycle: "h23",
        year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"});
    }
    const p = Object.fromEntries(fmt.formatToParts(new Date(ms)).map(x => [x.type, x.value]));
    return {date: `${p.year}-${p.month}-${p.day}`, time: `${p.hour}:${p.minute}`,
            hour: +p.hour, minute: +p.minute, day: +p.day};
  }
  const asUtc = w => Date.parse(`${w.date}T${w.time}:00Z`);
  function fromWall(date, time) {   // the reverse: find the moment showing that time
    const want = Date.parse(`${date}T${time}:00Z`);
    let ms = want;
    for (let i = 0; i < 3; i++) ms += want - asUtc(wall(ms));
    return ms;
  }
  const iso = ms => new Date(ms).toISOString().replace("Z", "+00:00");
  function addDays(date, n) {
    return new Date(Date.parse(date + "T12:00:00Z") + n * 86400000).toISOString().slice(0, 10);
  }
  function label(due) {   // same wording as messages.format_due on the server
    if (!due) return "no due date";
    const w = wall(Date.parse(due)), today = wall(Date.now()).date;
    if (w.date === today) return "today " + w.time;
    if (w.date === addDays(today, 1)) return "tomorrow " + w.time;
    const d = new Date(w.date + "T12:00:00Z").toUTCString();   // "Mon, 06 Jul 2026 ..."
    return `${d.slice(0, 3)} ${d.slice(5, 11)} ${w.time}`;
  }
  const fields = t => ({title: t.title, ...(t.due_at ? wall(Date.parse(t.due_at)) : {})});
  return {wall, fields, fromWall, iso, addDays, label, pad};
})();

// ---------- the "Title @ 2026-07-04 15:00" line (confirm.py has the same rules) ----------
function toLine(t) {
  if (!t.due_at) return t.title;
  const w = Clock.wall(Date.parse(t.due_at));
  return `${t.title} @ ${w.date} ${w.time}`;
}
function parseLine(line) {
  const at = line.lastIndexOf("@");
  const title = (at < 0 ? line : line.slice(0, at)).trim();
  const when = at < 0 ? "" : line.slice(at + 1).trim();
  if (!title) throw new Error("The title can't be empty");
  if (!when) return {title, due_at: null};
  const m = /^(?:(\d{4}-\d\d-\d\d)(?:[ T]|$))?(?:(\d{1,2}):([0-5]\d))?$/.exec(when);
  const date = m && (m[1] || Clock.wall(Date.now()).date);
  const real = m && !isNaN(Date.parse(date + "T00:00:00Z")) && +(m[2] || 0) < 24
    && Clock.addDays(date, 0) === date;   // no 31 February
  if (!real) throw new Error(`Couldn't read '${when}' — use YYYY-MM-DD HH:MM or HH:MM`);
  const time = Clock.pad(m[2] || 0) + ":" + (m[3] || "00");
  return {title, due_at: Clock.iso(Clock.fromWall(date, time))};
}

// ---------- the lists the page shows ----------
const Lists = (() => {
  const isOpen = t => t.status === "open" || t.status === "snoozed";
  const due = t => t.due_at ? Date.parse(t.due_at) : Infinity;
  function shown(t) {
    const w = t.due_at ? Clock.wall(due(t)) : {};
    return {...t, ...w, id: t.uid, checklist: structuredClone(t.checklist || []),
            due_label: Clock.label(t.due_at), overdue: isOpen(t) && due(t) < Date.now(),
            editable: toLine(t)};
  }
  function filter(name) {
    const all = Local.tasks(), today = Clock.wall(Date.now()).date;
    const open = all.filter(isOpen).sort((a, b) =>
      due(a) === due(b) ? a.created_at - b.created_at : due(a) - due(b));
    const recent = (list, n) => list.sort((a, b) => b.updated_at - a.updated_at).slice(0, n);
    const pick = {
      today: () => open.filter(t => !t.due_at || Clock.wall(due(t)).date <= today),
      overdue: () => open.filter(t => due(t) < Date.now()),
      done: () => recent(all.filter(t => t.status === "done"), 100),
      dismissed: () => recent(all.filter(t => t.status === "cancelled"), 100),
      everything: () => recent(all, 200),
      all: () => open,
    }[name];
    return pick().map(shown);
  }
  // Tasks due from one date up to (not including) another, any status.
  function between(from, to) {
    return Local.tasks().filter(t => t.due_at).sort((a, b) => due(a) - due(b)).map(shown)
                .filter(t => t.date >= from && t.date < to);
  }
  return {filter, between, isOpen, dateless: () => filter("all").filter(t => !t.due_at)};
})();

// ---------- reminders while the server is out of reach ----------
// The same rules as due_reminders in scheduler.py. Works while the page is open.
const Reminders = (() => {
  let offlineSince = null, offlineUntil = 0;
  function inWindow(s) {
    const now = Clock.wall(Date.now()).time, from = s.notify_from, until = s.notify_until;
    if (from === until) return true;
    return from < until ? from <= now && now < until : now >= from || now < until;
  }
  function check(notify) {
    const s = Local.meta.settings;
    if (!s || !inWindow(s)) return;
    const fired = Local.meta.fired || {}, now = Date.now();
    let changed = false;
    for (const t of Local.tasks()) {
      if (!Lists.isOpen(t) || !t.due_at) continue;
      if (Date.parse(t.due_at) - s.remind_lead_minutes * 60000 > now) continue;
      const f = fired[t.uid]?.due === t.due_at ? fired[t.uid]
        : t.newTime ? {count: 0} : {count: t.reminded_count, last: t.last_reminded_at};
      if (f.count > s.reremind_max) continue;
      if (f.count && now - f.last < s.reremind_minutes * 60000) continue;
      fired[t.uid] = {due: t.due_at, count: f.count + 1, last: now};
      changed = true;
      notify("Reminder", `${t.title} — ${Clock.label(t.due_at)}`);
    }
    if (changed) Local.setMeta("fired", fired);
  }
  function wentOffline() { offlineSince ??= Date.now(); }
  function cameBack() { if (offlineSince) { offlineUntil = Date.now(); offlineSince = null; } }
  // After being offline the server sends what we missed. Skip tasks that are
  // finished, reminders this page already gave, and all but the last per task.
  function worthShowing(list) {
    const fired = Local.meta.fired || {}, last = {};
    for (const n of list) if (n.task_uid) last[n.task_uid] = n;
    return list.filter(n => {
      if (!n.task_uid || n.title === "Auto-confirmed") return true;
      const t = Local.task(n.task_uid);
      if (last[n.task_uid] !== n || (t && !Lists.isOpen(t))) return false;
      return !(fired[n.task_uid] && n.created_at < offlineUntil);
    });
  }
  return {check, wentOffline, cameBack, worthShowing};
})();
