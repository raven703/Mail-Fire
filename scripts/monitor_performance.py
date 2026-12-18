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
 AND "value"->>'cache_ttl' ~ '^(1[0-5]|[1-9])$' THEN ("value"->>'cache_ttl')::int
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


# The render tree uses runs of terminal cells, so colour can communicate the
# state of a single metric without colouring an entire table row.
NORMAL, CYAN, GREEN, YELLOW, MUTED, RED, ACTIVE, BOLD, BLUE = range(9)


def clean(value):
    # Terminal data is never interpreted as an escape sequence. Keep every
    # dynamic character to one cell so truncation and columns stay predictable.
    import unicodedata
    return "".join(ch if ch.isprintable() and
                   not unicodedata.combining(ch) and
                   unicodedata.east_asian_width(ch) not in ("W", "F")
                   else "?" for ch in str(value))


def row(*parts):
    return [(clean(part[0]), part[1]) if isinstance(part, tuple)
            else (clean(part), NORMAL) for part in parts]


def line_text(line):
    return "".join(text for text, _ in line)


def width_of(line):
    return sum(len(text) for text, _ in line)


def fit(line, width, pad=False):
    result = []
    remaining = max(0, width)
    for text, style in line:
        if remaining <= 0:
            break
        result.append((text[:remaining], style))
        remaining -= len(text[:remaining])
    if pad and remaining:
        result.append((" " * remaining, NORMAL))
    return result


def joined(left, right, width):
    return fit(left, width, True) + right


def value(v):
    return "n/a" if v is None or v == "" else str(v)


def measure(v, warn=75, crit=90, inverse=False):
    n = number(v)
    if n is None:
        return MUTED
    if inverse:
        return RED if n < crit else YELLOW if n < warn else GREEN
    return RED if n >= crit else YELLOW if n >= warn else GREEN


def alert(v):
    n = number(v)
    return MUTED if n is None else RED if n > 0 else GREEN


def meter(v, width, unicode_ok):
    n = number(v)
    filled = 0 if n is None else max(0, min(width, int(n / 100 * width + .5)))
    on, off = ("━", "┄") if unicode_ok else ("#", ".")
    return on * filled + off * (width - filled)


def metric(label, val, width, style=NORMAL):
    val = clean(value(val))
    # Align values on the right, but give long values as much room as possible.
    label = clean(label)
    left = min(len(label), max(1, width - len(val) - 1))
    gap = max(1, width - left - len(val))
    return fit(row((label[:left], MUTED), " " * gap, (val, style)), width)


def gauge(label, n, width, unicode_ok, val=None, inverse=False):
    style = measure(n, 95, 80, True) if inverse else measure(n)
    val = clean(val if val is not None else pct(n))
    label_width = min(len(label), max(1, width - len(val) - 3))
    bar_width = width - label_width - len(val) - 2
    if bar_width < 4:
        return metric(label, val, width, style)
    return row((label[:label_width], MUTED), " ", (meter(n, bar_width, unicode_ok), style),
               " ", (val, style))


def panel(title, width, body, unicode_ok, tone=CYAN):
    tl,tr,bl,br,h,v = "┌┐└┘─│" if unicode_ok else "++++-|"
    header = " " + clean(title) + " "
    header = header[:max(0,width-2)]
    top = row((tl + header + h * max(0,width-2-len(header)) + tr, tone))
    content = [top]
    for line in body:
        content.append(row((v, tone), " ") + fit(line, width-4, True) + row(" ", (v, tone)))
    content.append(row((bl + h * (width-2) + br, tone)))
    return content


def panels(width, unicode_ok, blocks):
    # At common 80+ column widths two independent panels fit; narrow SSH
    # clients get a single column without losing metrics.
    result = []
    columns = 2 if width >= 76 else 1
    for i in range(0, len(blocks), columns):
        pair = blocks[i:i+columns]
        if len(pair) == 1:
            title, render = pair[0]
            result.extend(panel(title,width,render(width-4),unicode_ok))
            continue
        lw=(width-1)//2
        rw=width-1-lw
        lt, lr=pair[0]
        rt, rr=pair[1]
        lbody,rbody=lr(lw-4),rr(rw-4)
        height=max(len(lbody),len(rbody))
        left=panel(lt,lw,lbody+[[]]*(height-len(lbody)),unicode_ok)
        right=panel(rt,rw,rbody+[[]]*(height-len(rbody)),unicode_ok)
        result.extend(joined(a, row(" ")+b,lw) for a,b in zip(left,right))
    return result


def history_rows(label, series, width, unicode_ok, suffix="", formatter=None):
    finite=[v for v in series if v is not None]
    # Compress the entire selected history window into graph cells instead
    # of dropping its older samples on narrow terminals.
    points=series
    count=max(1,width)
    if len(points)>count:
        compressed=[]
        for i in range(count):
            bucket=[v for v in points[i*len(points)//count:(i+1)*len(points)//count] if v is not None]
            compressed.append(sum(bucket)/len(bucket) if bucket else None)
        points=compressed
    graph=spark(points,count,unicode_ok)
    render=formatter or (lambda v:fmt(v)+suffix)
    return [row((label, MUTED), " ", (str(len(finite))+(" sample" if len(finite)==1 else " samples"), BLUE)),
            row((graph, CYAN)),
            metric("avg / peak", (render(sum(finite)/len(finite))+" / "+
                   render(max(finite))) if finite else "n/a", width, CYAN)]


def source_rows(s, keys, width):
    results=[]
    for key in keys:
        err=s.get("errors",{}).get(key)
        if err:
            results.append(fit(row((key+": ", YELLOW), (err, YELLOW)), width))
        elif key in s.get("sampled",{}):
            age=max(0,int(time.time()-s["sampled"][key]))
            if age>30:
                results.append(metric(key+" sample age", str(age)+" s", width, YELLOW))
    return results


def docker_state(a):
    state=a.get("state","unknown")
    status=a.get("status","")
    if a.get("oom"):
        return "OOM", RED
    if "unhealthy" in status:
        return "unhealthy", RED
    if state=="running":
        if "(healthy)" in status:
            return "healthy", GREEN
        if "starting" in status:
            return "starting", YELLOW
        return "running", GREEN
    if state=="exited" and a.get("service")=="migrate" and "Exited (0)" in status:
        return "done", MUTED
    return state, RED if state in ("exited","dead","restarting") else YELLOW


def docker_rows(s,sort_mode):
    rows=s.get("docker") or []
    if sort_mode==1:
        return sorted(rows,key=lambda a: (-(number(a.get("cpu_pct")) or 0),a["service"]))
    if sort_mode==2:
        return sorted(rows,key=lambda a: (-(number(a.get("mem_pct")) or 0),a["service"]))
    return sorted(rows,key=lambda a:a["service"])


def docker_columns(width):
    # Responsive, fixed-width table. Less-used I/O columns only appear when
    # the terminal can actually display them; D opens them at any width.
    if width<44:
        return [("service","SERVICE",max(7,width-23)),("cpu","CPU",6),
                ("ram","RAM %",6),("state","STATE",8)]
    cols=[("service","SERVICE",17),("cpu","CPU",7),("ram","RAM %",7),("state","STATE",10)]
    if width>=49:
        cols.insert(3,("rst","RST",4))
    if width>=68:
        cols.insert(2,("mem","RAM USED / LIMIT",18))
    if width>=77:
        cols.insert(4,("bar","RAM",min(14,width-69)))
    if width>=91:
        cols.insert(-1,("pids","PIDs",5))
    if width>=142:
        cols.insert(-1,("block","BLOCK I/O",20))
        cols.insert(-1,("net","NET I/O",20))
    total=sum(sz for _,_,sz in cols)+len(cols)-1
    if total<width:
        cols[0]=("service","SERVICE",min(23,17+width-total))
    return cols


def docker_table_row(a, cols, unicode_ok, selected=False):
    state,style=docker_state(a)
    vals={
        "service": (a.get("service","?"), ACTIVE if selected else BOLD),
        "cpu": (pct(a.get("cpu_pct")), CYAN if a.get("cpu_pct") is not None else MUTED),
        "ram": (pct(a.get("mem_pct")), measure(a.get("mem_pct"))),
        "mem": (value(a.get("mem")), NORMAL),
        "bar": ("", measure(a.get("mem_pct"))),
        "rst": (fmt(a.get("restarts"),0), alert(a.get("restarts"))),
        "state": (state, style),
        "pids": (value(a.get("pids")), MUTED),
        "block": (value(a.get("block_io")), MUTED),
        "net": (value(a.get("net_io")), MUTED),
    }
    cells=[]
    for key,label,w in cols:
        val,colour=vals[key]
        val=meter(a.get("mem_pct"),w,unicode_ok) if key=="bar" else clean(val)
        if len(val)>w:
            val=val[:w-1]+("…" if unicode_ok else "~")
        val=val.rjust(w) if key in ("cpu","ram","rst","pids") else val.ljust(w)
        cells.extend(row((val,colour)," "))
    return cells[:-1]


def docker_table_header(cols):
    cells=[]
    for key,label,w in cols:
        label=label.rjust(w) if key in ("cpu","ram","rst","pids") else label.ljust(w)
        cells.extend(row((label, MUTED)," "))
    return cells[:-1]


def docker_details(a, width, unicode_ok):
    state,style=docker_state(a)
    pairs=[
        ("Container",a.get("name",a.get("service","?")),BOLD),
        ("State",a.get("status",state),style),
        ("CPU (100%=1 core)",pct(a.get("cpu_pct")),CYAN if a.get("cpu_pct") is not None else MUTED),
        ("RAM",value(a.get("mem")),measure(a.get("mem_pct"))),
        ("Block I/O",value(a.get("block_io")),NORMAL),
        ("Net I/O",value(a.get("net_io")),NORMAL),
        ("PIDs",value(a.get("pids")),NORMAL),
        ("Restarts / OOM",fmt(a.get("restarts"),0)+" / "+("yes" if a.get("oom") else "no" if "oom" in a else "n/a"),style),
    ]
    if width>=76:
        half=(width-5)//2
        return panel("Selected: "+a["service"],width,
                     [joined(metric(*p[:2],half,p[2]),row(" ")+metric(*q[:2],width-5-half,q[2]),half)
                      for p,q in zip(pairs[::2],pairs[1::2])],unicode_ok)
    return panel("Selected: "+a["service"],width,
                 [metric(k,v,width-4,t) for k,v,t in pairs],unicode_ok)


def lines_for(tab,s,history,width,sort_mode=0,unicode_ok=True,window=60):
    host,r,d,w=(s.get(k) or {} for k in ("host","redis","db","work"))
    x=derived(s,history)
    def series(section,key):
        return [number((item.get(section) or {}).get(key)) for item in history
                if item["at"]>=s.get("at",0)-window]
    def fields(data, specs, width):
        return [metric(label, data.get(key), width, alert(data.get(key)) if warning else NORMAL)
                for label,key,warning in specs]
    def host_panel(n):
        ram=percentage(host.get("ram_used"),host.get("ram_total"))
        disk=percentage(host.get("disk_used"),host.get("disk_total"))
        return [gauge("CPU",host.get("cpu_pct"),n,unicode_ok),
                metric("Cores",host.get("cores"),n),
                gauge("RAM",ram,n,unicode_ok),
                metric("Used / total",size(host.get("ram_used"))+" / "+size(host.get("ram_total")),n),
                metric("Load", " / ".join(fmt(v,2) for v in host.get("load",[])) or "n/a",n),
                gauge("Disk",disk,n,unicode_ok)]+history_rows("CPU history",series("host","cpu_pct"),n,unicode_ok,"%")+history_rows("RAM history",series("host","ram_used"),n,unicode_ok,formatter=size)
    def cache_panel(n):
        return [gauge("Redis hit 60s",x["redis_recent_pct"],n,unicode_ok,inverse=True),
                metric("Redis memory",size(r.get("used_memory"))+" / "+size(r.get("maxmemory")),n),
                gauge("PG buffer hit",x["db_hit_pct"],n,unicode_ok,inverse=True),
                metric("DB tx/s",fmt(x["db_transactions_sec"]),n),
                metric("Active queries",d.get("active"),n),
                metric("Lock waits",d.get("lock_waits"),n,alert(d.get("lock_waits")))]
    def analysis_panel(n):
        return fields(w,[("Pending","pending",False),("Running","running",False),
                         ("Analysis jobs/min","analysis_done_min",False),("Dead in last hour","dead_hour",True)],n)
    def containers_panel(n):
        rows=s.get("docker")
        if rows is None:
            return [metric("Docker","n/a",n,MUTED)]
        counts=collections.Counter(docker_state(a)[0] for a in rows)
        return [metric("Running / total",str(sum(a.get("state")=="running" for a in rows))+" / "+str(len(rows)),n),
                metric("Healthy",counts["healthy"],n,GREEN),
                metric("Unhealthy / OOM",str(counts["unhealthy"])+" / "+str(counts["OOM"]),n,RED if counts["unhealthy"] or counts["OOM"] else GREEN),
                metric("Restarted",sum((number(a.get("restarts")) or 0)>0 for a in rows),n)]
    def cache_efficiency(n):
        ratios=[]
        for item in history:
            rr=item.get("redis") or {}
            if item["at"]>=s.get("at",0)-window and rr.get("run_id")==r.get("run_id"):
                hh,mm=number(rr.get("keyspace_hits")),number(rr.get("keyspace_misses"))
                ratios.append(percentage(hh,hh+mm) if hh is not None and mm is not None else None)
        return [gauge("Total hit rate",x["redis_hit_pct"],n,unicode_ok,inverse=True),
                gauge("60s hit rate",x["redis_recent_pct"],n,unicode_ok,inverse=True),
                metric("Hits / sec",fmt(x["redis_hits_sec"]),n,GREEN),
                metric("Misses / sec",fmt(x["redis_misses_sec"]),n),
                metric("Hits / misses",value(r.get("keyspace_hits"))+" / "+value(r.get("keyspace_misses")),n)]+history_rows("Total hit rate history",ratios,n,unicode_ok,"%")
    def cache_memory(n):
        used=number(r.get("used_memory"));maximum=number(r.get("maxmemory"))
        return [gauge("Memory",percentage(used,maximum) if used is not None and maximum else None,n,unicode_ok),
                metric("Used / max",size(used)+" / "+size(maximum),n),
                metric("Peak",size(r.get("used_memory_peak")),n),
                metric("Policy",r.get("maxmemory_policy"),n),
                metric("Fragmentation",fmt(r.get("mem_fragmentation_ratio"),2),n)]+history_rows("Memory history",series("redis","used_memory"),n,unicode_ok,formatter=size)
    def db_activity(n):
        return [gauge("Buffer hit",x["db_hit_pct"],n,unicode_ok,inverse=True),
                metric("Transactions/s 60s",fmt(x["db_transactions_sec"]),n),
                metric("SQL calls/s 60s",fmt(x["db_queries_sec"]),n)]+fields(d,[("Active","active",False),("Connections","numbackends",False),("Lock waits","lock_waits",True),("Slow queries","slow_queries",True)],n)
    def db_storage(n):
        scan=s.get("scan") or {}
        return [metric("Database size",size(scan.get("db_bytes")),n),
                metric("Index / seq scans",value(scan.get("idx_scan"))+" / "+value(scan.get("seq_scan")),n),
                metric("Temp bytes",size(d.get("temp_bytes")),n)]+fields(d,[("Deadlocks","deadlocks",True),("Temp files","temp_files",False),("Blocks hit","blks_hit",False),("Blocks read","blks_read",False)],n)
    def web_panel(n):
        web=s.get("web") or {}
        return [metric("Mean / p95 ms",fmt(web.get("mean_ms"))+" / "+fmt(web.get("p95_ms")),n),
                metric("SQL mean ms",fmt(web.get("sql_mean_ms")),n),
                metric("Mean query count",fmt(web.get("queries_mean")),n),
                metric("Log samples",web.get("samples"),n)]
    def summary_panel(n):
        summary=s.get("summary") or {}
        total,ready=number(summary.get("total")),number(summary.get("ready"))
        return [gauge("Ready",percentage(ready,total) if ready is not None and total else None,n,unicode_ok,inverse=True),
                metric("Total / ready",value(summary.get("total"))+" / "+value(summary.get("ready")),n),
                metric("Dirty",fmt(total-ready,0) if total is not None and ready is not None else "n/a",n),
                metric("Messages est.",w.get("messages_est"),n),
                metric("Incidents est.",w.get("incidents_est"),n)]
    if tab==0:
        blocks=[("SYSTEM",host_panel),("CACHE / DATABASE",cache_panel),
                ("ANALYSIS · jobs",analysis_panel),("CONTAINERS",containers_panel)]
        sources=("host","discovery","redis","db","work","docker")
    elif tab==1:
        blocks=[("REDIS · hit rate",cache_efficiency),("MEMORY",cache_memory),
                ("KEYSPACE",lambda n: fields(r,[("Keys","keys",False),("Evicted","evicted_keys",True),
                    ("Expired","expired_keys",False)],n)+[metric("Configured TTL",value((s.get("options") or {}).get("cache_ttl"))+" s",n)]),
                ("CONNECTIONS",lambda n: fields(r,[("Commands/s","instantaneous_ops_per_sec",False),
                    ("Clients","connected_clients",False),("Rejected","rejected_connections",True)],n))]
        sources=("redis","options")
    elif tab==2:
        blocks=[("POSTGRESQL · activity",db_activity),("STORAGE",db_storage),("WEB TIMING · 60s logs",web_panel),
                ("QUERY HISTORY",lambda n: history_rows("Active queries",series("db","active"),n,unicode_ok))]
        sources=("db","scan","statements","web")
    elif tab==3:
        cols=docker_columns(width)
        return [docker_table_header(cols)]+[docker_table_row(a,cols,unicode_ok) for a in docker_rows(s,sort_mode)]+source_rows(s,("docker","discovery"),width)
    else:
        blocks=[("ANALYSIS · jobs, not unique messages",analysis_panel),
                ("RABBITMQ",lambda n: fields(s.get("rabbit") or {},[("Queues","queues",False),("Ready","ready",False),
                    ("Unacked","unacked",False),("Consumers","consumers",False)],n)),
                ("WORKSPACE SUMMARY",summary_panel),
                ("WARMUP",lambda n: fields(s.get("warm") or {},[("Last run","at",False),("Rows","rows",False),
                    ("Duration ms","duration_ms",False),("Hours","hours",False),("Limit","limit",False)],n))]
        sources=("work","rabbit","summary","warm")
    result=panels(width,unicode_ok,blocks)
    if tab==1:
        result.append(row(("Redis counters exclude browser and Django local cache.",MUTED)))
    result.extend(source_rows(s,sources,width))
    return result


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
        self.selected=0
        self.detail=False
        self.window=60
        self.message=""
        self.quit=False

    def change_tab(self,tab):
        self.tab=tab
        self.scroll=0

    def key(self,key):
        if key in ("q","Q","\x03"): self.quit=True
        elif len(key)==1 and key in "12345": self.change_tab(int(key)-1)
        elif key in ("\t","RIGHT"): self.change_tab((self.tab+1)%5)
        elif key=="LEFT": self.change_tab((self.tab-1)%5)
        elif key in ("UP","DOWN","PAGEUP","PAGEDOWN"):
            delta={"UP":-1,"DOWN":1,"PAGEUP":-10,"PAGEDOWN":10}[key]
            if self.tab==3:
                self.selected=max(0,self.selected+delta)
            else:
                self.scroll=max(0,self.scroll+delta)
        elif key in ("s","S") and self.tab==3:
            self.sort=(self.sort+1)%3
            self.selected=self.scroll=0
        elif key in ("d","D") and self.tab==3:
            self.detail=not self.detail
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

    def footer(self,width,unicode_ok):
        arrows="↑↓" if unicode_ok else "Up/Down"
        controls=[("1–5" if unicode_ok else "1-5","tabs"),(arrows,"move" if self.tab==3 else "scroll")]
        if self.tab==3:
            controls.extend([("S","sort"),("D","details")])
        controls.extend([("P","pause"),("R","refresh"),("H","history"),
                         ("E","export"),("+/-","interval"),("Q","quit")])
        lines=[]
        current=[]
        for key,label in controls:
            item=row((key,ACTIVE),(" "+label,MUTED))
            if current and width_of(current)+2+width_of(item)>width:
                lines.append(current)
                current=[]
            current+=row("  ")+item if current else item
        if current:
            lines.append(current)
        return lines

    def docker_frame(self,s,width,height,unicode_ok):
        if height<4:
            return [row(("Enlarge terminal to view containers",YELLOW))][:height]
        rows=docker_rows(s,self.sort)
        self.selected=min(self.selected,max(0,len(rows)-1))
        detail=docker_details(rows[self.selected],width,unicode_ok) if self.detail and rows else []
        # At very short terminal heights, keep the table usable rather than
        # letting an optional detail panel consume the entire viewport.
        if len(detail)>height-5:
            detail=[row(("D details: enlarge terminal for complete values",YELLOW))]
        warning=source_rows(s,("docker","discovery"),width-2)
        warning=warning[:1] if height>6 else []
        tl,tr,bl,br,h,v="┌┐└┘─│" if unicode_ok else "++++-|"
        sort_name=("service","CPU","RAM")[self.sort]
        counts=collections.Counter(docker_state(a)[0] for a in rows)
        title=" CONTAINERS  {} running / {}  |  sort: {} ".format(
            sum(a.get("state")=="running" for a in rows),len(rows),sort_name)
        if len(title)>width-2:
            title=" CONTAINERS  {}  |  {} ".format(len(rows),sort_name)
        title=title[:width-2]
        header=row((tl+title+h*max(0,width-2-len(title))+tr,CYAN))
        inner=width-2
        cols=docker_columns(inner)
        def inside(line):
            return row((v,CYAN))+fit(line,inner,True)+row((v,CYAN))
        # Two headers, one border, optional warning and details are fixed.
        available=max(1,height-3-len(detail)-len(warning))
        if self.selected<self.scroll:
            self.scroll=self.selected
        elif self.selected>=self.scroll+available:
            self.scroll=self.selected-available+1
        self.scroll=max(0,min(self.scroll,max(0,len(rows)-available)))
        visible=rows[self.scroll:self.scroll+available]
        content=[header,inside(docker_table_header(cols))]
        for i,a in enumerate(visible,self.scroll):
            content.append(inside(docker_table_row(a,cols,unicode_ok,i==self.selected)))
        if not rows:
            content.append(inside(row(("No container data",MUTED))))
        content.extend(inside([]) for _ in range(max(0,available-max(1,len(visible)))))
        content.extend(inside(a) for a in warning)
        position=" {}–{} / {} ".format(self.scroll+1 if rows else 0,self.scroll+len(visible),len(rows)) if unicode_ok else " {}-{}/{} ".format(self.scroll+1 if rows else 0,self.scroll+len(visible),len(rows))
        if counts["OOM"] or counts["unhealthy"]:
            position+=" | {} OOM / {} unhealthy ".format(counts["OOM"],counts["unhealthy"])
        position=position[:inner]
        content.append(row((bl+h*max(0,inner-len(position)),CYAN),
                           (position,RED if counts["OOM"] or counts["unhealthy"] else MUTED),(br,CYAN)))
        return (content+detail)[:height]

    def frame(self,width,height,unicode_ok):
        if width<36 or height<6:
            return [fit(row(("MICE TOP - enlarge terminal; Q quits",YELLOW)),width)][:height]
        s,h=self.c.view()
        age=max(0,time.time()-s.get("at",time.time()))
        status="PAUSED" if self.c.paused else ("LIVE" if s else "COLLECTING")
        logo=row((" MICE TOP ",ACTIVE), " ",(status,YELLOW if self.c.paused else GREEN if s else MUTED))
        info=row((" {}s  Age {}s  History {}m ".format(self.c.interval,int(age),self.window//60),MUTED))
        if width_of(logo)+width_of(info)>width:
            info=row((" {}s / {}s / {}m".format(self.c.interval,int(age),self.window//60),MUTED))
        top=fit(logo+row(" "*max(0,width-width_of(logo)-width_of(info)))+info,width)
        names=TABS if width>=70 else ("Home","Cache","DB","Docker","Jobs")
        tabs=[]
        for i,t in enumerate(names):
            label="{} {}".format(i+1,t)
            # Reverse video + literal brackets on the current tab preserve
            # identification even when --no-color or monochrome is used.
            label="[{}]".format(label) if i==self.tab else " "+label+" "
            tabs+=row((label,ACTIVE if i==self.tab else CYAN)," ")
        if width_of(tabs)>width:
            tabs=[part for part in tabs if part[0]!=" "]
        if width_of(tabs)>width:
            tabs=[]
            for i,t in enumerate(("O","R","DB","D","A")):
                tabs+=row(("[{} {}]" if i==self.tab else " {} {} ").format(i+1,t),ACTIVE if i==self.tab else CYAN)
        footer=self.footer(width,unicode_ok)
        if self.message and height>=10:
            footer.insert(0,fit(row((self.message,BLUE)),width))
        available=max(1,height-2-len(footer))
        if self.tab==3 and s:
            body=self.docker_frame(s,width,available,unicode_ok)
        else:
            content=lines_for(self.tab,s,h,width,self.sort,unicode_ok,self.window) if s else [row(("Collecting metrics...",MUTED))]
            if len(content)>available:
                # Reserve a visible scroll marker so clipped panels are never
                # mistaken for missing metrics.
                available_body=max(1,available-1)
                self.scroll=min(self.scroll,max(0,len(content)-available_body))
                body=content[self.scroll:self.scroll+available_body]
                body.append(row((" {}-{}/{}  |  {} scroll".format(self.scroll+1,self.scroll+len(body),len(content),"↑↓" if unicode_ok else "Up/Down"),MUTED)))
            else:
                self.scroll=0
                body=content[:available]
        frame=[top,fit(tabs,width)]+body+[[]]*max(0,available-len(body))+footer
        if not unicode_ok:
            frame=[[(text.encode("ascii","replace").decode("ascii"),style) for text,style in line] for line in frame]
        return [fit(line,width) for line in frame[:height]]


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
                for i,colour in ((CYAN,curses.COLOR_CYAN),(GREEN,curses.COLOR_GREEN),
                                 (YELLOW,curses.COLOR_YELLOW),(MUTED,curses.COLOR_WHITE),
                                 (RED,curses.COLOR_RED),(ACTIVE,curses.COLOR_CYAN),
                                 (BOLD,curses.COLOR_WHITE),(BLUE,curses.COLOR_BLUE)):
                    curses.init_pair(i,colour,bg)
                pairs=True
            except curses.error: pass
        unicode_ok="UTF" in (locale.getpreferredencoding(False) or "").upper()
        keymap={curses.KEY_UP:"UP",curses.KEY_DOWN:"DOWN",curses.KEY_LEFT:"LEFT",curses.KEY_RIGHT:"RIGHT",
                curses.KEY_PPAGE:"PAGEUP",curses.KEY_NPAGE:"PAGEDOWN"}
        while not ui.quit:
            height,width=screen.getmaxyx()
            screen.erase()
            for y,line in enumerate(ui.frame(max(1,width-1),height,unicode_ok)):
                x=0
                for segment,style in line:
                    if not segment:
                        continue
                    attr=curses.color_pair(style) if pairs and style else 0
                    if style==ACTIVE:
                        attr|=curses.A_REVERSE|curses.A_BOLD
                    elif style in (BOLD,RED,GREEN,YELLOW,CYAN):
                        attr|=curses.A_BOLD
                    elif style==MUTED and pairs:
                        attr|=curses.A_DIM
                    try: screen.addstr(y,x,segment,attr)
                    except (curses.error,UnicodeError): pass
                    x+=len(segment)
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
    colours={CYAN:"1;36",GREEN:"1;32",YELLOW:"1;33",MUTED:"2;37",RED:"1;31",
             ACTIVE:"1;7;36",BOLD:"1",BLUE:"34"}
    unicode_ok="UTF" in (sys.stdout.encoding or "").upper()
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
        while not ui.quit:
            width,height=shutil.get_terminal_size((80,24))
            frame=ui.frame(max(1,width-1),height,unicode_ok)
            out=["\x1b[H"]
            for i,line in enumerate(frame):
                for segment,style in line:
                    if ui.colour and style: out.append("\x1b["+colours[style]+"m")
                    elif style==ACTIVE: out.append("\x1b[7m")
                    elif style==BOLD: out.append("\x1b[1m")
                    out.append(segment+"\x1b[0m")
                out.append("\x1b[K")
                if i<len(frame)-1:
                    out.append("\r\n")
            out.append("\x1b[J")
            sys.stdout.write("".join(out))
            sys.stdout.flush()
            if select.select([fd],[],[],.2)[0]:
                data=os.read(fd,32).decode("ascii","ignore")
                arrows={"\x1b[A":"UP","\x1b[B":"DOWN","\x1b[C":"RIGHT","\x1b[D":"LEFT",
                        "\x1b[5~":"PAGEUP","\x1b[6~":"PAGEDOWN"}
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
        print("\n"+TABS[tab].upper())
        for line in lines_for(tab,s,history,80,unicode_ok=False):
            print(line_text(line).encode("ascii","replace").decode("ascii"))
        if tab==3:
            # One-shot reports are not constrained by viewport height. Retain
            # detailed I/O and process counters even on narrow terminals.
            for a in docker_rows(s,0):
                details="{}: {} | block I/O {} | net I/O {} | PIDs {} | OOM {}".format(
                    a["service"],value(a.get("status")),value(a.get("block_io")),
                    value(a.get("net_io")),value(a.get("pids")),value(a.get("oom")))
                print(clean(details).encode("ascii","replace").decode("ascii"))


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

