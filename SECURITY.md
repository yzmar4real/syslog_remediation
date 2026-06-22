# Security Policy

## Sensitive data

Do not commit real device credentials, production testbed files, generated reports, logs, or environment files.

The `.gitignore` excludes common local files and generated output directories. Use `examples/testbed.example.yaml` as a template and keep real testbeds under `testbed/` locally.

## Operational safety

This tool can change network device configuration. Use `--dry-run` first, review the target devices, and run remediation only after confirming the scope.

Use `--save` carefully. It persists configuration changes by running `write memory` after a device is confirmed compliant.

## Reporting issues

If you find a security issue, avoid posting credentials, IP addresses, or private topology details in a public issue. Share a minimal sanitized reproduction instead.
