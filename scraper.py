"""
scraper.py — RMP_MS
Responsibility: reach the Morgan Stanley Factsheet page, locate the Factsheet PDF
link in the Resources section, download the PDF bytes, and return the raw text
extracted from every page via pdfplumber.

Public API
----------
    result = ScraperMS(config).fetch()
    # result = {"pdf_bytes": bytes, "text": str, "pdf_url": str}

Strategy
--------
1. Try requests first (fast, no browser overhead).
2. If the Factsheet link is NOT found in the static HTML, fall back to the
   browser engine selected in config:
     - "playwright"  (default) — headless Chromium via Playwright
     - "chrome"      — headless Chrome via undetected-chromedriver
3. PDF bytes are fetched inside the live browser context using a JS fetch()
   call, which carries the right session cookies and TLS fingerprint so Akamai
   allows the download.
4. PDF text is extracted with pdfplumber using extract_text() + regex.

Install
-------
    pip install requests beautifulsoup4 pdfplumber playwright undetected-chromedriver selenium
    playwright install chromium
"""

import base64
import io
import logging
import os

import pdfplumber
import requests
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
}
_PDF_KEYWORD = "factsheet"   # lowercase match against link text / href

# JS snippet: fetch URL inside the browser, return base64-encoded bytes
_JS_FETCH_PDF = """
async (url) => {
    const resp = await fetch(url, {credentials: 'include'});
    if (!resp.ok) return null;
    const buf  = await resp.arrayBuffer();
    const ui8  = new Uint8Array(buf);
    let binary = '';
    for (let b of ui8) binary += String.fromCharCode(b);
    return btoa(binary);
}
"""


class ScraperMS:
    """Scrapes the Morgan Stanley EMLIF Factsheet PDF and returns extracted text."""

    def __init__(self, config: dict):
        self.url = config["URL"]
        self.output_dir = config.get("OUTPUT_DIR", "output")
        # Debug / raw files (HTML, PDF text, screenshots) go here
        self.downloads_dir = config.get("DOWNLOADS_DIR", "downloads")
        self.needs_browser = config.get("NEEDS_BROWSER", False)
        # "playwright" (default) or "chrome" (undetected-chromedriver)
        self.browser_engine = config.get("BROWSER_ENGINE", "playwright").lower()
        self.timeout = config.get("TIMEOUT", 60)
        os.makedirs(self.output_dir, exist_ok=True)
        os.makedirs(self.downloads_dir, exist_ok=True)

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def fetch(self) -> dict:
        """
        Returns
        -------
        dict with keys:
            pdf_bytes : bytes   — raw PDF content
            text      : str     — full text extracted from all pages
            pdf_url   : str     — resolved URL of the downloaded PDF
        """
        log.info("[SCRAPER] Starting fetch for %s", self.url)

        pdf_url = None
        pdf_bytes = None

        # ── Step 1: try requests (fast path) ─────────────────────────
        if not self.needs_browser:
            pdf_url = self._find_pdf_link_requests()

        # ── Step 2: browser fallback ──────────────────────────────────
        if pdf_url is None:
            log.info("[SCRAPER] Static fetch did not find PDF — switching to browser (%s)",
                     self.browser_engine)
            if self.browser_engine == "chrome":
                pdf_url, pdf_bytes = self._browser_chrome()
            else:
                pdf_url, pdf_bytes = self._browser_playwright()

        if pdf_url is None:
            raise RuntimeError(
                "[SCRAPER] Could not locate Factsheet PDF link. "
                "Check output/ for debug HTML files."
            )

        log.info("[SCRAPER] PDF URL: %s", pdf_url)

        # ── Step 3: download PDF (if not already captured by browser) ─
        if pdf_bytes is None:
            pdf_bytes = self._download_pdf(pdf_url)

        # ── Step 4: extract text ──────────────────────────────────────
        text = self._extract_text(pdf_bytes)

        debug_path = os.path.join(self.downloads_dir, "debug_pdf_text.txt")
        with open(debug_path, "w", encoding="utf-8") as fh:
            fh.write(text)
        log.info("[SCRAPER] Debug text saved → %s", debug_path)

        return {"pdf_bytes": pdf_bytes, "text": text, "pdf_url": pdf_url}

    # ------------------------------------------------------------------
    # Step 1 — requests probe
    # ------------------------------------------------------------------

    def _find_pdf_link_requests(self) -> str | None:
        """Try to find the Factsheet PDF link without a browser."""
        try:
            r = requests.get(self.url, headers=_HEADERS, timeout=self.timeout)
            r.raise_for_status()
        except Exception as exc:
            log.warning("[SCRAPER] requests.get failed: %s", exc)
            return None

        debug_html = os.path.join(self.downloads_dir, "debug_page.html")
        with open(debug_html, "w", encoding="utf-8") as fh:
            fh.write(r.text)

        soup = BeautifulSoup(r.text, "html.parser")
        log.info("[SCRAPER] Page title (requests): %s", soup.title and soup.title.string)
        return self._parse_pdf_link(soup, base_url=self.url)

    # ------------------------------------------------------------------
    # Step 2a — Playwright (headless Chromium)
    # ------------------------------------------------------------------

    def _browser_playwright(self) -> tuple[str | None, bytes | None]:
        """
        Use headless Playwright Chromium to:
          1. Load the page.
          2. Dismiss the popup (United Kingdom → Professional investor → I Agree).
          3. Extract the PDF URL.
          4. Fetch PDF bytes via JS fetch() inside the browser (bypasses Akamai).

        Returns (pdf_url, pdf_bytes) or (None, None) on failure.
        """
        try:
            from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
        except ImportError:
            raise ImportError(
                "Playwright not installed.\n"
                "Run: pip install playwright && playwright install chromium"
            )

        with sync_playwright() as pw:
            launch_kwargs = dict(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-infobars",
                    "--disable-extensions",
                    "--disable-gpu",
                    "--ignore-certificate-errors",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
            )
            # Prefer system-installed Chrome (different TLS fingerprint from bundled Chromium)
            try:
                browser = pw.chromium.launch(channel="chrome", **launch_kwargs)
                log.info("[SCRAPER] Playwright: using system Chrome")
            except Exception:
                browser = pw.chromium.launch(**launch_kwargs)
                log.info("[SCRAPER] Playwright: using bundled Chromium")

            context = browser.new_context(
                viewport={"width": 1920, "height": 1080},
                user_agent=_HEADERS["User-Agent"],
                locale="en-GB",
                accept_downloads=True,
            )
            page = context.new_page()

            # Apply playwright-stealth to mask headless / automation indicators
            try:
                from playwright_stealth import stealth_sync
                stealth_sync(page)
                log.info("[SCRAPER] playwright-stealth applied")
            except ImportError:
                log.warning(
                    "[SCRAPER] playwright-stealth not installed — site may block headless. "
                    "Run: pip install playwright-stealth"
                )
                # Minimal manual stealth as fallback
                page.add_init_script("""
                    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                    Object.defineProperty(navigator, 'languages', {get: () => ['en-GB', 'en']});
                    Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3]});
                    window.chrome = {runtime: {}};
                """)

            log.info("[SCRAPER] Playwright: navigating …")
            try:
                page.goto(self.url, wait_until="domcontentloaded", timeout=90_000)
                # Give JS time to render
                page.wait_for_timeout(4_000)
            except PWTimeout:
                log.warning("[SCRAPER] Page load timed out — continuing anyway")

            # Dismiss popup
            self._dismiss_popup_playwright(page)

            # Wait for PDF links to appear
            try:
                page.wait_for_selector("a[href*='.pdf']", timeout=20_000)
            except PWTimeout:
                log.warning("[SCRAPER] Timed out waiting for PDF links; proceeding")

            html = page.content()

            # Save debug HTML
            debug_html = os.path.join(self.downloads_dir, "debug_page_playwright.html")
            with open(debug_html, "w", encoding="utf-8") as fh:
                fh.write(html)

            pdf_url = self._parse_pdf_link(BeautifulSoup(html, "html.parser"), self.url)

            # Fetch PDF bytes using JS fetch() — runs inside the browser context,
            # carries all session cookies and correct TLS fingerprint
            pdf_bytes = None
            if pdf_url:
                log.info("[SCRAPER] Fetching PDF via browser JS fetch …")
                try:
                    b64 = page.evaluate(_JS_FETCH_PDF, pdf_url)
                    if b64:
                        pdf_bytes = base64.b64decode(b64)
                        log.info("[SCRAPER] PDF fetched via JS — %d bytes", len(pdf_bytes))
                    else:
                        log.warning("[SCRAPER] JS fetch returned null (PDF may have 403'd)")
                except Exception as exc:
                    log.warning("[SCRAPER] JS fetch failed: %s", exc)

            browser.close()

        return pdf_url, pdf_bytes

    def _dismiss_popup_playwright(self, page) -> None:
        """
        Handle the Morgan Stanley popup:
          United Kingdom → Professional investor → I Agree / Confirm
        """
        from playwright.sync_api import TimeoutError as PWTimeout

        steps = [
            # (label, selectors)
            ("United Kingdom", [
                "text=United Kingdom",
                "a:has-text('United Kingdom')",
                "button:has-text('United Kingdom')",
                "li:has-text('United Kingdom')",
            ]),
            ("Professional investor", [
                "text=Professional investor",
                "text=Professional Investor",
                "a:has-text('Professional')",
                "button:has-text('Professional')",
                "li:has-text('Professional')",
            ]),
            ("I Agree / Confirm", [
                "text=I Agree",
                "text=I agree",
                "text=Agree",
                "text=Confirm",
                "text=Accept",
                "text=Continue",
                "button:has-text('I Agree')",
                "button:has-text('Agree')",
                "button:has-text('Confirm')",
                "button:has-text('Continue')",
                "a:has-text('I Agree')",
                "a:has-text('Agree')",
            ]),
        ]

        for label, selectors in steps:
            for sel in selectors:
                try:
                    page.click(sel, timeout=5_000)
                    log.info("[SCRAPER] Popup: clicked '%s'", label)
                    page.wait_for_timeout(1_500)
                    break
                except PWTimeout:
                    continue

    # ------------------------------------------------------------------
    # Step 2b — undetected-chromedriver (headless Chrome)
    # ------------------------------------------------------------------

    def _browser_chrome(self) -> tuple[str | None, bytes | None]:
        """
        Use headless undetected-chromedriver to load the page, dismiss the popup,
        and fetch PDF bytes via JS fetch() executed through driver.execute_async_script.

        Returns (pdf_url, pdf_bytes) or (None, None) on failure.
        """
        try:
            import undetected_chromedriver as uc
            from selenium.webdriver.common.by import By
            from selenium.webdriver.support import expected_conditions as EC
            from selenium.webdriver.support.ui import WebDriverWait
        except ImportError:
            raise ImportError(
                "undetected-chromedriver not installed.\n"
                "Run: pip install undetected-chromedriver selenium"
            )

        import time

        options = uc.ChromeOptions()
        options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--window-size=1920,1080")
        options.add_argument("--disable-blink-features=AutomationControlled")

        chrome_version = self._detect_chrome_major_version()
        log.info("[SCRAPER] Chrome version detected: %s", chrome_version)

        driver = uc.Chrome(
            options=options,
            **({"version_main": chrome_version} if chrome_version else {}),
        )
        driver.set_page_load_timeout(120)

        # Apply selenium-stealth to mask automation indicators
        try:
            from selenium_stealth import stealth
            stealth(
                driver,
                languages=["en-GB", "en-US", "en"],
                vendor="Google Inc.",
                platform="Win32",
                webgl_vendor="Intel Inc.",
                renderer="Intel Iris OpenGL Engine",
                fix_hairline=True,
            )
            log.info("[SCRAPER] selenium-stealth applied")
        except ImportError:
            log.warning(
                "[SCRAPER] selenium-stealth not installed. "
                "Run: pip install selenium-stealth"
            )

        try:
            log.info("[SCRAPER] Chrome: navigating …")
            driver.get(self.url)
            time.sleep(4)

            # Dismiss popup
            self._dismiss_popup_chrome(driver)
            time.sleep(3)

            html = driver.page_source

            debug_html = os.path.join(self.downloads_dir, "debug_page_chrome.html")
            with open(debug_html, "w", encoding="utf-8") as fh:
                fh.write(html)

            pdf_url = self._parse_pdf_link(BeautifulSoup(html, "html.parser"), self.url)

            # Fetch PDF bytes via JS async fetch inside Chrome
            pdf_bytes = None
            if pdf_url:
                log.info("[SCRAPER] Fetching PDF via Chrome JS async fetch …")
                js_async = """
                var callback = arguments[arguments.length - 1];
                fetch(arguments[0], {credentials: 'include'})
                  .then(r => r.ok ? r.arrayBuffer() : Promise.reject(r.status))
                  .then(buf => {
                      var ui8 = new Uint8Array(buf);
                      var binary = '';
                      for (var b of ui8) binary += String.fromCharCode(b);
                      callback(btoa(binary));
                  })
                  .catch(err => callback(null));
                """
                try:
                    driver.set_script_timeout(60)
                    b64 = driver.execute_async_script(js_async, pdf_url)
                    if b64:
                        pdf_bytes = base64.b64decode(b64)
                        log.info("[SCRAPER] PDF fetched via Chrome JS — %d bytes", len(pdf_bytes))
                    else:
                        log.warning("[SCRAPER] Chrome JS fetch returned null")
                except Exception as exc:
                    log.warning("[SCRAPER] Chrome JS fetch failed: %s", exc)

        finally:
            driver.quit()

        return pdf_url, pdf_bytes

    def _dismiss_popup_chrome(self, driver) -> None:
        """
        Handle the Morgan Stanley popup using Selenium click strategy.
        """
        import time
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait

        wait = WebDriverWait(driver, 10)

        step_selectors = [
            ("United Kingdom", [
                "//a[contains(text(),'United Kingdom')]",
                "//button[contains(text(),'United Kingdom')]",
                "//li[contains(text(),'United Kingdom')]",
            ]),
            ("Professional investor", [
                "//a[contains(text(),'Professional')]",
                "//button[contains(text(),'Professional')]",
                "//li[contains(text(),'Professional')]",
            ]),
            ("I Agree", [
                "//a[contains(text(),'I Agree')]",
                "//button[contains(text(),'I Agree')]",
                "//button[contains(text(),'Agree')]",
                "//button[contains(text(),'Confirm')]",
                "//a[contains(text(),'Agree')]",
            ]),
        ]

        for label, xpaths in step_selectors:
            for xpath in xpaths:
                try:
                    el = wait.until(EC.element_to_be_clickable((By.XPATH, xpath)))
                    driver.execute_script("arguments[0].click();", el)
                    log.info("[SCRAPER] Chrome popup: clicked '%s'", label)
                    time.sleep(1.5)
                    break
                except Exception:
                    continue

    # ------------------------------------------------------------------
    # Chrome version auto-detection
    # ------------------------------------------------------------------

    @staticmethod
    def _detect_chrome_major_version() -> int | None:
        """Detect installed Chrome major version for undetected-chromedriver."""
        import re
        import subprocess

        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            "google-chrome", "google-chrome-stable", "chromium-browser", "chromium",
        ]
        for candidate in candidates:
            try:
                result = subprocess.run(
                    [candidate, "--version"],
                    capture_output=True, text=True, timeout=5,
                )
                output = result.stdout.strip() or result.stderr.strip()
                match = re.search(r"(\d+)\.\d+\.\d+", output)
                if match:
                    return int(match.group(1))
            except Exception:
                continue

        try:
            import winreg
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for key_path in (
                    r"SOFTWARE\Google\Chrome\BLBeacon",
                    r"SOFTWARE\WOW6432Node\Google\Chrome\BLBeacon",
                ):
                    try:
                        key = winreg.OpenKey(hive, key_path)
                        version, _ = winreg.QueryValueEx(key, "version")
                        return int(version.split(".")[0])
                    except Exception:
                        continue
        except ImportError:
            pass

        return None

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    def _parse_pdf_link(self, soup: BeautifulSoup, base_url: str) -> str | None:
        """Find the Factsheet PDF link in parsed HTML. Returns absolute URL or None."""
        candidates = []
        for a in soup.find_all("a", href=True):
            href = a["href"]
            text = a.get_text(strip=True).lower()
            if _PDF_KEYWORD in text or _PDF_KEYWORD in href.lower():
                candidates.append((href, text))

        if not candidates:
            for a in soup.find_all("a", href=True):
                if ".pdf" in a["href"].lower():
                    candidates.append((a["href"], a.get_text(strip=True).lower()))

        if not candidates:
            log.warning("[SCRAPER] No PDF links found on page.")
            return None

        log.info("[SCRAPER] PDF candidates: %d", len(candidates))
        for href, text in candidates[:5]:
            log.info("  [%s] → %s", text, href)

        href, _ = candidates[0]
        return self._absolute_url(href, base_url)

    @staticmethod
    def _absolute_url(href: str, base_url: str) -> str:
        from urllib.parse import urljoin
        return urljoin(base_url, href)

    def _download_pdf(self, pdf_url: str) -> bytes:
        """Plain requests download — used only when not blocked by Akamai."""
        log.info("[SCRAPER] Downloading PDF via requests …")
        r = requests.get(pdf_url, headers=_HEADERS, timeout=self.timeout)
        r.raise_for_status()
        log.info("[SCRAPER] PDF downloaded — %d bytes", len(r.content))
        return r.content

    @staticmethod
    def _extract_text(pdf_bytes: bytes) -> str:
        """Extract full text from all PDF pages using pdfplumber."""
        pages_text = []
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            log.info("[SCRAPER] PDF has %d page(s)", len(pdf.pages))
            for i, page in enumerate(pdf.pages):
                page_text = page.extract_text() or ""
                pages_text.append(f"--- PAGE {i + 1} ---\n{page_text}")
        return "\n".join(pages_text)
