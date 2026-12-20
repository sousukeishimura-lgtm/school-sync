#!/usr/bin/env python3
"""PC-side bridge: run agy (Antigravity CLI) headlessly and return JSON.

Runs on the user's PC, invoked by Muse over SSH. Reads the prompt from
stdin, runs `agy -p ... --output-format json`, and always prints exactly
one JSON object to stdout:

  {"ok": bool, "status": str, "response": str, "conversation_id": str|null,
   "usage": ..., "exit_code": int, "source": "json"|"transcript"|"none",
   "error": str|null, "stderr_tail": str}

Fallbacks handled here:
  - Older agy builds exit 0 with empty stdout in print mode; the real
    response lives in ~/.gemini/antigravity-cli/brain/<id>/
    .system_generated/logs/transcript.jsonl (PLANNER_RESPONSE entries).
  - Older agy builds may reject newer flags (--output-format/--mode/
    --sandbox); on an unknown-flag error we retry with minimal flags.
  - Quota/auth failures can also exit 0 with empty stdout; stderr and
    transcript absence are reported so the caller can tell what happened.

Modes:
  plan  - read-only planning (--mode plan when supported, no auto-approve)
  edit  - allow file edits/commands (--dangerously-skip-permissions +
          --sandbox + --mode accept-edits when supported)

Usage:
  echo "prompt" | python3 agy_bridge.py --cwd /path/to/project [--mode plan|edit]
  python3 agy_bridge.py --check
"""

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
    """Return a copy of env without ANTIGRAVITY_* and RPC_PROXY_* variables."""
    src = os.environ if env is None else env
    return {
        k: v for k, v in src.items()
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
    if any(k in blob for k in (
        "unauthenticated",
        "not signed in",
        "please sign in",
        "sign in required",
        "authentication required",
        "authentication failed",
        "invalid_grant",
        "401 unauthorized",
    )):
        return "auth: agy is not signed in on this PC. Run `agy` once interactively to sign in."
    if any(k in blob for k in ("quota", "rate limit", "resource_exhausted", "too many requests")) or QUOTA_429_RE.search(blob):
        return "quota: agy quota/rate limit reached for the signed-in account."
    if "unknown flag" in blob or "unknown shorthand" in blob or "invalid argument" in blob:
        return "flags: this agy build rejected a flag."
    return None


def parse_json_output(stdout):
    """Return parsed dict or None. Tolerates extra non-JSON lines."""
    if not stdout or not stdout.strip():
        return None
    try:
        obj = json.loads(stdout)
        if isinstance(obj, dict) and ("response" in obj or "status" in obj):
            return obj
    except json.JSONDecodeError:
        pass
    # Scan lines from the end for a JSON object with status/response.
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and ("response" in obj or "status" in obj):
                return obj
    return None


def extract_text(entry):
    """Pull human text out of a transcript entry of unknown exact shape."""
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
                t = extract_text(item) if isinstance(item, dict) else (
                    item if isinstance(item, str) else None)
                if t:
                    parts.append(t)
            if parts:
                return "\n".join(parts)
    return None


def snapshot_transcripts(brain_dir=None):
    """Capture pre-run (mtime_ns, size) for all existing transcript.jsonl files."""
    brain = Path(brain_dir) if brain_dir is not None else (
        Path.home() / ".gemini" / "antigravity-cli" / "brain"
    )
    snap = {}
    if not brain.exists():
        return snap
    for path in brain.glob("*/.system_generated/logs/transcript.jsonl"):
        try:
            st = path.stat()
        except OSError:
            continue
        snap[path] = (st.st_mtime_ns, st.st_size)
    return snap


def transcript_fallback(start_ts, before_snapshot=None, brain_dir=None, conversation=None):
    """Find newest transcript created/modified since before_snapshot; return (text, conv_id)."""
    brain = Path(brain_dir) if brain_dir is not None else (
        Path.home() / ".gemini" / "antigravity-cli" / "brain"
    )
    if not brain.exists():
        return None, None
    if conversation:
        conv_str = str(conversation)
        if (
            not conv_str
            or conv_str in (".", "..")
            or "/" in conv_str
            or "\\" in conv_str
            or "\x00" in conv_str
            or ".." in conv_str
        ):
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
        last_text = None
        try:
            with path.open("rb") as fh:
                if prev_size > 0 and cur_size >= prev_size:
                    fh.seek(prev_size)
                raw_bytes = fh.read()
            lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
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
                    last_text = text
        if last_text:
            return last_text, conv_id
    return None, None


def ensure_keyring_env(timeout_s=180, script_path=None):
    """agy persists OAuth credentials via Secret Service; make sure a
    D-Bus session + unlocked gnome-keyring exist and export the bus.

    Returns (ok: bool, error: str | None). Does not swallow failures.
    """
    env_override = os.environ.get("AGY_KEYRING_SCRIPT")
    explicit = False
    if script_path is not None:
        script = Path(script_path)
        explicit = True
    elif env_override:
        script = Path(env_override)
        explicit = True
    else:
        script = Path.home() / "workspace" / "school-daily" / "ensure-keyring.sh"
    if not script.exists():
        if explicit:
            return False, f"ensure-keyring.sh not found: {script}"
        return True, None
    proc = None
    try:
        proc = subprocess.Popen(
            ["bash", "-c", 'source "$1" >/dev/null && printf %s "$DBUS_SESSION_BUS_ADDRESS"', "--", str(script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
        return False, f"ensure-keyring.sh timed out after {timeout_s}s"
    except OSError as exc:
        return False, f"ensure-keyring.sh execution error: {exc}"
    if proc.returncode != 0:
        err_detail = tail((stderr or "").strip(), 400)
        msg = f"ensure-keyring.sh failed (rc={proc.returncode})"
        if err_detail:
            msg = f"{msg}: {err_detail}"
        return False, msg
    addr = (stdout or "").strip()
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
            "error": f"keyring: {kr_err}",
            "stderr_tail": "",
        }
    child_env = clean_agy_env()
    print_timeout = f"{timeout_s}s"
    modern = [agy, "-p", prompt, "--output-format", "json",
              "--print-timeout", print_timeout, "--add-dir", str(cwd)]
    if mode == "edit":
        modern += ["--mode", "accept-edits", "--sandbox",
                   "--dangerously-skip-permissions"]
    else:
        modern += ["--mode", "plan"]
    if model:
        modern += ["--model", model]
    if conversation:
        modern += ["--conversation", conversation]

    minimal = [agy, "-p", prompt, "--print-timeout", print_timeout]
    if mode == "edit":
        minimal += ["--dangerously-skip-permissions"]
    if model:
        minimal += ["--model", model]
    if conversation:
        minimal += ["--conversation", conversation]

    watchdog = timeout_s + 120
    for attempt, cmd in enumerate((modern, minimal)):
        before_snap = snapshot_transcripts()
        start = time.time()
        try:
            proc = subprocess.run(
                cmd, cwd=str(cwd), env=child_env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=watchdog,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False, "status": "TIMEOUT", "response": "",
                "conversation_id": conversation, "usage": None,
                "exit_code": -1, "source": "none",
                "error": f"agy did not finish within {watchdog}s.",
                "stderr_tail": tail(exc.stderr.decode("utf-8", "replace")
                                    if isinstance(exc.stderr, bytes) else (exc.stderr or "")),
            }
        stdout, stderr, code = proc.stdout or "", proc.stderr or "", proc.returncode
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
            ok = status not in ("ERROR", "CANCELED", "CANCELLED",
                                "INTERRUPTED", "INVALID") and bool(response.strip())
            err = None if ok else (classify_error(stderr, stdout)
                                   or f"agy reported status {status}.")
            return {
                "ok": ok, "status": status, "response": response,
                "conversation_id": parsed.get("conversation_id") or conversation,
                "usage": parsed.get("usage"), "exit_code": code,
                "source": "json", "error": err, "stderr_tail": tail(stderr),
            }
        # Only inspect stdout for CLI errors when exit code is non-zero; on exit 0,
        # stdout may contain a valid plain-text response mentioning error keywords.
        stderr_hint = classify_error(stderr, "")
        hint = classify_error(stderr, stdout) if code != 0 else stderr_hint
        if attempt == 0 and code != 0 and hint and hint.startswith("flags:"):
            continue  # retry with minimal flags
        # No JSON: maybe an old build with the empty-stdout bug (exits 0 without classified stderr errors).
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
            # Old build printed plain text (minimal-flags path).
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
            proc = subprocess.run([agy, "--version"], env=clean_agy_env(),
                                  capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=30)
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
    parser.add_argument("--conversation", default=None,
                        help="Resume a previous agy conversation by id.")
    parser.add_argument("--timeout", type=int, default=600,
                        help="Print-mode timeout in seconds (default 600).")
    parser.add_argument("--check", action="store_true",
                        help="Only report agy presence/version as JSON.")
    args = parser.parse_args()

    if args.check:
        do_check()

    if args.timeout < 1:
        emit({"ok": False, "status": "ERROR", "response": "",
              "conversation_id": None, "usage": None, "exit_code": -1,
              "source": "none", "error": "--timeout must be >= 1.", "stderr_tail": ""}, 1)

    if not args.cwd:
        emit({"ok": False, "status": "ERROR", "response": "",
              "conversation_id": None, "usage": None, "exit_code": -1,
              "source": "none", "error": "--cwd is required.", "stderr_tail": ""}, 1)
    cwd = Path(args.cwd).expanduser()
    if not cwd.is_dir():
        emit({"ok": False, "status": "ERROR", "response": "",
              "conversation_id": None, "usage": None, "exit_code": -1,
              "source": "none", "error": f"cwd does not exist: {cwd}",
              "stderr_tail": ""}, 1)

    prompt = sys.stdin.read()
    if not prompt.strip():
        emit({"ok": False, "status": "ERROR", "response": "",
              "conversation_id": None, "usage": None, "exit_code": -1,
              "source": "none", "error": "Empty prompt on stdin.",
              "stderr_tail": ""}, 1)
    prompt_bytes = len(prompt.encode("utf-8"))
    if prompt_bytes > MAX_PROMPT_BYTES:
        emit({"ok": False, "status": "ERROR", "response": "",
              "conversation_id": None, "usage": None, "exit_code": -1,
              "source": "none",
              "error": f"Prompt too long for argv transport ({prompt_bytes} bytes > {MAX_PROMPT_BYTES} bytes). "
                       "Shorten it or put context in repo files agy can read.",
              "stderr_tail": ""}, 1)

    agy = find_agy()
    if not agy:
        emit({"ok": False, "status": "ERROR", "response": "",
              "conversation_id": None, "usage": None, "exit_code": -1,
              "source": "none",
              "error": "agy binary not found. Install Antigravity CLI or set AGY_BIN.",
              "stderr_tail": ""}, 1)

    result = run_agy(agy, prompt, cwd, args.mode, args.model,
                     args.conversation, args.timeout)
    emit(result, 0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
