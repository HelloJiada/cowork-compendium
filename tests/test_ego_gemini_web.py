"""Offline Gemini Web tests. Only local Node runs, with an in-memory SDK and DOM."""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools import ego_gemini_web as gemini


FAKE = r'''
const window = {}, location = new URL("https://gemini.google.com/app");
let now = 0, sends = 0, finishes = 0;
Date.now = () => now;
const getComputedStyle = () => ({visibility:"visible"});
const element = name => ({getClientRects:()=>[1], getAttribute:k=>k==="aria-label"?name:null});
const answer = text => ({
  ...element(""), matches:()=>false,
  querySelector:s=>s.startsWith("message-content")?{innerText:text}:null,
  querySelectorAll:()=>[element("复制回答")]
});
const responses = [answer("old")];
const events = [];
const initial = scenario === "toChat" || scenario === "already" ? "task" : "chat";
let pending, filledAt;
function toggle(mode, name, attr) {
  return {
    ...element(name),
    getAttribute(k) {
      if (k === "aria-label") return name;
      if (k !== attr) return null;
      // The new button turns on before the previous one turns off.
      return String(pending === mode || (initial === mode && (!pending || now < 800 || scenario === "stuck")));
    },
    click() { events.push(mode); pending = mode; }
  };
}
const modes = scenario === "toChat"
  ? [toggle("task", "Tasks mode", "aria-selected"), toggle("chat", "Chat", "aria-selected")]
  : [toggle("task", "任务", "aria-pressed"), toggle("chat", "对话模式", "aria-pressed")];
const send = {
  ...element("发送"),
  get disabled() { return filledAt === undefined || now < filledAt + 400; },
  click() {
    if (this.disabled) throw Error("early send");
    sends++;
    events.push("send");
    if (location.pathname === "/app") location.pathname = "/app/new";
  }
};
const document = {
  title: scenario === "captcha" ? "人机验证" : "",
  querySelectorAll(s) {
    if (s === '[role="textbox"]') return [element("为 Gemini 输入提示")];
    if (s === "model-response") return responses;
    if (s.startsWith("button,")) {
      if (scenario === "latePair" && now < 5400) return [send, element("当前模式为 Fast")];
      if (scenario === "lateModel") return now < 3800 ? [send] : [send, element("当前模式为 Fast")];
      if (scenario === "noPair") return [send, element("Pro")];
      const pro = scenario === "pro" || (["toTask", "latePair"].includes(scenario) && pending === "task" && now >= 1200);
      return [send, element(pro ? "打开模式选择器，当前模式为“Pro”" : "Fast"),
              ...(location.pathname === "/app" ? modes : [])];
    }
    return [];
  }
};
async function taskSpace(name, options) {
  return {
    page:()=>({
      goto(url) {
        location.href = url;
        if (scenario === "auth") location.hostname = "accounts.google.com";
      },
      url() {
        if (scenario === "urlError") throw Error("unavailable");
        return location.href;
      },
      fill(locator, text) {
        if (pending && now < 800 || scenario === "toTask" && now < 1200) throw Error("early fill");
        filledAt = now;
        events.push("fill");
        if (!locator.includes("为 Gemini 输入提示") || text !== "hello") throw Error("wrong fill");
      },
      evaluate:(fn,arg)=>fn(arg),
      waitForFunction(fn,arg,{timeout}) {
        for (let i=0;i<timeout/200;i++) {
          now += 200;
          if (arg.phase==="wait_answer" && i===4) responses.push(answer("new"));
          if (fn(arg)) return;
        }
        throw Error("timeout");
      }
    }),
    finish({keep}) {
      if (keep.length) throw Error("kept page");
      finishes++;
      if (scenario==="cleanup") throw Error("cleanup failed");
      if (scenario==="missing") return;
      const receipt = {
        spaceId: 102, closedSpace: true, keptManagedLabels: [],
        closedManagedLabels: ["p1"], preservedUnmanagedCount: 0
      };
      if (scenario==="open") receipt.closedSpace = false;
      if (scenario==="kept") receipt.keptManagedLabels = ["p1"];
      if (scenario==="unmanaged") receipt.preservedUnmanagedCount = 1;
      if (scenario==="retained") receipt.retained = ["protected"];
      return receipt;
    }
  };
}
'''


class GeminiWebTests(unittest.TestCase):
    def invoke(self, *args, reply=None):
        out = io.StringIO()
        with patch.object(gemini, "run_node", return_value=reply) as run, redirect_stdout(out):
            code = gemini.main(["--json", "--prompt", "hello", *args])
        self.assertEqual(run.call_count, int(reply is not None))
        return code, json.loads(out.getvalue())

    def test_default_and_explicit_profile(self):
        for args, profile in [([], None), (["--pool", "B", "--profile-id", "p"], "p")]:
            code, data = self.invoke("--dry-run", *args)
            self.assertEqual(code, 0)
            cfg = json.loads(data["script"].splitlines()[0][len("const cfg = "):-1])
            self.assertEqual(cfg["profile_id"], profile)
            self.assertEqual(cfg["url"], "https://gemini.google.com/app")
            self.assertFalse(cfg["require_pro"])

    def test_run_node_uses_augmented_path(self):
        with patch.dict("os.environ", {"PATH": "/usr/bin"}), \
                patch.object(gemini.shutil, "which", return_value="/mock/ego-browser") as which, \
                patch.object(gemini.subprocess, "run") as run:
            gemini.run_node("script", 5)
        env = run.call_args.kwargs["env"]
        self.assertIn(str(Path.home() / ".local/bin"), env["PATH"].split(":"))
        which.assert_called_once_with("ego-browser", path=env["PATH"])
        self.assertEqual(run.call_args.args[0], ["/mock/ego-browser", "nodejs"])

    def test_valid_url(self):
        for url in ("https://GEMINI.Google.COM/app", "https://gemini.google.com:443/app"):
            self.assertEqual(self.invoke("--dry-run", "--url", url)[0], 0)

    def test_invalid_url(self):
        for url in ("http://gemini.google.com", "https://gemini.google.com@other.example",
                    "https://gemini.google.com.evil.com", "https://user:pass@gemini.google.com",
                    "https://@gemini.google.com", "https://gemini.google.com:444",
                    "https://gemini.google.com:bad", "https://gemini.google.com:",
                    "https://gemini.google.com/a b", "https://gemini.google.com/\n",
                    "https://gemini.google.com/\\app"):
            self.assertEqual(self.invoke("--url", url)[0], 1)

    def test_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "answer"
            marker = gemini.MARKER + json.dumps(dict(status="ok", text="answer", space_finished=True))
            for raw, expected in [("", 1), (marker + "\n" + marker, 1), (marker, 0)]:
                proc = subprocess.CompletedProcess([], 0, "", raw)
                self.assertEqual(self.invoke("--out", str(path), reply=proc)[0], expected)
                self.assertEqual(path.exists(), expected == 0)
            self.assertEqual(path.read_text(), "answer")

    def test_mode_switch_and_reuse(self):
        existing = gemini.DEFAULT_URL + "/abc"
        new = gemini.DEFAULT_URL + "/new"
        cases = [
            ("toTask", ["--require-pro"], "task", ["task", "fill", "send"], new),
            ("latePair", ["--require-pro"], "task", ["task", "fill", "send"], new),
            ("lateModel", ["--url", existing], "task", ["fill", "send"], existing),
            ("noPair", ["--require-pro"], "task", ["fill", "send"], new),
            ("toChat", ["--mode", "chat"], "chat", ["chat", "fill", "send"], new),
            ("already", [], "task", ["fill", "send"], new),
            ("reuse", ["--url", existing], "task", ["fill", "send"], existing),
            ("urlError", ["--url", existing], "task", ["fill", "send"], existing),
            ("stuck", [], "task", ["task"], None),
        ]
        for scenario, args, mode, events, final_url in cases:
            with self.subTest(scenario=scenario):
                _, dry = self.invoke("--dry-run", *args)
                js = f"const scenario = {json.dumps(scenario)};\n" + FAKE + dry["script"]
                js += f'\nif (finishes !== 1 || JSON.stringify(events) !== JSON.stringify({json.dumps(events)}))'
                js += ' throw Error("unexpected events: " + events);'
                expected_fill = {"lateModel": 3800, "noPair": 6400, "reuse": 4200}.get(scenario)
                if expected_fill is not None:
                    js += f'\nif (filledAt !== {expected_fill}) throw Error("fill time: " + filledAt);'
                proc = subprocess.run(["node", "--input-type=module"], input=js, capture_output=True,
                                      text=True, timeout=5)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                code, data = self.invoke(*args, reply=proc)
                self.assertTrue(data["space_finished"])
                if scenario == "stuck":
                    self.assertEqual((code, data["status"], data["stage"]), (1, "mode_gate_failed", "mode"))
                    self.assertIs(data["paired"], True)
                    self.assertIs(data["has_pro"], False)
                    self.assertNotIn("hello", json.dumps(data))
                else:
                    self.assertEqual((code, data["text"], data["mode"], data["final_url"]),
                                     (0, "new", mode, final_url))

    def test_offline_dom(self):
        cases = [("default", False, "ok"), ("pro", True, "ok"),
                 ("fast", True, "mode_gate_failed"), ("auth", False, "auth_blocked"),
                 ("captcha", False, "captcha_blocked")]
        cleanup_failures = ("cleanup", "retained", "missing", "open", "kept", "unmanaged")
        cases.extend((scenario, False, "browser_error") for scenario in cleanup_failures)
        for scenario, require, status in cases:
            with self.subTest(scenario=scenario):
                script = gemini.build_script("hello", url="https://gemini.google.com/app/abc", require_pro=require)
                js = f"const scenario = {json.dumps(scenario)};\n" + FAKE + script
                expected = int(status in ("ok", "browser_error"))
                js += f'\nif (finishes !== 1 || sends !== {expected}) throw Error("wrong lifecycle");'
                proc = subprocess.run(["node", "--input-type=module"], input=js, capture_output=True,
                                      text=True, timeout=5)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                code, data = self.invoke(reply=proc)
                self.assertEqual(data["status"], status)
                self.assertEqual(code, 2 if status in gemini.BLOCKED else int(status != "ok"))
                self.assertEqual(data.get("text"), "new" if status == "ok" else None)
                self.assertIs(data["space_finished"], scenario not in cleanup_failures)
