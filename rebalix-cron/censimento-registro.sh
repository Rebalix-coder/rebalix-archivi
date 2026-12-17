#!/bin/bash
# Censimento di meta mese del registro ETF (giorno 17, VPS) — decisione Linus 13 ago 2026:
# dimezza la latenza sui nuovi lanci. ingest-etf-registry + (dal 17 ago) i factsheet
# degli OBBLIGAZIONARI ri-archiviati e le metriche obbligazionarie rilette: gli
# emittenti pubblicano il mensile verso il 5-15, il giro del giorno 2 trova ancora
# quello vecchio. I documenti/KID dei neonati arrivano col giro pieno del giorno 2.
# Battito con nome PROPRIO (required nel guardiano: solo «censimento»).
set -u
REPO="$HOME/progetti/rebalix"
LOG="$HOME/backups/rebalix-etf-registry-archivio/_censimento.log"
log() { echo "[$(date "+%Y-%m-%d %H:%M")] $*" >> "$LOG"; }
cd "$REPO"
log "=== censimento meta mese avviato ==="
if node scripts/ingest-etf-registry.mjs --commit >> "$LOG" 2>&1; then OK=true; ERR=0; log "censimento OK"; else OK=false; ERR=1; log "!! censimento FALLITO"; fi
# MOTORE subito dopo il registro (correzione sessione Database ETF, 18 ago): registro
# aggiornato + motore vecchio = tabelle divergenti -> il guardiano di coerenza delle
# 17:30 canta scarti DURI (TER motore != registro). Nel runner mensile il motore e'
# l'ultimo passo apposta; qui lo stesso principio. Modulo proprio nel battito.
# TD anche a meta mese (9 set 2026, deciso Linus): le cedole UBS entrate il 4/9 hanno
# lasciato 16 classi Dist con TD sbagliata in scheda fino al ricalcolo del 9/9 — con la
# TD anche il 17 la finestra si dimezza. PRIMA del motore (che legge td_1y). Non blocca.
TD=false
log "tracking-difference SALTATA per decisione di Linus (RBL-062, solo censimento del 17/12/2026): non lanciata"  # RBL-062: riga provvisoria, l'originale sta nella copia di riserva accanto a questo file
MT=false
log "motore SALTATO per decisione di Linus (RBL-062, solo censimento del 17/12/2026): non lanciato e non contato come errore; registro e motore possono divergere"  # RBL-062: riga provvisoria, l'originale sta nella copia di riserva accanto a questo file
# factsheet freschi degli obbligazionari (solo hash cambiati) + metriche dichiarate
# (duration/rating/scadenze). Non bloccano il battito del censimento: moduli propri.
FS=false; BM=false; DS=false
if timeout 3h node scripts/archive-etf-documents.mjs --commit --solo-factsheet --solo-obbligazionari >> "$LOG" 2>&1; then FS=true; log "factsheet obbligazionari OK"; else log "!! archivio factsheet obbligazionari FALLITO (non blocca)"; fi
log "bond-metrics SALTATO per decisione di Linus (RBL-062, solo censimento del 17/12/2026): non lanciato"  # RBL-062: riga provvisoria, l'originale sta nella copia di riserva accanto a questo file
# Serie storica della duration DICHIARATA (7 ott 2026, richiesta Linus): etf_registry.duration_mod
# viene sovrascritta a ogni giro — qui la si fotografa in etf_duration_storico (append,
# ON CONFLICT DO NOTHING: rilanci nello stesso giorno innocui). Disegno: docs/duration-storico.md
if timeout 10m node scripts/snapshot-etf-duration.mjs --commit >> "$LOG" 2>&1; then DS=true; log "duration-storico OK"; else log "!! duration-storico FALLITO (non blocca)"; fi
SECRET=$(grep "^CRON_SECRET=" "$REPO/.env.local" | head -1 | cut -d= -f2- | tr -d "\"" | tr -d "'")
curl -s -m 30 -X POST https://rebalix.com/api/heartbeat -H "Authorization: Bearer $SECRET" -H "Content-Type: application/json" \
  -d "{\"name\":\"etf-registry-censimento\",\"ok\":$OK,\"errors_count\":$ERR,\"metrics\":{\"host\":\"$(hostname)\",\"modules\":{\"censimento\":$OK,\"motore\":$MT,\"tracking-difference\":$TD,\"factsheet-bond\":$FS,\"bond-metrics\":$BM,\"duration-storico\":$DS},\"data_date\":\"$(date +%F)\"}}" >> "$LOG" 2>&1 && log "[heartbeat] inviato"
[ "$OK" = true ]
