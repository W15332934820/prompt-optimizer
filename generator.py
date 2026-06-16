"""
生成器模块：使用当前 system prompt 批量调用 LLM 生成模型回复
"""
import asyncio
import logging
import time
from typing import Optional

from utils import call_llm

logger = logging.getLogger("prompt_optimizer")


async def _generate_single(
    case: dict,
    system_prompt: str,
    base_url: str,
    api_key: str,
    model: str,
    temperature: float,
    max_tokens: int,
    retry_count: int,
    retry_delay: float,
) -> str:
    """为单个 case 生成模型回复"""
    messages = []

    # system 消息
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})

    # 对话历史
    for msg in case["history"]:
        messages.append({"role": msg["role"], "content": msg["content"]})

    # 如果对话历史为空，加一个默认消息
    if not messages or (len(messages) == 1 and messages[0]["role"] == "system"):
        messages.append({"role": "user", "content": "你好"})

    for attempt in range(retry_count + 1):
        try:
            response = await call_llm(
                messages=messages,
                base_url=base_url,
                api_key=api_key,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            return response
        except Exception as e:
            if attempt < retry_count:
                logger.warning(f"  生成失败 (尝试 {attempt+1}/{retry_count+1}): {e}, {retry_delay}s 后重试...")
                await asyncio.sleep(retry_delay)
            else:
                logger.error(f"  生成最终失败: {e}")
                return f"[ERROR] 生成失败: {e}"


async def generate_responses(
    cases: list[dict],
    system_prompt: str,
    config: dict,
) -> list[dict]:
    """
    批量生成模型回复。
    返回更新后的 cases 列表（每个 case 新增 response 字段）。
    """
    gen_cfg = config["generation"]
    api_cfg = config["api"]

    base_url = api_cfg["base_url"]
    api_key = api_cfg["api_key"]
    model = api_cfg["model"]
    temperature = gen_cfg.get("temperature", 0.7)
    max_tokens = gen_cfg.get("max_tokens", 2048)
    batch_size = gen_cfg.get("batch_size", 5)
    retry_count = gen_cfg.get("retry_count", 2)
    retry_delay = gen_cfg.get("retry_delay", 2)

    total = len(cases)
    logger.info(f"📝 开始生成模型回复: {total} 个 case, batch_size={batch_size}")

    results = []
    start_time = time.time()

    for batch_start in range(0, total, batch_size):
        batch_end = min(batch_start + batch_size, total)
        batch = cases[batch_start:batch_end]

        logger.info(f"  生成进度: {batch_start+1}-{batch_end}/{total}")

        tasks = [
            _generate_single(
                case=case,
                system_prompt=system_prompt,
                base_url=base_url,
                api_key=api_key,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                retry_count=retry_count,
                retry_delay=retry_delay,
            )
            for case in batch
        ]

        batch_responses = await asyncio.gather(*tasks)

        for i, response in enumerate(batch_responses):
            updated_case = dict(batch[i])
            updated_case["response"] = response
            results.append(updated_case)

    elapsed = time.time() - start_time
    logger.info(f"✅ 生成完成: {total} 个回复, 耗时 {elapsed:.1f}s")

    return results
