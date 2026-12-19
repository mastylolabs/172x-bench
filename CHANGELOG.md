# Changelog

All notable changes to 172X Bench are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2026-12-19

### Added
- Local evidence-led coding-agent benchmark and instruction comparison CLI (`bench`, `172x-bench`,
  `python -I -B -m bench`, and `172x.commands` plugin entry point).
- Ten original MIT-licensed synthetic evaluation cases covering patch correctness, failed-check
  honesty, scope preservation, handoff completeness, and approval behavior.
- Strict owned workspaces with CAS state versioning, frozen schedules, nine deterministic
  predicates, protected non-executing AST grading, bounded capacity, and finite recovery.
- Explicit human review, baseline, and decision records, side-by-side comparison/history,
  selective Markdown/JSON export, and auditable owned cleanup receipts.
- Owned guest runtime supervision, capture packing/verification, cancellation, and post-seal
  retirement, plus a sanitized capability-only adapter catalog (`admitted: false` until qualified
  against a pinned host runtime).

[Unreleased]: https://github.com/mastylolabs/172x-bench/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/mastylolabs/172x-bench/releases/tag/v0.1.0
