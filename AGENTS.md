# Project conventions

- After pushing, identify the GitHub Actions runs for the pushed commit in the
  destination repository and watch them through completion. Investigate failures,
  fix them within scope, and verify the replacement runs.

- Always use Redis itself for the message broker and cache in deployments,
  development examples, and benchmarks. Use `docker.io/library/redis:8`
  for bundled Compose files; do not substitute Valkey or another implementation.
- Preserve historical validation results with the broker actually measured;
  changing broker defaults does not revalidate earlier measurements.
