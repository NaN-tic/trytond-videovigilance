# This file is part videovigilance module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
import hmac
import secrets
from datetime import datetime

from sql import Literal
from trytond import backend
from trytond.exceptions import UserError
from trytond.i18n import gettext
from trytond.model import Check, DeactivableMixin, ModelSQL, ModelView, Unique, fields
from trytond.modules.xgettext import _
from trytond.pool import Pool
from trytond.pyson import Bool, Eval
from trytond.transaction import Transaction, check_access, without_check_access
from trytond.wizard import Button, StateAction, StateView, Wizard

from . import secret

PASSWORD_PLACEHOLDER = 'x' * 10
STATUSES = [
    ('unknown', "Unknown"),
    ('online', "Online"),
    ('offline', "Offline"),
    ]

# A move command stops by itself after this long unless it is renewed, so a lost
# connection can never leave the camera running.
PTZ_HOLD_S = 2.0

# Largest heartbeat frame accepted (bytes). The service sends a small JPEG.
MAX_HEARTBEAT_FRAME = 1024 * 1024
DEVICE_TEXT_MAX = 100
# Camera field, what the camera calls it over ONVIF, and whether it only fills a blank.
DEVICE_FIELDS = (
    ('manufacturer', 'manufacturer', True), ('device_model', 'model', True),
    ('firmware_version', 'firmware', False), ('serial_number', 'serial', False),
    ('hardware_id', 'hardware', False))


def is_frame(data):
    "Whether `data` is a JPEG small enough to be kept as the latest picture of a camera."
    return (isinstance(data, bytes) and 0 < len(data) <= MAX_HEARTBEAT_FRAME
        and data.startswith(b'\xff\xd8'))


class Location(DeactivableMixin, ModelSQL, ModelView):
    "Ubicació de videovigilància"
    __name__ = 'videovigilance.location'
    name = fields.Char("Name", required=True)
    camera_heartbeat_interval = fields.Integer(
        "Camera Heartbeat Interval (s)", required=True,
        domain=[('camera_heartbeat_interval', '>=', 5)],
        help="Every how many seconds the service checks that each camera responds and delivers "
             "video.")
    camera_heartbeat_failures = fields.Integer(
        "Failed Checks Before Alerting", required=True,
        domain=[('camera_heartbeat_failures', '>=', 1)],
        help="Consecutive failed checks before a camera is considered down and an alert is "
             "raised. Avoids false alerts caused by brief outages.")
    service_heartbeat_interval = fields.Integer(
        "Service Heartbeat Interval (s)", required=True,
        domain=[('service_heartbeat_interval', '>=', 5)],
        help="Every how many seconds the detection service communicates with Tryton.")
    service_heartbeat_misses = fields.Integer(
        "Missed Heartbeats Before Alerting", required=True,
        domain=[('service_heartbeat_misses', '>=', 1)],
        help="Missed heartbeats, in addition to the one that is due, before warning that the "
             "service does not respond: the service is considered down once the interval times "
             "(heartbeats + 1) has passed. It is checked at every interval.")
    service_status = fields.Selection(STATUSES, "Service Status", required=True, readonly=True)
    service_last_seen = fields.DateTime("Last Service Heartbeat", readonly=True)
    watchdog_checked_at = fields.DateTime("Last Review", readonly=True)
    watchdog_grace_from = fields.DateTime("Grace From", readonly=True)

    @classmethod
    def __register__(cls, module_name):
        names = ('camera_heartbeat_interval', 'camera_heartbeat_failures',
            'service_heartbeat_interval', 'service_heartbeat_misses')
        existing = backend.TableHandler.table_exist(cls._table)
        handler = cls.__table_handler__(module_name)
        added = [name for name in names if existing and not handler.column_exist(name)]
        state_added = [name for name in ('service_status', 'service_last_seen')
            if existing and not handler.column_exist(name)]
        eligible_columns = existing and all(handler.column_exist(name)
            for name in ('active', 'service_token_encrypted'))
        Configuration = Pool().get('videovigilance.configuration')
        config_exists = backend.TableHandler.table_exist(Configuration._table)
        if config_exists:
            config_handler = Configuration.__table_handler__(module_name)
            added = [name for name in added if config_handler.column_exist(name)]
            state_added = [name for name in state_added if config_handler.column_exist(name)]
        else:
            added = []
            state_added = []
        super().__register__(module_name)
        if added:
            cursor = Transaction().connection.cursor()
            config = Configuration.__table__()
            location = cls.__table__()
            cursor.execute(*config.select(*[getattr(config, name) for name in added],
                    order_by=[config.id], limit=1))
            row = cursor.fetchone()
            if row:
                for name, value in zip(added, row):
                    if value is not None:
                        cursor.execute(*location.update([getattr(location, name)], [value]))
        if state_added and eligible_columns:
            cursor = Transaction().connection.cursor()
            config = Configuration.__table__()
            location = cls.__table__()
            cursor.execute(*location.select(location.id, where=(
                        (location.active == True)
                        & (location.service_token_encrypted != None)
                        & (location.service_token_encrypted != '')), limit=2))
            eligible = cursor.fetchall()
            if len(eligible) == 1:
                cursor.execute(*config.select(
                        *[getattr(config, name) for name in state_added],
                        order_by=[config.id], limit=1))
                row = cursor.fetchone()
                if row:
                    values = [(name, value) for name, value in zip(state_added, row)
                        if value is not None]
                    if values:
                        cursor.execute(*location.update(
                                [getattr(location, name) for name, _ in values],
                                [value for _, value in values],
                                where=location.id == eligible[0][0]))

    @staticmethod
    def default_camera_heartbeat_interval():
        return 5

    @staticmethod
    def default_camera_heartbeat_failures():
        return 1

    @staticmethod
    def default_service_heartbeat_interval():
        return 5

    @staticmethod
    def default_service_heartbeat_misses():
        return 1

    @staticmethod
    def default_service_status():
        return 'unknown'
    @classmethod
    def lock_for_heartbeat(cls, locations):
        cls.lock(locations)
        transaction = Transaction()
        for location in locations:
            location._local_cache.pop(location.id, None)
            for cache in transaction.cache.values():
                if cls.__name__ in cache:
                    cache[cls.__name__].pop(location.id, None)



    service_token_encrypted = fields.Char("Encrypted Service Token", readonly=True, strip=False)
    service_language = fields.Many2One(
        'ir.lang', "Service Language", domain=[('translatable', '=', True)],
        help="Language used for notifications generated by this location's detection service.")
    address = fields.Text("Address")
    notes = fields.Text("Notes")
    cameras = fields.One2Many(
        'videovigilance.camera', 'location', "Cameras")
    managers = fields.One2Many(
        'videovigilance.location.manager', 'location', "Managers",
        help="People called when a person alarm goes off on a camera of this location. They are "
             "all called at once.")
    service_token = fields.Function(
        fields.Char(
            "Service Token", readonly=True, strip=False,
            help="Copy this key to TRYTON_API_TOKEN on this location's Raspberry Pi. "
                 "Generating a new key immediately invalidates the previous one."),
        'get_service_token')

    @classmethod
    def authenticate_service_token(cls, token):
        # The token is "<location id>.<secret>": the id finds the row, Fernet is not searchable.
        location_id = token.partition('.')[0] if isinstance(token, str) and token.isascii() else ''
        if not location_id.isdigit():
            return None
        with without_check_access():
            location, = cls.search([('id', '=', int(location_id)), ('active', '=', True)]) or [None]
            if location and location.service_token_encrypted and hmac.compare_digest(
                    secret.decrypt(location.service_token_encrypted), token):
                return location
        return None

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._order = [('name', 'ASC'), ('id', 'ASC')]
        cls._buttons.update(
            generate_service_token={
                'invisible': (Eval('id', -1) < 0) | ~Eval('active'),
                'depends': ['id', 'active']},
            revoke_service_token={
                'invisible': Eval('id', -1) < 0, 'depends': ['id']},
            show_service_token={
                'invisible': Eval('id', -1) < 0, 'depends': ['id']})

    @classmethod
    @ModelView.button_action('videovigilance.wizard_location_service_token')
    def show_service_token(cls, locations):
        pass

    @classmethod
    def get_service_token(cls, locations, name):
        with without_check_access():
            return {location.id: (
                    secret.decrypt(location.service_token_encrypted)
                    if location.service_token_encrypted else None)
                for location in locations}

    @classmethod
    @ModelView.button
    def generate_service_token(cls, locations):
        with without_check_access():
            cls.lock(locations)
            for location in locations:
                if location.active:
                    token = '%d.%s' % (location.id, secrets.token_urlsafe(32))
                    cls.write([location], {'service_token_encrypted': secret.encrypt(token)})

    @classmethod
    @ModelView.button
    def revoke_service_token(cls, locations):
        with without_check_access():
            cls.lock(locations)
            cls.write(locations, {'service_token_encrypted': None})


class Camera(DeactivableMixin, ModelSQL, ModelView):
    "Càmera de videovigilància"
    __name__ = 'videovigilance.camera'

    name = fields.Char("Name", required=True)
    code = fields.Char(
        "Code", required=True,
        help="Unique and stable identifier of the camera.")
    location = fields.Many2One(
        'videovigilance.location', "Location", required=True, ondelete='RESTRICT',
        help="Where the camera is. The managers of the location are the ones called when a person "
             "alarm goes off.")
    manufacturer = fields.Char("Manufacturer")
    device_model = fields.Char("Model")
    firmware_version = fields.Char(
        "Firmware Version", readonly=True,
        help="Reported by the camera over ONVIF, through the detection service.")
    serial_number = fields.Char("Serial Number", readonly=True)
    hardware_id = fields.Char("Hardware Version", readonly=True)
    host = fields.Char(
        "Host", required=True,
        help="IP address or DNS name, without protocol, port or credentials.")
    rtsp_port = fields.Integer(
        "RTSP Port", required=True,
        domain=[('rtsp_port', '>=', 1), ('rtsp_port', '<=', 65535)])
    stream_path = fields.Char(
        "Main Stream", required=True,
        help="Relative RTSP path, for example stream1. Without credentials.")
    secondary_stream_path = fields.Char(
        "Secondary Stream",
        help="Optional relative RTSP path, for example stream2.")
    username = fields.Char("Camera User")
    password = fields.Function(
        fields.Char(
            "Password", strip=False,
            help="Password of the camera. It is stored encrypted and cannot be read back; leave "
                 "it as it is to keep it."),
        'get_password', setter='set_password')
    password_encrypted = fields.Char(
        "Encrypted Password", readonly=True, strip=False)
    onvif_enabled = fields.Boolean("ONVIF Enabled")
    onvif_port = fields.Integer(
        "ONVIF Port",
        states={
            'required': Bool(Eval('onvif_enabled')),
            'invisible': ~Bool(Eval('onvif_enabled')),
            },
        domain=['OR', ('onvif_port', '=', None),
            [('onvif_port', '>=', 1), ('onvif_port', '<=', 65535)]])
    ptz = fields.Boolean("PTZ Supported")
    detect_persons = fields.Boolean(
        "Person Detection",
        help="Creates an event when there is a person in the image, moving or not.")
    detect_motion = fields.Boolean(
        "Motion Detection",
        help="Creates an event when a person moves in the image. A person standing still does not "
             "create one.")
    rotation = fields.Selection(
        [('0', "0°"), ('90', "90°"), ('180', "180°"), ('270', "270°")],
        "Image Rotation", required=True,
        help="Rotation to apply to the image so that people appear upright (e.g. 180° if the "
             "camera is mounted upside down).")
    notes = fields.Text("Notes")
    status = fields.Selection(
        STATUSES, "Status", required=True, readonly=True,
        help="Status of the camera according to the detection service (camera heartbeat). It "
             "stays until the next heartbeat.")
    status_changed_at = fields.DateTime("Status Since", readonly=True)
    status_checked_at = fields.DateTime("Last Check", readonly=True)
    status_detail = fields.Char("Status Detail", readonly=True)
    frame = fields.Binary(
        "Last Frame", readonly=True,
        help="Last image the detection service sent with the heartbeat. It is kept even if the "
             "camera goes down. It is stored in the table and not in the file store: it changes "
             "at every heartbeat.")
    frame_at = fields.DateTime("Frame Time", readonly=True)
    ptz_moved_at = fields.DateTime(
        "Last Movement", readonly=True,
        help="When the last movement of the camera was ordered from the web. For a few seconds no "
             "notices of events of this camera are sent, because when it moves the whole scene "
             "shifts and looks like motion.")

    @classmethod
    def __setup__(cls):
        super().__setup__()
        table = cls.__table__()
        cls._sql_constraints += [
            ('code_unique', Unique(table, table.code),
                'videovigilance.msg_camera_code_unique'),
            ('detection_required', Check(
                    table, (table.detect_persons == Literal(True))
                    | (table.detect_motion == Literal(True))),
                'videovigilance.msg_camera_detection_required'),
            ]
        cls._order = [('name', 'ASC'), ('id', 'ASC')]
        cls._buttons.update(
            open_alarms={'invisible': Eval('id', -1) < 0, 'depends': ['id']})

    @classmethod
    @ModelView.button_action('videovigilance.wizard_camera_open_alarms')
    def open_alarms(cls, cameras):
        pass

    @classmethod
    def __register__(cls, module):
        super().__register__(module)
        table_h = cls.__table_handler__(module)
        table_h.drop_column('password_secret')

    @classmethod
    def get_password(cls, cameras, name):
        with without_check_access():
            return {
                c.id: PASSWORD_PLACEHOLDER if c.password_encrypted else None
                for c in cls.browse(cameras)}

    @classmethod
    def set_password(cls, cameras, name, value):
        if value == PASSWORD_PLACEHOLDER:
            return
        token = secret.encrypt(value) if value else None
        with without_check_access():
            cls.write(cameras, {'password_encrypted': token})

    @classmethod
    def service_config(cls, location):
        "Active cameras of this location, with their credentials."
        with without_check_access():
            return [{
                    'id': c.id, 'code': c.code, 'host': c.host,
                    'rtsp_port': c.rtsp_port, 'stream_path': c.stream_path,
                    'secondary_stream_path': c.secondary_stream_path or None,
                    'username': c.username,
                    'password': (secret.decrypt(c.password_encrypted)
                        if c.password_encrypted else None),
                    'rotation': int(c.rotation), 'ptz': bool(c.ptz),
                    'onvif_enabled': bool(c.onvif_enabled),
                    'onvif_port': c.onvif_port or None,
                    'detect_persons': bool(c.detect_persons),
                    'detect_motion': bool(c.detect_motion),
                    } for c in cls.search([
                            ('active', '=', True), ('location', '=', location)])]

    @classmethod
    def store_frame(cls, camera_id, frame):
        "Keep the JPEG `frame` as the latest picture of the camera; False if there is none."
        with without_check_access():
            cameras = cls.search([('id', '=', camera_id)])
            if not cameras:
                return False
            cls.write(cameras, {'frame': frame, 'frame_at': datetime.now()})
        return True

    @classmethod
    def for_web(cls, code):
        "The active camera with this code, or None."
        with without_check_access():
            cameras = cls.search([('code', '=', code), ('active', '=', True)], limit=1)
        return cameras[0] if cameras else None

    @property
    def ptz_available(self):
        return bool(self.ptz and self.onvif_enabled and self.username
            and self.password_encrypted)

    def ptz_move(self, dx, dy, speed, user=None):
        """Ask the service to start moving towards (dx, dy) as seen on screen; speed 0 to 1.

        Raises live.ServiceOffline if the detection service, which is the one that
        reaches the camera, is not connected.
        """
        from . import live
        mailbox = live.mailbox()
        # The picture from before the camera starts to move, if someone is watching.
        frame = mailbox.peek(self.id)
        mailbox.send(self.id, {
                'op': 'move', 'dx': dx, 'dy': dy, 'speed': speed, 'seconds': PTZ_HOLD_S})
        self._note_movement()
        Pool().get('videovigilance.event').record_command(self, user, dx, dy, frame)

    def ptz_stop(self):
        from . import live
        live.mailbox().send(self.id, {'op': 'stop'})
        self._note_movement()
        Pool().get('videovigilance.event').record_stop(self)

    def _note_movement(self):
        "Event notices are muted for a while after this (see Event.notify)."
        with without_check_access():
            type(self).write([self], {'ptz_moved_at': datetime.now()})

    @staticmethod
    def default_rtsp_port():
        return 554

    @staticmethod
    def default_status():
        return 'unknown'

    @staticmethod
    def _device_values(camera, device):
        """Values to write from what the camera reports about itself over ONVIF.

        Brand and model only fill the blanks: what someone typed is never overwritten.
        Firmware, serial and hardware are the camera's own and are always kept up to date.
        """
        if not isinstance(device, dict):
            return {}
        values = {}
        for field, key, only_if_blank in DEVICE_FIELDS:
            value = device.get(key)
            value = value.strip()[:DEVICE_TEXT_MAX] if isinstance(value, str) else ''
            current = getattr(camera, field)
            if value and value != current and not (only_if_blank and current):
                values[field] = value
        return values

    @classmethod
    def apply_heartbeat(cls, reports, now):
        """Records the status reported by the service for each camera.

        reports: [{'code', 'online', 'detail', 'frame', 'device'}]; 'frame' is an
        optional JPEG (bytes), the camera's latest picture, kept as is until
        the next one arrives; 'device' is what the camera says about itself over
        ONVIF ({'manufacturer', 'model', 'firmware', 'serial', 'hardware'}).
        Returns notices for status changes: outage and recovery (no notice when
        changing from "unknown" to "online").
        """
        from .push import local_time
        notices = []
        with without_check_access():
            reports = [r for r in reports
                if isinstance(r, dict) and isinstance(r.get('code'), str)]
            cameras = {c.code: c for c in cls.search(
                    [('code', 'in', [r['code'] for r in reports])])}
            for report in reports:
                camera = cameras.get(report['code'])
                if camera is None:
                    continue
                status = 'online' if report.get('online') else 'offline'
                detail = str(report.get('detail') or '').strip()[:200]
                values = {'status_checked_at': now, 'status_detail': detail}
                frame = report.get('frame')
                if is_frame(frame):
                    values.update(frame=frame, frame_at=now)
                values.update(cls._device_values(camera, report.get('device')))
                if status != camera.status:
                    values.update(status=status, status_changed_at=now)
                    if status == 'offline':
                        notices.append({
                                'type': 'camera_offline', 'camera': camera.id,
                                'body': _('%(camera)s · %(detail)s · since %(time)s') % {
                                    'camera': camera.name,
                                    'detail': detail or _('no response'),
                                    'time': local_time(now),
                                    },
                                })
                    elif camera.status == 'offline':
                        notices.append({
                                'type': 'camera_online', 'camera': camera.id,
                                'body': _('%(camera)s · connected again · %(time)s') % {
                                    'camera': camera.name, 'time': local_time(now)},
                                })
                cls.write([camera], values)
        return notices

    @staticmethod
    def default_rotation():
        return '0'

    @staticmethod
    def default_stream_path():
        return 'stream1'

    @staticmethod
    def default_onvif_enabled():
        return False

    @staticmethod
    def default_onvif_port():
        return 2020

    @staticmethod
    def default_ptz():
        return False

    @staticmethod
    def default_detect_persons():
        return True

    @staticmethod
    def default_detect_motion():
        return True


class ServiceTokenView(ModelView):
    "Location service credential"
    __name__ = 'videovigilance.location.service_token.view'

    token = fields.Char("Service Token", readonly=True, strip=False)


class ShowServiceToken(Wizard):
    "Show the location's service credential for copying"
    __name__ = 'videovigilance.location.show_service_token'

    start = StateView('videovigilance.location.service_token.view',
        'videovigilance.location_service_token_view_form', [
            Button("Close", 'end', 'tryton-close', default=True),
            ])

    def default_start(self, fields):
        Location = Pool().get('videovigilance.location')
        location_id = Transaction().context.get('active_id')
        if Transaction().context.get('active_model') != Location.__name__ or not location_id:
            raise UserError(gettext('videovigilance.msg_location_required'))
        with check_access():
            values, = Location.read([location_id], ['service_token'])
        return {'token': values['service_token']}

    @classmethod
    def execute(cls, session_id, data, state_name):
        # The client can send view values back when closing. Never persist the token in
        # ir.session.wizard, including if the client modifies the displayed value.
        data = {name: {key: value for key, value in values.items() if key != 'token'}
            if name == 'start' else values for name, values in data.items()}
        return super().execute(session_id, data, state_name)


class OpenAlarms(Wizard):
    "Open the camera's alarms in the web app"
    __name__ = 'videovigilance.camera.open_alarms'
    start_state = 'open'
    open = StateAction('videovigilance.act_camera_alarms_url')

    def do_open(self, action):
        from .voyager import application
        Camera = Pool().get('videovigilance.camera')
        if self.model is not Camera or self.record is None:
            raise UserError(gettext('videovigilance.msg_camera_required'))
        web = application()
        if web is None:
            raise UserError(gettext('videovigilance.msg_web_not_configured'))
        action['url'] = web.url('camera/%d' % self.record.id)
        return action, {}
