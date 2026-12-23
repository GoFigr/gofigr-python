"""\
Copyright (c) 2022, Flagstaff Solutions, LLC
All rights reserved.

"""
# pylint: disable=no-member

import contextlib
import dataclasses
import inspect
import logging
import os
import sys
import warnings
from collections import namedtuple
from json import dumps as json_dumps

import requests
from PIL import Image
from requests import Session as HttpSession

from gofigr.compat import get_ipython
from gofigr.exceptions import UnauthorizedError, MethodNotAllowedError, ReadOnlyError
from gofigr.models import *
from gofigr.settings import API_URL, UNSET, Settings, Source, find_config  # pylint: disable=unused-import
from gofigr.utils import try_parse_uuid4
from gofigr.widget import AssetWidget

LOGGER = logging.getLogger(__name__)

API_VERSION = "v1.4.1"

APP_URL = "https://gofigr.io"

PANDAS_READERS = ["read_csv", "read_excel", "read_json", "read_html", "read_parquet", "read_feather",
                  "read_hdf", "read_pickle", "read_sas"]
REVISION_ATTR = "_gofigr_revision"

# What the client used to carry and a Session carries now (see GoFigr.__getattr__)
MOVED_TO_SESSION = frozenset(["sync", "open", "asset_log", "workspace_id", "analysis_id", "analysis_pending",
                              *PANDAS_READERS])


def assert_one(elements, error_none=None, error_many=None):
    """\
    Asserts that a list/tuple contains only a single element (raising an exception if not), and returns
    that element.

    :param elements: list/tuple
    :param error_none: error message if input is empty
    :param error_many: error message if multiple elements are present
    :return: the single element in the input
    """
    if len(elements) == 0:
        raise ValueError(error_none or "Expected exactly one value but got none")
    elif len(elements) > 1:
        raise ValueError(error_many or f"Expected exactly one value but got n={len(elements)}")
    else:
        return elements[0]


class UserInfo:
    """\
    Stores basic information about a user: username, email, etc.

    """
    def __init__(self, username, first_name, last_name, email, date_joined, is_active, avatar,
                 is_staff, user_profile):
        """\

        :param username:
        :param first_name:
        :param last_name:
        :param email:
        :param date_joined:
        :param is_active:
        :param avatar: avatar as a PIL.Image instance
        :param is_staff: whether the user is staff or not
        """
        self.username = username
        self.first_name, self.last_name = first_name, last_name
        self.email = email
        self.date_joined = date_joined
        self.is_active = is_active
        self.avatar = avatar
        self.is_staff = is_staff
        self.user_profile = user_profile

    @staticmethod
    def _avatar_to_b64(img):
        if not img:
            return None

        bio = io.BytesIO()
        img.save(bio, format="png")
        return b64encode(bio.getvalue()).decode('ascii')

    @staticmethod
    def _avatar_from_b64(data):
        if not data:
            return None

        return Image.open(io.BytesIO(b64decode(data)))

    @staticmethod
    def from_json(obj):
        """\
        Parses a UserInfo object from JSON

        :param obj: JSON representation
        :return: UserInfo instance
        """
        date_joined = obj.get('date_joined')
        return UserInfo(username=obj.get('username'),
                        first_name=obj.get('first_name'),
                        last_name=obj.get('last_name'),
                        email=obj.get('email'),
                        date_joined=dateutil.parser.parse(date_joined) if date_joined is not None else None,
                        is_active=obj.get('is_active'),
                        is_staff=obj.get('is_staff'),
                        user_profile=obj.get('user_profile', {}),
                        avatar=UserInfo._avatar_from_b64(obj.get('avatar')))

    def to_json(self):
        """Converts this UserInfo object to json"""
        return {'username': self.username,
                'first_name': self.first_name,
                'last_name': self.last_name,
                'email': self.email,
                'date_joined': str(self.date_joined) if self.date_joined else None,
                'is_active': self.is_active,
                'is_staff': self.is_staff,
                'user_profile': self.user_profile,
                'avatar': UserInfo._avatar_to_b64(self.avatar)}

    def __str__(self):
        return json_dumps(self.to_json())

    def __eq__(self, other):
        return str(self) == str(other)


# pylint: disable=too-many-instance-attributes, too-many-public-methods
class GoFigr:
    """\
    The GoFigr client. Handles all communication with the API: authentication, figure creation and manipulation,
    sharing, retrieval of user information, etc.

    """

    def __init__(self,
                 username=UNSET,
                 password=UNSET,
                 api_key=UNSET,
                 url=UNSET,
                 authenticate=True,
                 anonymous=False,
                 read_only=False,
                 settings=None):
        """\

        :param username: username to connect with
        :param password: password for authentication
        :param api_key: API key for authentication (specify instead of username & password)
        :param url: API URL
        :param settings: Settings to take the credentials and URL from. Defaults to Settings.load(), which
               reads the environment and the config file. Any of the four arguments above that is given
               overrides it; None counts as given (api_key=None means "no API key").
        :param authenticate: whether to authenticate right away. If False, authentication will happen during
        the first request.
        :param anonymous: True for anonymous access. Default False.
        :param read_only: if True, any non-GET request raises ReadOnlyError. Best-effort guard for
                          agent/tool use where the client must not mutate anything.

        The client holds no workspace, analysis or asset log: where things go is the business of a Session.

        """
        given = {"username": username, "password": password, "api_key": api_key, "url": url}
        self.settings = settings.replace(**given) if settings is not None else Settings.load(**given)
        self.service_url = self.settings.url
        self.username = self.settings.username
        self.password = self.settings.password
        self.api_key = self.settings.api_key
        self.anonymous = anonymous
        self.read_only = read_only
        self._primary_workspace = None
        self._server_info = None

        # Tokens for JWT authentication
        self._access_token = None
        self._refresh_token = None

        if authenticate:
            self.authenticate()

        self._bind_models()

    def __getattr__(self, name):
        # Only reached for attributes the client does not have. Data sync and its state used to live here;
        # for scripts written against that, forward to this client's default session.
        if name not in MOVED_TO_SESSION:
            raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

        hint = (f"GoFigr.{name} has moved to the session, which knows the workspace and analysis to use: "
                f"session = gofigr.init(), then session.{name}.")
        try:
            session = _DEFAULT_SESSION if getattr(_DEFAULT_SESSION, "gf", None) is self else init(gf=self)
        except ValueError as e:  # no analysis to default to
            raise AttributeError(f"{hint} ({e})") from e

        warnings.warn(hint, DeprecationWarning, stacklevel=2)
        return getattr(session, name)

    @property
    def app_url(self):
        """Returns the URL to the GoFigr app"""
        return self.service_url.replace("api", "app").replace(":8000", ":5173").replace(":9090", ":5173")

    def _bind_models(self):
        """\
        Create instance-bound model classes, e.g. Workspace, Figure, etc. Each will internally
        store a reference to this GoFigr client -- that way we don't have to pass it around.

        :return: None
        """
        # pylint: disable=too-few-public-methods,protected-access
        for name, obj in globals().items():
            if inspect.isclass(obj) and issubclass(obj, ModelMixin):
                class _Bound(obj):
                    _gf = self

                clean_name = name.replace("gf_", "")
                _Bound.__name__ = f"GoFigr.{clean_name}"
                _Bound.__qualname__ = f"GoFigr.{clean_name}"
                _Bound._gofigr_type_name = clean_name

                setattr(self, name.replace("gf_", ""), _Bound)
            elif inspect.isclass(obj) and issubclass(obj, NestedMixin):
                # Nested mixins don't reference the GoFigr object, but they're exposed in the same way
                # for consistency.
                setattr(self, name, obj)

    @property
    def api_url(self):
        """\
        Full URL to the API endpoint.
        """
        return f"{self.service_url}/api/{API_VERSION}/"

    @property
    def jwt_url(self):
        """\
        Full URL to the JWT endpoint (for authentication).
        """
        return f"{self.service_url}/api/token/"

    @staticmethod
    def _is_expired_token(response):
        """\
        Checks whether a response failed due to an expired auth token.

        :param response: Response object
        :return: True if failed due to an expired token, False otherwise.
        """
        if response.status_code != HTTPStatus.UNAUTHORIZED:
            return False
        try:
            obj = response.json()
            return obj.get('code') == 'token_not_valid'
        except ValueError:
            return False

    def create_api_key(self, name, expiry=None, workspace=None):
        """\
        Creates an API key

        :param name: name of the key to create
        :param expiry: expiration date. If None, the key will not expire.
        :param workspace: workspace for which the key is to be valid. If None, key will have access to the same
               workspaces as the user.
        :return: ApiKey instance

        """
        if expiry is not None and expiry.tzinfo is None:
            expiry = expiry.astimezone()

        # pylint: disable=no-member
        return self.ApiKey(name=name, expiry=expiry, workspace=workspace).create()

    def list_api_keys(self):
        """Lists all API keys"""
        # pylint: disable=no-member
        return self.ApiKey().list()

    def get_api_key(self, api_id):
        """Gets information about a specific API key"""
        # pylint: disable=no-member
        return self.ApiKey(api_id=api_id).fetch()

    def revoke_api_key(self, api_id):
        """Revokes an API key"""
        # pylint: disable=no-member
        if isinstance(api_id, str):
            return self.ApiKey(api_id=api_id).delete(delete=True)
        else:
            return api_id.delete(delete=True)

    def _request(self, method, endpoint, throw_exception=True, expected_status=(HTTPStatus.OK, ),
                 absolute_url=False, **kwargs):
        """\
        Convenience function for making HTTP requests.

        :param method: one of Session methods: HttpSession.get, HttpSession.post, etc.
        :param endpoint: relative API endpoint
        :param throw_exception: whether to check response status against expected_status and throw an exception
        :param expected_status: list of acceptable response status codes
        :param absolute_url: if False (default), interpret the endpoint relative to the API URL. Otherwise assume
                             it's fully qualified.
        :param kwargs: extra params passed verbatim to method(...)
        :return: Response

        """
        # pylint: disable=too-many-branches
        if self.read_only and method is not HttpSession.get:
            raise ReadOnlyError(f"This GoFigr client is read-only; refusing {getattr(method, '__name__', method)} "
                                f"on {endpoint}")
        if not absolute_url:
            url = urljoin(self.api_url, endpoint)
        else:
            url = endpoint

        if not hasattr(expected_status, '__iter__'):
            expected_status = [expected_status, ]

        if self._access_token is None and self.api_key is None and not self.anonymous:
            raise RuntimeError("Please authenticate first")

        rqst = requests.session()
        try:
            if self.anonymous:
                response = method(rqst, url, **kwargs)
            elif self.api_key is None:
                response = method(rqst, url, headers={'Authorization': f'Bearer {self._access_token}'}, **kwargs)
            else:
                response = method(rqst, url, headers={'Authorization': f'Token {self.api_key}'}, **kwargs)

            if self._is_expired_token(response):
                self._refresh_access_token()
                return self._request(method, endpoint,
                                     throw_exception=throw_exception,
                                     expected_status=expected_status, **kwargs)

            if throw_exception and response.status_code not in expected_status:
                if response.status_code == HTTPStatus.FORBIDDEN:
                    raise UnauthorizedError(f"Unauthorized: {response.content}")
                elif response.status_code == HTTPStatus.METHOD_NOT_ALLOWED:
                    raise MethodNotAllowedError(f"Method not allowed: {response.content}")
                else:
                    raise RuntimeError(f"Request to {url} returned {response.status_code}: {response.content}")

            return response
        finally:
            rqst.close()

    def _get(self, endpoint, throw_exception=True, **kwargs):
        return self._request(HttpSession.get, endpoint, throw_exception=throw_exception, **kwargs)

    def _post(self, endpoint, json, throw_exception=True, **kwargs):
        return self._request(HttpSession.post, endpoint, json=json, throw_exception=throw_exception, **kwargs)

    def _patch(self, endpoint, json, throw_exception=True, **kwargs):
        return self._request(HttpSession.patch, endpoint, json=json, throw_exception=throw_exception, **kwargs)

    def _put(self, endpoint, json, throw_exception=True, **kwargs):
        return self._request(HttpSession.put, endpoint, json=json, throw_exception=throw_exception, **kwargs)

    def _delete(self, endpoint, throw_exception=True, **kwargs):
        return self._request(HttpSession.delete, endpoint, throw_exception=throw_exception,
                             expected_status=HTTPStatus.NO_CONTENT, **kwargs)

    # Method-string -> requests.Session callable. The underlying
    # _request() takes a callable (HttpSession.get etc.); request() takes a
    # method string so external callers don't need to import Session.
    _HTTP_METHODS = {
        'GET': HttpSession.get,
        'POST': HttpSession.post,
        'PUT': HttpSession.put,
        'PATCH': HttpSession.patch,
        'DELETE': HttpSession.delete,
    }

    # pylint: disable=too-many-arguments
    def request(self, method, endpoint, *, body=None, params=None,
                response_type=None, expected_status=None, throw_exception=True):
        """\
        Typed-ish API call, intended for external packages that build on
        the GoFigr client (e.g. internal tooling, the compute supervisor)
        without registering their endpoints in this library. Auth, base
        URL, token refresh, and error mapping come from _request; this
        method adds dataclass <-> JSON marshalling and a method-as-string
        signature.

        For flat dataclasses, pass a dataclass instance as `body` and a
        dataclass class as `response_type`; the helper will
        dataclasses.asdict() the body and instantiate response_type from
        the JSON response. For nested types, lists, or anything else,
        pass `body` as a dict and omit `response_type` -- the parsed
        JSON dict (or None for 204) is returned directly.

        :param method: HTTP method as a string: 'GET' | 'POST' | 'PUT' |
                       'PATCH' | 'DELETE'
        :param endpoint: relative API endpoint, e.g. 'compute/instance/<id>/heartbeat/'
        :param body: dict or dataclass instance; serialized to JSON. Ignored
                     for GET / DELETE.
        :param params: query-string params dict (passed through to requests).
        :param response_type: dataclass class to instantiate from the JSON
                              response, or None to return the dict as-is.
        :param expected_status: int or iterable of acceptable response codes.
                                Defaults to 204 for DELETE, 200 otherwise.
        :param throw_exception: raise on unexpected status (default True).
        :return: response_type instance, or parsed JSON, or None for 204.
        """
        method_upper = method.upper()
        if method_upper not in self._HTTP_METHODS:
            raise ValueError(
                f"Unsupported HTTP method: {method!r}. "
                f"Expected one of {sorted(self._HTTP_METHODS)}."
            )
        session_method = self._HTTP_METHODS[method_upper]

        # Caller can pass a dataclass; marshal to dict for requests' json=.
        if body is not None and dataclasses.is_dataclass(body) and not isinstance(body, type):
            body_json = dataclasses.asdict(body)
        else:
            body_json = body

        if expected_status is None:
            expected_status = (
                HTTPStatus.NO_CONTENT if method_upper == 'DELETE' else HTTPStatus.OK,
            )

        kwargs = {}
        if body_json is not None and method_upper in ('POST', 'PUT', 'PATCH'):
            kwargs['json'] = body_json
        if params is not None:
            kwargs['params'] = params

        response = self._request(
            session_method, endpoint,
            throw_exception=throw_exception,
            expected_status=expected_status,
            **kwargs,
        )

        # 204 No Content (typical for DELETE) -> nothing to parse.
        if response.status_code == HTTPStatus.NO_CONTENT or not response.content:
            return None

        data = response.json()
        if response_type is None:
            return data
        # Flat-dataclass parse. Nested types / lists are out of scope --
        # callers with those shapes should omit response_type and parse
        # the returned dict themselves.
        return response_type(**data)

    def heartbeat(self, throw_exception=True):
        """\
        Checks whether we can communicate with the API. Currently, this works by polling /api/v1/info.

        :param throw_exception: throw an exception if response code is not 200
        :return: Response

        """
        return self._get("info/", throw_exception=throw_exception)

    def server_info(self):
        """\
        Returns cached server info from the /info/ endpoint.

        :return: dict with server info, or {} if the call fails (e.g. old server)
        """
        if self._server_info is None:
            try:
                response = self.heartbeat(throw_exception=False)
                if response.status_code == HTTPStatus.OK:
                    self._server_info = response.json()
                else:
                    self._server_info = {}
            except Exception:  # pylint: disable=broad-exception-caught
                self._server_info = {}
        return self._server_info

    def reserve_short_id_prefix(self):
        """\
        Reserve a short ID prefix from the server. The prefix can be combined with a sequential
        base62 index to generate compact, unique short IDs for figure revisions.

        :return: 8-character alphanumeric prefix string

        """
        response = self._post("short_id_prefix/reserve/", json={},
                              expected_status=(HTTPStatus.CREATED,))
        return response.json()['prefix']

    def _refresh_access_token(self):
        """\
        Refresh the JWT access token. If a refresh is not possible (e.g. the token has expired), will attempt
        to re-authenticate.

        :return: True if successful. Exception if not.
        """
        rqst = requests.session()
        try:
            rsp = rqst.post(self.jwt_url + "refresh/",
                            data={'refresh': self._refresh_token},
                            allow_redirects=False)

            if rsp.status_code == 200:
                self._access_token = rsp.json()['access']
                return True
            else:
                return self.authenticate()
        finally:
            if rqst is not None:
                rqst.close()

    def _authenticate_jwt(self):
        rqst = requests.session()
        try:
            rsp = rqst.post(self.jwt_url,
                            data={'username': self.username, 'password': self.password},
                            allow_redirects=False)

            if rsp.status_code in (HTTPStatus.BAD_REQUEST, HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                raise RuntimeError(f"Authentication failed (HTTP {rsp.status_code}): "
                                   f"the server at {self.service_url} did not accept the username and password.")
            if rsp.status_code != HTTPStatus.OK:
                # Not a verdict on the credentials: the server never got as far as checking them
                state = "It may be down or still starting up." if rsp.status_code >= 500 else \
                    "Please check the API URL."
                raise RuntimeError(f"Could not log in: the server at {self.service_url} answered "
                                   f"HTTP {rsp.status_code}. {state}")

            self._refresh_token = rsp.json()['refresh']
            self._access_token = rsp.json()['access']
            return True
        finally:
            if rqst is not None:
                rqst.close()

    def set_access_token(self, token):
        """Set the access token for Bearer authentication (e.g. from Auth0 device flow)."""
        self._access_token = token

    def authenticate(self):
        """\
        Authenticates with the API.

        :return: True
        """
        if self.anonymous:
            self.username = None
            return True
        elif self.api_key is not None:
            # With an API key there's no separate auth step, so we make sure everything works by querying user info
            info = self.user_info()
            self.username = info.username
            return True
        else:
            return self._authenticate_jwt()

    def _find_workspace_by_name(self, name, create, description=None):
        """\
        Finds a workspace by name.

        :param name: name of the workspace
        :param create: whether to create a new workspace or raise an exception if one doesn't exist
        :param description: optional description of the workspace
        :return: Workspace object

        """
        matches = [wx for wx in self.workspaces if wx.name == name]
        if len(matches) == 0:
            if create:
                wx = self.Workspace(name=name, description=description)
                wx.create()
                print(f"Created a new workspace: {wx.api_id}")
                return wx
            else:
                raise RuntimeError(f'Could not find workspace named "{name}"')
        elif len(matches) > 1:
            raise RuntimeError(f'Multiple (n={len(matches)}) workspaces match name "{name}". '
                               f'Please use an API ID instead.')
        else:
            return matches[0]

    def find_analysis(self, workspace, query):
        """\
        Finds an analysis within a workspace

        :param workspace: parent workspace (a gf.Workspace object)
        :param query: gf.Analysis, UUID string, ApiId, or FindByName
        :return: gf.Analysis object

        """
        api_id = try_parse_uuid4(query)

        if query is None:
            raise ValueError("Please specify an analysis")
        elif workspace is None:
            raise ValueError("Please specify a workspace")
        elif isinstance(query, gf_Analysis):
            return query
        elif is_notebook_name(query):
            return query  # will be set by the Jupyter extension
        elif isinstance(query, str):
            if api_id is not None:
                return self.Analysis(api_id=api_id)
            else:
                return workspace.get_analysis(name=query, description="", create=True)
        elif isinstance(query, ApiId):
            return self.Analysis(api_id=query.api_id)
        elif isinstance(query, FindByName):
            if workspace.analyses is None:
                workspace.fetch()

            return workspace.get_analysis(name=query.name, description=query.description, create=query.create)
        else:
            raise ValueError(f"Unsupported query type {query}")

    def find_figure(self, analysis, query):
        """\
        Finds a figure within an analysis

        :param analysis: parent analysis (a gf.Analysis object)
        :param query: gf.Figure, UUID string, ApiId, or FindByName
        :return: gf.Figure object

        """
        api_id = try_parse_uuid4(query)

        if query is None:
            raise ValueError("Please specify a query")
        elif analysis is None:
            raise ValueError("Please specify an analysis")
        elif isinstance(query, gf_Figure):
            return query
        elif isinstance(query, str):
            if api_id is not None:
                return self.Figure(api_id=api_id)
            else:
                return analysis.get_figure(name=query, description="", create=True)
        elif isinstance(query, ApiId):
            return self.Figure(api_id=query.api_id)
        elif isinstance(query, FindByName):
            if analysis.figures is None:
                analysis.fetch()

            return analysis.get_figure(name=query.name, description=query.description, create=query.create)
        else:
            raise ValueError(f"Unsupported query type {query}")

    def find_workspace(self, query): # pylint: disable=too-many-return-statements
        """\
        Finds a workspace.

        :param query: gf.Workspace, UUID string, ApiId, or FindByName. None means the account's own default:
               the primary workspace. A configured default workspace is the Session's business, not the client's.
        :return: gf.Workspace object

        """
        api_id = try_parse_uuid4(query)

        if query is None:
            if self.primary_workspace is not None:
                return self.primary_workspace
            elif len(self.workspaces) == 1:  # this will happen if we're using a scoped API token
                return self.workspaces[0]
            else:
                raise ValueError("Please specify a workspace")
        elif isinstance(query, gf_Workspace):
            return query
        elif isinstance(query, str):
            if api_id is not None:
                return self.Workspace(api_id=query)
            else:
                return self._find_workspace_by_name(query, create=True)
        elif isinstance(query, ApiId):
            return self.Workspace(api_id=query.api_id)
        elif isinstance(query, FindByName):
            return self._find_workspace_by_name(query.name, query.create, description=query.description)
        else:
            raise ValueError(f"Unsupported query type {query}")


    def user_info(self, username=None):
        """\
        Retrieves information about a user.

        :param username: username. Set to None for self.
        :return: UserInfo object.

        """
        if not username:
            return UserInfo.from_json(self._get("user").json()[0])
        else:
            return UserInfo.from_json(self._get("user/" + username).json())

    def update_user_info(self, user_info, username=None):
        """\
        Updates user information for a user.

        :param user_info: UserInfo instance
        :param username: optional username. This is for testing only -- you will get an error if attempting \
        to update information for anybody other than yourself.
        :return: refreshed UserInfo from server

        """
        response = self._put("user/" + (username or user_info.username) + "/", user_info.to_json())
        return UserInfo.from_json(response.json())

    @property
    def workspaces(self):
        """Returns a list of all workspaces that the current user is a member of."""
        # pylint: disable=no-member
        return self.Workspace.list()

    @property
    def organizations(self):
        """Returns a list of all organizations that the current user is a member of."""
        # pylint: disable=no-member
        return self.Organization.list()

    @property
    def primary_workspace(self):
        """\
        Returns the primary workspace for this user.

        :return: Workspace instance

        """
        if self._primary_workspace is not None:
            return self._primary_workspace

        primaries = [w for w in self.workspaces if w.workspace_type == "primary"]
        primaries = [w for w in primaries if any(wm.username == self.username \
                                                 and wm.membership_type == WorkspaceMembership.OWNER
                                                 for wm in w.get_members(unauthorized_error=False))]

        if self.api_key is not None and len(primaries) == 0:
            self._primary_workspace = None
            return self._primary_workspace

        pw = assert_one(primaries,
                        "No primary workspace found. Please contact support.",
                        "Multiple primary workspaces found. Please contact support.")

        self._primary_workspace = pw
        return self._primary_workspace

def load_ipython_extension(ip):
    """\
    Loads the Jupyter extension. Present here so that we can do "%load_ext gofigr" without having to refer
    to a subpackage.

    :param ip: IPython shell
    :return: None

    """
    # pylint: disable=import-outside-toplevel
    from gofigr.jupyter import _load_ipython_extension
    return _load_ipython_extension(ip)


class AssetSync:
    """Provides drop-in replacements for open, read_xlsx, read_csv which version the data with the GoFigr service."""

    def __init__(self, session):
        """\

        :param session: Session to sync under. Its workspace and analysis are where assets go, and its asset log
               is where they are recorded, so every figure the session publishes links the assets it read.
        """
        if not is_session(session):
            raise TypeError("AssetSync takes a Session, which says which workspace and analysis to sync under: "
                            "gofigr.Session(gf).sync")

        self.session = session
        self.gf = session.gf
        self.deferred_syncs = []
        self._bind_readers()

    @property
    def workspace_id(self):
        """API ID of the session's workspace."""
        return self.session.workspace.api_id

    @property
    def analysis_id(self):
        """API ID of the session's analysis, or None while it is pending or unset."""
        return self.session.analysis_id

    @property
    def asset_log(self):
        """The session's asset log: asset API ID -> the revision of it that was read."""
        return self.session.asset_log

    @property
    def revisions(self):
        """\
        Returns all revisions in the log.
        """
        return self.asset_log.values()

    def clear_revisions(self):
        """\
        Clears the revision log
        """
        self.asset_log.clear()

    def _new_asset(self, pathlike):
        """\
        Creates a new asset from the given pathlike object.

        :param pathlike: local path to the asset e.g. ~/test.txt
        :return: Asset instance

        """
        logging.debug(f"Creating new asset for {pathlike}")
        ds = self.gf.Asset(name=os.path.basename(pathlike),
                           workspace=self.gf.Workspace(api_id=self.workspace_id),
                           analysis=self.gf.Analysis(api_id=self.analysis_id) if self.analysis_id else None)
        ds.create()
        logging.debug(f"Created asset {ds.api_id}")
        return ds

    def _new_revision(self, pathlike):
        """\
        Creates a new revision from the given pathlike object. The revision will be created under an
        existing Asset if one with the same basename already eixsts. Otherwise, a new asset will be created.

        """
        logging.debug("New revision detected. Syncing...")
        assets = self.gf.Asset.find_by_name(os.path.basename(pathlike), analysis=self.analysis_id)
        logging.debug(f"Found assets: {assets}")

        # First, figure out which asset we're syncing to
        if len(assets) == 0:
            ds = self._new_asset(pathlike)
        elif len(assets) == 1:
            ds = assets[0]
        else:
            warnings.warn(f"Multiple assets with the same name found. Defaulting to first: "
                          f"{[d.api_id for d in assets]}")
            ds = assets[0]

        logging.debug(f"Creating a new revision for asset {ds.api_id} with path {pathlike}")

        # Now create the revision under the asset
        rev = self.gf.AssetRevision(asset=ds,
                                    data=[self.gf.FileData.read(pathlike)]).create()
        return rev

    def register(self, revision):
        """\
        Records an existing revision as an input of every figure published from now on, without
        hashing or uploading anything: for data that came FROM GoFigr (see gofigr.jupyter.use_asset),
        where the revision is already known.

        :param revision: AssetRevision instance
        :return: the revision
        """
        return self._log(revision)

    def _log(self, revision, is_new_revision=False):
        """\
        Stores a revision in the log.

        """
        revision.is_new_revision = is_new_revision
        self.asset_log[revision.asset.api_id] = revision  # only keep the latest revision for each asset
        logging.debug(f"Logged revision {revision.api_id} for asset {revision.asset.api_id}")
        logging.debug(f"Current revision cache: {self.asset_log.keys()}")
        return revision

    def process_deferred_syncs(self):
        """Runs sync_revision for each stashed path now that analysis is resolved, then clears the list."""
        while self.deferred_syncs:
            pathlike = self.deferred_syncs.pop(0)
            rev = self.sync_revision(pathlike)
            if rev:
                logging.info(f"Asset synced: {rev.app_url}")
                AssetWidget(rev).show()

    def sync_revision(self, pathlike):
        """\
        Syncs an asset: calculates the checksum for the file and either uploads it to GoFigr (if checksum isn't found)
        or returns the existing revision.

        :param pathlike: path to the file
        :return: AssetRevision instance

        """
        if self.session.analysis_pending:
            logging.debug(f"Analysis pending, deferring sync for {pathlike}")
            self.deferred_syncs.append(pathlike)
            return None

        # Grab the checksum
        logging.debug(f"Syncing {pathlike}")

        checksum = self._calc_checksum(pathlike)
        if checksum is None:
            warnings.warn(f"Unable to calculate checksum for {pathlike}. Skipping sync.")
            return None

        logging.debug(f"Calculated checksum for {pathlike}: {checksum}")

        # Check if we already have this asset
        revisions = self.gf.AssetRevision.find_by_hash(checksum, "blake3", analysis=self.analysis_id)

        if len(revisions) == 0:
            return self._log(self._new_revision(pathlike), is_new_revision=True)
        elif len(revisions) == 1:
            logging.debug(f"Found existing revision {revisions[0].api_id}")
            return self._log(revisions[0])
        else:
            unique_asset_ids = set(rev.asset.api_id for rev in revisions)
            if len(unique_asset_ids) == 1:
                logging.debug(f"Found {len(revisions)} revisions of the same asset "
                              f"({revisions[0].asset.api_id}) with matching checksum. "
                              f"Returning first: {revisions[0].api_id}")
            else:
                logging.debug(f"Found {len(revisions)} revisions across {len(unique_asset_ids)} assets "
                              f"with the same checksum. This can happen if multiple clients sync "
                              f"simultaneously. Defaulting to first: {revisions[0].api_id}")
            return self._log(revisions[0])

    def __call__(self, *args, **kwargs):
        """Same as AssetSync.sync()"""
        return self.sync(*args, **kwargs)


    def sync(self, pathlike, quiet=False):
        """\
        Syncs an asset: calculates the checksum for the file and either uploads it to GoFigr (if checksum isn't found)
        or returns the existing revision.

       :param pathlike: path to the file
       :param quiet: suppress Jupyter widget output
       :return: pathlike

        """
        rev = self.sync_revision(pathlike)
        if rev:
            logging.info(f"Asset synced: {rev.app_url}")

            if not quiet:
                AssetWidget(rev).show()
        return pathlike


    @contextlib.contextmanager
    def open_and_get_revision(self, pathlike, *args, **kwargs):
        """Syncs the data at pathlike with GoFigr and returns a tuple of file handle, AssetRevision instance."""
        f = None
        try:
            rev = self.sync_revision(pathlike)
            if rev:
                logging.info(f"Asset synced: {rev.app_url}")
                AssetWidget(rev).show()

            f = open(pathlike, *args, **kwargs)  # pylint: disable=unspecified-encoding
            yield f, rev
        finally:
            if f is not None and not f.closed:
                f.close()

    @contextlib.contextmanager
    def open(self, pathlike, *args, **kwargs):
        """Syncs the data at pathlike with GoFigr and returns an open file handle. Drop-in replacement for open()."""
        with self.open_and_get_revision(pathlike, *args, **kwargs) as (f, _):
            yield f

    def _wrap_reader(self, func):
        """Wraps a pandas reader function (e.g. read_csv) to provide data versioning and sync."""
        def wrapper(pathlike, *args, **kwargs):
            logging.debug(f"Calling {func.__name__} for {pathlike}")
            with self.open_and_get_revision(pathlike, 'rb') as (f, rev):
                frame = func(f, *args, **kwargs)
                if rev is not None:
                    frame.attrs = {REVISION_ATTR: rev.api_id}
                return frame
        return wrapper

    def _calc_checksum(self, pathlike):
        """Calculates a checksum for a file"""
        try:
            path = os.fspath(pathlike)
            if os.path.exists(path):
                if blake3 is None:
                    raise ImportError("blake3 is required for content hashing (pip install blake3)")
                file_hasher = blake3(max_threads=blake3.AUTO)  # pylint: disable=not-callable
                file_hasher.update_mmap(path)
                return file_hasher.hexdigest()
            else:
                warnings.warn(f"Path does not exist: {pathlike}")
                return None
        except TypeError:
            warnings.warn(
                "This type of input isn't supported yet. Please consider submitting an issue here: "
                "https://github.com/GoFigr/gofigr-python/issues")
            return None

    def _bind_readers(self):
        """Binds all supported pandas reader functions."""
        for name in PANDAS_READERS:
            setattr(self, name, self._wrap_reader(getattr(pd, name)))



def is_session(obj):
    """\
    True if obj is a Session. Use this in place of isinstance: %reload_ext gofigr re-creates the classes in
    this module, so a session made before the reload is not an instance of the Session class made after it.
    """
    return getattr(obj, "_gofigr_kind", None) == "session"


def is_notebook_name(obj):
    """True if obj is a NotebookName marker. Safe across %reload_ext gofigr, like is_session."""
    return getattr(obj, "_gofigr_kind", None) == "notebook_name"


class Session:
    """\
    A client plus where its work goes: one workspace, one analysis, and the log of assets read so far.

    This is the single holder of that context. A Publisher and an AssetSync both take a session and have no
    workspace or analysis of their own, so the figures a session publishes and the assets it syncs always land
    in the same place, and every figure links the assets that were read before it.

    Anything the session does not define is looked up on the client, so a session can be used wherever a
    GoFigr client is expected: session.Revision(...), session.workspaces, and so on.

    """

    _gofigr_kind = "session"

    def __init__(self, gf=None, workspace=None, analysis=None, asset_log=None, settings=None):
        """\

        :param gf: GoFigr client. Defaults to a new one made from the settings.
        :param workspace: gf.Workspace, API ID, workspace name, ApiId or FindByName. If None, the workspace
               in the settings (GF_WORKSPACE, or the "workspace" entry gfconfig writes) and failing that the
               account's primary workspace.
        :param analysis: gf.Analysis, API ID, analysis name, ApiId, FindByName or NotebookName. If None, the
               analysis in the settings (GF_ANALYSIS or the config file) and failing that the name of the
               running script.
        :param asset_log: dictionary to record assets in: asset API ID -> revision read. Defaults to a new one.
        :param settings: Settings to use. Defaults to the client's, so that one program resolves its
               configuration once; Settings() uses the built-in defaults only.

        """
        self.gf = gf if gf is not None else GoFigr(settings=settings)
        self.settings = settings or getattr(self.gf, "settings", None) or Settings.load()
        self.asset_log = asset_log if asset_log is not None else {}
        self._sync = None
        self._publisher = None

        self.workspace = self._resolve_workspace(workspace)
        self.analysis = self._resolve_analysis(analysis if analysis is not None else self.settings.analysis)

        for name in PANDAS_READERS:
            self._bind_reader(name)

    def __getattr__(self, name):
        # Only reached for attributes the session does not define: hand those to the client.
        if name.startswith("__") or "gf" not in self.__dict__:
            raise AttributeError(name)
        return getattr(self.__dict__["gf"], name)

    def _resolve_workspace(self, workspace):
        """An argument wins. Otherwise the workspace in the settings, which must be one this account can use."""
        if workspace is not None:
            return self.gf.find_workspace(workspace).fetch()

        configured = self.settings.workspace
        if configured is None:
            return self.gf.find_workspace(None).fetch()
        if not isinstance(configured, str):  # a Workspace, ApiId or FindByName passed as a setting
            return self.gf.find_workspace(configured).fetch()

        if try_parse_uuid4(configured) is not None:
            matches = [wx for wx in self.gf.workspaces if wx.api_id == configured.lower()]
        else:
            matches = [wx for wx in self.gf.workspaces if wx.name == configured]

        if len(matches) != 1:
            # Typical cause: credentials for one account or server, and a config file written for another.
            # Publishing somewhere other than the configured workspace would be worse than stopping.
            problem = "is not among the workspaces this account can access" if len(matches) == 0 \
                else f"matches {len(matches)} workspaces; use its API ID"
            raise ValueError(f'The default workspace "{configured}", set by {self.settings.where("workspace")}, '
                             f'{problem}. Pass workspace=... or change the setting.')
        return matches[0].fetch()

    def _resolve_analysis(self, analysis):
        """None means the running script; the string form of NotebookName comes from the environment."""
        if analysis is None:
            script = sys.argv[0] if sys.argv else ""
            if get_ipython() is not None or not script or not os.path.isfile(script):
                raise ValueError("Please specify an analysis: there is no running script to name it after.")
            analysis = os.path.splitext(os.path.basename(script))[0]
        elif str(analysis) == "NotebookName":
            analysis = NotebookName()

        return self.gf.find_analysis(self.workspace, analysis)

    def at(self, workspace=None, analysis=None):
        """\
        Returns a session on the same client and asset log that publishes and syncs somewhere else.

        :param workspace: workspace of the new session. Defaults to this session's.
        :param analysis: analysis of the new session. Defaults to this session's, unless the workspace changes:
               then it is required, because an analysis belongs to one workspace.
        :return: Session

        """
        if workspace is not None and analysis is None:
            raise ValueError("Please specify the analysis to use in the other workspace")
        return Session(self.gf,
                       workspace=workspace if workspace is not None else self.workspace,
                       analysis=analysis if analysis is not None else self.analysis,
                       asset_log=self.asset_log, settings=self.settings)

    @property
    def workspace_id(self):
        """API ID of the session's workspace."""
        return self.workspace.api_id

    @property
    def analysis_id(self):
        """API ID of the session's analysis, or None while it is pending or unset."""
        if self.analysis is not None and not self.analysis_pending:
            return self.analysis.api_id
        return None

    @property
    def analysis_pending(self):
        """True while the analysis is the notebook's name and that name is not known yet."""
        return is_notebook_name(self.analysis)

    @property
    def sync(self):
        """The session's AssetSync: versions files with GoFigr as they are read."""
        if self._sync is None:
            self._sync = AssetSync(self)
        return self._sync

    def open(self, *args, **kwargs):
        """Drop-in replacement for open() which versions the file with GoFigr. See AssetSync.open."""
        return self.sync.open(*args, **kwargs)

    def _bind_reader(self, name):
        # pylint: disable=unnecessary-lambda
        setattr(self, name, lambda *args, **kwargs: getattr(self.sync, name)(*args, **kwargs))

    @property
    def publisher(self):
        """The session's Publisher, created with default options the first time it is needed."""
        if self._publisher is None:
            from gofigr.publisher import Publisher  # pylint: disable=import-outside-toplevel, cyclic-import
            self._publisher = Publisher(session=self)
        return self._publisher

    @publisher.setter
    def publisher(self, value):
        self._publisher = value

    def publish(self, *args, **kwargs):
        """Publishes a figure to the session's analysis. See Publisher.publish for the arguments."""
        return self.publisher.publish(*args, **kwargs)


_DEFAULT_SESSION = None


def init(**kwargs):
    """\
    Starts the default session for a script: gofigr.init(), then session.publish(fig) and session.read_csv(path).
    Takes the arguments of Session. Calling it again replaces the default session.

    :return: Session

    """
    global _DEFAULT_SESSION  # pylint: disable=global-statement
    _DEFAULT_SESSION = Session(**kwargs)
    return _DEFAULT_SESSION


def get_session():
    """\
    Returns the active session: the notebook's if the Jupyter extension is configured, else the one started
    with gofigr.init().

    :return: Session, or None if there is none

    """
    try:
        from gofigr.jupyter import _get_extension_nocheck  # pylint: disable=import-outside-toplevel, cyclic-import
        ext = _get_extension_nocheck()
        if ext is not None and ext.configured and ext.session is not None:
            return ext.session
    except Exception:  # pylint: disable=broad-exception-caught
        pass  # no IPython shell
    return _DEFAULT_SESSION


class NotebookName:
    """\
    Used as argument to configure() to specify that we want the analysis name to default to the name of the notebook
    """
    _gofigr_kind = "notebook_name"

    def __repr__(self):
        return "NotebookName"

ApiId = namedtuple("ApiId", ["api_id"])

class FindByName:
    """\
    Used as argument to configure() to specify that we want to find an analysis/workspace by name instead
    of using an API ID
    """
    def __init__(self, name, description=None, create=False):
        self.name = name
        self.description = description
        self.create = create

    def __repr__(self):
        return f"FindByName(name={self.name}, description={self.description}, create={self.create})"
