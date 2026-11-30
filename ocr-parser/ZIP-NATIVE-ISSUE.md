# ZIP-native extraction follow-up (issue #51)

The former native ZIP extraction failure was caused by the old external scanner
reserving virtual memory beyond the existing 3 GiB RLIMIT_AS.
The Python API replacement removes that executable; current functional tests
require successful native ZIP extraction. Resource limits are not relaxed.
See `../docs/DETECT-SECRETS.md` for current validation.
