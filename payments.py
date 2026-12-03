"""Reconcile read-only 1C bank receipts with the sublease payment sheet."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import socketserver
import sys
from calendar import monthrange
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from urllib.parse import urlsplit


SPREADSHEET_ID = "1Cn2XmYdFG3t5jDuAHs_z8_GVVE8AJKQnt81RBd2kbu8"
SHEETS_URL = f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
MOSCOW = timezone(timedelta(hours=3))
FIRST_CHECK_DATE = date(2026, 11, 1)
MONTH_NAMES = (
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
)
MONTH_TITLE = re.compile(rf"({'|'.join(MONTH_NAMES)}) ([0-9]{{4}})(?: г\.?)?")
SHEETS_EPOCH = date(1899, 12, 30)
HOST = "127.0.0.1:8765"
LOCAL_ORIGIN = f"http://{HOST}"
PLAN_LIFETIME = 30 * 60
LOCAL_CREDENTIALS = Path.home() / ".oq" / "arenda-payments-google.json"
LOCAL_GITHUB_SETTINGS = Path.home() / ".oq" / "arenda-payments-github.json"
INN = re.compile(r"(?:[0-9]{10}|[0-9]{12})")
BANK_INN = re.compile(r"TXID([0-9]{12}|[0-9]{10})(?:/[0-9]{9})?", re.I)
RENT = re.compile(r"аренд|(?<!\w)АП(?!\w)", re.I)


class PaymentError(Exception):
    pass


class SheetLayoutError(PaymentError):
    pass


class PaymentBusyError(PaymentError):
    pass


@dataclass(frozen=True)
class MonthTab:
    month: date
    sheet_id: int
    title: str


@dataclass(frozen=True)
class SheetRow:
    number: int
    tenant: str
    inn: str
    amount: dict
    paid_on: dict
    amount_text: str = ""
    dates_text: str = ""

    @property
    def filled(self):
        return bool(self.amount or self.paid_on)

    @property
    def has_formula(self):
        return "formulaValue" in self.amount or "formulaValue" in self.paid_on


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


@dataclass(frozen=True)
class PaymentTotal:
    amount: Decimal
    dates: tuple[date, ...]

    @classmethod
    def from_receipts(cls, receipts):
        return cls(sum(receipt.amount for receipt in receipts),
                   tuple(sorted(receipt.paid_on for receipt in receipts)))

    def values(self):
        amount = {"numberValue": float(self.amount)}
        if len(self.dates) == 1:
            return amount, {"numberValue": (self.dates[0] - SHEETS_EPOCH).days}
        return amount, {"stringValue": "\n".join(f"{day:%d.%m.%Y}" for day in self.dates)}

    def matches(self, row):
        amount, dates = self.values()
        return row.amount == amount and row.paid_on == dates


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
    library = Path(__file__).resolve().parent
    if not (library / "onec_read.py").is_file():
        library = Path.home() / ".codex" / "skills" / "onec-odata" / "scripts"
        if not (library / "onec_read.py").is_file():
            raise PaymentError("Не найден модуль чтения 1С OData.")
    if str(library) not in sys.path:
        sys.path.insert(0, str(library))
    import onec_read

    receipts = defaultdict(list)
    seen = set()
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    env_path = Path(credentials) / "onec.env" if credentials else onec_read.ENV_PATH
    env = onec_read.load_env(env_path)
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


def sheet_response(response):
    if response.status_code == 403:
        raise PaymentError("Google Таблицы отказали в доступе. Для записи нужен доступ редактора к целевой таблице.")
    if response.status_code != 200:
        raise PaymentError(f"Google Таблицы вернули ошибку HTTP {response.status_code}.")
    return response.json()


def sheet_request(session, method, payload, fields=None):
    response = session.post(
        SHEETS_URL + ":" + method, json=payload, params={"fields": fields} if fields else None,
        timeout=45, allow_redirects=False,
    )
    return sheet_response(response)


def month_tabs(session):
    result = sheet_response(session.get(
        SHEETS_URL, params={"fields": "sheets(properties(sheetId,title,sheetType,hidden))"},
        timeout=45, allow_redirects=False,
    ))
    tabs = defaultdict(list)
    for sheet in result.get("sheets", []):
        properties = sheet["properties"]
        title = properties["title"]
        match = MONTH_TITLE.fullmatch(" ".join(title.casefold().split()))
        if match and int(match[2]) and properties.get("sheetType") == "GRID" and not properties.get("hidden"):
            month = date(int(match[2]), MONTH_NAMES.index(match[1]) + 1, 1)
            tabs[month].append(MonthTab(month, properties["sheetId"], title))
    return tabs


def google_session():
    try:
        import google.auth
        from google.auth.exceptions import DefaultCredentialsError
        from google.auth.transport.requests import AuthorizedSession
    except ImportError as exc:
        raise PaymentError("Установите библиотеку google-auth по инструкции в README.") from exc
    try:
        credentials_dir = os.environ.get("CREDENTIALS_DIRECTORY")
        if credentials_dir:
            credentials, _ = google.auth.load_credentials_from_file(
                Path(credentials_dir) / "google.json", scopes=[SHEETS_SCOPE],
            )
        elif "GOOGLE_APPLICATION_CREDENTIALS" not in os.environ and LOCAL_CREDENTIALS.is_file():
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


def read_sheet(session, tab):
    result = sheet_request(session, "getByDataFilter", {
        "dataFilters": [{"gridRange": {
            "sheetId": tab.sheet_id, "startColumnIndex": 14, "endColumnIndex": 20,
        }}],
    }, fields="sheets(properties(sheetId,title,hidden),data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue,formattedValue))))")
    sheets = [
        sheet for sheet in result.get("sheets", [])
        if sheet["properties"]["sheetId"] == tab.sheet_id
        and sheet["properties"]["title"] == tab.title
        and not sheet["properties"].get("hidden")
    ]
    if len(sheets) != 1 or len(sheets[0].get("data", [])) != 1:
        raise SheetLayoutError(f"Лист «{tab.title}» недоступен или переименован.")
    data = sheets[0]["data"][0]
    row_data = data.get("rowData", [])
    if not row_data or data.get("startRow", 0) != 0 or data.get("startColumn") != 14:
        raise SheetLayoutError(f"Лист «{tab.title}». Google Таблицы не вернули столбцы O–T.")
    header = row_data[0]
    inn, amount, paid_on = (" ".join(cell_text(header, col).casefold().split()) for col in (1, 4, 5))
    if (
        inn != "инн" or paid_on != "дата поступления дс"
        or amount not in (*MONTH_NAMES, "сумма поступления")
    ):
        raise SheetLayoutError(f"Лист «{tab.title}» пропущен. На нём другая структура столбцов P, S и T.")
    return [
        SheetRow(
            number, cell_text(row, 0), sheet_inn(row),
            cell_value(row, 4), cell_value(row, 5),
            cell_text(row, 4), cell_text(row, 5),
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
        minimum = 2 if row.filled else 1
        selected = []
        if row.has_formula:
            status = "Сумма или дата рассчитывается формулой"
        elif not row.inn:
            status = "Нет ИНН в P"
        elif counts[row.inn] != 1:
            status = "ИНН встречается в нескольких строках"
        elif len(payments) >= minimum:
            choices[row.number] = payments
            rent_indices = [index for index, payment in enumerate(payments) if payment.rent]
            if len(rent_indices) < minimum or (row.filled and len(rent_indices) != len(payments)):
                status = "Проверьте назначение поступлений"
            else:
                total = PaymentTotal.from_receipts([payments[index] for index in rent_indices])
                if total.matches(row):
                    status = "Оплаты уже учтены"
                else:
                    selected = rent_indices
                    status = "Найдено несколько оплат аренды" if len(selected) > 1 else "Найдена оплата аренды"
        elif row.amount and row.paid_on:
            status = "Заполнено"
        elif row.filled:
            status = "Заполнена только сумма или дата"
        else:
            status = "Поступления не найдены"
        preview.append({
            "row": row.number, "tenant": row.tenant, "status": status, "selected": selected, "minimum": minimum,
            "current": {"amount": row.amount_text, "dates": row.dates_text} if row.filled else None,
            "payments": [payment.as_json() for payment in choices.get(row.number, ())],
        })
    return preview, choices


def write_payments(session, selected):
    requests = []
    for (tab, row_number), total in selected.items():
        if any(day.replace(day=1) != tab.month for day in total.dates):
            raise PaymentError(f"Дата поступления не соответствует листу «{tab.title}».")
        amount, dates = total.values()
        if len(total.dates) == 1:
            date_format = {"numberFormat": {"type": "DATE", "pattern": "dd.mm.yyyy"}}
            format_fields = "userEnteredFormat.numberFormat"
        else:
            date_format = {"numberFormat": {"type": "TEXT"}, "wrapStrategy": "WRAP"}
            format_fields = "userEnteredFormat.numberFormat,userEnteredFormat.wrapStrategy"
        requests.extend([
            {"updateCells": {
                "start": {"sheetId": tab.sheet_id, "rowIndex": row_number - 1, "columnIndex": 18},
                "rows": [{"values": [
                    {"userEnteredValue": amount},
                    {"userEnteredValue": dates},
                ]}],
                "fields": "userEnteredValue",
            }},
            {"repeatCell": {
                "range": {
                    "sheetId": tab.sheet_id, "startRowIndex": row_number - 1, "endRowIndex": row_number,
                    "startColumnIndex": 19, "endColumnIndex": 20,
                },
                "cell": {"userEnteredFormat": date_format},
                "fields": format_fields,
            }},
        ])
    sheet_request(session, "batchUpdate", {"requests": requests})


class PaymentsHandler(BaseHTTPRequestHandler):
    def account(self):
        if self.headers.get_all("Host") != [self.server.host]:
            return None
        if not self.server.shared:
            return "local"
        users = self.headers.get_all("X-Remote-User-Id", [])
        if len(users) != 1 or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", users[0]):
            return None
        return users[0]

    def token(self, account):
        return hmac.new(self.server.secret, account.encode("ascii"), "sha256").hexdigest()

    def address_string(self):
        return "panel" if self.server.shared else super().address_string()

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
        account = self.account()
        if account is None:
            return self.reply_json(403, {"error": "Откройте проверку оплат через панель OQ."})
        if self.path == "/":
            page = Path(__file__).with_name("payments.html").read_text(encoding="utf-8")
            today = datetime.now(MOSCOW).date()
            page = (page.replace("{{TOKEN}}", self.token(account))
                    .replace("{{FIRST_CHECK_DATE}}", FIRST_CHECK_DATE.isoformat())
                    .replace("{{MONTH_START}}", max(FIRST_CHECK_DATE, today.replace(day=1)).isoformat())
                    .replace("{{TODAY}}", today.isoformat()))
            return self.reply(200, page.encode(), "text/html; charset=utf-8")
        if self.path == "/payments.js":
            script = Path(__file__).with_name("payments.js").read_bytes()
            return self.reply(200, script, "text/javascript; charset=utf-8")
        self.reply_json(404, {"error": "Страница не найдена."})

    def do_POST(self):
        account = self.account()
        tokens = self.headers.get_all("X-Payments-Token", [])
        if (
            account is None
            or self.headers.get_all("Origin") != [self.server.origin]
            or len(tokens) != 1 or not re.fullmatch(r"[0-9a-f]{64}", tokens[0])
            or not secrets.compare_digest(tokens[0], self.token(account))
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
            result = self.server.reconciliation.execute(self.path[1:], body, account, wait=False)
            self.reply_json(200, result)
        except (KeyError, TypeError, ValueError):
            self.reply_json(400, {"error": "Проверьте период или выбранные оплаты."})
        except PaymentBusyError as exc:
            self.reply_json(503, {"error": str(exc)})
        except PaymentError as exc:
            self.reply_json(409, {"error": str(exc)})
        except Exception as exc:
            print(f"Сбой {self.path}: {type(exc).__name__}", file=sys.stderr)
            self.reply_json(502, {"error": "Проверьте соединение с Google Таблицами и состояние записей перед повтором."})


class Reconciliation:
    def __init__(self):
        self.plans = {}
        self.lock = Lock()

    def execute(self, action, body, account, wait=True):
        if not self.lock.acquire(blocking=wait):
            raise PaymentBusyError("Сейчас выполняется другая проверка или запись. Повторите попытку после её завершения.")
        try:
            now = monotonic()
            self.plans = {owner: plan for owner, plan in self.plans.items() if plan[0] > now}
            if action == "preview":
                return self.preview(body, account)
            if action == "save":
                return self.save(body, account)
            raise ValueError
        finally:
            self.lock.release()

    def preview(self, body, account):
        start = date.fromisoformat(body["start"])
        end = date.fromisoformat(body["end"])
        today = datetime.now(MOSCOW).date()
        if start < FIRST_CHECK_DATE or end < FIRST_CHECK_DATE:
            raise PaymentError("Проверка доступна с 1 ноября 2026 года.")
        if not start <= end <= today:
            raise PaymentError("Выберите период, который заканчивается не позже сегодняшнего дня.")
        start = start.replace(day=1)
        end = min(today, end.replace(day=monthrange(end.year, end.month)[1]))
        self.plans.pop(account, None)
        snapshots = {}
        warnings = []
        with google_session() as session:
            tabs = month_tabs(session)
            month = start.replace(day=1)
            while month <= end:
                candidates = tabs.get(month, ())
                if len(candidates) != 1:
                    label = f"{MONTH_NAMES[month.month - 1]} {month.year}"
                    warnings.append(
                        f"Есть несколько листов с названием «{label}»." if candidates
                        else f"Лист «{label}» не найден."
                    )
                else:
                    tab = candidates[0]
                    try:
                        snapshots[tab] = read_sheet(session, tab)
                    except SheetLayoutError as exc:
                        warnings.append(str(exc))
                month += timedelta(days=monthrange(month.year, month.month)[1])
        preview, choices = [], {}
        for tab, rows in snapshots.items():
            counts = Counter(row.inn for row in rows if row.inn)
            inns = {r.inn for r in rows if r.inn and counts[r.inn] == 1 and not r.has_formula}
            last = tab.month.replace(day=monthrange(tab.month.year, tab.month.month)[1])
            receipts = read_receipts(inns, max(start, tab.month), min(end, last)) if inns else {}
            tenant_rows, options = prepare_rows(rows, receipts)
            by_number = {row.number: row for row in rows}
            for row in tenant_rows:
                number = row["row"]
                key = f"{tab.sheet_id}:{number}"
                preview.append({**row, "key": key, "tab": tab.title, "sheetId": tab.sheet_id})
                if number in options:
                    choices[key] = (tab, by_number[number], options[number])
        plan_id = secrets.token_urlsafe(24)
        self.plans[account] = (monotonic() + PLAN_LIFETIME, plan_id, snapshots, choices)
        return {"plan": plan_id, "rows": preview, "warnings": warnings, "start": start.isoformat(), "end": end.isoformat()}

    def save(self, body, account):
        plan = self.plans.get(account)
        if not plan or body["plan"] != plan[1]:
            raise PaymentError("Результат проверки устарел. Проверьте оплату ещё раз.")
        _, _, snapshots, choices = plan
        selected = {}
        unchanged = 0
        if not isinstance(body["rows"], dict):
            raise ValueError
        for key, indices in body["rows"].items():
            tab, row, options = choices[key]
            minimum = 2 if row.filled else 1
            if (
                not isinstance(indices, list) or len(indices) < minimum
                or any(type(index) is not int or not 0 <= index < len(options) for index in indices)
                or len(set(indices)) != len(indices)
            ):
                raise ValueError
            total = PaymentTotal.from_receipts([options[index] for index in indices])
            if total.matches(row):
                unchanged += 1
            else:
                selected[(tab, row.number)] = total
        if not selected:
            if unchanged:
                self.plans.pop(account, None)
                return {"updated": 0, "unchanged": unchanged}
            raise PaymentError("Выберите хотя бы одно поступление.")
        affected = {tab for tab, _ in selected}
        with google_session() as session:
            for tab in affected:
                if read_sheet(session, tab) != snapshots[tab]:
                    raise PaymentError(f"Лист «{tab.title}» изменился после проверки. Проверьте оплату ещё раз.")
            self.plans.pop(account, None)
            write_payments(session, selected)
            saved_rows = {(tab, row.number): row for tab in affected for row in read_sheet(session, tab)}
            original = {(tab, row.number): row for tab in affected for row in snapshots[tab]}
            for key, total in selected.items():
                row = saved_rows.get(key)
                if row is None or row.inn != original[key].inn or not total.matches(row):
                    raise PaymentError("Google не подтвердил все значения S и T. Сверьте таблицу перед повтором.")
        return {"updated": len(selected), "unchanged": unchanged}


def main():
    parser = argparse.ArgumentParser(description="Проверка оплаты субаренды")
    parser.add_argument("--socket", type=Path, help="Сокет для прокси панели")
    parser.add_argument("--origin", default=LOCAL_ORIGIN, help="Адрес панели с протоколом HTTPS")
    parser.add_argument("--github", type=Path, help="Настройки закрытого репозитория рабочего стола")
    options = parser.parse_args()
    origin = urlsplit(options.origin)
    if options.socket is None:
        if options.origin != LOCAL_ORIGIN:
            parser.error("Для общего доступа укажите --socket.")
        server = ThreadingHTTPServer(("127.0.0.1", 8765), PaymentsHandler)
    else:
        if (
            origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path or origin.query or origin.fragment
        ):
            parser.error("Укажите HTTPS-адрес панели без пути.")
        if not hasattr(socketserver, "UnixStreamServer"):
            parser.error("Серверный режим требует поддержки сокетов Unix.")
        class PanelServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        server = PanelServer(str(options.socket), PaymentsHandler)
        try:
            os.chmod(options.socket, 0o660)
        except OSError:
            server.server_close()
            raise
    with server:
        server.host = origin.netloc
        server.origin = options.origin
        server.shared = options.socket is not None
        server.secret = secrets.token_bytes(32)
        server.reconciliation = Reconciliation()
        settings = options.github
        if settings is None and not server.shared and LOCAL_GITHUB_SETTINGS.is_file():
            settings = LOCAL_GITHUB_SETTINGS
        if settings:
            from kc_directory import serve_directory
            from payments_github import serve_queue
            Thread(target=serve_queue, args=(settings, server.reconciliation.execute, PaymentError), daemon=True).start()
            Thread(target=serve_directory, args=(google_session,), daemon=True).start()
        print(f"Сервис проверки оплаты запущен для {options.origin}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
