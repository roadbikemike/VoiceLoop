#!/bin/sh
# Installs the pre-push hook that runs tools/privacy_check.sh. Run once per clone.
cd "$(git rev-parse --show-toplevel)" || exit 1
cat > .git/hooks/pre-push <<'H'
#!/bin/sh
# git passes: <local ref> <local sha> <remote ref> <remote sha> per ref on stdin
while read lref lsha rref rsha; do
  [ "$lsha" = "0000000000000000000000000000000000000000" ] && continue   # deleting a branch
  tools/privacy_check.sh "$rsha" "$lsha" || { echo "push blocked: fix the above, or bypass once with: git push --no-verify" >&2; exit 1; }
done
exit 0
H
chmod +x .git/hooks/pre-push tools/privacy_check.sh
echo "pre-push hook installed"
