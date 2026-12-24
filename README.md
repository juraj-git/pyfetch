# pyfetch

## About

Pyfetch is a fastfetch-like terminal app written in Python

## Install

```bash
mkdir -p ~/.local/bin
curl -fL 'https://raw.githubusercontent.com/juraj-git/pyfetch/main/pyfetch(4).py' -o ~/.local/bin/pyfetch
chmod +x ~/.local/bin/pyfetch
pyfetch
```
## Config

If you want to customize pyfetch, run ``` pyfetch --gen-config-force ``` . It is JSON with // comments and trailing commas allowed; anything you leave out falls back to the defaults. See config.example.jsonc for every option.

For a custom logo, put ASCII art in a text file and set "logo": { "source": "path/to/logo.txt" }. Inside it, $1..$9 switch to the 1st..9th color from "logo.colors".

Config is read from $XDG_CONFIG_HOME/pyfetch/config.jsonc, to open it type nano (if you use vim, type vim) ~/.config/pyfetch/config.jsonc
