"""screen.html sends long text as <=100-code-point chunks (the input route's cap)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = (Path(__file__).resolve().parent.parent / "gateway/static/screen.html").read_text()


def test_no_hard_100_char_truncation():
    assert "slice(0, 100)" not in HTML


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_text_chunks():
    fn = re.search(r"function textChunks\(s\) \{.*?\n\}\n", HTML, re.S).group(0)
    text = "a\nb" + "x" * 250 + "😀" * 3
    js = fn + f"process.stdout.write(JSON.stringify(textChunks({json.dumps(text)})));"
    chunks = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert "".join(chunks) == text.replace("\n", " ")
    assert [len(c) for c in chunks] == [100, 100, 56]  # Python len = code points, the route's unit
