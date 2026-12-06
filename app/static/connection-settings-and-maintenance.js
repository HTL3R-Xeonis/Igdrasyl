// [connection-settings-and-maintenance.js] Host connection settings, health check, orphans, the connectivity test and the VM screen. Loaded in the order listed in index.html; all scripts share one global scope.
let connectionLoaded = false;
let connectionGroups = [];
let connectionPreviewTimer = null;
let connectionDirty = false;
const connectionDialog = document.getElementById("connection-dialog");
const connectionForm = document.getElementById("connection-form");
const connectionResults = document.getElementById("connection-results");
const connectionApply = document.getElementById("connection-apply");
const connectionFields = document.getElementById("connection-fields");

async function settingsRequest(url, options = {}) {
  const response = await fetch(url, options);
  const body = await response.json();
  if (!response.ok) throw new Error(typeof body.detail === "string" ? body.detail : `Request failed (${response.status})`);
  return body;
}
function connectionRequest(suffix = "", options = {}) {
  return settingsRequest(`/settings-profiles/${encodeURIComponent(connectionFilename)}/connections${suffix}`, options);
}
function settingsOptions(fields, extra = {}) {
  return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ fields, ...extra }) };
}
// Entered passwords use field names "secret.<key>" and travel separately from
// the YAML fields - the server stores them apart from the profile file and
// never sends a value back (only whether one is stored).
const SECRET_PREFIX = "secret.";
const SECRET_FIELDS = [
  ["esxi_password", "ESXi password", "Password of the ESXi account above."],
  ["gns3_password", "GNS3 password", "Password of the GNS3 account in the GNS3 section."],
];
function settingsEntries() { return [...new FormData(connectionForm)]; }
function settingsValues() {
  return Object.fromEntries(settingsEntries().filter(([name]) => !name.startsWith(SECRET_PREFIX)));
}
function settingsSecrets() {
  return Object.fromEntries(settingsEntries()
    .filter(([name, value]) => name.startsWith(SECRET_PREFIX) && value)
    .map(([name, value]) => [name.slice(SECRET_PREFIX.length), value]));
}
function setPasswordHints(stored) {
  for (const [key] of SECRET_FIELDS) {
    const input = connectionForm.elements[SECRET_PREFIX + key];
    if (!input) continue;
    input.value = "";
    input.placeholder = stored?.[key] ? "A password is stored - leave empty to keep it" : "Not set - paste it here";
  }
}

async function openConnectionSettings(filename = null) {
  connectionFilename = filename;
  connectionLoaded = false;
  connectionDirty = false;
  connectionResults.textContent = "Loading settings…";
  connectionApply.hidden = true;
  document.getElementById("connection-yaml").textContent = "";
  document.getElementById("connection-title").textContent = filename ? `Settings — ${filename}` : "Create/Design a Host";
  document.getElementById("connection-name-wrap").hidden = !!filename;
  document.getElementById("connection-name").value = "my-host.yml";
  connectionFields.replaceChildren();
  connectionDialog.showModal();
  setConnectionBusy(true);
  try {
    const [schema, body, ovaCatalog] = await Promise.all([
      settingsRequest("/host-config/schema"),
      filename ? connectionRequest() : Promise.resolve({ fields: {} }),
      settingsRequest("/ova-templates").catch(error => ({ templates: [], error: error.message })),
    ]);
    connectionGroups = schema.groups;
    for (const [index, group] of connectionGroups.entries()) {
      const section = document.createElement("fieldset");
      section.id = `connection-section-${index}`;
      const legend = document.createElement("legend");
      legend.textContent = group.title;
      section.appendChild(legend);
      for (const field of group.fields) {
        const label = document.createElement("label");
        const title = document.createElement("span");
        title.textContent = field.key.split(".").pop().replaceAll("_", " ").replace(/\b(esxi|gns3|api|vm|ova|mac|ip)\b/g, word => word.toUpperCase());
        label.appendChild(title);
        const input = document.createElement(field.type === "boolean" || field.type === "ova-template" ? "select" : field.type === "list" ? "textarea" : "input");
        let fieldDefault = field.default;
        if (field.type === "boolean") {
          for (const [value, text] of [["true", "Enabled"], ["false", "Disabled"]]) {
            const option = document.createElement("option"); option.value = value; option.textContent = text; input.appendChild(option);
          }
        } else if (field.type === "ova-template") {
          input.appendChild(new Option(ovaCatalog.templates.length ? "No GNS3 VM template selected" : "No GNS3 VM templates available", ""));
          for (const template of ovaCatalog.templates) {
            const details = [template.category, template.size].filter(Boolean).join(" · ");
            input.appendChild(new Option(details ? `${template.name} (${details})` : template.name, template.id));
          }
          // A brand-new host with exactly one GNS3 template in the catalog has nothing to
          // pick between - prefill it (still just a suggestion, shown selected in the form,
          // not silently saved until Create host is clicked). Leave untouched otherwise:
          // an existing host's stored value, or an ambiguous catalog, is never overridden.
          if (!filename && !fieldDefault && ovaCatalog.templates.length === 1) {
            fieldDefault = ovaCatalog.templates[0].id;
          }
          const selected = body.fields[field.key] ?? fieldDefault;
          if (selected && ![...input.options].some(option => option.value === selected)) {
            input.appendChild(new Option("Selected template is unavailable", selected));
          }
        } else if (field.type === "list") input.rows = 3;
        else {
          input.type = field.type;
          if (field.type === "number") { input.min = field.key.endsWith(".port") ? "1" : "0"; input.step = "1"; if (field.key.endsWith(".port")) input.max = "65535"; }
        }
        input.name = field.key;
        input.value = body.fields[field.key] ?? fieldDefault;
        input.required = !field.optional;
        input.placeholder = field.optional ? "Automatic / not configured" : field.default;
        label.appendChild(input);
        if (field.help) label.appendChild(makeInfoButton(field.help));
        section.appendChild(label);
      }
      connectionFields.appendChild(section);
    }
    connectionFields.appendChild(buildCredentialsSection());
    setPasswordHints(body.passwords_set);
    connectionLoaded = true;
    // A damaged passwords file (set aside by the server) must not look like "no password was ever stored".
    connectionResults.textContent = body.credentials_problem || "";
    updateSettingsActions();
    await refreshSettingsPreview();
  } catch (error) { connectionResults.textContent = error.message; }
  finally { setConnectionBusy(false); }
}
function buildCredentialsSection() {
  const section = document.createElement("fieldset");
  section.id = "connection-section-credentials";
  const legend = document.createElement("legend");
  legend.textContent = "Credentials";
  section.appendChild(legend);
  for (const [key, title, help] of SECRET_FIELDS) {
    const label = document.createElement("label");
    const text = document.createElement("span");
    text.textContent = title;
    const input = document.createElement("input");
    input.type = "password";
    input.name = SECRET_PREFIX + key;
    input.autocomplete = "new-password";
    input.spellcheck = false;
    const fullHelp = `${help} Stored on the server only, never shown again.`;
    const row = makeInfoButton(fullHelp);
    label.append(text, input, row);
    section.appendChild(label);
  }
  return section;
}
function updateSettingsActions() {
  document.getElementById("connection-save").textContent = connectionFilename ? "Save settings" : "Create host";
}
async function refreshSettingsPreview() {
  const target = document.getElementById("connection-yaml");
  try {
    target.textContent = (await settingsRequest("/host-config/preview", settingsOptions(settingsValues()))).yaml;
  } catch (error) {
    target.textContent = `The YAML can't be shown yet: ${error.message}`;
  }
}
function setConnectionBusy(busy) {
  connectionBusy = busy;
  connectionDialog.querySelectorAll("button, input, textarea, select").forEach(el => { el.disabled = busy || (!connectionLoaded && el.id !== "connection-close"); });
}
connectionForm.addEventListener("input", () => {
  clearTimeout(connectionPreviewTimer);
  connectionPreviewTimer = setTimeout(refreshSettingsPreview, 400);
  connectionDirty = true;
  connectionApply.hidden = true;
  connectionResults.textContent = "Unsaved changes. Connection results must be checked again after changes.";
});
connectionForm.addEventListener("submit", async event => {
  event.preventDefault();
  if (!connectionForm.reportValidity()) return;
  // Read before setConnectionBusy: disabled inputs are left out of FormData.
  const fields = settingsValues();
  const secrets = settingsSecrets();
  const filename = document.getElementById("connection-name").value.trim();
  if (!connectionFilename && !/^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.ya?ml$/.test(filename)) {
    connectionResults.textContent = "Use a filename ending in .yml or .yaml, with letters, numbers, dots, hyphens or underscores."; return;
  }
  setConnectionBusy(true);
  try {
    if (connectionFilename) {
      await connectionRequest("", { ...settingsOptions(fields, { secrets }), method: "PUT" });
      connectionResults.textContent = "Saved. Apply / restart when ready. Other settings are retained; YAML comments are removed.";
      setPasswordHints((await connectionRequest()).passwords_set);
      connectionApply.hidden = false;
    } else {
      await settingsRequest("/host-config/create", settingsOptions(fields, { filename, secrets }));
      connectionFilename = filename;
      document.getElementById("connection-title").textContent = `Settings — ${filename}`;
      document.getElementById("connection-name-wrap").hidden = true;
      updateSettingsActions();
      setPasswordHints((await connectionRequest()).passwords_set);
      connectionResults.textContent = "Host created. It is available on the home screen. Apply / restart to activate it.";
      connectionApply.hidden = false;
    }
    connectionDirty = false;
    await loadLandingHostGrid();
  } catch (error) { connectionResults.textContent = error.message; }
  finally { setConnectionBusy(false); }
});
document.getElementById("connection-download").addEventListener("click", () => {
  const name = connectionFilename || document.getElementById("connection-name").value.trim() || "settings.yml";
  const url = URL.createObjectURL(new Blob([document.getElementById("connection-yaml").textContent], { type: "application/yaml" }));
  const link = document.createElement("a"); link.href = url; link.download = name; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
document.getElementById("connection-test").addEventListener("click", async () => {
  if (!connectionForm.reportValidity()) return;
  const fields = settingsValues();
  setConnectionBusy(true);
  connectionResults.textContent = "Checking services from the server…";
  try {
    const options = settingsOptions(fields);
    const { results } = await (connectionFilename ? connectionRequest("/test", options) : settingsRequest("/host-config/test", options));
    connectionResults.replaceChildren();
    for (const result of results) {
      const card = document.createElement("section"); card.className = `connection-result ${result.status}`;
      const heading = document.createElement("strong"); heading.textContent = `${result.service} · ${result.status.toUpperCase()}`;
      const address = document.createElement("div"); address.textContent = result.address || "No discovered VM address";
      const detail = document.createElement("p"); detail.textContent = result.detail;
      const timing = document.createElement("small"); timing.textContent = result.duration_ms === undefined ? "Not tested" : `${result.check} · ${result.duration_ms} ms · ${new Date().toLocaleTimeString()}`;
      card.append(heading, address, detail, timing); connectionResults.appendChild(card);
    }
  } catch (error) { connectionResults.textContent = error.message; }
  finally { setConnectionBusy(false); }
});
function closeConnectionSettings() {
  // Deliberately the native confirm(), not this app's own showConfirm():
  // connectionDialog is a real <dialog> shown via showModal(), which
  // renders in the browser's top layer - above every other element
  // regardless of z-index. showConfirm()'s overlay is a plain div, so
  // it would render invisibly *underneath* the still-open <dialog>
  // (confirmed live: the confirm's DOM state was all correct, nothing
  // was ever visible on screen). Tried once, reverted - see this
  // comment before trying it again.
  if (connectionDirty && !window.confirm("Discard unsaved settings changes?")) return;
  connectionDialog.close();
}
document.getElementById("connection-close").addEventListener("click", closeConnectionSettings);
connectionDialog.addEventListener("cancel", event => { event.preventDefault(); if (!connectionBusy) closeConnectionSettings(); });
connectionApply.addEventListener("click", async () => {
  connectionDialog.close();
  try {
    if (await isGatewayMode()) {
      await settingsRequest(`/settings-profiles/${encodeURIComponent(connectionFilename)}/restart`, { method: "POST" });
      await switchGatewayHost(connectionFilename);
      return;
    }
    await enterHost(connectionFilename, false);
  } catch (error) {
    await showAlert(`Applying host settings failed: ${error.message}`, { title: "Host settings" });
  }
});

// Opens the live canvas of the active host (the host's own banner shows what is missing: no project, host down, ...).
async function openLiveCanvas() {
  designMode = false;
  liveHistory = { undo: [], redo: [] };
  lastPersistedDrawings = [];
  drawingsLoaded = false;
  initialFitDone = false;
  applyDesignModeUI();
  document.getElementById("landing-view").hidden = true;
  document.getElementById("app-view").hidden = false;
  try {
    await loadCanvas();
  } catch (err) {
    setWarningBanner(`Failed to load: ${err}`, { retryable: true });
  }
  resumeRunningImport();
  resumeRunningNodeJob();
}

// Gateway deployment: choosing another host only points this browser's session at it - nothing restarts.
async function switchGatewayHost(filename) {
  const resp = await fetch(`/settings-profiles/${encodeURIComponent(filename)}/activate`, {
    method: "POST",
    headers: { Accept: "application/json" },
  });
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    await showAlert(`Could not switch to "${filename}": ${body.detail || resp.status}`, { title: "Switch host" });
    return;
  }
  window.location.assign("/?enter=1");
}

async function enterHost(filename, isActive) {
  if (isActive) {
    await openLiveCanvas();
    return;
  }

  if (await isGatewayMode()) {
    if (await showConfirm(`Switch to "${filename}"?`, { title: "Switch host", confirmLabel: "Switch" })) {
      await switchGatewayHost(filename);
    }
    return;
  }

  if (!await showConfirm(
    `Switch to "${filename}"? The server restarts against this settings file - any open ` +
    `console/screen connections drop for a moment.`,
    { title: "Switch host", confirmLabel: "Switch", danger: true }
  )) {
    return;
  }

  document.getElementById("landing-host-grid").textContent = `Restarting into "${filename}"…`;
  try {
    const activation = await fetch(`/settings-profiles/${encodeURIComponent(filename)}/activate`, { method: "POST" });
    if (!activation.ok) {
      // The server answered and refused: nothing restarts, so waiting for it to come back would only hide the reason.
      await showAlert(`Could not switch to "${filename}": ${await responseReason(activation)}`, { title: "Switch host" });
      await loadLandingHostGrid();
      return;
    }
  } catch (err) {
    // Expected: the server process re-execs itself shortly after
    // responding (see restart_into_profile), which can drop this
    // request's own connection before a response body ever arrives -
    // that's not a real failure.
  }
  // Poll /health until the restarted process answers again, then just
  // reload the page outright - simplest way to get every piece of
  // state back in sync with the newly active host, rather than trying
  // to patch it all in place.
  if (await connectionMonitor.waitUntilBack(30000)) { window.location.reload(); return; }
  await showAlert(`Server didn't come back after activating "${filename}" - check it manually.`, { title: "Switch host" });
  await loadLandingHostGrid();
}

async function deleteHostProfile(filename) {
  if (!await showConfirm(`Delete settings file "${filename}"? This doesn't affect a host it's currently active for.`, {
    title: "Delete host", confirmLabel: "Delete", danger: true,
  })) {
    return;
  }
  const resp = await fetch(`/settings-profiles/${encodeURIComponent(filename)}`, { method: "DELETE" });
  if (!resp.ok) {
    await showAlert(`Delete failed: ${await responseReason(resp)}`, { title: "Delete host" });
    return;
  }
  await loadLandingHostGrid();
}

document.getElementById("home-btn").addEventListener("click", () => showLandingView());
document.getElementById("landing-upload-input").addEventListener("change", async (evt) => {
  const input = evt.target;
  const file = input.files[0];
  input.value = "";
  if (!file) return;

  const formData = new FormData();
  formData.append("file", file);
  const resp = await fetch("/settings-profiles", { method: "POST", body: formData });
  if (!resp.ok) {
    await showAlert(`Upload failed: ${await responseReason(resp)}`, { title: "Add host" });
    return;
  }
  await loadLandingHostGrid();
});

document.getElementById("reload-gns3-btn").addEventListener("click", async () => {
  setMenubarBusy("Reloading GNS3 project…");
  try {
    const resp = await fetch("/project/reload-gns3", { method: "POST" });
    if (!resp.ok) {
      setMenubarMessage(`Reload failed: ${await responseReason(resp)}`);
      return;
    }
    const reloaded = await resp.json();
    await loadCanvas();
    const failedNodes = reloaded.failed_nodes || [];
    if (failedNodes.length) {
      // The project is open again, but these nodes were running before and are stopped now.
      await showAlert(
        `The GNS3 project was reloaded, but ${failedNodes.length} node(s) did not start again:\n\n` +
        failedNodes.map((node) => `${node.name}: ${node.reason}`).join("\n"),
        { title: "Reload GNS3 project" }
      );
      setMenubarMessage(`GNS3 project reloaded - failed to restart: ${failedNodes.map((node) => node.name).join(", ")}.`, { error: true });
    } else {
      setMenubarMessage("GNS3 project reloaded.");
    }
  } catch (err) {
    setMenubarMessage(`Reload failed: ${err}`);
  }
});

async function maintenanceRequest(url, options) {
  const resp = await fetch(url, options);
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(body.detail || resp.status);
  return body;
}

function showHealthCheckReport(result, { summary = "", repair } = {}) {
  const dialog = document.getElementById("health-check-dialog");
  const failures = document.getElementById("health-check-failures");
  const actions = document.getElementById("health-check-actions");
  const goal = document.getElementById("health-check-goal");
  const repairButton = document.getElementById("health-check-review-fix");
  const closeButton = document.getElementById("health-check-close");
  document.getElementById("health-check-summary").textContent =
    `${result.passed}/${result.total} checks passed.`;
  actions.textContent = summary;
  actions.hidden = !summary;
  failures.replaceChildren();
  failures.hidden = result.passed === result.total;
  return new Promise((resolve) => {
    const choose = (value) => {
      dialog.oncancel = null;
      closeButton.onclick = null;
      repairButton.onclick = null;
      if (dialog.open) dialog.close();
      resolve(value);
    };
    repairButton.hidden = !repair;
    repairButton.textContent = repair?.label || "";
    repairButton.onclick = () => choose({ kind: "repair" });
    let hasTargets = false;
    for (const check of result.results.filter((item) => !item.ok)) {
      const line = document.createElement("li");
      const description = document.createElement("div");
      description.textContent = check.description;
      line.appendChild(description);
      if (check.devices?.length) {
        hasTargets = true;
        const buttons = document.createElement("div");
        buttons.className = "health-check-buttons";
        for (const device of check.devices) {
          const button = document.createElement("button");
          button.type = "button";
          button.className = "toolbar-btn";
          button.textContent = `Suggest fix for ${device}…`;
          button.onclick = () => choose({
            kind: "suggest", device, check: check.description, goal: goal.value.trim(),
          });
          buttons.appendChild(button);
        }
        line.appendChild(buttons);
      }
      failures.appendChild(line);
    }
    goal.value = "";
    document.getElementById("health-check-goal-label").hidden = !hasTargets;
    closeButton.onclick = () => choose(null);
    dialog.oncancel = (event) => {
      event.preventDefault();
      choose(null);
    };
    dialog.showModal();
  });
}

function healthCheckProjectIsCurrent(projectLabel) {
  return !designMode && !document.getElementById("app-view").hidden
    && document.getElementById("project-meta").textContent === projectLabel;
}

async function suggestHealthFix({ device, check, goal }, projectLabel) {
  const title = `Fix suggestion for ${device}`;
  const label = `Generating fix suggestion for ${device}…`;
  setMenubarBusy(label);
  try {
    const { job_id: jobId } = await maintenanceRequest("/ai/suggest-fix", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ device, check, goal }),
    });
    const statusUrl = `/ai/suggest-fix/${encodeURIComponent(jobId)}`;
    let result;
    for (;;) {
      if (!healthCheckProjectIsCurrent(projectLabel)) {
        throw new Error("The project changed. Run the health check again.");
      }
      result = await maintenanceRequest(statusUrl);
      if (result.status !== "running") break;
      setMenubarProgress(label, result.attempt, result.max_attempts, `Attempt ${result.attempt || 1} of ${result.max_attempts}`);
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
    const warnings = result.warnings?.length ? `\n\nWarnings:\n${result.warnings.join("\n")}` : "";
    if (result.status !== "done") throw new Error((result.error || "No suggestion was returned.") + warnings);
    if (result.device !== device || !healthCheckProjectIsCurrent(projectLabel)) {
      throw new Error("The project or device changed. Run the health check again.");
    }
    setMenubarMessage(`Fix suggestion ready for ${device}.`);
    if (!result.commands.length) {
      await showAlert(result.explanation + warnings, { title });
      return false;
    }
    const add = await showConfirm(
      `${result.explanation}${warnings}\n\nProposed commands:\n${result.commands.join("\n")}\n\n` +
      "Add them to the Config Push editor for review? This does not run or save any commands.",
      { title, confirmLabel: "Add to Config Push" }
    );
    if (!add) return false;
    const current = await maintenanceRequest(statusUrl);
    if (current.status !== "done" || current.device !== device || !healthCheckProjectIsCurrent(projectLabel)) {
      throw new Error("The project changed. Run the health check again.");
    }
    // Do not overwrite the operator's draft or trigger the tab's automatic load.
    const input = document.getElementById("push-input");
    const existing = input.value.trim() ? JSON.parse(input.value) : {};
    input.value = JSON.stringify(mergePushSnippet(existing, device, result.commands), null, 2);
    showPushHistory(false);
    showTab("push", { loadConfigs: false });
    setPushNote(`Added suggested commands for ${device}. Review them before pushing.`);
    input.focus();
    return true;
  } catch (err) {
    setMenubarMessage(`Fix suggestion unavailable for ${device}.`, { error: true });
    await showAlert(err.message || String(err), { title });
    return false;
  }
}

async function reviewHealthCheck(result, projectLabel, options = {}) {
  while (healthCheckProjectIsCurrent(projectLabel)) {
    const choice = await showHealthCheckReport(result, options);
    if (choice?.kind !== "suggest") return choice?.kind === "repair";
    if (await suggestHealthFix(choice, projectLabel)) return false;
  }
  return false;
}

document.getElementById("health-check-btn").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  const projectLabel = document.getElementById("project-meta").textContent;
  setMenubarBusy("Running health check…");
  try {
    const first = await maintenanceRequest("/maintenance/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ fix: false }),
    });
    setMenubarMessage(`Health check: ${first.passed}/${first.total} checks passed.`, { error: first.passed !== first.total });
    const reviewFix = await reviewHealthCheck(first, projectLabel, {
      repair: first.passed !== first.total ? { label: "Review automatic fixes…" } : null,
    });
    if (!reviewFix) return;
    const wantFix = await showConfirm(
      `Apply the automatic fixes (start stopped GNS3 nodes, power on stopped ` +
      `ESXi VMs, create missing port groups) and check again? Anything that ` +
      `needs a real redeploy is not touched.`,
      { title: "Health Check", confirmLabel: "Fix" }
    );
    if (!wantFix || !healthCheckProjectIsCurrent(projectLabel)) return;

    setMenubarBusy("Applying fixes…");
    const second = await maintenanceRequest("/maintenance/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ fix: true }),
    });
    const applied = second.actions.length
      ? `Applied:\n${second.actions.map((a) => `- ${a}`).join("\n")}\n\n`
      : "No automatic fix was applicable.\n\n";
    setMenubarMessage(`Health check after fixes: ${second.passed}/${second.total} checks passed.`, { error: second.passed !== second.total });
    await loadCanvas();

    // Never part of the automatic fixes: re-creating the Cloud nodes can briefly cut every
    // link between the GNS3 VM and the ESXi VMs, so it is its own, explicit confirmation.
    const needsSubinterfaces = second.results.some((r) => !r.ok && /VLAN subinterfaces/i.test(r.description));
    const reviewSubinterfaces = await reviewHealthCheck(second, projectLabel, {
      summary: applied,
      repair: needsSubinterfaces ? { label: "Review VLAN subinterface repair…" } : null,
    });
    if (!reviewSubinterfaces) return;
    const wantSubinterfaces = await showConfirm(
      "The GNS3 VM is missing VLAN subinterfaces (they are lost when it reboots), so links " +
      "between GNS3 nodes and ESXi VMs carry no traffic.\n\n" +
      "Re-create them? This restarts the Cloud nodes and briefly interrupts those links. " +
      "Do it while nothing important is running.",
      { title: "Re-create VLAN subinterfaces", confirmLabel: "Re-create", danger: true }
    );
    if (!wantSubinterfaces || !healthCheckProjectIsCurrent(projectLabel)) return;

    setMenubarBusy("Re-creating VLAN subinterfaces…");
    const third = await maintenanceRequest("/maintenance/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ fix: false, fix_vlan_subinterfaces: true }),
    });
    const repaired = third.actions.length
      ? `Applied:\n${third.actions.map((a) => `- ${a}`).join("\n")}\n\n`
      : "Nothing to re-create.\n\n";
    setMenubarMessage(`Health check after re-creating subinterfaces: ${third.passed}/${third.total} checks passed.`, { error: third.passed !== third.total });
    await loadCanvas();
    await reviewHealthCheck(third, projectLabel, { summary: repaired });
  } catch (err) {
    setMenubarMessage(`Health check failed: ${err.message || err}`);
  } finally {
    button.disabled = false;
  }
});

// Text report of a finished connectivity test: one line per segment with the pairs that lost
// packets spelled out, then what was skipped and what went wrong.
function formatConnectivityReport(result) {
  const lines = [];
  for (const segment of result.segments) {
    const hosts = Object.entries(segment.hosts).map(([name, address]) => `${name} (${address})`);
    lines.push(`Segment ${segment.segment + 1}: ${hosts.join(", ")}`);
    const pairs = result.pairs.filter((p) => p.source in segment.hosts);
    const received = pairs.reduce((sum, p) => sum + p.received, 0);
    const sent = pairs.reduce((sum, p) => sum + p.sent, 0);
    lines.push(`  ${received}/${sent} pings answered`);
    const rtts = pairs.map((p) => p.rtt_avg_ms).filter((v) => v !== null);
    if (rtts.length) {
      lines.push(`  average round trip ${(rtts.reduce((a, b) => a + b, 0) / rtts.length).toFixed(1)} ms`);
    }
    for (const p of pairs.filter((p) => p.received < p.sent)) {
      lines.push(`  [FAIL] ${p.source} -> ${p.target}: ${p.loss_percent}% lost`);
    }
  }
  for (const [name, reason] of Object.entries(result.skipped)) lines.push(`Skipped ${name}: ${reason}`);
  for (const [name, reason] of Object.entries(result.problems)) lines.push(`[PROBLEM] ${name}: ${reason}`);
  if (result.error) lines.push(`[ERROR] ${result.error}`);
  lines.push("", result.all_ok ? "All pings answered." : "Not every ping was answered.");
  return lines.join("\n");
}

document.getElementById("connectivity-test-btn").addEventListener("click", async () => {
  const confirmed = await showConfirm(
    "The VMs that share a switch get a temporary address (198.18.x.x) each, every one pings every " +
    "other, and the addresses are removed again - also when something fails on the way. VMs " +
    "behind a router are not tested against each other.\n\nThis takes a few minutes. Start it?",
    { title: "Connectivity Test", confirmLabel: "Start" }
  );
  if (!confirmed) return;
  setMenubarBusy("Starting connectivity test…");
  try {
    const { job_id: jobId } = await maintenanceRequest("/maintenance/connectivity-test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    for (;;) {
      await new Promise((resolve) => setTimeout(resolve, 3000));
      const status = await maintenanceRequest(`/maintenance/connectivity-test/${jobId}`);
      if (status.status === "running") {
        setMenubarBusy(`Connectivity test: ${status.phase || "working"}… (${Math.round(status.elapsed_seconds)} s)`);
        continue;
      }
      setMenubarMessage(
        status.all_ok ? "Connectivity test: every ping answered." : "Connectivity test: not every ping was answered.",
        { error: !status.all_ok }
      );
      await showAlert(formatConnectivityReport(status), { title: "Connectivity Test" });
      return;
    }
  } catch (err) {
    setMenubarMessage(`Connectivity test failed: ${err.message || err}`);
  }
});

document.getElementById("find-orphans-btn").addEventListener("click", async () => {
  setMenubarBusy("Looking for orphans…");
  try {
    const { orphans } = await maintenanceRequest("/maintenance/orphans");
    if (!orphans.length) {
      setMenubarMessage("No orphans found.");
      await showAlert("No orphans found - every live node and tool-created VM is in the topology file, and no ESXi port group is left unused.", { title: "Find Orphans" });
      return;
    }
    setMenubarMessage(`${orphans.length} orphan(s) found.`);
    const confirmed = await showConfirm(
      `${orphans.map((o) => `[${o.type}] ${o.name}`).join("\n")}\n\n` +
      `These exist live but nothing in the topology file describes them (an [esxi_port_group] is one that no VM adapter uses). ` +
      `Permanently delete ${orphans.length === 1 ? "it" : "all of them"}? This cannot be undone.`,
      { title: `${orphans.length} Orphan(s) Found`, confirmLabel: "Delete", danger: true }
    );
    if (!confirmed) return;

    setMenubarBusy("Deleting orphans…");
    const { deleted } = await maintenanceRequest("/maintenance/orphans/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ orphans }),
    });
    setMenubarMessage(`Deleted ${deleted} orphan(s).`);
    await loadCanvas();
  } catch (err) {
    setMenubarMessage(`Find orphans failed: ${err.message || err}`);
  }
});

// Whether a terminal tab's connection has ended (the device restarted, the node was stopped, the serial line was busy):
// opening that console again then connects anew instead of only switching to the dead tab.
function terminalConnectionEnded(session) {
  return !!session.ws && session.ws.readyState === WebSocket.CLOSED;
}

// ---- terminal fit (pure decisions, no DOM; tests/test_terminal_resize.py runs this block under node) ----
// How many columns and rows fit into a box of box.width x box.height pixels when one character cell is cell.width x
// cell.height pixels - null while anything is unknown (a hidden tab has no size yet). Never fewer than 20 x 5 or more
// than the server accepts (500 x 200).
function terminalGridFor(box, cell) {
  if (!box || !cell || !(box.width > 0) || !(box.height > 0) || !(cell.width > 0) || !(cell.height > 0)) return null;
  return {
    cols: Math.min(500, Math.max(20, Math.floor(box.width / cell.width))),
    rows: Math.min(200, Math.max(5, Math.floor(box.height / cell.height))),
  };
}

// The message that tells the server the size of the terminal (typing is binary, this is the only text frame), or null
// when the size did not change since the last one that was sent.
function terminalResizeMessage(grid, lastSent) {
  if (!grid) return null;
  if (lastSent && lastSent.cols === grid.cols && lastSent.rows === grid.rows) return null;
  return JSON.stringify({ type: "resize", cols: grid.cols, rows: grid.rows });
}

// "off" in the browser's local storage turns the fitting off (the terminal stays 80 x 24, the old behaviour).
function terminalFitEnabled(storedValue) {
  return storedValue !== "off";
}
// ---- end terminal fit ----

const TERMINAL_FIT_KEY = "ginnungagap.terminalFit";
const TERMINAL_SCROLLBAR_PX = 14;

// The size of one character cell xterm.js drew, from its renderer (the same numbers its own fit add-on uses); null when
// the renderer is not ready yet.
function terminalCellSize(term) {
  try {
    const cell = term._core._renderService.dimensions.css.cell;
    return cell && cell.width > 0 && cell.height > 0 ? { width: cell.width, height: cell.height } : null;
  } catch (err) {
    return null;
  }
}

// Makes the terminal as large as its panel allows and tells the server (once per change). Called when the connection
// opens and whenever the panel changes size.
function fitTerminalToPanel(session, termHost) {
  const term = session.term;
  if (!term) return;
  const style = getComputedStyle(termHost);
  const box = {
    width: termHost.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) - TERMINAL_SCROLLBAR_PX,
    height: termHost.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom),
  };
  const grid = terminalGridFor(box, terminalCellSize(term));
  if (!grid) return;
  if (grid.cols !== term.cols || grid.rows !== term.rows) term.resize(grid.cols, grid.rows);
  const ws = session.ws;
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  const message = terminalResizeMessage(grid, session.terminalSizeSent);
  if (message) {
    ws.send(message);
    session.terminalSizeSent = grid;
  }
}

function openTerminalWebSocket(session, wsUrl, openedText = "connected") {
  if (session.term) session.term.dispose(); // the terminal of the connection that ended
  if (session.terminalObserver) session.terminalObserver.disconnect();
  session.terminalSizeSent = null;
  const termHost = document.createElement("div");
  termHost.className = "session-terminal";
  session.bodyEl.innerHTML = "";
  session.bodyEl.appendChild(termHost);

  const term = new Terminal({ convertEol: true, fontSize: 13, theme: { background: "#1a1d1f" } });
  term.open(termHost);
  session.term = term;

  const ws = new WebSocket(wsUrl);
  ws.binaryType = "arraybuffer";
  session.ws = ws;

  let fitEnabled = true;
  try {
    fitEnabled = terminalFitEnabled(localStorage.getItem(TERMINAL_FIT_KEY));
  } catch (err) {
    // no local storage: fit stays on
  }
  if (fitEnabled) {
    let timer = null;
    const refit = () => {
      clearTimeout(timer);
      timer = setTimeout(() => fitTerminalToPanel(session, termHost), 120);
    };
    if (typeof ResizeObserver !== "undefined") {
      session.terminalObserver = new ResizeObserver(refit);
      session.terminalObserver.observe(termHost);
    }
    fitTerminalToPanel(session, termHost);
  }

  ws.onopen = () => {
    setSessionStatus(session, openedText, "status-ok");
    if (fitEnabled) fitTerminalToPanel(session, termHost);
  };
  ws.onmessage = (event) => { term.write(new Uint8Array(event.data)); };
  ws.onclose = (event) => {
    const why = event.reason || (event.code === 1006 ? "the connection was cut (network or server gone)" : "");
    setSessionStatus(session, why ? `closed: ${why}` : "closed", "status-bad");
    if (session.terminalObserver) session.terminalObserver.disconnect();
  };
  ws.onerror = () => setSessionStatus(session, "error", "status-bad");

  term.onData((data) => {
    if (ws.readyState === WebSocket.OPEN) ws.send(new TextEncoder().encode(data));
  });
}

// The serial line of an ESXi VM, in the same terminal panel as a GNS3 console. Opening it again after it closed
// (VM was off, port busy) reconnects instead of just switching to the dead tab.
function openSerialConsole(nodeName) {
  const id = sessionIdFor(nodeName, "serial");
  const session = ensureSessionPanel(id, nodeName, `${nodeName} (serial)`);
  switchToSession(id);
  const wasNew = !session.kind;
  surfaceSession(session, wasNew);
  if (session.kind && session.ws && session.ws.readyState !== WebSocket.CLOSED) return;
  session.kind = "terminal";
  setSessionStatus(session, "connecting…");

  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  openTerminalWebSocket(
    session,
    `${proto}//${location.host}/ws/serial/${encodeURIComponent(nodeName)}`,
    "connected - press Enter if the screen stays empty"
  );
}

function openConsole(nodeName) {
  const id = sessionIdFor(nodeName, "console");
  const session = ensureSessionPanel(id, nodeName, nodeName);
  switchToSession(id);
  surfaceSession(session, !session.kind);
  if (session.kind && !terminalConnectionEnded(session)) return; // already open or opening - just switched to its tab
  session.kind = "terminal";
  setSessionStatus(session, "connecting…");

  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  openTerminalWebSocket(session, `${proto}//${location.host}/ws/console/${encodeURIComponent(nodeName)}`);
}

// ---- VM screen view ----
// How a screen is fitted into its panel: "fit" makes the desktop as large as the panel allows - smaller, or larger for a
// low-resolution console (an OPNsense text console is 720 x 400); from twice the size on, only by whole factors, which
// stay sharp. "1:1" always shows the real pixels and scrolls. Remembered per browser.
const VM_SCREEN_SCALE_KEY = "ginnungagap.screenScale";
function savedScreenScaleMode() {
  try {
    return localStorage.getItem(VM_SCREEN_SCALE_KEY) === "1:1" ? "1:1" : "fit";
  } catch (err) {
    return "fit";
  }
}

// ---- screen scaling (pure decision, no DOM; tests/test_vm_screen_scaling.py runs this block under node) ----
// The zoom factor for a desktop of size fb in a viewport of size box, and whether the browser may draw it with sharp
// (nearest-neighbour) pixels - only when every desktop pixel becomes a whole number of device pixels (e.g. 1:1 on a
// normal display, 2x, or 1:1 on a 200 % display); otherwise smoothing looks better.
function screenScaleDecision(mode, fb, box, devicePixelRatio) {
  const dpr = devicePixelRatio || 1;
  let scale = 1;
  if (mode === "fit") {
    const fill = Math.min(box.w / fb.w, box.h / fb.h);
    scale = fill >= 2 ? Math.floor(fill + 1e-9) : fill;
  }
  const device = scale * dpr;
  const crisp = device >= 0.999 && Math.abs(device - Math.round(device)) < 0.01;
  return { scale, crisp };
}

// How long to wait before reconnection attempt n (1-based) after a screen connection dropped: quickly at first, then
// spaced out, about two minutes in all - long enough to outlast a restart of the app or a short network outage. null:
// stop trying (the tab then offers a Reconnect button).
const VM_SCREEN_RETRY_DELAYS_MS = [300, 1000, 2000, 3000, 5000, 8000, 13000, 20000, 30000, 30000];
function screenRetryDelay(attempt) {
  return attempt >= 1 && attempt <= VM_SCREEN_RETRY_DELAYS_MS.length ? VM_SCREEN_RETRY_DELAYS_MS[attempt - 1] : null;
}

// Whether a close of the screen connection is final: the server refused for a reason another attempt cannot change
// (1008 = no such VM, or not powered on). Everything else - a dropped network, a restarted app, ESXi busy (1011) - is
// worth retrying.
function screenCloseIsFinal(code) {
  return code === 1008;
}
// ---- end screen scaling ----

// The inner size a window needs to show this screen at its real size (toolbar and pop-out bar included), capped to the
// monitor; null while the desktop size is not known yet.
function screenWindowSize(session, view) {
  const canvas = session.screenCanvas;
  if (!canvas || !canvas.width || !canvas.height) return null;
  const chrome = 72; // the pop-out bar and the screen toolbar
  const scr = (view || window).screen;
  return {
    width: Math.min(canvas.width + 2, scr.availWidth - 16),
    height: Math.min(canvas.height + chrome, scr.availHeight - 64),
  };
}

// The screen's toolbar and viewport, built once per tab; every (re)connection only replaces the noVNC element inside it.
function buildScreenFrame(session) {
  session.bodyEl.innerHTML = "";
  const bar = document.createElement("div");
  bar.className = "screen-toolbar";
  const info = document.createElement("span");
  info.className = "screen-info";
  const buttons = document.createElement("div");
  buttons.className = "screen-buttons";
  const mk = (text, onClick) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "screen-btn";
    b.textContent = text;
    b.addEventListener("click", onClick);
    buttons.appendChild(b);
    return b;
  };
  const fitBtn = mk("Fit", () => setScreenScaleMode(session, "fit"));
  const realBtn = mk("1:1", () => setScreenScaleMode(session, "1:1"));
  mk("Ctrl+Alt+Del", () => { if (session.rfb) session.rfb.sendCtrlAltDel(); });
  const fullBtn = mk("Full screen", () => toggleScreenFullscreen(session));
  bar.append(info, buttons);

  const viewport = document.createElement("div");
  viewport.className = "session-screen";
  session.bodyEl.append(bar, viewport);

  Object.assign(session, {
    screenViewport: viewport, screenInfoEl: info, screenFitBtn: fitBtn, screenRealBtn: realBtn,
    screenFullBtn: fullBtn, screenScaleMode: savedScreenScaleMode(), screenCanvas: null, screenAutoSized: null,
  });
  markScreenScaleMode(session);

  // The panel can change size any time (side panel dragged, window resized, tab moved into its own window) and the VM
  // can change its resolution; both re-fit the desktop. Observed per frame, so a burst of changes costs one re-fit.
  let pending = false;
  const refit = () => {
    if (pending) return;
    pending = true;
    // the frame of the window the screen is in right now (this page or its pop-out) - the other one may not draw
    const view = session.bodyEl.ownerDocument.defaultView || window;
    view.requestAnimationFrame(() => {
      pending = false;
      applyScreenScale(session);
    });
  };
  const sizeObserver = new ResizeObserver(refit);
  sizeObserver.observe(viewport);
  const fbObserver = new MutationObserver(refit);
  // fired at the element itself, in whichever document (this page or a pop-out window) it is in right now
  session.bodyEl.addEventListener("fullscreenchange", () => {
    const doc = session.bodyEl.ownerDocument;
    fullBtn.textContent = doc.fullscreenElement === session.bodyEl ? "Exit full screen" : "Full screen";
    refit();
  });
  session.screenRefit = refit;
  session.screenWatchCanvas = (canvas) => {
    fbObserver.disconnect();
    fbObserver.observe(canvas, { attributes: true, attributeFilter: ["width", "height"] });
  };
  session.screenCleanup = () => {
    sizeObserver.disconnect();
    fbObserver.disconnect();
    if (session.screenViewObserver) session.screenViewObserver.disconnect();
  };
}

function markScreenScaleMode(session) {
  session.screenFitBtn.classList.toggle("active", session.screenScaleMode === "fit");
  session.screenRealBtn.classList.toggle("active", session.screenScaleMode === "1:1");
}

function setScreenScaleMode(session, mode) {
  session.screenScaleMode = mode;
  try {
    localStorage.setItem(VM_SCREEN_SCALE_KEY, mode);
  } catch (err) {
    // no storage: the choice holds for this page only
  }
  markScreenScaleMode(session);
  applyScreenScale(session);
}

function toggleScreenFullscreen(session) {
  const el = session.bodyEl;
  const doc = el.ownerDocument; // this page, or the window the tab was moved into
  if (doc.fullscreenElement === el) {
    doc.exitFullscreen();
  } else if (el.requestFullscreen) {
    el.requestFullscreen().catch((err) => setSessionStatus(session, `full screen refused: ${err.message}`, "status-bad"));
  }
}

function applyScreenScale(session) {
  const rfb = session.rfb;
  const canvas = session.screenCanvas;
  if (!rfb || !canvas || !canvas.width || !canvas.height) return;
  const view = session.bodyEl.ownerDocument.defaultView || window;
  const fb = { w: canvas.width, h: canvas.height };
  const r = session.screenViewport.getBoundingClientRect();
  if (!r.width || !r.height) return; // tab not laid out (yet) - the size observer calls again once it is
  const decision = screenScaleDecision(session.screenScaleMode, fb, { w: r.width, h: r.height }, view.devicePixelRatio);
  // noVNC's own scaling (scaleViewport) can only fit to the viewport; the display's scale also takes a whole factor and
  // keeps mouse positions right. noVNC's own resize handling is routed here (see openVmScreen), so it never undoes this.
  rfb._display.scale = decision.scale;
  // "fit" never needs scrolling: no scrollbar from a rounding pixel (it would shrink the viewport and the picture with it)
  if (rfb._screen) rfb._screen.style.overflow = session.screenScaleMode === "fit" ? "hidden" : "auto";
  canvas.style.imageRendering = decision.crisp ? "pixelated" : "";
  // Firefox does not report size changes of an element in another window to the observer of the page that made it, so a
  // screen moved into a pop-out window gets an observer of that window too (plus its resize event).
  if (session.screenResizeView !== view) {
    if (session.screenViewObserver) session.screenViewObserver.disconnect();
    session.screenViewObserver = new view.ResizeObserver(session.screenRefit);
    session.screenViewObserver.observe(session.screenViewport);
    view.addEventListener("resize", session.screenRefit);
    session.screenResizeView = view;
  }
  // Changing the picture's size can change the viewport's own (a scrollbar of the window appears or goes): fit again until
  // it is stable - a few rounds at most.
  const after = session.screenViewport.getBoundingClientRect();
  const moved = Math.abs(after.width - r.width) > 0.5 || Math.abs(after.height - r.height) > 0.5;
  session.screenRefitRounds = moved ? (session.screenRefitRounds || 0) + 1 : 0;
  if (moved && session.screenRefitRounds <= 3) session.screenRefit();
  session.screenInfoEl.textContent = `${fb.w} \u00d7 ${fb.h} \u00b7 ${Math.round(decision.scale * 100)} %`;
  autoSizeScreenWindow(session);
}

// A screen in a window of its own gets that window sized to the VM's real resolution once per resolution - after that the
// user's own resizing wins.
function autoSizeScreenWindow(session) {
  const win = session.popout;
  if (!win || win.closed) return;
  const size = screenWindowSize(session, win);
  if (!size) return;
  const key = `${session.screenCanvas.width}x${session.screenCanvas.height}`;
  if (session.screenAutoSized === key) return;
  session.screenAutoSized = key;
  try {
    win.resizeTo(size.width + (win.outerWidth - win.innerWidth), size.height + (win.outerHeight - win.innerHeight));
  } catch (err) {
    // a browser tab (not a window) cannot be resized - it just keeps its size
  }
}

// A still copy of the last picture, shown over the viewport while a dropped connection is re-established - instead of a
// black panel that redraws from nothing. It is fitted to the viewport by CSS (.screen-freeze canvas), so it follows the
// window when that changes meanwhile (it used to keep the size of the panel it was taken in).
function freezeScreen(session) {
  const old = session.screenCanvas;
  if (!old || !old.width || !old.height) return;
  if (session.screenViewport.querySelector(".screen-freeze")) return; // keep the first copy over several attempts
  const layer = document.createElement("div");
  layer.className = "screen-freeze";
  const copy = document.createElement("canvas");
  copy.width = old.width;
  copy.height = old.height;
  copy.getContext("2d").drawImage(old, 0, 0);
  layer.appendChild(copy);
  session.screenViewport.appendChild(layer);
}

function unfreezeScreen(session) {
  // a moment after the new connection is up, so its first full picture is drawn before the copy goes away
  setTimeout(() => {
    session.screenViewport.querySelectorAll(".screen-freeze").forEach((el) => el.remove());
  }, 400);
}

// The state of a dropped connection, over the picture: "reconnecting" with the attempt, or - after the last attempt or a
// final refusal - why, and a Reconnect button. null removes it.
function showScreenOverlay(session, state) {
  session.screenViewport.querySelectorAll(".screen-overlay").forEach((el) => el.remove());
  if (!state) return;
  const box = document.createElement("div");
  box.className = `screen-overlay ${state.final ? "final" : ""}`.trim();
  const text = document.createElement("div");
  text.className = "screen-overlay-text";
  text.textContent = state.text;
  box.appendChild(text);
  if (state.final) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "screen-btn";
    button.textContent = "Reconnect";
    button.addEventListener("click", () => openVmScreen(session.nodeName));
    box.appendChild(button);
    if (state.resumable) {
      // A suspended VM: the screen never wakes it up by itself (looking must not change the VM), but the hint offers it.
      const resume = document.createElement("button");
      resume.type = "button";
      resume.className = "screen-btn screen-resume-btn";
      resume.textContent = "Resume VM";
      resume.addEventListener("click", () => resumeSuspendedVm(session, text, resume));
      box.appendChild(resume);
    }
  }
  session.screenViewport.appendChild(box);
}

// The server's reason for a screen that is refused because the VM is suspended (app/vm_screen.py).
function screenCloseIsSuspended(close) {
  return !!close && close.code === 1008 && / is suspended /.test(close.reason || "");
}

// Wakes a suspended VM up through the same call as the node's Start button (ESXi resumes a suspended VM on power-on),
// then opens the screen. The call returns once the VM runs again.
async function resumeSuspendedVm(session, textEl, button) {
  button.disabled = true;
  textEl.textContent = `Resuming ${session.nodeName}\u2026`;
  try {
    const resp = await fetch(`/nodes/${encodeURIComponent(session.nodeName)}/start`, { method: "POST" });
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const body = await resp.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) { /* no JSON body */ }
      throw new Error(detail);
    }
  } catch (err) {
    button.disabled = false;
    textEl.textContent = `Couldn't resume ${session.nodeName}: ${err.message || err}.`;
    return;
  }
  openVmScreen(session.nodeName);
}

function describeScreenClose(close) {
  if (!close) return "the connection dropped";
  if (close.reason) return close.reason;
  if (close.code === 1006) return "the connection was cut (network or server gone)";
  return `the connection closed (code ${close.code})`;
}

async function openVmScreen(nodeName, opts) {
  const isReconnect = !!(opts && opts.isReconnect);
  const id = sessionIdFor(nodeName, "screen");
  let session;
  if (isReconnect) {
    session = sessions.get(id);
    if (!session || !session.screenWanted) return; // tab closed/gave up while this was pending
  } else {
    session = ensureSessionPanel(id, nodeName, `${nodeName} (screen)`);
    switchToSession(id);
    surfaceSession(session, !session.kind);
    // already open or opening: just switched to its tab - unless it gave up, then this click retries
    if (session.kind && session.screenWanted) return;
    const firstOpen = !session.kind;
    session.kind = "screen";
    session.screenWanted = true;
    session.reconnectAttempts = 0;
    if (firstOpen) buildScreenFrame(session);
    else showScreenOverlay(session, { text: "Connecting\u2026" });
  }

  setSessionStatus(session, isReconnect ? "reconnecting…" : "connecting…");

  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}/ws/vm-screen/${encodeURIComponent(nodeName)}`;

  let RFB;
  try {
    ({ default: RFB } = await import("/vendor/novnc/core/rfb.js"));
  } catch (err) {
    // Given up, not "wanted" any more: with screenWanted left set, clicking Screen again only switched to this dead tab and
    // the viewer could never be loaded again without closing the tab.
    session.screenWanted = false;
    setSessionStatus(session, `couldn't load screen viewer: ${err}`, "status-bad");
    showScreenOverlay(session, { final: true, text: `Couldn't load the screen viewer: ${err}.` });
    return;
  }
  if (!session.screenWanted) return; // closed while the module was loading

  // the element noVNC draws into; the one of an earlier connection is empty by now (noVNC removes its own on disconnect)
  session.screenViewport.querySelectorAll(".screen-host").forEach((el) => el.remove());
  const screenHost = document.createElement("div");
  screenHost.className = "screen-host";
  session.screenViewport.prepend(screenHost);

  const thisRfb = new RFB(screenHost, url, { wsProtocols: ["binary"] });
  session.rfb = thisRfb;
  // noVNC re-scales on every size change through _updateScale (to 1.0 without scaleViewport) - routed to our own fitting
  thisRfb._updateScale = () => applyScreenScale(session);
  let lastClose = null;
  if (thisRfb._sock && thisRfb._sock._websocket) {
    // the close code and reason the server gave (e.g. "VM 'PC4' must be powered on") - noVNC itself does not pass them on
    thisRfb._sock._websocket.addEventListener("close", (evt) => {
      lastClose = { code: evt.code, reason: evt.reason };
    });
  }
  thisRfb.resizeSession = false; // ESXi's WebMKS offers no remote resize (no ExtendedDesktopSize, checked live)
  thisRfb.showDotCursor = true;
  thisRfb.qualityLevel = 9; // best picture where the host uses JPEG at all (ESXi sends mostly lossless rectangles)
  const adoptCanvas = () => {
    const canvas = screenHost.querySelector("canvas");
    if (!canvas || session.screenCanvas === canvas) return;
    session.screenCanvas = canvas;
    session.screenWatchCanvas(canvas);
  };
  adoptCanvas();

  thisRfb.addEventListener("connect", () => {
    adoptCanvas();
    session.reconnectAttempts = 0;
    setSessionStatus(session, "connected", "status-ok");
    showScreenOverlay(session, null);
    session.screenRefit();
    unfreezeScreen(session);
  });
  // noVNC reports the disconnect from inside the socket's close event, before our own close listener has seen the code -
  // so it is handled once that event is over
  thisRfb.addEventListener("disconnect", () => setTimeout(onDisconnect, 0));
  function onDisconnect() {
    // session.rfb !== thisRfb: a newer attempt has already superseded
    // this one - don't double-reconnect or clobber its state.
    if (!session.screenWanted || session.rfb !== thisRfb) return;

    freezeScreen(session);
    const why = describeScreenClose(lastClose);
    console.warn(`VM screen ${nodeName}: ${why}`, lastClose);
    session.reconnectAttempts += 1;
    const delay = screenCloseIsFinal(lastClose && lastClose.code) ? null : screenRetryDelay(session.reconnectAttempts);
    if (delay === null) {
      session.screenWanted = false;
      setSessionStatus(session, `disconnected: ${why}`, "status-bad");
      showScreenOverlay(session, { final: true, text: `Disconnected: ${why}.`, resumable: screenCloseIsSuspended(lastClose) });
      return;
    }
    setSessionStatus(session, `reconnecting (attempt ${session.reconnectAttempts})\u2026`);
    showScreenOverlay(session, {
      text: `Reconnecting (attempt ${session.reconnectAttempts} of ${VM_SCREEN_RETRY_DELAYS_MS.length}) - ${why}`,
    });
    setTimeout(() => openVmScreen(nodeName, { isReconnect: true }), delay);
  }
  thisRfb.addEventListener("credentialsrequired", () => {
    setSessionStatus(session, "server requires credentials (not supported by this viewer)", "status-bad");
  });
  thisRfb.addEventListener("securityfailure", (evt) => {
    const detail = evt.detail || {};
    setSessionStatus(session, `security negotiation failed: ${detail.reason || detail.status || "unknown"}`, "status-bad");
  });
}

document.getElementById("tab-console").addEventListener("click", () => showTab("console"));
document.getElementById("tab-push").addEventListener("click", () => showTab("push"));
document.getElementById("tab-logs").addEventListener("click", () => showTab("logs"));

// GNS3 Desktop-style menu bar: click a menu-btn to toggle its dropdown,
// click anywhere else (including a menu-item, which bubbles here after
// running its own action) to close it - same "click outside closes it"
// convention as the rest of this app's own popovers.
function closeAllMenus() {
  document.querySelectorAll(".menu-dropdown").forEach((m) => { m.hidden = true; });
  document.querySelectorAll(".menu-btn").forEach((b) => b.classList.remove("open"));
}
document.querySelectorAll(".menu-btn[data-menu]").forEach((btn) => {
  btn.addEventListener("click", (evt) => {
    evt.stopPropagation();
    const menu = document.getElementById(`menu-${btn.dataset.menu}`);
    const wasOpen = !menu.hidden;
    closeAllMenus();
    if (!wasOpen) {
      menu.hidden = false;
      btn.classList.add("open");
    }
  });
});
document.addEventListener("click", closeAllMenus);

// The node-actions popup closes on a click anywhere else - except a
// click that itself just opened/repositioned it (a node icon or a
// Topology Summary row, both already handled by selectNode) or a
// click on one of its own buttons (Start/Stop/etc. stay open
// afterward, same as the old docked panel always did, so their
// result is visible without re-selecting the node).
function deselectNode() {
  selectedName = null;
  selectedNames = new Set();
  updateStatusBar();
  hideMultiActions();
  document.getElementById("node-actions").hidden = true;
  document.querySelectorAll(".node-shape.selected").forEach((g) => g.classList.remove("selected"));
  document.querySelectorAll(".summary-row.selected").forEach((r) => r.classList.remove("selected"));
}
let ignoreNextDocumentClick = false; // set when a rubber-band drag ends: its trailing click must not clear the new selection
// Node selection and drawing selection (selectedDrawingId) are two independent pieces of
// state - selecting a node already clears the drawing one directly (see selectNode/
// setSelection's own deselectDrawing() calls); this listener covers the rest: clicking a
// node clears a lingering drawing selection too, and clicking neither a node nor any of a
// drawing's own UI (its shape, resize/rotate handles, or its style popup) clears it.
const DRAWING_UI_SELECTOR = ".drawing-shape, .drawing-handle, .drawing-rotate-line, .drawing-rotate-handle, .drawing-popup";
document.addEventListener("click", (evt) => {
  if (ignoreNextDocumentClick) { ignoreNextDocumentClick = false; return; }
  const popup = document.getElementById("node-actions");
  const multi = document.getElementById("multi-actions");
  const onNode = evt.target.closest(".node-shape") || evt.target.closest(".summary-row");
  const onNodePopup = popup.contains(evt.target) || multi.contains(evt.target);
  if (!(popup.hidden && multi.hidden) && !onNodePopup && !onNode) deselectNode();
  if (onNode) deselectDrawing();
  else if (selectedDrawingId !== null && !evt.target.closest(DRAWING_UI_SELECTOR)) deselectDrawing();
});

// Settings has live fields (a number input, checkboxes) rather than
// one-shot commands - unlike File/View/Info's own menu-items, clicking
// inside it shouldn't immediately close it (the generic
// document-click-closes-everything listener above would otherwise
// close it after every single checkbox toggle).
document.getElementById("menu-settings").addEventListener("click", (evt) => evt.stopPropagation());

document.getElementById("settings-zoom-input").addEventListener("change", (evt) => {
  setZoomPercent(parseFloat(evt.target.value));
});

document.getElementById("settings-show-grid").addEventListener("change", (evt) => {
  document.querySelector(".grid-bg").style.display = evt.target.checked ? "" : "none";
});

document.getElementById("settings-snap-grid").addEventListener("change", (evt) => {
  snapToGridEnabled = evt.target.checked;
});

document.getElementById("reset-labels-btn").addEventListener("click", async () => {
  if (!Object.keys(labelOffsets).length) return;
  const changes = Object.fromEntries(Object.keys(labelOffsets).map((key) => [key, null]));
  labelOffsets = {};
  await saveLabelOffsets(changes);
  renderCanvas();
});

document.getElementById("settings-port-labels").addEventListener("change", (evt) => {
  showPortLabels = evt.target.checked;
  renderCanvas();
});
