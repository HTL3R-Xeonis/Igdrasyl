// [import-and-generate.js] Project import progress, the landing view with generate-via-LLM and the design tiles. Loaded in the order listed in index.html; all scripts share one global scope.
const IMPORT_POLL_INTERVAL_MS = 1200;

// "3:05 - creating WINSRV" / "3:05 - finishing (...)": the elapsed time and what the deploy is busy with, so a bar that
// stands still (a big Windows image takes minutes) does not look hung.
function importProgressDetail(body) {
  const seconds = body.elapsed_seconds || 0;
  const clock = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  const pending = body.pending || [];
  if (pending.length) {
    const shown = pending.slice(0, 3).join(", ") + (pending.length > 3 ? ` +${pending.length - 3}` : "");
    return `${clock}, still to create: ${shown}`;
  }
  return `${clock}, ${body.phase || "working"}`;
}

// One poll of a background job. A refusal (the job is unknown after a server restart, a proxy error, ...) is thrown with the
// server's reason: returning its body would look like a job that ended, and the caller would report a success.
async function jobStatus(url) {
  const resp = await fetch(url);
  if (!resp.ok) throw new Error(`The job status could not be read: ${await responseReason(resp)}`);
  const body = await resp.json();
  if (typeof body.status !== "string") throw new Error("The job status could not be read: the answer has no status");
  return body;
}

// Polls GET /project/import/{jobId} (see app/import_jobs.py) until it
// leaves "running", updating the menubar progress bar on every tick.
// Resolves with the final job body either way ("done" or "error") -
// callers branch on .status rather than this throwing, since a failed
// import is an expected, handleable outcome, not a network exception.
const watchedImportJobs = new Set(); // jobs this page is polling right now, so a returning page does not watch one twice
async function pollImportJob(jobId) {
  watchedImportJobs.add(jobId);
  try {
    while (true) {
      const body = await jobStatus(`/project/import/${jobId}`);
      if (body.status !== "running") {
        // The server keeps the end of a job for a page that opens later, until one has shown it (see resumeRunningImport).
        fetch(`/project/import/${jobId}/acknowledge`, { method: "POST" }).catch(() => {});
        return body;
      }
      setMenubarProgress("Importing project…", body.completed, body.total, importProgressDetail(body));
      await new Promise((resolve) => setTimeout(resolve, IMPORT_POLL_INTERVAL_MS));
    }
  } finally {
    watchedImportJobs.delete(jobId);
  }
}

// Polls GET /gns3-vm/deploy/{jobId} (see app/gns3_vm_deploy_jobs.py)
// until it leaves "running". No completed/total here (see that
// module's own docstring on why) - just a coarse stage name shown as
// plain busy text instead of a progress bar.
async function pollGns3VmDeployJob(jobId) {
  while (true) {
    const body = await jobStatus(`/gns3-vm/deploy/${jobId}`);
    if (body.status !== "running") return body;
    setMenubarBusy(`Deploying GNS3 VM: ${body.stage}…`);
    await new Promise((resolve) => setTimeout(resolve, IMPORT_POLL_INTERVAL_MS));
  }
}

let exportingGns3Project = false;
async function exportNativeGns3Project(event) {
  event.preventDefault();
  if (exportingGns3Project) return;
  exportingGns3Project = true;
  try {
    if (!await showConfirm(
      "All devices in this GNS3 project must be stopped before exporting. If any are running, cancel and stop them first. Continue with the export?",
      { title: "Export GNS3 project", confirmLabel: "Export" }
    )) return;
    setMenubarBusy("Preparing GNS3 project export…");
    // Fetch first so a refused export is shown here instead of navigating to an error page.
    const response = await fetch("/export/gns3project");
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(typeof body.detail === "string" ? body.detail : `Export failed (HTTP ${response.status}).`);
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = /filename="([^"]+)"/i.exec(response.headers.get("Content-Disposition") || "")?.[1] || "topology.gns3project";
    document.body.appendChild(link);
    try { link.click(); }
    finally {
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    }
    setMenubarMessage("GNS3 project exported.");
  } catch (error) {
    setMenubarMessage(`GNS3 export failed: ${error.message}`, { error: true });
    await showAlert(error.message, { title: "Export GNS3 project" });
  } finally {
    exportingGns3Project = false;
  }
}
document.getElementById("export-gns3-btn").addEventListener("click", exportNativeGns3Project);

document.getElementById("deploy-gns3-vm-btn").addEventListener("click", async () => {
  if (!await showConfirm(
    `Replace the GNS3 VM with a freshly imported one from its OVA?\n\n` +
    `If a VM by that name already exists, it's powered off and renamed ` +
    `as a timestamped backup before the new one is imported - this ` +
    `takes several minutes and the GNS3 VM (and every node on it) is ` +
    `unavailable throughout.`,
    { title: "Deploy Fresh GNS3 VM", confirmLabel: "Deploy", danger: true }
  )) {
    return;
  }

  // A second, separate confirmation - deleting the old VM is permanent
  // and irreversible, unlike the deploy itself (which always leaves the
  // old one as a recoverable backup on its own). Declining this still
  // proceeds with the deploy, just without deleting the backup - same
  // as before this option existed.
  const deleteOldVm = await showConfirm(
    `The deploy starts now. What should happen to the old VM once the new ` +
    `one is confirmed working?\n\n` +
    `"Keep as backup" leaves it powered off under a timestamped name. ` +
    `"Delete old VM" removes it permanently - that cannot be undone.`,
    { title: "Old VM", confirmLabel: "Delete old VM", cancelLabel: "Keep as backup", danger: true }
  );

  setMenubarBusy("Starting GNS3 VM deploy…");
  try {
    const resp = await fetch("/gns3-vm/deploy", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ delete_old_vm: deleteOldVm }),
    });
    if (!resp.ok) {
      setMenubarMessage(`Deploy failed: ${await responseReason(resp)}`);
      return;
    }
    const { job_id } = await resp.json();
    const result = await pollGns3VmDeployJob(job_id);
    if (result.status === "error") {
      setMenubarMessage(`GNS3 VM deploy failed: ${result.error}`);
      return;
    }
    setMenubarMessage(
      `GNS3 VM deployed at ${result.ip_address}` +
      (deleteOldVm ? " (old VM deleted)." : ".")
    );
    await loadCanvas();
  } catch (err) {
    setMenubarMessage(`Deploy failed: ${err}`);
  }
});

document.getElementById("import-project-btn").addEventListener("click", () => {
  document.getElementById("import-project-input").click();
});

document.getElementById("import-project-input").addEventListener("change", async (evt) => {
  const input = evt.target;
  const file = input.files[0];
  input.value = ""; // allow re-selecting the same file next time
  if (!file) return;

  const importWarning = incrementalDeploy
    ? `This deploys the bundle's topology live, incrementally - it ` +
      `creates whatever's missing and reuses anything already running ` +
      `with a matching name, but never removes anything. This briefly ` +
      `disrupts every already-running ESXi-bridged Cloud connection, ` +
      `same as adding a node/link, and may take a while.`
    : `This deploys the bundle's topology live as a FULL, ` +
      `non-incremental deploy (the server's incremental_deploy setting ` +
      `is off) - it resets the ESXi vSwitch and redeploys every device ` +
      `from scratch, even ones that already exist by name. Anything ` +
      `currently running that isn't in this bundle may be deleted. ` +
      `This is more disruptive than a normal import and may take a ` +
      `while.`;
  // Whether this push happens automatically is the bundle's own choice
  // (manifest.json's auto_config_push, set when it was built), not
  // something visible here before upload - the note stays generic
  // rather than claiming either way.
  const autoPushNote = ` If this project file has auto_config_push ` +
    `enabled, its device configs also get pushed automatically right ` +
    `after the deploy succeeds - you'll see the results in the Config ` +
    `Push panel afterward either way.`;
  // On a host that deploys everything anew the import deletes what the bundle does not contain: name those devices,
  // and ask even when the disruption warnings are switched off - this one cannot be undone.
  let removed = [];
  let previewProblem = "";
  try {
    const previewData = new FormData();
    previewData.append("file", file);
    const preview = await fetch("/project/import/preview", { method: "POST", body: previewData });
    if (preview.ok) removed = (await preview.json()).removed || [];
    else previewProblem = await responseReason(preview);
  } catch (err) {
    previewProblem = err.message || String(err);
  }
  // Without the preview the list of devices an import would delete is unknown: say so in the confirmation.
  const previewNote = previewProblem
    ? `\n\nNote: which devices this import would remove could not be checked (${previewProblem}).`
    : "";
  const importMessage = `Import "${file.name}"?\n\n${importWarning}${autoPushNote}${previewNote}`;
  const confirmed = removed.length
    ? await showConfirm(
      `Import "${file.name}"?\n\nThis host deploys everything anew (full deploy: the ESXi vSwitch is reset and every ` +
      `device is redeployed from scratch, which may take a while). These devices of the current project are not in ` +
      `the bundle and will be DELETED, together with their VMs: ${removed.join(", ")}.\n\n${autoPushNote.trim()}`,
      { title: "Import project - deletes devices", confirmLabel: "Delete and import", danger: true })
    : await confirmDisruption(importMessage, { title: "Import project", confirmLabel: "Import" });
  if (!confirmed) {
    return;
  }

  setMenubarBusy("Starting import…");
  lockCanvas("Import running - the canvas is locked until it is done");
  try {
    const formData = new FormData();
    formData.append("file", file);
    const resp = await fetch("/project/import", { method: "POST", body: formData });
    if (!resp.ok) {
      setMenubarMessage(`Import failed: ${await responseReason(resp)}`);
      return;
    }
    const { job_id } = await resp.json();
    const result = await pollImportJob(job_id);
    if (result.status === "error") {
      setMenubarMessage(`Import failed: ${result.error}`);
      return;
    }
    await loadCanvas();
    // Import already updated the server's own drawings state - use the
    // response directly rather than relying on loadCanvas's own
    // fetch-once guard, which would skip re-fetching here otherwise.
    if (Array.isArray(result.drawings)) {
      drawingsLoaded = true;
      drawings = result.drawings;
      drawIdCounter = Math.max(0, ...drawings.map((d) => d.id || 0));
      selectedDrawingId = null;
      renderDrawings();
    }

    if (Array.isArray(result.push_results)) {
      // The bundle's own manifest.json had auto_config_push enabled -
      // the server already ran config-push itself, so show what
      // happened instead of asking to load-then-manually-push.
      document.getElementById("push-input").value = JSON.stringify(result.configs, null, 2);
      renderPushResults(result.push_results);
      showTab("push");
      const failed = result.push_results.filter((r) => !r.ok).length;
      setMenubarMessage(
        `Imported "${result.manifest.project_name || file.name}" and pushed ` +
        `${result.push_results.length} device config(s)` +
        (failed ? ` (${failed} failed)` : "") + "."
      );
    } else {
      const configEntries = Object.entries(result.configs || {});
      if (configEntries.length && await showConfirm(
        `Load ${configEntries.length} device config(s) from this project into Config Push?`,
        { title: "Import project", confirmLabel: "Load" }
      )) {
        document.getElementById("push-input").value = JSON.stringify(result.configs, null, 2);
      }
      setMenubarMessage(`Imported "${result.manifest.project_name || file.name}".`);
    }
    fitViewToNodes();
    await showBuilderWarnings("The project was imported, but", result.warnings);
  } catch (err) {
    setMenubarMessage(`Import failed: ${err}`);
  } finally {
    unlockCanvas();
  }
});

// Landing page - the app's own entry point, a grid of clickable host
// tiles, one per uploaded settings.yml profile (see
// app/settings_profiles.py). #app-view (the whole existing
// menubar+canvas UI) and #landing-view are mutually exclusive.
// Settings is a process-global loaded once at startup, so entering a
// host that isn't already active restarts the whole server against
// its settings file rather than swapping config in place - see that
// module's own docstring.
function showLandingView() {
  designMode = false;
  document.getElementById("app-view").hidden = true;
  document.getElementById("landing-view").hidden = false;
  loadLandingHostGrid();
  showAppVersion();
}

// True only in the gateway deployment: /gateway/health is answered by the gateway process itself, a backend (or the
// single-process app) has no such route. Cached; any failure counts as "not the gateway" (the old behaviour).
let gatewayModeCache = null;
async function isGatewayMode() {
  if (gatewayModeCache === null) {
    try { gatewayModeCache = (await fetch("/gateway/health", { cache: "no-store" })).ok; }
    catch (error) { gatewayModeCache = false; }
  }
  return gatewayModeCache;
}

// Whether to skip the main menu after "?enter=1" (set by the login and by the server picker's Activate): the host must be
// active. The gateway deployment has chosen one server for this browser; the single-process app only counts as "chosen"
// when exactly one host is usable there.
async function shouldAutoEnter() {
  const health = await fetch("/health", { cache: "no-store" }).then(r => (r.ok ? r.json() : null));
  if (!health || !health.esxi_ip) return false;
  if (await isGatewayMode()) return true;
  const profiles = await fetch("/settings-profiles", { cache: "no-store" }).then(r => (r.ok ? r.json() : []));
  const usable = profiles.filter(profile => !profile.error);
  return usable.length === 1 && usable[0].active === true;
}

// The page's first view. Without ?enter=1 this is the main menu exactly as before (reload, Back, bookmark, the Main Menu
// button); with it the chosen server's canvas opens directly. The flag is removed from the address bar at once so a
// reload inside the canvas behaves like any other reload.
async function startView() {
  const params = new URLSearchParams(window.location.search);
  const wantsEnter = params.has("enter");
  if (wantsEnter) {
    params.delete("enter");
    const rest = params.toString();
    history.replaceState(null, "", window.location.pathname + (rest ? `?${rest}` : "") + window.location.hash);
  }
  try {
    if (wantsEnter && await shouldAutoEnter()) {
      await openLiveCanvas();
      return;
    }
  } catch (error) {
    // fall back to the main menu below: never a broken page
  } finally {
    document.documentElement.classList.remove("enter-pending");
  }
  showLandingView();
}

// Gateway deployment only: the entries that lead back to the server picker.
async function showSwitchServerEntries() {
  if (!await isGatewayMode()) return;
  for (const id of ["switch-server-btn", "landing-switch-server"]) {
    const el = document.getElementById(id);
    if (el) {
      el.hidden = false;
      el.addEventListener("click", () => window.location.assign("/pick-backend"));
    }
  }
}

// Plain text next to the footer links, from the backend's own /health
// (app/version.py) - stays empty (and hidden by CSS) if /health fails.
async function showAppVersion() {
  const label = document.getElementById("landing-version");
  try {
    const { version } = await fetch("/health", { cache: "no-store" }).then(r => r.json());
    label.textContent = version ? `v${version}` : "";
  } catch (error) {
    label.textContent = "";
  }
}

// Toggles the handful of menu items that only make sense against a
// real, deployed host - nothing under /design/* has a live GNS3/ESXi
// connection to import into, reload, or push configs to.
function applyDesignModeUI() {
  document.getElementById("menubar-mode-badge").hidden = !designMode;
  // Dims the topology summary + console area: a sketch has no live
  // status/console/screen, so the list only ever reads "no live data"
  // and the console placeholder's own advice ("open its Console or
  // Screen") never applies there - individual buttons are already
  // disabled per node (showNodeActions), this is just the visual cue
  // for the panel as a whole. Note/Delete stay fully usable, just a
  // little dimmed along with everything else.
  document.body.classList.toggle("design-mode", designMode);
  document.getElementById("open-library-project-btn").hidden = !designMode;
  document.getElementById("save-library-project-btn").hidden = !designMode;
  document.getElementById("project-snapshots-btn").hidden = !designMode;
  document.getElementById("deploy-library-project-btn").hidden = !designMode;
  document.getElementById("clear-design-btn").hidden = !designMode;
  document.getElementById("design-project-separator").hidden = !designMode;
  document.getElementById("export-project-btn").href = designMode ? "/design/export" : "/project/export";
  document.getElementById("export-gns3-btn").hidden = designMode;
  document.getElementById("import-project-btn").hidden = designMode;
  document.getElementById("reload-gns3-btn").hidden = designMode;
  document.getElementById("deploy-gns3-vm-btn").hidden = designMode;
  document.getElementById("health-check-btn").hidden = designMode;
  document.getElementById("connectivity-test-btn").hidden = designMode;
  document.getElementById("hold-project-btn").hidden = designMode;
  document.getElementById("find-orphans-btn").hidden = designMode;
  document.getElementById("tab-push").hidden = designMode;
  document.getElementById("nodes-menu").hidden = designMode;
  document.getElementById("stage-changes-btn").hidden = designMode || stagingActive;
  if (designMode) showTab("console");
}

document.getElementById("clear-design-btn").addEventListener("click", async () => {
  const ok = await showConfirm("Remove every device, link and drawing from this sketch? Edit > Undo brings it back.", {
    title: "Clear topology", danger: true, confirmLabel: "Clear",
  });
  if (!ok) return;
  const resp = await fetch("/design/reset", { method: "POST" });
  if (!resp.ok) {
    await showAlert(`Clearing the topology failed: ${(await resp.json().catch(() => ({}))).detail || resp.status}`, { title: "Clear topology" });
    return;
  }
  drawingsLoaded = false;
  deselectNode();
  if (typeof refreshCurrentDesignProject === "function") await refreshCurrentDesignProject();
  await loadCanvas();
  refreshHistoryState();
  setMenubarMessage("Topology cleared.");
});

async function enterDesignMode() {
  designMode = true;
  drawingsLoaded = false;
  initialFitDone = false;
  applyDesignModeUI();
  document.getElementById("landing-view").hidden = true;
  document.getElementById("app-view").hidden = false;
  try {
    if (typeof refreshCurrentDesignProject === "function") await refreshCurrentDesignProject();
    await loadCanvas();
  } catch (err) {
    setWarningBanner(`Failed to load design sketch: ${err}`);
  }
  resumeRunningImport();
}

const GENERATE_POLL_INTERVAL_MS = 1500;

function setLandingGenerateStatus(text, warnings) {
  const el = document.getElementById("landing-generate-status");
  if (!text) { el.hidden = true; el.innerHTML = ""; return; }
  el.hidden = false;
  el.textContent = text;
  for (const warning of warnings || []) {
    const w = document.createElement("div");
    w.className = "landing-generate-warning";
    w.textContent = warning;
    el.appendChild(w);
  }
}

function validateGenerateAttachments(prompt, files) {
  if (!prompt && !files.length) return "Enter a prompt or select at least one file.";
  if (files.length > 5) return "Choose at most 5 files.";
  if (files.some((file) => !/\.(pdf|png|jpe?g|docx|txt|md|csv)$/i.test(file.name))) {
    return "Choose PDF, PNG, JPEG, Word (.docx), TXT, Markdown or CSV files.";
  }
  if (files.some((file) => file.size === 0)) return "Attachments must not be empty.";
  if (files.reduce((total, file) => total + file.size, 0) > 10 * 1024 * 1024) {
    return "Attachments may total at most 10 MiB.";
  }
  return "";
}

// POST /design/generate replaces whatever design sketch currently
// exists (see app/generate_jobs.py) - confirm first, same as any other
// destructive action, rather than silently discarding in-progress work.
async function promptAndGenerateTopology() {
  // If the current design cannot be read, say so and stop: generating would replace a sketch nobody could confirm.
  const current = await fetchJsonOrWarn("the current design", "/design/topology", []);
  if (!current.ok) return;
  const existing = current.data;
  if (existing.length && !await showConfirm(
    `Generating a new topology replaces the current design sketch ` +
    `(${existing.length} node(s)). Continue?`,
    { title: "Generate via LLM", confirmLabel: "Replace", danger: true }
  )) {
    return;
  }

  const input = await showTextareaPrompt("", {
    title: "Generate via LLM",
    placeholder: "Describe the topology you want",
    confirmLabel: "Generate",
    attachments: {
      accept: ".pdf,.png,.jpg,.jpeg,.docx,.txt,.md,.csv",
      validate: validateGenerateAttachments,
      isScreenshot: (file) => /\.(png|jpe?g)$/i.test(file.name),
    },
  });
  if (!input) return;
  const { prompt, files, matchScreenshotLayout } = input;

  setLandingGenerateStatus("Starting generation…");
  try {
    let endpoint = "/design/generate";
    let request = {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ prompt }),
    };
    if (files.length) {
      const body = new FormData();
      body.append("prompt", prompt);
      if (matchScreenshotLayout) body.append("match_screenshot_layout", "true");
      for (const file of files) body.append("files", file);
      endpoint += "/attachments";
      request = { method: "POST", body };
    }
    const resp = await fetch(endpoint, request);
    if (!resp.ok) {
      setLandingGenerateStatus(null);
      await showAlert(`Generate failed: ${await responseReason(resp)}`, { title: "Generate via LLM" });
      return;
    }
    const { job_id } = await resp.json();

    let body;
    while (true) {
      body = await jobStatus(`/design/generate/${job_id}`);
      if (body.status !== "running") break;
      setLandingGenerateStatus(
        `Generating (attempt ${body.attempt}/${body.max_attempts})…`,
        body.warnings
      );
      await new Promise((resolve) => setTimeout(resolve, GENERATE_POLL_INTERVAL_MS));
    }

    setLandingGenerateStatus(null);
    if (body.status === "error") {
      await showAlert(`Generate failed: ${body.error}`, { title: "Generate via LLM" });
      return;
    }
    await enterDesignMode();
  } catch (err) {
    setLandingGenerateStatus(null);
    await showAlert(`Generate failed: ${err}`, { title: "Generate via LLM" });
  }
}

async function loadLandingHostGrid() {
  const grid = document.getElementById("landing-host-grid");
  grid.textContent = "Loading…";
  let profiles;
  try {
    profiles = await fetch("/settings-profiles").then((r) => r.json());
  } catch (err) {
    grid.textContent = `Failed to load hosts: ${err}`;
    return;
  }

  grid.innerHTML = "";
  for (const profile of profiles) grid.appendChild(buildHostTile(profile));
  grid.appendChild(buildAddHostTile());

  const actionsGrid = document.getElementById("landing-actions-grid");
  actionsGrid.innerHTML = "";
  actionsGrid.appendChild(buildDesignTile());
  actionsGrid.appendChild(buildGenerateTile());
  const hostDesign = document.createElement("button");
  hostDesign.type = "button";
  hostDesign.className = "landing-host-tile add-tile";
  appendTileText(hostDesign, "Create/Design a Host");
  hostDesign.addEventListener("click", () => openConnectionSettings());
  actionsGrid.appendChild(hostDesign);
}

function appendTileText(tile, title) {
  const name = document.createElement("div");
  name.className = "landing-host-name";
  name.textContent = title;
  tile.appendChild(name);
}

function buildDesignTile() {
  const tile = document.createElement("button");
  tile.type = "button";
  tile.className = "landing-host-tile add-tile";
  appendTileText(tile, "Design a Topology");
  tile.addEventListener("click", () => enterDesignMode());
  return tile;
}

function buildGenerateTile() {
  const tile = document.createElement("button");
  tile.type = "button";
  tile.className = "landing-host-tile add-tile";
  appendTileText(tile, "Generate via LLM");
  tile.addEventListener("click", () => promptAndGenerateTopology());
  return tile;
}

function buildHostTile(profile) {
  const tile = document.createElement("div");
  tile.className = "landing-host-tile";
  // Only a broken settings file gets a tooltip - its error text isn't
  // shown anywhere else on the tile.
  if (profile.error) tile.title = `${profile.filename}: ${profile.error}`;

  const deleteBtn = document.createElement("button");
  deleteBtn.className = "landing-host-delete-btn";
  deleteBtn.textContent = "Delete";
  deleteBtn.addEventListener("click", (evt) => {
    evt.stopPropagation();
    deleteHostProfile(profile.filename);
  });
  tile.appendChild(deleteBtn);
  const settingsBtn = document.createElement("button");
  settingsBtn.className = "toolbar-btn";
  settingsBtn.textContent = "Settings";
  settingsBtn.setAttribute("aria-label", `Settings for ${profile.filename}`);
  settingsBtn.addEventListener("click", (evt) => {
    evt.stopPropagation();
    openConnectionSettings(profile.filename);
  });
  tile.appendChild(settingsBtn);
  const projectBtn = document.createElement("button");
  projectBtn.className = "toolbar-btn";
  projectBtn.textContent = "Project";
  projectBtn.setAttribute("aria-label", `Project for ${profile.filename}`);
  projectBtn.addEventListener("click", evt => { evt.stopPropagation(); openProjectSelection(profile.filename); });
  tile.appendChild(projectBtn);


  const icon = document.createElement("img");
  icon.className = "landing-host-icon";
  icon.src = "/host-server-icon.svg";
  icon.alt = "";
  tile.appendChild(icon);

  // The ESXi IP (from inside the settings file) identifies a host far
  // better than its settings.yml filename does.
  const name = document.createElement("div");
  name.className = "landing-host-name";
  name.textContent = profile.error ? "invalid settings file" : (profile.esxi_ip || profile.filename);
  tile.appendChild(name);

  tile.tabIndex = 0;
  tile.setAttribute("aria-label", `Open host ${profile.esxi_ip || profile.filename}`);
  tile.addEventListener("keydown", event => {
    if (event.target === tile && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault(); enterHost(profile.filename, profile.active);
    }
  });
  tile.addEventListener("click", () => enterHost(profile.filename, profile.active));
  return tile;
}

function buildAddHostTile() {
  const tile = document.createElement("button");
  tile.type = "button";
  tile.className = "landing-host-tile add-tile";
  appendTileText(tile, "Add host");
  tile.addEventListener("click", () => document.getElementById("landing-upload-input").click());
  return tile;
}

let connectionFilename = null;
let connectionBusy = false;
