"""Network exposure through ``tailscale serve`` requires authentication.

``tailscale serve`` proxies tailnet HTTPS to the loopback-bound daemon and sets
``X-Forwarded-For`` to the tailnet peer's address.  These tests cover:

- resolve_tls only starts Serve when auth is configured (or explicitly waived),
  for TLS off / auto / manual;
- requests forwarded the way Serve forwards them need credentials (HTTP and
  WebSocket; absent / invalid / valid);
- session auth fails closed when no verifier is registered.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from amplifierd.app import create_app
from amplifierd.config import DaemonSettings, network_exposure_allowed
from amplifierd.security.middleware import (
    SessionAuthMiddleware,
    WebSocketAuthMiddleware,
)
from amplifierd.security.tls import resolve_tls

# What tailscale serve looks like to the daemon: a loopback peer carrying the
# tailnet client's address in X-Forwarded-For.
SERVE_PEER = ("127.0.0.1", 50000)
TAILNET = {"X-Forwarded-For": "100.64.0.7", "X-Forwarded-Host": "host.tail1234.ts.net"}
API_KEY = "test-key-123"


def _settings(**overrides: object) -> MagicMock:
    s = MagicMock()
    s.tls_mode = "auto"
    s.home_dir = Path("/tmp/test")
    s.api_key = None
    s.auth_enabled = False
    s.allow_unauthenticated_network = False
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


# --- startup gate ----------------------------------------------------------


@pytest.mark.unit
class TestNetworkExposureAllowed:
    def test_default_settings_do_not_allow_exposure(self, tmp_path: Path):
        assert not network_exposure_allowed(DaemonSettings(_settings_dir=tmp_path))

    @pytest.mark.parametrize(
        "kwargs",
        [{"api_key": "k"}, {"auth_enabled": True}, {"allow_unauthenticated_network": True}],
    )
    def test_auth_or_explicit_waiver_allows_exposure(self, tmp_path: Path, kwargs):
        assert network_exposure_allowed(DaemonSettings(_settings_dir=tmp_path, **kwargs))


@pytest.mark.unit
class TestServeRequiresAuth:
    def test_off_never_starts_serve(self):
        with patch("amplifierd.security.tls.tailscale.start_serve") as start:
            assert resolve_tls(_settings(tls_mode="off"), 8410) == {}
        start.assert_not_called()

    def test_auto_without_auth_does_not_start_serve(self):
        cert, key = Path("/tmp/c.pem"), Path("/tmp/k.pem")
        with (
            patch("amplifierd.security.tls.tailscale.start_serve") as start,
            patch("amplifierd.security.tls.tailscale.provision_cert", return_value=None),
            patch(
                "amplifierd.security.tls.certs.generate_self_signed_cert",
                return_value=(cert, key),
            ),
        ):
            result = resolve_tls(_settings(), 8410)
        start.assert_not_called()
        assert result == {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}

    def test_manual_without_auth_does_not_start_serve(self, tmp_path: Path):
        cert = tmp_path / "c.pem"
        key = tmp_path / "k.pem"
        cert.write_text("c")
        key.write_text("k")
        s = _settings(tls_mode="manual", tls_certfile=str(cert), tls_keyfile=str(key))
        with patch("amplifierd.security.tls.tailscale.start_serve") as start:
            result = resolve_tls(s, 8410)
        start.assert_not_called()
        assert result == {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}

    @pytest.mark.parametrize(
        "kwargs",
        [{"api_key": API_KEY}, {"auth_enabled": True}, {"allow_unauthenticated_network": True}],
    )
    @pytest.mark.parametrize("mode", ["auto", "manual"])
    def test_serve_starts_when_auth_configured_or_waived(self, kwargs, mode):
        with (
            patch(
                "amplifierd.security.tls.tailscale.start_serve",
                return_value="https://host.tail1234.ts.net",
            ) as start,
            patch("amplifierd.security.tls.atexit"),
        ):
            assert resolve_tls(_settings(tls_mode=mode, **kwargs), 8410) == {}
        start.assert_called_once_with(8410)


# --- forwarded HTTP requests -----------------------------------------------


def _daemon(tmp_path: Path, **kwargs: object) -> FastAPI:
    app = create_app(DaemonSettings(_settings_dir=tmp_path, home_dir=tmp_path, **kwargs))

    @app.get("/private")
    async def private():
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    return app


@pytest.mark.unit
class TestApiKeyBehindServe:
    def test_forwarded_request_without_key_is_rejected(self, tmp_path: Path):
        client = TestClient(_daemon(tmp_path, api_key=API_KEY), client=SERVE_PEER)
        assert client.get("/private", headers=TAILNET).status_code == 401

    def test_forwarded_request_with_wrong_key_is_rejected(self, tmp_path: Path):
        client = TestClient(_daemon(tmp_path, api_key=API_KEY), client=SERVE_PEER)
        headers = {**TAILNET, "Authorization": "Bearer nope"}
        assert client.get("/private", headers=headers).status_code == 401

    def test_forwarded_request_with_key_passes(self, tmp_path: Path):
        client = TestClient(_daemon(tmp_path, api_key=API_KEY), client=SERVE_PEER)
        headers = {**TAILNET, "Authorization": f"Bearer {API_KEY}"}
        assert client.get("/private", headers=headers).status_code == 200

    def test_forged_localhost_in_forwarded_chain_is_rejected(self, tmp_path: Path):
        client = TestClient(_daemon(tmp_path, api_key=API_KEY), client=SERVE_PEER)
        headers = {"X-Forwarded-For": "127.0.0.1, 100.64.0.7"}
        assert client.get("/private", headers=headers).status_code == 401

    def test_untrusted_loopback_proxy_is_rejected(self, tmp_path: Path):
        app = _daemon(tmp_path, api_key=API_KEY, trusted_proxies=[])
        client = TestClient(app, client=SERVE_PEER)
        assert client.get("/private", headers=TAILNET).status_code == 401

    def test_direct_local_request_still_passes(self, tmp_path: Path):
        client = TestClient(_daemon(tmp_path, api_key=API_KEY), client=SERVE_PEER)
        assert client.get("/private").status_code == 200


# --- WebSocket ---------------------------------------------------------------


def _ws_ok(client: TestClient, headers: dict[str, str] | None = None) -> bool:
    try:
        with client.websocket_connect("/ws", headers=headers or {}) as ws:
            return ws.receive_text() == "hello"
    except WebSocketDisconnect:
        return False


@pytest.mark.unit
class TestWebSocketBehindServe:
    def test_forwarded_websocket_without_key_is_rejected(self, tmp_path: Path):
        client = TestClient(_daemon(tmp_path, api_key=API_KEY), client=SERVE_PEER)
        assert not _ws_ok(client, TAILNET)

    def test_forwarded_websocket_with_wrong_key_is_rejected(self, tmp_path: Path):
        client = TestClient(_daemon(tmp_path, api_key=API_KEY), client=SERVE_PEER)
        assert not _ws_ok(client, {**TAILNET, "Authorization": "Bearer nope"})

    def test_forwarded_websocket_with_key_passes(self, tmp_path: Path):
        client = TestClient(_daemon(tmp_path, api_key=API_KEY), client=SERVE_PEER)
        assert _ws_ok(client, {**TAILNET, "Authorization": f"Bearer {API_KEY}"})

    def test_local_websocket_passes(self, tmp_path: Path):
        client = TestClient(_daemon(tmp_path, api_key=API_KEY), client=SERVE_PEER)
        assert _ws_ok(client)

    def test_session_websocket_needs_valid_cookie(self, tmp_path: Path):
        app = _daemon(tmp_path, auth_enabled=True)
        app.state.auth_verify_session = lambda t: "u" if t == "valid" else None
        client = TestClient(app, client=SERVE_PEER)
        assert not _ws_ok(client, TAILNET)
        assert not _ws_ok(client, {**TAILNET, "Cookie": "amplifier_session=bad"})
        assert _ws_ok(client, {**TAILNET, "Cookie": "amplifier_session=valid"})

    def test_session_websocket_without_verifier_is_rejected(self, tmp_path: Path):
        client = TestClient(_daemon(tmp_path, auth_enabled=True), client=SERVE_PEER)
        assert not _ws_ok(client, {**TAILNET, "Cookie": "amplifier_session=anything"})

    def test_middleware_without_any_auth_rejects_remote(self):
        app = FastAPI()
        app.state.trusted_proxies = {"127.0.0.1"}

        @app.websocket("/ws")
        async def ws(websocket: WebSocket):
            await websocket.accept()
            await websocket.send_text("hello")
            await websocket.close()

        app.add_middleware(WebSocketAuthMiddleware)
        assert not _ws_ok(TestClient(app, client=SERVE_PEER), TAILNET)


# --- session auth without a verifier ----------------------------------------


def _session_app(verify=None) -> FastAPI:  # type: ignore[no-untyped-def]
    app = FastAPI()
    app.state.trusted_proxies = {"127.0.0.1", "::1"}
    if verify is not None:
        app.state.auth_verify_session = verify
    app.add_middleware(SessionAuthMiddleware)

    @app.get("/private")
    async def private():
        return {"ok": True}

    return app


@pytest.mark.unit
class TestSessionAuthFailsClosed:
    def test_missing_verifier_rejects_remote(self):
        client = TestClient(_session_app(), client=SERVE_PEER)
        resp = client.get("/private", headers={**TAILNET, "Cookie": "amplifier_session=x"})
        assert resp.status_code == 503

    def test_missing_verifier_still_allows_local(self):
        client = TestClient(_session_app(), client=SERVE_PEER)
        assert client.get("/private").status_code == 200

    def test_verifier_present_accepts_valid_cookie(self):
        client = TestClient(_session_app(lambda t: "u" if t == "ok" else None), client=SERVE_PEER)
        headers = {**TAILNET, "Cookie": "amplifier_session=ok"}
        assert client.get("/private", headers=headers).status_code == 200
