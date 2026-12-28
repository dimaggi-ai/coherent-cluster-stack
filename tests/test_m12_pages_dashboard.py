"""Tests for M12 GitHub Pages interactive architecture, scorecard, and 52/52 guardrails dashboard."""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import build_pages_dashboard as dash  # noqa: E402


class TestM12PagesDashboard(unittest.TestCase):
    def test_committed_dashboard_bundle_has_zero_drift_from_live_code(self) -> None:
        self.assertEqual(dash.main(["--check"]), 0)
        doc = json.loads((ROOT / "docs" / "data" / "stack_dashboard.json").read_text(encoding="utf-8"))
        # Strict JSON round-trip with allow_nan=False
        json.dumps(doc, allow_nan=False)

        self.assertEqual(doc["schema_version"], "stack-pages-dashboard/v1")
        self.assertEqual(doc["publication_status"], "DRAFT_LOCAL_BUNDLE_NOT_PUBLISHED")
        self.assertEqual(len(doc["architecture_stages"]), 10)
        self.assertTrue(doc["scorecard"]["passed"])
        self.assertEqual(doc["scorecard"]["wins"], 6)
        self.assertEqual(doc["scorecard"]["losses"], 0)
        self.assertEqual(doc["scorecard"]["journeys_passed"], 7)
        self.assertEqual(doc["guardrails"]["live_repo_violations"], 0)
        self.assertEqual(doc["guardrails"]["static_caught"], 47)
        self.assertEqual(doc["guardrails"]["runtime_caught"], 5)
        self.assertEqual(doc["guardrails"]["combined_caught"], 52)
        self.assertEqual(doc["guardrails"]["combined_catch_rate_pct"], 100.0)

    def test_brand_mark_assets_and_static_bundle_hygiene(self) -> None:
        html = (ROOT / "docs" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("assets/shared-mark-dark.svg", html)
        self.assertNotIn("dimaggi-ai-logo.png", html)
        self.assertNotIn("logo.png", html)
        self.assertTrue((ROOT / "docs" / "assets" / "shared-mark-dark.svg").is_file())
        self.assertTrue((ROOT / "docs" / "assets" / "shared-mark-light.svg").is_file())
        # No third-party CDN script/stylesheet links
        self.assertNotIn("https://cdn.", html)
        self.assertNotIn("unpkg.com", html)
        # Landing page links cleanly to interactive dashboard
        index_html = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="dashboard.html"', index_html)

    def test_dashboard_javascript_syntax_is_valid(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node binary not installed in this environment")
        proc = subprocess.run([node, "--check", str(ROOT / "docs" / "app.js")], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
