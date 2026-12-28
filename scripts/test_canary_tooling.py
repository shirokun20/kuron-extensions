#!/usr/bin/env python3
"""Stdlib self-tests for the CI/canary tooling (Refs #62, #64).

Run directly (no pytest needed)::

    python3 scripts/test_canary_tooling.py -v

Covers the parts that are easy to break while editing the tooling:
  * CSS-selector subset used for item counting / first-item extraction
  * JSON Schema positive + negative verdicts (builtin engine)
  * SUPPORT-CONFIG.md row parsing (notes may contain `|`)
  * matrix regression ranking
  * route URL building for HTML and REST configs
"""

import gzip
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import canary_lib as lib  # noqa: E402
import canary_probe  # noqa: E402
import canary_smoke_runner  # noqa: E402
import generate_support_table  # noqa: E402
import matrix_diff  # noqa: E402
import validate_schema  # noqa: E402

HTML = """
<html><body>
<div class="listupd">
  <div class="bs"><div class="bsx">
    <a href="/manga/one-piece/"><img src="/c/1.jpg"></a>
    <div class="tt">One Piece</div>
  </div></div>
  <div class="bs"><div class="bsx">
    <a href="/manga/two/"><img src="/c/2.jpg"></a>
    <div class="tt">  Two   Piece </div>
  </div></div>
</div>
<ul id="chapterlist"><li><a href="/manga/one-piece/ch-1/">Chapter 1</a></li></ul>
</body></html>
"""


class SelectorTest(unittest.TestCase):
    def test_count_and_extract(self):
        self.assertEqual(lib.count_items(HTML, ".listupd .bs .bsx"), 2)
        block = {
            "container": ".listupd .bs .bsx",
            "fields": {
                "id": {"selector": "a", "attribute": "href",
                       "transform": "slug"},
                "title": {"selector": ".tt", "transform": "cleanText"},
            },
        }
        item = lib.extract_first_item(HTML, block)
        self.assertEqual(item["id"], "one-piece")
        self.assertEqual(item["title"], "One Piece")

    def test_child_and_attribute_selectors(self):
        root = lib.parse_html(HTML)
        self.assertEqual(len(lib.select(root, "#chapterlist > li")), 1)
        self.assertEqual(len(lib.select(root, '.tt[class="tt"]')), 2)
        self.assertEqual(len(lib.select(root, "article, .bsx")), 2)

    def test_nth_and_not(self):
        root = lib.parse_html(HTML)
        self.assertEqual(len(lib.select(root, ".bs:nth-child(2)")), 1)
        self.assertEqual(len(lib.select(root, ".bsx:not(.missing)")), 2)
        three = lib.parse_html("<ul><li>a</li><li>b</li><li>c</li><li>d</li></ul>")
        self.assertEqual([n.text() for n in lib.select(three, "li:first-child")], ["a"])
        self.assertEqual([n.text() for n in lib.select(three, "li:last-child")], ["d"])
        self.assertEqual([n.text() for n in lib.select(three, "li:nth-child(2)")], ["b"])
        self.assertEqual([n.text() for n in lib.select(three, "li:nth-child(odd)")], ["a", "c"])
        self.assertEqual([n.text() for n in lib.select(three, "li:nth-child(even)")], ["b", "d"])

    def test_self_selector_matches_scope_node(self):
        # Anchor containers (a.module-poster-item[href*=...]) carry their id
        # on the card node itself: field selector "self" must not look for a
        # descendant <self> element.
        html = ('<a class="module-poster-item" href="/detail/abc-123.html">'
                '<span class="t">Title</span></a>')
        root = lib.parse_html(html)
        node = lib.select(root, "a.module-poster-item")[0]
        # "self" is a field-extraction alias only: select() as a container
        # must not return the search root (#document) as a card.
        self.assertEqual(lib.select(root, "self"), [])
        self.assertIsNone(lib.extract_first_item(html, {
            "container": "self",
            "fields": {"id": {"selector": "self", "attribute": "href"}},
        }))
        self.assertEqual(
            lib.field_value(node, {"selector": "self", "attribute": "href",
                                   "regex": r"/detail/([^/?#]+)\.html"}),
            "abc-123")
        item = lib.extract_first_item(html, {
            "container": 'a.module-poster-item[href*="/detail/"]',
            "fields": {
                "id": {"selector": "self", "attribute": "href",
                       "regex": r"/detail/([^/?#]+)\.html"},
                "title": {"selector": ".t"},
            },
        })
        self.assertEqual(item["id"], "abc-123")
        self.assertEqual(item["title"], "Title")

    def test_sibling_and_child_combinators(self):
        root = lib.parse_html(
            '<div id="a"></div><div class="b">B1</div><span>C</span>'
            '<div class="b">B2</div>'
            '<ul id="list"><li><span class="deep">D</span></li></ul>')
        self.assertEqual([n.text() for n in lib.select(root, "#a + .b")], ["B1"])
        self.assertEqual([n.text() for n in lib.select(root, "#a+.b")], ["B1"])
        self.assertEqual([n.text() for n in lib.select(root, "#a ~ .b")],
                         ["B1", "B2"])
        self.assertEqual([n.text() for n in lib.select(root, "#a + .b + span")],
                         ["C"])
        self.assertEqual([n.text() for n in lib.select(root, ".b + span")], ["C"])
        # '>' must not degrade into descendant matching.
        self.assertEqual(lib.select(root, "#list > .deep"), [])
        self.assertEqual(len(lib.select(root, "#list li")), 1)
        self.assertEqual([n.text() for n in lib.select(root, "#list > li .deep")],
                         ["D"])
        # areakomik-style chain: adjacents then descendant.
        chain = lib.parse_html(
            '<div id="lin-update-terbaru"></div><div class="status-filter">F</div>'
            '<div class="komik-grid"><div class="komik-card">K1</div></div>')
        self.assertEqual(
            [n.text() for n in lib.select(
                chain, "#lin-update-terbaru + .status-filter + .komik-grid .komik-card")],
            ["K1"])

    def test_quoted_attribute_selectors(self):
        root = lib.parse_html(
            '<a class="x" href="/detail/1.html">1</a>'
            '<a class="x" href="/other/(2).html">2</a>'
            '<span title="has ] bracket, and (parens)">S</span>')
        self.assertEqual([n.text() for n in lib.select(root, 'a.x[href*="/detail/"]')],
                         ["1"])
        self.assertEqual([n.text() for n in lib.select(root, "a.x[href*='/other/']")],
                         ["2"])
        self.assertEqual([n.text() for n in lib.select(root, 'span[title*="] bracket,"]')],
                         ["S"])
        # ')' inside the quoted value must not end the :not(...) argument.
        self.assertEqual(
            [n.text() for n in lib.select(root, 'a.x:not([href*="/other/(2)"])')],
            ["1"])
        self.assertEqual(
            [n.text() for n in lib.select(
                root, 'a[href*="/detail/1.html"], span[title*="(parens)"]')],
            ["1", "S"])

    def test_malformed_functional_pseudo_rejected(self):
        root = lib.parse_html('<a class="x" href="/a">A</a><a class="x" href="/b">B</a>')
        # Unterminated :not( must not silently degrade into "match all".
        self.assertEqual(lib.select(root, "a.x:not(.y"), [])
        self.assertEqual(lib.select(root, "a.x:not(.x]"), [])
        self.assertEqual(lib.select(root, "a.x:not()"), [])
        self.assertEqual(lib.select(root, "a.x:not(:not())"), [])
        self.assertEqual(lib.select(root, 'a.x:not([href*="/a"])'), [lib.select(root, "a.x")[1]])
        # Well-formed nested negation still works.
        self.assertEqual(len(lib.select(root, "a.x:not(:not(.y))")), 0)
        self.assertEqual(len(lib.select(root, "a.x:not(:not(.x))")), 2)

    def test_mixed_combinator_chain(self):
        root = lib.parse_html(
            '<div><ul><li>1</li><li>2</li><span>gap</span><li>3</li></ul></div>')
        # Adjacent step must stop at the intervening <span> sibling.
        self.assertEqual([n.text() for n in lib.select(root, "div > ul li + li")], ["2"])
        # General-sibling step crosses the gap.
        self.assertEqual([n.text() for n in lib.select(root, "ul li ~ li")], ["2", "3"])

    def test_deep_dom_no_recursion_error(self):
        deep = "<div>" * 400 + "<p>leaf</p>" + "</div>" * 400
        root = lib.parse_html(deep)
        self.assertEqual(len(lib.select(root, "p")), 1)
        self.assertEqual(root.text().strip(), "leaf")


class SchemaTest(unittest.TestCase):
    def setUp(self):
        with open(validate_schema.SCHEMA_PATH, encoding="utf-8") as fh:
            self.schema = json.load(fh)
        self.validator = validate_schema.LocalValidator(self.schema)
        self.base = {
            "source": "demo",
            "version": "1.0.0",
            "baseUrl": "https://demo.test",
            "enabled": True,
            "defaultLanguage": "english",
            "idType": "slug",
            "ui": {"displayName": "Demo", "exposure": "sfw"},
            "features": {"search": True, "chapters": True},
            "scraper": {"enabled": True,
                        "urlPatterns": {"home": "/"}},
        }

    def test_minimal_config_valid(self):
        self.assertEqual(list(self.validator.iter_errors(self.base)), [])

    def test_schema_version_optional_v2_v3(self):
        for value in (None, 2, "2.0", "2.1", 3, "3.0", "3.2"):
            cfg = dict(self.base)
            if value is not None:
                cfg["schemaVersion"] = value
            self.assertEqual(list(self.validator.iter_errors(cfg)), [],
                             "schemaVersion=%r should pass" % (value,))
        for value in ("v2", "1.0", 1, 4):
            cfg = dict(self.base, schemaVersion=value)
            self.assertTrue(list(self.validator.iter_errors(cfg)),
                            "schemaVersion=%r should fail" % (value,))

    def test_ui_icon_fields(self):
        for icon in ("ic_launcher", {"uri": "images/demo.png"}):
            cfg = json.loads(json.dumps(self.base))
            cfg["ui"].update({"iconPath": "images/demo.png",
                              "iconUrl": "https://demo.test/icon.png",
                              "icon": icon})
            self.assertEqual(list(self.validator.iter_errors(cfg)), [],
                             "icon=%r should pass" % (icon,))

    def test_typo_and_retired_keys_rejected(self):
        cfg = json.loads(json.dumps(self.base))
        cfg["features"]["seach"] = True
        self.assertTrue(list(self.validator.iter_errors(cfg)))
        cfg = json.loads(json.dumps(self.base))
        cfg["scraper"]["urlPatterns"]["home"] = {
            "url": "/", "list": {"secondaryFetch": {"listKey": "items"}}}
        self.assertTrue(list(self.validator.iter_errors(cfg)))
        cfg = json.loads(json.dumps(self.base))
        cfg["version"] = "1.0.0-beta"
        self.assertTrue(list(self.validator.iter_errors(cfg)))

    def test_ui_exposure_content_mode_languages_and_content_type(self):
        cfg = json.loads(json.dumps(self.base))
        del cfg["ui"]["exposure"]
        self.assertTrue(list(self.validator.iter_errors(cfg)))

        for mode in ("read", "stream", "hybrid"):
            cfg = json.loads(json.dumps(self.base))
            cfg["ui"]["contentMode"] = mode
            cfg["contentType"] = "anime"
            self.assertEqual(list(self.validator.iter_errors(cfg)), [])

        cfg = json.loads(json.dumps(self.base))
        cfg["ui"]["contentMode"] = "podcast"
        self.assertTrue(list(self.validator.iter_errors(cfg)))

        for langs in (["en"], ["id", "en"], ["all"]):
            cfg = json.loads(json.dumps(self.base))
            cfg["ui"]["languages"] = langs
            self.assertEqual(list(self.validator.iter_errors(cfg)), [])

        for bad_langs in ([], ["english"], ["all", "en"], ["en", "en"]):
            cfg = json.loads(json.dumps(self.base))
            cfg["ui"]["languages"] = bad_langs
            self.assertTrue(list(self.validator.iter_errors(cfg)), bad_langs)

    def test_real_configs_validate(self):
        rows = lib.load_configs()
        # Derive the expected count from the registry instead of a magic number
        # so adding/removing a source cannot silently drift this gate. Staging
        # configs in config/new/ are intentionally absent from manifest.json
        # (see refresh_manifest.py), so exclude them from the comparison.
        manifest_path = os.path.join(lib.ROOT, "manifest.json")
        with open(manifest_path, encoding="utf-8") as fh:
            expected = len(json.load(fh)["installableSources"])
        published = [row for row in rows if row[0] != "new"]
        self.assertEqual(len(published), expected)
        for _bucket, rel, cfg in rows:
            errors = list(self.validator.iter_errors(cfg))
            self.assertEqual(errors, [], "%s: %s" % (rel, errors[:2]))

    def test_cyclic_ref_bounded(self):
        cyclic = {"$defs": {"loop": {"$ref": "#/$defs/loop"}},
                  "$ref": "#/$defs/loop"}
        errors = list(validate_schema.LocalValidator(cyclic).iter_errors({}))
        self.assertTrue(errors)
        self.assertIn("depth exceeded", errors[0])

    def test_reader_text_chapter_opt_in(self):
        # ReaderTextChapterRule contract (kuron_generic
        # src/readers/reader_text_chapter_rule.dart): the reader block may
        # omit textChapter entirely (rule disabled); a present block needs
        # selector (string or 1-4 items, each 1-128 chars) and/or
        # tsReaderFlag (1-64 chars of [A-Za-z][A-Za-z0-9_]*), nothing else.
        def reader_with(text_chapter):
            cfg = json.loads(json.dumps(self.base))
            cfg["scraper"]["selectors"] = {
                "reader": {
                    "images": {"selector": "#readerarea img",
                               "attribute": "src"},
                    "textChapter": text_chapter,
                }
            }
            return cfg

        for valid in ({"tsReaderFlag": "is_novel"},
                      {"selector": "#readerarea.novel-reader"},
                      {"selector": ["#readerarea.novel-reader", ".prose p"]},
                      {"selector": "#readerarea.novel-reader",
                       "tsReaderFlag": "is_novel"}):
            self.assertEqual(
                list(self.validator.iter_errors(reader_with(valid))), [],
                "textChapter=%r should pass" % (valid,))
        for invalid in ({},
                        {"selector": ""},
                        {"selector": []},
                        {"selector": ["a"] * 5},
                        {"selector": "x" * 129},
                        {"selector": 42},
                        {"selector": ["ok", 42]},
                        {"tsReaderFlag": ""},
                        {"tsReaderFlag": "is-novel"},
                        {"tsReaderFlag": "x" * 65},
                        {"tsReaderFlag": 42},
                        {"selector": "#readerarea", "extra": True}):
            self.assertTrue(
                list(self.validator.iter_errors(reader_with(invalid))),
                "textChapter=%r should fail" % (invalid,))


class MatrixTest(unittest.TestCase):
    def test_row_with_pipe_in_note(self):
        line = ("| 7 | `config/en/demo-config.json`<br>https://demo.test "
                "| ✅ `/` | ⚠️ `/p/{page}` | ✖️ | ✖️ | ✅ `/d/{id}` "
                "| ✅ image | ✖️ | ✖️ | ✖️ | ✖️ "
                "| live: /category/a|b/ works, next `a.more` |")
        row = matrix_diff.split_row(line)
        self.assertEqual(row["config"], "config/en/demo-config.json")
        self.assertEqual(len(row["statuses"]), 10)
        self.assertIn("a|b", row["note"])
        self.assertEqual(matrix_diff.status_rank(row["statuses"][0]), 3)
        self.assertEqual(matrix_diff.status_rank(row["statuses"][1]), 2)
        self.assertEqual(matrix_diff.status_rank(row["statuses"][2]), 1)
        self.assertEqual(matrix_diff.status_rank("plain"), None)

    def test_parse_matrix_marker_and_rows(self):
        text = "\n".join([
            "# matrix",
            "<!-- matrix-columns: home|home_pag|search|search_pag|detail"
            "|reader|genre|tag|author|artist -->",
            "",
            "| No | Config / Path | Home | Home + Pag + Total | Search "
            "| Search + Pag + Total | Detail + Chapters | Reader "
            "| Genre + Pag | Tag + Pag | Author + Pag | Artist + Pag | Note |",
            "|---:|---|---|---|---|---|---|---|---|---|---|---|---|",
            "| 1 | `config/id/demo-config.json`<br>https://demo.test "
            "| ✅ `/` | ✅ `/p/{page}` | ✅ `/s?q=` | ✅ `/s?q=&p=` "
            "| ✅ `/d/{id}` | ✅ image | ✖️ | ✖️ | ✖️ | ✖️ | note |",
        ])
        parsed = matrix_diff.parse_matrix(text)
        self.assertEqual(len(parsed["columns"]), 10)
        self.assertIn("config/id/demo-config.json", parsed["rows"])

    def test_regression_ranking(self):
        pairs = [("✅", "⚠️"), ("✅", "✖️"), ("✅", "🚫"), ("⚠️", "✖️")]
        for old, new in pairs:
            self.assertLess(matrix_diff.status_rank(new),
                            matrix_diff.status_rank(old))
        self.assertEqual(
            matrix_diff.status_rank("⚠️ `/page/{page}` (next-only)"), 2)

    def test_support_table_check_sync_allows_absent_gitignored_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            agents = os.path.join(tmp, "AGENTS.md")
            skill = os.path.join(tmp, "SKILL.md")
            with open(agents, "w", encoding="utf-8") as fh:
                fh.write("# rules\n%s\n" % generate_support_table.MARKER)
            # Clean CI checkout: gitignored SKILL.md is absent, AGENTS.md valid.
            with mock.patch.object(generate_support_table, "AGENTS", agents), \
                    mock.patch.object(generate_support_table, "SKILL", skill):
                self.assertEqual(generate_support_table.check_sync(), [])
                # Present SKILL.md with missing/stale marker must still fail.
                with open(skill, "w", encoding="utf-8") as fh:
                    fh.write("# skill without marker\n")
                problems = generate_support_table.check_sync()
                self.assertEqual(len(problems), 1)
                self.assertIn("SKILL.md", problems[0])
                # Present SKILL.md with valid marker passes.
                with open(skill, "w", encoding="utf-8") as fh:
                    fh.write("# skill\n%s\n" % generate_support_table.MARKER)
                self.assertEqual(generate_support_table.check_sync(), [])
            # Missing tracked AGENTS.md must always fail.
            missing_agents = os.path.join(tmp, "MISSING_AGENTS.md")
            with mock.patch.object(generate_support_table, "AGENTS", missing_agents), \
                    mock.patch.object(generate_support_table, "SKILL", skill):
                problems = generate_support_table.check_sync()
                self.assertEqual(len(problems), 1)
                self.assertIn("MISSING_AGENTS.md", problems[0])


class TargetTest(unittest.TestCase):
    def test_html_home_and_search(self):
        cfg = {
            "source": "demo", "baseUrl": "https://demo.test",
            "scraper": {"urlPatterns": {
                "home": {"url": "/manga/"},
                "search": {"url": "/?s={query}"},
                "detail": "/manga/{id}/",
            }},
        }
        self.assertEqual(lib.home_target(cfg), ("html", "https://demo.test/manga/"))
        self.assertEqual(lib.search_target(cfg, "love"),
                         ("html", "https://demo.test/?s=love"))
        self.assertEqual(lib.detail_target(cfg, "abc"),
                         ("html", "https://demo.test/manga/abc/"))
        self.assertEqual(lib.resolve_list_block(cfg, "home"), None)

    def test_composed_list_id_joiner(self):
        cfg = {
            "source": "hdoujin", "baseUrl": "https://api.hdoujin.org",
            "api": {
                "url": "https://api.hdoujin.org",
                "endpoints": {"detail": {"path": "/books/detail/{id}"}},
                "list": {"fields": {"id": {
                    "selector": "$.id",
                    "composeWith": {"field": "key", "joiner": "/"},
                }}},
            },
        }
        item = {"id": 251263, "key": "6aca05373ef7", "title": "demo"}
        self.assertEqual(lib.composed_list_id(cfg, item),
                         "251263/6aca05373ef7")
        self.assertEqual(lib.detail_target(cfg, lib.composed_list_id(cfg, item)),
                         ("api", "https://api.hdoujin.org/books/detail/"
                          "251263/6aca05373ef7"))
        # missing key -> None so callers keep raw-key fallbacks
        self.assertIsNone(lib.composed_list_id(cfg, {"id": 251263}))
        # no composeWith -> plain string of the selected field
        plain = {"api": {"list": {"fields": {"id": {"selector": "$.id"}}}}}
        self.assertEqual(lib.composed_list_id(plain, item), "251263")
        # no id spec at all -> None
        self.assertIsNone(lib.composed_list_id({"api": {}}, item))

    def test_shirodoujin_chapter_selectors(self):
        # Sanitized fixture: trimmed li nodes from a live /series/ page
        # (corner-shop, 33 chapters, newest first). Old container scores 0.
        fixture = (
            '<ul data-chapter-list>'
            '<li data-reading-chapter="16740" data-chapter-number="33 End">'
            '<a href="/corner-shop-chapter-33-end-bahasa-indonesia/"'
            ' title="Corner Shop Chapter 33 End Bahasa Indonesia">'
            '<strong>Chapter 33 End</strong>'
            '<span><i class="fa-regular fa-clock"></i> 2y ago</span></a></li>'
            '<li data-reading-chapter="16600" data-chapter-number="1">'
            '<a href="/corner-shop-chapter-1-bahasa-indonesia/"'
            ' title="Corner Shop Chapter 1 Bahasa Indonesia">'
            '<strong>Chapter 1</strong>'
            '<span><i class="fa-regular fa-clock"></i> 2y ago</span></a></li>'
            '</ul>'
        )
        self.assertEqual(lib.count_items(fixture, ".series-chapterlist li"), 0)
        nodes = lib.select(
            lib.parse_html(fixture),
            "ul[data-chapter-list] li[data-reading-chapter]")
        self.assertEqual(len(nodes), 2)
        title_spec = {"transform": "cleanText", "selector": "a strong"}
        id_spec = {"selector": "a", "attribute": "href"}
        self.assertEqual(lib.field_value(nodes[0], title_spec), "Chapter 33 End")
        self.assertEqual(lib.field_value(nodes[1], title_spec), "Chapter 1")
        self.assertEqual(
            lib.field_value(nodes[0], id_spec),
            "/corner-shop-chapter-33-end-bahasa-indonesia/")
        # date span stays out of the title: no regex needed
        self.assertNotIn("ago", lib.field_value(nodes[0], title_spec))

    def test_cocomicco_reader_images(self):
        # Sanitized fixture: trimmed chapter DOM from live cocomic.co
        # (chapter-1: 72 pages, src == data-src, site logos excluded).
        fixture = (
            '<header><img src="https://cocomic.co/wp-content/themes/logo.png"'
            ' alt="COCOMIC"></header>'
            '<div class="asura-stream-images">'
            '<img src="https://img.cocomic.co/s/chapter-1/001.webp"'
            ' data-src="https://img.cocomic.co/s/chapter-1/001.webp"'
            ' data-page="1" alt="Series - Chapter 1 - Page 1"'
            ' class="asura-webtoon-slice no-lazy skip-lazy">'
            '<img src="https://img.cocomic.co/s/chapter-1/002.webp"'
            ' data-src="https://img.cocomic.co/s/chapter-1/002.webp"'
            ' data-page="2" alt="Series - Chapter 1 - Page 2"'
            ' class="asura-webtoon-slice no-lazy skip-lazy">'
            '</div>'
        )
        old = (".reading-content img.wp-manga-chapter-img, "
               ".reading-content .page-break img")
        new = ".asura-stream-images img.asura-webtoon-slice"
        self.assertEqual(lib.count_items(fixture, old), 0)
        nodes = lib.select(lib.parse_html(fixture), new)
        self.assertEqual(len(nodes), 2)
        urls = [n.attrs.get("data-src", "") for n in nodes]
        self.assertTrue(all(u.startswith("https://img.cocomic.co/") for u in urls))
        self.assertTrue(all("logo" not in u and "wp-content" not in u for u in urls))
        # lazy-load field present and equal to src, order preserved
        self.assertEqual([n.attrs.get("src", "") for n in nodes], urls)
        self.assertEqual([u.rsplit("/", 1)[-1] for u in urls],
                         ["001.webp", "002.webp"])

    def test_cocomicco_reader_nav(self):
        # Sanitized fixture: two nav sets (top + bottom) as served live.
        # First chapter: prev points at the notice-/ stub (no disabled
        # marker exists); last chapter: no next anchor at all.
        first = (
            '<nav><a href="https://cocomic.co/m/s/chapter-2/"'
            ' class="asura-btn-nav asura-btn-next"><span>Next</span></a>'
            '<a href="https://cocomic.co/m/s/"'
            ' class="asura-btn-nav asura-btn-overview"><span>List</span></a>'
            '<a href="https://cocomic.co/m/s/notice-/"'
            ' class="asura-btn-nav asura-btn-prev"><span>Prev</span></a></nav>'
        )
        last = (
            '<nav><a href="https://cocomic.co/m/s/chapter-75/"'
            ' class="asura-btn-nav asura-btn-prev"><span>Prev</span></a>'
            '<a href="https://cocomic.co/m/s/"'
            ' class="asura-btn-nav asura-btn-overview"><span>List</span></a></nav>'
        )
        old_next = ".next_page, .nav-links .next"
        old_prev = ".prev_page, .nav-links .prev"
        for page in (first, last):
            self.assertEqual(lib.count_items(page, old_next), 0)
            self.assertEqual(lib.count_items(page, old_prev), 0)
        root = lib.parse_html(first)
        nxt = lib.select(root, "a.asura-btn-next")
        prv = lib.select(root, "a.asura-btn-prev")
        self.assertEqual([n.attrs["href"] for n in nxt],
                         ["https://cocomic.co/m/s/chapter-2/"])
        self.assertTrue(all("notice-/" in n.attrs["href"] for n in prv))
        # overview link never leaks into nav
        self.assertFalse(any("overview" in " ".join(n.classes()) for n in nxt + prv))
        root = lib.parse_html(last)
        self.assertEqual(lib.select(root, "a.asura-btn-next"), [])
        prv = lib.select(root, "a.asura-btn-prev")
        self.assertEqual([n.attrs["href"] for n in prv],
                         ["https://cocomic.co/m/s/chapter-75/"])
        # split suffix passes through the href untouched
        mid = ('<a href="https://cocomic.co/m/s/chapter-41-2/"'
               ' class="asura-btn-nav asura-btn-prev">x</a>')
        self.assertEqual(
            lib.select(lib.parse_html(mid), "a.asura-btn-prev")[0].attrs["href"],
            "https://cocomic.co/m/s/chapter-41-2/")

    def test_cocomicco_prev_excludes_notice_stub(self):
        # First chapter: prev must be absent (was: notice-/ stub opening an
        # empty reader). Middle: split suffix intact. Next/images untouched
        # (covered by test_cocomicco_reader_images).
        first = ('<a href="https://cocomic.co/m/s/notice-"'
                 ' class="asura-btn-nav asura-btn-prev">x</a>'
                 '<a href="https://cocomic.co/m/s/chapter-2/"'
                 ' class="asura-btn-nav asura-btn-next">x</a>')
        root = lib.parse_html(first)
        self.assertEqual(lib.select(root, "a.asura-btn-prev[href*=chapter-]"), [])
        self.assertEqual(len(lib.select(root, "a.asura-btn-next")), 1)
        mid = ('<a href="https://cocomic.co/m/s/chapter-41-2/"'
               ' class="asura-btn-nav asura-btn-prev">x</a>')
        self.assertEqual(
            lib.select(lib.parse_html(mid),
                       "a.asura-btn-prev[href*=chapter-]")[0].attrs["href"],
            "https://cocomic.co/m/s/chapter-41-2/")

    def test_cocomicco_static_chapters_suffice(self):
        # Sanitized fixtures mirroring live cocomic.co responses for the
        # populated control 175521-the-mating-of-elves (101 chapters).
        # The ajax endpoint serves classic Madara li.wp-manga-chapter
        # markup where the configured .asura-chap-card container matches
        # 0 nodes (the reported empty-chapters root cause); the static
        # detail page carries the same 101 cards with id/title/date per
        # the configured selectors. A 404 slug stays honestly empty.
        ajax = (
            '<ul class="main version-chap no-volumn">'
            '<li class="wp-manga-chapter free-chap">'
            '<a href="https://cocomic.co/manga/m/s/chapter-77/">'
            'Chapter 77</a>'
            '<span class="chapter-release-date"><i>November 6, 2026</i>'
            '</span></li>'
            '<li class="wp-manga-chapter free-chap">'
            '<a href="https://cocomic.co/manga/m/s/chapter-1/">'
            'Chapter 1</a>'
            '<span class="chapter-release-date"><i>December 30, 2024</i>'
            '</span></li></ul>'
        )
        self.assertEqual(lib.count_items(ajax, ".asura-chap-card"), 0)
        self.assertEqual(
            lib.count_items(ajax, "li.wp-manga-chapter"), 2)
        static = (
            '<div class="asura-chap-card " data-index="77">'
            '<a href="https://cocomic.co/manga/m/s/chapter-77/"'
            ' class="chap-card-left">'
            '<span class="chap-bolt">x</span>'
            '<span class="chap-name">Ch. 77</span></a>'
            '<div class="chap-card-right">'
            '<span class="chap-time">1mo ago</span></div></div>'
            '<div class="asura-chap-card " data-index="1">'
            '<a href="https://cocomic.co/manga/m/s/chapter-1/"'
            ' class="chap-card-left">'
            '<span class="chap-bolt">x</span>'
            '<span class="chap-name">Ch. 1</span></a>'
            '<div class="chap-card-right">'
            '<span class="chap-time">1y ago</span></div></div>'
            '<div class="asura-chap-card " data-index="0">'
            '<a href="https://cocomic.co/manga/m/s/notice-/"'
            ' class="chap-card-left">'
            '<span class="chap-name">notice.</span></a>'
            '<div class="chap-card-right">'
            '<span class="chap-time">9mo ago</span></div></div>'
        )
        root = lib.parse_html(static)
        nodes = lib.select(root, ".asura-chap-card")
        self.assertEqual(len(nodes), 3)
        id_spec = {"selector": "a.chap-card-left", "attribute": "href",
                   "regex": "/manga/([^?#]+?)/?$"}
        self.assertEqual(lib.field_value(nodes[0], id_spec),
                         "m/s/chapter-77")
        self.assertEqual(lib.field_value(nodes[2], id_spec),
                         "m/s/notice-")
        self.assertEqual(
            lib.field_value(nodes[0], {"transform": "cleanText",
                                       "selector": ".chap-name"}).strip(),
            "Ch. 77")
        self.assertEqual(
            lib.field_value(nodes[1], {"selector": ".chap-time"}).strip(),
            "1y ago")
        # nonexistent slug: no cards, no crash, nothing fabricated
        self.assertEqual(lib.count_items("", ".asura-chap-card"), 0)

    def test_enthunder_genre_taxonomy_mapping(self):
        # Sanitized fixture mirroring the live .mgen block on
        # en-thunderscans.com series pages (novel: 4 links; manga: 3).
        # The links point at /genres/{tag}/ (no tag archive exists), so
        # the explicit mapping is genres with tagType genre; display
        # comes from anchor text, slug/url metadata from href.
        with open("config/en/enthunderscanscom-config.json",
                  encoding="utf-8") as fh:
            fields = json.load(fh)["scraper"]["selectors"]["detail"][
                "fields"]
        self.assertNotIn("tags", fields)
        spec = fields["genres"]
        self.assertEqual(spec["selector"], ".mgen a")
        self.assertEqual(spec["tagType"], "genre")
        self.assertTrue(spec["multi"])
        self.assertTrue(spec["extractTagObjects"])
        fixture = (
            '<span class="mgen">'
            '<a href="https://en-thunderscans.com/genres/action/"'
            ' rel="tag">Action</a> '
            '<a href="https://en-thunderscans.com/genres/fantasy/"'
            ' rel="tag">Fantasy</a> '
            '<a href="https://en-thunderscans.com/genres/harem/"'
            ' rel="tag">Harem</a> '
            '<a href="https://en-thunderscans.com/genres/romance/"'
            ' rel="tag">Romance</a></span>'
        )
        nodes = lib.select(lib.parse_html(fixture), spec["selector"])
        self.assertEqual(len(nodes), 4)
        labels = [n.text().strip() for n in nodes]
        self.assertEqual(labels,
                         ["Action", "Fantasy", "Harem", "Romance"])
        self.assertEqual(len(set(labels)), len(labels))
        slugs = [lib.field_value(n, {"attribute": "href",
                                     "transform": spec["transform"]})
                 for n in nodes]
        self.assertEqual(slugs,
                         ["action", "fantasy", "harem", "romance"])
        urls = [n.attrs.get("href", "") for n in nodes]
        self.assertTrue(all(u.startswith(
            "https://en-thunderscans.com/genres/") for u in urls))

    def test_enthunder_text_chapter_routing(self):
        # Harness-level mirror of the GenericScraperAdapter textChapter gate
        # (ReaderTextChapterRule.tryParse + matches consulted only when
        # images, video, and fallback page are all empty; textPageUrl is the
        # same-origin chapter URL). Sanitized fixtures mirror the verified
        # live shapes: novel chapters carry ts_reader is_novel=true with
        # images[] and no prose HTML, comic chapters carry images, broken
        # comics carry a NO IMAGE YET placeholder with is_novel=false.
        import re as _re
        with open("config/en/enthunderscanscom-config.json",
                  encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.assertEqual(cfg["version"], "1.0.11")
        reader = cfg["scraper"]["selectors"]["reader"]
        self.assertEqual(reader["textChapter"], {"tsReaderFlag": "is_novel"})
        # Genre fix intact: the taxonomy mapping is untouched by this change.
        self.assertEqual(
            cfg["scraper"]["selectors"]["detail"]["fields"]["genres"]
            ["tagType"], "genre")

        flag_grammar = _re.compile(r"\A[A-Za-z][A-Za-z0-9_]*\Z")

        def try_parse(raw):
            # Mirrors ReaderTextChapterRule.tryParse bounds exactly.
            if not isinstance(raw, dict) or not raw:
                return None
            selectors = []
            if "selector" in raw and raw["selector"] is not None:
                sel = raw["selector"]
                candidates = [sel] if isinstance(sel, str) else sel
                if not isinstance(candidates, list) or not candidates \
                        or len(candidates) > 4:
                    return None
                for entry in candidates:
                    if not isinstance(entry, str):
                        return None
                    trimmed = entry.strip()
                    if not trimmed or len(trimmed) > 128:
                        return None
                    selectors.append(trimmed)
            flag = None
            if "tsReaderFlag" in raw and raw["tsReaderFlag"] is not None:
                raw_flag = raw["tsReaderFlag"]
                if not isinstance(raw_flag, str):
                    return None
                trimmed = raw_flag.strip()
                if not trimmed or len(trimmed) > 64 \
                        or not flag_grammar.match(trimmed):
                    return None
                flag = trimmed
            if not selectors and flag is None:
                return None
            return {"selectors": selectors, "tsReaderFlag": flag}

        def matches(rule, root, ts_data):
            # Mirrors ReaderTextChapterRule.matches: structured flag first,
            # then selector-with-non-empty-text. No guessing from title,
            # source id, or domain.
            flag = rule["tsReaderFlag"]
            if flag is not None and isinstance(ts_data, dict) \
                    and ts_data.get(flag) is True:
                return True
            for sel in rule["selectors"]:
                for node in lib.select(root, sel):
                    if node.text().strip():
                        return True
            return False

        def route(html, chapter_url):
            root = lib.parse_html(html)
            match = _re.search(reader["tsReaderRegex"], html, _re.DOTALL)
            ts_data = json.loads(match.group(1)) if match else None
            images = [n.attrs.get("src", "") for n in
                      lib.select(root, reader["images"]["selector"])]
            images = [u for u in images if u]
            if images or "<video" in html:
                return ("native", images or None)
            rule = try_parse(reader.get("textChapter"))
            if rule is not None and matches(rule, root, ts_data):
                if chapter_url.startswith(cfg["baseUrl"] + "/"):
                    return ("text", chapter_url)
            return ("empty", None)

        novel = (
            '<div id="readerarea" class="rdminimal"></div>'
            '<script>ts_reader.run({"is_novel":true,'
            '"prevUrl":"https://en-thunderscans.com/comics/s/ch-1/",'
            '"nextUrl":"https://en-thunderscans.com/comics/s/ch-3/",'
            '"sources":[{"source":"Server 1","images":[]}]});</script>'
        )
        comic = (
            '<div id="readerarea" class="rdminimal">'
            '<img src="https://cdn.en-thunderscans.com/ch1/001.jpg">'
            '<img src="https://cdn.en-thunderscans.com/ch1/002.jpg">'
            "</div>"
            '<script>ts_reader.run({"is_novel":false,'
            '"sources":[{"source":"Server 1",'
            '"images":["https://cdn.en-thunderscans.com/ch1/001.jpg",'
            '"https://cdn.en-thunderscans.com/ch1/002.jpg"]}]});</script>'
        )
        broken = (
            '<div id="readerarea" class="rdminimal">NO IMAGE YET</div>'
            '<script>ts_reader.run({"is_novel":false,'
            '"sources":[{"source":"Server 1","images":[]}]});</script>'
        )
        video = (
            '<div id="readerarea" class="rdminimal"></div>'
            '<video><source src="https://cdn.en-thunderscans.com/s/x.m3u8">'
            "</video>"
            '<script>ts_reader.run({"is_novel":true,'
            '"sources":[{"source":"Server 1","images":[]}]});</script>'
        )
        novel_url = "https://en-thunderscans.com/comics/s/ch-2/"
        comic_url = "https://en-thunderscans.com/comics/s/ch-1/"
        # Positive: text-only novel chapter routes to textPageUrl.
        self.assertEqual(route(novel, novel_url), ("text", novel_url))
        # Negatives: comic chapters stay on the image reader, broken and
        # video chapters never route to text (video wins even with the
        # novel flag set, since the gate runs before the text rule).
        kind, payload = route(comic, comic_url)
        self.assertEqual(kind, "native")
        self.assertEqual(payload,
                         ["https://cdn.en-thunderscans.com/ch1/001.jpg",
                          "https://cdn.en-thunderscans.com/ch1/002.jpg"])
        self.assertEqual(
            route(broken, "https://en-thunderscans.com/comics/s/bad/"),
            ("empty", None))
        kind, payload = route(
            video, "https://en-thunderscans.com/comics/s/vid/")
        self.assertEqual(kind, "native")
        self.assertIsNone(payload)
        # Mixed series on the same config: per-chapter routing.
        self.assertEqual(route(comic, comic_url)[0], "native")
        self.assertEqual(route(novel, novel_url), ("text", novel_url))
        # Fail closed: missing or malformed marker leaves the novel shape
        # unrouted, mirroring tryParse returning null.
        for bad in (None, "novel", 42, {}, {"selector": ""},
                    {"selector": []}, {"tsReaderFlag": "is-novel"}):
            self.assertIsNone(try_parse(bad), "failed closed for %r" % (bad,))

    def test_ts_theme_bsx_cover_fallback(self):
        # Sanitized fixture: mixed thumbnail classes as served live
        # (ts-post-image vs wp-post-image vs classless). Scoped .bsx img
        # covers all cards in order with absolute src.
        fixture = (
            '<div class="bsx"><img class="ts-post-image"'
            ' src="https://violetmanga.com/u/a.jpg"></div>'
            '<div class="bsx"><img class="wp-post-image"'
            ' src="https://violetmanga.com/u/b.jpg"></div>'
            '<div class="bsx"><img src="https://en-thunderscans.com/u/c.webp"></div>'
        )
        self.assertEqual(lib.count_items(fixture, "img.ts-post-image"), 1)
        root = lib.parse_html(fixture)
        nodes = lib.select(root, ".bsx img")
        self.assertEqual([n.attrs.get("src", "") for n in nodes],
                         ["https://violetmanga.com/u/a.jpg",
                          "https://violetmanga.com/u/b.jpg",
                          "https://en-thunderscans.com/u/c.webp"])

    def test_manga18x_ajax_chapters_shape(self):
        # Sanitized fixture mirroring the live ajax/chapters/ payload:
        # li.wp-manga-chapter rows, newest first, raw-suffixed titles kept.
        fixture = (
            '<ul><li class="wp-manga-chapter">'
            '<a href="https://manga18x.net/manga/s/chapter-90-raw/">'
            'Chapter 90 raw</a></li>'
            '<li class="wp-manga-chapter">'
            '<a href="https://manga18x.net/manga/s/chapter-1/">'
            'Chapter 1</a></li></ul>'
        )
        self.assertEqual(lib.count_items(fixture, ".list-chapter li"), 0)
        nodes = lib.select(lib.parse_html(fixture), "li.wp-manga-chapter")
        self.assertEqual(len(nodes), 2)
        self.assertEqual(
            lib.field_value(nodes[0], {"selector": "a", "attribute": "href"}),
            "https://manga18x.net/manga/s/chapter-90-raw/")
        self.assertEqual(
            lib.field_value(nodes[0], {"transform": "cleanText",
                                       "selector": "a"}).strip(),
            "Chapter 90 raw")
        self.assertEqual(
            lib.field_value(nodes[1], {"transform": "cleanText",
                                       "selector": "a"}).strip(),
            "Chapter 1")

    def test_preloaded_script_reader_pairing(self):
        # Sanitized fixtures mirroring live Madara chapter pages
        # (decadence: 29 URLs incl. recruitment tail; lh: 16 jpgs).
        # The DOM fallback yields exactly 1 image (the reported bug, and the
        # honest older-parser behavior); scriptJson carries the full list
        # for the new parser. Array-of-strings, so no url key is set.
        import re as _re
        fixture = (
            '<div class="reading-content">'
            '<img class="wp-manga-chapter-img"'
            ' src="https://reader.decadencescans.com/u/p001.png"></div>'
            '<script id="chapter_preloaded_images">'
            'var chapter_preloaded_images = ['
            '"https:\\/\\/reader.decadencescans.com\\/u\\/p001.png",'
            '"https:\\/\\/reader.decadencescans.com\\/u\\/p002.png",'
            '"https:\\/\\/reader.decadencescans.com\\/u\\/pRecruitment.png"];'
            "</script>"
        )
        script_body = ('var chapter_preloaded_images = ['
                       '"https:\\/\\/reader.decadencescans.com\\/u\\/p001.png",'
                       '"https:\\/\\/reader.decadencescans.com\\/u\\/p002.png",'
                       '"https:\\/\\/reader.decadencescans.com\\/u\\/pRecruitment.png"];')
        for cfg_path in ("config/en/readerdecadencescanscom-config.json",
                         "config/en/lhtranslation-config.json"):
            with open(cfg_path, encoding="utf-8") as fh:
                images = json.load(fh)["scraper"]["selectors"]["reader"]["images"]
            # pairing shape matches the hentaikun precedent exactly
            self.assertEqual(images.get("scriptJson"),
                             {"id": "chapter_preloaded_images", "items": ""})
            self.assertNotIn("url", images.get("scriptJson", {}))
            self.assertIn("selector", images)
            self.assertIn("attribute", images)
            # DOM fallback: exactly the 1 reported image
            self.assertEqual(lib.count_items(fixture, images["selector"]), 1)
            # script node present with the paired id; ordered array provable
            # from the raw body (repo parser drops <script> text)
            nodes = lib.select(lib.parse_html(fixture),
                                "script#chapter_preloaded_images")
            self.assertEqual(len(nodes), 1)
            m = _re.search(r"chapter_preloaded_images\s*=\s*\[(.*?)\];",
                            script_body)
            self.assertIsNotNone(m)
            urls = _re.findall(r"https?:(?:\\.|[^\"\\])+?\.(?:png|jpe?g|webp)",
                               m.group(1))
            self.assertEqual(len(urls), 3)
            self.assertTrue(urls[0].endswith("p001.png"))
            self.assertTrue(urls[-1].endswith("pRecruitment.png"))

    def test_ajax_chapter_id_shapes(self):
        # Decadence volume-style ids and lh split-decimal ids both pass
        # their config id regex untouched (no merging).
        import re as _re
        cases = [
            ("config/en/readerdecadencescanscom-config.json",
             "https://reader.decadencescans.com/manga/ashi-girl/volume-10/68th-battle/",
             "ashi-girl/volume-10/68th-battle/"),
            ("config/en/lhtranslation-config.json",
             "https://lhtranslation.net/manga/genjitsushugi-yuusha-no-oukoku-saikenki/chapter-80-1/",
             "genjitsushugi-yuusha-no-oukoku-saikenki/chapter-80-1/"),
        ]
        for cfg_path, href, expected in cases:
            with open(cfg_path, encoding="utf-8") as fh:
                regex = json.load(fh)["scraper"]["selectors"]["detail"]["chapters"]["fields"]["id"]["regex"]
            m = _re.search(regex, href)
            self.assertIsNotNone(m, cfg_path)
            self.assertEqual(m.group(1) if m.groups() else m.group(0), expected)

    def test_manhwatoon_mt_card_listing(self):
        # Sanitized fixture mirroring live www.manhwatoon.com cards.
        fixture = (
            '<article class="mt-card"><a class="mt-cover"'
            ' href="https://www.manhwatoon.com/manhwa/demo-one/">'
            '<img src="https://cdn.manhwatoon.com/demo-one-1.webp"></a>'
            '<div class="mt-card-info"><h3>'
            '<a href="https://www.manhwatoon.com/manhwa/demo-one/">Demo One</a>'
            "</h3></div></article>"
            '<article class="mt-card"><a class="mt-cover"'
            ' href="https://www.manhwatoon.com/manhwa/demo-two/">'
            '<img src="https://cdn.manhwatoon.com/demo-two-2.webp"></a>'
            '<div class="mt-card-info"><h3>'
            '<a href="https://www.manhwatoon.com/manhwa/demo-two/">Demo Two</a>'
            "</h3></div></article>"
            '<a class="next page-numbers"'
            ' href="https://www.manhwatoon.com/manhwa/page/2/">Next</a>'
        )
        self.assertEqual(lib.count_items(fixture, ".page-item-detail"), 0)
        self.assertEqual(
            lib.count_items(fixture, ".row.c-tabs-item__content"), 0)
        nodes = lib.select(lib.parse_html(fixture), "article.mt-card")
        self.assertEqual(len(nodes), 2)
        self.assertEqual(
            lib.field_value(nodes[0], {"selector": "a.mt-cover[href*='/manhwa/']",
                                       "attribute": "href",
                                       "transform": "slug"}),
            "demo-one")
        self.assertEqual(
            lib.field_value(nodes[1], {"transform": "cleanText",
                                       "selector": ".mt-card-info h3 a"}),
            "Demo Two")
        covers = [lib.field_value(n, {"selector": "a.mt-cover img",
                                       "attribute": "src"}) for n in nodes]
        self.assertTrue(all(u.startswith("https://cdn.manhwatoon.com/")
                            for u in covers))
        nxt = lib.select(lib.parse_html(fixture), "a.next.page-numbers")
        self.assertEqual(len(nxt), 1)
        self.assertIn("/page/2/", nxt[0].attrs.get("href", ""))

    def test_hentaizap_gallery_thumbs(self):
        # Sanitized fixture mirroring live hentaizap gallery pages.
        fixture = (
            '<img class="hz-gallery-thumb__img"'
            ' src="https://m11.hentaizap.com/033/4png98qzwt/1t.jpg">'
            '<img class="hz-gallery-thumb__img"'
            ' src="https://m11.hentaizap.com/033/4png98qzwt/2t.jpg">'
            '<p class="hz-gallery-pages">Pages: 107</p>'
        )
        self.assertEqual(
            lib.count_items(fixture, ".hz-gallery-card__media img"), 0)
        nodes = lib.select(lib.parse_html(fixture), "img.hz-gallery-thumb__img")
        self.assertEqual(len(nodes), 2)
        import re as _re
        with open("config/en/hentaizap-config.json", encoding="utf-8") as fh:
            reader = json.load(fh)["scraper"]["selectors"]["reader"]
        m = _re.search(reader["cdnPathRegex"],
                       nodes[0].attrs.get("src", ""))
        self.assertEqual(m.groups(), ("m11.hentaizap.com", "033/4png98qzwt"))

    def test_hentaimoon_reader_primary_pin(self):
        # Sanitized fixtures mirroring the live #tab_video_info shape:
        # an ad anchor carrying data-attach-session with get_file in its
        # path sits FIRST, before the real primary file links and the
        # player progress/duration decoys (no adult content anywhere).
        with open("config/en/hentaimoon-config.json", encoding="utf-8") as fh:
            cfg = json.load(fh)
        video = cfg["scraper"]["selectors"]["reader"]["video"]
        self.assertEqual(video["container"], "#tab_video_info")
        self.assertEqual(video["attribute"], "href")
        approved = ("hentai-moon.com", "cloudnet.hentai-moon.com")
        self.assertEqual(tuple(video["allowedHosts"]), approved)
        self.assertEqual(tuple(cfg["network"]["allowedHosts"]), approved)
        old_selector = 'a[data-attach-session][href*="get_file"]'
        info = (
            '<div id="tab_video_info">'
            '<a data-attach-session'
            ' href="https://deductgreedyheadroom.com/click/get_file/aff-9">'
            "ad</a>"
            '<div class="fp-progress"><div class="fp-bar"></div></div>'
            '<span class="fp-duration">12:34</span>'
            '<a href="https://hentai-moon.com/videos/123/slug/">more</a>'
            '<a data-attach-session'
            ' href="https://cloudnet.hentai-moon.com/get_file/vid-abc123">'
            "primary</a>"
            '<a data-attach-session'
            ' href="https://hentai-moon.com/get_file/vid-def456?t=7">'
            "mirror</a></div>"
        )
        root = lib.parse_html(info)
        scope = lib.select(root, video["container"])
        self.assertEqual(len(scope), 1)
        # RED: the loose v1.0.3 selector picks the ad as first candidate.
        old_hits = [n.attrs.get("href", "") for n in
                    lib.select(scope[0], old_selector)]
        self.assertTrue(old_hits)
        self.assertIn("deductgreedyheadroom.com", old_hits[0])
        # GREEN: the pinned selector starts at the real primary and only
        # ever yields the two approved hosts under /get_file/.
        hits = [n.attrs.get("href", "") for n in
                lib.select(scope[0], video["selector"])]
        self.assertEqual(
            hits,
            ["https://cloudnet.hentai-moon.com/get_file/vid-abc123",
             "https://hentai-moon.com/get_file/vid-def456?t=7"])
        import urllib.parse as _u
        for url in hits:
            host = _u.urlparse(url).hostname or ""
            self.assertIn(host, approved)
            self.assertTrue(_u.urlparse(url).path.startswith("/get_file/"))
        # Ad-only page: nothing matches, scoped or page-wide, so the
        # fallbackToPage path cannot reintroduce the ad either.
        ad_only = (
            '<div id="tab_video_info">'
            '<a data-attach-session'
            ' href="https://deductgreedyheadroom.com/click/get_file/aff-9">'
            "ad</a>"
            '<span class="fp-duration">00:15</span></div>'
        )
        ad_root = lib.parse_html(ad_only)
        ad_scope = lib.select(ad_root, video["container"])
        self.assertEqual(len(ad_scope), 1)
        self.assertEqual(lib.select(ad_scope[0], video["selector"]), [])
        self.assertEqual(lib.select(ad_root, video["selector"]), [])
        # A valid short primary on an approved host is still allowed,
        # while untrusted and lookalike URLs are rejected.
        short = (
            '<div id="tab_video_info"><a data-attach-session'
            ' href="https://hentai-moon.com/get_file/x">s</a></div>'
        )
        short_scope = lib.select(lib.parse_html(short), video["container"])
        self.assertEqual(
            [n.attrs.get("href", "") for n in
             lib.select(short_scope[0], video["selector"])],
            ["https://hentai-moon.com/get_file/x"])
        for bad in ("https://hentai-moon.com.evil.test/get_file/x",
                    "https://evil.test/get_file/x",
                    "https://hentai-moon.com/ads/get_file/x",
                    "https://hentai-moon.com/watch/x",
                    "https://cloudnet.hentai-moon.com.evil.test/get_file/x"):
            fixture = (
                '<div id="tab_video_info"><a data-attach-session href="%s">'
                "x</a></div>" % bad
            )
            scope = lib.select(lib.parse_html(fixture), video["container"])
            self.assertEqual(lib.select(scope[0], video["selector"]), [],
                             bad)

    def test_komikcast_host_consistency(self):
        # Every domain-derived URL in the config must agree with baseUrl.
        with open("config/id/komikcast-config.json", encoding="utf-8") as fh:
            cfg = json.load(fh)
        base = cfg["baseUrl"]
        self.assertEqual(base, "https://14.voratoon.com")
        self.assertIn(base, cfg["network"]["headers"]["Referer"])
        self.assertIn(base, cfg["network"]["imageHeaders"]["Referer"])
        for key in ("baseUrl",):
            self.assertNotIn("13.voratoon.com", cfg[key])

    def test_hentaicosplay_image_list(self):
        # Sanitized fixture: ad divs break the old adjacent chain, while
        # #image-list > li scopes exactly the content cards.
        fixture = (
            '<div id="center"><div id="top_ad">ad</div>'
            '<div id="display_area_image"><div id="other">x</div>'
            '<ul id="image-list">'
            '<li><div class="image-list-item-image">'
            '<a href="https://hentai-cosplay-xxx.com/image/demo-one/">'
            '<img src="https://hentai-cosplay-xxx.com/u/one.jpg"></a></div>'
            '<div class="image-list-item-title">'
            '<a href="https://hentai-cosplay-xxx.com/image/demo-one/">'
            "Demo One</a></div></li>"
            '<li><div class="image-list-item-image">'
            '<a href="https://hentai-cosplay-xxx.com/image/demo-two/">'
            '<img src="https://hentai-cosplay-xxx.com/u/two.jpg"></a></div>'
            '<div class="image-list-item-title">'
            '<a href="https://hentai-cosplay-xxx.com/image/demo-two/">'
            "Demo Two</a></div></li>"
            "</ul></div></div>"
        )
        old = ("#center > #top_ad + #post_list_title "
               "+ #display_area_image > #image-list > li")
        self.assertEqual(lib.count_items(fixture, old), 0)
        nodes = lib.select(lib.parse_html(fixture), "#image-list > li")
        self.assertEqual(len(nodes), 2)
        self.assertEqual(
            lib.field_value(nodes[0], {"selector": ".image-list-item-title a[href*='/image/']",
                                       "attribute": "href",
                                       "transform": "slug"}),
            "demo-one")
        self.assertEqual(
            lib.field_value(nodes[1], {"transform": "cleanText",
                                       "selector": ".image-list-item-title a"}),
            "Demo Two")
        covers = [lib.field_value(n, {"selector": ".image-list-item-image img",
                                       "attribute": "src"}) for n in nodes]
        self.assertTrue(all(u.startswith("https://hentai-cosplay-xxx.com/u/")
                            for u in covers))

    def test_quote_url_encodes_non_ascii(self):
        # Rawbaka Japanese slugs crashed urllib with UnicodeEncodeError.
        raw = ("https://rawbaka.site/manga/\u30ef\u30f3\u30d4\u30fc\u30b9"
               "raw-free/?chapter=1202")
        quoted = lib.quote_url(raw)
        quoted.encode("ascii")
        self.assertIn("/manga/%E3%83%AF", quoted)
        self.assertTrue(quoted.endswith("?chapter=1202"))
        # already-encoded and pure-ascii URLs pass through unchanged
        ascii_url = "https://example.com/a/b?x=1&y=2"
        self.assertEqual(lib.quote_url(ascii_url), ascii_url)

    def test_hentainexus_gallery_extraction(self):
        # Sanitized fixture mirroring live hentainexus home/detail shape.
        # Covers carry the .thumb.jpg pattern that ImageUrlTransformPlugin
        # consumes engine-side; page count and detail fields resolve here.
        home = (
            '<div class="columns is-multiline is-mobile">'
            '<div class="column"><div class="card-header-title">'
            '<a href="/view/22589/">Demo Title</a></div>'
            '<a href="/view/22589/"><img'
            ' src="https://images.hentainexus.com/v2/abc/001.png.thumb.jpg">'
            "</a></div></div>"
            '<nav class="pagination"><a class="pagination-link"'
            ' href="/page/2">2</a><a class="pagination-next"'
            ' href="/page/2">Next</a></nav>'
        )
        nodes = lib.select(lib.parse_html(home),
                            ".columns.is-multiline.is-mobile > .column")
        self.assertEqual(len(nodes), 1)
        self.assertEqual(
            lib.field_value(nodes[0], {"selector": "a",
                                       "attribute": "href",
                                       "regex": "/view/([0-9]+)"}),
            "22589")
        cover = lib.field_value(nodes[0], {"selector": "img",
                                            "attribute": "src"})
        self.assertTrue(cover.endswith(".thumb.jpg"))
        self.assertEqual(lib.count_items(home, "nav.pagination a.pagination-next"), 1)

    def test_sektedoujin_public_api_shapes(self):
        # Sanitized fixtures mirroring the site's own public JSON API
        # (same endpoints its SPA calls): latest/search/series/read.
        latest = {"items": [{"slug": "s1", "title": "S1",
                             "cover_image": "/uploads/c1.jpg"}],
                  "total": 5056, "page": 1}
        self.assertEqual(len(latest["items"]), 1)
        self.assertEqual(latest["total"], 5056)
        read = {"chapter": {"chapter_number": "45",
                            "images": ["https://cdn/x/1.jpg",
                                       "https://cdn/x/2.jpg"]},
                "prevChapter": "44", "nextChapter": None}
        self.assertEqual(len(read["chapter"]["images"]), 2)
        self.assertEqual(read["prevChapter"], "44")
        self.assertIsNone(read["nextChapter"])

    def test_rawbaka_plain_vs_protected_reader(self):
        # Newer chapters hide images behind encrypted mr-page tokens
        # (client-side restoration: engine/JS territory, not plain HTTP).
        protected = ('<div class="reader-images">'
                     '<figure class="mr-page" data-r="5d6d36d4">'
                     "<span>Loading image...</span></figure></div>")
        plain = ('<div class="reader-images">'
                 '<img referrerpolicy="no-referrer"'
                 ' src="https://cdn.rawbaka.site/1onepiece/x/1.jpg">'
                 '<img referrerpolicy="no-referrer"'
                 ' src="https://cdn.rawbaka.site/1onepiece/x/2.jpg"></div>')
        self.assertEqual(lib.count_items(protected, ".reader-images img"), 0)
        self.assertEqual(lib.count_items(plain, ".reader-images img"), 2)
        # nav direction comes from explicit link text, not config order
        nav = ('<nav class="chapter-navigation">'
               '<a class="button" href="/m/?chapter=1196">Prev</a>'
               '<a class="button" href="/m/#chapter-list">List</a>'
               '<a class="button" href="/m/?chapter=1198">Next</a></nav>')
        links = [n.text().strip() for n in
                 lib.select(lib.parse_html(nav),
                             ".chapter-navigation a[href*='?chapter=']")]
        self.assertEqual(links, ["Prev", "Next"])

    def test_sektedoujin_api_mapping(self):
        # Sanitized fixtures mirroring the site's public JSON API
        # (same endpoints its SPA calls). Proves the config mapping against
        # the Generic REST engine contract verified in kuron_generic.
        with open("config/id/sektedoujin-config.json", encoding="utf-8") as fh:
            api = json.load(fh)["api"]
        self.assertTrue(api["enabled"])
        eps = api["endpoints"]
        # URL building mirrors GenericUrlBuilder.resolve + buildSearchUrl.
        home = eps["allGalleries"].replace("{page}", "2")
        self.assertEqual(home, "/api/latest?page=2")
        search = eps["search"].replace("{query}", "solo").replace("{page}", "1")
        self.assertEqual(search, "/api/search?q=solo&page=1")
        detail = eps["detail"].replace("{id}", "solo-farming-in-the-tower")
        self.assertEqual(detail, "/api/series/solo-farming-in-the-tower")
        # List item fields (prefix prepends like FieldSelector.prefix).
        item = {"slug": "s1", "title": "S1",
                "cover_image": "/uploads/c1.jpg", "author": "A",
                "status": "Ongoing"}
        cover = (api["list"]["fields"]["coverUrl"]["prefix"] +
                 item["cover_image"])
        self.assertEqual(cover, "https://sektedoujin.cc/uploads/c1.jpg")
        self.assertEqual(api["list"]["items"], "$.items[*]")
        self.assertEqual(api["list"]["pagination"]["totalPages"],
                         {"path": "$.totalPages"})
        # Inline chapter auto-compose: {slug}/{chapter_number}.
        chapters = [{"chapter_number": "45", "title": "S Ch 45",
                     "published_at": "2026-12-05T21:51:50.930Z"},
                    {"chapter_number": "01 bahasas indonesia",
                     "title": "S Ch 01", "published_at": "2026-12-05T21:51:50.886Z"}]
        ids = ["solo-farming-in-the-tower/" + c["chapter_number"]
               for c in chapters]
        self.assertEqual(ids[0], "solo-farming-in-the-tower/45")
        # Direct-mode split mirrors the engine: first segment is content.
        content, chapter = ids[0].split("/", 1)
        reader = eps["images"].replace("{id}", content).replace(
            "{chapter}", chapter)
        self.assertEqual(reader, "/api/read/solo-farming-in-the-tower/45")
        self.assertEqual(api["images"]["mode"], "direct")
        self.assertEqual(api["images"]["items"], "$.chapter.images[*]")
        # Split chapter numbers carry raw spaces: engine must Uri-encode
        # (Dio Uri.parse rejects them); config cannot transform JSON scalars.
        self.assertIn(" ", ids[1])

    def test_sektedoujin_genre_split_mapping(self):
        # Sanitized fixture mirroring live /api/series/kinjo-tsuma-mida-life
        # (slug-based identifier from normal fixtures, 5 chapters, exact
        # genre string as served). Proves the configured payload path and
        # the bounded split contract the new REST parser implements:
        # harness resolves the path, split expectation documents the
        # parser behavior on the real joined value.
        with open("config/id/sektedoujin-config.json", encoding="utf-8") as fh:
            fields = json.load(fh)["api"]["detail"]["fields"]
        spec = fields["genres"]
        self.assertEqual(spec["selector"], "$.series.genres")
        self.assertEqual(spec["splitDelimiter"], ",")
        self.assertTrue(spec["multi"])
        self.assertTrue(spec["extractTagObjects"])
        self.assertEqual(spec["tagType"], "genre")
        payload = {
            "series": {
                "id": 5072,
                "slug": "kinjo-tsuma-mida-life",
                "title": "Kinjo Tsuma Mida Life",
                "genres": "Adult,Mature,MILF,Romance,Virgin",
            },
            "chapters": [
                {"chapter_number": "5", "title": "Ch 5"},
                {"chapter_number": "3", "title": "Ch 3"},
                {"chapter_number": "1", "title": "Ch 1"},
            ],
        }
        raw = lib.jget(payload, spec["selector"])
        self.assertEqual(raw, "Adult,Mature,MILF,Romance,Virgin")
        # Parser contract: split on the single-char delimiter, trim,
        # drop empties, preserve order.
        items = [p.strip() for p in raw.split(spec["splitDelimiter"])]
        items = [p for p in items if p]
        self.assertEqual(items,
                         ["Adult", "Mature", "MILF", "Romance", "Virgin"])
        # Missing genres stay honestly empty (no fabrication).
        self.assertIsNone(lib.jget({"series": {}}, spec["selector"]))

    def test_reader_target_splits_composite_chapter(self):
        # Engine direct-mode parity: "series/45" must not duplicate the slug.
        cfg = {"api": {"url": "https://sektedoujin.cc"},
               "scraper": {"selectors": {}}}
        kind, url, _ = lib.reader_target(
            dict(cfg, **{"api": {"url": "https://sektedoujin.cc",
                                 "endpoints": {"images": "/api/read/{id}/{chapter}"}}}),
            "solo-farming-in-the-tower",
            "solo-farming-in-the-tower/45")
        self.assertEqual(kind, "api")
        self.assertEqual(url, "https://sektedoujin.cc/api/read/"
                              "solo-farming-in-the-tower/45")
        # Single-token ids keep the old behavior.
        kind, url, _ = lib.reader_target(
            dict(cfg, **{"api": {"url": "https://x.test",
                                 "endpoints": {"images": "/api/read/{id}/{chapter}"}}}),
            "abc", "45")
        self.assertEqual(url, "https://x.test/api/read/abc/45")
    def test_api_inline_first_chapter_id(self):
        import sys
        sys.path.insert(0, "scripts")
        import canary_smoke_runner as smoke
        cfg = {"api": {"detail": {"chapters": {
            "items": "$.chapters[*]",
            "idJoiner": "/",
            "fields": {"id": {"selector": "$.chapter_number"}}}}}}
        payload = {"chapters": [{"chapter_number": "45"},
                                {"chapter_number": "44"}]}
        self.assertEqual(
            smoke.api_inline_first_chapter_id(cfg, payload, "some-series"),
            "some-series/45")
        # Already-prefixed ids pass through untouched.
        payload2 = {"chapters": [{"chapter_number": "some-series/45"}]}
        self.assertEqual(
            smoke.api_inline_first_chapter_id(cfg, payload2, "some-series"),
            "some-series/45")
        self.assertIsNone(smoke.api_inline_first_chapter_id(cfg, {}, "s"))

    def test_rest_home_substitutes_page(self):
        cfg = {
            "source": "demo", "baseUrl": "https://demo.test",
            "api": {"url": "https://demo.test/api",
                    "endpoints": {"latest": "/catalog?page={page}"}},
            "features": {},
        }
        self.assertEqual(lib.home_target(cfg),
                         ("api", "https://demo.test/api/catalog?page=1"))


class HardeningTest(unittest.TestCase):
    def test_http_get_rejects_non_http_scheme(self):
        fetched = lib.http_get("file:///etc/hosts", timeout=1, attempts=1)
        self.assertIsNone(fetched.status)
        self.assertIn("disallowed URL scheme", fetched.error or "")

    def test_decompress_bounded_caps_gzip_bomb(self):
        compressed = gzip.compress(b"A" * 100000)
        out = lib._decompress_bounded(compressed, "gzip", max_bytes=1024)
        self.assertEqual(len(out), 1024)

    def test_default_baseline_is_relative(self):
        self.assertFalse(os.path.isabs(canary_probe.DEFAULT_BASELINE))

    def test_smoke_search_does_not_retry_on_http_403(self):
        class FakeFetcher:
            from_dir = None
            calls = 0

            def get(self, source, route, url, headers, kind="html"):
                self.calls += 1
                return lib.Fetch(status=403, url=url, error="HTTP 403")

        cfg = {
            "source": "demo", "baseUrl": "https://demo.test",
            "features": {"search": True},
            "scraper": {"enabled": True,
                        "urlPatterns": {"search": {"url": "/?s={query}"}},
                        "selectors": {"list": {"container": ".item"}}},
        }
        fetcher = FakeFetcher()
        entry = canary_smoke_runner.run_source(
            "en", "config/en/demo-config.json", cfg, fetcher,
            ["search"], "love", dry_run=False)
        self.assertEqual(entry["routes"]["search"]["status"], "fail")
        self.assertEqual(fetcher.calls, 1)


class ProbeClassificationTest(unittest.TestCase):
    fetcher_cfg = {"timeout": 1, "dry_run": False}

    def test_sample_queries_override_and_hash_fallback(self):
        self.assertEqual(canary_probe.sample_queries("xiutaku"),
                         ["love", "girl"])
        picked = canary_probe.sample_queries("cocomicco")
        self.assertEqual(len(picked), 1)
        self.assertIn(picked[0], lib.search_queries())

    def test_probe_route_without_search_route_is_skipped(self):
        cfg = {"source": "beauty3600000", "baseUrl": "https://3600000.xyz",
               "scraper": {"urlPatterns": {"home": {"url": "/"}}}}
        with mock.patch.object(lib, "http_get") as get:
            record = canary_probe.probe_route(
                cfg, "search", "love", self.fetcher_cfg)
        self.assertTrue(record["skipped"])
        self.assertEqual(record["error"], "no search route in config")
        self.assertIsNone(record["url"])
        get.assert_not_called()

    def test_cloudflare_challenge_is_info_not_critical(self):
        body = ("<title>Just a moment...</title>"
                "<script src='https://challenges.cloudflare.com/x'></script>")
        fetched = lib.Fetch(status=403, body=body.encode(), error="HTTP 403")
        self.assertIn("Cloudflare", canary_probe.classify_block(fetched) or "")
        self.assertIsNone(canary_probe.classify_block(
            lib.Fetch(status=403, body=b"forbidden")))
        cfg = {"source": "ravenscansorg", "baseUrl": "https://ravenscans.org",
               "scraper": {"urlPatterns": {"home": {"url": "/"}}}}
        with mock.patch.object(lib, "http_get", return_value=fetched):
            record = canary_probe.probe_route(
                cfg, "home", "love", self.fetcher_cfg)
        self.assertTrue(record["blocked"])
        entry = {"source": "ravenscansorg", "routes": {
            "home": record, "search": {"route": "search", "skipped": True}}}
        baseline = {"sources": {"ravenscansorg": {"homeStatus": 200}}}
        drifts = canary_probe.detect_drift(entry, baseline, 0.5)
        self.assertEqual([d["severity"] for d in drifts], ["info"])

    def test_search_falls_back_to_second_known_query(self):
        cfg = {"source": "xiutaku", "baseUrl": "https://xiutaku.com",
               "scraper": {"urlPatterns": {
                   "home": {"url": "/"},
                   "search": {"url": "/?search={query}"}}}}
        calls = []

        def fake_probe(_cfg, route, query, _fetcher_cfg, rate_limit=None):
            calls.append((route, query))
            if route == "home":
                return {"route": route, "status_code": 200, "item_count": 20}
            return {"route": route, "status_code": 200,
                    "item_count": 12 if query == "girl" else 0}

        with mock.patch.object(lib, "load_configs", return_value=[
                ("global", "config/global/xiutaku-config.json", cfg)]), \
                mock.patch.object(canary_probe, "probe_route",
                                  side_effect=fake_probe), \
                mock.patch("sys.stdout"):
            self.assertEqual(canary_probe.main(
                ["--source", "xiutaku", "--timeout", "1", "--delay", "0"]), 0)
        self.assertEqual([q for route, q in calls if route == "search"],
                         ["love", "girl"])

    def test_secondary_fetch_shell_is_skipped(self):
        cfg = {"source": "nicomanga", "baseUrl": "https://nicomanga.com",
               "scraper": {"urlPatterns": {"home": {
                   "url": "/manga-list.html",
                   "list": {"container": ".manga-grid .manga-card",
                            "secondaryFetch": {"enabled": True}}}}}}
        fetched = lib.Fetch(status=200, body=b"<html><body></body></html>")
        with mock.patch.object(lib, "http_get", return_value=fetched):
            record = canary_probe.probe_route(
                cfg, "home", "love", self.fetcher_cfg)
        self.assertTrue(record["skipped"])
        self.assertIn("secondaryFetch", record["error"])

class UnresolvedPlaceholderTest(unittest.TestCase):
    def test_sort_placeholder_never_sent(self):
        cfg = {
            "source": "mangafire", "baseUrl": "https://mangafire.to",
            "api": {"url": "https://mangafire.to", "endpoints": {
                "allGalleries": "/api/titles?page={page}&{sort}",
                "search": "/api/titles?page={page}&keyword={query}&{sort}"}},
        }
        kind, reason = lib.home_target(cfg)
        self.assertIsNone(kind)
        self.assertIn("{sort}", reason)
        kind, reason = lib.search_target(cfg, "love")
        self.assertIsNone(kind)
        self.assertIn("{sort}", reason)
        with mock.patch.object(lib, "http_get") as get:
            for route in ("home", "search"):
                record = canary_probe.probe_route(
                    cfg, route, "love", {"timeout": 1, "dry_run": False})
                self.assertTrue(record["skipped"], route)
                self.assertIsNone(record["url"], route)
                self.assertIn("{sort}", record["error"], route)
        get.assert_not_called()

    def test_offset_placeholder_still_resolves(self):
        cfg = {
            "source": "mangadex", "baseUrl": "https://api.mangadex.org",
            "api": {"url": "https://api.mangadex.org", "endpoints": {
                "latest": "/manga?limit=100&offset={offset}",
                "search": "/manga?title={query}&limit=100&offset={offset}"}},
        }
        kind, url = lib.home_target(cfg)
        self.assertEqual(kind, "api")
        self.assertNotIn("{", url)
        self.assertIn("offset=0", url)
        kind, url = lib.search_target(cfg, "naruto")
        self.assertEqual(kind, "api")
        self.assertNotIn("{", url)
        self.assertIn("naruto", url)

    def test_unresolved_helper_dedups_in_order(self):
        self.assertEqual(lib.unresolved_placeholders(
            "https://x.test/a?page={page}&{sort}&x={sort}"), ["page", "sort"])
        self.assertEqual(lib.unresolved_placeholders("https://x.test/a"), [])
        self.assertEqual(lib.unresolved_placeholders(None), [])


class CoverageNoteTest(unittest.TestCase):
    def test_hitomi_shell_only(self):
        notes = lib.coverage_notes({"source": "hitomi",
                                    "hitomiProtocol": {"enabled": True}})
        self.assertEqual(len(notes), 1)
        self.assertIn("Nozomi", notes[0])
        self.assertIn("shell", notes[0])

    def test_mangafire_special_adapter_and_token_gate(self):
        notes = lib.coverage_notes({
            "source": "mangafire", "requiresSpecialAdapter": True,
            "network": {"requiresBypass": True,
                        "initializationScript": "(function(){})",
                        "auth": {"enabled": True, "authType": "vrf"}}})
        self.assertEqual(len(notes), 3)
        joined = " ".join(notes)
        self.assertIn("requiresSpecialAdapter", joined)
        self.assertIn("vrf", joined)
        self.assertIn("initializationScript", joined)

    def test_comix_browser_backed(self):
        notes = lib.coverage_notes({
            "source": "comix",
            "network": {"requiresBypass": True},
            "webviewSelectors": {"reader": {"pageContainer": ".rpage-page"}}})
        self.assertEqual(len(notes), 1)
        self.assertIn("webviewSelectors", notes[0])

    def test_plain_config_has_no_notes(self):
        notes = lib.coverage_notes({
            "source": "demo", "baseUrl": "https://demo.test",
            "scraper": {"urlPatterns": {"home": {"url": "/"}}}})
        self.assertEqual(notes, [])

    def test_markdown_reports_coverage_section(self):
        report = {"generatedAt": "t", "mode": "live", "seed": 0,
                  "baselinePath": None,
                  "totals": {"sources": 1, "ok": 0, "critical": 0,
                             "warning": 0, "info": 0, "skipped": 1},
                  "sources": [{"source": "hitomi", "drifts": [],
                               "coverage": ["shell-only: Nozomi note"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "canary.md")
            canary_probe.write_markdown(path, report)
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        self.assertIn("## Adapter coverage", text)
        self.assertIn("`hitomi`", text)
        self.assertIn("Nozomi", text)

    def test_markdown_omits_coverage_section_when_equivalent(self):
        report = {"generatedAt": "t", "mode": "live", "seed": 0,
                  "baselinePath": None,
                  "totals": {"sources": 1, "ok": 1, "critical": 0,
                             "warning": 0, "info": 0, "skipped": 0},
                  "sources": [{"source": "demo", "drifts": []}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "canary.md")
            canary_probe.write_markdown(path, report)
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        self.assertNotIn("## Adapter coverage", text)


class SignalPreservationTest(unittest.TestCase):
    fetcher_cfg = {"timeout": 1, "dry_run": False}

    def test_challenge_wording_claims_no_causality(self):
        body = ("<title>Just a moment...</title>"
                "<script src='https://challenges.cloudflare.com/x'></script>")
        fetched = lib.Fetch(status=503, body=body.encode(), error="HTTP 503")
        reason = canary_probe.classify_block(fetched)
        self.assertIn("Cloudflare", reason)
        self.assertIn("503", reason)
        for banned in ("CI-IP", "CI IP", "datacenter", "IP block"):
            self.assertNotIn(banned, reason)

    def test_plain_403_without_markers_stays_critical(self):
        self.assertIsNone(canary_probe.classify_block(
            lib.Fetch(status=403, body=b"forbidden")))
        entry = {"source": "demo", "routes": {
            "home": {"route": "home", "status_code": 403,
                     "item_count": None, "error": "HTTP 403"},
            "search": {"route": "search", "skipped": True}}}
        drifts = canary_probe.detect_drift(
            entry, {"sources": {"demo": {"homeStatus": 200}}}, 0.5)
        self.assertEqual([(d["route"], d["severity"]) for d in drifts],
                         [("home", "critical")])

    def test_tls_error_preserved_verbatim_as_critical(self):
        err = ("<urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] "
               "certificate verify failed>")
        with mock.patch.object(lib, "http_get",
                               return_value=lib.Fetch(url="https://x.test/",
                                                      error=err)):
            record = canary_probe.probe_route(
                {"source": "demo", "baseUrl": "https://demo.test",
                 "scraper": {"urlPatterns": {"home": {"url": "/"}}}},
                "home", "love", self.fetcher_cfg)
        self.assertEqual(record["error"], err)
        self.assertIsNone(record["status_code"])
        self.assertIsNone(canary_probe.classify_block(
            lib.Fetch(url="https://x.test/", error=err)))
        entry = {"source": "demo", "routes": {
            "home": record,
            "search": {"route": "search", "skipped": True}}}
        drifts = canary_probe.detect_drift(entry, None, 0.5)
        self.assertEqual(len(drifts), 1)
        self.assertEqual(drifts[0]["severity"], "critical")
        self.assertIn("CERTIFICATE_VERIFY_FAILED", drifts[0]["detail"])


class HealthyTotalsTest(unittest.TestCase):
    def test_unparseable_200_is_critical_without_baseline(self):
        entry = {"source": "demo", "routes": {
            "home": {"route": "home", "status_code": 200,
                     "item_count": None, "error": "response is not JSON"},
            "search": {"route": "search", "skipped": True}}}
        drifts = canary_probe.detect_drift(entry, None, 0.5)
        self.assertEqual([(d["route"], d["severity"]) for d in drifts],
                         [("home", "critical")])
        self.assertIn("unparseable", drifts[0]["detail"])

    def test_unparseable_never_seeds_baseline(self):
        report = {"generatedAt": "t", "sources": [{
            "source": "demo",
            "routes": {
                "home": {"route": "home", "status_code": 200,
                         "item_count": None,
                         "error": "config has no list container"},
                "search": {"route": "search", "skipped": True}}}]}
        baseline = canary_probe.merge_baseline(None, report)
        self.assertNotIn("demo", baseline["sources"])

    def test_all_skipped_entry_counts_skipped_not_ok(self):
        rows = [
            ("en", "config/en/a-config.json",
             {"source": "a", "baseUrl": "https://a.test"}),
            ("en", "config/en/b-config.json",
             {"source": "b", "baseUrl": "https://b.test"}),
        ]

        def fake_probe(cfg, route, query, _fetcher_cfg, rate_limit=None):
            if cfg["source"] == "a":
                return {"route": route, "status_code": None,
                        "item_count": None, "url": None, "engine": None,
                        "skipped": True, "error": "no search route in config"}
            return {"route": route, "status_code": 200, "item_count": 12,
                    "url": "https://b.test/", "engine": "html", "error": None}

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(lib, "load_configs", return_value=rows), \
                mock.patch.object(canary_probe, "probe_route",
                                  side_effect=fake_probe), \
                mock.patch("sys.stdout"):
            out = os.path.join(tmp, "report.json")
            self.assertEqual(canary_probe.main(
                ["--source", "a", "--source", "b",
                 "--timeout", "1", "--delay", "0", "--output", out]), 0)
            with open(out, encoding="utf-8") as fh:
                report = json.load(fh)
        self.assertEqual(report["totals"]["ok"], 1)
        self.assertEqual(report["totals"]["skipped"], 1)
        by_source = {e["source"]: e for e in report["sources"]}
        self.assertEqual(by_source["a"].get("skipped"), "all routes skipped")
        self.assertNotIn("skipped", by_source["b"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
