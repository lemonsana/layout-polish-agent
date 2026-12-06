"""Provider-agnostic OpenAI-compatible LLM client for multi-vendor evaluation."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
RECOMMENDED_VENDOR = "Google-Gemini"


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
        raise ValueError("配置值不能包含换行符")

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
    fallback_key_envs: tuple[str, ...] = ()

    @property
    def env_prefix(self) -> str:
        if self.api_key_env.endswith("_API_KEY"):
            return self.api_key_env[: -len("_API_KEY")]
        return self.api_key_env

    @property
    def base_url_env(self) -> str:
        return f"{self.env_prefix}_BASE_URL"

    @property
    def model_env(self) -> str:
        return f"{self.env_prefix}_MODEL"


# Featured example model (Google-Gemini) is placed first.
DEFAULT_VENDOR_PRESETS: list[ModelEndpoint] = [
    ModelEndpoint(
        "Google-Gemini",
        "gemini-3.5-flash-lite",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "GEMINI_API_KEY",
        fallback_key_envs=("GOOGLE_API_KEY",),
    ),
    ModelEndpoint("DeepSeek", "deepseek-chat", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    ModelEndpoint(
        "Alibaba-Qwen",
        "qwen-plus",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "DASHSCOPE_API_KEY",
        fallback_key_envs=("QWEN_API_KEY",),
    ),
    ModelEndpoint(
        "Zhipu-GLM",
        "glm-4-plus",
        "https://open.bigmodel.cn/api/paas/v4",
        "ZHIPU_API_KEY",
        fallback_key_envs=("GLM_API_KEY",),
    ),
    ModelEndpoint(
        "Moonshot-Kimi",
        "moonshot-v1-32k",
        "https://api.moonshot.cn/v1",
        "MOONSHOT_API_KEY",
        fallback_key_envs=("KIMI_API_KEY",),
    ),
    ModelEndpoint(
        "ByteDance-Doubao",
        "doubao-pro-32k",
        "https://ark.cn-beijing.volces.com/api/v3",
        "ARK_API_KEY",
        fallback_key_envs=("DOUBAO_API_KEY",),
    ),
    ModelEndpoint("MiniMax", "MiniMax-Text-01", "https://api.minimax.chat/v1", "MINIMAX_API_KEY"),
    ModelEndpoint(
        "SiliconFlow",
        "Qwen/Qwen2.5-72B-Instruct",
        "https://api.siliconflow.cn/v1",
        "SILICONFLOW_API_KEY",
    ),
    ModelEndpoint("OpenRouter", "openai/gpt-4o-mini", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    ModelEndpoint("OpenAI", "gpt-4o-mini", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    ModelEndpoint("Groq", "llama-3.3-70b-versatile", "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    ModelEndpoint("Ollama-Local", "qwen2.5:14b", "http://127.0.0.1:11434/v1", "OLLAMA_API_KEY"),
]

VENDOR_ALIASES: dict[str, str] = {
    "gemini": "Google-Gemini",
    "google": "Google-Gemini",
    "deepseek": "DeepSeek",
    "qwen": "Alibaba-Qwen",
    "alibaba": "Alibaba-Qwen",
    "dashscope": "Alibaba-Qwen",
    "glm": "Zhipu-GLM",
    "zhipu": "Zhipu-GLM",
    "kimi": "Moonshot-Kimi",
    "moonshot": "Moonshot-Kimi",
    "doubao": "ByteDance-Doubao",
    "ark": "ByteDance-Doubao",
    "bytedance": "ByteDance-Doubao",
    "minimax": "MiniMax",
    "siliconflow": "SiliconFlow",
    "openrouter": "OpenRouter",
    "openai": "OpenAI",
    "groq": "Groq",
    "ollama": "Ollama-Local",
}

_SECRET_PATTERN_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{6,}", re.I), r"\1[REDACTED]"),
    (re.compile(r"([?&](?:api_?key|key|token)=)[^&\s\"']+", re.I), r"\1[REDACTED]"),
    (re.compile(r"\bsk-(?:or-v1-|proj-)?[A-Za-z0-9\-_]{10,}"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9\-_]{15,}"), "[REDACTED]"),
    (re.compile(r"\bgsk_[A-Za-z0-9\-_]{10,}"), "[REDACTED]"),
)


def _collect_known_secrets(extra_secrets: Sequence[str] = ()) -> list[str]:
    secrets: set[str] = set()
    for ep in DEFAULT_VENDOR_PRESETS:
        for env_name in (ep.api_key_env, *ep.fallback_key_envs):
            val = (os.environ.get(env_name) or "").strip()
            if len(val) >= 6:
                secrets.add(val)
    for k, v in os.environ.items():
        ku = k.upper()
        if any(tok in ku for tok in ("API_KEY", "SECRET", "TOKEN")) and v and len(v.strip()) >= 8:
            secrets.add(v.strip())
    for extra in extra_secrets:
        s = (extra or "").strip()
        if len(s) >= 6:
            secrets.add(s)
    return sorted(secrets, key=len, reverse=True)


def redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Scrub API keys, Bearer tokens, and secret env values from logs/reports."""
    out = str(text or "")
    if not out:
        return out
    for secret in _collect_known_secrets(extra_secrets):
        if secret in out:
            out = out.replace(secret, "[REDACTED]")
    for pat, repl in _SECRET_PATTERN_RES:
        out = pat.sub(repl, out)
    return out


def get_preset_endpoint(vendor: str) -> ModelEndpoint | None:
    """Return the static preset definition for ``vendor`` (case-insensitive & aliases supported)."""
    target = vendor.strip()
    if not target:
        return None
    canonical = VENDOR_ALIASES.get(target.lower(), target)
    for ep in DEFAULT_VENDOR_PRESETS:
        if ep.vendor == canonical or ep.vendor.lower() == canonical.lower():
            return ep
    return None


def get_endpoint_api_key(endpoint: ModelEndpoint) -> str:
    """Read the primary or fallback API key from ``os.environ``."""
    for env_name in (endpoint.api_key_env, *endpoint.fallback_key_envs):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return val
    return ""


def is_endpoint_configured(endpoint: ModelEndpoint) -> bool:
    return endpoint.vendor == "Ollama-Local" or bool(get_endpoint_api_key(endpoint))


def resolve_endpoint(vendor: str) -> ModelEndpoint | None:
    """Resolve ``vendor`` applying optional ``<PREFIX>_BASE_URL`` / ``<PREFIX>_MODEL`` env overrides."""
    preset = get_preset_endpoint(vendor)
    if preset is None:
        return None
    base_url = (os.environ.get(preset.base_url_env) or "").strip() or preset.base_url
    model = (os.environ.get(preset.model_env) or "").strip() or preset.model
    return ModelEndpoint(
        vendor=preset.vendor,
        model=model,
        base_url=base_url,
        api_key_env=preset.api_key_env,
        fallback_key_envs=preset.fallback_key_envs,
    )


def _extract_http_error_detail(err: urllib.error.HTTPError) -> str:
    try:
        raw = err.read().decode("utf-8", errors="replace").strip()
    except Exception:
        raw = ""
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                if isinstance(parsed.get("error"), dict) and parsed["error"].get("message"):
                    return str(parsed["error"]["message"])
                if parsed.get("message"):
                    return str(parsed["message"])
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                e0 = parsed[0].get("error")
                if isinstance(e0, dict) and e0.get("message"):
                    return str(e0["message"])
        except Exception:
            pass
        return raw[:260]
    return str(err.reason or err)


def probe_local_service(endpoint: ModelEndpoint, timeout: float = 2.0) -> tuple[bool, str]:
    """Quickly check whether a local OpenAI-compatible service (e.g., Ollama) is reachable."""
    url = endpoint.base_url.rstrip("/") + "/models"
    headers = {"Accept": "application/json", "User-Agent": "LayoutPolish-Agent/0.1"}
    api_key = get_endpoint_api_key(endpoint)
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            count = 0
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
                    count = len(parsed["data"])
            except Exception:
                pass
            return True, f"reachable (models={count})"
    except Exception as exc:
        return False, redact_secrets(str(exc), [api_key])


def describe_endpoint_status(endpoint: ModelEndpoint, *, probe_local: bool = False) -> dict[str, Any]:
    """Return non-secret configuration & readiness metadata for ``endpoint``."""
    is_local = endpoint.vendor == "Ollama-Local"
    has_key = bool(get_endpoint_api_key(endpoint))
    if is_local:
        if probe_local:
            ok, msg = probe_local_service(endpoint)
            ready = ok
            reason = msg if ok else f"本地服务不可达（{msg}）"
            pending = "" if ok else f"启动本地 Ollama 服务并拉取模型 {endpoint.model}（可选配 {endpoint.base_url_env} / {endpoint.model_env}）"
        else:
            ready = True
            reason = "local preset"
            pending = ""
    else:
        ready = has_key
        reason = "API Key configured" if has_key else f"未配置环境变量 {endpoint.api_key_env}"
        pending_envs = [endpoint.api_key_env, *endpoint.fallback_key_envs]
        pending = "" if has_key else " / ".join(pending_envs)

    return {
        "vendor": endpoint.vendor,
        "model": endpoint.model,
        "base_url": endpoint.base_url,
        "api_key_env": endpoint.api_key_env,
        "fallback_key_envs": list(endpoint.fallback_key_envs),
        "is_local": is_local,
        "configured": is_endpoint_configured(endpoint),
        "ready": ready,
        "pending_env": pending,
        "reason": reason,
    }


def _normalize_message_content(raw_content: Any) -> str:
    if raw_content is None:
        return ""
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        parts: list[str] = []
        for item in raw_content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
        return "\n".join(parts)
    return str(raw_content)


def call_chat_completion(
    endpoint: ModelEndpoint,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.1,
    timeout: int = 60,
) -> dict[str, Any]:
    """Send a chat completion request using only Python stdlib (`urllib`)."""
    api_key = get_endpoint_api_key(endpoint)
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

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "LayoutPolish-Agent/0.1",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = redact_secrets(_extract_http_error_detail(err), [api_key])
        raise RuntimeError(f"{endpoint.vendor} 请求失败 (HTTP {err.code})：{detail}") from err
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        hint = ""
        if "generativelanguage.googleapis.com" in endpoint.base_url:
            hint = "（若使用官方 Gemini 接口，请确认代理节点可正常访问 Google，或在设置中改填兼容 OpenAI 的中转 Base URL）"
        safe_err = redact_secrets(str(err), [api_key])
        raise RuntimeError(f"{endpoint.vendor} 网络连接失败：{safe_err}{hint}") from err

    msg = data["choices"][0]["message"]
    content = _normalize_message_content(msg.get("content"))
    return {"vendor": endpoint.vendor, "model": endpoint.model, "content": content, "usage": data.get("usage")}


def test_endpoint(endpoint: ModelEndpoint, timeout: int = 20) -> dict[str, Any]:
    """Run a lightweight connectivity ping against ``endpoint``."""
    t0 = time.perf_counter()
    res = call_chat_completion(
        endpoint,
        system_prompt="You are a connectivity check. Reply with only OK.",
        user_prompt="Reply OK.",
        temperature=0.0,
        timeout=timeout,
    )
    return {
        "ok": True,
        "vendor": endpoint.vendor,
        "model": endpoint.model,
        "base_url": endpoint.base_url,
        "latency_ms": round((time.perf_counter() - t0) * 1000),
        "reply": str(res.get("content") or "").strip()[:80],
    }
