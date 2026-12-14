# Independent mail uploads and size refusals

The browser submits a bounded multipart request per selected file, preserving
the server-issued delivery ID and file index. An HTTP 413 or application
validation error is local to the file. A lost response/timeout is marked
unconfirmed, not rejected or automatically retried, because acceptance may
have committed. The result counts files accepted for processing, not completed
analyses. ZIP results are asynchronous and visible in import history.

The existing 50 MiB default message and 51 MiB default Nginx limits remain.
Actual application/SMTP limits depend on deployment settings. With JavaScript
disabled the native form remains limited by one HTTP request.

ZIP uses a new isolated parser operation (deploy runtime and parser together).
The parser first validates archive-wide member count, names, duplicates,
symlinks, expansion and compression ratio, including refused members.
Archive-wide failures reject the entire archive. Individually oversized, empty,
encrypted and unsupported files are refused; valid mail files are saved in
one fenced transaction along with metadata-only refusal records. Corruption
and transport/output-budget failures fail closed. No extraction to disk.

SMTP uses the existing aiosmtpd protocol and its SIZE/DATA limit. The wrapper
records 552 replies during MAIL/DATA from authorized sources, including refusals
before handle_DATA, without saving bodies or making fake Message/MailEvent rows.
The protocol still refuses oversized mail; the sending MTA must handle the
failure. If the sender never attempts transmission after seeing EHLO SIZE,
the collector cannot count it. Database outages can prevent recording a
refusal; a warning is logged and the 552 reply remains unchanged. Other SMTP
reply codes are not part of this size-refusal counter.

Import history separates accepted and rejected; SMTP settings and Live show
the retained size-refusal count and recent rate independently of accepted
deliveries. Rejection metadata follows the existing audit retention interval;
there is no migration or change to accepted delivery semantics.

Local acceptance: mixed multi-file upload with a rejected item in the middle,
actual Nginx 413, network failure, ZIP safety limits, SMTP loopback MAIL SIZE
and oversized DATA followed by a valid message, history and live rate.
No real mail or production delivery required.
