import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QIODevice, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFileDialog, QLabel, QMessageBox,
)

from nupstudio import core, ns2db
from nupstudio.app import MainWindow, OperationWorker
from nupstudio.lookup import LookupPanel, ReviewDialog, plain_text
from test_core import nacp_bytes
from test_layout import npdm, touch


def wait_for(predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    QApplication.processEvents()
    if not predicate():
        raise AssertionError("Timed out waiting for Qt background work")


def png_bytes():
    image = QImage(2, 2, QImage.Format.Format_RGB32)
    image.fill(0xFF336699)
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise AssertionError("Could not encode test image")
    return bytes(buffer.data())


class FakeReview:
    selection = set()

    def __init__(self, *args):
        pass

    def exec(self):
        return QDialog.DialogCode.Accepted

    def selected(self):
        return self.selection


class LookupUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()

    def tearDown(self):
        wait_for(lambda: not self.window.pack_lookup.workers and
                 not self.window.edit_lookup.workers and
                 not self.window._pack_inspect_workers)
        self.window.close()

    def test_async_inspection_prompts_for_missing_nacp(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "romfs").mkdir()
            self.window.pack_source.edit.setText(str(root))
            self.window._load_pack_fields()
            wait_for(lambda: not self.window._pack_inspect_workers)
            self.assertIn("enter title, publisher, and display version manually",
                          self.window.statusBar().currentMessage())
            self.assertEqual(self.window.pack_title.text(), "")

    def test_results_show_every_region(self):
        panel = self.window.pack_lookup
        for regions, expected in (
            ([{"region": "ASI", "publisher": "A"}, {"region": "USA", "publisher": None}], "ASI, USA"),
            ([{"region": "JPN"}], "JPN"),
            ([], "ASI"),
            (None, "ASI"),
            (["USA", {"region": 5}, {}], "ASI"),
        ):
            with self.subTest(regions=regions):
                panel._show_results([{"title": "Game", "region": "ASI", "regions": regions}])
                self.assertEqual(panel.results.itemText(0),
                                 f"Game | unknown | {expected} | unknown | unknown")
        panel._show_results([{"title": "Game"}])
        self.assertEqual(panel.results.itemText(0), "Game | unknown | unknown | unknown | unknown")

    def test_multiple_results_require_selection_and_review_is_opt_in(self):
        panel = self.window.pack_lookup
        panel._show_results([
            {"title": "Game", "titleid": "0123456789ABCDEF", "region": "US"},
            {"title": "Game", "titleid": "0123456789ABCDEF", "region": "EU"},
        ])
        self.assertFalse(panel.review_button.isEnabled())
        self.assertEqual(self.window.pack_title.text(), "")
        panel.results.setCurrentIndex(2)
        self.assertTrue(panel.review_button.isEnabled())
        FakeReview.selection = {"title"}
        with patch("nupstudio.lookup.ReviewDialog", FakeReview):
            panel.review()
        self.assertEqual(self.window.pack_title.text(), "Game")

    def test_review_defaults_preserve_existing_fields_and_icon(self):
        dialog = ReviewDialog({"title": "Existing"}, {"title": "New", "publisher": "Publisher"},
                              [], "https://example.com/image", "Scope", self.window)
        self.assertFalse(dialog.checks["title"].isChecked())
        self.assertTrue(dialog.checks["publisher"].isChecked())
        self.assertFalse(dialog.checks["icon_path"].isChecked())
        self.assertEqual(dialog.checks["title"].text(), "Use NS2DB value: New")
        self.assertEqual(dialog.checks["title"].toolTip(), "Current value: Existing")
        self.assertEqual(dialog.checks["publisher"].toolTip(), "Current value: Not set")
        self.assertEqual(dialog.selected(), {"publisher"})
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        self.assertIn("Title\nCurrent value: Existing", labels)
        self.assertIn("Publisher\nCurrent value: Not set", labels)
        buttons = dialog.findChild(QDialogButtonBox)
        self.assertEqual(buttons.button(QDialogButtonBox.StandardButton.Ok).text(),
                         "Apply selected")

    def test_automatic_lookup_and_stale_results(self):
        panel = self.window.pack_lookup
        started = threading.Event()
        release = threading.Event()

        def delayed(mode, query):
            started.set()
            release.wait(5)
            return [{"title": "Old", "titleid": query}]

        with patch.object(ns2db, "search", side_effect=delayed):
            panel.reset("0123456789ABCDEF")
            self.assertTrue(started.wait(2))
            panel.reset()
            release.set()
            wait_for(lambda: not panel.workers)
        self.assertEqual(panel.results.count(), 0)
        self.assertEqual(self.window.pack_title.text(), "")

    def test_cover_is_optional_preserved_and_available_until_close(self):
        panel = self.window.pack_lookup
        self.window.pack_title.setText("Old")
        panel._show_results([{"title": "New", "cover_url": "https://example.com/image"}])
        FakeReview.selection = {"title", "icon_path"}
        with patch("nupstudio.lookup.ReviewDialog", FakeReview), \
                patch.object(ns2db, "download_cover", return_value=png_bytes()):
            panel.review()
            wait_for(lambda: not panel.workers)
        self.assertEqual(self.window.pack_title.text(), "New")
        icon = Path(self.window.pack_icon.edit.text())
        self.assertTrue(icon.is_file())
        self.assertEqual(icon.read_bytes(), png_bytes())
        self.assertFalse(self.window.pack_icon_preview._source.isNull())
        self.assertTrue(self.window.close())
        self.assertFalse(icon.exists())

    def test_cover_failure_and_changed_metadata_do_not_apply_partial_values(self):
        panel = self.window.pack_lookup
        panel._show_results([{"title": "New", "cover_url": "https://example.com/image"}])
        FakeReview.selection = {"title", "icon_path"}
        with patch("nupstudio.lookup.ReviewDialog", FakeReview), \
                patch.object(ns2db, "download_cover", return_value=b"not an image"):
            panel.review()
            wait_for(lambda: not panel.workers)
        self.assertEqual(self.window.pack_title.text(), "")
        self.assertIn("not a supported image", panel.status.text())
        panel._apply_cover(png_bytes(), {"title": "New"},
                           {"title": "outdated"}, panel.generation)
        self.assertEqual(self.window.pack_title.text(), "")
        self.assertIn("changed", panel.status.text())

    def test_inflight_cover_is_discarded_after_source_change(self):
        panel = self.window.pack_lookup
        panel._show_results([{"title": "New", "cover_url": "https://example.com/image"}])
        started = threading.Event()
        release = threading.Event()

        def delayed_cover(_url):
            started.set()
            release.wait(5)
            return png_bytes()

        FakeReview.selection = {"title", "icon_path"}
        with patch("nupstudio.lookup.ReviewDialog", FakeReview), \
                patch.object(ns2db, "download_cover", side_effect=delayed_cover):
            panel.review()
            self.assertTrue(started.wait(2))
            self.window.pack_source.edit.setText("another source")
            release.set()
            wait_for(lambda: not panel.workers)
        self.assertEqual(self.window.pack_title.text(), "")
        self.assertEqual(self.window.pack_icon.edit.text(), "")

    def test_dlc_edit_does_not_offer_title_id_or_base_version(self):
        self.window._edit_packages = [{"kind": 2}]
        self.window._active_edit_package = 0
        allowed = self.window._allowed_edit_lookup_fields()
        self.assertNotIn("title_id", allowed)
        self.assertNotIn("base_version", allowed)
        self.assertIn("update_version", allowed)
        self.window._active_edit_package = None

    def test_manual_name_search_and_automatic_folder_lookup(self):
        panel = self.window.pack_lookup
        results = [{"title": "Game", "titleid": "0123456789ABCDEF",
                    "publisher": "Publisher", "base_version": "3"}]
        with patch.object(ns2db, "search", return_value=results) as search:
            panel.mode.setCurrentIndex(1)
            panel.query.setText("Game")
            panel.search()
            wait_for(lambda: not panel.workers)
            search.assert_called_with("q", "Game")
            self.window.pack_source.edit.setText("example folder")
            self.window._last_pack_source = "example folder"
            self.window._apply_pack_fields("example folder", {
                "title_id": "0123456789ABCDEF", "package_kinds": "0,1",
                "package_count": "2",
            })
            wait_for(lambda: not panel.workers)
            search.assert_called_with("titleid", "0123456789ABCDEF")
            self.assertIn("base_version", self.window._pack_lookup_fields)
            self.assertIn("update_version", self.window._pack_lookup_fields)
            self.assertEqual(self.window.pack_title.text(), "")
            FakeReview.selection = {"title", "publisher", "base_version"}
            with patch("nupstudio.lookup.ReviewDialog", FakeReview), \
                    patch.object(ns2db, "download_cover") as download:
                panel.review()
                download.assert_not_called()
            self.assertEqual(self.window.pack_title.text(), "Game")
            self.assertEqual(self.window.pack_base_version.text(), "3")

    def test_pack_applied_values_are_written(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / "base" / "romfs"
            folder.mkdir(parents=True)
            (folder / "file.bin").write_bytes(b"data")
            self.window._apply_lookup_pack_values({
                "title_id": "0123456789ABCDEF", "title": "Reviewed",
                "publisher": "Publisher", "base_version": "9",
                "display_version": "1.2",
            })
            values = self.window._current_pack_values()
            nup = root / "packed.nup"
            core.pack_folder(root / "base", nup, **values)
            package = core.inspect_nup(nup)["packages"][0]
            self.assertEqual(package["title_id"], "0123456789ABCDEF")
            self.assertEqual(package["version"], 9)
            self.assertEqual(package["metadata"]["title"], "Reviewed")
            self.assertEqual(package["metadata"]["publisher"], "Publisher")
            self.assertEqual(package["metadata"]["version"], "1.2")

    def test_pack_and_edit_apply_reviewed_values_without_losing_other_packages(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for path in (root / "dump" / "base" / "romfs",
                         root / "dump" / "updates" / "7" / "romfs"):
                path.mkdir(parents=True)
                (path / "file.bin").write_bytes(b"data")
            icon = root / "original.png"
            icon.write_bytes(png_bytes())
            nup = root / "test.nup"
            core.pack_folder(root / "dump", nup, title_id="0123456789ABCDEF",
                             title="Old", publisher="Original", icon_path=str(icon))
            with patch.object(ns2db, "search", return_value=[]):
                self.window.edit_source.edit.setText(str(nup))
                self.window._load_edit_fields()
                wait_for(lambda: not self.window.edit_lookup.workers)
                self.assertEqual(len(self.window._edit_packages), 2)
                self.window.edit_title.setText("Base draft")
                self.window.edit_package.setCurrentIndex(1)
                wait_for(lambda: not self.window.edit_lookup.workers)
                self.window._apply_lookup_edit_values({"publisher": "Reviewed", "update_version": "9"})
                self.window.edit_package.setCurrentIndex(0)
                wait_for(lambda: not self.window.edit_lookup.workers)
                self.assertEqual(self.window.edit_title.text(), "Base draft")
                self.window.edit_package.setCurrentIndex(1)
                wait_for(lambda: not self.window.edit_lookup.workers)
                self.assertEqual(self.window.edit_publisher.text(), "Reviewed")
                values = self.window._current_edit_values()
                core.edit_metadata(nup, title_id=values["title_id"], title=values["title"],
                                   publisher=values["publisher"],
                                   display_version=values["display_version"],
                                   update_version=values["update_version"],
                                   icon_path=values["icon_path"], package_index=1)
            packages = core.inspect_nup(nup)["packages"]
            self.assertEqual(packages[0]["metadata"]["publisher"], "Original")
            self.assertEqual(packages[1]["metadata"]["publisher"], "Reviewed")
            self.assertEqual(packages[1]["version"], 9)
            self.assertEqual(packages[1]["icon_data"], png_bytes())

    def run_operation(self, start):
        with patch.object(QMessageBox, "information") as done, \
                patch.object(QMessageBox, "critical") as failed:
            start()
            wait_for(lambda: done.called or failed.called)
        self.assertFalse(failed.called, failed.call_args)

    def make_dump(self, root):
        dump = root / "dump"
        touch(dump, "base/exefs/main.npdm", npdm(0x0100000000001000))
        touch(dump, "base/control/control.nacp", nacp_bytes("Base", "Base pub", "1.0"))
        touch(dump, "updates/5/program1/exefs/main.npdm", npdm(0x0400000000001001))
        touch(dump, "updates/5/program1/control/Acd_1/control.nacp",
              nacp_bytes("Native", "Native pub", "2.0"))
        touch(dump, "updates/5/program1/control/Acd_1/icon_AmericanEnglish.dat", b"native icon")
        touch(dump, "dlc/0100000000001001/0/control/control.nacp",
              nacp_bytes("Add-on", "DLC pub", "9"))
        return dump

    def test_untouched_detected_details_stay_separate_for_each_package(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ns2db, "search", return_value=[]):
            root = Path(temp).resolve()
            nup = root / "out.nup"
            self.window.pack_source.edit.setText(str(self.make_dump(root)))
            self.window.pack_output.edit.setText(str(nup))
            self.window._load_pack_fields()
            wait_for(lambda: not self.window._pack_inspect_workers)
            self.assertEqual(self.window.pack_title.text(), "Native")
            self.run_operation(self.window._start_pack)
            packages = core.inspect_nup(nup)["packages"]
            self.assertEqual([p["title_id"] for p in packages],
                             ["0100000000001000", "0400000000001001", "0100000000001001"])
            self.assertEqual([p["metadata"]["title"] for p in packages],
                             ["Base", "Native", "Add-on"])
            self.assertEqual([p["metadata"]["version"] for p in packages], ["1.0", "2.0", "9"])
            self.assertEqual([p["icon_data"] for p in packages], [b"", b"native icon", b""])

            # What the user changes, or applies from NS2DB, is still an override.
            self.window.pack_update_version.setText("77")
            self.window._apply_lookup_pack_values({"title": "Native"})
            self.run_operation(self.window._start_pack)
            packages = core.inspect_nup(nup)["packages"]
            self.assertEqual([p["version"] for p in packages], [0, 77, 0])
            self.assertEqual([p["metadata"]["title"] for p in packages], ["Native"] * 3)
            self.assertEqual(packages[0]["metadata"]["publisher"], "Base pub")

    def test_extract_tab_selects_packages_and_verifies(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ns2db, "search", return_value=[]):
            root = Path(temp).resolve()
            nup = root / "test.nup"
            core.pack_folder(self.make_dump(root), nup)
            window = self.window
            window.extract_source.edit.setText(str(nup))
            window.extract_source.edit.editingFinished.emit()
            self.assertEqual(window.extract_packages.count(), 3)
            for index in (0, 2):
                window.extract_packages.item(index).setCheckState(Qt.CheckState.Unchecked)
            window.extract_source.edit.editingFinished.emit()
            window.extract_output.edit.setText(str(root / "out"))
            window.extract_contents.setCurrentIndex(window.extract_contents.findData("exefs"))
            self.run_operation(window._start_extract)
            self.assertEqual([p.relative_to(root / "out").as_posix()
                              for p in (root / "out").rglob("*") if p.is_file()],
                             ["updates/5/program1/exefs/main.npdm"])
            window.extract_packages.item(1).setCheckState(Qt.CheckState.Unchecked)
            with patch.object(QMessageBox, "warning") as warning:
                window._start_extract()
            warning.assert_called_once()
            with patch.object(QMessageBox, "information") as done:
                window._start_verify()
                wait_for(lambda: done.called)
            self.assertIn("No problems found", done.call_args.args[2])
            wait_for(lambda: not window.worker.isRunning())

            # Rewriting the listed file refreshes the list, so indices cannot go stale.
            window.pack_source.edit.setText(str(root / "dump" / "base"))
            window.pack_output.edit.setText(str(nup))
            self.run_operation(window._start_pack)
            self.assertEqual(window.extract_packages.count(), 1)

    def test_cancel_button_stops_the_running_operation(self):
        window = self.window
        started = threading.Event()

        def operation(progress):
            while True:
                progress(10, "working")
                started.set()
                time.sleep(0.002)

        self.assertTrue(window.cancel_action.isHidden())
        with patch.object(QMessageBox, "information") as done, \
                patch.object(QMessageBox, "critical") as failed:
            window._run(window.verify_action, operation, {}, required_paths=())
            self.assertTrue(started.wait(2))
            self.assertFalse(window.cancel_action.isHidden())
            self.assertFalse(window.close())
            window.cancel_action.click()
            wait_for(lambda: not window.worker.isRunning() and window.cancel_action.isHidden())
        done.assert_not_called()
        failed.assert_not_called()
        self.assertEqual(window.statusBar().currentMessage(), "Operation cancelled")
        self.assertTrue(window.verify_action.isEnabled())

    def test_frequent_progress_reports_do_not_flood_the_interface(self):
        reports = []

        def operation(progress):
            for _ in range(20000):
                progress(10, "working")
            progress(100, "done")

        worker = OperationWorker(operation, {})
        worker.progress.connect(lambda percent, _message: reports.append(percent))
        worker.start()
        worker.wait()
        QApplication.processEvents()
        self.assertLess(len(reports), 1000)
        self.assertEqual(reports[-1], 100)

    def test_unexpected_errors_are_reported_and_free_the_button(self):
        window = self.window
        for error, text in ((MemoryError(), "out of memory"), (RecursionError("deep"), "deep"),
                            (KeyError(), "KeyError")):
            def fail(progress, error=error):
                raise error

            with self.subTest(text), patch.object(QMessageBox, "critical") as shown:
                window._run(window.pack_action, fail, {}, required_paths=())
                wait_for(lambda: shown.called)
                self.assertIn(text, shown.call_args.args[2])
                self.assertTrue(window.pack_action.isEnabled())
                window.worker.wait()

    def test_details_of_one_file_are_never_saved_into_another(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ns2db, "search", return_value=[]):
            root = Path(temp).resolve()
            first, second = root / "first.nup", root / "second.nup"
            dump = self.make_dump(root)
            core.pack_folder(dump, first, title="First")
            core.pack_folder(dump / "base", second, title="Second")
            before = second.read_bytes()
            window = self.window
            window.edit_source.edit.setText(str(first))
            window._load_edit_fields()
            for path, title in ((second, "Second"), (root / "missing.nup", "")):
                window.edit_source.edit.setText(str(path))  # without leaving the field
                with patch.object(QMessageBox, "warning") as shown:
                    window.edit_action.click()
                shown.assert_called_once()
                self.assertIsNone(window.worker)
                self.assertEqual(window.edit_title.text(), title)
            self.assertEqual(second.read_bytes(), before)

            window.extract_source.edit.setText(str(first))
            window._extract_source_finished()
            window.extract_packages.item(0).setCheckState(Qt.CheckState.Unchecked)
            window.extract_source.edit.setText(str(second))
            window.extract_output.edit.setText(str(root / "out"))
            self.run_operation(window.extract_action.click)
            self.assertEqual([p.name for p in (root / "out").iterdir()], ["base"])

    def test_packing_a_newly_typed_folder_drops_details_of_the_previous_one(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ns2db, "search", return_value=[]):
            root = Path(temp).resolve()
            window = self.window
            window.pack_source.edit.setText(str(self.make_dump(root)))
            window._load_pack_fields()
            wait_for(lambda: not window._pack_inspect_workers)
            window._apply_lookup_pack_values({"title": "From NS2DB"})
            touch(root / "other", "base/exefs/main", b"other")
            window.pack_source.edit.setText(str(root / "other"))
            window.pack_output.edit.setText(str(root / "new.nup"))
            self.run_operation(window.pack_action.click)
            self.assertNotIn("title", core.inspect_nup(root / "new.nup")["packages"][0]["metadata"])

    def test_text_from_files_and_ns2db_is_never_formatted(self):
        markup = '<img src="file:///picture.png"> Mario & Luigi'
        with tempfile.TemporaryDirectory() as temp, patch.object(ns2db, "search", return_value=[]):
            root = Path(temp).resolve()
            nup = root / "test.nup"
            core.pack_folder(self.make_dump(root), nup, title=markup)
            window = self.window
            window.edit_source.edit.setText(str(nup))
            window._load_edit_fields()
            window._load_extract_summary(str(nup))
            for label in (window.edit_summary, window.extract_summary, window.pack_lookup.status):
                self.assertEqual(label.textFormat(), Qt.TextFormat.PlainText)
            self.assertIn(markup, window.edit_summary.text())
            with patch.object(QMessageBox, "critical") as shown:
                window._operation_finished(window.verify_action, f"Damaged: {markup}")
            message = shown.call_args.args[2]
            self.assertNotIn("<img", message)
            self.assertIn("Mario &amp; Luigi", message)
            self.assertEqual(plain_text("Mario & Luigi"), "Mario & Luigi")

            dialog = ReviewDialog({"title": markup}, {"title": markup}, [markup], markup, markup,
                                  window)
            check = dialog.checks["title"]
            self.assertTrue(check.shortcut().isEmpty())
            self.assertIn("Mario && Luigi", check.text())
            self.assertNotIn("<img", check.toolTip() + dialog.checks["icon_path"].toolTip())
            for label in dialog.findChildren(QLabel):
                if "<img" in label.text():
                    self.assertEqual(label.textFormat(), Qt.TextFormat.PlainText)
                    self.assertIsNone(label.buddy())
            dialog.deleteLater()

    def test_spaces_around_pasted_paths_are_ignored(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ns2db, "search", return_value=[]):
            root = Path(temp).resolve()
            nup = root / "test.nup"
            window = self.window
            window.pack_source.edit.setText(f" {self.make_dump(root)} ")
            window.pack_output.edit.setText(f" {nup} ")
            self.run_operation(window._start_pack)
            window.edit_source.edit.setText(f" {nup} ")
            window.edit_output.edit.setText(" ")
            window._load_edit_fields()
            window.edit_title.setText("Edited")
            self.run_operation(window._start_edit)
            self.assertEqual(core.inspect_nup(nup)["packages"][0]["metadata"]["title"], "Edited")
            window.extract_source.edit.setText(f" {nup} ")
            window.extract_output.edit.setText(f" {root / 'out'} ")
            self.run_operation(window._start_extract)
            self.assertEqual(window.extract_packages.count(), 3)
            self.assertTrue((root / "out/base/exefs/main.npdm").is_file())

    def test_chosen_icons_must_have_the_right_dimensions(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ns2db, "search", return_value=[]):
            root = Path(temp).resolve()
            dump, nup = self.make_dump(root), root / "test.nup"
            core.pack_folder(dump, nup)
            before = nup.read_bytes()

            def icon(name, width, height, kind):
                image = QImage(width, height, QImage.Format.Format_RGB32)
                image.fill(0xFF336699)
                self.assertTrue(image.save(str(root / name), kind))
                return root / name

            (root / "text.png").write_bytes(b"not an image")
            wrong = [(icon("small.png", 255, 256, "PNG"), "255 × 256"),
                     (icon("large.jpg", 1024, 1024, "JPG"), "1024 × 1024"),
                     (root / "text.png", "cannot be read"), (root / "missing.png", "cannot be read")]
            window = self.window
            window.pack_source.edit.setText(str(dump))
            window.pack_output.edit.setText(str(root / "new.nup"))
            window.edit_source.edit.setText(str(nup))
            window._load_edit_fields()
            for path, problem in wrong:
                window.pack_icon.edit.setText(str(path))
                window.edit_icon.edit.setText(str(path))
                for start in (window._start_pack, window._start_edit):
                    with self.subTest(path=path.name, start=start.__name__), \
                            patch.object(QMessageBox, "warning") as shown:
                        start()
                        self.assertIsNone(window.worker)
                        shown.assert_called_once()
                        self.assertIn(problem, shown.call_args.args[2])
            self.assertEqual(nup.read_bytes(), before)
            self.assertFalse((root / "new.nup").exists())

            for path in (icon("right.png", 256, 256, "PNG"), icon("right.jpg", 256, 256, "JPG"),
                         icon("jpeg.dat", 256, 256, "JPG")):
                with self.subTest(path=path.name):
                    window.pack_icon.edit.setText(str(path))
                    self.run_operation(window._start_pack)
                    window.edit_icon.edit.setText(str(path))
                    self.run_operation(window._start_edit)
                    for archive in (root / "new.nup", nup):
                        self.assertEqual(core.inspect_nup(archive)["packages"][0]["icon_data"],
                                         path.read_bytes())

    def test_saving_keeps_the_edits_of_every_package(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ns2db, "search", return_value=[]):
            root = Path(temp).resolve()
            nup = root / "test.nup"
            core.pack_folder(self.make_dump(root), nup)
            untouched = core._read_container(nup).packages[2].metadata
            self.window.edit_source.edit.setText(str(nup))
            self.window._load_edit_fields()
            self.window.edit_title.setText("Edited base")
            self.window.edit_package.setCurrentIndex(2)
            self.window.edit_package.setCurrentIndex(1)
            self.window.edit_title.setText("Edited update")
            self.run_operation(self.window._start_edit)
            packages = core.inspect_nup(nup)["packages"]
            self.assertEqual([p["metadata"]["title"] for p in packages],
                             ["Edited base", "Edited update", "Add-on"])
            self.assertEqual(core._read_container(nup).packages[2].metadata, untouched)

    def test_unsaved_edits_survive_leaving_the_file_field_and_a_cancelled_dialog(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ns2db, "search", return_value=[]):
            root = Path(temp).resolve()
            nup = root / "test.nup"
            core.pack_folder(self.make_dump(root), nup)
            source = self.window.edit_source.edit
            source.setText(str(nup))
            source.editingFinished.emit()
            self.assertEqual(self.window.edit_title.text(), "Base")
            self.window.edit_title.setText("Draft")
            source.editingFinished.emit()
            with patch.object(QFileDialog, "getOpenFileName", return_value=("", "")):
                self.window._choose_edit_source()
            self.assertEqual(self.window.edit_title.text(), "Draft")
            source.setText(str(root / "missing.nup"))
            source.editingFinished.emit()
            self.assertEqual(self.window.edit_title.text(), "")


if __name__ == "__main__":
    unittest.main()
