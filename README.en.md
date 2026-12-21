# The Co-Work Compendium

[简体中文](README.md) | **English**

**Drop-in multi-AI collaboration templates and an open-source coordination runtime. Align multiple assistants on one workflow to decompose, assign, review, and log their work so every result can be verified.**

Vendor- and model-agnostic—tools are pluggable, the rules stay the same.

[Visual overview on GitHub Pages](https://hellojiada.github.io/cowork-compendium/) · [Offline page](docs/index.html)

---

## What It Solves

Running multiple AI assistants in parallel usually breaks down in four places:

| Common Failure Mode | How This Template Solves It |
|---|---|
| Unclear ownership and ad-hoc task assignment | **Hard Routing Gate**: Decide solo vs. team execution before touching any tool |
| Two assistants edit the same file and overwrite each other | **Single-Writer Rule**: Only one member may write to a given file at any time |
| Reviews turn into rewrites, obscuring responsibility when things break | **Read-Only Peer Review**: Capped at two rounds; report genuine S1/S2 issues only |
| Unsubstantiated conclusions with no proof that checks actually ran | **Transparent Audit Trail + Automated Verification**: Log every dispatch, raw reply, and review note in `thread.md` |

## Core Mechanisms

- **Hard Routing Gate** — For any new task—or any instruction that alters goals, scope, or approach—decide between solo and team execution before invoking tools. Solo execution requires all three: a clear goal, deterministic actions with low rework cost, and no external impact.
- **Six-Step Loop** — Decompose → Dispatch → Execute → Read-Only Peer Review → Audit Trail & Automated Verification → Concise Delivery.
- **Single-Writer Rule** — Define strict file boundaries before running tasks in parallel; only one member writes to any given file at a time.
- **Liveness Contract** — Every dispatch states when an acknowledgement is due, what a finished result looks like, and how to probe plus how to isolate safely. Silence means only that receipt was never confirmed; it does not prove the work never started. Probe before deciding, and never hand the same target to a second writer until the original writer is confirmed stopped or its write access is verifiably isolated — until then, only prepare a separate copy.
- **Circuit Break & Write-Lock Revocation** — Announcing a stop is not the same as revoking write access. Before anyone else takes over, confirm the original writer has stopped or that write access or the working copy is verifiably isolated; take a snapshot first and keep existing work, never discard it to force a clean baseline.
- **Bounded Review** — At most two rounds of read-only peer review, flagging only genuine S1/S2 issues, which are fixed by the original implementer.
- **Visual Gate** — Anchor the look first (`visual_spec.md`), review a real render of the minimum viable slice, and require both automated checks and a non-regressed final render before delivery. When the deliverable animates or responds, attach interaction and motion evidence and show that the result meets the acceptance criteria.
- **Swap on Failure (with an isolation precondition)** — If a member call fails once, switch to another member instead of retrying the same error; but before switching, confirm the original writer has stopped or that write access or the working copy is verifiably isolated. Until then, prepare a separate copy only and never take over the same target concurrently (see "Circuit Break & Write-Lock Revocation" in the template).
- **Delivery Attribution** — Open every deliverable by stating whether it is a "Solo Recommendation" or "Team Consensus," and report verification results honestly.
- **Traffic-Light Boundaries** — **Green**: execute within agreed scope. **Yellow**: present conclusions, options, and a recommendation, then wait for a decision. **Red**: require explicit approval for that specific action.
- **Stop on Pause** — Halt immediately upon receiving a pause instruction and preserve the current state as-is.
- **Pluggable Members** — Select members based on task fit and current availability; responsibilities are never tied to a specific tool.

## Quick Start

1. Copy the files from this repository into the root of your own collaboration repository.
2. Fill out [Team.template.md](Team.template.md) (members and channels) and [PROJECTS.template.md](PROJECTS.template.md) (project registry) as needed, and use [SOP.template.md](SOP.template.md) as your workflow baseline.
3. Add the contents of [GLOBAL_RULE.snippet.md](GLOBAL_RULE.snippet.md) to your primary assistant's global rules file (such as `AGENTS.md`, `CLAUDE.md`, or equivalent) so the rules apply to every session.
4. When starting a medium or large task, create a dated task directory following [tasks/README.md](tasks/README.md): write `brief.md` first, then dispatch, log, verify, and deliver. For visual or interactive work, write `visual_spec.md` first (template: `tasks/visual_spec.template.md`).

For a complete end-to-end walkthrough (how a realistic feature task moves from start to finish) and the 10 most common pitfalls for newcomers, see [FAQ.md](FAQ.md).

## Run the Coordination Runtime

Run these commands from the repository root with Python 3.10+. The core CLI has no third-party dependencies.

```bash
python3 -B manage.py status --json
python3 -B manage.py guide --json
python3 -B manage.py gate check-role --author claude --reviewer deepseek
```

- [`src/cowork/`](src/cowork/) implements configuration validation, task routing, dispatch, the PM board, session binding, quotas, and caching. [`manage.py`](manage.py) is the local CLI entry point.
- [`gate.py`](src/cowork/gate.py) and [`dispatch.py`](src/cowork/dispatch.py) enforce Code-First role, dispatch, and delivery checks. Reviews use a read-only channel from a different model family. DeepSeek uses `deepseek_ro` for reviews. `deepseek_rw` is available for gated code and script tasks.
- [`mcp_server.py`](src/cowork/mcp_server.py) exposes synchronous dispatch, async jobs, read-only review, and policy checks. Install the optional dependencies with `python3 -m pip install -e '.[mcp]'`, then configure your local MCP client to run `python3 -B tools/cowork_mcp.py --transport stdio`. See the [feature map](references/feature-map.md) for HTTP and the tool list.
- [`config/team.json`](config/team.json) contains sanitized member, model, review-family, and routing settings. [`config/guide.json`](config/guide.json) documents the workflow. All members start enabled. Install and configure the corresponding CLIs to dispatch work. Runtime records stay in local directories such as `state/` and `runs/`.

## Visual Overview

Open `docs/index.html` directly to browse members, routing, review workflows, and model settings offline. The page ships with SVG artwork and Mermaid. To serve it with GitHub Pages, select the branch's `/docs` folder as the source.

```bash
python3 -B tools/sync_code_first_skill.py
python3 -B tools/render_compendium_html.py --out docs/index.html
```

The public page uses repository configuration and excludes local sessions and quota state.

## Repository Structure

```text
.
├── README.md                  # Project overview (简体中文)
├── README.en.md               # Project overview (English)
├── FAQ.md                     # 5-minute walkthrough + 10 common-pitfall FAQs
├── SOP.template.md            # Collaboration SOP template (six-step loop, traffic lights, logging)
├── Team.template.md           # Team members & channels template (fill-in-the-blank placeholders)
├── PROJECTS.template.md       # Project registry template
├── GLOBAL_RULE.snippet.md     # Compact snippet to paste into global rules files
├── manage.py                  # CLI entry point
├── src/cowork/                # Runtime, Code-First gates, and MCP server
├── config/                    # Members, routing, guide, and DeepSeek profiles
├── .agents/skills/            # Code-First collaboration skill
├── references/                # Feature and command index
├── tools/                     # MCP launch, skill sync, and page generation
├── tests/                     # Unit tests
├── docs/                      # GitHub Pages and offline assets
├── CONTRIBUTING.md            # Contribution guidelines and requirements
├── CHANGELOG.md               # Version history
├── LICENSE                    # MIT
├── .gitignore
└── tasks/
    ├── README.md              # Task audit-trail directory spec (brief / thread / report / visual_spec)
    └── visual_spec.template.md # Visual baseline template (visual and interactive tasks)
```

## Keep Private Logs Out of Public Repositories

`.gitignore` ignores `tasks/20*` by default, keeping only `tasks/README.md`. However, it does **not** ignore historical files that are already tracked. When applying this template to an existing repository, check before publishing:

```bash
git ls-files 'tasks/20*'
```

If this outputs any paths, those files are already tracked by Git. Review them first and untrack them with `git rm --cached -r`. If sensitive information has already entered your commit history, rewrite history separately before making the repository public.

All bracketed placeholders in the templates (such as `[Member Name]` or `[Project Code]`) are meant to be filled in by you. Never commit credentials, personal identifiers, private paths, or business data to public files.

## Contributing

Issues and pull requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before submitting—especially the sanitization requirements and placeholder conventions.

## License

[MIT](LICENSE) © 2026 HelloJiada
