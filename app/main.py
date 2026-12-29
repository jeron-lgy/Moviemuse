"""FastAPI entry point and service wiring for MovieMuse and the Windows Worker."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

from .controller.auth import ConsoleAuth, console_auth_required_path
from .controller.catalog import canonical_av_id, canonical_subscription_av_id, merge_av_sources
from .controller.console import ConsolePages
from .controller.dependencies import ComputeGateway, ControllerServices
from .controller.dmm_service import dmm
from .controller.integrations import IntegrationAPI
from .controller.javdb_service import javdb
from .controller.javlibrary_service import javlibrary
from .controller.jellyfin.integration import JellyfinIntegration, JellyfinIntegrationRequest
from .controller.jellyfin.library import find_jellyfin_match, refresh_jellyfin_library
from .controller.jellyfin.repair import JellyfinRepair
from .controller.lifecycle import ApplicationLifecycle
from .controller.messaging.api import NotificationAPI
from .controller.messaging.commands import WeChatCommands
from .controller.messaging.delivery import NotificationDelivery
from .controller.messaging.log_events import LogEvents
from .controller.messaging.wechat_client import WeChatClient
from .controller.metadata.assets import MetadataAssets, public_metadata_item
from .controller.metadata.cache import MetadataCache
from .controller.metadata.details import MetadataDetails
from .controller.metadata.javlibrary import JavLibraryCatalog, javlibrary_urls_for_maker
from .controller.metadata.listings import MakerListings, prioritize_dmm_maker_labels, sort_maker_listing_items
from .controller.metadata.maintenance import CacheMaintenance
from .controller.metadata.rankings import DmmRankings
from .controller.metadata.search import CatalogSearch
from .controller.metadata.sources import JAVLIBRARY_MAKER_URLS
from .controller.moves import register_move_routes
from .controller.mteam_service import search_mteam
from .controller.network import NetworkSettings
from .controller.postprocess_service import PostprocessService
from .controller.postprocessing.activation import MediaActivation
from .controller.postprocessing.api import PostprocessAPI
from .controller.postprocessing.dispatch import TaskDispatch
from .controller.postprocessing.downloads import (
    DownloadMonitor,
    infer_external_qb_av_id,
    local_postprocess_file_ready,
    pick_main_video_file,
)
from .controller.postprocessing.media import (
    MediaProducts,
    build_postprocess_output_path,
    prepare_remote_output_path,
)
from .controller.postprocessing.qbittorrent import TorrentClient, ensure_qb_torrent_labels
from .controller.postprocessing.queue import (
    DISPATCHING_POSTPROCESS_STATUS,
    RUNNABLE_POSTPROCESS_STATUSES,
    TaskQueue,
    effective_postprocess_worker_limit,
)
from .controller.postprocessing.recovery import TaskRecovery
from .controller.postprocessing.task_center import TaskCenter
from .controller.postprocessing.validation import MediaValidation
from .controller.scan import register_scan_routes
from .controller.subscription_service import SubscriptionService
from .controller.subscription_status import subscription_display_status, subscription_is_in_library
from .controller.subscriptions.acquisition import SubscriptionAcquisition
from .controller.subscriptions.api import SubscriptionAPI
from .controller.subscriptions.identities import ActorIdentities
from .controller.subscriptions.library import SubscriptionLibrary
from .controller.subscriptions.metadata import SubscriptionMetadata
from .controller.subscriptions.polling import SubscriptionPolling
from .controller.subscriptions.schedule import SubscriptionSchedule
from .controller.subscriptions import resident
from .controller.subscriptions.standard_queue import StandardQueue
from .controller.media_library import MediaLibrary
from .controller.subscriptions.selection import SubscriptionSelection
from .controller.subscriptions.wash import (
    WashRequests,
    complete_wash_if_jellyfin_ready,
    complete_wash_replacement,
)
from .controller.subtitle_cache import (
    load_subtitle_jobs_cache,
    save_subtitle_jobs_cache,
    subtitle_job_from_result,
    upsert_subtitle_job_cache,
)
from .controller.subtitles import remote
from .controller.subtitles.batches import SubtitleBatches
from .controller.subtitles.compare import TranslationComparison
from .controller.subtitles.config import (
    remote_compute_settings_payload,
    save_console_compute_config,
    sync_remote_compute_settings,
)
from .controller.subtitles.jobs import SubtitleJobs
from .controller.subtitles.remote import (
    backend_url,
    remote_get,
    remote_get_safe,
    remote_post_json,
    require_remote_callback_url,
)
from .controller.subtitles.settings import SubtitleSettingsAPI
from .controller.subtitles.status import SubtitleStatus
from .controller.subtitles.submission import SubtitleSubmission
from .controller.system_settings import SystemSettingsService
from .controller.torrents import mteam_filter_audit
from .controller.ui import (
    FRONTEND_DIST,
    register_dashboard_pages,
    register_home_pages,
    register_log_pages,
    register_notification_pages,
    register_subscription_pages,
    register_task_pages,
)
from .controller.worker_connection import register_connection_routes, worker_discovery_network
from .controller.worker_results import apply_local_result
from .shared import transcode
from .shared.compute_api import register_compute_routes
from .shared.compute_settings import ComputeConfig, SECRET_PLACEHOLDER, restore_secret_placeholders
from .shared.ffmpeg import (
    copy_transcode_output_timestamps,
    probe_video_duration,
    run_ffprobe,
    transcode_ffmpeg_command,
)
from .shared.log_service import AppLogService
from .shared.metrics import cpu_usage_from_system_times, gpu_summary
from .shared.runtime import BASE_DIR, WINDOWS_CREATE_NO_WINDOW, compute_node_only, settings
from .shared.subtitle_runtime import SubtitleRuntime
from .shared.transcode import transcode_jobs, transcode_jobs_lock, transcode_jobs_payload
from .worker.api import register_worker_routes
from .worker.runtime import apply_worker_limits, require_worker_compute_enabled, worker_runtime_control
from .worker.status import build_activity_items, build_node_status
from .worker.ui import WORKER_UI_DIST, register_worker_ui


# Providers stay lazy. Importing the app must not start polling or load a model.
subscription_service: SubscriptionService | None = None
_subscription_init_lock = threading.Lock()
postprocess_service: PostprocessService | None = None
system_settings_service: SystemSettingsService | None = None
app_log_service: AppLogService | None = None
subscription_poll_stop = threading.Event()
subtitle_runtime = SubtitleRuntime()
get_subtitle_service = subtitle_runtime.get_subtitle_service


def get_subscription_service() -> SubscriptionService:
    global subscription_service
    # All requests must share the same in-memory subscription state and write lock.
    with _subscription_init_lock:
        if subscription_service is None:
            _, _, data_dir = settings()
            subscription_service = SubscriptionService(data_dir)
        return subscription_service


def get_postprocess_service() -> PostprocessService:
    global postprocess_service
    if postprocess_service is None:
        _, _, data_dir = settings()
        postprocess_service = PostprocessService(data_dir)
    return postprocess_service


def get_system_settings_service() -> SystemSettingsService:
    global system_settings_service
    if system_settings_service is None:
        _, _, data_dir = settings()
        system_settings_service = SystemSettingsService(data_dir)
    return system_settings_service


def get_app_log_service() -> AppLogService:
    global app_log_service
    if app_log_service is None:
        _, _, data_dir = settings()
        app_log_service = AppLogService(data_dir)
    return app_log_service


def normalize_worker_compute_payload(payload: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    return apply_worker_limits(payload, current, gpu_summary())


def local_node_status() -> dict[str, object]:
    return build_node_status(get_subtitle_service())


def worker_activity_items() -> list[dict[str, Any]]:
    return build_activity_items(get_subtitle_service().list_jobs(limit=200), transcode_jobs_payload())


def create_transcode_job(payload: dict[str, Any], *, start: bool = True) -> dict[str, Any]:
    return transcode.create_transcode_job(payload, start=start, on_local_result=handle_local_transcode_result)


def start_transcode_job(job_id: str) -> None:
    transcode.start_transcode_job(job_id, handle_local_transcode_result)


def handle_local_transcode_result(task_id: str, callback_payload: dict[str, Any]) -> None:
    if compute_node_only():
        # Standalone Worker requests without a callback stay in its job inventory.
        return
    apply_local_result(get_postprocess_service(), task_id, callback_payload, validate_and_activate_postprocess_task)


# Log events can send notifications. Notification delivery also writes to the same log.
log_events = LogEvents(
    logs=lambda: get_app_log_service(),
    notify=lambda *args, **kwargs: send_notification_event(*args, **kwargs),
)
app_log = log_events.app_log
controller_services = ControllerServices(
    postprocess=lambda: get_postprocess_service(),
    subscriptions=lambda: get_subscription_service(),
    system_settings=lambda: get_system_settings_service(),
    log=app_log,
    notify=lambda *args, **kwargs: send_notification_event(*args, **kwargs),
)
delivery = NotificationDelivery(services=controller_services)
network = NetworkSettings(services=controller_services)
send_notification_event = delivery.send_notification_event
javdb.set_logger(app_log)
dmm.set_logger(app_log)
javlibrary.set_logger(app_log)


# Compute and subtitle services.
compute_config = ComputeConfig(
    normalize_worker_compute_payload=normalize_worker_compute_payload,
    subtitle_runtime=subtitle_runtime,
)
submission = SubtitleSubmission(subtitle_runtime=subtitle_runtime)
subtitle_status = SubtitleStatus(
    local_node_status=lambda: local_node_status(),
    submission=submission,
    subtitle_runtime=subtitle_runtime,
)
subtitle_jobs = SubtitleJobs(subtitle_runtime=subtitle_runtime, submission=submission)
subtitle_settings = SubtitleSettingsAPI(
    compute_config=compute_config,
    subtitle_status=subtitle_status,
    subtitle_runtime=subtitle_runtime,
)
comparison = TranslationComparison(subtitle_runtime=subtitle_runtime)
batches = SubtitleBatches(submission=submission, subtitle_runtime=subtitle_runtime)
subtitle_backend_status = subtitle_status.subtitle_backend_status
current_subtitle_job_defaults = submission.current_subtitle_job_defaults
subtitle_jobs_payload_from_remote_or_cache = submission.subtitle_jobs_payload_from_remote_or_cache
submit_subtitle_job_for_path = submission.submit_subtitle_job_for_path
compute_gateway = ComputeGateway(
    backend_url=lambda: backend_url(),
    status=lambda: subtitle_backend_status(),
    subtitles=lambda: get_subtitle_service(),
    subtitle_defaults=lambda: current_subtitle_job_defaults(),
    post=lambda *args, **kwargs: remote_post_json(*args, **kwargs),
    get=lambda path: remote_get(path),
    get_safe=lambda path: remote_get_safe(path),
    subtitle_jobs=lambda *args, **kwargs: subtitle_jobs_payload_from_remote_or_cache(*args, **kwargs),
    callback_url=require_remote_callback_url,
    start_transcode=start_transcode_job,
    create_transcode=lambda *args, **kwargs: create_transcode_job(*args, **kwargs),
    submit_subtitle=lambda path: submit_subtitle_job_for_path(path),
)


# Catalog data used for subscriptions and scheduled refreshes.
metadata_cache = MetadataCache(services=controller_services)
cache_get = metadata_cache.cache_get
cache_set = metadata_cache.cache_set
actor_identities = ActorIdentities(
    services=controller_services,
    cache_get=lambda *args, **kwargs: cache_get(*args, **kwargs),
    cache_set=lambda *args, **kwargs: cache_set(*args, **kwargs),
)
metadata_assets = MetadataAssets(metadata_cache=metadata_cache, services=controller_services)
details = MetadataDetails(
    services=controller_services,
    metadata_assets=metadata_assets,
    metadata_cache=metadata_cache,
)
library_catalog = JavLibraryCatalog(metadata_cache=metadata_cache, services=controller_services)
listings = MakerListings(
    metadata_cache=metadata_cache,
    services=controller_services,
    details=details,
    filter_avs_by_actor_limit=lambda *args, **kwargs: filter_avs_by_actor_limit(*args, **kwargs),
    library_catalog=library_catalog,
)
catalog_search = CatalogSearch(
    actor_identities=actor_identities,
    details=details,
    services=controller_services,
    filter_avs_by_actor_limit=lambda *args, **kwargs: filter_avs_by_actor_limit(*args, **kwargs),
    metadata_cache=metadata_cache,
    library_catalog=library_catalog,
)
rankings = DmmRankings(
    filter_avs_by_actor_limit=lambda *args, **kwargs: filter_avs_by_actor_limit(*args, **kwargs),
    metadata_assets=metadata_assets,
    metadata_cache=metadata_cache,
    services=controller_services,
    details=details,
)
maintenance = CacheMaintenance(
    services=controller_services,
    listings=listings,
    metadata_assets=metadata_assets,
    rankings=rankings,
)


# Subscriptions, downloads and postprocessing.
subscription_metadata = SubscriptionMetadata(
    services=controller_services,
    actor_identities=actor_identities,
    cached_actress_identity=catalog_search.cached_actress_identity,
    cached_actress_profile=catalog_search.cached_actress_profile,
    cached_detail_for_url=details.cached_detail_for_url,
    cached_dmm_ranking=rankings.cached_dmm_ranking,
    cached_listing=listings.cached_listing,
    freeze_released_asset_cache=maintenance.freeze_released_asset_cache,
    javdb_source_enabled=details.javdb_source_enabled,
    maintain_asset_cache=maintenance.maintain_asset_cache,
    subscription_avs_for_actress=catalog_search.subscription_avs_for_actress,
)

subscription_library = SubscriptionLibrary(
    services=controller_services,
    find_jellyfin_match=lambda *args, **kwargs: find_jellyfin_match(*args, **kwargs),
)

subscription_selection = SubscriptionSelection(
    services=controller_services,
    configured_max_coactors=details.configured_max_coactors,
    hydrate_av_with_cached_summary=details.hydrate_av_with_cached_summary,
    prepare_subscription_av_payload=catalog_search.prepare_subscription_av_payload,
    public_metadata_item=public_metadata_item,
    resolve_av_actors_for_limit=details.resolve_av_actors_for_limit,
)

wash_requests = WashRequests(
    services=controller_services,
    subscription_library=subscription_library,
    compute=compute_gateway,
)

torrent_client = TorrentClient(
    services=controller_services,
)

acquisition = SubscriptionAcquisition(
    services=controller_services,
    search_mteam=lambda *args, **kwargs: search_mteam(*args, **kwargs),
    subscription_library=subscription_library,
    subscription_selection=subscription_selection,
    torrent_client=torrent_client,
    wash_requests=wash_requests,
)

subscription_polling = SubscriptionPolling(
    services=controller_services,
    acquisition=acquisition,
    actor_identities=actor_identities,
    configured_max_coactors=details.configured_max_coactors,
    download_av_from_mteam=lambda *args, **kwargs: download_av_from_mteam(*args, **kwargs),
    prepare_subscription_av_payload=catalog_search.prepare_subscription_av_payload,
    resolve_av_actors_for_limit=details.resolve_av_actors_for_limit,
    subscribed_avs_with_global_filter=lambda *args, **kwargs: subscribed_avs_with_global_filter(*args, **kwargs),
    subscription_avs_for_actress=catalog_search.subscription_avs_for_actress,
    subscription_library=subscription_library,
    subscription_metadata=subscription_metadata,
    subscription_selection=subscription_selection,
    wash_requests=wash_requests,
)

media_products = MediaProducts(
    services=controller_services,
)

media_validation = MediaValidation(
    probe_video_duration=lambda path: probe_video_duration(path),
    run_ffprobe=lambda path: run_ffprobe(path),
)

task_dispatch = TaskDispatch(
    services=controller_services,
    compute=compute_gateway,
    media_products=media_products,
    validate_and_activate_postprocess_task=lambda *args, **kwargs: validate_and_activate_postprocess_task(*args, **kwargs),
    start_queued_recognition=lambda task: postprocess_api.retry_completed_postprocess_subtitle(
        task, recognition=True, queued=True,
    ),
)

downloads = DownloadMonitor(
    services=controller_services,
    task_dispatch=task_dispatch,
    torrent_client=torrent_client,
)

media_activation = MediaActivation(
    services=controller_services,
    media_products=media_products,
    refresh_jellyfin_library=refresh_jellyfin_library,
    subscription_library=subscription_library,
    task_dispatch=task_dispatch,
    validate_subtitle_output=lambda *args, **kwargs: validate_subtitle_output(*args, **kwargs),
    validate_video_output=lambda *args, **kwargs: validate_video_output(*args, **kwargs),
)

task_queue = TaskQueue(
    services=controller_services,
    compute=compute_gateway,
    active_postprocess_worker_count=lambda: active_postprocess_worker_count(),
    dispatch_postprocess_task=lambda task: dispatch_postprocess_task(task),
    recover_finished_worker_jobs=lambda worker_status: recover_finished_worker_jobs(worker_status),
    recover_missing_worker_jobs=lambda worker_status: recover_missing_worker_jobs(worker_status),
)

task_recovery = TaskRecovery(
    services=controller_services,
    compute=compute_gateway,
    downloads=downloads,
    media_activation=media_activation,
    subscription_library=subscription_library,
    task_queue=task_queue,
    validate_and_activate_postprocess_task=lambda *args, **kwargs: validate_and_activate_postprocess_task(*args, **kwargs),
    wash_requests=wash_requests,
)

subscription_schedule = SubscriptionSchedule(
    services=controller_services,
    maintain_asset_cache=maintenance.maintain_asset_cache,
    refresh_dmm_rankings=maintenance.refresh_dmm_rankings,
    refresh_pinned_makers=maintenance.refresh_pinned_makers,
    subscription_poll_stop=subscription_poll_stop,
    subscription_polling=subscription_polling,
    task_recovery=task_recovery,
)

task_center = TaskCenter(
    services=controller_services,
    compute=compute_gateway,
)

postprocess_api = PostprocessAPI(
    services=controller_services,
    compute=compute_gateway,
    api_run_postprocess_task=lambda task_id: api_run_postprocess_task(task_id),
    download_av_from_mteam=lambda *args, **kwargs: download_av_from_mteam(*args, **kwargs),
    subscription_library=subscription_library,
    task_queue=task_queue,
    validate_and_activate_postprocess_task=lambda *args, **kwargs: validate_and_activate_postprocess_task(*args, **kwargs),
    wash_requests=wash_requests,
)

subscription_api = SubscriptionAPI(
    services=controller_services,
    torrent_client=torrent_client,
    actor_identities=actor_identities,
    cached_actress_profile=catalog_search.cached_actress_profile,
    cached_subscription_search=catalog_search.cached_subscription_search,
    download_av_from_mteam=lambda *args, **kwargs: download_av_from_mteam(*args, **kwargs),
    javdb_source_enabled=details.javdb_source_enabled,
    prepare_subscription_av_payload=catalog_search.prepare_subscription_av_payload,
    search_mteam=lambda *args, **kwargs: search_mteam(*args, **kwargs),
    subscribed_avs_with_global_filter=lambda *args, **kwargs: subscribed_avs_with_global_filter(*args, **kwargs),
    subscription_avs_for_actress=catalog_search.subscription_avs_for_actress,
    subscription_polling=subscription_polling,
    subscription_schedule=subscription_schedule,
    subscription_selection=subscription_selection,
    wash_requests=wash_requests,
)


# Public helpers used by the remaining console endpoints and local integrations.
remember_actor_identity = actor_identities.remember_actor_identity
cached_actor_identity = actor_identities.cached_actor_identity
actor_limit_verification = subscription_selection.actor_limit_verification
filter_avs_by_actor_limit = subscription_selection.filter_avs_by_actor_limit
subscribed_avs_with_global_filter = subscription_selection.subscribed_avs_with_global_filter
subscribe_latest_for_actress = subscription_polling.subscribe_latest_for_actress
reconcile_local_subscription_states = subscription_polling.reconcile_local_subscription_states
download_pending_subscriptions = subscription_polling.download_pending_subscriptions
subscription_poll_loop = subscription_schedule.subscription_poll_loop
apply_jellyfin_status = subscription_library.apply_jellyfin_status
refresh_subscription_library_status = subscription_library.refresh_subscription_library_status
ensure_wash_postprocess_task = wash_requests.ensure_wash_postprocess_task
create_subscription_postprocess_task = wash_requests.create_subscription_postprocess_task
sync_subscription_task_state = subscription_library.sync_subscription_task_state
bind_qb_to_postprocess_task = acquisition.bind_qb_to_postprocess_task
postprocess_qb_config = acquisition.postprocess_qb_config
download_av_from_mteam = acquisition.download_av_from_mteam
add_torrent_to_qbittorrent = torrent_client.add_torrent_to_qbittorrent
ensure_qb_category = torrent_client.ensure_qb_category
poll_qb_postprocess_once = downloads.poll_qb_postprocess_once
refresh_qb_torrent_status = downloads.refresh_qb_torrent_status
with_qbittorrent_client = torrent_client.with_qbittorrent_client
qb_protection_check = downloads.qb_protection_check
avoid_output_conflict = media_products.avoid_output_conflict
output_path_conflicts = media_products.output_path_conflicts
dispatch_postprocess_task = task_dispatch.dispatch_postprocess_task
validate_video_output = media_validation.validate_video_output
validate_subtitle_output = media_validation.validate_subtitle_output
validate_and_activate_postprocess_task = media_activation.validate_and_activate_postprocess_task
finish_postprocess_subtitle_repair = media_activation.finish_postprocess_subtitle_repair
sync_completed_wash_postprocess_tasks = wash_requests.sync_completed_wash_postprocess_tasks
refresh_worker_queue_readiness = task_recovery.refresh_worker_queue_readiness
poll_postprocess_once = task_recovery.poll_postprocess_once
api_task_center = task_center.api_task_center
api_postprocess_tasks = postprocess_api.api_postprocess_tasks
api_run_postprocess_task = task_queue.api_run_postprocess_task
api_retry_postprocess_task = postprocess_api.api_retry_postprocess_task
recover_finished_worker_jobs = task_recovery.recover_finished_worker_jobs
recover_missing_worker_jobs = task_recovery.recover_missing_worker_jobs
active_postprocess_worker_count = task_recovery.active_postprocess_worker_count
run_selected_postprocess_tasks = task_queue.run_selected_postprocess_tasks
run_postprocess_queue = task_queue.run_postprocess_queue
api_subscribe_av = subscription_api.api_subscribe_av
enriched_actress_payload = subscription_metadata.enriched_actress_payload
api_subscribe_actress = subscription_api.api_subscribe_actress


# Integration endpoints and application lifecycle.
jellyfin = JellyfinIntegration(
    services=controller_services,
    media_products=media_products,
    compute=compute_gateway,
)
repair = JellyfinRepair(services=controller_services, jellyfin=jellyfin)
integrations = IntegrationAPI(
    services=controller_services,
    torrent_client=torrent_client,
    logs=lambda: get_app_log_service(),
)
wechat_client = WeChatClient(services=controller_services)
commands = WeChatCommands(
    services=controller_services,
    torrent_client=torrent_client,
    catalog_search=catalog_search,
    subscription_selection=subscription_selection,
    subscription_library=subscription_library,
    acquisition=acquisition,
    subscription_polling=subscription_polling,
    subscription_metadata=subscription_metadata,
)
notification_api = NotificationAPI(
    services=controller_services,
    delivery=delivery,
    wechat_client=wechat_client,
    commands=commands,
)
auth = ConsoleAuth(services=controller_services)
console = ConsolePages(services=controller_services, logs=lambda: get_app_log_service())
standard_queue = (
    StandardQueue(controller_services, torrent_client, task_recovery.compute, api_run_postprocess_task,
                  download_av_from_mteam, subscription_schedule, search=acquisition.search_mteam)
    if resident.production() else None
)
lifecycle = ApplicationLifecycle(
    network=network,
    compute_config=compute_config,
    subtitle_runtime=subtitle_runtime,
    stop_event=subscription_poll_stop,
    poll=(lambda: standard_queue.serve(task_recovery, subscription_poll_stop))
    if standard_queue else (lambda: subscription_poll_loop()),
    catalog_poll=subscription_schedule.catalog_poll_loop,
    services=controller_services,
)


# Local Python entry points retained for existing integrations.
api_delete_subtitle_job = subtitle_jobs.api_delete_subtitle_job
api_list_subtitle_jobs = subtitle_jobs.api_list_subtitle_jobs
api_subtitle_node_status = subtitle_status.api_subtitle_node_status
cached_listing = listings.cached_listing
fetch_listing_sources = listings.fetch_listing_sources
fetch_subscription_search = catalog_search.fetch_subscription_search
javlibrary_actor_star_id = library_catalog.javlibrary_actor_star_id
javlibrary_maker_avs = library_catalog.javlibrary_maker_avs
jellyfin_actor_refresh_candidates = repair.jellyfin_actor_refresh_candidates
nfo_actor_repair_candidates = repair.nfo_actor_repair_candidates
notify_from_app_log = log_events.notify_from_app_log
refresh_active_translation_settings = subtitle_runtime.refresh_active_translation_settings
remember_maker_identity = listings.remember_maker_identity
resolve_jellyfin_media = jellyfin.resolve_jellyfin_media
submit_jellyfin_transcode_job = jellyfin.submit_jellyfin_transcode_job
test_subtitle_backend = subtitle_settings.test_subtitle_backend


def create_app() -> FastAPI:
    """Register the shared compute API and only the selected role's management routes."""
    worker = compute_node_only()
    application = FastAPI(title="MovieMuse Worker" if worker else "MovieMuse", lifespan=lifecycle.lifespan)
    application.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    register_home_pages(application)
    register_dashboard_pages(application)
    subtitle_status.register_node(application)
    comparison.register_routes(application)
    register_compute_routes(
        application,
        get_subtitle_service=get_subtitle_service,
        save_local_compute_settings=compute_config.save_local_compute_settings,
        update_transcode_settings=lambda payload: get_postprocess_service().update_settings(payload),
        create_transcode_job=create_transcode_job,
        require_worker_compute_enabled=require_worker_compute_enabled,
        enabled_section=worker_runtime_control.enabled_section,
    )
    subtitle_jobs.register_routes(application, require_worker_compute_enabled)
    if worker:
        if WORKER_UI_DIST.exists():
            application.mount("/worker-assets", StaticFiles(directory=WORKER_UI_DIST), name="worker-assets")
        register_worker_ui(application)
        register_worker_routes(application, get_subtitle_service)
        return application

    if FRONTEND_DIST.exists():
        application.mount("/assets", StaticFiles(directory=FRONTEND_DIST), name="frontend-assets")
    application.middleware("http")(auth.console_auth_middleware)
    @application.get("/api/system/build")
    def controller_build():
        return {"version": os.getenv("MOVIEMUSE_BUILD_VERSION", "dev"),
                "revision": os.getenv("MOVIEMUSE_REVISION", "local"),
                "standard": resident.enabled(), "production": bool(standard_queue)}

    console.register_dashboard(application)
    library = MediaLibrary(controller_services)
    library.register(application, standard_queue, batches.submit_paths)
    lifecycle.recovery_poll = lambda: library.recoveries.run(subscription_poll_stop, standard_queue)
    register_scan_routes(
        application,
        completed_tasks=lambda: controller_services.postprocess().list_tasks(limit=None),
        get_system_settings_service=lambda: get_system_settings_service(),
        app_log=lambda *args: app_log(*args),
        send_notification_event=lambda *args: send_notification_event(*args),
    )
    batches.register_scan(application)
    subtitle_settings.register_pages(application)
    register_connection_routes(
        application,
        save_console_compute_config=save_console_compute_config,
        subtitle_backend_status=subtitle_backend_status,
        sync_remote_compute_settings=sync_remote_compute_settings,
    )
    subtitle_settings.register_settings(application)
    subtitle_settings.register_connection_test(application)
    batches.register_routes(application)
    register_move_routes(application)
    subtitle_status.register_backend(application)
    console.register_media_routes(application)
    register_subscription_pages(application)
    application.add_api_route("/api/task-center", task_center.api_task_center, methods=["GET"])
    application.add_api_route("/api/task-center/decision", task_center.api_task_decision, methods=["POST"])
    register_task_pages(application)
    postprocess_api.register_routes(application)
    register_log_pages(application)
    register_notification_pages(application)
    notification_api.register_routes(application)
    subscription_api.register_routes(application, subscription_metadata)
    if standard_queue:
        standard_queue.maintenance.register(application)
    auth.register_routes(application)
    network.register_routes(application)
    repair.register_routes(application)
    jellyfin.register_routes(application)
    integrations.register_routes(application)
    metadata_assets.register_routes(application)
    return application


app = create_app()
