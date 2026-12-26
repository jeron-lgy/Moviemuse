from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import Mock,patch

from fastapi import HTTPException

from app.controller.subscriptions import trial, resident, release_policy as policy, upgrades
from app.controller.subscriptions.release import release_profile, rank_releases
from app.controller.torrents import bencode


def item(label, number, **extra):
    return dict(dict(title="DEMO-123 "+label,id=str(number),size="4 GB",seeders=3),**extra)


class Ranking(unittest.TestCase):
    def setUp(self):
        self.values=policy.validate({})
        self.old=release_profile(item("1080p",1))

    def test_balanced_smart_custom_quality_and_compact(self):
        items=[item("LTX 1080p",1),item("破解中字 1080p",2),item("无码 4k",3),
               item("1080p",4,smallDescr="LTX 中字",seeders=0)]
        for preset,expected in [("smart","1"),("balanced","2"),("quality","3")]:
            v=policy.validate({"preset":preset})
            self.assertEqual(rank_releases(items,v)[0]["id"],expected)
            self.assertEqual(policy.evaluate(dict(id="DEMO-123"),items,v)[0]["profile"]["torrent_id"],expected)
        reordered=list(reversed(policy.TIERS))
        v=policy.validate({"preset":"custom","order":reordered})
        self.assertEqual(rank_releases(items,v)[0]["id"],"3")
        sizes=[item("1080p",1,size="2 GB"),item("1080p",2,size="5 GB")]
        self.assertEqual(rank_releases(sizes,policy.validate({"preset":"compact"}))[0]["id"],"1")
        self.assertEqual(rank_releases(sizes,self.values)[0]["id"],"2")

    def test_upgrades_recompute_tiers_from_source_only(self):
        old=dict(self.old,generated_zh=True,source_bytes=1024,tier=1,source_sha256="sha")
        good=release_profile(item("LTX 1080p",2))
        self.assertTrue(policy.verdict(old,good,self.values)[0])
        for p in (dict(good,height=720),dict(good,height=0),dict(good,source_sha256="sha"),
                  dict(good,seeders=0),dict(good,torrent_id="1"),dict(old,torrent_id="new",size_mb=8800)):
            self.assertFalse(policy.verdict(old,p,self.values)[0])
        self.assertFalse(policy.verdict(dict(old,source_chinese=True),good,self.values)[0])
        self.assertTrue(policy.verdict(old,release_profile(item("4k",3)),self.values)[0])
        self.assertFalse(policy.verdict(old,release_profile(item("4k",3)),dict(self.values,higher_resolution=False))[0])

    def test_strict_upgrade_never_uses_predownload_fallback(self):
        row=dict(id="DEMO-123",filters={"only_free":True},subscription_mode="predownload")
        rows=[item("LTX 1080p",2)]
        self.assertTrue(policy.evaluate(row,rows,self.values)[0]["allowed"])
        self.assertFalse(policy.evaluate(row,rows,self.values,self.old,upgrade=True)[0]["allowed"])
        self.assertFalse(policy.evaluate(row,rows,self.values,None,upgrade=True)[0]["allowed"])
        self.assertFalse(policy.evaluate(dict(id="DEMO-123"),rows,dict(self.values,protect=["DEMO-123"]),
                                         self.old,upgrade=True)[0]["allowed"])

    def test_unknown_settings_fail_closed(self):
        for cfg in [dict(preset="bad"),dict(minimum_seeders=True),dict(automatic=1),dict(order=["LTX"]*10),
                    dict(protect=["../a"]),dict(unknown=True),dict(preset="custom",order=list(policy.TIERS)[:9])]:
            with self.assertRaises(ValueError):
                policy.validate(cfg)

    def test_simulation_never_fetches_torrents_or_queues(self):
        s=Mock()
        search=Mock(return_value=dict(results=[item("LTX 1080p",2)]))
        s.subscriptions().get_subscribed_av.return_value=[]
        s.postprocess().active_version.return_value=None
        with patch.object(upgrades,"download_mteam_torrent") as download:
            simulated=policy.simulate(s,search,dict(demo=True,settings={}))
            self.assertEqual(simulated["selected"]["label"],"LTX")
            self.assertEqual(policy.simulate(s,search,dict(demo=True,settings=dict(preset="balanced")))["selected"]["label"],"破解中字")
            search.assert_not_called()
            self.assertEqual(policy.simulate(s,search,dict(av="demo-123",settings={}))["selected"]["label"],"LTX")
            search.assert_called_once()
            with self.assertRaises(HTTPException):
                policy.simulate(s,search,dict(av="bad/path",settings={}))
            s.postprocess().create_task.assert_not_called()
            s.subscriptions().subscribe_av.assert_not_called()
            download.assert_not_called()

    def test_torrent_requires_matching_single_private_movie_and_format(self):
        row=dict(id="DEMO-123")
        previous=dict(self.old,source_filename="DEMO-123.mp4",torrent_hash="old")
        state=dict(av=row["id"],resident=True,excluded_hashes=[])
        def torrent(name,private=1):
            return bencode({b"info":{b"name":name,b"private":private,b"length":10}}),"ignored"
        blob=torrent(b"DEMO-123-LTX.mp4")
        items=[item("LTX 1080p",n) for n in range(2,6)]
        with patch.object(upgrades,"download_mteam_torrent",side_effect=[
                torrent(b"DEMO-123.mp4",0),torrent(b"DEMO-123.mkv"),torrent(b"DEMO-123-sample.mp4"),blob]):
            selected=upgrades.choose(row,items,{},self.values,previous,state,set())
            self.assertEqual(selected[0],blob[0])
            self.assertEqual(selected[1]["torrent_id"],"5")


class Enrollment(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(trial,"ROOT",root))
        self.enterContext(patch.dict(os.environ, MOVIEMUSE_INSTANCE_ID="unraid-dev",MOVIEMUSE_STANDARD="1",
                                     MOVIEMUSE_SUBSCRIPTION_PREVIEW="1"))
        self.assertFalse(policy.load()["settings"]["automatic"])
        resident.set_auto(True)

    def test_conflict_confirmation_and_no_retroactive_enrollment(self):
        payload=dict(settings=dict(automatic=True),revision="")
        with self.assertRaises(HTTPException):
            policy.save(payload)
        payload["confirm_future"]=True
        view=policy.save(payload)
        with self.assertRaises(HTTPException):
            policy.save(payload)
        config=policy.load()
        tag=config["cohort"]
        job=dict(av="AA-123",phase="done",record=dict(owner="x"),verified_decode={"status":"verified"},
                 final_caption={"index":0})
        self.assertEqual(policy.eligible_jobs([job],config),[])
        scoped=dict(job,watch_id=tag)
        self.assertEqual(policy.eligible_jobs([scoped],config),[scoped])
        self.assertEqual(policy.eligible_jobs([scoped,dict(job,phase="held")],config),[])
        view=policy.save(dict(settings=dict(automatic=True,protect=["aa-123"]),revision=view["revision"]))
        self.assertEqual(policy.eligible_jobs([scoped],policy.load()),[])
        view=policy.save(dict(settings={},revision=view["revision"]))
        policy.save(dict(payload,revision=view["revision"]))
        self.assertNotEqual(tag,policy.load()["cohort"])
        self.assertEqual(policy.eligible_jobs([scoped],policy.load()),[])

    def test_scan_once_per_enrolled_task_per_pass(self):
        policy.save(dict(settings=dict(automatic=True),revision="",confirm_future=True))
        tag=policy.load()["cohort"]
        job=dict(av="AA-123",resident=True,created=1,run="mmdev-"+"a"*16,phase="done",watch_id=tag,
                 record=dict(owner="x"),verified_decode={"status":"verified"},final_caption={"index":0})
        resident.save(job)
        with patch.object(upgrades,"enqueue",return_value="keep") as work:
            for minute in ("first","first","second","second"):
                upgrades.scan(Mock(),Mock(),Mock(),minute)
            self.assertEqual(work.call_count,2)
            resident.set_auto(False)
            upgrades.scan(Mock(),Mock(),Mock(),"third")
            self.assertEqual(work.call_args.args[-1],job)
            self.assertEqual(work.call_count,2)
