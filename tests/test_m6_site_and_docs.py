"""M6 tests: public site validity, zero-CDN, brand star-mark compliance, README order, and no-citation hold."""

from __future__ import annotations

from html.parser import HTMLParser
import pathlib
import re
import unittest
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class _LocalRefHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for attr, val in attrs:
            if attr in ("src", "href") and val is not None:
                self.refs.append((attr, val.strip()))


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

    def test_all_local_links_in_site_html_and_readme_resolve(self) -> None:
        repo_root = REPO_ROOT.resolve()
        docs_dir = (REPO_ROOT / "docs").resolve()

        # 1. Every local relative src="..." and href="..." in docs/index.html
        html = (docs_dir / "index.html").read_text(encoding="utf-8")
        parser = _LocalRefHTMLParser()
        parser.feed(html)
        html_local_checked: list[str] = []
        for attr, raw_ref in parser.refs:
            if not raw_ref or raw_ref.startswith("#"):
                continue
            parsed = urlsplit(raw_ref)
            if parsed.scheme or parsed.netloc:
                continue
            rel_path = parsed.path
            if not rel_path:
                continue
            target = (docs_dir / rel_path).resolve()
            self.assertTrue(
                target.is_relative_to(repo_root),
                f"docs/index.html {attr}={raw_ref!r} escapes repository root",
            )
            self.assertTrue(
                target.is_file(),
                f"Broken local link in docs/index.html: {attr}={raw_ref!r} -> {target}",
            )
            html_local_checked.append(rel_path)
        self.assertGreaterEqual(len(html_local_checked), 3, "Expected at least 3 local refs in docs/index.html")

        # 2. Every local markdown link in README.md (including nested badge links)
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        readme_no_fences = re.sub(r"```.*?```", "", readme, flags=re.DOTALL)
        md_targets = re.findall(r"\]\(([^)\s]+)(?:\s+[^)]*)?\)", readme_no_fences)
        readme_local_checked: list[str] = []
        for raw_ref in md_targets:
            ref = raw_ref.strip("<>")
            if not ref or ref.startswith("#"):
                continue
            parsed = urlsplit(ref)
            if parsed.scheme or parsed.netloc:
                continue
            rel_path = parsed.path
            if not rel_path:
                continue
            target = (repo_root / rel_path).resolve()
            self.assertTrue(
                target.is_relative_to(repo_root),
                f"README.md link {raw_ref!r} escapes repository root",
            )
            self.assertTrue(
                target.is_file(),
                f"Broken local link in README.md: {raw_ref!r} -> {target}",
            )
            readme_local_checked.append(rel_path)
        self.assertGreaterEqual(len(readme_local_checked), 5, "Expected at least 5 local links in README.md")


if __name__ == "__main__":
    unittest.main()
