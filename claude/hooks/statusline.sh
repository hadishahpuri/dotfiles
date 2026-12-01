#!/usr/bin/env bash
# Claude Code status line: model · dir · git branch · context used · session cost.

input=$(cat)
cwd=$(jq -r '.workspace.current_dir // .cwd // ""' <<<"$input")
branch=$(git -C "$cwd" branch --show-current 2>/dev/null)

jq -r --arg branch "$branch" '
  def c(n): "\u001b[" + n + "m";
  (.context_window.used_percentage // 0 | floor) as $ctx |
  (if $ctx >= 80 then "31" elif $ctx >= 50 then "33" else "32" end) as $ctxc |
  c("1;34") + (.model.display_name // "?") + c("0")
  + c("90") + " · " + c("0") + ((.workspace.current_dir // .cwd // "") | split("/") | last)
  + (if $branch != "" then c("90") + " · " + c("35") + $branch + c("0") else "" end)
  + c("90") + " · ctx " + c($ctxc) + ($ctx | tostring) + "%" + c("0")
  + c("90") + " · $" + ((.cost.total_cost_usd // 0) * 100 | round / 100 | tostring) + c("0")
' <<<"$input"
