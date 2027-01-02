"""
Service tiles: the home page's "Our services" list, shared by the website and
the customer app. A tile opens the public salons of its business types.
"""
import logging
from collections import Counter
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, status

from app.core.database import db_exec
from app.services.salon_service import SalonService

logger = logging.getLogger(__name__)


class ServiceTileService:
    def __init__(self, db_client):
        self.db = db_client

    async def list_tiles(self, include_hidden: bool = False) -> List[Dict[str, Any]]:
        """
        Tiles in admin order with their public salon count. Visitors only get
        active tiles that have a salon, so a tile never opens an empty list and
        appears by itself when the first matching salon goes live.
        """
        rows = await db_exec(self.db.table("service_tiles").select("*").order("sort_order").order("name"))
        per_type = Counter(await SalonService(self.db).public_business_types())
        tiles = [
            {**t, "salon_count": sum(per_type[b] for b in t["business_types"])}
            for t in rows.data or []
        ]
        if include_hidden:
            return tiles
        return [t for t in tiles if t["is_active"] and t["salon_count"]]

    async def get_tile(self, tile_id: str) -> Dict[str, Any]:
        for tile in await self.list_tiles(include_hidden=True):
            if tile["id"] == tile_id:
                return tile
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service tile not found")

    async def create_tile(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """New tiles go to the end of the admin order."""
        await self._check_name_free(data["name"])
        last = await db_exec(
            self.db.table("service_tiles").select("sort_order").order("sort_order", desc=True).limit(1)
        )
        sort_order = last.data[0]["sort_order"] + 1 if last.data else 0
        created = await db_exec(self.db.table("service_tiles").insert({**data, "sort_order": sort_order}))
        logger.info(f"Service tile created: {data['name']}")
        return await self.get_tile(created.data[0]["id"])

    async def update_tile(self, tile_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        """Only the fields given change; `image_url: None` removes the photo."""
        current = await self.get_tile(tile_id)
        payload = {k: v for k, v in updates.items() if v is not None or k == "image_url"}
        if not payload:
            return current
        if "name" in payload:
            await self._check_name_free(payload["name"], tile_id)
        await db_exec(self.db.table("service_tiles").update(payload).eq("id", tile_id))
        logger.info(f"Service tile updated: {tile_id} (fields: {list(payload)})")
        return await self.get_tile(tile_id)

    async def reorder(self, orders: List[Dict[str, Any]]) -> None:
        """Bulk sort_order update. Unknown ids are skipped."""
        for item in orders:
            await db_exec(
                self.db.table("service_tiles").update({"sort_order": item["sort_order"]}).eq("id", item["id"])
            )

    async def delete_tile(self, tile_id: str) -> None:
        await self.get_tile(tile_id)
        await db_exec(self.db.table("service_tiles").delete().eq("id", tile_id))
        logger.info(f"Service tile deleted: {tile_id}")

    async def _check_name_free(self, name: str, tile_id: Optional[str] = None) -> None:
        found = await db_exec(self.db.table("service_tiles").select("id").eq("name", name))
        if any(row["id"] != tile_id for row in found.data or []):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A tile with this name already exists")
