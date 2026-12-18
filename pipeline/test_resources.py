from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from django.test import SimpleTestCase

from pipeline.resource_history import resource_history, resource_overview
from pipeline.resources import SERVICES, cpu_usage, decode_probe, memory_events


class ResourceProbeTests(SimpleTestCase):
    def test_memory_event_deltas_resets_instances_and_unavailable(self):
        def sample(at, kills, instance='one', previous=None):
            return memory_events({'sample_at': at, 'instance': instance, 'oom': kills,
                                  'oom_kill': kills}, previous)
        first = sample(10, 2)
        self.assertEqual(first['oom_kill_observed'], 2)
        repeated = sample(20, 2, previous=first)
        self.assertEqual(repeated['oom_kill_delta'], 0)
        self.assertEqual(repeated['oom_kill_last_at'], 10)
        increased = sample(30, 3, previous=repeated)
        reset = sample(40, 1, previous=increased)
        restarted = sample(50, 1, instance='two', previous=reset)
        self.assertEqual(restarted['oom_kill_observed'], 5)
        missing = sample(60, None, instance='two', previous=restarted)
        self.assertIsNone(missing['oom_kill_delta'])
        self.assertEqual(missing['oom_kill_last_at'], 50)
        restored = sample(70, 1, instance='two', previous=missing)
        self.assertEqual(restored['oom_kill_delta'], 0)
        self.assertEqual(restored['oom_kill_observed'], 5)

    def test_v1_v2_optional_counters(self):
        now = datetime.now(timezone.utc)
        v2 = decode_probe(self.probe(now, extra='cgroup_version 2\nmemory.oom 2\nmemory.oom_kill 1\nmemory.peak 4096\n'), now)[1]
        self.assertEqual((v2['oom'], v2['oom_kill'], v2['ram_peak']), (2, 1, 4096))
        v1 = decode_probe(self.probe(now, extra='cgroup_version 1\nmemory.failcnt 88\nmemory.peak 8192\n'), now)[1]
        self.assertIsNone(v1['oom_kill'])
        self.assertIsNone(v1['oom'])
        self.assertEqual(v1['ram_peak'], 8192)

    def test_shell_probe_on_v1_and_v2_filesystems(self):
        import subprocess
        import tempfile
        from pathlib import Path
        source = Path(__file__).resolve().parents[1].joinpath('scripts/native_resource_probe.sh').read_text()
        now = datetime.now(timezone.utc)
        for version in (1, 2):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                fields = ({'cgroup.controllers': 'memory cpu', 'memory.events': 'oom 4\noom_kill 2\n',
                           'memory.peak': '4096\n'} if version == 2 else
                          {'memory/memory.oom_control': 'under_oom 0\noom_kill 2\n',
                           'memory/memory.failcnt': '99\n', 'memory/memory.max_usage_in_bytes': '8192\n'})
                for name, value in fields.items():
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(value)
                script = root / 'probe.sh'
                script.write_text(source.replace('/sys/fs/cgroup', str(root)))
                output = subprocess.run(['sh', str(script)], capture_output=True, check=True, timeout=5).stdout
                values = decode_probe(output, now)[1]
                self.assertEqual(values['oom_kill'], 2)
                self.assertEqual(values['oom'], 4 if version == 2 else None)
                self.assertEqual(values['ram_peak'], 4096 if version == 2 else 8192)

    def test_oom_live_container_and_missing_table_render(self):
        from django.template.loader import render_to_string
        now = datetime.now(timezone.utc)
        values = memory_events(decode_probe(self.probe(now, extra='memory.oom_kill 1\n'), now)[1])
        rows = resource_history([SimpleNamespace(service='analysis', created_at=now, values=values)],
                                now=now, expected=('analysis', 'smtp'))
        analysis = next(row for row in rows if row['service'] == 'analysis')
        self.assertEqual(analysis['state'], 'running')
        self.assertTrue(analysis['oom_warning'])
        html = render_to_string('pipeline/_resource_history.html', {'resource_overview': resource_overview(rows)})
        self.assertIn('container-oom', html)
        self.assertIn('OOM Kill: 1', html)
        self.assertIn('Docker health', html)
        self.assertIn('состояние сервиса неизвестно', html)
        self.assertNotIn('container-card', html)
        self.assertNotIn('data-resource-panel', html)
        self.assertEqual(html.count('id="resource-table"'), 1)
        for column in ('name', 'state', 'cpu', 'ram', 'ramPercent', 'peak', 'pids', 'oom', 'kill'):
            self.assertIn(f'data-resource-sort="{column}"', html)
        self.assertIn('data-name="analysis"', html)
        self.assertIn('href="#resource-analysis"', html)
        self.assertEqual(html.count('id="resource-analysis"'), 1)
        self.assertIn('data-name="smtp" data-state="Нет замеров" data-cpu="" data-ram=""', html)
        self.assertIn('data-kill="1"', html)
        self.assertIn('data-resource-history-row', html)
        self.assertIn('data-resource-chart="cpu"', html)
        self.assertIn('data-resource-chart="ram"', html)

    def test_oom_age_levels_and_overview(self):
        from django.template.loader import render_to_string

        now = datetime(2026, 12, 18, 7, 4, 23, tzinfo=timezone.utc)
        for seconds, level, warning in (
            (0, "critical", True), (3599, "critical", True),
            (3600, "warning", True), (86399, "warning", True),
            (86400, "history", False), (4 * 86400, "history", False),
            (None, "history", False),
        ):
            with self.subTest(seconds=seconds):
                values = {"sample_at": int(now.timestamp()), "state": "running",
                          "oom": 0, "oom_kill": 0, "oom_observed": 3, "oom_kill_observed": 1}
                if seconds is not None:
                    values["oom_kill_last_at"] = int(now.timestamp()) - seconds
                rows = resource_history([SimpleNamespace(service="web", created_at=now, values=values)], now=now)
                item = rows[0]
                self.assertEqual(item["oom_level"], level)
                self.assertEqual(item["oom_warning"], warning)
                self.assertEqual(item["severity"], "warning" if warning else "ok")
                self.assertEqual(item["latest"]["oom_observed"], 3)
                self.assertEqual(item["latest"]["oom_kill_observed"], 1)
                overview = resource_overview(rows)
                self.assertEqual(overview["counts"]["warnings"], int(warning))
                html = render_to_string("pipeline/_resource_history.html", {"resource_overview": overview})
                self.assertIn(f'class="resource-oom-{level}"', html)
                self.assertIn('OOM Kill: 0 · За историю: 3 / 1', html)
                if level == "history":
                    self.assertIn("OOM в истории", html)
                    self.assertNotIn("container-oom", html)
                    self.assertEqual(item["reason"], "")
                else:
                    self.assertIn(f"container-oom-{level}", html)

    def test_old_oom_does_not_hide_unrelated_health_or_load_warning(self):
        now = datetime.now(timezone.utc)
        values = {"sample_at": int(now.timestamp()), "state": "running",
                  "oom": 1, "oom_kill": 0, "oom_observed": 3,
                  "oom_last_at": int(now.timestamp()) - 4 * 86400}
        running = resource_history([SimpleNamespace(service="web", created_at=now, values=values)], now=now)[0]
        self.assertEqual((running["severity"], running["oom_level"]), ("ok", "history"))
        degraded = resource_history([SimpleNamespace(service="web", created_at=now,
                                    values=dict(values, state="degraded"))], now=now)[0]
        self.assertEqual((degraded["severity"], degraded["oom_level"]), ("warning", "history"))
        self.assertIn("Сервис сообщил", degraded["reason"])
        samples = [SimpleNamespace(service="web", created_at=now - timedelta(seconds=i),
                   values=dict(values, cpu_percent=90, cpu_cores=1)) for i in (0, 30)]
        loaded = resource_history(samples, now=now)[0]
        self.assertEqual((loaded["severity"], loaded["oom_level"]), ("warning", "history"))
        self.assertIn("Высокая нагрузка", loaded["reason"])
        stale = resource_history([SimpleNamespace(service="web", created_at=now - timedelta(minutes=5),
                                  values=values)], now=now)[0]
        self.assertEqual((stale["severity"], stale["oom_level"]), ("unavailable", "history"))
        clean = resource_history([SimpleNamespace(service="web", created_at=now,
                                 values={"sample_at": int(now.timestamp()), "state": "running",
                                         "oom": 0, "oom_kill": 0})], now=now)[0]
        self.assertEqual((clean["severity"], clean["oom_level"]), ("ok", "none"))

    def test_resource_table_global_order_and_stale_current_values(self):
        from django.template.loader import render_to_string
        now = datetime.now(timezone.utc)
        samples = [
            SimpleNamespace(service="web", created_at=now - timedelta(minutes=5),
                            values={"sample_at": int(now.timestamp()) - 300, "state": "running",
                                    "cpu_percent": 99, "ram_used": 100, "ram_total": 200,
                                    "ram_peak": 130, "pids_used": 2}),
            SimpleNamespace(service="analysis", created_at=now,
                            values={"sample_at": int(now.timestamp()), "state": "running",
                                    "cpu_percent": 0, "ram_used": 0, "ram_total": 200,
                                    "oom_observed": 0, "oom_kill_observed": 0, "pids_used": 0}),
        ]
        rows = resource_history(samples, now=now, expected=("web", "analysis", "smtp"))
        overview = resource_overview(rows)
        self.assertEqual([row["service"] for row in overview["services"]], ["analysis", "smtp", "web"])
        self.assertIsNone(overview["services"][-1]["current"])
        self.assertEqual(overview["services"][-1]["latest"]["ram_peak"], 130)
        html = render_to_string("pipeline/_resource_history.html", {"resource_overview": overview})
        self.assertIn('data-name="web" data-state="Замеры устарели" data-cpu="" data-ram=""', html)
        self.assertIn('data-name="analysis" data-state="Поступают замеры" data-cpu="0" data-ram="0"', html)
        self.assertIn('data-peak="130" data-pids=""', html)
        self.assertIn('data-oom="0" data-kill="0"', html)
        self.assertLess(html.index('data-name="analysis"'), html.index('data-name="web"'))

    def test_all_compose_service_names_are_covered(self):
        self.assertTrue({'ocr-surya', 'ocr-surya-gateway', 'smtp', 'migrate', 'neural-training'} <= set(SERVICES))

    def test_stale_and_completed_are_not_reported_as_stopped(self):
        now = datetime.now(timezone.utc)
        samples = [SimpleNamespace(service=name, created_at=now-timedelta(minutes=5),
                    values={'sample_at': int(now.timestamp())-300, 'state': state})
                   for name, state in [('web', 'running'), ('migrate', 'completed')]]
        rows = {r['service']: r for r in resource_history(samples, now=now)}
        self.assertEqual(rows['web']['state'], 'stale')
        self.assertEqual(rows['migrate']['state'], 'completed')

    def test_history_keeps_services_separate_and_bounds_series(self):
        samples = [SimpleNamespace(service="parser", created_at=i,
                                   values={"cpu_percent": 10, "ram_used": 25, "ram_total": 100})
                   for i in range(30, 0, -1)]
        samples.append(SimpleNamespace(service="worker", created_at=1, values={}))
        history = resource_history(samples)
        self.assertEqual(len(history), 2)
        self.assertEqual(len(history[0]["rows"]), 20)
        self.assertEqual(history[0]["latest"]["ram_percent"], 25)
        self.assertEqual(history[0]["series"][0]["created_at"], 11)
        self.assertIsNone(history[1]["latest"]["ram_percent"])

    def probe(self, when, cpu_usec=10_000_000, instance="container-1", extra=""):
        return (
            f"at {int(when.timestamp())}\ninstance {instance}\nstate running\n"
            f"cpu_usec {cpu_usec}\ncpu_quota 50000\ncpu_period 100000\n"
            f"memory.current 1024\nmemory.max max\n{extra}"
        ).encode()

    def test_probe_decodes_gpu_and_unlimited_memory(self):
        now = datetime.now(timezone.utc)
        _, values = decode_probe(self.probe(now, extra="gpu 0, Test GPU, 35, 128, 4096, 42\n"), now)
        self.assertEqual(values["gpu"][0]["used_mib"], 128)
        self.assertIsNone(values["ram_total"])
        self.assertEqual(decode_probe(self.probe(now), now)[1]["gpu"], [])

    def test_cpu_uses_cgroup_delta_and_rejects_other_instances(self):
        now = datetime.now(timezone.utc)
        older = now - timedelta(seconds=30)
        previous = decode_probe(self.probe(older), now)[1]
        current = decode_probe(self.probe(now, cpu_usec=17_500_000), now)[1]
        self.assertEqual(cpu_usage(current, previous), 50)
        self.assertIsNone(cpu_usage({**current, "instance": "container-2"}, previous))

    def test_probe_rejects_invalid_or_stale_data(self):
        now = datetime.now(timezone.utc)
        for payload in (self.probe(now - timedelta(minutes=2)), self.probe(now, instance="../host")):
            with self.assertRaises(ValueError):
                decode_probe(payload, now)

    def test_probe_matches_naive_utc_storage(self):
        aware = datetime.now(timezone.utc)
        naive = aware.replace(tzinfo=None)
        recorded, values = decode_probe(self.probe(aware), naive)
        self.assertEqual(recorded, naive.replace(microsecond=0))
        self.assertEqual(values["sample_at"], int(aware.timestamp()))

    def test_operator_groups_and_warning_require_two_samples(self):
        now = datetime.now(timezone.utc)
        samples = [
            SimpleNamespace(service="ocr", created_at=now - timedelta(seconds=i),
                            values={"sample_at": int(now.timestamp()) - i, "state": "running",
                                    "cpu_percent": cpu, "cpu_cores": 1,
                                    "ram_used": 90, "ram_total": 100,
                                    "disk_used": 10, "disk_total": 100})
            for i, cpu in ((0, 90), (1, 88))
        ]
        rows = resource_history(samples, now=now, expected=("ocr", "db", "migrate"))
        by_name = {row["service"]: row for row in rows}
        self.assertEqual(by_name["ocr"]["severity"], "warning")
        self.assertEqual(by_name["ocr"]["name"], "Распознавание текста")
        self.assertEqual(by_name["db"]["severity"], "unavailable")
        overview = resource_overview(rows)
        self.assertEqual(overview["counts"]["warnings"], 1)
        self.assertEqual(overview["counts"]["unknown"], 2)
        self.assertEqual(next(group for group in overview["groups"] if group["key"] == "documents")["warnings"], 1)

    def test_no_limit_does_not_create_fake_memory_warning(self):
        now = datetime.now(timezone.utc)
        samples = [
            SimpleNamespace(service="analysis", created_at=now - timedelta(seconds=i),
                            values={"sample_at": int(now.timestamp()) - i, "state": "running",
                                    "ram_used": 500_000, "ram_total": None, "cpu_percent": 99,
                                    "cpu_cores": None}) for i in (0, 1)
        ]
        row = resource_history(samples, now=now)[0]
        self.assertEqual(row["severity"], "ok")
        self.assertIsNone(row["latest"]["ram_percent"])
