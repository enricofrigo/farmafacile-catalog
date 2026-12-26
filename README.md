# FarmaFacile Catalog Builder

Pipeline open-source che scarica e pre-processa periodicamente i dataset ufficiali italiani (**AIFA Open Data** e **Repertorio Dispositivi Medici — Ministero della Salute**) generando archivi SQLite compatti (`.sqlite.gz`) e un `manifest.json` pubblicati su **GitHub Releases** per l'app Android [FarmaFacile](https://github.com/enricofrigo/farmafacile).

## Come funziona

1. **Scheduling automatico trimestrale**: `.github/workflows/build-catalog.yml` gira il 1° gennaio, 1° aprile, 1° luglio e 1° ottobre alle `03:00 UTC` (oltre a poter essere lanciato manualmente da *Actions → Build & Publish Catalog Snapshot → Run workflow*).
2. **Preprocessing (`scripts/build_catalog.py`)**:
   - Scarica `confezioni_fornitura.csv` da AIFA e lo normalizza in due tabelle: `aifa_drugs` (chiave `codFarmaco` a 6 cifre, eliminando ~25 MB di URL e metadati ripetuti) e `aifa_packages` (chiave `aic` a 9 cifre).
   - Risolve e scarica lo ZIP più recente del Repertorio Dispositivi Medici (RDM) dal portale Open Data del Ministero della Salute e genera `medical_devices`.
   - Applica controlli di integrità (`PRAGMA integrity_check`, validazione anti-HTML/ZIP, soglie minime di record) prima di comprimere in `.sqlite.gz` deterministico (`mtime=0`).
   - Genera `manifest.json` con versione, URL immutabili del tag di release, dimensioni compresse/decompresse e hash `SHA-256`.
3. **Distribuzione via GitHub Releases**:
   - L'app scarica sempre il manifesto stabile:
     `https://github.com/enricofrigo/farmafacile-catalog/releases/latest/download/manifest.json`
   - Da lì ricava gli URL immutabili degli archivi (es. `.../releases/download/catalog-2027.01/aifa_catalog_v1.sqlite.gz`), evitando race condition durante i download con `Range`.
   - Le ultime 4 release trimestrali (~1 anno) vengono conservate automaticamente.

## Primo caricamento su GitHub

```bash
cd tools/farmafacile-catalog
git init -b main
git remote add origin https://github.com/enricofrigo/farmafacile-catalog.git
git add .
git commit -m "Initial catalog builder pipeline and quarterly release workflow"
git push -u origin main
```

Dopo il push:
1. Vai su **Actions → Build & Publish Catalog Snapshot → Run workflow**.
2. Puoi fare prima un giro di prova con `dry_run: true` per verificare tempi, conteggi e dimensioni reali.
3. Poi lancialo con `dry_run: false` per pubblicare la prima release ufficiale.

## Firma crittografica opzionale (Ed25519)

Per firmare automaticamente `manifest.json` (generando `manifest.json.sig`):

```bash
python3 - <<'PY'
import base64
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

priv = Ed25519PrivateKey.generate()
pub = priv.public_key()
print("PRIVATE (GitHub Secret CATALOG_SIGNING_PRIVATE_KEY_B64):")
print(base64.b64encode(priv.private_bytes(
    serialization.Encoding.Raw,
    serialization.PrivateFormat.Raw,
    serialization.NoEncryption(),
)).decode())
print("\nPUBLIC (embed in Android app):")
print(base64.b64encode(pub.public_bytes(
    serialization.Encoding.Raw,
    serialization.PublicFormat.Raw,
)).decode())
PY
```

Salva la chiave privata in **Settings → Secrets and variables → Actions → `CATALOG_SIGNING_PRIVATE_KEY_B64`**.

## Test locali

```bash
python3 -m unittest discover -s tests -v
```

## Licenza e attribuzione dei dati

- **Dati AIFA**: Agenzia Italiana del Farmaco — Open Data (`confezioni_fornitura.csv`), rilasciati con licenza [CC-BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- **Dati Dispositivi Medici (RDM)**: Ministero della Salute — Open Data.
