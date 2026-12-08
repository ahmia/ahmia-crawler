# -*- coding: utf-8 -*-
"""Proxy middleware and other middlewares to support special handling."""
import hashlib
import logging
import re
import time
from urllib.parse import urlparse

from scrapy import signals
from scrapy.exceptions import IgnoreRequest
from scrapy.utils.defer import deferred_from_coro
from twisted.internet.task import LoopingCall
from twisted.internet.threads import deferToThread
from .settings import fetch_banned_domains
# Get a logger instance for this module
logger = logging.getLogger(__name__)

def extract_domains(request):
    """Extract the main domain, xyz.onion, from the URL address"""
    try:
        domain = (urlparse(request.url).hostname or '').lower() # abc.xyz.onion
    except ValueError as exc:
        raise IgnoreRequest("Invalid URL") from exc
    if not domain:
        raise IgnoreRequest("Missing hostname")
    main_domain = '.'.join(domain.split('.')[-2:]) # xyz.onion
    return main_domain, domain # Return xyz.onion, abc.xyz.onion

class ProxyMiddleware:
    """Middleware for .onion addresses."""
    @classmethod
    def from_crawler(cls, crawler):
        mw = cls()
        mw.crawler = crawler
        mw.settings = crawler.settings
        return mw
    def process_request(self, request):
        """Process incoming request."""
        main_domain, _ = extract_domains(request)
        if not main_domain.endswith('.onion') or len(main_domain) != 62:
            logger.debug(f'Ignoring request {main_domain}, not v3 onion domain.')
            raise IgnoreRequest("Not a valid onion v3 address")
        proxies = self.settings.get('HTTP_PROXY_TOR_PROXIES', [])
        if not proxies:
            raise IgnoreRequest("No Tor proxies configured")
        # Always select the same proxy for the same onion domain
        # This will keep only one underlining Tor circuit to the onion service
        # Onion addresses form an uniform distribution
        # Deterministic, side-effect-free selection
        h = hashlib.blake2b(main_domain.encode('utf-8'), digest_size=8).digest()
        index = int.from_bytes(h, 'big') % len(proxies)
        # Always select the same proxy for the same onion address
        request.meta['proxy'] = proxies[index]
class FilterBannedDomains:
    """Middleware to filter requests to banned domains."""

    @classmethod
    def from_crawler(cls, crawler):
        mw = cls()
        mw.crawler = crawler
        mw.banned_domains = frozenset(crawler.settings.get('BANNED_DOMAINS', ()))
        mw.loaded_at = crawler.settings.getfloat('BANNED_DOMAINS_LOADED_AT', 0)
        mw.max_age = crawler.settings.getint('BANNED_DOMAINS_MAX_AGE', 3600)
        mw.refresh_interval = crawler.settings.getint('BANNED_DOMAINS_REFRESH_SECONDS', 600)
        mw.refresh_loop = LoopingCall(mw.refresh)
        mw.expired = False
        crawler.banned_domain_filter = mw
        crawler.signals.connect(mw.start_refresh, signal=signals.spider_opened)
        crawler.signals.connect(mw.stop_refresh, signal=signals.spider_closed)
        return mw
    def start_refresh(self):
        self.refresh_loop.start(self.refresh_interval, now=False)
    def stop_refresh(self):
        if self.refresh_loop.running:
            self.refresh_loop.stop()
    def refresh(self):
        def updated(snapshot):
            self.banned_domains, self.loaded_at = snapshot
            logger.info("Refreshed %d banned-domain hashes", len(self.banned_domains))
        def failed(failure):
            logger.warning("Blacklist refresh failed: %s", failure.type.__name__)
        return deferToThread(fetch_banned_domains).addCallbacks(updated, failed)
    def check_domain(self, main_domain, domain):
        if not self.banned_domains or not 0 <= time.time() - self.loaded_at < self.max_age:
            if not self.expired:
                self.expired = True
                logger.error("Blacklist expired or unavailable; stopping crawler")
                deferred_from_coro(self.crawler.engine.close_spider_async(reason='blacklist_expired'))
            raise IgnoreRequest("Blacklist unavailable")
        hash_main_domain = hashlib.md5(main_domain.encode('utf-8')).hexdigest()
        hash_domain = hashlib.md5(domain.encode('utf-8')).hexdigest()
        if hash_domain in self.banned_domains or hash_main_domain in self.banned_domains:
            raise IgnoreRequest("Domain is banned")
    def process_request(self, request):
        self.check_domain(*extract_domains(request))
    def process_response(self, request, response):
        self.check_domain(*extract_domains(response))
        return response
class SubDomainLimit:
    """Ignore weird sub domain loops."""
    def process_request(self, request):
        _, domain = extract_domains(request)
        if domain.count('.') > 3: # abc.abc.someonion.onion -> 3
            logger.debug(f"Ignoring request {request.url}, too many sub domains.")
            raise IgnoreRequest("Too many sub domains")
class FilterResponses:
    """Limit the HTTP response types that Scrapy downloads."""
    def process_response(self, request, response):
        type_whitelist = (r'text', )
        content_type_header = response.headers.get('content-type', b'').decode('utf-8')
        if not self.is_valid_response(type_whitelist, content_type_header):
            logger.debug(f"Ignoring response from {response.url}, content-type not in whitelist")
            raise IgnoreRequest("Content-type not in whitelist")
        return response
    @staticmethod
    def is_valid_response(type_whitelist, content_type_header):
        """ Check if some whitelist type in content_type_header """
        for type_regex in type_whitelist:
            if re.search(type_regex, content_type_header):
                return True
        return False
class DomainLimitMiddleware:
    """A request counter for each domain and a limit the number of requests"""
    def __init__(self, max_requests):
        self.max_requests = max_requests
        self.domains_count = {}

    @classmethod
    def from_crawler(cls, crawler):
        """ This method is used by Scrapy to create your middleware instance """
        return cls(max_requests=crawler.settings.getint('DOMAIN_MAX_REQUESTS', 0))
    def process_request(self, request):
        """ Limit per domain or, otherwise, let Scrapy process the request """
        if self.max_requests > 0:
            main_domain, _ = extract_domains(request)
            # Increment the request count for the domain
            self.domains_count[main_domain] = self.domains_count.get(main_domain, 0) + 1
            # Block the request if the domain has reached its limit
            if self.domains_count[main_domain] > self.max_requests:
                raise IgnoreRequest(f"Reached max requests for {main_domain}")
