import requests
import time
import json
import os
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, urlunparse
from collections import deque
from datetime import datetime
from typing import Set, Dict, List, Tuple
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


class FastURLCounter:
    """Lightweight URL discovery and counter"""

    def __init__(self, start_url: str, config: Dict = None):
        self.start_url = start_url
        parsed = urlparse(start_url)
        self.domain = parsed.netloc
        self.base_scheme = parsed.scheme

        # Default configuration
        self.config = {
            'max_depth': 5,
            'timeout': 10,
            'delay': 0.3,
            'user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'exclude_extensions': [
                '.jpg', '.jpeg', '.png', '.gif', '.svg', '.ico',
                '.pdf', '.zip', '.mp4', '.mp3', '.avi', '.mov',
                '.css', '.js', '.woff', '.woff2', '.ttf', '.eot'
            ],
            'exclude_patterns': [
                '/wp-admin/', '/wp-content/uploads/',
                '/cdn-cgi/', '/assets/images/'
            ],
            'include_patterns': [],  # NEW: Only crawl URLs matching these patterns
            'max_urls': None,
            'use_head_requests': True
        }

        if config:
            self.config.update(config)

        # Session for connection pooling
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': self.config['user_agent'],
            # 'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            # 'Accept-Language': 'en-US,en;q=0.9',
            # 'Accept-Encoding': 'gzip, deflate, br',
            # 'Connection': 'keep-alive',
            # 'Upgrade-Insecure-Requests': '1',
            # 'Sec-Fetch-Dest': 'document',
            # 'Sec-Fetch-Mode': 'navigate',
            # 'Sec-Fetch-Site': 'none',
            # 'Cache-Control': 'max-age=0',
        })

        # State tracking
        self.urls_to_visit = deque([(start_url, 0)])
        self.visited_urls: Set[str] = set()
        self.internal_urls: Set[str] = set()
        self.external_urls: Set[str] = set()
        self.failed_urls: Set[str] = set()
        self.url_metadata: Dict[str, Dict] = {}
        self.urls_by_depth: Dict[int, List[str]] = {}

    def _normalize_url(self, url: str) -> str:
        """Normalize URL for consistent comparison"""
        try:
            parsed = urlparse(url)
            normalized = urlunparse((
                parsed.scheme,
                parsed.netloc.lower(),
                parsed.path.rstrip('/') if parsed.path != '/' else '/',
                parsed.params,
                parsed.query,
                ''
            ))
            return normalized
        except:
            return url

    def _is_valid_url(self, url: str, depth: int) -> bool:
        """Check if URL should be processed - UPDATED WITH INCLUDE PATTERNS"""
        try:
            parsed = urlparse(url)

            # Must be same domain
            if parsed.netloc != self.domain:
                return False

            # Check depth
            if depth >= self.config['max_depth']:
                return False

            # Check extensions
            path = parsed.path.lower()
            if any(path.endswith(ext) for ext in self.config['exclude_extensions']):
                return False

            # NEW: Check include patterns FIRST (if specified)
            # if self.config['include_patterns']:
            #     # URL must match at least one include pattern
            #     if not any(pattern.lower() in url.lower() for pattern in self.config['include_patterns']):
            #         return False

            if self.config['include_patterns']:
                # Allow start URL and direct children to pass through
                parsed = urlparse(url)
                is_homepage = parsed.path in ['/', '']

                if not is_homepage:
                    # URL must match at least one include pattern
                    if not any(pattern.lower() in url.lower() for pattern in self.config['include_patterns']):
                        return False

            # Check exclude patterns
            if any(pattern in url for pattern in self.config['exclude_patterns']):
                return False

            return True
        except:
            return False

    def _extract_links(self, soup: BeautifulSoup, current_url: str) -> List[str]:
        """Extract all links from page"""
        links = []

        for link_tag in soup.find_all('a', href=True):
            href = link_tag['href'].strip()

            if not href or href.startswith(('#', 'javascript:', 'mailto:', 'tel:')):
                continue

            absolute_url = urljoin(current_url, href)
            normalized = self._normalize_url(absolute_url)
            links.append(normalized)

        return links

    def count_urls(self) -> Dict:
        """Main counting method - discovers all URLs"""
        logger.info(f" Starting URL discovery for: {self.start_url}")
        logger.info(f"Config: max_depth={self.config['max_depth']}, "
                    f"max_urls={self.config['max_urls']}")

        # Log include patterns if specified
        if self.config['include_patterns']:
            logger.info(f" Targeting sections: {', '.join(self.config['include_patterns'])}")

        start_time = datetime.now()
        processed = 0

        while self.urls_to_visit:
            if self.config['max_urls'] and processed >= self.config['max_urls']:
                logger.info(f"Reached max URL limit: {self.config['max_urls']}")
                break

            current_url, depth = self.urls_to_visit.popleft()
            current_url = self._normalize_url(current_url)

            if current_url in self.visited_urls:
                continue

            self.visited_urls.add(current_url)
            self.internal_urls.add(current_url)
            processed += 1

            if depth not in self.urls_by_depth:
                self.urls_by_depth[depth] = []
            self.urls_by_depth[depth].append(current_url)

            if processed % 50 == 0:
                logger.info(
                    f"Progress: {processed} URLs | "
                    f"Queue: {len(self.urls_to_visit)} | "
                    f"Depth: {depth}"
                )

            try:
                status_code = None
                content_type = None

                if self.config['use_head_requests']:
                    try:
                        response = self.session.head(
                            current_url,
                            timeout=self.config['timeout'],
                            allow_redirects=True
                        )
                        status_code = response.status_code
                        content_type = response.headers.get('Content-Type', '')
                    except:
                        pass

                if status_code is None:
                    response = self.session.get(
                        current_url,
                        timeout=self.config['timeout']
                    )
                    status_code = response.status_code
                    content_type = response.headers.get('Content-Type', '')

                self.url_metadata[current_url] = {
                    'status_code': status_code,
                    'content_type': content_type,
                    'depth': depth
                }

                if status_code != 200:
                    logger.debug(f"Status {status_code}: {current_url}")
                    self.failed_urls.add(current_url)
                    continue

                if 'text/html' not in content_type.lower():
                    continue

                if depth < self.config['max_depth'] - 1:
                    if response.request.method == 'HEAD':
                        response = self.session.get(
                            current_url,
                            timeout=self.config['timeout']
                        )

                    soup = BeautifulSoup(response.content, 'html.parser')
                    links = self._extract_links(soup, current_url)

                    for link in links:
                        parsed = urlparse(link)

                        if parsed.netloc == self.domain:
                            if (link not in self.visited_urls and
                                    self._is_valid_url(link, depth + 1)):
                                self.urls_to_visit.append((link, depth + 1))
                        else:
                            self.external_urls.add(link)

                time.sleep(self.config['delay'])

            except requests.exceptions.Timeout:
                logger.warning(f"Timeout: {current_url}")
                self.failed_urls.add(current_url)
            except Exception as e:
                logger.warning(f"Error processing {current_url}: {str(e)[:100]}")
                self.failed_urls.add(current_url)

        end_time = datetime.now()
        duration = (end_time - start_time).total_seconds()

        results = {
            'domain': self.domain,
            'start_url': self.start_url,
            'timestamp': datetime.now().isoformat(),
            'duration_seconds': round(duration, 2),
            'urls_per_second': round(processed / duration, 2) if duration > 0 else 0,
            'statistics': {
                'total_internal_urls': len(self.internal_urls),
                'total_external_urls': len(self.external_urls),
                'total_failed_urls': len(self.failed_urls),
                'total_discovered': len(self.internal_urls) + len(self.external_urls),
                'max_depth_reached': max(self.urls_by_depth.keys()) if self.urls_by_depth else 0,
                'urls_by_depth': {
                    depth: len(urls) for depth, urls in self.urls_by_depth.items()
                }
            },
            'urls': {
                'internal': sorted(list(self.internal_urls)),
                'external': sorted(list(self.external_urls)),
                'failed': sorted(list(self.failed_urls))
            },
            'metadata': self.url_metadata
        }

        logger.info(f" Discovery complete in {duration:.2f} seconds")

        return results

    def save_results(self, results: Dict, output_dir: str = 'url_discovery'):
        """Save results to files"""
        os.makedirs(output_dir, exist_ok=True)

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        domain_name = self.domain.replace('.', '_')

        # Save internal URLs
        internal_file = os.path.join(
            output_dir,
            f"{domain_name}_internal_{timestamp}.txt"
        )
        with open(internal_file, 'w', encoding='utf-8') as f:
            f.write(f"# Internal URLs for {self.domain}\n")
            f.write(f"# Total: {results['statistics']['total_internal_urls']}\n")
            f.write(f"# Generated: {results['timestamp']}\n\n")
            for url in results['urls']['internal']:
                f.write(f"{url}\n")

        # Save external URLs
        external_file = os.path.join(
            output_dir,
            f"{domain_name}_external_{timestamp}.txt"
        )
        with open(external_file, 'w', encoding='utf-8') as f:
            f.write(f"# External URLs from {self.domain}\n")
            f.write(f"# Total: {results['statistics']['total_external_urls']}\n\n")
            for url in results['urls']['external']:
                f.write(f"{url}\n")

        # Save complete results as JSON
        json_file = os.path.join(
            output_dir,
            f"{domain_name}_complete_{timestamp}.json"
        )
        with open(json_file, 'w', encoding='utf-8') as f:
            json.dump(results, f, indent=2, ensure_ascii=False)

        # Save statistics summary
        stats_file = os.path.join(
            output_dir,
            f"{domain_name}_stats_{timestamp}.txt"
        )
        with open(stats_file, 'w', encoding='utf-8') as f:
            f.write(f"URL DISCOVERY STATISTICS\n")
            f.write(f"{'=' * 60}\n\n")
            f.write(f"Domain: {results['domain']}\n")
            f.write(f"Start URL: {results['start_url']}\n")
            f.write(f"Timestamp: {results['timestamp']}\n")
            f.write(f"Duration: {results['duration_seconds']} seconds\n")
            f.write(f"Speed: {results['urls_per_second']} URLs/second\n\n")
            f.write(f"COUNTS:\n")
            f.write(f"  Internal URLs: {results['statistics']['total_internal_urls']:,}\n")
            f.write(f"  External URLs: {results['statistics']['total_external_urls']:,}\n")
            f.write(f"  Failed URLs: {results['statistics']['total_failed_urls']:,}\n")
            f.write(f"  Total Discovered: {results['statistics']['total_discovered']:,}\n\n")
            f.write(f"DEPTH DISTRIBUTION:\n")
            for depth in sorted(results['statistics']['urls_by_depth'].keys()):
                count = results['statistics']['urls_by_depth'][depth]
                f.write(f"  Depth {depth}: {count:,} URLs\n")
            f.write(f"\nMaximum Depth: {results['statistics']['max_depth_reached']}\n")

        return {
            'internal_urls': internal_file,
            'external_urls': external_file,
            'complete_json': json_file,
            'statistics': stats_file
        }

    def print_summary(self, results: Dict):
        """Print results summary to console"""
        print("\n" + "=" * 70)
        print(" URL DISCOVERY COMPLETE")
        print("=" * 70)
        print(f"Domain: {results['domain']}")
        print(f"Duration: {results['duration_seconds']} seconds")
        print(f"Speed: {results['urls_per_second']} URLs/second")
        print("\n STATISTICS:")
        print(f"  Internal URLs: {results['statistics']['total_internal_urls']:,}")
        print(f"  External URLs: {results['statistics']['total_external_urls']:,}")
        print(f"  Failed URLs: {results['statistics']['total_failed_urls']:,}")
        print(f"  Total Discovered: {results['statistics']['total_discovered']:,}")
        print(f"\n DEPTH DISTRIBUTION:")
        for depth in sorted(results['statistics']['urls_by_depth'].keys()):
            count = results['statistics']['urls_by_depth'][depth]
            print(f"  Depth {depth}: {count:,} URLs")
        print(f"\n Maximum Depth: {results['statistics']['max_depth_reached']}")
        print("=" * 70 + "\n")


# ============================================================================
# TARGETED SECTION DISCOVERY - FOR ADMISSION, HOSTEL, PLACEMENT, EVENTS
# ============================================================================

def discover_target_sections(base_url: str, sections: List[str], output_dir: str = 'url_discovery'):
    """
    Discover URLs only in specific sections

    Args:
        base_url: Website base URL (e.g., "https://www.srmap.edu.in/")
        sections: List of section keywords (e.g., ['admission', 'hostel', 'placement', 'events'])
        output_dir: Directory to save results
    """

    print("\n" + "-" * 35)
    print("TARGETED SECTION URL DISCOVERY")
    print("-" * 35)
    print(f"Website: {base_url}")
    print(f"Target Sections: {', '.join(sections)}")
    print()

    # Configuration for targeted discovery
    config = {
        'max_depth': 6,  # Enough depth for section pages
        'max_urls': 10000,  # Safety limit
        'delay': 0.2,  # Fast discovery
        'timeout': 10,
        'use_head_requests': True,

        # KEY: Only crawl URLs matching these patterns
        'include_patterns': sections,

        # Exclude common non-content areas
        'exclude_patterns': [
            '/wp-content/uploads/',
            '/wp-admin/',
            '/assets/',
            '/cdn-cgi/',
            '?page=',  # Pagination
            '/page/',
            '/tag/',  # Tags
            '/category/',  # Categories
            '/author/',  # Author pages
            '/feed/',  # RSS feeds
            '/print/',  # Print versions
            '/share/',  # Share links
        ]
    }

    # Create counter and run
    counter = FastURLCounter(base_url, config)
    results = counter.count_urls()

    # Print summary
    counter.print_summary(results)

    # Save results
    saved_files = counter.save_results(results, output_dir=output_dir)

    print("\n FILES SAVED:")
    for file_type, filepath in saved_files.items():
        print(f"  {file_type}: {filepath}")

    # Return URLs list for direct use
    return results['urls']['internal']


def main():
    """Example usage for SRM AP - Admission, Hostel, Placement, Events"""

    # Your website
    START_URL = "https://www.srmist.edu.in/"

    # Target sections you want to crawl
    TARGET_SECTIONS = [
        'admission',
        'admissions',  # Sometimes plural
        'hostel',
        'hostels',
        'placement',
        'placements',
        'event',
        'events',
        'alumni',
        'alumnis',
        'examinations',
        'examination'
        # Add more variations if needed
        # 'campus-life',
        # 'facilities',
    ]

    # Discover URLs in these sections only
    discovered_urls = discover_target_sections(
        base_url=START_URL,
        sections=TARGET_SECTIONS,
        output_dir='target_sections_urls'
    )

    print(f"\n DISCOVERY COMPLETE!")
    print(f"   Found {len(discovered_urls)} URLs in target sections")
    print(f"   Results saved to: target_sections_urls/")
    print(f"\n Sample URLs found:")
    for url in discovered_urls[:10]:  # Show first 10
        print(f"   - {url}")

    if len(discovered_urls) > 10:
        print(f"   ... and {len(discovered_urls) - 10} more")

    # Save just the URL list for easy feeding to your scraper
    urls_file = 'target_urls_to_crawl.txt'
    with open(urls_file, 'w', encoding='utf-8') as f:
        for url in discovered_urls:
            f.write(f"{url}\n")

    print(f"\n URL list saved to: {urls_file}")
    print(f"   You can now feed this to your main scraper!")

    return discovered_urls


if __name__ == '__main__':
    main()