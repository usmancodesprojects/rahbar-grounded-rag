# Kubernetes layout (RAGOps)

| Object | Responsibility |
| --- | --- |
| `Deployment/api` (3 replicas, `track=stable`) + `Service/api` | serves queries; read-only on Chroma; writes one trace per query to stdout and `/results/traces/` |
| `StatefulSet/chroma` + PVC | the vector store |
| `Job/indexer`, `CronJob/reindex` | the only writer: verify, quarantine, incremental update, archive (`pipeline.ingest run`) |
| `PVC/corpus-data` (read-only in the Job) | incoming documents |
| `PVC/lake-data` | data lake, quarantine, archive, manifest, verification and ingestion reports |
| `PVC/results-data` | traces and evaluation results |
| `ConfigMap/rahbar-config`, `rahbar-gate`, `candidate-config` | pipeline settings; release thresholds (edit, no rebuild); candidate settings |
| `Job/eval-baseline`, `eval-candidate` | Part B suite; exit status = release gate |
| `Deployment/api-candidate` + `Service/api-candidate` | candidate with its own collection |
| `NetworkPolicy` | default deny; only `indexer` and `api` reach Chroma; `eval` may call the API and Ollama |

Fresh cluster: build the three images, `kind load` them, `kubectl apply -k k8s/overlays/dev`, load the corpus
(`scripts/load_corpus.sh`), then follow `docs/RAGOPS-RUNBOOK.md`. The ipBlock `192.168.49.1/32` in the NetworkPolicies and
`OLLAMA_URL` are the minikube defaults; use your kind gateway address if different.
