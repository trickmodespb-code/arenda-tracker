"""Read the visible columns of the copy-center directory."""

import base64
import json
import re
import time
from datetime import datetime, timezone

from payments_github import BRANCH, GitHubQueue, encoded


SOURCE_URL = "https://sheets.googleapis.com/v4/spreadsheets/1DfGN1auaSAKa-nRyc-borG93r7_UxMKhLXkRgFuWKiU"
MAP_HEADER = re.compile(r"\b(карта|карты|карте|карту|геолокация|координаты|map|maps)\b", re.IGNORECASE)
MAP_URL = re.compile(
    r"https?://(?:(?:www\.)?(?:yandex\.[^/\s]+/(?:maps|mapconstructor)|maps\.google\.[^/\s]+|"
    r"google\.[^/\s]+/maps|2gis\.[^/\s]+)|maps\.app\.goo\.gl)(?:[/?.#]|$)",
    re.IGNORECASE,
)


def column(blocks, start_column):
    for block in blocks:
        if any(item.get("gridRange", {}).get("startColumnIndex") == start_column for item in block["dataFilters"]):
            return block["valueRange"].get("values", [])
    return []


def build_directory(left, right):
    def row_at(rows, index):
        return rows[index] if index < len(rows) else []

    def cell(row, index):
        value = str(row[index] or "").strip() if index < len(row) else ""
        return "" if MAP_URL.match(value) else value

    source = [cell(row_at(left, 0), 0), *(cell(row_at(right, 0), i) for i in range(len(row_at(right, 0))))]
    fields = {heading.casefold(): index for index, heading in enumerate(source)}
    if "кц" not in fields or "номер" not in fields:
        raise ValueError("Directory headings changed")
    selected = [index for index, heading in enumerate(source) if heading and not MAP_HEADER.search(heading)]
    headers = [source[index] for index in selected]
    centers = []
    codes = set()
    for index in range(1, max(len(left), len(right))):
        row = [cell(row_at(left, index), 0), *row_at(right, index)]
        name = cell(row, fields["кц"])
        if not name or name.casefold() == "кц":
            continue
        code = cell(row, fields["номер"])
        if not re.fullmatch(r"[0-9]{1,20}", code):
            code = ""
        if code in codes:
            raise ValueError("Duplicate copy-center number")
        if code:
            codes.add(code)
        centers.append({
            "name": name, "code": code,
            "short": cell(row, fields.get("сокращ", len(row))),
            "ip": cell(row, fields.get("ип", len(row))),
            "address": cell(row, fields.get("адрес", len(row))),
            "values": [cell(row, column) for column in selected],
        })
    return {"headers": headers, "rows": centers, "updatedAt": datetime.now(timezone.utc).isoformat()}


def read_directory(session):
    response = session.post(
        SOURCE_URL + "/values:batchGetByDataFilter", json={
            "dataFilters": [
                {"gridRange": {"sheetId": 0, "startColumnIndex": 6, "endColumnIndex": 7}},
                {"gridRange": {"sheetId": 0, "startColumnIndex": 8}},
            ],
            "valueRenderOption": "FORMATTED_VALUE",
        }, timeout=22, allow_redirects=False,
    )
    response.raise_for_status()
    blocks = response.json()["valueRanges"]
    return build_directory(column(blocks, 6), column(blocks, 8))


def publish_directory(github, data):
    path = "/contents/kc-directory.json"
    current = github.request("GET", path, params={"ref": BRANCH}, missing=True)
    payload = {"branch": BRANCH, "message": "Update copy-center directory from Google Sheets"}
    if current:
        previous = json.loads(base64.b64decode(current["content"]))
        if all(previous.get(key) == data[key] for key in ("headers", "rows")):
            return False
        payload["sha"] = current["sha"]
    if github.request("GET", "")["private"] is not True:
        raise RuntimeError("The directory repository must remain private.")
    payload["content"] = encoded(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    github.request("PUT", path, json=payload)
    return True


def serve_directory(google_session):
    github = None
    while True:
        try:
            reconnecting = github is None
            if github is None:
                github = GitHubQueue()
            with google_session() as session:
                directory = read_directory(session)
            if publish_directory(github, directory):
                print("Справочник КЦ обновлён из Google Таблицы.", flush=True)
            elif reconnecting:
                print("Справочник КЦ подключён к Google Таблице.", flush=True)
        except Exception as exc:
            print(f"Справочник КЦ не обновлён: {type(exc).__name__}.", flush=True)
            github = None
        time.sleep(120)
