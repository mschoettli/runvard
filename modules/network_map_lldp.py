"""Read existing Ethernet adjacency reports from the local lldpd daemon."""
import subprocess
import xml.etree.ElementTree as ET

from modules.network_map_fritz import mac


def wired_peers(wired_ports, neighbours):
    """Join LLDP chassis/port identities to in-scope IP neighbours on the same port."""
    candidates = {(row['dev'], row['mac']) for row in neighbours if row['dev'] in wired_ports}
    if not candidates:
        return []

    try:
        report = subprocess.check_output(
            ['lldpcli', '-f', 'xml', 'show', 'neighbors'], stderr=subprocess.DEVNULL, timeout=1.5,
        )
        if len(report) > 2 * 1024 * 1024:
            return []
        root = ET.fromstring(report)
    except (OSError, subprocess.SubprocessError, ET.ParseError):
        return []

    links = set()
    for entry in root.findall('interface'):
        port = entry.get('name')
        if port not in wired_ports or entry.get('via') != 'LLDP':
            continue
        # The management IP can belong to a different interface on the peer.
        # Require an advertised link-layer identity instead of matching on IP.
        identities = {mac(entry.findtext(field)) for field in
                      ("chassis/id[@type='mac']", "port/id[@type='mac']")}
        matches = [address for address in identities if address and (port, address) in candidates]
        if len(matches) == 1 and matches[0] != wired_ports[port]:
            links.add((wired_ports[port], matches[0], 'lan'))
    return sorted(links)
