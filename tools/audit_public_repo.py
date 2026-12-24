#!/usr/bin/env python3
"""Read-only public-repository desensitization and documentation audit.

The auditor uses only the Python standard library, never writes to disk, and
returns exit code 1 when any violation is found (0 when the repository is
clean). It scans every non-ignored file (including hidden directories such as
.agents/) for private identifiers, credentials, legacy paths, private-domain
terms, duplicate large files, and broken local Markdown links/anchors.

Run:
    python3 -B tools/audit_public_repo.py --json
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Blocklists
# ---------------------------------------------------------------------------

TEXT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_nickname",
        re.compile(r"小笼包|小汉堡|大米饭|大豆包|小豆包|码伴|克劳德|可乐"),
    ),
    (
        "pinyin_member_id",
        re.compile(
            r"(xiaolongbao|xiaohanbao|damifan|kele|dadoubao|xiaodoubao|maban|kelaode)",
            re.IGNORECASE,
        ),
    ),
    (
        "legacy_identity_or_path",
        re.compile(r"HelloJiada|/Users/jade|com\.jade\.", re.IGNORECASE),
    ),
    (
        "private_domain_term",
        re.compile(
            r"workspace_cli|6 personal projects|个人项目运维手册|双端工程|toutiao|xiaohongshu|feishu|~/.codex|ds deepseek|省着用",
            re.IGNORECASE,
        ),
    ),
    (
        "secret_or_private_ip",
        re.compile(
            r"sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{16,}|AIza[0-9A-Za-z\-_]{20,}|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+",
            re.IGNORECASE,
        ),
    ),
)

# The auditor contains the blocklist literals themselves; only that exact file
# is exempt from its own content scan. Negative-test fixture lines in the two
# listed test files are exempt only when explicitly marked as fixtures.
SELF_REL_PATH = "tools/audit_public_repo.py"
FIXTURE_EXEMPT_FILES = frozenset({
    "tests/test_public_audit.py",
    "tests/test_compendium_render.py",
})
FIXTURE_EXEMPT_MARKER = "# audit-exempt"

# Markdown files whose local relative links and anchors are validated.
MARKDOWN_LINK_FILES = ("README.md", "README.en.md", "CHANGELOG.md", "FAQ.md")

# Third-party minified bundles are large generated artifacts; skip content
# scanning for them while still checking their path.
def _is_minified_bundle(rel_path: str) -> bool:
    return rel_path.endswith(".min.js")


DUPLICATE_MIN_BYTES = 1024 * 1024  # strictly greater than 1 MB


# ---------------------------------------------------------------------------
# .gitignore handling
# ---------------------------------------------------------------------------


class IgnoreRules:
    """Small, dependency-free subset of .gitignore matching sufficient for audits."""

    def __init__(self, lines: Iterable[str]) -> None:
        self.rules: list[tuple[bool, bool, bool, str]] = []
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            negated = False
            if line.startswith("!"):
                negated = True
                line = line[1:]
            if not line:
                continue
            anchored = line.startswith("/")
            if anchored:
                line = line[1:]
            dir_only = line.endswith("/")
            if dir_only:
                line = line.rstrip("/")
            if not line:
                continue
            self.rules.append((negated, anchored, dir_only, line))

    @classmethod
    def for_root(cls, root: Path) -> "IgnoreRules":
        ignore_file = root / ".gitignore"
        try:
            lines = ignore_file.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            lines = []
        return cls(lines)

    @staticmethod
    def _match_segments(pattern_parts: list[str], path_parts: list[str]) -> bool:
        if not pattern_parts:
            return not path_parts
        head = pattern_parts[0]
        if head == "**":
            if IgnoreRules._match_segments(pattern_parts[1:], path_parts):
                return True
            return bool(path_parts) and IgnoreRules._match_segments(pattern_parts, path_parts[1:])
        if not path_parts:
            return False
        if not fnmatch.fnmatchcase(path_parts[0], head):
            return False
        return IgnoreRules._match_segments(pattern_parts[1:], path_parts[1:])

    @staticmethod
    def _pattern_matches(pattern: str, path_parts: list[str], anchored: bool) -> bool:
        pat_parts = pattern.split("/")
        if anchored:
            return IgnoreRules._match_segments(pat_parts, path_parts)
        if "/" in pattern:
            # A pattern containing a slash is relative to the repository root.
            return IgnoreRules._match_segments(pat_parts, path_parts)
        # A bare basename pattern matches any path component.
        return any(fnmatch.fnmatchcase(part, pattern) for part in path_parts)

    def is_ignored(self, rel_path: str, is_dir: bool) -> bool:
        parts = [p for p in rel_path.split("/") if p]
        if not parts:
            return False
        ignored = False
        for negated, anchored, dir_only, pattern in self.rules:
            matched = False
            if dir_only:
                # Directory-only patterns match directories, and therefore
                # everything beneath a matched ancestor directory.
                limit = len(parts) if is_dir else len(parts) - 1
                prefixes = [parts[:i] for i in range(1, limit + 1)]
                for prefix in prefixes:
                    if self._pattern_matches(pattern, prefix, anchored):
                        matched = True
                        break
            else:
                # Non-directory patterns may match the file itself or any
                # ancestor directory (ignoring everything below that directory).
                prefixes = [parts[:i] for i in range(1, len(parts) + 1)]
                for prefix in prefixes:
                    if self._pattern_matches(pattern, prefix, anchored):
                        matched = True
                        break
            if matched:
                ignored = not negated
        return ignored


def iter_repo_files(root: Path, ignore: IgnoreRules) -> Iterable[tuple[str, Path]]:
    """Yield (repo-relative POSIX path, absolute path) in deterministic order."""
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(root).as_posix()
        prefix = "" if rel_dir == "." else rel_dir + "/"

        # Never walk .git, and prune ignored directories unless they are
        # explicitly re-included by a later negation rule. Hidden directories
        # like .agents/ are intentionally kept.
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            if name == ".git":
                continue
            rel = prefix + name
            if ignore.is_ignored(rel, is_dir=True):
                # If a negation rule explicitly targets a child of this
                # directory, keep walking so the child can be considered.
                child_negated = any(
                    negated and ignore._pattern_matches(pattern, rel.split("/"), anchored)
                    for negated, anchored, _dir_only, pattern in ignore.rules
                )
                if child_negated:
                    kept_dirs.append(name)
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            rel = prefix + name
            if ignore.is_ignored(rel, is_dir=False):
                continue
            yield rel, current / name


# ---------------------------------------------------------------------------
# Content and duplicate-file checks
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> str | None:
    """Return UTF-8 text for regular text files; return None for binaries."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _scan_line(rel_path: str, line_no: int, line: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for category, pattern in TEXT_RULES:
        for match in pattern.finditer(line):
            findings.append(
                {
                    "kind": "blocked_term",
                    "category": category,
                    "path": rel_path,
                    "line": line_no,
                    "match": match.group(0),
                    "message": f"blocked {category}: {match.group(0)!r}",
                }
            )
    return findings


def _scan_content(rel_path: str, path: Path) -> list[dict[str, Any]]:
    if rel_path == SELF_REL_PATH:
        return []
    text = _read_text(path)
    if text is None:
        return []
    findings: list[dict[str, Any]] = []
    exempt_file = rel_path in FIXTURE_EXEMPT_FILES
    for line_no, line in enumerate(text.splitlines(), 1):
        if exempt_file and FIXTURE_EXEMPT_MARKER in line:
            continue
        findings.extend(_scan_line(rel_path, line_no, line))
    return findings


def _scan_path(rel_path: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for category, pattern in TEXT_RULES:
        for match in pattern.finditer(rel_path):
            findings.append(
                {
                    "kind": "blocked_path",
                    "category": category,
                    "path": rel_path,
                    "line": None,
                    "match": match.group(0),
                    "message": f"blocked {category} in path: {match.group(0)!r}",
                }
            )
    return findings


def _find_duplicate_large_files(
    root: Path, files: list[tuple[str, Path]]
) -> list[dict[str, Any]]:
    by_digest: dict[str, list[str]] = {}
    for rel_path, path in files:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size <= DUPLICATE_MIN_BYTES:
            continue
        digest = hashlib.sha256()
        try:
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            continue
        by_digest.setdefault(digest.hexdigest(), []).append(rel_path)
    findings: list[dict[str, Any]] = []
    for digest, paths in sorted(by_digest.items()):
        if len(paths) < 2:
            continue
        findings.append(
            {
                "kind": "duplicate_large_file",
                "path": paths[0],
                "line": None,
                "match": digest,
                "paths": sorted(paths),
                "message": f"duplicate files >1 MB with sha256 {digest}: {', '.join(sorted(paths))}",
            }
        )
    return findings


# ---------------------------------------------------------------------------
# Markdown link and anchor validation
# ---------------------------------------------------------------------------


def _mask_fenced_code_blocks(lines: list[str]) -> list[str]:
    """Blank out fenced code blocks while preserving line numbering."""
    masked: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in lines:
        if fence_char is None:
            match = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
            if match:
                fence_char = match.group(1)[0]
                fence_len = len(match.group(1))
                masked.append("")
                continue
            masked.append(line)
        else:
            closing = re.match(r"^\s{0,3}(" + re.escape(fence_char) + r"{" + str(fence_len) + r",})\s*$", line)
            if closing:
                fence_char = None
                fence_len = 0
            masked.append("")
    return masked


def _strip_inline_code(line: str) -> str:
    return re.sub(r"`+[^`]*`+", lambda m: " " * len(m.group(0)), line)


def github_heading_slug(text: str) -> str:
    """Approximate GitHub's heading slug algorithm."""
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = text.strip().lower()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = re.sub(r"\s+", "-", text)
    return text


def _extract_headings(lines: list[str]) -> set[str]:
    masked = _mask_fenced_code_blocks(lines)
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    for idx, line in enumerate(masked):
        text: str | None = None
        atx = re.match(r"^\s{0,3}(#{1,6})\s+(.+?)\s*$", line)
        if atx:
            text = atx.group(2)
            text = re.sub(r"\s+#+\s*$", "", text).strip()
        else:
            # Setext headings: underlined with === or ---.
            if idx + 1 < len(masked) and line.strip() and not line.lstrip().startswith(("-", "*", "+", ">")):
                underline = masked[idx + 1]
                if re.match(r"^\s{0,3}(=+|-+)\s*$", underline):
                    text = line.strip()
        if not text:
            continue
        base = github_heading_slug(text)
        if not base:
            continue
        count = counts.get(base, 0)
        slug = base if count == 0 else f"{base}-{count}"
        counts[base] = count + 1
        slugs.add(slug)
    return slugs


def _extract_links(line: str) -> list[str]:
    cleaned = _strip_inline_code(line)
    targets: list[str] = []
    inline = re.compile(r"!?\[[^\]]*\]\(\s*(<[^>]*>|[^\s)]+)(?:\s+[^)]*)?\)")
    for match in inline.finditer(cleaned):
        target = match.group(1).strip()
        if target.startswith("<") and target.endswith(">"):
            target = target[1:-1].strip()
        targets.append(target)
    ref_def = re.match(r"^\s{0,3}\[[^\]]+\]:\s*(\S+)", cleaned)
    if ref_def:
        target = ref_def.group(1).strip()
        if target.startswith("<") and target.endswith(">"):
            target = target[1:-1].strip()
        targets.append(target)
    return targets


def _is_external_target(target: str) -> bool:
    if target.startswith(("//", "/")):
        return True
    return bool(re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target))


def _check_markdown_links(root: Path) -> list[dict[str, Any]]:
    root = root.resolve()
    findings: list[dict[str, Any]] = []
    heading_cache: dict[Path, set[str]] = {}

    def anchors_for(path: Path) -> set[str]:
        resolved = path.resolve()
        if resolved not in heading_cache:
            text = _read_text(resolved)
            if text is None:
                heading_cache[resolved] = set()
            else:
                heading_cache[resolved] = _extract_headings(text.splitlines())
        return heading_cache[resolved]

    for rel_name in MARKDOWN_LINK_FILES:
        md_path = root / rel_name
        if not md_path.is_file():
            continue
        text = _read_text(md_path)
        if text is None:
            continue
        lines = text.splitlines()
        masked = _mask_fenced_code_blocks(lines)
        for line_no, line in enumerate(masked, 1):
            if not line:
                continue
            for raw_target in _extract_links(line):
                target = raw_target.strip()
                if not target or _is_external_target(target):
                    continue
                path_part, _, fragment = target.partition("#")
                path_part = urllib.parse.unquote(path_part)
                fragment = urllib.parse.unquote(fragment)
                if not path_part:
                    # Same-file anchor link.
                    if fragment and fragment not in anchors_for(md_path):
                        findings.append(
                            {
                                "kind": "broken_anchor",
                                "path": rel_name,
                                "line": line_no,
                                "match": target,
                                "message": f"missing anchor #{fragment} in {rel_name}",
                            }
                        )
                    continue

                # Drop a query string if present in the path portion.
                path_part = path_part.split("?", 1)[0]
                if not path_part:
                    continue
                resolved = (md_path.parent / path_part).resolve()
                if not resolved.exists():
                    findings.append(
                        {
                            "kind": "broken_link",
                            "path": rel_name,
                            "line": line_no,
                            "match": target,
                            "message": f"broken relative link: {target}",
                        }
                    )
                    continue
                if fragment and resolved.is_file() and resolved.suffix.lower() == ".md":
                    if fragment not in anchors_for(resolved):
                        findings.append(
                            {
                                "kind": "broken_anchor",
                                "path": rel_name,
                                "line": line_no,
                                "match": target,
                                "message": f"missing anchor #{fragment} in {rel_name} -> {path_part}",
                            }
                        )
    return findings


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def audit_repo(root: str | Path = REPO_ROOT) -> dict[str, Any]:
    """Audit *root* read-only and return a JSON-serializable report."""
    root_path = Path(root)
    ignore = IgnoreRules.for_root(root_path)
    files = list(iter_repo_files(root_path, ignore))

    violations: list[dict[str, Any]] = []
    for rel_path, path in files:
        violations.extend(_scan_path(rel_path))
        if not _is_minified_bundle(rel_path):
            violations.extend(_scan_content(rel_path, path))

    violations.extend(_find_duplicate_large_files(root_path, files))
    violations.extend(_check_markdown_links(root_path))

    by_kind: dict[str, int] = {}
    for violation in violations:
        kind = violation.get("kind", "unknown")
        by_kind[kind] = by_kind.get(kind, 0) + 1

    return {
        "ok": not violations,
        "root": str(root_path.resolve()),
        "scanned_files": len(files),
        "violation_count": len(violations),
        "violations": violations,
        "summary": dict(sorted(by_kind.items())),
    }


def _render_text(report: dict[str, Any]) -> str:
    lines = [
        f"public repo audit: {'PASS' if report['ok'] else 'FAIL'}",
        f"root: {report['root']}",
        f"scanned_files: {report['scanned_files']}",
        f"violations: {report['violation_count']}",
    ]
    for item in report["violations"]:
        location = item["path"]
        if item.get("line") is not None:
            location += f":{item['line']}"
        lines.append(f"- [{item['kind']}] {location}: {item['message']}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(REPO_ROOT), help="repository root to audit")
    parser.add_argument("--json", action="store_true", help="output machine-readable JSON")
    args = parser.parse_args(argv)
    report = audit_repo(args.root)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(_render_text(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
