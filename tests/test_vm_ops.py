#!/usr/bin/env python3
"""Regression tests for vm-ops/ (proxy-connect.py, agy_bridge.py, ensure-keyring.sh)."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
