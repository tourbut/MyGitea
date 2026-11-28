# MyGitea

Self-hosted Gitea at https://gitea.knowslog.com, served by Docker and exposed through the existing Cloudflare tunnel `orca`.

## Layout

- `docker-compose.yml`: Gitea (SQLite) bound to `127.0.0.1:3030` only, plus the Actions runner and the MCP server (`127.0.0.1:3031`). Data lives in the Docker volume `mygitea_gitea-data`.
- Tunnel ingress (outside this repo, `~/.cloudflared/config.yml`):

  ```yaml
  - hostname: gitea.knowslog.com
    service: http://127.0.0.1:3030
  - hostname: gitea-mcp.knowslog.com
    service: http://127.0.0.1:3031
  ```

  DNS: `cloudflared tunnel route dns orca <hostname>` for each. Tunnel runs as `systemctl --user ... cloudflared-orca.service`.

## Operate

```bash
docker compose up -d                 # start / apply changes
docker compose logs -f gitea
docker compose pull && docker compose up -d   # upgrade after bumping the image tag
systemctl --user restart cloudflared-orca.service   # after editing tunnel config
```

Backup (stop the container so the SQLite file is consistent):

```bash
docker compose stop gitea
docker run --rm -v mygitea_gitea-data:/data -v "$PWD":/backup alpine tar czf /backup/gitea-$(date +%F).tgz -C /data .
docker compose start gitea
```

## Actions runner

`runner` service (act_runner) is an instance-wide runner. Labels and cache settings live in `runner-config.yaml`:

- `ubuntu-latest`, `ubuntu-24.04` map to `docker.gitea.com/runner-images:*`.
- Job containers join the `mygitea_default` network and reach Gitea at `http://gitea:3000` and the cache at `gitea-runner:8088`.
- It mounts the host Docker socket, which is root-equivalent on the host. Only accounts created by the admin can run workflows.

Registration happens once and is stored in the `mygitea_runner-data` volume. To register again (e.g. after deleting the volume):

```bash
RUNNER_REGISTRATION_TOKEN=$(docker exec -u git gitea gitea actions generate-runner-token | tail -1) docker compose up -d runner
```

Workflows in `.github/workflows` run as-is when `.gitea/workflows` is absent. `actions/upload-artifact@v4+` and `download-artifact@v4+` fail on Gitea (`GHESNotSupportedError`); use `@v3`.

## MCP

`mcp` service runs the official [gitea-mcp](https://gitea.com/gitea/gitea-mcp) server in streamable HTTP mode with `-oauth`:

- Local: `http://127.0.0.1:3031/mcp`. Public: `https://gitea-mcp.knowslog.com/mcp` (tunnel).
- The server holds no token. Every request needs `Authorization: Bearer <token>`, either a Gitea access token or a Gitea OAuth token, and acts as that user. Missing or rejected tokens get `401` with an OAuth challenge.
- OAuth discovery names `https://gitea.knowslog.com` as the authorization server, so `GITEA_HOST` is the public URL, not `http://gitea:3000`.

### Clients that can send a header (Claude Code, Codex, Gemini CLI, bots)

1. Create an access token: Gitea → Settings → Applications → Generate New Token, or as admin:

   ```bash
   docker exec -u git gitea gitea admin user generate-access-token \
     --username <user> --token-name agents-mcp --raw \
     --scopes write:repository,write:issue,write:user,write:organization,write:notification,read:misc,read:package
   ```

2. Keep it outside this repo, e.g. `~/.config/gitea/mcp.env` (mode 600) with `GITEA_MCP_TOKEN=<token>`, and export it into the environment the agents start from. Agent configs only reference the variable:

   - Claude Code (`~/.claude.json`, user scope):

     ```bash
     claude mcp add --transport http --scope user gitea http://127.0.0.1:3031/mcp \
       --header 'Authorization: Bearer ${GITEA_MCP_TOKEN}'
     ```

   - Codex (`~/.codex/config.toml`):

     ```toml
     [mcp_servers.gitea]
     url = "http://127.0.0.1:3031/mcp"
     bearer_token_env_var = "GITEA_MCP_TOKEN"
     ```

   - Gemini CLI (`~/.gemini/settings.json`, under `mcpServers`):

     ```json
     "gitea": {
       "httpUrl": "http://127.0.0.1:3031/mcp",
       "headers": { "Authorization": "Bearer ${GITEA_MCP_TOKEN}" }
     }
     ```

3. Check: `claude mcp list`, `gemini mcp list` show `gitea` connected (a bad token shows 401). `codex mcp list` does not connect; ask an agent for `get_me`.

Off this PC, use `https://gitea-mcp.knowslog.com/mcp` with the same header.

### Clients that only do OAuth (claude.ai connectors)

Gitea has no dynamic client registration, so a public OAuth2 application (PKCE, no secret) is registered once under the user's Settings → Applications: `gitea-mcp (Claude)`, redirect URIs `https://claude.ai/api/mcp/auth_callback` and `http://127.0.0.1/callback`.

Add a custom connector in claude.ai with URL `https://gitea-mcp.knowslog.com/mcp`, and enter that application's client ID under Advanced settings. Leave the client secret empty. Sign in to Gitea and approve when asked.

- Upgrade: bump the image tag, then `docker compose pull mcp && docker compose up -d mcp`.
- Revoke the token under Settings → Applications when no longer needed.

## Notes

- Web installer is locked and self-registration is disabled. Create users as admin (Site Administration, or `docker exec -u git gitea gitea admin user create ...`).
- SSH is disabled: the tunnel only carries HTTP. Clone and push over HTTPS with a password or access token.
