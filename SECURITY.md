# Security

BareosManager can change Bareos configuration and catalog data. Treat it like an admin console.

- Always set tokens (`--token`, `--operator-token`, `--viewer-token`) and put HTTPS in front (see README). Prefer systemd credentials over env files.
- Do not expose it to the internet.
- Report vulnerabilities privately via GitHub "Security advisories" (Report a vulnerability) rather than public issues.
- Use the "Report a vulnerability" button on the [Security tab](https://github.com/anp713/bareosmanager/security). Please do not post vulnerability details in public issues.
