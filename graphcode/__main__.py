"""`python -m graphcode` 等价于 `graphcode` 命令(见 graphcode/launch.py)。"""

import sys

from graphcode.launch import main

if __name__ == "__main__":
    sys.exit(main())
