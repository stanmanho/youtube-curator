#!/bin/zsh
cd "/Users/stanleyho/Project/youtube-curator"
.venv/bin/python curator.py fetch --days 7
open "/Users/stanleyho/Project/youtube-curator/docs/index.html"
