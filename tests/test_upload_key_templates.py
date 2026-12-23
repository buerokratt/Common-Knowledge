"""An uploaded file's storage key is the same at every step of the upload flow.

The key is built, saved and looked up through several DataMapper templates. A
plain ``{{ }}`` HTML-escapes its value each time, so a name such as ``R&D.pdf``
got a different key at each step. These tests chain the real templates in the
order the Ruuter flows call them.

``render`` covers only the Handlebars syntax these templates use, with
Handlebars' own escaping; anything else raises.
"""

import json
import re
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parents[1] / "DSL" / "DMapper" / "ckb" / "hbs"
FILE_ID = "11111111-1111-1111-1111-111111111111"
PREFIX = f"uploads/scrapped-data/agency/source/{FILE_ID}/"

# Handlebars' escapeExpression table
HTML_ESCAPES = str.maketrans(
    {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#x27;",
        "`": "&#x60;",
        "=": "&#x3D;",
    }
)
TAG = re.compile(r"(\{\{\{.*?\}\}\}|\{\{.*?\}\})", re.DOTALL)

FILE_NAMES = [
    "plain.pdf",
    "R&D.pdf",
    "R&amp;D.pdf",
    "it's.pdf",
    "a=b.pdf",
    'say "hi".pdf',
    "<draft>`1`.pdf",
    "aruanne õ.pdf",
]


def _lookup(path: str, stack: list, data: dict) -> object:
    if path == "@last" or path == "@index":
        return data[path]
    if path.startswith("@root"):
        value, path = stack[0], path.removeprefix("@root").lstrip(".")
    else:
        depth = 0
        while path.startswith("../"):
            depth, path = depth + 1, path[3:]
        value, path = stack[-1 - depth], path.removeprefix("this").lstrip(".")
    for key in filter(None, path.split(".")):
        # Handlebars prints a missing field as an empty string
        value = value.get(key, "")
    return value


def _evaluate(expression: str, stack: list, data: dict) -> object:
    words = expression.split()
    if words[0] == "getUuid":
        return FILE_ID
    if words[0] == "escapeQuotes":
        return str(_lookup(words[1], stack, data)).replace('"', '\\"')
    if words[0] == "lookup":
        items, index = (_lookup(word, stack, data) for word in words[1:])
        assert isinstance(items, list)
        assert isinstance(index, int)
        return items[index]
    if len(words) != 1:
        raise NotImplementedError(expression)
    return _lookup(words[0], stack, data)


def _render(tokens: list[str], stack: list, data: dict) -> str:
    output = ""
    position = 0
    while position < len(tokens):
        token = tokens[position]
        position += 1
        if not token.startswith("{{"):
            output += token
        elif token.startswith("{{#"):
            start, depth = position, 1
            while depth:
                depth += tokens[position].startswith("{{#")
                depth -= tokens[position].startswith("{{/")
                position += 1
            body = tokens[start : position - 1]
            block, _, argument = token[3:-2].partition(" ")
            value = _evaluate(argument.strip("()"), stack, data)
            if block == "each":
                assert isinstance(value, list)
                for index, item in enumerate(value):
                    loop = {"@index": index, "@last": index == len(value) - 1}
                    output += _render(body, [*stack, item], loop)
            elif block == "with":
                output += _render(body, [*stack, value], data)
            elif block in ("if", "unless"):
                if bool(value) == (block == "if"):
                    output += _render(body, stack, data)
            else:
                raise NotImplementedError(token)
        elif token.startswith("{{{"):
            output += str(_evaluate(token[3:-3], stack, data))
        else:
            value = str(_evaluate(token[2:-2], stack, data))
            output += value.translate(HTML_ESCAPES)
    return output


def render(template: str, context: dict) -> list | dict:
    source = (TEMPLATES / f"{template}.handlebars").read_text(encoding="utf-8")
    return json.loads(_render(TAG.split(source), [context], {}))


@pytest.mark.parametrize("name", FILE_NAMES)
def test_storage_key_is_the_same_at_every_step(name: str) -> None:
    # The upload-URL flows
    ids = render(
        "generate_source_file_ids",
        {"files": [{"name": name, "contentType": "application/pdf", "size": 5}]},
    )
    paths = render(
        "generate_source_file_paths",
        {"agencyId": "agency", "sourceId": "source", "files": ids},
    )
    assert isinstance(paths, dict)
    uploaded_key = paths["files"][0]["path"]
    signed = {"path": uploaded_key, "upload_url": "url", "expires_at": "later"}
    merged = render(
        "merge_upload_urls_with_metadata",
        {"upload_urls": [signed], "file_metadata": paths["file_metadata"]},
    )[0]

    # add-uploaded-files, called by the GUI with the merged values
    registered = render(
        "enrich_files_with_uploaded_by",
        {
            "agency_id": "agency",
            "source_id": "source",
            "uploaded_by": "user",
            "files": [
                {
                    "base_id": merged["sourceFileId"],
                    "file_name": merged["fileName"],
                    "subsector": "sector",
                    "file_size": 5,
                }
            ],
        },
    )[0]
    saved_key = registered["original_data_url"]
    download_keys = render(
        "map_paths_for_source_file",
        {"source_files": [{"originalDataUrl": saved_key}]},
    )

    assert uploaded_key == PREFIX + name
    assert merged["path"] == uploaded_key
    assert saved_key == uploaded_key
    assert download_keys == [uploaded_key]
    assert registered["file_name"] == name


def test_duplicate_check_gets_the_names_as_saved() -> None:
    files = [{"name": name} for name in FILE_NAMES]
    assert render("extract_file_names", {"files": files}) == FILE_NAMES
