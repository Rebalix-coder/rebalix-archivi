#!/usr/bin/env python3
"""Archiviatore mensile dell'Osservatorio «PAC gratuito ed ETF senza commissioni».

Scarica le liste UFFICIALI a zero commissioni dei 5 broker che le pubblicano
per-ISIN (Fineco, Moneyfarm, BG Saxo, Directa, XTB), le archivia con data,
rigenera l'indice del cerca-ETF e i conteggi della tabella comparativa, e se
qualcosa è cambiato committa + deploya (worktree pulito, come l'archiviatore
LifeStrategy). La PROSA delle schede resta editoriale: questo script tocca SOLO
lib/blog/broker-zero-isin-index.json e lib/blog/broker-zero-counts.json.

Fail-soft per fonte: se una fonte non risponde o il conteggio è anomalo
(<60% del mese prima o sotto il minimo assoluto) si TIENE il dato precedente di
quel broker e si segnala l'errore nel battito del guardiano — mai pubblicare un
crollo che in realtà è un cambio di formato della fonte.

Stato per fonte (gen 2027): `fonti` in broker-zero-counts.json distingue, per ogni
elenco (Directa: PAC e acquisti singoli separati), ultimo tentativo, ultima
acquisizione riuscita, data dichiarata dalla fonte ed esito. Un tentativo fallito
conserva dati E data dell'ultima riuscita. `updated` e' solo la data di elaborazione.

Uso: python3 _archiver.py [--dry-run] [--force] [--no-deploy] [--solo=unita,unita]
Cadenza: SETTIMANALE dal 14 ago 2026 (timer systemd sulla VPS; prima: mensile).
Le liste cambiano anche a metà mese e il deploy parte solo se qualcosa è
cambiato davvero, quindi girare più spesso costa zero e riduce la finestra
di scostamento da 30 a 7 giorni. La guardia in _state.json è A GIORNI
(salta se l'ultimo giro ok ha meno di 4 giorni, salvo --force).
"""
import os, re, sys, json, time, shutil, tempfile, datetime, subprocess, urllib.request, html as htmllib

os.environ["PATH"] = "/usr/local/bin:/opt/homebrew/bin:" + os.environ.get("PATH", "")

ARCHIVE = os.path.expanduser("~/backups/rebalix-broker-zero-archivio")
REPO = os.path.expanduser("~/progetti/rebalix")
INDEX_REL = "lib/blog/broker-zero-isin-index.json"
COUNTS_REL = "lib/blog/broker-zero-counts.json"
GIT = shutil.which("git") or "/usr/bin/git"
VERCEL = shutil.which("vercel") or "/usr/local/bin/vercel"
PDFTOTEXT = shutil.which("pdftotext") or "/opt/homebrew/bin/pdftotext"

DRY = "--dry-run" in sys.argv
FORCE = "--force" in sys.argv
NO_DEPLOY = "--no-deploy" in sys.argv
# --solo: interroga solo queste unita'; le altre tengono dati E stato, senza risultare tentate
SOLO = next((set(a.split("=", 1)[1].split(",")) for a in sys.argv if a.startswith("--solo=")), None)
TODAY = datetime.date.today()
YM = f"{TODAY:%Y-%m}"
SNAPDIR = os.path.join(ARCHIVE, "snapshots", YM)

ISIN_RE = re.compile(r"\b([A-Z]{2}[A-Z0-9]{9}[0-9])\b")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"}

# soglie di sanità: sotto il minimo assoluto (o <60% del giro prima) la fonte è "sospetta"
MIN_COUNTS = {"fineco": 100, "moneyfarm": 200, "bgsaxo": 100, "directa_pac": 400, "directa_spot": 400, "xtb": 500}

def log(msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M}  {msg}"
    print(line)
    if not DRY:
        with open(os.path.join(ARCHIVE, "_archiver.log"), "a") as f:
            f.write(line + "\n")

def fetch(url, dest=None, min_size=500, timeout=120):
    # NB: scarica e salva ANCHE in dry-run (i parser devono poter leggere i file);
    # il dry riguarda solo scritture nel repo, stato, deploy e battito.
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if len(data) < min_size:
        raise RuntimeError(f"risposta sospetta ({len(data)}B) da {url}")
    if dest:
        with open(dest, "wb") as f:
            f.write(data)
    return data

def pdf_text(pdf_path):
    out = subprocess.run([PDFTOTEXT, "-layout", pdf_path, "-"], capture_output=True, timeout=300)
    if out.returncode != 0:
        raise RuntimeError(f"pdftotext fallito su {pdf_path}")
    return out.stdout.decode("utf-8", errors="ignore")

MESI = {"gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5, "giugno": 6,
        "luglio": 7, "agosto": 8, "settembre": 9, "ottobre": 10, "novembre": 11, "dicembre": 12}

def parse_data_it(s):
    m = re.search(r"(\d{1,2})\s+([A-Za-z]+)\s+(20\d\d)", s)
    if not m or m.group(2).lower() not in MESI:
        return None
    return datetime.date(int(m.group(3)), MESI[m.group(2).lower()], int(m.group(1)))

# ── Parser per fonte: ognuno ritorna (entries_broker, names) ──────────────────
# entries_broker: {isin: [[canale, soglia, scadenza], ...]} — il broker id lo aggiunge il chiamante.

LISTA_FINO = {}  # unita' -> ultimo giorno di validita' scritto nella lista (solo liste a periodo)

def fine_periodo(txt):
    """'... in promozione dal 01.12.2026 al 31.12.2026' -> '2026-12-31'. Con sezioni a date
    diverse vale la PRIMA che finisce; None se la lista non dichiara un periodo."""
    date = re.findall(r"promozione\s+dal\s+\d{2}\.\d{2}\.\d{4}\s+al\s+(\d{2})\.(\d{2})\.(\d{4})", txt)
    return min(f"{a}-{m}-{g}" for g, m, a in date) if date else None

def src_fineco(snap):
    pdf = os.path.join(snap, "fineco-promo.pdf")
    fetch("https://images.fineco.it/cms/mail/immagini/docs/2022_Promo_ETF/PromoETFZeroCommissioni_Lista.pdf",
          pdf, min_size=50_000)
    txt = pdf_text(pdf)
    LISTA_FINO["fineco"] = fine_periodo(txt)
    entries, names = {}, {}
    for line in txt.splitlines():
        m = ISIN_RE.search(line)
        if not m or not line.strip().startswith(m.group(1)):
            continue
        isin = m.group(1)
        entries.setdefault(isin, [["both", 0, "M"]])
        parts = re.split(r"\s{2,}", line.strip())
        if len(parts) >= 2 and len(parts[1]) > 12:
            names.setdefault(isin, parts[1][:80])
    return entries, names

def src_moneyfarm(snap):
    # Ago 2026: dal /pac-diy/ è sparito il link al bundle T&C per-ISIN (lì ora c'è solo
    # la promo generale «Promo Pricing ETF» a 0,95 €, SENZA liste); il bundle con i
    # regolamenti per-emittente vive su /conto-trading/. Cerchiamo su entrambe le pagine.
    link = None
    for page_url in ("https://www.moneyfarm.com/it/pac-diy/",
                     "https://www.moneyfarm.com/it/conto-trading/"):
        try:
            page = fetch(page_url, timeout=90).decode("utf-8", errors="ignore")
        except Exception as e:
            log(f"[moneyfarm] pagina {page_url} non leggibile ({e}) — provo la prossima")
            continue
        m = re.search(r'href="(https://[^"]*T_and_C[^"]*\.pdf)"', page)
        if m:
            link = m.group(1)
            break
    if not link:
        raise RuntimeError("bundle T&C per-ISIN non trovato (né su /pac-diy/ né su /conto-trading/)")
    pdf = os.path.join(snap, "moneyfarm-tc.pdf")
    fetch(link, pdf, min_size=100_000)
    txt = pdf_text(pdf)
    # Set 2026: il PDF Moneyfarm e' cosparso di caratteri a larghezza zero (U+200B e
    # simili) usati anche AL POSTO degli spazi veri: sostituirli con uno spazio (NON
    # rimuoverli: "valida(zw)(zw)dal" diventerebbe "validadal") ripristina date,
    # marcatori LISTA e colonne dei nomi. Senza questa pulizia: 0 promo leggibili.
    txt = re.sub(r"[\u200b\u200c\u200d\ufeff\u00ad]+", " ", txt)
    parts = re.split(r"REGOLAMENTO DELL.INIZIATIVA", txt)[1:]
    if not parts:
        # documento sbagliato (es. la promo pricing generale): meglio un errore parlante
        # subito che un conteggio-zero a valle
        raise RuntimeError(f"PDF senza sezioni REGOLAMENTO ({link}): non è il bundle per-ISIN")
    entries, names = {}, {}
    for part in parts:
        # la riga di validita' puo' avere spazi multipli (residuo degli zero-width)
        # o andare a capo: si cerca sul testo appiattito, con spazi tolleranti
        flat = re.sub(r"\s+", " ", part)
        v = re.search(r"valida\s+dal\s+(.{4,30}?)\s+(?:fino\s+)?al\s+(.{4,30}?)\s*\(", flat)
        fine = parse_data_it(v.group(2)) if v else None
        if not fine or fine < TODAY:
            continue  # promo scaduta o data illeggibile: fuori (come da T&C)
        fine_iso = fine.isoformat()
        l2 = part.find("LISTA 2")
        lista1, lista2 = part[: l2 if l2 > 0 else len(part)], part[l2:] if l2 > 0 else ""
        for mm in ISIN_RE.finditer(lista1):
            entries.setdefault(mm.group(1), []).append(["spot", 1000, fine_iso])
        for mm in ISIN_RE.finditer(lista2):
            entries.setdefault(mm.group(1), []).append(["pac", 0, fine_iso])
        for line in part.splitlines():
            mm = ISIN_RE.search(line)
            if mm and line.strip().startswith(mm.group(1)):
                cols = re.split(r"\s{2,}", line.strip())
                if len(cols) >= 3:
                    names.setdefault(mm.group(1), " ".join(cols[2:])[:80])
    return entries, names

def src_bgsaxo(snap):
    dest = os.path.join(snap, "bgsaxo-list.html")
    data = fetch("https://www.home.saxo/it-it/rates-and-conditions/autoinvest-etf-list", dest,
                 min_size=20_000, timeout=300).decode("utf-8", errors="ignore")
    entries, names = {}, {}
    for m in re.finditer(r"<td>([^<]{8,90})</td><td>([A-Z]{2}[A-Z0-9]{9}[0-9])</td>", data):
        isin = m.group(2)
        entries.setdefault(isin, [["pac", 0, ""]])
        names.setdefault(isin, htmllib.unescape(m.group(1))[:80])
    return entries, names

DIRECTA_SPOT_SKIP = ("VONTOBEL", "BNP PARIBAS")  # accordi-certificati: fuori perimetro ETF

# Gen 2027: le API v1 rispondono 410 dal 29/10/2026. Le v2 sono quelle usate dal sito nuovo.
# EMIT=ALL e' essenziale: senza, la risposta e' l'elenco dei FILTRI per emittente.
DIRECTA_API = "https://www.directa.it/api/v2/tabelle/{}?EMIT=ALL"

def directa_righe(snap, tabella, campi):
    grezzo = fetch(DIRECTA_API.format(tabella), os.path.join(snap, f"directa-{tabella}.json"), timeout=120)
    rows = json.loads(grezzo)
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        raise RuntimeError(f"Directa {tabella}: la risposta non e' un elenco")
    manca = [c for c in campi if any(c not in r for r in rows)]
    if manca:
        raise RuntimeError(f"Directa {tabella}: campi assenti {manca} (filtri al posto degli strumenti?)")
    buone = [r for r in rows if ISIN_RE.fullmatch(r["Isin"] or "")]
    if len(buone) != len(rows):
        log(f"[directa_{tabella}] {len(rows) - len(buone)} righe senza ISIN valido, escluse")
    return buone

def directa_soglia(v):
    """Euro interi, oppure None se la fonte non indica la soglia (scrive proprio «None»)."""
    if v is None or str(v).strip() in ("", "None"):
        return None
    n = float(v)
    if n < 0 or n != int(n):
        raise RuntimeError(f"Directa feezero: soglia illeggibile {v!r}")
    return int(n)

def directa_scadenza(v):
    v = (v or "").strip()
    if not v or re.fullmatch(r"20\d\d-\d\d-\d\d", v):
        return v
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(20\d\d)", v)
    if not m:
        raise RuntimeError(f"Directa feezero: scadenza illeggibile {v!r}")
    return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"

def src_directa_pac(snap):
    entries, names = {}, {}
    for r in directa_righe(snap, "pac", ("Isin", "Descrizione")):
        entries.setdefault(r["Isin"], [["pac", 0, ""]])
        if r["Descrizione"]:
            names.setdefault(r["Isin"], r["Descrizione"][:80])
    return entries, names

def src_directa_spot(snap):
    """Una riga per ogni condizione DISTINTA (soglia, scadenza) dello stesso ISIN. La sigla non
    entra: dove le soglie sono due (GraniteShares) la fonte ripete la stessa sigla su entrambe."""
    cond, names = {}, {}
    for r in directa_righe(snap, "feezero", ("Isin", "EMIT", "Descrizione", "Scadenza",
                                             "Soglia_minima", "Solo_in_acquisto")):
        if r["EMIT"].strip().upper().startswith(DIRECTA_SPOT_SKIP):
            continue
        # i testi del sito dicono «sugli acquisti»: una condizione diversa va guardata prima
        if str(r["Solo_in_acquisto"]).lower() != "true":
            raise RuntimeError(f"Directa feezero: {r['Isin']} non e' «solo in acquisto»: condizione nuova da gestire")
        k = (directa_soglia(r["Soglia_minima"]), directa_scadenza(r["Scadenza"]))
        cond.setdefault(r["Isin"], {}).setdefault(k)
        if r["Descrizione"]:
            names.setdefault(r["Isin"], r["Descrizione"][:80])
    entries = {}
    for isin, c in cond.items():
        ordinate = sorted(c, key=lambda k: (k[0] is None, k[0] or 0, k[1]))
        entries[isin] = [["spot", t, e] for t, e in ordinate]
    return entries, names

def src_xtb(snap):
    docs = fetch("https://www.xtb.com/it/specifiche-dello-strumento/documenti", timeout=90
                 ).decode("utf-8", errors="ignore")
    m = re.search(r'href="([^"]*Tabella_Strumenti_OMI[^"]*\.pdf)"', docs)
    if not m:
        raise RuntimeError("PDF Tabella OMI non trovato nella pagina documenti XTB")
    url = m.group(1)
    if url.startswith("/"):
        url = "https://www.xtb.com" + url
    pdf = os.path.join(snap, "xtb-omi.pdf")
    fetch(url, pdf, min_size=200_000, timeout=300)
    txt = pdf_text(pdf)
    hdrs = list(re.finditer(r"\n\s*Diritti Frazionari relativi a ETF, ETN, ETC\s*\n", txt))
    if not hdrs:
        raise RuntimeError("sezione Diritti Frazionari ETF non trovata nel PDF XTB")
    sec = txt[hdrs[-1].end():]
    entries, names = {}, {}
    for line in sec.splitlines():
        mm = ISIN_RE.search(line)
        if not mm:
            continue
        isin = mm.group(1)
        entries.setdefault(isin, [["both", 0, ""]])
        parts = re.split(r"\s{2,}", line.strip())
        try:
            i = next(k for k, p in enumerate(parts) if ISIN_RE.fullmatch(p))
            if i >= 2 and len(parts[i - 1]) > 8:
                names.setdefault(isin, parts[i - 1][:80])
        except StopIteration:
            pass
    return entries, names

# ── Unita' di acquisizione e stato per fonte ──────────────────────────────────
# (unita', broker, canali, funzione). Directa ha due elenchi indipendenti: uno puo'
# riuscire e l'altro no, e ciascuno tiene i propri dati e la propria data.
UNITA = [
    ("fineco", "fineco", ["both"], src_fineco),
    ("moneyfarm", "moneyfarm", ["pac", "spot"], src_moneyfarm),
    ("bgsaxo", "bgsaxo", ["pac"], src_bgsaxo),
    ("directa_pac", "directa", ["pac"], src_directa_pac),
    ("directa_spot", "directa", ["spot"], src_directa_spot),
    ("xtb", "xtb", ["both"], src_xtb),
]

def fonti_note(state, counts):
    """Per ogni unita' lo stato piu' recente fra _state.json e il file del repo."""
    note = {}
    for origine in (counts.get("fonti") or {}, state.get("fonti") or {}):
        for u, f in origine.items():
            if u not in note or (f.get("ultimo_tentativo") or "") >= (note[u].get("ultimo_tentativo") or ""):
                note[u] = f
    return note

def stato_fonte(prima, broker, canali, riuscita):
    return {
        "broker": broker,
        "canali": canali,
        "ultimo_tentativo": TODAY.isoformat(),
        "ultima_riuscita": TODAY.isoformat() if riuscita else (prima or {}).get("ultima_riuscita"),
        # nessuna delle fonti attuali dichiara una data dell'elenco: null, mai dedotta
        "data_dichiarata": None if riuscita else (prima or {}).get("data_dichiarata"),
        "esito": "ok" if riuscita else "fallito",
    }

# ── Guardiano ─────────────────────────────────────────────────────────────────

def send_heartbeat(errori, modules, data_date):
    if DRY:
        log(f"[heartbeat] (dry) errori={errori} moduli_ok={sum(1 for v in modules.values() if v)}/{len(modules)}")
        return
    try:
        secret = None
        with open(os.path.join(REPO, ".env.local")) as f:
            for line in f:
                if line.startswith("CRON_SECRET="):
                    secret = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        if not secret:
            log("!! [heartbeat] CRON_SECRET non trovato — salto")
            return
        payload = json.dumps({"name": "broker-zero", "ok": errori == 0, "errors_count": errori,
                              "metrics": {"host": os.uname().nodename, "modules": modules, "data_date": data_date}}).encode()
        req = urllib.request.Request("https://rebalix.com/api/heartbeat", data=payload, method="POST",
                                     headers={"Authorization": f"Bearer {secret}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            log(f"[heartbeat] inviato ({r.status})")
    except Exception as e:
        log(f"!! [heartbeat] invio fallito (non blocca): {e}")

def autodeploy(files):
    """Commit dei SOLI file generati + push + deploy da worktree pulito (pattern LS)."""
    if DRY or NO_DEPLOY:
        log("[deploy] saltato (dry/no-deploy)")
        return True
    branch = subprocess.run([GIT, "-C", REPO, "rev-parse", "--abbrev-ref", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
    if branch != "main":
        log(f"[deploy] branch {branch} ≠ main — salto per sicurezza")
        return True
    try:
        subprocess.run([GIT, "-C", REPO, "add", "--"] + files, check=True)
        if subprocess.run([GIT, "-C", REPO, "diff", "--cached", "--quiet", "--"] + files).returncode == 0:
            log("[deploy] file invariati — nessun deploy")
            return True
        msg = ("data(blog-broker-zero): refresh automatico liste a zero commissioni\n\n"
               "Rigenerati dall'archiviatore mensile dell'osservatorio broker.\n\n"
               "Co-Authored-By: Claude Fable 5 <noreply@anthropic.com>")
        subprocess.run([GIT, "-C", REPO, "commit", "-m", msg, "--"] + files, check=True)
        log("[deploy] commit dei dati rigenerati")
        # ANTI-RETROCESSIONE (lezione 13 ago 2026): con più macchine che pushano, deployare
        # una base non allineata a origin/main retrocede in prod il lavoro delle altre.
        # Rebase + push obbligatori: se una delle due fallisce, deploy ANNULLATO (False → guardiano).
        if subprocess.run([GIT, "-C", REPO, "fetch", "origin", "main"]).returncode != 0:
            log("!! [deploy] fetch origin fallito — deploy ANNULLATO (base non verificabile)"); return False
        if subprocess.run([GIT, "-C", REPO, "rebase", "-X", "theirs", "origin/main"]).returncode != 0:
            subprocess.run([GIT, "-C", REPO, "rebase", "--abort"])
            log("!! [deploy] rebase su origin/main fallito — deploy ANNULLATO (risolvere a mano)"); return False
        if subprocess.run([GIT, "-C", REPO, "push", "origin", "main"]).returncode != 0:
            log("!! [deploy] push fallito DOPO il rebase — deploy ANNULLATO (mai deployare una base non pushata)"); return False
        head = subprocess.run([GIT, "-C", REPO, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        wt = tempfile.mkdtemp(prefix="rebalix-deploy-")
        try:
            subprocess.run([GIT, "-C", REPO, "worktree", "add", "--detach", wt, head], check=True)
            vsrc = os.path.join(REPO, ".vercel")
            if os.path.isdir(vsrc):
                shutil.copytree(vsrc, os.path.join(wt, ".vercel"))
            # 9 set 2026 (porta unica, ok Linus — quarto del calendario; primo giro col cancello: gio 17/9):
            # il deploy passa da scripts/deploy-prod.sh --no-push — prova negativa,
            # typecheck e SUITE INTERA come cancello prima del build, poi prebuilt + sonde.
            # Suite rossa = moduli committati e pushati ma NON deployati (return False ->
            # battito rosso, il guardiano avvisa). node_modules e .env.local dal clone.
            shutil.copy2(os.path.join(REPO, ".env.local"), os.path.join(wt, ".env.local"))
            os.symlink(os.path.join(REPO, "node_modules"), os.path.join(wt, "node_modules"))
            r = subprocess.run(["/bin/bash", "scripts/deploy-prod.sh", "--no-push"],
                               cwd=wt, capture_output=True, text=True, timeout=2400)
            for line in ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-12:]:
                log("[deploy] " + line.strip())
            if r.returncode == 0:
                log(f"[deploy] deploy prod OK via deploy-prod.sh ({head[:8]})")
                return True
            log(f"!! [deploy] CANCELLO deploy-prod.sh: exit {r.returncode} ({head[:8]}) - moduli su GitHub ma NON in produzione (voluto se suite/typecheck rossi)")
            return False
        finally:
            subprocess.run([GIT, "-C", REPO, "worktree", "remove", "--force", wt])
    except Exception as e:
        log(f"!! auto-deploy fallito: {e}")
        return False

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    state_path = os.path.join(ARCHIVE, "_state.json")
    state = json.load(open(state_path)) if os.path.exists(state_path) else {}
    last_ok = state.get("last_ok", "")
    if not FORCE and last_ok:
        try:
            giorni = (TODAY - datetime.date.fromisoformat(last_ok)).days
        except ValueError:
            giorni = 999
        if giorni < 4:  # cadenza settimanale: il RunAtLoad/riavvio non deve raddoppiare i giri
            log(f"ultimo giro ok {last_ok} ({giorni}g fa) — niente da fare (usa --force per rifare)")
            return
    if SOLO is not None and not SOLO <= {u for u, *_ in UNITA}:
        raise SystemExit(f"--solo: unita' sconosciute {sorted(SOLO - {u for u, *_ in UNITA})}")
    os.makedirs(SNAPDIR, exist_ok=True)
    log(f"=== giro {YM} avviato (dry={DRY}) ===")

    old = json.load(open(os.path.join(REPO, INDEX_REL)))
    old_counts = json.load(open(os.path.join(REPO, COUNTS_REL)))
    old_by_broker = {}
    for isin, rows in old["entries"].items():
        for b, *resto in rows:
            old_by_broker.setdefault(b, {}).setdefault(isin, []).append(resto)

    modules, errori = {}, 0
    fresh = {}
    prima = fonti_note(state, old_counts)
    fonti = {}

    for unita, broker, canali, fn in UNITA:
        vecchi = {}
        for isin, rows in old_by_broker.get(broker, {}).items():
            mie = [r for r in rows if r[0] in canali]
            if mie:
                vecchi[isin] = mie
        if SOLO is not None and unita not in SOLO:
            fresh[unita] = (vecchi, {})
            if unita in prima:
                fonti[unita] = prima[unita]
            continue
        try:
            entries, names = fn(SNAPDIR)
            prev_n = len(vecchi)
            if len(entries) < MIN_COUNTS[unita] or (prev_n and len(entries) < 0.6 * prev_n):
                raise RuntimeError(f"conteggio anomalo: {len(entries)} (prima {prev_n}) — formato cambiato?")
            fresh[unita] = (entries, names)
            modules[unita] = True
            log(f"[{unita}] ok: {len(entries)} ISIN")
        except Exception as e:
            log(f"!! [{unita}] {e} — TENGO il dato del giro precedente")
            modules[unita] = False
            errori += 1
            fresh[unita] = (vecchi, {})
        fonti[unita] = stato_fonte(prima.get(unita), broker, canali, modules[unita])
        fino = LISTA_FINO.get(unita) if modules[unita] else (prima.get(unita) or {}).get("lista_fino")
        if fino:
            fonti[unita]["lista_fino"] = fino

    # ricompone indice: entries {isin: [[b,c,t,e],...]} + nomi
    entries, names = {}, {}
    for unita, broker, _, _ in UNITA:
        for isin, rows in fresh[unita][0].items():
            for r in rows:
                entries.setdefault(isin, []).append([broker, *r])
    for unita in ["directa_pac", "bgsaxo", "moneyfarm", "fineco", "xtb"]:
        for isin, nm in fresh[unita][1].items():
            if isin in entries:
                names.setdefault(isin, nm)
    for isin, nm in old.get("names", {}).items():  # non perdere nomi già noti
        if isin in entries:
            names.setdefault(isin, nm)
    for isin, nm in fresh["directa_spot"][1].items():  # per ultimi: la fonte li tronca a 30 caratteri
        if isin in entries:
            names.setdefault(isin, nm)

    # diff per broker (entrati/usciti) — per il log e per counts.json
    diff = {}
    for broker in ["fineco", "moneyfarm", "bgsaxo", "directa", "xtb"]:
        old_set = set(old_by_broker.get(broker, {}))
        new_set = {i for u, b, _, _ in UNITA if b == broker for i in fresh[u][0]}
        added, removed = len(new_set - old_set), len(old_set - new_set)
        if added or removed:
            diff[broker] = {"in": added, "out": removed}
            log(f"[diff] {broker}: +{added} −{removed}")

    # Si pubblica se cambiano le liste oppure l'ESITO di una fonte (riuscita↔fallita). Se cambia
    # solo la data di una verifica riuscita non parte un deploy: la data nuova resta in
    # _state.json e quella sul sito e' al piu' prudente, mai piu' recente del vero.
    # Cambia anche se la lista a periodo viene rinnovata con gli stessi titoli: senza, il sito
    # continuerebbe a darla per finita.
    def esiti(f):
        return {u: (v.get("esito"), v.get("lista_fino")) for u, v in f.items()}
    changed = (dict(sorted(entries.items())) != dict(sorted(old["entries"].items()))
               or esiti(fonti) != esiti(old_counts.get("fonti") or {}))
    state["fonti"] = fonti
    if not changed:
        log("liste invariate rispetto al giro precedente — indice fermo, nessun deploy")
        if not DRY:
            if SOLO is None:  # un giro parziale non deve far saltare quello settimanale
                state["last_ok"] = TODAY.isoformat()
            json.dump(state, open(state_path, "w"))
        send_heartbeat(errori, {**modules, "deploy": True}, old["updated"])
        log("=== giro completato (invariato) ===")
        return

    counts = {
        "updated": TODAY.isoformat(),
        "counts": {
            "fineco": len(fresh["fineco"][0]),
            "directa": len(fresh["directa_pac"][0]),
            "bgsaxo": len(fresh["bgsaxo"][0]),
            "moneyfarm": len(fresh["moneyfarm"][0]),
        },
        "diff": diff,
        "fonti": fonti,
    }
    new_index = {"updated": TODAY.isoformat(), "entries": dict(sorted(entries.items())), "names": names}
    if DRY:
        log(f"[dry] scriverei indice ({len(entries)} ISIN) e counts {counts['counts']}")
    else:
        json.dump(new_index, open(os.path.join(REPO, INDEX_REL), "w"), separators=(",", ":"), ensure_ascii=False)
        json.dump(counts, open(os.path.join(REPO, COUNTS_REL), "w"), indent=2, ensure_ascii=False)
        log(f"indice rigenerato: {len(entries)} ISIN, {len(names)} nomi; counts {counts['counts']}")

    deploy_ok = autodeploy([INDEX_REL, COUNTS_REL])
    if not deploy_ok:
        errori += 1
    if not DRY:
        if SOLO is None and (errori == 0 or deploy_ok):
            state["last_ok"] = TODAY.isoformat()
        json.dump(state, open(state_path, "w"))
    send_heartbeat(errori, {**modules, "deploy": deploy_ok}, TODAY.isoformat())
    log(f"=== giro completato ({errori} errori) ===")

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"!!! ERRORE FATALE: {e}")
        send_heartbeat(99, {"fatal": False}, None)
        raise
