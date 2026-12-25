"""Bounded W4VE capture consumer. No private runtime files or online proofs."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

from .authority_client import AuthorityUnavailable
from .core_store import Denied


class CaptureGap(AuthorityUnavailable):
    pass


def capture_position(client):
    """Public SDK snapshot only; no cursor migrations or recovery plan writes."""
    try:
        page = client.game_events(0, epoch='', limit=1, chat=True)
    except Exception:
        raise AuthorityUnavailable('W4VE capture reader unavailable') from None
    GameCaptureConsumer._page(page, {'epoch': '', 'cursor': 0})
    tail = page.get('tail')
    if (type(tail) is not int or not page['cursor'] <= tail <= 2 ** 53 - 1
            or page['more'] != (page['cursor'] < tail)):
        raise AuthorityUnavailable('W4VE must expose an atomic journal tail for capture recovery')
    return {'epoch': page['epoch'], 'floor': page['floor'], 'tail': tail}


def cursor_state(db, binding):
    row = db.execute('SELECT epoch,cursor,gap FROM capture_cursor WHERE binding=?', (binding,)).fetchone()
    if row is None:
        raise ValueError('capture binding has no existing cursor')
    if (not isinstance(row[0], str) or (row[0] and not re.fullmatch('[0-9a-f]{32}', row[0]))
            or type(row[1]) is not int or not 0 <= row[1] <= 2 ** 53 - 1 or row[2] not in (0, 1)):
        raise ValueError('invalid capture cursor; preserve it for inspection')
    return {'epoch': row[0], 'cursor': row[1], 'gap': row[2]}


class CaptureRecovery:
    """Local operator workflow. Preview fixes a checkpoint; apply never discards
    events arriving after that checkpoint and never imports historical messages.
    No private W4VE database or producer credential is read or changed.
    """
    def __init__(self, client, path, binding, *, clock=time.time):
        self.client, self.path, self.binding, self.clock = client, Path(path), binding, clock
        if not self.path.is_file() or self.path.is_symlink():
            raise ValueError('existing capture cursor database required')
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            self._state(db)
            db.execute('''CREATE TABLE IF NOT EXISTS capture_recovery_plans (
                id TEXT PRIMARY KEY,binding TEXT NOT NULL,expires INTEGER NOT NULL,preview TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS capture_recovery_log (
                id TEXT PRIMARY KEY,binding TEXT NOT NULL,applied INTEGER NOT NULL,decision TEXT NOT NULL)''')

    def _state(self, db):
        return cursor_state(db, self.binding)

    def _position(self):
        return capture_position(self.client)

    def preview(self):
        position = self._position()
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            old = self._state(db)
            if old['gap'] != 1 or not old['epoch']:
                raise ValueError('only a stopped capture gap can be reconciled')
            now = int(self.clock())
            db.execute('DELETE FROM capture_recovery_plans WHERE expires<?', (now,))
            if db.execute('SELECT COUNT(*) FROM capture_recovery_plans').fetchone()[0] >= 64:
                raise ValueError('capture recovery preview quota reached')
            plan = {'id': uuid.uuid4().hex, 'binding': self.binding, 'expires': now + 300,
                    'previous': old, 'checkpoint': position,
                    'action': 'skip capture history through reviewed checkpoint; retain canonical messages'}
            db.execute('INSERT INTO capture_recovery_plans VALUES (?,?,?,?)',
                       (plan['id'], self.binding, plan['expires'], json.dumps(plan, sort_keys=True)))
        return plan

    def apply(self, plan_id, *, accept_history_loss=False):
        if accept_history_loss is not True or not isinstance(plan_id, str) or not re.fullmatch('[0-9a-f]{32}', plan_id):
            raise ValueError('a reviewed plan and explicit history-loss acknowledgement are required')
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            logged = db.execute('SELECT binding,decision FROM capture_recovery_log WHERE id=?', (plan_id,)).fetchone()
            if logged:
                if logged[0] != self.binding:
                    raise ValueError('capture recovery belongs to another binding')
                return {**json.loads(logged[1]), 'duplicate': True}
            row = db.execute('SELECT preview FROM capture_recovery_plans WHERE id=? AND binding=?', (plan_id, self.binding)).fetchone()
            if row is None:
                raise ValueError('capture recovery preview is missing')
            plan = json.loads(row[0])
        if int(self.clock()) >= plan['expires']:
            raise ValueError('capture recovery preview expired; review a new one')
        position = self._position()
        checkpoint = plan['checkpoint']
        if position['epoch'] != checkpoint['epoch'] or not position['floor'] <= checkpoint['tail'] <= position['tail']:
            raise ValueError('W4VE changed beyond the reviewed checkpoint; review again')
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            # Another local invocation may have applied this exact plan while
            # the public SDK request was in flight. Repeated apply is harmless.
            logged = db.execute('SELECT binding,decision FROM capture_recovery_log WHERE id=?', (plan_id,)).fetchone()
            if logged:
                if logged[0] != self.binding:
                    raise ValueError('capture recovery belongs to another binding')
                return {**json.loads(logged[1]), 'duplicate': True}
            if self._state(db) != plan['previous'] or int(self.clock()) >= plan['expires']:
                raise ValueError('capture cursor changed or preview expired; review again')
            if db.execute('SELECT COUNT(*) FROM capture_recovery_log').fetchone()[0] >= 10000:
                raise ValueError('capture recovery audit quota reached; preserve and archive it first')
            decision = {'applied': True, 'duplicate': False, 'plan': plan_id,
                        'previous': plan['previous'], 'checkpoint': checkpoint,
                        'history_loss_acknowledged': True, 'canonical_messages_changed': False}
            db.execute('UPDATE capture_cursor SET epoch=?,cursor=?,gap=0 WHERE binding=?',
                       (checkpoint['epoch'], checkpoint['tail'], self.binding))
            db.execute('INSERT INTO capture_recovery_log VALUES (?,?,?,?)',
                       (plan_id, self.binding, int(self.clock()), json.dumps(decision, sort_keys=True)))
            db.execute('DELETE FROM capture_recovery_plans WHERE id=?', (plan_id,))
        return decision


class GameCaptureConsumer:
    def __init__(self, client, authority, store, path, channel):
        self.client, self.authority, self.store = client, authority, store
        self.path, self.channel = Path(path), channel
        self.lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.binding = json.dumps([store.community, authority.capture_owner,
                                   authority.capture_origin, channel], separators=(",", ":"))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS capture_cursor (
                binding TEXT PRIMARY KEY, epoch TEXT NOT NULL, cursor INTEGER NOT NULL,
                gap INTEGER NOT NULL, imported INTEGER NOT NULL, skipped INTEGER NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO capture_cursor VALUES (?,'',0,0,0,0)", (self.binding,))

    def status(self):
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            row = db.execute("SELECT epoch,cursor,gap,imported,skipped FROM capture_cursor WHERE binding=?",
                             (self.binding,)).fetchone()
            return dict(zip(("epoch", "cursor", "needs_reconciliation", "imported", "skipped"), row))

    def recovery(self, **options):
        return CaptureRecovery(self.client, self.path, self.binding, **options)

    @staticmethod
    def _page(page, previous):
        try:
            if (page["ok"] is not True or not isinstance(page["epoch"], str)
                    or not re.fullmatch(r"[0-9a-f]{32}", page["epoch"])
                    or type(page["reset"]) is not bool or type(page["more"]) is not bool
                    or type(page["floor"]) is not int or type(page["cursor"]) is not int
                    or not 0 <= page["floor"] <= page["cursor"] <= 2 ** 53 - 1
                    or not isinstance(page["events"], list) or len(page["events"]) > 20):
                raise ValueError()
            cursor = page["floor"] if page["reset"] else previous["cursor"]
            for event in page["events"]:
                if (type(event["cursor"]) is not int or not cursor < event["cursor"] <= page["cursor"]
                        or type(event["schema"]) is not int or event["schema"] != 1
                        or event["kind"] not in ("server.started", "server.stopping", "player.joined", "player.left", "player.chat")
                        or not isinstance(event["boot"], str) or not re.fullmatch(r"[0-9a-f]{32}", event["boot"])
                        or not isinstance(event["id"], str) or not re.fullmatch(r"[0-9a-f]{32}", event["id"])):
                    raise ValueError()
                cursor = event["cursor"]
            if cursor != page["cursor"]:
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise AuthorityUnavailable("invalid W4VE capture page") from None

    def tick(self):
        """One page, at most20 scanned events, with a two-second work budget.

        Message commits precede cursor commits. After a crash, the canonical
        event nonce makes the replay harmless, including after edits/deletes.
        """
        if not self.lock.acquire(blocking=False):
            return self.status()
        try:
            with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                old = db.execute("SELECT epoch,cursor,gap,imported,skipped FROM capture_cursor WHERE binding=?",
                                 (self.binding,)).fetchone()
                if old[2]:
                    raise CaptureGap("game capture cursor requires reconciliation")
                previous = {"epoch": old[0], "cursor": old[1]}
                try:
                    page = self.client.game_events(old[1], epoch=old[0], limit=20, chat=True)
                except Exception:
                    raise AuthorityUnavailable("W4VE capture reader unavailable") from None
                self._page(page, previous)
                if old[0] and (page["epoch"] != old[0] or page["reset"]):
                    db.execute("UPDATE capture_cursor SET gap=1 WHERE binding=?", (self.binding,))
                    db.commit()
                    raise CaptureGap("game capture cursor requires reconciliation")
                cursor = page["floor"] if page["reset"] else old[1]
                imported, skipped, deadline = old[3], old[4], time.monotonic() + 2
                for event in page["events"]:
                    if event["kind"] == "player.chat":
                        try:
                            actor, _ = self.authority.captured_actor(page["epoch"], event["boot"], event["id"], self.channel)
                            self.store.create(actor, self.channel, actor.body, actor.nonce(), already_delivered=True)
                            imported += 1
                        except Denied:
                            # Current denial is not a backlog to replay after
                            # a later grant. Unavailable authority instead retries.
                            skipped += 1
                    cursor = event["cursor"]
                    if time.monotonic() >= deadline:
                        break
                db.execute("UPDATE capture_cursor SET epoch=?,cursor=?,imported=?,skipped=? WHERE binding=?",
                           (page["epoch"], cursor, imported, skipped, self.binding))
            return self.status()
        finally:
            self.lock.release()


def main(argv=None):
    """Run through `w4ve exec-service`; credentials stay in the service env."""
    import argparse
    parser = argparse.ArgumentParser(description='Inspect a stopped capture or review/apply a history-loss checkpoint.')
    parser.add_argument('action', choices=('status', 'doctor', 'preview', 'apply'))
    parser.add_argument('--plan', default='')
    parser.add_argument('--accept-history-loss', action='store_true')
    args = parser.parse_args(argv)
    try:
        from . import config
        from .core_store import identifier
        path = Path(config.PAIRING_CONFIG)
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 16384:
            raise ValueError('local consumer binding required')
        paired = json.loads(path.read_text(encoding='utf-8'))
        if (paired.get('schema') != 1 or paired.get('owner') != 'wavechat-server'
                or paired.get('audience') != 'wavechat' or 'secret' in paired):
            raise ValueError('local consumer binding required')
        channel = identifier(config.CAPTURE_CHANNEL)
        if 'channel:' + channel not in {r['id'] for r in paired['resources']}:
            raise ValueError('capture channel is outside local binding')
        binding = json.dumps([identifier(paired['community']), 'wavechat-server', identifier(paired['instance']), channel], separators=(',', ':'))
        cursor = Path(config.CAPTURE_DB)
        if not cursor.is_file() or cursor.is_symlink():
            raise ValueError('existing capture cursor required')
        if args.action in ('status', 'doctor'):
            # SQLite read-only URI: diagnosis does not create/migrate cursor or
            # audit databases, mint a token, or contact the game authority.
            with closing(sqlite3.connect(cursor.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                result = cursor_state(db, binding)
            if args.action == 'doctor':
                if not config.EVENTS_TOKEN:
                    raise ValueError('explicit service event reader required')
                from w4ve_client import W4VE
                position = capture_position(W4VE(root=config.ROOT, address=config.EVENTS_ADDRESS or None,
                    token=config.EVENTS_TOKEN, timeout=2))
                healthy = result['gap'] == 0 and (not result['epoch'] or
                    (result['epoch'] == position['epoch'] and position['floor'] <= result['cursor'] <= position['tail']))
                result = {'cursor': result, 'journal': position, 'healthy': healthy,
                    'next_action': 'none' if healthy else ('review_preview' if result['gap'] else 'let_consumer_record_gap')}
        else:
            if not config.EVENTS_TOKEN:
                raise ValueError('explicit service event reader required')
            from w4ve_client import W4VE
            reader = W4VE(root=config.ROOT, address=config.EVENTS_ADDRESS or None, token=config.EVENTS_TOKEN, timeout=2)
            recovery = CaptureRecovery(reader, cursor, binding)
            result = recovery.preview() if args.action == 'preview' else recovery.apply(args.plan, accept_history_loss=args.accept_history_loss)
        print(json.dumps({'ok': True, 'action': args.action, 'result': result}, sort_keys=True))
        return 0
    except AuthorityUnavailable as unavailable:
        # These errors are deliberately replaced with static diagnostics at
        # the public-SDK boundary; they cannot contain the HTTP response/token.
        print(json.dumps({'ok': False, 'problem': str(unavailable)}))
    except (ValueError, OSError, KeyError, TypeError, AttributeError, ImportError, sqlite3.Error):
        print(json.dumps({'ok': False, 'problem': 'check local pairing, reader grant, cursor storage and reviewed plan; no recovery applied'}))
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
