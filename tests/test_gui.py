# Copyright (C) 2026 Fobal - https://github.com/Fobal/fab-downloader
# SPDX-License-Identifier: GPL-3.0-only
import tempfile
import threading
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

from fabdl import gui
from fabdl.download import DownloadCancelled
from fabdl.fab import LibraryItem, ProjectVersion
from fabdl.gui import ENGINE, FOLDER, PROJECT, App, default_engine, fallback_engine
from fabdl.install import ContentResult, InstallResult, PluginTarget
from fabdl.manifest import Manifest
from fabdl.project import read_engine
from fabdl.records import BuildRecord, PlacedBuild, write_records
from fabdl.settings import Settings
from fabdl.workflow import UpdateStatus

from .fakes import FakeHttp, MemoryStore, make_plugin, make_project, token_response

LIBRARY_COLUMNS = ("title", "seller", "category", "type", "engines", "present")
FLOW_GRAPH_PAGE = "https://www.fab.com/listings/flow-graph"


def _library_page():
    def item(asset_id, title, *engines):
        return {
            "assetId": asset_id,
            "assetNamespace": "ns",
            "title": title,
            "seller": {"a1": "Zeta Tools", "a2": "Alpha Studio"}.get(asset_id, ""),
            "categories": [{"id": "c1", "name": "Tools"}] if asset_id == "a1" else [],
            "distributionMethod": "CODE_PLUGIN",
            "projectVersions": [{"artifactId": f"{asset_id}-{e}", "engineVersions": [e]} for e in engines],
            **({"url": FLOW_GRAPH_PAGE} if asset_id == "a1" else {}),
        }

    return {"cursors": {}, "results": [
        item("a1", "Flow Graph", "UE_5.2", "UE_5.3"),
        item("a2", "Logic Driver", "UE_5.1", "UE_5.2"),
        item("a3", "Megascans Rock"),
    ]}


def _record(asset_id="a1", engine="UE_5.3", build="1.0"):
    return BuildRecord(asset_id, "ns", f"{asset_id}-{engine}", "Flow Graph", engine, build, "Windows", "")


class DefaultEngineTests(unittest.TestCase):
    def test_keeps_the_preferred_version_when_available(self):
        self.assertEqual(default_engine(["UE_5.2", "UE_5.3"], "UE_5.2"), "UE_5.2")

    def test_falls_back_to_the_newest(self):
        self.assertEqual(default_engine(["UE_5.2", "UE_5.3"], "UE_4.27"), "UE_5.3")
        self.assertEqual(default_engine(["UE_5.2", "UE_5.3"], None), "UE_5.3")


class FallbackEngineTests(unittest.TestCase):
    def test_keeps_the_picked_version_when_available(self):
        self.assertEqual(fallback_engine(["UE_5.2", "UE_5.3"], "UE_5.2"), "UE_5.2")

    def test_falls_back_to_the_newest_older_version(self):
        self.assertEqual(fallback_engine(["UE_4.27", "UE_5.1", "UE_5.8"], "UE_5.4"), "UE_5.1")
        self.assertEqual(fallback_engine(["UE_5.9", "UE_5.10"], "UE_5.11"), "UE_5.10", "compared as numbers")

    def test_none_when_every_build_is_newer(self):
        self.assertIsNone(fallback_engine(["UE_5.5", "UE_5.8"], "UE_5.4"))


class AppTestCase(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk is unavailable: {error}")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.errors = []
        self._patch(gui.messagebox, "showerror", side_effect=lambda title, message, **kwargs: self.errors.append(message))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.settings_path = self.temp / "settings.json"
        # The default download folder is scanned for saved builds; keep that away from the real one.
        self._patch(gui, "_downloads_folder", return_value=self.temp / "Downloads")

    def _patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _app(self, http, store, engines=()):
        app = App(
            self.root, http=http, store=store, settings_path=self.settings_path,
            start_thread=lambda task: task(), engines=list(engines),
        )
        self._settle(app)
        return app

    def _signed_in_app(self, engines=()):
        return self._app(FakeHttp((200, _library_page())), MemoryStore(token_response()), engines)

    def _project_app(self, *, installed=(), engine_version=""):
        """Signed in with Project selected, and a saved project whose Plugins hold the given install records."""
        uproject = make_project(self.temp / "engine")
        for record in installed:
            folder = make_plugin(uproject.parent / "Plugins" / record.asset_id, record.asset_id)
            write_records(folder, [record])
        Settings(destination=PROJECT, project=str(uproject), engine_version=engine_version).save(self.settings_path)
        return self._signed_in_app()

    def _settle(self, app):
        app.process_events()
        self.root.update()

    def _rows(self, app):
        return [tuple(app.tree.item(row, "values")) for row in app.tree.get_children()]

    def _titles(self, app):
        return [values[0] for values in self._rows(app)]

    def _select(self, app, title):
        row = next(row for row in app.tree.get_children() if app.tree.item(row, "values")[0] == title)
        # Some macOS builds of Tk (with Python 3.13.17) drop <<TreeviewSelect>> for a widget that
        # has no native window yet, as in this hidden window. Asking for its id creates one.
        app.tree.winfo_id()
        app.tree.selection_set(row)
        self.root.update()

    def _switch(self, app, destination):
        app.destination_var.set(destination)
        app._destination_changed()

    def _shown(self, widget):
        return widget.winfo_manager() == "grid"

    def _enabled(self, widget):
        return "disabled" not in widget.state()


class LibraryTests(AppTestCase):
    def test_shows_the_library_with_folder_selected_by_default(self):
        app = self._signed_in_app()

        self.assertEqual(app.account_label["text"], "Signed in as Me")
        self.assertFalse(self._shown(app.sign_in_frame))
        self.assertEqual(self._titles(app), ["Flow Graph", "Logic Driver"])
        self.assertEqual(app.status_var.get(), "2 items with Unreal Engine builds.")
        self.assertEqual(app.destination_var.get(), FOLDER)
        self.assertEqual(app.action_button["text"], "Download")
        self.assertEqual(tuple(app.tree["displaycolumns"]), LIBRARY_COLUMNS)
        self.assertFalse(self._shown(app.updates_button))
        self.assertFalse(self._enabled(app.action_button), "no item selected")
        self.assertFalse(self._enabled(app.project_button))

    def test_shows_the_seller(self):
        app = self._signed_in_app()

        self.assertEqual([values[1] for values in self._rows(app)], ["Zeta Tools", "Alpha Studio"])

    def test_search_finds_a_seller(self):
        app = self._signed_in_app()
        app.search_var.set("alpha")
        self._settle(app)

        self.assertEqual(self._titles(app), ["Logic Driver"])

    def test_heading_click_sorts_and_a_second_click_reverses(self):
        app = self._signed_in_app()
        app.tree.selection_set(app.tree.get_children()[0])  # Flow Graph
        self._settle(app)

        app._sort_by("seller")
        self.assertEqual(self._titles(app), ["Logic Driver", "Flow Graph"])
        self.assertEqual(app.tree.heading("seller", "text"), "Seller \u25b2")
        self.assertEqual(app.tree.heading("title", "text"), "Title")
        self.assertEqual([app.rows[row].title for row in app.tree.selection()], ["Flow Graph"], "keeps the selection")

        app._sort_by("seller")
        self.assertEqual(self._titles(app), ["Flow Graph", "Logic Driver"])
        self.assertEqual(app.tree.heading("seller", "text"), "Seller \u25bc")

    def test_shows_category_and_engine_range(self):
        app = self._signed_in_app()

        self.assertEqual([values[2:5] for values in self._rows(app)], [
            ("Tools", "Code plugin", "5.2\u20135.3"), ("", "Code plugin", "5.1\u20135.2"),
        ])

    def test_engines_sort_by_the_newest_version_as_numbers(self):
        def row(title, *engines):
            item = LibraryItem(title, "ns", title, "", (ProjectVersion("x", engines),) if engines else ())
            return ((title, "", "", "", gui._engines_text(item), "", ""), item)

        rows = [row("Nine", "UE_5.9"), row("Ten", "UE_5.10"), row("None"), row("Old", "UE_4.27", "UE_5.0")]
        self.assertEqual([r[0][4] for r in rows[:2]], ["5.9", "5.10"])
        order = gui._sorted_rows(rows, gui._ALL_COLUMNS.index("engines"), False)
        self.assertEqual([r[0][0] for r in order], ["Old", "Nine", "Ten", "None"])

    def test_empty_cells_sort_last_both_ways(self):
        rows = [(("B", ""), "b"), (("A", "y"), "a"), (("C", "x"), "c")]
        self.assertEqual([r[1] for r in gui._sorted_rows(rows, 1, False)], ["c", "a", "b"])
        self.assertEqual([r[1] for r in gui._sorted_rows(rows, 1, True)], ["a", "c", "b"])

    def test_only_the_last_column_stretches(self):
        # A stretching Title would take back the space from a dragged separator, so it snapped back.
        self.root.deiconify()
        app = self._signed_in_app()
        self.root.update()

        columns = tuple(app.tree["displaycolumns"])
        self.assertEqual([bool(int(app.tree.column(c, "stretch"))) for c in columns], [False, False, False, False, False, True])
        self.assertGreater(app.tree.column("title", "width"), app.tree.column("type", "width"), "Title gets the room")

    def test_searching_does_not_fit_the_columns_again(self):
        # Fitting measures every cell: slow for a large library, and the widths jumped while typing.
        app = self._signed_in_app()
        fit = self._patch(app, "_fit_columns")

        app.search_var.set("alpha")
        self._settle(app)

        self.assertEqual(self._titles(app), ["Logic Driver"])
        fit.assert_not_called()

    def test_columns_fit_the_items_a_search_hides_too(self):
        self.root.deiconify()
        app = self._signed_in_app()
        self.root.update()
        fitted = app.tree["displaycolumns"][1:-1]  # Title and the last column take what is left.
        widths = [app.tree.column(c, "width") for c in fitted]

        app.search_var.set("zeta")  # Hides Logic Driver, whose seller has the longer name.
        self._settle(app)
        app._fit_columns()

        self.assertEqual([app.tree.column(c, "width") for c in fitted], widths)

    def test_search_filters_the_list(self):
        app = self._signed_in_app()

        app.search_var.set("logic")

        self.assertEqual(self._titles(app), ["Logic Driver"])

    def test_remembers_the_engine_picked_for_folder_downloads(self):
        app = self._signed_in_app()

        self._select(app, "Flow Graph")
        self.assertEqual(app.engine_var.get(), "UE_5.3")
        self.assertEqual(list(app.engine_box["values"]), ["UE_5.2", "UE_5.3"])
        self.assertTrue(self._enabled(app.action_button))
        app.engine_var.set("UE_5.2")
        app._engine_selected()
        self._select(app, "Logic Driver")

        self.assertEqual(app.engine_var.get(), "UE_5.2")
        self.assertEqual(Settings.load(self.settings_path).engine_version, "UE_5.2")

    def test_keeps_the_engine_choice_when_the_list_is_redrawn(self):
        app = self._signed_in_app()
        self._select(app, "Flow Graph")
        app.engine_var.set("UE_5.2")

        app.search_var.set("flow")
        self.root.update()

        self.assertEqual(app.engine_var.get(), "UE_5.2")

    def test_reports_failures_and_stays_usable(self):
        app = self._app(FakeHttp((500, b"")), MemoryStore(token_response()))

        self.assertEqual(len(self.errors), 1)
        self.assertIn("HTTP 500", self.errors[0])
        self.assertTrue(app.status_var.get().startswith("Error: "))
        self.assertTrue(self._enabled(app.refresh_button))

    def test_names_unexpected_errors(self):
        with mock.patch.object(gui.workflow, "unreal_library", side_effect=RuntimeError("boom")):
            self._app(FakeHttp(), MemoryStore(token_response()))

        self.assertEqual(self.errors, ["RuntimeError: boom"])


class SessionTests(AppTestCase):
    def test_signs_in_with_the_pasted_code(self):
        store = MemoryStore()
        app = self._app(FakeHttp((200, token_response()), (200, _library_page())), store)
        self.assertTrue(self._shown(app.sign_in_frame))
        self.assertEqual(app.status_var.get(), "Sign in to see your Fab library.")

        app.code_var.set('{"authorizationCode":"abc123"}')
        app._sign_in()
        self._settle(app)

        self.assertFalse(self._shown(app.sign_in_frame))
        self.assertEqual(app.code_var.get(), "")
        self.assertEqual(store.data["access_token"], "access1")
        self.assertEqual(self._titles(app), ["Flow Graph", "Logic Driver"])

    def test_shows_sign_in_errors(self):
        app = self._app(FakeHttp(), MemoryStore())

        app.code_var.set("not a code")
        app._sign_in()
        self._settle(app)

        self.assertEqual(len(self.errors), 1)
        self.assertIn("authorizationCode", self.errors[0])
        self.assertTrue(self._shown(app.sign_in_frame))

    def test_returns_to_sign_in_when_the_session_ends(self):
        store = MemoryStore(token_response())
        app = self._app(FakeHttp((200, _library_page())), store)

        store.clear()
        app._load_library()
        self._settle(app)

        self.assertTrue(self._shown(app.sign_in_frame))
        self.assertEqual(self._rows(app), [])
        self.assertIn("session ended", self.errors[0])

    def test_signs_out(self):
        store = MemoryStore(token_response())
        app = self._app(FakeHttp((200, _library_page()), (204, b"")), store)

        app._sign_out()
        self._settle(app)

        self.assertIsNone(store.data)
        self.assertEqual(app.status_var.get(), "Signed out.")
        self.assertTrue(self._shown(app.sign_in_frame))

    def test_sponsor_opens_the_sponsor_section_even_when_signed_out(self):
        app = self._app(FakeHttp(), MemoryStore())
        browser = self._patch(gui.webbrowser, "open")

        app.sponsor_button.invoke()

        browser.assert_called_once_with("https://github.com/Fobal/fab-downloader#sponsor")

    def test_repo_link_opens_the_repository(self):
        app = self._app(FakeHttp(), MemoryStore())
        browser = self._patch(gui.webbrowser, "open")

        app.repo_button.invoke()

        browser.assert_called_once_with("https://github.com/Fobal/fab-downloader")


class DestinationTests(AppTestCase):
    def test_opens_the_saved_project_and_shows_installed_plugins(self):
        app = self._project_app(installed=[_record()])

        self.assertTrue(app.project_var.get().endswith("Game.uproject"))
        self.assertIn("UE_5.3", app.engine_label["text"])
        self.assertIn("source build", app.engine_label["text"])
        self.assertEqual(app.action_button["text"], "Add to project")
        self.assertEqual(tuple(app.tree["displaycolumns"]), LIBRARY_COLUMNS)
        self.assertEqual(self._rows(app)[0], ("Flow Graph", "Zeta Tools", "Tools", "Code plugin", "5.2\u20135.3", "UE_5.3", ""))
        self.assertTrue(self._shown(app.updates_button))
        self.assertTrue(self._enabled(app.updates_button))
        self.assertFalse(self._enabled(app.folder_entry))

    def test_hides_the_update_check_until_a_plugin_is_installed(self):
        app = self._project_app()

        self.assertEqual(tuple(app.tree["displaycolumns"]), LIBRARY_COLUMNS)
        self.assertFalse(self._shown(app.updates_button))

    def test_switching_to_folder_hides_the_project_parts(self):
        app = self._project_app(installed=[_record()], engine_version="UE_5.2")
        self._select(app, "Flow Graph")
        self.assertEqual(app.engine_var.get(), "UE_5.3", "the project's engine")

        self._switch(app, FOLDER)

        self.assertEqual(app.action_button["text"], "Download")
        self.assertEqual(tuple(app.tree["displaycolumns"]), LIBRARY_COLUMNS)
        self.assertEqual(app.tree.heading("present", "text"), "Downloaded")
        self.assertFalse(self._shown(app.updates_button), "nothing is saved in the download folder")
        self.assertTrue(self._enabled(app.folder_entry))
        self.assertFalse(self._enabled(app.project_button))
        self.assertEqual(app.engine_var.get(), "UE_5.2", "the engine remembered for folder downloads")
        self.assertEqual(Settings.load(self.settings_path).destination, FOLDER)

    def test_switching_to_a_project_keeps_the_window_size(self):
        self.root.deiconify()  # Tk only resizes a window to fit its widgets while it is shown.
        app = self._signed_in_app()
        size = self.root.geometry().split("+")[0]

        self._switch(app, PROJECT)
        self.root.update()

        self.assertEqual(self.root.geometry().split("+")[0], size)
        widths = sum(app.tree.column(column, "width") for column in LIBRARY_COLUMNS)
        self.assertLessEqual(widths, app.tree.winfo_width(), "the columns fit in the list")

    def test_project_without_a_project_asks_for_one(self):
        app = self._signed_in_app()
        self._select(app, "Flow Graph")

        self._switch(app, PROJECT)

        self.assertFalse(self._enabled(app.action_button))
        self.assertTrue(self._enabled(app.project_button))
        self.assertIn("Choose your .uproject", app.status_var.get())

    def test_switching_away_from_project_drops_the_hint(self):
        app = self._signed_in_app()
        self._switch(app, PROJECT)

        self._switch(app, FOLDER)

        self.assertEqual(app.status_var.get(), "2 items with Unreal Engine builds.")

    def test_chooses_a_project_and_remembers_it(self):
        uproject = make_project(self.temp / "engine")
        app = self._signed_in_app()
        self._select(app, "Flow Graph")
        self._switch(app, PROJECT)

        with mock.patch.object(gui.filedialog, "askopenfilename", return_value=str(uproject)):
            app._choose_project()

        self.assertEqual(app.project.name, "Game")
        self.assertTrue(self._enabled(app.action_button))
        self.assertEqual(app.status_var.get(), "2 items with Unreal Engine builds.", "the hint is gone")
        saved = Settings.load(self.settings_path)
        self.assertEqual((saved.destination, saved.project), (PROJECT, str(uproject.resolve())))

    def test_rejects_a_broken_project_file(self):
        broken = self.temp / "Broken.uproject"
        broken.write_text("not json")
        app = self._signed_in_app()
        self._switch(app, PROJECT)

        with mock.patch.object(gui.filedialog, "askopenfilename", return_value=str(broken)):
            app._choose_project()

        self.assertIsNone(app.project)
        self.assertIn("Could not read", self.errors[0])

    def test_reports_a_saved_project_that_is_gone(self):
        Settings(destination=PROJECT, project=str(self.temp / "Gone.uproject")).save(self.settings_path)

        app = self._signed_in_app()
        self._select(app, "Flow Graph")

        self.assertIsNone(app.project)
        self.assertIn("Could not open the last project", app.engine_label["text"])
        self.assertFalse(self._enabled(app.action_button))

    def test_defaults_to_the_projects_engine(self):
        app = self._project_app()

        self._select(app, "Flow Graph")
        self.assertEqual(app.engine_var.get(), "UE_5.3")
        self._select(app, "Logic Driver")
        self.assertEqual(app.engine_var.get(), "UE_5.2", "newest when the project's engine is missing")
        self.assertTrue(self._enabled(app.action_button))


class InstallTests(AppTestCase):
    def test_installs_and_shows_the_new_plugin(self):
        app = self._project_app()
        self._select(app, "Flow Graph")
        calls = []

        def fake_install(http, session, item, version, engine, project, *, on_manifest, report, stop):
            calls.append((item.asset_id, version.artifact_id, engine))
            on_manifest(Manifest(18, "1.0", {}, ()))
            report(1, 2)
            record = _record(build="2.0")
            folder = make_plugin(project.plugins_dir / "FlowGraph", "FlowGraph", binaries=False)
            write_records(folder, [record])
            target = PluginTarget.for_project(project)
            return InstallResult(target, PlacedBuild(folder, record), project.root / "Saved" / "old", True, False)

        with mock.patch.object(gui.workflow, "add_to_project", side_effect=fake_install):
            app._start_action()
            self._settle(app)

        folder = app.project.plugins_dir / "FlowGraph"
        self.assertEqual(calls, [("a1", "a1-UE_5.3", "UE_5.3")])
        self.assertTrue(self._shown(app.updates_button), "there is now a plugin to check")
        self.assertEqual(
            app.status_var.get().splitlines(),
            [
                f"Installed Flow Graph (UE_5.3) into {folder}",
                f"The previous version was moved to {app.project.root / 'Saved' / 'old'}",
                "Build the project to compile the plugin.",
                "The plugin is disabled in Game. Enable it in Edit > Plugins.",
            ],
        )
        self.assertEqual(app.result_folder, folder)
        self.assertTrue(self._shown(app.open_button))
        self.assertEqual(self._rows(app)[0][5], "UE_5.3 - up to date")
        self.assertEqual(app.engine_var.get(), "UE_5.3")

    def test_asks_before_installing_another_engines_build(self):
        app = self._project_app()
        self._select(app, "Logic Driver")

        with mock.patch.object(gui.messagebox, "askyesno", return_value=False) as ask, \
                mock.patch.object(gui.workflow, "add_to_project") as add_to_project:
            app._start_action()

        self.assertIn("uses UE_5.3", ask.call_args.args[1])
        add_to_project.assert_not_called()

    def test_checks_installed_plugins_for_updates(self):
        app = self._project_app(installed=[_record()])
        statuses = [UpdateStatus(_record(), "a1-UE_5.3", "1.1")]

        with mock.patch.object(gui.workflow, "check_updates", return_value=statuses) as check:
            app._check_updates()
            self._settle(app)

        self.assertEqual([r.asset_id for r in check.call_args.args[2]], ["a1"])
        self.assertEqual(self._rows(app)[0][5], "UE_5.3 - update available")
        self.assertEqual(app.status_var.get(), "1 update available. Select the item and save it again.")


class DownloadTests(AppTestCase):
    def test_downloads_into_the_folder_and_remembers_it(self):
        app = self._signed_in_app()
        app.folder_var.set(str(self.temp))
        self._select(app, "Flow Graph")
        out_dir = self.temp / "Flow Graph UE_5.3"

        def fake_download(http, session, item, version, engine, target, *, on_manifest, report, stop):
            self.assertEqual((target, engine), (out_dir, "UE_5.3"))
            report(3, 4)
            target.mkdir()
            write_records(target, [_record()])
            return [target / "FlowGraph" / "FlowGraph.uplugin", target / "FlowGraph" / "Source" / "A.cpp"]

        with mock.patch.object(gui.workflow, "download_item", side_effect=fake_download):
            app._start_action()
            self._settle(app)

        self.assertEqual(app.status_var.get(), f"Saved to {out_dir}\nPlugin folder: {out_dir / 'FlowGraph'}")
        self.assertEqual(app.result_folder, out_dir / "FlowGraph")
        self.assertEqual(app.progress["value"], 1)
        self.assertEqual(Settings.load(self.settings_path).download_folder, str(self.temp))
        self.assertEqual(self._rows(app)[0][5], "UE_5.3", "the list shows the new download")

    def test_shows_what_the_download_folder_holds(self):
        saved = self.temp / "Flow Graph UE_5.2"
        saved.mkdir()
        write_records(saved, [_record(engine="UE_5.2")])
        (self.temp / "Flow Graph UE_5.3.fabdl-partial").mkdir()
        Settings(download_folder=str(self.temp)).save(self.settings_path)

        app = self._signed_in_app()

        self.assertEqual(app.tree.heading("present", "text"), "Downloaded")
        self.assertEqual([values[5] for values in self._rows(app)], ["UE_5.2, UE_5.3 (unfinished)", ""])
        self.assertTrue(self._shown(app.updates_button))

    def test_a_typed_folder_is_scanned_once_the_typing_is_done(self):
        app = self._signed_in_app()
        saved = self.temp / "Flow Graph UE_5.3"
        saved.mkdir()
        write_records(saved, [_record()])

        app.folder_var.set(str(self.temp))
        self.assertEqual(self._rows(app)[0][5], "", "not scanned on every keystroke")
        app._folder_typed()

        self.assertEqual(self._rows(app)[0][5], "UE_5.3")

    def test_refuses_an_existing_output_folder(self):
        app = self._signed_in_app()
        app.folder_var.set(str(self.temp))
        self._select(app, "Flow Graph")
        (self.temp / "Flow Graph UE_5.3").mkdir()

        with mock.patch.object(gui.workflow, "download_item") as download_item:
            app._start_action()

        download_item.assert_not_called()
        self.assertIn("already exists", self.errors[0])

    def test_needs_a_folder(self):
        app = self._signed_in_app()
        self._select(app, "Flow Graph")

        app.folder_var.set("  ")

        self.assertFalse(self._enabled(app.action_button))

    def test_browses_for_the_folder(self):
        app = self._signed_in_app()

        with mock.patch.object(gui.filedialog, "askdirectory", return_value=str(self.temp)):
            app._browse_folder()

        self.assertEqual(app.folder_var.get(), str(self.temp))
        self.assertEqual(Settings.load(self.settings_path).download_folder, str(self.temp))

    def test_cancel_stops_the_download_without_an_error(self):
        app = self._signed_in_app()
        app.folder_var.set(str(self.temp))
        self._select(app, "Flow Graph")
        self.assertFalse(self._shown(app.cancel_button))

        def fake_download(http, session, item, version, engine, target, *, on_manifest, report, stop):
            self.assertTrue(self._shown(app.cancel_button))
            self.assertFalse(self._shown(app.open_button))
            app.cancel_button.invoke()
            self.assertTrue(stop.is_set())
            self.assertEqual(app.status_var.get(), "Cancelling...")
            self.assertFalse(self._enabled(app.cancel_button), "it can only be clicked once")
            raise DownloadCancelled()

        with mock.patch.object(gui.workflow, "download_item", side_effect=fake_download):
            app._start_action()
            self._settle(app)

        self.assertEqual(app.status_var.get(), "Cancelled.")
        self.assertEqual(self.errors, [])
        self.assertFalse(self._shown(app.cancel_button))
        self.assertTrue(self._enabled(app.action_button))

    def test_quitting_during_a_download_says_the_progress_is_kept(self):
        app = self._signed_in_app()
        app.busy, app.stop_event = True, threading.Event()

        with mock.patch.object(gui.messagebox, "askokcancel", return_value=False) as ask:
            app._close()

        self.assertIn("starting the same download again continues from there", ask.call_args.args[1])


if __name__ == "__main__":
    unittest.main()


class QueueTests(AppTestCase):
    """Jobs held mid-run: start_thread keeps each task until the test runs it."""

    def setUp(self):
        super().setUp()
        self.tasks = []
        self.calls = []
        self.outcomes = {}  # Title to an exception the fake download raises.

    def _queue_app(self):
        app = App(
            self.root, http=FakeHttp((200, _library_page())), store=MemoryStore(token_response()),
            settings_path=self.settings_path, start_thread=self.tasks.append, engines=[],
        )
        while self.tasks:  # The session check and the library load.
            self.tasks.pop(0)()
            self._settle(app)
        app.folder_var.set(str(self.temp))
        patcher = mock.patch.object(gui.workflow, "download_item", side_effect=self._fake_download)
        patcher.start()
        self.addCleanup(patcher.stop)
        return app

    def _fake_download(self, http, session, item, version, engine, target, *, on_manifest, report, stop):
        self.calls.append(item.title)
        report(1, 4)
        if item.title in self.outcomes:
            raise self.outcomes[item.title]
        return [target / "Content" / "A.uasset"]

    def _queue(self, app, title):
        self._select(app, title)
        app._start_action()
        self._settle(app)

    def _run_next(self, app):
        self.tasks.pop(0)()
        self._settle(app)

    def _status(self, app, title):
        return next(values[6] for values in self._rows(app) if values[0] == title)

    def test_queues_items_while_one_downloads(self):
        app = self._queue_app()
        self._queue(app, "Flow Graph")

        self.assertTrue(self._enabled(app.action_button), "more can be queued")
        self.assertEqual(app.action_button["text"], "Add to queue")
        self.assertFalse(self._enabled(app.refresh_button))
        self.assertFalse(self._enabled(app.folder_radio))
        self.assertIn("status", app.tree["displaycolumns"])

        self._queue(app, "Logic Driver")
        self.assertEqual(self._status(app, "Flow Graph"), "Preparing · UE_5.3")
        self.assertEqual(self._status(app, "Logic Driver"), "Queued · UE_5.2")
        self.assertIn("1 more queued", app.status_var.get())

        self._run_next(app)
        self.assertEqual(self._status(app, "Flow Graph"), "Done · UE_5.3")
        self.assertEqual(self._status(app, "Logic Driver"), "Preparing · UE_5.2", "the next one started by itself")
        self._run_next(app)

        self.assertEqual(self.calls, ["Flow Graph", "Logic Driver"])
        self.assertEqual(app.status_var.get(), "2 of 2 done.")
        self.assertEqual(app.result_folder, self.temp)
        self.assertTrue(self._shown(app.open_button))
        self.assertEqual(app.action_button["text"], "Download")
        self.assertTrue(self._enabled(app.refresh_button))
        self.assertEqual(self.errors, [])

    def test_refuses_to_queue_the_same_build_twice(self):
        app = self._queue_app()
        self._queue(app, "Flow Graph")

        self._queue(app, "Flow Graph")

        self.assertEqual(self.errors, ["Flow Graph (UE_5.3) is already in the queue."])
        self.assertEqual(len(app.jobs.run), 1)

    def test_a_failed_job_does_not_stop_the_queue(self):
        app = self._queue_app()
        self.outcomes["Flow Graph"] = RuntimeError("disk full")
        self._queue(app, "Flow Graph")
        self._queue(app, "Logic Driver")

        self._run_next(app)
        self.assertEqual(self.errors, [], "no dialog mid-queue")
        self._run_next(app)

        self.assertEqual(app.status_var.get(), "1 of 2 done, 1 failed.")
        self.assertEqual(self._status(app, "Flow Graph"), "Failed · UE_5.3")
        self.assertEqual(len(self.errors), 1)
        self.assertIn("Flow Graph (UE_5.3): RuntimeError: disk full", self.errors[0])

    def test_cancel_stops_the_download_and_drops_the_queue(self):
        app = self._queue_app()
        self._queue(app, "Flow Graph")
        self._queue(app, "Logic Driver")

        app.cancel_button.invoke()
        self.assertEqual(self._status(app, "Logic Driver"), "Cancelled · UE_5.2")
        self.outcomes["Flow Graph"] = DownloadCancelled()
        self._run_next(app)

        self.assertEqual(self.tasks, [], "nothing else started")
        self.assertEqual(self.calls, ["Flow Graph"])
        self.assertEqual(app.status_var.get(), "0 of 2 done, 2 cancelled.")
        self.assertEqual(app.progress["value"], 0, "nothing was saved")
        self.assertEqual(self.errors, [])
        self.assertEqual(app.action_button["text"], "Download")

    def test_an_ended_session_drops_the_queue(self):
        app = self._queue_app()
        self.outcomes["Flow Graph"] = gui.SignInRequired()
        self._queue(app, "Flow Graph")
        self._queue(app, "Logic Driver")

        self._run_next(app)

        self.assertEqual(self.tasks, [])
        self.assertTrue(self._shown(app.sign_in_frame))
        self.assertEqual(len(self.errors), 1)
        self.assertIn("session ended", self.errors[0])

    def test_quitting_says_how_many_are_queued(self):
        app = self._queue_app()
        self._queue(app, "Flow Graph")
        self._queue(app, "Logic Driver")

        with mock.patch.object(gui.messagebox, "askokcancel", return_value=False) as ask:
            app._close()

        self.assertIn("still running and 1 more is queued", ask.call_args.args[1])


class MultiSelectTests(AppTestCase):
    def _select_all(self, app):
        app.tree.winfo_id()  # See _select.
        app.tree.selection_set(app.tree.get_children())
        self.root.update()

    def test_downloads_every_selected_item_with_the_newest_engine_by_default(self):
        app = self._signed_in_app()
        app.folder_var.set(str(self.temp))
        self.assertEqual(str(app.tree["selectmode"]), "extended", "Ctrl+click and Shift+click add to the selection")
        self._select_all(app)
        self.assertEqual(app.action_button["text"], "Download 2 items")
        self.assertEqual(list(app.engine_box["values"]), ["UE_5.1", "UE_5.2", "UE_5.3"], "every version either has")
        self.assertEqual(app.engine_var.get(), "UE_5.3")
        self.assertEqual(str(app.engine_box["state"]), "readonly")
        self.assertEqual(
            app._engine_tip_text(), "No UE_5.3 build, so the newest older one is used: 1 of the 2 selected items."
        )
        calls = []

        def fake_download(http, session, item, version, engine, target, *, on_manifest, report, stop):
            calls.append((item.title, version.artifact_id, target))
            return [target / "Content" / "A.uasset"]

        with mock.patch.object(gui.workflow, "download_item", side_effect=fake_download):
            app._start_action()
            self._settle(app)

        self.assertEqual(calls, [
            ("Flow Graph", "a1-UE_5.3", self.temp / "Flow Graph UE_5.3"),
            ("Logic Driver", "a2-UE_5.2", self.temp / "Logic Driver UE_5.2"),
        ])
        self.assertEqual(app.status_var.get(), "2 of 2 done.")
        self.assertEqual([values[6] for values in self._rows(app)], ["Done · UE_5.3", "Done · UE_5.2"])

    def test_skips_selected_items_that_only_have_newer_builds(self):
        app = self._signed_in_app()
        app.folder_var.set(str(self.temp))
        self._select_all(app)
        app.engine_var.set("UE_5.1")  # Only Logic Driver has it; Flow Graph starts at UE_5.2.
        app._engine_selected()
        self.assertEqual(Settings.load(self.settings_path).engine_version, "UE_5.1")
        self.assertEqual(
            app._engine_tip_text(), "Only builds newer than UE_5.1, so skipped: 1 of the 2 selected items."
        )

        with mock.patch.object(gui.workflow, "download_item", return_value=[]) as download_item:
            app._start_action()
            self._settle(app)

        self.assertEqual(
            [(c.args[2].title, c.args[3].artifact_id) for c in download_item.call_args_list],
            [("Logic Driver", "a2-UE_5.1")],
        )
        self.assertEqual(len(self.errors), 1)
        self.assertIn("only have builds newer than UE_5.1:\nFlow Graph", self.errors[0])

    def test_no_note_when_every_selected_item_has_the_picked_engine(self):
        app = self._signed_in_app()
        self._select_all(app)

        app.engine_var.set("UE_5.2")

        self.assertEqual(app._engine_tip_text(), "")

    def test_keeps_the_selection_and_its_engine_when_the_list_is_redrawn(self):
        app = self._signed_in_app()
        self._select_all(app)
        app.engine_var.set("UE_5.2")

        app.search_var.set("o")  # Both titles contain it.
        self.root.update()

        self.assertEqual([item.title for item in app.selected_items()], ["Flow Graph", "Logic Driver"])
        self.assertEqual(app.engine_var.get(), "UE_5.2")

    def test_queues_the_rest_when_one_output_folder_exists(self):
        app = self._signed_in_app()
        app.folder_var.set(str(self.temp))
        (self.temp / "Flow Graph UE_5.3").mkdir()
        self._select_all(app)

        with mock.patch.object(gui.workflow, "download_item", return_value=[]) as download_item:
            app._start_action()
            self._settle(app)

        self.assertEqual([c.args[2].title for c in download_item.call_args_list], ["Logic Driver"])
        self.assertEqual(len(self.errors), 1)
        self.assertIn("Flow Graph UE_5.3 already exists", self.errors[0])

    def test_asks_once_about_builds_for_another_engine(self):
        make_project(self.temp / "UE58", version=(5, 8))
        engine = read_engine(self.temp / "UE58")
        app = self._signed_in_app([engine])
        self._switch(app, ENGINE)
        self._select_all(app)
        self.assertEqual(app.action_button["text"], "Install 2 to engine")

        with mock.patch.object(gui.messagebox, "askyesno", return_value=False) as ask, \
                mock.patch.object(gui.workflow, "install_to_engine") as install:
            app._start_action()
            self._settle(app)

        ask.assert_called_once()
        self.assertIn("Flow Graph (UE_5.3)\nLogic Driver (UE_5.2)", ask.call_args.args[1])
        install.assert_not_called()

    def test_declining_one_mismatch_queues_the_matching_builds(self):
        app = self._project_app()  # The project uses UE_5.3, which only Flow Graph has.
        self._select_all(app)

        with mock.patch.object(gui.messagebox, "askyesno", return_value=False) as ask, \
                mock.patch.object(gui.workflow, "add_to_project", return_value=ContentResult(app.project, [], 0, None, 0)) as add:
            app._start_action()
            self._settle(app)

        self.assertIn("Logic Driver", ask.call_args.args[1])
        self.assertEqual([c.args[2].title for c in add.call_args_list], ["Flow Graph"])

    def test_each_installs_notes_are_shown_when_the_run_ends(self):
        app = self._project_app()
        self._select_all(app)
        backup = self.temp / "Backup"
        info = self._patch(gui.messagebox, "showinfo")

        with mock.patch.object(gui.messagebox, "askyesno", return_value=True), \
                mock.patch.object(gui.workflow, "add_to_project", return_value=ContentResult(app.project, [], 0, backup, 0)):
            app._start_action()
            self._settle(app)

        self.assertEqual(app.status_var.get(), "2 of 2 done.", "the summary replaced each job's own lines")
        self.assertEqual(info.call_args.args[1].splitlines()[2:], [
            f"Flow Graph (UE_5.3): Files it replaced were moved to {backup}",
            f"Logic Driver (UE_5.2): Files it replaced were moved to {backup}",
        ])


class EngineDestinationTests(AppTestCase):
    def _engines(self):
        engines = []
        for name, version in (("UE58", (5, 8)), ("UE53", (5, 3))):
            make_project(self.temp / name, version=version)
            engines.append(read_engine(self.temp / name))
        return engines

    def test_installs_to_the_chosen_engine_and_remembers_it(self):
        engines = self._engines()
        record = _record()
        marketplace = engines[1].root / "Engine" / "Plugins" / "Marketplace"
        folder = make_plugin(marketplace / "FlowGraph", "FlowGraph")
        write_records(folder, [record])
        app = self._signed_in_app(engines)
        self._switch(app, ENGINE)
        self.assertEqual(app.action_button["text"], "Install to engine")
        self.assertEqual(app.selected_engine(), engines[0], "the newest engine first")

        app.engine_choice.current(1)
        app._engine_dir_selected()
        self._select(app, "Flow Graph")

        self.assertEqual(app.engine_var.get(), "UE_5.3", "the engine's version")
        self.assertEqual(self._rows(app)[0][5], "UE_5.3", "plugins installed in that engine")
        self.assertEqual(Settings.load(self.settings_path).engine_dir, str(engines[1].root))

        def fake_install(http, session, item, version, engine, *, on_manifest, report, stop):
            self.assertEqual(engine, engines[1])
            target = PluginTarget.for_engine(engine)
            return InstallResult(target, PlacedBuild(folder, record), None, True, False)

        with mock.patch.object(gui.workflow, "install_to_engine", side_effect=fake_install):
            app._start_action()
            self._settle(app)

        self.assertEqual(
            app.status_var.get().splitlines(),
            [
                f"Installed Flow Graph (UE_5.3) into {folder}",
                "Build the project to compile the plugin.",
                "The plugin is off by default. Enable it in each project's Edit > Plugins.",
            ],
        )

    def test_no_engines_found(self):
        app = self._signed_in_app()
        self._select(app, "Flow Graph")

        self._switch(app, ENGINE)

        self.assertFalse(self._enabled(app.action_button))
        self.assertIn("No Unreal Engine installs", app.status_var.get())


class AssetPackTests(AppTestCase):
    def test_shows_what_an_asset_pack_added(self):
        app = self._project_app()
        self._select(app, "Flow Graph")

        def fake_add(http, session, item, version, engine, project, *, on_manifest, report, stop):
            folder = project.root / "Content" / "RockPack"
            return ContentResult(project, [folder], 12, None, 0)

        with mock.patch.object(gui.workflow, "add_to_project", side_effect=fake_add):
            app._start_action()
            self._settle(app)

        content = app.project.root / "Content"
        self.assertEqual(app.status_var.get(), f"Added 12 files to {content} (RockPack)")
        self.assertEqual(app.result_folder, content / "RockPack")


class ClipboardTests(AppTestCase):
    def test_signing_in_never_reads_the_clipboard(self):
        store = MemoryStore()
        app = self._app(FakeHttp((200, token_response()), (200, _library_page())), store)
        clipboard = self._patch(self.root, "clipboard_get", return_value='{"authorizationCode":"abc123"}')
        self._patch(gui.webbrowser, "open")

        app._open_login()
        self._settle(app)
        self.assertIsNone(store.data, "copying the page alone does not sign in")

        app.code_var.set('{"authorizationCode":"abc123"}')  # The user pastes it.
        app._sign_in()
        self._settle(app)

        self.assertEqual(store.data["access_token"], "access1")
        clipboard.assert_not_called()


CODE = "0123456789abcdef0123456789abcdef"
PAGE = f'{{"warning":"Do not share","redirectUrl":"https://x","authorizationCode":"{CODE}","sid":null}}'


class EditingTests(AppTestCase):
    def setUp(self):
        super().setUp()
        # Tk's paste reads the clipboard through ::tk::GetSelection; answer from a variable instead,
        # so the tests never touch the real clipboard.
        self.root.tk.eval("proc ::tk::GetSelection {w sel} {return $::test_clipboard}")

    def _paste(self, app, text):
        """Paste as the user does; Tk's own binding reads the clipboard, not the app."""
        self.root.tk.globalsetvar("test_clipboard", text)
        app.code_entry.winfo_id()  # See _select: hidden widgets need a native window for virtual events.
        app.code_entry.event_generate("<<Paste>>")
        self.root.update_idletasks()

    def _open_menu(self, app, widget):
        widget.winfo_id()  # See _paste.
        popup = self._patch(app.entry_menu, "tk_popup")
        app._show_entry_menu(mock.Mock(widget=widget, x_root=10, y_root=20))
        popup.assert_called_once_with(10, 20)

    def _menu_state(self, app, label):
        return str(app.entry_menu.entrycget(label, "state"))

    def test_pasting_the_page_replaces_the_field_with_its_code(self):
        app = self._app(FakeHttp(), MemoryStore())
        app.code_var.set("an earlier paste")
        app.code_entry.icursor(0)

        self._paste(app, PAGE)

        self.assertEqual(app.code_var.get(), CODE)
        self.assertEqual(app.code_entry.index("insert"), len(CODE))

    def test_pasting_other_text_replaces_the_field_and_sign_in_explains(self):
        app = self._app(FakeHttp(), MemoryStore())
        app.code_var.set(CODE)

        self._paste(app, "two words")
        self.assertEqual(app.code_var.get(), "two words")

        app._sign_in()
        self._settle(app)
        self.assertIn("authorizationCode", self.errors[0])

    def test_the_app_never_reads_the_clipboard_itself(self):
        app = self._app(FakeHttp(), MemoryStore())
        clipboard = self._patch(self.root, "clipboard_get")

        self._paste(app, PAGE)

        self.assertEqual(app.code_var.get(), CODE)
        clipboard.assert_not_called()

    def test_ctrl_a_selects_all_on_linux(self):
        self._app(FakeHttp(), MemoryStore())
        if self.root.tk.call("tk", "windowingsystem") != "x11":
            self.skipTest("Tk's own Ctrl+A applies outside X11")

        self.assertIn("<Control-Key-a>", self.root.event_info("<<SelectAll>>"))
        self.assertNotIn("<Control-Key-a>", self.root.event_info("<<LineStart>>"))
        self.assertIn("<Key-Home>", self.root.event_info("<<LineStart>>"))

    def test_right_click_menu_edits_the_field(self):
        app = self._app(FakeHttp(), MemoryStore())
        app.code_var.set(CODE)

        self._open_menu(app, app.code_entry)
        self.assertEqual(self._menu_state(app, "Cut"), "disabled", "nothing selected")
        self.assertEqual(self._menu_state(app, "Paste"), "normal")

        app.entry_menu.invoke("Select all")
        self.assertTrue(app.code_entry.selection_present())

        self._open_menu(app, app.code_entry)
        self.assertEqual(self._menu_state(app, "Cut"), "normal")
        self.assertEqual(self._menu_state(app, "Copy"), "normal")

    def test_right_click_menu_only_copies_from_a_read_only_field(self):
        app = self._project_app()
        app.project_entry.selection_range(0, "end")

        self._open_menu(app, app.project_entry)

        self.assertEqual(self._menu_state(app, "Copy"), "normal")
        self.assertEqual(self._menu_state(app, "Cut"), "disabled")
        self.assertEqual(self._menu_state(app, "Paste"), "disabled")

    def test_no_menu_on_a_disabled_field(self):
        app = self._signed_in_app()
        self.assertFalse(self._enabled(app.project_entry), "Folder is the destination")
        popup = self._patch(app.entry_menu, "tk_popup")

        app._show_entry_menu(mock.Mock(widget=app.project_entry, x_root=0, y_root=0))

        popup.assert_not_called()


class DestinationClickTests(AppTestCase):
    def test_clicking_the_project_field_picks_a_project(self):
        uproject = make_project(self.temp / "engine")
        app = self._signed_in_app()

        with mock.patch.object(gui.filedialog, "askopenfilename", return_value=str(uproject)) as ask:
            app._project_field_clicked()

        ask.assert_called_once()
        self.assertEqual(app.destination, PROJECT)
        self.assertEqual(app.project.name, "Game")

    def test_clicking_a_greyed_out_row_selects_it(self):
        app = self._project_app()
        self.assertFalse(self._enabled(app.folder_entry))

        app._select_destination(FOLDER)

        self.assertEqual(app.destination, FOLDER)
        self.assertTrue(self._enabled(app.folder_entry))
        self.assertEqual(Settings.load(self.settings_path).destination, FOLDER)

    def test_clicks_are_ignored_while_busy(self):
        app = self._signed_in_app()
        app.busy = True

        with mock.patch.object(gui.filedialog, "askopenfilename") as ask:
            app._project_field_clicked()
        app._select_destination(ENGINE)

        ask.assert_not_called()
        self.assertEqual(app.destination, FOLDER)


class CustomEngineTests(AppTestCase):
    def test_adds_an_engine_folder_and_remembers_it(self):
        make_project(self.temp / "MyEngine", version=(5, 4))
        app = self._signed_in_app()

        with mock.patch.object(gui.filedialog, "askdirectory", return_value=str(self.temp / "MyEngine" / "Engine")):
            app._browse_engine()

        self.assertEqual(app.destination, ENGINE)
        self.assertEqual(app.selected_engine().version, "UE_5.4")
        self.assertEqual(list(app.engine_choice["values"]), [app.selected_engine().describe()])
        saved = Settings.load(self.settings_path)
        self.assertEqual((saved.custom_engines, saved.engine_dir), ([str(self.temp / "MyEngine")], str(self.temp / "MyEngine")))

        second_root = tk.Tk()
        second_root.withdraw()
        self.addCleanup(second_root.destroy)
        reopened = App(
            second_root, http=FakeHttp((200, _library_page())), store=MemoryStore(token_response()),
            settings_path=self.settings_path, start_thread=lambda task: task(), engines=[],
        )
        self.assertEqual(reopened.selected_engine().root, self.temp / "MyEngine")

    def test_adding_a_listed_engine_selects_it(self):
        engines = []
        for name, version in (("A", (5, 8)), ("B", (5, 3))):
            make_project(self.temp / name, version=version)
            engines.append(read_engine(self.temp / name))
        app = self._signed_in_app(engines)

        with mock.patch.object(gui.filedialog, "askdirectory", return_value=str(self.temp / "B")):
            app._browse_engine()

        self.assertEqual(len(app.engines), 2)
        self.assertEqual(app.selected_engine(), engines[1])
        self.assertEqual(Settings.load(self.settings_path).custom_engines, [])

    def test_rejects_a_folder_without_an_engine(self):
        app = self._signed_in_app()

        with mock.patch.object(gui.filedialog, "askdirectory", return_value=str(self.temp)):
            app._browse_engine()

        self.assertIn("not an Unreal Engine folder", self.errors[0])
        self.assertEqual(app.engines, [])

    def test_skips_saved_engines_that_are_gone(self):
        Settings(custom_engines=[str(self.temp / "Deleted")]).save(self.settings_path)

        app = self._signed_in_app()

        self.assertEqual(app.engines, [])


class LoadingIndicatorTests(AppTestCase):
    def _deferred_app(self, http, store):
        """An app whose background tasks wait until run_tasks() is called."""
        tasks = []
        app = App(
            self.root, http=http, store=store, settings_path=self.settings_path,
            start_thread=tasks.append, engines=[],
        )

        def run_tasks():
            while tasks:
                tasks.pop(0)()
                self._settle(app)

        tasks.pop(0)()  # The saved-session check.
        app.process_events()
        return app, run_tasks

    def test_shows_over_the_list_while_the_library_loads(self):
        app, run_tasks = self._deferred_app(FakeHttp((200, _library_page())), MemoryStore(token_response()))

        self.assertEqual(app.loading_overlay.winfo_manager(), "place")
        run_tasks()

        self.assertEqual(app.loading_overlay.winfo_manager(), "")
        self.assertEqual(self._titles(app), ["Flow Graph", "Logic Driver"])

    def test_hides_when_loading_fails(self):
        app, run_tasks = self._deferred_app(FakeHttp((500, b"")), MemoryStore(token_response()))

        run_tasks()

        self.assertEqual(app.loading_overlay.winfo_manager(), "")
        self.assertIn("HTTP 500", self.errors[0])

    def test_hides_when_the_session_ended(self):
        store = MemoryStore(token_response())
        app, run_tasks = self._deferred_app(FakeHttp(), store)
        store.clear()

        run_tasks()

        self.assertEqual(app.loading_overlay.winfo_manager(), "")
        self.assertTrue(self._shown(app.sign_in_frame))


class MacOSTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self._patch(gui, "_MACOS", new=True)

    def test_quit_in_the_app_menu_asks_while_a_task_runs(self):
        app = self._signed_in_app()
        app.busy = True

        with mock.patch.object(gui.messagebox, "askokcancel", return_value=False) as ask:
            self.root.tk.call("::tk::mac::Quit")

        ask.assert_called_once()
        self.assertTrue(self.root.winfo_exists())

    def test_about_names_the_app_and_its_version(self):
        self._app(FakeHttp(), MemoryStore())
        info = self._patch(gui.messagebox, "showinfo")

        self.root.tk.call("tkAboutDialog")

        self.assertIn(f"Fab Downloader {gui.__version__}", info.call_args.args[1])


class PlatformTests(unittest.TestCase):
    def test_macos_lays_out_in_points(self):
        root = mock.Mock()
        root.winfo_fpixels.return_value = 144.0

        with mock.patch.object(gui, "_MACOS", True):
            self.assertEqual(gui.ui_scale(root), 1.0)
        with mock.patch.object(gui, "_MACOS", False):
            self.assertEqual(gui.ui_scale(root), 1.5)

    def test_font_sizes_look_the_same_on_macos(self):
        with mock.patch.object(gui, "_MACOS", True):
            self.assertEqual([gui.font_size(size) for size in (10, 12, 13)], [13, 16, 17])
        with mock.patch.object(gui, "_MACOS", False):
            self.assertEqual(gui.font_size(10), 10)

    def test_opens_folders_in_the_file_manager(self):
        folder = Path.home() / "Downloads"
        for platform, command in (("darwin", "open"), ("linux", "xdg-open")):
            with mock.patch.object(gui.sys, "platform", platform), mock.patch.object(gui.subprocess, "Popen") as popen:
                gui._open_folder(folder)

            self.assertEqual(popen.call_args.args[0], [command, str(folder)])


class TableTests(AppTestCase):
    def _shown_app(self):
        self.root.deiconify()
        app = self._signed_in_app()
        self.root.update()
        return app

    def test_sort_is_remembered_between_launches(self):
        app = self._signed_in_app()
        app._sort_by("seller")
        app._sort_by("seller")

        saved = Settings.load(self.settings_path)
        self.assertEqual((saved.sort_column, saved.sort_descending), ("seller", True))

    def test_saved_sort_is_applied_at_launch(self):
        Settings(sort_column="seller", sort_descending=True).save(self.settings_path)
        app = self._signed_in_app()

        self.assertEqual(app.tree.heading("seller", "text"), "Seller ▼")
        self.assertEqual(self._titles(app), ["Flow Graph", "Logic Driver"])

    def test_dragged_width_is_remembered_and_restored(self):
        app = self._shown_app()
        edge = sum(int(app.tree.column(c, "width")) for c in ("title", "seller"))
        with mock.patch.object(app.tree, "identify_region", return_value="separator"):
            app._tree_pressed(mock.Mock(x=edge, y=5))
        app.tree.column("seller", width=150)
        app._tree_released(None)
        scale = app._scale()

        saved = Settings.load(self.settings_path).column_widths
        self.assertEqual(saved, {"seller": round(150 / scale)}, "the other columns still fit their text")
        app.tree.column("seller", width=50)
        app._fit_columns()
        self.assertAlmostEqual(int(app.tree.column("seller", "width")), 150, delta=1)

    def test_double_clicking_a_separator_fits_the_column(self):
        app = self._shown_app()
        app.tree.column("seller", width=400)
        edge = sum(int(app.tree.column(c, "width")) for c in ("title", "seller"))
        event = mock.Mock(x=edge, y=5)
        with mock.patch.object(app.tree, "identify_region", return_value="separator"):
            self.assertEqual(app._tree_double_clicked(event), "break")

        self.assertEqual(int(app.tree.column("seller", "width")), app._content_width("seller"))
        self.assertLess(int(app.tree.column("seller", "width")), 400)
        self.assertIn("seller", Settings.load(self.settings_path).column_widths)

    def test_hidden_columns_stay_hidden_but_title_cannot_be_hidden(self):
        app = self._signed_in_app()
        app._toggle_column("category")

        self.assertNotIn("category", app.tree["displaycolumns"])
        self.assertEqual(Settings.load(self.settings_path).hidden_columns, ["category"])
        app.settings.hidden_columns.append("title")
        app._set_columns()
        self.assertIn("title", app.tree["displaycolumns"])
        app._toggle_column("category")
        self.assertIn("category", app.tree["displaycolumns"])

    def test_heading_menu_ticks_the_shown_columns(self):
        app = self._signed_in_app()
        app._toggle_column("category")
        menu = app.column_menu
        popup = self._patch(menu, "tk_popup")

        with mock.patch.object(app.tree, "identify_region", return_value="heading"):
            app._show_column_menu(mock.Mock(x=5, y=5, x_root=10, y_root=20))

        popup.assert_called_once_with(10, 20)
        entries = [i for i in range(menu.index("end") + 1) if menu.type(i) == "checkbutton"]
        ticked = {menu.entrycget(i, "label"): self.root.getboolean(self.root.getvar(str(menu.entrycget(i, "variable")))) for i in entries}
        self.assertEqual(
            ticked, {"Seller": True, "Category": False, "Type": True, "Engines": True, "Downloaded": True}
        )

    def _on_row(self, app, asset_id):
        """Point at the item's row: the hidden test window has no layout for Tk to look up."""
        row = app.row_ids[asset_id]
        return mock.patch.multiple(
            app.tree, identify_region=mock.Mock(return_value="cell"), identify_row=mock.Mock(return_value=row)
        )

    def test_double_clicking_a_row_opens_its_page(self):
        app = self._signed_in_app()
        browser = self._patch(gui.webbrowser, "open")

        with self._on_row(app, "a1"):
            self.assertEqual(app._tree_double_clicked(mock.Mock(x=5, y=30)), "break")

        browser.assert_called_once_with(FLOW_GRAPH_PAGE)

    def test_row_menu_opens_the_clicked_page_and_selects_its_row(self):
        app = self._signed_in_app()
        app.tree.selection_set(app.row_ids["a2"])
        browser = self._patch(gui.webbrowser, "open")
        popup = self._patch(app.row_menu, "tk_popup")

        with self._on_row(app, "a1"):
            self.assertEqual(app._show_row_menu(mock.Mock(x=5, y=30, x_root=10, y_root=20)), "break")

        popup.assert_called_once_with(10, 20)
        self.assertEqual(app.tree.selection(), (app.row_ids["a1"],))
        self.assertEqual(str(app.row_menu.entrycget(0, "state")), "normal")
        app.row_menu.invoke(0)
        browser.assert_called_once_with(FLOW_GRAPH_PAGE)

    def test_row_menu_greys_out_an_item_without_a_page(self):
        app = self._signed_in_app()
        browser = self._patch(gui.webbrowser, "open")
        self._patch(app.row_menu, "tk_popup")

        with self._on_row(app, "a2"):
            app._show_row_menu(mock.Mock(x=5, y=30, x_root=10, y_root=20))
            app._tree_double_clicked(mock.Mock(x=5, y=30))

        self.assertEqual(str(app.row_menu.entrycget(0, "state")), "disabled")
        browser.assert_not_called()

    def test_reset_forgets_widths(self):
        app = self._shown_app()
        app.settings.column_widths["seller"] = 333
        app._reset_widths()

        self.assertEqual(Settings.load(self.settings_path).column_widths, {})

    def test_tooltip_shows_only_cut_off_text(self):
        app = self._shown_app()
        row = app.tree.get_children()[0]
        x = int(app.tree.column("title", "width")) + 5  # Inside Seller.
        with mock.patch.object(app.tree, "identify_row", return_value=row), \
                mock.patch.object(app.tree, "identify_column", return_value="#2"):
            self.assertEqual(app._cell_tip_text(x, 5), "")
            app.tree.column("seller", width=20)
            self.assertEqual(app._cell_tip_text(x, 5), "Zeta Tools")

    def test_greyed_out_action_says_why(self):
        app = self._signed_in_app()
        self.assertEqual(app._action_blocker(), "Select an item in the list.")
        self._select(app, "Flow Graph")
        self.assertEqual(app._action_blocker(), "")
        app.folder_var.set("")
        self.assertEqual(app._action_blocker(), "Choose a folder to save to.")

    def test_greyed_out_action_asks_to_sign_in(self):
        app = self._app(FakeHttp(), MemoryStore())
        self.assertEqual(app._action_blocker(), "Sign in first.")
