# FarmaFacile Catalog Builder

Pipeline open-source che scarica e pre-processa periodicamente i dataset ufficiali italiani (**AIFA Open Data** e **Repertorio Dispositivi Medici — Ministero della Salute**) generando archivi SQLite compatti (`.sqlite.gz`) e un `manifest.json` pubblicati su **GitHub Releases** per l'app Android [FarmaFacile](https://github.com/enricofrigo/farmafacile).

## Come funziona

1. **Scheduling automatico trimestrale**: `.github/workflows/build-catalog.yml` gira il 1° gennaio, 1° aprile, 1° luglio e 1° ottobre alle `03:00 UTC` (oltre a poter essere lanciato manualmente da *Actions → Build & Publish Catalog Snapshot → Run workflow*).
2. **Preprocessing (`scripts/build_catalog.py`)**:
   - Scarica `confezioni_fornitura.csv` da AIFA e lo normalizza in due tabelle: `aifa_drugs` (chiave `codFarmaco` a 6 cifre, eliminando ~25 MB di URL e metadati ripetuti) e `aifa_packages` (chiave `aic` a 9 cifre).
   - Risolve e scarica lo ZIP più recente del Repertorio Dispositivi Medici (RDM) dal portale Open Data del Ministero della Salute e lo normalizza in `medical_devices`, `rdm_manufacturers` e `rdm_cnd`.
   - Applica controlli di integrità (`PRAGMA integrity_check`, validazione anti-HTML/ZIP, soglie minime di record) prima di comprimere in `.sqlite.gz` deterministico (`mtime=0`).
   - Genera `manifest.json` con versione, URL immutabili del tag di release, dimensioni compresse/decompresse e hash `SHA-256`.
3. **Distribuzione via GitHub Releases**:
   - L'app scarica sempre il manifesto stabile:
     `https://github.com/enricofrigo/farmafacile-catalog/releases/latest/download/manifest.json`
   - Da lì ricava gli URL immutabili degli archivi (es. `.../releases/download/catalog-2027.01/aifa_catalog_v1.sqlite.gz`), evitando race condition durante i download con `Range`.
   - Le ultime 4 release trimestrali (~1 anno) vengono conservate automaticamente.

## Test locali

```bash
python3 -m unittest discover -s tests -v
```

## Licenza e attribuzione dei dati

- **Dati AIFA**: Agenzia Italiana del Farmaco — Open Data (`confezioni_fornitura.csv`), rilasciati con licenza [CC-BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- **Dati Dispositivi Medici (RDM)**: Ministero della Salute — Open Data.
