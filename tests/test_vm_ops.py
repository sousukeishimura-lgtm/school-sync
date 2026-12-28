#!/usr/bin/env python3
"""Regression tests for vm-ops/ (proxy-connect.py, agy_bridge.py, ensure-keyring.sh)."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
VM_OPS_DIR = REPO_ROOT / "vm-ops"
PROXY_CONNECT_PATH = VM_OPS_DIR / "proxy-connect.py"
AGY_BRIDGE_PATH = VM_OPS_DIR / "agy_bridge.py"
ENSURE_KEYRING_PATH = VM_OPS_DIR / "ensure-keyring.sh"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


agy_bridge = _load_module("vm_ops_agy_bridge", AGY_BRIDGE_PATH)


def _start_mock_connect_proxy(echo_mode: bool = True):
    """Start a local TCP mock HTTP CONNECT proxy that records the request header."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    captured = {"headers": [], "received_bytes": 0}

    def _serve():
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(10)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            hdr, rest = buf.split(b"\r\n\r\n", 1)
            captured["headers"].append(hdr.decode("latin1", errors="replace"))
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                captured["received_bytes"] += len(rest)
                if echo_mode:
                    conn.sendall(rest)
            while True:
                try:
                    data = conn.recv(65536)
                except OSError:
                    break
                if not data:
                    break
                captured["received_bytes"] += len(data)
                if echo_mode:
                    conn.sendall(data)
            try:
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    return srv, port, captured, t


class TestVmOps(unittest.TestCase):
    def test_pr17_proxy_connect_256kb_and_auth_decoding(self) -> None:
        # 1. 256KB bidirectional transfer + URL-encoded credentials (user%40a:p%40ss)
        srv, port, captured, t = _start_mock_connect_proxy(echo_mode=True)
        try:
            payload = (b"0123456789abcdef" * 16384)  # 262,144 bytes (256KB)
            env = dict(os.environ)
            env["HTTPS_PROXY"] = f"http://user%40a:p%40ss@127.0.0.1:{port}"
            env.pop("https_proxy", None)
            proc = subprocess.run(
                [sys.executable, str(PROXY_CONNECT_PATH), "github.com", "22"],
                input=payload,
                env=env,
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", "replace"))
            self.assertEqual(proc.stdout, payload)
            t.join(timeout=5)
            self.assertEqual(len(captured["headers"]), 1)
            expected_auth = base64.b64encode(b"user@a:p@ss").decode("ascii")
            self.assertIn(f"Proxy-Authorization: Basic {expected_auth}", captured["headers"][0])
        finally:
            srv.close()

        # 2. Password-only credentials (:token)
        srv2, port2, captured2, t2 = _start_mock_connect_proxy(echo_mode=True)
        try:
            env2 = dict(os.environ)
            env2["HTTPS_PROXY"] = f"http://:token@127.0.0.1:{port2}"
            env2.pop("https_proxy", None)
            proc2 = subprocess.run(
                [sys.executable, str(PROXY_CONNECT_PATH), "github.com", "22"],
                input=b"hello-tunnel",
                env=env2,
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, msg=proc2.stderr.decode("utf-8", "replace"))
            self.assertEqual(proc2.stdout, b"hello-tunnel")
            t2.join(timeout=5)
            expected_pw_only = base64.b64encode(b":token").decode("ascii")
            self.assertIn(f"Proxy-Authorization: Basic {expected_pw_only}", captured2["headers"][0])
        finally:
            srv2.close()

    def test_pr17_agy_bridge_classify_error_and_transcript_snapshot(self) -> None:
        # Bare "login" / "auth" in ordinary error messages must not misclassify as auth:
        self.assertIsNone(agy_bridge.classify_error("loginClassiIfNeeded failed", ""))
        self.assertIsNone(agy_bridge.classify_error("author field missing", ""))
        # Explicit auth errors still classify as auth:
        self.assertTrue((agy_bridge.classify_error("Error: unauthenticated", "") or "").startswith("auth:"))
        self.assertTrue((agy_bridge.classify_error("User is not signed in", "") or "").startswith("auth:"))

        # clean_agy_env strips ANTIGRAVITY_* and RPC_PROXY_*
        cleaned = agy_bridge.clean_agy_env({
            "PATH": "/usr/bin",
            "ANTIGRAVITY_SESSION": "abc",
            "RPC_PROXY_PORT": "1234",
            "KEEP_ME": "1",
        })
        self.assertNotIn("ANTIGRAVITY_SESSION", cleaned)
        self.assertNotIn("RPC_PROXY_PORT", cleaned)
        self.assertEqual(cleaned["KEEP_ME"], "1")

        # transcript_fallback must not return pre-existing transcript.jsonl
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td)
            old_dir = brain / "conv-old" / ".system_generated" / "logs"
            old_dir.mkdir(parents=True)
            old_path = old_dir / "transcript.jsonl"
            old_path.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "response": "OLD STALE RESPONSE"}) + "\n",
                encoding="utf-8",
            )
            before_snap = agy_bridge.snapshot_transcripts(brain_dir=brain)
            start_ts = time.time()

            # No new transcript written -> must return (None, None)
            txt, cid = agy_bridge.transcript_fallback(start_ts, before_snapshot=before_snap, brain_dir=brain)
            self.assertIsNone(txt)
            self.assertIsNone(cid)

            # New transcript created after snapshot -> must be returned
            new_dir = brain / "conv-new" / ".system_generated" / "logs"
            new_dir.mkdir(parents=True)
            new_path = new_dir / "transcript.jsonl"
            new_path.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "response": "FRESH RESPONSE"}) + "\n",
                encoding="utf-8",
            )
            txt2, cid2 = agy_bridge.transcript_fallback(start_ts, before_snapshot=before_snap, brain_dir=brain)
            self.assertEqual(txt2, "FRESH RESPONSE")
            self.assertEqual(cid2, "conv-new")

    def test_pr17_agy_bridge_keyring_error_and_prompt_bytes_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_kr = Path(td) / "ensure-keyring.sh"
            bad_kr.write_text("#!/usr/bin/env bash\necho 'boom' >&2\nreturn 1 2>/dev/null || exit 1\n", encoding="utf-8")
            ok, err = agy_bridge.ensure_keyring_env(timeout_s=10, script_path=bad_kr)
            self.assertFalse(ok)
            self.assertIn("failed", err or "")

            # Prompt exceeding 90,000 UTF-8 bytes is rejected cleanly via CLI
            big_prompt = "あ" * 31000  # 93,000 UTF-8 bytes (> 90,000)
            proc = subprocess.run(
                [sys.executable, str(AGY_BRIDGE_PATH), "--cwd", td],
                input=big_prompt,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            out_obj = json.loads(proc.stdout)
            self.assertFalse(out_obj["ok"])
            self.assertIn("90000 bytes", out_obj["error"])

    def test_pr17_ensure_keyring_no_plaintext_preserves_existing_and_unsets_helpers(self) -> None:
        script_text = ENSURE_KEYRING_PATH.read_text(encoding="utf-8")
        # Plaintext hardcoded password must be removed
        self.assertNotIn("agy-vm-keyring", script_text)
        # 15-char comm truncation fix must be preserved
        self.assertIn("gnome-keyring-d", script_text)

        with tempfile.TemporaryDirectory() as td:
            home_dir = Path(td) / "home"
            bin_dir = Path(td) / "bin"
            home_dir.mkdir(parents=True)
            bin_dir.mkdir(parents=True)

            # Create minimal mock binaries for gnome-keyring-daemon, secret-tool, dbus-daemon, dbus-send
            for tool, body in (
                ("gnome-keyring-daemon", "#!/usr/bin/env bash\ncat >/dev/null\nexit 0\n"),
                ("secret-tool", "#!/usr/bin/env bash\nexit 0\n"),
                ("dbus-daemon", "#!/usr/bin/env bash\necho 'unix:path=/tmp/mock-dbus'\n"),
                (
                    "dbus-send",
                    "#!/usr/bin/env bash\n"
                    "case \"$*\" in\n"
                    "  *ListNames*) exit 0 ;;\n"
                    "  *Collections*) echo 'object path \"/org/freedesktop/secrets/collection/login\"' ;;\n"
                    "  *Locked*) echo 'variant boolean false' ;;\n"
                    "esac\n"
                    "exit 0\n",
                ),
            ):
                p = bin_dir / tool
                p.write_text(body, encoding="utf-8")
                p.chmod(0o755)

            env = dict(os.environ)
            env["HOME"] = str(home_dir)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            env.pop("DBUS_SESSION_BUS_ADDRESS", None)

            # First run: missing pass file -> generates random 0600 password & unsets internal functions
            cmd = (
                f'source "{ENSURE_KEYRING_PATH}" && '
                'echo "BUS=$DBUS_SESSION_BUS_ADDRESS" && '
                'declare -F _agy_ensure_keyring _agy_kill_keyring _agy_bus_alive _agy_login_unlocked 2>/dev/null || echo "FUNCS_CLEAN"'
            )
            p1 = subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(p1.returncode, 0, msg=p1.stderr)
            self.assertIn("BUS=unix:path=/tmp/mock-dbus", p1.stdout)
            self.assertIn("FUNCS_CLEAN", p1.stdout)

            pass_file = home_dir / ".config" / "agy-keyring-pass"
            self.assertTrue(pass_file.exists())
            self.assertEqual(pass_file.stat().st_mode & 0o777, 0o600)
            gen_pw = pass_file.read_text(encoding="utf-8")
            self.assertGreaterEqual(len(gen_pw), 24)

            # Second run: existing pass file MUST NOT be overwritten
            p2 = subprocess.run(["bash", "-c", f'source "{ENSURE_KEYRING_PATH}"'], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(p2.returncode, 0, msg=p2.stderr)
            self.assertEqual(pass_file.read_text(encoding="utf-8"), gen_pw)

    def test_pr17_diagnose_safe_exits_zero_without_logs_or_data(self) -> None:
        diag_src = REPO_ROOT / "scripts" / "diagnose_safe.sh"
        with tempfile.TemporaryDirectory() as td:
            fake_repo = Path(td) / "repo"
            scripts_dir = fake_repo / "scripts"
            scripts_dir.mkdir(parents=True)
            diag_copy = scripts_dir / "diagnose_safe.sh"
            diag_copy.write_text(diag_src.read_text(encoding="utf-8"), encoding="utf-8")
            diag_copy.chmod(0o700)

            # Case 1: clean repo with no .env, data/, or logs/
            p1 = subprocess.run(
                ["bash", str(diag_copy)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, msg=p1.stderr)
            self.assertIn("raw_scrape: none", p1.stdout)
            self.assertIn("error_log_files: 0", p1.stdout)

            # Case 2: logs/ exists with latest.log (no METRICS/ERROR) and 1 error_*.log
            logs_dir = fake_repo / "logs"
            logs_dir.mkdir(mode=0o700)
            (logs_dir / "latest.log").write_text("=== 実行開始 ===\n", encoding="utf-8")
            (logs_dir / "error_20261214_070000.log").write_text("ERROR: synthetic\n", encoding="utf-8")
            p2 = subprocess.run(
                ["bash", str(diag_copy)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, msg=p2.stderr)
            self.assertIn("error_log_files: 1", p2.stdout)

    def test_part3_transcript_fallback_scoped_to_conversation_and_safe_seek(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td)
            before_snap = agy_bridge.snapshot_transcripts(brain_dir=brain)
            start_ts = time.time()

            # Write conv-a first, then conv-b with a strictly newer mtime
            dir_a = brain / "conv-a" / ".system_generated" / "logs"
            dir_b = brain / "conv-b" / ".system_generated" / "logs"
            dir_a.mkdir(parents=True)
            dir_b.mkdir(parents=True)
            path_a = dir_a / "transcript.jsonl"
            path_b = dir_b / "transcript.jsonl"
            path_a.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "response": "RESP-A"}) + "\n",
                encoding="utf-8",
            )
            path_b.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "response": "RESP-B"}) + "\n",
                encoding="utf-8",
            )
            st_a = path_a.stat()
            os.utime(path_b, ns=(st_a.st_atime_ns, st_a.st_mtime_ns + 1_000_000_000))

            # Scoped to conv-a: must return conv-a even though conv-b is newer
            txt_a, cid_a = agy_bridge.transcript_fallback(
                start_ts, before_snapshot=before_snap, brain_dir=brain, conversation="conv-a"
            )
            self.assertEqual(txt_a, "RESP-A")
            self.assertEqual(cid_a, "conv-a")

            # Scoped to non-existent conversation: must not leak conv-a or conv-b
            txt_none, cid_none = agy_bridge.transcript_fallback(
                start_ts, before_snapshot=before_snap, brain_dir=brain, conversation="conv-other"
            )
            self.assertIsNone(txt_none)
            self.assertIsNone(cid_none)

            # Truncated transcript (shorter than prev_size, newer mtime): must not seek past EOF
            long_line = json.dumps({"type": "PLANNER_RESPONSE", "response": "LONG " + ("x" * 200)}) + "\n"
            path_a.write_text(long_line, encoding="utf-8")
            snap_before_trunc = agy_bridge.snapshot_transcripts(brain_dir=brain)
            prev_mtime_ns = path_a.stat().st_mtime_ns
            short_line = json.dumps({"type": "PLANNER_RESPONSE", "response": "SHORT"}) + "\n"
            path_a.write_text(short_line, encoding="utf-8")
            os.utime(path_a, ns=(prev_mtime_ns, prev_mtime_ns + 1_000_000_000))

            txt_trunc, cid_trunc = agy_bridge.transcript_fallback(
                start_ts, before_snapshot=snap_before_trunc, brain_dir=brain, conversation="conv-a"
            )
            self.assertEqual(txt_trunc, "SHORT")
            self.assertEqual(cid_trunc, "conv-a")

    def test_part3_classify_error_401_and_safe_keyring_script_path(self) -> None:
        self.assertTrue(
            (agy_bridge.classify_error("HTTP 401 Unauthorized from API", "") or "").startswith("auth:")
        )

        # Script path with spaces/metacharacters must be passed via positional "$1" without shell injection
        with tempfile.TemporaryDirectory() as td:
            tricky_dir = Path(td) / "dir with space"
            tricky_dir.mkdir(parents=True)
            kr_script = tricky_dir / 'ensure$keyring.sh'
            kr_script.write_text(
                '#!/usr/bin/env bash\nexport DBUS_SESSION_BUS_ADDRESS="unix:path=/tmp/safe-arg-bus"\n',
                encoding="utf-8",
            )
            prev_bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
            try:
                ok, err = agy_bridge.ensure_keyring_env(timeout_s=10, script_path=kr_script)
                self.assertTrue(ok, msg=err)
                self.assertIsNone(err)
                self.assertEqual(os.environ.get("DBUS_SESSION_BUS_ADDRESS"), "unix:path=/tmp/safe-arg-bus")
            finally:
                if prev_bus is None:
                    os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
                else:
                    os.environ["DBUS_SESSION_BUS_ADDRESS"] = prev_bus

    def test_audit_fix_agy_bridge_429_false_positive_and_nonzero_no_transcript_hijack(self) -> None:
        # Bare "429" in line numbers must not misclassify as quota error
        self.assertIsNone(agy_bridge.classify_error("SyntaxError at line 429", ""))
        self.assertTrue((agy_bridge.classify_error("HTTP 429 Too Many Requests", "") or "").startswith("quota:"))
        # Path traversal in conversation is safely rejected
        with tempfile.TemporaryDirectory() as td:
            txt, cid = agy_bridge.transcript_fallback(0, brain_dir=Path(td), conversation="../etc")
            self.assertIsNone(txt)
            self.assertIsNone(cid)

        # Invalid --timeout <= 0 is rejected cleanly
        with tempfile.TemporaryDirectory() as td:
            p = subprocess.run(
                [sys.executable, str(AGY_BRIDGE_PATH), "--cwd", td, "--timeout", "0"],
                input="hello",
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(p.returncode, 1)
            self.assertIn("--timeout", json.loads(p.stdout)["error"])

        # Non-zero exit must NOT return ok=True via transcript_fallback even if a transcript was updated
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            brain = td_path / ".gemini" / "antigravity-cli" / "brain"
            log_dir = brain / "conv-err" / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            tr = log_dir / "transcript.jsonl"
            fake_bin = td_path / "bin"
            fake_bin.mkdir()
            fake_agy = fake_bin / "agy"
            fake_agy.write_text(
                f'#!/usr/bin/env bash\n'
                f'echo \'{{"type":"PLANNER_RESPONSE","response":"STALE_OR_PARTIAL"}}\' > "{tr}"\n'
                f'echo "auth failure" >&2\n'
                f'exit 1\n',
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            orig_home = os.environ.get("HOME")
            orig_path = os.environ.get("PATH", "")
            try:
                os.environ["HOME"] = str(td_path)
                os.environ["PATH"] = f"{fake_bin}:{orig_path}"
                with mock.patch.object(agy_bridge, "ensure_keyring_env", return_value=(True, None)):
                    res = agy_bridge.run_agy(
                        str(fake_agy),
                        "hello",
                        td_path,
                        "plan",
                        None,
                        "conv-err",
                        10,
                    )
                self.assertFalse(res.get("ok"), msg=res)
                self.assertEqual(res.get("exit_code"), 1)
                self.assertEqual(res.get("source"), "none")
            finally:
                if orig_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = orig_home
                os.environ["PATH"] = orig_path

    def test_audit_fix_proxy_connect_validation_and_diagnose_safe_cache_counts(self) -> None:
        # Non-integer port and unsupported proxy scheme exit cleanly without traceback
        p_bad_port = subprocess.run(
            [sys.executable, str(PROXY_CONNECT_PATH), "github.com", "notaport"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertNotEqual(p_bad_port.returncode, 0)
        self.assertNotIn("Traceback", p_bad_port.stderr)

        env = dict(os.environ)
        env["HTTPS_PROXY"] = "socks5://127.0.0.1:1080"
        env.pop("https_proxy", None)
        p_bad_scheme = subprocess.run(
            [sys.executable, str(PROXY_CONNECT_PATH), "github.com", "22"],
            env=env, capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertNotEqual(p_bad_scheme.returncode, 0)
        self.assertIn("HTTPS_PROXY invalid", p_bad_scheme.stderr)

        # diagnose_safe.sh reports parsed_cache & ocr_cache integer counts without leaking PII
        diag_src = REPO_ROOT / "scripts" / "diagnose_safe.sh"
        with tempfile.TemporaryDirectory() as td:
            fake_repo = Path(td) / "repo"
            (fake_repo / "scripts").mkdir(parents=True)
            (fake_repo / "data").mkdir(mode=0o700)
            diag_copy = fake_repo / "scripts" / "diagnose_safe.sh"
            diag_copy.write_text(diag_src.read_text(encoding="utf-8"), encoding="utf-8")
            diag_copy.chmod(0o700)
            (fake_repo / "data" / "parsed_items_cache.json").write_text(
                json.dumps({"schemaVersion": 1, "entries": {"h1": {"text": "SECRET_PII"}}, "failures": {"f1": {"count": 1}}}),
                encoding="utf-8",
            )
            (fake_repo / "data" / "ocr_cache.json").write_text(
                json.dumps({"img1": {"text": "SECRET_OCR"}}),
                encoding="utf-8",
            )
            res = subprocess.run(["bash", str(diag_copy)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("parsed_cache: entries=1 failures=1", res.stdout)
            self.assertIn("ocr_cache: entries=1", res.stdout)
            self.assertNotIn("SECRET_PII", res.stdout)
            self.assertNotIn("SECRET_OCR", res.stdout)

        # fix_perms.sh tightens files inside data/ and logs/ to 0600
        fix_src = REPO_ROOT / "scripts" / "fix_perms.sh"
        with tempfile.TemporaryDirectory() as td:
            fake_repo = Path(td) / "repo"
            (fake_repo / "scripts").mkdir(parents=True)
            (fake_repo / "data").mkdir(mode=0o755)
            (fake_repo / "logs").mkdir(mode=0o755)
            (fake_repo / "run_daily.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            fix_copy = fake_repo / "scripts" / "fix_perms.sh"
            fix_copy.write_text(fix_src.read_text(encoding="utf-8"), encoding="utf-8")
            fix_copy.chmod(0o700)
            data_f = fake_repo / "data" / "loilo_state.json"
            log_f = fake_repo / "logs" / "latest.log"
            data_f.write_text("{}", encoding="utf-8")
            log_f.write_text("log\n", encoding="utf-8")
            data_f.chmod(0o644)
            log_f.chmod(0o644)
            res_fix = subprocess.run(["bash", str(fix_copy)], capture_output=True, text=True, check=False)
            self.assertEqual(res_fix.returncode, 0, msg=res_fix.stderr)
            self.assertEqual(data_f.stat().st_mode & 0o777, 0o600)
            self.assertEqual(log_f.stat().st_mode & 0o777, 0o600)

    def test_review_fix_agy_bridge_plain_text_keywords_raw_json_nonstring_response_and_dot_conv(self) -> None:
        # 1. conversation="." and null byte must be rejected by transcript_fallback
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td)
            esc_dir = brain / ".system_generated" / "logs"
            esc_dir.mkdir(parents=True)
            (esc_dir / "transcript.jsonl").write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "response": "ESCAPED"}) + "\n", encoding="utf-8"
            )
            self.assertEqual(agy_bridge.transcript_fallback(0, brain_dir=brain, conversation="."), (None, None))
            self.assertEqual(agy_bridge.transcript_fallback(0, brain_dir=brain, conversation="conv\x00x"), (None, None))

        # 2. parse_json_output ignores plain-mode raw JSON answers without status/response
        self.assertIsNone(agy_bridge.parse_json_output('{"results":[{"ref_id":1,"assignments":[]}]}'))
        self.assertIsNotNone(agy_bridge.parse_json_output('{"status":"SUCCESS","response":"ok"}'))

        # 3. run_agy: rc=0 plain-text mentioning error keywords succeeds without retry;
        #    plain-mode raw JSON succeeds; non-string JSON response (list) does not crash.
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_home = os.environ.get("HOME")
            try:
                os.environ["HOME"] = str(td_path)
                cases = [
                    (
                        "plain_keywords",
                        '#!/usr/bin/env bash\necho "Review: handle invalid_grant, HTTP 429, quota, and unknown flag safely."\nexit 0\n',
                        "Review: handle invalid_grant, HTTP 429, quota, and unknown flag safely.",
                    ),
                    (
                        "raw_json",
                        '#!/usr/bin/env bash\necho \'{"results":[{"ref_id":1}]}\'\nexit 0\n',
                        '{"results":[{"ref_id":1}]}',
                    ),
                    (
                        "list_response",
                        '#!/usr/bin/env bash\necho \'{"status":"SUCCESS","response":["part1","part2"]}\'\nexit 0\n',
                        "part1\npart2",
                    ),
                ]
                with mock.patch.object(agy_bridge, "ensure_keyring_env", return_value=(True, None)):
                    for name, body, expected in cases:
                        fake = td_path / f"agy_{name}"
                        fake.write_text(body, encoding="utf-8")
                        fake.chmod(0o755)
                        res = agy_bridge.run_agy(str(fake), "hello", td_path, "plan", None, None, 10)
                        self.assertTrue(res["ok"], msg=(name, res))
                        self.assertEqual(res["response"], expected, msg=(name, res))
            finally:
                if orig_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = orig_home

    def test_review_fix_proxy_connect_https_tls_256kb_eof_over_socketpair(self) -> None:
        import shutil
        import ssl

        if not shutil.which("openssl"):
            self.skipTest("openssl binary not available")

        proxy_mod = _load_module("vm_ops_proxy_connect_tls", PROXY_CONNECT_PATH)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cert_path = td_path / "cert.pem"
            key_path = td_path / "key.pem"
            gen = subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", str(key_path), "-out", str(cert_path),
                    "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1",
                ],
                capture_output=True, text=True, check=False,
            )
            if gen.returncode != 0:
                self.skipTest(f"openssl cert generation failed: {gen.stderr}")

            payload = b"0123456789abcdef" * 16384  # 262,144 bytes (256KB)
            trailing = b"TRAILER_AFTER_CLIENT_EOF"
            s_srv_raw, s_cli_raw = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            srv_err = []
            captured_hdrs = []

            def _serve_tls():
                try:
                    with srv_ctx.wrap_socket(s_srv_raw, server_side=True) as conn:
                        conn.settimeout(10)
                        buf = b""
                        while b"\r\n\r\n" not in buf:
                            ch = conn.recv(4096)
                            if not ch:
                                return
                            buf += ch
                        hdr, rest = buf.split(b"\r\n\r\n", 1)
                        captured_hdrs.append(hdr.decode("latin1", errors="replace"))
                        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        if rest:
                            conn.sendall(rest)
                        while True:
                            data = conn.recv(65536)
                            if not data:
                                break
                            conn.sendall(data)
                        # Send trailing server data AFTER client half-close EOF
                        conn.sendall(trailing)
                        try:
                            socket.socket.shutdown(conn, socket.SHUT_WR)
                        except OSError:
                            pass
                except Exception as exc:
                    srv_err.append(repr(exc))

            t = threading.Thread(target=_serve_tls, daemon=True)
            t.start()

            # Feed payload on pipe stdin, read relayed stdout from pipe, exercising proxy-connect.py main()
            in_r, in_w = os.pipe()
            out_r, out_w = os.pipe()
            received = bytearray()

            def _writer():
                try:
                    view = memoryview(payload)
                    while view:
                        n = os.write(in_w, view[:65536])
                        view = view[n:]
                finally:
                    os.close(in_w)

            def _reader():
                try:
                    while True:
                        chunk = os.read(out_r, 65536)
                        if not chunk:
                            break
                        received.extend(chunk)
                finally:
                    os.close(out_r)

            tw = threading.Thread(target=_writer, daemon=True)
            tr = threading.Thread(target=_reader, daemon=True)
            tw.start()
            tr.start()

            old_argv = sys.argv
            old_stdin = sys.stdin
            old_stdout = sys.stdout
            old_env = dict(os.environ)
            try:
                sys.argv = ["proxy-connect.py", "github.com", "22"]
                os.environ["HTTPS_PROXY"] = "https://user%40a:p%40ss@127.0.0.1:8443"
                os.environ.pop("https_proxy", None)
                os.environ["NODE_EXTRA_CA_CERTS"] = str(cert_path)
                sys.stdin = os.fdopen(in_r, "r", buffering=1)
                sys.stdout = os.fdopen(out_w, "w", buffering=1)
                proxy_mod.main(connect_fn=lambda addr, timeout=None: s_cli_raw)
            finally:
                try:
                    sys.stdout.close()
                except Exception:
                    pass
                try:
                    sys.stdin.close()
                except Exception:
                    pass
                sys.argv = old_argv
                sys.stdin = old_stdin
                sys.stdout = old_stdout
                os.environ.clear()
                os.environ.update(old_env)

            tw.join(timeout=10)
            tr.join(timeout=10)
            t.join(timeout=10)
            self.assertEqual(srv_err, [])
            self.assertEqual(bytes(received), payload + trailing)
            self.assertEqual(len(captured_hdrs), 1)
            expected_auth = base64.b64encode(b"user@a:p@ss").decode("ascii")
            self.assertIn(f"Proxy-Authorization: Basic {expected_auth}", captured_hdrs[0])

    def test_audit_20261220_ensure_keyring_dbus_fail_fast_and_locked_recovery_and_gkd_err(self) -> None:
        # 1. dbus-daemon failure returns rc=1 immediately without 20s sleep loop and reports stderr tail
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            home_dir = td_path / "home"
            bin_dir = td_path / "bin"
            home_dir.mkdir(parents=True)
            bin_dir.mkdir(parents=True)
            sleep_log = td_path / "sleep.log"
            for tool, body in (
                ("gnome-keyring-daemon", "#!/usr/bin/env bash\nexit 0\n"),
                ("secret-tool", "#!/usr/bin/env bash\nexit 0\n"),
                ("dbus-daemon", "#!/usr/bin/env bash\necho 'mock-dbus-boom' >&2\nexit 1\n"),
                ("dbus-send", "#!/usr/bin/env bash\nexit 1\n"),
                ("sleep", f"#!/usr/bin/env bash\necho \"$1\" >> \"{sleep_log}\"\nexit 0\n"),
            ):
                p = bin_dir / tool
                p.write_text(body, encoding="utf-8")
                p.chmod(0o755)

            env = dict(os.environ)
            env["HOME"] = str(home_dir)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            env.pop("DBUS_SESSION_BUS_ADDRESS", None)

            res = subprocess.run(
                ["bash", "-c", f'source "{ENSURE_KEYRING_PATH}"'],
                env=env, capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("dbus-daemon failed", res.stderr)
            self.assertIn("mock-dbus-boom", res.stderr)
            self.assertFalse(sleep_log.exists(), msg="should fail fast without sleep loop")

        # 2. Locked=true -> unlock succeeds via gnome-keyring-daemon --unlock -> returns 0
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            home_dir = td_path / "home"
            bin_dir = td_path / "bin"
            home_dir.mkdir(parents=True)
            bin_dir.mkdir(parents=True)
            unlocked_flag = td_path / "unlocked.flag"
            for tool, body in (
                (
                    "gnome-keyring-daemon",
                    f"#!/usr/bin/env bash\ncat >/dev/null\ntouch \"{unlocked_flag}\"\nexit 0\n",
                ),
                ("secret-tool", "#!/usr/bin/env bash\nexit 0\n"),
                ("dbus-daemon", "#!/usr/bin/env bash\necho 'unix:path=/tmp/mock-dbus-2'\n"),
                (
                    "dbus-send",
                    f"#!/usr/bin/env bash\n"
                    f"case \"$*\" in\n"
                    f"  *ListNames*) exit 0 ;;\n"
                    f"  *Collections*) echo 'object path \"/org/freedesktop/secrets/collection/login\"' ;;\n"
                    f"  *Locked*)\n"
                    f"    if [ -f \"{unlocked_flag}\" ]; then echo 'variant boolean false'; else echo 'variant boolean true'; fi ;;\n"
                    f"esac\n"
                    f"exit 0\n",
                ),
                ("pgrep", "#!/usr/bin/env bash\nexit 1\n"),
            ):
                p = bin_dir / tool
                p.write_text(body, encoding="utf-8")
                p.chmod(0o755)

            env = dict(os.environ)
            env["HOME"] = str(home_dir)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            env.pop("DBUS_SESSION_BUS_ADDRESS", None)

            res = subprocess.run(
                ["bash", "-c", f'source "{ENSURE_KEYRING_PATH}"'],
                env=env, capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertTrue(unlocked_flag.exists())

        # 3. gnome-keyring-daemon --unlock fails -> stderr detail is surfaced and returns 1
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            home_dir = td_path / "home"
            bin_dir = td_path / "bin"
            home_dir.mkdir(parents=True)
            bin_dir.mkdir(parents=True)
            for tool, body in (
                (
                    "gnome-keyring-daemon",
                    "#!/usr/bin/env bash\ncat >/dev/null\necho 'mock-gkd-unlock-denied' >&2\nexit 1\n",
                ),
                ("secret-tool", "#!/usr/bin/env bash\nexit 0\n"),
                ("dbus-daemon", "#!/usr/bin/env bash\necho 'unix:path=/tmp/mock-dbus-3'\n"),
                (
                    "dbus-send",
                    "#!/usr/bin/env bash\n"
                    "case \"$*\" in\n"
                    "  *ListNames*) exit 0 ;;\n"
                    "  *Collections*) echo 'object path \"/org/freedesktop/secrets/collection/login\"' ;;\n"
                    "  *Locked*) echo 'variant boolean true' ;;\n"
                    "esac\n"
                    "exit 0\n",
                ),
                ("sleep", "#!/usr/bin/env bash\nexit 0\n"),
                ("pgrep", "#!/usr/bin/env bash\nexit 1\n"),
            ):
                p = bin_dir / tool
                p.write_text(body, encoding="utf-8")
                p.chmod(0o755)

            env = dict(os.environ)
            env["HOME"] = str(home_dir)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            env.pop("DBUS_SESSION_BUS_ADDRESS", None)

            res = subprocess.run(
                ["bash", "-c", f'source "{ENSURE_KEYRING_PATH}"'],
                env=env, capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("gnome-keyring-daemon --unlock failed", res.stderr)
            self.assertIn("mock-gkd-unlock-denied", res.stderr)

    def test_audit_20261220_agy_bridge_keyring_timeout_kills_pgroup_and_missing_explicit_script(self) -> None:
        # 1. Explicit nonexistent AGY_KEYRING_SCRIPT must fail instead of returning (True, None)
        orig_env = os.environ.get("AGY_KEYRING_SCRIPT")
        try:
            os.environ["AGY_KEYRING_SCRIPT"] = "/tmp/nonexistent_ensure_keyring_audit_test.sh"
            ok, err = agy_bridge.ensure_keyring_env(timeout_s=5)
            self.assertFalse(ok)
            self.assertIn("not found", err or "")
        finally:
            if orig_env is None:
                os.environ.pop("AGY_KEYRING_SCRIPT", None)
            else:
                os.environ["AGY_KEYRING_SCRIPT"] = orig_env

        # 2. Timeout must kill the whole process group (no orphan child left alive)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pid_file = td_path / "child.pid"
            hang_script = td_path / "hang_keyring.sh"
            hang_script.write_text(
                f'sleep 30 &\necho $! > "{pid_file}"\nwait\n',
                encoding="utf-8",
            )
            ok, err = agy_bridge.ensure_keyring_env(timeout_s=1, script_path=hang_script)
            self.assertFalse(ok)
            self.assertIn("timed out", err or "")
            time.sleep(0.2)
            self.assertTrue(pid_file.exists())
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            alive = True
            try:
                os.kill(child_pid, 0)
            except OSError:
                alive = False
            if alive:
                os.kill(child_pid, 9)
            self.assertFalse(alive, msg=f"orphan child pid {child_pid} survived timeout")

    def test_audit_20261220_stage2_transient_retry_ok_ai_failed_status_and_execute_plan_fail(self) -> None:
        stage2_script = REPO_ROOT / "scripts" / "run_stage2_optimized.sh"
        with tempfile.TemporaryDirectory() as td:
            fake_repo = Path(td) / "repo"
            data_dir = fake_repo / "data"
            data_dir.mkdir(parents=True)
            (fake_repo / "prompt.md").write_text("dummy prompt\n", encoding="utf-8")
            (fake_repo / "config.json").write_text("{}\n", encoding="utf-8")
            (data_dir / "raw_scrape.json").write_text("{}\n", encoding="utf-8")
            shutil.copy2(REPO_ROOT / "stage2_runner.py", fake_repo / "stage2_runner.py")
            shutil.copy2(REPO_ROOT / "sync_common.py", fake_repo / "sync_common.py")

            fail_kr = fake_repo / "fail_keyring.sh"
            fail_kr.write_text(
                "echo 'ensure-keyring: mock failure' >&2\nreturn 1 2>/dev/null || exit 1\n",
                encoding="utf-8",
            )
            hang_kr = fake_repo / "hang_keyring.sh"
            hang_kr.write_text("sleep 30\n", encoding="utf-8")

            (fake_repo / "pre_processor.py").write_text(
                "import pathlib\n"
                "def evaluate_state(raw_path, last_state_path, config, force=False, now_str=''):\n"
                "    return {'state': 'needs_prepare'}\n"
                "def run_prepare(raw_path, cache_path, config, timetable_path=None, prompt_path=None,\n"
                "                out_input=None, out_meta=None, out_collected=None, now_str=''):\n"
                "    pathlib.Path(out_input).write_text('{\"items\":[1]}', encoding='utf-8')\n"
                "    pathlib.Path(out_meta).write_text('{}', encoding='utf-8')\n"
                "    pathlib.Path(out_collected).write_text('{}', encoding='utf-8')\n"
                "    return {'needs_ai': True, 'ai_input_chars': 12, 'batch_truncated': False}\n"
                "def run_merge(meta_path, ai_output_path, ai_failed, cache_path, config,\n"
                "              out_collected, ai_input_chars=0, now_str=''):\n"
                "    return {'ai_partial_failure': False}\n",
                encoding="utf-8",
            )
            (fake_repo / "sync_planner.py").write_text(
                "import sys, pathlib\n"
                "def compute_sync_window(config, now_jst=None):\n"
                "    return {'existing_events_argv': [sys.executable, '-c', 'print(\"[]\")']}\n"
                "def _extract_existing_events(raw):\n"
                "    return raw if isinstance(raw, list) else []\n"
                "def compute_sync_plan(collected, existing_events, config):\n"
                "    mode_f = pathlib.Path('data/test_mode.txt')\n"
                "    mode = mode_f.read_text(encoding='utf-8').strip() if mode_f.exists() else 'ok'\n"
                "    return {'mode': mode, 'actions': [], 'counts': {'create': 0, 'update': 0, 'replace': 0, 'skip': 0}}\n"
                "def execute_sync_plan(plan):\n"
                "    mode = plan.get('mode', 'ok')\n"
                "    if 'transient_ok' in mode:\n"
                "        print('gcalendar update failed (attempt 1, retrying...)', file=sys.stderr)\n"
                "        return {'ok': True, 'failed_actions': 0, 'aborted_auth': False}\n"
                "    if 'exec_fail' in mode:\n"
                "        print('gcalendar create error', file=sys.stderr)\n"
                "        return {'ok': False, 'failed_actions': 1, 'aborted_auth': False}\n"
                "    return {'ok': True, 'failed_actions': 0, 'aborted_auth': False}\n"
                "def record_synced_state(data_dir, config, now_jst=None):\n"
                "    (pathlib.Path(data_dir) / 'record_synced_called.txt').write_text('yes', encoding='utf-8')\n"
                "    return {}\n"
                "def format_3lines_summary(data_dir, ai_failed_reason=''):\n"
                "    return 'line1\\nline2\\nline3'\n",
                encoding="utf-8",
            )

            # Case 1: keyring fails (AI_FAILED=1) + --execute-plan recovers from transient error (rc=0)
            # -> stage2 succeeds (rc=0), writes last_stage2_status.txt with sync_ok=1 & ai_failed=1,
            #    does NOT call --record-synced.
            (data_dir / "test_mode.txt").write_text("transient_ok", encoding="utf-8")
            env1 = dict(os.environ)
            env1["REPO_DIR"] = str(fake_repo)
            env1["AGY_KEYRING_SCRIPT"] = str(fail_kr)
            p1 = subprocess.run(
                ["bash", str(stage2_script)],
                env=env1, capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(p1.returncode, 0, msg=p1.stderr)
            self.assertFalse((data_dir / "record_synced_called.txt").exists())
            status_file = data_dir / "last_stage2_status.txt"
            self.assertTrue(status_file.exists())
            self.assertEqual(status_file.stat().st_mode & 0o777, 0o600)
            st1 = status_file.read_text(encoding="utf-8")
            self.assertIn("sync_ok=1", st1)
            self.assertIn("ai_failed=1", st1)
            self.assertIn("ai_failed_reason=keyring_failed_rc_1", st1)
            self.assertIn("substage=done", st1)

            # Case 2: keyring timeout via AGY_KEYRING_TIMEOUT_SEC=1 records keyring_timeout
            env2 = dict(os.environ)
            env2["REPO_DIR"] = str(fake_repo)
            env2["AGY_KEYRING_SCRIPT"] = str(hang_kr)
            env2["AGY_KEYRING_TIMEOUT_SEC"] = "1"
            p2 = subprocess.run(
                ["bash", str(stage2_script)],
                env=env2, capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(p2.returncode, 0, msg=p2.stderr)
            self.assertIn("timed out after 1s", p2.stderr)
            st2 = status_file.read_text(encoding="utf-8")
            self.assertIn("ai_failed_reason=keyring_timeout", st2)

            # Case 3: --execute-plan fails (rc=1) -> stage2 exits non-zero,
            #         --record-synced is NOT called, status records substage=sync_execute & sync_ok=0
            (data_dir / "test_mode.txt").write_text("exec_fail", encoding="utf-8")
            p3 = subprocess.run(
                ["bash", str(stage2_script)],
                env=env1, capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertNotEqual(p3.returncode, 0)
            self.assertFalse((data_dir / "record_synced_called.txt").exists())
            st3 = status_file.read_text(encoding="utf-8")
            self.assertIn("substage=sync_execute", st3)
            self.assertIn("sync_ok=0", st3)


if __name__ == "__main__":
    unittest.main()
