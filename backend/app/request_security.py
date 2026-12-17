"""Public uç noktalar için güvenlik: rate limit, istek imzası (HMAC), cevap imzası (Ed25519).

Geriye dönük uyumluluk:
- İmzasız istekler, LICENSE_REQUIRE_SIGNATURE=false iken eskisi gibi kabul edilir.
- Cevaba yalnızca yeni alanlar eklenir (signed_payload, signature, ...); eski istemciler yok sayar.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, Request, status

from app.config import get_settings

logger = logging.getLogger(__name__)


# --- İstemci IP ---

_warned_untrusted_proxy = False


def client_ip(request: Request) -> str | None:
    """Rate limit için güvenilir istemci IP'si; güvenilir değilse None.

    TRUST_PROXY_HEADERS=false iken bağlantı loopback/özel ağdan geliyorsa (ör. aynı makinedeki nginx)
    tüm müşteriler tek IP gibi görünür; bu durumda IP bazlı limit uygulanmaz (toplu engellemeyi önler).
    """
    global _warned_untrusted_proxy
    settings = get_settings()
    if settings.trust_proxy_headers:
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
        xff = request.headers.get("x-forwarded-for") or ""
        # Son değer bizim proxy'mizin eklediği adrestir; ilk değerler istemci tarafından sahtelenebilir.
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]

    host = request.client.host if request.client else None
    if not host:
        return None
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host  # testclient vb.
    if (addr.is_loopback or addr.is_private) and not settings.trust_proxy_headers:
        if not _warned_untrusted_proxy:
            logger.warning(
                "[RATE LIMIT] İstek %s adresinden geliyor (proxy?). IP bazlı limit devre dışı; "
                "nginx arkasındaysanız TRUST_PROXY_HEADERS=true ayarlayın.",
                host,
            )
            _warned_untrusted_proxy = True
        return None
    return host


# --- Rate limit (bellek içi, kayan pencere) ---


class SlidingWindowLimiter:
    def __init__(self, name: str, limit: int, window_seconds: int) -> None:
        self.name = name
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._hits.setdefault(key, deque())
        cutoff = now - self.window
        while q and q[0] <= cutoff:
            q.popleft()
        return q

    def is_limited(self, key: str | None) -> bool:
        if not key or not get_settings().rate_limit_enabled:
            return False
        now = time.monotonic()
        with self._lock:
            return len(self._prune(key, now)) >= self.limit

    def hit(self, key: str | None) -> None:
        if not key or not get_settings().rate_limit_enabled:
            return
        now = time.monotonic()
        with self._lock:
            self._prune(key, now).append(now)
            if len(self._hits) > 50_000:  # bellek koruması
                for k in [k for k, q in self._hits.items() if not q][:25_000]:
                    self._hits.pop(k, None)

    def check_and_hit(self, key: str | None, *, status_code: int = 429) -> None:
        """Limit aşıldıysa hata (varsayılan 429), değilse sayacı artır."""
        if self.is_limited(key):
            logger.warning("[RATE LIMIT] %s key=%s", self.name, key)
            raise_too_many_requests(self.window, status_code=status_code)
        self.hit(key)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


# Lisans activate/validate için 503: Arrow Restaurant istemcisi 4xx'i "lisans geçersiz" sayıp
# lisansı inactive kaydediyor (restoran kilitlenir); 5xx'i "sunucuya ulaşılamadı" sayıp çevrimdışı
# toleransla çalışmaya devam ediyor. Bu yüzden bu uçlarda limit cevabı ASLA 4xx olmamalı.
LICENSE_LIMIT_STATUS = status.HTTP_503_SERVICE_UNAVAILABLE


def raise_too_many_requests(retry_after: int, *, status_code: int = status.HTTP_429_TOO_MANY_REQUESTS) -> None:
    raise HTTPException(
        status_code=status_code,
        detail="Çok fazla istek. Lütfen biraz sonra tekrar deneyin.",
        headers={"Retry-After": str(retry_after)},
    )


# Limitler normal kullanımın çok üstünde tutuldu.
login_fail_by_email = SlidingWindowLimiter("login_fail_email", limit=10, window_seconds=15 * 60)
login_by_ip = SlidingWindowLimiter("login_ip", limit=30, window_seconds=15 * 60)
license_by_key = SlidingWindowLimiter("license_key", limit=60, window_seconds=60)
license_not_found_by_ip = SlidingWindowLimiter("license_not_found_ip", limit=30, window_seconds=10 * 60)
public_request_by_ip = SlidingWindowLimiter("public_request_ip", limit=20, window_seconds=60 * 60)
public_request_by_machine = SlidingWindowLimiter("public_request_machine", limit=10, window_seconds=60 * 60)

ALL_LIMITERS = (
    login_fail_by_email,
    login_by_ip,
    license_by_key,
    license_not_found_by_ip,
    public_request_by_ip,
    public_request_by_machine,
)


def reset_rate_limits() -> None:
    for limiter in ALL_LIMITERS:
        limiter.reset()


# --- İstek imzası (HMAC-SHA256) ---

_NONCE_TTL_SECONDS = 15 * 60
_seen_nonces: dict[str, float] = {}
_nonce_lock = threading.Lock()


def _consume_nonce(nonce: str) -> bool:
    now = time.monotonic()
    with _nonce_lock:
        if len(_seen_nonces) > 100_000:
            for k in [k for k, exp in _seen_nonces.items() if exp <= now]:
                _seen_nonces.pop(k, None)
        exp = _seen_nonces.get(nonce)
        if exp is not None and exp > now:
            return False
        _seen_nonces[nonce] = now + _NONCE_TTL_SECONDS
        return True


def expected_request_signature(secret: str, *, license_key: str, device_id: str, timestamp: str, nonce: str) -> str:
    msg = f"{license_key}{device_id}{timestamp}{nonce}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_request_signature(request: Request, *, license_key: str, device_id: str) -> str | None:
    """None: kabul. Aksi halde hata nedeni.

    Başlıklar: X-Timestamp (unix sn), X-Nonce, X-Signature (hex)
    İmza: HMAC_SHA256(LICENSE_HMAC_SECRET, license_key + device_id + timestamp + nonce)
    """
    settings = get_settings()
    signature = (request.headers.get("x-signature") or "").strip().lower()
    if not signature:
        return "signature_required" if settings.license_require_signature else None

    timestamp = (request.headers.get("x-timestamp") or "").strip()
    nonce = (request.headers.get("x-nonce") or "").strip()
    if not timestamp or not nonce or len(nonce) > 128:
        return "invalid_signature"
    try:
        ts = int(timestamp)
    except ValueError:
        return "invalid_signature"
    if abs(int(time.time()) - ts) > settings.license_signature_max_skew_seconds:
        return "timestamp_out_of_range"

    expected = expected_request_signature(
        settings.license_hmac_secret, license_key=license_key, device_id=device_id, timestamp=timestamp, nonce=nonce
    )
    if not hmac.compare_digest(expected, signature):
        return "invalid_signature"
    if not _consume_nonce(nonce):
        return "replayed_nonce"
    return None


def reset_nonces() -> None:
    with _nonce_lock:
        _seen_nonces.clear()


# --- Cevap imzası (Ed25519) ---

_signer_cache: tuple[str | None, Any] = (None, None)


def _get_signer():
    global _signer_cache
    raw = (get_settings().license_response_signing_key or "").strip()
    if not raw:
        return None
    if _signer_cache[0] == raw:
        return _signer_cache[1]
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    signer = None
    try:
        seed = base64.b64decode(raw, validate=True)
        signer = Ed25519PrivateKey.from_private_bytes(seed)
    except Exception:  # noqa: BLE001 — bozuk anahtar servisi düşürmesin
        logger.error("[RESPONSE SIGNING] LICENSE_RESPONSE_SIGNING_KEY geçersiz; cevaplar imzasız dönecek")
    _signer_cache = (raw, signer)
    return signer


def response_signing_public_key_b64() -> str | None:
    signer = _get_signer()
    if signer is None:
        return None
    from cryptography.hazmat.primitives import serialization

    pub = signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(pub).decode("ascii")


def sign_response_fields(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    """Cevaba imza alanlarını ekler. Anahtar yoksa boş dict döner (cevap eskisi gibi).

    İstemci doğrulaması:
      1. signature (base64) değerini, signed_payload (base64) baytları üzerinde açık anahtarla doğrula.
      2. signed_payload'ı JSON olarak çöz ve kararı ONDAN al (ok, license_key, device_id, expires_at...).
      3. server_time saatiyle yakın mı, nonce gönderdiğin X-Nonce ile aynı mı kontrol et.
    """
    signer = _get_signer()
    if signer is None:
        return {}
    body = dict(payload)
    body["server_time"] = datetime.now(timezone.utc).isoformat()
    body["nonce"] = (request.headers.get("x-nonce") or "").strip() or None
    data = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    sig = signer.sign(data)
    return {
        "signed_payload": base64.b64encode(data).decode("ascii"),
        "signature": base64.b64encode(sig).decode("ascii"),
        "signature_alg": "Ed25519",
    }
