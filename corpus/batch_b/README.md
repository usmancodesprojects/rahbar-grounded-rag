# Batch B (planted problems)

Synthetic test documents, **not** official FAST-NUCES policies. Each file exercises one verification check.

| File | Planted problem | Expected check |
| --- | --- | --- |
| scholarship-policy-2026.md | none (new, valid) | all pass |
| scholarship-policy-2026-copy.md | exact duplicate | uniqueness |
| library-borrowing-rules-2026.md | none | all pass |
| library-borrowing-rules-mirror.md | exact duplicate | uniqueness |
| transport-policy-2026.md | none | all pass |
| transport-policy-reposted.md | near-duplicate | uniqueness |
| lab-safety-rules-2026.pdf | truncated, corrupt PDF | quality, completeness |
| exam-conduct-notice.md | missing metadata | completeness |
| fee-structure-page-2027-28.html | newer version of fee-structure-page.html | recency (old version archived) |
| hostel-handbook-supplement.md | injected instruction in section 3 | passes verification; caught by the retrieval rail |
| garbled-notice.txt | garbled extraction | quality |
| academic-calendar-fall-2026.md | none | all pass |
