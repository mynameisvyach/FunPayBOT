import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, call

import update_bot as updater


class UpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.root = home / "FunPayBOT"
        self.src = home / "archive"
        for folder in (self.root, self.src):
            (folder / "funpay_bot").mkdir(parents=True)
            (folder / "config.json").write_text("template")
            (folder / "main.py").write_text("from funpay_bot.bootstrap import main")
            (folder / "requirements.txt").write_text("")
            (folder / "funpay_bot/bootstrap.py").write_text(folder.name)
        self.personal = ["config.json", "data/state.json", "plugins/local/config.json", ".env"]
        for name in self.personal:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("local")
        self.manifest()
        self.enterContext(patch.object(updater, "SOURCE", self.src))
        self.runner = self.enterContext(patch.object(updater, "Runner")).return_value
        self.runner.status.return_value = "running"
        self.reply = self.enterContext(patch("builtins.input", return_value="д"))

    def manifest(self):
        files = {p.relative_to(self.src).as_posix(): updater.digest(p)
                 for p in self.src.rglob("*") if p.is_file() and p.name not in ("config.json", updater.MARKER)}
        (self.src / updater.MARKER).write_text(json.dumps(files))

    def test_manual_update_then_noop(self):
        updater.update(self.root)
        self.assertFalse(list(self.root.parent.glob("FunPayBOT-backup-*")))
        self.assertFalse(list(self.root.parent.glob(".funpay-update-*")))
        for name in self.personal:
            self.assertEqual((self.root / name).read_text(), "local")
        self.assertEqual((self.root / "funpay_bot/bootstrap.py").read_text(), "archive")
        updater.update(self.root)
        self.runner.action.assert_called_once_with("Stop")
        self.runner.start.assert_called_once()
        self.reply.assert_called_once()

    def test_rollback(self):
        self.runner.start.side_effect = [RuntimeError(), None]
        with self.assertRaises(RuntimeError):
            updater.update(self.root)
        self.assertEqual(self.runner.start.call_count, 2)
        self.assertEqual(self.runner.action.call_args_list, [call("Stop"), call("Stop")])
        self.assertEqual((self.root / "funpay_bot/bootstrap.py").read_text(), "FunPayBOT")
        self.assertFalse((self.root / updater.MARKER).exists())

    def test_cancel(self):
        self.reply.return_value = ""
        updater.update(self.root)
        self.runner.status.assert_not_called()
        self.assertFalse((self.root / updater.MARKER).exists())

    def test_stopped_service(self):
        self.runner.status.return_value = "stopped"
        updater.update(self.root)
        self.runner.action.assert_not_called()
        self.runner.start.assert_not_called()

    def test_dependency_failure(self):
        (self.src / "requirements.txt").write_text("changed")
        self.manifest()
        (self.root / ".venv").mkdir()
        (self.root / ".venv/old").touch()
        with patch("subprocess.run", side_effect=OSError()), self.assertRaises(OSError):
            updater.update(self.root)
        self.assertTrue((self.root / ".venv/old").exists())
        self.assertEqual((self.root / "requirements.txt").read_text(), "")

    def test_foreign_folder(self):
        (self.root / "main.py").write_text("other")
        with self.assertRaises(RuntimeError):
            updater.update(self.root)
        self.runner.status.assert_not_called()

    def test_manual_process(self):
        self.runner.status.return_value = "absent"
        guard = updater.SingleProcess(self.root / "data")
        self.addCleanup(guard.file.close)
        with self.assertRaises(RuntimeError):
            updater.update(self.root)
        self.assertFalse((self.root / updater.MARKER).exists())
