"""Desk (分析台) runtime: rules-driven lead-agent orchestration.

Public surface:
    from engine.desk import DeskService, RuleStore
"""
from .service import DeskService
from .rules import Rules, RulesInvalid, RuleStore, load_rules

__all__ = ["DeskService", "RuleStore", "Rules", "RulesInvalid", "load_rules"]
