import logging
import time
import json
import re
import os
from core.http import HttpPolicy, build_session, describe_error
from core.http import request as http_request
from core.ratelimit import RateLimiter, RetryPolicy, interruptible_sleep, parse_retry_after
from core.trans import RequestContext, TextRequest, registry as provider_registry
from . import config as constants

logger = logging.getLogger("SaberTranslator")

# --- 自定义异常 ---
class TranslationParseException(Exception):
    """批量翻译响应解析失败异常，触发重试"""
    pass

# --- 限流与重试（线程安全）---
_limiter = RateLimiter(0)            # 速率由每次调用按设置动态调整
_limiter_lock = __import__("threading").Lock()
_http_policy = HttpPolicy(timeout=(10.0, 60.0), max_attempts=2)
_http_session = build_session(policy=_http_policy)
_retry_policy = RetryPolicy(max_attempts=3, base_delay=1.0, max_delay=20.0)
# ------------------------------------

def _enforce_rpm_limit(rpm_limit: int, service_name: str, last_reset_time_ref: list, request_count_ref: list):
    """
    执行rpm（每分钟请求数）限制检查和等待。
    使用列表作为引用类型来修改外部的 last_reset_time 和 request_count。
    """
    if rpm_limit <= 0:
        return # 无限制

    current_time = time.time()

    # 检查是否需要重置窗口
    if current_time - last_reset_time_ref[0] >= 60:
        logger.info(f"rpm: {service_name} - 1分钟窗口已过，重置计数器和时间。")
        last_reset_time_ref[0] = current_time
        request_count_ref[0] = 0

    # 检查是否达到rpm限制
    if request_count_ref[0] >= rpm_limit:
        time_to_wait = 60 - (current_time - last_reset_time_ref[0])
        if time_to_wait > 0:
            logger.info(f"rpm: {service_name} - 已达到每分钟 {rpm_limit} 次请求上限。将等待 {time_to_wait:.2f} 秒...")
            time.sleep(time_to_wait)
            # 等待结束后，这是一个新的窗口
            last_reset_time_ref[0] = time.time() # 更新为当前时间
            request_count_ref[0] = 0
        else:
            # 理论上不应该到这里，因为上面的窗口重置逻辑会处理
            logger.info(f"rpm: {service_name} - 窗口已过但计数未重置，立即重置。")
            last_reset_time_ref[0] = current_time
            request_count_ref[0] = 0
    
    # 如果是窗口内的第一次请求，设置窗口开始时间
    if request_count_ref[0] == 0 and last_reset_time_ref[0] == 0: 
        last_reset_time_ref[0] = current_time
        logger.info(f"rpm: {service_name} - 启动新的1分钟请求窗口。")

    request_count_ref[0] += 1
    logger.debug(f"rpm: {service_name} - 当前窗口请求计数: {request_count_ref[0]}/{rpm_limit if rpm_limit > 0 else '无限制'}")

def _safely_extract_from_json(json_str, field_name):
    """
    安全地从JSON字符串中提取特定字段，处理各种异常情况。
    """
    # 尝试直接解析
    try:
        data = json.loads(json_str)
        if field_name in data:
            return data[field_name]
    except (json.JSONDecodeError, TypeError, KeyError):
        pass

    # 解析失败，尝试使用正则表达式提取
    try:
        # 匹配 "field_name": "内容" 或 "field_name":"内容" 的模式
        pattern = r'"' + re.escape(field_name) + r'"\s*:\s*"(.+?)"'
        # 多行模式，使用DOTALL
        match = re.search(pattern, json_str, re.DOTALL)
        if match:
            # 反转义提取的文本
            extracted = match.group(1)
            # 处理转义字符
            extracted = extracted.replace('\\"', '"').replace('\\n', '\n').replace('\\\\', '\\')
            return extracted
    except Exception:
        pass

    # 如果依然失败，尝试清理明显的JSON结构，仅保留文本内容
    try:
        # 删除常见JSON结构字符
        cleaned = re.sub(r'[{}"\[\]]', '', json_str)
        # 删除字段名和冒号
        cleaned = re.sub(fr'{field_name}\s*:', '', cleaned)
        # 删除多余空白
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
        return cleaned
    except Exception:
        # 所有方法都失败，返回原始文本
        return json_str

def _assemble_batch_prompt(text_list, prompt_template=None):
    """
    将多个文本拼装成一个 Prompt，使用 [[n]] 标记（避免与 Qwen/DeepSeek 等模型的 <|...|> 特殊 token 冲突）。
    """
    prompt = "请将以下日文文本翻译成中文，保持原有语调和情感。\n"
    prompt += "回复格式必须严格遵守：每行以 [[n]] 开头，后跟翻译结果，n代表文本编号，不要增删或合并编号。\n"
    prompt += "例如：\n[[0]]你好\n[[1]]世界\n\n待翻译文本：\n"
    
    for i, text in enumerate(text_list):
        prompt += f"[[{i}]]{text}\n"
        
    return prompt

# 新标准标记 [[n]]（避免与 Qwen/DeepSeek 等模型内置 <|...|> 特殊 token 冲突），
# 同时兼容所有历史格式与模型常见笔误变体：
# [[12]] / 【【12】】 / <|12|> / <|12>| / <|12> / </12> / <12|> / <｜12｜> / <｜12>
_BATCH_TAG_RE = re.compile(
    r"(?:"
    r"\[\[\s*(\d+)\s*\]\]"
    r"|【【\s*(\d+)\s*】】"
    r"|<\s*[|｜/]\s*(\d+)\s*(?:[|｜]\s*>|>\s*[|｜]|>)"
    r"|<\s*(\d+)\s*[|｜]\s*>"
    r")"
)
_LEADING_TAG_RE = re.compile(r"^(?:" + _BATCH_TAG_RE.pattern + r"\s*)+")
# 防串行漏切兜底：正文中若出现新行且以可疑编号标记开头（即使缺了右括号），直接截断
_LEAKED_LINE_TAG_RE = re.compile(r"\n\s*(?:\[\[\s*\d+|【【\s*\d+|<\s*[|｜/]?\s*\d+\s*[|｜>])")


def _tag_index(match: re.Match) -> int:
    for g in match.groups():
        if g is not None:
            return int(g)
    raise ValueError("batch tag match missing index")


def _clean_translated_item(text: str) -> str:
    """清理单条译文中可能残留的 [[n]] / <|n|> / <|n> 标记，并防止串行漏切导致多气泡灌入同一气泡。"""
    if not text:
        return ""
    cleaned = str(text).strip()
    # 若开头残留任何批次标记，直接剥离
    cleaned = _LEADING_TAG_RE.sub("", cleaned).strip()
    # 若正文中意外出现后续标记（如整批未切开），截断到下一个标记前，绝不把别的气泡灌进当前气泡
    next_tag = _BATCH_TAG_RE.search(cleaned)
    if next_tag:
        cleaned = cleaned[:next_tag.start()].strip()
    leaked_line = _LEAKED_LINE_TAG_RE.search(cleaned)
    if leaked_line:
        cleaned = cleaned[:leaked_line.start()].strip()
    return cleaned


def _parse_batch_response(response_text, expected_count):
    """
    解析 LLM 返回的 [[n]] / <|n|> 格式文本（全面兼容 <|n>| / <|n> / </n> / <｜n｜> 等变体）。
    """
    results = {}
    text = str(response_text or "")

    # 1. 按容错正则切分所有编号标记
    matches = list(_BATCH_TAG_RE.finditer(text))
    for i, match in enumerate(matches):
        try:
            idx = _tag_index(match)
        except ValueError:
            continue
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        content = _clean_translated_item(text[start:end])
        if 0 <= idx < expected_count and content:
            results[idx] = content

    # 2. 如果标记解析数量不足，尝试按行兜底（仅当非空行数精确匹配时使用）
    if len(results) < expected_count:
        logger.warning(f"批量翻译解析数量不足 ({len(results)}/{expected_count})，尝试备用解析...")
        lines = [l.strip() for l in text.split('\n') if l.strip()]
        if len(lines) == expected_count:
            for i, line in enumerate(lines):
                if i not in results:
                    clean_line = _clean_translated_item(line)
                    if clean_line:
                        results[i] = clean_line

    # 3. 填充缺失的索引
    final_list = []
    for i in range(expected_count):
        final_list.append(results.get(i, "【翻译失败】"))

    return final_list

def _is_failed_result(text) -> bool:
    """判断一条翻译结果算不算失败（空 / 占位符 / 报错前缀）。"""
    value = str(text or "").strip()
    if not value:
        return True
    return ("翻译失败" in value) or value.startswith("【翻译失败") or value.startswith("翻译失败:")


def translate_batch_text(text_list, target_language, model_provider, 
                          api_key=None, model_name=None, prompt_content=None, 
                          use_json_format=False, custom_base_url=None,
                          rpm_limit_translation: int = constants.DEFAULT_rpm_TRANSLATION,
                          max_retries: int = constants.DEFAULT_TRANSLATION_MAX_RETRIES,
                          glossary: str = "",
                          item_retries: int = 2,
                          batch_retry: bool = False,
                          timeout: float = None,
                          cancel_check=None):
    """
    批量翻译文本列表。
    """
    if not text_list:
        return []
    if cancel_check and cancel_check():
        return [""] * len(text_list)
        
    # 过滤空文本，记录原始索引
    valid_indices = []
    valid_texts = []
    for i, text in enumerate(text_list):
        if text and text.strip():
            valid_indices.append(i)
            valid_texts.append(text)
            
    if not valid_texts:
        return [""] * len(text_list)

    # 组装 Prompt
    batch_prompt = _assemble_batch_prompt(valid_texts)
    
    # 复用 translate_single_text 的核心调用逻辑，但只调用一次
    # 这里我们简化处理，直接构造单次请求，因为 translate_single_text 主要是为单个设计的
    # 为了复用 retry 和 rpm 逻辑，我们可以稍微重构一下，或者直接在这里写
    
    logger.info(f"开始批量翻译 {len(valid_texts)} 条文本 (服务商: {model_provider})...")
    
    # 临时复用单条翻译函数来发送整个大 Prompt
    # 注意：这里我们实际上是发送了一个"单条"请求，内容是聚合后的
    # 但我们需要确保 translate_single_text 不会对其进行额外的 JSON 解析干扰（除非我们明确想要 JSON）
    # 这里的 batch_prompt 已经是构造好的用户消息
    
    # 构造基础 system prompt（单条重试用，不带 <|n|> 批量格式要求，防止模型乱加标记）
    base_system_prompt = prompt_content or constants.DEFAULT_PROMPT
    
    # 动态注入术语表（结构化 日文→中文 + 轻量性别/称呼/口吻备忘，兼容旧纯文本）
    if glossary and str(glossary).strip():
        from .glossary import format_glossary_for_prompt
        glossary_block = format_glossary_for_prompt(glossary)
        if glossary_block:
            base_system_prompt += f"\n\n{glossary_block}"
    
    system_prompt = base_system_prompt + "\n重要：请严格按照 [[n]] 格式直接输出译文，不要包含思考过程或其他解释性文字。"
    single_system_prompt = base_system_prompt + "\n重要：只输出最终中文译文，不要输出编号标记、思考过程或解释。"

    if os.environ.get("MANGA_PROMPT_DEBUG", "0") == "1":
        logger.info("=== SYSTEM PROMPT BEGIN ===\n" + system_prompt + "\n=== SYSTEM PROMPT END ===")
        logger.info("=== USER PROMPT BEGIN ===\n" + batch_prompt + "\n=== USER PROMPT END ===")
    
    # 临时调用 translate_single_text，但我们需要它返回 raw content 而不是 JSON extracted
    # 实际上 translate_single_text 内部如果不传 use_json_format=True 就返回 raw
    # 但我们传过去的 batch_prompt 是整个 list，而 translate_single_text 只是把它当做 user content
    # 这正是我们想要的。
    
    effective_timeout = timeout if timeout is not None else (120.0 if len(valid_texts) > 30 else 60.0)

    raw_response = translate_single_text(
        batch_prompt, 
        target_language, 
        model_provider, 
        api_key, 
        model_name, 
        prompt_content=system_prompt, # 使用增强的 system prompt
        use_json_format=False, # 强制关闭 JSON 解析，我们自己解析 <|n|>
        custom_base_url=custom_base_url,
        rpm_limit_translation=rpm_limit_translation,
        max_retries=max_retries,
        timeout=effective_timeout,
        cancel_check=cancel_check,
    )
    if cancel_check and cancel_check():
        return [""] * len(text_list)
    
    # 解析结果
    # 注意：raw_response 是 LLM 返回的整个大字符串
    parsed_results_list = _parse_batch_response(raw_response, len(valid_texts))
    
    # 还原到原始列表长度
    final_output = [""] * len(text_list)
    for i, valid_idx in enumerate(valid_indices):
        final_output[valid_idx] = parsed_results_list[i]

    # ---- 失败项自动重试 ----
    # 批量请求有一个通病：一条崩了/漏了，整批的对应位置都会变成"【翻译失败】"。
    # 这里把失败项挑出来逐条重试（单条走 translate_single_text，自带超时/重试/退避），
    # 仍然失败才会把原文留给渲染阶段（不会把占位符画进成品图）。
    rounds = max(0, int(item_retries or 0))
    for attempt in range(1, rounds + 1):
        if cancel_check and cancel_check():
            break
        failed_positions = [pos for pos, valid_idx in enumerate(valid_indices)
                            if _is_failed_result(final_output[valid_idx])]
        if not failed_positions:
            break
        logger.warning("批量翻译有 %d/%d 条失败，开始第 %d/%d 轮逐条重试",
                       len(failed_positions), len(valid_texts), attempt, rounds)
        if attempt > 1:
            if interruptible_sleep(min(2.0 * attempt, 6.0), cancel_check):
                break
        recovered = 0
        if batch_retry and len(failed_positions) > 1:
            retry_texts = [valid_texts[pos] for pos in failed_positions]
            retry_prompt = _assemble_batch_prompt(retry_texts)
            retry_raw = translate_single_text(
                retry_prompt,
                target_language,
                model_provider,
                api_key,
                model_name,
                prompt_content=system_prompt,
                use_json_format=False,
                custom_base_url=custom_base_url,
                rpm_limit_translation=rpm_limit_translation,
                max_retries=max(1, int(max_retries)),
                timeout=effective_timeout,
                cancel_check=cancel_check,
            )
            if cancel_check and cancel_check():
                break
            retry_parsed = _parse_batch_response(retry_raw, len(retry_texts))
            for pos, cand in zip(failed_positions, retry_parsed):
                if not _is_failed_result(cand):
                    final_output[valid_indices[pos]] = str(cand).strip()
                    recovered += 1
        else:
            for pos in failed_positions:
                if cancel_check and cancel_check():
                    break
                single = translate_single_text(
                    valid_texts[pos],
                    target_language,
                    model_provider,
                    api_key,
                    model_name,
                    prompt_content=single_system_prompt,
                    use_json_format=False,
                    custom_base_url=custom_base_url,
                    rpm_limit_translation=rpm_limit_translation,
                    max_retries=max(1, int(max_retries)),
                    cancel_check=cancel_check,
                )
                if cancel_check and cancel_check():
                    break
                if _is_failed_result(single):
                    continue
                if len(_BATCH_TAG_RE.findall(str(single))) >= 2:
                    logger.warning("单条重试返回了多条编号标签（疑似串台），放弃本次结果")
                    continue
                cleaned_single = _clean_translated_item(single)
                if not _is_failed_result(cleaned_single):
                    final_output[valid_indices[pos]] = cleaned_single
                    recovered += 1
        logger.info("第 %d 轮逐条重试完成：恢复 %d 条", attempt, recovered)
        if cancel_check and cancel_check():
            break
        if recovered == 0:
            break        # 一条都没救回来，再试也是浪费
        if recovered == len(failed_positions):
            break        # 全部恢复，收工

    remaining = sum(1 for value in final_output if _is_failed_result(value))
    if remaining:
        logger.warning("批量翻译仍有 %d/%d 条失败（渲染时会保留原文）", remaining, len(valid_texts))

    return final_output


class _IncrementalBatchParser:
    """增量解析流式输出的 <|n|> 文本（兼容 <|n>| / <｜n｜> 等变体）：一旦看到下一个标记，立即产出完整条目。"""

    _TAG_RE = _BATCH_TAG_RE

    def __init__(self, expected_count: int):
        self.expected_count = expected_count
        self.buffer = ""
        self.results = {}
        self.emitted = set()

    def feed(self, delta: str):
        if not delta:
            return []
        self.buffer += delta
        matches = list(self._TAG_RE.finditer(self.buffer))
        if len(matches) < 2:
            return []
        ready = []
        for i in range(len(matches) - 1):
            idx = _tag_index(matches[i])
            if idx in self.emitted or not (0 <= idx < self.expected_count):
                continue
            text = _clean_translated_item(self.buffer[matches[i].end():matches[i + 1].start()])
            if text:
                self.results[idx] = text
                self.emitted.add(idx)
                ready.append((idx, text))
        return ready

    def finish(self):
        """流结束后产出最后一个条目，并在标记不足时用兜底解析补齐。"""
        ready = []
        matches = list(self._TAG_RE.finditer(self.buffer))
        if matches:
            last = matches[-1]
            idx = _tag_index(last)
            if idx not in self.emitted and 0 <= idx < self.expected_count:
                text = _clean_translated_item(self.buffer[last.end():])
                if text:
                    self.results[idx] = text
                    self.emitted.add(idx)
                    ready.append((idx, text))
        if len(self.results) < self.expected_count and self.buffer.strip():
            fallback = _parse_batch_response(self.buffer, self.expected_count)
            for idx, text in enumerate(fallback):
                if idx not in self.emitted and not _is_failed_result(text):
                    self.results[idx] = text
                    self.emitted.add(idx)
                    ready.append((idx, text))
        return ready


def translate_batch_stream(text_list, target_language, model_provider,
                           api_key=None, model_name=None, prompt_content=None,
                           custom_base_url=None,
                           rpm_limit_translation: int = constants.DEFAULT_rpm_TRANSLATION,
                           max_retries: int = constants.DEFAULT_TRANSLATION_MAX_RETRIES,
                           glossary: str = "",
                           item_retries: int = 2,
                           on_item=None,
                           on_thinking=None,
                           cancel_check=None,
                           timeout: float = 90.0):
    """流式批量翻译：单次 API 请求内按 <|n|> 边收边回调 on_item(orig_idx, text)，
    让上层在收到一页全部气泡后立刻渲染保存，无需等待整批全部吐完。
    """
    if not text_list:
        return []

    valid_indices = []
    valid_texts = []
    for i, text in enumerate(text_list):
        if text and text.strip():
            valid_indices.append(i)
            valid_texts.append(text)

    if not valid_texts:
        return [""] * len(text_list)

    spec = provider_registry.get(model_provider)
    adapter = provider_registry.create(model_provider)
    if adapter is None or not hasattr(adapter, "translate_text_stream"):
        # 非流式服务商（如彩云/Ollama/测试桩）无缝退回到普通批量翻译
        results = translate_batch_text(
            text_list, target_language, model_provider,
            api_key=api_key, model_name=model_name, prompt_content=prompt_content,
            custom_base_url=custom_base_url,
            rpm_limit_translation=rpm_limit_translation,
            max_retries=max_retries, glossary=glossary,
            item_retries=item_retries, batch_retry=True, timeout=timeout,
            cancel_check=cancel_check,
        )
        if on_item is not None and not (cancel_check and cancel_check()):
            for idx in valid_indices:
                on_item(idx, results[idx])
        return results

    batch_prompt = _assemble_batch_prompt(valid_texts)
    system_prompt = prompt_content or constants.DEFAULT_PROMPT
    if glossary and str(glossary).strip():
        from .glossary import format_glossary_for_prompt
        glossary_block = format_glossary_for_prompt(glossary)
        if glossary_block:
            system_prompt += f"\n\n{glossary_block}"
    system_prompt += "\n重要：请严格按照 [[n]] 格式直接输出译文，不要包含思考过程或其他解释性文字。"

    if rpm_limit_translation and rpm_limit_translation > 0:
        with _limiter_lock:
            _limiter.reconfigure(rpm_limit_translation)

    request = TextRequest(
        text=batch_prompt,
        system_prompt=system_prompt,
        model=model_name or spec.default_model,
        target_language=target_language,
        timeout=float(timeout or 90.0),
    )
    ctx = RequestContext(
        api_key=(api_key or "").strip(),
        base_url=custom_base_url or spec.default_base_url,
        policy=_http_policy,
        session=_http_session,
    )

    final_output = [""] * len(text_list)
    for idx in valid_indices:
        final_output[idx] = "【翻译失败】"
    notified_orig = set()

    def _deliver(valid_pos: int, text: str):
        orig_idx = valid_indices[valid_pos]
        final_output[orig_idx] = text
        if on_item is not None and orig_idx not in notified_orig and not _is_failed_result(text):
            notified_orig.add(orig_idx)
            on_item(orig_idx, text)

    attempts = max(1, int(max_retries or 1))
    logger.info("开始流式批量翻译 %d 条文本 (服务商: %s, RPM: %s)...",
                len(valid_texts), model_provider,
                rpm_limit_translation if rpm_limit_translation > 0 else "无")

    for attempt in range(1, attempts + 1):
        if cancel_check and cancel_check():
            return final_output
        parser = _IncrementalBatchParser(len(valid_texts))

        def _on_delta(piece: str, _parser=parser):
            for vpos, text in _parser.feed(piece):
                _deliver(vpos, text)

        try:
            if rpm_limit_translation and rpm_limit_translation > 0:
                if not _limiter.acquire(cancel_check=cancel_check):
                    return final_output
            adapter.translate_text_stream(
                request, ctx,
                on_delta=_on_delta,
                on_thinking=on_thinking,
                cancel_check=cancel_check,
            )
            if cancel_check and cancel_check():
                return final_output
            for vpos, text in parser.finish():
                _deliver(vpos, text)
            break
        except Exception as e:      # noqa: BLE001
            if cancel_check and cancel_check():
                return final_output
            # 即使流中途断开，也先收割已流出的完整条目
            for vpos, text in parser.finish():
                _deliver(vpos, text)
            logger.error("流式批量翻译失败 (尝试 %d/%d): %s", attempt, attempts, describe_error(e))
            if attempt >= attempts or (cancel_check and cancel_check()):
                break
            retry_after = parse_retry_after(
                getattr(getattr(e, "response", None), "headers", {}).get("Retry-After")
                if getattr(e, "response", None) is not None else None
            )
            delay = _retry_policy.delay_for(attempt, retry_after)
            logger.info("等待 %.1fs 后重试流式批量翻译", delay)
            if interruptible_sleep(delay, cancel_check):
                return final_output

    # 如有漏翻条目，合并补发一次小批量（节省 RPM）
    rounds = max(0, int(item_retries or 0))
    for attempt in range(1, rounds + 1):
        if cancel_check and cancel_check():
            break
        failed_positions = [pos for pos, orig_idx in enumerate(valid_indices)
                            if _is_failed_result(final_output[orig_idx])]
        if not failed_positions:
            break
        logger.warning("流式批量翻译有 %d/%d 条缺失，开始第 %d/%d 轮合并补发",
                       len(failed_positions), len(valid_texts), attempt, rounds)
        retry_texts = [valid_texts[pos] for pos in failed_positions]
        retry_prompt = _assemble_batch_prompt(retry_texts)
        retry_raw = translate_single_text(
            retry_prompt,
            target_language,
            model_provider,
            api_key,
            model_name,
            prompt_content=system_prompt,
            use_json_format=False,
            custom_base_url=custom_base_url,
            rpm_limit_translation=rpm_limit_translation,
            max_retries=max(1, int(max_retries)),
            timeout=float(timeout or 90.0),
            cancel_check=cancel_check,
        )
        if cancel_check and cancel_check():
            break
        retry_parsed = _parse_batch_response(retry_raw, len(retry_texts))
        recovered = 0
        for pos, cand in zip(failed_positions, retry_parsed):
            if not _is_failed_result(cand):
                _deliver(pos, str(cand).strip())
                recovered += 1
        if recovered == 0 or recovered == len(failed_positions):
            break

    return final_output

def translate_single_text(text, target_language, model_provider, 
                          api_key=None, model_name=None, prompt_content=None, 
                          use_json_format=False, custom_base_url=None,
                          rpm_limit_translation: int = constants.DEFAULT_rpm_TRANSLATION,
                          max_retries: int = constants.DEFAULT_TRANSLATION_MAX_RETRIES,
                          timeout: float = None,
                          proxy: str = None,
                          cancel_check=None):
    """
    使用指定的大模型翻译单段文本。

    服务商差异全部由 `core/trans` 的 adapter 承担（新增一家 = 一个 adapter 文件 + 一行注册），
    这里只负责：参数校验 → 限流 → 重试/退避 → JSON 字段提取。
    """
    if not text or not text.strip():
        return ""
    if cancel_check and cancel_check():
        return "【翻译失败】已取消"

    if prompt_content is None:
        # 根据是否使用 JSON 格式选择默认提示词
        if use_json_format:
            prompt_content = constants.DEFAULT_TRANSLATE_JSON_PROMPT
        else:
            prompt_content = constants.DEFAULT_PROMPT
    elif use_json_format and '"translated_text"' not in prompt_content:
        # 如果用户传入了自定义提示词但不是JSON格式，给出警告
        logger.warning("期望JSON格式输出，但提供的翻译提示词可能不是JSON格式。")

    logger.info(f"开始翻译文本: '{text[:30]}...' (服务商: {model_provider}, RPM: {rpm_limit_translation if rpm_limit_translation > 0 else '无'}, 重试: {max_retries})")
    
    # Pre-check API Key for common issues
    if api_key:
        api_key = api_key.strip()
        if not api_key.isascii():
            logger.error("API Key contains non-ASCII characters. Please check your input.")
            return "翻译失败: API Key contains non-ASCII characters"

    # 服务商 → adapter（未注册或未实现的在第一次请求前就明确报错，不再等到网络超时）
    spec = provider_registry.get(model_provider)
    adapter = provider_registry.create(model_provider)
    if adapter is None:
        message = (f"不支持的翻译提供商: {model_provider}" if spec is None
                   else f"{spec.label} 尚未实现")
        logger.error(message)
        return f"翻译失败: {message}"

    retry_count = 0
    translated_text = "【翻译失败】请检查日志"

    # 限流：每次请求前都要过（旧实现只在循环外过一次，重试绕开了限流）
    if rpm_limit_translation and rpm_limit_translation > 0:
        with _limiter_lock:
            _limiter.reconfigure(rpm_limit_translation)

    request = TextRequest(text=text, system_prompt=prompt_content,
                          model=model_name or spec.default_model,
                          target_language=target_language,
                          timeout=float(timeout) if timeout is not None else 60.0)
    extra = {}
    if proxy:
        extra["proxy"] = proxy
    if cancel_check is not None:
        extra["cancel_check"] = cancel_check
    ctx = RequestContext(api_key=api_key or "",
                         base_url=custom_base_url or spec.default_base_url,
                         policy=_http_policy, session=_http_session,
                         extra=extra)

    while retry_count < max_retries:
        if cancel_check and cancel_check():
            return "【翻译失败】已取消"
        try:
            if rpm_limit_translation and rpm_limit_translation > 0:
                if not _limiter.acquire(cancel_check=cancel_check):
                    return "【翻译失败】已取消"

            translated_text = adapter.translate_text(request, ctx)
            if cancel_check and cancel_check():
                return "【翻译失败】已取消"

            # 解析JSON格式（如果需要）
            if use_json_format:
                translated_text = _safely_extract_from_json(translated_text, "translated_text")

            return translated_text

        except Exception as e:
            if cancel_check and cancel_check():
                return "【翻译失败】已取消"
            retry_count += 1
            # If checking connection (max_retries=0), raise immediately or return error
            if max_retries <= 0:
                # Special case for test_connection
                return f"翻译失败: {str(e)}"
                
            logger.error(f"翻译失败 (尝试 {retry_count}/{max_retries}): {describe_error(e)}")
            if retry_count >= max_retries:
                logger.error("达到最大重试次数，翻译失败。")
                return f"翻译失败: {str(e)}"
            retry_after = parse_retry_after(getattr(getattr(e, "response", None), "headers", {}).get("Retry-After")
                                            if getattr(e, "response", None) is not None else None)
            delay = _retry_policy.delay_for(retry_count, retry_after)
            logger.info("等待 %.1fs 后重试", delay)
            if interruptible_sleep(delay, cancel_check):
                return "【翻译失败】已取消"

    return translated_text

def list_models(base_url, api_key=None, timeout=10, proxy=None):
    """获取 OpenAI 兼容服务的模型列表（GET {base_url}/models）。

    返回 (models, error)：成功时 error 为空字符串；失败时 models 为空列表。
    只在设置界面的“获取模型列表”按钮里用，方便自定义服务选择模型。
    """
    if not base_url:
        return [], "未填写 Base URL"
    base = str(base_url).strip().rstrip('/')
    if not base.lower().startswith('http'):
        return [], "Base URL 需要以 http:// 或 https:// 开头"

    # B站 Index-Translate 免费公网接口不暴露 /v1/models，直接返回官方支持的模型清单
    if "index-translate.bilibili.com" in base.lower():
        from core.trans.adapters.index_translate import INDEX_TRANSLATE_MODELS
        return list(INDEX_TRANSLATE_MODELS), ""

    candidates = [base]
    if not base.lower().endswith('/v1') and '/v1' not in base.lower():
        candidates.append(base + '/v1')
    # ollama 的模型列表在 /api/tags
    if base.lower().endswith('/api'):
        candidates.append(base + '/tags')

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    policy = HttpPolicy(timeout=(min(10.0, float(timeout)), float(timeout)), max_attempts=1)
    proxies = None
    if proxy and str(proxy).strip():
        p = str(proxy).strip()
        if "://" not in p:
            p = f"http://{p}"
        proxies = {"http": p, "https": p}
    last_error = ""
    for candidate in candidates:
        try:
            if proxies is not None:
                resp = http_request(_http_session, "GET", f"{candidate}/models", headers=headers,
                                    policy=policy, proxies=proxies)
            else:
                resp = http_request(_http_session, "GET", f"{candidate}/models", headers=headers,
                                    policy=policy)
            if resp.status_code != 200:
                last_error = f"HTTP {resp.status_code}: {resp.text[:150]}"
                continue
            data = resp.json()
            raw_items = data.get("data") if isinstance(data, dict) else None
            if raw_items is None and isinstance(data, dict):
                raw_items = data.get("models") or data.get("model") or []
            models = []
            for item in raw_items or []:
                if isinstance(item, dict):
                    name = item.get("id") or item.get("name") or item.get("model")
                else:
                    name = str(item)
                if name:
                    models.append(str(name))
            models = sorted(set(models))
            if models:
                return models, ""
            last_error = "服务返回了空模型列表"
        except Exception as e:
            last_error = describe_error(e)
    return [], last_error or "获取模型列表失败"


def test_connection(model_provider, api_key=None, model_name=None, base_url=None, proxy=None):
    """
    测试翻译服务连接。
    """
    logger.info(f"Testing connection for {model_provider}...")
    try:
        # Use a simple "Hello" translation task
        text = "Hello"
        
        # Call translate_single_text with max_retries=0 to fail fast
        # Note: base_url here might be explicit custom url or None (if auto-switch)
        # But translate_single_text expects 'custom_base_url' argument
        
        # If we are testing 'custom' provider, base_url is required.
        # If testing others, base_url might be None (will use default in translate_single_text)
        
        result = translate_single_text(
            text, 
            target_language='zh', 
            model_provider=model_provider, 
            api_key=api_key, 
            model_name=model_name,
            custom_base_url=base_url,
            max_retries=1, # At least 1 attempt
            rpm_limit_translation=0, # Ignore RPM for test
            proxy=proxy,
        )
        
        if "翻译失败" in result:
            return False, result
            
        return True, "连接成功！"
        
    except Exception as e:
        return False, str(e)


def is_dedicated_glossary_search_enabled() -> bool:
    """是否已启用支持联网搜索的独立术语表专用 API。"""
    from .config import config as saber_config

    if not saber_config.glossary_api_enabled or not saber_config.glossary_web_search:
        return False
    provider = saber_config.glossary_provider
    spec = provider_registry.get(provider)
    if spec is None:
        return False
    if spec.capabilities.needs_api_key and not (saber_config.glossary_api_key or "").strip():
        return False
    if provider == "custom" and not (saber_config.glossary_base_url or "").strip():
        return False
    return bool((saber_config.glossary_model_name or "").strip())


def run_glossary_llm_call(system_prompt: str, user_prompt: str, *,
                          timeout: float = 60.0, cancel_check=None) -> str:
    """执行一次术语提取/联网查译名请求：若启用了独立术语 API 则优先使用（不占用主翻译 RPM），否则沿用主翻译 API。"""
    if cancel_check and cancel_check():
        return ""
    from .config import config as saber_config

    use_dedicated = False
    if saber_config.glossary_api_enabled:
        g_provider = saber_config.glossary_provider
        g_spec = provider_registry.get(g_provider)
        g_key = (saber_config.glossary_api_key or "").strip()
        g_url = (saber_config.glossary_base_url or "").strip()
        g_model = (saber_config.glossary_model_name or "").strip()
        if (g_spec is not None and g_model
                and (not g_spec.capabilities.needs_api_key or g_key)
                and (g_provider != "custom" or g_url)):
            use_dedicated = True

    if saber_config.glossary_api_enabled and not use_dedicated:
        logger.warning("术语专用配置不完整，跳过本次术语提取")
        return ""
    if use_dedicated:
        provider = saber_config.glossary_provider
        api_key = (saber_config.glossary_api_key or "").strip()
        model_name = saber_config.glossary_model_name.strip()
        base_url = saber_config.glossary_base_url
        rpm_limit = 0   # 独立术语 API 不挤占主翻译 10 RPM 窗口
        proxy = saber_config.glossary_proxy
    else:
        provider = saber_config.model_provider
        # index_translate / caiyun / sakura 为纯翻译专用模型，不适合执行 JSON 术语提取
        if provider in ("index_translate", "caiyun", "sakura"):
            logger.info("当前主翻译服务商 (%s) 为纯翻译专用模型，跳过静默术语提取（可在「设置 → 术语表专用 API」配置通用模型）", provider)
            return ""
        spec = provider_registry.get(provider)
        if spec is None:
            return ""
        api_key = (saber_config.api_key or "").strip()
        if spec.capabilities.needs_api_key and not api_key:
            return ""
        model_name = saber_config.model_name
        base_url = saber_config.base_url
        rpm_limit = saber_config.rpm_limit
        proxy = None

    raw = translate_single_text(
        user_prompt,
        target_language="zh",
        model_provider=provider,
        api_key=api_key,
        model_name=model_name,
        prompt_content=system_prompt,
        use_json_format=False,
        custom_base_url=base_url,
        rpm_limit_translation=rpm_limit,
        max_retries=1,
        timeout=timeout,
        proxy=proxy,
        cancel_check=cancel_check,
    )
    return "" if _is_failed_result(raw) else raw
