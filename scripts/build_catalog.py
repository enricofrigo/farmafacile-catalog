#!/usr/bin/env python3
"""Build compact, pre-processed SQLite snapshots for FarmaFacile (AIFA + RDM).

Outputs (gzip-compressed SQLite databases + manifest.json):
  - aifa_catalog_v1.sqlite.gz
  - rdm_catalog_v1.sqlite.gz
  - manifest.json
  - manifest.json.sig (optional Ed25519 detached signature when
    CATALOG_SIGNING_PRIVATE_KEY_B64 is provided)

The generated SQLite files intentionally use only syntax supported by Android
SQLite >= 3.19 (minSdk 26), journal_mode=DELETE, and omit secondary transport
indexes so the Android client can import them quickly via ATTACH DATABASE.
"""

from __future__ import annotations

import argparse
import base64
import csv
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

# Allow very large quoted CSV fields in government datasets
csv.field_size_limit(min(sys.maxsize, 10 * 1024 * 1024))

MANIFEST_VERSION = 1
AIFA_SCHEMA_VERSION = 1
RDM_SCHEMA_VERSION = 1

DEFAULT_AIFA_CSV_URL = "https://drive.aifa.gov.it/farmaci/confezioni_fornitura.csv"
DEFAULT_RDM_INDEX_URL = "https://www.dati.salute.gov.it/it/dataset/dispositivi-medici"
DEFAULT_RDM_FALLBACK_ZIP_URL = (
    "https://www.dati.salute.gov.it/sites/default/files/opendata/"
    "DISPO_RDM_1_20261221_csv.zip"
)

USER_AGENT = "FarmaFacile-CatalogBuilder/1.0 (+https://github.com/enricofrigo/farmafacile-catalog)"

RDM_ABSOLUTE_ZIP_RE = re.compile(
    r"""https?://[^"'\s<>]+DISPO_RDM_1_(\d{8})_csv\.zip""", re.IGNORECASE
)
RDM_RELATIVE_ZIP_RE = re.compile(
    r"""/sites/default/files/opendata/DISPO_RDM_1_(\d{8})_csv\.zip""", re.IGNORECASE
)


@dataclass
class SnapshotStats:
    catalog_type: str
    schema_version: int
    version: str
    filename: str
    url: str
    sha256: str
    compressed_bytes: int
    uncompressed_bytes: int
    record_count: int
    extra_counts: Dict[str, int]
    source_url: str
    source_license: str


def normalize_aic(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) == 9:
        return digits
    if 1 <= len(digits) <= 8:
        return digits.zfill(9)
    if len(digits) > 9:
        return digits[-9:]
    return ""


def normalize_cod_farmaco(raw: Optional[str], normalized_aic: str) -> str:
    if raw:
        digits = "".join(ch for ch in raw if ch.isdigit())
        if 1 <= len(digits) <= 6:
            return digits.zfill(6)
        if len(digits) > 6:
            return digits[-6:]
    return normalized_aic[:6]


def clean_optional(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def create_legacy_tls_ssl_context() -> ssl.SSLContext:
    """Create a certificate-verified TLS >= 1.2 context compatible with PA servers.

    Some Italian government endpoints (e.g. www.dati.salute.gov.it) negotiate
    TLS 1.2 with RSA key exchange (AES256-GCM-SHA384 without ECDHE), which
    OpenSSL 3.5+ on Ubuntu 26.04 excludes from its default cipher list.
    Certificate and hostname verification remain strictly enabled.
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2

    op_legacy = getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
    if op_legacy:
        ctx.options |= op_legacy

    for cipher_spec in (
        "DEFAULT:@SECLEVEL=1:AES256-GCM-SHA384:AES128-GCM-SHA256",
        "DEFAULT:AES256-GCM-SHA384:AES128-GCM-SHA256",
    ):
        try:
            ctx.set_ciphers(cipher_spec)
            break
        except ssl.SSLError:
            continue
    return ctx


def _is_ssl_handshake_error(exc: Exception) -> bool:
    if isinstance(exc, ssl.SSLError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, ssl.SSLError):
        return True
    return False


def open_url(req: urllib.request.Request, *, timeout: int):
    """Open URL with default TLS first, falling back to legacy-compatible TLS on handshake failure."""
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except Exception as exc:
        if not _is_ssl_handshake_error(exc):
            raise
        print(
            f"[info] Standard TLS handshake failed for {req.full_url}; "
            "retrying with TLS 1.2 legacy-cipher compatibility (certificate verification enabled).",
            file=sys.stderr,
            flush=True,
        )
        return urllib.request.urlopen(req, timeout=timeout, context=create_legacy_tls_ssl_context())


def download_file(
    url: str,
    dest_path: Path,
    *,
    retries: int = 4,
    timeout_sec: int = 120,
) -> Path:
    """Download a remote URL to dest_path with basic retry and backoff."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")

    last_error: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
            )
            with open_url(req, timeout=timeout_sec) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise IOError(f"Unexpected HTTP status {status} for {url}")
                with open(part_path, "wb") as out:
                    shutil.copyfileobj(resp, out, length=1024 * 256)
            part_path.replace(dest_path)
            return dest_path
        except Exception as exc:
            last_error = exc
            if part_path.exists():
                part_path.unlink()
            if attempt < retries:
                sleep_sec = 2 * attempt
                print(
                    f"[warn] Download failed ({attempt}/{retries}) for {url}: {exc}. "
                    f"Retrying in {sleep_sec}s...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(sleep_sec)

    raise IOError(f"Failed to download {url} after {retries} attempts: {last_error}")


def validate_csv_not_html(path: Path) -> None:
    if not path.exists() or path.stat().st_size == 0:
        raise ValueError(f"CSV file is missing or empty: {path}")
    with open(path, "rb") as f:
        sample = f.read(512).decode("utf-8", errors="replace").lstrip("\ufeff \t\r\n").lower()
    if sample.startswith("<!doctype html") or sample.startswith("<html") or sample.startswith("<head"):
        raise ValueError(f"Server returned HTML instead of CSV for {path}")


def validate_zip_magic(path: Path) -> None:
    if not path.exists() or path.stat().st_size < 4:
        raise ValueError(f"ZIP file is missing or incomplete: {path}")
    with open(path, "rb") as f:
        magic = f.read(4)
    if magic[:2] != b"PK" or magic[2] not in (3, 5, 7):
        raise ValueError(f"File is not a valid ZIP archive: {path}")


def extract_latest_rdm_zip_url(html: str) -> Optional[str]:
    abs_matches = RDM_ABSOLUTE_ZIP_RE.findall(html)
    if abs_matches:
        best_url: Optional[str] = None
        best_date = ""
        for match in RDM_ABSOLUTE_ZIP_RE.finditer(html):
            date_str = match.group(1)
            if date_str >= best_date:
                best_date = date_str
                best_url = match.group(0)
        return best_url

    rel_best_url: Optional[str] = None
    rel_best_date = ""
    for match in RDM_RELATIVE_ZIP_RE.finditer(html):
        date_str = match.group(1)
        if date_str >= rel_best_date:
            rel_best_date = date_str
            rel_best_url = f"https://www.dati.salute.gov.it{match.group(0)}"
    return rel_best_url


def resolve_rdm_zip_url(
    index_url: str = DEFAULT_RDM_INDEX_URL,
    fallback_url: str = DEFAULT_RDM_FALLBACK_ZIP_URL,
) -> str:
    try:
        req = urllib.request.Request(index_url, headers={"User-Agent": USER_AGENT})
        with open_url(req, timeout=60) as resp:
            html = resp.read().decode("utf-8", errors="replace")
        resolved = extract_latest_rdm_zip_url(html)
        if resolved:
            return resolved
    except Exception as exc:
        print(
            f"[warn] Could not resolve latest RDM URL from index page ({exc}); "
            f"using fallback {fallback_url}",
            file=sys.stderr,
            flush=True,
        )
    return fallback_url


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()


def compress_gzip_deterministic(src_path: Path, dst_path: Path) -> int:
    """Compress src_path into dst_path with mtime=0 for reproducible SHA-256 hashes."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with open(src_path, "rb") as src, open(dst_path, "wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, compresslevel=9, mtime=0) as gz:
            shutil.copyfileobj(src, gz, length=1024 * 256)
    return dst_path.stat().st_size


def finalize_sqlite_db(conn: sqlite3.Connection) -> None:
    conn.commit()
    conn.execute("PRAGMA journal_mode = DELETE;")
    conn.execute("VACUUM;")
    conn.execute("ANALYZE;")
    row = conn.execute("PRAGMA integrity_check;").fetchone()
    if not row or row[0].lower() != "ok":
        raise RuntimeError(f"SQLite integrity check failed: {row}")


def _merge_drug_record(
    existing: Optional[Tuple[str, Optional[str], Optional[str], Optional[str], Optional[str], Optional[str], bool]],
    candidate: Tuple[str, Optional[str], Optional[str], Optional[str], Optional[str], Optional[str], bool],
) -> Tuple[str, Optional[str], Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    """Merge duplicate AIC6 drug rows, preferring 'Autorizzata' and non-null metadata."""
    if existing is None:
        return candidate
    ex_den, ex_pa, ex_ditta, ex_atc, ex_fi, ex_rcp, ex_auth = existing
    ca_den, ca_pa, ca_ditta, ca_atc, ca_fi, ca_rcp, ca_auth = candidate

    if ca_auth and not ex_auth:
        return (
            ca_den or ex_den,
            ca_pa or ex_pa,
            ca_ditta or ex_ditta,
            ca_atc or ex_atc,
            ca_fi or ex_fi,
            ca_rcp or ex_rcp,
            True,
        )
    return (
        ex_den or ca_den,
        ex_pa or ca_pa,
        ex_ditta or ca_ditta,
        ex_atc or ca_atc,
        ex_fi or ca_fi,
        ex_rcp or ca_rcp,
        ex_auth or ca_auth,
    )


def build_aifa_sqlite(
    csv_path: Path,
    sqlite_path: Path,
    *,
    version: str,
    generated_at: str,
    source_url: str,
    min_packages: int,
) -> Tuple[int, int]:
    """Parse AIFA confezioni_fornitura.csv into normalized aifa_drugs + aifa_packages."""
    validate_csv_not_html(csv_path)
    if sqlite_path.exists():
        sqlite_path.unlink()

    drugs: Dict[
        str,
        Tuple[str, Optional[str], Optional[str], Optional[str], Optional[str], Optional[str], bool],
    ] = {}
    packages_batch: List[Tuple[str, str, str, Optional[str], Optional[str], Optional[str]]] = []
    seen_aics: set[str] = set()

    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.execute("PRAGMA page_size = 4096;")
        conn.execute("PRAGMA synchronous = OFF;")
        conn.execute("PRAGMA journal_mode = MEMORY;")

        conn.executescript(
            """
            CREATE TABLE aifa_drugs (
                codFarmaco TEXT NOT NULL PRIMARY KEY,
                denominazione TEXT NOT NULL,
                principioAttivo TEXT,
                ditta TEXT,
                codiceAtc TEXT,
                linkBugiardino TEXT,
                linkRcp TEXT
            );

            CREATE TABLE aifa_packages (
                aic TEXT NOT NULL PRIMARY KEY,
                codFarmaco TEXT NOT NULL,
                descrizione TEXT NOT NULL,
                forma TEXT,
                statoAmministrativo TEXT,
                fornitura TEXT
            );

            CREATE TABLE snapshot_info (
                key TEXT NOT NULL PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )

        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f, delimiter=";", quotechar='"')
            try:
                raw_headers = next(reader)
            except StopIteration as exc:
                raise ValueError("AIFA CSV file is empty (missing header row)") from exc

            header_map = {
                name.strip().lstrip("\ufeff").upper(): idx
                for idx, name in enumerate(raw_headers)
            }

            if "CODICE_AIC" not in header_map or "DENOMINAZIONE" not in header_map:
                raise ValueError(
                    "Invalid AIFA CSV header: CODICE_AIC and DENOMINAZIONE are mandatory"
                )

            idx_aic = header_map["CODICE_AIC"]
            idx_cod_farmaco = header_map.get("COD_FARMACO")
            idx_den = header_map["DENOMINAZIONE"]
            idx_desc = header_map.get("DESCRIZIONE")
            idx_ditta = header_map.get("RAGIONE_SOCIALE")
            idx_stato = header_map.get("STATO_AMMINISTRATIVO")
            idx_forma = header_map.get("FORMA")
            idx_atc = header_map.get("CODICE_ATC")
            idx_pa = header_map.get("PA_ASSOCIATI")
            idx_fornitura = header_map.get("FORNITURA")
            idx_fi = header_map.get("LINK_FI")
            idx_rcp = header_map.get("LINK_RCP")

            def cell(row: List[str], idx: Optional[int]) -> Optional[str]:
                if idx is None or idx >= len(row):
                    return None
                return row[idx]

            for row in reader:
                if not row or len(row) <= idx_aic:
                    continue
                aic = normalize_aic(row[idx_aic].strip())
                if len(aic) != 9:
                    continue

                cod_farmaco = normalize_cod_farmaco(cell(row, idx_cod_farmaco), aic)
                denominazione = (cell(row, idx_den) or "").strip()
                descrizione = (cell(row, idx_desc) or "").strip()
                ditta = clean_optional(cell(row, idx_ditta))
                stato = clean_optional(cell(row, idx_stato))
                forma = clean_optional(cell(row, idx_forma))
                atc = clean_optional(cell(row, idx_atc))
                pa = clean_optional(cell(row, idx_pa))
                fornitura = clean_optional(cell(row, idx_fornitura))
                fi = clean_optional(cell(row, idx_fi))
                rcp = clean_optional(cell(row, idx_rcp))

                is_auth = (stato or "").lower() == "autorizzata"
                drugs[cod_farmaco] = _merge_drug_record(
                    drugs.get(cod_farmaco),
                    (denominazione, pa, ditta, atc, fi, rcp, is_auth),
                )

                seen_aics.add(aic)
                packages_batch.append(
                    (aic, cod_farmaco, descrizione, forma, stato, fornitura)
                )
                if len(packages_batch) >= 10_000:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO aifa_packages
                            (aic, codFarmaco, descrizione, forma, statoAmministrativo, fornitura)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        packages_batch,
                    )
                    packages_batch.clear()

        if packages_batch:
            conn.executemany(
                """
                INSERT OR REPLACE INTO aifa_packages
                    (aic, codFarmaco, descrizione, forma, statoAmministrativo, fornitura)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                packages_batch,
            )
            packages_batch.clear()

        # Insert drugs in deterministic primary key order for reproducible output
        drug_rows = [
            (cod, val[0], val[1], val[2], val[3], val[4], val[5])
            for cod, val in sorted(drugs.items())
        ]
        conn.executemany(
            """
            INSERT INTO aifa_drugs
                (codFarmaco, denominazione, principioAttivo, ditta, codiceAtc, linkBugiardino, linkRcp)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            drug_rows,
        )

        package_count = conn.execute("SELECT COUNT(*) FROM aifa_packages").fetchone()[0]
        drug_count = conn.execute("SELECT COUNT(*) FROM aifa_drugs").fetchone()[0]

        if package_count < min_packages:
            raise ValueError(
                f"AIFA safety threshold failed: imported {package_count} packages "
                f"(minimum required: {min_packages})"
            )

        conn.executemany(
            "INSERT INTO snapshot_info (key, value) VALUES (?, ?)",
            [
                ("schema_version", str(AIFA_SCHEMA_VERSION)),
                ("catalog_type", "aifa"),
                ("version", version),
                ("generated_at", generated_at),
                ("drug_count", str(drug_count)),
                ("package_count", str(package_count)),
                ("source_url", source_url),
            ],
        )

        finalize_sqlite_db(conn)
        return package_count, drug_count
    finally:
        conn.close()


def build_rdm_sqlite(
    zip_path: Path,
    sqlite_path: Path,
    *,
    version: str,
    generated_at: str,
    source_url: str,
    min_devices: int,
) -> Tuple[int, int, int]:
    """Parse Ministero della Salute RDM ZIP archive into normalized SQLite snapshot.

    Normalizes repetitive text columns into lookup tables:
      - rdm_manufacturers(id, name)
      - rdm_cnd(classificazioneCnd, descrizioneCnd)
      - medical_devices(..., manufacturerId, classificazioneCnd, ...)
    """
    validate_zip_magic(zip_path)
    if sqlite_path.exists():
        sqlite_path.unlink()

    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.execute("PRAGMA page_size = 4096;")
        conn.execute("PRAGMA synchronous = OFF;")
        conn.execute("PRAGMA journal_mode = MEMORY;")

        conn.executescript(
            """
            CREATE TABLE rdm_manufacturers (
                id INTEGER NOT NULL PRIMARY KEY,
                name TEXT NOT NULL UNIQUE
            );

            CREATE TABLE rdm_cnd (
                classificazioneCnd TEXT NOT NULL PRIMARY KEY,
                descrizioneCnd TEXT
            );

            CREATE TABLE medical_devices (
                rdmId TEXT NOT NULL PRIMARY KEY,
                denominazioneCommerciale TEXT NOT NULL,
                manufacturerId INTEGER,
                cod_catalogo_fabbr_ass TEXT,
                classificazioneCnd TEXT,
                tipologiaDm TEXT,
                isIscrittoRepertorio INTEGER NOT NULL
            );

            CREATE TABLE snapshot_info (
                key TEXT NOT NULL PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )

        manufacturers: Dict[str, int] = {}
        cnd_map: Dict[str, Optional[str]] = {}
        batch: List[
            Tuple[str, str, Optional[int], Optional[str], Optional[str], Optional[str], int]
        ] = []

        with zipfile.ZipFile(zip_path, "r") as zf:
            csv_entries = [
                info
                for info in zf.infolist()
                if not info.is_dir() and info.filename.lower().endswith(".csv")
            ]
            if not csv_entries:
                raise ValueError(f"No CSV file found inside RDM ZIP archive: {zip_path}")

            for entry in csv_entries:
                with zf.open(entry, "r") as raw_stream:
                    text_stream = io.TextIOWrapper(raw_stream, encoding="utf-8-sig", errors="replace", newline="")
                    reader = csv.reader(text_stream, delimiter=";", quotechar='"')
                    try:
                        raw_headers = next(reader)
                    except StopIteration:
                        continue

                    header_map = {
                        name.strip().lstrip("\ufeff").lower(): idx
                        for idx, name in enumerate(raw_headers)
                    }

                    idx_rdm = header_map.get("progressivo_dm_ass", 1)
                    idx_den = header_map.get("denominazione_commerciale", 12)
                    idx_fab = header_map.get("fabbricante_assemblatore", 8)
                    idx_cat = header_map.get("cod_catalogo_fabbr_ass", 11)
                    idx_cnd = header_map.get("classificazione_cnd", 13)
                    idx_desc_cnd = header_map.get("descrizione_cnd", 14)
                    idx_tip = header_map.get("tipologia_dm", 0)
                    idx_iscr = header_map.get("iscrizione_repertorio", 5)

                    def cell(row: List[str], idx: int) -> Optional[str]:
                        return row[idx] if idx < len(row) else None

                    for row in reader:
                        if not row or len(row) <= idx_rdm:
                            continue
                        rdm_id = (cell(row, idx_rdm) or "").strip()
                        denominazione = (cell(row, idx_den) or "").strip()
                        if not rdm_id or not denominazione:
                            continue

                        fabbricante = clean_optional(cell(row, idx_fab))
                        manufacturer_id: Optional[int] = None
                        if fabbricante is not None:
                            manufacturer_id = manufacturers.get(fabbricante)
                            if manufacturer_id is None:
                                manufacturer_id = len(manufacturers) + 1
                                manufacturers[fabbricante] = manufacturer_id

                        cnd_code = clean_optional(cell(row, idx_cnd))
                        cnd_desc = clean_optional(cell(row, idx_desc_cnd))
                        if cnd_code is not None:
                            existing_desc = cnd_map.get(cnd_code)
                            if existing_desc is None and cnd_desc is not None:
                                cnd_map[cnd_code] = cnd_desc
                            elif cnd_code not in cnd_map:
                                cnd_map[cnd_code] = cnd_desc

                        is_iscritto = 1 if (cell(row, idx_iscr) or "").strip().upper() == "S" else 0
                        batch.append(
                            (
                                rdm_id,
                                denominazione,
                                manufacturer_id,
                                clean_optional(cell(row, idx_cat)),
                                cnd_code,
                                clean_optional(cell(row, idx_tip)),
                                is_iscritto,
                            )
                        )

                        if len(batch) >= 20_000:
                            conn.executemany(
                                """
                                INSERT OR REPLACE INTO medical_devices
                                    (rdmId, denominazioneCommerciale, manufacturerId, cod_catalogo_fabbr_ass,
                                     classificazioneCnd, tipologiaDm, isIscrittoRepertorio)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                                """,
                                batch,
                            )
                            batch.clear()

        if batch:
            conn.executemany(
                """
                INSERT OR REPLACE INTO medical_devices
                    (rdmId, denominazioneCommerciale, manufacturerId, cod_catalogo_fabbr_ass,
                     classificazioneCnd, tipologiaDm, isIscrittoRepertorio)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
            batch.clear()

        conn.executemany(
            "INSERT INTO rdm_manufacturers (id, name) VALUES (?, ?)",
            sorted(((mid, name) for name, mid in manufacturers.items()), key=lambda x: x[0]),
        )
        conn.executemany(
            "INSERT INTO rdm_cnd (classificazioneCnd, descrizioneCnd) VALUES (?, ?)",
            sorted(cnd_map.items(), key=lambda x: x[0]),
        )

        device_count = conn.execute("SELECT COUNT(*) FROM medical_devices").fetchone()[0]
        manufacturer_count = conn.execute("SELECT COUNT(*) FROM rdm_manufacturers").fetchone()[0]
        cnd_count = conn.execute("SELECT COUNT(*) FROM rdm_cnd").fetchone()[0]

        if device_count < min_devices:
            raise ValueError(
                f"RDM safety threshold failed: imported {device_count} devices "
                f"(minimum required: {min_devices})"
            )

        conn.executemany(
            "INSERT INTO snapshot_info (key, value) VALUES (?, ?)",
            [
                ("schema_version", str(RDM_SCHEMA_VERSION)),
                ("catalog_type", "rdm"),
                ("version", version),
                ("generated_at", generated_at),
                ("device_count", str(device_count)),
                ("manufacturer_count", str(manufacturer_count)),
                ("cnd_count", str(cnd_count)),
                ("source_url", source_url),
            ],
        )

        finalize_sqlite_db(conn)
        return device_count, manufacturer_count, cnd_count
    finally:
        conn.close()


def sign_manifest_if_configured(manifest_path: Path) -> Optional[Path]:
    """Optionally sign manifest.json with Ed25519 when CATALOG_SIGNING_PRIVATE_KEY_B64 is set.

    Expected env var format: base64-encoded 32-byte raw Ed25519 private key or PKCS8 PEM.
    """
    raw_key = os.environ.get("CATALOG_SIGNING_PRIVATE_KEY_B64", "").strip()
    if not raw_key:
        return None

    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:
        raise RuntimeError(
            "CATALOG_SIGNING_PRIVATE_KEY_B64 is set, but 'cryptography' package is not installed"
        ) from exc

    key_bytes = base64.b64decode(raw_key)
    if len(key_bytes) == 32:
        private_key = Ed25519PrivateKey.from_private_bytes(key_bytes)
    else:
        loaded = serialization.load_pem_private_key(key_bytes, password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise TypeError("Configured signing key is not an Ed25519 private key")
        private_key = loaded

    signature = private_key.sign(manifest_path.read_bytes())
    sig_path = manifest_path.with_name(manifest_path.name + ".sig")
    sig_path.write_text(base64.b64encode(signature).decode("ascii") + "\n", encoding="utf-8")
    return sig_path


def build_release_asset_url(repo: str, tag: str, filename: str) -> str:
    return f"https://github.com/{repo}/releases/download/{tag}/{filename}"


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    now = datetime.now(timezone.utc)
    default_version = now.strftime("%Y.%m")
    default_tag = f"catalog-{default_version}"

    parser = argparse.ArgumentParser(
        description="Build pre-processed AIFA & RDM SQLite snapshots for FarmaFacile."
    )
    parser.add_argument(
        "--repo",
        default="enricofrigo/farmafacile-catalog",
        help="GitHub owner/repo used to build immutable release download URLs",
    )
    parser.add_argument(
        "--version",
        default=default_version,
        help="Logical catalog version string (default: YYYY.MM)",
    )
    parser.add_argument(
        "--tag",
        default=default_tag,
        help="GitHub Release tag used in asset URLs (default: catalog-YYYY.MM)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("dist"),
        help="Directory where manifest.json and *.sqlite.gz artifacts are written",
    )
    parser.add_argument(
        "--only",
        choices=("all", "aifa", "rdm"),
        default="all",
        help="Build both catalogs or only one (default: all)",
    )
    parser.add_argument(
        "--aifa-csv",
        type=Path,
        default=None,
        help="Optional local path to AIFA CSV (skips remote download)",
    )
    parser.add_argument(
        "--aifa-url",
        default=DEFAULT_AIFA_CSV_URL,
        help="Remote URL for AIFA confezioni_fornitura.csv",
    )
    parser.add_argument(
        "--rdm-zip",
        type=Path,
        default=None,
        help="Optional local path to RDM ZIP (skips remote download)",
    )
    parser.add_argument(
        "--rdm-url",
        default=None,
        help="Optional explicit remote URL for RDM ZIP (skips index scraping)",
    )
    parser.add_argument(
        "--min-aifa-packages",
        type=int,
        default=100_000,
        help="Minimum required AIFA package records (default: 100000)",
    )
    parser.add_argument(
        "--min-rdm-devices",
        type=int,
        default=1_000_000,
        help="Minimum required RDM device records (default: 1000000)",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = parse_args(argv)
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    args.output_dir.mkdir(parents=True, exist_ok=True)

    manifest: Dict[str, object] = {
        "manifestVersion": MANIFEST_VERSION,
        "version": args.version,
        "tag": args.tag,
        "generatedAt": generated_at,
    }

    with tempfile.TemporaryDirectory(prefix="farmafacile_catalog_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)

        if args.only in ("all", "aifa"):
            aifa_source_url = args.aifa_url
            if args.aifa_csv is not None:
                aifa_csv_path = args.aifa_csv
            else:
                print(f"[aifa] Downloading {aifa_source_url} ...")
                aifa_csv_path = download_file(aifa_source_url, tmp_dir / "confezioni_fornitura.csv")

            aifa_sqlite = tmp_dir / f"aifa_catalog_v{AIFA_SCHEMA_VERSION}.sqlite"
            print("[aifa] Building normalized SQLite snapshot ...")
            pkg_count, drug_count = build_aifa_sqlite(
                aifa_csv_path,
                aifa_sqlite,
                version=args.version,
                generated_at=generated_at,
                source_url=aifa_source_url,
                min_packages=args.min_aifa_packages,
            )

            aifa_gz_name = f"aifa_catalog_v{AIFA_SCHEMA_VERSION}.sqlite.gz"
            aifa_gz_path = args.output_dir / aifa_gz_name
            uncompressed_bytes = aifa_sqlite.stat().st_size
            compressed_bytes = compress_gzip_deterministic(aifa_sqlite, aifa_gz_path)
            aifa_sha256 = sha256_file(aifa_gz_path)

            print(
                f"[aifa] Done: {pkg_count:,} packages, {drug_count:,} drugs | "
                f"SQLite {uncompressed_bytes / (1024 * 1024):.2f} MB -> "
                f"GZIP {compressed_bytes / (1024 * 1024):.2f} MB | sha256={aifa_sha256[:12]}..."
            )

            manifest["aifa"] = {
                "version": args.version,
                "schemaVersion": AIFA_SCHEMA_VERSION,
                "filename": aifa_gz_name,
                "url": build_release_asset_url(args.repo, args.tag, aifa_gz_name),
                "sha256": aifa_sha256,
                "compressedBytes": compressed_bytes,
                "uncompressedBytes": uncompressed_bytes,
                "recordCount": pkg_count,
                "drugCount": drug_count,
                "sourceUrl": aifa_source_url,
                "sourceLicense": "AIFA Open Data (CC-BY 4.0)",
            }

        if args.only in ("all", "rdm"):
            if args.rdm_zip is not None:
                rdm_zip_path = args.rdm_zip
                rdm_source_url = args.rdm_url or DEFAULT_RDM_INDEX_URL
            else:
                rdm_source_url = args.rdm_url or resolve_rdm_zip_url()
                print(f"[rdm] Downloading {rdm_source_url} ...")
                rdm_zip_path = download_file(rdm_source_url, tmp_dir / "dispositivi_medici.zip")

            rdm_sqlite = tmp_dir / f"rdm_catalog_v{RDM_SCHEMA_VERSION}.sqlite"
            print("[rdm] Building normalized SQLite snapshot ...")
            dev_count, manufacturer_count, cnd_count = build_rdm_sqlite(
                rdm_zip_path,
                rdm_sqlite,
                version=args.version,
                generated_at=generated_at,
                source_url=rdm_source_url,
                min_devices=args.min_rdm_devices,
            )

            rdm_gz_name = f"rdm_catalog_v{RDM_SCHEMA_VERSION}.sqlite.gz"
            rdm_gz_path = args.output_dir / rdm_gz_name
            uncompressed_bytes = rdm_sqlite.stat().st_size
            compressed_bytes = compress_gzip_deterministic(rdm_sqlite, rdm_gz_path)
            rdm_sha256 = sha256_file(rdm_gz_path)

            print(
                f"[rdm] Done: {dev_count:,} devices, {manufacturer_count:,} manufacturers, "
                f"{cnd_count:,} CND codes | "
                f"SQLite {uncompressed_bytes / (1024 * 1024):.2f} MB -> "
                f"GZIP {compressed_bytes / (1024 * 1024):.2f} MB | sha256={rdm_sha256[:12]}..."
            )

            manifest["rdm"] = {
                "version": args.version,
                "schemaVersion": RDM_SCHEMA_VERSION,
                "filename": rdm_gz_name,
                "url": build_release_asset_url(args.repo, args.tag, rdm_gz_name),
                "sha256": rdm_sha256,
                "compressedBytes": compressed_bytes,
                "uncompressedBytes": uncompressed_bytes,
                "recordCount": dev_count,
                "manufacturerCount": manufacturer_count,
                "cndCount": cnd_count,
                "sourceUrl": rdm_source_url,
                "sourceLicense": "Ministero della Salute Open Data (IODL / CC-BY)",
            }

    manifest_path = args.output_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    sig_path = sign_manifest_if_configured(manifest_path)
    if sig_path is not None:
        print(f"[sign] Created Ed25519 signature: {sig_path}")

    print(f"[manifest] Written {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
