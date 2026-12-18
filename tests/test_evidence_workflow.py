import asyncio
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from maa_analyzer.config.defaults import default_config
from maa_analyzer.config.loader import validate_common_config
from maa_analyzer.core.llm import ChatMessage, ToolCall
from maa_analyzer.platform import GroupFileMetadata, GroupMessageEvent, GroupUploadNotice
from maa_analyzer.runtime import MaaWorkflowRuntime


def _settings():
    cfg = default_config()
    cfg["llm"]["providers"][0]["api_key"] = "test-key"
    profile = cfg["bot"]["configs"]["默认"]
    profile["listen_groups"] = ["123"]
    profile["project"]["archive_match_mode"] = "any"
    profile["project"]["repo"]["url"] = ""
    profile["report"]["render"] = "text"
    profile["settings"].update(
        send_progress_message=False, send_summary=True, followup_enabled=True,
        history_enabled=True, file_list_delay_seconds=0,
    )
    return cfg


def _write_failure_fixture(path):
    entries = [
        ("Tasker.Task.Starting", {"task_id": 1, "entry": "StartUp"}),
        ("Node.PipelineNode.Starting", {"task_id": 1, "node_id": 1, "name": "StartUp"}),
        ("Node.PipelineNode.Failed", {"task_id": 1, "node_id": 1, "name": "StartUp"}),
        ("Tasker.Task.Failed", {"task_id": 1, "entry": "StartUp"}),
    ]
    lines = [
        f"[2026-01-01 12:00:0{line}.000][INF][Px1][Tx1][Fixture] "
        f"!!!OnEventNotify!!! [handle=0x1][msg={event}][details={json.dumps(details)}]"
        for line, (event, details) in enumerate(entries)
    ]
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("maafw.log", "\n".join(lines) + "\n")


class EvidenceWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_and_missing_cli_leave_runtime_available(self):
        with tempfile.TemporaryDirectory() as data_dir:
            cfg = _settings()
            runtime = MaaWorkflowRuntime(
                port=AsyncMock(), cfg=cfg, data_dir=data_dir,
                llm=Mock(describe_all=lambda: []), background_services=False,
            )
            with patch("maa_analyzer.runtime.MaaEvidenceCLI.probe", new_callable=AsyncMock) as probe:
                self.assertIsNone(await runtime._resolve_tool_provider())
                probe.assert_not_awaited()
            cfg["maa_evidence"].update(enabled=True, executable="missing-test-maa-evidence")
            with self.assertLogs("Maa.Runtime", level="WARNING") as log:
                await runtime.start()
            try:
                self.assertTrue(runtime.running)
                self.assertIsNone(runtime.analyzer._tool_provider)
                self.assertIn("使用内置诊断工具", "\n".join(log.output))
            finally:
                await runtime.stop()

    async def test_cli_subprocess_errors_do_not_prevent_startup(self):
        for error in (NotImplementedError(), RuntimeError("Event loop is closed")):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as data_dir:
                cfg = _settings()
                cfg["maa_evidence"].update(enabled=True, executable=sys.executable)
                runtime = MaaWorkflowRuntime(
                    port=AsyncMock(), cfg=cfg, data_dir=data_dir,
                    llm=Mock(describe_all=lambda: []), background_services=False,
                )
                try:
                    with (
                        patch(
                            "maa_analyzer.features.maa.evidence_tools.asyncio.create_subprocess_exec",
                            side_effect=error,
                        ) as spawn,
                        self.assertLogs("Maa.Runtime", level="WARNING") as log,
                    ):
                        await runtime.start()
                    spawn.assert_awaited_once()
                    self.assertTrue(runtime.running)
                    self.assertIsNone(runtime.analyzer._tool_provider)
                    self.assertIn("使用内置诊断工具", log.output[0])
                    self.assertIn(type(error).__name__, log.output[0])
                finally:
                    await runtime.stop()

    async def test_cli_probe_cancellation_propagates(self):
        with tempfile.TemporaryDirectory() as data_dir:
            cfg = _settings()
            cfg["maa_evidence"]["enabled"] = True
            runtime = MaaWorkflowRuntime(
                port=AsyncMock(), cfg=cfg, data_dir=data_dir, background_services=False,
            )
            with (
                patch("maa_analyzer.runtime.MaaEvidenceCLI.probe", side_effect=asyncio.CancelledError),
                self.assertRaises(asyncio.CancelledError),
            ):
                await runtime._resolve_tool_provider()

    def test_invalid_evidence_configuration(self):
        cfg = _settings()
        cfg["maa_evidence"] = {"enabled": "false", "executable": ""}
        errors = validate_common_config(cfg)
        self.assertTrue(any("maa_evidence.enabled" in error for error in errors))
        self.assertTrue(any("maa_evidence.executable" in error for error in errors))

    @unittest.skipUnless(shutil.which("maa-evidence"), "MaaEvidenceKit CLI is optional")
    async def test_group_upload_archive_and_quoted_followup_use_real_cli(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        fixture = root / "fixture.zip"
        _write_failure_fixture(fixture)
        cfg = _settings()
        cfg["maa_evidence"]["enabled"] = True
        port = AsyncMock()
        port.send_message.side_effect = ["report-1", "followup-1"]

        async def download(_url, target, **_kwargs):
            shutil.copyfile(fixture, target)
            return fixture.stat().st_size

        port.download_url.side_effect = download
        evidence_ids = {}
        details_by_phase = {}

        async def chat(_config, messages, *, tools, phase, **_kwargs):
            names = {item["function"]["name"] for item in tools}
            self.assertIn("maa_evidence_inspect", names)
            self.assertIn("maa_evidence_query", names)
            self.assertIn("本轮重新提取，再用 maa_evidence_query", messages[0]["content"])
            results = [msg for msg in messages if msg["role"] == "tool"]
            if not results:
                return ChatMessage(tool_calls=[ToolCall(id="inspect", name="maa_evidence_inspect")])
            payload = json.loads(results[-1]["content"])
            if results[-1]["tool_call_id"] == "inspect":
                candidates = [item for group in payload["notableEvidence"] for item in group["identities"]]
                evidence_id = next(
                    item["id"] for item in candidates if "Pipeline node StartUp" in item["summary"]
                )
                evidence_ids[phase] = evidence_id
                requested_id = evidence_ids["analysis"]
                return ChatMessage(tool_calls=[ToolCall(
                    id="query", name="maa_evidence_query", arguments={"evidence_id": requested_id},
                    raw_arguments=json.dumps({"evidence_id": requested_id}),
                )])
            details_by_phase[phase] = payload["source"]
            return ChatMessage(content=(
                "## 概览\nStartUp 执行失败。\n\n关键证据：\n"
                f"maafw.log:3，{evidence_ids[phase]}。\n\n## 建议\n核对节点执行。"
            ))

        llm = Mock(chat=AsyncMock(side_effect=chat), configured=True)
        llm.describe_all.return_value = []
        llm.input_budget.return_value = 48000
        llm.session_summary.return_value = {}
        runtime = MaaWorkflowRuntime(
            port=port, cfg=cfg, data_dir=root / "data", llm=llm, background_services=False,
        )
        await runtime.start()
        self.addAsyncCleanup(runtime.stop)
        self.assertTrue(await runtime.service.handle_platform_event(GroupUploadNotice(
            "123", "456", GroupFileMetadata(
                file_id="archive", name="MaaXXX-log.zip", size=fixture.stat().st_size,
                url="https://example.invalid/fixture.zip",
            ),
        )))
        self.assertIn("analysis", details_by_phase)
        session = runtime.followup.by_message_id("report-1", "默认")
        self.assertTrue(Path(session.archive.extract_dir).is_dir())
        question = f"解释证据 {evidence_ids['analysis']}"
        self.assertTrue(await runtime.service.handle_platform_event(GroupMessageEvent(
            group_id="123", user_id="456", message_id="question-1", reply_id="report-1",
            text=question, segments=[
                {"type": "reply", "data": {"id": "report-1"}},
                {"type": "text", "data": {"text": question}},
            ],
        )))
        self.assertEqual(evidence_ids["analysis"], evidence_ids["followup"])
        self.assertEqual(details_by_phase["followup"]["path"], "maafw.log")
        self.assertEqual(details_by_phase["followup"]["line"], 3)
