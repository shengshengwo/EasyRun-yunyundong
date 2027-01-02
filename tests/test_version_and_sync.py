"""版本一致性、配置兼容与 Android 内嵌后端副本同步校验。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from easyrun import __version__
from easyrun.config import AppConfig, ConfigStore

ROOT = Path(__file__).resolve().parents[1]


def text(relative: str) -> str:
    return (ROOT / relative).read_text("utf-8")


def py_files(base: Path) -> dict[str, Path]:
    return {
        path.relative_to(base).as_posix(): path
        for path in base.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    }


class VersionAndSyncTests(unittest.TestCase):
    def test_current_version_line_is_consistent(self) -> None:
        # 版本号变更必须先得到维护者明确同意；此测试是同步闸门，不是自动升级器。
        self.assertEqual(__version__, "1.1.0")
        version_info = text("tools/version_info.txt")
        self.assertIn('StringStruct("FileVersion", "1.1.0.0")', version_info)
        self.assertIn('StringStruct("ProductVersion", "1.1.0.0")', version_info)
        gradle = text("android/app/build.gradle.kts")
        self.assertRegex(gradle, r"versionCode\s*=\s*9\b")
        self.assertIn('versionName = "1.1.0"', gradle)
        html = text("easyrun/web/static/index.html")
        self.assertGreaterEqual(html.count("data-app-version>EASYRUN 1.1.0<"), 2)
        self.assertIn('User-Agent": "EasyRun/1.1.0"', text("easyrun/amap.py"))
        self.assertIn("badge/version-1.1.0-", text("README.md"))
        self.assertRegex(text("CHANGELOG.md"), r"(?m)^## v1\.1\.0 · ")
        example = json.loads(text("config.example.json"))
        self.assertTrue(example["face_auto_enroll"])

    def test_android_embedded_python_matches_source(self) -> None:
        source = py_files(ROOT / "easyrun")
        embedded = py_files(ROOT / "android" / "app" / "src" / "main" / "python" / "easyrun")
        self.assertEqual(set(source), set(embedded),
                         "Android 内嵌 easyrun 文件列表与源码不一致，请按 android/README.md 同步")
        for relative in sorted(source):
            with self.subTest(relative=relative):
                self.assertEqual(source[relative].read_bytes(), embedded[relative].read_bytes())

    def test_android_file_chooser_uses_the_nested_webchrome_params_type(self) -> None:
        # FileChooserParams 是 WebChromeClient 的嵌套类，不是 android.webkit 顶层类。
        java = text("android/app/src/main/java/com/easyrun/app/MainActivity.java")
        self.assertNotIn("import android.webkit.FileChooserParams;", java)
        self.assertIn("WebChromeClient.FileChooserParams params", java)

    def test_face_auto_enroll_defaults_true_and_persists(self) -> None:
        default = AppConfig()
        self.assertTrue(default.face_auto_enroll)
        self.assertTrue(default.public_dict()["faceAutoEnroll"])
        storage = default.to_storage_dict()
        storage.pop("face_auto_enroll")
        self.assertTrue(AppConfig.from_mapping(storage).face_auto_enroll)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            store = ConfigStore(path)
            store.update_face_auto_enroll(False)
            self.assertFalse(ConfigStore(path).config.face_auto_enroll)
            saved = json.loads(path.read_text("utf-8"))
            self.assertFalse(saved["face_auto_enroll"])


if __name__ == "__main__":
    unittest.main()
