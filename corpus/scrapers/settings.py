BOT_NAME = "togolm"
SPIDER_MODULES = ["scrapers.spiders"]

# Respectful scraping defaults
ROBOTSTXT_OBEY = True
CONCURRENT_REQUESTS = 4
DOWNLOAD_DELAY = 1.5
RANDOMIZE_DOWNLOAD_DELAY = True
CONCURRENT_REQUESTS_PER_DOMAIN = 2

# Scrapy's default is 180 s per request, times the retries below: one site
# that stops answering held a crawl for minutes per URL. Spiders that download
# large PDFs raise it in their custom_settings.
DOWNLOAD_TIMEOUT = 30

# Retry on failures
RETRY_TIMES = 3
RETRY_HTTP_CODES = [500, 502, 503, 504, 408, 429]

USER_AGENT = "TogoLM-Bot/0.1 (+https://github.com/togolm/togolm)"

ITEM_PIPELINES = {
    "scrapers.pipelines.CleanTextPipeline": 100,
    "scrapers.pipelines.JsonWriterPipeline": 200,
}

# Output format
FEEDS = {}  # Configured per-run via -o flag

REQUEST_FINGERPRINTER_IMPLEMENTATION = "2.7"
TWISTED_REACTOR = "twisted.internet.asyncioreactor.AsyncioSelectorReactor"
FEED_EXPORT_ENCODING = "utf-8"

LOG_LEVEL = "INFO"

# The telnet console is never used, and two crawls starting close together
# fought over its port ("Address already in use") and crashed the spider.
TELNETCONSOLE_ENABLED = False

# Close the spider gracefully (publishing its JSONL output) a few minutes
# before corpus.tasks.SPIDER_TIMEOUT_S kills the subprocess outright. This is
# the budget of the heavy weekly spiders and of manual full crawls; the daily
# news spiders run incrementally with a much shorter one, passed on the
# command line by corpus.tasks (NEWS_CLOSESPIDER_TIMEOUT_S).
CLOSESPIDER_TIMEOUT = 2700

# Incremental crawl for news spiders (enabled per run with -s SKIP_KNOWN_URLS=1
# by corpus.tasks): don't re-download already-ingested articles, and stop
# following listing pagination at the first page with nothing new (see
# BaseTogoSpider.should_paginate).
DOWNLOADER_MIDDLEWARES = {
    "scrapers.middlewares.SkipKnownUrlsMiddleware": 50,
}
SKIP_KNOWN_URLS = False
