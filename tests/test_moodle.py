from coursevault.moodle import Moodle, _flatten, iter_files


def test_iter_files_skips_non_files(contents):
    files = list(iter_files({"id": 1, "fullname": "C"}, contents))
    assert [f.filename for f in files] == ["Intro.pdf", "lab1.zip", "huge.mp4"]
    assert files[1].key == "1:601:/labs/lab1.zip"
    assert files[1].section == "Week 1"


def test_download_url_adds_token():
    m = Moodle("https://lms.example", "SECRET")
    url = m.download_url("https://lms.example/webservice/pluginfile.php/1/a.pdf?forcedownload=1&token=old")
    assert url.endswith("forcedownload=1&token=SECRET")


def test_flatten_arrays():
    assert _flatten({"options": [{"name": "a", "value": True}]}) == {"options[0][name]": "a", "options[0][value]": 1}
