import json
import os
import re
from pathlib import Path

from itemadapter import ItemAdapter


class CleanTextPipeline:
    def process_item(self, item):
        adapter = ItemAdapter(item)
        raw = adapter.get("raw_content", "")
        adapter["raw_content"] = re.sub(r"\s+", " ", raw).strip()
        return item


DATASETS_DIR = Path(__file__).parent.parent / "datasets"


class JsonWriterPipeline:
    """
    Write each item as a JSON line to a per-spider output file.

    Each run rewrites the file from scratch so the JSONL stays lean (the
    ingestor upserts, so re-runs are safe), but never in place: items go to
    ``<name>.jsonl.tmp``, renamed over ``<name>.jsonl`` when the spider
    closes. The rename is atomic, so the ingestor reads either the previous
    complete output or the new one, never a half-written file. An advisory
    lock on the temporary file makes a second crawl of the same spider fail
    at startup instead of truncating the output of the first.

    A spider killed before closing leaves the temporary file behind;
    corpus.tasks publishes its complete lines (_salvage_partial_output).

    Within-run URL deduplication is applied to avoid processing the same
    article twice when multiple entry points lead to the same URL.
    """

    @classmethod
    def from_crawler(cls, crawler):
        instance = cls()
        instance.spider_name = crawler.spider.name if crawler.spider else "output"
        return instance

    def open_spider(self, *_args, **_kwargs):
        DATASETS_DIR.mkdir(exist_ok=True)
        self.path = DATASETS_DIR / f"{self.spider_name}.jsonl"
        self.tmp_path = DATASETS_DIR / f"{self.spider_name}.jsonl.tmp"
        # Append mode: opening must not truncate a file another crawl is
        # writing. It is emptied only once the lock is ours (a leftover from
        # a killed crawl holds no lock).
        self.file = open(self.tmp_path, "a", encoding="utf-8")
        try:
            self._lock(self.file)
        except OSError:
            self.file.close()
            self.file = None
            raise RuntimeError(
                f"{self.tmp_path.name} is being written by another crawl of {self.spider_name}"
            ) from None
        self.file.truncate(0)
        self._seen_urls: set[str] = set()

    @staticmethod
    def _lock(file) -> None:
        try:
            import fcntl
        except ImportError:  # Windows: no advisory locks
            return
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def close_spider(self, *_args, **_kwargs):
        if getattr(self, "file", None) is None:
            return
        self.file.flush()
        os.fsync(self.file.fileno())
        if os.name == "nt":  # an open file cannot be renamed on Windows
            self.file.close()
            os.replace(self.tmp_path, self.path)
        else:  # rename first: closing releases the lock
            os.replace(self.tmp_path, self.path)
            self.file.close()
        self.file = None

    def process_item(self, item):
        url = dict(item).get("url", "")
        if url and url in self._seen_urls:
            return item  # silently skip duplicates within this run
        if url:
            self._seen_urls.add(url)
        self.file.write(json.dumps(dict(item), ensure_ascii=False) + "\n")
        return item
