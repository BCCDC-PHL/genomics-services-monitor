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

## Tests

```
python -m unittest discover tests
```
