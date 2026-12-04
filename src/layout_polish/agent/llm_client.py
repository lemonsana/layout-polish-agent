"""Provider-agnostic OpenAI-compatible LLM client for multi-vendor evaluation."""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]


def default_env_file() -> Path:
    """Return the local project `.env` path (gitignored)."""
    return _REPO_ROOT / ".env"


def load_local_env(env_path: Path | None = None, *, override: bool = False) -> dict[str, str]:
    """Load simple KEY=VALUE lines from local `.env` into ``os.environ`` (stdlib only)."""
    loaded: dict[str, str] = {}
    candidates = [env_path] if env_path is not None else [default_env_file(), Path.cwd() / ".env"]
    seen: set[str] = set()
    for p in candidates:
        if p is None:
            continue
        key_path = str(p.resolve()).lower()
        if key_path in seen or not p.is_file():
            continue
        seen.add(key_path)
        for raw_line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if not k:
                continue
            if override or not os.environ.get(k):
                os.environ[k] = v
                loaded[k] = v
    return loaded


def save_env_key(env_var: str, value: str, env_path: Path | None = None) -> Path:
    """Persist a single KEY=VALUE into local gitignored `.env` and update ``os.environ``."""
    target = Path(env_path) if env_path is not None else default_env_file()
    clean_key = env_var.strip()
    clean_val = value.strip()
    if not clean_key or any(c in clean_key for c in "=\r\n "):
        raise ValueError(f"非法的环境变量名：{env_var!r}")
    if any(c in clean_val for c in "\r\n"):
        raise ValueError("API Key 不能包含换行符")

    lines: list[str] = []
    if target.is_file():
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()

    updated = False
    out_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped and stripped.split("=", 1)[0].strip() == clean_key:
            if clean_val:
                out_lines.append(f"{clean_key}={clean_val}")
            updated = True
        else:
            out_lines.append(line)
    if not updated and clean_val:
        out_lines.append(f"{clean_key}={clean_val}")

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8", newline="\n")
    if clean_val:
        os.environ[clean_key] = clean_val
    else:
        os.environ.pop(clean_key, None)
    return target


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
