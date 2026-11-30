"""
Checks for the season / episode / combined-pack search. Pure functions only — no database, no
network. Run from the repo root:   python -m unittest tests.test_series_search -v
Add a case here whenever a real caption or query is read wrongly, so one fix cannot break another.
"""
import os
import unittest

os.environ.setdefault("BOT_TOKEN", "123:abc")

import episodes as E                                   # noqa: E402
from database import filters_db as F                  # noqa: E402


def doc(text):
    return {"file_name": text, "caption": text, "file_size": 1}


class TestEpisodeParser(unittest.TestCase):
    CASES = [  # caption, (season, first episode, last episode, pack)
        ("Reacher 2022 S01 E05 (Hindi) 1080p", (1, 5, 5, "")),
        ("Reacher.S01E03.720p.WEB-DL", (1, 3, 3, "")),
        ("Reacher S01 E01 04 1080P10Bit Hindi", (1, 1, 4, "")),          # hyphen lost: "E01-04"
        ("Show S01 E01 04 10bit HEVC", (1, 1, 4, "")),
        ("Show S03 E05-E08 Dual Audio", (3, 5, 8, "")),
        ("Show S02 E10 E13 Hindi", (2, 10, 13, "")),
        ("Show S02 Ep.11-20 (Combined Episodes)", (2, 11, 20, "")),
        ("Show S07 [E01-04] COMBINED 1080p", (7, 1, 4, "")),
        ("Show S01 Combined Ep(01 06) 10 Mkv", (1, 1, 6, "")),
        ("Show S01 (Complete Season) Hindi", (1, 0, 0, "complete")),
        ("Show S01 COMBINED 720p", (1, 0, 0, "combined")),
        ("Show S02 1080p Hindi English WEB-DL", (2, 0, 0, "season")),
        ("Show S01E04 - [13.04.23] 480p", (1, 4, 4, "")),                # a date is not a range
        ("GoT S03 E01 5 1 Atmos", (3, 1, 1, "")),                        # "5 1" is audio channels
        ("Show S01E03 480p", (1, 3, 3, "")),
        ("Ice Age 5 Collision Course 2016 720p", (0, 0, 0, "")),         # a movie
        ("Episode 13 Hindi Serial", (0, 13, 13, "")),
    ]

    def test_cases(self):
        for text, (season, a, b, pack) in self.CASES:
            with self.subTest(text):
                i = E.parse(text)
                self.assertEqual((i.season, i.a, i.b, i.pack), (season, a, b, pack))

    def test_episode_rank(self):
        single, rng = E.parse("S01 E03"), E.parse("S01 E01-04")
        pack, other = E.parse("S01 Complete Season"), E.parse("S02 E03")
        self.assertEqual(E.episode_rank(single, 1, 3), 0)
        self.assertEqual(E.episode_rank(rng, 1, 3), 1)
        self.assertEqual(E.episode_rank(pack, 1, 3), 2)
        self.assertIsNone(E.episode_rank(other, 1, 3))
        self.assertIsNone(E.episode_rank(E.parse("S01 E05"), 1, 3))


class TestQueryParser(unittest.TestCase):
    CASES = [  # query, (title, tags that must be set)
        ("reacher s01 e03 hindi", ("reacher", {"season": 1, "episode": 3, "language": "hindi"})),
        ("reacher s1 ep3 in hindi", ("reacher", {"season": 1, "episode": 3, "language": "hindi"})),
        ("reacher season 1 episode 3", ("reacher", {"season": 1, "episode": 3})),
        ("reacher 1x03 720p", ("reacher", {"season": 1, "episode": 3})),
        ("reacher episode 3 season 1", ("reacher", {"season": 1, "episode": 3})),
        ("reacher s01e03", ("reacher", {"season": 1, "episode": 3})),
        ("bloodhounds s 02", ("bloodhounds", {"season": 2})),
        ("last kingdom 1st season", ("last kingdom", {"season": 1})),
        ("you season 1 ep 1 to 10", ("you", {"season": 1})),
        ("reacher season 1 complete", ("reacher", {"season": 1})),
        ("the summer i turned pretty 1 season 7 episodes in hindi", ("the summer i turned pretty", {"season": 1, "language": "hindi"})),
        ("Hindi Medium", ("Hindi Medium", {})),                          # a title that starts with a tag word
        ("dancing in", ("dancing in", {})),                              # "in" stays when nothing else was peeled
    ]

    def test_cases(self):
        for query, (title, expected) in self.CASES:
            with self.subTest(query):
                got_title, tags = F.parse_query(query)
                self.assertEqual(got_title, title)
                for k, v in expected.items():
                    self.assertEqual(tags.get(k), v)

    def test_fancy_letters(self):
        self.assertEqual(F.normalize_query("ɢᴀᴍᴇ ᴏꜰ ᴛʜʀᴏɴᴇꜱ"), "game of thrones")
        self.assertEqual(F.normalize_query("𝓖𝓪𝓶𝓮 𝓸𝓯 𝓽𝓱𝓻𝓸𝓷𝓮𝓼"), "Game of thrones")


class TestRanking(unittest.TestCase):
    FILES = [
        "Reacher S02 E01 720p Hindi",
        "Reacher S01 E05 1080p Hindi",
        "Reacher S01 E01 04 1080p Hindi",            # combined, contains E03
        "Reacher S01 Complete Season 720p English",  # complete pack, contains E03
        "Reacher S01 E03 720p English",              # the single episode, but English
        "Reacher S03 E03 1080p Hindi",
    ]

    def ranked(self, want):
        docs = [doc(t) for t in self.FILES]
        order, full = F.rank_by_want(docs, want)
        return [d["caption"] for d in order], full

    def test_requested_first_then_rest(self):
        order, full = self.ranked({"season": 1, "episode": 3, "language": "hindi"})
        self.assertEqual(full, 1)                                         # only the Hindi combined file matches all
        self.assertEqual(order[0], "Reacher S01 E01 04 1080p Hindi")
        self.assertTrue(all("S01" in c for c in order[:4]))               # same season before other seasons

    def test_single_before_combined_before_pack(self):
        order, full = self.ranked({"season": 1, "episode": 3})
        self.assertEqual(order[:3], ["Reacher S01 E03 720p English", "Reacher S01 E01 04 1080p Hindi",
                                     "Reacher S01 Complete Season 720p English"])

    def test_gaps_are_explained(self):
        docs = [doc(t) for t in self.FILES]
        self.assertIsNone(F.explain_gap(docs, {"season": 1, "episode": 5}))        # everything asked for exists
        gap = F.explain_gap(docs, {"season": 1, "episode": 3, "language": "tamil"})
        self.assertEqual(gap["kind"], "missing")
        self.assertIn("language", gap["dims"])
        self.assertEqual(F.explain_gap(docs, {"season": 1, "episode": 9})["kind"], "combined_only")
        self.assertEqual(F.explain_gap([doc("Reacher S01 E05 720p")], {"season": 1, "episode": 3})["kind"], "episode_missing")


class TestFilters(unittest.TestCase):
    def test_episode_filter_values(self):
        docs = [doc("Show S01 E03"), doc("Show S01 E01-04"), doc("Show S01 Complete Season"), doc("Show S01 E07")]
        pick = lambda f: [d["caption"] for d in F.apply_filters(docs, f)]       # noqa: E731
        self.assertEqual(pick({"season": "1", "episode": "3"}), ["Show S01 E03", "Show S01 E01-04", "Show S01 Complete Season"])
        self.assertEqual(pick({"season": "1", "episode": "r1-4"}), ["Show S01 E01-04"])
        self.assertEqual(pick({"season": "1", "episode": "c"}), ["Show S01 Complete Season"])

    def test_meta_lists_combined_and_complete(self):
        meta = F.extract_meta([doc("Show S01 E03"), doc("Show S01 E01-04"), doc("Show S01 Complete Season")])
        slot = meta["by_season"][1]
        self.assertEqual((slot["singles"], slot["ranges"], slot["pack"]), ([3], [(1, 4)], True))


if __name__ == "__main__":
    unittest.main()
