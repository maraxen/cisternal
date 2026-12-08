# cisternal-core

Standard-library-only core package for the Praxia / Bathos / Xtrax parity and unit-pack toolchain.

**Platform support:** **Unix-only** (requires POSIX `fcntl.lockf` record locking and POSIX path semantics; Windows is not supported).

## Contents

- `cisternal_core.pack` — `alynxr.unit_pack/1` (`tar.zst+frame-index/1`) atomic unit packer, completion stamps, and POSIX `fcntl.lockf` concurrency guard.
- `cisternal_core.probe` — JAX-free `ProbeRecord` dataclass and claim-validity contract (`claims.py`, `contract_version` / `probe_contract_version == "3.0"`).
- `cisternal_core.compare` — Comparison-backend protocol (raw statistics only; `achieved_kinds` rejected) and optional `numpy` / `stats` backends.
- `cisternal_core.schemas` — Published Bathos parity JSON Schemas (`cell_evidence.v1.json`, `parity_declaration.v1.json`, `parity_report.v1.json`, `parity_result.v1.json`).

## Optional extras

- `cisternal-core[numpy]` — NumPy comparison backend (raw-byte bitwise, elementwise `within_tolerance`, Pearson/Spearman/Kendall with CIs, `ci_within_margin` bootstrap equivalence).
- `cisternal-core[stats]` — Adds SciPy for `tost` (Two One-Sided Tests) distributional equivalence.
