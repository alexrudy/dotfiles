
if test -f "$HOME/.cargo/env.fish"
    source "$HOME/.cargo/env.fish"
end

if test -f "/opt/homebrew/bin/brew"
    fish_add_path -p "$(brew --prefix rustup)/bin"
end
