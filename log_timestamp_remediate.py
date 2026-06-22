#!/usr/bin/env python3
"""
Log Timestamp Compliance Check + Auto-Remediation

Checks that 'service timestamps log datetime msec localtime show-timezone' is set
on every device in a testbed. Devices that FAIL are automatically remediated and
re-checked. Results are written to a timestamped CSV report.

Optimised re-run workflow:
    1. Run --dry-run to check all devices and produce a CSV (no config changes).
    2. Run --from-csv pointing at that CSV to remediate only the FAIL/ERROR devices,
       skipping devices that already passed — no wasted SSH connections.

Usage:
    python log_timestamp_remediate.py                              # check + remediate, 5 workers
    python log_timestamp_remediate.py testbed/testbed2.yaml
    python log_timestamp_remediate.py --dry-run                    # check only, no changes
    python log_timestamp_remediate.py --save                       # write memory after fix
    python log_timestamp_remediate.py --workers 10 -v
    python log_timestamp_remediate.py --from-csv files/.../log_timestamp_compliance_*.csv
    python log_timestamp_remediate.py --devices router1,router2

Changelog:
    v1.0  2026-06-22  Initial release
                      - Parallel execution via ProcessPoolExecutor with as_completed streaming
                      - Isolated per-device worker processes (no shared pyATS state)
                      - Two-phase check: initial check → remediate on FAIL → re-check
                      - FIX_CMD constant: 'service timestamps log datetime msec localtime show-timezone'
                      - argparse CLI: testbed, --workers, --dry-run, --save, -v
                      - CSV report with full per-device result schema
                      - Timestamped output directory: files/{date}/log_timestamp_check/
                      - --save issues 'write memory' after confirmed PASS (initial or post-fix)
                      - pyATS/unicon/genie loggers suppressed in worker processes
                      - Graceful error handling — worker exceptions converted to ERROR result dicts

    v1.1  2026-06-22  Optimised targeted re-run
                      - --from-csv: reads a previous CSV, targets only FAIL/ERROR devices
                      - --devices: comma-separated list for explicit device targeting
                      - _devices_from_csv() helper with testbed intersection guard
                      - Eliminates redundant SSH connections to already-compliant devices

    v1.2  2026-06-23  Sequential run numbering for CSV files
                      - CSV files now prefixed with a zero-based run number:
                        0_log_timestamp_compliance_*.csv (first run / dry-run)
                        1_log_timestamp_compliance_*.csv (follow-up / remediation)
                      - _next_run_number() scans the output directory for existing
                        {N}_* files and auto-increments — no manual tracking needed
                      - Timestamp retained alongside prefix for precise run timing
"""

import sys
import os
import csv
import re
import logging
import argparse
from datetime import datetime
from concurrent.futures import ProcessPoolExecutor, as_completed

logging.basicConfig(stream=sys.stdout, level=logging.INFO, format='%(message)s')
log = logging.getLogger()


def status_symbol(status):
    """Return a compact console symbol for a compliance status."""
    return {
        'PASS': '✓',
        'FAIL': '✗',
        'ERROR': '✗',
        'N/A': '—',
        '': '',
        None: '',
    }.get(status, '?')


def banner(title):
    """Small local fallback for pyATS-style section banners."""
    line = '*' * (len(title) + 8)
    return f"{line}\n*** {title} ***\n{line}"


def load_testbed(path):
    """Load a pyATS/Genie testbed with a friendly dependency error."""
    try:
        from genie.testbed import load
    except ImportError as exc:
        raise SystemExit(
            "Missing required dependency: genie/pyATS. Install dependencies with:\n"
            "  python3 -m pip install -r requirements.txt\n"
            "or install in a virtual environment before running this tool."
        ) from exc
    return load(path)


FIX_CMD = 'service timestamps log datetime msec localtime show-timezone'


# ── Core check ────────────────────────────────────────────────────────────────

def check_log_timestamps(device):
    """
    PASS requires all four keywords in 'service timestamps log':
        datetime, localtime, show-timezone, msec

    Returns dict: timestamps_config, datetime_mode, localtime, show_timezone,
                  msec, sample_log_entry, status, message
    """
    result = {
        'timestamp': datetime.now().isoformat(),
        'timestamps_config': None,
        'datetime_mode': False,
        'localtime': False,
        'show_timezone': False,
        'msec': False,
        'sample_log_entry': None,
        'status': 'FAIL',
        'message': '',
    }
    issues = []

    try:
        raw = device.execute('show running-config | include service timestamps')
        ts_log_line = None
        for line in raw.splitlines():
            line = line.strip()
            if re.match(r'service timestamps log', line):
                ts_log_line = line
                break

        if ts_log_line:
            result['timestamps_config'] = ts_log_line
            result['datetime_mode'] = bool(re.search(r'\bdatetime\b', ts_log_line))
            result['localtime'] = bool(re.search(r'\blocaltime\b', ts_log_line))
            result['show_timezone'] = bool(re.search(r'\bshow-timezone\b', ts_log_line))
            result['msec'] = bool(re.search(r'\bmsec\b', ts_log_line))

            if not result['datetime_mode']:
                mode = 'uptime' if 'uptime' in ts_log_line else 'unknown'
                issues.append(f"Timestamps mode is '{mode}', not 'datetime'")
            if not result['localtime']:
                issues.append("'localtime' not configured (logs will show UTC)")
            if not result['show_timezone']:
                issues.append("'show-timezone' not configured")
            if not result['msec']:
                issues.append("'msec' not configured")
        else:
            issues.append("'service timestamps log' not configured (default: uptime)")

    except Exception as e:
        result['status'] = 'ERROR'
        result['message'] = f'Failed to retrieve timestamps config: {e}'
        return result

    try:
        log_output = device.execute('show logging | include %')
        for line in reversed(log_output.splitlines()):
            line = line.strip()
            if '%' in line and len(line) > 10:
                result['sample_log_entry'] = line
                break
    except Exception:
        pass

    if not issues:
        result['status'] = 'PASS'
        result['message'] = 'Log timestamps OK — datetime msec localtime show-timezone all configured'
    else:
        result['status'] = 'FAIL'
        result['message'] = '; '.join(issues)

    return result


# ── Remediation ───────────────────────────────────────────────────────────────

def remediate_device(device):
    """Push the compliance fix to running-config. Returns (success, error_str)."""
    try:
        device.configure(FIX_CMD)
        return True, None
    except Exception as e:
        return False, str(e)


# ── Per-device worker (runs in its own process) ───────────────────────────────

def process_device(device_name, testbed_path, dry_run, save):
    """
    Fully isolated worker — loads its own testbed instance so there is no shared
    pyATS/unicon state with other workers. Returns a plain dict (picklable).
    """
    # Suppress noisy pyATS/unicon loggers inside the worker process
    for _name in ('pyats', 'genie', 'unicon', 'ats'):
        logging.getLogger(_name).setLevel(logging.CRITICAL)

    result = {
        'device': device_name,
        'connection_error': None,
        'initial_status': 'ERROR',
        'initial_config': None,
        'initial_message': '',
        'remediation_attempted': False,
        'remediation_error': None,
        'final_status': 'N/A',
        'final_config': None,
        'final_message': '',
        'save_status': 'N/A',
        'sample_log_entry': None,
    }

    try:
        testbed = load_testbed(testbed_path)
        device = testbed.devices[device_name]
    except Exception as e:
        result['connection_error'] = f'Testbed load failed: {e}'
        return result

    try:
        device.connect(
            learn_hostname=True,
            init_exec_commands=[],
            init_config_commands=[],
            log_stdout=False,
        )
    except Exception as e:
        result['connection_error'] = str(e)
        return result

    try:
        initial = check_log_timestamps(device)
        result['initial_status'] = initial['status']
        result['initial_config'] = initial['timestamps_config']
        result['initial_message'] = initial['message']
        result['sample_log_entry'] = initial['sample_log_entry']

        if initial['status'] == 'FAIL' and not dry_run:
            result['remediation_attempted'] = True
            ok, err = remediate_device(device)
            if not ok:
                result['remediation_error'] = err
            else:
                post = check_log_timestamps(device)
                result['final_status'] = post['status']
                result['final_config'] = post['timestamps_config']
                result['final_message'] = post['message']
                if post['sample_log_entry']:
                    result['sample_log_entry'] = post['sample_log_entry']

        elif initial['status'] == 'FAIL' and dry_run:
            result['final_message'] = 'dry-run: remediation skipped'

        # Save running-config if requested and device is confirmed PASS
        if save:
            is_pass = (
                result['initial_status'] == 'PASS' or result['final_status'] == 'PASS'
            )
            if is_pass:
                try:
                    out = device.execute('write memory')
                    result['save_status'] = 'ok' if any(
                        kw in out.lower() for kw in ('ok', 'bytes copied', '[ok]')
                    ) else 'unknown'
                except Exception as e:
                    result['save_status'] = f'error: {e}'
            else:
                result['save_status'] = 'skipped (not PASS)'

    except Exception as e:
        result['connection_error'] = (result['connection_error'] or '') + f'; runtime error: {e}'
    finally:
        try:
            device.disconnect()
        except Exception:
            pass

    return result


# ── Console output (runs only in main process) ────────────────────────────────

def print_device_result(r):
    sym_init = status_symbol(r['initial_status'])
    sym_final = status_symbol(r['final_status']) if r['final_status'] not in ('N/A', '') else ''
    lines = [
        f"\n{'='*60}",
        f"Device: {r['device']}",
        f"{'='*60}",
    ]
    if r['connection_error'] and r['initial_status'] == 'ERROR':
        lines.append(f"  Connection Error:  {r['connection_error']}")
    else:
        lines.append(f"  Initial Status:   {sym_init} {r['initial_status']}  — {r['initial_message']}")
        lines.append(f"  Initial Config:   {r['initial_config'] or 'Not configured'}")
        if r['remediation_attempted']:
            if r['remediation_error']:
                lines.append(f"  Remediation:      ✗ FAILED — {r['remediation_error']}")
            else:
                lines.append(f"  Remediation:      ✓ Applied '{FIX_CMD}'")
                lines.append(f"  Final Status:     {sym_final} {r['final_status']}  — {r['final_message']}")
                lines.append(f"  Final Config:     {r['final_config'] or 'Not configured'}")
                lines.append(f"  Save:             {r['save_status']}")
        elif r['final_message']:
            lines.append(f"  Note:             {r['final_message']}")
        if r['sample_log_entry']:
            lines.append(f"  Sample Log:       {r['sample_log_entry']}")
    print('\n'.join(lines))


# ── Summary table ─────────────────────────────────────────────────────────────

def print_summary_table(all_results):
    w = 95
    print(f"\n{'='*w}")
    print("LOG TIMESTAMP COMPLIANCE SUMMARY")
    print(f"{'='*w}")
    print(f"{'Device':<30} {'Initial':<9} {'Remediated':<12} {'Final':<9} {'Save':<10} Notes")
    print(f"{'-'*w}")

    total = passed = failed = errors = remediated = 0
    for name, r in sorted(all_results.items()):
        total += 1
        sym = status_symbol(r['initial_status'])
        remediated_col = 'Yes' if r['remediation_attempted'] and not r['remediation_error'] else (
            'Error' if r['remediation_error'] else 'No'
        )
        final_col = r['final_status'] if r['final_status'] != 'N/A' else '—'
        save_col = r['save_status'] if r['save_status'] != 'N/A' else '—'

        if r['connection_error'] and r['initial_status'] == 'ERROR':
            notes = f"Conn failed: {r['connection_error'][:40]}"
            errors += 1
        else:
            notes = r['initial_message'][:40] if r['initial_status'] != 'PASS' else ''
            if r['initial_status'] == 'PASS':
                passed += 1
            elif r['final_status'] == 'PASS':
                passed += 1
                remediated += 1
            elif r['initial_status'] == 'ERROR':
                errors += 1
            else:
                failed += 1

        print(f"{name:<30} {sym} {r['initial_status']:<7} {remediated_col:<12} {final_col:<9} {save_col:<10} {notes}")

    print(f"{'='*w}")
    print(f"\nTotal: {total}  |  ✓ Pass/Fixed: {passed}  |  ✗ Fail: {failed}  |  ✗ Error: {errors}  |  Remediated: {remediated}")
    print(f"{'='*w}\n")


# ── CSV output ────────────────────────────────────────────────────────────────

CSV_FIELDS = [
    'device', 'initial_status', 'initial_config', 'initial_message',
    'remediation_attempted', 'remediation_error',
    'final_status', 'final_config', 'final_message',
    'save_status', 'sample_log_entry', 'connection_error',
]


def write_csv(path, all_results):
    with open(path, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction='ignore')
        writer.writeheader()
        for r in sorted(all_results.values(), key=lambda x: x['device']):
            writer.writerow(r)


def _next_run_number(output_dir):
    max_n = -1
    if os.path.isdir(output_dir):
        for fname in os.listdir(output_dir):
            m = re.match(r'^(\d+)_', fname)
            if m:
                max_n = max(max_n, int(m.group(1)))
    return max_n + 1


def _devices_from_csv(csv_path, known_names):
    """
    Read a previous run's CSV and return device names that still need attention —
    those where initial_status is FAIL/ERROR or final_status is not PASS.
    Intersects with known_names to guard against stale entries.
    """
    needs_attention = set()
    total_in_csv = 0
    try:
        with open(csv_path, newline='') as f:
            for row in csv.DictReader(f):
                total_in_csv += 1
                initial = row.get('initial_status', '').strip().upper()
                final   = row.get('final_status',   '').strip().upper()
                if initial in ('FAIL', 'ERROR') or final not in ('PASS', 'N/A', ''):
                    needs_attention.add(row.get('device', '').strip())
    except Exception as e:
        log.error(f"Could not read --from-csv file: {e}")
        return list(known_names)

    targeted = [n for n in known_names if n in needs_attention]
    log.info(f"  CSV contained {total_in_csv} device(s); "
             f"{len(needs_attention)} needed attention; "
             f"{len(targeted)} matched testbed.")
    return targeted


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description='Log timestamp compliance check + auto-remediation')
    parser.add_argument('testbed', nargs='?', default='testbed/testbed.yaml',
                        help='Path to testbed YAML (default: testbed/testbed.yaml)')
    parser.add_argument('--workers', type=int, default=5,
                        help='Concurrent device workers (default: 5)')
    parser.add_argument('--dry-run', action='store_true',
                        help='Check only — do not apply any fixes')
    parser.add_argument('--save', action='store_true',
                        help='Issue write memory after successful remediation')
    parser.add_argument('--from-csv', metavar='PATH',
                        help='Re-run only FAIL/ERROR devices from a previous CSV report')
    parser.add_argument('--devices', metavar='NAME,...',
                        help='Comma-separated list of specific device names to process')
    parser.add_argument('-v', '--verbose', action='store_true',
                        help='Enable debug logging')
    args = parser.parse_args()

    if args.from_csv and args.devices:
        parser.error('--from-csv and --devices are mutually exclusive')

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    log.info(banner("LOG TIMESTAMP COMPLIANCE CHECK"))
    log.info(f"Testbed:  {args.testbed}")
    log.info(f"Workers:  {args.workers}")
    log.info(f"Mode:     {'dry-run (check only)' if args.dry_run else 'check + remediate'}")
    log.info(f"Save:     {'yes (write memory after fix)' if args.save else 'no'}\n")

    testbed = load_testbed(args.testbed)
    device_names = [dev.name for dev in testbed]
    log.info(f"Loaded testbed '{testbed.name}' — {len(device_names)} device(s)")

    if args.from_csv:
        log.info(f"Targeting failures from: {args.from_csv}")
        device_names = _devices_from_csv(args.from_csv, device_names)
        log.info(f"Targeting {len(device_names)} device(s) for follow-up run")
    elif args.devices:
        requested = [d.strip() for d in args.devices.split(',') if d.strip()]
        device_names = [n for n in requested if n in set(device_names)]
        skipped = set(requested) - set(device_names)
        if skipped:
            log.info(f"  Skipped (not in testbed): {', '.join(sorted(skipped))}")
        log.info(f"Targeting {len(device_names)} specific device(s)")

    if not device_names:
        log.info("No devices to process. Exiting.")
        return

    today = datetime.now().strftime('%Y-%m-%d')
    output_dir = os.path.join('files', today, 'log_timestamp_check')
    os.makedirs(output_dir, exist_ok=True)

    all_results = {}

    log.info(f"\nDispatching {len(device_names)} device(s) across {args.workers} worker process(es)...")
    for name in device_names:
        log.info(f"  → Connecting to: {name}")

    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(process_device, name, args.testbed, args.dry_run, args.save): name
            for name in device_names
        }
        completed = 0
        for future in as_completed(futures):
            name = futures[future]
            try:
                result = future.result()
            except Exception as e:
                log.error(f"Unhandled worker error for {name}: {e}")
                result = {
                    'device': name,
                    'connection_error': str(e),
                    'initial_status': 'ERROR',
                    'initial_config': None,
                    'initial_message': str(e),
                    'remediation_attempted': False,
                    'remediation_error': None,
                    'final_status': 'N/A',
                    'final_config': None,
                    'final_message': '',
                    'save_status': 'N/A',
                    'sample_log_entry': None,
                }
            all_results[result['device']] = result
            completed += 1
            log.info(f"\n[{completed}/{len(device_names)}] Received result for {result['device']}")
            print_device_result(result)

    print_summary_table(all_results)

    run_n = _next_run_number(output_dir)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    csv_path = os.path.join(output_dir, f'{run_n}_log_timestamp_compliance_{ts}.csv')
    write_csv(csv_path, all_results)
    log.info(f"CSV report saved to: {csv_path}\n")


if __name__ == '__main__':
    main()
