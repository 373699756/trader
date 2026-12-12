# Runtime Application Boundary

- Own scheduling, cadence, source and strategy lanes, latest-wins workers, resource orchestration, shutdown deadlines, and typed runtime status.
- Depend only on application ports, application freeze/research collaborators, domain values, and explicitly injected callables or resources.
- Do not import business `infra`, Flask, Web adapters, or construct external clients. Shared technical primitives follow the symbol-aware boundary in `tests/helpers/shared/module_boundaries.py`. SQLite observation permits only `SQLiteActivity`, `SQLiteObservation`, and `IndependentSQLiteWork`, which count scoped operations without opening a database. Connection/session and SQL capabilities remain forbidden. Keep queue wait, vendor attempts, validation, persistence, publication, cancellation, and shutdown timing observable as separate stages.
- Run scheduling, worker, shutdown and runtime contract checks together in `tests/recommendation/runtime/`.
