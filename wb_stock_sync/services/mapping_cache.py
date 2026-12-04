import sqlite3
import time
from typing import TYPE_CHECKING

import httpx

from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.utils.logging import get_logger

if TYPE_CHECKING:
    from wb_stock_sync.services.wb_client import WBClient

logger = get_logger(__name__)


class MappingCache:
    """In-memory + SQLite cache for barcode -> chrtId mapping."""

    def __init__(self, storage: SQLiteStorage, scope: str | None = None):
        self.storage = storage
        self._scope = scope
        snapshot = storage.get_mapping_snapshot()
        matches = snapshot is not None and snapshot["scope"] == scope
        self._cache = (
            storage.get_all_mappings() if matches or (scope is None and not snapshot) else {}
        )
        self._catalog = storage.get_catalog() if matches else {}
        self.catalog_loaded = bool(matches and snapshot["catalog_loaded"])
        self._last_refresh = snapshot["refreshed_at"] if matches else 0

    def get_chrt_ids(self, barcode: str) -> list[int]:
        """Get chrtIds for a barcode from cache."""
        return list(self._cache.get(barcode, []))

    def get_all(self) -> dict[str, list[int]]:
        """Get full cache copy."""
        return {barcode: list(ids) for barcode, ids in self._cache.items()}

    def get_catalog(self) -> dict[int, tuple[str, tuple[str, ...]]]:
        return dict(self._catalog)

    def is_stale(self, refresh_hours: int) -> bool:
        """Check if cache needs refresh."""
        age = time.time() - self._last_refresh
        return not self._cache or not 0 <= age < refresh_hours * 3600

    async def refresh_from_wb(self, wb_client: "WBClient") -> bool:
        """Fetch full catalog from WB Content API and rebuild cache.
        Returns True on success, False on failure (keeps old cache)."""
        logger.info("Refreshing mapping cache from WB Content API")
        new_cache: dict[str, list[int]] = {}
        variants: dict[int, dict[str, set[str]]] = {}

        try:
            async for cards_batch in wb_client.fetch_all_cards():
                for card in cards_batch:
                    vendor = card.get("vendorCode")
                    article = vendor.strip() if isinstance(vendor, str) else ""
                    for size in card.get("sizes", []):
                        chrt_id = size.get("chrtID")
                        if not chrt_id:
                            continue
                        skus = variants.setdefault(chrt_id, {}).setdefault(article, set())
                        for sku in size.get("skus", []):
                            barcode = str(sku).strip()
                            if barcode and chrt_id not in new_cache.setdefault(barcode, []):
                                new_cache[barcode].append(chrt_id)
                            if barcode:
                                skus.add(barcode)

            if not new_cache:
                logger.warning("Пустой каталог; предыдущий кэш сохранён")
                return False

            refreshed_at = time.time()
            # Keep all variant SKUs as evidence for ambiguous GTINs. An unresolved
            # article cannot be used to mark an order, but its SKU still claims that GTIN.
            catalog = {
                item: (
                    next(iter(articles)) if len(articles) == 1 else "",
                    tuple(sorted(set().union(*articles.values()))),
                )
                for item, articles in variants.items()
            }
            self.storage.replace_mapping(new_cache, refreshed_at, self._scope, catalog=catalog)
            self._cache = new_cache
            self._catalog = catalog
            self.catalog_loaded = True
            self._last_refresh = refreshed_at
            logger.info("Mapping cache refreshed: %d barcodes", len(new_cache))
            return True

        except httpx.HTTPError as e:
            logger.error("Failed to refresh mapping cache (HTTP error): %s", e)
            return False
        except (OSError, ValueError, sqlite3.Error) as e:
            logger.error("Failed to refresh mapping cache (I/O or value error): %s", e)
            return False

    def invalidate_chrt_id(self, chrt_id: int) -> None:
        """Remove specific chrt_id from cache (on 404).
        Removes from ALL barcodes that map to this chrt_id."""
        # Commit before modifying in-memory state.
        with self.storage.transaction() as conn:
            conn.execute("DELETE FROM mapping_cache WHERE chrt_id = ?", (chrt_id,))
            conn.execute("DELETE FROM catalog_variants WHERE chrt_id = ?", (chrt_id,))
        self._catalog.pop(chrt_id, None)
        for barcode, chrt_ids in list(self._cache.items()):
            if chrt_id in chrt_ids:
                chrt_ids.remove(chrt_id)
                if not chrt_ids:
                    del self._cache[barcode]
