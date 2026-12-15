"""release_notes.py 的离线测试（只用标准库）：python -m unittest discover -s .github/scripts -p 'test_*.py'"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import release_notes as rn  # noqa: E402

GOOD = """# 更新日志

引言。

## [未发布]

## [1.2.0] - 2026-12-15

### 新增
- 多币种引擎。

### 修正
- 一个问题。

## [1.0.0] - 2026-10-17

首个公开版本。

### 新增
- 首发。
"""


class CheckTests(unittest.TestCase):
    def test_good_changelog(self):
        released = rn.check(GOOD)
        self.assertEqual([s["name"] for s in released], ["1.2.0", "1.0.0"])

    def test_repository_changelog_is_valid(self):
        path = HERE.parents[1] / "CHANGELOG.md"
        released = rn.check(path.read_text(encoding="utf-8"))
        self.assertTrue(released, "仓库的 CHANGELOG.md 至少要有一个已发布版本")

    def test_bad_version(self):
        with self.assertRaisesRegex(rn.ChangelogError, "X.Y.Z"):
            rn.check("## [1.2] - 2026-01-01\n- a\n")

    def test_missing_date(self):
        with self.assertRaisesRegex(rn.ChangelogError, "缺日期"):
            rn.check("## [1.2.0]\n- a\n")

    def test_bad_date(self):
        with self.assertRaisesRegex(rn.ChangelogError, "YYYY-MM-DD"):
            rn.check("## [1.2.0] - 2026-13-01\n- a\n")

    def test_date_must_be_plain_iso_form(self):
        for date in ("20261215", "2026-W50-2", "2026-12-1"):
            with self.subTest(date=date), self.assertRaisesRegex(rn.ChangelogError, "YYYY-MM-DD"):
                rn.check(f"## [1.2.0] - {date}\n- a\n")

    def test_unreleased_has_no_date(self):
        with self.assertRaisesRegex(rn.ChangelogError, "不写日期"):
            rn.check("## [未发布] - 2026-01-01\n\n## [1.0.0] - 2026-01-01\n- a\n")

    def test_unknown_category_in_unreleased(self):
        with self.assertRaisesRegex(rn.ChangelogError, "第 2 行"):
            rn.check("## [未发布]\n### 杂项\n- x\n\n## [1.0.0] - 2026-01-01\n- a\n")

    def test_order_and_duplicates(self):
        with self.assertRaisesRegex(rn.ChangelogError, "从新到旧"):
            rn.check("## [1.0.0] - 2026-01-01\n- a\n\n## [1.1.0] - 2026-02-01\n- b\n")
        with self.assertRaisesRegex(rn.ChangelogError, "从新到旧"):
            rn.check("## [1.0.0] - 2026-01-02\n- a\n\n## [1.0.0] - 2026-01-01\n- b\n")

    def test_semver_order_is_numeric(self):
        released = rn.check("## [1.10.0] - 2026-03-01\n- a\n\n## [1.9.0] - 2026-02-01\n- b\n")
        self.assertEqual([s["name"] for s in released], ["1.10.0", "1.9.0"])

    def test_dates_must_not_go_backwards(self):
        with self.assertRaisesRegex(rn.ChangelogError, "日期早于"):
            rn.check("## [1.1.0] - 2026-01-01\n- a\n\n## [1.0.0] - 2026-02-01\n- b\n")

    def test_empty_version(self):
        with self.assertRaisesRegex(rn.ChangelogError, "没有任何条目"):
            rn.check("## [1.0.0] - 2026-01-01\n\n### 新增\n")

    def test_unknown_category_reports_line(self):
        with self.assertRaisesRegex(rn.ChangelogError, "第 3 行"):
            rn.check("## [1.0.0] - 2026-01-01\n- a\n### 杂项\n- b\n")

    def test_unreleased_must_come_first(self):
        with self.assertRaisesRegex(rn.ChangelogError, "第一个"):
            rn.check("## [1.0.0] - 2026-01-01\n- a\n\n## [未发布]\n")

    def test_malformed_heading(self):
        with self.assertRaisesRegex(rn.ChangelogError, "二级标题"):
            rn.check("## 1.0.0\n- a\n")

    def test_heading_without_space_is_rejected(self):
        with self.assertRaisesRegex(rn.ChangelogError, "第 4 行"):
            rn.check("## [1.1.0] - 2026-02-01\n- a\n\n##[1.0.0] - 2026-01-01\n- b\n")

    def test_trailing_link_definitions_are_not_part_of_the_notes(self):
        text = (GOOD + "\n[1.2.0]: https://example.invalid/compare/v1.0.0...v1.2.0\n"
                "[1.0.0]:\n  https://example.invalid/v1.0.0\n")
        self.assertEqual([s["name"] for s in rn.check(text)], ["1.2.0", "1.0.0"])
        self.assertNotIn("example.invalid", rn.notes(text, "v1.0.0"))
        self.assertIn("首发", rn.notes(text, "v1.0.0"))

    def test_link_definitions_inside_a_version_are_kept(self):
        text = "## [1.0.0] - 2026-01-01\n- 见 [文档][d]\n\n[d]: https://example.invalid/doc\n\n- 末条\n"
        self.assertIn("[d]: https://example.invalid/doc", rn.notes(text, "v1.0.0"))

    def test_text_that_only_looks_like_a_definition_is_kept(self):
        text = "## [1.0.0] - 2026-01-01\n- a\n\n[Breaking]: removed X\n"
        self.assertIn("[Breaking]: removed X", rn.notes(text, "v1.0.0"))

    def test_code_fences_are_not_parsed(self):
        text = ("## [1.0.0] - 2026-01-01\n### 新增\n- a\n\n```bash\n## build\n### 杂项\n[x]: y\n```\n")
        self.assertEqual([s["name"] for s in rn.check(text)], ["1.0.0"])
        self.assertIn("## build", rn.notes(text, "v1.0.0"))
        self.assertIn("```", rn.notes(text, "v1.0.0").splitlines()[-1])


class NotesTests(unittest.TestCase):
    def test_extract_with_v_prefix(self):
        body = rn.notes(GOOD, "v1.2.0", repo="owner/name")
        self.assertTrue(body.startswith("发布日期：2026-12-15\n"))
        self.assertIn("### 新增\n- 多币种引擎。", body)
        self.assertIn("### 修正", body)
        self.assertNotIn("首发", body)
        self.assertIn("https://github.com/owner/name/blob/main/CHANGELOG.md", body)

    def test_extract_without_repo_has_no_link(self):
        body = rn.notes(GOOD, "1.0.0")
        self.assertIn("首个公开版本。", body)
        self.assertNotIn("CHANGELOG.md](", body)

    def test_missing_version(self):
        with self.assertRaisesRegex(rn.ChangelogError, "没有版本 9.9.9"):
            rn.notes(GOOD, "v9.9.9")

    def test_bad_requested_version(self):
        with self.assertRaisesRegex(rn.ChangelogError, "vX.Y.Z"):
            rn.notes(GOOD, "latest")


class MainTests(unittest.TestCase):
    def test_cli_writes_out_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            changelog = Path(tmp) / "CHANGELOG.md"
            changelog.write_text(GOOD, encoding="utf-8")
            out = Path(tmp) / "notes.md"
            printed = io.StringIO()   # 不让测试夹具的输出混进 Release 工作流日志
            with contextlib.redirect_stdout(printed):
                self.assertEqual(rn.main(["--changelog", str(changelog), "--check"]), 0)
                self.assertEqual(rn.main(["--changelog", str(changelog), "--version", "v1.0.0", "--out", str(out)]), 0)
            self.assertIn("2 个已发布版本", printed.getvalue())
            self.assertIn("首发", out.read_text(encoding="utf-8"))

    def test_cli_error_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            changelog = Path(tmp) / "CHANGELOG.md"
            changelog.write_text("## [1.0]\n", encoding="utf-8")
            printed = io.StringIO()
            with contextlib.redirect_stderr(printed):
                self.assertEqual(rn.main(["--changelog", str(changelog), "--check"]), 1)
            self.assertIn("错误：", printed.getvalue())


if __name__ == "__main__":
    unittest.main()
