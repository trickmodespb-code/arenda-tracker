"""Local connection between read-only 1C and the sublease payment sheet."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


SHEET_ID = 560141849
SPREADSHEET_ID = "1Cn2XmYdFG3t5jDuAHs_z8_GVVE8AJKQnt81RBd2kbu8"
SHEETS_URL = f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
FIRST_DAY = date(2026, 9, 1)
LAST_DAY = date(2026, 9, 30)
SHEETS_EPOCH = date(1899, 12, 30)
HOST = "127.0.0.1:8765"
LOCAL_CREDENTIALS = Path.home() / ".oq" / "arenda-payments-google.json"
INN = re.compile(r"(?:[0-9]{10}|[0-9]{12})")
BANK_INN = re.compile(r"TXID([0-9]{12}|[0-9]{10})(?:/[0-9]{9})?", re.I)
RENT = re.compile(r"аренд|(?<!\w)АП(?!\w)", re.I)


class PaymentError(Exception):
    pass


@dataclass(frozen=True)
class SheetRow:
    number: int
    tenant: str
    inn: str
    amount: dict
    paid_on: dict


@dataclass(frozen=True)
class Receipt:
    amount: Decimal
    paid_on: date
    purpose: str
    rent: bool

    def as_json(self):
        return {
            "amount": float(self.amount),
            "date": self.paid_on.isoformat(),
            "purpose": self.purpose,
        }


def normalize_inn(value):
    text = "".join(str(value or "").split())
    return text if INN.fullmatch(text) else ""


def payer_inn(document):
    inns = set()
    for item in document.get("РеквизитыКонтрагента") or []:
        kind = item.get("Реквизит")
        value = str(item.get("Значение") or "").strip()
        if kind == "ИНН":
            inn = normalize_inn(value)
        elif kind == "Идентификатор":
            match = BANK_INN.fullmatch(value)
            inn = match[1] if match else ""
        else:
            continue
        if inn:
            inns.add(inn)
    return next(iter(inns)) if len(inns) == 1 else ""


def read_receipts(inns, start, end):
    library = Path.home() / ".codex" / "skills" / "onec-odata" / "scripts"
    if not (library / "onec_read.py").is_file():
        raise PaymentError("На этом компьютере не найден модуль чтения 1С OData.")
    if str(library) not in sys.path:
        sys.path.insert(0, str(library))
    import onec_read

    receipts = defaultdict(list)
    seen = set()
    env = onec_read.load_env(onec_read.ENV_PATH)
    while start <= end:
        stop = min(end, start + timedelta(days=2))
        args = argparse.Namespace(
            database="production", table="ПоступлениеНаРасчетныйСчет",
            date_from=start, date_to=stop, organization=None, rows=True,
        )
        try:
            documents = onec_read.table_query(env, args)["rows"]
        except Exception as exc:
            raise PaymentError(
                f"Рабочая 1С не вернула поступления за {start:%d.%m.%Y}–{stop:%d.%m.%Y}. "
                "Проверьте подключение к 1С и повторите проверку."
            ) from exc
        for document in documents:
            if (
                document.get("Проведен") is not True
                or document.get("ПометкаУдаления") is not False
                or document.get("ВидОперации") != "Оплата от покупателя"
            ):
                continue
            inn = payer_inn(document)
            if inn not in inns:
                continue
            try:
                paid_on = date.fromisoformat(str(document["Дата"])[:10])
                amount = Decimal(str(document["СуммаДокумента"]))
            except (KeyError, ValueError, InvalidOperation) as exc:
                raise PaymentError("В поступлении 1С не удалось прочитать дату или сумму.") from exc
            if not start <= paid_on <= stop or not amount.is_finite() or amount <= 0:
                continue
            # The 1C export displays document references as text, so scope by organization.
            key = (document["Ссылка"], document["Организация"])
            if key in seen:
                continue
            seen.add(key)
            purpose = str(document.get("НазначениеПлатежа") or "")
            contract = str(document.get("ДоговорКонтрагента") or "")
            receipts[inn].append(Receipt(amount, paid_on, purpose, bool(RENT.search(purpose + " " + contract))))
        start = stop + timedelta(days=1)
    return receipts


def sheet_request(session, method, payload, fields=None):
    response = session.post(
        SHEETS_URL + ":" + method, json=payload, params={"fields": fields} if fields else None,
        timeout=45, allow_redirects=False,
    )
    if response.status_code == 403:
        raise PaymentError("Google Таблицы отказали в доступе. Для записи нужен доступ редактора к целевой таблице.")
    if response.status_code != 200:
        raise PaymentError(f"Google Таблицы вернули ошибку HTTP {response.status_code}.")
    return response.json()


def google_session():
    try:
        import google.auth
        from google.auth.exceptions import DefaultCredentialsError
        from google.auth.transport.requests import AuthorizedSession
    except ImportError as exc:
        raise PaymentError("Установите библиотеку google-auth по инструкции в README.") from exc
    try:
        if "GOOGLE_APPLICATION_CREDENTIALS" not in os.environ and LOCAL_CREDENTIALS.is_file():
            credentials, _ = google.auth.load_credentials_from_file(LOCAL_CREDENTIALS, scopes=[SHEETS_SCOPE])
        else:
            credentials, _ = google.auth.default(scopes=[SHEETS_SCOPE])
    except DefaultCredentialsError as exc:
        raise PaymentError("Укажите учётные данные Google с доступом к таблице в GOOGLE_APPLICATION_CREDENTIALS.") from exc
    return AuthorizedSession(credentials)


def cell_at(row, column):
    values = row.get("values", [])
    return values[column] if column < len(values) else {}


def cell_text(row, column):
    return cell_at(row, column).get("formattedValue", "")


def cell_value(row, column):
    cell = cell_at(row, column)
    return cell.get("userEnteredValue") or cell.get("effectiveValue", {})


def sheet_inn(row):
    value = cell_at(row, 1).get("effectiveValue", {})
    return normalize_inn(cell_text(row, 1)) or normalize_inn(value.get("numberValue"))


def read_sheet(session):
    result = sheet_request(session, "getByDataFilter", {
        "dataFilters": [{"gridRange": {
            "sheetId": SHEET_ID, "startColumnIndex": 14, "endColumnIndex": 20,
        }}],
    }, fields="sheets(properties(sheetId),data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue,formattedValue))))")
    sheets = [sheet for sheet in result.get("sheets", []) if sheet["properties"]["sheetId"] == SHEET_ID]
    if len(sheets) != 1 or len(sheets[0].get("data", [])) != 1:
        raise PaymentError("Лист «сентябрь 2026» не найден.")
    data = sheets[0]["data"][0]
    row_data = data.get("rowData", [])
    if not row_data or data.get("startRow", 0) != 0 or data.get("startColumn") != 14:
        raise PaymentError("Google Таблицы не вернули столбцы O–T.")
    header = row_data[0]
    expected = [(1, "инн"), (4, "сентябрь"), (5, "дата поступления дс")]
    if any(" ".join(cell_text(header, col).split()).lower() != title for col, title in expected):
        raise PaymentError("Заголовки P, S или T изменились. Проверьте структуру листа.")
    return [
        SheetRow(
            number, cell_text(row, 0), sheet_inn(row),
            cell_value(row, 4), cell_value(row, 5),
        )
        for number, row in enumerate(row_data[1:], 2)
        if cell_text(row, 0) or cell_text(row, 1)
    ]


def prepare_rows(rows, receipts):
    counts = Counter(row.inn for row in rows if row.inn)
    preview = []
    choices = {}
    for row in rows:
        payments = sorted(receipts.get(row.inn, ()), key=lambda item: item.paid_on)
        rent_payments = [payment for payment in payments if payment.rent]
        selected = None
        if row.amount and row.paid_on:
            status = "Заполнено"
        elif row.amount or row.paid_on:
            status = "Заполнена только сумма или дата"
        elif not row.inn:
            status = "Нет ИНН в P"
        elif counts[row.inn] != 1:
            status = "ИНН встречается в нескольких строках"
        elif not payments:
            status = "Поступления не найдены"
        else:
            choices[row.number] = payments
            if len(rent_payments) == 1:
                status = "Найдена оплата аренды"
                selected = payments.index(rent_payments[0])
            elif rent_payments:
                status = "Найдено несколько оплат аренды"
            else:
                status = "Проверьте назначение поступления"
        preview.append({
            "row": row.number, "tenant": row.tenant, "status": status, "selected": selected,
            "payments": [payment.as_json() for payment in choices.get(row.number, ())],
        })
    return preview, choices


def write_payments(session, selected):
    requests = []
    for row_number, receipt in sorted(selected.items()):
        requests.extend([
            {"updateCells": {
                "start": {"sheetId": SHEET_ID, "rowIndex": row_number - 1, "columnIndex": 18},
                "rows": [{"values": [
                    {"userEnteredValue": {"numberValue": float(receipt.amount)}},
                    {"userEnteredValue": {"numberValue": (receipt.paid_on - SHEETS_EPOCH).days}},
                ]}],
                "fields": "userEnteredValue",
            }},
            {"repeatCell": {
                "range": {
                    "sheetId": SHEET_ID, "startRowIndex": row_number - 1, "endRowIndex": row_number,
                    "startColumnIndex": 19, "endColumnIndex": 20,
                },
                "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "dd.mm.yyyy"}}},
                "fields": "userEnteredFormat.numberFormat",
            }},
        ])
    sheet_request(session, "batchUpdate", {"requests": requests})


class PaymentsHandler(BaseHTTPRequestHandler):
    def reply(self, status, body, content_type="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def reply_json(self, status, data):
        self.reply(status, json.dumps(data, ensure_ascii=False).encode())

    def do_GET(self):
        if self.headers.get("Host") != HOST:
            return self.reply_json(403, {"error": "Недопустимый адрес."})
        if self.path == "/":
            page = Path(__file__).with_name("payments.html").read_text(encoding="utf-8")
            page = page.replace("{{TOKEN}}", self.server.token)
            return self.reply(200, page.encode(), "text/html; charset=utf-8")
        if self.path == "/payments.js":
            script = Path(__file__).with_name("payments.js").read_bytes()
            return self.reply(200, script, "text/javascript; charset=utf-8")
        self.reply_json(404, {"error": "Страница не найдена."})

    def do_POST(self):
        if (
            self.headers.get("Host") != HOST
            or self.headers.get("Origin") != f"http://{HOST}"
            or not secrets.compare_digest(self.headers.get("X-Payments-Token", ""), self.server.token)
        ):
            return self.reply_json(403, {"error": "Обновите страницу проверки оплат."})
        if self.path not in {"/preview", "/save"}:
            return self.reply_json(404, {"error": "Операция не найдена."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65_536:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
            result = self.preview(body) if self.path == "/preview" else self.save(body)
            self.reply_json(200, result)
        except (KeyError, TypeError, ValueError):
            self.reply_json(400, {"error": "Проверьте период или выбранные оплаты."})
        except PaymentError as exc:
            self.reply_json(409, {"error": str(exc)})
        except Exception as exc:
            print(f"Сбой {self.path}: {type(exc).__name__}", file=sys.stderr)
            self.reply_json(502, {"error": "Проверьте соединение с Google Таблицами и состояние записей перед повтором."})

    def preview(self, body):
        start = date.fromisoformat(body["start"])
        end = date.fromisoformat(body["end"])
        if not FIRST_DAY <= start <= end <= LAST_DAY:
            raise PaymentError("Выберите даты в пределах сентября 2026.")
        self.server.plan = None
        with google_session() as session:
            rows = read_sheet(session)
        counts = Counter(row.inn for row in rows if row.inn)
        inns = {row.inn for row in rows if counts[row.inn] == 1 and not row.amount and not row.paid_on}
        receipts = read_receipts(inns, start, end) if inns else {}
        preview, choices = prepare_rows(rows, receipts)
        plan_id = secrets.token_urlsafe(24)
        self.server.plan = (plan_id, rows, choices)
        return {"plan": plan_id, "rows": preview}

    def save(self, body):
        plan = self.server.plan
        if not plan or body["plan"] != plan[0]:
            raise PaymentError("Результат проверки устарел. Проверьте оплату ещё раз.")
        _, original_rows, choices = plan
        selected = {}
        if not isinstance(body["rows"], dict):
            raise ValueError
        for row, index in body["rows"].items():
            number = int(row)
            if type(index) is not int or number not in choices or not 0 <= index < len(choices[number]):
                raise ValueError
            selected[number] = choices[number][index]
        if not selected:
            raise PaymentError("Выберите хотя бы одно поступление.")
        with google_session() as session:
            if read_sheet(session) != original_rows:
                raise PaymentError("Таблица изменилась после проверки. Проверьте оплату ещё раз.")
            self.server.plan = None
            write_payments(session, selected)
            saved_rows = {row.number: row for row in read_sheet(session)}
            original = {row.number: row for row in original_rows}
            for number, receipt in selected.items():
                row = saved_rows.get(number)
                if (
                    row is None or row.inn != original[number].inn
                    or row.amount.get("numberValue") != float(receipt.amount)
                    or row.paid_on.get("numberValue") != (receipt.paid_on - SHEETS_EPOCH).days
                ):
                    raise PaymentError("Google не подтвердил все значения S и T. Сверьте таблицу перед повтором.")
        return {"updated": len(selected)}


def main():
    with HTTPServer(("127.0.0.1", 8765), PaymentsHandler) as server:
        server.token = secrets.token_urlsafe(32)
        server.plan = None
        print(f"Проверка оплаты доступна на http://{HOST}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
