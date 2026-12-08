**Dry runs write nothing, CI runs in parallel on Linux, and releases create GitHub Releases.**
`recall install --dry-run` and `recall autopilot --dry-run` no longer write `cache/rc-scans.json`,
and `roots.discover()` skips rewriting that cache on cache hits. CI now splits lint and smoke jobs
in parallel on `ubuntu-latest` with uv caching, blobless clones and PR concurrency cancellation,
moving the macOS smoke check to a nightly workflow so macOS runner starvation no longer fails `main`
or stalls PRs for 15 minutes. The Release workflow now creates the GitHub Release from
`CHANGELOG.md` (marked Latest) after publishing to PyPI.
