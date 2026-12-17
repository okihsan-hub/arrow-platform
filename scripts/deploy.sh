#!/usr/bin/env bash
# Arrow lisans platformu — güvenli deploy (yedek + sağlık kontrolü + otomatik geri dönüş)
# Kullanım (sunucuda, repo kökünde):  ./scripts/deploy.sh [dal]     (varsayılan: main)
# Opsiyonel: ADMIN_RESTART_CMD="pm2 restart arrow-admin" ./scripts/deploy.sh
set -euo pipefail

BRANCH="${1:-main}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

API_PORT="$(grep -E '^API_PORT=' .env 2>/dev/null | cut -d= -f2 || true)"; API_PORT="${API_PORT:-9000}"
HEALTH_URL="http://127.0.0.1:${API_PORT}/api/health"
log() { echo "[deploy $(date +%H:%M:%S)] $*"; }

[ -f .env ] || { log "HATA: .env yok. Önce .env oluşturun (docs/DEPLOY.md)."; exit 1; }
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  log "HATA: Sunucuda commit edilmemiş değişiklik var. Kaybolmasın diye durdum:"; git status --short; exit 1
fi

# 1) Veritabanı yedeği
mkdir -p backups
if docker compose ps --status running db >/dev/null 2>&1 && docker compose ps --status running db | grep -q db; then
  F="backups/db-$(date +%Y%m%d-%H%M%S).sql.gz"
  log "Veritabanı yedeği: $F"
  docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' | gzip > "$F"
  [ -s "$F" ] || { log "HATA: yedek boş, deploy iptal."; exit 1; }
else
  log "UYARI: db konteyneri çalışmıyor, yedek atlandı."
fi

# 2) Kodu güncelle
PREV="$(git rev-parse HEAD)"
log "Mevcut sürüm: $PREV"
git fetch origin "$BRANCH"
git merge --ff-only "origin/$BRANCH"
NEW="$(git rev-parse HEAD)"
log "Yeni sürüm: $NEW"

# 3) API'yi yeniden başlat (migration'lar konteyner açılışında çalışır; mevcut ve yeni olanlar sadece ekleme yapar)
docker compose up -d --build api

# 4) Sağlık kontrolü, olmazsa geri dön
for i in $(seq 1 30); do
  if curl -fsS "$HEALTH_URL" >/dev/null 2>&1; then
    log "API sağlıklı ✔"
    break
  fi
  if [ "$i" = 30 ]; then
    log "HATA: API 60 sn içinde ayağa kalkmadı. Eski sürüme dönülüyor ($PREV)…"
    docker compose logs --tail 50 api || true
    git checkout -q "$PREV"
    docker compose up -d --build api
    log "Geri dönüldü. Kod 'detached' durumda; sorunu çözünce: git checkout $BRANCH"
    exit 1
  fi
  sleep 2
done

# 5) Admin paneli (restoranları etkilemez; sadece admin birkaç saniye yeniden başlar)
if [ -d admin ] && git diff --quiet "$PREV" "$NEW" -- admin; then
  log "Admin panelinde değişiklik yok, build atlandı."
elif [ -d admin ]; then
  log "Admin paneli derleniyor…"
  (cd admin && npm ci --no-audit --no-fund && npm run build)
  if [ -n "${ADMIN_RESTART_CMD:-}" ]; then
    log "Admin yeniden başlatılıyor: $ADMIN_RESTART_CMD"; eval "$ADMIN_RESTART_CMD"
  else
    log "UYARI: ADMIN_RESTART_CMD verilmedi — admin sürecini elle yeniden başlatın (ör. pm2 restart ...)."
  fi
fi

log "Bitti. Geri almak için: git checkout $PREV && docker compose up -d --build api"
