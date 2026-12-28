"""Sizes the common layer cuts what it gives the agent to."""

READ_LIMIT = 200_000   # characters of one item (or one file) given in a single read
LIST_PAGE = 100        # items in one page of a listing
WALK_MAX_DEPTH = 32       # folders a listing goes down into; deeper is an error, not a partial listing
WALK_MAX_FILES = 10_000   # files a listing holds; more is an error, not a partial listing
