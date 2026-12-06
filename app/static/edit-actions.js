// [edit-actions.js] Editing: undo/redo, copy/paste, find node, keyboard shortcuts, GNS3 port names and link deletion. Loaded in the order listed in index.html; all scripts share one global scope.
// --- Undo / redo ---
// Design mode: the server keeps the history (app/design_history.py) - every
// design change is already a step there, we only ask it to undo/redo.
// Live mode: node/link changes are real VMs and not undoable, so only
// moves and drawings have a (client-side) history.
const LIVE_HISTORY_LIMIT = 100;
let liveHistory = { undo: [], redo: [] };
let lastPersistedDrawings = [];
let historyState = { can_undo: false, can_redo: false };

function cloneDrawings(list) {
  return JSON.parse(JSON.stringify(list));
}

function pushLiveHistory(entry) {
  liveHistory.undo.push(entry);
  if (liveHistory.undo.length > LIVE_HISTORY_LIMIT) liveHistory.undo.shift();
  liveHistory.redo = [];
}

async function refreshHistoryState() {
  if (designMode) {
    try {
      historyState = await fetch("/design/history").then((r) => r.json());
    } catch (err) {
      historyState = { can_undo: false, can_redo: false };
    }
  } else {
    historyState = { can_undo: liveHistory.undo.length > 0, can_redo: liveHistory.redo.length > 0 };
  }
  document.getElementById("edit-undo").disabled = !historyState.can_undo;
  document.getElementById("edit-redo").disabled = !historyState.can_redo;
}

async function reloadDrawingsFromServer() {
  const result = await fetchJsonOrWarn("the drawings", apiPath("/drawings"), []);
  // A failed read keeps what is shown (already reported by fetchJsonOrWarn) instead of blanking the drawings.
  if (!result.ok) return;
  drawings = Array.isArray(result.data) ? result.data : [];
  drawIdCounter = Math.max(0, ...drawings.map((d) => d.id || 0));
  selectedDrawingId = null;
  renderDrawings();
}

async function applyLiveHistoryEntry(entry, direction) {
  const state = direction === "undo" ? entry.before : entry.after;
  if (entry.kind === "move") {
    for (const [name, pos] of Object.entries(state)) {
      if (nodesData[name]) { nodesData[name].x = pos.x; nodesData[name].y = pos.y; }
    }
    const existing = Object.fromEntries(Object.entries(state).filter(([name]) => nodesData[name]));
    for (const name of Object.keys(existing)) moveNodeShape(name);
    if (Object.keys(existing).length) await postPositions(existing);
  } else {
    drawings = cloneDrawings(state);
    drawIdCounter = Math.max(drawIdCounter, ...drawings.map((d) => d.id || 0));
    selectedDrawingId = null;
    renderDrawings();
    lastPersistedDrawings = cloneDrawings(state);
    // The local state is already right; a failed save is reported by saveJson.
    await saveJson("the drawings", apiPath("/drawings"), { drawings });
  }
}

async function undoRedo(direction) {
  if (designMode) {
    const resp = await fetch(`/design/${direction}`, { method: "POST" });
    if (!resp.ok) { await refreshHistoryState(); return; }
    deselectNode();
    await loadCanvas();
    await reloadDrawingsFromServer();
    setMenubarMessage(direction === "undo" ? "Undone." : "Redone.");
    return;
  }
  const from = direction === "undo" ? liveHistory.undo : liveHistory.redo;
  const to = direction === "undo" ? liveHistory.redo : liveHistory.undo;
  const entry = from.pop();
  if (!entry) return;
  await applyLiveHistoryEntry(entry, direction);
  to.push(entry);
  await refreshHistoryState();
  setMenubarMessage(direction === "undo" ? "Undone." : "Redone.");
}
const undoAction = () => undoRedo("undo");
const redoAction = () => undoRedo("redo");

document.getElementById("edit-undo").addEventListener("click", undoAction);
document.getElementById("edit-redo").addEventListener("click", redoAction);

// --- Copy / paste / duplicate (design mode only: pasting in a live lab would
// deploy real VMs). The clipboard holds the nodes' role/image, their
// positions and the links between the copied nodes; one /design/paste call
// adds everything (or nothing) as a single undo step. ---

let nodeClipboard = null;   // {nodes: [{name, role, image, x, y}], links: [{node1, if1, node2, if2}]}
let pasteCount = 0;         // each paste of the same copy lands a bit further along

function nextFreeName(base, taken) {
  const match = /^(.*?)(\d+)$/.exec(base);
  const prefix = match ? match[1] : `${base}-`;
  let n = match ? parseInt(match[2], 10) + 1 : 2;
  while (taken.has(`${prefix}${n}`) || nodesData[`${prefix}${n}`]) n++;
  return `${prefix}${n}`;
}

function copySelection() {
  if (!designMode) return false;
  const names = [...selectedNames].filter((n) => nodesData[n]);
  if (!names.length) return false;
  const inSet = new Set(names);
  const links = topologyLinks()
    .filter((l) => inSet.has(l.a) && inSet.has(l.b))
    .map((l) => ({ node1: l.a, if1: l.ifA, node2: l.b, if2: l.ifB }));
  nodeClipboard = {
    nodes: names.map((n) => ({ name: n, role: nodesData[n].role, image: nodesData[n].image, x: nodesData[n].x, y: nodesData[n].y })),
    links,
  };
  drawingClipboard = null; // one clipboard at a time - whichever was copied last is what Ctrl+V pastes
  pasteCount = 0;
  setMenubarMessage(`Copied ${names.length} node${names.length === 1 ? "" : "s"}.`);
  return true;
}

async function pasteClipboard() {
  if (!designMode || !nodeClipboard) return;
  pasteCount++;
  const step = 40 * pasteCount;
  const taken = new Set();
  const renamed = {};
  for (const node of nodeClipboard.nodes) {
    renamed[node.name] = nextFreeName(node.name, taken);
    taken.add(renamed[node.name]);
  }
  const place = (v) => (snapToGridEnabled ? snapToGrid(v) : v);
  const body = {
    nodes: nodeClipboard.nodes.map((n) => ({
      name: renamed[n.name], role: n.role, image: n.image, x: place(n.x + step), y: place(n.y + step),
    })),
    links: nodeClipboard.links.map((l) => ({ node1: renamed[l.node1], if1: l.if1, node2: renamed[l.node2], if2: l.if2 })),
  };
  try {
    const resp = await fetch("/design/paste", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      await showAlert(`Couldn't paste: ${(await resp.json().catch(() => ({}))).detail || resp.status}`, { title: "Paste" });
      return;
    }
    await loadCanvas();
    setSelection(new Set(Object.values(renamed)), null);
    setMenubarMessage(`Pasted ${body.nodes.length} node${body.nodes.length === 1 ? "" : "s"}.`);
  } catch (err) {
    await showAlert(`Couldn't paste: ${err}`, { title: "Paste" });
  }
}

async function duplicateSelection() {
  if (copySelection()) { await pasteClipboard(); return; }
  if (copySelectedDrawing()) pasteDrawingClipboard();
}

// Copy/paste for a single selected drawing (Ctrl+C/Ctrl+V) - unlike node
// copy/paste this works in a live project too, same as moving or
// deleting a drawing already does (drawings are the one thing besides
// node positions that stays undoable/editable live - see the "Undo /
// redo" comment up top).
let drawingClipboard = null; // a cloneDrawings()-deep-copied drawing object, id stripped
let drawingPasteCount = 0;   // each paste of the same copy lands a bit further along, like pasteClipboard's own step

function copySelectedDrawing() {
  if (selectedDrawingId === null) return false;
  const original = drawings.find((d) => d.id === selectedDrawingId);
  if (!original) return false;
  const { id: _unused, ...rest } = cloneDrawings([original])[0];
  drawingClipboard = rest;
  nodeClipboard = null; // one clipboard at a time - whichever was copied last is what Ctrl+V pastes
  drawingPasteCount = 0;
  setMenubarMessage("Copied drawing.");
  return true;
}

function pasteDrawingClipboard() {
  if (!drawingClipboard) return;
  drawingPasteCount++;
  const step = 40 * drawingPasteCount;
  const place = (v) => (snapToGridEnabled ? snapToGrid(v) : v);
  const pasted = { ...cloneDrawings([drawingClipboard])[0], id: ++drawIdCounter };
  pasted.x1 = place(pasted.x1 + step);
  pasted.y1 = place(pasted.y1 + step);
  if ("x2" in pasted) pasted.x2 = place(pasted.x2 + step);
  if ("y2" in pasted) pasted.y2 = place(pasted.y2 + step);
  drawings.push(pasted);
  selectedDrawingId = pasted.id;
  renderDrawings();
  persistDrawings();
  setMenubarMessage("Pasted drawing.");
}

function selectAllNodes() {
  setSelection(new Set(Object.keys(nodesData)), null);
}

function deleteSelection() {
  const names = [...selectedNames].filter((n) => nodesData[n]);
  if (names.length) deleteNodesMany(names);
}

function updateEditMenu() {
  const hasSelection = selectedNames.size > 0;
  for (const id of ["edit-copy", "edit-paste", "edit-duplicate"]) {
    document.getElementById(id).hidden = !designMode;
  }
  document.getElementById("edit-copy").disabled = !hasSelection;
  document.getElementById("edit-duplicate").disabled = !hasSelection;
  document.getElementById("edit-paste").disabled = !nodeClipboard;
  document.getElementById("edit-delete").disabled = !hasSelection;
  document.getElementById("edit-select-all").disabled = Object.keys(nodesData).length === 0;
  updateAlignMenu();
  refreshHistoryState();
}
// --- Align / distribute the selected nodes (Edit menu) ---

// New positions for lining up `items` ([{name, x, y}]). "left/right/top/bottom" move every node to the outermost one's
// coordinate, "hcenter/vmiddle" to the middle of the occupied range, "hdistribute/vdistribute" keep the two outermost nodes
// where they are and space the rest evenly between them in their current order (three or more). Only nodes that actually
// move are returned ({name: {x, y}}), so a selection that is already aligned changes nothing and makes no undo step.
function alignedPositions(items, mode) {
  const minimum = (key) => Math.min(...items.map((i) => i[key]));
  const maximum = (key) => Math.max(...items.map((i) => i[key]));
  const target = {};
  if (mode === "hdistribute" || mode === "vdistribute") {
    if (items.length < 3) return {};
    const key = mode === "hdistribute" ? "x" : "y";
    const ordered = [...items].sort((a, b) => a[key] - b[key] || a.name.localeCompare(b.name));
    const first = ordered[0][key];
    const step = (ordered[ordered.length - 1][key] - first) / (ordered.length - 1);
    ordered.forEach((item, index) => { target[item.name] = { [key]: Math.round(first + step * index) }; });
  } else {
    if (items.length < 2) return {};
    const value = {
      left: minimum("x"), right: maximum("x"), hcenter: Math.round((minimum("x") + maximum("x")) / 2),
      top: minimum("y"), bottom: maximum("y"), vmiddle: Math.round((minimum("y") + maximum("y")) / 2),
    }[mode];
    if (value === undefined) return {};
    const key = ["left", "right", "hcenter"].includes(mode) ? "x" : "y";
    for (const item of items) target[item.name] = { [key]: value };
  }
  const moved = {};
  for (const item of items) {
    const next = { x: item.x, y: item.y, ...target[item.name] };
    if (next.x !== item.x || next.y !== item.y) moved[item.name] = next;
  }
  return moved;
}

function alignSelection(mode) {
  if (canvasLocked) return;
  const names = [...selectedNames].filter((n) => nodesData[n]);
  const moved = alignedPositions(names.map((n) => ({ name: n, x: nodesData[n].x, y: nodesData[n].y })), mode);
  const movedNames = Object.keys(moved);
  if (!movedNames.length) {
    setMenubarMessage("The selected nodes are already in line.");
    return;
  }
  const before = Object.fromEntries(movedNames.map((n) => [n, { x: nodesData[n].x, y: nodesData[n].y }]));
  for (const n of movedNames) {
    nodesData[n].x = moved[n].x;
    nodesData[n].y = moved[n].y;
    moveNodeShape(n);
  }
  commitMove(before, moved);
}

function updateAlignMenu() {
  const count = [...selectedNames].filter((n) => nodesData[n]).length;
  for (const button of document.querySelectorAll("#menu-edit [data-align]")) {
    button.disabled = count < (button.dataset.align.endsWith("distribute") ? 3 : 2);
  }
}
for (const button of document.querySelectorAll("#menu-edit [data-align]")) {
  button.addEventListener("click", () => alignSelection(button.dataset.align));
}

document.querySelector('.menu-btn[data-menu="edit"]').addEventListener("click", updateEditMenu);
document.getElementById("edit-copy").addEventListener("click", copySelection);
document.getElementById("edit-paste").addEventListener("click", pasteClipboard);
document.getElementById("edit-duplicate").addEventListener("click", duplicateSelection);
document.getElementById("edit-delete").addEventListener("click", deleteSelection);
document.getElementById("edit-select-all").addEventListener("click", selectAllNodes);
document.getElementById("multi-copy-btn").addEventListener("click", () => { copySelection(); });

// --- Find node ---

let finderMatches = [];
let finderIndex = 0;

function renderFinderResults() {
  const query = document.getElementById("node-finder-input").value.trim().toLowerCase();
  const list = document.getElementById("node-finder-results");
  list.replaceChildren();
  finderMatches = Object.values(nodesData)
    .filter((n) => !query || [n.name, n.role, n.image].some((v) => String(v || "").toLowerCase().includes(query)))
    .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
  finderIndex = Math.min(finderIndex, Math.max(0, finderMatches.length - 1));
  if (!finderMatches.length) {
    const li = document.createElement("li");
    li.className = "finder-empty";
    li.textContent = "No node matches.";
    list.appendChild(li);
    return;
  }
  finderMatches.forEach((node, index) => {
    const li = document.createElement("li");
    li.className = index === finderIndex ? "active" : "";
    const name = document.createElement("span");
    name.textContent = node.name;
    const meta = document.createElement("span");
    meta.className = "finder-meta";
    meta.textContent = [node.role, node.image].filter(Boolean).join(" · ");
    li.append(name, meta);
    li.addEventListener("click", () => pickFinderMatch(index));
    list.appendChild(li);
  });
}

function openNodeFinder() {
  const box = document.getElementById("node-finder");
  box.hidden = false;
  const input = document.getElementById("node-finder-input");
  input.value = "";
  finderIndex = 0;
  renderFinderResults();
  input.focus();
}

function closeNodeFinder() {
  document.getElementById("node-finder").hidden = true;
}

// Centres the view on the node (keeping the current zoom) and selects it.
function focusNode(name) {
  const node = nodesData[name];
  if (!node) return;
  viewBoxState.x = node.x - viewBoxState.w / 2;
  viewBoxState.y = node.y - viewBoxState.h / 2;
  applyViewBox();
  updateStatusBar(true);
  const p = svgToScreenPoint(node.x, node.y);
  selectNode(name, { x: p.x + 40, y: p.y });
}

function pickFinderMatch(index) {
  const node = finderMatches[index];
  if (!node) return;
  closeNodeFinder();
  focusNode(node.name);
}

document.getElementById("node-finder-input").addEventListener("input", () => { finderIndex = 0; renderFinderResults(); });
document.getElementById("node-finder-input").addEventListener("keydown", (evt) => {
  if (evt.key === "ArrowDown" || evt.key === "ArrowUp") {
    evt.preventDefault();
    if (!finderMatches.length) return;
    finderIndex = (finderIndex + (evt.key === "ArrowDown" ? 1 : -1) + finderMatches.length) % finderMatches.length;
    renderFinderResults();
    document.querySelector("#node-finder-results li.active")?.scrollIntoView({ block: "nearest" });
  } else if (evt.key === "Enter") {
    evt.preventDefault();
    pickFinderMatch(finderIndex);
  } else if (evt.key === "Escape") {
    evt.stopPropagation();
    closeNodeFinder();
  }
});
document.addEventListener("pointerdown", (evt) => {
  const box = document.getElementById("node-finder");
  if (!box.hidden && !box.contains(evt.target)) closeNodeFinder();
});
document.getElementById("edit-find").addEventListener("click", () => setTimeout(openNodeFinder, 0));

// --- Nodes menu: lifecycle for every node ---
for (const action of ["start", "stop", "reload"]) {
  document.getElementById(`nodes-${action}-all`).addEventListener("click", () => confirmAndRunMany(action, Object.keys(nodesData)));
}

// --- Keyboard shortcuts ---

const SHORTCUTS = [
  ["Ctrl+Z", "Undo"],
  ["Ctrl+Y / Ctrl+Shift+Z", "Redo"],
  ["Ctrl+A", "Select all nodes"],
  ["Ctrl+Click, Shift+Click", "Add or remove a node from the selection"],
  ["Shift+Drag on the canvas", "Rubber-band selection (Ctrl adds to it)"],
  ["Ctrl+C / Ctrl+V / Ctrl+D", "Copy / paste / duplicate nodes (design mode)"],
  ["Delete, Backspace", "Delete the selected nodes (or the selected drawing)"],
  ["Arrow keys", "Move the selection (Shift = 5x further)"],
  ["Ctrl+F", "Find a node"],
  ["Edit > Align / Distribute", "Line up two or more selected nodes, or space three or more evenly"],
  ["+  /  -  /  0", "Zoom in / zoom out / fit to nodes"],
  ["Esc", "Cancel the current mode, close popups, clear the selection"],
  ["?", "This list"],
];
function openShortcutsDialog() {
  const table = document.getElementById("shortcuts-table");
  if (!table.children.length) {
    for (const [keys, what] of SHORTCUTS) {
      const row = table.insertRow();
      row.insertCell().textContent = keys;
      row.insertCell().textContent = what;
    }
  }
  document.getElementById("shortcuts-dialog").showModal();
}
document.getElementById("edit-shortcuts").addEventListener("click", openShortcutsDialog);
document.getElementById("shortcuts-close").addEventListener("click", () => document.getElementById("shortcuts-dialog").close());

let arrowMove = null; // {before, timer} - held arrow keys become one undo step
function moveSelectionBy(dx, dy) {
  const names = [...selectedNames].filter((n) => nodesData[n]);
  if (!names.length) return;
  if (!arrowMove) arrowMove = { before: Object.fromEntries(names.map((n) => [n, { x: nodesData[n].x, y: nodesData[n].y }])), timer: null };
  for (const n of names) {
    nodesData[n].x += dx;
    nodesData[n].y += dy;
    moveNodeShape(n);
  }
  clearTimeout(arrowMove.timer);
  arrowMove.timer = setTimeout(() => {
    const { before } = arrowMove;
    arrowMove = null;
    const after = Object.fromEntries(Object.keys(before).map((n) => [n, { x: nodesData[n].x, y: nodesData[n].y }]));
    commitMove(before, after);
  }, 500);
}

// Same idea as moveSelectionBy/arrowMove above, for the one selected
// drawing instead of the node selection - persistDrawings() already does
// the right thing in both modes (live history diff / design_history
// server-side), so held arrow keys just need debouncing down to one
// call instead of one per keydown.
let drawingArrowMoveTimer = null;
function moveDrawingBy(dx, dy) {
  const d = drawings.find((dr) => dr.id === selectedDrawingId);
  if (!d) return;
  d.x1 += dx;
  d.y1 += dy;
  if ("x2" in d) d.x2 += dx;
  if ("y2" in d) d.y2 += dy;
  renderDrawings();
  clearTimeout(drawingArrowMoveTimer);
  drawingArrowMoveTimer = setTimeout(persistDrawings, 500);
}

function typingInside(el) {
  return !!(el && el.closest && el.closest("input, textarea, select, [contenteditable='true'], .xterm"));
}

window.addEventListener("keydown", async (evt) => {
  if (document.getElementById("app-view").hidden) return;
  if (canvasLocked) return; // an import is running: no undo, delete or select-all on the old picture
  if (typingInside(evt.target)) return;
  if (document.querySelector("dialog[open]") || !document.getElementById("modal-overlay").hidden) return;
  if (svg.getClientRects().length === 0) return; // canvas not shown (Config Push / Logs tab)
  const mod = evt.ctrlKey || evt.metaKey;
  const key = evt.key.toLowerCase();
  const handled = () => evt.preventDefault();

  if (mod && key === "z") { handled(); await (evt.shiftKey ? redoAction() : undoAction()); return; }
  if (mod && key === "y") { handled(); await redoAction(); return; }
  if (mod && key === "a") { handled(); selectAllNodes(); return; }
  if (mod && key === "c") {
    if (designMode && selectedNames.size) { handled(); copySelection(); }
    else if (selectedDrawingId !== null) { handled(); copySelectedDrawing(); }
    return;
  }
  if (mod && key === "v") {
    if (designMode && nodeClipboard) { handled(); await pasteClipboard(); }
    else if (drawingClipboard) { handled(); pasteDrawingClipboard(); }
    return;
  }
  if (mod && key === "d") {
    handled();
    if (designMode && selectedNames.size) await duplicateSelection();
    else if (selectedDrawingId !== null) await duplicateSelection();
    return;
  }
  if (mod && key === "f") { handled(); openNodeFinder(); return; }
  if (mod || evt.altKey) return;

  if (key === "delete" || key === "backspace") {
    if (selectedNames.size) { handled(); deleteSelection(); }
    else if (selectedDrawingId !== null) {
      handled();
      drawings = drawings.filter((d) => d.id !== selectedDrawingId);
      selectedDrawingId = null;
      renderDrawings();
      persistDrawings();
    }
    return;
  }
  if (key.startsWith("arrow")) {
    if (!selectedNames.size && selectedDrawingId === null) return;
    handled();
    const step = (snapToGridEnabled ? GRID_SIZE : 10) * (evt.shiftKey ? 5 : 1);
    const dx = key === "arrowleft" ? -step : key === "arrowright" ? step : 0;
    const dy = key === "arrowup" ? -step : key === "arrowdown" ? step : 0;
    if (selectedNames.size) moveSelectionBy(dx, dy);
    else moveDrawingBy(dx, dy);
    return;
  }
  const center = { x: viewBoxState.x + viewBoxState.w / 2, y: viewBoxState.y + viewBoxState.h / 2 };
  if (key === "+" || key === "=") { handled(); zoomBy(0.9, center); return; }
  if (key === "-" || key === "_") { handled(); zoomBy(1.1, center); return; }
  if (key === "0") { handled(); fitViewToNodes(); return; }
  if (key === "?" || key === "f1") { handled(); openShortcutsDialog(); }
});

// --- Actions on a multi-selection (and, for "Nodes > ... all", on every node) ---

// A node has an instance when the live state reports a status for it. One without any status has none: an ESXi VM that was never
// deployed or was deleted on ESXi, a GNS3 node that is not in the project. Starting, stopping or reloading it can only fail, so
// this says so up front - for all of them at once - instead of after the first request has run into it.
function nodesWithoutInstance(names) {
  return names.filter((n) => nodesData[n] && !(nodesData[n].live && nodesData[n].live.status));
}

function describeMissingInstances(missing) {
  const plural = missing.length === 1 ? "has" : "have";
  return (
    `${missing.length} of the selected nodes ${plural} no instance on ESXi or GNS3: ${missing.join(", ")}.\n` +
    "A VM that was never deployed, or was deleted on ESXi, cannot be started - deploy the topology again to create it."
  );
}

async function lifecycleMany(action, names) {
  const label = { start: "Starting", stop: "Stopping", reload: "Reloading" }[action];
  const missing = nodesWithoutInstance(names);
  const live = names.filter((n) => nodesData[n] && !missing.includes(n));
  if (missing.length) {
    const why = describeMissingInstances(missing);
    if (!live.length) {
      await showAlert(why, { title: "Nodes" });
      return;
    }
    const verb = action.charAt(0).toUpperCase() + action.slice(1);
    if (!await showConfirm(`${why}\n\n${verb} the other ${live.length} node${live.length === 1 ? "" : "s"} anyway?`, { confirmLabel: verb })) return;
  }
  const failures = [];
  for (const [index, name] of live.entries()) {
    setMenubarProgress(`${label} nodes…`, index, live.length);
    try {
      const resp = await fetch(`/nodes/${encodeURIComponent(name)}/${action}`, { method: "POST" });
      if (!resp.ok) failures.push(`${name}: ${(await resp.json().catch(() => ({}))).detail || resp.status}`);
    } catch (err) {
      failures.push(`${name}: ${err}`);
    }
  }
  clearMenubarStatus();
  await loadCanvas();
  if (failures.length) {
    await showAlert(`${failures.length} of ${live.length} nodes failed to ${action}:\n${failures.join("\n")}`, { title: "Nodes" });
  } else {
    setMenubarMessage(`${label.replace("ing", "ed")} ${live.length} node${live.length === 1 ? "" : "s"}.`);
  }
}

async function confirmAndRunMany(action, names) {
  const live = names.filter((n) => nodesData[n] && nodesData[n].live && nodesData[n].live.status);
  if (!live.length) {
    const missing = nodesWithoutInstance(names);
    await showAlert(missing.length ? describeMissingInstances(missing) : "None of these nodes has a live instance.", { title: "Nodes" });
    return;
  }
  if (action !== "start") {
    const verb = action === "stop" ? "Stop" : "Reload";
    const extra = action === "reload" ? " This restarts them from scratch." : "";
    if (!await showConfirm(`${verb} ${live.length} node${live.length === 1 ? "" : "s"}?${extra}`, { danger: true, confirmLabel: verb })) return;
  }
  await lifecycleMany(action, names);
}

async function deleteNodesMany(names) {
  if (!names.length) return;
  const count = `${names.length} node${names.length === 1 ? "" : "s"}`;
  const them = names.length === 1 ? "it" : "them";
  const message = designMode
    ? `Delete ${count}? This also removes any links to ${them}. (Ctrl+Z undoes it.)`
    : `Delete ${count}? This removes ${names.length === 1 ? "its" : "their"} live GNS3/ESXi instance${names.length === 1 ? "" : "s"} and any links to ${them} - it can't be undone.`;
  if (!await showConfirm(message, { danger: true, confirmLabel: "Delete" })) return;
  try {
    if (designMode) {
      const resp = await fetch("/design/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ nodes: names }),
      });
      if (!resp.ok) { await showAlert(`Failed to delete: ${await responseReason(resp)}`); return; }
    } else {
      for (const [index, name] of names.entries()) {
        setMenubarProgress("Deleting nodes…", index, names.length);
        const resp = await fetch(`/nodes/${encodeURIComponent(name)}`, { method: "DELETE" });
        if (!resp.ok) {
          clearMenubarStatus();
          await showAlert(`Failed to delete "${name}": ${(await resp.json().catch(() => ({}))).detail || resp.status}\nStopped after ${index} of ${names.length}.`);
          break;
        }
        closeSessionsForNode(name);
      }
      clearMenubarStatus();
    }
    deselectNode();
    await loadCanvas();
  } catch (err) {
    clearMenubarStatus();
    await showAlert(`Failed to delete: ${err}`);
  }
}

document.getElementById("multi-start-btn").addEventListener("click", () => confirmAndRunMany("start", [...selectedNames]));
document.getElementById("multi-stop-btn").addEventListener("click", () => confirmAndRunMany("stop", [...selectedNames]));
document.getElementById("multi-reload-btn").addEventListener("click", () => confirmAndRunMany("reload", [...selectedNames]));
document.getElementById("multi-delete-btn").addEventListener("click", () => deleteNodesMany([...selectedNames]));

// Reproduces GNS3's own adapter-naming rule (see app/topology_write.py's
// _gns3_template_port_specs docstring for where port_name_format/
// port_segment_size/first_port_name come from and why this is safe to
// compute without ever deploying the node): adapter index i's name is
// port_name_format with {0}/{1} filled in from (port-within-segment,
// segment number) - or first_port_name verbatim for index 0, when the
// template gives one.
function computeGns3PortNames(spec) {
  const segSize = spec.port_segment_size || 0;
  const names = [];
  for (let i = 0; i < spec.adapters; i++) {
    if (i === 0 && spec.first_port_name) {
      names.push(spec.first_port_name);
      continue;
    }
    const portInSegment = segSize ? i % segSize : i;
    const segment = segSize ? Math.floor(i / segSize) : 0;
    names.push(spec.port_name_format.replaceAll("{0}", portInSegment).replaceAll("{1}", segment));
  }
  return names;
}

// An ESXi VM has exactly the network adapters its links need: the Builder adds one (a port group "<node>_<interface>") for every
// interface that gets linked, and VMware allows ten per VM. So the picker offers the interfaces the VM already has and ONE new
// adapter - the next link adds it - instead of ten names for adapters that do not exist.
const ESXI_MAX_ADAPTERS = 10;
const CUSTOM_INTERFACE = "__custom_interface__";

// The next unused eth<N> name, or null when the VM already has all ten adapters.
function nextEsxiAdapterName(existing) {
  if (existing.length >= ESXI_MAX_ADAPTERS) return null;
  for (let i = 0; i < ESXI_MAX_ADAPTERS; i++) {
    if (!existing.includes(`eth${i}`)) return `eth${i}`;
  }
  return null;
}

// The names Add Link can offer for a node without a live port list (a design node, an ESXi VM): the computed GNS3 port names,
// the interfaces it already uses, and - for an ESXi VM - the one new adapter the next link would add.
function computedInterfaceChoices(image, knownInterfaces, templates) {
  const spec = image ? templates.gns3_port_specs?.[image] : null;
  const isEsxiVm = !!image && (templates.esxi || []).includes(image);
  const computed = spec ? computeGns3PortNames(spec) : [];
  const names = Array.from(new Set([...computed, ...Object.keys(knownInterfaces || {})]));
  return { names, newAdapter: !spec && isEsxiVm ? nextEsxiAdapterName(names) : null };
}

async function promptForInterface(nodeName, anchor) {
  // The Internet uplink has exactly one port - nothing to choose.
  if (nodesData[nodeName] && isUplinkImage(nodesData[nodeName].image)) {
    if (Object.keys(nodesData[nodeName].interfaces || {}).length) {
      await showAlert(`${nodeName} is an Internet uplink with a single port, and it is already connected.`, { title: "Interface" });
      return null;
    }
    return "nat0";
  }
  let ports = null;
  try {
    const resp = await fetch(apiPath(`/nodes/${encodeURIComponent(nodeName)}/ports`));
    if (resp.ok) {
      ports = await resp.json();
    } else if (resp.status !== 404) {
      // 404 is the expected "no live port list" (an ESXi VM, a design node): the computed list below applies. Anything else is a
      // real failure (GNS3 does not answer, ...), and a computed list could offer ports that are taken or do not exist.
      const detail = (await resp.json().catch(() => ({}))).detail || `HTTP ${resp.status}`;
      await showAlert(`Could not read the ports of ${nodeName}: ${detail}`, { title: "Interface" });
      return null;
    }
  } catch (err) {
    await showAlert(`Could not read the ports of ${nodeName}: ${err}`, { title: "Interface" });
    return null;
  }

  let options, defaultValue;
  if (ports) {
    // GNS3 only knows its own links; the topology file can hold one GNS3 lacks (or a design-only one). An
    // interface that either side uses is taken - the file rejects a second use of it ("used twice").
    const fileInterfaces = nodesData[nodeName]?.interfaces || {};
    const taken = (p) => p.in_use || !!fileInterfaces[p.name];
    const free = ports.filter((p) => !taken(p));
    options = ports.map((p) => ({
      value: p.name,
      label: `${p.name}${taken(p) ? " (in use)" : ""}`,
      disabled: taken(p),
    }));
    defaultValue = free.length ? free[0].name : undefined;
    // An ESXi VM's list is the adapters it has now: the next link adds one more, and the name stays the user's to choose.
    const templates = await ensureTemplatesLoaded();
    if ((templates.esxi || []).includes(nodesData[nodeName]?.image)) {
      const newAdapter = nextEsxiAdapterName(ports.map((p) => p.name));
      if (newAdapter) {
        options.push({ value: newAdapter, label: `${newAdapter} (new adapter)` });
        if (defaultValue === undefined) defaultValue = newAdapter;
      }
      options.push({ value: CUSTOM_INTERFACE, label: "Other name…" });
    }
  } else {
    const node = nodesData[nodeName];
    const knownInterfaces = node?.interfaces || {};
    const templates = await ensureTemplatesLoaded();
    // Every port GNS3 would actually create for this image (computed, never deployed - see computeGns3PortNames), with any
    // already-linked interface folded in and marked in-use even if it somehow isn't one of the computed names (a link made
    // before this image's spec was available, or a spec that's since changed upstream). An ESXi VM has no live port list
    // either: it has the interfaces its links already use, and a new link adds one more (see nextEsxiAdapterName).
    const { names, newAdapter } = computedInterfaceChoices(node?.image, knownInterfaces, templates);
    if (!names.length && !newAdapter) {
      // Nothing is known about this image (for example a GNS3 Cloud or a Docker node, whose ports GNS3 names on demand):
      // the name has to be typed. If the template service did not answer, that is the reason - say so.
      const reason = templates.warnings?.length ? " (the template service did not answer, so no port list is available)" : "";
      return showTextPrompt(`Interface name on ${nodeName}${reason}:`, { title: "Interface" });
    }
    const inUse = (n) => knownInterfaces[n];
    const free = names.filter((n) => !inUse(n));
    options = names.map((n) => ({
      value: n,
      label: `${n}${inUse(n) ? " (in use)" : ""}`,
      disabled: !!inUse(n),
    }));
    if (newAdapter) {
      options.push({ value: newAdapter, label: `${newAdapter} (new adapter)` });
      free.push(newAdapter);
    }
    // The list is computed, not read from a deployed node, so a name it does not contain stays possible.
    options.push({ value: CUSTOM_INTERFACE, label: "Other name…" });
    defaultValue = free.length ? free[0] : undefined;
  }
  const chosen = await showInlineDropdown(options, { title: `Interface on ${nodeName}`, anchor, defaultValue });
  if (chosen === CUSTOM_INTERFACE) {
    return showTextPrompt(`Interface name on ${nodeName}:`, { title: "Interface" });
  }
  return chosen;
}

async function handleLinkModeClick(name, anchor) {
  if (!linkFirstNode) {
    // GNS3 Desktop's own link-drawing order: pick this node's port
    // right away, before the second node is even chosen - not
    // batched at the end like the old flow used to do.
    const if1 = await promptForInterface(name, anchor);
    if (!if1) { exitLinkMode(); return; }
    linkFirstNode = name;
    linkFirstIf = if1;
    document.getElementById("link-mode-hint").textContent =
      `Click the node to connect ${name}:${if1} to (Esc to cancel)`;
    return;
  }
  const node1 = linkFirstNode;
  const if1 = linkFirstIf;
  const node2 = name;
  linkFirstNode = null;
  linkFirstIf = null;
  if (node1 === node2) return;

  const if2 = await promptForInterface(node2, anchor);
  if (!if2) { exitLinkMode(); return; }
  if (!await confirmDisruption(
    `Connect ${node1}:${if1} \u2194 ${node2}:${if2}?\n\n${DISRUPTION_NOTE}`,
    { title: "Add link", confirmLabel: "Connect" }
  )) {
    exitLinkMode();
    return;
  }
  createLink(node1, if1, node2, if2);
}

// A live link takes several seconds (the topology is redeployed); until it is drawn the menubar says what is going on, so
// the canvas not changing yet is not mistaken for "nothing happened".
async function createLink(node1, if1, node2, if2) {
  exitLinkMode();
  if (!designMode) setMenubarMessage(`Adding link ${node1}:${if1} <-> ${node2}:${if2}…`);
  try {
    const resp = await fetchWithDeployGuard((confirm_full_deploy) => fetch(apiPath("/links"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ node1, if1, node2, if2, confirm_full_deploy }),
    }));
    if (resp === null) { // the deploy guard asked and the user said no
      clearMenubarStatus();
      return;
    }
    if (!resp.ok) {
      clearMenubarStatus();
      await showAlert(`Failed to add link: ${await responseReason(resp)}`);
      return;
    }
    const added = await resp.json().catch(() => ({}));
    await loadCanvas();
    clearMenubarStatus();
    await showBuilderWarnings("The link was added, but", added.warnings);
  } catch (err) {
    clearMenubarStatus();
    await showAlert(`Failed to add link: ${err}`);
  }
}

async function deleteLink(node1, if1, node2, if2) {
  if (!designMode) setMenubarMessage(`Deleting link ${node1}:${if1} <-> ${node2}:${if2}…`);
  try {
    const resp = await fetch(
      apiPath(`/links/${encodeURIComponent(node1)}/${encodeURIComponent(node2)}${linkQuery(if1, if2)}`),
      { method: "DELETE" }
    );
    if (!resp.ok) {
      clearMenubarStatus();
      await showAlert(`Failed to delete link: ${await responseReason(resp)}`);
      return;
    }
    await loadCanvas();
    clearMenubarStatus();
  } catch (err) {
    clearMenubarStatus();
    await showAlert(`Failed to delete link: ${err}`);
  }
}

// ---- Network interfaces without a link (ESXi VMs only) ----
// "Add interface…" gives an ESXi VM one more network adapter that no link uses (the Builder hot-adds it, also to a running VM),
// "Remove interface…" takes such an adapter away again. Both run as server jobs like "Add node" (app/edit_jobs.py, kinds
// "add_interface" / "remove_interface") and are followed with waitForNodeJob. GNS3 devices have no such menu entries: their
// ports come from the template.

// The same rule as the Builder's check_interface_name and app/node_names.py validate_interface (the server decides; this only
// spares a round trip): free text - not empty, no leading or trailing whitespace, printable characters only (no control
// characters, no separators other than the plain space), at most 32 characters - and not the name of an existing interface.
// "gi0/1" and "gi0-1" (and names differing only in case) are the same: the Builder writes "/" as "-" in the port group.
const INTERFACE_NAME_MAX_LENGTH = 32;
function interfaceNameProblem(name, existing) {
  if (!name) return "The interface name must not be empty.";
  if (name !== name.trim()) return "The interface name must not start or end with whitespace.";
  if (!/^(?:[^\p{C}\p{Z}]| )+$/u.test(name)) return "The interface name may only contain printable characters.";
  if ([...name].length > INTERFACE_NAME_MAX_LENGTH) return `The interface name must not be longer than ${INTERFACE_NAME_MAX_LENGTH} characters.`;
  const key = (value) => value.replaceAll("/", "-").toLowerCase();
  if (existing.some((other) => key(other) === key(name))) {
    return `An interface named "${name}" already exists (names that differ only in case, or in "/" versus "-", are the same).`;
  }
  return null;
}

function isRunningStatus(status) {
  // a VM bridged into GNS3 reports GNS3's "started", otherwise ESXi's "poweredOn" (see showNodeActions)
  return status === "started" || status === "poweredOn";
}

// The menu entries exist for ESXi VMs of the live lab only (not for GNS3 devices, not in the design canvas).
function interfaceActionsApply(node) {
  return !designMode && !!node && node.environment === "ON_ESXI";
}

// The interfaces a link does not use, in name order.
function unlinkedInterfaces(node) {
  return Object.entries(node?.interfaces || {}).filter(([, neighbour]) => !neighbour).map(([name]) => name).sort();
}

// The ones that may be removed: those without a link - but a VM keeps at least one adapter, so a VM's only interface is never
// offered (this includes the eth0 the Builder gives a VM without any link on its own).
function removableInterfaces(node) {
  return Object.keys(node?.interfaces || {}).length > 1 ? unlinkedInterfaces(node) : [];
}

// What to tell after an interface was added to a VM that is running, or null: its guest has to detect the new card.
function interfaceRescanHint(nodeName, interfaceName, status) {
  if (!isRunningStatus(status)) return null;
  return `The network adapter "${interfaceName}" was added to "${nodeName}" while the VM is running, so its operating system has ` +
    `to detect the new card. Windows and most Linux systems do that on their own; otherwise run this as root in the guest:\n\n` +
    `echo 1 > /sys/bus/pci/rescan\n\nThe card gets no IP address - configuring it in the guest is a separate step.`;
}

async function showInterfaceRescanHint(nodeName, interfaceName) {
  const hint = interfaceRescanHint(nodeName, interfaceName, nodesData[nodeName]?.live?.status);
  if (hint) await showAlert(hint, { title: "Add interface" });
}

// Shows or hides the two entries in the node's popup (called by showNodeActions).
function refreshInterfaceButtons(name) {
  const node = nodesData[name];
  const applies = interfaceActionsApply(node);
  const addBtn = document.getElementById("selected-add-if-btn");
  const removeBtn = document.getElementById("selected-remove-if-btn");
  addBtn.hidden = !applies;
  removeBtn.hidden = !applies || removableInterfaces(node).length === 0;
  addBtn.onclick = () => addInterfaceToNode(name);
  removeBtn.onclick = (evt) => removeInterfaceFromNode(name, { x: evt.clientX, y: evt.clientY });
}

async function addInterfaceToNode(name) {
  const node = nodesData[name];
  if (!interfaceActionsApply(node)) return;
  const existing = Object.keys(node.interfaces || {});
  // the dialog proposes the next free eth<N>; the name stays free text
  const proposed = nextEsxiAdapterName(existing);
  if (!proposed) {
    await showAlert(`"${name}" already has ${existing.length} network adapters - VMware allows at most ${ESXI_MAX_ADAPTERS} per VM.`, { title: "Add interface" });
    return;
  }
  const typed = await showTextPrompt(`Name of the new interface on ${name}:`, { title: "Add interface", defaultValue: proposed });
  if (!typed) return;
  const interfaceName = typed.trim();
  const problem = interfaceNameProblem(interfaceName, existing);
  if (problem) {
    await showAlert(problem, { title: "Add interface" });
    return;
  }
  if (!await confirmDisruption(
    `Add interface "${interfaceName}" to "${name}"?\n\n${DISRUPTION_NOTE}`,
    { title: "Add interface", confirmLabel: "Add" }
  )) return;
  await changeInterface("add_interface", name, interfaceName);
}

async function removeInterfaceFromNode(name, anchor) {
  const node = nodesData[name];
  if (!interfaceActionsApply(node)) return;
  const free = removableInterfaces(node);
  if (free.length === 0) {
    await showAlert(`"${name}" has no interface that can be removed: it has to have no link, and a VM keeps at least one adapter.`, { title: "Remove interface" });
    return;
  }
  const chosen = await showInlineDropdown(
    free.map((interfaceName) => ({ value: interfaceName, label: interfaceName })),
    { title: `Remove an interface of ${name}`, anchor, defaultValue: free[free.length - 1] }
  );
  if (!chosen) return;
  // always asked, whatever the disruption setting says: the adapter and whatever the guest configured on it are gone
  if (!await showConfirm(
    `Remove interface "${chosen}" from "${name}"? Its adapter is taken out of the VM.\n\n${DISRUPTION_NOTE}`,
    { title: "Remove interface", confirmLabel: "Remove", danger: true }
  )) return;
  await changeInterface("remove_interface", name, chosen);
}

// Starts the server job, follows it in the status bar and shows its end.
async function changeInterface(kind, nodeName, interfaceName) {
  const adding = kind === "add_interface";
  const label = `${nodeName}:${interfaceName}`;
  const text = nodeJobText(kind);
  setMenubarBusy(`${text.progress(label)} (deploying live, may take a while)…`);
  try {
    const base = `/nodes/${encodeURIComponent(nodeName)}/interfaces`;
    const resp = await fetchWithDeployGuard((confirm_full_deploy) => (adding
      ? fetch(base, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: interfaceName, background: true, confirm_full_deploy }),
      })
      : fetch(`${base}/${encodeURIComponent(interfaceName)}?background=true${confirm_full_deploy ? "&confirm_full_deploy=true" : ""}`, { method: "DELETE" })));
    if (resp === null) { // the deploy guard asked and the user said no
      clearMenubarStatus();
      return;
    }
    if (!resp.ok) {
      clearMenubarStatus();
      await showAlert(`${text.failed(label)}: ${await responseReason(resp)}`);
      return;
    }
    let done = await resp.json().catch(() => ({}));
    if (resp.status === 202 && done.job_id) done = await waitForNodeJob(done.job_id, label, kind);
    await loadCanvas();
    setMenubarMessage(text.done(label));
    await showBuilderWarnings(text.lead(label), done.warnings);
    if (adding) await showInterfaceRescanHint(nodeName, interfaceName);
    if (selectedName === nodeName) showNodeActions(nodeName);
  } catch (err) {
    clearMenubarStatus();
    await showAlert(`${text.failed(label)}: ${err.message || err}`);
  }
}
