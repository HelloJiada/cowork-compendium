#!/usr/bin/env python3
"""Submit a text prompt once to an official Gemini Web session via ego-browser."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cowork import dispatch

DEFAULT_URL = "https://gemini.google.com/app"
MARKER = "EGO_GEMINI_RESULT="
BLOCKED = {"auth_blocked", "captcha_blocked"}
STATUSES = BLOCKED | {"ok", "mode_gate_failed", "timeout", "browser_error"}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def nonblank(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be blank")
    return value.strip()


def atomic_text(path: Path, text: str) -> None:
    # Replace the directory entry, never write through an existing link.
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(text)
            stream.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def marker_result(stdout, marker, stderr=""):
    lines = [line[len(marker):] for line in stdout.split("\n") if line.startswith(marker)]
    if not lines and stderr:
        lines = [line[len(marker):] for line in stderr.split("\n") if line.startswith(marker)]
    if len(lines) != 1:
        raise ValueError("missing or ambiguous browser receipt")
    result = json.loads(lines[0])
    if not isinstance(result, dict):
        raise ValueError("invalid browser receipt")
    return result


def run_node(script, timeout_sec):
    # Script on stdin: no shell interpolation or prompt text in process arguments.
    # Give the SDK a small grace period to return its typed timeout/cleanup receipt.
    env = dispatch.subprocess_env()
    executable = shutil.which("ego-browser", path=env["PATH"])
    if not executable:
        raise FileNotFoundError("ego-browser not found on PATH")
    return subprocess.run([executable, "nodejs"], env=env, input=script, encoding="utf-8",
                          capture_output=True, timeout=timeout_sec + 5, check=False)


GEMINI_JS = r'''
const deadline = Date.now() + cfg.timeout_ms;
const remaining = () => Math.max(1, deadline - Date.now());
const isTimeout = err => /tim(?:e|ed)[ _-]*out|timeout/i.test(String(err));
const stop = (status) => { throw new Error(status); };
let task, page, stage = "navigation", result;
const wait = (fn, arg, cap = Infinity) =>
  page.waitForFunction(fn, arg, { timeout: Math.min(cap, remaining()) });
const composer = 'loc=role:textbox[name="为 Gemini 输入提示"]';
// Self-contained: the SDK serializes this function into the Page, without closures.
function inspect({ phase, key, requirePro, mode, paired }) {
  const visible = e => Boolean(e?.getClientRects().length && getComputedStyle(e).visibility !== "hidden");
  const nodes = s => [...document.querySelectorAll(s)].filter(visible);
  const label = e => (e.getAttribute("aria-label") || e.innerText || "").trim();
  const buttons = nodes('button,[role="button"]');
  const editor = nodes('[role="textbox"]').filter(e => label(e) === "为 Gemini 输入提示");
  const dialogs = nodes('[role="alert"],[role="dialog"],dialog[open]').map(e => e.innerText).join("\n");
  // Avoid interpreting text inside a prompt or a model answer as a login challenge.
  const landing = !editor.length && !nodes('model-response').length ? (document.body?.innerText || "").slice(0, 1200) : "";
  const gateText = (document.title || "") + "\n" + dialogs + "\n" + landing;
  let blocked = null;
  if (/\/sorry(?:\/|$)|\/captcha(?:\/|$)/i.test(location.pathname) ||
      nodes('iframe[src*="/recaptcha/"],iframe[src*="hcaptcha.com"],input[name="captcha"]').length ||
      /captcha|verify (?:that )?you(?: are|'re) (?:a )?human|unusual traffic|验证码|人机验证|人工验证|安全验证|验证 (?:您的|你的)?身份/i.test(gateText)) blocked = "captcha_blocked";
  else if (location.hostname === "accounts.google.com" ||
      /^(?:登录|登入|Sign in|Log in)$/im.test(gateText) || buttons.some(e => /^(登录|Sign in)$/i.test(label(e))) || /请先登录|session (?:has )?expired/i.test(gateText)) blocked = "auth_blocked";
  const state = { blocked, ready: location.origin === "https://gemini.google.com" && editor.length === 1 };
  if (blocked) { if (phase.startsWith("wait_")) throw new Error(blocked); return state; }
  if (phase === "wait_ready") return state.ready;
  const newPage = /\/app\/?$/.test(location.pathname);
  if (phase === "mode_path") return { newPage };
  const exact = re => buttons.filter(e => re.test(label(e)));
  const model = buttons.filter(e => /当前模式为|current mode|^Pro$/i.test(label(e)));
  if (["wait_mode_ui", "mode", "wait_mode"].includes(phase) || (paired && ["wait_gate", "wait_send", "send"].includes(phase))) {
    const tasks = exact(/^(?:任务(?:模式)?|Tasks?(?: mode)?)$/i);
    const chats = exact(/^(?:对话(?:模式)?|Chat(?: mode)?)$/i);
    const [target, other] = mode === "task" ? [tasks[0], chats[0]] : [chats[0], tasks[0]];
    const selected = e => e.getAttribute("aria-pressed") === "true" || e.getAttribute("aria-selected") === "true";
    const unique = tasks.length === 1 && chats.length === 1;
    if (phase === "wait_mode_ui") return unique || (!newPage && model.length === 1);
    if (phase === "mode") {
      state.paired = Boolean(target && other);
      if (unique && !selected(target)) target.click();
      return state;
    }
    const confirmed = state.ready && unique && selected(target) && !selected(other);
    if (phase === "wait_mode") return confirmed;
    if (!confirmed) return phase === "send" ? state : false;
  }
  const pro = model.length === 1 && /(?:当前模式为|current mode(?: is)?|^)[\s:：]*[“"‘']?Pro[”"’']?$/i.test(label(model[0]));
  if (phase === "state") return { ...state, has_pro: pro };
  const allowed = state.ready && (!requirePro || pro);
  if (phase === "wait_gate") return allowed;
  const send = exact(/^(?:发送(?:消息|提示)?|Send(?: message| prompt)?)(?:\s*\(.*\))?$/i)
    .filter(e => !e.disabled && e.getAttribute("aria-disabled") !== "true");
  const responses = nodes('model-response');
  if (phase === "wait_send") return allowed && send.length === 1;
  if (phase === "send") {
    if (allowed && send.length === 1) {
      window[key] = { previous: responses.at(-1) };
      send[0].click();  // Final mode readback and dispatch in the same DOM turn.
      state.clicked = true;
    }
    return state;
  }
  if (phase === "wait_answer" || phase === "answer") {
    const tracker = window[key];
    if (!tracker) return phase === "answer" ? state : false;
    const last = responses.at(-1);
    const text = last !== tracker.previous ? (last?.querySelector('message-content,.model-response-text')?.innerText || "").trim() : "";
    const busy = exact(/停止(?:生成|回答)|stop (?:generating|response)/i).length ||
      last?.matches('[aria-busy="true"]') || last?.querySelector('[aria-busy="true"]');
    const actions = [...(last?.querySelectorAll('button') || [])].some(e => visible(e) &&
      /^(?:复制|Copy)(?:回答| response)?$/i.test(label(e)));
    if (!text || busy || !actions) {
      tracker.text = null;
      return phase === "answer" ? state : false;
    }
    if (tracker.text !== text || tracker.response !== last) Object.assign(tracker, { text, response: last, since: Date.now() });
    if (Date.now() - tracker.since >= 500) state.answer = text;
    return phase === "answer" ? state : Boolean(state.answer);
  }
  return state;
}

const options = { key: cfg.name, requirePro: cfg.require_pro, mode: cfg.mode };
async function read(phase) {
  const state = await page.evaluate(inspect, { phase, ...options });
  if (state.blocked) stop(state.blocked);
  return state;
}
async function condition(phase, cap) {
  await wait(inspect, { phase, ...options }, cap);
}

try {
  task = cfg.profile_id === null ? await taskSpace(cfg.name) : await taskSpace(cfg.name, { profileId: cfg.profile_id });
  page = task.page("p1");
  await page.goto(cfg.url, { waitUntil: "domcontentloaded", timeout: remaining() });
  await condition("wait_ready");
  stage = "mode";
  // A new chat can show its model selector before the task/chat buttons mount.
  const { newPage } = await read("mode_path");
  try {
    await condition("wait_mode_ui", newPage ? 6000 : 4000);
  } catch (err) {
    if (!isTimeout(err)) throw err;
  }
  options.paired = (await read("mode")).paired;
  if (options.paired) await condition("wait_mode", 8000);
  if (cfg.require_pro) await condition("wait_gate", 8000);
  stage = "fill_send";
  await page.fill(composer, cfg.prompt, { timeout: Math.min(remaining(), 8000) });
  await condition("wait_send", 8000);
  if (!(await read("send")).clicked) stop("browser_error");
  stage = "answer";
  await condition("wait_answer");
  const { answer } = await read("answer");
  if (!answer) stop("timeout");
  result = { status: "ok", text: answer, mode: cfg.mode, final_url: cfg.url };
  try { if (page) result.final_url = await page.url(); } catch { /* retain requested URL */ }
} catch (err) {
  let blocked = /^(auth_blocked|captcha_blocked)$/.test(err.message) ? err.message : null;
  let state;
  if (!blocked && page) {
    try {
      state = await page.evaluate(inspect, { phase: "state" });
      blocked = state.blocked;
    } catch { /* keep original status */ }
  }
  const timedOut = isTimeout(err);
  result = { status: blocked || (timedOut ? (stage === "mode" ? "mode_gate_failed" : "timeout") : "browser_error"), stage };
  if (stage === "mode") Object.assign(result, { paired: options.paired, has_pro: state?.has_pro });
} finally {
  result.task_space_id = task?.spaceId ?? null;
  result.page = page?.label ?? null;
  if (task) {
    try {
      const receipt = await task.finish({ keep: [] });
      result.space_finished = receipt?.closedSpace === true
        && (!Array.isArray(receipt.keptManagedLabels) || receipt.keptManagedLabels.length === 0)
        && (receipt.preservedUnmanagedCount ?? 0) === 0
        && !(Array.isArray(receipt.retained) && receipt.retained.length > 0);
    } catch {
      result.space_finished = false;
    }
  }
}
process.stdout.write("EGO_GEMINI_RESULT=" + JSON.stringify(result) + "\n");
'''


def build_script(prompt, pool=None, profile_id=None, timeout_sec=180, url=DEFAULT_URL, require_pro=False,
                 mode="task"):
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.hostname != "gemini.google.com"
            or parts.username is not None or parts.port not in (None, 443)
            or parts.netloc.endswith(":")
            or any(c.isspace() or c == "\\" for c in url)):
        raise ValueError("expected an HTTPS Gemini Web URL")
    config = dict(name=f"ego-gemini-{pool or 'default'}-{uuid4().hex}", prompt=prompt,
                  profile_id=profile_id, timeout_ms=timeout_sec * 1000, url=url, require_pro=require_pro, mode=mode)
    return "const cfg = " + json.dumps(config, ensure_ascii=True) + ";\n" + GEMINI_JS


def parse_result(stdout, stderr=""):
    result = marker_result(stdout, MARKER, stderr)
    status = result.get("status")
    if not isinstance(status, str) or status not in STATUSES:
        raise ValueError("unknown browser status")
    if status == "ok" and (not isinstance(result.get("text"), str) or not result["text"].strip()):
        raise ValueError("empty browser answer")
    return result


def diagnostic(output):
    # Raw browser output can echo any part of the prompt; expose only its shape.
    tail = output[-300:]
    return "".join(c if c in " \n\r\t:.-_/" else "*" for c in tail) or "browser output empty"


def main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("--pool", type=nonblank, help="Optional TaskSpace label, does not switch accounts")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--mode", choices=("task", "chat"), default="task")
    parser.add_argument("--require-pro", action="store_true")
    parser.add_argument("--owner", type=nonblank)
    parser.add_argument("--task-id", type=nonblank)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt")
    source.add_argument("--prompt-file", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--timeout-sec", type=positive_int, default=180)
    parser.add_argument("--profile-id", type=nonblank)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = dict(pool=args.pool, owner=args.owner, task_id=args.task_id, profile_id=args.profile_id)

    def emit():
        code = 2 if result["status"] in BLOCKED else 0 if result["status"] in {"ok", "dry_run"} else 1
        result.update(ok=code == 0, exit_code=code)
        if args.json or args.dry_run:
            print(json.dumps(result, ensure_ascii=False))
        elif code == 0:
            print(result["text"])
        else:
            print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
        return code

    try:
        prompt = args.prompt if args.prompt_file is None else args.prompt_file.read_text(encoding="utf-8")
        if not prompt.strip():
            raise ValueError("prompt must not be blank")
        if args.out and args.out.resolve().is_relative_to((ROOT / "state").resolve()):
            raise ValueError("cannot write browser output into the Cowork state directory")
        script = build_script(prompt, args.pool, args.profile_id, args.timeout_sec, args.url, args.require_pro,
                              mode=args.mode)
    except (OSError, ValueError) as exc:
        result.update(status="input_error", error=str(exc))
        return emit()
    if args.dry_run:
        result.update(status="dry_run", command=["ego-browser", "nodejs"], script=script,
                      timeout_sec=args.timeout_sec, out=str(args.out) if args.out else None)
        return emit()

    try:
        proc = run_node(script, args.timeout_sec)
        result["browser_returncode"] = proc.returncode
        try:
            reply = parse_result(proc.stdout, proc.stderr)
        except ValueError:
            result["diagnostic"] = diagnostic(proc.stderr or proc.stdout)
            raise
        if proc.returncode:
            result["diagnostic"] = diagnostic(proc.stderr or proc.stdout)
        for key in ("status", "text", "mode", "final_url", "task_space_id", "page", "space_finished", "stage",
                    "paired", "has_pro"):
            if key in reply:
                result[key] = reply[key]
        if proc.returncode and result["status"] not in BLOCKED:
            result.update(status="browser_error", error="ego-browser returned a nonzero exit code")
        if result["status"] == "ok" and result.get("space_finished") is not True:
            result.update(status="browser_error", error="space cleanup not confirmed")
        if result["status"] != "ok":
            result.pop("text", None)
        if result["status"] == "ok" and args.out:
            try:
                atomic_text(args.out, result["text"])
                result["out"] = str(args.out)
            except OSError as exc:
                result.update(status="output_error", error=str(exc))
    except subprocess.TimeoutExpired:
        result.update(status="timeout", error="browser process timed out; inspect the existing space before retrying")
    except (OSError, ValueError) as exc:
        result.update(status="browser_error", error=str(exc))
    return emit()


if __name__ == "__main__":
    sys.exit(main())
