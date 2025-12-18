import re
import os
import time
import csv
import json
import requests
import json
import hashlib
import threading
import logging
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Set, Tuple
from pymongo import MongoClient

from dataclasses import dataclass, asdict
from collections import deque

from configfile import CONFIG,TARGET_SECTION_URLS, website_url

# Use the paths and settings
scraping_config = CONFIG["scraping"]
mongo_config = CONFIG['mongodb']
# output_file = SCRAPED_DATA_FILE

## setup logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


# 1. FIRST: Update your PageContent dataclass (replace the existing one)

@dataclass
class PageContent:
    """Data class to structure page content - ENHANCED VERSION"""
    url: str
    title: str
    meta_description: str
    meta_keywords: str
    headers: List[Dict]
    paragraphs: List[str]
    links: List[Dict]
    tables: List[Dict]

    # NEW FIELDS - Add these
    structured_data: List[Dict] = None
    breadcrumbs: List[Dict] = None
    contact_info: Dict = None
    dates_events: List[Dict] = None
    forms: List[Dict] = None
    media_content: Dict = None
    lists: List[Dict] = None
    semantic_sections: List[Dict] = None
    faq_content: List[Dict] = None
    academic_content: Dict = None

    # Existing fields
    scraped_at: str = ""
    status_code: int = 0
    content_length: int = 0
    depth: int = 0
    parent_url: str = ""
    content_hash: str = ""
    last_modified: str = ""
    etag: str = ""


@dataclass
class CrawlRecord:
    """Record of a crawled URL with metadata"""
    url: str
    last_crawled: str
    content_hash: str
    status_code: int
    last_modified: str
    etag: str
    depth: int
    parent_url: str
    crawl_count: int = 1

class SetEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, set):
            return list(obj)
        return super().default(obj)

class MongoDBManager:
    """MongoDB connection manager"""

    def __init__(self, config: Dict):
        # self.config = config
        self.config = mongo_config
        self.client = None
        self.db = None

    def connect(self):
        """Get MongoDB database connection"""
        if not self.client:
            self.client = MongoClient(self.config["host"])
            self.db = self.client[self.config["database"]]
        return self.db

    def close(self):
        """Close MongoDB connection"""
        if self.client:
            self.client.close()
            self.client = None

class IncrementalWebCrawler:
    """Incremental autonomous web crawler with SQL Server backend"""

    def __init__(self, start_url: str, config: Dict = None, mongo_config: Dict = None):
        self.start_url = start_url
        self.domain = urlparse(start_url).netloc
        self.base_scheme = urlparse(start_url).scheme

        # MongoDB configuration
        self.mongo_config = mongo_config
        self.db_manager = MongoDBManager(self.mongo_config)

        # Connect once and keep DB reference
        self.db = self.db_manager.connect()

        # Update with user config

        self.config = CONFIG["scraping"].copy()

        if config:
            self.config.update(config)

        # Initialize components
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': self.config['user_agent'],
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5',
            'Accept-Encoding': 'gzip, deflate',
            'Connection': 'keep-alive',
        })

        # Crawler state
        self.urls_to_visit = deque([(start_url, 0, '')])  # (url, depth, parent_url)
        self.visited_urls: Set[str] = set()
        self.failed_urls: Set[str] = set()
        self.extracted_content: List[PageContent] = []
        self.all_discovered_urls: Set[str] = set()
        self.updated_urls: Set[str] = set()  # URLs that were updated this crawl
        self.skipped_urls: Set[str] = set()  # URLs skipped due to no changes
        self.crawled_this_session = 0

        # Threading
        self.lock = threading.Lock()

        # Database setup
        self._init_database()
        self._init_page_content_database()

        # Load previous crawl data
        self.crawl_history: Dict[str, CrawlRecord] = self._load_crawl_history()

        # Robots.txt
        self.robots_parser = None
        if self.config['respect_robots_txt']:
            self._load_robots_txt()

    #### DATABASE ###
    def _init_page_content_database(self):
        """Ensure MongoDB indexes for page_content collection"""
        try:
            collection = self.db["page_content"]
            collection.create_index("url", unique=True)
            collection.create_index("scraped_at")
            collection.create_index("content_hash")
            logger.info("MongoDB page_content indexes created successfully")
        except Exception as e:
            logger.error(f"Error initializing MongoDB page_content: {e}")
            raise

    def _init_database(self):
        """Ensure MongoDB indexes for crawl_history and crawl_sessions"""
        try:
            self.db["crawl_history"].create_index("url", unique=True)
            self.db["crawl_history"].create_index("last_crawled")
            self.db["crawl_sessions"].create_index("session_id", unique=True)
            logger.info("MongoDB crawl_history and crawl_sessions indexes created successfully")
        except Exception as e:
            logger.error(f"Error initializing MongoDB database: {e}")
            raise

    def save_page_content_to_database(self, page_content: PageContent) -> bool:
        """
        Save individual page content to MongoDB (upsert).
        Stores scraped_at as a datetime to support time-based queries.
        """
        try:
            coll = self.db["page_content"]
            doc = asdict(page_content)

            # Convert scraped_at ISO string to datetime if possible (store as datetime in DB)
            try:
                doc["scraped_at"] = datetime.fromisoformat(page_content.scraped_at)
            except Exception:
                doc["scraped_at"] = datetime.now()

            # Upsert by url
            coll.update_one(
                {"url": page_content.url},
                {"$set": doc, "$setOnInsert": {"created_at": datetime.now()}},
                upsert=True
            )
            return True
        except Exception as e:
            logger.error(f"Error saving page content to MongoDB for {page_content.url}: {e}")
            return False

    def save_results_to_database(self) -> Dict[str, any]:
        """Bulk save crawling results to MongoDB"""
        if not self.extracted_content:
            return {'pages_saved': 0, 'pages_failed': 0}

        saved_count = 0
        failed_count = 0

        try:
            from pymongo import UpdateOne

            bulk_operations = []
            for page_content in self.extracted_content:
                doc = asdict(page_content)
                try:
                    doc["scraped_at"] = datetime.fromisoformat(page_content.scraped_at)
                except:
                    doc["scraped_at"] = datetime.now()

                bulk_operations.append(
                    UpdateOne(
                        {"url": page_content.url},
                        {"$set": doc, "$setOnInsert": {"created_at": datetime.now()}},
                        upsert=True
                    )
                )

            # Execute all at once
            if bulk_operations:
                result = self.db["page_content"].bulk_write(bulk_operations, ordered=False)
                saved_count = result.upserted_count + result.modified_count

            logger.info(f"Bulk saved {saved_count} pages to MongoDB")
            return {'pages_saved': saved_count, 'pages_failed': 0}

        except Exception as e:
            logger.error(f"Error in bulk save: {e}")
            return {'pages_saved': 0, 'pages_failed': len(self.extracted_content)}

    def get_page_content_from_database(self, url: str = None, limit: int = None) -> List[Dict]:
        """Retrieve page content from MongoDB"""
        try:
            collection = self.db["page_content"]
            query = {"url": url} if url else {}
            cursor = collection.find(query).sort("scraped_at", -1)
            if limit:
                cursor = cursor.limit(limit)
            return list(cursor)
        except Exception as e:
            logger.error(f"Error retrieving page content from MongoDB: {e}")
            return []

    def export_database_to_json(self, output_file: str = None) -> str:
        """Export database content to JSON file (for backup or compatibility)"""
        if not output_file:
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            domain_name = self.domain.replace('.', '_')
            output_file = os.path.join(output_file or os.getcwd(), f"{domain_name}_export_{timestamp}.json")

        try:
            # Get all pages from database
            pages = self.get_page_content_from_database()

            # Save to JSON
            with open(output_file, 'w', encoding='utf-8') as f:
                json.dump(pages, f, indent=2, ensure_ascii=False)

            logger.info(f"Exported {len(pages)} pages to {output_file}")
            return output_file

        except Exception as e:
            logger.error(f"Error exporting database to JSON: {e}")
            return ""

    def get_database_statistics(self) -> Dict[str, any]:
        """Get database statistics from MongoDB similar to previous SQL function."""
        try:
            pages = self.db["page_content"]
            stats = {}
            stats['total_pages'] = pages.count_documents({})

            # pages_by_depth
            pipeline = [
                {"$group": {"_id": "$depth", "count": {"$sum": 1}}},
                {"$sort": {"_id": 1}}
            ]
            stats['pages_by_depth'] = {item["_id"]: item["count"] for item in pages.aggregate(pipeline)}

            # pages_last_7_days
            since = datetime.now() - timedelta(days=7)
            stats['pages_last_7_days'] = pages.count_documents({"scraped_at": {"$gte": since}})

            # status_codes distribution
            pipeline = [{"$group": {"_id": "$status_code", "count": {"$sum": 1}}}]
            stats['status_codes'] = {item["_id"]: item["count"] for item in pages.aggregate(pipeline)}

            # averages: content_length, headers_count, paragraphs_count
            pipeline = [
                {"$match": {"content_length": {"$gt": 0}}},
                {"$group": {"_id": None,
                            "avg_content": {"$avg": "$content_length"},
                            "avg_headers": {"$avg": {"$size": {"$ifNull": ["$headers", []]}}},
                            "avg_paragraphs": {"$avg": {"$size": {"$ifNull": ["$paragraphs", []]}}}
                            }}
            ]
            agg = list(pages.aggregate(pipeline))
            if agg:
                a = agg[0]
                stats['averages'] = {
                    'content_length': round(a.get('avg_content', 0) or 0, 2),
                    'headers_per_page': round(a.get('avg_headers', 0) or 0, 2),
                    'paragraphs_per_page': round(a.get('avg_paragraphs', 0) or 0, 2)
                }
            else:
                stats['averages'] = {'content_length': 0, 'headers_per_page': 0, 'paragraphs_per_page': 0}

            # database size (collection size in MB) — best-effort using collstats
            try:
                collstats = self.db.command("collstats", "page_content")
                stats['database_size_mb'] = round(collstats.get("size", 0) / (1024 * 1024), 2)
            except Exception:
                stats['database_size_mb'] = None

            return stats
        except Exception as e:
            logger.error(f"Error getting database statistics from MongoDB: {e}")
            return {}

    ### END DATABASE SAVE ####
    def _load_crawl_history(self) -> Dict[str, CrawlRecord]:
        """Load previous crawl history from MongoDB. Ensure fields expected by recrawl logic."""
        history = {}
        try:
            coll = self.db["crawl_history"]

            # Create compound index if not exists
            coll.create_index([("url", 1)])

            # Query with prefix (uses index)
            cursor = coll.find({
                "url": {
                    "$regex": f"^https?://{re.escape(self.domain)}",
                    "$options": "i"
                }
            })
            for doc in cursor:
                last_crawled = ""
                if "last_crawled" in doc and isinstance(doc["last_crawled"], datetime):
                    last_crawled = doc["last_crawled"].isoformat()
                elif "last_crawled" in doc:
                    last_crawled = str(doc.get("last_crawled", ""))

                history[doc["url"]] = CrawlRecord(
                    url=doc["url"],
                    last_crawled=last_crawled,
                    content_hash=doc.get("content_hash", "") or "",
                    status_code=int(doc.get("status_code", 0) or 0),
                    last_modified=doc.get("last_modified", "") or "",
                    etag=doc.get("etag", "") or "",
                    depth=int(doc.get("depth", 0) or 0),
                    parent_url=doc.get("parent_url", "") or "",
                    crawl_count=int(doc.get("crawl_count", 1) or 1)
                )
            logger.info(f"Loaded {len(history)} URLs from MongoDB crawl_history")
        except Exception as e:
            logger.error(f"Error loading crawl history from MongoDB: {e}")
        return history

    def _save_crawl_record(self, record: CrawlRecord):
        """Save or update a crawl record in MongoDB"""
        try:
            coll = self.db["crawl_history"]
            doc = asdict(record)
            # Convert last_crawled ISO string -> datetime for DB
            try:
                doc["last_crawled"] = datetime.fromisoformat(record.last_crawled) if record.last_crawled else None
            except Exception:
                doc["last_crawled"] = datetime.now()

            # Upsert
            coll.update_one(
                {"url": record.url},
                {"$set": doc, "$setOnInsert": {"created_at": datetime.now()}},
                upsert=True
            )
        except Exception as e:
            logger.error(f"Error saving crawl record to MongoDB for {record.url}: {e}")

    """updated recrawl code"""

    def _should_recrawl_url(self, url: str, depth: int) -> Tuple[bool, str]:
        """Determine if URL should be recrawled.

        Important behaviors:
        - Always return True for the configured start_url so links are re-discovered.
        - Honors incremental_mode, force_recrawl_days, and header checks for other URLs.
        """
        # Always recrawl the homepage (seed) so link graph is refreshed every run
        if url == self.start_url:
            return True, "start_url_always_recrawl"

        if not self.config['incremental_mode']:
            return True, "incremental_mode_disabled"

        if url not in self.crawl_history:
            return True, "new_url"

        record = self.crawl_history[url]

        # Check if forced recrawl time has passed
        try:
            last_crawled = datetime.fromisoformat(record.last_crawled) if record.last_crawled else None
            if last_crawled:
                days_since_crawl = (datetime.now() - last_crawled).days
                if days_since_crawl >= self.config.get('force_recrawl_days', 0):
                    return True, f"force_recrawl_after_{days_since_crawl}_days"
            else:
                # Malformed or empty last_crawled should trigger recrawl
                return True, "invalid_last_crawled_date"
        except Exception:
            return True, "invalid_last_crawled_date"

        # If we want to check modification headers, perform check later in crawl step
        if self.config.get('check_modified_headers', False):
            return True, "check_headers"

        # Otherwise it's recently crawled and we don't check headers -> skip
        return False, "recently_crawled"


    #### NEW code for _check_url_modified #######
    def _check_url_modified(self, url: str) -> Tuple[bool, Dict]:
        """Check if URL has been modified using HTTP headers - IMPROVED"""
        if not self.config['check_modified_headers']:
            return True, {}

        try:
            response = self.session.head(url, timeout=self.config['timeout'])

            headers_info = {
                'last_modified': response.headers.get('Last-Modified', ''),
                'etag': response.headers.get('ETag', ''),
                'status_code': response.status_code
            }

            if url in self.crawl_history:
                record = self.crawl_history[url]

                # IMPORTANT: Only skip if we have ACTUAL headers to compare
                has_comparison_data = False

                # Compare Last-Modified header
                if headers_info['last_modified'] and record.last_modified:
                    has_comparison_data = True
                    if headers_info['last_modified'] == record.last_modified:
                        logger.debug(f"Last-Modified unchanged for {url}")
                        return False, headers_info

                # Compare ETag
                if headers_info['etag'] and record.etag:
                    has_comparison_data = True
                    if headers_info['etag'] == record.etag:
                        logger.debug(f"ETag unchanged for {url}")
                        return False, headers_info

                # If we have NO headers to compare, assume modified
                if not has_comparison_data:
                    logger.debug(f"No cache headers available for {url}, assuming modified")
                    return True, headers_info

            return True, headers_info

        except Exception as e:
            logger.warning(f"Error checking headers for {url}: {e}")
            return True, {}

    def _generate_content_hash(self, content: str) -> str:
        """Generate a stable hash of the content to detect changes."""
        if not content:
            return ""
        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    def _load_robots_txt(self):
        """Load and parse robots.txt"""
        try:
            robots_url = f"{self.base_scheme}://{self.domain}/robots.txt"
            self.robots_parser = RobotFileParser()
            self.robots_parser.set_url(robots_url)
            self.robots_parser.read()
            logger.info(f"Loaded robots.txt from {robots_url}")
        except Exception as e:
            logger.warning(f"Could not load robots.txt from {robots_url}: {e}")
            self.robots_parser = None

    def _can_fetch(self, url: str) -> bool:
        """Check if URL can be fetched according to robots.txt"""
        if not self.robots_parser:
            return True
        return self.robots_parser.can_fetch(self.config['user_agent'], url)

    def _is_valid_url(self, url: str, current_depth: int) -> bool:
        """Check if URL should be crawled"""
        parsed = urlparse(url)

        # Check depth limit
        if current_depth >= self.config['max_depth']:
            return False

        # Check if already visited in this session
        if url in self.visited_urls or url in self.failed_urls:
            return False

        # Check file extension
        path = parsed.path.lower()
        if any(path.endswith(ext) for ext in self.config['exclude_extensions']):
            return False

        # Check exclude patterns
        if any(pattern in url for pattern in self.config['exclude_patterns']):
            return False

        # Check include patterns if specified
        if self.config['include_patterns'] and self.config['include_patterns'] != ['']:
            if not any(pattern in url for pattern in self.config['include_patterns']):
                return False

        # Check robots.txt
        if not self._can_fetch(url):
            logger.info(f"Blocked by robots.txt: {url}")
            return False

        return True

    def _normalize_url(self, url: str) -> str:
        """Normalize URL for consistent comparison"""
        parsed = urlparse(url)
        normalized = urlunparse((
            parsed.scheme,
            parsed.netloc.lower(),
            parsed.path.rstrip('/') if parsed.path != '/' else '/',
            parsed.params,
            parsed.query,
            ''  # remove fragment
        ))
        return normalized

    def _extract_links_from_page(self, soup: BeautifulSoup, current_url: str) -> List[str]:
        """Extract all valid links from a page"""
        links = []

        for link_tag in soup.find_all('a', href=True):
            href = link_tag['href'].strip()

            if not href or href.startswith(('#', 'javascript:', 'mailto:', 'tel:')):
                continue

            absolute_url = urljoin(current_url, href)
            normalized_url = self._normalize_url(absolute_url)

            links.append(normalized_url)
            self.all_discovered_urls.add(normalized_url)

        return list(set(links))

    def _extract_page_content(self, url: str, soup: BeautifulSoup, depth: int, parent_url: str,
                              headers_info: Dict = None) -> PageContent:
        """Extract comprehensive content from the page"""

        # Title
        title_tag = soup.find('title')
        title = title_tag.get_text().strip() if title_tag else ""

        # Meta description
        meta_desc = soup.find('meta', attrs={'name': 'description'})
        meta_description = meta_desc.get('content', '') if meta_desc else ''

        # Meta keywords
        meta_keywords_tag = soup.find('meta', attrs={'name': 'keywords'})
        meta_keywords = meta_keywords_tag.get('content', '') if meta_keywords_tag else ''

        # Headers
        headers = []
        for level in range(1, 7):
            for header in soup.find_all(f'h{level}'):
                text = header.get_text().strip()
                if text:
                    headers.append({
                        'level': level,
                        'text': text,
                        'id': header.get('id', ''),
                        'class': ' '.join(header.get('class', []))
                    })

        # Paragraphs
        paragraphs = self._extract_main_content(soup)

        # Links
        link_data = []
        for link_tag in soup.find_all('a', href=True):
            href = link_tag['href']
            text = link_tag.get_text().strip()
            full_url = urljoin(url, href)

            link_data.append({
                'url': full_url,
                'text': text,
                'title': link_tag.get('title', ''),
                'is_internal': urlparse(full_url).netloc == self.domain,
                'is_external': urlparse(full_url).netloc != self.domain
            })

        # Tables
        table_data = []
        for i, table in enumerate(soup.find_all('table')):
            rows = []
            for row in table.find_all('tr'):
                cells = []
                for cell in row.find_all(['td', 'th']):
                    cells.append({
                        'text': cell.get_text().strip(),
                        'is_header': cell.name == 'th'
                    })
                if cells:
                    rows.append(cells)
            if rows:
                table_data.append({
                    'index': i,
                    'rows': rows,
                    'caption': table.find('caption').get_text().strip() if table.find('caption') else ''
                })

        # NEW EXTRACTIONS - Add these calls
        structured_data = self._extract_structured_data(soup)
        breadcrumbs = self._extract_breadcrumbs(soup)
        contact_info = self._extract_contact_info(soup)
        dates_events = self._extract_dates_and_events(soup)
        forms = self._extract_forms(soup)
        media_content = self._extract_media_content(soup, url)
        lists = self._extract_lists(soup)
        semantic_sections = self._extract_semantic_sections(soup)
        faq_content = self._extract_faq_content(soup)
        academic_content = self._extract_academic_content(soup)
        table_data = self._extract_tables(soup)

        # Generate content hash
        # content_for_hash = f"{title}{meta_description}{str(headers)}{str(paragraphs)}"
        # content_hash = self._generate_content_hash(content_for_hash)
        content_for_hash = json.dumps({
            "title": title,
            "meta_description": meta_description,
            "headers": headers,
            "paragraphs": paragraphs,
            "tables": table_data,
            "lists": lists,
            "forms": forms,
            "structured_data": structured_data,
            "semantic_sections": semantic_sections,
            "faq": faq_content,
            "breadcrumbs": breadcrumbs,  # ADD
            "contact_info": contact_info,  # ADD
            "dates_events": dates_events,  # ADD
            "academic_content": academic_content,  # ADD
        }, ensure_ascii=False)

        content_hash = self._generate_content_hash(content_for_hash)

        return PageContent(
            url=url,
            title=title,
            meta_description=meta_description,
            meta_keywords=meta_keywords,
            headers=headers,
            paragraphs=paragraphs,
            links=link_data,
            tables=table_data,
            structured_data=structured_data,
            breadcrumbs=breadcrumbs,
            contact_info=contact_info,
            dates_events=dates_events,
            forms=forms,
            media_content=media_content,
            lists=lists,
            semantic_sections=semantic_sections,
            faq_content=faq_content,
            academic_content=academic_content,
            scraped_at=datetime.now().isoformat(),
            status_code=200,
            content_length=0,
            depth=depth,
            parent_url=parent_url,
            content_hash=content_hash,
            last_modified=headers_info.get('last_modified', '') if headers_info else '',
            etag=headers_info.get('etag', '') if headers_info else ''
        )

    # 3. ADD these helper methods to extract your existing content (refactor your current code)

    def _extract_title(self, soup: BeautifulSoup) -> str:
        """Extract page title"""
        title_tag = soup.find('title')
        return title_tag.get_text().strip() if title_tag else ""

    def _extract_meta_description(self, soup: BeautifulSoup) -> str:
        """Extract meta description"""
        meta_desc = soup.find('meta', attrs={'name': 'description'})
        return meta_desc.get('content', '') if meta_desc else ''

    def _extract_meta_keywords(self, soup: BeautifulSoup) -> str:
        """Extract meta keywords"""
        meta_keywords_tag = soup.find('meta', attrs={'name': 'keywords'})
        return meta_keywords_tag.get('content', '') if meta_keywords_tag else ''

    def _extract_headers(self, soup: BeautifulSoup) -> List[Dict]:
        """Extract headers H1-H6"""
        headers = []
        for level in range(1, 7):
            for header in soup.find_all(f'h{level}'):
                text = header.get_text().strip()
                if text:
                    headers.append({
                        'level': level,
                        'text': text,
                        'id': header.get('id', ''),
                        'class': ' '.join(header.get('class', []))
                    })
        return headers

    def _extract_links_data(self, soup: BeautifulSoup, url: str) -> List[Dict]:
        """Extract link data"""
        link_data = []
        for link_tag in soup.find_all('a', href=True):
            href = link_tag['href']
            text = link_tag.get_text().strip()
            full_url = urljoin(url, href)

            link_data.append({
                'url': full_url,
                'text': text,
                'title': link_tag.get('title', ''),
                'is_internal': urlparse(full_url).netloc == self.domain,
                'is_external': urlparse(full_url).netloc != self.domain
            })
        return link_data

    def _parse_composite_cell(self, cell_text: str) -> List[str]:
        """Parse composite cells like '2 SharingAC' into ['2 Sharing', 'AC']"""
        if not cell_text or len(cell_text) < 3:
            return [cell_text]

        # Pattern: Number + word + AC/Non AC
        match = re.match(r'(\d+\s*\w+)\s*(AC|Non\s*AC|Non-AC)', cell_text, re.IGNORECASE)
        if match:
            return [match.group(1).strip(), match.group(2).strip()]

        # Pattern: Detect AC/Non-AC suffix without space
        match = re.match(r'(.+?)((?:Non\s*)?AC)$', cell_text, re.IGNORECASE)
        if match:
            return [match.group(1).strip(), match.group(2).strip()]

        return [cell_text]

    def _extract_tables(self, soup: BeautifulSoup) -> List[Dict]:
        """Extract table data with proper header separation"""
        table_data = []

        for i, table in enumerate(soup.find_all('table')):
            # Get caption/title
            caption = ''
            if table.find('caption'):
                caption = table.find('caption').get_text().strip()

            # Try to find context (preceding heading)
            context = ''
            prev_heading = table.find_previous(['h1', 'h2', 'h3', 'h4', 'h5', 'h6'])
            if prev_heading:
                context = prev_heading.get_text().strip()

            # Extract headers
            headers = []
            header_row = table.find('thead')
            if header_row:
                # Headers in thead
                for th in header_row.find_all('th'):
                    headers.append(th.get_text().strip())
            else:
                # Try first row if no thead
                first_row = table.find('tr')
                if first_row:
                    header_cells = first_row.find_all('th')
                    if header_cells:
                        headers = [th.get_text().strip() for th in header_cells]
                    else:
                        # First row might be headers even if not marked as th
                        # Check if first row looks like headers
                        first_row_cells = first_row.find_all(['td', 'th'])
                        if first_row_cells:
                            # Heuristic: if cells are bold or short, treat as headers
                            potential_headers = [cell.get_text().strip() for cell in first_row_cells]
                            if all(len(h) < 50 for h in potential_headers):  # Headers are usually short
                                headers = potential_headers

            # Extract data rows (skip header rows)
            rows = []
            tbody = table.find('tbody') or table

            for row_idx, row in enumerate(tbody.find_all('tr')):
                # Skip if this is the header row we already processed
                if row_idx == 0 and not table.find('thead') and headers:
                    continue

                cells = []
                for cell in row.find_all(['td', 'th']):
                    cell_text = cell.get_text().strip()
                    # Skip empty cells
                    if cell_text:
                        cells.append({
                            'text': cell_text,
                            'is_header': cell.name == 'th',
                            'rowspan': int(cell.get('rowspan', 1)),
                            'colspan': int(cell.get('colspan', 1)),
                            'parsed_components': self._parse_composite_cell(cell_text)  # ← ADD THIS
                        })

                if cells:
                    rows.append(cells)

            # Only include tables with data
            if rows:
                table_data.append({
                    'index': i,
                    'headers': headers,  # ← ADD THIS
                    'rows': rows,
                    'caption': caption,
                    'context': context,  # ← ADD THIS
                    'num_columns': len(headers) if headers else len(rows[0]) if rows else 0,
                    'num_rows': len(rows)
                })

        return table_data

    def _extract_structured_data(self, soup: BeautifulSoup) -> List[Dict]:
        """1. Extract JSON-LD, Schema.org structured data"""
        structured_data = []

        # JSON-LD extraction
        for script in soup.find_all('script', type='application/ld+json'):
            try:
                json_data = json.loads(script.string)
                structured_data.append({
                    'type': 'json-ld',
                    'data': json_data
                })
            except (json.JSONDecodeError, TypeError):
                continue

        # Microdata extraction
        for item in soup.find_all(attrs={'itemscope': True}):
            microdata = {
                'type': 'microdata',
                'itemtype': item.get('itemtype', ''),
                'properties': {}
            }

            for prop in item.find_all(attrs={'itemprop': True}):
                prop_name = prop.get('itemprop')
                prop_value = prop.get('content') or prop.get_text().strip()
                microdata['properties'][prop_name] = prop_value

            if microdata['properties']:
                structured_data.append(microdata)

        return structured_data

    def _extract_main_content(self, soup: BeautifulSoup) -> List[str]:
        """Smart extraction of main content paragraphs"""
        paragraphs = []

        content_selectors = [
            'main p',
            'article p',
            '[role="main"] p',
            '.content p, .main-content p, .post-content p, .entry-content p',
            '.container p, .wrapper p',
            'p'
        ]

        # Remove unwanted elements
        for unwanted in soup(['script', 'style', 'nav', 'footer', 'header', '.sidebar', '.navigation']):
            unwanted.decompose()

        for selector in content_selectors:
            try:
                p_tags = soup.select(selector)
                if p_tags:
                    for p in p_tags:
                        text = p.get_text().strip()
                        if (text and
                                len(text) > 30 and
                                not text.lower().startswith(('cookie', 'privacy', 'terms')) and
                                len(text.strip()) > 5):
                            paragraphs.append(text)
                    if paragraphs:
                        break
            except Exception:
                continue

        return paragraphs[:50]

    def _extract_academic_content(self, soup: BeautifulSoup) -> Dict:
        """2. Extract university-specific academic content"""
        academic_content = {
            'course_codes': [],
            'degree_programs': [],
            'requirements': [],
            'deadlines': [],
            'gpa_mentions': [],
            'credit_hours': [],
            'tuition_fees': [],
            'admission_requirements': [],
            'percentage_mentions': [],  # ADD for Indian system
            'cgpa_mentions': [],  # ADD
            'semester_system': [],  # ADD
        }

        page_text = soup.get_text()

        # Indian percentage pattern
        percentage_pattern = r'\b\d{1,3}(?:\.\d{1,2})?\s*%\s*(?:marks?|aggregate)?'
        academic_content['percentage_mentions'] = re.findall(percentage_pattern, page_text, re.IGNORECASE)

        # CGPA pattern (out of 10)
        cgpa_pattern = r'\b\d\.\d{1,2}\s*(?:CGPA|cgpa)\b|\bCGPA\s*(?:of\s*)?\d\.\d{1,2}\b'
        academic_content['cgpa_mentions'] = re.findall(cgpa_pattern, page_text, re.IGNORECASE)

        # Semester system
        semester_pattern = r'\b(?:semester|sem)\s*[1-8IVX]+\b'
        academic_content['semester_system'] = re.findall(semester_pattern, page_text, re.IGNORECASE)

        # Course codes (e.g., CS101, MATH203, ENG-101)
        course_pattern = r'\b[A-Z]{2,4}[-\s]?\d{3,4}[A-Z]?\b'
        academic_content['course_codes'] = list(set(re.findall(course_pattern, page_text)))

        # GPA mentions
        gpa_pattern = r'\b\d\.\d{1,2}\s*GPA\b|\bGPA\s*of\s*\d\.\d{1,2}\b|\b\d\.\d{1,2}/4\.0\b'
        academic_content['gpa_mentions'] = re.findall(gpa_pattern, page_text, re.IGNORECASE)

        # Credit hours
        credit_pattern = r'\b\d{1,3}\s*credit\s*hours?\b|\b\d{1,3}\s*credits?\b'
        academic_content['credit_hours'] = re.findall(credit_pattern, page_text, re.IGNORECASE)

        # Tuition and fees
        fee_pattern = r'\$[\d,]+(?:\.\d{2})?\s*(?:per\s+(?:year|semester|credit))?|\b\d+\s*(?:thousand|lakh)\s*(?:rupees?|INR)\b'
        academic_content['tuition_fees'] = re.findall(fee_pattern, page_text, re.IGNORECASE)

        # Deadline keywords with context
        deadline_keywords = ['deadline', 'due date', 'application due', 'registration ends', 'last date']
        for keyword in deadline_keywords:
            matches = re.finditer(rf'.{{0,50}}{re.escape(keyword)}.{{0,50}}', page_text, re.IGNORECASE)
            for match in list(matches)[:5]:  # Limit to 5 per keyword
                academic_content['deadlines'].append(match.group().strip())

        # Degree programs
        degree_patterns = [
            r'\b(Bachelor|Master|PhD|Doctorate|B\.?Tech|M\.?Tech|MBA|BBA)\s+(?:of\s+|in\s+)?([A-Za-z\s&]+)',
            r'\bB\.?[AS]\.?\s+in\s+([A-Za-z\s&]+)',
            r'\bM\.?[AS]\.?\s+in\s+([A-Za-z\s&]+)'
        ]

        for pattern in degree_patterns:
            matches = re.findall(pattern, page_text, re.IGNORECASE)
            for match in matches:
                if isinstance(match, tuple):
                    degree = ' '.join(match).strip()
                else:
                    degree = match.strip()
                if len(degree) > 5 and len(degree) < 100:
                    academic_content['degree_programs'].append(degree)

        # Admission requirements
        req_keywords = ['eligibility', 'requirement', 'prerequisite', 'qualification needed']
        for keyword in req_keywords:
            matches = re.finditer(rf'.{{0,100}}{re.escape(keyword)}.{{0,100}}', page_text, re.IGNORECASE)
            for match in list(matches)[:3]:
                academic_content['admission_requirements'].append(match.group().strip())

        return academic_content

    def _extract_dates_and_events(self, soup: BeautifulSoup) -> List[Dict]:
        """3. Extract dates, times, and event information"""
        dates_events = []

        # Look for time elements
        for time_elem in soup.find_all('time'):
            datetime_attr = time_elem.get('datetime', '')
            text = time_elem.get_text().strip()

            dates_events.append({
                'type': 'time_element',
                'datetime': datetime_attr,
                'text': text,
                'context': time_elem.parent.get_text()[:150] if time_elem.parent else ''
            })

        # Look for event-specific patterns
        event_patterns = [
            r'\b(?:event|seminar|workshop|conference|meeting)\s+(?:on|at)?\s*(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})',
            r'\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+\d{2,4}\s+(?:at\s+)?\d{1,2}:\d{2}\s*(?:AM|PM)?',
            r'\b\d{1,2}:\d{2}\s*(?:AM|PM)\s+(?:to|-)?\s*\d{1,2}:\d{2}\s*(?:AM|PM)?'
        ]

        page_text = soup.get_text()
        for pattern in event_patterns:
            matches = re.finditer(pattern, page_text, re.IGNORECASE)
            for match in list(matches)[:10]:
                context_start = max(0, match.start() - 100)
                context_end = min(len(page_text), match.end() + 100)
                context = page_text[context_start:context_end].strip()

                dates_events.append({
                    'type': 'event_pattern',
                    'matched_text': match.group(),
                    'context': context,
                    'pattern_used': pattern
                })

        # Look for academic calendar dates
        academic_dates = ['semester', 'exam', 'registration', 'admission', 'holiday', 'break']
        for keyword in academic_dates:
            pattern = rf'{keyword}.*?(\d{{1,2}}[/-]\d{{1,2}}[/-]\d{{2,4}}|\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{{1,2}},?\s+\d{{2,4}})'
            matches = re.finditer(pattern, page_text, re.IGNORECASE)
            for match in list(matches)[:5]:
                dates_events.append({
                    'type': 'academic_date',
                    'keyword': keyword,
                    'matched_text': match.group(),
                    'context': match.group()
                })

        return dates_events

    def _extract_contact_info(self, soup: BeautifulSoup) -> Dict:
        """4. Extract contact information"""
        contact_info = {
            'emails': [],
            'phones': [],
            'addresses': [],
            'social_links': [],
            'office_hours': [],
            'departments': []
        }

        page_text = soup.get_text()

        # Email extraction
        email_pattern = r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b'
        contact_info['emails'] = list(set(re.findall(email_pattern, page_text)))

        # Phone extraction (multiple formats)
        phone_patterns = [
            r'\b\+?1?[-.\s]?\(?[0-9]{3}\)?[-.\s]?[0-9]{3}[-.\s]?[0-9]{4}\b',  # US format
            r'\b\+\d{1,3}[-.\s]?\d{3,4}[-.\s]?\d{3,4}[-.\s]?\d{3,4}\b',  # International
            r'\b\d{10}\b'  # 10-digit numbers
        ]

        for pattern in phone_patterns:
            phones = re.findall(pattern, page_text)
            contact_info['phones'].extend(phones)

        contact_info['phones'] = list(set(contact_info['phones']))

        # Address extraction
        address_patterns = [
            r'\d+\s+[A-Za-z\s,]+(?:Street|St|Avenue|Ave|Road|Rd|Drive|Dr|Lane|Ln|Boulevard|Blvd)[A-Za-z\s,\d]*(?:\d{5})?',
            r'[A-Za-z\s]+Campus[A-Za-z\s,]*(?:\d{6})?',
            r'(?:Address|Location|Campus):\s*([A-Za-z0-9\s,.-]+)'
        ]

        for pattern in address_patterns:
            matches = re.findall(pattern, page_text, re.IGNORECASE)
            for match in matches:
                if isinstance(match, str) and 20 < len(match) < 200:
                    contact_info['addresses'].append(match.strip())

        # Social media links
        social_domains = ['facebook.com', 'twitter.com', 'linkedin.com', 'instagram.com', 'youtube.com']
        for link in soup.find_all('a', href=True):
            href = link['href']
            for domain in social_domains:
                if domain in href:
                    contact_info['social_links'].append({
                        'platform': domain.split('.')[0],
                        'url': href,
                        'text': link.get_text().strip()
                    })
                    break

        # Office hours
        office_pattern = r'office\s+hours?:?\s*([^.!?]*(?:AM|PM|am|pm)[^.!?]*)'
        office_matches = re.findall(office_pattern, page_text, re.IGNORECASE)
        contact_info['office_hours'] = [match.strip() for match in office_matches[:5]]

        return contact_info

    def _extract_forms(self, soup: BeautifulSoup) -> List[Dict]:
        """5. Extract form information"""
        forms = []

        for form in soup.find_all('form'):
            form_data = {
                'action': form.get('action', ''),
                'method': form.get('method', 'get').lower(),
                'name': form.get('name', '') or form.get('id', ''),
                'fields': [],
                'submit_buttons': []
            }

            # Extract form fields
            for field in form.find_all(['input', 'textarea', 'select']):
                field_info = {
                    'type': field.get('type', field.name),
                    'name': field.get('name', ''),
                    'id': field.get('id', ''),
                    'required': field.has_attr('required'),
                    'placeholder': field.get('placeholder', ''),
                    'label': ''
                }

                # Try to find associated label
                field_id = field.get('id')
                if field_id:
                    label = form.find('label', {'for': field_id})
                    if label:
                        field_info['label'] = label.get_text().strip()

                # For select elements, get options
                if field.name == 'select':
                    options = [opt.get_text().strip() for opt in field.find_all('option') if opt.get_text().strip()]
                    field_info['options'] = options

                form_data['fields'].append(field_info)

            # Extract submit buttons
            for button in form.find_all(['input', 'button'], type='submit'):
                form_data['submit_buttons'].append({
                    'text': button.get('value', '') or button.get_text().strip(),
                    'name': button.get('name', '')
                })

            if form_data['fields']:
                forms.append(form_data)

        return forms

    def _extract_media_content(self, soup: BeautifulSoup, base_url: str) -> Dict:
        """6. Extract media content"""
        media_content = {
            'images': [],
            'videos': [],
            'audio': [],
            'documents': [],
            'download_links': []
        }

        # Images
        for img in soup.find_all('img', src=True):
            src = urljoin(base_url, img['src'])
            media_content['images'].append({
                'src': src,
                'alt': img.get('alt', ''),
                'title': img.get('title', ''),
                'width': img.get('width', ''),
                'height': img.get('height', ''),
                'class': ' '.join(img.get('class', []))
            })

        # Videos
        for video in soup.find_all('video'):
            src = video.get('src') or (video.find('source', src=True) or {}).get('src', '')
            if src:
                media_content['videos'].append({
                    'src': urljoin(base_url, src),
                    'type': 'video_element',
                    'controls': video.has_attr('controls'),
                    'autoplay': video.has_attr('autoplay')
                })

        # Embedded videos (YouTube, Vimeo)
        for iframe in soup.find_all('iframe', src=True):
            src = iframe['src']
            if any(domain in src for domain in ['youtube.com', 'vimeo.com', 'dailymotion.com']):
                media_content['videos'].append({
                    'src': src,
                    'type': 'embedded_video',
                    'title': iframe.get('title', '')
                })

        # Document links
        doc_extensions = ['.pdf', '.doc', '.docx', '.ppt', '.pptx', '.xls', '.xlsx', '.zip', '.rar']
        for link in soup.find_all('a', href=True):
            href = link['href'].lower()
            for ext in doc_extensions:
                if ext in href:
                    media_content['documents'].append({
                        'url': urljoin(base_url, link['href']),
                        'text': link.get_text().strip(),
                        'type': ext,
                        'title': link.get('title', '')
                    })
                    break

        # Download links (look for download attribute or "download" text)
        for link in soup.find_all('a', href=True):
            if (link.has_attr('download') or
                    'download' in link.get_text().lower() or
                    any(word in link.get_text().lower() for word in
                        ['brochure', 'syllabus', 'prospectus', 'handbook'])):
                media_content['download_links'].append({
                    'url': urljoin(base_url, link['href']),
                    'text': link.get_text().strip(),
                    'download_attr': link.get('download', '')
                })

        return media_content

    def _extract_breadcrumbs(self, soup: BeautifulSoup) -> List[Dict]:
        """7. Extract navigation breadcrumbs"""
        breadcrumbs = []

        # Common breadcrumb selectors
        breadcrumb_selectors = [
            '.breadcrumb', '.breadcrumbs', '[aria-label="breadcrumb"]',
            '.nav-breadcrumb', '.page-breadcrumb', 'nav[role="breadcrumb"]',
            '.breadcrumb-nav', '.navigation-breadcrumb'
        ]

        for selector in breadcrumb_selectors:
            breadcrumb_nav = soup.select_one(selector)
            if breadcrumb_nav:
                items = breadcrumb_nav.find_all(['a', 'span', 'li'])
                for i, item in enumerate(items):
                    text = item.get_text().strip()
                    if text and text not in ['>', '/', '|', '»', '›']:  # Skip separators
                        breadcrumbs.append({
                            'position': i + 1,
                            'text': text,
                            'url': item.get('href', '') if item.name == 'a' else '',
                            'is_current': ('current' in item.get('class', []) or
                                           'active' in item.get('class', []) or
                                           item.get('aria-current') == 'page')
                        })
                if breadcrumbs:
                    break

        return breadcrumbs

    def _extract_faq_content(self, soup: BeautifulSoup) -> List[Dict]:
        """8. Extract FAQ content"""
        faq_content = []

        # Look for FAQ sections by keywords
        faq_keywords = ['frequently asked', 'faq', 'q&a', 'questions and answers', 'common questions']

        for keyword in faq_keywords:
            # Find sections containing FAQ keywords
            faq_sections = soup.find_all(string=re.compile(keyword, re.I))

            for section_indicator in faq_sections:
                parent_section = section_indicator.parent
                while parent_section and parent_section.name not in ['section', 'div', 'article', 'main']:
                    parent_section = parent_section.parent

                if parent_section:
                    # Look for question-answer pairs in various formats

                    # Format 1: H3/H4 questions followed by paragraphs
                    questions = parent_section.find_all(['h3', 'h4', 'h5', 'dt'])
                    for q in questions[:15]:  # Limit to avoid noise
                        question_text = q.get_text().strip()

                        # Skip if doesn't look like a question
                        if not any(question_text.endswith(punct) for punct in ['?', ':']):
                            continue

                        # Find answer (next sibling paragraph or dd)
                        answer_elem = q.find_next_sibling(['p', 'div', 'dd'])
                        answer_text = ''

                        if answer_elem:
                            answer_text = answer_elem.get_text().strip()
                        else:
                            # Look for answer in next few siblings
                            for sibling in q.find_next_siblings(['p', 'div'], limit=3):
                                text = sibling.get_text().strip()
                                if text and len(text) > 20:
                                    answer_text = text
                                    break

                        if question_text and len(question_text) > 10:
                            faq_content.append({
                                'question': question_text,
                                'answer': answer_text[:800],  # Limit answer length
                                'source_section': keyword
                            })

                    # Format 2: Accordion-style (details/summary)
                    for details in parent_section.find_all('details'):
                        summary = details.find('summary')
                        if summary:
                            question = summary.get_text().strip()
                            # Get content after summary
                            answer_parts = []
                            for elem in details.children:
                                if elem != summary and hasattr(elem, 'get_text'):
                                    answer_parts.append(elem.get_text().strip())

                            answer = ' '.join(answer_parts).strip()

                            if question and answer:
                                faq_content.append({
                                    'question': question,
                                    'answer': answer[:800],
                                    'source_section': 'accordion'
                                })

                    if faq_content:
                        break  # Found FAQs, no need to check other keywords

        return faq_content

    def _extract_lists(self, soup: BeautifulSoup) -> List[Dict]:
        """Extract structured list content"""
        lists = []

        for list_elem in soup.find_all(['ul', 'ol', 'dl']):
            # Skip navigation lists
            if any(cls in ' '.join(list_elem.get('class', [])) for cls in ['nav', 'menu', 'breadcrumb']):
                continue

            list_data = {
                'type': list_elem.name,
                'items': [],
                'context': '',
                'class': ' '.join(list_elem.get('class', []))
            }

            # Get context (preceding heading)
            prev_heading = list_elem.find_previous(['h1', 'h2', 'h3', 'h4', 'h5', 'h6'])
            if prev_heading:
                list_data['context'] = prev_heading.get_text().strip()

            if list_elem.name in ['ul', 'ol']:
                for li in list_elem.find_all('li', recursive=False):
                    item_text = li.get_text().strip()
                    if item_text and len(item_text) > 5:
                        list_data['items'].append(item_text[:300])  # Limit item length

            elif list_elem.name == 'dl':
                dts = list_elem.find_all('dt')
                dds = list_elem.find_all('dd')
                for dt, dd in zip(dts, dds):
                    list_data['items'].append({
                        'term': dt.get_text().strip(),
                        'definition': dd.get_text().strip()[:300]
                    })

            if list_data['items'] and len(list_data['items']) >= 2:  # Only include substantial lists
                lists.append(list_data)

        return lists[:20]  # Limit total lists

    def _extract_semantic_sections(self, soup: BeautifulSoup) -> List[Dict]:
        """Extract content from semantic HTML5 sections"""
        sections = []
        semantic_elements = ['article', 'section', 'aside', 'main', 'header', 'footer']

        for elem_name in semantic_elements:
            for elem in soup.find_all(elem_name):
                heading = elem.find(['h1', 'h2', 'h3', 'h4', 'h5', 'h6'])
                heading_text = heading.get_text().strip() if heading else ''

                # Get meaningful content (exclude navigation, ads, etc.)
                content_parts = []
                for p in elem.find_all('p')[:5]:  # Limit paragraphs
                    text = p.get_text().strip()
                    if text and len(text) > 30:
                        content_parts.append(text)

                content = ' '.join(content_parts)

                if content and len(content) > 100:
                    sections.append({
                        'element': elem_name,
                        'heading': heading_text,
                        'content': content[:800],
                        'id': elem.get('id', ''),
                        'class': ' '.join(elem.get('class', []))
                    })

        return sections[:15]  # Limit sections

    ####### NEwly added code for target section URLS #########
    def load_all_urls_from_json(self, json_file_path: str, max_urls: int = None):
        """
        Load ALL URLs (internal + external) from JSON file into crawler queue

        Args:
            json_file_path: Path to JSON file
            max_urls: Optional limit on total URLs to load
        """
        logger.info(f" Loading ALL URLs from: {json_file_path}")

        urls_loaded = 0

        try:
            with open(json_file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                # print(data)

            # Get both internal and external URLs
            # internal_urls = data.get('urls', {}).get('internal', [])
            # external_urls = data.get('urls', {}).get('external', [])
            #
            # # Combine both lists
            # all_urls = internal_urls + external_urls

            urls_dict = data.get("urls", {})
            internal_urls = urls_dict.get("internal", [])
            external_urls = urls_dict.get("external", [])
            all_urls = internal_urls + external_urls

            # logger.info(
            #     f" Found {len(internal_urls)} internal + {len(external_urls)} external = {len(all_urls)} total URLs")

            for url in all_urls:
                # Check limit
                if max_urls and urls_loaded >= max_urls:
                    break

                    # Skip unwanted URLs
                if ("webstor.srmist.edu.in" in url.lower() or
                        "downloads" in url.lower() or
                        not url.startswith("https://www.srmist.edu.in")):
                    logger.info(f"Skipping unwanted URL: {url}")
                    continue

                    # Add only allowed URLs
                if url and url.startswith('http'):
                    self.urls_to_visit.append((url, 0, self.start_url))
                    urls_loaded += 1

            logger.info(f" Loaded {urls_loaded} URLs into crawler queue")
            return urls_loaded

        except FileNotFoundError:
            logger.error(f" File not found: {json_file_path}")
            return 0
        except Exception as e:
            logger.error(f" Error loading URLs: {e}")
            return 0

    """Updated code"""

    def _crawl_single_page(self, url: str, depth: int, parent_url: str) -> Optional[PageContent]:
        """Crawl single page and extract content with incremental logic"""

        try:
            # Check if we should recrawl this URL
            should_crawl, reason = self._should_recrawl_url(url, depth)

            if not should_crawl:
                logger.info(f"Skipping {url}: {reason}")
                with self.lock:
                    self.skipped_urls.add(url)
                return None

            # Check headers BEFORE making expensive GET request
            headers_info = {}
            if reason == "check_headers":
                is_modified, headers_info = self._check_url_modified(url)
                if not is_modified:
                    logger.info(f"Not modified by headers: {url}")
                    with self.lock:
                        self.skipped_urls.add(url)
                    return None  # Skip GET entirely

            logger.info(f"Crawling (depth {depth}): {url} - {reason}")

            # NOW make GET request only when needed
            response = None
            for attempt in range(self.config['max_retries']):
                try:
                    response = self.session.get(url, timeout=self.config['timeout'])
                    break
                except requests.exceptions.RequestException as e:
                    if attempt == self.config['max_retries'] - 1:
                        raise e
                    time.sleep(1)

            if response is None:
                logger.warning(f"No response for {url}")
                with self.lock:
                    self.failed_urls.add(url)
                return None

            if response.status_code != 200:
                logger.warning(f'HTTP {response.status_code} for {url}')
                with self.lock:
                    self.failed_urls.add(url)
                return None

            # Parse content
            soup = BeautifulSoup(response.content, 'html.parser')

            ### New Content ###
            # ADD THIS: Extract ETag and Last-Modified from GET response headers
            actual_etag = response.headers.get('ETag', '').strip('"') or response.headers.get('etag', '').strip('"')
            actual_last_modified = response.headers.get('Last-Modified', '') or response.headers.get('last-modified',
                                                                                                     '')
            # Debug logging to see what headers we got
            if actual_etag or actual_last_modified:
                logger.debug(f"Headers for {url}: ETag='{actual_etag}', Last-Modified='{actual_last_modified}'")
            else:
                logger.debug(f"No cache headers for {url}")

            # Prepare actual headers info for content extraction
            actual_headers_info = {
                'etag': actual_etag,
                'last_modified': actual_last_modified,
                'content_type': response.headers.get('Content-Type', ''),
                'content_length': response.headers.get('Content-Length', ''),
            }

            # Extract page content with ACTUAL headers from GET response
            content = self._extract_page_content(url, soup, depth, parent_url, actual_headers_info)
            content.status_code = response.status_code
            content.content_length = len(response.content)

            # Override etag and last_modified with actual values from response
            content.etag = actual_etag if actual_etag else content.etag
            content.last_modified = actual_last_modified if actual_last_modified else content.last_modified

            # # Extract page content
            # content = self._extract_page_content(url, soup, depth, parent_url, headers_info)
            # content.status_code = response.status_code
            # content.content_length = len(response.content)

            # If URL in history and content hash unchanged, mark as skipped for update,
            # but STILL extract links (so crawl can expand).
            if url in self.crawl_history:
                old_hash = self.crawl_history[url].content_hash
                if old_hash == content.content_hash:
                    logger.info(f"Content unchanged for {url} - extracting links only.")
                    # Record as skipped (not updated), but continue to extract links for discovery
                    with self.lock:
                        self.skipped_urls.add(url)
                    # ALWAYS extract links for discovery, even from unchanged pages
                    if depth < self.config['max_depth']:
                        new_links = self._extract_links_from_page(soup, url)
                        with self.lock:
                            for link in new_links:
                                if self._is_valid_url(link, depth + 1):
                                    self.urls_to_visit.append((link, depth + 1, url))
                    return None  # No content, no link extraction

            # If new content or not in history -> treat as updated/new
            with self.lock:
                self.updated_urls.add(url)

            # Save crawl record
            crawl_count = self.crawl_history[url].crawl_count + 1 if url in self.crawl_history else 1
            record = CrawlRecord(
                url=url,
                last_crawled=datetime.now().isoformat(),
                content_hash=content.content_hash,
                status_code=response.status_code,
                last_modified=content.last_modified,
                etag=content.etag,
                depth=depth,
                parent_url=parent_url,
                crawl_count=crawl_count
            )
            self._save_crawl_record(record)
            self.crawl_history[url] = record

            # Extract new links to visit
            if depth < self.config['max_depth']:
                new_links = self._extract_links_from_page(soup, url)
                with self.lock:
                    for link in new_links:
                        if self._is_valid_url(link, depth + 1):
                            self.urls_to_visit.append((link, depth + 1, url))

            return content

        except Exception as e:
            logger.error(f'Error crawling {url}: {e}')
            with self.lock:
                self.failed_urls.add(url)
            return None

    """updated code"""

    def crawl_website(self) -> List[PageContent]:
        """Main crawling method with incremental support"""
        session_id = datetime.now().strftime('%Y%m%d_%H%M%S')
        logger.info(f"Starting incremental crawling session {session_id}: {self.start_url}")
        logger.info(
            f"Config: max_pages={self.config['max_pages']}, max_depth={self.config['max_depth']}, incremental={self.config['incremental_mode']}")

        start_time = datetime.now()
        crawled_count = 0


        # Main loop: process until we hit max_pages or run out of URLs
        """Updated code"""
        if self.config['incremental_mode'] and len(self.crawl_history) > 0:
            # Only seed if we have few URLs to start with
            if len(self.urls_to_visit) <= 5:  # Adjustable threshold
                logger.info("Seeding queue with historical URLs...")

                # Sort by last crawled (oldest first) for better coverage
                sorted_history = sorted(
                    self.crawl_history.items(),
                    key=lambda x: x[1].last_crawled or '1970-01-01'
                )

                added_count = 0
                for hist_url, record in sorted_history:
                    if len(self.urls_to_visit) >= self.config['max_pages'] or added_count >= 50:
                        break

                    if hist_url not in self.visited_urls:
                        hist_depth = getattr(record, 'depth', 0)
                        normalized = self._normalize_url(hist_url)
                        if self._is_valid_url(normalized, hist_depth):
                            self.urls_to_visit.append((normalized, hist_depth, record.parent_url))
                            added_count += 1

                logger.info(f"Added {added_count} historical URLs to queue")
        crawled_count = 0
        while self.urls_to_visit and crawled_count < self.config['max_pages']:
            current_url, depth, parent_url = self.urls_to_visit.popleft()

            # Normalize and skip duplicates quickly
            current_url = self._normalize_url(current_url)

            # Skip if already processed in this session
            if current_url in self.visited_urls:
                continue

            # Mark as visited
            self.visited_urls.add(current_url)

            # Crawl the page
            content = self._crawl_single_page(current_url, depth, parent_url)

            if content:
                if self.save_page_content_to_database(content):
                    crawled_count += 1
                    self.crawled_this_session += 1  # ← ADD THIS
                    # Don't append to extracted_content - it's already in DB!
                    # Only keep for session stats if needed
                    logger.info(f"Saved: {current_url}")
                else:
                    logger.warning(f"Failed to save content for {current_url}")

        time.sleep(self.config['delay'])
        end_time = datetime.now()
        self._save_session_info(session_id, start_time, end_time,crawled_count)

        logger.info(f'Incremental crawling completed!')
        logger.info(f"Session: {session_id}")
        logger.info(f"Pages saved to database: {crawled_count}")

        return crawled_count

    def _save_session_info(self, session_id: str, start_time: datetime, end_time: datetime, crawled_count: int):
        """Save crawling session info to MongoDB"""
        try:
            collection = self.db["crawl_sessions"]
            doc = {
                "session_id": session_id,
                "start_time": start_time.isoformat(),
                "end_time": end_time.isoformat(),
                "pages_crawled": crawled_count,
                "pages_updated": len(self.updated_urls),
                "pages_skipped": len(self.skipped_urls),
                "config_used": json.loads(json.dumps(self.config, cls=SetEncoder))
            }
            collection.insert_one(doc)
        except Exception as e:
            logger.error(f"Error saving session info to MongoDB: {e}")

    """SAVE LOCAL DIRECTORY"""
    # def save_results(self, output_dir: str = output_file) -> Dict[str, str]:
    #     """Save crawling results to cumulative JSON file"""
    #     os.makedirs(output_dir, exist_ok=True)
    #     domain_name = self.domain.replace('.', '_')
    #
    #     # Use date-only timestamp for daily files, or fixed filename for true cumulative
    #     date_stamp = datetime.now().strftime('%Y%m%d')  # Daily files
    #     # OR use fixed filename: json_file = os.path.join(output_dir, f"{domain_name}_crawldata.json")
    #     json_file = os.path.join(output_dir, f"{domain_name}_crawldata_{date_stamp}.json")
    #
    #     # Load existing data
    #     existing_data = []
    #     if os.path.exists(json_file):
    #         try:
    #             with open(json_file, "r", encoding="utf-8") as f:
    #                 existing_data = json.load(f)
    #         except (json.JSONDecodeError, IOError) as e:
    #             logger.warning(f"Could not load existing data: {e}")
    #             existing_data = []
    #
    #     # Append new data
    #     new_data = [asdict(content) for content in self.extracted_content]
    #
    #     # Create URL-based lookup for efficient deduplication
    #     existing_urls = {item["url"]: item for item in existing_data}
    #
    #     # Update with new data (overwrites if URL exists)
    #     for item in new_data:
    #         existing_urls[item["url"]] = item
    #
    #     # Convert back to list
    #     final_data = list(existing_urls.values())
    #
    #     # Sort by URL for consistency
    #     final_data.sort(key=lambda x: x["url"])
    #
    #     # Save back to file
    #     try:
    #         with open(json_file, "w", encoding="utf-8") as f:
    #             json.dump(final_data, f, indent=2, ensure_ascii=False)
    #         logger.info(f"Saved {len(final_data)} total pages to {json_file}")
    #     except IOError as e:
    #         logger.error(f"Error saving results: {e}")
    #         return {}
    #
    #     return {"cumulative_json": json_file}

    def get_incremental_statistics(self) -> Dict:
        """Get detailed incremental crawling statistics"""
        return {
            'total_pages_in_history': len(self.crawl_history),
            'pages_crawled_this_session': self.crawled_this_session,
            # 'pages_crawled_this_session': len(self.extracted_content),
            'pages_updated_this_session': len(self.updated_urls),
            'pages_skipped_this_session': len(self.skipped_urls),
            'failed_urls': len(self.failed_urls),
            'total_urls_discovered': len(self.all_discovered_urls),
            'incremental_efficiency': len(self.skipped_urls) / max(len(self.skipped_urls) + len(self.extracted_content),
                                                                   1),
            'crawl_history_size': len(self.crawl_history),
            'mongo_info': {
                'database': self.mongo_config['database'],
                'host': self.mongo_config['host']
            }
        }

    def force_full_recrawl(self):
        """Force a full recrawl by clearing history for this domain in MongoDB"""
        logger.warning("Forcing full recrawl - clearing crawl history from MongoDB")
        try:
            coll = self.db["crawl_history"]
            domain_re = re.escape(self.domain)
            result = coll.delete_many({"url": {"$regex": domain_re}})
            self.crawl_history = {}
            logger.info(f"Cleared {result.deleted_count} crawl history records from MongoDB")
        except Exception as e:
            logger.error(f"Error clearing crawl history from MongoDB: {e}")


# Updated main function

def crawl_website_incrementally_db(url: str, mongo_config: Dict, **kwargs):
    """
    Crawl website and store results directly in MongoDB (no JSON files)
    """
    scraping_config.update(kwargs)

    if 'incremental_mode' not in scraping_config:
        scraping_config['incremental_mode'] = True

    crawler = IncrementalWebCrawler(url, scraping_config, mongo_config=mongo_config)

    # Crawl and save to MongoDB
    pages_processed = crawler.crawl_website()

    # Get database statistics
    db_stats = crawler.get_database_statistics()
    crawler_stats = crawler.get_incremental_statistics()

    return pages_processed, db_stats, crawler_stats, crawler

def get_default_json_file():
    # list all JSON files in the directory
    json_files = list(TARGET_SECTION_URLS.glob("*.json"))
    # print(json_files)

    if not json_files:
        raise FileNotFoundError("No JSON file found inside target_sections_urls directory")

    if len(json_files) > 1:
        print("Multiple JSON files found, using the first one automatically")

    return json_files[0]  # return Path object

if __name__ == '__main__':
    print("=== MongoDB Incremental Autonomous Crawling ===")

    choice = input("\nEnter choice (1 or 2): ").strip()
    website_url_link = website_url

    try:
        if choice == '2':
            # ===== MODE 2: Load ALL URLs from JSON =====
            print(f"\n Loading ALL URLs from JSON file...")

            # Ask for JSON file path
            # json_file = input("Enter JSON file path (or press Enter for default): ").strip()
            # if not json_file:
            #     json_file = r'target_sections_urls\www_srmist_edu_in_complete_20251119_132919.json'

            json_file = get_default_json_file()
            print(f"Using JSON file: {json_file}")

            # # Ask for max pages
            max_pages = input("Max pages to crawl (press Enter for all): ").strip()
            max_pages = int(max_pages) if max_pages else None

            # Create crawler
            crawler = IncrementalWebCrawler(
                website_url_link,
                mongo_config=mongo_config,
                config={
                    'max_pages': max_pages or 5000,
                    'max_depth': 1,  # Low depth since we have direct URLs
                    'incremental_mode': True,
                    'delay': 1
                }
            )

            # Clear default queue and load ALL URLs from JSON
            crawler.urls_to_visit.clear()
            urls_loaded = crawler.load_all_urls_from_json(json_file, max_pages)

            if urls_loaded == 0:
                print(" No URLs loaded. Exiting.")
                exit(1)

            print(f"\n Starting crawl of {urls_loaded} URLs (internal + external)...\n")

            # Crawl
            pages_processed = crawler.crawl_website()

            # Get statistics
            db_stats = crawler.get_database_statistics()
            crawler_stats = crawler.get_incremental_statistics()

            # Results
            print("\n" + "=" * 70)
            print(" CRAWL COMPLETE!")
            print("=" * 70)
            print(f"JSON file: {json_file}")
            print(f"URLs loaded: {urls_loaded}")
            print(f"Pages crawled: {pages_processed}")
            print(f"Pages updated: {crawler_stats['pages_updated_this_session']}")
            print(f"Pages skipped: {crawler_stats['pages_skipped_this_session']}")
            print(f"Database total: {db_stats.get('total_pages', 0)}")
            print(f"MongoDB: {crawler_stats['mongo_info']['host']} / {crawler_stats['mongo_info']['database']}")
            print("=" * 70)


        else:
            # ===== MODE 1: Normal crawl =====
            print("Running incremental crawl with MongoDB backend...")
            content, db_stats, stats, crawler = crawl_website_incrementally_db(
                website_url_link,
                mongo_config=mongo_config,
            )

            print(f"\nCrawl Results:")
            print(f"Pages crawled this session: {content}")
            print(f"Pages updated: {stats['pages_updated_this_session']}")
            print(f"Pages skipped: {stats['pages_skipped_this_session']}")
            print(f"Total pages in history: {stats['total_pages_in_history']}")
            print(f"Incremental efficiency: {stats['incremental_efficiency']:.2%}")
            print(f"MongoDB: {stats['mongo_info']['host']} / {stats['mongo_info']['database']}")
            print("Database stats:", db_stats)

            # Uncomment to force full recrawl next time
            # crawler.force_full_recrawl()

            print("\n=== Run again to see incremental benefits ===")
            print("Most URLs will be skipped on subsequent runs unless content changes!")

    except Exception as e:
        print(f"Error: {e}")
        print("Please check your MongoDB configuration and ensure:")
        print("1. MongoDB is running and accessible")
        print("2. Database exists or user has permission to write to it")
        print("3. pymongo is installed (pip install pymongo)")
        print("4. Connection string is correct")
        print("5. URL file exists (if using mode 2)")