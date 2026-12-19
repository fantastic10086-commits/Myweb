"""Short-lived process-local PDF bytes, never a substitute for request authorization."""
from collections import OrderedDict
from threading import Lock
from time import monotonic


class PdfCache:
    def __init__(self, max_bytes=32 * 1024 * 1024, lifetime=300):
        self.max_bytes = max_bytes
        self.lifetime = lifetime
        self.entries = OrderedDict()
        self.size = 0
        self.lock = Lock()

    def get(self, key):
        with self.lock:
            now = monotonic()
            while self.entries and next(iter(self.entries.values()))[0] <= now:
                _, (_, data) = self.entries.popitem(last=False)
                self.size -= len(data)
            entry = self.entries.get(key)
            return entry[1] if entry else None

    def put(self, key, data):
        if not data.startswith(b'%PDF-') or len(data) > self.max_bytes:
            return
        with self.lock:
            old = self.entries.pop(key, None)
            if old:
                self.size -= len(old[1])
            while self.size + len(data) > self.max_bytes:
                _, (_, removed) = self.entries.popitem(last=False)
                self.size -= len(removed)
            self.entries[key] = (monotonic() + self.lifetime, data)
            self.size += len(data)


pdf_cache = PdfCache()
