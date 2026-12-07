"""Unified OpenAI-compatible LLM client for LayoutPolish Agent.

All model providers (Google Gemini, DeepSeek, OpenAI, Qwen, Zhipu, Kimi,
SiliconFlow, OpenRouter, third-party relays, and local Ollama / vLLM) are
configured through three standard environment variables:

- ``LLM_BASE_URL``: OpenAI-compatible API base URL
  (default: ``https://generativelanguage.googleapis.com/v1beta/openai/``)
- ``LLM_API_KEY``: API key (optional for local endpoints such as Ollama / vLLM)
- ``LLM_MODEL``: Target model identifier (default: ``gemini-3.5-flash-lite``)
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]

ENV_LLM_BASE_URL = "LLM_BASE_URL"
ENV_LLM_API_KEY = "LLM_API_KEY"
ENV_LLM_MODEL = "LLM_MODEL"

DEFAULT_LLM_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_LLM_MODEL = "gemini-3.5-flash-lite"
DEFAULT_PROVIDER_NAME = "OpenAI-Compatible"
RECOMMENDED_VENDOR = "llm"

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})


class LLMConfigError(ValueError):
    """Raised when required LLM environment variables are missing or malformed."""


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


def is_local_base_url(base_url: str) -> bool:
    """Return True when ``base_url`` points to a local service (e.g., Ollama / vLLM / LM Studio)."""
    raw = (base_url or "").strip()
    if not raw:
        return False
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().lower()
    return host in _LOCAL_HOSTS or host.endswith(".local")


def infer_provider_label(base_url: str) -> str:
    """Infer a concise human-readable provider label from ``base_url``."""
    raw = (base_url or "").strip()
    if not raw:
        return DEFAULT_PROVIDER_NAME
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return DEFAULT_PROVIDER_NAME
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if "generativelanguage.googleapis.com" in host:
        return "Google-Gemini"
    if "deepseek.com" in host:
        return "DeepSeek"
    if "api.openai.com" in host:
        return "OpenAI"
    if "dashscope.aliyuncs.com" in host:
        return "Alibaba-Qwen"
    if "bigmodel.cn" in host:
        return "Zhipu-GLM"
    if "moonshot.cn" in host:
        return "Moonshot-Kimi"
    if "volces.com" in host:
        return "ByteDance-Doubao"
    if "minimax" in host:
        return "MiniMax"
    if "siliconflow" in host:
        return "SiliconFlow"
    if "openrouter.ai" in host:
        return "OpenRouter"
    if "groq.com" in host:
        return "Groq"
    if is_local_base_url(raw):
        if port == 11434:
            return "Ollama-Local"
        if port == 8000:
            return "vLLM-Local"
        return "Local-LLM"
    return DEFAULT_PROVIDER_NAME


@dataclass
class ModelEndpoint:
    """Normalized OpenAI-compatible model endpoint configuration."""

    vendor: str = DEFAULT_PROVIDER_NAME
    model: str = DEFAULT_LLM_MODEL
    base_url: str = DEFAULT_LLM_BASE_URL
    api_key_env: str = ENV_LLM_API_KEY
    api_key: str = ""

    @property
    def is_local(self) -> bool:
        return is_local_base_url(self.base_url)


# Reference presets for UI quick-fill and documentation (all share LLM_BASE_URL / LLM_API_KEY / LLM_MODEL).
DEFAULT_VENDOR_PRESETS: list[ModelEndpoint] = [
    ModelEndpoint("Google-Gemini", DEFAULT_LLM_MODEL, DEFAULT_LLM_BASE_URL),
    ModelEndpoint("DeepSeek", "deepseek-chat", "https://api.deepseek.com/v1"),
    ModelEndpoint("OpenAI", "gpt-4o-mini", "https://api.openai.com/v1"),
    ModelEndpoint("Alibaba-Qwen", "qwen-plus", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    ModelEndpoint("Zhipu-GLM", "glm-4-plus", "https://open.bigmodel.cn/api/paas/v4"),
    ModelEndpoint("Moonshot-Kimi", "moonshot-v1-32k", "https://api.moonshot.cn/v1"),
    ModelEndpoint("SiliconFlow", "Qwen/Qwen2.5-72B-Instruct", "https://api.siliconflow.cn/v1"),
    ModelEndpoint("OpenRouter", "openai/gpt-4o-mini", "https://openrouter.ai/api/v1"),
    ModelEndpoint("Ollama-Local", "qwen2.5:14b", "http://127.0.0.1:11434/v1"),
    ModelEndpoint("vLLM-Local", "Qwen/Qwen2.5-14B-Instruct", "http://127.0.0.1:8000/v1"),
]

VENDOR_ALIASES: dict[str, str] = {
    "gemini": "Google-Gemini",
    "google": "Google-Gemini",
    "deepseek": "DeepSeek",
    "openai": "OpenAI",
    "qwen": "Alibaba-Qwen",
    "alibaba": "Alibaba-Qwen",
    "dashscope": "Alibaba-Qwen",
    "glm": "Zhipu-GLM",
    "zhipu": "Zhipu-GLM",
    "kimi": "Moonshot-Kimi",
    "moonshot": "Moonshot-Kimi",
    "siliconflow": "SiliconFlow",
    "openrouter": "OpenRouter",
    "ollama": "Ollama-Local",
    "vllm": "vLLM-Local",
}

_GENERIC_LLM_NAMES = frozenset({"llm", "default", "auto", "openai-compatible", "openai_compatible"})

_SECRET_PATTERN_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{6,}", re.I), r"\1[REDACTED]"),
    (re.compile(r"([?&](?:api_?key|key|token)=)[^&\s\"']+", re.I), r"\1[REDACTED]"),
    (re.compile(r"\bsk-(?:or-v1-|proj-)?[A-Za-z0-9\-_]{10,}"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9\-_]{15,}"), "[REDACTED]"),
    (re.compile(r"\bgsk_[A-Za-z0-9\-_]{10,}"), "[REDACTED]"),
)


def _collect_known_secrets(extra_secrets: Sequence[str] = ()) -> list[str]:
    secrets: set[str] = set()
    llm_key = (os.environ.get(ENV_LLM_API_KEY) or "").strip()
    if len(llm_key) >= 6:
        secrets.add(llm_key)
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
    """Return a reference preset definition for ``vendor`` (case-insensitive & aliases supported)."""
    target = vendor.strip()
    if not target:
        return None
    canonical = VENDOR_ALIASES.get(target.lower(), target)
    for ep in DEFAULT_VENDOR_PRESETS:
        if ep.vendor == canonical or ep.vendor.lower() == canonical.lower():
            return ep
    return None


def get_endpoint_api_key(endpoint: ModelEndpoint | None = None) -> str:
    """Read the API key from ``endpoint.api_key``, its preset env var, or unified ``LLM_API_KEY``."""
    if endpoint is not None and endpoint.api_key.strip():
        return endpoint.api_key.strip()
    if endpoint is not None and endpoint.api_key_env.strip():
        dedicated = (os.environ.get(endpoint.api_key_env.strip()) or "").strip()
        if dedicated:
            return dedicated
    return (os.environ.get(ENV_LLM_API_KEY) or "").strip()


VENDOR_PRESET_KEY_ENVS: dict[str, str] = {
    "Google-Gemini": "GEMINI_API_KEY",
    "DeepSeek": "DEEPSEEK_API_KEY",
    "OpenAI": "OPENAI_API_KEY",
    "Anthropic-Claude": "ANTHROPIC_API_KEY",
    "Alibaba-Qwen": "DASHSCOPE_API_KEY",
    "Zhipu-GLM": "ZHIPU_API_KEY",
    "Moonshot-Kimi": "MOONSHOT_API_KEY",
    "ByteDance-Doubao": "ARK_API_KEY",
    "SiliconFlow": "SILICONFLOW_API_KEY",
    "OpenRouter": "OPENROUTER_API_KEY",
    "Ollama-Local": "",
    "vLLM-Local": "",
}


def sanitize_no_proxy(raw: str | None) -> str:
    """Normalize Windows `NO_PROXY` strings (`[::1]`, `;` delimiters, extra spaces) for urllib."""
    if not raw:
        return ""
    tokens: list[str] = []
    seen: set[str] = set()
    for part in str(raw).replace(";", ",").split(","):
        item = part.strip()
        if not item:
            continue
        if item.startswith("[") and item.endswith("]"):
            item = item[1:-1].strip()
        if item and item not in seen:
            seen.add(item)
            tokens.append(item)
    return ",".join(tokens)


def resolve_preset_endpoint_from_env(vendor: str) -> ModelEndpoint | None:
    """Resolve a named preset reading its dedicated env key (and optional unified `LLM_*` if matching)."""
    preset = get_preset_endpoint(vendor)
    if preset is None:
        return None
    key_env = VENDOR_PRESET_KEY_ENVS.get(preset.vendor, ENV_LLM_API_KEY) or ENV_LLM_API_KEY
    api_key = (os.environ.get(key_env) or "").strip() if key_env else ""
    unified_url = (os.environ.get(ENV_LLM_BASE_URL) or "").strip().rstrip("/")
    preset_host = urllib.parse.urlparse(preset.base_url).netloc.lower()
    unified_host = urllib.parse.urlparse(unified_url).netloc.lower() if unified_url else ""
    model_name = preset.model
    base_url = preset.base_url
    if unified_host and preset_host and unified_host == preset_host:
        base_url = unified_url or preset.base_url
        model_name = (os.environ.get(ENV_LLM_MODEL) or "").strip() or preset.model
        if not api_key:
            api_key = (os.environ.get(ENV_LLM_API_KEY) or "").strip()
    return ModelEndpoint(
        vendor=preset.vendor,
        model=model_name,
        base_url=base_url,
        api_key_env=key_env if key_env != ENV_LLM_API_KEY else ENV_LLM_API_KEY,
        api_key=api_key,
    )


def validate_endpoint(endpoint: ModelEndpoint, *, require_api_key: bool = True) -> None:
    """Validate an OpenAI-compatible endpoint configuration, raising ``LLMConfigError`` on issues."""
    base_url = (endpoint.base_url or "").strip()
    model = (endpoint.model or "").strip()
    api_key = get_endpoint_api_key(endpoint)

    if not base_url:
        raise LLMConfigError(
            f"未配置环境变量 {ENV_LLM_BASE_URL}（OpenAI 兼容接口地址），"
            f"例如 {ENV_LLM_BASE_URL}={DEFAULT_LLM_BASE_URL}"
        )
    if any(c in base_url for c in " \t\r\n"):
        raise LLMConfigError(
            f"{ENV_LLM_BASE_URL} 格式异常（包含空白或换行字符）：{base_url!r}"
        )
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise LLMConfigError(
            f"{ENV_LLM_BASE_URL} 格式异常（当前值：{base_url!r}），"
            f"必须是以 http:// 或 https:// 开头的完整接口地址，例如 {DEFAULT_LLM_BASE_URL}"
        )

    if not model or any(c in model for c in "\r\n"):
        raise LLMConfigError(
            f"未配置环境变量 {ENV_LLM_MODEL}（或格式异常），"
            f"请在 .env 中指定模型名称，例如 {ENV_LLM_MODEL}={DEFAULT_LLM_MODEL}"
        )

    if any(c in api_key for c in "\r\n"):
        raise LLMConfigError(f"{ENV_LLM_API_KEY} 格式异常（不能包含换行符）")

    if require_api_key and not is_local_base_url(base_url) and not api_key:
        raise LLMConfigError(
            f"未配置环境变量 {ENV_LLM_API_KEY}（当前接口：{base_url}，模型：{model}）。"
            f"请在 .env 中填入有效密钥；若使用本地 Ollama/vLLM，请将 {ENV_LLM_BASE_URL} 设为本地地址（如 http://127.0.0.1:11434/v1）"
        )


def is_endpoint_configured(endpoint: ModelEndpoint) -> bool:
    """Return True if ``endpoint`` passes configuration checks and is ready to call."""
    try:
        validate_endpoint(endpoint, require_api_key=True)
        return True
    except LLMConfigError:
        return False


def resolve_llm_endpoint(
    *,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    vendor: str | None = None,
    strict: bool = False,
) -> ModelEndpoint:
    """Build a ``ModelEndpoint`` from unified ``LLM_BASE_URL`` / ``LLM_API_KEY`` / ``LLM_MODEL``."""
    resolved_url = (
        base_url.strip()
        if base_url is not None and base_url.strip()
        else (os.environ.get(ENV_LLM_BASE_URL) or "").strip() or DEFAULT_LLM_BASE_URL
    )
    resolved_model = (
        model.strip()
        if model is not None and model.strip()
        else (os.environ.get(ENV_LLM_MODEL) or "").strip() or DEFAULT_LLM_MODEL
    )
    resolved_key = api_key.strip() if api_key is not None else (os.environ.get(ENV_LLM_API_KEY) or "").strip()
    resolved_vendor = (vendor or "").strip() or infer_provider_label(resolved_url)
    ep = ModelEndpoint(
        vendor=resolved_vendor,
        model=resolved_model,
        base_url=resolved_url,
        api_key_env=ENV_LLM_API_KEY,
        api_key=resolved_key,
    )
    if strict:
        validate_endpoint(ep, require_api_key=True)
    return ep


def resolve_endpoint(vendor: str | None = None) -> ModelEndpoint | None:
    """Resolve an active OpenAI-compatible endpoint.

    - ``None`` / ``""`` / ``"llm"`` / ``"default"`` / ``"openai-compatible"`` reads
      ``LLM_BASE_URL``, ``LLM_MODEL``, and ``LLM_API_KEY`` directly.
    - ``"rules"`` / ``"offline"`` returns ``None``.
    - A known preset name (e.g. ``"Google-Gemini"``, ``"DeepSeek"``, ``"Ollama-Local"``)
      uses ``LLM_BASE_URL`` / ``LLM_MODEL`` when configured in the environment, falling back
      to that preset's reference URL/model while always reading ``LLM_API_KEY``.
    """
    target = (vendor or "").strip()
    low = target.lower()
    if low in ("rules", "offline"):
        return None
    if not target or low in _GENERIC_LLM_NAMES:
        return resolve_llm_endpoint()

    preset = get_preset_endpoint(target)
    if preset is None:
        return None

    env_url = (os.environ.get(ENV_LLM_BASE_URL) or "").strip()
    env_model = (os.environ.get(ENV_LLM_MODEL) or "").strip()
    return ModelEndpoint(
        vendor=preset.vendor,
        model=env_model or preset.model,
        base_url=env_url or preset.base_url,
        api_key_env=ENV_LLM_API_KEY,
    )


def save_llm_config(
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    env_path: Path | None = None,
) -> ModelEndpoint:
    """Validate and persist unified ``LLM_BASE_URL`` / ``LLM_API_KEY`` / ``LLM_MODEL`` to `.env`."""
    if base_url is not None:
        clean_url = base_url.strip()
        if clean_url:
            parsed = urllib.parse.urlparse(clean_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc or any(c in clean_url for c in " \t\r\n"):
                raise LLMConfigError(
                    f"{ENV_LLM_BASE_URL} 格式异常（当前值：{clean_url!r}），"
                    f"必须是以 http:// 或 https:// 开头的完整接口地址"
                )
        save_env_key(ENV_LLM_BASE_URL, clean_url, env_path=env_path)
    if model is not None:
        clean_model = model.strip()
        if any(c in clean_model for c in "\r\n"):
            raise LLMConfigError(f"{ENV_LLM_MODEL} 格式异常（不能包含换行符）")
        save_env_key(ENV_LLM_MODEL, clean_model, env_path=env_path)
    if api_key is not None:
        save_env_key(ENV_LLM_API_KEY, api_key.strip(), env_path=env_path)
    return resolve_llm_endpoint()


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
    """Quickly check whether a local OpenAI-compatible service (e.g., Ollama / vLLM) is reachable."""
    validate_endpoint(endpoint, require_api_key=False)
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
    is_local = endpoint.is_local
    config_error = ""
    try:
        validate_endpoint(endpoint, require_api_key=False)
    except LLMConfigError as exc:
        config_error = str(exc)

    key_env = (endpoint.api_key_env or "").strip() or ENV_LLM_API_KEY
    has_key = bool(get_endpoint_api_key(endpoint))
    if config_error:
        ready = False
        reason = config_error
        pending = ENV_LLM_BASE_URL if ENV_LLM_BASE_URL in config_error else ENV_LLM_MODEL
    elif is_local:
        if probe_local:
            ok, msg = probe_local_service(endpoint)
            ready = ok
            reason = msg if ok else f"本地服务不可达（{msg}）"
            pending = "" if ok else f"启动本地 OpenAI 兼容服务（{endpoint.base_url}）并确认模型 {endpoint.model} 可用"
        else:
            ready = True
            reason = "local OpenAI-compatible endpoint"
            pending = ""
    else:
        ready = has_key
        reason = f"{key_env} configured" if has_key else f"未配置环境变量 {key_env}"
        pending = "" if has_key else key_env

    return {
        "vendor": endpoint.vendor,
        "model": endpoint.model,
        "base_url": endpoint.base_url,
        "api_key_env": key_env,
        "base_url_env": ENV_LLM_BASE_URL,
        "model_env": ENV_LLM_MODEL,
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


def _urlopen_safe(req: urllib.request.Request, *, url: str, timeout: int) -> Any:
    """Open URL with sanitized Windows `NO_PROXY` and direct bypass for local loopback."""
    for env_name in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(env_name)
        if raw:
            cleaned = sanitize_no_proxy(raw)
            if cleaned and cleaned != raw:
                os.environ[env_name] = cleaned
    if is_local_base_url(url) and getattr(urllib.request.urlopen, "__module__", "") == "urllib.request":
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def call_chat_completion(
    endpoint: ModelEndpoint,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.1,
    timeout: int = 60,
    response_format: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Send an OpenAI-compatible chat completion request using Python stdlib (`urllib`)."""
    validate_endpoint(endpoint, require_api_key=True)
    api_key = get_endpoint_api_key(endpoint)

    url = endpoint.base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "LayoutPolish-Agent/0.1",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def _post(use_response_format: dict[str, Any] | None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": endpoint.model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if use_response_format is not None:
            payload["response_format"] = use_response_format
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with _urlopen_safe(req, url=url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    downgraded = False
    try:
        data = _post(response_format)
    except urllib.error.HTTPError as err:
        if response_format is not None and err.code in (400, 422):
            try:
                data = _post(None)
                downgraded = True
            except urllib.error.HTTPError as retry_err:
                detail = redact_secrets(_extract_http_error_detail(retry_err), [api_key])
                raise RuntimeError(f"{endpoint.vendor} 请求失败 (HTTP {retry_err.code})：{detail}") from retry_err
            except (urllib.error.URLError, TimeoutError, OSError) as retry_err:
                safe_err = redact_secrets(str(retry_err), [api_key])
                raise RuntimeError(f"{endpoint.vendor} 网络连接失败：{safe_err}") from retry_err
        else:
            detail = redact_secrets(_extract_http_error_detail(err), [api_key])
            raise RuntimeError(f"{endpoint.vendor} 请求失败 (HTTP {err.code})：{detail}") from err
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        hint = ""
        if "generativelanguage.googleapis.com" in endpoint.base_url:
            hint = f"（若使用官方 Gemini 兼容接口，请确认网络可访问 Google，或在 .env 中修改 {ENV_LLM_BASE_URL} 为兼容中转地址）"
        safe_err = redact_secrets(str(err), [api_key])
        raise RuntimeError(f"{endpoint.vendor} 网络连接失败：{safe_err}{hint}") from err

    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        raise RuntimeError(f"{endpoint.vendor} 返回格式异常：缺少 choices 字段")
    msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
    content = _normalize_message_content(msg.get("content") if isinstance(msg, dict) else None)
    out: dict[str, Any] = {
        "vendor": endpoint.vendor,
        "model": endpoint.model,
        "content": content,
        "usage": data.get("usage"),
    }
    if downgraded:
        out["response_format_downgraded"] = True
    return out


def test_endpoint(endpoint: ModelEndpoint, timeout: int = 20) -> dict[str, Any]:
    """Run a lightweight connectivity ping against ``endpoint``."""
    validate_endpoint(endpoint, require_api_key=True)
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
