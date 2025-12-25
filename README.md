# RSPAM-IMAP

rspam-imap is a tool to help manage spam emails in your IMAP mailbox using Rspamd for spam detection.
It connects to your IMAP server, checks emails for spam, and can automatically move or delete them based on configurable thresholds.

## Features

- Connects to IMAP servers using secure authentication.
- Integrates with Rspamd to analyze email content.
- Automatically moves spam emails to a designated folder or deletes them.
- Supports learning spam and ham emails to improve detection accuracy.
- Configurable thresholds for spam scoring.

## Installation

1. Clone the repository:

```bash
git clone https://github.com/hackenbergstefan/rspam-imap.git
```

2. Navigate to the project directory:

```bash
cd rspam-imap
```

3. Start docker containers for Rspamd and Redis:

```bash
docker compose -f docker/compose.yaml up -d
```

4. Install the required Python packages:

```bash
uv sync
```

5. Configure rspam-imap by creating a configuration file:

```yaml
# ./rspam-imap.yaml
# Example configuration
rspam:
  host: "localhost"
  port: 11334
  password: "123"
  blacklist: ./docker/config/rspamd/local.d/local_blacklist.map.inc

imap:
  - host: "imap.example.com"
    port: 993
    username: "example@example.com"
    password: "password"
    spam_folder: "INBOX.Spam"
    score_delete: 15.0
    score_move: 5.0
    spam_delete_after: 30
```

6. Run rspam-imap (in a screen session):

```bash
screen -S rspam-imap
uv run rspam-imap run
```

## Hints

### Change Rspamd Password

```bash
password=$(docker compose -f docker/compose.yaml exec rspamd rspamadm pw)
echo "password = \"$password\"" > ./docker/config/rspamd/local.d/worker-controller.inc
```
