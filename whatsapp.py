"""Outbound-only HTTPS transport for the advisor's Twilio WhatsApp number."""

import hashlib
import json
import os
import re
from collections.abc import Mapping
from email.utils import parsedate_to_datetime

import requests

from common import now, stamp


_API_ROOT = 'https://api.twilio.com/2010-04-01/Accounts'
_E164 = re.compile(r'\+[1-9][0-9]{1,14}')
_SID = r'[0-9a-fA-F]{32}'
_MESSAGE_SID = re.compile(fr'(?:SM|MM){_SID}')
_BODY_LIMIT = 1600
INCOMING_MAX_AGE = 30 * 60
TEMPLATE_NAMES = ('daily', 'weekly', 'cheap', 'alert')


class WhatsAppError(RuntimeError):
    """Provider errors with credential-safe diagnostic information."""

    def __init__(self, message, *, status=None, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def _configured(name, value, pattern):
    value = value.strip()
    if not re.fullmatch(pattern, value):
        raise WhatsAppError(f'Set a valid {name} in the Pi settings')
    return value


def _error_code(payload):
    if isinstance(payload, dict):
        value = payload.get('code', payload.get('error_code'))
        if type(value) is int and 0 < value < 1000000:
            return value
    return None


class TwilioWhatsApp:
    """Use a single Twilio sender and a single permitted recipient."""

    def __init__(self, account_sid, api_key_sid, api_key_secret, sender, recipient, templates=None):
        account = _configured('TWILIO_ACCOUNT_SID', account_sid, fr'AC{_SID}')
        key = _configured('TWILIO_API_KEY_SID', api_key_sid, fr'SK{_SID}')
        secret = api_key_secret.strip()
        if not secret or any(ord(char) < 33 or ord(char) > 126 for char in secret):
            raise WhatsAppError('Set a valid TWILIO_API_KEY_SECRET in the Pi settings')
        self._auth = (key, secret)
        self._url = f'{_API_ROOT}/{account}/Messages.json'
        self._sender = 'whatsapp:' + _configured('WHATSAPP_FROM', sender, _E164)
        self._recipient = 'whatsapp:' + _configured('WHATSAPP_TO', recipient, _E164)
        if self._sender == self._recipient:
            raise WhatsAppError('Use different WhatsApp sender and recipient numbers')
        self._templates = dict(templates or {})

    @property
    def subscription_key(self):
        identity = f'{self._url}/{self._sender}/{self._recipient}'
        return 'whatsapp_subscription:' + hashlib.sha256(identity.encode()).hexdigest()

    @classmethod
    def from_env(cls):
        return cls(os.getenv('TWILIO_ACCOUNT_SID', ''), os.getenv('TWILIO_API_KEY_SID', ''),
                   os.getenv('TWILIO_API_KEY_SECRET', ''), os.getenv('WHATSAPP_FROM', ''),
                   os.getenv('WHATSAPP_TO', ''),
                   {name: os.getenv(f'WHATSAPP_{name.upper()}_CONTENT_SID', '') for name in TEMPLATE_NAMES})

    def _template_sid(self, name):
        if name not in TEMPLATE_NAMES:
            raise WhatsAppError('Unknown WhatsApp notification template')
        return _configured(f'WHATSAPP_{name.upper()}_CONTENT_SID', self._templates.get(name, ''), fr'HX{_SID}')

    def require_templates(self):
        """Check required local template IDs before enabling scheduled delivery."""
        for name in TEMPLATE_NAMES:
            self._template_sid(name)

    def _request(self, method, **kwargs):
        try:
            response = method(self._url, auth=self._auth, timeout=(5, 15),
                              allow_redirects=False, **kwargs)
        except requests.RequestException:
            raise WhatsAppError('Could not reach the Twilio Messages API') from None

        try:
            payload = response.json()
        except ValueError:
            payload = None
        status = response.status_code
        if not 200 <= status < 300:
            code = _error_code(payload)
            detail = f', Twilio code {code}' if code is not None else ''
            raise WhatsAppError(f'Twilio Messages API returned HTTP {status}{detail}', status=status, code=code)
        if not isinstance(payload, dict):
            raise WhatsAppError('Twilio Messages API returned an invalid response', status=status)
        return payload

    def incoming(self, at=None):
        """Return recent received text messages from the configured phone, oldest first."""
        timestamp = stamp(at or now())
        # DateSent can be absent on incoming records without a webhook. Use
        # the provider's date_created to check age, not a DateSent filter.
        payload = self._request(requests.get, params={
            'From': self._recipient, 'To': self._sender, 'PageSize': 50,
        })
        messages = payload.get('messages')
        if not isinstance(messages, list):
            raise WhatsAppError('Twilio Messages API did not return a message list')
        accepted = {}
        for message in messages:
            if (not isinstance(message, dict) or message.get('direction') != 'inbound'
                    or message.get('status') not in (None, 'received')
                    or message.get('from') != self._recipient or message.get('to') != self._sender):
                continue
            sid, body = message.get('sid'), message.get('body')
            if not isinstance(sid, str) or not _MESSAGE_SID.fullmatch(sid):
                continue
            if not isinstance(body, str) or not body.strip() or len(body) > _BODY_LIMIT:
                continue
            try:
                received = stamp(parsedate_to_datetime(message.get('date_created') or ''))
            except (ValueError, TypeError, OverflowError):
                continue
            if 0 <= timestamp - received <= INCOMING_MAX_AGE:
                accepted[sid] = dict(sid=sid, body=body.strip(), received=received)
        return sorted(accepted.values(), key=lambda message: (message['received'], message['sid']))

    def send(self, *, body=None, template=None, variables=None):
        """Submit a reply or template and return its SID once accepted by Twilio."""
        if (body is None) == (template is None) or (body is not None and variables is not None):
            raise WhatsAppError('Send a WhatsApp reply or template separately')
        data = {'From': self._sender, 'To': self._recipient}
        if body is not None:
            if not isinstance(body, str) or not 1 <= len(body.strip()) <= _BODY_LIMIT:
                raise WhatsAppError('WhatsApp reply must contain 1 to 1600 characters')
            data['Body'] = body.strip()
        else:
            data['ContentSid'] = self._template_sid(template)
            if variables is not None:
                if not isinstance(variables, Mapping):
                    raise WhatsAppError('WhatsApp template variables must be a mapping')
                clean = {str(key): ' '.join(str(value).split()) for key, value in variables.items()}
                if any(not value or not re.fullmatch(r'[1-9][0-9]*', key) for key, value in clean.items()):
                    raise WhatsAppError('Use numbered WhatsApp template variables with nonempty values')
                data['ContentVariables'] = json.dumps(clean, ensure_ascii=False)
        payload = self._request(requests.post, data=data)
        sid = payload.get('sid')
        if not isinstance(sid, str) or not _MESSAGE_SID.fullmatch(sid):
            raise WhatsAppError('Twilio did not return a WhatsApp message ID')
        if payload.get('status') in ('failed', 'undelivered', 'canceled'):
            code = _error_code(payload)
            detail = f' (Twilio code {code})' if code is not None else ''
            raise WhatsAppError(f'Twilio could not deliver the WhatsApp message{detail}', code=code)
        return sid
