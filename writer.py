"""
writer.py — RMP_MS
Responsibility: receive structured data (from mapper.py) and write the three
required output artefacts:

    RMP_MS_DATA_YYYYMMDD.xlsx  — data file (2-row header + data rows)
    RMP_MS_META_YYYYMMDD.xlsx  — metadata file (one row per series)
    RMP_MS_YYYYMMDD.ZIP        — archive containing both xlsx files

Public API
----------
    paths = WriterMS(config).write(period, data_dict)
    # paths = {"data": "...", "meta": "...", "zip": "..."}

Output format rules (from runbook / CLAUDE.md)
-----------------------------------------------
- Row 0 : timeseries CODEs  (col 0 = None / empty)
- Row 1 : timeseries DESCRIPTIONs
- Row 2+: data rows — col 0 = period string (YYYY-MM), cols 1+ = float values
- Numeric cells must use number_format '#,##0.##' so values display as 38,833.8
  while the cell value remains a proper float.
- File extension is .xlsx (runbook says .xls but modern openpyxl writes xlsx).
"""

import logging
import os
import zipfile
from datetime import datetime, timezone

import openpyxl
import pandas as pd
from openpyxl.styles import numbers as xl_numbers

log = logging.getLogger(__name__)

_NUMBER_FORMAT = "#,##0.##"


class WriterMS:
    """Writes DATA xlsx, META xlsx, and ZIP archive for the RMP_MS dataset."""

    def __init__(self, config: dict):
        self.prefix = config["OUTPUT_PREFIX"]
        self.output_dir = config.get("OUTPUT_DIR", "output")
        self.column_headers = config["COLUMN_HEADERS"]   # {"codes": [...], "descriptions": [...]}
        self.metadata = config["METADATA"]               # list of dicts
        self.source_url = config.get("SOURCE_URL", config.get("URL", ""))
        self.next_release_date = config.get("NEXT_RELEASE_DATE", "")
        os.makedirs(self.output_dir, exist_ok=True)

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def write(self, period: str, data: dict) -> dict:
        """
        Parameters
        ----------
        period : str
            YYYY-MM string for this release.
        data : dict
            {series_code: float} — from MapperMS.map().

        Returns
        -------
        dict with keys "data", "meta", "zip" → absolute file paths.
        """
        stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d")

        data_path = self._save_data(period, data, stamp)
        meta_path = self._save_metadata(stamp)
        zip_path = self._create_zip(data_path, meta_path, stamp)

        log.info("[WRITER] DATA → %s", data_path)
        log.info("[WRITER] META → %s", meta_path)
        log.info("[WRITER] ZIP  → %s", zip_path)

        return {"data": data_path, "meta": meta_path, "zip": zip_path}

    # ------------------------------------------------------------------
    # DATA xlsx
    # ------------------------------------------------------------------

    def _save_data(self, period: str, data: dict, stamp: str) -> str:
        codes = self.column_headers["codes"]               # [None, CODE1, CODE2, ...]
        descriptions = self.column_headers["descriptions"] # [None, DESC1, DESC2, ...]

        # Build the data row: col 0 = period, cols 1+ = values (float or None)
        row_values = [period]
        for code in codes[1:]:
            value = data.get(code)
            row_values.append(value)   # None → empty cell

        # Create workbook
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "DATA"

        ws.append(codes)        # Row 1 — CODEs
        ws.append(descriptions) # Row 2 — DESCRIPTIONs
        ws.append(row_values)   # Row 3 — first (and currently only) data row

        # Apply comma number format to all numeric data cells (row 3+, col 2+)
        for row in ws.iter_rows(min_row=3, min_col=2):
            for cell in row:
                if isinstance(cell.value, (int, float)):
                    cell.number_format = _NUMBER_FORMAT

        filename = f"{self.prefix}_DATA_{stamp}.xlsx"
        filepath = os.path.join(self.output_dir, filename)
        wb.save(filepath)
        log.info("[WRITER] Saved DATA: %s", filepath)
        return filepath

    # ------------------------------------------------------------------
    # META xlsx
    # ------------------------------------------------------------------

    def _save_metadata(self, stamp: str) -> str:
        """Write the metadata file. NEXT_RELEASE_DATE is updated each release."""
        rows = []
        for entry in self.metadata:
            rows.append({
                "CODE":              entry["CODE"],
                "DESCRIPTION":       entry["DESCRIPTION"],
                "FREQUENCY":         entry["FREQUENCY"],
                "UNIT":              entry["UNIT"],
                "SOURCE_NAME":       entry["SOURCE_NAME"],
                "SOURCE_URL":        self.source_url,
                "DATASET":           entry["DATASET"],
                "NEXT_RELEASE_DATE": self.next_release_date,
            })

        df = pd.DataFrame(rows)

        filename = f"{self.prefix}_META_{stamp}.xlsx"
        filepath = os.path.join(self.output_dir, filename)
        df.to_excel(filepath, index=False)
        log.info("[WRITER] Saved META: %s", filepath)
        return filepath

    # ------------------------------------------------------------------
    # ZIP archive
    # ------------------------------------------------------------------

    def _create_zip(self, data_path: str, meta_path: str, stamp: str) -> str:
        filename = f"{self.prefix}_{stamp}.ZIP"
        filepath = os.path.join(self.output_dir, filename)

        with zipfile.ZipFile(filepath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(data_path, arcname=os.path.basename(data_path))
            zf.write(meta_path, arcname=os.path.basename(meta_path))

        log.info("[WRITER] Saved ZIP: %s", filepath)
        return filepath
