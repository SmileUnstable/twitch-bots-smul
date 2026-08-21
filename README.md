# Twitch bots

Two background Twitch chat bots deployed with Docker Compose:

- `asya-bot`
- `marshall-bot`

There is no web dashboard and no public port. Runtime tokens and command data
are kept in Docker volumes. Secrets must be configured in Coolify environment
variables and must never be committed to Git.

The `valheim/` directory contains a separate Coolify deployment for the
restored dedicated Valheim server. Its world and installation are stored on
the host under `/data/valheim`; credentials stay in Coolify secrets.
