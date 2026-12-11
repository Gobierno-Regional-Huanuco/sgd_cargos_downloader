"""Immutable provenance for a listing, independent of response fields and tokens."""
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit


def parse_bool(value):
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return value == 1
    if isinstance(value, str) and value.strip().lower() in ("true", "false", "0", "1"):
        return value.strip().lower() in ("true", "1")
    raise ValueError("Valor booleano invalido; use true/false o 1/0.")


@dataclass(frozen=True)
class ListingContext:
    service_url: str
    identity: str
    period: int
    scope: str
    depe_id: int
    include_personal: bool
    include_related: bool

    def __post_init__(self):
        object.__setattr__(self, "include_personal", parse_bool(self.include_personal))
        object.__setattr__(self, "include_related", parse_bool(self.include_related))
        object.__setattr__(self, "depe_id", int(self.depe_id))
        object.__setattr__(self, "period", int(self.period))

    def payload(self):
        return dict(scope=self.scope, depe_id=self.depe_id, include_personal=self.include_personal)

    def metadata(self):
        url = urlsplit(self.service_url)
        origin = f"{url.scheme.lower()}://{url.netloc.lower()}{url.path.rstrip('/')}"
        return dict(period=str(self.period), scope=self.scope, depe_id=str(self.depe_id),
                    include_personal=str(int(self.include_personal)),
                    include_related=str(int(self.include_related)),
                    server_key=sha256(origin.encode()).hexdigest(),
                    identity_key=sha256(self.identity.strip().casefold().encode()).hexdigest())

    def url_agrees(self, url, master_id):
        """Check explicit provenance only; canonical downloads never use this URL."""
        if not url:
            return True
        try:
            params = parse_qs(urlsplit(str(url)).query, keep_blank_values=True)
            expected = self.payload() | {"master_id": master_id}
            for key, value in expected.items():
                for raw in params.get(key, []):
                    if key == "include_personal":
                        parsed = parse_bool(raw)
                    elif key == "depe_id":
                        parsed = int(raw)
                    elif key == "master_id":
                        parsed = int(raw) if raw not in ("", "null") else None
                    else:
                        parsed = raw
                    if parsed != value:
                        return False
            return True
        except (ValueError, TypeError):
            return False
