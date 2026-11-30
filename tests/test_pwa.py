import re
import struct
import subprocess

from fastapi.testclient import TestClient

import server


def test_login_and_dashboard_share_installable_app_with_internal_pages():
    client = TestClient(server.app)
    login = client.get("/")
    assert login.url.path == "/login"
    link = re.search(r'<link rel="manifest" href="([^"]+)"', login.text)
    assert link, "The login page must advertise the app before sign-in"
    manifest_url = link[1]
    response = client.get(manifest_url)
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] in ("application/manifest+json", "application/json")
    manifest = response.json()
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == manifest["scope"] == manifest["id"] == "/"
    assert manifest["name"] == "Runvard"
    icons = {icon["sizes"]: icon for icon in manifest["icons"]}
    for size in (192, 512):
        icon = client.get(icons[f"{size}x{size}"]["src"])
        assert icon.headers["content-type"] == "image/png"
        assert struct.unpack(">II", icon.content[16:24]) == (size, size)

    client.cookies.set(server.COOKIE_NAME, server.make_token("tester", 3600, account_salt=None))
    for path in ("/", "/network-map", "/btop", "/vm-console?name=test", "/static/energy-info.html",
                 "/static/server-connection-guide.html"):
        page = client.get(path)
        assert page.status_code == 200
        assert page.url.path != "/login"
        assert f'<link rel="manifest" href="{manifest_url}"' in page.text, path


def test_standalone_detection_in_browser_and_installed_app():
    script = """
const assert = require('node:assert/strict');
global.window = {navigator: {}};
require('./static/pwa.js');
for (const [display, ios, installed] of [[false, undefined, false], [true, undefined, true], [false, true, true]]) {
  window.matchMedia = query => ({matches: query === '(display-mode: standalone)' && display});
  window.navigator.standalone = ios;
  assert.equal(window.isRunvardStandalone(), installed);
}
"""
    subprocess.run(["node", "-e", script], check=True)
