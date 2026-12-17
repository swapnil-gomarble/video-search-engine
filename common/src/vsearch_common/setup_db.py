"""Create indexes (regular + Atlas vector/text) and seed the starter tag list.

Idempotent: safe to run repeatedly.  Usage: uv run python -m vsearch_common.setup_db
"""

import time

from pymongo.database import Database
from pymongo.operations import SearchIndexModel

from .config import get_settings
from .db import (
    REGULAR_INDEXES,
    SEGMENTS,
    TAGS,
    TEXT_INDEX,
    TEXT_INDEX_DEFINITION,
    VECTOR_INDEX,
    get_db,
    vector_index_definition,
)
from .gemini import embed_tags
from .models import Facet, Tag, TagStatus
from .tags import normalize_tag, tag_embed_text

SEED_TAGS: dict[Facet, list[str]] = {
    Facet.environment: [
        "kitchen",
        "bedroom",
        "bathroom",
        "living room",
        "dining room",
        "laundry room",
        "garage",
        "workshop",
        "office",
        "garden",
        "outdoor",
        "store",
    ],
    Facet.action: [
        "folding",
        "scrubbing",
        "washing",
        "rinsing",
        "wiping",
        "sweeping",
        "cutting",
        "cooking",
        "stirring",
        "pouring",
        "ironing",
        "sorting",
        "organizing",
        "carrying",
        "opening",
        "closing",
        "picking up",
        "placing",
    ],
    Facet.object: [
        "clothes",
        "towel",
        "bedsheet",
        "pillow",
        "bed",
        "grill grate",
        "sink",
        "dishes",
        "brush",
        "sponge",
        "tongs",
        "knife",
        "cutting board",
        "pan",
        "pot",
        "broom",
        "table",
        "bottle",
        "faucet",
    ],
}


def ensure_regular_indexes(db: Database) -> None:
    for coll, models in REGULAR_INDEXES.items():
        db[coll].create_indexes(models)


def ensure_search_indexes(db: Database) -> None:
    if SEGMENTS not in db.list_collection_names():
        db.create_collection(SEGMENTS)  # search indexes need the collection to exist
    coll = db[SEGMENTS]
    wanted = {
        VECTOR_INDEX: SearchIndexModel(
            definition=vector_index_definition(get_settings().embed_dim),
            name=VECTOR_INDEX,
            type="vectorSearch",
        ),
        TEXT_INDEX: SearchIndexModel(definition=TEXT_INDEX_DEFINITION, name=TEXT_INDEX),
    }
    existing = {ix["name"]: ix for ix in coll.list_search_indexes()}
    for name, model in wanted.items():
        if name in existing:
            coll.update_search_index(name, model.document["definition"])
            print(f"updated search index {name}")
        else:
            coll.create_search_index(model)
            print(f"created search index {name}")


def wait_for_search_indexes(db: Database, timeout_sec: int = 300) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        states = {ix["name"]: ix.get("status") for ix in db[SEGMENTS].list_search_indexes()}
        print("search index status:", states)
        if states and all(s == "READY" for s in states.values()):
            return
        time.sleep(10)
    raise TimeoutError(f"search indexes not READY after {timeout_sec}s: {states}")


def seed_tags(db: Database) -> int:
    new: list[tuple[Facet, str]] = []
    for facet, names in SEED_TAGS.items():
        for raw in names:
            name = normalize_tag(raw)
            if not db[TAGS].find_one({"facet": facet, "name": name}, {"_id": 1}):
                new.append((facet, name))
    if not new:
        return 0
    vecs = embed_tags([tag_embed_text(f, n) for f, n in new])
    docs = [
        Tag(facet=f, name=n, embedding=v.tolist(), status=TagStatus.seed).model_dump(by_alias=True)
        for (f, n), v in zip(new, vecs, strict=True)
    ]
    db[TAGS].insert_many(docs)
    return len(docs)


def main() -> None:
    db = get_db()
    print(f"database: {db.name}")
    ensure_regular_indexes(db)
    print("regular indexes ok")
    print(f"seeded {seed_tags(db)} new tags")
    ensure_search_indexes(db)
    wait_for_search_indexes(db)


if __name__ == "__main__":
    main()
