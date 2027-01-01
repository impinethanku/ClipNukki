import ctypes
import io
import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from ctypes import wintypes
from unittest import mock

_data = tempfile.TemporaryDirectory()
os.environ["LOCALAPPDATA"] = _data.name  # 사용자의 진짜 설정과 모델 폴더를 쓰지 않는다

import numpy as np
import win32ui
from PIL import Image

import clipnukki as app


class ModelsTestCase(unittest.TestCase):
    """작은 가짜 모델이 든 옛 폴더와 새 폴더."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.old, self.new = os.path.join(tmp.name, "old"), os.path.join(tmp.name, "new")
        os.makedirs(self.old)
        os.makedirs(self.new)
        models = {}
        for key, data in (("lite", b"lite-model"), ("general", b"general-model")):
            self.write(self.old, key, data)
            models[key] = dict(app.MODELS[key], file=key, bytes=len(data),
                               md5=app.md5_of(os.path.join(self.old, key)))
        self.write(self.new, "lite", b"damaged")
        for patch in (mock.patch.dict(app.MODELS, models),
                      mock.patch.dict(app._verified_db(), clear=True), mock.patch.dict(app._download_error, clear=True),
                      mock.patch.dict(app.config, model_dir=self.old, model="lite", language="en"),
                      mock.patch.object(app, "save_config", lambda cfg: None),
                      mock.patch.object(app, "_save_verified", lambda: None), mock.patch.object(app, "log", lambda m: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, folder, name, data):
        with open(os.path.join(folder, name), "wb") as f:
            f.write(data)

    def files(self, folder):
        result = {}
        for name in os.listdir(folder):
            with open(os.path.join(folder, name), "rb") as f:
                result[name] = f.read()
        return result

    def locked(self, *paths):
        """이 파일들만 못 읽게 한다(백신이나 다른 프로그램이 잡고 있을 때)."""
        real = app.md5_of

        def md5_of(path):
            if path in paths:
                raise PermissionError("locked")
            return real(path)
        return mock.patch.object(app, "md5_of", md5_of)

    def serve(self, data, length=None):
        response = mock.MagicMock(length=len(data) if length is None else length)
        response.__enter__.return_value = response
        response.read = io.BytesIO(data).read
        return mock.patch.object(app, "open_url", return_value=response)


class MoveModelsTest(ModelsTestCase):
    """모델 폴더 옮기기: 어느 단계에서 실패해도 양쪽의 기존 파일이 남아야 한다."""

    def assert_untouched(self):
        self.assertEqual(self.files(self.old), {"lite": b"lite-model", "general": b"general-model"})
        self.assertEqual(self.files(self.new), {"lite": b"damaged"})

    def test_move(self):
        app.finish_move(app.move_models(self.old, self.new))
        self.assertEqual(self.files(self.old), {})
        self.assertEqual(self.files(self.new), {"lite": b"lite-model", "general": b"general-model", "lite.1.old": b"damaged"})

    def test_not_enough_space(self):
        with mock.patch.object(app.shutil, "disk_usage", return_value=mock.Mock(free=0)):
            with self.assertRaises(app.MoveError):
                app.move_models(self.old, self.new)
        self.assert_untouched()

    def test_second_copy_fails(self):
        real = app.shutil.copyfile

        def copy(src, dst):
            if src.endswith("general"):
                raise OSError("boom")
            return real(src, dst)

        with mock.patch.object(app.shutil, "copyfile", copy):
            with self.assertRaises(app.MoveError):
                app.move_models(self.old, self.new)
        self.assert_untouched()

    def test_settings_save_fails(self):
        app.undo_move(app.move_models(self.old, self.new))
        self.assert_untouched()

    def test_backup_rename_fails(self):
        real = app.os.replace

        def replace(src, dst):
            if dst.endswith(".old"):
                raise PermissionError("locked")
            return real(src, dst)

        with mock.patch.object(app.os, "replace", replace):
            with self.assertRaises(app.MoveError):
                app.move_models(self.old, self.new)
        self.assert_untouched()

    def test_copy_disappears_before_undo(self):
        plan = app.move_models(self.old, self.new)
        os.remove(os.path.join(self.new, "lite"))
        app.undo_move(plan)
        self.assert_untouched()

    def test_copy_damaged_before_finish(self):
        plan = app.move_models(self.old, self.new)
        self.write(self.new, "lite", b"broken!")
        app.finish_move(plan)
        self.assertEqual(self.files(self.old), {"lite": b"lite-model"})
        self.assertIn(b"damaged", self.files(self.new).values())

    def test_unreadable_file_stops_the_move(self):
        self.write(self.new, "lite", b"Lite-Model")  # 크기가 같아 해시까지 봐야 하는 파일
        for path in (os.path.join(self.old, "general"), os.path.join(self.new, "lite")):
            app._verified_db().clear()
            with self.subTest(path), self.locked(path), self.assertRaises(app.MoveError):
                app.move_models(self.old, self.new)
            self.assertEqual(self.files(self.old), {"lite": b"lite-model", "general": b"general-model"})
            self.assertEqual(self.files(self.new), {"lite": b"Lite-Model"})

    def test_choosing_a_folder_in_settings(self):
        window = app.SettingsWindow.__new__(app.SettingsWindow)
        window.hwnd, window.tray = 0, mock.Mock()
        window.tray.set_model_dir = lambda path: app.update_config(model_dir=path)
        window.say, window.message = mock.Mock(), mock.Mock(return_value=app.win32con.IDYES)
        new = os.path.join(self.new, "새 모델 폴더")
        os.makedirs(new)
        pidl = app.shell.SHILCreateFromPath(new, 0)[0]
        self.addCleanup(app._moving.clear)
        with mock.patch.object(app.shell, "SHBrowseForFolder", return_value=(pidl, "", 0)), \
                mock.patch.object(app.threading, "Thread", RunNow):
            window.change_folder()
        window.say.assert_called_with(app.tr("n_folder"))
        self.assertEqual(self.files(new), {"lite": b"lite-model", "general": b"general-model"})
        self.assertTrue(os.path.samefile(app.models_dir(), new))


class RunNow:
    def __init__(self, target, daemon=None):
        self.start = target


class ModelFileTest(ModelsTestCase):
    def download(self):
        return app.download_model("lite", lambda text: None)

    def settings_text(self):
        window = app.SettingsWindow.__new__(app.SettingsWindow)
        return window.status_text("lite", *app.model_status("lite"))[0]

    def test_settings_say_when_the_model_cannot_be_read(self):
        unread, ready = (app.tr(text, model="Standard") for text in ("s_fail_read", "s_ready"))
        path = os.path.join(self.old, "lite")

        def cannot_open(name, *args, **options):
            if name == path:
                raise PermissionError("locked")
            return open(name, *args, **options)
        locked = mock.patch.object(app, "open", cannot_open, create=True)

        with mock.patch.object(app, "_stat_key", side_effect=PermissionError("locked")):  # 상태도 못 읽을 때
            self.assertEqual(self.settings_text(), unread)
        self.assertEqual(self.settings_text(), ready)

        with locked:  # 처음 쓸 때 해시를 재다가
            with self.assertRaises(app.DownloadError) as caught:
                self.download()
            self.assertEqual((str(caught.exception), self.settings_text()), (unread, unread))
        self.assertEqual(self.settings_text(), ready)

        self.download()  # 검사 기록이 있는 파일을 불러오다가
        tray = app.Tray.__new__(app.Tray)
        tray.set_tip = mock.Mock()

        def lock_and_fail(*args, **options):
            locked.start()
            self.addCleanup(locked.stop)
            raise RuntimeError("load failed")
        onnxruntime = mock.Mock()
        onnxruntime.InferenceSession.side_effect = lock_and_fail
        with mock.patch.dict("sys.modules", onnxruntime=onnxruntime), mock.patch.object(app, "_session", None):
            with self.assertRaises(app.DownloadError) as caught:
                app.get_session(lambda text: None)
        self.assertEqual(str(caught.exception), unread)
        for _ in range(2):
            self.assertEqual(self.settings_text(), unread)
            self.write(self.old, "lite", b"lite")  # 못 읽는 사이에 파일이 바뀌거나 없어지면 그것을 말한다
            self.assertEqual(self.settings_text(), app.tr("s_damaged", model="Standard"))
            os.remove(path)
            self.assertEqual(self.settings_text(), app.tr("s_missing", model="Standard"))
            self.write(self.old, "lite", b"lite-model")
            tray.download_job("lite")  # 아직 잠겨 있는데 "다시 받기"를 누르면
            self.assertEqual(tray.set_tip.call_args[1]["balloon"], unread)
        locked.stop()
        self.assertEqual(self.settings_text(), ready)
        tray.download_job("lite")
        self.assertEqual(tray.set_tip.call_args[1]["balloon"], app.tr("set_dl_done", model=app.tr("lite")))

    def test_engine_telemetry_is_off_before_the_model_loads(self):
        self.write(self.old, "lite", b"lite-model")
        for error in (None, RuntimeError("no telemetry switch")):  # 못 꺼도 배경 지우기는 된다
            onnxruntime = mock.Mock()
            onnxruntime.disable_telemetry_events.side_effect = error
            with mock.patch.dict("sys.modules", onnxruntime=onnxruntime), mock.patch.object(app, "_session", None):
                self.assertIs(app.get_session(lambda text: None), onnxruntime.InferenceSession.return_value)
            calls = [name for name, _, _ in onnxruntime.mock_calls]
            self.assertLess(calls.index("disable_telemetry_events"), calls.index("InferenceSession"))

    def test_damaged_file_that_cannot_be_set_aside(self):
        path = os.path.join(self.old, "lite")
        damaged, unread, missing, ready = (app.tr(text, model="Standard", size=app.model_size("lite"))
                                           for text in ("s_damaged", "s_fail_read", "s_missing", "s_ready"))
        tray = app.Tray.__new__(app.Tray)
        for data in (b"short", b"LITE-MODEL"):  # 크기가 다른 파일, 크기는 같고 내용이 다른 파일
            for good, text in ((None, missing), (b"lite-model", ready)):
                with self.subTest(data, good=good):
                    self.write(self.old, "lite", data)
                    tray.set_tip = mock.Mock()
                    with mock.patch.object(app.os, "replace", side_effect=PermissionError("locked")):
                        tray.download_job("lite")
                    self.assertEqual((tray.set_tip.call_args[1]["balloon"], self.settings_text()), (unread, unread))
                    self.assertEqual(self.files(self.old)["lite"], data)
                    os.remove(path)
                    if good:
                        self.write(self.old, "lite", good)
                    self.assertEqual(self.settings_text(), text)
                    self.write(self.old, "lite", b"short")  # 풀린 뒤 다시 손상되면 지난 실패를 말하지 않는다
                    self.assertEqual(self.settings_text(), damaged)

    def test_settings_open_only_the_chosen_model_once(self):
        window = app.SettingsWindow.__new__(app.SettingsWindow)
        window.radio = {"lite": 1, "general": 2}
        for hwnd, name in enumerate(("status", "get", "progress", "lowmem", "advanced", "folder", "reset", "change",
                                     "auto", "lang", "how2", "hotkey", "choose", "trim"), 5):
            setattr(window, name, hwnd)
        window.tray = mock.Mock(hotkey_on=False)
        window.colors, window.layout_key, window.place = {}, None, mock.Mock()
        opened, seen, locked, texts, real = [], [], [], {}, app._stat_key

        def opening(path, *args, **options):
            opened.append(os.path.basename(path))
            if locked:
                raise PermissionError("locked")
            return open(path, *args, **options)

        def stat(path):
            seen.append(os.path.basename(path))
            return real(path)
        with mock.patch.object(app, "win32gui") as gui, mock.patch.object(app, "open", opening, create=True), \
                mock.patch.object(app, "_stat_key", stat), mock.patch.object(app, "autostart_enabled", return_value=False):
            gui.GetWindowText.side_effect = texts.get
            gui.SetWindowText.side_effect = texts.__setitem__
            for key, other in (("lite", "general"), ("general", "lite")):
                for state in ("st_have", "st_unread"):
                    with self.subTest(key, state=state), mock.patch.dict(app.config, model=key):
                        opened.clear()
                        seen.clear()
                        locked[:] = [True] * (state == "st_unread")
                        window.refresh()
                        self.assertEqual((opened, sorted(seen)), ([key], ["general", "lite"]))
                        self.assertEqual(tuple(texts[window.radio[k]].split(", ")[-1] for k in (key, other)),
                                         (app.tr(state), app.tr("st_have")))

    def test_full_disk_mentions_kept_files(self):
        os.remove(os.path.join(self.old, "lite"))
        for name in ("mine.old", "lite.old", "lite.abcd_123.part.old", "lite.1.old", "general.abcd_123.old"):
            kept = name in ("lite.1.old", "general.abcd_123.old")
            self.write(self.old, name, b"x")
            for language in ("en", "ko"):
                full = mock.patch.object(app.shutil, "disk_usage", return_value=mock.Mock(free=0))
                writing = mock.patch.object(app, "open_url", side_effect=OSError(28, "No space left on device"))
                for failure in (full, writing):
                    with self.subTest(name, language=language), mock.patch.dict(app.config, language=language), failure, \
                            self.assertRaises(app.DownloadError) as caught:
                        self.download()
                    with mock.patch.dict(app.config, language=language):
                        for text in (str(caught.exception), self.settings_text()):
                            left = {"en": "old model files (.old) this app left", "ko": "ClipNukki가 남긴 옛 모델 파일(.old)은 필요 없으면"}[language]
                            self.assertEqual((left in text, ".old" in text), (kept, kept), text)
            self.assertIn(name, self.files(self.old))
            os.remove(os.path.join(self.old, name))

    def start_app(self):
        """main()을 진짜 Tray로 돌린다. 창과 아이콘은 가짜고 메시지 루프는 바로 끝난다. 남아서 도는 스레드를 돌려준다."""
        windll = mock.MagicMock()
        windll.user32.GetMessageW.return_value = 0
        self.balloons = []

        def notify(message, data):
            if len(data) > 6:
                self.balloons.append(data[6])
        self.gui = {name: mock.Mock(return_value=1) for name in (
            "WNDCLASS", "RegisterClass", "RegisterWindowMessage", "CreateWindow", "LoadImage")}
        self.gui["WNDCLASS"].return_value = self.window_class = mock.Mock()
        # 치우는 스레드가 나중에 알림을 띄울 수 있어 시험이 끝날 때까지 가짜로 둔다
        for patch in (mock.patch.multiple(app.win32gui, Shell_NotifyIcon=notify, **self.gui),
                      mock.patch.object(app, "windll", windll), mock.patch.object(app, "CONFIG", __file__),
                      mock.patch.object(app, "repair_autostart"), mock.patch.object(app.win32event, "CreateMutex"),
                      mock.patch.object(app.win32api, "GetLastError", return_value=0)):
            patch.start()
            self.addCleanup(patch.stop)
        before = set(threading.enumerate())
        app.main()
        self.assertTrue(windll.user32.GetMessageW.called)
        return set(threading.enumerate()) - before

    def test_icon_does_not_wait_for_a_slow_model_folder(self):
        part = "lite.abcd_123.part"
        self.write(self.old, part, b"li")
        os.remove(os.path.join(self.old, "lite"))
        release, waited = threading.Event(), []

        def slow(real):
            def call(path):
                if str(path).startswith(self.old):
                    waited.append(threading.current_thread() is threading.main_thread())
                    if not waited[-1]:
                        release.wait(5)
                return real(path)
            return call
        with mock.patch.object(app.os, "listdir", slow(os.listdir)), \
                mock.patch.object(app.os.path, "exists", slow(os.path.exists)):
            running = self.start_app()
            self.assertEqual(len(running), 1)  # 폴더를 기다리는 동안에도 메시지 루프까지 왔다
            release.set()
            for thread in running:
                thread.join(10)
        self.assertEqual(set(waited), {False})  # 창 메시지를 받는 스레드는 모델 폴더를 보지 않는다
        self.assertNotIn(part, self.files(self.old))

    def test_welcome_only_when_the_model_will_be_downloaded(self):
        def start():
            for thread in self.start_app():
                thread.join(10)
            return self.balloons
        welcome = app.tr("welcome", model=app.tr("lite"), size=app.model_size("lite"))
        self.assertEqual(start(), [])
        os.replace(os.path.join(self.old, "lite"), os.path.join(self.old, "lite.abcd_123.part.old"))
        self.assertEqual(start(), [])  # 남은 파일에서 모델을 되살린다
        self.assertEqual(self.files(self.old), {"lite": b"lite-model", "general": b"general-model"})
        os.remove(os.path.join(self.old, "lite"))
        with app._busy:  # 치우는 동안 벌써 누끼나 받기를 시작했다
            self.assertEqual(start(), [])
        self.assertEqual(start(), [welcome])
        with mock.patch.object(app.SettingsWindow, "show") as show:
            self.window_class.lpfnWndProc[app.WM_TRAY](1, 0, 0, app.NIN_BALLOONUSERCLICK)
        show.assert_called_once()

    def test_cleaning_waits_for_files_in_use(self):
        left = "lite.abcd_123.part"
        started = []

        def start():
            started.extend(self.start_app())
            time.sleep(0.05)

        def finish():
            self.assertEqual(len(started), 1)
            started.pop().join(10)
            self.assertNotIn(left, os.listdir(self.old))

        self.write(self.old, left, b"li")
        os.remove(os.path.join(self.old, "lite"))
        with self.serve(b"lite-model") as opened:  # 받는 중에 앱의 치우기가 시작된다
            read = opened.return_value.read

            def reading(size):
                if not started:
                    start()
                    self.assertEqual(sum(n.endswith(".part") for n in os.listdir(self.old)), 2)
                return read(size)
            opened.return_value.read = reading
            self.download()
        finish()
        self.assertEqual(self.files(self.old), {"lite": b"lite-model", "general": b"general-model"})

        self.write(self.old, left, b"li")
        real = app.shutil.copyfile

        def copying(src, dst):
            if not started:
                start()
                self.assertIn(left, os.listdir(self.old))
            return real(src, dst)
        window = app.SettingsWindow.__new__(app.SettingsWindow)
        window.hwnd, window.tray, window.say = 0, mock.Mock(), mock.Mock()
        window.tray.set_model_dir = lambda path: app.update_config(model_dir=self.old)
        window.message = mock.Mock(return_value=app.win32con.IDYES)
        self.addCleanup(app._moving.clear)
        real_thread = threading.Thread
        choose = mock.patch.object(app, "DEFAULT_MODELS_DIR", self.new)

        def thread(target, daemon=None):
            return RunNow(target) if target.__name__ == "work" else real_thread(target=target, daemon=daemon)
        with choose, mock.patch.object(app.shutil, "copyfile", copying), mock.patch.object(app.threading, "Thread", thread):
            window.change_folder(default=True)
        window.say.assert_called_with(app.tr("n_folder"))
        finish()

    def test_model_that_cannot_be_read_is_never_removed(self):
        path = os.path.join(self.old, "lite")
        offline = mock.patch.object(app, "open_url", side_effect=urllib.error.URLError("offline"))
        with offline, self.locked(path), self.assertRaises(app.DownloadError):
            self.download()
        self.assertIn("lite", self.files(self.old))

        real, reads = app.md5_of, []

        def fails_once(path):
            reads.append(path)
            if len(reads) == 1:
                raise PermissionError("locked")
            return real(path)
        with offline, mock.patch.object(app, "md5_of", fails_once), self.assertRaises(app.DownloadError) as caught:
            self.download()
        self.assertEqual(self.files(self.old), {"lite": b"lite-model", "general": b"general-model"})
        self.assertEqual(caught.exception.kind, "read")
        self.assertEqual(self.download(), path)

    def test_model_whose_state_cannot_be_read_is_not_replaced(self):
        with mock.patch.object(app, "_stat_key", side_effect=PermissionError("locked")), self.serve(b"lite-model"):
            self.assertEqual(app.model_status("lite"), ("unread", 0))
            with self.assertRaises(app.DownloadError):
                self.download()
        self.assertEqual(self.files(self.old), {"lite": b"lite-model", "general": b"general-model"})

    def test_different_file_with_the_same_name_is_kept(self):
        self.write(self.old, "lite", b"my-own-one")
        with self.serve(b"lite-model"):
            self.download()
        self.assertEqual(self.files(self.old), {"lite": b"lite-model", "lite.1.old": b"my-own-one", "general": b"general-model"})
        self.write(self.old, "lite", b"another")
        with self.serve(b"lite-model"), mock.patch.object(app.os, "replace", side_effect=PermissionError("locked")), \
                self.assertRaises(app.DownloadError):
            self.download()
        self.assertEqual(self.files(self.old)["lite"], b"another")

    def test_server_problems_are_not_called_network_problems(self):
        os.remove(os.path.join(self.old, "lite"))
        cases = {"server": mock.patch.object(app, "open_url", side_effect=urllib.error.HTTPError("", 404, "Not Found", None, None)),
                 "net": self.serve(b"lite", length=10),
                 "bad": self.serve(b"new-longer-model"),
                 "bad ": self.serve(b"LITE-MODEL")}
        for kind, server in cases.items():
            with self.subTest(kind), server, self.assertRaises(app.DownloadError) as caught:
                self.download()
            self.assertEqual(caught.exception.kind, kind.strip())
            self.assertEqual("Internet" in str(caught.exception), kind == "net")
            window = app.SettingsWindow.__new__(app.SettingsWindow)
            self.assertEqual("Internet" in window.status_text("lite", *app.model_status("lite"))[0], kind == "net")
            self.assertEqual(self.files(self.old), {"general": b"general-model"})

    def test_leftovers(self):
        model, other = b"lite-model", b"my-own-one"
        part, backup = "lite.abcd_123.part", "lite.abcd_123.part.old"
        for before, after in (
                ({"lite": model, part: b"li", "lite.part": b"x", "note.abcd_123.part": b"x"},
                 {"lite": model, "lite.part": b"x", "note.abcd_123.part": b"x"}),
                ({backup: model}, {"lite": model}),
                ({"lite": other, backup: model}, {"lite": model, "lite.1.old": other}),
                ({"lite": model, backup: model}, {"lite": model}),
                ({"lite": model, backup: other}, {"lite": model, "lite.abcd_123.old": other})):
            with self.subTest(before):
                app._verified_db().clear()
                for name in self.files(self.old):
                    os.remove(os.path.join(self.old, name))
                for name, data in before.items():
                    self.write(self.old, name, data)
                self.write(self.new, part, b"li")
                app.clean_leftovers()
                self.assertEqual(self.files(self.old), after)
                self.assertIn(part, self.files(self.new))

        self.write(self.old, backup, model)
        for path in (os.path.join(self.old, backup), os.path.join(self.old, "lite")):
            app._verified_db().clear()
            with self.locked(path):
                app.clean_leftovers()
            self.assertIn(backup, self.files(self.old))

    def test_broken_check_record_heals(self):
        record = os.path.join(self.new, "record.json")
        path = os.path.join(self.old, "lite")
        for data in ([1], {os.path.normcase(path): 3}, {os.path.normcase(path): {"ok": "yes", "stat": app._stat_key(path)}}):
            with self.subTest(data), open(record, "w", encoding="utf-8") as f:
                json.dump(data, f)
            with mock.patch.object(app, "VERIFIED", record), mock.patch.object(app, "_verified", None):
                self.assertEqual(app.quick_check("lite", path), "unknown")
                self.assertEqual(self.download(), path)
                self.assertEqual(app.quick_check("lite", path), "ok")

    def test_idle_model_is_unloaded_during_a_download(self):
        with mock.patch.object(app, "_session", object()), app._busy:
            app.unload_session()
            self.assertIsNone(app._session)


class FakeClipboard:
    """app.wcb 대신 쓴다. 실제 클립보드는 건드리지 않는다."""

    def __init__(self, formats):
        self.formats, self.sequence, self.owner, self.is_open = dict(formats), 7, 100, False
        self.failing = ()  # 있다고는 나오지만 가져오지 못하는 형식
        self.refusing = ()  # 넣지 못하는 형식
        self.opening = lambda: None  # 클립보드를 열기 직전에 일어나는 일

    def OpenClipboard(self, hwnd):
        self.opening()
        self.is_open, self.opener = True, hwnd

    def CloseClipboard(self):
        self.is_open = False

    def IsClipboardFormatAvailable(self, fmt):
        return fmt in self.formats

    def GetClipboardData(self, fmt):
        if not self.is_open or fmt not in self.formats or fmt in self.failing:
            raise app.pywintypes.error(0, "GetClipboardData", "")
        return self.formats[fmt]

    def SetClipboardData(self, fmt, data):
        if fmt in self.refusing:
            raise app.pywintypes.error(0, "SetClipboardData", "")
        self.formats[fmt] = data
        self.sequence += 1

    def EmptyClipboard(self):
        self.formats.clear()
        self.sequence += 1
        self.owner = self.opener

    def user_copies(self, formats):
        self.formats, self.owner = dict(formats), 100
        self.sequence += 1

    def EnumClipboardFormats(self, fmt):
        formats = [0, *self.formats, 0]
        return formats[formats.index(fmt) + 1]

    def GetClipboardSequenceNumber(self):
        return self.sequence

    def GetClipboardOwner(self):
        if self.owner is None:  # pywin32는 주인이 없으면 예외를 낸다
            raise app.pywintypes.error(0, "GetClipboardOwner", "")
        return self.owner


def png(img, **options):
    buf = io.BytesIO()
    img.save(buf, "PNG", **options)
    return buf.getvalue()


class ClipboardTest(unittest.TestCase):
    DIB, DIBV5, FILES = app.win32con.CF_DIB, app.win32con.CF_DIBV5, app.win32con.CF_HDROP

    def setUp(self):
        self.during, self.mask = lambda: None, None

        def predict(session, img):
            self.seen = img.copy()
            self.during()
            return self.mask or Image.new("L", img.size, 200)
        for patch in (mock.patch.dict(app.config, language="en"), mock.patch.object(app, "log", lambda m: None),
                      mock.patch.object(app, "get_session", lambda progress: None),
                      mock.patch.object(app, "predict_mask", predict), mock.patch.object(app, "_original", None)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_on(self, formats, failing=()):
        self.seen = None
        self.clipboard = FakeClipboard(formats)
        self.clipboard.failing = failing
        with mock.patch.object(app, "wcb", self.clipboard):
            return app.process_clipboard(0)

    def result(self):
        return Image.open(io.BytesIO(self.clipboard.formats[app.PNG_FORMAT]))

    def test_empty_alpha_channel_means_opaque(self):
        img = Image.new("RGBA", (20, 10), (10, 20, 30, 0))
        ok, _ = self.run_on({self.DIBV5: app.dibv5_bytes(img)})
        self.assertTrue(ok)
        self.assertEqual(self.result().getpixel((0, 0)), (10, 20, 30, 200))

    def test_mostly_transparent_image_leaves_the_clipboard_alone(self):
        img = Image.new("RGBA", (20, 10), (10, 20, 30, 255))
        img.paste((0, 0, 0, 0), (0, 0, 2, 10))
        formats = {app.PNG_FORMAT: png(img), 13: b"text", self.FILES: ("a.png",)}
        self.assertEqual(self.run_on(formats), (True, app.tr("skipped")))
        self.assertEqual((self.clipboard.formats, self.clipboard.sequence), (formats, 7))
        img.paste((10, 20, 30, 255), (1, 0, 2, 10))  # 5%는 넘지 않으면 배경을 지운다
        self.run_on({app.PNG_FORMAT: png(img)})
        self.assertIsNotNone(self.seen)

    def cut(self, mask, trim=True):
        """predict_mask가 이 마스크를 낼 때의 결과 그림."""
        self.mask = mask
        img = Image.effect_noise(mask.size, 90).convert("RGB")
        with mock.patch.dict(app.config, {"trim": True} if trim else {}):
            self.assertTrue(self.run_on({app.PNG_FORMAT: png(img)})[0])
        out = self.result()
        self.assertEqual(self.clipboard.formats[self.DIBV5], app.dibv5_bytes(out))
        img.putalpha(mask)
        return img, out

    def test_empty_space_is_cut_only_when_chosen(self):
        mask = Image.new("L", (90, 60))
        mask.paste(255, (30, 20, 50, 45))
        mask.putpixel((2, 3), 4)  # 눈에 안 보이는 얼룩
        whole, out = self.cut(mask, trim=False)
        self.assertEqual((out.size, out.tobytes()), (whole.size, whole.tobytes()))
        whole, out = self.cut(mask)
        self.assertEqual(out.tobytes(), whole.crop((30, 20, 50, 45)).tobytes())
        for level in (0, 4):  # 남길 것이 하나도 없으면 자르지 않는다
            whole, out = self.cut(Image.new("L", (9, 6), level))
            self.assertEqual((out.size, out.tobytes()), (whole.size, whole.tobytes()))

    def test_cutting_keeps_thin_hair_and_soft_shadows(self):
        y, x = np.mgrid[:200, :300]
        shadow = 90 * np.exp(-(((x - 150) / 45) ** 2 + ((y - 150) / 12) ** 2))
        body = 255.0 * ((abs(x - 150) < 30) & (abs(y - 100) < 45))
        hair = np.zeros((200, 300))
        hair[20:60, 150] = np.linspace(12, 200, 40)  # 끝으로 갈수록 옅어지는 한 픽셀 굵기
        mask = np.maximum(np.maximum(shadow, body), hair).round().astype("uint8")
        whole, out = self.cut(Image.fromarray(mask))
        self.assertLess(out.width * out.height, whole.width * whole.height)
        kept = Image.new("RGBA", whole.size)
        columns, rows = np.nonzero(mask.max(0) >= 5)[0], np.nonzero(mask.max(1) >= 5)[0]
        kept.paste(out, (columns[0], rows[0]))
        self.assertEqual(rows[0], 20)  # 머리카락 끝이 남았다
        for back in (0, 255):  # 검은 바탕과 흰 바탕 어디에 놓아도 차이가 2%를 넘지 않는다
            a, b = (np.asarray(Image.alpha_composite(Image.new("RGBA", whole.size, (back,) * 3 + (255,)), image)).astype(int)
                    for image in (whole, kept))
            self.assertLessEqual(abs(a - b).max(), 5)

    def tray(self):
        """가짜 클립보드를 쓰는 트레이. menu()는 "원본 다시 복사"가 눌리는지, balloons는 뜬 알림이다."""
        tray, self.balloons = app.Tray.__new__(app.Tray), []
        tray.hwnd, tray.tip_lock = 0, threading.RLock()
        tray.set_tip = lambda tip, balloon=None, **options: balloon and self.balloons.append(balloon) or True
        for patch in (mock.patch.object(app, "wcb", self.clipboard), mock.patch.object(app, "schedule_unload"),
                      mock.patch.object(app, "load_icon", return_value=0), mock.patch.object(app.threading, "Timer")):
            patch.start()
            self.addCleanup(patch.stop)
        return tray

    def menu(self, tray):
        names = ("CreatePopupMenu", "GetCursorPos", "SetForegroundWindow", "TrackPopupMenu", "PostMessage", "DestroyMenu",
                 "SetMenuDefaultItem")
        with mock.patch.multiple(app.win32gui, **{name: mock.MagicMock() for name in names}, AppendMenu=mock.DEFAULT) as gui:
            tray.on_tray(0, 0, 0, app.win32con.WM_RBUTTONUP)
        flag, = (call[0][1] for call in gui["AppendMenu"].call_args_list if call[0][2] == app.ID_ORIGINAL)
        return not flag & app.win32con.MF_GRAYED

    def test_original_can_be_copied_again(self):
        picture = png(Image.new("RGB", (6, 4), (1, 2, 3)))
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "a.png")
            with open(path, "wb") as f:
                f.write(picture)
            files, shell = {self.FILES: app.dropfiles_bytes((path,))}, {0xC123: b"Shell IDList Array"}
            for formats, back, text, dropped in (
                    ({app.PNG_FORMAT: picture}, {app.PNG_FORMAT: picture}, "original_done", False),
                    ({app.PNG_FORMAT: picture, 13: b"text"}, {app.PNG_FORMAT: picture, 13: b"text"}, "original_done", False),
                    ({app.PNG_FORMAT: picture, **shell}, {app.PNG_FORMAT: picture}, "original_done", True),
                    ({self.FILES: (path,), **shell}, files, "original_files", False),  # 탐색기에서 복사한 파일
                    ({self.FILES: (path,), 13: b"text"}, {**files, 13: b"text"}, "original_files", False)):
                with self.subTest(list(formats)):
                    self.assertTrue(self.run_on(formats)[0])
                    tray = self.tray()
                    self.assertTrue(self.menu(tray))
                    with app._busy, mock.patch.object(app, "_job", "busy_run"):  # 누끼를 따는 동안
                        self.assertFalse(self.menu(tray))
                        tray.restore_original()
                        self.assertEqual(self.balloons.pop(), app.tr("busy_run"))
                        self.assertNotEqual(self.clipboard.formats, back)
                    tray.on_command(0, 0, app.ID_ORIGINAL, 0)
                    self.assertEqual(self.clipboard.formats, back)
                    self.assertEqual(self.balloons, [app.tr(text) + app.tr("clip_other_formats") * dropped])
                    self.assertFalse(self.menu(tray))
                    if self.FILES in back:
                        self.clipboard.formats[self.FILES] = (path,)  # Windows는 바이트를 파일 목록으로 돌려준다
                    self.seen = None
                    self.assertTrue(app.process_clipboard(0)[0])  # 되돌린 원본으로 다시 누끼를 딴다
                    self.assertEqual((self.seen.size, self.seen.getpixel((0, 0))), ((6, 4), (1, 2, 3)))

    def test_original_is_dropped_when_something_else_is_copied(self):
        formats = {app.PNG_FORMAT: png(Image.new("RGB", (4, 4)))}
        self.run_on(formats)
        tray = self.tray()
        tray.on_clipboard(0, 0, 0, 0)  # 우리가 결과를 넣은 알림
        self.assertIsNotNone(app._original)
        self.clipboard.user_copies({13: b"new"})
        tray.on_clipboard(0, 0, 0, 0)
        self.assertIsNone(app._original)
        self.assertFalse(self.menu(tray))
        tray.restore_original()  # 메뉴를 연 사이에 복사했다
        self.assertEqual((self.clipboard.formats, self.balloons), ({13: b"new"}, [app.tr("original_changed")]))

        close = FakeClipboard.CloseClipboard

        def copied_right_after(clipboard):  # 결과를 넣고 번호를 읽기 전에 새로 복사했다
            close(clipboard)
            if clipboard.owner == 0:
                clipboard.user_copies({13: b"new"})
        with mock.patch.object(FakeClipboard, "CloseClipboard", copied_right_after):
            self.run_on(formats)
        self.assertIsNone(app._original)

        def emptied_right_after(clipboard):  # 그 틈에 다른 앱이 주인 없이 비웠다
            close(clipboard)
            if clipboard.owner == 0:
                clipboard.user_copies({})
                clipboard.owner = None
        with mock.patch.object(FakeClipboard, "CloseClipboard", emptied_right_after):
            ok, text = self.run_on(formats)
        self.assertEqual((ok, text, app._original), (True, app.tr("done"), None))

    def test_new_copy_just_before_restoring_is_kept(self):
        self.run_on({app.PNG_FORMAT: png(Image.new("RGB", (4, 4)))})
        tray = self.tray()
        self.clipboard.opening = lambda: self.clipboard.user_copies({13: b"new"})
        tray.restore_original()
        self.assertEqual((self.clipboard.formats, self.balloons), ({13: b"new"}, [app.tr("original_changed")]))

    def test_original_is_kept_only_after_a_result_and_until_it_is_back(self):
        picture = {app.PNG_FORMAT: png(Image.new("RGB", (4, 4)))}
        with mock.patch.object(FakeClipboard, "SetClipboardData", side_effect=app.pywintypes.error(0, "", "")):
            self.assertFalse(self.run_on(picture)[0])
        self.assertIsNone(app._original)
        self.run_on(picture)
        tray = self.tray()
        with self.cannot_write(original=(app.PNG_FORMAT,)):
            tray.restore_original()
        tray.restore_original()
        self.assertEqual(self.balloons, [app.tr("original_failed"), app.tr("original_done")])
        self.assertEqual(self.clipboard.formats, picture)

    def cannot_write(self, original=(), result=()):
        """되돌릴 때 원본의 이 형식들과, 다시 넣는 결과의 이 형식들을 넣지 못한다."""
        real, put = app.put_back, []

        def put_back(saved):
            self.clipboard.refusing = result if put else original
            put.append(saved)
            try:
                return real(saved)
            finally:
                self.clipboard.refusing = ()
        return mock.patch.object(app, "put_back", put_back)

    def test_text_copied_with_the_picture_comes_back_when_the_result_cannot_be_written(self):
        picture = png(Image.new("RGB", (4, 4)))
        # "기록에 남기지 말라"는 표시가 붙은 글자는 표시까지 돌아와야 한다
        marks = {app.wcb.RegisterClipboardFormat(name): b"\0\0\0\0" for name in (
            "ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory",
            "CanUploadToCloudClipboard")}
        for kept, dropped, note in (({}, {}, ""), (marks, {}, ""),
                                    ({}, {0xC123: b"<b>html</b>"}, app.tr("clip_other_formats"))):
            with self.subTest(marks=bool(kept), note=bool(note)):
                formats = {app.PNG_FORMAT: picture, 13: b"text", **kept}
                with self.cannot_write_result():
                    self.assertEqual(self.run_on({**formats, **dropped}), (False, app.tr("clip_restored") + note))
                self.assertEqual(self.clipboard.formats, formats)

    def cannot_write_result(self):
        """결과 세 형식은 못 넣고, 그 뒤에 원본을 되돌리는 것은 된다."""
        real, calls = FakeClipboard.SetClipboardData, []

        def put(clipboard, fmt, data):
            calls.append(fmt)
            if len(calls) <= 3:
                raise app.pywintypes.error(0, "SetClipboardData", "")
            real(clipboard, fmt, data)
        return mock.patch.object(FakeClipboard, "SetClipboardData", put)

    def test_failed_restore_says_what_is_left(self):
        image = Image.new("RGB", (4, 4), (1, 2, 3))
        original = {app.PNG_FORMAT: png(image), self.DIB: app.dib_bytes_on_white(image.convert("RGBA"))}
        both, every = tuple(original), (app.PNG_FORMAT, self.DIBV5, self.DIB)
        for refused, lost, text, again in ((both, (), "original_failed", "skipped_result"),
                                           (both, every[:1], "original_failed_partial", "skipped_result"),
                                           (both, every, "original_lost", "no_image"),
                                           (both[:1], (), "original_partial", None)):
            with self.subTest(text):
                self.run_on(original)
                tray, result = self.tray(), dict(self.clipboard.formats)
                with self.cannot_write(refused, lost):
                    tray.restore_original()
                left = {fmt: data for fmt, data in original.items() if fmt not in refused} or \
                    {fmt: data for fmt, data in result.items() if fmt not in lost}
                self.assertEqual((self.clipboard.formats, self.balloons), (left, [app.tr(text)]))
                if again:
                    self.assertEqual(app.process_clipboard(0)[1], app.tr(again))
                self.assertTrue(self.menu(tray))
                tray.restore_original()
                self.assertEqual((self.clipboard.formats, self.balloons[1:]), (original, [app.tr("original_done")]))
        self.run_on(original)
        tray = self.tray()
        with self.cannot_write(both[:1]):
            tray.restore_original()
        self.seen = None
        self.assertTrue(app.process_clipboard(0)[0])
        self.assertIsNotNone(self.seen)  # 원본의 일부라도 들어갔으면 결과가 아니므로 다시 딴다

    def test_original_that_was_not_fully_kept_is_called_partial(self):
        image = Image.new("RGB", (4, 4), (1, 2, 3))
        original = {app.PNG_FORMAT: png(image), self.DIB: app.dib_bytes_on_white(image.convert("RGBA"))}
        self.assertTrue(self.run_on(original, failing=(self.DIB,))[0])
        self.clipboard.failing = ()
        tray = self.tray()
        tray.restore_original()
        self.assertEqual(self.balloons, [app.tr("original_partial")])
        self.assertEqual(self.clipboard.formats, {app.PNG_FORMAT: original[app.PNG_FORMAT]})
        self.assertFalse(self.menu(tray))

    def test_our_result_is_not_cut_again(self):
        self.mask = Image.new("L", (100, 100))
        self.mask.paste(255, (20, 20, 80, 80))
        picture = {app.PNG_FORMAT: png(Image.new("RGB", (100, 100), (1, 2, 3)))}
        for trim in ({}, {"trim": True}):
            with self.subTest(trim), mock.patch.dict(app.config, trim):
                self.run_on(picture)
                self.assertEqual(self.result().size, (60, 60) if trim else (100, 100))
                tray, before, self.seen = self.tray(), dict(self.clipboard.formats), None
                self.assertEqual(app.process_clipboard(0), (True, app.tr("skipped_result")))
                self.assertEqual((self.seen, self.clipboard.formats), (None, before))
                tray.restore_original()
                self.assertEqual(self.clipboard.formats, picture)  # 처음 그림이 그대로 돌아온다
                self.assertTrue(app.process_clipboard(0)[0])
                self.assertIsNotNone(self.seen)
                self.seen = None
                self.clipboard.user_copies(picture)  # 새로 복사한 그림도 딴다
                app.process_clipboard(0)
                self.assertIsNotNone(self.seen)

    def test_done_notice_mentions_the_original_once(self):
        picture = {app.PNG_FORMAT: png(Image.new("RGB", (4, 4)))}
        self.clipboard = FakeClipboard({})
        tray, saved = self.tray(), []
        with mock.patch.object(app, "save_config", saved.append):
            for expected in (False, True, False):  # 그림이 없을 때, 처음 마쳤을 때, 그다음
                tray.run_job()
                self.assertEqual(self.balloons[-1].endswith(app.tr("original_tip")), expected)
                self.assertLess(len(self.balloons[-1]), 256)
                self.clipboard.user_copies(picture)
        self.assertEqual([cfg["original_tip"] for cfg in saved], [True])

    def test_done_notice_has_no_seconds_and_the_log_keeps_them(self):
        lines = []
        for language, notice in (("ko", "누끼 완료. 원하는 곳에 붙여넣으면 됩니다."), ("en", "Background removed. You can paste the result.")):
            with mock.patch.dict(app.config, language=language), mock.patch.object(app, "log", lines.append):
                self.assertEqual(self.run_on({app.PNG_FORMAT: png(Image.new("RGB", (4, 4)))}), (True, notice))
        self.assertEqual(len([line for line in lines if re.fullmatch(r"processed in \d+\.\ds \(ok\)", line)]), 2)

    def test_closing_the_source_app_is_not_a_new_copy(self):
        def close_app():
            self.clipboard.owner = 0
        self.during = close_app
        self.assertTrue(self.run_on({app.PNG_FORMAT: png(Image.new("RGB", (4, 4)))})[0])
        self.assertEqual(self.result().mode, "RGBA")

    def test_new_copy_is_kept(self):
        def copy_text():
            self.clipboard.user_copies({13: b"new"})
        self.during = copy_text
        self.assertEqual(self.run_on({app.PNG_FORMAT: png(Image.new("RGB", (4, 4)))}), (False, app.tr("clipboard_changed")))
        self.assertEqual(self.clipboard.formats, {13: b"new"})

    def test_falls_back_when_an_image_cannot_be_read(self):
        noise = Image.frombytes("RGB", (64, 64), bytes(i * 7919 % 251 for i in range(64 * 64 * 3)))
        good = png(noise)
        broken = good[:len(good) // 2]
        dib = app.dib_bytes_on_white(Image.new("RGBA", (5, 5), (1, 2, 3, 255)))
        for formats in ({app.PNG_FORMAT: broken, self.DIB: dib}, {self.DIBV5: b"", self.DIB: dib}):
            self.assertTrue(self.run_on(formats)[0])
            self.assertEqual(self.seen.size, (5, 5))
        with mock.patch.object(Image, "MAX_IMAGE_PIXELS", 1000):  # 64x64는 두 배를 넘어 거부된다
            self.assertTrue(self.run_on({app.PNG_FORMAT: good, self.DIB: dib})[0])
            self.assertEqual(self.seen.size, (5, 5))
        self.assertEqual(self.run_on({app.PNG_FORMAT: broken}), (False, app.tr("bad_image")))
        self.assertEqual(self.run_on({13: b"text"}), (False, app.tr("no_image")))
        with tempfile.TemporaryDirectory() as folder:
            paths = [os.path.join(folder, name) for name in ("note.txt", "broken.png", "good.png")]
            for path, data in zip(paths, (b"text", broken, good)):
                with open(path, "wb") as f:
                    f.write(data)
            self.assertTrue(self.run_on({self.FILES: paths})[0])
            self.assertEqual(self.seen.size, (64, 64))
            self.assertEqual(self.run_on({self.FILES: paths[:2]}), (False, app.tr("bad_image")))
            self.assertEqual(self.run_on({self.FILES: [folder, paths[0]]}), (False, app.tr("no_image")))

    def test_image_that_the_source_app_does_not_hand_over(self):
        formats = {app.PNG_FORMAT: png(Image.new("RGB", (4, 4))), self.DIB: app.dib_bytes_on_white(Image.new("RGBA", (5, 5)))}
        self.assertEqual(self.run_on(formats, failing=formats), (False, app.tr("bad_image")))
        self.assertTrue(self.run_on(formats, failing=(app.PNG_FORMAT,))[0])
        self.assertEqual(self.seen.size, (5, 5))

    def test_deep_gray_images_keep_their_brightness(self):
        ramp = np.tile(np.linspace(0, 1, 256), (4, 1))
        expected = np.tile(np.arange(256), (4, 1))
        for img in (Image.fromarray((ramp * 65535).round().astype("uint16")),
                    Image.fromarray((ramp * 65535).round().astype("int32")),
                    Image.fromarray((ramp * 255).round().astype("int32")),
                    Image.fromarray((ramp * (2 ** 31 - 1)).round().astype("int32")),
                    Image.fromarray(ramp.astype("float32")),
                    Image.fromarray((ramp * 65535).astype("float32"))):
            with self.subTest(img.mode):
                out, _ = app.remove_bg(img, lambda text: None)
                self.assertLessEqual(np.abs(np.asarray(out)[..., 0].astype(int) - expected).max(), 1)

    def test_float_images_slightly_over_one_are_not_black(self):
        ramp = np.tile(np.linspace(0, 1, 256), (4, 1))
        for top in (1.001, 1.5, 8):
            with self.subTest(top):
                out, _ = app.remove_bg(Image.fromarray((ramp * top).astype("float32")), lambda text: None)
                expected = np.clip(ramp * top, 0, 1) * 255
                self.assertLessEqual(np.abs(np.asarray(out)[..., 0] - expected).max(), 1)

    def test_only_rgb_profiles_are_kept(self):
        for mode, space, kept in (("CMYK", b"CMYK", False), ("L", b"GRAY", False), ("RGB", b"RGB ", True)):
            img = Image.new(mode, (4, 4))
            img.info["icc_profile"] = b"\0" * 16 + space + b"\0" * 108
            out, _ = app.remove_bg(img, lambda text: None)
            self.assertEqual("icc_profile" in Image.open(io.BytesIO(png(out))).info, kept, mode)


class CancelTest(ModelsTestCase):
    """받는 중 취소: 임시 파일이 남지 않고, 오류가 아니라 취소로 끝나고, 다시 받을 수 있다."""

    def setUp(self):
        super().setUp()
        os.remove(os.path.join(self.old, "lite"))
        self.addCleanup(app._cancel.clear)
        self.addCleanup(app._downloading.clear)

    def cancelled_while_reading(self):
        """첫 조각을 받는 순간 취소를 누른 서버."""
        server = self.serve(b"lite-model")
        opened = server.start()
        self.addCleanup(server.stop)
        read = opened.return_value.read

        def reading(size):
            app._cancel.set()
            return read(size)
        opened.return_value.read = reading
        return server

    def test_cancel_leaves_nothing_and_can_be_downloaded_again(self):
        self.cancelled_while_reading()
        with self.assertRaises(app.DownloadCancelled):
            app.download_model("lite", lambda text: None)
        self.assertEqual(self.files(self.old), {"general": b"general-model"})
        self.assertEqual((app.model_status("lite"), app._download_error, app._downloading), (("missing", 0), {}, {}))
        app._cancel.clear()
        with self.serve(b"lite-model"):
            app.download_model("lite", lambda text: None)
        self.assertEqual(self.files(self.old)["lite"], b"lite-model")

    def test_cancel_does_not_wait_for_a_stalled_connection(self):
        """서버가 아무것도 안 보내면 read가 돌아오지 않는다. 취소는 그래도 곧 끝나야 한다."""
        listener, sent, done = socket.create_server(("127.0.0.1", 0)), threading.Event(), threading.Event()
        self.addCleanup(listener.close)
        self.addCleanup(done.set)

        def server():
            with listener.accept()[0] as connection:
                connection.recv(4000)
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nlite")
                sent.set()
                done.wait(10)

        window = app.SettingsWindow.__new__(app.SettingsWindow)
        window.cancel_shown, window.refresh = True, mock.Mock()

        def cancel():
            sent.wait(10)
            time.sleep(.5)  # read가 나머지를 기다리는 중
            window.on_command(0, 0, window.ID_GET, 0)

        app._downloading["lite"] = 0
        for job in (server, cancel):
            threading.Thread(target=job, daemon=True).start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/model"
        began = time.monotonic()
        with mock.patch.dict(app.MODELS["lite"], url=url), self.assertRaises(app.DownloadCancelled):
            app.download_model("lite", lambda text: None)
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(self.files(self.old), {"general": b"general-model"})

    def test_any_error_after_cancel_still_ends_as_cancelled(self):
        def busy_server(request):
            app._cancel.set()
            raise app.urllib.error.HTTPError("u", 503, "busy", None, None)
        with mock.patch.object(app, "open_url", busy_server), self.assertRaises(app.DownloadCancelled):
            app.download_model("lite", lambda text: None)
        app._cancel.clear()
        self.cancelled_while_reading()
        with mock.patch.object(app.os, "remove", side_effect=PermissionError("held")), \
                self.assertRaises(app.DownloadCancelled):
            app.download_model("lite", lambda text: None)
        self.assertEqual(app._download_error, {})

    def test_cancel_ends_as_cancelled_not_as_an_error(self):
        tray = app.Tray.__new__(app.Tray)
        tray.hwnd, tray.tip_lock = 0, threading.RLock()
        tray.set_tip, tray.set_state = mock.Mock(), mock.Mock()
        self.cancelled_while_reading()

        def removal(hwnd, progress):
            app.download_model("lite", progress)
        app._cancel.set()  # 지난번에 누른 취소가 남아 있어도 새 일은 시작한다
        with mock.patch.object(app, "process_clipboard", removal), mock.patch.object(app, "schedule_unload"):
            tray.run_job()
        self.assertEqual(tray.set_tip.call_args, mock.call(app.tr("tip"), balloon=app.tr("cancelled")))
        tray.set_state.assert_called_with("idle")
        tray.download_job("lite")
        self.assertEqual(tray.set_tip.call_args, mock.call(app.tr("tip"), balloon=app.tr("cancelled")))
        with mock.patch.dict(app.config, language="ko"):
            self.assertIn("취소했습니다", app.tr("cancelled"))

    def test_settings_name_the_other_download_and_cancel_it(self):
        self.write(self.old, "lite", b"lite-model")
        os.remove(os.path.join(self.old, "general"))
        window = app.SettingsWindow.__new__(app.SettingsWindow)
        window.radio = {"lite": 1, "general": 2}
        for hwnd, name in enumerate(("status", "get", "progress", "lowmem", "advanced", "folder", "reset", "change",
                                     "auto", "lang", "how2", "hotkey", "choose", "trim"), 5):
            setattr(window, name, hwnd)
        window.hwnd, window.tray, window.clear = 99, mock.Mock(hotkey_on=False), 30
        window.colors, window.layout_key, window.place = {}, None, mock.Mock()
        texts, enabled, clock = {}, {}, [1000]
        self.addCleanup(lambda: app._busy.locked() and app._busy.release())  # 가짜 스레드라 받기가 안 푼다

        def press():
            down = mock.Mock(message=app.win32con.WM_LBUTTONDOWN, hWnd=window.get, time=clock[0])
            if not window.take_message(down):
                window.on_command(99, 0, window.ID_GET, 0)
        windll = mock.MagicMock()
        windll.user32.GetMessageTime.side_effect = lambda: clock[0]
        windll.user32.GetDoubleClickTime.return_value = 500
        with mock.patch.object(app, "win32gui") as gui, mock.patch.object(app, "autostart_enabled", return_value=False), \
                mock.patch.object(app, "total_memory_gb", return_value=64), mock.patch.object(app, "windll", windll), \
                mock.patch.object(app.threading, "Thread"):
            gui.GetWindowText.side_effect = lambda hwnd: texts.get(hwnd, "")
            gui.SetWindowText.side_effect = texts.__setitem__
            gui.EnableWindow.side_effect = enabled.__setitem__
            app._downloading["general"] = 41
            window.refresh()
            self.assertEqual(texts[window.status], app.tr("s_busy", model="High quality", percent=41,
                                                          size=app.model_size("general")))
            self.assertEqual((texts[window.get], enabled[window.get]), ("Cancel", True))
            hidden, progress_on = window.place.call_args[0]
            self.assertEqual(("action" in hidden, progress_on), (False, True))
            window.on_command(99, 0, window.ID_GET, 0)
            self.assertTrue(app._cancel.is_set())
            self.assertEqual((texts[window.get], enabled[window.get]), ("Cancelling…", False))
            app._downloading.clear()
            app._cancel.clear()
            with mock.patch.dict(app.config, model="general"):
                window.refresh()
                clock[0] += 1000
                press()  # 지금 내려받기
                self.assertEqual(texts[window.get], "Cancel")
                clock[0] += 100
                press()  # 더블클릭의 두 번째 누름
                self.assertFalse(app._cancel.is_set())
                clock[0] += 1000
                press()
                self.assertTrue(app._cancel.is_set())
                # 퍼센트만 바뀌면 글과 막대만 바꾼다
                window.place.reset_mock()
                app._downloading["lite"] = 7
                window.refresh()
                window.place.reset_mock()
                app._downloading["lite"] = 8
                window.refresh()
                window.place.assert_not_called()
                # "취소"를 더블클릭했는데 그사이 다 멈춰 "지금 내려받기"로 돌아와도 다시 받지 않는다
                clock[0] += 1000
                press()
                app._downloading.clear()
                window.refresh()
                window.start_download = mock.Mock()
                clock[0] += 100
                press()
                window.start_download.assert_not_called()


class SettingsLayoutTest(unittest.TestCase):
    """진짜 설정 창을 화면에 띄우지 않은 채 만들어 컨트롤의 자리와 글을 본다."""

    def setUp(self):
        real = app.win32gui.ShowWindow

        def show(hwnd, how):
            if app.win32gui.GetClassName(hwnd) != app.SettingsWindow.CLASS:  # 창 자체는 보이지 않게 둔다
                real(hwnd, how)
        for patch in (mock.patch.dict(app.config, {"language": "en", "model": "lite"}, clear=True),
                      mock.patch.object(app.win32gui, "ShowWindow", show), mock.patch.object(app, "to_front"),
                      mock.patch.object(app, "autostart_enabled", return_value=False),
                      mock.patch.object(app, "total_memory_gb", return_value=64),
                      mock.patch.object(app, "model_status", lambda k, read=True: ("have" if k == "lite" else "missing", 0)),
                      mock.patch.object(app.SettingsWindow, "expanded", False),
                      mock.patch.object(app.SettingsWindow, "current", None)):
            patch.start()
            self.addCleanup(patch.stop)

    def open(self):
        window = app.SettingsWindow(mock.Mock(hotkey_on="hotkey" in app.config))
        self.addCleanup(app.win32gui.DestroyWindow, window.hwnd)
        return window

    def texts(self, window):
        found = []
        app.win32gui.EnumChildWindows(window.hwnd, lambda hwnd, _: found.append(
            (app.win32gui.GetWindowText(hwnd), self.visible(hwnd))), None)
        return found

    def visible(self, hwnd):
        return bool(app.win32gui.GetWindowLong(hwnd, app.win32con.GWL_STYLE) & app.win32con.WS_VISIBLE)

    def rect(self, hwnd):
        return app.win32gui.GetWindowRect(hwnd)

    def test_one_line_per_model_and_one_line_for_language_and_advanced(self):
        window = self.open()
        shown = [text for text, visible in self.texts(window) if visible]
        self.assertIn("Standard: faster, good results, 214 MiB, downloaded", shown)
        self.assertIn("High quality: slower, best results, 928 MiB, not yet", shown)
        self.assertIn("Uses about 7 GB of memory", shown)
        for header in ("Speed", "Result", "Download", "Memory", "Status"):
            self.assertNotIn(header, shown)
        language, button = self.rect(window.lang), self.rect(window.advanced)
        self.assertLessEqual(abs((language[1] + language[3]) - (button[1] + button[3])), 2)
        self.assertGreater(button[0], language[2])
        self.assertEqual(any(text.startswith("©") for text in shown), False)
        for language in ("ko", "en"):
            with mock.patch.dict(app.config, language=language):
                window.refresh()
                self.assertFalse(any("·" in text for text, _ in self.texts(window)))
        with mock.patch.dict(app.config, language="ko"):
            window.refresh()
            self.assertIn("기본: 빠름, 보통 품질, 214 MiB, 내려받아 둠", [text for text, _ in self.texts(window)])
        window.refresh()
        window.on_command(window.hwnd, 0, window.ID_ADVANCED, 0)
        shown = [text for text, visible in self.texts(window) if visible]
        self.assertTrue(any(text.startswith("©") for text in shown))

    def grab(self, window, hwnd):
        """컨트롤이 그린 그림(검은 글자 자리를 재려고)."""
        left, top, right, bottom = self.rect(hwnd)
        dc = app.win32gui.GetDC(hwnd)
        source = win32ui.CreateDCFromHandle(dc)
        memory = source.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(source, right - left, bottom - top)
        memory.SelectObject(bitmap)
        app.win32gui.SendMessage(hwnd, app.win32con.WM_PRINTCLIENT, memory.GetSafeHdc(), app.win32con.PRF_CLIENT)
        image = Image.frombuffer("RGB", (right - left, bottom - top), bitmap.GetBitmapBits(True), "raw", "BGRX", 0, 1)
        image = image.convert("L")
        memory.DeleteDC()
        app.win32gui.ReleaseDC(hwnd, dc)
        return image

    def test_checks_are_drawn_with_text_level_with_the_box_and_notes_under_the_text(self):
        for language in ("ko", "en"):
            with self.subTest(language), mock.patch.dict(app.config, language=language), \
                    mock.patch.object(app, "draw_check", wraps=app.draw_check) as draw:
                window = self.open()
                indent = app.scale(16 + app.CHECK_INDENT) - app.scale(16)
                notes = []
                app.win32gui.EnumChildWindows(window.hwnd, lambda hwnd, _: notes.append(hwnd) if
                                              app.win32gui.GetWindowText(hwnd) == app.tr("trim_note") else None, None)
                self.assertEqual(self.rect(notes[0])[0], self.rect(window.trim)[0] + indent)
                if not ctypes.windll.uxtheme.IsAppThemed():
                    self.skipTest("테마가 없으면 단추가 NM_CUSTOMDRAW를 보내지 않아 Windows가 그린다")
                for control in (window.auto, window.trim, window.radio["lite"], window.radio["general"]):
                    draw.reset_mock()
                    image = self.grab(window, control)
                    draw.assert_called()  # Windows 기본 그림이 아니라 우리가 그렸다
                    background = image.getpixel((image.width - 1, 0))
                    box = image.crop((0, 0, indent - 2, image.height)).point(
                        lambda v: 255 if abs(v - background) > 20 else 0).getbbox()
                    ink = image.crop((indent - 1, 0, image.width, image.height)).point(
                        lambda v: 255 if v < 160 else 0)
                    rows = [sum(1 for x in range(ink.width) if ink.getpixel((x, y))) for y in range(ink.height)]
                    first = min(y for y, n in enumerate(rows) if n)
                    base = max(y for y, n in enumerate(rows) if n >= max(rows) * .35)  # 글자 몸통의 밑선
                    self.assertLessEqual(abs((first + base + 1) / 2 - (box[1] + box[3]) / 2), 1,
                                         app.win32gui.GetWindowText(control))

    def test_press_orders(self):
        """진짜 단추에 창 메시지를 보낸다. 눌림 하나는 한 번만 일하고, 자리에 새로 나타난 단추는 건드리지 않는다."""
        u, con = ctypes.windll.user32, app.win32con
        limit, log, msg = u.GetDoubleClickTime(), [], wintypes.MSG()
        kept = 6 << 8 | ord("N")
        status = lambda k, read=True: ("busy", 5) if k in app._downloading else \
            ("missing", 0) if k == "general" else ("have", 100)

        def pump():
            while u.PeekMessageW(ctypes.byref(msg), None, 0, 0, con.PM_REMOVE):
                if not window.take_message(msg) and not u.IsDialogMessageW(window.hwnd, ctypes.byref(msg)):
                    u.TranslateMessage(ctypes.byref(msg))
                    u.DispatchMessageW(ctypes.byref(msg))
                if app._cancel.is_set() and log[-1:] == ["start"]:
                    log.append("cancel")

        def send(hwnd, message, wparam=0, lparam=0x50005):
            app.win32gui.PostMessage(hwnd, message, wparam, lparam)
            pump()

        def down(hwnd, message=con.WM_LBUTTONDOWN):
            send(hwnd, message, con.MK_LBUTTON)

        def up(hwnd):
            send(hwnd, con.WM_LBUTTONUP)

        def click(hwnd):
            down(hwnd)
            up(hwnd)

        def tab_to(hwnd):
            """사람처럼 Tab으로 간다. 그래야 엔터가 그 단추를 누른다."""
            app.win32gui.SetFocus(window.close)
            for _ in range(30):
                if app.win32gui.GetFocus() == hwnd and app.win32gui.SendMessage(hwnd, con.WM_GETDLGCODE) & 0x10:
                    return  # DLGC_DEFPUSHBUTTON
                send(app.win32gui.GetFocus(), con.WM_KEYDOWN, con.VK_TAB, 1)
            self.fail("Tab으로 갈 수 없다")

        def key(hwnd, vk, repeated=False, release=False):
            if not (repeated or release):
                tab_to(hwnd)
            flags = 1 | (1 << 30 if repeated or release else 0) | (1 << 31 if release else 0)
            send(app.win32gui.GetFocus(), con.WM_KEYUP if release else con.WM_KEYDOWN, vk, flags)

        def space(hwnd):
            key(hwnd, con.VK_SPACE)
            key(hwnd, con.VK_SPACE, release=True)

        def enter(hwnd):
            key(hwnd, con.VK_RETURN)
            key(hwnd, con.VK_RETURN, release=True)

        def hold(hwnd, vk):
            key(hwnd, vk)
            later()  # 되풀이는 더블클릭 시간이 지나서도 온다
            for _ in range(3):
                key(hwnd, vk, repeated=True)
            key(hwnd, vk, release=True)

        def later(ms=limit + 100):
            if window.clicked:
                window.clicked = window.clicked[0], window.clicked[1] - ms

        def finish():
            app._downloading.clear()
            app._cancel.clear()
            window.refresh()

        def held_second_press(hwnd, between=lambda: None):
            """첫 누름 직후에 다시 눌러, 더블클릭 시간이 지난 뒤에 뗀다."""
            later(limit - 400)
            down(hwnd)
            between()
            time.sleep(.5)
            up(hwnd)

        start, cancel = ["start"], ["start", "cancel"]
        downloads = {
            "double click": (lambda get: (click(get), down(get, con.WM_LBUTTONDBLCLK), up(get)), start),
            "second press held": (lambda get: (click(get), held_second_press(get)), start),
            "two clicks apart": (lambda get: (click(get), later(), click(get)), cancel),
            "double click on cancel": (lambda get: (click(get), later(), click(get), finish(), click(get)), cancel),
            "space twice": (lambda get: (space(get), space(get)), start),
            "enter twice": (lambda get: (enter(get), enter(get)), start),
            "enter held": (lambda get: hold(get, con.VK_RETURN), start),
            "click, enter": (lambda get: (click(get), enter(get)), start),
            "enter, click": (lambda get: (enter(get), click(get)), start),
        }
        with mock.patch.object(app, "model_status", status), mock.patch.dict(app.config, model="general"), \
                mock.patch.dict(app._downloading):
            self.addCleanup(app._cancel.clear)
            window = self.open()
            window.start_download = lambda: (log.append("start"), app._downloading.update(general=5), window.refresh())
            window.tray.set_hotkey = lambda value: app.config.pop("hotkey") if value is None else None

            def reset(hotkey=None):
                finish()
                window.waiting = window.clicked = None
                app.config.pop("hotkey", None)
                if hotkey:
                    app.config["hotkey"] = hotkey
                window.tray.hotkey_on = bool(hotkey)
                window.refresh()
                pump()
                log.clear()

            for name, (steps, expected) in downloads.items():
                with self.subTest(name):
                    reset()
                    steps(window.get)
                    self.assertEqual(log, expected)
            with self.subTest("focus after cancel"):
                reset()
                enter(window.get)
                self.assertEqual(app.win32gui.GetFocus(), window.get)
                later()
                enter(window.get)
                self.assertFalse(app.win32gui.IsWindowEnabled(window.get))
                self.assertEqual(app.win32gui.GetFocus(), window.hwnd)
            # 한쪽만 받아 두면 모델을 바꿀 때 "내려받기" 줄이 생기거나 없어져, 같은 자리에 다른 모델 단추가 온다
            window.tray.set_model = lambda value: app.config.update(model=value)
            for first, other in (("lite", "general"), ("general", "lite")):
                with self.subTest("double click on the model " + other), mock.patch.dict(app.config, model=first):
                    reset()
                    left, top, right, bottom = self.rect(window.radio[other])
                    click(window.radio[other])
                    x, y = (left + right) // 2, (top + bottom) // 2
                    left, top, right, bottom = self.rect(window.radio[first])
                    self.assertTrue(left <= x < right and top <= y < bottom)  # 그 자리에 앞 모델이 왔다
                    click(window.radio[first])
                    self.assertEqual(app.config["model"], other)
            choose, clear = window.choose, window.clear
            # 이름: (처음 단축키, 누름, 남은 단축키, 기다리는 중인지)
            hotkeys = {
                "double click on Set": (None, lambda: (click(choose), click(choose)), None, "hk_press"),
                "double click on Cancel": (kept, lambda: (click(choose), later(), click(choose), click(clear)), kept, None),
                "Shift during a held second press": (kept, lambda: (click(choose), later(), click(choose), held_second_press(
                    clear, lambda: send(clear, con.WM_KEYDOWN, con.VK_SHIFT, 1))), kept, None),
                "Clear, later": (kept, lambda: click(clear), None, None),
            }
            for name, (first, steps, left, waiting) in hotkeys.items():
                with self.subTest(name):
                    reset(first)
                    steps()
                    self.assertEqual((app.config.get("hotkey"), window.waiting), (left, waiting))
            with self.subTest("enter after Clear by keyboard"):
                reset(kept)
                enter(clear)
                self.assertEqual((app.config.get("hotkey"), app.win32gui.GetFocus()), (None, choose))
                later()
                send(choose, con.WM_KEYDOWN, con.VK_RETURN, 1)  # Tab으로 가지 않고 그대로 누른다
                self.assertEqual(window.waiting, "hk_press")
            for name, button in (("change", window.change), ("default", window.reset)):
                with self.subTest("focus when the folder button is disabled: " + name), \
                        mock.patch.object(app.SettingsWindow, "expanded", True), \
                        mock.patch.dict(app.config, model_dir="C:\\models"):
                    app._moving.clear()
                    reset()
                    tab_to(button)
                    app._moving.set()
                    self.addCleanup(app._moving.clear)
                    window.refresh()
                    self.assertFalse(app.win32gui.IsWindowEnabled(button))
                    self.assertEqual(app.win32gui.GetFocus(), window.hwnd)
                    app._moving.clear()
            with self.subTest("the other row right away"):
                reset()
                click(window.get)
                click(choose)
                self.assertEqual((log, window.waiting), (start, "hk_press"))

    def test_a_long_failure_notice_is_not_cut_off(self):
        long = ("failed", 0)
        with mock.patch.object(app, "model_status", lambda k, read=True: long), \
                mock.patch.dict(app._download_error, lite=("disk_old", "")), mock.patch.dict(app.config, language="ko"):
            window = self.open()
            top, bottom = self.rect(window.status)[1::2]
            self.assertGreaterEqual(bottom - top, app.scale(window.text_height(window.status, window.WIDTH - 76)))
            self.assertLess(bottom, self.rect(window.get)[1])

    def test_advanced_button_is_as_wide_as_its_text_and_ends_at_the_right(self):
        for language in ("ko", "en"):
            with self.subTest(language), mock.patch.dict(app.config, language=language):
                window = self.open()
                button = self.rect(window.advanced)
                text = window.text_width(window.advanced, (app.tr("adv_show"), app.tr("adv_hide")))
                self.assertTrue(text + app.scale(12) <= button[2] - button[0] <= text + app.scale(30))
                # 96 DPI가 아니면 x와 너비를 따로 늘려 글자 너비에 따라 1픽셀 어긋난다
                self.assertAlmostEqual(button[2], self.rect(window.clear)[2], delta=1)

    def test_wide_bar_with_a_small_cancel_at_its_right_end(self):
        with mock.patch.dict(app._downloading, general=41), \
                mock.patch.object(app, "model_status", lambda k, read=True: ("busy", 41) if k == "general" else ("have", 100)):
            window = self.open()
            get, bar, status = (self.rect(hwnd) for hwnd in (window.get, window.progress, window.status))
            wide = self.rect(window.advanced)[2]
            self.assertAlmostEqual(get[2], wide, delta=1)  # 다른 단추와 같은 오른쪽 끝(늘릴 때의 1픽셀)
            self.assertEqual(get[2] - get[0], app.scale(90))
            self.assertEqual(bar[0], status[0])
            self.assertGreater(bar[2] - bar[0], (get[2] - get[0]) * 3)
            self.assertTrue(bar[2] < get[0] and bar[1] >= status[1] + app.scale(18))

    def test_cancel_sits_at_the_right_end_for_set_and_change(self):
        for hotkey, label in ((None, "Set"), (6 << 8 | ord("N"), "Change")):
            with self.subTest(label), mock.patch.dict(app.config, {"hotkey": hotkey} if hotkey else {}):
                window = self.open()
                right = self.rect(window.clear)[2]
                before = self.rect(window.choose)
                self.assertEqual(app.win32gui.GetWindowText(window.choose), label)
                self.assertEqual(before[2] == right, hotkey is None)  # "정하기"는 오른쪽 끝
                window.waiting = "hk_press"
                window.refresh()
                self.assertEqual((app.win32gui.GetWindowText(window.choose), self.visible(window.choose),
                                  self.visible(window.clear)), ("Cancel", True, False))
                self.assertEqual(self.rect(window.choose)[1::2], before[1::2])
                self.assertEqual(self.rect(window.choose)[2], right)


class DownloadRowTest(unittest.TestCase):
    def test_a_click_during_a_download_says_why_it_cannot_start(self):
        tray = app.Tray.__new__(app.Tray)
        tray.set_tip = mock.Mock()
        for language, word in (("ko", "누끼를 딸 수 없습니다"), ("en", "can't be removed yet")):
            with mock.patch.dict(app.config, language=language), app._busy, mock.patch.dict(app._downloading, general=41), \
                    mock.patch.object(app, "_job", "set_busy_dl"):
                tray.run_job()
                self.assertIn(word, tray.set_tip.call_args[1]["balloon"])


class WordingTest(unittest.TestCase):
    def test_no_three_dots_or_middle_dots_on_screen(self):
        for table in (app.EN, app.KO):
            self.assertEqual([text for text in table.values() if "..." in text or "·" in text], [])


class FakeTimer:
    """threading.Timer 대신 쓴다. fire()를 부를 때까지 아무것도 하지 않는다."""
    made = []

    def __init__(self, seconds, function):
        self.seconds, self.fire, self.cancelled = seconds, function, False
        FakeTimer.made.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


class IconTest(unittest.TestCase):
    def test_the_app_file_holds_the_drawn_icon_at_every_size(self):
        icon = Image.open(os.path.join(os.path.dirname(os.path.abspath(app.__file__)), "clipnukki.ico"))
        self.assertEqual(sorted(icon.info["sizes"]), [(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)])
        for s in app.ICON_SIZES:
            with self.subTest(s):
                frame = np.asarray(icon.ico.getimage((s, s)).convert("RGBA")).astype(int)
                self.assertLessEqual(np.abs(frame - np.asarray(app.draw_icon(s)).astype(int)).max(), 2)
        for s in (16, 32):
            drawn = {app.draw_icon(s, state).tobytes() for state in ("idle", "work", "done", "fail")}
            self.assertEqual(len(drawn), 4)

    def test_the_working_icon_differs_from_idle_by_colour_at_tray_sizes(self):
        for s in (16, 24, 28):
            with self.subTest(s):
                left = app.draw_icon(s, "work").getpixel((1, s // 2))
                self.assertLessEqual(max(abs(a - b) for a, b in zip(left, (222, 138, 0, 255))), 2)

    def test_windows_accepts_every_state(self):
        for state in ("idle", "work", "done", "fail"):
            for size in (16, 20, 24, 28, 32, 40):
                with self.subTest(state, size=size):
                    icon = app.load_icon(state, size)
                    self.assertTrue(icon)
                    app.windll.user32.DestroyIcon(icon)

    def test_icon_follows_the_job(self):
        shown, made, asked = [], [], []
        FakeTimer.made = []

        def load(state, size):
            made.append(state)
            asked.append(size)
            return "icon-" + state

        def notify(message, data):
            if message != app.win32gui.NIM_DELETE:
                shown.append((message, data[4]))
        windll = mock.MagicMock()
        tray = app.Tray.__new__(app.Tray)
        tray.hwnd, tray.balloon_settings, tray.tip, tray.tip_lock = 1, False, "tip", threading.RLock()
        with mock.patch.dict(app.config, language="en"), mock.patch.object(app, "log", lambda m: None), \
                mock.patch.object(app, "load_icon", load), mock.patch.object(app, "windll", windll), \
                mock.patch.object(app, "schedule_unload"), mock.patch.object(app.threading, "Timer", FakeTimer), \
                mock.patch.object(app.win32gui, "Shell_NotifyIcon", notify), \
                mock.patch.object(app, "current_original", return_value=None), \
                mock.patch.object(app.SettingsWindow, "show"):
            def job(result):
                def process(hwnd, progress):
                    self.assertEqual((tray.state, shown[-1][1]), ("work", "icon-work"))
                    tray.on_taskbar(1, 0, 0, 0)  # 작업 중에 탐색기가 다시 시작됐다
                    self.assertEqual(shown[-1], (app.win32gui.NIM_ADD, "icon-work"))
                    if isinstance(result, Exception):
                        raise result
                    return result, "message"
                with mock.patch.object(app, "process_clipboard", process):
                    tray.run_job()

            job(True)
            done = FakeTimer.made[-1]
            self.assertEqual((tray.state, shown[-1][1], done.seconds), ("done", "icon-done", 2))
            done.fire()
            self.assertEqual((tray.state, shown[-1][1]), ("idle", "icon-idle"))
            for failure in (False, RuntimeError("boom"), app.DownloadError("no", "net")):
                with self.subTest(failure):
                    job(failure)
                    self.assertEqual((tray.state, shown[-1][1]), ("fail", "icon-fail"))
                    tray.on_taskbar(1, 0, 0, 0)
                    self.assertEqual(shown[-1], (app.win32gui.NIM_ADD, "icon-fail"))
                    tray.on_tray(1, 0, 0, app.NIN_BALLOONUSERCLICK)
                    self.assertEqual((tray.state, shown[-1][1]), ("idle", "icon-idle"))
            job(False)
            job(True)  # 다음 작업을 시작하면 실패 모양이 걷힌다
            old = FakeTimer.made[-1]
            job(False)
            self.assertTrue(old.cancelled)
            old.fire()  # 이미 시작된 타이머가 뒤늦게 와도 새 결과를 지우지 않는다
            self.assertEqual(tray.state, "fail")
            self.assertEqual(sorted(made), ["done", "fail", "idle", "work"])  # 모양마다 한 번만 만든다
            self.assertEqual(set(asked), {app.win32api.GetSystemMetrics(app.win32con.SM_CXSMICON)})
            tray.hotkey_on = False
            with mock.patch.object(app.win32gui, "PostQuitMessage"):
                tray.on_destroy(1, 0, 0, 0)
            self.assertEqual(sorted(call[0][0] for call in windll.user32.DestroyIcon.call_args_list),
                             ["icon-done", "icon-fail", "icon-idle", "icon-work"])


class MenuTest(unittest.TestCase):
    def open_menu(self):
        """오른쪽 클릭 메뉴의 (깃발, 번호, 글) 목록과 굵게 한 항목. 하위 메뉴의 항목은 뺀다."""
        tray = app.Tray.__new__(app.Tray)
        tray.hwnd = 0
        names = ("GetCursorPos", "SetForegroundWindow", "TrackPopupMenu", "PostMessage", "DestroyMenu")
        with mock.patch.multiple(app.win32gui, CreatePopupMenu=mock.Mock(side_effect=(1, 2)), AppendMenu=mock.DEFAULT,
                                 SetMenuDefaultItem=mock.DEFAULT, **{name: mock.MagicMock() for name in names}) as gui, \
                mock.patch.object(app, "current_original", return_value=None):
            tray.on_tray(0, 0, 0, app.win32con.WM_RBUTTONUP)
        items = [call[0][1:] for call in gui["AppendMenu"].call_args_list if call[0][0] == 1]
        return items, gui["SetMenuDefaultItem"].call_args[0]

    def test_menu_items_and_the_line_while_removing(self):
        separator, gray = app.win32con.MF_SEPARATOR, app.win32con.MF_GRAYED
        for language, run, running, settings in (("ko", "누끼 따기", "누끼 따는 중…", "설정…"),
                                                 ("en", "Remove background", "Removing background…", "Settings…")):
            with self.subTest(language), mock.patch.dict(app.config, language=language):
                items, default = self.open_menu()
                self.assertEqual(default, (1, app.ID_RUN, False))
                self.assertEqual((items[0][1:], items[0][0] & gray), ((app.ID_RUN, run), 0))
                self.assertEqual([item[2] for item in items[-4:]], [app.tr("language"), settings, "", app.tr("quit")])
                self.assertEqual([item[0] & separator for item in items[-2:]], [separator, 0])
                with app._busy, mock.patch.object(app, "_job", "busy_run"):
                    items, _ = self.open_menu()
                self.assertEqual((items[0][1:], items[0][0] & gray), ((app.ID_RUN, running), gray))
                self.assertEqual(items[-1][0] & gray, 0)  # 작업 중에도 종료할 수 있다
                self.assertEqual(items[-1][2], {"ko": "종료 (누끼 따기 중단)", "en": "Exit (stops removing)"}[language])
                self.assertEqual([item[0] & gray for item in items[2:]], [0] * len(items[2:]))
                with app._busy, mock.patch.object(app, "_job", "set_busy_dl"):  # 받는 중은 누끼를 따는 중이 아니다
                    items, _ = self.open_menu()
                self.assertEqual(items[0][2], run)


class OnnxError(Exception):
    """onnxruntime 1.32의 Fail, RuntimeException처럼 Exception을 바로 잇는다."""
    __module__ = "onnxruntime.capi.onnxruntime_pybind11_state"


class TrayTest(unittest.TestCase):
    def setUp(self):
        self.windll, self.shown, self.fail = mock.MagicMock(), [], ()

        def notify(message, data):
            if message in self.fail:
                raise app.pywintypes.error(0, "Shell_NotifyIcon", "")
            self.shown.append((message, data[5], data[6] if len(data) > 6 else None))
        for patch in (mock.patch.dict(app.config, language="en", model="lite"), mock.patch.object(app, "log", lambda m: None),
                      mock.patch.object(app, "windll", self.windll), mock.patch.object(app, "schedule_unload"),
                      mock.patch.object(app.win32gui, "Shell_NotifyIcon", notify)):
            patch.start()
            self.addCleanup(patch.stop)
        self.tray = app.Tray.__new__(app.Tray)
        self.tray.hwnd = self.tray.hicon = 1
        self.tray.balloon_settings = False
        self.tray.tip, self.tray.tip_lock = app.tr("tip"), threading.RLock()

    def test_out_of_memory_notice(self):
        run = "[ONNXRuntimeError] : 6 : RUNTIME_EXCEPTION : Non-zero status code returned while running Conv node. Status Message: "
        for error, memory in ((MemoryError(), True), (OnnxError(run + "bad allocation"), True),
                              (OnnxError(run + "std::bad_alloc"), True),
                              (OnnxError(run + "Failed to allocate memory for requested buffer of size 9"), True),
                              (OnnxError(run + "Got invalid dimensions for input"), False),
                              (ValueError("bad allocation"), False)):
            with self.subTest(error), mock.patch.object(app, "process_clipboard", side_effect=error):
                self.tray.run_job()
                self.assertEqual(self.shown[-1][2] == app.tr("memory"), memory)

    def test_a_started_removal_is_busy_before_its_thread_runs(self):
        for start in (lambda: self.tray.on_tray(1, 0, 0, app.win32con.WM_LBUTTONDBLCLK),
                      lambda: self.tray.on_command(1, 0, app.ID_RUN, 0)):
            threads = []
            with mock.patch.object(app.threading, "Thread") as thread, mock.patch.object(app, "load_icon", return_value=0), \
                    mock.patch.object(app, "process_clipboard", return_value=(False, "done")), \
                    mock.patch.object(app, "copy_original") as copy:
                thread.side_effect = lambda target, daemon: threads.append(target) or mock.Mock()
                start()
                self.assertTrue(app.removing())  # 스레드는 아직 돌지 않았다
                self.tray.restore_original()
                self.assertEqual(self.shown[-1][2], app.tr("busy_run"))
                copy.assert_not_called()
                start()
                self.assertEqual((len(threads), self.shown[-1][2]), (1, app.tr("busy_run")))
                threads[0]()
                self.assertFalse(app._busy.locked())

    def test_changing_settings_during_a_removal_keeps_the_working_text(self):
        seen = []  # 작업 안에서 난 assert는 job()이 삼키므로 밖에서 견준다

        def job(hwnd, progress):
            progress("step")
            seen.append(self.shown[-1][1])
            for command in (app.ID_GENERAL, 1007, 1008):
                self.tray.on_command(1, 0, command, 0)
                seen.append(self.shown[-1][1])
            window = app.SettingsWindow.__new__(app.SettingsWindow)  # 설정 창의 "폴더 열기"가 실패해도
            window.tray, window.refresh = self.tray, mock.Mock()
            with mock.patch.object(app.os, "makedirs", side_effect=OSError("no")):
                window.on_command(1, 0, app.SettingsWindow.ID_OPEN, 0)
            seen.append(self.shown[-1][1])
            return True, "finished"
        with mock.patch.object(app, "process_clipboard", job), mock.patch.object(app, "save_config"), \
                mock.patch.object(app, "load_icon", return_value=0), mock.patch.object(app.threading, "Timer"):
            self.tray.run_job()
        self.assertTrue(seen == ["ClipNukki: step"] * 5, seen)  # 이 class의 self.fail은 다른 뜻이라 assertEqual을 쓰지 않는다
        self.assertEqual(self.shown[-1][1:], (app.tr("tip"), "finished"))

    def test_double_click_while_busy_says_what_is_running(self):
        def second_click(text):
            self.tray.run_job()
            self.assertEqual(self.shown[-1], (app.win32gui.NIM_MODIFY, "ClipNukki: step", app.tr(text)))

        def job(hwnd, progress):
            progress("step")
            second_click("busy_run")
            with mock.patch.dict(app._downloading, lite=0):
                progress("step")
                self.assertIn("214 MiB", self.shown[-1][2])
                progress("step")
                self.assertIsNone(self.shown[-1][2])
                second_click("busy_download_next")
            window = app.SettingsWindow.__new__(app.SettingsWindow)
            window.message = mock.Mock()
            window.start_download()
            window.message.assert_called_with(app.tr("busy_run"))
            return True, "finished"
        with mock.patch.object(app, "process_clipboard", job):
            self.tray.run_job()
        self.assertEqual(self.shown[-1][1:], (app.tr("tip"), "finished"))

    def test_icon_is_retried_and_keeps_the_progress_text(self):
        self.fail = (app.win32gui.NIM_ADD, app.win32gui.NIM_MODIFY)
        self.tray.set_tip("working")
        self.tray.on_taskbar(1, 0, 0, 0)
        self.windll.user32.SetTimer.assert_called_once_with(1, self.tray.ICON_TIMER, 5000, None)
        self.windll.user32.KillTimer.assert_not_called()
        self.fail = ()
        self.tray.on_timer(1, 0, 0, 0)
        self.assertEqual(self.shown, [(app.win32gui.NIM_ADD, "working", None)])
        self.windll.user32.KillTimer.assert_called_once()

    def test_second_start_says_it_is_already_running(self):
        with mock.patch.object(app.win32event, "CreateMutex"), mock.patch.object(app, "Tray") as tray, \
                mock.patch.object(app.win32api, "GetLastError", return_value=app.winerror.ERROR_ALREADY_EXISTS), \
                mock.patch.object(app.win32gui, "MessageBox") as box:
            app.main()
        self.assertEqual(box.call_args[0][1], app.tr("already_running"))
        tray.assert_not_called()


class HotkeyTest(unittest.TestCase):
    CTRL_SHIFT_N, CTRL_ALT_F2 = 6 << 8 | ord("N"), 3 << 8 | app.win32con.VK_F2

    def setUp(self):
        self.registered, self.taken, self.keys = {}, set(), set()

        def register(hwnd, hotkey_id, mods, vk):
            self.assertTrue(mods & 0x4000)  # 누르고 있어도 한 번
            value = (mods & 0xFF) << 8 | vk
            if value in self.taken or value in self.registered.values():
                return 0
            self.registered[hotkey_id] = value
            return 1
        self.windll = mock.MagicMock()
        self.windll.user32.RegisterHotKey.side_effect = register
        self.windll.user32.UnregisterHotKey.side_effect = lambda hwnd, hotkey_id: self.registered.pop(hotkey_id)
        self.windll.user32.ToUnicode.return_value = 0
        self.windll.user32.GetAsyncKeyState.return_value = 0
        self.windll.user32.GetMessageTime.return_value = -100  # 메시지 시각은 넘치면 음수로도 나온다
        self.windll.user32.GetDoubleClickTime.return_value = 500
        self.save = mock.Mock()
        for patch in (mock.patch.dict(app.config, {"language": "en", "model": "lite"}, clear=True),
                      mock.patch.object(app, "log", lambda m: None), mock.patch.object(app, "windll", self.windll),
                      mock.patch.object(app, "save_config", self.save),
                      mock.patch.object(app.win32gui, "SetFocus"),
                      mock.patch.object(app.win32api, "GetKeyState", lambda vk: -128 if vk in self.keys else 0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.tray = app.Tray.__new__(app.Tray)
        self.tray.hwnd = 1
        self.window = window = app.SettingsWindow.__new__(app.SettingsWindow)
        window.hwnd, window.choose, window.tray = 2, 3, self.tray
        window.clear, window.get, window.radio = 4, 5, {}
        window.refresh, window.say, window.message = mock.Mock(), mock.Mock(), mock.Mock()

    def press(self, *held, key, message=app.win32con.WM_KEYDOWN, repeated=0, after=1000, on=2):
        self.keys = set(held)
        return self.window.take_message(mock.Mock(message=message, wParam=key, lParam=repeated << 30, hWnd=on,
                                                  time=after - 100 & 0xFFFFFFFF))

    def wait(self):
        self.window.clicked = None  # 앞에서 누른 지 한참 지났다
        self.window.on_command(2, 0, self.window.ID_HOTKEY, 0)
        self.assertEqual(self.window.waiting, "hk_press")

    def test_new_key_replaces_the_old_one_at_once(self):
        ctrl, alt, shift = (key for _, key, _ in app.HOTKEY_MODS)
        self.wait()
        self.assertTrue(self.press(ctrl, shift, key=shift))  # 아직 마지막 키를 누르지 않았다
        self.press(ctrl, shift, key=ord("N"))
        self.assertIsNone(self.window.waiting)
        self.assertEqual((list(self.registered.values()), app.config["hotkey"]), ([self.CTRL_SHIFT_N], self.CTRL_SHIFT_N))
        self.wait()
        self.press(ctrl, alt, key=app.win32con.VK_F2, message=app.win32con.WM_SYSKEYDOWN)
        self.assertEqual((list(self.registered.values()), app.config["hotkey"]), ([self.CTRL_ALT_F2], self.CTRL_ALT_F2))
        self.windll.user32.GetMessageTime.return_value = 2000  # 한참 뒤에 "지우기"
        self.window.on_command(2, 0, self.window.ID_NO_HOTKEY, 0)
        self.assertEqual((self.registered, self.tray.hotkey_on), ({}, False))
        self.assertNotIn("hotkey", app.config)

    def test_old_key_stays_when_the_new_one_cannot_be_used(self):
        self.tray.set_hotkey(self.CTRL_SHIFT_N)
        before = dict(self.registered)
        self.taken.add(self.CTRL_ALT_F2)
        self.wait()
        self.press(app.win32con.VK_CONTROL, app.win32con.VK_MENU, key=app.win32con.VK_F2)
        self.assertEqual(self.window.waiting, "hk_taken")  # 다른 키를 이어서 누를 수 있다
        self.assertEqual((self.registered, app.config["hotkey"]), (before, self.CTRL_SHIFT_N))
        self.save.side_effect = PermissionError("locked")
        self.press(app.win32con.VK_CONTROL, app.win32con.VK_MENU, key=app.win32con.VK_F2 + 1)
        self.window.message.assert_called_once()
        self.assertEqual((self.registered, app.config["hotkey"], self.tray.hotkey_on), (before, self.CTRL_SHIFT_N, True))
        self.window.on_command(2, 0, self.window.ID_NO_HOTKEY, 0)
        self.assertEqual((self.registered, app.config["hotkey"], self.tray.hotkey_on), (before, self.CTRL_SHIFT_N, True))

    def test_refused_keys(self):
        con = app.win32con
        ctrl, alt, shift = con.VK_CONTROL, con.VK_MENU, con.VK_SHIFT
        self.wait()
        for held, key, reason in (
                ((), ord("N"), "hk_need"), ((), con.VK_F2, "hk_need"), ((), con.VK_TAB, "hk_need"),
                ((shift,), ord("N"), "hk_typing"), ((shift,), ord("1"), "hk_typing"),
                *(((ctrl,), ord(c), "hk_common") for c in "CVXZAS"),
                ((alt,), con.VK_F4, "hk_common"), ((shift,), con.VK_F10, "hk_common"),
                ((ctrl, con.VK_LWIN), ord("K"), "hk_win"), ((con.VK_RWIN,), ord("K"), "hk_win"),
                ((alt,), con.VK_TAB, "hk_keys"), ((ctrl,), con.VK_LEFT, "hk_keys"), ((ctrl, shift), 0xBA, "hk_keys")):
            with self.subTest(held=held, key=key):
                self.assertTrue(self.press(*held, key=key))
                self.assertEqual(self.window.waiting, reason)
        self.windll.user32.ToUnicode.side_effect = lambda vk, scan, state, text, size, flags: setattr(text, "value", "€") or 1
        self.press(ctrl, alt, key=ord("E"))  # AltGr+E로 글자를 쓰는 자판
        self.assertEqual(self.window.waiting, "hk_typing")
        self.assertEqual((self.registered, self.save.called), ({}, False))

    def test_waiting_ends_without_a_change(self):
        con = app.win32con
        for name, end in (("esc", lambda: self.press(key=con.VK_ESCAPE)),
                          ("click", lambda: self.press(key=0, message=con.WM_LBUTTONDOWN)),
                          ("right click", lambda: self.press(key=0, message=con.WM_RBUTTONDOWN, after=50)),
                          ("focus", lambda: self.window.on_killfocus(2, 0, 0, 0)),
                          ("closed", lambda: self.window.on_destroy(2, 0, 0, 0))):
            with self.subTest(name):
                self.wait()
                self.assertTrue(self.press(key=con.VK_RETURN, repeated=1))  # "정하기"를 누른 엔터가 되풀이된 것
                # "정하기"를 더블클릭하면 두 번째 누름이 그 자리의 "취소"에 들어온다
                self.assertTrue(self.press(key=0, message=con.WM_LBUTTONDOWN, after=50, on=3))
                self.assertEqual(self.window.waiting, "hk_press")
                end()
                self.assertIsNone(self.window.waiting)
                self.assertFalse(self.press(key=con.VK_TAB))  # 끝난 뒤의 Tab은 원래대로 이동한다
        self.assertEqual((self.registered, self.save.called), ({}, False))

    def test_cancel_button_and_leaving_the_window_end_the_waiting(self):
        con = app.win32con
        for name, end in (("cancel", lambda: self.click_cancel()),
                          ("other window", lambda: self.window.on_activate(2, con.WM_ACTIVATE, con.WA_INACTIVE, 0))):
            with self.subTest(name), mock.patch.object(app.win32gui, "DefWindowProc", return_value=0):
                self.wait()
                end()
                self.assertIsNone(self.window.waiting)
        self.assertEqual((self.registered, self.save.called), ({}, False))

    def click_cancel(self):
        self.assertFalse(self.press(key=0, message=app.win32con.WM_LBUTTONDOWN, on=3))
        self.window.on_killfocus(2, 0, 3, 0)  # 단추가 초점을 가져간다
        self.assertEqual(self.window.waiting, "hk_press")
        self.windll.user32.GetMessageTime.return_value = 900
        self.window.on_command(2, 0, self.window.ID_HOTKEY, 0)
        self.windll.user32.GetMessageTime.return_value = -100

    def test_key_does_the_same_as_a_double_click(self):
        self.tray.run_job = mock.Mock()
        with mock.patch.object(app.threading, "Thread", RunNow), mock.patch.object(app.SettingsWindow, "current", self.window):
            self.tray.on_tray(1, 0, 0, app.win32con.WM_LBUTTONDBLCLK)
            self.tray.on_hotkey(1, 0, 0, 0)
            self.assertEqual(self.tray.run_job.call_count, 2)
            self.wait()
            self.tray.on_hotkey(1, 0, 0, 0)  # 고르는 중에 지금 단축키를 누르면 그대로 두고 끝낸다
        self.assertEqual((self.tray.run_job.call_count, self.window.waiting), (2, None))

    def test_key_held_since_it_was_chosen_does_nothing_until_released(self):
        self.tray.run_job, held = mock.Mock(), self.windll.user32.GetAsyncKeyState
        with mock.patch.object(app.threading, "Thread", RunNow), mock.patch.object(app.SettingsWindow, "current", None):
            held.return_value = -0x8000
            self.tray.set_hotkey(self.CTRL_SHIFT_N)
            held.assert_called_with(ord("N"))
            self.windll.user32.SetTimer.assert_called_once_with(1, self.tray.HELD_TIMER, 30, None)
            held.reset_mock()
            self.tray.on_timer(1, 0, self.tray.HELD_TIMER, 0)
            held.assert_called_with(ord("N"))
            self.tray.on_hotkey(1, 0, 0, 0)
            self.tray.run_job.assert_not_called()
            held.return_value = 0
            self.tray.on_timer(1, 0, self.tray.HELD_TIMER, 0)
            self.windll.user32.KillTimer.assert_called_once_with(1, self.tray.HELD_TIMER)
            self.tray.on_hotkey(1, 0, 0, 0)
            self.tray.set_hotkey(self.CTRL_ALT_F2)  # 이미 뗐으면 바로 듣는다
            self.tray.on_hotkey(1, 0, 0, 0)
            self.assertEqual(self.tray.run_job.call_count, 2)
            held.return_value = -0x8000
            self.save.side_effect = lambda *a: setattr(held, "return_value", 0)  # 저장하는 사이에 뗀다
            self.tray.set_hotkey(self.CTRL_SHIFT_N)
            self.tray.on_hotkey(1, 0, 0, 0)  # 그 전에 쌓인 되풀이
        self.assertEqual(self.tray.run_job.call_count, 2)

    def test_windows_messages_reach_the_tray(self):
        names = ("RegisterClass", "RegisterWindowMessage", "LoadImage", "Shell_NotifyIcon")
        with mock.patch.multiple(app.win32gui, **{name: mock.Mock(return_value=1) for name in names},
                                 CreateWindow=mock.Mock(return_value=41), WNDCLASS=mock.Mock()), \
                mock.patch.object(app.threading, "Thread", RunNow), mock.patch.object(app.SettingsWindow, "current", None):
            tray = app.Tray()
            handlers = app.win32gui.WNDCLASS.return_value.lpfnWndProc
            self.windll.user32.AddClipboardFormatListener.assert_called_once_with(41)
            tray.run_job = mock.Mock()
            handlers[app.win32con.WM_HOTKEY](41, app.win32con.WM_HOTKEY, 1, 0)
            tray.run_job.assert_called_once_with(background=True)
            with mock.patch.object(app, "wcb", FakeClipboard({})), mock.patch.object(app, "_original", ([], 0, 1, True)):
                handlers[app.WM_CLIPBOARDUPDATE](41, app.WM_CLIPBOARDUPDATE, 0, 0)
                self.assertIsNone(app._original)

    def test_settings_window_hears_that_it_lost_the_focus(self):
        class Stop(Exception):
            """창 클래스를 등록하는 데까지만 돌린다."""
        with mock.patch.multiple(app.win32gui, WNDCLASS=mock.Mock(), LoadCursor=mock.Mock(),
                                 RegisterClass=mock.Mock(side_effect=Stop)), self.assertRaises(Stop):
            handlers = app.win32gui.WNDCLASS.return_value
            app.SettingsWindow(self.tray)
        self.wait()
        with mock.patch.dict(app.SettingsWindow.windows, {2: self.window}):
            handlers.lpfnWndProc[app.win32con.WM_KILLFOCUS](2, app.win32con.WM_KILLFOCUS, 0, 0)
        self.assertIsNone(self.window.waiting)

    def test_message_loop_gives_keys_to_the_waiting_window(self):
        user32, con = self.windll.user32, app.win32con
        keys = [con.VK_TAB, con.VK_ESCAPE, con.VK_TAB]  # 기다리는 동안의 Tab, 취소, 끝난 뒤의 Tab
        waiting = []

        def next_message(ref, *args):
            waiting.append(self.window.waiting)
            if not keys:
                return 0
            ref._obj.message, ref._obj.wParam = con.WM_KEYDOWN, keys.pop(0)
            return 1
        user32.GetMessageW.side_effect = next_message
        self.window.on_focus_change = mock.Mock()
        self.wait()
        with mock.patch.object(app.win32event, "CreateMutex"), mock.patch.object(app, "Tray"), \
                mock.patch.object(app.win32api, "GetLastError", return_value=0), mock.patch.object(app, "CONFIG", __file__), \
                mock.patch.object(app, "repair_autostart"), mock.patch.object(app.threading, "Thread"), \
                mock.patch.object(app.SettingsWindow, "current", self.window):
            app.main()
        self.assertEqual(waiting, ["hk_press", "hk_need", None, None])
        user32.IsDialogMessageW.assert_called_once()

    def test_strange_values_in_the_settings_file(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(app, "CONFIG", os.path.join(folder, "c.json")):
            for value in ("N", -1, 0, True, 1.5, None, [1], ord("N"), 6 << 8, 6 << 8 | 0xFF, 8 << 8 | ord("N"), 10 ** 30,
                          2 << 8 | ord("C"), self.CTRL_SHIFT_N):
                with self.subTest(value), open(app.CONFIG, "w", encoding="utf-8") as f:
                    json.dump({"model": "general", "hotkey": value}, f)
                cfg = app.load_config()
                self.assertEqual((cfg["model"], cfg.get("hotkey")), ("general", value if value == self.CTRL_SHIFT_N else None))
            for value in (True, False, 1, "yes", None):
                with self.subTest(trim=value), open(app.CONFIG, "w", encoding="utf-8") as f:
                    json.dump({"trim": value}, f)
                self.assertEqual("trim" in app.load_config(), value is True)

    def test_crop_choice_is_saved(self):
        self.window.trim = 4
        for checked, value in ((1, True), (0, None)):
            with mock.patch.object(app.win32gui, "SendMessage", return_value=checked):
                self.window.on_command(2, 0, self.window.ID_TRIM, 0)
            self.assertEqual((app.config.get("trim"), self.save.call_args[0][0].get("trim")), (value, value))

    def test_start_and_exit(self):
        balloons = []

        def start():
            balloons.clear()
            names = ("RegisterClass", "RegisterWindowMessage", "CreateWindow", "LoadImage", "PostQuitMessage")
            with mock.patch.multiple(app.win32gui, **{name: mock.Mock(return_value=1) for name in names}, WNDCLASS=mock.Mock(),
                                     Shell_NotifyIcon=lambda message, data: balloons.extend(data[6:7])):
                app.config["hotkey"] = self.CTRL_SHIFT_N
                tray = app.Tray()
                tray.on_taskbar(1, 0, 0, 0)  # 탐색기가 다시 시작돼도 알림은 한 번이다
                on, registered = tray.hotkey_on, dict(self.registered)
                tray.on_destroy(1, 0, 0, 0)
            return on, registered
        self.assertEqual(start(), (True, {1: self.CTRL_SHIFT_N}))
        self.assertEqual((self.registered, balloons), ({}, []))
        self.taken.add(self.CTRL_SHIFT_N)
        self.assertEqual(start(), (False, {}))
        self.assertEqual(balloons, [app.tr("hk_start", keys="Ctrl+Shift+N")])
        self.assertEqual(app.config["hotkey"], self.CTRL_SHIFT_N)


class AutostartTest(unittest.TestCase):
    def test_moved_program_is_registered_again(self):
        values = {}
        registry = mock.MagicMock()
        registry.QueryValueEx.side_effect = lambda k, name: (values[name], 1) if name in values else self.missing()
        registry.SetValueEx.side_effect = lambda k, name, _, kind, value: values.update({name: value})
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(app, "winreg", registry), \
                mock.patch.object(app, "log", lambda m: None):
            exe, gone = os.path.join(folder, "새 폴더 ClipNukki.exe"), os.path.join(folder, "gone.exe")
            with open(exe, "wb"), mock.patch.object(app, "autostart_target", return_value=(exe, "")):
                app.repair_autostart()
                self.assertEqual(values, {})  # 켜지 않은 사람에게 켜 주지 않는다
                values[app.APP] = f'"{gone}"'
                self.assertFalse(app.autostart_enabled())
                app.repair_autostart()
                self.assertEqual(values[app.APP], f'"{exe}"')
                self.assertTrue(app.autostart_enabled())

    def missing(self):
        raise FileNotFoundError


class SettingsTest(unittest.TestCase):
    def test_saving_from_two_threads_keeps_both_values(self):
        with mock.patch.dict(app.config, clear=True), mock.patch.object(app, "save_config", lambda cfg: time.sleep(0.001)):
            threads = [threading.Thread(target=lambda k=k: [app.update_config(**{k: i}) for i in range(50)]) for k in ("x", "y")]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual((app.config["x"], app.config["y"]), (49, 49))
            app.update_config(x=None)
            self.assertNotIn("x", app.config)

    def test_a_log_that_cannot_be_written_stops_nothing(self):
        with mock.patch.object(app, "LOG", tempfile.gettempdir()):
            app.log("not written")


if __name__ == "__main__":
    unittest.main()
