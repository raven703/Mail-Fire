#!/usr/bin/env python3
"""MICE TOP: read-only host monitor, Python 3.7+, no third-party packages."""
import argparse
import collections
import concurrent.futures
import csv
import datetime
import json
import locale
import math
import os
import re
import select
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

TABS = ("Overview", "Cache", "Database", "Docker", "Analysis")
REDIS_FIELDS = set(("run_id uptime_in_seconds used_memory used_memory_peak maxmemory "
                    "maxmemory_policy mem_fragmentation_ratio keyspace_hits keyspace_misses "
                    "evicted_keys expired_keys instantaneous_ops_per_sec total_commands_processed "
                    "connected_clients rejected_connections").split())
ROOT = Path(__file__).resolve().parents[1]
SQL_FAST = """
SELECT row_to_json(s) FROM (
 SELECT blks_hit,blks_read,xact_commit,xact_rollback,deadlocks,temp_files,temp_bytes,
 stats_reset::text, pg_postmaster_start_time()::text AS server_started, numbackends,
 (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
    AND pid<>pg_backend_pid() AND state='active') AS active,
 (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
    AND pid<>pg_backend_pid() AND wait_event_type='Lock') AS lock_waits,
 (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
    AND pid<>pg_backend_pid() AND state='active'
    AND query_start < now()-interval '1 second') AS slow_queries
 FROM pg_stat_database WHERE datname=current_database()
) s;
"""
SQL_WORK = """
SELECT row_to_json(s) FROM (
 SELECT
 (SELECT count(*) FROM mice_work_items WHERE status='PENDING') AS pending,
 (SELECT count(*) FROM mice_work_items WHERE status='RUNNING') AS running,
 (SELECT count(*) FROM mice_work_items WHERE status='DONE'
    AND kind='analysis.analyze' AND finished_at >= now()-interval '1 minute') AS analysis_done_min,
 (SELECT count(*) FROM mice_work_items WHERE status='DEAD'
    AND finished_at >= now()-interval '1 hour') AS dead_hour,
 (SELECT COALESCE(sum(n_live_tup),0) FROM pg_stat_user_tables WHERE relname='messages') AS messages_est,
 (SELECT COALESCE(sum(n_live_tup),0) FROM pg_stat_user_tables WHERE relname='incidents') AS incidents_est
) s;
"""
SQL_WARM = """
SELECT json_build_object('at',created_at::text,'rows',"values"->'rows',
 'duration_ms',"values"->'duration_ms','hours',"values"->'hours','limit',"values"->'limit')
FROM metrics WHERE service='workspace-warm' ORDER BY created_at DESC LIMIT 1;
"""
SQL_OPTIONS = """
SELECT json_build_object('cache_ttl',COALESCE((SELECT CASE
 WHEN jsonb_typeof("value"->'cache_ttl')='number'
 AND "value"->>'cache_ttl' ~ '^(1[0-5]|[1-9])
SELECT json_build_object('idx_scan',COALESCE(sum(idx_scan),0),
 'seq_scan',COALESCE(sum(seq_scan),0),'db_bytes',pg_database_size(current_database()))
FROM pg_stat_user_tables;
"""
SQL_STMT = """
SELECT json_build_object('calls',COALESCE(sum(calls),0),
 'total_exec_ms',COALESCE(sum(total_exec_time),0))
FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database());
"""


def run(args, timeout=4, merge_stderr=False):
    """Do not surface raw stderr, command arguments, or potentially sensitive output."""
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
                           timeout=timeout, universal_newlines=True, errors="replace")
        if p.returncode:
            return None, "exit {}".format(p.returncode)
        return p.stdout, ""
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except OSError:
        return None, "unavailable"


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def scalar(value):
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    n = number(value)
    return n if n is not None else value


def parse_redis(output):
    result = {}
    keys = 0
    keyspace = False
    for line in output.splitlines():
        key, sep, value = line.partition(":")
        if sep and key in REDIS_FIELDS:
            result[key] = scalar(value)
        if sep and re.fullmatch(r"db\d+", key):
            match = re.match(r"keys=(\d+)", value)
            if match:
                keys += int(match.group(1))
                keyspace = True
    if "run_id" not in result or "keyspace_hits" not in result:
        raise ValueError("invalid INFO")
    # Redis omits empty databases from INFO keyspace.
    result["keys"] = keys if keyspace else 0
    return result


def percentage(a, b):
    return 100 * a / b if a is not None and b is not None and b > 0 else None


def delta_rate(old, new, key, identity=None):
    if not old or not new or (identity and old.get(identity) != new.get(identity)):
        return None
    a, b = number(old.get(key)), number(new.get(key))
    t1, t2 = number(old.get("_mono")), number(new.get("_mono"))
    if None in (a, b, t1, t2) or b < a or t2 <= t1:
        return None
    return (b - a) / (t2 - t1)


def fmt(v, digits=1):
    n = number(v)
    return "{:,.{}f}".format(n, digits) if n is not None else "n/a"


def size(v):
    n = number(v)
    if n is None:
        return "n/a"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return "{} {}".format(fmt(n, 1), unit)
        n /= 1024


def pct(v):
    return fmt(v, 1) + "%" if v is not None else "n/a"


def bar(v, width=18):
    if v is None:
        return "[" + "-" * width + "]"
    filled = max(0, min(width, int(v / 100 * width + .5)))
    return "[" + "#" * filled + "." * (width - filled) + "]"


def spark(values, width=32, unicode_ok=True):
    chars = "▁▂▃▄▅▆▇█" if unicode_ok else " .:-=+*#"
    values = list(values)[-width:]
    finite = [v for v in values if v is not None]
    if not finite:
        return "n/a"
    lo, hi = min(finite), max(finite)
    return "".join(" " if v is None else chars[int((v-lo)/(hi-lo)*7)] if hi > lo
                   else chars[3] for v in values)


def read_host(previous):
    cpu = Path("/proc/stat").read_text().splitlines()[0].split()[1:9]
    ticks = [int(x) for x in cpu]
    total, idle = sum(ticks), ticks[3] + ticks[4]
    busy = None
    if previous and total > previous[0] and idle >= previous[1]:
        busy = 100 * (1-(idle-previous[1])/(total-previous[0]))
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("MemTotal", "MemAvailable", "MemFree", "Buffers", "Cached"):
            mem[key] = int(value.split()[0]) * 1024
    available = mem.get("MemAvailable", sum(mem.get(k, 0) for k in ("MemFree","Buffers","Cached")))
    total_mem = mem["MemTotal"]
    disk = shutil.disk_usage(str(ROOT))
    return dict(cpu_pct=busy, cores=os.cpu_count(), ram_total=total_mem,
                ram_used=max(0,total_mem-available), load=list(os.getloadavg()),
                disk_total=disk.total, disk_used=disk.used), (total,idle)


def discover(project):
    raw, err = run(["docker","ps","-a","--filter","label=com.docker.compose.project="+project,
                    "--format",'{{.ID}}\t{{.Names}}\t{{.Label "com.docker.compose.service"}}\t{{.State}}\t{{.Status}}'])
    if raw is None:
        return None, err
    rows = []
    for line in raw.splitlines():
        fields = line.split("\t", 4)
        if len(fields) == 5:
            rows.append(dict(zip(("id","name","service","state","status"),fields)))
    return rows, ""


def service(rows, name):
    return next((r["id"] for r in rows if r["service"] == name and r["state"] == "running"), None)


def redis_stats(cid):
    if not cid:
        return None, "not running"
    raw, err = run(["docker","exec",cid,"redis-cli","INFO"])
    if raw is None:
        return None, err
    try:
        return parse_redis(raw), ""
    except ValueError:
        return None, "invalid INFO"


def query(cid, sql, timeout_ms=700):
    if not cid:
        return None, "db not running"
    options = "-c default_transaction_read_only=on -c statement_timeout={} -c lock_timeout=150 -c application_name=mice-top -c timezone=UTC".format(timeout_ms)
    raw, err = run(["docker","exec","-e","PGOPTIONS="+options,cid,"psql","-X","-w",
                    "-v","ON_ERROR_STOP=1","-U","mice","-d","mice","-At","-c",sql])
    if raw is None:
        return None, err
    if not raw.strip():
        return None, "no data"
    try:
        return json.loads(raw.strip()), ""
    except ValueError:
        return None, "invalid database response"


def statement_stats(cid):
    found, err = query(cid, "SELECT to_json(to_regclass('pg_stat_statements') IS NOT NULL);")
    if not found:
        return None, err or "pg_stat_statements not installed"
    return query(cid, SQL_STMT)


def docker_stats(rows):
    running = [r["id"] for r in rows if r["state"] == "running"]
    stats = {}
    err = ""
    if running:
        raw, err = run(["docker","stats","--no-stream","--format","{{json .}}"]+running, 7)
        if raw is not None:
            for line in raw.splitlines():
                try:
                    d = json.loads(line)
                    stats[d["Name"]] = dict(cpu_pct=number(d.get("CPUPerc","").rstrip("%")),
                                            mem_pct=number(d.get("MemPerc","").rstrip("%")),
                                            mem=d.get("MemUsage"), block_io=d.get("BlockIO"),
                                            net_io=d.get("NetIO"), pids=d.get("PIDs"))
                except (ValueError, KeyError, TypeError):
                    continue
    ids = [r["id"] for r in rows]
    details = {}
    if ids:
        raw, _ = run(["docker","inspect","--format",
                      '{{.Name}}\t{{.RestartCount}}\t{{.State.OOMKilled}}']+ids)
        if raw:
            for line in raw.splitlines():
                f = line.split("\t")
                if len(f)==3:
                    details[f[0].lstrip("/")] = dict(restarts=number(f[1]),oom=f[2]=="true")
    result = []
    for row in rows:
        item = dict(row)
        item.update(stats.get(row["name"], {}))
        item.update(details.get(row["name"], {}))
        result.append(item)
    return result, err


def rabbit_stats(cid):
    if not cid:
        return None, "not running"
    raw, err = run(["docker","exec",cid,"rabbitmqctl","-q","--timeout","3","list_queues",
                    "-p","mice","name","messages_ready","messages_unacknowledged","consumers"],5)
    if raw is None:
        return None, err
    rows = []
    for line in raw.splitlines():
        fields = line.split("\t")
        if len(fields)==4 and all(x.isdigit() for x in fields[1:]):
            rows.append(dict(name=fields[0],ready=int(fields[1]),unacked=int(fields[2]),consumers=int(fields[3])))
    return dict(queues=len(rows),ready=sum(r["ready"] for r in rows),
                unacked=sum(r["unacked"] for r in rows),consumers=sum(r["consumers"] for r in rows)), ""


def web_stats(cid):
    if not cid:
        return None, "not running"
    raw, err = run(["docker","logs","--since","60s","--tail","300",cid], merge_stderr=True)
    if raw is None:
        return None, err
    vals = []
    for line in raw.splitlines():
        match = re.search(r"workspace route=/(?:messages|incidents)/ duration_ms=(\d+(?:\.\d+)?) sql_ms=(\d+(?:\.\d+)?) queries=(\d+)",line)
        if match:
            vals.append(tuple(float(v) for v in match.groups()))
    if not vals:
        return None, "no timing logs"
    durations = sorted(v[0] for v in vals)
    return dict(samples=len(vals),mean_ms=sum(durations)/len(vals),
                p95_ms=durations[max(0,math.ceil(.95*len(vals))-1)],
                sql_mean_ms=sum(v[1] for v in vals)/len(vals),
                queries_mean=sum(v[2] for v in vals)/len(vals)), ""


class Collector:
    def __init__(self, project, interval):
        self.project, self.interval = project, interval
        self.rows, self.previous_cpu = [], None
        self.snapshot = {}
        self.history = collections.deque(maxlen=1000)
        self.lock = threading.Lock()
        self.stop, self.wake = threading.Event(), threading.Event()
        self.force = threading.Event()
        self.paused = False
        self.slow_at = self.docker_at = -1e20
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        while not self.stop.is_set():
            if not self.paused or self.force.is_set():
                forced = self.force.is_set()
                self.force.clear()
                self.collect(forced)
            self.wake.wait(self.interval)
            self.wake.clear()

    def collect(self, forced=False):
        now = time.monotonic()
        old = self.snapshot
        sample = dict(old)
        errors = dict(old.get("errors",{}))
        sampled = dict(old.get("sampled",{}))
        try:
            host, self.previous_cpu = read_host(self.previous_cpu)
            sample["host"] = host
            sampled["host"] = time.time()
            errors.pop("host",None)
        except (OSError,ValueError,KeyError):
            sample["host"] = None
            errors["host"] = "unavailable"

        docker_due = forced or now-self.docker_at >= max(5,self.interval)
        slow_due = forced or now-self.slow_at >= max(20,self.interval)
        if docker_due or not self.rows:
            rows, err = discover(self.project)
            if rows is not None:
                self.rows = rows
                errors.pop("discovery",None)
            else:
                self.rows = []
                errors["discovery"] = err
        db, redis = service(self.rows,"db"), service(self.rows,"workspace-cache")
        jobs = {"redis":(redis_stats,(redis,)), "db":(query,(db,SQL_FAST))}
        if docker_due:
            jobs["docker"] = (docker_stats,(self.rows,))
            self.docker_at = now
        if slow_due:
            self.slow_at = now
            jobs.update({"work":(query,(db,SQL_WORK)), "warm":(query,(db,SQL_WARM)),
                         "scan":(query,(db,SQL_SCAN)), "options":(query,(db,SQL_OPTIONS)),
                         "statements":(statement_stats,(db,)),
                         "rabbit":(rabbit_stats,(service(self.rows,"rabbitmq"),)),
                         "web":(web_stats,(service(self.rows,"web"),))})
            # Exact projection count is infrequent and bounded by statement_timeout.
            version, _ = run(["docker","exec",service(self.rows,"web") or "invalid",
                              "cat","/app/VERSION"]) if service(self.rows,"web") else (None,"")
            version = (version or "").strip()
            if re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\.\d+",version):
                summary_sql = ("SELECT json_build_object('total',count(*),'ready',"
                               "count(*) FILTER (WHERE valid AND version='{}')) FROM message_summary;").format(version)
                jobs["summary"] = (query,(db,summary_sql,500))
            else:
                sample["summary"] = None
                errors["summary"] = "running version unavailable"
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            futures = {pool.submit(fn,*args):name for name,(fn,args) in jobs.items()}
            for future in concurrent.futures.as_completed(futures):
                name = futures[future]
                try:
                    data, err = future.result()
                except Exception:
                    data, err = None,"collector failed"
                if isinstance(data,dict):
                    data["_mono"] = time.monotonic()
                sample[name] = data
                sampled[name] = time.time()
                if err:
                    errors[name] = err
                else:
                    errors.pop(name,None)
        sample.update(at=time.time(),errors=errors,sampled=sampled)
        with self.lock:
            self.snapshot = sample
            self.history.append(sample)
            cutoff = sample["at"]-900
            while self.history and self.history[0]["at"]<cutoff:
                self.history.popleft()
        return sample

    def view(self):
        with self.lock:
            return self.snapshot, list(self.history)


def recent_pair(history, key, seconds):
    rows = [s[key] for s in history if isinstance(s.get(key),dict) and "_mono" in s[key]]
    if len(rows)<2:
        return None,None
    latest=rows[-1]
    prior=next((x for x in rows if x["_mono"]>=latest["_mono"]-seconds and x["_mono"]<latest["_mono"]),None)
    return prior,latest


def derived(s, history):
    r,d = s.get("redis") or {},s.get("db") or {}
    h,m = number(r.get("keyspace_hits")),number(r.get("keyspace_misses"))
    bh,br = number(d.get("blks_hit")),number(d.get("blks_read"))
    old,new = recent_pair(history,"redis",60)
    hr,mr = (delta_rate(old,new,k,"run_id") if r else None for k in ("keyspace_hits","keyspace_misses"))
    olddb,newdb = recent_pair(history,"db",60)
    tr,rb = (delta_rate(olddb,newdb,k,"stats_reset") if d and olddb and newdb and olddb.get("server_started")==newdb.get("server_started") else None
             for k in ("xact_commit","xact_rollback"))
    a,b = recent_pair(history,"statements",60)
    # Optional extension counters can be reset independently, decreasing totals are rejected.
    qr = delta_rate(a,b,"calls") if s.get("statements") and d and olddb and newdb and olddb.get("server_started")==newdb.get("server_started") else None
    return dict(redis_hit_pct=percentage(h,h+m) if h is not None and m is not None else None,
                redis_recent_pct=percentage(hr,hr+mr) if hr is not None and mr is not None else None,
                redis_hits_sec=hr,redis_misses_sec=mr,
                db_hit_pct=percentage(bh,bh+br) if bh is not None and br is not None else None,
                db_transactions_sec=tr+rb if tr is not None and rb is not None else None,
                db_queries_sec=qr)


def lines_for(tab,s,history,width,sort_mode=0,unicode_ok=True,window=60):
    lines=[]
    def add(text="",color=0):
        lines.append((str(text),color))
    def section(name):
        add(" "+name+" "+("-"*max(0,width-len(name)-3)),1)
    def val(label,value,colour=0):
        add(" {:<24} {}".format(label,value),colour)
    def source(name):
        error=s.get("errors",{}).get(name)
        if error:
            val(name,error,3)
        elif name in s.get("sampled",{}):
            age=max(0,int(time.time()-s["sampled"][name]))
            if age>30:
                val(name+" sample age",str(age)+" s",3)
    def graph(section_name,key):
        series=[number((x.get(section_name) or {}).get(key)) for x in history
                if x["at"]>=s.get("at",0)-window]
        add(" "+spark(series,min(60,max(10,width-4)),unicode_ok),2)
        finite=[v for v in series if v is not None]
        if finite:
            val("avg / peak",fmt(sum(finite)/len(finite))+" / "+fmt(max(finite)))
    host,r,d,w=(s.get(k) or {} for k in ("host","redis","db","work"))
    x=derived(s,history)
    if tab==0:
        section("HOST")
        val("CPU",pct(host.get("cpu_pct"))+" "+bar(host.get("cpu_pct"))+" / "+str(host.get("cores","?"))+" cores")
        graph("host","cpu_pct")
        ram=percentage(host.get("ram_used"),host.get("ram_total"))
        val("RAM",size(host.get("ram_used"))+" / "+size(host.get("ram_total"))+" "+bar(ram))
        val("Load / disk", " ".join(fmt(v,2) for v in host.get("load",[]))+" / "+pct(percentage(host.get("disk_used"),host.get("disk_total"))))
        section("CACHE & DATABASE")
        val("Redis hits (60s)",pct(x["redis_recent_pct"])+" "+bar(x["redis_recent_pct"]),2)
        val("Redis memory",size(r.get("used_memory"))+" / "+size(r.get("maxmemory")))
        val("PG buffer hits",pct(x["db_hit_pct"])+" | tx/s "+fmt(x["db_transactions_sec"]))
        val("Active / lock waits",str(d.get("active","n/a"))+" / "+str(d.get("lock_waits","n/a")),3 if d.get("lock_waits") else 0)
        section("ANALYSIS")
        val("Pending / running",str(w.get("pending","n/a"))+" / "+str(w.get("running","n/a")))
        val("Analysis jobs/min",str(w.get("analysis_done_min","n/a")))
        docker=s.get("docker")
        if docker is not None:
            val("Containers running",str(sum(a["state"]=="running" for a in docker))+" / "+str(len(docker)))
        for k in ("host","discovery","redis","db","work","docker"): source(k)
    elif tab==1:
        section("REDIS / workspace-cache")
        val("Hit rate total",pct(x["redis_hit_pct"])+" "+bar(x["redis_hit_pct"]),2)
        val("Hit rate 60s",pct(x["redis_recent_pct"])+" "+bar(x["redis_recent_pct"]),2)
        ratios=[]
        for item in history:
            rr=item.get("redis") or {}
            if item["at"]>=s.get("at",0)-window and rr.get("run_id")==r.get("run_id"):
                hh,mm=number(rr.get("keyspace_hits")),number(rr.get("keyspace_misses"))
                ratios.append(percentage(hh,hh+mm) if hh is not None and mm is not None else None)
        add(" "+spark(ratios,min(60,max(10,width-4)),unicode_ok),2)
        val("Hits / misses per sec",fmt(x["redis_hits_sec"])+" / "+fmt(x["redis_misses_sec"]))
        for key in ("keyspace_hits","keyspace_misses","keys","evicted_keys","expired_keys",
                    "instantaneous_ops_per_sec","connected_clients","rejected_connections"):
            val(key,str(r.get(key,"n/a")),3 if key=="evicted_keys" and r.get(key) else 0)
        for key in ("used_memory","used_memory_peak","maxmemory"):
            val(key,size(r.get(key)))
        val("Policy",r.get("maxmemory_policy","n/a"))
        val("Configured cache TTL",str((s.get("options") or {}).get("cache_ttl","n/a"))+" s")
        val("Memory fragmentation",fmt(r.get("mem_fragmentation_ratio"),2))
        graph("redis","used_memory")
        source("redis");source("options")
        add("Redis counters exclude browser and Django local cache.",4)
    elif tab==2:
        section("POSTGRESQL")
        val("Buffer hit rate",pct(x["db_hit_pct"])+" "+bar(x["db_hit_pct"]),2)
        val("Transactions/sec 60s",fmt(x["db_transactions_sec"]))
        val("SQL calls/sec 60s",fmt(x["db_queries_sec"]))
        for key in ("active","numbackends","lock_waits","slow_queries","deadlocks","temp_files","blks_hit","blks_read"):
            val(key,str(d.get(key,"n/a")),3 if key in ("lock_waits","deadlocks") and d.get(key) else 0)
        val("Temp bytes",size(d.get("temp_bytes")))
        scan=s.get("scan") or {}
        val("Database size",size(scan.get("db_bytes")))
        val("Index / seq scans",str(scan.get("idx_scan","n/a"))+" / "+str(scan.get("seq_scan","n/a")))
        section("WEB TIMING (last 60s, sampled logs)")
        web=s.get("web") or {}
        val("Mean / p95 ms",fmt(web.get("mean_ms"))+" / "+fmt(web.get("p95_ms")))
        val("SQL ms / query count",fmt(web.get("sql_mean_ms"))+" / "+fmt(web.get("queries_mean")))
        val("Log samples",str(web.get("samples","n/a")))
        for k in ("db","scan","statements","web"): source(k)
    elif tab==3:
        section("DOCKER  CPU / RAM / restarts / OOM")
        rows=s.get("docker") or []
        if sort_mode==1:
            rows=sorted(rows,key=lambda a: -(a.get("cpu_pct") or 0))
        elif sort_mode==2:
            rows=sorted(rows,key=lambda a: -(a.get("mem_pct") or 0))
        else:
            rows=sorted(rows,key=lambda a:a["service"])
        add(" {:<23} {:>8} {:>8} {:>6} {}".format("SERVICE","CPU","RAM %","RST","STATE"),4)
        for a in rows:
            colour=5 if a.get("oom") or "unhealthy" in a["status"] else (3 if a["state"] not in ("running","exited") else 0)
            add(" {:<23} {:>8} {:>8} {:>6} {}{}".format(a["service"][:23],pct(a.get("cpu_pct")),
                pct(a.get("mem_pct")),fmt(a.get("restarts"),0),a["status"]," OOM" if a.get("oom") else ""),colour)
            add("   RAM {} | block I/O {} | net I/O {} | PIDs {}".format(a.get("mem") or "n/a",
                a.get("block_io") or "n/a",a.get("net_io") or "n/a",a.get("pids") or "n/a"),4)
        source("docker");source("discovery")
    else:
        section("ANALYSIS / job counts (not unique messages)")
        for key in ("pending","running","analysis_done_min","dead_hour","messages_est","incidents_est"):
            val(key,str(w.get(key,"n/a")))
        section("RABBITMQ")
        rb=s.get("rabbit") or {}
        for key in ("queues","ready","unacked","consumers"):
            val(key,str(rb.get(key,"n/a")))
        section("SUMMARY / warmup")
        summary=s.get("summary") or {}
        val("Total / ready",str(summary.get("total","n/a"))+" / "+str(summary.get("ready","n/a")))
        val("Dirty",str(summary["total"]-summary["ready"]) if "total" in summary and "ready" in summary else "n/a")
        warm=s.get("warm") or {}
        for key in ("at","rows","duration_ms","hours","limit"):
            val(key,str(warm.get(key,"n/a")))
        for k in ("work","rabbit","summary","warm"): source(k)
    return lines


def flattened(s, history):
    row={"time":datetime.datetime.fromtimestamp(s["at"],datetime.timezone.utc).isoformat()}
    for key,value in s.items():
        if isinstance(value,dict):
            for name,v in value.items():
                if not name.startswith("_") and isinstance(v,(str,int,float,bool,type(None))):
                    row[key+"."+name]=v
    row.update(derived(s,history))
    return row


def report_stem():
    # Default reports stay outside the Git working tree (release builds require clean main).
    directory=Path.home()/".mice-top"
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    return str(directory/("mice-top-"+datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")))


def private_open(path):
    fd=os.open(str(path),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    return os.fdopen(fd,"w",encoding="utf-8",newline="")


def export_history(history, path, kind):
    with private_open(path) as f:
        if kind=="json":
            json.dump([dict(s,derived=derived(s,history[:i+1])) for i,s in enumerate(history)],f,ensure_ascii=False,indent=2)
        else:
            # Long-form schema retains container rows and all metrics without changing headers.
            writer=csv.writer(f)
            writer.writerow(("time","section","metric","value"))
            for i,s in enumerate(history):
                csv_rows(writer,s,history[:i+1])


def csv_rows(writer,s,history):
    row=flattened(s,history)
    at=row.pop("time")
    for key,value in sorted(row.items()):
        group,sep,metric=key.partition(".")
        writer.writerow((at,group if sep else "derived",metric if sep else group,value))
    for container in s.get("docker") or []:
        for key,value in container.items():
            if key not in ("id","name","service"):
                writer.writerow((at,"docker:"+container["name"],key,value))


class UI:
    def __init__(self,collector,colour):
        self.c=collector
        self.colour=colour
        self.tab=self.scroll=self.sort=0
        self.window=60
        self.message=""
        self.quit=False

    def key(self,key):
        if key in ("q","Q","\x03"): self.quit=True
        elif key in "12345" and len(key)==1: self.tab=int(key)-1;self.scroll=0
        elif key in ("\t","RIGHT"): self.tab=(self.tab+1)%5;self.scroll=0
        elif key=="LEFT": self.tab=(self.tab-1)%5;self.scroll=0
        elif key=="UP": self.scroll=max(0,self.scroll-1)
        elif key=="DOWN": self.scroll+=1
        elif key in ("s","S"): self.sort=(self.sort+1)%3
        elif key in ("p","P"):
            self.c.paused=not self.c.paused;self.c.wake.set()
        elif key in ("r","R"):
            self.c.force.set();self.c.wake.set()
        elif key=="+":
            self.c.interval=max(2,self.c.interval-1);self.c.wake.set()
        elif key=="-":
            self.c.interval=min(60,self.c.interval+1);self.c.wake.set()
        elif key in ("h","H"):
            self.window={60:300,300:900,900:60}[self.window]
        elif key in ("e","E"):
            _,history=self.c.view()
            try:
                stem=report_stem()
                export_history(history,Path(stem+".csv"),"csv")
                export_history(history,Path(stem+".json"),"json")
                self.message="Saved "+stem+".csv / .json"
            except OSError:
                self.message="Export failed (path/permissions)"

    def frame(self,width,height,unicode_ok):
        if width<36 or height<6:
            return [("MICE TOP - enlarge terminal; Q quits",3)][:height]
        s,h=self.c.view()
        age=max(0,time.time()-s.get("at",time.time()))
        status="PAUSED" if self.c.paused else ("LIVE" if s else "collecting")
        top=" MICE TOP | {} | {}s | age {}s | {}m".format(status,self.c.interval,int(age),self.window//60)
        tabs=" ".join("[{} {}]".format(i+1,t) if i==self.tab else "{} {}".format(i+1,t) for i,t in enumerate(TABS))
        content=lines_for(self.tab,s,h,width,self.sort,unicode_ok,self.window) if s else [(" Collecting metrics...",4)]
        available=max(1,height-4)
        self.scroll=min(self.scroll,max(0,len(content)-available))
        footer=" Q quit | 1-5 Tab arrows | P R H S E +/- | {}/{}".format(
            min(len(content),self.scroll+available),len(content))
        body=content[self.scroll:self.scroll+available]
        return [(top,1),(tabs,2)]+body+[("",0)]*(available-len(body))+[(self.message,4),(footer,1)]


def curses_ui(ui):
    import curses
    def main(screen):
        try: curses.curs_set(0)
        except curses.error: pass
        screen.keypad(True)
        screen.timeout(200)
        pairs=False
        if ui.colour and curses.has_colors():
            try:
                curses.start_color()
                try: curses.use_default_colors(); bg=-1
                except curses.error: bg=curses.COLOR_BLACK
                for i,colour in enumerate((curses.COLOR_CYAN,curses.COLOR_GREEN,curses.COLOR_YELLOW,curses.COLOR_WHITE,curses.COLOR_RED),1):
                    curses.init_pair(i,colour,bg)
                pairs=True
            except curses.error: pass
        keymap={curses.KEY_UP:"UP",curses.KEY_DOWN:"DOWN",curses.KEY_LEFT:"LEFT",curses.KEY_RIGHT:"RIGHT"}
        while not ui.quit:
            height,width=screen.getmaxyx()
            screen.erase()
            for y,(line,colour) in enumerate(ui.frame(width,height,True)):
                if y>=height: break
                attr=curses.color_pair(colour) if pairs and colour else 0
                try: screen.addnstr(y,0,line,max(0,width-1),attr)
                except (curses.error,UnicodeError): pass
            screen.noutrefresh();curses.doupdate()
            k=screen.getch()
            if k in keymap: ui.key(keymap[k])
            elif 0<=k<256: ui.key(chr(k))
    curses.wrapper(main)


def ansi_ui(ui):
    import termios
    import tty
    fd=sys.stdin.fileno()
    settings=termios.tcgetattr(fd)
    colours={1:"36",2:"32",3:"33",4:"37",5:"31"}
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
        while not ui.quit:
            width,height=shutil.get_terminal_size((80,24))
            frame=ui.frame(width,height,False)
            out=["\x1b[H"]
            for line,colour in frame:
                if ui.colour and colour: out.append("\x1b["+colours[colour]+"m")
                out.append(line[:max(0,width-1)]+"\x1b[0m\x1b[K\r\n")
            out.append("\x1b[J")
            # Avoid scrolling on the last terminal row.
            sys.stdout.write("".join(out).replace("\r\n\x1b[J","\x1b[J"))
            sys.stdout.flush()
            if select.select([fd],[],[],.2)[0]:
                data=os.read(fd,32).decode("ascii","ignore")
                arrows={"\x1b[A":"UP","\x1b[B":"DOWN","\x1b[C":"RIGHT","\x1b[D":"LEFT"}
                if data in arrows: ui.key(arrows[data])
                else:
                    for k in data:
                        if k!="\x1b": ui.key(k)
    finally:
        termios.tcsetattr(fd,termios.TCSADRAIN,settings)
        sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()


def plain(s,history):
    for tab in range(5):
        for line,_ in lines_for(tab,s,history,80,unicode_ok=False):
            print(line)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project",default="mice",help="Compose project label")
    p.add_argument("--interval",type=int,default=2)
    p.add_argument("--once",action="store_true")
    p.add_argument("--csv",nargs="?",const="",help="Record samples to a new CSV; optional filename")
    p.add_argument("--json",nargs="?",const="",help="Export final rolling history to a new JSON file")
    p.add_argument("--no-color",action="store_true")
    p.add_argument("--ansi",action="store_true",help="Use ANSI/termios instead of curses")
    args=p.parse_args(argv)
    if not 2<=args.interval<=60: p.error("interval must be 2..60 seconds")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*",args.project): p.error("invalid project")
    if sys.version_info<(3,7): p.error("Python 3.7+ required")
    c=Collector(args.project,args.interval)
    stem=None
    stream=None
    csv_path=None
    json_path=None
    logging_stop=threading.Event()
    logger=None
    def record():
        last=None
        while not logging_stop.is_set():
            _,history=c.view()
            for i,s in enumerate(history):
                if last is None or s["at"]>last:
                    csv_rows(writer,s,history[:i+1]);last=s["at"]
            stream.flush()
            logging_stop.wait(.5)
        _,history=c.view()
        for i,s in enumerate(history):
            if last is None or s["at"]>last:
                csv_rows(writer,s,history[:i+1]);last=s["at"]
    try:
        if args.csv=="" or args.json=="": stem=report_stem()
        if args.csv is not None:
            csv_path=Path(args.csv or stem+".csv")
            stream=private_open(csv_path)
            writer=csv.writer(stream)
            writer.writerow(("time","section","metric","value"))
        if args.once or not (sys.stdin.isatty() and sys.stdout.isatty()):
            s=c.collect()
            plain(s,[s])
            if stream: csv_rows(writer,s,[s])
        else:
            c.start()
            if stream:
                logger=threading.Thread(target=record,daemon=True);logger.start()
            ui=UI(c,not args.no_color)
            if csv_path: ui.message="Recording: "+str(csv_path)
            if not args.ansi:
                try:
                    import curses
                except ImportError:
                    args.ansi=True
            if args.ansi: ansi_ui(ui)
            else:
                try: curses_ui(ui)
                except curses.error: ansi_ui(ui)
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print("MICE TOP: file or terminal unavailable ({})".format(type(exc).__name__),file=sys.stderr)
        return 1
    finally:
        c.stop.set();c.wake.set();logging_stop.set()
        if logger: logger.join()
        if stream:
            stream.close()
            print("CSV: "+str(csv_path))
        if args.json is not None and (args.json or stem):
            _,history=c.view()
            try:
                json_path=Path(args.json or stem+".json")
                export_history(history,json_path,"json")
                print("JSON: "+str(json_path))
            except OSError: print("MICE TOP: JSON export failed",file=sys.stderr)
    return 0


if __name__=="__main__":
    try: locale.setlocale(locale.LC_ALL,"")
    except locale.Error: pass
    sys.exit(main())
 THEN ("value"->>'cache_ttl')::int
 ELSE 15 END FROM settings WHERE key='workspace_performance'),15));
"""
SQL_SCAN = """
SELECT json_build_object('idx_scan',COALESCE(sum(idx_scan),0),
 'seq_scan',COALESCE(sum(seq_scan),0),'db_bytes',pg_database_size(current_database()))
FROM pg_stat_user_tables;
"""
SQL_STMT = """
SELECT json_build_object('calls',COALESCE(sum(calls),0),
 'total_exec_ms',COALESCE(sum(total_exec_time),0))
FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database());
"""


def run(args, timeout=4, merge_stderr=False):
    """Do not surface raw stderr, command arguments, or potentially sensitive output."""
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
                           timeout=timeout, universal_newlines=True, errors="replace")
        if p.returncode:
            return None, "exit {}".format(p.returncode)
        return p.stdout, ""
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except OSError:
        return None, "unavailable"


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def scalar(value):
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    n = number(value)
    return n if n is not None else value


def parse_redis(output):
    result = {}
    keys = 0
    keyspace = False
    for line in output.splitlines():
        key, sep, value = line.partition(":")
        if sep and key in REDIS_FIELDS:
            result[key] = scalar(value)
        if sep and re.fullmatch(r"db\d+", key):
            match = re.match(r"keys=(\d+)", value)
            if match:
                keys += int(match.group(1))
                keyspace = True
    if "run_id" not in result or "keyspace_hits" not in result:
        raise ValueError("invalid INFO")
    # Redis omits empty databases from INFO keyspace.
    result["keys"] = keys if keyspace else 0
    return result


def percentage(a, b):
    return 100 * a / b if a is not None and b is not None and b > 0 else None


def delta_rate(old, new, key, identity=None):
    if not old or not new or (identity and old.get(identity) != new.get(identity)):
        return None
    a, b = number(old.get(key)), number(new.get(key))
    t1, t2 = number(old.get("_mono")), number(new.get("_mono"))
    if None in (a, b, t1, t2) or b < a or t2 <= t1:
        return None
    return (b - a) / (t2 - t1)


def fmt(v, digits=1):
    n = number(v)
    return "{:,.{}f}".format(n, digits) if n is not None else "n/a"


def size(v):
    n = number(v)
    if n is None:
        return "n/a"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return "{} {}".format(fmt(n, 1), unit)
        n /= 1024


def pct(v):
    return fmt(v, 1) + "%" if v is not None else "n/a"


def bar(v, width=18):
    if v is None:
        return "[" + "-" * width + "]"
    filled = max(0, min(width, int(v / 100 * width + .5)))
    return "[" + "#" * filled + "." * (width - filled) + "]"


def spark(values, width=32, unicode_ok=True):
    chars = "▁▂▃▄▅▆▇█" if unicode_ok else " .:-=+*#"
    values = list(values)[-width:]
    finite = [v for v in values if v is not None]
    if not finite:
        return "n/a"
    lo, hi = min(finite), max(finite)
    return "".join(" " if v is None else chars[int((v-lo)/(hi-lo)*7)] if hi > lo
                   else chars[3] for v in values)


def read_host(previous):
    cpu = Path("/proc/stat").read_text().splitlines()[0].split()[1:9]
    ticks = [int(x) for x in cpu]
    total, idle = sum(ticks), ticks[3] + ticks[4]
    busy = None
    if previous and total > previous[0] and idle >= previous[1]:
        busy = 100 * (1-(idle-previous[1])/(total-previous[0]))
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("MemTotal", "MemAvailable", "MemFree", "Buffers", "Cached"):
            mem[key] = int(value.split()[0]) * 1024
    available = mem.get("MemAvailable", sum(mem.get(k, 0) for k in ("MemFree","Buffers","Cached")))
    total_mem = mem["MemTotal"]
    disk = shutil.disk_usage(str(ROOT))
    return dict(cpu_pct=busy, cores=os.cpu_count(), ram_total=total_mem,
                ram_used=max(0,total_mem-available), load=list(os.getloadavg()),
                disk_total=disk.total, disk_used=disk.used), (total,idle)


def discover(project):
    raw, err = run(["docker","ps","-a","--filter","label=com.docker.compose.project="+project,
                    "--format",'{{.ID}}\t{{.Names}}\t{{.Label "com.docker.compose.service"}}\t{{.State}}\t{{.Status}}'])
    if raw is None:
        return None, err
    rows = []
    for line in raw.splitlines():
        fields = line.split("\t", 4)
        if len(fields) == 5:
            rows.append(dict(zip(("id","name","service","state","status"),fields)))
    return rows, ""


def service(rows, name):
    return next((r["id"] for r in rows if r["service"] == name and r["state"] == "running"), None)


def redis_stats(cid):
    if not cid:
        return None, "not running"
    raw, err = run(["docker","exec",cid,"redis-cli","INFO"])
    if raw is None:
        return None, err
    try:
        return parse_redis(raw), ""
    except ValueError:
        return None, "invalid INFO"


def query(cid, sql, timeout_ms=700):
    if not cid:
        return None, "db not running"
    options = "-c default_transaction_read_only=on -c statement_timeout={} -c lock_timeout=150 -c application_name=mice-top -c timezone=UTC".format(timeout_ms)
    raw, err = run(["docker","exec","-e","PGOPTIONS="+options,cid,"psql","-X","-w",
                    "-v","ON_ERROR_STOP=1","-U","mice","-d","mice","-At","-c",sql])
    if raw is None:
        return None, err
    if not raw.strip():
        return None, "no data"
    try:
        return json.loads(raw.strip()), ""
    except ValueError:
        return None, "invalid database response"


def statement_stats(cid):
    found, err = query(cid, "SELECT to_json(to_regclass('pg_stat_statements') IS NOT NULL);")
    if not found:
        return None, err or "pg_stat_statements not installed"
    return query(cid, SQL_STMT)


def docker_stats(rows):
    running = [r["id"] for r in rows if r["state"] == "running"]
    stats = {}
    err = ""
    if running:
        raw, err = run(["docker","stats","--no-stream","--format","{{json .}}"]+running, 7)
        if raw is not None:
            for line in raw.splitlines():
                try:
                    d = json.loads(line)
                    stats[d["Name"]] = dict(cpu_pct=number(d.get("CPUPerc","").rstrip("%")),
                                            mem_pct=number(d.get("MemPerc","").rstrip("%")),
                                            mem=d.get("MemUsage"), block_io=d.get("BlockIO"),
                                            net_io=d.get("NetIO"), pids=d.get("PIDs"))
                except (ValueError, KeyError, TypeError):
                    continue
    ids = [r["id"] for r in rows]
    details = {}
    if ids:
        raw, _ = run(["docker","inspect","--format",
                      '{{.Name}}\t{{.RestartCount}}\t{{.State.OOMKilled}}']+ids)
        if raw:
            for line in raw.splitlines():
                f = line.split("\t")
                if len(f)==3:
                    details[f[0].lstrip("/")] = dict(restarts=number(f[1]),oom=f[2]=="true")
    result = []
    for row in rows:
        item = dict(row)
        item.update(stats.get(row["name"], {}))
        item.update(details.get(row["name"], {}))
        result.append(item)
    return result, err


def rabbit_stats(cid):
    if not cid:
        return None, "not running"
    raw, err = run(["docker","exec",cid,"rabbitmqctl","-q","--timeout","3","list_queues",
                    "-p","mice","name","messages_ready","messages_unacknowledged","consumers"],5)
    if raw is None:
        return None, err
    rows = []
    for line in raw.splitlines():
        fields = line.split("\t")
        if len(fields)==4 and all(x.isdigit() for x in fields[1:]):
            rows.append(dict(name=fields[0],ready=int(fields[1]),unacked=int(fields[2]),consumers=int(fields[3])))
    return dict(queues=len(rows),ready=sum(r["ready"] for r in rows),
                unacked=sum(r["unacked"] for r in rows),consumers=sum(r["consumers"] for r in rows)), ""


def web_stats(cid):
    if not cid:
        return None, "not running"
    raw, err = run(["docker","logs","--since","60s","--tail","300",cid], merge_stderr=True)
    if raw is None:
        return None, err
    vals = []
    for line in raw.splitlines():
        match = re.search(r"workspace route=/(?:messages|incidents)/ duration_ms=(\d+(?:\.\d+)?) sql_ms=(\d+(?:\.\d+)?) queries=(\d+)",line)
        if match:
            vals.append(tuple(float(v) for v in match.groups()))
    if not vals:
        return None, "no timing logs"
    durations = sorted(v[0] for v in vals)
    return dict(samples=len(vals),mean_ms=sum(durations)/len(vals),
                p95_ms=durations[max(0,math.ceil(.95*len(vals))-1)],
                sql_mean_ms=sum(v[1] for v in vals)/len(vals),
                queries_mean=sum(v[2] for v in vals)/len(vals)), ""


class Collector:
    def __init__(self, project, interval):
        self.project, self.interval = project, interval
        self.rows, self.previous_cpu = [], None
        self.snapshot = {}
        self.history = collections.deque(maxlen=1000)
        self.lock = threading.Lock()
        self.stop, self.wake = threading.Event(), threading.Event()
        self.force = threading.Event()
        self.paused = False
        self.slow_at = self.docker_at = -1e20
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        while not self.stop.is_set():
            if not self.paused or self.force.is_set():
                forced = self.force.is_set()
                self.force.clear()
                self.collect(forced)
            self.wake.wait(self.interval)
            self.wake.clear()

    def collect(self, forced=False):
        now = time.monotonic()
        old = self.snapshot
        sample = dict(old)
        errors = dict(old.get("errors",{}))
        sampled = dict(old.get("sampled",{}))
        try:
            host, self.previous_cpu = read_host(self.previous_cpu)
            sample["host"] = host
            sampled["host"] = time.time()
            errors.pop("host",None)
        except (OSError,ValueError,KeyError):
            sample["host"] = None
            errors["host"] = "unavailable"

        docker_due = forced or now-self.docker_at >= max(5,self.interval)
        slow_due = forced or now-self.slow_at >= max(20,self.interval)
        if docker_due or not self.rows:
            rows, err = discover(self.project)
            if rows is not None:
                self.rows = rows
                errors.pop("discovery",None)
            else:
                self.rows = []
                errors["discovery"] = err
        db, redis = service(self.rows,"db"), service(self.rows,"workspace-cache")
        jobs = {"redis":(redis_stats,(redis,)), "db":(query,(db,SQL_FAST))}
        if docker_due:
            jobs["docker"] = (docker_stats,(self.rows,))
            self.docker_at = now
        if slow_due:
            self.slow_at = now
            jobs.update({"work":(query,(db,SQL_WORK)), "warm":(query,(db,SQL_WARM)),
                         "scan":(query,(db,SQL_SCAN)), "statements":(statement_stats,(db,)),
                         "rabbit":(rabbit_stats,(service(self.rows,"rabbitmq"),)),
                         "web":(web_stats,(service(self.rows,"web"),))})
            # Exact projection count is infrequent and bounded by statement_timeout.
            version, _ = run(["docker","exec",service(self.rows,"web") or "invalid",
                              "cat","/app/VERSION"]) if service(self.rows,"web") else (None,"")
            version = (version or "").strip()
            if re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\.\d+",version):
                summary_sql = ("SELECT json_build_object('total',count(*),'ready',"
                               "count(*) FILTER (WHERE valid AND version='{}')) FROM message_summary;").format(version)
                jobs["summary"] = (query,(db,summary_sql,500))
            else:
                sample["summary"] = None
                errors["summary"] = "running version unavailable"
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            futures = {pool.submit(fn,*args):name for name,(fn,args) in jobs.items()}
            for future in concurrent.futures.as_completed(futures):
                name = futures[future]
                try:
                    data, err = future.result()
                except Exception:
                    data, err = None,"collector failed"
                if isinstance(data,dict):
                    data["_mono"] = time.monotonic()
                sample[name] = data
                sampled[name] = time.time()
                if err:
                    errors[name] = err
                else:
                    errors.pop(name,None)
        sample.update(at=time.time(),errors=errors,sampled=sampled)
        with self.lock:
            self.snapshot = sample
            self.history.append(sample)
            cutoff = sample["at"]-900
            while self.history and self.history[0]["at"]<cutoff:
                self.history.popleft()
        return sample

    def view(self):
        with self.lock:
            return self.snapshot, list(self.history)


def recent_pair(history, key, seconds):
    rows = [s[key] for s in history if isinstance(s.get(key),dict) and "_mono" in s[key]]
    if len(rows)<2:
        return None,None
    latest=rows[-1]
    prior=next((x for x in rows if x["_mono"]>=latest["_mono"]-seconds and x["_mono"]<latest["_mono"]),None)
    return prior,latest


def derived(s, history):
    r,d = s.get("redis") or {},s.get("db") or {}
    h,m = number(r.get("keyspace_hits")),number(r.get("keyspace_misses"))
    bh,br = number(d.get("blks_hit")),number(d.get("blks_read"))
    old,new = recent_pair(history,"redis",60)
    hr,mr = (delta_rate(old,new,k,"run_id") if r else None for k in ("keyspace_hits","keyspace_misses"))
    olddb,newdb = recent_pair(history,"db",60)
    tr,rb = (delta_rate(olddb,newdb,k,"stats_reset") if d and olddb and newdb and olddb.get("server_started")==newdb.get("server_started") else None
             for k in ("xact_commit","xact_rollback"))
    a,b = recent_pair(history,"statements",60)
    # Optional extension counters can be reset independently, decreasing totals are rejected.
    qr = delta_rate(a,b,"calls") if s.get("statements") and d and olddb and newdb and olddb.get("server_started")==newdb.get("server_started") else None
    return dict(redis_hit_pct=percentage(h,h+m) if h is not None and m is not None else None,
                redis_recent_pct=percentage(hr,hr+mr) if hr is not None and mr is not None else None,
                redis_hits_sec=hr,redis_misses_sec=mr,
                db_hit_pct=percentage(bh,bh+br) if bh is not None and br is not None else None,
                db_transactions_sec=tr+rb if tr is not None and rb is not None else None,
                db_queries_sec=qr)


def lines_for(tab,s,history,width,sort_mode=0,unicode_ok=True,window=60):
    lines=[]
    def add(text="",color=0):
        lines.append((str(text),color))
    def section(name):
        add(" "+name+" "+("-"*max(0,width-len(name)-3)),1)
    def val(label,value,colour=0):
        add(" {:<24} {}".format(label,value),colour)
    def source(name):
        error=s.get("errors",{}).get(name)
        if error:
            val(name,error,3)
    def graph(section_name,key):
        series=[number((x.get(section_name) or {}).get(key)) for x in history
                if x["at"]>=s.get("at",0)-window]
        add(" "+spark(series,min(60,max(10,width-4)),unicode_ok),2)
        finite=[v for v in series if v is not None]
        if finite:
            val("avg / peak",fmt(sum(finite)/len(finite))+" / "+fmt(max(finite)))
    host,r,d,w=(s.get(k) or {} for k in ("host","redis","db","work"))
    x=derived(s,history)
    if tab==0:
        section("HOST")
        val("CPU",pct(host.get("cpu_pct"))+" "+bar(host.get("cpu_pct"))+" / "+str(host.get("cores","?"))+" cores")
        graph("host","cpu_pct")
        ram=percentage(host.get("ram_used"),host.get("ram_total"))
        val("RAM",size(host.get("ram_used"))+" / "+size(host.get("ram_total"))+" "+bar(ram))
        val("Load / disk", " ".join(fmt(v,2) for v in host.get("load",[]))+" / "+pct(percentage(host.get("disk_used"),host.get("disk_total"))))
        section("CACHE & DATABASE")
        val("Redis hits (60s)",pct(x["redis_recent_pct"])+" "+bar(x["redis_recent_pct"]),2)
        val("Redis memory",size(r.get("used_memory"))+" / "+size(r.get("maxmemory")))
        val("PG buffer hits",pct(x["db_hit_pct"])+" | tx/s "+fmt(x["db_transactions_sec"]))
        val("Active / lock waits",str(d.get("active","n/a"))+" / "+str(d.get("lock_waits","n/a")),3 if d.get("lock_waits") else 0)
        section("ANALYSIS")
        val("Pending / running",str(w.get("pending","n/a"))+" / "+str(w.get("running","n/a")))
        val("Analysis jobs/min",str(w.get("analysis_done_min","n/a")))
        docker=s.get("docker")
        if docker is not None:
            val("Containers running",str(sum(a["state"]=="running" for a in docker))+" / "+str(len(docker)))
        for k in ("host","discovery","redis","db","work","docker"): source(k)
    elif tab==1:
        section("REDIS / workspace-cache")
        val("Hit rate total",pct(x["redis_hit_pct"])+" "+bar(x["redis_hit_pct"]),2)
        val("Hit rate 60s",pct(x["redis_recent_pct"])+" "+bar(x["redis_recent_pct"]),2)
        ratios=[]
        for item in history:
            rr=item.get("redis") or {}
            if item["at"]>=s.get("at",0)-window and rr.get("run_id")==r.get("run_id"):
                hh,mm=number(rr.get("keyspace_hits")),number(rr.get("keyspace_misses"))
                ratios.append(percentage(hh,hh+mm) if hh is not None and mm is not None else None)
        add(" "+spark(ratios,min(60,max(10,width-4)),unicode_ok),2)
        val("Hits / misses per sec",fmt(x["redis_hits_sec"])+" / "+fmt(x["redis_misses_sec"]))
        for key in ("keyspace_hits","keyspace_misses","keys","evicted_keys","expired_keys",
                    "instantaneous_ops_per_sec","connected_clients","rejected_connections"):
            val(key,str(r.get(key,"n/a")),3 if key=="evicted_keys" and r.get(key) else 0)
        for key in ("used_memory","used_memory_peak","maxmemory"):
            val(key,size(r.get(key)))
        val("Policy",r.get("maxmemory_policy","n/a"))
        val("Memory fragmentation",fmt(r.get("mem_fragmentation_ratio"),2))
        graph("redis","used_memory")
        source("redis")
        add("Redis counters exclude browser and Django local cache.",4)
    elif tab==2:
        section("POSTGRESQL")
        val("Buffer hit rate",pct(x["db_hit_pct"])+" "+bar(x["db_hit_pct"]),2)
        val("Transactions/sec 60s",fmt(x["db_transactions_sec"]))
        val("SQL calls/sec 60s",fmt(x["db_queries_sec"]))
        for key in ("active","numbackends","lock_waits","slow_queries","deadlocks","temp_files","blks_hit","blks_read"):
            val(key,str(d.get(key,"n/a")),3 if key in ("lock_waits","deadlocks") and d.get(key) else 0)
        val("Temp bytes",size(d.get("temp_bytes")))
        scan=s.get("scan") or {}
        val("Database size",size(scan.get("db_bytes")))
        val("Index / seq scans",str(scan.get("idx_scan","n/a"))+" / "+str(scan.get("seq_scan","n/a")))
        section("WEB TIMING (last 60s, sampled logs)")
        web=s.get("web") or {}
        val("Mean / p95 ms",fmt(web.get("mean_ms"))+" / "+fmt(web.get("p95_ms")))
        val("SQL ms / query count",fmt(web.get("sql_mean_ms"))+" / "+fmt(web.get("queries_mean")))
        val("Log samples",str(web.get("samples","n/a")))
        for k in ("db","scan","statements","web"): source(k)
    elif tab==3:
        section("DOCKER  CPU / RAM / restarts / OOM")
        rows=s.get("docker") or []
        if sort_mode==1:
            rows=sorted(rows,key=lambda a: -(a.get("cpu_pct") or 0))
        elif sort_mode==2:
            rows=sorted(rows,key=lambda a: -(a.get("mem_pct") or 0))
        else:
            rows=sorted(rows,key=lambda a:a["service"])
        add(" {:<23} {:>8} {:>8} {:>6} {}".format("SERVICE","CPU","RAM %","RST","STATE"),4)
        for a in rows:
            colour=3 if a.get("oom") or a["state"] not in ("running","exited") or "unhealthy" in a["status"] else 0
            add(" {:<23} {:>8} {:>8} {:>6} {}{}".format(a["service"][:23],pct(a.get("cpu_pct")),
                pct(a.get("mem_pct")),fmt(a.get("restarts"),0),a["status"]," OOM" if a.get("oom") else ""),colour)
            add("   RAM {} | block I/O {} | net I/O {} | PIDs {}".format(a.get("mem") or "n/a",
                a.get("block_io") or "n/a",a.get("net_io") or "n/a",a.get("pids") or "n/a"),4)
        source("docker");source("discovery")
    else:
        section("ANALYSIS / job counts (not unique messages)")
        for key in ("pending","running","analysis_done_min","dead_hour","messages_est","incidents_est"):
            val(key,str(w.get(key,"n/a")))
        section("RABBITMQ")
        rb=s.get("rabbit") or {}
        for key in ("queues","ready","unacked","consumers"):
            val(key,str(rb.get(key,"n/a")))
        section("SUMMARY / warmup")
        summary=s.get("summary") or {}
        val("Total / ready",str(summary.get("total","n/a"))+" / "+str(summary.get("ready","n/a")))
        val("Dirty",str(summary["total"]-summary["ready"]) if "total" in summary and "ready" in summary else "n/a")
        warm=s.get("warm") or {}
        for key in ("at","rows","duration_ms","hours","limit"):
            val(key,str(warm.get(key,"n/a")))
        for k in ("work","rabbit","summary","warm"): source(k)
    return lines


def flattened(s, history):
    row={"time":datetime.datetime.fromtimestamp(s["at"],datetime.timezone.utc).isoformat()}
    for key,value in s.items():
        if isinstance(value,dict):
            for name,v in value.items():
                if not name.startswith("_") and isinstance(v,(str,int,float,bool,type(None))):
                    row[key+"."+name]=v
    row.update(derived(s,history))
    return row


def private_open(path):
    fd=os.open(str(path),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    return os.fdopen(fd,"w",encoding="utf-8",newline="")


def export_history(history, path, kind):
    with private_open(path) as f:
        if kind=="json":
            json.dump(history,f,ensure_ascii=False,indent=2)
        else:
            # Long-form schema retains container rows and all metrics without changing headers.
            writer=csv.writer(f)
            writer.writerow(("time","section","metric","value"))
            for i,s in enumerate(history):
                csv_rows(writer,s,history[:i+1])


def csv_rows(writer,s,history):
    row=flattened(s,history)
    at=row.pop("time")
    for key,value in sorted(row.items()):
        group,sep,metric=key.partition(".")
        writer.writerow((at,group if sep else "derived",metric if sep else group,value))
    for container in s.get("docker") or []:
        for key,value in container.items():
            if key not in ("id","name","service"):
                writer.writerow((at,"docker:"+container["name"],key,value))


class UI:
    def __init__(self,collector,colour):
        self.c=collector
        self.colour=colour
        self.tab=self.scroll=self.sort=0
        self.window=60
        self.message=""
        self.quit=False

    def key(self,key):
        if key in ("q","Q","\x03"): self.quit=True
        elif key in "12345" and len(key)==1: self.tab=int(key)-1;self.scroll=0
        elif key in ("\t","RIGHT"): self.tab=(self.tab+1)%5;self.scroll=0
        elif key=="LEFT": self.tab=(self.tab-1)%5;self.scroll=0
        elif key=="UP": self.scroll=max(0,self.scroll-1)
        elif key=="DOWN": self.scroll+=1
        elif key in ("s","S"): self.sort=(self.sort+1)%3
        elif key in ("p","P"):
            self.c.paused=not self.c.paused;self.c.wake.set()
        elif key in ("r","R"):
            self.c.force.set();self.c.wake.set()
        elif key=="+":
            self.c.interval=max(2,self.c.interval-1);self.c.wake.set()
        elif key=="-":
            self.c.interval=min(60,self.c.interval+1);self.c.wake.set()
        elif key in ("h","H"):
            self.window={60:300,300:900,900:60}[self.window]
        elif key in ("e","E"):
            _,history=self.c.view()
            stem="mice-top-"+datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            try:
                export_history(history,Path(stem+".csv"),"csv")
                export_history(history,Path(stem+".json"),"json")
                self.message="Saved "+stem+".csv / .json"
            except OSError:
                self.message="Export failed (path/permissions)"

    def frame(self,width,height,unicode_ok):
        if width<36 or height<6:
            return [("MICE TOP - enlarge terminal; Q quits",3)][:height]
        s,h=self.c.view()
        age=max(0,time.time()-s.get("at",time.time()))
        status="PAUSED" if self.c.paused else ("LIVE" if s else "collecting")
        top=" MICE TOP | {} | {}s | age {}s | {}m".format(status,self.c.interval,int(age),self.window//60)
        tabs=" ".join("[{} {}]".format(i+1,t) if i==self.tab else "{} {}".format(i+1,t) for i,t in enumerate(TABS))
        content=lines_for(self.tab,s,h,width,self.sort,unicode_ok,self.window) if s else [(" Collecting metrics...",4)]
        available=max(1,height-4)
        self.scroll=min(self.scroll,max(0,len(content)-available))
        footer=" Q quit | 1-5 Tab arrows | P R H S E +/- | {}/{}".format(
            min(len(content),self.scroll+available),len(content))
        body=content[self.scroll:self.scroll+available]
        return [(top,1),(tabs,2)]+body+[("",0)]*(available-len(body))+[(self.message,4),(footer,1)]


def curses_ui(ui):
    import curses
    def main(screen):
        try: curses.curs_set(0)
        except curses.error: pass
        screen.keypad(True)
        screen.timeout(200)
        pairs=False
        if ui.colour and curses.has_colors():
            try:
                curses.start_color()
                try: curses.use_default_colors(); bg=-1
                except curses.error: bg=curses.COLOR_BLACK
                for i,colour in enumerate((curses.COLOR_CYAN,curses.COLOR_GREEN,curses.COLOR_YELLOW,curses.COLOR_WHITE),1):
                    curses.init_pair(i,colour,bg)
                pairs=True
            except curses.error: pass
        keymap={curses.KEY_UP:"UP",curses.KEY_DOWN:"DOWN",curses.KEY_LEFT:"LEFT",curses.KEY_RIGHT:"RIGHT"}
        while not ui.quit:
            height,width=screen.getmaxyx()
            screen.erase()
            for y,(line,colour) in enumerate(ui.frame(width,height,True)):
                if y>=height: break
                attr=curses.color_pair(colour) if pairs and colour else 0
                try: screen.addnstr(y,0,line,max(0,width-1),attr)
                except (curses.error,UnicodeError): pass
            screen.noutrefresh();curses.doupdate()
            k=screen.getch()
            if k in keymap: ui.key(keymap[k])
            elif 0<=k<256: ui.key(chr(k))
    curses.wrapper(main)


def ansi_ui(ui):
    import termios
    import tty
    fd=sys.stdin.fileno()
    settings=termios.tcgetattr(fd)
    colours={1:"36",2:"32",3:"33",4:"37"}
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
        while not ui.quit:
            width,height=shutil.get_terminal_size((80,24))
            frame=ui.frame(width,height,False)
            out=["\x1b[H"]
            for line,colour in frame:
                if ui.colour and colour: out.append("\x1b["+colours[colour]+"m")
                out.append(line[:max(0,width-1)]+"\x1b[0m\x1b[K\r\n")
            out.append("\x1b[J")
            # Avoid scrolling on the last terminal row.
            sys.stdout.write("".join(out).replace("\r\n\x1b[J","\x1b[J"))
            sys.stdout.flush()
            if select.select([fd],[],[],.2)[0]:
                data=os.read(fd,32).decode("ascii","ignore")
                arrows={"\x1b[A":"UP","\x1b[B":"DOWN","\x1b[C":"RIGHT","\x1b[D":"LEFT"}
                if data in arrows: ui.key(arrows[data])
                else:
                    for k in data:
                        if k!="\x1b": ui.key(k)
    finally:
        termios.tcsetattr(fd,termios.TCSADRAIN,settings)
        sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()


def plain(s,history):
    for tab in range(5):
        for line,_ in lines_for(tab,s,history,80,unicode_ok=False):
            print(line)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project",default="mice",help="Compose project label")
    p.add_argument("--interval",type=int,default=2)
    p.add_argument("--once",action="store_true")
    p.add_argument("--csv",nargs="?",const="",help="Record samples to a new CSV; optional filename")
    p.add_argument("--json",nargs="?",const="",help="Export final rolling history to a new JSON file")
    p.add_argument("--no-color",action="store_true")
    p.add_argument("--ansi",action="store_true",help="Use ANSI/termios instead of curses")
    args=p.parse_args(argv)
    if not 2<=args.interval<=60: p.error("interval must be 2..60 seconds")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*",args.project): p.error("invalid project")
    if sys.version_info<(3,7): p.error("Python 3.7+ required")
    c=Collector(args.project,args.interval)
    stem="mice-top-"+datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    stream=None
    logging_stop=threading.Event()
    logger=None
    def record():
        last=None
        while not logging_stop.is_set():
            _,history=c.view()
            for i,s in enumerate(history):
                if last is None or s["at"]>last:
                    csv_rows(writer,s,history[:i+1]);last=s["at"]
            stream.flush()
            logging_stop.wait(.5)
        _,history=c.view()
        for i,s in enumerate(history):
            if last is None or s["at"]>last:
                csv_rows(writer,s,history[:i+1]);last=s["at"]
    try:
        if args.csv is not None:
            stream=private_open(Path(args.csv or stem+".csv"))
            writer=csv.writer(stream)
            writer.writerow(("time","section","metric","value"))
        if args.once or not (sys.stdin.isatty() and sys.stdout.isatty()):
            s=c.collect()
            plain(s,[s])
            if stream: csv_rows(writer,s,[s])
        else:
            c.start()
            if stream:
                logger=threading.Thread(target=record,daemon=True);logger.start()
            ui=UI(c,not args.no_color)
            if not args.ansi:
                try:
                    import curses
                except ImportError:
                    args.ansi=True
            if args.ansi: ansi_ui(ui)
            else:
                try: curses_ui(ui)
                except curses.error: ansi_ui(ui)
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print("MICE TOP: file or terminal unavailable ({})".format(type(exc).__name__),file=sys.stderr)
        return 1
    finally:
        c.stop.set();c.wake.set();logging_stop.set()
        if logger: logger.join()
        if stream: stream.close()
        if args.json is not None:
            _,history=c.view()
            try: export_history(history,Path(args.json or stem+".json"),"json")
            except OSError: print("MICE TOP: JSON export failed",file=sys.stderr)
    return 0


if __name__=="__main__":
    try: locale.setlocale(locale.LC_ALL,"")
    except locale.Error: pass
    sys.exit(main())
