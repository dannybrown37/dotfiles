"""fleet: parallel Claude Code and Copilot agents, one worktree each."""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from fleet import VERSION, aws, jira, radar
from fleet.agents import AGENT_KINDS, validate_agent_name
from fleet.autopilot import PLAN_FILE, autopilot_prompt, open_draft_pr
from fleet.clock import EXAMPLES, describe_wait, parse_start, show_time
from fleet.gc import (
    WORKTREES_SUFFIX,
    find_worktrees,
    format_table,
    find_merged_pr,
    pick_action,
    projects_dir,
    prune,
    read_facts,
    remove,
    stderr_of,
)
from fleet.hooks_install import (
    CLAUDE_SETTINGS,
    COPILOT_HOOK_FILE,
    COPILOT_HOOK_LINK,
    claude_hooks_installed,
    copilot_hooks_installed,
    install_claude_hooks,
    install_copilot_hooks,
    uninstall_claude_hooks,
    uninstall_copilot_hooks,
)
from fleet.jobs import JobStatus, JobStore, ScheduledJob
from fleet.ops import (
    HOOK_PATH,
    LAUNCHER_PATH,
    SpawnRequest,
    agent_binary,
    check_nothing_lost,
    dashboard_rows,
    default_agent_kind,
    default_store,
    default_tmux,
    ensure_dashboard,
    fleet_session,
    kill_agent,
    remove_files,
    review_agent_kind,
    run_interactive,
    spawn_agent,
)
from fleet.palette import by_urgency
from fleet.procs import scan_agent_processes
from fleet.schedule import ANY_JOB, cancel_job, schedule_agent, start_job
from fleet.store import AgentRecord, Store, default_state_dir, make_steps
from fleet.wintimer import WindowsTimer
from fleet.work import (
    WorkItems,
    integration_status,
    live_fetchers,
    load_work_items,
)

USAGE_ERROR = 2


def prompt_tty(text: str, flag_hint: str) -> str:
    if not sys.stdin.isatty():
        msg = f'missing {flag_hint} (not prompting: stdin is not a TTY)'
        raise ValueError(msg)
    return input(text).strip()


def default_jobs() -> JobStore:
    return JobStore(default_state_dir())


def job_names() -> list[str]:
    return [job.name for job in default_jobs().list_jobs()]


def agent_names() -> list[str]:
    return [record.name for record in default_store().list_records()]


def pick_agent_name(
    flag_hint: str,
    names: Sequence[str] | None = None,
) -> str:
    names = agent_names() if names is None else names
    if not names:
        msg = 'no agents yet; start one with `fleet new NAME`'
        raise ValueError(msg)
    if not sys.stdin.isatty() or shutil.which('fzf') is None:
        msg = f'missing {flag_hint}; agents: {", ".join(names)}'
        raise ValueError(msg)
    picked = subprocess.run(
        ['fzf', '--prompt', 'agent> ', '--height', '40%', '--reverse'],  # noqa: S607
        input='\n'.join(names),
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    ).stdout.strip()
    if not picked:
        msg = 'no agent picked'
        raise ValueError(msg)
    return picked


def find_record(name: str | None, flag_hint: str = 'NAME') -> AgentRecord:
    name = name or pick_agent_name(flag_hint)
    try:
        return default_store().load(name)
    except KeyError:
        job = default_jobs().load(name)
        msg = (
            f'no agent named {name!r}; see `fleet ls`'
            if job is None
            else not_running_yet(job)
        )
        raise ValueError(msg) from None


def not_running_yet(job: ScheduledJob) -> str:
    if job.status == JobStatus.FAILED:
        return (
            f'{job.name!r} did not start: {job.error}. '
            f'Try again: fleet start {job.name}   '
            f'remove it: fleet rm {job.name}'
        )
    if job.status == JobStatus.STARTING:
        return f'{job.name!r} is starting right now; see `fleet ls`'
    return (
        f'{job.name!r} has not started yet: it starts '
        f'{show_time(job.start_at)}. Start it now: fleet start {job.name}'
    )


def split_agent_args(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    """Everything after the first `--` goes to the agent CLI untouched."""
    if '--' not in argv:
        return list(argv), []
    split_at = list(argv).index('--')
    return list(argv[:split_at]), list(argv[split_at + 1 :])


def replay_command(
    *,
    name: str,
    kind: str,
    repo_dir: Path,
    base: str,
    prompt: str,
    extra_args: Sequence[str],
    at: str | None = None,
) -> str:
    parts = ['fleet', 'new', name, '-a', kind, '-C', str(repo_dir)]
    if at is not None:
        parts += ['--at', at]
    if base:
        parts += ['-b', base]
    if prompt:
        parts += ['-p', prompt]
    if extra_args:
        parts += ['--', *extra_args]
    return shlex.join(parts)


def autopilot_task(prompt: str | None) -> str:
    if prompt is None or not prompt:
        msg = 'autopilot needs a task: -p TEXT, --jira KEY, or stdin'
        raise ValueError(msg)
    return autopilot_prompt(prompt)


def print_started(record: AgentRecord) -> None:
    print(f'started {record.kind} agent {record.name!r} in {record.worktree}')
    print(f'  jump in: fleet attach {record.name}   dashboard: fleet')


def print_scheduled(job: ScheduledJob, now: float) -> None:
    wait = describe_wait(job.start_at - now)
    print(f'scheduled {job.kind} agent {job.name!r}')
    print(f'  starts:     {show_time(job.start_at)} (in {wait})')
    print(f'  works from: {job.base} in {job.repo}, as it is then')
    print(
        '  PC off or asleep then: it starts once, when the PC is back on '
        'and you are logged in',
    )
    print(f'  cancel:     fleet rm {job.name}')
    print(f'  start now:  fleet start {job.name}')


def launch(request: SpawnRequest, start_at: float | None, now: float) -> str:
    """Now, or a timer for later. Returns the base it settled on."""
    if start_at is None:
        record = spawn_agent(default_store(), default_tmux(), request)
        print_started(record)
        return record.base
    job = schedule_agent(
        default_store(),
        WindowsTimer(),
        request,
        start_at,
        os.environ.get('FLEET_TMUX_SOCKET', ''),
    )
    print_scheduled(job, now)
    return job.base


def cmd_new(args: argparse.Namespace, extra_args: list[str]) -> int:
    now = time.time()
    start_at = None if args.at is None else parse_start(args.at, now)
    prompted = False
    key_picked_with_fzf = ''
    name = args.name
    if args.jira is not None:
        ticket = ticket_task(args.jira)
        name = name or jira.agent_name_for(ticket)
        args.prompt = args.prompt or jira.ticket_prompt(ticket)
        key_picked_with_fzf = '' if args.jira else ticket.key
    if not name and not sys.stdin.isatty():
        usage = 'fleet new NAME -p "task"'
        print(f'fleet new: error: missing NAME ({usage})', file=sys.stderr)
        return USAGE_ERROR
    if not name:
        name = prompt_tty('Agent name: ', 'NAME (fleet new NAME)')
        prompted = True
    validate_agent_name(name)
    prompt = args.prompt
    if prompt is None and not sys.stdin.isatty():
        prompt = sys.stdin.read().strip()
    elif prompt is None and prompted:
        prompt = input('Task for the agent (blank = none): ').strip()
    if args.autopilot:
        prompt = autopilot_task(prompt)
    repo_dir = Path(args.repo_dir).resolve()
    request = SpawnRequest(
        kind=args.agent,
        name=name,
        repo_dir=repo_dir,
        base=args.base or '',
        prompt=prompt or '',
        extra_args=extra_args,
        binary=agent_binary(args.agent),
        hook_path=str(HOOK_PATH),
        session=fleet_session(),
        auto_trust=not args.no_trust,
        autopilot=args.autopilot,
    )
    base = launch(request, start_at, now)
    if args.autopilot:
        print(
            f'  autopilot: read {PLAN_FILE}, tell it "go", then when it '
            f'hands off: fleet pr {name}',
        )
    if key_picked_with_fzf:
        replay = ['fleet', 'new', name, '--jira', key_picked_with_fzf]
        replay += ['-a', args.agent, '-C', str(repo_dir)]
        replay += [] if args.at is None else ['--at', args.at]
        print(f'Run again with:\n  {shlex.join(replay)}')
    if prompted:
        print('Run again with:')
        print(
            '  '
            + replay_command(
                name=name,
                kind=args.agent,
                repo_dir=repo_dir,
                base=base,
                prompt=prompt or '',
                extra_args=extra_args,
                at=args.at,
            ),
        )
    return 0


def cmd_ls(args: argparse.Namespace) -> int:
    processes = scan_agent_processes()
    all_rows = dashboard_rows(default_store(), default_tmux(), processes)
    rows = by_urgency(all_rows)
    if args.json:
        print(
            json.dumps(
                [
                    {
                        'name': row.name,
                        'kind': row.kind,
                        'state': row.state.value,
                        'managed': bool(row.record or row.job),
                        'where': row.where,
                        'shell': row.shell,
                        'cwd': str(row.cwd),
                        'message': row.message,
                        'steps': asdict(row.steps) if row.steps else None,
                        'start_at': row.job.start_at if row.job else None,
                    }
                    for row in rows
                ],
            ),
        )
        return 0
    if not rows:
        print('no agent sessions; start one with: fleet new NAME -p "task"')
        return 0
    for row in rows:
        columns = (
            f'{row.state.value:9} {row.kind:8} {row.name:24} {row.where:24}'
            f' {row.shell or "-":12}'
        )
        print(f'{columns} {row.cwd}')
        if row.job and row.message != row.job.prompt:
            print(f'{"":9} {row.message}')
    if not (claude_hooks_installed() or copilot_hooks_installed()):
        print(
            '\nstates show "unknown" until hooks are on: fleet hooks install',
            file=sys.stderr,
        )
    return 0


def cmd_step(args: argparse.Namespace) -> int:
    name = args.name or os.environ.get('FLEET_AGENT', '')
    if not name:
        msg = 'not a fleet agent (FLEET_AGENT is unset); pass --name NAME'
        raise ValueError(msg)
    if args.done < 0:
        msg = 'DONE must be 0 or more'
        raise ValueError(msg)
    steps = make_steps(args.done, args.total, ' '.join(args.note))
    if steps is None:
        msg = 'TOTAL must be at least 1'
        raise ValueError(msg)
    record = find_record(name)
    # An agent's own env names its launch: steps from a stale shell are
    # then ignored instead of showing on a newer agent of the same name.
    env_launch = '' if args.name else os.environ.get('FLEET_LAUNCH_ID', '')
    default_store().write_steps(name, steps, env_launch or record.launch_id)
    print(f'{name}: step {steps.done}/{steps.total}')
    return 0


def report(changed: bool, done: str, noop: str, where: str) -> None:  # noqa: FBT001
    print(f'{done if changed else noop}: {where}')


def cmd_hooks(args: argparse.Namespace) -> int:
    claude_home = CLAUDE_SETTINGS.parent
    copilot_home = COPILOT_HOOK_LINK.parent.parent
    claude_where = f'claude hooks in {CLAUDE_SETTINGS}'
    copilot_where = f'copilot hooks at {COPILOT_HOOK_LINK}'
    if args.action == 'install':
        if claude_home.is_dir():
            changed = install_claude_hooks(CLAUDE_SETTINGS, str(HOOK_PATH))
            report(changed, 'installed', 'already installed', claude_where)
        else:
            print(f'skipped: {claude_where} (no {claude_home})')
        if copilot_home.is_dir():
            changed = install_copilot_hooks(
                COPILOT_HOOK_LINK,
                COPILOT_HOOK_FILE,
            )
            report(changed, 'installed', 'already installed', copilot_where)
        else:
            print(f'skipped: {copilot_where} (no {copilot_home})')
    elif args.action == 'uninstall':
        changed = CLAUDE_SETTINGS.exists() and uninstall_claude_hooks(
            CLAUDE_SETTINGS,
        )
        report(changed, 'removed', 'not installed', claude_where)
        changed = uninstall_copilot_hooks(COPILOT_HOOK_LINK)
        report(changed, 'removed', 'not installed', copilot_where)
    claude = 'on' if claude_hooks_installed(CLAUDE_SETTINGS) else 'off'
    copilot = 'on' if copilot_hooks_installed(COPILOT_HOOK_LINK) else 'off'
    print(f'claude hooks:  {claude}\ncopilot hooks: {copilot}')
    return 0


def cmd_attach(args: argparse.Namespace) -> int:
    record = find_record(args.name)
    return run_interactive(default_tmux().attach_command(record.window_id))


def cmd_send(args: argparse.Namespace) -> int:
    record = find_record(args.name)
    text = ' '.join(args.text) or prompt_tty(
        'Message: ',
        'TEXT (fleet send NAME TEXT)',
    )
    default_tmux().send_text(record.window_id, text)
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    name = validate_agent_name(
        args.name or pick_agent_name('NAME', job_names()),
    )
    store = Store(Path(args.state_dir)) if args.state_dir else default_store()
    outcome = start_job(store, WindowsTimer(), name, args.job)
    if outcome is None:
        msg = f'no scheduled agent named {name!r}; see `fleet ls`'
        if args.job == ANY_JOB:
            raise ValueError(msg)
        print(msg)
        return 0
    if outcome.record is None:
        raise ValueError(not_running_yet(outcome.job))
    print_started(outcome.record)
    return 0


def cancel(job: ScheduledJob, args: argparse.Namespace) -> int:
    # Only a failed start can have left files; a waiting job made none.
    if job.status == JobStatus.FAILED and (args.worktree or args.branch):
        where = (Path(job.repo), Path(job.worktree), job.name)
        if not args.force:
            check_nothing_lost(*where, remove_branch=args.branch)
        remove_files(*where, remove_branch=args.branch, force=args.force)
    timer_gone = cancel_job(default_store(), WindowsTimer(), job.name)
    was = 'failed' if job.status == JobStatus.FAILED else 'scheduled'
    print(f'removed {was} agent {job.name!r}')
    if Path(job.worktree).exists():
        print(f'  worktree and branch kept: {job.worktree}')
    if not timer_gone:
        print(
            'fleet: the Windows timer could not be removed; it will find '
            'nothing to start',
            file=sys.stderr,
        )
    return 0


def cmd_rm(args: argparse.Namespace) -> int:
    name = args.name or pick_agent_name('NAME', agent_names() + job_names())
    job = default_jobs().load(name)
    if job is not None:
        return cancel(job, args)
    record = find_record(name)
    kill_agent(
        default_store(),
        default_tmux(),
        record,
        remove_checkout=args.worktree,
        remove_branch=args.branch,
        force=args.force,
    )
    if args.branch:
        print(f'removed agent {record.name!r}, its worktree and branch')
        return 0
    kept = '' if args.worktree else f' (worktree kept: {record.worktree})'
    print(
        f'removed agent {record.name!r}; branch {record.branch!r} kept{kept}',
    )
    return 0


def cmd_pr(args: argparse.Namespace) -> int:
    record = find_record(args.name)
    url = open_draft_pr(Path(record.worktree), record.branch, record.base)
    print(f'draft PR: {url}')
    return 0


def gc_agent_cwds() -> dict[Path, str]:
    rows = dashboard_rows(
        default_store(),
        default_tmux(),
        scan_agent_processes(),
    )
    agents: dict[Path, str] = {}
    for row in rows:
        label = f'{row.name} ({row.state.value})'
        if str(row.cwd) not in {'', '.'}:
            agents[row.cwd.resolve()] = label
        if row.record is not None and row.record.worktree:
            agents[Path(row.record.worktree).resolve()] = label
    return agents


def cmd_gc(args: argparse.Namespace) -> int:
    projects = projects_dir()
    agents = gc_agent_cwds()
    paths = find_worktrees(projects)
    with ThreadPoolExecutor(max_workers=8) as pool:
        all_facts = list(
            pool.map(
                lambda path: read_facts(path, agents, find_merged_pr),
                paths,
            ),
        )
    rows = [(facts, pick_action(facts)) for facts in all_facts]
    if not rows:
        print(f'no worktrees under {projects}/*{WORKTREES_SUFFIX}/')
        return 0
    print(format_table(rows))
    to_remove = [
        facts for facts, decision in rows if decision.action == 'remove'
    ]
    if not args.yes:
        print(
            f'\ndry run: {len(to_remove)} to remove, '
            f'{len(rows) - len(to_remove)} to skip. '
            'Remove with: fleet gc --yes',
        )
        return 0
    failed = 0
    print()
    for facts in to_remove:
        try:
            message = remove(facts, force_branches=args.force_branches)
        except subprocess.CalledProcessError as error:
            failed += 1
            message = f'failed: {stderr_of(error)}'
        print(f'{facts.repo}/{facts.branch}: {message}')
    for folder in prune(projects):
        print(f'removed empty {folder}')
    return 1 if failed else 0


def cmd_cockpit(_args: argparse.Namespace) -> int:
    tmux = default_tmux()
    window_id = ensure_dashboard(
        tmux,
        fleet_session(),
        [str(LAUNCHER_PATH)],
        Path.home(),
    )
    return run_interactive(tmux.jump_command(window_id))


def cmd_radar(args: argparse.Namespace) -> int:
    kind = review_agent_kind(args.agent)
    cache = radar.ReviewCache(default_state_dir() / 'reviews')
    prs = radar.fetch_review_requests()
    if args.review:
        for pr in prs:
            if cache.get(pr) is None:
                print(
                    f'reviewing {pr.repo}#{pr.number} with {kind}...',
                    file=sys.stderr,
                )
                fresh = radar.run_review(
                    pr,
                    kind,
                    agent_binary(kind),
                    os.environ.get('FLEET_REVIEW_MODEL', ''),
                )
                cache.put(pr, fresh)
    now = datetime.now(UTC)
    ranked = []
    for pr in prs:
        cached = cache.get(pr)
        score = radar.score_pull_request(
            pr,
            now,
            cached.risk if cached else '',
        )
        ranked.append((score, pr, cached))
    ranked.sort(key=lambda row: row[0].score, reverse=True)
    if args.json:
        print(
            json.dumps(
                [
                    {
                        'score': score.score,
                        'quick': score.quick,
                        'reasons': score.reasons,
                        'repo': pr.repo,
                        'number': pr.number,
                        'title': pr.title,
                        'url': pr.url,
                        'summary': review.summary if review else '',
                        'review_path': str(cache.path(pr)) if review else '',
                    }
                    for score, pr, review in ranked
                ],
            ),
        )
        return 0
    if not ranked:
        print('no open review requests 🎉')
        return 0
    for score, pr, review in ranked:
        quick = '⚡' if score.quick else ' '
        print(
            f'{score.score:3} {quick} {pr.repo}#{pr.number}  {pr.title[:60]}',
        )
        print(f'        {", ".join(score.reasons) or "-"}')
        if review and review.summary:
            print(f'        {review.summary}')
    if not args.review:
        print('\npre-review the rest with: fleet radar --review')
    return 0


def work_json(items: WorkItems, errors: list[str]) -> str:
    return json.dumps(
        {
            'org_repos': [
                {'repo': r.name_with_owner, 'url': r.url}
                for r in items.org_repos
            ],
            'tickets': [
                {
                    'key': t.key,
                    'summary': t.summary,
                    'status': t.status,
                    'url': t.url,
                }
                for t in items.tickets
            ],
            'mentions': [
                {
                    'key': t.key,
                    'summary': t.summary,
                    'status': t.status,
                    'url': t.url,
                }
                for t in items.mentions
            ],
            'alarms': [
                {
                    'profile': result.profile.label,
                    'needs_login': result.needs_login,
                    'alarms': [
                        {
                            'name': a.name,
                            'reason': a.reason,
                            'since': a.updated,
                        }
                        for a in result.alarms
                    ],
                }
                for result in items.alarms
            ],
            'log_groups': [
                {'profile': g.profile.label, 'group': g.name}
                for g in items.log_groups
            ],
            'errors': errors,
        },
    )


def print_work(items: WorkItems) -> None:
    for result in items.alarms:
        if result.needs_login:
            command = shlex.join(aws.sso_login_command(result.profile))
            print(f'🔑 {result.profile.label}: login expired, run: {command}')
        for alarm in result.alarms:
            print(f'🚨 {alarm.name} ({result.profile.label})  {alarm.reason}')
        if not result.alarms and not result.needs_login and not result.error:
            print(f'✓ {result.profile.label}: no alarms firing')
    for ticket in items.tickets:
        print(f'🎫 {ticket.key:<12} {ticket.status:<14} {ticket.summary[:60]}')
    for ticket in items.mentions:
        print(f'💬 {ticket.key:<12} {ticket.status:<14} {ticket.summary[:60]}')
    if items.org_repos:
        print(f'🌐 {len(items.org_repos)} repos in the configured GitHub orgs')
    for group in items.log_groups:
        print(f'📜 {group.name} ({group.profile.label})')


def cmd_work(args: argparse.Namespace) -> int:
    if args.status:
        print('\n'.join(integration_status(os.environ)))
        return 0
    items, errors = load_work_items(
        os.environ,
        default_state_dir(),
        live_fetchers(),
    )
    if args.json:
        print(work_json(items, errors))
    else:
        print_work(items)
    for error in errors:
        print(f'fleet: {error}', file=sys.stderr)
    return 1 if errors else 0


def pick_ticket(tickets: Sequence[jira.Ticket]) -> jira.Ticket:
    if not tickets:
        msg = 'no open Jira tickets assigned to you (see FLEET_JIRA_JQL)'
        raise ValueError(msg)
    if not sys.stdin.isatty() or shutil.which('fzf') is None:
        keys = ', '.join(ticket.key for ticket in tickets)
        msg = f'missing KEY for --jira; your tickets: {keys}'
        raise ValueError(msg)
    lines = [f'{t.key}\t{t.status}\t{t.summary}' for t in tickets]
    picked = subprocess.run(
        ['fzf', '--prompt', 'ticket> ', '--height', '40%', '--reverse'],  # noqa: S607
        input='\n'.join(lines),
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    ).stdout.partition('\t')[0]
    for ticket in tickets:
        if ticket.key == picked:
            return ticket
    msg = 'no ticket picked'
    raise ValueError(msg)


def ticket_task(key: str) -> jira.Ticket:
    config = jira.jira_config()
    if config is None:
        msg = '--jira needs FLEET_JIRA_URL and a token (see docs/fleet.md)'
        raise ValueError(msg)
    if not key:
        return pick_ticket(jira.fetch_assigned(config))
    return jira.fetch_ticket(config, jira.validate_ticket_key(key))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='fleet',
        description=(
            'Run parallel Claude Code / Copilot agents, each in its own git '
            'worktree and tmux window, and triage review requests. '
            'Bare `fleet` opens the dashboard.'
        ),
    )
    parser.add_argument(
        '--version',
        action='version',
        version=f'fleet {VERSION}',
    )
    sub = parser.add_subparsers(dest='command')

    new = sub.add_parser(
        'new',
        help='start an agent in a new worktree',
        description=(
            'Start an agent. Args after `--` go to the agent CLI. '
            'The task is read from stdin when piped.'
        ),
    )
    new.add_argument(
        'name',
        nargs='?',
        metavar='NAME',
        help='agent and branch name',
    )
    new.add_argument(
        '-a',
        '--agent',
        choices=AGENT_KINDS,
        default=default_agent_kind(),
    )
    new.add_argument('-p', '--prompt', help='first task for the agent')
    new.add_argument(
        '--jira',
        nargs='?',
        const='',
        metavar='KEY',
        help=(
            'take the task from a Jira ticket; no KEY = pick from yours '
            '(NAME defaults to the key plus its summary)'
        ),
    )
    new.add_argument(
        '-C',
        '--repo-dir',
        default='.',
        help='repo to branch from (default: .)',
    )
    new.add_argument(
        '-b',
        '--base',
        help='base ref (default: the current branch)',
    )
    new.add_argument(
        '--autopilot',
        action='store_true',
        help=(
            'plan, stop for your go, build and self-review, stop again; '
            'pings ntfy when it needs you. Ship with `fleet pr NAME`'
        ),
    )
    new.add_argument(
        '--no-trust',
        action='store_true',
        help=(
            "leave the agent's folder-trust dialog to you (by default fleet "
            'answers it when you already trust the source repo)'
        ),
    )

    new.add_argument(
        '--at',
        metavar='TIME',
        help=(
            f'start later: {EXAMPLES}. Time only = the next time the clock '
            'shows it. Windows holds the timer, so it survives a restart of '
            'tmux or WSL; if the PC is off or asleep then, it starts once '
            'the PC is back on'
        ),
    )

    start = sub.add_parser(
        'start',
        help='start a waiting `new --at` agent now, or retry a failed one',
    )
    start.add_argument('name', nargs='?', metavar='NAME')
    # Only the Windows timer passes these.
    start.add_argument('--job', default=ANY_JOB, help=argparse.SUPPRESS)
    start.add_argument('--state-dir', help=argparse.SUPPRESS)

    ls = sub.add_parser('ls', help='list agents and their state')
    ls.add_argument('--json', action='store_true')

    step = sub.add_parser(
        'step',
        help='report progress on your own task (run by agents)',
        description=(
            'Shown as a step bar in `fleet ls --json` and the fleet-crew '
            'panel. Inside a fleet agent the name comes from FLEET_AGENT.'
        ),
    )
    step.add_argument('done', type=int, metavar='DONE')
    step.add_argument('total', type=int, metavar='TOTAL')
    step.add_argument('note', nargs='*', metavar='NOTE')
    step.add_argument('--name', help='agent name (default: $FLEET_AGENT)')

    attach = sub.add_parser(
        'attach',
        help='open an agent in a pane beside you',
        description=(
            'Inside tmux, opens the agent in a new pane of the current '
            'window; closing that pane leaves the agent running. Outside '
            'tmux, attaches this terminal to the agent.'
        ),
    )
    attach.add_argument('name', nargs='?', metavar='NAME')

    send = sub.add_parser('send', help='type a message into an agent')
    send.add_argument('name', nargs='?', metavar='NAME')
    send.add_argument('text', nargs='*', metavar='TEXT')

    pr = sub.add_parser(
        'pr',
        help="commit an autopilot agent's work, push it, open a draft PR",
        description=(
            'Commits with the title and body from .fleet/pr.md (AI '
            'attribution lines removed), pushes the branch and runs '
            '`gh pr create --draft`. Refuses if any commit on the branch '
            'carries a Claude/Copilot co-author line.'
        ),
    )
    pr.add_argument('name', nargs='?', metavar='NAME')

    rm = sub.add_parser('rm', help='stop an agent, or cancel a waiting one')
    rm.add_argument('name', nargs='?', metavar='NAME')
    rm.add_argument(
        '--worktree',
        action='store_true',
        help='also remove its worktree',
    )
    rm.add_argument(
        '--branch',
        action='store_true',
        help='also remove its worktree and delete its branch',
    )
    rm.add_argument(
        '--force',
        action='store_true',
        help='remove even with uncommitted or unpushed changes',
    )

    gc = sub.add_parser(
        'gc',
        help='remove worktrees whose PR is merged (dry run by default)',
        description=(
            'Checks every ~/projects/*-worktrees/* dir. A worktree goes when '
            'its branch has a merged PR on GitHub. Always skipped: dirty '
            'worktrees, ones a `fleet ls` agent uses, detached HEADs, '
            'branches with commits newer than the PR. Prints a table and '
            'changes nothing unless --yes is given.'
        ),
    )
    gc.add_argument(
        '--yes',
        action='store_true',
        help=(
            'git worktree remove, then git branch -d in the main clone; '
            'then prune empty *-worktrees dirs and stale worktree entries'
        ),
    )
    gc.add_argument(
        '--force-branches',
        action='store_true',
        help='with --yes: branch -D when -d refuses (squash-merged PRs)',
    )

    hooks = sub.add_parser(
        'hooks',
        help='global agent hooks, so the dashboard sees every session',
        description=(
            'Installs for each agent whose home dir exists. Claude: merges '
            'fleet-hook.sh into ~/.claude/settings.json (one-time backup '
            'kept). Copilot: symlinks ~/.copilot/hooks/fleet.json.'
        ),
    )
    hooks.add_argument(
        'action',
        nargs='?',
        choices=('status', 'install', 'uninstall'),
        default='status',
    )

    sub.add_parser(
        'cockpit',
        help='open the dashboard in the fleet tmux session (Alt+W runs this)',
    )

    radar_parser = sub.add_parser(
        'radar',
        help='rank PRs waiting on your review',
    )
    radar_parser.add_argument(
        '--review',
        action='store_true',
        help='pre-review PRs that have no cached review',
    )
    radar_parser.add_argument(
        '-a',
        '--agent',
        choices=AGENT_KINDS,
        help='reviewer CLI',
    )
    radar_parser.add_argument('--json', action='store_true')

    work = sub.add_parser(
        'work',
        help='firing alarms, your Jira tickets and org repos',
        description=(
            'Fetch every configured work integration (FLEET_GITHUB_ORGS, '
            'FLEET_JIRA_URL, FLEET_AWS_PROFILES). Exits 1 if any source fails.'
        ),
    )
    work.add_argument(
        '--status',
        action='store_true',
        help='show what is configured, without fetching',
    )
    work.add_argument('--json', action='store_true')
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    fleet_args, extra_args = split_agent_args(
        sys.argv[1:] if argv is None else argv,
    )
    parser = build_parser()
    args = parser.parse_args(fleet_args)
    if args.command is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            from fleet.tui import run_dashboard

            return run_dashboard()
        parser.print_help()
        return 0
    handlers = {
        'ls': cmd_ls,
        'step': cmd_step,
        'start': cmd_start,
        'attach': cmd_attach,
        'send': cmd_send,
        'pr': cmd_pr,
        'rm': cmd_rm,
        'radar': cmd_radar,
        'work': cmd_work,
        'cockpit': cmd_cockpit,
        'hooks': cmd_hooks,
        'gc': cmd_gc,
    }
    try:
        if args.command == 'new':
            return cmd_new(args, extra_args)
        return handlers[args.command](args)
    except (ValueError, FileExistsError) as error:
        print(f'fleet: error: {error}', file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        stderr = error.stderr if isinstance(error.stderr, str) else ''
        command = shlex.join(map(str, error.cmd))
        print(
            f'fleet: error: {command} failed: {stderr.strip()}',
            file=sys.stderr,
        )
        return 1
