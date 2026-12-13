# Admin console

`sudo jabs-agent` (or `jabs-agent admin`) opens a terminal console built with Textual. It uses the same code as the command line, with dialogs: nothing needs a web page, and the console does not have to offer every command-line subcommand. Move between tabs with the number keys or the mouse; the footer shows the keys of the current tab (each action is also a button in the tab) and `q` quits.

| Tab | For |
| --- | --- |
| Jobs | List jobs with schedules and last result; create a job from a template, edit its file, delete it; start a job (live or dry run, init, prune) and follow its log; stop a running job |
| Status | Overview of the tick timer, running jobs and the dashboard connection |
| Config | Edit `config.yaml`, `common_exclude.yaml`, `.env` and the rsync remote password files |
| Repository | Restic, for `repo_path` or any job's repository (`p`): snapshots, browse a snapshot and restore marked files (`b`), find a file across all snapshots (`f`), check, initialise |
| Verify | Rsync: quick and deep verify of a job's pairs |
| Service | The timer, service and job units with their journal (keys for start, stop, enable, disable, install, update; `[` and `]` resize the unit list and journal, remembered across restarts) |
| Diagnostics | Config check, paths, remotes, test email, storage report, reset |
| Docs | Read the install's own Markdown files (README, `docs/`) in the terminal |

Tabs are numbered 1 to 8 in the order above.

The console only edits the same files described in [Configuration](configuration.md) and runs the same code as the commands in [Usage](usage.md). A file you edit in it is validated when saved, and files it creates get the owner and modes the agent requires. It runs as root, because the agent does.
