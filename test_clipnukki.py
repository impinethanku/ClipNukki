import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import clipnukki as app


class MoveModelsTest(unittest.TestCase):
    """모델 폴더 옮기기: 어느 단계에서 실패해도 양쪽의 기존 파일이 남아야 한다(작은 가짜 모델로 시험)."""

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
                      mock.patch.object(app, "_verified_db", lambda db={}: db),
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

    def assert_untouched(self):
        self.assertEqual(self.files(self.old), {"lite": b"lite-model", "general": b"general-model"})
        self.assertEqual(self.files(self.new), {"lite": b"damaged"})

    def test_move(self):
        app.finish_move(app.move_models(self.old, self.new))
        self.assertEqual(self.files(self.old), {})
        self.assertEqual(self.files(self.new), {"lite": b"lite-model", "general": b"general-model"})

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
