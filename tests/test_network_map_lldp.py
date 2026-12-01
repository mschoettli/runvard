import subprocess

import pytest

from modules.network_map_lldp import wired_peers


def test_wired_links_require_a_matching_identity_on_the_reported_interface(monkeypatch):
    own = '02:00:00:00:00:01'
    switch = '02:00:00:00:00:02'
    third = '02:00:00:00:00:03'
    neighbours = [{'dev': 'eth0', 'mac': switch}, {'dev': 'eth1', 'mac': third}]
    report = f'''<lldp>
      <interface name="eth0" via="LLDP">
        <chassis><id type="mac">{switch}</id></chassis><port><id type="ifname">ge1</id></port>
      </interface>
      <interface name="eth0" via="LLDP">
        <chassis><id type="mac">{third}</id><mgmt-ip>192.168.1.42</mgmt-ip></chassis>
      </interface>
      <interface name="eth1" via="LLDP"><chassis><id type="mac">{third}</id></chassis></interface>
    </lldp>'''
    def read_command(argv, **kwargs):
        assert argv == ['lldpcli', '-f', 'xml', 'show', 'neighbors']
        return report.encode()
    monkeypatch.setattr(subprocess, 'check_output', read_command)
    assert wired_peers({'eth0': own}, neighbours) == [(own, switch, 'lan')]


@pytest.mark.parametrize('result', [FileNotFoundError(), subprocess.TimeoutExpired('lldpcli', 1.5), b'invalid'])
def test_optional_lldp_source_can_be_unavailable(monkeypatch, result):
    def query(*args, **kwargs):
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(subprocess, 'check_output', query)
    assert wired_peers({'eth0': '02:00:00:00:00:01'}, [{'dev':'eth0','mac':'02:00:00:00:00:02'}]) == []
