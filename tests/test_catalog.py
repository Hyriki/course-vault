from coursevault.catalog import by_semester, file_type, parse_course, semester_label, subjects

# Real BK-LMS course name shapes
NAMES = {
    1: "Cloud computing (CO3141)_THOẠI NAM (CLC_HK261) [CC01]",
    2: "Cloud computing (CO3141)_Video",
    3: "Cấu trúc Dữ liệu và Giải Thuật (CO2003)_HK241_ALL",
    4: "Data Structures and AlgoriThms (CO2003)_NGUYỄN HỨA PHÙNG (CLC_HK241) [CC02,CC03]",
    5: "Discrete Structures for Computing (CO1007)_Trần Tuấn Anh (CLC_HK232) [CC03,CC06]",
    6: "Discrete Structures for Computing (CO1007)_Trần Hồng Tài (CLC_HK243) [CC01]",
    7: "Computer Architecture (Lab) (CO2008)_Nguyễn Thành Lộc (CLC_HK241) [CC02]",
    8: "Lớp Chủ nhiệm (LCN)_NGUYỄN ĐỨC THÁI (CTTA_HK251)",
    9: "KHẢO SÁT CHUNG SỰ HÀI LÒNG CỦA NGƯỜI HỌC",
}


def test_parse_course():
    c = parse_course(NAMES[1])
    assert (c.code, c.title, c.semester, c.folder) == ("CO3141", "Cloud computing", "HK261", "Cloud computing (CO3141)")
    assert parse_course(NAMES[2]).semester == "Video"
    assert parse_course(NAMES[3]).semester == "HK241"
    assert parse_course(NAMES[7]).code == "CO2008" and parse_course(NAMES[7]).title == "Computer Architecture (Lab)"
    assert parse_course(NAMES[8]).semester == "HK251"
    assert parse_course(NAMES[9]).semester == "Khác"
    assert parse_course("X (AB1234)_foo", idnumber="20252_AB1234_1").semester == "HK252"
    assert semester_label("HK261") == "HK261 · Học kỳ 1 2026-2027"
    assert semester_label("HK243").startswith("HK243 · Học kỳ hè")


def test_grouping():
    courses = [{"course_id": i, "name": n} for i, n in NAMES.items()]
    groups = by_semester(courses)
    assert [g["semester"] for g in groups] == ["HK261", "HK251", "HK243", "HK241", "HK232", "Video", "Khác"]
    subs = {s["code"]: s for s in subjects(courses)}
    assert subs["CO3141"]["multi"] and [x["semester"] for x in subs["CO3141"]["semesters"]] == ["HK261", "Video"]
    assert subs["CO3141"]["title"] == "Cloud computing"
    assert not subs["CO2003"]["multi"] and subs["CO2003"]["semesters"][0]["course_ids"] == [3, 4]
    assert [x["semester"] for x in subs["CO1007"]["semesters"]] == ["HK243", "HK232"]


def test_file_type():
    assert file_type("lec1.pdf") == "Tài liệu"
    assert file_type("w2.pptx") == "Slide"
    assert file_type("rec.mp4") == "Video"
    assert file_type("lab1.zip") == "Code & nén"
    assert file_type("noext", "video/quicktime") == "Video"
    assert file_type("x.bin") == "Khác"
