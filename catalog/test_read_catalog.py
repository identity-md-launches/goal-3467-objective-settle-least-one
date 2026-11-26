import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import read_catalog as catalog


class PageReader:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.observations = {}

    def read_json(self, url):
        self.observations[url] = {"url": url, "http_status": 200}
        return next(self.pages)


class CatalogTests(unittest.TestCase):
    def test_pagination_and_deduplication(self):
        def page(offset, slugs):
            return {
                "offset": offset, "limit": 2, "total": 3,
                "submissions_open": True, "repository_commit": "a" * 40,
                "items": [{"slug": slug} for slug in slugs],
            }

        first, last = page(0, ("one", "two")), page(2, ("three",))
        rows, evidence = catalog.read_pages(PageReader((first, last)), catalog.LIST, 2)
        self.assertTrue(catalog.check_pages(evidence))
        self.assertEqual([p["offset"] for p in evidence], [0, 2])
        found, duplicates = catalog.unique((row for row, _ in rows), "slug")
        self.assertEqual(list(found), ["one", "two", "three"])
        self.assertEqual(duplicates, [])
        repeated = [row for row, _ in rows] + [{"slug": "two", "untrusted_duplicate": True}]
        found, duplicates = catalog.unique(repeated, "slug")
        self.assertEqual(duplicates, ["two"])
        self.assertEqual(found["two"], {"slug": "two"})
        self.assertFalse(catalog.check_pages([evidence[0], evidence[1] | {"offset": 1}]))
        self.assertFalse(catalog.check_pages([evidence[0], evidence[1] | {"total": 4}]))
        self.assertFalse(catalog.check_pages(evidence[:1]))

    def test_403_retries_are_bounded(self):
        denied = subprocess.CompletedProcess([], 0, "403\n" + catalog.LIST, "")
        with tempfile.TemporaryDirectory() as root, patch(
            "read_catalog.subprocess.run", return_value=denied,
        ) as curl:
            reader = catalog.Reader(root)
            self.assertIsNone(reader.get(catalog.LIST))
            self.assertEqual(curl.call_count, 4)
            self.assertNotIn("--user-agent", curl.call_args_list[0].args[0])
            for call in curl.call_args_list[1:]:
                cmd = call.args[0]
                self.assertEqual(cmd[cmd.index("--user-agent") + 1], "Mozilla/5.0")
            self.assertEqual(reader.failures[0]["statuses"], [403] * 4)
            self.assertEqual(reader.failures[0]["status"], "UNVERIFIED")

    def test_missing_required_fields_are_explicit(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            reader = catalog.Reader(root)
            page = catalog.LIST + "?limit=100&offset=0"
            reader.observations[page] = {"url": page, "http_status": 200, "observed_at_utc": "2026-01-01T00:00:00Z"}
            slug = "incomplete"
            detail = catalog.LIST + "/" + slug
            reader.observations[detail] = {"url": detail, "http_status": 403, "observed_at_utc": "2026-01-01T00:00:01Z"}
            with patch.object(reader, "read_json", return_value={}):
                row = catalog.capture_target(root, {"slug": slug, "tasks": []}, page, None,
                                             reader, {}, {}, {}, {}, {})
            self.assertIsNone(row["source_problem_url"])
            self.assertIsNone(row["statement"])
            self.assertIsNone(row["attempts"]["count"])
            self.assertIsNone(row["bounty"]["unit"])
            missing = {item["field"]: item for item in row["omissions"]}
            self.assertEqual(missing["source_problem_url"]["status"], "UNVERIFIED")
            self.assertEqual(missing["source_problem_url"]["http_status"], 403)
            self.assertEqual(missing["bounty.amount_rao"]["url"], page)
            metadata = json.loads((root / row["metadata_path"]).read_bytes())
            self.assertEqual(metadata["omissions"], row["omissions"])


if __name__ == "__main__":
    unittest.main()
