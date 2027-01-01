"""MoviePilot loads app.plugins.trialstream. Offline tests can import the reader without a host."""

if __package__.startswith("app.plugins."):
    from app.sdk.plugin import _PluginBase

    from .mp341 import Plugin as _MP341Plugin

    class TrialStream(_MP341Plugin, _PluginBase):
        """TV 单集试看，仅支持已核对的标准版 MoviePilot。"""
