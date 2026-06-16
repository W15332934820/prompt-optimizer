"""
共享工具模块：Excel 读写、API 调用、日志等
"""
import os
import re
import json
import yaml
import logging
from pathlib import Path
from copy import deepcopy

import httpx
from tenacity import retry, stop_after_attempt, wait_fixed
from openpyxl import load_workbook, Workbook


# ──────────────────────────────────────────────
# 配置加载
# ──────────────────────────────────────────────
def load_config(path: str = "config.yaml") -> dict:
    """加载并解析配置文件，支持环境变量替换"""
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read()

    # 替换 ${ENV_VAR} 格式的环境变量
    def _env_replace(match):
        var_name = match.group(1)
        value = os.environ.get(var_name, "")
        if not value:
            logging.warning(f"环境变量 {var_name} 未设置，请在 config.yaml 中直接填写")
        return value

    raw = re.sub(r"\$\{(\w+)\}", _env_replace, raw)
    config = yaml.safe_load(raw)

    # 合并 evaluator / optimizer 的 null 字段，复用 api 配置
    api = config["api"]
    for section in ("evaluator", "optimizer"):
        for key in ("base_url", "api_key", "model"):
            if config[section].get(key) is None:
                config[section][key] = api[key]

    return config


# ──────────────────────────────────────────────
# 日志
# ──────────────────────────────────────────────
def setup_logging(config: dict) -> logging.Logger:
    """配置日志"""
    log_cfg = config.get("logging", {})
    log_file = log_cfg.get("file", "output/optimization.log")
    level = getattr(logging, log_cfg.get("level", "INFO").upper(), logging.INFO)

    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    logger = logging.getLogger("prompt_optimizer")
    logger.setLevel(level)

    # 避免重复 handler
    if logger.handlers:
        return logger

    fmt = logging.Formatter("[%(asctime)s] %(levelname)-7s %(message)s", datefmt="%H:%M:%S")

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    return logger


# ──────────────────────────────────────────────
# Excel 读写
# ──────────────────────────────────────────────
def read_test_cases(excel_path: str) -> list[dict]:
    """
    读取测试集 Excel，返回 list[dict]
    要求表头包含: system | 对话历史 | 模型回复
    """
    wb = load_workbook(excel_path, read_only=True)
    ws = wb.active

    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        raise ValueError(f"Excel 文件 {excel_path} 为空")

    headers = [str(h).strip() if h else "" for h in rows[0]]
    # 兼容不同列名
    col_map = {}
    for i, h in enumerate(headers):
        hl = h.lower()
        if hl in ("system", "system_prompt", "system prompt"):
            col_map["system"] = i
        elif hl in ("对话历史", "conversation", "chat_history", "chat history"):
            col_map["history"] = i
        elif hl in ("模型回复", "model_response", "model response", "reply"):
            col_map["response"] = i

    if "history" not in col_map:
        raise ValueError(f"Excel 表头缺少「对话历史」列，当前表头: {headers}")

    cases = []
    for row in rows[1:]:
        # 跳过空行
        if all(v is None or str(v).strip() == "" for v in row):
            continue

        system_val = ""
        if "system" in col_map and row[col_map["system"]] is not None:
            system_val = str(row[col_map["system"]]).strip()

        history_raw = row[col_map["history"]] if "history" in col_map and col_map["history"] < len(row) else ""

        # 尝试解析 JSON 格式的对话历史
        history = _parse_history(history_raw)

        response_val = ""
        if "response" in col_map and col_map["response"] < len(row) and row[col_map["response"]] is not None:
            response_val = str(row[col_map["response"]]).strip()

        cases.append({
            "system": system_val,
            "history": history,
            "response": response_val,
            "_history_raw": str(history_raw) if history_raw else "",
        })

    wb.close()
    return cases


def _parse_history(raw) -> list[dict]:
    """解析对话历史，支持 JSON 数组或纯文本格式"""
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return []

    raw_str = str(raw).strip()

    # 尝试 JSON 解析
    if raw_str.startswith("["):
        try:
            parsed = json.loads(raw_str)
            if isinstance(parsed, list):
                # 确保每条消息有 role 和 content
                result = []
                for msg in parsed:
                    if isinstance(msg, dict) and "role" in msg and "content" in msg:
                        result.append({"role": msg["role"], "content": msg["content"]})
                    elif isinstance(msg, dict) and "content" in msg:
                        result.append({"role": "user", "content": msg["content"]})
                return result
        except json.JSONDecodeError:
            pass

    # 尝试简单的 "user: xxx\nassistant: xxx" 格式
    messages = []
    for line in raw_str.split("\n"):
        line = line.strip()
        if not line:
            continue
        lower = line.lower()
        if lower.startswith("user:"):
            messages.append({"role": "user", "content": line[5:].strip()})
        elif lower.startswith("assistant:"):
            messages.append({"role": "assistant", "content": line[10:].strip()})
        elif lower.startswith("用户:"):
            messages.append({"role": "user", "content": line[3:].strip()})
        elif lower.startswith("助手:") or lower.startswith("模型:"):
            messages.append({"role": "assistant", "content": line[3:].strip()})
        else:
            # 默认当作 user 消息
            if messages and messages[-1]["role"] == "user":
                messages[-1]["content"] += "\n" + line
            else:
                messages.append({"role": "user", "content": line})

    return messages


def save_results(excel_path: str, output_path: str, cases: list[dict]):
    """将带模型回复的结果保存到新的 Excel"""
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    wb = Workbook()
    ws = wb.active
    ws.append(["system", "对话历史", "模型回复", "评估结果", "评估说明"])

    for case in cases:
        ws.append([
            case.get("system", ""),
            case.get("_history_raw", ""),
            case.get("response", ""),
            case.get("eval_pass", ""),
            case.get("eval_reason", ""),
        ])

    wb.save(output_path)


def save_system_prompt(output_path: str, system_prompt: str, iteration: int, pass_rate: float):
    """保存当前版本的 system prompt"""
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(f"# Iteration {iteration} | Pass Rate: {pass_rate:.1%}\n\n")
        f.write(system_prompt)


# ──────────────────────────────────────────────
# LLM API 调用
# ──────────────────────────────────────────────
@retry(stop=stop_after_attempt(3), wait=wait_fixed(2), reraise=True)
async def call_llm(
    messages: list[dict],
    base_url: str,
    api_key: str,
    model: str,
    temperature: float = 0.7,
    max_tokens: int = 2048,
    timeout: float = 120.0,
) -> str:
    """
    调用 OpenAI 兼容 API，返回 assistant 的回复文本
    """
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()

    return data["choices"][0]["message"]["content"]


@retry(stop=stop_after_attempt(3), wait=wait_fixed(2), reraise=True)
async def call_llm_json(
    messages: list[dict],
    base_url: str,
    api_key: str,
    model: str,
    temperature: float = 0.0,
    max_tokens: int = 4096,
    timeout: float = 120.0,
) -> dict | list:
    """
    调用 LLM 并解析 JSON 响应
    """
    raw = await call_llm(messages, base_url, api_key, model, temperature, max_tokens, timeout)
    # 提取 JSON 块
    raw = raw.strip()
    if raw.startswith("```"):
        # 去掉 markdown code block
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)

    return json.loads(raw)
