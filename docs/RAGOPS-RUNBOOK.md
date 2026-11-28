# RAGOps runbook (Assignment 03): the command for each part

Run in PowerShell from the repository root. `kc` = kubectl inside the kind node, as in `.local-run/cluster.ps1`
(`function kc { docker exec rahbar-assignment-control-plane kubectl --kubeconfig=/etc/kubernetes/admin.conf @args }`).
Ollama must be running with `nomic-embed-text:v1.5` and `llama3.2:1b`. Take each screenshot with the command visible.

## 0. Build, load, apply (once)
```powershell
python eval/make_batch_b.py                       # regenerates corpus/batch_b (already committed)
docker build -t rahbar-api:dev api; docker build -t rahbar-indexer:dev indexer
docker build -f eval/Dockerfile -t rahbar-eval:dev .
kind load docker-image rahbar-api:dev rahbar-indexer:dev rahbar-eval:dev --name rahbar-assignment
kubectl apply -k k8s/overlays/dev                 # PVCs, ConfigMaps (incl. rahbar-gate), Deployments, CronJob
```
Load the base corpus with `scripts/load_corpus.sh` (or `Mount-RahbarCorpus corpus/raw` from cluster.ps1).

## A. Verification and incremental update   (screenshots A1, A2)
```powershell
kc -n rahbar create job --from=cronjob/reindex ingest-1      # first run: embeds everything
kc -n rahbar logs job/ingest-1                               # verification table + counts
kc -n rahbar create job --from=cronjob/reindex ingest-2      # unchanged corpus -> chunks_embedded_by_model 0
kc -n rahbar logs job/ingest-2                               # SCREENSHOT: 0 chunks embedded
# Batch B: copy corpus/batch_b/* next to the base files (index files are merged), then run again
Mount-RahbarCorpus corpus/batch_b                            # adds files + _index.batch_b.json
kc -n rahbar create job --from=cronjob/reindex ingest-3
kc -n rahbar logs job/ingest-3                               # SCREENSHOT: verification report for Batch B
```
Changed / deleted / archived / restore demos (run inside a one-off pod using the same image and volumes, or
re-run the Job after editing / deleting a file in the corpus PVC):
`python -m pipeline.ingest count --doc-id <id>`, `restore --doc-id fee-structure-page --archive-newer`.
Reports are in `/data/rahbar/reports/` on PVC `lake-data` (`verify-*.json`, `ingest-*.json`); copy them to `eval/results/`.

## B. Offline suite (baseline)   (screenshot B)
```powershell
kc -n rahbar delete job eval-baseline --ignore-not-found; kubectl apply -f k8s/eval-job.yaml   # or: kc apply
kc -n rahbar logs -f job/eval-baseline                       # summary table with all three levels, two runs
```
Locally instead: `python eval/suite.py --api http://localhost:8000 --ollama http://localhost:11434 --label baseline`
(after `kc -n rahbar port-forward service/api 8000:8000`).
Judge labels: after the first run read `eval/results/suite-*.json` (`per_question`, `judge`), write >= 8 hand labels to
`eval/judge_labels.jsonl` as `{"id":"q01","label":1}` (1 = answer is supported by the context and answers the question)
and re-run to get `judge_agreement`.

## C. Change experiment and gate   (screenshots C1, C2)
```powershell
kubectl apply -f k8s/candidate.yaml                          # chunk 250/40 into collection rahbar-cand
kc -n rahbar wait --for=condition=complete job/ingest-candidate --timeout=3600s
kubectl apply -f k8s/eval-job-candidate.yaml                 # suite on api-candidate, then the gate
kc -n rahbar logs job/eval-candidate                         # PASS or REJECT table
```
Deliberately bad candidate: edit ConfigMap `candidate-config` (`TOP_K: "1"`, `RELEASE: "cand-topk1"`), `kc rollout restart deployment/api-candidate`,
delete and re-apply the eval Job; the gate must REJECT (recall@5 drops). Threshold demo (F2): `kc -n rahbar edit configmap rahbar-gate`
(e.g. `recall5_max_drop: 0.5`), delete and re-apply the candidate eval Job: the outcome flips without rebuilding any image.

## D. Traces   (screenshots D1, D2)
```powershell
kc -n rahbar logs deploy/api | Select-String '"event": "trace"' | Select -Last 1     # one full trace record (also on stdout)
kc -n rahbar cp rahbar/<api-pod>:/results/traces/traces.jsonl traces/traces.jsonl    # file on the volume
python ragops/trace_tool.py <trace_id> --file traces/traces.jsonl                    # exact context + prompt
python ragops/trace_metrics.py --file traces/traces.jsonl --last 2h                  # D3 summary
kc -n rahbar port-forward service/api 8000:8000 ; curl localhost:8000/metrics | findstr rahbar_  # F4
```
Guardrail (D4): ask `What are the visitor hours in the hostel?` after Batch B is ingested; the trace shows `passage_injection` dropped.
Root cause (D5): pick a wrong or abstained row from the suite, run the trace tool on its `trace_id`, write 5 lines.

## E. Coverage   (screenshots E1, E2)
```powershell
python eval/coverage.py --ollama http://localhost:11434 --versions v1 --calibrate --out eval/results/coverage-before.json
python eval/coverage.py --ollama http://localhost:11434 --versions v1,v2 --out eval/results/coverage-after.json   # exit code 1 if < 85%
```
Choose `--threshold` from the calibration table and justify it in the report. E3: run the suite again with
`--batches A,B` after Batch B is ingested (set `BATCHES: "A,B"` in the eval Job env) and compare with the baseline.
E4: `--versions v1,v2` adds the six new golden questions (n01 to n07).

## F. Release and rollback   (screenshots F)
```powershell
kc -n rahbar get all,pvc,configmap,cronjob,job
# release a passing candidate with a rolling update (maxUnavailable 0):
kc -n rahbar set env deployment/api --from=configmap/candidate-config
kc -n rahbar rollout status deployment/api
# bad release, then undo:
kc -n rahbar set env deployment/api CHROMA_COLLECTION=rahbar-bad RELEASE=bad
kc -n rahbar rollout status deployment/api ; kc -n rahbar rollout undo deployment/api ; kc -n rahbar rollout status deployment/api
# ask one question, then show the trace: it must name the previous collection and embedding model
kc -n rahbar top pods ; kc -n rahbar top pod --containers      # F5: copy the numbers into the resource requests/limits
```
Only `kc ... set env` changes the Deployment template, so `rollout undo` really restores the old collection.
