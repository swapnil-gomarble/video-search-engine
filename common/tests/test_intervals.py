from vsearch_common.intervals import covered_seconds, merge


def test_overlapping_windows_are_not_double_counted():
    # 15 s windows, 10 s stride -> [0,15) [10,25) [20,35) cover 35 s, not 45 s
    assert covered_seconds([(0, 15), (10, 25), (20, 35)]) == 35


def test_disjoint_and_touching_and_unsorted():
    assert merge([(30, 40), (0, 10), (10, 20)]) == [(0, 20), (30, 40)]
    assert covered_seconds([(30, 40), (0, 10), (10, 20)]) == 30


def test_empty_and_degenerate():
    assert covered_seconds([]) == 0
    assert merge([(5, 5), (7, 3)]) == []
