# Genomics Services Monitor

A tool for monitoring a set of [systemd](https://systemd.io/)-based services and feeding their status to the [BCCDC-PHL Genomics Services Monitor Site](https://github.com/BCCDC-PHL/genomics-services-monitor-site). 

## Usage
```
usage: genomics-services-monitor [-h] [--services-list SERVICES_LIST] [--service-status-outdir SERVICE_STATUS_OUTDIR] [--service-status-prefix SERVICE_STATUS_PREFIX]
                                 [--scan-interval-seconds SCAN_INTERVAL_SECONDS]

options:
  -h, --help            show this help message and exit
  --services-list SERVICES_LIST
  --service-status-outdir SERVICE_STATUS_OUTDIR
  --service-status-prefix SERVICE_STATUS_PREFIX
  --scan-interval-seconds SCAN_INTERVAL_SECONDS
```

The `--services-list` file is a CSV file with a `service_name` column (the name of a systemd user service) and a `log_path` column (the service's JSON Lines log, which may be left empty):

```
service_name,log_path
auto-fastq-symlink,/home/analysis/logs/auto-fastq-symlink.jsonl
illumina-uploader,
```

Every `--scan-interval-seconds` (default 60), the status of each service is written to `<outdir>/<prefix>_services.json`, and the last 100 lines of each service's log to `<outdir>/logs/<prefix>/<service_name>_log.json`. Files are replaced in a single step, so the site never reads a half-written file.

If a service can't be checked (for example, `systemctl` fails), the scan carries on with the other services. That service keeps its last known status, with the error in `check_error` and the time in `timestamp_check_failed`; both are removed once a check succeeds. An unexpected error in a whole scan is logged as a `scan_failed` event, and the next scan starts on schedule.

Tracebacks that older services write as plain lines after a log entry are attached to that entry as `exception`, the field newer services' log formatters use.

## Resource usage

Each service's status also includes its CPU and memory use:

| Field | |
|---|---|
| `memory_bytes` | Current memory use |
| `cpu_percent` | CPU use since the previous scan, as a percentage of one core (so it can be over 100) |
| `cpu_usage_nsec` | CPU time used so far, in nanoseconds |
| `tasks` | Processes and threads |
| `num_processes` | Processes (when read from `/proc`) |
| `main_pid`, `n_restarts` | The service's main process, and how many times systemd has restarted it |
| `metrics_source` | `systemd` or `procfs` |

systemd reports CPU and memory itself on hosts with cgroups v2. On cgroups v1 (e.g. RHEL 8) it can't for user services, so the collector adds them up from `/proc` over every process in the service's cgroup, which includes any subprocesses (e.g. a Nextflow head job). Memory is then the proportional set size (PSS), so memory shared between processes isn't counted twice, and CPU time includes subprocesses that have finished, once their parent has waited for them. Work submitted elsewhere (e.g. to SLURM) isn't counted. The values are empty when a service isn't running.

### History

Each scan also adds a sample to a rolling history per running service, in `<outdir>/metrics/<prefix>/<service_name>_metrics.jsonl`: `timestamp`, `memory_bytes`, `cpu_percent`, `tasks` and `main_pid`. The histories are [JSON Lines](https://jsonlines.org/): one sample per line, appended to the end of the file each scan. About once an hour, when the oldest sample is more than an hour past `--metrics-history-hours` (default 24; 0 turns the history off), the file is rewritten without the old samples. A service that isn't running, or couldn't be checked, gets no sample, so gaps show when there was nothing to measure. At one scan a minute, a day's history is about 150 KB per service.

With `--host-metrics`, the collector also records the host as a whole in `<outdir>/metrics/<prefix>/host_metrics.jsonl`: total and available memory and swap, the 1, 5 and 15-minute load averages, the number of CPUs, and CPU use across all CPUs (`cpu_percent`, 0-100). Only one collector per host needs to do this.

Histories written by earlier versions, as a JSON list in `*_metrics.json`, are converted to JSON Lines the first time and then removed.

## Tests

```
python -m unittest discover tests
```
