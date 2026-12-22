# Visibility & Release Package (DRAFT — Owner Decision Required)

> **Status: DRAFT ONLY.** Do **not** publish to PyPI, GHCR, Zenodo, or arXiv, enable GitHub Pages,
> push release tags, change licences, or create new repositories without explicit project-owner approval
> on the internal programme tracker.

## 1. Proposed GitHub Repository Metadata (Public Hub)
- **Description:** Open integration hub for vertically integrated AI infrastructure built on coherent clusters (`fabric-qualification/v1`), open-source Docker emulation, and Tool Guard governance.
- **Topics:** `coherent-clusters`, `ai-infrastructure`, `fabric-qualification`, `gpu-networking`, `infiniband`, `roce`, `tool-guard`, `digital-twin`, `capacity-planning`, `open-core`
- **License:** Apache-2.0 (existing; no change requested).

## 2. Draft Release Tag (`v0.1.0-alpha.1` — NOT TAGGED)
Prerequisites before tagging:
1. Technical acceptance by `dimaggi-cto` and independent verification across M1–M6 (`#1`, `#2`, `#4`, `#5`, `#6`, `#7`, `#8`, `#9`).
2. Merge order: `#2` (frozen scorecard) -> `#1` -> `#4` -> `#5` -> `#6` -> `#7` -> `#8` -> `#9`.
3. Clean private-name hygiene scan (`0` true hits) across the merged `main` tree.

## 3. Draft GitHub Pages Activation (NOT ENABLED)
- **Source:** `main` branch, `/docs` directory (`docs/index.html`, `docs/architecture.svg`, `docs/assets/shared-mark-*.svg`).
- **Brand compliance:** Approved DIMAGGI star mark SVGs only (`shared-mark-dark.svg` on dark, `shared-mark-light.svg` on light, `shared-mark-tile.svg` available); zero dark-blue wordmark PNGs; zero external CDNs.
- **Scorecard citation hold:** `docs/index.html` intentionally omits scorecard pass counts and win ratios until frozen scorecard **v1.2** (held-out variants + evaluator-side answer key) is accepted.

## 4. Draft External Registry Proposals (ALL HELD FOR OWNER APPROVAL)
| Target | Proposed Artifact | Blocker / Decision Needed |
|---|---|---|
| **PyPI** (`coherent-cluster-stack`) | Pure-Python sdist + wheel from `pyproject.toml` | Owner approval on tracker + `v0.1.0` tag |
| **GHCR** (`ghcr.io/dimaggi-ai/coherent-cluster-stack`) | CPU-only Docker image from `docker/Dockerfile` | Owner approval on tracker + pinned digest workflow |
| **Zenodo** (archival DOI) | Release tarball + `CITATION.cff` | Owner approval on tracker + scorecard v1.2 acceptance |
| **arXiv** (companion technical note) | Reproducible architecture & coherent-cluster methodology note | Owner editorial sign-off + scorecard v1.2 acceptance |
