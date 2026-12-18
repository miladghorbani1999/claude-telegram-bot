# Claude Code from Telegram

[راهنمای فارسی](README.fa.md)

Run and resume Claude Code sessions on your Mac from a private Telegram chat. The bot uses long polling and the Claude Code CLI. It has no Python runtime dependencies beyond the standard library. The Telegram menus and replies are in Persian.

- Browse local Claude Code transcripts, search by project or conversation, and open recent history.
- Send prompts, images, albums, and documents. Receive progress updates and download files from the Mac.
- Select a model, effort level where supported, and permission mode. View usage, queue work, or stop active jobs.
- Run shell commands and optionally start local development services and Cloudflare Quick Tunnels from configured profiles.

## Screenshot

<p align="center">
  <img src="docs/screenshots/menu.png" alt="Main menu of the bot in Telegram" width="360">
</p>

The main menu: recent sessions, projects, starting and stopping a project, port status, model and effort, permissions, queue, usage, and restart.

## Requirements

- macOS and Python 3.10 or newer.
- Claude Code CLI installed and authenticated as the macOS user running the bot.
- A Telegram bot token from BotFather and the numeric ID of your private chat with the bot.
- Optional tools for project profiles, such as Docker Compose, npm, and `cloudflared`.

This is an independent project with no affiliation with Anthropic. Use of the Claude Code CLI is subject to Anthropic's applicable terms.

## Install and run

From the repository root on the Mac that will run the bot:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
umask 077
cp .env.example .env
chmod 600 .env
```

Set `TELEGRAM_BOT_TOKEN` in `.env`. If you need to find your chat ID, leave `TELEGRAM_ALLOWED_CHAT_ID` blank, run `.venv/bin/claude-telegram-bot`, and send `/start` in a private chat with your bot. Stop the bot, put the numeric ID it replies with into `.env`, and start it again. Use one poller per bot token.

### Configuration

Run from a dedicated working directory. The bot reads `.env` and `projects.json` there and stores state and incoming files there. Use plain `KEY=value` lines. Existing environment variables take precedence.

| Variable | Meaning and default |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | BotFather token. Required. |
| `TELEGRAM_ALLOWED_CHAT_ID` | One private chat ID. The sender ID must also match. |
| `TELEGRAM_API_IP` | Optional IPv4 or IPv6 address for the Telegram API host. Empty uses DNS. TLS still verifies the Telegram hostname. |
| `CLAUDE_BIN` | Claude executable, default `~/.local/bin/claude`. Set an absolute path or a name on the service's `PATH`. |
| `CLAUDE_PROJECTS_DIR` | Local Claude transcript directory, default `~/.claude/projects`. |
| `PROJECTS_ROOT` | Base for relative project profile paths and for shortening paths in the session menu, default `~/Projects`. |
| `CLOUDFLARED_BIN` | Quick Tunnel executable, default `/opt/homebrew/bin/cloudflared`. Set the path for other installations. |

### Project profiles

To enable `/up`, `/down`, and `/ports`, copy `projects.example.json` to `projects.json` and edit it for your own projects. Without a profile the bot initializes an empty configuration.

Each profile has a display `name` and a list of `parts`. Set each part's `dir` to an absolute path, a path starting with `~/`, or a path relative to `PROJECTS_ROOT`. A part runs a command (`cmd`) or Docker Compose (`docker`). Configure a loopback health check with `host_candidates` and `port`, plus an optional HTTP `path`. The example shows how to start dependent parts using `start_after` and pass tunnel URLs to them using `env_from_tunnels`. Remove a part's `expose` entries to keep the service local.

The bot tracks the infrastructure it starts. `/down` can close tunnels and stop tracked processes or remove tracked Compose containers. Compose networks and volumes remain on the Mac. Project logs are stored in `~/Library/Logs/claude-telegram-bot/projects/`.

## Commands

| Command | Action |
| --- | --- |
| `/start`, `/menu`, `/help` | Open the menu or help. |
| `/new [path]`, `/history`, `/search <text>` | Start a session, show the last six messages, or search transcripts. |
| `/get <path>` | Download a file. Relative paths use the selected session's directory. |
| `/sh <command>` | Run a shell command in the selected session's directory. |
| `/model` | Select the model and effort level. |
| `/queue`, `/clearqueue`, `/stop` | Inspect or clear the queue, or stop the current session's job. |
| `/status`, `/usage` | Show bot status and today's usage recorded by the bot. |
| `/up`, `/down`, `/ports` | Start configured services, stop tracked resources, or check ports and tunnels. |
| `/restart` | Restart the bot's launchd agent. |

The bot runs up to three sessions concurrently and queues up to ten messages. Incoming files are limited to 20 MB and outgoing files to 45 MB. Voice messages are disabled.

## Run as a launchd agent

Test the bot in the foreground first, then stop it. Copy the [launchd template](deploy/com.example.claude-telegram-bot.plist) to your user LaunchAgents directory and replace every `/absolute/path/to/claude-telegram-bot` with the absolute path to the installed checkout. Keep the label as supplied for `/restart`. The working directory must contain your local `.env`. Create the `logs` directory and adjust the agent's `PATH` if your tools need additional directories.

```sh
mkdir -p logs "$HOME/Library/LaunchAgents"
cp deploy/com.example.claude-telegram-bot.plist "$HOME/Library/LaunchAgents/"
# Edit the copied file and replace the path placeholders before loading it.
plutil -lint "$HOME/Library/LaunchAgents/com.example.claude-telegram-bot.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.example.claude-telegram-bot.plist"
```

The agent runs in your logged-in macOS session and restarts on exit. To unload it, run `launchctl bootout "gui/$(id -u)/com.example.claude-telegram-bot"`.

## Security

Use one private chat and keep the bot token secret. Anyone who controls the authorized Telegram account can control the bot. Full-access Claude mode can run anything your macOS account can run, and `/sh` can read files and run shell commands independently of Claude's permission settings. Quick Tunnels are public and unauthenticated by the bot. Keep secrets out of prompts, chat messages, and project logs. See [SECURITY.md](SECURITY.md) for details and reporting instructions.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) for development checks. Released under the [MIT License](LICENSE).
