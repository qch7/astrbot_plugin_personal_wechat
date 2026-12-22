"""Runtime configuration shared with the offline installer (no AstrBot imports)."""

PERSONA_PATH = "agent.config.persona.persona_id"
PLATFORM_TYPE = "native_wechat"


def enabled_platforms(config):
    """The enabled WeChat platforms in AstrBot's main configuration."""
    return [
        p
        for p in config.get("platform", [])
        if p.get("type") == PLATFORM_TYPE and p.get("enable")
    ]


def native_config(profile):
    """Return only the active native runtime's options, never a stale legacy copy."""
    if "agent" in profile:
        agent = profile["agent"]
        if not isinstance(agent, dict) or agent.get("runtime") != "astrbot":
            return None
    else:
        agent = profile.get("agent_runner")
        if not isinstance(agent, dict) or agent.get("runner_type", "local") != "local":
            return None
    config = agent.get("config")
    return config if isinstance(config, dict) else None


def base_profile(manager, origin):
    """Clone from a persistent base, never from a 4.30 message snapshot."""
    if "agent" in manager.default_conf:
        info = manager.get_conf_info(origin, follow_route=True)
        return manager.confs[info["id"]]
    return manager.get_conf(origin)


async def explicitly_bound(manager, origin):
    """Avoid replacing a 4.30 session's manually selected profile."""
    if "agent" not in manager.default_conf:
        return False
    from astrbot.core.config_bindings import BINDING_KEY

    binding = await manager.sp.session_get(origin, BINDING_KEY, {})
    return bool((binding or {}).get("profile_id"))


async def persona_overrides(origin):
    from astrbot.core.session_overrides import get_overrides

    return await get_overrides(origin)


async def set_persona_override(origin, selected):
    from astrbot.core.session_overrides import update_overrides

    await update_overrides(origin, {PERSONA_PATH: selected})
