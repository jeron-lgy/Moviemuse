import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from app.controller.jellyfin.playback import JellyfinPlayback
from app.controller.postprocessing import instant_play, standard
from app.controller.subscriptions.standard_queue import StandardQueue
from app.shared.transcode_output import output_digest


class StreamProof(unittest.TestCase):
    def test_caption_requires_equivalent_relative_audio_and_video_timeline(self):
        def info(origin, audio, length=600):
            return {"format":dict(start_time=origin,duration=length),
                    "streams":[dict(codec_type="video",start_time=origin),
                               dict(codec_type="audio",start_time=audio)]}
        self.assertTrue(instant_play.aligned_clocks(info(2,2.03), info(0,0.01)))
        self.assertFalse(instant_play.aligned_clocks(info(0,0), info(0,.5)))
        self.assertFalse(instant_play.aligned_clocks(info(0,0), info(0,0,601)))
        self.assertFalse(instant_play.aligned_clocks(info(0,0), info(0,"N/A")))
        self.assertFalse(instant_play.aligned_clocks(info(0,0), info(0,"NaN")))

    def test_index_zero_verified_only_for_exact_external_track_and_correct_movie(self):
        path = "/media/moviemuse/library/AB-123/AB-123.mp4"
        sub = path[:-4]+".zh-CN.srt"
        payload = b"caption"
        item = dict(id="a"*32, has_subtitles=True, subtitles=[sub], size=1000, codec="hevc")
        stream = dict(Type="Subtitle",Index=0,Language="zh-cn",Path=sub,IsExternal=True)
        source = dict(Path=path,Size=1000,Id=item["id"],DefaultSubtitleStreamIndex=0,
                      MediaStreams=[stream, dict(Type="Video",Codec="hevc")])
        def reply(req):
            self.assertEqual(req.method, "GET")
            if req.url.path.endswith("PlaybackInfo"):
                return httpx.Response(200, json={"MediaSources":[source]})
            self.assertTrue(req.url.path.endswith("/Subtitles/0/Stream.srt"))
            return httpx.Response(200, content=payload)
        with httpx.Client(base_url="http://local",transport=httpx.MockTransport(reply)) as client:
            gate = JellyfinPlayback(client, "AB-123", path, "user")
            digest = hashlib.sha256(payload).hexdigest()
            self.assertTrue(gate.subtitle_proof(item,digest)["selected"])
            self.assertIsNone(gate.subtitle_proof(item,"f"*64))
            self.assertIsNone(gate.subtitle_proof(dict(item,codec="av1"),digest))
            self.assertIsNone(gate.subtitle_proof(dict(item,has_subtitles=False),digest))
            stream["Index"] = False
            self.assertIsNone(gate.subtitle_proof(item,digest))

    def test_new_captions_not_queued_behind_dispatch_or_full_decode(self):
        jobs = [dict(run=str(i),task=str(i),created=i,phase=p,record={"owner":"ours"})
                for i,p in enumerate(["processing","processing","publish","publish","publish"])]
        jobs[3]["original_caption"] = jobs[4]["original_caption"] = {"index":0}
        jobs += [dict(jobs[2],run="5",created=5,cache_pending=True),
                 dict(jobs[2],run="6",created=6,early_caption={"published":True})]
        jobs[4]["verified_decode"] = {"status":"verified"}
        services = Mock()
        services.postprocess().task_statuses.return_value = {"0":"waiting_worker","1":"completed"}
        queue = StandardQueue(services,*[Mock() for _ in range(5)])
        queue.run = Mock(return_value=True)
        with patch("app.controller.subscriptions.resident.active",return_value=jobs), \
             patch("app.controller.subscriptions.resident.automatic",return_value=False):
            queue.tick()
        self.assertEqual({c.args[0] for c in queue.run.call_args_list},
                         {"dispatch","caption","caption_cache","caption_ack","publish","switch"})
        queue.run.reset_mock()
        queue.reload_pending=True
        jobs[3].update(decode_progress={"status":"running"})
        with patch("app.controller.subscriptions.resident.active",return_value=jobs):
            queue.tick()
        self.assertEqual({c.args[0] for c in queue.run.call_args_list},{"caption","caption_ack","publish"})
        self.assertEqual({c.kwargs["run_id"] for c in queue.run.call_args_list},{"2","6","3"})
        queue.run.reset_mock()
        jobs[3].update(decode_progress={"status":"busy"})
        with patch("app.controller.subscriptions.resident.active",return_value=jobs):
            queue.tick()
        self.assertEqual({c.kwargs["run_id"] for c in queue.run.call_args_list},{"1","6"})


@unittest.skipUnless(os.name=="posix","Linux directory descriptors")
class Publication(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(standard,"ROOT",root))
        self.enterContext(patch.object(standard,"run_ffprobe",return_value={"streams":[dict(codec_type="video",codec_name="hevc")]}))
        job=dict(run="mmdev-"+"b"*16,av="AB-123",source="AB-123.mp4",hash="q",size=6)
        slot,product=standard.paths(job)
        slot.source.parent.mkdir(parents=True)
        slot.target.parent.parent.mkdir()
        slot.source.write_bytes(b"source")
        product.parent.mkdir(parents=True)
        product.write_bytes(b"video")
        self.srt = product.with_suffix(".zh-CN.srt")
        self.srt.write_bytes(b"hello")
        self.caption = slot.target.with_suffix(".zh-CN.srt")
        self.digest = output_digest(self.srt)
        self.record = standard.expose(slot,standard.plan(slot,job))
        self.slot, self.product = slot, product
        self.checkpoints = []
        self.enterContext(patch.object(instant_play,"validate_av1"))

    def publish(self, prior=None):
        return self.slot.publish_caption(self.record,self.srt,self.digest,self.checkpoints.append,prior)

    def switch(self,proof,idle=lambda:True):
        return self.slot.switch(self.record,self.product,output_digest(self.product),idle,subtitle_digest=self.digest,
                                checkpoint=self.checkpoints.append,published_caption=proof)

    def test_retain_on_busy_and_rollback(self):
        proof = self.publish()
        self.assertEqual(self.caption.read_bytes(),b"hello")
        self.assertFalse(self.switch(proof,lambda:False))
        self.slot.check_original(self.record)
        change = self.switch(proof)
        self.assertEqual(self.slot.target.read_bytes(),b"video")
        self.assertTrue(self.slot.settle(self.record,change,rollback=True))
        self.assertEqual(self.caption.stat().st_ino,proof["identity"]["inode"])
        self.assertEqual(self.slot.target.read_bytes(),b"source")
        self.assertEqual(self.slot.source.read_bytes(),b"source")

    def test_no_overwrite_even_if_foreign_bytes_match(self):
        self.caption.write_bytes(b"hello")
        with self.assertRaises(ValueError):
            self.publish()
        self.slot.check_original(self.record)
        self.assertEqual(self.caption.read_bytes(),b"hello")

    def test_duplicate_language_retained(self):
        other = self.caption.with_suffix(".ass")
        other.write_bytes(b"original")
        with self.assertRaises(ValueError):
            self.publish()
        self.assertFalse(self.caption.exists())

    def test_interrupted_link_and_interrupted_video_replace(self):
        with patch.object(os,"unlink",side_effect=SystemExit), self.assertRaises(SystemExit):
            self.publish()
        self.assertEqual(self.caption.stat().st_nlink,2)
        prior = self.checkpoints[-1]
        proof = self.publish(prior)
        self.assertEqual(self.caption.stat().st_nlink,1)
        self.assertEqual(self.publish(prior),proof)
        with patch.object(os,"replace",side_effect=SystemExit), self.assertRaises(SystemExit):
            self.switch(proof)
        _, change = standard.recover_switch(self.slot,self.record,self.checkpoints[-1])
        self.assertIsNone(change)
        self.assertEqual(self.caption.read_bytes(),b"hello")
        self.slot.check_original(self.record)

    def test_replaced_or_modified_subtitle_rejected(self):
        proof = self.publish()
        self.caption.write_bytes(b"other")
        with self.assertRaises(ValueError):
            self.switch(proof)
        self.slot.check_original(self.record)

    def test_delayed_cache_move_requires_distinct_volume_and_verified_bytes(self):
        with patch.object(instant_play,"storage_location",return_value="cache"):
            proof = self.publish()
        self.assertEqual(proof["location"], "cache")
        old = dict(self.record, item="jf-1",metadata={"native":True})
        def replace(data):
            temp = self.caption.with_name("new-file")
            temp.write_bytes(data)
            stamp = proof["identity"]["mtime_ns"]
            os.utime(temp, ns=(stamp,stamp))
            temp.replace(self.caption)
        replace(self.caption.read_bytes())
        for loc in ("", "cache"):
            with patch.object(standard,"storage_location",return_value=loc), self.assertRaises(ValueError):
                standard.rebind_caption(self.slot,old,old,proof)
        with patch.object(standard,"storage_location",return_value="disk4"):
            updated = standard.rebind_caption(self.slot,old,old,proof)
            self.assertEqual(updated["identity"]["inode"],self.caption.stat().st_ino)
            self.assertEqual(updated["location"],"disk4")
            replace(b"wrong")
            with self.assertRaises(ValueError):
                standard.rebind_caption(self.slot,old,old,proof)
        self.assertEqual(self.caption.read_bytes(),b"wrong")

    def test_interrupted_commit_never_adopts_same_disk_replacement(self):
        proof = self.publish()
        self.switch(proof)
        target = self.slot.target
        tmp = target.with_name("new-file")
        tmp.write_bytes(target.read_bytes())
        stamp = target.stat().st_mtime_ns
        os.utime(tmp,ns=(stamp,stamp))
        tmp.replace(target)
        with self.assertRaises(ValueError):
            standard.recover_switch(self.slot,self.record,self.checkpoints[-1])
        self.assertEqual(self.slot.source.read_bytes(),b"source")

    def prepare_bound_metadata(self):
        target = self.slot.target
        target.with_suffix(".nfo").write_text("<movie><title>AB-123 Film</title><num>AB-123</num></movie>")
        for name in ("poster.jpg","thumb.jpg","fanart.jpg"):
            target.with_name(name).write_bytes(b"\xff\xd8\xffgood")
        self.record.update(item="jf1",metadata=instant_play.metadata_receipt(target,os.geteuid(),native=True))

    def backing_disk(self,path):
        return "cache" if path in (self.caption,self.slot.target.parent) or path.suffix==".part" else "disk4"

    def test_cache_directory_changes_on_first_caption_write(self):
        self.prepare_bound_metadata()
        def checkpoint(prior):
            # Only the directory identity changes, no media inode changes.
            self.record["folder"] += 1
            self.checkpoints.append(prior)
        with patch.object(instant_play,"storage_location",side_effect=self.backing_disk):
            published = self.slot.publish_caption(self.record,self.srt,self.digest,checkpoint)
        self.assertTrue(published["published"])
        self.assertEqual(self.caption.stat().st_ino,self.checkpoints[0]["identity"]["inode"])
        self.assertEqual(self.record["folder"],self.caption.parent.stat().st_ino)
        self.slot.check_original(self.record)

    def test_recover_after_stage_on_other_disk_without_rereading_unchanged_original(self):
        self.prepare_bound_metadata()
        def stop(prior):
            self.checkpoints.append(prior)
            raise SystemExit()
        with self.assertRaises(SystemExit):
            self.slot.publish_caption(self.record,self.srt,self.digest,stop)
        self.record["folder"] += 1
        with patch.object(standard,"storage_location",side_effect=self.backing_disk), \
             patch.object(standard,"source_proof",wraps=standard.source_proof) as digest:
            self.record = standard.refresh(self.slot,self.record)
            digest.assert_not_called()
            self.assertTrue(self.publish(self.checkpoints[0])["published"])
            self.record["folder"] += 1
            self.slot.source.write_bytes(b"danger")
            with self.assertRaises(ValueError):
                standard.refresh(self.slot,self.record)
            digest.assert_called_once()

    def test_repin_does_not_accept_unexplained_directory_change(self):
        self.prepare_bound_metadata()
        def checkpoint(prior):
            self.record["folder"] += 1
        with patch.object(instant_play,"storage_location",return_value="cache"),self.assertRaises(ValueError):
            self.slot.publish_caption(self.record,self.srt,self.digest,checkpoint)
        self.assertFalse(self.caption.exists())
