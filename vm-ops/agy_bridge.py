#!/usr/bin/env python3
"""Headless bridge for agy (Antigravity CLI) returning a single JSON object.

Improvements:
  - Process-group timeout isolation (start_new_session + os.killpg) for both keyring & agy
  - Prefers repo-local vm-ops/ensure-keyring.sh over legacy ~/workspace/school-daily/
  - Safe flag fallback (never drops --sandbox while keeping --dangerously-skip-permissions)
  - O(1) transcript snapshot when --conversation is provided & reverse scan in fallback
  - Multi-line JSON parsing via json.JSONDecoder().raw_decode
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

MAX_PROMPT_BYTES = 90000
QUOTA_429_RE = re.compile(
    r"\b(?:http\s+429|status(?:\s+code)?[:=\s]+429|error[:\s]+429|429\s+too\s+many\s+requests)\b",
    re.IGNORECASE,
)


def _run_with_pgroup_timeout(
    cmd: list[str],
    *,
    timeout_s: int,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str, bool]:
    """Run subprocess in its own process group and SIGKILL the group on timeout."""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
        return proc.returncode, stdout or "", stderr or "", False
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            out2, err2 = proc.communicate(timeout=5)
        except Exception:
            out2, err2 = "", ""
        raw_err = exc.stderr
        if isinstance(raw_err, bytes):
            raw_err = raw_err.decode("utf-8", "replace")
        return -1, out2 or "", (raw_err or err2 or ""), True


def find_agy():
    env = os.environ.get("AGY_BIN")
    if env and Path(env).exists():
        return env
    found = shutil.which("agy")
    if found:
        return found
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / "agy",
        home / ".local" / "bin" / "agy.exe",
        home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def clean_agy_env(env=None):
    src = os.environ if env is None else env
    return {
        k: v
        for k, v in src.items()
        if not (k.startswith("ANTIGRAVITY_") or k.startswith("RPC_PROXY_"))
    }


def emit(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    sys.exit(code)


def tail(text, n=2000):
    if not text:
        return ""
    return text[-n:]


def classify_error(stderr, stdout):
    blob = ((stderr or "") + "\n" + (stdout or "")).lower()
    if any(
        k in blob
        for k in (
            "unauthenticated",
            "not signed in",
            "please sign in",
            "sign in required",
            "authentication required",
            "authentication failed",
            "invalid_grant",
            "401 unauthorized",
        )
    ):
        return "auth: agy is not signed in on this PC. Run `agy` once interactively to sign in."
    if any(k in blob for k in ("quota", "rate limit", "resource_exhausted", "too many requests")) or QUOTA_429_RE.search(blob):
        return "quota: agy quota/rate limit reached for the signed-in account."
    if "unknown flag" in blob or "unknown shorthand" in blob or "invalid argument" in blob:
        return "flags: this agy build rejected a flag."
    return None


def parse_json_output(stdout):
    """Return parsed dict with 'response' or 'status', tolerating extra log lines and multi-line JSON."""
    if not stdout or not stdout.strip():
        return None
    text = stdout.strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict) and ("response" in obj or "status" in obj):
            return obj
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    last_valid = None
    idx = 0
    while True:
        pos = text.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end_pos = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            idx = pos + 1
            continue
        if isinstance(obj, dict) and ("response" in obj or "status" in obj):
            last_valid = obj
        idx = max(pos + 1, end_pos)
    return last_valid


def extract_text(entry):
    if not isinstance(entry, dict):
        return None
    for key in ("response", "text", "content", "message", "output"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, dict):
            inner = extract_text(val)
            if inner:
                return inner
        if isinstance(val, list):
            parts = []
            for item in val:
                t = (
                    extract_text(item)
                    if isinstance(item, dict)
                    else (item if isinstance(item, str) else None)
                )
                if t:
                    parts.append(t)
            if parts:
                return "\n".join(parts)
    return None


def _is_valid_conv_id(conv_str: str) -> bool:
    return bool(
        conv_str
        and conv_str not in (".", "..")
        and "/" not in conv_str
        and "\\" not in conv_str
        and "\x00" not in conv_str
        and ".." not in conv_str
    )


def snapshot_transcripts(brain_dir=None, conversation=None):
    """Capture pre-run (mtime_ns, size) for target transcript (O(1) if conversation set)."""
    brain = (
        Path(brain_dir)
        if brain_dir is not None
        else (Path.home() / ".gemini" / "antigravity-cli" / "brain")
    )
    snap = {}
    if not brain.exists():
        return snap
    if conversation:
        conv_str = str(conversation)
        if not _is_valid_conv_id(conv_str):
            return snap
        target = brain / conv_str / ".system_generated" / "logs" / "transcript.jsonl"
        paths = [target] if target.exists() else []
    else:
        paths = list(brain.glob("*/.system_generated/logs/transcript.jsonl"))
    for path in paths:
        try:
            st = path.stat()
        except OSError:
            continue
        snap[path] = (st.st_mtime_ns, st.st_size)
    return snap


def transcript_fallback(start_ts, before_snapshot=None, brain_dir=None, conversation=None):
    """Find newest transcript modified since before_snapshot; scan from end for last PLANNER_RESPONSE."""
    brain = (
        Path(brain_dir)
        if brain_dir is not None
        else (Path.home() / ".gemini" / "antigravity-cli" / "brain")
    )
    if not brain.exists():
        return None, None
    if conversation:
        conv_str = str(conversation)
        if not _is_valid_conv_id(conv_str):
            return None, None
        target = brain / conv_str / ".system_generated" / "logs" / "transcript.jsonl"
        paths = [target] if target.exists() else []
    else:
        paths = list(brain.glob("*/.system_generated/logs/transcript.jsonl"))

    candidates = []
    for path in paths:
        try:
            st = path.stat()
        except OSError:
            continue
        if before_snapshot is not None:
            prev = before_snapshot.get(path)
            if prev is not None and (st.st_mtime_ns, st.st_size) == prev:
                continue
            prev_size = prev[1] if prev is not None else 0
            if prev is not None and st.st_size <= prev_size and st.st_mtime_ns <= prev[0]:
                continue
        else:
            if st.st_mtime < start_ts:
                continue
            prev_size = 0
        candidates.append((st.st_mtime_ns, path, prev_size, st.st_size))

    if not candidates:
        return None, None
    candidates.sort(key=lambda x: x[0], reverse=True)
    for _, path, prev_size, cur_size in candidates:
        conv_id = path.parts[-4] if len(path.parts) >= 4 else None
        try:
            with path.open("rb") as fh:
                if prev_size > 0 and cur_size >= prev_size:
                    fh.seek(prev_size)
                raw_bytes = fh.read()
            lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = str(entry.get("type", "")).upper()
            if "PLANNER_RESPONSE" in etype or etype in ("RESPONSE", "MODEL_RESPONSE"):
                text = extract_text(entry)
                if text:
                    return text, conv_id
    return None, None


def ensure_keyring_env(timeout_s=180, script_path=None):
    env_override = os.environ.get("AGY_KEYRING_SCRIPT")
    explicit = False
    if script_path is not None:
        script = Path(script_path)
        explicit = True
    elif env_override:
        script = Path(env_override)
        explicit = True
    else:
        local_script = Path(__file__).resolve().parent / "ensure-keyring.sh"
        legacy_script = Path.home() / "workspace" / "school-daily" / "ensure-keyring.sh"
        script = local_script if local_script.exists() else legacy_script

    if not script.exists():
        if explicit:
            return False, f"ensure-keyring.sh not found: {script}"
        return True, None

    try:
        rc, stdout, stderr, timed_out = _run_with_pgroup_timeout(
            [
                "bash",
                "-c",
                'source "$1" >/dev/null && printf %s "$DBUS_SESSION_BUS_ADDRESS"',
                "--",
                str(script),
            ],
            timeout_s=timeout_s,
        )
    except OSError as exc:
        return False, f"ensure-keyring.sh execution error: {exc}"

    if timed_out:
        return False, f"ensure-keyring.sh timed out after {timeout_s}s"
    if rc != 0:
        err_detail = tail(stderr.strip(), 400)
        msg = f"ensure-keyring.sh failed (rc={rc})"
        if err_detail:
            msg = f"{msg}: {err_detail}"
        return False, msg
    addr = stdout.strip()
    if not addr:
        return False, "ensure-keyring.sh succeeded but DBUS_SESSION_BUS_ADDRESS is empty"
    os.environ["DBUS_SESSION_BUS_ADDRESS"] = addr
    return True, None


def run_agy(agy, prompt, cwd, mode, model, conversation, timeout_s):
    kr_ok, kr_err = ensure_keyring_env()
    if not kr_ok:
        return {
            "ok": False, "status": "ERROR", "response": "",
            "conversation_id": conversation, "usage": None,
            "exit_code": -1, "source": "none",
            "error": f"keyring: {kr_err}", "stderr_tail": "",
        }
    child_env = clean_agy_env()
    print_timeout = f"{timeout_s}s"
    modern = [
        agy, "-p", prompt, "--output-format", "json",
        "--print-timeout", print_timeout, "--add-dir", str(cwd),
    ]
    if mode == "edit":
        modern += ["--mode", "accept-edits", "--sandbox", "--dangerously-skip-permissions"]
    else:
        modern += ["--mode", "plan"]
    if model:
        modern += ["--model", model]
    if conversation:
        modern += ["--conversation", conversation]

    # Never drop --sandbox while retaining --dangerously-skip-permissions in edit mode.
    attempts: list[list[str]] = [modern]
    if mode == "plan":
        minimal = [agy, "-p", prompt, "--print-timeout", print_timeout]
        if model:
            minimal += ["--model", model]
        if conversation:
            minimal += ["--conversation", conversation]
        attempts.append(minimal)

    watchdog = timeout_s + 120
    for attempt_idx, cmd in enumerate(attempts):
        before_snap = snapshot_transcripts(conversation=conversation)
        start = time.time()
        try:
            code, stdout, stderr, timed_out = _run_with_pgroup_timeout(
                cmd, timeout_s=watchdog, cwd=cwd, env=child_env
            )
        except OSError as exc:
            return {
                "ok": False, "status": "ERROR", "response": "",
                "conversation_id": conversation, "usage": None,
                "exit_code": -1, "source": "none",
                "error": f"agy execution error: {exc}", "stderr_tail": "",
            }
        if timed_out:
            return {
                "ok": False, "status": "TIMEOUT", "response": "",
                "conversation_id": conversation, "usage": None,
                "exit_code": -1, "source": "none",
                "error": f"agy did not finish within {watchdog}s.",
                "stderr_tail": tail(stderr),
            }

        parsed = parse_json_output(stdout)
        if parsed is not None:
            status = str(parsed.get("status", "SUCCESS")).upper()
            raw_resp = parsed.get("response")
            if isinstance(raw_resp, str):
                response = raw_resp
            elif isinstance(raw_resp, (dict, list)):
                response = extract_text({"response": raw_resp}) or ""
            elif raw_resp is None:
                response = ""
            else:
                response = str(raw_resp)
            ok = status not in ("ERROR", "CANCELED", "CANCELLED", "INTERRUPTED", "INVALID") and bool(response.strip())
            err = None if ok else (classify_error(stderr, stdout) or f"agy reported status {status}.")
            return {
                "ok": ok, "status": status, "response": response,
                "conversation_id": parsed.get("conversation_id") or conversation,
                "usage": parsed.get("usage"), "exit_code": code,
                "source": "json", "error": err, "stderr_tail": tail(stderr),
            }

        stderr_hint = classify_error(stderr, "")
        hint = classify_error(stderr, stdout) if code != 0 else stderr_hint
        if attempt_idx == 0 and len(attempts) > 1 and code != 0 and hint and hint.startswith("flags:"):
            continue
        if code == 0 and not stderr_hint:
            text, conv_id = transcript_fallback(start, before_snapshot=before_snap, conversation=conversation)
            if text:
                return {
                    "ok": True, "status": "SUCCESS", "response": text,
                    "conversation_id": conv_id or conversation, "usage": None,
                    "exit_code": code, "source": "transcript", "error": None,
                    "stderr_tail": tail(stderr),
                }
        plain = stdout.strip()
        if plain and code == 0 and not stderr_hint:
            return {
                "ok": True, "status": "SUCCESS", "response": plain,
                "conversation_id": conversation, "usage": None,
                "exit_code": code, "source": "json", "error": None,
                "stderr_tail": tail(stderr),
            }
        return {
            "ok": False, "status": "ERROR", "response": "",
            "conversation_id": conversation, "usage": None,
            "exit_code": code, "source": "none",
            "error": hint or "agy produced no response (empty stdout, no transcript). "
                             "Check sign-in and quota by running `agy` interactively on the PC.",
            "stderr_tail": tail(stderr),
        }
    raise AssertionError("unreachable")


def do_check():
    agy = find_agy()
    info = {
        "ok": agy is not None,
        "agy_path": agy,
        "agy_version": None,
        "python": sys.version.split()[0],
        "home": str(Path.home()),
        "brain_exists": (Path.home() / ".gemini" / "antigravity-cli" / "brain").exists(),
    }
    if agy:
        try:
            proc = subprocess.run(
                [agy, "--version"], env=clean_agy_env(), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
            )
            info["agy_version"] = (proc.stdout or proc.stderr or "").strip()
        except (subprocess.TimeoutExpired, OSError) as exc:
            info["ok"] = False
            info["error"] = f"agy --version failed: {exc}"
    emit(info, 0 if info["ok"] else 1)


def main():
    parser = argparse.ArgumentParser(description="Run agy headlessly, return JSON.")
    parser.add_argument("--cwd", help="Project directory agy should work in.")
    parser.add_argument("--mode", choices=("plan", "edit"), default="plan")
    parser.add_argument("--model", default=None)
    parser.add_argument("--conversation", default=None, help="Resume a previous agy conversation by id.")
    parser.add_argument("--timeout", type=int, default=600, help="Print-mode timeout in seconds (default 600).")
    parser.add_argument("--check", action="store_true", help="Only report agy presence/version as JSON.")
    args = parser.parse_args()

    if args.check:
        do_check()

    if args.timeout < 1:
        emit({"ok": False, "status": "ERROR", "response": "", "conversation_id": None, "usage": None,
              "exit_code": -1, "source": "none", "error": "--timeout must be >= 1.", "stderr_tail": ""}, 1)

    if not args.cwd:
        emit({"ok": False, "status": "ERROR", "response": "", "conversation_id": None, "usage": None,
              "exit_code": -1, "source": "none", "error": "--cwd is required.", "stderr_tail": ""}, 1)
    cwd = Path(args.cwd).expanduser()
    if not cwd.is_dir():
        emit({"ok": False, "status": "ERROR", "response": "", "conversation_id": None, "usage": None,
              "exit_code": -1, "source": "none", "error": f"cwd does not exist: {cwd}", "stderr_tail": ""}, 1)

    prompt = sys.stdin.read()
    if not prompt.strip():
        emit({"ok": False, "status": "ERROR", "response": "", "conversation_id": None, "usage": None,
              "exit_code": -1, "source": "none", "error": "Empty prompt on stdin.", "stderr_tail": ""}, 1)
    prompt_bytes = len(prompt.encode("utf-8"))
    if prompt_bytes > MAX_PROMPT_BYTES:
        emit({"ok": False, "status": "ERROR", "response": "", "conversation_id": None, "usage": None,
              "exit_code": -1, "source": "none",
              "error": f"Prompt too long for argv transport ({prompt_bytes} bytes > {MAX_PROMPT_BYTES} bytes). "
                       "Shorten it or put context in repo files agy can read.",
              "stderr_tail": ""}, 1)

    agy = find_agy()
    if not agy:
        emit({"ok": False, "status": "ERROR", "response": "", "conversation_id": None, "usage": None,
              "exit_code": -1, "source": "none",
              "error": "agy binary not found. Install Antigravity CLI or set AGY_BIN.", "stderr_tail": ""}, 1)

    result = run_agy(agy, prompt, cwd, args.mode, args.model, args.conversation, args.timeout)
    emit(result, 0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
