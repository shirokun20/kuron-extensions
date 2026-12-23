#!/usr/bin/env python3
"""Unit tests for the preset-drift exemptions in ``build_from_presets.py``.

Run directly or via discovery::

    python3 -m unittest discover -s scripts/tests -v
    python3 scripts/tests/test_build_from_presets.py -v

Covers positive and negative shapes for the three exemption rules:
  * pagination ``mode`` waived only for preset ``paged``/``loadMore``
    when the config omits ``mode`` but declares a usable ``next``;
  * detail ``tags`` waived only for the exact ``genres`` +
    ``tagType: genre`` rename with an identical extraction triple;
  * chapters ``container``/DOM field keys waived only for non-``dom``
    extraction modes (a ``dom`` block still reads them).
Both the pure check (``missing_paths``) and backfill are exercised.
"""

import copy
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import build_from_presets as bfp  # noqa: E402

PAG = "/scraper/urlPatterns/home/list/pagination"
TAGS = "/scraper/selectors/detail/fields/tags"
TITLE = "/scraper/selectors/detail/fields/title"
CH = "/scraper/selectors/detail/chapters"


def wrap(inner):
    return {"scraper": inner}


def pag_preset(mode="paged"):
    return wrap({"urlPatterns": {"home": {"list": {
        "pagination": {"mode": mode, "next": "a.preset-next"}}}}})


def pag_dst(pagination):
    return wrap({"urlPatterns": {"home": {"list": {
        "pagination": pagination}}}})


def detail_preset():
    return wrap({"selectors": {"detail": {"fields": {
        "title": {"selector": "h1", "transform": "cleanText"},
        "tags": {"selector": ".mgen a", "attribute": "href",
                 "transform": "slug", "multi": True,
                 "extractTagObjects": True}}}}})


def detail_dst(fields):
    return wrap({"selectors": {"detail": {"fields": fields}}})


GENRES = {"selector": ".mgen a", "attribute": "href", "transform": "slug",
          "multi": True, "extractTagObjects": True, "tagType": "genre"}
TITLE_FIELD = {"selector": "h1", "transform": "cleanText"}


def chapters_preset(mode="ajaxHtml"):
    return wrap({
        "selectors": {
            "detail": {
                "chapters": {
                    "mode": mode,
                    "container": "li.wp-manga-chapter",
                    "fields": {
                        "id": {
                            "selector": "a",
                            "attribute": "href",
                            "regex": "/manga/([^?#]+)",
                        },
                    },
                },
            },
        },
    })


def chapters_dst(chapters):
    return wrap({"selectors": {"detail": {"chapters": chapters}}})


DOM_FIELDS = {"id": {"selector": "a.chap", "attribute": "href",
                     "regex": "/manga/([^?#]+)"}}


class PaginationModeTest(unittest.TestCase):
    def test_valid_next_string_waives_paged(self):
        dst = pag_dst({"next": "ul.pagination li:last-child a"})
        self.assertEqual(bfp.missing_paths(dst, pag_preset()), [])
        out = copy.deepcopy(dst)
        self.assertEqual(bfp.backfill(out, pag_preset()), [])
        self.assertNotIn("mode",
                         out["scraper"]["urlPatterns"]["home"]["list"]
                         ["pagination"])

    def test_object_next_still_drifts(self):
        # Schema + browse adapter require `next` to be a string; an
        # object next is not a usable cursor and must not waive mode.
        dst = pag_dst({"next": {"selector": "a.next"}})
        self.assertEqual(bfp.missing_paths(dst, pag_preset()),
                         [PAG + "/mode"])
        out = copy.deepcopy(dst)
        self.assertEqual(bfp.backfill(out, pag_preset()), [PAG + "/mode"])

    def test_valid_next_waives_load_more(self):
        dst = pag_dst({"next": "a.next"})
        self.assertEqual(
            bfp.missing_paths(dst, pag_preset(mode="loadMore")), [])

    def test_empty_next_still_drifts_and_backfills(self):
        dst = pag_dst({"next": ""})
        self.assertEqual(bfp.missing_paths(dst, pag_preset()),
                         [PAG + "/mode"])
        out = copy.deepcopy(dst)
        self.assertEqual(bfp.backfill(out, pag_preset()), [PAG + "/mode"])
        self.assertEqual(
            out["scraper"]["urlPatterns"]["home"]["list"]["pagination"]
            ["mode"], "paged")

    def test_whitespace_next_still_drifts(self):
        self.assertEqual(
            bfp.missing_paths(pag_dst({"next": "  "}), pag_preset()),
            [PAG + "/mode"])

    def test_empty_object_next_still_drifts(self):
        for bad in ({}, {"selector": ""}, {"selector": "  "}):
            with self.subTest(next=bad):
                self.assertEqual(
                    bfp.missing_paths(pag_dst({"next": bad}), pag_preset()),
                    [PAG + "/mode"])

    def test_missing_next_still_drifts(self):
        self.assertEqual(bfp.missing_paths(pag_dst({}), pag_preset()),
                         [PAG + "/mode", PAG + "/next"])

    def test_arbitrary_preset_mode_not_waived(self):
        dst = pag_dst({"next": "a.next"})
        self.assertEqual(
            bfp.missing_paths(dst, pag_preset(mode="cursor")),
            [PAG + "/mode"])


class TagsRenameTest(unittest.TestCase):
    def test_genres_rename_waives_tags(self):
        dst = detail_dst({"title": dict(TITLE_FIELD),
                          "genres": dict(GENRES)})
        self.assertEqual(bfp.missing_paths(dst, detail_preset()), [])
        out = copy.deepcopy(dst)
        self.assertEqual(bfp.backfill(out, detail_preset()), [])
        self.assertNotIn("tags", out["scraper"]["selectors"]["detail"]
                         ["fields"])

    def test_missing_title_still_drifts(self):
        dst = detail_dst({"genres": dict(GENRES)})
        self.assertEqual(bfp.missing_paths(dst, detail_preset()), [TITLE])

    def test_genres_without_genre_tagtype_still_drifts(self):
        for tag_type in (None, "tag"):
            with self.subTest(tagType=tag_type):
                g = dict(GENRES)
                if tag_type is None:
                    del g["tagType"]
                else:
                    g["tagType"] = tag_type
                dst = detail_dst({"title": dict(TITLE_FIELD), "genres": g})
                self.assertEqual(bfp.missing_paths(dst, detail_preset()),
                                 [TAGS])

    def test_triple_mismatch_still_drifts(self):
        g = dict(GENRES, selector=".other a")
        dst = detail_dst({"title": dict(TITLE_FIELD), "genres": g})
        self.assertEqual(bfp.missing_paths(dst, detail_preset()), [TAGS])
        out = copy.deepcopy(dst)
        bfp.backfill(out, detail_preset())
        self.assertIn("tags", out["scraper"]["selectors"]["detail"]
                      ["fields"])

    def test_rename_outside_detail_fields_not_waived(self):
        preset = wrap({"urlPatterns": {"home": {"list": {"fields": {
            "id": {"selector": ".card a", "attribute": "href",
                   "transform": "slug"}}}}}})
        dst = wrap({"urlPatterns": {"home": {"list": {"fields": {
            "genres": {"selector": ".card a", "attribute": "href",
                       "transform": "slug", "tagType": "genre"}}}}}})
        self.assertEqual(
            bfp.missing_paths(dst, preset),
            ["/scraper/urlPatterns/home/list/fields/id"])


class ChaptersModeTest(unittest.TestCase):
    def test_json_mode_waives_container_and_dom_keys(self):
        dst = chapters_dst({"mode": "json",
                            "fields": {"id": {"items": "$.chapters[*]"}}})
        missing = bfp.missing_paths(dst, chapters_preset())
        self.assertNotIn(CH + "/container", missing)
        self.assertNotIn(CH + "/fields/id/selector", missing)
        out = copy.deepcopy(dst)
        self.assertEqual(bfp.backfill(out, chapters_preset()), [])

    def test_dom_mode_missing_container_still_drifts(self):
        dst = chapters_dst({"mode": "dom", "fields": copy.deepcopy(DOM_FIELDS)})
        self.assertEqual(bfp.missing_paths(dst, chapters_preset()),
                         [CH + "/container"])
        out = copy.deepcopy(dst)
        self.assertEqual(bfp.backfill(out, chapters_preset()),
                         [CH + "/container"])
        self.assertEqual(out["scraper"]["selectors"]["detail"]["chapters"]
                         ["container"], "li.wp-manga-chapter")

    def test_dom_mode_with_container_passes(self):
        dst = chapters_dst({"mode": "dom", "container": ".asura-chap-card",
                            "fields": copy.deepcopy(DOM_FIELDS)})
        self.assertEqual(bfp.missing_paths(dst, chapters_preset()), [])

    def test_ajaxhtml_mode_missing_container_still_drifts(self):
        # ajaxHtml reads container/DOM fields from the AJAX response,
        # so switching dom -> ajaxHtml never waives the container.
        dst = chapters_dst({"mode": "ajaxHtml",
                            "fields": copy.deepcopy(DOM_FIELDS)})
        preset = chapters_preset(mode="dom")
        self.assertEqual(bfp.missing_paths(dst, preset),
                         [CH + "/container"])
        out = copy.deepcopy(dst)
        self.assertEqual(bfp.backfill(out, preset), [CH + "/container"])

    def test_unknown_mode_missing_container_still_drifts(self):
        dst = chapters_dst({"mode": "weird",
                            "fields": copy.deepcopy(DOM_FIELDS)})
        self.assertIn(CH + "/container",
                      bfp.missing_paths(dst, chapters_preset()))

    def test_same_mode_missing_container_still_drifts(self):
        dst = chapters_dst({"mode": "ajaxHtml",
                            "fields": copy.deepcopy(DOM_FIELDS)})
        self.assertIn(CH + "/container",
                      bfp.missing_paths(dst, chapters_preset()))


if __name__ == "__main__":
    unittest.main()
