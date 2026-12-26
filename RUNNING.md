# Running the community bot

This snapshot contains the Discord bot and its scrim and warning modules. The planned stats.cc integration described in the README is still in development. This version does not use a stats.cc API key.

## Local setup

Use Python 3.12 and a separate test bot in a test server. Enable the Server Members, Presence and Message Content intents in the Discord Developer Portal. Use a working directory where the bot can write local data.

1. Install the dependencies with `python -m pip install -r requirements.txt` in a virtual environment.
2. Create a local `.env` next to `main.py`. Fill in the bot token and Discord IDs below. All IDs are required. Use a fresh bot token dedicated to this test server.
3. Run `python main.py` from the project directory. Use `/관리자패널` as the configured owner to set up the server's channels and roles.

```dotenv
DISCORD_TOKEN=
OWNER_ID=
SCRIM_DEFAULT_ALERT_ROLE_ID=
SCRIM_DEFAULT_RULES_CHANNEL_ID=
SCRIM_CATEGORY_ID=
SCRIM_LOBBY_ID=
SCRIM_TEAM_1_ID=
SCRIM_TEAM_2_ID=
SCRIM_SPECTATOR_ID=
SCRIM_CHAT_ID=
```

The lobby, team and spectator IDs identify four voice channels in the scrim category. Use a text channel for the scrim chat. For server-specific command sync, optionally set `TEST_GUILD_ID`. The optional `ALLOWED_GUILD_ID` makes the bot leave other servers on startup.

Keep the token, `.env`, `config.json`, `warnings.sqlite3`, ticket archives and logs private. The published files exclude live server settings and member records.
