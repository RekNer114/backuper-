from unittest import mock

from helpers import Case

from backer import config, gitops, safety


class ConfigTest(Case):
    def test_round_trip_with_odd_characters(self):
        folder = config.Folder('/tmp/a "b"\\c\n\x7fї', "main", "2d", True, "o",
                               [config.Remote("o", "git@h:x.git")], ["x/.env"])
        config.save_config([folder])
        self.assertEqual(config.load_config(), [folder])

    def test_bad_config_is_reported(self):
        config.ensure_home()
        (config.home() / "config.toml").write_text("[[folder]\n")
        code, out = self.cli("list")
        self.assertEqual(code, 1)
        self.assertIn("Cannot read", out)

    def test_intervals(self):
        self.assertEqual(config.parse_interval("90m"), 5400)
        for bad in ("", "1", "1m", "x", "-1h"):
            with self.assertRaises(config.BackerError):
                config.parse_interval(bad)

    def test_urls(self):
        self.assertTrue(gitops.same_url("git@Host:me/x.git", "ssh://git@host/me/x"))
        self.assertFalse(gitops.same_url("git@host:me/x", "git@host:me/y"))
        self.assertTrue(gitops.has_credentials("https://me:pw@host/x"))
        self.assertFalse(gitops.has_credentials("https://me@host/x"))
        self.assertNotIn("pw", gitops.clean("fatal: https://me:pw@host/x"))


class AddTest(Case):
    def entries(self):
        return config.load_config()

    def test_missing_directory(self):
        code, out = self.cli("add", self.tmp / "nope")
        self.assertEqual(code, 1)
        self.assertIn("does not exist", out)

    def test_new_repo_with_new_url(self):
        remote, work = self.bare(), self.tmp / "work"
        work.mkdir()
        (work / "f").write_text("x")
        code, out = self.cli("add", work, answers=["y", str(remote), "", "", "30m", "y"])
        self.assertEqual(code, 0, out)
        [entry] = self.entries()
        self.assertEqual((entry.path, entry.branch, entry.interval, entry.primary),
                         (str(work), "main", "30m", "origin"))
        self.assertEqual(self.git(work, "remote", "get-url", "origin"), str(remote))
        self.assertEqual(self.git(remote, "for-each-ref"), "")

    def test_decline_init(self):
        work = self.tmp / "work"
        work.mkdir()
        self.assertEqual(self.cli("add", work, answers=["n"])[0], 1)
        self.assertFalse((work / ".git").exists())

    def test_cancel_at_every_step_leaves_nothing(self):
        remote, work = self.bare(), self.tmp / "work"
        work.mkdir()
        (work / ".env").write_text("x")
        answers = ["y", str(remote), "origin", "", "1h", "i", "y"]
        for count in range(len(answers)):
            code, out = self.cli("add", work, answers=answers[:count])
            self.assertEqual(code, 1, out)
            self.assertFalse((work / ".git").exists())
            self.assertEqual(self.entries(), [])
        self.assertEqual(self.cli("add", work, answers=answers)[0], 0)
        self.assertEqual(self.entries()[0].approved, [".env"])

    def test_local_only(self):
        work = self.repo()
        code, out = self.cli("add", work, answers=["", "y", "", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.entries()[0].remotes, [])

    def test_several_remotes_and_primary(self):
        work = self.repo(one=self.bare("one"), two=self.bare("two"))
        code, out = self.cli("add", work, answers=["1 2", "", "2", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.entries()[0].primary, "two")

    def test_duplicate_pair_is_rejected(self):
        work = self.repo(origin=self.bare())
        self.assertEqual(self.cli("add", work, answers=["1", "", "y"])[0], 0)
        before = self.entries()
        code, out = self.cli("add", work, answers=["1"])
        self.assertEqual(code, 1)
        self.assertIn("already backed up to origin", out)
        code, out = self.cli("add", work, answers=["2", str(self.tmp / "remote.git")])
        self.assertIn("already backed up to origin", out)
        self.assertEqual(self.entries(), before)

    def test_second_remote_joins_entry(self):
        work = self.repo(origin=self.bare())
        self.cli("add", work, answers=["1", "", "y"])
        code, out = self.cli("add", work, answers=["2", str(self.bare("two")), "", "", "", "", "y"])
        self.assertEqual(code, 0, out)
        [entry] = self.entries()
        self.assertEqual([r.name for r in entry.remotes], ["origin", "backup"])
        self.assertEqual(entry.primary, "origin")

    def test_unreachable_remote_can_be_retried_skipped_or_cancelled(self):
        work = self.repo(origin=self.tmp / "gone.git")
        code, out = self.cli("add", work, answers=["1", "r", "c"])
        self.assertEqual(code, 1)
        self.assertEqual(out.count("no repository was found"), 2)
        code, out = self.cli("add", work, answers=["1", "s", "y", "", "y"])
        self.assertEqual(code, 0, out)

    def test_url_with_token_is_rejected(self):
        work = self.repo(origin="https://me:hunter2@example.com/x.git")
        code, out = self.cli("add", work, answers=["1"])
        self.assertEqual(code, 1)
        self.assertNotIn("hunter2", out)

    def test_failed_save_removes_new_remote(self):
        work, remote = self.repo(), self.bare()
        with mock.patch("backer.config.save_config", side_effect=OSError("disk full")):
            code, out = self.cli("add", work, answers=[str(remote), "", "", "", "y"])
        self.assertEqual(code, 1)
        self.assertEqual(self.git(work, "remote"), "")

    def test_warns_about_nested_repo_and_respects_gitignore(self):
        work = self.tmp / "work"
        work.mkdir()
        self.repo("work/nested")
        self.git(work, "init", "-q", "empty")  # nested, without commits
        (work / ".gitignore").write_text("ignored.pem\n")
        (work / "ignored.pem").write_text("x")
        scan = safety.scan_new(str(work), False)
        self.assertEqual(sorted(scan.nested), ["empty", "nested"])
        self.assertEqual(scan.held, {})
        self.assertFalse((work / ".git").exists())


class DeleteTest(Case):
    def setUp(self):
        super().setUp()
        self.work = self.repo(one=self.bare("one"), two=self.bare("two"), three=self.bare("three"))
        self.track(self.work, "one", "two", "three")

    def names(self):
        return [[r.name for r in f.remotes] for f in config.load_config()]

    def test_list(self):
        self.assertIn("(primary)", self.cli("list")[1])
        self.cli("delete", self.work, answers=["4"])
        self.assertIn("No folders are tracked", self.cli("list")[1])
        self.assertTrue((self.work / ".git").exists())

    def test_from_menu(self):
        self.assertEqual(self.cli("delete", answers=["9", "1", "2"])[0], 0)
        self.assertEqual(self.names(), [["one", "three"]])

    def test_by_name_and_url(self):
        self.assertEqual(self.cli("delete", self.work, "one", answers=["2"])[0], 0)
        self.assertEqual(config.load_config()[0].primary, "three")
        self.assertEqual(self.cli("delete", self.work, self.tmp / "three.git")[0], 0)
        self.assertEqual(self.names(), [["two"]])
        self.assertEqual(config.load_config()[0].primary, "two")
        self.assertIn("local-only", self.cli("delete", self.work, "two")[1])
        self.assertEqual(self.names(), [[]])
        self.assertEqual(self.cli("delete", self.work, "nope")[0], 1)

    def test_folder_that_is_gone(self):
        self.work.rename(self.tmp / "moved")
        self.assertEqual(self.cli("delete", self.work, answers=["4"])[0], 0)
        self.assertEqual(self.names(), [])


del Case  # keep unittest from collecting the base class here
