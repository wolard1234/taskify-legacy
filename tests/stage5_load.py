"""Loopback-only load rehearsal. Requires a dedicated /data/performance.db and no poller."""
import asyncio
import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from http.cookiejar import CookieJar
from io import BytesIO
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from werkzeug.datastructures import FileStorage

from bot.scheduler import notification_worker
from database import db
from database.access import issue_challenge
from database.migrations import migrate
from services.attachments import add_attachments, upload_slot
from services.scanning import scan_attachments
from tests.stage4_fixture import seed


ROOT = Path('/data')
ORIGIN = 'http://127.0.0.1:5000'
METADATA = ROOT / 'performance.json'


def populate():
    migrate()
    fixture = seed()
    admin = fixture['admin']
    boards = [(board, fixture['departments'][code], db.get_columns(board)) for code, board in fixture['boards'].items()]
    start = date.fromisoformat(fixture['start'])
    with closing(db.get_connection()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        staff = {board: [row[0] for row in conn.execute('SELECT user_id FROM board_members WHERE board_id=?', (board,))]
                 for board, _, _ in boards}
        last, existing = conn.execute('SELECT MAX(id),COUNT(*) FROM tasks').fetchone()
        tasks, assignments, estimates, allocations, times = [], [], [], [], []
        for i in range(10000 - existing):
            task = last + i + 1
            board, dept, columns = boards[i % len(boards)]
            member = staff[board][(i // 4) % len(staff[board])]
            done = i % 7 == 0
            day = (start + timedelta(days=i % 5)).isoformat()
            deadline = (start + timedelta(days=i % 24 - 4)).isoformat() if i % 5 else None
            tasks.append((task, admin, board, columns[2 if done else i % 2]['id'], dept, f'Синтетическая задача {i:05d}',
                          'load-fixture: сверка данных', ('low', 'medium', 'high')[i % 3], deadline, day,
                          day + ' 12:00:00' if done else None, admin if i % 11 else None, admin if i % 11 else None, i))
            if i % 11:
                assignments.append((task, member, admin))
                if i % 3:
                    estimates.append((task, member, 60 if i % 8 else 0, admin))
                    if i % 8:
                        allocations.append((task, member, day, 30))
                if i % 5 == 1:
                    times.append((task, member, day, 25, 'synthetic'))
        conn.executemany('''INSERT INTO tasks(id,user_id,board_id,column_id,department_id,title,description,priority,deadline,planned_start,
            completed_at,assigned_by_id,setter_id,position) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', tasks)
        conn.executemany("INSERT INTO task_assignees(task_id,user_id,role,assigned_by_id) VALUES (?,?,'primary',?)", assignments)
        conn.executemany('INSERT INTO task_estimates(task_id,user_id,planned_minutes,updated_by_id) VALUES (?,?,?,?)', estimates)
        conn.executemany('INSERT INTO capacity_allocations(task_id,user_id,work_date,planned_minutes) VALUES (?,?,?,?)', allocations)
        conn.executemany('INSERT INTO time_entries(task_id,user_id,work_date,duration_minutes,note) VALUES (?,?,?,?,?)', times)
        ids = [row[0] for row in conn.execute('SELECT id FROM tasks ORDER BY id')]
        conn.executemany('INSERT INTO comments(task_id,author_id,body) VALUES (?,?,?)',
                         ((task, admin, f'Синтетический комментарий {task}.{i}') for task in ids for i in range(5)))
        conn.execute('ANALYZE')
    with upload_slot() as root:
        for index, task in enumerate(ids[1:13]):
            add_attachments(task, admin, files=[FileStorage(BytesIO(b'Synthetic load fixture\n'), 'fixture.txt', content_type='text/plain')],
                            draft=False, request_key=f'fixture-file-{index}', root=root)
            assert scan_attachments()
    METADATA.write_text(json.dumps(fixture))


def percentiles(values):
    if not values:
        return {}
    values = sorted(values)
    return {f'p{p}': round(values[math.ceil(len(values) * p / 100) - 1], 2) for p in (50, 95, 99)}


def exercise(fixture):
    sessions = {}
    for actor in fixture['users']:
        client = build_opener(HTTPCookieProcessor(CookieJar()))
        with client.open(ORIGIN + '/login', timeout=10) as res:
            csrf = re.search(rb'name="csrf" value="([^"]+)"', res.read())[1].decode()
        with client.open(ORIGIN + '/auth/redeem', urlencode({'csrf': csrf, 'challenge': issue_challenge(actor, '/my-tasks')}).encode(), timeout=30):
            pass
        with client.open(ORIGIN + '/api/session', timeout=10) as res:
            session = json.load(res)
            assert session['id'] == actor
            sessions[actor] = (client, session['csrf'])

    board = fixture['boards']['ОПИ']
    dept = fixture['departments']['ОПИ']
    task = fixture['task']
    admin, director, lead, employee = (fixture[name] for name in ('admin', 'director', 'lead', 'employee'))
    period = urlencode({'from': fixture['start'], 'to': fixture['end'], 'department_id': dept})
    tasks_path = '/api/tasks'
    scenarios = [
        ('board', admin, f'/?board_id={board}', 200), ('board_sync', lead, f'/api/boards/{board}/sync', 200),
        ('list', admin, '/tasks', 200), ('api_list', admin, tasks_path + '?scope=all&limit=50', 200),
        ('search', employee, tasks_path + '?' + urlencode({'scope': 'all', 'q': 'Синтетический комментарий'}), 200),
        ('filter', lead, tasks_path + '?scope=all&due=week&unassigned=1&sort=deadline', 200),
        ('analytics', director, f'/analytics?{period}', 200), ('api_report', director, f'/api/reports/summary?{period}', 200),
        ('workload', employee, '/workload', 200), ('comments_read', employee, f'{tasks_path}/{task}/comments', 200),
        ('acl_task', employee, f"{tasks_path}/{fixture['hidden']}", 404),
        ('acl_search', employee, tasks_path + '?' + urlencode({'scope': 'all', 'q': 'ЗАКРЫТЫЙ МАРКЕР'}), 200),
    ]

    def request(case):
        name, actor, path, expected, *write = case
        client, csrf = sessions[actor]
        headers = {'X-CSRF-Token': csrf}
        payload = None
        if write:
            key, data = write
            headers.update({'Content-Type': 'application/json', 'Idempotency-Key': key})
            payload = json.dumps(data).encode()
        start = monotonic()
        try:
            try:
                res = client.open(Request(ORIGIN + path, data=payload, headers=headers), timeout=30)
            except HTTPError as exc:
                res = exc
            with res:
                status, content = res.status, res.read()
        except (TimeoutError, URLError, ConnectionError):
            status, content = 0, b''
        elapsed = (monotonic() - start) * 1000
        if name == 'acl_search' and status == 200:
            assert not json.loads(content)['tasks'], 'Private task leaked in search'
        if name in ('api_list', 'search', 'filter') and status == 200:
            assert json.loads(content)['tasks'], f'Empty fixture result for {name}'
        resource = json.loads(content)['id'] if write and status == 201 else None
        return name, status, expected, elapsed, len(content), resource

    result = []
    phases = [(1, 24), (4, 72), (12, 96), (30, 120)]
    for threads, count in phases:
        cases = [scenarios[i % len(scenarios)] for i in range(count)]
        if threads > 1:
            cases += [('personal', user, '/api/tasks?scope=mine', 200) for user in fixture['users']]
            for i in range(threads):
                cases.insert(i * 2, ('create', admin, tasks_path, 201, f'load-task-{threads}-{i}',
                                     {'board_id': board, 'title': f'Fixture burst {threads}/{i}', 'assignee_id': employee}))
                cases.insert(i * 3, ('mention', admin, f'{tasks_path}/{task}/comments', 201, f'load-comment-{threads}-{i}',
                                     {'body': f'Fixture mention {threads}/{i}', 'mentions': [employee]}))
        start = monotonic()
        with ThreadPoolExecutor(threads) as pool:
            rows = list(pool.map(request, cases))
        for a, status, _, _, _, resource in rows:
            if resource and a in ('create', 'mention'):
                with closing(db.get_connection()) as conn:
                    table = 'tasks' if a == 'create' else 'comments'
                    assert conn.execute(f'SELECT 1 FROM {table} WHERE id=?', (resource,)).fetchone(), 'Acknowledged write is missing'
        groups = defaultdict(list)
        for row in rows:
            groups[row[0]].append(row)
        result.append({'concurrency': threads, 'requests': len(rows), 'wall_s': round(monotonic() - start, 2),
                       'errors': dict(Counter(f'{a}:{s}' for a, s, e, *_ in rows if s != e)),
                       'routes': {name: {'n': len(group), 'status': dict(Counter(row[1] for row in group)),
                                         'ms': percentiles([row[3] for row in group]), 'max_bytes': max(row[4] for row in group)}
                                  for name, group in groups.items()}})
    return result


async def measure(fixture):
    sent, lag = 0, []

    async def mock_send(chat, *_args, **_kwargs):
        nonlocal sent
        assert 98700 <= chat < 98730, 'Expected a synthetic recipient'
        await asyncio.sleep(0.01)
        sent += 1
        return SimpleNamespace(message_id=sent)

    async def tick():
        while True:
            start = monotonic()
            await asyncio.sleep(0.05)
            lag.append((monotonic() - start - 0.05) * 1000)

    before = {}
    with closing(db.get_connection()) as conn:
        for table in ('users', 'departments', 'projects', 'boards', 'tasks', 'comments', 'attachments', 'task_estimates', 'capacity_allocations', 'time_entries', 'calendar_exceptions'):
            before[table] = conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    if (before['tasks'], before['comments']) != (10000, 50000):
        raise RuntimeError('Re-run on a fresh synthetic performance volume')
    workers = (asyncio.create_task(tick()), asyncio.create_task(notification_worker(SimpleNamespace(send_message=mock_send))))
    try:
        result = await asyncio.to_thread(exercise, fixture)
        await asyncio.sleep(3)
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
    with closing(db.get_connection()) as conn:
        queue = {row[0]: row[1] for row in conn.execute('SELECT status,COUNT(*) FROM notification_deliveries GROUP BY status')}
        mentions = conn.execute('''SELECT 1000.0 * (d.sent_at-unixepoch(o.created_at)) FROM notification_deliveries d
            JOIN notification_jobs j ON j.id=d.job_id JOIN outbox_events o ON o.id=j.outbox_id
            WHERE d.sent_at IS NOT NULL AND EXISTS(SELECT 1 FROM json_each(d.reasons) WHERE value='mention')''')
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok' and not conn.execute('PRAGMA foreign_key_check').fetchone()
        return {'sqlite': sqlite3.sqlite_version, 'journal_mode': conn.execute('PRAGMA journal_mode').fetchone()[0],
                'fixture': before, 'phases': result, 'notification_mock_sends': sent, 'queue': queue,
                'mention_mock_ms_including_queue': percentiles([row[0] for row in mentions]), 'loop_lag_ms': percentiles(lag),
                'db_bytes': Path(db.DB_PATH).stat().st_size}


if __name__ == '__main__':
    command, = sys.argv[1:]
    if Path(db.DB_PATH) != ROOT / 'performance.db':
        raise SystemExit('Use the dedicated synthetic performance volume')
    if command == 'seed' and not METADATA.exists():
        populate()
    elif command == 'run':
        print(json.dumps(asyncio.run(measure(json.loads(METADATA.read_text()))), indent=2))
    else:
        raise SystemExit('Use seed on an empty volume or run on the seeded volume')
