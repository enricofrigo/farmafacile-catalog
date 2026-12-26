from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import build_catalog as bc  # noqa: E402


SAMPLE_AIFA_CSV = (
    '"CODICE_AIC";"COD_FARMACO";"COD_CONFEZIONE";"DENOMINAZIONE";"DESCRIZIONE";'
    '"CODICE_DITTA";"RAGIONE_SOCIALE";"STATO_AMMINISTRATIVO";"TIPO_PROCEDURA";"FORMA";'
    '"CODICE_ATC";"PA_ASSOCIATI";"FORNITURA";"LINK_FI";"LINK_RCP"\n'
    '"000367045";"000367";"045";"TISANA KELEMATA";"10 BUSTINE FILTRO G 2";2934;'
    '"KELEMATA S.R.L.";"Revocata";"Procedura Nazionale";"Tisana";"A06AB06";"";"OTC";"";""\n'
    '"000367058";"000367";"058";"TISANA KELEMATA";"20 BUSTINE\nFILTRO G 2";2934;'
    '"KELEMATA S.R.L.";"Autorizzata";"Procedura Nazionale";"Tisana";"A06AB06";'
    '"SENNA FOGLIA";"Medicinali non soggetti a prescrizione medica, da banco.";'
    '"https://api.aifa.gov.it/aifa-bdf-eif-be/1.0.0/organizzazione/2934/farmaci/367/stampati?ts=FI";'
    '"https://api.aifa.gov.it/aifa-bdf-eif-be/1.0.0/organizzazione/2934/farmaci/367/stampati?ts=RCP"\n'
    '"590012";"590";"012";"RINAZINA";"1 MG/ML GOCCE NASALI";1136;'
    '"HALEON ITALY S.R.L.";"Autorizzata";"Procedura Nazionale";"Gocce nasali, soluzione";'
    '"R01AA08";"NAFAZOLINA NITRATO";"OTC";'
    '"https://api.aifa.gov.it/aifa-bdf-eif-be/1.0.0/organizzazione/1136/farmaci/590/stampati?ts=FI";'
    '"https://api.aifa.gov.it/aifa-bdf-eif-be/1.0.0/organizzazione/1136/farmaci/590/stampati?ts=RCP"\n'
)

SAMPLE_RDM_CSV_VALID = (
    'TIPOLOGIA_DM;PROGRESSIVO_DM_ASS;DATA_PRIMA_PUBBLICAZIONE;DATA_FINE_COMMERCIO;'
    'FLAG_DM_ASS;ISCRIZIONE_REPERTORIO;CODICE_FISCALE_FABBR;PARTITA_IVA_FABBR;'
    'FABBRICANTE_ASSEMBLATORE;NAZIONE_FABBR;RUOLO;COD_CATALOGO_FABBR_ASS;'
    'DENOMINAZIONE_COMMERCIALE;CLASSIFICAZIONE_CND;DESCRIZIONE_CND\n'
    '1;1221;2020-01-01;;N;S;00000000000;00000000000;"ACME MED S.P.A.";IT;F;"CAT-001";'
    '"TERMOMETRO DIGITALE PRO";"V030101";"TERMOMETRI CLINICI"\n'
    '1;1222;2021-05-10;;N;N;11111111111;11111111111;"BETA CARE";DE;F;"CAT-002;CAT-002B";'
    '"CEROTTO STERILE";"M0501";"CEROTTI"\n'
    '1;1223;2022-03-15;;N;S;00000000000;00000000000;"ACME MED S.P.A.";IT;F;"CAT-004";'
    '"TERMOMETRO INFRAROSSI";"V030101";""\n'
    '1;;2021-05-10;;N;S;11111111111;11111111111;"SKIP ME";DE;F;"CAT-003";"MISSING ID";"M01";"X"\n'
)


def make_rdm_zip(path: Path, csv_content: str = SAMPLE_RDM_CSV_VALID) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("DISPO_RDM_1_20261201.csv", csv_content.encode("utf-8"))
    return path


class BuildCatalogTests(unittest.TestCase):
    def test_normalize_aic_and_cod_farmaco(self) -> None:
        self.assertEqual(bc.normalize_aic("000367045"), "000367045")
        self.assertEqual(bc.normalize_aic("367045"), "000367045")
        self.assertEqual(bc.normalize_aic("A000367045"), "000367045")
        self.assertEqual(bc.normalize_cod_farmaco("367", "000367045"), "000367")
        self.assertEqual(bc.normalize_cod_farmaco(None, "000590012"), "000590")

    def test_extract_latest_rdm_zip_url_picks_newest_date(self) -> None:
        html = """
        <a href="/sites/default/files/opendata/DISPO_RDM_1_20250101_csv.zip">Old</a>
        <a href="/sites/default/files/opendata/DISPO_RDM_1_20261115_csv.zip">New</a>
        <a href="/sites/default/files/opendata/DISPO_RDM_1_20260824_csv.zip">Mid</a>
        """
        self.assertEqual(
            bc.extract_latest_rdm_zip_url(html),
            "https://www.dati.salute.gov.it/sites/default/files/opendata/DISPO_RDM_1_20261115_csv.zip",
        )

        abs_html = '<a href="https://www.dati.salute.gov.it/sites/default/files/opendata/DISPO_RDM_1_20261220_csv.zip">Abs</a>'
        self.assertEqual(
            bc.extract_latest_rdm_zip_url(abs_html),
            "https://www.dati.salute.gov.it/sites/default/files/opendata/DISPO_RDM_1_20261220_csv.zip",
        )

    def test_build_aifa_sqlite_normalizes_and_merges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            csv_file = tmp_path / "aifa.csv"
            csv_file.write_text(SAMPLE_AIFA_CSV, encoding="utf-8")
            db_file = tmp_path / "aifa.sqlite"

            pkg_count, drug_count = bc.build_aifa_sqlite(
                csv_file,
                db_file,
                version="2026.12",
                generated_at="2026-12-26T03:00:00Z",
                source_url="https://example.test/aifa.csv",
                min_packages=1,
            )

            self.assertEqual(pkg_count, 3)
            self.assertEqual(drug_count, 2)

            conn = sqlite3.connect(str(db_file))
            try:
                self.assertEqual(conn.execute("PRAGMA journal_mode;").fetchone()[0].lower(), "delete")
                self.assertEqual(conn.execute("PRAGMA integrity_check;").fetchone()[0].lower(), "ok")

                # Verify JOIN query returns merged authorized metadata for codFarmaco 000367
                row = conn.execute(
                    """
                    SELECT p.aic, d.denominazione, p.descrizione, d.principioAttivo, d.linkBugiardino
                    FROM aifa_packages p
                    JOIN aifa_drugs d ON p.codFarmaco = d.codFarmaco
                    WHERE p.aic = '000367058'
                    """
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row[0], "000367058")
                self.assertEqual(row[1], "TISANA KELEMATA")
                self.assertEqual(row[2], "20 BUSTINE\nFILTRO G 2")
                self.assertEqual(row[3], "SENNA FOGLIA")
                self.assertIn("ts=FI", row[4])

                info = dict(conn.execute("SELECT key, value FROM snapshot_info").fetchall())
                self.assertEqual(info["schema_version"], "1")
                self.assertEqual(info["catalog_type"], "aifa")
                self.assertEqual(info["drug_count"], "2")
                self.assertEqual(info["package_count"], "3")
            finally:
                conn.close()

    def test_build_aifa_rejects_html_and_threshold_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            html_file = tmp_path / "error.csv"
            html_file.write_text("<!DOCTYPE html><html><body>503</body></html>", encoding="utf-8")

            with self.assertRaises(ValueError):
                bc.build_aifa_sqlite(
                    html_file,
                    tmp_path / "out.sqlite",
                    version="2026.12",
                    generated_at="2026-12-26T03:00:00Z",
                    source_url="https://example.test",
                    min_packages=1,
                )

            csv_file = tmp_path / "small.csv"
            csv_file.write_text(SAMPLE_AIFA_CSV, encoding="utf-8")
            with self.assertRaises(ValueError):
                bc.build_aifa_sqlite(
                    csv_file,
                    tmp_path / "out2.sqlite",
                    version="2026.12",
                    generated_at="2026-12-26T03:00:00Z",
                    source_url="https://example.test",
                    min_packages=10,
                )

    def test_build_rdm_sqlite_parses_zip_and_normalizes_lookup_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            zip_file = make_rdm_zip(tmp_path / "rdm.zip")
            db_file = tmp_path / "rdm.sqlite"

            dev_count, mfg_count, cnd_count = bc.build_rdm_sqlite(
                zip_file,
                db_file,
                version="2026.12",
                generated_at="2026-12-26T03:00:00Z",
                source_url="https://example.test/rdm.zip",
                min_devices=1,
            )
            self.assertEqual(dev_count, 3)
            self.assertEqual(mfg_count, 2)
            self.assertEqual(cnd_count, 2)

            conn = sqlite3.connect(str(db_file))
            try:
                rows = conn.execute(
                    """
                    SELECT d.rdmId, d.denominazioneCommerciale, m.name, d.cod_catalogo_fabbr_ass,
                           d.classificazioneCnd, c.descrizioneCnd, d.isIscrittoRepertorio
                    FROM medical_devices d
                    LEFT JOIN rdm_manufacturers m ON d.manufacturerId = m.id
                    LEFT JOIN rdm_cnd c ON d.classificazioneCnd = c.classificazioneCnd
                    ORDER BY d.rdmId
                    """
                ).fetchall()
                self.assertEqual(
                    rows,
                    [
                        ("1221", "TERMOMETRO DIGITALE PRO", "ACME MED S.P.A.", "CAT-001", "V030101", "TERMOMETRI CLINICI", 1),
                        ("1222", "CEROTTO STERILE", "BETA CARE", "CAT-002;CAT-002B", "M0501", "CEROTTI", 0),
                        ("1223", "TERMOMETRO INFRAROSSI", "ACME MED S.P.A.", "CAT-004", "V030101", "TERMOMETRI CLINICI", 1),
                    ],
                )
            finally:
                conn.close()

    def test_end_to_end_main_manifest_and_gzip_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            aifa_csv = tmp_path / "aifa.csv"
            aifa_csv.write_text(SAMPLE_AIFA_CSV, encoding="utf-8")
            rdm_zip = make_rdm_zip(tmp_path / "rdm.zip")
            out_dir = tmp_path / "dist"

            rc = bc.main(
                [
                    "--repo",
                    "enricofrigo/farmafacile-catalog",
                    "--version",
                    "2026.12",
                    "--tag",
                    "catalog-2026.12",
                    "--output-dir",
                    str(out_dir),
                    "--aifa-csv",
                    str(aifa_csv),
                    "--rdm-zip",
                    str(rdm_zip),
                    "--min-aifa-packages",
                    "1",
                    "--min-rdm-devices",
                    "1",
                ]
            )
            self.assertEqual(rc, 0)

            manifest_path = out_dir / "manifest.json"
            self.assertTrue(manifest_path.exists())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

            self.assertEqual(manifest["manifestVersion"], 1)
            self.assertEqual(manifest["version"], "2026.12")
            self.assertEqual(manifest["tag"], "catalog-2026.12")

            for key, expected_count in (("aifa", 3), ("rdm", 3)):
                entry = manifest[key]
                gz_file = out_dir / entry["filename"]
                self.assertTrue(gz_file.exists())
                self.assertEqual(entry["recordCount"], expected_count)
                if key == "rdm":
                    self.assertEqual(entry["manufacturerCount"], 2)
                    self.assertEqual(entry["cndCount"], 2)
                self.assertEqual(entry["compressedBytes"], gz_file.stat().st_size)
                self.assertEqual(
                    entry["url"],
                    f"https://github.com/enricofrigo/farmafacile-catalog/releases/download/catalog-2026.12/{entry['filename']}",
                )
                actual_sha = hashlib.sha256(gz_file.read_bytes()).hexdigest()
                self.assertEqual(entry["sha256"], actual_sha)

                # Decompress and verify SQLite integrity
                decompressed = tmp_path / f"decompressed_{key}.sqlite"
                with gzip.open(gz_file, "rb") as src:
                    decompressed.write_bytes(src.read())
                self.assertEqual(entry["uncompressedBytes"], decompressed.stat().st_size)

                conn = sqlite3.connect(str(decompressed))
                try:
                    self.assertEqual(conn.execute("PRAGMA integrity_check;").fetchone()[0].lower(), "ok")
                finally:
                    conn.close()

    def test_legacy_tls_ssl_context_enforces_certificate_verification(self) -> None:
        import ssl

        ctx = bc.create_legacy_tls_ssl_context()
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)


if __name__ == "__main__":
    unittest.main()
