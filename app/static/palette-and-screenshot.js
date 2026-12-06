// [palette-and-screenshot.js] Device palette, node placement and naming, canvas lock, menubar messages, screenshot. Loaded in the order listed in index.html; all scripts share one global scope.
const PALETTE_CATEGORIES = [
  ["ALL", "All Devices"],
  ["ROUTER", "Routers"],
  ["SWITCH", "Switches"],
  ["PC", "End Devices"],
  ["FW", "Firewalls"],
  ["VM", "VMs"],
];
let paletteRoleFilter = "ALL";

async function ensureTemplatesLoaded() {
  if (availableTemplates && !availableTemplates._error) return availableTemplates;
  try {
    const resp = await fetch("/templates");
    if (!resp.ok) {
      // the server says why (for example "ESXi could not be reached"): show that, not just the status code
      const detail = (await resp.json().catch(() => ({}))).detail;
      throw new Error(detail ? `${detail} (HTTP ${resp.status})` : `HTTP ${resp.status}`);
    }
    availableTemplates = await resp.json();
    // The backend names the reason when part of the catalog could not be read (for example the GNS3 template service did not
    // answer): say so on screen, instead of leaving the user with a palette or port picker that is quietly poorer.
    if (availableTemplates.warnings?.length) setMenubarMessage(availableTemplates.warnings.join(" "));
  } catch (err) {
    // kept so the palette can show the reason, but not for good: the next call asks again
    availableTemplates = { gns3: [], esxi: [], gns3_categories: {}, _error: String(err.message || err) };
  }
  return availableTemplates;
}

function renderPaletteList() {
  const list = document.getElementById("palette-list");
  list.innerHTML = "";
  if (!availableTemplates) {
    list.innerHTML = `<div class="palette-empty">Loading devices…</div>`;
    return;
  }
  if (availableTemplates._error) {
    list.innerHTML = `<div class="palette-empty">Failed to load templates: ${availableTemplates._error}</div>`;
    return;
  }
  const roleFilter = paletteRoleFilter === "ALL" ? null : paletteRoleFilter;
  const entries = [];
  for (const group of ["gns3", "esxi"]) {
    for (const name of availableTemplates[group]) {
      const role = classifyTemplateRole(name, group) || "PC";
      if (roleFilter && role !== roleFilter) continue;
      entries.push({ name, role });
    }
  }
  if (!entries.length) {
    list.innerHTML = `<div class="palette-empty">No devices in this category.</div>`;
    return;
  }
  for (const entry of entries) {
    const row = document.createElement("div");
    row.className = "palette-device";
    row.draggable = true;
    if (placementImage === entry.name) row.classList.add("armed");
    const iconWrap = document.createElement("span");
    iconWrap.className = "palette-icon";
    iconWrap.appendChild(buildRoleIconStandalone(isUplinkImage(entry.name) ? "UPLINK" : entry.role, 20));
    const label = document.createElement("span");
    label.textContent = isUplinkImage(entry.name) ? "NAT (Internet uplink)" : entry.name;
    row.appendChild(iconWrap);
    row.appendChild(label);
    row.addEventListener("click", () => armPlacement(entry.name, entry.role, row));
    // Same end result as click-to-arm-then-click-canvas, just via a
    // real HTML5 drag instead - GNS3 Desktop's own device tree works
    // the same way (drag a device onto the topology to place it).
    row.addEventListener("dragstart", (evt) => {
      evt.dataTransfer.effectAllowed = "copy";
      evt.dataTransfer.setData("application/json", JSON.stringify({ image: entry.name, role: entry.role }));
    });
    list.appendChild(row);
  }
}

function armPlacement(image, role, rowEl) {
  if (placementImage === image) {
    clearPlacementMode();
    return;
  }
  placementImage = image;
  placementRole = role;
  document.querySelectorAll(".palette-device.armed").forEach((el) => el.classList.remove("armed"));
  rowEl.classList.add("armed");
  document.getElementById("palette-hint-name").textContent = image;
  document.getElementById("palette-hint").hidden = false;
  document.getElementById("canvas").classList.add("placing");
}

function clearPlacementMode() {
  placementImage = null;
  placementRole = null;
  document.querySelectorAll(".palette-device.armed").forEach((el) => el.classList.remove("armed"));
  document.getElementById("palette-hint").hidden = true;
  document.getElementById("canvas").classList.remove("placing");
}

// Names of nodes whose "Add" is still deploying: not in nodesData yet, but taken.
const pendingNodeNames = new Set();

// A live "Add node" deploys the whole project again and can take many minutes, so the server runs it as a job
// (POST /nodes with "background", see app/edit_jobs.py) and this page polls it. Jobs this page is already following.
const watchedNodeJobs = new Set();
const NODE_JOB_POLL_MS = 2000;
// Polls that may fail one after the other (a restarting backend, a flaky hop) before the wait is given up.
const NODE_JOB_MAX_FAILED_POLLS = 15;

// The server runs three kinds of change as these jobs (app/edit_jobs.py): a new node, and a network adapter of an ESXi VM
// added or removed without a link. What the page says about each: while it runs, when it failed, when it succeeded.
const NODE_JOB_TEXT = {
  add_node: {
    progress: (label) => `Adding "${label}"`,
    short: "add node",
    failed: (label) => `Failed to add node "${label}"`,
    done: (label) => `Added "${label}".`,
    lead: (label) => `"${label}" was added, but`,
    unknown: (label) => `"${label}" was added`,
  },
  add_interface: {
    progress: (label) => `Adding interface "${label}"`,
    short: "add interface",
    failed: (label) => `Failed to add interface "${label}"`,
    done: (label) => `Added interface "${label}".`,
    lead: (label) => `Interface "${label}" was added, but`,
    unknown: (label) => `interface "${label}" was added`,
  },
  remove_interface: {
    progress: (label) => `Removing interface "${label}"`,
    short: "remove interface",
    failed: (label) => `Failed to remove interface "${label}"`,
    done: (label) => `Removed interface "${label}".`,
    lead: (label) => `Interface "${label}" was removed, but`,
    unknown: (label) => `interface "${label}" was removed`,
  },
};
function nodeJobText(kind) {
  return NODE_JOB_TEXT[kind] || NODE_JOB_TEXT.add_node;
}

function formatElapsedSeconds(seconds) {
  const total = Math.max(0, Math.round(seconds || 0));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

// The running jobs this page follows (job id -> {name, job, kind}), so the status bar can say what all of them are doing.
const nodeJobStates = new Map();

function renderNodeJobStatus() {
  const entries = [...nodeJobStates.values()];
  if (entries.length === 0) return;
  if (entries.length === 1) {
    setMenubarBusy(nodeJobBusyText(entries[0].name, entries[0].job, entries[0].kind));
    return;
  }
  const onlyNodes = entries.every(({ kind }) => !kind || kind === "add_node");
  const parts = entries.map(({ name, job, kind }) => {
    const state = `${job.phase === "queued" ? "waiting" : "deploying"} ${formatElapsedSeconds(job.elapsed_seconds)}`;
    return onlyNodes ? `"${name}" ${state}` : `${nodeJobText(kind).short} "${name}" ${state}`;
  });
  setMenubarBusy(onlyNodes ? `Adding ${entries.length} nodes: ${parts.join("; ")}…` : `${entries.length} changes to the lab: ${parts.join("; ")}…`);
}

// What the status bar says about a running job: it may still be waiting behind another change to the lab (only one change
// runs at a time), which is not the same as deploying.
function nodeJobBusyText(name, job, kind) {
  const time = formatElapsedSeconds(job.elapsed_seconds);
  const subject = nodeJobText(kind || job.kind).progress(name);
  if (job.phase === "queued") return `${subject} (waiting for another change to the lab to finish, ${time})…`;
  return `${subject} (deploying live, ${time}, may take a while)…`;
}

// Tells the server a page has shown the end of the job, so a page that opens later is not offered it again. Nothing
// depends on the answer (a read-only user may not POST, the server may be gone): the worst case is that the next page
// that opens is offered the result once more.
function acknowledgeNodeJob(jobId) {
  fetch(`/node-jobs/${jobId}/acknowledge`, { method: "POST" }).catch(() => {});
}

// Waits until the job is over: resolves with the finished job ({status: "done", warnings?}), throws an Error whose message
// is the reason when it failed or could not be followed any more (then the change may still have happened - say so).
// `name` is the job's label (a node's name, or "<node>:<interface>"), `kind` what it does (see NODE_JOB_TEXT).
async function waitForNodeJob(jobId, name, kind = "add_node") {
  const happened = nodeJobText(kind).unknown(name);
  watchedNodeJobs.add(jobId);
  let failedPolls = 0;
  try {
    for (;;) {
      await new Promise((resolve) => setTimeout(resolve, NODE_JOB_POLL_MS));
      let resp;
      try {
        resp = await fetch(`/node-jobs/${jobId}`, { cache: "no-store" });
      } catch (err) {
        if (++failedPolls > NODE_JOB_MAX_FAILED_POLLS) {
          throw new Error(`the server cannot be reached (${err.message || err}); reload the page to see whether ${happened}`);
        }
        continue;
      }
      if (resp.status === 404) {
        throw new Error(`the server no longer knows this job, it was probably restarted; reload the page to see whether ${happened}`);
      }
      if (!resp.ok) {
        if (++failedPolls > NODE_JOB_MAX_FAILED_POLLS) {
          throw new Error(`the progress could not be read (${await responseReason(resp)}); reload the page to see whether ${happened}`);
        }
        continue;
      }
      failedPolls = 0;
      const job = await resp.json();
      if (job.status === "running") {
        nodeJobStates.set(jobId, { name, job, kind });
        renderNodeJobStatus();
        continue;
      }
      acknowledgeNodeJob(jobId);
      if (job.status === "error") throw new Error(job.error || "the deploy failed");
      return job;
    }
  } finally {
    watchedNodeJobs.delete(jobId);
    nodeJobStates.delete(jobId);
  }
}

// A page that was left or reloaded while changes to the lab were running (nodes added, interfaces added or removed): picks
// every job up again (still running, or finished while nobody was looking - a failure must not go unseen) and shows its end.
// Several can run at once, one waiting behind the other.
async function resumeRunningNodeJob() {
  let jobs;
  try {
    const resp = await fetch("/node-jobs/unseen", { cache: "no-store" });
    if (!resp.ok) return;
    jobs = (await resp.json()).jobs || [];
  } catch (error) {
    return;
  }
  jobs = jobs.filter((job) => job.job_id && !watchedNodeJobs.has(job.job_id));
  if (jobs.length === 0) return;
  const kindOf = (job) => job.kind || "add_node";
  const pendingNames = jobs.filter((job) => kindOf(job) === "add_node").map((job) => job.label || "node");
  for (const name of pendingNames) pendingNodeNames.add(name);
  try {
    // All running jobs are followed at the same time (this only polls and updates the status bar) ...
    const outcomes = await Promise.all(jobs.map(async (job) => {
      const name = job.label || "node";
      const kind = kindOf(job);
      try {
        if (job.status === "running") {
          nodeJobStates.set(job.job_id, { name, job, kind });
          renderNodeJobStatus();
          return { name, kind, job: await waitForNodeJob(job.job_id, name, kind) };
        }
        acknowledgeNodeJob(job.job_id);
        if (job.status === "error") throw new Error(job.error || "the deploy failed");
        return { name, kind, job };
      } catch (err) {
        return { name, kind, error: err };
      }
    }));
    // ... and their ends are shown one after the other.
    const succeeded = outcomes.filter((outcome) => !outcome.error);
    if (succeeded.length > 0) {
      await loadCanvas();
      const addedNodes = succeeded.filter((outcome) => outcome.kind === "add_node");
      const sentences = [];
      if (addedNodes.length > 0) sentences.push(`Added ${addedNodes.map((outcome) => `"${outcome.name}"`).join(", ")}.`);
      for (const outcome of succeeded) {
        if (outcome.kind !== "add_node") sentences.push(nodeJobText(outcome.kind).done(outcome.name));
      }
      setMenubarMessage(sentences.join(" "));
    } else {
      clearMenubarStatus();
    }
    for (const outcome of outcomes) {
      const text = nodeJobText(outcome.kind);
      if (outcome.error) {
        await showAlert(`${text.failed(outcome.name)}: ${outcome.error.message || outcome.error}`);
      } else {
        await showBuilderWarnings(text.lead(outcome.name), outcome.job.warnings);
        if (outcome.kind === "add_interface") await showInterfaceRescanHint(outcome.job.node, outcome.job.interface);
      }
    }
  } finally {
    for (const name of pendingNames) pendingNodeNames.delete(name);
  }
}
function nodeNameTaken(name) {
  const key = name.trim().toLowerCase();
  return Object.keys(nodesData).some((n) => n.toLowerCase() === key) ||
    [...pendingNodeNames].some((n) => n.toLowerCase() === key);
}

const ROLE_NAME_PREFIX = { ROUTER: "R", SWITCH: "SW", PC: "PC", FW: "FW", VM: "VM" };
function suggestNodeName(role, image) {
  if (isUplinkImage(image)) {
    if (!nodeNameTaken("Internet")) return "Internet";
    let n = 2;
    while (nodeNameTaken(`Internet${n}`)) n++;
    return `Internet${n}`;
  }
  const prefix = ROLE_NAME_PREFIX[role] || "Node";
  let i = 1;
  while (nodeNameTaken(`${prefix}${i}`)) i++;
  return `${prefix}${i}`;
}

async function placeNodeAt(point) {
  const role = placementRole;
  const image = placementImage;
  clearPlacementMode();
  if (snapToGridEnabled) {
    point = { x: snapToGrid(point.x), y: snapToGrid(point.y) };
  }
  const name = await showTextPrompt(`Name for the new ${image} node:`, {
    title: "Add Node",
    defaultValue: suggestNodeName(role, image),
  });
  if (!name) return;
  if (nodeNameTaken(name)) {
    await showAlert(
      `A node named "${name}" already exists or is just being added. Names must be unique (upper/lower case does not count).`,
      { title: "Add node" }
    );
    return;
  }
  if (!await confirmDisruption(
    `Add "${name}" (${image})?\n\n${DISRUPTION_NOTE}`,
    { title: "Add node", confirmLabel: "Add" }
  )) {
    return;
  }
  setMenubarBusy(designMode ? `Adding "${name}"…` : `Adding "${name}" (deploying live, may take a while)…`);
  pendingNodeNames.add(name);
  try {
    // Live: the server runs the deploy as a job and saves the position itself when it is done, so leaving this page
    // loses nothing. The design canvas only edits a sketch and answers at once.
    const background = !designMode;
    const resp = await fetchWithDeployGuard((confirm_full_deploy) => fetch(apiPath("/nodes"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, role, image, background, x: point.x, y: point.y, confirm_full_deploy }),
    }));
    if (resp === null) { // the deploy guard asked and the user said no
      clearMenubarStatus();
      return;
    }
    if (!resp.ok) {
      clearMenubarStatus();
      await showAlert(`Failed to add node: ${await responseReason(resp)}`);
      return;
    }
    let added = await resp.json().catch(() => ({}));
    let positioned = false;
    if (resp.status === 202 && added.job_id) {
      added = await waitForNodeJob(added.job_id, name);
      positioned = true;
    } else {
      positioned = await saveJson(`the position of "${name}"`, apiPath("/layout"), { name, x: point.x, y: point.y });
    }
    await loadCanvas();
    fitViewToNodes();
    // A failed position save has already put its reason in the menubar: do not overwrite it with "Added".
    if (positioned) setMenubarMessage(`Added "${name}".`);
    await showBuilderWarnings(`"${name}" was added, but`, added.warnings);
  } catch (err) {
    clearMenubarStatus();
    await showAlert(`Failed to add node: ${err.message || err}`);
  } finally {
    pendingNodeNames.delete(name);
  }
}

document.getElementById("palette-hint-cancel").addEventListener("click", clearPlacementMode);

document.querySelectorAll(".palette-cat").forEach((btn) => {
  btn.addEventListener("click", () => {
    paletteRoleFilter = btn.dataset.role;
    document.querySelectorAll(".palette-cat").forEach((b) => b.classList.toggle("active", b === btn));
    renderPaletteList();
  });
});

async function initPalette() {
  await ensureTemplatesLoaded();
  renderPaletteList();
}

function setDevicePaletteVisible(visible) {
  document.getElementById("device-palette").hidden = !visible;
  document.getElementById("toggle-devices-btn").classList.toggle("active", visible);
  if (!visible) clearPlacementMode();
}
document.getElementById("palette-close-btn").addEventListener("click", () => setDevicePaletteVisible(false));
document.getElementById("toggle-devices-btn").addEventListener("click", () => {
  setDevicePaletteVisible(document.getElementById("device-palette").hidden);
});

// Export the whole diagram (nodes, links and drawings) at its own bounds,
// independent of the current zoom and pan. Both formats share one styled SVG.
const SCREENSHOT_PADDING = 40;
const SCREENSHOT_SCALE = 2;
const SCREENSHOT_MAX_DIMENSION = 8000;

function unionBBox(boxes) {
  const real = boxes.filter((b) => b && (b.width > 0 || b.height > 0));
  if (real.length === 0) return { x: 0, y: 0, width: 100, height: 100 };
  const minX = Math.min(...real.map((b) => b.x));
  const minY = Math.min(...real.map((b) => b.y));
  const maxX = Math.max(...real.map((b) => b.x + b.width));
  const maxY = Math.max(...real.map((b) => b.y + b.height));
  return { x: minX, y: minY, width: maxX - minX, height: maxY - minY };
}

// All CSS of the page: inline <style> blocks plus the linked style sheets (the page's CSS lives in /styles.css, so
// there is no <style> element to copy any more).
async function pageCss() {
  const parts = [...document.querySelectorAll("style")].map((el) => el.textContent);
  for (const link of document.querySelectorAll('link[rel="stylesheet"]')) {
    if (new URL(link.href).origin !== window.location.origin) continue;
    try {
      const response = await fetch(link.href);
      if (response.ok) parts.push(await response.text());
    } catch {
      // a style sheet that cannot be read only costs the picture some styling
    }
  }
  return parts.join("\n");
}

async function inlineDiagramIcons(svg) {
  const iconUrls = new Set(Object.values(ROLE_ICON_FILES).map((path) => new URL(path, window.location.href).href));
  const dataUrls = new Map();
  await Promise.all(Array.from(svg.querySelectorAll("image"), async (img) => {
    const xlink = "http://www.w3.org/1999/xlink";
    const href = img.getAttribute("href") || img.getAttributeNS(xlink, "href");
    if (!href || href.startsWith("data:")) return;
    const url = new URL(href, window.location.href);
    if (!iconUrls.has(url.href)) {
      throw new Error("A linked image cannot be exported. Add it as an image file to include it.");
    }
    if (!dataUrls.has(url.href)) {
      dataUrls.set(url.href, (async () => {
        const response = await fetch(url.href, { mode: "same-origin" });
        if (!response.ok) throw new Error(`Could not load diagram image (${response.status}).`);
        const blob = await response.blob();
        return new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(reader.result);
          reader.onerror = () => reject(reader.error);
          reader.readAsDataURL(blob);
        });
      })());
    }
    const dataUrl = await dataUrls.get(url.href);
    img.removeAttributeNS(xlink, "href");
    img.setAttribute("href", dataUrl);
  }));
}

async function buildCanvasDiagram() {
  const layerIds = ["drawings-layer", "links-layer", "nodes-layer"];
  const layers = layerIds.map((id) => document.getElementById(id));
  let content;
  try {
    content = unionBBox(layers.map((el) => el.getBBox()));
  } catch {
    throw new Error("No diagram is visible.");
  }
  const vx = content.x - SCREENSHOT_PADDING;
  const vy = content.y - SCREENSHOT_PADDING;
  const vw = content.width + SCREENSHOT_PADDING * 2;
  const vh = content.height + SCREENSHOT_PADDING * 2;

  const exportSvg = document.createElementNS(SVG_NS, "svg");
  // XMLSerializer emits the SVG namespace from createElementNS.
  exportSvg.setAttribute("viewBox", `${vx} ${vy} ${vw} ${vh}`);
  const pixelScale = Math.min(SCREENSHOT_SCALE, SCREENSHOT_MAX_DIMENSION / Math.max(vw, vh, 1));
  const width = Math.round(vw * pixelScale);
  const height = Math.round(vh * pixelScale);
  exportSvg.setAttribute("width", width);
  exportSvg.setAttribute("height", height);

  const styleEl = document.createElementNS(SVG_NS, "style");
  styleEl.textContent = await pageCss();
  exportSvg.appendChild(styleEl);

  const bg = document.createElementNS(SVG_NS, "rect");
  bg.setAttribute("x", vx);
  bg.setAttribute("y", vy);
  bg.setAttribute("width", vw);
  bg.setAttribute("height", vh);
  bg.setAttribute("fill", "var(--canvas-bg)");
  exportSvg.appendChild(bg);

  for (const layer of layers) {
    exportSvg.appendChild(layer.cloneNode(true));
  }
  await inlineDiagramIcons(exportSvg);
  const svgText = new XMLSerializer().serializeToString(exportSvg);
  return { svgBlob: new Blob([svgText], { type: "image/svg+xml;charset=utf-8" }), width, height };
}

function downloadDiagram(blob, extension) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  const stamp = new Date().toISOString().replace(/[:.]/g, "-");
  const projectMeta = document.getElementById("project-meta").textContent.split(" @ ")[0].trim();
  const safeName = (projectMeta || "topology").replace(/[^\w.-]+/g, "_");
  a.href = url;
  a.download = `${safeName}-${stamp}.${extension}`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function takeCanvasScreenshot() {
  let svgUrl;
  try {
    const { svgBlob, width, height } = await buildCanvasDiagram();
    svgUrl = URL.createObjectURL(svgBlob);
    const image = new Image();
    await new Promise((resolve, reject) => {
      image.onload = resolve;
      image.onerror = () => reject(new Error("Failed to rasterize canvas SVG"));
      image.src = svgUrl;
    });
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
    const pngBlob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
    if (!pngBlob) throw new Error("The browser could not encode the PNG.");
    downloadDiagram(pngBlob, "png");
  } catch (err) {
    setMenubarMessage(`Screenshot failed: ${err.message}`);
  } finally {
    if (svgUrl) URL.revokeObjectURL(svgUrl);
  }
}

async function exportCanvasSvg() {
  try {
    const { svgBlob } = await buildCanvasDiagram();
    downloadDiagram(svgBlob, "svg");
  } catch (err) {
    setMenubarMessage(`SVG export failed: ${err.message}`);
  }
}

// --- Device list (CSV) ---

// One cell of the CSV. A text that starts with = + - @ (or a tab / carriage return) would be run as a formula by a spreadsheet,
// so it gets a leading apostrophe; quotes, commas and line breaks are quoted the usual way.
function csvCell(value) {
  let text = value === null || value === undefined ? "" : String(value);
  if (/^[=+\-@\t\r]/.test(text)) text = `'${text}`;
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

// The topology as a table, one row per device ordered by name: name, role, image, environment, the live status (empty in the design
// canvas or without live data) and every link as "interface -> peer (peer interface)".
function deviceListCsv(nodes) {
  const rows = [["Name", "Role", "Image", "Environment", "Status", "Links"]];
  const ordered = [...nodes].sort((a, b) => String(a.name).localeCompare(String(b.name), undefined, { numeric: true }));
  for (const node of ordered) {
    const links = (node.links || []).map((l) => `${l.interface} -> ${l.peer} (${l.peer_interface})`).join("; ");
    rows.push([node.name, node.role, node.image, node.environment, node.live && node.live.status ? node.live.status : "", links]);
  }
  return rows.map((row) => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
}

function exportDeviceList() {
  const nodes = Object.values(nodesData);
  if (!nodes.length) {
    setMenubarMessage("There are no devices to list yet.");
    return;
  }
  // the byte order mark makes Excel read the file as UTF-8
  downloadDiagram(new Blob(["\uFEFF", deviceListCsv(nodes)], { type: "text/csv;charset=utf-8" }), "csv");
}

document.getElementById("export-devices-btn").addEventListener("click", exportDeviceList);
document.getElementById("take-screenshot-btn").addEventListener("click", () => { takeCanvasScreenshot(); });
document.getElementById("export-svg-btn").addEventListener("click", () => { exportCanvasSvg(); });

// Loading feedback for slow, live-deploying actions - shown next to
// the menu bar's own buttons rather than a full-page overlay, since
// everything else (canvas, palette, topology list) stays usable while
// an import or add-node deploy is running in the background.
// Locks the canvas (and the palette / device list beside it) while something replaces the whole project: an import
// deletes and redeploys devices, so clicking, dragging or deleting on the old picture would act on things that are
// going away. unlockCanvas() runs in a finally - a failed import must never leave the page locked.
let canvasLocked = false;
function lockCanvas(text) {
  canvasLocked = true;
  if (linkMode) exitLinkMode();
  if (placementImage) clearPlacementMode();
  if (drawMode) { drawDraft = null; renderDrawings(); setDrawMode(null); }
  deselectNode();
  document.getElementById("canvas-lock-text").textContent = text;
  document.getElementById("canvas-lock").hidden = false;
  document.body.classList.add("canvas-locked");
}
function unlockCanvas() {
  canvasLocked = false;
  document.getElementById("canvas-lock").hidden = true;
  document.body.classList.remove("canvas-locked");
}

function setMenubarBusy(text) {
  const el = document.getElementById("menubar-status");
  el.classList.remove("menubar-error");
  el.innerHTML = "";
  const spinner = document.createElement("span");
  spinner.className = "menubar-spinner";
  const label = document.createElement("span");
  label.textContent = text;
  el.appendChild(spinner);
  el.appendChild(label);
}
// completed/total: see app/import_jobs.py's own docstring - this is a
// best-effort approximation from live-polling ESXi/GNS3 state, not a
// real callback from the deploy itself, so it can legitimately dip
// before climbing (a non-incremental deploy resets everything first).
function setMenubarProgress(text, completed, total, detail = "") {
  const el = document.getElementById("menubar-status");
  el.classList.remove("menubar-error");
  el.innerHTML = "";
  const track = document.createElement("span");
  track.className = "menubar-progress-track";
  const fill = document.createElement("span");
  fill.className = "menubar-progress-fill";
  // Never 100 % while the job still runs: the last devices are created, the rest (links, VLANs, checks) is not done.
  const pct = total > 0 ? Math.min(detail ? 99 : 100, Math.round((completed / total) * 100)) : 0;
  fill.style.width = `${pct}%`;
  track.appendChild(fill);
  const label = document.createElement("span");
  label.textContent = total > 0 ? `${text} ${completed}/${total} (${pct}%)${detail ? " - " + detail : ""}` : text;
  el.appendChild(track);
  el.appendChild(label);
}
// Wording that marks a message as a failure - shown in red. Pass
// {error: true/false} to override the guess for an odd phrasing.
const MENUBAR_ERROR_PATTERN = /\b(failed|failure|error|couldn't|can't|cannot|unavailable|refused|add a valid host|save this design)\b/i;
function setMenubarMessage(text, opts = {}) {
  const el = document.getElementById("menubar-status");
  el.replaceChildren();
  if (text) {
    const label = document.createElement("span");
    label.textContent = text;
    label.title = text; // the menu bar shows at most two lines of it
    // A small x clears the message - nothing else does, until the next one replaces it.
    const close = document.createElement("button");
    close.type = "button";
    close.className = "menubar-dismiss";
    close.textContent = "\u00d7";
    close.setAttribute("aria-label", "Dismiss message");
    close.addEventListener("click", clearMenubarStatus);
    el.appendChild(label);
    if (opts.action) {
      const action = document.createElement("button");
      action.type = "button";
      action.className = "toolbar-btn";
      action.textContent = opts.action.label;
      action.addEventListener("click", async () => {
        if (action.disabled) return;
        action.disabled = true;
        try {
          await opts.action.onClick();
          action.remove();
        } catch (error) {
          setMenubarMessage(error.message, { error: true });
        } finally {
          action.disabled = false;
        }
      });
      el.appendChild(action);
    }
    el.appendChild(close);
  }
  el.classList.toggle("menubar-error", opts.error ?? MENUBAR_ERROR_PATTERN.test(text));
}
function clearMenubarStatus() {
  const el = document.getElementById("menubar-status");
  el.replaceChildren();
  el.classList.remove("menubar-error");
}
