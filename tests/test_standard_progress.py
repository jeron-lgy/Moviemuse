import unittest

from app.controller.subscriptions.stages import snapshot, attach
from app.controller.postprocessing.task_center import task_center_item


class Stages(unittest.TestCase):
    def setUp(self):
        self.job = dict(av="AA-123",hash="q",task="id",phase="processing",record={"item":"one"},updated=12)
        self.task = dict(id="id",task_type="subscription",av_id="AA-123",torrent_hash="q",
                         status="transcoding",data={"subtitle_job_id":"sub"})

    def display(self):
        self.assertEqual(attach([self.task], [self.job]),{"sub"})
        row=task_center_item("postprocess",self.task)
        progress=self.task["standard_progress"]
        self.assertEqual(row["status_key"],progress["status"])
        self.assertFalse(row["can_run"])
        return progress, {s["key"]:s for s in progress["stages"]}

    def test_each_phase(self):
        self.task["data"]["worker_sync"]={"progress":{"progress":.51}}
        s, stages = self.display()
        self.assertEqual(len(stages),7)
        self.assertEqual(s["active"],"encode")
        self.assertEqual(stages["encode"]["percent"],51)
        self.task["status"]="subtitle_processing"
        self.task["data"].update(worker_done={"id":"w"},subtitle_status={"progress":.33,"status":"translating"})
        s, stages=self.display()
        self.assertEqual(stages["generate"]["percent"],33)
        self.assertEqual(stages["generate"]["text"],"翻译中")
        self.task["status"]="completed"
        self.job.update(phase="publish",early_caption={"published":True})
        s, stages=self.display()
        self.assertEqual(s["active"],"caption")
        self.assertEqual(s["status"],"running")
        self.assertIsNone(stages["caption"]["percent"])
        self.job.update(original_caption={"item":"one"},decode_progress=dict(
            status="running",mode="checksum",progress=.63))
        s, stages=self.display()
        self.assertEqual(stages["verify"]["text"],"核对摘要")
        self.assertEqual(stages["verify"]["percent"],63)
        self.job.update(original_caption={"item":"one"},decode_progress=dict(
            status="running",mode="full",reason="sample_error",decoder="cpu",progress=.48))
        s, stages=self.display()
        self.assertEqual(stages["verify"]["percent"],48)
        self.assertIn("抽检异常",s["message"])
        self.job.update(verified_decode={"mode":"sample","decoder":"nvdec"},phase="indexing")
        s, stages=self.display()
        self.assertEqual(s["status"],"running")
        self.assertEqual(s["active"],"switch")
        self.assertEqual(stages["verify"]["text"],"NVDEC 抽检")
        self.job.update(phase="held",resume="indexing")
        self.assertEqual(self.display()[0]["status"],"failed")
        self.job.update(phase="done",final_caption={"item":"one"})
        s, stages=self.display()
        self.assertEqual(s["status"],"completed")
        self.assertTrue(all(step["percent"]==100 for step in stages.values()))

    def test_mismatch_and_unknown_progress(self):
        self.assertEqual(attach([dict(self.task,torrent_hash="other")],[self.job]),set())
        self.assertEqual(attach([dict(self.task,av_id="other")],[self.job]),set())
        self.assertEqual(attach([dict(self.task,id="other")],[self.job]),set())
        self.assertNotIn("standard_progress",self.task)
        self.task["data"]["worker_sync"]={"progress":{"progress":float('inf')}}
        self.assertIsNone(self.display()[1]["encode"]["percent"])
        self.job["phase"]="publish"
        self.task["status"]="completed"
        self.job["decode_progress"]={"mode":"sample","status":"running","progress":.95}
        s=snapshot(self.job,self.task)
        self.assertEqual(s["active"],"caption")

    def test_remembered_off_is_not_a_missing_subtitle(self):
        self.task.update(status="completed")
        self.job.update(phase="publish", early_caption={"published":True},
                        original_caption={"item":"one","selected":False})
        s, stages = self.display()
        self.assertTrue(s["manual_subtitle_selection"])
        self.assertIn("未默认选中", s["message"])
        self.assertEqual(stages["caption"]["state"], "done")
        self.assertEqual(stages["caption"]["text"], "可手动选")
        self.job.update(phase="done", final_caption={"item":"one","selected":True})
        s, stages = self.display()
        self.assertFalse(s["manual_subtitle_selection"])
        self.assertNotIn("未默认选中", s["message"])
        self.job.update(final_caption={"item":"one","selected":False})
        s, stages = self.display()
        self.assertTrue(s["manual_subtitle_selection"])
        self.assertEqual(s["status"], "completed")
