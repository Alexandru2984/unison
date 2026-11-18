#!/usr/bin/env python3
"""Error-rate watch over this vhost's private Nginx access log, run every five minutes.

Over the last 15 minutes it fails when:

  server errors  5xx responses other than 507 reach --max-server-errors (default 10)
  rate limited   429 responses reach --max-rate-limited (default 300)
  capacity       any 507: the public board is full and refuses every new idea

It also fails when the newest line is in another format and no line of the
window is in the private `unison_private` one, because then it can no longer
see anything. The health probe writes private lines every five minutes. Old
Nginx workers may still log in the previous format after a reload, for example
when a WebSocket they serve closes hours later, and those lines alone are not a
failure. The log holds no query
strings, user agents or full client addresses. The output adds only counts,
statuses, the number of client networks and route shapes with numbers removed,
because the operator alert forwards this unit's journal.
"""
import argparse
import os
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

LINE = re.compile(r'^(?P<time>\S+) (?P<client>\S+) "(?P<method>\S*) (?P<path>.*) (?P<protocol>\S*)" '
                  r'(?P<status>\d{3}) \d+ \S+ .*$')
READ_LIMIT = 32 * 1024 * 1024


def tail_lines(path: Path, limit: int = READ_LIMIT) -> list[str]:
    """The complete lines among the last `limit` bytes of a log; none when it is absent."""
    try:
        handle = open(path, 'rb')
    except FileNotFoundError:
        return []
    with handle:
        size = os.fstat(handle.fileno()).st_size
        handle.seek(max(0, size - limit))
        data = handle.read(limit)
    lines = data.decode('utf-8', 'replace').split('\n')
    if size > limit:
        lines = lines[1:]
    return [line for line in lines if line]


def parse(line: str):
    match = LINE.match(line)
    if not match:
        return None
    try:
        moment = datetime.fromisoformat(match['time'])
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment, int(match['status']), match['method'], match['path'], match['client']


def route(method: str, path: str) -> str:
    """A request's shape: ids become {n}, anything unexpected becomes ?, length is bounded."""
    method = method if re.fullmatch(r'[A-Z]{1,10}', method) else '?'
    shape = re.sub(r'[^A-Za-z0-9/_.{}-]', '?', re.sub(r'[0-9]+', '{n}', path[:120]))
    return f'{method} {shape[:60]}'


class Window:
    def __init__(self):
        self.requests, self.unparsed = 0, 0
        self.groups = {name: Counter() for name in ('server', 'limited', 'capacity')}
        self.networks = {name: set() for name in self.groups}

    def add(self, status: int, method: str, path: str, client: str):
        self.requests += 1
        name = 'capacity' if status == 507 else 'server' if status >= 500 else 'limited' if status == 429 else None
        if name:
            self.groups[name][(status, route(method, path))] += 1
            self.networks[name].add(client)

    def count(self, name: str) -> int:
        return sum(self.groups[name].values())

    def describe(self, name: str) -> str:
        top = ', '.join(f'{status} {shape} x{count}' for (status, shape), count in self.groups[name].most_common(3))
        networks = len(self.networks[name])
        return f'{self.count(name)} from {networks} network{"s" if networks != 1 else ""}; {top}'


def scan(log: Path, since: datetime, now: datetime) -> tuple[Window, bool]:
    """Private-format requests in [since, now] from the log and its first rotation, and whether the newest line is private."""
    window = Window()
    current = tail_lines(log)
    for line in tail_lines(log.with_name(log.name + '.1')) + current:
        entry = parse(line)
        if entry is None:
            window.unparsed += 1
            continue
        moment, status, method, path, client = entry
        if since <= moment <= now + timedelta(minutes=1):
            window.add(status, method, path, client)
    return window, not current or parse(current[-1]) is not None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--log', type=Path, default=Path('/var/log/nginx/unison.micutu.com.access.log'))
    parser.add_argument('--minutes', type=int, default=15)
    parser.add_argument('--max-server-errors', type=int, default=10)
    parser.add_argument('--max-rate-limited', type=int, default=300)
    parser.add_argument('--now', type=datetime.fromisoformat, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.minutes < 1 or args.max_server_errors < 1 or args.max_rate_limited < 1:
        parser.error('the window and the limits must be positive')
    now = args.now or datetime.now(timezone.utc)
    window, private = scan(args.log, now - timedelta(minutes=args.minutes), now)
    problems, span = [], f'in the last {args.minutes} min'
    if not private and not window.requests:
        problems.append(f'{args.log.name} has no line in the unison_private format {span}; check the vhost')
    if window.count('server') >= args.max_server_errors:
        problems.append(f'server errors {span}: {window.describe("server")} (limit {args.max_server_errors})')
    if window.count('limited') >= args.max_rate_limited:
        problems.append(f'rate limited {span}: {window.describe("limited")} (limit {args.max_rate_limited})')
    if window.count('capacity'):
        problems.append(f'board capacity reached, new ideas are refused {span}: {window.describe("capacity")}')
    for problem in problems:
        print(problem, flush=True)
    if problems:
        return 1
    print(f'ok: {window.requests} requests in {args.minutes} min, {window.count("server")} server errors, '
          f'{window.count("limited")} rate-limited', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
