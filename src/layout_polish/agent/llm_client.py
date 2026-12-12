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

# Only loopback counts as local for egress purposes (P1-12): LAN hosts,
# *.local and 0.0.0.0 are non-local destinations and need confirmation.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class LLMConfigError(ValueError):
    """Raised when required LLM environment variables are missing or malformed."""


ALLOW_CWD_ENV_VAR = "LAYOUT_POLISH_ALLOW_CWD_ENV"
ALLOW_INSECURE_HTTP_VAR = "LAYOUT_POLISH_ALLOW_INSECURE_HTTP"
CONFIG_DIR_VAR = "LAYOUT_POLISH_CONFIG_DIR"


def config_dir() -> Path:
    """Trusted per-user config directory (P2-5)."""
    override = os.environ.get(CONFIG_DIR_VAR, "").strip()
    return Path(override).expanduser() if override else Path.home() / ".layout_polish"


def default_env_file() -> Path:
    """Trusted `.env` location.

    In a dev checkout (pyproject + src layout) the repo-root `.env`
    stays the location; installed builds use the per-user config dir.
    The current working directory is never trusted by default.
    """
    if (_REPO_ROOT / "pyproject.toml").is_file() and (_REPO_ROOT / "src").is_dir():
        return _REPO_ROOT / ".env"
    return config_dir() / ".env"


def env_file_security(env_path: Path | None = None) -> dict[str, Any]:
    """Config source + permission state for doctor (never key values)."""
    target = Path(env_path) if env_path is not None else default_env_file()
    info: dict[str, Any] = {
        "config_source": str(target),
        "exists": target.is_file(),
        "cwd_env_trusted": os.environ.get(ALLOW_CWD_ENV_VAR, "").strip().lower()
        in ("1", "true", "yes"),
        "plaintext_warning": ".env 为明文存储；请勿提交到 Git 或共享",
    }
    if target.is_file() and os.name != "nt":
        mode = target.stat().st_mode & 0o777
        info["permissions_octal"] = oct(mode)
        info["permissions_ok"] = mode & 0o077 == 0
        if not info["permissions_ok"]:
            info["warning"] = "`.env` 权限过宽（组/其他可读），保存配置时会自动收紧为 0600"
    return info


def load_local_env(env_path: Path | None = None, *, override: bool = False) -> dict[str, str]:
    """Load simple KEY=VALUE lines from local `.env` into ``os.environ`` (stdlib only)."""
    loaded: dict[str, str] = {}
    if env_path is not None:
        candidates = [env_path]
    else:
        candidates = [default_env_file()]
        # P2-5: cwd `.env` can redirect the endpoint (and receive the
        # key) -- only load it on explicit opt-in.
        if os.environ.get(ALLOW_CWD_ENV_VAR, "").strip().lower() in ("1", "true", "yes"):
            candidates.append(Path.cwd() / ".env")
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
    if os.name != "nt":
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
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
    return host in _LOCAL_HOSTS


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
    # Egress gate stamp (P1-12): set only by egress.authorized_endpoint
    # after manifest confirmation / explicit authorization.  The network
    # exit refuses non-loopback calls without it.
    egress_authorized: bool = False
    egress_manifest_id: str = ""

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

# Single fact source for preset count (P1-19): docs/UI are checked
# against this, never the other way round.
PRESET_COUNT = len(DEFAULT_VENDOR_PRESETS)
PRESET_NAMES = tuple(p.vendor for p in DEFAULT_VENDOR_PRESETS)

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
    """Read the API key from ``endpoint.api_key`` or unified ``LLM_API_KEY``."""
    if endpoint is not None and endpoint.api_key.strip():
        return endpoint.api_key.strip()
    return (os.environ.get(ENV_LLM_API_KEY) or "").strip()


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

    # P2-6: plaintext HTTP to a non-loopback endpoint would expose the
    # API key and payloads.  Refused unless the explicit insecure
    # switch is set; even then the egress manifest confirmation (which
    # shows transport=plaintext_http) and audit log still apply.
    if (parsed.scheme == "http" and not is_local_base_url(base_url)
            and os.environ.get(ALLOW_INSECURE_HTTP_VAR, "").strip().lower()
            not in ("1", "true", "yes")):
        raise LLMConfigError(
            f"拒绝非本地明文 HTTP endpoint（{base_url}）：API Key 与工程派生数据会明文传输。"
            f"请改用 HTTPS；确需例外时设置 {ALLOW_INSECURE_HTTP_VAR}=1，"
            "且仍须通过出境清单确认并记入审计日志"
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
    """Quickly check whether a local OpenAI-compatible service (e.g., Ollama / vLLM) is reachable.

    Loopback only: probing a non-local endpoint would itself be egress
    (it sends the API key header), so it is refused without a request.
    """
    if not endpoint.is_local:
        return False, "non-local endpoint: probe refused (egress confirmation required)"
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
        reason = f"{ENV_LLM_API_KEY} configured" if has_key else f"未配置环境变量 {ENV_LLM_API_KEY}"
        pending = "" if has_key else ENV_LLM_API_KEY

    return {
        "vendor": endpoint.vendor,
        "model": endpoint.model,
        "base_url": endpoint.base_url,
        "api_key_env": ENV_LLM_API_KEY,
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


def call_chat_completion(
    endpoint: ModelEndpoint,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.1,
    timeout: int = 60,
) -> dict[str, Any]:
    """Send an OpenAI-compatible chat completion request using Python stdlib (`urllib`).

    This is the sole LLM network exit.  Non-loopback destinations are
    refused unless the endpoint carries an egress-authorization stamp
    from the manifest gate (P1-12) -- zero requests are made otherwise.
    """
    validate_endpoint(endpoint, require_api_key=True)
    if not endpoint.is_local and not endpoint.egress_authorized:
        from layout_polish.egress import (
            EgressConfirmationRequired,
            manifest_for_endpoint,
        )
        raise EgressConfirmationRequired(
            manifest_for_endpoint(endpoint, purpose="generic_llm"))
    api_key = get_endpoint_api_key(endpoint)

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
            hint = f"（若使用官方 Gemini 兼容接口，请确认网络可访问 Google，或在 .env 中修改 {ENV_LLM_BASE_URL} 为兼容中转地址）"
        safe_err = redact_secrets(str(err), [api_key])
        raise RuntimeError(f"{endpoint.vendor} 网络连接失败：{safe_err}{hint}") from err

    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        raise RuntimeError(f"{endpoint.vendor} 返回格式异常：缺少 choices 字段")
    msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
    content = _normalize_message_content(msg.get("content") if isinstance(msg, dict) else None)
    return {"vendor": endpoint.vendor, "model": endpoint.model, "content": content, "usage": data.get("usage")}


def test_endpoint(
    endpoint: ModelEndpoint,
    timeout: int = 20,
    *,
    allow_cloud_egress: bool = False,
    egress_confirmation_ids: Any = None,
    audit_log: Any = None,
    entrypoint: str = "service",
    consent_store: Any = None,
) -> dict[str, Any]:
    """Run a lightweight connectivity ping against ``endpoint``.

    Even a probe contacts a non-local endpoint with the API key, so it
    goes through the same egress gate (purpose=connectivity_test).
    Raises EgressConfirmationRequired when unconfirmed.
    """
    validate_endpoint(endpoint, require_api_key=True)
    if not endpoint.is_local and not endpoint.egress_authorized:
        from layout_polish.egress import (
            EgressConfirmationRequired,
            authorize_egress,
            authorized_endpoint,
            manifest_for_endpoint,
        )
        manifest = manifest_for_endpoint(
            endpoint, purpose="connectivity_test",
            project_fingerprint="no-project", counts={"requests": 1})
        decision = authorize_egress(
            manifest, explicit=allow_cloud_egress,
            confirmation_ids=egress_confirmation_ids,
            entrypoint=entrypoint, audit_log=audit_log,
            consent_store=consent_store)
        if not decision["allowed"]:
            raise EgressConfirmationRequired(manifest)
        endpoint = authorized_endpoint(endpoint, decision)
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
