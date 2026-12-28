#!/usr/bin/env python3
"""Single-process Stage 2 orchestrator for school-sync.

Replaces multi-spawn bash orchestration with in-process Python calls:
  1. 3-state check (noop / summary_only / needs_prepare)
  2. pre_processor prepare (bypass / cache / AI input)
  3. Optional keyring unlock + single-turn agy JSON conversion
  4. pre_processor merge
  5. Calendar sync (list -> plan -> execute_sync_plan -> record_synced -> 3-line summary)
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_DIR = Path(os.environ.get("REPO_DIR") or Path(__file__).resolve().parent)
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import pre_processor
import sync_common
import sync_planner

AUTH_LOG_RE = re.compile(
    r'needs authentication|no credentials found: run gcalendar auth login|'
    r'"status"\s*:\s*"not_connected"|insufficientPermissions',
    re.IGNORECASE,
)


def _strip_nested_agy_env() -> None:
    for k in list(os.environ.keys()):
        if k.startswith(("ANTIGRAVITY_", "RPC_PROXY_")):
            os.environ.pop(k, None)


def _resolve_keyring_script(repo_dir: Path) -> tuple[Path | None, bool]:
    explicit = (os.environ.get("AGY_KEYRING_SCRIPT") or "").strip()
    if explicit:
        return Path(explicit), True
    repo_script = repo_dir / "vm-ops" / "ensure-keyring.sh"
    if repo_script.is_file():
        return repo_script, False
    legacy_script = Path.home() / "workspace" / "school-daily" / "ensure-keyring.sh"
    if legacy_script.is_file():
        return legacy_script, False
    return None, False


def _ensure_keyring_unlocked(repo_dir: Path) -> tuple[bool, str]:
    script, explicit = _resolve_keyring_script(repo_dir)
    if script is None:
        return True, "none"
    if not script.is_file():
        if explicit:
            print(f"ERROR: AGY_KEYRING_SCRIPT not found: {script}", file=sys.stderr)
            return False, "keyring_script_missing"
        return True, "none"

    timeout_s = max(1, sync_common.cfg_int(os.environ.get("AGY_KEYRING_TIMEOUT_SEC"), 180))
    proc = subprocess.Popen(
        [
            "bash",
            "-c",
            'source "$1" >/dev/null && printf %s "$DBUS_SESSION_BUS_ADDRESS"',
            "--",
            str(script),
        ],
        stdout=subprocess.PIPE,
        stderr=None,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        print(f"ERROR: ensure-keyring.sh timed out after {timeout_s}s", file=sys.stderr)
        return False, "keyring_timeout"

    if proc.returncode != 0:
        print(f"ERROR: ensure-keyring.sh failed with exit code {proc.returncode}", file=sys.stderr)
        return False, f"keyring_failed_rc_{proc.returncode}"

    bus_addr = (out or "").strip()
    if bus_addr:
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = bus_addr
    print("INFO: keyring unlocked and ready", file=sys.stderr)
    return True, "none"


def _run_agy_json(prompt_text: str, model: str, timeout_s: int = 330) -> tuple[int, str, str]:
    """Run agy in single-turn print mode with process-group timeout protection."""
    cmd = ["agy", "-p", prompt_text, "--print-timeout", "300s", "--model", model]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
        return proc.returncode, stdout or "", stderr or ""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        return 124, "", f"agy timed out after {timeout_s}s"
    except OSError as exc:
        return 127, "", str(exc)


class Stage2Status:
    def __init__(self, status_file: Path) -> None:
        self.status_file = status_file
        self.substage = "init"
        self.sync_ok = 0
        self.ai_failed = 0
        self.ai_failed_reason = "none"
        self.agy_rc = ""

    def flush(self) -> None:
        lines = [
            f"substage={self.substage}",
            f"sync_ok={self.sync_ok}",
            f"ai_failed={self.ai_failed}",
            f"ai_failed_reason={self.ai_failed_reason}",
        ]
        if self.agy_rc != "":
            lines.append(f"agy_rc={self.agy_rc}")
        try:
            sync_common.atomic_write_text(self.status_file, "\n".join(lines) + "\n", mode=0o600)
        except Exception:
            pass


def _write_3lines(last_3lines_file: Path, content: str) -> None:
    text = content.rstrip("\n") + "\n"
    sync_common.atomic_write_text(last_3lines_file, text, mode=0o600)
    sys.stdout.write(text)
    sys.stdout.flush()


def _sync_calendar(
    *,
    repo_dir: Path,
    data_dir: Path,
    config: dict[str, Any],
    collected_file: Path,
    last_3lines_file: Path,
    should_record: bool,
    status: Stage2Status,
    now_str: str,
) -> bool:
    existing_file = data_dir / "existing_events.json"
    plan_file = data_dir / "sync_plan.json"
    cli_log_file = data_dir / "calendar_cli.log"

    for p in (plan_file, existing_file, cli_log_file):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    sync_common.atomic_write_text(cli_log_file, "", mode=0o600)

    status.substage = "sync_window"
    now_dt = sync_common.parse_now_jst(now_str)
    win = sync_planner.compute_sync_window(config, now_jst=now_dt)
    existing_argv = win.get("existing_events_argv")
    if not existing_argv:
        print("ERROR: existing_events_argv could not be resolved", file=sys.stderr)
        return False

    status.substage = "sync_existing"
    try:
        proc = subprocess.run(
            existing_argv,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except Exception as exc:
        print(f"ERROR: existing_events fetch exception: {exc}", file=sys.stderr)
        return False

    if proc.stderr:
        with cli_log_file.open("a", encoding="utf-8") as fh:
            fh.write(proc.stderr)
    if proc.returncode != 0:
        if AUTH_LOG_RE.search(f"{proc.stdout}\n{proc.stderr}"):
            print("ERROR: Google Calendar auth required (existing_events)", file=sys.stderr)
        else:
            print(f"ERROR: existing_events fetch failed (rc={proc.returncode})", file=sys.stderr)
        return False

    sync_common.atomic_write_text(existing_file, proc.stdout or "[]", mode=0o600)

    status.substage = "sync_plan"
    try:
        collected = json.loads(collected_file.read_text(encoding="utf-8"))
        existing_raw = (proc.stdout or "").strip()
        existing_events = sync_planner._extract_existing_events(json.loads(existing_raw)) if existing_raw else []
        plan = sync_planner.compute_sync_plan(collected, existing_events, config)
        sync_common.atomic_write_json(plan_file, plan, compact=False)
    except Exception as exc:
        print(f"ERROR: sync plan generation failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        return False

    status.substage = "sync_execute"
    report = sync_planner.execute_sync_plan(plan)
    if not report.get("ok"):
        print(
            f"ERROR: calendar plan execution failed (failed={report.get('failed_actions')} aborted_auth={report.get('aborted_auth')})",
            file=sys.stderr,
        )
        return False

    status.sync_ok = 1
    status.substage = "sync_record"
    if should_record:
        try:
            sync_planner.record_synced_state(data_dir, config, now_jst=now_dt)
        except Exception as exc:
            print(f"WARN: record_synced_state failed ({type(exc).__name__}); next run will re-sync", file=sys.stderr)

    status.substage = "sync_3lines"
    summary3 = sync_planner.format_3lines_summary(
        data_dir,
        ai_failed_reason=status.ai_failed_reason if status.ai_failed else "",
    )
    _write_3lines(last_3lines_file, summary3)
    status.substage = "done"
    return True


def main() -> int:
    os.umask(0o077)
    _strip_nested_agy_env()

    repo_dir = Path(os.environ.get("REPO_DIR") or Path(__file__).resolve().parent)
    os.chdir(repo_dir)

    data_dir = repo_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(data_dir, 0o700)

    raw_file = data_dir / "raw_scrape.json"
    last_state_file = data_dir / "last_synced_state.json"
    config_file = repo_dir / "config.json"
    timetable_file = repo_dir / "docs" / "timetable-2026.md"
    cache_file = data_dir / "parsed_items_cache.json"
    ai_input_file = data_dir / "ai_input.json"
    ai_meta_file = data_dir / "ai_meta.json"
    ai_output_file = data_dir / "ai_output.json"
    collected_file = data_dir / "collected.json"
    prompt_file = repo_dir / "prompt.md"

    last_3lines_file = Path(os.environ.get("LAST_3LINES_FILE") or (data_dir / "last_3lines.txt"))
    status_file = Path(os.environ.get("STAGE2_STATUS_FILE") or (data_dir / "last_stage2_status.txt"))
    force_sync = sync_common.cfg_bool(os.environ.get("FORCE_SYNC", "0"))
    agy_model = os.environ.get("PIPELINE_AGY_MODEL") or "gemini-4-hydrogen-medium"
    now_str = (os.environ.get("SCHOOL_SYNC_NOW") or "").strip()

    status = Stage2Status(status_file)
    try:
        config = sync_common.load_json_safe(config_file, {})
        if not isinstance(config, dict):
            config = {}

        # 1. 3-state check
        status.substage = "check_state"
        chk_res = pre_processor.evaluate_state(
            raw_path=raw_file,
            last_state_path=last_state_file,
            config=config,
            force=force_sync,
            now_str=now_str,
        )
        state = chk_res["state"]

        if state == "noop":
            status.substage = "noop"
            status.sync_ok = 1
            print(
                "METRICS: mode=noop items_total=0 items_bypassed=0 items_cached=0 "
                "items_sent_to_ai=0 ai_input_chars=0 ai_output_chars=0",
                file=sys.stderr,
            )
            _write_3lines(
                last_3lines_file,
                "取得: 変更なし / 新規登録: 0件 / 重複スキップ: 0件\n主な内容: 新規予定なし\n要確認: なし",
            )
            status.substage = "done"
            return 0

        if state == "summary_only" and collected_file.is_file():
            status.substage = "summary_only"
            if pre_processor.refresh_summary_file(collected_file, config=config, now_str=now_str):
                print(
                    "METRICS: mode=summary_only items_total=0 items_bypassed=0 items_cached=0 "
                    "items_sent_to_ai=0 ai_input_chars=0 ai_output_chars=0",
                    file=sys.stderr,
                )
                ok = _sync_calendar(
                    repo_dir=repo_dir,
                    data_dir=data_dir,
                    config=config,
                    collected_file=collected_file,
                    last_3lines_file=last_3lines_file,
                    should_record=True,
                    status=status,
                    now_str=now_str,
                )
                return 0 if ok else 1
            print("WARN: collected.json invalid during summary_only; falling back to prepare", file=sys.stderr)

        # 2. prepare
        status.substage = "prepare"
        prep_res = pre_processor.run_prepare(
            raw_path=raw_file,
            cache_path=cache_file,
            config=config,
            timetable_path=timetable_file if timetable_file.is_file() else None,
            prompt_path=prompt_file if prompt_file.is_file() else None,
            out_input=ai_input_file,
            out_meta=ai_meta_file,
            out_collected=collected_file,
            now_str=now_str,
        )
        if prep_res is None:
            return 1

        needs_ai = bool(prep_res["needs_ai"])
        ai_input_chars = int(prep_res["ai_input_chars"])
        batch_truncated = bool(prep_res["batch_truncated"])

        if not needs_ai:
            ok = _sync_calendar(
                repo_dir=repo_dir,
                data_dir=data_dir,
                config=config,
                collected_file=collected_file,
                last_3lines_file=last_3lines_file,
                should_record=(not batch_truncated),
                status=status,
                now_str=now_str,
            )
            return 0 if ok else 1

        # 3. keyring + agy
        status.substage = "keyring"
        kr_ok, kr_reason = _ensure_keyring_unlocked(repo_dir)
        if not kr_ok:
            print("WARN: keyring unavailable; treating as AI failure (bypass items still sync)", file=sys.stderr)
            status.ai_failed = 1
            status.ai_failed_reason = kr_reason

        status.substage = "agy"
        if not prompt_file.is_file() or not ai_input_file.is_file():
            print("ERROR: prompt.md or ai_input.json missing", file=sys.stderr)
            return 1

        if ai_output_file.exists():
            ai_output_file.unlink()

        if status.ai_failed == 0:
            combined_prompt = (
                f"{prompt_file.read_text(encoding='utf-8').rstrip()}\n\n"
                f"# 入力 JSON\n{ai_input_file.read_text(encoding='utf-8').strip()}\n"
            )
            combined_bytes = len(combined_prompt.encode("utf-8"))
            if combined_bytes > 110000:
                print(
                    f"WARN: COMBINED_PROMPT exceeds safe MAX_ARG_STRLEN margin ({combined_bytes} bytes); falling back to partial sync",
                    file=sys.stderr,
                )
                status.ai_failed = 1
                status.ai_failed_reason = "prompt_too_large"
            else:
                agy_rc, agy_out, agy_err = _run_agy_json(combined_prompt, agy_model)
                status.agy_rc = str(agy_rc)
                if agy_err.strip():
                    print(agy_err.strip()[:500], file=sys.stderr)
                if agy_rc != 0:
                    print(f"WARN: agy exited with code {agy_rc}; falling back to partial sync", file=sys.stderr)
                    status.ai_failed = 1
                    status.ai_failed_reason = f"agy_exit_{agy_rc}"
                elif not agy_out.strip():
                    print(f"WARN: agy produced empty output (rc={agy_rc}); falling back to partial sync", file=sys.stderr)
                    status.ai_failed = 1
                    status.ai_failed_reason = "agy_empty_output"
                else:
                    sync_common.atomic_write_text(ai_output_file, agy_out, mode=0o600)

        # 4. merge + sync
        status.substage = "merge"
        merge_res = pre_processor.run_merge(
            meta_path=ai_meta_file,
            ai_output_path=ai_output_file if status.ai_failed == 0 else None,
            ai_failed=(status.ai_failed == 1),
            cache_path=cache_file,
            config=config,
            out_collected=collected_file,
            ai_input_chars=ai_input_chars,
            now_str=now_str,
        )
        if merge_res is None:
            return 1

        ai_partial_failure = bool(merge_res.get("ai_partial_failure"))
        should_record = (status.ai_failed == 0) and (not ai_partial_failure) and (not batch_truncated)
        ok = _sync_calendar(
            repo_dir=repo_dir,
            data_dir=data_dir,
            config=config,
            collected_file=collected_file,
            last_3lines_file=last_3lines_file,
            should_record=should_record,
            status=status,
            now_str=now_str,
        )
        return 0 if ok else 1
    finally:
        status.flush()


if __name__ == "__main__":
    raise SystemExit(main())
