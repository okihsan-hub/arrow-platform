"""Production güvenlik kontrolleri — startup."""
from __future__ import annotations

import logging

from app.config import Settings

logger = logging.getLogger(__name__)

_WEAK_HMAC_SECRETS = frozenset(
    {
        "",
        "change-me",
        "change-me-insecure-default-hmac-secret",
        "dev-change-me-in-production",
    }
)

_MIN_HMAC_SECRET_LEN = 32


def assert_license_hmac_secret_for_environment(settings: Settings) -> None:
    env = (settings.app_env or "development").strip().lower()
    secret = (settings.license_hmac_secret or "").strip()

    if env in {"development", "dev", "test", "testing", "local"}:
        if secret in _WEAK_HMAC_SECRETS or len(secret) < _MIN_HMAC_SECRET_LEN:
            logger.warning(
                "[STARTUP SECURITY] %s ortamında zayıf LICENSE_HMAC_SECRET kullanılıyor (geliştirme/test)",
                env,
            )
        return

    if env in {"production", "prod"}:
        if secret in _WEAK_HMAC_SECRETS or len(secret) < _MIN_HMAC_SECRET_LEN:
            raise RuntimeError(
                "LICENSE_HMAC_SECRET production ortamında en az 32 karakter olmalı ve "
                "varsayılan değer olmamalı."
            )
        return

    logger.warning("[STARTUP SECURITY] Bilinmeyen APP_ENV=%s — HMAC kontrolü atlandı", env)


def warn_missing_hardening(settings: Settings) -> None:
    env = (settings.app_env or "").strip().lower()
    if env not in {"production", "prod"}:
        return
    if not (settings.license_response_signing_key or "").strip():
        logger.warning("[STARTUP SECURITY] LICENSE_RESPONSE_SIGNING_KEY yok — lisans cevapları imzasız")
    if settings.cors_origins.strip() == "*":
        logger.warning("[STARTUP SECURITY] CORS_ORIGINS='*' — production'da alan adlarıyla sınırlayın")
    if settings.jwt_secret_key.startswith(("change-me", "dev-change-me")) or len(settings.jwt_secret_key) < 32:
        logger.warning("[STARTUP SECURITY] JWT_SECRET_KEY zayıf/varsayılan")


def run_startup_security_checks(settings: Settings) -> None:
    assert_license_hmac_secret_for_environment(settings)
    warn_missing_hardening(settings)
