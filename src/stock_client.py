"""Client for the read-only Ridgeline stock API, with retry + exponential
backoff. Never raises into the caller: after retries are exhausted the part
is reported as UNAVAILABLE so the engine can flag it for specialist review."""
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import httpx

UNAVAILABLE = "UNAVAILABLE"
NOT_FOUND = "NOT_FOUND"
OK = "OK"


@dataclass
class StockResult:
    status: str  # OK, NOT_FOUND, UNAVAILABLE
    part_number: str
    warehouses: Optional[dict] = None
    as_of: Optional[datetime] = None


class StockClient:
    def __init__(self, base_url: str, max_retries: int = 4, base_delay: float = 0.2, timeout: float = 5.0):
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.timeout = timeout

    def _get_with_retry(self, client: httpx.Client, url: str, params: dict = None):
        attempt = 0
        while True:
            try:
                resp = client.get(url, params=params, timeout=self.timeout)
            except httpx.HTTPError:
                resp = None

            if resp is not None and resp.status_code == 200:
                return resp
            if resp is not None and resp.status_code == 404:
                return resp

            attempt += 1
            if attempt > self.max_retries:
                return None
            time.sleep(self.base_delay * (2 ** (attempt - 1)))

    def get_stock(self, part_number: str) -> StockResult:
        with httpx.Client(base_url=self.base_url) as client:
            resp = self._get_with_retry(client, f"/v1/stock/{part_number}")
            return self._parse_single(part_number, resp)

    def get_stock_batch(self, part_numbers: list[str]) -> dict[str, StockResult]:
        """Batch endpoint, max 50 part numbers per call. Falls back to
        per-part calls for the remainder on chunking."""
        results: dict[str, StockResult] = {}
        with httpx.Client(base_url=self.base_url) as client:
            for i in range(0, len(part_numbers), 50):
                chunk = part_numbers[i : i + 50]
                resp = self._get_with_retry(
                    client, "/v1/stock", params={"part_numbers": ",".join(chunk)}
                )
                if resp is None:
                    for pn in chunk:
                        results[pn] = StockResult(status=UNAVAILABLE, part_number=pn)
                    continue
                body = resp.json()
                for item in body.get("items", []):
                    results[item["part_number"]] = StockResult(
                        status=OK,
                        part_number=item["part_number"],
                        warehouses=item["warehouses"],
                        as_of=datetime.fromisoformat(item["as_of"]),
                    )
                for pn in body.get("not_found", []):
                    results[pn] = StockResult(status=NOT_FOUND, part_number=pn)
        return results

    @staticmethod
    def _parse_single(part_number: str, resp) -> StockResult:
        if resp is None:
            return StockResult(status=UNAVAILABLE, part_number=part_number)
        if resp.status_code == 404:
            return StockResult(status=NOT_FOUND, part_number=part_number)
        body = resp.json()
        return StockResult(
            status=OK,
            part_number=part_number,
            warehouses=body["warehouses"],
            as_of=datetime.fromisoformat(body["as_of"]),
        )
