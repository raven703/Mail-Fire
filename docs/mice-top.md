# MICE TOP — terminal diagnostics

Host-only, read-only monitor for Python 3.7+ on Linux (including Astra and WSL).
No pip, network, Docker image build or service restart. Requires Docker access
(the same privilege as docker stats), psql inside db, redis-cli inside
workspace-cache and rabbitmqctl inside rabbitmq. Select the Compose project by
Docker labels; default is mice. Run from the installation directory:

    ./monitor-performance.sh
    ./monitor-performance.sh --project mice --interval 5
    ./monitor-performance.sh --once
    ./monitor-performance.sh --csv
    ./monitor-performance.sh --csv /path/to/new.csv --json /path/to/new.json
    ./monitor-performance.sh --ansi
    ./monitor-performance.sh --no-color

1–5 select Overview, Cache, Database, Docker, Analysis; Tab/left/right switch
tabs, Up/Down scroll, S cycles Docker sort (service, CPU, RAM), P pause,
R force refresh (also while paused), H changes graph history (1/5/15 min),
+/- changes interval (2–60 seconds), E exports rolling CSV and JSON, Q exits.
Curses uses differential terminal refresh; ANSI/termios is the fallback.
For narrow terminals use scrolling; non-TTY defaults to a single plain snapshot.

Fast samples: host /proc, Redis INFO and pg_stat_database. Container statistics
at least five seconds apart; work, projection, RabbitMQ, web and optional
pg_stat_statements at least 20 seconds apart. A slow collector can extend
actual sampling intervals; the UI remains responsive. Database sessions are
read-only and have 700 ms statement and 150 ms lock timeouts (projection count
500 ms). Missing data or timeouts show n/a. No resets, cache clearing,
configuration writes, raw SQL text, mail bodies or credentials in reports.
Docker CPU percentage is per core; host CPU is normalized. Database row counts
are estimates except projection counters; queue counts are jobs, not distinct
letters. PostgreSQL transaction and SQL rates include monitor/other clients,
not only MICE Web. Redis counters exclude browser and Django local cache;
60-second ratios use available counter samples and need two observations.
Configured cache TTL is read from the workspace settings (default 15 seconds).
PostgreSQL buffer hit rate is not the same as disk cache. Web timing uses at
most 300 available log lines from the preceding minute, only fixed timing
records from messages/incidents; if SQL timing is disabled or not logged,
n/a is expected. pg_stat_statements is not enabled by this tool.

E writes a new 0600 CSV (long format: time, section, metric, value) and JSON
snapshot history in ~/.mice-top (outside the clean Git checkout); no existing
files overwritten. Explicit CLI export paths are also supported.
--csv records each sample during the session; --json exports the final rolling
history. The rolling history is at most 15 minutes / 1000 samples. Reports
contain operational metadata and should remain inside the trusted network.

The launcher and Python source are included in full offline exports and
checksum-verified update tool payloads. Application VERSION remains unchanged:
this is a host-only diagnostic utility, not a new running application image.
Existing builds may be reused by prepare-update.sh; no rebuild is needed just
to run the script.

Lightweight unit tests:
    python3 -m unittest discover -s scripts -p test_monitor_performance.py

Real terminal, Docker/Redis/PostgreSQL and Astra acceptance must be performed on
a host with running MICE. No full-service load test is part of this change.
