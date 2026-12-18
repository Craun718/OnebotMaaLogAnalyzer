"""
日志分析核心 — 下载日志包、生成格式说明、调用 LLM、格式化报告。

摘要（把日志正文压缩成提示词）已被移除：模型拿到的是日志包的**结构说明**，
日志内容一律由它自己用工具读取。

不依赖任何 Bot 框架，通过 MaaService 获取配置与 Bot 能力。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Optional

from ...core.llm import ContextOverflowError
from ...core.llm_pool import LLMPool
from ...core.models import (
    AnalysisSettings,
    ConfigLLM,
    ProjectConfig,
    ReportConfig,
    RepoConfig,
    VisionConfig,
)
from ...core.ai_usage import format_cache_hit_rate, format_tokens, format_usage
from ...core.compaction import (
    COMPACT_SYSTEM_PROMPT,
    CompactionPolicy,
    ConversationCompactor,
    render_messages,
)
from ...core.concurrency import KeyedLocks
from ...core.llm_pool import current_session_id, new_session_id, session_context
from ...core.log_context import config_log_context
from ...core.tokens import (
    clamp_tool_result_tokens,
    estimate_messages_tokens,
    estimate_tokens,
    fold_text,
    trim_to_tokens,
)
from .agent_extensions import AgentTool, AgentToolContext, SkillProvider, ToolProvider
from ...features.maa.archive_profile import (
    ArchivePart,
    ArchiveProfile,
    parse_archive_part,
)
from ...features.maa.archive_extract import probe_archive
from ...features.maa.archive_index import (
    IMAGE_SUFFIXES,
    ArchiveInfo,
    build_archive_info,
)
from ...features.maa.log_tools import LogArchiveTools
from ...features.maa.onebot_files import download_group_file, get_all_files
from ...features.maa.prompts import build_system_prompt, build_tool_hint
from ...features.maa.render import RenderAttachment, render_report
from ...core import vision as vision_util
from ...features.maa.repo import RepoProvider, remove_repo_tree
from ...features.maa.repo_tools import (
    LOG_TOOL_DEFINITIONS,
    TOOL_DEFINITIONS,
    RepoTools,
    repo_tool_definitions,
)
from ...version import __version__
from ...features.maa.attachments import (
    OutSegment,
    build_report_segments,
    find_repo_attachment_names,
    parse_vision_requests,
    strip_attachments,
    strip_vision_requests,
    text_segments,
)
from ...features.maa.text_utils import format_bytes, split_text

if TYPE_CHECKING:
    from ...core.service import MaaService

logger = logging.getLogger("Maa.Analyze")


_INTERNAL_SECTION = re.compile(
    r"(?m)^\s*<!--\s*(?:section|小节)\s*[:：].*?-->\s*$"
)
_INTERNAL_PAGE_BREAK = re.compile(
    r"(?m)^\s*<!--\s*(?:page-break|分页)\s*-->\s*$"
)


def _strip_internal_markers(text: str) -> str:
    """纯文本模式下也绝不能把内部标记泄露给用户。"""
    cleaned = _INTERNAL_SECTION.sub("", text or "")
    cleaned = _INTERNAL_PAGE_BREAK.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


# 模型在工具循环里常见的英文过渡语（应只出现在 content 开头，不应发给用户）
_PREAMBLE_PATTERNS = [
    re.compile(r"^\s*I have enough (?:evidence|information)[^\n]*\n+", re.IGNORECASE),
    re.compile(r"^\s*(?:Now )?I (?:have|can) (?:enough|sufficient)[^\n]*\n+", re.IGNORECASE),
    re.compile(r"^\s*Let me (?:summarize|conclude|give)[^\n]*\n+", re.IGNORECASE),
    re.compile(r"^\s*Based on (?:the )?(?:evidence|above)[^\n]*\n+", re.IGNORECASE),
    re.compile(r"^\s*好的[，,]?\s*(?:我(?:已经)?(?:有|收集到)?足够的?(?:证据|信息)[^\n]*)\n+"),
]


def _strip_model_preamble(text: Optional[str]) -> Optional[str]:
    """
    去掉模型在报告正文前的英文/口语化过渡语。

    只处理开头，且必须后面还存在正式内容（含「结论」等小节）才裁剪，
    避免把正文本身误删。
    """
    if not text:
        return text
    cleaned = text.strip()
    for _ in range(3):  # 可能连续多句
        before = cleaned
        for pattern in _PREAMBLE_PATTERNS:
            candidate = pattern.sub("", cleaned, count=1)
            # 裁剪后必须仍保留报告主体，否则放弃
            if candidate != cleaned and ("结论" in candidate or "关键证据" in candidate):
                cleaned = candidate.lstrip()
                break
        if cleaned == before:
            break
    return cleaned.strip() or text


def _append_text_segment(segments: list[OutSegment],
                         notes: list[str]) -> list[OutSegment]:
    """
    把备注追加为末尾文本片段（与 response_text 保持一致）。

    已有末尾文本片段时直接拼接，避免产生过多碎片。
    """
    if not notes:
        return segments
    addition = "\n".join(f"（{note}）" for note in notes)
    if segments and segments[-1].kind == "text":
        segments = list(segments)
        segments[-1] = OutSegment(
            kind="text",
            text=f"{segments[-1].text.rstrip()}\n\n{addition}",
        )
        return segments
    return list(segments) + [OutSegment(kind="text", text=addition)]


@dataclass
class RepoPrep:
    """项目代码准备结果。"""

    provider: Optional[RepoProvider] = None


@dataclass
class FollowupAnswer:
    """一次追问的回答（含已解析的附件片段）。"""

    text: str = ""
    segments: list[OutSegment] = field(default_factory=list)
    rendered: bool = False
    render_notice: str = ""


@dataclass
class ArchivePartsState:
    """分卷合并结果里可用于「是否齐全」判定的信息。"""

    used: list[int] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    has_log_content: bool = False

    @property
    def incomplete(self) -> bool:
        """缺卷/断档，或已收到的卷里没有日志正文。"""
        return bool(self.missing) or not self.has_log_content


def judge_parts_state(zip_path: Path, used: dict[int, str],
                      candidates: Mapping[int, tuple[str, str, int] | tuple[str, str, int, str]],
                      ) -> ArchivePartsState:
    """按「编号连续 + 内容特征」判定分卷是否齐全。

    - 编号：群列表里有但本次没下到的卷、已收编号的断档，都算缺；
    - 内容：合并后的包里至少要有非图片成员（日志正文/配置）。分卷按整成员
      切分，主日志可能落在任意一卷，所以"只有图片"说明关键卷还没上来。
    """
    missing: list[str] = []
    numbers = sorted(int(n) for n in used)
    for number in sorted(set(candidates) - set(numbers)):
        name = Path(str(candidates[number][0])).name
        missing.append(name or f"part{number:02d}")
    if numbers and numbers != list(range(1, len(numbers) + 1)):
        have = set(numbers)
        for number in range(1, max(numbers) + 1):
            if number not in have:
                missing.append(f"part{number:02d}")

    has_log = False
    try:
        with zipfile.ZipFile(zip_path) as archive:
            has_log = any(
                not info.is_dir()
                and Path(info.filename.replace("\\", "/")).suffix.lower()
                not in IMAGE_SUFFIXES
                for info in archive.infolist()
            )
    except (OSError, zipfile.BadZipFile):
        has_log = False

    return ArchivePartsState(
        used=numbers, missing=sorted(set(missing)), has_log_content=has_log,
    )


def describe_parts_gap(state: ArchivePartsState) -> str:
    """把「不完整」写成一句人话（同时进 AI 提示词与报告头）。"""
    bits: list[str] = []
    if state.missing:
        bits.append("缺 " + "、".join(state.missing))
    if not state.has_log_content:
        bits.append("已收到的卷里没有日志正文")
    return "；".join(bits) or "编号不连续"


def decide_parts_action(state: Optional[ArchivePartsState], *,
                        require_content: bool, action: str,
                        defer: bool) -> str:
    """分卷不完整的处理策略：``ok`` / ``defer`` / ``cancel`` / ``analyze``。

    - ``ok``：齐全，照常分析；
    - ``defer``：不完整但还有额外等待余量（交 LogWatcher 重排再等一轮）；
    - ``cancel``：不完整且配置为取消；
    - ``analyze``：不完整但照常分析（调用方负责把缺失写进提示词与报告）。
    """
    if state is None:
        return "ok"
    incomplete = bool(state.missing) or (
        require_content and not state.has_log_content
    )
    if not incomplete:
        return "ok"
    if defer:
        return "defer"
    return "cancel" if str(action or "analyze").strip().lower() == "cancel" else "analyze"


@dataclass
class AnalysisOutcome:
    """一次分析的结构化结果，供上层格式化输出。"""

    ok: bool
    file_name: str
    skipped: bool = False
    downloaded: int = 0
    log_count: int = 0
    image_count: int = 0
    response_text: str = ""
    error: str = ""
    archive: Optional[ArchiveInfo] = None
    notes: list[str] = field(default_factory=list)
    # 分卷不完整：内容缺日志正文或卷号有断档（由 judge_parts_state 判定）
    parts_incomplete: bool = False
    # 判定不完整时缺的卷名/编号（供日志、提示与延长等待）
    missing_parts: list[str] = field(default_factory=list)
    # 报告的有序输出片段（文本 / 图片 / 文件，保持模型给出的位置）
    segments: list[OutSegment] = field(default_factory=list)
    # 追问上下文（日志包格式说明），供分析后答疑使用
    followup_context: str = ""
    # 历史记录 ID（用于把消息 ID 补充到归档记录）
    history_id: str = ""
    # 日志包归档后的路径（供指令/调试使用）
    archived_zip: str = ""
    # 项目名（project.name > 压缩包解析，用于报告头）
    project_name: str = "MaaXXX"
    # 自动识别的 UI / 软件版本 / MaaFramework 版本
    profile: Optional[ArchiveProfile] = None
    # 报告是否已渲染为图片（此时 segments 已是最终输出，不再补文本头）
    rendered: bool = False
    # 渲染降级提示（发给通知群，每个配置每进程只发一次）
    render_notice: str = ""
    # 本次会话 ID（一次分析 + 其全部追问共用，用于用量聚合）
    session_id: str = ""

    def header_text(self) -> str:
        """报告头（项目名 + 运行环境 + 文件信息）。"""
        project = self.project_name or (
            self.profile.project_name if self.profile is not None else ""
        ) or "MaaXXX"
        if not self.ok:
            if not self.error:
                return ""
            label = "已跳过" if self.skipped else "日志分析失败"
            return f"{project} {label}：{self.error}"
        lines = [f"{project} 日志分析结果"]
        if self.profile is not None:
            lines.append(f"运行环境：{self.profile.version_summary()}")
        part_note = next(
            (note for note in self.notes if note.startswith("检测到分卷")), ""
        )
        if part_note:
            lines.append(part_note)
        lines.extend([
            f"文件：{self.file_name}",
            f"大小：{format_bytes(self.downloaded)}",
            f"日志文件：{self.log_count} 个",
            f"错误截图：{self.image_count} 张",
            "",
        ])
        return "\n".join(lines) + "\n"

    def report_chunks(self, max_chars: int = 3500) -> list[str]:
        """格式化最终报告并分段（适配 QQ 消息长度限制）。"""
        if not self.ok:
            return [self.header_text()] if self.error else []
        return split_text(self.header_text() + self.response_text, max_chars)

    def output_segments(self) -> list[OutSegment]:
        """
        返回带报告头的有序输出片段。

        片段模型下 header 不会自动包含，这里显式拼到首个文本片段前，
        保证「项目名 + 文件信息」始终出现在报告开头。
        """
        if self.rendered:
            return list(self.segments)
        header = self.header_text()
        if not self.segments:
            text = header + self.response_text
            return [OutSegment(kind="text", text=text)] if text else []

        out: list[OutSegment] = []
        prepended = False
        for seg in self.segments:
            if not prepended and seg.kind == "text":
                out.append(OutSegment(kind="text", text=header + seg.text))
                prepended = True
            else:
                out.append(seg)
        if not prepended:
            # 报告以附件开头，则把 header 作为独立文本片段放最前
            out.insert(0, OutSegment(kind="text", text=header))
        return out


class MaaAnalyzer:
    """
    日志包分析器 — 串起下载 → 索引（格式说明）→ 工具检索 + LLM 三段流程。

    并发控制:
      - 同一配置内**排队串行**：分析 / 追问 / 仓库操作共用每个配置一把的工作锁。
      - 不同配置**互不影响**：信号量、仓库、缓存都按配置名隔离，不共享可变状态。
      - download_semaphore: 限制同一次分析内的并行下载数。
    """
    PRELOAD_RETRY_COOLDOWN = 300.0   # canonical 未就绪时，后台完整克隆的最小重试间隔（秒）
    EXTENSION_TOOL_TIMEOUT_SECONDS = 120
    CONVERGENCE_RESERVE_SECONDS = 15

    def __init__(
        self,
        service: "MaaService",
        llm: LLMPool,
        history=None,
        *,
        template_root: str | Path | None = None,
        skill_provider: SkillProvider | None = None,
        tool_provider: ToolProvider | None = None,
    ):
        self.s = service
        self.llm = llm
        self._skill_provider = skill_provider
        self._tool_provider = tool_provider
        # 历史存储：归档日志包与追问上下文（None 表示不启用）
        self.history = history
        self._template_root_path = Path(template_root) if template_root else None
        # config_name → (download_n, download_sem)
        self._semaphores: dict[str, tuple[int, asyncio.Semaphore]] = {}
        # config_name → canonical RepoProvider（由后台预下载维护：完整克隆）
        self._repos: dict[str, RepoProvider] = {}
        # config_name → 分析/追问现场用的临时浅克隆（每配置一份，跨分析复用）
        self._analysis_repos: dict[str, RepoProvider] = {}
        self._active_repos: dict[str, RepoProvider] = {}
        self._repo_preload_tasks: dict[str, asyncio.Task] = {}
        self._repo_preload_status: dict[str, dict] = {}
        # 后台完整克隆的冷却时间戳（失败后不要每次分析都重来一轮）
        self._preload_retry_at: dict[str, float] = {}
        # 按配置的工作锁：同一配置的分析 / 追问 / 仓库操作排队串行
        self._analysis_locks = KeyedLocks()
        self.active_jobs: set[str] = set()
        # 分析结果缓存（仅缓存 AI 文本，不缓存下载与索引）
        self._ai_cache: dict[str, tuple[float, str]] = {}

    @staticmethod
    def _cache_key(config_name: str, file_id: str, file_size: int) -> str:
        return f"{config_name}:{file_id}:{file_size}"

    def _cache_get(self, config_name: str, file_id: str, file_size: int,
                   hours: int) -> Optional[str]:
        if hours <= 0 or not file_id:
            return None
        entry = self._ai_cache.get(self._cache_key(config_name, file_id, file_size))
        if entry is None:
            return None
        created, text = entry
        if time.time() - created > hours * 3600:
            self._ai_cache.pop(
                self._cache_key(config_name, file_id, file_size), None
            )
            return None
        return text

    def _cache_put(self, config_name: str, file_id: str, file_size: int,
                   text: str) -> None:
        if not text:
            return
        # 简单上限，避免长期运行时无限增长
        if len(self._ai_cache) > 512:
            oldest = sorted(self._ai_cache.items(), key=lambda kv: kv[1][0])[:128]
            for key, _ in oldest:
                self._ai_cache.pop(key, None)
        self._ai_cache[self._cache_key(config_name, file_id, file_size)] = (
            time.time(), text
        )

    # ════════════════════════════════════════════════════════════
    # 并发控制
    # ════════════════════════════════════════════════════════════

    def _config_lock(self, config_name: str) -> asyncio.Lock:
        """按配置取工作锁：同一配置的分析 / 追问 / 仓库操作串行。"""
        return self._analysis_locks.get(config_name)

    def config_work_lock(self, config_name: str) -> asyncio.Lock:
        """给追问、指令等外部路径复用同一把按配置工作锁。"""
        return self._config_lock(config_name)

    def config_queue_depth(self, config_name: str) -> int:
        """该配置上「排队 + 执行中」的任务数（仅用于状态展示）。"""
        return self._analysis_locks.busy_depth(config_name)

    def _download_semaphore(self, config_name: str,
                            settings: AnalysisSettings) -> asyncio.Semaphore:
        """按配置维护下载信号量。

        分析本身已按配置串行，设置不会在一次分析中途变化——旧实现
        「热换信号量时旧任务还在跑」的竞态不会发生。
        """
        download_n = max(1, int(settings.download_concurrency or 1))
        cached = self._semaphores.get(config_name)
        if cached and cached[0] == download_n:
            return cached[1]
        sem = asyncio.Semaphore(download_n)
        self._semaphores[config_name] = (download_n, sem)
        return sem

    # ── 配置访问 ──

    def _state(self, config_name: str):
        return self.s.configs.get(config_name)

    def _llm_cfg(self, config_name: str) -> ConfigLLM:
        state = self._state(config_name)
        return state.llm if state is not None else ConfigLLM()

    def _vision_cfg(self, config_name: str) -> VisionConfig:
        state = self._state(config_name)
        return state.vision if state is not None else VisionConfig()

    def llm_unavailable_summary(self, config_name: str = "") -> str:
        """
        该配置候选端点全部不可用时的失败原因（供降级报告与追问提示展示）。

        仍可用时返回空串；调试模式的模拟客户端没有这个方法，也按空串处理。
        """
        summarize = getattr(self.llm, "unavailable_summary", None)
        if not callable(summarize):
            return ""
        try:
            return str(summarize(self._llm_cfg(config_name)) or "")
        except Exception as exc:  # 摘要失败不能影响主流程
            logger.debug(f"[分析] 读取端点失败原因失败：{exc}")
            return ""

    def _report_cfg(self, config_name: str) -> ReportConfig:
        state = self._state(config_name)
        return state.report if state is not None else ReportConfig()

    @property
    def _data_dir(self) -> Path:
        return Path(getattr(self.s.dm, "_dir", "data"))

    @property
    def _template_root(self) -> Path:
        if self._template_root_path is not None:
            return self._template_root_path
        # features/maa/analyzer.py → 工程根目录/templates
        return Path(__file__).resolve().parents[3] / "templates"

    @staticmethod
    def _context_budget(settings: AnalysisSettings, llm: LLMPool,
                        config_llm: ConfigLLM) -> int:
        """输入侧预算：上下文窗口预留输出 token 后的可用空间。"""
        override = int(settings.max_context_tokens or 0)
        budget_fn = getattr(llm, "input_budget", None)
        if callable(budget_fn):
            return int(budget_fn(config_llm, override))
        return llm.context_budget(config_llm, override)

    @staticmethod
    def _compaction_policy(settings: AnalysisSettings) -> CompactionPolicy:
        def _ratio(value: float, lower: float, upper: float) -> float:
            return max(lower, min(upper, float(value or lower)))

        return CompactionPolicy(
            trigger_ratio=_ratio(
                getattr(settings, "context_compact_ratio", 0.8), 0.5, 0.95
            ),
            retain_ratio=_ratio(
                getattr(settings, "context_retain_ratio", 0.25), 0.1, 0.5
            ),
            tool_result_tokens=clamp_tool_result_tokens(
                int(getattr(settings, "context_prune_tool_result_tokens", 512) or 0)
            ),
            summary_tokens=max(
                256, int(getattr(settings, "context_summary_tokens", 1500) or 1500)
            ),
        )

    def _compactor(self, config_name: str, settings: AnalysisSettings,
                   phase: str, budget: int) -> ConversationCompactor:
        """构造带摘要回调的压缩器（关闭时只裁剪工具结果）。"""
        policy = self._compaction_policy(settings)
        enabled = bool(getattr(settings, "context_compact_enabled", True))
        if not enabled:
            # 关闭时连工具结果裁剪也不做，完全交由旧的兜底逻辑
            policy.tool_result_tokens = 0
        summarize = None
        if enabled:
            config_llm = self._llm_cfg(config_name)

            async def _summarize(head: list[dict]) -> str:
                payload = [
                    {"role": "system", "content": COMPACT_SYSTEM_PROMPT},
                    {"role": "user", "content": render_messages(head)},
                ]
                reply = await self.llm.chat(
                    config_llm, payload,
                    config_name=config_name,
                    # 摘要输出不能超过预算的 1/4，避免压缩调用自己超限
                    max_tokens=max(
                        256, min(policy.summary_tokens, max(256, budget // 4))
                    ),
                    phase=f"{phase}-compact",
                    use_breaker=bool(settings.circuit_breaker_enabled),
                )
                return reply.content if reply is not None else ""

            summarize = _summarize
        return ConversationCompactor(
            budget=budget, policy=policy, summarize=summarize
        )

    # ════════════════════════════════════════════════════════════
    # 主流程
    # ════════════════════════════════════════════════════════════

    def start_repo_preloads(self) -> list[asyncio.Task]:
        """Start exactly one background preload for each enabled remote repo."""
        tasks: list[asyncio.Task] = []
        for name, state in self.s.configs.items():
            repo_cfg = state.project.repo
            if not (repo_cfg.enabled and not repo_cfg.path
                    and repo_cfg.remote_urls()):
                continue
            # 上次进程被中断可能留下 .clone-* / .stale-* / 临时克隆
            provider = self._repo_provider(name, repo_cfg)
            if provider is not None:
                provider.cleanup_stale_dirs()
            if not repo_cfg.preload_enabled:
                continue
            self._repo_preload_status[name] = {
                "state": "等待预下载",
                "attempt": 0,
                "detail": "",
            }
            self._preload_retry_at[name] = time.time()
            task = asyncio.create_task(self._preload_repo_task(name, repo_cfg))
            self._repo_preload_tasks[name] = task
            tasks.append(task)
        return tasks

    async def _preload_repo_task(self, config_name: str,
                                 repo_cfg: RepoConfig) -> None:
        """预下载任务入口：先绑定配置名，让其日志可区分配置。"""
        with config_log_context(config_name):
            await self._preload_repo(config_name, repo_cfg)

    def repo_preload_status(self, config_name: str) -> str:
        status = self._repo_preload_status.get(config_name)
        if status is None:
            return "未启用预下载"
        state = status.get("state", "未知")
        attempt = int(status.get("attempt", 0) or 0)
        detail = str(status.get("detail") or "")
        suffix = f"；尝试 {attempt} 次" if attempt else ""
        return f"{state}{suffix}" + (f"；{detail}" if detail else "")

    async def _preload_repo(self, config_name: str,
                            repo_cfg: RepoConfig) -> None:
        provider = self._repo_provider(config_name, repo_cfg)
        if provider is None:
            return
        status = self._repo_preload_status[config_name]
        attempts = max(1, min(5, int(repo_cfg.preload_retries or 3)))
        try:
            for attempt in range(1, attempts + 1):
                status.update(state="预下载中", attempt=attempt, detail="")
                try:
                    budget = float(repo_cfg.preload_timeout_seconds or 0)
                    if not await provider.ensure_ready(budget=budget):
                        raise RuntimeError(provider.last_error or "仓库不可用")
                    updated, detail = await provider.update_latest(
                        budget=int(repo_cfg.preload_timeout_seconds or 0)
                    )
                    if not updated:
                        raise RuntimeError(detail)
                    status.update(state="已就绪", detail="")
                    logger.info(f"[仓库] 配置「{config_name}」启动预下载完成：{detail}")
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    detail = str(exc).replace("\n", " ")
                    status["detail"] = detail[:240]
                    logger.warning(
                        f"[仓库] 配置「{config_name}」预下载第 "
                        f"{attempt}/{attempts} 次失败：{detail}"
                    )
                    if attempt < attempts:
                        await asyncio.sleep(min(2 ** (attempt - 1) * 5, 30))
            status["state"] = "预下载失败"
        except asyncio.CancelledError:
            status["state"] = "已取消"
            raise
        finally:
            # canonical 就绪后顺手清掉分析用的临时浅克隆（持配置锁，确保
            # 没有分析正在使用它）
            await self._settle_analysis_repo(config_name)

    async def analyze(
        self,
        *,
        config_name: str,
        settings: AnalysisSettings,
        project: Optional[ProjectConfig] = None,
        group_id: int,
        file_name: str,
        file_id: Optional[str],
        file_size: Optional[int],
        file_url: str = "",
        uploader: str = "",
        progress: Optional[Callable[[str], Awaitable[None]]] = None,
        defer_incomplete_parts: bool = False,
    ) -> AnalysisOutcome:
        project = project or ProjectConfig()
        part = parse_archive_part(file_name)
        job_key = (
            f"{group_id}:part:{part.base.lower()}"
            if part is not None and settings.merge_archive_parts
            else f"{group_id}:{file_id or file_name}:{file_size or 0}"
        )
        if job_key in self.active_jobs:
            return AnalysisOutcome(ok=False, file_name=file_name, error="这个日志包正在分析中，请稍等。")
        self.active_jobs.add(job_key)
        # 同一配置内的分析一律排队串行：仓库工作区、渲染浏览器、历史目录都归
        # 该配置独占，并行只会互相切版本、串图、抢历史。不同配置互不影响。
        # 追问与仓库指令共用同一把锁（见 config_work_lock）。
        lock = self._config_lock(config_name)
        # 一次分析 + 其后续追问共用一个会话 ID，用量与报告页脚统计都按它聚合
        session_id = new_session_id(config_name)
        depth = self.config_queue_depth(config_name)
        if depth >= 1:
            logger.info(
                f"[分析] 配置「{config_name}」已有 {depth} 个任务在跑/排队，"
                f"本次排队等待：{file_name}"
            )
        try:
            with config_log_context(config_name), session_context(
                session_id, config_name, file_name, str(group_id)
            ):
                async with lock:
                    outcome = await self._analyze_serialized(
                        config_name=config_name,
                        settings=settings,
                        project=project,
                        group_id=group_id,
                        file_name=file_name,
                        file_id=file_id,
                        file_url=file_url,
                        file_size=file_size,
                        uploader=uploader,
                        progress=progress,
                        defer_incomplete_parts=defer_incomplete_parts,
                    )
            outcome.session_id = outcome.session_id or session_id
            return outcome
        finally:
            self.active_jobs.discard(job_key)

    async def _analyze_serialized(
        self,
        *,
        config_name: str,
        settings: AnalysisSettings,
        project: Optional[ProjectConfig] = None,
        group_id: int,
        file_name: str,
        file_id: Optional[str],
        file_size: Optional[int],
        file_url: str = "",
        uploader: str = "",
        progress: Optional[Callable[[str], Awaitable[None]]] = None,
        defer_incomplete_parts: bool = False,
    ) -> AnalysisOutcome:
        """
        下载并分析一个日志包。

        project: 项目配置（名称 / 识别方式 / UI 开关 / 仓库）。
        progress: 可选异步回调 async (text: str) -> None，用于发送进度消息。
        defer_incomplete_parts: 分卷内容不完整时先不分析，直接返回
            `parts_incomplete=True`，交给 LogWatcher 额外等待后再试。
        """
        project = project or ProjectConfig()
        part = parse_archive_part(file_name)
        work_dir = self._build_work_dir(config_name, group_id, file_name, file_id)
        zip_path = work_dir / "source.zip"
        job = None
        # 日志包工具实例：解压目录在分析期间是暂存区，归档后并入历史记录
        log_tools: Optional[LogArchiveTools] = None
        extract_persisted = False

        try:
            job = self.s.add_job(
                config_name,
                config_name=config_name,
                group_id=str(group_id),
                file_name=file_name,
                file_id=str(file_id or ""),
                file_size=int(file_size or 0),
                uploader=str(uploader),
                started_at=int(time.time()),
                status="执行中",
            )

            resolved_id = file_id
            file_url = str(file_url or "").strip()
            if not resolved_id and not file_url:
                await asyncio.sleep(max(0.0, float(settings.file_list_delay_seconds or 0)))
                resolved_id = await self._resolve_file_id(group_id, file_name, file_size, settings)
                if not resolved_id:
                    self._finish_job(config_name, job, "执行失败", "无法解析 file_id")
                    return AnalysisOutcome(
                        ok=False, file_name=file_name,
                        error="无法获取该群文件的 file_id，暂时不能下载分析。",
                    )

            download_sem = self._download_semaphore(config_name, settings)

            extra_notes: list[str] = []
            parts_state: Optional[ArchivePartsState] = None
            if part is not None and settings.merge_archive_parts:
                downloaded, extra_notes, parts_state = await self._download_archive_parts(
                    group_id=group_id,
                    file_name=file_name,
                    file_id=resolved_id,
                    file_url=file_url,
                    file_size=int(file_size or 0),
                    part=part,
                    zip_path=zip_path,
                    work_dir=work_dir,
                    settings=settings,
                    semaphore=download_sem,
                )
            else:
                downloaded = await download_group_file(
                    self.s,
                    group_id,
                    resolved_id,
                    zip_path,
                    max_bytes=settings.max_zip_bytes(),
                    semaphore=download_sem,
                    timeout_seconds=max(10, int(settings.download_timeout_seconds or 120)),
                    url=file_url,
                    file_name=file_name,
                )
                if part is not None:
                    extra_notes.append(
                        f"检测到分卷日志包 {file_name}，但 merge_archive_parts 已关闭，"
                        "仅分析当前分卷。"
                    )
            logger.info(f"[分析] 已下载 {file_name}，大小 {format_bytes(downloaded)}")

            # 内容闸门：只读 zip 中央目录，解压后总大小超限的直接跳过，
            # 不做索引、不准备仓库、不调用 AI。通过之后下游无需再比对总量。
            overflow = self.archive_limit_error(settings, str(zip_path))
            if overflow:
                self._finish_job(config_name, job, "已跳过", overflow)
                logger.info(f"[分析] {overflow}（{file_name}）")
                return AnalysisOutcome(
                    ok=False,
                    skipped=True,
                    file_name=file_name,
                    downloaded=downloaded,
                    error=overflow,
                )
            logger.info(f"[分析] 内容检查通过：{file_name}")

            # 分卷齐全性（判据见 judge_parts_state）：不完整时按配置决定
            # 「再等一轮」/「取消并提示」/「照常分析并标注」。
            decision = decide_parts_action(
                parts_state,
                require_content=bool(
                    getattr(settings, "archive_part_require_content", True)
                ),
                action=str(
                    getattr(settings, "archive_part_incomplete_action", "analyze")
                    or "analyze"
                ),
                defer=defer_incomplete_parts,
            )
            if decision != "ok" and parts_state is not None:
                gap = describe_parts_gap(parts_state)
                if decision == "defer":
                    # 交给 LogWatcher：当作"还没到齐"，额外等待后再试
                    self._finish_job(
                        config_name, job, "等待分卷", f"分卷不完整：{gap}"
                    )
                    return AnalysisOutcome(
                        ok=False, file_name=file_name,
                        parts_incomplete=True,
                        missing_parts=list(parts_state.missing),
                        notes=[f"分卷不完整：{gap}"],
                    )
                if decision == "cancel":
                    reason = (
                        f"日志包不完整（{gap}），已取消本次分析；"
                        "请补齐分卷后重新上传。"
                    )
                    self._finish_job(config_name, job, "已跳过", reason)
                    return AnalysisOutcome(
                        ok=False, file_name=file_name, skipped=True,
                        parts_incomplete=True,
                        missing_parts=list(parts_state.missing),
                        error=reason,
                    )
                extra_notes.append(
                    f"注意：日志包不完整（{gap}）；请只基于已收到的 "
                    f"{len(parts_state.used)} 个分卷分析，"
                    "并在结论里说明哪些部分可能缺失。"
                )

            if progress:
                await progress("日志包已下载，正在识别日志包格式。")

            archive = await self._build_archive_info(
                zip_path, file_name, project=project, extra_notes=extra_notes,
            )
            logger.info(
                f"[分析] 索引完成：logs={len(archive.log_files)}, "
                f"configs={len(archive.config_files)}, images={len(archive.error_images)}"
            )

            project_label = archive.project_name or project.name or "MaaXXX"
            # 回填前记录「用户是否真的配置了项目名」：报告里
            # meta.project 只看配置值，information.project 才看日志识别值。
            configured_project_name = str(project.name or "").strip()
            # 把索引解析出的项目名回填，使报告头 / 系统提示词 / 追问保持一致
            project = project.model_copy(
                update={"name": project.name or archive.project_name}
            )
            skip_error = self._skip_reason(archive, project)
            if skip_error:
                self._finish_job(config_name, job, "已跳过", skip_error)
                logger.info(f"[分析] {skip_error}：{file_name}")
                return AnalysisOutcome(
                    ok=False,
                    skipped=True,
                    file_name=file_name,
                    downloaded=downloaded,
                    error=skip_error,
                    archive=archive,
                    notes=list(archive.notes),
                    project_name=project_label,
                    profile=archive.profile,
                )

            prompt = archive.format_prompt(
                original_file_name=file_name, group_id=group_id,
            )
            if progress:
                await progress(
                    f"格式识别完成（{len(archive.log_files)} 个日志文件、"
                    f"{len(archive.error_images)} 张错误截图），正在调用 AI 检索日志。"
                )

            repo_version = archive.profile.repo_version if archive.profile is not None else ""
            repo_prep = await self._prepare_repo(
                config_name, project.repo,
                file_name=file_name,
                version=repo_version,
            )

            vision_note = ""
            vision_state = self._vision_state(config_name, archive)
            user_content, vision_note = self._build_user_content(
                config_name, prompt, archive, vision_state
            )

            cache_enabled = self._skill_provider is None and self._tool_provider is None
            cached_text = None
            if cache_enabled:
                cached_text = self._cache_get(
                    config_name, file_id or "", file_size or 0,
                    int(settings.analysis_cache_hours or 0),
                )
            response_text: Optional[str]
            if cached_text is not None:
                response_text = cached_text
                logger.info("[分析] 命中分析缓存，跳过 AI 调用")
            else:
                # 分析恒走工具模式：模型自己读日志包与项目仓库。
                # 不支持工具调用的模型在配置校验阶段就会被拒绝。
                log_tools = self._make_log_tools(
                    config_name, settings, project,
                    current_session_id() or new_session_id(config_name),
                    str(zip_path),
                )
                stage_timeout = max(30, int(settings.ai_stage_timeout_seconds or 300))
                response_text = await asyncio.wait_for(
                    self._run_tool_analysis(
                        config_name, settings, user_content, repo_prep.provider,
                        project=project,
                        vision_state=vision_state,
                        log_tools=log_tools,
                        stage_deadline=time.monotonic() + stage_timeout,
                    ),
                    timeout=stage_timeout,
                )
                if response_text and cache_enabled:
                    self._cache_put(
                        config_name, file_id or "", file_size or 0, response_text
                    )
            # 内部指令与模型过渡语不应出现在给用户的报告里
            response_text = strip_vision_requests(response_text)
            response_text = _strip_model_preamble(response_text)

            ai_fallback = False
            if not response_text:
                # 全部候选失败 / 熔断：降级为模板报告，而不是只回一句错误
                response_text = self._fallback_report(
                    archive, project, self.llm_unavailable_summary(config_name)
                )
                ai_fallback = True
                logger.warning("[分析] AI 无有效输出，已降级为基础信息报告")
            elif not self._looks_formatted(response_text):
                response_text = await self._fix_report_format(
                    config_name, settings, response_text, project
                )
            raw_report = response_text or ""

            # 附件：模型可在报告任意位置声明 [附件@...]
            # 这里解析为有序片段，从而支持「文字 → 图 → 文字」的排版
            segments, attach_notes = await self.build_report_segments(
                settings, raw_report, archive, repo_prep.provider,
                project=project, config_name=config_name,
            )
            if vision_note:
                attach_notes.append(vision_note)

            information = self._report_info_values(
                archive=archive, file_name=file_name, downloaded=downloaded,
                project=project, log_count=len(archive.log_files),
                image_count=len(archive.error_images),
                repo_ref=self._repo_ref_value(repo_prep.provider),
                configured_project_name=configured_project_name,
            )
            segments, response_text, rendered, render_notice = await self._prepare_output(
                config_name=config_name,
                settings=settings,
                raw_report=raw_report,
                information=information,
                information_values=information,
                archive=archive,
                project=project,
                configured_project_name=configured_project_name,
                segments=segments,
                notes=attach_notes,
                render_followup=True,
                session_id=current_session_id(),
                show_analysis_usage=True,
            )

            if not response_text:
                self._finish_job(config_name, job, "执行失败", "AI 未返回有效内容")
                return AnalysisOutcome(
                    ok=False, file_name=file_name,
                    error="AI 分析没有返回有效内容，请稍后重试。",
                )

            job.status = "已执行"
            job.log_count = len(archive.log_files)
            job.image_count = len(archive.error_images)
            self._finish_job(
                config_name, job, "已执行",
                "AI 不可用，已降级为基础信息报告" if ai_fallback else "",
            )

            followup_context = self._build_followup_context(
                file_name, prompt,
                budget=max(
                    1024,
                    int(self._context_budget(
                        settings, self.llm, self._llm_cfg(config_name)
                    ) * 0.7),
                ),
            )
            # 归档日志包、解压结果与上下文（使追问可跨天）。
            # 解压目录会整体并入历史记录，因此追问期间不必重复解压。
            history_id, archived_zip = await self._archive_history(
                config_name=config_name,
                settings=settings,
                group_id=group_id,
                file_name=file_name,
                file_id=file_id or "",
                uploader=uploader,
                zip_path=zip_path,
                context=followup_context,
                report=response_text,
                log_count=len(archive.log_files),
                image_count=len(archive.error_images),
                extract_dir=log_tools.extract_dir if log_tools is not None else None,
            )
            # 归档后 zip 已移出工作目录（工作目录稍后会被清理），
            # 把 archive 的路径指向归档副本，使追问仍能从日志包取附件。
            if archived_zip:
                archive.zip_path = archived_zip
            if history_id:
                extract_persisted = True
                archive.extract_dir = str(
                    self.history.extracted_dir(config_name, history_id)
                ) if self.history is not None else ""

            return AnalysisOutcome(
                ok=True,
                file_name=file_name,
                downloaded=downloaded,
                log_count=len(archive.log_files),
                image_count=len(archive.error_images),
                response_text=response_text,
                archive=archive,
                notes=list(archive.notes),
                segments=segments,
                followup_context=followup_context,
                history_id=history_id,
                archived_zip=archived_zip,
                project_name=archive.project_name or project.name or "MaaXXX",
                profile=archive.profile,
                rendered=rendered,
                render_notice=render_notice,
            )

        except asyncio.TimeoutError:
            logger.error(f"[分析] 超时：{file_name}", exc_info=True)
            if job is not None:
                self._finish_job(config_name, job, "执行失败", "超时")
            return AnalysisOutcome(
                ok=False, file_name=file_name,
                error=(
                    "分析超时（AI 阶段）。可以尝试调大 ai_stage_timeout_seconds，"
                    "或减少 max_tool_rounds / agent_deadline_seconds。"
                ),
            )
        except Exception as exc:
            logger.error(f"[分析] 失败：{exc}", exc_info=True)
            if job is not None:
                self._finish_job(config_name, job, "执行失败", str(exc)[:300])
            return AnalysisOutcome(ok=False, file_name=file_name, error=str(exc))
        finally:
            # 解压结果：已并入历史记录的保留（追问期间直接复用），
            # 其余（历史关闭 / 归档失败 / 提前跳过）立即删除，避免残留。
            if log_tools is not None:
                if extract_persisted:
                    log_tools.close()
                else:
                    log_tools.discard()
            # 无论成功失败，都还原仓库位置，避免影响下一次分析
            await self._restore_repo_latest(config_name, settings)
            self._active_repos.pop(config_name, None)
            # 此刻仍持配置工作锁：canonical 已就绪就顺手清掉临时浅克隆
            self._settle_analysis_repo_now(config_name)
            if bool(settings.cleanup_after_done):
                self._cleanup_work_dir(work_dir)

    async def _restore_repo_latest(self, config_name: str,
                                   settings: AnalysisSettings) -> None:
        """分析结束后把仓库还原到分析前的位置（失败不影响分析）。"""
        provider = self._active_repos.get(config_name) or self._repos.get(config_name)
        if provider is None:
            return
        try:
            if await provider.restore_origin():
                logger.info("[分析] 项目代码已还原到分析前的位置")
        except Exception as exc:
            logger.warning(f"[分析] 还原仓库位置失败：{exc}")

    def _finish_job(self, config_name: str, job, status: str, detail: str) -> None:
        """更新任务记录终态并持久化。"""
        job.status = status
        job.detail = detail
        job.finished_at = int(time.time())
        self.s.trim_jobs(config_name)
        self.s.schedule_save_config(config_name)

    # ════════════════════════════════════════════════════════════
    # 子步骤
    # ════════════════════════════════════════════════════════════

    async def _resolve_file_id(self, group_id: int, file_name: str,
                               file_size: Optional[int],
                               settings: AnalysisSettings) -> Optional[str]:
        from ...features.maa.onebot_files import find_group_file_by_name

        found = await find_group_file_by_name(
            self.s, group_id, file_name, file_size=file_size
        )
        return found.file_id if found else None

    def _make_log_tools(self, config_name: str, settings: AnalysisSettings,
                        project: ProjectConfig, session_id: str,
                        zip_path: str) -> LogArchiveTools:
        """
        构造日志包工具。

        解压目录：历史归档开启时放在 `data/<配置>/history/.staging/<会话>`，
        分析成功后整体并入记录目录（`history/<记录>/extracted`），
        于是“解压结果保留到不能再追问”由历史清理统一负责；历史关闭时
        退化为系统临时目录，分析结束即删除。
        """
        extract_dir = ""
        if self.history is not None and settings.history_enabled:
            extract_dir = str(self.history.staging_dir(config_name, session_id))
        return LogArchiveTools(
            zip_path,
            max_file_kb=max(64, int(settings.max_log_file_read_kb or 512)),
            max_result_chars=max(
                2000, int(project.repo.max_tool_result_chars or 30000)
            ),
            max_result_tokens=int(project.repo.max_tool_result_tokens or 0),
            max_total_mb=int(settings.max_total_uncompressed_mb or 0),
            extract_dir=extract_dir,
        )

    @staticmethod
    def archive_limit_error(settings: AnalysisSettings, zip_path: str) -> str:
        """
        内容闸门：解压后总大小超限时返回给用户看的提示，否则空串。

        下载完成后、索引与 AI 之前调用一次即可——通过之后，索引与日志工具
        都不再比对总量；解压时只按实际写出字节复核，防止 zip 头造假。
        """
        probe = probe_archive(
            zip_path, int(settings.max_total_uncompressed_mb or 0)
        )
        if probe.ok:
            return ""
        return probe.reason or "日志包内容无法分析。"

    @staticmethod
    def _skip_reason(archive: ArchiveInfo, project: ProjectConfig) -> str:
        """
        判断是否需要跳过分析，返回原因（空串 = 继续分析）。

        - 未知 UI 在 `project.ui.auto.enabled` 中被关闭 → 跳过
        - auto / known / any：必须命中内容特征
        - prefix：由 `require_log_layout` 决定是否额外校验内容
        """
        profile = archive.profile
        if profile is not None and not project.ui_enabled(profile.ui_key):
            return f"UI {profile.ui_name} 已在 project.ui 中禁用，已跳过分析。"

        mode = str(project.archive_match_mode or "auto").strip().lower()
        require_layout = project.require_log_layout if mode == "prefix" else True
        if require_layout and not archive.is_log_archive:
            return "压缩包内未识别到日志文件或已知 UI 布局，已跳过分析。"
        return ""

    async def _download_archive_parts(
        self,
        *,
        group_id: int,
        file_name: str,
        file_id: Optional[str],
        file_size: int,
        file_url: str = "",
        part: ArchivePart,
        zip_path: Path,
        work_dir: Path,
        settings: AnalysisSettings,
        semaphore: asyncio.Semaphore,
    ) -> tuple[int, list[str], ArchivePartsState]:
        """
        下载并合并同一组分卷日志包（*-part01.zip / *-part02.zip）。

        群文件列表不可用或找不到其他分卷时，退化为只分析当前分卷。

        等待新分卷的静默期由 `LogWatcher` 负责，这里直接拉取列表。
        """
        candidates: dict[int, tuple[str, str, int, str]] = {}
        list_failed = False
        try:
            logger.info(f"[分析] 开始获取群文件列表以查找分卷：{file_name}")
            files = await get_all_files(self.s, group_id)
            logger.info(f"[分析] 群文件列表获取完成：{file_name}（{len(files)} 个文件）")
        except Exception as exc:
            logger.warning(f"[分析] 获取群文件列表失败，无法合并分卷：{exc}")
            files = []
            list_failed = True

        for item in files:
            parsed = parse_archive_part(item.file_name)
            if parsed is None or parsed.base.lower() != part.base.lower():
                continue
            candidates.setdefault(
                parsed.number,
                (item.file_name, item.file_id, int(item.size or 0), item.url),
            )
        candidates[part.number] = (file_name, file_id or "", int(file_size or 0), file_url)

        if len(candidates) <= 1:
            downloaded = await download_group_file(
                self.s, group_id, file_id, zip_path,
                max_bytes=settings.max_zip_bytes(),
                semaphore=semaphore,
                timeout_seconds=max(10, int(settings.download_timeout_seconds or 120)),
                url=file_url,
                file_name=file_name,
            )
            reason = "无法获取群文件列表" if list_failed else "群内未找到其他分卷"
            state = judge_parts_state(
                zip_path, {int(part.number): file_name}, candidates
            )
            note = f"检测到分卷日志包 {file_name}，但{reason}，仅分析当前分卷。"
            if state.incomplete:
                note += f"（{describe_parts_gap(state)}，日志包不完整）"
            return downloaded, [note], state

        parts_dir = work_dir / "parts"
        parts_dir.mkdir(parents=True, exist_ok=True)
        downloaded_paths: list[Path] = []
        merged_names: list[str] = []
        used: dict[int, str] = {}
        failures: list[str] = []
        for number in sorted(candidates):
            name, part_id, _, part_url = candidates[number]
            target = parts_dir / f"part{number:02d}.zip"
            try:
                await download_group_file(
                    self.s, group_id, part_id, target,
                    max_bytes=settings.max_zip_bytes(),
                    semaphore=semaphore,
                    timeout_seconds=max(10, int(settings.download_timeout_seconds or 120)),
                    url=part_url,
                    file_name=name,
                )
                logger.info(f"[分析] 分卷下载完成：{name}")
                downloaded_paths.append(target)
                merged_names.append(name)
                used[number] = name
            except Exception as exc:
                failures.append(f"{name}（{exc}）")
                logger.warning(f"[分析] 分卷下载失败：{name}：{exc}")

        if not downloaded_paths:
            raise RuntimeError("分卷日志包全部下载失败。")

        if len(downloaded_paths) == 1:
            shutil.copyfile(downloaded_paths[0], zip_path)
        else:
            await asyncio.to_thread(self._merge_zip_parts, downloaded_paths, zip_path)

        state = judge_parts_state(zip_path, used, candidates)
        parts_note = (
            f"检测到分卷日志包，已合并 {len(downloaded_paths)} 个分卷："
            + "、".join(merged_names)
        )
        if state.incomplete:
            parts_note += f"（{describe_parts_gap(state)}，日志包不完整）"
        notes = [parts_note]
        if failures:
            notes.append("以下分卷下载失败，结果可能不完整：" + "；".join(failures))
        return zip_path.stat().st_size, notes, state

    @staticmethod
    def _merge_zip_parts(parts: list[Path], target: Path) -> None:
        """把多个分卷 zip 合并成一个临时 zip（同名成员以靠后的分卷为准）。"""
        entries: dict[str, tuple[Path, zipfile.ZipInfo]] = {}
        for path in parts:
            try:
                with zipfile.ZipFile(path) as archive:
                    for info in archive.infolist():
                        if info.is_dir():
                            continue
                        name = info.filename.replace("\\", "/")
                        entries[name] = (path, info)
            except (zipfile.BadZipFile, OSError) as exc:
                logger.warning(f"[分析] 分卷不可读，已跳过：{path}：{exc}")

        if not entries:
            raise RuntimeError("分卷日志包中没有可读取的文件。")

        if target.exists():
            target.unlink()
        with zipfile.ZipFile(target, "w") as output:
            for name, (path, info) in entries.items():
                zinfo = zipfile.ZipInfo(name, date_time=info.date_time)
                zinfo.compress_type = zipfile.ZIP_DEFLATED
                zinfo.external_attr = info.external_attr
                try:
                    with zipfile.ZipFile(path) as archive, archive.open(info) as src:
                        with output.open(zinfo, "w") as dst:
                            shutil.copyfileobj(src, dst, 1024 * 1024)
                except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
                    logger.warning(f"[分析] 合并分卷成员失败：{name}：{exc}")

    async def _build_archive_info(self, zip_path: Path, file_name: str,
                                  project: Optional[ProjectConfig] = None,
                                  extra_notes: Optional[list[str]] = None,
                                  ) -> ArchiveInfo:
        """索引日志包（只读中央目录，不提取日志正文）。"""
        project = project or ProjectConfig()
        logger.info(f"[分析] 开始索引日志包：{file_name}")
        return await asyncio.to_thread(
            build_archive_info,
            str(zip_path),
            original_file_name=file_name,
            project_name=project.name,
            extra_notes=extra_notes,
        )

    # ════════════════════════════════════════════════════════════
    # 图片化报告 / 看图
    # ════════════════════════════════════════════════════════════

    @staticmethod
    def _repo_ref_value(provider: Optional[RepoProvider]) -> str:
        """当前对照的仓库版本；未启用仓库时为空。"""
        if provider is None:
            return ""
        text = str(getattr(provider, "current_ref", "") or "").strip()
        if text.startswith("（") and text.endswith("）"):
            text = text[1:-1]
        return text

    @staticmethod
    def _report_info_values(*, archive, file_name: str, downloaded: int,
                            project: ProjectConfig, log_count: int,
                            image_count: int,
                            repo_ref: str = "",
                            configured_project_name: Optional[str] = None,
                            ) -> dict[str, str]:
        """
        图片化报告头（概览）与 `information.*` 字段的取值。

        项目名按来源拆开：
          - project：日志包识别出的项目名（可能为空）
          - project_configured：用户配置的项目名（可能为空）
          - project_display：合并后的展示名（配置 > 日志 > MaaXXX）

        注意：`project` 字段本身是「日志识别值」，页面框架的
        `meta.project` 才是「用户配置值」。
        """
        profile = archive.profile if archive is not None else None
        configured = (
            str(configured_project_name or "").strip()
            if configured_project_name is not None
            else str(getattr(project, "name", "") or "").strip()
        )
        detected = str(getattr(profile, "project_name", "") or "").strip()
        resolved = (
            str(getattr(archive, "project_name", "") or "").strip()
            if archive is not None else ""
        )
        display = resolved or configured or detected or "MaaXXX"
        if configured:
            project_source = "配置"
        elif detected:
            project_source = "日志"
        else:
            project_source = "默认"
        part_note = next(
            (note for note in (archive.notes if archive is not None else [])
             if str(note).startswith("检测到分卷")),
            "",
        )
        original_name = str(
            getattr(archive, "original_file_name", "") or ""
        ).strip()
        file_label = str(file_name or "").strip() or original_name
        if not file_label and archive is not None:
            file_label = Path(str(getattr(archive, "zip_path", "") or "")).name

        def count(attr: str) -> str:
            return str(int(getattr(archive, attr, 0) or 0)) if archive else "0"

        return {
            # 两种来源 + 合并展示名
            "project": detected,
            "project_configured": configured,
            "project_display": display,
            "project_source": project_source,
            "ui": profile.ui_name if profile is not None else "",
            "ui_version": profile.ui_version if profile is not None else "",
            "module_version": (
                profile.module_version if profile is not None else ""
            ),
            "resource_version": (
                profile.resource_version if profile is not None else ""
            ),
            "framework_version": (
                profile.framework_version if profile is not None else ""
            ),
            "device": profile.device if profile is not None else "",
            "os": profile.os_version if profile is not None else "",
            "screen": (
                str((profile.metadata or {}).get("screen", "") if profile else "")
            ),
            "file": file_label,
            "size": format_bytes(downloaded),
            "log_count": str(log_count),
            "image_count": str(image_count),
            "file_count": count("file_count"),
            "uncompressed_size": (
                format_bytes(int(getattr(archive, "total_uncompressed_size", 0) or 0))
                if archive else ""
            ),
            "log_total": count("log_total"),
            "error_image_total": count("error_image_total"),
            "custom_image_total": count("custom_image_total"),
            "config_total": count("config_total"),
            "repo_ref": str(repo_ref or "").strip(),
            "part_note": part_note,
        }

    @staticmethod
    def _content_has_image(content: Any) -> bool:
        return isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") == "image_url"
            for part in content
        )

    @classmethod
    def _messages_have_images(cls, messages: list[dict]) -> bool:
        return any(
            isinstance(message, dict)
            and cls._content_has_image(message.get("content"))
            for message in messages
        )

    def _vision_state(self, config_name: str, archive: Optional[ArchiveInfo]) -> dict:
        """本次分析可用的看图状态（模型能力 / 张数 / 失败计数）。"""
        vision = self._vision_cfg(config_name)
        config_llm = self._llm_cfg(config_name)
        usable = bool(vision.enabled) and self.llm.has_capability(config_llm, "vision")
        return {
            "vision": vision,
            "config_llm": config_llm,
            "usable": usable,
            "archive": archive,
            "used": 0,
            "failures": 0,
            "disabled": False,
            "note": "",
        }

    def _build_user_content(self, config_name: str, prompt: str,
                            archive: Optional[ArchiveInfo],
                            state: Optional[dict] = None) -> tuple[Any, str]:
        """首轮 user 消息：文本 + 自动注入的错误截图。"""
        state = state or self._vision_state(config_name, archive)
        vision: VisionConfig = state["vision"]
        if not vision.enabled:
            return prompt, ""
        if not state["usable"]:
            return prompt, "未注入错误截图：当前配置没有支持视觉的候选模型。"
        picked = vision_util.select_error_screenshots(archive, vision)
        if not picked:
            return prompt, ""
        parts: list[dict] = [{"type": "text", "text": prompt}]
        for path, data in picked:
            parts.append({
                "type": "text",
                "text": f"以下是日志包中的错误截图：{path}",
            })
            parts.append(vision_util.image_part(data, path, vision.detail))
        state["used"] = len(picked)
        logger.info(f"[分析] 已注入 {len(picked)} 张错误截图")
        return parts, ""

    def _take_vision_requests(self, text: str, state: Optional[dict],
                              project: Optional[ProjectConfig],
                              provider: Optional[RepoProvider]) -> tuple[str, list[dict], str]:
        """
        处理模型主动发起的 `[看图@...]`。

        返回 (清理后的正文, 追加的图片内容段, 备注)。
        """
        cleaned = strip_vision_requests(text) or ""
        if not state or not state.get("vision") or not state["vision"].enabled:
            return cleaned, [], ""
        vision: VisionConfig = state["vision"]
        if not state.get("usable") or state.get("disabled"):
            return cleaned, [], state.get("note", "")

        requests = parse_vision_requests(text)
        if not requests:
            return cleaned, [], ""

        if not vision.allow_model_request:
            return cleaned, [], "模型请求看图已被配置禁用。"

        archive = state.get("archive")
        parts: list[dict] = []
        note = ""
        for request in requests:
            if state["disabled"]:
                break
            room = int(vision.max_images or 0) - int(state.get("used") or 0)
            if room <= 0:
                note = "已达本次分析的图片数量上限，后续看图请求未处理。"
                break
            limit = vision_util.max_image_bytes(vision)
            data: Optional[bytes] = None
            if request.source == "zip" and archive is not None:
                data = vision_util.read_zip_image(
                    str(getattr(archive, "zip_path", "") or ""),
                    request.path, limit,
                )
            elif (request.source == "repo" and provider is not None
                  and vision.attach_repo_templates):
                data = vision_util.read_repo_image(
                    getattr(provider, "root", None), request.path, limit
                )
            if data is None:
                state["failures"] = int(state.get("failures") or 0) + 1
                if state["failures"] >= 2:
                    state["disabled"] = True
                    state["note"] = "连续两次未能读取截图，本次分析已停止看图。"
                    note = state["note"]
                continue
            state["used"] = int(state.get("used") or 0) + 1
            parts.append({"type": "text", "text": f"这是 {request.path}："})
            parts.append(vision_util.image_part(data, request.path, vision.detail))
            logger.info(f"[看图] 已加载 {request.path}（{len(data)} 字节）")

        if not parts:
            return cleaned, [], note
        return cleaned, [{"role": "user", "content": parts}], note

    async def _prepare_output(
        self,
        *,
        config_name: str,
        settings: AnalysisSettings,
        raw_report: str,
        information: Optional[dict[str, str]] = None,
        information_values: Optional[dict[str, str]] = None,
        archive: Optional[ArchiveInfo],
        project: Optional[ProjectConfig] = None,
        configured_project_name: Optional[str] = None,
        segments: list[OutSegment],
        notes: list[str],
        render_followup: bool,
        session_id: str = "",
        show_analysis_usage: bool = False,
    ) -> tuple[list[OutSegment], str, bool, str]:
        """
        生成最终输出：文本分段或图片化报告。

        返回 (片段, 给用户看的文本, 是否已渲染, 渲染降级提示)。
        """
        report_text = strip_attachments(raw_report) or ""
        if show_analysis_usage and report_text.strip():
            session_id = session_id or current_session_id()
            usage = self.llm.session_summary(session_id) if session_id else {}
            notes = [*notes, f"本次分析 Token 用量：{format_usage(usage, exact=True)}"]
        if notes:
            report_text = f"{report_text}\n\n" + "\n".join(
                f"（{note}）" for note in notes
            )
            segments = _append_text_segment(segments, notes)

        report_cfg = self._report_cfg(config_name)
        mode = report_cfg.render_mode()

        def plain(parts: list[OutSegment]) -> list[OutSegment]:
            """文本模式：剥离内部标记，避免泄露给用户。"""
            cleaned: list[OutSegment] = []
            for seg in parts:
                if seg.kind == "text":
                    seg = OutSegment(kind="text",
                                     text=_strip_internal_markers(seg.text))
                cleaned.append(seg)
            return cleaned

        if not report_text.strip() or mode == "text" or not render_followup:
            return plain(segments), _strip_internal_markers(report_text), False, ""

        attachments: dict[str, RenderAttachment] = {}
        for seg in segments:
            if seg.kind not in ("image", "file") or not seg.data or not seg.label:
                continue
            path = seg.label.replace("\\", "/")
            attachments[f"{seg.source}:{path.lower()}"] = RenderAttachment(
                path=path, kind=seg.kind, data=seg.data, origin=seg.origin,
            )

        # 报告头不在正文里：它由主题的 {{information}} 插槽渲染（仅首页）。
        # 纯文本路径不受影响（文本头由 AnalysisOutcome.header_text 提供）。
        markdown = raw_report
        if notes:
            markdown += "\n\n" + "\n".join(f"- {note}" for note in notes)

        configured_project = str(
            configured_project_name
            if configured_project_name is not None
            else getattr(project, "name", "") or ""
        ).strip()
        project_name = (
            (archive.project_name if archive is not None else "")
            or configured_project or "MaaXXX"
        )
        generated_at = time.strftime("%Y-%m-%d %H:%M:%S")
        session_id = session_id or current_session_id()
        usage = self.llm.session_summary(session_id) if session_id else {}
        meta = {
            "title": "日志分析报告",
            # meta.project 是用户配置值；日志识别值在 information.project。
            "project": configured_project,
            "generated_at": generated_at,
            "tool_version": __version__,
            "template": report_cfg.template,
            # 仅主分析展示用量；追问不显示会话累计 token。
            "tokens_input": format_tokens(usage.get("prompt_tokens")) if show_analysis_usage else "",
            "tokens_output": format_tokens(usage.get("completion_tokens")) if show_analysis_usage else "",
            "tokens_total": format_tokens(usage.get("total_tokens")) if show_analysis_usage else "",
            "usage_calls": str(usage.get("calls") or 0) if show_analysis_usage else "",
            "usage_style": "" if show_analysis_usage else "display: none",
            "cache_hit_rate": format_cache_hit_rate(usage) if show_analysis_usage else "",
            "usage_summary": format_usage(usage) if show_analysis_usage else "",
            "provider": "、".join(usage.get("providers") or []) or "-",
            "model": "、".join(usage.get("models") or []) or "-",
            "usage": self._usage_line(usage) if show_analysis_usage else "",
        }
        info_values = (
            information_values if information_values is not None else information
        )
        result = await render_report(
            markdown,
            report_cfg,
            meta=meta,
            attachments=attachments,
            information=information,
            information_values=info_values,
            data_dir=self._data_dir,
            template_root=self._template_root,
        )
        if not result.images:
            notice = ""
            if mode in ("auto", "image"):
                notice = result.reason or "报告渲染失败，已回退为纯文本。"
                if not report_cfg.fallback_to_text:
                    notice += "（fallback_to_text=false：为保证送达仍以纯文本发送）"
                logger.warning(f"[渲染] {notice}")
            return plain(segments), _strip_internal_markers(report_text), False, notice

        final: list[OutSegment] = [
            OutSegment(kind="image", data=image, label="report")
            for image in result.images
        ]
        # 非图片附件仍上传群文件；未内联的图片单独发送
        for seg in segments:
            if seg.kind == "file":
                final.append(seg)
            elif seg.kind == "image":
                key = f"{seg.source}:{seg.label.replace(chr(92), '/').lower()}"
                if key not in result.embedded_images:
                    final.append(seg)

        if report_cfg.attach_markdown:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            name = f"{project_name}-{stamp}-report.md"
            final.append(OutSegment(
                kind="file",
                data=(result.clean_markdown or raw_report).encode("utf-8"),
                name=name,
                label=name,
                origin="Markdown 报告",
            ))
        return final, report_text, True, ""

    @staticmethod
    def _usage_line(usage: dict) -> str:
        """把会话用量压成一行，供模板 `{{usage}}` 直接使用。"""
        if not usage or not usage.get("calls"):
            return ""
        pairs = usage.get("pairs") or {}
        labels = " · ".join(
            f"{pair} ×{count}"
            for pair, count in sorted(
                pairs.items(), key=lambda item: (-item[1], item[0])
            )
        )
        line = format_usage(usage)
        if labels:
            line += f" · {labels}"
        return line

    @staticmethod
    def _looks_formatted(text: str) -> bool:
        """报告是否具备可渲染的结构（section 标记或传统小节标题）。"""
        if not text or not text.strip():
            return False
        if re.search(r"<!--\s*(?:section|小节)\s*[:：]", text):
            return True
        return any(
            marker in text
            for marker in ("结论：", "关键证据：", "可能原因：", "处理建议：")
        )

    async def _fix_report_format(self, config_name: str,
                                 settings: AnalysisSettings,
                                 text: str,
                                 project: Optional[ProjectConfig]) -> str:
        """输出格式不符合约定时，做一次纠错重试（只整理格式）。"""
        logger.info("[分析] 报告缺少结构标记，尝试一次格式纠错")
        prompt = (
            "下面是对一份日志包的分析草稿，但格式不符合要求。\n"
            "请**只做格式整理**，不要新增或删除结论、证据与建议。\n"
            "要求：从一个 `<!-- section: 标题 -->` 开始，按主题分块"
            "（如 结论 / 关键证据 / 可能原因 / 处理建议 / 需要补充）；"
            "需要换页时单独一行写 `<!-- page-break -->`。\n\n"
            "草稿：\n" + text
        )
        try:
            fixed = await asyncio.wait_for(
                self._call_ai(settings, prompt, project, config_name=config_name),
                timeout=60,
            )
        except Exception as exc:
            logger.warning(f"[分析] 格式纠错失败，保留原报告：{exc}")
            return text
        if fixed and self._looks_formatted(fixed):
            return fixed
        return text

    @staticmethod
    def _fallback_report(archive: Optional[ArchiveInfo],
                         project: Optional[ProjectConfig],
                         failure: str = "") -> str:
        """模型全部失败（含熔断）时的兜底报告：只陈述已知事实。"""
        project_name = (
            (archive.project_name if archive is not None else "")
            or (project.name if project is not None else "")
            or "MaaXXX"
        )
        log_files = getattr(archive, "log_files", []) if archive is not None else []
        error_images = getattr(archive, "error_images", []) if archive is not None else []
        notes = getattr(archive, "notes", []) if archive is not None else []
        lines = [
            "<!-- section: 结论 -->",
            f"{project_name} 的 AI 分析暂时不可用（端点无响应、鉴权失败或配额耗尽），"
            "以下为日志包的基础信息，请稍后重试。",
        ]
        if failure:
            lines.extend(["", f"失败原因：{failure}"])
        lines.extend([
            "",
            "<!-- section: 关键证据 -->",
            f"- 日志文件：{len(log_files)} 个"
            + (f"（{'、'.join(str(n) for n in log_files[:4])}）" if log_files else ""),
            f"- 错误截图：{len(error_images)} 张",
        ])
        if notes:
            lines.extend(f"- {note}" for note in notes[:6])
        lines.extend([
            "",
            "<!-- section: 处理建议 -->",
            "1. 稍后重新上传日志包再试一次。",
            "2. 鉴权失败请在 `llm.providers[].api_key` 填面板「设置」页里的密钥；"
            "配额耗尽（429）请等待配额窗口恢复、降低并发或补充其他端点。",
        ])
        return "\n".join(lines)

    async def _call_ai(self, settings: AnalysisSettings, prompt: str,
                       project: Optional[ProjectConfig] = None,
                       *, config_name: str = "") -> Optional[str]:
        """普通文本调用（无工具），只用于格式纠错等纯文本整理。"""
        system_prompt = self._system_prompt(settings, project)
        config_llm = self._llm_cfg(config_name)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ]
        budget = self._context_budget(settings, self.llm, config_llm)
        # 单轮调用没有历史可压缩：首轮按「预算 − 系统提示词」稳定裁剪一次，
        # 避免依赖端点返回 400 后再改提示词（那会浪费一次请求）。
        system_tokens = estimate_tokens(system_prompt)
        ratio = max(0.2, min(1.0, (budget - system_tokens - 256) / max(1, budget)))
        messages = ConversationCompactor(
            budget=budget, policy=self._compaction_policy(settings)
        ).prepare(messages, first_user_ratio=ratio)
        try:
            reply = await self.llm.chat(
                config_llm, messages,
                config_name=config_name,
                need=(("vision",) if self._messages_have_images(messages) else ()),
                max_context_tokens=int(settings.max_context_tokens or 0),
                max_tokens=None,
                phase="analysis",
                use_breaker=bool(settings.circuit_breaker_enabled),
            )
        except ContextOverflowError:
            # 输入超限：按预算裁剪后再试一次（不切换候选）
            budget = self._context_budget(settings, self.llm, config_llm)
            logger.warning(f"[分析] 上下文超限，裁剪提示词后重试（预算 {budget} tokens）")
            messages = self._trim_messages_to_budget(messages, int(budget * 0.7))
            try:
                reply = await self.llm.chat(
                    config_llm, messages,
                    config_name=config_name,
                    max_context_tokens=int(settings.max_context_tokens or 0),
                    phase="analysis-trimmed",
                    use_breaker=bool(settings.circuit_breaker_enabled),
                )
            except ContextOverflowError:
                logger.error("[分析] 裁剪后仍然上下文超限")
                return None
        if reply is None:
            return None
        text: Optional[str] = reply.content
        if reply.truncated:
            text = await self._retry_truncated(
                config_llm, messages, text, config_name, settings, "analysis"
            )
        return text

    async def _retry_truncated(self, config_llm: ConfigLLM,
                               messages: list[dict], text: Optional[str],
                               config_name: str, settings: AnalysisSettings,
                               phase: str, *, tools: Optional[list[dict]] = None,
                               tool_choice: str = "auto") -> Optional[str]:
        """输出被 max_tokens 截断时，要求模型在相同预算内重新给出完整报告。"""
        logger.warning(f"[分析] {phase} 输出被截断（finish_reason=length），重试一次")
        retry_messages = list(messages) + [
            {"role": "assistant", "content": text or ""},
            {"role": "user", "content": (
                "上一个回答因超出输出长度被截断。请重新输出完整报告，"
                "删除重复与无关内容，保留全部结论、关键证据与处理建议。"
            )},
        ]
        try:
            need: tuple[str, ...] = ("tools",) if tools else ()
            if self._messages_have_images(retry_messages):
                need = need + ("vision",)
            reply = await self.llm.chat(
                config_llm, retry_messages,
                config_name=config_name,
                need=need,
                tools=tools or None,
                tool_choice=tool_choice,
                max_context_tokens=int(settings.max_context_tokens or 0),
                phase=f"{phase}-truncated-retry",
                use_breaker=bool(settings.circuit_breaker_enabled),
            )
        except Exception as exc:
            logger.warning(f"[分析] 截断重试失败：{exc}")
            return text
        if reply is None or not reply.content:
            return text
        if reply.truncated:
            return reply.content + "\n\n（报告可能因长度限制被截断。）"
        return reply.content

    @staticmethod
    def _system_prompt(settings: AnalysisSettings,
                       project: Optional[ProjectConfig] = None) -> str:
        """系统提示词：配置自定义优先，否则按项目名生成默认人设。"""
        custom = str(settings.system_prompt or "").strip()
        if custom:
            prompt = custom
        else:
            name = str(project.name or "").strip() if project is not None else ""
            prompt = build_system_prompt(name)
        return prompt

    # ════════════════════════════════════════════════════════════
    # 分析历史
    # ════════════════════════════════════════════════════════════

    async def _archive_history(self, *, config_name: str, settings: AnalysisSettings,
                         group_id: int, file_name: str, file_id: str,
                         uploader: str, zip_path: Path, context: str,
                         report: str, log_count: int,
                         image_count: int,
                         extract_dir: Optional[Path] = None) -> tuple[str, str]:
        """
        归档日志包、解压结果与追问上下文到历史目录。

        返回 (history_id, 归档后的 zip 路径)；未启用或失败时返回 ("", "")。
        归档成功后工作目录中的 source.zip 会被移走，因此 cleanup 不会误删；
        `extract_dir` 会整体移入记录目录，其生命周期与追问能力一致。
        """
        if self.history is None or not settings.history_enabled:
            return "", ""
        try:
            record = await self.history.add_async(
                config_name=config_name,
                group_id=str(group_id),
                file_name=file_name,
                source_zip=zip_path,
                context=context,
                report=report,
                message_ids=[],   # 消息 ID 稍后由 watcher 补充
                file_id=file_id,
                uploader=uploader,
                log_count=log_count,
                image_count=image_count,
                extract_dir=extract_dir,
            )
            if record is None:
                return "", ""
            archived = self.history.read_zip(config_name, record)
            return record.id, str(archived) if archived else ""
        except Exception as exc:
            logger.warning(f"[分析] 归档历史失败，已跳过：{exc}", exc_info=True)
            return "", ""

    # ════════════════════════════════════════════════════════════
    # 结果附图 / 附件
    # ════════════════════════════════════════════════════════════

    async def build_report_segments(
        self, settings: AnalysisSettings, report: str,
        archive: Optional[ArchiveInfo],
        provider: Optional[RepoProvider],
        *, project: Optional[ProjectConfig] = None,
        allow_files: bool = True,
        config_name: str = "",
    ) -> tuple[list[OutSegment], list[str]]:
        """
        把报告切成「文本 / 图片 / 文件」有序片段，并为附件取出字节。

        这是附图与附件发送的统一入口，分析路径与追问路径共用。
        """
        if not report:
            return [], []
        try:
            max_images = (
                0 if not settings.send_images
                else max(0, int(settings.max_report_images or 0))
            )
            max_files = (
                0 if not (settings.send_files and allow_files)
                else max(0, int(settings.max_report_files or 0))
            )
            # 单文件体积上限：0 = 关闭文件附件（与 send_files=false 等价），
            # 不再静默回退成 20 MB。
            raw_mb = settings.max_file_attachment_mb
            file_limit_mb = 20 if raw_mb is None else int(raw_mb)
            if file_limit_mb <= 0:
                max_files = 0
            max_file_bytes = max(1, file_limit_mb) * 1024 * 1024
            if max_images <= 0 and max_files <= 0:
                # 两类附件都关闭：只保留文本片段，不能留下空数据的附件段
                return text_segments(report), []

            # 从本地仓库取附件（仅 @项目 来源；@日志 由压缩包直接读取）
            repo_files: dict[str, bytes] = {}
            if settings.send_repo_images and provider is not None:
                wanted = find_repo_attachment_names(report)
                # 图片与文件分别限流，避免把整仓库读进内存
                wanted = self._limit_attachment_requests(
                    wanted, max_images, max_files
                )
                if wanted:
                    found = await asyncio.to_thread(
                        provider.find_files, wanted, max(max_images, max_files) + 4
                    )
                    repo_files = {rel: data for rel, data in found}

            return build_report_segments(
                report, archive,
                repo_files=repo_files,
                max_images=max_images,
                max_files=max_files,
                # 图片不再按体积裁剪：渲染时按内容宽度等比缩放
                max_image_bytes=0,
                max_file_bytes=max_file_bytes,
            )
        except Exception as exc:
            logger.warning(f"[附件] 解析失败，已跳过：{exc}", exc_info=True)
            return text_segments(report), []

    @staticmethod
    def _limit_attachment_requests(paths: list[str], max_images: int,
                                   max_files: int) -> list[str]:
        """按图片/文件各自上限裁剪仓库检索请求，避免无谓遍历。"""
        images: list[str] = []
        files: list[str] = []
        for path in paths:
            suffix = Path(path.replace("\\", "/")).suffix.lower()
            if suffix in IMAGE_SUFFIXES:
                if len(images) < max_images:
                    images.append(path)
            elif len(files) < max_files:
                files.append(path)
        return images + files

    # ════════════════════════════════════════════════════════════
    # 追问答疑
    # ════════════════════════════════════════════════════════════

    @staticmethod
    def _build_followup_context(file_name: str, prompt: str,
                                *, budget: int = 0) -> str:
        """
        构造追问会话的首轮上下文。

        **顺序很重要**：把日志包格式说明原样放在最前面，使其与分析阶段的首条
        user 消息共享前缀，从而命中 provider 的提示词缓存；文件名等
        本次分析独有的信息放在末尾，避免开头就发生分歧。

        `budget > 0` 时按 token 预算裁剪：先保留开头说明（与缓存前缀一致），
        再补末尾信息；预算不足时从尾部开始丢，绝不让追问种子无声超限。
        """
        tail = (
            f"【本次分析信息】日志包：{file_name}。"
            "以上内容是分析时提供的日志包结构说明，可直接引用；"
            "日志内容可用工具重新检索，无需让用户重新上传日志。"
        )
        body = prompt
        if budget <= 0:
            return body + "\n\n" + tail
        if estimate_tokens(body) + estimate_tokens(tail) <= budget:
            return body + "\n\n" + tail

        tail_budget = estimate_tokens(tail)
        if tail_budget >= budget:
            return trim_to_tokens(body, budget)
        trimmed = trim_to_tokens(
            body, budget - tail_budget,
            suffix="\n...[格式说明已按追问预算裁剪，可用 log_list_files 查看实际结构]",
        )
        logger.info(
            f"[追问] 种子上下文按预算裁剪：{estimate_tokens(body)} → "
            f"{estimate_tokens(trimmed)} tokens（预算 {budget}）"
        )
        return (trimmed + "\n\n" + tail).strip()

    @staticmethod
    def _budget_followup_seed(messages: list[dict], budget: int) -> list[dict]:
        """
        按优先级把追问种子消息裁到预算内。

        种子 = `[system, user(日志包格式说明), assistant(上次报告), …QA]`。
        格式说明与分析阶段共享前缀缓存，优先保留；上次报告只占剩余预算，
        被裁时明确告知模型“可用工具重新检索”，避免它拿残报告当全文引用。
        其余 QA 历史交给压缩器。
        """
        if budget <= 0 or len(messages) < 3:
            return messages
        result = list(messages)
        head = result[0]
        system_tokens = (
            estimate_tokens(str(head.get("content") or ""))
            if head.get("role") == "system" else 0
        )
        # 末尾还要追加追问指令（约 200 tokens），先预留
        available = budget - system_tokens - 256
        if available <= 0:
            return result

        index = next(
            (i for i, message in enumerate(result) if message.get("role") == "user"),
            None,
        )
        if index is None:
            return result
        summary = result[index].get("content")
        if not isinstance(summary, str):
            return result

        summary_tokens = estimate_tokens(summary)
        summary_budget = max(1024, int(available * 0.7))
        if summary_tokens > summary_budget:
            trimmed = trim_to_tokens(
                summary, summary_budget,
                suffix="\n...[追问种子已按预算裁剪，可用工具重新检索]",
            )
            result[index] = {**result[index], "content": trimmed}
            summary_tokens = estimate_tokens(trimmed)
            logger.info(
                f"[追问] 首轮种子按预算裁剪："
                f"{estimate_tokens(summary)} → {summary_tokens} tokens"
            )

        report_index = index + 1
        if (report_index < len(result)
                and result[report_index].get("role") == "assistant"):
            report = result[report_index].get("content")
            if isinstance(report, str):
                remaining = max(256, available - summary_tokens)
                if estimate_tokens(report) > remaining:
                    result[report_index] = {
                        **result[report_index],
                        "content": trim_to_tokens(
                            report, remaining,
                            suffix="\n...[上次报告已按追问预算裁剪，"
                                   "结论请以本次回答为准]",
                        ),
                    }
                    logger.info(
                        f"[追问] 上次报告按预算裁剪："
                        f"{estimate_tokens(report)} → {remaining} tokens 以内"
                    )
        return result

    async def answer_followup(self, *, settings: AnalysisSettings,
                              messages: list[dict], question: str,
                              archive: Optional[ArchiveInfo] = None,
                              provider: Optional[RepoProvider] = None,
                              project: Optional[ProjectConfig] = None,
                              config_name: str = "",
                              session_id: str = "",
                              file_name: str = "",
                              group_id: str = "",
                              ) -> Optional["FollowupAnswer"]:
        """
        回答追问（会话上下文包装）。

        同一次分析及其后续追问共用一个 `session_id`，用量因此可以按会话聚合。
        """
        sid = session_id or new_session_id(config_name)
        # 与主分析同一层预算：追问的模型调用段（普通调用 / 工具循环 / 收敛 /
        # 上下文压缩 / 截断重试）统一受 ai_stage_timeout_seconds 约束，到点即
        # 放弃本次回答，并给出可操作的提示（此前这一段完全没有超时判定）。
        stage_timeout = max(30, int(settings.ai_stage_timeout_seconds or 300))
        with config_log_context(config_name), session_context(
            sid, config_name, file_name, group_id
        ):
            try:
                return await asyncio.wait_for(
                    self._answer_followup_inner(
                        settings=settings,
                        messages=messages,
                        question=question,
                        archive=archive,
                        provider=provider,
                        project=project,
                        config_name=config_name,
                        stage_deadline=time.monotonic() + stage_timeout,
                    ),
                    timeout=stage_timeout,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    f"[追问] AI 阶段超时（{stage_timeout}s），放弃本次回答"
                )
                return FollowupAnswer(
                    text=(
                        f"这次追问超时了（AI 阶段超过 {stage_timeout} 秒）。\n"
                        "可以稍后重试；把问题拆小一点，或调大 "
                        "`ai_stage_timeout_seconds` 会更容易拿到结果。"
                    ),
                )

    async def _answer_followup_inner(self, *, settings: AnalysisSettings,
                                     messages: list[dict], question: str,
                                     archive: Optional[ArchiveInfo] = None,
                                     provider: Optional[RepoProvider] = None,
                                     project: Optional[ProjectConfig] = None,
                                     config_name: str = "",
                                     stage_deadline: float | None = None,
                                     ) -> Optional["FollowupAnswer"]:
        """
        基于已有会话上下文回答追问。

        把历史消息 + 新问题发给模型；失败时返回 None。

        返回 FollowupAnswer，其中 segments 已解析附件指令并按原位置排列，
        text 是剥离指令后的纯文本，供上层发送。
        """
        config_llm = self._llm_cfg(config_name)
        repo_cfg = project.repo if project is not None else RepoConfig()

        # 追问与分析阶段一样恒走工具模式：让 AI 直接读日志包原始文件与项目代码。
        log_tools = None
        if archive is not None:
            zip_path = str(getattr(archive, "zip_path", "") or "")
            if zip_path:
                candidate = LogArchiveTools(
                    zip_path,
                    max_file_kb=max(64, int(settings.max_log_file_read_kb or 512)),
                    max_result_chars=max(
                        2000, int(repo_cfg.max_tool_result_chars or 30000)
                    ),
                    max_result_tokens=int(repo_cfg.max_tool_result_tokens or 0),
                    max_total_mb=int(settings.max_total_uncompressed_mb or 0),
                    # 归档目录里的解压结果：存在就直接复用，不重复解压
                    extract_dir=str(getattr(archive, "extract_dir", "") or ""),
                )
                if candidate.available():
                    log_tools = candidate

        repo_tools = RepoTools(provider, repo_cfg) if provider is not None else None
        with ExitStack() as resources:
            if log_tools is not None:
                resources.callback(log_tools.release)
            tools, extension_tools, system_prompt = self._agent_setup(
                AgentToolContext(config_name, "followup", log_tools, resources),
                settings, project, repo_tools,
            )
            # 追问指令放在末尾，复用分析阶段的系统提示词前缀。
            base = [{"role": "system", "content": system_prompt}] + list(messages)
            schema_tokens = (
                estimate_tokens(json.dumps(tools, ensure_ascii=False)) if tools else 0
            )
            budget = max(
                2048,
                self._context_budget(settings, self.llm, config_llm) - schema_tokens,
            )
            base = self._budget_followup_seed(base, budget)
            compactor = self._compactor(config_name, settings, "followup", budget)
            base = compactor.prepare(
                base,
                first_user_ratio=(
                    0.7 if getattr(settings, "context_compact_enabled", True) else 1.0
                ),
            )
            if compactor.needs_compaction(base):
                base = await compactor.compact(base)
            # 把裁剪/压缩结果写回会话历史，避免下一轮重复处理同一个区段
            prepared_tail = [m for m in base if m.get("role") != "system"]
            if prepared_tail != messages:
                messages[:] = prepared_tail

            followup_note = (
                "【追问答疑模式】\n"
                "用户正在就上面那次分析继续提问。日志包与项目代码的工具仍然可用，"
                "需要证据时直接用工具检索，不要要求用户重新上传日志。"
                "回答要简洁、面向普通用户，不要输出 Markdown 大段代码。\n"
                "追问时同样可以声明附件，必须指定来源与相对路径："
                "`[附件@日志: on_error/xxx.png]`、`[附件@项目: assets/.../PVP.json]`。"
                "图片与文件由 Bot 按后缀自动区分；如果确实找不到，直接说明找不到，不要编造路径。"
            )
            payload: list[dict] = list(base)
            payload.append({
                "role": "user",
                "content": f"{followup_note}\n\n【用户追问】\n{question}",
            })

            try:
                if tools:
                    raw = await self._run_tool_loop(
                        config_name=config_name,
                        settings=settings,
                        messages=payload,
                        tools=tools,
                        repo_tools=repo_tools,
                        log_tools=log_tools,
                        project=project,
                        phase="followup",
                        vision_state=self._vision_state(config_name, archive),
                        convergence_prompt=(
                            "检索已结束，请立即基于现有信息作答，不要再调用工具。"
                        ),
                        compactor=compactor,
                        extension_tools=extension_tools,
                        stage_deadline=stage_deadline,
                    )
                else:
                    try:
                        reply = await self.llm.chat(
                            config_llm, payload,
                            config_name=config_name,
                            need=(("vision",) if self._messages_have_images(payload) else ()),
                            max_context_tokens=int(settings.max_context_tokens or 0),
                            phase="followup",
                            use_breaker=bool(settings.circuit_breaker_enabled),
                        )
                    except ContextOverflowError:
                        logger.warning("[追问] 上下文超限，自动压缩历史后重试")
                        payload = await compactor.force_compact(payload)
                        messages[:] = [m for m in payload if m.get("role") != "system"]
                        reply = await self.llm.chat(
                            config_llm, payload,
                            config_name=config_name,
                            need=(("vision",) if self._messages_have_images(payload) else ()),
                            max_context_tokens=int(settings.max_context_tokens or 0),
                            phase="followup-compacted",
                            use_breaker=bool(settings.circuit_breaker_enabled),
                        )
                    raw = reply.content if reply is not None else None
                    if reply is not None and reply.truncated:
                        raw = await self._retry_truncated(
                            config_llm, payload, raw, config_name, settings, "followup"
                        )
            except Exception as exc:
                logger.warning(f"[追问] 调用失败：{exc}", exc_info=True)
                return None

        if not raw:
            return None
        raw = strip_vision_requests(raw) or ""
        raw = _strip_model_preamble(raw) or ""
        if not raw:
            return None

        # 追问同样支持附件：解析为有序片段，避免指令行漏成文字
        segments, notes = await self.build_report_segments(
            settings, raw, archive, provider, project=project,
            config_name=config_name,
        )
        # 追问不显示整块报告头，但页眉/页脚仍可读取 information.* 字段。
        downloaded = 0
        if archive is not None and str(getattr(archive, "zip_path", "") or ""):
            try:
                downloaded = int(Path(str(archive.zip_path)).stat().st_size)
            except OSError:
                downloaded = 0
        followup_information = self._report_info_values(
            archive=archive,
            file_name=str(getattr(archive, "original_file_name", "") or ""),
            downloaded=downloaded,
            project=project or ProjectConfig(),
            log_count=len(archive.log_files) if archive is not None else 0,
            image_count=len(archive.error_images) if archive is not None else 0,
            repo_ref=self._repo_ref_value(provider),
        )
        report_cfg = self._report_cfg(config_name)
        segments, text, rendered, render_notice = await self._prepare_output(
            config_name=config_name,
            settings=settings,
            raw_report=raw,
            information_values=followup_information,
            archive=archive,
            project=project,
            segments=segments,
            notes=notes,
            render_followup=bool(report_cfg.render_followup),
            session_id=current_session_id(),
        )
        if render_notice:
            segments = _append_text_segment(segments, [render_notice])
            text = f"{text}\n\n（{render_notice}）" if text else render_notice
        return FollowupAnswer(
            text=text, segments=segments, rendered=rendered,
            render_notice=render_notice,
        )

    async def _run_tool_loop(
        self,
        *,
        config_name: str,
        settings: AnalysisSettings,
        messages: list[dict],
        tools: list[dict],
        repo_tools: Optional[RepoTools],
        log_tools: Optional["LogArchiveTools"],
        project: Optional[ProjectConfig] = None,
        phase: str = "analysis",
        convergence_prompt: str = "",
        vision_state: Optional[dict] = None,
        compactor: Optional[ConversationCompactor] = None,
        extension_tools: Mapping[str, AgentTool] | None = None,
        stage_deadline: float | None = None,
    ) -> Optional[str]:
        """
        统一的工具循环（分析与追问共用）。

        限制：最大轮次、总时长、单轮工具数、上下文 token 预算。
        """
        repo_cfg = project.repo if project is not None else RepoConfig()
        config_llm = self._llm_cfg(config_name)
        max_rounds = max(1, int(repo_cfg.max_tool_rounds or 8))
        deadline = time.monotonic() + max(60, int(repo_cfg.agent_deadline_seconds or 600))
        if extension_tools:
            if stage_deadline is not None:
                deadline = min(deadline, stage_deadline)
            deadline -= self.CONVERGENCE_RESERVE_SECONDS
        per_round = max(1, int(repo_cfg.max_tool_calls_per_round or 6))
        # 工具 schema 也占用输入 token，必须从预算中预留
        tool_schema_tokens = (
            estimate_tokens(json.dumps(tools, ensure_ascii=False)) if tools else 0
        )
        context_budget = max(
            2048,
            self._context_budget(settings, self.llm, config_llm) - tool_schema_tokens,
        )
        tool_token_budget = max(
            512,
            int(repo_cfg.max_tool_context_tokens or 0)
            or int(context_budget * 0.5),
        )

        last_text = ""
        tool_calls_total = 0
        overflow_retries = 0
        round_index = 0
        stop_reason = "达到工具轮次上限"
        compactor = compactor or self._compactor(
            config_name, settings, phase, context_budget
        )
        # 首轮输入按预算稳定裁剪一次；之后历史只追加，不改写前缀
        first_user_ratio = (
            0.6 if getattr(settings, "context_compact_enabled", True) else 1.0
        )
        messages = compactor.prepare(
            messages, first_user_ratio=first_user_ratio
        )

        while round_index < max_rounds:
            if time.monotonic() >= deadline:
                logger.warning(f"[{phase}] 工具循环达到时长上限，使用已有内容")
                stop_reason = "达到工具循环时长上限"
                break
            round_index += 1
            if compactor.needs_compaction(messages):
                messages = await compactor.compact(messages)
            try:
                reply = await self.llm.chat(
                    config_llm, messages,
                    config_name=config_name,
                    need=("tools",),
                    tools=tools,
                    max_context_tokens=int(settings.max_context_tokens or 0),
                    phase=phase,
                    use_breaker=bool(settings.circuit_breaker_enabled),
                )
            except ContextOverflowError:
                if overflow_retries >= 2:
                    logger.error(f"[{phase}] 上下文仍然超限，放弃本轮工具调用")
                    stop_reason = "上下文多次超限"
                    break
                overflow_retries += 1
                logger.warning(
                    f"[{phase}] 上下文超限，自动压缩历史后重试"
                    f"（第 {overflow_retries} 次）"
                )
                compacted = await compactor.force_compact(messages)
                if compactor.tokens(compacted) < compactor.tokens(messages):
                    messages = compacted
                else:
                    # 无法摘要（例如中间没有可压缩区段）：退回激进裁剪
                    messages = self._enforce_context_budget(
                        messages, context_budget, tool_token_budget
                    )
                    messages = self._shrink_tool_results(messages, aggressive=True)
                continue

            if reply is None:
                logger.warning(f"[{phase}] 工具轮次调用失败，使用已有内容")
                stop_reason = "模型请求失败"
                break
            if reply.content:
                last_text = reply.content

            # 看图请求：先处理指令，再把正文写回 assistant 消息
            content, image_messages, vision_note = self._take_vision_requests(
                reply.content or "", vision_state, project,
                self._repo_provider_for(config_name),
            )
            if vision_note:
                last_text = (last_text + f"\n\n（{vision_note}）").strip()

            if not reply.wants_tools:
                if reply.truncated:
                    return await self._retry_truncated(
                        config_llm, messages, last_text, config_name, settings, phase,
                        tools=tools, tool_choice="none",
                    )
                return content or last_text or None

            messages.append({
                "role": "assistant",
                "content": content,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": call.raw_arguments,
                        },
                    }
                    for call in reply.tool_calls
                ],
            })

            executed = reply.tool_calls[:per_round]
            skipped = reply.tool_calls[per_round:]
            if skipped:
                logger.info(
                    f"[{phase}] 本轮 {len(reply.tool_calls)} 个工具调用，"
                    f"仅执行前 {per_round} 个；其余明确告知跳过"
                )
            for call in executed:
                tool_calls_total += 1
                remaining = deadline - time.monotonic() if extension_tools else None
                if remaining is not None and remaining <= 0:
                    result = "检索时限已到，工具未执行。"
                elif call.parse_error:
                    result = f"参数解析失败：{call.parse_error}"
                elif extension_tools and call.name in extension_tools:
                    assert remaining is not None
                    try:
                        raw_result = await asyncio.wait_for(
                            extension_tools[call.name].invoke(call.arguments),
                            timeout=min(remaining, self.EXTENSION_TOOL_TIMEOUT_SECONDS),
                        )
                        if not isinstance(raw_result, str):
                            raise TypeError("extension tool must return str")
                        result = raw_result
                    except asyncio.TimeoutError:
                        result = "诊断工具调用超时，请使用已有证据继续。"
                    except Exception:
                        logger.warning("[%s] 诊断工具 %s 执行失败", phase, call.name)
                        result = "诊断工具调用失败，请使用已有证据继续。"
                else:
                    result = await self._dispatch_agent_tool(
                        call.name, call.arguments, repo_tools, log_tools
                    )
                result = trim_to_tokens(
                    result, tool_token_budget, suffix="\n...[工具结果已截断]"
                )
                logger.info(
                    f"[{phase}] 工具 {call.name} → "
                    f"{format_tokens(estimate_tokens(result))} tokens"
                )
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": result,
                })

            # 未执行的调用也必须回填 tool 结果，否则严格端点会因
            # assistant.tool_calls 与 tool 消息不配对而返回 400。
            for call in skipped:
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": (
                        f"本轮工具调用数超过上限（{per_round}），未执行。"
                        "请减少并发调用或改用更精确的查询。"
                    ),
                })

            if image_messages:
                messages.extend(image_messages)

        if tool_calls_total == 0:
            return last_text or None

        logger.info(
            f"[{phase}] 工具循环结束：{stop_reason}；"
            f"已进行 {round_index}/{max_rounds} 轮，"
            f"共处理 {tool_calls_total} 次工具调用"
            f"（单轮上限 {per_round} 次）；要求模型基于已有结果输出"
        )
        messages.append({
            "role": "user",
            "content": convergence_prompt or (
                "检索已结束，请立即基于目前掌握的信息输出最终分析报告，"
                "不要再请求调用工具。格式与之前一致。"
            ),
        })
        if compactor.needs_compaction(messages):
            messages = await compactor.compact(messages)
        try:
            # 保留 tools 定义、仅禁止调用：工具 schema 属于提示词前缀的一部分，
            # 收敛时移除会让整段前缀缓存失效。
            final = await self.llm.chat(
                config_llm, messages,
                config_name=config_name,
                need=(("tools", "vision")
                      if self._messages_have_images(messages)
                      else ("tools",)),
                tools=tools or None,
                tool_choice="none",
                max_context_tokens=int(settings.max_context_tokens or 0),
                phase=f"{phase}-converge",
                use_breaker=bool(settings.circuit_breaker_enabled),
            )
            if final and final.content:
                if final.truncated:
                    return await self._retry_truncated(
                        config_llm, messages, final.content,
                        config_name, settings, phase,
                        tools=tools, tool_choice="none",
                    )
                return final.content
        except Exception as exc:
            logger.warning(f"[{phase}] 收敛调用失败：{exc}")
        return last_text or None

    @staticmethod
    def _shrink_tool_results(messages: list[dict], *, aggressive: bool = False
                             ) -> list[dict]:
        """把历史的 tool 结果折叠到更小的预算。"""
        result: list[dict] = []
        for message in messages:
            if message.get("role") != "tool":
                result.append(message)
                continue
            content = str(message.get("content") or "")
            limit = 512 if aggressive else 2048
            folded = fold_text(content, limit) if content else content
            result.append({**message, "content": folded})
        return result

    @staticmethod
    def _trim_messages_to_budget(messages: list[dict], budget: int) -> list[dict]:
        """普通调用（无工具）超限时的兜底裁剪：先丢图片，再裁文本。"""
        result: list[dict] = []
        for message in messages:
            copied = dict(message)
            content = copied.get("content")
            if isinstance(content, list):
                texts = [
                    str(part.get("text") or "")
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                copied["content"] = "\n".join(text for text in texts if text)
            result.append(copied)

        total = estimate_messages_tokens(result)
        if total <= budget:
            return result
        # 从最大的非系统消息开始裁剪
        for index in sorted(
            range(len(result)),
            key=lambda i: estimate_tokens(str(result[i].get("content") or "")),
            reverse=True,
        ):
            if total <= budget:
                break
            if result[index].get("role") == "system":
                continue
            content = str(result[index].get("content") or "")
            if not content:
                continue
            share = max(256, int(budget * 0.8))
            result[index] = {
                **result[index],
                "content": trim_to_tokens(content, share),
            }
            total = estimate_messages_tokens(result)
        return result

    def _enforce_context_budget(self, messages: list[dict], budget: int,
                                tool_budget: int) -> list[dict]:
        """在重发全量历史前，按 token 预算折叠较早的工具结果。"""
        if not messages:
            return messages
        result = list(messages)
        total = estimate_messages_tokens(result)
        if total <= budget:
            return result

        # 1) 折叠工具结果（从较早的开始）
        for index, message in enumerate(result):
            if total <= budget:
                break
            if message.get("role") != "tool":
                continue
            content = str(message.get("content") or "")
            if not content:
                continue
            folded = fold_text(content, tool_budget, head_ratio=0.3)
            if len(folded) >= len(content):
                continue
            result[index] = {**message, "content": folded}
            total = estimate_messages_tokens(result)

        # 2) 仍超预算：更激进地折叠
        if total > budget:
            for index, message in enumerate(result):
                if total <= budget:
                    break
                if message.get("role") != "tool":
                    continue
                content = str(message.get("content") or "")
                if not content:
                    continue
                folded = trim_to_tokens(content, 256)
                result[index] = {**message, "content": folded}
                total = estimate_messages_tokens(result)

        # 3) 最后手段：删除最旧的「非系统、非末条」消息对，保持配对
        if total > budget:
            keep_head = 1 if result and result[0].get("role") == "system" else 0
            removable: list[int] = []
            for index in range(keep_head, max(keep_head, len(result) - 2)):
                role = result[index].get("role")
                if role in ("user", "assistant"):
                    removable.append(index)
            for index in reversed(removable):
                if total <= budget:
                    break
                if index < len(result):
                    total -= estimate_messages_tokens([result[index]])
                    result.pop(index)
            # 清理孤立的 tool 消息
            declared = {
                call.get("id")
                for message in result
                if message.get("role") == "assistant"
                for call in (message.get("tool_calls") or [])
                if isinstance(call, dict)
            }
            result = [
                message for message in result
                if message.get("role") != "tool"
                or message.get("tool_call_id") in declared
            ]
        return result

    def _repo_provider_for(self, config_name: str) -> Optional[RepoProvider]:
        return (self._active_repos.get(config_name)
                or self._repos.get(config_name))

    # ════════════════════════════════════════════════════════════
    # 项目代码参考
    # ════════════════════════════════════════════════════════════

    @staticmethod
    def _repo_cache_key(config_name: str, repo_cfg: RepoConfig) -> str:
        """整个 repo 配置参与缓存键：字段变更时重建 provider。"""
        return f"{config_name}|{repo_cfg.model_dump_json()}"

    def _repo_provider(self, config_name: str,
                       repo_cfg: RepoConfig) -> Optional[RepoProvider]:
        """canonical provider：由后台预下载维护（完整克隆）。"""
        if not repo_cfg or not repo_cfg.enabled or not repo_cfg.usable():
            return None
        cache_key = self._repo_cache_key(config_name, repo_cfg)
        cached = self._repos.get(config_name)
        if cached and getattr(cached, "_cache_key", "") == cache_key:
            return cached
        provider = RepoProvider(repo_cfg, self._repo_data_dir(), config_name=config_name)
        provider._cache_key = cache_key  # type: ignore[attr-defined]
        self._repos[config_name] = provider
        return provider

    def _repo_data_dir(self) -> Path:
        return Path(self.s.dm._dir)

    @staticmethod
    def _canonical_ready(provider: RepoProvider) -> bool:
        """canonical 能否直接用于分析。

        - 本地 path → 可以；
        - 预下载模式（preload_enabled）→ 必须是完整克隆（浅克隆会被后台升级）；
        - 非预下载模式 → 浅克隆就是最终形态，可以直接用。
        """
        if provider.cfg.path:
            return True
        root = provider.root
        if root is None or not (root / ".git").exists():
            return False
        if not provider.cfg.preload_enabled:
            return True
        # git 对浅克隆会写 .git/shallow；完整克隆没有这个文件
        return not (root / ".git" / "shallow").exists()

    def _analysis_repo(self, config_name: str, repo_cfg: RepoConfig,
                       canonical: RepoProvider) -> RepoProvider:
        """每配置一份的临时浅克隆 provider（跨分析复用，canonical 就绪后清掉）。"""
        cache_key = self._repo_cache_key(config_name, repo_cfg)
        existing = self._analysis_repos.get(config_name)
        if existing is not None and getattr(existing, "_cache_key", "") == cache_key:
            return existing
        provider = RepoProvider(
            repo_cfg, self._repo_data_dir(), config_name=config_name,
            repo_root=canonical.temporary_root(),
        )
        provider._cache_key = cache_key  # type: ignore[attr-defined]
        self._analysis_repos[config_name] = provider
        logger.info(f"[仓库] 配置「{config_name}」canonical 未就绪，分析使用临时浅克隆")
        return provider

    async def ensure_repo_provider(self, config_name: str,
                                   project: ProjectConfig,
                                   ) -> Optional[RepoProvider]:
        """
        取（必要时重建）**就绪**的 RepoProvider，供追问使用。

        只做浅克隆（`shallow_only=True`）：完整克隆属于后台预下载，追问不该
        在这里等几十分钟。任何失败只记日志并返回 None（追问退化为仅用格式说明与
        日志包），不影响本次回答。
        """
        provider = self._provider_for_analysis(config_name, project.repo)
        if provider is None:
            return None
        try:
            if not await provider.ensure_ready(
                shallow_only=True,
                budget=float(project.repo.shallow_clone_timeout_seconds or 0),
            ):
                logger.warning(f"[追问] 项目代码不可用：{provider.last_error}")
                return None
        except Exception as exc:
            logger.warning(f"[追问] 准备项目代码失败：{exc}", exc_info=True)
            return None
        return provider

    def _provider_for_analysis(self, config_name: str,
                               repo_cfg: RepoConfig) -> Optional[RepoProvider]:
        """分析/追问用哪个仓库（规则见 docs/repo.md 的并发/获取路径一节）。

        - canonical 已是完整克隆 → 直接用它；
        - 否则用「每配置一份」的临时浅克隆，并确保后台在跑完整克隆。
        分析现场**绝不**做完整克隆。
        """
        canonical = self._repo_provider(config_name, repo_cfg)
        if canonical is None:
            return None
        if self._canonical_ready(canonical):
            return canonical
        self._ensure_preload_task(config_name, canonical)
        return self._analysis_repo(config_name, repo_cfg, canonical)

    def _ensure_preload_task(self, config_name: str,
                             canonical: RepoProvider) -> None:
        """canonical 未就绪时，确保后台有一个完整克隆任务在跑。

        - 已有任务在跑 → 不动（单克隆互斥）；
        - 冷却期内 → 不重复起（失败后不要每次分析都重来一轮完整克隆）。
        """
        repo_cfg = canonical.cfg
        if not (repo_cfg.preload_enabled and not repo_cfg.path):
            return
        task = self._repo_preload_tasks.get(config_name)
        if task is not None and not task.done():
            return
        now = time.time()
        if now - float(self._preload_retry_at.get(config_name, 0.0)) < self.PRELOAD_RETRY_COOLDOWN:
            return
        self._preload_retry_at[config_name] = now
        status = self._repo_preload_status.setdefault(config_name, {
            "state": "等待预下载", "attempt": 0, "detail": "",
        })
        status.update(state="等待预下载", detail="")
        logger.info(
            f"[仓库] 配置「{config_name}」canonical 未就绪，后台安排完整克隆"
        )
        self._repo_preload_tasks[config_name] = asyncio.create_task(
            self._preload_repo_task(config_name, repo_cfg)
        )

    def _settle_analysis_repo_now(self, config_name: str) -> None:
        """canonical 已就绪时清掉临时浅克隆。调用方需已持配置工作锁。"""
        provider = self._analysis_repos.get(config_name)
        if provider is None or provider.root is None:
            return
        canonical = self._repos.get(config_name)
        if canonical is None or not self._canonical_ready(canonical):
            return
        try:
            remove_repo_tree(provider.root)
        except OSError as exc:
            logger.warning(f"[仓库] 删除配置「{config_name}」临时仓库失败：{exc}")
            return
        self._analysis_repos.pop(config_name, None)
        logger.info(
            f"[仓库] 配置「{config_name}」canonical 已就绪，临时浅克隆已清理"
        )

    async def _settle_analysis_repo(self, config_name: str) -> None:
        """同一收尾的加锁版本（后台预下载任务结束时调用）。"""
        async with self._config_lock(config_name):
            self._settle_analysis_repo_now(config_name)

    async def _prepare_repo(self, config_name: str,
                            repo_cfg: RepoConfig,
                            file_name: str = "",
                            version: str = "") -> "RepoPrep":
        """
        准备项目代码：确保仓库可用并切到日志对应版本。

        代码检索一律由 AI 通过只读工具自主完成，这里只负责把仓库准备好。
        任何失败都只记录日志，绝不阻断分析。
        """
        prep = RepoPrep()
        provider = self._provider_for_analysis(config_name, repo_cfg)
        if provider is None:
            return prep

        try:
            # 分析现场只浅克隆：完整克隆属于后台预下载，这里绝不等全量
            if not await provider.ensure_ready(
                shallow_only=True,
                budget=float(repo_cfg.shallow_clone_timeout_seconds or 0),
            ):
                logger.warning(f"[分析] 项目代码不可用：{provider.last_error}")
                return prep

            self._active_repos[config_name] = provider

            if repo_cfg.update_on_analyze and not repo_cfg.path:
                updated, detail = await provider.update_latest(
                    budget=int(repo_cfg.update_timeout_seconds or 0)
                )
                if updated:
                    logger.info(f"[分析] {detail}")
                else:
                    logger.warning(f"[分析] 仓库自动更新未成功，继续使用现有代码：{detail}")

            if file_name or version:
                ref = await provider.align_version(file_name, version=version)
                if ref:
                    logger.info(f"[分析] 项目代码已对齐到版本 {ref}")

            prep.provider = provider
            logger.info("[分析] 项目代码已就绪，由 AI 通过工具自主检索")
        except Exception as exc:
            logger.warning(f"[分析] 项目代码准备异常，已跳过：{exc}", exc_info=True)
        return prep

    # ════════════════════════════════════════════════════════════
    # 工具分析：AI 自主调用仓库 / 日志包工具
    # ════════════════════════════════════════════════════════════

    async def _run_tool_analysis(self, config_name: str,
                                 settings: AnalysisSettings,
                                 user_content: Any,
                                 provider: Optional[RepoProvider],
                                 log_tools: Optional["LogArchiveTools"] = None,
                                 project: Optional[ProjectConfig] = None,
                                 vision_state: Optional[dict] = None,
                                 *,
                                 stage_deadline: float | None = None,
                                 ) -> Optional[str]:
        """
        让 AI 通过工具调用自主检索**项目仓库**与**日志压缩包**，最后输出报告。

        统一走 `_run_tool_loop`：轮次、时长、单轮工具数、上下文预算一致。
        """
        repo_cfg = project.repo if project is not None else RepoConfig()
        repo_tools = RepoTools(provider, repo_cfg) if provider is not None else None

        with ExitStack() as resources:
            if log_tools is not None:
                resources.callback(log_tools.release)
            tools, extension_tools, system_prompt = self._agent_setup(
                AgentToolContext(config_name, "analysis", log_tools, resources),
                settings, project, repo_tools,
            )
            return await self._run_tool_loop(
                config_name=config_name,
                settings=settings,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                tools=tools,
                repo_tools=repo_tools,
                log_tools=log_tools,
                project=project,
                phase="analysis",
                vision_state=vision_state,
                extension_tools=extension_tools,
                stage_deadline=stage_deadline,
            )

    def _agent_setup(
        self, context: AgentToolContext, settings: AnalysisSettings,
        project: ProjectConfig | None, repo_tools: RepoTools | None,
    ) -> tuple[list[dict], dict[str, AgentTool], str]:
        repo_cfg = project.repo if project is not None else RepoConfig()
        tools = repo_tool_definitions(repo_cfg) if repo_tools is not None else []
        if context.log_tools is not None:
            tools = tools + LOG_TOOL_DEFINITIONS
        names = [item["function"]["name"] for item in tools]
        reserved = {item["function"]["name"] for item in TOOL_DEFINITIONS + LOG_TOOL_DEFINITIONS}
        extensions: dict[str, AgentTool] = {}

        if self._tool_provider is not None:
            try:
                candidates = tuple(self._tool_provider.tools(context))
            except Exception:
                logger.warning("[%s] 诊断工具提供者不可用", context.phase)
                candidates = ()
            for tool in candidates:
                if (
                    not isinstance(tool, AgentTool)
                    or not isinstance(tool.name, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tool.name)
                    or tool.name in reserved or tool.name.startswith("log_")
                    or tool.name in extensions
                    or not callable(tool.invoke)
                    or not isinstance(tool.description, str)
                    or not isinstance(tool.usage, str)
                    or not isinstance(tool.parameters, dict)
                    or tool.parameters.get("type") != "object"
                ):
                    logger.warning("[%s] 跳过无效或重名的诊断工具", context.phase)
                    continue
                definition = tool.definition()
                try:
                    json.dumps(definition, allow_nan=False)
                except (TypeError, ValueError):
                    logger.warning("[%s] 跳过不可序列化的诊断工具", context.phase)
                    continue
                extensions[tool.name] = tool
                tools.append(definition)

        prompt = self._system_prompt(settings, project) + build_tool_hint(names, extensions.values())
        if self._skill_provider is not None:
            try:
                instructions = self._skill_provider.instructions(context.config_name, context.phase)
                if instructions and instructions.strip():
                    prompt += "\n\n【诊断 Skill】\n" + instructions.strip()
            except Exception:
                logger.warning("[%s] 诊断 Skill 提供者不可用", context.phase)
        return tools, extensions, prompt

    @staticmethod
    async def _dispatch_agent_tool(name: str, arguments: dict,
                                   repo_tools: Optional[RepoTools],
                                   log_tools: Optional["LogArchiveTools"]) -> str:
        """
        分发一次工具调用到仓库工具或日志工具。

        日志工具统一加 `log_` 前缀，避免与仓库工具重名。
        """
        if name.startswith("log_"):
            if log_tools is None:
                return "本次分析未提供日志包工具（日志包可能已被清理）"
            args = arguments or {}
            try:
                if name == "log_list_files":
                    return await log_tools.list_files(args.get("path", ""))
                if name == "log_search":
                    return await log_tools.search(
                        args.get("pattern", ""), args.get("path", ""),
                        args.get("max_results", 60),
                    )
                if name == "log_read_file":
                    return await log_tools.read_file(
                        args.get("path", ""),
                        args.get("start_line"), args.get("end_line"),
                    )
                if name == "log_list_images":
                    return await log_tools.list_images()
            except Exception as exc:
                logger.warning(f"[分析] 日志工具 {name} 异常：{exc}", exc_info=True)
                return f"日志工具 {name} 执行失败：{type(exc).__name__}: {exc}"
            return f"未知日志工具：{name}"

        if repo_tools is None:
            return "本次分析未启用项目代码仓库"
        return await repo_tools.execute(name, arguments)

    # ════════════════════════════════════════════════════════════
    # 临时目录
    # ════════════════════════════════════════════════════════════

    def _jobs_root(self) -> Path:
        base = Path(self.s.dm._dir) / "_jobs"
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _build_work_dir(self, config_name: str, group_id: int,
                        file_name: str, file_id: Optional[str]) -> Path:
        safe_file = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in file_name)[:80]
        safe_id = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in (file_id or "no_file_id"))[:40]
        safe_cfg = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in config_name)[:40]
        path = self._jobs_root() / f"{int(time.time() * 1000)}_{safe_cfg}_{group_id}_{safe_id}_{safe_file}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _cleanup_work_dir(self, work_dir: Path):
        try:
            root = self._jobs_root().resolve()
            target = work_dir.resolve()
            if root in target.parents:
                shutil.rmtree(target, ignore_errors=True)
        except Exception as exc:
            logger.warning(f"[分析] 清理临时目录失败：{exc}")
