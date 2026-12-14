# Taparash

[![PyPI version](https://badge.fury.io/py/taparash.svg)](https://pypi.org/project/taparash/)
[![Python Version](https://img.shields.io/pypi/pyversions/taparash.svg)](https://pypi.org/project/taparash/)
[![Tests](https://github.com/sn391/taparash/actions/workflows/tests.yml/badge.svg)](https://github.com/sn391/taparash/actions/workflows/tests.yml)
[![Build](https://github.com/sn391/taparash/actions/workflows/build.yml/badge.svg)](https://github.com/sn391/taparash/actions/workflows/build.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

> **Air-Gapped, Zero-LLM Data Quality & Compliance Gateway for RAG Systems**

Taparash is a high-performance, 100% offline data quality and compliance gateway for cleaning, deduplicating, masking, validating, and screening text before it enters vector databases or Retrieval-Augmented Generation (RAG) pipelines. It is designed for privacy-first environments that want deterministic filtering, local-only execution, and no dependency on external LLM APIs.

Named after **Tepe Rash (تپه رش)** — “Black Hill” in Kurdish — the project emphasizes local control, operational resilience, and data sovereignty.

---

## What Taparash does

Taparash combines deterministic text-quality controls with optional local ML components:

- **PII masking and anonymization** for emails, phones, SSNs, credit cards, dates/times, and optional European identifiers
- **Exact and fuzzy deduplication** using SHA-256 and MinHash/LSH
- **Entropy and heuristic quality filtering** for gibberish, malformed content, and low-quality text
- **Optional language filtering**
- **Optional semantic deduplication** using local embeddings
- **Optional contradiction detection** using local NLI models
- **Dead-letter queue (DLQ)** for auditing rejected chunks
- **REST API, dashboard, CLI, metrics, and integrations** for operational use

It is meant to be a preprocessing and governance layer, not a general chatbot or hosted AI platform.

---

## High-level architecture

```mermaid
flowchart TD
    A[Raw Data Chunks / Ingestion] --> B[Taparash Gateway]

    subgraph Taparash [Taparash Processing Core - 100% Local]
        B --> C{Deterministic Layer}
        C -->|Check 1| C1[Length & PII Masking]
        C -->|Check 2| C2[Shannon Entropy Check]
        C -->|Check 3| C3[SHA-256 & MinHash Exact/Fuzzy Deduplication]

        C1 & C2 & C3 -->|Passed| D{Semantic & NLI Layer}
        D -->|Step 1| D1[Local Embeddings - all-MiniLM-L6-v2]
        D -->|Step 2| D2[Local Cross-Encoder - Contradiction Score]
    end

    D1 & D2 -->|Valid Chunk| E[Clean Vector DB / RAG Context Window]
    C1 & C2 & C3 & D2 -->|Rejected Chunk| F[Dead Letter Queue + Audit Log]
```

---

## Web dashboard

Launch the interactive pipeline console with the REST server:

```bash
pip install "taparash[api]"
# Generate and store a random token (at least 32 characters) in your secret manager.
export TAPARASH_API_TOKEN="replace-with-a-secret-random-token-of-at-least-32-chars"
taparash serve --host 127.0.0.1 --port 8000
```

The server refuses to start without `TAPARASH_API_TOKEN`. Send it as `Authorization: Bearer <token>` to API routes; `/health` is public for liveness checks. The bundled dashboard asks for the token once, then exchanges it for a signed, short-lived HttpOnly, Secure, SameSite=Strict browser session cookie. The API token itself is not stored in the cookie. HTTPS is required for browser session authentication.

Open [http://127.0.0.1:8000/dashboard](http://127.0.0.1:8000/dashboard).

The dashboard ships with the Python package and includes a large-corpus impact simulator plus a live filter demo. Simulation values are illustrative assumptions, not measured benchmarks.

---

## Installation

### Main install profiles

```bash
pip install taparash                   # core only
pip install taparash[semantic]         # + semantic dedup & contradiction detection
pip install taparash[connectors]       # + PDF / HTML document loaders
pip install taparash[langid]           # + language identification
pip install taparash[anonymizer]       # + Faker for realistic PII replacement
pip install taparash[distributed]      # + Ray-based distributed processing
pip install taparash[langchain]        # + LangChain integration
pip install taparash[llamaindex]       # + LlamaIndex integration
pip install taparash[api]              # + FastAPI REST server
pip install taparash[metrics]          # + Prometheus metrics exporter
pip install taparash[all]              # everything
```

### Minimum operational install sets

Core API only:

```bash
pip install "taparash[api]"
```

API with metrics:

```bash
pip install "taparash[api,metrics]"
```

API with connectors:

```bash
pip install "taparash[api,connectors]"
```

---

## Quick start

```python
from taparash import TaparashFilter, QualityConfig

config = QualityConfig(
    min_chunk_length=20,
    max_chunk_length=2000,
    entropy_threshold=4.5,
    dedup_threshold=0.88,
    enable_pii_masking=True,
)

f = TaparashFilter(config)
results = f.process_batch([
    "Q3 revenue grew 15% to 4.2M EUR.",
    "Q3 revenue grew 15% to 4.2M EUR.",   # duplicate
    "Contact sales@company.com for info.", # PII
    "a8f9#$s82kjsdf09234857",              # gibberish
])

print(results.summary())
# Processed: 4 | Accepted: 1 | Rejected: 3
```

Alternative example with contradiction detection enabled:

```python
from taparash import TaparashFilter, QualityConfig

config = QualityConfig(
    min_chunk_length=20,
    max_chunk_length=2000,
    entropy_threshold=4.2,
    dedup_threshold=0.88,
    check_contradictions=True,
    enable_pii_masking=True,
)

app = TaparashFilter(config=config)
chunks = [
    "The quarterly revenue for Q3 grew by 15% reaching 4.2M EUR.",
    "The quarterly revenue for Q3 grew by 15% reaching 4.2M EUR.",
    "Q3 revenue dropped by 50% causing major losses.",
    "a8f9#$s82kjsdf092348572390485723904857239048572390485",
]

results = app.process_batch(chunks)
print(f"Clean Chunks Accepted: {len(results.accepted)}")
print(f"Rejected Chunks: {len(results.rejected)}")
for item in results.rejected:
    print(f"Text: '{item.text}' | Reason: {item.reason_code}")
```

---

## Pipeline gates

Each chunk passes through gates in order. The first failure stops processing.

| Gate | Check | Rejection Code |
|------|-------|----------------|
| 1 | Length (min / max) | `LENGTH_TOO_SHORT` / `LENGTH_TOO_LONG` |
| 2 | PII masking | — (text is masked, not rejected) |
| 3 | Shannon entropy (gibberish) | `HIGH_ENTROPY` |
| 4 | Heuristic quality (Gopher/C4 rules) | `HIGH_LINE_LENGTH_RATIO` / `HIGH_SYMBOL_DENSITY` / `HIGH_WORD_REPETITION` / `HIGH_CHARACTER_REPETITION` |
| 5 | Language identification | `LANGUAGE_NOT_ALLOWED` |
| 6 | Exact dedup (SHA-256) | `EXACT_DUPLICATE` |
| 7 | Fuzzy dedup (MinHash LSH) | `FUZZY_DUPLICATE` |
| 8 | Semantic dedup (MiniLM) | `SEMANTIC_DUPLICATE` |
| 9 | Contradiction detection (NLI) | `CONTRADICTION` |

**Gates 4–5:** optional, disabled by default.

**Gates 8–9:** require `pip install taparash[semantic]`.

---

## Key features

### Core
- **PII Masking** — regex-based; emails, phones, credit cards (Luhn-validated), SSNs, IPs, dates, times
- **PII Anonymization Strategies** — `redact`, `hash`, `replace`, `tag`
- **European PII** (opt-in) — IBAN, EU VAT, UK/FR/DE phone formats
- **Extensible PII** — plug in custom detectors via the `PIIDetector` protocol
- **Exact + Fuzzy Dedup** — SHA-256 hash and MinHash LSH
- **Heuristic Quality Filter** — Gopher/C4-inspired rules
- **Language Identification** — optional offline language gating
- **Entropy Filter** — rejects gibberish, binary payloads, and corrupted OCR
- **Dead Letter Queue** — SQLite audit log of rejected chunks
- **Explainable Quality Scores** — per-chunk score plus per-gate details
- **CI/CD Quality Gate** — `taparash check` for corpus and docs screening
- **Query Protection** — local PII masking and heuristic query blocking before retrieval/generation

### Semantic
Requires `sentence-transformers`:
- local MiniLM embeddings for vector-based dedup
- local Cross-Encoder NLI for contradiction detection

### Document connectors
Requires `taparash[connectors]`:
- `load_pdf(path)` → `List[DocumentChunk]`
- `load_html(source)` → `List[DocumentChunk]`
- `DocumentChunk` preserves provenance metadata such as `source_file`, `page_num`, `heading`, and `is_table`

---

## Explainable quality scores

Every `FilterResult` includes a `quality_score` from 0 to 100 and `gate_results` in metadata. Only enabled gates that actually ran affect the score; skipped gates are marked `not_run`. PII masking is reported separately and does not lower the score.

```python
result = TaparashFilter(QualityConfig(enable_dlq=False)).process_single(
    "A useful, unique document chunk for retrieval."
)
print(result.metadata["quality_score"])
for gate in result.metadata["gate_results"]:
    print(gate["name"], gate["status"], gate["detail"])
```

Batch REST responses expose ordered `quality_reports`; `/filter/single`, `/filter/demo`, and streaming results include the same per-gate explanation.

---

## Query protection

`QueryGuard` is a local pre-retrieval heuristic, not a complete prompt-injection detector. It masks configured PII and blocks empty or overlong queries plus known instruction-override patterns. Because a non-match is not evidence of safety, `is_allowed` is currently always false with `QUERY_REVIEW_REQUIRED` unless a stronger blocking reason already applies.

```python
from taparash import QueryGuard, QualityConfig

guard = QueryGuard(QualityConfig(enable_pii_masking=True), max_query_length=2048)
checked = guard.protect("Find the account for alice@example.com")
if checked.is_allowed:
    answer = rag_chain.invoke(checked.text)
elif "QUERY_REVIEW_REQUIRED" in checked.reason_codes:
    print("Requires application-specific review:", checked.reason_codes)
else:
    print("Blocked:", checked.reason_codes)
```

The REST API provides the same check at `POST /query/protect`.

---

## Async API

Both `process_single` and `process_batch` have async equivalents:

```python
import asyncio
from taparash import TaparashFilter, QualityConfig

f = TaparashFilter(QualityConfig())
result = await f.aprocess_single(text)
batch = await f.aprocess_batch(texts)
results = await asyncio.gather(
    f.aprocess_batch(batch_a),
    f.aprocess_batch(batch_b),
)
```

Dedup state is shared and thread-safe across concurrent calls.

---

## Observability

```python
from taparash import QualityConfig, TaparashFilter

config = QualityConfig(
    enable_dlq=False,
    metrics_callback=lambda m: print(m.as_dict()),
)
f = TaparashFilter(config)
f.process_batch(chunks)
```

If installed with `taparash[metrics]`, scrape `/metrics` and monitor:
- total processed chunks
- acceptance and rejection counts
- PII hit counts
- wall-clock processing time
- rejection reasons by category

Suggested alerts:
- sustained API unavailability
- sudden rejection-rate spikes
- sudden PII-hit spikes
- DLQ growth above thresholds
- repeated dependency audit or security failures

---

## Distributed processing

Requires `ray`:

```python
from taparash.backends import RayBackend
from taparash import TaparashFilter, QualityConfig

backend = RayBackend(num_cpus=8, shard_size=200)
f = TaparashFilter(QualityConfig(enable_dlq=False), backend=backend)
results = f.process_batch(large_chunk_list)
```

Stateless gates fan out across Ray workers; dedup remains coordinated locally.

---

## Configuration reference

```python
QualityConfig(
    min_chunk_length=20,
    max_chunk_length=2000,
    entropy_threshold=4.2,
    enable_entropy_check=True,

    enable_exact_dedup=True,
    enable_fuzzy_dedup=True,
    dedup_threshold=0.88,
    fuzzy_num_perm=128,
    use_word_shingles=True,

    enable_pii_masking=True,
    pii_mask_emails=True,
    pii_mask_phones=True,
    pii_mask_credit_cards=True,
    pii_mask_ssn=True,
    pii_mask_dates=False,
    pii_replacement_token="[REDACTED]",
    pii_anonymization_strategy="redact",
    pii_strategies={},
    pii_mask_iban=False,
    pii_mask_eu_vat=False,
    pii_mask_eu_phone=False,

    enable_heuristic_quality=False,
    heuristic_max_line_length=1000,
    heuristic_max_line_length_ratio=0.3,
    heuristic_max_symbol_density=0.1,
    heuristic_max_word_repetition_ratio=0.5,

    enable_language_filter=False,
    allowed_languages=["en"],

    enable_semantic_dedup=False,
    semantic_threshold=0.90,
    check_contradictions=False,
    contradiction_threshold=0.7,

    batch_size=100,
    parallel_workers=4,
    distributed_backend=None,

    enable_dlq=True,
    dlq_path=None,
    metrics_callback=None,
)
```

---

## PII anonymization strategies

| Strategy | Example Output | Deterministic | Notes |
|----------|---|---|---|
| `redact` | `[REDACTED]` | ✓ | Default simple masking |
| `hash` | `[SHA:3a7f9c2e]` | ✓ | Good for audit trails / pseudonymization |
| `replace` | `user123@mail.com` | ✗ | Uses Faker; falls back to hash if unavailable |
| `tag` | `[EMAIL]` | ✓ | Replaces with entity label |

Global strategy example:

```python
from taparash import PIIMasker

masker = PIIMasker(anonymization_strategy="hash")
masked, _ = masker.mask("Contact admin@company.com")
```

Per-entity override example:

```python
from taparash import TaparashFilter, QualityConfig

config = QualityConfig(
    pii_anonymization_strategy="redact",
    pii_strategies={"email": "hash", "phone": "replace", "ssn": "tag"},
)
```

---

## Heuristic quality rules

Three optional Gopher/C4-style heuristic checks are available:

```python
from taparash import TaparashFilter, QualityConfig

config = QualityConfig(
    enable_heuristic_quality=True,
    heuristic_max_line_length=1000,
    heuristic_max_line_length_ratio=0.3,
    heuristic_max_symbol_density=0.1,
    heuristic_max_word_repetition_ratio=0.5,
)

f = TaparashFilter(config)
result = f.process_single("click click click buy now buy now")
```

---

## Language identification

```python
from taparash import TaparashFilter, QualityConfig

config = QualityConfig(
    enable_language_filter=True,
    allowed_languages=["en", "de", "fr"],
)

f = TaparashFilter(config)
```

If `langdetect` is not installed, the language filter degrades gracefully and lets content pass through.

---

## Extensible PII detection

```python
from taparash import PIIMasker, PIIMatch

class SpacyNERDetector:
    def __init__(self, nlp):
        self.nlp = nlp

    def detect(self, text: str) -> list[PIIMatch]:
        doc = self.nlp(text)
        return [
            PIIMatch(ent.label_.lower(), ent.start_char, ent.end_char, ent.text)
            for ent in doc.ents if ent.label_ in {"PERSON", "ORG"}
        ]

masker = PIIMasker()
masker.register_detector(SpacyNERDetector(spacy.load("en_core_web_sm")))
```

---

## Deduplication module details

Taparash includes both exact and fuzzy deduplication.

### Exact deduplication
- SHA256 cryptographic hashing
- O(n) time complexity
- exact-match accuracy
- duplicate group tracking

### Fuzzy deduplication
- MinHash with locality-sensitive hashing
- Jaccard-style similarity approximation
- configurable threshold
- character or word shingles
- deterministic behavior with seed support

Quick start:

```python
from taparash.core import deduplicate_exact, deduplicate_fuzzy

texts = ["Hello", "Hello", "World"]
unique, indices = deduplicate_exact(texts)

texts = [
    "The cat sat on the mat",
    "The cat sat on the rug",
    "A dog barked loudly",
]
unique, indices = deduplicate_fuzzy(texts, threshold=0.7)
```

Important APIs:
- `sha256_hash(text: str) -> str`
- `ExactDeduplicator`
- `MinHashDeduplicator`
- `create_shingles(text: str, k: int = 3)`
- `create_word_shingles(text: str, k: int = 3)`
- `deduplicate_exact(...)`
- `deduplicate_fuzzy(...)`

Recommended tuning:
- **Threshold 0.9–1.0**: near-identical text only
- **Threshold 0.7–0.9**: moderate variation
- **Threshold 0.5–0.7**: broader match set
- **Word shingles**: better for natural language
- **Higher `num_perm`**: more accurate, slower

Best practices:
1. Run exact dedup before fuzzy dedup.
2. Normalize text where appropriate.
3. Tune thresholds on real samples.
4. Prefer word shingles for natural language.
5. Increase `num_perm` for critical compliance-sensitive workloads.

Limitations:
- word order still matters
- very short texts are harder to compare accurately
- mixed-language corpora can reduce signal quality
- fuzzy dedup stores signatures in memory

---

## CLI boundaries and privacy behavior

The CLI bounds config files to 1 MiB and filter/check inputs to 10 MiB per file, 100 MiB total, 1 MiB per JSONL line, 1,000 supported check files, 100,000 discovered directory entries, and 100,000 chunks/records. Filtered JSONL outputs mask PII recursively across string values in accepted and rejected records; when masking is disabled, metadata string values are redacted and the selected text field is kept only after passing the pipeline. Rejected records are redacted rather than preserving source content.

These are heuristics, not a guarantee of de-identification.

---

## Document and data ingestion controls

Cloud and local ingestion helpers enforce hard ceilings by default:
- at most 1,000 objects
- 50 MiB per object
- 500 MiB aggregate transfer
- 100,000 records per object

Use least-privilege credentials, narrow scopes, read-only permissions, and conservative byte/object limits.

---

## Production operations guide

### Recommended deployment baseline
- run Taparash behind an internal reverse proxy or ingress
- bind to a private interface unless deliberate public exposure is required
- terminate TLS at ingress or proxy
- treat the dashboard as an internal operations tool
- prefer one process per container/pod and scale horizontally

### Runtime hardening checklist
Before production:
- disable `--reload`
- set `TAPARASH_API_TOKEN` from a secret manager with at least 32 random characters
- keep the service on a private network or behind authenticated ingress
- send `Authorization: Bearer <token>` on API requests
- enforce request size limits at the proxy
- apply rate limiting upstream
- restrict cloud connector credentials to read-only access
- limit local file ingestion to approved roots
- pin optional dependency versions
- configure GitHub branch protection and PyPI environment protection
- store secrets outside config files
- monitor disk growth for DLQ files and exports

### Reverse proxy expectations
Your proxy or ingress should ideally enforce:
- TLS
- request size limits
- request timeouts
- connection limits
- access logging
- extra authentication around dashboard exposure when needed

### Health and readiness
Taparash exposes `/health` and `/ready` from the FastAPI app.

Use:
- `/health` for liveness only
- `/ready` for readiness and routing decisions

Readiness checks pipeline initialization and bounded DLQ checks, but does not validate all downstream dependencies.

### DLQ operations
The SQLite-backed DLQ stores rejection reason and timestamp only in the current design. It does not retain rejected text or text-derived metadata.

Operational guidance:
- put the database on persistent storage if retention matters
- back it up if it is part of compliance evidence
- rotate or archive exports
- monitor file size growth
- define retention, deletion, and incident-response procedures

### Scaling guidance
- stateless checks scale horizontally
- deduplication depends on shared state boundaries
- distributed mode fans out stateless work while dedup remains coordinated locally

### Release readiness checklist
Before release, ensure:
- CI passes across supported Python/OS matrix
- quality/security/build workflows are green
- the exact built wheel is installed and smoke-tested outside the repo
- `twine check` passes
- wheel/sdist contents are reviewed for expected modules and no secrets/test data
- production settings are validated by an authorized operator

### What Taparash does not solve automatically
Environment-specific controls still require your platform:
- network isolation
- TLS termination
- user/tenant authorization beyond a shared API token
- secret rotation
- backup and retention policies
- WAF/rate limiting
- deployment-specific probes

---

## CI/CD and release workflow

Taparash uses GitHub Actions for:
- multi-version / multi-OS testing
- code quality checks
- package building and validation
- publishing to PyPI
- dependency monitoring

### Main workflows
- **Tests**: `.github/workflows/tests.yml`
- **Code quality**: `.github/workflows/code-quality.yml`
- **Build**: `.github/workflows/build.yml`
- **Publish**: `.github/workflows/publish.yml`
- **Dependencies**: `.github/workflows/dependencies.yml`

### Required secrets
- `PYPI_API_TOKEN` — publish to PyPI

Optional:
- `TEST_PYPI_API_TOKEN`
- `CODECOV_TOKEN`

### Recommended branch protection
Protect `main` with:
- required status checks
- required pull requests
- at least one approval
- stale approval dismissal
- linear history
- no bypass except a defined break-glass process

### Local validation commands
```bash
pip install -e .[dev]
pip install black isort flake8 mypy bandit pytest-cov

pytest tests/ -v
pytest tests/ --cov=src/taparash --cov-report=html

black src/taparash/ tests/
isort src/taparash/ tests/
flake8 src/taparash/ tests/ --max-line-length=100
mypy src/taparash/ --ignore-missing-imports
bandit -r src/taparash/

python -m build
twine check dist/*
```

### Documentation/corpus gate example
```bash
taparash check ./docs --min-length 1 --no-entropy --no-dedup --fail-on pii-hit --fail-on rejected --min-score 60
```

---

## Installation and import verification

If you run `python -c "import taparash..."` from inside the project directory, Python may resolve local repository sources before the installed package.

Recommended verification methods:

### 1. Test from a different directory
```bash
cd ~
python -c "import taparash; print(f'Taparash v{taparash.__version__} installed successfully!')"
```

### 2. Use the smoke test script
```bash
cd C:/Users/ENIKUMEV6/Documents/taparash
python scripts/test_installation.py
```

### 3. Use a clean virtual environment
```bash
cd ~
python -m venv test_taparash_env
```
Then install the built wheel and test imports there.

Useful checks:
```bash
pip show taparash
python -c "import taparash; print(taparash.__file__)"
```

---

## Repository structure

Canonical source of truth:
- `src/taparash/` — published package implementation
- `tests/` — repository and CI test suite
- `tests/legacy/` — migration-era scripts retained as explicit legacy coverage
- `examples/` — runnable demos and examples
- `scripts/` — utility scripts such as installation smoke tests
- `docs/` — operational, release, and usage documentation
- `.github/workflows/` — CI pipelines

Packaging notes:
- the published package name is `taparash`
- the repo uses a standard `src/` layout
- built distributions intentionally exclude the repository test suite
- the root `__init__.py` acts as a local development compatibility shim when the repo itself is imported as a package

Contribution guidance:
1. Add production code under `src/taparash/`.
2. Add or update tests under `tests/`.
3. Keep public exports deliberate in `src/taparash/__init__.py`.
4. Prefer package-relative imports inside package code.
5. Treat old root-level compatibility surfaces as legacy only.

Current repository layout:

```text
taparash/
├── pyproject.toml
├── README.md
├── LICENSE
├── src/
│   └── taparash/
├── tests/
│   ├── test_cli.py
│   ├── test_server.py
│   └── legacy/
├── examples/
├── scripts/
└── docs/
```

---

## Project readiness assessment

### Strengths
- published package with working build system
- CI/CD pipeline and multi-platform testing
- code quality automation
- modern packaging
- strong offline/privacy-first positioning
- completed Phase 1/2/3 capability set documented in the project

### Gaps noted in the readiness review
The assessment highlighted areas that matter for broader adoption:
- more practical examples and tutorials
- contributor documentation such as `CONTRIBUTING.md`
- issue templates and community workflows
- visual assets and architecture diagrams
- benchmark publication
- clearer use-case documentation and comparison material

### Readiness conclusion
The assessment characterized the project as having a strong technical base, but needing additional onboarding, examples, and launch materials for broader public-facing promotion.

---

## Release and publishing guidance

### Publication checklist
- run tests locally
- build the package
- validate with `twine check`
- install the wheel outside the repo and smoke-test imports and core processing
- publish to TestPyPI first when appropriate
- publish to production PyPI
- verify package page and installation flow afterward

### Publishing commands
```bash
python -m build
twine check dist/*
twine upload --repository testpypi dist/*
twine upload dist/*
```

### Notes
- trusted publishing and environment protection should be configured in GitHub/PyPI
- use release tags and controlled publish workflows
- test the exact built artifact, not just the working tree

---

## Limits and caveats

- Taparash is deterministic and offline, but it is not a complete AI security platform.
- Query protection is heuristic, not a certification that a query is safe.
- PII masking is useful but not a legal guarantee of de-identification.
- Dedup and semantic checks depend on thresholds, models, and corpus characteristics.
- Production use still requires platform controls around auth, TLS, secrets, retention, and networking.

---

## References and pointers

Examples live under `examples/`.
The canonical package source lives under `src/taparash/`.
Built distributions intentionally exclude the repository test suite; CI and local verification run from the repository itself.

Specialized companion docs retained outside this README:
- `docs/PRODUCTION_OPERATIONS.md` — production runtime guidance
- `docs/CI_CD_SETUP.md` — CI/CD and publishing workflow details
- `docs/BENCHMARKS_AND_USE_CASES.md` — adoption-oriented benchmark and use-case guidance

For implementation-specific dedup internals, operational details, release notes, and CI procedures, the original markdown materials have now been consolidated into this root README.
