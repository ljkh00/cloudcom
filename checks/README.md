# Course checks

| Check | What it does | When it runs |
| --- | --- | --- |
| `check_course.py` | Compares names, versions and links across all weeks | Every pull request and every push to `main` |
| `replay_labs.py` | Does the labs of Weeks 1 to 9 in order, in one project folder | When a lab changes, and every Monday |

Neither check judges whether an explanation is correct.

## Tagging a lab code block

Every `<pre>` in a lab needs a `data-replay` tag. The website ignores it. The value is JSON inside single quotes. Write `'` as `&#39;`, `<` as `&lt;` and `>` as `&gt;` inside it.

```html
<pre data-replay='{"do": "bash", "expect": ["Login successful"]}'>
```

| To | Tag |
| --- | --- |
| Run commands | `{"do": "bash"}` |
| Open a shell with `docker exec -it`, then type the rest | `{"do": "shell"}` |
| Type into MySQL, Redis or MongoDB | `{"do": "mysql"}`, `{"do": "redis"}`, `{"do": "mongosh"}` |
| Create or replace a file | `{"do": "write", "files": ["backend/db.js"]}` |
| Add to the end of a file | `{"do": "append", "files": ["backend/init.sql"]}` |
| Paste into a file | `{"do": "edit", "files": ["docker-compose.yml"], "edit": {"before": "^volumes:"}}` |
| Compare the student's Compose file with ours | `{"do": "compare", "same_as": "week05/lab5.1_docker-compose.yml"}` |
| Leave it out | `{"skip": "read only"}` |

Options:

- `expect`: text that must appear in the output. Add this wherever you can. Without it, `curl` counts as a success even when the server replies with an error.
- `fails`: `true` when a command is meant to fail.
- `wait`: a URL that must answer before the block runs.
- `until`: for a command that never ends, the text that shows it has started. `for` is the number of seconds to let it run.
- `in`: the folder to start in, counted from `~/cloudeats-app`.
- `pre`: commands to run first, for steps the lab describes in words. `github_merge BRANCH` merges a pull request on the pretend GitHub. `deploy_job` runs the deploy job from `ci.yml`.
- `needs`: programs that must be installed, otherwise the block is skipped.

Edits use `after`, `before` or `replace` with a pattern that matches one line. `replace` can take `until` for the last line to replace. `nth` picks a match when there are several, `lines` uses only part of the block (`"3-7"`), `shift` moves the place by some lines, and `suffix` adds text to the last line.

## What the replay cannot check

VirtualBox, SSH and VS Code setup in Week 1, a real self-hosted runner, and how pages look in a browser. To list every skipped block, search the labs for `"skip"`.

## Running it yourself

```bash
python3 checks/replay_labs.py --list      # only check the tags, takes a second
python3 checks/replay_labs.py             # run everything
```

The full run removes containers named `cloudeats-*` and the `cloudeats-app` volumes. Do not run it on a VM with CloudEats work you want to keep.
