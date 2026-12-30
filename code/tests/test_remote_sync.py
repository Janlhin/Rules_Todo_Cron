#!/usr/bin/env python3
"""远端私有仓库同步的聚焦测试：假 git，不连任何外部服务。

运行：
    python code/tests/test_remote_sync.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from urllib.parse import quote

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_archive as archive  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_remote_sync as rs  # noqa: E402

NOW = datetime(2026, 12, 3, 9, 0, 0)
STATE = "state/.remote-sync-last.json"


class FakeGit:
    """记录每次调用的可控 git 壳；默认「有变化、推送成功」。"""

    def __init__(
        self,
        *,
        dirty: bool = True,
        fail_push: str | None = None,
        push_output: str = "",
        sha: str = "deadbeef1234",
    ):
        self.calls: list[tuple[list[str], Path]] = []
        self.dirty = dirty
        self.fail_push = fail_push
        self.push_output = push_output
        self.sha = sha

    def __call__(self, args: list[str], cwd: Path, timeout: int = 120) -> tuple[int, str]:
        self.calls.append((list(args), Path(cwd)))
        op = args[0]
        if op == "push":
            bad = bool(self.fail_push and self.fail_push in " ".join(args))
            return (1 if bad else 0), self.push_output
        if op == "status":
            return 0, "M  archive/rules/routines.json" if self.dirty else ""
        if op == "rev-parse":
            return 0, f"{self.sha}\n"
        if op == "--version":
            return 0, "git version test"
        return 0, ""


class RemoteSyncCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-rsync-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        (self.ws / "rules" / "routines.json").write_text("{}", encoding="utf-8")
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("GITHUB_TOKEN", "GITLAB_TOKEN", "HF_TOKEN"):
            os.environ.pop(name, None)
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.addCleanup(setattr, core, "WORKSPACE", self.old_ws)

    def cfg(self, remotes: list[dict], **extra) -> None:
        data: dict = {"targets": [], "remotes": remotes}
        data.update(extra)
        (self.ws / "rules" / "backup.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def state(self) -> dict:
        return json.loads((self.ws / STATE).read_text(encoding="utf-8"))

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = core.main(["--workspace", str(self.ws), "remote-sync", *args])
        return rc, out.getvalue(), err.getvalue()

    # ---------------------------------------------------------------- 配置

    def test_config_defaults_and_token_field_ignored(self):
        """默认值、禁用项、自定义 token_env；配置里的明文 token 必须被丢弃且不回显。"""
        self.cfg(
            [
                {"provider": "github", "repo": "me/priv", "token": "PLAINTEXT-LEAK"},
                {"provider": "gitlab", "repo": "g/r", "branch": "dev", "path": "snap", "enabled": False},
                {"provider": "huggingface", "repo": "u/h", "token_env": "MY_HF"},
                {"provider": "bitbucket", "repo": "x/y"},
            ]
        )
        configs, warnings = rs.remote_configs()
        self.assertEqual(len(configs), 3, "未知 provider 应被忽略")
        self.assertEqual(configs[0]["branch"], "main")
        self.assertEqual(configs[0]["path"], "archive")
        self.assertEqual(configs[0]["token_env"], "GITHUB_TOKEN")
        self.assertNotIn("token", configs[0], "token 不能进入归一化配置")
        self.assertEqual(
            (configs[1]["branch"], configs[1]["path"], configs[1]["enabled"]), ("dev", "snap", False)
        )
        self.assertEqual(configs[2]["token_env"], "HF_TOKEN", "未获可信批准时回落默认 env")

        with mock.patch.dict(os.environ, {"RTC_REMOTE_TOKEN_ENV": "MY_HF"}):
            approved, _ = rs.remote_configs()
        self.assertEqual(approved[2]["token_env"], "MY_HF", "可信环境变量批准后才允许自定义 env")

        blob = "\n".join(warnings)
        self.assertNotIn("PLAINTEXT-LEAK", blob, "告警不能回显误写的 token")
        self.assertTrue(any("token" in w for w in warnings))

    def test_unsafe_path_falls_back(self):
        self.cfg([{"provider": "github", "repo": "a/b", "path": "../../escape"}])
        configs, warnings = rs.remote_configs()
        self.assertEqual(configs[0]["path"], "archive")
        self.assertTrue(any("path" in w for w in warnings))
        self.assertTrue(rs.has_remotes())

    # ---------------------------------------------------------------- URL

    def test_url_normalization_three_providers(self):
        secret = "SUPERSECRET123"
        base = {"branch": "main", "path": "archive", "enabled": True, "token_env": "TOKEN_FOR_TEST"}
        cases = [
            ({"provider": "github", "repo": "me/priv"}, "x-access-token", "github.com/me/priv.git"),
            (
                {"provider": "gitlab", "repo": "https://gitlab.example.com/group/sub/repo.git"},
                "oauth2",
                "gitlab.example.com/group/sub/repo.git",
            ),
            (
                {"provider": "huggingface", "repo": "git@huggingface.co:me/hf.git"},
                "user",
                "huggingface.co/me/hf.git",
            ),
        ]
        with mock.patch.dict(os.environ, {"RTC_REMOTE_ALLOWED_HOSTS": "gitlab.example.com"}):
            for item, user, suffix in cases:
                cfg = {**base, **item}
                url = rs.push_url(cfg, secret)
                self.assertTrue(url.startswith(f"https://{user}:"))
                self.assertTrue(url.endswith(f"@{suffix}"), url)
                self.assertIn(quote(secret, safe=""), url)
                shown = rs.display_url(cfg)
                self.assertIn(":***@", shown)
                self.assertNotIn(secret, shown)

    def test_redact_handles_plain_and_encoded(self):
        secret = "a/b+c=d"
        raw = f"fatal: https://x:{secret}@github.com/a/b.git and {quote(secret, safe='')}"
        self.assertNotIn(secret, rs.redact(raw, [secret]))
        self.assertNotIn(quote(secret, safe=""), rs.redact(raw, [secret]))

    # ---------------------------------------------------------------- dry-run

    def test_dry_run_never_touches_git_or_state(self):
        self.cfg([{"provider": "github", "repo": "me/priv"}])
        os.environ["GITHUB_TOKEN"] = "SUPERSECRET123"
        fake = FakeGit(dirty=True, fail_push="me/priv")
        with mock.patch.object(rs, "_git", fake), mock.patch.object(archive, "_git", fake):
            rc, out, err = self.run_cli("--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertEqual(fake.calls, [], "dry-run 连 git 都不能调")
        self.assertFalse((self.ws / STATE).exists())
        self.assertIn(":***@", out, "dry-run 输出必须脱敏")
        self.assertNotIn("SUPERSECRET123", out + err)

    # ---------------------------------------------------------------- 隔离 / 脱敏

    def test_one_remote_failure_does_not_block_others(self):
        self.cfg(
            [
                {"provider": "github", "repo": "me/bad"},
                {"provider": "gitlab", "repo": "me/good"},
                {"provider": "huggingface", "repo": "me/hf"},
            ]
        )
        os.environ["GITHUB_TOKEN"] = "TOK1"
        os.environ["GITLAB_TOKEN"] = "TOK2"
        os.environ["HF_TOKEN"] = "TOK3"
        fake = FakeGit(dirty=True, fail_push="me/bad", push_output="remote: denied")
        p = mock.patch.object(rs, "_git", fake)
        p.start()
        try:
            errors = rs.sync_all(NOW)
        finally:
            p.stop()
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("me/bad", errors[0])
        results = {r["key"]: r for r in self.state()["results"]}
        self.assertEqual(results["github:me/bad"]["status"], "failed")
        self.assertEqual(results["gitlab:me/good"]["status"], "ok")
        self.assertEqual(results["huggingface:me/hf"]["status"], "ok")
        self.assertEqual(results["gitlab:me/good"]["last_ok_at"], NOW.isoformat(timespec="seconds"))
        self.assertIsNone(results["github:me/bad"]["last_ok_at"], "失败那家不该记成功时间")

    def test_token_never_leaks_to_logs_or_state(self):
        secret = "TOKEN-DO-NOT-LEAK"
        self.cfg([{"provider": "github", "repo": "me/priv"}])
        os.environ["GITHUB_TOKEN"] = secret
        cfg_before = (self.ws / "rules" / "backup.json").read_bytes()
        leak = f"fatal: unable to access https://x-access-token:{secret}@github.com/me/priv.git"
        fake = FakeGit(dirty=True, fail_push="me/priv", push_output=leak)
        p = mock.patch.object(rs, "_git", fake)
        p.start()
        try:
            errors = rs.sync_all(NOW)
            rc, out, err = self.run_cli()
        finally:
            p.stop()
        self.assertEqual(rc, 3)
        blob = "\n".join(errors) + out + err + (self.ws / STATE).read_text(encoding="utf-8")
        blob += (self.ws / "rules" / "backup.json").read_text(encoding="utf-8")
        self.assertNotIn(secret, blob, "token 出现在日志/配置/状态文件里")
        self.assertIn("***", blob)
        self.assertEqual((self.ws / "rules" / "backup.json").read_bytes(), cfg_before, "同步过程不能改配置")

    def test_missing_token_is_reported_not_silent(self):
        self.cfg([{"provider": "github", "repo": "me/priv"}])
        fake = FakeGit()
        p = mock.patch.object(rs, "_git", fake)
        p.start()
        try:
            errors = rs.sync_all(NOW)
        finally:
            p.stop()
        self.assertEqual(len(errors), 1)
        self.assertIn("GITHUB_TOKEN", errors[0])
        self.assertEqual(self.state()["results"][0]["status"], "skipped")
        self.assertFalse([c for c in fake.calls if c[0][0] == "push"])

    # ---------------------------------------------------------------- 状态 / 幂等

    def test_state_write_is_atomic(self):
        real_replace = os.replace
        with mock.patch.object(rs.os, "replace", wraps=real_replace) as rep:
            rs.write_state({"hello": "world"})
        rep.assert_called_once()
        self.assertEqual(Path(rep.call_args.args[1]), self.ws / STATE)
        self.assertEqual(self.state(), {"hello": "world"})
        self.assertEqual(list((self.ws / "state").glob(".remote-sync-last.*.tmp")), [])

        with (
            mock.patch.object(rs.os, "replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            rs.write_state({"x": 1})
        self.assertEqual(self.state(), {"hello": "world"}, "写失败时旧状态必须完好")
        self.assertEqual(list((self.ws / "state").glob(".remote-sync-last.*.tmp")), [], "临时文件要清掉")

    def test_idempotent_skip_when_no_changes(self):
        self.cfg([{"provider": "github", "repo": "me/priv"}])
        os.environ["GITHUB_TOKEN"] = "TOK"
        first = FakeGit(dirty=True)
        p = mock.patch.object(rs, "_git", first)
        p.start()
        try:
            self.assertEqual(rs.sync_all(NOW), [])
        finally:
            p.stop()
        self.assertEqual(self.state()["results"][0]["status"], "ok")

        second = FakeGit(dirty=False)
        p = mock.patch.object(rs, "_git", second)
        p.start()
        try:
            self.assertEqual(rs.sync_all(NOW), [])
        finally:
            p.stop()
        self.assertEqual(self.state()["results"][0]["status"], "skipped")
        self.assertFalse([c for c in second.calls if c[0][0] == "push"], "没变化就不该再 push")
        self.assertEqual(self.state()["results"][0]["last_ok_at"], NOW.isoformat(timespec="seconds"))

    def test_failed_push_is_retried_when_content_unchanged(self):
        """push 失败后工作区变干净：必须重试未发送的 commit，成功后才恢复幂等跳过。"""
        self.cfg([{"provider": "github", "repo": "me/priv"}])
        os.environ["GITHUB_TOKEN"] = "TOK"
        sha = "unsent1234"

        first = FakeGit(dirty=True, fail_push="me/priv", push_output="network down", sha=sha)
        with mock.patch.object(rs, "_git", first):
            errors = rs.sync_all(NOW)
        self.assertEqual(len(errors), 1, errors)
        self.assertEqual(self.state()["results"][0]["status"], "failed")
        self.assertEqual(self.state()["results"][0]["sha"], sha)
        self.assertIsNone(self.state()["results"][0]["last_ok_sha"])

        second = FakeGit(dirty=False, sha=sha)
        with mock.patch.object(rs, "_git", second):
            self.assertEqual(rs.sync_all(NOW), [])
        pushes = [c for c in second.calls if c[0][0] == "push"]
        self.assertEqual(len(pushes), 1, "内容没变也必须重试未推送的 commit")
        self.assertEqual([c for c in second.calls if c[0][0] == "commit"], [], "不该重复 commit")
        rec = self.state()["results"][0]
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["last_ok_sha"], sha)

        third = FakeGit(dirty=False, sha=sha)
        with mock.patch.object(rs, "_git", third):
            self.assertEqual(rs.sync_all(NOW), [])
        self.assertEqual([c for c in third.calls if c[0][0] == "push"], [], "成功后应恢复跳过")
        self.assertEqual(self.state()["results"][0]["status"], "skipped")

    def test_retry_compares_head_with_older_last_ok_sha(self):
        """即使有过成功推送，HEAD 仍领先于记账 sha 的未推送 commit 也必须重试。"""
        self.cfg([{"provider": "github", "repo": "me/priv"}])
        os.environ["GITHUB_TOKEN"] = "TOK"
        rs.write_state(
            {
                "at": NOW.isoformat(timespec="seconds"),
                "results": [
                    {
                        "key": "github:me/priv",
                        "provider": "github",
                        "repo": "me/priv",
                        "status": "failed",
                        "last_ok_sha": "older1234",
                    }
                ],
            }
        )
        fake = FakeGit(dirty=False, sha="newer5678")
        with mock.patch.object(rs, "_git", fake):
            self.assertEqual(rs.sync_all(NOW), [])
        self.assertEqual(len([c for c in fake.calls if c[0][0] == "push"]), 1)
        self.assertEqual(self.state()["results"][0]["last_ok_sha"], "newer5678")

    def test_provider_filter_and_status(self):
        self.cfg(
            [
                {"provider": "github", "repo": "me/gh"},
                {"provider": "gitlab", "repo": "me/gl"},
            ]
        )
        os.environ["GITHUB_TOKEN"] = "TOK1"
        os.environ["GITLAB_TOKEN"] = "TOK2"
        fake = FakeGit(dirty=True)
        p = mock.patch.object(rs, "_git", fake)
        p.start()
        try:
            rc, out, err = self.run_cli("--provider", "github")
            pushes = [c for c in fake.calls if c[0][0] == "push"]
            self.assertEqual(rc, 0, err)
            self.assertEqual(len(pushes), 1, "--provider 应只推一家")
            self.assertIn("me/gh", " ".join(pushes[0][0]))
            rc2, out2, _ = self.run_cli("--status")
            self.assertEqual(rc2, 0)
            self.assertIn("github", out2)
            self.assertIn("gitlab", out2)
        finally:
            p.stop()

    # ---------------------------------------------------------------- 接入 daily_backup

    def test_daily_backup_routes_remote_errors(self):
        self.cfg([{"provider": "github", "repo": "me/priv"}])
        os.environ["GITHUB_TOKEN"] = "TOK"
        fake = FakeGit(dirty=True, fail_push="me/priv", push_output="denied")
        p = mock.patch.object(rs, "_git", fake)
        p.start()
        try:
            lines = archive.daily_backup(NOW)
            self.assertEqual(len(lines), 1, lines)
            self.assertIn("远端", lines[0])
            self.assertTrue((self.ws / STATE).is_file())
            mark = json.loads((self.ws / "state" / ".backup-last.json").read_text(encoding="utf-8"))
            self.assertTrue(any("远端" in e for e in mark["errors"]))
        finally:
            p.stop()


if __name__ == "__main__":
    unittest.main()
