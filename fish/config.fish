function fish_greeting
    starship init fish | source
end

function cd -w='cd'
  builtin cd $argv || return
  check_directory_for_new_repository
end

function check_directory_for_new_repository
  set current_repository (git rev-parse --show-toplevel 2> /dev/null)
  if [ "$current_repository" ] && \
    [ "$current_repository" != "$last_repository" ]
    onefetch
  end
  set -gx last_repository $current_repository
end

function cz --description 'Open a Claude Code workspace (agents | shells | chat)'
    # cz <name> [dir] — name defaults to the directory's name.
    # Outside Zellij: a new session of its own in this terminal, named <name>
    # (<name>-2, -3… when that is taken), ending when Claude exits or the
    # terminal closes — never attached to a workspace in another terminal.
    # Inside Zellij: add the workspace as a new tab of the current session.
    set -l dir (pwd)
    if test (count $argv) -ge 2
        set dir (realpath $argv[2]); or return 1
    end
    set -l name (basename $dir)
    test (count $argv) -ge 1; and set name $argv[1]

    if set -q ZELLIJ
        # The layout's own tab name wins over --name, so rename afterwards.
        set -l tab (zellij action new-tab --layout claude --cwd $dir)
        and zellij action rename-tab-by-id $tab $name
    else
        set -l taken (zellij list-sessions --short 2>/dev/null)
        set -l session $name
        set -l n 2
        while contains -- $session $taken
            set session $name-$n
            set n (math $n + 1)
        end
        # --layout with --session would add a tab to an EXISTING session.
        # Closing the terminal quits the session instead of leaving it
        # running detached; the chat itself stays resumable with /resume.
        cd $dir; and zellij --session $session --new-session-with-layout claude \
            options --on-force-close quit --session-serialization false
    end
end

# source ~/env.fish

# Editor
alias vim "nvim"
set -x EDITOR "nvim"
abbr v "vim"

# Dockers
abbr dcu "docker-compose -f docker-compose.yml up -d"
abbr dcd "docker-compose -f docker-compose.yml down"
abbr dcpu "docker-compose -f docker-compose.prod.yml up -d"
abbr dcpd "docker-compose -f docker-compose.prod.yml down"

# Git
abbr gu "git pull"
abbr gp "git push -u origin HEAD"
abbr gl "git log"
abbr gst "git status"
abbr gco "git checkout"
abbr gdi "git diff"
abbr gre "git rebase"
abbr gcm 'git commit -m "'
abbr gca "git commit --amend"
abbr parent "git log --first-parent"

# Ctrl+Backspace
bind \b backward-kill-word

# Ctrl+Delete
bind \e\[3\;5~ kill-word

# Search by Ctrl+p and Ctrl+n
bind \cp history-search-backward
bind -M insert \cp history-search-backward
bind  \cn history-search-forward
bind -M insert \cn history-search-forward

# Complete command
bind \ce end-of-line
bind -M insert \ce end-of-line
bind \ca forward-bigword
bind -M insert \ca forward-bigword


# Fun functions
alias coffee 'termdown "3m" && sh -c "speaker-test -t sine -f 1000 -l 1 & sleep .5 && kill -9 \$!" 2>&1 > /dev/null'
alias download 'aria2c -c -x 10 -s 10'
alias kodi 'kodi --standalone --windowing=x11'

## SSH
set -Ux GNOME_KEYRING_CONTROL /run/user/1000/keyring
set -Ux SSH_AUTH_SOCK /run/user/1000/keyring/ssh

## Vi Mode
fish_vi_key_bindings
set fish_cursor_default block
set fish_cursor_insert line
set fish_cursor_replace_one underscore
set fish_cursor_visual underscore

## Rust
set -Ua fish_user_paths $HOME/.cargo/bin

# pnpm
set -gx PNPM_HOME "/Users/hadi/Library/pnpm"
if not string match -q -- $PNPM_HOME $PATH
  set -gx PATH "$PNPM_HOME" $PATH
end
# pnpm end
