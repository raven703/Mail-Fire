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

    def docker_fixture(self):
        names=("analysis beat converter db detection extraction frontend ingestion llm "
               "maintenance migrate ml neural notifications ocr ocr-parser parser policy "
               "publisher rabbitmq semantic smtp surya surya-gateway web workspace-cache").split()
        rows=[dict(service=n,name="mice-"+n+"-1",state="running",
                   status="Up 18 hours (healthy)",cpu_pct=i*2,mem_pct=5,
                   mem="143.3MiB / 4GiB",block_io="37MB / 19.9MB",
                   net_io="53.6MB / 14.6MB",pids=2,restarts=0,oom=False)
              for i,n in enumerate(names)]
        rows[0].update(mem_pct=95,status="Up 2 hours (unhealthy)",restarts=2)
        rows[1].update(oom=True)
        rows[10].update(state="exited",status="Exited (0) 15 minutes ago")
        c=m.Collector("mice",2)
        c.snapshot={"at":1,"errors":{},"sampled":{},"docker":rows}
        c.history.append(c.snapshot)
        return m.UI(c,True),rows

    def test_compact_docker_complete_at_100_by_32(self):
        ui,rows=self.docker_fixture()
        ui.key("4")
        frame=ui.frame(100,32,True)
        text=[m.line_text(line) for line in frame]
        self.assertEqual(len(frame),32)
        self.assertTrue(all(m.width_of(line)<=100 for line in frame))
        self.assertIn("SERVICE",text[3])
        self.assertEqual(sum(" healthy" in line or " unhealthy" in line or " OOM" in line
                             or " done" in line for line in text[4:-2]),len(rows))
        self.assertTrue(any("workspace-cache" in line for line in text))
        self.assertFalse(any("block I/O" in line for line in text))
        self.assertIn(("95.0%",m.RED),[(part.strip(),style) for line in frame for part,style in line])
        self.assertIn(("OOM",m.RED),[(part.strip(),style) for line in frame for part,style in line])
        self.assertIn(("done",m.MUTED),[(part.strip(),style) for line in frame for part,style in line])

    def test_adaptive_scroll_details_sort_and_header(self):
        ui,rows=self.docker_fixture()
        ui.key("4")
        for _ in range(len(rows)-1):
            ui.key("DOWN")
        text=[m.line_text(x) for x in ui.frame(80,24,True)]
        self.assertIn("SERVICE",text[3])
        self.assertTrue(any("workspace-cache" in x for x in text))
        self.assertGreater(ui.scroll,0)
        ui.key("D")
        text="\n".join(m.line_text(x) for x in ui.frame(80,24,True))
        self.assertIn("Selected: workspace-cache",text)
        self.assertIn("37MB / 19.9MB",text)
        self.assertIn("53.6MB / 14.6MB",text)
        ui.key("S")
        self.assertEqual(ui.sort,1)
        self.assertEqual(ui.selected,0)
        self.assertIn("workspace-cache",m.docker_rows(ui.c.snapshot,1)[0]["service"])

    def test_all_tabs_viewport_bounds_and_ascii(self):
        ui,_=self.docker_fixture()
        for tab in "12345":
            ui.key(tab)
            for width in (30,36,49,60,76,80,100,142,180):
                for height in (5,6,12,24,32,50):
                    for unicode_ok in (True,False):
                        frame=ui.frame(width,height,unicode_ok)
                        self.assertLessEqual(len(frame),height)
                        self.assertTrue(all(m.width_of(line)<=width for line in frame))
                        if not unicode_ok:
                            self.assertTrue(all(m.line_text(line).isascii() for line in frame))
        ui.key("1")
        for _ in range(100):
            ui.key("DOWN")
        frame=ui.frame(60,12,True)
        self.assertTrue(any("Restarted" in m.line_text(line) for line in frame))

    def test_once_retains_io_and_process_details(self):
        ui,_=self.docker_fixture()
        with patch("sys.stdout",new_callable=io.StringIO) as stream:
            m.plain(ui.c.snapshot,list(ui.c.history))
        output=stream.getvalue()
        self.assertIn("block I/O 37MB / 19.9MB",output)
        self.assertIn("net I/O 53.6MB / 14.6MB",output)
        self.assertIn("PIDs 2",output)

    def test_history_spans_whole_window_and_safe_text(self):
        with patch.object(m,"spark",return_value="graph") as spark:
            lines=m.history_rows("CPU",[100]+[0]*299,30,True,"%")
            compressed=spark.call_args[0][0]
            self.assertEqual(len(compressed),30)
            self.assertGreater(compressed[0],0)
            self.assertIn("100.0%",m.line_text(lines[-1]))
        self.assertNotIn("\x1b",m.line_text(m.row("bad\x1b[31m")))
        self.assertEqual(m.docker_state({"service":"web","state":"exited","status":"Exited (1)"}),("exited",m.RED))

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

