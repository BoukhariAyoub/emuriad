"""Tests for the guard rules that need more than tests/run.sh's one-liners.

Run: python3 tests/test_guard.py   (no pytest needed; tests/run.sh runs it too)

The hook gates EVERY shell command on the machine, and a parse error in it blocks
all shell access for every session. So these run it exactly as Claude Code does
(a JSON payload on stdin) under /bin/bash 3.2, the oldest bash it must survive,
against a scratch lock store and a scratch AVD home.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

GUARD = Path(__file__).resolve().parents[1] / "hooks" / "claude-code" / "emuriad-guard.sh"
SESSION = "test-session"
ME = f"claude-code:{SESSION}"
MINE, THEIRS = "emulator-5599", "emulator-5601"
EMULATOR = "~/Library/Android/sdk/emulator/emulator"
POOL = "agent_pool"
# What `emuriad check-in --pool` prints, on this session's port.
POOL_BOOT = (f"{EMULATOR} @{POOL} -port 5599 -no-boot-anim -read-only -snapshot golden "
             "-force-snapshot-load -no-snapshot-save -no-window")
# What `emuriad pool bake` runs: a writable cold boot that loads no snapshot.
BAKE_BOOT = f"{EMULATOR} @{POOL} -port 5599 -no-snapshot-load -no-snapshot-save -no-boot-anim -no-window"


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.locks = self.tmp / "locks"
        for serial, owner in ((MINE, ME), (THEIRS, "claude-code:someone-else")):
            path = self.locks / serial
            path.mkdir(parents=True)
            (path / "meta").write_text(f"SERIAL={serial}\nOWNER_ID={owner}\nOWNER_BRANCH=feature/theirs\n")
            (path / "last_used").touch()
        self.avd_home = self.tmp / "avd"
        (self.avd_home / f"{POOL}.avd").mkdir(parents=True)
        (self.avd_home / f"{POOL}.avd" / "emuriad-pool").touch()   # left by `emuriad pool bake`
        (self.avd_home / f"{POOL}_old.avd").mkdir(parents=True)    # an ordinary AVD

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def decide(self, command: str, **env: str) -> str:
        payload = json.dumps({"session_id": SESSION, "tool_input": {"command": command}})
        base = {k: v for k, v in os.environ.items() if not k.startswith(("EMURIAD_", "EMULOCK_", "EMULATOR_POOL"))}
        out = subprocess.run(
            ["/bin/bash", str(GUARD)], input=payload, capture_output=True, text=True,
            env={**base, "EMULATOR_LOCK_DIR": str(self.locks), "ANDROID_AVD_HOME": str(self.avd_home),
                 "CLAUDE_CODE_SESSION_ID": SESSION, **env},
        )
        self.assertEqual(0, out.returncode, out.stderr)
        if not out.stdout.strip():
            return "allow"
        decision = json.loads(out.stdout)["hookSpecificOutput"]
        self.last_reason = decision["permissionDecisionReason"]
        return decision["permissionDecision"]

    # --- pool boots are headless only -------------------------------------------------

    def test_the_printed_pool_boot_is_allowed(self):
        self.assertEqual("allow", self.decide(POOL_BOOT))

    def test_a_pool_boot_with_a_window_is_denied(self):
        self.assertEqual("deny", self.decide(POOL_BOOT.replace(" -no-window", "")))
        self.assertIn("snapshot is headless", self.last_reason)
        self.assertIn("check-in --pool --window", self.last_reason)

    def test_a_pool_boot_with_a_gpu_flag_is_denied(self):
        for gpu in ("-gpu host", "-gpu swiftshader_indirect", "--gpu host", "-gpu=host"):
            with self.subTest(gpu=gpu):
                self.assertEqual("deny", self.decide(f"{POOL_BOOT} {gpu}"))

    def test_every_windowed_pool_boot_that_loads_a_snapshot_is_denied(self):
        cases = [
            POOL_BOOT.replace(f"@{POOL}", f"-avd {POOL}").replace(" -no-window", ""),
            f"emulator @{POOL} -port 5599 -read-only",
            f"{EMULATOR} @{POOL} -port 5599 -snapshot golden",  # writable, still loads golden
        ]
        for command in cases:
            with self.subTest(command=command):
                self.assertEqual("deny", self.decide(command))

    def test_the_bake_boot_stays_allowed(self):
        self.assertEqual("allow", self.decide(BAKE_BOOT))

    def test_a_boot_chained_after_a_claim_is_still_checked(self):
        command = f"emuriad check-in --pool && {POOL_BOOT.replace(' -no-window', '')}"
        self.assertEqual("deny", self.decide(command))

    def test_flags_count_only_in_the_pool_boots_own_segment(self):
        windowed = POOL_BOOT.replace(" -no-window", "")
        self.assertEqual("deny", self.decide(f"{windowed}; echo -no-window"))
        self.assertEqual("deny", self.decide(f"{windowed}  # dropped -no-window so someone can watch"))
        self.assertEqual("deny", self.decide(f"{windowed} > /tmp/emu.log 2>&1"))
        self.assertEqual("allow", self.decide(f"{POOL_BOOT} > /tmp/emu.log 2>&1"))
        self.assertEqual("allow", self.decide(f"({POOL_BOOT})"))

    def test_a_boot_split_over_continuation_lines_is_read_whole(self):
        head, tail = POOL_BOOT.split(" -read-only ")
        self.assertEqual("allow", self.decide(f"{head} \\\n  -read-only {tail}"))
        self.assertEqual("deny", self.decide(f"{head} \\\n  -read-only {tail.replace(' -no-window', '')}"))

    def test_other_avds_and_prose_are_not_pool_boots(self):
        cases = [
            f"{EMULATOR} @medium_phone -port 5599 -no-snapshot-load -no-boot-anim",
            f"{EMULATOR} @{POOL}_old -port 5599 -read-only",
            f"git commit -m 'never boot emulator @{POOL} -read-only without -no-window'",
        ]
        for command in cases:
            with self.subTest(command=command):
                self.assertEqual("allow", self.decide(command))

    def test_the_window_snapshot_needs_a_window_and_no_gpu_flag(self):
        window_boot = POOL_BOOT.replace("-snapshot golden", "-snapshot golden-window").replace(" -no-window", "")
        self.assertEqual("allow", self.decide(window_boot))
        self.assertEqual("deny", self.decide(window_boot + " -no-window"))
        self.assertIn("WITH a window", self.last_reason)
        self.assertEqual("deny", self.decide(window_boot + " -gpu host"))
        self.assertEqual("deny", self.decide(window_boot.replace("-snapshot golden-window", "-snapshot=golden-window")
                                             + " -no-window"))
        # ...and a windowed boot of the headless snapshot is still refused.
        self.assertEqual("deny", self.decide(POOL_BOOT.replace(" -no-window", "")))

    def test_a_pool_avd_is_recognised_by_its_golden_record_or_the_environment(self):
        legacy = self.avd_home / "legacy_pool.avd"
        legacy.mkdir()
        (legacy / "golden.json").write_text("{}")
        self.assertEqual("deny", self.decide(f"emulator @legacy_pool -port 5599 -read-only"))
        self.assertEqual("deny", self.decide(f"emulator @named_pool -port 5599 -read-only",
                                             EMURIAD_POOL_AVD="named_pool"))

    # --- Gradle device tasks ------------------------------------------------------------

    def test_gradle_device_tasks_need_an_owned_serial(self):
        cases = {
            "./gradlew :app:installDebug": "deny",
            "./gradlew uninstallAll": "deny",
            "./gradlew connectedDebugAndroidTest": "deny",
            f"ANDROID_SERIAL={MINE} ./gradlew :app:installDebug": "allow",
            f"ANDROID_SERIAL={THEIRS} ./gradlew :app:installDebug": "deny",
            f"ANDROID_SERIAL={MINE},{THEIRS} ./gradlew :app:installDebug": "deny",
            "ANDROID_SERIAL=$SERIAL ./gradlew :app:installDebug": "deny",
            "./gradlew :app:assembleDebug": "allow",
            "./gradlew testDebugUnitTest": "allow",
            "./gradlew tasks | grep installDebug": "allow",
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(expected, self.decide(command))

    # --- Google's Android CLI ------------------------------------------------------------

    def test_android_cli_device_commands_need_an_owned_serial(self):
        cli = "~/Library/Android/sdk/cmdline-tools/latest/bin/android"
        cases = {
            f"android input --device={MINE} tap text=Go": "allow",
            f"android input --device {MINE} text \"a b\" id=phone_input": "allow",
            f"android --verbose layout --device={MINE} --pretty": "allow",
            f"{cli} screen capture --device={MINE} -o s.png": "allow",
            f"android install --device={MINE} --apks=app.apk": "allow",
            f"android run --device=\"{MINE}\" --apks=app.apk": "allow",
            f"android profiler heapdump capture --device={MINE}": "allow",
            "android input --device=R5CT1234ABC tap text=Go": "allow",   # physical serial, as adb -s
            f"android input --device={THEIRS} tap text=Go": "deny",
            "android input --device=emulator-5700 tap text=Go": "deny",  # claimed by nobody
            f"android layout --device={THEIRS}": "deny",
            f"android install --device={THEIRS} --apks=app.apk": "deny",
            f"android device hub --device={THEIRS}": "deny",
            "android input tap text=Go": "deny",
            "android layout": "deny",
            "android install --apks=app.apk": "deny",
            "android run :app": "deny",
            "android screen capture -o s.png": "deny",
            "android device hub": "deny",
            "android profiler systemtrace record": "deny",
            "android layout --device=$SERIAL": "deny",
            f"android layout --device={POOL}": "deny",                    # an AVD name, not a serial
            f"adb -s {MINE} shell ls && android layout": "deny",
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(expected, self.decide(command))

    def test_android_cli_emulator_lifecycle_is_refused(self):
        for command in ("android emulator start Pixel_9", f"android emulator stop {THEIRS}",
                        f"android emulator stop {MINE}", "android emulator stop", "android emulator remove Pixel_9"):
            with self.subTest(command=command):
                self.assertEqual("deny", self.decide(command))
                self.assertIn("emuriad check", self.last_reason)

    def test_android_cli_commands_without_a_device_are_allowed(self):
        for command in ("android --version", "android update", "android skills update --all",
                        "android sdk list --all", "android docs search \"compose\"", "android emulator list",
                        "android screen resolve --screenshot s.png --string \"#3\"", "android build :app",
                        "android preview render --fqn a.B", "android analyze app.apk", "android describe",
                        "cd ~/Dev/Jamble/Jamble-Android && git status", "grep -rn android install.log",
                        "git commit -m \"Use android input instead of adb\"", "ls ~/Library/Android/sdk"):
            with self.subTest(command=command):
                self.assertEqual("allow", self.decide(command))

    def test_android_cli_activity_is_recorded(self):
        self.decide(f"android input --device={MINE} tap text=Go")
        self.assertEqual("Driving UI", (self.locks / MINE / "last_used").read_text().strip())
        self.decide(f"android install --device={MINE} --apks=build/outputs/app-debug.apk")
        self.assertEqual("Installing\toutputs/app-debug.apk", (self.locks / MINE / "last_used").read_text().strip())

    # --- emuriad itself -----------------------------------------------------------------

    def test_only_a_command_that_is_one_emuriad_call_skips_the_checks(self):
        self.assertEqual("allow", self.decide("emuriad status"))
        self.assertEqual("allow", self.decide("/opt/homebrew/bin/emuriad check-out emulator-5599"))
        self.assertEqual("allow", self.decide("EMULATOR_LOCK_OWNER=x emuriad check-in --pool"))
        # Merely mentioning the word used to let anything through.
        self.assertEqual("deny", self.decide(f"cd ~/src/emuriad && adb -s {THEIRS} shell ls"))
        self.assertEqual("deny", self.decide(f"emuriad status; adb -s {THEIRS} shell ls"))

    # --- rules that must keep holding ------------------------------------------------

    def test_existing_device_rules_still_hold(self):
        cases = {
            "adb kill-server": "deny",
            f"adb -s {MINE} shell ls": "allow",
            f"adb -s {THEIRS} shell ls": "deny",
            "adb shell pm list packages": "deny",
            "git status": "allow",
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(expected, self.decide(command))


CONVERSATION = "0b6f6a1e-7c1d-4f0e-9a51-3c2d1e0f9a77"
CURSOR_ME = f"cursor:{CONVERSATION}"
CURSOR_MINE = "emulator-5603"


class CursorGuardTest(unittest.TestCase):
    """The same guard as Cursor's preToolUse hook: flat replies, identity from conversation_id."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.locks = self.tmp / "locks"
        for serial, owner in ((CURSOR_MINE, CURSOR_ME), (THEIRS, "cursor:another-chat"), (MINE, ME)):
            path = self.locks / serial
            path.mkdir(parents=True)
            (path / "meta").write_text(f"SERIAL={serial}\nOWNER_ID={owner}\nOWNER_BRANCH=feature/x\n")
            (path / "last_used").touch()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def reply(self, command: str) -> dict:
        # Cursor's preToolUse payload: no session_id, no CLAUDE_CODE_SESSION_ID in the env.
        payload = json.dumps({
            "conversation_id": CONVERSATION, "generation_id": "g1", "cursor_version": "2.3.0",
            "hook_event_name": "preToolUse", "tool_name": "Shell",
            "tool_input": {"command": command, "working_directory": "/w"},
        })
        base = {k: v for k, v in os.environ.items()
                if not k.startswith(("EMURIAD_", "EMULOCK_", "EMULATOR_", "CLAUDE_CODE_"))}
        out = subprocess.run(["/bin/bash", str(GUARD)], input=payload, capture_output=True, text=True,
                             env={**base, "EMULATOR_LOCK_DIR": str(self.locks)})
        self.assertEqual(0, out.returncode, out.stderr)
        # Cursor blocks a command whose hook reply is not JSON, so there is always one.
        return json.loads(out.stdout)

    def decide(self, command: str) -> str:
        return self.reply(command)["permission"]

    def test_every_reply_is_cursor_json(self):
        for command in ("git status", "", f"adb -s {THEIRS} shell ls"):
            with self.subTest(command=command):
                self.assertIn(self.decide(command), ("allow", "deny"))

    def test_identity_is_the_conversation(self):
        self.assertEqual("allow", self.decide(f"adb -s {CURSOR_MINE} shell ls"))
        self.assertEqual("deny", self.decide(f"adb -s {THEIRS} shell ls"))
        # A Claude Code session's device is not this chat's either.
        self.assertEqual("deny", self.decide(f"adb -s {MINE} shell ls"))

    def test_a_deny_carries_its_reason_to_the_agent_and_the_user(self):
        out = self.reply("adb kill-server")
        self.assertEqual("deny", out["permission"])
        self.assertIn("kill-server", out["agent_message"])
        self.assertEqual(out["agent_message"], out["user_message"])

    def test_an_emuriad_command_gets_the_conversation_identity(self):
        for command in ("emuriad check-in --pool", "cd /w && emuriad status", "/opt/homebrew/bin/emuriad doctor"):
            with self.subTest(command=command):
                out = self.reply(command)
                self.assertEqual("allow", out["permission"])
                self.assertEqual(f"export EMULATOR_LOCK_OWNER={CURSOR_ME}; {command}",
                                 out["updated_input"]["command"])
                self.assertEqual("/w", out["updated_input"]["working_directory"])

    def test_other_commands_are_not_rewritten(self):
        for command in ("git status", f"adb -s {CURSOR_MINE} shell ls", "echo 'run emuriad later'"):
            with self.subTest(command=command):
                self.assertNotIn("updated_input", self.reply(command))

    def test_a_chat_cannot_claim_as_another(self):
        self.assertEqual("deny", self.decide("EMULATOR_LOCK_OWNER=cursor:another-chat emuriad check-in --pool"))
        self.assertEqual("deny", self.decide("export EMULATOR_LOCK_OWNER=claude-code:x; emuriad check-in"))
        self.assertEqual("deny", self.decide("EMULATOR_LOCK_OWNER= emuriad check-in --pool"))
        self.assertEqual("deny", self.decide("EMULATOR_LOCK_OWNER='' emuriad check-in --pool"))
        # Its own identity, already added, passes untouched.
        out = self.reply(f"export EMULATOR_LOCK_OWNER={CURSOR_ME}; emuriad check-in --pool")
        self.assertEqual("allow", out["permission"])
        self.assertNotIn("updated_input", out)

    def test_claude_code_payloads_are_unchanged(self):
        # No conversation_id / cursor_version: Claude Code's silent allow, nested deny.
        payload = json.dumps({"session_id": SESSION, "tool_input": {"command": "emuriad status"}})
        out = subprocess.run(["/bin/bash", str(GUARD)], input=payload, capture_output=True, text=True,
                             env={**os.environ, "EMULATOR_LOCK_DIR": str(self.locks),
                                  "CLAUDE_CODE_SESSION_ID": SESSION})
        self.assertEqual("", out.stdout.strip())


if __name__ == "__main__":
    unittest.main(verbosity=2)
