import { ILayoutRestorer } from "@jupyterlab/application";
import {
  ICommandPalette,
  MainAreaWidget,
  WidgetTracker,
} from "@jupyterlab/apputils";
import { URLExt } from "@jupyterlab/coreutils";
import { ILauncher } from "@jupyterlab/launcher";
import { ServerConnection } from "@jupyterlab/services";
import { ISettingRegistry } from "@jupyterlab/settingregistry";
import { LabIcon } from "@jupyterlab/ui-components";
import { Widget } from "@lumino/widgets";

const PLUGIN_ID = "jupyterlab-clowder:plugin";
const OPEN_CMD = "jupyterlab-clowder:open";
const NEUROGLANCER_OPEN_DIR_CMD = "jupyterlab-neuroglancer:open-directory";

const CLOWDER_SVG = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24">
  <rect x="2" y="2" width="20" height="20" rx="4" fill="#0f2942" stroke="#38bdf8" stroke-width="1.5"/>
  <path d="M7 14.5a3 3 0 0 1 .4-5.97A4.5 4.5 0 0 1 16.2 7.8a2.8 2.8 0 0 1 .8 5.5" fill="none" stroke="#bae6fd" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>
  <path d="M9.5 14.5v4m0 0-2-2m2 2 2-2M14.5 18.5v-4m0 0-2 2m2-2 2 2" fill="none" stroke="#34d399" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
</svg>`;

const clowderIcon = new LabIcon({
  name: "jupyterlab-clowder:icon",
  svgstr: CLOWDER_SVG,
});

/** Create an element: `props` are DOM properties, `on*` ones included; children are nodes or text. */
function h(tag, className, props, ...children) {
  const node = document.createElement(tag);
  if (className) {
    node.className = className
      .split(" ")
      .map((name) => (name.startsWith("is-") ? name : `jp-Clowder-${name}`))
      .join(" ");
  }
  Object.assign(node, props);
  node.append(...children.filter((child) => child !== null && child !== undefined));
  return node;
}

function button(label, onclick, kind = "") {
  return h("button", kind ? `btn ${kind}` : "btn", { onclick }, label);
}

/** Fill a select with `[value, label, disabled]` options. */
function setOptions(select, options, selected) {
  select.replaceChildren(
    ...options.map(([value, label, disabled]) =>
      h("option", "", { value, disabled: Boolean(disabled), selected: value === selected }, label)
    )
  );
}

function selectBox(options, selected, onChange) {
  const select = h("select", "select", { onchange: () => onChange(select.value) });
  setOptions(select, options, selected);
  return select;
}

function field(label, control) {
  return h("div", "field", {}, h("label", "", {}, label), control);
}

function formatBytes(n) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) {
    return "?";
  }
  let v = Number(n);
  const units = ["B", "KB", "MB", "GB", "TB"];
  let idx = 0;
  while (v >= 1024 && idx < units.length - 1) {
    v /= 1024;
    idx += 1;
  }
  return idx === 0 ? `${v} B` : `${v.toFixed(1)} ${units[idx]}`;
}

async function apiRequest(endpoint, method = "GET", body = undefined) {
  const settings = ServerConnection.makeSettings();
  const url = URLExt.join(settings.baseUrl, "clowder", "api", endpoint);
  const init = { method };
  if (body !== undefined) {
    init.body = JSON.stringify(body);
    init.headers = { "Content-Type": "application/json" };
  }
  const response = await ServerConnection.makeRequest(url, init, settings);
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      (data && (data.message || data.error)) || `Request failed (HTTP ${response.status})`
    );
  }
  return data;
}

function browse(resource, params) {
  return apiRequest(`browse?${new URLSearchParams({ resource, ...params })}`);
}

/** What belongs to the selected server, and is dropped when another one is selected. */
function newServerState() {
  return {
    info: null,
    spaces: [],
    collections: [],
    spaceFilter: "",
    collectionFilter: "",
    datasets: [],
    datasetId: "",
    files: [],
  };
}

class ClowderPanelContent extends Widget {
  constructor(app, getSettings) {
    super();
    this._app = app;
    this._getSettings = getSettings;

    this._profiles = [];
    this._envServer = null;
    this._profile = "";
    this._server = newServerState();
    this._datasetSearch = "";
    this._activeTab = "pull";
    this._workspaceEntries = [];
    this._jobs = [];
    this._pollTimeout = null;
    this._busy = { connection: false, pull: false, push: false };
    // Counts the requests of each kind, so an answer that was overtaken is ignored.
    this._requests = { check: 0, datasets: 0, files: 0 };

    this._pull = {
      dest: "",
      folder: "",
      extract_zarr: false,
      metadata: false,
      overwrite: false,
      disambiguate: false,
      dry_run: false,
    };
    this._push = {
      source: "",
      target: "existing",
      dataset_id: "",
      create_dataset: "",
      description: "",
      license_id: "",
      remote_folder: "",
      on_conflict: "skip",
      archive_zarr: false,
      no_extract: false,
      dry_run: false,
    };

    this.addClass("jp-ClowderPanel");
    this._buildShell();
    void this.refreshProfiles();
    void this.refreshJobs();
    void this.refreshWorkspaceEntries();
  }

  dispose() {
    window.clearTimeout(this._pollTimeout);
    super.dispose();
  }

  /** The parts that stay for the panel's lifetime, so polling and typing never replace an input. */
  _buildShell() {
    this._profileSelect = selectBox([], "", (name) => this._selectProfile(name));
    this._connectBtn = button("Connect & List Datasets", () => void this.checkConnection(), "btnPrimary");
    this._reloadProfilesBtn = button("Reload Profiles", () => void this.refreshProfiles());
    this._banner = h("div", "banner", { hidden: true });
    this._tabs = h("div", "tabs");
    this._tabBody = h("div");
    this._jobsCard = h("div", "card");

    // Pull tab
    this._dsCount = h("div", "muted");
    this._dsList = h("div", "list");
    this._fileCount = h("div", "muted");
    this._fileList = h("div", "list");
    this._v1Filters = h("div", "row");
    this._pullBtn = button("Pull Dataset to Workspace", () => void this.startPull(), "btnPrimary");
    // Push tab
    this._quickPick = selectBox([], "", (path) => {
      if (path) {
        this._push.source = path;
        this._pushSource.value = path;
      }
    });
    this._pushBtn = button("Push to Clowder", () => void this.startPush(), "btnPrimary");

    this.node.append(
      h(
        "div",
        "container",
        {},
        h(
          "div",
          "header",
          {},
          h(
            "div",
            "",
            {},
            h("h1", "title", {}, "Clowder Data Sync (v1 & v2)"),
            h(
              "p",
              "subtitle",
              {},
              "Browse datasets, pull microscopy data into your workspace, and push results back to Clowder 1 or Clowder 2."
            )
          )
        ),
        h(
          "div",
          "card",
          {},
          h("h2", "cardTitle", {}, "Server Profile"),
          h("div", "row", {}, this._profileSelect, this._connectBtn, this._reloadProfilesBtn),
          h(
            "div",
            "codeHint",
            {},
            "Add a server profile in a terminal (keeps keys off the browser): clowder profile add my-clowder --url https://clowder.example.org --api-key-stdin --default"
          )
        ),
        this._banner,
        this._tabs,
        this._tabBody,
        this._jobsCard
      )
    );
    this._renderProfiles();
    this._renderTab();
    this._renderJobs();
  }

  // Shared helpers -------------------------------------------------------

  _setStatus(message, kind = "") {
    this._banner.hidden = !message;
    this._banner.className = `jp-Clowder-banner${kind ? ` is-${kind}` : ""}`;
    this._banner.textContent = message;
  }

  /** Start a request of a kind; the result tells whether it is still the latest one. */
  _track(kind) {
    const id = ++this._requests[kind];
    return () => !this.isDisposed && this._requests[kind] === id;
  }

  _setBusy(what, busy) {
    this._busy[what] = busy;
    this._updateButtons();
  }

  _updateButtons() {
    this._connectBtn.disabled = this._busy.connection || !this._profile;
    this._reloadProfilesBtn.disabled = this._busy.connection;
    this._pullBtn.disabled = this._busy.pull || !this._profile;
    this._pushBtn.disabled = this._busy.push || !this._profile;
  }

  _version() {
    const saved =
      this._profile === "__env__"
        ? this._envServer
        : this._profiles.find((p) => p.name === this._profile);
    return String(this._server.info?.api_version || saved?.api_version || "");
  }

  /** Text input bound to `state[key]`. */
  _input(state, key, placeholder = "", mono = true) {
    const input = h("input", mono ? "input mono" : "input", {
      value: state[key],
      placeholder,
      oninput: () => {
        state[key] = input.value;
      },
    });
    return input;
  }

  /** Checkboxes bound to `state`, from `[key, label, disabled]` items. */
  _checkboxes(state, items) {
    return h(
      "div",
      "checkboxes",
      {},
      ...items.map(([key, label, disabled]) => {
        const box = h("input", "", {
          type: "checkbox",
          checked: state[key],
          disabled: Boolean(disabled),
          onchange: () => {
            state[key] = box.checked;
          },
        });
        return h("label", "checkbox", {}, box, h("span", "", {}, label));
      })
    );
  }

  // Server and datasets --------------------------------------------------

  _selectProfile(name) {
    this._profile = name;
    this._server = newServerState();
    for (const kind of Object.keys(this._requests)) {
      this._requests[kind] += 1;
    }
    this._pull.dest = "";
    this._pull.folder = "";
    this._push.dataset_id = "";
    this._setBusy("connection", false);
    this._renderTab();
  }

  _renderProfiles() {
    const options = this._profiles.map((p) => [p.name, `${p.name} (v${p.api_version || "?"}) — ${p.url}`]);
    const env = this._envServer;
    if (env) {
      options.push(["__env__", `Operator env${env.api_version ? ` (v${env.api_version})` : ""} — ${env.url}`]);
    }
    setOptions(this._profileSelect, options.length ? options : [["", "No profiles configured"]], this._profile);
    this._updateButtons();
  }

  async refreshProfiles() {
    const describe = () => {
      const saved =
        this._profile === "__env__"
          ? this._envServer
          : this._profiles.find((p) => p.name === this._profile);
      return saved ? `${this._profile}|${saved.url}|${saved.api_version}` : "";
    };
    try {
      const before = describe();
      const data = await apiRequest("profiles");
      this._profiles = data.profiles;
      this._envServer = data.env_server.configured ? data.env_server : null;
      const names = [...this._profiles.map((p) => p.name), ...(this._envServer ? ["__env__"] : [])];
      const name =
        [this._profile, data.default].find((candidate) => names.includes(candidate)) || names[0] || "";
      const renamed = name !== this._profile;
      if (renamed || (before && describe() !== before)) {
        this._selectProfile(name);
      }
      this._renderProfiles();
    } catch (err) {
      this._setStatus(`Failed to load profiles: ${err.message}`, "error");
    }
  }

  async checkConnection() {
    const current = this._track("check");
    this._setBusy("connection", true);
    this._setStatus("Checking Clowder server connection...");
    try {
      const info = await apiRequest("check", "POST", { profile: this._profile });
      if (!current()) {
        return;
      }
      this._server.info = info;
      if (this._activeTab === "push") {
        this._renderTab();
      }
      await this.loadDatasets();
    } catch (err) {
      if (current()) {
        this._server.info = null;
        this._setStatus(`Connection check failed: ${err.message}`, "error");
      }
    } finally {
      if (current()) {
        this._setBusy("connection", false);
      }
    }
  }

  async loadDatasets() {
    if (!this._profile) {
      return;
    }
    const current = this._track("datasets");
    const server = this._server;
    const params = { profile: this._profile, limit: "200" };
    if (server.spaceFilter) {
      params.space_id = server.spaceFilter;
    } else if (server.collectionFilter) {
      params.collection_id = server.collectionFilter;
    }
    this._setBusy("connection", true);
    try {
      const data = await browse("datasets", params);
      if (!current()) {
        return;
      }
      server.datasets = data.datasets;
      server.info = { ...server.info, api_version: data.api_version };
      if (data.api_version === "1" && server.spaces.length === 0) {
        void this._loadV1Filters();
      }
      this._renderDatasets();
      const { info } = server;
      const user = info.user ? ` as ${info.user}` : "";
      this._setStatus(
        `Loaded ${server.datasets.length} dataset(s) from Clowder v${info.api_version}${user}.`,
        "ok"
      );
    } catch (err) {
      if (current()) {
        this._setStatus(`Failed to list datasets: ${err.message}`, "error");
      }
    } finally {
      if (current()) {
        this._setBusy("connection", false);
      }
    }
  }

  async _loadV1Filters() {
    const server = this._server;
    const load = (resource) =>
      browse(resource, { profile: this._profile, limit: "100" })
        .then((data) => data[resource])
        .catch(() => []);
    [server.spaces, server.collections] = await Promise.all([load("spaces"), load("collections")]);
    this._renderV1Filters();
  }

  async selectDataset(id) {
    const current = this._track("files");
    const server = this._server;
    const dest = this._pull.dest;
    if (!dest || server.datasets.some((d) => d.id === dest)) {
      this._pull.dest = id;
      this._destInput.value = id;
    }
    server.datasetId = id;
    this._datasetInput.value = id;
    server.files = [];
    this._renderDatasets();
    this._renderFiles();
    try {
      const data = await browse("files", { dataset_id: id, profile: this._profile, limit: "500" });
      if (current()) {
        server.files = data.files;
        this._renderFiles();
      }
    } catch (err) {
      if (current()) {
        this._setStatus(`Failed to list files for ${id}: ${err.message}`, "error");
      }
    }
  }

  _renderV1Filters() {
    const server = this._server;
    const filters = [
      ["All Spaces (v1)", server.spaces, "spaceFilter", "collectionFilter"],
      ["All Collections (v1)", server.collections, "collectionFilter", "spaceFilter"],
    ];
    this._v1Filters.replaceChildren(
      ...filters
        .filter(([, items]) => items.length > 0)
        .map(([all, items, key, otherKey]) =>
          selectBox([["", all], ...items.map((i) => [i.id, i.name || i.id])], server[key], (id) => {
            server[key] = id;
            server[otherKey] = "";
            void this.loadDatasets();
            this._renderV1Filters();
          })
        )
    );
  }

  _renderDatasets() {
    const { datasets, datasetId } = this._server;
    const query = this._datasetSearch.trim().toLowerCase();
    const shown = datasets.filter((d) => `${d.name}\n${d.id}`.toLowerCase().includes(query));
    this._dsCount.textContent = `Datasets (${datasets.length})`;
    this._dsList.replaceChildren(
      ...shown.map((d) =>
        h(
          "div",
          d.id === datasetId ? "listItem is-selected" : "listItem",
          { onclick: () => void this.selectDataset(d.id) },
          h("div", "", {}, h("div", "", {}, d.name || "(untitled)"), h("div", "mono muted", {}, d.id))
        )
      )
    );
    if (shown.length === 0) {
      this._dsList.append(
        h(
          "div",
          "listItem muted",
          {},
          datasets.length === 0
            ? "Click 'Connect & List Datasets' above or enter a Dataset ID below."
            : "No datasets match the filter."
        )
      );
    }
  }

  _renderFiles() {
    const { files, datasetId } = this._server;
    this._fileCount.textContent = datasetId ? `Files in ${datasetId} (${files.length})` : "Dataset files";
    this._fileList.replaceChildren(
      ...files.map((f) =>
        h(
          "div",
          "listItem",
          {},
          h("span", "mono", {}, f.rel_path),
          h("span", "muted", {}, `${f.version_num ? `v${f.version_num} · ` : ""}${formatBytes(f.size)}`)
        )
      )
    );
    if (files.length === 0) {
      this._fileList.append(h("div", "listItem muted", {}, "Select a dataset to preview its files."));
    }
  }

  // Tabs -----------------------------------------------------------------

  _renderTab() {
    const tabs = [
      ["pull", "Browse & Pull"],
      ["push", "Push to Clowder"],
    ];
    this._tabs.replaceChildren(
      ...tabs.map(([id, label]) => {
        const onclick = () => {
          this._activeTab = id;
          this._renderTab();
          if (id === "push") {
            void this.refreshWorkspaceEntries();
          }
        };
        return h("button", this._activeTab === id ? "tab is-active" : "tab", { onclick }, label);
      })
    );
    this._tabBody.replaceChildren(this._activeTab === "pull" ? this._pullTab() : this._pushTab());
  }

  _pullTab() {
    this._datasetInput = this._input(this._server, "datasetId", "Dataset ID");
    this._destInput = this._input(this._pull, "dest", "e.g. data/my-dataset");
    const search = this._input(this, "_datasetSearch", "Filter datasets by name or ID...", false);
    search.addEventListener("input", () => this._renderDatasets());
    this._renderV1Filters();
    this._renderDatasets();
    this._renderFiles();
    return h(
      "div",
      "card",
      {},
      h("div", "row", {}, search, this._v1Filters, button("Refresh Datasets", () => void this.loadDatasets())),
      h(
        "div",
        "split",
        {},
        h("div", "", {}, this._dsCount, this._dsList),
        h("div", "", {}, this._fileCount, this._fileList)
      ),
      h(
        "div",
        "row",
        {},
        field("Dataset ID", this._datasetInput),
        field("Workspace destination (relative)", this._destInput),
        field("Subfolder filter (optional)", this._input(this._pull, "folder", "e.g. raw/ch1"))
      ),
      this._checkboxes(this._pull, [
        ["extract_zarr", "Extract OME-Zarr (.zarr.zip / .ozx)"],
        ["metadata", "Export metadata sidecars"],
        ["overwrite", "Overwrite existing local files"],
        ["disambiguate", "Disambiguate duplicate filenames"],
        ["dry_run", "Dry run"],
      ]),
      h("div", "row", {}, this._pullBtn)
    );
  }

  _pushTab() {
    const form = this._push;
    const version = this._version();
    if (version === "1" && form.on_conflict === "version") {
      form.on_conflict = "skip";
    }
    if (version === "2") {
      form.no_extract = false;
    }
    this._pushSource = this._input(form, "source", "e.g. results/sample.ome.zarr");
    this._renderQuickPick();

    const target = selectBox(
      [
        ["existing", "Existing Clowder Dataset"],
        ["create", "Create New Dataset"],
      ],
      form.target,
      (value) => {
        form.target = value;
        this._renderTab();
      }
    );
    const targetFields =
      form.target === "existing"
        ? [field("Target Dataset ID", this._input(form, "dataset_id", "Dataset ID"))]
        : [
            field("New Dataset Name", this._input(form, "create_dataset", "e.g. Confocal Analysis 2026", false)),
            field("Description (optional)", this._input(form, "description", "", false)),
          ];
    if (form.target === "create" && version !== "1") {
      targetFields.push(
        field("Clowder v2 License ID (default: CC BY)", this._input(form, "license_id", "CC BY", false))
      );
    }
    const conflict = selectBox(
      [
        ["skip", "Skip existing (default)"],
        ["version", "Create new file version (Clowder v2 only)", version === "1"],
        ["duplicate", "Upload duplicate copy"],
      ],
      form.on_conflict,
      (value) => {
        form.on_conflict = value;
      }
    );
    return h(
      "div",
      "card",
      {},
      h(
        "div",
        "row",
        {},
        field("Local workspace file or folder (relative)", this._pushSource),
        field("Quick pick from workspace root", this._quickPick)
      ),
      h("div", "row", {}, field("Target", target), ...targetFields),
      h(
        "div",
        "row",
        {},
        field(
          "Remote subfolder inside dataset (optional)",
          this._input(form, "remote_folder", "e.g. processed/v1")
        ),
        field("On remote filename conflict", conflict)
      ),
      this._checkboxes(form, [
        ["archive_zarr", "Archive OME-Zarr folders as .zarr.zip"],
        ["no_extract", "Suppress Clowder v1 extractors (--no-extract)", version === "2"],
        ["dry_run", "Dry run"],
      ]),
      h("div", "row", {}, this._pushBtn)
    );
  }

  async refreshWorkspaceEntries() {
    const model = await this._app.serviceManager.contents.get("", { content: true }).catch(() => null);
    this._workspaceEntries = (model?.content || [])
      .filter((item) => !item.name.startsWith("."))
      .sort((a, b) => a.path.localeCompare(b.path));
    this._renderQuickPick();
  }

  _renderQuickPick() {
    const entries = this._workspaceEntries;
    setOptions(this._quickPick, [
      ["", entries.length ? "Choose file or folder..." : "No files found in workspace root"],
      ...entries.map((e) => [e.path, `${e.type === "directory" ? "[dir] " : ""}${e.path}`]),
    ]);
  }

  // Transfers ------------------------------------------------------------

  /** Post a transfer; empty fields are left out, so the command's own defaults apply. */
  async _startTransfer(operation, fields) {
    const payload = { profile: this._profile };
    for (const [key, value] of Object.entries(fields)) {
      const cleaned = typeof value === "string" ? value.trim() : value;
      if (cleaned !== "") {
        payload[key] = cleaned;
      }
    }
    this._setBusy(operation, true);
    try {
      const { job } = await apiRequest(operation, "POST", payload);
      this._setStatus(`Started ${operation} job ${job.job_id} for dataset ${job.dataset}.`, "ok");
      await this.refreshJobs();
    } catch (err) {
      this._setStatus(`Could not start ${operation}: ${err.message}`, "error");
    } finally {
      this._setBusy(operation, false);
    }
  }

  async startPull() {
    const { overwrite, disambiguate, ...options } = this._pull;
    const datasetId = this._server.datasetId.trim();
    if (!datasetId) {
      this._setStatus("Select or enter a Dataset ID to pull.", "error");
      return;
    }
    await this._startTransfer("pull", {
      ...options,
      dataset_id: datasetId,
      on_existing: overwrite ? "overwrite" : "skip",
      on_duplicate: disambiguate ? "disambiguate" : "fail",
      workers: this._getSettings().defaultPullWorkers,
    });
  }

  async startPush() {
    const { target, dataset_id, create_dataset, description, license_id, ...options } = this._push;
    if (!options.source.trim()) {
      this._setStatus("Specify a local workspace file or folder to push.", "error");
      return;
    }
    const creating = target === "create";
    if (!(creating ? create_dataset : dataset_id).trim()) {
      this._setStatus(
        creating ? "Specify a name for the new dataset." : "Specify a target Dataset ID to push into.",
        "error"
      );
      return;
    }
    await this._startTransfer("push", {
      ...options,
      ...(creating ? { create_dataset, description, license_id } : { dataset_id }),
      workers: this._getSettings().defaultPushWorkers,
    });
  }

  async cancelJob(jobId) {
    try {
      await apiRequest(`jobs/${jobId}/cancel`, "POST", {});
      await this.refreshJobs();
    } catch (err) {
      this._setStatus(`Failed to cancel job ${jobId}: ${err.message}`, "error");
    }
  }

  async refreshJobs() {
    const data = await apiRequest("jobs").catch(() => null);
    if (this.isDisposed) {
      return;
    }
    if (data) {
      this._jobs = data.jobs;
      this._renderJobs();
    }
    window.clearTimeout(this._pollTimeout);
    if (this._jobs.some((job) => job.status === "running")) {
      this._pollTimeout = window.setTimeout(() => void this.refreshJobs(), 1500);
    }
  }

  _openInFileBrowser(path) {
    void this._app.commands.execute("filebrowser:go-to-path", { path });
  }

  _openInNeuroglancer(path) {
    if (this._app.commands.hasCommand(NEUROGLANCER_OPEN_DIR_CMD)) {
      void this._app.commands.execute(NEUROGLANCER_OPEN_DIR_CMD, { path });
    } else {
      this._openInFileBrowser(path);
    }
  }

  _renderJobs() {
    this._jobsCard.replaceChildren(
      h(
        "div",
        "row",
        {},
        h("h2", "cardTitle", {}, `Transfers (${this._jobs.length})`),
        button("Refresh Transfers", () => void this.refreshJobs())
      ),
      ...this._jobs.map((job) => this._jobBox(job))
    );
    if (this._jobs.length === 0) {
      this._jobsCard.append(h("div", "muted", {}, "No transfers started in this session."));
    }
  }

  _jobBox(job) {
    const { counts = null, errors = [], warnings = [] } = job.summary || {};
    const box = h(
      "div",
      "job",
      {},
      h(
        "div",
        "row",
        {},
        h("span", `badge is-${job.status}`, {}, job.status),
        h("strong", "", {}, `${job.operation.toUpperCase()}${job.dry_run ? " (dry-run)" : ""} · ${job.dataset}`),
        h("span", "mono muted", {}, `${job.local_rel_path} · ${job.elapsed_seconds}s`),
        job.status === "running" ? button("Cancel", () => void this.cancelJob(job.job_id), "btnDanger") : null
      )
    );
    if (counts) {
      const text = Object.entries(counts)
        .map(([action, count]) => `${action}=${count}`)
        .join(", ");
      box.append(h("div", "muted", {}, `Summary: ${text || "none"} (Clowder v${job.summary.api_version || "?"})`));
    }
    if (job.error) {
      box.append(h("div", "banner is-error", {}, job.error));
    }
    if (errors.length > 0) {
      const shown = errors.slice(0, 10);
      const total = job.summary.error_count || errors.length;
      box.append(
        h(
          "ul",
          "errorList",
          {},
          ...shown.map((e) => h("li", "mono", {}, `${e.rel_path || "?"}: ${e.error || "failed"}`)),
          total > shown.length ? h("li", "muted", {}, `... and more errors (${total} total)`) : null
        )
      );
    }
    if (warnings.length > 0) {
      box.append(h("div", "muted", {}, `Warnings: ${warnings.join(" | ")}`));
    }
    if (job.status === "completed" && job.operation === "pull" && !job.dry_run) {
      box.append(
        h(
          "div",
          "row",
          {},
          button("Open in File Browser", () => this._openInFileBrowser(job.local_rel_path)),
          ...job.zarr_paths.map((path) =>
            button(
              `Open ${path.split("/").pop()} in Neuroglancer`,
              () => this._openInNeuroglancer(path),
              "btnPrimary"
            )
          )
        )
      );
    }
    return box;
  }
}

const plugin = {
  id: PLUGIN_ID,
  autoStart: true,
  optional: [ILauncher, ICommandPalette, ILayoutRestorer, ISettingRegistry],
  activate(app, launcher, palette, restorer, settingRegistry) {
    let settings = { defaultPullWorkers: 4, defaultPushWorkers: 2 };
    if (settingRegistry) {
      void settingRegistry
        .load(PLUGIN_ID)
        .then((loaded) => {
          const sync = () => {
            settings = {
              defaultPullWorkers: Number(loaded.get("defaultPullWorkers").composite) || 4,
              defaultPushWorkers: Number(loaded.get("defaultPushWorkers").composite) || 2,
            };
          };
          sync();
          loaded.changed.connect(sync);
        })
        .catch(() => {});
    }

    const tracker = new WidgetTracker({ namespace: "jupyterlab-clowder" });
    if (restorer) {
      void restorer.restore(tracker, {
        command: OPEN_CMD,
        name: () => "clowder",
      });
    }

    let widget = null;
    app.commands.addCommand(OPEN_CMD, {
      label: "Clowder Data Sync",
      caption: "Browse, pull, and push datasets with Clowder v1 and v2",
      icon: clowderIcon,
      execute: () => {
        if (!widget || widget.isDisposed) {
          const content = new ClowderPanelContent(app, () => settings);
          widget = new MainAreaWidget({ content });
          widget.id = "jupyterlab-clowder-panel";
          widget.title.label = "Clowder";
          widget.title.caption = "Clowder v1/v2 Data Sync";
          widget.title.icon = clowderIcon;
          widget.title.closable = true;
          void tracker.add(widget);
        }
        if (!widget.isAttached) {
          app.shell.add(widget, "main");
        }
        app.shell.activateById(widget.id);
        return widget;
      },
    });

    if (launcher) {
      launcher.add({
        command: OPEN_CMD,
        category: "Scidesktop",
        rank: 24,
      });
    }

    if (palette) {
      palette.addItem({
        command: OPEN_CMD,
        category: "Scidesktop",
      });
    }
  },
};

export default plugin;
