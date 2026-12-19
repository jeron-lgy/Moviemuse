"""Typed dependencies supplied by the FastAPI composition root.

Store and subtitle providers remain lazy so assembling a controller never
opens a database, starts a worker or loads a model.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ..shared.subtitle_service import SubtitleService
from .postprocess_service import PostprocessService
from .subscription_service import SubscriptionService
from .system_settings import SystemSettingsService


@dataclass(frozen=True)
class ControllerServices:
    postprocess: Callable[[], PostprocessService]
    subscriptions: Callable[[], SubscriptionService]
    system_settings: Callable[[], SystemSettingsService]
    log: Callable[..., None]
    notify: Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class ComputeGateway:
    backend_url: Callable[[], str]
    status: Callable[[], dict[str, object]]
    subtitles: Callable[[], SubtitleService]
    subtitle_defaults: Callable[[], dict[str, Any]]
    post: Callable[..., dict[str, Any]]
    get: Callable[[str], dict[str, Any]]
    get_safe: Callable[[str], tuple[dict[str, Any] | None, str | None]]
    subtitle_jobs: Callable[..., dict[str, Any]]
    callback_url: Callable[[str], str]
    start_transcode: Callable[[str], None]
    create_transcode: Callable[..., dict[str, Any]]
    submit_subtitle: Callable[[str], dict[str, object]]
