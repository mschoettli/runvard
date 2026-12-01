import ctypes
import errno
import fcntl
import struct
from ipaddress import IPv4Interface
from unittest.mock import Mock

import pytest

from modules import network_map_local as local


HOST = '02:11:22:33:44:50'
PEER = '02:11:22:33:44:51'
OTHER = '02:11:22:33:44:52'
ADDRESS = IPv4Interface('192.168.10.1/24')


@pytest.fixture
def kernel(tmp_path, monkeypatch):
    commands = {}
    monkeypatch.setattr(local, 'SYS_NET', tmp_path)
    monkeypatch.setattr(local, '_output', lambda *command: commands.get(command, ''))
    monkeypatch.setattr(local, 'wired_peers', lambda ports, neighbours: [])
    monkeypatch.setattr(local.socket, 'gethostname', lambda: 'runvard-host')
    monkeypatch.setattr(fcntl, 'ioctl', Mock(side_effect=OSError(errno.EOPNOTSUPP, 'unsupported')))
    return commands


def make_port(name, mac=HOST, carrier='1'):
    port = local.SYS_NET / name
    port.mkdir()
    (port / 'address').write_text(mac)
    (port / 'type').write_text('1')
    (port / 'carrier').write_text(carrier)
    return port


def neighbour(dev, address=PEER):
    return {'ip': '192.168.10.2', 'dev': dev, 'mac': address, 'status': 'online'}


def test_ethernet_media_requires_a_positive_local_phy_or_port_report(kernel, monkeypatch):
    eth = make_port('eth0')
    (eth / 'device').mkdir()
    make_port('vlan10', OTHER)
    ports = {'eth0': [ADDRESS, IPv4Interface('192.168.10.11/24')], 'vlan10': [IPv4Interface('192.168.11.1/24')]}
    hosts, media, links = local.read_local_links(ports, [neighbour('eth0')])
    assert [host['ip'] for host in hosts if host['mac'] == HOST] == ['192.168.10.11', '192.168.10.1']
    assert not media and not links
    kernel['ethtool', 'eth0'] = 'Settings for eth0:\n\tPort: Twisted Pair\n'
    assert local.read_local_links(ports, [neighbour('eth0')])[1:] == ({HOST: 'lan'}, [])
    # A verified LLDP peer can be labeled too, while unrelated MACs stay unknown.
    def lldp(wired, neighbours):
        assert wired == {'eth0': HOST}
        return [(HOST, PEER, 'lan')]
    monkeypatch.setattr(local, 'wired_peers', lldp)
    kernel.clear()
    (eth / 'phydev').mkdir()
    assert local.read_local_links(ports, [neighbour('eth0')])[1:] == (
        {HOST: 'lan', PEER: 'lan'}, [(HOST, PEER, 'lan')])


def test_ioctl_detects_a_wired_port_without_binary_or_phy_sysfs(kernel, monkeypatch):
    nic = make_port('eno1')
    (nic / 'device').mkdir()
    ports = {'eno1': [ADDRESS]}
    def report_port(fd, command, request):
        assert command == 0x8946
        name, address = struct.unpack_from('@16sP', request)
        assert name.split(b'\0')[0] == b'eno1'
        assert ctypes.c_uint32.from_address(address).value == 1
        # Use the UAPI byte offset independently of the production field layout.
        ctypes.c_uint8.from_address(address + 15).value = 0  # PORT_TP
        return request
    monkeypatch.setattr(fcntl, 'ioctl', report_port)
    assert ctypes.sizeof(local._EthtoolCmd) == 44
    assert local.read_local_links(ports, [neighbour('eno1')])[1:] == ({HOST: 'lan'}, [])

    # Even a hypervisor driver reporting a simulated copper PHY is inconclusive.
    driver = local.SYS_NET / 'virtio_net'
    driver.mkdir()
    (nic / 'device' / 'driver').symlink_to(driver)
    assert local.read_local_links(ports, [neighbour('eno1')])[1:] == ({}, [])


def test_ap_station_requires_association_on_the_matching_interface(kernel):
    make_port('wlan0')
    kernel['iw', 'dev'] = 'phy#0\n\tInterface wlan0\n\t\ttype AP\n'
    kernel['iw', 'dev', 'wlan0', 'station', 'dump'] = (
        f'Station {PEER} (on wlan0)\n\tassociated:\tyes\n'
        f'Station {OTHER} (on wlan0)\n\tauthorized:\tyes\n\tassociated:\tno\n')
    peers = [neighbour('wlan0'), neighbour('wlan0', OTHER)]
    hosts, media, links = local.read_local_links({'wlan0': [ADDRESS]}, peers)
    assert hosts == [{'ip': '192.168.10.1', 'mac': HOST, 'name': 'runvard-host'}]
    assert media[PEER] == 'wlan' and OTHER not in media
    assert links == [(HOST, PEER, 'wlan')]
    assert PEER not in local.read_local_links({'wlan0': [ADDRESS]}, [neighbour('eth0')])[1]


def test_bridged_ap_with_a_different_bssid_still_confirms_station_medium(kernel):
    bridge = make_port('br0')
    (bridge / 'bridge').mkdir()
    ap = make_port('ap0', OTHER)
    (ap / 'master').symlink_to(bridge)
    kernel['iw', 'dev'] = 'Interface ap0\n\ttype AP'
    kernel['iw', 'dev', 'ap0', 'station', 'dump'] = f'Station {PEER} (on ap0)\n authorized: yes'
    hosts, media, links = local.read_local_links({'br0': [ADDRESS]}, [neighbour('br0')])
    assert hosts[0]['mac'] == HOST
    assert media == {PEER: 'wlan'}
    assert links == []


def test_wireless_client_only_connects_to_a_matching_reported_bssid(kernel):
    make_port('wlan1')
    kernel['iw', 'dev'] = 'Interface wlan1\n type managed'
    kernel['iw', 'dev', 'wlan1', 'link'] = f'Connected to {PEER} (on wlan1)'
    kernel['iw', 'dev', 'wlan1', 'station', 'dump'] = f'Station {OTHER}\n associated: yes'
    ips = {'wlan1': [ADDRESS]}
    assert local.read_local_links(ips, [neighbour('wlan1'), neighbour('wlan1', OTHER)])[1:] == (
        {HOST: 'wlan'}, [(PEER, HOST, 'wlan')])
    assert local.read_local_links(ips, [neighbour('wlan1', OTHER)])[2] == []
    (local.SYS_NET / 'wlan1' / 'carrier').write_text('0')
    assert local.read_local_links(ips, [neighbour('wlan1')]) == ([], {}, [])
