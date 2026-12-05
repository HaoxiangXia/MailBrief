"""MailBrief VPS processing engine (v3.0: two-stage LLM briefings).

Submodules are the public surface. Package-level exports are lazy so importing
`mailbrief.bot` does not pull in lxml/pydantic/PyYAML through the package root;
the idle bot's import baseline stays small. No module writes a mail body to
disk or logs it.
"""

from __future__ import annotations

__version__ = "0.4.0"

_EXPORTS = {
    "BriefingDraft": ("mailbrief.pipeline", "BriefingDraft"),
    "BriefingRenderer": ("mailbrief.briefing", "BriefingRenderer"),
    "ConfigError": ("mailbrief.config", "ConfigError"),
    "DeliveryReceipt": ("mailbrief.pipeline", "DeliveryReceipt"),
    "DisplayItem": ("mailbrief.pipeline", "DisplayItem"),
    "LockError": ("mailbrief.lock", "LockError"),
    "Pipeline": ("mailbrief.pipeline", "Pipeline"),
    "ProcessLock": ("mailbrief.lock", "ProcessLock"),
    "RawEmail": ("mailbrief.sources.base", "RawEmail"),
    "RunStats": ("mailbrief.pipeline", "RunStats"),
    "Settings": ("mailbrief.config", "Settings"),
    "TelegramClient": ("mailbrief.telegram", "TelegramClient"),
    "TelegramError": ("mailbrief.telegram", "TelegramError"),
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(name) from exc
    from importlib import import_module

    module = import_module(module_name)
    value = getattr(module, attribute)
    globals()[name] = value
    return value
