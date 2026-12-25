"""Single source of truth configuration loader and path resolver."""

from __future__ import annotations

import json
import os
import copy
from pathlib import Path
import threading
from typing import Any

from .taxonomy import TASK_GROUPS, TaskKind, get_model_capability, parse_task_kind

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
TEAM_FILE = CONFIG_DIR / "team.json"
GUIDE_FILE = CONFIG_DIR / "guide.json"
DEEPSEEK_PATCH_DIR = CONFIG_DIR / "deepseek_patches"
STATE_DIR = ROOT / "state"
RUNS_DIR = ROOT / "runs"

_TEAM_CACHE: dict[str, dict[tuple[int, int, int, int], dict[str, Any]]] = {}
_TEAM_CACHE_LOCK = threading.Lock()


def expand_path(raw: str | None) -> str | None:
    if not raw:
        return None
    return os.path.expanduser(raw)


def resolve_main_cli(main_cli: str | None, main_session_id: str | None) -> str:
    from . import sessions

    identity = sessions.normalize_main_identity(main_cli, main_session_id) or sessions.get_active_main()
    return identity[0] if identity else ""


def resolve_active_pm(
    team: dict[str, Any] | None = None,
    *,
    main_cli: str | None = None,
    required: bool = True,
) -> str | None:
    team = load_team() if team is None else team
    members = team["members"]
    env_pm = os.environ.get("COWORK_ACTIVE_PM")
    if env_pm is not None:
        if env_pm not in members:
            raise ValueError("active PM must be a known member")
        if members[env_pm].get("paused") is True:
            if required:
                raise ValueError(f"active PM {env_pm} is paused")
            return None
        return env_pm
    if not main_cli:
        main_cli = resolve_main_cli(None, None)
    mapped = team.get("pm_by_main_cli", {}).get(main_cli)
    if mapped is not None:
        if mapped not in members:
            raise ValueError("active PM must be a known member")
        if members[mapped].get("paused") is True:
            if required:
                raise ValueError(f"active PM {mapped} is paused")
            return None
        return mapped
    if required:
        raise ValueError(
            "未声明当前主会话 PM（已取消静态默认兜底）；请先运行 "
            "`python3 -B manage.py sessions claim --main-cli <cli> --session-id <id>` "
            "或设置 COWORK_ACTIVE_PM"
        )
    return None


def _strings(values: Any) -> bool:
    return isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values)


def _expand_cli_task_profiles(
    ident: str,
    cli: dict[str, Any],
    labels: Any,
) -> None:
    """Expand compact task_profile_default/overrides into full 24-entry task_profiles."""
    has_full = "task_profiles" in cli
    has_default = "task_profile_default" in cli
    has_overrides = "task_profile_overrides" in cli
    if has_full:
        if has_default or has_overrides:
            raise ValueError(
                f"members.{ident}.cli: cannot combine task_profiles with task_profile_default/task_profile_overrides"
            )
        return
    if not has_default and not has_overrides:
        return
    if not has_default:
        raise ValueError(f"members.{ident}.cli: task_profile_overrides requires task_profile_default")
    if not isinstance(labels, dict) or len(labels) != 24 or "local" not in labels:
        raise ValueError("task_profile_labels must be an object with 24 entries including 'local'")
    for key, label in labels.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(label, str) or not label.strip():
            raise ValueError(f"task_profile_labels.{key!r} must map to a nonempty string")
    default_cfg = cli["task_profile_default"]
    if not isinstance(default_cfg, dict) or not set(default_cfg).issubset({"model", "effort"}):
        raise ValueError(f"members.{ident}.cli.task_profile_default must be an object with model/effort")
    overrides = cli.get("task_profile_overrides", {})
    if not isinstance(overrides, dict):
        raise ValueError(f"members.{ident}.cli.task_profile_overrides must be an object")
    for key, ov in overrides.items():
        if key not in labels or key == "local":
            raise ValueError(f"members.{ident}.cli.task_profile_overrides: invalid profile {key!r}")
        if not isinstance(ov, dict) or not set(ov).issubset({"model", "effort"}):
            raise ValueError(f"members.{ident}.cli.task_profile_overrides.{key} must be an object with model/effort")
    expanded: dict[str, dict[str, Any]] = {}
    for key, label in labels.items():
        if key == "local":
            expanded[key] = {"label": label, "model": None, "effort": None}
        else:
            row = {
                "label": label,
                "model": default_cfg.get("model"),
                "effort": default_cfg.get("effort"),
            }
            ov = overrides.get(key)
            if isinstance(ov, dict):
                if "model" in ov:
                    row["model"] = ov["model"]
                if "effort" in ov:
                    row["effort"] = ov["effort"]
            expanded[key] = row
    cli["task_profiles"] = expanded
    cli.pop("task_profile_default", None)
    cli.pop("task_profile_overrides", None)


def _validate_task_kinds(groups: Any) -> set[str]:
    if not isinstance(groups, dict) or not groups or not all(
        name.strip() and _strings(values) for name, values in groups.items()
    ):
        raise ValueError("task_kinds must be a nonempty object of string lists")
    expected = {
        group.value: {kind.value for kind in kinds}
        for group, kinds in TASK_GROUPS.items()
    }
    if set(groups) != set(expected) or any(
        set(groups[group]) != kinds or len(groups[group]) != len(kinds)
        for group, kinds in expected.items()
    ):
        raise ValueError(
            "task_kinds must match the code taxonomy groups and task kinds: "
            + ", ".join(f"{group}={','.join(kinds)}" for group, kinds in expected.items())
        )
    return {kind.value for kind in TaskKind}


def _validate_model_capabilities(ident: str, cli: dict[str, Any]) -> None:
    models: set[str] = set()
    for key in ("fixed_model", "default_model"):
        value = cli.get(key)
        if isinstance(value, str) and value.strip():
            models.add(value)
    if isinstance(cli.get("allowed_models"), list):
        models.update(v for v in cli["allowed_models"] if isinstance(v, str))
    routes = cli.get("model_by_task_kind")
    if isinstance(routes, dict):
        models.update(v for v in routes.values() if isinstance(v, str))
    roles = cli.get("model_roles")
    if isinstance(roles, dict):
        models.update(k for k in roles if isinstance(k, str))
    variants = cli.get("long_context_models")
    if isinstance(variants, dict):
        for key, value in variants.items():
            if isinstance(key, str):
                models.add(key)
            if isinstance(value, str):
                models.add(value)
    profiles = cli.get("task_profiles")
    if isinstance(profiles, dict):
        for row in profiles.values():
            if isinstance(row, dict) and isinstance(row.get("model"), str):
                models.add(row["model"])
    caps = {}
    for model_id in sorted(models):
        try:
            caps[model_id] = get_model_capability(model_id)
        except ValueError as exc:
            raise ValueError(f"members.{ident}.cli: {exc}") from exc
    effort_routes = cli.get("effort_by_task_kind")
    if isinstance(routes, dict) and isinstance(effort_routes, dict):
        for kind, model_id in routes.items():
            cap = caps.get(model_id)
            if cap is None:
                continue
            try:
                kind_obj = parse_task_kind(kind)
            except ValueError:
                continue
            if kind_obj.value not in cap.supported_task_kinds:
                raise ValueError(
                    f"members.{ident}.cli.model_by_task_kind.{kind}: 模型 {model_id} 不支持任务类型 {kind!r}"
                )
            effort = effort_routes.get(kind)
            if effort is not None and (not cap.reasoning or effort not in cap.supported_effort_levels):
                raise ValueError(
                    f"members.{ident}.cli: 模型 {model_id} 不支持思考深度 {effort!r}（任务 {kind}）"
                )
    if isinstance(profiles, dict):
        for key, row in profiles.items():
            if not isinstance(row, dict) or row.get("model") is None:
                continue
            cap = caps.get(row["model"])
            effort = row.get("effort")
            if cap is not None and effort is not None:
                if not cap.reasoning or effort not in cap.supported_effort_levels:
                    raise ValueError(
                        f"members.{ident}.cli.task_profiles.{key}: 模型 {row['model']} 不支持思考深度 {effort!r}"
                    )
    worker_levels = cli.get("worker_effort_levels")
    if _strings(worker_levels):
        fixed = cli.get("fixed_model")
        if isinstance(fixed, str) and fixed in caps:
            cap = caps[fixed]
            if any(level not in cap.supported_effort_levels for level in worker_levels):
                raise ValueError(
                    f"members.{ident}.cli.worker_effort_levels 超出模型 {fixed} 能力 "
                    f"{list(cap.supported_effort_levels)}"
                )
        else:
            for level in worker_levels:
                if not any(level in cap.supported_effort_levels for cap in caps.values() if cap.reasoning):
                    raise ValueError(f"members.{ident}.cli.worker_effort_levels 含无模型支持的思考深度 {level!r}")
    default_model = cli.get("default_model")
    default_effort = cli.get("default_effort")
    if default_model in caps and default_effort is not None:
        cap = caps[default_model]
        if cap.reasoning and default_effort not in cap.supported_effort_levels:
            raise ValueError(
                f"members.{ident}.cli.default_effort {default_effort!r} 超出模型 {default_model} 能力"
            )


def load_team(path: Path | str | None = None) -> dict[str, Any]:
    target = (Path(path) if path is not None else TEAM_FILE).resolve()
    stat = target.stat()
    resolved_path = str(target)
    cache_key = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    with _TEAM_CACHE_LOCK:
        cached = _TEAM_CACHE.get(resolved_path, {}).get(cache_key)
    if cached is not None:
        return copy.deepcopy(cached)
    with target.open(encoding="utf-8") as source:
        data = json.load(source)
    if not isinstance(data, dict) or not isinstance(data.get("members"), dict) or not data["members"]:
        raise ValueError("team members must be a nonempty object")
    members = data["members"]
    groups = data.get("task_kinds")
    known_kinds = _validate_task_kinds(groups)
    reserved_names = set(members)
    task_profile_labels = data.get("task_profile_labels")
    known_dispatch_names = set(members)
    for ident, member in members.items():
        if isinstance(member, dict) and isinstance(member.get("cli"), dict):
            variants = member["cli"].get("variants")
            if isinstance(variants, dict):
                known_dispatch_names.update(k for k in variants if isinstance(k, str) and k.strip())
    for ident, member in members.items():
        if not isinstance(ident, str) or not ident.strip() or not isinstance(member, dict):
            raise ValueError("invalid member")
        for field in ("name", "channel", "family"):
            if not isinstance(member.get(field), str) or not member[field].strip():
                raise ValueError("invalid member " + field)
        if member["family"] != member["family"].strip().lower():
            raise ValueError("family must be normalized lowercase")
        if "tier" in member and member["tier"] not in ("core", "peripheral"):
            raise ValueError(f"members.{ident}.tier must be 'core' or 'peripheral'")
        if "paused" in member and not isinstance(member["paused"], bool):
            raise ValueError(f"members.{ident}.paused must be a boolean")
        if "hidden" in member and not isinstance(member["hidden"], bool):
            raise ValueError(f"members.{ident}.hidden must be a boolean")
        if member.get("hidden") is True and member.get("paused") is not True:
            raise ValueError(f"members.{ident}.hidden requires paused=true")
        if "paused_reason" in member:
            reason = member["paused_reason"]
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"members.{ident}.paused_reason must be a nonempty string")
            if member.get("paused") is not True:
                raise ValueError(f"members.{ident}.paused_reason requires paused=true")
        if "quota_status" in member:
            q_status = member["quota_status"]
            if not isinstance(q_status, str) or q_status not in ("normal", "low"):
                raise ValueError(f"members.{ident}.quota_status must be 'normal' or 'low'")
        if "quota_note" in member:
            q_note = member["quota_note"]
            if not isinstance(q_note, str) or not q_note.strip():
                raise ValueError(f"members.{ident}.quota_note must be a nonempty string")
            if member.get("quota_status") != "low":
                raise ValueError(f"members.{ident}.quota_note requires quota_status='low'")
        if "avoid_windows" in member:
            aw = member["avoid_windows"]
            if not isinstance(aw, dict):
                raise ValueError(f"members.{ident}.avoid_windows must be an object")
            tz_name = aw.get("timezone")
            if not isinstance(tz_name, str) or not tz_name.strip():
                raise ValueError(f"members.{ident}.avoid_windows.timezone must be a nonempty string")
            weekdays = aw.get("weekdays")
            if (
                not isinstance(weekdays, list)
                or not weekdays
                or any(type(d) is not int or d < 1 or d > 7 for d in weekdays)
            ):
                raise ValueError(f"members.{ident}.avoid_windows.weekdays must be ints in 1..7")
            ranges = aw.get("ranges")
            if not isinstance(ranges, list) or not ranges or not _strings(ranges):
                raise ValueError(f"members.{ident}.avoid_windows.ranges must be nonempty HH:MM-HH:MM strings")
            for item in ranges:
                parts = item.split("-")
                if len(parts) != 2 or any(len(p) != 5 or p[2] != ":" or not (p[:2].isdigit() and p[3:].isdigit()) for p in parts):
                    raise ValueError(f"members.{ident}.avoid_windows.ranges invalid item: {item!r}")
                s_h, s_m = int(parts[0][:2]), int(parts[0][3:])
                e_h, e_m = int(parts[1][:2]), int(parts[1][3:])
                if not (0 <= s_h <= 23 and 0 <= s_m <= 59 and 0 <= e_h <= 24 and 0 <= e_m <= 59 and (e_h < 24 or e_m == 0) and (s_h * 60 + s_m) < (e_h * 60 + e_m)):
                    raise ValueError(f"members.{ident}.avoid_windows.ranges invalid bounds: {item!r}")
            if "note" in aw and (not isinstance(aw["note"], str) or not aw["note"].strip()):
                raise ValueError(f"members.{ident}.avoid_windows.note must be a nonempty string")
        for field in ("aliases", "reviewer_families"):
            if field in member and (not member[field] or not _strings(member[field])):
                raise ValueError(f"members.{ident}.{field} must be a nonempty string list")
        for alias in member.get("aliases", ()):
            if alias in reserved_names:
                raise ValueError(f"duplicate member ID or alias: {alias}")
            reserved_names.add(alias)
        cli = member.get("cli")
        if isinstance(cli, dict):
            _expand_cli_task_profiles(ident, cli, task_profile_labels)
        if isinstance(cli, dict) and (cli.get("dynamic_effort") or any(
            key in cli for key in ("effort_levels", "default_effort", "effort_by_task_kind")
        )):
            levels = cli.get("effort_levels")
            if not levels or not _strings(levels):
                raise ValueError(f"members.{ident}.cli.effort_levels must be a nonempty string list")
            if cli.get("default_effort") not in levels:
                raise ValueError(f"members.{ident}.cli.default_effort must be in effort_levels")
        if isinstance(cli, dict) and "model_by_task_kind" in cli:
            models = cli.get("allowed_models")
            routes = cli["model_by_task_kind"]
            if (not cli.get("dynamic_model") or not _strings(models) or cli.get("default_model") not in models
                    or any(m.startswith("-") or m.split() != [m] for m in models)
                    or not isinstance(routes, dict) or not routes
                    or any(k not in known_kinds or v not in models for k, v in routes.items())):
                raise ValueError(f"members.{ident}.cli.model_by_task_kind must use known tasks and allowed_models")
        if isinstance(cli, dict) and "effort_by_task_kind" in cli:
            routes = cli["effort_by_task_kind"]
            field = f"members.{ident}.cli.effort_by_task_kind"
            if not isinstance(routes, dict):
                raise ValueError(f"{field} must be an object")
            for kind, level in routes.items():
                if kind not in known_kinds:
                    raise ValueError(f"{field}: unknown task_kind {kind!r}")
                if level not in levels:
                    raise ValueError(f"{field}.{kind}: invalid effort {level!r}")
        if isinstance(cli, dict) and "worker_effort_levels" in cli:
            worker = cli["worker_effort_levels"]
            if (not _strings(worker) or worker != [e for e in levels if e not in ("max", "xhigh")]
                    or cli.get("default_effort") not in worker
                    or any(e not in worker for e in cli.get("effort_by_task_kind", {}).values())):
                raise ValueError(f"invalid {ident}.cli.worker_effort_levels")
            profiles = cli.get("task_profiles")
            if not isinstance(profiles, dict) or len(profiles) != 24 or "local" not in profiles:
                raise ValueError(f"invalid {ident}.cli.task_profiles")
            models = cli.get("allowed_models", [cli.get("fixed_model")])
            for key, row in profiles.items():
                if not isinstance(row, dict) or not isinstance(row.get("label"), str) or not row["label"].strip():
                    raise ValueError(f"invalid {ident}.cli.task_profiles.{key}")
                model, depth = row.get("model"), row.get("effort")
                if key == "local":
                    valid = model is None and depth is None
                else:
                    cap = None
                    if isinstance(model, str):
                        try:
                            cap = get_model_capability(model)
                        except ValueError:
                            cap = None
                    non_reasoning = cap is not None and not cap.reasoning
                    valid = model in models and (depth is None if non_reasoning else depth in worker)
                    if valid and ident in ("antigravity", "agy_worker"):
                        valid = model.endswith("-" + depth)
                if not valid:
                    raise ValueError(f"invalid {ident}.cli.task_profiles.{key}")
        if ident == "claude" and isinstance(cli, dict) and "task_profiles" in cli:
            profiles = cli["task_profiles"]
            roles = cli.get("model_roles")
            variants = cli.get("long_context_models")
            if (not isinstance(roles, dict) or not isinstance(variants, dict)
                    or not all(isinstance(v, str) and v.strip() for v in roles.values())
                    or any(k.endswith("[1M]") for k in roles)
                    or any(k not in roles or v != k + "[1M]" for k, v in variants.items())
                    or set(cli.get("allowed_models", [])) != set(roles) | set(variants.values())
                    or cli.get("default_model") not in roles
                    or any(v not in roles for v in cli.get("model_by_task_kind", {}).values())):
                raise ValueError("invalid claude.cli.model_roles or long_context_models")
            if not isinstance(profiles, dict) or "local" not in profiles:
                raise ValueError("invalid claude.cli.task_profiles")
            for key, item in profiles.items():
                if (not isinstance(item, dict) or not isinstance(item.get("label"), str)
                        or not item["label"].strip() or not key.strip()
                        or (key == "local" and (item.get("model") is not None or item.get("effort") is not None))
                        or (key != "local" and (item.get("model") not in list(roles)
                                                or item.get("effort") not in cli.get("effort_levels", [])))):
                    raise ValueError(f"invalid claude.cli.task_profiles.{key}")
        if isinstance(cli, dict) and "session_binding" in cli:
            binding = cli["session_binding"]
            if (
                not isinstance(binding, dict)
                or binding.get("protocol") not in (
                    "codex", "claude", "pi", "agy", "quick", "grok",
                    "doubao", "codebuddy",
                )
                or set(binding) - {"protocol"}
            ):
                raise ValueError(
                    f"members.{ident}.cli.session_binding must contain protocol codex, claude, pi, agy, quick, grok, doubao or codebuddy"
                )
        if isinstance(cli, dict):
            _validate_model_capabilities(ident, cli)
        web_cfg = member.get("web")
        if web_cfg is not None:
            _validate_web_config(ident, web_cfg, known_kinds)
    from . import budget as _budget
    _budget.validate_budget_config(data.get("budget"), members)
    if "pm" in data and data.get("pm") is not None and data.get("pm") not in members:
        raise ValueError("configured PM must be a member")
    policies = data.get("policies")
    if (
        not isinstance(policies, dict)
        or policies.get("pm_cannot_author") is not True
        or policies.get("require_cross_family_review") is not True
    ):
        raise ValueError("required team policies must be enabled")
    if "block_pm_self_cli_dispatch" in policies and not isinstance(policies["block_pm_self_cli_dispatch"], bool):
        raise ValueError("policies.block_pm_self_cli_dispatch must be a boolean")
    if "fix_on_error" in policies and not isinstance(policies["fix_on_error"], bool):
        raise ValueError("policies.fix_on_error must be a boolean")
    if "skip_member_only_when" in policies:
        allowed_skip = policies["skip_member_only_when"]
        if (
            not isinstance(allowed_skip, list)
            or not allowed_skip
            or not _strings(allowed_skip)
            or any(state not in ("paused", "cooldown") for state in allowed_skip)
        ):
            raise ValueError("policies.skip_member_only_when must be a nonempty subset of ['paused', 'cooldown']")
    routing = data.get("pm_by_main_cli", {})
    if not isinstance(routing, dict) or any(
        not key.strip() or not isinstance(pm, str) or pm not in members for key, pm in routing.items()
    ):
        raise ValueError("invalid pm_by_main_cli")
    direct = policies.get("pm_direct_author_by_main_cli", {})
    if not isinstance(direct, dict) or any(
        not isinstance(key, str) or not key.strip()
        or not isinstance(pm, str) or pm not in members
        or routing.get(key) != pm
        for key, pm in direct.items()
    ):
        raise ValueError("invalid pm_direct_author_by_main_cli")
    dispatch_limits = data.get("dispatch_limits")
    if dispatch_limits is not None:
        if not isinstance(dispatch_limits, dict):
            raise ValueError("dispatch_limits must be an object")
        max_chars = dispatch_limits.get("max_return_chars")
        if max_chars is not None and (type(max_chars) is not int or max_chars < 0):
            raise ValueError("dispatch_limits.max_return_chars must be a non-negative integer")
    channel_routing = data.get("channel_routing")
    if channel_routing is not None:
        if not isinstance(channel_routing, dict):
            raise ValueError("channel_routing must be an object")
        for kind, routes in channel_routing.items():
            if kind not in known_kinds:
                raise ValueError(f"channel_routing: unknown task_kind {kind!r}")
            if not routes or not _strings(routes):
                raise ValueError(f"channel_routing.{kind} must be a nonempty string list")
    dispatch_prompts = data.get("dispatch_prompts")
    if dispatch_prompts is not None:
        if not isinstance(dispatch_prompts, dict):
            raise ValueError("dispatch_prompts must be an object")
        member_prefixes = dispatch_prompts.get("member_prefixes")
        if member_prefixes is not None:
            if not isinstance(member_prefixes, dict):
                raise ValueError("dispatch_prompts.member_prefixes must be an object")
            for ident, prefix in member_prefixes.items():
                if ident not in known_dispatch_names:
                    raise ValueError(f"dispatch_prompts.member_prefixes: unknown member {ident!r}")
                if (
                    not isinstance(prefix, str)
                    or not prefix.strip()
                    or prefix.lstrip().startswith("-")
                ):
                    raise ValueError(
                        f"dispatch_prompts.member_prefixes.{ident} must be a nonempty string not starting with '-'"
                    )
        prefix_cfg = dispatch_prompts.get("complex_task_prefix")
        if prefix_cfg is not None:
            if not isinstance(prefix_cfg, dict) or not isinstance(prefix_cfg.get("enabled"), bool):
                raise ValueError("complex_task_prefix.enabled must be a boolean")
            for key, allowed in (("members", members), ("task_kinds", known_kinds)):
                values = prefix_cfg.get(key, [])
                if not _strings(values) or (prefix_cfg["enabled"] and not values) or set(values).difference(allowed):
                    raise ValueError(f"complex_task_prefix.{key} must contain known values")
            if not _strings(prefix_cfg.get("exempt_prompts", [])):
                raise ValueError("complex_task_prefix.exempt_prompts must be a string list")
            if prefix_cfg["enabled"]:
                for str_key in ("dedup_marker", "read_write_prefix", "read_only_prefix"):
                    val = prefix_cfg.get(str_key)
                    if not isinstance(val, str) or not val.strip():
                        raise ValueError(f"complex_task_prefix.{str_key} must be a nonempty string")
                    if str_key.endswith("_prefix") and val.lstrip().startswith("-"):
                        raise ValueError(f"complex_task_prefix.{str_key} cannot start with '-'")
                marker = prefix_cfg["dedup_marker"]
                if marker not in prefix_cfg["read_write_prefix"] or marker not in prefix_cfg["read_only_prefix"]:
                    raise ValueError("complex_task_prefix.dedup_marker must appear in both prefixes")
    with _TEAM_CACHE_LOCK:
        bucket = _TEAM_CACHE.setdefault(resolved_path, {})
        bucket[cache_key] = copy.deepcopy(data)
    return data


def load_guide(path: Path | str | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else GUIDE_FILE
    with target.open(encoding="utf-8") as source:
        data = json.load(source)
    if not isinstance(data, dict) or not isinstance(data.get("sections"), list) or not data["sections"]:
        raise ValueError("guide sections must be a nonempty list of objects")
    if "priority" in data and not _strings(data["priority"]):
        raise ValueError("guide priority must be a string list")
    for section in data["sections"]:
        if (
            not isinstance(section, dict)
            or not isinstance(section.get("title"), str)
            or not section["title"].strip()
            or not _strings(section.get("items"))
            or not section["items"]
        ):
            raise ValueError("each guide section must have a title and nonempty string items")
    notes = data.get("team_notes")
    if notes is not None:
        if not isinstance(notes, dict):
            raise ValueError("guide team_notes must be an object")
        for key in ("dispatch", "orca_bots"):
            if key in notes and not _strings(notes[key]):
                raise ValueError(f"guide team_notes.{key} must be a string list")
        if "effort_routing" in notes and not isinstance(notes["effort_routing"], str):
            raise ValueError("guide team_notes.effort_routing must be a string")
    for key in ("commands",):
        if key in data and not _strings(data[key]):
            raise ValueError(f"guide {key} must be a string list")
    projects = data.get("projects")
    if projects is not None:
        if not isinstance(projects, dict):
            raise ValueError("guide projects must be an object")
        if "registry" in projects and (not isinstance(projects["registry"], str) or not projects["registry"].strip()):
            raise ValueError("guide projects.registry must be a nonempty string")
        for key in ("notes", "commands"):
            if key in projects and not _strings(projects[key]):
                raise ValueError(f"guide projects.{key} must be a string list")
    return data


def _validate_web_config(ident: str, web_cfg: Any, known_kinds: set[str]) -> None:
    if not isinstance(web_cfg, dict):
        raise ValueError(f"members.{ident}.web must be an object")
    url = web_cfg.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ValueError(f"members.{ident}.web.url must be an https:// string")
    allowed = web_cfg.get("allowed_models")
    if not _strings(allowed) or any(m.startswith("-") or m.split() != [m] for m in allowed):
        raise ValueError(f"members.{ident}.web.allowed_models must be a nonempty model list")
    default_model = web_cfg.get("default_model")
    if default_model not in allowed:
        raise ValueError(f"members.{ident}.web.default_model must be in allowed_models")
    ui_models = web_cfg.get("ui_model_labels")
    if (
        not isinstance(ui_models, dict)
        or set(ui_models) != set(allowed)
        or any(not isinstance(v, str) or not v.strip() for v in ui_models.values())
    ):
        raise ValueError(f"members.{ident}.web.ui_model_labels must map every allowed model to a nonempty label")
    roles = web_cfg.get("model_roles")
    if roles is not None:
        if (
            not isinstance(roles, dict)
            or set(roles) != set(allowed)
            or any(not isinstance(v, str) or not v.strip() for v in roles.values())
        ):
            raise ValueError(f"members.{ident}.web.model_roles must map every allowed model to a nonempty role")
    levels = web_cfg.get("effort_levels")
    if not _strings(levels):
        raise ValueError(f"members.{ident}.web.effort_levels must be a nonempty string list")
    worker_levels = web_cfg.get("worker_effort_levels")
    if not _strings(worker_levels) or worker_levels != [e for e in levels if e not in ("max", "xhigh")]:
        raise ValueError(f"members.{ident}.web.worker_effort_levels must match effort_levels excluding xhigh/max")
    default_effort = web_cfg.get("default_effort")
    if default_effort not in worker_levels:
        raise ValueError(f"members.{ident}.web.default_effort must be in worker_effort_levels")
    ui_effort = web_cfg.get("ui_effort_map")
    if not isinstance(ui_effort, dict) or set(ui_effort) != set(levels):
        raise ValueError(f"members.{ident}.web.ui_effort_map must cover all effort_levels")
    seen_ticks: set[int] = set()
    for level_key, spec in ui_effort.items():
        if (
            not isinstance(spec, dict)
            or type(spec.get("tick")) is not int
            or spec["tick"] < 0
            or not isinstance(spec.get("label"), str)
            or not spec["label"].strip()
        ):
            raise ValueError(f"members.{ident}.web.ui_effort_map.{level_key} must have non-negative int tick and label")
        if spec["tick"] in seen_ticks:
            raise ValueError(f"members.{ident}.web.ui_effort_map duplicate tick {spec['tick']}")
        seen_ticks.add(spec["tick"])
    if not isinstance(web_cfg.get("fast_mode"), bool):
        raise ValueError(f"members.{ident}.web.fast_mode must be a boolean")
    caps = {}
    for model_id in sorted(set(allowed)):
        try:
            caps[model_id] = get_model_capability(model_id)
        except ValueError as exc:
            raise ValueError(f"members.{ident}.web: {exc}") from exc
    for model_id, cap in caps.items():
        for level in levels:
            if not cap.reasoning or level not in cap.supported_effort_levels:
                raise ValueError(
                    f"members.{ident}.web: 模型 {model_id} 不支持思考深度 {level!r}"
                )
    model_routes = web_cfg.get("model_by_task_kind")
    if (
        not isinstance(model_routes, dict)
        or not model_routes
        or any(k not in known_kinds or v not in allowed for k, v in model_routes.items())
    ):
        raise ValueError(f"members.{ident}.web.model_by_task_kind must use known task_kinds and allowed_models")
    effort_routes = web_cfg.get("effort_by_task_kind")
    if (
        not isinstance(effort_routes, dict)
        or not effort_routes
        or any(k not in known_kinds or v not in worker_levels for k, v in effort_routes.items())
    ):
        raise ValueError(f"members.{ident}.web.effort_by_task_kind must use known task_kinds and worker_effort_levels")
    profiles = web_cfg.get("task_profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError(f"members.{ident}.web.task_profiles must be a nonempty object")
    for key, row in profiles.items():
        if (
            not isinstance(key, str)
            or not key.strip()
            or not isinstance(row, dict)
            or not isinstance(row.get("label"), str)
            or not row["label"].strip()
            or row.get("model") not in allowed
            or row.get("effort") not in worker_levels
        ):
            raise ValueError(f"members.{ident}.web.task_profiles.{key} is invalid")


def resolve_web_config(
    member_id: str = "chatgpt_web",
    *,
    task_kind: str = "image",
    task_profile: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    fast_mode: bool | None = None,
    resolution: str | None = None,
    aspect_ratio: str | None = None,
    output_count: int | None = None,
    allow_high_effort_override: bool = False,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve model, effort and UI control targets for a configured web channel."""
    team = load_team() if team is None else team
    members = team.get("members") or {}
    if member_id not in members:
        raise ValueError(f"unknown web member: {member_id!r}")
    web_cfg = members[member_id].get("web")
    if not isinstance(web_cfg, dict):
        raise ValueError(f"member {member_id!r} has no web model/effort configuration")
    parse_task_kind(task_kind)
    profiles = web_cfg.get("task_profiles") or {}
    profile_row: dict[str, Any] | None = None
    if task_profile is not None:
        if task_profile not in profiles:
            raise ValueError(
                f"unknown web task_profile {task_profile!r} for {member_id!r} "
                f"(allowed: {sorted(profiles)})"
            )
        profile_row = profiles[task_profile]

    selected_model = (
        model
        if model is not None
        else (
            profile_row["model"]
            if profile_row is not None
            else (web_cfg.get("model_by_task_kind") or {}).get(task_kind, web_cfg["default_model"])
        )
    )
    allowed_models = web_cfg["allowed_models"]
    if selected_model not in allowed_models:
        raise ValueError(
            f"model {selected_model!r} is not in {member_id}.web.allowed_models: {allowed_models}"
        )

    selected_effort = (
        effort
        if effort is not None
        else (
            profile_row["effort"]
            if profile_row is not None
            else (web_cfg.get("effort_by_task_kind") or {}).get(task_kind, web_cfg["default_effort"])
        )
    )
    effort_levels = web_cfg["effort_levels"]
    worker_levels = web_cfg["worker_effort_levels"]
    if selected_effort not in effort_levels:
        raise ValueError(
            f"effort {selected_effort!r} is not in {member_id}.web.effort_levels: {effort_levels}"
        )
    if selected_effort not in worker_levels and not allow_high_effort_override:
        raise ValueError(
            f"effort {selected_effort!r} exceeds automatic cap {worker_levels}; "
            "requires explicit user confirmation (allow_high_effort_override=True)"
        )

    resolved_fast = web_cfg["fast_mode"] if fast_mode is None else bool(fast_mode)
    ui_effort = web_cfg["ui_effort_map"][selected_effort]
    result = {
        "member": member_id,
        "url": web_cfg["url"],
        "task_kind": task_kind,
        "task_profile": task_profile,
        "model": selected_model,
        "ui_model_label": web_cfg["ui_model_labels"][selected_model],
        "effort": selected_effort,
        "ui_effort_label": ui_effort["label"],
        "ui_effort_tick": ui_effort["tick"],
        "fast_mode": resolved_fast,
        "worker_effort_cap": worker_levels[-1],
    }
    allowed_res = web_cfg.get("allowed_resolutions")
    if allowed_res is not None:
        sel_res = (
            resolution
            if resolution is not None
            else (
                profile_row.get("resolution")
                if profile_row is not None and profile_row.get("resolution") is not None
                else web_cfg.get("default_resolution")
            )
        )
        if sel_res is not None and sel_res not in allowed_res:
            raise ValueError(f"resolution {sel_res!r} not in {member_id}.web.allowed_resolutions: {allowed_res}")
        result["resolution"] = sel_res
    allowed_ar = web_cfg.get("allowed_aspect_ratios")
    if allowed_ar is not None:
        sel_ar = (
            aspect_ratio
            if aspect_ratio is not None
            else (
                profile_row.get("aspect_ratio")
                if profile_row is not None and profile_row.get("aspect_ratio") is not None
                else web_cfg.get("default_aspect_ratio")
            )
        )
        if sel_ar is not None and sel_ar not in allowed_ar:
            raise ValueError(f"aspect_ratio {sel_ar!r} not in {member_id}.web.allowed_aspect_ratios: {allowed_ar}")
        result["aspect_ratio"] = sel_ar
    allowed_cnt = web_cfg.get("allowed_output_counts")
    if allowed_cnt is not None:
        sel_cnt = (
            output_count
            if output_count is not None
            else (
                profile_row.get("output_count")
                if profile_row is not None and profile_row.get("output_count") is not None
                else web_cfg.get("default_output_count")
            )
        )
        if sel_cnt is not None and sel_cnt not in allowed_cnt:
            raise ValueError(f"output_count {sel_cnt!r} not in {member_id}.web.allowed_output_counts: {allowed_cnt}")
        result["output_count"] = sel_cnt
    return result


def resolve_member_id(dispatch_name: str, team: dict[str, Any] | None = None) -> str:
    """Map a CLI dispatch variant (e.g. claude_adb, codex_ro) to its canonical member id."""
    team = load_team() if team is None else team
    members = team["members"]
    if dispatch_name in members:
        return dispatch_name
    for ident, cfg in members.items():
        variants = (cfg.get("cli") or {}).get("variants") or {}
        if dispatch_name in variants or dispatch_name in cfg.get("aliases", ()):
            return ident
    raise ValueError(f"unknown member or variant: {dispatch_name}")
