from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from agent import app as app_module


STATIC_APP_JS = Path(__file__).resolve().parents[1] / "static" / "app.js"


def test_portal_has_one_entry_per_model_and_assembly():
    class Entries(HTMLParser):
        def __init__(self):
            super().__init__()
            self.hrefs = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "a" and "portal-option" in attrs.get("class", "").split():
                self.hrefs.append(attrs.get("href"))

    client = TestClient(app_module.app)
    entries = Entries()
    entries.feed(client.get("/").text)
    assert entries.hrefs == ["/omni", "/grok", "/seedance", "/minimax", "/assembly"]
    assert all(client.get(href).status_code == 200 for href in entries.hrefs)


def run_workspace_javascript(assertions):
    node = shutil.which("node")
    if not node:
        bundled = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node"
        node = str(bundled) if bundled.is_file() else None
    if not node:
        pytest.skip("Node.js is required for workspace interaction checks")
    harness = r"""
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");
const source = fs.readFileSync(process.argv[1], "utf8");
const bootstrap = source.indexOf('$("#refreshButton").addEventListener');
assert.ok(bootstrap > 0);
function workspace(line, pathname = "/omni") {
  const elements = new Map();
  const location = {href: `http://localhost:9995${pathname}?content_line=${line}`, search: `?content_line=${line}`, pathname};
  const context = vm.createContext({
    assert, URL, URLSearchParams,
    window: {AGENT_API_BASE: "/omni/api", location, history: {replaceState(_state, _title, url) {location.href = String(url);}}},
    document: {querySelector(selector) {if (!elements.has(selector)) elements.set(selector, {}); return elements.get(selector);}},
    confirm: () => true, alert: () => {},
  });
  vm.runInContext(source.slice(0, bootstrap), context);
  return context;
}
"""
    result = subprocess.run(
        [node, "-e", harness + assertions, str(STATIC_APP_JS)],
        text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_type_filter_updates_counts_clears_empty_preview_and_keeps_running_jobs():
    run_workspace_javascript(r"""
const context = workspace("hybrid");
vm.runInContext(`
  const hook = {md_path: "/hook.md", product_name: "P1", script_type: "混剪-钩子", segments: [{video_exists:true}], has_video:true, full_mode_complete:true};
  const archived = {...hook, md_path:"/archived.md", exported:true, media_cleaned:true, has_video:false, full_mode_complete:false};
  const cta = {...hook, md_path:"/cta.md", product_name:"P2", script_type:"混剪-CTA"};
  state.catalog = {scripts:[hook, archived, cta]};
  state.materialType = "混剪-钩子";
  assert.deepEqual(PROVIDERS.map(item => item.key), ["hybrid-omni", "hybrid-grok", "hybrid-seedance", "hybrid-minimax"]);
  assert.deepEqual(materialScopedScripts(state.catalog.scripts).map(item=>item.md_path), ["/hook.md", "/archived.md"]);
  assert.deepEqual(materialCatalogSummary(state.catalog.scripts), {products:1,scripts:2,segments:2,video_scripts:1,full_mode_completed_scripts:1,exported_scripts:1,cleaned_exported_scripts:1});
  assert.deepEqual(visibleCatalogScripts(state.catalog.scripts).map(item=>item.md_path), ["/hook.md"]);
  state.showArchived = true;
  assert.deepEqual(visibleCatalogScripts(state.catalog.scripts).map(item=>item.md_path), ["/archived.md"]);

  state.showArchived = false;
  state.catalog.scripts = [hook];
  state.selectedIndex = 0;
  state.selectedScriptPaths.add(hook.md_path);
  const running = {id:"keep-running",status:"running",script_paths:[hook.md_path]};
  state.jobs = [running];
  state.scriptTextCache.set(hook.md_path, "previous hook text");
  renderScriptPreview();
  assert.equal($("#scriptPreviewContent").textContent, "previous hook text");
  render = () => {
    ensureSelectedScriptVisible(state.catalog.scripts, visibleCatalogScripts(state.catalog.scripts));
    renderSegments();
    renderScriptPreview();
  };
  changeMaterialType("混剪-CTA");
  assert.equal(state.selectedIndex, -1);
  assert.equal(state.selectedScriptPaths.size, 0);
  assert.equal($("#scriptPreviewContent").textContent, "请选择脚本");
  assert.equal($("#selectedTitle").textContent, "片段状态");
  assert.equal(materialCatalogSummary(state.catalog.scripts).scripts, 0);
  assert.equal(state.jobs[0], running);
  assert.equal(running.status, "running");
  assert.equal(new URL(window.location.href).searchParams.get("material_type"), "混剪-CTA");
  changeMaterialType("../unexpected");
  assert.equal(state.materialType, "all");
`, context);
const pure = workspace("pure_ai");
vm.runInContext(`
  state.materialType = "混剪-CTA";
  const scripts = [{md_path:"/pure.md",script_type:""}];
  assert.deepEqual(PROVIDERS.map(item => item.key), ["omni", "grok", "seedance", "minimax"]);
  assert.deepEqual(materialScopedScripts(scripts), scripts);
`, pure);
vm.runInContext(`
  assert.equal(CONTENT_LINE, "hybrid");
  assert.equal(API_BASE, "/hybrid-omni/api");
`, workspace("pure_ai", "/hybrid-omni"));
""")


def test_bulk_actions_never_submit_hidden_other_type_selections():
    run_workspace_javascript(r"""
const context = workspace("hybrid");
vm.runInContext(`
  const hook = {md_path:"/hook.md",md_name:"hook.md",product_name:"P1",script_type:"混剪-钩子",reference_images:[{path:"/product.png"}],segments:[{video_exists:true}]};
  const cta = {...hook,md_path:"/cta.md",md_name:"cta.md",script_type:"混剪-CTA"};
  state.catalog = {scripts:[hook,cta]};
  state.config = {content_line:"hybrid",preserve_adapted_script_on_delete:true};
  state.materialType = "混剪-钩子";
  state.jobs = [{id:"existing",status:"running"}];
  setRunButtonsDisabled = () => {};
  selectedScriptConcurrency = () => 3;
  updateToolbarState = () => {};
  refreshAll = async () => {};
  const requests = [];
  api = async (path, options) => {requests.push({path,body:JSON.parse(options.body)});return {id:"new",exported:[],restored:[],deleted:[]};};
  function staleSelection() {state.selectedScriptPaths = new Set([hook.md_path,cta.md_path]);}
`, context);
const result = vm.runInContext(`(async () => {
  staleSelection(); await runStage("videos");
  staleSelection(); await exportSelectedCompleted();
  staleSelection(); await deleteSelectedScripts();
  hook.exported = cta.exported = true;
  state.showArchived = true;
  staleSelection(); await restoreSelectedArchived();
  staleSelection(); await deleteSelectedArchived();
  assert.deepEqual(requests.map(item=>item.path), ["/run","/export-completed","/scripts","/restore-exported","/archived-scripts"]);
  for (const request of requests) assert.deepEqual(request.body.script_paths,[hook.md_path]);
  assert.equal(state.jobs[0].status,"running");
})()`, context);
result.catch(error => {console.error(error);process.exitCode=1;});
""")
