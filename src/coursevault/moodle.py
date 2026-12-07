"""Small client for the Moodle web-service REST API (the same API the Moodle mobile app uses)."""
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

import requests

USER_AGENT = "CourseVault/0.1 (personal course archiver; HCMUT Cloud Computing project)"


class MoodleError(Exception):
    """The API answered with an exception object."""

    def __init__(self, errorcode: str, message: str):
        super().__init__(f"{errorcode}: {message}")
        self.errorcode = errorcode


class TokenInvalid(MoodleError):
    """The token expired or was revoked. Run tools/get_token.py again."""


@dataclass
class RemoteFile:
    course_id: int
    course_name: str
    section: str
    module_name: str
    module_type: str
    cmid: int
    filepath: str
    filename: str
    fileurl: str
    filesize: int
    timemodified: int
    mimetype: str

    @property
    def key(self) -> str:
        """Stable identity of a file inside Moodle (does not change when the lecturer re-uploads it)."""
        return f"{self.course_id}:{self.cmid}:{self.filepath}{self.filename}"

    def to_message(self) -> dict:
        return {**self.__dict__, "key": self.key}


class Moodle:
    def __init__(self, base_url: str, token: str, interval: float = 0.5, session: requests.Session | None = None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.interval = interval
        self.http = session or requests.Session()
        self.http.headers["User-Agent"] = USER_AGENT
        self._last = 0.0

    # ---- low level -------------------------------------------------------
    def _wait(self):
        delay = self.interval - (time.monotonic() - self._last)
        if delay > 0:
            time.sleep(delay)
        self._last = time.monotonic()

    def call(self, function: str, **params):
        self._wait()
        data = {"wstoken": self.token, "wsfunction": function, "moodlewsrestformat": "json"}
        data.update(_flatten(params))
        r = self.http.post(f"{self.base_url}/webservice/rest/server.php", data=data, timeout=60)
        r.raise_for_status()
        body = r.json()
        if isinstance(body, dict) and "exception" in body:
            code = body.get("errorcode", "unknown")
            cls = TokenInvalid if code in ("invalidtoken", "accessexception") else MoodleError
            raise cls(code, body.get("message", ""))
        return body

    # ---- API wrappers ----------------------------------------------------
    def site_info(self) -> dict:
        return self.call("core_webservice_get_site_info")

    def courses(self, userid: int) -> list[dict]:
        return self.call("core_enrol_get_users_courses", userid=userid)

    def contents(self, course_id: int) -> list[dict]:
        return self.call("core_course_get_contents", courseid=course_id)

    def download_url(self, fileurl: str) -> str:
        """Moodle file URLs need the token as a query parameter."""
        parts = urlsplit(fileurl)
        query = [(k, v) for k, v in parse_qsl(parts.query) if k != "token"] + [("token", self.token)]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))

    def files_in_course(self, course: dict) -> list[RemoteFile]:
        return list(iter_files(course, self.contents(course["id"])))


def iter_files(course: dict, sections: list[dict]):
    """Yield every downloadable file in a course's contents (resources, folders, and any module with files)."""
    for section in sections:
        section_name = section.get("name") or f"Section {section.get('section', '')}"
        for module in section.get("modules", []):
            for item in module.get("contents", []) or []:
                if item.get("type") != "file" or item.get("isexternalfile"):
                    continue
                yield RemoteFile(
                    course_id=int(course["id"]),
                    course_name=course.get("fullname") or course.get("shortname") or str(course["id"]),
                    section=section_name,
                    module_name=module.get("name", ""),
                    module_type=module.get("modname", ""),
                    cmid=int(module["id"]),
                    filepath=item.get("filepath") or "/",
                    filename=item["filename"],
                    fileurl=item["fileurl"],
                    filesize=int(item.get("filesize") or 0),
                    timemodified=int(item.get("timemodified") or 0),
                    mimetype=item.get("mimetype") or "application/octet-stream",
                )


def _flatten(params: dict, prefix: str = "") -> dict:
    """Moodle REST wants arrays as name[0]=..., name[0][key]=..."""
    out = {}
    for key, value in params.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, dict):
            out.update(_flatten(value, name))
        elif isinstance(value, (list, tuple)):
            out.update(_flatten({str(i): v for i, v in enumerate(value)}, name))
        elif isinstance(value, bool):
            out[name] = int(value)
        else:
            out[name] = value
    return out
