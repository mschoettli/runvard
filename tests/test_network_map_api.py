import ipaddress
import threading

from fastapi.testclient import TestClient
import server
from modules import network_map
from modules.network_map import NetworkMap


def client(role=None):
    c = TestClient(server.app)
    if role: c.cookies.set(server.COOKIE_NAME, server.make_token('tester', 3600, role, account_salt=None))
    return c


def test_map_requires_login():
    assert client().get('/network-map', follow_redirects=False).status_code in (302,401)
    assert client().get('/api/network-map').status_code == 401


def test_readonly_can_view_but_cannot_scan_or_edit(monkeypatch,tmp_path):
    monkeypatch.setattr(server, 'NETWORK_MAP', NetworkMap(tmp_path), raising=False)
    c = client('readonly')
    assert c.get('/api/network-map').status_code == 200
    assert c.get('/network-map').status_code == 200
    for path in ('scan','device','settings','mesh'):
        assert c.post('/api/network-map/'+path,json={}).status_code == 403


def test_settings_and_bad_inputs(monkeypatch,tmp_path):
    monkeypatch.setattr(server, 'NETWORK_MAP', NetworkMap(tmp_path), raising=False)
    c = client('admin')
    assert c.post('/api/network-map/settings',json={'networks':['8.8.8.0/24']}).status_code == 400
    assert c.post('/api/network-map/settings',json={'networks':['192.168.1.0/24']}).status_code == 200
    assert c.post('/api/network-map/settings',data={'networks':'bad'}).status_code == 415
    assert c.post('/api/network-map/settings',json={},headers={'Origin':'https://evil.example'}).status_code == 403
    assert c.post('/api/network-map/device',json={'id':'missing'}).status_code == 400


def test_first_map_read_includes_local_devices_while_discovery_runs(monkeypatch, tmp_path):
    manager = NetworkMap(tmp_path)
    address = ipaddress.IPv4Interface('192.168.1.1/30')
    peer = {'ip':'192.168.1.2', 'mac':'02:00:00:00:01:02', 'dev':'eth0', 'status':'unknown'}
    probe_started, continue_scan = threading.Event(), threading.Event()

    def slow_probe(ip):
        probe_started.set()
        continue_scan.wait(timeout=5)
        return None

    monkeypatch.setattr(server, 'NETWORK_MAP', manager)
    monkeypatch.setattr(network_map, 'local_interfaces', lambda: {'eth0':[address]})
    monkeypatch.setattr(network_map, 'neighbor_observations', lambda *args: [peer])
    monkeypatch.setattr(network_map, 'local_gateway', lambda ips: None)
    monkeypatch.setattr(network_map, 'read_local_links', lambda *args: ([], {}, []))
    monkeypatch.setattr(network_map, 'probe', slow_probe)
    manager.start()
    try:
        assert probe_started.wait(timeout=3)
        response = client('readonly').get('/api/network-map')
        assert response.status_code == 200
        snapshot = response.json()
        assert snapshot['scanning'] and not snapshot['scan_at']
        assert not snapshot['can_edit'] and not snapshot['settings'].get('fritz_host')
        device, = snapshot['devices']
        assert (device['ip'], device['status'], device['neighbor_state']) == (peer['ip'], 'unknown', 'cached')
        assert snapshot['edges'] == []
    finally:
        continue_scan.set()
        manager.stop()
