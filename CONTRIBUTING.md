# Contributing

Thank you for your interest in improving this project.

## Development setup

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements.txt
```

Optional developer tools:

```bash
python3 -m pip install black ruff pytest
```

## Before opening a pull request

Run the lightweight checks that do not require live network devices:

```bash
python3 -m py_compile log_timestamp_remediate.py
python3 log_timestamp_remediate.py --help
```

If you have access to a lab testbed, also run:

```bash
python3 log_timestamp_remediate.py testbed/testbed.yaml --dry-run
```

## Guidelines

- Do not commit real testbed files, credentials, device IPs, generated reports, or logs.
- Keep remediation commands explicit and easy to review.
- Prefer dry-run examples in documentation.
- Include clear verification notes for any behavior change.
