#!/usr/bin/env python3
"""Scrape IACR ePrint year pages with polite crawling.

Outputs:
  - 2026_all_papers.csv
  - 2026_interest_papers.csv
  - 2025_published_or_accepted.csv
  - 2025_interest_papers.csv
  - eprint_local_index.html
  - papers_YYYY_MM.csv
  - papers_YYYY_MM_interest.csv
"""

from __future__ import annotations

import argparse
import calendar
import csv
import os
import random
import sys
import time
from dataclasses import dataclass
from typing import Iterable, Optional
from urllib.parse import urlencode, urljoin, urlparse
from urllib.robotparser import RobotFileParser
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
from datetime import datetime, timedelta
from string import Template
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup
from bs4.exceptions import ParserRejectedMarkup

BASE_URL = "https://eprint.iacr.org/"
OAI_URL = urljoin(BASE_URL, "oai")
USER_AGENT = "eprint-bot/1.0 (+https://eprint.iacr.org/)"
MIN_DELAY = 1.0
MAX_DELAY = 2.0
TIMEOUT = 20
DEFAULT_WORKERS = 1
MAX_RETRIES = 4
OAI_NS = {
    "oai": "http://www.openarchives.org/OAI/2.0/",
    "dc": "http://purl.org/dc/elements/1.1/",
}

ACCEPTED_KEYWORDS = [
    "accepted at",
    "to appear in",
    "accepted to",
    "camera ready",
    "final version",
    "proceedings of",
    "journal of cryptology",
    "iacr transactions",
    "cryptology eprint archive",
    "crypto",
    "eurocrypt",
    "asiacrypt",
    "pkc",
    "tcc",
    "fse",
    "ches",
    "indocrypt",
    "acns",
    "esecure",
    "africacrypt",
    "latincrypt",
    "cans",
]

INTEREST_KEYWORDS = [
    # Zero-knowledge / proof systems (common ePrint phrasing)
    "zero-knowledge",
    "zero knowledge",
    "zkp",
    "zk snark",
    "zk-snark",
    "zksnark",
    "snark",
    "snarks",
    "zkstark",
    "zk-stark",
    "stark",
    "starks",
    "plonk",
    "plonkish",
    "groth16",
    "bulletproof",
    "bulletproofs",
    "fri",
    "sumcheck",
    "sum-check",
    "r1cs",
    "iop",
    "interactive oracle proof",
    "lookup argument",
    "plookup",
    # Polynomial commitments
    "polynomial commitment",
    "polynomial commitments",
    "kzg",
    "kate",
    "ipa",
    "inner product argument",
    # Blockchain / zk applications
    "blockchain",
    "smart contract",
    "rollup",
    "layer 2",
    "l2",
    # MEV / ordering / threshold encryption (핵심 키워드)
    "mev",
    "maximal extractable value",
    "front-running",
    "transaction ordering",
    "mempool",
    "threshold encryption",
    "threshold decryption",
    "distributed key generation",
    "dkg",
    "batched",
    "batch encryption",
    "fair ordering",
    "proposer-builder separation",
    "pbs",
]


@dataclass
class Paper:
    number: str
    title: str
    authors: str
    abstract: str
    pdf_url: str
    page_url: str
    full_text: str
    publication_info: str
    published_elsewhere: str
    latest_date: str


class Fetcher:
    def __init__(self, respect_robots: bool = False) -> None:
        self._local = threading.local()
        self._throttle_lock = threading.Lock()
        self._last_request_at = 0.0
        self.rate_limited = False
        self.incomplete_run = False
        self.respect_robots = respect_robots
        self.robots = self._load_robots() if respect_robots else None

    def _get_session(self) -> requests.Session:
        if not hasattr(self._local, "session"):
            sess = requests.Session()
            sess.headers.update(
                {
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml",
                    # Avoid brotli/other encodings that may not be decoded locally.
                    "Accept-Encoding": "identity",
                }
            )
            self._local.session = sess
        return self._local.session

    def _load_robots(self) -> RobotFileParser:
        robots_url = urljoin(BASE_URL, "robots.txt")
        rp = RobotFileParser()
        try:
            rp.set_url(robots_url)
            rp.read()
        except requests.RequestException:
            # If robots.txt is unreachable, default to allow.
            rp.parse("User-agent: *\nDisallow:".splitlines())
        return rp

    def can_fetch(self, url: str) -> bool:
        if not self.respect_robots or self.robots is None:
            return True
        return self.robots.can_fetch(USER_AGENT, url)

    def polite_wait(self) -> None:
        """Apply a process-wide delay so parallel workers do not overload ePrint."""
        with self._throttle_lock:
            now = time.monotonic()
            wait_for = self._last_request_at + random.uniform(MIN_DELAY, MAX_DELAY) - now
            if wait_for > 0:
                time.sleep(wait_for)
            self._last_request_at = time.monotonic()

    def get(self, url: str) -> Optional[requests.Response]:
        if not self.can_fetch(url):
            print(f"Blocked by robots.txt: {url}", file=sys.stderr)
            return None

        session = self._get_session()
        for attempt in range(1, MAX_RETRIES + 1):
            self.polite_wait()
            try:
                resp = session.get(url, timeout=TIMEOUT)
                if resp.status_code == 429:
                    if attempt == MAX_RETRIES:
                        self.rate_limited = True
                        self.incomplete_run = True
                        print(f"Rate limit persisted after retries: {url}", file=sys.stderr)
                        return None
                    retry_after = resp.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        backoff = int(retry_after)
                    else:
                        backoff = min(120, 15 * attempt)
                    print(
                        f"Rate limited: {url}; sleeping {backoff}s "
                        f"(retry {attempt}/{MAX_RETRIES})",
                        file=sys.stderr,
                    )
                    time.sleep(backoff)
                    continue
                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "").lower()
                if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
                    print(f"Non-HTML content skipped: {url} ({content_type})", file=sys.stderr)
                    return None
                return resp
            except requests.RequestException as exc:
                if attempt == MAX_RETRIES:
                    self.incomplete_run = True
                    print(f"Request failed: {url} ({exc})", file=sys.stderr)
                    return None
                backoff = min(60, 5 * attempt)
                print(
                    f"Request failed: {url} ({exc}); sleeping {backoff}s "
                    f"(retry {attempt}/{MAX_RETRIES})",
                    file=sys.stderr,
                )
                time.sleep(backoff)

        return None


def normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


def get_meta_content(soup: BeautifulSoup, name: str) -> str:
    tag = soup.find("meta", attrs={"name": name})
    if tag and tag.get("content"):
        return normalize_whitespace(tag["content"])
    tag = soup.find("meta", attrs={"property": name})
    if tag and tag.get("content"):
        return normalize_whitespace(tag["content"])
    return ""


def get_meta_list(soup: BeautifulSoup, name: str) -> list[str]:
    values: list[str] = []
    for tag in soup.find_all("meta", attrs={"name": name}):
        content = tag.get("content")
        if content:
            values.append(normalize_whitespace(content))
    return values


def parse_paper_page(url: str, fetcher: Fetcher) -> Optional[Paper]:
    """Fetch and parse a single paper page."""
    resp = fetcher.get(url)
    if resp is None:
        return None

    try:
        soup = BeautifulSoup(resp.content, "html.parser")
    except ParserRejectedMarkup:
        # Fallback: decode with errors ignored if markup is malformed/binary.
        decoded = resp.content.decode("utf-8", errors="ignore")
        soup = BeautifulSoup(decoded, "html.parser")

    # Paper number is usually in the URL path /YYYY/NNN
    path = urlparse(url).path.strip("/")
    number = path.split("/")[-1] if path else ""

    title = (
        get_meta_content(soup, "citation_title")
        or get_meta_content(soup, "og:title")
        or ""
    )
    if not title:
        title_tag = soup.find("h1")
        title = normalize_whitespace(title_tag.get_text()) if title_tag else ""
    if title.lower() == "what a lovely hat" or title.lower().startswith("paper "):
        # Try a secondary title element if the header is just site chrome.
        title_tag = soup.find("h2") or soup.find(class_="title")
        if title_tag:
            title = normalize_whitespace(title_tag.get_text())
    if title.lower() == "what a lovely hat":
        title = ""

    author_list = get_meta_list(soup, "citation_author")
    authors = ", ".join(author_list)
    if not authors:
        authors_tag = soup.find("p", class_="authors")
        authors = normalize_whitespace(authors_tag.get_text()) if authors_tag else ""

    abstract = get_meta_content(soup, "citation_abstract")
    if not abstract:
        abstract_tag = soup.find("div", class_="abstract")
        abstract = normalize_whitespace(abstract_tag.get_text()) if abstract_tag else ""

    pdf_url = get_meta_content(soup, "citation_pdf_url")
    if not pdf_url:
        pdf_link = soup.find("a", string="PDF")
        pdf_url = urljoin(BASE_URL, pdf_link["href"]) if pdf_link and pdf_link.get("href") else ""

    full_text = normalize_whitespace(soup.get_text(" "))

    publication_info = normalize_whitespace(extract_meta_field(soup, "Publication info"))
    published_elsewhere = normalize_whitespace(
        extract_meta_field(soup, "Published elsewhere")
        or extract_meta_field(soup, "Published elsewhere info")
    )
    latest_date = extract_latest_date(full_text)

    if not title or not authors:
        print(f"Unexpected page structure, skipping: {url}", file=sys.stderr)
        return None

    return Paper(
        number=number,
        title=title,
        authors=authors,
        abstract=abstract,
        pdf_url=pdf_url,
        page_url=url,
        full_text=full_text,
        publication_info=publication_info,
        published_elsewhere=published_elsewhere,
        latest_date=latest_date,
    )


def list_year_paper_urls(year: int, fetcher: Fetcher) -> list[str]:
    """List all paper page URLs for a year, following pagination."""
    year_path = f"{year}"
    year_url = urljoin(BASE_URL, year_path)

    def fetch_page_urls(page_url: str) -> set[str]:
        resp = fetcher.get(page_url)
        if resp is None:
            return set()
        soup = BeautifulSoup(resp.text, "html.parser")
        urls: set[str] = set()
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if href.startswith(f"/{year}/"):
                tail = href.split(f"/{year}/", 1)[1]
                if tail.isdigit():
                    urls.add(urljoin(BASE_URL, href))
        return urls

    paper_urls: set[str] = set()
    # First page
    first = fetch_page_urls(year_url)
    paper_urls.update(first)

    # Try common pagination patterns until no new URLs are found.
    patterns = [
        ("page", 2, 1),    # ?page=2,3,...
        ("start", 100, 100),  # ?start=100,200,...
        ("offset", 100, 100), # ?offset=100,200,...
    ]
    max_pages = 200

    for param, start, step in patterns:
        value = start
        for _ in range(max_pages):
            page_url = f"{year_url}?{param}={value}"
            urls = fetch_page_urls(page_url)
            new = urls - paper_urls
            if not urls or not new:
                break
            paper_urls.update(new)
            value += step

    return sorted(paper_urls)


def fetch_papers_from_urls(
    urls: list[str],
    fetcher: Fetcher,
    label: str,
    max_workers: int = DEFAULT_WORKERS,
) -> list[Paper]:
    papers: list[Paper] = []
    total = len(urls)
    print(f"[{label}] Found {total} paper links")

    def _fetch_one(u: str) -> Optional[Paper]:
        return parse_paper_page(u, fetcher)

    if max_workers <= 1:
        for idx, url in enumerate(urls, start=1):
            paper = _fetch_one(url)
            status = "Done" if paper else "Skipped"
            print(f"[{label}] {idx}/{total} {status} {url}")
            if paper:
                papers.append(paper)
            elif fetcher.rate_limited:
                print(f"[{label}] Aborting early because ePrint is rate limiting requests.", file=sys.stderr)
                break
        return papers

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {executor.submit(_fetch_one, u): u for u in urls}
        for idx, future in enumerate(as_completed(future_map), start=1):
            url = future_map[future]
            try:
                paper = future.result()
            except Exception as exc:
                print(f"[{label}] Error parsing {url}: {exc}", file=sys.stderr)
                paper = None
            status = "Done" if paper else "Skipped"
            print(f"[{label}] {idx}/{total} {status} {url}")
            if paper:
                papers.append(paper)
            elif fetcher.rate_limited:
                print(f"[{label}] Aborting early because ePrint is rate limiting requests.", file=sys.stderr)
                break

    return papers


def fetch_year(year: int, fetcher: Fetcher, max_workers: int = DEFAULT_WORKERS) -> list[Paper]:
    """Fetch all paper pages listed on the year page, following pagination."""
    urls = list_year_paper_urls(year, fetcher)
    papers = fetch_papers_from_urls(urls, fetcher, str(year), max_workers=max_workers)
    if len(papers) != len(urls):
        fetcher.incomplete_run = True
        print(
            f"[{year}] Incomplete refresh: parsed {len(papers)} of {len(urls)} paper pages.",
            file=sys.stderr,
        )
    return papers


def fetch_recent_days(
    fetcher: Fetcher,
    days: int = 7,
    max_workers: int = DEFAULT_WORKERS,
) -> list[Paper]:
    """Fetch papers listed on /days/<days> only (incremental source)."""
    days_url = urljoin(BASE_URL, f"days/{days}")
    resp = fetcher.get(days_url)
    if resp is None:
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    paper_urls: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        # Support both relative and absolute links; keep only paper pages (no .pdf).
        path = urlparse(href).path if "://" in href else href
        if re.match(r"^/\d{4}/\d+/?$", path):
            paper_urls.add(urljoin(BASE_URL, path.rstrip("/")))

    sorted_urls = sorted(paper_urls)
    return fetch_papers_from_urls(sorted_urls, fetcher, f"days/{days}", max_workers=max_workers)


def fetch_oai(url: str, fetcher: Fetcher) -> Optional[requests.Response]:
    """Fetch OAI-PMH or feed endpoints without HTML content checks."""
    try:
        fetcher.polite_wait()
        session = fetcher._get_session()
        resp = session.get(url, timeout=TIMEOUT)
        resp.raise_for_status()
        return resp
    except requests.RequestException as exc:
        print(f"Request failed: {url} ({exc})", file=sys.stderr)
        return None


def parse_oai_record(record: ET.Element) -> Optional[Paper]:
    header = record.find("oai:header", OAI_NS)
    if header is None or header.get("status") == "deleted":
        return None

    identifier = header.findtext("oai:identifier", default="", namespaces=OAI_NS)
    page_url = ""
    dc_identifiers = [
        normalize_whitespace(elem.text or "")
        for elem in record.findall(".//dc:identifier", OAI_NS)
        if (elem.text or "").strip()
    ]
    for value in dc_identifiers:
        if value.startswith("https://eprint.iacr.org/"):
            page_url = value.rstrip("/")
            break
    if not page_url and identifier.startswith("oai:eprint.iacr.org:"):
        page_url = urljoin(BASE_URL, identifier.split(":", 2)[-1])

    if not page_url:
        return None

    path = urlparse(page_url).path.strip("/")
    number = path.split("/")[-1] if path else ""
    title = normalize_whitespace(record.findtext(".//dc:title", default="", namespaces=OAI_NS))
    authors = ", ".join(
        normalize_whitespace(elem.text or "")
        for elem in record.findall(".//dc:creator", OAI_NS)
        if (elem.text or "").strip()
    )
    descriptions = [
        normalize_whitespace(elem.text or "")
        for elem in record.findall(".//dc:description", OAI_NS)
        if (elem.text or "").strip()
    ]
    abstract = " ".join(descriptions)
    date_values = [
        normalize_whitespace(elem.text or "")
        for elem in record.findall(".//dc:date", OAI_NS)
        if (elem.text or "").strip()
    ]
    latest_date = ""
    parsed_dates = []
    for value in date_values:
        try:
            parsed_dates.append(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            continue
    if parsed_dates:
        latest_date = max(parsed_dates).date().isoformat()

    return Paper(
        number=number,
        title=title,
        authors=authors,
        abstract=abstract,
        pdf_url=f"{page_url}.pdf",
        page_url=page_url,
        full_text=normalize_whitespace(f"{title} {abstract}"),
        publication_info="",
        published_elsewhere="",
        latest_date=latest_date,
    )


def fetch_oai_records(fetcher: Fetcher, from_date: str, until_date: str) -> list[Paper]:
    """Fetch records from OAI-PMH between two dates inclusive."""
    papers: list[Paper] = []
    params = {
        "verb": "ListRecords",
        "metadataPrefix": "oai_dc",
        "from": from_date,
        "until": until_date,
    }
    next_url = f"{OAI_URL}?{urlencode(params)}"

    while next_url:
        resp = fetch_oai(next_url, fetcher)
        if resp is None:
            break
        root = ET.fromstring(resp.text)
        for record in root.findall(".//oai:ListRecords/oai:record", OAI_NS):
            paper = parse_oai_record(record)
            if paper is not None:
                papers.append(paper)
        token_elem = root.find(".//oai:resumptionToken", OAI_NS)
        token = (token_elem.text or "").strip() if token_elem is not None else ""
        next_url = f"{OAI_URL}?{urlencode({'verb': 'ListRecords', 'resumptionToken': token})}" if token else ""

    return papers


def fetch_month_via_oai(fetcher: Fetcher, month_str: str) -> list[Paper]:
    """Fetch all papers whose OAI datestamp falls within YYYY-MM."""
    month_start = datetime.strptime(month_str, "%Y-%m")
    last_day = calendar.monthrange(month_start.year, month_start.month)[1]
    from_date = month_start.date().isoformat()
    until_date = month_start.replace(day=last_day).date().isoformat()
    print(f"[month {month_str}] Fetching OAI records from {from_date} to {until_date}")
    return fetch_oai_records(fetcher, from_date, until_date)


def fetch_year_via_oai(fetcher: Fetcher, year: int) -> list[Paper]:
    """Fetch all OAI records for a year without visiting individual HTML pages."""
    from_date = datetime(year, 1, 1).date()
    until_date = datetime(year, 12, 31).date()
    today = datetime.now().date()
    if until_date > today:
        until_date = today
    print(f"[year {year} OAI] Fetching OAI records from {from_date} to {until_date}")
    records = fetch_oai_records(fetcher, from_date.isoformat(), until_date.isoformat())
    # OAI datestamps are revision dates, so a 2026 OAI query can include older
    # paper numbers revised in 2026. Keep only URLs whose archive year matches.
    year_prefix = f"/{year}/"
    return [p for p in records if urlparse(p.page_url).path.startswith(year_prefix)]


def filter_accepted(paper: Paper) -> bool:
    """Return True if the paper is marked as published elsewhere in Publication info."""
    pub_info = paper.publication_info.lower()
    return "published elsewhere" in pub_info


def filter_interest(paper: Paper) -> bool:
    """Return True if the paper matches 관심 분야 키워드."""
    haystack = " ".join([paper.title, paper.abstract]).lower()
    return any(keyword in haystack for keyword in INTEREST_KEYWORDS)


def extract_meta_field(soup: BeautifulSoup, label: str) -> str:
    """Extract metadata value by label text in a robust way."""
    target = label.strip().lower()

    # Prefer definition list structure: <dt>Label</dt><dd>Value</dd>
    for dt in soup.find_all("dt"):
        if normalize_whitespace(dt.get_text()).lower() == target:
            dd = dt.find_next_sibling("dd")
            if dd:
                return normalize_whitespace(dd.get_text(" "))

    # Common card layout: label/value within a parent container.
    for tag in soup.find_all():
        if normalize_whitespace(tag.get_text()).lower() == target:
            parent = tag.parent
            if parent:
                # Look for a sibling value within the same container.
                for sib in parent.find_all(recursive=False):
                    if sib is tag:
                        continue
                    txt = normalize_whitespace(sib.get_text(" "))
                    if txt:
                        return txt

    # Fallback: any element whose text exactly matches the label, then use the next element's text.
    for tag in soup.find_all():
        if normalize_whitespace(tag.get_text()).lower() == target:
            nxt = tag.find_next_sibling()
            if nxt:
                return normalize_whitespace(nxt.get_text(" "))

    return ""


def extract_latest_date(text: str) -> str:
    """Extract the most recent YYYY-MM-DD date from the page text."""
    dates = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if not dates:
        return ""
    try:
        parsed = [datetime.strptime(d, "%Y-%m-%d") for d in dates]
        latest = max(parsed)
        return latest.strftime("%Y-%m-%d")
    except ValueError:
        return ""


def write_csv(path: str, papers: Iterable[Paper]) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "paper_number",
                "title",
                "authors",
                "abstract",
                "publication_info",
                "published_elsewhere",
                "latest_date",
                "pdf_link",
                "page_link",
            ]
        )
        for p in papers:
            writer.writerow(
                [
                    p.number,
                    p.title,
                    p.authors,
                    p.abstract,
                    p.publication_info,
                    p.published_elsewhere,
                    p.latest_date,
                    p.pdf_url,
                    p.page_url,
                ]
            )
    os.replace(tmp_path, path)


def read_csv(path: str) -> list[Paper]:
    papers: list[Paper] = []
    try:
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                papers.append(
                    Paper(
                        number=row.get("paper_number", ""),
                        title=row.get("title", ""),
                        authors=row.get("authors", ""),
                        abstract=row.get("abstract", ""),
                        publication_info=row.get("publication_info", ""),
                        published_elsewhere=row.get("published_elsewhere", ""),
                        latest_date=row.get("latest_date", ""),
                        pdf_url=row.get("pdf_link", ""),
                        page_url=row.get("page_link", ""),
                        full_text="",
                    )
                )
    except FileNotFoundError:
        return []
    return papers


def _paper_number_key(number: str) -> str:
    try:
        return str(int(number))
    except ValueError:
        return number.strip()


def merge_papers(existing: list[Paper], incoming: list[Paper]) -> tuple[list[Paper], list[Paper]]:
    """Merge by (year, paper_number); return (merged, added)."""
    merged: dict[str, Paper] = {}
    for p in existing:
        key = _paper_number_key(p.number)
        merged[key] = p
    added: list[Paper] = []
    for p in incoming:
        key = _paper_number_key(p.number)
        if key not in merged:
            added.append(p)
        merged[key] = p
    return list(merged.values()), added


def merge_oai_with_existing(existing: list[Paper], incoming: list[Paper]) -> tuple[list[Paper], list[Paper]]:
    """Merge OAI metadata while preserving HTML-only publication fields."""
    merged: dict[str, Paper] = {_paper_number_key(p.number): p for p in existing}
    added: list[Paper] = []

    for p in incoming:
        key = _paper_number_key(p.number)
        old = merged.get(key)
        if old is None:
            merged[key] = p
            added.append(p)
            continue

        publication_info = old.publication_info or p.publication_info
        published_elsewhere = old.published_elsewhere or p.published_elsewhere
        title = p.title or old.title
        authors = p.authors or old.authors
        abstract = p.abstract or old.abstract
        merged[key] = Paper(
            number=p.number or old.number,
            title=title,
            authors=authors,
            abstract=abstract,
            pdf_url=p.pdf_url or old.pdf_url,
            page_url=p.page_url or old.page_url,
            full_text=normalize_whitespace(f"{title} {abstract} {publication_info}"),
            publication_info=publication_info,
            published_elsewhere=published_elsewhere,
            latest_date=p.latest_date or old.latest_date,
        )

    return list(merged.values()), added


def generate_html(
    path: str,
    papers_2026: Iterable[Paper],
    papers_2026_interest: Iterable[Paper],
    papers_2025: Iterable[Paper],
    papers_2025_interest: Iterable[Paper],
) -> None:
    def esc(text: str) -> str:
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    def row(p: Paper) -> str:
        return (
            "<tr>"
            f"<td>{esc(p.number)}</td>"
            f"<td>{esc(p.title)}</td>"
            f"<td>{esc(p.authors)}</td>"
            f"<td>{esc(p.publication_info)}</td>"
            f"<td>{esc(p.published_elsewhere)}</td>"
            f"<td>{esc(p.latest_date)}</td>"
            f"<td><a href=\"{esc(p.page_url)}\" target=\"_blank\">paper</a></td>"
            f"<td><a href=\"{esc(p.pdf_url)}\" target=\"_blank\">pdf</a></td>"
            "</tr>"
        )

    def table(papers: Iterable[Paper]) -> str:
        rows = "\n".join(row(p) for p in papers)
        return (
            "<table>"
            "<thead><tr>"
            "<th>ID</th><th>Title</th><th>Authors</th>"
            "<th>Publication info</th><th>Published elsewhere</th><th>Latest date</th>"
            "<th>Paper</th><th>PDF</th>"
            "</tr></thead>"
            f"<tbody>{rows}</tbody>"
            "</table>"
        )

    html_template = Template("""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ePrint 2026/2025 Lists</title>
  <style>
    :root {{
      --bg: #f6f4ef;
      --card: #ffffff;
      --ink: #1e1b16;
      --muted: #6f675d;
      --grid: #e2ddd3;
      --accent: #1a4f7a;
    }}
    body {{
      font-family: "Iowan Old Style", "Palatino Linotype", "Book Antiqua", Georgia, serif;
      margin: 24px;
      color: var(--ink);
      background: var(--bg);
    }}
    h1 {{ margin: 0 0 6px; letter-spacing: 0.5px; }}
    h2 {{ margin: 28px 0 10px; }}
    .note {{ color: var(--muted); margin-bottom: 12px; }}
    .section {{ background: var(--card); padding: 16px; border: 1px solid var(--grid); border-radius: 10px; box-shadow: 0 1px 4px rgba(0,0,0,0.04); }}
    table {{
      width: 100%;
      border-collapse: separate;
      border-spacing: 0;
      font-size: 14px;
      background: var(--card);
    }}
    th, td {{
      padding: 10px 12px;
      vertical-align: top;
      border-bottom: 1px solid var(--grid);
    }}
    th {{
      position: sticky;
      top: 0;
      background: #f1ede4;
      text-align: left;
      border-bottom: 2px solid var(--grid);
      z-index: 1;
    }}
    tbody tr:nth-child(odd) {{ background: #fffdf8; }}
    tbody tr:nth-child(even) {{ background: #faf7f1; }}
    tbody tr:hover {{ background: #eef4f9; }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .table-wrap {{ max-height: 520px; overflow: auto; border: 1px solid var(--grid); border-radius: 8px; }}
    #load-recent {{ margin: 8px 0 12px; padding: 8px 12px; border: 1px solid var(--grid); background: #fff; border-radius: 6px; cursor: pointer; }}
    #load-recent:hover {{ background: #f3f0ea; }}
  </style>
</head>
<body>
  <h1>Cryptology ePrint Digest</h1>
  <div class="note">Auto-generated from ePrint (2026/2025). Links open in a new tab.</div>

  <h2>2026 Focused Picks</h2>
  <div class="section">
    <div class="table-wrap">${table_2026_interest}</div>
  </div>

  <h2>2026 Full List</h2>
  <div class="section">
    <div class="table-wrap">${table_2026}</div>
  </div>

  <h2>2025 Published Elsewhere</h2>
  <div class="section">
    <div class="table-wrap">${table_2025}</div>
  </div>

  <h2>2025 Keyword Matches</h2>
  <div class="section">
    <div class="table-wrap">${table_2025_interest}</div>
  </div>

  <h2>Recent 7 Days</h2>
  <div class="section">
    <button id="load-recent">Load Last 7 Days</button>
    <div id="recent-container" class="note"></div>
  </div>

  <script>
    const allRows = Array.from(document.querySelectorAll("table tbody tr"));
    const sevenDaysMs = 7 * 24 * 60 * 60 * 1000;
    const btn = document.getElementById("load-recent");
    const container = document.getElementById("recent-container");
    btn.addEventListener("click", () => {
      const now = new Date();
      const recent = allRows.filter(row => {
        const dateCell = row.children[5];
        if (!dateCell) return false;
        const text = dateCell.textContent.trim();
        if (!text) return false;
        const d = new Date(text);
        if (isNaN(d)) return false;
        return (now - d) <= sevenDaysMs;
      });
      if (recent.length === 0) {
        container.textContent = "No papers in the last 7 days.";
        return;
      }
      const table = document.createElement("table");
      table.innerHTML = `
        <thead><tr>
          <th>ID</th><th>Title</th><th>Authors</th>
          <th>Publication info</th><th>Published elsewhere</th><th>Latest date</th>
          <th>Paper</th><th>PDF</th>
        </tr></thead>
        <tbody></tbody>`;
      const tbody = table.querySelector("tbody");
      recent.forEach(r => tbody.appendChild(r.cloneNode(true)));
      container.innerHTML = "";
      container.appendChild(table);
    });
  </script>
</body>
</html>
""")
    html = html_template.safe_substitute(
        table_2026=table(papers_2026),
        table_2026_interest=table(papers_2026_interest),
        table_2025=table(papers_2025),
        table_2025_interest=table(papers_2025_interest),
    )
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--update-recent",
        action="store_true",
        help="Update only from eprint.iacr.org/days/<N> and merge into existing CSV files.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=7,
        help="Number of days for update source (used with --update-recent). Default: 7",
    )
    parser.add_argument(
        "--refresh-year",
        type=int,
        help="Rebuild a full year's CSVs by crawling that year page, e.g. --refresh-year 2026",
    )
    parser.add_argument(
        "--refresh-year-oai",
        type=int,
        help=(
            "Refresh a year's CSVs through OAI-PMH metadata. This is faster and useful "
            "when HTML pages are rate-limited, but new rows will not have Publication info."
        ),
    )
    parser.add_argument(
        "--refresh-month",
        help="Fetch papers for a month via OAI-PMH, format YYYY-MM",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=(
            "Number of parallel paper-page workers. Default: 1, which is safest "
            "against ePrint rate limits."
        ),
    )
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be >= 1")
    if args.workers < 1:
        parser.error("--workers must be >= 1")
    if args.refresh_month:
        try:
            datetime.strptime(args.refresh_month, "%Y-%m")
        except ValueError:
            parser.error("--refresh-month must be in YYYY-MM format")

    fetcher = Fetcher()

    if args.refresh_year is not None:
        year = args.refresh_year
        papers = fetch_year(year, fetcher, max_workers=args.workers)
        if not papers or fetcher.incomplete_run:
            print(
                f"{year} refresh failed or incomplete; existing CSV files were not modified.",
                file=sys.stderr,
            )
            return 1
        write_csv(f"{year}_all_papers.csv", papers)
        interest = [p for p in papers if filter_interest(p)]
        write_csv(f"{year}_interest_papers.csv", interest)
        print(f"{year} papers: {len(papers)}")
        print(f"{year} interest papers: {len(interest)}")
        print("Local HTML not modified by this script.")
        return 0

    if args.refresh_year_oai is not None:
        year = args.refresh_year_oai
        existing = read_csv(f"{year}_all_papers.csv")
        papers_oai = fetch_year_via_oai(fetcher, year)
        if not papers_oai:
            print(f"{year} OAI refresh failed: no papers returned; existing CSV files were not modified.", file=sys.stderr)
            return 1
        merged, added = merge_oai_with_existing(existing, papers_oai)
        merged = sorted(merged, key=lambda p: int(p.number) if p.number.isdigit() else 0, reverse=True)
        write_csv(f"{year}_all_papers.csv", merged)
        interest = [p for p in merged if filter_interest(p)]
        write_csv(f"{year}_interest_papers.csv", interest)
        print(f"{year} OAI papers: {len(papers_oai)}")
        print(f"{year} merged papers: {len(merged)}")
        print(f"{year} newly added via OAI: {len(added)}")
        print(f"{year} interest papers: {len(interest)}")
        if added:
            print(f"{year} newly added:")
            for p in sorted(added, key=lambda x: int(x.number) if x.number.isdigit() else 0):
                print(f"- {p.number} | {p.title}")
        print("Local HTML not modified by this script.")
        print("Note: OAI metadata does not include HTML-only Publication info for newly added rows.")
        return 0

    if args.refresh_month:
        papers = fetch_month_via_oai(fetcher, args.refresh_month)
        out_name = f"papers_{args.refresh_month.replace('-', '_')}.csv"
        write_csv(out_name, papers)
        interest = [p for p in papers if filter_interest(p)]
        interest_out = f"papers_{args.refresh_month.replace('-', '_')}_interest.csv"
        write_csv(interest_out, interest)
        print(f"{args.refresh_month} papers: {len(papers)}")
        print(f"{args.refresh_month} interest papers: {len(interest)}")
        print(f"Output: {out_name}")
        print(f"Output: {interest_out}")
        print("Local HTML not modified by this script.")
        return 0

    if args.update_recent:
        existing_2026 = read_csv("2026_all_papers.csv")
        existing_2025 = read_csv("2025_published_or_accepted.csv")

        days_url = urljoin(BASE_URL, f"days/{args.days}")
        source_label = ""
        if fetcher.can_fetch(days_url):
            # Primary incremental source: pages linked from /days/<N>.
            source_label = f"days/{args.days}"
            recent_all = fetch_recent_days(fetcher, days=args.days, max_workers=args.workers)
            recent_2026 = [p for p in recent_all if "/2026/" in p.page_url]
            recent_2025 = [p for p in recent_all if "/2025/" in p.page_url]
        else:
            # Fallback: year pages with incremental URL diff.
            source_label = "year-pages-incremental"
            print(f"/days/{args.days} blocked by robots.txt, using year-page incremental fallback")
            existing_2026_urls = {p.page_url.rstrip("/") for p in existing_2026 if p.page_url}
            existing_2025_urls = {p.page_url.rstrip("/") for p in existing_2025 if p.page_url}
            year_2026_urls = list_year_paper_urls(2026, fetcher)
            year_2025_urls = list_year_paper_urls(2025, fetcher)
            new_2026_urls = [u for u in year_2026_urls if u.rstrip("/") not in existing_2026_urls]
            new_2025_urls = [u for u in year_2025_urls if u.rstrip("/") not in existing_2025_urls]
            recent_2026 = fetch_papers_from_urls(
                new_2026_urls, fetcher, "2026-new", max_workers=args.workers
            )
            recent_2025 = fetch_papers_from_urls(
                new_2025_urls, fetcher, "2025-new", max_workers=args.workers
            )

        merged_2026, added_2026 = merge_papers(existing_2026, recent_2026)
        write_csv("2026_all_papers.csv", merged_2026)

        interest_2026 = [p for p in merged_2026 if filter_interest(p)]
        write_csv("2026_interest_papers.csv", interest_2026)

        # Update 2025 published-elsewhere using incremental entries.
        recent_2025_published = [p for p in recent_2025 if filter_accepted(p)]
        merged_2025, added_2025 = merge_papers(existing_2025, recent_2025_published)
        write_csv("2025_published_or_accepted.csv", merged_2025)
        interest_2025 = [p for p in merged_2025 if filter_interest(p)]
        write_csv("2025_interest_papers.csv", interest_2025)

        # Do not touch local HTML from Python script.
        print(f"recent source: {source_label}")
        print(f"recent window days: {args.days}")
        print(f"2026 merged papers: {len(merged_2026)}")
        print(f"2026 recent feed papers: {len(recent_2026)}")
        print(f"2026 interest papers: {len(interest_2026)}")
        print(f"2025 merged published elsewhere papers: {len(merged_2025)}")
        print(f"2025 interest papers: {len(interest_2025)}")
        if added_2026:
            print("2026 newly added:")
            for p in sorted(added_2026, key=lambda x: x.number):
                print(f"- {p.number} | {p.title}")
        else:
            print("2026 newly added: none")
        if added_2025:
            print("2025 newly added published elsewhere:")
            for p in sorted(added_2025, key=lambda x: x.number):
                print(f"- {p.number} | {p.title}")
        else:
            print("2025 newly added published elsewhere: none")
        print("Local HTML not modified by this script.")
        return 0

    with ThreadPoolExecutor(max_workers=2) as executor:
        future_2026 = executor.submit(fetch_year, 2026, fetcher, args.workers)
        future_2025 = executor.submit(fetch_year, 2025, fetcher, args.workers)
        papers_2026 = future_2026.result()
        papers_2025 = future_2025.result()

    write_csv("2026_all_papers.csv", papers_2026)
    interest_2026 = [p for p in papers_2026 if filter_interest(p)]
    write_csv("2026_interest_papers.csv", interest_2026)

    accepted_2025 = [p for p in papers_2025 if filter_accepted(p)]
    write_csv("2025_published_or_accepted.csv", accepted_2025)
    interest_2025 = [p for p in accepted_2025 if filter_interest(p)]
    write_csv("2025_interest_papers.csv", interest_2025)

    print(f"2026 papers: {len(papers_2026)}")
    print(f"2026 interest papers: {len(interest_2026)}")
    print(f"2025 published elsewhere papers: {len(accepted_2025)}")
    print(f"2025 interest papers: {len(interest_2025)}")
    print("Local HTML not modified by this script.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
