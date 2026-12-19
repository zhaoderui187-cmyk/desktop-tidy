"""Run against fresh temporary roots only; no dependency on the current desktop."""
import errno
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import app
import catalog
import desktop_watch
import transfers


class ManagerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.desk = self.root / "桌面"
        self.public = self.root / "公共桌面"
        self.data = self.root / "data"
        for directory in (self.desk, self.public, self.data):
            directory.mkdir()
        self.target = self.desk / "整理箱"
        self.files = self.target / "PDF"
        changes = patch.multiple(app, USER_DESKTOP=str(self.desk), PUBLIC_DESKTOP=str(self.public),
                                 DATA_DIR=str(self.data), SETTINGS_FILE=str(self.data/"settings.json"),
                                 HISTORY_FILE=str(self.data/"history.json"), SEMANTIC_CACHE={})
        changes.start()
        self.addCleanup(changes.stop)

    def add(self, name="内容.pdf", value=b"demo"):
        path = self.desk / name
        path.write_bytes(value)
        return path

    def scan(self):
        return [item for group in app.build_state("fast")["categories"] for item in group["files"]]

    def act(self, items, mode="move"):
        return app.organize_files(["PDF"], "", mode, "detail", [item["id"] for item in items])

    def test_fast_metadata_and_shared_rules(self):
        self.add("unknown", b"%PDF-1.6")
        self.add("data.ris")
        self.add("readme.PDF")
        self.add("A.OFD")
        self.add("a.tmp")
        self.add("desktop.ini")
        with patch.object(app, "semantic_categorize", side_effect=AssertionError):
            app.update_settings({"rules": {".RIS": "文本"}})
            groups = catalog.scan_desktop(self.desk, rules=app.load_settings()["rules"])
            items = self.scan()
        self.assertEqual(len(items), 5)
        self.assertEqual(len(groups["PDF"]), 2)
        for item in items:
            self.assertIn(item["name"], [f["name"] for f in groups[item["detail"]]])
        self.assertEqual(groups["文本"][0]["name"], "data.ris")
        self.assertTrue(next(f for f in items if f["ext"] == "tmp")["protected"])
        for bad in ({"pdf": "../outside"}, {"lnk": "Word"}, {"exe": "PDF"}):
            with self.assertRaises(ValueError):
                app.update_settings({"rules": bad})
        with patch("builtins.open", side_effect=AssertionError):
            self.assertEqual(catalog.classify("example", "", catalog.CLOUD_ONLY), "其他")

    def test_exact_preview_and_public_collision(self):
        app.update_settings({"include_public": True})
        first = self.add()
        other = self.public / first.name
        other.write_bytes(b"public")
        chosen = self.scan()
        later = self.add("新文件.pdf")
        self.files.mkdir(parents=True)
        (self.files / first.name).write_bytes(b"already")
        self.assertEqual(self.act(chosen)["moved"], 2)
        self.assertTrue(later.exists())
        self.assertEqual({f.read_bytes() for f in self.files.iterdir()}, {b"already", b"demo", b"public"})
        self.assertEqual(app.undo_last()["restored"], 2)
        self.assertEqual(first.read_bytes(), b"demo")
        self.assertEqual(other.read_bytes(), b"public")

    def test_changed_selection_fails_before_first_move(self):
        self.add()
        old = self.add("changed.pdf")
        items = self.scan()
        old.write_bytes(b"edited")
        with self.assertRaises(ValueError):
            self.act(items)
        with self.assertRaises(ValueError):
            app.organize_files(["PDF"], "", scheme="detail")
        self.assertEqual(len(self.scan()), 2)
        self.assertFalse(self.target.exists())

    def test_partial_undo_can_retry(self):
        first = self.add()
        second = self.add("2.pdf")
        self.act(self.scan())
        first.write_bytes(b"newer")
        result = app.undo_last()
        self.assertEqual(result["restored"], 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertTrue(second.exists())
        self.assertEqual(first.read_bytes(), b"newer")
        self.assertEqual(app.history_state()["last"]["count"], 1)
        first.rename(self.desk / "another.pdf")
        self.assertEqual(app.undo_last()["restored"], 1)
        self.assertFalse(app.history_state()["canUndo"])

    def test_undo_copy_protects_modified_or_replaced_copy(self):
        original = self.add()
        self.assertEqual(self.act(self.scan(), "copy")["copied"], 1)
        saved = self.files / original.name
        saved.write_bytes(b"valuable")
        self.assertEqual(app.undo_last()["restored"], 0)
        self.assertEqual(saved.read_bytes(), b"valuable")
        saved.rename(self.files / "archived.pdf")
        saved.write_bytes(original.read_bytes())
        self.assertEqual(app.undo_last()["restored"], 0)
        self.assertTrue(saved.exists())

    def test_specific_history_entry(self):
        a = self.add("1.pdf")
        self.act(self.scan(), "copy")
        older = app.history_state()["last"]["id"]
        b = self.add("2.pdf")
        self.act([row for row in self.scan() if row["name"] == b.name])
        self.assertEqual(app.undo_last(older)["restored"], 1)
        self.assertTrue(a.exists())
        self.assertFalse(b.exists())
        self.assertFalse((self.files / a.name).exists())
        self.assertEqual(app.undo_last()["restored"], 1)

    def test_history_details_include_destination_and_search(self):
        for i in range(63):
            self.add(f"file{i:03}.pdf")
        self.files.mkdir(parents=True)
        (self.files / "file006.pdf").write_bytes(b"existing")
        self.act(self.scan())
        ident = app.history_state()["last"]["id"]
        self.assertEqual(len(app.history_page(ident, 1, "")["items"]), 3)
        result = app.history_page(ident, 0, "(1).PDF")
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["items"][0]["dst"].endswith("file006 (1).pdf"))
        self.assertEqual(app.undo_last(ident)["restored"], 63)
        self.assertTrue(app.history_page(ident, 0, "FILE006")["items"][0]["restored"])
        with self.assertRaises(ValueError):
            app.history_page("nonexistent", 0, "")

    def test_duplicate_scan_content_checks_and_undo(self):
        for name, val in (("a.pdf",b"data"), ("b.txt",b"data"), ("c.pdf",b"date"),
                          ("d.tmp",b"data"), ("app.lnk",b"data"), ("1.pdf",b""), ("2.pdf",b"")):
            self.add(name, val)
        orig = self.add("hard.pdf", b"hard")
        os.link(orig, self.desk / "link.pdf")
        job = app.TaskProgress(None)
        result = app.find_duplicates(job)
        self.assertEqual(len(result["groups"]), 1)
        files = result["groups"][0]
        self.assertEqual({f["name"] for f in files}, {"a.pdf", "b.txt"})
        a, b = (f["id"] for f in files)
        c = next(f["id"] for f in self.scan() if f["name"] == "c.pdf")
        with self.assertRaises(ValueError):
            app.collect_duplicates({a: b, b: a}, result["target"], job)
        self.assertEqual(app.collect_duplicates({a: c}, result["target"], job)["moved"], 0)
        self.assertEqual(app.collect_duplicates({a: b}, result["target"], job)["moved"], 1)
        saved = self.target / "重复文件" / files[0]["name"]
        self.assertEqual(saved.read_bytes(), b"data")
        self.assertTrue(Path(files[1]["path"]).is_file())
        self.assertEqual(app.undo_last()["restored"], 1)
        self.assertTrue(Path(files[0]["path"]).is_file())
        self.assertFalse(saved.exists())
        Path(files[1]["path"]).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            app.collect_duplicates({a: b}, result["target"], job)

    def test_duplicates_skip_unpaired_sizes_and_allow_stop(self):
        self.add("a.pdf", b"aaa")
        self.add("b.pdf", b"bb")
        job = app.TaskProgress(None)
        with patch("duplicates.hashlib.blake2b", side_effect=AssertionError):
            self.assertEqual(app.find_duplicates(job)["groups"], [])
            self.add("c.pdf", b"bb")
            job.cancel.set()
            self.assertTrue(app.find_duplicates(job)["stopped"])

    def test_folder_boundaries_and_roundtrip(self):
        src = self.desk / "photos"
        src.mkdir()
        (src / "item").write_bytes(b"photo")
        meta = app.build_state("fast")["folders"][0]
        with self.assertRaises(ValueError):
            app.move_folders([str(src)], str(src/"nested"), [meta["id"]])
        dest = self.root/"out"
        result = app.move_folders([str(src)], str(dest), [meta["id"]])
        self.assertEqual(result["moved"], 1)
        self.assertEqual(app.undo_last()["restored"], 1)
        self.assertEqual((src/"item").read_bytes(), b"photo")

    def test_cross_device_copy_failure_preserves_original(self):
        src = self.add()
        dst = self.root / "output.pdf"
        with patch("transfers.os.rename", side_effect=OSError(errno.EXDEV, "volume")), \
             patch("transfers.shutil.copy2", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                transfers.transfer(src, dst)
        self.assertEqual(src.read_bytes(), b"demo")
        self.assertFalse(dst.exists())
        self.assertFalse(list(self.root.glob(".tidy-*")))

    def test_cross_device_same_size_corruption_preserves_original(self):
        src = self.add()
        dst = self.root / "result.pdf"
        def corrupt(src, path):
            Path(path).write_bytes(b"oops")
        with patch("transfers.os.rename", side_effect=OSError(errno.EXDEV, "volume")), \
             patch("transfers.shutil.copy2", side_effect=corrupt):
            with self.assertRaisesRegex(OSError, "校验失败"):
                transfers.transfer(src, dst)
        self.assertEqual(src.read_bytes(), b"demo")
        self.assertFalse(dst.exists())
        self.assertFalse(list(self.root.glob(".tidy-*")))

    def test_reusing_a_name_on_ntfs_keeps_checked_id_and_write_time(self):
        original = (500, 21, 10, 40, 9)
        with patch("transfers._stamp", return_value=(500, 21, 3, 40, 9)):
            self.assertTrue(transfers._same_staged_file("x", original))
        for stamp in [(500, 21, 3, 40, 8), (500, 22, 10, 40, 9), (50, 21, 10, 40, 9)]:
            with patch("transfers._stamp", return_value=stamp):
                self.assertFalse(transfers._same_staged_file("x", original))

    def test_stop_batch_and_resume_undo(self):
        for i in range(6):
            self.add(f"{i}.pdf")
        ids = [f["id"] for f in self.scan()]
        token = "a" * 32
        transfer = transfers.transfer

        def stop_after_current(*args, **kwargs):
            transfer(*args, **kwargs)
            current = app.TaskProgress.status(token)
            if current["index"] == (3 if current["total"] == 6 else 1):
                app.TaskProgress.status(token, cancel=True)

        with patch("transfers.transfer", side_effect=stop_after_current):
            with app.TaskProgress(token) as job:
                self.assertIsNone(app.TaskProgress.status("b" * 32, True))
                out = app.organize_files(["PDF"], "", "move", "detail", ids, job)
                self.assertTrue(job.stopped)
                self.assertEqual(out["moved"], 3)
            self.assertIsNone(app.TaskProgress.status(token))
            self.assertEqual(len(self.scan()), 3)
            with app.TaskProgress(token) as job:
                self.assertEqual(app.undo_last(progress=job)["restored"], 1)
                self.assertTrue(job.stopped)
        self.assertEqual(app.history_state()["last"]["count"], 2)
        self.assertEqual(app.undo_last()["restored"], 2)
        self.assertEqual(len(self.scan()), 6)

    def test_slow_semantics_are_cancellable_without_blocking_fast_view(self):
        self.add("a.pdf")
        self.add("b.pdf")
        entered, release = threading.Event(), threading.Event()
        def delayed(*args):
            entered.set()
            release.wait(4)
            return {"category": "未分类"}
        results = []
        with app.TaskProgress("c" * 32) as job, patch("app.semantic_categorize", side_effect=delayed):
            slow = threading.Thread(target=lambda: results.append(app.build_state("semantic", job)))
            slow.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(len(self.scan()), 2)
                self.assertTrue(slow.is_alive())
                app.TaskProgress.status(job.token, True)
            finally:
                release.set()
                slow.join(3)
            self.assertEqual(results, [{"stopped": True}])

    def test_interrupted_batch_rebuilds_history_once(self):
        paths = [self.add("a.pdf"), self.add("b.pdf")]
        originals = self.scan()
        real = transfers.transfer
        calls = []

        def interrupt(*args, **kwargs):
            real(*args, **kwargs)
            calls.append(True)
            if len(calls) == 2:
                raise KeyboardInterrupt

        with patch("transfers.transfer", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.act(originals)
        self.assertTrue(all(not path.exists() for path in paths))
        info = app.build_state("fast")
        self.assertEqual(info["history"]["last"]["count"], 2)
        self.assertEqual(len(app.build_state("fast")["history"]["recent"]), 1)
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertEqual(app.undo_last()["restored"], 2)

    def test_journal_commit_failure(self):
        original = self.add()
        with patch("app.save_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.act(self.scan())
        self.assertFalse(original.exists())
        self.assertEqual(app.build_state("fast")["history"]["last"]["count"], 1)
        self.assertEqual(app.undo_last()["restored"], 1)
        self.assertTrue(original.exists())

    def test_search_sort_filter_and_no_synchronous_rescans(self):
        small = self.add("first.pdf", b"x")
        bigger = self.add("second.pdf", b"1234")
        groups = catalog.scan_desktop(self.desk)
        for page, query, expected in [("search", "SECOND pdf", bigger), ("all", "", bigger),
                                      ("favorites", "", small)]:
            result, counts, _ = desktop_watch.display_groups(groups, "size", [str(small)], page, query)
            self.assertEqual(counts, (2, 0))
            self.assertEqual(next(f for row in result.values() for f in row)["path"], str(expected))
        self.assertEqual(groups["PDF"][0]["name"], small.name)

    def test_directory_notifications_and_live_rules(self):
        ready = threading.Event()
        worker = desktop_watch.DesktopWatch(str(self.desk), str(self.public), str(self.data), ready.set)

        def receive():
            self.assertTrue(ready.wait(4))
            ready.clear()
            _, groups, _, _, error = worker.take()
            self.assertIsNone(error)
            return groups

        with patch("desktop_watch.scan_desktop", wraps=catalog.scan_desktop) as scan:
            worker.start()
            try:
                receive()
                self.add("paper.bib")
                self.assertEqual(len(receive()["其他"]), 1)
                app.update_settings({"rules": {"bib": "文本"}})
                self.assertEqual(len(receive()["文本"]), 1)
                n = scan.call_count
                worker.request("name", [], "search", "paper")
                self.assertEqual(len(receive()["搜索结果"]), 1)
                self.assertEqual(scan.call_count, n)
            finally:
                worker.stop()
                worker.join(2)
            self.assertFalse(worker.is_alive())
