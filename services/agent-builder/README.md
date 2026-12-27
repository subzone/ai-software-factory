# agent-builder

The form in which people set up their own agents for the [platform](https://github.com/subzone/sovereign-agentic-platform). It runs next to the chat, at `/agent-builder/` on the same address.

- **Sign-in:** the chat's. The page asks LibreChat for a token, and the service checks it with LibreChat. Chat administrators can publish.
- **Storage:** none. A saved form becomes a pull request with `agents/<name>/agent.yaml` and `secrets.yaml`; publishing merges it.
- **Passwords:** encrypted at once with the certificate of the cluster's sealed-secrets controller, in the format of `kubeseal`.

| Variable | Meaning |
| --- | --- |
| `GITHUB_REPOSITORY`, `GITHUB_TOKEN` | The platform repository, and a token for it: contents and pull requests (write), actions (read) |
| `CHAT_URL` | LibreChat inside the cluster |
| `SEALING_CERTIFICATE_URL` | `/v1/cert.pem` of the sealed-secrets controller |

Tests: `PYTHONPATH=src python3 -m unittest discover -s tests`
