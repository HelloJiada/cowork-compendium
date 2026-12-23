"""Short-lived, cross-connection async job store for CLI and DeepSeek dispatches."""
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from cowork import config as _config
from cowork.config import STATE_DIR
from cowork.dispatch import (
    DEEPSEEK_CHANNELS,
    _outcome_from_text,
    build_deepseek_command,
    dispatch_cli,
    dispatch_deepseek,
    validate_cli_dispatch,
    validate_deepseek_dispatch,
)
from cowork import budget, quota, sessions

_JOB_KINDS = ("cli", "deepseek")
_CLI_JOB_FIELDS = frozenset({
    "task_profile", "difficulty", "risk", "long_context", "reasoning_insufficient", "same_hypothesis_failures",
    "member", "prompt", "cwd", "timeout_sec", "model", "effort", "reviewer",
    "task_kind", "platform", "fallback_reason", "fallback_evidence",
    "channel_fallback_reason", "chatgpt_web_evidence", "add_dirs", "allowed_tools", "attach_paths",
    "skip_standard_prompt", "allow_self_cli", "max_return_chars", "log_dir",
    "context_files", "include_diff", "main_cli", "main_session_id",
    "fresh_session", "task_id", "allow_cache", "terminal",
})
_DEEPSEEK_JOB_FIELDS = frozenset({
    "task_profile", "difficulty", "risk", "long_context", "reasoning_insufficient", "same_hypothesis_failures",
    "task", "cwd", "timeout_sec", "effort", "author", "task_kind",
    "platform", "fallback_reason", "fallback_evidence", "channel_fallback_reason",
    "chatgpt_web_evidence", "skip_standard_prompt", "max_return_chars", "log_dir",
    "context_files", "include_diff", "terminal", "fresh_session", "task_id", "allow_cache",
})


def _review_attempt_role(
    member: str,
    *,
    task_kind: str | None = None,
    source: str | None = None,
    kind: str | None = None,
) -> str:
    if kind == "deepseek":
        return "reviewer"
    if (
        member in ("codex_ro", "deepseek_ro")
        or task_kind in ("doc_review", "second_opinion")
        or source in ("dispatch_deepseek", "codex_review")
    ):
        return "reviewer"
    return "author"


def _active_state_dir() -> Path:
    if STATE_DIR != _config.STATE_DIR:
        return STATE_DIR
    override = os.environ.get("COWORK_STATE_DIR")
    return Path(override) if override else STATE_DIR


def _ps(pid: int, fields: str) -> str:
    proc = subprocess.run(["ps", "-o", fields, "-p", str(pid)], capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _pid_alive(pid: int, proc_start: str | None = None) -> bool:
    if pid <= 0:
        return False
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except ChildProcessError:
        pass
    except OverflowError:
        return False
    fields = _ps(pid, "stat=,lstart=").split(None, 1)
    if len(fields) != 2 or fields[0].startswith("Z"):
        return False
    return not proc_start or fields[1] == proc_start


def _ensure_schema(db):
    def columns():
        return {row[1] for row in db.execute("PRAGMA table_info(reviews)")}

    if {"pid", "proc_start"} <= columns():
        return
    # Recheck after locking: another worker may have migrated the same file.
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS reviews "
                   "(id TEXT PRIMARY KEY, status TEXT, result TEXT, deadline REAL, pid INTEGER, proc_start TEXT)")
        existing = columns()
        if "pid" not in existing:
            db.execute("ALTER TABLE reviews ADD COLUMN pid INTEGER")
        if "proc_start" not in existing:
            db.execute("ALTER TABLE reviews ADD COLUMN proc_start TEXT")


def _cleanup(db):
    now = time.time()
    if db.execute("SELECT 1 FROM reviews WHERE deadline<? LIMIT 1", (now,)).fetchone():
        db.execute("UPDATE reviews SET status='failed', result=?, deadline=deadline+600 "
                   "WHERE status='running' AND deadline<?", ("任务未在期限内写回结果", now))
        db.execute("DELETE FROM reviews WHERE status!='running' AND deadline<?", (now,))
    jobs = db.execute("SELECT id, pid, proc_start FROM reviews WHERE status='running' AND pid IS NOT NULL").fetchall()
    for key, pid, start in jobs:
        if not _pid_alive(pid, start):
            # A worker may have committed its result between SELECT and ps.
            db.execute("UPDATE reviews SET status='failed', result=?, deadline=? WHERE id=? AND status='running'",
                       ("后台任务进程已意外退出（无结果写回）", now + 600, key))


@contextmanager
def database(*, reserve=False, cleanup=True):
    directory = _active_state_dir() / "codex-reviews"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / "reviews.sqlite3")) as db, db:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA journal_mode=WAL").fetchone()
        _ensure_schema(db)
        if cleanup:
            _cleanup(db)
        if reserve and not db.in_transaction:
            # Slot count and insertion must be atomic, unlike ordinary polls.
            db.execute("BEGIN IMMEDIATE")
        yield db


def _validate_cwd(cwd) -> str | None:
    if cwd is None:
        return None
    if not isinstance(cwd, str) or not cwd.strip():
        raise ValueError("cwd 必须是非空目录路径")
    path = Path(cwd)
    try:
        resolved = path.resolve()
        is_dir = resolved.is_dir()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"无法访问工作目录 {cwd!r}: {exc}") from exc
    if not is_dir:
        raise ValueError(f"工作目录不存在或不是目录: {cwd!r}")
    return str(resolved)


def _jobs_dir() -> Path:
    directory = _active_state_dir() / "jobs"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def _job_artifact_paths(key: str) -> tuple[Path, Path] | None:
    if not isinstance(key, str) or not key or "/" in key or "\\" in key or key in (".", ".."):
        return None
    directory = _jobs_dir()
    return directory / f"{key}.md", directory / f"{key}.json"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_job_artifacts(
    key: str,
    *,
    status: str,
    kind: str | None = None,
    pid: int | None = None,
    result: str | None = None,
    created_at: float | None = None,
    finished_at: float | None = None,
) -> tuple[str, str] | None:
    paths = _job_artifact_paths(key)
    if paths is None:
        return None
    output_path, meta_path = paths
    existing_meta: dict = {}
    if meta_path.is_file() and not meta_path.is_symlink():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_meta = loaded
        except (OSError, json.JSONDecodeError):
            existing_meta = {}
    if result is not None:
        _atomic_write_text(output_path, result)
    meta = {
        "job_id": key,
        "kind": kind if kind is not None else existing_meta.get("kind"),
        "status": status,
        "pid": pid if pid is not None else existing_meta.get("pid"),
        "created_at": created_at if created_at is not None else existing_meta.get("created_at"),
        "finished_at": finished_at if finished_at is not None else existing_meta.get("finished_at"),
        "output_file": str(output_path),
        "meta_file": str(meta_path),
        "result_chars": len(result) if isinstance(result, str) else existing_meta.get("result_chars"),
    }
    _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    return str(output_path), str(meta_path)


def _attach_artifacts(payload: dict, key: str) -> dict:
    paths = _job_artifact_paths(key)
    if paths is None:
        return payload
    output_path, meta_path = paths
    if meta_path.is_file() or output_path.is_file():
        payload["output_file"] = str(output_path)
        payload["meta_file"] = str(meta_path)
    return payload


def _read_disk_job(key: str, *, include_result: bool = True) -> dict | None:
    paths = _job_artifact_paths(key)
    if paths is None:
        return None
    output_path, meta_path = paths
    if not meta_path.is_file() or meta_path.is_symlink():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(meta, dict):
        return None
    status = meta.get("status")
    if status not in ("completed", "failed", "stopped"):
        return None
    payload: dict = {
        "status": status,
        "output_file": str(output_path),
        "meta_file": str(meta_path),
    }
    if include_result:
        if output_path.is_file() and not output_path.is_symlink():
            try:
                payload["result"] = output_path.read_text(encoding="utf-8")
            except OSError:
                payload["result"] = ""
        else:
            payload["result"] = ""
    return payload


def _spawn_job(payload_data: dict, limit: int | None, full_error: str = "后台任务已满，请稍后重试") -> tuple[str | None, str | None]:
    key = secrets.token_urlsafe(20)
    now = time.time()
    proc_pid: int | None = None
    try:
        with database(reserve=True) as db:
            total, running = db.execute("SELECT count(*), count(CASE WHEN status='running' "
                                        "THEN 1 END) FROM reviews").fetchone()
            if total >= 32 or running >= 4:
                return None, full_error
            deadline = (now + limit + 15) if limit is not None else None
            db.execute("INSERT INTO reviews (id, status, deadline) VALUES (?, 'running', ?)",
                       (key, deadline))
            # Inherit an anonymous input file; prompts never enter argv or the job table.
            with tempfile.TemporaryFile() as payload:
                payload.write(json.dumps(payload_data).encode())
                payload.seek(0)
                env = os.environ.copy()
                src = str(Path(__file__).resolve().parents[1])
                env["PYTHONPATH"] = os.pathsep.join(filter(None, (src, env.get("PYTHONPATH"))))
                state_dir = _active_state_dir()
                if state_dir != _config.STATE_DIR:
                    env["COWORK_STATE_DIR"] = str(state_dir)
                env["COWORK_QUOTA_FILE"] = str(quota.COOLDOWN_FILE)
                attempt_id = payload_data.get("attempt_id") if isinstance(payload_data, dict) else None
                if attempt_id:
                    env["COWORK_JOB_ATTEMPT_ID"] = attempt_id
                proc = subprocess.Popen(
                    [sys.executable, "-m", "cowork.reviews", key],
                    stdin=payload, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    cwd=src, env=env, start_new_session=True,
                )
                proc_pid = proc.pid
                start = _ps(proc.pid, "lstart=") or None
                db.execute("UPDATE reviews SET pid=?, proc_start=? WHERE id=?", (proc.pid, start, key))
    except OSError as exc:
        return None, f"启动后台任务进程失败: {exc}"
    try:
        kind = payload_data.get("kind") if isinstance(payload_data, dict) else None
        _write_job_artifacts(key, status="running", kind=kind or "codex_ro", pid=proc_pid, created_at=now)
    except OSError:
        pass
    return key, None


def _launch_budgeted_job(
    *,
    member: str,
    team: dict,
    meta: dict,
    request: dict,
    prompt_text: object,
    source: str,
    role: str,
    payload: dict,
    limit: int | None,
    id_field: str,
    full_error: str | None = None,
) -> dict:
    try:
        attempt_id = budget.begin_dispatch(
            member=member,
            worker=member,
            team=team,
            model=meta.get("model"),
            requested_effort=meta.get("effort_requested") or meta.get("effective_effort"),
            effective_effort=meta.get("effective_effort"),
            effort_clamped=meta.get("effort_clamped"),
            route_reason=meta.get("route_reason"),
            task_kind=request.get("task_kind"),
            task_profile=request.get("task_profile"),
            task_id=request.get("task_id"),
            prompt_chars=len(prompt_text) if isinstance(prompt_text, str) else 0,
            source=source,
            role=role,
        )
    except (ValueError, OSError) as exc:
        return {"error": str(exc)}

    started = time.perf_counter()
    spawn_kwargs = {"full_error": full_error} if full_error is not None else {}
    key, error = _spawn_job({**payload, "attempt_id": attempt_id}, limit, **spawn_kwargs)
    if error:
        try:
            budget.finish_dispatch(
                attempt_id,
                outcome="error",
                duration_ms=(time.perf_counter() - started) * 1000,
                error=error,
            )
        except (ValueError, OSError) as exc:
            print(f"budget finish failed: {exc}", file=sys.stderr)
        return {"error": error}
    return _attach_artifacts({id_field: key, "status": "running"}, key)


def start_job(kind: str, **request) -> dict:
    """Start an asynchronous CLI or DeepSeek job and return a cross-connection job_id."""
    if kind not in _JOB_KINDS:
        return {"error": f"不支持的后台任务类型: {kind!r}"}
    limit = request.get("timeout_sec")
    if limit is not None and (type(limit) is not int or limit < 1):
        return {"error": "timeout_sec 须为正整数或 None（不限超时）"}

    if kind == "cli":
        member = request.get("member")
        if not isinstance(member, str) or not member.strip():
            return {"error": "CLI 后台任务必须指定 member"}
        quota_member = "deepseek" if member in DEEPSEEK_CHANNELS else member
        if member in DEEPSEEK_CHANNELS:
            extra = sorted(set(request) - _CLI_JOB_FIELDS)
            if extra:
                return {"error": f"DeepSeek 后台任务不支持参数: {', '.join(extra)}"}
    else:
        quota_member = "deepseek"
        extra = sorted(set(request) - _DEEPSEEK_JOB_FIELDS)
        if extra:
            return {"error": f"DeepSeek 后台任务不支持参数: {', '.join(extra)}"}

    try:
        quota.check_available(quota_member)
    except ValueError as exc:
        return {"error": str(exc)}

    team = None
    meta: dict = {}
    try:
        resolved_cwd = _validate_cwd(request.get("cwd"))
        if resolved_cwd is not None:
            request["cwd"] = resolved_cwd
        if kind == "cli" and request.get("main_cli") is None and request.get("main_session_id") is None:
            active = sessions.get_active_main()
            if active is not None:
                request["main_cli"], request["main_session_id"] = active
        if kind == "cli":
            team, _specs, _command, meta = validate_cli_dispatch(
                request["member"],
                request.get("prompt"),
                terminal=request.get("terminal", False),
                model=request.get("model"),
                effort=request.get("effort"),
                task_profile=request.get("task_profile"),
                difficulty=request.get("difficulty"), risk=request.get("risk"),
                long_context=request.get("long_context", False),
                reasoning_insufficient=request.get("reasoning_insufficient", False),
                same_hypothesis_failures=request.get("same_hypothesis_failures", 0),
                reviewer=request.get("reviewer"),
                task_kind=request.get("task_kind"),
                platform=request.get("platform", "generic"),
                fallback_reason=request.get("fallback_reason"),
                fallback_evidence=request.get("fallback_evidence"),
                channel_fallback_reason=request.get("channel_fallback_reason"),
                chatgpt_web_evidence=request.get("chatgpt_web_evidence"),
                add_dirs=request.get("add_dirs"),
                allowed_tools=request.get("allowed_tools"),
                attach_paths=request.get("attach_paths"),
                allow_self_cli=bool(request.get("allow_self_cli", False)),
                context_files=request.get("context_files"),
                include_diff=bool(request.get("include_diff", False)),
                main_cli=request.get("main_cli"),
                main_session_id=request.get("main_session_id"),
                fresh_session=request.get("fresh_session", False),
                task_id=request.get("task_id"),
            )
        else:
            validate_deepseek_dispatch(
                request.get("task"),
                terminal=request.get("terminal", False),
                timeout_sec=limit,
                effort=request.get("effort"),
                task_profile=request.get("task_profile"),
                difficulty=request.get("difficulty"), risk=request.get("risk"),
                long_context=request.get("long_context", False),
                reasoning_insufficient=request.get("reasoning_insufficient", False),
                same_hypothesis_failures=request.get("same_hypothesis_failures", 0),
                author=request.get("author"),
                task_kind=request.get("task_kind"),
                platform=request.get("platform", "generic"),
                fallback_reason=request.get("fallback_reason"),
                fallback_evidence=request.get("fallback_evidence"),
                channel_fallback_reason=request.get("channel_fallback_reason"),
                chatgpt_web_evidence=request.get("chatgpt_web_evidence"),
                context_files=request.get("context_files"),
                include_diff=bool(request.get("include_diff", False)),
            )
            team = _config.load_team()
            _, meta = build_deepseek_command(
                "",
                request.get("effort"),
                task_kind=request.get("task_kind"),
                team=team,
                task_profile=request.get("task_profile"),
                difficulty=request.get("difficulty"),
                risk=request.get("risk"),
                long_context=request.get("long_context", False),
                reasoning_insufficient=request.get("reasoning_insufficient", False),
                same_hypothesis_failures=request.get("same_hypothesis_failures", 0),
            )
    except ValueError as exc:
        return {"error": str(exc)}

    member_for_budget = request.get("member") if kind == "cli" else "deepseek"
    prompt_text = request.get("prompt") if kind == "cli" else request.get("task")
    source = f"{kind}_job"
    return _launch_budgeted_job(
        member=member_for_budget,
        team=team,
        meta=meta,
        request=request,
        prompt_text=prompt_text,
        source=source,
        role=_review_attempt_role(
            member_for_budget,
            task_kind=request.get("task_kind"),
            source=source,
            kind=kind,
        ),
        payload={"kind": kind, "request": request},
        limit=limit,
        id_field="job_id",
    )


def start(**request):
    """Backward-compatible entry point for read-only Codex reviews."""
    limit = request.get("timeout_sec")
    if limit is not None and (type(limit) is not int or limit < 1):
        return {"error": "timeout_sec 须为正整数或 None（不限超时）"}
    try:
        quota.check_available("codex_ro")
        resolved_cwd = _validate_cwd(request.get("cwd"))
        if resolved_cwd is not None:
            request["cwd"] = resolved_cwd
        if request.get("main_cli") is None and request.get("main_session_id") is None:
            active = sessions.get_active_main()
            if active is not None:
                request["main_cli"], request["main_session_id"] = active
        team, _specs, _command, meta = validate_cli_dispatch(
            "codex_ro",
            request.get("prompt"),
            model=request.get("model"),
            effort=request.get("effort"),
            task_profile=request.get("task_profile"),
            difficulty=request.get("difficulty"), risk=request.get("risk"),
            long_context=request.get("long_context", False),
            reasoning_insufficient=request.get("reasoning_insufficient", False),
            same_hypothesis_failures=request.get("same_hypothesis_failures", 0),
            reviewer=request.get("reviewer"),
            task_kind=request.get("task_kind"),
            platform=request.get("platform", "generic"),
            fallback_reason=request.get("fallback_reason"),
            fallback_evidence=request.get("fallback_evidence"),
            channel_fallback_reason=request.get("channel_fallback_reason"),
            chatgpt_web_evidence=request.get("chatgpt_web_evidence"),
            attach_paths=request.get("attach_paths"),
            context_files=request.get("context_files"),
            include_diff=bool(request.get("include_diff", False)),
            main_cli=request.get("main_cli"),
            main_session_id=request.get("main_session_id"),
            fresh_session=request.get("fresh_session", False),
            task_id=request.get("task_id"),
        )
    except ValueError as exc:
        return {"error": str(exc)}
    return _launch_budgeted_job(
        member="codex_ro",
        team=team,
        meta=meta,
        request=request,
        prompt_text=request.get("prompt"),
        source="codex_review",
        role="reviewer",
        payload=request,
        limit=limit,
        id_field="review_id",
        full_error="只读请求已满，请稍后重试",
    )


_MAX_READ_WAIT_SEC = 10.0


def read(key, wait_sec: int = 0, poll_interval: float = 0.5, *, include_result: bool = True):
    wait = max(0.0, min(float(wait_sec), _MAX_READ_WAIT_SEC))
    deadline = time.monotonic() + wait
    while True:
        with database(cleanup=False) as db:
            row = db.execute("SELECT status, result, deadline, pid, proc_start FROM reviews WHERE id=?",
                             (key,)).fetchone()
            if row is None:
                disk = _read_disk_job(key, include_result=include_result)
                if disk is not None:
                    return disk
                return {"status": "unknown", "error": "请求不存在或结果已过期"}
            status, result, expires, pid, start = row
            if status != "running":
                payload: dict = {"status": status}
                if include_result:
                    payload["result"] = result
                return _attach_artifacts(payload, key)
            now = time.time()
            failure = None
            if expires is not None and now > expires:
                failure = "任务未在期限内写回结果"
            elif pid is not None and not _pid_alive(pid, start):
                failure = "后台任务进程已意外退出（无结果写回）"
            if failure:
                # The worker may have written its result during the liveness check.
                updated = db.execute("UPDATE reviews SET status='failed', result=?, deadline=? "
                                     "WHERE id=? AND status='running' AND deadline IS ? "
                                     "AND pid IS ? AND proc_start IS ?",
                                     (failure, now + 600, key, expires, pid, start))
                if updated.rowcount:
                    paths = _job_artifact_paths(key)
                    if paths is not None and (paths[1].is_file() or paths[0].is_file()):
                        try:
                            _write_job_artifacts(key, status="failed", pid=pid, result=failure, finished_at=now)
                        except OSError:
                            pass
                    payload = {"status": "failed"}
                    if include_result:
                        payload["result"] = failure
                    return _attach_artifacts(payload, key)
                continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _attach_artifacts({"status": "running"}, key)
        time.sleep(min(poll_interval, remaining))


read_job = read


def _routing_probe() -> str:
    """Credential-free HEAD request after a routing error; only numeric metrics leave curl."""
    command = [
        "/usr/bin/curl", "--disable", "--silent", "--head", "--output", os.devnull,
        "--connect-timeout", "4", "--max-time", "6",
        "--write-out", "http=%{http_code} proxy_connect=%{http_connect} "
        "dns_s=%{time_namelookup} tcp_s=%{time_connect} tls_s=%{time_appconnect} "
        "verify=%{ssl_verify_result}",
        "https://chatgpt.com/backend-api/ps/mcp",
    ]
    try:
        probe = subprocess.run(command, capture_output=True, text=True, timeout=7)
    except (OSError, subprocess.TimeoutExpired):
        return "curl 对照探测未完成"
    return f"curl_exit={probe.returncode} {probe.stdout.strip()}"


def run(key):
    kind = "codex_ro"
    attempt_env = os.environ.get("COWORK_JOB_ATTEMPT_ID")
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict) and payload.get("kind") in _JOB_KINDS and isinstance(payload.get("request"), dict):
            kind = payload["kind"]
            req = dict(payload["request"])
            if kind == "cli":
                member = req.pop("member")
                debug = member == "codex_ro" and req.get("prompt") == "仅回复 GEMINI_BRIDGE_OK"
                req.setdefault("max_return_chars", 0)
                result = dispatch_cli(
                    member, transport_debug=debug, _background=True,
                    _budget_attempt_id=attempt_env, **req,
                )
            else:
                req.setdefault("max_return_chars", 0)
                result = dispatch_deepseek(_budget_attempt_id=attempt_env, **req)
        else:
            debug = payload.get("prompt") == "仅回复 GEMINI_BRIDGE_OK"
            payload_req = dict(payload)
            payload_req.pop("attempt_id", None)
            payload_req.setdefault("max_return_chars", 0)
            result = dispatch_cli(
                "codex_ro", transport_debug=debug, _background=True,
                _budget_attempt_id=attempt_env, **payload_req,
            )
        status = {"error": "failed", "stopped": "stopped", "ok": "completed"}[_outcome_from_text(result)]
        if status == "failed" and "ERROR: workspace routing discovery failed" in result.splitlines():
            result += "\n--- 同环境 HTTPS 对照探测 ---\n" + _routing_probe()
    except Exception as exc:
        status, result = "failed", f"后台任务异常终止: {type(exc).__name__}: {exc}"[:500]
    if attempt_env and budget.attempt_is_open(attempt_env):
        try:
            budget.finish_dispatch(
                attempt_env,
                outcome="error" if status == "failed" else _outcome_from_text(result),
                output_chars=len(result) if isinstance(result, str) else 0,
                error=result[:300] if status == "failed" and isinstance(result, str) else None,
            )
        except Exception as exc:
            print(f"budget finish failed: {exc}", file=sys.stderr)
    try:
        _write_job_artifacts(key, status=status, kind=kind, pid=os.getpid(), result=result, finished_at=time.time())
    except OSError:
        pass
    for attempt in range(3):
        try:
            with database(cleanup=False) as db:
                db.execute("UPDATE reviews SET status=?, result=?, deadline=? "
                           "WHERE id=? AND status='running'", (status, result, time.time() + 600, key))
            return
        except sqlite3.Error:
            if attempt == 2:
                raise
            time.sleep(0.05 * (attempt + 1))


if __name__ == "__main__":
    run(sys.argv[1])
