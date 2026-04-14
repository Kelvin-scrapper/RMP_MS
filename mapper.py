"""
mapper.py — RMP_MS
Responsibility: receive raw PDF text (from scraper.py) and return a structured
result ready for writer.py.

Public API
----------
    result = MapperMS(config).map(text)
    # result = {
    #     "period": "2025-01",          # YYYY-MM from report title
    #     "data":   {"RMP.MS.FORCUREXP.EGY.M": 9.82, ...}
    # }

Parsing strategy
----------------
The Factsheet PDF typically contains two tables:

  Table 1 — "Foreign Currency Exposure (%)"
      Country       %
      Egypt         9.82
      Mexico        8.61
      ...

  Table 2 — "Interest-Rate Duration Contribution (Years)"
      Country       Years
      India         0.84
      ...

We parse using regex on the raw text because the layout is more reliably
extracted as text than as tables (pdfplumber tables are fragile on multi-column
PDFs).  Country names are matched case-insensitively against COUNTRY_ISO_MAP.
"""

import logging
import re

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Month name → zero-padded month number
# ---------------------------------------------------------------------------
_MONTH_MAP = {
    "january": "01", "february": "02", "march": "03", "april": "04",
    "may": "05", "june": "06", "july": "07", "august": "08",
    "september": "09", "october": "10", "november": "11", "december": "12",
}

# Regex: matches "January 2025" or "31 January 2025" anywhere in the text
_DATE_PATTERN = re.compile(
    r"\b(?:\d{1,2}\s+)?("
    + "|".join(_MONTH_MAP.keys())
    + r")\s+(\d{4})\b",
    re.IGNORECASE,
)

# Regex: numeric value — optional leading minus, digits, optional decimal
_VALUE_PATTERN = re.compile(r"-?\d[\d,]*\.?\d*")


class MapperMS:
    """Maps raw Factsheet PDF text to {code: float} records keyed by period."""

    def __init__(self, config: dict):
        self.country_iso = config["COUNTRY_ISO_MAP"]          # {"Egypt": "EGY", ...}
        self.tables_cfg = config["TABLES"]                    # prefix / suffix per table
        # Build reverse lookup: iso_code → country_name (for logging)
        self._iso_to_country = {v: k for k, v in self.country_iso.items()}

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def map(self, text: str) -> dict:
        """
        Parameters
        ----------
        text : str
            Full extracted text from all PDF pages (from ScraperMS.fetch()).

        Returns
        -------
        dict
            {
                "period": "YYYY-MM",
                "data":   {series_code: float, ...}
            }
        """
        period = self._parse_period(text)
        if period is None:
            log.warning("[MAPPER] Could not determine period from PDF text.")
            period = "UNKNOWN"

        lines = text.splitlines()
        table_names = list(self.tables_cfg.keys())

        # Locate every table header so we can bound each scan window precisely
        header_positions = self._find_header_positions(lines, table_names)

        data: dict[str, float] = {}

        for i, (table_name, table_cfg) in enumerate(self.tables_cfg.items()):
            log.info("[MAPPER] Parsing table: %s", table_name)

            start = header_positions.get(table_name)
            if start is None:
                log.warning("[MAPPER] Table header not found: '%s'", table_name)
                continue

            # End of scan window = start of NEXT table header (or +80 lines)
            next_starts = [
                pos for name, pos in header_positions.items()
                if name != table_name and pos > start
            ]
            end = min(next_starts) if next_starts else start + 80

            extracted = self._parse_table_window(lines, start, end, table_cfg)
            if not extracted:
                log.warning("[MAPPER] No data extracted for table '%s'", table_name)
            data.update(extracted)

        log.info("[MAPPER] Period: %s | Series extracted: %d", period, len(data))
        return {"period": period, "data": data}

    # ------------------------------------------------------------------
    # Period parsing
    # ------------------------------------------------------------------

    def _parse_period(self, text: str) -> str | None:
        """
        Extract the report period from the PDF title line.
        Looks for patterns like "January 2025" or "31 January 2025".
        Returns "YYYY-MM" string or None.
        """
        match = _DATE_PATTERN.search(text)
        if match:
            month_name = match.group(1).lower()
            year = match.group(2)
            month_num = _MONTH_MAP[month_name]
            return f"{year}-{month_num}"
        return None

    # ------------------------------------------------------------------
    # Table header location
    # ------------------------------------------------------------------

    @staticmethod
    def _find_header_positions(lines: list[str], table_names: list[str]) -> dict:
        """
        Return {table_name: line_index} for each table_name found in the lines.
        Tries exact match first, then keyword match.
        """
        positions = {}
        for table_name in table_names:
            # Exact substring match
            for i, line in enumerate(lines):
                if table_name.lower() in line.lower():
                    positions[table_name] = i
                    log.info("[MAPPER] Header '%s' found at line %d", table_name, i)
                    break
            if table_name in positions:
                continue
            # Keyword fallback (at least 2 significant words must match)
            stop = {"the", "a", "an", "of", "in", "and", "or", "to", "for"}
            words = [w.lower().strip("()%") for w in table_name.split() if len(w) > 2]
            keywords = [w for w in words if w not in stop][:3]
            for i, line in enumerate(lines):
                if sum(1 for kw in keywords if kw in line.lower()) >= 2:
                    positions[table_name] = i
                    log.info("[MAPPER] Header '%s' loose match at line %d", table_name, i)
                    break
        return positions

    # ------------------------------------------------------------------
    # Table data extraction within a line window
    # ------------------------------------------------------------------

    def _parse_table_window(
        self, lines: list[str], start: int, end: int, table_cfg: dict
    ) -> dict:
        """
        Scan lines[start+1 : end] for country-value pairs.

        The PDF has a two-column layout — each line may contain data from the
        left column (country + value) followed by unrelated right-column text.
        We only need the first country name and first number on each line.

        Returns {series_code: float}
        """
        prefix = table_cfg["prefix"]
        suffix = table_cfg["suffix"]
        results = {}

        # Known countries: lowercase → (iso_code, original_name)
        known_countries = {c.lower(): (iso, c) for c, iso in self.country_iso.items()}
        # Sort by length descending so "Czech Republic" matches before "Czech"
        sorted_countries = sorted(known_countries.items(), key=lambda x: -len(x[0]))

        for line in lines[start + 1 : end]:
            line_lower = line.lower().strip()
            if not line_lower:
                continue

            # Find the longest-matching country name in the line
            matched_country = None
            matched_iso = None
            for country_lower, (iso, country_orig) in sorted_countries:
                if country_lower in line_lower:
                    matched_country = country_orig
                    matched_iso = iso
                    break

            if matched_iso is None:
                continue

            # Extract the first number that follows the country name
            value = self._extract_value(line, matched_country)
            if value is None:
                log.warning("[MAPPER] No value on line for %s: %r", matched_country, line)
                continue

            code = f"{prefix}.{matched_iso}.{suffix}"
            # Only record first occurrence (first row wins if country appears twice)
            if code not in results:
                results[code] = value
                log.info("[MAPPER]   %s → %s = %s", matched_country, code, value)

        return results

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_value(line: str, country_name: str) -> float | None:
        """
        Extract the first numeric value from a line after removing the country name.
        Handles values like 10.06, -0.30, 1,234.5.
        """
        search_text = re.sub(re.escape(country_name), "", line, flags=re.IGNORECASE)
        matches = _VALUE_PATTERN.findall(search_text)
        if not matches:
            return None
        raw = matches[0].replace(",", "")
        try:
            return float(raw)
        except ValueError:
            return None

    @staticmethod
    def _parse_value(raw: str) -> float:
        """Strip formatting characters and return float."""
        return float(raw.replace(",", "").replace("%", "").strip())
