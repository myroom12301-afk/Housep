"""Share fetched data, never tracker membership or delivery state.

The scheduler owns one CycleCache per sequential scan. Publication bounds are
also stored in SQLite; relative labels are never reparsed against a later clock.
"""

from copy import deepcopy
from dataclasses import dataclass, field, replace
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .models import Listing
from .parser import HouseParser, search_url
from .storage import HouseStore


@dataclass
class CycleCache:
    searches: dict[tuple[str, int], list[Listing]] = field(default_factory=dict)
    search_errors: dict[tuple[str, int], Exception] = field(default_factory=dict)
    details: dict[str, Listing] = field(default_factory=dict)
    search_hits: int = 0
    detail_hits: int = 0
    detail_loads: int = 0


class CachedHouseParser:
    def __init__(self, parser: HouseParser, store: HouseStore, cycle: CycleCache):
        self.parser = parser
        self.store = store
        self.cycle = cycle

    async def fetch_listings(self, url: str) -> list[Listing]:
        # Sorting keys shares equivalent filter URLs. Stable sorting preserves
        # the order of repeated values, which may affect the site's filtering.
        parts = urlsplit(search_url(url))
        params = sorted(parse_qsl(parts.query, keep_blank_values=True), key=lambda pair: pair[0])
        key = (urlunsplit(parts._replace(query=urlencode(params))), self.parser.pages)
        if key in self.cycle.search_errors:
            raise self.cycle.search_errors[key]
        if key not in self.cycle.searches:
            try:
                items = await self.parser.fetch_listings(url)
            except Exception as error:
                # No partial data is shared or committed. Avoid repeating the
                # same failed search for every subscriber until the next cycle.
                self.cycle.search_errors[key] = error
                raise
            self.cycle.searches[key] = deepcopy(items)
        else:
            self.cycle.search_hits += 1
        # Monitor enriches listings in place. Each tracker needs its own copy.
        return deepcopy(self.cycle.searches[key])

    async def enrich(self, listings: list[Listing]) -> list[Listing]:
        if not listings:
            return []
        publications = await self.store.publications([item.id for item in listings])
        missing = {
            item.id: item for item in listings
            if item.id not in publications and item.id not in self.cycle.details
        }
        if missing:
            self.cycle.detail_loads += len(missing)
            for item in await self.parser.enrich(list(missing.values())):
                self.cycle.details[item.id] = deepcopy(item)
        result = []
        for item in listings:
            if item.id not in missing:
                self.cycle.detail_hits += 1
            if item.id in publications:
                # Keep price, VIP, title and other mutable fields from today's
                # search. Only the original publication date is persistent.
                item = replace(item, **publications[item.id])
            elif item.id in self.cycle.details:
                detail = self.cycle.details[item.id]
                item = replace(
                    item, published_text=detail.published_text,
                    published_earliest=detail.published_earliest,
                    published_latest=detail.published_latest,
                    raised_text=detail.raised_text,
                    description=detail.description or item.description,
                    attributes=deepcopy(detail.attributes) | item.attributes,
                )
            result.append(item)
        return result
