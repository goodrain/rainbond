"""Offline tests for the optional release-publish translation step."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

import yaml

import release
import translate_upgrade_notes as tr


TAG = "v6.14.0-release"
WORKSPACE, AGENT, SESSION, TASK, OTHER = [str(UUID(int=n)) for n in range(1, 6)]
ENV = {
    "RELEASE_MULTICA_TOKEN": "$RELEASE_MULTICA_TOKEN",
    "RELEASE_MULTICA_WORKSPACE_ID": WORKSPACE,
    "RELEASE_MULTICA_AGENT_ID": AGENT,
}


class TranslationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "notes.md"

    def translate(self, source, answer, env=ENV, feed=None):
        self.path.write_text(source, encoding="utf-8")
        self.send = Mock(return_value=answer)
        with patch.object(tr, "ask_multica", self.send), contextlib.redirect_stdout(io.StringIO()):
            tr.prepare(TAG, self.path, feed or [], env)
        return self.path.read_text(encoding="utf-8")

    # capability_id: rainbond.release.translate-upgrade-notes
    def test_translate_only_english_prose_preserving_structure_and_technical_values(self):
        source = ("## What's Changed\n* Fix startup of `rbd-api` by @user in https://github.com/goodrain/rainbond/pull/10\n"
                  "- 已支持 GitHub 登录\n- Support v6.13.1 and [the docs](https://example.org/v1)\n"
                  "```sh\necho unchanged\n```\n\n**Full Changelog**: https://github.com/goodrain/rainbond/compare/a...b\n")
        output = self.translate(source, '["修复 {{0}} 启动问题","支持 {{0}} 和 {{1}}"]')
        self.assertEqual(output, "* 修复 `rbd-api` 启动问题\n- 已支持 GitHub 登录\n"
                         "- 支持 v6.13.1 和 [the docs](https://example.org/v1)\n```sh\necho unchanged\n```\n")
        self.assertEqual(self.send.call_args.args[1], ["Fix startup of {{0}}", "Support {{0}} and {{1}}"])
        self.assertEqual(release.upgrade_entry(TAG, "2026-12-30", notes=output)["detail"]["body"], output.strip())

    def test_configured_multica_takes_priority_and_chinese_does_not_call_codex(self):
        configured = dict(ENV, CODEX_BASE_URL="https://configured.invalid/v1",
                          CODEX_API_KEY="$CODEX_API_KEY", CODEX_MODEL="configured-model")
        self.assertEqual(self.translate("Fix issue", '["修复问题"]', env=configured), "修复问题\n")
        self.send.assert_called_once()
        self.path.write_text("已修复此问题。")
        with patch.object(tr, "ask_codex") as codex:
            tr.prepare(TAG, self.path, [], {k: v for k, v in configured.items() if k.startswith("CODEX_")})
        codex.assert_not_called()

    def test_skip_chinese_missing_settings_and_existing_descriptions(self):
        for text, env, feed in [
            ("优化登录流程。", ENV, []), ("", ENV, []), ("https://example.org", ENV, []),
            ("Fix login", {}, []), ("Fix login", {"CODEX_MODEL": "model-only"}, []),
            ("Fix login", ENV, [release.upgrade_entry(TAG, "2026-12-30", notes="已审核")]),
        ]:
            with self.subTest(source=text):
                self.assertEqual(self.translate(text, "[]", env, feed), text)
                self.send.assert_not_called()

    def test_partial_or_unsafe_result_never_overwrites_original(self):
        original = "- Fix login\n- Fix `rbd-api`\n"
        for result in ("代理异常", "[]", '["登录修复"]', '["登录修复","丢失标记"]',
                       '["登录修复","多余标记{{0}}{{0}}"]', '["Login", "修复{{0}}"]',
                       '["登录修复","下载 https://example.org {{0}}"]', '["<img>","修复{{0}}"]',
                       '["登录修复", "修复\\n其他 {{0}}"]'):
            with self.subTest(result=result):
                self.assertEqual(self.translate(original, result), original)

    def test_network_failure_falls_back_without_logging_raw_error(self):
        self.path.write_text("Fix login\n")
        captured = io.StringIO()
        with patch.object(tr, "ask_multica", side_effect=TimeoutError("private diagnostic")), \
                contextlib.redirect_stdout(captured):
            tr.prepare(TAG, self.path, [], ENV)
        self.assertIn("::warning::", captured.getvalue())
        self.assertNotIn("private diagnostic", captured.getvalue())
        self.assertEqual(self.path.read_text(), "Fix login\n")

    def test_only_this_sessions_assistant_reply_is_accepted(self):
        message = {"role": "assistant", "chat_session_id": SESSION, "task_id": TASK, "content": '["登录修复"]'}
        replies = [{"id": SESSION, "workspace_id": WORKSPACE, "agent_id": AGENT},
                   {"task_id": TASK}, [dict(message, role="user"), dict(message, task_id=OTHER),
                                       dict(message, chat_session_id=OTHER)], [message]]
        with patch.object(tr, "request_json", side_effect=replies) as request, patch.object(tr.time, "sleep"):
            self.assertEqual(tr.ask_multica(TAG, ["Fix login"], ENV), message["content"])
        self.assertEqual(request.call_count, 4)
        self.assertEqual(request.call_args_list[0].args[0], "")
        self.assertEqual(request.call_args_list[1].args[0], "/" + SESSION + "/messages")
        for call in request.call_args_list[2:]:
            self.assertEqual(call.args[0], "/" + SESSION + "/messages")

    def test_no_available_agent_preserves_source_without_creating_a_session(self):
        self.path.write_text("Fix login")
        env = dict(ENV, RELEASE_MULTICA_AGENT_ID="")
        with patch.object(tr, "request_json", return_value=[]) as request:
            tr.prepare(TAG, self.path, [], env)
        self.assertEqual(self.path.read_text(), "Fix login")
        self.assertEqual([c.args[0] for c in request.call_args_list], ["/agents"])

    def test_no_redirects_and_no_unbounded_polling(self):
        self.assertIsNone(tr.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.org"))
        with patch.object(tr.time, "monotonic", side_effect=[0, 1, 2, 999]), \
                patch.object(tr, "request_json", side_effect=[{"id": SESSION, "workspace_id": WORKSPACE, "agent_id": AGENT},
                                                            {"task_id": TASK}, []]), patch.object(tr.time, "sleep"):
            with self.assertRaises(TimeoutError):
                tr.ask_multica(TAG, ["Fix login"], ENV)

    def test_reuse_configured_codex_when_multica_is_not_configured(self):
        env = {"CODEX_BASE_URL": "https://configured.invalid/v1/", "CODEX_API_KEY": "$CODEX_API_KEY",
               "CODEX_MODEL": "configured-model"}
        reply = {"status": "completed", "output": [{"type": "reasoning"}, {
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": '["修复登录失败问题"]'}]}]}
        self.path.write_text("- Fix login failure\n")
        with patch.object(tr, "send_json", return_value=reply) as send:
            tr.prepare(TAG, self.path, [], env)
        self.assertEqual(self.path.read_text(), "- 修复登录失败问题\n")
        url, headers, timeout, payload = send.call_args.args
        self.assertEqual(url, "https://configured.invalid/v1/responses")
        self.assertNotIn("X-Workspace-ID", headers)
        self.assertEqual(payload["model"], env["CODEX_MODEL"])
        self.assertFalse(payload["store"])
        self.assertNotIn("tools", payload)
        self.assertLessEqual(timeout, tr.TIMEOUT)

    def test_codex_rejects_non_https_endpoints_and_incomplete_responses(self):
        env = {"CODEX_BASE_URL": "http://configured.invalid", "CODEX_API_KEY": "$CODEX_API_KEY",
               "CODEX_MODEL": "configured-model"}
        with patch.object(tr, "send_json", return_value={"status": "incomplete"}) as send:
            with self.assertRaises(ValueError):
                tr.ask_codex(["Fix issue"], env)
            send.assert_not_called()
            env["CODEX_BASE_URL"] = "https://configured.invalid/v1"
            with self.assertRaises(ValueError):
                tr.ask_codex(["Fix issue"], env)

    def test_discover_idle_multica_agent_and_ignore_other_workspaces(self):
        agents = [{"id": OTHER, "workspace_id": WORKSPACE, "status": "idle", "runtime_availability": "offline"},
                  {"id": OTHER, "workspace_id": WORKSPACE, "status": "idle", "archived_at": "2026-01-01"},
                  {"id": OTHER, "workspace_id": OTHER, "status": "idle"},
                  {"id": AGENT, "workspace_id": WORKSPACE, "status": "idle", "runtime_availability": "online"}]
        responses = [[{"id": OTHER, "slug": "personal"}, {"id": WORKSPACE, "slug": "rainbond"}], agents,
                     {"id": SESSION, "workspace_id": WORKSPACE, "agent_id": AGENT}, {"task_id": TASK},
                     [{"chat_session_id": SESSION, "task_id": TASK, "role": "assistant", "content": '["登录修复"]'}]]
        with patch.object(tr, "request_json", side_effect=responses) as request:
            result = tr.ask_multica(TAG, ["Fix login"], {"RELEASE_MULTICA_TOKEN": ENV["RELEASE_MULTICA_TOKEN"]})
        self.assertEqual(result, '["登录修复"]')
        self.assertEqual(request.call_args_list[0].args[0], "/workspaces")
        self.assertEqual(request.call_args_list[1].args[0], "/agents")
        self.assertEqual(request.call_args_list[2].args[3]["agent_id"], AGENT)

    def test_ambiguous_workspaces_are_not_guessed(self):
        with patch.object(tr, "request_json", return_value=[{"id": WORKSPACE}, {"id": OTHER}]) as request:
            with self.assertRaises(ValueError):
                tr.ask_multica(TAG, ["Fix login"], {"RELEASE_MULTICA_TOKEN": ENV["RELEASE_MULTICA_TOKEN"]})
        self.assertEqual(request.call_count, 1)

    def test_translation_is_between_public_release_read_and_feed_generation(self):
        workflow = Path(__file__).resolve().parents[2] / ".github/workflows/release-publish.yml"
        jobs = yaml.safe_load(workflow.read_text())["jobs"]
        steps = jobs["prepare"]["steps"]
        read, translate, build = [next(i for i, step in enumerate(steps) if needle in step.get("run", ""))
                                  for needle in ("gh release view", "translate_upgrade_notes.py", "release.py upgrade-versions")]
        self.assertLess(read, translate)
        self.assertLess(translate, build)
        self.assertIn("goodrain/rainbond", steps[translate]["if"])
        self.assertEqual(set(steps[translate]["env"]), set(ENV) | {"CODEX_API_KEY", "CODEX_BASE_URL", "CODEX_MODEL"})
        self.assertNotIn("secrets.", steps[translate]["run"])
        self.assertIn("--notes-file", steps[build]["run"])
        self.assertEqual(jobs["publish"]["environment"], "release-publish")
