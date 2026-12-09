"""A file that is not UTF-8 is read, edited and written back as what it is.

Korean source and notes saved by older Windows editors are CP949, and read as
UTF-8 they were "Cannot read file" and nothing else - the model could not even
look at them. Reading them is half of it: an edit that wrote such a file back
as UTF-8 would change every Korean line in it, and the user's editor would show
mojibake. What is checked: a CP949 file reads under the same anchors its text
has, says what it is, is edited and replaced in CP949, a character CP949 cannot
hold is refused with nothing written, and a file that is neither is still
refused rather than read as noise.
"""
import atexit
import os
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="encoding-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="encoding-home-")

from aetheris import config          # noqa: E402
config.MCP_ENABLED = False
config.CHANNEL_ENABLED = False
config.GIT_AUTO_COMMIT = False
config.AUTO_ALLOW = True

from aetheris import tools           # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra and not ok else ''}")


def raw(path):
    with open(path, "rb") as handle:
        return handle.read()


folder = tempfile.mkdtemp(prefix="encoding-")
korean = "# 인사말\nprint('안녕하세요')\nprint('끝')\n"

print("--- a CP949 file ---")
path = os.path.join(folder, "hello.py")
with open(path, "wb") as handle:
    handle.write(korean.encode("cp949"))
shown = tools.handle_read_file(path)
check("is read, not refused", "안녕하세요" in shown and "[Error]" not in shown, shown)
check("under the anchors its text has",
      shown.split("\n")[1] == f"2:{tools._line_hash(korean.split(chr(10))[1])}|print('안녕하세요')",
      shown.split("\n")[1])
check("and says what it is", shown.rstrip().endswith("Edits keep it cp949.]"), shown[-80:])

anchor = shown.split("\n")[2].split("|")[0]
result = tools.handle_edit_file(path, "", f"{anchor}|print('잘 가요')")
check("an edit from those anchors lands", "[Error]" not in result, result)
check("and the file stays CP949",
      raw(path) == "# 인사말\nprint('안녕하세요')\nprint('잘 가요')\n".encode("cp949"),
      repr(raw(path)))

result = tools.handle_edit_file(path, "print('잘 가요')", "print('bye 👋')")
check("a character CP949 cannot hold is refused", "cp949" in result
      and "Nothing was written" in result, result)
check("with nothing written", b"bye" not in raw(path))

tools.handle_write_file(path, "# 새 파일\nprint('다시')\n")
check("write_file over it keeps it CP949 too",
      raw(path) == "# 새 파일\nprint('다시')\n".encode("cp949"), repr(raw(path)))

print("\n--- CRLF and UTF-8 are as they were ---")
crlf = os.path.join(folder, "crlf.txt")
with open(crlf, "wb") as handle:
    handle.write("하나\r\n둘\r\n".encode("cp949"))
shown = tools.handle_read_file(crlf)
check("CRLF reads as lines, like any other file", shown.split("\n")[1].endswith("|둘"), shown)
anchor = shown.split("\n")[1].split("|")[0]
tools.handle_edit_file(crlf, "", f"{anchor}|셋")
check("and is written back CRLF and CP949", raw(crlf) == "하나\r\n셋\r\n".encode("cp949"),
      repr(raw(crlf)))

utf8 = os.path.join(folder, "utf8.py")
with open(utf8, "wb") as handle:
    handle.write(korean.encode("utf-8"))
shown = tools.handle_read_file(utf8)
check("a UTF-8 file says nothing about its encoding", "UTF-8" not in shown, shown)
tools.handle_edit_file(utf8, "print('끝')", "print('👋')")
check("and takes any character", raw(utf8).endswith("print('👋')\n".encode("utf-8")),
      repr(raw(utf8)))
new = os.path.join(folder, "new.py")
tools.handle_write_file(new, "print('새로')\n")
check("a new file is UTF-8", raw(new) == "print('새로')\n".encode("utf-8"), repr(raw(new)))

print("\n--- line endings follow most of the file, not one line ---")
mostly_lf = os.path.join(folder, "run.sh")
with open(mostly_lf, "wb") as handle:
    handle.write(b"#!/bin/sh\r\necho one\necho two\necho three\n")
tools.handle_edit_file(mostly_lf, "echo two", "echo 2")
check("one CRLF line does not turn an LF file into CRLF, and only the edited line changes",
      raw(mostly_lf) == b"#!/bin/sh\r\necho one\necho 2\necho three\n", repr(raw(mostly_lf)))
mixed = os.path.join(folder, "mixed.txt")
with open(mixed, "wb") as handle:
    handle.write(b"a\r\nb\r\nc\nd\r\n")
tools.handle_edit_file(mixed, "b", "B\nnew")
check("in a mixed file every untouched line keeps its own ending",
      raw(mixed) == b"a\r\nB\r\nnew\r\nc\nd\r\n", repr(raw(mixed)))

windows = os.path.join(folder, "win.txt")
with open(windows, "wb") as handle:
    handle.write(b"a\r\nb\r\nc\r\n")
result = tools.handle_edit_file(windows, "a\r\nb", "x\r\ny")
check("old text copied with CRLF still matches", "[Error]" not in result, result[:120])
check("and CRLF in the new text adds no stray CR", raw(windows) == b"x\r\ny\r\nc\r\n",
      repr(raw(windows)))
tools.handle_write_file(windows, "p\r\nq\r\n")
check("nor does CRLF in a whole-file write", raw(windows) == b"p\r\nq\r\n", repr(raw(windows)))

print("\n--- an empty file may be created, an existing one is not emptied ---")
init = os.path.join(folder, "__init__.py")
result = tools.handle_write_file(init, "")
check("a new empty file is written, and the result says it is empty",
      os.path.isfile(init) and raw(init) == b"" and "Empty file" in result, result)
result = tools.handle_write_file(new, "")
check("an empty body over a file with content is refused",
      "[Error]" in result and raw(new) == "print('새로')\n".encode("utf-8"), result[:120])

print("\n--- copy_file says when it replaces a file ---")
shown_details = []
real_prompt = tools._approval_prompt
tools._approval_prompt = lambda label, details, **_: shown_details.append(details) or True
try:
    tools.handle_copy_file(new, init)
    tools.handle_copy_file(new, os.path.join(folder, "fresh-copy.py"))
finally:
    tools._approval_prompt = real_prompt
check("the prompt names the file it replaces",
      any(label == "replaces" and init in value for label, value in shown_details[0]),
      shown_details[0])
check("and says nothing of the kind for a new name",
      all(label != "replaces" for label, _ in shown_details[1]), shown_details[1])

print("\n--- a path under the wrong key is refused before any prompt ---")
asked = []
tools._approval_prompt = lambda label, details, **_: asked.append(details) or True
try:
    for tool in ("write_file", "delete_file"):
        result = tools.dispatch_tool(tool, {"path": os.path.join(folder, "elsewhere.txt"),
                                            "content": "x"})
        check(f"{tool} with no filepath says so", "No 'filepath' was given" in result,
              result[:120])
    result = tools.dispatch_tool("copy_file", {"src": new, "dst": "  "})
    check("a blank destination too", "No 'dst' was given" in result, result[:120])
finally:
    tools._approval_prompt = real_prompt
check("and nobody was asked to approve writing to no file", asked == [], asked)

print("\n--- neither ---")
noise = os.path.join(folder, "noise.bin.txt")
with open(noise, "wb") as handle:
    handle.write(b"\xff\xfe\x00\xff abc \x80\x80\x80")
shown = tools.handle_read_file(noise)
check("a file that is neither is still refused", shown.startswith("[Error] Cannot read file"),
      shown[:120])

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("encoding checks passed")
