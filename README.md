# AI Software Factory (GitOps + A2A + MCP)

GitOps-driven AI Software Factory designed for `k3d-mycluster` (k3s) using ArgoCD App-of-Apps, reusing existing cluster services so steady-state overhead stays lean.

## Architecture & Reused Cluster Services

Instead of duplicating databases, chat, or observability stacks, `deploy/chart` connects directly to your running `k3d-mycluster` endpoints:

- **LLM Gateway**: `http://litellm.ollama.svc.cluster.local:4000` (free-tier routing via `deploy/litellm-free-tiers.yaml`)
- **LLM Tracing & Cost Telemetry**: `http://langfuse.ollama.svc.cluster.local:3000`
- **Vector / Institutional Memory**: `http://weaviate.ollama.svc.cluster.local:8080`
- **Chat War Room (HITL)**: `http://mattermost.my-it-crew.svc.cluster.local:8065` (`https://chat.myk8s.pp.ua`)
- **Event Bus & State**: `nats://nats.ssdlc.svc.cluster.local:4222`, `postgresql.ssdlc.svc.cluster.local:5432`
- **Observability (SRE)**: Prometheus (`prometheus-server.prometheus.svc.cluster.local:80`), Alertmanager (`prometheus-alertmanager.prometheus.svc.cluster.local:9093`), Loki (`loki-v2.loki.svc.cluster.local:3100`)
- **Sandboxes & GitOps**: Argo Workflows (`argo-workflows-server.argo-workflows.svc.cluster.local:2746`), ArgoCD (`argocd-server.argocd.svc.cluster.local:80`)
- **Existing MCPs (`mcp-servers` ns)**: `mcp-github`, `mcp-kubernetes`, `mcp-filesystem`
- **New MCP Deployed by Chart**: `mcp-atlassian` (Jira + Confluence over Streamable HTTP)

## Agent Crew (10 Roles, 3 Department Pods)

1. **`exec-product`**: `ceo`, `cfo`, `cto`, `product-manager`, `pm-orchestrator`
2. **`engineering`**: `developer`, `qa`, `security`
3. **`ops-sre`**: `devops`, `sre`

Any role can be broken into its own dedicated Deployment via `agentRuntime.dedicatedDeployments` in `deploy/chart/values.yaml`.

## Quickstart

### 1. Validate Locally
```bash
make helm-lint
make helm-template
make test
```

### 2. Provision Cluster Secrets (`ai-factory-secrets`)
Create `ai-factory-secrets` in namespace `ai-factory` via Sealed Secrets (`kubeseal`) or enable `secrets.externalSecret.enabled=true` in `deploy/chart/values.yaml`. Required keys are documented in `deploy/chart/templates/external-secret.yaml`.

### 3. Configure LiteLLM Free-Tier Routing
Merge `deploy/litellm-free-tiers.yaml` into your LiteLLM configuration in the `ollama` namespace so `tier-architect`, `tier-coder`, and `tier-fast-ops` route across NVIDIA NIM, Google AI Studio, Groq, Cerebras, OpenRouter `:free`, and GitHub Models with Langfuse callbacks.

### 4. Bootstrap Jira (`FACT`) & Confluence (`FACTORY`)
```bash
cp .env.example .env
# Populate ATLASSIAN_BASE_URL, ATLASSIAN_EMAIL, ATLASSIAN_API_TOKEN
make bootstrap-atlassian-dry-run
python3 bootstrap/atlassian-setup/bootstrap_atlassian.py --apply
```

### 5. Register with ArgoCD App-of-Apps
Copy `deploy/argocd/ai-factory-app.yaml` into `subzone/argocd-app-of-apps` under `applications/ai-factory.yaml` and push to `main`.
