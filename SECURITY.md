# Security

Configure one private Telegram chat. The bot checks both the chat ID and the sender ID against `TELEGRAM_ALLOWED_CHAT_ID` before accepting commands or callbacks. When the setting is empty, the bot only replies with the chat ID for setup. Disable group access for the bot and protect the authorized Telegram account.

This bot delegates the Mac account's authority. Claude's full-access mode (`bypassPermissions`) can run arbitrary commands with that account's permissions. `/sh` is independent of Claude's permission mode. It can read files and run shell commands. Some read-only commands run immediately, while other commands ask for confirmation. File-transfer path checks offer limited protection and can be bypassed through arbitrary code execution. Treat Claude output, shell output, attachments, and project logs as potentially sensitive.

Cloudflare Quick Tunnels expose configured local services at public URLs without bot-provided authentication. Anyone with a link can reach the service. Enable tunnels only for services you intend to expose, and add authentication at the service when needed.

Keep the bot token secret and restrict access to `.env`, profiles, transcripts, logs, and bot state. Telegram receives the content sent through the bot. Claude receives prompts and selected context, including project diagnostics when you opt in to a repair. Redaction of diagnostics is best-effort. Keep secrets out of messages and logs.

Report vulnerabilities through the repository's private vulnerability reporting feature if enabled, or contact its maintainers privately. Include the affected version, impact, and reproduction details with synthetic data. If a token is exposed, revoke it through BotFather and replace it before restarting the bot.
