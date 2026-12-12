# Market-Data Application Boundary

- Own typed market refresh outcomes, accepted scored-input assembly and application-level data-plane orchestration. Freeze construction belongs to `local_score/LocalFreezeBuilder`, reached through `scoring_inputs` ports.
- Depend on application ports, recommendation/freeze use cases, runtime scheduling contracts, and domain values. External suppliers, persistence, and clocks must remain injected.
- Do not import `infra`, Flask, Web adapters, or perform hidden network/database construction. Preserve local-first publication and explicit degraded input quality.
- Run input and scheduling checks in `tests/recommendation/runtime/unit` and `tests/recommendation/runtime/integration` alongside the E3/E4/E5/E6/E7 contracts.
