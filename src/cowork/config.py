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
POOL_LOCKS_DIR = STATE_DIR / "pool-locks"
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


def resolve_active_pm(team: dict[str, Any] | None = None, *, main_cli: str | None = None) -> str:
    team = load_team() if team is None else team
    members = team["members"]
    env_pm = os.environ.get("COWORK_ACTIVE_PM")
    if env_pm is not None:
        if env_pm not in members:
            raise ValueError("active PM must be a known member")
        if members[env_pm].get("paused") is True:
            raise ValueError(f"active PM {env_pm} is paused")
        return env_pm
    if main_cli is None:
        main_cli = resolve_main_cli(None, None)
    mapped = team.get("pm_by_main_cli", {}).get(main_cli)
    if mapped is not None:
        if mapped not in members:
            raise ValueError("active PM must be a known member")
        if members[mapped].get("paused") is not True:
            return mapped
    default_pm = team["pm"]
    if default_pm not in members:
        raise ValueError("active PM must be a known member")
    if members[default_pm].get("paused") is True:
        raise ValueError(f"active PM {default_pm} is paused")
    return default_pm


def _strings(values: Any) -> bool:
    return isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values)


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


def _validate_cache_config(cache: Any) -> None:
    if cache is None:
        return
    if not isinstance(cache, dict):
        raise ValueError("cache must be an object")
    unknown = set(cache) - {"enabled", "ttl_days"}
    if unknown:
        raise ValueError(f"cache: unknown keys {sorted(unknown)}")
    if "enabled" in cache and not isinstance(cache["enabled"], bool):
        raise ValueError("cache.enabled must be a boolean")
    if "ttl_days" in cache:
        value = cache["ttl_days"]
        if type(value) is not int or value <= 0:
            raise ValueError("cache.ttl_days must be a positive integer")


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
    for ident, member in members.items():
        if not isinstance(ident, str) or not ident.strip() or not isinstance(member, dict):
            raise ValueError("invalid member")
        for field in ("name", "channel", "family"):
            if not isinstance(member.get(field), str) or not member[field].strip():
                raise ValueError("invalid member " + field)
        if member["family"] != member["family"].strip().lower():
            raise ValueError("family must be normalized lowercase")
        if "paused" in member and not isinstance(member["paused"], bool):
            raise ValueError(f"members.{ident}.paused must be a boolean")
        if "paused_reason" in member:
            reason = member["paused_reason"]
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"members.{ident}.paused_reason must be a nonempty string")
            if member.get("paused") is not True:
                raise ValueError(f"members.{ident}.paused_reason requires paused=true")
        for field in ("aliases", "reviewer_families"):
            if field in member and (not member[field] or not _strings(member[field])):
                raise ValueError(f"members.{ident}.{field} must be a nonempty string list")
        for alias in member.get("aliases", ()):
            if alias in reserved_names:
                raise ValueError(f"duplicate member ID or alias: {alias}")
            reserved_names.add(alias)
        cli = member.get("cli")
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
                    valid = model in models and (depth is None if model == "gemini-flash" else depth in worker)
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
                or binding.get("protocol") not in ("codex", "claude", "pi", "agy")
                or set(binding) - {"protocol"}
            ):
                raise ValueError(
                    f"members.{ident}.cli.session_binding must contain protocol codex, claude, pi or agy"
                )
        if isinstance(cli, dict):
            _validate_model_capabilities(ident, cli)
    from . import budget as _budget
    _budget.validate_budget_config(data.get("budget"), members)
    _validate_cache_config(data.get("cache"))
    if data.get("pm") not in members:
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
    routing = data.get("pm_by_main_cli", {})
    if not isinstance(routing, dict) or any(
        not key.strip() or not isinstance(pm, str) or pm not in members for key, pm in routing.items()
    ):
        raise ValueError("invalid pm_by_main_cli")
    direct = policies.get("pm_direct_author_by_main_cli", {})
    if not isinstance(direct, dict) or any(
        key not in ("gemini.app", "pi") or pm != "xiaolongbao" or routing.get(key) != pm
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
                if ident not in members:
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
