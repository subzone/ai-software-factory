.PHONY: helm-lint helm-template test bootstrap-atlassian-dry-run run-local

CHART_DIR := deploy/chart

helm-lint:
	helm lint $(CHART_DIR)

helm-template:
	helm template ai-factory $(CHART_DIR) > /dev/null
	@echo "Helm template rendered cleanly."

test:
	python3 -m unittest discover -s bootstrap/atlassian-setup/tests -p "test_*.py" -v
	PYTHONPATH=services/agent-runtime/src:services/mattermost-bridge/src:services/mcp-sandbox/src:services/mcp-observability/src:services/mcp-security/src:services/mcp-memory/src python3 -m unittest discover -s services/agent-runtime/tests -p "test_*.py" -v
	PYTHONPATH=services/mattermost-bridge/src python3 -m unittest discover -s services/mattermost-bridge/tests -p "test_*.py" -v
	PYTHONPATH=services/mcp-sandbox/src python3 -m unittest discover -s services/mcp-sandbox/tests -p "test_*.py" -v
	PYTHONPATH=services/mcp-observability/src python3 -m unittest discover -s services/mcp-observability/tests -p "test_*.py" -v
	PYTHONPATH=services/mcp-security/src python3 -m unittest discover -s services/mcp-security/tests -p "test_*.py" -v
	PYTHONPATH=services/agent-builder/src python3 -m unittest discover -s services/agent-builder/tests -p "test_*.py" -v
	PYTHONPATH=services/mcp-memory/src python3 -m unittest discover -s services/mcp-memory/tests -p "test_*.py" -v

bootstrap-atlassian-dry-run:
	python3 bootstrap/atlassian-setup/bootstrap_atlassian.py --dry-run

run-local:
	PYTHONPATH=services/agent-runtime/src FACTORY_ROLES=ceo,cto,pm-orchestrator,developer,qa,sre python3 -m ai_factory.app
