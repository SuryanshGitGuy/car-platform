"""Shared test helpers: real saved pages, the two most-used URLs, and a fake network."""
from pathlib import Path

from app.bncap.ingest import FetchError

FIXTURES = Path(__file__).parent / "fixtures" / "bncap"
DZ = "https://www.bncap.in/vehicle/maruti-dzire-gasoline/"
NX = "https://www.bncap.in/vehicle/tata-nexon/"


class FakeFetcher:
    """Serves saved pages by URL; anything else is a 404."""

    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url):
        self.calls.append(url)
        if url not in self.pages:
            raise FetchError(f"HTTP 404 for {url}")
        return self.pages[url]


def pages_of(fetcher, urls):
    return [(u, (lambda u=u: fetcher.get(u))) for u in urls]
