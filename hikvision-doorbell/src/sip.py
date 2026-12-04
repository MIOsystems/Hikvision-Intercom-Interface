"""Local SIP/UDP transaction handling for a Hikvision indoor-station target."""

import re
import socket
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from secrets import token_hex
from threading import Event, Thread
from time import monotonic

from loguru import logger


_T1 = 0.5
_T2 = 4
_T4 = 5
_TRANSACTION_TTL = 64 * _T1
_RING_TTL = 300  # Recover MQTT state if the device never sends CANCEL.
_MAX_MESSAGE = 16384
_MAX_TRANSACTIONS = 256
_COMPACT = {'v': 'via', 'f': 'from', 't': 'to', 'i': 'call-id', 'l': 'content-length'}
_SENT_BY = re.compile(r'([A-Za-z0-9._-]+)(?::([0-9]{1,5}))?')
_CSEQ = re.compile(r'([0-9]{1,10})[ \t]+([A-Z]+)')
_HEADER = re.compile(r"[A-Za-z0-9!%*_`'+.~\-]+")
Address = tuple[str, int]
TransactionKey = tuple[str, str, str, int]  # Source IP, branch, Via host and port.


def _param(value: str, name: str) -> str | None:
    # Ignore URI parameters inside a name-addr and semicolons in display names.
    parameters = value.rsplit('>', 1)[-1]
    match = re.search(rf';[ \t]*{name}(?:[ \t]*=[ \t]*([^; \t]+))?[ \t]*(?=;|$)',
                      parameters, re.IGNORECASE)
    return (match[1] or '') if match else None


@dataclass(frozen=True)
class Request:
    method: str
    uri: str
    headers: dict[str, list[str]]
    branch: str
    via_host: str
    via_port: int
    cseq: int
    from_tag: str

    @classmethod
    def parse(cls, data: bytes) -> 'Request':
        head, separator, body = data.partition(b'\r\n\r\n')
        if not separator or any(byte < 32 and byte not in (9, 10, 13) or byte == 127 for byte in head):
            raise ValueError('invalid SIP header section')
        start, *lines = head.decode('latin-1').split('\r\n')
        method, uri, version = start.split()
        if method not in ('INVITE', 'CANCEL', 'ACK') or version != 'SIP/2.0':
            raise ValueError('unsupported SIP request')
        if not uri.lower().startswith('sip:') or any(char in uri for char in '<>,'):
            raise ValueError('invalid Request-URI')

        headers: dict[str, list[str]] = {}
        values: list[str] = []
        for line in lines:
            if '\r' in line or '\n' in line:
                raise ValueError('invalid line ending')
            if line.startswith((' ', '\t')) and values:
                values[-1] += ' ' + line.strip()
                continue
            name, colon, value = line.partition(':')
            name = name.rstrip().lower()
            if not colon or not _HEADER.fullmatch(name) or not value.strip():
                raise ValueError('invalid SIP header')
            values = headers.setdefault(_COMPACT.get(name, name), [])
            values.append(value.strip())

        for name in ('from', 'to', 'call-id', 'cseq'):
            if len(headers.get(name, [])) != 1:
                raise ValueError(f'invalid {name} header')
        if 'content-length' in headers:
            lengths = headers['content-length']
            if len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,8}', lengths[0]) or int(lengths[0]) != len(body):
                raise ValueError('invalid Content-Length')

        top_via = headers.get('via', [''])[0].split(',', 1)[0].strip()
        protocol, address = top_via.split(maxsplit=1)
        sent_by = _SENT_BY.fullmatch(address.split(';', 1)[0].strip())
        branch = _param(top_via, 'branch')
        from_tag = _param(headers['from'][0], 'tag')
        cseq = _CSEQ.fullmatch(headers['cseq'][0])
        if (protocol.upper() != 'SIP/2.0/UDP' or not sent_by or not branch
                or not from_tag or not cseq or cseq[2] != method):
            raise ValueError('missing or invalid transaction fields')
        sequence = int(cseq[1])
        port = int(sent_by[2]) if sent_by[2] else 5060
        if not 0 < port <= 65535 or sequence >= 2**31:
            raise ValueError('invalid transaction port or sequence number')

        return cls(method, uri, headers, branch, sent_by[1].lower(), port, sequence, from_tag)

    def key(self, peer: Address) -> TransactionKey:
        return peer[0], self.branch, self.via_host, self.via_port

    def call_key(self) -> tuple[str, str, int, str]:
        return self.headers['call-id'][0], self.from_tag, self.cseq, self.uri

    def destination(self, peer: Address) -> Address:
        # Always send to the allowed packet source. RFC 3581 rport selects its source port.
        top_via = self.headers['via'][0].split(',', 1)[0]
        return peer if _param(top_via, 'rport') is not None else (peer[0], self.via_port)

    def response(self, status: str, peer: Address, tag: str) -> bytes:
        vias = self.headers['via'].copy()
        top, comma, rest = vias[0].partition(',')
        rport = _param(top, 'rport') is not None
        top = re.sub(r';[ \t]*(?:received|rport)(?:[ \t]*=[ \t]*[^; \t]+)?(?=[ \t]*(?:;|$))',
                     '', top.rstrip(), flags=re.IGNORECASE)
        if rport or self.via_host != peer[0]:
            top += f';received={peer[0]}'
        if rport:
            top += f';rport={peer[1]}'
        vias[0] = top + comma + rest
        to = self.headers['to'][0]
        if not status.startswith('100 ') and _param(to, 'tag') is None:
            to += f';tag={tag}'
        lines = [f'SIP/2.0 {status}', *(f'Via: {via}' for via in vias),
                 f"From: {self.headers['from'][0]}", f'To: {to}',
                 f"Call-ID: {self.headers['call-id'][0]}", f"CSeq: {self.headers['cseq'][0]}"]
        if status.startswith('180 '):
            lines.extend(f'Record-Route: {route}' for route in self.headers.get('record-route', []))
            lines.append(f'Contact: <{self.uri}>')
        if status.startswith('100 ') and 'timestamp' in self.headers:
            lines.append(f"Timestamp: {self.headers['timestamp'][0]}")
        return ('\r\n'.join([*lines, 'Content-Length: 0', '', ''])).encode('latin-1')


@dataclass
class Invite:
    request: Request
    peer: Address
    tag: str
    response: bytes
    expires: float
    final: bool = False
    retransmit_at: float | None = None
    interval: float = _T1


@dataclass
class Cancel:
    call_key: tuple[str, str, int, str]
    response: bytes
    expires: float


class Transactions:
    """Track INVITE and CANCEL transactions independently of their UDP transport."""

    def __init__(self, allowed_ips: set[str], send: Callable[[bytes, Address], None],
                 call_state: Callable[[str, str], None], debug: bool = False):
        self.allowed_ips = allowed_ips
        self.send = send
        self.call_state = call_state
        self.debug = debug
        self.invites: dict[TransactionKey, Invite] = {}
        self.cancels: dict[TransactionKey, Cancel] = {}
        self.ringing: Counter[str] = Counter()

    def receive(self, data: bytes, peer: Address, now: float) -> None:
        if peer[0] not in self.allowed_ips or len(data) > _MAX_MESSAGE:
            if self.debug:
                logger.debug('Ignored SIP datagram from {} ({} bytes)', peer, len(data))
            return
        try:
            request = Request.parse(data)
        except ValueError as error:
            if self.debug:
                logger.debug('Ignored SIP datagram from {}: {}', peer, error)
            return

        if self.debug:
            logger.debug('SIP from {}: {!r}', peer, data)
        key = request.key(peer)
        invite = self.invites.get(key)
        if invite and request.call_key() != invite.request.call_key():
            return
        if request.method == 'INVITE':
            self._invite(key, request, peer, invite, now)
        elif request.method == 'CANCEL':
            self._cancel(key, request, peer, invite, now)
        elif (invite and invite.final and invite.retransmit_at is not None
              and _param(request.headers['to'][0], 'tag') == invite.tag):
            # Confirmed (Timer I). A repeated ACK does not extend the lifetime.
            invite.retransmit_at = None
            invite.expires = now + _T4

    def _invite(self, key: TransactionKey, request: Request, peer: Address,
                invite: Invite | None, now: float) -> None:
        if invite:
            if not invite.final or invite.retransmit_at is not None:
                self.send(invite.response, request.destination(peer))
            return
        if len(self.invites) >= _MAX_TRANSACTIONS:
            return
        tag = _param(request.headers['to'][0], 'tag')
        if tag is not None:
            # This gateway does not create established dialogs.
            return
        tag = token_hex(8)
        destination = request.destination(peer)
        self.send(request.response('100 Trying', peer, tag), destination)
        ringing = request.response('180 Ringing', peer, tag)
        self.send(ringing, destination)
        self.invites[key] = Invite(request, peer, tag, ringing, now + _RING_TTL)
        self.ringing[peer[0]] += 1
        if self.ringing[peer[0]] == 1:
            self.call_state(peer[0], 'ringing')

    def _cancel(self, key: TransactionKey, request: Request, peer: Address,
                invite: Invite | None, now: float) -> None:
        previous = self.cancels.get(key)
        if previous:
            if previous.call_key == request.call_key():
                self.send(previous.response, request.destination(peer))
            return

        status = '200 OK' if invite else '481 Call/Transaction Does Not Exist'
        response = request.response(status, peer, invite.tag if invite else token_hex(8))
        # A burst of unmatched CANCELs must not prevent a real call from ending.
        if len(self.cancels) < _MAX_TRANSACTIONS or invite:
            self.cancels[key] = Cancel(request.call_key(), response, now + _TRANSACTION_TTL)
        self.send(response, request.destination(peer))
        if invite and not invite.final:
            self._finish(invite, '487 Request Terminated', now)

    def _finish(self, invite: Invite, status: str, now: float) -> None:
        invite.response = invite.request.response(status, invite.peer, invite.tag)
        invite.final = True
        invite.retransmit_at = now + _T1
        invite.expires = now + _TRANSACTION_TTL
        self.send(invite.response, invite.request.destination(invite.peer))
        ip = invite.peer[0]
        self.ringing[ip] -= 1
        if self.ringing[ip] == 0:
            del self.ringing[ip]
            self.call_state(ip, 'idle')

    def expire(self, now: float) -> None:
        for key, invite in list(self.invites.items()):
            if now >= invite.expires:
                if invite.final:
                    del self.invites[key]
                else:
                    self._finish(invite, '480 Temporarily Unavailable', now)
            elif invite.retransmit_at is not None and now >= invite.retransmit_at:
                self.send(invite.response, invite.request.destination(invite.peer))
                invite.interval = min(invite.interval * 2, _T2)
                invite.retransmit_at = now + invite.interval

        for key, cancel in list(self.cancels.items()):
            if now >= cancel.expires:
                del self.cancels[key]


class SipGateway:
    """Keep SIP I/O independent of the blocking SDK and MQTT setup."""

    def __init__(self, bind_address: str, port: int, allowed_ips: set[str],
                 call_state: Callable[[str, str], None], debug: bool = False):
        self._stop = Event()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._debug = debug
        try:
            self._socket.bind((bind_address, port))
            self._socket.settimeout(0.25)
            self.address: Address = self._socket.getsockname()
            self._transactions = Transactions(allowed_ips, self._send, call_state, debug)
            self._thread = Thread(target=self._run, name='sip-gateway', daemon=True)
            self._thread.start()
        except Exception:
            self._socket.close()
            raise
        logger.info('SIP gateway listening on {}:{} (UDP)', *self.address)

    def _send(self, data: bytes, peer: Address) -> None:
        if self._debug:
            logger.debug('SIP to {}: {!r}', peer, data)
        try:
            self._socket.sendto(data, peer)
        except OSError as error:
            logger.debug('SIP response to {} could not be sent: {}', peer, error)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, peer = self._socket.recvfrom(_MAX_MESSAGE + 1)
            except socket.timeout:
                self._transactions.expire(monotonic())
                continue
            except OSError as error:
                # Windows can report an oversized datagram or a previous UDP ICMP error here.
                if getattr(error, 'winerror', None) in (10040, 10054):
                    continue
                logger.error('SIP receive failed: {}', error)
                break
            if self._stop.is_set():
                break
            now = monotonic()
            self._transactions.expire(now)
            self._transactions.receive(data, peer, now)

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        self._socket.close()
        for ip in self._transactions.ringing:
            self._transactions.call_state(ip, 'idle')
        self._transactions.ringing.clear()
        logger.info('SIP gateway stopped')
