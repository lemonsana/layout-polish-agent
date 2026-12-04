"""Provider-agnostic OpenAI-compatible LLM client for multi-vendor evaluation."""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass
class ModelEndpoint:
    vendor: str
    model: str
    base_url: str
    api_key_env: str


DEFAULT_VENDOR_PRESETS: list[ModelEndpoint] = [
    ModelEndpoint("DeepSeek", "deepseek-chat", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    ModelEndpoint("Alibaba-Qwen", "qwen-plus", "https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY"),
    ModelEndpoint("Zhipu-GLM", "glm-4-plus", "https://open.bigmodel.cn/api/paas/v4", "ZHIPU_API_KEY"),
    ModelEndpoint("Moonshot-Kimi", "moonshot-v1-32k", "https://api.moonshot.cn/v1", "MOONSHOT_API_KEY"),
    ModelEndpoint("ByteDance-Doubao", "doubao-pro-32k", "https://ark.cn-beijing.volces.com/api/v3", "ARK_API_KEY"),
    ModelEndpoint("MiniMax", "MiniMax-Text-01", "https://api.minimax.chat/v1", "MINIMAX_API_KEY"),
    ModelEndpoint("OpenAI", "gpt-4o-mini", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    ModelEndpoint("Google-Gemini", "gemini-2.5-flash", "https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    ModelEndpoint("Ollama-Local", "qwen2.5:14b", "http://127.0.0.1:11434/v1", "OLLAMA_API_KEY"),
]


def call_chat_completion(
    endpoint: ModelEndpoint,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.1,
    timeout: int = 60,
) -> dict[str, Any]:
    """Send a chat completion request using only Python stdlib (`urllib`)."""
    api_key = os.environ.get(endpoint.api_key_env, "")
    if not api_key and endpoint.vendor != "Ollama-Local":
        raise RuntimeError(f"未配置环境变量 {endpoint.api_key_env}（厂商：{endpoint.vendor}）")

    url = endpoint.base_url.rstrip("/") + "/chat/completions"
    body = json.dumps(
        {
            "model": endpoint.model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
    ).encode("utf-8")

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["choices"][0]["message"]["content"]
    return {"vendor": endpoint.vendor, "model": endpoint.model, "content": content, "usage": data.get("usage")}
