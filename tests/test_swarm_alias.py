"""CLI coverage for installing the legacy `swarm` command alias."""
import json
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from thebees import cli, codex_rule, selfupdate, swarm_alias


class SwarmAliasInitE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.home = os.path.join(self.tmp, "home")
        self.bin = os.path.join(self.tmp, "bin")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.home)
        os.makedirs(self.bin)
        self.env = {
            "HOME": self.home,
            "XDG_STATE_HOME": self.state,
            "PATH": self.bin,
            "PYTHONPATH": os.pathsep.join(("src", "tests", ".")),
            "THEBEES_REDIS_URL": "redis://127.0.0.1:1/15",
        }
        self.env.update({k: v for k, v in os.environ.items() if k in ("SYSTEMROOT",)})
        self.thebees_bin = Path(self.bin) / "thebees"
        self.thebees_bin.write_text("#!/bin/sh\nprintf 'fake-thebees:%s\\n' \"$*\"\n")
        self.thebees_bin.chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @property
    def alias(self):
        return Path(self.bin) / "swarm"

    def init(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "thebees", "--url", self.env["THEBEES_REDIS_URL"], "init", *args],
            cwd=os.getcwd(), env=self.env, capture_output=True, text=True, timeout=20,
        )

    def test_no_legacy_footprint_does_not_install_or_report_alias(self):
        result = self.init("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.alias.exists())
        self.assertIsNone(json.loads(result.stdout).get("swarm_alias"))
        self.assertNotIn("swarm alias", result.stdout)

    def test_state_directory_alone_is_not_a_legacy_footprint(self):
        Path(self.state, "swarm").mkdir(parents=True)
        result = self.init("--force", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(json.loads(result.stdout).get("swarm_alias"))
        self.assertFalse(self.alias.exists())

    def test_xdg_config_swarm_is_legacy_evidence(self):
        xdg_config = Path(self.tmp, "xdg-config")
        (xdg_config / "swarm").mkdir(parents=True)
        self.env["XDG_CONFIG_HOME"] = str(xdg_config)
        result = self.init("--force", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["swarm_alias"]["status"], "installed")

    def test_shim_runs_its_sibling_thebees_not_the_one_on_path(self):
        self.write(".config/swarm/config.yaml")
        result = self.init("--force", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        other = Path(self.tmp, "other")
        other.mkdir()
        decoy = other / "thebees"
        decoy.write_text("#!/bin/sh\necho decoy\n")
        decoy.chmod(0o755)
        env = dict(self.env, PATH=f"{other}{os.pathsep}/usr/bin{os.pathsep}/bin")
        run = subprocess.run([str(self.alias), "x"], env=env, capture_output=True, text=True)
        self.assertEqual(run.stdout, "fake-thebees:x\n", run.stderr)

    def test_no_thebees_on_path_installs_nothing(self):
        self.write(".config/swarm/config.yaml")
        self.thebees_bin.unlink()
        with mock.patch.dict(os.environ, {"HOME": self.home, "XDG_STATE_HOME": self.state, "PATH": self.bin}):
            report = swarm_alias.install_swarm_alias()
        self.assertEqual(report["status"], "note")
        self.assertIn("not on PATH", report["note"])
        self.assertFalse(self.alias.exists())

    def test_thebees_only_files_are_not_a_swarm_footprint(self):
        for name in ("config.yaml", "board.json", "ratings.json", "lenses/custom.md"):
            self.write(f".config/thebees/{name}")
        Path(self.state, "thebees").mkdir(parents=True)
        for _ in range(2):
            result = self.init("--force", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIsNone(json.loads(result.stdout).get("swarm_alias"))
        self.assertFalse(self.alias.exists())

    def test_each_legacy_footprint_installs_executable_working_shim(self):
        footprints = {
            "config": lambda: self.write(".config/swarm/config.yaml"),
            "board": lambda: self.write(".config/swarm/board.json"),
            "ratings": lambda: self.write(".config/swarm/ratings.json"),
            "lenses": lambda: self.write(".config/swarm/lenses/custom.md"),
            "messagebus": lambda: self.write(".config/messagebus/swarm.yaml"),
        }
        for name, create in footprints.items():
            with self.subTest(name=name):
                if self.alias.exists():
                    self.alias.unlink()
                shutil.rmtree(Path(self.home, ".config"), ignore_errors=True)
                shutil.rmtree(Path(self.state, "swarm"), ignore_errors=True)
                create()
                result = self.init("--force", "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["swarm_alias"]["status"], "installed")
                self.assertTrue(os.access(self.alias, os.X_OK))
                run = subprocess.run([str(self.alias), "old arg"], env=self.env, capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, "fake-thebees:old arg\n")
                self.assertIn("warning: 'swarm' is now 'thebees'; running: thebees old arg", run.stderr)

    def test_shim_leaves_the_key_prefix_to_thebees(self):
        self.write(".config/swarm/config.yaml")
        self.assertEqual(self.init("--force", "--json").returncode, 0)
        self.thebees_bin.write_text("#!/bin/sh\nprintf '[%s]\\n' \"$THEBEES_KEY_PREFIX\"\n")
        self.thebees_bin.chmod(0o755)
        env = dict(self.env, SWARM_KEY_PREFIX="legacy")
        env.pop("THEBEES_KEY_PREFIX", None)
        run = subprocess.run([str(self.alias)], env=env, capture_output=True, text=True)
        self.assertEqual(run.stdout, "[]\n")

    def test_stale_marked_shim_is_rewritten_to_current_executable(self):
        self.write(".config/swarm/config.yaml")
        self.alias.write_text(
            f"#!/bin/sh\n{swarm_alias.MARKER}\nexec /removed/thebees \"$@\"\n"
        )
        self.alias.chmod(0o755)
        result = self.init("--force", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(self.thebees_bin), self.alias.read_text())
        self.assertNotIn("/removed/thebees", self.alias.read_text())

    def test_marked_shim_with_different_executable_is_rewritten(self):
        self.write(".config/swarm/config.yaml")
        old_bin = Path(self.tmp, "old-bin")
        old_bin.mkdir()
        old_executable = old_bin / "thebees"
        old_executable.write_text("#!/bin/sh\necho old\n")
        old_executable.chmod(0o755)
        self.alias.write_text(
            f"#!/bin/sh\n{swarm_alias.MARKER}\nexec {old_executable} \"$@\"\n"
        )
        self.alias.chmod(0o755)
        result = self.init("--force", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(self.thebees_bin), self.alias.read_text())
        self.assertNotIn(str(old_executable), self.alias.read_text())

    def test_running_thebees_executable_wins_over_path(self):
        running = "/opt/new/bin/thebees"
        with mock.patch.object(swarm_alias.sys, "argv", [running]), \
                mock.patch.object(swarm_alias.shutil, "which", return_value="/opt/old/bin/thebees"):
            self.assertEqual(swarm_alias._thebees_executable(), running)

    def test_non_thebees_invocation_uses_path_without_argv_fallback(self):
        with mock.patch.object(swarm_alias.sys, "argv", ["python"]), \
                mock.patch.object(swarm_alias.shutil, "which", return_value="/opt/path/thebees") as which:
            self.assertEqual(swarm_alias._thebees_executable(), "/opt/path/thebees")
        which.assert_called_once_with("thebees")

    def test_bare_thebees_invocation_resolves_its_name_on_path(self):
        with mock.patch.object(swarm_alias.sys, "argv", ["thebees"]), \
                mock.patch.object(swarm_alias.shutil, "which", return_value="/opt/new/bin/thebees") as which:
            self.assertEqual(swarm_alias._thebees_executable(), "/opt/new/bin/thebees")
        which.assert_called_once_with("thebees")

    def test_second_init_is_idempotent_and_quiet_about_alias(self):
        self.write(".config/swarm/config.yaml")
        first = self.init("--force", "--json")
        second = self.init("--force", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["swarm_alias"]["status"], "already_installed")
        self.assertEqual(second.stdout.count("swarm alias"), 0)
        self.assertEqual(second.stderr, "")

    def test_foreign_swarm_earlier_on_path_is_left_alone_and_reported(self):
        self.write(".config/swarm/config.yaml")
        foreign_dir = Path(self.tmp, "old-bin")
        foreign_dir.mkdir()
        foreign = foreign_dir / "swarm"
        foreign.write_text("#!/bin/sh\necho old\n")
        foreign.chmod(0o755)
        self.env["PATH"] = os.pathsep.join((str(foreign_dir), self.bin))
        result = self.init("--force", "--json")
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.alias.exists())
        self.assertEqual(report["swarm_alias"]["status"], "installed")
        self.assertIn(str(foreign), report["swarm_alias"]["note"])
        self.assertEqual(foreign.read_text(), "#!/bin/sh\necho old\n")

    def test_existing_non_shim_target_is_left_alone_and_reported(self):
        self.write(".config/swarm/config.yaml")
        target = Path(self.bin, "swarm")
        target.write_text("existing command\n")
        result = self.init("--force", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(), "existing command\n")
        note = json.loads(result.stdout)["swarm_alias"]["note"]
        self.assertIn(str(target), note)

    def test_init_with_existing_legacy_config_still_installs_alias(self):
        self.write(".config/swarm/config.yaml")
        result = self.init()
        self.assertEqual(result.returncode, 1)
        self.assertTrue(self.alias.is_file())
        self.assertIn("already exists", result.stderr)
        self.assertIn(f"swarm alias: installed at {self.alias}", result.stderr)

    def write(self, relative):
        path = Path(self.home, relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("legacy\n")

    def test_other_commands_never_install_the_alias(self):
        self.write(".config/swarm/config.yaml")
        result = subprocess.run(
            [sys.executable, "-m", "thebees", "--url", self.env["THEBEES_REDIS_URL"], "--json", "rooms"],
            cwd=os.getcwd(), env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertNotIn("swarm alias", result.stderr)
        self.assertFalse(self.alias.exists())

    def test_marked_shim_with_dead_code_before_exec_is_rewritten(self):
        self.write(".config/swarm/config.yaml")
        self.alias.write_text(f"#!/bin/sh\n{swarm_alias.MARKER}\nexit 42\nexec {self.thebees_bin} \"$@\"\n")
        self.alias.chmod(0o755)
        self.assertEqual(self.init("--force", "--json").returncode, 0)
        self.assertEqual(self.alias.read_text(), swarm_alias.shim(str(self.thebees_bin)))

    def test_refused_init_still_reports_the_alias_as_json(self):
        self.write(".config/swarm/config.yaml")
        result = self.init("--json")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertIn("already exists", report["error"])
        self.assertEqual(report["swarm_alias"]["status"], "installed")

    def test_non_executable_marked_shim_is_rewritten(self):
        self.write(".config/swarm/config.yaml")
        self.assertEqual(self.init("--force", "--json").returncode, 0)
        self.alias.chmod(0o644)
        self.assertEqual(self.init("--force", "--json").returncode, 0)
        self.assertTrue(os.access(self.alias, os.X_OK))

    def test_symlinked_thebees_gets_the_alias_beside_the_link(self):
        real = Path(self.tmp, "venv", "bin")
        real.mkdir(parents=True)
        target = real / "thebees"
        target.write_text("#!/bin/sh\nprintf 'linked:%s\\n' \"$*\"\n")
        target.chmod(0o755)
        self.thebees_bin.unlink()
        self.thebees_bin.symlink_to(target)
        with mock.patch.object(sys, "argv", [str(self.thebees_bin)]), \
                mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch("os.path.expanduser", side_effect=lambda p: p.replace("~", self.home, 1)):
            Path(self.home, ".config/swarm").mkdir(parents=True)
            result = swarm_alias.install_swarm_alias()
        self.assertEqual(result["status"], "installed", result)
        self.assertEqual(result["path"], str(self.alias))
        self.assertFalse((real / "swarm").exists())


class SwarmAliasFailureE2E(unittest.TestCase):
    def test_unwritable_target_dir_reports_note_without_changing_init_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp, "home")
            state = Path(tmp, "state")
            bin_dir = Path(tmp, "bin")
            home.mkdir()
            state.mkdir()
            bin_dir.mkdir()
            (home / ".config" / "swarm").mkdir(parents=True)
            env = {
                "HOME": str(home), "XDG_STATE_HOME": str(state), "PATH": str(bin_dir),
                "PYTHONPATH": os.pathsep.join(("src", "tests", ".")),
                "THEBEES_REDIS_URL": "redis://127.0.0.1:1/15",
            }
            output = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(swarm_alias, "install_swarm_alias", wraps=swarm_alias.install_swarm_alias), \
                    mock.patch.object(swarm_alias.os, "access", return_value=False), \
                    mock.patch.object(swarm_alias.shutil, "which", side_effect=lambda name: str(bin_dir / name) if name == "thebees" else None), \
                    contextlib.redirect_stdout(output):
                rc = cli.main(["--url", env["THEBEES_REDIS_URL"], "init", "--force", "--json"])
            self.assertEqual(rc, 0)
            self.assertIn("not writable", json.loads(output.getvalue())["swarm_alias"]["note"])

    def test_all_early_init_returns_report_alias_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp, "home")
            home.mkdir()
            config = home / ".config" / "thebees" / "config.yaml"
            config.parent.mkdir(parents=True)
            config.write_text("existing\n")
            alias = {"status": "installed", "path": str(Path(tmp, "bin", "swarm"))}
            env = {
                "HOME": str(home), "PATH": "", "THEBEES_CONFIG": str(config),
                "THEBEES_REDIS_URL": "redis://127.0.0.1:1/15",
            }

            def run(argv, codex_install=None, write_error=None):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, env, clear=True), \
                        mock.patch.object(swarm_alias, "install_swarm_alias", return_value=alias), \
                        mock.patch.object(codex_rule, "install", side_effect=codex_install), \
                        mock.patch("thebees.setup.write_config", side_effect=write_error), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(["--url", env["THEBEES_REDIS_URL"], "init", *argv])
                return rc, out.getvalue(), err.getvalue()

            rc, out, err = run(["--codex-rule"], codex_install=lambda: "updated")
            self.assertEqual(rc, 0, err)
            self.assertIn(f"swarm alias: installed at {alias['path']}", out)

            rc, _, err = run(["--codex-rule"], codex_install=RuntimeError("rule write failed"))
            self.assertEqual(rc, 1)
            self.assertIn("rule write failed", err)
            self.assertIn(f"swarm alias: installed at {alias['path']}", err)

            rc, _, err = run(["--force"], write_error=OSError(13, "config write failed"))
            self.assertEqual(rc, 1)
            self.assertIn("config write failed", err)
            self.assertIn(f"swarm alias: installed at {alias['path']}", err)



class SwarmAliasSelfUpdateE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.bin = os.path.join(self.tmp, "new-bin")
        os.makedirs(os.path.join(self.home, ".config", "swarm"))
        os.makedirs(self.bin)
        self.thebees = os.path.join(self.bin, "thebees")
        Path(self.thebees).write_text("#!/bin/sh\n")
        os.chmod(self.thebees, 0o755)

    def info(self, editable=False):
        if editable:
            return selfupdate.InstallInfo(
                mode="local", repo=self.tmp, vcs_url="", requested_revision="", commit_id="",
                editable=True, installer="pip", uv_tool=False, python_exe=sys.executable,
            )
        return selfupdate.InstallInfo(
            mode="vcs", repo="", vcs_url="https://github.com/STRML/thebees.git", requested_revision="main",
            commit_id="1111111111111111111111111111111111111111",
            editable=False, installer="pip", uv_tool=False, python_exe=sys.executable,
        )

    def selfupdate(self, *args, info=None):
        calls = self.calls = []

        def fake_run(cmd, *, cwd=None, timeout=selfupdate.GIT_TIMEOUT, env=None):
            if cmd[:2] == ["git", "ls-remote"]:
                return subprocess.CompletedProcess(cmd, 0, "2222222222222222222222222222222222222222\trefs/heads/main\n", "")
            if "thebees.swarm_alias" in cmd or any("thebees.swarm_alias" in part for part in cmd):
                calls.append(cmd)
                # -E would load the venv's installed thebees; run this worktree's code under test.
                env = dict(os.environ, PYTHONPATH=os.pathsep.join((os.path.abspath("src"), os.path.abspath("."))))
                cmd = [part for part in cmd if part not in ("-E", "-s", "-P")]
                return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
            if "status" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        out = io.StringIO()
        env = {"HOME": self.home, "PATH": os.pathsep.join(("/usr/bin", "/bin"))}
        with mock.patch.object(selfupdate, "detect_install", return_value=info or self.info()), \
                mock.patch.object(selfupdate, "_has_pip_module", return_value=True), \
                mock.patch.object(selfupdate, "_run_cmd", side_effect=fake_run), \
                mock.patch.object(sys, "argv", [self.thebees, "selfupdate"]), \
                mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(out):
            rc = cli.main(["selfupdate", *args])
        return rc, out.getvalue()

    def test_selfupdate_installs_beside_the_running_thebees_not_the_path_one(self):
        rc, out = self.selfupdate()
        self.assertEqual(rc, 0)
        alias = Path(self.bin, "swarm")
        self.assertIn(f"swarm alias: installed at {alias}", out)
        self.assertIn(f"exec {self.thebees} ", alias.read_text())
        self.assertEqual(self.calls[0][0], sys.executable)
        self.assertIn("-E", self.calls[0])
        self.assertTrue(any("thebees.swarm_alias" in part for part in self.calls[0]))

    def test_alias_installer_isolation_cases(self):
        # 1. PYTHONPATH pointing at an old checkout is ignored under -E.
        old_pkg = os.path.join(self.tmp, "old-site")
        os.makedirs(os.path.join(old_pkg, "thebees"))
        Path(old_pkg, "thebees", "__init__.py").write_text("")
        Path(old_pkg, "thebees", "swarm_alias.py").write_text(
            "import json\n"
            "def main(argv=None): print(json.dumps({'status': 'old_pythonpath'}))\n"
            "if __name__ == '__main__': main()\n"
        )
        # 2. Simulate user-site / PYTHONUSERBASE custom site dir.
        user_base = os.path.join(self.tmp, "userbase")
        user_site = os.path.join(user_base, "site-packages")
        os.makedirs(os.path.join(user_site, "thebees"))
        Path(user_site, "thebees", "__init__.py").write_text("")
        Path(user_site, "thebees", "swarm_alias.py").write_text(
            "import json\n"
            "def main(argv=None): print(json.dumps({'status': 'user_site'}))\n"
            "if __name__ == '__main__': main()\n"
        )
        env = dict(os.environ, PYTHONPATH=old_pkg, PYTHONUSERBASE=user_base)
        with (
            mock.patch.object(selfupdate.site, "ENABLE_USER_SITE", True),
            mock.patch.object(selfupdate.site, "USER_SITE", user_site),
            mock.patch.dict(os.environ, env, clear=True),
        ):
            cmd = selfupdate._alias_installer_cmd(self.thebees)
            proc = subprocess.run(
                cmd, cwd=os.path.dirname(sys.executable), env=env,
                capture_output=True, text=True, timeout=30,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "user_site")

        # 3. When ENABLE_USER_SITE is False (venv or PYTHONNOUSERSITE=1), -s is passed so user site stays off.
        with (
            mock.patch.object(selfupdate.site, "ENABLE_USER_SITE", False),
            mock.patch.dict(os.environ, {"PYTHONPATH": old_pkg}, clear=True),
        ):
            cmd_no_user = selfupdate._alias_installer_cmd(self.thebees)
        self.assertIn("-E", cmd_no_user)
        self.assertIn("-s", cmd_no_user)

    def test_local_checkout_selfupdate_installs_too(self):
        with mock.patch.object(selfupdate, "_verify_thebees_repo", return_value=None):
            rc, out = self.selfupdate(info=self.info(editable=True))
        self.assertEqual(rc, 0, out)
        self.assertIn("swarm alias: installed at", out)

    def test_old_marked_shim_elsewhere_on_path_does_not_block_the_new_one(self):
        old_bin = os.path.join(self.tmp, "old-bin")
        os.makedirs(old_bin)
        Path(old_bin, "swarm").write_text(swarm_alias.shim("/opt/old/bin/thebees"))
        os.chmod(os.path.join(old_bin, "swarm"), 0o755)
        with mock.patch.dict(os.environ, {"PATH": old_bin}), mock.patch.object(sys, "argv", [self.thebees]), \
                mock.patch("os.path.expanduser", side_effect=lambda p: p.replace("~", self.home, 1)):
            result = swarm_alias.install_swarm_alias()
        self.assertEqual(result["status"], "installed")
        self.assertIn("first on PATH", result["note"])
        self.assertTrue(Path(self.bin, "swarm").exists())

    def test_symlinked_command_shim_pointing_at_the_target_is_rewritten(self):
        venv = os.path.join(self.tmp, "venv")
        os.makedirs(venv)
        real = os.path.join(venv, "thebees")
        os.rename(self.thebees, real)
        os.symlink(real, self.thebees)
        Path(self.bin, "swarm").write_text(swarm_alias.shim(real))
        os.chmod(os.path.join(self.bin, "swarm"), 0o755)
        with mock.patch.dict(os.environ, {"PATH": self.bin}), mock.patch.object(sys, "argv", [self.thebees]), \
                mock.patch("os.path.expanduser", side_effect=lambda p: p.replace("~", self.home, 1)):
            result = swarm_alias.install_swarm_alias()
        self.assertEqual(result["status"], "installed")
        self.assertEqual(Path(self.bin, "swarm").read_text(), swarm_alias.shim(self.thebees))

    def test_selfupdate_json_always_carries_swarm_alias(self):
        for args in (("--json",), ("--json", "--check")):
            with self.subTest(args=args):
                rc, out = self.selfupdate(*args)
                self.assertEqual(rc, 0)
                self.assertIn("swarm_alias", json.loads(out))

    def test_selfupdate_check_installs_nothing(self):
        rc, _ = self.selfupdate("--check")
        self.assertEqual(rc, 0)
        self.assertFalse(Path(self.bin, "swarm").exists())

    def test_selfupdate_prints_a_note_when_the_bin_directory_is_unwritable(self):
        os.chmod(self.bin, 0o555)
        self.addCleanup(os.chmod, self.bin, 0o755)
        rc, out = self.selfupdate()
        self.assertEqual(rc, 0)
        self.assertIn("note:", out)
        self.assertIn("not writable", out)

    def test_python_m_uses_the_path_thebees(self):
        with mock.patch.object(sys, "argv", ["/x/thebees/__main__.py"]), \
                mock.patch.object(swarm_alias.shutil, "which", return_value="/opt/path/thebees"):
            self.assertEqual(swarm_alias._thebees_executable(), "/opt/path/thebees")

