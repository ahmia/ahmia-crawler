# -*- coding: utf-8 -*-
""" Pipelines """
import hashlib
import logging
from elasticsearch import Elasticsearch
from elasticsearch.helpers import streaming_bulk
from scrapy.exceptions import DropItem, IgnoreRequest
from scrapy.utils.defer import deferred_from_coro, maybe_deferred_to_future
from twisted.internet.defer import DeferredLock
from twisted.internet.threads import deferToThread
from .items import DocumentItem

logger = logging.getLogger(__name__)

class CustomElasticSearchPipeline:
    """
    CustomElasticSearchPipeline is responsible for indexing items to Elasticsearch.
    """
    @classmethod
    def from_crawler(cls, crawler):
        return cls(crawler)
    def __init__(self, crawler):
        self.crawler = crawler
        settings = self.settings = crawler.settings
        self.items_buffer = []
        self.lock = DeferredLock()
        self.failed = False
        self.closing = False

        server = settings.get('ELASTICSEARCH_SERVER')
        tls_options = {}
        if server.lower().startswith('https://'):
            tls_options = {
                'verify_certs': settings.getbool('VERIFY_CERTS', True),
                'ssl_show_warn': settings.getbool('SSL_SHOW_WARN', True),
            }
            if tls_options['verify_certs']:
                tls_options['ca_certs'] = settings.get('ELASTICSEARCH_CA_CERTS')
        self.es = Elasticsearch(
            [server],
            basic_auth=(settings.get('ELASTICSEARCH_USERNAME'), settings.get('ELASTICSEARCH_PASSWORD')),
            max_retries=2,
            retry_on_timeout=True,
            request_timeout=60,
            **tls_options,
        )

        self.index_name = self.settings.get('ELASTICSEARCH_INDEX')

    async def open_spider(self):
        await maybe_deferred_to_future(deferToThread(self.es.info))
        logger.info("Elasticsearch available")

    async def process_item(self, item):
        """
        This is the function Scrapy calls for the each pipeline
        """
        await maybe_deferred_to_future(self.lock.acquire())
        try:
            if self.failed:
                self.crawler.stats.inc_value('elasticsearch/skipped_after_failure')
                raise DropItem("Elasticsearch indexing stopped")
            await self.index_item(item)
            return item  # To continue passing items through other pipelines
        finally:
            self.lock.release()
    async def index_item(self, item):
        """
        Items are indexed here.
        This method handles different types of items.
        """
        item_type = item.__class__.__name__
        if isinstance(item, DocumentItem):
            doc_id = hashlib.sha1(item['url'].encode('utf-8')).hexdigest()
            document = dict(item)
            document.pop('is_banned', None)  # Never overwrite moderation metadata
            action = {
                "_op_type": "update",
                "_index": self.index_name,
                "_id": doc_id,
                "doc": document,
                "doc_as_upsert": True,
                "retry_on_conflict": 3
            }
        else:
            logger.error(f"Unknown item type: {item_type}")
            return

        self.items_buffer.append(action)

        if len(self.items_buffer) >= self.settings.getint('ELASTICSEARCH_BUFFER_LENGTH', 100):
            await self.send_items()
    def bulk_write(self, actions):
        # Last version of a repeated URL wins within the same batch.
        pending = {action['_id']: action for action in actions}
        success = 0
        try:
            for ok, result in streaming_bulk(self.es, list(pending.values()),
                                             raise_on_error=False, raise_on_exception=False,
                                             max_retries=2, initial_backoff=1, max_backoff=4,
                                             retry_on_status=(429, 502, 503, 504)):
                details = result['update']
                if ok:
                    pending.pop(details['_id'], None)
                    success += 1
                else:
                    logger.error("Elasticsearch update failed: id=%s status=%s",
                                 details.get('_id'), details.get('status'))
        except Exception as exc:
            logger.error("Elasticsearch bulk indexing failed: %s", type(exc).__name__)
        return success, list(pending.values())
    async def send_items(self):
        """
        Send buffered items to Elasticsearch using the bulk API.
        """
        # Recheck buffered items against the most recent validated blacklist.
        allowed = []
        for action in self.items_buffer:
            domain = action['doc']['domain']
            main_domain = '.'.join(domain.split('.')[-2:])
            try:
                self.crawler.banned_domain_filter.check_domain(main_domain, domain)
            except IgnoreRequest:
                self.crawler.stats.inc_value('elasticsearch/skipped_by_blacklist')
            else:
                allowed.append(action)
        self.items_buffer = allowed
        if not allowed:
            return
        success, self.items_buffer = await maybe_deferred_to_future(
            deferToThread(self.bulk_write, allowed))
        self.crawler.stats.inc_value('elasticsearch/indexed', success)
        logger.info("Successfully indexed %d items.", success)
        if self.items_buffer:
            self.failed = True
            logger.error("%d documents still unindexed; stopping crawler", len(self.items_buffer))
            if not self.closing:
                deferred_from_coro(self.crawler.engine.close_spider_async(reason='elasticsearch_indexing_failed'))
            raise DropItem("Elasticsearch bulk indexing failed")
    async def close_spider(self):
        """
        Called when the spider is closed. Flushes remaining items to Elasticsearch.
        """
        self.closing = True
        try:
            if self.items_buffer and not self.failed:
                await self.send_items()
        finally:
            if self.items_buffer:
                self.crawler.stats.set_value('elasticsearch/unindexed', len(self.items_buffer))
                logger.error("Crawler closed with %d unindexed documents", len(self.items_buffer))
            await maybe_deferred_to_future(deferToThread(self.es.close))
