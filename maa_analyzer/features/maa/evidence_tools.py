"""Turn-local MaaEvidenceKit integration for read-only MLA evidence."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from weakref import WeakValueDictionary

from .agent_extensions import AgentTool, AgentToolContext

_MAX_CLI_OUTPUT = 1024 * 1024
_MAX_REPORT_BYTES = 64 * 1024 * 1024
_MAX_RESULT_CHARS = 12_000
_PROCESS_SLOTS: WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakValueDictionary()

_INSPECT_FIELDS = {
    "from": {"type": "string", "description": "ISO 8601 起始时间（可省略）"},
    "to": {"type": "string", "description": "ISO 8601 结束时间（可省略）"},
}
_QUERY_FILTERS = ("kind", "task", "node")
_QUERY_FIELDS = {
    "evidence_id": {"type": "string", "description": "查看一条证据，和检索条件二选一"},
    **{name: {"type": "string"} for name in _QUERY_FILTERS},
    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
}


class EvidenceToolError(RuntimeError):
    """Failure with a message safe to return to the model."""


@dataclass
class _Report:
    path: Path
    summary: str
    ids: dict[str, str]
    native_ids: dict[str, str]


def _command_for(executable: str) -> tuple[str, ...]:
    resolved = shutil.which(executable)
    if resolved is None:
        raise EvidenceToolError("找不到 maa-evidence，请检查安装和运行账户的 PATH。")
    path = Path(resolved).absolute()
    if os.name != "nt" or path.suffix.lower() not in {".cmd", ".bat"}:
        return (str(path),)

    # npm's Windows shim needs cmd.exe. Run its known JS entry with Node so
    # model-supplied flags are passed as argv, including shell metacharacters.
    entry = path.parent / "node_modules" / "maa-evidence-kit" / "dist" / "cli" / "main.js"
    if path.name.lower() != "maa-evidence.cmd" or not entry.is_file():
        raise EvidenceToolError("Windows 需要 maa-evidence 的 npm 安装或独立可执行文件。")
    node = path.with_name("node.exe")
    node_path = str(node) if node.is_file() else shutil.which("node.exe")
    if node_path is None:
        raise EvidenceToolError("找不到 Node.js。")
    return (node_path, str(entry))


async def _terminate_tree(process: asyncio.subprocess.Process) -> None:
    if os.name == "nt":
        if process.returncode is None:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill.exe", "/PID", str(process.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await asyncio.wait_for(killer.wait(), 5)
                except asyncio.TimeoutError:
                    if killer.returncode is None:
                        killer.kill()
                    await killer.wait()
            except OSError:
                pass
    else:
        # Node may re-exec under the same process group to increase its heap.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        if process.returncode is None:
            process.kill()
    except ProcessLookupError:
        pass
    if process.stdout is not None:
        while await process.stdout.read(65536):
            pass
    await process.wait()


class MaaEvidenceCLI:
    """One shared process slot for all diagnosis configurations in the runtime."""

    def __init__(self, command: tuple[str, ...]):
        self.command = command

    @classmethod
    async def probe(cls, executable: str) -> tuple[MaaEvidenceCLI, str]:
        cli = cls(_command_for(executable))
        version = (await asyncio.wait_for(cli.run("--version"), timeout=5)).decode(
            "utf-8", errors="replace",
        ).strip()
        if not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.+-]+)?", version):
            raise EvidenceToolError("maa-evidence 未返回可识别的版本号。")
        return cli, version

    async def run(self, *arguments: str) -> bytes:
        loop = asyncio.get_running_loop()
        slot = _PROCESS_SLOTS.setdefault(loop, asyncio.Semaphore(1))
        async with slot:
            environment = dict(os.environ, MAA_EVIDENCE_AUTO_UPDATE="0", MAA_EVIDENCE_TELEMETRY="0")
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                *self.command, *arguments, env=environment,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=os.name != "nt",
            ))
            try:
                process = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                try:
                    process = await spawn
                except OSError:
                    pass
                else:
                    await _terminate_tree(process)
                raise
            except OSError as exc:
                raise EvidenceToolError("无法启动 maa-evidence。") from exc

            assert process.stdout is not None
            output = bytearray()
            try:
                while chunk := await process.stdout.read(65536):
                    output.extend(chunk)
                    if len(output) > _MAX_CLI_OUTPUT:
                        raise EvidenceToolError("MaaEvidenceKit 输出超过上限，请缩小查询范围。")
                code = await process.wait()
            except (asyncio.CancelledError, Exception):
                await _terminate_tree(process)
                raise
            if code:
                raise EvidenceToolError(f"MaaEvidenceKit 命令失败（退出码 {code}）。")
            return bytes(output)

    def tools(self, context: AgentToolContext) -> tuple[AgentTool, ...]:
        if context.log_tools is None:
            return ()
        turn = _EvidenceTurn(self, context)
        return (
            AgentTool(
                "maa_evidence_inspect",
                "提取当前日志包的 MaaFramework 运行证据，返回统计、关键证据 ID 和缺失信息。"
                "已知事发时间时可缩小范围。GUI 或自定义日志用 log_search。",
                _parameters(_INSPECT_FIELDS), turn.inspect,
                usage=(
                    "MaaFramework 运行问题先用 maa_evidence_inspect。引用追问需要证据 ID 时，"
                    "本轮重新提取，再用 maa_evidence_query 查看详情。"
                    "结合证据 ID、相对路径和行号说明发现。证据不足或涉及 GUI、自定义日志时，"
                    "继续用 log_search 和 log_read_file。"
                ),
            ),
            AgentTool(
                "maa_evidence_query",
                "完成 maa_evidence_inspect 后查询当前报告。按证据 ID 查看详情，"
                "或按类型、任务、节点检索。原始日志上下文用 log_read_file。",
                _parameters(_QUERY_FIELDS), turn.query,
            ),
        )


def _parameters(properties: dict) -> dict:
    return {"type": "object", "properties": properties, "additionalProperties": False}


def _read_object(output: bytes) -> dict:
    try:
        value = json.loads(output)
    except (UnicodeError, ValueError) as exc:
        raise EvidenceToolError("MaaEvidenceKit 返回了无效 JSON。") from exc
    if not isinstance(value, dict):
        raise EvidenceToolError("MaaEvidenceKit 返回了未知的数据结构。")
    return value


def _text_arg(arguments: dict, name: str) -> str:
    value = arguments.get(name)
    if value is None:
        return ""
    if (
        not isinstance(value, str) or not value.strip() or len(value) > 256
        or value.strip().startswith("--") or any(ord(char) < 32 for char in value)
    ):
        raise EvidenceToolError(f"参数 {name} 无效。")
    return value.strip()


def _time_arg(arguments: dict, name: str) -> str:
    value = _text_arg(arguments, name)
    if value:
        try:
            # Keep the original offset (or local clock) for MEK. Python 3.10
            # needs +00:00 in place of Z for validation.
            datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        except ValueError as exc:
            raise EvidenceToolError(f"参数 {name} 必须是 ISO 8601 时间。") from exc
    return value


class _EvidenceTurn:
    def __init__(self, cli: MaaEvidenceCLI, context: AgentToolContext):
        self.cli = cli
        self.context = context
        self.directory: Path | None = None
        self.root: Path | None = None
        self.reports: dict[tuple[str, str], _Report] = {}
        self.latest: _Report | None = None
        self.report_bytes = 0

    async def inspect(self, arguments: dict) -> str:
        try:
            return await self._inspect(arguments)
        except EvidenceToolError as exc:
            return str(exc)
        except OSError:
            return "无法保存或读取 MaaEvidenceKit 临时报告。"

    async def _inspect(self, arguments: dict) -> str:
        if arguments.keys() - _INSPECT_FIELDS.keys():
            raise EvidenceToolError("仅接受可选的 from 和 to 时间参数。")
        start, end = (_time_arg(arguments, name) for name in ("from", "to"))
        key = (start, end)
        if key in self.reports:
            self.latest = self.reports[key]
            return self.latest.summary

        log_tools = self.context.log_tools
        root = await log_tools.ensure_extracted() if log_tools is not None else None
        if root is None:
            raise EvidenceToolError("当前日志包无法解压，请使用现有诊断线索继续。")
        self.root = root.resolve()
        if self.directory is None:
            directory = self.context.resources.enter_context(TemporaryDirectory(prefix="maa_evidence_"))
            self.directory = Path(directory).resolve()
        report = self.directory / f"inspection-{len(self.reports)}.json"
        args = ["mla", "inspect", str(self.root), "--summary", "--format", "json", "--output", str(report)]
        for name, value in (("from", start), ("to", end)):
            if value:
                args.extend((f"--{name}", value))

        try:
            summary = _read_object(await self.cli.run(*args))
            if summary.get("schemaVersion") != "maa-evidence-summary/v1" or summary.get("kind") != "mla":
                raise EvidenceToolError("MaaEvidenceKit 未返回兼容的 MLA 摘要。")
            size = report.stat().st_size
            if not size or self.report_bytes + size > _MAX_REPORT_BYTES:
                raise EvidenceToolError("MaaEvidenceKit 报告为空或超过本轮大小上限，请缩小时间范围。")
            # Close the reader before the resource stack removes its temp directory,
            # including cancellation on Windows.
            index = asyncio.create_task(asyncio.to_thread(self._evidence_ids, report))
            try:
                ids = await asyncio.shield(index)
            except asyncio.CancelledError:
                await asyncio.gather(index, return_exceptions=True)
                raise
            result = self._model_result({
                field: summary[field]
                for field in (
                    "statistics", "evidenceCount", "evidenceKinds", "missingEvidence", "warnings",
                    "notableEvidence", "completeness",
                )
                if field in summary
            }, ids)
            self.report_bytes += size
            self.latest = _Report(report, result, ids, {stable: native for native, stable in ids.items()})
            self.reports[key] = self.latest
            return result
        finally:
            if key not in self.reports:
                report.unlink(missing_ok=True)

    async def query(self, arguments: dict) -> str:
        try:
            if self.latest is None:
                raise EvidenceToolError("请先用 maa_evidence_inspect 提取当前日志证据。")
            if arguments.keys() - _QUERY_FIELDS.keys():
                raise EvidenceToolError("存在不支持的证据查询参数。")
            evidence_id = _text_arg(arguments, "evidence_id")
            if evidence_id:
                if any(arguments.get(name) is not None for name in _QUERY_FILTERS):
                    raise EvidenceToolError("证据 ID 与筛选条件须分开查询。")
                native_id = self.latest.native_ids.get(evidence_id, evidence_id)
                if native_id not in self.latest.ids:
                    raise EvidenceToolError("当前报告没有这个证据 ID，请按任务或节点检索。")
                output = await self.cli.run(
                    "view", "--input", str(self.latest.path), "--evidence-id", native_id, "--format", "json",
                )
                item = _read_object(output)
                if item.get("id") != native_id:
                    raise EvidenceToolError("MaaEvidenceKit 未返回请求的证据。")
                return self._model_result(item, self.latest.ids)

            limit = arguments.get("limit")
            if limit is None:
                limit = 10
            if type(limit) is not int or not 1 <= limit <= 20:
                raise EvidenceToolError("limit 必须是 1 到 20 的整数。")
            filters: list[str] = []
            for name in _QUERY_FILTERS:
                value = _text_arg(arguments, name)
                if value:
                    filters.extend((f"--{name}", value))
            output = await self.cli.run(
                "search", "--input", str(self.latest.path), "--format", "json", "--limit", str(limit), *filters,
            )
            result = _read_object(output)
            if result.get("schemaVersion") != "maa-evidence-search/v1":
                raise EvidenceToolError("MaaEvidenceKit 未返回兼容的检索结果。")
            return self._model_result({
                key: result[key] for key in ("totalMatches", "returned", "truncated", "evidence")
                if key in result
            }, self.latest.ids)
        except EvidenceToolError as exc:
            return str(exc)

    def _evidence_ids(self, report: Path) -> dict[str, str]:
        data = _read_object(report.read_bytes())
        evidence = data.get("evidence")
        if data.get("schemaVersion") != "maa-evidence/v1" or not isinstance(evidence, list):
            raise EvidenceToolError("MaaEvidenceKit 未返回兼容的运行证据报告。")
        ids: dict[str, str] = {}
        occurrences: dict[str, int] = {}
        for item in evidence:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                raise EvidenceToolError("MaaEvidenceKit 证据缺少 ID。")
            # The upstream ID includes absolute paths in the evidence data.
            # A portable locator survives the staging-to-history directory move.
            identity = self._relative_values({
                field: item.get(field) for field in ("kind", "summary", "source")
            })
            digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:20]
            occurrence = occurrences.get(digest, 0) + 1
            occurrences[digest] = occurrence
            ids[item["id"]] = f"mek-{digest}" + (f"-{occurrence}" if occurrence > 1 else "")
        return ids

    def _model_result(self, result: dict, ids: dict[str, str]) -> str:
        sanitized = self._relative_values(result, ids=ids)
        assert isinstance(sanitized, dict)
        text = json.dumps(sanitized, ensure_ascii=False)
        if len(text) <= _MAX_RESULT_CHARS:
            return text
        # Keep locators and explicit gap signals when large arrays or evidence
        # payloads would otherwise push the entire response out of context.
        sanitized.pop("data", None)
        sanitized.pop("evidenceKinds", None)
        for field in ("warnings", "missingEvidence", "notableEvidence", "evidence"):
            values = sanitized.get(field)
            if isinstance(values, list):
                sanitized[field] = values[:3]
        sanitized["output_truncated"] = True
        text = json.dumps(sanitized, ensure_ascii=False)
        if len(text) <= _MAX_RESULT_CHARS:
            return text
        raise EvidenceToolError("证据结果超过单次返回上限，请按证据 ID 查询或缩小范围。")

    def _relative_values(
        self, value: object, field: str = "", ids: dict[str, str] | None = None,
    ) -> object:
        if isinstance(value, dict):
            return {key: self._relative_values(item, key, ids) for key, item in value.items()}
        if isinstance(value, list):
            return [self._relative_values(item, field, ids) for item in value]
        if isinstance(value, str):
            if ids is not None and value in ids:
                return ids[value]
            for directory in (self.root, self.directory):
                if directory is not None:
                    for prefix in {str(directory), directory.as_posix()}:
                        value = value.replace(prefix + "/", "").replace(prefix + "\\", "").replace(prefix, ".")
            if field in {"path", "file", "relativePath"}:
                value = value.replace("\\", "/")
                if value.startswith("/") or PureWindowsPath(value).drive:
                    return "[路径已隐藏]"
        return value
