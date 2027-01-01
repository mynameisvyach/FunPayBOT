import sys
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

    def test_quick_update_preserves_stopped_service_without_prompt(self):
        import setup_github

        self.runner.status.return_value = "stopped"
        self.enterContext(patch.dict("os.environ", FUNPAY_QUICK_YES="1"))
        self.enterContext(patch.object(sys, "argv", ["setup_github.py", "--directory", str(self.root)]))
        is_dir = Path.is_dir
        self.enterContext(patch.object(Path, "is_dir", lambda p: str(p) == "/run/systemd/system" or is_dir(p)))
        self.enterContext(patch.object(setup_github, "download", return_value=self.src))
        run = self.enterContext(patch("subprocess.run"))
        setup_github.install()
        run.assert_called_once_with(
            [sys.executable, "-B", str(self.src / "update_bot.py"), str(self.root), "--yes"],
            cwd=self.src, check=True,
        )
        updater.update(self.root, yes=True)
        self.reply.assert_not_called()
        self.runner.start.assert_not_called()
        self.assertEqual((self.root / "funpay_bot/bootstrap.py").read_text(), "archive")

    @unittest.skipUnless(sys.platform.startswith("linux"), "systemd")
    def test_quick_install_enables_service_and_linger_without_prompt(self):
        from funpay_bot import service

        (self.root / ".venv/bin").mkdir(parents=True)
        (self.root / ".venv/bin/python").touch()
        ctl = ["systemctl", "--user"]
        self.enterContext(patch.dict("os.environ", FUNPAY_QUICK_YES="1"))
        self.enterContext(patch.object(service, "ROOT", self.root))
        self.enterContext(patch.object(service, "systemd", return_value=(ctl, self.root / service.NAME)))
        self.enterContext(patch("pwd.getpwuid")).return_value.pw_name = "test-quick-user"
        self.enterContext(patch("time.sleep"))
        run = self.enterContext(patch("subprocess.run"))
        run.return_value.returncode = 1
        service.linux()
        run.assert_any_call([*ctl, "enable", service.NAME], check=True)
        run.assert_any_call(["sudo", "loginctl", "enable-linger", "test-quick-user"], check=True)
        self.reply.assert_not_called()
