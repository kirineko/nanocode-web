"""网页终端的伪终端会话,对外只用这里导出的名字。"""

from graphcode.terminal.pty import (
    Terminal,
    TerminalLimit,
    close_terminal,
    default_shell,
    open_terminal,
    shutdown_all,
)
