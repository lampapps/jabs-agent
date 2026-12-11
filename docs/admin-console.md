# Admin console

`sudo jabs-agent` (or `jabs-agent admin`) opens a terminal console built with Textual. It is the same operations as the command line, with dialogs: nothing needs a web page. Move between tabs with the number keys or the mouse; the footer shows the keys of the current tab and `q` quits.

| Tab | For |
| --- | --- |
| Jobs | List jobs with schedules and last result; create a job from a template, edit its file, enable or disable schedules |
| Run | Start a job (normal, dry run, init, prune) and follow its log; stop a running job |
| Status | Overview of the tick timer, running jobs and the dashboard connection |
| Files | Edit `config.yaml`, `common_exclude.yaml`, `.env` and the rsync remote password files |
| Repository | Restic: snapshots, browse and find files, restore, check, initialise the repository |
| Verify | Rsync: quick and deep verify of a job's pairs |
| Service | The timer and service state, update check and update, permissions check and fix |
| Diagnostics | Config check, paths, remotes, test email, storage report, reset |
| Docs | Read the install's own Markdown files (README, `docs/`) in the terminal |

Tabs are numbered 1 to 9 in the order above.

The console only edits the same files described in [Configuration](configuration.md) and runs the same code as the commands in [Usage](usage.md). A file you edit in it is validated when saved, and files it creates get the owner and modes the agent requires. It runs as root, because the agent does.
