"""PerfectPanel-compatible services shared by Cardinal and the web admin."""
import configparser
import ipaddress
import os
from pathlib import Path
import re
import socket
import tempfile
from threading import Lock

import requests

KEYS = Path('configs/api_keys.cfg')
BUILTINS = {'reliablesmm': 'reliablesmm.com', 'smmcost': 'smmcost.com', 'ozsm': 'ozsm.net'}
LABELS = {'reliablesmm': 'ReliableSMM', 'smmcost': 'SMMCost', 'ozsm': 'OZSM'}
_lock = Lock()


def domain(value: str) -> str:
    host = value.strip().lower().removeprefix('https://').rstrip('/').removesuffix('/api/v2')
    if len(host) > 253 or not re.fullmatch(
            r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', host):
        raise ValueError
    return host


def read_keys():
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(KEYS, encoding='utf-8')
    return cfg


def panels() -> dict[str, str]:
    result = BUILTINS.copy()
    for section in read_keys().sections():
        if section.startswith('panel.'):
            host = domain(section[6:])
            if section == 'panel.' + host and host not in BUILTINS.values():
                result[section] = host
    return result


def options() -> dict[str, str]:
    return {name: LABELS.get(name, host) for name, host in panels().items()}


class _PanelAdapter(requests.adapters.HTTPAdapter):
    """Keep TLS verification and SNI on the panel hostname when connecting by IP."""
    def __init__(self, host):
        self.host = host
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, assert_hostname=self.host, server_hostname=self.host, **kwargs)


def post(host, data, timeout):
    if host in BUILTINS.values():
        return requests.post(f'https://{host}/api/v2', data=data, timeout=timeout, allow_redirects=False)
    # Pin the validated address so DNS changes cannot redirect a key to the local network.
    try:
        addresses = [ipaddress.ip_address(row[4][0]) for row in
                     socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    except OSError as exc:
        raise requests.ConnectionError from exc
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        raise requests.ConnectionError
    ip = min(addresses, key=lambda addr: addr.version)
    address = str(ip) if ip.version == 4 else f'[{ip}]'
    with requests.Session() as session:
        session.trust_env = False
        session.mount('https://', _PanelAdapter(host))
        return session.post(f'https://{address}/api/v2', headers={'Host': host}, data=data,
                            timeout=timeout, allow_redirects=False)


def register(value: str, key: str) -> None:
    host, key = domain(value), key.strip()
    if not key or len(key) > 1024 or not key.isprintable():
        raise ValueError
    response = post(host, {'action': 'balance', 'key': key}, (5, 12))
    body = response.json()
    if response.status_code != 200 or not isinstance(body, dict) or 'error' in body or body.get('balance') in (None, ''):
        raise ValueError
    name = next((k for k, v in BUILTINS.items() if v == host), 'panel.' + host)
    with _lock:
        cfg = read_keys()
        if name not in cfg:
            cfg.add_section(name)
        cfg[name]['api_key'] = key
        KEYS.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile('w', dir=KEYS.parent, encoding='utf-8', delete=False) as tmp:
            try:
                cfg.write(tmp)
                tmp.close()
                os.replace(tmp.name, KEYS)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
