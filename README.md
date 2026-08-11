# Twitch bots

Two background Twitch chat bots deployed with Docker Compose:

- `asya-bot`
- `marshall-bot`

There is no web dashboard and no public port. Runtime tokens and command data
are kept in Docker volumes. Secrets must be configured in Coolify environment
variables and must never be committed to Git.
