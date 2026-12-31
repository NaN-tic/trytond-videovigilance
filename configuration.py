# This file is part videovigilance module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
import logging
import time
from datetime import datetime, timedelta

from trytond import backend
from trytond.modules.xgettext import _
from trytond.model import ModelSingleton, ModelSQL, ModelView, fields
from trytond.pool import Pool, PoolMeta
from trytond.pyson import Bool, Eval
from trytond.transaction import Transaction, TransactionError, without_check_access
from trytond.worker import run_task


logger = logging.getLogger(__name__)

# If the watchdog has not run for this long (or 3 intervals), Tryton was stopped: we
# cannot tell whether the service has gone silent, so it is given a grace period.
WATCHDOG_GAP = timedelta(seconds=30)
STARTUP_GRACE = timedelta(seconds=60)
# How long one run of the watchdog keeps checking (the cron starts a new run each minute).
WATCH_SPAN_S = 55


class Configuration(ModelSingleton, ModelSQL, ModelView):
    "Configuració de videovigilància"
    __name__ = 'videovigilance.configuration'

    alarm_armed = fields.Boolean(
        "Alarm Armed",
        help="If disabled, events are recorded anyway but no notice is sent.")
    alarm_changed_at = fields.DateTime("Last Change", readonly=True)
    alarm_changed_by = fields.Many2One(
        'res.user', "Changed By", readonly=True, ondelete='SET NULL')

    ptz_quiet_seconds = fields.Integer(
        "Notice Silence When the Camera Moves (s)", required=True,
        domain=[('ptz_quiet_seconds', '>=', 0)],
        help="Seconds during which no notices of events of a camera are sent after it has been "
             "moved from the web: when it moves, the whole scene shifts and the detector takes it "
             "for motion. Events are recorded anyway. 0 to never silence.")
    yeastar_pbx = fields.Many2One(
        'yeastar.pbx', "Yeastar PBX", ondelete='SET NULL',
        help="PBX that makes the calls to the managers. Without a PBX nobody is called.")
    yeastar_caller = fields.Char(
        "Caller Number",
        states={'required': Bool(Eval('yeastar_pbx'))},
        help="Number of the PBX the calls are made from: an extension, an IVR, a ring group or a "
             "queue. If it is an extension, that extension rings first.")
    call_cooldown = fields.Integer(
        "Wait Between Calls (s)", required=True,
        domain=[('call_cooldown', '>=', 0)],
        help="After calling the managers of a location they are not called again until this time "
             "has passed (failed calls do not count). 0 to call at every alarm.")
    call_voice = fields.Boolean(
        "Read the Alarm Aloud",
        help="The PBX calls the manager and reads the alarm (location, camera, time and persons), "
             "generated with Google Text-to-Speech. If the voice cannot be generated or played, "
             "the call is made anyway (it only rings).")
    call_voice_name = fields.Char(
        "Voice", states={'required': Bool(Eval('call_voice'))},
        help="Name of the Google Text-to-Speech voice, e.g. es-ES-Standard-A; the language comes "
             "from the name. GOOGLE_APPLICATION_CREDENTIALS is required in the trytond "
             "environment.")
    yeastar_dial_permission = fields.Char(
        "Extension with Dial Permission", states={'required': Bool(Eval('call_voice'))},
        help="Extension of the PBX that has permission for external calls: the PBX uses it to "
             "call the managers when the alarm is read.")

    @classmethod
    def __register__(cls, module_name):
        existing = backend.TableHandler.table_exist(cls._table)
        handler = cls.__table_handler__(module_name)
        legacy = [name for name in (
                'camera_heartbeat_interval', 'camera_heartbeat_failures',
                'service_heartbeat_interval', 'service_heartbeat_misses', 'service_status')
            if existing and handler.column_exist(name)]
        super().__register__(module_name)
        for name in legacy:
            handler.not_null_action(name, action='remove')

    @staticmethod
    def default_alarm_armed():
        return True


    @staticmethod
    def default_ptz_quiet_seconds():
        return 10

    @staticmethod
    def default_call_cooldown():
        return 300

    @staticmethod
    def default_call_voice_name():
        return 'es-ES-Standard-A'

    @classmethod
    def is_armed(cls):
        with without_check_access():
            configuration = cls.get_singleton()
        if configuration is None:
            return cls.default_alarm_armed()
        return bool(configuration.alarm_armed)

    @staticmethod
    def _stamp(values):
        values['alarm_changed_at'] = datetime.now()
        values['alarm_changed_by'] = Transaction().user or None

    @classmethod
    def create(cls, vlist):
        vlist = [dict(values) for values in vlist]
        for values in vlist:
            if 'alarm_armed' in values:
                cls._stamp(values)
        return super().create(vlist)

    @classmethod
    def write(cls, *args):
        actions = iter(args)
        args = []
        for configurations, values in zip(actions, actions):
            if 'alarm_armed' in values:
                values = dict(values)
                cls._stamp(values)
            args.extend((configurations, values))
        super().write(*args)

    @classmethod
    def set_alarm(cls, armed):
        "Arms or disarms the alarm; records who changed it and when."
        with without_check_access():
            configuration = cls.get_singleton()
            if configuration is None:
                cls.create([{'alarm_armed': bool(armed)}])
            elif bool(configuration.alarm_armed) != bool(armed):
                cls.write([configuration], {'alarm_armed': bool(armed)})

    @staticmethod
    def _send(notices):
        "A notification failure must never prevent recording the status."
        from .push import notify_users
        try:
            notify_users(notices)
        except Exception:
            logger.exception("No s'han pogut enviar els avisos de salut")

    @classmethod
    def service_heartbeat(cls, location, cameras):
        "Record the authenticated location's heartbeat and return its intervals."
        from .push import local_time
        pool = Pool()
        Camera = pool.get('videovigilance.camera')
        Location = pool.get('videovigilance.location')
        with without_check_access():
            Location.lock_for_heartbeat([location])
            now = datetime.now()
            location = Location(location.id)
            recovered = location.service_status == 'offline'
            Location.write([location], {
                    'service_status': 'online', 'service_last_seen': now})
            notices = Camera.apply_heartbeat(
                cameras if isinstance(cameras, list) else [], now)
            if recovered:
                notices.append({
                        'type': 'service_up',
                        'body': _('%(location)s (#%(id)s) · Communicating again · %(time)s') % {
                            'location': location.name, 'id': location.id, 'time': local_time(now)},
                        })
            reply = {
                'camera_interval': location.camera_heartbeat_interval,
                'camera_failures': location.camera_heartbeat_failures,
                'service_interval': location.service_heartbeat_interval,
                }
        cls._send(notices)
        return reply

    @classmethod
    def check_service(cls):
        """Service heartbeat watchdog (periodic task, started every minute).

        Only Tryton can detect that the service has gone silent: if the service
        cannot reach Tryton, it has no other channel to notify the user. A cron job
        cannot run more often than once a minute, so each run checks once per service
        interval until a few seconds before the next run: the silence is noticed in
        about one interval.
        """
        transaction = Transaction()
        deadline = time.monotonic() + WATCH_SPAN_S
        while True:
            extras = {}
            while True:
                try:
                    with transaction.new_transaction(**extras):
                        interval = cls._check_service_once()
                    break
                except TransactionError as error:
                    error.fix(extras)
            # Each pass is kept (and its notice sent) without waiting for the end of the run.
            while transaction.tasks:
                run_task(Pool(), transaction.tasks.pop())
            if time.monotonic() + interval >= deadline:
                return
            time.sleep(interval)

    @classmethod
    def _check_service_once(cls):
        "One check of the watchdog. Returns the seconds to wait before the next one."
        from .push import local_time
        Location = Pool().get('videovigilance.location')
        notices = []
        with without_check_access():
            locations = Location.search([
                    ('active', '=', True), ('service_token_encrypted', '!=', None)],
                order=[('id', 'ASC')])
            Location.lock_for_heartbeat(locations)
            now = datetime.now()
            locations = [location for location in locations
                if location.active and location.service_token_encrypted]
            interval = min((location.service_heartbeat_interval for location in locations),
                default=Location.default_service_heartbeat_interval())
            for location in locations:
                values = {'watchdog_checked_at': now}
                checked = location.watchdog_checked_at
                if (checked is None or now - checked > max(
                            WATCHDOG_GAP,
                            timedelta(seconds=3 * location.service_heartbeat_interval))):
                    values['watchdog_grace_from'] = now
                    grace = now
                else:
                    grace = location.watchdog_grace_from
                last_seen = location.service_last_seen
                reference = max(last_seen, grace) if last_seen and grace else last_seen or grace
                limit = timedelta(seconds=location.service_heartbeat_interval
                    * (location.service_heartbeat_misses + 1))
                if grace and (not last_seen or last_seen < grace):
                    limit = max(limit, STARTUP_GRACE)
                if (reference and now - reference > limit
                        and location.service_status != 'offline'):
                    values['service_status'] = 'offline'
                    notices.append({
                            'type': 'service_down',
                            'body': _('%(location)s (#%(id)s) · No heartbeat since %(time)s. '
                                'The cameras are not being monitored.') % {
                                'location': location.name, 'id': location.id,
                                'time': local_time(last_seen or grace)},
                            })
                Location.write([location], values)
        cls._send(notices)
        return interval


class Cron(metaclass=PoolMeta):
    __name__ = 'ir.cron'

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls.method.selection.append((
                'videovigilance.configuration|check_service',
                "Watch the Video Surveillance Service Heartbeat"))
