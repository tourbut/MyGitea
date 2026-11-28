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

### OAuth application

Gitea has no dynamic client registration, so one public OAuth2 application (PKCE, no secret) is registered under the owner's Settings → Applications: `gitea-mcp (Claude)`. Its client ID is used by every client below. Redirect URIs:

| URI | Client |
|-----|--------|
| `https://claude.ai/api/mcp/auth_callback` | claude.ai connectors (web, desktop, mobile) |
| `http://localhost:33418/callback` | Claude Code with `--callback-port 33418` (`localhost` must match exactly) |
| `http://127.0.0.1/callback/U0OfHK4R5sou` | Codex (Gitea ignores the port on IP loopback; Codex derives the path, so re-check it with `codex mcp login --no-browser` after changing the URL or client ID) |
| `http://127.0.0.1/callback` | generic loopback clients |
| `http://localhost:33419/oauth/callback` | Orca bot tools via `mcp-remote` |

Gitea issues 1-hour access tokens with refresh tokens; clients refresh without a secret.

### Agent CLIs (OAuth, per user)

Use the public URL: OAuth discovery names it as the resource, and the local URL would not match.

- Claude Code (repeat per config dir, e.g. with `CLAUDE_CONFIG_DIR=...`):

  ```bash
  claude mcp add --transport http --scope user gitea https://gitea-mcp.knowslog.com/mcp \
    --client-id <client-id> --callback-port 33418
  claude mcp login gitea            # or /mcp → gitea → Authenticate inside a session
  ```

- Codex (`~/.codex/config.toml`), then `codex mcp login gitea`:

  ```toml
  [mcp_servers.gitea]
  url = "https://gitea-mcp.knowslog.com/mcp"

  [mcp_servers.gitea.oauth]
  client_id = "<client-id>"
  callback_url = "http://127.0.0.1/callback/U0OfHK4R5sou"
  ```

Without a local browser, add `--no-browser` to either login command, open the printed URL elsewhere, sign in to Gitea, approve, and paste the final `http://localhost:...`/`http://127.0.0.1:...` URL from the address bar back into the prompt.

Check: `claude mcp list` / `codex mcp list` show `gitea` connected / logged in. Without a valid token the server answers 401, so "Connected" means the login works.

### Orca bots

`orca bot tools add <url>` refuses the server (no dynamic client registration), and `orca bot tools connect` does not sign in command tools. Use [`mcp-remote`](https://github.com/geelen/mcp-remote) with the static client ID instead.

1. Put the client ID in a file outside this repo, e.g. `~/.config/gitea/mcp-oauth-client.json`: `{"client_id":"<client-id>"}`.
2. Add an entry to the bot's `~/.orca/bots/<bot>/.orca/bot-tools.json` `servers` array. Writing the JSON directly avoids shell-quoting problems:

   ```json
   {"name": "gitea-mcp", "command": "npx", "args": ["-y", "mcp-remote@0.16.5", "https://gitea-mcp.knowslog.com/mcp", "33419",
     "--static-oauth-client-info", "@/home/<user>/.config/gitea/mcp-oauth-client.json", "--auth-timeout", "300"]}
   ```

   Use a name other than `gitea`, which bots already inherit from Claude Code.
3. Sign in once, outside the bot:

   ```bash
   npx -y -p mcp-remote@0.16.5 mcp-remote-client https://gitea-mcp.knowslog.com/mcp 33419 \
     --static-oauth-client-info @$HOME/.config/gitea/mcp-oauth-client.json --auth-timeout 300
   ```

   Open the printed URL in a browser on this PC, approve, and the tokens land in `~/.mcp-auth`. Bots then start the tool without a browser and refresh the token themselves. The cache is keyed by server URL, so every bot with this entry shares the sign-in. If it is lost or the refresh token expires, repeat this step.

### claude.ai connectors

Add a custom connector with URL `https://gitea-mcp.knowslog.com/mcp`, enter the client ID under Advanced settings, leave the secret empty, then sign in to Gitea and approve.

### Bots and scripts (access token)

Clients that cannot do OAuth send `Authorization: Bearer <Gitea access token>` (Settings → Applications → Generate New Token). Locally `http://127.0.0.1:3031/mcp` works too.

- Upgrade: bump the image tag, then `docker compose pull mcp && docker compose up -d mcp`.
- Revoke the token under Settings → Applications when no longer needed.

## Notes

- Web installer is locked and self-registration is disabled. Create users as admin (Site Administration, or `docker exec -u git gitea gitea admin user create ...`).
- SSH is disabled: the tunnel only carries HTTP. Clone and push over HTTPS with a password or access token.
