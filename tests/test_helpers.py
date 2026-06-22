import csv
import tempfile
import unittest
from pathlib import Path

import log_timestamp_remediate as remediation


class HelperTests(unittest.TestCase):
    def test_status_symbol_known_values(self):
        self.assertEqual(remediation.status_symbol('PASS'), '✓')
        self.assertEqual(remediation.status_symbol('FAIL'), '✗')
        self.assertEqual(remediation.status_symbol('ERROR'), '✗')
        self.assertEqual(remediation.status_symbol('N/A'), '—')

    def test_next_run_number_increments_existing_prefixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            self.assertEqual(remediation._next_run_number(path), 0)
            (path / '0_log_timestamp_compliance_20260622_120000.csv').write_text('')
            (path / '2_log_timestamp_compliance_20260622_130000.csv').write_text('')
            (path / 'not_a_report.csv').write_text('')
            self.assertEqual(remediation._next_run_number(path), 3)

    def test_devices_from_csv_targets_failures_errors_and_unfixed_devices(self):
        with tempfile.NamedTemporaryFile('w', newline='', suffix='.csv') as fh:
            writer = csv.DictWriter(fh, fieldnames=['device', 'initial_status', 'final_status'])
            writer.writeheader()
            writer.writerow({'device': 'router1', 'initial_status': 'PASS', 'final_status': 'N/A'})
            writer.writerow({'device': 'router2', 'initial_status': 'FAIL', 'final_status': 'PASS'})
            writer.writerow({'device': 'router3', 'initial_status': 'ERROR', 'final_status': 'N/A'})
            writer.writerow({'device': 'router4', 'initial_status': 'FAIL', 'final_status': 'FAIL'})
            writer.writerow({'device': 'stale-device', 'initial_status': 'FAIL', 'final_status': 'FAIL'})
            fh.flush()

            targeted = remediation._devices_from_csv(
                fh.name,
                known_names=['router1', 'router2', 'router3', 'router4'],
            )

        self.assertEqual(targeted, ['router2', 'router3', 'router4'])


if __name__ == '__main__':
    unittest.main()
