import numpy as np
from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from vsearch_common.models import Facet, Tag, TagStatus
from vsearch_common.tags import TagRegistry, best_match, normalize_tag

DIM = 4


class FakeColl:
    def __init__(self):
        self.docs: list[dict] = []

    def find(self, q):
        return list(self.docs)

    def find_one(self, q, proj=None):
        return next(
            (d for d in self.docs if all(d.get(k) == v for k, v in q.items())), None
        )

    def insert_one(self, doc):
        if self.find_one({"facet": doc["facet"], "name": doc["name"]}):
            raise DuplicateKeyError("dup")
        self.docs.append(doc)

    def update_one(self, q, u):
        d = self.find_one(q)
        for k, v in u["$addToSet"].items():
            if v not in d[k]:
                d[k].append(v)


class FakeDB(dict):
    def __missing__(self, key):
        self[key] = FakeColl()
        return self[key]


def unit(*xs):
    v = np.asarray(xs, dtype=np.float32)
    return v / np.linalg.norm(v)


# hand-made vectors: "scrub" is close to "scrubbing"; "cleaning" is not close enough
VECS = {
    "action: scrubbing": unit(1, 0, 0, 0),
    "action: scrub": unit(1, 0.2, 0, 0),  # cos ~0.98
    "action: cleaning": unit(1, 1, 0, 0),  # cos ~0.71
    "action: folding": unit(0, 0, 1, 0),
}


def fake_embed(texts):
    return np.stack([VECS[t] for t in texts])


def make_registry(monkeypatch):
    monkeypatch.setenv("DEV_RW_URL", "mongodb://x")
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setenv("GCP_PROJECT", "p")
    monkeypatch.setenv("EMBED_DIM", str(DIM))
    from vsearch_common.config import get_settings

    get_settings.cache_clear()
    db = FakeDB()
    seed = Tag(
        facet=Facet.action,
        name="scrubbing",
        embedding=VECS["action: scrubbing"].tolist(),
        status=TagStatus.seed,
    )
    db["tags"].docs.append(seed.model_dump(by_alias=True))
    return db, TagRegistry(db, fake_embed, threshold=0.92), seed.id


def test_normalize_tag():
    assert normalize_tag("  Living_Room ") == "living room"
    assert normalize_tag("Pick-Up!") == "pick up"


def test_best_match_empty():
    assert best_match(unit(1, 0, 0, 0), np.zeros((0, DIM), dtype=np.float32)) is None


def test_resolve_exact_alias_and_discovered(monkeypatch):
    db, reg, seed_id = make_registry(monkeypatch)

    # exact (after normalisation)
    assert [t.id for t in reg.resolve(Facet.action, ["Scrubbing"])] == [seed_id]

    # near-duplicate becomes an alias of the seed tag, persisted
    assert [t.id for t in reg.resolve(Facet.action, ["scrub"])] == [seed_id]
    assert "scrub" in db["tags"].find_one({"_id": seed_id})["aliases"]
    # ...and is now matched without embedding again
    assert reg.lookup(Facet.action, "SCRUB").id == seed_id

    # not similar enough -> new discovered tag
    (cleaning,) = reg.resolve(Facet.action, ["cleaning"])
    assert cleaning.id != seed_id and cleaning.status == TagStatus.discovered
    assert db["tags"].find_one({"name": "cleaning"}) is not None


def test_resolve_dedupes_raw_tags_to_one_canonical(monkeypatch):
    _, reg, seed_id = make_registry(monkeypatch)
    out = reg.resolve(Facet.action, ["scrubbing", "scrub", "", "Scrubbing"])
    assert [t.id for t in out] == [seed_id]


def test_nearest_is_read_only(monkeypatch):
    db, reg, seed_id = make_registry(monkeypatch)
    hits = reg.nearest(Facet.action, "cleaning", min_sim=0.6)
    assert [t.id for t, _ in hits] == [seed_id]
    assert len(db["tags"].docs) == 1
    assert isinstance(seed_id, ObjectId)
