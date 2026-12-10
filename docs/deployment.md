# Public deployment without paid managed services

`deploy/compose.yml` runs the complete stack on a machine you control. It uses open-source PostgreSQL, Redis, Nginx and Caddy; no paid database, Redis, authentication or hosting API is required. Public reachability still requires a host, network access and a hostname you control (an existing or free DNS name can work). This repository does not claim an actual public deployment or a universally free hosted VM.

1. Install Docker Engine with Compose on the host and clone this branch.
2. Copy `.env.example` to `.env`. Generate **two distinct** hex secrets with `python -c 'import secrets; print(secrets.token_hex(32))'`. Hex avoids URL-encoding issues in `DATABASE_URL`. Set `SITE_ADDRESS` to a hostname resolving to the host's public IP; omit `https://` and paths.
3. Permit inbound ports 80 and 443. PostgreSQL, Redis, backend and frontend have no public published ports in this configuration.
4. Run `docker compose --env-file .env -f deploy/compose.yml up -d --build`. Caddy obtains/renews HTTPS certificates. Secure cookies and the exact HTTPS Origin are configured together. Do not create a second scheduler service without retaining the database advisory-lock path.
5. Verify `https://YOUR_HOST/ready`, sign in, create a trip, and repeat the two-browser collaboration/conflict demo from the README.

Use `docker compose --env-file .env -f deploy/compose.yml logs backend scheduler` to diagnose failures. The backend logs redact request content; reverse proxies deliberately omit URL access logging because invitation tokens appear in paths. Auth routes have an Nginx burst rate limit. Do not rely on that alone for an adversarial public service.

Back up PostgreSQL before upgrades:

```bash
docker compose --env-file .env -f deploy/compose.yml exec -T db \
  pg_dump -U tripsync tripsync > tripsync-backup.sql
```

The one-shot migration service runs before workers start. To upgrade existing data, back it up, rebuild, and recreate the migration service (`docker compose --env-file .env -f deploy/compose.yml run --rm migrate`) before restarting backend/scheduler. Test restoration on a separate database. Do not use `down -v` on a data-bearing deployment: it deletes named volumes.

Redis contains transient notifications only; PostgreSQL is the replay source. Losing Redis does not erase itinerary data or events. Losing the PostgreSQL volume does. Keep secrets and backups outside source control, and avoid seeding shared public demo passwords.

The default root `docker-compose.yml` is for localhost: it binds ports 5173 and 8000 to 127.0.0.1 and uses development HTTP cookies. `deploy/compose.yml` is the public HTTPS configuration. GitHub CI builds and smoke-tests the localhost stack; domain routing and public TLS issuance require your host and are not claimed as verified deployment.
