"""Entry point: the engine itself lives in server_v2.py.

Kept tiny on purpose - this file is replaced rarely, and the code it starts is
updated as its own file so a change never rewrites this one.
"""
import os
import runpy

if __name__ == "__main__":
    runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "server_v2.py"),
                   run_name="__main__")
