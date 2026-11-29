"""A device's discovery probe is answered at once (owner 2026-11-29: "immediately after login we need to
establish peerlink").

Measured that day on the Redmi Pad 2: the app sends a UDP probe the moment it starts
(PeerLinkDiscovery.sendUdpProbe: type 'hevolve-discovery', kind 'probe', no timestamp), the desktop's
AutoDiscovery dropped it in _parse_beacon as stale (timestamp 0), and the tablet found the desktop only
on the next timed broadcast, at +44 s; for those seconds every call fell back to the cloud (404).
"""
import json
import time
from unittest.mock import MagicMock

import pytest

from integrations.social.peer_discovery import AutoDiscovery, GossipProtocol

PORT = 16780


@pytest.fixture
def discovery():
    g = MagicMock(spec=GossipProtocol)
    g.node_id, g.base_url, g.node_name, g.version, g.tier = (
        'desktop-node-01', 'http://192.168.0.165:5000', 'desktop', '1.0.0', 'flat')
    d = AutoDiscovery(g, port=PORT, beacon_interval=30)
    d._sock = MagicMock()
    return d


def _packet(**payload):
    return AutoDiscovery.BEACON_MAGIC + json.dumps(payload).encode('utf-8')


ANDROID_PROBE = _packet(type='hevolve-discovery', node_id='a1b2c3d4e5f60718', platform='android',
                        kind='probe')


def _run_recv(d, packets):
    """Feed the receive loop these packets, then stop it."""
    queue = list(packets)

    def recvfrom(n):
        if not queue:
            d._running = False
            raise OSError('stop')
        return queue.pop(0)
    d._sock.recvfrom.side_effect = recvfrom
    d._running = True
    d._recv_loop()


def test_the_android_probe_is_answered_with_this_node_s_beacon(discovery):
    _run_recv(discovery, [(ANDROID_PROBE, ('192.168.0.120', 41234))])
    (beacon, to), _ = discovery._sock.sendto.call_args
    assert to == ('192.168.0.120', PORT)  # the prober's listener, not its ephemeral port
    assert json.loads(beacon[len(AutoDiscovery.BEACON_MAGIC):])['url'] == 'http://192.168.0.165:5000'
    discovery._gossip.handle_announce.assert_not_called()  # a probe is not a node to admit


def test_a_probe_flood_gets_one_answer_per_address_per_window(discovery):
    _run_recv(discovery, [(ANDROID_PROBE, ('192.168.0.120', 1))] * 20 + [(ANDROID_PROBE, ('192.168.0.121', 1))])
    assert discovery._sock.sendto.call_count == 2


def test_a_real_beacon_is_still_admitted_and_not_answered(discovery):
    beacon = _packet(type='hevolve-discovery', node_id='other-node-002', url='http://192.168.0.50:6777',
                     name='other', version='1.0.0', tier='flat', timestamp=int(time.time()))
    _run_recv(discovery, [(beacon, ('192.168.0.50', PORT))])
    discovery._gossip.handle_announce.assert_called_once()
    discovery._sock.sendto.assert_not_called()


@pytest.mark.parametrize('data', [b'junk', AutoDiscovery.BEACON_MAGIC + b'{not json',
                                  _packet(type='other', kind='probe')])
def test_what_is_not_a_probe_is_never_answered(discovery, data):
    assert discovery._is_probe(data) is False


@pytest.mark.parametrize('source', ['8.8.8.8', '1.1.1.1', 'not-an-ip'])
def test_a_probe_from_beyond_the_lan_is_never_answered(discovery, source):
    """The timed broadcast never leaves the LAN, so neither does an answer: a node on a public IP
    must not reflect spoofed probes or hand its identity to the internet (review rv5)."""
    _run_recv(discovery, [(ANDROID_PROBE, (source, 1))])
    discovery._sock.sendto.assert_not_called()


@pytest.mark.parametrize('source', ['0.0.0.0', '255.255.255.255', '240.0.0.1', '224.0.0.251',
                                    '192.168.0.255'])
def test_a_probe_from_an_address_that_is_no_single_host_is_never_answered(discovery, source):
    """Spoofed from a broadcast, multicast, reserved or unspecified address, an answer would be a
    broadcast (review rv_lan4); 192.168.0.255 is this node's own NIC broadcast address here."""
    discovery._broadcast_targets = ['192.168.0.255']
    _run_recv(discovery, [(ANDROID_PROBE, (source, 1))])
    discovery._sock.sendto.assert_not_called()


def test_the_send_loop_stores_the_beacon_a_probe_reuses(discovery, monkeypatch):
    """Without the store, every probe would rebuild the beacon on the receive thread (a cold build
    took 2.9 s, review rv_lan4)."""
    import security.node_watchdog as nw
    discovery._build_beacon = MagicMock(return_value=b'BUILT')
    discovery._broadcast_targets = ['192.168.0.255']
    monkeypatch.setattr(nw, 'sleep_with_heartbeat',
                        lambda *a, **k: setattr(discovery, '_running', False))
    discovery._running = True
    discovery._send_loop()
    assert discovery._last_beacon[1] == b'BUILT'
    discovery._answer_probe('192.168.0.120')
    assert discovery._build_beacon.call_count == 1  # the probe reused it


@pytest.mark.parametrize('source', ['10.1.2.3', '172.16.0.9', '192.168.1.7', '169.254.3.4',
                                    '127.0.0.1'])
def test_a_probe_from_the_lan_is_answered(discovery, source):
    _run_recv(discovery, [(ANDROID_PROBE, (source, 1))])
    assert discovery._sock.sendto.call_count == 1


def test_a_flood_from_many_addresses_is_held_to_the_cap(monkeypatch):
    """Many distinct addresses inside one window get at most PROBE_ANSWER_MAX answers."""
    monkeypatch.setattr(AutoDiscovery, 'PROBE_ANSWER_MAX', 3)
    g = MagicMock(spec=GossipProtocol)
    g.node_id, g.base_url, g.node_name, g.version, g.tier = (
        'desktop-node-01', 'http://192.168.0.165:5000', 'desktop', '1.0.0', 'flat')
    d = AutoDiscovery(g, port=PORT, beacon_interval=30)
    d._sock = MagicMock()
    _run_recv(d, [(ANDROID_PROBE, (f'192.168.0.{n}', 1)) for n in range(10, 30)])
    assert d._sock.sendto.call_count == 3


def test_the_same_address_is_answered_again_after_its_window(discovery, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    discovery._answer_probe('192.168.0.120')
    clock[0] += AutoDiscovery.PROBE_ANSWER_EVERY_S - 1
    discovery._answer_probe('192.168.0.120')
    assert discovery._sock.sendto.call_count == 1
    clock[0] += 2
    discovery._answer_probe('192.168.0.120')
    assert discovery._sock.sendto.call_count == 2


def test_a_failing_beacon_build_never_ends_the_receive_loop(discovery):
    """With no stored beacon a probe builds one; if that raises, the real beacon behind the probe
    is still admitted (the loop must not die: it is unseen, both threads beat one heartbeat)."""
    discovery._build_beacon = MagicMock(side_effect=TypeError('bad field'))
    discovery._last_beacon = None
    beacon = _packet(type='hevolve-discovery', node_id='other-node-002', url='http://192.168.0.50:6777',
                     name='other', version='1.0.0', tier='flat', timestamp=int(time.time()))
    _run_recv(discovery, [(ANDROID_PROBE, ('192.168.0.120', 1)), (beacon, ('192.168.0.50', PORT))])
    discovery._build_beacon.assert_called_once()  # the probe did reach the failing build
    discovery._gossip.handle_announce.assert_called_once()
    discovery._sock.sendto.assert_not_called()


def test_a_fresh_beacon_is_reused_not_rebuilt(discovery):
    """_build_beacon can walk the code tree for its hash (0.5-0.9 s on a dev/Linux node); a probe
    answer reuses the beacon _send_loop built while it is fresh."""
    discovery._build_beacon = MagicMock(side_effect=AssertionError('rebuilt for a probe'))
    discovery._last_beacon = (time.monotonic(), b'BEACON')
    discovery._answer_probe('192.168.0.120')
    discovery._build_beacon.assert_not_called()
    (beacon, _), _ = discovery._sock.sendto.call_args
    assert beacon == b'BEACON'
