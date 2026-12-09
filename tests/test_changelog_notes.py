import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import changelog_notes  # noqa: E402

SAMPLE = """# 变更记录

## [Unreleased]

### 计划
- 还没做的东西

## [0.3.0] - 2026-11-20

### 发布物
- `app-release.apk`
- SHA-256：`deadbeef`

### 新增
- 事件推送

### 修复
- 反连通道改为并发

## [0.2.0] - 2026-11-19

### 新增
- findall
"""


class ExtractSectionTest(unittest.TestCase):
    def test_段落边界止于下一个版本标题(self):
        section = changelog_notes.extract_section(SAMPLE, "0.3.0")
        self.assertIn("事件推送", section)
        self.assertIn("反连通道改为并发", section)
        self.assertNotIn("findall", section)
        self.assertNotIn("0.2.0", section)

    def test_段落不含版本标题行(self):
        section = changelog_notes.extract_section(SAMPLE, "0.3.0")
        self.assertNotIn("## [0.3.0]", section)

    def test_最后一个版本也能提取(self):
        section = changelog_notes.extract_section(SAMPLE, "0.2.0")
        self.assertIn("findall", section)

    def test_版本不存在返回None(self):
        self.assertIsNone(changelog_notes.extract_section(SAMPLE, "9.9.9"))

    def test_版本号按字面匹配不做前缀匹配(self):
        # 0.3 不能匹配到 0.3.0
        self.assertIsNone(changelog_notes.extract_section(SAMPLE, "0.3"))


class StripSubsectionsTest(unittest.TestCase):
    def test_删除发布物小节(self):
        section = changelog_notes.extract_section(SAMPLE, "0.3.0")
        cleaned = changelog_notes.strip_subsections(section, ("发布物",))
        self.assertNotIn("发布物", cleaned)
        self.assertNotIn("deadbeef", cleaned)
        self.assertIn("### 新增", cleaned)
        self.assertIn("### 修复", cleaned)

    def test_只删指定小节其余保留(self):
        section = changelog_notes.extract_section(SAMPLE, "0.3.0")
        cleaned = changelog_notes.strip_subsections(section, ("修复",))
        self.assertIn("事件推送", cleaned)
        self.assertNotIn("反连通道改为并发", cleaned)

    def test_小节删除后不吞掉后续同级内容(self):
        section = "### 发布物\n- x\n\n### 新增\n- y\n"
        cleaned = changelog_notes.strip_subsections(section, ("发布物",))
        self.assertEqual(cleaned.strip(), "### 新增\n- y")


class NotesForTest(unittest.TestCase):
    def test_返回清理后的正文(self):
        notes = changelog_notes.notes_for("0.3.0", SAMPLE)
        self.assertTrue(notes.startswith("### 新增"))
        self.assertNotIn("deadbeef", notes)
        self.assertFalse(notes.endswith("\n"))

    def test_版本缺失抛LookupError(self):
        with self.assertRaises(LookupError):
            changelog_notes.notes_for("9.9.9", SAMPLE)


class CliTest(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8")
        self.tmp.write(SAMPLE)
        self.tmp.close()

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_正常输出退出码0(self):
        rc = changelog_notes.main(["--version", "0.3.0", "--file", self.tmp.name])
        self.assertEqual(0, rc)

    def test_版本缺失退出码2(self):
        self.assertEqual(2, changelog_notes.main(["--version", "9.9.9", "--file", self.tmp.name]))

    def test_文件不存在退出码2(self):
        self.assertEqual(2, changelog_notes.main(["--version", "0.3.0", "--file", "不存在的文件.md"]))

    def test_真实仓库的每个版本都能提取(self):
        # 防回归：发版脚本依赖真实 CHANGELOG 的格式
        with open(changelog_notes.default_changelog(), encoding="utf-8") as handle:
            text = handle.read()
        for version in ("Unreleased", "0.3.0", "0.2.0", "0.1.0"):
            with self.subTest(version=version):
                self.assertTrue(changelog_notes.notes_for(version, text).strip())


if __name__ == "__main__":
    unittest.main()
