"""Local web dashboard for Search Console data: ``gsc dashboard``."""

from .data import LONG_QUERY_REGEX, QUESTION_REGEX, DashboardRequest, build_dashboard

__all__ = ["LONG_QUERY_REGEX", "QUESTION_REGEX", "DashboardRequest", "build_dashboard"]
