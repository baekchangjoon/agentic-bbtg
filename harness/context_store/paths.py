"""Where an item may live: the check of an item id, and the places a kind of item is kept in."""
from __future__ import annotations

from harness import safe_fs

TRACES_FOLDER = ".bbtg"
# The same characters safe_fs.names_git_folder ignores, so that both fold a name the same way.
_IGNORABLE = dict.fromkeys(map(ord, "\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
                                    "\u206a\u206b\u206c\u206d\u206e\u206f\ufeff"))


def fold(node: str) -> str:
    """One name of a path as a host's file system may read it: case, ignorable characters, trailing dots and spaces."""
    return node.translate(_IGNORABLE).rstrip(" .").casefold()


def check_item_id(item_id: str) -> list[str]:
    """The nodes of a relative path inside the store. Raises ValueError for anything that could leave it."""
    if not isinstance(item_id, str) or not item_id:
        raise ValueError("the id is empty")
    if any(ord(char) < 32 or ord(char) == 127 for char in item_id):
        raise ValueError("the id holds a control character")
    if "\\" in item_id:
        raise ValueError("the id holds a backslash")
    if item_id.startswith("/"):
        raise ValueError("the id is an absolute path")
    nodes = item_id.split("/")
    for node in nodes:
        if not node:
            raise ValueError("the id has an empty node")
        if node in (".", "..") or fold(node) in ("", ".", ".."):
            raise ValueError(f"the id has the node {node!r}")
        if safe_fs.names_git_folder(node):
            raise ValueError("the id goes through a .git folder")
    return nodes


def names_traces_folder(path: str) -> bool:
    """Whether the path may land in the traces folder, compared the way names_git_folder compares .git.

    Read twice, with a backslash as a separator and as an ordinary character, as hosts differ. Under each
    reading "" and "." nodes are dropped; any ".." node tells the path as naming the folder (no popping, as the
    place it lands in cannot be known); otherwise the first node is compared with the folder.
    """
    text = str(path)
    for reading in (text.replace("\\", "/"), text):
        nodes = [node for node in reading.split("/") if node not in ("", ".")]
        if ".." in nodes or (nodes and fold(nodes[0]) == TRACES_FOLDER):
            return True
    return False


def slot(kind: str, service: str | None, shared: bool, item_id: str | None) -> str:
    """The place an item of that kind is kept in. `shared` is the adapter class's value, not guessed from the kind.

    Without an id for a manifest, its own place. Raises ValueError if the id is not that place.
    """
    if kind == "manifest":
        if shared:
            if not service:
                raise ValueError("a manifest in a shared store needs the service")
            check_item_id(service)
            place = f"{service}/manifest.json"
        else:
            place = "manifest.json"
        if item_id is not None and item_id != place:
            raise ValueError(f"a manifest is kept at {place}")
        return place
    if kind == "note":
        if item_id is None:
            raise ValueError("a note needs an id (notes/<name>.json)")
        nodes = check_item_id(item_id)
        name = nodes[1][:-len(".json")] if len(nodes) == 2 and nodes[1].endswith(".json") else ""
        if nodes[0] != "notes" or not name:
            raise ValueError("a note is kept at notes/<name>.json")
        return item_id
    raise ValueError(f"no place is fixed for items of the kind {kind!r}")
