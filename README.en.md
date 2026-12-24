<div align="center">

# Co-Work Compendium

**A Code-First Multi-Agent Collaboration Hub with a Native macOS Desktop HUD & Live Web SSE Console**

[![Version](https://img.shields.io/badge/version-3.0.0-10b981?style=flat-square)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.10%2B-3b82f6?style=flat-square)](pyproject.toml)
[![macOS HUD](https://img.shields.io/badge/macOS_HUD-Swift_6_Native-000000?style=flat-square&logo=swift&logoColor=white)](#visual-gallery)
[![MCP](https://img.shields.io/badge/MCP-Streamable_HTTP_%2F_stdio-8b5cf6?style=flat-square)](#quick-start)
[![Tests](https://img.shields.io/badge/tests-495_passed-22c55e?style=flat-square)](tests/)
[![License](https://img.shields.io/badge/license-MIT-64748b?style=flat-square)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · [Changelog](CHANGELOG.md) · [Interactive Compendium](docs/index.html) · [FAQ](FAQ.md)

<br/>

<img src="docs/assets/showcase/hero-overview.png" alt="Co-Work Compendium v3.0 Overview" width="100%" />

</div>

---

## Why Co-Work Compendium?

When you work across multiple AI CLI tools and model subscriptions (Antigravity, Claude Code, Codex, DeepSeek, Doubao, CodeBuddy, AWS Quick, Grok, Pi / Gemini), the real bottleneck is no longer model capability — it is **orchestration visibility, cross-family quality control, and quota hygiene**:

- **Zero visibility**: Which agent is running, how long it has been working, how many tokens it burned, or whether it silently hit a rate limit.
- **Same-family blind spots**: Letting the same model family write and review its own code misses subtle edge cases.
- **Cross-session quota collisions**: Session A hits `429 / usage limit` on a CLI, while Session B keeps dispatching to it blindly.
- **Markdown-only discipline breaks down**: Executable Python gates + a live macOS HUD keep every rule enforced automatically.

**Co-Work Compendium v3.0** brings together a **zero-dependency Code-First Python hub**, a **floating native Swift 6 macOS HUD capsule**, and a **single-file Live Web SSE Console** so multi-agent development feels calm, visual, and controllable.

---

## Live Demo (Animated GIF & 1080p Video)

<div align="center">

### Native macOS HUD Capsule: Origami Dispatch Flight → 9-Member Overview → Member Detail → Cross-Family Return Flight

<img src="docs/assets/showcase/pill-demo.gif" alt="Co-Work Compendium v3.0 Live macOS Pill Demo" width="820" />

<br/>

> **Full 1080p Product Demo Video (23.5s · macOS HUD + Live Web SSE Console + Interactive Compendium + CLI Gates)**:
> - Direct repo file: [`docs/assets/showcase/demo-v3.mp4`](docs/assets/showcase/demo-v3.mp4)
> - Or stream/download from **[GitHub Release v3.0.0](https://github.com/stilljade/cowork-compendium/releases/tag/v3.0.0)**

</div>

---

## What's New in v3.0.0

| Pillar | Capabilities | Entrypoint |
| :--- | :--- | :--- |
| **Native macOS Desktop HUD** | Pure Swift 6 + SwiftUI (zero third-party packages), draggable top capsule; 9 distinct CLI member emblems, dynamic quota progress rings (green/amber/red/dashed), curved origami paper-plane dispatch animations, live speech bubbles, K/M/B count formatting, and 24h token histograms | `python3 -B manage.py pill start` |
| **Live Web SSE Console** | Zero-build single-file HTML + Server-Sent Events, dark/light themes; real-time dispatch stream, 9-CLI health matrix, first-pass delivery rate, cache hit ratio, stacked daily token burn, and live log tail | `python3 -B manage.py ui` |
| **9 CLI + 2 Web Pluggable Adapters** | Unified `WorkerAdapter` protocol covering 9 CLI members (Antigravity, Claude, Codex, DeepSeek, Doubao, CodeBuddy, AWS Quick, Grok, Gemini Pi) plus 2 optional web media channels (Google Flow, ChatGPT Web) — native non-interactive streaming with 100% real token usage accounting | [`src/cowork/adapters/`](src/cowork/adapters/) |
| **Quota Probes, Auto-Cooldown & Peak Windows** | Official provider quota/balance probes; automatic cross-session cooldown recording on `429 / usage limit` (`state/quota_cooldowns.json`); configurable weekday peak soft-avoidance (`avoid_windows`) | `manage.py quota` / `manage.py status --json` |
| **One-Click Foreground Terminal Takeover** | Click **`接管 ↗`** in the HUD or Web Console (or run `manage.py resume`) to launch macOS Terminal directly into the native session ID and bring it to the front | `manage.py resume --task-id <ID>` |
| **Code-First Gates & Lean v3.0 Core** | Hard role/cross-family checks (`gate check-role`) and delivery evidence verification (`gate check-delivery`); 4-phase slimming removed **7,700+ net lines** (legacy SQLite mirror & terminal screen-scraping) in favor of a thread-safe `(inode, mtime_ns, size)` in-process ledger cache | `manage.py gate` / `manage.py check --json` |

---

## Visual Gallery

<table>
  <tr>
    <td colspan="2" align="center">
      <b>Native macOS HUD · Origami Paper-Plane Dispatch Flight & Live Speech Bubble</b><br/><br/>
      <img src="docs/assets/showcase/pill-flight.png" alt="macOS Pill Origami Flight" width="100%" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <b>9-Member Team Overview (Quotas, K/M/B Counts & 24h Tokens)</b><br/><br/>
      <img src="docs/assets/showcase/pill-team.png" alt="macOS Pill Team Overview" width="100%" />
    </td>
    <td width="50%" align="center" valign="top">
      <b>Member Detail Card (Balance Probe, Cache Hit & Terminal Takeover ↗)</b><br/><br/>
      <img src="docs/assets/showcase/pill-member.png" alt="macOS Pill Member Detail" width="100%" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <b>Live Web SSE Console (Dark Mode · Real-Time Stream Connected)</b><br/><br/>
      <img src="docs/assets/showcase/web-dashboard.png" alt="Live Web SSE Dashboard" width="100%" />
    </td>
    <td width="50%" align="center" valign="top">
      <b>Offline-Ready Interactive Compendium (9 Minimalist Geometric Member SVGs)</b><br/><br/>
      <img src="docs/assets/showcase/docs-compendium.png" alt="Interactive Compendium" width="100%" />
    </td>
  </tr>
</table>

---

## Quick Start

### Prerequisites

- **Python 3.10+**: Core CLI, gates, ledger, routing, and unit tests depend **only on the Python standard library**.
- **Optional `[mcp]` extras (required for the Live Web SSE Console & macOS HUD)**: Both the **Live Web SSE Console** and the **macOS Desktop HUD Capsule** communicate through the local HTTP MCP server (`127.0.0.1:8765`). Before using them, install the optional `[mcp]` dependency (for example, create `tools/.venv` and install `.[mcp]`), start the server with `bash tools/restart_cowork_http_mcp.sh`, and then run `python3 -B manage.py ui --open` or `python3 -B manage.py pill start`.
- **macOS 14+ & Swift 6 (`swiftc`)**: Only required for the native desktop HUD capsule.
- **Install the member CLIs you actually use**: On first run, `python3 -B manage.py init` scans your machine, shows installed vs. recommended cross-family CLIs, asks which ones to add to your team and who serves as default PM, and hides unselected/uninstalled CLIs from the HUD and Web Console.

### 60-Second Setup

```bash
git clone https://github.com/stilljade/cowork-compendium.git
cd cowork-compendium

# 1. Interactive first-run onboarding: scan local CLIs -> view installed & recommended lists
#    -> pick team members -> assign default PM (unselected/uninstalled CLIs stay hidden)
python3 -B manage.py init
# Read-only preview or non-interactive scripting:
# python3 -B manage.py init --dry-run
# python3 -B manage.py init --members claude,codex --pm claude

# 2. Verify active CLI environment & run full test suite (only checks enabled CLIs)
python3 -B manage.py doctor --json
python3 -B manage.py check --json

# 3. Inspect active PM, live team availability, cooldowns & routing
python3 -B manage.py status --json

# 4. Install optional [mcp] extras & start the local HTTP MCP server (127.0.0.1:8765)
python3 -m venv tools/.venv
tools/.venv/bin/pip install -e ".[mcp]"
bash tools/restart_cowork_http_mcp.sh

# 5. Open the Live Web SSE Console (opens http://127.0.0.1:8765/dashboard)
python3 -B manage.py ui --open

# 6. Launch the Native macOS Top HUD Capsule (incremental build -> connects to 127.0.0.1:8765)
python3 -B manage.py pill start
```

### End-to-End Collaboration Loop

```bash
# Open a task card (writes tasks/<task_id>/brief.md; export thread.md on demand via pm export-thread)
python3 -B manage.py pm start \
  --task-id feat-oauth-pkce \
  --task-kind code \
  --goal "Implement OAuth PKCE refresh flow with concurrency lock" \
  --scope "Modify only src/auth/pkce.py and tests/test_pkce.py" \
  --deliverable "PKCE refresh implementation, concurrency lock, and unit tests" \
  --verify "python3 -B manage.py check --json" \
  --stop "Do not touch unrelated auth modules; do not commit or push" \
  --author antigravity \
  --reviewer doubao

# Enforce cross-family author/reviewer separation before dispatch
python3 -B manage.py gate check-role --author antigravity --reviewer doubao

# Stream live run progress or take over a native CLI session in foreground Terminal
python3 -B manage.py monitor
python3 -B manage.py resume --task-id feat-oauth-pkce

# Verify task card + author log + cross-family read-only review before delivery
python3 -B manage.py gate check-delivery \
  --task-dir tasks/feat-oauth-pkce \
  --author antigravity \
  --reviewer doubao \
  --author-log tasks/feat-oauth-pkce/author.log \
  --review-file tasks/feat-oauth-pkce/review_doubao.md \
  --task-kind code \
  --task-id feat-oauth-pkce \
  --attempt-id <attempt_id>

# Regenerate the offline interactive compendium (docs/index.html)
python3 -B tools/render_compendium_html.py --out docs/index.html
```

---

## Repository Structure (v3.0)

```text
cowork-compendium/
├── manage.py                       # Unified CLI entrypoint (status / pm / gate / quota / monitor / resume / ui / pill / check)
├── config/
│   ├── team.json                   # Single source of truth: 9 CLI members + 2 web media channels, families, model tiers, avoid_windows & policies
│   ├── guide.json                  # Collaboration guide metadata
│   └── deepseek_patches/           # Optional reasoning-effort patch configs
├── src/cowork/
│   ├── cli.py / mcp_server.py      # CLI & MCP Streamable HTTP / stdio bridge
│   ├── dispatch.py / router.py     # Native non-interactive dispatch, scoring & task-profile model selection
│   ├── gate.py / pm.py / reviews.py# Cross-family hard gates, task board & review receipt parser
│   ├── quota.py / provider_quota.py# Cross-session auto-cooldown, low-quota tracking, peak avoidance & official probes
│   ├── budget.py / sessions.py     # Thread-safe (inode, mtime_ns, size) in-process ledger cache & session bindings
│   ├── monitor.py / terminal.py    # Live stream summarizer & foreground macOS Terminal takeover
│   ├── dashboard.py / dashboard.html# Zero-build Live Web SSE Console
│   ├── adapters/                   # 9-CLI pluggable adapters (antigravity / claude / codex / deepseek / doubao / codebuddy / aws_quick / grok / gemini_pi)
│   └── pill/
│       ├── CoWorkPill.swift        # Native Swift 6 + SwiftUI desktop HUD (origami flights, bubbles, cards, 24h chart)
│       ├── manager.py              # Fingerprint build, lifecycle & opt-in login autostart
│       └── assets/                 # HUD member emblem assets
├── docs/
│   ├── index.html                  # Offline interactive compendium
│   ├── vendor/
│   │   └── mermaid.min.js          # Single local offline Mermaid runtime
│   └── assets/
│       ├── members/                # 9 minimalist geometric monochrome member SVGs
│       └── showcase/               # v3.0 Retina screenshots, animated GIF & 1080p demo MP4
├── tools/
│   ├── restart_cowork_http_mcp.sh  # Local HTTP MCP server restart script
│   ├── render_compendium_html.py   # Offline interactive compendium renderer
│   ├── sync_code_first_skill.py    # Team routing block sync utility
│   └── audit_public_repo.py        # Automated public-repo desensitization audit gate
├── tests/                          # 495 unit & integration tests (incl. desensitization gate & Swift 6 release compilation)
└── *.template.md / FAQ.md          # Reusable SOP, team roster, project registry & task templates
```

---

## Templates & Privacy Note

- **Reusable Templates**: [`SOP.template.md`](SOP.template.md) · [`Team.template.md`](Team.template.md) · [`PROJECTS.template.md`](PROJECTS.template.md) · [`GLOBAL_RULE.snippet.md`](GLOBAL_RULE.snippet.md) · [`FAQ.md`](FAQ.md)
- **Feature Index & Releases**: [`references/feature-map.md`](references/feature-map.md) · [`CHANGELOG.md`](CHANGELOG.md)
- **Desensitization**: This public repository contains zero personal paths, account credentials, private projects, or real usage balances. All screenshots, GIFs, and demo videos were captured against an isolated synthetic showcase server.

## License

[MIT](LICENSE)
