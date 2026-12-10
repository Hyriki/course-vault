"""How BK-LMS names things, turned into folders.

Course full names look like:
    "Cloud computing (CO3141)_THOẠI NAM (CLC_HK261) [CC01]"     -> CO3141, semester HK261
    "Cấu trúc Dữ liệu và Giải Thuật (CO2003)_HK241_ALL"          -> CO2003, HK241
    "Cloud computing (CO3141)_Video"                             -> CO3141, the course's video library
    "Lớp Chủ nhiệm (LCN)_NGUYỄN ĐỨC THÁI (CTTA_HK251)"           -> no code: grouped by its title
idnumber is often "20261_CO3141_..." (year 2026, semester 1 = HK261), used when the name has no HKxxx.

Folders: <Course title (CODE)> / [<HKxxx> only if the course is in several semesters] / <file type> / ...
"""
import re
from dataclasses import dataclass

SEM_RE = re.compile(r"HK(\d{3})")
IDNUM_SEM_RE = re.compile(r"^20(\d{2})(\d)_")
CODE_RE = re.compile(r"\(([A-Z]{2,4}\d{3,4}[A-Z]?)\)")
VIDEO_SEMESTER = "Video"        # the "<course>_Video" courses: lecture videos shared by every semester
NO_SEMESTER = "Khác"            # courses with no semester (surveys, general pages)


@dataclass(frozen=True)
class CourseInfo:
    code: str          # CO3141, or the title when the course has no code
    title: str         # Cloud computing
    semester: str      # HK261 / Video / Khác
    is_video: bool

    @property
    def folder(self) -> str:
        return f"{self.title} ({self.code})" if self.code != self.title else self.title


def parse_course(fullname: str, shortname: str = "", idnumber: str = "") -> CourseInfo:
    fullname = (fullname or "").strip()
    is_video = fullname.endswith("_Video") or (shortname or "").upper().startswith("VIDEO_")
    code_m = CODE_RE.search(fullname)
    if code_m:
        code = code_m.group(1)
        title = fullname[:code_m.start()].strip()
    else:
        code = ""
        title = re.split(r"_|\(", fullname, maxsplit=1)[0].strip() or fullname
    sem_m = SEM_RE.search(fullname) or SEM_RE.search(shortname or "") or SEM_RE.search(idnumber or "")
    if is_video:
        semester = VIDEO_SEMESTER
    elif sem_m:
        semester = f"HK{sem_m.group(1)}"
    elif IDNUM_SEM_RE.match(idnumber or ""):
        m = IDNUM_SEM_RE.match(idnumber)
        semester = f"HK{m.group(1)}{m.group(2)}"
    else:
        semester = NO_SEMESTER
    return CourseInfo(code=code or title, title=title or code, semester=semester, is_video=is_video)


def semester_sort_key(semester: str):
    """Newest semester first; Video and Khác after all real semesters."""
    m = re.fullmatch(r"HK(\d{3})", semester)
    return (0, -int(m.group(1))) if m else (1, 0 if semester == VIDEO_SEMESTER else 1)


def semester_label(semester: str) -> str:
    m = re.fullmatch(r"HK(\d{2})(\d)", semester)
    if not m:
        return {VIDEO_SEMESTER: "Video bài giảng (mọi học kỳ)", NO_SEMESTER: "Không theo học kỳ"}.get(semester, semester)
    yy, s = int(m.group(1)), m.group(2)
    names = {"1": "Học kỳ 1", "2": "Học kỳ 2", "3": "Học kỳ hè"}
    return f"{semester} · {names.get(s, 'Học kỳ ' + s)} {2000 + yy}-{2001 + yy}"


# ---- file types ----------------------------------------------------------
TYPES = ["Video", "Tài liệu", "Slide", "Bảng tính", "Hình ảnh", "Âm thanh", "Code & nén", "Khác"]
_EXT = {
    "Video": {"mp4", "mkv", "mov", "avi", "webm", "m4v", "wmv", "flv"},
    "Tài liệu": {"pdf", "doc", "docx", "txt", "md", "rtf", "odt", "tex", "epub"},
    "Slide": {"ppt", "pptx", "pps", "ppsx", "key", "odp"},
    "Bảng tính": {"xls", "xlsx", "csv", "ods"},
    "Hình ảnh": {"png", "jpg", "jpeg", "gif", "bmp", "svg", "webp", "heic"},
    "Âm thanh": {"mp3", "wav", "m4a", "aac", "ogg", "flac"},
    "Code & nén": {"zip", "rar", "7z", "tar", "gz", "py", "c", "cpp", "h", "java", "js", "ts", "ipynb", "sql",
                   "html", "css", "json", "xml", "asm", "s", "v", "sv", "vhd", "jar"},
}


def file_type(filename: str, mimetype: str = "") -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    for kind, exts in _EXT.items():
        if ext in exts:
            return kind
    mt = (mimetype or "").lower()
    if mt.startswith("video/"):
        return "Video"
    if mt.startswith("image/"):
        return "Hình ảnh"
    if mt.startswith("audio/"):
        return "Âm thanh"
    if mt == "application/pdf" or mt.startswith("text/"):
        return "Tài liệu"
    return "Khác"


def subjects(courses: list[dict]) -> list[dict]:
    """Group stored courses (items with name, course_id) into subjects by course code.

    Returns [{code, title, folder, semesters: [{semester, label, course_ids}], multi}], sorted by title.
    `multi` is True when the subject has more than one semester (including its Video course), which
    is when the archive shows semester subfolders.
    """
    by_code: dict[str, dict] = {}
    for c in courses:
        info = parse_course(c.get("name", ""), c.get("shortname", ""), c.get("idnumber", ""))
        s = by_code.setdefault(info.code, {"code": info.code, "titles": [], "semesters": {}})
        s["titles"].append((info.is_video, semester_sort_key(info.semester), info.title))
        s["semesters"].setdefault(info.semester, []).append(int(c["course_id"]))
    out = []
    for code, s in by_code.items():
        # Prefer the Video course's title (consistent casing), else the newest semester's.
        title = sorted(s["titles"], key=lambda t: (not t[0], t[1]))[0][2]
        sems = [{"semester": k, "label": semester_label(k), "course_ids": v}
                for k, v in sorted(s["semesters"].items(), key=lambda kv: semester_sort_key(kv[0]))]
        out.append({"code": code, "title": title, "folder": f"{title} ({code})" if code != title else title,
                    "semesters": sems, "multi": len(sems) > 1})
    return sorted(out, key=lambda s: s["title"].lower())


def by_semester(courses: list[dict]) -> list[dict]:
    """Courses grouped by semester for the home page: [{semester, label, courses: [...]}], newest first."""
    groups: dict[str, list] = {}
    for c in courses:
        info = parse_course(c.get("name", ""), c.get("shortname", ""), c.get("idnumber", ""))
        groups.setdefault(info.semester, []).append({**c, "code": info.code, "title": info.title})
    return [{"semester": k, "label": semester_label(k), "courses": sorted(v, key=lambda c: c["title"].lower())}
            for k, v in sorted(groups.items(), key=lambda kv: semester_sort_key(kv[0]))]
