"""Batched lookup of reference-gallery crops used as fallback entity thumbnails."""
from typing import Iterable, Optional
from urllib.parse import quote

from sqlalchemy.orm import Session


def gallery_thumbnail_urls(db: Session, entities: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Return the newest available gallery crop URL per (entity id, entity type).

    Uses a single query for all requested entities and does not load embeddings.
    Crops matching the entity type (face for people, vehicle for vehicles) are
    preferred.
    """
    from app.models.entity_gallery_item import EntityGalleryItem

    types = dict(entities)
    if not types:
        return {}

    rows = (
        db.query(EntityGalleryItem.entity_id, EntityGalleryItem.id, EntityGalleryItem.kind)
        .filter(
            EntityGalleryItem.entity_id.in_(list(types)),
            EntityGalleryItem.crop_path.isnot(None),
            EntityGalleryItem.crop_path != "",
        )
        .order_by(EntityGalleryItem.created_at.desc(), EntityGalleryItem.id.desc())
        .all()
    )

    chosen: dict[str, str] = {}
    preferred: set[str] = set()
    for entity_id, item_id, kind in rows:
        if entity_id in preferred:
            continue
        expected: Optional[str] = {"person": "face", "vehicle": "vehicle"}.get(types[entity_id])
        if entity_id not in chosen or kind == expected:
            chosen[entity_id] = item_id
        if kind == expected or expected is None:
            preferred.add(entity_id)

    return {
        entity_id: (
            f"/api/v1/context/entities/{quote(entity_id, safe='')}"
            f"/gallery/{quote(item_id, safe='')}/crop"
        )
        for entity_id, item_id in chosen.items()
    }
