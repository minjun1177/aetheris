"""Jupyter notebooks (.ipynb), a cell at a time.

`read_file` on a notebook is a wall of JSON: every line of source a quoted
string with a `\\n` on the end, outputs in base64. A model asked to change one
cell rewrites the JSON by hand and breaks it. These two tools show the cells as
code and change one cell, so the JSON is always written by the harness.

Both go through the same guards as the file tools: a read outside the project
is asked about, and an edit is approved with its diff, snapshotted for `/undo`
and committed like any other write (`tools._WRITES_FILES`).
"""

import json
import secrets

from aetheris import config
from aetheris import tools

OUTPUT_CHARS = 600      # per cell, of the text outputs shown


def _load(filepath: str) -> tuple:
    """(notebook, complaint)."""
    try:
        text, _ = tools._read_text(filepath)
        notebook = json.loads(text)
    except Exception as error:
        return None, f"[Error] Cannot read {filepath} as a notebook: {error}"
    if not isinstance(notebook, dict) or not isinstance(notebook.get("cells"), list):
        return None, f"[Error] {filepath} has no 'cells' list, so it is not a notebook."
    return notebook, ""


def _source(cell: dict) -> str:
    source = cell.get("source", "")
    return "".join(source) if isinstance(source, list) else str(source)


def _as_lines(text: str) -> list:
    """Source as nbformat stores it: lines, each but the last keeping its newline."""
    return text.splitlines(keepends=True)


def _outputs(cell: dict) -> str:
    parts = []
    for output in cell.get("outputs") or ():
        kind = output.get("output_type", "")
        if kind == "stream":
            parts.append(_source({"source": output.get("text", "")}))
        elif kind == "error":
            parts.append(f"{output.get('ename', 'Error')}: {output.get('evalue', '')}")
        elif kind in ("execute_result", "display_data"):
            data = output.get("data") or {}
            if "text/plain" in data:
                parts.append(_source({"source": data["text/plain"]}))
            else:
                parts.append(f"[{', '.join(sorted(data)) or 'output'}]")
    text = "\n".join(p.rstrip("\n") for p in parts)
    return text if len(text) <= OUTPUT_CHARS else text[:OUTPUT_CHARS] + "...[output cut]"


def handle_read_notebook(filepath: str) -> str:
    filepath, complaint = tools._as_path(filepath)
    if complaint:
        return complaint
    refused = tools._read_outside("read_notebook", filepath)
    if refused:
        return refused
    notebook, complaint = _load(filepath)
    if complaint:
        return complaint
    cells = notebook["cells"]
    rows = [f"{filepath}: {len(cells)} cell{'s' if len(cells) != 1 else ''}"]
    for index, cell in enumerate(cells):
        kind = cell.get("cell_type", "code")
        rows.append(f"\n--- cell {index} ({kind}) ---")
        rows.append(_source(cell))
        if kind == "code":
            out = _outputs(cell)
            if out:
                rows.append(f"--- output of cell {index} ---\n{out}")
    return "\n".join(rows)


def handle_edit_notebook(filepath: str, cell, content: str = "", mode: str = "replace",
                         cell_type: str = "") -> str:
    filepath, complaint = tools._as_path(filepath)
    if complaint:
        return complaint
    notebook, complaint = _load(filepath)
    if complaint:
        return complaint
    cells = notebook["cells"]
    mode = (mode or "replace").strip().lower()
    if mode not in ("replace", "insert", "delete"):
        return f"{config.TOOL_ERROR_PREFIX} mode is replace, insert or delete, not {mode!r}."
    try:
        index = int(cell)
    except (TypeError, ValueError):
        return f"{config.TOOL_ERROR_PREFIX} cell is a cell number from read_notebook, counting from 0."
    highest = len(cells) if mode == "insert" else len(cells) - 1
    if not 0 <= index <= highest:
        return (f"{config.TOOL_ERROR_PREFIX} {filepath} has {len(cells)} cells, so there "
                f"is no cell {index} to {mode}" + (" at" if mode == "insert" else "") + ".")
    kind = (cell_type or "").strip().lower()
    if kind and kind not in ("code", "markdown", "raw"):
        return f"{config.TOOL_ERROR_PREFIX} cell_type is code, markdown or raw, not {kind!r}."
    content = tools._as_text(content)
    if mode != "delete" and not content.strip() and (mode == "insert" or _source(cells[index]).strip()):
        # As with write_file: a call with no body lost it on the way; replacing
        # a cell with nothing would quietly throw the cell away.
        return (f"{config.TOOL_ERROR_PREFIX} The call carried no content, so cell {index} was "
                "left as it is. Send it again with the cell's new source; to remove the cell, "
                "use mode delete.")

    before = _source(cells[index]) if mode != "insert" else ""
    after = "" if mode == "delete" else content
    details = [("path", filepath), ("cell", f"{index} ({mode})")]
    text, partly = tools._approve_change("Edit Notebook", f"{filepath} cell {index}",
                                         before, after, details,
                                         rule=f"edit_notebook({filepath})")
    if text is None:
        return partly or "[System] User denied the notebook edit."

    if mode == "delete":
        del cells[index]
    elif mode == "insert":
        new = {"cell_type": kind or "code", "metadata": {}, "source": _as_lines(text)}
        version = (notebook.get("nbformat"), notebook.get("nbformat_minor", 0))
        if all(isinstance(v, int) for v in version) and version >= (4, 5):
            # From nbformat 4.5 every cell has an id, unique in the notebook.
            taken = {c.get("id") for c in cells}
            new["id"] = next(i for i in iter(lambda: secrets.token_hex(4), None) if i not in taken)
        if new["cell_type"] == "code":
            new.update(outputs=[], execution_count=None)
        cells.insert(index, new)
    else:
        target = cells[index]
        target["source"] = _as_lines(text)
        if kind and kind != target.get("cell_type"):
            target["cell_type"] = kind
        if target.get("cell_type") == "code":
            # Outputs of the old source would describe code that is gone.
            target["outputs"], target["execution_count"] = [], None
        else:
            target.pop("outputs", None)
            target.pop("execution_count", None)
    body = json.dumps(notebook, indent=1, ensure_ascii=False) + "\n"
    problem = tools._write_file(filepath, body, tools._existing_newline(filepath),
                                tools._existing_encoding(filepath))
    if problem:
        return problem
    done = {"replace": "replaced", "insert": "inserted", "delete": "deleted"}[mode]
    result = f"[Success] Cell {index} {done} in {filepath} ({len(cells)} cells now)."
    return f"{result}\n{partly}" if partly else result
