"""Ed25519 cevap imzası anahtar çifti üretir.

Kullanım: python -m app.gen_signing_key
- ÖZEL anahtarı sadece sunucu .env dosyasına koyun (LICENSE_RESPONSE_SIGNING_KEY). Asla istemciye/repoya koymayın.
- AÇIK anahtarı Arrow Restaurant programının içine gömün; cevap imzasını onunla doğrular.
"""
from __future__ import annotations

import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def main() -> None:
    key = Ed25519PrivateKey.generate()
    priv = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    print("# Sunucu .env (GİZLİ):")
    print(f"LICENSE_RESPONSE_SIGNING_KEY={base64.b64encode(priv).decode()}")
    print()
    print("# İstemciye gömülecek açık anahtar (base64, 32 bayt):")
    print(base64.b64encode(pub).decode())


if __name__ == "__main__":
    main()
