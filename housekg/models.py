from dataclasses import asdict, dataclass, field


MAX_AGE_SECONDS = 48 * 60 * 60
PAGES_TO_CHECK = 8


@dataclass
class Listing:
    # Keep the complete opaque identifier from /details/<id>, never truncate it.
    id: str
    url: str
    title: str
    price: int | float | None = None
    currency: str | None = None
    price_text: str = ""
    price_addition: str = ""
    is_negotiable: bool = False
    city: str | None = None
    address: str = ""
    image_url: str | None = None
    is_vip: bool = False
    description: str = ""
    seller: str = ""
    listing_time_text: str = ""
    published_text: str = ""
    raised_text: str = ""
    # Bounds in UTC Unix seconds: exact datePosted has equal bounds; legacy
    # rounded relative ages retain their original uncertainty.
    published_earliest: float | None = None
    published_latest: float | None = None
    fetched_at: float = 0
    attributes: dict[str, str] = field(default_factory=dict)

    @property
    def full_url(self) -> str:
        return self.url

    @property
    def created_time(self) -> float | None:
        """Conservative compatibility value for Lalaper's notification model."""
        return self.published_earliest

    def is_fresh(self, now: float, *, published_after: float | None = None) -> bool:
        if self.published_earliest is None or self.published_latest is None:
            return False
        return (
            self.published_earliest <= self.published_latest <= now
            and now - self.published_earliest <= MAX_AGE_SECONDS
            # The whole publication interval must be strictly after creation.
            # Rounded ages spanning the cutoff cannot prove eligibility.
            and (published_after is None or self.published_earliest > published_after)
        )

    def to_dict(self) -> dict:
        return asdict(self)
