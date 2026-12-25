> Research note, 2026-12-24. Produced by a research agent for `docs/REMEDIATION-ROADMAP.md`; the advisory, license and
> merged-PR counts were re-checked with `gh api`.

## HolmesGPT after the Freshworks acquisition (data as of 2026-12-24)

**Method:**
- A partial clone: `git clone --filter=blob:none --shallow-since=2026-06-01 https://github.com/HolmesGPT/holmesgpt`.
- `gh api` search and graphql, plus web fetches.

### 1. Activity: flat

| Month (2026) | Commits on master | PRs merged | Commit author identities | Stable releases |
|---|---|---|---|---|
| Jul | 30 | 32 | 11 | 4 (0.35–0.38.0) |
| Aug | 39 | 39 | 8 | 4 (0.38.1–0.40.0) |
| Sep | 33 | 33 | 9 | 2 (0.41, 0.42) |
| Oct (1–27 for PRs) | 54 (whole month) | 47 | 10 | 3 (0.43–0.45) |
| Oct 28 – Nov 30 | 36 (Nov) | 44 | 8 | 4 (0.46–0.49) |
| Dec 1–24 | 33 | 32 | 9 | 1 (0.50) |

- **8 weeks before vs 8 weeks after.** Sep 2 – Oct 27: 82 commits, 79 merged PRs. Oct 28 – Dec 24: 73 commits, 76
  merged PRs.
- Weekly commits were 3–18, with a dip in W48–W50 (2–5 a week) and a recovery to 12–14 in W51–W52.
- Commands: `git log --since/--until --format=%ad|%ae`;
  `gh api search/issues -f q="repo:HolmesGPT/holmesgpt is:pr is:merged merged:RANGE"`;
  `gh api repos/HolmesGPT/holmesgpt/releases`.
- The author counts include bots and duplicate identities.

### 2. Contributor mix: still almost entirely Robusta

- **After the deal:** the only merged PRs from outside Robusta are 2 dependency bumps from a Microsoft engineer
  (#2709, #2728). Everyone else merging uses internal `ROB-` ticket IDs, so they are taken to be Robusta staff
  (inference).
- **Before the deal it was much the same:** 2 meaningful outside merges (#2612, #2598).
- **Outside PRs waiting:** 58 PRs opened since Oct 28 by first-time contributors are still open; 29 from Sep–Oct are
  also still open.
- **Maintainers:** `MAINTAINERS.md` last changed in substance on 2026-10-12 (#2518). No maintainers were added or
  removed after Oct 28.

### 3. Governance and licensing: no changes

- The license is still Apache-2.0. LICENSE, GOVERNANCE.md and the CLA/DCO setup have not changed in substance.
- The repo is still in the `HolmesGPT` GitHub org.
- CNCF: still `sandbox`, accepted 2025-10-08 (cncf/landscape `landscape.yml`). There is no incubation application
  in `cncf/toc`.
- **Statements about its future:** none found on HolmesGPT's future as open source.
  - Robusta's post (https://home.robusta.dev/blog/robusta-joins-freshworks) says "In practice, little changes today".
  - Freshworks' post doesn't mention the project.
  - GitHub Discussions is turned off on the repo.

### 4. Community worry and forks

- No issue mentions the deal.
- No fork has traction (the largest has 1 star). The fork rate is steady at 50–56 a month, which looks like
  ordinary contributor forks.
- The public concern found is in commentary, much of it from rival AI SRE vendors.

### 5. Features moving from open source to SaaS: none found

- Since Oct 28 the only deletions are 2 CI workflows, an unused `datasource-catalog.json` (#2643), a docs snippet and
  one eval fixture.
- No toolsets were removed, and no "Enterprise" or paid-tier wording was added.
- **Security:**
  - GHSA-6m4w-cmhp-f95f (critical, 2026-07-26) was unauthenticated remote command execution through a Host-header
    auth bypass and forged tool approval. It affected versions `>= 0.27.0, < 0.32.0` and was patched in 0.34.0. The
    pinned 0.50.0 is not affected.
  - A further fix to the tool-approval flow landed on 2026-12-09 (`e698d4d`). No new advisory was found for it
    (inference).

### Bottom line: low risk now, medium over 12 months

- **Low now:** commits, merged PRs and releases are flat. License, governance and CNCF status are unchanged.
  Nothing has moved behind a paywall, and the community isn't raising alarms.
- **Medium over 12 months:** about 12 of 13 maintainers work for one acquirer, outside contributors already merge
  almost nothing, Freshworks has said nothing about the project, and there's no incubation application. Together
  these make a sudden change of direction possible (inference).
- **What to watch:** edits to `MAINTAINERS.md` or `GOVERNANCE.md`; stable releases falling below about two a month;
  toolsets removed or gated; any incubation application or CNCF TOC health review.
