"""Makes this a regular package, whose modules all come from this directory.

LiteLLM adds the directory two levels above the working directory to sys.path.
For a Git worktree inside a checkout, that is the checkout: without this file,
Python would merge both "tests" directories and could load a helper from there.
"""
