"""Local discovery and evidence-based LAN/Zigbee topology; no device control."""
import asyncio
import copy
import ipaddress
import json
import math
import socket
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit, urlencode

import psutil
import requests
import websockets
from modules.external_servers.storage import _atomic_json, SecretStore
from modules.network_map_fritz import read_topology, parse_topology
from modules.network_map_fritz import mac as normalize_mac
from modules.network_map_local import read_local_links

PRIVATE = [ipaddress.ip_network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')]


def private_ip(value):
    ip = ipaddress.ip_address(value)
    if ip.version != 4 or not any(ip in n for n in PRIVATE):
        raise ValueError('private_ipv4_required')
    return ip


def validate_network(value):
    net = ipaddress.ip_network(value, strict=False)
    if net.version != 4 or net.num_addresses > 256 or not any(net.subnet_of(n) for n in PRIVATE):
        raise ValueError('private_subnet_max_256')
    return net


def lan_scan_status(address, probed_hosts, *, when_probed):
    """Classify an address using the coverage of one completed scan."""
    if probed_hosts is None or not isinstance(address, str):
        return 'unknown'
    try:
        ip = ipaddress.IPv4Address(address)
    except ipaddress.AddressValueError:
        return 'unknown'
    if ip.is_unspecified:
        return 'unknown'
    return when_probed if str(ip) in probed_hosts else 'out_of_scope'


def zigbee_endpoint(value):
    url = urlsplit(value)
    if url.scheme not in ('http', 'https') or url.username or url.password or url.query or url.fragment:
        raise ValueError('invalid_zigbee_url')
    private_ip(url.hostname or '')
    if url.port is not None and not 1 <= url.port <= 65535:
        raise ValueError('invalid_zigbee_url')
    return value.rstrip('/')


def local_interfaces():
    """Keep the interface with each private prefix so neighbor evidence stays on-link."""
    result = defaultdict(list)
    stats = psutil.net_if_stats()
    for name, addresses in psutil.net_if_addrs().items():
        if name.startswith(('lo', 'docker', 'veth', 'virbr', 'br-', 'tun', 'tap', 'wg')):
            continue
        if not stats.get(name) or not stats[name].isup:
            continue
        for addr in addresses:
            if addr.family != socket.AF_INET or not addr.netmask:
                continue
            try:
                interface = ipaddress.IPv4Interface(f'{addr.address}/{addr.netmask}')
                if any(interface.network.subnet_of(n) for n in PRIVATE):
                    result[name].append(interface)
            except ValueError:
                continue
    return result


def _usable_address(ip, network):
    return ip in network and (network.prefixlen >= 31 or ip not in (network.network_address, network.broadcast_address))


def neighbor_observations(interfaces, scopes):
    """Read learned IPv4 neighbors on the selected LANs. The cache has no last-seen timestamp."""
    if not interfaces:
        return []
    try:
        rows = json.loads(subprocess.check_output(['ip', '-j', '-4', 'neigh', 'show'], timeout=3))
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    if not isinstance(rows, list):
        return []
    by_ip, ambiguous = {}, set()
    own_ips = {i.ip for addresses in interfaces.values() for i in addresses}
    for row in rows:
        if not isinstance(row, dict):
            continue
        dev = row.get('dev')
        mac = normalize_mac(row.get('lladdr'))
        states = row.get('state', [])
        if isinstance(states, str):
            states = [states]
        if not isinstance(dev, str) or dev not in interfaces or not mac or not isinstance(states, list):
            continue
        if mac == '00:00:00:00:00:00' or int(mac[:2], 16) & 1:
            continue
        if 'REACHABLE' in states:
            status = 'online'
        elif any(state in states for state in ('STALE', 'DELAY', 'PROBE')):
            status = 'unknown'
        else:
            continue
        try:
            ip = ipaddress.IPv4Address(row.get('dst', ''))
        except ipaddress.AddressValueError:
            continue
        if ip in own_ips or not any(_usable_address(ip, n) for n in scopes):
            continue
        if not any(_usable_address(ip, i.network) for i in interfaces[dev]):
            continue
        addr = str(ip)
        if addr in by_ip and (by_ip[addr]['dev'] != dev or by_ip[addr]['mac'] != mac):
            ambiguous.add(addr)
        by_ip[addr] = {'ip': addr, 'dev': dev, 'mac': mac, 'status': status}
    return [row for ip, row in by_ip.items() if ip not in ambiguous]


def local_gateway(probed_hosts):
    """Read the local IPv4 routing table. An empty string denotes competing exits."""
    try:
        routes = json.loads(subprocess.check_output(['ip', '-j', '-4', 'route', 'show', 'default'], timeout=3))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    exits = set()
    for route in routes:
        if route.get('dst') != 'default' or 'linkdown' in route.get('flags', []):
            continue
        for hop in route.get('nexthops') or [route]:
            if not {'dead', 'linkdown'}.intersection(hop.get('flags', [])):
                exits.add((hop.get('gateway'), hop.get('dev')))
    if not exits:
        return None
    if len(exits) > 1:
        return ''
    address, interface = exits.pop()
    return address if interface and address in probed_hosts else None


def probe(ip):
    """Small reachability probe; only explicit positive responses imply online."""
    alive = False
    try:
        alive = subprocess.run(['ping', '-n', '-c', '1', '-W', '1', ip],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        pass
    ports = []
    for port in (80, 443, 8080):
        try:
            with socket.create_connection((ip, port), timeout=.18):
                ports.append(port)
                alive = True
        except OSError:
            pass
    if not alive:
        return None
    device = {'ip': ip, 'name': ip, 'status': 'online', 'ports': ports, 'kind': 'device'}
    # AVM publishes its model without credentials. Never follow redirects off-host.
    with requests.Session() as session:
        session.trust_env = False
        try:
            with session.get(f'http://{ip}:49000/tr64desc.xml', timeout=(.4, 1), allow_redirects=False, stream=True) as response:
                if response.status_code == 200:
                    body = response.raw.read(180000)
                    root = ET.fromstring(body)
                    fields = {}
                    for e in root.iter():
                        fields.setdefault(e.tag.rsplit('}', 1)[-1], e.text)
                    device.update(name=fields.get('friendlyName') or ip,
                                  model=fields.get('modelName') or '',
                                  manufacturer=fields.get('manufacturer') or '', kind='router')
        except (requests.RequestException, ET.ParseError, OSError):
            pass
        if ports and not device.get('model'):
            port = next((p for p in ports if p != 443), None)
            if port:
                try:
                    with session.get(f'http://{ip}:{port}/', timeout=(.4, 1), allow_redirects=False, stream=True) as response:
                        body = response.raw.read(64000).decode('utf-8', 'replace')
                        if 'zigbee2mqtt' in body.lower():
                            device.update(name='Zigbee2MQTT', kind='bridge', zigbee_url=f'http://{ip}:{port}')
                except (requests.RequestException, OSError):
                    pass
    return device


class NetworkMap:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'network-map.json'
        self.secrets = SecretStore(Path(data_dir) / 'network-map-secrets')
        self.lock = threading.RLock()
        self.scan_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.mesh_request = threading.Event()
        self.thread = None
        self.zthread = None
        self.scanning = False
        self.connected = False
        self.error = ''
        self.zerror = ''
        self.fritz_error = ''
        self._fritz_revision = 0
        self._routing_gateway = None
        self._scan_revision = 0
        self._neighbor_states = {}
        self._local_media = {}
        self._local_links = []
        self.state = {'devices': {}, 'edges': [], 'settings': {'networks': [], 'zigbee_url': ''},
                      'scan_at': 0, 'mesh_at': 0, 'fritz_at': 0, 'fritz_gateway': None}
        try:
            value = json.loads(self.path.read_text())
            self.state.update({k: value[k] for k in self.state if k in value})
            for device in self.state['devices'].values():
                if device.get('_neighbor_only') and device.get('status') == 'online':
                    device['status'] = 'unknown'
            self._lan_identities(())
            self._update_gateway()
            archived = {key for key, device in self.state['devices'].items() if device.get('removed')}
            if archived:
                self.state['edges'] = [e for e in self.state['edges'] if e['origin'] != 'zigbee'
                                       or (e['source'] not in archived and e['target'] not in archived)]
        except (OSError, ValueError):
            pass

    def save(self):
        _atomic_json(self.path, self.state)

    def snapshot(self):
        with self.lock:
            result = copy.deepcopy(self.state)
            result.pop('fritz_gateway')
            archived = {key for key, device in result['devices'].items() if device.get('removed')}
            result['devices'] = [d for key, d in result['devices'].items() if key not in archived]
            if archived:
                result['edges'] = [edge for edge in result['edges']
                                   if edge['source'] not in archived and edge['target'] not in archived]
                for device in result['devices']:
                    if device.get('parent') in archived:
                        device.pop('parent')
            by_mac = {}
            for device in result['devices']:
                device.pop('_neighbor_only', None)
                address = normalize_mac(device.get('mac'))
                if not address or device.get('network') != 'lan':
                    continue
                by_mac[address] = device
                state = self._neighbor_states.get((device.get('ip'), address))
                if state:
                    device['neighbor_state'] = state
                if address in self._local_media:
                    device['detected_connection_type'] = self._local_media[address]
            for source, target, medium in self._local_links:
                a, b = by_mac.get(source), by_mac.get(target)
                if a and b and a is not b and b.get('parent') in (None, '', a['id']):
                    result['edges'].append({'source':a['id'], 'target':b['id'], 'origin':'local', 'type':medium})
            result.update(scanning=self.scanning, connected=self.connected, error=self.error, zigbee_error=self.zerror, fritz_error=self.fritz_error)
            result['settings']['fritz_password_saved'] = bool(self.secrets.get('fritz').get('password'))
            result['settings']['token_saved'] = bool(self.secrets.get('zigbee').get('token'))
            return result

    def configure(self, data):
        with self.lock:
            settings = dict(self.state['settings'])
            if 'networks' in data:
                if not isinstance(data['networks'], list) or len(data['networks']) > 4:
                    raise ValueError('private_subnet_max_256')
                settings['networks'] = [str(validate_network(n)) for n in data['networks']]
            if 'zigbee_url' in data:
                settings['zigbee_url'] = zigbee_endpoint(data['zigbee_url']) if data['zigbee_url'] else ''
            if 'fritz_host' in data:
                settings['fritz_host'] = str(private_ip(data['fritz_host'])) if data['fritz_host'] else ''
            if 'fritz_user' in data:
                if not isinstance(data['fritz_user'], str) or len(data['fritz_user']) > 160:
                    raise ValueError('invalid_request')
                settings['fritz_user'] = data['fritz_user']
            if data.get('fritz_password'):
                if not isinstance(data['fritz_password'], str) or len(data['fritz_password']) > 2048:
                    raise ValueError('invalid_request')
            if data.get('token'):
                if not isinstance(data['token'], str) or len(data['token']) > 2048:
                    raise ValueError('invalid_token')
            host_changed = settings.get('fritz_host') != self.state['settings'].get('fritz_host')
            if (host_changed or settings.get('fritz_user') != self.state['settings'].get('fritz_user')
                    or data.get('fritz_password') or data.get('clear_fritz_password')):
                self._fritz_revision += 1
                self.fritz_error = ''
            if data.get('fritz_password'):
                self.secrets.set('fritz', {'password':data['fritz_password']})
            if data.get('clear_fritz_password'):
                self.secrets.delete('fritz')
            if data.get('token'):
                self.secrets.set('zigbee', {'token': data['token']})
            if data.get('clear_token'):
                self.secrets.delete('zigbee')
            if host_changed:
                self.state['fritz_gateway'] = None
                self.state['fritz_at'] = 0
                self.state['edges'] = [e for e in self.state['edges'] if e['origin'] != 'fritz']
            if settings['networks'] != self.state['settings']['networks']:
                self._scan_revision += 1
                self._routing_gateway = None
                self._neighbor_states.clear()
                self._local_media.clear()
                self._local_links.clear()
            self.state['settings'] = settings
            self._update_gateway()
            self.save()

    def edit_device(self, identity, data):
        with self.lock:
            device = self.state['devices'].get(identity)
            if device is None or device.get('removed'):
                raise ValueError('device_missing')
            patch = {}
            for key in ('label', 'room', 'notes', 'parent'):
                if key in data:
                    if not isinstance(data[key], str) or len(data[key]) > (1000 if key == 'notes' else 160):
                        raise ValueError('invalid_device')
                    patch[key] = data[key].strip()
            if 'layout_group' in data:
                if data['layout_group'] not in ('gateway','lan','wlan','zigbee','unknown'):
                    raise ValueError('invalid_device')
                patch['layout_group'] = data['layout_group']
            if 'connection_type' in data:
                if data['connection_type'] not in ('lan','wlan','unknown'):
                    raise ValueError('invalid_device')
                patch['connection_type'] = data['connection_type']
            for key in ('x', 'y'):
                if key in data:
                    v = float(data[key])
                    limit = 1_000_000 if key == 'y' else 10_000
                    if not math.isfinite(v) or not 0 <= v <= limit:
                        raise ValueError('invalid_position')
                    patch[key] = v
            parent = patch.get('parent', device.get('parent', ''))
            if patch.get('parent') and self.state['devices'].get(parent, {}).get('removed'):
                raise ValueError('invalid_parent')
            seen = {identity}
            cursor = parent
            while cursor:
                if cursor in seen or cursor not in self.state['devices']:
                    raise ValueError('invalid_parent')
                seen.add(cursor)
                cursor = self.state['devices'][cursor].get('parent', '')
            device.update(patch)
            self.state['edges'] = [e for e in self.state['edges'] if not (e['origin'] == 'manual' and e['target'] == identity)]
            if parent:
                self.state['edges'].append({'source': parent, 'target': identity, 'origin': 'manual', **({'type':device['connection_type']} if device.get('connection_type') else {})})
            self.save()

    def _lan_identities(self, observations):
        """Index stable IDs and reconcile IP-only records only at unambiguous addresses."""
        devices = self.state['devices']
        stored = [d for d in devices.values() if d.get('network') == 'lan']
        ids_by_mac, ids_by_ip = {}, defaultdict(set)
        for item in [*stored, *observations]:
            address = (item.get('mac') or '').lower().replace('-', ':')
            if address:
                identity = ids_by_mac.setdefault(address, item.get('id') or 'lan:' + address)
                if item.get('ip'):
                    ids_by_ip[item['ip']].add(identity)

        aliases = {}
        for record in stored:
            candidates = ids_by_ip.get(record.get('ip'), ())
            if record.get('mac') or len(candidates) != 1:
                continue
            identity, = candidates
            if identity != record['id']:
                aliases[record['id']] = identity
                stable = devices.setdefault(identity, {})
                for key, value in record.items():
                    if stable.get(key) in (None, ''):
                        stable[key] = value
                stable['id'] = identity
                del devices[record['id']]

        if aliases:
            for device in devices.values():
                if device.get('parent') in aliases:
                    device['parent'] = aliases[device['parent']]
            # Collapsing a legacy duplicate can close a previously acyclic manual path.
            for identity in aliases.values():
                seen = {identity}
                parent = devices[identity].get('parent')
                while parent:
                    if parent in seen:
                        devices[identity].pop('parent', None)
                        break
                    seen.add(parent)
                    parent = devices.get(parent, {}).get('parent')
            edges, unique = [], set()
            for edge in self.state['edges']:
                source = aliases.get(edge['source'], edge['source'])
                target = aliases.get(edge['target'], edge['target'])
                key = (source, target, edge['origin'])
                if source == target or key in unique:
                    continue
                if edge['origin'] == 'manual' and devices.get(target, {}).get('parent') != source:
                    continue
                unique.add(key)
                edges.append(dict(edge, source=source, target=target))
            self.state['edges'] = edges
        return ids_by_mac, ids_by_ip

    def _update_gateway(self):
        devices = self.state['devices']
        fritz = self.state['fritz_gateway'] or {}
        confirmed = devices.get(fritz.get('id'))
        if confirmed and confirmed.get('ip') != fritz.get('ip'):
            confirmed = None
        if self._routing_gateway is not None:
            matches = [d for d in devices.values() if d.get('network') == 'lan' and d.get('ip')
                       and d['ip'] == self._routing_gateway]
            if len(matches) == 1 and (matches[0].get('status') == 'online' or matches[0] is confirmed):
                confirmed = matches[0]
            else:
                confirmed = None
        for device in devices.values():
            if device is confirmed:
                device['gateway'] = True
            else:
                device.pop('gateway', None)

    def ingest_fritz(self, report, hosts, gateway_ip, *, probed_hosts=None):
        with self.lock:
            devices, edges = parse_topology(report, hosts, self.state['devices'], gateway_ip)
            self._lan_identities(devices)
            gateways = [d for d in devices if d.get('gateway')]
            self.state['fritz_gateway'] = {'id': gateways[0]['id'], 'ip': gateway_ip} if len(gateways) == 1 else None
            manual = {d['id'] for d in self.state['devices'].values() if d.get('parent')}
            for item in devices:
                d = self.state['devices'].setdefault(item['id'], {})
                if item.get('ip') != d.get('ip'):
                    # The scan preceded this address assignment reported by FRITZ!.
                    item['status'] = lan_scan_status(item.get('ip'), probed_hosts, when_probed='unknown')
                elif 'status' in d:
                    item['status'] = d['status']
                if item['id'] in manual: item.pop('connection_type', None)
                d.update(item)
            self._update_gateway()
            self.state['edges'] = [e for e in self.state['edges'] if e['origin'] != 'fritz'] + [e for e in edges if e['target'] not in manual]
            self.state['fritz_at'] = time.time()
            self.fritz_error = ''
            self.save()

    def refresh_fritz(self, *, probed_hosts=None):
        with self.lock:
            settings = dict(self.state['settings'])
            if not settings.get('fritz_host'): return
            revision = self._fritz_revision
            try:
                password = self.secrets.get('fritz').get('password', '')
            except (OSError, ValueError):
                self.fritz_error = 'fritz_failed'
                return
        try:
            topology, hosts = read_topology(settings['fritz_host'], settings.get('fritz_user',''), password)
            with self.lock:
                if revision == self._fritz_revision:
                    self.ingest_fritz(topology, hosts, settings['fritz_host'], probed_hosts=probed_hosts)
        except Exception:
            with self.lock:
                if revision == self._fritz_revision:
                    self.fritz_error = 'fritz_failed'

    def merge_lan(self, found, *, probed_hosts=None, routing_gateway=None, completed=True):
        with self.lock:
            found = list(found)
            ids_by_mac, ids_by_ip = self._lan_identities(found)
            for d in self.state['devices'].values():
                if d.get('network') == 'lan' and probed_hosts is not None:
                    d['status'] = lan_scan_status(d.get('ip'), probed_hosts, when_probed='offline')
            for observation in found:
                item = dict(observation)
                neighbor_only = item.pop('_neighbor_only', False)
                address = (item.pop('mac', '') or '').lower().replace('-', ':')
                if address:
                    identity = ids_by_mac[address]
                    item['mac'] = address
                elif item.get('id'):
                    identity = item['id']
                else:
                    ip = item['ip']
                    candidates = ids_by_ip.get(ip, ())
                    if len(candidates) > 1:
                        # A reply at a reused DHCP address cannot identify its sender.
                        for identity in candidates:
                            if identity in self.state['devices']:
                                self.state['devices'][identity]['status'] = 'unknown'
                        continue
                    identity = next(iter(candidates), 'lan:' + ip)
                d = self.state['devices'].setdefault(identity, {})
                if item.get('status') == 'unknown':
                    # A stale mapping identifies a known neighbor, but does not confirm
                    # when it was reachable or supersede a fresher address for the MAC.
                    if d.get('ip') and d['ip'] != item['ip']:
                        continue
                    d.update(item, id=identity, network='lan')
                    continue
                if item.get('name') == item.get('ip') and d.get('name') and d['name'] != d.get('ip'):
                    item.pop('name', None)
                d.update(item, id=identity, network='lan', last_seen=time.time(), status='online')
                if neighbor_only:
                    d['_neighbor_only'] = True
                else:
                    d.pop('_neighbor_only', None)
            if completed:
                self.state['scan_at'] = time.time()
            self._routing_gateway = routing_gateway
            self._update_gateway()
            self.save()

    def _publish_local(self, interfaces, scopes, found, hosts, revision, *, completed):
        neighbors = neighbor_observations(interfaces, scopes)
        # An interface can own multiple addresses. Prefer a scoped primary address
        # for its map card, while retaining the interface for adjacent peer evidence.
        local = {dev: sorted(addrs, key=lambda i: not any(_usable_address(i.ip, n) for n in scopes))
                 for dev, addrs in interfaces.items()}
        local_hosts, media, links = read_local_links(local, neighbors)
        observations = {r['ip']: {'ip':r['ip'], 'mac':r['mac'], 'status':r['status'], '_neighbor_only':True}
                        for r in neighbors}
        for item in local_hosts:
            if any(_usable_address(ipaddress.IPv4Address(item['ip']), n) for n in scopes):
                observations[item['ip']] = dict(item)
        replies = []
        for item in found:
            previous = observations.get(item['ip'], {})
            if previous.get('status') == 'unknown':
                # A reply confirms the IP but not the owner of an old ARP entry.
                # Reconcile this as a separate observation using the DHCP ambiguity checks.
                replies.append(item)
            else:
                observations[item['ip']] = {**previous, **item, 'status':'online'}
                observations[item['ip']].pop('_neighbor_only', None)
        gateway = local_gateway(hosts | observations.keys())
        seen_macs = {row['mac'] for row in observations.values() if row.get('mac')}
        with self.lock:
            if self._scan_revision != revision:
                return False
            self._local_media = {key:value for key,value in media.items() if key in seen_macs}
            self._local_links = [(a,b,medium) for a,b,medium in links if a in seen_macs and b in seen_macs]
            self._neighbor_states = {(r['ip'], r['mac']): 'reachable' if r['status'] == 'online' else 'cached'
                                     for r in neighbors}
            # Process stale aliases before current observations for the same MAC.
            devices = sorted([*observations.values(), *replies], key=lambda d: (
                d.get('status') != 'unknown', d['ip'] == gateway))
            self.merge_lan(devices, probed_hosts=hosts if completed else None,
                           routing_gateway=gateway, completed=completed)
            return True

    def scan(self):
        if not self.scan_lock.acquire(blocking=False):
            return False
        self.scanning = True
        try:
            with self.lock:
                configured = self.state['settings']['networks']
                revision = self._scan_revision
            interfaces = local_interfaces()
            if configured:
                scopes = [validate_network(n) for n in configured]
                interfaces = {dev: [i for i in addresses if any(i.network.overlaps(n) for n in scopes)]
                              for dev, addresses in interfaces.items()}
                interfaces = {dev: addresses for dev, addresses in interfaces.items() if addresses}
                active = scopes
            else:
                scopes = sorted({i.network for addresses in interfaces.values() for i in addresses})
                active = [n for n in scopes if n.num_addresses <= 256][:4]
            if not scopes:
                raise ValueError('no_supported_network')
            hosts = {str(ip) for n in active for ip in n.hosts()}
            if not self._publish_local(interfaces, scopes, [], hosts, revision, completed=not hosts):
                return False
            found = []
            if hosts:
                with ThreadPoolExecutor(max_workers=24) as pool:
                    for item in pool.map(probe, hosts):
                        if item: found.append(item)
                if not self._publish_local(interfaces, scopes, found, hosts, revision, completed=True):
                    return False
            self.refresh_fritz(probed_hosts=hosts)
            self.error = ''
            return True
        except Exception:
            self.error = 'scan_failed'
            return False
        finally:
            self.scanning = False
            self.scan_lock.release()

    def request_scan(self):
        if self.scanning: return False
        threading.Thread(target=self.scan, daemon=True).start()
        return True

    def ingest_zigbee(self, topic, payload):
        with self.lock:
            devices = self.state['devices']
            if topic == 'bridge/devices' and isinstance(payload, list):
                active = set()
                for item in payload[:2000]:
                    if not isinstance(item, dict) or not item.get('ieee_address'): continue
                    identity = 'zigbee:' + str(item['ieee_address'])
                    active.add(identity)
                    d = devices.setdefault(identity, {})
                    if d.get('removed'):
                        d['status'] = 'unknown'
                    definition = item.get('definition') or {}
                    d.update(id=identity, network='zigbee', name=item.get('friendly_name') or item['ieee_address'],
                             ieee=item['ieee_address'], kind=item.get('type', 'EndDevice'),
                             model=definition.get('model', ''), manufacturer=definition.get('vendor', ''),
                             power_source=item.get('power_source', ''), removed=False)
                    d.setdefault('status', 'unknown')
                if len(active) == len(payload):
                    for d in devices.values():
                        if d.get('network') == 'zigbee' and d['id'] not in active:
                            d.update(removed=True, status='offline')
                    self.state['edges'] = [e for e in self.state['edges'] if e['origin'] != 'zigbee'
                                           or (e['source'] in active and e['target'] in active)]
            elif topic == 'bridge/response/networkmap' and isinstance(payload, dict):
                graph = (payload.get('data') or {}).get('value')
                if payload.get('status') != 'ok' or not isinstance(graph, dict) or not isinstance(graph.get('links'), list):
                    self.zerror = 'mesh_failed'
                    return
                edges = []
                for link in graph['links'][:10000]:
                    if not isinstance(link, dict):
                        self.zerror = 'mesh_failed'
                        return
                    def address(value):
                        return value.get('ieeeAddr', '') if isinstance(value, dict) else str(value)
                    source, target = 'zigbee:' + address(link.get('source')), 'zigbee:' + address(link.get('target'))
                    if (source != target and source in devices and target in devices and
                            not devices[source].get('removed') and not devices[target].get('removed')):
                        edges.append({'source': source, 'target': target, 'origin': 'zigbee', 'lqi': link.get('linkquality')})
                self.state['edges'] = [e for e in self.state['edges'] if e['origin'] != 'zigbee'] + edges
                self.state['mesh_at'] = time.time()
                self.zerror = ''
            else:
                availability = topic.endswith('/availability')
                name = topic[:-13] if availability else topic
                for d in devices.values():
                    if d.get('network') != 'zigbee' or d.get('removed') or d.get('name') != name: continue
                    if availability:
                        value = payload.get('state') if isinstance(payload, dict) else payload
                        if value in ('online', 'offline'): d['status'] = value
                    elif isinstance(payload, dict):
                        for key in ('battery', 'linkquality'):
                            if isinstance(payload.get(key), (int, float)): d[key] = payload[key]
                        d['last_seen'] = time.time()
            self.save()

    async def zigbee_session(self, endpoint):
        url = urlsplit(zigbee_endpoint(endpoint))
        token = self.secrets.get('zigbee').get('token', '')
        address = ('wss' if url.scheme == 'https' else 'ws') + '://' + url.netloc + url.path.rstrip('/') + '/api'
        if token: address += '?' + urlencode({'token': token})
        async with websockets.connect(address, open_timeout=5, close_timeout=2, max_size=4*1024*1024) as ws:
            self.connected = True
            self.zerror = ''
            while not self.stop_event.is_set():
                with self.lock:
                    if self.state['settings']['zigbee_url'] != endpoint: break
                if self.mesh_request.is_set():
                    self.mesh_request.clear()
                    await ws.send(json.dumps({'topic': 'bridge/request/networkmap', 'payload': {'type': 'raw', 'routes': True}}))
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1)
                    message = json.loads(raw)
                    if isinstance(message, dict): self.ingest_zigbee(message.get('topic', ''), message.get('payload'))
                except asyncio.TimeoutError:
                    continue

    def start(self):
        if self.thread and self.thread.is_alive(): return
        self.stop_event.clear()
        def lan_loop():
            while not self.stop_event.is_set():
                self.scan()
                if self.stop_event.wait(300): break
        def zigbee_loop():
            while not self.stop_event.is_set():
                with self.lock: endpoint = self.state['settings']['zigbee_url']
                if endpoint:
                    try: asyncio.run(self.zigbee_session(endpoint))
                    except Exception: self.zerror = 'zigbee_failed'
                    finally: self.connected = False
                if self.stop_event.wait(5): break
        self.thread = threading.Thread(target=lan_loop, daemon=True)
        self.zthread = threading.Thread(target=zigbee_loop, daemon=True)
        self.thread.start()
        self.zthread.start()

    def stop(self):
        self.stop_event.set()
        for thread in (self.thread, self.zthread):
            if thread: thread.join(timeout=3)
