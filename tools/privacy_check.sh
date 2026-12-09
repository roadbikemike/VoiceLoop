#!/bin/sh
# Blocks a push that would publish personal data. Used by .git/hooks/pre-push (see tools/install_hooks.sh), or run
# by hand: tools/privacy_check.sh <old-sha> <new-sha>   (checks the commits in old..new; old = 0000.. means all).
# Generic rules only; this file must not contain anything personal.
OLD=${1:-}; NEW=${2:-HEAD}
ZERO=0000000000000000000000000000000000000000
if [ -z "$OLD" ] || [ "$OLD" = "$ZERO" ]; then RANGE="$NEW"; else RANGE="$OLD..$NEW"; fi
bad=0
fail() { echo "privacy check: $1" >&2; bad=1; }

# 1. every author and committer in the range is the GitHub noreply address
other=$(git log --format='%an <%ae>%n%cn <%ce>' "$RANGE" | sort -u | grep -v -E '<[^>]+@users\.noreply\.github\.com>$|<noreply@anthropic\.com>$')
[ -n "$other" ] && fail "commit author/committer is not a noreply address: $(echo "$other" | tr '\n' ';')"

# 2. no commit message names an email address (other than noreply ones)
msgs=$(git log --format='%B' "$RANGE" | grep -o -E '[A-Za-z0-9][A-Za-z0-9._%+-]*@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' | grep -v -E '@users\.noreply\.github\.com$|^noreply@anthropic\.com$|@example\.(com|org)$' | sort -u)
[ -n "$msgs" ] && fail "commit message has an email address: $(echo "$msgs" | tr '\n' ' ')"

# 3. added lines: email addresses, home-directory paths, MAC addresses, key material
added=$(git log -p --format='' --no-color "$RANGE" 2>/dev/null | grep -E '^\+' | grep -v -E '^\+\+\+ ')
hit() { echo "$added" | grep -E "$1" | head -3 | cut -c1-110; }
e=$(echo "$added" | grep -o -E '[A-Za-z0-9][A-Za-z0-9._%+-]*@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' | grep -v -E '@users\.noreply\.github\.com$|^noreply@anthropic\.com$|@example\.(com|org|net)$|@(localhost|test)$' | sort -u)
[ -n "$e" ] && fail "added lines contain an email address: $(echo "$e" | tr '\n' ' ')"
p=$(hit '(/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)'); [ -n "$p" ] && fail "added lines contain a home-directory path: $p"
m=$(echo "$added" | grep -o -i -E '\b[0-9a-f]{2}(:[0-9a-f]{2}){5}\b' | grep -v -i -E '^(02|aa:bb:cc|00:00:00|11:22:33|de:ad:be|ff:ff:ff|12:34:56)' | sort -u | head -3 | tr '\n' ' ')  # placeholders (02:..., aa:bb:cc...) are fine
[ -n "$m" ] && fail "added lines contain a MAC address: $m"
k=$(hit '(BEGIN [A-Z ]*PRIVATE KEY|api[_-]?key *[=:] *["'"'"']?[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,})'); [ -n "$k" ] && fail "added lines look like a key or token: $k"

# 4. files that hold your data must not be tracked in the range
files=$(git log --name-only --format='' "$RANGE" 2>/dev/null | sort -u | grep -E '(^data/|^config\.toml$|\.wav$|\.env$|\.db$|\.sqlite3?$|secret|credentials)' )
[ -n "$files" ] && fail "files that must stay local are in the push: $(echo "$files" | tr '\n' ' ')"

[ $bad -eq 0 ] && echo "privacy check: clean ($RANGE)" >&2
exit $bad
