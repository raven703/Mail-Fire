# Astra Linux 1.7.5 deployment compatibility

Observed on amd64, kernel 6.1.50-1-generic, Docker 24.0.2 Astra, Compose plugin 2.27.1. Do not upgrade/restart the shared Docker daemon or modify GRUB/LSM configuration. Adding an LSM boot parameter caused a boot failure in the test environment.

## Security
Landlock stays enabled by default; explicit MICE_LANDLOCK_ENABLED=false is a reduced-isolation compatibility mode for trusted synthetic tests only, not approval for production mail. Seccomp, limits, nonroot UID and read-only mounts remain. Pass the flag to isolated helpers; warnings go to stderr, stdout is JSON only. Do not log raw helper stderr containing message content or secrets. Validate full isolation before production.

## Offline builder integration (PR #44, not yet in main)
The installed archive came from main 1c1f55a and the separate offline builder. These requirements must be implemented in that builder before publishing a new bundle:
- Keep one persistent project name and credentials; resume interrupted install safely without duplicating data or restoring over an existing installation. No global Docker cleanup.
- Initialize shared resources volume before workers start: as root in db container, mkdir -p /mice-metrics/samples and chmod 1777 /mice-metrics/samples. Verify write access from worker UID 10001. DB readiness alone did not guarantee directory creation.
- Keep all internal networks internal; frontend and SMTP only attach to edge as well as default. Include SMTP even if the source deployment has no SMTP container, deriving the image and sanitized environment from publisher, using the native collect_smtp command, TLS directory (empty by default, no private keys exported), native healthcheck, local publication 127.0.0.1:12525:2525. Escape shell variables as $$state in generated Compose. SMTP must not relay. Require explicit trusted source IPs and TLS policy.
- Parameterize frontend bind address/port and DJANGO_ALLOWED_HOSTS; local-only defaults. Configure exact DNS name or IP without port in allowed hosts. Recreate frontend after web recreation if Nginx retains old upstream IP.
- All lifecycle scripts must use the same project and all chosen overrides. Start/restart must be project-scoped. On intermittent empty Docker start errors, inspect service status and retry failed starts only with bounded retries; never blindly repeat migration/config restoration. Compose 2.27.1 must accept generated config.
- Verify generated images actually contain the updated sandbox modules, including parser and OCR variants; do not rebuild or download heavy model dependencies unnecessarily.
- Acceptance: checksum/load, migrate, restore config, 23 baseline services plus SMTP, healthy metrics, host HTTP GET 200, SMTP greeting 220 and source allowlist refusal/acceptance, 20 synthetic messages received and analyzed, attachments and OCR tested independently. Test restart and persistence. Document remaining DEAD tasks separately; recovery UI belongs to its own PR.

Observed manual fixes: parser preflight and isolated helper probe succeeded after forwarding the flag and moving print to stderr; network_denied=true, database_secret=null, uid=10001. SMTP accepted 20 messages after edge network and source allowlist configuration. New messages appeared processed after sandbox fix; full acceptance not established. Docker start failures remain unexplained. No kernel changes recommended.
