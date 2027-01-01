## Misc. Aliases

alias awsconfig='nvim ~/.aws/config'  # @doc Edit AWS config file in Neovim
alias bl='backlog'  # @doc Alias for backlog command from skill-tree
alias cb='tee >(~/projects/dotfiles/scripts/tmux-copy-to-clipboard.sh)' # @keep # @doc Copy stdin to clipboard. <command> | cb
alias dotaudit='. ~/projects/dotfiles/scripts/dotfiles_audit.sh'  # @doc Audit system for dotfile setup compliance
alias du='du -h | sort -h'  # @doc Disk usage sorted and human-readable
alias pcb='~/projects/dotfiles/scripts/tmux-paste-from-clipboard.sh' # @doc Print clipboard contents
alias shot='screenshot'  # @doc Alias for screenshot
alias vc="grep -v -E '^\s*$|^#' \"\${DOTFILES_DIR}/references/vim-notes.md\" | sort | fzf" # @doc Vim cheatsheet fuzzy finder
unalias vsi 2>/dev/null || true
vsi() { # @doc Fuzzy find files and open in Neovim (git-aware)
    local -a files
    mapfile -t files < <(
        { git ls-files --cached --others --exclude-standard 2>/dev/null || find . -type f; } \
            | fzf -m --info=hidden --preview="batcat --color=always {}" --preview-window='right:60%:wrap'
    )
    [[ ${#files[@]} -gt 0 ]] && nvim "${files[@]}"
}

alias praf='prek run --all-files'

alias lg='lazygit'  # @doc Open lazygit TUI
alias gitdoctor='~/projects/dotfiles/scripts/git_auth_doctor.sh'  # @keep # @doc Diagnose why a GitHub push is refused (HTTPS chain or SSH): gitdoctor [repo-dir]

alias fleet='"${DOTFILES_DIR}/scripts/fleet.sh"'  # @doc Parallel Claude/Copilot agents in worktrees + review radar (bare: dashboard) | fleet new NAME -p "task" [--at 2:22am], fleet new --jira KEY [--autopilot], fleet pr NAME, fleet radar --review, fleet work, fleet cockpit, fleet gc [--yes]
alias screenshot='~/projects/dotfiles/scripts/screenshot.sh'  # @doc Take a Windows screenshot from WSL, or find existing ones: screenshot, screenshot open, screenshot latest, screenshot pick, screenshot move [dest]
mystats() { # @doc Top commands I typed, excluding Claude Code's atuin entries | mystats [count]
    atuin history list --format "{author}\t{command}" \
        | awk -F'\t' -v me="$USER" '$1 == me { split($2, a, " "); print a[1] }' \
        | sort | uniq -c | sort -rn | head -n "${1:-20}"
}
alias song='spotify_copy_playing_link'  # @doc Copy the Spotify link for the currently playing track: song
alias sorn='spotify_now_playing_markdown'  # @doc Copy a "Song On Right Now" markdown blurb for the currently playing Spotify track: sorn

# Cargo package aliases

if [[ -n "${ON_WINDOWS}" ]]; then
    alias ahk='${DOTFILES_DIR}/ahk/ahk.sh' # @doc Start AutoHotkey (ahk/main.ahk); ahk --help for more (Windows only)
    alias beep='powershell.exe -c "[console]::beep(261, 300)"'  # @doc Play a beep sound (Windows only)
    alias komo='just -f "${DOTFILES_DIR}/justfile" _komo' # @doc Reset komorebi window manager (Windows only)
fi

if [[ -f "${HOME}/.local/bin/zoxide" ]]; then
    eval "$(zoxide init bash --cmd cd)" # essentially alias cd=z
fi

if command -v eza &>/dev/null; then
    alias l="eza --ignore-glob=\${LS_IGNORE_GLOBS}"
    alias ll="eza -alh --ignore-glob=\${LS_IGNORE_GLOBS}"
    alias lsa="eza -alh"
    alias ls=ll
    alias tree="eza --tree -la --ignore-glob=\${LS_IGNORE_GLOBS}"  # @doc Show a tree view of files and directories
fi

if command -v batcat &>/dev/null; then
    alias cat="batcat"
    alias bat="batcat"
    alias pcat="batcat -p"
    alias pbat="batcat -p"
fi

# dotfiles
alias idf='sudo apt upgrade && sudo apt install -y curl && curl -s https://raw.githubusercontent.com/dannybrown37/dotfiles/main/bootstrap.sh | bash'  # @keep
alias cdf='code ~/projects/dotfiles'  # @doc Code Dot Files: Open the dotfiles repo in VSCode

# npm
alias ni='npm install'
alias nt='npm test'
alias nr='npm run'
alias nrd='npm run deploy'

# Deno
alias di='deno install'
alias dt='deno run test'
alias dr='deno run'
alias drp='deno run pytest'
alias drpk='deno run pytest -k'

# Bash
alias src='source ~/.bashrc' # @doc Reload bash configuration

# venv
alias pmv='python -m venv .venv && source .venv/bin/activate'
alias vba='source .venv/bin/activate'
alias nukevenv='deactivate ; rm -r .venv && python -m venv .venv && source .venv/bin/activate'
alias newdotenv='echo "source .venv/bin/activate" >> .env && echo "echo \"$(basename $(pwd)) env activated\"" >> .env && source .env'

# Git
alias ga='git add'
alias gaa='git add .'
alias gap='git add -p'
unalias gb 2>/dev/null
function gb { # @doc Fuzzy-find and checkout a git branch; cd into its worktree if checked out elsewhere
    local branch wt
    branch=$(git branch --sort=-committerdate --format='%(refname:short)' | fzf) || return
    wt=$(git for-each-ref --format='%(worktreepath)' "refs/heads/$branch")
    if [[ -n $wt && $wt != "$(git rev-parse --show-toplevel)" ]]; then
        cd "$wt" && echo "cd $wt"
    else
        git checkout "$branch"
    fi
}
alias gc='git commit -m'
alias gca='git commit --amend -m'
alias gcb='git checkout -b'
alias gcd='git checkout develop'
alias gcdf='git clone https://www.github.com/dannybrown37/dotfiles'
alias gcl='git checkout -'
alias gds='git diff --staged'
alias gitwf='refs git-workflow' # @doc Show the git workflow cheat sheet (git start / ship / done)
alias gcm='git checkout main'
alias gco='git checkout'
if declare -F __git_complete >/dev/null; then
    __git_complete gco _git_checkout
    __git_complete gcb _git_checkout
fi
alias gcr='git commit --amend --no-edit'
alias gcuemail='git config --global user.email "dannybrown37@gmail.com"'
alias gcuname='git config --global user.name "Danny Brown"'
alias gl='git log'
alias glog='git log --oneline --graph --decorate --all'  # @doc Graph log of all branches
alias gitlines='git ls-files | xargs wc -l'  # @doc Count lines of code in all files from current branch
alias glo='git log -1 --pretty=%B'  # @doc Show last commit message (Git Log One-Line)
alias gss='git stash'  # @doc Git stash save
alias gsp='git stash pop'  # @doc Git stash pop
alias gsl='git stash list'  # @doc Git stash list
unalias gp 2>/dev/null || true
gp() { # @doc Git push; if remote is ahead, pull --rebase and push again
    local err status
    err=$(mktemp)
    git push "$@" 2>"$err"
    status=$?
    cat "$err" >&2
    # "fetch first" means the remote has commits we lack; plain "non-fast-forward" means we rewrote history, so leave that alone
    if [[ $status -ne 0 ]] && grep -q '(fetch first)' "$err"; then
        echo "gp: remote is ahead, running git pull --rebase" >&2
        git pull --rebase && git push "$@"
        status=$?
    fi
    rm -f "$err"
    return "$status"
}
alias gpf='git push -f'
alias gpo='git push -u origin'
alias gpup='git push -u origin HEAD && git open' # @doc Push new branch and open PR in browser
alias gpr='git pull --rebase'
alias gra='git rebase --abort'
alias grc='git rebase --continue'
alias grd='git rebase develop'
alias gresethard='git reset --hard origin/develop'
alias grh='git rebase -i HEAD~'
alias grm='git rebase main'
alias gs='git status'
# alias gsi='git submodule update --init --recursive'
# alias gsu='git submodule update'

# GitHub CLI
alias ghd='BROWSER="cmd.exe /c start chrome" gh dash'

function ghpr() {  # @doc Push branch and open GitHub PR creation page in browser | ghprc [--draft]
    local branch
    branch=$(git branch --show-current)
    git push
    local draft_param=""
    [[ "${1:-}" == "--draft" ]] && draft_param="?expand=1&draft=1" || draft_param="?expand=1"
    gh pr view --web 2>/dev/null || open_url_in_browser "$(gh repo view --json url -q .url)/compare/${branch}${draft_param}"
}

alias grw='gh run watch'  # @doc Watch CI run for current branch live | grw
alias grl='gh run list --limit 10 --branch "$(git branch --show-current)"'  # @doc List recent CI runs on current branch

# Terraform
# alias tf='terraform'
# alias tfi='terraform init'
# alias tfv='terraform validate'
# alias tff='terraform fmt'
# alias tfp='terraform plan'
# alias tfpro='terraform providers'
# alias tfa='terraform apply'
# alias tfs='terraform show'
# alias tfsj='terraform show -json'
# alias tfo='terraform output'
# alias tfd='terraform destroy'
# alias tfr='terraform refresh'
# alias tfg='terraform graph | dot -Tsvg > graph.svg'
# alias tfav='terraform apply -var'
# alias tfavf='terraform apply -var-file *.tfvars'

# password-store
# alias psgsk='gpg -K'
# alias psgek='gpg --edit-key'
# alias psgpgout='gpg --armor --export > public.gpg && gpg --armor --export-secret-key > private.gpg'
# alias psscpkeys='scp -r username@ip_address:folder_with_keys_in_home_dir output_path'
# alias psi='pass insert'
# alias psgen='pass generate'
# alias pse='pass edit'
# alias psg='pass grep'
# alias pss='pass show'
# alias psc='pass show -c'
# alias psr='pass rm'
# alias psbashsecretsin='pass insert -m bash/secrets < .env'
# alias psahksecretsin='pass insert -m ahk/secrets < .env'
# alias psbashsecretsout='pass bash/secrets >> ~/projects/dotfiles/bash/.secrets'
# alias psahksecretsout='pass ahk/secrets >> ~/projects/dotfiles/ahk/secrets.ahk'

# SSH
# alias sshstart='sudo service ssh start'
# alias sshstop='sudo service ssh stop'
# alias sshstat='sudo service ssh status'
# alias sship='curl ifconfig.me'
# alias sshrestart='sudo service ssh restart'
# alias sshconfig='sudo vi /etc/ssh/sshd_config'
# alias sshenable='sudo systemctl enable ssh'
# alias sshsystemstatus='sudo systemctl status ssh'
# alias sshwslenable='sudo echo "[boot]\nsystemd=true" >> /etc/wsl.conf'

# WSL
alias editwslconf='sudo vi /etc/wsl.conf'

# Tmux
alias tms='tmux new -s Session || tmux attach -t Session' # @doc Start or attach to tmux Session
alias tmd='tmux detach'
alias tml='tmux ls'
alias tmconf='tmux source-file ~/.tmux.conf'  # @doc Reload tmux config

# Mental Models
alias refs='"${DOTFILES_DIR}/scripts/refs.sh"'  # @doc Read references and repo guides in glow (bare: pick one) | refs [links] [media|mental-models]
alias mentalmodels='refs mental-models'  # @doc Read mental models in glow (links: refs links mental-models)
alias media='refs media'  # @doc Read educational media in glow (links: refs links media)
# alias fixhashicorppublickey='wget -O- https://apt.releases.hashicorp.com/gpg | gpg --dearmor | sudo tee /usr/share/keyrings/hashicorp-archive-keyring.gpg'
