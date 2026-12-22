"""M6 tests: public site validity, zero-CDN, brand star-mark compliance, README order, and no-citation hold."""

from __future__ import annotations

import pathlib
import re
import unittest
import xml.etree.ElementTree as ET

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestM6PublicSiteAndDrafts(unittest.TestCase):
    def test_svgs_parse_cleanly_and_brand_marks_present(self) -> None:
        svg_paths = [
            REPO_ROOT / "docs" / "architecture.svg",
            REPO_ROOT / "docs" / "assets" / "shared-mark-dark.svg",
            REPO_ROOT / "docs" / "assets" / "shared-mark-light.svg",
            REPO_ROOT / "docs" / "assets" / "shared-mark-tile.svg",
        ]
        for p in svg_paths:
            self.assertTrue(p.is_file(), f"Missing SVG asset: {p}")
            root = ET.fromstring(p.read_text(encoding="utf-8"))
            self.assertTrue(root.tag.endswith("svg"), f"Invalid SVG root in {p}: {root.tag}")

    def test_site_html_is_zero_cdn_brand_compliant_and_respects_no_citation_hold(self) -> None:
        html = (REPO_ROOT / "docs" / "index.html").read_text(encoding="utf-8")
        # Zero external CDNs or third-party script/stylesheet hosts
        for forbidden in ("cdn.", "unpkg.com", "jsdelivr.net", "cdnjs.", "<script src=\"http", "<link rel=\"stylesheet\" href=\"http"):
            self.assertNotIn(forbidden, html.lower(), f"External CDN found in docs/index.html: {forbidden}")
        # Approved star mark SVGs only; never dark-blue wordmark PNGs
        self.assertIn("assets/shared-mark-dark.svg", html)
        self.assertIn("assets/shared-mark-light.svg", html)
        self.assertNotIn("logo.png", html.lower())
        self.assertNotIn("dimaggi-ai-logo.png", html.lower())
        # Architecture diagram embedded
        self.assertIn("architecture.svg", html)
        # Respects dimaggi-cto no-citation hold until scorecard v1.2 is accepted
        self.assertIn("v1.2", html)
        self.assertIsNone(re.search(r"\b(7/7|10/10|6 of 6|6/6 wins)\b", html))

    def test_readme_follows_required_section_order(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        required_headings = [
            "## What It Is",
            "## Who Uses It",
            "## Run in 60 Seconds",
            "## Results Figure",
            "## Evidence Labels",
            "## Limits",
        ]
        positions = []
        for h in required_headings:
            idx = readme.find(h)
            self.assertGreaterEqual(idx, 0, f"Missing required README heading: {h}")
            positions.append(idx)
        self.assertEqual(positions, sorted(positions), f"README headings out of required order: {positions}")
        self.assertIn("docs/architecture.svg", readme)

    def test_changelog_and_visibility_package_marked_draft(self) -> None:
        changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        vis = (REPO_ROOT / "docs" / "VISIBILITY_AND_RELEASE_DRAFT.md").read_text(encoding="utf-8")
        self.assertIn("DRAFT", changelog)
        self.assertIn("v0.1.0-draft", changelog)
        self.assertIn("DRAFT ONLY", vis)
        self.assertIn("PyPI", vis)
        self.assertIn("GHCR", vis)
        self.assertIn("Zenodo", vis)


if __name__ == "__main__":
    unittest.main()
