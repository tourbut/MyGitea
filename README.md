# MyGitea

Self-hosted Gitea at https://gitea.knowslog.com, served by Docker and exposed through the existing Cloudflare tunnel `orca`.

## Layout

- `docker-compose.yml`: Gitea (SQLite) bound to `127.0.0.1:3030` only, plus the Actions runner, the MCP server (`127.0.0.1:3031`) and its OAuth front (`127.0.0.1:3032`). Data lives in the Docker volume `mygitea_gitea-data`.
- Tunnel ingress (outside this repo, `~/.cloudflared/config.yml`). Order matters: the path rule must come before the catch-all for the same host.

  ```yaml
  - hostname: gitea.knowslog.com
    service: http://127.0.0.1:3030
  - hostname: gitea-mcp.knowslog.com
    path: ^/(\.well-known/oauth-|register$|authorize$|callback$|token$)
    service: http://127.0.0.1:3032
  - hostname: gitea-mcp.knowslog.com
    service: http://127.0.0.1:3031
  ```

  Check a rule with `cloudflared tunnel ingress rule https://gitea-mcp.knowslog.com/token`.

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

`mcp` service runs the official [gitea-mcp](https://gitea.com/gitea/gitea-mcp) server in streamable HTTP mode with `-oauth`; `mcp-oauth` sits beside it so OAuth clients need only the URL.

- Local: `http://127.0.0.1:3031/mcp`. Public: `https://gitea-mcp.knowslog.com/mcp` (tunnel).
- The server holds no token. Every request needs `Authorization: Bearer <token>`, either a Gitea access token or a Gitea OAuth token, and acts as that user. Missing or rejected tokens get `401` with an OAuth challenge.
- `GITEA_HOST` is the public URL, not `http://gitea:3000`: it is what gitea-mcp advertises.

### OAuth front (`mcp-oauth`)

Gitea has no dynamic client registration (DCR), so clients that only take a URL (claude.ai without a client ID, Claude Code, Codex, Orca bot tools) could not sign in. `mcp-oauth/server.py` (stdlib Python, no state on disk) fills the gap:

| Path | Does |
|------|------|
| `/.well-known/oauth-protected-resource[/mcp]` | gitea-mcp's document, with `authorization_servers` pointed at `https://gitea-mcp.knowslog.com` |
| `/.well-known/oauth-authorization-server` | metadata naming the endpoints below; PKCE `S256`, public clients only |
| `/register` | DCR: returns the fixed client ID of the public app below if every `redirect_uri` is allowed, else `400 invalid_redirect_uri` |
| `/authorize` | checks the client's `redirect_uri` and PKCE, then sends the browser to Gitea with `redirect_uri=https://gitea-mcp.knowslog.com/callback` and the client's redirect in a signed, 10-minute `state` |
| `/callback` | verifies that `state` and hands the code to the client's redirect URI |
| `/token` | forwards to Gitea; for `authorization_code` it swaps `redirect_uri` for `/callback`, which is what Gitea saw |

Tokens are plain Gitea tokens; gitea-mcp still validates each one against Gitea.

Allowed redirect URIs: any `http://localhost`, `http://127.0.0.1` or `http://[::1]` URI with any port and path (RFC 8252 loopback), plus the exact URIs in `ALLOWED_REDIRECT_URIS` (now `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`). Anything else is refused, so the front is not an open redirector; add a new hosted client's callback there. The Gitea app needs no new entry per client: Gitea only ever sees `/callback`.

Restarting `mcp-oauth` voids sign-ins in progress (the `state` key is per process); clients just retry. Test: `python3 -m unittest discover mcp-oauth`.

### OAuth application

One public OAuth2 application (PKCE, no secret) is registered under the owner's Settings → Applications: `gitea-mcp (Claude)`. `mcp-oauth` hands its client ID (in `docker-compose.yml`, not a secret) to every client. Redirect URIs:

| URI | Client |
|-----|--------|
| `https://gitea-mcp.knowslog.com/callback` | everything that signs in through `mcp-oauth` (all clients now) |
| `https://claude.ai/api/mcp/auth_callback` | legacy: claude.ai connectors added with the client ID before `mcp-oauth` |
| `http://localhost:33418/callback` | legacy: Claude Code with `--callback-port 33418` |
| `http://127.0.0.1/callback/U0OfHK4R5sou` | legacy: Codex with a static `client_id` |
| `http://127.0.0.1/callback` | legacy: generic loopback clients |
| `http://localhost:33419/oauth/callback` | legacy: Orca bot tools via `mcp-remote` |

The legacy entries only matter for a client that talks to Gitea directly; they can go once no such client is left. Gitea issues 1-hour access tokens with refresh tokens; clients refresh through `/token` without a secret.

### Agent CLIs (OAuth, per user)

Use the public URL: OAuth discovery names it as the resource, and the local URL would not match.

- Claude Code (repeat per config dir, e.g. with `CLAUDE_CONFIG_DIR=...`):

  ```bash
  claude mcp add --transport http --scope user gitea https://gitea-mcp.knowslog.com/mcp
  claude mcp login gitea            # or /mcp → gitea → Authenticate inside a session
  ```

- Codex (`~/.codex/config.toml`), then `codex mcp login gitea`:

  ```toml
  [mcp_servers.gitea]
  url = "https://gitea-mcp.knowslog.com/mcp"
  ```

Without a local browser, add `--no-browser` to either login command, open the printed URL elsewhere, sign in to Gitea, approve, and paste the final `http://localhost:...`/`http://127.0.0.1:...` URL from the address bar back into the prompt.

Older registrations made with `--client-id ... --callback-port 33418` (Claude Code) or `[mcp_servers.gitea.oauth] client_id/callback_url` (Codex) keep working unchanged.

Check: `claude mcp list` / `codex mcp list` show `gitea` connected / logged in. Without a valid token the server answers 401, so "Connected" means the login works.

### Orca bots

```bash
orca bot tools add https://gitea-mcp.knowslog.com/mcp --name gitea-mcp --bot <bot>
orca bot tools connect gitea-mcp --bot <bot>
```

Use a name other than `gitea`, which bots already inherit from Claude Code. `connect` opens the sign-in in the system default browser; it must be signed in to Gitea there (or open the same URL in a browser that is) and approve.

### claude.ai connectors

Add a custom connector with URL `https://gitea-mcp.knowslog.com/mcp` and leave the advanced settings empty, then sign in to Gitea and approve. A connector added earlier with the client ID keeps working.

### Bots and scripts (access token)

Clients that cannot do OAuth send `Authorization: Bearer <Gitea access token>` (Settings → Applications → Generate New Token). Locally `http://127.0.0.1:3031/mcp` works too.

- Upgrade: bump the image tag, then `docker compose pull mcp && docker compose up -d mcp`.
- Revoke the token under Settings → Applications when no longer needed.

## Notes

- Web installer is locked and self-registration is disabled. Create users as admin (Site Administration, or `docker exec -u git gitea gitea admin user create ...`).
- SSH is disabled: the tunnel only carries HTTP. Clone and push over HTTPS with a password or access token.
