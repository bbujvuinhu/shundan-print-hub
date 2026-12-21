"""Ephemeral signing keys and in-memory HTTP responses. No live network."""
import base64
import hashlib
import json
from io import BytesIO
from threading import Event
import pytest
from Cryptodome.PublicKey import ECC
from Cryptodome.Signature import eddsa

from src import updates

KEY = ECC.generate(curve="Ed25519")
PUBLIC = KEY.public_key().export_key(format="raw")
DATA = b"synthetic fixture" * 48000


def signed(version="0.3", **extra):
    release = dict(version=version, product="shundan", platform="windows-x64",
                   size=len(DATA), sha256=hashlib.sha256(DATA).hexdigest(),
                   file=f"shundan-{version}-x64.exe", notes="核对顺序\n保留原件")
    release.update(extra)
    canonical = json.dumps(release, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    signature = eddsa.new(KEY, "rfc8032").sign(canonical)
    return json.dumps(dict(release=release, signature=base64.b64encode(signature).decode())).encode()


def test_signed_release():
    raw = signed()
    assert updates.verify(raw, PUBLIC).version == "0.3"
    for invalid in (raw.replace(b"0.3", b"0.4"), signed(file="../app.exe"),
                    signed(product="other"), signed(platform="mac"), signed(size=True),
                    signed(size=2**40), signed(version="00.3"), signed(notes="<img>"),
                    raw.replace(b'"release":', b'"release":null,"release":'),
                    raw + b" " * 20000):
        with pytest.raises(updates.Failure):
            updates.verify(invalid, PUBLIC)
    with pytest.raises(updates.Failure):
        updates.verify(raw)


@pytest.mark.parametrize("value", ["0", "0.02", "0.1.", "v0.2", "-1.1", "00.3.4", "0.2.0.1", 2])
def test_reject_ambiguous_versions(value):
    with pytest.raises(updates.Failure):
        updates.parts(value)


def test_numeric_versions_and_channel():
    assert updates.parts("0.2") == updates.parts("0.2.0") < updates.parts("0.2.1") < updates.parts("0.10")
    root = updates.DEFAULT_SOURCE
    manifest = root + "stable.json"
    tagged = root.replace("/latest/download/", "/download/v0.2/") + "stable.json"
    assert updates._github_redirect(manifest, tagged) == tagged
    assert updates._asset_url(root, "shundan-0.2-x64.exe") == tagged.replace("stable.json", "shundan-0.2-x64.exe")
    cdn = f"https://release-assets.githubusercontent.com/github-production-release-asset/{updates.REPOSITORY_ID}/a00-2?url=signed"
    assert updates._github_redirect(tagged, cdn) == cdn
    for link in (tagged.replace("/v0.2/", "/dev/"), tagged.replace("https:", "http:"),
                 tagged.replace("/bbujvuinhu/", "/unknown/"), cdn, "", tagged+"#fragment"):
        with pytest.raises(updates.Failure):
            updates._github_redirect(manifest, link)
    for link in (cdn.replace("https:", "http:"), cdn.replace(".com/", ".com.invalid/"),
                 cdn.replace(str(updates.REPOSITORY_ID), "0"), cdn.replace("https://", "https://user@"),
                 cdn.replace("a00-2", ".."), cdn+"#fragment", cdn + "\n"):
        with pytest.raises(updates.Failure):
            updates._github_redirect(tagged, link)
    for link in ("http://example.org", "https://user@example.org", "https://example.org:19000",
                 "https://example.org/../private", "https://example.org/?key=x"):
        with pytest.raises(updates.Failure):
            updates.source(link)


class Reply(BytesIO):
    def __init__(self, data, status=200, **headers):
        super().__init__(data)
        self.status = status
        self.length = len(data)
        self.headers = headers

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read1(self, size):
        block = super().read1(size)
        self.length -= len(block)
        return block


@pytest.fixture
def http(monkeypatch):
    replies = []
    calls = []

    class Server:
        def __init__(self, host, port, timeout):
            self.host = host
            assert port in (443, None)

        def request(self, method, path, headers):
            calls.append((self.host, method, path, headers))

        def getresponse(self):
            return replies.pop(0)

        def close(self):
            pass

    monkeypatch.setattr(updates.http.client, "HTTPSConnection", Server)
    return replies, calls


def test_public_check_only_sends_static_headers(http, tmp_path):
    replies, calls = http
    raw = signed("0.2")
    root = updates.DEFAULT_SOURCE
    replies.extend([Reply(b"", 302, Location=root.replace("/latest/download/", "/download/v0.2/")+"stable.json"),
                    Reply(b"", 302, Location=f"https://release-assets.githubusercontent.com/github-production-release-asset/{updates.REPOSITORY_ID}/abcd?x=1"),
                    Reply(raw)])
    client = updates.Client(tmp_path, PUBLIC)
    assert client.check(root).raw == raw
    assert len(calls) == 3 and not replies
    for host, method, path, headers in calls:
        assert method == "GET"
        assert set(headers) == {"Accept-Encoding", "User-Agent", "Connection", "Cache-Control"}
    assert client.next_release() is None


def test_download_resume_verify_activate_and_revert(tmp_path, http):
    replies, calls = http
    client = updates.Client(tmp_path, PUBLIC)
    client.started()
    replies.append(Reply(signed()))
    release = client.check(updates.DEFAULT_SOURCE)
    package = tmp_path / release.name
    partial = package.with_suffix(".exe.part")
    partial.write_bytes(DATA[:400])
    replies.append(Reply(DATA[400:], 206, **{"Content-Range": "bytes 401-500/501"}))
    with pytest.raises(updates.Failure, match="续传"):
        client.download(release)
    assert not package.exists()
    replies.append(Reply(DATA[400:], 206, **{"Content-Range": f"bytes 400-{len(DATA)-1}/{len(DATA)}"}))
    assert client.download(release).read_bytes() == DATA
    assert calls[-1][-1]["Range"] == "bytes=400-"
    assert "/download/v0.3/" in calls[-1][2]
    with pytest.raises(updates.Failure, match="忙"):
        client.activate(release, busy=lambda: True)
    assert client.next_release() is None
    package.write_bytes(b"x"*len(DATA))
    with pytest.raises(updates.Failure):
        client.activate(release)
    assert client.next_release() is None
    package.write_bytes(DATA)
    client.activate(release)
    assert client.next_release().raw == release.raw
    client.rollback()
    assert client.next_release() is None
    assert client.state()["floor"] == "0.2"
    for alternate in (signed("0.1"), signed("0.3", notes="换包")):
        replies.append(Reply(alternate))
        with pytest.raises(updates.Failure):
            client.check(updates.DEFAULT_SOURCE)


def test_interruption_and_corrupt_package(tmp_path, http):
    replies, _ = http
    client = updates.Client(tmp_path, PUBLIC)
    replies.extend([Reply(signed()), Reply(DATA)])
    r = client.check(updates.DEFAULT_SOURCE)
    cancel = Event()
    with pytest.raises(updates.Cancelled):
        client.download(r, cancel, lambda done, total: cancel.set() if done else None)
    assert 0 < (tmp_path/(r.name+".part")).stat().st_size < len(DATA)
    replies.append(Reply(b"x"*len(DATA)))
    with pytest.raises(updates.Failure, match="校验"):
        client.download(r)
    assert not (tmp_path/r.name).exists() and client.next_release() is None


def test_custom_mirror_may_not_redirect(tmp_path, http):
    replies, _ = http
    replies.append(Reply(b"", 302, Location=updates.DEFAULT_SOURCE+"stable.json"))
    with pytest.raises(updates.Failure, match="跳转"):
        updates.Client(tmp_path, PUBLIC).check("https://example.org/")
