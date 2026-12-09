# VoiceLoop: rules for every session that works in this repo (Mac server session, Linux firmware session)

This repository is **public**. Before anything else, in every clone:

1. **Git identity.** `git config user.name roadbikemike` and `git config user.email roadbikemike@users.noreply.github.com`.
   Never commit with any other address.
2. **Install the pre-push check once per clone:** `sh tools/install_hooks.sh`. It runs `tools/privacy_check.sh` before every
   push and blocks non-noreply authors, email addresses, `/Users/...` or `/home/...` paths, real MAC addresses, keys, and
   tracked data files. Never push with `--no-verify`; if the check is wrong, fix the check in a commit.
3. **Never commit** `config.toml`, anything under `data/` (recordings of the user's voice, databases, logs, caches),
   `*.wav`, `.env`, built firmware images, or Wi-Fi names and passwords. They are git-ignored; do not force-add them.
4. **History was rewritten on 2026-12-08** (an old author address was removed). A clone made before that has the old
   history: run `git fetch origin && git reset --hard origin/main` (or the branch you work on) before committing, and
   never force-push an old branch over the new one.
5. Say what was scanned before each push, and keep commit messages free of names, addresses and device identifiers.
6. Ask the user before restarting the server, flashing a speaker, committing, or pushing.
