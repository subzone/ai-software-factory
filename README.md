# AI Software Factory (GitOps + A2A + MCP)

GitOps-driven AI Software Factory designed for `k3d-mycluster` (k3s) using ArgoCD App-of-Apps, reusing existing cluster services so steady-state overhead stays lean.

## Architecture & Services

### Reused Cluster Services
- **LLM Gateway**: `http://litellm.ollama.svc.cluster.local:4000` (free-tier routing via `deploy/litellm-free-tiers.yaml`)
- **LLM Tracing & Cost Telemetry**: `http://langfuse.ollama.svc.cluster.local:3000`
- **Vector / Institutional Memory**: `http://weaviate.ollama.svc.cluster.local:8080`
- **Chat War Room (HITL)**: `http://mattermost.my-it-crew.svc.cluster.local:8065` (`https://chat.myk8s.pp.ua`)
- **Event Bus & State**: `nats://nats.ssdlc.svc.cluster.local:4222`, `postgresql.ssdlc.svc.cluster.local:5432`
- **Observability (SRE)**: Prometheus (`prometheus-server.prometheus.svc:80`), Alertmanager (`prometheus-alertmanager.prometheus.svc:9093`), Loki (`loki-v2.loki.svc:3100`)
- **Sandboxes & GitOps**: Argo Workflows (`argo-workflows-server.argo-workflows.svc:2746`), ArgoCD (`argocd-server.argocd.svc:80`)
- **Existing MCPs (`mcp-servers` ns)**: `mcp-github`, `mcp-kubernetes`, `mcp-filesystem`

### Factory Services Deployed by `deploy/chart` (`0.4.0`)
1. `agent-runtime` (3 department Deployments: `exec-product`, `engineering`, `ops-sre`) — A2A protocol + bounded tool loop + SQLite task state + cross-agent circuit breaker (`FACTORY_MAX_CONTEXT_TASKS=20`).
2. `mattermost-bridge` — Single-thread War Room sync, interactive HITL `Approve` / `Request Changes` / `Reject` cards, `@role` / `/factory` dispatch, and `POST /webhooks/alertmanager` incident triage.
3. `mcp-atlassian` — Jira (`FACT`) + Confluence (`FACTORY`) over Streamable HTTP.
4. `mcp-sandbox` — Ephemeral Argo Workflows / K8s Jobs in `ai-factory-sandboxes` (`istio-injection: disabled`, non-root, protected branches blocked).
5. `mcp-observability` — Strictly read-only Prometheus, Alertmanager, Loki (16 KB truncated), and ArgoCD MCP.
6. `mcp-security` — Secret scanning (redacted), Semgrep SAST, Trivy image CVEs, Infracost estimates, and LiteLLM/Prometheus quota reports.
7. `mcp-memory` — Institutional memory backed by Weaviate (`FactoryMemory`) with local SQLite fallback.
8. `ai-factory-weekly-maintenance` CronJob — Weekly automated trigger for `devops` maintenance PR checks and `cfo` FinOps quota audits.

## Agent Crew (10 Roles)

- **`exec-product`**: `ceo`, `cfo`, `cto`, `product-manager`, `pm-orchestrator`
- **`engineering`**: `developer`, `qa`, `security`
- **`ops-sre`**: `devops`, `sre`

Any role can be split into its own Deployment via `agentRuntime.dedicatedDeployments` in `deploy/chart/values.yaml`.

## Quickstart

### 1. Validate Locally
```bash
make helm-lint
make helm-template
make test
```

### 2. Provision Cluster Secrets (`ai-factory-secrets`)
Create `ai-factory-secrets` in namespace `ai-factory` via Sealed Secrets (`kubeseal`) or enable `secrets.externalSecret.enabled=true` in `deploy/chart/values.yaml`. Required keys are documented in `deploy/chart/templates/external-secret.yaml`.

### 3. Configure LiteLLM & Alertmanager
- Merge `deploy/litellm-free-tiers.yaml` into LiteLLM in namespace `ollama` (`tier-architect`, `tier-coder`, `tier-fast-ops` + Langfuse/Prometheus callbacks).
- Merge `deploy/alertmanager-sre-receiver.yaml` into Prometheus Alertmanager so `warning`/`critical` alerts route to `mattermost-bridge`.
- Optional: apply `deploy/policies/kyverno-ai-factory.yaml` if Kyverno is installed.

### 4. Bootstrap Jira (`FACT`) & Confluence (`FACTORY`)
```bash
cp .env.example .env
make bootstrap-atlassian-dry-run
python3 bootstrap/atlassian-setup/bootstrap_atlassian.py --apply
```

### 5. Register with ArgoCD App-of-Apps
Copy `deploy/argocd/ai-factory-app.yaml` into `subzone/argocd-app-of-apps` under `applications/ai-factory.yaml` and push to `main`.
