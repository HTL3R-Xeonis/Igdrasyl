# Igdrasyl (formerly TopologyOperator)

**Igdrasyl is the web app (the "operator") of [Ginnungagap](https://github.com/HTL3R-Xeonis/Ginnungagap-Appliance).**
"Ginnungagap" is the name of the whole product and the name shown in the app; Igdrasyl is the code name of this component.
The repository used to be called TopologyOperator (the Python package `topologyoperator`, the `TOPOLOGYOPERATOR_*`
environment variables, the import root `app`, the systemd unit names and every stored marker keep their names on
purpose). In Norse myth Ginnungagap is the void between ice and fire from which the world arises - here, the empty canvas
from which a lab arises.

The other components: [Mjonyr](https://github.com/HTL3R-Xeonis/TopologyBuilder) (repository TopologyBuilder; the deploy library and
CLI this app is built on), Mimyr (formerly Topology Generator; the LLM topology and config-draft service), Hugyn and Munyn
(formerly Docker-Server-Files; the ESXi and GNS3 template services), Idynoun (the updater, `ginnungagap update`) and
Haymdal (the connection and health watchman, see "Connection lost" below).

A GUI tool for *operating* topologies already deployed by
[Mjonyr (repository TopologyBuilder)](https://github.com/HTL3R-Xeonis/TopologyBuilder): a
GNS3-like canvas, in-window access to each device's console/screen,
automated per-device configuration push from a second config file, and
a portable `.topoproj` bundle format for exporting/importing a whole
project (topology + configs + canvas layout + drawings) in one file. A
separate tool from Mjonyr itself, depending on it as a library
rather than duplicating its ESXi/GNS3 connection code.

**Status: feature-complete and verified end-to-end against real
infrastructure** - GNS3 console embedding, VM screens (direct VNC),
config-push, project import/export, multi-host switching, design mode,
Generate via LLM, packet capture, the template-outage degrade path, and
the GNS3 VM Deploy feature (below, including a real OVA import through the
sister template API and a full project redeploy onto the resulting VM)
have all been exercised live, not just in the test suite.

Start-up does not need the ESXi host: the session is opened on first use (`app/esxi_session.py`), so a host that is down
or not set up yet still lets the app start (landing page, design mode, host settings); the host's calls answer 503 with the
reason until it is reachable, and the app connects by itself afterwards (10 s between attempts).

## Architecture

- Web app: a FastAPI backend (`app/`) + a plain HTML/JS frontend
  (`app/static/index.html`, `styles.css` and several scripts), not a native desktop app.
- **Layout of the backend**: `app/main.py` only wires things together (middleware, error handlers, the WebSocket routes, the
  frontend mount). The FastAPI instance is in `app/application.py`, the startup (topology and GNS3 project resolution, retry
  loop, lifespan, banner state) in `app/startup.py`, and the HTTP endpoints in `app/routes/`, one module per area: `system`
  (health, reload, logs, template status), `auth` (login/logout/`GET /me`), `admin` (admin-only user accounts, AI
  configuration policy, log summaries, audit log), `live` (topology, nodes, layout, labels, notes, links, capture, serial, start/stop), `vm_snapshots` (snapshots of ESXi VMs),
  `staging` (review/apply staged live edits), `push` (config push), `design` (the offline design canvas and canvas annotations), `projects` (bundles, project library,
  hold/resume, saved configs, deploy), `maintenance` (health check, connectivity test, orphans, GNS3 VM deploy) and
  `host_settings` (settings profiles, host configuration, connections, OVA templates). `app/main.py` imports the route
  modules in a fixed order, because Starlette tries routes in registration order.
- **Layout of the frontend**: no bundler. The scripts are plain classic scripts that `index.html` loads in a fixed order and
  that share one global scope: `core.js`, `canvas-state.js`, `label-placement.js`, `drawings.js`, `canvas-render.js`,
  `edit-actions.js`, `link-actions-and-capture.js`, `palette-and-screenshot.js`, `import-and-generate.js`,
  `connection-settings-and-maintenance.js`, `consoles-and-push.js`, `projects.js`, `staging.js`, `snapshots.js`, `vm-snapshots.js`,
  `info-popover.js`, then `user-menu.js` (each starts with a comment saying what
  it holds). Because of the shared scope the order matters only for code that runs while a file loads; a function defined in a
  later file can be used by a callback at any time. Tests that look at the frontend read all of them in load order
  (`tests/frontend_js.py`).
- Depends on Mjonyr as an installed library
  (`ESXiConnection`/`GNS3Connection`/`Settings`/`Graph`), not a copy of
  its code. Its top-level package name is `src`, so this project's own
  code lives under `app/` specifically to avoid a namespace collision.
- Landing page (`GET /`): a grid of clickable host tiles, one per
  uploaded settings.yml profile (`app/settings_profiles.py`) - Settings
  is a process-global, load-once class, so switching hosts re-execs the
  whole server process against the newly chosen file rather than
  swapping config in place. The canvas for whichever host is active
  lives behind this, reachable via a tile click and back via the
  menubar's own Home button.
- GNS3 console embedding: `xterm.js` in the browser, bridged to the
  node's real Telnet console port via a backend WebSocket proxy
  (`app/console.py`). The node list is asked in a worker thread, the connect to the console port gives up after 10 s
  ("the console did not answer") instead of waiting for the operating system, a text frame counts as typing, and a device
  that hangs up closes the tab with "the device closed the console connection". Opening the console of a node again after
  its connection ended reconnects (like the serial console), it no longer only switches to the dead tab.
- **Tabs out of the panel**: every console/screen tab can be dragged out of the Console/Screen panel with the left mouse
  button (move at least 8 px, release more than 24 px outside the panel, Escape cancels) to open just that session in its
  own browser window; the **Pop out** button at the right end of the tab row still moves the whole panel (tabs and
  sessions - the side panel then shows only the device list, and everything else keeps working while it is open). Holding **Shift**
  (when releasing the dragged tab, or clicking Pop out) opens a new browser *tab* instead of a window. Careful with the tab:
  the terminal and the screen draw with the opening page's animation frames, which a browser pauses while that page is a
  background tab, so a popped-out tab can show a frozen picture; a window does not have that problem. Each tab shows
  the device name and, beside it, the connection state (a failure in red, the full text as tooltip). The live terminal/screen is moved, not copied, so
  the connection runs on; closing the window brings the session back into its tab, closing the session closes its window,
  and a popped-out tab is marked with an arrow and focuses its window when clicked. The browser must allow the pop-up
  (the drag release counts as the user gesture); otherwise a notice says so and nothing is moved.
  Dragging a tab sideways along the row changes the order of the tabs (in the panel and in the pop-out window alike).
  A popped-out session has a **Pop in** button in its window, and the whole-panel button reads **Pop in** while the panel
  is out; both put the live view back (closing the window does the same). **Settings > Open consoles in their own window**
  (remembered in the browser) makes a console, screen or serial line that is opened from a device's menu appear straight in a
  window of its own instead of a tab.
- **Serial console of an ESXi VM** (`app/serial_console.py`): once a VM has its network serial port (see "Serial console
  agent" below), its popup's **Serial console** entry opens the serial line in the same terminal panel
  (`/ws/serial/{name}`). The ESXi serial port takes one client at a time, so a second console of the same VM is refused,
  and a running serial config push (or another console) blocks the connect - the tab then says so. It needs the VM to
  be powered on; if the screen stays empty, press Enter. (An earlier interactive serial console was removed on
  2026-09-22; this one reuses the port setup the config push brought back.)
- **Terminal size.** A console or serial terminal fits itself to its panel (the browser measures one character cell of
  xterm.js and resizes the terminal to the columns and rows that fit, again whenever the panel changes size) and reports
  the size to the server as ONE JSON text frame `{"type":"resize","cols":120,"rows":30}` (1-500 columns, 1-200 rows;
  typing always travels as binary frames, so only a text frame of exactly this shape is a size, and it is never typed
  into the device - a client that sends no such frame behaves as before). What the device does with the size: a GNS3
  console that asks for the window size over Telnet (option NAWS, RFC 1073: `IAC DO NAWS`) gets it as `IAC SB NAWS ...`,
  and a new one on every resize, **only** with `console.telnet_naws: true` in the host profile's `console` section
  (default off; `settings.example.yml`, also the checkbox in the host configuration form) and **only** when the device
  asked - one that never asks gets nothing (GNS3's own Telnet server for IOS/VPCS/QEMU nodes may well never ask).
  The serial line is **not** told its size: that could only be done by typing `stty cols N rows M` into it, which would
  land in a login or password prompt, a running program or a half-typed command, and shows up in the shell history - run
  it yourself in the serial tab if a full-screen program wraps wrongly. A browser can turn the fitting off with
  `localStorage["ginnungagap.terminalFit"] = "off"` (the terminal then stays 80 x 24).
- VM screens: vSphere's own built-in WebMKS console-ticket API (not a
  VM-side `RemoteDisplay.vnc.*` setting - that approach was tried and
  hit a dead end on this project's infrastructure, see
  `app/vm_screen.py`'s own docstring), whose transport already carries
  raw RFB/VNC protocol bytes, bridged the same way (`app/vm_screen.py`),
  rendered in the browser with open-source `noVNC`. The proxy sends ESXi **no WebSocket pings**: WebMKS closes the
  connection on the first ping (measured 2026-12-02 - with the library default of one ping every 20 s every screen
  dropped after exactly 20.1 s and reconnected, which looked like the screen refreshing instead of updating live).
  Both WebSocket hops (gateway to backend, backend to ESXi) accept messages up to 64 MiB instead of the library's 1 MiB.
  A screen tab has its own toolbar: the desktop size and the zoom actually shown, **Fit** (as large as the panel allows:
  smaller, or larger for a low-resolution console such as OPNsense's 720 x 400 text console; from twice the size on only
  by whole factors, which stay sharp), **1:1** (real pixels, scrolls; the choice is remembered in the browser),
  **Ctrl+Alt+Del** and **Full screen**. The fitting uses noVNC's display scale with noVNC's own resize handling routed to
  it (`_updateScale`), and a screen moved into a pop-out window also gets an observer and a resize listener of that
  window (Firefox does not report it to the opener's observer). A screen moved into a window of its own opens at, and is
  resized once to, the VM's real resolution (capped to the monitor). A dropped connection is retried for about two
  minutes (0.3 s, 1, 2, 3, 5, 8, 13, 20, 30, 30 s - enough to outlast a restart of the app or a short network outage);
  meanwhile the last picture stays on screen, fitted to the viewport, with "Reconnecting (attempt n of 10)" and the
  reason above it. A refusal that another attempt cannot change (1008: no such VM, not powered on, or suspended - the text then says
  "resume it (power it on), then open the screen"; opening a screen never changes the VM's power state, but the hint carries a **Resume VM** button that wakes it up through the node's Start call and then opens the screen) stops at once;
  then, and after the last attempt, the reason and a **Reconnect** button are shown over the picture. (Before
  2026-12-02 it gave up after 8 attempts 300 ms apart, ~3 s, and left a frozen picture at the size of the panel it was
  taken in.) The reason of a refusal also arrives through the gateway: the gateway's bridge forwards the close code and
  text of the backend (before, a 1008 "must be powered on" became a plain 1000 there, so the viewer retried for two minutes
  instead of stopping), a backend that cannot be reached closes the socket with 1011 and a reason instead of an HTTP 403
  without text, and every close reason is cut to the 123 bytes a close frame can carry (a longer one made the browser
  report 1006 and no text). A viewer that could not be loaded now offers **Reconnect** like any other final state. The Push tab shows a refused request (HTTP 422) as one readable line naming the field instead of the raw validation list. ESXi offers no remote resize of the guest resolution (no
  ExtendedDesktopSize, checked live) and sends mostly lossless rectangles, so a blurry picture is always browser
  scaling - the zoom in the toolbar says how much.
- Node status (`GET /nodes`, polled by the page): the power state of all ESXi VMs comes from ONE read of the host's VM
  list (`esxi_power_states` -> Mjonyr's `get_vms`), not one `get_vm` per VM - 536 ms became 58 ms with six VMs, 4 parallel
  clients 1463 ms -> 156 ms (measured 2026-12-02). An older Mjonyr without `get_vms` still gets the per-VM lookup.
- Config push: a second YAML file (raw CLI commands per device, not a
  structured schema - a uniform "send this verbatim" transport works
  across the whole heterogeneous device mix without a per-vendor
  renderer), pushed via Netmiko (GNS3 console devices) or `pyvmomi`
  guest-ops (ESXi VMs), the same transports the interactive
  console/screen features use. Stops on the first failed command per
  device, but continues to the next device (`app/config_push.py`).
- **Export** contains **Diagram (PNG)** and **Diagram (SVG)** in both live and design mode. Both cover the
  whole canvas, including links and drawings, regardless of zoom or pan. The SVG embeds the device icons
  and can be opened offline. **Operator Project (.topoproj)** exports the existing Operator bundle.
- **GNS3 Project (.gns3project)** streams the live controller's native archive without bundling base images
  or ESXi VMs. GNS3 requires the project's devices to be stopped before export; the Operator never stops
  them for you. A confirmation reminds you to stop them before requesting the archive. Export failures
  appear in a popup on the canvas instead of opening an error page. The browser buffers the archive
  before starting the download. Use `.topoproj` to hand off an Operator topology with ESXi device definitions.
- Project import/export (`app/project_bundle.py`): a `.topoproj` bundle
  (a plain zip) carries the topology YAML, a sanitized settings
  snapshot (used only as an ESXi/GNS3-target safety check on import,
  never auto-applied), the last-pushed device configs, canvas drawings,
  and node canvas positions. Live import and export require an active host
  profile. Import runs as a background job
  (`app/import_jobs.py`) with an approximate live-polled progress
  percentage, since a deploy can take minutes and Mjonyr's own
  deploy has no progress-callback hook. The status also carries
  `elapsed_seconds`, `phase` ("creating devices", then "finishing (network
  links, VLAN setup, checks)") and `pending` (the devices not created yet),
  so the menubar shows e.g. "3:05, still to create: WINSRV" and never reads
  100 % while the job still runs - a big Windows image makes the bar stand
  still for minutes. A bundle can opt itself into
  running its own config-push automatically right after the deploy
  succeeds (`manifest.json`'s `auto_config_push`). Verified live against a
  real, full (non-incremental) import: the bar, clock and phase text all
  update correctly. That same test also found Mjonyr's own
  deploy call could hang indefinitely if the ESXi/GNS3-VM connection died
  mid-deploy (no timeout anywhere in that path) - fixed there
  (`ESXiConnection`/`GNS3VMInterfaceSetup` now bound every task wait and
  SSH read), so a future import fails with a clear error instead of
  hanging forever.
- Node canvas positions (`app/layout.py`) are a Igdrasyl-owned
  concern, independent of GNS3's own node x/y - saved from drags, a
  bundle's own layout.json, or a shared force-directed default
  (`src.graph.layout.compute_node_positions`) for whatever neither of
  those covers.
- **Design mode** (`app/design.py`): an offline sketch topology, reachable
  from the landing page independent of whichever host is active - build a
  topology through the same canvas UI before any real host/deploy
  exists, then hand it off via `GET /design/export` (a host-agnostic
  `.topoproj`, importable later against a real host through the normal
  `POST /project/import`). Pure in-memory data with no live GNS3/ESXi
  connection, but autosaved to `design_state.json`
  (`app/design_store.py`) after every edit and restored at startup, so a
  process restart doesn't lose an in-progress sketch - and restoring
  never touches the template service (see the graceful-degrade point
  below), since the sketch's already-resolved node environments are
  saved alongside it rather than re-derived. While design mode is on, a yellow
  frame surrounds the canvas, the "Design mode" badge is yellow and a
  **Deploy** button next to it deploys the design's saved project to the
  host the user works on in one click - no preview dialog and no
  confirmation (`app/static/design-deploy-button.js`; it uses the same
  calls as "Deploy to Host…", so a project on hold is resumed and the
  host's own incremental/full setting decides what is rebuilt, which for a
  full deployment can remove managed devices that are not in the project).
  The button is disabled with a short reason while the sketch is empty or a
  deployment runs, hidden for the readonly role, and opens the dialog
  instead only when a value cannot be guessed (a design that was never
  saved needs a name; several hosts with none selected need a choice).
  After a successful deployment, **Open live mode** appears beside the
  success message. It opens the deployed topology on the active host
  directly, without returning to the main menu or deploying again.
- **Generate via LLM** (`app/generate_jobs.py`): a landing-page action
  that turns a natural-language prompt into a topology via the Topology
  Generator API (`src.connections.topology_generator_client`), mirroring
  Mjonyr's own CLI `generate` command's retry-until-valid loop,
  then opens the result straight into design mode instead of writing a
  file. You can attach up to five PDF, PNG, JPEG, Word (.docx), TXT, Markdown
  or CSV files (10 MiB total) with an optional prompt. When you attach exactly one
  PNG or JPEG screenshot, select **Match screenshot layout** to place device icons
  according to their positions in the image. This requires a vision model and
  an updated Mimyr. Local text models can use extracted text and OCR
  for ordinary attachment generation. Runs as a background job
  (`POST /design/generate` or `POST /design/generate/attachments` → `job_id`,
  `GET /design/generate/{job_id}` polls attempt/status/warnings). When every
  attempt is rejected, the final error names the last validation problem
  (e.g. an interface reused on a switch) instead of only "no valid topology". Every
  generated node gets a real position via the same force-directed layout
  algorithm (`src.graph.layout.compute_node_positions`) a deployed
  topology's own missing positions already fall back to, rather than
  landing all nodes on top of each other.
- **Detailed application logging with a hard retention limit**
  (`app/logging_setup.py`, `app/log_store.py`, `app/request_logging.py`):
  the log file at `Settings.LOG_FILE_PATH` is written at DEBUG and keeps
  **at most 100 000 lines** - the current file plus one previous file
  (`<name>.1`) of at most 50 000 lines each; when the current file is full it
  replaces the previous one, so the oldest lines simply fall away (a rename,
  no big file is ever rewritten). Every line reads `time | LEVEL |
  file:function:line - message`. What is logged: the configuration at
  startup (never a credential), every HTTP request and WebSocket session
  (method, path, status, duration, client - never query strings, headers or
  bodies; polling reads at DEBUG, state changes at INFO, 4xx WARNING, 5xx and
  exceptions ERROR with a traceback written without variable values), live
  node/link changes, node start/stop/reload, packet captures, config pushes
  (per device - never the commands or their output), import/generate/GNS3-VM
  jobs, health checks and orphan deletions, plus everything uvicorn and the
  libraries report. Read it from the landing page's **View Logs** link (next
  to View License; `/logs.html`: level filter, search, up to the whole log,
  auto-refresh, download, Clear logs) or from View > Logs inside a project (also with Clear logs). Server file
  paths are redacted in everything sent to the browser. Older size-rotated
  files from before this scheme (`app.<timestamp>.log`) are not touched - delete
  them by hand if they are in the way.
- **Template service status** (`app/template_health.py`): when the service
  that tells Mjonyr which images exist is down or lists nothing,
  every topology fails to validate with "Image X not found" - which points at
  the topology although the cause is elsewhere (it happened when the ESXi
  password changed and the service could no longer log in). The app now asks
  both template APIs (and the GNS3 one's own `/api/servers`, which states
  why a server is unreachable) and shows the problem in a banner on every
  screen (`GET /templates/health`). It points to credentials when the
  collector reports a login problem and to connectivity for other ESXi
  connection failures. "Image ... not found" errors get the
  likely cause appended. When the service cannot be reached at all, the
  startup banner and the 503 answers of `/templates`, `/design/templates`,
  `/design/nodes` and `/topology` name the service and the reason ("The ESXi
  template service (host) is not reachable: connection refused or host
  down.") instead of a raw connection error; design mode keeps working.
  **Self-healing**: when a project import is refused with "Image ... not found"
  because the service lists too little (a collector that hung, a GNS3 VM that
  was just restarted), the import job asks both services to read again, waits up
  to 150 s until they are healthy (`template_health.heal`) and repeats the import
  once - the check runs before anything is deleted, so this is safe. A missing
  image on a healthy service is reported at once. The collectors on the service
  host stop a run after 120 s (`TimeoutStartSec`) and cut ESXi connections that
  stop answering (60 s), so a host that goes down mid-run cannot block the
  timer for hours (see Hugyn and Munyn).
- **Robustness** (`tests/test_route_robustness.py`): every route is called with garbage bodies and odd path values
  while ESXi and GNS3 are unreachable, while no host is active, and while a fake GNS3 answers 500, 404 or non-JSON
  everywhere; none may answer 500 (deliberate refusals are 4xx/502/503). A random sequence of design operations with
  odd node names must not break either. Found and fixed this way: `GET /nodes` and `GET /links` answered 500 when the
  GNS3 VM was down (now 503, the page already copes), `POST /design/project/{id}/open` with an unknown id,
  `POST /gns3-vm/start` with ESXi unreachable. **Node names** typed in (design canvas and live Add node) must be 1-63
  characters of letters, digits, `-` and `_`, starting with a letter or digit, and unique ignoring case
  (`app/node_names.py`) - names like `../x`, `a b` or `r1` next to `R1` used to be accepted and broke the deploy or a
  URL later. `GET /design/layout` gives nodes nobody placed (a design created by a script or opened from a stored project)
  a force-directed default position instead of piling them on one spot.
- **Parallel links**: two nodes can be linked more than once, over
  different interfaces (the only rule is that an interface carries one
  link: "Interface Gi0/1 is used twice"). The canvas draws every link on
  its own, side by side, each with its own port labels, and a link is
  addressed by node *and interface* on both ends: `DELETE /links/{a}/{b}`,
  `PUT /links/{a}/{b}/options`, the capture endpoints and
  `DELETE /design/links/{a}/{b}` take optional `?if1=..&if2=..` (interface
  on `a` / on `b`); without them the first link of the pair is meant, as
  before. `GET /topology` and the design view list each node's `links` as
  `{interface, peer, peer_interface}` next to the older `interfaces` map.
  If the interfaces match no live link, the request fails instead of
  hitting the link that does exist. `verify` checks each link by its ports,
  and Mjonyr creates each one in GNS3 by its own interface pair.
- **Automatic label placement**: port labels you have not moved are placed on the first free spot next to their link endpoint (text
  grows away from the node; nudged outward/sideways around icons, names, other labels and the lines of *other* links;
  lying on its own line is fine), so a switch with five links no longer
  stacks them. Pure geometry in `label-placement.js` (`placePortLabels`), run under `node` by `tests/test_label_placement.py`; moved labels stay
  exactly where they were put and count as obstacles for the others.
- **Movable labels**: port labels and node names are dragged with the mouse (double-click puts one back; View menu >
  Reset Label Positions resets all). They sit in a layer above the nodes, so no icon hides one, and keep a halo so
  overlapping text stays readable. What is stored is the offset from the default spot (`app/label_layout.py`,
  `GET/POST /labels`, `label_layout.json`, git-ignored), so a label follows its node; the design sketch keeps its own
  copy in the design state, which makes label moves undoable there and keeps them in a saved library project. A
  `.topoproj` export carries them as `labels.json`, and an import applies them (replacing the saved set, like the node positions).
- **Node notes** (`app/node_notes.py`): click a node, then **Note** (the button reads *Edit note* once there is one) for a
  free-text note per node (up to 20 000 characters, Ctrl+Enter saves); a node with a note shows a small sticky note at its
  icon. The dialog also lists the node's **default login** read from its template - an ESXi template's `users` and
  `passwords`, a GNS3 template's `usage` text - read-only, the password hidden until *Show*; nothing of it is stored or
  logged (`GET /nodes/{name}/credentials`, `app/node_credentials.py`). Notes live in `node_notes.json` (git-ignored; the
  design sketch keeps its own copy, which makes them undoable there and keeps them in a saved library project) and travel
  in a `.topoproj` export as `notes.json` (an import replaces the saved set). Endpoints: `GET /notes`,
  `PUT /notes/{name}` and the `/design/...` twins.
- **Wireshark-style packet capture** (`app/capture.py`): start/stop a
  capture on any live link and view it as a live, in-browser
  Wireshark-style packet table (click a link on the canvas) - a
  client-side pcap parser decodes Ethernet/ARP/IPv4/TCP/UDP/ICMP frames
  from the raw stream GNS3's own controller API exposes, with a
  click-to-expand protocol-detail tree and hex dump per packet. The
  equivalent real-Wireshark command
  (`curl -sN <origin>/links/.../capture/stream | wireshark -k -i -`) is
  always shown as plain selectable text for anyone who wants the actual
  external tool - never behind a clipboard-dependent popup, since
  `navigator.clipboard` needs a secure context (HTTPS or localhost) this
  app doesn't always have on a typical plain-HTTP LAN deployment.
- **Graceful degrade when the template-listing service is down**: if
  `load_graph()` can't reach it at startup, `app.state.graph` becomes
  `None` instead of the whole process refusing to start - the real
  error surfaces via the existing warning banner (with a "Retry" button,
  `POST /reload`), and only the live topology view is unavailable; the
  landing page, design mode, and the Logs panel all keep working
  regardless, since none of them touch `app.state.graph`. The app also
  **retries by itself** in the background (15s, 15s, 30s, 30s, then every
  60s, never while another change to the lab runs or a project is on hold)
  until the warning is gone - after a host reboot nobody has to press Retry or
  restart the process once the GNS3 VM has finished booting. It never replaces
  the GNS3 VM on its own (that stays with the startup check and the File menu).

- **Health check and orphan cleanup** (`app/maintenance.py`): File menu >
  "Health Check…" runs Mjonyr's structural `verify` against the
  live lab (GNS3 nodes started, ESXi VMs powered on, trunk NIC, port groups,
  links) and, if anything fails, offers its curated low-risk repairs (start
  stopped GNS3 nodes, power on stopped ESXi VMs, create missing port groups -
  never a redeploy of a genuinely missing VM/node). Missing VLAN
  subinterfaces on the GNS3 VM (lost on its reboot, so links to ESXi VMs carry
  no traffic) are never part of those repairs: re-creating them restarts the
  Cloud nodes, so the dialog asks for it separately
  (`POST /maintenance/verify` with `fix_vlan_subinterfaces`). "Find Orphans…" lists
  live GNS3 nodes and tool-created ESXi VMs that no node in the topology
  file describes anymore - what a partially failed live delete leaves behind -
  and the unused ESXi port groups (type `esxi_port_group`: on the tool's
  vSwitch, no VM adapter and no host port on them, not the trunk, not part of
  the topology; what node removals before Builder deleted a node's port groups
  itself left behind). It can delete them after a second, explicit
  confirmation (irreversible); a port group is checked again right before it
  is deleted.
- **Suggest fix** appears on failed Health Check rows that identify a device or link. Pick a target and
  optionally describe your goal. The Operator sends the failed check, target role and image, and adjacent
  links to the configured generator service (Mimyr). Review its explanation, warnings and commands before
  choosing **Add to Config Push**. This only appends to the editor; it preserves other devices and target
  options and never saves or pushes. Some structural checks can only be addressed in the topology or
  hypervisor, so the generator can return advice without commands.
  This feature requires the generator to implement `POST /api/suggest-fix`; older generators report that
  suggestions are unavailable. The existing automatic Health Check repairs are independent of this feature.
- **Connectivity test** (`app/connectivity_test.py`): File menu > "Connectivity Test…" puts real traffic on the lab
  network, which the structural health check does not. The VMs that share one layer-2 segment (a switch or a direct link)
  get a temporary address each from 198.18.0.0/15 (one /24 per segment), every one pings every other, and the addresses
  are removed again - also when something fails on the way. VMs behind a router are not tested against each other (they
  would fail for lack of routes, not because of the wiring) and are listed as skipped. It runs through the config-push
  engine, so it needs VMware Tools; on Linux the interface is taken away from NetworkManager for the test (it removes
  hand-set addresses otherwise), on Windows an ICMP firewall rule is added and removed. The clean-up puts back only what the setup changed (a state file in the VM records
  it): a Windows adapter that was on DHCP goes back to DHCP, one with a fixed address keeps it, and a Linux interface that was down is
  switched off again. API:
  `POST /maintenance/connectivity-test` (`{"nodes": [...], "count": 10, "size": 56}`, all optional) returns a `job_id`;
  `GET /maintenance/connectivity-test/{job_id}` shows `phase`, then the `pairs` (sent, received, loss, average round trip),
  `skipped`, `problems` and `all_ok`. Only one such test or config push runs at a time. Measured on the `big-lab-13`
  lab: 64-byte pings run without loss up to at least 200 per second, but 1400-byte pings above about 50 per second
  (roughly 0.6 Mbit/s per direction) lose packets - the emulated path (QEMU switch image inside the GNS3 VM), not the ESXi
  host, is the limit. Measured on the GNS3 VM under load (`spikes/gns3_vm_load_probe.py`): the single vCPU of the switch node
  `SW1` (Cisco `vios_l2`) sits at 99.9 % while the VM as a whole is still a third idle; KVM and nested virtualization are active.

## GNS3 VM Deploy

Replaces the configured GNS3 VM with a freshly imported one from its own
OVA (`src.gns3_vm_deploy.deploy_fresh_gns3_vm`, in Mjonyr) -
available two ways. The new VM always gets **8 vCPUs and 16 GB RAM** (at most the host's logical processors and half of its memory) (set after the
import, before it is powered on), whatever the OVA declares - the stock OVA's
1 vCPU / 2 GB cannot boot a handful of IOSv nodes:

- **On demand**, via File menu > "Deploy Fresh GNS3 VM…" - e.g. to
  recover from a corrupted GNS3 VM without restarting this whole
  process.
- **Automatically at startup** on an active host. The Operator looks for
  the configured VM name first, then checks the ESXi inventory for one
  identifiable GNS3 VM. It imports an OVA only when no match exists.

An explicit OVA template and `esxi.gns3_vm_mgmt_network` take precedence.
For a first deployment without those settings, the Operator can select the only
GNS3 OVA from the catalog and reuse a standard port group on the ESXi management
network. It prefers `VM Network` when it shares the same uplink switch and VLAN
as the management VMkernel interface. Select the missing settings in host
settings when discovery is inconclusive. The ESXi host pulls the
template OVA itself from the HTTP server named by `api.ova_base_url`, so that server has to be
reachable from the host, and the Operator needs valid credentials for the target ESXi host.

An existing same-named VM is always powered off and renamed as a
timestamped backup first, never touched destructively by default. Two
further options, both configured/confirmed explicitly given their real
consequences:

- **Delete the old VM permanently** instead of leaving it as a backup -
  a second, separate confirmation in the GUI (irreversible, so it's
  never bundled into the main "Deploy" confirmation), or `delete_old_vm`
  on `POST /gns3-vm/deploy`. Only ever deletes the old VM *after* the
  new one has confirmed itself alive by reporting an IP - a new VM that
  never comes up leaves the old one untouched, exactly as if this
  option had been off.
- **Pin the VM's MAC address to a configured range** -
  `esxi.gns3_vm_mac_range: [start_mac, end_mac]` in `settings.yml`, e.g.
  so a DHCP server can be set up to only hand out IP addresses to MACs
  in that range. If the old VM's own MAC already falls in the range,
  it's kept as-is (preserves the same DHCP-leased IP across a
  redeploy); otherwise a free MAC from the range is picked, avoiding
  every other VM currently on the ESXi host.

A missing trunk network (`esxi.trunk_port_group`) is auto-created on a
genuinely fresh ESXi host, the same way a normal topology deploy already
self-heals it. A missing *management* network is not auto-created -
that's an externally-managed network this tool has no safe way to guess
settings for, so it still fails loudly.

## Running it

The Mjonyr library is installed from the `dev` branch of the repository currently named `TopologyBuilder`.
The dependency URL in `pyproject.toml` follows that repository name until its GitHub rename is complete.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
cp settings.example.yml settings.yml   # configure the ESXi/GNS3 host
cp .env.example .env                    # machine-wide settings only; host passwords are entered in the host settings
export TOPOLOGYOPERATOR_SETTINGS=settings.yml
uvicorn app.main:app --reload
```

For a long-running instance add `--timeout-graceful-shutdown 10`: without it an old process that is still holding open
console WebSockets can hang in its shutdown and survive a restart for days (seen on the test box, where `kill` had no effect
and only `kill -9` helped).

Open `http://localhost:8000/` (or wherever it's bound) - the landing
page lists whatever settings.yml profiles have been uploaded via the
UI's own "Add host" tile; the file `TOPOLOGYOPERATOR_SETTINGS` points
at on startup shows up there too, already marked active, so a first run
has something to click into immediately.

## Host configuration designer and settings

Choose **Create/Design a Host** on the home screen to build a host
profile. The whole form is one scrollable page: General, ESXi host, Networking, GNS3, API services and
Credentials cover 21 host/runtime settings plus both passwords, with
Mjonyr defaults filled in and automatic options left blank.
The generated YAML at the bottom updates while you type. **Download YAML**
saves a local copy; **Create host** adds a named profile without activating it
or deploying anything. Existing filenames are rejected rather than overwritten.

**Default values** of the form come from Mjonyr, optionally overridden
by a dedicated file: copy `host_defaults.example.yml` to `host_defaults.yml` (or
set `TOPOLOGYOPERATOR_HOST_DEFAULTS`), keep only the lines to change - same
layout as a host settings file, no passwords. It is read each time the form is
opened (no restart); an invalid file is ignored as a whole and the reason is
logged. Existing hosts still show the real default for anything they don't set.
The GNS3 VM template field prefills itself too, but only on a brand-new host
whose catalog has exactly one GNS3-tagged template - it still has to be typed
(or confirmed/changed) whenever that's ambiguous, and an existing host's own
stored choice is never touched.

The vSwitch and trunk port group fields default to a fixed name
(`internal_network`/`PG_GNS3_TRUNK`) that gets created automatically - by that
name - the first time the GNS3 VM is deployed to this host, so a new host
normally needs no changes there either. The one thing that genuinely can't be
guessed is which existing ESXi network is the **management** network for the
GNS3 VM's first adapter - that has to already exist (it's how the host stays
reachable at all), so picking the wrong one risks cutting off access; it stays
a manual choice.

Each host tile's **Settings** button opens the same page for an existing
profile. Optional values, booleans, ports, protected port-group lists, and MAC
ranges have dedicated inputs and validation.

**Service addresses**: a host profile must name the four services it uses (`api.esxi_template_server_url`,
`api.gns3_template_server_url`, `api.topology_generator_url`, `api.ova_base_url` - the HTTP server the ESXi hosts pull the template OVAs from) - or the matching environment
variable must (`ESXI_TEMPLATE_SERVER_URL`, ..., which is how the appliance points everything somewhere else). The built-in
lab addresses of Mjonyr are not used as a fallback: activating a profile without them is refused with a message
naming the missing keys (HTTP 400 on the gateway), and a backend started with such a profile stops with the same text in
its log. A profile written for the retired OVA deploy service still has `api.ova_deploy_url`: replace that line by
`api.ova_base_url` (the key is ignored otherwise and the profile is refused for the missing new key).

**Passwords** can be pasted into the Credentials section. The settings loader
does not accept passwords in YAML, so they are stored apart from it, per host, in
`<profiles dir>/.secrets/<profile>.json` (mode 0600) and applied at startup
(the Operator does not read `ESXI_PASSWORD`/`GNS3_PASSWORD` from the environment any
more). A damaged secrets file is not treated as "no passwords": it is moved aside to
`<profile>.json.corrupt-<time>`, logged, and named in the startup warning (and once in
the host settings dialog). The Operator refuses to open an ESXi session if its password is missing.
Creating the live topology backend requires both passwords. The error names
the missing service and points to Host settings > Credentials.
They are write-only: the server only reports
*whether* one is stored, an empty field keeps it, and they never appear in the
YAML, the preview, the Test connections request or the log. Deleting a host
deletes its stored passwords; a changed password takes effect after
Apply / restart.

**Test connections** uses the unsaved form values from the server. Each service
shows its address, check type, elapsed time, status, and diagnostic message.
ESXi and GNS3 checks test TCP reachability; API checks request the base URL.
An HTTP 404 means the server responded but has no base-path route; these checks
do not authenticate or run generation/deployment. GNS3 is skipped until its VM
address is known for the selected host.

**Save settings** retains unexposed YAML settings but removes YAML comments.
**Apply / restart** restarts the selected profile's backend and activates it. This reloads saved credentials in gateway mode;
open consoles disconnect. The active settings file is included even when it
lives outside the uploaded profiles directory.

## Accounts, roles and the admin panel

Every page and API request requires a signed-in session; `app/auth_middleware.py`
redirects HTML requests to `/login` and returns 401 JSON for everything else, with
a short allow-list (`/login`, `/logout`, `/health`, static assets needed to render
the login page). `/login` is a plain HTML form (no JS framework, no browser-native
auth popup) with a "Stay logged in" checkbox - unchecked sessions last 12 hours,
checked ones last 30 days; its background is a blurred photo (`app/static/login-bg.jpg`)
behind a glass-panel card, still styled from `styles.css` so it stays in sync with
the rest of the app's theme. Passwords are hashed with salted PBKDF2-HMAC-SHA256
(600,000 iterations, ~0.36 s per check on the testbox); sessions are HMAC-signed cookies. Both use only the standard
library - no new dependency. The check runs in a worker thread, so a login never holds up other requests, and an unknown
username is checked against a dummy hash, so the answer time does not tell which usernames exist (both measured
2026-12-02: before, an unknown name was answered in 2 ms and a real one in 362 ms, and the gateway answered nothing else
during a login). The gateway asks systemd whether the selected backend runs at most every 2 s per host
(`backend_manager.is_active_cached`) and decides the target in a worker thread; before, a `systemctl` call on every
proxied request cost ~9.5 ms on the event loop (gateway +11.8 ms per request, at most ~76 requests/s for all users;
now +2.4 ms and ~255 requests/s). Accounts live in `users.json` (gitignored, path
overridable via `TOPOLOGYOPERATOR_USERS_FILE`); the session-signing secret is
generated once into `session_secret.key` next to it and persists across restarts.
Each account also stores its page settings (`preferences`, defaults in `users.PREFERENCE_DEFAULTS`), so they hold on
every device. So far one: **disruption warnings** - whether the page asks before adding a node, link or interface or
importing a bundle that deletes nothing ("Running ESXi connections drop for a moment."). A user switches them with
Settings > Disruption warnings or with "Don't show these warnings again" in the dialog (`PUT /me/preferences`); an admin
switches them for any account in the admin panel's user list (Warnings column, `PUT /admin/users/{name}/preferences`,
audit event `user_preferences_changed`). `GET /me` returns them. Actions that delete something (remove an interface, an
import that deletes devices, Review & Apply) always ask.
(Behind the gateway these files must be absolute shared paths - see `deploy/README.md`; a gateway or managed backend
without them refuses to start.) If Mjonyr's test switch `LITERAL_API_VALUES` is set, startup logs a warning
that the template lists are hardcoded and the template services are not asked.
If `users.json` doesn't exist at startup, one `admin` account is created with the
default password `admin` - deliberately predictable, not a generated secret, since
it's meant to be the very first login on a fresh install and changed right away via
the admin panel; logged once at `WARNING` level as a reminder.
For any installation that other people can reach, set `TOPOLOGYOPERATOR_BOOTSTRAP_PASSWORD` before the first start: that value
becomes the first admin's password instead of `admin` (and is never logged). Without it, change the password at once.

**After login the chosen server's canvas opens directly** (not the main menu). The login and the gateway's **Activate** both
redirect to `/?enter=1`; the page (`startView()` in `app/static/import-and-generate.js`) removes the flag at once, checks `/health`
and opens the live canvas of the active host. Without a chosen server the gateway first shows its picker (`/pick-backend`), and a
failed activation (not allowed, unknown, service addresses missing, backend not healthy) stays on the picker with a one-line
message. Everything else still lands on the main menu: reload, Back, a bookmark, the **Main Menu** button, a host that is down, a
single-process install with more than one usable host. A host without a project opens its canvas with the banner and a
**Choose project...** button. In the gateway deployment a **Switch server** entry (menubar and main menu) returns to the picker, and
a tile of another host switches this browser's session to it without any restart.

Three roles share the same login flow: `admin`, `user` and `readonly`. Regular
users keep full access to everything they always had, destructive actions
included (Find Orphans, Deploy Fresh GNS3 VM, etc. are not role-gated).
Admin-only: creating/deleting/activating a settings profile and editing its
connection settings (`app/routes/host_settings.py`), user account
management, and enabling AI configuration in Config Push - plus, on the
gateway only, explicitly restarting a backend (`POST
/settings-profiles/{filename}/restart`, separate from activate, which any
logged-in user may do there). The right panel's status bar (above the node
list, next to the "Connected: N nodes" text) shows the signed-in username
(`GET /me`). The host overview also has a **Log out** button. Hover over the
canvas username or activate it with the keyboard or a tap to open **Log
out**. Admins also get an **Admin Panel** link to `/admin.html`, a small
standalone page (own JS, not part of the canvas SPA) for user CRUD, the AI
configuration switch, and logs (below).

`readonly` is a blanket, middleware-level block (`app/auth_middleware.py`):
every request whose method isn't `GET`/`HEAD`/`OPTIONS` gets a 403 before it
reaches any route, including anything proxied to a backend behind the gateway - a new
mutating endpoint added later is covered automatically, nothing to remember
per route. The one exemption is picking which backend a readonly user's own
session points at (`POST /settings-profiles/{filename}/activate`) - that's
choosing what to look at, not an infrastructure change. WebSocket console/VM-
screen connections are deliberately **not** blocked for `readonly` - watching
a device's console/screen is fine for an observer; a real "watch but don't
type" split would need new logic in `app/console.py`/`app/serial_console.py`
and wasn't judged worth the complexity for this project.

Each user also has an `allowed_hosts` field (`app/users.py`); the admin panel
creates accounts with `"ALL"` - every settings-profile filename. The field is
always stored explicitly: a `users.json` from before this rule (no
`$schema_version` marker) is migrated once at startup, every entry without the
field gets `"ALL"` (what a missing field used to mean), so nothing changes for
existing accounts. After that a missing or malformed field - a hand-edited
entry - grants **no** host (fail closed). An admin can
restrict a regular user to a specific list of filenames from the admin panel's
per-user "Allowed hosts" control (click the summary to open a checklist of
every existing profile); `GET /settings-profiles` then only lists the
filenames that user may see. Admins are never restricted by their own
`allowed_hosts` value, regardless of what it's set to - "admin" already means
install-wide access everywhere else in this project. The admin panel also has
a **Bulk add users** section: paste `username;password` lines (one account per
line, split on the first `;` only so a password may itself contain `;` or any
other character), pick a shared role and host restriction for the whole
batch, and import - one bad line (duplicate username, too-short password, a
typo with no `;`) reports an error for that line without stopping the rest
(`POST /admin/users/bulk`).

The admin panel's **Logs** section has an **Export logs** link (just the
existing `GET /logs/download`, open to every signed-in user like the Logs
page's own Download button - not admin-only, so this is a shortcut, not a
restriction) and a **Summarize with AI** button (`POST
/admin/logs/summarize`, admin-only): sends the most recent 2,000 log lines,
path-redacted (`app/public_text.redact_log_text`, same redaction already
used for `/logs/entries`/`/logs/download`), to the configured Topology
Generator's `POST /api/summarize-text` (mirrors `/api/suggest-fix`'s shape -
one best-effort attempt, no internal retry) and shows the plain-text summary
below the button.

Long instructional text that used to sit permanently under a field (Config Push's
command-format notes, the host-config dialog's per-field captions) now collapses
behind a small "?" button instead - `app/static/info-popover.js`, one
document-level delegated click listener shared by every such button.

The admin panel's **Audit log** section (`GET /admin/audit-log`, admin-only)
is a second, much smaller log than the main verbose one: named
security/admin events only (`login_success`/`login_failure`, `logout`,
`user_created`/`user_deleted`/`user_role_changed`/`user_password_changed`/
`user_allowed_hosts_changed`, `ai_snippet_topics_changed`, and, on the
gateway, `host_activate`/`host_restart`) - who did what, without scrolling
through every request. `app/audit_log.py`, same bounded-line-count file
rotation as the main log (`app/log_store.py`'s `LineLimitedFile`), its own
file (`TOPOLOGYOPERATOR_AUDIT_LOG_FILE`, default `audit.log`). A write
failure never breaks the action it's recording - it's logged to the regular
log instead. Backend-side actions (config push, node/link add/remove,
project deploy) are out of scope for this first pass; the exception are the VM snapshot events (`vm_snapshot_*`, see "VM snapshots").

The audit log section can be narrowed and exported: an event list, a username box and a free-text search (event name, user or
detail, case-insensitive) filter the table, and **Export CSV** downloads every retained event that matches the same filters
(`GET /admin/audit-log?event=&username=&search=&limit=` - `limit` default 200, at most 5000; `GET /admin/audit-log/events` lists the
event names the log holds; `GET /admin/audit-log/download` is the CSV with UTC times, formula-looking cells defused). All three
are admin-only, on the gateway and in a single-process install.

The user list in the admin panel has a **Last sign-in** column: the time of the account's latest `login_success` in the audit log
(`GET /admin/users` carries it as `last_login`, `null` = none retained - the log is bounded, so an old sign-in can be gone).
Display only, nothing is stored extra.

On the gateway's "choose a server" page, each tile also shows who's
currently routed to that backend (`app/backend_presence.py`, in-memory only,
a 5-minute window) - a plain count for everyone, and for an admin the actual
usernames too, so restarting a shared host doesn't surprise someone else
using it.

**Connection lost (Haymdal).** When the server stops answering, the canvas shows a full-screen "Connection lost" card instead of
failing quietly (`app/static/connection-monitor.js`, client-side so it keeps working while the server is away). It wraps
`fetch` once: a network error or a gateway 502/503/504 that is not the app's own JSON body, two checks 3 seconds apart,
and a heartbeat every 20 seconds while the tab is visible. The card names the layer that is down - Browser, Gateway,
Server (the selected host's backend, as systemd sees it through `GET /gateway/status`, which needs a session and is
answered by the gateway itself) and Host - shows since when, retries after 2, 4, 8 and then every 15 seconds with a
countdown, offers "Retry now", "Choose another server" and "Sign out", and disappears by itself (a green "Connected again"
for 3 seconds, the canvas is reloaded in place, or the page reloads once if the server version changed). Problems of a
reachable template services stay in their own banners. The host layer uses `GET /connection/host` to make a read-only
ESXi API call, with a bounded wait and one shared probe per backend. A lost host connection opens the overlay even while
the gateway and backend are healthy. It warns that deployment may have stopped partway and asks the user to check its result.
A session that ended goes to
`/login?next=...`, and the sign-in page returns to that same-origin path. A browser navigation or reload during an outage
gets the same card from the gateway (`error_pages.unavailable_html`) instead of the raw proxy error. A single-process
install without a gateway has no `/gateway/health` and shows three layers.

## Working on the canvas

The live and design device palettes hide the infrastructure templates
`gns3-vm`, `ginnungagap-appliance` and every versioned appliance image
(`ginnungagap-appliance-…`, for example `ginnungagap-appliance-v1.0.0`). To replace that list, set
`TOPOLOGYOPERATOR_HIDDEN_TEMPLATE_NAMES` to comma-separated complete template
names. Matching is case-insensitive. The OVA catalog for host setup still
includes the GNS3 VM image.

Modelled on GNS3's own GUI. Everything below works in the offline design canvas;
the live canvas gets the same except where a change would touch real VMs.

- **Selection**: click a node; Ctrl/Cmd/Shift-click adds or removes one;
  Shift-drag on empty canvas draws a rubber band (Ctrl adds); Ctrl+A selects all.
  Several selected nodes open a selection popup (Start/Stop/Reload live, Copy in
  design mode, Delete) and move together when you drag one. The status bar shows
  running / capturing / selected counts.
- **Undo / redo** (Edit menu, Ctrl+Z / Ctrl+Y). In the design canvas every change
  is a step (up to 100, kept by the server in `app/design_history.py`, so it also
  covers delete, paste, reset, a generated topology and an opened project, and works
  during a template outage). In a live project only node moves and drawings are
  undoable (client-side) - adding or removing nodes/links changes real VMs, so those
  keep their confirmation dialogs instead.
- **Copy / paste / duplicate** (design only): copies nodes with the links between
  them and pastes them under new names (`R1` -> `R2`) as one undo step.
- **Delete** key deletes the selection (or the selected drawing).
- **Find node** (Ctrl+F): type part of a name, role or image, Enter centres the view
  on it and selects it.
- **Align / distribute** (Edit menu, two or more nodes selected; distribute needs three): Align Left / Centre / Right / Top /
  Middle / Bottom move the selection to the outermost coordinate (or the middle of the occupied range); Distribute
  Horizontally / Vertically keep the two outermost nodes and space the others evenly. Only layout positions change (never a
  real VM), it is one undo step, and an already aligned selection changes nothing.
- **Device list** (Export > Device List (CSV)): one row per device - name, role, image, environment, live status and every
  link as `interface -> peer (peer interface)` - as a UTF-8 CSV for a spreadsheet; cells that start with `=`, `+`, `-` or `@`
  get a leading apostrophe so a spreadsheet never runs them as formulas.
- **Nodes menu** (live): Start All / Stop All / Reload All.
- **Link conditions** (live, link popup): delay + jitter, packet loss, corruption and
  suspend, applied to the running GNS3 link (its "filters"); an impaired link is drawn
  dashed orange, a suspended one dashed red. Filters set elsewhere (bpf,
  frequency drop) are kept, never wiped.
- **Keyboard**: arrows move the selection (Shift = 5x), + / - / 0 zoom and fit,
  `?` lists every shortcut (also Edit > Keyboard Shortcuts).

**Name it and deploy**: File > Deploy to Host asks for a project name when the design was never
saved - it saves the design to the library under that name and deploys it in one step (a different
name than the open project's saves a new project). Save Project also just asks for a name.

When preparing a different project in gateway mode, its backend restarts before activation so it loads the selected
topology path. Deployment preview checks the loaded project as well as the saved selection. A deployment request with
a stale project receives HTTP 409. Unexpected failures in an import worker finish the job with an error status.

**Deploy from the warning banner**: when the project selected for the active host
does not exist in GNS3 yet ("No GNS3 project named ... has this topology actually been
deployed?"), the banner shows a **Deploy project...** button next to Retry. It asks
for confirmation (node/link counts and whether the host deploys incrementally or
rebuilds everything - a full deployment can remove devices that are not in the project)
and then runs the same job as File > Deploy to Host. `GET /health` reports it as
`deployable_project`.

**Start the GNS3 VM from the warning banner**: while the banner is shown and the configured GNS3 VM is switched off
(or suspended) on the ESXi host - typically after the host restarted, nothing powers it on by itself - the banner offers
**Start GNS3 VM**. It powers the VM on, then asks the server every few seconds (`POST /reload`) until VMware Tools report
an address (up to 5 minutes) and reloads the canvas. A VM that is on but reports no address gets **Restart GNS3 VM**
instead (a hard reset, behind a confirmation). `GET /health` reports the state as `gns3_vm` (`name`, `power_state`,
`action`: `start`, `restart`, `deploy` (VM missing entirely) or null; only asked while something is wrong, and never waits for an ESXi connect),
`POST /gns3-vm/start` does the action. A GNS3 VM that does not exist on the host at all (and a template for a new one is
selected) gets **Deploy GNS3 VM...** instead, which runs the File menu's deploy flow. The same buttons sit in the
template-service banner at the top of every screen (`/templates/health` carries `gns3_vm` while that service has a
problem), next to **Check again**: the template services read their sources only on a timer (GNS3 every 5 minutes, the
ESXi share every 15), so that button - and, once a started GNS3 VM has an address, the page by itself - calls
`POST /templates/refresh`, which asks both services' `POST /api/refresh` to run their collector right away (repeated
after a few seconds because the GNS3 service inside a fresh VM needs a moment longer than its address) and waits up to a
minute for them to list templates again. `/templates/health` reports `refreshable` (a service answered, so asking helps);
a service without that endpoint, or not set up for it (the host needs the request folder and the `.path` unit from
Hugyn and Munyn), is simply left to its own timer - the answer says which one took the request.

## Template Share

The Admin Panel lists the ESXi templates and the status of their OVA files. Use **Import template…** to upload an OVA and
enter its catalog information. The Operator writes the file with its SHA-256 in the name and generates the YAML. Use
**Edit…** to update metadata. The catalog reflects changes on the next collector run.
An upload can contain one OVA up to 32 GiB.

Enable **Allow admins to manage ESXi templates in the Admin Panel** in the Appliance setup under **Template store**.
On a standalone or gateway installation, set `TOPOLOGYOPERATOR_TEMPLATE_SHARE_DIR` on the process serving the Admin Panel
to the absolute path of its already mounted writable share. An optional `TOPOLOGYOPERATOR_TEMPLATE_REFRESH_MINUTES`
sets the refresh interval shown in the panel. GNS3 templates are collected from GNS3.

## Updates (Idynoun)

On the Ginnungagap appliance the admin panel has a section **Updates**: per component the installed and the available
version with the code names (Ginnungagap appliance, Igdrasyl, Mjonyr, Hugyn and Munyn, Mimyr), a **Check for updates**
button and, when a check found a release, **Update now...** with a confirmation that names the release, the services it
restarts and the backup that is made first. All explanatory text is behind the "i" icon next to the title. Idynoun is the
appliance's updater (`ginnungagap update`); this app only shows what it left and asks it - it installs nothing itself and has
no Docker socket or root.

* **Admin only, never automatic.** `GET /admin/updates`, `POST /admin/updates/check` and `POST /admin/updates/apply` need the admin
  role (`require_admin`; a regular or read-only user gets 403, a signed-out one 401). The apply takes exactly
  `{"version": ..., "confirm": true}` (any other field is refused), only for the release the last check found, and not while a
  request or an update is under way (409). A check that is older than the installed release (an update or a rollback ran since)
  counts as out of date and offers nothing. Nothing in the page or the server applies an update by itself; there is no timer.
* **How it reaches the host.** The appliance mounts the update state read-only (`TOPOLOGYOPERATOR_UPDATE_STATE_DIR`, files
  `installed.json`, `available.json`, `transaction.json`, `web-status.json`) and one request folder
  (`TOPOLOGYOPERATOR_UPDATE_REQUEST_DIR`, the only place this app writes: a single `request.json` with id, action, the
  signed-in user name, the role and, for an apply, the confirmed version). The host's own systemd path unit validates it again
  and runs `ginnungagap update --check` or `--apply --yes --version X` (appliance README, "Updating from the web"). Everything
  read from those folders is treated as untrusted text: known fields only, cut to a safe length, no links followed, size
  limit. Where the variables are not set (anything that is not the appliance) the section says it is not available and offers
  nothing. `app/update_panel.py`, `app/routes/updates.py`, `app/static/admin-updates.js`.
* **Audit.** The Operator's audit log (Accounts above) gets `update_check_requested`, `update_apply_requested` (user name, the
  release, the request id) and, once the request ended, `update_result` (its outcome, under the name of who asked; written by
  the next admin request that sees the finished result, once per request id). The host's update audit log names the same person
  as `web:<user name>`.
* **The restart.** While the web app itself is restarted by an update the page keeps asking with a back-off (2, 4, 8, then 15
  seconds) and says so in the section; the admin page carries the same "Connection lost" overlay as the canvas
  (`connection-monitor.js`), which covers the screen for the few seconds and reloads the page when the new version answers.
  The overlay and the landing page carry no code names; the Updates section is the place for them.
* Tests: `tests/test_update_panel.py` (fake state and request folders, no network).

## Images (the automated image build)

The admin panel has a section **Images**: a read-only health row for the automated build of the appliance images (the build
machine of the Ginnungagap-Appliance repository, `image/build/`). It is only in the menu where a build machine is set up
(`TOPOLOGYOPERATOR_IMAGE_BUILD_STATUS_URL`, see below) - it is of use only to whoever maintains the appliance images, nothing else
in the app depends on it (hidden on the testbox since 2026-12-02, user decision). It shows the last build with its age and result (a coloured dot:
green published, red failed, blocked or interrupted, amber while a build runs or builds are paused, grey when nothing has run yet),
whether a build is running or paused, and a table of the last 20 builds (version, result, when it ended, checks passed, short
reason). All explanatory text is behind the "i" icon. It changes nothing on the build machine and sends no alarm. The decision to
have it was taken on 2026-11-24 as the one exception to "no monitoring" of the single-VM design: it is a status row, not a monitoring stack.

* **Off by default.** The build machine has an optional status page (`status_http`, `GET /status.json`, schema 1). This section is
  switched on by pointing the process that serves the admin panel (the gateway) at it:
  `TOPOLOGYOPERATOR_IMAGE_BUILD_STATUS_URL=http://<build machine>:<port>` (a host, or the full `.../status.json`; no user name,
  query or other path). Where the variable is not set the section says it is not set up and offers nothing.
* **Admin only.** `GET /admin/image-builds` needs the admin role (`require_admin`; a regular or read-only user gets 403, a
  signed-out one is sent to the login). It lives on the gateway because the build is a property of the whole installation, not of one host.
* **Untrusted input.** The page asks the build machine from the server, never from the browser: one request, 3 seconds, no
  redirects, at most 256 KB, the answer cached for 10 seconds. Only known fields are used, texts are cut to 200 characters and stripped
  of control characters, versions must look like versions, and a machine that is down, slow or answering nonsense gives one plain
  sentence ("cannot be reached", "did not answer in time", "answered with something unexpected"), never a stack trace and never the address.
  The page refreshes itself once a minute, only while the section is on screen.
* Files: `app/image_build_status.py`, `app/routes/image_builds.py`, `app/static/admin-images.js`; tests: `tests/test_image_build_status.py`
  (a real local HTTP server plays the build machine: healthy, bad results, building, paused, down, slow, redirect, oversized, garbage).

## Device configs saved with the project

The Config Push tab sends raw command lists per device (JSON: device name -> list of lines, sent verbatim; **up to 10 000
commands per device**). Select a host before pushing commands or opening its ESXi serial console.
With **Save to project** the lists are stored with the library project (`configs.json` next to its
topology; **Load from project** brings them back, and they are loaded when the tab opens). The switch **Push automatically
after deploy and resume** makes the app push them by itself - right after the deploy of that project (they travel in the
deployment bundle) and after a **Resume** from hold. Endpoints: `GET/PUT /project/configs` (the active host's project) and
`GET/PUT /projects/{id}/configs`; limits: 200 devices, 10 000 commands per device, 4000 characters per command, 8 MB.

**A push from the API** (`POST /config-push`, `POST /config-push/jobs`) gets the same limits (422 for no device, a device
without commands, more than 10 000 commands, a command over 4000 characters or with a NUL byte), and only one push runs at
a time: a direct push while a job (or a connectivity test) runs answers 409 like a second job. `GET /config-push/jobs/current`
returns the running job's progress (404 when none runs) - the Push tab uses it to show a push again after a page reload, and
when **Push** is refused because one runs. A device object's `username` and `password` go together (one alone is a 422;
neither = the template catalog's account). While the page follows a job it survives up to 10 failed polls in a row (a
restarting gateway); a job the server no longer knows (404) ends the display with a pointer to the Push history.

How a device's result reads: a device that could not be reached says no command ran; a push that stopped part-way says "Stopped
after n of m commands"; a very long push (over 300 commands) lists the failed commands and the last 50 and says so. A serial
line or GNS3 console that breaks half way keeps the commands that already ran in the result. On a VM with guest operations,
a command is given 60 s: when it takes longer (or the guest goes away while it runs, e.g. `reboot`), the result says "timed out
after 60 s ... may still be running" / "lost contact with the guest" - and such a first command is NOT run again by the waiting
push (it is only repeated when nothing could be started). Output beyond 20 000 characters keeps its end, where the error is.

**Insert snippet…** appends a saved snippet to one device in the editor. It preserves other devices and options such as
`via` on the target. Review the combined commands before choosing **Push** or **Save to project**. Manage the library
through `GET /config-snippets` (list), `GET/PUT/DELETE /config-snippets/{name}` (read, create/update, delete).
For example, PUT `{"label":"Router info","commands":["show version"]}` to `/config-snippets/router-info.json`.
The library is shared across projects on this Operator instance. Files are stored in `config_snippets/` by default
(`TOPOLOGYOPERATOR_CONFIG_SNIPPETS_DIR`); keep credentials out of shared snippets.

**View → Config Push → Generate with AI** takes a device and a prompt. The Operator supplies the
active device's role, image, platform, interfaces and adjacent links to the generator service, which
answers with the device's real commands - for any device and any request, there is no list of
allowed settings. Every device that can receive a push is offered, with the platform it is written for:

| Platform | Which devices | Commands | Pushed through, and how |
|---|---|---|---|
| `iosvl2`, `iosv` | GNS3 `Cisco IOSvL2` / `Cisco IOSv` | Cisco IOS lines without `configure terminal`, `end` or `write` | console (Netmiko); entered in global configuration mode, left again afterwards (also after an error) |
| `linux` | any ESXi VM that is not Windows, MikroTik or pfSense/OPNsense | shell commands as root | guest operations (`/bin/bash -c` with the template's root login) or serial console, as written |
| `windows` | ESXi Windows VMs | PowerShell or cmd one-liners | guest operations; each command runs in PowerShell (see below) |
| `routeros` | ESXi MikroTik VMs | RouterOS terminal commands | serial console, as written |
| `pfsense` | ESXi pfSense / OPNsense VMs | shell commands as root | serial console (menu option 8, shell), as written |
| `vpcs` | GNS3 `VPCS` | VPCS commands | console (Netmiko), as written |
| `other` | any other GNS3 template with a telnet console | the node's own console commands | console (Netmiko), as written |

The wrapping is the push path's own `native_shell` option (`DeviceSpec.native_shell`, also usable in a manual
push as `{"commands": [...], "native_shell": true}`; default off = every command verbatim). On a Cisco IOS console it
checks the current prompt first: an existing global configuration prompt is reused; an interface or routing
submode is left with `end` before entering global configuration mode. It sends `configure terminal` only
when needed and finishes with `end`, even when a command failed, so the console is never left in
configuration mode; these mode transitions do not show up in the results. On a Windows VM each command is run as
`powershell -NoProfile -NonInteractive -OutputFormat Text -EncodedCommand ...` (the script travels base64-encoded, so
quotes, pipes and `%` reach PowerShell unchanged); a command that already starts with `cmd`, `powershell` or `pwsh` is
left alone, and the result lists the command as written. Linux, RouterOS, pfSense/OPNsense, VPCS and other GNS3 nodes
get every command exactly as written, one at a time, in a separate shell each (like any manual push). Nothing is
saved to a device's startup configuration unless a command does it.

**Interface names inside the guest.** The names of the topology (`eth0`, `eth1`, ...) do not exist in a VM on ESXi: a
Linux guest calls its vmxnet3 NICs `ens160`, `ens192`, `ens224`, ... (by PCI slot, so a hot-added NIC can get a name that
sorts between the others), a Windows guest `Ethernet0`, `Ethernet1`, ... For a `linux` or `windows` device the Operator
therefore resolves the real names before it calls the generator (`app/guest_nics.py`): for each linked interface it takes
the MAC of the VM's NIC that sits on the port group `<node>_<interface>` (ESXi), reads the guest's own NIC list through
guest operations with the template's login (`ip -o link`; on Windows `Get-NetAdapter` in PowerShell) and joins the two
by MAC. The generator then gets the guest names in `context.ports` and `context.links` and writes commands for them
(`ip addr add ... dev ens192`, `-InterfaceAlias "Ethernet1"`); the review box lists `Interfaces: eth0 (guest ens192), ...`
and the draft carries the same as `interfaces: [{"topology", "guest"}]`. Nothing is cached: every draft asks ESXi and the
guest again. If VMware Tools is not running, the NIC list can not be read or a MAC is not found, nothing is blocked: the
topology names are used and the draft carries the warning `could not resolve guest interface names, topology names used`
(when only some interfaces fail: `could not resolve the guest interface name of eth1, topology name used`). Two guest
interfaces with one MAC (a bridge on top of a NIC) are not guessed between. GNS3 nodes (their consoles use the real names)
and appliances reached over serial (MikroTik, pfSense/OPNsense) are not changed.

Because the generator only knows the guest names, the prompt is rewritten as well, but only when at least one name was
really resolved (never in the fallback): every topology interface name in the text becomes the guest's name, ignoring
case, in one pass with one pattern (longest names first, so `eth2` to `ens160` is never rewritten again by a later rule).
Only whole tokens are replaced - not parts of words (`method0`), paths, host names or addresses (`10.0.0.eth0`) - and a
VLAN suffix stays (`eth0.30` becomes `ens192.30`). The rewritten text is returned as `prompt_used`, and the review box shows
`Prompt as sent: ...` (as plain text) only when it differs from what was typed. The 1500 character limit also applies to the
rewritten prompt: if the longer guest names push it over, the draft is refused with a reason instead of being sent. In
addition the context carries `interface_aliases` (`{"ens192": "eth0", ...}`, guest name to topology name, only for resolved
interfaces whose names differ), so a loose mention such as "the port towards SW1" or an `eth0` the rewrite did not touch is
still unambiguous for the generator. The field is only sent when there is an alias; a generator from before it answers
`422` ("extra inputs are not permitted" for `interface_aliases`), and the Operator then repeats the request once without the
field, so old and new generators both work.

**The generator contract.** `POST {generator}/api/config-draft` with `{"prompt", "context"}` and the Bearer token.
`200` answers `{"commands": [str, ...], "warnings": [str, ...]}` - 1 to 200 commands of 1 to 500 characters, one line
each. `422` with a `detail` text means the generator refuses the request; the Operator shows that text to the user
unchanged. Any other answer is reported as "generator unavailable".

**Safety model.** The commands are never pushed without a human step:

- *Defensive validation.* The Operator checks the reply again: 1 to 200 commands, at most 500 characters and one plain
  line each (no control characters, no NUL, no markdown fence), blank lines dropped, at most 20 000 bytes in total. A Cisco
  draft that enters or leaves configuration mode itself has those lines removed, because the push does it. Anything else
  is refused with a reason; no command is ever restricted by kind.
- *Advisory warnings.* The Operator scans the commands locally and adds its own warnings to the generator's: restart or
  power-off (`reload`, `reboot`, `shutdown /r`, `@reboot`), erasing or formatting (`erase`, `write erase`, `format`,
  `mkfs`, `dd of=/dev/`), recursive deletion (`rm -rf`, `Remove-Item -Recurse`, `rd /s`), shutting down an interface or
  network service (`shutdown`, `ip link set ... down`, `Disable-NetAdapter`), firewall flushing, default-route changes
  and credentials (`password`, `secret`, `username`, `chpasswd`; these warnings never repeat the command). The scan is
  a short pattern list, not a proof of safety. Flagged commands stay in the draft - warnings inform the reviewer, they
  never block.
- *Review.* The draft and its warnings are shown as plain text; **Review and push…** asks again with the warnings in the
  confirmation. The draft belongs to its author and target, can be used once and expires in ten minutes. The push only
  starts if the device and the project are still the ones the draft was made for.
- *Admin switch and audit.* The feature is off until an administrator enables it (below) and is checked again right
  before the push. Every push appears in History / `GET /config-push/audit` with the note `AI snippet`.

Devices stay in the list; the list follows the canvas, a node added while the panel is open appears without closing it.
`GET /config-snippets/ai/devices` carries the same list. **Review and push…** runs the normal Config Push job.

An administrator enables the feature in **Admin Panel → AI configuration**. It defaults to off.
The Operator stores the switch in `ai_config.json` and checks it again before pushing.
Set `TOPOLOGYOPERATOR_AI_CONFIG_FILE` to an absolute writable path for a service installation.
Both services need the same random `XEONIS_AI_SNIPPETS_TOKEN` (at least 32 printable ASCII
characters without spaces). Set `TOPOLOGYOPERATOR_AI_SNIPPET_GENERATOR_URL` in the Operator service
environment to pin the destination for the token, independent of host profiles. Use an internal
network or HTTPS. Update the Generator before enabling the switch. When the Operator's
variables are stored in its own `.env` file, start Uvicorn in the installation directory
with `--env-file .env`, or load the file from the service manager.

Set `XEONIS_CLASSROOM_MODE=1` in **both services** for a classroom installation to turn off the general
AI Health Check suggestions. The AI configuration switch applies to the whole Operator instance.
Before offering the shared lab to pupils, protect the Operator behind school authentication and enforce
role and class permissions for configuration writes, project access and pushes at the API. Give the
Generator an internal address and keep direct service access restricted to the Operator and administrators.

A push runs as a **background job** (`POST /config-push/jobs`, then `GET /config-push/jobs/{id}`): the tab shows a progress
bar per device and the per-device results at the end; only one push runs at a time. (`POST /config-push` still answers in
one request, for short lists.) A very long result is shortened to the failed commands plus the last 50 (`truncated`).

**History** shows the last 50 config pushes on this instance, newest first, including automatic pushes after deploy and
resume. It shows the outcome and per-device command counts without storing the commands, their output, or login details.
`GET /config-push/audit?limit=10` returns the latest ten runs. History persists in the separate `push_audit.jsonl` file
(`TOPOLOGYOPERATOR_PUSH_AUDIT_FILE`); the oldest entries are dropped once the cap is reached.
`GET /config-push/audit/download` is the same history as CSV (UTC times, formula-looking cells defused; the **Export CSV** link next
to History in the Push tab) - the same columns as the table, still without commands, output or logins.

**The push solves what it can by itself.** A device that is still booting (nothing reachable yet, no command run) is retried
every 15 s for up to **15 minutes** - for pushes started by hand too (`"wait_seconds": 0` in the request: try once; up to 3600);
the job's status lists the devices it is waiting for (`waiting_for`; the tab shows "Waiting for: ..." under the progress). A Windows VM that went to sleep is woken with a key
press, a VM that ESXi suspended is resumed, and a device that raises something unforeseen ends only its own entry - the others
still run. When it still cannot get in it says why instead of dumping a fault: no VMware Tools / stuck before the OS starts
(look at the VM's screen), or a GNS3 VM whose CPU is at 95 % or higher (too few vCPUs - its router/switch images never finish booting).

The wait budget (`wait_seconds`) counts **per group**: the push runs in groups (routers, switches and firewalls first, the VMs
afterwards), and every group gets the full budget for its own devices that are still booting - a group that waited 14 minutes
no longer leaves the next one a single minute.

**Longer commands.** A device entry takes an optional `"command_timeout"` (whole seconds, 1 to 3600): how long one guest call
may run before the push gives up on it. Without it a call has 60 s as before; a package installation or a Windows feature
install needs more. It applies to every guest-operations call of that device; a batch (below) gets the value times the number
of its commands. Over 3600 or below 1 the request is refused with the field named.

**How a device is reached**
- GNS3 consoles (routers, VPCS): Telnet through Netmiko. No login is attempted - a console that asks for one fails.
- ESXi VMs with VMware Tools: guest operations, which log in by themselves with the account from the template catalog
  (the `root` entry, else the first). Guest operations only report an exit code, so each command's output is redirected
  into a temporary file in the guest, fetched through ESXi and deleted - the result shows the real output (failed commands
  expanded). Commands reach bash single-quoted, so quotes, `$variables` and pipes arrive unchanged. About one second per
  command. A **Windows VM that went to sleep** (powered on, but VMware Tools gone - Windows does that when idle) is woken by
  a key press on its virtual keyboard before the push, up to 20 s of waiting; a VM suspended by ESXi itself is not resumed.
- ESXi VMs **without** VMware Tools (MikroTik, pfSense, OPNsense, anything): the **serial console** (below). About 70 ms
  per command.

**Serial console agent.** `app/serial_agent.py` is a small expect engine that logs in on the VM's serial console and types
the commands like an operator: it wakes the console, answers the login / password / console-menu screens, and then runs
each command, recognising where its output ends - on shells by an end marker carrying the real exit status, on
RouterOS by the returning prompt plus the CLI's error texts. Profiles: `linux` (any shell), `routeros` (MikroTik; logs in as
`user+ct200w`), `bsd_menu` (pfSense/OPNsense: opens a shell through menu entry 8); the default is chosen by image name.
Windows is not supported. A device stops at its first failing command, the others continue.
- **Enable it per VM**: **automatic** during a config push when it is needed - for a device with `via: serial`, and for `auto` on a
  MikroTik/pfSense/OPNsense VM (appliances never run VMware Tools, serial is their only way in). A Linux/Windows VM whose Tools merely
  are not up yet is never power-cycled; use `via: serial` on it on purpose. Or by hand: click the VM, then **Enable serial console** (or `POST /nodes/{name}/serial/enable`,
  `GET /nodes/{name}/serial` for the state). That adds a network serial port (`tcp://:2000-2010` on the ESXi host, the
  firewall ruleset `remoteSerialPort` is switched on) and **powers the VM off and on again** - ESXi only allows the change
  while it is off. For a Linux guest with VMware Tools the app also starts `serial-getty@ttyS0` so there is a login prompt;
  appliances have to bring their own serial console: MikroTik has it out of the box (verified live); a stock OPNsense
  image stayed completely silent on its serial line - pfSense/OPNsense need the serial console switched on in their own
  settings first (the agent then reports "the serial console stayed completely silent"). The `bsd_menu` profile is covered by
  tests only (pfSense's OVA now imports, but it was not run through the agent yet).
- **Choosing the way in**: a device can be a plain command list (`"auto"`: guest operations while VMware Tools runs,
  otherwise the serial console if the VM has one) or an object
  `{"commands": [...], "via": "serial", "profile": "routeros", "username": "...", "password": "..."}` - `via` is `auto`,
  `guest_ops` or `serial`; the login defaults to the template catalog's account. (An explicit password in the object is
  stored in the project's `configs.json` on the server - prefer the catalog.)
- **Carrying on after an error**: by default a device stops at its first failing command. `"continue_on_error": true` in the
  object keeps running the remaining commands (useful for a ping without answer or a `grep` without hit); the device still
  counts as failed. A command that could not even be started, a lost connection and a failed `@reboot` always stop it.
- **The device's own shell**: `"native_shell": true` in the object enters Cisco IOS global configuration mode before the commands
  and leaves it afterwards, and runs Windows commands in PowerShell; every other device gets the commands verbatim (the AI
  drafts use this, see Generate with AI).

**Batch mode for guest operations (`config_push.batch_guest_ops`, off by default).** A guest-operations call costs a fixed
time whatever it runs (measured on the lab: about 5.3 s on Rocky 9.2, about 1.5 s on Windows 10): 20 commands one by one
took 106 s, the same 20 in one call 5 s. With `config_push.batch_guest_ops: true` in the host profile (`settings.example.yml`;
also the checkbox in the host configuration form) the push of an ESXi VM runs consecutive ordinary commands as ONE script in
one call (`app/guest_batch.py`), at most 25 commands / 12 000 characters of script per call. The result per command stays
the same: output and exit code, taken from marker lines with a random token that the script prints around each command and
that never reach the displayed output. Every command runs as its own `bash -c`, as before (no shared `cd`/variables). The
rules stay: without `continue_on_error` the script stops itself after the first failing command (the later ones do not
run), `@reboot` / `@wait-reboot` are steps of their own (a batch ends before one and starts anew after it), progress is
reported per command. The 20 000-character output limit of a guest call is shared by the commands of a batch (unused share
passes on to the next); a command with more output is cut with a visible `[output cut: ...]` note. If the call could not
start, or the script printed nothing at all, the commands run one by one as before; if it is unknown whether they ran (the
output could not be read, the call timed out, the script ended inside a command) the push reports an error and does **not**
run them again - commands are not idempotent. Windows VMs have a switch of their own, see below.

**Batch mode for Windows VMs (`config_push.batch_guest_ops_windows`, off by default, independent of the Linux switch).**
The same idea for a Windows guest (1.5 s per call): with `config_push.batch_guest_ops_windows: true` (profile, form
checkbox, `settings.example.yml`) consecutive ordinary commands of a Windows VM run as ONE PowerShell script in one call
(at most 25 commands / 8 000 characters of script per call; a longer command is a call of its own). `powershell.exe` is
started directly with `-EncodedCommand` (not through `cmd.exe`, whose command line stops at 8191 characters; the encoded
script may have 30 000 characters of the 32 767 Windows allows) and writes the same marker lines as the Linux script into a
file in the guest, which is fetched like any output and deleted. Every command runs on its own: with `"native_shell": true`
as PowerShell code in a script block of its own (variables do not leak into the next command), otherwise as `cmd.exe` code
through a temporary `.cmd` file run by `cmd.exe /d /c` (the same as one call per command, no quoting problem). Exit code per
command: for PowerShell `0` when its last statement succeeded (`$?`), otherwise the native exit code (`$LASTEXITCODE`) or 1;
for cmd the exit code of `cmd.exe`. Output is read in the console's OEM code page and written as UTF-8, so umlauts arrive
intact. Rules as in the Linux batch: stops itself after the first failing command unless `continue_on_error`, `@reboot` /
`@wait-reboot` are steps of their own, progress per command, a batch whose result is unknown is never run again, a script
that printed nothing is run one command at a time. **Not verified on a real Windows guest yet** (PowerShell is not installed
where the tests run): the tests check the script text, the planning, the parsing and the push around it with a fake guest.

**Error texts of console devices (`config_push.telnet_error_markers`, off by default).** A GNS3 console answers with text and
no exit code, so a push can only call a command failed by a text the device prints for a rejected command. Cisco IOS has four
such texts always (`% Invalid`, `% Incomplete`, `% Unrecognized`, `% Ambiguous`, unchanged). With
`config_push.telnet_error_markers: true` a command also fails (and, without `continue_on_error`, ends the device's list) when
its output contains, per image family (`app/telnet_markers.py`, the image name decides: "Cisco IOS" or "VPCS"), IOS:
`% Unknown command`; VPCS: `Bad command:` and `) not reachable` (a ping that got no ARP answer: `host (10.0.0.9) not
reachable`). The texts are narrow on purpose - a missed failure is possible, a false one should not be. The result says
`[marked as failed: the output contains '...']` after the output. `config_push.telnet_extra_error_markers` (a list in the
profile, one per line in the form; not case-sensitive, at most 50 of 200 characters) adds your own texts for every console
device; they need the switch too. The VPCS texts are from the VPCS source, not measured on a console here.

**Restarting a device in the middle of a push.** Two lines in a device's command list are not sent but steer the push:
`@reboot [seconds]` restarts the device, waits until it is back and then carries on with the next commands;
`@wait-reboot [seconds]` is for a command that restarts the device by itself (promoting a domain controller does) - it waits
until the device went down and is back. `seconds` is the longest wait (default 900). Typical use: `Rename-Computer ...`,
`@reboot`, then the commands that need the new name. How "back" is recognised: on a VM with VMware Tools when guest
operations work again (Linux and Windows, verified live), on the serial console when the login prompt reappears (MikroTik
verified live; Linux profile; not pfSense/OPNsense, whose profile has no restart command). GNS3 devices reject the lines
before connecting (save with `write memory`, restart the node from the GUI). A device that does not go down, or is not back
in time, fails at that line and the rest of its list is not run. Any other line - also one that merely starts with `@`, like
`@echo off` - is an ordinary command.

Automatic pushes (after a deploy, and after a resume - as a job you can follow in the tab) wait for devices that are still
booting (`not_ready`: unreachable, nothing ran) and retry them every 15 s for up to 15 minutes; a device where a command
already ran is never repeated. Nothing in the app logs commands, output or passwords.

## One structural change at a time

Adding/removing a node or link edits the topology file and then deploys the whole graph; hold/resume and a
project import also rewrite the lab. They now queue behind one lock (`app/live_lock.py`; the log says "waiting
for another change to the lab to finish") instead of overlapping - three quick "Add node" clicks used to start
three deploys at once, one of which left a VM half imported. Start/stop, reads and the design canvas are not
affected.

Node names are unique (case-insensitive) even across requests still in flight: the server reserves a name
the moment an "Add node" request arrives - before it may have to wait for the lock - and refuses a second one
("just being deployed"); the GUI does the same check and never suggests a name that is being added. A failed
live add also puts the topology file back exactly as it was (TopologyBackend already writes the file only after a
successful deploy, so this is a safety net against a partly written file, not a fix for a known failure); what a failed
deploy half created on ESXi/GNS3 shows up under File > Find Orphans.

**A live "Add node" is a background job.** It deploys the whole project again and can take many minutes (it ran past the
gateway's 300 second read timeout on the testbox on 2026-11-30, and the page showed a parse error instead of the reason). The
page therefore sends `POST /nodes` with `"background": true` (and the position `x`, `y`): the server checks and reserves the
name (a bad or taken name is still an immediate 400), starts the deploy on its own thread (`app/edit_jobs.py`) and answers `202
{"job_id"}` at once. The page polls `GET /node-jobs/{id}` (status `running`/`done`/`error`, the elapsed time shown in the status
bar, the reason on an error, the Builder's `warnings` when done; while running `phase` is `queued` when the add waits behind another change to the lab and `deploying` once it holds the lock); the job saves the node's position itself when it is done.
Leaving the canvas stops nothing: a page that opens later asks `GET /node-jobs/unseen` and follows every job that is still
running (several adds can run at once, one waiting behind the other; the status bar names all of them) and shows every one that
finished unseen (a failure is not lost), then `POST /node-jobs/{id}/acknowledge`. (`GET /node-jobs/current` gives only the newest.) Jobs live in
memory: after a restart of the backend a job is gone and the page says to reload and look. Without `"background"` the request
waits for the deploy and answers as before (scripts); a gateway answers a read timeout with 504, not 502.
The same job (and the same routes, status bar and resume logic) also carries adding and removing an ESXi VM's network interface, see "Interfaces without a link".

## Interfaces without a link

An ESXi VM can get a network adapter before anything is linked to it, and lose one again. Click the VM: its popup has **Add
interface…** and **Remove interface…** (only for ESXi VMs in the live lab - a GNS3 device has no such entry at all, its ports come
from the template; the design canvas has none either). *Add* asks for the name and proposes the next free `eth<N>` (VMware
allows ten adapters per VM, the dialog and the server both count them); *Remove* lists only the interfaces that no link uses.
Both run as the same kind of background job as "Add node" (`kind` `add_interface` / `remove_interface`, `label`
`<node>:<interface>`, plus `node` and `interface` in the job; the status bar, `GET /node-jobs/...`, the unseen/acknowledge
routes and the "waiting for another change to the lab" phase work for all three kinds).

- `POST /nodes/{name}/interfaces` with `{"name": "eth1", "background": true}` answers `202 {"job_id"}` at once; without
  `background` it waits and answers `{"status": "ok", "warnings"?}`. `DELETE /nodes/{name}/interfaces/{interface}?background=true`
  does the same for a removal. Like `POST /nodes`, a read-only account gets 403 (the method-based guard); everyone else may use it.
- Refused at once, without a deploy (400): not an ESXi VM, an invalid or taken name (two names collide when they map to the same
  port group `<node>_<interface>`: `gi0/1` and `gi0-1` are one, case is ignored too), the ten adapters used up (adapters still being
  added count), an interface being added or removed right now; for a removal also an interface that does not exist, that a link still
  uses ("delete the link first") or that is the VM's only one (a VM keeps at least one adapter - the page never offers it). An
  unknown node is 404, an unavailable topology 503, a failed deploy 502 (as a job: `error_status`). The same checks run again once
  the job holds the live lock, because another change may have run while it waited.
- The **name rule** is the Builder's `check_interface_name`, mirrored in `app/node_names.py` `validate_interface` and in the page
  (`interfaceNameProblem`): free text - not empty, no leading or trailing whitespace, printable characters only, at most 32
  characters. A name containing `/` is fine (the removal route takes it as a path). The dialog proposes the next free `eth<N>`
  counted from the interfaces the graph shows: a VM without any link has an implicit `eth0` that is not in the file, so the
  proposal is `eth1`, and the Builder then writes `eth0` into `extra_interfaces` together with the new name.
- The Builder does the work (`TopologyBackend.add_interface` / `remove_interface`: deploy incrementally first - the adapter is
  hot-added, also to a running VM - then write the file) and keeps the interface in the optional top-level key `extra_interfaces:
  {NodeName: [ifname, ...]}` of the topology file. A file without the key loads exactly as before. `app/topology.py` hands the key to
  `Graph(nodes, edges, extra_interfaces=...)`, so `GET /topology` and `nodesData[name].interfaces` list such an interface with
  `null` as its neighbour; the Link dialog treats it as **free** (not "in use"). The key survives project export/import (`.topoproj`
  carries the file as written), the library, and the design canvas (`from_topology_yaml`/`to_topology_yaml_dict`, and a staged copy
  of the live topology).
- After a successful add to a **running** VM the page says that the guest has to detect the new card: Windows and most Linux
  systems do it on their own, otherwise `echo 1 > /sys/bus/pci/rescan` as root in the guest; the card gets no IP address. A stopped VM
  gets no hint.

## Deploy guard: a change never imports another host's VMs by surprise

Two host profiles can select the same library project, so its topology file is shared state (see "Selecting a project
independently"). On 2026-12-06 one node added on host B made the Builder deploy the whole file to host B and import seven VMs that
only existed on host A, before it was aborted. Every live change that ends in an *incremental deploy of the whole graph* is now
checked first (`app/deploy_guard.py`): **add node, add interface, remove interface, add link**, and the **apply of staged
changes** when it contains a new node or link (removing a node or link only deletes, it deploys nothing, so it is not guarded;
a project import or library deploy is a deliberate deploy of everything and has its own preview).

- The guard reads the topology file fresh (not the graph this process loaded earlier - the other host may have added to the
  file since) and the host's VM list in one read (`vm_table()`), and names every **ESXi VM of the file the host has no VM for**.
  A VM counts as present when a VM with its name or an auto-renamed duplicate exists (`PC4 (11)`, `PC4_1`, `PC4 2`) - the
  Builder's own rule for skipping an import. GNS3-native nodes are not counted (they are created in GNS3, not imported).
- The node the action itself adds is no surprise. If anything else would be imported the request is refused with **409**
  `{"needs_confirmation": true, "would_import": ["PC1", ...], "message": "...", "shared_with"?: [...]}` and nothing is touched.
  `"confirm_full_deploy": true` in the JSON body (`?confirm_full_deploy=true` for `DELETE .../interfaces/...`, and in the body of
  `POST /live/stage/apply`) goes through. The guard is always on; the flag is the way through. For a background add or interface
  change the 409 comes on the request, before any job exists; an invalid name or an unsuitable node still gets its own 400/404.
- The page asks the question itself: a dialog "This also imports N VMs on this host: ..." with **Proceed** / **Cancel**; Proceed
  repeats the call with the flag, Cancel changes nothing. (A staged apply keeps its review: after the 409 the same reviewed diff
  can be applied again with the flag.)
- `GET /deploy-check?adds=<node name>` is the read-only version of the same check: `{"checked", "needs_confirmation",
  "would_import", "missing"}` plus `message`/`shared_with` when there is something to confirm, or `reason` when `checked` is false.
- **When the host's state cannot be read** (ESXi down, login refused, topology file unreadable) the guard lets the change through,
  logs a warning ("could not tell which VMs this host lacks") and `deploy-check` says `"checked": false` with the reason: the
  deploy that follows needs the same host and file and fails by itself before importing anything, and a refusal that names no VM
  would only lock the canvas while ESXi is unreachable, with nothing for the user to confirm. It fails closed only where it
  knows - the host answered and VMs are missing.

## VM snapshots

An ESXi VM can be snapshotted from the app (a GNS3 node - VPCS, IOSv, ... - cannot: the answer is 400 "only ESXi virtual
machines can be snapshotted"). Click the VM: **Snapshots...** in its popup (only for ESXi VMs of the live lab) opens a dialog with
the snapshot tree (indented, age, *current* marked, memory/quiesce/expiry noted), **Revert** and **Delete** per entry and the create
form: name (required), description, **With memory** (the VM is paused for a moment while ESXi writes its memory, the snapshot is
bigger), **Quiesce** (VMware Tools flush the guest's file systems first - they must be running, otherwise it is refused with a
sentence instead of letting ESXi fail; not combinable with memory) and **Keep for N days** (empty = keep). The default is a
crash-consistent snapshot: no memory, no quiesce. **Nodes > Snapshot all VMs...** opens the same form for every ESXi VM of the
topology. (`app/vm_snapshots.py`, `app/vm_snapshot_jobs.py`, `app/routes/vm_snapshots.py`, `app/static/vm-snapshots.js`;
unrelated to the design checkpoints of `app/project_snapshots.py`.)

- **Questions are asked inside the dialog** (a real `<dialog>` covers the app's own confirm overlay). Revert: everything since the
  snapshot is lost; with memory the VM ends up running, without it powered off. Delete: nothing of the current state is lost (the
  changes are merged into the disk); a snapshot with children asks whether to keep or remove them too.
- **After a revert** the VM's network adapters are compared with the topology's interfaces (port group `<node>_<interface>` or the
  interface's VLAN name, `app/guest_nics.py port_group_of`): a revert also restores the adapters it had back then, so an interface
  added or removed since makes the file and the VM disagree. The result then carries `warnings` and `verify_suggested`, and the
  dialog offers **Run health check** (the existing Health Check). The result also names the VM's real power state.
- **Warnings** on the list: three or more snapshots, or one older than seven days (delta disks slow the VM and fill the datastore).
- **Jobs.** Create, revert, delete and the group snapshot run as background jobs: `202 {"job_id"}`, then `GET /snapshot-jobs/{id}`
  (`status` running/done/error, `percent` from the vSphere task, `phase` queued/working, `result`, `warnings`, `error` +
  `error_status`); `GET /snapshot-jobs/current` is the running one. A group job reports one result per VM (`ok`/`error`), goes on
  after a failing VM, and is an error only when no VM could be done. A vSphere task is waited for at most 30 minutes (then the
  message says the task may still run on the host); faults are turned into sentences without stack traces or datastore paths.
- **Refused with 409** while: another snapshot job runs (one at a time - the job holds the lab lock `app/live_lock.py`, so a deploy,
  a new node or a hold/resume cannot rename or re-wire a VM in the middle of its revert, and a snapshot cannot start in the middle
  of one), another change to the lab holds that lock, the project is on hold (`app/holds.py`), a config push job pushes into that VM
  (or a connectivity test runs), or the VM is claimed by the expiry sweep. 400: GNS3 node, bad name, memory + quiesce, quiesce
  without running Tools, keep days outside 1-365. 404: no such node, VM missing on the host, no such snapshot.
- **Who.** Same rules as stop/reload: logged in; a `readonly` account may read the list but every POST/DELETE answers 403. The
  gateway has no snapshot routes of its own; the proxy forwards them to the backend like every other path (its 300 s read timeout is
  why the actions are jobs).
- **Audit log** (`app/audit_log.py`; events `vm_snapshot_created`, `vm_snapshot_reverted`, `vm_snapshot_deleted`,
  `vm_snapshot_group_finished`, `vm_snapshot_expired_removed`, `vm_snapshot_failed`; user, VM, snapshot name). Written by the
  backend process into its `TOPOLOGYOPERATOR_AUDIT_LOG_FILE`: in a gateway install the admin panel shows them only when the backend
  writes to the same file as the gateway.
- **Default keep time.** The "Keep for" field of both snapshot dialogs starts with `snapshots.default_keep_days` of the host profile
  (default **30**; 1-365; `0` = no default, the field starts empty and a snapshot is kept until deleted;
  a number field in the host configuration form, `settings.example.yml`). The user can change or clear the field per snapshot.
  `GET /snapshots/settings` returns `{default_keep_days, auto_expire}` for the dialogs. The days only mark the snapshot (see
  Expiry): nothing is removed unless `auto_expire` is on, and the dialog says so under the field.
- **Expiry.** "Keep for N days" stores `[ginnungagap-expires=2026-12-20T10:00:00Z]` (UTC) as the LAST line of the snapshot's
  description (the list shows it as "expires", not as text; a marker-looking line typed by a user is dropped). With
  `snapshots.auto_expire: true` in the host profile (`settings.example.yml`, a checkbox of the host configuration form; default
  **off**) a background thread (`app/snapshot_expiry.py`, started with the app, first pass after 2 minutes, then every 15 minutes,
  skipped while the lab lock is taken, an exception ends only that pass) removes the snapshots of the topology's ESXi VMs that carry
  the marker as their last line with a valid date that has passed. A snapshot without the marker, made elsewhere, with an unreadable
  date or the marker anywhere but last is **never** touched. Each removal is one audit entry (user `system`); children of a removed
  snapshot stay. VMs that are not part of the loaded topology are not swept.

## Staging several live edits

Every add/remove above deploys immediately, one call at a time. The **Stage Changes** button (top bar, live mode
only) opens a draft copy of the live topology instead: add/remove nodes and links there first, see a plain-text
diff against what is actually live, then **Review & Apply** once to run every change back-to-back. (The dialog's two
lists shrink to about two rows on a low window and the dialog scrolls when even that does not fit, so its buttons are
always reachable - before 2026-12-02 they could end up cut off below the dialog.) It does not
reduce the number of underlying deploys (there is no multi-node batch API) or make them non-disruptive - it
removes the friction of confirming and watching each one separately. Applying stops at the first failing step;
everything before it has already happened live and stays applied, and staging stays open so the rest can be
reviewed again or discarded. Each apply requires the `review_id` from the most recent preview. If the draft
changed after review, open the preview again. If the live topology or selected project changed since staging
started, discard the stale draft and start a new one (`POST /live/stage`, `GET /live/stage/diff`, `POST /live/stage/apply`, see
`app/staging.py`/`app/batch_apply.py`). Deliberately narrow: only nodes and links, no drawings/notes/labels/undo -
those belong to the separate, much older design sketch (`app/design.py`).

## Deleting and holding projects

**Delete**: select a project in the project library dialog and choose **Delete project...**. Only the
library entry (topology and design) goes; whatever is deployed in GNS3/ESXi stays. The server refuses while
a host has the project selected or while it is on hold, and names the hosts.

**Hold** (File > Hold Project...) parks the live project of the active host instead of deleting it: its ESXi
VMs are powered off, its GNS3 project is closed (GNS3 stops every node when closing) and everything is kept.
A later deployment - even a full one - leaves the parked VMs alone: they are renamed `<name> [hold <id8>]`
and their annotation gets the prefix `topologyoperator-hold:<project id>`, which Mjonyr's cleanup
(it only touches annotations starting with `topologybuilder-image:`, and finds VMs by node name) never
matches. The record of what is parked lives in `holds.json` (gitignored; `TOPOLOGYOPERATOR_HOLDS_FILE`).
While a project is on hold the banner shows **Resume project** (and no Deploy button), the library marks it
"on hold", and deploying it is refused - **Resume** it instead: the app renames the VMs back, opens the GNS3
project and runs the same fix pass as the health check (starts nodes and VMs, recreates missing port
groups). To resume from the library/deploy dialog the project must be the host's selected one - the dialog
selects it and restarts the app for you. Limits: run one project at a time (two projects can use the same VLAN
ids on the shared trunk); a full deployment of another project resets the vSwitch, so a parked project's port
groups are recreated on resume; two projects may not share a GNS3 project name while one is on hold.
Endpoints: `POST /project/hold`, `POST /projects/{id}/resume`, `DELETE /projects/{id}`; `GET /health` reports
`held_project`, `GET /projects` flags `held`.

## Internet uplink

Add GNS3's built-in **NAT** node (palette entry "NAT (Internet uplink)", cloud icon, auto-named
`Internet`) and link it to a router or switch. It has one port (`nat0`, chosen automatically) and
gives everything behind it DHCP, DNS and NAT out through the GNS3 VM's own network - verified live:
a VPCS behind it got `192.168.42.x`, resolved names and pinged 8.8.8.8. Requirements: the GNS3 VM
itself must reach the internet, and an ESXi VM only gets it when it is linked (through GNS3 switches)
to the NAT node and runs a DHCP client. One uplink per topology is the sensible limit (all NAT nodes
share the same network); to the topology file it is a normal node (`image: NAT`, `role: FW` -
Mjonyr only knows five roles), deployed through its built-in-node path. The LLM generator
knows it too: ask for "internet access".

## Selecting a project independently

A host profile does not need a topology file. Use **Project** on its tile to
choose a named project from the library and optionally override its GNS3 project
name. The home screen's **Project library…** button creates empty projects or
uploads topology YAML (up to 2 MB), and downloads their YAML again. Uploaded
files are validated with Mjonyr's structural checks without contacting
host template services; template availability is checked at activation.

The application stores each project in `projects/<internal-id>/`, with its display
name in `project.json` and topology in `topology.yaml`. Override this directory
with `TOPOLOGYOPERATOR_PROJECTS_DIR`; include it and the selection store in backups.
Names never become filesystem paths. Duplicate names are allowed as distinct projects.
The project controls live in the separate `app/static/projects.js` feature file.

Open a library project in the design canvas to edit its topology, drawings, and
node positions. **Save Project** writes those parts back to that project only;
each library project therefore retains its own canvas layout. **Snapshots…** (File
menu, once a project is bound) checkpoints the current sketch under that project
without replacing it - unlike Save Project, nothing is overwritten, so earlier
points stay reachable; Restore replaces the current sketch with a snapshot's
(Undo brings the previous state back), Delete removes one for good. Capped at
50 per project, oldest dropped first (`app/project_snapshots.py`). **Clear Topology…** (File menu, design
mode only) empties the sketch after a confirmation; Edit > Undo brings it back. **Deploy to Host…**
shows the target ESXi address, GNS3 VM, node/link totals, role totals, and whether
the host uses incremental or full deployment. The preview is read-only. For a full
deployment, the preview closes before the final confirmation appears. Cancel
returns to the preview with the selected host and project. Starting
deployment selects the project for that host; if the host or project is not active,
the app restarts once and resumes the confirmed deployment afterward.

Choose **No project selected** to clear the selection. Save the selection, then
use **Apply / restart** (or activate that host later). Selecting a project
does not deploy it; importing a `.topoproj` remains an explicit deployment.

Selections live in `project_selections.json`, keyed by host profile filename, and
survive restarts. Override the store path with `TOPOLOGYOPERATOR_PROJECT_SELECTIONS`.
The same topology can be selected for different hosts. Host YAML downloads contain
no topology path. Mjonyr's global settings
are populated from the selection only at startup, so project changes use the
same restart flow as host changes. Import and live edits require a selected project.

**A project selected for several hosts is shared.** The selection store maps host -> project, the topology file belongs to the
project: two hosts with the same project edit and deploy the same file. `PUT /settings-profiles/{filename}/project` and `GET`
therefore answer `shared_with: [profile filenames]` - the *other* hosts that have the same project (empty when none), and
`GET /health` carries the same list for the active host, `POST /design/project/{id}/open` too (opening a project selects it for the
host). The project dialog shows "This project is also selected for host(s) X, Y. They share one topology file: a change made here
changes it for them too, and deploying it here imports every VM of it that this host does not have." under its status line (for the
saved project only; it disappears while the picker shows another one), and while a shared project is loaded a small badge
"Shared project: also selected for ..." sits in the top bar and the full sentence in the Info menu (no hover effects). Live
changes are additionally protected by the deploy guard, see "Deploy guard".

## Endpoints

- `GET/POST /login`, `POST /logout`, `GET /me` - session login/logout and the
  signed-in username/role; see Accounts above. Everything else requires a
  session.
- `GET/POST /admin/users`, `PUT /admin/users/{username}/role`, `PUT
  /admin/users/{username}/password`, `PUT /admin/users/{username}/allowed-hosts`,
  `DELETE /admin/users/{username}`, `POST /admin/users/bulk` - admin-only user
  management. `allowed_hosts` (default `"ALL"`) restricts which
  settings-profile filenames a non-admin user may see/activate - admins are
  always unrestricted. Bulk-create takes `{"lines": "user;pass\n...", "role":
  ..., "allowed_hosts": ...}` (one account per line, split on the first `;`
  only so a password may itself contain `;` or any other character;
  best-effort - one bad line doesn't stop the rest).
- `GET/PUT /admin/ai-config` - admin-only AI configuration switch.
- `GET /admin/updates`, `POST /admin/updates/check`, `POST /admin/updates/apply` - admin-only update section of the appliance
  (see Updates above): the state, a request to look for a release, a request to install exactly the confirmed one.
- `GET /admin/audit-log` (filters `event`, `username`, `search`, `limit`), `GET /admin/audit-log/events`, `GET /admin/audit-log/download` (CSV) - admin-only named security/admin events (see Accounts above).
- `POST /admin/logs/summarize` - admin-only AI summary of the last 2,000 log
  lines (see Accounts above); `GET /logs/download` remains open to every
  signed-in user, unchanged.
- `GET /projects`, `POST /projects` (name plus optional topology_yaml),
  `DELETE /projects/{id}`, `GET /projects/{id}/download`: managed project
  library, with no deployment.
- `POST /project/hold` (parks the active host's live project), `POST
  /projects/{id}/resume`; `GET/PUT /projects/{id}/configs` and `GET/PUT
  /project/configs`: per-device saved commands, for a library project and
  the active host's live one respectively.
- `POST /design/project/{id}/open`, `PUT /design/project/{id}`: open and save a
  library project in the offline design canvas.
- `GET /projects/{id}/deploy-preview/{host}`, `POST /projects/{id}/deploy/{host}`:
  inspect and start a library deployment. The start endpoint requires that host
  and project to be active after any required restart.
- `GET/PUT /settings-profiles/{filename}/project`: independent host selection;
  PUT accepts a managed library `project_id` only. Both answer `shared_with` (the other hosts with the same project).
- `GET /deploy-check?adds=<node>`: read-only deploy guard check (which ESXi VMs this host lacks); the live add/link/interface
  routes and `POST /live/stage/apply` answer 409 `{"needs_confirmation": true, "would_import": [...]}` unless
  `confirm_full_deploy` is true, see "Deploy guard".
- `GET/PUT /settings-profiles/{filename}/connections`, `POST /host-config/create`:
  host settings; the optional `secrets` body field (`esxi_password`,
  `gns3_password`) is write-only - GET returns `passwords_set` (booleans) only.
- `GET /host-config/schema` (the form's field groups), `POST /host-config/preview`
  (renders the YAML without saving), `POST /host-config/test` and `POST
  /settings-profiles/{filename}/connections/test` (the same connection checks,
  for a not-yet-created host and an existing one respectively).
- Browsers navigating to an unknown address, a wrong method or a failing page get
  a readable 404/405/5xx page (`app/error_pages.py`); requests that don't ask for
  HTML (fetch, curl) keep getting the JSON `{"detail": ...}` body. There is no
  separate 403 page - nothing here is access-controlled.
- Design canvas editing: `GET /design/history`, `POST /design/undo|redo`,
  `POST /design/layout/batch` (group move), `POST /design/delete` (selection),
  `POST /design/paste`; live: `POST /layout/batch`, `PUT /links/{a}/{b}/options`
  (delay/jitter/loss/corruption/suspend; `GET /links` reports them back).
- `GET /design/templates`, `GET/POST /design/labels`, `GET /design/notes`,
  `PUT /design/notes/{name}`, `GET /design/nodes/{name}/credentials` - design
  mode's own copies of the equivalent live endpoints below.
- `GET /nodes/{name}/ports`, `GET/POST /labels`, `GET /notes`, `PUT
  /notes/{name}`, `GET /nodes/{name}/credentials`.
- `POST /design/project` `{name}`: saves the current design as a new library project (the deploy
  dialog names and saves it itself, then deploys it).
- `GET /design/project/{id}/snapshots`, `POST .../snapshots` `{name}`, `POST
  .../snapshots/{snapshot_id}/restore`, `DELETE .../snapshots/{snapshot_id}` - named
  checkpoints under a library project, see above.
- `DELETE /logs`: permanently clears the log (both rotation files); the first
  new line records that it happened.
- `GET /ova-templates`: safe OVA resource metadata proxied from the sister API;
  filenames, source directories, credentials, and server paths are omitted.

- `GET /health` (includes `warning` and returns `esxi_ip: null` until a host
  profile is active), `POST /reload` (same response shape, after retrying startup),
  `GET /topology` (static graph, 503 while `app.state.graph` is down),
  `GET /nodes` (graph merged with live GNS3/ESXi state), `GET/POST
  /layout`.
- `POST /nodes/{name}/interfaces`, `DELETE /nodes/{name}/interfaces/{interface}` - an ESXi VM's adapter without a link, see
  "Interfaces without a link" above.
- `GET /templates`, `POST /nodes`, `DELETE /nodes/{name}`, `POST
  /links`, `DELETE /links/{node1}/{node2}[?if1=..&if2=..]` - live add/remove.
- `POST /nodes/{name}/start`, `.../stop`, `.../reload` - node lifecycle.
- `GET /nodes/{name}/snapshots`, `POST /nodes/{name}/snapshots`, `POST /nodes/{name}/snapshots/{id}/revert`, `DELETE /nodes/{name}/snapshots/{id}?remove_children=`,
  `POST /snapshots/group`, `GET /snapshot-jobs/current`, `GET /snapshot-jobs/{job_id}` - VM snapshots of ESXi VMs, see "VM snapshots" above.
- `GET /nodes/{name}/serial`, `POST /nodes/{name}/serial/enable` - the ESXi
  VM serial port setup "Serial console agent" above needs; `WS
  /ws/serial/{name}` is the terminal connection itself, once enabled.
- `GET/POST /live/stage` (open/check a staging session), `POST /live/stage/discard`,
  `GET /live/stage/topology`, `POST /live/stage/nodes`, `DELETE /live/stage/nodes/{name}`,
  `POST /live/stage/links`, `DELETE /live/stage/links/{node1}/{node2}`, `GET /live/stage/diff`,
  `POST /live/stage/apply` `{"confirm": true}` - stage several live edits, see above.
- `GET /links` (every live link + capturing state), `POST
  /links/{node1}/{node2}/capture/start`, `.../capture/stop`, `GET
  .../capture/stream` (proxies GNS3's own live pcap stream) - see
  Architecture above.
- `POST /config-push` (one request, for short lists), `POST /config-push/jobs` (background job; body `devices` plus optional
  `wait_seconds`: how long devices that are still booting are retried - default 900, `0` = try once, max 3600) and
  `GET /config-push/jobs/{id}` (`status`, per-device progress, `waiting_for` = names of the devices the push is waiting for,
  `results` once done), `GET/POST /drawings`. A push configures **routers, switches and firewalls first** (GNS3 nodes and
  serial-console appliances such as MikroTik) and waits for them; the VMs (guest operations) follow only afterwards, because
  their commands and checks (e.g. a ping to the internet) need a network that carries traffic. Results keep the order asked for.
- `GET /logs?lines=N` (the in-project panel), `GET /logs/entries?lines=N&level=L&search=S` (entries with
  tracebacks kept together, plus how full the log is), `GET /logs/download` (the whole retained log as text),
  `GET /templates/health`, `POST /templates/refresh` - see Architecture above.
- `GET /config-snippets`, `GET/PUT/DELETE /config-snippets/{name}` - the saved-command
  snippet library (see Device configs above). `GET /config-snippets/ai/status`,
  `GET /config-snippets/ai/targets`, `POST /config-snippets/ai/generate`, `POST
  /config-snippets/ai/push` - the AI config-draft flow, admin-gated by `GET/PUT
  /admin/ai-config` above. `GET /config-push/audit?limit=N` - the last pushes'
  outcomes (see Device configs above).
- `GET /export/gns3project` streams the selected live GNS3 project's native archive.
- `GET /project/export`, `POST /project/import/preview` (dry-run: what a
  `.topoproj` import would remove), `POST /project/import` (kicks off a
  background job, returns `{job_id, total}`), `GET /project/import/{job_id}`
  (progress + final result), `POST /project/reload-gns3` (closes and
  reopens the live GNS3 project, restarting whichever nodes were
  running - refreshes GNS3's own state without redeploying anything).
- `GET/POST /settings-profiles`, `DELETE /settings-profiles/{filename}`,
  `POST /settings-profiles/{filename}/activate` (see Architecture above).
- `GET /design/topology`, `POST /design/nodes`, `DELETE
  /design/nodes/{name}`, `POST /design/links`, `DELETE
  /design/links/{node1}/{node2}`, `GET/POST /design/layout`, `GET/POST
  /design/drawings`, `POST /design/reset`, `GET /design/export`, `POST
  /design/generate`, `POST /design/generate/attachments`, `GET
  /design/generate/{job_id}` - design mode, all mirroring the equivalent
  live endpoint above (see Architecture above).
- `GET /design/project` (the design canvas's own project-library list, as
  opposed to `POST /design/project/{id}/open` above which opens one of them).
- `POST /ai/suggest-fix` (body: `device`, `check`, optional `goal`; returns `job_id`),
  `GET /ai/suggest-fix/{job_id}` (status, attempts and the draft or error). The generator request uses
  `device_role`, `device_image`, `context` and `goal`; the reply uses `valid`, `commands`, `explanation` and `warnings`.
- `POST /maintenance/verify` (`{"fix": bool}`; returns the repairs applied
  and every check's result), `GET /maintenance/orphans`, `POST
  /maintenance/orphans/delete` (`{"orphans": [{"type": "gns3_node" |
  "esxi_vm" | "esxi_port_group", "name": ...}]}`, permanent) - see Architecture above.
- `POST /maintenance/connectivity-test`, `GET
  /maintenance/connectivity-test/{job_id}` (see Architecture above).
- `POST /gns3-vm/deploy`, `GET /gns3-vm/deploy/{job_id}`, `POST /gns3-vm/start`
  (the warning banner's Start/Restart GNS3 VM button) - see GNS3 VM Deploy above.
- `WS /ws/console/{node}`, `WS /ws/vm-screen/{node}`, `WS /ws/serial/{node}`.
- `GET /license` - the repo's LICENSE file as plain text, for the landing page's
  own "View License" link.

The frontend at `/` covers all of these.

## Application version

The version (`MAJOR.MINOR.PATCH`, currently `1.1.0`) lives in exactly one place: the single line `__version__ = "1.1.0"` in
`app/version.py`. It is a plain file under `app/` on purpose: a deploy by raw file copy (as on a plain lab test machine) carries it along,
whereas git and the installed package metadata can be missing or stale there. `pyproject.toml` reads the same value
(`dynamic = ["version"]`), so a built package cannot disagree; a test fails if the two ever drift. To bump it, edit that one line.

It is reported as `version` by `GET /health` (backend) and `GET /gateway/health` (gateway), shown as `v1.1.0` in the
landing page footer next to "View License" / "View Logs", and in the footer of the gateway's choose-a-server page. It is
plain text - no hover effect or tooltip. The header of the Admin Panel names the component next to it ("Igdrasyl v1.2.1"); the
landing page and the "Connection lost" card carry no code names.

## Testing

```bash
pip install -e ".[test]"
pytest
```

2135 tests, all offline (mocked ESXi/pyvmomi, real local TCP servers
standing in for GNS3 consoles/Netmiko targets - no real infrastructure
needed).

CI (`.github/workflows/ci_pipeline.yml`) runs this suite plus
`ruff check`/`ruff format --check` on every push. A few rule categories
are deliberately disabled project-wide (see `[tool.ruff.lint]` in
`pyproject.toml`) rather than suppressed inline everywhere: blind
`except Exception` and `try`/`except`/`pass` are a real, pervasive,
commented-at-each-call-site best-effort pattern throughout this
codebase, not oversights; nested `with` blocks in tests are a common,
defensible readability idiom ruff can't safely auto-combine anyway.

## License

GNU GPLv3 - see [LICENSE](LICENSE).
