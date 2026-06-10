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
from typing import List, Optional, Dict, Any, Generator
import time

from app.config import settings
from app.logger import logger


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
            page_id       = page_id,
            title         = data.get("title", "Untitled"),
            space_key     = space_key,
            url           = self._page_url(page_id),
            plain_text    = plain_text,
            last_modified = last_modified,
            ancestor_titles = ancestors,
            labels        = labels,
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
        """
        for space_key in settings.confluence_space_keys:
            start = 0
            while True:
                data = self._get(
                    "/content/search",
                    {
                        "cql":    f'space="{space_key}" AND lastModified > "{since_iso}" AND type=page',
                        "limit":  self.BATCH_SIZE,
                        "start":  start,
                        "expand": "body.storage,version,ancestors,metadata.labels,space",
                    }
                )
                results = data.get("results", [])
                for r in results:
                    page_id = r["id"]
                    record  = self._fetch_page(page_id)
                    if record and record.plain_text.strip():
                        yield record

                if len(results) < self.BATCH_SIZE:
                    break
                start += self.BATCH_SIZE
