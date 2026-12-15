import json
import os
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from swarm import build_cache, config, worker


def _git(repo, *args):
    res = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_repo(path):
    os.makedirs(path, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    with open(os.path.join(path, "Cargo.toml"), "w", encoding="utf-8") as handle:
        handle.write('[package]\nname = "demo"\nversion = "0.1.0"\n')
    _git(path, "add", "Cargo.toml")
    _git(path, "commit", "-q", "-m", "init")


class BuildCacheConfigTests(unittest.TestCase):
    def test_defaults_when_omitted(self):
        parsed = build_cache.parse_config(None)
        self.assertEqual(parsed["enabled"], False)
        self.assertEqual(parsed["cargo"], True)
        self.assertEqual(parsed["sccache"], "auto")
        self.assertEqual(parsed["max_age_days"], build_cache.DEFAULT_MAX_AGE_DAYS)
        self.assertEqual(parsed["env"], {})

    def test_valid_config_normalization(self):
        parsed = build_cache.parse_config({
            "enabled": True,
            "dir": "~/custom-cache",
            "cargo": True,
            "sccache": True,
            "max_age_days": 7,
            "env": {"UV_CACHE_DIR": "{cache_dir}/uv/{repo_id}"},
        })
        self.assertTrue(parsed["enabled"])
        self.assertEqual(parsed["sccache"], "true")
        self.assertEqual(parsed["max_age_days"], 7.0)
        self.assertTrue(parsed["dir"].endswith("/custom-cache"))
        self.assertEqual(parsed["env"], {"UV_CACHE_DIR": "{cache_dir}/uv/{repo_id}"})

    def test_rejects_invalid_values(self):
        for bad in (
            "yes",
            {"unknown": 1},
            {"enabled": "yes"},
            {"sccache": "maybe"},
            {"max_age_days": -1},
            {"max_age_days": True},
            {"dir": "   "},
            {"env": {"123BAD": "x"}},
            {"env": {"OK": 42}},
        ):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                build_cache.parse_config(bad)

    def test_config_load_exposes_build_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.yaml")
            with open(cfg_path, "w", encoding="utf-8") as handle:
                handle.write("build_cache:\n  enabled: true\n  max_age_days: 5\n")
            loaded = config.load(cfg_path)
            self.assertTrue(loaded["build_cache"]["enabled"])
            self.assertEqual(loaded["build_cache"]["max_age_days"], 5.0)


class BuildCacheEnvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="swarm-bcache-")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.tmp], check=False))
        self.repo = os.path.join(self.tmp, "my-rust-app")
        self.wt = os.path.join(self.tmp, "wt-feature")
        self.cache = os.path.join(self.tmp, "cache")
        _init_repo(self.repo)
        _git(self.repo, "worktree", "add", "-q", "-b", "feat/x", self.wt)
        self.cfg = {"build_cache": build_cache.parse_config({"enabled": True, "dir": self.cache})}

    def test_same_repo_identity_across_primary_and_linked_worktree(self):
        id_main, slug_main = build_cache.repo_identity(self.repo)
        id_wt, slug_wt = build_cache.repo_identity(self.wt)
        self.assertEqual(id_main, id_wt)
        self.assertEqual(slug_main, "my-rust-app")
        self.assertEqual(slug_wt, "my-rust-app")

    def test_cargo_target_dir_shared_and_stamped(self):
        env_main, w_main = build_cache.env_for_workspace(self.cfg, self.repo, base_env={}, seat_kind="claude")
        env_wt, w_wt = build_cache.env_for_workspace(self.cfg, self.wt, base_env={}, seat_kind="claude")
        self.assertEqual(env_main["CARGO_TARGET_DIR"], env_wt["CARGO_TARGET_DIR"])
        self.assertEqual(w_main, [env_main["CARGO_TARGET_DIR"]])
        self.assertEqual(w_wt, w_main)
        self.assertTrue(os.path.isfile(os.path.join(env_main["CARGO_TARGET_DIR"], build_cache.STAMP_FILE)))

    def test_respects_existing_env_var_and_cargo_config_and_disable_switch(self):
        env_set, w_set = build_cache.env_for_workspace(
            self.cfg, self.repo, base_env={"CARGO_TARGET_DIR": "/custom/target"},
        )
        self.assertNotIn("CARGO_TARGET_DIR", env_set)
        self.assertEqual(w_set, [])

        with mock.patch.dict(os.environ, {"SWARM_NO_BUILD_CACHE": "1"}):
            env_off, w_off = build_cache.env_for_workspace(self.cfg, self.repo, base_env={})
            self.assertEqual((env_off, w_off), ({}, []))

        os.makedirs(os.path.join(self.wt, ".cargo"), exist_ok=True)
        with open(os.path.join(self.wt, ".cargo", "config.toml"), "w", encoding="utf-8") as handle:
            handle.write('[build]\ntarget-dir = "custom-target"\n')
        env_pinned, w_pinned = build_cache.env_for_workspace(self.cfg, self.wt, base_env={})
        self.assertNotIn("CARGO_TARGET_DIR", env_pinned)
        self.assertEqual(w_pinned, [])

    def test_sccache_auto_skips_codex_sandbox_and_sets_for_claude(self):
        with mock.patch("shutil.which", return_value="/usr/local/bin/sccache"):
            env_claude, _ = build_cache.env_for_workspace(self.cfg, self.repo, base_env={}, seat_kind="claude")
            env_codex, _ = build_cache.env_for_workspace(self.cfg, self.repo, base_env={}, seat_kind="codex")
        self.assertEqual(env_claude.get("RUSTC_WRAPPER"), "/usr/local/bin/sccache")
        self.assertNotIn("RUSTC_WRAPPER", env_codex)

    def test_custom_env_template_expansion(self):
        cfg = {
            "build_cache": build_cache.parse_config({
                "enabled": True,
                "dir": self.cache,
                "cargo": False,
                "env": {"CUSTOM_CACHE": "{cache_dir}/custom/{repo_id}"},
            })
        }
        env_out, writable = build_cache.env_for_workspace(cfg, self.repo, base_env={})
        repo_id, _ = build_cache.repo_identity(self.repo)
        expected = os.path.join(self.cache, "custom", repo_id)
        self.assertEqual(env_out["CUSTOM_CACHE"], expected)
        self.assertEqual(writable, [expected])
        self.assertTrue(os.path.isfile(os.path.join(expected, build_cache.STAMP_FILE)))

    def test_codex_seat_adds_writable_dirs_on_fresh_and_resume_turns(self):
        w = types.SimpleNamespace(
            agent="builder",
            room="r1",
            url="redis://127.0.0.1:6379/0",
            workspace=self.wt,
            cfg=self.cfg,
            seat={"kind": "codex"},
            model="gpt-5",
            effort="medium",
            compact_tokens=0,
            system_prompt=lambda: "sys",
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CARGO_TARGET_DIR", None)
            argv_fresh, _, env_fresh = worker.codex_seat(w, "hello", "")
            argv_resume, _, env_resume = worker.codex_seat(w, "again", "sess-123")
        target = env_fresh["CARGO_TARGET_DIR"]
        self.assertEqual(env_resume["CARGO_TARGET_DIR"], target)
        self.assertIn("--add-dir", argv_fresh)
        self.assertEqual(argv_fresh[argv_fresh.index("--add-dir") + 1], target)
        self.assertIn(f"sandbox_workspace_write.writable_roots={json.dumps([target])}", argv_resume)


if __name__ == "__main__":
    unittest.main()
