"""Loader correctness: published-only fetch, atomic staging, cache hits."""
import asyncio
import hashlib
import io
import os
import tarfile

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("SUPABASE_URL", "http://x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")

import pytest

from agent.runner import loader
from agent.runner.loader import SkillError, fetch_skill


SKILL_ID = "skill-abc"
SKILL_MD = b"# Demo skill\n"


def _tarball(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, headers=None):
        return self._handler(url, headers)


@pytest.fixture
def stage_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "STAGE_DIR", tmp_path)
    return tmp_path


def test_fetch_meta_filters_published_status(monkeypatch):
    seen = {}

    def handler(url, headers):
        seen["url"] = url
        return _FakeResponse(
            [{"id": SKILL_ID, "status": "published", "bundle_url": "http://bundle"}]
        )

    monkeypatch.setattr(
        loader.httpx, "AsyncClient", lambda *a, **k: _FakeClient(handler)
    )
    meta = asyncio.run(loader._fetch_meta(SKILL_ID))
    assert "status=eq.published" in seen["url"]
    assert f"id=eq.{SKILL_ID}" in seen["url"]
    assert meta["status"] == "published"


def test_fetch_meta_rejects_unpublished_row(monkeypatch):
    def handler(url, headers):
        return _FakeResponse(
            [{"id": SKILL_ID, "status": "pending", "bundle_url": "http://bundle"}]
        )

    monkeypatch.setattr(
        loader.httpx, "AsyncClient", lambda *a, **k: _FakeClient(handler)
    )
    with pytest.raises(SkillError):
        asyncio.run(loader._fetch_meta(SKILL_ID))


def test_fetch_meta_unknown_when_no_published_row(monkeypatch):
    def handler(url, headers):
        return _FakeResponse([])

    monkeypatch.setattr(
        loader.httpx, "AsyncClient", lambda *a, **k: _FakeClient(handler)
    )
    with pytest.raises(SkillError, match="unknown skill"):
        asyncio.run(loader._fetch_meta(SKILL_ID))


def test_cache_hit_skips_download(stage_dir, monkeypatch):
    bundle = _tarball({"SKILL.md": SKILL_MD})
    sha = _sha(bundle)
    cached = stage_dir / f"{SKILL_ID}-{sha[:8]}"
    cached.mkdir()
    (cached / "SKILL.md").write_bytes(SKILL_MD)

    async def fake_meta(skill_id):
        return {
            "status": "published",
            "bundle_url": "http://bundle",
            "sha256": sha,
        }

    async def boom(url):
        raise AssertionError("download should be skipped on cache hit")

    monkeypatch.setattr(loader, "_fetch_meta", fake_meta)
    monkeypatch.setattr(loader, "_download", boom)

    path = asyncio.run(fetch_skill(SKILL_ID))
    assert path == cached


def test_cache_dir_without_skill_md_is_not_a_hit(stage_dir, monkeypatch):
    bundle = _tarball({"SKILL.md": SKILL_MD, "entry.py": b"print(1)\n"})
    sha = _sha(bundle)
    stale = stage_dir / f"{SKILL_ID}-{sha[:8]}"
    stale.mkdir()
    (stale / "README").write_text("incomplete")

    downloads = {"n": 0}

    async def fake_meta(skill_id):
        return {
            "status": "published",
            "bundle_url": "http://bundle",
            "sha256": sha,
        }

    async def fake_download(url):
        downloads["n"] += 1
        return bundle

    monkeypatch.setattr(loader, "_fetch_meta", fake_meta)
    monkeypatch.setattr(loader, "_download", fake_download)

    path = asyncio.run(fetch_skill(SKILL_ID))
    assert downloads["n"] == 1
    assert path == stale
    assert (path / "SKILL.md").is_file()


def test_missing_skill_md_does_not_publish_target(stage_dir, monkeypatch):
    bundle = _tarball({"entry.py": b"print(1)\n"})
    sha = _sha(bundle)

    async def fake_meta(skill_id):
        return {
            "status": "published",
            "bundle_url": "http://bundle",
            "sha256": sha,
        }

    async def fake_download(url):
        return bundle

    monkeypatch.setattr(loader, "_fetch_meta", fake_meta)
    monkeypatch.setattr(loader, "_download", fake_download)

    with pytest.raises(SkillError, match="missing SKILL.md"):
        asyncio.run(fetch_skill(SKILL_ID))

    target = stage_dir / f"{SKILL_ID}-{sha[:8]}"
    assert not target.exists()
    leftovers = [p for p in stage_dir.iterdir() if p.name.startswith(".")]
    assert leftovers == []


def test_valid_bundle_is_staged_atomically(stage_dir, monkeypatch):
    bundle = _tarball({"SKILL.md": SKILL_MD, "entry.py": b"print(1)\n"})
    sha = _sha(bundle)

    async def fake_meta(skill_id):
        return {
            "status": "published",
            "bundle_url": "http://bundle",
            "sha256": sha,
        }

    async def fake_download(url):
        return bundle

    monkeypatch.setattr(loader, "_fetch_meta", fake_meta)
    monkeypatch.setattr(loader, "_download", fake_download)

    path = asyncio.run(fetch_skill(SKILL_ID))
    target = stage_dir / f"{SKILL_ID}-{sha[:8]}"
    assert path == target
    assert (target / "SKILL.md").read_bytes() == SKILL_MD
    assert (target / "entry.py").is_file()
    leftovers = [p for p in stage_dir.iterdir() if p != target]
    assert leftovers == []


def test_path_traversal_tarball_rejected(stage_dir, monkeypatch):
    bundle = _tarball({"../escape.txt": b"nope", "SKILL.md": SKILL_MD})
    sha = _sha(bundle)

    async def fake_meta(skill_id):
        return {
            "status": "published",
            "bundle_url": "http://bundle",
            "sha256": sha,
        }

    async def fake_download(url):
        return bundle

    monkeypatch.setattr(loader, "_fetch_meta", fake_meta)
    monkeypatch.setattr(loader, "_download", fake_download)

    with pytest.raises(SkillError, match="unsafe path"):
        asyncio.run(fetch_skill(SKILL_ID))

    target = stage_dir / f"{SKILL_ID}-{sha[:8]}"
    assert not target.exists()
    assert not (stage_dir / "escape.txt").exists()
