"""Read link evidence local to the Runvard host. No network requests."""
import ctypes
import os
import re
import socket
import struct
import subprocess
from collections import defaultdict
from pathlib import Path

from modules.network_map_fritz import mac
from modules.network_map_lldp import wired_peers


SYS_NET = Path('/sys/class/net')


class _EthtoolCmd(ctypes.Structure):
    # Stable Linux UAPI struct ethtool_cmd (linux/ethtool.h). The remaining
    # fields must be allocated because the kernel copies the entire struct.
    _fields_ = [('cmd', ctypes.c_uint32), ('supported', ctypes.c_uint32),
                ('advertising', ctypes.c_uint32), ('speed', ctypes.c_uint16),
                ('duplex', ctypes.c_uint8), ('port', ctypes.c_uint8),
                ('remaining', ctypes.c_uint8 * 28)]


def _kernel_wired_port(dev):
    name = os.fsencode(dev)
    if not name or len(name) >= 16 or b'\0' in name:
        return False
    # ETHTOOL_GSET; an unsupported or unspecified medium must stay unknown.
    settings = _EthtoolCmd(cmd=0x01, port=0xff)
    # Linux ifreq consists of IFNAMSIZ bytes plus a union containing ifr_data.
    # Reserve the full native union (up to 24 bytes on 64-bit architectures).
    request = struct.pack('@16sP', name, ctypes.addressof(settings)).ljust(40, b'\0')
    try:
        import fcntl
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
            fcntl.ioctl(control.fileno(), 0x8946, request)  # SIOCETHTOOL
    except (ImportError, OSError):
        return False
    # Twisted pair, AUI, fibre, BNC, direct attach. MII alone identifies an
    # internal management interface; PORT_NONE and PORT_OTHER aren't evidence.
    return settings.port in (0x00, 0x01, 0x03, 0x04, 0x05)


def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ''


def _output(*args):
    try:
        return subprocess.check_output(args, stderr=subprocess.DEVNULL, text=True,
                                       env={**os.environ, 'LC_ALL': 'C'}, timeout=2)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ''


def _unicast(value):
    address = mac(value)
    if not address or address == '00:00:00:00:00:00' or int(address[:2], 16) & 1:
        return ''
    return address


def _wifi_modes():
    modes = {}
    dev = None
    for line in _output('iw', 'dev').splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        if parts[0] == 'Interface' and len(parts) == 2:
            dev = parts[1] if re.fullmatch(r'[\w.:-]{1,15}', parts[1]) and parts[1] not in ('.', '..') else None
        elif parts[0] == 'type' and dev:
            modes[dev] = ' '.join(parts[1:])
            dev = None
    return modes


def _stations(dev):
    # AP station tables can contain peers which are still authenticating.
    dump = _output('iw', 'dev', dev, 'station', 'dump')
    for block in re.split(r'^Station\s+', dump, flags=re.M)[1:]:
        peer = _unicast(block.split(maxsplit=1)[0]) if block.strip() else ''
        state = dict(re.findall(r'^\s*(associated|authorized):\s*(yes|no)\s*$', block, re.M))
        if peer and state.get('associated', state.get('authorized')) == 'yes':
            yield peer


def _medium(dev, mode):
    link = SYS_NET / dev
    if _read(link / 'type') != '1' or _read(link / 'carrier') != '1':
        return None
    if mode in ('AP', 'managed') or (not mode and (link / 'phy80211').exists()):
        return 'wlan'
    if mode or (link / 'wireless').exists() or (link / 'phy80211').exists():
        return None
    device = link / 'device'
    if not device.exists() or (device / 'physfn').exists():
        return None
    driver = (device / 'driver').resolve().name
    bus = (device / 'subsystem').resolve().name
    if driver in ('virtio_net', 'vmxnet3', 'hv_netvsc', 'xen_netfront') or bus in ('virtio', 'xen', 'vmbus'):
        return None
    if (link / 'phydev').exists() or _kernel_wired_port(dev):
        return 'lan'
    # ARPHRD_ETHER and a PCI device alone also match virtual NICs and WWAN.
    port = re.search(r'^\s*Port:\s*(.+?)\s*$', _output('ethtool', dev), re.M)
    if port and port[1] in ('Twisted Pair', 'FIBRE', 'Direct Attach Copper', 'BNC', 'AUI'):
        return 'lan'
    return None


def read_local_links(interfaces, neighbours):
    """Return local IP/MAC records, evidenced media, and oriented link observations.

    interfaces and neighbours are scoped to the configured local IPv4 networks
    by the caller. A bridged AP's associated client is joined to the neighbour
    on the bridge, not to an identical address on another interface.
    """
    if not interfaces or not SYS_NET.is_dir():
        return [], {}, []
    neighbours = list(neighbours)
    scoped_macs = defaultdict(set)
    for peer in neighbours:
        address = _unicast(peer.get('mac'))
        if address:
            scoped_macs[peer.get('dev')].add(address)
    modes = _wifi_modes()
    host_name = socket.gethostname()
    hosts, host_ports, wired_ports, media = [], {}, {}, {}
    for dev, addresses in interfaces.items():
        port = SYS_NET / dev
        address = _unicast(_read(port / 'address'))
        if not addresses or not address or _read(port / 'carrier') != '1':
            continue
        # Only local addresses: the interface MAC identifies this host, not
        # all the other devices reachable through the same interface.
        host_ports[dev] = address
        # The caller filters individual IPs against the scan scope. Include
        # aliases so a configured range covering only a secondary IP works.
        # Process the primary last when several IPs identify this same MAC.
        for local_address in reversed(addresses):
            hosts.append({'ip': str(local_address.ip), 'mac': address, 'name': host_name})
        medium = _medium(dev, modes.get(dev))
        if medium:
            media[address] = medium
        if medium == 'lan':
            wired_ports[dev] = address

    links = []
    station_ports = defaultdict(list)
    for dev, mode in modes.items():
        radio = SYS_NET / dev
        ip_dev = dev
        if dev not in interfaces:
            master = radio / 'master'
            if not master.is_symlink() or not (master / 'bridge').is_dir():
                continue
            ip_dev = master.resolve().name
        if ip_dev not in host_ports or not scoped_macs[ip_dev]:
            continue
        if mode == 'managed' and _unicast(_read(radio / 'address')) == host_ports[ip_dev]:
            report = _output('iw', 'dev', dev, 'link')
            bssid = re.search(r'^Connected to (\S+)', report, re.M)
            ap = _unicast(bssid[1]) if bssid else ''
            if ap in scoped_macs[ip_dev] and ap not in host_ports.values():
                links.append((ap, host_ports[ip_dev], 'wlan'))
        if mode != 'AP':
            continue
        for peer in _stations(dev):
            if peer in scoped_macs[ip_dev] and peer not in host_ports.values():
                station_ports[peer].append((dev, ip_dev))

    for peer, ports in station_ports.items():
        media[peer] = 'wlan'
        if len(ports) == 1:
            dev, ip_dev = ports[0]
            # BSSID and management MAC can differ. Keep the media evidence,
            # but draw a card-to-card line only for a shared identity.
            if _unicast(_read(SYS_NET / dev / 'address')) == host_ports[ip_dev]:
                links.append((host_ports[ip_dev], peer, 'wlan'))

    for local, peer, kind in wired_peers(wired_ports, neighbours):
        if peer not in station_ports:
            media[peer] = kind
            links.append((local, peer, kind))
    return hosts, media, links
