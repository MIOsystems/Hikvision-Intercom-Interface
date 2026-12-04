import re
import socket

import pytest

from sip import SipGateway, Transactions


CAMERA = ('192.0.2.20', 49152)
OTHER_CAMERA = ('192.0.2.21', 49152)
URI = 'sip:ManageCenter@192.0.2.10:5060'


def request(method='INVITE', *, branch='z9hG4bKdoorbell', call_id='1@camera',
            tag=None, cseq=50, compact=False, rport=True, body=b''):
    via, caller, recipient, call, length = ('v', 'f', 't', 'i', 'l') if compact else (
        'Via', 'From', 'To', 'Call-ID', 'Content-Length')
    destination = f'<{URI}>' + (f';tag={tag}' if tag else '')
    return ('\r\n'.join([
        f'{method} {URI} SIP/2.0',
        f'{via}: SIP/2.0/UDP {CAMERA[0]}:5060' + (';rport' if rport else '') + f';branch={branch}',
        f'{caller}: "Doorbell" <sip:20000000000@{CAMERA[0]}>;tag=camera',
        f'{recipient}: {destination}', f'{call}: {call_id}', f'CSeq: {cseq} {method}',
        'User-Agent: YATE/5.5.0', 'Max-Forwards: 20', f'{length}: {len(body)}', '', '',
    ])).encode() + body


def response_tag(response):
    return re.search(rb'^To: .*;tag=([^\r\n]+)', response, re.MULTILINE)[1].decode()


@pytest.fixture
def transactions():
    packets = []
    events = []
    service = Transactions(
        {CAMERA[0], OTHER_CAMERA[0]},
        lambda packet, target: packets.append((packet, target)),
        lambda ip, state: events.append((ip, state)),
    )
    return service, packets, events


def test_hikvision_invite_headers_and_retransmission(transactions):
    service, packets, events = transactions
    invite = request(compact=True, body=b'v=0\r\na=lockNum:1\r\n')
    invite = invite.replace(b'\r\nf:', b', SIP/2.0/UDP proxy;branch=z9hG4bKproxy\r\nf:')
    service.receive(invite, CAMERA, 0)
    trying, ringing = [item[0] for item in packets]
    assert trying.startswith(b'SIP/2.0 100 Trying\r\n')
    assert ringing.startswith(b'SIP/2.0 180 Ringing\r\n')
    assert b';tag=' not in next(line for line in trying.splitlines() if line.startswith(b'To:'))
    assert response_tag(ringing)
    assert f'Contact: <{URI}>\r\n'.encode() in ringing
    for packet, target in packets:
        assert target == CAMERA
        assert b';branch=z9hG4bKdoorbell;received=192.0.2.20;rport=49152, SIP/2.0/UDP proxy;' in packet
        assert b'From: "Doorbell" <sip:20000000000@192.0.2.20>;tag=camera\r\n' in packet
        assert b'Call-ID: 1@camera\r\nCSeq: 50 INVITE\r\n' in packet
        assert packet.endswith(b'Content-Length: 0\r\n\r\n')
    service.receive(invite, CAMERA, 1)
    assert packets[-1] == (ringing, CAMERA)
    assert len(packets) == 3
    assert events == [(CAMERA[0], 'ringing')]


def test_cancel_ack_and_session_timers(transactions):
    service, packets, events = transactions
    service.receive(request(), CAMERA, 0)
    tag = response_tag(packets[-1][0])
    service.receive(request('CANCEL'), CAMERA, 65)
    ok, terminated = [packet for packet, _ in packets[-2:]]
    assert ok.startswith(b'SIP/2.0 200 OK\r\n')
    assert b'CSeq: 50 CANCEL\r\n' in ok
    assert terminated.startswith(b'SIP/2.0 487 Request Terminated\r\n')
    assert b'CSeq: 50 INVITE\r\n' in terminated
    assert response_tag(ok) == response_tag(terminated) == tag
    service.receive(request('CANCEL'), CAMERA, 65.1)
    assert packets[-1] == (ok, CAMERA)
    service.receive(request('ACK', tag='wrong'), CAMERA, 65.2)
    service.expire(65.5)
    assert packets[-1] == (terminated, CAMERA)
    service.receive(request('ACK', tag=tag), CAMERA, 65.6)
    count = len(packets)
    service.receive(request(), CAMERA, 66)
    service.expire(71)
    assert len(packets) == count
    assert not service.invites
    service.receive(request('CANCEL'), CAMERA, 72)
    assert packets[-1] == (ok, CAMERA)
    service.expire(98)
    assert not service.cancels
    assert events == [(CAMERA[0], 'ringing'), (CAMERA[0], 'idle')]


def test_separate_calls_and_peers(transactions):
    service, packets, events = transactions
    service.receive(request(), CAMERA, 0)
    service.receive(request(branch='z9hG4bK2', call_id='2@camera', cseq=51), CAMERA, 1)
    service.receive(request(), OTHER_CAMERA, 2)
    service.receive(request('CANCEL'), CAMERA, 3)
    service.receive(request('CANCEL'), OTHER_CAMERA, 4)
    service.receive(request('CANCEL', branch='z9hG4bK2', call_id='2@camera', cseq=51), CAMERA, 5)
    assert events == [(CAMERA[0], 'ringing'), (OTHER_CAMERA[0], 'ringing'),
                      (OTHER_CAMERA[0], 'idle'), (CAMERA[0], 'idle')]
    assert sum(packet.startswith(b'SIP/2.0 180 Ringing') for packet, _ in packets) == 3


def test_expired_call_clears_state_and_stops_retransmitting(transactions):
    service, packets, events = transactions
    service.receive(request(rport=False), CAMERA, 0)
    assert packets[0][1] == (CAMERA[0], 5060)
    service.expire(300)
    assert packets[-1][0].startswith(b'SIP/2.0 480 Temporarily Unavailable\r\n')
    assert events[-1] == (CAMERA[0], 'idle')
    service.expire(301)
    assert packets[-1] == packets[-2]
    service.expire(332)
    assert not service.invites


def test_unmatched_cancel_is_a_separate_transaction(transactions):
    service, packets, events = transactions
    service.receive(request('CANCEL'), CAMERA, 0)
    service.receive(request('CANCEL'), CAMERA, 1)
    assert packets[0] == packets[1]
    assert packets[0][0].startswith(b'SIP/2.0 481 ')
    assert not events


@pytest.mark.parametrize('message', [
    b'random data', b'SIP/2.0 200 OK\r\n\r\n', request().replace(b'Content-Length: 0', b'Content-Length: 1'),
    request().replace(b'branch=z9hG4bKdoorbell', b'no-branch=1'),
    request().replace(b'CSeq: 50 INVITE', b'CSeq: 50 ACK'),
    request().replace(b'Call-ID: 1@camera', b'Call-ID: 1@camera\r\ni: conflicting'),
    request() + b'x' * 17000,
])
def test_malformed_packets_are_ignored(transactions, message):
    service, packets, events = transactions
    service.receive(message, CAMERA, 0)
    assert not packets and not events


def test_disallowed_ip_is_ignored(transactions):
    service, packets, events = transactions
    service.receive(request(), ('192.0.2.99', 5060), 0)
    assert not packets and not events


def test_udp_listener_lifecycle():
    states = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.settimeout(2)
        gateway = SipGateway('127.0.0.1', 0, {'127.0.0.1'},
                             lambda ip, state: states.append((ip, state)))
        try:
            sender.sendto(request(), gateway.address)
            assert sender.recv(2048).startswith(b'SIP/2.0 100 Trying\r\n')
            assert sender.recv(2048).startswith(b'SIP/2.0 180 Ringing\r\n')
        finally:
            gateway.close()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(gateway.address)
    assert states == [('127.0.0.1', 'ringing'), ('127.0.0.1', 'idle')]
