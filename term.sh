#!/bin/zsh
# Run a script in this folder through Terminal.app (which has Bluetooth permission) and print its output.
out=$(mktemp -t spark); : > $out
osascript -e "tell application \"Terminal\" to do script \"cd ~/hobby/spark && uv run python $* > $out 2>&1; echo __done__ >> $out; exit\"" >/dev/null
for i in {1..120}; do grep -q __done__ $out && break; sleep 1; done
grep -v __done__ $out; rm -f $out
