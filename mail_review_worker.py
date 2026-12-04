"""Run report-only rental mail requests through the tracker’s private queue."""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from payments_github import GitHubQueue, serve_queue


MAX_REPORT_BYTES = 350_000
MOSCOW = timezone(timedelta(hours=3))


class ReviewError(Exception):
    pass


def period(body):
    raw_start, raw_end = body.get('start'), body.get('end')
    if not all(isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value)
               for value in (raw_start, raw_end)):
        raise ReviewError('Укажите даты начала и окончания проверки.')
    try:
        start, end = date.fromisoformat(raw_start), date.fromisoformat(raw_end)
    except ValueError:
        raise ReviewError('Укажите даты начала и окончания проверки.') from None
    if not 0 <= (end - start).days < 14 or end > datetime.now(MOSCOW).date():
        raise ReviewError('Выберите прошедший или текущий период до 14 календарных дней.')
    return start, end + timedelta(days=1)


def report(args, action, body):
    if action != 'mail-review':
        raise ReviewError('Доступна только тестовая сверка почты.')
    start, before = period(body)
    has_mail_access = os.environ.get('ARENDA_IMAP_OAUTH_TOKEN') or os.environ.get('ARENDA_IMAP_PASSWORD')
    if args.local_pilot and args.token_file:
        has_mail_access = args.token_file.is_file()
    if not has_mail_access or (not args.local_pilot and not os.environ.get('OPENAI_API_KEY')):
        raise ReviewError('Почта или распознавание счетов ещё не подключены.')
    with TemporaryDirectory(prefix='arenda-mail-review-') as tmp:
        path = Path(tmp) / 'review.xlsx'
        contracts = Path(tmp) / 'contracts.json'
        endpoint = '/contents/' + quote(args.contracts_path, safe='/')
        try:
            entry = GitHubQueue().request('GET', endpoint, params={'ref': args.contracts_branch})
            if entry.get('encoding') != 'base64' or entry.get('size', 1_000_001) > 1_000_000:
                raise ValueError('Unsupported contract directory')
            contracts.write_bytes(base64.b64decode(''.join(entry['content'].split()), validate=True))
        except (KeyError, OSError, ValueError, RuntimeError):
            raise ReviewError('Не удалось получить справочник договоров рабочего стола.') from None
        script = 'pilot_review.py' if args.local_pilot else 'agent.py'
        command = [sys.executable, '-B', str(args.agent_dir / script),
                   '--tracker-contracts', str(contracts), '--imap-since', start.isoformat(),
                   '--imap-before', before.isoformat(), '--report', str(path)]
        if args.local_pilot:
            if args.token_file:
                command.extend(('--token-file', str(args.token_file)))
            if args.expanded_details:
                command.append('--expanded-details')
        else:
            command.extend(('--config', str(args.config), '--state', str(args.state), '--summary', '--ai'))
            if args.register:
                command.extend(('--register', str(args.register)))
        try:
            completed = subprocess.run(command, cwd=args.agent_dir, capture_output=True, timeout=780)
        except subprocess.TimeoutExpired:
            raise ReviewError('Почта обрабатывается дольше ожидаемого. Повторите проверку за меньший период.') from None
        if not path.is_file():
            print(f'Сверка почты завершилась с кодом {completed.returncode}.', flush=True)
            raise ReviewError('Обработчик не смог прочитать почту или сформировать отчёт.')
        if path.stat().st_size > MAX_REPORT_BYTES:
            raise ReviewError('Отчёт слишком велик. Сформируйте его за меньший период.')
        summary = json.loads(completed.stdout)
        return {**summary, 'xlsx': base64.b64encode(path.read_bytes()).decode('ascii')}


def main():
    parser = argparse.ArgumentParser(description='Тестовая сверка почты отдела аренды')
    parser.add_argument('--github', type=Path, required=True, help='Закрытый ключ очереди рабочего стола')
    parser.add_argument('--agent-dir', type=Path, required=True, help='Каталог почтового агента')
    parser.add_argument('--config', type=Path, help='Справочник договоров почтового агента')
    parser.add_argument('--register', type=Path, help='Снимок задач и оплат для тестовой сверки')
    parser.add_argument('--state', type=Path, help='SQLite почтового агента')
    parser.add_argument('--local-pilot', action='store_true', help='Локальное распознавание и ссылки-кандидаты из BI')
    parser.add_argument('--expanded-details', action='store_true', help='Сумма к оплате, контрагент и наименование из счёта в Excel')
    parser.add_argument('--token-file', type=Path, help='Токен OAuth, защищённый учётной записью Windows')
    parser.add_argument('--contracts-path', default='contracts.json', help='Путь к справочнику договоров в arenda-data')
    parser.add_argument('--contracts-branch', default='main', help='Ветка справочника договоров в arenda-data')
    args = parser.parse_args()
    if not args.local_pilot and (args.config is None or args.state is None):
        parser.error('Для основного режима укажите --config и --state.')
    if not args.local_pilot and (args.token_file or args.expanded_details):
        parser.error('--token-file и --expanded-details предназначены для локального пилота.')
    for key in ('github', 'agent_dir', 'config', 'register', 'state', 'token_file'):
        path = getattr(args, key)
        if path:
            setattr(args, key, path.resolve())

    def execute(action, body, account, *, wait):
        return report(args, action, body)

    serve_queue(args.github, execute, ReviewError, queue='mail-review-requests',
                failure_message='Не удалось сформировать отчёт по почте. Сообщите администратору.')


if __name__ == '__main__':
    main()
