"""Conservative, model-specific reasoning capabilities and wire parameters."""


from enum import StrEnum


class ReasoningEffort(StrEnum):
    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


# Explicit model allowlists avoid guessing capabilities for unknown models.
_MODEL_PROFILES = {
    "deepseek": {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4.1-flash", "deepseek-v4-pro"},
    "glm": {"glm-5.3", "glm-5.3-flash", "glm-5.3-flashx"},
    "qwen": {"qwen4-max"},
    "openai": {"gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-astra", "gpt-6-sol"},
}
_PROFILE_EFFORTS = {
    "deepseek": (ReasoningEffort.NONE, ReasoningEffort.LOW, ReasoningEffort.HIGH, ReasoningEffort.MAX),
    "glm": (ReasoningEffort.LOW, ReasoningEffort.HIGH, ReasoningEffort.MAX),
    "qwen": (ReasoningEffort.NONE, ReasoningEffort.LOW, ReasoningEffort.HIGH, ReasoningEffort.XHIGH),
    "openai": (ReasoningEffort.LOW, ReasoningEffort.MEDIUM, ReasoningEffort.HIGH,
               ReasoningEffort.XHIGH, ReasoningEffort.MAX),
}


def reasoning_options(model: str, compatibility: str) -> tuple[ReasoningEffort, ...]:
    model_id = model.lower()
    if compatibility == "glm":
        model_id = model_id.removeprefix("z-ai/")
    if model_id not in _MODEL_PROFILES.get(compatibility, set()):
        return ()
    return _PROFILE_EFFORTS[compatibility]


def reasoning_parameters(bot, *, responses: bool = False) -> dict:
    effort = bot.reasoning_effort
    kwargs = {}
    if effort is not None:
        kwargs.update({"reasoning": {"effort": effort}} if responses else {"reasoning_effort": effort})
    if not responses:
        if bot.compatibility in ("deepseek", "glm"):
            kwargs["extra_body"] = {"thinking": {"type": "disabled" if effort == ReasoningEffort.NONE else "enabled"}}
        elif bot.compatibility == "qwen" and effort is not None:
            kwargs["extra_body"] = {"enable_thinking": effort != ReasoningEffort.NONE}
            if effort == ReasoningEffort.NONE:
                kwargs.pop("reasoning_effort", None)
    return kwargs
