#!/usr/bin/env python3
"""门禁回归测试：覆盖率口径、70% 边界、Git 读失败不当放行、文档标题锚点校验。

前三条都是外部复现包实测出来的判定错误。脚本本身是 PowerShell，
所以用例通过子进程跑真实门禁，而不是复制一份逻辑来互相印证。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GATE = REPO / "scripts" / "check-coverage.ps1"
MARKERS = REPO / "scripts" / "check-conflict-markers.ps1"
DOC_LINKS = REPO / "scripts" / "check-doc-links.ps1"
PWSH = shutil.which("pwsh") or shutil.which("powershell")


def run_pwsh(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(
        [PWSH, "-NoLogo", "-NoProfile", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **kwargs,
    )


@unittest.skipUnless(PWSH, "本机没有 PowerShell")
class TestCoverageGate(unittest.TestCase):
    def _gate(self, covered_lines: int, covered_branches: int) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix="gate-fixture-") as temp:
            root = Path(temp)
            fixture = root / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "totals": {
                            "num_statements": 100,
                            "covered_lines": covered_lines,
                            "num_branches": 300,
                            "covered_branches": covered_branches,
                            "percent_covered": 89.5,
                        }
                    }
                ),
                encoding="utf-8",
            )
            producer = root / "producer.ps1"
            producer.write_text(
                "$i=[Array]::IndexOf($args,'-o')\n"
                "Copy-Item -LiteralPath $env:RTC_TEST_FIXTURE -Destination $args[$i+1]\n"
                "exit 0\n",
                encoding="utf-8",
            )
            env = dict(os.environ, RTC_TEST_FIXTURE=str(fixture))
            return run_pwsh(["-File", str(GATE), "-Python", str(producer)], env=env)

    def test_statement_below_threshold_is_rejected_even_if_combined_score_is_high(self):
        result = self._gate(79, 300)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_exact_branch_boundary_passes(self):
        result = self._gate(100, 210)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


@unittest.skipUnless(PWSH and shutil.which("git"), "本机没有 PowerShell 或 Git")
class TestConflictMarkerGate(unittest.TestCase):
    def _separator_gate(self, payload: bytes) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix="gate-separator-") as temp:
            root = Path(temp)
            (root / "scripts").mkdir()
            shutil.copy2(MARKERS, root / "scripts" / "check-conflict-markers.ps1")
            # Keep raw CRLF bytes in the tracked worktree fixture on every OS.
            (root / ".gitattributes").write_text("*.txt -text\n", encoding="utf-8")
            (root / "sample.txt").write_bytes(payload)
            for args in (
                ["git", "-c", "core.symlinks=false", "init", str(root)],
                ["git", "-C", str(root), "add", ".gitattributes", "sample.txt"],
            ):
                self.assertEqual(subprocess.run(args, capture_output=True).returncode, 0)
            env = dict(
                os.environ,
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="safe.directory",
                GIT_CONFIG_VALUE_0=str(root),
            )
            result = run_pwsh(["-File", str(root / "scripts" / "check-conflict-markers.ps1")], env=env)
            self.assertEqual((root / "sample.txt").read_bytes(), payload)
            return result

    def test_separator_blocks_with_lf_and_crlf(self):
        for ending in (b"\n", b"\r\n"):
            with self.subTest(ending=ending):
                result = self._separator_gate(ending.join([b"first", b"=======", b"last", b""]))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("sample.txt:2:=======", result.stderr)

    def test_separator_near_misses_stay_clean(self):
        for ending in (b"\n", b"\r\n"):
            with self.subTest(ending=ending):
                payload = ending.join([b"======", b"========", b"=======x", b"======= ", b"plain", b""])
                result = self._separator_gate(payload)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_git_read_error_is_not_treated_as_clean(self):
        with tempfile.TemporaryDirectory(prefix="gate-error-") as temp:
            wrapper = Path(temp) / "run.ps1"
            wrapper.write_text(
                "function global:git { $global:LASTEXITCODE = 128 }\n"
                f"& '{MARKERS}' @args\n"
                "exit $LASTEXITCODE\n",
                encoding="utf-8",
            )
            result = run_pwsh(["-File", str(wrapper)])
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_real_marker_still_blocks(self):
        with tempfile.TemporaryDirectory(prefix="gate-marker-") as temp:
            root = Path(temp)
            (root / "scripts").mkdir()
            shutil.copy2(MARKERS, root / "scripts" / "check-conflict-markers.ps1")
            (root / "README.md").write_text("<<<<<<< synthetic-marker\n", encoding="utf-8")
            for args in (
                ["git", "-c", "core.symlinks=false", "init", str(root)],
                ["git", "-C", str(root), "add", "README.md"],
            ):
                self.assertEqual(subprocess.run(args, capture_output=True).returncode, 0)
            env = dict(
                os.environ,
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="safe.directory",
                GIT_CONFIG_VALUE_0=str(root),
            )
            result = run_pwsh(["-File", str(root / "scripts" / "check-conflict-markers.ps1")], env=env)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)


@unittest.skipUnless(PWSH and shutil.which("git"), "本机没有 PowerShell 或 Git")
class TestDocAnchorGate(unittest.TestCase):
    def _gate(self, docs: dict[str, str]) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix="gate-anchor-") as temp:
            root = Path(temp)
            (root / "scripts").mkdir()
            shutil.copy2(DOC_LINKS, root / "scripts" / "check-doc-links.ps1")
            for name, content in docs.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            for args in (
                ["git", "-c", "core.symlinks=false", "init", str(root)],
                ["git", "-C", str(root), "add", *docs],
            ):
                self.assertEqual(subprocess.run(args, capture_output=True).returncode, 0)
            env = dict(
                os.environ,
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="safe.directory",
                GIT_CONFIG_VALUE_0=str(root),
            )
            return run_pwsh(["-File", str(root / "scripts" / "check-doc-links.ps1")], env=env)

    def test_valid_anchors_pass_with_github_slug_rules(self):
        result = self._gate(
            {
                "README.md": (
                    "# 总览\n\n"
                    "## 5. 校验入口\n\n"
                    "[页内](#5-校验入口) [跨文件](docs/guide.md#规范-说明) "
                    "[重复二](#重复标题-1)\n\n"
                    "## 重复标题\n\n## 重复标题\n\n"
                    "```md\n## 围栏里的标题\n```\n"
                ),
                "docs/guide.md": "# 规范 说明\n\n[返回](../README.md#总览)\n",
            }
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_broken_file_anchor_is_rejected(self):
        result = self._gate(
            {
                "README.md": "# 总览\n\n[目标](docs/guide.md#写错的锚点)\n",
                "docs/guide.md": "# 规范说明\n",
            }
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("README.md → docs/guide.md#写错的锚点", result.stderr)

    def test_broken_in_page_anchor_is_rejected(self):
        result = self._gate({"README.md": "# 总览\n\n[页内](#不存在的锚点)\n"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("README.md → #不存在的锚点", result.stderr)

    def test_fenced_heading_is_not_an_anchor(self):
        result = self._gate({"README.md": "# 总览\n\n[围栏](#围栏内的标题)\n\n```md\n## 围栏内的标题\n```\n"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("README.md → #围栏内的标题", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
