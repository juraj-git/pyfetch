#!/usr/bin/env python3
"""pyfetch - a fast, customizable system information tool written in pure Python.

No third-party dependencies. Works best on Linux, with basic macOS/Windows support.

    pyfetch                      show system info
    pyfetch --gen-config         write a default config to ~/.config/pyfetch/config.jsonc
    pyfetch --logo arch --size small
    pyfetch --no-color
"""

import argparse
import ctypes
import datetime
import glob
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path

__version__ = "1.0.0"

# ──────────────────────────────────────────────────────────────────────────────
# Default configuration (also what --gen-config writes). JSON with comments.
# ──────────────────────────────────────────────────────────────────────────────

DEFAULT_CONFIG = """{
  // pyfetch configuration. // and /* */ comments and trailing commas are allowed.

  "logo": {
    // "auto" (detected from your OS), a built-in name (see `pyfetch --list-logos`),
    // a path to your own text file, or "none" to disable the logo.
    // In custom logo files, $1..$9 switch to the 1st..9th color in "colors".
    "source": "auto",

    // "auto" (small on small terminals), "big" or "small".
    "size": "auto",

    // Optional: override the logo palette, e.g. ["red", "#ffaa00", "bold blue"].
    // Leave empty to use the logo's own colors.
    "colors": [],

    // Spaces around the logo.
    "padding": { "left": 0, "right": 4 }
  },

  "display": {
    // "auto" (on in a terminal unless NO_COLOR is set), true, or false.
    "color": "auto",

    // Printed between a key and its value.
    "separator": ": "
  },

  // Color syntax: names (red, green, ... bright_red ...), "#rrggbb", 0-255,
  // and the styles bold / dim / italic / underline. Combine with spaces,
  // e.g. "bold #ff8800". An empty string means "no color".
  "colors": {
    "title": "bold cyan",
    "key": "bold cyan",
    "separator": "",
    "value": ""
  },

  // Every entry is either a module name or an object with options:
  //   "key"        label shown before the value ("" hides the label)
  //   "format"     template using the module's fields, e.g. "{used} / {total}"
  //   "keyColor" / "valueColor"   per-module color overrides
  // Run `pyfetch --list-modules` to see all modules and their fields.
  "modules": [
    "title",
    "separator",
    "os",
    "host",
    "kernel",
    "uptime",
    "init",
    "packages",
    "shell",
    "theme",
    "de",
    "terminal",
    "cpu",
    "gpu",
    "memory",
    "swap",
    "disk",
    "localip",
    "battery",
    "break",
    "colors"

    // Examples:
    // { "type": "memory", "key": "RAM", "format": "{used} of {total} {bar}" },
    // { "type": "disk", "key": "Home", "path": "/home" },
    // { "type": "theme", "key": "Theme", "format": "{gtk} / {icons}" },
    // { "type": "datetime", "key": "Date", "format": "%A, %d %B %Y" },
    // { "type": "custom", "key": "Motto", "format": "keep it simple" },
    // { "type": "command", "key": "Fortune", "command": "fortune -s" },
    // { "type": "separator", "char": "=" },
    // { "type": "colors", "symbol": "circle" },
  ]
}
"""

# ──────────────────────────────────────────────────────────────────────────────
# Colors
# ──────────────────────────────────────────────────────────────────────────────

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
COLOR_NAMES = {"black": 0, "red": 1, "green": 2, "yellow": 3,
               "blue": 4, "magenta": 5, "cyan": 6, "white": 7}
RESET = "\x1b[0m"


def sgr(spec):
    """Turn a color spec like 'bold #ff8800' into an ANSI escape sequence."""
    if not spec:
        return ""
    codes = []
    for tok in str(spec).replace(",", " ").split():
        t = tok.lower()
        if t == "bold":
            codes.append("1")
        elif t == "dim":
            codes.append("2")
        elif t == "italic":
            codes.append("3")
        elif t == "underline":
            codes.append("4")
        elif t in COLOR_NAMES:
            codes.append(str(30 + COLOR_NAMES[t]))
        elif t.startswith("bright_") and t[7:] in COLOR_NAMES:
            codes.append(str(90 + COLOR_NAMES[t[7:]]))
        elif t.startswith("#") and re.fullmatch(r"#[0-9a-f]{6}", t):
            codes.append("38;2;%d;%d;%d" % (int(t[1:3], 16), int(t[3:5], 16), int(t[5:7], 16)))
        elif t.isdigit() and int(t) <= 255:
            codes.append("38;5;" + t)
    return "\x1b[" + ";".join(codes) + "m" if codes else ""


class Painter:
    def __init__(self, enabled):
        self.enabled = enabled

    def paint(self, text, spec):
        if not self.enabled or not text:
            return text
        code = sgr(spec)
        return f"{code}{text}{RESET}" if code else text


# ──────────────────────────────────────────────────────────────────────────────
# Logos. $1..$9 switch to the n-th palette color; lines without a marker use $1.
# ──────────────────────────────────────────────────────────────────────────────

def _lines(block):
    return block.strip("\n").split("\n")


def _stripes(lines, idx):
    """Prefix each line with a color marker (used for rainbow-style logos)."""
    return [f"${idx[min(i, len(idx) - 1)]}{ln}" for i, ln in enumerate(lines)]


def _windows(w, h):
    top = [f"$1{'#' * w}  $2{'#' * w}"] * h
    bot = [f"$3{'#' * w}  $4{'#' * w}"] * h
    return top + [""] + bot


_LINUX_BIG = _lines(r"""
        #####
       #######
       ##O#O##
       #######
     ###########
    #############
   ###############
   ################
  #################
#####################
#####################
  #################
""")

_LINUX_SMALL = _lines(r"""
    .--.
   |o_o |
   |:_/ |
  //   \ \
 (|     | )
/'\_   _/`\
\___)=(___/
""")

_ARCH_BIG = _lines(r"""
                  -`
                 .o+`
                `ooo/
               `+oooo:
              `+oooooo:
              -+oooooo+:
            `/:-:++oooo+:
           `/++++/+++++++:
          `/++++++++++++++:
         `/+++ooooooooooooo/`
        ./ooosssso++osssssso+`
       .oossssso-````/ossssss+`
      -osssssso.      :ssssssso.
     :osssssss/        osssso+++.
    /ossssssss/        +ssssooo/-
  `/ossssso+/:-        -:/+osssso+-
 `+sso+:-`                 `.-/+oso:
`++:.                           `-/+/
.`                                 `/
""")

_ARCH_SMALL = _lines(r"""
      /\
     /  \
    /\   \
   /      \
  /   ,,   \
 /   |  |  -\
/_-''    ''-_\
""")

_APPLE_BIG = _lines(r"""
                    'c.
                 ,xNMM.
               .OMMMMo
               OMMM0,
     .;loddo:' loolloddol;.
   cKMMMMMMMMMMNWMMMMMMMMMM0:
 .KMMMMMMMMMMMMMMMMMMMMMMMWd.
 XMMMMMMMMMMMMMMMMMMMMMMMX.
;MMMMMMMMMMMMMMMMMMMMMMMM:
:MMMMMMMMMMMMMMMMMMMMMMMM:
.MMMMMMMMMMMMMMMMMMMMMMMMX.
 kMMMMMMMMMMMMMMMMMMMMMMMMWd.
 'XMMMMMMMMMMMMMMMMMMMMMMMMMMk
  'XMMMMMMMMMMMMMMMMMMMMMMMMK.
    kMMMMMMMMMMMMMMMMMMMMMMd
     ;KMMMMMMMWXXWMMMMMMMk.
       .cooc,.    .,coo:.
""")

_APPLE_SMALL = _lines(r"""
       .:'
    _ :'_
 .'`_`-'_``.
:________.-'
:_______:
 :_______`-;
  `._.-._.'
""")

def _ring(r, thick=1, ch="#"):
    """Generate a filled-ring ASCII circle (terminal cells are ~2x taller than wide)."""
    ry, rx = r, 2 * r + 1
    ye = r + 0.5  # slightly taller radius avoids single-cell spikes at the poles
    inner = ((ye - thick) / ye) ** 2
    rows = []
    for y in range(-ry, ry + 1):
        row = ""
        for x in range(-rx, rx + 1):
            d = (x / rx) ** 2 + (y / ye) ** 2
            row += ch if inner <= d <= 1.0 else " "
        rows.append(row)
    return rows


def _overlay(rows, block, top):
    """Center `block` horizontally on `rows`, starting at row `top`."""
    rows = list(rows)
    for i, text in enumerate(block):
        n = len(rows[top + i])
        start = (n - len(text)) // 2
        rows[top + i] = rows[top + i][:start] + text + rows[top + i][start + len(text):]
    return rows


def _thirds(lines):
    """Color a logo in three horizontal bands ($1, $2, $3)."""
    n = len(lines)
    return _stripes(lines, [1 + (3 * i) // n for i in range(n)])


def _hilite(lines, spans):
    """Wrap the given substrings of chosen rows in $2 ... $1 (second palette color)."""
    lines = list(lines)
    for row, subs in spans.items():
        line, pos = lines[row], 0
        for sub in subs:
            i = line.index(sub, pos)
            line = line[:i] + "$2" + sub + "$1" + line[i + len(sub):]
            pos = i + len(sub) + 4
        lines[row] = line
    return lines


# ── Ubuntu ───────────────────────────────────────────────────────────────────
_UBUNTU_BIG = _lines(r"""
                             ....
              ..,:clooo:  .:looooo:.
           .;looooooooc  .oooooooooo'
        .;looooool:,''.  :ooooooooooc
       ;looool;.         'oooooooooo,
      ;clool'             .cooooooc.  ,,
         ...                ......  .:oo,
  .;clol:,.                        .loooo'
 :ooooooooo,                        'ooool
'ooooooooooo.                        loooo.
'ooooooooool                         coooo.
 ,loooooooc.                        .loooo.
   .,;;;'.                          .ooooc
       ...                         ,ooool.
    .cooooc.              ..',,'.  .cooo.
      ;ooooo:.           ;oooooooc.  :l.
       .coooooc,..      coooooooooo.
         .:ooooooolc:. .ooooooooooo'
           .':loooooo;  ,oooooooooc
               ..';::cc' .;loooo:'
""")

_UBUNTU_SMALL = _lines(r"""
         _
     ---(_)
 _/  ---  \
(_) |   |
  \  --- _/
     ---(_)
""")

# ── Debian ───────────────────────────────────────────────────────────────────
_DEBIAN_BIG = _lines(r'''
       _,met$$$$$gg.
    ,g$$$$$$$$$$$$$$$P.
  ,g$$P"     """Y$$.".
 ,$$P'              `$$$.
',$$P       ,ggs.     `$$b:
`d$$'     ,$P"'   .    $$$
 $$P      d$'     ,    $$P
 $$:      $$.   -    ,d$$'
 $$;      Y$b._   _,d$P'
 Y$$.    `.`"Y$$$$P"'
 `$$b      "-.__
  `Y$$
   `Y$$.
     `$$b.
       `Y$$b.
          `"Y$b._
              `"""
''')

_DEBIAN_SMALL = _lines(r"""
  _____
 /  __ \
|  /    |
|  \___-
\
 \ 
   \.
""")

# ── Fedora ───────────────────────────────────────────────────────────────────
_FEDORA_BIG = _hilite(_lines(r"""
             .',;::::;,'.
         .';:cccccccccccc:;,.
      .;cccccccccccccccccccccc;.
    .:cccccccccccccccccccccccccc:.
  .;ccccccccccccc;.:dddl:.;ccccccc;.
 .:ccccccccccccc;OWMKOOXMWd;ccccccc:.
.:ccccccccccccc;KMMc;cc;xMMc;ccccccc:.
,cccccccccccccc;MMM.;cc;;WW:;cccccccc,
:cccccccccccccc;MMM.;cccccccccccccccc:
:ccccccc;oxOOOo;MMM000k.;cccccccccccc:
cccccc;0MMKxdd:;MMMkddc.;cccccccccccc;
ccccc;XMO';cccc;MMM.;cccccccccccccccc'
ccccc;MMo;ccccc;MMW.;ccccccccccccccc;
ccccc;0MNc.ccc.xMMd;ccccccccccccccc;
cccccc;dNMWXXXWM0:;cccccccccccccc:,
cccccccc;.:odl:.;ccccccccccccc:;,.
ccccccccccccccccccccccccccccc:'.
:ccccccccccccccccccccccc:;,..
 ':cccccccccccccccc::;,."""), {
    # the "f" is drawn in white ($2) on the blue ($1) disc
    4: [".:dddl:."], 5: ["OWMKOOXMWd"], 6: ["KMMc", "xMMc"], 7: ["MMM.", "WW:"],
    8: ["MMM."], 9: ["oxOOOo", "MMM000k."], 10: ["0MMKxdd:", "MMMkddc."],
    11: ["XMO'", "MMM."], 12: ["MMo", "MMW."], 13: ["0MNc.", ".xMMd"],
    14: ["dNMWXXXWM0:"], 15: [".:odl:."],
})

_FEDORA_SMALL = _lines(r"""
        ,'''''.
       |   ,.  |
       |  |  '_'
  ,....|  |..
.'  ,_;|   ..'
|  |   |  |
|  ',_,'  |
 '.     ,'
   '''''
""")

# ── Linux Mint ───────────────────────────────────────────────────────────────
_MINT_BIG = _lines(r"""
             ...-:::::-...
          .-MMMMMMMMMMMMMMM-.
      .-MMMM`..-:::::::-..`MMMM-.
    .:MMMM.:MMMMMMMMMMMMMMM-.MMMM:.
   -MMM-M---MMMMMMMMMMMMMMMMMMM.MMM-
 `:MMM:MM`  :MMMM:....::-...-MMMM:MMM:`
 :MMM:MMM`  :MM:`  ``    ``  `:MMM:MMM:
.MMM.MMMM`  :MM.  -MM.  .MM-  `MMMM.MMM.
:MMM:MMMM`  :MM.  -MM-  .MM:  `MMMM-MMM:
:MMM:MMMM`  :MM.  -MM-  .MM:  `MMMM:MMM:
:MMM:MMMM`  :MM.  -MM-  .MM:  `MMMM-MMM:
.MMM.MMMM`  :MM:--:MM:--:MM:  `MMMM.MMM.
 :MMM:MMM-  `-MMMMMMMMMMMM-`  -MMM-MMM:
  :MMM:MMM:`                `:MMM:MMM:
   .MMM.MMMM:--------------:MMMM.MMM.
     '-MMMM.-MMMMMMMMMMMMMMM-.MMMM-'
       '.-MMMM``--:::::--``MMMM-.'
            '-MMMMMMMMMMMMM-'
               ``-:::::-``
""")

_MINT_SMALL = _lines(r"""
 ___________
|_          \
  | | _____ |
  | | | | | |
  | | | | | |
  | \_____/ |
  \_________/
""")

# ── Gentoo ───────────────────────────────────────────────────────────────────
_GENTOO_BIG = _lines(r"""
         -/oyddmdhs+:.
     -odNMMMMMMMMNNmhy+-`
   -yNMMMMMMMMMMMNNNmmdhy+-
 `omMMMMMMMMMMMMNmdmmmmddhhy/`
 omMMMMMMMMMMMNhhyyyohmdddhhhdo`
.ydMMMMMMMMMMdhs++so/smdddhhhhdm+`
 oyhdmNMMMMMMMNdyooydmddddhhhhyhNd.
  :oyhhdNNMMMMMMMNNNmmdddhhhhhyymMh
    .:+sydNMMMMMNNNmmmdddhhhhhhmMmy
       /mMMMMMMNNNmmmdddhhhhhmMNhs:
    `oNMMMMMMMNNNmmmddddhhdmMNhs+`
  `sNMMMMMMMMNNNmmmdddddmNMmhs/.
 /NMMMMMMMMNNNNmmmdddmNMNdso:`
+MMMMMMMNNNNNmmmmdmNMNdso/-
yMMNNNNNNNmmmmmNNMmhs+/-`
/hMMNNNNNNNNMNdhs++/-`
`/ohdmmddhys+++/:.`
  `-//////:--.
""")

_GENTOO_SMALL = _lines(r"""
 _-----_
(       \
\    0   \
 \        )
 /      _/
(     _-
\____-
""")

# ── Void ─────────────────────────────────────────────────────────────────────
# $1 = green, $2 = gray (the dim letters in the middle of the big logo)
_VOID_BIG = _lines(r"""
                __.;=====;.__
            _.=+==++=++=+=+===;.
             -=+++=+===+=+=+++++=_
        .     -=:``     `--==+=++==.
       _vi,    `            --+=++++:
      .uvnvi.       _._       -==+==+.
     .vvnvnI`    .;==|==;.     :|=||=|.
$2+QmQQm$1pvvnv;$2 _yYsyQQWUUQQQm #QmQ#$1:$2QQQWUV$QQm.
 $2-QQWQW$1pvvo$2wZ?.wQQQE$1==<$2QWWQ/QWQW.QQWW$1(: $2jQWQE
  $2-$QQQQmmU'  jQQQ$1@+=<$2QWQQ)mQQQ.mQQQ$1C+;$2jWQQ@'
   $2-$WQ8Y$1nI:$2   QWQQwgQQWV`mWQQ.jQWQQgyyWW@!
     -1vvnvv.     `~+++`        ++|+++
      +vnvnnv,                 `-|===
       +vnvnvns.           .      :=-
        -Invnvvnsi..___..=sv=.     `
          +Invnvnvnnnnnnnnvvnn;.
            ~|Invnvnvvnvvvnnv}+`
               -~|{*l}*|~
""")

# two half-rings around a circle: the Void logo without the letters
_VOID_SMALL = _lines(r"""
    _______
 _ \______ -
| \  ___  \ |
| | /   \ | |
| | \___/ | |
| \______ \_|
 -_______\
""")

# ── Slackware ──────────────────────────────────────────────────────────────────
_SLACK_BIG = _lines(r"""
                  :::::::::
            :::::::::::::::::::
         :::::::::::::::::::::::::
       ::::::::cllcccccllllllll::::::
    :::::::::lc               dc:::::::
   ::::::::cl   clllccllll    oc:::::::::
  :::::::::o   lc::::::::co   oc::::::::::
 ::::::::::o    cccclc:::::clcc::::::::::::
 :::::::::::lc        cclccclc:::::::::::::
::::::::::::::lcclcc          lc::::::::::::
::::::::::cclcc:::::lccclc     oc:::::::::::
::::::::::o    l::::::::::l    lc:::::::::::
 :::::cll:o     clcllcccll     o:::::::::::
 :::::occ:o                  clc:::::::::::
  ::::ocl:ccslclccclclccclclc:::::::::::::
   :::oclcccccccccccccllllllllllllll:::::
    ::lcc1lcccccccccccccccccccccccco::::
      ::::::::::::::::::::::::::::::::
        ::::::::::::::::::::::::::::
           ::::::::::::::::::::::
                ::::::::::::
""")

_SLACK_SMALL = _lines(r"""
   ________
  /  ______|
  | |______
  \______  \
   ______| |
| |________/
|____________
""")
def _colorize_slack(lines, blue="\033[94m", reset="\033[0m"):
    return [
        "".join(f"{blue}{ch}" if ch != " " else ch for ch in line) + reset
        for line in lines
]

SLACK_BIG_COLORED = _colorize_slack(_SLACK_BIG)

# ── CachyOS ──────────────────────────────────────────────────────────────────
_CACHY_BIG = _lines(r"""
                p8888888888888888888888888888888P
              _p8888888888888888888888888888888P
             _88888888888888888888888888888888"         p88p
            _88888888888888888888888888888888"         '888P
           )88888888888888888888888888888888"            ''
          q88888888888888888888888888888888'
         p8888888888888888888888888888888P
       .p88888888888888P
      _888888888888888P                          _p888q_
     _888888888888888P                          q8888888,
    _888888888888888"                           d8888888"
   q888888888888888"                             "8888P"
  q888888888888888'
  '888888888888888_                                          __q__
    888888888888888p                                       q8888888q
     Y88888888888888p                                     q888888888p
      "88888888888888q,                                   d8888888888
       "88888888888888q,                                  '888888888"
        "888888888888888,                                   "Y888P"
         '88888888888888888888888888888888888888888888888'
          '88888888888888888888888888888888888888888888P'
            O88888888888888888888888888888888888888888P
             )888888888888888888888888888888888888888P
              "8888888888888888888888888888888888888"
               "88888888888888888888888888888888888"
                "888888888888888888888888888888888"
""")

_CACHY_SMALL = _lines(r"""
       .8888888888888888.
      o8888888888888888.   .88
     o8888888888888888.     ..
   .o8888888ooooooooo
  .88888888.            o888.
 .88888888.             o888.
 88888888.                    ...
  o8888888.                  o8888.
   o8888888o                 88888o
    o8888888ooooooooooooooooo .oo.
     o888888888888888888888o.
      .8888888888888888888o
       .88888888888888888o
""")

# ── Obarun ─────────────────────────────────────────────────────────────────────
_OBARUN_BIG = _lines(r"""
                 ,;::::;
             ;cooolc;,
          ,coool;
        ,loool,
       loooo;
     :ooool
    cooooc            ,:ccc;
   looooc           :oooooool
  cooooo          ;oooooooooo,
 :ooooo;         :ooooooooooo
 oooooo          oooooooooooc
:oooooo         :ooooooooool
loooooo         ;oooooooool
looooooc        .coooooooc
cooooooo:           ,;co;
,ooooooool;       ,:loc
 cooooooooooooloooooc
  ;ooooooooooooool;
    ;looooooolc;
""")

_OBARUN_SMALL = _lines(r"""
        JMMMMM    
      NMMMM         
     MMMM           
   YMMM             
  TMMM         YMM  
 VMMML       MMMMMM 
 MMMM       MMMMMMMM
NMMMM      MMMMMMMMG
YMMMM      MMMMMMMM 
XMMMML      MMMMMM  
 MMMMMM        RM   
 YMMMMMMMRPYMMMM    
   MMMMMMMMMMM      
     MMMMML  
""")     

# ── ZorinOS ─────────────────────────────────────────────────────────────────────
_ZORIN_BIG = _lines(r"""
                                                     
                        .+++++++++++++++++++..                       
                       .+++++++++++++++++++++.                       
                      .+++++++++++++++++++++++.                      
                                                                    
                  ...................        .....                  
                  .+++++++++++++++++.       .++++.   
                 .+++++++++++++++.       ..++++++++.                 
                .+++++++++++++.        .++++++++++++.              
                .+++++++++++        ..++++++++++++++.                
                  .+++++++.       ..++++++++++++++++.    
                  .+++..        ++++++++++++++++++.                  
                                                                     
                                                                     
                      .+++++++++++++++++++++++.                      
                       .+++++++++++++++++++++.                       
                        .+++++++++++++++++++.                        
""")

_ZORIN_SMALL = _lines(r"""
            +++++++++ .          
          .+++++++++++.          
       
        +++++++    =++.        
       .++++++.   .++++++.       
       . ++.   .++++++++         
           
           .+++++++++++.          
            +++++++++   
""")

# ── Artix ────────────────────────────────────────────────────────────────────
_ARTIX_BIG = _lines(r"""
                   '
                  'o'
                 'ooo'
                'ooxoo'
               'ooxxxoo'
              'oookkxxoo'
             'oiioxkkxxoo'
            ':;:iiiioxxxoo'
               `'.;::ioxxoo'
          '-.      `':;jiooo'
         'oooio-..     `'i:io'
        'ooooxxxxoio:,.   `'-;'
       'ooooxxxxxkkxoooIi:-.  `'
      'ooooxxxxxkkkkxoiiiiiji'
     'ooooxxxxxkxxoiiii:'`     .i'
    'ooooxxxxxoi:::'`       .;ioxo'
   'ooooxooi::'`         .:iiixkxxo'
  'ooooi:'`                `'';ioxxo'
 'i:'`                          '':io'
'`                                   `'
""")

_ARTIX_SMALL = _lines(r"""
      /\
     /  \
    /`'.,\
   /     ',
  /      ,`\
 /   ,.'`.  \
/.,'`     `'.\
""")

# ── FreeBSD ──────────────────────────────────────────────────────────────────
_FREEBSD_BIG = _lines(r"""
```                        `
  ` `.....---.......--.```   -/
  +o   .--`         /y:`      +.
   yo`:.            :o      `+-
    y/               -/`   -o/
   .-                  ::/sy+:.
   /                     `--  /
  `:                          :`
  `:                          :`
   /                          /
   .-                        -.
    --                      -.
     `:`                  `:`
       .--             `--.
          .---.....----.
""")

_FREEBSD_SMALL = _lines(r"""
/\,-'''''-,/\
\_)       (_/
|           |
|           |
 ;         ;
  '-_____-'
""")

# ── NixOS ────────────────────────────────────────────────────────────────────
_NIXOS_BIG = _lines(r"""
          ::::.    ':::::     ::::'
          ':::::    ':::::.  ::::'
            :::::     '::::.:::::
      .......:::::..... ::::::::
     ::::::::::::::::::. ::::::    ::::.
    ::::::::::::::::::::: :::::.  .::::'
           .....           ::::' :::::'
          :::::            '::' :::::'
 ........:::::               ' :::::::::::.
:::::::::::::                 :::::::::::::
 ::::::::::: ..              :::::
     .::::: .:::            :::::
    .:::::  :::::          '''''    .....
    :::::   ':::::.  ......:::::::::::::'
     :::     ::::::. ':::::::::::::::::'
            .:::::::: '::::::::::
           .::::''::::.     '::::.
          .::::'   ::::.     '::::.
         .::::      ::::      '::::.
""")

_NIXOS_SMALL = _lines(r"""
  \\  \\ //
 ==\\__\\/ //
   //   \\//
==//     //==
 //\\___//
// /\\  \\==
  // \\  \\
""")

# ── openSUSE ─────────────────────────────────────────────────────────────────
_SUSE_BIG = _lines(r"""
                                           
                 ================                 
             =======:        .=======             
           =====                  =====           
         ====                        ====         
       ====   -===:.                   ====       
      ======: -===========-             :===      
     ===========================.         ===     
    ======================:    :===       .===    
    ====================. .====: .==.      ===    
   ===================== ===.  -= :==       ===   
   ====================: ======== .===      ===   
   ==============-======  ======  ====.     ===   
   ===============  -====:      .======     ===   
   ================     =============.      ===   
    ===================      .--..   .=    ===    
    ========================:. .:=====    .===    
     ===============================.     ===     
      =========================-.       :===      
       ====                            ====       
         ====                        ====         
           =====                  =====           
             =======:        .=======             
                 ================ 
""")

_SUSE_SMALL = _lines(r"""
  _______
__|   __ \
     / .\ \
     \__/ |
   _______|
   \_______
__________/
""")

# ── Hyperbola ───────────────────────────────────────────────────────────────────
_HYPERBOLA_BIG = _lines(r"""
                                              ,     
                           -:               .--      
                           --             ----       
                          :---         -----         
                          .----------------          
                           --------------            
                            ----------.              
                               :--.                  
                          -----                      
                      ------------                   
                   ----------------                  
                 -------------------                 
               ---------------------                 
             ---------:        -----.                
            ------.              ----                
          -----                   ---                
        :---                       --                
       --                          --                
     .:  
""")

_HYPERBOLA_SMALL = _lines(r"""    
                      .  
             -      -:   
             -------     
              ---        
          ------         
        ---------        
      ---      --        
    --          -        
  -                      
""")

# ── Elementary ─────────────────────────────────────────────────────────────────
_ELEMENTARY_BIG = _lines(r"""
                   -%%%%%%%%%%%%%%%%%%-                   
               .%%%%#                #%%%%.               
             %%%%          =#%#-         %%%%             
           %%%        -%%%+    :%%%%        %%%           
         %%%        %%%           .%%-        %%%         
       .%%.       %%%               %%=        .%%.       
      #%%       #%%.                 %%          %%*      
     *%%       %%%                   %%           %%*     
    .%%       %%%                    %%            %%.    
    %%       %%%:                   :%%             %%    
   =%%       %%%                    %%             :%%-   
   %%.      %%%.                   %%.            :%%%%   
   %%       %%%                   %%             #%% %%   
   %%       %%%                 %%%             %%%  %%   
   %%       %%%               =%%             .%%+   %%   
   %%.       %%%            -%%=             %%%    .%%   
   -%%       %%%.         %%%-             %%%=     %%-   
    %%        %%%+     #%%%              %%%%       %%    
    .%%        %%%%.%%%%=             *%%%#        %%.    
     *%%      .%%%%%%%             %%%%%.         %%*     
      #%%%%%%%%%%. %%%%%%%%%%%%%%%%%%.           %%*      
       .%%%*           #%%%%%%%%+              .%%.       
         %%%                                  %%%         
           %%%                              %%%           
             %%%%                        %%%%             
               .%%%%#                #%%%%.               
                   -%%%%%%%%%%%%%%%%%%-  
""")

_ELEMENTARY_SMALL = _lines(r"""
          % % % % % % % % %          
        %%                 %%        
      %%     %%%%%%%%%      %%      
    %%     %%         %%     %%    
   %%    %%           %      %%   
  #%    %%           -%       %#  
  %    %%            %        %%  
  %    %%           %        % %  
  %    %%         %%       #%  %  
  %     %       %%        %%   %  
  #%    *%*  %%:       .%%    %#  
   %%   :%%%%       *%%#     %%   
    %%%%     %%%%%%%        %%    
      %%                  %%      
        %%              %%        
           %%%%%%%%%%%%       
 """)
 
# ── Manjaro ──────────────────────────────────────────────────────────────────
_MANJARO_BIG = _lines(r"""
mmmmmmmmmmmmmmmmmm  mmmmmmmm
mmmmmmmmmmmmmmmmmm  mmmmmmmm
mmmmmmmmmmmmmmmmmm  mmmmmmmm
mmmmmmmmmmmmmmmmmm  mmmmmmmm
mmmmmmmm            mmmmmmmm
mmmmmmmm  mmmmmmmm  mmmmmmmm
mmmmmmmm  mmmmmmmm  mmmmmmmm
mmmmmmmm  mmmmmmmm  mmmmmmmm
mmmmmmmm  mmmmmmmm  mmmmmmmm
mmmmmmmm  mmmmmmmm  mmmmmmmm
mmmmmmmm  mmmmmmmm  mmmmmmmm
mmmmmmmm  mmmmmmmm  mmmmmmmm
mmmmmmmm  mmmmmmmm  mmmmmmmm
mmmmmmmm  mmmmmmmm  mmmmmmmm
""")

_MANJARO_SMALL = _lines(r"""
||||||||| ||||
||||||||| ||||
||||      ||||
|||| |||| ||||
|||| |||| ||||
|||| |||| ||||
""")

# ── EndeavourOS ──────────────────────────────────────────────────────────────
_ENDEAVOUR_BIG = _lines(r"""
                     ./o.
                   ./sssso-
                 `:osssssss+-
               `:+sssssssssso/.
             `-/ossssssssssssso/.
           `-/+sssssssssssssssso+:`
         `-:/+sssssssssssssssssso+/.
       `.://osssssssssssssssssssso++-
      .://+ssssssssssssssssssssssso++:
    .:///ossssssssssssssssssssssssso++:
  `:////ssssssssssssssssssssssssssso+++.
`-////+ssssssssssssssssssssssssssso++++-
 `..-+oosssssssssssssssssssssssso++++++/`
   ./++++++++++++++++++++++++++++++/:.
  `:::::::::::::::::::::::::------``
""")

_ENDEAVOUR_SMALL = _lines(r"""
          /o.
        /sssso-
      /ossssssso:
    /ssssssssssso+
  /ssssssssssssssss+
-:/+sssssssssssssso+/-
 `-:/++oooooooo+/:-`
""")

# ── Garuda ──────────────────────────────────────────────────────────────
_GARUDA_BIG = _lines(r"""
                                                          
                               ==++++============---=                 
                            =====+++++++++=============               
                          =======++++++++++++*==========              
                        =========+++++++++*****++++++===-=            
                     ==========+++++++++@@@@@***++++++++++==          
                   -===========++++++++++++ @@@@#*++++++++====--      
                   ==++++++++++++**********#..@@@@@+++++++=======     
                =====++++++++++++++++++****+++++++++++++++=%======    
             ========++++++++++++++++++*****+++++++++++++==========-  
          ============++++++++++++++++++++++++++++++++++===========-- 
       -- ============++++++++++++++++++++++++++++++============++++=-
         ========++++++++++++=++--==========+++            +++++++=== 
       ===========+++++++===+==+-========+==+++                  ==== 
      ============++++=========+-=========+==++                  ==== 
    ==============-============+==========++=++                  ==   
   ============--==============++=======++=++=++                      
 -- -======---===--============++========++++=++                      
   --===----==----=============++========+++++=+                      
  --  ----==------=============++=======++++++++                      
     --==--------==============++=======++++++++                      
    -== --------===-======-====++======+++++++++                      
   =     -------==-======--====++======++++++++                       
         ------==-=======--====++====+=+++++++                        
          ----=---======---====++====+=++++++                         
           ------======----====+++===+++++++                          
           --   =======----====+++===+++++++                          
                    == ----====+++===++++                             
                             ===++===+++             
""")

_GARUDA_SMALL = _lines(r"""
                         
            =+++======      
         ====+++#**+++=     
        +++++****.@@@++===  
     ====+++++++**+++++==== 
   ====+++++======+    +++==
  =====+====+=====+       = 
--==--=-====+===++=         
  -=---=====+==++++         
 =  --====-=+==++++         
    ---==--=====++          
        = -==+=+            
""")                        

# ── Alpine ───────────────────────────────────────────────────────────────────
_ALPINE_BIG = _lines(r"""
       .hddddddddddddddddddddddh.
      :dddddddddddddddddddddddddd:
     /dddddddddddddddddddddddddddd/
    +dddddddddddddddddddddddddddddd+
  `sdddddddddddddddddddddddddddddddds`
 `ydddddddddddd++hdddddddddddddddddddy`
.hddddddddddd+`  `+ddddh:-sdddddddddddh.
hdddddddddd+`      `+y:    .sddddddddddh
ddddddddh+`   `//`   `.`     -sddddddddd
ddddddh+`   `/hddh/`   `:s-    -sddddddd
ddddh+`   `/+/dddddh/`   `+s-    -sddddd
ddd+`   `/o` :dddddddh/`   `oy-    .yddd
hdddyo+ohddyosdddddddddho+oydddy++ohdddh
.hddddddddddddddddddddddddddddddddddddh.
 `yddddddddddddddddddddddddddddddddddy`
  `sdddddddddddddddddddddddddddddddds`
    +dddddddddddddddddddddddddddddd+
     /dddddddddddddddddddddddddddd/
      :dddddddddddddddddddddddddd:
       .hddddddddddddddddddddddh.
""")

_ALPINE_SMALL = _lines(r"""
   /\ /\
  /  V  \
 / /\ /\ \
/ /  V  \ \
""")

# ── Red Hat / RHEL family ────────────────────────────────────────────────────
_RHEL_BIG = _lines(r"""
           .MMM..:MMMMMMM
          MMMMMMMMMMMMMMMMMMM
          MMMMMMMMMMMMMMMMMMMM.
         MMMMMMMMMMMMMMMMMMMMMM
        ,MMMMMMMMMMMMMMMMMMMMMM:
        MMMMMMMMMMMMMMMMMMMMMMMM
  .MMMM'  MMMMMMMMMMMMMMMMMMMMMM
 MMMMMM    `MMMMMMMMMMMMMMMMMMMM.
MMMMMMMM      MMMMMMMMMMMMMMMMMM .
MMMMMMMMM.       `MMMMMMMMMMMMM' MM.
MMMMMMMMMMM.                     MMMM
`MMMMMMMMMMMMM.                 ,MMMMM.
 `MMMMMMMMMMMMMMMMM.          ,MMMMMMMM.
    MMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMM
      MMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMM:
         MMMMMMMMMMMMMMMMMMMMMMMMMMMMMM
            `MMMMMMMMMMMMMMMMMMMMMM'
                 `MMMMMMMMMMMMMM'
""")

_RHEL_SMALL = _lines(r"""
    .M.:MMM
   MMMMMMMMMM.
  ,MMMMMMMMMMM
.MM   MMMMMMMMMM
MMMMM.     `MMMM
`MMMMMMM.     ,MM
  `MMMMMMMMMMMM'
""")

# ── Guix ─────────────────────────────────────────────────────────────────────
_GUIX_BIG = _lines(r"""
 ..                             `.
 `--..```..`           `..```..--`
   .-:///-:::.       `-:::///:-.
      ````.:::`     `:::.````
           -//:`    -::-
            ://:   -::-
            `///- .:::`
             -+++-:::.
              :+/:::-
              `-....`
""")

_GUIX_SMALL = _lines(r"""
|.__          __.|
|__ \        / __|
   \ \      / /
    \ \    / /
     \ \  / /
      \ \/ /
       \__/
""")

# ── OpenBSD ──────────────────────────────────────────────────────────────────
_OPENBSD_BIG = _lines(r"""
                           √                                 
                            +        ++                                 
                     +      ++       + +        +++                     
                     + +    + +++++  ++++++++  + ++                     
                     +  + ++ ≈  +            ++  +                      
                      ++++   +               +  ++                      
                     ++                          +++                    
               +++ ++        ++                     +                   
                + ++  +++     + ++        ++       + ++                 
                 +   + +  ++   +         +  ++    +    +                
                 +     +    +  +       +     +   ++++++                
       + ++     +        ++             +  + +    +   +++               
        + ++   +                         +   +     +++  +               
        +   ++ +       +                     ++  BBB     +              
         +     +    ++                          +   B    +              
         +     +  ++++++       ++    +          +  BB    +              
         +     +             +                 + BBB     +               
          +     +           +  ++            ++         ++÷             
          ∞     +           +++                        +    +           
           ×  +  +                       +             +     ++         
           + ++   + +                 +   ×       ×  ++        ×        
           ++      ++  ∞+               + +     +  ++  ++++++  +        
          +       +∞ +++   ×              ++     +×++         +-        
                 ≠+ ++ ++  +   +     +    +     ++ + +                  
                 ++∞      ++  +   +  + +   × ++      -                  
                           + +++++++ ++++++ +                           
                           ++       +-      ++                          
""")

_OPENBSD_SMALL = _lines(r"""
      _____
    \-     -/
 \_/         \
 |        O O |
 |_  <   )  3 )
 / \         /
    /-_____-\
""")

# ── NetBSD  ─────────────────────────────────────────
_NETBSD_BIG = _lines(r"""
\\`-____________,------____
 \\                _,---`  `-_
  \\              (  ,-----`
   \\              `.__,------`-_
    \\                    __,----`
     \\-_____________,---`
      \\
       \\
        \\
         \\
          \\
           \\
""")

_NETBSD_SMALL = _lines(r"""
\\`-______,----__
 \\        __,---`_
  \\       `.____
   \\-______,----`-
    \\
     \\
      \\
""")

# ── Parabola ──────────────────────────────────────────────────────────────────
_PARABOLA_BIG = _lines(r"""
                               `.-.    
                   `.`  `:++.   `-+o+.
             `` `:+/. `:+/.   `-+oooo+
        ``-::-.:+/. `:+/.   `-+oooooo+
    `.-:///-  ..`   .-.   `-+oooooooo-
 `..-..`                 `+ooooooooo:
``                        :oooooooo/
                          `ooooooo:
                          `oooooo:
                          -oooo+.
                          +ooo/`
                         -ooo-
                        `+o/.
                        /+-
                       //`
                      -.
""")

_PARABOLA_SMALL = _lines(r"""
  __ __ __  _
.`_//_//_/ / `.
          /  .`
         / .`
        /.`
       /`
""")

# ── Trisquel ──────────────────────────────────────────────────────────────────
_TRISQUEL_BIG = _lines(r"""
                         ,o$$$o.
                      ,o$$Y''''Y$$b
    ,o$$$$$$o.       ,$$'   ,   $$$$
 ,o$$$$$$$$$$$$o.    :$      b   Y$$.
,$$         Y$$$$o.   'b.   ,b  d$$$
$$   .d$$$$b  '$$$$o    Y$$$Y  d$$$
$$   q      b  '$$$$$o._   _.o$$$$'
.$$,_    _,d$  ,$$$$$$$$$$$$$$$$Y'
  $$$$aaa$$$  .$$$$$$$$$$$$$$'
    #######   d$$$$
             d$$$'   .d$$b.
             $$$$  .$     a$.
             $$$$  $b      $$.
              $$$.  $b,,.  $$$
               $$$.       .$$
                a$$$o._.o$$a
                   a$$$$a
""")

_TRISQUEL_SMALL = _lines(r"""
             ####     
    #####%  *  # *    
   *  *% **  **%%+    
   *    %%++++++#     
     %%  ##%          
        %* %  *       
        %* #  %%      
         %**%++       
""")

# ── Exherbo ──────────────────────────────────────────────────────────────────
_EXHERBO_BIG = _lines(r"""
 ,
OXo.
NXdX0:    .cok0KXNNXXK0ko:.
KX  '0XdKMMK;.xMMMk, .0MMMMMXx;  ...
'NO..xWkMMx   kMMM    cMMMMMX,NMWOxOXd.
  cNMk  NK    .oXM.   OMMMMO. 0MMNo  kW.
  lMc   o:       .,   .oKNk;   ;NMMWlxW'
 ;Mc    ..   .,,'    .0Mg;WMN'dWMMMMMMO
 XX        ,WMMMMW.  cMcfliWMKlo.   .kMk
.Mo        .WMGDMW.   XMWO0MMk        oMl
,M:         ,XMMWx::,''oOK0x;          NM.
'Ml      ,kNKOxxxxxkkO0XXKOd:.         oMk
 NK    .0Nxc:::::::::::::::fkKNk,      .MW
 ,Mo  .NXc::qXWXb::::::::::oo::lNK.    .MW
  ;Wo oMd:::oNMNP::::::::oWMMMx:c0M;   lMO
   'NO;W0c:::::::::::::::dMMMMO::lMk  .WM'
     xWONXdc::::::::::::::oOOo::lXN. ,WMd
      'KWWNXXK0Okxxo,:::::::,lkKNo  xMMO
        :XMNxl,';:lodxkOO000Oxc. .oWMMo
          'dXMMXkl;,.        .,o0MMNo'
             ':d0XWMMMMWNNNNMMMNOl'
                   ':okKXWNKkl'
""")

_EXHERBO_SMALL = _lines(r"""
@@     @@@@@          
@  @@@ @@   @@@@@@@   
 @@ @   @@  @@@ @@  @ 
 @  @  @     @@@ @@@@  
@     @@@@ @@ @@    @ 
@      @@@@  @      @@
@   @@        @@@    @
 @ @  @@@ @@ @   @
  @ @        @@@  @ @@
   @@@@@        @@ @@ 
     @@@         @@@  
        @@@@@@@@@     
""")

# ── Nobara ──────────────────────────────────────────────────────────────────
_NOBARA_BIG = _lines(r"""
⢀⣤⣴⣶⣶⣶⣦⣤⡀⠀⣀⣠⣤⣴⣶⣶⣶⣶⣶⣶⣶⣶⣤⣤⣀⡀
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣶⣤⡀
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⣄
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⣄
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣧
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⠟⠋⠉⠁⠀⠀⠉⠉⠛⠿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣧
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⠟⠁⠀⠀⠀⢀⣀⣀⡀⠀⠀⠀⠈⢻⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡇
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡏⠀⠀⠀⢠⣾⣿⣿⣿⣿⣷⡄⠀⠀⠀⠻⠿⢿⣿⣿⣿⣿⣿⣿⣿⣿⣿
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⠁⠀⠀⠀⣿⣿⣿⣿⣿⣿⣿⡇⠀⠀⠀⠀⠀⣀⣀⣬⣽⣿⣿⣿⣿⣿⣿
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⠀⠀⠀⠀⠈⠻⢿⣿⣿⡿⠟⠁⠀⠀⠀⢸⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⣤⣤⣄⣀⡀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⣄⠀⠀⠀⠀⠀⠀⢸⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣇⠀⠀⠀⠀⠀⢸⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿
⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡿⠟⠛⠉⠉⠛⠛⢿⣿⣿⠀⠀⠀⠀⠀⠸⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡿
⠘⢿⣿⣿⣿⣿⣿⣿⣿⡿⠋⠀⠀⠀⠀⠀⠀⠀⠀⠈⢿⠀⠀⠀⠀⠀⠀⠙⢿⣿⣿⣿⣿⣿⣿⣿⠟⠁
  ⠈⠙⠛⠛⠛⠋⠁⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠉⠛⠛⠛⠛⠉⠁
""")

_NOBARA_SMALL = _lines(r"""
        ###  ******              
       ######**********           
       ######************         
       ######***  ********        
       ######       *******       
       ######  ****     ***       
       ######   **   ******       
       #######       #***##       
       ###########   ######       
       #######  ##   ######       
        ####          ####    
""")

# ── Devuan ───────────────────────────────────────────────────────────────────
_DEVUAN_BIG = _lines(r"""
   ..,,;;;::;,..
           `':ddd;:,.
                 `'dPPd:,.
                     `:b$$b`.
                        'P$$$d`
                         .$$$$$`
                         ;$$$$$P
                      .:P$$$$$$`
                  .,:b$$$$$$$;'
             .,:dP$$$$$$$$b:'
      .,:;db$$$$$$$$$$Pd'`
 ,db$$$$$$$$$$$$$$b:'`
:$$$$$$$$$$$$b:'`
 `$$$$$$$$b:'`
   `''''''
""")

_DEVUAN_SMALL = _lines(r"""
 ..,;;::;,.
       `':dd;:,.
           `:b$$b`.
              .$$$$`
           .:P$$$$`
      .,:dP$$$$b:'
 ,db$$$$$$$Pd'`
 `$$$$$$$b:'`
""")

# ── Chimera ───────────────────────────────────────────────────────────────────
_CHIMERA_BIG = _lines(r"""
ddddddddddddddc  ,cc:
ddddddddddddddc  ,cc:
ddddddddddddddd  ,cc:
ddddddddddddl:'  ,cc:
dddddddddl'    ..;cc:
dddddddo.   ,:cccccc:
ddddddl   ,ccc:'''''
dddddo.  ;ccc.          ............
        .ccc.           cccccccccccc
......  .ccc.          .ccc'''''''''
OOOOOk.  ;ccc.        .ccc;   ......
OOOOOOd   'ccc:,....,:ccc'   coooooo
OOOOOOOx.   ':cccccccc:'   .looooooo
OOOOOOOOOd,     `'''`     .coooooooo
OOOOOOOOOOOOdc,.    ..,coooooooooooo
OOOOOOOOOOOOOOOO'  .oooooooooooooooo
OOOOOOOOOOOOOOOO'  .oooooooooooooooo
OOOOOOOOOOOOOOOO'  .oooooooooooooooo
""")

_CHIMERA_SMALL = _lines(r"""
XXXXX I:
XXX' ,I;
XX ,f    .,,,,
// I:    P///
XX `t...f' jj
XXX. /// .XXX
OOOOOC lXXXXX
""")
_CHIMERA_RESET = "\x1b[0m"
_CHIMERA_PALETTE = {
    "tl": (155, 126, 222), # top-left purple
    "tr": (214, 86, 98), # top-right coral/red
    "bl": (239, 136, 240), # bottom-left pink/magenta
    "br": (205, 88, 150), # bottom-right rose
    "c": (214, 86, 98), # center accent
}


def _colorize_chimera(logo_lines, accent_chars="cCoO0"):
    if isinstance(logo_lines, str):
        lines = logo_lines.splitlines()
        as_str = True
    else:
        lines = list(logo_lines)
        as_str = False

    if not lines:
        return logo_lines

     h = len(lines)
     w = max(len(line) for line in lines)
     colored = []

    for y, line in enumerate(lines):
         top = y < h / 2
         row = []
         for x, ch in enumerate(line):
            if ch == " ":
                row.append(ch)
                continue
            left = x < w / 2
            if ch in accent_chars:
                r, g, b = _CHIMERA_PALETTE["c"]
            elif top and left:
                r, g, b = _CHIMERA_PALETTE["tl"]
            elif top:
                r, g, b = _CHIMERA_PALETTE["tr"]
            elif left:
                r, g, b = _CHIMERA_PALETTE["bl"]
            else:
                r, g, b = _CHIMERA_PALETTE["br"]
            row.append(f"\x1b[38;2;{r};{g};{b}m{ch}{_CHIMERA_RESET}")
        colored.append("".join(row))

    return "\n".join(colored) if as_str else colored<<


_CHIMERA_BIG = _colorize_chimera(_CHIMERA_BIG)
_CHIMERA_SMALL = _colorize_chimera(_CHIMERA_SMALL)

# ── Pop!_OS ──────────────────────────────────────────────────────────────────
_POP_BIG = _lines(r"""
             /////////////
         /////////////////////
      ///////*767////////////////
    //////7676767676*//////////////
   /////76767//7676767//////////////
  /////767676///*76767///////////////
 ///////767676///76767.///7676*///////
/////////767676//76767///767676////////
//////////76767676767////76767/////////
///////////76767676//////7676//////////
////////////,7676,///////767///////////
/////////////*7676///////76////////////
///////////////7676////////////////////
 ///////////////7676///767////////////
  //////////////////////'////////////
   //////.7676767676767676767,//////
    /////767676767676767676767/////
      ///////////////////////////
         /////////////////////
             /////////////
""")

_POP_SMALL = _lines(r"""
______
\   _ \        __
 \ \ \ \      / / 
  \ \_\ \    / /
   \  ___\  / /
    \ \    /_/
     \_\  /_/
""")
def _colorize_logo(lines): 
    white, cyan, reset = "\033[97m", "\033[96m", "\033[0m"
    return [
         "".join(f"{white}{c}" if c in "67" else f"{cyan}{c}" for c in line) + reset
         for line in lines
]

POP_BIG_COLORED = _colorize_logo(_POP_BIG)

# ── MX Linux ─────────────────────────────────────────────────────────────────
_MX_BIG = _lines(r"""                                       
                 @@@@@                                      
               @@@@@@@@                     @@@             
              @@@@@@@@@@@                  @@@@@            
                @@@@@@@@@@               @@@@@              
                 @@@@@@@@@@@           @@@@@@               
                   @@@@@@@@@@         @@@@@                 
                     @@@@@@@@@@     @@@@@                   
                      @@@@@@@@@@  @@@@@@                    
                        @@@@@@@@@@@@@@                      
                         @@@@@@@@@@@                        
                    @@@    @@@@@@@@@@                       
                   @@@@@    @@@@@@@@@@                      
                 @@@@@@@@@@@@@@@@@@@@@@@                    
                @@@@@@@@@@@@@@ @@@@@@@@@@                   
              @@@@@@@@@@@@@@@    @@@@@@@@@@ @@              
             @@@@@@@@@@@@@@@@@    @@@@@@@@@@@@@             
            @@@@@@@@@@@@@@@@@@@@    @@@@@@@@@@@@@           
          @@@@@@@@@@@@@@@@@@@@@@@    @@@@@@@@@@@@@          
         @@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@         
       @@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@       
      @@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@      
     @@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@     
   @@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@  
   """)

_MX_SMALL = _lines(r"""     
     @@@          @      
       @@@@@       @@      
         @@@@    @@        
          @@@@@@@@         
         @  @@@@           
        @@@@@@@@@@         
      @@@@@@@  @@@@@@      
     @@@@@@@@@@  @@@@@     
   @@@@@@@@@@@@@@@@@@@@@   
  @@@@@@@@@@@@@@@@@@@@@@@  
  """)                                                                                   
# ── Kali Linux ───────────────────────────────────────────────────────────────
_KALI_BIG = _lines(r"""
..............
            ..,;:ccc,.
          ......''';lxO.
.....''''..........,:ld;
           .';;;:::;,,.x,
      ..'''.            0Xxoc:,.  ...
  ....                ,ONkc;,;cokOdc',.
 .                   OMo           ':ddo.
                    dMc               :OO;
                    0M.                 .:o.
                    ;Wd
                     ;XO,
                       ,d0Odlc;,..
                           ..',;:cdOOd::,.
                                    .:d;.':;.
                                       'd,  .'
                                         ;l   ..
                                          .o
                                            c
                                            .'
                                             .
""")

_KALI_SMALL = _lines(r"""
      -#. #
      @###
  -######
 @#########
=##.  .#####
##      ## ##
##       ## #
##       @###
##.        ###
 ##%       ##-
  -##%    -*
   :*##+
     :*#*
       -#
        @
        :
""")

# ── Bazzite (own design: faceted gem) ────────────────────────────────────────
_BAZZITE_BIG = _lines(r"""
  ########======##############                      
        ##########==::==##################                  
      ############..:::.#####################               
     #############::  ..#######################             
     #############::..:.#########################           
     #############......##########################          
     #############......############################        
     ===-..:::...................-=========########**       
     ===.:.   ..............   ...===========####****       
     ===::..:....................:===========-#*******      
     #############......###############====-=--*******      
     #############......#################-=-----*******     
     #############..::..#################-------*******     
     #############..  ..################*-------*******     
     #############......##############***------********     
     #############=:..:=############****-------********     
      ############======##########*****-------********      
      ############======#########*****-------+********      
       ###########======+######****+--------*********       
       ###########-=======###**+-----------**********       
        ###########======-=--------------***********        
          ##########+==-=--------------***********          
           ############------------**************           
             #########*************************             
               #####*************************               
                  ************************                  
                      ****************                      
""")

_BAZZITE_SMALL = _lines(r"""
%%%%%   %%%%%
%%%%% | %%%%##
%%%%% | #######
------+---+####
%%%%% |   |####
%%%%% +---+####
  %%%%% #######
   %%%% ######
""")
# ── LOGOS ────────────────────────────────────────

LOGOS = {
    "linux": {"colors": ["white"], "big": _LINUX_BIG, "small": _LINUX_SMALL},
    "arch": {"colors": ["bright_cyan"], "big": _ARCH_BIG, "small": _ARCH_SMALL},
    "ubuntu": {"colors": ["202"], "big": _UBUNTU_BIG, "small": _UBUNTU_SMALL},
    "debian": {"colors": ["red"], "big": _DEBIAN_BIG, "small": _DEBIAN_SMALL},
    "fedora": {"colors": ["blue", "white"], "big": _FEDORA_BIG, "small": _FEDORA_SMALL},
    "elementary": {"colors": ["black"], "big": _ELEMENTARY_BIG, "small": _ELEMENTARY_SMALL},
    "zorin": {"colors": ["bright_cyan"], "big": _ZORIN_BIG, "small": _ZORIN_SMALL},
    "garuda": {"colors": ["blue"], "big": _GARUDA_BIG, "small": _GARUDA_SMALL},
    "mint": {"colors": ["bright_green"], "big": _MINT_BIG, "small": _MINT_SMALL},
    "hyperbola": {"colors": ["gray"], "big": _HYPERBOLA_BIG, "small": _HYPERBOLA_SMALL},
    "gentoo": {"colors": ["bright_magenta"], "big": _GENTOO_BIG, "small": _GENTOO_SMALL},
    "mx-linux": {"colors": ["white"], "big": _MX_BIG, "small": _MX_SMALL},
    "void": {"colors": ["green", "bright_black"], "big": _VOID_BIG, "small": _VOID_SMALL},
    "cachyos": {"colors": ["#00aa88"], "big": _CACHY_BIG, "small": _CACHY_SMALL},
    "slackware": {"colors": ["blue", "black", "white"], "big": _SLACK_BIG, "small": _SLACK_SMALL},
    "artix": {"colors": ["bright_cyan"], "big": _ARTIX_BIG, "small": _ARTIX_SMALL},
    "freebsd": {"colors": ["red"], "big": _FREEBSD_BIG, "small": _FREEBSD_SMALL},
    "nixos": {"colors": ["blue"], "big": _NIXOS_BIG, "small": _NIXOS_SMALL},
    "opensuse": {"colors": ["bright_green"], "big": _SUSE_BIG, "small": _SUSE_SMALL},
    "manjaro": {"colors": ["bright_green"], "big": _MANJARO_BIG, "small": _MANJARO_SMALL},
    "endeavouros": {"colors": ["bright_red", "magenta", "blue"],
                    "big": _thirds(_ENDEAVOUR_BIG), "small": _thirds(_ENDEAVOUR_SMALL)},
    "alpine": {"colors": ["bright_blue"], "big": _ALPINE_BIG, "small": _ALPINE_SMALL},
    "rhel": {"colors": ["red"], "big": _RHEL_BIG, "small": _RHEL_SMALL},
    "guix": {"colors": ["yellow"], "big": _GUIX_BIG, "small": _GUIX_SMALL},
    "chimera": {"colors": ["red", "magenta", "pink", "bright_magenta"], "big": _CHIMERA_BIG, "small": _CHIMERA_SMALL},
    "openbsd": {"colors": ["yellow"], "big": _OPENBSD_BIG, "small": _OPENBSD_SMALL},
    "netbsd": {"colors": ["208"], "big": _NETBSD_BIG, "small": _NETBSD_SMALL},
    "parabola": {"colors": ["magenta"], "big": _PARABOLA_BIG, "small": _PARABOLA_SMALL},
    "trisquel": {"colors": ["bright_blue"], "big": _TRISQUEL_BIG, "small": _TRISQUEL_SMALL},
    "obarun": {"colors": ["bright_cyan"], "big": _OBARUN_BIG, "small": _OBARUN_SMALL},
    "exherbo": {"colors": ["blue"], "big": _EXHERBO_BIG, "small": _EXHERBO_SMALL},
    "nobara": {"colors": ["bright_magenta"], "big": _NOBARA_BIG, "small": _NOBARA_SMALL},
    "devuan": {"colors": ["magenta"], "big": _DEVUAN_BIG, "small": _DEVUAN_SMALL},
    "pop": {"colors": ["bright_cyan", "white"], "big": _POP_BIG, "small": _POP_SMALL},
    "kali": {"colors": ["bright_blue"], "big": _KALI_BIG, "small": _KALI_SMALL},
    "bazzite": {"colors": ["magenta"], "big": _BAZZITE_BIG, "small": _BAZZITE_SMALL},
    "apple": {
        "colors": ["green", "yellow", "red", "magenta", "blue"],
        "big": _stripes(_APPLE_BIG, [1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 4, 4, 4, 5, 5, 5]),
        "small": _stripes(_APPLE_SMALL, [1, 2, 2, 3, 4, 4, 5]),
    },
    "windows": {
        "colors": ["red", "green", "blue", "yellow"],
        "big": _windows(16, 8),
        "small": _windows(7, 3),
    },
}

# Maps os-release ID / ID_LIKE values (and friendly names for --logo) to a logo.
LOGO_IDS = {
    "ubuntu": "ubuntu", "kubuntu": "ubuntu", "xubuntu": "ubuntu", "lubuntu": "ubuntu", "edubuntu": "ubuntu",
    "debian": "debian", "raspbian": "debian", "debian-hurd": "debian", "debianhurd": "debian",
    "fedora": "fedora",
    "linuxmint": "mint", "linux-mint": "mint", "mint": "mint", "lmde": "mint",
    "zorin": "zorin", "zorinos": "zorin", "zorin-os": "zorin",
    "garuda": "garuda", "garuda": "garuda-linux",
    "gentoo": "gentoo", "gentoo": "gentoo-linux",
    "mx": "mx-linux", "mx-linux": "mx-linux", "mxlinux": "mx-linux",
    "void": "void",
    "cachyos": "cachyos",
    "artix": "artix",
    "elementaryos": "elementary", "elementary": "elementary", "elementary-os": "elementary",
    "arch": "arch", "archarm": "arch", "archlinux": "arch", "archhurd": "arch", "arch-hurd": "arch",
    "freebsd": "freebsd",
    "nixos": "nixos", "nix": "nixos",
    "opensuse": "opensuse", "opensuse-leap": "opensuse", "opensuse-tumbleweed": "opensuse",
    "opensuse-microos": "opensuse", "suse": "opensuse", "sles": "opensuse",
    "manjaro": "manjaro", "manjaro-arm": "manjaro",
    "endeavouros": "endeavouros", "endeavour": "endeavouros",
    "hyperbola": "hyperbola", "hyperbola-libre": "hyperbola",
    "slackware": "slackware",
    "alpine": "alpine",
    "rhel": "rhel", "redhat": "rhel", "centos": "rhel", "rocky": "rhel",
    "almalinux": "rhel", "ol": "rhel",
    "guix": "guix", "guix-system": "guix",
    "chimera": "chimera",
    "obarun": "obarun",
    "openbsd": "openbsd", "netbsd": "netbsd",
    "parabola": "parabola",
    "trisquel": "trisquel",
    "exherbo": "exherbo",
    "nobara": "nobara",
    "devuan": "devuan",
    "pop": "pop", "pop-os": "pop", "pop_os": "pop", "popos": "pop", "pop os": "pop",
    "kali": "kali", "kali-linux": "kali", "kali linux": "kali", "kalilinux": "kali",
    "bazzite": "bazzite",
    "macos": "apple", "darwin": "apple", "mac": "apple",
}


def detect_logo_name():
    system = platform.system()
    if system == "Darwin":
        return "apple"
    if system == "Windows":
        return "windows"
    bsd = {"FreeBSD": "freebsd", "OpenBSD": "openbsd", "NetBSD": "netbsd"}
    if system in bsd:
        return bsd[system]
    ids = _os_release()
    # the distro's own ID first, then the distros it says it's based on
    for key in [ids.get("ID", "")] + ids.get("ID_LIKE", "").split():
        if key in LOGO_IDS:
            return LOGO_IDS[key]
    return "linux"


def load_logo(cfg_logo):
    """Return (lines, palette) for the configured logo, or ([], []) for none."""
    source = str(cfg_logo.get("source", "auto"))
    size = str(cfg_logo.get("size", "auto")).lower()
    palette = cfg_logo.get("colors") or []

    if source.lower() in ("none", "off", "false", ""):
        return [], []

    # custom file
    p = Path(os.path.expanduser(source))
    known = source.lower() in LOGOS or source.lower() in LOGO_IDS
    if not known and source.lower() != "auto" and p.is_file():
        text = p.read_text(encoding="utf-8", errors="replace").expandtabs(4)
        return text.rstrip("\n").split("\n"), palette or ["cyan"]

    name = detect_logo_name() if source.lower() == "auto" else source.lower()
    name = name if name in LOGOS else LOGO_IDS.get(name, name)
    if name not in LOGOS:
        print(f"pyfetch: unknown logo '{source}' (try --list-logos)", file=sys.stderr)
        name = "linux"
    logo = LOGOS[name]

    if size == "auto":
        cols, rows = shutil.get_terminal_size((80, 24))
        big = logo["big"]
        big_w = max(len(re.sub(r"\$\d", "", ln)) for ln in big)
        # use the big logo only if it, plus room for the info text, fits the terminal
        fits = cols >= max(80, big_w + 40) and rows >= len(big) + 2
        size = "big" if fits else "small"
    if size not in ("big", "small"):
        size = "big"
    return logo[size], palette or logo["colors"]


SEG_RE = re.compile(r"(\$\d)")


def render_logo(lines, palette, painter):
    """Colorize logo lines and pad them to equal visible width."""
    rendered, widths = [], []
    for line in lines:
        cur, out, width = 1, "", 0
        for part in SEG_RE.split(line):
            if not part:
                continue
            if SEG_RE.fullmatch(part):
                cur = int(part[1])
                continue
            width += len(part)
            spec = palette[(cur - 1) % len(palette)] if palette else ""
            out += painter.paint(part, spec)
        rendered.append(out)
        widths.append(width)
    maxw = max(widths, default=0)
    return [r + " " * (maxw - w) for r, w in zip(rendered, widths)], maxw


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

def read(path):
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return ""


def run(cmd, timeout=3):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           shell=isinstance(cmd, str))
        return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _os_release():
    data = {}
    for line in (read("/etc/os-release") or read("/usr/lib/os-release")).splitlines():
        k, _, v = line.partition("=")
        if k:
            data[k] = v.strip().strip('"')
    return data


def human_bytes(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024


def usage_fields(used, total, spec):
    pct = round(used / total * 100) if total else 0
    width = int(spec.get("barWidth", 10))
    filled = round(width * pct / 100)
    return {
        "used": human_bytes(used),
        "total": human_bytes(total),
        "percent": pct,
        "bar": "[" + "=" * filled + "-" * (width - filled) + "]",
    }


def duration(seconds):
    seconds = int(seconds)
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = []
    if d:
        parts.append(f"{d} day{'s' * (d != 1)}")
    if h:
        parts.append(f"{h} hour{'s' * (h != 1)}")
    if m or not parts:
        parts.append(f"{m} min{'s' * (m != 1)}")
    return ", ".join(parts)


# ──────────────────────────────────────────────────────────────────────────────
# Modules. Each takes its config dict and returns a dict of fields, or None to skip.
# ──────────────────────────────────────────────────────────────────────────────

def m_title(spec):
    return {"user": os.environ.get("USER") or os.environ.get("USERNAME") or "user",
            "host": socket.gethostname().split(".")[0]}


def m_os(spec):
    system = platform.system()
    arch = platform.machine()
    if system == "Linux":
        rel = _os_release()
        name = rel.get("PRETTY_NAME") or rel.get("NAME") or "Linux"
    elif system == "Darwin":
        name = "macOS " + platform.mac_ver()[0]
    elif system == "Windows":
        name = "Windows " + platform.release()
    else:
        name = system
    return {"name": name, "arch": arch}


def m_host(spec):
    system = platform.system()
    if system == "Linux":
        junk = {"", "to be filled by o.e.m.", "system product name", "default string",
                "system version", "none", "not specified"}
        parts = [read("/sys/devices/virtual/dmi/id/product_name"),
                 read("/sys/devices/virtual/dmi/id/product_version")]
        parts = [p for p in parts if p.lower() not in junk]
        if not parts:
            parts = [read("/sys/firmware/devicetree/base/model").strip("\x00")]
        name = " ".join(p for p in parts if p)
    elif system == "Darwin":
        name = run(["sysctl", "-n", "hw.model"])
    else:
        name = ""
    return {"name": name} if name else None


def m_kernel(spec):
    return {"name": platform.system(), "release": platform.release()}


def m_uptime(spec):
    system = platform.system()
    secs = None
    if system == "Linux":
        try:
            secs = float(read("/proc/uptime").split()[0])
        except (IndexError, ValueError):
            pass
    elif system in ("Darwin", "FreeBSD", "OpenBSD", "NetBSD"):
        m = re.search(r"sec = (\d+)", run(["sysctl", "-n", "kern.boottime"]))
        if m:
            secs = datetime.datetime.now().timestamp() - int(m.group(1))
    elif system == "Windows":
        try:
            k = ctypes.windll.kernel32
            k.GetTickCount64.restype = ctypes.c_ulonglong
            secs = k.GetTickCount64() / 1000
        except Exception:
            pass
    return {"text": duration(secs), "seconds": int(secs)} if secs is not None else None


def m_packages(spec):
    found = []

    def add(name, n):
        if n:
            found.append((name, n))

    status = "/var/lib/dpkg/status"
    if os.path.exists(status):
        try:
            with open(status, errors="replace") as f:
                add("dpkg", sum(1 for ln in f if ln.startswith("Status: install ok installed")))
        except OSError:
            pass
    pac = "/var/lib/pacman/local"
    if os.path.isdir(pac):
        add("pacman", sum(1 for d in os.listdir(pac) if os.path.isdir(os.path.join(pac, d))))
    if os.path.exists("/lib/apk/db/installed"):
        add("apk", read("/lib/apk/db/installed").count("\nP:") + 1)
    if shutil.which("rpm") and not found:
        add("rpm", len(run(["rpm", "-qa"], timeout=10).splitlines()))
    if shutil.which("flatpak"):
        add("flatpak", len(run(["flatpak", "list", "--app"]).splitlines()))
    if shutil.which("snap"):
        add("snap", max(len(run(["snap", "list"]).splitlines()) - 1, 0))
    if platform.system() == "FreeBSD" and shutil.which("pkg"):
        add("pkg", len(run(["pkg", "info"]).splitlines()))
    if shutil.which("brew"):
        cellar = run(["brew", "--cellar"])
        if cellar and os.path.isdir(cellar):
            add("brew", len(os.listdir(cellar)))
    if not found:
        return None
    return {"list": ", ".join(f"{n} ({name})" for name, n in found),
            "total": sum(n for _, n in found)}


def m_init(spec):
    system = platform.system()
    version = ""
    if system == "Darwin":
        name = "launchd"
    elif system in ("FreeBSD", "OpenBSD", "NetBSD"):
        name = "init (rc)"
    elif system == "Linux":
        comm = read("/proc/1/comm")
        try:
            exe = os.path.basename(os.readlink("/proc/1/exe"))
        except OSError:
            exe = ""
        seen = f"{comm} {exe}".lower()
        exists = os.path.exists
        if "systemd" in seen or os.path.isdir("/run/systemd/system"):
            name = "systemd"
            m = re.search(r"systemd (\d+)", run(["systemctl", "--version"]))
            version = m.group(1) if m else ""
        elif "openrc" in seen or exists("/run/openrc"):
            name = "OpenRC"
        elif "runit" in seen or exists("/run/runit") or exists("/etc/runit/1"):
            name = "runit"
        elif "s6" in seen or exists("/run/s6") or exists("/run/service/.s6-svscan"):
            name = "s6"
        elif "dinit" in seen:
            name = "dinit"
        elif "finit" in seen:
            name = "finit"
        elif "upstart" in seen or exists("/sbin/initctl") and exists("/etc/init"):
            name = "Upstart"
        elif "busybox" in seen:
            name = "BusyBox init"
        elif comm == "init" and exists("/etc/inittab"):
            name = "SysVinit"
        else:
            name = comm or exe
    else:
        return None
    if not name:
        return None
    return {"name": name, "version": version,
            "text": f"{name} {version}" if version else name}


def m_theme(spec):
    if platform.system() != "Linux":
        return None

    def gsetting(key):
        if not shutil.which("gsettings"):
            return ""
        return run(["gsettings", "get", "org.gnome.desktop.interface", key]).strip("'\" ")

    gtk, icons, cursor = gsetting("gtk-theme"), gsetting("icon-theme"), gsetting("cursor-theme")
    if not (gtk or icons):  # non-GNOME fallback: GTK settings file
        ini = read(os.path.expanduser("~/.config/gtk-3.0/settings.ini"))
        found = lambda k: (re.search(k + r"\s*=\s*(.+)", ini) or [None, ""])[1].strip()
        gtk, icons, cursor = found("gtk-theme-name"), found("gtk-icon-theme-name"), found("gtk-cursor-theme-name")
    if not (gtk or icons):
        return None
    return {"gtk": gtk, "icons": icons, "cursor": cursor}


def m_shell(spec):
    path = os.environ.get("SHELL") or os.environ.get("COMSPEC") or ""
    return {"name": os.path.basename(path)} if path else None


def m_de(spec):
    de = os.environ.get("XDG_CURRENT_DESKTOP") or os.environ.get("DESKTOP_SESSION") or ""
    session = os.environ.get("XDG_SESSION_TYPE", "")
    if not de:
        return None
    return {"name": de, "session": session,
            "text": f"{de} ({session})" if session and session != "tty" else de}


def m_terminal(spec):
    env = os.environ
    if env.get("WT_SESSION"):
        name = "Windows Terminal"
    elif env.get("KONSOLE_VERSION"):
        name = "Konsole"
    elif env.get("TERM_PROGRAM"):
        name = env["TERM_PROGRAM"]
    elif env.get("KITTY_WINDOW_ID"):
        name = "kitty"
    elif env.get("ALACRITTY_LOG") or env.get("ALACRITTY_SOCKET"):
        name = "Alacritty"
    else:
        name = env.get("TERM", "")
    return {"name": name} if name else None


def m_cpu(spec):
    system = platform.system()
    name, freq = "", ""
    if system == "Linux":
        for line in read("/proc/cpuinfo").splitlines():
            k, _, v = line.partition(":")
            if k.strip() in ("model name", "Hardware", "Model") and v.strip():
                name = v.strip()
                break
        khz = read("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
        if khz.isdigit():
            freq = f"{int(khz) / 1e6:.2f} GHz"
    elif system == "Darwin":
        name = run(["sysctl", "-n", "machdep.cpu.brand_string"])
    else:
        name = platform.processor()
    if not name:
        return None
    name = re.sub(r"\((R|TM|tm)\)|\bCPU\b|\s+@\s+[\d.]+\s*GHz", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return {"name": name, "cores": os.cpu_count() or "?", "freq": freq}


def m_gpu(spec):
    system = platform.system()
    if system == "Linux" and shutil.which("lspci"):
        for line in run(["lspci", "-mm"]).splitlines():
            try:
                parts = shlex.split(line)
            except ValueError:
                continue
            if len(parts) >= 4 and any(k in parts[1] for k in ("VGA", "3D", "Display")):
                vendor, device = parts[2], parts[3]
                vendor = (vendor.replace("Advanced Micro Devices, Inc. [AMD/ATI]", "AMD")
                          .replace("NVIDIA Corporation", "NVIDIA")
                          .replace("Intel Corporation", "Intel")
                          .replace(" Corporation", ""))
                m = re.search(r"\[(.+)\]", device)
                device = m.group(1) if m else device
                return {"vendor": vendor, "device": device, "name": f"{vendor} {device}"}
    elif system == "Darwin":
        m = re.search(r"Chipset Model: (.+)", run(["system_profiler", "SPDisplaysDataType"], 8))
        if m:
            return {"vendor": "", "device": m.group(1), "name": m.group(1)}
    return None


class _MemStatus(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]


def _meminfo():
    info = {}
    for line in read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        parts = v.split()
        if parts and parts[0].isdigit():
            info[k] = int(parts[0]) * 1024
    return info


def m_memory(spec):
    system = platform.system()
    total = used = 0
    if system == "Linux":
        mi = _meminfo()
        total = mi.get("MemTotal", 0)
        used = total - mi.get("MemAvailable", mi.get("MemFree", 0))
    elif system == "Darwin":
        total = int(run(["sysctl", "-n", "hw.memsize"]) or 0)
        vm = run(["vm_stat"])
        page = int((re.search(r"page size of (\d+)", vm) or [0, 4096])[1])
        pages = lambda label: int((re.search(label + r":\s+(\d+)", vm) or [0, 0])[1])
        used = (pages("Pages active") + pages("Pages wired down")
                + pages("Pages occupied by compressor")) * page
    elif system == "Windows":
        st = _MemStatus()
        st.dwLength = ctypes.sizeof(st)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
        total, used = st.ullTotalPhys, st.ullTotalPhys - st.ullAvailPhys
    return usage_fields(used, total, spec) if total else None


def m_swap(spec):
    if platform.system() != "Linux":
        return None
    mi = _meminfo()
    total = mi.get("SwapTotal", 0)
    if not total:
        return None
    return usage_fields(total - mi.get("SwapFree", 0), total, spec)


def m_disk(spec):
    path = spec.get("path") or os.path.abspath(os.sep)
    try:
        du = shutil.disk_usage(path)
    except OSError:
        return None
    f = usage_fields(du.used, du.total, spec)
    f["path"] = path
    return f


def m_localip(spec):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(0.3)
        s.connect(("10.255.255.255", 1))
        return {"ip": s.getsockname()[0]}
    except OSError:
        return None
    finally:
        s.close()


def m_battery(spec):
    for bat in sorted(glob.glob("/sys/class/power_supply/BAT*")):
        cap = read(bat + "/capacity")
        if cap.isdigit():
            return {"percent": int(cap), "status": read(bat + "/status") or "Unknown"}
    return None


def m_locale(spec):
    loc = os.environ.get("LC_ALL") or os.environ.get("LANG") or ""
    return {"name": loc} if loc else None


def m_datetime(spec):
    fmt = spec.get("format") or "%Y-%m-%d %H:%M"
    return {"text": datetime.datetime.now().strftime(fmt)}


def m_python(spec):
    return {"version": platform.python_version(), "impl": platform.python_implementation()}


def m_command(spec):
    cmd = spec.get("command")
    out = run(cmd) if cmd else ""
    return {"text": out.splitlines()[0]} if out else None


def m_custom(spec):
    return {"text": spec.get("text", "")}


# name: (function, default key, default format)
MODULES = {
    "title":    (m_title, "", "{user}@{host}"),
    "os":       (m_os, "OS", "{name} {arch}"),
    "host":     (m_host, "Host", "{name}"),
    "kernel":   (m_kernel, "Kernel", "{name} {release}"),
    "uptime":   (m_uptime, "Uptime", "{text}"),
    "packages": (m_packages, "Packages", "{list}"),
    "init":     (m_init, "Init", "{text}"),
    "shell":    (m_shell, "Shell", "{name}"),
    "de":       (m_de, "DE", "{text}"),
    "theme":    (m_theme, "Theme", "{gtk}"),
    "terminal": (m_terminal, "Terminal", "{name}"),
    "cpu":      (m_cpu, "CPU", "{name} ({cores}) @ {freq}"),
    "gpu":      (m_gpu, "GPU", "{name}"),
    "memory":   (m_memory, "Memory", "{used} / {total} ({percent}%)"),
    "swap":     (m_swap, "Swap", "{used} / {total} ({percent}%)"),
    "disk":     (m_disk, "Disk", "{used} / {total} ({percent}%)"),
    "localip":  (m_localip, "Local IP", "{ip}"),
    "battery":  (m_battery, "Battery", "{percent}% ({status})"),
    "locale":   (m_locale, "Locale", "{name}"),
    "datetime": (m_datetime, "Date", "{text}"),
    "python":   (m_python, "Python", "{version} ({impl})"),
    "command":  (m_command, "", "{text}"),
    "custom":   (m_custom, "", "{text}"),
}

# modules handled directly by the renderer
SPECIAL_MODULES = {
    "separator": "a line under the title (options: char, length)",
    "break": "an empty line",
    "colors": "color palette (options: symbol = block | circle | square)",
}

MODULE_FIELDS = {
    "title": "user, host", "os": "name, arch", "host": "name", "kernel": "name, release",
    "uptime": "text, seconds", "packages": "list, total", "init": "name, version, text", "shell": "name",
    "de": "name, session, text", "terminal": "name", "theme": "gtk, icons, cursor", "cpu": "name, cores, freq",
    "gpu": "vendor, device, name", "memory": "used, total, percent, bar  (option: barWidth)",
    "swap": "used, total, percent, bar", "disk": "used, total, percent, bar, path  (option: path)",
    "localip": "ip", "battery": "percent, status", "locale": "name",
    "datetime": "text  (option: format = strftime pattern)", "python": "version, impl",
    "command": "text  (option: command)", "custom": "text  (put the text in format)",
}


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def fill(fmt, fields):
    try:
        out = fmt.format_map(_SafeDict(fields))
    except (ValueError, IndexError, AttributeError, KeyError):
        out = fmt
    return re.sub(r"\s*@\s*$", "", out).strip()


# ──────────────────────────────────────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────────────────────────────────────

_JSONC_RE = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/|,(?=\s*[}\]])', re.S)


def parse_jsonc(text):
    return json.loads(_JSONC_RE.sub(lambda m: m.group(1) or "", text))


def default_config_path():
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "pyfetch" / "config.jsonc"


def deep_merge(base, over):
    out = dict(base)
    for k, v in over.items():
        out[k] = deep_merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_config(path):
    cfg = parse_jsonc(DEFAULT_CONFIG)
    candidates = [path] if path else [default_config_path(), default_config_path().with_suffix(".json")]
    for p in candidates:
        if p and Path(p).is_file():
            text = Path(p).read_text(encoding="utf-8")
            if not _JSONC_RE.sub(lambda m: m.group(1) or "", text).strip():
                return cfg  # empty (or comments-only) file: just use the defaults
            try:
                user = parse_jsonc(text)
            except json.JSONDecodeError as e:
                sys.exit(f"pyfetch: invalid config {p}: {e}")
            if not isinstance(user, dict):
                sys.exit(f"pyfetch: invalid config {p}: top level must be an object")
            return deep_merge(cfg, user)
    if path:
        sys.exit(f"pyfetch: config file not found: {path}")
    return cfg


# ──────────────────────────────────────────────────────────────────────────────
# Rendering
# ──────────────────────────────────────────────────────────────────────────────

def visible_len(s):
    return len(ANSI_RE.sub("", s))


def truncate(s, width):
    out, n = [], 0
    for tok in re.split(r"(\x1b\[[0-9;]*m)", s):
        if ANSI_RE.fullmatch(tok):
            out.append(tok)
            continue
        room = width - n
        if len(tok) > room:
            out.append(tok[:max(room, 0)] + RESET)
            break
        out.append(tok)
        n += len(tok)
    return "".join(out)


def build_info(cfg, P):
    colors = cfg["colors"]
    sep = cfg["display"]["separator"]
    lines, title_len = [], 0

    for spec in cfg["modules"]:
        if isinstance(spec, str):
            spec = {"type": spec}
        if not isinstance(spec, dict):
            continue
        t = spec.get("type", "")

        if t == "break":
            lines.append("")
            continue
        if t == "separator":
            n = int(spec.get("length") or title_len or 20)
            lines.append(P.paint(str(spec.get("char", "-"))[:1] * n, colors.get("separator", "")))
            continue
        if t == "colors":
            if not P.enabled:
                continue
            sym = {"block": "   ", "circle": " ● ", "square": " ■ "}.get(spec.get("symbol", "block"), "   ")
            for base in (40, 100) if sym.strip() == "" else (30, 90):
                lines.append("".join(f"\x1b[{base + i}m{sym}{RESET}" for i in range(8)))
            continue
        if t not in MODULES:
            print(f"pyfetch: unknown module '{t}' (try --list-modules)", file=sys.stderr)
            continue

        func, def_key, def_fmt = MODULES[t]
        try:
            fields = func(spec)
        except Exception:
            fields = None
        if not fields:
            continue

        value = fill(spec.get("format") or def_fmt, fields)
        if t == "title":
            title_len = len(value)
            lines.append(P.paint(value, spec.get("color", colors.get("title", ""))))
            continue

        key = spec["key"] if "key" in spec else def_key
        has_value = bool(value)
        value = P.paint(value, spec.get("valueColor", colors.get("value", "")))
        if key:
            key = P.paint(key, spec.get("keyColor", colors.get("key", "")))
            # a key with no value (e.g. a box header) is printed without the separator
            lines.append(key + P.paint(sep, colors.get("separator", "")) + value if has_value else key)
        else:
            lines.append(value)
    return lines


def render(cfg, P):
    info = build_info(cfg, P)
    logo_lines, palette = load_logo(cfg["logo"])
    logo, logo_w = render_logo(logo_lines, palette, P)
    pad = cfg["logo"].get("padding", {})
    left, right = " " * int(pad.get("left", 0)), " " * int(pad.get("right", 4))

    tty = sys.stdout.isatty()
    width = shutil.get_terminal_size((80, 24)).columns
    for i in range(max(len(info), len(logo))):
        l = logo[i] if i < len(logo) else " " * logo_w
        row = (left + l + right if logo_w else "") + (info[i] if i < len(info) else "")
        if tty:
            row = truncate(row, width)
        print(row.rstrip() if not logo_w else row)


# ──────────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(prog="pyfetch", description="A customizable system information tool.")
    ap.add_argument("-c", "--config", metavar="FILE", help="use this config file")
    ap.add_argument("--gen-config", nargs="?", const=True, metavar="FILE",
                    help="write a default config (to FILE or the default location) unless one exists")
    ap.add_argument("--gen-config-force", nargs="?", const=True, metavar="FILE",
                    help="like --gen-config, but overwrite an existing file")
    ap.add_argument("--print-config", action="store_true", help="print the default config and exit")
    ap.add_argument("--logo", metavar="NAME|FILE|none", help="logo to use (overrides config)")
    ap.add_argument("--size", choices=["auto", "big", "small"], help="logo size (overrides config)")
    ap.add_argument("--no-logo", action="store_true", help="don't show a logo")
    ap.add_argument("--color", dest="color", action="store_true", default=None, help="force colors on")
    ap.add_argument("--no-color", dest="color", action="store_false", help="disable colors")
    ap.add_argument("--list-logos", action="store_true", help="list built-in logos")
    ap.add_argument("--list-modules", action="store_true", help="list available modules")
    ap.add_argument("-v", "--version", action="version", version=f"pyfetch {__version__}")
    args = ap.parse_args(argv)

    # logos use box/block characters; make sure legacy Windows consoles don't choke
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if args.list_logos:
        for name, d in LOGOS.items():
            print(f"{name:10} big ({len(d['big'])} lines), small ({len(d['small'])} lines)")
        return 0
    if args.list_modules:
        for name in list(MODULES) + list(SPECIAL_MODULES):
            fields = MODULE_FIELDS.get(name) or SPECIAL_MODULES.get(name)
            print(f"{name:10} {fields}")
        return 0
    if args.print_config:
        print(DEFAULT_CONFIG, end="")
        return 0

    gen = args.gen_config_force or args.gen_config
    if gen:
        target = default_config_path() if gen is True else Path(gen).expanduser()
        if target.exists() and not args.gen_config_force:
            print(f"pyfetch: {target} already exists (use --gen-config-force to overwrite)", file=sys.stderr)
            return 1
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(DEFAULT_CONFIG, encoding="utf-8")
        print(f"Wrote default config to {target}")
        return 0

    cfg = load_config(args.config)
    if args.no_logo:
        cfg["logo"]["source"] = "none"
    elif args.logo:
        cfg["logo"]["source"] = args.logo
    if args.size:
        cfg["logo"]["size"] = args.size

    color = args.color
    if color is None:
        c = cfg["display"].get("color", "auto")
        color = (sys.stdout.isatty() and "NO_COLOR" not in os.environ
                 and os.environ.get("TERM") != "dumb") if c == "auto" else bool(c)
    if color and os.name == "nt":
        os.system("")  # enables ANSI escape processing on Windows 10+

    try:
        render(cfg, Painter(color))
    except BrokenPipeError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
