"""
app/confluence_client.py
------------------------
Fetches pages from Confluence using the REST API v1 with HTTP Basic Auth.
Supports two interchangeable auth methods (priority: API token > password):

  Method 1 – Username + Password:
      CONFLUENCE_USERNAME=your.email@company.com
      CONFLUENCE_PASSWORD=your_password_here

  Method 2 – API Token (recommended for Confluence Cloud):
      CONFLUENCE_USERNAME=your.email@company.com
      CONFLUENCE_API_TOKEN=your_api_token_here

Works for both Confluence Cloud and self-hosted Server / Data Center.

Key capabilities:
  - Crawl entire spaces or specific page IDs
  - Expand child pages recursively
  - Convert Confluence storage format (HTML)  ->  clean plain text
  - Return structured PageRecord objects
  - Detect last-modified time for smart re-indexing
"""

import requests
from requests.auth import HTTPBasicAuth
from bs4 import BeautifulSoup
import html2text
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any, Generator
import time

from app.config import settings
from app.logger import logger


def _parse_iso(ts: str) -> Optional[datetime]:
    """
    Parse an ISO-8601 timestamp into a timezone-aware datetime (assumes UTC if
    no offset is present). Returns None if the value can't be parsed.

    Handles both our stored timestamps (``...+00:00``) and Confluence's
    ``version.when`` values (``...Z`` / ``...000Z``).
    """
    if not ts:
        return None
    s = ts.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass
class PageRecord:
    """Structured representation of a single Confluence page."""
    page_id:      str
    title:        str
    space_key:    str
    url:          str                   # full browser URL
    plain_text:   str                   # cleaned text for embedding
    last_modified: str                  # ISO-8601 timestamp
    ancestor_titles: List[str] = field(default_factory=list)  # breadcrumb
    labels:       List[str] = field(default_factory=list)
    # Each entry: {"attachment_id", "filename", "text", "size_bytes"}
    pdf_attachments: List[Dict[str, Any]] = field(default_factory=list)


class ConfluenceClient:
    """
    Wraps the Confluence REST API.
    Supports HTTP Basic Auth with either:
      • username + password  (CONFLUENCE_USERNAME + CONFLUENCE_PASSWORD)
      • username + API token (CONFLUENCE_USERNAME + CONFLUENCE_API_TOKEN)
    API token takes priority when both are supplied.
    """

    BATCH_SIZE = 50   # pages per API call (max Confluence allows is 50 - 100)

    def __init__(self):
        self.base_url = settings.confluence_base_url.rstrip("/")

        # Determine which auth method is active and log it clearly
        if settings.confluence_api_token:
            auth_method = "API Token"
        else:
            auth_method = "Username + Password"
        logger.info(f"Confluence auth method: {auth_method} (user: {settings.confluence_username})")

        self.auth = HTTPBasicAuth(
            settings.confluence_username or "",
            settings.confluence_auth_password,   # resolves token > password automatically
        )
        self.session  = requests.Session()
        self.session.auth = self.auth
        self.session.headers.update({
            "Accept":       "application/json",
            "Content-Type": "application/json",
        })
        self._h2t = html2text.HTML2Text()
        self._h2t.ignore_links    = False
        self._h2t.ignore_images   = True
        self._h2t.body_width      = 0    # don't wrap lines
        self._h2t.protect_links   = True

    # -- LOW-LEVEL API ---------------------------------------------------------

    def _get(self, path: str, params: dict = None) -> dict:
        """Make a GET request to the Confluence REST API."""
        url = f"{self.base_url}/rest/api{path}"
        retries = 3
        for attempt in range(retries):
            try:
                resp = self.session.get(url, params=params, timeout=30)
                if resp.status_code == 401:
                    raise PermissionError(
                        "Confluence authentication failed. "
                        "Check CONFLUENCE_USERNAME and either "
                        "CONFLUENCE_PASSWORD or CONFLUENCE_API_TOKEN in your .env file."
                    )
                if resp.status_code == 403:
                    raise PermissionError(
                        f"Access denied to {url}. Check account permissions."
                    )
                resp.raise_for_status()
                return resp.json()
            except requests.exceptions.Timeout:
                logger.warning(f"Timeout on attempt {attempt+1}/{retries} for {url}")
                time.sleep(2 ** attempt)
            except requests.exceptions.ConnectionError as e:
                logger.error(f"Cannot connect to Confluence: {e}")
                raise
        raise RuntimeError(f"Failed to fetch {url} after {retries} attempts")

    def test_connection(self) -> bool:
        """Verify credentials work before starting a full crawl."""
        try:
            result = self._get("/space", {"limit": 1})
            logger.info(f"Confluence connection OK  -  found {result.get('size', '?')} spaces")
            return True
        except Exception as e:
            logger.error(f"Confluence connection test failed: {e}")
            return False

    # -- PAGE FETCHING ---------------------------------------------------------

    def _page_url(self, page_id: str) -> str:
        """Construct the full browser URL for a page."""
        return f"{self.base_url}/pages/viewpage.action?pageId={page_id}"

    def _extract_text(self, html_body: str) -> str:
        """
        Convert Confluence storage-format HTML to clean plain text.
        Strips macros, tables-of-contents, navigation panels.
        """
        # Remove Confluence-specific macro wrappers that add noise
        soup = BeautifulSoup(html_body, "lxml")
        for tag in soup.select(
            ".conf-macro, .toc-macro, .panel, "
            "ac\\:structured-macro, ac\\:plain-text-body"
        ):
            tag.decompose()

        clean_html = str(soup)
        text = self._h2t.handle(clean_html)

        # Collapse excessive blank lines
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return "\n".join(lines)

    def _fetch_page(self, page_id: str) -> Optional[PageRecord]:
        """Fetch a single page by ID with full content and metadata."""
        try:
            data = self._get(
                f"/content/{page_id}",
                {
                    "expand": "body.storage,version,ancestors,metadata.labels,space"
                }
            )
        except Exception as e:
            logger.warning(f"Could not fetch page {page_id}: {e}")
            return None

        html_body    = data.get("body", {}).get("storage", {}).get("value", "")
        plain_text   = self._extract_text(html_body)
        last_modified = data.get("version", {}).get("when", "")
        space_key    = data.get("space", {}).get("key", "UNKNOWN")
        ancestors    = [a["title"] for a in data.get("ancestors", [])]
        labels       = [
            lbl["name"]
            for lbl in data.get("metadata", {})
                           .get("labels", {})
                           .get("results", [])
        ]

        return PageRecord(
            page_id         = page_id,
            title           = data.get("title", "Untitled"),
            space_key       = space_key,
            url             = self._page_url(page_id),
            plain_text      = plain_text,
            last_modified   = last_modified,
            ancestor_titles = ancestors,
            labels          = labels,
            pdf_attachments = self._fetch_pdf_attachments(page_id),
        )

    # -- SPACE CRAWLING --------------------------------------------------------

    def _get_all_page_ids_in_space(self, space_key: str) -> List[str]:
        """
        Return all page IDs in a space using paginated API calls.
        Handles spaces with more than 50 pages automatically.
        """
        ids   = []
        start = 0

        while True:
            data = self._get(
                "/content",
                {
                    "spaceKey": space_key,
                    "type":     "page",
                    "status":   "current",
                    "limit":    self.BATCH_SIZE,
                    "start":    start,
                    "expand":   "version",   # just need IDs here
                }
            )
            results = data.get("results", [])
            ids.extend(r["id"] for r in results)
            logger.debug(f"Space {space_key}: fetched IDs {start} - {start+len(results)}")

            # Stop when we've fetched all pages
            if len(results) < self.BATCH_SIZE:
                break
            start += self.BATCH_SIZE

        logger.info(f"Space {space_key}: found {len(ids)} pages total")
        return ids

    def _iter_space_page_versions(
        self, space_key: str
    ) -> Generator[Dict[str, str], None, None]:
        """
        Yield {"id", "when"} for every current page in a space, where ``when``
        is the page's last-modified timestamp (version.when).

        This is cheap - it only lists pages with their version metadata and
        does NOT fetch page bodies or attachments. Used by incremental indexing
        to decide which pages actually changed before fetching their content.
        """
        start = 0
        while True:
            data = self._get(
                "/content",
                {
                    "spaceKey": space_key,
                    "type":     "page",
                    "status":   "current",
                    "limit":    self.BATCH_SIZE,
                    "start":    start,
                    "expand":   "version",
                },
            )
            results = data.get("results", [])
            for r in results:
                yield {
                    "id":   r["id"],
                    "when": r.get("version", {}).get("when", ""),
                }
            if len(results) < self.BATCH_SIZE:
                break
            start += self.BATCH_SIZE

    # -- PDF ATTACHMENTS -------------------------------------------------------

    def _fetch_pdf_attachments(self, page_id: str) -> List[Dict[str, Any]]:
        """
        Fetch all PDF attachments for a page, download each one,
        and extract text using pdfplumber.

        Returns a list of dicts:
          {
            "attachment_id": str,
            "filename":      str,
            "size_bytes":    int,
            "text":          str,   # extracted plain text
          }

        Returns empty list when:
          - PDF extraction is disabled (CONFLUENCE_INDEX_PDF_ATTACHMENTS=false)
          - No PDF attachments exist on the page
          - pdfplumber is not installed
        """
        if not settings.confluence_index_pdf_attachments:
            return []

        max_bytes = settings.pdf_max_size_mb * 1024 * 1024

        try:
            data = self._get(
                f"/content/{page_id}/child/attachment",
                {
                    "mediaType": "application/pdf",
                    "limit":     50,
                    "expand":    "version",
                },
            )
        except Exception as e:
            logger.warning(f"Could not fetch attachments for page {page_id}: {e}")
            return []

        results = data.get("results", [])
        if not results:
            return []

        pdf_records: List[Dict[str, Any]] = []

        for att in results:
            att_id   = att.get("id", "")
            filename = att.get("title", "attachment.pdf")
            # extensions is embedded in the title for Confluence Cloud
            if not filename.lower().endswith(".pdf"):
                continue

            # Size check — some entries carry size in extensions metadata
            size_bytes = (
                att.get("extensions", {}).get("fileSize")
                or att.get("metadata", {}).get("mediaType", 0)
            )
            if isinstance(size_bytes, int) and size_bytes > max_bytes:
                logger.warning(
                    f"Skipping '{filename}' ({size_bytes / 1024 / 1024:.1f} MB) "
                    f"— exceeds PDF_MAX_SIZE_MB={settings.pdf_max_size_mb}"
                )
                continue

            if not att_id:
                logger.warning(f"No attachment ID for '{filename}' on page {page_id}")
                continue

            # Use the supported REST API v1 download endpoint.
            # The legacy _links.download endpoint (/download/attachments/...) returns 401
            # when using API Token auth on Confluence Cloud.
            download_url = f"/rest/api/content/{page_id}/child/attachment/{att_id}/download"

            # Download PDF bytes
            pdf_bytes = self._download_attachment(download_url, filename)
            if not pdf_bytes:
                continue

            # Size check on actual content (API size field may be missing)
            if len(pdf_bytes) > max_bytes:
                logger.warning(
                    f"Skipping '{filename}' ({len(pdf_bytes) / 1024 / 1024:.1f} MB) "
                    f"— exceeds PDF_MAX_SIZE_MB={settings.pdf_max_size_mb}"
                )
                continue

            logger.info(
                f"Fetched PDF attachment '{filename}' for page {page_id} "
                f"({len(pdf_bytes):,} bytes)"
            )

            # Extract text
            try:
                from app.pdf_extractor import extract_text_from_pdf_bytes
                pdf_text = extract_text_from_pdf_bytes(pdf_bytes, filename)
            except ImportError:
                logger.warning(
                    "pdfplumber not installed — skipping PDF extraction. "
                    "Run: pip install 'pdfplumber>=0.11.0,<1.0'"
                )
                return []

            pdf_records.append({
                "attachment_id": att_id,
                "filename":      filename,
                "size_bytes":    len(pdf_bytes),
                "text":          pdf_text,
            })

            # Be polite to the Confluence server
            time.sleep(0.2)

        if pdf_records:
            names = ", ".join(r["filename"] for r in pdf_records)
            logger.info(
                f"Page {page_id}: fetched {len(pdf_records)} PDF attachment(s): {names}"
            )

        return pdf_records

    def _download_attachment(self, download_path: str, filename: str = "") -> bytes:
        """
        Download a Confluence attachment using the authenticated session.
        `download_path` is the relative path from the Confluence REST API
        _links.download field (e.g. '/download/attachments/...').
        Returns raw bytes, or b'' on failure.
        """
        # The download path is relative; construct the full URL
        if download_path.startswith("http"):
            url = download_path
        else:
            url = self.base_url + download_path

        retries = 3
        for attempt in range(retries):
            try:
                resp = self.session.get(url, timeout=60, stream=True)
                resp.raise_for_status()
                content = resp.content
                return content
            except requests.exceptions.Timeout:
                logger.warning(
                    f"Timeout downloading '{filename}' (attempt {attempt+1}/{retries})"
                )
                time.sleep(2 ** attempt)
            except Exception as e:
                logger.warning(f"Failed to download attachment '{filename}': {e}")
                return b""
        logger.error(f"Gave up downloading '{filename}' after {retries} attempts")
        return b""

    # -- PUBLIC INTERFACE ------------------------------------------------------

    def crawl(self) -> Generator[PageRecord, None, None]:
        """
        Main entry point. Yields PageRecord for every page in the
        configured spaces and/or specific page IDs.

        Usage:
            for page in client.crawl():
                process(page)
        """
        all_ids = set()

        # Collect IDs from spaces
        for space_key in settings.confluence_space_keys:
            logger.info(f"Crawling space: {space_key}")
            try:
                ids = self._get_all_page_ids_in_space(space_key)
                all_ids.update(ids)
            except Exception as e:
                logger.error(f"Failed to crawl space {space_key}: {e}")

        # Add any explicitly listed page IDs
        for pid in settings.confluence_page_ids:
            all_ids.add(pid)

        logger.info(f"Total pages to fetch: {len(all_ids)}")

        for i, page_id in enumerate(all_ids, 1):
            record = self._fetch_page(page_id)
            if record and record.plain_text.strip():
                logger.debug(f"[{i}/{len(all_ids)}] Fetched: {record.title}")
                yield record
            else:
                logger.warning(f"[{i}/{len(all_ids)}] Skipping empty page {page_id}")
            # Small delay to avoid hammering Confluence
            time.sleep(0.1)

    def get_recently_modified(self, since_iso: str) -> Generator[PageRecord, None, None]:
        """
        Yield pages modified after `since_iso` (ISO-8601 string).
        Used by the incremental reindex job.

        Detection is done by comparing each page's ``version.when`` timestamp
        against `since_iso` on our side, rather than via a CQL date filter.
        Confluence CQL only accepts coarse ``"yyyy-MM-dd HH:mm"`` dates and
        interprets them in the instance timezone, which makes precise,
        timezone-safe "changed since" filtering unreliable. Both timestamps
        here are ISO-8601 UTC, so a direct comparison is exact.

        Only pages that actually changed have their full body + attachments
        fetched, so this stays much cheaper than a full reindex.
        """
        since_dt = _parse_iso(since_iso)
        if since_dt is None:
            logger.warning(
                f"Could not parse 'since' timestamp '{since_iso}'  -  "
                "falling back to a full crawl"
            )
            yield from self.crawl()
            return

        seen: set = set()
        changed = 0

        # 1) Scan configured spaces for pages newer than `since`
        for space_key in settings.confluence_space_keys:
            try:
                for item in self._iter_space_page_versions(space_key):
                    page_id = item["id"]
                    when_dt = _parse_iso(item["when"])
                    if when_dt is None or when_dt <= since_dt:
                        continue
                    if page_id in seen:
                        continue
                    seen.add(page_id)
                    record = self._fetch_page(page_id)
                    if record and record.plain_text.strip():
                        changed += 1
                        logger.debug(f"Changed since {since_iso}: '{record.title}'")
                        yield record
            except Exception as e:
                logger.error(f"Failed scanning space {space_key} for changes: {e}")

        # 2) Also check any explicitly-configured page IDs
        for page_id in settings.confluence_page_ids:
            if page_id in seen:
                continue
            record = self._fetch_page(page_id)
            if not record:
                continue
            when_dt = _parse_iso(record.last_modified)
            if when_dt is not None and when_dt > since_dt and record.plain_text.strip():
                seen.add(page_id)
                changed += 1
                logger.debug(f"Changed since {since_iso}: '{record.title}'")
                yield record

        logger.info(f"Incremental scan: {changed} page(s) modified since {since_iso}")
