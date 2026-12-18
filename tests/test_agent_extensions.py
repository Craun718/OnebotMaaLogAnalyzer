import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from maa_analyzer.core.llm import ChatMessage, ToolCall
from maa_analyzer.core.models import AnalysisSettings
from maa_analyzer.features.maa.agent_extensions import AgentTool
from maa_analyzer.features.maa.analyzer import MaaAnalyzer


class AgentExtensionTests(unittest.IsolatedAsyncioTestCase):
    def make_analyzer(self, callback):
        definitions = {"type": "object", "properties": {"key": {"type": "string"}}}
        self.cleanup = Mock()
        self.contexts = []

        def tools(context):
            self.contexts.append(context)
            context.resources.callback(self.cleanup)
            return [
                AgentTool("log_read_file", "collision", definitions, callback),
                AgentTool("lookup", "look up evidence", definitions, callback, usage="query by key"),
                AgentTool("lookup", "duplicate", definitions, AsyncMock()),
            ]

        self.skill = Mock()
        self.skill.instructions.side_effect = lambda config, phase: f"skill {config} {phase}"
        self.requests = []

        async def chat(_, messages, **kwargs):
            self.requests.append((list(messages), kwargs))
            if len(self.requests) % 2:
                return ChatMessage(tool_calls=[
                    ToolCall(id="one", name="lookup", arguments={"key": "x"}),
                ])
            return ChatMessage(content="answer")

        llm = Mock(chat=chat)
        analyzer = MaaAnalyzer(Mock(configs={}), llm, skill_provider=self.skill, tool_provider=Mock(tools=tools))
        analyzer._llm_cfg = Mock(return_value=None)
        analyzer._context_budget = Mock(return_value=16000)
        analyzer._prepare_output = AsyncMock(return_value=([], "answer", b"", ""))
        return analyzer

    async def test_analysis_and_followup_each_bind_tools_and_skill(self):
        callback = AsyncMock(return_value="evidence")
        analyzer = self.make_analyzer(callback)
        settings = AnalysisSettings()
        self.assertEqual(
            await analyzer._run_tool_analysis("alpha", settings, "input", None), "answer",
        )
        followup = await analyzer._answer_followup_inner(
            settings=settings, messages=[], question="why", config_name="beta",
        )
        self.assertEqual(followup.text, "answer")
        for index, (config, phase) in enumerate([("alpha", "analysis"), ("beta", "followup")]):
            messages, kwargs = self.requests[index * 2]
            prompt = messages[0]["content"]
            self.assertIn(f"skill {config} {phase}", prompt)
            self.assertIn("lookup：look up evidence", prompt)
            self.assertIn("query by key", prompt)
            self.assertNotIn("duplicate", prompt)
            self.assertEqual([tool["function"]["name"] for tool in kwargs["tools"]], ["lookup"])
            self.assertNotIn("usage", kwargs["tools"][0]["function"])
            self.assertEqual(self.requests[index * 2 + 1][0][-1]["content"], "evidence")
        self.assertEqual([(ctx.config_name, ctx.phase) for ctx in self.contexts], [
            ("alpha", "analysis"), ("beta", "followup"),
        ])
        self.assertEqual(callback.await_count, 2)
        callback.assert_awaited_with({"key": "x"})
        self.assertEqual(self.cleanup.call_count, 2)

    async def test_extension_failure_is_a_tool_response(self):
        cases = [
            (AsyncMock(side_effect=ValueError("private")), "失败"),
            (AsyncMock(side_effect=asyncio.TimeoutError()), "超时"),
            (AsyncMock(return_value=123), "失败"),
        ]
        for callback, message in cases:
            with self.subTest(message=message):
                analyzer = self.make_analyzer(callback)
                self.skill.instructions.side_effect = ValueError("private")
                await analyzer._run_tool_analysis("alpha", AnalysisSettings(), "input", None)
                self.assertNotIn("诊断 Skill", self.requests[0][0][0]["content"])
                self.assertIn(message, self.requests[1][0][-1]["content"])
                self.assertNotIn("private", self.requests[1][0][-1]["content"])

    async def test_extension_timeout_uses_call_cap_and_stage_reserve(self):
        for stage_deadline, expected_timeout in [(300, 120), (30, 15)]:
            with self.subTest(stage_deadline=stage_deadline):
                analyzer = self.make_analyzer(AsyncMock(return_value="evidence"))
                with (
                    patch("maa_analyzer.features.maa.analyzer.time", SimpleNamespace(monotonic=lambda: 0)),
                    patch("maa_analyzer.features.maa.analyzer.asyncio.wait_for", wraps=asyncio.wait_for) as wait,
                ):
                    answer = await analyzer._run_tool_analysis(
                        "alpha", AnalysisSettings(), "input", None,
                        stage_deadline=stage_deadline,
                    )
                self.assertEqual(answer, "answer")
                self.assertEqual(wait.call_args.kwargs["timeout"], expected_timeout)

    async def test_exhausted_tool_budget_skips_remaining_calls_and_converges(self):
        clock = Mock(return_value=0)

        async def run_until_cutoff(_arguments):
            clock.return_value = 15
            raise asyncio.TimeoutError()

        callback = AsyncMock(side_effect=run_until_cutoff)
        analyzer = self.make_analyzer(callback)
        turns = []

        async def chat(_config, messages, **kwargs):
            turns.append((list(messages), kwargs))
            if len(turns) == 1:
                return ChatMessage(tool_calls=[
                    ToolCall(id="first", name="lookup"),
                    ToolCall(id="second", name="lookup"),
                ])
            return ChatMessage(content="answer")

        analyzer.llm.chat = chat
        with patch("maa_analyzer.features.maa.analyzer.time", SimpleNamespace(monotonic=clock)):
            answer = await analyzer._run_tool_analysis(
                "alpha", AnalysisSettings(), "input", None, stage_deadline=30,
            )
        self.assertEqual(answer, "answer")
        callback.assert_awaited_once()
        messages, kwargs = turns[1]
        self.assertEqual(kwargs["tool_choice"], "none")
        results = {item["tool_call_id"]: item["content"] for item in messages if item["role"] == "tool"}
        self.assertIn("调用超时", results["first"])
        self.assertIn("未执行", results["second"])

    async def test_cancellation_releases_resources(self):
        entered = asyncio.Event()

        async def wait_for_cancellation(_):
            entered.set()
            await asyncio.Future()

        analyzer = self.make_analyzer(wait_for_cancellation)
        task = asyncio.create_task(
            analyzer._run_tool_analysis("alpha", AnalysisSettings(), "input", None),
        )
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.cleanup.assert_called_once()
