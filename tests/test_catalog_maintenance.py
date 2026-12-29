"""Standard migration, calendar and stale-cache regressions. No real providers."""
import json
import os
import threading
import unittest
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from app.controller.subscriptions import schedule
from app.controller.metadata import javlibrary, rankings
from app.controller.dmm_service import DMMService


class CatalogMaintenance(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(root), MEDIA_DIRS=str(root / "media"),
                                     TRASH_DIR=str(root / "trash"), MOVIEMUSE_STANDARD="1",
                                     MOVIEMUSE_SAFE_MODE="0", MOVIEMUSE_ACCEPTANCE="0",
                                     MOVIEMUSE_SUBSCRIPTION_PREVIEW="0", COMPUTE_NODE_ONLY="0",
                                     MOVIEMUSE_INSTANCE_ID="unit"))
        from app import main
        self.main = main
        for name in ("subscription_service", "app_log_service", "system_settings_service"):
            self.enterContext(patch.object(main, name, None))
        self.enterContext(patch.object(main.details, "remember_av_summaries"))
        self.service = main.get_subscription_service()
        self.service.update_settings({"poll_enabled": False})
        self.jobs = replace(main.subscription_schedule, subscription_poll_stop=threading.Event(),
                            refresh_pinned_makers=Mock(return_value={"errors": []}),
                            refresh_dmm_rankings=Mock(return_value={"errors": []}),
                            maintain_asset_cache=Mock(return_value={"errors": []}),
                            subscription_polling=Mock())
        self.url = "https://javdb.com/makers/UNIT"
        self.maker = main.listings
        self.rows = [{"id": f"TEST-{i:03}", "title": f"Test {i}"} for i in range(1, 61)]

    def ticks(self, minutes):
        stop = self.jobs.subscription_poll_stop
        stop.clear()
        remaining = iter(range(len(minutes)-1))
        with patch.object(schedule, "local_now", side_effect=minutes), patch.object(
                stop, "wait", side_effect=lambda _: stop.set() if next(remaining, None) is None else None):
            self.jobs.catalog_poll_loop()

    def test_production_caches_do_not_enable_legacy_downloader(self):
        self.service.update_settings({k: "0 6 * * *" for k in
            ("actress_cron", "av_cron", "wash_cron", "maker_cron", "ranking_cron", "asset_cron")})
        self.ticks([datetime(2026, 1, 1, 6)]*2)
        for job in (self.jobs.refresh_pinned_makers, self.jobs.refresh_dmm_rankings, self.jobs.maintain_asset_cache):
            job.assert_called_once_with()
        self.assertEqual(self.jobs.subscription_polling.mock_calls, [])
        visible = {r["id"]: r for r in self.jobs.subscription_tasks_payload()}
        self.assertEqual(visible.keys(), schedule.CATALOG_TASKS)
        self.assertFalse(visible["actress_poll"]["enabled"])
        self.assertTrue(visible["maker_refresh"]["success_at"])
        self.assertFalse(self.service.get_settings()["poll_enabled"])

    def test_schedule_previews_use_controller_time_and_exclude_paused_tasks(self):
        now = datetime(2026, 12, 29, 9, 22, 37, tzinfo=timezone(timedelta(hours=8)))
        with patch.object(schedule, "local_now", return_value=now):
            rows = {row["id"]: row for row in self.jobs.subscription_tasks_payload()}
        self.assertEqual(rows["maker_refresh"]["next_run_at"], datetime(2026, 12, 29, 4, tzinfo=timezone.utc).timestamp())
        self.assertEqual(rows["maker_refresh"]["timezone"], "UTC+08:00")
        self.assertIsNone(rows["actress_poll"]["next_run_at"])
        for row in rows.values():
            if row["enabled"]:
                due = datetime.fromtimestamp(row["next_run_at"], now.tzinfo)
                self.assertGreater(due, now)
                self.assertTrue(self.jobs.cron_matches(row["cron"], due))
        self.assertIsNone(self.jobs.next_run("0 0 31 2 *", now))
        self.assertEqual(self.jobs.next_run("22,33 9 * * 1", now), now.replace(minute=33, second=0))

    def test_independent_opt_in_and_acceptance_gate(self):
        self.service.update_settings(dict(actress_poll_enabled=True, maker_refresh_enabled=False))
        self.assertTrue(schedule.scheduled("actress_poll", self.service.get_settings()))
        self.assertFalse(schedule.scheduled("maker_refresh", self.service.get_settings()))
        for mode in ("MOVIEMUSE_SAFE_MODE", "MOVIEMUSE_ACCEPTANCE"):
            with patch.dict(os.environ, {mode: "1"}):
                self.assertFalse(any(schedule.scheduled(key, self.service.get_settings()) for key in schedule.CATALOG_TASKS))
        self.assertTrue(schedule.scheduled("ranking_refresh", self.service.get_settings()))
        self.assertFalse(schedule.scheduled("wash_download", {"poll_enabled": True}))

    def test_only_latest_cache_window_is_recovered_after_a_gap(self):
        self.service.update_settings(dict(actress_poll_enabled=True))
        self.ticks([datetime(2026, 1, 1, 17, 59), datetime(2026, 1, 2, 0, 4)])
        self.jobs.refresh_pinned_makers.assert_called_once_with()
        self.assertFalse(self.jobs.subscription_polling.mock_calls)
        self.assertEqual(self.service.get_settings()["last_maker_poll_minute"], "2026-01-02 00:00")

    def test_failed_job_does_not_hide_last_success(self):
        self.jobs.run_subscription_task("maker_refresh")
        at = self.service.get_settings()["last_maker_poll_at"]
        self.jobs.refresh_pinned_makers.return_value = {"errors": ["partial"]}
        self.jobs.run_subscription_task("maker_refresh")
        self.assertEqual(self.service.get_settings()["last_task_results"]["maker_refresh"]["success_at"], at)

    def test_expand_short_first_page_and_preserve_large_cache_on_refresh(self):
        with patch.object(self.maker, "fetch_listing_sources", side_effect=[self.rows[:15], self.rows, self.rows[:12]]) as fetch:
            self.assertEqual(len(self.maker.cached_listing(self.url, 15)), 15)
            self.assertEqual(len(self.maker.cached_listing(self.url, 29)), 29)
            self.assertEqual(len(self.maker.cached_listing(self.url, 15, force_refresh=True)), 15)
            self.assertEqual(len(self.maker.cached_listing(self.url, 60)), 60)
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(fetch.call_args_list[1].args[2], 60)

    def expire(self):
        with self.service._connect() as db:
            db.execute("UPDATE subscription_metadata_cache SET expires_at=1")

    def test_show_stale_before_revalidate_and_preserve_on_empty_response(self):
        with patch.object(self.maker, "fetch_listing_sources", return_value=self.rows):
            self.maker.cached_listing(self.url, 60, force_refresh=True)
        self.expire()
        old, info = {}, {}
        with patch.object(self.maker, "fetch_listing_sources", return_value=[]) as fetch:
            self.assertEqual(len(self.maker.cached_listing(self.url, 15, prefer_cache=True, info=old)), 15)
            fetch.assert_not_called()
            self.assertTrue(old["refresh"])
            self.assertEqual(len(self.maker.cached_listing(self.url, 15, info=info)), 15)
            self.assertTrue(info["failed"])
            self.assertTrue(info["stale"])
            self.assertFalse(info["refresh"])

    def test_three_ranking_keys_and_failed_revalidation(self):
        ranking = self.main.rankings.cached_dmm_ranking
        with patch.object(rankings.dmm, "get_ranking") as provider:
            for kind, term in [("actress","monthly"), ("movie","monthly"), ("movie","week")]:
                provider.return_value = dict(kind=kind, term=term, items=self.rows, fetched_at=41)
                self.assertFalse(ranking(kind, term)["cached"])
                self.assertTrue(ranking(kind, term)["cached"])
            self.assertEqual(provider.call_count, 3)
            self.expire()
            self.assertTrue(ranking("movie","week",prefer_cache=True)["refresh"])
            provider.return_value = {"items": []}
            self.assertTrue(ranking("movie","week")["failed"])
            provider.side_effect = OSError("offline")
            self.assertEqual(ranking("movie","week",force_refresh=True)["fetched_at"], 41)
            self.assertEqual(provider.call_count, 5)

    def test_empty_primary_source_falls_back_to_known_records(self):
        with patch.object(javlibrary, "javlibrary_urls_for_maker", return_value=[self.url]), \
                patch.object(javlibrary, "javlibrary_get_listing_avs", side_effect=[self.rows[:4], []]):
            read = self.main.library_catalog.javlibrary_maker_avs
            self.assertEqual(len(read("Unit", 20)), 4)
            self.expire()
            info = {}
            self.assertEqual(len(read("Unit", 20, report=info)), 4)
            self.assertEqual(info["javlibrary_status"], "stale")

    def test_standard_migration_replays_48_hours_without_enabling_download_or_actress_poll(self):
        # Old SQLite settings did not carry the four independent switches.
        settings = self.service.get_settings()
        self.assertTrue(all(key + "_enabled" not in settings for key in schedule.CATALOG_TASKS))
        self.assertFalse(settings["poll_enabled"])
        start = datetime(2028, 1, 1, 0, 0)
        self.ticks([start + timedelta(minutes=i) for i in range(48 * 60)])
        self.assertEqual([job.call_count for job in (self.jobs.refresh_pinned_makers,
                         self.jobs.refresh_dmm_rankings, self.jobs.maintain_asset_cache)], [8, 1, 2])
        self.assertEqual(self.jobs.subscription_polling.mock_calls, [])
        self.assertEqual(self.service.get_settings()["pinned_makers"], settings["pinned_makers"])
        self.assertFalse(self.service.get_settings()["poll_enabled"])

    def test_small_cold_read_then_concurrent_larger_prewarm_fills_the_cache(self):
        entered, proceed, waiting = threading.Event(), threading.Event(), threading.Event()
        def fetch(url, name, limit, **kwargs):
            if limit == 15:
                entered.set()
                if not proceed.wait(5):
                    raise TimeoutError()
            return self.rows[:limit]
        def prewarm():
            waiting.set()
            return self.maker.cached_listing(self.url, 60, force_refresh=True)
        with patch.object(self.maker, "fetch_listing_sources", side_effect=fetch) as source, ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.maker.cached_listing, self.url, 15)
            self.assertTrue(entered.wait(5))
            second = pool.submit(prewarm)
            self.assertTrue(waiting.wait(5))
            proceed.set()
            self.assertEqual(len(first.result(5)), 15)
            self.assertEqual(len(second.result(5)), 60)
            self.assertEqual(len(self.maker.cached_listing(self.url, 60)), 60)
            self.assertEqual(source.call_count, 2)

    def test_legacy_list_timestamp_and_transaction_rollback_on_metadata_failure(self):
        with patch.object(self.maker, "fetch_listing_sources", return_value=self.rows):
            self.maker.cached_listing(self.url, 60)
        with self.service._connect() as db:
            db.execute("DELETE FROM subscription_metadata_cache WHERE namespace='listing_info'")
            db.execute("UPDATE subscription_metadata_cache SET updated_at=123 WHERE namespace='listing'")
            db.execute("""CREATE TRIGGER reject_info BEFORE INSERT ON subscription_metadata_cache
                       WHEN NEW.namespace='listing_info' BEGIN SELECT RAISE(ABORT,'simulated write failure'); END""")
        info = {}
        self.maker.cached_listing(self.url, 15, info=info)
        self.assertEqual(info["fetched_at"], 123)
        with patch.object(self.maker, "fetch_listing_sources", return_value=[{"id":"NEW-001"}]):
            fresh = self.maker.cached_listing(self.url,15,force_refresh=True,info=info)
            self.assertEqual(fresh[0]["id"], "NEW-001")
            self.assertTrue(info["storage_failed"])
        old = self.maker.cached_listing(self.url,60,info=info)
        self.assertEqual((len(old),old[0]["id"],info["fetched_at"]), (60,"TEST-001",123))

    def test_malformed_ranking_and_wrong_period_do_not_replace_valid_data(self):
        ranking = self.main.rankings.cached_dmm_ranking
        with patch.object(rankings.dmm, "get_ranking") as provider:
            provider.return_value = dict(kind="movie",term="week",items=self.rows,fetched_at=2)
            ranking("movie","week")
            for invalid in ({"items":[{},None]}, {"items":"blocked"},
                            dict(kind="movie",term="monthly",items=self.rows)):
                provider.return_value = invalid
                stale = ranking("movie","week",force_refresh=True)
                self.assertTrue(stale["failed"])
                self.assertEqual(stale["fetched_at"], 2)
            provider.return_value = dict(items=self.rows, fetched_at=5)
            with patch.object(self.service, "set_metadata_entries",return_value=False):
                public = ranking("movie", "week", force_refresh=True)
                self.assertEqual(public["fetched_at"],5)
                self.assertTrue(public["storage_failed"])
            self.assertEqual(ranking("movie","week")["fetched_at"], 2)

    def ranking_source(self):
        provider = DMMService()
        provider._cache_dir = self.service.db_file.parent / "dmm-cache"
        provider._cache_dir.mkdir(exist_ok=True)
        self.enterContext(patch.object(rankings, "dmm", provider))
        self.enterContext(patch.object(provider, "_pass_age_gate"))
        self.enterContext(patch.object(provider, "_get", return_value=Mock(text="fixture")))
        parse = self.enterContext(patch.object(provider, "_parse_ranking_html"))
        pages = [[dict(rank=n, id=f"TEST-{n:03}") for n in range(i, i+20)] for i in range(1, 101, 20)]
        return provider, parse, pages

    def test_ranking_page_loss_preserves_both_caches_and_complete_refresh_repairs_them(self):
        provider, parse, pages = self.ranking_source()
        read = self.main.rankings.cached_dmm_ranking
        parse.side_effect = pages
        original = read("movie", "week")
        disk, = provider._cache_dir.glob("*.json")
        saved = disk.read_bytes()
        def snapshot():
            with self.service._connect() as db:
                return tuple(db.execute("SELECT data, updated_at, expires_at FROM subscription_metadata_cache "
                                        "WHERE namespace='dmm_ranking'").fetchone())
        prior = snapshot()
        for page, replacement in [(0, []), (2, []), (4, []), (1, pages[0])]:
            with self.subTest(page=page):
                parse.side_effect = [*pages[:page], replacement, *pages[page+1:]]
                current = read("movie", "week", force_refresh=True)
                self.assertEqual(current["items"], original["items"])
                self.assertTrue(current["failed"] and current["partial"] and current["cached"])
                self.assertEqual(current["fetched_at"], original["fetched_at"])
                self.assertEqual(saved, disk.read_bytes())
                self.assertEqual(snapshot(), prior)
        parse.side_effect = [*pages[:4], pages[-1][:14]]
        shorter = read("movie", "week", force_refresh=True)
        self.assertEqual(len(shorter["items"]), 94)
        self.assertFalse(shorter.get("failed"))

    def test_cold_partial_chart_is_visible_but_retried_and_legacy_gaps_are_not_hits(self):
        provider, parse, pages = self.ranking_source()
        read = self.main.rankings.cached_dmm_ranking
        parse.side_effect = [*pages[:2], [], *pages[3:]]
        result = read("actress", "monthly")
        self.assertTrue(result["partial"] and not result["cached"])
        self.assertEqual(len(result["items"]), 80)
        self.assertFalse(list(provider._cache_dir.glob("*.json")))
        parse.side_effect = pages
        self.assertEqual(len(read("actress", "monthly")["items"]), 100)
        disk, = provider._cache_dir.glob("*.json")
        bad = json.loads(disk.read_text(encoding="utf-8"))
        del bad["value"]["items"][40:60]
        disk.write_text(json.dumps(bad), encoding="utf-8")
        with self.service._connect() as db:
            db.execute("UPDATE subscription_metadata_cache SET data=? WHERE namespace='dmm_ranking'",
                       (json.dumps(bad["value"]),))
        first = read("actress", "monthly", prefer_cache=True)
        self.assertTrue(first["refresh"] and first["partial"])
        parse.side_effect = pages
        self.assertEqual(len(read("actress", "monthly")["items"]), 100)
        self.assertEqual(len(json.loads(disk.read_text(encoding="utf-8"))["value"]["items"]), 100)

    def test_task_distinguishes_total_failure_and_incomplete_refresh(self):
        job = "ranking_refresh"
        self.jobs.run_subscription_task(job)
        def last():
            return self.service.get_settings()["last_task_results"][job]
        success = last()["success_at"]
        for refreshed, errors, partial, status in [
            ([], ["missing"], 0, "failed"), ([{}], ["missing"], 0, "partial"), ([{}], [], 1, "partial"),
        ]:
            self.jobs.refresh_dmm_rankings.return_value = dict(refreshed=refreshed, errors=errors,
                                                               partial_count=partial)
            self.jobs.run_subscription_task(job)
            self.assertEqual((last()["status"], last()["success_at"]), (status, success))

    def test_partial_listing_preserves_source_cache_and_reports_incomplete_maintenance(self):
        url = "https://www.javlibrary.com/cn/vl_label.php?l=demo"
        with patch.object(javlibrary, "javlibrary_urls_for_maker", return_value=[url]), \
                patch.object(javlibrary, "javlibrary_get_listing_avs", return_value=self.rows):
            read = self.main.library_catalog.javlibrary_maker_avs
            self.assertEqual(len(read("Unit", 60)), 60)
        first = '<div class="video"><a href="?v=next"><div class="id">TEST-101</div></a></div>'
        first += '<a href="?l=demo&amp;page=2">next</a>'
        report = {}
        with patch.object(javlibrary, "javlibrary_urls_for_maker", return_value=[url]), \
                patch.object(javlibrary.javlibrary, "fetch_with_flaresolverr", side_effect=[first, TimeoutError()]):
            fresh = read("Unit", 60, force=True, report=report)
            self.assertEqual(fresh[0]["id"], "TEST-101")
            self.assertEqual((report["partial"], report["javlibrary_status"]), (True, "partial"))
            self.assertEqual({x["id"] for x in read("Unit", 60)}, {x["id"] for x in self.rows})
        def update(*args, **kwargs):
            if "info" in kwargs:
                kwargs["info"].update(report)
            return self.rows
        with patch.object(self.maker, "cached_listing", side_effect=update), \
                patch("app.controller.metadata.maintenance.MAKER_REFRESH_COVER_PREWARM_LIMIT", 0):
            result = self.main.maintenance.refresh_pinned_makers()
        self.assertEqual(result["partial_count"], 5)
        self.assertEqual(schedule.refresh_status("maker_refresh", result), "partial")

    def test_javlibrary_expands_its_own_cached_twenty_rows(self):
        with patch.object(javlibrary, "javlibrary_urls_for_maker", return_value=[self.url]), \
                patch.object(javlibrary, "javlibrary_get_listing_avs", side_effect=[self.rows[:20], self.rows]) as provider:
            read = self.main.library_catalog.javlibrary_maker_avs
            self.assertEqual(len(read("Unit", 15)),15)
            self.assertEqual(len(read("Unit", 60)),60)
            self.assertEqual(provider.call_count,2)
