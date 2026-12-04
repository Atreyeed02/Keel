"""
Running behind a host's proxy: which forwarded headers are believed, and
what that changes in the request log, in redirects the app builds and in
whose allowance a write counts against.

The app is wrapped in app/client_address.py's ClientAddressMiddleware, the
way app.main.served wraps it for `python -m app.serve`, and reached from an
address that stands in for the host's proxy. The Azure cases replay the
Container Apps chain observed on 2026-11-27 and 2026-11-28: visitor ->
Envoy, connecting from 100.100.0.0/17 -> Keel. No database needed: every
request here is answered before one is touched.
"""

import json
import logging

import pytest
from httpx import ASGITransport, AsyncClient

from app import main, serve
from app.client_address import ClientAddressMiddleware
from app.config import Settings
from app.main import app, write_limiter
from app.observability import JsonFormatter, log

PROXY = ("10.1.2.3", 51000)  # a host's router connecting from a private address
FORWARDED = {"X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https"}
PRIVATE_NETWORKS = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"

VISITOR = "203.0.113.50"

# What FORWARDED_ALLOW_IPS is on Azure Container Apps: the platform-reserved
# block Envoy, its ingress proxy, connects from. Observed peers: 100.100.0.86
# and 100.100.0.129, alternating.
AZURE_TRUSTED = "100.100.0.0/17"
ENVOY = ("100.100.0.86", 43000)
OTHER_ENVOY = ("100.100.0.129", 43000)


def _via_envoy(sent: str | None = None, **extra) -> dict:
    """
    The headers Envoy hands Keel for one visitor's request. It appends the
    address it saw to whatever X-Forwarded-For the client sent, and
    overwrites X-Forwarded-Proto.
    """
    return {
        "X-Forwarded-For": f"{sent}, {VISITOR}" if sent else VISITOR,
        "X-Forwarded-Proto": "https",
        **extra,
    }


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.setFormatter(JsonFormatter())
        self.lines: list[dict] = []

    def emit(self, record):
        self.lines.append(json.loads(self.format(record)))


@pytest.fixture
def captured():
    handler = _Capture()
    log.addHandler(handler)
    previous = log.level
    log.setLevel(logging.INFO)
    yield handler.lines
    log.removeHandler(handler)
    log.setLevel(previous)


def _behind_proxy(trusted: str, peer=PROXY) -> AsyncClient:
    wrapped = ClientAddressMiddleware(app, trusted_hosts=trusted)
    return AsyncClient(
        transport=ASGITransport(app=wrapped, client=peer),
        base_url="http://keel.example.com",
        follow_redirects=False,
    )


def _completed(lines) -> dict:
    (line,) = (entry for entry in lines if entry["event"] == "request.completed")
    return line


async def _seen(headers, peer=ENVOY, trusted=AZURE_TRUSTED) -> tuple[str, str]:
    """(client, scheme) as the request log recorded them."""
    handler = _Capture()
    log.addHandler(handler)
    previous = log.level
    log.setLevel(logging.INFO)
    try:
        async with _behind_proxy(trusted=trusted, peer=peer) as client:
            await client.get("/openapi.json", headers=headers)
    finally:
        log.removeHandler(handler)
        log.setLevel(previous)
    line = _completed(handler.lines)
    return line["client"], line["scheme"]


# --- X-Forwarded-For and -Proto, from the proxies FORWARDED_ALLOW_IPS names ---------


async def test_a_trusted_proxy_gives_the_log_the_real_client_and_scheme(captured):
    async with _behind_proxy(trusted=PRIVATE_NETWORKS) as client:
        await client.get("/openapi.json", headers=FORWARDED)
    line = _completed(captured)
    assert (line["client"], line["scheme"]) == ("203.0.113.7", "https")


async def test_an_untrusted_peers_forwarded_headers_are_ignored(captured):
    """The default trusts only 127.0.0.1, so a direct caller cannot claim another address."""
    async with _behind_proxy(trusted=Settings(_env_file=None).forwarded_allow_ips) as client:
        await client.get("/openapi.json", headers=FORWARDED)
    line = _completed(captured)
    assert (line["client"], line["scheme"]) == ("10.1.2.3", "http")


async def test_redirects_the_app_builds_use_the_forwarded_scheme(captured):
    """FastAPI's trailing-slash redirect is absolute, so it carries the scheme it saw."""
    async with _behind_proxy(trusted=PRIVATE_NETWORKS) as client:
        trusted = await client.get("/api/accounts/", headers=FORWARDED)
    # the default setting, which trusts only a proxy on the same machine
    async with _behind_proxy(trusted=Settings(_env_file=None).forwarded_allow_ips) as client:
        untrusted = await client.get("/api/accounts/", headers=FORWARDED)
    assert trusted.status_code == 307
    assert trusted.headers["location"] == "https://keel.example.com/api/accounts"
    assert untrusted.headers["location"] == "http://keel.example.com/api/accounts"


# --- behind Azure Container Apps: Envoy, one appended hop ---------------------------


@pytest.mark.parametrize("peer", [ENVOY, OTHER_ENVOY])
async def test_behind_azure_the_client_is_the_hop_envoy_appended(peer):
    assert await _seen(_via_envoy(), peer=peer, trusted=AZURE_TRUSTED) == (VISITOR, "https")


@pytest.mark.parametrize("proto", ["https", "http"])
async def test_behind_azure_the_scheme_is_envoys_forwarded_proto(proto):
    headers = _via_envoy(**{"X-Forwarded-Proto": proto})
    assert await _seen(headers, peer=ENVOY, trusted=AZURE_TRUSTED) == (VISITOR, proto)


@pytest.mark.parametrize(
    "sent",
    [
        "203.0.113.7",
        "198.51.100.9, 192.0.2.1",
        "100.100.0.5",  # inside Envoy's trusted block: skipped, but Envoy's hop comes first
        "127.0.0.1",
    ],
)
async def test_behind_azure_a_forged_forwarded_for_changes_nothing(sent):
    assert await _seen(_via_envoy(sent), peer=ENVOY, trusted=AZURE_TRUSTED) == (VISITOR, "https")


async def test_behind_azure_cf_connecting_ip_is_ignored():
    """A client's own CF-Connecting-IP passes through Envoy untouched, and is never read."""
    headers = _via_envoy(**{"CF-Connecting-IP": "198.51.100.9"})
    assert await _seen(headers, peer=ENVOY, trusted=AZURE_TRUSTED) == (VISITOR, "https")


@pytest.mark.parametrize("visitor", ["172.68.147.142", "104.16.0.1", "2a06:98c0:3600::103"])
async def test_behind_azure_a_visitor_at_a_cdn_edge_address_cannot_use_cf_connecting_ip(visitor):
    """
    The hardest case: the hop Envoy appended is an address a CDN's edge or
    Worker connects from, and the request carries a CF-Connecting-IP. No such
    header is read, so the hop stands.
    """
    headers = {
        "X-Forwarded-For": f"192.0.2.1, {visitor}",
        "X-Forwarded-Proto": "https",
        "CF-Connecting-IP": "192.0.2.9",
    }
    assert await _seen(headers, peer=ENVOY, trusted=AZURE_TRUSTED) == (visitor, "https")


async def test_behind_azure_true_client_ip_and_x_real_ip_are_never_read():
    headers = _via_envoy(**{"True-Client-IP": "192.0.2.44", "X-Real-IP": "192.0.2.55"})
    assert await _seen(headers, peer=ENVOY, trusted=AZURE_TRUSTED) == (VISITOR, "https")


async def test_behind_azure_without_the_setting_every_visitor_is_envoy():
    """What the live app logged with the default 127.0.0.1, before it was set."""
    default = Settings(_env_file=None).forwarded_allow_ips
    assert await _seen(_via_envoy(), peer=ENVOY, trusted=default) == ("100.100.0.86", "http")


@pytest.mark.parametrize("peer", [("100.100.128.5", 43000), ("100.64.0.1", 43000)])
async def test_behind_azure_a_peer_outside_the_trusted_block_gets_nothing_believed(peer):
    """Fails safe if Envoy ever moves: visitors share its address again, until widened."""
    assert await _seen(_via_envoy(), peer=peer, trusted=AZURE_TRUSTED) == (peer[0], "http")


# --- the start command --------------------------------------------------------------


def test_the_start_command_serves_the_wrapped_app_with_uvicorns_handling_off(monkeypatch):
    """
    Left on (uvicorn's default), uvicorn's own proxy handling would rewrite
    the peer before ClientAddressMiddleware sees it, so the trusted list
    would be applied in two places instead of one.
    """
    seen = {}
    monkeypatch.setattr(serve.uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    serve.serve()
    assert seen["app"] == "app.main:served"
    assert seen["proxy_headers"] is False


def test_served_is_the_app_behind_the_client_address_middleware():
    assert isinstance(main.served, ClientAddressMiddleware)
    assert main.served.app is app
    # trusting exactly what FORWARDED_ALLOW_IPS says (here, this test run's setting)
    trusted = main.served.forwarded.trusted_hosts
    for entry in main.settings.forwarded_allow_ips.split(","):
        if entry.strip() and "/" not in entry:
            assert entry.strip() in trusted
    assert "198.18.0.77" not in trusted


# --- the write rate limit behind a proxy ---------------------------------------------


def _write(client, headers):
    """A write refused with a 400 before any database is touched; it still counts."""
    return client.post("/api/transactions", json={"entries": []}, headers=headers)


async def test_two_forwarded_clients_get_separate_write_limits(monkeypatch):
    """Every request arrives from the proxy's address; the limit follows the forwarded one."""
    monkeypatch.setattr(write_limiter, "limit", 2)
    async with _behind_proxy(trusted=PRIVATE_NETWORKS) as client:
        one = [
            (await _write(client, {"X-Forwarded-For": "203.0.113.7"})).status_code for _ in range(3)
        ]
        other = [
            (await _write(client, {"X-Forwarded-For": "198.51.100.9"})).status_code
            for _ in range(3)
        ]
    assert one == [400, 400, 429]
    assert other == [400, 400, 429]


async def test_a_forged_forwarded_for_does_not_buy_a_fresh_allowance(monkeypatch):
    """
    A proxy that appends to X-Forwarded-For keeps whatever the client sent in
    front of the address it saw. Reading from the right and stopping at the
    first untrusted address finds the one the proxy wrote.
    """
    monkeypatch.setattr(write_limiter, "limit", 2)
    async with _behind_proxy(trusted=PRIVATE_NETWORKS) as client:
        statuses = [
            (await _write(client, {"X-Forwarded-For": f"{forged}, 203.0.113.7"})).status_code
            for forged in ("192.0.2.1", "192.0.2.2", "10.9.9.9")
        ]
    assert statuses == [400, 400, 429]


async def test_behind_azure_two_visitors_get_separate_write_limits(monkeypatch):
    """Before FORWARDED_ALLOW_IPS was set there, every visitor shared Envoy's."""
    monkeypatch.setattr(write_limiter, "limit", 2)
    other = "198.51.100.23"
    async with _behind_proxy(trusted=AZURE_TRUSTED, peer=ENVOY) as client:
        one = [(await _write(client, _via_envoy())).status_code for _ in range(3)]
        two = [
            (
                await _write(client, {"X-Forwarded-For": other, "X-Forwarded-Proto": "https"})
            ).status_code
            for _ in range(3)
        ]
    assert one == [400, 400, 429]
    assert two == [400, 400, 429]


async def test_behind_azure_forged_headers_do_not_buy_a_fresh_allowance(monkeypatch):
    """
    Each write forges a new X-Forwarded-For, CF-Connecting-IP, True-Client-IP
    and X-Real-IP, through both Envoy instances; one bucket.
    """
    monkeypatch.setattr(write_limiter, "limit", 2)
    statuses = []
    for n, peer in ((1, ENVOY), (2, OTHER_ENVOY), (3, ENVOY)):
        forged = f"192.0.2.{n}"
        async with _behind_proxy(trusted=AZURE_TRUSTED, peer=peer) as client:
            response = await _write(
                client,
                _via_envoy(
                    forged,
                    **{"CF-Connecting-IP": forged, "True-Client-IP": forged, "X-Real-IP": forged},
                ),
            )
        statuses.append(response.status_code)
    assert statuses == [400, 400, 429]
