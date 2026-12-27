# Automatic responses do not become manual submissions

The composite runner used one `phaseN.model.out` for every provider and its
manual fallback. An automatic process could exit nonzero after writing a valid
bundle. If later automatic providers were unavailable, the manual runner then
accepted that failed response as `manual-existing-output`. A normal pipeline
could report completion and publish it without anyone submitting a manual
response. A fresh workspace per phase did not isolate attempts inside it.

Each automatic provider dispatch now gets a newly created directory under its
runner workspace. Its response path and, for Codex, last-message path belong to
that attempt. Failed responses remain available for diagnostics, but cannot
supply or replace the canonical manual input. Repeated providers also receive
distinct destinations. Successful results identify their own response path;
the pipeline still applies its existing parse, source, approval and quality
gates before publishing. Manual/mock runners retain their existing behavior. An automatic subprocess
timeout records a failed attempt (exit 124) and continues the configured
fallback order. The timeout diagnostic excludes command arguments and partial
output, which could contain the prompt or an unfinished response. Invalid UTF-8
in an automatic response or its process output records exit 65 and continues
the same fallback order without attempting to publish a replacement-decoded
response. If an executable disappears or cannot be launched after the CLI
availability check, the attempt records exit 127 (missing) or 126 (cannot
execute) and the configured fallback continues. The diagnostic excludes the
operating-system exception text. Other process I/O errors and artifact read or
write failures still surface normally rather than becoming provider failures.
When no explicit provider list or phase override takes precedence, an invalid
role-provider JSON map (including a non-object map or a non-string/non-null
current phase value) fails the dispatch with exit 20 and no provider attempts.
The diagnostic omits the raw configuration. A missing, null or empty phase
value in a valid mapping keeps the existing default/priority behavior.

A pre-existing canonical manual bundle remains usable under the pipeline's
existing input-snapshot checks. This is not authentication of who wrote a file,
a migration or audit of historical canonical bundles, or protection against a
same-user uncooperative writer. No provider access policy or literary quality
threshold is changed. Real authenticated providers have not been exercised by
this change.

`tests/test_provider_attempt_outputs.py` uses only local Python, synthetic
content and mocked provider process results. It covers failed and empty
responses, preservation of deliberate manual input, current successful output,
repeated Codex attempts, source denial, and full phase publication/recovery
through the default fallback chain. The existing manual resume tests remain
part of the full regression suite.

## Practice consulted

Python's subprocess documentation separates captured output from a successful
return code. Its `tempfile.mkdtemp` creates an actual unique directory rather
than merely suggesting a name. This patch applies that standard-library
isolation pattern; no upstream code or dependency was copied. Directories are
retained, consistent with this repository's existing diagnostic retention.
The MIT-licensed pip project also maps process-launch exceptions to command
errors; this runner preserves its own fallback order with a sanitized reason
rather than exposing the original exception. Pydantic Settings likewise
reports parsing errors in explicit complex environment settings instead of
silently switching settings. This runner applies that fail-fast principle
without adding a dependency.

- https://docs.python.org/3.12/library/subprocess.html#subprocess.CompletedProcess
- https://docs.python.org/3.12/library/subprocess.html#exceptions
- https://docs.python.org/3.12/library/tempfile.html#tempfile.mkdtemp
- https://github.com/pypa/pip/blob/4a58567566995695d5b3ca5c7699316cc92a30c0/src/pip/_internal/cli/main_parser.py#L110-L115
- https://github.com/pydantic/pydantic-settings/blob/533010f0509559a6d4bc44ea72f721e69e23f77b/pydantic_settings/sources/base.py#L724-L736
