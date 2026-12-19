"""Unit tests for RapidFetch core helpers and history handling.

These tests use only the standard library and never create a Tk window.
"""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import app  # noqa: E402


class NormalizeUserUrlTests(unittest.TestCase):
    def test_adds_https_to_bare_host_and_path(self):
        self.assertEqual(
            app.normalize_user_url("example.com/files/archive.zip"),
            "https://example.com/files/archive.zip",
        )
        self.assertEqual(
            app.normalize_user_url("example.com:8080/file"),
            "https://example.com:8080/file",
        )

    def test_protocol_relative_url_uses_https(self):
        self.assertEqual(
            app.normalize_user_url("//cdn.example.com/file.bin"),
            "https://cdn.example.com/file.bin",
        )

    def test_keeps_http_and_https_and_strips_outer_whitespace(self):
        self.assertEqual(
            app.normalize_user_url("  http://example.com/a?b=1  "),
            "http://example.com/a?b=1",
        )
        self.assertEqual(
            app.normalize_user_url("https://example.com/a#part"),
            "https://example.com/a#part",
        )
        self.assertEqual(
            app.normalize_user_url("HTTPS://Example.COM/Path"),
            "HTTPS://Example.COM/Path",
        )

    def test_empty_input_raises_download_error(self):
        for raw in ("", "   ", "\t\n", None):
            with self.subTest(raw=raw):
                with self.assertRaises(app.DownloadError):
                    app.normalize_user_url(raw)

    def test_rejects_non_http_schemes(self):
        rejected = (
            "ftp://example.com/file",
            "ftps://example.com/file",
            "sftp://example.com/file",
            "file:///etc/passwd",
            "file:/etc/passwd",
            "mailto:user@example.com",
            "javascript:alert(1)",
            "data:text/plain;base64,SGVsbG8=",
            "tel:+15551234567",
            "about:blank",
            "blob:https://example.com/id",
            "gopher://example.com/1",
            "ws://example.com/socket",
            "wss://example.com/socket",
            "chrome://settings",
            "view-source:https://example.com/",
        )
        for raw in rejected:
            with self.subTest(raw=raw):
                with self.assertRaises(app.FatalDownloadError):
                    app.normalize_user_url(raw)

    def test_rejects_whitespace_and_control_characters(self):
        for raw in (
            "https://example.com/a b",
            "https://example.com/a\nb",
            "https://example.com/a\x00b",
            "https://example.com/a\x7fb",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(app.FatalDownloadError):
                    app.normalize_user_url(raw)

    def test_rejects_missing_hostname_and_invalid_port(self):
        for raw in ("https://", "http:///path", "https://example.com:notaport/"):
            with self.subTest(raw=raw):
                with self.assertRaises(app.FatalDownloadError):
                    app.normalize_user_url(raw)

    def test_validate_http_url_rejects_non_strings(self):
        for raw in (None, 123, b"https://example.com/"):
            with self.subTest(raw=raw):
                with self.assertRaises(app.FatalDownloadError):
                    app.validate_http_url(raw)


class SanitizeFilenameTests(unittest.TestCase):
    def test_strips_unix_and_windows_path_traversal(self):
        self.assertEqual(app.sanitize_filename("../../etc/passwd"), "passwd")
        self.assertEqual(app.sanitize_filename("/var/tmp/report.pdf"), "report.pdf")
        self.assertEqual(
            app.sanitize_filename("..\\..\\Windows\\System32\\cmd.exe"),
            "cmd.exe",
        )
        self.assertEqual(app.sanitize_filename("dir/sub/file.txt"), "file.txt")
        self.assertEqual(app.sanitize_filename("dir/sub/"), "download")
        self.assertEqual(app.sanitize_filename(".."), "download")
        self.assertEqual(app.sanitize_filename("../.."), "download")

    def test_strips_control_characters(self):
        self.assertEqual(app.sanitize_filename("bad\x00name\n\r\t.txt"), "badname.txt")
        self.assertEqual(app.sanitize_filename("bell\x07del\x7f.txt"), "belldel.txt")
        self.assertEqual(
            app.sanitize_filename("\x01\x02\x03", fallback="fallback.bin"),
            "fallback.bin",
        )

    def test_replaces_illegal_characters(self):
        self.assertEqual(app.sanitize_filename('a:b*c?d"e<f>g|h'), "a_b_c_d_e_f_g_h")
        self.assertEqual(app.sanitize_filename("a\x00b/c\\d"), "d")

    def test_collapses_whitespace_and_trims_dots(self):
        self.assertEqual(app.sanitize_filename("  hello   world.txt  "), "hello world.txt")
        self.assertEqual(app.sanitize_filename("...name..."), "name")
        self.assertEqual(app.sanitize_filename("name... "), "name")

    def test_empty_names_use_fallback(self):
        self.assertEqual(app.sanitize_filename(""), "download")
        self.assertEqual(app.sanitize_filename(None), "download")
        self.assertEqual(app.sanitize_filename("...", fallback="file.bin"), "file.bin")
        self.assertEqual(app.sanitize_filename("/", fallback="file.bin"), "file.bin")

    def test_truncates_long_names_to_utf8_budget(self):
        long_name = "a" * 300 + ".tar.gz"
        sanitized = app.sanitize_filename(long_name)
        self.assertLessEqual(len(sanitized.encode("utf-8")), 200)
        self.assertTrue(sanitized.endswith(".gz"))
        self.assertTrue(sanitized.startswith("a"))

        root = "r" * 170
        weird_ext = root + "." + "b" * 50
        sanitized_ext = app.sanitize_filename(weird_ext)
        self.assertLessEqual(len(sanitized_ext.encode("utf-8")), 200)
        self.assertEqual(sanitized_ext, root)

    def test_keeps_ordinary_unicode_names(self):
        self.assertEqual(app.sanitize_filename("résumé 2026.pdf"), "résumé 2026.pdf")


class UniquePathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def test_returns_plain_path_when_free(self):
        self.assertEqual(
            app.unique_path(self.dir, "report.pdf"),
            os.path.join(self.dir, "report.pdf"),
        )

    def test_appends_numbered_suffix_without_overwriting(self):
        first = os.path.join(self.dir, "report.pdf")
        Path(first).write_bytes(b"original")

        second = app.unique_path(self.dir, "report.pdf")
        self.assertEqual(second, os.path.join(self.dir, "report (1).pdf"))
        Path(second).write_bytes(b"second")

        third = app.unique_path(self.dir, "report.pdf")
        self.assertEqual(third, os.path.join(self.dir, "report (2).pdf"))
        self.assertEqual(Path(first).read_bytes(), b"original")
        self.assertEqual(Path(second).read_bytes(), b"second")

    def test_suffix_goes_before_last_extension_and_handles_no_extension(self):
        Path(os.path.join(self.dir, "archive.tar.gz")).write_bytes(b"x")
        self.assertEqual(
            app.unique_path(self.dir, "archive.tar.gz"),
            os.path.join(self.dir, "archive.tar (1).gz"),
        )

        Path(os.path.join(self.dir, "README")).write_bytes(b"x")
        self.assertEqual(
            app.unique_path(self.dir, "README"),
            os.path.join(self.dir, "README (1)"),
        )

    def test_existing_directory_counts_as_collision(self):
        existing = os.path.join(self.dir, "folder")
        os.mkdir(existing)
        self.assertEqual(
            app.unique_path(self.dir, "folder"),
            os.path.join(self.dir, "folder (1)"),
        )


class SplitRangesTests(unittest.TestCase):
    def assert_contiguous_coverage(self, chunks, total):
        self.assertTrue(chunks)
        self.assertEqual(chunks[0][0], 0)
        self.assertEqual(chunks[-1][1], total - 1)
        for index, (start, end) in enumerate(chunks):
            self.assertLessEqual(start, end)
            if index:
                self.assertEqual(start, chunks[index - 1][1] + 1)

    def test_zero_negative_or_missing_total_returns_empty(self):
        for total in (None, 0, -1, -1024):
            with self.subTest(total=total):
                self.assertEqual(app.split_ranges(total), [])

    def test_even_split_with_default_settings(self):
        total = 2 * 1024 * 1024
        chunks = app.split_ranges(total)
        self.assertEqual(len(chunks), app.MAX_RANGE_WORKERS)
        self.assert_contiguous_coverage(chunks, total)
        expected_size = total // app.MAX_RANGE_WORKERS
        for start, end in chunks:
            self.assertEqual(end - start + 1, expected_size)
        self.assertGreaterEqual(expected_size, app.MIN_RANGE_SIZE)

    def test_uneven_split_is_contiguous_and_complete(self):
        cases = (
            (1003, 4, 100),
            (100, 7, 10),
            (1000001, 8, 1),
            (2 * 1024 * 1024 + 3, 8, 256 * 1024),
        )
        for total, max_parts, min_size in cases:
            with self.subTest(total=total, max_parts=max_parts, min_size=min_size):
                chunks = app.split_ranges(total, max_parts, min_size)
                self.assert_contiguous_coverage(chunks, total)
                self.assertLessEqual(len(chunks), max_parts)
                lengths = [end - start + 1 for start, end in chunks]
                self.assertLessEqual(max(lengths) - min(lengths), 1)
                self.assertEqual(sum(lengths), total)

    def test_small_total_returns_single_range(self):
        self.assertEqual(app.split_ranges(10), [(0, 9)])
        self.assertEqual(app.split_ranges(1), [(0, 0)])

    def test_respects_max_parts_of_one(self):
        self.assertEqual(app.split_ranges(5000, max_parts=1, min_size=10), [(0, 4999)])

    def test_min_size_limits_number_of_parts(self):
        chunks = app.split_ranges(1000, max_parts=8, min_size=300)
        self.assertEqual(len(chunks), 3)
        self.assert_contiguous_coverage(chunks, 1000)
        self.assertTrue(all(end - start + 1 >= 300 for start, end in chunks))


class ParseContentRangeTests(unittest.TestCase):
    def test_parses_complete_range(self):
        self.assertEqual(app.parse_content_range("bytes 0-0/1234"), (0, 0, 1234))
        self.assertEqual(app.parse_content_range("bytes 100-199/200"), (100, 199, 200))

    def test_parses_unknown_total(self):
        self.assertEqual(app.parse_content_range("bytes 100-199/*"), (100, 199, None))

    def test_is_case_and_whitespace_tolerant(self):
        self.assertEqual(app.parse_content_range("  BYTES 5-9/10  "), (5, 9, 10))
        self.assertEqual(app.parse_content_range("Bytes\t0-0/5"), (0, 0, 5))

    def test_rejects_malformed_values(self):
        for value in (
            None,
            "",
            "bytes */10",
            "bytes 0-0",
            "bytes 0-0/",
            "bytes 0-0/abc",
            "bytes 0-0/-1",
            "bytes 0-0/12x",
            "items 0-0/10",
            "bytes -1-0/10",
            "bytes 0-0/10 extra",
            123,
        ):
            with self.subTest(value=value):
                self.assertIsNone(app.parse_content_range(value))


class HumanSizeTests(unittest.TestCase):
    def test_formats_bytes_and_binary_units(self):
        cases = (
            (0, "0 B"),
            (1, "1 B"),
            (1023, "1023 B"),
            (1024, "1.0 KiB"),
            (1536, "1.5 KiB"),
            (1024 ** 2, "1.0 MiB"),
            (1024 ** 3, "1.0 GiB"),
            (1024 ** 4, "1.0 TiB"),
            (3 * 1024 ** 4, "3.0 TiB"),
            (1024 ** 5, "1024.0 TiB"),
            ("1024", "1.0 KiB"),
            (1536.0, "1.5 KiB"),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(app.human_size(value), expected)

    def test_invalid_values_return_dash(self):
        for value in (None, "abc", -1, -1024, object()):
            with self.subTest(value=value):
                self.assertEqual(app.human_size(value), "—")


class ExtractLinksTests(unittest.TestCase):
    def test_resolves_filters_and_deduplicates_links(self):
        base_url = "https://example.com/downloads/page.html"
        html_text = """
        <html><head><base href="/files/"></head><body>
          <a href="one.zip">One</a>
          <a href='/two.zip'>Two</a>
          <a href="https://example.com/files/one.zip">Duplicate</a>
          <a href="/downloads/page.html">Self</a>
          <a href="/downloads/page.html#top">Self with fragment</a>
          <a href="#section">Fragment only</a>
          <a href="javascript:alert(1)">JS</a>
          <a href="mailto:test@example.com">Mail</a>
          <a href="ftp://example.com/x.zip">FTP</a>
          <a href="file:///etc/passwd">File</a>
          <a href="data:text/plain,hello">Data</a>
          <a href="tel:+123">Tel</a>
          <a href="//cdn.example.com/three.zip">CDN</a>
          <a href="my file.zip">Space</a>
          <a href="sub/four.zip#frag">Fragment stripped</a>
          <area href="/files/five.zip">
          <a href="six.zip">Six</a>
          <a href="">Empty</a>
        </body></html>
        """
        self.assertEqual(
            app.extract_links(html_text, base_url),
            [
                "https://example.com/files/one.zip",
                "https://example.com/two.zip",
                "https://cdn.example.com/three.zip",
                "https://example.com/files/my%20file.zip",
                "https://example.com/files/sub/four.zip",
                "https://example.com/files/five.zip",
                "https://example.com/files/six.zip",
            ],
        )

    def test_without_base_tag_uses_page_url(self):
        links = app.extract_links(
            '<a href="doc.pdf">Doc</a><a href="../up.txt">Up</a><a href="?q=1">Query</a>',
            "https://example.com/dir/page.html",
        )
        self.assertEqual(
            links,
            [
                "https://example.com/dir/doc.pdf",
                "https://example.com/up.txt",
                "https://example.com/dir/page.html?q=1",
            ],
        )

    def test_ignores_non_http_base_href(self):
        links = app.extract_links(
            '<base href="ftp://evil.example/"><a href="file.bin">File</a>',
            "https://example.com/dir/page.html",
        )
        self.assertEqual(links, ["https://example.com/dir/file.bin"])

    def test_deduplicates_fragments_of_same_target(self):
        links = app.extract_links(
            '<a href="/a.zip#one">A</a><a href="/a.zip#two">B</a>'
            '<a href="https://example.com/a.zip">C</a>',
            "https://example.com/page",
        )
        self.assertEqual(links, ["https://example.com/a.zip"])

    def test_empty_html_returns_empty_list(self):
        self.assertEqual(app.extract_links("", "https://example.com/"), [])
        self.assertEqual(app.extract_links(None, "https://example.com/"), [])

    def test_invalid_base_url_is_rejected(self):
        for base in ("ftp://example.com/page", "example.com/page", "javascript:alert(1)"):
            with self.subTest(base=base):
                with self.assertRaises(app.FatalDownloadError):
                    app.extract_links('<a href="file.zip">File</a>', base)


class DownloadManagerHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = self.tmp.name
        self.manager = app.DownloadManager(data_dir=self.data_dir)
        self.addCleanup(self.manager.shutdown, cancel=True, wait=True)

    def make_snapshot(self, url, path, size=1234):
        return {
            "url": url,
            "final_url": url,
            "filename": os.path.basename(path),
            "final_path": path,
            "size": size,
        }

    def read_history_file(self):
        with open(self.manager.history_path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def test_starts_empty_without_history_file(self):
        self.assertEqual(self.manager.get_history(), [])
        self.assertFalse(os.path.exists(self.manager.history_path))

    def test_saves_private_history_and_reloads_it(self):
        first = self.make_snapshot(
            "https://example.com/one.zip", "/downloads/one.zip", size=100
        )
        second = self.make_snapshot(
            "https://example.com/two.zip", "/downloads/two.zip", size=200
        )
        version_before = self.manager.history_version()

        self.manager._record_history(None, first)
        self.manager._record_history(None, second)

        entries = self.manager.get_history()
        self.assertEqual(len(entries), 2)
        self.assertEqual([entry["url"] for entry in entries], [second["url"], first["url"]])
        self.assertNotEqual(entries[0]["id"], entries[1]["id"])
        self.assertEqual(
            set(entries[0]),
            {"id", "url", "final_url", "filename", "path", "size", "completed_at"},
        )
        self.assertEqual(entries[0]["path"], "/downloads/two.zip")
        self.assertEqual(entries[0]["size"], 200)
        self.assertIsInstance(entries[0]["size"], int)
        datetime.fromisoformat(entries[0]["completed_at"])
        self.assertEqual(self.manager.history_version(), version_before + 2)

        mode = stat.S_IMODE(os.stat(self.manager.history_path).st_mode)
        self.assertEqual(mode, 0o600)
        payload = self.read_history_file()
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["history"], entries)
        leftovers = [
            name for name in os.listdir(self.data_dir) if name.endswith(".tmp")
        ]
        self.assertEqual(leftovers, [])

        reloaded = app.DownloadManager(data_dir=self.data_dir)
        self.addCleanup(reloaded.shutdown, cancel=True, wait=True)
        self.assertEqual(reloaded.get_history(), entries)
        self.assertEqual(reloaded.history_version(), 1)

    def test_history_is_trimmed_to_limit(self):
        with mock.patch.object(app, "HISTORY_LIMIT", 3):
            for index in range(5):
                self.manager._record_history(
                    None,
                    self.make_snapshot(
                        f"https://example.com/file{index}.bin",
                        f"/downloads/file{index}.bin",
                        size=index,
                    ),
                )
        entries = self.manager.get_history()
        self.assertEqual(len(entries), 3)
        self.assertEqual(
            [entry["filename"] for entry in entries],
            ["file4.bin", "file3.bin", "file2.bin"],
        )
        self.assertEqual(len(self.read_history_file()["history"]), 3)

    def test_clear_history_persists_and_bumps_version(self):
        self.manager._record_history(
            None, self.make_snapshot("https://example.com/a.bin", "/downloads/a.bin")
        )
        self.manager._record_history(
            None, self.make_snapshot("https://example.com/b.bin", "/downloads/b.bin")
        )
        version_before = self.manager.history_version()

        self.manager.clear_history()

        self.assertEqual(self.manager.get_history(), [])
        self.assertEqual(self.manager.history_version(), version_before + 1)
        self.assertEqual(self.read_history_file(), {"version": 1, "history": []})
        mode = stat.S_IMODE(os.stat(self.manager.history_path).st_mode)
        self.assertEqual(mode, 0o600)

        reloaded = app.DownloadManager(data_dir=self.data_dir)
        self.addCleanup(reloaded.shutdown, cancel=True, wait=True)
        self.assertEqual(reloaded.get_history(), [])

    def test_loads_legacy_list_format_and_filters_invalid_entries(self):
        history_path = os.path.join(self.data_dir, "history.json")
        good = {
            "url": "https://example.com/good.zip",
            "path": "/downloads/good.zip",
            "filename": "good.zip",
            "size": 42,
        }
        payload = [
            good,
            {"url": "https://example.com/no-path.zip"},
            {"path": "/downloads/no-url.zip"},
            {"url": 123, "path": "/downloads/bad.zip"},
            "not-a-dict",
        ]
        with open(history_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

        manager = app.DownloadManager(data_dir=self.data_dir)
        self.addCleanup(manager.shutdown, cancel=True, wait=True)
        self.assertEqual(manager.get_history(), [good])
        self.assertEqual(manager.history_version(), 1)

    def test_malformed_history_file_is_ignored(self):
        history_path = os.path.join(self.data_dir, "history.json")
        with open(history_path, "w", encoding="utf-8") as handle:
            handle.write("{not valid json")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            manager = app.DownloadManager(data_dir=self.data_dir)
        self.addCleanup(manager.shutdown, cancel=True, wait=True)
        self.assertEqual(manager.get_history(), [])
        self.assertIn("could not read history", stderr.getvalue())

        with open(history_path, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "history": "not-a-list"}, handle)
        manager2 = app.DownloadManager(data_dir=self.data_dir)
        self.addCleanup(manager2.shutdown, cancel=True, wait=True)
        self.assertEqual(manager2.get_history(), [])

    def test_history_entries_are_returned_as_copies(self):
        snapshot = self.make_snapshot("https://example.com/a.bin", "/downloads/a.bin")
        self.manager._record_history(None, snapshot)
        entries = self.manager.get_history()
        entries[0]["url"] = "https://evil.example/tampered"
        entries.append({"url": "https://evil.example/extra"})
        self.assertEqual(
            [entry["url"] for entry in self.manager.get_history()],
            ["https://example.com/a.bin"],
        )


if __name__ == "__main__":
    unittest.main()
