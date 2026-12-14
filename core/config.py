"""Configuration loading: .env, settings.yaml, members.yaml and runtime overrides.

Precedence (lowest to highest):
    settings.yaml  ->  members.yaml[member].overrides  ->  SETTINGS_OVERRIDE_JSON env
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / "config"
RECORDS_DIR = Path(os.getenv("RECORDS_DIR", ROOT / "records"))

load_dotenv(ROOT / ".env", override=False)

# CrewAI / OpenTelemetry phone-home off by default
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")


def deep_merge(base: dict, extra: dict | None) -> dict:
    """Return a new dict where `extra` is merged recursively into `base`."""
    out = copy.deepcopy(base)
    for key, val in (extra or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


def _read_yaml(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_members() -> dict[str, dict]:
    members = _read_yaml(CONFIG_DIR / "members.yaml")
    return {str(k).upper(): v for k, v in members.items()}


def save_members(members: dict[str, dict]) -> None:
    with open(CONFIG_DIR / "members.yaml", "w", encoding="utf-8") as fh:
        yaml.safe_dump(members, fh, sort_keys=False, default_flow_style=None)


def active_experiment(member_id: str | None, settings: dict) -> str:
    """Experiment tag for a member: records/experiments/active.json wins over settings."""
    path = RECORDS_DIR / "experiments" / "active.json"
    if member_id and path.exists():
        try:
            active = json.loads(path.read_text())
            if active.get(member_id):
                return active[member_id]
        except Exception:
            pass
    return str(settings.get("experiment_id", "E1"))


def load_settings(member_id: str | None = None, extra: dict | None = None) -> dict:
    settings = _read_yaml(CONFIG_DIR / "settings.yaml")
    if member_id:
        member = load_members().get(member_id.upper(), {})
        settings = deep_merge(settings, member.get("overrides") or {})
    env_override = os.getenv("SETTINGS_OVERRIDE_JSON")
    if env_override:
        try:
            settings = deep_merge(settings, json.loads(env_override))
        except json.JSONDecodeError:
            pass
    settings = deep_merge(settings, extra)
    # environment flags beat files (used by scheduler / UI / CLI)
    if os.getenv("BROKER_MODE"):
        settings["broker"]["mode"] = os.getenv("BROKER_MODE")
    if os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes"):
        settings["execution"]["dry_run"] = True
    if os.getenv("REQUIRE_APPROVAL", "").lower() in ("1", "true", "yes"):
        settings["execution"]["require_approval"] = True
    if settings["broker"].get("paper") is not True:
        raise RuntimeError("Safety stop: broker.paper must be true. Live trading is disabled in this project.")
    settings["experiment_id"] = active_experiment(member_id, settings)
    return settings


def get_member(member_id: str) -> dict:
    member_id = member_id.upper()
    members = load_members()
    if member_id not in members:
        raise KeyError(f"Unknown member '{member_id}'. Known: {list(members)}")
    m = dict(members[member_id])
    m["id"] = member_id
    m["high_beta"] = [s.upper() for s in m.get("high_beta", [])]
    m["general"] = [s.upper() for s in m.get("general", [])]
    override = os.getenv("SYMBOLS_OVERRIDE")  # comma list from UI / CLI
    if override:
        syms = [s.strip().upper() for s in override.split(",") if s.strip()]
        m["general"] = [s for s in syms if s not in m["high_beta"]]
        m["high_beta"] = [s for s in m["high_beta"] if s in syms]
    m["symbols"] = m["high_beta"] + m["general"]
    return m


def stock_type(member: dict, symbol: str) -> str:
    return "high_beta" if symbol.upper() in member["high_beta"] else "general"


def alpaca_credentials(member_id: str) -> tuple[str | None, str | None]:
    """Keys typed in the UI (ALPACA_API_KEY/SECRET) win over the member's .env keys."""
    if os.getenv("ALPACA_API_KEY") and os.getenv("ALPACA_SECRET_KEY"):
        return os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY")
    m = load_members()[member_id.upper()]
    return os.getenv(m.get("alpaca_key_env", "")), os.getenv(m.get("alpaca_secret_env", ""))


def settings_fingerprint(settings: dict) -> dict[str, Any]:
    """Small snapshot of the knobs that matter for experiments (saved in run_manifest.json)."""
    return {
        "experiment_id": settings.get("experiment_id"),
        "weights": settings["scoring"]["weights"],
        "enabled_indicators": settings["scoring"]["enabled_indicators"],
        "thresholds": settings["scoring"]["thresholds"],
        "regime_multipliers": settings["regime"]["multipliers"],
        "risk": settings["risk"],
        "llm_profiles": settings["llm"]["profiles"],
        "llm_agents": settings["llm"]["agents"],
        "crew": settings["crew"],
        "dry_run": settings["execution"]["dry_run"],
        "require_approval": settings["execution"]["require_approval"],
        "broker_mode": settings["broker"]["mode"],
    }
