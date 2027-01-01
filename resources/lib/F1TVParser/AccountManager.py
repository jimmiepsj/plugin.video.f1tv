import requests
import json
import os
import pyjwt as jwt
import re
import time
import xbmc
import base64
import hashlib
import secrets
import threading
import uuid
import xbmcvfs

from urllib.parse import urlencode, urlparse




__OIDC_ISSUER__ = 'https://id.formula1.com/as'
__OIDC_CLIENT_ID__ = 'df7c78a7-b07c-4ec9-9e0e-9da2149e939f'
__OIDC_CONFIGURATION_URL__ = __OIDC_ISSUER__ + '/.well-known/openid-configuration'
__OIDC_FRONTEND_CONFIG_URL__ = 'https://account.formula1.com/scripts/main.min.js'
__OIDC_USER_AGENT__ = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36'
)
__OIDC_ACCEPT_LANGUAGE__ = 'pt-BR,pt;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6'
__REQUEST_TIMEOUT__ = (5, 30)
__LANGUAGE_SEGMENTS__ = {
    'pt': 'POR', 'en': 'ENG', 'de': 'DEU', 'fr': 'FRA',
    'es': 'ESP', 'it': 'ITA', 'nl': 'NLD'
}
__ACCEPT_LANGUAGES__ = {
    'pt': 'pt-BR,pt;q=0.9,en;q=0.8',
    'en': 'en-GB,en;q=0.9',
    'de': 'de-DE,de;q=0.9,en;q=0.8',
    'fr': 'fr-FR,fr;q=0.9,en;q=0.8',
    'es': 'es-ES,es;q=0.9,en;q=0.8',
    'it': 'it-IT,it;q=0.9,en;q=0.8',
    'nl': 'nl-NL,nl;q=0.9,en;q=0.8'
}
__OIDC_CLIENT_HINT_HEADERS__ = {
    'sec-ch-ua': '"Not_A Brand";v="99", "Chromium";v="158", "Google Chrome";v="158"',
    'sec-ch-ua-mobile': '?0',
    'sec-ch-ua-platform': '"Windows"'
}

class AccountManager:
    def decodeCachedToken(self, token):
        try:
            return jwt.decode(token, options={'verify_signature': False})
        except TypeError:
            return jwt.decode(token, verify=False)

    def _sessionFilePath(self):
        profile_path = xbmcvfs.translatePath(
            'special://profile/addon_data/plugin.video.f1tv/')
        return os.path.join(profile_path, 'f1tv_session.json')

    def _loadSessionTokens(self):
        path = self._sessionFilePath()
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, 'r', encoding='utf-8') as session_file:
                session_data = json.load(session_file)
        except (OSError, IOError, ValueError):
            xbmc.log('F1 TV: saved session unreadable; signing in again.',
                     xbmc.LOGWARNING)
            return {}
        if not isinstance(session_data, dict):
            return {}
        return session_data

    def _session_file_lock(self):
        # Cross-instance lock (plugin, service and cameras each own an
        # AccountManager over the same file): O_EXCL lockfile with a
        # stale timeout, best effort.
        import contextlib
        @contextlib.contextmanager
        def guard():
            depths = getattr(self, '_file_lock_depths', None)
            if depths is None:
                depths = self._file_lock_depths = {}
            thread_id = threading.get_ident()
            if depths.get(thread_id):
                depths[thread_id] += 1
                try:
                    yield
                finally:
                    depths[thread_id] -= 1
                return
            path = self._sessionFilePath() + '.lock'
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
            except OSError:
                yield
                return
            handle = None
            owner_token = '{}-{}'.format(os.getpid(), uuid.uuid4().hex)
            deadline = time.time() + 190
            while time.time() < deadline:
                try:
                    handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.write(handle, owner_token.encode())
                    break
                except OSError:
                    try:
                        if time.time() - os.path.getmtime(path) > 180:
                            os.remove(path)
                            continue
                    except OSError:
                        pass
                    time.sleep(0.05)
            depths[thread_id] = 1
            try:
                yield
            finally:
                depths[thread_id] = 0
                if handle is not None:
                    os.close(handle)
                    try:
                        with open(path, 'r') as lock_file:
                            owner = lock_file.read().strip()
                        if owner == owner_token:
                            os.remove(path)
                    except OSError:
                        pass
        return guard()

    def _saveSessionTokens(self, access_token, refresh_token, expires_in, client_id=None, preserve_entitlement=True):
        with self._session_file_lock():
            self._saveSessionTokensLocked(
                access_token, refresh_token, expires_in,
                client_id=client_id,
                preserve_entitlement=preserve_entitlement)

    def _saveSessionTokensLocked(self, access_token, refresh_token, expires_in, client_id=None, preserve_entitlement=True):
        path = self._sessionFilePath()
        profile_path = os.path.dirname(path)
        try:
            if not os.path.isdir(profile_path):
                os.makedirs(profile_path, exist_ok=True)
            existing = {}
            try:
                if os.path.isfile(path):
                    with open(path, 'r', encoding='utf-8') as existing_file:
                        existing = json.load(existing_file)
            except (OSError, IOError, ValueError):
                existing = {}
            if not isinstance(existing, dict):
                existing = {}
            current_user = (getattr(self, 'username', '') or '').strip().lower()
            if existing.get('username') != current_user:
                existing = {}
            session_data = {
                'access_token': access_token,
                'refresh_token': refresh_token,
                'expires_at': time.time() + int(expires_in),
                'username': (getattr(self, 'username', '') or '').strip().lower(),
                'client_id': client_id or getattr(self, 'client_id', None),
                'entitlement_token': existing.get('entitlement_token') if preserve_entitlement else None,
                'entitlement_expires_at': existing.get('entitlement_expires_at') if preserve_entitlement else None,
                'password_fingerprint': self._password_fingerprint() or existing.get('password_fingerprint')
            }
            temporary_path = '{}.{}.{}.tmp'.format(path, os.getpid(), uuid.uuid4().hex)
            with open(temporary_path, 'w', encoding='utf-8') as session_file:
                json.dump(session_data, session_file)
            try:
                os.chmod(temporary_path, 0o600)
            except OSError:
                pass
            os.replace(temporary_path, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except (OSError, IOError, TypeError, ValueError):
            raise ValueError('Unable to save the F1 TV session file in the add-on profile.')

    def _password_fingerprint(self):
        username = (getattr(self, 'username', '') or '').strip().lower()
        password = getattr(self, 'password', '') or ''
        if not username or not password:
            return None
        return hashlib.sha256(
            (username + '\0' + password).encode('utf-8')).hexdigest()

    def _storedSessionBelongsToUser(self, stored_session):
        if not (getattr(self, 'username', '') or '').strip():
            # Cleared credentials must log out, not keep renewing the
            # saved session forever.
            return False
        stored_user = stored_session.get('username')
        current_user = (getattr(self, 'username', '') or '').strip().lower()
        if not current_user:
            return True
        # Legacy session files have no username: they cannot be proven to
        # belong to the configured account, so force one fresh sign-in.
        return isinstance(stored_user, str) and stored_user.strip().lower() == current_user

    def setLanguage(self, language):
        code = (language or 'pt').strip().lower()[:2]
        self.language_segment = __LANGUAGE_SEGMENTS__.get(code, 'ENG')
        self.accept_language = __ACCEPT_LANGUAGES__.get(code, 'en-GB,en;q=0.9')
        self.session.headers['Accept-Language'] = self.accept_language

    def getAuthHeaders(self):
        headers = {}
        if getattr(self, 'ascendon_token', None):
            headers['AscendonToken'] = self.ascendon_token
        if getattr(self, 'entitlement_token', None) and \
                getattr(self, '_entitlement_expires_at', None) is not None \
                and self._entitlement_expires_at > time.time():
            headers['EntitlementToken'] = self.entitlement_token
        elif getattr(self, 'entitlement_token', None) and \
                getattr(self, '_entitlement_expires_at', None) is None:
            headers['EntitlementToken'] = self.entitlement_token
        if getattr(self, 'session_id', None):
            headers['SessionId'] = self.session_id
        return headers

    def _requestPasswordSession(self):
        username = getattr(self, 'username', '')
        password = getattr(self, 'password', '')
        if not username or not password:
            raise ValueError('Enter an F1 TV e-mail and password in add-on settings.')

        oidc_config, token_endpoint = self._requestOidcConfiguration()
        authorize_endpoint = oidc_config.get('authorization_endpoint')
        if (
            not isinstance(authorize_endpoint, str) or
            not isinstance(token_endpoint, str) or
            not authorize_endpoint or
            not token_endpoint
        ):
            raise ValueError('Account login configuration is incomplete.')

        authorize_target = urlparse(authorize_endpoint)
        if (
            authorize_target.scheme != 'https' or
            authorize_target.hostname != 'id.formula1.com' or
            authorize_target.port is not None or
            authorize_target.username is not None or
            authorize_target.password is not None
        ):
            raise ValueError('F1 TV returned an invalid authorization endpoint.')

        verifier_bytes = secrets.token_bytes(64)
        code_verifier = base64.urlsafe_b64encode(verifier_bytes).decode('ascii').rstrip('=')
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode('ascii')).digest()
        ).decode('ascii').rstrip('=')
        state = uuid.uuid4().hex
        nonce = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode('ascii').rstrip('=')

        client_id, policy_id = self._requestDavinciConfiguration()
        authorize_params = {
            'client_id': client_id,
            'response_type': 'code',
            'response_mode': 'pi.flow',
            'scope': 'openid',
            'state': state,
            'nonce': nonce,
            'code_challenge': code_challenge,
            'code_challenge_method': 'S256',
            'acr_values': policy_id
        }
        authorize_url = '{}?{}'.format(authorize_endpoint, urlencode(authorize_params))
        ping_headers = dict(__OIDC_CLIENT_HINT_HEADERS__)
        ping_headers.update({
            'Accept': 'application/json',
            'Accept-Language': getattr(self, 'accept_language', __OIDC_ACCEPT_LANGUAGE__),
            'Origin': 'https://account.formula1.com',
            'Referer': 'https://account.formula1.com/',
            'Sec-Fetch-Dest': 'empty',
            'Sec-Fetch-Mode': 'cors',
            'Sec-Fetch-Site': 'same-site',
            'X-Requested-With': 'ping-sdk',
            'User-Agent': __OIDC_USER_AGENT__
        })
        authorize_response = self.session.get(authorize_url, headers=ping_headers, timeout=__REQUEST_TIMEOUT__, allow_redirects=False)
        if authorize_response.status_code != 200:
            self._raiseLoginFailure(
                'starting the direct identity-provider authorization',
                authorize_response
            )
        try:
            flow_data = authorize_response.json()
        except ValueError:
            raise ValueError('F1 TV returned an invalid authentication response.')
        try:
            submit_url = flow_data['_links']['next']['href']
            interaction_id = flow_data['interactionId']
            flow_id = flow_data['id']
            event_name = flow_data['eventName']
        except (KeyError, TypeError):
            raise ValueError('F1 TV returned an incomplete authentication flow.')
        if (
            not isinstance(submit_url, str) or
            not isinstance(interaction_id, str) or
            not interaction_id or
            not isinstance(flow_id, str) or
            not flow_id or
            not isinstance(event_name, str) or
            not event_name
        ):
            raise ValueError('F1 TV returned an incomplete authentication flow.')
        try:
            submit_target = urlparse(submit_url)
            submit_port = submit_target.port
        except ValueError:
            raise ValueError('F1 TV returned an invalid authentication URL.')
        if (
            submit_target.scheme != 'https' or
            submit_target.hostname != 'id.formula1.com' or
            submit_port is not None or
            submit_target.username is not None or
            submit_target.password is not None
        ):
            raise ValueError('F1 TV returned an invalid authentication URL.')

        flow_headers = dict(ping_headers)
        flow_headers.update({
            'Content-Type': 'application/json',
            'Referer': authorize_url,
            'X-Requested-With': 'ping-sdk',
            'interactionId': interaction_id
        })
        credential_response = self.session.post(
            submit_url,
            json={
                'id': flow_id,
                'eventName': event_name,
                'interactionId': interaction_id,
                'parameters': {
                    'eventType': 'submit',
                    'data': {
                        'actionKey': 'SIGNIN',
                        'formData': {
                            'username': username,
                            'password': password
                        }
                    }
                }
            },
            headers=flow_headers,
            timeout=__REQUEST_TIMEOUT__, allow_redirects=False
        )
        try:
            credential_data = credential_response.json()
        except ValueError:
            raise ValueError('F1 TV returned an invalid credential response.')
        if not isinstance(credential_data, dict):
            raise ValueError('F1 TV returned an invalid credential response.')
        if credential_response.status_code != 200 or credential_data.get('status') != 'COMPLETED':
            raise ValueError('F1 TV rejected the direct-login credentials.')
        auth_response = credential_data.get('authorizeResponse')
        authorization_code = (
            auth_response.get('code') if isinstance(auth_response, dict) else None
        )
        callback_state = (
            auth_response.get('state') if isinstance(auth_response, dict) else None
        )
        if (
            not isinstance(authorization_code, str) or
            not authorization_code or
            callback_state != state
        ):
            raise ValueError(
                'F1 TV direct login response is missing a valid authorization code or state.'
            )

        token_headers = dict(__OIDC_CLIENT_HINT_HEADERS__)
        token_headers.update({
            'Accept': 'application/json',
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept-Language': getattr(self, 'accept_language', __OIDC_ACCEPT_LANGUAGE__),
            'Origin': 'https://account.formula1.com',
            'Referer': 'https://account.formula1.com/',
            'Sec-Fetch-Dest': 'empty',
            'Sec-Fetch-Mode': 'cors',
            'Sec-Fetch-Site': 'same-site',
            'User-Agent': __OIDC_USER_AGENT__
        })
        token_response = self.session.post(
            token_endpoint,
            data={
                'grant_type': 'authorization_code',
                'client_id': client_id,
                'code': authorization_code,
                'code_verifier': code_verifier
            },
            headers=token_headers,
            timeout=__REQUEST_TIMEOUT__, allow_redirects=False
        )
        if token_response.status_code != 200:
            raise ValueError(
                'F1 TV direct login could not exchange its authorization code (HTTP {}).'.format(
                    token_response.status_code
                )
            )
        try:
            token_data = token_response.json()
        except ValueError:
            raise ValueError('F1 TV returned an invalid token response.')
        self._acceptTokenResponse(token_data, client_id=client_id)

    def _requestDavinciConfiguration(self):
        frontend_headers = dict(__OIDC_CLIENT_HINT_HEADERS__)
        frontend_headers.update({
            'Accept': '*/*',
            'Accept-Language': getattr(self, 'accept_language', __OIDC_ACCEPT_LANGUAGE__),
            'Referer': 'https://account.formula1.com/',
            'Sec-Fetch-Dest': 'script',
            'Sec-Fetch-Mode': 'no-cors',
            'Sec-Fetch-Site': 'same-origin',
            'User-Agent': __OIDC_USER_AGENT__
        })
        response = self.session.get(
            __OIDC_FRONTEND_CONFIG_URL__,
            headers=frontend_headers,
            timeout=__REQUEST_TIMEOUT__, allow_redirects=False
        )
        if response.status_code != 200:
            raise ValueError(
                'Unable to retrieve the F1 TV sign-in configuration (HTTP {}).'.format(
                    response.status_code
                )
            )

        frontend_config = getattr(response, 'text', '') or ''
        davinci_match = re.search(r'\bdavinci\s*:', frontend_config)
        if not davinci_match:
            raise ValueError('The F1 TV sign-in configuration is invalid.')

        davinci_config = frontend_config[davinci_match.start():davinci_match.start() + 2000]
        client_match = re.search(r"\bclientId\s*:\s*[\"']([^\"']+)[\"']", davinci_config)
        policy_match = re.search(r"\bacrValues\s*:\s*[\"']([^\"']+)[\"']", davinci_config)
        if not client_match or not policy_match:
            raise ValueError('The F1 TV sign-in configuration is incomplete.')
        return client_match.group(1), policy_match.group(1)

    def _accessTokenIsFresh(self, access_token, expires_at=None):
        expirations = []
        if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
            expirations.append(expires_at)
        try:
            expiration = self.decodeCachedToken(access_token).get('exp')
            if isinstance(expiration, (int, float)):
                expirations.append(expiration)
        except (jwt.InvalidTokenError, TypeError, ValueError, AttributeError):
            pass
        if not expirations:
            return False
        return min(expirations) - time.time() > 30

    def _requestOidcConfiguration(self):
        cached = getattr(self, '_oidc_configuration', None)
        if cached is not None:
            return cached
        configuration_headers = dict(__OIDC_CLIENT_HINT_HEADERS__)
        configuration_headers.update({
            'Accept': 'application/json',
            'Accept-Language': getattr(self, 'accept_language', __OIDC_ACCEPT_LANGUAGE__),
            'Origin': 'https://account.formula1.com',
            'Referer': 'https://account.formula1.com/',
            'Sec-Fetch-Dest': 'empty',
            'Sec-Fetch-Mode': 'cors',
            'Sec-Fetch-Site': 'same-site',
            'User-Agent': __OIDC_USER_AGENT__
        })
        response = self.session.get(
            __OIDC_CONFIGURATION_URL__,
            headers=configuration_headers,
            timeout=__REQUEST_TIMEOUT__, allow_redirects=False
        )
        if response.status_code != 200:
            raise ValueError('Unable to retrieve the F1 TV login configuration.')
        try:
            config = response.json()
        except ValueError:
            raise ValueError('The F1 TV login configuration is invalid.')
        token_endpoint = config.get('token_endpoint') if isinstance(config, dict) else None
        if not isinstance(token_endpoint, str) or not token_endpoint:
            raise ValueError('The F1 TV login configuration has no token endpoint.')
        token_target = urlparse(token_endpoint)
        if (
            token_target.scheme != 'https' or
            token_target.hostname != 'id.formula1.com' or
            token_target.port is not None or
            token_target.username is not None or
            token_target.password is not None
        ):
            raise ValueError('F1 TV returned an invalid token endpoint.')
        self._oidc_configuration = (config, token_endpoint)
        return self._oidc_configuration

    def _acceptTokenResponse(self, token_data, previous_refresh_token=None, client_id=None):
        if not isinstance(token_data, dict):
            raise ValueError('F1 TV returned an invalid token response.')
        access_token = token_data.get('access_token')
        if not access_token:
            raise ValueError('F1 TV did not return an access token.')
        ascendon_token = self._extractAscendonToken(access_token)
        refresh_token = token_data.get('refresh_token') or previous_refresh_token
        expires_in = token_data.get('expires_in', 3600)
        try:
            expires_in = int(expires_in)
        except (TypeError, ValueError, OverflowError):
            expires_in = 3600
        if expires_in <= 0 or expires_in > 30 * 24 * 3600:
            expires_in = 3600

        self.access_token = access_token
        self.ascendon_token = ascendon_token
        self.refresh_token = refresh_token
        if client_id:
            self.client_id = client_id
        self.entitlement_token = None
        self._saveSessionTokens(
            access_token, refresh_token, expires_in,
            client_id=getattr(self, 'client_id', None),
            preserve_entitlement=False
        )
        try:
            self._requestEntitlementToken()
        except Exception:
            # A fresh token without entitlement must not look like a
            # valid session to the next getSession().
            self.access_token = None
            self.ascendon_token = None
            self.entitlement_token = None
            raise

    def _extractAscendonToken(self, access_token):
        try:
            claims = self.decodeCachedToken(access_token)
        except (jwt.InvalidTokenError, TypeError, ValueError):
            raise ValueError('F1 TV returned an invalid access token.')
        ascendon_token = claims.get('subscriptionToken') if isinstance(claims, dict) else None
        if not isinstance(ascendon_token, str) or not ascendon_token:
            raise ValueError('F1 TV access token did not include a subscription token.')
        return ascendon_token

    def _requestRefreshToken(self, refresh_token, token_endpoint, client_id=None):
        refresh_headers = {
            'Accept': 'application/json',
            'Accept-Language': getattr(self, 'accept_language', __OIDC_ACCEPT_LANGUAGE__),
            'Content-Type': 'application/x-www-form-urlencoded',
            'Origin': 'https://account.formula1.com',
            'Referer': 'https://account.formula1.com/',
            'User-Agent': __OIDC_USER_AGENT__,
            'sec-fetch-dest': 'empty',
            'sec-fetch-mode': 'cors',
            'sec-fetch-site': 'same-site'
        }
        refresh_headers.update(__OIDC_CLIENT_HINT_HEADERS__)
        candidates = []
        for candidate in (client_id, getattr(self, 'client_id', None)):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        if not candidates:
            try:
                candidates.append(self._requestDavinciConfiguration()[0])
            except (ValueError, requests.exceptions.RequestException):
                pass
        if __OIDC_CLIENT_ID__ not in candidates:
            candidates.append(__OIDC_CLIENT_ID__)

        last_error = None
        for index, candidate in enumerate(candidates):
            response = self.session.post(
                token_endpoint,
                data={
                    'grant_type': 'refresh_token',
                    'client_id': candidate,
                    'refresh_token': refresh_token
                },
                headers=refresh_headers,
                timeout=__REQUEST_TIMEOUT__, allow_redirects=False
            )
            try:
                token_data = response.json()
            except ValueError:
                token_data = None
            if not isinstance(token_data, dict):
                # Redirect/HTML/error page: not a usable refresh, but
                # the direct sign-in fallback below may still work.
                last_error = ValueError(
                    'F1 TV returned an invalid refresh response (HTTP {}).'.format(
                        response.status_code
                    )
                )
                break
            if response.status_code == 200:
                self._acceptTokenResponse(token_data, refresh_token, client_id=candidate)
                return
            error = token_data.get('error')
            description = token_data.get('error_description')
            if error == 'invalid_client' and index + 1 < len(candidates):
                continue
            detail = ': {}'.format(error) if error else ''
            if description:
                detail += ' - {}'.format(str(description).replace('\n', ' ')[:200])
            last_error = ValueError(
                'F1 TV session refresh failed (HTTP {}{}).'.format(
                    response.status_code, detail
                )
            )
            break
        # Any provider rejection of the saved refresh token falls back to a
        # fresh direct sign-in when credentials are configured, instead of
        # bricking the session until the profile file is deleted by hand.
        if getattr(self, 'username', None) and getattr(self, 'password', None):
            self._requestPasswordSession()
            return
        raise last_error or ValueError('F1 TV session refresh failed.')

    def refreshSession(self, force=False, adopt=True):
        """Refresh the current session after an API rejects its credentials."""
        lock = getattr(self, '_session_lock', None)
        if lock is None:
            lock = self._session_lock = threading.RLock()
        with lock:
            with self._session_file_lock():
                self._refresh_session_locked(force=force, adopt=adopt)

    def _refresh_session_locked(self, force=False, adopt=True):
        if getattr(self, '_refreshing_session', False):
            return
        if not force and time.time() - getattr(
                self, '_last_refresh_at', 0) < 60 \
                and getattr(self, 'access_token', None) \
                and self._accessTokenIsFresh(self.access_token):
            return
        if force and adopt and getattr(
                self, '_forced_refresh_token', None) \
                and getattr(self, '_forced_refresh_token', None) == \
                getattr(self, 'access_token', None) and \
                time.time() - getattr(self, '_last_refresh_at', 0) < 60 \
                and self._accessTokenIsFresh(self.access_token):
            return  # queued 401: another thread already renewed
        if time.time() - getattr(self, '_auth_failed_at', 0) < 60:
            raise ValueError(
                'F1 TV sign-in failed recently; waiting before retrying.')
        self._refreshing_session = True
        try:
            stored_session = self._loadSessionTokens()
            if not self._storedSessionBelongsToUser(stored_session):
                if stored_session.get('username'):
                    raise ValueError(
                        'F1 TV account changed; sign in again.')
                stored_session = {}
            stored_access = stored_session.get('access_token')
            if adopt and stored_access and stored_access != getattr(
                    self, 'access_token', None) and \
                    self._accessTokenIsFresh(stored_access):
                # Another instance (service/plugin) already renewed:
                # adopt its session instead of replaying our old
                # refresh token.
                if self._tryStoredAccessToken(
                        stored_access,
                        stored_session.get('expires_at'),
                        stored_session):
                    self.refresh_token = stored_session.get(
                        'refresh_token') or getattr(
                            self, 'refresh_token', None)
                    self.client_id = stored_session.get(
                        'client_id') or getattr(self, 'client_id', None)
                    return
            refresh_token = (
                stored_session.get('refresh_token') or
                getattr(self, 'refresh_token', None)
            )
            if refresh_token:
                _, token_endpoint = self._requestOidcConfiguration()
                self._requestRefreshToken(
                    refresh_token, token_endpoint,
                    client_id=stored_session.get('client_id')
                )
            elif getattr(self, 'username', None) and getattr(self, 'password', None):
                self._requestPasswordSession()
            else:
                raise ValueError(
                    'Enter an F1 TV e-mail and password in add-on settings.')
        except Exception:
            self._auth_failed_at = time.time()
            raise
        finally:
            self._refreshing_session = False
            self._last_refresh_at = time.time()
            if force:
                self._forced_refresh_token = getattr(
                    self, 'access_token', None)

    def _raiseLoginFailure(self, step, response=None):
        status = ''
        provider_code = None
        if response is not None:
            status = ' (HTTP {})'.format(response.status_code)
            try:
                error_data = response.json()
            except ValueError:
                error_data = None
            if isinstance(error_data, dict):
                for key in ('error', 'errorCode', 'error_code', 'code', 'resultCode'):
                    value = error_data.get(key)
                    if (
                        isinstance(value, str) and
                        re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', value)
                    ):
                        provider_code = value
                        break
        if provider_code:
            status = status[:-1] + ', provider code {})'.format(provider_code)
        raise ValueError(
            'F1 TV sign-in failed while {}{}. Check the sign-in and retry.'.format(
                step, status
            )
        )

    def _requestEntitlementToken(self):
        if not getattr(self, 'ascendon_token', None):
            if not getattr(self, 'access_token', None):
                return
            self.ascendon_token = self._extractAscendonToken(self.access_token)
        correlation_id = 'WEB-{0}'.format(uuid.uuid4())
        entitlement_headers = {
            'AscendonToken': self.ascendon_token,
            'SessionId': self.session_id,
            'CorrelationId': correlation_id,
            'Accept': 'application/json'
        }
        response = self.session.get(
            'https://f1tv.formula1.com/2.0/R/{}/WEB_DASH/ALL/USER/ENTITLEMENT'.format(
                getattr(self, 'language_segment', 'POR')
            ),
            headers=entitlement_headers,
            timeout=__REQUEST_TIMEOUT__, allow_redirects=False
        )
        if response.status_code == 401 and not getattr(self, '_refreshing_session', False):
            self.refreshSession()
            if not getattr(self, 'entitlement_token', None):
                raise ValueError(
                    'F1 TV entitlement unavailable after session refresh.')
            return
        if response.status_code != 200:
            try:
                error_data = response.json()
            except ValueError:
                error_data = {}
            if not isinstance(error_data, dict):
                error_data = {}
            result_code = error_data.get('resultCode')
            description = error_data.get('errorDescription') or error_data.get('message')
            detail = str(result_code) if result_code else ''
            if description:
                description = str(description).replace('\n', ' ').replace('\r', ' ')[:180]
                detail = '{}: {}'.format(detail, description) if detail else description
            raise ValueError(
                'Unable to retrieve F1 TV entitlement (HTTP {}{}).'.format(
                    response.status_code,
                    ', {}'.format(detail) if detail else ''
                )
            )
        try:
            data = response.json()
        except ValueError:
            raise ValueError('F1 TV returned an invalid entitlement response.')
        result = data.get('resultObj') if isinstance(data, dict) else None
        entitlement_token = result.get('entitlementToken') if isinstance(result, dict) else None
        if not entitlement_token:
            raise ValueError('F1 TV entitlement response is incomplete.')
        try:
            entitlement_payload = self.decodeCachedToken(entitlement_token)
        except (jwt.InvalidTokenError, TypeError, ValueError, AttributeError):
            raise ValueError('F1 TV returned an invalid entitlement token.')
        if not isinstance(entitlement_payload, dict):
            raise ValueError('F1 TV returned an invalid entitlement token.')
        subscription_status = entitlement_payload.get('SubscriptionStatus')
        if subscription_status is not None and (
            not isinstance(subscription_status, str) or
            subscription_status.lower() != 'active'
        ):
            raise ValueError('Subscription is not active.')

        self.entitlement_token = entitlement_token
        expiry = entitlement_payload.get('exp')
        self._entitlement_expires_at = expiry if isinstance(
            expiry, (int, float)) and not isinstance(expiry, bool) \
            else time.time() + 1800
        self._saveEntitlementToken(entitlement_token, entitlement_payload)

    def _saveEntitlementToken(self, entitlement_token, payload=None):
        with self._session_file_lock():
            self._saveEntitlementTokenLocked(entitlement_token, payload)

    def _saveEntitlementTokenLocked(self, entitlement_token, payload=None):
        try:
            path = self._sessionFilePath()
            if not os.path.isfile(path):
                return
            with open(path, 'r', encoding='utf-8') as session_file:
                session_data = json.load(session_file)
            if not isinstance(session_data, dict):
                return
            current_user = (getattr(self, 'username', '') or '').strip().lower()
            if current_user and session_data.get('username') != current_user:
                return
            if session_data.get('access_token') != getattr(self, 'access_token', None):
                # A newer session was saved meanwhile; do not resurrect it.
                return
            expires_at = None
            if isinstance(payload, dict) and isinstance(payload.get('exp'), (int, float)) and not isinstance(payload.get('exp'), bool):
                expires_at = payload['exp']
            session_data['entitlement_token'] = entitlement_token
            session_data['entitlement_expires_at'] = expires_at or (time.time() + 1800)
            temporary_path = '{}.{}.{}.tmp'.format(path, os.getpid(), uuid.uuid4().hex)
            with open(temporary_path, 'w', encoding='utf-8') as session_file:
                json.dump(session_data, session_file)
            try:
                os.chmod(temporary_path, 0o600)
            except OSError:
                pass
            os.replace(temporary_path, path)
        except (OSError, IOError, ValueError, TypeError):
            pass

    def _tryStoredAccessToken(self, access_token, expires_at, stored_session=None):
        if not access_token or not self._accessTokenIsFresh(access_token, expires_at):
            return False
        try:
            ascendon_token = self._extractAscendonToken(access_token)
        except ValueError:
            return False
        self.access_token = access_token
        self.ascendon_token = ascendon_token
        if isinstance(stored_session, dict):
            cached_entitlement = stored_session.get('entitlement_token')
            cached_expiry = stored_session.get('entitlement_expires_at')
            if cached_entitlement and isinstance(cached_expiry, (int, float)) \
                    and not isinstance(cached_expiry, bool) \
                    and cached_expiry - time.time() > 0:
                self._entitlement_expires_at = cached_expiry
                self.entitlement_token = cached_entitlement
                return True
        try:
            self._requestEntitlementToken()
        except Exception:
            self.access_token = None
            self.ascendon_token = None
            self.entitlement_token = None
            return False
        return True

    def __createSession__(self):
        if time.time() - getattr(self, '_auth_failed_at', 0) < 60:
            raise ValueError(
                'F1 TV sign-in failed recently; waiting before retrying.')
        try:
            with self._session_file_lock():
                self._create_session()
        except Exception:
            self._auth_failed_at = time.time()
            raise

    def _create_session(self):
        if getattr(self, '_force_password_login', False):
            self._requestPasswordSession()
            self._force_password_login = False
            return
        stored_session = self._loadSessionTokens()
        fingerprint = stored_session.get('password_fingerprint')
        if fingerprint and self._password_fingerprint() \
                and fingerprint != self._password_fingerprint():
            # Password changed in settings since this session was
            # saved (possibly before a Kodi restart): validate it.
            self._requestPasswordSession()
            return
        belongs_to_user = self._storedSessionBelongsToUser(stored_session)
        if not belongs_to_user:
            # Account changed in settings (or legacy unbound file): never
            # reuse the previous account's tokens; sign in with the
            # configured credentials.
            if getattr(self, 'username', None) and getattr(self, 'password', None):
                self._requestPasswordSession()
                return
            stored_session = {}

        if stored_session.get('client_id'):
            self.client_id = stored_session['client_id']
        refresh_token = stored_session.get('refresh_token')
        if refresh_token:
            self.refresh_token = refresh_token
            if self._tryStoredAccessToken(
                stored_session.get('access_token'), stored_session.get('expires_at'),
                stored_session
            ):
                return
            try:
                _, token_endpoint = self._requestOidcConfiguration()
            except Exception:
                if getattr(self, 'username', None) \
                        and getattr(self, 'password', None):
                    self._requestPasswordSession()
                    return
                raise
            self._requestRefreshToken(
                refresh_token, token_endpoint,
                client_id=stored_session.get('client_id')
            )
            return

        if self._tryStoredAccessToken(
            stored_session.get('access_token'), stored_session.get('expires_at'),
            stored_session
        ):
            return

        if getattr(self, 'username', None) and getattr(self, 'password', None):
            self._requestPasswordSession()
            return

        raise ValueError('Enter an F1 TV e-mail and password in add-on settings.')

    def __init__(self):
        self.username = ''
        self.password = ''
        self.client_id = None
        self.language_segment = 'POR'
        self.accept_language = __OIDC_ACCEPT_LANGUAGE__
        self.session = requests.session()
        self.session.headers.update({
            'Accept-Language': getattr(self, 'accept_language', __OIDC_ACCEPT_LANGUAGE__),
            'User-Agent': __OIDC_USER_AGENT__
        })
        self._session_lock = threading.RLock()
        self.access_token = None
        self.ascendon_token = None
        self.refresh_token = None
        self.entitlement_token = None
        self.session_id = 'WEB-{0}'.format(uuid.uuid4())

    def getSession(self):
        if getattr(self, '_force_password_login', False):
            lock = getattr(self, '_session_lock', None)
            if lock is None:
                lock = self._session_lock = threading.RLock()
            with lock:
                self.__createSession__()
            return self.session
        if self.access_token is None:
            lock = getattr(self, '_session_lock', None)
            if lock is None:
                lock = self._session_lock = threading.RLock()
            with lock:
                if self.access_token is None:
                    self.__createSession__()
        elif not self._accessTokenIsFresh(self.access_token):
            self.refreshSession()

        return self.session

    def login(self, username, password):
        # Whole login under the session lock: a concurrent account
        # switch must not label one account's tokens with another's
        # username in the saved session file.
        lock = getattr(self, '_session_lock', None)
        if lock is None:
            lock = self._session_lock = threading.RLock()
        username = (username or '').strip()
        with lock:
            if getattr(self, 'username', None) not in (None, username):
                try:
                    self.session.cookies.clear()
                except Exception:
                    pass
                self.session_id = 'WEB-{}'.format(uuid.uuid4())
            if getattr(self, 'username', None) not in (None, username) \
                    or getattr(self, 'password', None) not in (None, '', password):
                self._auth_failed_at = 0
            if getattr(self, 'password', None) not in (None, '', password) \
                    and (getattr(self, 'username', '') or '').lower() == username.lower():
                # Password changed for the same account: the saved token
                # must not silently validate the new password.
                self._force_password_login = True
            if (getattr(self, 'username', None) not in (None, username)
                    or getattr(self, 'password', None) not in (None, password)):
                self.access_token = None
                self.ascendon_token = None
                self.refresh_token = None
                self.entitlement_token = None
                self._entitlement_expires_at = None
            self.username = username
            self.password = password
            return self.getSession()
