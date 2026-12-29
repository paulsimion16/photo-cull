"use strict";

const $ = (id) => document.getElementById(id);
const MARK_NAMES = { yes: "Yes", maybe: "Maybe", no: "No" };
const TILE = 92;

const S = {
  gen: 0,
  root: "",
  photos: [],      // everything on the card
  heads: new Map(), // id -> {thumb, exif, orient, size}
  list: [],        // ids that pass the current filters, in order
  cur: null,       // id on screen
  dir: 1,          // the way the user is moving, to load ahead of them
  tab: "all",
  chosen: new Set(), // ids picked to go through
  raw: false,
  fine: false,     // the RAW of this photo at full quality, not the quick version
  corner: false,   // the corner mark is showing
  zoom: null,      // null = fit, otherwise screen pixels per photo pixel
  cx: 0.5, cy: 0.5, // centre of the zoomed view
  settled: true,
  undo: [],
  lost: false,
};

// ---- Talking to the app ---------------------------------------------------

async function api(name, body) {
  const res = await fetch("api/" + name, body === undefined ? {} : { method: "POST", body: JSON.stringify(body) });
  const reply = await res.json();
  if (!res.ok) throw Object.assign(new Error(reply.error || "Something went wrong"), { status: res.status });
  return reply;
}

// ---- Loading pictures -------------------------------------------------------
// The order here is what makes it feel instant: the photo on screen first, then
// the ones the user is about to reach. Anything no longer needed is dropped.

const cache = new Map();   // "preview:12" -> {bitmap, orientation} or {error}
const running = new Map(); // "preview:12" -> AbortController
let settleTimer = 0;

function wanted() {
  const pos = S.list.indexOf(S.cur);
  if (pos < 0) return [];
  const at = (n) => S.list[pos + n * S.dir];
  const raw = rawKind();
  const want = [["preview", S.cur], ["preview", at(1)], ["preview", at(2)]];
  if (S.raw) {
    for (let n = 0; n <= 2; n++) {
      // The next ones only once this one is there: they would slow it down. Never drop one half-way.
      if (running.has("quick:" + at(n)) || (S.settled && (!n || cache.has("quick:" + S.cur)))) want.push(["quick", at(n)]);
    }
  }
  if (S.settled && raw === "raw") want.push(["raw", S.cur]);
  if (S.settled && (!raw || S.zoom !== null)) want.push(["full", S.cur]);
  for (let n = 3; n <= 10; n++) want.push(["preview", at(n)]);
  want.push(["preview", at(-1)], ["preview", at(-2)], ["preview", at(-3)]);
  if (S.settled && !raw) want.push(["full", at(1)], ["full", at(2)]);
  return want
    .filter(([kind, id]) => id !== undefined && (!isRaw(kind) || S.photos[id].raw))
    .map(([kind, id]) => ({ kind, id, key: `${kind}:${id}` }));
}

const isRaw = (kind) => kind === "quick" || kind === "raw";

/** Which RAW picture to show, if any: the quick one, or all pixels ("raw"). Zooming in on
    a photo with only a small JPEG inside needs all of them. */
function rawKind() {
  if (!S.photos[S.cur]?.raw) return null;
  if (S.raw) return S.fine ? "raw" : "quick";
  return S.zoom !== null && S.heads.get(S.cur)?.soft ? "raw" : null;
}

function pump() {
  if (S.lost) return;
  const want = wanted();
  const keys = new Set(want.map((w) => w.key));

  for (const [key, ctrl] of running) {
    if (!keys.has(key)) { ctrl.abort(); running.delete(key); }
  }
  // Keep a little more than is wanted, so stepping back is instant as well.
  const pos = S.list.indexOf(S.cur);
  for (const [key, item] of cache) {
    if (keys.has(key)) continue;
    const [kind, id] = key.split(":");
    const reach = { preview: 24, quick: 4 }[kind] ?? 1;
    const other = S.list.indexOf(+id);
    if (other < 0 || Math.abs(other - pos) > reach) { item.bitmap?.close(); cache.delete(key); }
  }

  const busy = { fast: 0, raw: 0 };
  for (const key of running.keys()) busy[isRaw(key.split(":")[0]) ? "raw" : "fast"]++;
  for (const w of want) {
    const lane = isRaw(w.kind) ? "raw" : "fast";
    if (cache.has(w.key) || running.has(w.key) || busy[lane] >= (lane === "raw" ? 2 : 3)) continue;
    busy[lane]++;
    load(w);
  }
}

async function load({ kind, id, key }) {
  const ctrl = new AbortController();
  running.set(key, ctrl);
  let item;
  try {
    const res = await fetch(`img/${kind}/${S.gen}/${id}?at=${S.cur}`, { signal: ctrl.signal });
    if (!res.ok) {
      const { error } = await res.json();
      if (res.status === 410) return cardLost();
      if (res.status === 409) return;
      item = { error };
    } else {
      const orientation = +res.headers.get("X-Orientation") || 1;
      const bitmap = await createImageBitmap(await res.blob());
      if (ctrl.signal.aborted) return bitmap.close();
      item = { bitmap, orientation };
    }
  } catch (err) {
    if (ctrl.signal.aborted) return;
    item = { error: "This photo could not be shown" };
  } finally {
    if (running.get(key) === ctrl) running.delete(key);
  }
  cache.set(key, item);
  if (id === S.cur) draw();
  pump();
}

function dropPictures() {
  for (const ctrl of running.values()) ctrl.abort();
  running.clear();
  for (const item of cache.values()) item.bitmap?.close();
  cache.clear();
}

// ---- Drawing ----------------------------------------------------------------

const canvas = $("canvas");
const ctx = canvas.getContext("2d", { alpha: false });
let drawQueued = false;

function draw() {
  if (drawQueued) return;
  drawQueued = true;
  requestAnimationFrame(() => { drawQueued = false; paint(); });
}

const picture = (kind) => { const item = cache.get(`${kind}:${S.cur}`); return item?.bitmap ? item : null; };

/** Size of this picture in full-size photo pixels, the right way up. */
function photoSize(item) {
  const size = S.heads.get(S.cur)?.size;
  if (!item) return size || [3000, 2000];
  let { width: w, height: h } = item.bitmap;
  if (item.orientation >= 5) [w, h] = [h, w];
  // The JPEG can be cropped (1:1, 16:9) where the RAW is not, so keep each picture's own shape.
  const grow = size ? Math.min(Math.max(...size) / Math.max(w, h), Math.min(...size) / Math.min(w, h)) : 1;
  return [w * grow, h * grow];
}

/** What to draw now, and where. */
function geometry() {
  const raw = rawKind();
  const base = picture("preview") || picture("full") || picture("quick") || picture("raw");
  const g = place(base);
  g.needsFull = !base || Math.max(g.w, g.h) * g.scale > Math.max(base.bitmap.width, base.bitmap.height) * 1.02;
  const better = (raw && (picture(raw) || picture("quick"))) || (g.needsFull && picture("full"));
  return better && better !== base ? { ...place(better), needsFull: g.needsFull } : g;
}

function place(item) {
  const [w, h] = photoSize(item);
  const cw = canvas.width, ch = canvas.height;
  const fit = Math.min(cw / w, ch / h, 1);
  const scale = S.zoom ?? fit;
  const start = (view, size, centre) =>
    size * scale <= view ? (view - size * scale) / 2
      : Math.min(0, Math.max(view - size * scale, view / 2 - centre * size * scale));
  return { item, w, h, fit, scale, x: Math.round(start(cw, w, S.cx)), y: Math.round(start(ch, h, S.cy)) };
}

const TURNS = {
  1: () => [1, 0, 0, 1, 0, 0], 2: (w) => [-1, 0, 0, 1, w, 0],
  3: (w, h) => [-1, 0, 0, -1, w, h], 4: (w, h) => [1, 0, 0, -1, 0, h],
  5: () => [0, 1, 1, 0, 0, 0], 6: (w, h) => [0, 1, -1, 0, h, 0],
  7: (w, h) => [0, -1, -1, 0, h, w], 8: (w) => [0, -1, 1, 0, 0, w],
};

function paint() {
  const box = canvas.getBoundingClientRect();
  const cw = Math.round(box.width * devicePixelRatio), ch = Math.round(box.height * devicePixelRatio);
  if (canvas.width !== cw || canvas.height !== ch) { canvas.width = cw; canvas.height = ch; }
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.fillStyle = "#161616";
  ctx.fillRect(0, 0, cw, ch);
  canvas.classList.toggle("zoomed", S.zoom !== null);
  if (S.cur === null) { $("corner").hidden = true; return note(""); }

  const g = geometry(), { item } = g;

  if (item) {
    const { bitmap, orientation } = item;
    const { width: w, height: h } = bitmap;
    const k = (g.w * g.scale) / (orientation >= 5 ? h : w);
    ctx.imageSmoothingEnabled = k < 1 || (item !== picture("full") && item !== picture("raw"));
    ctx.imageSmoothingQuality = "high";
    ctx.setTransform(k, 0, 0, k, g.x, g.y);
    ctx.transform(...(TURNS[orientation] || TURNS[1])(w, h));
    ctx.drawImage(bitmap, 0, 0);
  }

  // The corner mark sits on the photo itself, or on the edge of the view when zoomed in.
  const { mark } = S.photos[S.cur], corner = $("corner");
  corner.hidden = !mark || !S.corner;
  corner.className = `corner ${mark || ""}`;
  corner.style.right = Math.max(0, cw - g.x - g.w * g.scale) / devicePixelRatio + "px";
  corner.style.top = Math.max(0, g.y) / devicePixelRatio + "px";
  if (mark) corner.querySelector("use").setAttribute("href", `#i-${mark}`);

  const error = (kind) => cache.get(`${kind}:${S.cur}`)?.error;
  const raw = rawKind();
  let text = "";
  if (raw && !picture(raw)) text = error(raw) ? `RAW: ${error(raw)}` : picture("quick") ? "Loading full quality…" : "Developing the RAW… showing the JPEG";
  else if (g.needsFull && !picture("full") && S.zoom !== null) text = error("full") || "Loading full size…";
  else if (!item) text = error("preview") || "";
  note(text);
}

function note(text) {
  $("note").textContent = text;
  $("note").hidden = !text;
}

// ---- Zoom and pan -------------------------------------------------------------
// Double-click zooms in on that spot and back out. Wheel or pinch zooms, drag moves.

let zoomAnim = 0;

/** Zoom so that the photo point (ax, ay), from 0 to 1, sits at the view point (px, py). */
function zoomAt(scale, ax, ay, px, py) {
  const g = geometry();
  if (scale <= g.fit) S.zoom = null;
  else {
    S.zoom = Math.min(Math.max(4, g.fit * 2), scale);
    S.cx = ax + (canvas.width / 2 - px) / (g.w * S.zoom);
    S.cy = ay + (canvas.height / 2 - py) / (g.h * S.zoom);
    keepInside();
  }
  pump();
  draw();
}

function photoPoint(px, py) {
  const g = geometry(), inside = (n) => Math.min(1, Math.max(0, n));
  return [inside((px - g.x) / (g.w * g.scale)), inside((py - g.y) / (g.h * g.scale))];
}

function zoomSmoothly(target, px, py) {
  cancelAnimationFrame(zoomAnim);
  const from = geometry().scale, spot = photoPoint(px, py), started = performance.now();
  const time = matchMedia("(prefers-reduced-motion: reduce)").matches ? 1 : 140;
  const frame = (now) => {
    const t = Math.min(1, Math.max(0, now - started) / time);
    zoomAt(from * (target / from) ** (1 - (1 - t) ** 3), ...spot, px, py);
    if (t < 1) zoomAnim = requestAnimationFrame(frame);
  };
  zoomAnim = requestAnimationFrame(frame);
}

function keepInside() {
  const g = geometry();
  const clamp = (c, view, size) => {
    const half = view / 2 / (size * g.scale);
    return half >= 0.5 ? 0.5 : Math.min(1 - half, Math.max(half, c));
  };
  S.cx = clamp(S.cx, canvas.width, g.w);
  S.cy = clamp(S.cy, canvas.height, g.h);
}

const fingers = new Map(); // pointers now down on the photo
let grip = null;           // where the current drag or pinch started

function takeGrip() {
  const points = [...fingers.values()];
  if (!points.length || S.cur === null) { grip = null; return; }
  const [x, y, spread] = middle(points);
  grip = { spread, scale: geometry().scale, spot: photoPoint(x, y) };
}

function middle(points) {
  const [a, b = a] = points;
  return [(a.x + b.x) / 2, (a.y + b.y) / 2, Math.hypot(a.x - b.x, a.y - b.y)];
}

const viewPoint = (e) => ({ x: e.offsetX * devicePixelRatio, y: e.offsetY * devicePixelRatio });

canvas.addEventListener("pointerdown", (e) => {
  if (e.button) return;
  cancelAnimationFrame(zoomAnim);
  canvas.setPointerCapture(e.pointerId);
  fingers.set(e.pointerId, viewPoint(e));
  takeGrip();
});
canvas.addEventListener("pointermove", (e) => {
  if (!fingers.has(e.pointerId)) return;
  fingers.set(e.pointerId, viewPoint(e));
  if (!grip || (S.zoom === null && fingers.size < 2)) return;
  canvas.classList.add("dragging");
  const [x, y, spread] = middle([...fingers.values()]);
  zoomAt(grip.spread ? grip.scale * (spread / grip.spread) : S.zoom, ...grip.spot, x, y);
});
for (const end of ["pointerup", "pointercancel"]) {
  canvas.addEventListener(end, (e) => {
    fingers.delete(e.pointerId);
    takeGrip();
    canvas.classList.remove("dragging");
  });
}
canvas.addEventListener("dblclick", (e) => {
  if (S.cur === null) return;
  const { x, y } = viewPoint(e), { fit } = geometry();
  zoomSmoothly(S.zoom === null ? Math.max(1, fit * 2) : fit, x, y);
});
canvas.addEventListener("wheel", (e) => {
  e.preventDefault();
  if (S.cur === null) return;
  cancelAnimationFrame(zoomAnim);
  const { x, y } = viewPoint(e);
  // A trackpad pinch arrives as a wheel with Ctrl held, in much smaller steps.
  zoomAt(geometry().scale * Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0022)), ...photoPoint(x, y), x, y);
}, { passive: false });
new ResizeObserver(() => { paint(); renderStrip(); }).observe($("stage"));

// ---- Which photos are shown -----------------------------------------------------

const inScope = (p) => S.chosen.has(p.id) && !($("hideImported").checked && p.imported);
const inTab = (p, tab = S.tab) => tab === "all" || (tab === "unmarked" ? !p.mark : p.mark === tab);

function refilter() {
  S.list = S.photos.filter((p) => inScope(p) && inTab(p)).map((p) => p.id);
  const count = (tab) => S.photos.reduce((n, p) => n + (inScope(p) && inTab(p, tab)), 0);
  $("tabs").replaceChildren(...[["all", "All"], ["unmarked", "Not marked"], ["yes", "Yes"], ["maybe", "Maybe"], ["no", "No"]].map(([tab, label]) => {
    const b = document.createElement("button");
    b.append(label, Object.assign(document.createElement("b"), { textContent: count(tab) }));
    b.setAttribute("aria-pressed", S.tab === tab);
    b.onclick = () => { S.tab = tab; refilter(); goNear(S.cur); };
    return b;
  }));
  const imported = S.photos.filter((p) => p.imported && S.chosen.has(p.id)).length;
  $("hideWrap").hidden = !imported;
  $("hideText").textContent = `Hide ${imported} already imported`;
  const yes = toImport().length;
  $("import").textContent = yes ? `Import ${yes} yes` : "Import";
  $("import").disabled = !S.photos.some((p) => inScope(p) && (p.mark === "yes" || p.mark === "maybe"));
  $("stripInner").style.width = S.list.length * TILE + "px";
}

/** Show this photo, or the closest one that passes the filters. */
function goNear(id) {
  if (!S.list.length) return show(null);
  if (id === null) return show(S.list[0]);
  show(S.list.includes(id) ? id : S.list.find((other) => other > id) ?? S.list.at(-1));
}

function show(id) {
  S.cur = id;
  S.zoom = null;
  S.fine = false;
  // Coming back to a marked photo shows its corner again. In the Yes, Maybe and No tabs it would say nothing new.
  showCorner(!!S.photos[id]?.mark && !MARK_NAMES[S.tab]);
  cancelAnimationFrame(zoomAnim);
  S.settled = false;
  clearTimeout(settleTimer);
  // While a key is held down only previews load. Full size starts once it stops.
  settleTimer = setTimeout(() => { S.settled = true; pump(); }, 110);
  pump();
  paint();
  renderInfo();
  scrollStrip();
}

function step(n) {
  const next = S.list[S.list.indexOf(S.cur) + n];
  if (next === undefined) return;
  S.dir = n;
  show(next);
}

function renderInfo() {
  const p = S.photos[S.cur];
  const pos = S.list.indexOf(S.cur);
  $("empty").hidden = !!p;
  if (!p) renderEmpty();
  $("name").textContent = p ? p.name : "";
  $("count").textContent = p ? `${pos + 1} of ${S.list.length}` : "";
  const e = S.heads.get(S.cur)?.exif || {};
  $("exif").textContent = p ? [e.shutter, e.aperture, e.iso && `ISO ${e.iso}`, e.focal, p.files.join(" + ")].filter(Boolean).join("   ") : "";
  document.querySelectorAll("[data-mark]").forEach((b) => {
    b.setAttribute("aria-pressed", !!p && p.mark === b.dataset.mark);
    b.disabled = !p;
  });
  $("controls").dataset.marked = p?.mark || "";
  $("tag").hidden = !p?.mark;
  $("tagText").textContent = MARK_NAMES[p?.mark] || "";
  if (p?.mark) $("tag").querySelector("use").setAttribute("href", `#i-${p.mark}`);
  $("raw").disabled = !p?.raw;
  $("raw").setAttribute("aria-pressed", S.raw);
  $("fine").hidden = !p?.raw || !S.raw;
  $("fine").setAttribute("aria-pressed", S.fine);
}

function renderEmpty() {
  const box = $("empty");
  const text = document.createElement("div");
  box.replaceChildren(text);
  const button = (label, onclick) => box.append(Object.assign(document.createElement("button"), { textContent: label, onclick }));
  if (!S.photos.length) {
    text.textContent = "There are no Canon, Fuji, Nikon or JPG photos here.";
    button("Open another card or folder", () => showStart(true));
  } else if (S.tab === "unmarked") {
    text.textContent = "Every photo here is marked.";
    if (!$("import").disabled) button($("import").textContent, openImport);
    button("Show all", () => { S.tab = "all"; refilter(); goNear(null); });
  } else if (S.tab !== "all") {
    text.textContent = `No photos marked ${MARK_NAMES[S.tab].toLowerCase()} yet.`;
    button("Show all", () => { S.tab = "all"; refilter(); goNear(null); });
  } else {
    text.textContent = "Every photo here is already imported.";
    button("Show them anyway", () => { $("hideImported").click(); });
  }
}

// ---- Yes / no / maybe -------------------------------------------------------------

const MOVE_ON = 200;      // how long a photo stays up after it is marked
const CORNER_TIME = 2000; // how long the corner mark covers a photo that stays on screen
let moveOn = null;        // the step to the next photo, during that first moment
let cornerTimer = 0;

function showCorner(on) {
  const corner = $("corner");
  clearTimeout(cornerTimer);
  corner.getAnimations().forEach((a) => a.cancel());
  S.corner = on;
  if (!on) return;
  cornerTimer = setTimeout(() => {
    corner.animate({ opacity: [1, 0] }, { duration: 250, fill: "forwards" }).onfinish = () => { S.corner = false; corner.hidden = true; };
  }, CORNER_TIME);
}

/** Take that step now. Any key or click does this first, so quick marking never waits. */
function finishMark() {
  if (!moveOn) return;
  clearTimeout(moveOn.timer);
  const { step } = moveOn;
  moveOn = null;
  step();
}

function mark(value, { advance = true } = {}) {
  finishMark();
  const p = S.photos[S.cur];
  if (!p) return;
  const next = S.list[S.list.indexOf(S.cur) + 1];
  S.undo.push({ id: p.id, mark: p.mark });
  setMark(p, value);
  if (!advance) { refilter(); goNear(p.id); return; }

  renderInfo();
  renderStrip();
  showCorner(true);
  paint();
  $("corner").animate([{ scale: 0.2 }, { scale: 1.12, offset: 0.7 }, { scale: 1 }], { duration: 130, easing: "ease-out" });
  const step = () => {
    refilter();
    if (next !== undefined) { S.dir = 1; show(next); return; }
    goNear(p.id);
    if (S.list.length && S.tab === "all") {
      const count = (m) => S.photos.filter((q) => inScope(q) && (m ? q.mark === m : !q.mark)).length;
      toast(`That was the last photo: ${count("yes")} yes, ${count("maybe")} maybe, ${count(null)} not marked`);
    }
  };
  moveOn = { step, timer: setTimeout(finishMark, MOVE_ON) };
}
document.addEventListener("pointerdown", finishMark, true);

function setMark(p, value) {
  p.mark = value;
  api("mark", { gen: S.gen, id: p.id, mark: value }).catch((err) => toast(`The mark was not saved: ${err.message}`));
}

function undo() {
  const last = S.undo.pop();
  if (!last) return;
  setMark(S.photos[last.id], last.mark);
  refilter();
  if (!S.list.includes(last.id)) { S.tab = "all"; refilter(); }
  goNear(last.id);
}

document.querySelectorAll("[data-mark]").forEach((b) => { b.onclick = () => mark(b.dataset.mark); });

// ---- Strip of thumbnails -----------------------------------------------------------

const strip = $("strip"), stripInner = $("stripInner");
const tiles = new Map(); // id -> element

function scrollStrip() {
  const pos = S.list.indexOf(S.cur);
  strip.scrollLeft = pos * TILE - (strip.clientWidth - TILE) / 2;
  renderStrip();
}

function renderStrip() {
  const first = Math.max(0, Math.floor(strip.scrollLeft / TILE) - 4);
  const last = Math.min(S.list.length, first + Math.ceil(strip.clientWidth / TILE) + 9);
  const keep = new Set(S.list.slice(first, last));
  for (const [id, el] of tiles) if (!keep.has(id)) { el.remove(); tiles.delete(id); }
  for (let i = first; i < last; i++) {
    const id = S.list[i], p = S.photos[id], thumb = S.heads.get(id)?.thumb;
    let el = tiles.get(id);
    if (!el) {
      el = document.createElement("button");
      el.tabIndex = -1;
      el.title = p.name;
      el.onclick = () => { S.dir = Math.sign(id - S.cur) || 1; show(id); };
      stripInner.append(el);
      tiles.set(id, el);
    }
    el.style.left = i * TILE + 3 + "px";
    const look = [p.mark, p.imported, !!thumb].join();
    if (el.dataset.look !== look) {
      el.dataset.look = look;
      el.innerHTML = (thumb ? `<img alt="" src="data:image/jpeg;base64,${thumb}">` : "")
        + (p.mark ? `<svg class="m"><use href="#i-${p.mark}"/></svg>` : "")
        + (p.imported ? '<svg class="d"><title>Already imported</title><use href="#i-imported"/></svg>' : "");
    }
    el.className = `tile ${p.mark || ""} ${id === S.cur ? "current" : ""}`;
  }
}

strip.addEventListener("scroll", () => requestAnimationFrame(renderStrip), { passive: true });
strip.addEventListener("wheel", (e) => {
  if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) { e.preventDefault(); strip.scrollLeft += e.deltaY; }
}, { passive: false });

async function readHeads(gen) {
  let from = 0, done = false;
  while (!done && gen === S.gen) {
    try {
      const first = chooserAt();
      const reply = await api(`heads?gen=${gen}&from=${from}${first === null ? "" : "&at=" + first}`);
      if (gen !== S.gen) return;
      for (const h of reply.heads) { S.heads.set(h.id, h); picks.get(h.id)?.look(); }
      from += reply.heads.length;
      done = reply.done;
      if (reply.heads.length) {
        renderStrip();
        if (reply.heads.some((h) => h.id === S.cur)) { renderInfo(); draw(); }
      }
      if (reply.heads.length < 80 && !done) await sleep(60);
    } catch (err) {
      if (err.status === 409) return;
      await sleep(1000);
    }
  }
}

// ---- Opening a card or folder ---------------------------------------------------------

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let startPolling = 0;

async function openSource(path, keepName) {
  $("startError").textContent = "";
  try {
    useSource(await api("open", { path }), keepName);
  } catch (err) {
    showStart(true);
    $("startError").textContent = err.message;
  }
}

function useSource(reply, keepName) {
  dropPictures();
  tiles.forEach((el) => el.remove());
  tiles.clear();
  S.heads.clear();
  Object.assign(S, { gen: reply.gen, root: reply.root, photos: reply.photos, cur: null, dir: 1, tab: "all", zoom: null, undo: [], lost: false });
  $("source").textContent = reply.label;
  document.title = `${reply.label} - Photo Cull`;
  hideStart();

  const kept = keepName && S.photos.find((p) => p.name === keepName && reply.chosen.includes(p.id));
  if (kept) choose(reply.chosen, kept.id); // the same card is back: carry on where it was pulled out
  else { S.chosen = new Set(); showChooser(reply.chosen); }
  readHeads(S.gen);

  const other = Object.entries(reply.other).map(([ext, n]) => `${n} ${ext.slice(1).toUpperCase()}`);
  if (other.length) toast(`Not shown here: ${other.join(", ")}`);
}

const niceDay = (day) => new Date(day + "T12:00").toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });

// ---- Choosing which photos to go through ------------------------------------------------

const PICK_W = 138, PICK_H = 104, DAY_H = 44; // one thumbnail with its gap, and a day's heading
const picks = new Map(); // id -> tile, while the chooser is open
let picked = new Set(), dayViews = [];
let pickAnchor = null; // the last photo clicked, where Shift-click starts from
let rangeStart = null; // the first of two photos clicked with Ctrl held

function showChooser(ids) {
  picked = new Set(ids);
  pickAnchor = rangeStart = null;
  $("chooser").hidden = false;
  $("chooserFrom").textContent = $("source").textContent;
  $("chooserBack").hidden = !S.chosen.size;
  $("chooserHide").checked = $("hideImported").checked;
  buildChooser();
  $("days").scrollTop = 0;
  $("days").focus();
}

function buildChooser() {
  const hide = $("chooserHide").checked;
  const imported = S.photos.filter((p) => p.imported).length;
  $("chooserHideWrap").hidden = !imported;
  $("chooserHideText").textContent = `Hide ${imported.toLocaleString("en-GB")} already imported`;
  const shown = S.photos.filter((p) => !(hide && p.imported));
  const ids = new Set(shown.map((p) => p.id));
  for (const id of picked) if (!ids.has(id)) picked.delete(id);
  if (!ids.has(pickAnchor)) pickAnchor = null;
  if (!ids.has(rangeStart)) rangeStart = null;

  const days = new Map();
  for (const p of shown) days.has(p.day) ? days.get(p.day).push(p) : days.set(p.day, [p]);
  picks.clear();
  dayViews = [...days].sort(([a], [b]) => (a < b ? 1 : -1)).map(([day, photos]) => dayView(day, photos));
  $("days").replaceChildren(...dayViews.map((v) => v.el));
  if (!shown.length) {
    $("days").append(Object.assign(document.createElement("p"), {
      className: "none dim",
      textContent: S.photos.length ? "Every photo here is already imported." : "There are no Canon, Fuji, Nikon or JPG photos here.",
    }));
  }
  sizeDays();
  renderPicked();
}

const BOX = '<span class="box"><svg><use href="#i-yes"/></svg></span>';

function dayView(day, photos) {
  const el = Object.assign(document.createElement("section"), { className: "day" });
  const head = Object.assign(document.createElement("button"), { className: "dayHead" });
  head.innerHTML = `${BOX}<span>${niceDay(day)}</span><span class="dim"></span><span class="dayAll"></span>`;
  head.onclick = () => {
    const all = photos.every((p) => picked.has(p.id));
    for (const p of photos) all ? picked.delete(p.id) : picked.add(p.id);
    rangeStart = null;
    renderPicked();
  };
  const grid = Object.assign(document.createElement("div"), { className: "grid" });
  grid.append(...photos.map(pickTile));
  el.append(head, grid);
  const render = () => {
    const n = photos.reduce((sum, p) => sum + picked.has(p.id), 0);
    head.setAttribute("aria-pressed", n === 0 ? "false" : n === photos.length ? "true" : "mixed");
    head.children[2].textContent = n ? `${n} of ${photos.length} chosen` : `${photos.length} photo${photos.length === 1 ? "" : "s"}`;
    head.lastChild.textContent = n === photos.length ? "Clear" : "Select all";
  };
  return { el, photos, render };
}

function pickTile(p) {
  const el = Object.assign(document.createElement("button"), { className: "pick", title: p.name, tabIndex: -1 });
  el.look = () => {
    const thumb = S.heads.get(p.id)?.thumb;
    el.innerHTML = (thumb ? `<img alt="${p.name}" decoding="async" src="data:image/jpeg;base64,${thumb}">` : "") + BOX
      + (p.mark ? `<svg class="m ${p.mark}"><use href="#i-${p.mark}"/></svg>` : "")
      + (p.imported ? '<svg class="d"><use href="#i-imported"/></svg>' : "");
  };
  el.look();
  el.onclick = (e) => {
    if (e.ctrlKey || e.metaKey) {
      // The first click picks where to start, the second picks everything up to there.
      for (const id of rangeStart === null ? [p.id] : between(rangeStart, p.id)) picked.add(id);
      rangeStart = rangeStart === null ? p.id : null;
      pickAnchor = p.id;
    } else if (e.shiftKey && pickAnchor !== null) {
      // Everything in between gets the same state as the photo clicked before.
      const add = picked.has(pickAnchor);
      for (const id of between(pickAnchor, p.id)) add ? picked.add(id) : picked.delete(id);
      rangeStart = null;
    } else {
      picked.has(p.id) ? picked.delete(p.id) : picked.add(p.id);
      pickAnchor = p.id;
      rangeStart = null;
    }
    renderPicked();
  };
  picks.set(p.id, el);
  return el;
}

/** These two photos and all that are shown between them, in either order. */
function between(a, b) {
  const order = dayViews.flatMap((v) => v.photos.map((p) => p.id));
  const [from, to] = [order.indexOf(a), order.indexOf(b)].sort((x, y) => x - y);
  return order.slice(from, to + 1);
}

function renderPicked() {
  for (const [id, el] of picks) {
    const on = String(picked.has(id));
    if (el.ariaPressed !== on) el.ariaPressed = on;
    el.classList.toggle("from", id === rangeStart);
  }
  for (const v of dayViews) v.render();
  const bytes = [...picked].reduce((n, id) => n + S.photos[id].bytes, 0);
  $("pickedText").textContent = rangeStart !== null ? "Now hold Ctrl and click another photo to pick everything in between"
    : [picked.size && niceBytes(bytes), "Hold Ctrl and click two photos to pick everything in between"].filter(Boolean).join("   ");
  $("chooserGo").textContent = picked.size ? `Look through ${picked.size.toLocaleString("en-GB")} photo${picked.size === 1 ? "" : "s"}` : "Look through photos";
  $("chooserGo").disabled = !picked.size;
  $("pickNone").disabled = !picked.size;
}

const perRow = () => Math.max(1, Math.floor(($("days").clientWidth - 24 + 6) / PICK_W));

/** Days off screen are not laid out, so tell the browser how tall they will be. */
function sizeDays() {
  for (const v of dayViews) v.el.style.containIntrinsicSize = `auto ${DAY_H + Math.ceil(v.photos.length / perRow()) * PICK_H}px`;
}

/** The first photo in view without a thumbnail, so those are read from the card first. */
function chooserAt() {
  if ($("chooser").hidden) return null;
  const top = $("days").scrollTop;
  for (const v of dayViews) {
    const y = v.el.offsetTop - $("days").offsetTop;
    if (y + v.el.offsetHeight < top) continue;
    const from = Math.max(0, Math.floor((top - y - DAY_H) / PICK_H)) * perRow();
    const p = v.photos.slice(from).find((q) => !S.heads.has(q.id));
    if (p) return p.id;
  }
  return null;
}

function choose(ids, startAt) {
  S.chosen = new Set(ids);
  api("choose", { gen: S.gen, ids: [...ids].sort((a, b) => a - b) }).catch((err) => toast(err.message));
  $("chooser").hidden = true;
  $("days").replaceChildren();
  picks.clear();
  dayViews = [];
  $("chosen").textContent = `${S.chosen.size.toLocaleString("en-GB")} of ${S.photos.length.toLocaleString("en-GB")} photos`;
  S.tab = "all";
  refilter();
  goNear(startAt ?? S.photos.find((p) => inScope(p) && !p.mark && !p.imported)?.id ?? null);
}

function setHide(on) {
  $("hideImported").checked = $("chooserHide").checked = on;
  api("hide", { hide: on });
}

new ResizeObserver(sizeDays).observe($("days"));
$("chosen").onclick = () => showChooser(S.chosen);
$("chooserGo").onclick = () => choose(picked, S.chosen.size && picked.has(S.cur) ? S.cur : undefined);
$("chooserBack").onclick = () => { $("chooser").hidden = true; $("days").replaceChildren(); picks.clear(); dayViews = []; };
$("chooserOther").onclick = () => showStart(true);
$("pickAll").onclick = () => { picked = new Set(picks.keys()); rangeStart = null; renderPicked(); };
$("pickNone").onclick = () => { picked.clear(); rangeStart = null; renderPicked(); };
// With Ctrl held the wheel would zoom the whole window. It has to scroll on to the second photo.
$("days").addEventListener("wheel", (e) => {
  if (!e.ctrlKey) return;
  e.preventDefault();
  $("days").scrollTop += e.deltaY;
}, { passive: false });
$("chooserHide").onchange = () => { setHide($("chooserHide").checked); buildChooser(); };

function showStart(chosen) {
  $("start").hidden = false;
  $("startBack").hidden = !S.photos.length;
  $("startError").textContent = "";
  clearInterval(startPolling);
  const look = async () => {
    const { cards } = await api("state").catch(() => ({ cards: [] }));
    if ($("start").hidden) return;
    if (cards.length === 1 && !chosen) return openSource(cards[0].path);
    chosen = chosen && cards.length > 0; // a card put in from here on opens by itself
    $("startTitle").textContent = cards.length ? "Open a card" : "Put your SD card in";
    $("startText").hidden = cards.length > 0;
    if ($("cards").dataset.now !== JSON.stringify(cards)) {
      $("cards").dataset.now = JSON.stringify(cards);
      $("cards").replaceChildren(...cards.map((c) => Object.assign(document.createElement("button"), { textContent: c.label, onclick: () => openSource(c.path) })));
    }
  };
  look();
  startPolling = setInterval(look, 1200);
}

function hideStart() {
  clearInterval(startPolling);
  $("start").hidden = true;
}

$("source").onclick = () => showStart(true);
$("startBack").onclick = hideStart;
$("openFolder").onclick = async () => {
  const { path } = await api("pick", { title: "Open photos from", start: "" });
  if (path) openSource(path);
};
$("hideImported").onchange = () => { setHide($("hideImported").checked); refilter(); goNear(S.cur); $("hideImported").blur(); };

async function cardLost() {
  if (S.lost) return;
  S.lost = true;
  const { root, gen } = S, name = S.photos[S.cur]?.name;
  toast("The card was removed. Your marks are saved. Put it back to carry on.", true);
  while (S.lost && gen === S.gen) {
    await sleep(1200);
    const { cards } = await api("state").catch(() => ({ cards: [] }));
    if (gen === S.gen && cards.some((c) => c.path === root)) { toast(""); return openSource(root, name); }
  }
}

// ---- Import -------------------------------------------------------------------------------

const D = { folders: [], library: "", parent: null, existing: null, extra: [] };
const where = () => document.querySelector("[name=where]:checked").value;

function toImport() {
  const maybe = $("withMaybe").checked, again = $("again").checked;
  return S.photos.filter((p) => S.chosen.has(p.id) && (p.mark === "yes" || (maybe && p.mark === "maybe")) && (again || !p.imported));
}

async function openImport() {
  $("importForm").hidden = false;
  $("importRun").hidden = true;
  $("withMaybe").checked = $("again").checked = false;
  $("importError").textContent = "";
  $("folderSearch").value = "";
  const days = [...new Set(toImport().map((p) => p.day))].sort();
  $("folderName").value = days.length ? new Date(days[0] + "T12:00").toLocaleDateString("en-GB", { day: "2-digit", month: "short" }).replace(" ", "") + " " + days[0].slice(0, 4) : "";
  $("importDialog").showModal();
  $("folderName").focus();
  $("folderName").setSelectionRange(0, 0); // type the place in front of the date
  takeFolders(await api("folders"));
}

function takeFolders(reply) {
  D.library = reply.library;
  const root = { path: reply.library, rel: reply.library.split("\\").pop() + " (your photo library)", split: false, root: true };
  D.folders = [root, ...reply.folders];
  const known = (path) => D.folders.concat(D.extra).find((f) => f.path === path);
  D.parent = D.parent && known(D.parent.path) || known(reply.lastParent) || root;
  D.existing = D.existing && known(D.existing.path) || known(reply.last) || null;
  $("split").checked = where() === "new" || !!D.existing?.split;
  renderImport();
}

function renderImport() {
  const isNew = where() === "new";
  const photos = toImport();
  const files = photos.reduce((n, p) => n + p.files.length, 0);
  const bytes = photos.reduce((n, p) => n + p.bytes, 0);
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  $("importTitle").textContent = `Import ${plural(photos.length, "photo")}`;
  $("importSize").textContent = `${plural(files, "file")}, ${niceBytes(bytes)}`;
  $("nameField").hidden = !isNew;
  $("pickLabel").textContent = isNew ? "Create it in" : "Add to";

  const scope = S.photos.filter((p) => S.chosen.has(p.id));
  const maybes = scope.filter((p) => p.mark === "maybe" && ($("again").checked || !p.imported)).length;
  $("maybeWrap").hidden = !maybes;
  $("maybeText").textContent = `Also import ${plural(maybes, "maybe")}`;
  const again = scope.filter((p) => p.imported && p.mark === "yes").length;
  $("againWrap").hidden = !again;
  $("againText").textContent = `Also copy ${again} yes already imported earlier`;

  const words = $("folderSearch").value.toLowerCase().split(/\s+/).filter(Boolean);
  const chosen = isNew ? D.parent : D.existing;
  const options = [...D.extra, ...D.folders].filter((f) => words.every((w) => f.rel.toLowerCase().includes(w)));
  $("folderList").replaceChildren(...options.map((f) => {
    const el = document.createElement("div");
    el.role = "option";
    el.textContent = f.rel;
    el.title = f.path;
    el.ariaSelected = f === chosen;
    el.onclick = () => chooseFolder(f);
    return el;
  }));
  if (!options.length) $("folderList").innerHTML = "<p>No folder matches that.</p>";

  const name = $("folderName").value.trim();
  const dest = isNew ? (D.parent && name ? `${D.parent.path}\\${name}` : "") : D.existing?.path || "";
  const exists = isNew && dest && D.folders.some((f) => f.path.toLowerCase() === dest.toLowerCase());
  const line = $("destination");
  line.replaceChildren();
  if (dest) line.append("Goes to ", Object.assign(document.createElement("b"), { textContent: dest }));
  if (exists) line.append(". That folder exists already, so the photos are added to it.");
  $("importGo").textContent = `Import ${plural(photos.length, "photo")}`;
  $("importGo").disabled = !photos.length || !dest;
}

function chooseFolder(f) {
  if (where() === "new") D.parent = f;
  else { D.existing = f; $("split").checked = !!f.split; }
  const top = $("folderList").scrollTop;
  renderImport();
  $("folderList").scrollTop = top;
}

$("import").onclick = () => { finishMark(); openImport(); };
$("importClose").onclick = () => $("importDialog").close();
for (const id of ["folderName", "folderSearch"]) $(id).oninput = renderImport;
for (const id of ["withMaybe", "again"]) $(id).onchange = renderImport;
document.querySelectorAll("[name=where]").forEach((r) => {
  r.onchange = () => {
    $("folderSearch").value = "";
    $("split").checked = where() === "new" || !!D.existing?.split;
    renderImport();
    (where() === "new" ? $("folderName") : $("folderSearch")).focus();
  };
});
$("folderList").onkeydown = (e) => {
  const delta = { ArrowDown: 1, ArrowUp: -1 }[e.key];
  if (!delta) return;
  e.preventDefault();
  const rows = [...$("folderList").children];
  const at = rows.findIndex((r) => r.ariaSelected === "true");
  const next = Math.min(rows.length - 1, Math.max(0, at + delta));
  rows[next]?.click();
  $("folderList").children[next]?.scrollIntoView({ block: "nearest" });
};
$("folderSearch").onkeydown = (e) => { if (e.key === "ArrowDown") { e.preventDefault(); $("folderList").focus(); } };
$("browse").onclick = async () => {
  const start = (where() === "new" ? D.parent : D.existing)?.path || D.library;
  const { path } = await api("pick", { title: "Import into", start });
  if (!path) return;
  let f = [...D.folders, ...D.extra].find((o) => o.path.toLowerCase() === path.toLowerCase());
  if (!f) D.extra.unshift(f = { path, rel: path, split: false });
  $("folderSearch").value = "";
  chooseFolder(f);
  $("folderList").querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
};
$("library").onclick = async () => {
  const { path } = await api("pick", { title: "Your photo library", start: D.library });
  if (path) { D.parent = D.existing = null; takeFolders(await api("library", { path })); }
};

$("importForm").onsubmit = async (e) => {
  e.preventDefault();
  if ($("importGo").disabled) return;
  const isNew = where() === "new";
  $("importGo").disabled = true;
  $("importError").textContent = "";
  try {
    const job = await api("import", {
      gen: S.gen,
      ids: toImport().map((p) => p.id),
      parent: isNew ? D.parent.path : D.existing.path,
      name: isNew ? $("folderName").value : null,
      split: $("split").checked,
    });
    watchImport(job);
  } catch (err) {
    $("importError").textContent = err.message;
    $("importGo").disabled = false;
  }
};

async function watchImport(job) {
  $("importForm").hidden = true;
  $("importRun").hidden = false;
  while (true) {
    const busy = job.state === "running";
    const count = `${job.added} photo${job.added === 1 ? "" : "s"}`;
    $("runTitle").textContent = busy ? `Importing ${job.totalPhotos} photos`
      : { done: `${count} imported`, cancelled: `Stopped after ${count}`, failed: `${count} imported, then it stopped` }[job.state];
    $("runBar").value = job.totalBytes ? job.doneBytes / job.totalBytes : 1;
    $("runBar").hidden = !busy;
    $("runText").textContent = busy
      ? [`${niceBytes(job.doneBytes)} of ${niceBytes(job.totalBytes)}`, job.secondsLeft && `about ${Math.ceil(job.secondsLeft)} s left`].filter(Boolean).join(", ")
      : [job.message, job.skipped && `${job.skipped} were already in the folder.`, `Folder: ${job.dest}`].filter(Boolean).join(" ");
    $("runErrors").replaceChildren(...job.errors.map((e) => Object.assign(document.createElement("li"), { textContent: `${e.name} was not imported: ${e.message}` })));
    $("runCancel").hidden = !busy;
    $("runReveal").hidden = $("runDone").hidden = busy;
    if (!busy) break;
    await sleep(120);
    job = await api("import").catch(() => job);
  }
  for (const id of job.imported) S.photos[id].imported = true;
  refilter();
  goNear(S.cur);
  $("runDone").focus();
}

$("runCancel").onclick = () => api("cancel", {});
$("runReveal").onclick = () => api("reveal", {});
$("runDone").onclick = () => $("importDialog").close();
$("importDialog").oncancel = (e) => { if (!$("importRun").hidden && !$("runCancel").hidden) e.preventDefault(); };

const niceBytes = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.round(n / 1e6)} MB`);

// ---- Keys and messages ------------------------------------------------------------------------

function toggleRaw() {
  if (!S.photos[S.cur]?.raw) return;
  S.raw = !S.raw;
  renderInfo();
  pump();
  draw();
}

/** The quick RAW of this photo, or all of its pixels. The next photo starts with the quick one again. */
function toggleFine() {
  if (!S.raw || !S.photos[S.cur]?.raw) return;
  S.fine = !S.fine;
  renderInfo();
  pump();
  draw();
}

$("raw").onclick = toggleRaw;
$("fine").onclick = toggleFine;
$("help").onclick = () => $("helpDialog").showModal();

document.addEventListener("click", (e) => {
  // After a mouse click the letter keys and Space should act on the photo again.
  if (e.detail && !document.querySelector("dialog[open]")) e.target.closest?.("button")?.blur();
});

document.addEventListener("keydown", (e) => {
  if (document.querySelector("dialog[open]") || !$("start").hidden) return;
  if (!$("chooser").hidden) return chooserKey(e);
  if (e.ctrlKey || e.metaKey) {
    if (e.key.toLowerCase() === "z") { e.preventDefault(); finishMark(); undo(); }
    return;
  }
  if (e.altKey) return;
  if ((e.key === " " || e.key === "Enter") && e.target.matches("button, input, select")) return;
  if (e.target.matches("select")) return;
  const act = {
    ArrowRight: () => step(1), ArrowLeft: () => step(-1),
    y: () => mark("yes"), ArrowUp: () => mark("yes"),
    n: () => mark("no"), ArrowDown: () => mark("no"),
    m: () => mark("maybe"), u: () => mark(null, { advance: false }),
    r: toggleRaw, f: toggleFine,
    Home: () => S.list.length && show(S.list[0]), End: () => S.list.length && show(S.list.at(-1)),
    "?": () => $("helpDialog").showModal(),
  }[e.key.length === 1 ? e.key.toLowerCase() : e.key];
  if (!act) return;
  e.preventDefault();
  // Holding an arrow scrubs through photos. Holding a mark key must not mark them all.
  if (e.repeat && !["ArrowRight", "ArrowLeft"].includes(e.key)) return;
  finishMark();
  act();
});

function chooserKey(e) {
  if (e.ctrlKey && e.key.toLowerCase() === "a") { e.preventDefault(); $("pickAll").click(); }
  else if (e.key === "Enter" && !e.target.matches("button, input")) $("chooserGo").click();
  else if (e.key === "Escape" && !$("chooserBack").hidden) $("chooserBack").click();
}

// Closing a dialog puts the focus back on the button that opened it. Space belongs to the photo.
document.querySelectorAll("dialog").forEach((d) => d.addEventListener("close", () => setTimeout(() => document.activeElement?.blur())));

let toastTimer = 0;
function toast(text, stay) {
  clearTimeout(toastTimer);
  if (text) $("toast").textContent = text;
  $("toast").classList.toggle("on", !!text);
  if (text && !stay) toastTimer = setTimeout(() => $("toast").classList.remove("on"), 4500);
}

const windowId = crypto.randomUUID();
window.addEventListener("pagehide", () => navigator.sendBeacon("api/bye", JSON.stringify({ window: windowId })));

(async () => {
  const state = await api("state?window=" + windowId);
  $("hideImported").checked = state.hideImported;
  if (state.open) useSource(await api("photos"));
  else showStart(false);
})();
