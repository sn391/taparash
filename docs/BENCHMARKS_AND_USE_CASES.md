# Benchmarks and Use Cases

This document complements the root README with focused material for adoption planning.

## Benchmark guidance

Taparash includes benchmark tooling under `benchmarks/` for throughput, scaling, and memory experiments.

Suggested benchmark dimensions:
- chunks per second
- per-chunk latency
- memory footprint
- effect of enabling semantic features
- effect of enabling distributed processing
- DLQ overhead under rejection-heavy workloads

Recommended reporting format:
- dataset description
- hardware profile
- Python version
- enabled extras
- config profile used
- median / p95 timing
- memory peak

When publishing benchmark results, keep them reproducible and clearly separate:
- measured values
- simulated estimates
- environment-specific observations

## Good-fit use cases

Taparash is especially well suited for:
- preprocessing internal enterprise RAG corpora
- masking PII before vectorization or indexing
- removing duplicate or low-quality chunks before retrieval
- offline / air-gapped document pipelines
- auditable ingestion workflows with rejection tracking

## Less ideal use cases

Taparash is not a complete replacement for:
- full authorization and tenancy systems
- runtime AI firewall products
- policy engines for user identity and access control
- legal certification of de-identification

## Adoption checklist

Before production adoption:
1. validate on your own corpus
2. tune thresholds for your text profile
3. verify false positive / false negative tolerance
4. test operational controls around DLQ retention and metrics
5. confirm downstream systems accept the masked/transformed output

## Recommended public-facing materials

For stronger adoption, publish:
- one reproducible benchmark summary
- one architecture diagram
- one real-world ingestion walkthrough
- one comparison table versus generic preprocessing pipelines
