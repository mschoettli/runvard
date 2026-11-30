import re
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("standalone", [True, False])
def test_internal_pages_use_the_app_window_when_standalone(standalone):
    index = (Path(__file__).resolve().parents[1] / "static/index.html").read_text()
    handlers = re.findall(r'onclick="([^"]*\'(?:/network-map|/static/energy-info\.html)\'[^"]*)"', index)
    assert len(handlers) == 3  # Both network-map buttons and the energy guide.
    helpers = re.findall(r"^function (?:openRunvardPage|openBtop)\(.*?^\}", index, re.M | re.S)
    console = re.search(r"^window\.vmConsole=.*?^\};", index, re.M | re.S).group()
    guide = re.search(r'<a class="server-connection-guide-link"[^>]*>', index).group()
    script = f"""
const assert = require('node:assert/strict');
const window = globalThis;
const standalone = {str(standalone).lower()};
const opened = [], visited = [];
window.isRunvardStandalone = () => standalone;
window.location = {{assign(url) {{visited.push(url);}}}};
window.open = (url, target) => {{opened.push([url, target]); return {{focus() {{}}}};}};
function closeUserMenu() {{}}
{chr(10).join(helpers)}
{console}
{chr(10).join(handler + ';' for handler in handlers)}
openBtop();
vmConsole('debian server');
const paths = ['/network-map', '/network-map', '/static/energy-info.html', '/btop', '/vm-console?name=debian%20server'];
assert.deepEqual(visited, standalone ? paths : []);
assert.deepEqual(opened, standalone ? [] : paths.map((url, i) => [url, i === 4 ? 'runvard-vm-debian_server' : '_blank']));
const link = `{guide}`;
assert.equal((link.match(/target="([^"]+)"/) || [,'_self'])[1], standalone ? '_self' : '_blank');
assert.match(link, /rel="noopener noreferrer"/);
"""
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("blocked", [True, False])
def test_app_open_never_replaces_current_tab(blocked):
    index = (Path(__file__).resolve().parents[1] / "static/index.html").read_text()
    open_app = index.split("window.appOpen=", 1)[1].split("\n};", 1)[0]
    script = f"""
const assert = require('node:assert/strict');
const window = globalThis;
const opened = [], fallback = [], errors = [];
const newTab = {{opener: window}};
const location = {{hostname: 'server.test', assign: url => fallback.push(url)}};
window.location = location;
window.open = (url, target) => {{
  assert.equal(target, '_blank');
  opened.push(url);
  return {str(blocked).lower()} ? null : newTab;
}};
function toast(message, level) {{errors.push([message, level]);}}
window.appOpen = {open_app}\n}};
appOpen('jellyfin', 8096);
appOpen('compose:example', 8088);
appOpen('no-port', 0);
assert.deepEqual(opened, ['http://server.test:8096', 'http://server.test:8088']);
assert.deepEqual(fallback, []);
assert.deepEqual(errors, [['No port defined', 'error']]);
if (!{str(blocked).lower()}) assert.equal(newTab.opener, null);
"""
    subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)


def test_detail_actions_open_only_running_web_apps_in_a_new_tab():
    html = (Path(__file__).resolve().parents[1] / "static/index.html").read_text()
    helpers = [
        re.search(rf"function {name}\([^)]*\)\{{.*?^\}}", html, re.M | re.S).group()
        for name in ("appWebUrl", "appDetailActions", "appIsCompose")
    ]
    script = "\n".join(helpers) + r"""
const assert = require('node:assert/strict');
const location = {hostname:'server.test'};
const currentAuthStatus = {role:'admin'};
const esc = String, uiText = String, appUi = String;
function actions(app, pending) {
  return appDetailActions(app, pending, appWebUrl(app));
}
const web = {id:'portainer', installed:true, running:true, port:10443, web_scheme:'https'};
const link = actions(web).match(/<a\b[^>]*>/)[0];
assert.match(link, /href="https:\/\/server\.test:10443"/);
assert.match(link, /target="_blank"/);
assert.match(link, /rel="noopener noreferrer"/);
assert.doesNotMatch(link, /onclick/);
assert.equal(appWebUrl({...web, web_scheme:'http', port:8096}), 'http://server.test:8096');
assert.doesNotMatch(actions({...web, running:false}), /<a\b/);
assert.doesNotMatch(actions(web,'restart'), /<a\b/);
for (const [web_scheme, port] of [['',5432], ['http',0], ['https',65536], ['file',80]]) {
  assert.doesNotMatch(actions({...web, web_scheme, port}), /<a\b/);
}
currentAuthStatus.role = 'readonly';
assert.match(actions(web), /<a\b/);
assert.doesNotMatch(actions(web), /<button\b/);
"""
    subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)


def test_app_library_pins_compose_project_without_reading_its_source():
    html = (Path(__file__).resolve().parents[1] / "static/index.html").read_text()
    pin_app = html.split("window.appAddToDashboard=", 1)[1].split("\n};", 1)[0]
    is_compose = re.search(r"function appIsCompose\([^)]*\)\{.*?^\}", html, re.M | re.S).group()
    script = f"""
const assert = require('node:assert/strict');
const window = globalThis;
const app = {{id:'compose:demo', type:'compose', name:'Demo', icon:'⚙', port:8080}};
const appById = id => id === app.id ? app : undefined;
const api = async path => {{
  assert.equal(path, '/dashboard');
  return {{tiles:[]}};
}};
const requests = [], messages = [];
const post = async (path, data) => requests.push([path, data]);
const loadDashboard = () => {{}};
const uiText = String, toast = message => messages.push(message);
{is_compose}
window.appAddToDashboard={pin_app}
}};
(async () => {{
  await appAddToDashboard(app.id);
  assert.deepEqual(requests, [['/dashboard/add', {{
    tile_type:'compose', tile_id:app.id, name:app.name, icon:app.icon, port:app.port
  }}]], messages.join(', '));
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
