"""Decision branches of scripts/ensure_cron.sh (wait, start, ensure)."""
import json
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class EnsureCronTests(unittest.TestCase):
    def _run(self, plan=None, state=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / "scripts"
            scripts.mkdir()
            script = scripts / "ensure_cron.sh"
            script.write_text(
                (ROOT / "scripts" / "ensure_cron.sh").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            for name in ("start_shift.sh", "ensure_shift.sh"):
                stub = scripts / name
                stub.write_text(
                    "#!/usr/bin/env bash\n"
                    f"echo {name} >> logs/called.log\n",
                    encoding="utf-8",
                )
                stub.chmod(0o755)
            logs = root / "logs"
            logs.mkdir()
            if plan is not None:
                (logs / "shift-plan.json").write_text(
                    json.dumps({"startEpoch": plan}), encoding="utf-8")
            if state is not None:
                (logs / "night-shift-state.json").write_text(
                    json.dumps(state), encoding="utf-8")
            started = time.time()
            proc = subprocess.run(
                ["bash", str(script)], cwd=root, text=True,
                capture_output=True,
            )
            elapsed = time.time() - started
            called = (logs / "called.log").read_text(encoding="utf-8")
            return proc, called, elapsed

    def test_wait_sleeps_then_starts_the_shift(self):
        now = time.time()
        proc, called, elapsed = self._run(plan=now + 2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("starting planned shift", proc.stdout)
        self.assertEqual(called.splitlines(), ["start_shift.sh"])
        self.assertGreaterEqual(elapsed, 0.9)

    def test_start_starts_when_planned_start_reached_without_state(self):
        now = time.time()
        proc, called, _ = self._run(plan=now - 10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("starting planned shift", proc.stdout)
        self.assertEqual(called.splitlines(), ["start_shift.sh"])

    def test_ensure_delegates_when_state_exists_during_window(self):
        now = time.time()
        proc, called, _ = self._run(
            plan=now - 10, state={"started": True, "ended": False})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("starting planned shift", proc.stdout)
        self.assertEqual(called.splitlines(), ["ensure_shift.sh"])


class BudgetConfigTests(unittest.TestCase):
    def test_no_script_hardcodes_a_cap(self):
        pattern = re.compile(r"NM_BUDGET_CNY\s*=\s*[\"']?[0-9]")
        for script in (ROOT / "scripts").glob("*.sh"):
            lines = script.read_text(encoding="utf-8").splitlines()
            code = [l for l in lines if not l.lstrip().startswith("#")]
            for line in code:
                self.assertNotIn("NM_BUDGET_CNY=28", line, script.name)
                self.assertIsNone(pattern.search(line), script.name)
        ensure = (ROOT / "scripts" / "ensure_shift.sh").read_text(encoding="utf-8")
        for name in ("reserve", "budget", "balance-floor"):
            self.assertIn(f"logs/{name}-cny.txt", ensure)

    def test_ensure_exports_persisted_cny_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / "scripts"
            scripts.mkdir()
            script = scripts / "ensure_shift.sh"
            script.write_text(
                (ROOT / "scripts" / "ensure_shift.sh").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            for name in ("night_shift.sh", "night_watchdog.sh"):
                stub = scripts / name
                stub.write_text(
                    "#!/usr/bin/env bash\n"
                    "printf '%s|%s|%s' \"$NM_BUDGET_CNY\" "
                    "\"$NM_TICKET_RESERVE_CNY\" \"$NM_BALANCE_FLOOR_CNY\" "
                    f"> logs/{name}.env\n",
                    encoding="utf-8",
                )
                stub.chmod(0o755)
            logs = root / "logs"
            logs.mkdir()
            now = time.time()
            (logs / "shift-window.json").write_text(
                json.dumps({"startEpoch": now - 10, "endEpoch": now + 3600}),
                encoding="utf-8")
            (logs / "budget-cny.txt").write_text("23.5\n", encoding="utf-8")
            (logs / "reserve-cny.txt").write_text("0.5\n", encoding="utf-8")
            (logs / "balance-floor-cny.txt").write_text("4\n", encoding="utf-8")
            proc = subprocess.run(
                ["bash", str(script)], cwd=root, text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            env_files = [logs / "night_shift.sh.env", logs / "night_watchdog.sh.env"]
            deadline = time.time() + 5
            while time.time() < deadline and not all(p.exists() for p in env_files):
                time.sleep(0.05)
            for path in env_files:
                self.assertTrue(path.exists(), f"{path.name} not written")
                self.assertEqual(path.read_text(encoding="utf-8").strip(),
                                 "23.5|0.5|4")


if __name__ == "__main__":
    unittest.main()
