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

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  if (text !== undefined && text !== null) {
    node.textContent = String(text);
  }
  return node;
}

function clearNode(node) {
  while (node.firstChild) {
    node.removeChild(node.firstChild);
  }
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
  const text = await response.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = null;
    }
  }
  if (!response.ok) {
    const msg =
      (data && (data.message || data.error)) ||
      `Request failed (HTTP ${response.status})`;
    const err = new Error(msg);
    err.status = response.status;
    err.data = data;
    throw err;
  }
  return data;
}

class ClowderPanelContent extends Widget {
  constructor(app, getSettings) {
    super();
    this._app = app;
    this._getSettings = getSettings;

    this._profilesData = null;
    this._selectedProfile = "";
    this._serverInfo = null;
    this._statusMessage = "";
    this._statusKind = "";
    this._activeTab = "pull";

    this._spaces = [];
    this._collections = [];
    this._spaceFilter = "";
    this._collectionFilter = "";
    this._datasets = [];
    this._datasetSearch = "";
    this._selectedDatasetId = "";
    this._datasetFiles = [];

    this._pullDest = "";
    this._pullFolder = "";
    this._pullMetadata = false;
    this._pullExtractZarr = false;
    this._pullOverwrite = false;
    this._pullDisambiguate = false;
    this._pullDryRun = false;

    this._pushSource = "";
    this._pushTargetMode = "existing";
    this._pushDatasetId = "";
    this._pushNewName = "";
    this._pushNewDesc = "";
    this._pushLicenseId = "";
    this._pushRemoteFolder = "";
    this._pushConflict = "skip";
    this._pushNoExtract = false;
    this._pushArchiveZarr = false;
    this._pushDryRun = false;
    this._workspaceEntries = [];

    this._jobs = [];
    this._pollTimeout = null;
    this._busy = false;
    this._startingPull = false;
    this._startingPush = false;
    this._datasetsReqSeq = 0;
    this._filesReqSeq = 0;
    this._profileEpoch = 0;

    // Persistent DOM containers so search typing and job polling never destroy inputs.
    this._profSelectEl = null;
    this._connectBtnEl = null;
    this._reloadProfilesBtnEl = null;
    this._statusBannerEl = null;
    this._tabButtons = {};
    this._tabBodyEl = null;
    this._jobsCardEl = null;

    // Pull tab incremental update handles
    this._dsCountEl = null;
    this._dsListEl = null;
    this._fileCountEl = null;
    this._fileListEl = null;
    this._pullDsInputEl = null;
    this._pullDestInputEl = null;
    this._pullBtnEl = null;
    this._v1FiltersEl = null;

    // Push tab incremental handles
    this._pushBtnEl = null;
    this._pushQuickPickEl = null;

    this.addClass("jp-ClowderPanel");
    this._container = el("div", "jp-Clowder-container");
    this.node.appendChild(this._container);

    this._buildShell();
    void this.initialize();
  }

  dispose() {
    if (this._pollTimeout !== null) {
      window.clearTimeout(this._pollTimeout);
      this._pollTimeout = null;
    }
    super.dispose();
  }

  async initialize() {
    await Promise.all([
      this.refreshProfiles(),
      this.refreshJobs(),
      this.refreshWorkspaceEntries(),
    ]);
  }

  _buildShell() {
    clearNode(this._container);

    // Header
    const header = el("div", "jp-Clowder-header");
    const titleBox = el("div");
    titleBox.appendChild(el("h1", "jp-Clowder-title", "Clowder Data Sync (v1 & v2)"));
    titleBox.appendChild(
      el(
        "p",
        "jp-Clowder-subtitle",
        "Browse datasets, pull microscopy data into your workspace, and push results back to Clowder 1 or Clowder 2."
      )
    );
    header.appendChild(titleBox);
    this._container.appendChild(header);

    // Connection card (persistent)
    const connCard = el("div", "jp-Clowder-card");
    connCard.appendChild(el("h2", "jp-Clowder-cardTitle", "Server Profile"));
    const connRow = el("div", "jp-Clowder-row");

    this._profSelectEl = el("select", "jp-Clowder-select");
    this._profSelectEl.addEventListener("change", () => {
      this._onProfileChanged(this._profSelectEl.value);
    });
    connRow.appendChild(this._profSelectEl);

    this._connectBtnEl = el("button", "jp-Clowder-btn jp-Clowder-btnPrimary", "Connect & List Datasets");
    this._connectBtnEl.addEventListener("click", () => void this.checkConnection());
    connRow.appendChild(this._connectBtnEl);

    this._reloadProfilesBtnEl = el("button", "jp-Clowder-btn", "Reload Profiles");
    this._reloadProfilesBtnEl.addEventListener("click", () => void this.refreshProfiles());
    connRow.appendChild(this._reloadProfilesBtnEl);

    connCard.appendChild(connRow);
    connCard.appendChild(
      el(
        "div",
        "jp-Clowder-codeHint",
        "Add a server profile in a terminal (keeps keys off the browser): clowder profile add my-clowder --url https://clowder.example.org --api-key-stdin --default"
      )
    );
    this._container.appendChild(connCard);

    // Status banner (persistent)
    this._statusBannerEl = el("div", "jp-Clowder-banner");
    this._statusBannerEl.style.display = "none";
    this._container.appendChild(this._statusBannerEl);

    // Tabs (persistent)
    const tabs = el("div", "jp-Clowder-tabs");
    for (const [id, label] of [
      ["pull", "Browse & Pull"],
      ["push", "Push to Clowder"],
    ]) {
      const btn = el("button", "jp-Clowder-tab", label);
      btn.addEventListener("click", () => {
        if (this._activeTab === id) {
          return;
        }
        this._activeTab = id;
        this._updateTabButtons();
        this._renderActiveTab();
        if (id === "push") {
          void this.refreshWorkspaceEntries();
        }
      });
      this._tabButtons[id] = btn;
      tabs.appendChild(btn);
    }
    this._container.appendChild(tabs);

    // Tab body container (rebuilt only on tab switch / profile switch / mode switch)
    this._tabBodyEl = el("div");
    this._container.appendChild(this._tabBodyEl);

    // Jobs container (updated independently during polling)
    this._jobsCardEl = el("div", "jp-Clowder-card");
    this._container.appendChild(this._jobsCardEl);

    this._updateTabButtons();
    this._renderProfilesSelect();
    this._renderActiveTab();
    this._renderJobsCard();
  }

  _onProfileChanged(newProfile) {
    this._selectedProfile = newProfile;
    this._profileEpoch += 1;
    this._datasetsReqSeq += 1;
    this._filesReqSeq += 1;
    this._busy = false;
    this._serverInfo = null;
    this._datasets = [];
    this._datasetFiles = [];
    this._spaces = [];
    this._collections = [];
    this._spaceFilter = "";
    this._collectionFilter = "";
    this._selectedDatasetId = "";
    this._pullDest = "";
    this._pullFolder = "";
    this._pushDatasetId = "";
    this._syncVersionConstraints();
    this._updateConnectionButtons();
    this._renderActiveTab();
  }

  _syncVersionConstraints() {
    const ver = this._detectedVersion();
    if (ver === "1" && this._pushConflict === "version") {
      this._pushConflict = "skip";
    }
    if (ver === "2" && this._pushNoExtract) {
      this._pushNoExtract = false;
    }
  }

  _setStatus(message, kind = "") {
    this._statusMessage = message;
    this._statusKind = kind;
    if (!this._statusBannerEl) {
      return;
    }
    if (!message) {
      this._statusBannerEl.style.display = "none";
      return;
    }
    this._statusBannerEl.style.display = "";
    this._statusBannerEl.className =
      kind === "ok"
        ? "jp-Clowder-banner is-ok"
        : kind === "error"
          ? "jp-Clowder-banner is-error"
          : "jp-Clowder-banner";
    this._statusBannerEl.textContent = message;
  }

  _updateTabButtons() {
    for (const [id, btn] of Object.entries(this._tabButtons)) {
      btn.className = `jp-Clowder-tab${this._activeTab === id ? " is-active" : ""}`;
    }
  }

  _updateConnectionButtons() {
    if (this._connectBtnEl) {
      this._connectBtnEl.disabled = this._busy || !this._selectedProfile;
    }
    if (this._reloadProfilesBtnEl) {
      this._reloadProfilesBtnEl.disabled = this._busy;
    }
    if (this._pullBtnEl) {
      this._pullBtnEl.disabled = !this._selectedProfile || this._startingPull;
    }
    if (this._pushBtnEl) {
      this._pushBtnEl.disabled = !this._selectedProfile || this._startingPush;
    }
  }

  _selectedProfileObj() {
    if (!this._profilesData) {
      return null;
    }
    if (this._selectedProfile === "__env__") {
      return this._profilesData.env_server || null;
    }
    return (
      (this._profilesData.profiles || []).find((p) => p.name === this._selectedProfile) ||
      null
    );
  }

  _detectedVersion() {
    if (this._serverInfo && this._serverInfo.api_version) {
      return String(this._serverInfo.api_version);
    }
    const obj = this._selectedProfileObj();
    return obj && obj.api_version ? String(obj.api_version) : "";
  }

  _renderProfilesSelect() {
    if (!this._profSelectEl) {
      return;
    }
    clearNode(this._profSelectEl);
    const profiles = (this._profilesData && this._profilesData.profiles) || [];
    const envServer = this._profilesData && this._profilesData.env_server;
    if (profiles.length === 0 && (!envServer || !envServer.configured)) {
      const opt = el("option", "", "No profiles configured");
      opt.value = "";
      this._profSelectEl.appendChild(opt);
    } else {
      for (const p of profiles) {
        const label = `${p.name} (v${p.api_version || "?"}) — ${p.url}`;
        const opt = el("option", "", label);
        opt.value = p.name;
        if (this._selectedProfile === p.name) {
          opt.selected = true;
        }
        this._profSelectEl.appendChild(opt);
      }
      if (envServer && envServer.configured) {
        const verTag = envServer.api_version ? ` (v${envServer.api_version})` : "";
        const opt = el("option", "", `Operator env${verTag} — ${envServer.url}`);
        opt.value = "__env__";
        if (this._selectedProfile === "__env__") {
          opt.selected = true;
        }
        this._profSelectEl.appendChild(opt);
      }
    }
    this._updateConnectionButtons();
  }

  _profileSignature(profileKey, profilesData) {
    if (!profileKey || !profilesData) {
      return "";
    }
    if (profileKey === "__env__") {
      const env = profilesData.env_server || {};
      return env.configured ? `env|${env.url || ""}|${env.api_version || ""}` : "";
    }
    const prof = (profilesData.profiles || []).find((p) => p.name === profileKey);
    return prof ? `prof|${prof.name}|${prof.url || ""}|${prof.api_version || ""}` : "";
  }

  async refreshProfiles() {
    try {
      const data = await apiRequest("profiles", "GET");
      if (this.isDisposed) {
        return;
      }
      const prevProfile = this._selectedProfile;
      const prevSig = this._profileSignature(prevProfile, this._profilesData);
      this._profilesData = data;
      const names = (data.profiles || []).map((p) => p.name);
      const envConfigured = Boolean(data.env_server && data.env_server.configured);
      let nextProfile = prevProfile;
      if (
        (nextProfile === "__env__" && !envConfigured) ||
        (nextProfile && nextProfile !== "__env__" && !names.includes(nextProfile))
      ) {
        nextProfile = "";
      }
      if (!nextProfile) {
        if (data.default && names.includes(data.default)) {
          nextProfile = data.default;
        } else if (names.length > 0) {
          nextProfile = names[0];
        } else if (envConfigured) {
          nextProfile = "__env__";
        }
      }
      const nextSig = this._profileSignature(nextProfile, data);
      if (nextProfile !== prevProfile || (prevSig && nextSig !== prevSig)) {
        this._onProfileChanged(nextProfile);
      } else {
        this._syncVersionConstraints();
      }
      this._renderProfilesSelect();
    } catch (err) {
      if (!this.isDisposed) {
        this._setStatus(`Failed to load profiles: ${err.message}`, "error");
      }
    }
  }

  async refreshWorkspaceEntries() {
    try {
      const model = await this._app.serviceManager.contents.get("", { content: true });
      if (this.isDisposed) {
        return;
      }
      const items = Array.isArray(model.content) ? model.content : [];
      this._workspaceEntries = items
        .filter((item) => item && item.path && !item.name.startsWith("."))
        .map((item) => ({ path: item.path, type: item.type }))
        .sort((a, b) => a.path.localeCompare(b.path));
      if (this._activeTab === "push") {
        this._renderWorkspaceQuickPick();
      }
    } catch {
      this._workspaceEntries = [];
    }
  }

  async checkConnection() {
    if (!this._selectedProfile) {
      this._setStatus("Add a Clowder profile in a terminal first.", "error");
      return;
    }
    const targetProfile = this._selectedProfile;
    const epoch = this._profileEpoch;
    this._busy = true;
    this._updateConnectionButtons();
    this._setStatus("Checking Clowder server connection...");
    try {
      const info = await apiRequest("check", "POST", { profile: targetProfile });
      if (this.isDisposed || this._profileEpoch !== epoch || this._selectedProfile !== targetProfile) {
        return;
      }
      this._serverInfo = info;
      this._syncVersionConstraints();
      const authText = info.user
        ? `authenticated as ${info.user}`
        : info.authenticated
          ? "authenticated"
          : "unauthenticated";
      this._setStatus(
        `Connected to Clowder v${info.api_version}${info.server_version ? ` (${info.server_version})` : ""} at ${info.url} [${authText}]`,
        "ok"
      );
      if (this._activeTab === "push") {
        this._renderActiveTab();
      }
      await this.loadDatasets();
    } catch (err) {
      if (!this.isDisposed && this._profileEpoch === epoch && this._selectedProfile === targetProfile) {
        this._serverInfo = null;
        this._setStatus(`Connection check failed: ${err.message}`, "error");
      }
    } finally {
      if (!this.isDisposed && this._profileEpoch === epoch) {
        this._busy = false;
        this._updateConnectionButtons();
      }
    }
  }

  async loadDatasets() {
    if (!this._selectedProfile) {
      return;
    }
    const reqId = ++this._datasetsReqSeq;
    const targetProfile = this._selectedProfile;
    const epoch = this._profileEpoch;
    this._busy = true;
    this._updateConnectionButtons();
    try {
      const params = new URLSearchParams({
        resource: "datasets",
        profile: targetProfile,
        limit: "200",
      });
      if (this._spaceFilter) {
        params.set("space_id", this._spaceFilter);
      } else if (this._collectionFilter) {
        params.set("collection_id", this._collectionFilter);
      }
      const data = await apiRequest(`browse?${params.toString()}`, "GET");
      if (
        this.isDisposed ||
        reqId !== this._datasetsReqSeq ||
        this._profileEpoch !== epoch ||
        this._selectedProfile !== targetProfile
      ) {
        return;
      }
      this._datasets = data.datasets || [];
      if (data.api_version) {
        this._serverInfo = { ...(this._serverInfo || {}), api_version: data.api_version };
        this._syncVersionConstraints();
      }
      if (data.api_version === "1" && this._spaces.length === 0) {
        void this._loadV1Filters(targetProfile, epoch);
      }
      this._renderDatasetList();
      this._setStatus(`Loaded ${this._datasets.length} dataset(s) from Clowder v${data.api_version}.`, "ok");
    } catch (err) {
      if (
        !this.isDisposed &&
        reqId === this._datasetsReqSeq &&
        this._profileEpoch === epoch &&
        this._selectedProfile === targetProfile
      ) {
        this._setStatus(`Failed to list datasets: ${err.message}`, "error");
      }
    } finally {
      if (!this.isDisposed && reqId === this._datasetsReqSeq && this._profileEpoch === epoch) {
        this._busy = false;
        this._updateConnectionButtons();
      }
    }
  }

  async _loadV1Filters(targetProfile, epoch = this._profileEpoch) {
    let spaces = [];
    let collections = [];
    try {
      const sp = await apiRequest(
        `browse?${new URLSearchParams({ resource: "spaces", profile: targetProfile, limit: "100" }).toString()}`,
        "GET"
      );
      spaces = sp.spaces || [];
    } catch {
      spaces = [];
    }
    if (this.isDisposed || this._profileEpoch !== epoch || this._selectedProfile !== targetProfile) {
      return;
    }
    try {
      const co = await apiRequest(
        `browse?${new URLSearchParams({ resource: "collections", profile: targetProfile, limit: "100" }).toString()}`,
        "GET"
      );
      collections = co.collections || [];
    } catch {
      collections = [];
    }
    if (this.isDisposed || this._profileEpoch !== epoch || this._selectedProfile !== targetProfile) {
      return;
    }
    this._spaces = spaces;
    this._collections = collections;
    this._renderV1Filters();
  }

  async selectDataset(datasetId) {
    const reqId = ++this._filesReqSeq;
    const targetProfile = this._selectedProfile;
    const epoch = this._profileEpoch;
    this._selectedDatasetId = datasetId;
    if (!this._pullDest || this._datasets.some((d) => d.id === this._pullDest)) {
      this._pullDest = datasetId;
    }
    if (this._pullDsInputEl) {
      this._pullDsInputEl.value = this._selectedDatasetId;
    }
    if (this._pullDestInputEl) {
      this._pullDestInputEl.value = this._pullDest;
    }
    this._datasetFiles = [];
    this._renderDatasetList();
    this._renderFileList();
    try {
      const params = new URLSearchParams({
        resource: "files",
        dataset_id: datasetId,
        profile: targetProfile,
        limit: "500",
      });
      const data = await apiRequest(`browse?${params.toString()}`, "GET");
      if (
        this.isDisposed ||
        reqId !== this._filesReqSeq ||
        this._profileEpoch !== epoch ||
        this._selectedProfile !== targetProfile
      ) {
        return;
      }
      this._datasetFiles = data.files || [];
      this._renderFileList();
    } catch (err) {
      if (
        !this.isDisposed &&
        reqId === this._filesReqSeq &&
        this._profileEpoch === epoch &&
        this._selectedProfile === targetProfile
      ) {
        this._setStatus(`Failed to list files for ${datasetId}: ${err.message}`, "error");
      }
    }
  }

  async startPull() {
    if (this._startingPull) {
      return;
    }
    if (!this._selectedProfile) {
      this._setStatus("Select a Clowder profile first.", "error");
      return;
    }
    const dsId = this._selectedDatasetId.trim();
    if (!dsId) {
      this._setStatus("Select or enter a Dataset ID to pull.", "error");
      return;
    }
    const cfg = this._getSettings();
    const payload = {
      profile: this._selectedProfile,
      dataset_id: dsId,
      dest: this._pullDest.trim() || dsId,
      on_existing: this._pullOverwrite ? "overwrite" : "skip",
      on_duplicate: this._pullDisambiguate ? "disambiguate" : "fail",
      metadata: this._pullMetadata,
      extract_zarr: this._pullExtractZarr,
      dry_run: this._pullDryRun,
      workers: cfg.defaultPullWorkers || 4,
    };
    if (this._pullFolder.trim()) {
      payload.folder = this._pullFolder.trim();
    }
    this._startingPull = true;
    this._updateConnectionButtons();
    try {
      const res = await apiRequest("pull", "POST", payload);
      if (this.isDisposed) {
        return;
      }
      this._setStatus(`Started pull job ${res.job.job_id} for dataset ${dsId}.`, "ok");
      await this.refreshJobs();
    } catch (err) {
      if (!this.isDisposed) {
        this._setStatus(`Could not start pull: ${err.message}`, "error");
      }
    } finally {
      if (!this.isDisposed) {
        this._startingPull = false;
        this._updateConnectionButtons();
      }
    }
  }

  async startPush() {
    if (this._startingPush) {
      return;
    }
    if (!this._selectedProfile) {
      this._setStatus("Select a Clowder profile first.", "error");
      return;
    }
    const source = this._pushSource.trim();
    if (!source) {
      this._setStatus("Specify a local workspace file or folder to push.", "error");
      return;
    }
    const cfg = this._getSettings();
    const payload = {
      profile: this._selectedProfile,
      source,
      on_conflict: this._pushConflict,
      no_extract: this._pushNoExtract,
      archive_zarr: this._pushArchiveZarr,
      dry_run: this._pushDryRun,
      workers: cfg.defaultPushWorkers || 2,
    };
    if (this._pushTargetMode === "existing") {
      const dsId = this._pushDatasetId.trim();
      if (!dsId) {
        this._setStatus("Specify a target Dataset ID to push into.", "error");
        return;
      }
      payload.dataset_id = dsId;
    } else {
      const name = this._pushNewName.trim();
      if (!name) {
        this._setStatus("Specify a name for the new dataset.", "error");
        return;
      }
      payload.create_dataset = name;
      if (this._pushNewDesc.trim()) {
        payload.description = this._pushNewDesc.trim();
      }
      if (this._pushLicenseId.trim()) {
        payload.license_id = this._pushLicenseId.trim();
      }
    }
    if (this._pushRemoteFolder.trim()) {
      payload.remote_folder = this._pushRemoteFolder.trim();
    }
    this._startingPush = true;
    this._updateConnectionButtons();
    try {
      const res = await apiRequest("push", "POST", payload);
      if (this.isDisposed) {
        return;
      }
      this._setStatus(`Started push job ${res.job.job_id}.`, "ok");
      await this.refreshJobs();
    } catch (err) {
      if (!this.isDisposed) {
        this._setStatus(`Could not start push: ${err.message}`, "error");
      }
    } finally {
      if (!this.isDisposed) {
        this._startingPush = false;
        this._updateConnectionButtons();
      }
    }
  }

  async cancelJob(jobId) {
    try {
      await apiRequest(`jobs/${jobId}/cancel`, "POST", {});
      if (!this.isDisposed) {
        await this.refreshJobs();
      }
    } catch (err) {
      if (!this.isDisposed) {
        this._setStatus(`Failed to cancel job ${jobId}: ${err.message}`, "error");
      }
    }
  }

  _scheduleNextPoll() {
    if (this.isDisposed) {
      return;
    }
    if (this._pollTimeout !== null) {
      window.clearTimeout(this._pollTimeout);
      this._pollTimeout = null;
    }
    if (this._jobs.some((j) => j.status === "running")) {
      this._pollTimeout = window.setTimeout(() => {
        this._pollTimeout = null;
        void this.refreshJobs();
      }, 1500);
    }
  }

  async refreshJobs() {
    try {
      const data = await apiRequest("jobs", "GET");
      if (this.isDisposed) {
        return;
      }
      this._jobs = data.jobs || [];
      this._renderJobsCard();
      this._scheduleNextPoll();
    } catch {
      if (!this.isDisposed) {
        this._scheduleNextPoll();
      }
    }
  }

  _openInFileBrowser(relPath) {
    if (!relPath) {
      return;
    }
    void this._app.commands.execute("filebrowser:go-to-path", { path: relPath });
  }

  _openInNeuroglancer(relPath) {
    if (!relPath) {
      return;
    }
    if (this._app.commands.hasCommand(NEUROGLANCER_OPEN_DIR_CMD)) {
      void this._app.commands.execute(NEUROGLANCER_OPEN_DIR_CMD, { path: relPath });
    } else {
      this._openInFileBrowser(relPath);
    }
  }

  _renderActiveTab() {
    if (!this._tabBodyEl) {
      return;
    }
    clearNode(this._tabBodyEl);
    this._dsCountEl = null;
    this._dsListEl = null;
    this._fileCountEl = null;
    this._fileListEl = null;
    this._pullDsInputEl = null;
    this._pullDestInputEl = null;
    this._pullBtnEl = null;
    this._v1FiltersEl = null;
    this._pushBtnEl = null;
    this._pushQuickPickEl = null;

    if (this._activeTab === "pull") {
      this._buildPullTab();
    } else {
      this._buildPushTab();
    }
    this._updateConnectionButtons();
  }

  _renderV1Filters() {
    if (!this._v1FiltersEl) {
      return;
    }
    clearNode(this._v1FiltersEl);
    const ver = this._detectedVersion();
    if (ver !== "1") {
      return;
    }
    if (this._spaces.length > 0) {
      const spSel = el("select", "jp-Clowder-select");
      const allOpt = el("option", "", "All Spaces (v1)");
      allOpt.value = "";
      spSel.appendChild(allOpt);
      for (const s of this._spaces) {
        const opt = el("option", "", s.name || s.id);
        opt.value = s.id;
        if (this._spaceFilter === s.id) {
          opt.selected = true;
        }
        spSel.appendChild(opt);
      }
      spSel.addEventListener("change", () => {
        this._spaceFilter = spSel.value;
        this._collectionFilter = "";
        void this.loadDatasets();
      });
      this._v1FiltersEl.appendChild(spSel);
    }
    if (this._collections.length > 0) {
      const coSel = el("select", "jp-Clowder-select");
      const allOpt = el("option", "", "All Collections (v1)");
      allOpt.value = "";
      coSel.appendChild(allOpt);
      for (const c of this._collections) {
        const opt = el("option", "", c.name || c.id);
        opt.value = c.id;
        if (this._collectionFilter === c.id) {
          opt.selected = true;
        }
        coSel.appendChild(opt);
      }
      coSel.addEventListener("change", () => {
        this._collectionFilter = coSel.value;
        this._spaceFilter = "";
        void this.loadDatasets();
      });
      this._v1FiltersEl.appendChild(coSel);
    }
  }

  _renderDatasetList() {
    if (!this._dsListEl || !this._dsCountEl) {
      return;
    }
    this._dsCountEl.textContent = `Datasets (${this._datasets.length})`;
    clearNode(this._dsListEl);
    const q = this._datasetSearch.trim().toLowerCase();
    const filtered = this._datasets.filter(
      (d) =>
        !q ||
        (d.name || "").toLowerCase().includes(q) ||
        (d.id || "").toLowerCase().includes(q)
    );
    if (filtered.length === 0) {
      this._dsListEl.appendChild(
        el(
          "div",
          "jp-Clowder-listItem jp-Clowder-muted",
          this._datasets.length === 0
            ? "Click 'Connect & List Datasets' above or enter a Dataset ID below."
            : "No datasets match the filter."
        )
      );
      return;
    }
    for (const ds of filtered) {
      const row = el(
        "div",
        `jp-Clowder-listItem${this._selectedDatasetId === ds.id ? " is-selected" : ""}`
      );
      const left = el("div");
      left.appendChild(el("div", "", ds.name || "(untitled)"));
      left.appendChild(el("div", "jp-Clowder-mono jp-Clowder-muted", ds.id));
      row.appendChild(left);
      row.addEventListener("click", () => void this.selectDataset(ds.id));
      this._dsListEl.appendChild(row);
    }
  }

  _renderFileList() {
    if (!this._fileListEl || !this._fileCountEl) {
      return;
    }
    this._fileCountEl.textContent = this._selectedDatasetId
      ? `Files in ${this._selectedDatasetId} (${this._datasetFiles.length})`
      : "Dataset files";
    clearNode(this._fileListEl);
    if (this._datasetFiles.length === 0) {
      this._fileListEl.appendChild(
        el("div", "jp-Clowder-listItem jp-Clowder-muted", "Select a dataset to preview its files.")
      );
      return;
    }
    for (const f of this._datasetFiles) {
      const row = el("div", "jp-Clowder-listItem");
      row.appendChild(el("span", "jp-Clowder-mono", f.rel_path));
      const meta = f.version_num
        ? `v${f.version_num} · ${formatBytes(f.size)}`
        : formatBytes(f.size);
      row.appendChild(el("span", "jp-Clowder-muted", meta));
      this._fileListEl.appendChild(row);
    }
  }

  _buildPullTab() {
    const card = el("div", "jp-Clowder-card");

    // Filters row — search input updates only _dsListEl so typing never loses focus.
    const filterRow = el("div", "jp-Clowder-row");
    const searchInput = el("input", "jp-Clowder-input");
    searchInput.placeholder = "Filter datasets by name or ID...";
    searchInput.value = this._datasetSearch;
    searchInput.addEventListener("input", () => {
      this._datasetSearch = searchInput.value;
      this._renderDatasetList();
    });
    filterRow.appendChild(searchInput);

    this._v1FiltersEl = el("div", "jp-Clowder-row");
    filterRow.appendChild(this._v1FiltersEl);
    this._renderV1Filters();

    const reloadDsBtn = el("button", "jp-Clowder-btn", "Refresh Datasets");
    reloadDsBtn.addEventListener("click", () => void this.loadDatasets());
    filterRow.appendChild(reloadDsBtn);
    card.appendChild(filterRow);

    // Split view: Datasets | Files
    const split = el("div", "jp-Clowder-split");

    const dsPane = el("div");
    this._dsCountEl = el("div", "jp-Clowder-muted");
    this._dsListEl = el("div", "jp-Clowder-list");
    dsPane.appendChild(this._dsCountEl);
    dsPane.appendChild(this._dsListEl);
    split.appendChild(dsPane);

    const filePane = el("div");
    this._fileCountEl = el("div", "jp-Clowder-muted");
    this._fileListEl = el("div", "jp-Clowder-list");
    filePane.appendChild(this._fileCountEl);
    filePane.appendChild(this._fileListEl);
    split.appendChild(filePane);
    card.appendChild(split);

    this._renderDatasetList();
    this._renderFileList();

    // Pull options form
    const formRow = el("div", "jp-Clowder-row");

    const dsField = el("div", "jp-Clowder-field");
    dsField.appendChild(el("label", "", "Dataset ID"));
    this._pullDsInputEl = el("input", "jp-Clowder-input jp-Clowder-mono");
    this._pullDsInputEl.value = this._selectedDatasetId;
    this._pullDsInputEl.placeholder = "Dataset ID";
    this._pullDsInputEl.addEventListener("input", () => {
      this._selectedDatasetId = this._pullDsInputEl.value;
    });
    dsField.appendChild(this._pullDsInputEl);
    formRow.appendChild(dsField);

    const destField = el("div", "jp-Clowder-field");
    destField.appendChild(el("label", "", "Workspace destination (relative)"));
    this._pullDestInputEl = el("input", "jp-Clowder-input jp-Clowder-mono");
    this._pullDestInputEl.value = this._pullDest;
    this._pullDestInputEl.placeholder = "e.g. data/my-dataset";
    this._pullDestInputEl.addEventListener("input", () => {
      this._pullDest = this._pullDestInputEl.value;
    });
    destField.appendChild(this._pullDestInputEl);
    formRow.appendChild(destField);

    const folderField = el("div", "jp-Clowder-field");
    folderField.appendChild(el("label", "", "Subfolder filter (optional)"));
    const folderInput = el("input", "jp-Clowder-input jp-Clowder-mono");
    folderInput.value = this._pullFolder;
    folderInput.placeholder = "e.g. raw/ch1";
    folderInput.addEventListener("input", () => {
      this._pullFolder = folderInput.value;
    });
    folderField.appendChild(folderInput);
    formRow.appendChild(folderField);

    card.appendChild(formRow);

    const checks = el("div", "jp-Clowder-checkboxes");
    for (const [key, label] of [
      ["_pullExtractZarr", "Extract OME-Zarr (.zarr.zip / .ozx)"],
      ["_pullMetadata", "Export metadata sidecars"],
      ["_pullOverwrite", "Overwrite existing local files"],
      ["_pullDisambiguate", "Disambiguate duplicate filenames"],
      ["_pullDryRun", "Dry run"],
    ]) {
      const wrap = el("label", "jp-Clowder-checkbox");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = Boolean(this[key]);
      cb.addEventListener("change", () => {
        this[key] = cb.checked;
      });
      wrap.appendChild(cb);
      wrap.appendChild(el("span", "", label));
      checks.appendChild(wrap);
    }
    card.appendChild(checks);

    const actions = el("div", "jp-Clowder-row");
    this._pullBtnEl = el("button", "jp-Clowder-btn jp-Clowder-btnPrimary", "Pull Dataset to Workspace");
    this._pullBtnEl.addEventListener("click", () => void this.startPull());
    actions.appendChild(this._pullBtnEl);
    card.appendChild(actions);

    this._tabBodyEl.appendChild(card);
  }

  _buildPushTab() {
    const card = el("div", "jp-Clowder-card");
    const ver = this._detectedVersion();
    this._syncVersionConstraints();

    const srcRow = el("div", "jp-Clowder-row");
    const srcField = el("div", "jp-Clowder-field");
    srcField.appendChild(el("label", "", "Local workspace file or folder (relative)"));
    const srcInput = el("input", "jp-Clowder-input jp-Clowder-mono");
    srcInput.value = this._pushSource;
    srcInput.placeholder = "e.g. results/sample.ome.zarr";
    srcInput.addEventListener("input", () => {
      this._pushSource = srcInput.value;
    });
    srcField.appendChild(srcInput);
    srcRow.appendChild(srcField);

    const pickField = el("div", "jp-Clowder-field");
    pickField.appendChild(el("label", "", "Quick pick from workspace root"));
    const pickSel = el("select", "jp-Clowder-select");
    pickSel.addEventListener("change", () => {
      if (pickSel.value) {
        this._pushSource = pickSel.value;
        srcInput.value = pickSel.value;
      }
    });
    this._pushQuickPickEl = pickSel;
    this._renderWorkspaceQuickPick();
    pickField.appendChild(pickSel);
    srcRow.appendChild(pickField);
    card.appendChild(srcRow);

    // Target dataset mode
    const modeRow = el("div", "jp-Clowder-row");
    const modeField = el("div", "jp-Clowder-field");
    modeField.appendChild(el("label", "", "Target"));
    const modeSel = el("select", "jp-Clowder-select");
    for (const [val, text] of [
      ["existing", "Existing Clowder Dataset"],
      ["create", "Create New Dataset"],
    ]) {
      const opt = el("option", "", text);
      opt.value = val;
      if (this._pushTargetMode === val) {
        opt.selected = true;
      }
      modeSel.appendChild(opt);
    }
    modeSel.addEventListener("change", () => {
      this._pushTargetMode = modeSel.value;
      this._renderActiveTab();
    });
    modeField.appendChild(modeSel);
    modeRow.appendChild(modeField);

    if (this._pushTargetMode === "existing") {
      const dsField = el("div", "jp-Clowder-field");
      dsField.appendChild(el("label", "", "Target Dataset ID"));
      const dsInput = el("input", "jp-Clowder-input jp-Clowder-mono");
      dsInput.value = this._pushDatasetId;
      dsInput.placeholder = "Dataset ID";
      dsInput.addEventListener("input", () => {
        this._pushDatasetId = dsInput.value;
      });
      dsField.appendChild(dsInput);
      modeRow.appendChild(dsField);
    } else {
      const nameField = el("div", "jp-Clowder-field");
      nameField.appendChild(el("label", "", "New Dataset Name"));
      const nameInput = el("input", "jp-Clowder-input");
      nameInput.value = this._pushNewName;
      nameInput.placeholder = "e.g. Confocal Analysis 2026";
      nameInput.addEventListener("input", () => {
        this._pushNewName = nameInput.value;
      });
      nameField.appendChild(nameInput);
      modeRow.appendChild(nameField);

      const descField = el("div", "jp-Clowder-field");
      descField.appendChild(el("label", "", "Description (optional)"));
      const descInput = el("input", "jp-Clowder-input");
      descInput.value = this._pushNewDesc;
      descInput.addEventListener("input", () => {
        this._pushNewDesc = descInput.value;
      });
      descField.appendChild(descInput);
      modeRow.appendChild(descField);

      if (ver !== "1") {
        const licField = el("div", "jp-Clowder-field");
        licField.appendChild(el("label", "", "Clowder v2 License ID (default: CC BY)"));
        const licInput = el("input", "jp-Clowder-input");
        licInput.value = this._pushLicenseId;
        licInput.placeholder = "CC BY";
        licInput.addEventListener("input", () => {
          this._pushLicenseId = licInput.value;
        });
        licField.appendChild(licInput);
        modeRow.appendChild(licField);
      }
    }
    card.appendChild(modeRow);

    const optRow = el("div", "jp-Clowder-row");
    const rfField = el("div", "jp-Clowder-field");
    rfField.appendChild(el("label", "", "Remote subfolder inside dataset (optional)"));
    const rfInput = el("input", "jp-Clowder-input jp-Clowder-mono");
    rfInput.value = this._pushRemoteFolder;
    rfInput.placeholder = "e.g. processed/v1";
    rfInput.addEventListener("input", () => {
      this._pushRemoteFolder = rfInput.value;
    });
    rfField.appendChild(rfInput);
    optRow.appendChild(rfField);

    const cfField = el("div", "jp-Clowder-field");
    cfField.appendChild(el("label", "", "On remote filename conflict"));
    const cfSel = el("select", "jp-Clowder-select");
    const policies = [
      ["skip", "Skip existing (default)", false],
      ["version", "Create new file version (Clowder v2 only)", ver === "1"],
      ["duplicate", "Upload duplicate copy", false],
    ];
    for (const [val, text, disabled] of policies) {
      const opt = el("option", "", text);
      opt.value = val;
      opt.disabled = disabled;
      if (this._pushConflict === val) {
        opt.selected = true;
      }
      cfSel.appendChild(opt);
    }
    cfSel.addEventListener("change", () => {
      this._pushConflict = cfSel.value;
    });
    cfField.appendChild(cfSel);
    optRow.appendChild(cfField);
    card.appendChild(optRow);

    const checks = el("div", "jp-Clowder-checkboxes");
    const pushCheckItems = [
      ["_pushArchiveZarr", "Archive OME-Zarr folders as .zarr.zip", false],
      ["_pushNoExtract", "Suppress Clowder v1 extractors (--no-extract)", ver === "2"],
      ["_pushDryRun", "Dry run", false],
    ];
    for (const [key, label, disabled] of pushCheckItems) {
      const wrap = el("label", "jp-Clowder-checkbox");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = Boolean(this[key]);
      cb.disabled = disabled;
      cb.addEventListener("change", () => {
        this[key] = cb.checked;
      });
      wrap.appendChild(cb);
      wrap.appendChild(el("span", "", label));
      checks.appendChild(wrap);
    }
    card.appendChild(checks);

    const actions = el("div", "jp-Clowder-row");
    this._pushBtnEl = el("button", "jp-Clowder-btn jp-Clowder-btnPrimary", "Push to Clowder");
    this._pushBtnEl.addEventListener("click", () => void this.startPush());
    actions.appendChild(this._pushBtnEl);
    card.appendChild(actions);

    this._tabBodyEl.appendChild(card);
  }

  _renderWorkspaceQuickPick() {
    if (!this._pushQuickPickEl) {
      return;
    }
    clearNode(this._pushQuickPickEl);
    const blank = el(
      "option",
      "",
      this._workspaceEntries.length > 0
        ? "Choose file or folder..."
        : "No files found in workspace root"
    );
    blank.value = "";
    this._pushQuickPickEl.appendChild(blank);
    for (const entry of this._workspaceEntries) {
      const opt = el("option", "", `${entry.type === "directory" ? "[dir] " : ""}${entry.path}`);
      opt.value = entry.path;
      this._pushQuickPickEl.appendChild(opt);
    }
  }

  _renderJobsCard() {
    if (!this._jobsCardEl) {
      return;
    }
    clearNode(this._jobsCardEl);
    const top = el("div", "jp-Clowder-row");
    top.appendChild(el("h2", "jp-Clowder-cardTitle", `Transfers (${this._jobs.length})`));
    const refBtn = el("button", "jp-Clowder-btn", "Refresh Transfers");
    refBtn.addEventListener("click", () => void this.refreshJobs());
    top.appendChild(refBtn);
    this._jobsCardEl.appendChild(top);

    if (this._jobs.length === 0) {
      this._jobsCardEl.appendChild(
        el("div", "jp-Clowder-muted", "No transfers started in this session.")
      );
      return;
    }

    for (const job of this._jobs) {
      const box = el("div", "jp-Clowder-job");
      const head = el("div", "jp-Clowder-row");
      head.appendChild(el("span", `jp-Clowder-badge is-${job.status}`, job.status));
      head.appendChild(
        el(
          "strong",
          "",
          `${job.operation.toUpperCase()}${job.dry_run ? " (dry-run)" : ""} · ${job.dataset}`
        )
      );
      head.appendChild(
        el(
          "span",
          "jp-Clowder-mono jp-Clowder-muted",
          `${job.local_rel_path} · ${job.elapsed_seconds}s`
        )
      );

      if (job.status === "running") {
        const cancelBtn = el("button", "jp-Clowder-btn jp-Clowder-btnDanger", "Cancel");
        cancelBtn.addEventListener("click", () => void this.cancelJob(job.job_id));
        head.appendChild(cancelBtn);
      }
      box.appendChild(head);

      if (job.summary && job.summary.counts) {
        const countsStr = Object.entries(job.summary.counts)
          .map(([k, v]) => `${k}=${v}`)
          .join(", ");
        box.appendChild(
          el(
            "div",
            "jp-Clowder-muted",
            `Summary: ${countsStr || "none"} (Clowder v${job.summary.api_version || "?"})`
          )
        );
      }
      if (job.error) {
        box.appendChild(el("div", "jp-Clowder-banner is-error", job.error));
      }
      if (job.summary && Array.isArray(job.summary.errors) && job.summary.errors.length > 0) {
        const ul = el("ul", "jp-Clowder-errorList");
        for (const item of job.summary.errors.slice(0, 10)) {
          ul.appendChild(
            el("li", "jp-Clowder-mono", `${item.rel_path || "?"}: ${item.error || "failed"}`)
          );
        }
        if (job.summary.errors.length > 10 || job.summary.errors_truncated) {
          ul.appendChild(
            el("li", "jp-Clowder-muted", `... and more errors (${job.summary.error_count || job.summary.errors.length} total)`)
          );
        }
        box.appendChild(ul);
      }
      if (job.summary && Array.isArray(job.summary.warnings) && job.summary.warnings.length > 0) {
        box.appendChild(
          el("div", "jp-Clowder-muted", `Warnings: ${job.summary.warnings.join(" | ")}`)
        );
      }

      if (job.status === "completed" && job.operation === "pull" && !job.dry_run) {
        const btns = el("div", "jp-Clowder-row");
        const openFolder = el("button", "jp-Clowder-btn", "Open in File Browser");
        openFolder.addEventListener("click", () => this._openInFileBrowser(job.local_rel_path));
        btns.appendChild(openFolder);

        for (const zpath of job.zarr_paths || []) {
          const ngBtn = el(
            "button",
            "jp-Clowder-btn jp-Clowder-btnPrimary",
            `Open ${zpath.split("/").pop()} in Neuroglancer`
          );
          ngBtn.addEventListener("click", () => this._openInNeuroglancer(zpath));
          btns.appendChild(ngBtn);
        }
        box.appendChild(btns);
      }

      this._jobsCardEl.appendChild(box);
    }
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
