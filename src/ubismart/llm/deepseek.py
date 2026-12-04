"""DeepSeek V4 客户端。

DeepSeek 提供 OpenAI 兼容协议，因此直接复用 langchain-openai 的 ChatOpenAI，
只替换 base_url 与模型名。
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Iterator
from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_openai import ChatOpenAI

from ubismart.config import Settings
from ubismart.llm.ratelimit import GLOBAL_LIMITER
from ubismart.llm.router import ProviderRouter
from ubismart.platform.secrets_store import SecretStore
from ubismart.protocol.messages import reasoning_of

# 流式分块里累计的“完整思考”暂存键；合并后再提升为 reasoning_content。
_FULL_REASONING_KEY = "__reasoning_full__"
# thinking 模式下，历史上每条 assistant 消息都必须带 reasoning_content；
# 有些短回答本来就没有思考内容，用空格占位即可（DeepSeek 不校验语义）。
_MISSING_REASONING = " "


class DeepSeekChatOpenAI(ChatOpenAI):
    """把 thinking 模式的 reasoning_content 原样带回请求。

    DeepSeek 的 thinking 模型（如 deepseek-flash）要求下一轮请求里保留
    上一轮 assistant 消息的 `reasoning_content`，否则多轮工具调用会 400：
    `The reasoning_content in the thinking mode must be passed back`。
    langchain-openai 的转换会丢弃这个字段，这里在流式/非流式两条路径
    都捕获，并在构造请求载荷时写回 assistant 消息。

    流式路径不能在每个 chunk 上写完整值（LangChain 合并 additional_kwargs
    时保留第一个值），所以逐块保留 delta 供 UI 显示，另用临时键把完整值
    带到最后一个 chunk，再在 invoke/ainvoke 返回前提升。
    """

    @staticmethod
    def _promote_full_reasoning(result: Any) -> Any:
        """把流式期间暂存的完整推理提升为 `reasoning_content`。

        清理临时键，避免它泄漏进后续请求载荷；非 AIMessage 原样返回。
        """
        if isinstance(result, AIMessage):
            extra = dict(getattr(result, "additional_kwargs", {}) or {})
            full = extra.pop(_FULL_REASONING_KEY, "")
            if isinstance(full, str) and full:
                extra["reasoning_content"] = full
                result.additional_kwargs = extra
        return result

    # 覆盖 LangChain Runnable.invoke 的 input 参数名，不能改名。
    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:  # noqa: A002
        """同步调用基类，并把完整 reasoning 内容提升为最终输出。"""
        return self._promote_full_reasoning(
            super().invoke(input, config, **kwargs)
        )

    # 同上：覆盖 Runnable.ainvoke，保持签名一致。
    async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:  # noqa: A002
        """异步调用基类，并把完整 reasoning 内容提升为最终输出。"""
        return self._promote_full_reasoning(
            await super().ainvoke(input, config, **kwargs)
        )

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type,
        base_generation_info: dict[str, Any] | None,
    ) -> Any:
        """在转换为 generation 时捕获逐块 `reasoning_content`。

        兼容 OpenAI 原始 `choices` 与包装后的 `chunk.choices` 两种结构；
        只写 delta 供 UI 实时显示，完整拼接在 `_stream` 里另处理。
        """
        generation = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if generation is None:
            return generation
        choices = (
            chunk.get("choices")
            or chunk.get("chunk", {}).get("choices")
            or []
        )
        if not choices:
            return generation
        delta = choices[0].get("delta") or {}
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        message = getattr(generation, "message", None)
        if reasoning and isinstance(message, AIMessageChunk):
            # 逐块 delta，供 UI 的 reasoning_of 实时展示。
            message.additional_kwargs["reasoning_content"] = str(reasoning)
        return generation

    @staticmethod
    def _reasoning_delta(generation: Any) -> str:
        """从单个流式 chunk 取出本块新增的推理文本；无则返回空串。"""
        message = getattr(generation, "message", None)
        if isinstance(message, AIMessageChunk):
            value = message.additional_kwargs.get("reasoning_content")
            if isinstance(value, str) and value:
                return value
        return ""

    @staticmethod
    def _stamp_full_reasoning(generation: Any, parts: list[str]) -> None:
        """把累计的完整推理写到最后一个 chunk 的临时键上。"""
        message = getattr(generation, "message", None)
        if isinstance(message, AIMessageChunk) and parts:
            message.additional_kwargs[_FULL_REASONING_KEY] = "".join(
                parts
            ).strip()

    def _stream(
        self,
        messages: list[Any],
        stop: list[str] | None = None,
        run_manager: Any = None,
        *,
        stream_usage: bool | None = None,
        **kwargs: Any,
    ) -> Iterator[Any]:
        """同步流式：缓存一个 chunk，待看到下一块后再决定是否附加完整推理。"""
        parts: list[str] = []
        pending = None
        for generation in super()._stream(
            messages,
            stop=stop,
            run_manager=run_manager,
            stream_usage=stream_usage,
            **kwargs,
        ):
            delta = self._reasoning_delta(generation)
            if delta:
                parts.append(delta)
            if pending is not None:
                yield pending
            pending = generation
        if pending is not None:
            self._stamp_full_reasoning(pending, parts)
            yield pending

    async def _astream(
        self,
        messages: list[Any],
        stop: list[str] | None = None,
        run_manager: Any = None,
        *,
        stream_usage: bool | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        """异步流式：逻辑同 `_stream`，最后一块附加完整推理。"""
        parts: list[str] = []
        pending = None
        async for generation in super()._astream(
            messages,
            stop=stop,
            run_manager=run_manager,
            stream_usage=stream_usage,
            **kwargs,
        ):
            delta = self._reasoning_delta(generation)
            if delta:
                parts.append(delta)
            if pending is not None:
                yield pending
            pending = generation
        if pending is not None:
            self._stamp_full_reasoning(pending, parts)
            yield pending

    def _create_chat_result(
        self, response: Any, generation_info: dict[str, Any] | None = None
    ) -> Any:
        """非流式：从原始响应里补回 `reasoning_content` 到 AIMessage。

        兼容 dict 与 pydantic 两种响应对象；解析失败时保留原结果不报错。
        """
        result = super()._create_chat_result(response, generation_info)
        if isinstance(response, dict):
            choices = response.get("choices") or []
        else:
            try:
                choices = response.model_dump(warnings=False).get("choices") or []
            except Exception:  # noqa: BLE001 - 捕获失败不影响主响应
                choices = []
        for generation, choice in zip(
            result.generations, choices, strict=False
        ):
            raw = choice.get("message") or {}
            reasoning = raw.get("reasoning_content") or raw.get("reasoning")
            message = getattr(generation, "message", None)
            if reasoning and isinstance(message, AIMessage):
                message.additional_kwargs = {
                    **dict(message.additional_kwargs or {}),
                    "reasoning_content": str(reasoning),
                }
        return result

    def _thinking_model(self) -> bool:
        """只有 DeepSeek thinking 模型才要求回传 reasoning_content。"""
        name = str(getattr(self, "model_name", "") or "").lower()
        base = str(getattr(self, "openai_api_base", "") or "").lower()
        if "deepseek" not in base and "deepseek" not in name:
            return False
        return any(
            token in name for token in ("flash", "reasoner", "thinking", "r1")
        )

    def _get_request_payload(
        self,
        input_: Any,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """构造请求载荷，把 assistant 的推理回写到 wire messages。

        只有最近一条 assistant 保留真实推理，更早的压成占位符以省输入成本；
        thinking 模式下所有 assistant 都必须带 `reasoning_content` 字段。
        wire 与源消息数量不一致时不做改写，避免错位。
        """
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        try:
            messages = self._convert_input(input_).to_messages()
        except Exception:  # noqa: BLE001 - 转换失败时保持原载荷
            return payload
        wire = payload.get("messages")
        if not isinstance(wire, list) or len(wire) != len(messages):
            return payload
        thinking = self._thinking_model()
        # 只有最近一条 assistant 的推理会被后续生成用到；历史推理每轮
        # 重复回传是纯输入成本。thinking 模式要求字段存在，旧消息压成
        # 占位符即可（DeepSeek 不校验语义）。
        last_assistant = -1
        for index, source in enumerate(messages):
            if isinstance(source, AIMessage):
                last_assistant = index
        for index, (source, target) in enumerate(
            zip(messages, wire, strict=False)
        ):
            if (
                not isinstance(source, AIMessage)
                or not isinstance(target, dict)
                or target.get("role") != "assistant"
            ):
                continue
            reasoning = reasoning_of(source)
            if reasoning:
                target["reasoning_content"] = (
                    reasoning
                    if index == last_assistant
                    else _MISSING_REASONING
                )
            elif thinking:
                # 短回答可能没有思考内容，但 thinking 模式要求字段存在。
                target["reasoning_content"] = _MISSING_REASONING
        return payload


class MissingApiKeyError(RuntimeError):
    """未配置任何 provider 的 API Key。"""


class ProviderConfigError(RuntimeError):
    """AGENT_LLM_PROVIDERS 配置无法解析。"""


def with_json_output(llm: Any, schema: type, **kwargs: Any) -> Any:
    """结构化输出，走 JSON 模式而不是默认的 json_schema。

    **不要改回默认方式。** `with_structured_output(schema)` 走 OpenAI 的
    `json_schema` response_format，而 DeepSeek 端点对这个直接返回 400
    （`This response_format type is unavailable now`，v4-flash / chat / reasoner
    都一样）。而 planner 把异常静默吞掉、降级成「整条请求当作一步」——
    于是一个**完全失效的规划，看起来和正常工作一模一样**，直到有人去翻审计
    才发现每次的计划都是请求原文。

    `method="json_mode"` 走老式的 `json_object`，DeepSeek 支持。代价是 schema
    不随请求下发，**必须写进提示词**（见 prompts.py 里各处的「输出格式」一节）。
    `method="function_calling"` 也不行：v4-flash 的 thinking 模式不支持强制
    `tool_choice`。

    额外的 `kwargs` 原样透传（例如子智能体报告需要 `include_raw=True` 才能拿到
    这次结构化调用的 token 用量）。

    真实 provider 上的可用性由 `tests/integration/test_llm_structured_output.py`
    守着（标 `llm`，需要 API Key）。
    """
    return llm.with_structured_output(schema, method="json_mode", **kwargs)


def _provider_specs(
    settings: Settings,
    secret_store: SecretStore | None = None,
    provider_name: str = "",
) -> list[dict[str, Any]]:
    """解析并归一化 provider 配置，按 priority 升序返回。

    优先读 `AGENT_LLM_PROVIDERS`；未配置时回退到单个 deepseek 默认项。
    `provider_name` 非空时只保留同名 provider。密钥依次取内联、环境变量、
    最后是密钥环（GUI 显式保存的密钥优先于 .env）。任一启用 provider 缺 key
    或 JSON 非法时抛 `MissingApiKeyError` / `ProviderConfigError`，不静默跳过。
    """
    store = secret_store or SecretStore()
    raw = str(settings.llm_providers or "").strip()
    if not raw:
        if provider_name and provider_name != "deepseek":
            return []
        # GUI/密钥环是显式用户动作，优先于 .env 的默认 key；这样桌面端
        # “保存密钥”后不会出现看起来成功、实际仍用旧 key 的情况。
        api_key = store.get("deepseek") or settings.deepseek_api_key
        if not api_key:
            raise MissingApiKeyError(
                "未配置 DEEPSEEK_API_KEY 或 AGENT_LLM_PROVIDERS。"
                "请复制 .env.example 为 .env 并填入至少一个 provider。"
            )
        return [
            {
                "name": "deepseek",
                "base_url": settings.deepseek_base_url,
                "model": settings.deepseek_model,
                "api_key": api_key,
                "priority": 0,
                "input_cost_per_1m": 0.0,
                "output_cost_per_1m": 0.0,
                "max_tokens": 0,
                "max_cost": 0.0,
                "capabilities": [],
                "task_types": [],
            }
        ]
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProviderConfigError(
            f"AGENT_LLM_PROVIDERS 不是合法 JSON：{exc}"
        ) from exc
    items = parsed if isinstance(parsed, list) else [parsed]
    specs: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or item.get("enabled", True) is False:
            continue
        name = str(item.get("name") or f"provider-{index}")
        if provider_name and name != provider_name:
            continue
        api_key = str(item.get("api_key") or "")
        api_key_env = str(item.get("api_key_env") or "")
        if not api_key and api_key_env:
            api_key = os.environ.get(api_key_env, "")
        if not api_key:
            api_key = store.get(name)
        if not api_key:
            raise MissingApiKeyError(
                f"provider {name} 没有 api_key/api_key_env，"
                "也未在 GUI 密钥环中配置"
            )
        specs.append(
            {
                "name": name,
                "base_url": str(
                    item.get("base_url") or settings.deepseek_base_url
                ),
                "model": str(item.get("model") or settings.deepseek_model),
                "api_key": api_key,
                "priority": int(item.get("priority", index) or 0),
                "input_cost_per_1m": float(
                    item.get("input_cost_per_1m", 0.0) or 0.0
                ),
                "output_cost_per_1m": float(
                    item.get("output_cost_per_1m", 0.0) or 0.0
                ),
                "max_tokens": float(item.get("max_tokens", 0) or 0),
                "max_cost": float(item.get("max_cost", 0) or 0),
                "capabilities": [
                    str(value)
                    for value in (item.get("capabilities") or [])
                ],
                "task_types": [
                    str(value)
                    for value in (item.get("task_types") or [])
                ],
            }
        )
    if not specs:
        raise MissingApiKeyError("AGENT_LLM_PROVIDERS 中没有启用的 provider。")
    return sorted(specs, key=lambda spec: spec["priority"])


def _reasoning_kwargs(settings: Settings) -> dict[str, Any]:
    """把可选的推理参数转成 ChatOpenAI 构造参数。

    - `reasoning_effort`：顶层参数，provider 支持时生效；
    - `reasoning_max_tokens`：放进 `extra_body.max_reasoning_tokens`；
    - `llm_extra_body`：JSON 对象，合并进 `extra_body`，用于 provider 特有键。

    全部为空时返回 `{}`，不改变既有请求。非法 JSON 静默忽略，避免一个
    配置笔误让整个 LLM 不可用。
    """
    kwargs: dict[str, Any] = {}
    effort = str(getattr(settings, "reasoning_effort", "") or "").strip()
    if effort:
        kwargs["reasoning_effort"] = effort
    extra: dict[str, Any] = {}
    try:
        max_tokens = int(
            getattr(settings, "reasoning_max_tokens", 0) or 0
        )
    except (TypeError, ValueError):
        max_tokens = 0
    if max_tokens > 0:
        extra["max_reasoning_tokens"] = max_tokens
    raw = str(getattr(settings, "llm_extra_body", "") or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            extra.update(parsed)
    if extra:
        kwargs["extra_body"] = extra
    return kwargs


def build_llm(
    settings: Settings,
    *,
    streaming: bool = True,
    model_override: str = "",
    provider_name: str = "",
    task_type: str = "agent",
    required_capabilities: tuple[str, ...] = (),
    governor: Any | None = None,
    secret_store: SecretStore | None = None,
) -> Any:
    """构建 LLM 客户端：单 provider 直返，多 provider 或需计量时包 Router。

    参数：
        streaming: 是否流式；流式仍带 usage 供审计记账。
        model_override: 覆盖配置里的模型名。
        provider_name: 限定到指定 provider。
        task_type / required_capabilities: 用于过滤不支持该用途的 provider。
        governor: 注入共享并发池；存在时即使单 provider 也走 Router 以挂租约。

    副作用：配置全局限流器的共享状态文件路径。
    异常：缺 key / 配置非法 / 无可用 provider 时抛对应错误，绝不静默降级。
    """
    GLOBAL_LIMITER.configure(settings.resolved_rate_limit_state_path)
    specs = _provider_specs(settings, secret_store, provider_name)
    if provider_name and not specs:
        raise ProviderConfigError(
            f"没有名为 {provider_name!r} 的 provider。"
        )
    # 空 task_types / capabilities 视为“不限制”；只有显式声明时才做过滤。
    required = set(required_capabilities)
    specs = [
        spec
        for spec in specs
        if (
            not task_type
            or not spec.get("task_types")
            or task_type in spec["task_types"]
        )
        and (
            not required
            or not spec.get("capabilities")
            or required <= set(spec["capabilities"])
        )
    ]
    if not specs:
        raise ProviderConfigError(
            f"没有满足 task_type={task_type!r} / capabilities={sorted(required)} "
            "的 provider。"
        )
    models: list[ChatOpenAI] = []
    names: list[str] = []
    keys: list[str] = []
    costs: list[tuple[float, float]] = []
    quotas: list[dict[str, float]] = []
    capabilities: list[set[str]] = []
    task_types: list[set[str]] = []
    needs_router = False
    for spec in specs:
        model = model_override or spec["model"]
        models.append(
            DeepSeekChatOpenAI(
                model=model,
                api_key=spec["api_key"],
                base_url=spec["base_url"],
                temperature=settings.llm_temperature,
                timeout=settings.llm_timeout,
                max_retries=2,
                streaming=streaming,
                # 流式响应也带回 usage，运行结束才能在审计里记 token 用量
                stream_usage=True,
                # provider 支持时才发送；全空时 kwargs 为空，行为不变。
                **_reasoning_kwargs(settings),
            )
        )
        names.append(str(spec["name"]))
        keys.append(f"{spec['name']}:{spec['base_url']}:{model}")
        costs.append(
            (
                float(spec.get("input_cost_per_1m", 0.0) or 0.0),
                float(spec.get("output_cost_per_1m", 0.0) or 0.0),
            )
        )
        quotas.append(
            {
                "max_tokens": float(spec.get("max_tokens", 0) or 0),
                "max_cost": float(spec.get("max_cost", 0) or 0),
            }
        )
        capabilities.append(set(spec.get("capabilities") or []))
        task_types.append(set(spec.get("task_types") or []))
        if any(costs[-1]) or any(quotas[-1].values()):
            needs_router = True
    # 有 governor 时即使只有一个 provider 也走 Router：并发租约挂在那里。
    if len(models) == 1 and not needs_router and governor is None:
        return models[0]
    return ProviderRouter(
        models,
        names,
        keys,
        fallback_on_error=settings.llm_fallback_on_error,
        max_wait_s=settings.llm_provider_max_wait_s,
        costs=costs,
        quotas=quotas,
        strategy=settings.llm_routing_strategy,
        task_type=task_type,
        required_capabilities=required_capabilities,
        capabilities=capabilities,
        task_types=task_types,
        governor=governor,
        acquire_timeout_s=settings.concurrency_llm_timeout_s,
        aimd_min=settings.llm_aimd_min,
        aimd_max=settings.llm_aimd_max,
    )
