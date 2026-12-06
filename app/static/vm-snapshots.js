// [vm-snapshots.js] Snapshots of ESXi VMs (app/vm_snapshots.py, GET/POST/DELETE /nodes/{name}/snapshots, POST /snapshots/group):
// the "Snapshots..." button of a VM's popup and Nodes > Snapshot all VMs... open one dialog with the snapshot tree, the create
// form and the progress of the server job. Not to be confused with snapshots.js (checkpoints of a design sketch).
//
// The questions (revert? delete? with the children?) are asked INSIDE this dialog, not with showConfirm(): the dialog is a real
// <dialog> opened with showModal(), which renders in the browser's top layer, and showConfirm()'s overlay would appear invisibly
// underneath it (see closeConnectionSettings in connection-settings-and-maintenance.js).

// [pure functions begin] - no DOM access; tests/js/vm-snapshots.test.js runs this part under node
const VM_SNAPSHOT_POLL_MS = 1500;
const VM_SNAPSHOT_MAX_KEEP_DAYS = 365;

// "just now", "5 h old", "1 day old", "12 days old"
function vmSnapshotAgeText(days) {
  if (typeof days !== "number" || !isFinite(days) || days < 0) return "";
  if (days < 1 / 24) return "just now";
  if (days < 1) return `${Math.round(days * 24)} h old`;
  const whole = Math.floor(days);
  return whole === 1 ? "1 day old" : `${whole} days old`;
}

// The ids of everything below a snapshot (children, their children, ...), from the flat list the server sends.
function vmSnapshotDescendants(rows, id) {
  const found = [];
  const queue = [id];
  while (queue.length) {
    const parent = queue.shift();
    for (const row of rows) {
      if (row.parent_id === parent) {
        found.push(row.id);
        queue.push(row.id);
      }
    }
  }
  return found;
}

// The short facts shown after a snapshot's name: current, memory, quiesced, age, expiry.
function vmSnapshotFacts(row) {
  const facts = [];
  if (row.current) facts.push("current");
  if (row.has_memory === true) facts.push("with memory");
  if (row.quiesced) facts.push("quiesced");
  const age = vmSnapshotAgeText(row.age_days);
  if (age) facts.push(age);
  if (row.expires_at) facts.push(`expires ${row.expires_at.replace("T", " ").replace("Z", " UTC")}`);
  return facts;
}

// What a revert does, in words - depends on whether the snapshot saved the VM's memory.
function vmSnapshotRevertMessage(vmName, row) {
  const ends = row.has_memory === true
    ? "The VM ends up running, exactly where it was when the snapshot was taken."
    : row.has_memory === false
      ? "The VM ends up powered off (this snapshot has no memory) - start it afterwards."
      : "Whether the VM ends up running or powered off depends on whether the snapshot saved its memory.";
  return `Revert "${vmName}" to "${row.name}"?\n\nEverything that changed since then is lost: unsaved state, files and settings. ` +
    `Network adapters are restored as well. ${ends}`;
}

// The question for a delete: {message, children} - children > 0 means the dialog also offers to remove them.
function vmSnapshotDeleteQuestion(rows, row) {
  const children = vmSnapshotDescendants(rows, row.id).length;
  const base = `Delete the snapshot "${row.name}"? Nothing of the VM's current state is lost - the snapshot's changes are merged into the disk.`;
  if (!children) return { message: base, children };
  return {
    message: `${base}\n\nIt has ${children} child snapshot${children === 1 ? "" : "s"}. Keep ${children === 1 ? "it" : "them"} ` +
      `(they stay and stay usable), or delete ${children === 1 ? "it" : "them"} too?`,
    children,
  };
}

// The form values -> {body} for the server, or {error} with what is wrong.
function vmSnapshotCreateBody(values) {
  const name = (values.name || "").trim();
  if (!name) return { error: "A snapshot needs a name." };
  const body = {
    name,
    description: (values.description || "").trim(),
    memory: !!values.memory,
    quiesce: !!values.quiesce,
    keep_days: null,
  };
  if (body.memory && body.quiesce) return { error: "Memory and quiesce can not be combined - choose one." };
  const keep = String(values.keepDays === undefined || values.keepDays === null ? "" : values.keepDays).trim();
  if (keep) {
    const days = Number(keep);
    if (!Number.isInteger(days) || days < 1 || days > VM_SNAPSHOT_MAX_KEEP_DAYS) {
      return { error: `"Keep for" must be a whole number of days from 1 to ${VM_SNAPSHOT_MAX_KEEP_DAYS}.` };
    }
    body.keep_days = days;
  }
  return { body };
}

function vmSnapshotJobText(job) {
  if (job.kind === "group") return `Snapshot "${job.label}": ${job.done || 0} of ${job.total || 0} VMs done`;
  const verb = { create: "Taking the snapshot", revert: "Reverting", delete: "Deleting the snapshot" }[job.kind] || "Working";
  const where = job.phase === "queued" ? " (waiting for another change to the lab to finish)" : "";
  const percent = typeof job.percent === "number" ? ` - ${job.percent}%` : "";
  return `${verb} ${job.label}${percent}${where}...`;
}

// The end of a job as lines of text for the dialog: what happened, then the per-VM results (group), then the warnings.
function vmSnapshotResultLines(job) {
  const lines = [];
  if (job.status === "error") lines.push(`Failed: ${job.error}`);
  const result = job.result || {};
  if (job.status === "done") {
    if (job.kind === "create") lines.push(`Snapshot "${result.name}" of ${result.node} was taken.`);
    if (job.kind === "revert") {
      const state = result.power_state === "poweredOn" ? "running" : result.power_state === "poweredOff" ? "powered off" : result.power_state;
      lines.push(`${result.node} was reverted to "${result.name}" and is now ${state}.`);
    }
    if (job.kind === "delete") {
      lines.push(`Snapshot "${result.name}" of ${result.node} was deleted` +
        (result.removed > 1 ? ` together with ${result.removed - 1} child snapshot(s).` : "."));
    }
    if (job.kind === "group") lines.push(`Snapshot "${job.label}": ${result.ok} of ${job.total} VMs done.`);
  }
  if (job.kind === "group") {
    for (const entry of job.results || []) {
      lines.push(entry.status === "ok" ? `${entry.node}: ok` : `${entry.node}: failed - ${entry.error}`);
    }
  }
  for (const warning of job.warnings || []) lines.push(`Note: ${warning}`);
  return lines;
}

// Polls a started job until it ends. onUpdate(job) is called after every answer; resolves the last answer, rejects with the reason.
async function waitForVmSnapshotJob(jobId, onUpdate) {
  for (;;) {
    const resp = await fetch(`/snapshot-jobs/${encodeURIComponent(jobId)}`);
    if (!resp.ok) throw new Error(await responseReason(resp));
    const job = await resp.json();
    if (onUpdate) onUpdate(job);
    if (job.status !== "running") return job;
    await new Promise((resolve) => setTimeout(resolve, VM_SNAPSHOT_POLL_MS));
  }
}
// [pure functions end]

const vmSnapshotsDialog = document.getElementById("vm-snapshots-dialog");
let vmSnapshotsNode = null; // the VM the dialog is about; null = the group (every ESXi VM)
let vmSnapshotsRows = [];
let vmSnapshotsBusy = false;
let vmSnapshotsToolsMissing = false; // the VM runs but VMware Tools do not: quiesce is not offered

function vmSnapshotsStatus(text, isError = false) {
  const status = document.getElementById("vm-snapshots-status");
  status.textContent = text || "";
  status.classList.toggle("vm-snapshots-error", !!isError);
}

function vmSnapshotsShowResult(job) {
  const box = document.getElementById("vm-snapshots-result");
  box.innerHTML = "";
  for (const line of vmSnapshotResultLines(job)) {
    const item = document.createElement("div");
    item.textContent = line;
    box.appendChild(item);
  }
  // A revert that left the adapters different from the topology: offer the existing health check (verify) right here.
  document.getElementById("vm-snapshots-verify").hidden = !(job.result && job.result.verify_suggested);
  box.hidden = !box.childNodes.length;
}

function vmSnapshotsSetBusy(busy) {
  vmSnapshotsBusy = busy;
  for (const element of vmSnapshotsDialog.querySelectorAll("button, input")) {
    if (element.id === "vm-snapshots-close") continue;
    element.disabled = busy;
  }
  if (!busy) vmSnapshotsSyncOptions();
}

// Memory and quiesce exclude each other; quiesce also needs VMware Tools in a running VM.
function vmSnapshotsSyncOptions() {
  const memory = document.getElementById("vm-snapshot-memory");
  const quiesce = document.getElementById("vm-snapshot-quiesce");
  const noTools = vmSnapshotsToolsMissing && !vmSnapshotsGroupMode();
  if (memory.checked) quiesce.checked = false;
  if (noTools) quiesce.checked = false;
  quiesce.disabled = memory.checked || noTools;
  memory.disabled = quiesce.checked;
  document.getElementById("vm-snapshot-quiesce-note").textContent = noTools ? " (VMware Tools are not running)" : "";
}
function vmSnapshotsGroupMode() {
  return vmSnapshotsNode === null;
}

// Runs one server job to its end inside the dialog: shows its progress, then its result, then reloads the list.
async function runVmSnapshotJob(start) {
  vmSnapshotsSetBusy(true);
  document.getElementById("vm-snapshots-result").hidden = true;
  document.getElementById("vm-snapshots-verify").hidden = true;
  try {
    const resp = await start();
    if (!resp.ok) throw new Error(await responseReason(resp));
    const { job_id: jobId } = await resp.json();
    vmSnapshotsStatus("Started...");
    const job = await waitForVmSnapshotJob(jobId, (update) => vmSnapshotsStatus(vmSnapshotJobText(update)));
    vmSnapshotsStatus(job.status === "error" ? "Failed." : "Done.", job.status === "error");
    vmSnapshotsShowResult(job);
  } catch (err) {
    vmSnapshotsStatus(err.message || String(err), true);
  } finally {
    vmSnapshotsSetBusy(false);
  }
  if (!vmSnapshotsGroupMode()) await loadVmSnapshots();
  await loadCanvas(); // a revert changes the VM's power state
  if (vmSnapshotsNode && selectedName === vmSnapshotsNode) showNodeActions(vmSnapshotsNode);
}

function vmSnapshotsUrl(suffix = "") {
  return `/nodes/${encodeURIComponent(vmSnapshotsNode)}/snapshots${suffix}`;
}

function renderVmSnapshotList(data) {
  vmSnapshotsRows = data.snapshots;
  vmSnapshotsToolsMissing = data.power_state === "poweredOn" && !data.tools_running;
  document.getElementById("vm-snapshots-vm").textContent = `${data.node} (${data.power_state})`;
  const warnings = document.getElementById("vm-snapshots-warnings");
  warnings.innerHTML = "";
  for (const warning of data.warnings) {
    const item = document.createElement("li");
    item.textContent = warning;
    warnings.appendChild(item);
  }
  warnings.hidden = !data.warnings.length;
  const list = document.getElementById("vm-snapshots-list");
  list.innerHTML = "";
  for (const row of data.snapshots) {
    const item = document.createElement("li");
    item.className = "vm-snapshot-row" + (row.current ? " current" : "");
    item.style.paddingLeft = `${row.depth * 18}px`;
    const text = document.createElement("span");
    text.className = "vm-snapshot-text";
    const name = document.createElement("strong");
    name.textContent = row.name;
    const facts = document.createElement("span");
    facts.className = "vm-snapshot-facts";
    facts.textContent = ` ${vmSnapshotFacts(row).join(", ")}`;
    text.append(name, facts);
    if (row.description) {
      const description = document.createElement("div");
      description.className = "vm-snapshot-description";
      description.textContent = row.description;
      text.appendChild(description);
    }
    const revert = document.createElement("button");
    revert.className = "toolbar-btn";
    revert.type = "button";
    revert.textContent = "Revert";
    revert.addEventListener("click", () => askVmSnapshotRevert(row));
    const remove = document.createElement("button");
    remove.className = "toolbar-btn";
    remove.type = "button";
    remove.textContent = "Delete";
    remove.addEventListener("click", () => askVmSnapshotDelete(row));
    item.append(text, revert, remove);
    list.appendChild(item);
  }
  if (!data.snapshots.length) {
    const item = document.createElement("li");
    item.textContent = "No snapshots yet.";
    list.appendChild(item);
  }
  vmSnapshotsSyncOptions();
}

async function loadVmSnapshots() {
  try {
    const resp = await fetch(vmSnapshotsUrl());
    if (!resp.ok) throw new Error(await responseReason(resp));
    renderVmSnapshotList(await resp.json());
  } catch (err) {
    vmSnapshotsStatus(`The snapshots could not be loaded: ${err.message || err}`, true);
  }
}

// --- the question inside the dialog ---
function vmSnapshotsAsk({ message, yes, alt, run }) {
  document.getElementById("vm-snapshots-confirm-text").textContent = message;
  const yesButton = document.getElementById("vm-snapshots-confirm-yes");
  const altButton = document.getElementById("vm-snapshots-confirm-alt");
  yesButton.textContent = yes.label;
  yesButton.onclick = () => { closeVmSnapshotsQuestion(); run(yes.removeChildren); };
  altButton.hidden = !alt;
  if (alt) {
    altButton.textContent = alt.label;
    altButton.onclick = () => { closeVmSnapshotsQuestion(); run(alt.removeChildren); };
  }
  document.getElementById("vm-snapshots-confirm").hidden = false;
  document.getElementById("vm-snapshots-main").hidden = true;
}

function closeVmSnapshotsQuestion() {
  document.getElementById("vm-snapshots-confirm").hidden = true;
  document.getElementById("vm-snapshots-main").hidden = false;
}

function askVmSnapshotRevert(row) {
  vmSnapshotsAsk({
    message: vmSnapshotRevertMessage(vmSnapshotsNode, row),
    yes: { label: "Revert" },
    run: () => runVmSnapshotJob(() => fetch(vmSnapshotsUrl(`/${encodeURIComponent(row.id)}/revert`), { method: "POST" })),
  });
}

function askVmSnapshotDelete(row) {
  const question = vmSnapshotDeleteQuestion(vmSnapshotsRows, row);
  const send = (removeChildren) => runVmSnapshotJob(() => fetch(
    vmSnapshotsUrl(`/${encodeURIComponent(row.id)}?remove_children=${removeChildren ? "true" : "false"}`),
    { method: "DELETE" }
  ));
  vmSnapshotsAsk({
    message: question.message,
    yes: { label: question.children ? "Keep the children" : "Delete", removeChildren: false },
    alt: question.children ? { label: "Delete with children", removeChildren: true } : null,
    run: send,
  });
}

document.getElementById("vm-snapshots-confirm-no").addEventListener("click", closeVmSnapshotsQuestion);

// --- opening ---
function resetVmSnapshotsDialog(title) {
  document.getElementById("vm-snapshots-title").textContent = title;
  document.getElementById("vm-snapshot-form").reset();
  document.getElementById("vm-snapshots-result").hidden = true;
  document.getElementById("vm-snapshots-verify").hidden = true;
  document.getElementById("vm-snapshots-list").innerHTML = "";
  document.getElementById("vm-snapshots-warnings").hidden = true;
  vmSnapshotsStatus("");
  closeVmSnapshotsQuestion();
  vmSnapshotsToolsMissing = false;
}

// Fills "Keep for" with the host profile's snapshots.default_keep_days and tells when the days do not remove anything by themselves.
async function vmSnapshotsApplyDefaults() {
  const note = document.getElementById("vm-snapshot-keep-note");
  note.hidden = true;
  try {
    const response = await fetch("/snapshots/settings");
    if (!response.ok) return;
    const settings = await response.json();
    document.getElementById("vm-snapshot-keep").value = settings.default_keep_days ?? "";
    note.textContent = settings.auto_expire
      ? "Expired snapshots are removed automatically."
      : "The days only mark the snapshot: expired ones are removed only with snapshots.auto_expire in the host profile.";
    note.hidden = !(document.getElementById("vm-snapshot-keep").value);
  } catch {
    // the field stays empty: nothing is lost, the snapshot is just kept until deleted
  }
}

async function openVmSnapshots(name) {
  vmSnapshotsNode = name;
  resetVmSnapshotsDialog("Snapshots");
  document.getElementById("vm-snapshots-tree").hidden = false;
  document.getElementById("vm-snapshots-vm").textContent = name;
  document.getElementById("vm-snapshot-submit").textContent = "Take snapshot";
  vmSnapshotsSetBusy(false);
  vmSnapshotsDialog.showModal();
  await Promise.all([vmSnapshotsApplyDefaults(), loadVmSnapshots()]);
}

function openVmSnapshotsGroup() {
  const names = Object.values(nodesData).filter((node) => node.environment === "ON_ESXI");
  if (!names.length) {
    setMenubarMessage("There is no ESXi VM in this topology to snapshot.", { error: true });
    return;
  }
  vmSnapshotsNode = null;
  resetVmSnapshotsDialog("Snapshot all VMs");
  document.getElementById("vm-snapshots-tree").hidden = true;
  document.getElementById("vm-snapshots-vm").textContent = `${names.length} ESXi VM${names.length === 1 ? "" : "s"}, one after the other`;
  document.getElementById("vm-snapshot-submit").textContent = "Snapshot all VMs";
  vmSnapshotsSetBusy(false);
  vmSnapshotsDialog.showModal();
  vmSnapshotsApplyDefaults();
}

document.getElementById("vm-snapshot-form").addEventListener("submit", async (evt) => {
  evt.preventDefault();
  const checked = vmSnapshotCreateBody({
    name: document.getElementById("vm-snapshot-name").value,
    description: document.getElementById("vm-snapshot-description").value,
    memory: document.getElementById("vm-snapshot-memory").checked,
    quiesce: document.getElementById("vm-snapshot-quiesce").checked,
    keepDays: document.getElementById("vm-snapshot-keep").value,
  });
  if (checked.error) {
    vmSnapshotsStatus(checked.error, true);
    return;
  }
  const url = vmSnapshotsGroupMode() ? "/snapshots/group" : vmSnapshotsUrl();
  await runVmSnapshotJob(() => fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(checked.body),
  }));
  document.getElementById("vm-snapshot-name").value = "";
});

document.getElementById("vm-snapshot-memory").addEventListener("change", vmSnapshotsSyncOptions);
document.getElementById("vm-snapshot-quiesce").addEventListener("change", vmSnapshotsSyncOptions);

document.getElementById("vm-snapshots-verify").addEventListener("click", () => {
  vmSnapshotsDialog.close();
  document.getElementById("health-check-btn").click();
});

document.getElementById("vm-snapshots-close").addEventListener("click", () => vmSnapshotsDialog.close());

document.getElementById("nodes-snapshot-all").addEventListener("click", openVmSnapshotsGroup);
