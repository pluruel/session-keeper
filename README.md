# session-keeper

Runs [Claude Code](https://code.claude.com/docs) sessions on this PC and takes orders for them over HTTP. The sessions live in the keeper and not in the program that gives the orders, so a dashboard, a bot or a script can be restarted and updated while Claude goes on working.

It runs on Windows, needs Python 3.12 or later and `claude` in the `PATH`, and nothing else.

## What it does

A session is one `claude -p` process in a folder of yours. It stays there between its turns, so background tasks and subagents go on. The keeper passes messages to it, interrupts it, and says whether it works and how it ended. It knows no more than that, and only as long as it runs: titles, histories and whatever else you want to know of a session belong to the program that gives the orders, and Claude Code writes the conversation itself, to `~/.claude/projects`.

| Order | Does | Gives |
| --- | --- | --- |
| `POST /tell` | passes a message to a session, also in the middle of a turn. When it does not run, the keeper starts it first | `{"id", "message", "started"}` |
| `POST /control` | passes a request on to `claude` and gives its answer, for example to change the effort while it runs | `{"running", "answer"}` |
| `POST /interrupt` | ends the turn of a session, and the subagents that it has started | `{"interrupted"}` |
| `POST /end` | ends a session at once, whatever it does, and forgets it. Its conversation stays, and another `/tell` goes on with it | `{"ended"}` |
| `GET /sessions` | says what the sessions do that were told something since the keeper started | a list |

```
POST /tell       {"owner": "my-bot", "folder": "C:/code/shop", "model": "opus", "effort": "high",
                  "options": ["--permission-mode", "auto"], "text": "Fix the build"}
                 {"id": "0b5c…", "message": "77e1…", "started": true}

POST /control    {"owner": "my-bot", "id": "0b5c…",
                  "request": {"subtype": "apply_flag_settings", "settings": {"effortLevel": "high"}}}
                 {"running": true, "answer": {}}

POST /interrupt  {"owner": "my-bot", "id": "0b5c…"}
                 {"interrupted": true}

POST /end        {"owner": "my-bot", "id": "0b5c…"}
                 {"ended": true}

GET /sessions?owner=my-bot
                 [{"id": "0b5c…", "owner": "my-bot", "folder": "C:\\code\\shop", "model": "opus", "effort": "high",
                   "running": true, "working": true, "since": "2026-01-01T12:00:00.000Z", "failed": null}]
```

An order has everything that is needed to run it, so it can be sent again at any time, also after the keeper was started anew:

| Field of `/tell` | |
| --- | --- |
| `owner` | the name of the program that gives the order. Nobody else can give orders to its sessions |
| `text` | the message |
| `folder`, `model`, `effort`, `options` | how `claude` is started: `options` has further ones of its command line, such as the permission mode or the allowed tools. They count when a session starts, and not while it runs |
| `id` | the session, a UUID. Without it, a new one begins. A conversation that Claude Code has already goes on |
| `parent` | begins a new session as a copy of this conversation |
| `message` | the id, a UUID, under which Claude Code shall keep the message in its record of the conversation |
| `fields` | further fields of the message. With `{"priority": "now", "origin": {"kind": "human"}}` Claude reads at once what a person has typed, and the command that it waits for goes on in the background |

What `fields` and the `request` of `/control` may hold is up to Claude Code. The types of the [Agent SDK](https://code.claude.com/docs/en/agent-sdk/typescript) have the names: `SDKUserMessage`, and those that begin with `SDKControl`.

When a session ends, by `/end`, by itself or with the keeper, everything ends with it that it has started.

`running` says that the process is there, `working` that it is in a turn, and `since` when that began or ended. `failed` has the last thing that `claude` said when it ended with an error.

Each request needs the token of `~/.session-keeper/token`, which the keeper makes when it first starts:

```python
import json, pathlib, urllib.request

token = (pathlib.Path.home() / ".session-keeper" / "token").read_text()
order = {"owner": "my-bot", "folder": "C:/code/shop", "model": "opus", "effort": "high", "text": "Fix the build"}
request = urllib.request.Request("http://127.0.0.1:8791/tell", json.dumps(order).encode(), {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
print(json.load(urllib.request.urlopen(request)))
```

An order that cannot be followed gets the code 400 and `{"error": "…"}`.

## Who may do what

Whoever has the token can let Claude run commands on this PC. So the keeper listens at `127.0.0.1` only, and starts sessions only in the folders that `~/.session-keeper/folders.txt` lists, one in each line, and in what lies below them. The file is read at each start, so a change counts at once. List only folders that you trust: run in this way, Claude Code does not ask, and takes the settings and hooks that it finds there.

## Setting it up

List a folder, then make the keeper a task that starts at logon, without a window. In PowerShell, in this folder:

```powershell
mkdir ~\.session-keeper -Force
Add-Content ~\.session-keeper\folders.txt 'C:\code\shop'

$pythonw = python -c "import sys, pathlib; print(pathlib.Path(sys.base_prefix) / 'pythonw.exe')"
$me = "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 10 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew -Priority 5
Register-ScheduledTask -TaskName 'Session keeper' -Action (New-ScheduledTaskAction -Execute $pythonw -Argument 'keeper.py' -WorkingDirectory $PWD) -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $me) -Settings $settings -Principal (New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive)
Start-ScheduledTask 'Session keeper'
```

A task has a low priority by default, and everything that the sessions run would inherit it; that is why it is set here.

| | |
| --- | --- |
| `Start-ScheduledTask 'Session keeper'` | starts it |
| `Stop-ScheduledTask 'Session keeper'` | stops it, **and all its sessions** |
| `python keeper.py --port 8792` | runs it by hand, at another port |
| `~/.session-keeper/keeper.log` | what has started and ended, and errors |
| `python -m unittest` | tests it, with a stand-in for `claude` |

An update of the keeper ends its sessions, so first look with `GET /sessions` whether one works. That is also why it does so little.
