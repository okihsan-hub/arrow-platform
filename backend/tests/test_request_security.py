"""Rate limit, HMAC istek imzası ve Ed25519 cevap imzası — geriye dönük uyum dahil."""
from __future__ import annotations

import base64
import json
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives import serialization
from fastapi.testclient import TestClient

from app.config import clear_settings_cache
from app.main import create_app
from app.request_security import expected_request_signature

HMAC_SECRET = "test-hmac-secret-for-pytest-only-32chars"


@pytest.fixture()
def client():
    clear_settings_cache()
    return TestClient(create_app())


def _auth(client: TestClient) -> dict[str, str]:
    res = client.post("/api/auth/login", json={"email": "test-admin@arrowbilisim.com", "password": "TestAdmin123!"})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _new_license(client: TestClient, max_devices: int = 2) -> str:
    h = _auth(client)
    cust = client.post("/api/customers", headers=h, json={"company_name": f"Sec Test {time.time_ns()}"}).json()
    lic = client.post(
        "/api/licenses", headers=h, json={"customer_id": cust["id"], "plan": "demo", "max_devices": max_devices}
    )
    assert lic.status_code == 201, lic.text
    return lic.json()["license_key"]


def _signed_headers(key: str, device: str, *, nonce: str = "n-1", ts: int | None = None, secret: str = HMAC_SECRET):
    ts_s = str(ts if ts is not None else int(time.time()))
    sig = expected_request_signature(secret, license_key=key, device_id=device, timestamp=ts_s, nonce=nonce)
    return {"X-Timestamp": ts_s, "X-Nonce": nonce, "X-Signature": sig}


# --- Geriye dönük uyumluluk ---


def test_unsigned_request_still_works_by_default(client: TestClient):
    key = _new_license(client)
    body = {"license_key": key, "device_id": "PC-1", "device_name": "Kasa"}
    res = client.post("/api/public/licenses/activate", json=body)
    assert res.status_code == 200 and res.json()["ok"] is True
    data = res.json()
    assert data["signature"] is None and data["signed_payload"] is None  # anahtar yoksa imza yok
    res = client.post("/api/public/licenses/validate", json={"license_key": key, "device_id": "PC-1"})
    assert res.json()["ok"] is True


# --- HMAC ---


def test_valid_signature_accepted(client: TestClient):
    key = _new_license(client)
    res = client.post(
        "/api/public/licenses/activate",
        json={"license_key": key, "device_id": "PC-1", "device_name": "Kasa"},
        headers=_signed_headers(key, "PC-1"),
    )
    assert res.json()["ok"] is True


def test_wrong_signature_rejected(client: TestClient):
    key = _new_license(client)
    res = client.post(
        "/api/public/licenses/activate",
        json={"license_key": key, "device_id": "PC-1", "device_name": "Kasa"},
        headers=_signed_headers(key, "PC-1", secret="wrong-secret"),
    )
    assert res.json()["ok"] is False
    assert res.json()["message"] == "Invalid request signature"


def test_replayed_nonce_rejected(client: TestClient):
    key = _new_license(client)
    body = {"license_key": key, "device_id": "PC-1", "device_name": "Kasa"}
    headers = _signed_headers(key, "PC-1", nonce="same")
    assert client.post("/api/public/licenses/activate", json=body, headers=headers).json()["ok"] is True
    res = client.post("/api/public/licenses/activate", json=body, headers=headers)
    assert res.json()["ok"] is False and "nonce" in res.json()["message"]


def test_old_timestamp_rejected(client: TestClient):
    key = _new_license(client)
    res = client.post(
        "/api/public/licenses/validate",
        json={"license_key": key, "device_id": "PC-1"},
        headers=_signed_headers(key, "PC-1", ts=int(time.time()) - 3600),
    )
    assert res.json()["ok"] is False and "timestamp" in res.json()["message"]


def test_signature_required_mode(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    key = _new_license(client)
    monkeypatch.setenv("LICENSE_REQUIRE_SIGNATURE", "true")
    clear_settings_cache()
    try:
        res = client.post("/api/public/licenses/validate", json={"license_key": key, "device_id": "PC-1"})
        assert res.json()["ok"] is False and res.json()["message"] == "Request signature required"
    finally:
        monkeypatch.delenv("LICENSE_REQUIRE_SIGNATURE")
        clear_settings_cache()


# --- Cevap imzası ---


def test_response_is_signed_when_key_configured(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    key = _new_license(client)
    priv = Ed25519PrivateKey.generate()
    raw = priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    monkeypatch.setenv("LICENSE_RESPONSE_SIGNING_KEY", base64.b64encode(raw).decode())
    clear_settings_cache()
    try:
        res = client.post(
            "/api/public/licenses/activate",
            json={"license_key": key, "device_id": "PC-9", "device_name": "Kasa"},
            headers={"X-Nonce": "client-nonce-1"},
        )
        data = res.json()
        assert data["signature_alg"] == "Ed25519"
        payload_bytes = base64.b64decode(data["signed_payload"])
        pub: Ed25519PublicKey = priv.public_key()
        pub.verify(base64.b64decode(data["signature"]), payload_bytes)  # hata atmazsa geçerli
        payload = json.loads(payload_bytes)
        assert payload["ok"] is True
        assert payload["license_key"] == key
        assert payload["device_id"] == "PC-9"
        assert payload["nonce"] == "client-nonce-1"
        assert "server_time" in payload
    finally:
        monkeypatch.delenv("LICENSE_RESPONSE_SIGNING_KEY")
        clear_settings_cache()


def test_invalid_signing_key_does_not_break_service(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    key = _new_license(client)
    monkeypatch.setenv("LICENSE_RESPONSE_SIGNING_KEY", "not-base64!!")
    clear_settings_cache()
    try:
        res = client.post("/api/public/licenses/activate", json={"license_key": key, "device_id": "X", "device_name": "X"})
        assert res.status_code == 200 and res.json()["ok"] is True and res.json()["signature"] is None
    finally:
        monkeypatch.delenv("LICENSE_RESPONSE_SIGNING_KEY")
        clear_settings_cache()


# --- Rate limit ---


def test_login_locks_after_repeated_failures(client: TestClient):
    for _ in range(10):
        res = client.post("/api/auth/login", json={"email": "victim@arrowbilisim.com", "password": "bad"})
        assert res.status_code == 401
    res = client.post("/api/auth/login", json={"email": "victim@arrowbilisim.com", "password": "bad"})
    assert res.status_code == 429
    # Başka hesap etkilenmez
    assert client.post("/api/auth/login", json={"email": "test-admin@arrowbilisim.com", "password": "TestAdmin123!"}).status_code == 200


def test_license_key_guessing_is_limited(client: TestClient):
    for i in range(30):
        res = client.post("/api/public/licenses/validate", json={"license_key": f"FAKE-{i}", "device_id": "D"})
        assert res.status_code == 200
    res = client.post("/api/public/licenses/validate", json={"license_key": "FAKE-X", "device_id": "D"})
    # 503: Arrow Restaurant 4xx'i "lisans geçersiz" sayıp kilitliyor, 5xx'i çevrimdışı tolerans sayıyor
    assert res.status_code == 503


def test_proxy_ip_does_not_block_everyone(monkeypatch: pytest.MonkeyPatch):
    """nginx aynı makinedeyken (127.0.0.1) ve TRUST_PROXY_HEADERS kapalıyken IP limiti uygulanmamalı."""
    clear_settings_cache()
    client = TestClient(create_app(), client=("127.0.0.1", 50000))
    for i in range(40):
        res = client.post("/api/public/licenses/validate", json={"license_key": f"FAKE-{i}", "device_id": "D"})
        assert res.status_code == 200


def test_trusted_proxy_uses_real_ip(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    clear_settings_cache()
    try:
        client = TestClient(create_app(), client=("127.0.0.1", 50000))
        for i in range(30):
            client.post(
                "/api/public/licenses/validate",
                json={"license_key": f"FAKE-{i}", "device_id": "D"},
                headers={"X-Real-IP": "203.0.113.5"},
            )
        blocked = client.post(
            "/api/public/licenses/validate", json={"license_key": "FAKE-Y", "device_id": "D"}, headers={"X-Real-IP": "203.0.113.5"}
        )
        other = client.post(
            "/api/public/licenses/validate", json={"license_key": "FAKE-Z", "device_id": "D"}, headers={"X-Real-IP": "203.0.113.6"}
        )
        assert blocked.status_code == 503
        assert other.status_code == 200
    finally:
        monkeypatch.delenv("TRUST_PROXY_HEADERS")
        clear_settings_cache()


def test_per_key_limit_never_returns_4xx(client: TestClient):
    key = _new_license(client)
    client.post("/api/public/licenses/activate", json={"license_key": key, "device_id": "PC-1", "device_name": "K"})
    codes = {
        client.post("/api/public/licenses/validate", json={"license_key": key, "device_id": "PC-1"}).status_code
        for _ in range(70)
    }
    assert codes <= {200, 503}
