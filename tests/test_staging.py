"""Unit tests for shared symlink/hardlink/FIFO-safe staging helpers."""
import errno
import fcntl
import os
import re
import stat
import tempfile
import threading
import time
import unicodedata
import unittest

from thebees import staging


class StagingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def _open_dir(self, path: str) -> int:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        return fd

    def test_validate_safe_id(self):
        self.assertEqual(staging.validate_safe_id("climb_1.run-a"), "climb_1.run-a")
        self.assertEqual(staging.validate_safe_id("A" * 64), "A" * 64)
        for bad in ("", ".", "..", "a/b", "a\\b", "a\x00b", "-lead", ".hidden", "a b", "abc\n", "A" * 65):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                staging.validate_safe_id(bad)

        pat = re.compile(r"^[a-z0-9]{2,8}$")
        self.assertEqual(staging.validate_safe_id("ab12", pattern=pat, label="lane"), "ab12")
        with self.assertRaisesRegex(ValueError, "lane"):
            staging.validate_safe_id("AB12", pattern=pat, label="lane")

    def test_validate_keep_path_normalizes_and_rejects_excluded(self):
        self.assertEqual(staging.validate_keep_path("src/app.py"), "src/app.py")
        self.assertEqual(staging.validate_keep_path("./src//sub/./app.py"), "src/sub/app.py")
        self.assertEqual(staging.validate_keep_path("src/sub/"), "src/sub")
        self.assertEqual(staging.validate_keep_path("sub/results.tsv"), "sub/results.tsv")

        # Excluded roots match case-insensitively and after NFC normalization.
        for bad in (
            "",
            ".",
            "./",
            "/etc/passwd",
            "..",
            "../x",
            "src/../app.py",
            "src\\app.py",
            "src/app\x00.py",
            "src/app\n.py",
            "src/app\t.py",
            "src/app\x1b.py",
            ".git",
            ".GIT/config",
            ".Claude/settings.json",
            ".nanocode/state",
            ".agents/skills",
            ".THEBEES/room",
            ".climb_outbox/x.req",
            ".climb_inbox/x.json",
            "NOHUP.OUT",
            "Results.tsv",
            "runner.exit",
            "sub/.git/config",
            "sub/.claude/settings.json",
            "sub/.climb_outbox/x",
        ):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                staging.validate_keep_path(bad)

        nfd_name = unicodedata.normalize("NFD", "caf\u00e9")
        nfc_name = unicodedata.normalize("NFC", "caf\u00e9")
        with self.assertRaises(ValueError):
            staging.validate_keep_path(f"{nfd_name}/file.py", excluded=frozenset({nfc_name}))
        with self.assertRaises(ValueError):
            staging.validate_keep_path(f"{nfd_name.upper()}/file.py", excluded=frozenset({nfc_name}))

    def test_open_dir_nofollow(self):
        real_dir = os.path.join(self.root, "a", "b")
        os.makedirs(real_dir)
        outside = tempfile.mkdtemp(prefix="thebees-staging-out-")
        self.addCleanup(os.rmdir, outside)
        link = os.path.join(self.root, "a", "link")
        os.symlink(outside, link)

        root_fd = self._open_dir(self.root)
        fd = staging.open_dir_nofollow(root_fd, ("a", "b"))
        try:
            self.assertEqual(os.fstat(fd).st_ino, os.stat(real_dir).st_ino)
        finally:
            os.close(fd)

        with self.assertRaises(OSError) as ctx:
            staging.open_dir_nofollow(root_fd, ("a", "link"))
        # macOS reports ENOTDIR when O_DIRECTORY | O_NOFOLLOW hits a symlink; Linux reports ELOOP.
        self.assertIn(ctx.exception.errno, (errno.ELOOP, errno.ENOTDIR))

        for bad in ("", ".", "..", "a/b", "a\\b", "a\x00b"):
            with self.assertRaises(ValueError):
                staging.open_dir_nofollow(root_fd, (bad,))

    def test_read_regular_nofollow_rejects_symlink_hardlink_fifo_dir_and_oversize(self):
        root_fd = self._open_dir(self.root)
        good = os.path.join(self.root, "good.txt")
        with open(good, "wb") as handle:
            handle.write(b"hello world")
        self.assertEqual(staging.read_regular_nofollow(root_fd, "good.txt", max_bytes=11), b"hello world")
        with self.assertRaises(ValueError):
            staging.read_regular_nofollow(root_fd, "good.txt", max_bytes=10)

        sym = os.path.join(self.root, "sym.txt")
        os.symlink(good, sym)
        with self.assertRaises(OSError) as ctx:
            staging.read_regular_nofollow(root_fd, "sym.txt", max_bytes=64)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)

        hl_a = os.path.join(self.root, "hl_a.txt")
        hl_b = os.path.join(self.root, "hl_b.txt")
        with open(hl_a, "wb") as handle:
            handle.write(b"dup")
        os.link(hl_a, hl_b)
        with self.assertRaisesRegex(ValueError, "hard link"):
            staging.read_regular_nofollow(root_fd, "hl_a.txt", max_bytes=64)

        fifo = os.path.join(self.root, "pipe")
        os.mkfifo(fifo)
        started = time.monotonic()
        with self.assertRaisesRegex(ValueError, "regular file"):
            staging.read_regular_nofollow(root_fd, "pipe", max_bytes=64)
        self.assertLess(time.monotonic() - started, 1.0)

        os.mkdir(os.path.join(self.root, "subdir"))
        with self.assertRaisesRegex(ValueError, "regular file"):
            staging.read_regular_nofollow(root_fd, "subdir", max_bytes=64)

    def test_write_exclusive_nofollow_and_mode(self):
        root_fd = self._open_dir(self.root)
        staging.write_exclusive_nofollow(root_fd, "out.json", b'{"ok":true}', mode=0o600)
        path = os.path.join(self.root, "out.json")
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o600)
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b'{"ok":true}')

        with self.assertRaises(FileExistsError):
            staging.write_exclusive_nofollow(root_fd, "out.json", b"overwrite", mode=0o600)

        dangling = os.path.join(self.root, "dangling")
        os.symlink(os.path.join(self.root, "nope"), dangling)
        with self.assertRaises(OSError):
            staging.write_exclusive_nofollow(root_fd, "dangling", b"x", mode=0o600)
        self.assertFalse(os.path.exists(os.path.join(self.root, "nope")))

    def test_stage_regular_file_and_hardlink_symlink_rejection(self):
        src_dir = os.path.join(self.root, "src")
        dst_dir = os.path.join(self.root, "dst")
        os.makedirs(os.path.join(src_dir, "nested"))
        os.makedirs(dst_dir)
        src_file = os.path.join(src_dir, "nested", "run.sh")
        with open(src_file, "wb") as handle:
            handle.write(b"#!/bin/sh\necho hi\n")
        os.chmod(src_file, 0o755)

        src_fd = self._open_dir(src_dir)
        dst_file = os.path.join(dst_dir, "a", "b", "run.sh")
        copied = staging.stage_regular_file(src_fd, "nested/run.sh", dst_file, max_bytes=1024)
        self.assertEqual(copied, len(b"#!/bin/sh\necho hi\n"))
        self.assertEqual(stat.S_IMODE(os.lstat(dst_file).st_mode), 0o700)

        with self.assertRaises(ValueError):
            staging.stage_regular_file(src_fd, "nested/run.sh", os.path.join(dst_dir, "too_small"), max_bytes=4)
        self.assertFalse(os.path.exists(os.path.join(dst_dir, "too_small")))

        os.link(src_file, os.path.join(src_dir, "nested", "run_hl.sh"))
        with self.assertRaisesRegex(ValueError, "hard link"):
            staging.stage_regular_file(src_fd, "nested/run_hl.sh", os.path.join(dst_dir, "hl_dst"), max_bytes=1024)
        self.assertFalse(os.path.exists(os.path.join(dst_dir, "hl_dst")))

        evil_target = os.path.join(self.root, "evil_target")
        os.mkdir(evil_target)
        os.symlink(evil_target, os.path.join(dst_dir, "evil_parent"))
        with open(os.path.join(src_dir, "single.txt"), "wb") as handle:
            handle.write(b"solo")
        with self.assertRaises(OSError) as ctx:
            staging.stage_regular_file(src_fd, "single.txt", os.path.join(dst_dir, "evil_parent", "new", "solo.txt"), max_bytes=64)
        self.assertIn(ctx.exception.errno, (errno.ELOOP, errno.ENOTDIR))
        self.assertEqual(os.listdir(evil_target), [])

        # stage_regular_file_at rejects intermediate symlink traversal even when a deeper dir already exists.
        nested_target = os.path.join(evil_target, "b")
        os.mkdir(nested_target)
        victim = os.path.join(nested_target, "c.txt")
        with open(victim, "wb") as handle:
            handle.write(b"victim")
        os.symlink(evil_target, os.path.join(dst_dir, "sym_a"))
        dst_fd = self._open_dir(dst_dir)
        with self.assertRaises(OSError) as ctx2:
            staging.stage_regular_file_at(src_fd, "single.txt", dst_fd, "sym_a/b/c.txt", max_bytes=64, replace=True)
        self.assertIn(ctx2.exception.errno, (errno.ELOOP, errno.ENOTDIR))
        with open(victim, "rb") as handle:
            self.assertEqual(handle.read(), b"victim")

    def test_flock_dir_bounded_succeeds_and_fails_closed_on_timeout(self):
        lock_dir = os.path.join(self.root, "lockdir")
        os.mkdir(lock_dir)

        with staging.flock_dir_bounded(lock_dir, timeout_s=1.0) as fd:
            self.assertIsInstance(fd, int)

        holder_fd = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.addCleanup(os.close, holder_fd)
        fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                with staging.flock_dir_bounded(lock_dir, timeout_s=0.15):
                    self.fail("must not enter context unlocked")
            self.assertGreaterEqual(time.monotonic() - started, 0.14)

            def release_later():
                time.sleep(0.1)
                fcntl.flock(holder_fd, fcntl.LOCK_UN)

            t = threading.Thread(target=release_later)
            t.start()
            with staging.flock_dir_bounded(lock_dir, timeout_s=1.0):
                pass
            t.join()
        finally:
            try:
                fcntl.flock(holder_fd, fcntl.LOCK_UN)
            except OSError:
                pass

        sym_dir = os.path.join(self.root, "locksym")
        os.symlink(lock_dir, sym_dir)
        with self.assertRaises(OSError) as ctx:
            with staging.flock_dir_bounded(sym_dir, timeout_s=0.2):
                pass
        self.assertIn(ctx.exception.errno, (errno.ELOOP, errno.ENOTDIR))

    def test_mutate_stage_file_skips_hardlink(self):
        from thebees import mutate

        src = os.path.join(self.root, "mut_src")
        dst = os.path.join(self.root, "mut_dst")
        os.mkdir(src)
        os.mkdir(dst)
        orig = os.path.join(src, "a.py")
        link = os.path.join(src, "b.py")
        with open(orig, "wb") as handle:
            handle.write(b"x = 1\n")
        os.link(orig, link)
        root_fd = self._open_dir(src)
        self.assertIsNone(mutate._stage_file(root_fd, "a.py", os.path.join(dst, "a.py"), 1024))
        self.assertFalse(os.path.exists(os.path.join(dst, "a.py")))


if __name__ == "__main__":
    unittest.main()
