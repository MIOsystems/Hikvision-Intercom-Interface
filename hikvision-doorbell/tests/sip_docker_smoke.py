"""Verify the image's real entry point, UDP listener and SIGTERM shutdown."""

import argparse
import json
import subprocess
import tempfile
import time
import uuid
from pathlib import Path


PROBE = r"""
import re
import socket
import sys

enabled = sys.argv[1] == "True"
target = ("127.0.0.1", 15060)

def request(method, tag=""):
    return "\r\n".join([
        f"{method} sip:ManageCenter@127.0.0.1:15060 SIP/2.0",
        "Via: SIP/2.0/UDP 127.0.0.1;rport;branch=z9hG4bKdockertest",
        "From: <sip:doorbell@127.0.0.1>;tag=camera",
        f"To: <sip:ManageCenter@127.0.0.1:15060>{tag}",
        "Call-ID: docker-smoke", f"CSeq: 50 {method}", "Content-Length: 0", "", "",
    ]).encode()

with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
    if not enabled:
        client.bind(target)
    else:
        client.settimeout(1)
        client.sendto(request("INVITE"), target)
        assert client.recv(4096).startswith(b"SIP/2.0 100 Trying\r\n")
        ringing = client.recv(4096)
        assert ringing.startswith(b"SIP/2.0 180 Ringing\r\n")
        tag = re.search(rb"^To: .*?(;tag=[^\r]+)", ringing, re.MULTILINE)[1].decode()
        client.sendto(request("CANCEL"), target)
        assert client.recv(4096).startswith(b"SIP/2.0 200 OK\r\n")
        assert client.recv(4096).startswith(b"SIP/2.0 487 Request Terminated\r\n")
        client.sendto(request("ACK", tag), target)
        client.settimeout(1)
        try:
            data = client.recv(4096)
        except socket.timeout:
            pass
        else:
            raise AssertionError(f"Unexpected response after ACK: {data!r}")
"""


def docker(*args, **kwargs):
    return subprocess.run(['docker', *args], check=True, capture_output=True, text=True, **kwargs).stdout


def smoke(image, enabled):
    name = f'hikvision-sip-smoke-{uuid.uuid4().hex[:12]}'
    config = {'system': {'log_level': 'DEBUG'}, 'doorbells': []}
    if enabled:
        config['sip'] = {'enabled': True, 'bind_address': '127.0.0.1',
                         'port': 15060, 'allowed_ips': ['127.0.0.1']}
    with tempfile.TemporaryDirectory() as directory:
        (Path(directory) / 'options.json').write_text(json.dumps(config), encoding='utf-8')
        docker('run', '-dit', '--name', name, '--mount', f'type=bind,src={directory},dst=/data,readonly', image)
        try:
            deadline = time.monotonic() + 30
            while 'Waiting for input command' not in docker('logs', name):
                if time.monotonic() >= deadline:
                    raise RuntimeError('Application did not finish starting')
                time.sleep(0.25)
            docker('exec', '-i', name, 'python', '-', str(enabled), input=PROBE)
            docker('stop', '--time', '5', name)
            assert docker('inspect', '-f', '{{.State.ExitCode}}', name).strip() == '0'
            logs = docker('logs', name)
            assert ('SIP gateway listening' in logs) == enabled
            assert ('SIP gateway stopped' in logs) == enabled
            assert 'Shutting down' in logs
            print(f'Container lifecycle OK (SIP enabled={enabled})')
        except Exception:
            print(docker('logs', name))
            raise
        finally:
            docker('rm', '-f', name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image')
    args = parser.parse_args()
    smoke(args.image, True)
    smoke(args.image, False)
