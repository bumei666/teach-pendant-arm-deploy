---
name: teach-pendant-arm-deploy
description: Use this skill when the user wants to turn the local teach_pandant workspace into an armv7 teach-pendant program that is cross-built on lyx, deployed to the board, and configured for auto-start. This skill is for deployment through lyx as a cross-build host, not for running the app natively on lyx.
---

# Teach Pendant ARM Deploy

This skill handles the full deployment path for `teach_pandant`:

1. Read the local `teach_pandant` workspace and sibling `jxb` assets.
2. Sync sources to `lyx`.
3. Cross-build an `armv7` binary on `lyx` with the preinstalled Arago SDK.
4. Deploy the result to the board under `/userfs/app/teach_pandant`.
5. Install `/userfs/app/SmartRobot` and make sure `/etc/startup.sh` will auto-start it.

Use this skill when the user asks to deploy, port, publish, or update the pendant program on the `armv7` board.

Do not use this skill for:
- Native `lyx` runtime debugging.
- General local Qt/CMake development that does not need the board.

## Workflow

Run the deployment script from the current `teach_pandant` workspace:

```bash
python3 /home/ubuntu/.codex/skills/teach-pendant-arm-deploy/scripts/deploy_teach_pendant_arm.py --project-dir "$PWD"
```

If the working directory is not the project root, pass `--project-dir` explicitly.

The script defaults to the current deployment topology:
- `lyx`: `192.168.10.125`, user `lyx`
- board: `192.168.10.245`, user `root`
- board app dir: `/userfs/app`

Override any of these with flags or environment variables when needed.

## Rules

- Treat `lyx` only as a cross-build host.
- Do not create or maintain a separate `lyx`-native source variant.
- Keep `CMakeLists.txt` source/header lists accurate. The deployment script generates the remote `.pro` file from those lists.
- If deployment succeeds, report the board log path: `/userfs/app/teach_pandant/run.log`.
- If deployment fails, report the exact stage: sync, cross-build, package, board deploy, startup patch, or restart.

## Resource

- `scripts/deploy_teach_pendant_arm.py`: full sync, cross-build, deploy, and auto-start workflow
