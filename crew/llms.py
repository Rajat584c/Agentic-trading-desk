"""LLM factory: Groq, Ollama, OpenRouter or Mistral through CrewAI's native providers.

Groq and Mistral are OpenAI-compatible, so they use CrewAI's OpenAI provider with a custom
base_url (no LiteLLM needed). Override any profile from the environment, e.g.
    LLM_DECISION=groq:openai/gpt-oss-120b   LLM_ANALYST=ollama:qwen2.5:7b
"""
from __future__ import annotations

import os

import requests
from crewai import LLM
from crewai.llms.providers.openai.completion import OpenAICompletion

PROVIDER_URLS = {
    "groq": "https://api.groq.com/openai/v1",
    "mistral": "https://api.mistral.ai/v1",
}


class NonStrictOpenAICompletion(OpenAICompletion):
    """OpenAI-compatible client that omits `"strict": true` from tool definitions.

    CrewAI marks every tool as strict (an OpenAI feature). Groq and Mistral only document strict
    mode for a few models, so we send plain function schemas, which every tool-calling model accepts.
    """

    def _convert_tools_for_interference(self, tools):
        out = super()._convert_tools_for_interference(tools)
        for t in out:
            t.get("function", {}).pop("strict", None)
        return out


def ollama_url() -> str:
    return os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")


def ollama_ready(model: str) -> tuple[bool, str]:
    try:
        r = requests.get(f"{ollama_url()}/api/tags", timeout=3)
        r.raise_for_status()
        names = {m["name"] for m in r.json().get("models", [])}
        if model in names or f"{model}:latest" in names:
            return True, "ok"
        return False, f"model '{model}' not pulled (run: ollama pull {model})"
    except Exception as e:  # noqa: BLE001
        return False, f"Ollama not reachable at {ollama_url()}: {e.__class__.__name__}"


def groq_key(member_id: str | None) -> str | None:
    if member_id and os.getenv(f"GROQ_API_KEY_{member_id.upper()}"):
        return os.getenv(f"GROQ_API_KEY_{member_id.upper()}")
    return os.getenv("GROQ_API_KEY")


def resolve_profile(name: str, profile: dict) -> dict:
    env = os.getenv(f"LLM_{name.upper()}")
    if env and ":" in env:
        provider, model = env.split(":", 1)
        return {**profile, "provider": provider, "model": model}
    return dict(profile)


def make_llm(profile: dict, member_id: str | None = None):
    p, model = profile["provider"].lower(), profile["model"]
    common = {"temperature": profile.get("temperature", 0.2), "timeout": profile.get("timeout", 120)}
    if p == "ollama":
        return LLM(model=f"ollama/{model}", base_url=ollama_url(), **common)
    if p == "groq":
        key = groq_key(member_id)
        if not key:
            raise RuntimeError("GROQ_API_KEY (or GROQ_API_KEY_<member>) missing in .env")
        return NonStrictOpenAICompletion(model=model, base_url=PROVIDER_URLS["groq"], api_key=key, max_retries=3, **common)
    if p == "mistral":
        return NonStrictOpenAICompletion(model=model, base_url=PROVIDER_URLS["mistral"],
                                         api_key=os.getenv("MISTRAL_API_KEY"), **common)
    if p == "openrouter":
        return LLM(model=f"openrouter/{model}", api_key=os.getenv("OPENROUTER_API_KEY"), **common)
    if p == "openai_compatible":  # any other OpenAI-style endpoint (used by the offline test server)
        base = profile.get("base_url") or os.getenv("OPENAI_COMPAT_BASE_URL")
        return NonStrictOpenAICompletion(model=model, base_url=base, api_key=profile.get("api_key", "none"), **common)
    raise ValueError(f"Unknown LLM provider '{p}'")


def build_agent_llms(settings: dict, member_id: str) -> tuple[dict, dict, list[str]]:
    """Return ({agent_key: LLM}, {agent_key: 'provider:model'}, warnings)."""
    cfg = settings["llm"]
    profiles = {k: resolve_profile(k, v) for k, v in cfg["profiles"].items()}
    warnings, cache, llms, labels = [], {}, {}, {}
    for agent, prof_name in cfg["agents"].items():
        prof = profiles[prof_name]
        if prof["provider"] == "ollama":
            ok, why = ollama_ready(prof["model"])
            if not ok:
                fb = cfg.get("fallback_profile", "decision")
                warnings.append(f"{agent}: {why} -> using '{fb}' profile")
                prof_name, prof = fb, profiles[fb]
        if prof_name not in cache:
            cache[prof_name] = make_llm(prof, member_id)
        llms[agent] = cache[prof_name]
        labels[agent] = f"{prof['provider']}:{prof['model']}"
    return llms, labels, warnings
