"""Read-only monitor tests: no Docker daemon, DB, pip packages or terminal needed."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import monitor_performance as m


class MonitorTests(unittest.TestCase):
    def test_redis_whitelist_and_empty_keyspace(self):
        data=m.parse_redis("run_id:abc\r\nkeyspace_hits:10\r\nkeyspace_misses:2\r\n"
                           "secret:password\r\ndb0:keys=5,expires=2\r\n")
        self.assertEqual(data["keys"],5)
        self.assertNotIn("secret",data)
        self.assertEqual(m.parse_redis("run_id:x\nkeyspace_hits:0\n")["keys"],0)
        with self.assertRaises(ValueError):
            m.parse_redis("NOAUTH Authentication required")

    def test_rates_and_reset(self):
        old={"_mono":10,"run_id":"A","keyspace_hits":10}
        new={"_mono":20,"run_id":"A","keyspace_hits":60}
        self.assertEqual(m.delta_rate(old,new,"keyspace_hits","run_id"),5)
        self.assertIsNone(m.delta_rate(old,dict(new,run_id="B"),"keyspace_hits","run_id"))
        self.assertIsNone(m.delta_rate(old,dict(new,keyspace_hits=0),"keyspace_hits","run_id"))
        self.assertIsNone(m.percentage(0,0))
        self.assertEqual(m.fmt("2"),"2.0")

    def test_read_only_sql_and_no_raw_errors(self):
        with patch.object(m,"run",return_value=('{"active":2}',"")) as runner:
            data,err=m.query("abc",m.SQL_FAST)
            self.assertEqual(data["active"],2)
            args=runner.call_args[0][0]
            self.assertTrue(any("default_transaction_read_only=on" in a for a in args))
            self.assertTrue(any("statement_timeout=700" in a for a in args))
            self.assertIn("-w",args)
        with patch.object(m,"run",return_value=(None,"timeout")):
            self.assertEqual(m.query("abc",m.SQL_FAST),(None,"timeout"))
        with patch.object(m,"query",return_value=(False,"")) as q:
            self.assertEqual(m.statement_stats("abc"),(None,"pg_stat_statements not installed"))
            self.assertEqual(q.call_count,1)

    def test_docker_project_filter_and_cache_service(self):
        text="a\tmice-workspace-cache-1\tworkspace-cache\trunning\tUp\n"
        with patch.object(m,"run",return_value=(text,"")) as run:
            rows,err=m.discover("mice")
            self.assertIn("label=com.docker.compose.project=mice",run.call_args[0][0])
        self.assertEqual(m.service(rows,"workspace-cache"),"a")
        self.assertIsNone(m.service(rows,"redis"))

    def test_web_timing_only(self):
        raw="confidential mail body\nworkspace route=/messages/ duration_ms=10.0 sql_ms=2.0 queries=3\n"
        with patch.object(m,"run",return_value=(raw,"")) as run:
            data,err=m.web_stats("abc")
        self.assertEqual(data["p95_ms"],10)
        self.assertTrue(run.call_args[1]["merge_stderr"])
        self.assertNotIn("confidential",json.dumps(data))

    def test_frame_resize_and_key_navigation(self):
        c=m.Collector("mice",2)
        c.snapshot={"at":1,"errors":{},"sampled":{}}
        c.history.append(c.snapshot)
        ui=m.UI(c,False)
        for tab in "12345":
            ui.key(tab)
            self.assertLessEqual(len(ui.frame(60,12,False)),12)
            self.assertLessEqual(len(ui.frame(30,5,False)),5)
        ui.key("LEFT")
        self.assertEqual(ui.tab,3)
        ui.key("P")
        self.assertTrue(c.paused)
        ui.key("R")
        self.assertTrue(c.force.is_set())
        ui.key("H")
        self.assertEqual(ui.window,300)

    def test_export_permissions_and_no_overwrite(self):
        sample={"at":100,"redis":{"keyspace_hits":9,"keyspace_misses":1},
                "docker":[{"name":"mice-web-1","id":"a","service":"web","cpu_pct":5}]}
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"report.csv"
            m.export_history([sample],path,"csv")
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            self.assertIn("docker:mice-web-1,cpu_pct,5",path.read_text())
            self.assertIn("redis_hit_pct,90.0",path.read_text())
            with self.assertRaises(FileExistsError):
                m.export_history([sample],path,"csv")

    def test_default_reports_outside_checkout(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(m.Path,"home",return_value=Path(temp)):
            stem=Path(m.report_stem())
            self.assertEqual(stem.parent,Path(temp)/".mice-top")
            self.assertEqual(stem.parent.stat().st_mode & 0o777,0o700)

    def test_no_docker_gracefully(self):
        c=m.Collector("mice",2)
        with patch.object(m,"discover",return_value=(None,"unavailable")):
            s=c.collect()
        self.assertEqual(s["errors"]["discovery"],"unavailable")
        self.assertIsNone(s["redis"])
        self.assertIsNone(s["db"])
        self.assertIsNone(m.derived(s,[s])["redis_recent_pct"])


if __name__=="__main__":
    unittest.main()
