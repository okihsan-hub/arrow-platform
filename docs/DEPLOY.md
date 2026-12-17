# Canlıya alma — kullanıcıları etkilemeden

Canlı yapı (Aralık 2026 itibarıyla dışarıdan görülen):
- `license.arrowbilisim.com` → nginx → FastAPI (restoran programları buraya bağlanır)
- `admin.arrowbilisim.com` → nginx → Next.js admin paneli (+ `/api`)
- `lisans.` ve `yonetim.arrowbilisim.com` → Vercel'de proje yok (DEPLOYMENT_NOT_FOUND)

Her adım ayrı yapılabilir ve geri alınabilir. Restoran programları sadece API'yi kullanır;
admin paneli yeniden başlarken restoranlar etkilenmez.

## Adım 0 — Yedek (zorunlu)
`./scripts/deploy.sh` bunu otomatik yapar (`backups/db-*.sql.gz`). Elle:
```bash
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' | gzip > yedek.sql.gz
```

## Adım 1 — Kodu güncelle
```bash
cd /path/to/arrow-platform
ADMIN_RESTART_CMD="pm2 restart <admin-süreç-adı>" ./scripts/deploy.sh main
```
Betik: yedek alır → `git pull` → API'yi yeniden derler → `/api/health` kontrol eder →
**ayağa kalkmazsa eski sürüme otomatik döner**. Migration'lar (0009, 0010) sadece tablo/sütun ekler.

> Sunucu docker-compose kullanmıyorsa (ör. systemd + uvicorn) söyleyin, betiği ona göre uyarlayalım.

## Adım 2 — nginx
```bash
sudo cp deploy/nginx-security.conf /etc/nginx/snippets/arrow-security.conf
# iki server bloğuna:  include /etc/nginx/snippets/arrow-security.conf;
sudo nginx -t && sudo systemctl reload nginx
```
Sonra `.env` içine `TRUST_PROXY_HEADERS=true` ekleyip `docker compose up -d api`.
Kontrol: `curl -sI https://license.arrowbilisim.com/api/health | grep -i strict`

## Adım 3 — .env (production değerleri)
```
APP_ENV=production
LICENSE_HMAC_SECRET=<en az 32 karakter rastgele>      # openssl rand -hex 32
JWT_SECRET_KEY=<en az 32 karakter rastgele>            # DEĞİŞTİRİRSENİZ admin'ler yeniden giriş yapar, restoranlar etkilenmez
CORS_ORIGINS=https://admin.arrowbilisim.com
POSTGRES_PASSWORD=<güçlü şifre>                        # mevcut DB'de şifre ayrıca ALTER USER ile değişmeli
LICENSE_RESPONSE_SIGNING_KEY=<python -m app.gen_signing_key çıktısı>
LICENSE_REQUIRE_SIGNATURE=false                        # ⚠ true yapılırsa imza GÖNDERMEYEN eski sürümler "lisans geçersiz" alıp KİLİTLENİR — tüm restoranlar güncellenmeden açmayın
API_BIND=127.0.0.1                                     # nginx aynı sunucudaysa
```
⚠ `APP_ENV=production` iken `LICENSE_HMAC_SECRET` 32 karakterden kısaysa API **açılmaz** — önce secret'ı yazın.

## Adım 4 — DNS
`lisans` ve `yonetim` kayıtlarını silin ya da sunucuya yönlendirin. Vercel'i gösterip boş duran kayıt
alt alan adı ele geçirme (subdomain takeover) riskidir.

## Geri alma
```bash
git checkout <önceki-commit> && docker compose up -d --build api
gunzip -c backups/db-XXXX.sql.gz | docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB"'   # sadece gerekirse
```
