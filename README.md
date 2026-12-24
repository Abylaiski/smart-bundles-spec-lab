# Smart Bundles & Cart Upsell Engine - Executable Spec Lab

Interactive specification laboratory for Product Bee Module 5 (HW6: Technical Specification per GOST 34.602-89, Functional & Non-Functional Requirements, Given/When/Then acceptance criteria, and AI-agent review workflow).

- **Live Web Lab:** https://abylaiski.github.io/smart-bundles-spec-lab/
- **Full TZ (GOST 34.602-89):** [docs/TZ_GOST34_v1.1.md](docs/TZ_GOST34_v1.1.md)
- **Author:** Abylai Bakhtiyarov

## Why this project?

In Kazakhstan marketplaces (e.g., Kaspi), sellers often create bundles manually as separate static SKUs. That causes stock mismatches (overselling), rigid pricing, and slow catalog management. This project specifies and implements a **server-authoritative dynamic bundle pricing & atomic stock reservation engine** (`AOV +12-18%`, `p95 < 150 ms`, zero overselling).

## What is inside

1. `docs/TZ_GOST34_v1.1.md` - Complete GOST 34.602-89 specification with PRD vs TZ framing, FR/NFR (Runtime & Design-time with verifiable numbers), 10 Edge Cases, Out of Scope, SLA/warranty, and Diff `v1.0 -> v1.1`.
2. `engine/` - Thread-safe Python reference engine enforcing every invariant in TZ `v1.1`.
3. `tests/test_spec_gwt.py` - 18 `pytest` executable specification tests mapped 1-to-1 to `FR-*`, `NFR-*`, and `EC-*`.
4. `index.html` - Interactive single-page lab with:
   - Live Smart Bundle Cart Simulator (server pricing, tampered client price defense, concurrent buyer race condition, stock-out fallback)
   - GOST 34.602-89 Explorer & Traceability Matrix
   - In-browser 18-Test Spec Runner
   - Spec Linter (checks requirements against 5 lecture rules: numbers in NFR, vague words, Given/When/Then, Out of Scope, metadata)
   - Diff `v1.0 -> v1.1` (4 real gaps caught during AI-agent code/test generation)

## Run the 18 specification tests locally

```bash
python -m pytest -v
```
