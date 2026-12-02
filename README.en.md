# The Co-Work Compendium

[简体中文](README.md) | **English**

**A drop-in multi-AI collaboration template: align multiple assistants on a single workflow to decompose, divide, peer-review, and log their work—delivering verifiable, traceable results.**

Vendor- and model-agnostic—tools are pluggable, the rules stay the same.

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
- **Bounded Review** — At most two rounds of read-only peer review, flagging only genuine S1/S2 issues, which are fixed by the original implementer.
- **Swap on Failure** — If a member call fails once, switch to another member immediately instead of retrying the same error.
- **Delivery Attribution** — Open every deliverable by stating whether it is a "Solo Recommendation" or "Team Consensus," and report verification results honestly.
- **Traffic-Light Boundaries** — **Green**: execute within agreed scope. **Yellow**: present conclusions, options, and a recommendation, then wait for a decision. **Red**: require explicit approval for that specific action.
- **Stop on Pause** — Halt immediately upon receiving a pause instruction and preserve the current state as-is.
- **Pluggable Members** — Select members based on task fit and current availability; responsibilities are never tied to a specific tool.

## Quick Start

1. Copy the files from this repository into the root of your own collaboration repository.
2. Fill out [Team.template.md](Team.template.md) (members and channels) and [PROJECTS.template.md](PROJECTS.template.md) (project registry) as needed, and use [SOP.template.md](SOP.template.md) as your workflow baseline.
3. Add the contents of [GLOBAL_RULE.snippet.md](GLOBAL_RULE.snippet.md) to your primary assistant's global rules file (such as `AGENTS.md`, `CLAUDE.md`, or equivalent) so the rules apply to every session.
4. When starting a medium or large task, create a dated task directory following [tasks/README.md](tasks/README.md): write `brief.md` first, then dispatch, log, verify, and deliver.

For a complete end-to-end walkthrough (how a realistic feature task moves from start to finish) and the 10 most common pitfalls for newcomers, see [FAQ.md](FAQ.md).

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
├── CONTRIBUTING.md            # Contribution guidelines and requirements
├── LICENSE                    # MIT
├── .gitignore
└── tasks/
    └── README.md              # Task audit-trail directory spec (brief / thread / report templates)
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
