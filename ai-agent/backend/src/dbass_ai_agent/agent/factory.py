from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import SystemMessage
from langgraph.config import get_config

from dbass_ai_agent.agent.compression_events import CompressionNotice, publish_compression_notice
from dbass_ai_agent.config import Settings
from dbass_ai_agent.dbaas.tools import build_dbaas_tools
from dbass_ai_agent.identity.models import UserRole
from dbass_ai_agent.operations.action_registry import build_interrupt_on_config

from .prompt import load_compression_prompt, load_system_prompt


logger = logging.getLogger(__name__)


DEEPAGENTS_BUILTIN_TOOL_NAMES = frozenset(
    {
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "delete",
        "glob",
        "grep",
        "execute",
        "task",
        "start_async_task",
        "check_async_task",
        "update_async_task",
        "cancel_async_task",
        "list_async_tasks",
    }
)
DEEPAGENTS_BUILTIN_TOOLS_DISABLED_PROMPT = (
    "DBAAS runtime policy: DeepAgents built-in general-purpose tools are disabled "
    "for this assistant, including filesystem tools (read, write, edit, delete, "
    "search), shell execution, and subagent task tools. Only use the DBAAS tools "
    "explicitly provided in the current tool list. Never claim to launch subagents, "
    "read or modify local files, or run shell commands."
)


class AgentFactoryError(RuntimeError):
    """Raised when the DeepAgent runtime cannot be initialized."""


def _tool_name(tool: Any) -> str | None:
    if isinstance(tool, dict):
        name = tool.get("name")
        return name if isinstance(name, str) else None
    name = getattr(tool, "name", None)
    return name if isinstance(name, str) else None


class DbaasToolAllowlistMiddleware(AgentMiddleware[Any, Any, Any]):
    """Keep only app-registered DBAAS tools visible to the model."""

    def __init__(self, allowed_tool_names: set[str]) -> None:
        self._allowed_tool_names = frozenset(allowed_tool_names)

    def wrap_model_call(
        self,
        request: Any,
        handler: Callable[[Any], Any],
    ) -> Any:
        return handler(self._filter_request_tools(request))

    async def awrap_model_call(
        self,
        request: Any,
        handler: Callable[[Any], Awaitable[Any]],
    ) -> Any:
        return await handler(self._filter_request_tools(request))

    def _filter_request_tools(self, request: Any) -> Any:
        tools = [
            tool
            for tool in request.tools
            if (name := _tool_name(tool)) is not None and name in self._allowed_tool_names
        ]
        return request.override(
            tools=tools,
            system_message=_append_to_system_message(
                getattr(request, "system_message", None),
                DEEPAGENTS_BUILTIN_TOOLS_DISABLED_PROMPT,
            ),
        )


def _append_to_system_message(
    system_message: SystemMessage | None,
    text: str,
) -> SystemMessage:
    content_blocks = list(system_message.content_blocks) if system_message else []
    if content_blocks:
        text = f"\n\n{text}"
    content_blocks.append({"type": "text", "text": text})
    return SystemMessage(content_blocks=content_blocks)


@dataclass(frozen=True, slots=True)
class RuntimeArtifacts:
    agents: dict[UserRole, Any]
    connection: sqlite3.Connection
    http_client: httpx.Client
    http_async_client: httpx.AsyncClient


@dataclass(frozen=True, slots=True)
class RuntimeResources:
    connection: sqlite3.Connection
    checkpointer: Any
    http_client: httpx.Client
    http_async_client: httpx.AsyncClient


@dataclass(frozen=True, slots=True)
class RuntimeModels:
    main: Any
    summary: Any


def _build_logged_summarization_middleware_class() -> type[Any]:
    from deepagents.middleware.summarization import SummarizationMiddleware

    class LoggedSummarizationMiddleware(SummarizationMiddleware):
        """App-specific wrapper that emits an info log when compression occurs."""

        def _get_business_thread_id(self) -> str:
            try:
                config = get_config()
            except RuntimeError:
                return "-"
            configurable = config.get("configurable") or {}
            thread_id = configurable.get("thread_id")
            return str(thread_id) if thread_id is not None else "-"

        def _before_summarize(self, messages_to_summarize: list[Any]) -> None:
            thread_id = self._get_business_thread_id()
            logger.info(
                "会话上下文开始压缩 thread_id=%s summarized_messages=%d keep=%s "
                "trigger=%s",
                thread_id,
                len(messages_to_summarize),
                self._lc_helper.keep,
                self._lc_helper.trigger,
            )
            publish_compression_notice(
                CompressionNotice(
                    phase="started",
                    thread_id=thread_id,
                    summarized_messages=len(messages_to_summarize),
                    keep=str(self._lc_helper.keep),
                    trigger=str(self._lc_helper.trigger),
                )
            )

        def _on_summary(self, messages_to_summarize: list[Any], summary: str) -> None:
            thread_id = self._get_business_thread_id()
            summarized_messages = len(messages_to_summarize)
            summary_chars = len(summary)
            logger.info(
                "会话上下文已压缩 thread_id=%s summarized_messages=%d keep=%s "
                "trigger=%s summary_chars=%d",
                thread_id,
                summarized_messages,
                self._lc_helper.keep,
                self._lc_helper.trigger,
                summary_chars,
            )
            logger.info(
                "会话上下文压缩摘要 thread_id=%s summary=%s",
                thread_id,
                summary,
            )
            publish_compression_notice(
                CompressionNotice(
                    phase="completed",
                    thread_id=thread_id,
                    summarized_messages=summarized_messages,
                    keep=str(self._lc_helper.keep),
                    trigger=str(self._lc_helper.trigger),
                    summary_chars=summary_chars,
                )
            )

        def _create_summary(self, messages_to_summarize: list[Any]) -> str:
            self._before_summarize(messages_to_summarize)
            summary = super()._create_summary(messages_to_summarize)
            self._on_summary(messages_to_summarize, summary)
            return summary

        async def _acreate_summary(self, messages_to_summarize: list[Any]) -> str:
            self._before_summarize(messages_to_summarize)
            summary = await super()._acreate_summary(messages_to_summarize)
            self._on_summary(messages_to_summarize, summary)
            return summary

    return LoggedSummarizationMiddleware


def delete_thread_checkpoint(settings: Settings, thread_id: str) -> None:
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver
    except ImportError as exc:
        raise AgentFactoryError(
            "删除 DeepAgent 线程数据失败，缺少 langgraph-checkpoint-sqlite 依赖。"
        ) from exc

    checkpoint_path = settings.checkpoint_db
    if not checkpoint_path.exists():
        return

    connection = sqlite3.connect(checkpoint_path, check_same_thread=False)
    try:
        SqliteSaver(connection).delete_thread(thread_id)
    finally:
        connection.close()


def build_runtime_artifacts(settings: Settings) -> RuntimeArtifacts:
    _validate_runtime_settings(settings)
    create_deep_agent, sqlite_saver_cls = _load_runtime_dependencies()
    resources = _create_runtime_resources(settings, sqlite_saver_cls=sqlite_saver_cls)
    models = _build_runtime_models(
        settings,
        http_client=resources.http_client,
        http_async_client=resources.http_async_client,
    )
    summarization_factory = build_summarization_middleware_factory(
        settings,
        summary_model=models.summary,
    )
    agents = {
        role: _create_runtime_agent(
            settings,
            role=role,
            create_deep_agent=create_deep_agent,
            model=models.main,
            checkpointer=resources.checkpointer,
            summarization_factory=summarization_factory,
        )
        for role in ("user", "admin")
    }

    return RuntimeArtifacts(
        agents=agents,
        connection=resources.connection,
        http_client=resources.http_client,
        http_async_client=resources.http_async_client,
    )


def _validate_runtime_settings(settings: Settings) -> None:
    if settings.provider_kind != "openai_compatible":
        raise AgentFactoryError(
            f"当前仅支持 openai_compatible provider，收到: {settings.provider_kind}"
        )

    if not settings.model:
        raise AgentFactoryError("缺少模型配置 `model.model`。")
    if not settings.base_url:
        raise AgentFactoryError("缺少模型配置 `model.base_url`。")
    if not settings.api_key:
        raise AgentFactoryError("缺少模型配置 `model.api_key`。")


def _load_runtime_dependencies() -> tuple[Callable[..., Any], type[Any]]:
    try:
        from deepagents import create_deep_agent
        from langgraph.checkpoint.sqlite import SqliteSaver
    except ImportError as exc:
        raise AgentFactoryError(
            "DeepAgent 运行依赖未安装，请安装 deepagents、langchain-openai 和 "
            "langgraph-checkpoint-sqlite。"
        ) from exc

    return create_deep_agent, SqliteSaver


def _create_runtime_resources(
    settings: Settings,
    *,
    sqlite_saver_cls: type[Any],
) -> RuntimeResources:
    checkpoint_path = settings.checkpoint_db
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(checkpoint_path, check_same_thread=False)
    return RuntimeResources(
        connection=connection,
        checkpointer=sqlite_saver_cls(connection),
        http_client=httpx.Client(trust_env=False),
        http_async_client=httpx.AsyncClient(trust_env=False),
    )


def _build_runtime_models(
    settings: Settings,
    *,
    http_client: httpx.Client,
    http_async_client: httpx.AsyncClient,
) -> RuntimeModels:
    return RuntimeModels(
        main=_build_chat_model(
            settings,
            http_client=http_client,
            http_async_client=http_async_client,
            max_completion_tokens=settings.max_output_tokens,
        ),
        summary=_build_chat_model(
            settings,
            http_client=http_client,
            http_async_client=http_async_client,
            max_completion_tokens=max(1, settings.summary_max_tokens),
        ),
    )


def _create_runtime_agent(
    settings: Settings,
    *,
    role: UserRole,
    create_deep_agent: Callable[..., Any],
    model: Any,
    checkpointer: Any,
    summarization_factory: Callable[..., Any],
) -> Any:
    try:
        system_prompt = load_system_prompt(settings.system_prompt_path, role)
    except FileNotFoundError as exc:
        raise AgentFactoryError(str(exc)) from exc
    tools = build_dbaas_tools(settings, role=role)
    with patch_deepagents_summarization_factory(summarization_factory):
        return create_deep_agent(
            model=model,
            tools=tools,
            middleware=[_dbaas_tool_allowlist_middleware(tools)],
            checkpointer=checkpointer,
            system_prompt=system_prompt,
            interrupt_on=_interrupt_on_for_tools(tools),
        )


def _interrupt_on_for_tools(tools: list[Any]) -> dict[str, dict[str, Any]]:
    tool_names = {tool.name for tool in tools if getattr(tool, "name", None)}
    return {
        tool_name: config
        for tool_name, config in build_interrupt_on_config().items()
        if tool_name in tool_names
    }


def _dbaas_tool_allowlist_middleware(tools: list[Any]) -> DbaasToolAllowlistMiddleware:
    return DbaasToolAllowlistMiddleware(
        {tool.name for tool in tools if getattr(tool, "name", None)}
    )


def _build_chat_model(
    settings: Settings,
    *,
    http_client: httpx.Client,
    http_async_client: httpx.AsyncClient,
    max_completion_tokens: int,
) -> Any:
    from langchain_openai import ChatOpenAI

    extra_body = None
    if settings.thinking_enabled is not None:
        extra_body = {
            "thinking": {
                "type": "enabled" if settings.thinking_enabled else "disabled",
            }
        }

    return ChatOpenAI(
        model=settings.model,
        api_key=settings.api_key,
        base_url=settings.base_url,
        temperature=0.2,
        max_completion_tokens=max_completion_tokens,
        extra_body=extra_body,
        http_client=http_client,
        http_async_client=http_async_client,
        http_socket_options=(),
    )


def build_summarization_middleware_factory(
    settings: Settings,
    *,
    summary_model: Any,
) -> Callable[[Any, Any], Any]:
    summary_prompt = load_compression_prompt(settings.compression_prompt_path)
    trigger_tokens = max(1, settings.soft_trigger_tokens)
    keep_recent_messages = max(1, settings.keep_recent_messages)

    def _factory(_model: Any, backend: Any) -> Any:
        if not settings.compression_enabled:
            from langchain.agents.middleware.types import AgentMiddleware

            class DisabledSummarizationMiddleware(AgentMiddleware[Any, Any, Any]):
                """No-op placeholder used when app-level compression is disabled."""

            return DisabledSummarizationMiddleware()

        LoggedSummarizationMiddleware = _build_logged_summarization_middleware_class()

        return LoggedSummarizationMiddleware(
            model=summary_model,
            backend=backend,
            trigger=("tokens", trigger_tokens),
            keep=("messages", keep_recent_messages),
            summary_prompt=summary_prompt,
            trim_tokens_to_summarize=None,
            reuse_agent_prompt=False,
        )

    return _factory


@contextmanager
def patch_deepagents_summarization_factory(
    factory: Callable[[Any, Any], Any],
) -> Iterator[None]:
    import deepagents.graph as deepagents_graph

    original_factory = deepagents_graph.create_summarization_middleware
    deepagents_graph.create_summarization_middleware = factory
    try:
        yield
    finally:
        deepagents_graph.create_summarization_middleware = original_factory
