"""
main.py — RMP_MS
================
Morgan Stanley Investment Funds — Emerging Markets Local Income Fund
Factsheet scraper (Monthly, YYYY-MM)

Tables scraped
--------------
  • Foreign Currency Exposure (%)
  • Interest-Rate Duration Contribution (Years)

Source
------
  https://www.morganstanley.com/im/en-gb/intermediary-investor/products/
  morgan-stanley-investment-funds/emerging-markets-debt/
  emerging-markets-local-income-fund.shareclass.Z0.html

Usage
-----
  python main.py           # scrape latest release
  python main.py --debug   # print extracted text and parsed values, no file output

Pipeline
--------
  config.json
      └─► ScraperMS  (scraper.py)  — fetch PDF, extract text
              └─► MapperMS  (mapper.py)   — parse text → {code: value}
                      └─► WriterMS  (writer.py)  — write DATA/META xlsx + ZIP
"""

import argparse
import json
import logging
import os
import sys

# Windows: reconfigure stdout to UTF-8 so non-ASCII PDF chars print safely
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from mapper import MapperMS
from scraper import ScraperMS
from writer import WriterMS

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")


def _load_config(path: str = CONFIG_PATH) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# Core pipeline
# ---------------------------------------------------------------------------

def scrape(config: dict, debug: bool = False, pdf_path: str | None = None) -> dict:
    """
    Run the full pipeline: fetch → map → write.

    Parameters
    ----------
    config   : dict   — loaded from config.json
    debug    : bool   — if True, print raw text and parsed values; skip writing
    pdf_path : str | None
        Path to a manually downloaded Factsheet PDF.  When provided, the browser
        step is skipped and this file is parsed directly.  Useful when the site
        blocks automated access.

    Returns
    -------
    dict — paths returned by WriterMS.write(), or empty dict in debug mode
    """
    # 1. Scrape (or load manual PDF)
    log.info("=" * 60)
    log.info("STEP 1 — Fetch Factsheet PDF")
    log.info("=" * 60)

    if pdf_path:
        log.info("[MAIN] Using manually supplied PDF: %s", pdf_path)
        with open(pdf_path, "rb") as fh:
            pdf_bytes = fh.read()
        raw_text = ScraperMS._extract_text(pdf_bytes)
        pdf_url = f"file://{os.path.abspath(pdf_path)}"

        # Save debug text to downloads folder
        downloads_dir = config.get("DOWNLOADS_DIR", "downloads")
        os.makedirs(downloads_dir, exist_ok=True)
        debug_path = os.path.join(downloads_dir, "debug_pdf_text.txt")
        with open(debug_path, "w", encoding="utf-8") as fh:
            fh.write(raw_text)
    else:
        scraper = ScraperMS(config)
        scrape_result = scraper.fetch()
        raw_text = scrape_result["text"]
        pdf_url = scrape_result["pdf_url"]

    log.info("PDF source: %s", pdf_url)

    if debug:
        print("\n" + "=" * 60)
        print("RAW PDF TEXT (first 3000 chars)")
        print("=" * 60)
        print(raw_text[:3000])
        print("...")

    # 2. Map
    log.info("=" * 60)
    log.info("STEP 2 — Map PDF text to series codes")
    log.info("=" * 60)
    mapper = MapperMS(config)
    map_result = mapper.map(raw_text)

    period = map_result["period"]
    data = map_result["data"]

    log.info("Period  : %s", period)
    log.info("Series  : %d values extracted", len(data))

    if debug:
        print("\n" + "=" * 60)
        print(f"MAPPED DATA  —  period: {period}")
        print("=" * 60)
        for code, value in sorted(data.items()):
            print(f"  {code:45s}  {value}")
        return {}

    if not data:
        log.error("[MAIN] No data extracted — aborting. Check output/debug_pdf_text.txt")
        sys.exit(1)

    # 3. Write
    log.info("=" * 60)
    log.info("STEP 3 — Write output files")
    log.info("=" * 60)
    writer = WriterMS(config)
    paths = writer.write(period, data)

    log.info("=" * 60)
    log.info("DONE")
    log.info("  DATA : %s", paths["data"])
    log.info("  META : %s", paths["meta"])
    log.info("  ZIP  : %s", paths["zip"])
    log.info("=" * 60)

    return paths


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="RMP_MS — Morgan Stanley EMLIF Factsheet scraper"
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print raw text and parsed values without writing output files",
    )
    parser.add_argument(
        "--config",
        default=CONFIG_PATH,
        help=f"Path to config JSON (default: {CONFIG_PATH})",
    )
    args = parser.parse_args()

    config = _load_config(args.config)
    scrape(config, debug=args.debug)


if __name__ == "__main__":
    main()
