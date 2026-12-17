"""Unit tests for the core search logic only (the rest is covered by integration tests)."""

from bson import ObjectId
from vsearch_api.search import (
    MatchedSeg,
    build_segment_filter,
    compute_metrics,
    group_by_video,
    rrf,
)
from vsearch_common.models import Facet

V1, V2 = ObjectId(), ObjectId()
K1, K2, S1 = ObjectId(), ObjectId(), ObjectId()


def test_filter_is_and_across_facets_or_within_same_segment():
    f = build_segment_filter([V1], {Facet.environment: [K1, K2], Facet.action: [S1]})
    assert f == {
        "$and": [
            {"videoId": {"$in": [V1]}},
            {"tagIds": {"$in": [K1, K2]}},  # OR within environment
            {"tagIds": {"$in": [S1]}},  # AND with action, on the same document
        ]
    }
    assert build_segment_filter([V1], {}) == {"videoId": {"$in": [V1]}}


def test_rrf_rewards_agreement_and_is_normalised():
    a, b, c = ObjectId(), ObjectId(), ObjectId()
    s = rrf([[a, b, c], [a, c]])
    assert s[a] == 1.0  # rank 1 in both lists
    assert s[c] > s[b]  # c appears in both lists, b only in one


def test_grouping_uses_best_segment_plus_coverage_and_metrics_merge_overlaps():
    segs = [
        MatchedSeg(ObjectId(), V1, 0, 15, 0.9),
        MatchedSeg(ObjectId(), V1, 10, 25, 0.5),  # overlaps the first
        MatchedSeg(ObjectId(), V2, 0, 15, 0.9),
    ]
    durations = {V1: 50.0, V2: 150.0}
    hits = group_by_video(segs, durations)
    # same best score; V1 covers 25/50 of its length vs V2 15/150
    assert [h.video_id for h in hits] == [V1, V2]
    assert abs(hits[0].score - (0.9 + 0.1 * 0.5)) < 1e-9
    assert hits[0].segments[0].score == 0.9  # best segment first

    m = compute_metrics(segs, durations)
    assert m["videoCount"] == 2
    assert abs(m["segmentHours"] * 3600 - (25 + 15)) < 0.01  # not 15 + 15 + 15
    assert abs(m["videoHours"] * 3600 - 200) < 0.01


def test_free_text_tags_only_boost_while_explicit_chips_filter():
    from types import SimpleNamespace

    from vsearch_api.query_parser import ParsedQuery
    from vsearch_api.search import interpret

    kitchen = SimpleNamespace(id=ObjectId(), name="kitchen")
    stirring = SimpleNamespace(id=ObjectId(), name="stirring")
    known = {(Facet.environment, "kitchen"): kitchen, (Facet.action, "mixing"): stirring}

    class Registry:
        def nearest(self, facet, name, min_sim):
            t = known.get((facet, name))
            return [(t, 1.0)] if t else []

    parsed = ParsedQuery(filters={Facet.action: ["mixing"]}, residual="cement")
    hard, soft, interp = interpret(
        Registry(), {Facet.environment: ["kitchen"], Facet.object: ["zzz unknown"]}, parsed
    )
    assert hard == {Facet.environment: [kitchen.id]}  # chip -> hard filter
    assert soft == {Facet.action: [stirring.id]}  # parsed "mixing" -> boost only
    assert interp.boosts == {Facet.action: ["stirring"]}
    assert interp.unmatched == ["zzz unknown"]  # searched semantically, not filtered
