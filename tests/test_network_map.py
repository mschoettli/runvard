import importlib
import ipaddress
import json
import pytest


def api():
    return importlib.import_module('modules.network_map')


def test_scope_rejects_public_loopback_and_large_networks():
    for value in ['8.8.8.0/24', '127.0.0.0/24', '169.254.0.0/24', '10.0.0.0/8', '::1/128']:
        with pytest.raises(ValueError):
            api().validate_network(value)
    assert str(api().validate_network('192.168.178.0/24')) == '192.168.178.0/24'


def test_scan_preserves_names_positions_offline_devices_and_never_invents_edges(tmp_path):
    manager = api().NetworkMap(tmp_path)
    manager.merge_lan([{'id': 'lan:aa:bb', 'name': 'NAS', 'ip': '192.168.1.2', 'status': 'online'}])
    manager.edit_device('lan:aa:bb', {'label': 'Archive', 'room': 'Office', 'x': 20, 'y': 50})
    manager.merge_lan([], probed_hosts={'192.168.1.2'})
    snapshot = api().NetworkMap(tmp_path).snapshot()
    device = snapshot['devices'][0]
    assert device['label'] == 'Archive'
    assert device['x'] == 20
    assert device['status'] == 'offline'
    assert snapshot['edges'] == []


def test_scan_status_follows_probed_addresses_after_scope_changes(monkeypatch, tmp_path):
    manager = api().NetworkMap(tmp_path)
    previous_ip = '192.168.1.2'
    current_ip = '192.168.2.1'
    manager.merge_lan([{'ip': previous_ip}, {'ip': current_ip}])
    manager.edit_device('lan:' + previous_ip, {'label': 'Printer'})
    sensor = {'nodes': [{'uid': 'sensor', 'device_mac_address': 'aa:bb:cc:00:00:01'}]}
    manager.ingest_fritz(sensor, [], current_ip)
    manager = api().NetworkMap(tmp_path)
    previous_seen = manager.state['devices']['lan:' + previous_ip]['last_seen']

    responses = []
    monkeypatch.setattr(api(), 'probe', lambda ip: {'ip': ip} if ip in responses else None)
    monkeypatch.setattr(api(), 'neighbor_observations', lambda interfaces, scopes: [])
    monkeypatch.setattr(api(), 'read_local_links', lambda interfaces, peers: ([], {}, []))
    manager.configure({'networks': [current_ip + '/32']})
    assert manager.scan()
    devices = manager.state['devices']
    assert devices['lan:' + current_ip]['status'] == 'offline'
    previous = devices['lan:' + previous_ip]
    assert previous['status'] == 'out_of_scope'
    assert previous['last_seen'] == previous_seen
    assert previous['label'] == 'Printer'
    assert devices['lan:aa:bb:cc:00:00:01']['status'] == 'unknown'

    manager.configure({'networks': [previous_ip + '/32']})
    assert manager.scan()
    assert previous['status'] == 'offline'
    assert previous['last_seen'] == previous_seen
    responses.append(previous_ip)
    assert manager.scan()
    assert previous['status'] == 'online'
    assert devices['lan:' + current_ip]['status'] == 'out_of_scope'


def test_fritz_address_change_does_not_inherit_reachability(monkeypatch, tmp_path):
    manager = api().NetworkMap(tmp_path)
    ip, mac = '192.168.1.2', 'aa:bb:cc:00:00:01'
    manager.merge_lan([{'ip': ip, 'mac': mac}])
    report = {'nodes': [{'uid': 'sensor', 'device_mac_address': mac}]}
    manager.configure({'networks': [ip + '/32'], 'fritz_host': '192.168.1.1'})
    monkeypatch.setattr(api(), 'probe', lambda address: {'ip': address})
    monkeypatch.setattr(api(), 'neighbor_observations', lambda interfaces, scopes: [
        {'ip':ip, 'mac':mac, 'dev':'eth0', 'status':'online'}])
    monkeypatch.setattr(api(), 'read_local_links', lambda interfaces, peers: ([], {}, []))
    monkeypatch.setattr(api(), 'read_topology', lambda *args: (report, [{'mac': mac, 'ip': '192.168.2.2'}]))
    assert manager.scan()
    device, = manager.snapshot()['devices']
    assert device['ip'] == '192.168.2.2'
    assert device['status'] == 'out_of_scope'


def test_zigbee_devices_mesh_and_sleeping_sensor(tmp_path):
    manager = api().NetworkMap(tmp_path)
    manager.ingest_zigbee('bridge/devices', [
        {'ieee_address': '0x01', 'friendly_name': 'Coordinator', 'type': 'Coordinator'},
        {'ieee_address': '0x02', 'friendly_name': 'Socket', 'type': 'Router'},
        {'ieee_address': '0x03', 'friendly_name': 'Door', 'type': 'EndDevice', 'power_source': 'Battery'},
    ])
    manager.ingest_zigbee('Door', {'battery': 85, 'linkquality': 70})
    manager.ingest_zigbee('bridge/response/networkmap', {'status': 'ok', 'data': {'value': {'links': [
        {'source': {'ieeeAddr': '0x02'}, 'target': {'ieeeAddr': '0x03'}, 'linkquality': 70}
    ]}}})
    snap = manager.snapshot()
    assert len(snap['devices']) == 3
    sensor = next(d for d in snap['devices'] if d['name'] == 'Door')
    assert sensor['battery'] == 85
    assert sensor['status'] == 'unknown'
    assert snap['edges'][0]['source'] == 'zigbee:0x02'
    assert snap['edges'][0]['target'] == 'zigbee:0x03'
    assert snap['edges'][0]['origin'] == 'zigbee'
    assert snap['mesh_at'] > 0


def test_manual_link_validation_and_disconnect(tmp_path):
    m = api().NetworkMap(tmp_path)
    m.merge_lan([{'id': 'a', 'name': 'A'}, {'id': 'b', 'name': 'B'}])
    with pytest.raises(ValueError): m.edit_device('a', {'parent': 'missing'})
    with pytest.raises(ValueError): m.edit_device('a', {'parent': 'a'})
    m.edit_device('a', {'parent': 'b'})
    with pytest.raises(ValueError): m.edit_device('b', {'parent': 'a'})
    assert m.snapshot()['edges'][0]['origin'] == 'manual'
    m.edit_device('a', {'parent': ''})
    assert not m.snapshot()['edges']


def test_zigbee_endpoint_rejects_external_and_credentials(tmp_path):
    m = api().NetworkMap(tmp_path)
    for url in ['http://example.com:8080', 'http://8.8.8.8:8080', 'http://user:pass@192.168.1.3', 'file:///etc/passwd']:
        with pytest.raises(ValueError): m.configure({'zigbee_url': url})
    m.configure({'zigbee_url': 'http://192.168.1.3:8080', 'token': 'private-test-token'})
    assert 'private-test-token' not in str(m.snapshot())
    assert 'private-test-token' not in m.path.read_text()


def test_failed_scan_keeps_previous_snapshot(monkeypatch, tmp_path):
    m = api().NetworkMap(tmp_path)
    m.merge_lan([{'id':'nas','name':'NAS','ip':'192.168.1.2'}])
    previous = m.snapshot()
    monkeypatch.setattr(api(), 'local_interfaces', lambda: {})
    assert m.scan() is False
    assert m.snapshot()['devices'] == previous['devices']
    assert m.snapshot()['scan_at'] == previous['scan_at']
    assert not m.snapshot()['scanning']


def test_mac_promotion_preserves_manual_connection(tmp_path):
    m = api().NetworkMap(tmp_path)
    m.merge_lan([{'ip':'192.168.1.1','name':'Router'}, {'ip':'192.168.1.2','name':'NAS'}])
    m.edit_device('lan:192.168.1.2', {'parent':'lan:192.168.1.1','label':'Archive'})
    m.merge_lan([{'ip':'192.168.1.1','name':'Router','mac':'aa:bb'}, {'ip':'192.168.1.2','name':'NAS','mac':'cc:dd'}])
    assert len(m.snapshot()['devices']) == 2
    assert m.snapshot()['edges'] == [{'source':'lan:aa:bb','target':'lan:cc:dd','origin':'manual'}]
    assert next(d for d in m.snapshot()['devices'] if d['id']=='lan:cc:dd')['label']=='Archive'


def test_invalid_mesh_does_not_discard_last_successful_map(tmp_path):
    m = api().NetworkMap(tmp_path)
    m.state['mesh_at'] = 123
    m.state['edges'] = [{'source':'a','target':'b','origin':'zigbee'}]
    m.ingest_zigbee('bridge/response/networkmap',{'status':'error','error':'timeout'})
    assert m.snapshot()['mesh_at'] == 123
    assert len(m.snapshot()['edges']) == 1
    assert m.snapshot()['zigbee_error'] == 'mesh_failed'


def test_intermittent_mac_and_fritz_preserve_one_annotated_device(tmp_path):
    manager = api().NetworkMap(tmp_path)
    ip, mac = '192.168.1.22', '02:aa:bb:cc:dd:22'
    manager.merge_lan([{'ip': ip}])
    manager.edit_device('lan:' + ip, {'label': 'Printer', 'notes': 'Duplex', 'room': 'Office', 'x': 40})
    report = {'nodes': [{'uid': 'printer', 'device_mac_address': mac, 'device_name': 'Laser'}]}
    manager.ingest_fritz(report, [{'mac': mac, 'ip': ip}], '192.168.1.1')
    printer, = manager.snapshot()['devices']
    assert printer['id'] == 'lan:' + mac
    assert printer['status'] == 'online'
    for observation in ({'ip': ip, 'name': ip}, {'ip': ip, 'mac': mac, 'name': ip}):
        manager.merge_lan([observation], probed_hosts={ip})
        printer, = manager.snapshot()['devices']
        assert (printer['label'], printer['notes'], printer['room'], printer['x']) == ('Printer', 'Duplex', 'Office', 40)
        assert printer['name'] == 'Laser'
        assert printer['id'] == 'lan:' + mac
        assert printer['status'] == 'online'


def test_legacy_ip_duplicate_reconciles_annotations_and_manual_links_on_load(tmp_path):
    manager = api().NetworkMap(tmp_path)
    ip, mac = '192.168.1.22', '02:aa:bb:cc:dd:22'
    known, alias = 'lan:' + mac, 'lan:' + ip
    manager.merge_lan([{'ip': ip, 'mac': mac}, {'id': 'nas'}])
    manager.edit_device(known, {'notes': 'Serial 123', 'label': 'Printer'})
    manager.state['devices'][alias] = {'id': alias, 'network': 'lan', 'ip': ip, 'room': 'Office'}
    manager.edit_device('nas', {'parent': alias})
    restarted = api().NetworkMap(tmp_path).snapshot()
    assert {d['id'] for d in restarted['devices']} == {known, 'nas'}
    printer = next(d for d in restarted['devices'] if d['id'] == known)
    assert (printer['notes'], printer['label'], printer['room']) == ('Serial 123', 'Printer', 'Office')
    assert next(d['parent'] for d in restarted['devices'] if d['id'] == 'nas') == known
    assert restarted['edges'] == [{'origin': 'manual', 'source': known, 'target': 'nas'}]


def test_dhcp_reuse_keeps_known_devices_separate_on_unidentified_reply(tmp_path):
    manager = api().NetworkMap(tmp_path)
    ip = '192.168.1.22'
    old, new = '02:aa:bb:cc:dd:01', '02:aa:bb:cc:dd:02'
    manager.merge_lan([{'ip': ip, 'mac': old}], probed_hosts={ip})
    manager.edit_device('lan:' + old, {'label': 'Old device'})
    manager.merge_lan([{'ip': ip, 'mac': new}], probed_hosts={ip})
    manager.merge_lan([{'ip': ip}], probed_hosts={ip})
    devices = {d['id']: d for d in manager.snapshot()['devices']}
    assert set(devices) == {'lan:' + old, 'lan:' + new}
    assert devices['lan:' + old]['label'] == 'Old device'
    assert 'label' not in devices['lan:' + new]
    assert all(d['status'] == 'unknown' for d in devices.values())


def test_gateway_follows_passive_local_routing_only_for_unambiguous_known_devices(monkeypatch, tmp_path):
    manager = api().NetworkMap(tmp_path)
    first, second = '192.168.1.1', '192.168.1.2'
    manager.configure({'networks': ['192.168.1.0/30']})
    routes = [{'dst':'default', 'gateway':first, 'dev':'eth0'}]
    def route_table(args, **kwargs):
        assert args == ['ip', '-j', '-4', 'route', 'show', 'default']
        return json.dumps(routes).encode()
    monkeypatch.setattr(api().subprocess, 'check_output', route_table)
    monkeypatch.setattr(api(), 'probe', lambda address: {'ip': address})
    monkeypatch.setattr(api(), 'neighbor_observations', lambda interfaces, scopes: [])
    monkeypatch.setattr(api(), 'read_local_links', lambda interfaces, peers: ([], {}, []))
    def gateways():
        assert manager.scan()
        return [d['ip'] for d in manager.snapshot()['devices'] if d.get('gateway')]
    assert gateways() == [first]
    routes[0]['gateway'] = second
    assert gateways() == [second]
    routes[:] = [{'dst': 'default', 'nexthops': [
        {'gateway': first, 'dev': 'eth0'}, {'gateway': second, 'dev': 'eth1'},
    ]}]
    assert gateways() == []
    routes[:] = [{'dst':'default', 'gateway':'192.168.1.99', 'dev':'eth0'}]
    assert gateways() == []
    assert {d['ip'] for d in manager.snapshot()['devices']} == {first, second}
    assert manager.snapshot()['edges'] == []
    for suffix in ('01', '02'):
        mac = '02:aa:bb:cc:dd:' + suffix
        manager.merge_lan([{'ip': first, 'mac': mac}], probed_hosts={first}, routing_gateway=first)
    assert not any(d.get('gateway') for d in manager.snapshot()['devices'])


def test_fritz_gateway_requires_current_report_and_clears_stale_flags(tmp_path):
    manager = api().NetworkMap(tmp_path)
    first, second = '02:aa:bb:cc:dd:01', '02:aa:bb:cc:dd:02'
    report = {'nodes': [{'uid': 'one', 'device_mac_address': first, 'device_name': 'FRITZ!Box'},
                        {'uid': 'two', 'device_mac_address': second, 'device_name': 'FRITZ!Box'}]}
    router = '192.168.1.1'
    manager.configure({'fritz_host': router})
    def gateways():
        return [d['mac'] for d in manager.snapshot()['devices'] if d.get('gateway')]
    manager.ingest_fritz(report, [{'mac': first, 'ip': router}], router)
    assert gateways() == [first]
    manager.ingest_fritz(report, [{'mac': first, 'ip': '192.168.1.2'}, {'mac': second, 'ip': router}], router)
    assert gateways() == [second]
    manager.ingest_fritz(report, [], router)
    assert gateways() == []
    manager.ingest_fritz(report, [{'mac': second, 'ip': router}], router)
    manager.configure({'fritz_host': ''})
    assert gateways() == []


def test_zigbee_archive_hides_removed_sensors_and_expires_their_observed_links(tmp_path):
    manager = api().NetworkMap(tmp_path)
    coordinator = {'ieee_address': '0x01', 'friendly_name': 'Coordinator', 'type': 'Coordinator'}
    door = {'ieee_address': '0x02', 'friendly_name': 'Door'}
    manager.ingest_zigbee('bridge/devices', [coordinator, door])
    manager.edit_device('zigbee:0x02', {'notes': 'North door'})
    mesh = {'status': 'ok', 'data': {'value': {'links': [{'source':'0x01', 'target':'0x02', 'linkquality':84}]}}}
    manager.ingest_zigbee('bridge/response/networkmap', mesh)
    manager.ingest_zigbee('bridge/devices', [coordinator])
    manager = api().NetworkMap(tmp_path)
    manager.ingest_zigbee('bridge/response/networkmap', mesh)
    assert [d['id'] for d in manager.snapshot()['devices']] == ['zigbee:0x01']
    assert not manager.snapshot()['edges']
    manager.ingest_zigbee('bridge/devices', [coordinator, door])
    sensor = next(d for d in manager.snapshot()['devices'] if d['name'] == 'Door')
    assert sensor['notes'] == 'North door' and sensor['status'] == 'unknown'
    assert not manager.snapshot()['edges']


def test_partial_mesh_response_keeps_last_topology_and_legacy_rejoin_needs_fresh_link(tmp_path):
    manager = api().NetworkMap(tmp_path)
    active = [{'ieee_address': '0x01'}, {'ieee_address': '0x02'}]
    manager.ingest_zigbee('bridge/devices', active)
    manager.ingest_zigbee('bridge/response/networkmap', {'status': 'ok', 'data': {'value': {
        'links': [{'source': '0x01', 'target': '0x02', 'linkquality': 42}],
    }}})
    previous = manager.snapshot()
    manager.ingest_zigbee('bridge/response/networkmap', {'status': 'ok', 'data': {'value': {'nodes': []}}})
    assert manager.snapshot()['mesh_at'] == previous['mesh_at']
    assert manager.snapshot()['edges'] == previous['edges']
    manager.state['devices']['zigbee:0x02']['removed'] = True
    manager.save()
    restored = api().NetworkMap(tmp_path)
    restored.ingest_zigbee('bridge/devices', active)
    assert len(restored.snapshot()['devices']) == 2
    assert not restored.snapshot()['edges']


def test_zigbee_session_reads_devices_and_only_requests_mesh(monkeypatch, tmp_path):
    import asyncio
    import json
    m = api().NetworkMap(tmp_path)
    m.configure({'zigbee_url':'http://192.168.1.3:8080'})
    m.mesh_request.set()
    sent = []
    messages = [
        {'topic':'bridge/devices','payload':[{'ieee_address':'0x01','friendly_name':'Sensor','type':'EndDevice'}]},
        {'topic':'Sensor','payload':{'battery':90}},
    ]
    class Connection:
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def send(self,value): sent.append(json.loads(value))
        async def recv(self):
            message = messages.pop(0)
            if not messages: m.stop_event.set()
            return json.dumps(message)
    monkeypatch.setattr(api().websockets,'connect',lambda *args,**kwargs:Connection())
    asyncio.run(m.zigbee_session('http://192.168.1.3:8080'))
    assert m.snapshot()['devices'][0]['battery'] == 90
    assert sent == [{'topic':'bridge/request/networkmap','payload':{'type':'raw','routes':True}}]


def test_neighbor_reader_accepts_only_scoped_on_link_learned_unicast_entries(monkeypatch):
    interfaces = {'eth0': [ipaddress.IPv4Interface('192.168.1.1/24')],
                  'wlan0': [ipaddress.IPv4Interface('192.168.2.1/24')]}
    valid_mac = '02:00:00:00:00:02'
    def row(ip, state, **changes):
        return dict({'dst':'192.168.1.' + str(ip), 'lladdr':valid_mac, 'dev':'eth0', 'state':[state]}, **changes)
    entries = [row(2,'REACHABLE'), row(3,'STALE'), row(4,'DELAY'), row(5,'PROBE'), row(6,'FAILED'),
               row(7,'INCOMPLETE'), row(8,'PERMANENT'), row(9,'NOARP'), row(10,'STALE', dev='wlan0'),
               row(11,'STALE',dev='docker0'), row(12,'REACHABLE',lladdr='01:00:5e:00:00:01'),
               row(13,'STALE',lladdr='00:00:00:00:00:00'), row(14,'STALE'), row(0,'STALE'), row(255,'STALE'),
               row(14,'STALE',lladdr='02:00:00:00:00:ff'), row(15,'REACHABLE'), row(1,'REACHABLE'), row(22,'REACHABLE'),
               row(2,'REACHABLE',dst='fe80::1'), {'state':None}, None]
    def table(args, **kwargs):
        assert args == ['ip', '-j', '-4', 'neigh', 'show']
        return json.dumps(entries).encode()
    monkeypatch.setattr(api().subprocess, 'check_output', table)
    found = api().neighbor_observations(interfaces, [ipaddress.IPv4Network('192.168.1.0/28')])
    assert {r['ip']:r['status'] for r in found} == {
        '192.168.1.2':'online', '192.168.1.3':'unknown', '192.168.1.4':'unknown', '192.168.1.5':'unknown'}


def test_neighbor_inventory_is_visible_before_probe_and_stale_entries_do_not_refresh_last_seen(monkeypatch, tmp_path):
    service = api().NetworkMap(tmp_path)
    ip = '192.168.8.2'
    address = '02:00:00:00:00:02'
    service.configure({'networks':[ip + '/32']})
    iface = ipaddress.IPv4Interface('192.168.8.1/24')
    monkeypatch.setattr(api(), 'local_interfaces', lambda: {'eth0':[iface]})
    monkeypatch.setattr(api(), 'local_gateway', lambda hosts: None)
    neighbor = {'ip':ip,'mac':address,'dev':'eth0','status':'online'}
    monkeypatch.setattr(api(), 'neighbor_observations', lambda interfaces, scopes: [dict(neighbor)])
    monkeypatch.setattr(api(), 'read_local_links', lambda interfaces, peers: ([], {}, []))
    early = []
    def silent_probe(addr):
        assert addr == ip
        early.append(service.snapshot())
        return None
    monkeypatch.setattr(api(), 'probe', silent_probe)
    assert service.scan() and early[0]['scan_at'] == 0
    device, = early[0]['devices']
    assert (device['status'],device['neighbor_state']) == ('online','reachable')
    assert 'connection_type' not in device and not early[0]['edges']
    device, = service.snapshot()['devices']
    seen = device['last_seen']
    service.edit_device(device['id'], {'label':'Printer','room':'Office'})
    service = api().NetworkMap(tmp_path)
    restored, = service.snapshot()['devices']
    assert restored['status'] == 'unknown' and 'neighbor_state' not in restored
    neighbor['status'] = 'unknown'
    assert service.scan()
    cached, = service.snapshot()['devices']
    assert (cached['status'],cached['neighbor_state'],cached['last_seen']) == ('unknown','cached',seen)
    assert (cached['label'],cached['room']) == ('Printer','Office')
    neighbor.update(ip=ip,mac='02:00:00:00:00:03')
    monkeypatch.setattr(api(), 'probe', lambda addr: {'ip':addr})
    assert service.scan()
    devices = service.snapshot()['devices']
    assert len(devices) == 2 and all(d['status'] == 'unknown' for d in devices)
    assert 'last_seen' not in next(d for d in devices if d['mac'] == neighbor['mac'])


def test_passive_sources_preserve_scope_reconfiguration_and_multi_address_interfaces(monkeypatch, tmp_path):
    service = api().NetworkMap(tmp_path)
    server, peer = '192.168.9.10','192.168.9.11'
    server_mac, peer_mac = '02:00:00:00:09:10','02:00:00:00:09:11'
    addresses = [ipaddress.IPv4Interface('192.168.9.1/16'),ipaddress.IPv4Interface(server+'/16')]
    monkeypatch.setattr(api(), 'local_interfaces', lambda: {'eth0':addresses})
    monkeypatch.setattr(api(), 'local_gateway', lambda hosts: None)
    def inventory(interfaces, scopes):
        if not any(ipaddress.IPv4Address(peer) in scope for scope in scopes):
            return []
        return [{'ip':peer,'mac':peer_mac,'status':'online','dev':'eth0'}]
    def links(interfaces, neighbors):
        assert 'eth0' in interfaces
        return ([{'ip':str(interfaces['eth0'][0].ip), 'mac':server_mac}],
                {server_mac:'lan',peer_mac:'wlan'},[(server_mac,peer_mac,'wlan')])
    monkeypatch.setattr(api(), 'neighbor_observations', inventory)
    monkeypatch.setattr(api(), 'read_local_links', links)
    monkeypatch.setattr(api(), 'probe', lambda addr: pytest.fail('large automatic network was actively probed'))
    assert service.scan()
    service.configure({'networks':['192.168.9.10/31']})
    monkeypatch.setattr(api(), 'probe', lambda addr: None)
    assert service.scan()
    snap = service.snapshot()
    assert {d['ip'] for d in snap['devices']} == {server,peer}
    assert snap['edges'] == [{'source':'lan:'+server_mac,'target':'lan:'+peer_mac,'origin':'local','type':'wlan'}]
    service.configure({'networks':[peer+'/32']})
    assert not service.snapshot()['edges']
    assert service.scan()
    assert not service.snapshot()['edges']
    assert 'detected_connection_type' not in next(d for d in service.snapshot()['devices'] if d['mac']==server_mac)

    def change_scope(ip):
        service.configure({'networks':['192.168.20.1/32']})
        return {'ip':ip}
    monkeypatch.setattr(api(), 'probe', change_scope)
    before = service.snapshot()['scan_at']
    assert not service.scan()
    assert service.snapshot()['scan_at'] == before
    assert all('neighbor_state' not in d and 'detected_connection_type' not in d for d in service.snapshot()['devices'])


def test_large_topology_accepts_realistic_vertical_manual_positions(tmp_path):
    service = api().NetworkMap(tmp_path)
    service.merge_lan([{'id':'sensor'}])
    service.edit_device('sensor', {'x':22,'y':14800})
    assert api().NetworkMap(tmp_path).snapshot()['devices'][0]['y'] == 14800
    for field in ({'x':10001},{'y':-1},{'y':1000001},{'y':float('nan')}):
        with pytest.raises(ValueError):
            service.edit_device('sensor',field)
